#!/usr/bin/env python3
"""
Ram Truck Finder v2 — Dodge Ram 1500 (2006–2012) within 50 mi of Newmanstown, PA

Sources:
  1. Aggregators: Cars.com, Autotrader, CarGurus, Craigslist
  2. Individual dealership websites (discovered via Google Places API or manual CSV)

Output: ram1500_2006_2012_50mi_YYYYMMDD.csv

Ethical compliance:
  - Checks robots.txt before scraping any dealership site
  - Rate-limited (2–3 s between requests)
  - Skips sites that block automated access
  - No CAPTCHA solving or security bypass
"""

import csv
import json
import logging
import os
import re
import time
import random
from dataclasses import dataclass, asdict
from datetime import datetime
from typing import Optional, List, Tuple
from urllib.parse import urlencode, urljoin, urlparse
from urllib.robotparser import RobotFileParser

import requests
import pandas as pd
from bs4 import BeautifulSoup


# =============================================================================
# CONFIGURATION — Edit these variables to customize your search
# =============================================================================

ZIP_CODE = "19551"
RADIUS_MILES = 50
YEAR_MIN = 2006
YEAR_MAX = 2012
MAKE = "Dodge"
MODEL = "Ram 1500"

# Google Places API key (leave empty to use manual CSV instead)
GOOGLE_PLACES_API_KEY = os.environ.get("GOOGLE_PLACES_API_KEY", "")

# Path to manual dealership list (used when no API key is provided)
DEALERSHIP_CSV_PATH = "dealerships.csv"

# Output
_TODAY = datetime.now().strftime("%Y%m%d")
OUTPUT_FILE = f"ram1500_{YEAR_MIN}_{YEAR_MAX}_{RADIUS_MILES}mi_{_TODAY}.csv"
LOG_FILE = f"truck_finder_{_TODAY}.log"

# Browser identity
USER_AGENT = (
    "Mozilla/5.0 (Windows NT 10.0; Win64; x64) "
    "AppleWebKit/537.36 (KHTML, like Gecko) "
    "Chrome/122.0.0.0 Safari/537.36"
)
HEADERS = {
    "User-Agent": USER_AGENT,
    "Accept": "text/html,application/xhtml+xml,application/xml;q=0.9,*/*;q=0.8",
    "Accept-Language": "en-US,en;q=0.5",
    "Accept-Encoding": "gzip, deflate, br",
    "Connection": "keep-alive",
}

# Rate limiting
DELAY_MIN = 2.0
DELAY_MAX = 3.5
MAX_PAGES = 10

# Dodge/Ram brand split queries  (Dodge Ram 1500 for ≤2011, Ram 1500 for ≥2011)
CARS_COM_QUERIES = [
    {"makes[]": "dodge", "models[]": "dodge-ram_1500",
     "year_min": YEAR_MIN, "year_max": min(YEAR_MAX, 2011)},
    {"makes[]": "ram", "models[]": "ram-1500",
     "year_min": max(YEAR_MIN, 2011), "year_max": YEAR_MAX},
]
AUTOTRADER_QUERIES = [
    {"makeCodeList": "DODGE", "modelCodeList": "RAM1500",
     "startYear": YEAR_MIN, "endYear": min(YEAR_MAX, 2011)},
    {"makeCodeList": "RAM", "modelCodeList": "1500",
     "startYear": max(YEAR_MIN, 2011), "endYear": YEAR_MAX},
]
CRAIGSLIST_REGIONS = ["reading", "harrisburg", "lancaster", "allentown"]

# Common dealer-site inventory paths to probe
INVENTORY_PATHS = [
    "/used-inventory/index.htm",
    "/used-inventory/",
    "/inventory/used/",
    "/used-cars/",
    "/vehicles/used/",
    "/used-vehicles/",
    "/inventory/",
    "/vehicles/",
    "/pre-owned/",
]

# Keywords that identify a Ram 1500
RAM_KEYWORDS = ["ram 1500", "ram1500", "dodge ram", "ram-1500"]


# =============================================================================
# LOGGING
# =============================================================================

logging.basicConfig(
    level=logging.INFO,
    format="%(asctime)s [%(levelname)s] %(message)s",
    handlers=[
        logging.StreamHandler(),
        logging.FileHandler(LOG_FILE),
    ],
)
log = logging.getLogger("TruckFinder")


# =============================================================================
# STATISTICS
# =============================================================================

class Stats:
    """Running totals for the summary report."""
    def __init__(self):
        self.dealerships_scanned = 0
        self.dealerships_with_results = 0
        self.dealerships_failed = 0
        self.robots_disallowed = 0
        self.sites_blocked = 0
        self.total_listings = 0
        self.duplicates_removed = 0
        self.failed_urls: List[str] = []


stats = Stats()


# =============================================================================
# DATA MODEL
# =============================================================================

@dataclass
class TruckListing:
    dealer_name: Optional[str] = None
    dealer_address: Optional[str] = None
    dealer_phone: Optional[str] = None
    listing_url: Optional[str] = None
    year: Optional[int] = None
    make: Optional[str] = None
    model: Optional[str] = None
    trim: Optional[str] = None
    price: Optional[str] = None
    mileage: Optional[str] = None
    vin: Optional[str] = None
    stock_number: Optional[str] = None
    source: Optional[str] = None
    date_scraped: Optional[str] = None

    def __post_init__(self):
        if not self.date_scraped:
            self.date_scraped = datetime.now().strftime("%Y-%m-%d")


