#!/usr/bin/env python3
"""
Ram Truck Finder - Searches for Dodge Ram 1500 trucks (2006-2012)
within 50 miles of Newmanstown, PA (ZIP 17073).

Searches: Cars.com, Autotrader, Craigslist
Output: ram_1500_results.csv
"""

import csv
import re
import time
import random
from datetime import datetime
from dataclasses import dataclass, fields, asdict
from typing import Optional
from urllib.parse import urlencode, quote

import requests
from bs4 import BeautifulSoup

# =============================================================================
# Configuration
# =============================================================================

ZIP_CODE = "17073"
SEARCH_RADIUS_MILES = 50
OUTPUT_FILE = "ram_1500_results.csv"

# Realistic browser User-Agent
USER_AGENT = (
    "Mozilla/5.0 (Windows NT 10.0; Win64; x64) "
    "AppleWebKit/537.36 (KHTML, like Gecko) "
    "Chrome/122.0.0.0 Safari/537.36"
)

HEADERS = {
    "User-Agent": USER_AGENT,
    "Accept": "text/html,application/xhtml+xml,application/xml;q=0.9,image/webp,*/*;q=0.8",
    "Accept-Language": "en-US,en;q=0.5",
    "Accept-Encoding": "gzip, deflate, br",
    "Connection": "keep-alive",
}

# Due to Dodge/Ram brand split (~2010), we need two queries per site:
#   - "Dodge Ram 1500" for 2006-2011
#   - "Ram 1500" for 2012
CARS_COM_QUERIES = [
    {"makes[]": "dodge", "models[]": "dodge-ram_1500", "year_min": 2006, "year_max": 2011},
    {"makes[]": "ram", "models[]": "ram-1500", "year_min": 2012, "year_max": 2012},
]

AUTOTRADER_QUERIES = [
    {"makeCodeList": "DODGE", "modelCodeList": "RAM1500", "startYear": 2006, "endYear": 2011},
    {"makeCodeList": "RAM", "modelCodeList": "1500", "startYear": 2012, "endYear": 2012},
]

# Craigslist regions within ~50 miles of Newmanstown, PA
CRAIGSLIST_REGIONS = ["reading", "harrisburg", "lancaster", "allentown"]

# Polite delay range between requests (seconds)
DELAY_MIN = 1.5
DELAY_MAX = 3.0

# Max pages to scrape per query (safety valve)
MAX_PAGES = 10


# =============================================================================
# Data Model
# =============================================================================

@dataclass
class TruckListing:
    year: Optional[int] = None
    make: Optional[str] = None
    model: Optional[str] = None
    price: Optional[str] = None
    mileage: Optional[str] = None
    dealer: Optional[str] = None
    location: Optional[str] = None
    url: Optional[str] = None
    source: Optional[str] = None


# =============================================================================
# HTTP Helpers
# =============================================================================

def polite_delay():
    """Sleep for a random interval to be polite to servers."""
    time.sleep(random.uniform(DELAY_MIN, DELAY_MAX))


def fetch_page(url, params=None, retries=3):
    """Fetch a URL with retries and exponential backoff."""
    for attempt in range(retries):
        try:
            response = requests.get(url, headers=HEADERS, params=params, timeout=30)
            if response.status_code == 200:
                return response
            elif response.status_code == 403:
                print(f"    [!] 403 Forbidden on attempt {attempt + 1} for {url}")
            elif response.status_code == 429:
                print(f"    [!] Rate limited (429) on attempt {attempt + 1}, backing off...")
            else:
                print(f"    [!] HTTP {response.status_code} on attempt {attempt + 1} for {url}")
        except requests.RequestException as e:
            print(f"    [!] Request error on attempt {attempt + 1}: {e}")

        if attempt < retries - 1:
            wait = 2 ** (attempt + 1)
            time.sleep(wait)

    return None


def parse_price(text):
    """Extract a price string from text, e.g. '$15,999' -> '$15,999'."""
    if not text:
        return None
    match = re.search(r'\$[\d,]+', text)
    return match.group(0) if match else text.strip()


def parse_mileage(text):
    """Extract mileage from text, e.g. '85,432 mi.' -> '85,432'."""
    if not text:
        return None
    match = re.search(r'([\d,]+)\s*(?:mi|miles)', text, re.IGNORECASE)
    return match.group(1) if match else text.strip()


