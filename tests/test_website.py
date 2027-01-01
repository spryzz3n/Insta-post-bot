from __future__ import annotations

import base64
import hashlib
import hmac
import json
import sqlite3
import time
from pathlib import Path
from typing import Any

import httpx
import pytest
from fastapi.testclient import TestClient

from app.db import Database, utc_now
from app.main import create_app
from app.website import WebsiteError, WebsiteSync, summary_from_caption
from tests.test_instabot import _make_png_bytes, _make_settings

SECRET = "s" * 40
SITE = {"website_url": "http://localhost:3000", "website_sync_secret": SECRET}


class FakeWebsite:
    """Checks signatures and remembers messages, like the real endpoint."""

    def __init__(self) -> None:
        self.status = 200
        self.covers: list[bytes] = []
        self.syncs: list[dict[str, Any]] = []
        self.transport = httpx.MockTransport(self.handle)

    def handle(self, request: httpx.Request) -> httpx.Response:
        if request.url.host == "cdn.example":
            return httpx.Response(200, content=_make_png_bytes())
        if self.status != 200:
            return httpx.Response(self.status, json={"error": f"problem with {SECRET}"})
        timestamp = request.headers["X-InstaBot-Timestamp"]
        expected = hmac.new(SECRET.encode(), timestamp.encode() + b"." + request.content, hashlib.sha256)
        assert hmac.compare_digest(request.headers["X-InstaBot-Signature"], expected.hexdigest())
        assert abs(time.time() - int(timestamp)) < 5
        message = json.loads(request.content)
        if message["type"] == "cover":
            image = base64.b64decode(message["image"])
            self.covers.append(image)
            return httpx.Response(200, json={"cover": hashlib.sha256(image).hexdigest()[:32] + ".jpg"})
        self.syncs.append(message)
        return httpx.Response(200, json={"ok": True})


def _wait(check, timeout: float = 5.0) -> None:
    end = time.time() + timeout
    while not check():
        assert time.time() < end, "timed out"
        time.sleep(0.02)


def _upload(client: TestClient, color=(1, 2, 3, 255), **data: str) -> httpx.Response:
    return client.post(
        "/api/posts",
        files={"file": ("p.png", _make_png_bytes(color), "image/png")},
        data={"caption": "Quiz done! #quiz\n\nGreat turnout", "publish_now": "true", **data},
    )


def test_publish_edit_and_delete_keep_website_in_step(tmp_path: Path):
    site = FakeWebsite()
    app = create_app(_make_settings(tmp_path, **SITE), website_transport=site.transport, start_scheduler=False)
    with TestClient(app) as client:
        hidden = _upload(client).json()["post"]
        assert hidden["status"] == "published"
        post = _upload(client, website_section="weekly", website_title=" Quiz  2 results ").json()["post"]
        _wait(lambda: site.syncs)

        assert len(site.covers) == 1 and site.covers[0][:3] == b"\xff\xd8\xff"
        [item] = site.syncs[-1]["updates"]
        assert site.syncs[-1]["reels"] == []
        assert item["id"] == post["id"]
        assert item["title"] == "Quiz 2 results"
        assert item["summary"] == "Quiz done! Great turnout"
        assert item["isVideo"] is False
        cover = item["cover"]
        _wait(lambda: not client.get("/api/status").json()["website_pending"])
        assert client.get(f"/api/posts/{post['id']}").json()["post"]["website_synced_at"]

        # Edit after publishing: no second cover upload.
        url = f"/api/posts/{post['id']}/website"
        body = {"section": "weekly", "title": "New title", "summary": "Typed"}
        assert client.put(url, json=body).status_code == 200
        _wait(lambda: len(site.syncs) == 2)
        assert site.syncs[-1]["updates"][0]["title"] == "New title"
        assert site.syncs[-1]["updates"][0]["summary"] == "Typed"
        assert len(site.covers) == 1

        # Take it off: the cover is deleted too, and only once.
        assert client.put(url, json={"section": "none"}).status_code == 200
        _wait(lambda: len(site.syncs) == 3)
        assert site.syncs[-1]["updates"] == [] and site.syncs[-1]["removeCovers"] == [cover]
        _wait(lambda: not client.get("/api/status").json()["website_pending"])
        assert client.post("/api/settings/website-sync").json() == {"ok": True}
        assert site.syncs[-1]["removeCovers"] == []

        # Put it back, then delete the post.
        client.put(url, json=body)
        _wait(lambda: len(site.syncs) == 5)
        _wait(lambda: not client.get("/api/status").json()["website_pending"])
        assert client.delete(f"/api/posts/{post['id']}").status_code == 200
        _wait(lambda: len(site.syncs) == 6)
        assert site.syncs[-1]["updates"] == [] and site.syncs[-1]["removeCovers"] == [cover]