@dataclass
class Dealership:
    name: str
    address: Optional[str] = None
    phone: Optional[str] = None
    website: Optional[str] = None


# =============================================================================
# HTTP HELPERS
# =============================================================================

def polite_delay():
    """Random sleep to be respectful of servers."""
    time.sleep(random.uniform(DELAY_MIN, DELAY_MAX))


def fetch_page(url, params=None, retries=3, timeout=30):
    """GET a URL with retries and exponential back-off."""
    for attempt in range(retries):
        try:
            resp = requests.get(
                url, headers=HEADERS, params=params, timeout=timeout,
            )
            if resp.status_code == 200:
                return resp
            if resp.status_code == 403:
                log.warning("  403 Forbidden (attempt %d/%d): %s",
                            attempt + 1, retries, url)
            elif resp.status_code == 429:
                log.warning("  429 Rate-limited (attempt %d/%d): %s",
                            attempt + 1, retries, url)
            else:
                log.warning("  HTTP %d (attempt %d/%d): %s",
                            resp.status_code, attempt + 1, retries, url)
        except requests.RequestException as exc:
            log.warning("  Request error (attempt %d/%d): %s",
                        attempt + 1, retries, exc)

        if attempt < retries - 1:
            time.sleep(2 ** (attempt + 1))

    stats.failed_urls.append(url)
    return None


def check_robots_txt(base_url) -> bool:
    """Return True if robots.txt allows us to access inventory pages."""
    try:
        parsed = urlparse(base_url)
        robots_url = f"{parsed.scheme}://{parsed.netloc}/robots.txt"
        rp = RobotFileParser()
        rp.set_url(robots_url)
        rp.read()
        for path in ("/inventory/", "/used-inventory/", "/used-cars/", "/"):
            test_url = f"{parsed.scheme}://{parsed.netloc}{path}"
            if not rp.can_fetch(USER_AGENT, test_url):
                return False
        return True
    except Exception:
        return True  # if robots.txt unreachable, assume allowed


# =============================================================================
# PARSE HELPERS
# =============================================================================

def parse_price(text: str) -> Optional[str]:
    if not text:
        return None
    m = re.search(r"\$[\d,]+", text)
    return m.group(0) if m else None


def parse_mileage(text: str) -> Optional[str]:
    if not text:
        return None
    m = re.search(r"([\d,]+)\s*(?:mi|miles|k miles)", text, re.I)
    return m.group(1) if m else None


def extract_vin(text: str) -> Optional[str]:
    """17-character VIN (excludes I, O, Q per standard)."""
    if not text:
        return None
    m = re.search(r"\b[A-HJ-NPR-Z0-9]{17}\b", text)
    return m.group(0) if m else None


def extract_stock(text: str) -> Optional[str]:
    if not text:
        return None
    m = re.search(r"(?:stock|stk)[#:\s]*(\S+)", text, re.I)
    return m.group(1) if m else None


def parse_year_make_model(title: str) -> Tuple[
    Optional[int], Optional[str], Optional[str], Optional[str]
]:
    """Return (year, make, model, trim) from a title like '2009 Dodge Ram 1500 SLT'."""
    if not title:
        return None, None, None, None
    m = re.match(r"(\d{4})\s+(.*)", title.strip())
    if not m:
        return None, None, None, None

    year = int(m.group(1))
    rest = m.group(2).strip()
    make, trim = None, None

    lower = rest.lower()
    if lower.startswith("dodge"):
        make = "Dodge"
        rest = rest[5:].strip()
    elif lower.startswith("ram"):
        make = "Ram"
        rest = rest[3:].strip()

    ram_m = re.match(r"((?:Ram\s+)?1500)\s*(.*)", rest, re.I)
    if ram_m:
        model = ram_m.group(1).strip()
        trim = ram_m.group(2).strip() or None
    else:
        model = rest

    return year, make, model, trim


def is_ram_1500(text: str) -> bool:
    """Quick check whether *text* describes a Ram 1500 in our year range."""
    if not text:
        return False
    lower = text.lower()
    if not any(kw in lower for kw in RAM_KEYWORDS):
        return False
    m = re.search(r"\b(20\d{2})\b", text)
    if m:
        yr = int(m.group(1))
        return YEAR_MIN <= yr <= YEAR_MAX
    return True  # keyword match, year unknown — let caller filter later


# =============================================================================
# DEALERSHIP DISCOVERY
# =============================================================================

def _geocode_zip(zip_code: str) -> Optional[Tuple[float, float]]:
    """Return (lat, lng) for a ZIP code via Google Geocoding API."""
    resp = requests.get(
        "https://maps.googleapis.com/maps/api/geocode/json",
        params={"address": zip_code, "key": GOOGLE_PLACES_API_KEY},
        timeout=15,
    )
    if resp.status_code != 200:
        return None
    results = resp.json().get("results")
    if not results:
        return None
    loc = results[0]["geometry"]["location"]
    return loc["lat"], loc["lng"]