def parse_year_make_model(title):
    """Try to extract year, make, model from a listing title string."""
    if not title:
        return None, None, None
    # Pattern: "2008 Dodge Ram 1500 SLT" or "2012 RAM 1500 Big Horn"
    match = re.match(r'(\d{4})\s+(.*)', title.strip())
    if match:
        year = int(match.group(1))
        rest = match.group(2).strip()
        # Try to split into make and model
        make = None
        model = rest
        lower = rest.lower()
        if lower.startswith("dodge"):
            make = "Dodge"
            model = rest[5:].strip()
        elif lower.startswith("ram"):
            make = "Ram"
            model = rest[3:].strip()
        return year, make, model
    return None, None, None


# =============================================================================
# Cars.com Scraper
# =============================================================================

def scrape_cars_com():
    """Scrape Cars.com for Dodge Ram 1500 / Ram 1500 listings."""
    print("\n[Cars.com] Starting search...")
    all_listings = []

    for query in CARS_COM_QUERIES:
        make_label = query["makes[]"].title()
        year_range = f"{query['year_min']}-{query['year_max']}"
        print(f"  Searching for {make_label} ({year_range})...")

        page = 1
        while page <= MAX_PAGES:
            params = {
                "stock_type": "used",
                "makes[]": query["makes[]"],
                "models[]": query["models[]"],
                "year_min": query["year_min"],
                "year_max": query["year_max"],
                "maximum_distance": SEARCH_RADIUS_MILES,
                "zip": ZIP_CODE,
                "page_size": 100,
                "page": page,
                "sort": "best_match_desc",
            }

            resp = fetch_page("https://www.cars.com/shopping/results/", params=params)
            if not resp:
                print(f"    Failed to fetch page {page}, stopping.")
                break

            soup = BeautifulSoup(resp.text, "lxml")

            # Cars.com uses vehicle-card elements for listings
            cards = soup.select("div.vehicle-card")
            if not cards:
                # Try alternative selectors
                cards = soup.select("[class*='vehicle-card']")
            if not cards:
                cards = soup.select("div[data-qa='results-card']")

            if not cards:
                if page == 1:
                    print(f"    No listing cards found. Site structure may have changed.")
                break

            for card in cards:
                listing = TruckListing(source="Cars.com")

                # Title (contains year, make, model, trim)
                title_el = card.select_one("h2") or card.select_one("a.vehicle-card-link")
                title_text = title_el.get_text(strip=True) if title_el else None
                listing.year, listing.make, listing.model = parse_year_make_model(title_text)

                # Price
                price_el = card.select_one("span.primary-price") or card.select_one("[class*='primary-price']")
                if price_el:
                    listing.price = parse_price(price_el.get_text(strip=True))

                # Mileage
                mileage_el = card.select_one("div.mileage") or card.select_one("[class*='mileage']")
                if mileage_el:
                    listing.mileage = parse_mileage(mileage_el.get_text(strip=True))

                # Dealer name
                dealer_el = card.select_one("div.dealer-name") or card.select_one("[class*='dealer-name']")
                if dealer_el:
                    listing.dealer = dealer_el.get_text(strip=True)

                # Location
                loc_el = card.select_one("div.miles-from") or card.select_one("[class*='miles-from']")
                if loc_el:
                    listing.location = loc_el.get_text(strip=True)

                # Listing URL
                link_el = card.select_one("a[href*='/vehicle/']") or card.select_one("a")
                if link_el and link_el.get("href"):
                    href = link_el["href"]
                    if href.startswith("/"):
                        href = "https://www.cars.com" + href
                    listing.url = href

                all_listings.append(listing)

            print(f"    Page {page}: found {len(cards)} listings")

            # Check if there's a next page
            next_btn = soup.select_one("a[aria-label='Next']") or soup.select_one("[class*='next']")
            if not next_btn:
                break

            page += 1
            polite_delay()

        polite_delay()

    print(f"[Cars.com] Total: {len(all_listings)} listings found")
    return all_listings


# =============================================================================
# Autotrader Scraper
# =============================================================================