def test_website_failure_never_fails_the_post_and_is_retried(tmp_path: Path):
    site = FakeWebsite()
    site.status = 500
    app = create_app(_make_settings(tmp_path, **SITE), website_transport=site.transport, start_scheduler=False)
    with TestClient(app) as client:
        post = _upload(client, website_section="weekly", website_title="Hi").json()["post"]
        assert post["status"] == "published"
        _wait(lambda: client.get("/api/status").json()["website_error"])
        status = client.get("/api/status").json()
        assert status["website_pending"] is True
        assert SECRET not in status["website_error"]
        assert app.state.db.get_state("website_retry_at") > utc_now().strftime("%Y-%m-%dT%H:%M:%SZ")

        failed = client.post("/api/settings/website-sync")
        assert failed.status_code == 400 and SECRET not in failed.text

        site.status = 200
        assert client.post("/api/settings/website-sync").json() == {"ok": True}
        status = client.get("/api/status").json()
        assert status["website_pending"] is False and status["website_error"] == ""
        assert site.syncs[-1]["updates"][0]["title"] == "Hi"


def test_website_field_validation(tmp_path: Path):
    app = create_app(_make_settings(tmp_path, **SITE), website_transport=FakeWebsite().transport, start_scheduler=False)
    with TestClient(app) as client:
        for data in (
            {"website_section": "learn", "website_title": "Photo"},
            {"website_section": "weekly", "website_title": "  "},
            {"website_section": "weekly", "website_title": "x" * 101},
            {"website_section": "weekly", "website_title": "ok", "website_summary": "x" * 301},
            {"website_section": "other", "website_title": "ok"},
        ):
            assert _upload(client, **data).status_code == 400, data
        assert client.get("/api/posts").json()["posts"] == []
        assert client.put("/api/posts/missing/website", json={"section": "none"}).status_code == 404


def test_website_settings_are_checked(tmp_path: Path):
    def reason(**overrides: Any) -> str | None:
        return _make_settings(tmp_path, **{**SITE, **overrides}).website_disabled_reason

    assert reason() is None
    assert "not set" in reason(website_url="")
    assert "https" in reason(website_url="http://example.com", dry_run=False)
    assert "32" in reason(website_sync_secret="short")
    assert "DRY_RUN" in reason(website_url="https://example.com")
    assert reason(website_url="https://example.com/", dry_run=False) is None


def test_website_requires_login(tmp_path: Path):
    cfg = _make_settings(tmp_path, dashboard_password="pw", **SITE)
    with TestClient(create_app(cfg, start_scheduler=False)) as client:
        assert client.post("/api/settings/website-sync").status_code == 401
        assert client.put("/api/posts/x/website", json={}).status_code == 401


def _add_published(db: Database, media_id: str, **fields: Any) -> dict[str, Any]:
    post = db.create_post(
        media_type="reel", caption="c", filename="gone.mp4", original_filename="a.mp4", mime_type="video/mp4",
        file_size=1, scheduled_at=utc_now(), max_retries=0, **fields,
    )
    return db.mark_published(post["id"], ig_media_id=media_id)  # type: ignore[return-value]


@pytest.mark.asyncio
async def test_live_sync_uses_instagram_cover_and_skips_dry_run_posts(tmp_path: Path):
    class FakeInstagram:
        async def get_permalink(self, media_id: str) -> str:
            return f"https://www.instagram.com/reel/{media_id}/"

        async def get_image_url(self, media_id: str) -> str:
            return "https://cdn.example/cover.jpg"

    cfg = _make_settings(tmp_path, dry_run=False, **SITE)
    db = Database(cfg.db_path)
    site = FakeWebsite()
    sync = WebsiteSync(cfg, db, FakeInstagram(), transport=site.transport)  # type: ignore[arg-type]
    _add_published(db, "dry_media_1", website_section="learn", website_title="Simulated")
    for n in range(5):
        _add_published(db, str(n), website_section="learn", website_title=f"Reel {n}")
    await sync.sync()
    [message] = site.syncs
    assert len(message["reels"]) == 3
    assert all(r["title"].startswith("Reel") and r["cover"] and r["isVideo"] for r in message["reels"])
    assert all(r["permalink"].startswith("https://www.instagram.com/reel/") for r in message["reels"])


@pytest.mark.asyncio
async def test_change_during_sync_stays_pending(tmp_path: Path):
    cfg = _make_settings(tmp_path, **SITE)
    db = Database(cfg.db_path)
    site = FakeWebsite()

    def handler(request: httpx.Request) -> httpx.Response:
        db.request_website_sync()
        return site.handle(request)

    db.request_website_sync()
    await WebsiteSync(cfg, db, None, transport=httpx.MockTransport(handler)).sync()  # type: ignore[arg-type]
    assert db.website_sync_pending()

    bad = WebsiteSync(cfg, db, None, transport=httpx.MockTransport(lambda r: httpx.Response(404, text="no")))  # type: ignore[arg-type]
    with pytest.raises(WebsiteError, match="WEBSITE_URL"):
        await bad.sync()


def test_existing_database_gains_website_columns(tmp_path: Path):
    path = tmp_path / "old.db"
    db = Database(path)
    _add_published(db, "1")
    with sqlite3.connect(path) as conn:
        for name in ("section", "title", "summary", "cover", "synced_at"):
            conn.execute(f"ALTER TABLE posts DROP COLUMN website_{name}")
    conn.close()
    [post] = Database(path).list_posts()
    assert post["website_section"] == "none" and post["website_cover"] is None


def test_summary_from_caption():
    assert summary_from_caption("Hello #a #b\n\nworld") == "Hello world"
    long = summary_from_caption("word " * 100)
    assert len(long) <= 200 and long.endswith("word…")
