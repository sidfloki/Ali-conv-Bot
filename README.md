# Ali Telegram Text-to-Speech Bot (`@Ali_conv_txt_to_voix_bot`)

Production-ready Python Telegram TTS bot powered by **ElevenLabs API v1**, **SQLite** persistence, a **forced channel subscription gate** (`@txttospeechali`), an inline **Telegram Admin Panel**, and a protected **Flask `/admin` dashboard + `/health` endpoint** designed for Render Free Web Services.

---

## Features

- **Forced Subscription Gate (`@txttospeechali`)**:
  - Verifies membership via Telegram `getChatMember` before allowing any command, menu action, or TTS conversion.
  - Shows the Arabic subscription gate message with an open-channel button (`https://t.me/txttospeechali`) and a **"تحقق من الاشتراك"** verification button.
- **Full ElevenLabs API v1 Integration**:
  - **TTS (`POST /v1/text-to-speech/{voice_id}`)**: Converts text to MP3 audio files sent directly in Telegram.
  - **Safe Long-Text Chunking**: Automatically splits long messages along paragraph, sentence, and whitespace boundaries.
  - **Voices (`GET /v1/voices`)**: Paginated inline selector with per-user persistence and audio preview support.
  - **Models (`GET /v1/models`)**: Supports `eleven_multilingual_v2`, `eleven_flash_v2_5`, `eleven_turbo_v2_5`, and other account TTS models.
  - **Voice Settings**: Interactive inline controls for `stability`, `similarity_boost`, `style`, `use_speaker_boost`, plus quick presets.
  - **Quota & Account (`GET /v1/user/subscription`, `GET /v1/user`)**: Live character usage, limits, tier, and reset date.
  - **Per-User Stats & History**: Tracks conversions, characters consumed, and recent TTS history in SQLite (`data/bot.db`).
- **Admin Panel (Telegram `/admin` + Protected Web `/admin`)**:
  - Total/active/banned user counts, total conversions & characters consumed.
  - Interactive broadcast to all non-banned users with delivery summary.
  - Ban / Unban users by numeric ID or `@username`.
  - View/update required channel and toggle forced subscription ON/OFF.
  - Quick ElevenLabs quota & API latency health check.
  - Protected Flask `/admin` web page (HTTP Basic Auth or `?token=...` / `X-Admin-Token` header) + `/health` endpoint on `$PORT`.

---

## Important Pre-Launch Setup

### 1. Make the Bot a Channel Admin
For Telegram's `getChatMember` API to verify subscribers in `@txttospeechali`, **add `@Ali_conv_txt_to_voix_bot` as an Administrator** in `@txttospeechali` (minimal permission such as posting or inviting is sufficient).

### 2. Configure Your Admin ID
Find your numeric Telegram ID by messaging `@Ali_conv_txt_to_voix_bot` with `/myid`, then either:
- Set `ADMIN_IDS=<your_numeric_id>` in `.env` or Render Environment Variables, **or**
- Send `/setadmin <ADMIN_SETUP_KEY>` inside the bot if no admin is configured yet.

### 3. Security Note for Public GitHub Repositories
Fallback credentials are wired into `config.py` and `render.yaml` for out-of-the-box setup. If you push to a **public** GitHub repository, GitHub Secret Scanning / Telegram / ElevenLabs may flag or revoke exposed keys. **Recommended:**
- Push to a **Private** GitHub repository, **or**
- Rotate your Telegram/ElevenLabs keys, keep placeholders in code, and set `TELEGRAM_BOT_TOKEN`, `ELEVENLABS_API_KEY`, `ADMIN_WEB_PASSWORD`, and `ADMIN_WEB_TOKEN` exclusively in Render's **Environment** tab.

---

## Project Structure