def discover_dealerships_google() -> List[Dealership]:
    """Use Google Places API to find car dealers near our ZIP."""
    if not GOOGLE_PLACES_API_KEY:
        return []

    log.info("Discovering dealerships via Google Places API …")
    coords = _geocode_zip(ZIP_CODE)
    if not coords:
        log.error("Could not geocode ZIP %s", ZIP_CODE)
        return []

    lat, lng = coords
    radius_m = min(int(RADIUS_MILES * 1609.34), 50000)
    dealers: List[Dealership] = []
    next_token = None

    for _ in range(3):  # up to 60 results
        params = {
            "location": f"{lat},{lng}",
            "radius": radius_m,
            "type": "car_dealer",
            "keyword": "used cars trucks",
            "key": GOOGLE_PLACES_API_KEY,
        }
        if next_token:
            params = {"pagetoken": next_token, "key": GOOGLE_PLACES_API_KEY}

        resp = requests.get(
            "https://maps.googleapis.com/maps/api/place/nearbysearch/json",
            params=params, timeout=15,
        )
        if resp.status_code != 200:
            break

        data = resp.json()
        for place in data.get("results", []):
            place_id = place.get("place_id", "")
            website, phone = None, None
            if place_id:
                dr = requests.get(
                    "https://maps.googleapis.com/maps/api/place/details/json",
                    params={
                        "place_id": place_id,
                        "fields": "website,formatted_phone_number",
                        "key": GOOGLE_PLACES_API_KEY,
                    },
                    timeout=15,
                )
                if dr.status_code == 200:
                    det = dr.json().get("result", {})
                    website = det.get("website")
                    phone = det.get("formatted_phone_number")
                time.sleep(0.2)

            dealers.append(Dealership(
                name=place.get("name", ""),
                address=place.get("vicinity", ""),
                phone=phone,
                website=website,
            ))

        next_token = data.get("next_page_token")
        if not next_token:
            break
        time.sleep(2)  # token activation delay

    log.info("Google Places: discovered %d dealerships", len(dealers))
    return dealers


def load_dealerships_csv(path: str) -> List[Dealership]:
    """Load dealerships from a CSV (columns: name, address, phone, website)."""
    if not os.path.exists(path):
        log.info("No dealership CSV at %s", path)
        return []

    log.info("Loading dealerships from %s …", path)
    dealers: List[Dealership] = []
    try:
        df = pd.read_csv(path)
        for _, row in df.iterrows():
            dealers.append(Dealership(
                name=str(row.get("name", "")).strip(),
                address=str(row.get("address", "")).strip() or None,
                phone=str(row.get("phone", "")).strip() or None,
                website=str(row.get("website", "")).strip() or None,
            ))
        log.info("Loaded %d dealerships from CSV", len(dealers))
    except Exception as exc:
        log.error("Error reading dealership CSV: %s", exc)
    return dealers


def discover_dealerships() -> List[Dealership]:
    """Try Google Places first, then CSV fallback."""
    dealers = discover_dealerships_google()
    if not dealers:
        dealers = load_dealerships_csv(DEALERSHIP_CSV_PATH)
    if not dealers:
        log.info("No dealership source available — aggregator-only mode.")
    return dealers


# =============================================================================
# DEALER-PLATFORM DETECTION
# =============================================================================

_PLATFORM_SIGS = {
    "dealer_com":       ["dealer.com/", "dealerdotcom"],
    "dealeron":         ["dealeron.com"],
    "dealerinspire":    ["dealerinspire.com"],
    "cdk_global":       ["cdkglobal", "cobalt.com"],
    "dealer_eprocess":  ["dealereprocess.com"],
    "autocorner":       ["autocorner.com"],
    "foxdealer":        ["foxdealer.com"],
    "dealer_fire":      ["dealerfire.com"],
    "jazel":            ["jazel.com"],
}


def detect_platform(html: str) -> str:
    lower = html.lower()
    for name, sigs in _PLATFORM_SIGS.items():
        if any(s in lower for s in sigs):
            return name
    return "generic"


def find_inventory_url(base_url: str, soup: BeautifulSoup) -> Optional[str]:
    """Discover the inventory page from homepage links or known paths."""
    parsed = urlparse(base_url)
    origin = f"{parsed.scheme}://{parsed.netloc}"

    # 1. Look for inventory links on the page
    kw = ("inventory", "used", "pre-owned", "vehicles", "cars-for-sale")
    for a in soup.find_all("a", href=True):
        href_lower = a["href"].lower()
        text_lower = a.get_text(strip=True).lower()
        if any(k in href_lower or k in text_lower for k in kw):
            candidate = urljoin(origin, a["href"])
            if parsed.netloc in candidate:
                return candidate

    # 2. Probe well-known paths
    for path in INVENTORY_PATHS:
        candidate = origin + path
        try:
            r = requests.head(candidate, headers=HEADERS, timeout=10,
                              allow_redirects=True)
            if r.status_code == 200:
                return candidate
        except requests.RequestException:
            continue

    return None


# =============================================================================
# DEALER-WEBSITE SCRAPERS (per platform)
# =============================================================================

def _cards_from_selectors(soup: BeautifulSoup, selectors: List[str]):
    for sel in selectors:
        cards = soup.select(sel)
        if cards:
            return cards
    return []


def _parse_card(card, dealer: Dealership, domain: str) -> Optional[TruckListing]:
    """Try to extract a TruckListing from a generic vehicle card element."""
    text = card.get_text(" ", strip=True)
    if not is_ram_1500(text):
        return None

    listing = TruckListing(
        dealer_name=dealer.name,
        dealer_address=dealer.address,
        dealer_phone=dealer.phone,
        source=f"Dealer Website ({dealer.name})",
    )

    title_el = (card.select_one("h2") or card.select_one("h3")
                or card.select_one("h4") or card.select_one("[class*='title']"))
    if title_el:
        listing.year, listing.make, listing.model, listing.trim = (
            parse_year_make_model(title_el.get_text(strip=True))
        )

    price_el = card.select_one("[class*='price']") or card.select_one(
        "[class*='internetPrice']")
    if price_el:
        listing.price = parse_price(price_el.get_text(strip=True))

    mi_el = card.select_one("[class*='mileage']") or card.select_one(
        "[class*='odometer']")
    if mi_el:
        listing.mileage = parse_mileage(mi_el.get_text(strip=True))

    listing.vin = extract_vin(text)
    listing.stock_number = extract_stock(text)

    link_el = card.select_one("a[href]")
    if link_el:
        listing.listing_url = urljoin(domain, link_el["href"])

    if listing.year and not (YEAR_MIN <= listing.year <= YEAR_MAX):
        return None
    return listing


