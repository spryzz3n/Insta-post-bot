from __future__ import annotations

import os
import secrets
from dataclasses import dataclass, field
from pathlib import Path
from urllib.parse import urlsplit
from zoneinfo import ZoneInfo, ZoneInfoNotFoundError

from dotenv import load_dotenv

load_dotenv()

MIN_WEBSITE_SECRET_LENGTH = 32


def _parse_bool(value: str | None, default: bool = False) -> bool:
    if value is None or value.strip() == "":
        return default
    return value.strip().lower() in {"1", "true", "yes", "on"}


def _parse_int(value: str | None, default: int, min_value: int | None = None) -> int:
    try:
        parsed = int(value) if value is not None and value.strip() != "" else default
    except ValueError:
        parsed = default
    if min_value is not None and parsed < min_value:
        return min_value
    return parsed


def _load_or_create_secret(data_dir: Path, configured: str) -> str:
    if configured and configured.strip():
        return configured.strip()
    data_dir.mkdir(parents=True, exist_ok=True)
    secret_path = data_dir / ".secret_key"
    if secret_path.exists():
        existing = secret_path.read_text(encoding="utf-8").strip()
        if existing:
            return existing
    generated = secrets.token_urlsafe(32)
    secret_path.write_text(generated, encoding="utf-8")
    try:
        os.chmod(secret_path, 0o600)
    except OSError:
        pass
    return generated


def _resolve_timezone(tz_name: str) -> tuple[str, ZoneInfo]:
    candidate = (tz_name or "UTC").strip()
    try:
        return candidate, ZoneInfo(candidate)
    except ZoneInfoNotFoundError:
        return "UTC", ZoneInfo("UTC")


