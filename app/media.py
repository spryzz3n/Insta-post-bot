from __future__ import annotations

import asyncio
import hashlib
import hmac
import io
import json
import logging
import math
import mimetypes
import shutil
import subprocess
import time
import uuid
from pathlib import Path
from typing import Any, Callable

from fastapi import UploadFile
from PIL import Image, ImageOps, UnidentifiedImageError

from app.config import Settings

logger = logging.getLogger(__name__)

ALLOWED_IMAGE_EXTS = {".jpg", ".jpeg", ".png", ".webp"}
ALLOWED_VIDEO_EXTS = {".mp4", ".mov"}

ALLOWED_IMAGE_MIMES = {"image/jpeg", "image/png", "image/webp"}
ALLOWED_VIDEO_MIMES = {"video/mp4", "video/quicktime"}

# Instagram Graph API photo aspect ratio limits (4:5 to 1.91:1), with small rounding tolerance.
MIN_PHOTO_ASPECT_RATIO = 0.795
MAX_PHOTO_ASPECT_RATIO = 1.915

# Instagram Reels duration limits (seconds) and supported codecs.
MIN_REEL_DURATION_SECONDS = 3.0
MAX_REEL_DURATION_SECONDS = 900.0
ALLOWED_REEL_VIDEO_CODECS = {"h264", "hevc"}
ALLOWED_REEL_AUDIO_CODECS = {"aac"}

# ISO BMFF / QuickTime container box types expected at byte offset 4.
VIDEO_CONTAINER_BOX_TYPES = {b"ftyp", b"moov", b"mdat", b"wide", b"free", b"skip"}

CHUNK_SIZE = 1024 * 1024  # 1 MiB


class MediaValidationError(ValueError):
    """Raised when an uploaded media file fails validation."""


def sign_media_filename(secret_key: str, filename: str, expires_at: int | None = None) -> str:
    payload = filename if expires_at is None else f"{filename}:{expires_at}"
    digest = hmac.new(
        secret_key.encode("utf-8"),
        payload.encode("utf-8"),
        hashlib.sha256,
    ).hexdigest()
    return digest[:24]


def verify_media_signature(
    secret_key: str,
    filename: str,
    signature: str,
    expires_at: int | None = None,
) -> bool:
    if expires_at is not None and expires_at <= int(time.time()):
        return False
    expected = sign_media_filename(secret_key, filename, expires_at=expires_at)
    return hmac.compare_digest(expected, signature)


def build_media_path(filename: str, settings: Settings, *, expires_at: int | None = None) -> str:
    exp = expires_at if expires_at is not None else int(time.time()) + settings.media_url_ttl_seconds
    sig = sign_media_filename(settings.secret_key, filename, expires_at=exp)
    return f"/media/{exp}/{sig}/{filename}"


def build_public_media_url(filename: str, settings: Settings) -> str:
    if not settings.public_base_url:
        raise RuntimeError(
            "PUBLIC_BASE_URL is not configured. Set it to your server's public HTTPS URL."
        )
    return f"{settings.public_base_url}{build_media_path(filename, settings)}"


def resolve_safe_media_file(media_dir: Path, filename: str) -> Path | None:
    if not filename or "/" in filename or "\\" in filename or ".." in filename:
        return None
    root = media_dir.resolve()
    candidate = (root / filename).resolve()
    if candidate.parent != root:
        return None
    if not candidate.is_file():
        return None
    return candidate


def delete_media_file(media_dir: Path, filename: str | None) -> None:
    if not filename:
        return
    path = resolve_safe_media_file(media_dir, filename)
    if path is not None:
        try:
            path.unlink()
        except OSError:
            pass


def guess_media_type(filename: str, content_type: str | None) -> str:
    ext = Path(filename or "").suffix.lower()
    ctype = (content_type or "").split(";", 1)[0].strip().lower()
    if ext in ALLOWED_IMAGE_EXTS or ctype in ALLOWED_IMAGE_MIMES:
        return "photo"
    if ext in ALLOWED_VIDEO_EXTS or ctype in ALLOWED_VIDEO_MIMES:
        return "reel"
    raise MediaValidationError(
        "Unsupported file type. Upload a Photo (.jpg, .jpeg, .png, .webp) or Reel (.mp4, .mov)."
    )