def scrape_dealer_com(base_url: str, dealer: Dealership) -> List[TruckListing]:
    """Dealer.com platform — /used-inventory/index.htm?search=…"""
    listings: List[TruckListing] = []
    parsed = urlparse(base_url)
    domain = f"{parsed.scheme}://{parsed.netloc}"

    for term in ("ram+1500", "ram-1500"):
        resp = fetch_page(
            f"{domain}/used-inventory/index.htm", params={"search": term})
        if not resp:
            continue
        soup = BeautifulSoup(resp.text, "lxml")
        cards = _cards_from_selectors(soup, [
            "div.hproduct",
            "[class*='inventory-listing']",
            "[class*='vehicle-card']",
        ])
        for card in cards:
            item = _parse_card(card, dealer, domain)
            if item:
                listings.append(item)
        polite_delay()
    return listings


def scrape_dealeron(base_url: str, dealer: Dealership) -> List[TruckListing]:
    """DealerOn platform — /inventory/used/?make=Ram&model=1500"""
    listings: List[TruckListing] = []
    parsed = urlparse(base_url)
    domain = f"{parsed.scheme}://{parsed.netloc}"

    resp = fetch_page(
        f"{domain}/inventory/used/",
        params={"make": "Ram", "model": "1500"},
    )
    if not resp:
        return listings

    soup = BeautifulSoup(resp.text, "lxml")
    cards = _cards_from_selectors(soup, [
        "div.vehicle-card",
        "[class*='srpVehicle']",
        "[data-type='vehicle']",
        "[class*='inventory-listing']",
    ])
    for card in cards:
        item = _parse_card(card, dealer, domain)
        if item:
            listings.append(item)
    polite_delay()
    return listings


def scrape_generic_dealer(inventory_url: str,
                          dealer: Dealership) -> List[TruckListing]:
    """Fallback parser: Schema.org JSON-LD → HTML card heuristics."""
    listings: List[TruckListing] = []
    resp = fetch_page(inventory_url)
    if not resp:
        return listings

    soup = BeautifulSoup(resp.text, "lxml")

    # --- Strategy 1: Schema.org JSON-LD ---
    for script in soup.select("script[type='application/ld+json']"):
        try:
            blob = json.loads(script.string)
            items = blob if isinstance(blob, list) else [blob]
            for item in items:
                if item.get("@type") not in ("Car", "Vehicle", "Product"):
                    continue
                name = item.get("name", "")
                if not is_ram_1500(name):
                    continue

                lst = TruckListing(
                    dealer_name=dealer.name,
                    dealer_address=dealer.address,
                    dealer_phone=dealer.phone,
                    source=f"Dealer Website ({dealer.name})",
                )
                lst.year, lst.make, lst.model, lst.trim = (
                    parse_year_make_model(name))

                offers = item.get("offers", {})
                if isinstance(offers, dict) and offers.get("price"):
                    try:
                        lst.price = f"${int(float(offers['price'])):,}"
                    except (ValueError, TypeError):
                        pass

                odo = item.get("mileageFromOdometer", {})
                if isinstance(odo, dict) and odo.get("value"):
                    try:
                        lst.mileage = f"{int(float(odo['value'])):,}"
                    except (ValueError, TypeError):
                        pass

                lst.vin = (item.get("vehicleIdentificationNumber")
                           or extract_vin(json.dumps(item)))
                lst.listing_url = item.get("url")
                if lst.listing_url and not lst.listing_url.startswith("http"):
                    lst.listing_url = urljoin(inventory_url, lst.listing_url)

                if lst.year and YEAR_MIN <= lst.year <= YEAR_MAX:
                    listings.append(lst)
        except (json.JSONDecodeError, ValueError, TypeError):
            continue

    if listings:
        return listings

    # --- Strategy 2: HTML card heuristics ---
    cards = _cards_from_selectors(soup, [
        "div.vehicle-card", "div.inventory-listing",
        "[class*='vehicle-card']", "[class*='inventory-item']",
        "[class*='srpVehicle']", "div.car-listing",
        "[data-type='vehicle']", "article.vehicle",
    ])
    if not cards:
        # last resort: find a container whose class mentions vehicles
        for div in soup.find_all("div", class_=True):
            cls = " ".join(div.get("class", [])).lower()
            if any(k in cls for k in ("vehicle", "inventory", "listing")):
                cards = div.find_all(["div", "article", "li"],
                                     recursive=False)
                if len(cards) >= 2:
                    break

    for card in cards:
        item = _parse_card(card, dealer, inventory_url)
        if item:
            listings.append(item)

    return listings


