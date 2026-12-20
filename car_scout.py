"""
car_scout.py — Multi-target SUV deal monitor.

Scans five vehicle targets via Marketcheck, enforces hard price/mileage filters,
scores deals, and sends Telegram alerts only for genuinely good finds. Edits
existing alerts on price drops. Respects a 12-call/day API budget via a
persistent offset pointer per target. Per-chat message IDs are stored so edits
reach every recipient correctly.
"""

import csv
import html
import json
import logging
import os
import sqlite3
import sys
from datetime import date, datetime, timezone

import requests
from dotenv import load_dotenv

# ---------------------------------------------------------------------------
# Config
# ---------------------------------------------------------------------------

load_dotenv()

BASE_URL     = "https://api.marketcheck.com/v2/search/car/active"
TELEGRAM_API = "https://api.telegram.org/bot{token}/{method}"

MAX_PRICE         = 25_000
MAX_MILES         = 70_000
ROWS_PER_CALL     = 49
DAILY_CALL_BUDGET = 12
NOTIFY_THRESHOLD  = 0.20   # avg 20% headroom across price+mileage margins
SORT_BY           = "last_seen_at"
ZIP_CODE          = "78701"
RADIUS            = 100

SEARCH_TARGETS = [
    {"key": "lexus_rx450h",              "make": "Lexus",      "model": "RX 450h",        "year": "2016-2020"},
    {"key": "volvo_xc40",                "make": "Volvo",      "model": "XC40",            "year": "2019-2022"},
    {"key": "landrover_discovery_sport", "make": "Land Rover", "model": "Discovery Sport", "year": "2017-2022"},
    {"key": "jaguar_fpace",              "make": "Jaguar",     "model": "F-PACE",          "year": "2017-2022"},
    {"key": "jaguar_epace",              "make": "Jaguar",     "model": "E-PACE",          "year": "2018-2022"},
]

DB_PATH     = "car_scout.db"
STATE_PATH  = "scan_state.json"
OUTPUT_JSON = "matches.json"
OUTPUT_CSV  = "matches.csv"

CSV_FIELDS = [
    "vin", "make", "model", "year", "price", "miles", "deal_score",
    "city", "state", "dealer_name", "last_seen_at", "vdp_url",
]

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
# Database
# ---------------------------------------------------------------------------

def init_db() -> sqlite3.Connection:
    conn = sqlite3.connect(DB_PATH)
    conn.row_factory = sqlite3.Row
    conn.executescript("""
        CREATE TABLE IF NOT EXISTS seen_vins (
            vin           TEXT PRIMARY KEY,
            first_seen_at TEXT NOT NULL,
            price         REAL,
            miles         INTEGER,
            last_seen_at  TEXT
        );

        CREATE TABLE IF NOT EXISTS vin_messages (
            vin        TEXT    NOT NULL,
            chat_id    TEXT    NOT NULL,
            message_id INTEGER NOT NULL,
            PRIMARY KEY (vin, chat_id),
            FOREIGN KEY (vin) REFERENCES seen_vins(vin)
        );
    """)
    conn.commit()
    return conn


def db_get_vin(conn: sqlite3.Connection, vin: str) -> sqlite3.Row | None:
    return conn.execute("SELECT * FROM seen_vins WHERE vin = ?", (vin,)).fetchone()


def db_get_message(conn: sqlite3.Connection, vin: str, chat_id: str) -> int | None:
    row = conn.execute(
        "SELECT message_id FROM vin_messages WHERE vin = ? AND chat_id = ?", (vin, chat_id)
    ).fetchone()
    return row["message_id"] if row else None


def upsert_vin(conn: sqlite3.Connection, vin: str, price: float, miles: int, is_new: bool) -> None:
    now = datetime.now(timezone.utc).isoformat()
    if is_new:
        conn.execute(
            "INSERT INTO seen_vins (vin, first_seen_at, price, miles, last_seen_at) VALUES (?, ?, ?, ?, ?)",
            (vin, now, price, miles, now),
        )
    else:
        conn.execute(
            "UPDATE seen_vins SET price = ?, miles = ?, last_seen_at = ? WHERE vin = ?",
            (price, miles, now, vin),
        )
    conn.commit()


def upsert_message(conn: sqlite3.Connection, vin: str, chat_id: str, message_id: int) -> None:
    conn.execute(
        "INSERT INTO vin_messages (vin, chat_id, message_id) VALUES (?, ?, ?)"
        " ON CONFLICT(vin, chat_id) DO UPDATE SET message_id = excluded.message_id",
        (vin, chat_id, message_id),
    )
    conn.commit()

# ---------------------------------------------------------------------------
# Persistent pointer
# ---------------------------------------------------------------------------

def load_state() -> dict:
    if not os.path.exists(STATE_PATH):
        return {}
    with open(STATE_PATH, encoding="utf-8") as f:
        return json.load(f)


def save_state(state: dict) -> None:
    with open(STATE_PATH, "w", encoding="utf-8") as f:
        json.dump(state, f, indent=2)