def scrape_autotrader():
    """Scrape Autotrader for Dodge Ram 1500 / Ram 1500 listings."""
    print("\n[Autotrader] Starting search...")
    all_listings = []

    for query in AUTOTRADER_QUERIES:
        make_label = query["makeCodeList"]
        year_range = f"{query['startYear']}-{query['endYear']}"
        print(f"  Searching for {make_label} ({year_range})...")

        first_record = 0
        page_num = 0

        while page_num < MAX_PAGES:
            params = {
                "makeCodeList": query["makeCodeList"],
                "modelCodeList": query["modelCodeList"],
                "startYear": query["startYear"],
                "endYear": query["endYear"],
                "zip": ZIP_CODE,
                "searchRadius": SEARCH_RADIUS_MILES,
                "listingTypes": "USED",
                "sortBy": "relevance",
                "numRecords": 25,
                "firstRecord": first_record,
            }

            resp = fetch_page(
                "https://www.autotrader.com/cars-for-sale/all-cars",
                params=params,
            )
            if not resp:
                print(f"    Failed to fetch results at offset {first_record}, stopping.")
                break

            soup = BeautifulSoup(resp.text, "lxml")

            # Autotrader listing cards
            cards = soup.select("div[data-cmp='inventoryListing']")
            if not cards:
                cards = soup.select("div.inventory-listing")
            if not cards:
                cards = soup.select("[class*='inventory-listing']")
            if not cards:
                # Try to find listings in JSON-LD or script tags
                script_tags = soup.select("script[type='application/ld+json']")
                for script_tag in script_tags:
                    try:
                        import json
                        data = json.loads(script_tag.string)
                        if isinstance(data, list):
                            for item in data:
                                if item.get("@type") == "Car" or item.get("@type") == "Vehicle":
                                    listing = TruckListing(source="Autotrader")
                                    name = item.get("name", "")
                                    listing.year, listing.make, listing.model = parse_year_make_model(name)
                                    offers = item.get("offers", {})
                                    if isinstance(offers, dict):
                                        price_val = offers.get("price")
                                        if price_val:
                                            listing.price = f"${int(float(price_val)):,}"
                                    mileage_val = item.get("mileageFromOdometer", {})
                                    if isinstance(mileage_val, dict):
                                        val = mileage_val.get("value")
                                        if val:
                                            listing.mileage = f"{int(float(val)):,}"
                                    listing.url = item.get("url", "")
                                    if listing.url and not listing.url.startswith("http"):
                                        listing.url = "https://www.autotrader.com" + listing.url
                                    all_listings.append(listing)
                    except (json.JSONDecodeError, ValueError, TypeError):
                        pass

                if not all_listings or page_num > 0:
                    if page_num == 0:
                        print(f"    No standard listing cards found. Tried JSON-LD fallback.")
                    break

            for card in cards:
                listing = TruckListing(source="Autotrader")

                # Title
                title_el = card.select_one("h2") or card.select_one("[data-cmp='inventoryListingTitle']")
                title_text = title_el.get_text(strip=True) if title_el else None
                listing.year, listing.make, listing.model = parse_year_make_model(title_text)

                # Price
                price_el = card.select_one("[data-cmp='firstPrice']") or card.select_one("[class*='first-price']")
                if not price_el:
                    price_el = card.select_one("[class*='price']")
                if price_el:
                    listing.price = parse_price(price_el.get_text(strip=True))

                # Mileage
                mileage_el = card.select_one("[class*='mileage']")
                if mileage_el:
                    listing.mileage = parse_mileage(mileage_el.get_text(strip=True))

                # Dealer
                dealer_el = card.select_one("[data-cmp='dealerName']") or card.select_one("[class*='dealer-name']")
                if dealer_el:
                    listing.dealer = dealer_el.get_text(strip=True)

                # Location
                loc_el = card.select_one("[class*='dealer-location']") or card.select_one("[class*='miles-from']")
                if loc_el:
                    listing.location = loc_el.get_text(strip=True)

                # URL
                link_el = card.select_one("a[href*='/cars-for-sale/']") or card.select_one("a")
                if link_el and link_el.get("href"):
                    href = link_el["href"]
                    if href.startswith("/"):
                        href = "https://www.autotrader.com" + href
                    listing.url = href

                all_listings.append(listing)

            count = len(cards) if cards else 0
            print(f"    Offset {first_record}: found {count} listings")

            if count < 25:
                break

            first_record += 25
            page_num += 1
            polite_delay()

        polite_delay()

    print(f"[Autotrader] Total: {len(all_listings)} listings found")
    return all_listings


# =============================================================================
# Craigslist Scraper
# =============================================================================

