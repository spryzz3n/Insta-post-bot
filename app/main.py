from __future__ import annotations

import asyncio
import hashlib
import logging
import re
import time
from contextlib import asynccontextmanager
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

import httpx
from fastapi import Depends, FastAPI, File, Form, HTTPException, Query, Request, Response, UploadFile
from fastapi.encoders import jsonable_encoder
from fastapi.responses import FileResponse, HTMLResponse, JSONResponse
from fastapi.staticfiles import StaticFiles
from pydantic import BaseModel, Field, ValidationError
from starlette.datastructures import UploadFile as StarletteUploadFile

from app.auth import (
    SESSION_COOKIE_NAME,
    SESSION_TTL_SECONDS,
    LoginRateLimiter,
    create_session_token,
    is_authenticated,
    verify_credentials,
    verify_session_token,
)
from app.config import Settings, load_settings
from app.db import Database, parse_utc, utc_now
from app.instagram import InstagramAPIError, InstagramClient, redact_secret
from app.media import (
    MediaValidationError,
    build_media_path,
    delete_media_file,
    get_storage_usage_bytes,
    guess_media_type,
    media_mime_for_path,
    resolve_safe_media_file,
    save_image_upload,
    save_video_upload,
    verify_media_signature,
)
from app.notifications import send_test_email
from app.scheduler import PostScheduler
from app.website import (
    MAX_SUMMARY_LENGTH,
    MAX_TITLE_LENGTH,
    SECTION_LIMITS,
    WebsiteError,
    WebsiteSync,
)

logging.basicConfig(
    level=logging.INFO,
    format="%(asctime)s [%(levelname)s] %(name)s: %(message)s",
)
logger = logging.getLogger(__name__)

STATIC_DIR = Path(__file__).resolve().parent.parent / "static"
MAX_CAPTION_LENGTH = 2200
MAX_CAPTION_HASHTAGS = 30
HASHTAG_RE = re.compile(r"#[^\s#]+")


def _render_dashboard(index_path: Path) -> str:
    """Return index.html with content-hashed asset URLs so proxies never serve stale CSS/JS."""
    html = index_path.read_text(encoding="utf-8")
    for name in ("styles.css", "app.js"):
        digest = hashlib.sha256((index_path.parent / name).read_bytes()).hexdigest()[:12]
        html = html.replace(f"/static/{name}", f"/static/{name}?v={digest}")
    return html


def _validate_caption(caption: str) -> None:
    if len(caption) > MAX_CAPTION_LENGTH:
        raise HTTPException(
            status_code=400,
            detail=f"Caption cannot exceed {MAX_CAPTION_LENGTH:,} characters.",
        )
    hashtags = len(HASHTAG_RE.findall(caption))
    if hashtags > MAX_CAPTION_HASHTAGS:
        raise HTTPException(
            status_code=400,
            detail=f"Caption cannot exceed {MAX_CAPTION_HASHTAGS} hashtags (found {hashtags}).",
        )


def _clean_website_fields(section: str, title: str, summary: str, media_type: str) -> dict[str, str]:
    section = section.strip().lower() or "none"
    title = " ".join(title.split())
    summary = " ".join(summary.split())
    if section != "none" and section not in SECTION_LIMITS:
        raise HTTPException(status_code=400, detail="Unknown website section.")
    if section == "learn" and media_type != "reel":
        raise HTTPException(status_code=400, detail="Only reels can go in Learn in a minute.")
    if section != "none" and not title:
        raise HTTPException(status_code=400, detail="Add a website title, or choose Don't show.")
    if len(title) > MAX_TITLE_LENGTH:
        raise HTTPException(status_code=400, detail=f"Website title cannot exceed {MAX_TITLE_LENGTH} characters.")
    if len(summary) > MAX_SUMMARY_LENGTH:
        raise HTTPException(status_code=400, detail=f"Website summary cannot exceed {MAX_SUMMARY_LENGTH} characters.")
    return {"section": section, "title": title, "summary": summary}


class WebsiteRequest(BaseModel):
    section: str = "none"
    title: str = ""
    summary: str = ""


class LoginRequest(BaseModel):
    username: str = ""
    password: str = ""