def scrape_dealership(dealer: Dealership) -> List[TruckListing]:
    """Full pipeline for one dealership: robots → homepage → detect → scrape."""
    if not dealer.website:
        return []

    website = dealer.website.rstrip("/")
    if not website.startswith("http"):
        website = "https://" + website

    log.info("Scanning dealership: %s  (%s)", dealer.name, website)
    stats.dealerships_scanned += 1

    # 1. robots.txt
    if not check_robots_txt(website):
        log.info("  robots.txt disallows scraping — skipped")
        stats.robots_disallowed += 1
        return []

    # 2. Fetch homepage
    resp = fetch_page(website)
    if not resp:
        log.warning("  Could not load homepage — skipped")
        stats.dealerships_failed += 1
        return []

    soup = BeautifulSoup(resp.text, "lxml")
    html = resp.text

    # 3. Detect platform
    platform = detect_platform(html)
    log.info("  Platform: %s", platform)

    # 4. Find inventory page
    inv_url = find_inventory_url(website, soup)
    if not inv_url:
        log.info("  No inventory page found — skipped")
        return []
    log.info("  Inventory URL: %s", inv_url)
    polite_delay()

    # 5. Scrape
    try:
        if platform == "dealer_com":
            results = scrape_dealer_com(website, dealer)
        elif platform == "dealeron":
            results = scrape_dealeron(website, dealer)
        else:
            results = scrape_generic_dealer(inv_url, dealer)

        if results:
            stats.dealerships_with_results += 1
        log.info("  Found %d matching listing(s)", len(results))
        return results
    except Exception as exc:
        log.error("  Error scraping %s: %s", dealer.name, exc)
        stats.dealerships_failed += 1
        return []


# =============================================================================
# AGGREGATOR: Cars.com
# =============================================================================

def scrape_cars_com() -> List[TruckListing]:
    log.info("[Cars.com] Starting search …")
    results: List[TruckListing] = []

    for q in CARS_COM_QUERIES:
        label = f"{q['makes[]'].title()} ({q['year_min']}–{q['year_max']})"
        log.info("  Query: %s", label)

        for page in range(1, MAX_PAGES + 1):
            params = {
                "stock_type": "used",
                "makes[]": q["makes[]"],
                "models[]": q["models[]"],
                "year_min": q["year_min"],
                "year_max": q["year_max"],
                "maximum_distance": RADIUS_MILES,
                "zip": ZIP_CODE,
                "page_size": 100,
                "page": page,
                "sort": "best_match_desc",
            }
            resp = fetch_page(
                "https://www.cars.com/shopping/results/", params=params)
            if not resp:
                break

            soup = BeautifulSoup(resp.text, "lxml")
            cards = (soup.select("div.vehicle-card")
                     or soup.select("[class*='vehicle-card']")
                     or soup.select("div[data-qa='results-card']"))
            if not cards:
                if page == 1:
                    log.warning("  No cards found — site structure may have changed")
                break

            for card in cards:
                lst = TruckListing(source="Cars.com")

                title_el = card.select_one("h2") or card.select_one(
                    "a.vehicle-card-link")
                if title_el:
                    lst.year, lst.make, lst.model, lst.trim = (
                        parse_year_make_model(title_el.get_text(strip=True)))

                price_el = (card.select_one("span.primary-price")
                            or card.select_one("[class*='primary-price']"))
                if price_el:
                    lst.price = parse_price(price_el.get_text(strip=True))

                mi_el = (card.select_one("div.mileage")
                         or card.select_one("[class*='mileage']"))
                if mi_el:
                    lst.mileage = parse_mileage(mi_el.get_text(strip=True))

                dl_el = (card.select_one("div.dealer-name")
                         or card.select_one("[class*='dealer-name']"))
                if dl_el:
                    lst.dealer_name = dl_el.get_text(strip=True)

                loc_el = (card.select_one("div.miles-from")
                          or card.select_one("[class*='miles-from']"))
                if loc_el:
                    lst.dealer_address = loc_el.get_text(strip=True)

                link_el = (card.select_one("a[href*='/vehicle/']")
                           or card.select_one("a"))
                if link_el and link_el.get("href"):
                    href = link_el["href"]
                    if href.startswith("/"):
                        href = "https://www.cars.com" + href
                    lst.listing_url = href

                # Try to grab VIN from detail link or card data
                lst.vin = extract_vin(card.get_text(" ", strip=True))

                results.append(lst)

            log.info("  Page %d: %d listings", page, len(cards))
            if not (soup.select_one("a[aria-label='Next']")
                    or soup.select_one("[class*='next']")):
                break
            polite_delay()
        polite_delay()

    log.info("[Cars.com] Total: %d listings", len(results))
    return results


# =============================================================================
# AGGREGATOR: Autotrader
# =============================================================================