def scrape_craigslist():
    """Scrape Craigslist for Ram 1500 listings in nearby PA regions."""
    print("\n[Craigslist] Starting search...")
    all_listings = []

    search_terms = ["dodge ram 1500", "ram 1500"]

    for region in CRAIGSLIST_REGIONS:
        for term in search_terms:
            print(f"  Searching {region}.craigslist.org for '{term}'...")

            params = {
                "query": term,
                "auto_make_model": term,
                "min_auto_year": 2006,
                "max_auto_year": 2012,
                "sort": "date",
                "purveyor": "dealer",  # Focus on dealer listings
            }

            base_url = f"https://{region}.craigslist.org/search/cta"
            resp = fetch_page(base_url, params=params)
            if not resp:
                print(f"    Failed to fetch {region} Craigslist, skipping.")
                polite_delay()
                continue

            soup = BeautifulSoup(resp.text, "lxml")

            # Craigslist listing rows
            rows = soup.select("li.cl-static-search-result") or soup.select("li.result-row")
            if not rows:
                rows = soup.select("div.result-row")
            if not rows:
                # Newer Craigslist layout
                rows = soup.select("ol.cl-static-search-results > li") or soup.select("ul.rows > li")

            if not rows:
                # Try gallery cards
                rows = soup.select("a.cl-app-anchor")
                if rows:
                    for row in rows:
                        listing = TruckListing(source=f"Craigslist ({region})")

                        title_el = row.select_one("div.title") or row.select_one("span.label")
                        title_text = title_el.get_text(strip=True) if title_el else row.get_text(strip=True)

                        listing.year, listing.make, listing.model = parse_year_make_model(title_text)

                        # Filter: only keep if year is in our range
                        if listing.year and (listing.year < 2006 or listing.year > 2012):
                            continue

                        price_el = row.select_one("div.price") or row.select_one("span.priceinfo")
                        if price_el:
                            listing.price = parse_price(price_el.get_text(strip=True))

                        href = row.get("href", "")
                        if href and not href.startswith("http"):
                            href = f"https://{region}.craigslist.org{href}"
                        listing.url = href

                        listing.location = f"{region.title()}, PA area"
                        all_listings.append(listing)

                    print(f"    Found {len(rows)} listings")
                    polite_delay()
                    continue
                else:
                    print(f"    No listings found in {region} for '{term}'")
                    polite_delay()
                    continue

            for row in rows:
                listing = TruckListing(source=f"Craigslist ({region})")

                # Title and link
                title_el = row.select_one("a.titlestring") or row.select_one("a.result-title") or row.select_one("a")
                if title_el:
                    title_text = title_el.get_text(strip=True)
                    listing.year, listing.make, listing.model = parse_year_make_model(title_text)

                    # Filter: only keep if year is in our range
                    if listing.year and (listing.year < 2006 or listing.year > 2012):
                        continue

                    href = title_el.get("href", "")
                    if href and not href.startswith("http"):
                        href = f"https://{region}.craigslist.org{href}"
                    listing.url = href

                # Price
                price_el = row.select_one("span.result-price") or row.select_one("span.priceinfo") or row.select_one("div.price")
                if price_el:
                    listing.price = parse_price(price_el.get_text(strip=True))

                # Location
                loc_el = row.select_one("span.result-hood") or row.select_one("span[class*='nearby']")
                if loc_el:
                    listing.location = loc_el.get_text(strip=True).strip("() ")
                else:
                    listing.location = f"{region.title()}, PA area"

                all_listings.append(listing)

            print(f"    Found {len(rows)} listings")
            polite_delay()

    # Also search without the dealer filter to catch all listings
    for region in CRAIGSLIST_REGIONS:
        for term in search_terms:
            params = {
                "query": term,
                "auto_make_model": term,
                "min_auto_year": 2006,
                "max_auto_year": 2012,
                "sort": "date",
                "purveyor": "owner",  # Private sellers (often small independent dealers too)
            }

            base_url = f"https://{region}.craigslist.org/search/cta"
            resp = fetch_page(base_url, params=params)
            if not resp:
                polite_delay()
                continue

            soup = BeautifulSoup(resp.text, "lxml")

            rows = soup.select("li.cl-static-search-result") or soup.select("li.result-row")
            if not rows:
                rows = soup.select("a.cl-app-anchor")

            for row in rows:
                listing = TruckListing(source=f"Craigslist ({region})")

                title_el = row.select_one("a.titlestring") or row.select_one("a.result-title")
                if not title_el:
                    title_el = row.select_one("div.title") or row.select_one("a")
                if title_el:
                    title_text = title_el.get_text(strip=True)
                    listing.year, listing.make, listing.model = parse_year_make_model(title_text)
                    if listing.year and (listing.year < 2006 or listing.year > 2012):
                        continue

                    href = title_el.get("href", "") or row.get("href", "")
                    if href and not href.startswith("http"):
                        href = f"https://{region}.craigslist.org{href}"
                    listing.url = href

                price_el = row.select_one("span.result-price") or row.select_one("div.price") or row.select_one("span.priceinfo")
                if price_el:
                    listing.price = parse_price(price_el.get_text(strip=True))

                listing.location = f"{region.title()}, PA area"
                all_listings.append(listing)

            polite_delay()

    print(f"[Craigslist] Total: {len(all_listings)} listings found")
    return all_listings