def get_offset(state: dict, key: str) -> int:
    today = date.today().isoformat()
    entry = state.get(key, {})
    if entry.get("date") != today:
        return 0  # new day — reset
    return entry.get("offset", 0)


def set_offset(state: dict, key: str, offset: int) -> None:
    state[key] = {"offset": offset, "date": date.today().isoformat()}

# ---------------------------------------------------------------------------
# Fetch
# ---------------------------------------------------------------------------

def fetch_page(
    session: requests.Session,
    api_key: str,
    target: dict,
    start: int,
) -> list[dict]:
    params = {
        "api_key":    api_key,
        "make":       target["make"],
        "model":      target["model"],
        "year":       target["year"],
        "car_type":   "used",
        "zip":        ZIP_CODE,
        "radius":     RADIUS,
        "rows":       ROWS_PER_CALL,
        "sort_by":    SORT_BY,
        "sort_order": "desc",
        "start":      start,
    }
    log.info("Fetching %s %s (start=%d)", target["make"], target["model"], start)

    try:
        resp = session.get(BASE_URL, params=params, timeout=10)
    except requests.Timeout:
        log.error("Timeout fetching %s (start=%d)", target["key"], start)
        raise

    # 422 means start > num_found — treat as exhausted, not a hard error
    if resp.status_code == 422:
        log.info("Offset %d exceeds available results for %s — target exhausted", start, target["key"])
        return []

    if not resp.ok:
        log.error("HTTP %d for %s (start=%d) — %.300s", resp.status_code, target["key"], start, resp.text)
        resp.raise_for_status()

    listings = resp.json().get("listings", [])
    log.info("Received %d listings for %s", len(listings), target["key"])
    return listings

# ---------------------------------------------------------------------------
# Filter & scoring
# ---------------------------------------------------------------------------

def filter_listings(listings: list[dict], target: dict) -> list[dict]:
    qualified = []
    dropped = 0
    for listing in listings:
        price = listing.get("price") or 0
        miles = listing.get("miles") or 0
        if price and miles and price < MAX_PRICE and miles < MAX_MILES:
            listing["_make"] = target["make"]
            listing["_model"] = target["model"]
            qualified.append(listing)
        else:
            dropped += 1
    if dropped:
        log.info("Dropped %d listings (price/mileage out of range) for %s", dropped, target["key"])
    return qualified


def compute_deal_score(listing: dict) -> float:
    price = listing.get("price", 0) or 0
    miles = listing.get("miles", 0) or 0
    if not price or not miles:
        return 0.0
    return ((MAX_PRICE - price) / MAX_PRICE + (MAX_MILES - miles) / MAX_MILES) / 2

# ---------------------------------------------------------------------------
# Telegram
# ---------------------------------------------------------------------------

def _tg_url(token: str, method: str) -> str:
    return TELEGRAM_API.format(token=token, method=method)


def _build_message(listing: dict, score: float, prefix: str) -> str:
    year    = html.escape(str(listing.get("build", {}).get("year", "?")))
    make    = html.escape(listing.get("_make", ""))
    model   = html.escape(listing.get("_model", ""))
    price   = listing.get("price", 0)
    miles   = listing.get("miles", 0)
    vin     = html.escape(listing.get("vin", "N/A"))
    vdp_url = html.escape(listing.get("vdp_url", ""))
    return (
        f"{prefix}\n"
        f"Model: {year} {make} {model} | Price: ${price:,.0f}\n"
        f"Mileage: {miles:,.0f} miles | Deal Score: {score:.0%} below threshold\n"
        f"VIN: {vin}\n"
        f"🔗 {vdp_url}"
    )


def send_alert(token: str, chat_id: str, listing: dict, score: float) -> int | None:
    text = _build_message(listing, score, "🚗 <b>New High-Value Match!</b>")
    try:
        resp = requests.post(
            _tg_url(token, "sendMessage"),
            json={"chat_id": chat_id, "text": text, "parse_mode": "HTML"},
            timeout=10,
        )
        if not resp.ok:
            log.error("Telegram sendMessage failed (chat=%s): %d — %.200s", chat_id, resp.status_code, resp.text)
            return None
        msg_id = resp.json()["result"]["message_id"]
        log.info("Alert sent to chat %s (msg_id=%d) for VIN %s", chat_id, msg_id, listing.get("vin"))
        return msg_id
    except requests.Timeout:
        log.error("Telegram sendMessage timed out (chat=%s, VIN=%s)", chat_id, listing.get("vin"))
        return None


def edit_alert(token: str, chat_id: str, msg_id: int, listing: dict, score: float) -> None:
    text = _build_message(listing, score, "📉 <b>Price Drop Detected!</b>")
    try:
        resp = requests.post(
            _tg_url(token, "editMessageText"),
            json={"chat_id": chat_id, "message_id": msg_id, "text": text, "parse_mode": "HTML"},
            timeout=10,
        )
        if not resp.ok:
            log.warning("Telegram editMessageText failed (chat=%s, msg=%d): %d — %.200s",
                        chat_id, msg_id, resp.status_code, resp.text)
        else:
            log.info("Alert edited in chat %s (msg_id=%d) for VIN %s", chat_id, msg_id, listing.get("vin"))
    except requests.Timeout:
        log.error("Telegram editMessageText timed out (chat=%s, VIN=%s)", chat_id, listing.get("vin"))

