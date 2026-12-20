import csv
import json
import logging
import os
import sys

import requests
from dotenv import load_dotenv

# ---------------------------------------------------------------------------
# Config
# ---------------------------------------------------------------------------

load_dotenv()

BASE_URL = "https://api.marketcheck.com/v2/search/car/active"

# ⚠️  sort_by: user spec says "deals_last_seen_at"; Marketcheck docs use
#    "last_seen_at". Swap below if your tier supports the former.
SORT_BY = "last_seen_at"

BASE_PARAMS: dict = {
    "make": "Volvo",
    "model": "XC40",
    "year": "2019-2021",
    "car_type": "used",
    "zip": "78701",
    "radius": 100,
    "rows": 49,
    "sort_by": SORT_BY,
    "sort_order": "desc",
}


CSV_FIELDS = [
    "id", "vin", "price", "miles", "year",
    "city", "state", "dealer_name", "last_seen_at", "vdp_url",
]

OUTPUT_JSON = "volvo_xc40_austin.json"
OUTPUT_CSV  = "volvo_xc40_austin.csv"

# ---------------------------------------------------------------------------
# Logging
# ---------------------------------------------------------------------------

logging.basicConfig(
    level=logging.INFO,
    format="%(asctime)s  %(levelname)-8s  %(message)s",
    datefmt="%Y-%m-%dT%H:%M:%S",
)
log = logging.getLogger(__name__)

# ---------------------------------------------------------------------------
# Fetch
# ---------------------------------------------------------------------------

def fetch_page(session: requests.Session, api_key: str, start: int) -> list[dict]:
    params = {**BASE_PARAMS, "api_key": api_key, "start": start}
    log.info("GET %s  start=%d rows=%d sort_by=%s", BASE_URL, start, BASE_PARAMS["rows"], SORT_BY)

    try:
        resp = session.get(BASE_URL, params=params, timeout=10)
    except requests.Timeout:
        log.error("Request timed out (start=%d)", start)
        raise

    if not resp.ok:
        log.error("HTTP %d for start=%d — body: %.300s", resp.status_code, start, resp.text)
        resp.raise_for_status()

    data = resp.json()
    listings = data.get("listings", [])
    log.info("Received %d listings (start=%d)", len(listings), start)
    return listings


def fetch_all(api_key: str) -> list[dict]:
    with requests.Session() as session:
        listings = fetch_page(session, api_key, start=0)
    log.info("Total listings collected: %d", len(listings))
    return listings

# ---------------------------------------------------------------------------
# Output
# ---------------------------------------------------------------------------

def save_json(listings: list[dict], path: str) -> None:
    with open(path, "w", encoding="utf-8") as f:
        json.dump(listings, f, indent=2, ensure_ascii=False)
    log.info("JSON written → %s  (%d bytes)", path, os.path.getsize(path))


def _extract_row(listing: dict) -> dict:
    """Flatten one listing to the CSV field set; log and skip bad rows."""
    row: dict = {}
    try:
        row["id"]          = listing.get("id", "")
        row["vin"]         = listing.get("vin", "")
        row["price"]       = listing.get("price", "")
        row["miles"]       = listing.get("miles", "")
        row["year"]        = listing.get("build", {}).get("year", "")
        row["city"]        = listing.get("city", "")
        row["state"]       = listing.get("state", "")
        row["dealer_name"] = listing.get("dealer", {}).get("name", "")
        row["last_seen_at"]= listing.get("last_seen_at", "")
        row["vdp_url"]     = listing.get("vdp_url", "")
    except (TypeError, AttributeError) as exc:
        log.warning("Skipping malformed listing id=%s — %s", listing.get("id", "?"), exc)
    return row


def save_csv(listings: list[dict], path: str) -> None:
    rows = [_extract_row(l) for l in listings if l]
    with open(path, "w", newline="", encoding="utf-8") as f:
        writer = csv.DictWriter(f, fieldnames=CSV_FIELDS)
        writer.writeheader()
        writer.writerows(rows)
    log.info("CSV written  → %s  (%d rows)", path, len(rows))

# ---------------------------------------------------------------------------
# Entry point
# ---------------------------------------------------------------------------

def main() -> None:
    api_key = os.getenv("MC_API_KEY", "").strip()
    if not api_key or api_key == "your_key_here":
        log.error("MC_API_KEY is not set. Add it to your .env file and retry.")
        sys.exit(1)

    listings = fetch_all(api_key)

    if not listings:
        log.warning("No listings returned — no output files written.")
        sys.exit(0)

    save_json(listings, OUTPUT_JSON)
    save_csv(listings, OUTPUT_CSV)


if __name__ == "__main__":
    main()
