# InstaBot — Self-Hosted Instagram Reels & Photo Scheduler

A lightweight, self-hosted server bot that publishes **Reels** and **Photos** to Instagram on schedule using the **official Instagram Graph API**, managed through a modern **web dashboard**.

## Features

- **Official Instagram Graph API**: Supports both `graph.facebook.com` (Facebook Login) and `graph.instagram.com` (Instagram Login).
- **Reels & Photos**:
  - Photos (`.jpg`, `.jpeg`, `.png`, `.webp`) are automatically converted to JPEG (required by Instagram Graph API) with EXIF orientation correction.
  - Reels (`.mp4`, `.mov`) support custom cover images, thumbnail offset (`thumb_offset`), and `share_to_feed`.
- **Visual Web Dashboard**:
  - Drag-and-drop upload with live image/video preview.
  - Caption editor with character & hashtag counters (`2200` chars / `30` hashtags).
  - Queue filters (`All`, `Scheduled`, `Publishing`, `Published`, `Failed`, `Cancelled`).
  - Interactive monthly **Calendar** view.
  - Edit, Publish Now, Retry, Cancel, Delete, and per-post Activity Logs.
  - Settings page with **Test Connection & Daily Quota** check and Scheduler Pause/Resume toggle.
- **Built for Servers**:
  - SQLite persistence (WAL mode) with automatic recovery if the server restarts mid-publish (resumes existing IG containers instead of duplicating posts).
  - Automatic retries with exponential backoff for transient Meta API / network errors.
  - Signed expiring public media URLs (`/media/{expires_at}/{sig}/{filename}`) so Meta can download files without exposing your dashboard.
  - Optional password login with brute-force rate limiting, signed HttpOnly session cookies, and baseline security headers.
  - Non-blocking `Publish Now` with tracked background tasks (waits briefly up to `PUBLISH_NOW_WAIT_SECONDS`, then finishes in background).
  - SQLite-safe online backup script ([scripts/backup.py](scripts/backup.py)).
  - Optional email notification each time a post is published (SMTP).
  - **Dry Run Mode** (`DRY_RUN=true`) so you can test the entire workflow locally before going live.
  - Ready-to-run **Dockerfile** and **docker-compose.yml**.

---

## Quick Start (Local / Dry Run)

1. Create a virtual environment and install dependencies:
   ```bash
   python -m venv .venv
   # Windows:
   .venv\Scripts\activate
   # Linux/macOS:
   source .venv/bin/activate

   pip install -r requirements.txt
   ```

2. Copy `.env.example` to `.env`:
   ```bash
   cp .env.example .env
   ```
   By default, `DRY_RUN=true` so you can immediately test uploading, scheduling, calendar, and simulated publishing.

3. Start the server:
   ```bash
   uvicorn app.main:app --host 0.0.0.0 --port 8000 --reload
   ```

4. Open **http://localhost:8000** in your browser.

---

## Deploying to Your Server (Docker)

1. Copy the project to your server and create `.env`:
   ```bash
   cp .env.example .env
   ```
2. Edit `.env` with your real settings:
   - `DRY_RUN=false`
   - `IG_USER_ID=...`
   - `IG_ACCESS_TOKEN=...`
   - `IG_API_HOST=graph.facebook.com` (or `graph.instagram.com`)
   - `PUBLIC_BASE_URL=https://instabot.yourdomain.com`
   - `TIMEZONE=Asia/Kolkata` (or your IANA timezone)
   - `DASHBOARD_USERNAME=admin`
   - `DASHBOARD_PASSWORD=your-strong-password`
   - `COOKIE_SECURE=true`
3. Start with Docker Compose:
   ```bash
   docker compose up -d --build
   ```
   All database records and uploaded media persist in `./data/`.

   - **Important (single-worker constraint):** Run with `--workers 1` (default in `Dockerfile` and `deploy/instabot.service.example`). SQLite, the background scheduler, and login rate limiting are in-process.
   - **Reverse proxy headers:** When behind a trusted local proxy (Caddy/Nginx), you can pass `--proxy-headers --forwarded-allow-ips=127.0.0.1` to `uvicorn` so login rate limiting sees real client IPs.