class UpdatePostRequest(BaseModel):
    caption: str | None = Field(default=None, max_length=2200)
    scheduled_at: str | None = None
    share_to_feed: bool | None = None
    thumb_offset_ms: int | None = Field(default=None, ge=0)
    clear_thumb_offset: bool = False
    clear_cover: bool = False


def _parse_optional_form_bool(raw: str | None, field_name: str) -> bool | None:
    if raw is None or raw.strip() == "":
        return None
    normalized = raw.strip().lower()
    if normalized in {"1", "true", "yes", "on"}:
        return True
    if normalized in {"0", "false", "no", "off"}:
        return False
    raise HTTPException(status_code=400, detail=f"Invalid boolean value for {field_name}.")


def _has_upload(upload: StarletteUploadFile | None) -> bool:
    if upload is None:
        return False
    if (upload.filename or "").strip():
        return True
    return (upload.size or 0) > 0


class SchedulerToggleRequest(BaseModel):
    paused: bool


def _parse_scheduled_at(raw_value: str | None, settings: Settings, publish_now: bool = False) -> datetime:
    if publish_now or not raw_value or not raw_value.strip():
        return utc_now()
    value = raw_value.strip()
    if value.endswith("Z") or "+" in value[10:] or (len(value) > 19 and "-" in value[19:]):
        return parse_utc(value)
    # Naive datetime from HTML datetime-local input -> interpret in configured TIMEZONE
    dt = datetime.fromisoformat(value)
    if dt.tzinfo is None:
        dt = dt.replace(tzinfo=settings.timezone)
    return dt.astimezone(timezone.utc)


def _serialize_post(post: dict[str, Any], settings: Settings) -> dict[str, Any]:
    out = dict(post)
    out["media_url"] = build_media_path(post["filename"], settings) if post.get("filename") else None
    out["cover_url"] = build_media_path(post["cover_filename"], settings) if post.get("cover_filename") else None
    media_exists = resolve_safe_media_file(settings.media_dir, post["filename"]) is not None if post.get("filename") else False
    out["media_exists"] = media_exists
    return out