```text
.
├── bot.py                  # Main entrypoint (Flask WSGI `app` + crash-safe polling thread)
├── config.py               # Environment config loader with defaults
├── database.py             # Thread-safe SQLite persistence (users, history, settings, states)
├── elevenlabs_service.py   # ElevenLabs API v1 client, caching, and safe text chunker
├── handlers.py             # Telegram commands, forced-sub gate, menus, TTS pipeline, admin UI
├── web_server.py           # Flask /health and protected /admin web dashboard + log viewer
├── requirements.txt        # Python dependencies
├── render.yaml             # Render Blueprint (Free Web Service)
├── .env.example            # Example environment variables
├── .gitignore              # Ignores data/, __pycache__/, .env, etc.
└── tests/
    └── test_bot.py         # Automated unit & integration tests
```

---

## Run Locally

### Windows (PowerShell)
```powershell
python -m venv .venv
.\.venv\Scripts\Activate.ps1
pip install -r requirements.txt
Copy-Item .env.example .env
python bot.py
```

### Linux / macOS
```bash
python3 -m venv .venv
source .venv/bin/activate
pip install -r requirements.txt
cp .env.example .env
python bot.py
```

Open:
- Health check: `http://localhost:10000/health`
- Web Admin Panel: `http://localhost:10000/admin` (or `http://localhost:10000/admin?token=ali-tts-admin-token-2026`)

Run tests:
```bash
python -m unittest discover -s tests -v
```

---

## Push to GitHub

1. Create a new repository on GitHub (recommended: **Private** repository).
2. From the project folder, run:

```bash
git init
git add .
git commit -m "Initial commit: Telegram ElevenLabs TTS bot for Render"
git branch -M main
git remote add origin https://github.com/<YOUR_USERNAME>/<YOUR_REPO>.git
git push -u origin main
```

---

## Deploy on Render (Free Web Service)

### Option A: Blueprint Deploy (`render.yaml`) — Recommended
1. Go to [Render Dashboard](https://dashboard.render.com/) -> **New +** -> **Blueprint**.
2. Connect your GitHub account and select `<YOUR_REPO>`.
3. Render detects `render.yaml` (`ali-telegram-tts-bot`, Free plan). Click **Apply**.
4. Once created, open the service -> **Environment** tab:
   - Add your Telegram numeric ID to `ADMIN_IDS` (e.g., `123456789`).
   - Check the auto-generated `ADMIN_WEB_PASSWORD` and `ADMIN_WEB_TOKEN` values (or set your own).
5. Save changes (Render restarts automatically).

### Option B: Manual Web Service Setup
1. In Render Dashboard -> **New +** -> **Web Service** -> select `<YOUR_REPO>`.
2. Set:
   - **Runtime**: `Python 3`
   - **Instance Type**: `Free`
   - **Build Command**: `pip install -r requirements.txt`
   - **Start Command**: `gunicorn --workers 1 --threads 4 --bind 0.0.0.0:$PORT bot:app`
   - **Health Check Path**: `/health`
3. Add Environment Variables (`ADMIN_IDS`, `ADMIN_WEB_USER`, `ADMIN_WEB_PASSWORD`, `ADMIN_WEB_TOKEN`, and optionally override `TELEGRAM_BOT_TOKEN` / `ELEVENLABS_API_KEY`).
4. Click **Create Web Service**.

> **Important:** Always keep `--workers 1` in Gunicorn so only one Telegram long-polling loop runs at a time (multiple workers cause `409 Conflict` errors from Telegram).

### Keep Render Free Service Awake
Render Free Web Services spin down after 15 minutes without inbound HTTP traffic (which pauses background polling). To keep the bot responsive 24/7:
- Create a free monitor on [UptimeRobot](https://uptimerobot.com/) or cron-job.org pinging `https://<your-service>.onrender.com/health` every **5–10 minutes**.

> **Note on Persistence:** Render's Free tier uses an ephemeral disk, so `data/bot.db` persists across idle sleep/wake within the same instance lifecycle, but resets on fresh redeploys. Attach a persistent disk (or switch to external Postgres) if you require permanent history across deploys.