@dataclass
class Settings:
    ig_user_id: str
    ig_access_token: str
    ig_api_host: str
    ig_api_version: str
    public_base_url: str

    dry_run: bool
    timezone_name: str
    timezone: ZoneInfo
    scheduler_interval_seconds: int
    container_poll_interval_seconds: int
    container_poll_timeout_seconds: int
    max_retries: int
    retry_backoff_seconds: int
    keep_media_after_publish: bool
    publish_now_wait_seconds: int
    media_url_ttl_seconds: int

    dashboard_username: str
    dashboard_password: str
    secret_key: str
    cookie_secure: bool

    host: str
    port: int
    data_dir: Path
    max_image_mb: int
    max_video_mb: int

    smtp_enabled: bool = False
    smtp_host: str = ""
    smtp_port: int = 587
    smtp_username: str = ""
    smtp_password: str = ""
    smtp_from: str = ""
    notify_email_to: str = ""
    smtp_use_tls: bool = True
    smtp_use_ssl: bool = False
    smtp_timeout_seconds: int = 15

    website_url: str = ""
    website_sync_secret: str = ""

    db_path: Path = field(init=False)
    media_dir: Path = field(init=False)

    def __post_init__(self) -> None:
        self.ig_api_host = self.ig_api_host.strip().lower().removeprefix("https://").removeprefix("http://").strip("/")
        if self.ig_api_host not in {"graph.facebook.com", "graph.instagram.com"}:
            self.ig_api_host = "graph.facebook.com"
        self.ig_api_version = self.ig_api_version.strip().lstrip("/") or "v22.0"
        if not self.ig_api_version.startswith("v"):
            self.ig_api_version = f"v{self.ig_api_version}"
        self.public_base_url = self.public_base_url.strip().rstrip("/")
        self.data_dir = Path(self.data_dir).resolve()
        self.data_dir.mkdir(parents=True, exist_ok=True)
        self.media_dir = self.data_dir / "media"
        self.media_dir.mkdir(parents=True, exist_ok=True)
        self.db_path = self.data_dir / "instabot.db"
        self.smtp_host = self.smtp_host.strip()
        self.smtp_username = self.smtp_username.strip()
        self.smtp_from = self.smtp_from.strip()
        self.notify_email_to = self.notify_email_to.strip()
        self.website_url = self.website_url.strip().rstrip("/")
        self.website_sync_secret = self.website_sync_secret.strip()

    @property
    def auth_enabled(self) -> bool:
        return bool(self.dashboard_password)

    @property
    def ig_configured(self) -> bool:
        return bool(self.ig_user_id and self.ig_access_token)

    @property
    def public_url_valid_https(self) -> bool:
        return self.public_base_url.startswith("https://")

    @property
    def api_base_url(self) -> str:
        return f"https://{self.ig_api_host}/{self.ig_api_version}"

    @property
    def max_image_bytes(self) -> int:
        return self.max_image_mb * 1024 * 1024

    @property
    def max_video_bytes(self) -> int:
        return self.max_video_mb * 1024 * 1024

    @property
    def notify_email_recipients(self) -> list[str]:
        return [addr.strip() for addr in self.notify_email_to.split(",") if addr.strip()]

    @property
    def smtp_from_address(self) -> str:
        return self.smtp_from or self.smtp_username

    @property
    def email_notifications_configured(self) -> bool:
        return bool(
            self.smtp_enabled
            and self.smtp_host
            and self.smtp_from_address
            and self.notify_email_recipients
        )

    @property
    def website_configured(self) -> bool:
        return bool(self.website_url)

    @property
    def website_disabled_reason(self) -> str | None:
        """Why the website can't be updated, or None when it can."""
        if not self.website_configured:
            return "WEBSITE_URL is not set."
        parts = urlsplit(self.website_url)
        is_local = parts.hostname in {"localhost", "127.0.0.1", "::1"}
        if not parts.hostname or not (parts.scheme == "https" or (parts.scheme == "http" and is_local)):
            return "WEBSITE_URL must start with https://."
        if len(self.website_sync_secret) < MIN_WEBSITE_SECRET_LENGTH:
            return f"WEBSITE_SYNC_SECRET must be at least {MIN_WEBSITE_SECRET_LENGTH} characters."
        if self.dry_run and not is_local:
            return "DRY_RUN is on, so the live website is not updated."
        return None

    @property
    def website_enabled(self) -> bool:
        return self.website_disabled_reason is None

    def config_warnings(self) -> list[str]:
        warnings: list[str] = []
        if self.dry_run:
            warnings.append(
                "DRY_RUN is enabled. Posts will be simulated locally and not sent to Instagram."
            )
        else:
            if not self.ig_configured:
                warnings.append(
                    "Instagram credentials (IG_USER_ID / IG_ACCESS_TOKEN) are missing."
                )
            if not self.public_base_url:
                warnings.append(
                    "PUBLIC_BASE_URL is not set. Meta servers need a public HTTPS URL to fetch uploaded media."
                )
            elif not self.public_url_valid_https:
                warnings.append(
                    "PUBLIC_BASE_URL must use https:// for Instagram Graph API to fetch media reliably."
                )
        if not self.auth_enabled:
            warnings.append(
                "DASHBOARD_PASSWORD is empty. Set it before exposing this dashboard to the internet."
            )
        elif self.public_url_valid_https and not self.cookie_secure:
            warnings.append(
                "COOKIE_SECURE is false while PUBLIC_BASE_URL uses HTTPS. Set COOKIE_SECURE=true in production."
            )
        if self.media_url_ttl_seconds < self.container_poll_timeout_seconds:
            warnings.append(
                "MEDIA_URL_TTL_SECONDS is shorter than CONTAINER_POLL_TIMEOUT_SECONDS; signed media URLs may expire mid-processing."
            )
        if self.smtp_enabled and not self.email_notifications_configured:
            warnings.append(
                "EMAIL_NOTIFICATIONS_ENABLED is true, but SMTP settings (SMTP_HOST, SMTP_FROM/SMTP_USERNAME, NOTIFY_EMAIL_TO) are incomplete."
            )
        if self.website_configured and self.website_disabled_reason:
            warnings.append(f"Website updates are off: {self.website_disabled_reason}")
        return warnings