def create_app(
    settings: Settings | None = None,
    *,
    ig_client: InstagramClient | None = None,
    website_transport: httpx.AsyncBaseTransport | None = None,
    start_scheduler: bool = True,
) -> FastAPI:
    cfg = settings or load_settings()
    db = Database(cfg.db_path)
    client = ig_client or InstagramClient(cfg)
    website = WebsiteSync(cfg, db, client, transport=website_transport)
    scheduler = PostScheduler(cfg, db, client, website)
    login_limiter = LoginRateLimiter()
    in_flight_media: set[str] = set()

    @asynccontextmanager
    async def lifespan(_app: FastAPI):
        if start_scheduler:
            scheduler.start()
        try:
            yield
        finally:
            await scheduler.stop()

    app = FastAPI(title="InstaBot Scheduler", version="1.0.0", lifespan=lifespan)
    app.state.settings = cfg
    app.state.db = db
    app.state.ig_client = client
    app.state.scheduler = scheduler
    app.state.website = website
    app.state.login_limiter = login_limiter
    app.state.in_flight_media = in_flight_media

    @app.middleware("http")
    async def add_security_headers(request: Request, call_next):
        response = await call_next(request)
        response.headers.setdefault("X-Content-Type-Options", "nosniff")
        response.headers.setdefault("X-Frame-Options", "DENY")
        response.headers.setdefault("Referrer-Policy", "same-origin")
        response.headers.setdefault(
            "Content-Security-Policy",
            "default-src 'self'; img-src 'self' data: blob:; media-src 'self' blob:; "
            "style-src 'self' 'unsafe-inline'; script-src 'self'; object-src 'none'; "
            "base-uri 'self'; frame-ancestors 'none'",
        )
        if request.url.path.startswith("/api/"):
            response.headers.setdefault("Cache-Control", "no-store")
        return response

    def require_auth(request: Request) -> None:
        if not is_authenticated(request, cfg):
            raise HTTPException(status_code=401, detail="Authentication required")

    if STATIC_DIR.exists():
        app.mount("/static", StaticFiles(directory=str(STATIC_DIR)), name="static")

    @app.get("/", include_in_schema=False)
    async def serve_dashboard() -> HTMLResponse:
        index_path = STATIC_DIR / "index.html"
        if not index_path.exists():
            raise HTTPException(status_code=404, detail="Dashboard UI not found")
        return HTMLResponse(_render_dashboard(index_path), headers={"Cache-Control": "no-cache"})

    @app.get("/health")
    async def health() -> dict[str, Any]:
        return {
            "status": "ok",
            "scheduler_running": scheduler.is_running,
            "scheduler_paused": db.is_scheduler_paused(),
            "dry_run": cfg.dry_run,
        }

    # ------------------------------------------------------------------
    # Signed public media serving (accessible by Meta Graph API crawlers)
    # ------------------------------------------------------------------
    @app.get("/media/{expires_at}/{signature}/{filename}", include_in_schema=False)
    async def serve_media(expires_at: str, signature: str, filename: str) -> FileResponse:
        if not expires_at.isascii() or not expires_at.isdigit():
            raise HTTPException(status_code=403, detail="Invalid media signature")
        exp_ts = int(expires_at)
        if exp_ts <= 0 or str(exp_ts) != expires_at or not verify_media_signature(cfg.secret_key, filename, signature, expires_at=exp_ts):
            raise HTTPException(status_code=403, detail="Invalid or expired media signature")
        file_path = resolve_safe_media_file(cfg.media_dir, filename)
        if file_path is None:
            raise HTTPException(status_code=404, detail="Media file not found")
        max_age = max(0, exp_ts - int(time.time()))
        return FileResponse(
            str(file_path),
            media_type=media_mime_for_path(file_path),
            headers={"Cache-Control": f"public, max-age={max_age}"},
        )

    # ------------------------------------------------------------------
    # Auth endpoints
    # ------------------------------------------------------------------
    @app.get("/api/auth/me")
    async def auth_me(request: Request) -> dict[str, Any]:
        if not cfg.auth_enabled:
            return {"auth_enabled": False, "authenticated": True, "username": None}
        username = verify_session_token(cfg, request.cookies.get(SESSION_COOKIE_NAME))
        return {
            "auth_enabled": True,
            "authenticated": username is not None,
            "username": username,
        }

    @app.post("/api/auth/login")
    async def auth_login(payload: LoginRequest, request: Request, response: Response) -> dict[str, Any]:
        if not cfg.auth_enabled:
            return {"authenticated": True, "username": None}
        client_ip = request.client.host if request.client else "unknown"
        retry_after = login_limiter.retry_after_seconds(client_ip)
        if retry_after > 0:
            raise HTTPException(
                status_code=429,
                detail=f"Too many failed login attempts. Try again in {retry_after} seconds.",
                headers={"Retry-After": str(retry_after)},
            )
        if not verify_credentials(cfg, payload.username, payload.password):
            login_limiter.record_failure(client_ip)
            raise HTTPException(status_code=401, detail="Invalid username or password")
        login_limiter.reset(client_ip)
        token = create_session_token(cfg, payload.username)
        response.set_cookie(
            key=SESSION_COOKIE_NAME,
            value=token,
            max_age=SESSION_TTL_SECONDS,
            httponly=True,
            samesite="lax",
            secure=cfg.cookie_secure,
            path="/",
        )
        return {"authenticated": True, "username": payload.username}

    @app.post("/api/auth/logout")
    async def auth_logout(response: Response) -> dict[str, bool]:
        response.delete_cookie(key=SESSION_COOKIE_NAME, path="/")
        return {"ok": True}

    # ------------------------------------------------------------------
    # Status & Instagram endpoints
    # ------------------------------------------------------------------
    @app.get("/api/status", dependencies=[Depends(require_auth)])
    async def get_status() -> dict[str, Any]:
        masked_user_id = ""
        if cfg.ig_user_id:
            if len(cfg.ig_user_id) > 6:
                masked_user_id = f"***{cfg.ig_user_id[-4:]}"
            else:
                masked_user_id = "***"

        return {
            "dry_run": cfg.dry_run,
            "ig_configured": cfg.ig_configured,
            "ig_api_host": cfg.ig_api_host,
            "ig_api_version": cfg.ig_api_version,
            "ig_user_id_masked": masked_user_id,
            "public_base_url": cfg.public_base_url,
            "public_url_valid_https": cfg.public_url_valid_https,
            "timezone": cfg.timezone_name,
            "scheduler_running": scheduler.is_running,
            "scheduler_paused": db.is_scheduler_paused(),
            "scheduler_interval_seconds": cfg.scheduler_interval_seconds,
            "active_post_id": scheduler.active_post_id,
            "last_tick_at": scheduler.last_tick_at,
            "keep_media_after_publish": cfg.keep_media_after_publish,
            "max_image_mb": cfg.max_image_mb,
            "max_video_mb": cfg.max_video_mb,
            "max_retries": cfg.max_retries,
            "storage_bytes": get_storage_usage_bytes(cfg.media_dir),
            "auth_enabled": cfg.auth_enabled,
            "email_notifications_enabled": cfg.smtp_enabled,
            "email_notifications_configured": cfg.email_notifications_configured,
            "website_configured": cfg.website_configured,
            "website_enabled": cfg.website_enabled,
            "website_disabled_reason": cfg.website_disabled_reason,
            "website_url": cfg.website_url,
            "website_pending": db.website_sync_pending(),
            "website_error": db.get_state("website_error"),
            "website_synced_at": db.get_state("website_synced_at") or None,
            "warnings": cfg.config_warnings(),
            "stats": db.get_stats(),
        }

    @app.post("/api/scheduler/toggle", dependencies=[Depends(require_auth)])
    async def toggle_scheduler(payload: SchedulerToggleRequest) -> dict[str, bool]:
        db.set_scheduler_paused(payload.paused)
        return {"scheduler_paused": db.is_scheduler_paused()}

    @app.post("/api/settings/test-instagram", dependencies=[Depends(require_auth)])
    async def test_instagram() -> dict[str, Any]:
        if cfg.dry_run and not cfg.ig_configured:
            return {
                "ok": True,
                "dry_run": True,
                "message": "DRY_RUN is enabled and no live credentials are set.",
                "account": {"username": "dry_run_preview", "account_type": "SIMULATED"},
                "quota": None,
            }
        try:
            account = await client.get_account_info()
        except InstagramAPIError as exc:
            return JSONResponse(
                status_code=400,
                content={"ok": False, "error": str(exc)},
            )
        quota: dict[str, Any] | None = None
        try:
            quota = await client.get_publishing_quota()
        except InstagramAPIError:
            quota = None
        return {
            "ok": True,
            "dry_run": cfg.dry_run,
            "account": account,
            "quota": quota,
        }

    @app.post("/api/settings/test-email", dependencies=[Depends(require_auth)])
    async def test_email() -> Any:
        try:
            await asyncio.to_thread(send_test_email, cfg)
        except Exception as exc:
            error = redact_secret(str(exc), cfg.smtp_password) or type(exc).__name__
            logger.warning("Test email failed: %s", error)
            return JSONResponse(status_code=400, content={"ok": False, "error": error})
        return {"ok": True, "recipients": cfg.notify_email_recipients}

    @app.post("/api/settings/website-sync", dependencies=[Depends(require_auth)])
    async def sync_website() -> Any:
        try:
            await website.sync()
        except WebsiteError as exc:
            return JSONResponse(status_code=400, content={"ok": False, "error": str(exc)})
        return {"ok": True}

    # ------------------------------------------------------------------
    # Posts CRUD & actions
    # ------------------------------------------------------------------
    @app.get("/api/posts", dependencies=[Depends(require_auth)])
    async def list_posts(
        status: str = Query(default="all"),
        media_type: str = Query(default="all"),
        limit: int = Query(default=200, ge=1, le=500),
    ) -> dict[str, Any]:
        posts = db.list_posts(status=status, media_type=media_type, limit=limit)
        return {
            "posts": [_serialize_post(p, cfg) for p in posts],
            "stats": db.get_stats(),
        }

    @app.get("/api/posts/{post_id}", dependencies=[Depends(require_auth)])
    async def get_post(post_id: str) -> dict[str, Any]:
        post = db.get_post(post_id)
        if post is None:
            raise HTTPException(status_code=404, detail="Post not found")
        return {
            "post": _serialize_post(post, cfg),
            "logs": db.get_logs(post_id),
        }

    @app.post("/api/posts", dependencies=[Depends(require_auth)], status_code=201)
    async def create_post(
        file: UploadFile = File(...),
        cover: UploadFile | None = File(default=None),
        caption: str = Form(default=""),
        scheduled_at: str = Form(default=""),
        publish_now: bool = Form(default=False),
        share_to_feed: bool = Form(default=True),
        thumb_offset_ms: str = Form(default=""),
        media_type: str = Form(default=""),
        website_section: str = Form(default="none"),
        website_title: str = Form(default=""),
        website_summary: str = Form(default=""),
    ) -> dict[str, Any]:
        _validate_caption(caption)

        try:
            resolved_type = media_type.strip().lower()
            if resolved_type not in {"photo", "reel"}:
                resolved_type = guess_media_type(file.filename or "", file.content_type)
        except MediaValidationError as exc:
            raise HTTPException(status_code=400, detail=str(exc)) from exc

        try:
            sched_dt = _parse_scheduled_at(scheduled_at, cfg, publish_now=publish_now)
        except ValueError as exc:
            raise HTTPException(status_code=400, detail=f"Invalid scheduled_at timestamp: {exc}") from exc

        parsed_offset: int | None = None
        if thumb_offset_ms.strip():
            try:
                parsed_offset = int(thumb_offset_ms.strip())
                if parsed_offset < 0:
                    raise ValueError("must be non-negative")
            except ValueError as exc:
                raise HTTPException(status_code=400, detail="Thumbnail offset must be a non-negative integer (ms).") from exc

        if resolved_type == "photo" and _has_upload(cover):
            raise HTTPException(
                status_code=400,
                detail="Reel cover image cannot be set on a photo post.",
            )

        site = _clean_website_fields(website_section, website_title, website_summary, resolved_type)

        saved_filename: str | None = None
        cover_filename: str | None = None
        tracked_files: list[str] = []

        def _track_file(name: str) -> None:
            tracked_files.append(name)
            in_flight_media.add(name)

        try:
            if resolved_type == "photo":
                saved_filename, mime_type, file_size = await save_image_upload(
                    file,
                    cfg,
                    prefix="photo",
                    on_filename=_track_file,
                )
            else:
                saved_filename, mime_type, file_size = await save_video_upload(
                    file,
                    cfg,
                    on_filename=_track_file,
                )
                if _has_upload(cover):
                    cover_filename, _, _ = await save_image_upload(
                        cover,
                        cfg,
                        prefix="cover",
                        on_filename=_track_file,
                    )

            post = db.create_post(
                media_type=resolved_type,
                caption=caption,
                filename=saved_filename,
                original_filename=Path(file.filename or saved_filename).name,
                mime_type=mime_type,
                file_size=file_size,
                scheduled_at=sched_dt,
                max_retries=cfg.max_retries,
                cover_filename=cover_filename,
                share_to_feed=share_to_feed,
                thumb_offset_ms=parsed_offset if resolved_type == "reel" else None,
                website_section=site["section"],
                website_title=site["title"],
                website_summary=site["summary"],
            )
        except MediaValidationError as exc:
            delete_media_file(cfg.media_dir, saved_filename)
            delete_media_file(cfg.media_dir, cover_filename)
            raise HTTPException(status_code=400, detail=str(exc)) from exc
        except Exception:
            delete_media_file(cfg.media_dir, saved_filename)
            delete_media_file(cfg.media_dir, cover_filename)
            raise
        finally:
            for name in tracked_files:
                in_flight_media.discard(name)

        if publish_now:
            db.add_log(post["id"], "info", "Immediate publish requested via dashboard.")
            updated = await scheduler.publish_post_with_wait(post["id"])
            if updated is not None:
                post = updated

        return {"post": _serialize_post(post, cfg)}

    @app.patch("/api/posts/{post_id}", dependencies=[Depends(require_auth)])
    async def update_post(post_id: str, request: Request) -> Any:
        existing = db.get_post(post_id)
        if existing is None:
            raise HTTPException(status_code=404, detail="Post not found")
        if existing["status"] not in {"scheduled", "failed", "cancelled"}:
            raise HTTPException(
                status_code=409,
                detail=f"Cannot edit a post while status is '{existing['status']}'.",
            )

        content_type = (request.headers.get("content-type") or "").lower()
        caption_val: str | None = None
        scheduled_at_raw: str | None = None
        share_to_feed_val: bool | None = None
        thumb_offset_val: int | None = None
        clear_thumb_offset = False
        clear_cover = False
        cover_upload: StarletteUploadFile | None = None
        form = None

        try:
            if "multipart/form-data" in content_type or "application/x-www-form-urlencoded" in content_type:
                form = await request.form()
                raw_caption = form.get("caption")
                if isinstance(raw_caption, str):
                    caption_val = raw_caption
                raw_sched = form.get("scheduled_at")
                if isinstance(raw_sched, str) and raw_sched.strip():
                    scheduled_at_raw = raw_sched
                raw_share = form.get("share_to_feed")
                if isinstance(raw_share, str):
                    share_to_feed_val = _parse_optional_form_bool(raw_share, "share_to_feed")
                raw_clear_thumb = form.get("clear_thumb_offset")
                if isinstance(raw_clear_thumb, str):
                    clear_thumb_offset = bool(_parse_optional_form_bool(raw_clear_thumb, "clear_thumb_offset"))
                raw_thumb = form.get("thumb_offset_ms")
                if isinstance(raw_thumb, str) and raw_thumb.strip():
                    try:
                        thumb_offset_val = int(raw_thumb.strip())
                        if thumb_offset_val < 0:
                            raise ValueError("must be non-negative")
                    except ValueError as exc:
                        raise HTTPException(
                            status_code=400,
                            detail="Thumbnail offset must be a non-negative integer (ms).",
                        ) from exc
                raw_clear_cover = form.get("clear_cover")
                if isinstance(raw_clear_cover, str):
                    clear_cover = bool(_parse_optional_form_bool(raw_clear_cover, "clear_cover"))
                raw_cover = form.get("cover")
                if isinstance(raw_cover, StarletteUploadFile) and _has_upload(raw_cover):
                    cover_upload = raw_cover
                elif isinstance(raw_cover, str) and raw_cover != "":
                    raise HTTPException(
                        status_code=400,
                        detail="Cover upload must include a valid filename.",
                    )
            elif not content_type or "application/json" in content_type:
                try:
                    raw_body = await request.json()
                except ValueError as exc:
                    raise HTTPException(status_code=400, detail="Invalid JSON request body.") from exc
                try:
                    payload = UpdatePostRequest.model_validate(raw_body)
                except ValidationError as exc:
                    return JSONResponse(status_code=422, content={"detail": jsonable_encoder(exc.errors())})
                caption_val = payload.caption
                if payload.scheduled_at is not None:
                    if not payload.scheduled_at.strip():
                        raise HTTPException(status_code=400, detail="scheduled_at cannot be empty.")
                    scheduled_at_raw = payload.scheduled_at
                share_to_feed_val = payload.share_to_feed
                thumb_offset_val = payload.thumb_offset_ms
                clear_thumb_offset = payload.clear_thumb_offset
                clear_cover = payload.clear_cover
            else:
                raise HTTPException(
                    status_code=415,
                    detail="Unsupported Content-Type. Use application/json, multipart/form-data, or application/x-www-form-urlencoded.",
                )

            if caption_val is not None:
                _validate_caption(caption_val)

            if existing["media_type"] != "reel" and (
                share_to_feed_val is not None
                or thumb_offset_val is not None
                or clear_thumb_offset
                or cover_upload is not None
                or clear_cover
            ):
                raise HTTPException(
                    status_code=400,
                    detail="Reel options (share_to_feed, thumb_offset_ms, cover) cannot be set on a photo post.",
                )

            if cover_upload is not None and clear_cover:
                raise HTTPException(
                    status_code=400,
                    detail="Cannot upload a new cover image and set clear_cover=true at the same time.",
                )

            if thumb_offset_val is not None and clear_thumb_offset:
                raise HTTPException(
                    status_code=400,
                    detail="Cannot set thumb_offset_ms and clear_thumb_offset=true at the same time.",
                )

            sched_dt: datetime | None = None
            if scheduled_at_raw is not None:
                try:
                    sched_dt = _parse_scheduled_at(scheduled_at_raw, cfg)
                except ValueError as exc:
                    raise HTTPException(status_code=400, detail=f"Invalid scheduled_at timestamp: {exc}") from exc

            new_cover_filename: str | None = None
            tracked_files: list[str] = []

            def _track_file(name: str) -> None:
                tracked_files.append(name)
                in_flight_media.add(name)

            try:
                if cover_upload is not None:
                    new_cover_filename, _, _ = await save_image_upload(
                        cover_upload,
                        cfg,
                        prefix="cover",
                        on_filename=_track_file,
                    )

                latest = db.get_post(post_id)
                if latest is None:
                    delete_media_file(cfg.media_dir, new_cover_filename)
                    raise HTTPException(status_code=404, detail="Post not found")
                if latest["status"] not in {"scheduled", "failed", "cancelled"}:
                    delete_media_file(cfg.media_dir, new_cover_filename)
                    raise HTTPException(
                        status_code=409,
                        detail=f"Cannot edit a post while status is '{latest['status']}'.",
                    )

                caption_changed = caption_val is not None and caption_val != latest["caption"]
                share_changed = (
                    share_to_feed_val is not None
                    and share_to_feed_val != bool(latest.get("share_to_feed", True))
                )
                thumb_changed = (
                    (clear_thumb_offset and latest.get("thumb_offset_ms") is not None)
                    or (
                        not clear_thumb_offset
                        and thumb_offset_val is not None
                        and thumb_offset_val != latest.get("thumb_offset_ms")
                    )
                )
                cover_changed = (
                    new_cover_filename is not None
                    or (clear_cover and latest.get("cover_filename") is not None)
                )
                clear_container = bool(latest.get("ig_container_id")) and (
                    caption_changed or share_changed or thumb_changed or cover_changed
                )

                updated = db.update_post(
                    post_id,
                    caption=caption_val,
                    scheduled_at=sched_dt,
                    share_to_feed=share_to_feed_val,
                    thumb_offset_ms=thumb_offset_val,
                    clear_thumb_offset=clear_thumb_offset,
                    cover_filename=new_cover_filename,
                    clear_cover_filename=clear_cover,
                    clear_container_id=clear_container,
                    allowed_statuses=("scheduled", "failed", "cancelled"),
                )
            except MediaValidationError as exc:
                delete_media_file(cfg.media_dir, new_cover_filename)
                raise HTTPException(status_code=400, detail=str(exc)) from exc
            except Exception:
                delete_media_file(cfg.media_dir, new_cover_filename)
                raise
            finally:
                for name in tracked_files:
                    in_flight_media.discard(name)

            if updated is None:
                delete_media_file(cfg.media_dir, new_cover_filename)
                raise HTTPException(status_code=404, detail="Post not found")
            if updated["status"] not in {"scheduled", "failed", "cancelled"}:
                delete_media_file(cfg.media_dir, new_cover_filename)
                raise HTTPException(
                    status_code=409,
                    detail=f"Cannot edit a post while status is '{updated['status']}'.",
                )

            old_cover = latest.get("cover_filename")
            if old_cover and (clear_cover or (new_cover_filename and new_cover_filename != old_cover)):
                delete_media_file(cfg.media_dir, old_cover)

            log_msg = (
                "Post details updated via dashboard (cleared stale Instagram container)."
                if clear_container
                else "Post details updated via dashboard."
            )
            db.add_log(post_id, "info", log_msg)
            return {"post": _serialize_post(updated, cfg)}
        finally:
            if form is not None:
                await form.close()

    @app.put("/api/posts/{post_id}/website", dependencies=[Depends(require_auth)])
    async def update_post_website(post_id: str, payload: WebsiteRequest) -> dict[str, Any]:
        existing = db.get_post(post_id)
        if existing is None:
            raise HTTPException(status_code=404, detail="Post not found")
        site = _clean_website_fields(payload.section, payload.title, payload.summary, existing["media_type"])
        updated = db.set_website(post_id, **site)
        if updated is None:
            raise HTTPException(status_code=404, detail="Post not found")
        # Posts that aren't published yet reach the website when they are.
        if updated["status"] == "published" and (existing["website_section"], site["section"]) != ("none", "none"):
            website.request()
        return {"post": _serialize_post(updated, cfg)}

    @app.post("/api/posts/{post_id}/publish-now", dependencies=[Depends(require_auth)])
    async def publish_post_now(post_id: str) -> dict[str, Any]:
        existing = db.get_post(post_id)
        if existing is None:
            raise HTTPException(status_code=404, detail="Post not found")
        if existing["status"] == "published":
            raise HTTPException(status_code=409, detail="Post is already published.")
        if existing["status"] == "publishing":
            raise HTTPException(status_code=409, detail="Post is currently publishing.")
        if existing["status"] in {"failed", "cancelled"}:
            reset_post = db.reset_for_retry(post_id)
            if reset_post is None:
                raise HTTPException(status_code=404, detail="Post not found")
            if reset_post["status"] != "scheduled":
                raise HTTPException(
                    status_code=409,
                    detail=f"Post cannot be published while status is '{reset_post['status']}'.",
                )

        db.add_log(post_id, "info", "Manual publish triggered via dashboard.")
        updated = await scheduler.publish_post_with_wait(post_id, allow_failed=False)
        if updated is None:
            raise HTTPException(status_code=404, detail="Post not found")
        return {"post": _serialize_post(updated, cfg)}

    @app.post("/api/posts/{post_id}/retry", dependencies=[Depends(require_auth)])
    async def retry_post(post_id: str) -> dict[str, Any]:
        existing = db.get_post(post_id)
        if existing is None:
            raise HTTPException(status_code=404, detail="Post not found")
        if existing["status"] not in {"failed", "cancelled"}:
            raise HTTPException(status_code=409, detail="Only failed or cancelled posts can be retried.")
        updated = db.reset_for_retry(post_id)
        if updated is None:
            raise HTTPException(status_code=404, detail="Post not found")
        if updated["status"] != "scheduled":
            raise HTTPException(
                status_code=409,
                detail=f"Post cannot be retried while status is '{updated['status']}'.",
            )
        db.add_log(post_id, "info", "Post reset and queued for retry.")
        return {"post": _serialize_post(updated, cfg)}

    @app.post("/api/posts/{post_id}/cancel", dependencies=[Depends(require_auth)])
    async def cancel_post(post_id: str) -> dict[str, Any]:
        existing = db.get_post(post_id)
        if existing is None:
            raise HTTPException(status_code=404, detail="Post not found")
        if existing["status"] != "scheduled":
            raise HTTPException(status_code=409, detail="Only scheduled posts can be cancelled.")
        updated = db.update_post(post_id, status="cancelled", allowed_statuses=("scheduled",))
        if updated is None:
            raise HTTPException(status_code=404, detail="Post not found")
        if updated["status"] != "cancelled":
            raise HTTPException(
                status_code=409,
                detail=f"Only scheduled posts can be cancelled (current status: '{updated['status']}').",
            )
        db.add_log(post_id, "warning", "Post cancelled via dashboard.")
        return {"post": _serialize_post(updated, cfg)}

    @app.delete("/api/posts/{post_id}", dependencies=[Depends(require_auth)])
    async def delete_post(post_id: str) -> dict[str, bool]:
        deleted_ok, row = db.delete_post_if_allowed(post_id, forbidden_statuses=("publishing",))
        if row is None:
            raise HTTPException(status_code=404, detail="Post not found")
        if not deleted_ok:
            raise HTTPException(status_code=409, detail="Cannot delete a post while it is publishing.")
        delete_media_file(cfg.media_dir, row.get("filename"))
        delete_media_file(cfg.media_dir, row.get("cover_filename"))
        if row["status"] == "published" and row["website_section"] != "none":
            website.request()
        return {"ok": True}

    @app.post("/api/maintenance/cleanup-media", dependencies=[Depends(require_auth)])
    async def cleanup_orphan_media() -> dict[str, int]:
        active = db.get_active_filenames() | set(in_flight_media)
        removed = 0
        for item in list(cfg.media_dir.iterdir()):
            if item.is_file() and item.name not in active:
                try:
                    item.unlink()
                    removed += 1
                except OSError:
                    pass
        return {"removed_files": removed}

    return app


app = create_app()