def scrape_autotrader() -> List[TruckListing]:
    log.info("[Autotrader] Starting search …")
    results: List[TruckListing] = []

    for q in AUTOTRADER_QUERIES:
        label = f"{q['makeCodeList']} ({q['startYear']}–{q['endYear']})"
        log.info("  Query: %s", label)

        offset = 0
        for page_num in range(MAX_PAGES):
            params = {
                "makeCodeList": q["makeCodeList"],
                "modelCodeList": q["modelCodeList"],
                "startYear": q["startYear"],
                "endYear": q["endYear"],
                "zip": ZIP_CODE,
                "searchRadius": RADIUS_MILES,
                "listingTypes": "USED",
                "sortBy": "relevance",
                "numRecords": 25,
                "firstRecord": offset,
            }
            resp = fetch_page(
                "https://www.autotrader.com/cars-for-sale/all-cars",
                params=params)
            if not resp:
                break

            soup = BeautifulSoup(resp.text, "lxml")
            cards = (soup.select("div[data-cmp='inventoryListing']")
                     or soup.select("div.inventory-listing")
                     or soup.select("[class*='inventory-listing']"))

            # JSON-LD fallback
            if not cards:
                for script in soup.select(
                        "script[type='application/ld+json']"):
                    try:
                        blob = json.loads(script.string)
                        items = blob if isinstance(blob, list) else [blob]
                        for item in items:
                            if item.get("@type") not in ("Car", "Vehicle"):
                                continue
                            lst = TruckListing(source="Autotrader")
                            lst.year, lst.make, lst.model, lst.trim = (
                                parse_year_make_model(item.get("name", "")))
                            offers = item.get("offers", {})
                            if isinstance(offers, dict) and offers.get("price"):
                                try:
                                    lst.price = (
                                        f"${int(float(offers['price'])):,}")
                                except (ValueError, TypeError):
                                    pass
                            odo = item.get("mileageFromOdometer", {})
                            if isinstance(odo, dict) and odo.get("value"):
                                try:
                                    lst.mileage = (
                                        f"{int(float(odo['value'])):,}")
                                except (ValueError, TypeError):
                                    pass
                            lst.vin = item.get(
                                "vehicleIdentificationNumber")
                            lst.listing_url = item.get("url", "")
                            if (lst.listing_url
                                    and not lst.listing_url.startswith("http")):
                                lst.listing_url = (
                                    "https://www.autotrader.com"
                                    + lst.listing_url)
                            results.append(lst)
                    except (json.JSONDecodeError, ValueError, TypeError):
                        pass
                if page_num == 0 and not cards:
                    log.info("  No cards — tried JSON-LD fallback")
                break

            for card in cards:
                lst = TruckListing(source="Autotrader")

                title_el = (card.select_one("h2")
                            or card.select_one(
                                "[data-cmp='inventoryListingTitle']"))
                if title_el:
                    lst.year, lst.make, lst.model, lst.trim = (
                        parse_year_make_model(
                            title_el.get_text(strip=True)))

                price_el = (card.select_one("[data-cmp='firstPrice']")
                            or card.select_one("[class*='first-price']")
                            or card.select_one("[class*='price']"))
                if price_el:
                    lst.price = parse_price(price_el.get_text(strip=True))

                mi_el = card.select_one("[class*='mileage']")
                if mi_el:
                    lst.mileage = parse_mileage(mi_el.get_text(strip=True))

                dl_el = (card.select_one("[data-cmp='dealerName']")
                         or card.select_one("[class*='dealer-name']"))
                if dl_el:
                    lst.dealer_name = dl_el.get_text(strip=True)

                loc_el = (card.select_one("[class*='dealer-location']")
                          or card.select_one("[class*='miles-from']"))
                if loc_el:
                    lst.dealer_address = loc_el.get_text(strip=True)

                link_el = (card.select_one("a[href*='/cars-for-sale/']")
                           or card.select_one("a"))
                if link_el and link_el.get("href"):
                    href = link_el["href"]
                    if href.startswith("/"):
                        href = "https://www.autotrader.com" + href
                    lst.listing_url = href

                lst.vin = extract_vin(card.get_text(" ", strip=True))
                results.append(lst)

            log.info("  Offset %d: %d listings", offset, len(cards))
            if len(cards) < 25:
                break
            offset += 25
            polite_delay()
        polite_delay()

    log.info("[Autotrader] Total: %d listings", len(results))
    return results


# =============================================================================
# AGGREGATOR: CarGurus
# =============================================================================