# ---------------------------------------------------------------------------
# Output
# ---------------------------------------------------------------------------

def save_json(listings: list[dict], path: str) -> None:
    with open(path, "w", encoding="utf-8") as f:
        json.dump(listings, f, indent=2, ensure_ascii=False)
    log.info("JSON written → %s  (%d bytes)", path, os.path.getsize(path))


def _extract_row(listing: dict) -> dict:
    try:
        return {
            "vin":          listing.get("vin", ""),
            "make":         listing.get("_make", ""),
            "model":        listing.get("_model", ""),
            "year":         listing.get("build", {}).get("year", ""),
            "price":        listing.get("price", ""),
            "miles":        listing.get("miles", ""),
            "deal_score":   f"{compute_deal_score(listing):.2f}",
            "city":         listing.get("city", ""),
            "state":        listing.get("state", ""),
            "dealer_name":  listing.get("dealer", {}).get("name", ""),
            "last_seen_at": listing.get("last_seen_at", ""),
            "vdp_url":      listing.get("vdp_url", ""),
        }
    except (TypeError, AttributeError) as exc:
        log.warning("Skipping malformed listing VIN=%s — %s", listing.get("vin", "?"), exc)
        return {}


def save_csv(listings: list[dict], path: str) -> None:
    rows = [r for listing in listings if (r := _extract_row(listing))]
    with open(path, "w", newline="", encoding="utf-8") as f:
        writer = csv.DictWriter(f, fieldnames=CSV_FIELDS)
        writer.writeheader()
        writer.writerows(rows)
    log.info("CSV written  → %s  (%d rows)", path, len(rows))

# ---------------------------------------------------------------------------
# Entry point
# ---------------------------------------------------------------------------

def main() -> None:
    api_key  = os.getenv("MC_API_KEY", "").strip()
    tg_token = os.getenv("BOT_TOKEN", "").strip()
    tg_chat  = os.getenv("CHAT_ID", "").strip()

    missing = [k for k, v in [("MC_API_KEY", api_key), ("BOT_TOKEN", tg_token), ("CHAT_ID", tg_chat)] if not v]
    if missing:
        log.error("Missing required env vars: %s — set them in .env and retry.", ", ".join(missing))
        sys.exit(1)

    chat_ids = [c.strip() for c in tg_chat.split(",") if c.strip()]

    conn  = init_db()
    state = load_state()
    calls_left  = DAILY_CALL_BUDGET
    all_matches: list[dict] = []

    with requests.Session() as session:
        for target in SEARCH_TARGETS:
            if calls_left <= 0:
                log.warning("Daily API call budget exhausted — remaining targets deferred to next run.")
                break

            offset   = get_offset(state, target["key"])
            listings = fetch_page(session, api_key, target, start=offset)
            calls_left -= 1
            log.info("Calls remaining today: %d", calls_left)

            set_offset(state, target["key"], offset + len(listings))

            if not listings:
                continue

            qualified = filter_listings(listings, target)
            all_matches.extend(qualified)

            for listing in qualified:
                vin   = listing.get("vin", "").strip()
                price = listing.get("price") or 0
                miles = listing.get("miles") or 0

                if not vin:
                    log.warning("Listing missing VIN — skipping")
                    continue

                existing = db_get_vin(conn, vin)
                if existing:
                    stored_price = existing["price"] or 0
                    if stored_price and price and price < stored_price * 0.95:
                        log.info("Price drop for VIN %s: $%,.0f → $%,.0f", vin, stored_price, price)
                        for cid in chat_ids:
                            msg_id = db_get_message(conn, vin, cid)
                            if msg_id:
                                edit_alert(tg_token, cid, msg_id, listing, compute_deal_score(listing))
                    else:
                        log.info("Already seen VIN %s (stored=$%,.0f, cur=$%,.0f) — no alert", vin, stored_price, price)
                    upsert_vin(conn, vin, price, miles, is_new=False)
                else:
                    upsert_vin(conn, vin, price, miles, is_new=True)
                    score = compute_deal_score(listing)
                    if score >= NOTIFY_THRESHOLD:
                        log.info("Deal score %.2f ≥ threshold for VIN %s — sending alert", score, vin)
                        for cid in chat_ids:
                            msg_id = send_alert(tg_token, cid, listing, score)
                            if msg_id:
                                upsert_message(conn, vin, cid, msg_id)
                    else:
                        log.info("Deal score %.2f below threshold for VIN %s — logged, no alert", score, vin)

    conn.close()
    save_state(state)

    if all_matches:
        save_json(all_matches, OUTPUT_JSON)
        save_csv(all_matches, OUTPUT_CSV)
    else:
        log.warning("No qualifying listings found this run — output files not written.")

    log.info("Done. API calls used this run: %d", DAILY_CALL_BUDGET - calls_left)


if __name__ == "__main__":
    main()
