"""Keeps the community website's post list in step with this bot.

Every sync sends the complete current list, so a sync that fails or is missed is
fixed by the next one. Nothing here can affect publishing to Instagram.
"""

from __future__ import annotations

import asyncio
import base64
import hashlib
import hmac
import io
import json
import logging
import re
import shutil
import subprocess
import time
from datetime import timedelta
from typing import Any

import httpx
from PIL import Image, ImageOps

from app.config import Settings
from app.db import Database, parse_utc, utc_now
from app.instagram import InstagramAPIError, InstagramClient, redact_secret
from app.media import resolve_safe_media_file

logger = logging.getLogger(__name__)

# Website sections, and how many of the newest posts each one shows.
# These limits must match MAX_REELS and MAX_UPDATES in the website's api/posts.ts.
SECTION_LIMITS = {"learn": 3, "weekly": 4}
MAX_TITLE_LENGTH = 100
MAX_SUMMARY_LENGTH = 300
AUTO_SUMMARY_LENGTH = 200

COVER_MAX_SIZE = (1080, 1920)
MAX_DOWNLOAD_BYTES = 20 * 1024 * 1024
RETRY_BASE_SECONDS = 60
RETRY_MAX_SECONDS = 3600


class WebsiteError(Exception):
    """The website could not be updated. The message is safe to show in the dashboard."""


def summary_from_caption(caption: str) -> str:
    text = re.sub(r"#[^\s#]+", "", caption or "")
    text = re.sub(r"\s+", " ", text).strip()
    if len(text) <= AUTO_SUMMARY_LENGTH:
        return text
    return text[: AUTO_SUMMARY_LENGTH - 1].rsplit(" ", 1)[0].rstrip(" ,.;:-") + "…"


def _render_cover(raw: bytes) -> bytes:
    with Image.open(io.BytesIO(raw)) as source:
        img = ImageOps.exif_transpose(source).convert("RGB")
    img.thumbnail(COVER_MAX_SIZE)
    out = io.BytesIO()
    img.save(out, format="JPEG", quality=82, optimize=True)
    return out.getvalue()


def _video_frame(path: str, offset_ms: int) -> bytes | None:
    """Grab one frame with ffmpeg, if it is installed."""
    ffmpeg = shutil.which("ffmpeg")
    if not ffmpeg:
        return None
    for seconds in dict.fromkeys((offset_ms / 1000, 0)):
        try:
            result = subprocess.run(
                [ffmpeg, "-v", "error", "-ss", str(seconds), "-i", path,
                 "-frames:v", "1", "-f", "image2pipe", "-c:v", "mjpeg", "-"],
                capture_output=True,
                timeout=30,
                check=False,
            )
        except (OSError, subprocess.SubprocessError) as exc:
            logger.warning("Could not read a cover frame: %s", exc)
            return None
        if result.stdout:
            return result.stdout
    return None


