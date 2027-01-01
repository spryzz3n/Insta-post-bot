from __future__ import annotations

import asyncio
import logging
import traceback
import uuid
from datetime import timedelta
from typing import Any

from app.config import Settings
from app.db import Database, utc_now
from app.instagram import InstagramAPIError, InstagramClient, redact_secret
from app.media import build_public_media_url, delete_media_file, resolve_safe_media_file
from app.notifications import send_publish_email
from app.website import WebsiteSync

logger = logging.getLogger(__name__)

# How long shutdown waits for in-progress notification emails.
NOTIFICATION_SHUTDOWN_WAIT_SECONDS = 5.0


class PostScheduler:
    def __init__(
        self,
        settings: Settings,
        db: Database,
        ig_client: InstagramClient,
        website: WebsiteSync | None = None,
    ) -> None:
        self.settings = settings
        self.db = db
        self.ig_client = ig_client
        self.website = website
        self._stop_event = asyncio.Event()
        self._task: asyncio.Task[None] | None = None
        self._publish_lock = asyncio.Lock()
        self._manual_tasks: dict[str, asyncio.Task[dict[str, Any] | None]] = {}
        self._notification_tasks: set[asyncio.Task[None]] = set()
        self._active_post_id: str | None = None
        self._last_tick_at: str | None = None

    @property
    def is_running(self) -> bool:
        return self._task is not None and not self._task.done()

    @property
    def active_post_id(self) -> str | None:
        return self._active_post_id

    @property
    def last_tick_at(self) -> str | None:
        return self._last_tick_at

    def start(self) -> None:
        if self.is_running:
            return
        recovered = self.db.recover_stuck_publishing()
        if recovered:
            logger.warning("Recovered %d post(s) stuck in 'publishing' state.", recovered)
        self._stop_event.clear()
        self._task = asyncio.create_task(self._loop(), name="instabot-scheduler")
        logger.info("Scheduler started (interval=%ss, dry_run=%s).", self.settings.scheduler_interval_seconds, self.settings.dry_run)

    async def stop(self) -> None:
        self._stop_event.set()
        tasks_to_cancel: list[asyncio.Task[Any]] = []
        if self._task is not None:
            tasks_to_cancel.append(self._task)
            self._task = None
        tasks_to_cancel.extend(self._manual_tasks.values())
        for task in tasks_to_cancel:
            task.cancel()
        if tasks_to_cancel:
            await asyncio.gather(*tasks_to_cancel, return_exceptions=True)
        self._manual_tasks.clear()
        if self.website is not None:
            await self.website.stop()
        if self._notification_tasks:
            await asyncio.wait(set(self._notification_tasks), timeout=NOTIFICATION_SHUTDOWN_WAIT_SECONDS)
        logger.info("Scheduler stopped.")

    async def _loop(self) -> None:
        while not self._stop_event.is_set():
            try:
                if self.website is not None:
                    self.website.start_if_due()
                await self.tick()
            except asyncio.CancelledError:
                raise
            except Exception:
                logger.exception("Unexpected error in scheduler loop")
            try:
                await asyncio.wait_for(
                    self._stop_event.wait(),
                    timeout=self.settings.scheduler_interval_seconds,
                )
            except asyncio.TimeoutError:
                pass

    async def tick(self) -> int:
        self._last_tick_at = utc_now().strftime("%Y-%m-%dT%H:%M:%SZ")
        if self.db.is_scheduler_paused():
            return 0
        due_posts = self.db.get_due_posts(limit=5)
        processed = 0
        for post in due_posts:
            if self._stop_event.is_set():
                break
            await self.publish_post(post["id"])
            processed += 1
        return processed

    def start_publish_task(
        self,
        post_id: str,
        *,
        allow_failed: bool = False,
    ) -> asyncio.Task[dict[str, Any] | None]:
        existing_task = self._manual_tasks.get(post_id)
        if existing_task is not None and not existing_task.done():
            return existing_task

        task = asyncio.create_task(
            self.publish_post(post_id, allow_failed=allow_failed),
            name=f"instabot-publish-{post_id[:8]}",
        )
        self._manual_tasks[post_id] = task

        def _on_done(done_task: asyncio.Task[dict[str, Any] | None]) -> None:
            if self._manual_tasks.get(post_id) is done_task:
                self._manual_tasks.pop(post_id, None)
            if not done_task.cancelled():
                exc = done_task.exception()
                if exc is not None:
                    logger.error("Unhandled error in background publish task for %s: %s", post_id, exc)

        task.add_done_callback(_on_done)
        return task

    async def publish_post_with_wait(
        self,
        post_id: str,
        *,
        allow_failed: bool = False,
        wait_seconds: float | None = None,
    ) -> dict[str, Any] | None:
        """Start publishing in the background and wait briefly for fast completion."""
        task = self.start_publish_task(post_id, allow_failed=allow_failed)
        timeout = float(self.settings.publish_now_wait_seconds if wait_seconds is None else wait_seconds)
        if timeout <= 0:
            await asyncio.sleep(0)
            return self.db.get_post(post_id)
        try:
            return await asyncio.wait_for(asyncio.shield(task), timeout=timeout)
        except asyncio.TimeoutError:
            return self.db.get_post(post_id)

    async def publish_post(self, post_id: str, *, allow_failed: bool = False) -> dict[str, Any] | None:
        async with self._publish_lock:
            claimed = self.db.claim_post_for_publishing(post_id, allow_failed=allow_failed)
            if not claimed:
                return self.db.get_post(post_id)

            post = self.db.get_post(post_id)
            if post is None:
                return None

            self._active_post_id = post_id
            try:
                if self.settings.dry_run:
                    await self._publish_dry_run(post)
                else:
                    await self._publish_live(post)
            except InstagramAPIError as exc:
                self._handle_failure(post, exc)
            except Exception as exc:
                safe_error = redact_secret(str(exc), self.settings.ig_access_token)
                safe_tb = redact_secret(traceback.format_exc(), self.settings.ig_access_token)
                logger.error("Unexpected error publishing post %s: %s\n%s", post_id, safe_error, safe_tb)
                self._handle_failure(post, InstagramAPIError(safe_error, retryable=False))
            finally:
                self._active_post_id = None

            updated = self.db.get_post(post_id)

        # Outside the publish error handling: an email or website problem must never fail a published post.
        if updated is not None and updated["status"] == "published":
            self._queue_publish_notification(updated)
            if self.website is not None and updated["website_section"] != "none":
                self.website.request()
        return updated

    def _queue_publish_notification(self, post: dict[str, Any]) -> None:
        if not self.settings.email_notifications_configured:
            return
        task = asyncio.create_task(self._notify_published(post), name=f"instabot-notify-{post['id'][:8]}")
        self._notification_tasks.add(task)
        task.add_done_callback(self._notification_tasks.discard)

    async def _notify_published(self, post: dict[str, Any]) -> None:
        level, message = "info", "Email notification sent."
        try:
            await asyncio.to_thread(send_publish_email, self.settings, post)
        except Exception as exc:
            safe_error = redact_secret(str(exc), self.settings.smtp_password)
            level, message = "warning", f"Email notification failed: {safe_error}"
            logger.warning("Email notification for post %s failed: %s", post["id"], safe_error)
        try:
            self.db.add_log(post["id"], level, message)
        except Exception:
            # The post may have been deleted while the email was being sent.
            logger.debug("Could not log email notification result for post %s", post["id"])

    async def _publish_dry_run(self, post: dict[str, Any]) -> None:
        post_id = post["id"]
        self.db.add_log(
            post_id,
            "info",
            f"[DRY RUN] Simulating {post['media_type']} publish (attempt {post['attempts']}).",
        )
        fake_container = f"dry_container_{uuid.uuid4().hex[:10]}"
        self.db.set_container_id(post_id, fake_container)
        self.db.add_log(post_id, "info", f"[DRY RUN] Created container {fake_container}.")
        await asyncio.sleep(0.1)
        fake_media = f"dry_media_{uuid.uuid4().hex[:10]}"
        self.db.mark_published(
            post_id,
            ig_media_id=fake_media,
            ig_permalink=None,
        )
        self.db.add_log(post_id, "success", f"[DRY RUN] Simulated publish complete (ID: {fake_media}).")

    async def _publish_live(self, post: dict[str, Any]) -> None:
        post_id = post["id"]
        if not self.settings.public_base_url:
            raise InstagramAPIError(
                "PUBLIC_BASE_URL is not configured. Set it to your server's public HTTPS URL.",
                retryable=False,
            )

        token = self.settings.ig_access_token

        def _add_log(level: str, message: str) -> None:
            self.db.add_log(post_id, level, redact_secret(message, token))

        _add_log(
            "info",
            f"Starting live {post['media_type']} publish (attempt {post['attempts']}).",
        )

        container_id: str | None = post.get("ig_container_id")
        if container_id:
            _add_log("info", f"Resuming existing Instagram container {container_id}.")
        else:
            if resolve_safe_media_file(self.settings.media_dir, post["filename"]) is None:
                raise InstagramAPIError(
                    f"Media file '{post['filename']}' is missing from disk.",
                    retryable=False,
                )
            if post.get("cover_filename") and resolve_safe_media_file(self.settings.media_dir, post["cover_filename"]) is None:
                raise InstagramAPIError(
                    f"Custom cover image '{post['cover_filename']}' is missing from disk.",
                    retryable=False,
                )
            media_url = build_public_media_url(post["filename"], self.settings)
            if post["media_type"] == "photo":
                container_id = await self.ig_client.create_photo_container(
                    image_url=media_url,
                    caption=post["caption"],
                )
            else:
                cover_url = (
                    build_public_media_url(post["cover_filename"], self.settings)
                    if post.get("cover_filename")
                    else None
                )
                container_id = await self.ig_client.create_reel_container(
                    video_url=media_url,
                    caption=post["caption"],
                    share_to_feed=bool(post.get("share_to_feed", True)),
                    cover_url=cover_url,
                    thumb_offset_ms=post.get("thumb_offset_ms"),
                )
            self.db.set_container_id(post_id, container_id)
            _add_log("info", f"Created Instagram container {container_id}.")

        def _log_status(status_code: str, detail: str) -> None:
            safe_status = redact_secret(str(status_code), token) if status_code else "UNKNOWN"
            safe_detail = redact_secret(str(detail), token) if detail else ""
            msg = f"Container {container_id} status: {safe_status}"
            if safe_detail and safe_detail != safe_status:
                msg += f" ({safe_detail})"
            _add_log("info", msg)

        final_status = await self.ig_client.wait_for_container(container_id, on_status=_log_status)

        if final_status == "PUBLISHED":
            _add_log("warning", "Container was already marked PUBLISHED on Instagram.")
            self.db.mark_published(post_id, ig_media_id=container_id, ig_permalink=None)
            self._maybe_cleanup_media(post)
            return

        ig_media_id = await self.ig_client.publish_container(container_id)
        permalink = await self.ig_client.get_permalink(ig_media_id)
        self.db.mark_published(post_id, ig_media_id=ig_media_id, ig_permalink=permalink)
        msg = f"Published to Instagram (media ID: {ig_media_id})."
        if permalink:
            msg += f" {permalink}"
        _add_log("success", msg)
        self._maybe_cleanup_media(post)

    def _maybe_cleanup_media(self, post: dict[str, Any]) -> None:
        if not self.settings.keep_media_after_publish:
            delete_media_file(self.settings.media_dir, post.get("filename"))
            delete_media_file(self.settings.media_dir, post.get("cover_filename"))

    def _handle_failure(self, post: dict[str, Any], exc: InstagramAPIError) -> None:
        post_id = post["id"]
        if exc.container_expired or exc.clear_container:
            self.db.clear_container_id(post_id)

        attempts = int(post["attempts"])
        max_retries = int(post["max_retries"])
        error_msg = redact_secret(str(exc), self.settings.ig_access_token)

        if exc.retryable and attempts <= max_retries:
            delay_seconds = self.settings.retry_backoff_seconds * (2 ** max(0, attempts - 1))
            delay_seconds = min(delay_seconds, 3600)
            next_retry = utc_now() + timedelta(seconds=delay_seconds)
            self.db.mark_retry(post_id, error=error_msg, next_retry_at=next_retry)
            self.db.add_log(
                post_id,
                "warning",
                f"Transient error: {error_msg}. Retrying in {delay_seconds}s (attempt {attempts}/{max_retries + 1}).",
            )
            logger.warning("Post %s failed transiently (will retry in %ss): %s", post_id, delay_seconds, error_msg)
        else:
            self.db.mark_failed(post_id, error=error_msg)
            self.db.add_log(post_id, "error", f"Publishing failed: {error_msg}")
            logger.error("Post %s failed permanently: %s", post_id, error_msg)