def _convert_to_jpeg(raw_bytes: bytes, dest_path: Path, *, validate_aspect_ratio: bool = False) -> int:
    try:
        with Image.open(io.BytesIO(raw_bytes)) as img:
            img = ImageOps.exif_transpose(img)
            if validate_aspect_ratio:
                width, height = img.size
                if width <= 0 or height <= 0:
                    raise MediaValidationError("Image has invalid dimensions.")
                ratio = width / height
                if ratio < MIN_PHOTO_ASPECT_RATIO or ratio > MAX_PHOTO_ASPECT_RATIO:
                    raise MediaValidationError(
                        f"Photo aspect ratio ({width}x{height}, {ratio:.2f}:1) is outside Instagram's allowed range (4:5 to 1.91:1)."
                    )
            if img.mode in ("RGBA", "LA", "P"):
                background = Image.new("RGB", img.size, (255, 255, 255))
                if img.mode == "P":
                    img = img.convert("RGBA")
                alpha = img.split()[-1] if "A" in img.mode else None
                background.paste(img.convert("RGB"), mask=alpha)
                img = background
            elif img.mode != "RGB":
                img = img.convert("RGB")
            img.save(dest_path, format="JPEG", quality=92, optimize=True)
    except MediaValidationError:
        raise
    except (UnidentifiedImageError, Image.DecompressionBombError, OSError) as exc:
        raise MediaValidationError(f"Invalid or corrupted image file: {exc}") from exc
    return dest_path.stat().st_size


async def _read_upload_bounded(upload: UploadFile, max_bytes: int) -> bytes:
    buf = bytearray()
    while True:
        chunk = await upload.read(CHUNK_SIZE)
        if not chunk:
            break
        buf.extend(chunk)
        if len(buf) > max_bytes:
            raise MediaValidationError(
                f"File exceeds maximum allowed size of {max_bytes // (1024 * 1024)} MB."
            )
    if not buf:
        raise MediaValidationError("Uploaded file is empty.")
    return bytes(buf)


async def save_image_upload(
    upload: UploadFile,
    settings: Settings,
    *,
    prefix: str = "photo",
    on_filename: Callable[[str], None] | None = None,
) -> tuple[str, str, int]:
    """Validate and save an image as JPEG (required by Instagram Graph API)."""
    original_name = Path(upload.filename or "image.jpg").name
    ext = Path(original_name).suffix.lower()
    ctype = (upload.content_type or "").split(";", 1)[0].strip().lower()
    if ext not in ALLOWED_IMAGE_EXTS and ctype not in ALLOWED_IMAGE_MIMES:
        raise MediaValidationError("Cover/photo must be a JPG, PNG, or WebP image.")

    raw = await _read_upload_bounded(upload, settings.max_image_bytes)
    filename = f"{prefix}_{uuid.uuid4().hex}.jpg"
    dest_path = settings.media_dir / filename
    if on_filename is not None:
        on_filename(filename)
    try:
        size = await asyncio.to_thread(
            _convert_to_jpeg,
            raw,
            dest_path,
            validate_aspect_ratio=(prefix == "photo"),
        )
    except Exception:
        dest_path.unlink(missing_ok=True)
        raise
    return filename, "image/jpeg", size


def _validate_video_header(video_path: Path) -> None:
    with video_path.open("rb") as fh:
        header = fh.read(12)
    if len(header) < 8 or header[4:8] not in VIDEO_CONTAINER_BOX_TYPES:
        raise MediaValidationError("Uploaded file is not a valid MP4 or MOV video container.")


def _is_attached_pic(stream: dict[str, Any]) -> bool:
    val = (stream.get("disposition") or {}).get("attached_pic")
    if isinstance(val, bool):
        return val
    try:
        return int(val or 0) != 0
    except (TypeError, ValueError):
        return bool(val)