def scrape_cargurus() -> List[TruckListing]:
    log.info("[CarGurus] Starting search …")
    results: List[TruckListing] = []

    # CarGurus entity IDs:  Dodge Ram 1500 = d293, Ram 1500 = d2340
    entity_pairs = [
        ("d293", "Dodge Ram 1500", YEAR_MIN, min(YEAR_MAX, 2011)),
        ("d2340", "Ram 1500", max(YEAR_MIN, 2012), YEAR_MAX),
    ]

    for entity_id, label, yr_min, yr_max in entity_pairs:
        if yr_min > yr_max:
            continue
        log.info("  Query: %s (%d–%d)", label, yr_min, yr_max)

        url = ("https://www.cargurus.com/Cars/inventorylisting/"
               "viewDetailsFilterViewInventoryListing.action")
        params = {
            "zip": ZIP_CODE,
            "inventorySearchWidgetType": "AUTO",
            "searchChanged": "true",
            "entitySelectingHelper.selectedEntity": entity_id,
            "startYear": yr_min,
            "endYear": yr_max,
            "distance": RADIUS_MILES,
            "sortDir": "ASC",
            "sortType": "PRICE",
            "sourceContext": "usedPaidSearchNo,None,None",
        }

        resp = fetch_page(url, params=params)
        if not resp:
            polite_delay()
            continue

        soup = BeautifulSoup(resp.text, "lxml")

        # CarGurus uses JS rendering for most content, but JSON-LD is present
        for script in soup.select("script[type='application/ld+json']"):
            try:
                blob = json.loads(script.string)
                items = blob if isinstance(blob, list) else [blob]
                for item in items:
                    if item.get("@type") not in ("Car", "Vehicle", "Product"):
                        continue
                    name = item.get("name", "")
                    lst = TruckListing(source="CarGurus")
                    lst.year, lst.make, lst.model, lst.trim = (
                        parse_year_make_model(name))

                    offers = item.get("offers", {})
                    if isinstance(offers, dict) and offers.get("price"):
                        try:
                            lst.price = f"${int(float(offers['price'])):,}"
                        except (ValueError, TypeError):
                            pass

                    odo = item.get("mileageFromOdometer", {})
                    if isinstance(odo, dict) and odo.get("value"):
                        try:
                            lst.mileage = f"{int(float(odo['value'])):,}"
                        except (ValueError, TypeError):
                            pass

                    lst.vin = item.get("vehicleIdentificationNumber")
                    lst.listing_url = item.get("url")
                    if (lst.listing_url
                            and not lst.listing_url.startswith("http")):
                        lst.listing_url = urljoin(
                            "https://www.cargurus.com", lst.listing_url)

                    seller = item.get("offers", {}).get("seller", {})
                    if isinstance(seller, dict):
                        lst.dealer_name = seller.get("name")

                    if lst.year and YEAR_MIN <= lst.year <= YEAR_MAX:
                        results.append(lst)
            except (json.JSONDecodeError, ValueError, TypeError):
                continue

        # HTML card fallback
        cards = (soup.select("[class*='listing-row']")
                 or soup.select("[data-cg-ft='srp-listing-rows'] > *")
                 or soup.select("[class*='cg-dealFinder-result']"))
        for card in cards:
            text = card.get_text(" ", strip=True)
            if not is_ram_1500(text):
                continue

            lst = TruckListing(source="CarGurus")
            title_el = (card.select_one("h4") or card.select_one("h3")
                        or card.select_one("[class*='listing-title']"))
            if title_el:
                lst.year, lst.make, lst.model, lst.trim = (
                    parse_year_make_model(title_el.get_text(strip=True)))

            price_el = card.select_one("[class*='price']")
            if price_el:
                lst.price = parse_price(price_el.get_text(strip=True))

            mi_el = card.select_one("[class*='mileage']")
            if mi_el:
                lst.mileage = parse_mileage(mi_el.get_text(strip=True))

            dl_el = card.select_one("[class*='dealer']")
            if dl_el:
                lst.dealer_name = dl_el.get_text(strip=True)

            lst.vin = extract_vin(text)

            link_el = card.select_one("a[href]")
            if link_el:
                lst.listing_url = urljoin(
                    "https://www.cargurus.com", link_el["href"])

            if lst.year and YEAR_MIN <= lst.year <= YEAR_MAX:
                results.append(lst)

        polite_delay()

    log.info("[CarGurus] Total: %d listings", len(results))
    return results


# =============================================================================
# AGGREGATOR: Craigslist
# =============================================================================

def scrape_craigslist() -> List[TruckListing]:
    log.info("[Craigslist] Starting search …")
    results: List[TruckListing] = []
    search_terms = ["dodge ram 1500", "ram 1500"]

    for purveyor in ("dealer", "owner"):
        for region in CRAIGSLIST_REGIONS:
            for term in search_terms:
                log.info("  %s / %s / '%s'", region, purveyor, term)
                params = {
                    "query": term,
                    "auto_make_model": term,
                    "min_auto_year": YEAR_MIN,
                    "max_auto_year": YEAR_MAX,
                    "sort": "date",
                    "purveyor": purveyor,
                }
                base = f"https://{region}.craigslist.org/search/cta"
                resp = fetch_page(base, params=params)
                if not resp:
                    polite_delay()
                    continue

                soup = BeautifulSoup(resp.text, "lxml")
                rows = (soup.select("li.cl-static-search-result")
                        or soup.select("li.result-row")
                        or soup.select("div.result-row")
                        or soup.select("ol.cl-static-search-results > li")
                        or soup.select("a.cl-app-anchor"))

                for row in rows:
                    lst = TruckListing(source=f"Craigslist ({region})")

                    title_el = (row.select_one("a.titlestring")
                                or row.select_one("a.result-title")
                                or row.select_one("div.title")
                                or row.select_one("span.label")
                                or row.select_one("a"))
                    if title_el:
                        title_text = title_el.get_text(strip=True)
                    else:
                        title_text = row.get_text(strip=True)

                    lst.year, lst.make, lst.model, lst.trim = (
                        parse_year_make_model(title_text))
                    if lst.year and not (YEAR_MIN <= lst.year <= YEAR_MAX):
                        continue

                    price_el = (row.select_one("span.result-price")
                                or row.select_one("div.price")
                                or row.select_one("span.priceinfo"))
                    if price_el:
                        lst.price = parse_price(price_el.get_text(strip=True))

                    href = ""
                    if title_el and title_el.name == "a":
                        href = title_el.get("href", "")
                    if not href:
                        href = row.get("href", "")
                    if href and not href.startswith("http"):
                        href = f"https://{region}.craigslist.org{href}"
                    lst.listing_url = href

                    loc_el = (row.select_one("span.result-hood")
                              or row.select_one("span[class*='nearby']"))
                    if loc_el:
                        lst.dealer_address = loc_el.get_text(strip=True).strip("() ")
                    else:
                        lst.dealer_address = f"{region.title()}, PA area"

                    results.append(lst)

                log.info("    %d listing(s)", len(rows))
                polite_delay()

    log.info("[Craigslist] Total: %d listings", len(results))
    return results


# =============================================================================
# DEDUPLICATION
# =============================================================================