# =============================================================================
# Deduplication
# =============================================================================

def deduplicate(listings):
    """Remove duplicate listings based on key fields."""
    seen = set()
    unique = []

    for listing in listings:
        # Build a dedup key from available fields
        key_parts = [
            str(listing.year) if listing.year else "",
            (listing.price or "").replace(",", "").replace("$", ""),
            (listing.mileage or "").replace(",", ""),
        ]
        # Add URL path as a strong dedup signal (same listing on same site)
        if listing.url:
            # Strip query params for comparison
            url_path = listing.url.split("?")[0].rstrip("/")
            key_parts.append(url_path)

        key = "|".join(key_parts)

        if key not in seen:
            seen.add(key)
            unique.append(listing)

    removed = len(listings) - len(unique)
    if removed > 0:
        print(f"\n[Dedup] Removed {removed} duplicate listings")
    return unique


# =============================================================================
# CSV Output
# =============================================================================

def save_to_csv(listings, filename):
    """Save listings to a CSV file."""
    if not listings:
        print("\nNo listings to save.")
        return

    fieldnames = ["year", "make", "model", "price", "mileage", "dealer", "location", "url", "source"]

    with open(filename, "w", newline="", encoding="utf-8") as f:
        writer = csv.DictWriter(f, fieldnames=fieldnames)
        writer.writeheader()
        for listing in listings:
            row = asdict(listing)
            # Replace None with empty string for cleaner CSV
            row = {k: (v if v is not None else "") for k, v in row.items()}
            writer.writerow(row)

    print(f"\nResults saved to: {filename}")


# =============================================================================
# Main
# =============================================================================

def main():
    print("=" * 60)
    print("  Dodge Ram 1500 Truck Finder (2006-2012)")
    print(f"  Search area: {SEARCH_RADIUS_MILES} miles of ZIP {ZIP_CODE}")
    print(f"  (Newmanstown, PA)")
    print("=" * 60)
    print(f"\nStarted at: {datetime.now().strftime('%Y-%m-%d %H:%M:%S')}")

    all_listings = []

    # --- Cars.com ---
    try:
        cars_com_results = scrape_cars_com()
        all_listings.extend(cars_com_results)
    except Exception as e:
        print(f"\n[Cars.com] Error: {e}")
        print("  Continuing with other sources...")

    # --- Autotrader ---
    try:
        autotrader_results = scrape_autotrader()
        all_listings.extend(autotrader_results)
    except Exception as e:
        print(f"\n[Autotrader] Error: {e}")
        print("  Continuing with other sources...")

    # --- Craigslist ---
    try:
        craigslist_results = scrape_craigslist()
        all_listings.extend(craigslist_results)
    except Exception as e:
        print(f"\n[Craigslist] Error: {e}")

    # --- Deduplicate ---
    print(f"\nTotal raw listings: {len(all_listings)}")
    all_listings = deduplicate(all_listings)
    print(f"Unique listings after dedup: {len(all_listings)}")

    # --- Sort by price (lowest first, unknowns at end) ---
    def sort_key(listing):
        if listing.price:
            try:
                return float(listing.price.replace("$", "").replace(",", ""))
            except ValueError:
                return float("inf")
        return float("inf")

    all_listings.sort(key=sort_key)

    # --- Save ---
    save_to_csv(all_listings, OUTPUT_FILE)

    # --- Summary ---
    print("\n" + "=" * 60)
    print("  SUMMARY")
    print("=" * 60)

    sources = {}
    for listing in all_listings:
        src = listing.source or "Unknown"
        sources[src] = sources.get(src, 0) + 1

    for src, count in sorted(sources.items()):
        print(f"  {src}: {count} listings")

    print(f"\n  Total unique listings: {len(all_listings)}")
    print(f"  Results file: {OUTPUT_FILE}")
    print(f"\nFinished at: {datetime.now().strftime('%Y-%m-%d %H:%M:%S')}")


if __name__ == "__main__":
    main()
