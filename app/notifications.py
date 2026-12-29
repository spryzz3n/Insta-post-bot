from __future__ import annotations

import smtplib
import ssl
from email.message import EmailMessage
from typing import Any

from app.config import Settings
from app.db import parse_utc, utc_now


def _sanitize_header(value: str) -> str:
    return value.replace("\r", " ").replace("\n", " ").strip()


def _format_timestamp(raw_utc: str | None, settings: Settings) -> str:
    if not raw_utc:
        return "Unknown"
    try:
        dt = parse_utc(raw_utc).astimezone(settings.timezone)
        return dt.strftime("%Y-%m-%d %H:%M:%S %Z")
    except ValueError:
        return raw_utc


def _send_email(settings: Settings, *, subject: str, body: str) -> None:
    if not settings.email_notifications_configured:
        raise RuntimeError(
            "Email notifications are not fully configured "
            "(set EMAIL_NOTIFICATIONS_ENABLED=true, SMTP_HOST, SMTP_FROM/SMTP_USERNAME, and NOTIFY_EMAIL_TO)."
        )

    from_addr = _sanitize_header(settings.smtp_from_address)
    recipients = [_sanitize_header(addr) for addr in settings.notify_email_recipients if _sanitize_header(addr)]
    if not from_addr or not recipients:
        raise RuntimeError("SMTP sender or recipient address is empty.")

    msg = EmailMessage()
    msg["From"] = from_addr
    msg["To"] = ", ".join(recipients)
    msg["Subject"] = _sanitize_header(subject)
    msg.set_content(body)

    context = ssl.create_default_context()
    timeout = float(settings.smtp_timeout_seconds)

    if settings.smtp_use_ssl:
        with smtplib.SMTP_SSL(settings.smtp_host, settings.smtp_port, timeout=timeout, context=context) as smtp:
            if settings.smtp_username:
                smtp.login(settings.smtp_username, settings.smtp_password)
            smtp.send_message(msg, from_addr=from_addr, to_addrs=recipients)
    else:
        with smtplib.SMTP(settings.smtp_host, settings.smtp_port, timeout=timeout) as smtp:
            smtp.ehlo()
            if settings.smtp_use_tls:
                smtp.starttls(context=context)
                smtp.ehlo()
            if settings.smtp_username:
                smtp.login(settings.smtp_username, settings.smtp_password)
            smtp.send_message(msg, from_addr=from_addr, to_addrs=recipients)


def send_publish_email(settings: Settings, post: dict[str, Any]) -> None:
    """Send an email notification after a post is published."""
    media_type = str(post.get("media_type") or "post").lower()
    media_label = "Reel" if media_type == "reel" else "Photo" if media_type == "photo" else media_type.title()
    dry_suffix = " (DRY RUN)" if settings.dry_run else ""
    subject = f"[InstaBot] Published {media_label}{dry_suffix}"

    lines = [
        f"Your {media_label.lower()} has been published{dry_suffix}.",
        "",
        f"Type: {media_label}",
        f"Published At: {_format_timestamp(post.get('published_at'), settings)}",
        f"Instagram Media ID: {post.get('ig_media_id') or 'N/A'}",
    ]
    permalink = post.get("ig_permalink")
    if permalink:
        lines.append(f"Link: {permalink}")
    original_name = post.get("original_filename")
    if original_name:
        lines.append(f"File: {original_name}")
    if settings.public_base_url:
        lines.append(f"Dashboard: {settings.public_base_url}")

    caption = str(post.get("caption") or "").strip()
    lines.extend(["", "Caption:", caption if caption else "(No caption)"])

    _send_email(settings, subject=subject, body="\n".join(lines) + "\n")


def send_test_email(settings: Settings) -> None:
    """Send a test email to verify SMTP configuration."""
    now_local = utc_now().astimezone(settings.timezone).strftime("%Y-%m-%d %H:%M:%S %Z")
    lines = [
        "This is a test notification from InstaBot.",
        "",
        f"Time: {now_local}",
        f"Mode: {'DRY RUN' if settings.dry_run else 'LIVE'}",
    ]
    if settings.public_base_url:
        lines.append(f"Dashboard: {settings.public_base_url}")
    _send_email(
        settings,
        subject="[InstaBot] Test Email Notification",
        body="\n".join(lines) + "\n",
    )
