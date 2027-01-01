from __future__ import annotations

import asyncio
import logging
import re
from typing import Any, Callable
from urllib.parse import quote

import httpx

from app.config import Settings

logger = logging.getLogger(__name__)

# Meta Graph API top-level error codes that are typically transient / retryable.
RETRYABLE_IG_ERROR_CODES = {1, 2, 4, 17, 32, 613, 9007}
# Meta Graph API error subcodes that are typically transient / retryable.
RETRYABLE_IG_ERROR_SUBCODES = {2207001, 2207003, 2207027}
# Meta Graph API error subcodes indicating a media container is expired or missing.
EXPIRED_CONTAINER_SUBCODES = {2207008, 2207020}
_INT_RE = re.compile(r"-?[0-9]+")


def _coerce_int(value: Any) -> int | None:
    if isinstance(value, bool):
        return None
    if isinstance(value, int):
        return value
    if isinstance(value, str):
        stripped = value.strip()
        if _INT_RE.fullmatch(stripped):
            return int(stripped)
    return None


class InstagramAPIError(RuntimeError):
    def __init__(
        self,
        message: str,
        *,
        status_code: int | None = None,
        error_code: int | None = None,
        error_subcode: int | None = None,
        retryable: bool = False,
        container_expired: bool = False,
        clear_container: bool = False,
    ) -> None:
        super().__init__(message)
        self.status_code = status_code
        self.error_code = error_code
        self.error_subcode = error_subcode
        self.retryable = retryable
        self.container_expired = container_expired
        self.clear_container = clear_container


def redact_secret(text: str, secret: str) -> str:
    if not secret:
        return text
    redacted = text.replace(secret, "[REDACTED]")
    encoded = quote(secret, safe="")
    if encoded != secret:
        redacted = redacted.replace(encoded, "[REDACTED]")
    return redacted


_redact_secret = redact_secret


def _parse_graph_error(response: httpx.Response, *, secret: str = "") -> InstagramAPIError:
    status_code = response.status_code
    message = f"Instagram API returned HTTP {status_code}"
    error_code: int | None = None
    error_subcode: int | None = None

    try:
        body = response.json()
    except ValueError:
        body = {}

    err = body.get("error") if isinstance(body, dict) else None
    if isinstance(err, dict):
        msg = err.get("message") or err.get("error_user_msg")
        title = err.get("error_user_title")
        raw_code = err.get("code")
        raw_subcode = err.get("error_subcode")
        error_code = _coerce_int(raw_code)
        error_subcode = _coerce_int(raw_subcode)
        parts: list[str] = []
        if title:
            parts.append(str(title))
        if msg:
            parts.append(str(msg))
        if parts:
            message = " - ".join(parts)
        if raw_code is not None:
            message = f"{message} (code {raw_code}"
            if raw_subcode is not None:
                message += f", subcode {raw_subcode}"
            message += ")"
        elif raw_subcode is not None:
            message = f"{message} (subcode {raw_subcode})"
    elif response.text:
        message = f"{message}: {response.text[:300]}"

    container_expired = (
        error_subcode in EXPIRED_CONTAINER_SUBCODES if error_subcode is not None else False
    )
    retryable = (
        status_code in {408, 429}
        or status_code >= 500
        or container_expired
        or (error_code in RETRYABLE_IG_ERROR_CODES if error_code is not None else False)
        or (error_subcode in RETRYABLE_IG_ERROR_SUBCODES if error_subcode is not None else False)
    )
    return InstagramAPIError(
        _redact_secret(message, secret),
        status_code=status_code,
        error_code=error_code,
        error_subcode=error_subcode,
        retryable=retryable,
        container_expired=container_expired,
    )


