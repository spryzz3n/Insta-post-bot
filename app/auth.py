from __future__ import annotations

import base64
import hashlib
import hmac
import json
import math
import threading
import time
from collections import deque

from fastapi import Request

from app.config import Settings

SESSION_COOKIE_NAME = "instabot_session"
SESSION_TTL_SECONDS = 60 * 60 * 24 * 14  # 14 days


def _b64encode(data: bytes) -> str:
    return base64.urlsafe_b64encode(data).rstrip(b"=").decode("ascii")


def _b64decode(data: str) -> bytes:
    padding = "=" * (-len(data) % 4)
    return base64.urlsafe_b64decode((data + padding).encode("ascii"))


def verify_credentials(settings: Settings, username: str, password: str) -> bool:
    if not settings.auth_enabled:
        return True
    user_ok = hmac.compare_digest(username.encode("utf-8"), settings.dashboard_username.encode("utf-8"))
    pass_ok = hmac.compare_digest(password.encode("utf-8"), settings.dashboard_password.encode("utf-8"))
    return user_ok and pass_ok


def create_session_token(settings: Settings, username: str) -> str:
    payload = {"u": username, "exp": int(time.time()) + SESSION_TTL_SECONDS}
    encoded = _b64encode(json.dumps(payload, separators=(",", ":")).encode("utf-8"))
    sig = hmac.new(
        settings.secret_key.encode("utf-8"),
        encoded.encode("ascii"),
        hashlib.sha256,
    ).hexdigest()
    return f"{encoded}.{sig}"


def verify_session_token(settings: Settings, token: str | None) -> str | None:
    if not token or "." not in token:
        return None
    encoded, sig = token.rsplit(".", 1)
    expected = hmac.new(
        settings.secret_key.encode("utf-8"),
        encoded.encode("ascii"),
        hashlib.sha256,
    ).hexdigest()
    if not hmac.compare_digest(sig, expected):
        return None
    try:
        payload = json.loads(_b64decode(encoded).decode("utf-8"))
    except (ValueError, UnicodeDecodeError):
        return None
    if int(payload.get("exp", 0)) < int(time.time()):
        return None
    username = payload.get("u")
    return str(username) if username else None


def is_authenticated(request: Request, settings: Settings) -> bool:
    if not settings.auth_enabled:
        return True
    token = request.cookies.get(SESSION_COOKIE_NAME)
    return verify_session_token(settings, token) is not None


class LoginRateLimiter:
    """In-memory per-IP sliding-window limiter for failed login attempts."""

    def __init__(
        self,
        *,
        max_attempts: int = 10,
        window_seconds: int = 900,
        max_keys: int = 4096,
    ) -> None:
        self.max_attempts = max_attempts
        self.window_seconds = window_seconds
        self.max_keys = max_keys
        self._lock = threading.Lock()
        self._failures: dict[str, deque[float]] = {}

    def _prune_key(self, key: str, now: float) -> deque[float] | None:
        attempts = self._failures.get(key)
        if not attempts:
            return None
        cutoff = now - self.window_seconds
        while attempts and attempts[0] <= cutoff:
            attempts.popleft()
        if not attempts:
            self._failures.pop(key, None)
            return None
        return attempts

    def _evict_stale(self, now: float, key: str) -> None:
        if key in self._failures or len(self._failures) < self.max_keys:
            return
        for existing_key in list(self._failures.keys()):
            self._prune_key(existing_key, now)
        if len(self._failures) >= self.max_keys:
            oldest_key = next(iter(self._failures), None)
            if oldest_key is not None:
                self._failures.pop(oldest_key, None)

    def retry_after_seconds(self, key: str) -> int:
        now = time.monotonic()
        with self._lock:
            attempts = self._prune_key(key, now)
            if not attempts or len(attempts) < self.max_attempts:
                return 0
            remaining = self.window_seconds - (now - attempts[0])
            return max(1, math.ceil(remaining))

    def record_failure(self, key: str) -> None:
        now = time.monotonic()
        with self._lock:
            self._evict_stale(now, key)
            attempts = self._prune_key(key, now)
            if attempts is None:
                attempts = deque()
                self._failures[key] = attempts
            attempts.append(now)

    def reset(self, key: str) -> None:
        with self._lock:
            self._failures.pop(key, None)
