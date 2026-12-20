# car_scout

Monitors Marketcheck for used SUV listings around a target ZIP, filters by price
and mileage, scores deals, and pushes Telegram alerts for strong matches. Edits
prior alerts in place when a watched VIN's price drops.

## Tech stack

- Python 3.10+
- [Marketcheck API](https://www.marketcheck.com/apis) — listing data
- [Telegram Bot API](https://core.telegram.org/bots/api) — alert delivery
- SQLite — VIN dedup + per-chat message ID tracking
- JSON file — daily pagination pointer per target
- `requests`, `python-dotenv`

## Setup

1. **Get API credentials:**
   - Marketcheck API key — sign up at marketcheck.com
   - Telegram bot token — create a bot via [@BotFather](https://t.me/BotFather)
   - Telegram chat ID(s) — your personal/group ID; comma-separate for multiple recipients

2. **Configure environment:**
   ```bash
   cp .env.example .env
   # edit .env and fill in MC_API_KEY, BOT_TOKEN, CHAT_ID
   ```

3. **Install dependencies:**
   ```bash
   pip install -r requirements.txt
   ```

4. **Run:**
   ```bash
   python car_scout.py
   ```

Intended to be run on a schedule (cron, launchd, etc.). Respects a 12-call/day
API budget and resumes pagination across runs via `scan_state.json`.