def validate_video_file(video_path: Path) -> None:
    """Validate MP4/MOV container header and, when ffprobe is installed, codec and duration."""
    _validate_video_header(video_path)

    ffprobe_bin = shutil.which("ffprobe")
    if not ffprobe_bin:
        logger.debug("ffprobe not found on PATH; skipping deep video codec/duration validation.")
        return

    try:
        proc = subprocess.run(
            [
                ffprobe_bin,
                "-v",
                "error",
                "-show_entries",
                "format=duration:stream=codec_type,codec_name,width,height:stream_disposition=attached_pic",
                "-of",
                "json",
                str(video_path),
            ],
            capture_output=True,
            text=True,
            timeout=15,
            check=False,
        )
    except OSError as exc:
        logger.warning("Could not run ffprobe (%s); skipping deep video validation.", exc)
        return
    except subprocess.TimeoutExpired as exc:
        raise MediaValidationError("Timed out inspecting uploaded video file.") from exc

    if proc.returncode != 0:
        detail = (proc.stderr or proc.stdout or "").strip()[:200]
        raise MediaValidationError(f"Invalid or corrupted video file: {detail or 'ffprobe failed'}")

    try:
        info = json.loads(proc.stdout or "{}")
    except ValueError as exc:
        raise MediaValidationError("Could not parse video metadata from ffprobe.") from exc

    streams = info.get("streams") or []
    video_streams = [
        s for s in streams
        if s.get("codec_type") == "video" and not _is_attached_pic(s)
    ]
    if not video_streams:
        raise MediaValidationError("Uploaded video does not contain a video stream.")

    video_width = video_streams[0].get("width")
    video_height = video_streams[0].get("height")
    if video_width is not None or video_height is not None:
        try:
            w = int(video_width or 0)
            h = int(video_height or 0)
        except (TypeError, ValueError) as exc:
            raise MediaValidationError("Could not determine video dimensions.") from exc
        if w <= 0 or h <= 0:
            raise MediaValidationError("Uploaded video has invalid dimensions.")

    video_codec = str(video_streams[0].get("codec_name") or "").lower()
    if video_codec and video_codec not in ALLOWED_REEL_VIDEO_CODECS:
        raise MediaValidationError(
            f"Unsupported video codec '{video_codec}'. Instagram Reels require H.264 (or HEVC)."
        )

    audio_streams = [s for s in streams if s.get("codec_type") == "audio"]
    for stream in audio_streams:
        audio_codec = str(stream.get("codec_name") or "").lower()
        if audio_codec and audio_codec not in ALLOWED_REEL_AUDIO_CODECS:
            raise MediaValidationError(
                f"Unsupported audio codec '{audio_codec}'. Instagram Reels require AAC audio."
            )

    raw_duration = (info.get("format") or {}).get("duration")
    if raw_duration is None:
        raw_duration = video_streams[0].get("duration")
    if raw_duration is not None:
        try:
            duration = float(raw_duration)
        except (TypeError, ValueError) as exc:
            raise MediaValidationError("Could not determine video duration.") from exc
        if (
            not math.isfinite(duration)
            or duration < MIN_REEL_DURATION_SECONDS
            or duration > MAX_REEL_DURATION_SECONDS
        ):
            raise MediaValidationError(
                f"Reel duration ({duration:.1f}s) is outside Instagram's allowed range (3s to 15 min)."
            )


async def save_video_upload(
    upload: UploadFile,
    settings: Settings,
    *,
    on_filename: Callable[[str], None] | None = None,
) -> tuple[str, str, int]:
    """Stream-validate and save a Reel video (.mp4 or .mov)."""
    original_name = Path(upload.filename or "reel.mp4").name
    ext = Path(original_name).suffix.lower()
    ctype = (upload.content_type or "").split(";", 1)[0].strip().lower()
    if ext not in ALLOWED_VIDEO_EXTS and ctype not in ALLOWED_VIDEO_MIMES:
        raise MediaValidationError("Reel video must be an .mp4 or .mov file.")

    if ext not in ALLOWED_VIDEO_EXTS:
        ext = ".mov" if ctype == "video/quicktime" else ".mp4"
    mime_type = "video/quicktime" if ext == ".mov" else "video/mp4"

    filename = f"reel_{uuid.uuid4().hex}{ext}"
    dest_path = settings.media_dir / filename
    if on_filename is not None:
        on_filename(filename)
    total = 0
    try:
        with dest_path.open("wb") as fh:
            while True:
                chunk = await upload.read(CHUNK_SIZE)
                if not chunk:
                    break
                total += len(chunk)
                if total > settings.max_video_bytes:
                    raise MediaValidationError(
                        f"Video exceeds maximum allowed size of {settings.max_video_mb} MB."
                    )
                fh.write(chunk)
        if total == 0:
            raise MediaValidationError("Uploaded video file is empty.")
        await asyncio.to_thread(validate_video_file, dest_path)
    except Exception:
        if dest_path.exists():
            dest_path.unlink(missing_ok=True)
        raise

    return filename, mime_type, total


def get_storage_usage_bytes(media_dir: Path) -> int:
    total = 0
    if not media_dir.exists():
        return 0
    for item in media_dir.iterdir():
        if item.is_file():
            try:
                total += item.stat().st_size
            except OSError:
                pass
    return total


def media_mime_for_path(path: Path) -> str:
    guessed, _ = mimetypes.guess_type(path.name)
    return guessed or "application/octet-stream"