4. Put an HTTPS reverse proxy in front of `127.0.0.1:8000` (required so Meta's servers can download your photos/Reels from `PUBLIC_BASE_URL`):
   - **Caddy (easiest)**: see [deploy/Caddyfile.example](deploy/Caddyfile.example).
   - **Cloudflare Tunnel**: run `cloudflared tunnel --url http://127.0.0.1:8000` or configure a named tunnel pointing to `http://127.0.0.1:8000`.
   - **Nginx**: proxy `/` to `http://127.0.0.1:8000` and set `client_max_body_size 110M;`.

5. Without Docker, you can run it directly using [deploy/instabot.service.example](deploy/instabot.service.example).

---

## Setting Up the Official Instagram Graph API

1. Make sure your Instagram account is a **Business** or **Creator** account (switch in Instagram app → Settings → Account type and tools).
2. Create an app at [developers.facebook.com](https://developers.facebook.com) and add the **Instagram** product.
3. Grant the publishing permissions:
   - `instagram_basic`
   - `instagram_content_publish`
   - (If using Facebook Login, also link your IG account to a Facebook Page and include `pages_show_list` / `pages_read_engagement`.)
4. Generate a **long-lived access token** and note your **Instagram User ID**.
5. Paste `IG_USER_ID` and `IG_ACCESS_TOKEN` into `.env`, restart InstaBot, open **Settings**, and click **Test Connection** to confirm your account name and daily publishing quota.

> **Important:** Long-lived Meta tokens typically expire after **60 days** (unless using a System User token in Business Manager). Refresh the token before it expires and update `.env` + restart.

---

## Instagram Media Requirements

- **Photos**: JPEG (InstaBot automatically converts PNG/WebP to JPEG), max 8 MB, aspect ratio between `4:5` and `1.91:1` (validated server-side).
- **Reels**: MP4 or MOV (H.264/HEVC video + AAC audio), max 100 MB (adjustable via `MAX_VIDEO_MB`), duration 3s–15min, `9:16` vertical recommended. Container headers are always validated; codec and duration checks run automatically when `ffprobe` is installed (included in the Docker image).
- **Editing Reel Covers**: `PATCH /api/posts/{id}` accepts `multipart/form-data` with `cover` to replace a Reel's custom cover image, or `clear_cover=true` (JSON or multipart) to remove it. Editing content fields on a queued post with an existing container clears the stale `ig_container_id`.
- **Captions**: Max 2,200 characters, max 30 hashtags (enforced server-side).
- **Daily Limit**: Instagram Graph API enforces a rolling 24-hour publishing limit (typically 50–100 posts/day depending on account). Check your exact limit under **Settings → Test Connection**.

---

## Email Notifications

Set these in `.env` and restart to get an email each time a post is published:

```bash
EMAIL_NOTIFICATIONS_ENABLED=true
SMTP_HOST=smtp.gmail.com
SMTP_PORT=587
SMTP_USERNAME=you@gmail.com
SMTP_PASSWORD=your-16-character-app-password
NOTIFY_EMAIL_TO=you@gmail.com
```

Gmail requires an [App Password](https://myaccount.google.com/apppasswords), not your normal password. Check the setup with **Settings → Send Test Email**. Emails are sent in the background; a failed email is recorded in the post's activity log and never affects the post itself.

---

## Website

InstaBot can show chosen posts on the community website. Set these in `.env` and restart:

```bash
WEBSITE_URL=https://your-site.vercel.app
WEBSITE_SYNC_SECRET=the-same-long-random-value-as-on-the-website
```

Each post then has a **Show on website** choice: **Don't show**, **Learn in a minute** (reels only) or **Weekly update**, with a website title and an optional summary. You can change it at any time, including after the post is published.

- The website is updated right after a post is published, and again whenever you change or delete a post that is on it.
- It shows the newest 3 Learn in a minute reels and the newest 4 weekly updates.
- If an update fails, InstaBot tries again after 1 minute, then less often, up to once an hour. Publishing to Instagram is never affected.
- **Settings → Update website** sends the current list right away.
- InstaBot always sends its complete list. If you start again with an empty database, the next update replaces what is on the website.
- With `DRY_RUN=true`, only a website on `localhost` is updated.

---

## Backups

Use the bundled SQLite online backup script to safely snapshot `instabot.db` and `.secret_key` (even while InstaBot is running in WAL mode):

```bash
python scripts/backup.py --data-dir ./data --backup-dir ./backups --keep 7
# Add --include-media to copy uploaded photos/videos as well:
python scripts/backup.py --data-dir ./data --backup-dir ./backups --include-media --keep 7
```

Store backups off-server and schedule this command via cron / Task Scheduler. Remember to back up `.secret_key` (or `SECRET_KEY` in `.env`) alongside `instabot.db` so existing session cookies and media signatures stay valid.

---

## Running Tests

```bash
pytest -v
```

---

## Project Layout

```text
app/
  auth.py          # Password verification & signed session cookies
  config.py        # Environment settings, secret key, timezone handling
  db.py            # SQLite schema, queue queries, retry & crash recovery
  instagram.py     # Async Instagram Graph API client (Photos, Reels, polling, quota)
  main.py          # FastAPI routes, uploads, signed /media endpoint
  media.py         # Media validation, JPEG conversion, HMAC URL signing
  notifications.py # Email notifications (SMTP)
  scheduler.py     # Background asyncio scheduler & retry engine
static/
  index.html       # Web dashboard markup
  styles.css       # Responsive dark UI styles
  app.js           # Dashboard logic (Queue, Calendar, Settings, Modals)
scripts/
  backup.py        # Safe SQLite online backup + secret key / optional media snapshot
deploy/
  Caddyfile.example
  instabot.service.example
tests/
  test_instabot.py # Automated test suite
```