def load_settings(overrides: dict[str, object] | None = None) -> Settings:
    raw_data_dir = str((overrides or {}).get("data_dir") or os.getenv("DATA_DIR") or "./data")
    data_dir = Path(raw_data_dir).resolve()

    raw_secret = str((overrides or {}).get("secret_key") or os.getenv("SECRET_KEY") or "")
    secret_key = _load_or_create_secret(data_dir, raw_secret)

    raw_tz = str((overrides or {}).get("timezone_name") or os.getenv("TIMEZONE") or "UTC")
    tz_name, tz_info = _resolve_timezone(raw_tz)

    kwargs: dict[str, object] = {
        "ig_user_id": os.getenv("IG_USER_ID", "").strip(),
        "ig_access_token": os.getenv("IG_ACCESS_TOKEN", "").strip(),
        "ig_api_host": os.getenv("IG_API_HOST", "graph.facebook.com"),
        "ig_api_version": os.getenv("IG_API_VERSION", "v22.0"),
        "public_base_url": os.getenv("PUBLIC_BASE_URL", ""),
        "dry_run": _parse_bool(os.getenv("DRY_RUN"), default=True),
        "timezone_name": tz_name,
        "timezone": tz_info,
        "scheduler_interval_seconds": _parse_int(os.getenv("SCHEDULER_INTERVAL_SECONDS"), 15, min_value=2),
        "container_poll_interval_seconds": _parse_int(os.getenv("CONTAINER_POLL_INTERVAL_SECONDS"), 5, min_value=1),
        "container_poll_timeout_seconds": _parse_int(os.getenv("CONTAINER_POLL_TIMEOUT_SECONDS"), 600, min_value=10),
        "max_retries": _parse_int(os.getenv("MAX_RETRIES"), 3, min_value=0),
        "retry_backoff_seconds": _parse_int(os.getenv("RETRY_BACKOFF_SECONDS"), 60, min_value=5),
        "keep_media_after_publish": _parse_bool(os.getenv("KEEP_MEDIA_AFTER_PUBLISH"), default=True),
        "publish_now_wait_seconds": _parse_int(os.getenv("PUBLISH_NOW_WAIT_SECONDS"), 10, min_value=0),
        "media_url_ttl_seconds": _parse_int(os.getenv("MEDIA_URL_TTL_SECONDS"), 86400, min_value=60),
        "dashboard_username": os.getenv("DASHBOARD_USERNAME", "admin").strip() or "admin",
        "dashboard_password": os.getenv("DASHBOARD_PASSWORD", ""),
        "secret_key": secret_key,
        "cookie_secure": _parse_bool(os.getenv("COOKIE_SECURE"), default=False),
        "host": os.getenv("HOST", "0.0.0.0").strip() or "0.0.0.0",
        "port": _parse_int(os.getenv("PORT"), 8000, min_value=1),
        "data_dir": data_dir,
        "max_image_mb": _parse_int(os.getenv("MAX_IMAGE_MB"), 8, min_value=1),
        "max_video_mb": _parse_int(os.getenv("MAX_VIDEO_MB"), 100, min_value=1),
        "smtp_enabled": _parse_bool(os.getenv("EMAIL_NOTIFICATIONS_ENABLED"), default=False),
        "smtp_host": os.getenv("SMTP_HOST", ""),
        "smtp_port": _parse_int(os.getenv("SMTP_PORT"), 587, min_value=1),
        "smtp_username": os.getenv("SMTP_USERNAME", ""),
        "smtp_password": os.getenv("SMTP_PASSWORD", ""),
        "smtp_from": os.getenv("SMTP_FROM", ""),
        "notify_email_to": os.getenv("NOTIFY_EMAIL_TO", ""),
        "smtp_use_tls": _parse_bool(os.getenv("SMTP_USE_TLS"), default=True),
        "smtp_use_ssl": _parse_bool(os.getenv("SMTP_USE_SSL"), default=False),
        "smtp_timeout_seconds": _parse_int(os.getenv("SMTP_TIMEOUT_SECONDS"), 15, min_value=1),
        "website_url": os.getenv("WEBSITE_URL", ""),
        "website_sync_secret": os.getenv("WEBSITE_SYNC_SECRET", ""),
    }

    if overrides:
        for k, v in overrides.items():
            if k in kwargs:
                kwargs[k] = v
        if "timezone_name" in overrides and "timezone" not in overrides:
            tname, tinfo = _resolve_timezone(str(overrides["timezone_name"]))
            kwargs["timezone_name"] = tname
            kwargs["timezone"] = tinfo

    return Settings(**kwargs)  # type: ignore[arg-type]