class InstagramClient:
    def __init__(
        self,
        settings: Settings,
        *,
        transport: httpx.AsyncBaseTransport | None = None,
    ) -> None:
        self.settings = settings
        self._transport = transport

    def _ensure_configured(self) -> None:
        if not self.settings.ig_configured:
            raise InstagramAPIError(
                "Instagram credentials (IG_USER_ID and IG_ACCESS_TOKEN) are not configured.",
                retryable=False,
            )

    def _client(self, timeout: float = 45.0) -> httpx.AsyncClient:
        return httpx.AsyncClient(timeout=timeout, transport=self._transport)

    async def _request(
        self,
        method: str,
        path: str,
        *,
        params: dict[str, Any] | None = None,
        data: dict[str, Any] | None = None,
        timeout: float = 45.0,
    ) -> dict[str, Any]:
        self._ensure_configured()
        url = f"{self.settings.api_base_url}/{path.lstrip('/')}"
        req_params = dict(params or {})
        req_data = dict(data or {})
        token = self.settings.ig_access_token
        headers = {"Authorization": f"Bearer {token}"}

        try:
            async with self._client(timeout=timeout) as client:
                response = await client.request(
                    method,
                    url,
                    params=req_params or None,
                    data=req_data or None,
                    headers=headers,
                )
        except httpx.TimeoutException as exc:
            raise InstagramAPIError(
                _redact_secret(f"Network timeout contacting Instagram API: {exc}", token),
                retryable=True,
            ) from exc
        except httpx.RequestError as exc:
            raise InstagramAPIError(
                _redact_secret(f"Network error contacting Instagram API: {exc}", token),
                retryable=True,
            ) from exc

        if response.status_code >= 400:
            raise _parse_graph_error(response, secret=token)

        try:
            payload = response.json()
        except ValueError as exc:
            raise InstagramAPIError(
                _redact_secret(f"Invalid JSON response from Instagram API: {response.text[:200]}", token),
                status_code=response.status_code,
                retryable=True,
            ) from exc

        if not isinstance(payload, dict):
            raise InstagramAPIError("Unexpected response format from Instagram API.", retryable=True)
        return payload

    async def get_account_info(self) -> dict[str, Any]:
        try:
            return await self._request(
                "GET",
                self.settings.ig_user_id,
                params={"fields": "id,username,account_type,media_count"},
            )
        except InstagramAPIError as exc:
            # Only retry with a reduced field set when Graph API rejected optional fields.
            if exc.status_code != 400 or exc.error_code in {10, 102, 190, 200}:
                raise
            return await self._request(
                "GET",
                self.settings.ig_user_id,
                params={"fields": "id,username"},
            )

    async def get_publishing_quota(self) -> dict[str, Any]:
        data = await self._request(
            "GET",
            f"{self.settings.ig_user_id}/content_publishing_limit",
            params={"fields": "config,quota_usage"},
        )
        items = data.get("data")
        if isinstance(items, list) and items:
            return items[0]
        return data

    async def create_photo_container(self, *, image_url: str, caption: str = "") -> str:
        payload: dict[str, Any] = {"image_url": image_url}
        if caption:
            payload["caption"] = caption
        data = await self._request("POST", f"{self.settings.ig_user_id}/media", data=payload)
        container_id = data.get("id")
        if not container_id:
            raise InstagramAPIError("Instagram API did not return a container ID for the photo.", retryable=True)
        return str(container_id)

    async def create_reel_container(
        self,
        *,
        video_url: str,
        caption: str = "",
        share_to_feed: bool = True,
        cover_url: str | None = None,
        thumb_offset_ms: int | None = None,
    ) -> str:
        payload: dict[str, Any] = {
            "media_type": "REELS",
            "video_url": video_url,
            "share_to_feed": "true" if share_to_feed else "false",
        }
        if caption:
            payload["caption"] = caption
        if cover_url:
            payload["cover_url"] = cover_url
        elif thumb_offset_ms is not None and thumb_offset_ms >= 0:
            payload["thumb_offset"] = str(thumb_offset_ms)

        data = await self._request("POST", f"{self.settings.ig_user_id}/media", data=payload)
        container_id = data.get("id")
        if not container_id:
            raise InstagramAPIError("Instagram API did not return a container ID for the reel.", retryable=True)
        return str(container_id)

    async def get_container_status(self, container_id: str) -> dict[str, Any]:
        return await self._request(
            "GET",
            container_id,
            params={"fields": "status_code,status"},
        )

    async def wait_for_container(
        self,
        container_id: str,
        *,
        on_status: Callable[[str, str], None] | None = None,
    ) -> str:
        poll_interval = float(self.settings.container_poll_interval_seconds)
        timeout = float(self.settings.container_poll_timeout_seconds)
        token = self.settings.ig_access_token
        loop = asyncio.get_running_loop()
        deadline = loop.time() + timeout
        last_code: str | None = None

        while True:
            info = await self.get_container_status(container_id)
            raw_status_code = str(info.get("status_code") or "")
            status_code = redact_secret(raw_status_code, token).upper()
            status_detail = redact_secret(str(info.get("status") or ""), token)

            if status_code != last_code and on_status is not None:
                on_status(status_code or "UNKNOWN", status_detail)
                last_code = status_code

            if status_code == "FINISHED":
                return "FINISHED"
            if status_code == "PUBLISHED":
                return "PUBLISHED"
            if status_code == "EXPIRED":
                raise InstagramAPIError(
                    f"Media container expired before publishing. {status_detail}".strip(),
                    retryable=True,
                    container_expired=True,
                )
            if status_code == "ERROR":
                detail = status_detail or "Meta failed to process the media file."
                raise InstagramAPIError(
                    f"Instagram media processing error: {detail}",
                    retryable=False,
                    clear_container=True,
                )

            if loop.time() >= deadline:
                safe_container_id = redact_secret(str(container_id), token)
                raise InstagramAPIError(
                    f"Timed out after {int(timeout)}s waiting for Instagram container {safe_container_id} (last status: {status_code or 'UNKNOWN'}).",
                    retryable=True,
                )
            await asyncio.sleep(poll_interval)

    async def publish_container(self, container_id: str) -> str:
        data = await self._request(
            "POST",
            f"{self.settings.ig_user_id}/media_publish",
            data={"creation_id": container_id},
        )
        media_id = data.get("id")
        if not media_id:
            raise InstagramAPIError("Instagram API did not return a published media ID.", retryable=True)
        return str(media_id)

    async def get_permalink(self, media_id: str) -> str | None:
        try:
            data = await self._request("GET", media_id, params={"fields": "permalink"})
            permalink = data.get("permalink")
            return str(permalink) if permalink else None
        except InstagramAPIError as exc:
            logger.debug("Could not fetch permalink for %s: %s", media_id, exc)
            return None

    async def get_image_url(self, media_id: str) -> str | None:
        """Temporary URL of a photo, or of a reel's cover."""
        data = await self._request("GET", media_id, params={"fields": "media_type,media_url,thumbnail_url"})
        url = data.get("thumbnail_url") if data.get("media_type") == "VIDEO" else data.get("media_url")
        return str(url) if url else None