class WebsiteSync:
    def __init__(
        self,
        settings: Settings,
        db: Database,
        ig_client: InstagramClient,
        *,
        transport: httpx.AsyncBaseTransport | None = None,
    ) -> None:
        self.settings = settings
        self.db = db
        self.ig_client = ig_client
        self._transport = transport
        self._lock = asyncio.Lock()
        self._task: asyncio.Task[None] | None = None

    # -- Scheduling -----------------------------------------------------

    def request(self) -> None:
        """Record that the website is out of date and start updating it."""
        self.db.request_website_sync()
        self.start()

    def start_if_due(self) -> None:
        if not self.db.website_sync_pending():
            return
        retry_at = self.db.get_state("website_retry_at")
        if retry_at and parse_utc(retry_at) > utc_now():
            return
        self.start()

    def start(self) -> None:
        if not self.settings.website_enabled:
            return
        if self._task is None or self._task.done():
            self._task = asyncio.create_task(self._run(), name="instabot-website")

    async def stop(self) -> None:
        # Safe to interrupt: the sync is still marked pending and runs again on start.
        if self._task is not None:
            self._task.cancel()
            await asyncio.gather(self._task, return_exceptions=True)
            self._task = None

    async def _run(self) -> None:
        try:
            # A change made during a sync leaves it pending, so go round again.
            while self.db.website_sync_pending():
                await self.sync()
        except WebsiteError as exc:
            logger.warning("Website update failed: %s", exc)

    # -- Syncing --------------------------------------------------------

    async def sync(self) -> None:
        """Send the current list. Raises WebsiteError, after scheduling a retry."""
        if not self.settings.website_enabled:
            raise WebsiteError(self.settings.website_disabled_reason or "The website is not set up.")
        async with self._lock:
            version = self.db.website_requested_version()
            try:
                await self._send_current_list(version)
            except Exception as exc:
                message = str(exc) if isinstance(exc, WebsiteError) else f"Unexpected error: {exc}"
                message = redact_secret(message, self.settings.website_sync_secret)
                message = redact_secret(message, self.settings.ig_access_token)
                failures = int(self.db.get_state("website_failures", "0")) + 1
                delay = min(RETRY_BASE_SECONDS * 2 ** min(failures - 1, 10), RETRY_MAX_SECONDS)
                self.db.fail_website_sync(message, failures, utc_now() + timedelta(seconds=delay))
                raise WebsiteError(message) from exc

    async def _send_current_list(self, version: int) -> None:
        posts = {
            section: self.db.list_website_posts(section, limit, include_dry_run=self.settings.dry_run)
            for section, limit in SECTION_LIMITS.items()
        }
        sent = [post for items in posts.values() for post in items]
        for post in sent:
            await self._fill_missing(post)

        removed = self.db.unused_website_covers()
        await self._post(
            {
                "type": "sync",
                "reels": [self._payload(p) for p in posts["learn"]],
                "updates": [self._payload(p) for p in posts["weekly"]],
                "removeCovers": removed,
            }
        )
        newly_shown = self.db.finish_website_sync(version, [p["id"] for p in sent], removed)
        for post_id in newly_shown:
            self.db.add_log(post_id, "success", "Shown on the website.")

    async def _fill_missing(self, post: dict[str, Any]) -> None:
        if not self.settings.dry_run and not post.get("ig_permalink"):
            permalink = await self.ig_client.get_permalink(post["ig_media_id"])
            if permalink:
                self.db.set_permalink(post["id"], permalink)
                post["ig_permalink"] = permalink
        if post.get("website_cover"):
            return
        raw = await self._cover_source(post)
        if raw is None:
            logger.warning("No cover image available for post %s", post["id"])
            return
        try:
            cover = await asyncio.to_thread(_render_cover, raw)
        except (OSError, ValueError, Image.DecompressionBombError) as exc:
            logger.warning("Could not prepare the cover for post %s: %s", post["id"], exc)
            return
        reply = await self._post({"type": "cover", "image": base64.b64encode(cover).decode("ascii")})
        name = reply.get("cover")
        if not isinstance(name, str) or not re.fullmatch(r"[a-f0-9]{32}\.jpg", name):
            raise WebsiteError("The website sent an unexpected reply to a cover upload.")
        self.db.set_website_cover(post["id"], name)
        post["website_cover"] = name

    async def _cover_source(self, post: dict[str, Any]) -> bytes | None:
        """Cover image, photo or video frame from disk; otherwise Instagram's own copy."""
        media_dir = self.settings.media_dir
        is_reel = post["media_type"] == "reel"
        still = resolve_safe_media_file(media_dir, post.get("cover_filename") if is_reel else post["filename"])
        if still is not None:
            return await asyncio.to_thread(still.read_bytes)
        if is_reel:
            video = resolve_safe_media_file(media_dir, post["filename"])
            if video is not None:
                offset = post.get("thumb_offset_ms")
                frame = await asyncio.to_thread(_video_frame, str(video), 500 if offset is None else offset)
                if frame:
                    return frame
        if self.settings.dry_run:
            return None
        try:
            url = await self.ig_client.get_image_url(post["ig_media_id"])
            if not url or not url.startswith("https://"):
                return None
            async with httpx.AsyncClient(timeout=30, transport=self._transport) as client:
                response = await client.get(url)
            if response.status_code != 200 or len(response.content) > MAX_DOWNLOAD_BYTES:
                return None
            return response.content
        except (InstagramAPIError, httpx.HTTPError) as exc:
            logger.warning("Could not get the cover for post %s from Instagram: %s", post["id"], type(exc).__name__)
            return None

    @staticmethod
    def _payload(post: dict[str, Any]) -> dict[str, Any]:
        summary = post["website_summary"]
        if not summary and post["website_section"] == "weekly":
            summary = summary_from_caption(post["caption"])
        return {
            "id": post["id"],
            "title": post["website_title"],
            "summary": summary,
            "permalink": post.get("ig_permalink"),
            "publishedAt": post["published_at"],
            "isVideo": post["media_type"] == "reel",
            "cover": post.get("website_cover"),
        }

    async def _post(self, message: dict[str, Any]) -> dict[str, Any]:
        body = json.dumps(message, ensure_ascii=False).encode("utf-8")
        timestamp = str(int(time.time()))
        signature = hmac.new(
            self.settings.website_sync_secret.encode("utf-8"),
            timestamp.encode("ascii") + b"." + body,
            hashlib.sha256,
        ).hexdigest()
        try:
            async with httpx.AsyncClient(timeout=30, transport=self._transport) as client:
                response = await client.post(
                    f"{self.settings.website_url}/api/posts",
                    content=body,
                    headers={
                        "Content-Type": "application/json",
                        "X-InstaBot-Timestamp": timestamp,
                        "X-InstaBot-Signature": signature,
                    },
                )
        except httpx.HTTPError as exc:
            raise WebsiteError(f"Could not reach the website ({type(exc).__name__}).") from exc

        try:
            reply = response.json()
        except ValueError:
            reply = None
        detail = reply.get("error") if isinstance(reply, dict) else None
        if response.status_code == 200 and isinstance(reply, dict):
            return reply
        if response.status_code == 401 and detail:
            raise WebsiteError(
                "The website rejected the message. Check that WEBSITE_SYNC_SECRET is the same "
                "in both places and that this server's clock is right."
            )
        if response.is_redirect:
            raise WebsiteError("The website address redirects elsewhere. Set WEBSITE_URL to the final address.")
        if detail:
            raise WebsiteError(f"The website replied: {detail} ({response.status_code}).")
        raise WebsiteError(
            f"The website gave an unexpected reply ({response.status_code}). "
            "Check WEBSITE_URL, and that the latest website version is deployed."
        )
