# BTC Instagram Story Bot

Production-ready Python automation bot that fetches real-time Bitcoin prices in **USD** and **Iranian Toman / Rial (`IRT` / `IRR`)**, renders them onto a custom Story template with dual-script typography (`en_font_path` + `fa_font_path`) and Jalali date/time, and publishes Stories to Instagram on a jittered `Asia/Tehran` schedule.

Includes **both** a pure headless CLI/daemon mode (for Ubuntu `systemd` or Windows Task Scheduler) and a **native Windows Desktop GUI** (`--gui`, built with Tkinter + Pillow) featuring an interactive coordinate placer, live Story preview, recent slot history, and real-time event logging.

---

## Key Features

- **Multi-Source Resilient Price Fetching (`price_fetcher.py`)**
  - **USD:** CoinGecko (primary) → Kraken Public Ticker (secondary) → Binance Spot (tertiary), with configurable timeouts, retries, exponential backoff, and sanity bounds.
  - **IRT / IRR:** Wallex `BTCTMN` (primary) → Nobitex `btc-rls` (secondary), automatic Rial/Toman normalization, and strict 3-digit comma grouping from the right in both Latin and Persian digits.
  - Supports `"usd"`, `"irt"`, and `"both"` via `price_mode` in `config.json`.

- **Dual-Font Left-Aligned Story Renderer (`image_generator.py`)**
  - Uses `Pillow`, `jdatetime`, `arabic-reshaper`, and `python-bidi` for crisp RTL Persian text and LTR numeric ordering (`۱۲۰,۵۰۰,۰۰۰ تومان`, `۱۴۰۵/۰۹/۲۶ - ۱۷:۴۵`).
  - Splits mixed strings into English/ASCII runs (`en_font_path`) and Persian/Arabic runs (`fa_font_path`) aligned on a shared typographic baseline (`font.getmetrics()`), anchored accurately to `(left_x, center_y)`.
  - Preserves `9:16` Story aspect ratio (`target_aspect_ratio: "original"` or `"9:16"`) and deletes temporary JPEGs immediately after Story upload succeeds.

- **Hardened Instagram Story Pipeline (`instagram_client.py`)**
  - Modern Android device fingerprint (`Samsung Galaxy S24 Ultra / SM-S928B`, Android 14) synced dynamically with `instagrapi`'s newer `app_version`/`version_code` when available.
  - Atomic `SessionStore` (`data/session.json`, `0600` permissions) supporting interactive password login (2FA & Email/SMS challenges) and `sessionid` cookie initialization—never triggers automatic password re-login on transient errors.
  - Built-in compatibility shims for `password_publickeys()` fallback (`POST /api/v1/qe/sync/` + `shared_data`) and deprecated `/api/v1/qe/expose/` 404 telemetry.
  - Dedicated `http://` / `socks5://` proxy support, randomized pre-upload warm-up reads, and a safety circuit breaker (`ChallengeRequired`, `LoginRequired`, `FeedbackRequired`, `PleaseWaitFewMinutes`) that halts posting and alerts Telegram.

- **Jittered Scheduler & SQLite Crash Recovery (`database.py` & `main.py`)**
  - Locked strictly to `Asia/Tehran` via `zoneinfo`.
  - Generates daily slots at `00:05` with zero cumulative drift (`base_hour` ± `jitter_minutes`) and atomic `PENDING -> RUNNING` claiming to prevent duplicate Stories.
  - Recovers stale `RUNNING` slots after crashes and honors `catch_up_window_minutes` after restarts.

- **Native Windows Desktop Control Panel (`gui_app.py`)**
  - Dark Swiss-minimalist Tkinter interface (`python main.py --gui` or `start_gui.bat`).
  - Interactive template canvas to click/drag `(left_x, center_y)` coordinates visually, native color picker, template/font file importers, live Test Render preview, SQLite Recent Stories table, real-time log stream, scheduler controls, and `.env` / `config.json` editors.

---

## Project Structure

```text
btc-post-ig-bot/
├── main.py               # Entry point, CLI flags, APScheduler & crash recovery
├── gui_app.py            # Native Windows Desktop GUI (--gui)
├── instagram_client.py   # Staged Instagram Story pipeline & anti-ban hardening
├── price_fetcher.py      # USD (CoinGecko/Kraken/Binance) & IRT (Wallex/Nobitex)
├── image_generator.py    # Pillow dual-font RTL/LTR Story image renderer
├── database.py           # WAL-mode SQLite persistence (scheduled_posts)
├── notifier.py           # Telegram Bot API admin alerting client
├── config.json           # Hot-reloadable schedule, price_mode, layout & fonts
├── .env.example          # Environment credentials template
├── start_gui.bat         # Windows one-click GUI launcher
├── btc-bot.service       # Linux systemd unit for 24/7 headless execution
├── requirements.txt      # Python dependencies
└── assets/               # Story template image & .ttf/.otf font files
```

---

## Quick Start

### 1. Install Dependencies

Requires **Python 3.10+** (tested on Python 3.12).

```bash
git clone https://github.com/fireman-developer/btc-instagram-story-bot.git
cd btc-instagram-story-bot
python -m venv .venv
```

**Windows (PowerShell):**
```powershell
.\.venv\Scripts\Activate.ps1
pip install -r requirements.txt
```

**Ubuntu / Linux:**
```bash
source .venv/bin/activate
pip install -r requirements.txt
```

### 2. Configure Credentials (`.env`) & Layout (`config.json`)

```bash
cp .env.example .env
```

Fill `.env` with your credentials (`IG_USERNAME`, `IG_PASSWORD`, optional `PROXY_URL`, `TELEGRAM_BOT_TOKEN`, `TELEGRAM_ADMIN_CHAT_ID`), and place your Story template at `assets/template.png` along with your fonts in `assets/fonts/`.

---

## Usage Modes

### Windows Desktop GUI (Recommended for Windows Server)
```powershell
python main.py --gui
# or double-click start_gui.bat
```

### Headless CLI Modes (Windows & Linux)
```bash
# 1. Test live price fetch & Story image rendering (writes to data/temp/, does not touch Instagram)
python main.py --test-render

# 2. Initialize persistent data/session.json interactively (supports 2FA & Email/SMS challenges)
python main.py --login-only

# 3. Publish one Story immediately and delete temp image on success
python main.py --run-now

# 4. Run 24/7 headless scheduler daemon (no GUI)
python main.py
```

---

## Production Deployment on Ubuntu (`systemd`)

```bash
sudo cp btc-bot.service /etc/systemd/system/btc-bot.service
sudo systemctl daemon-reload
sudo systemctl enable --now btc-bot.service
journalctl -u btc-bot.service -f
```

---

## Disclaimer

This project uses the unofficial Instagram Private API (`instagrapi`). Automate responsibly, use a clean residential/ISP proxy when running on datacenter servers, and comply with Instagram's Terms of Service.

## License

MIT License — see [LICENSE](LICENSE).