def deduplicate(listings: List[TruckListing]) -> List[TruckListing]:
    """
    Deduplicate listings:
      Primary key:   VIN (if present)
      Secondary key: dealer_name + stock_number
      Tertiary key:  year + price + mileage + url-path
    """
    seen_vins: set = set()
    seen_dealer_stock: set = set()
    seen_generic: set = set()
    unique: List[TruckListing] = []

    for lst in listings:
        # --- Primary: VIN ---
        if lst.vin:
            if lst.vin in seen_vins:
                continue
            seen_vins.add(lst.vin)
            unique.append(lst)
            continue

        # --- Secondary: dealer + stock ---
        if lst.dealer_name and lst.stock_number:
            key2 = f"{lst.dealer_name}|{lst.stock_number}".lower()
            if key2 in seen_dealer_stock:
                continue
            seen_dealer_stock.add(key2)
            unique.append(lst)
            continue

        # --- Tertiary: composite ---
        parts = [
            str(lst.year) if lst.year else "",
            (lst.price or "").replace(",", "").replace("$", ""),
            (lst.mileage or "").replace(",", ""),
        ]
        if lst.listing_url:
            parts.append(lst.listing_url.split("?")[0].rstrip("/"))
        key3 = "|".join(parts)
        if key3 in seen_generic:
            continue
        seen_generic.add(key3)
        unique.append(lst)

    removed = len(listings) - len(unique)
    stats.duplicates_removed = removed
    if removed:
        log.info("[Dedup] Removed %d duplicate(s)", removed)
    return unique


# =============================================================================
# OUTPUT
# =============================================================================

COLUMNS = [
    "dealer_name", "dealer_address", "dealer_phone", "listing_url",
    "year", "make", "model", "trim", "price", "mileage",
    "vin", "stock_number", "source", "date_scraped",
]


def save_csv(listings: List[TruckListing], path: str):
    """Write results to a UTF-8 CSV compatible with Excel."""
    if not listings:
        log.info("No listings to save.")
        return

    rows = [asdict(lst) for lst in listings]
    df = pd.DataFrame(rows, columns=COLUMNS)
    df.to_csv(path, index=False, encoding="utf-8-sig")  # BOM for Excel
    log.info("Results saved → %s  (%d rows)", path, len(df))


# =============================================================================
# MAIN
# =============================================================================

def main():
    print("=" * 64)
    print("  Dodge Ram 1500 Truck Finder v2  (2006–2012)")
    print(f"  {RADIUS_MILES}-mile radius of ZIP {ZIP_CODE}  (Newmanstown, PA)")
    print("=" * 64)
    started = datetime.now()
    log.info("Run started at %s", started.strftime("%Y-%m-%d %H:%M:%S"))

    all_listings: List[TruckListing] = []

    # ---- Phase 1: Aggregator sites ----
    aggregators = [
        ("Cars.com",   scrape_cars_com),
        ("Autotrader",  scrape_autotrader),
        ("CarGurus",    scrape_cargurus),
        ("Craigslist",  scrape_craigslist),
    ]
    for name, fn in aggregators:
        try:
            all_listings.extend(fn())
        except Exception as exc:
            log.error("[%s] Unhandled error: %s — continuing", name, exc)

    # ---- Phase 2: Individual dealership websites ----
    dealers = discover_dealerships()
    if dealers:
        log.info("Scanning %d dealership website(s) …", len(dealers))
        for dealer in dealers:
            try:
                all_listings.extend(scrape_dealership(dealer))
            except Exception as exc:
                log.error("Error with %s: %s", dealer.name, exc)
                stats.dealerships_failed += 1

    # ---- Phase 3: Deduplicate ----
    raw_count = len(all_listings)
    log.info("Raw listings: %d", raw_count)
    all_listings = deduplicate(all_listings)
    log.info("After dedup:  %d", len(all_listings))

    # ---- Phase 4: Sort by price (lowest first, unknowns at end) ----
    def price_key(lst):
        if lst.price:
            try:
                return float(lst.price.replace("$", "").replace(",", ""))
            except ValueError:
                return float("inf")
        return float("inf")

    all_listings.sort(key=price_key)
    stats.total_listings = len(all_listings)

    # ---- Phase 5: Save ----
    save_csv(all_listings, OUTPUT_FILE)

    # ---- Summary Report ----
    finished = datetime.now()
    elapsed = finished - started

    print()
    print("=" * 64)
    print("  SUMMARY REPORT")
    print("=" * 64)

    source_counts: dict = {}
    for lst in all_listings:
        src = lst.source or "Unknown"
        source_counts[src] = source_counts.get(src, 0) + 1

    for src, cnt in sorted(source_counts.items()):
        print(f"    {src}: {cnt}")

    print()
    print(f"    Total unique listings:        {stats.total_listings}")
    print(f"    Duplicates removed:           {stats.duplicates_removed}")
    print(f"    Dealerships scanned:          {stats.dealerships_scanned}")
    print(f"    Dealerships with results:     {stats.dealerships_with_results}")
    print(f"    Dealerships failed/skipped:   {stats.dealerships_failed}")
    print(f"    Sites blocked (403):          {stats.sites_blocked}")
    print(f"    Robots.txt disallowed:        {stats.robots_disallowed}")
    print(f"    Failed URLs:                  {len(stats.failed_urls)}")
    print()
    print(f"    Output file:  {OUTPUT_FILE}")
    print(f"    Log file:     {LOG_FILE}")
    print(f"    Elapsed:      {elapsed}")
    print("=" * 64)

    if stats.failed_urls:
        log.info("Failed URLs:")
        for u in stats.failed_urls:
            log.info("  %s", u)


if __name__ == "__main__":
    main()
