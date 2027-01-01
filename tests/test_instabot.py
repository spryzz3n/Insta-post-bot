from __future__ import annotations

import asyncio
import io
import json
import re
import subprocess
import time
from datetime import datetime, timedelta
from pathlib import Path
from typing import Any

import httpx
import pytest
from fastapi.testclient import TestClient
from PIL import Image

from app.config import load_settings
from app.db import Database, format_utc, utc_now
from app.instagram import InstagramAPIError, InstagramClient
from app.main import create_app
from app.media import (
    MediaValidationError,
    build_media_path,
    resolve_safe_media_file,
    sign_media_filename,
    validate_video_file,
    verify_media_signature,
)
from app.scheduler import PostScheduler


def _make_png_bytes(
    color: tuple[int, int, int, int] = (221, 42, 123, 255),
    size: tuple[int, int] = (64, 64),
) -> bytes:
    img = Image.new("RGBA", size, color)
    buf = io.BytesIO()
    img.save(buf, format="PNG")
    return buf.getvalue()


def _make_settings(tmp_path: Path, **overrides: Any):
    defaults: dict[str, Any] = {
        "data_dir": tmp_path / "data",
        "secret_key": "test-secret-key-12345",
        "dry_run": True,
        "ig_user_id": "",
        "ig_access_token": "",
        "public_base_url": "",
        "dashboard_password": "",
        # Pin these so a developer's local .env cannot affect tests (or send real email).
        "cookie_secure": False,
        "smtp_enabled": False,
        "website_url": "",
        "website_sync_secret": "",
        "timezone_name": "Asia/Kolkata",
        "container_poll_interval_seconds": 1,
        "container_poll_timeout_seconds": 10,
        "retry_backoff_seconds": 5,
        "max_retries": 2,
    }
    defaults.update(overrides)
    return load_settings(defaults)


def test_media_signature_and_path_traversal(tmp_path: Path):
    cfg = _make_settings(tmp_path)
    sample = cfg.media_dir / "photo_abc.jpg"
    sample.write_bytes(b"fake-jpg")

    sig = sign_media_filename(cfg.secret_key, "photo_abc.jpg")
    assert verify_media_signature(cfg.secret_key, "photo_abc.jpg", sig)
    assert not verify_media_signature(cfg.secret_key, "photo_abc.jpg", "deadbeef")
    assert not verify_media_signature("other-secret", "photo_abc.jpg", sig)

    future_exp = int(time.time()) + 300
    exp_sig = sign_media_filename(cfg.secret_key, "photo_abc.jpg", expires_at=future_exp)
    assert verify_media_signature(cfg.secret_key, "photo_abc.jpg", exp_sig, expires_at=future_exp)
    assert not verify_media_signature(cfg.secret_key, "photo_abc.jpg", exp_sig, expires_at=future_exp + 1)
    assert not verify_media_signature(cfg.secret_key, "photo_abc.jpg", sig, expires_at=future_exp)

    past_exp = int(time.time()) - 10
    expired_sig = sign_media_filename(cfg.secret_key, "photo_abc.jpg", expires_at=past_exp)
    assert not verify_media_signature(cfg.secret_key, "photo_abc.jpg", expired_sig, expires_at=past_exp)

    assert resolve_safe_media_file(cfg.media_dir, "photo_abc.jpg") == sample.resolve()
    assert resolve_safe_media_file(cfg.media_dir, "../secret.txt") is None
    assert resolve_safe_media_file(cfg.media_dir, "sub/photo_abc.jpg") is None
    assert resolve_safe_media_file(cfg.media_dir, "..\\photo_abc.jpg") is None


def test_db_due_posts_retry_and_recovery(tmp_path: Path):
    cfg = _make_settings(tmp_path)
    db = Database(cfg.db_path)

    past = utc_now() - timedelta(minutes=5)
    future = utc_now() + timedelta(hours=2)

    p1 = db.create_post(
        media_type="photo",
        caption="Due now",
        filename="a.jpg",
        original_filename="a.jpg",
        mime_type="image/jpeg",
        file_size=100,
        scheduled_at=past,
        max_retries=2,
    )
    db.create_post(
        media_type="reel",
        caption="Future",
        filename="b.mp4",
        original_filename="b.mp4",
        mime_type="video/mp4",
        file_size=200,
        scheduled_at=future,
        max_retries=2,
    )

    due = db.get_due_posts()
    assert [p["id"] for p in due] == [p1["id"]]

    # Simulate crash while publishing with an existing container ID
    assert db.claim_post_for_publishing(p1["id"]) is True
    assert db.claim_post_for_publishing(p1["id"]) is False
    db.set_container_id(p1["id"], "container_999")

    recovered = db.recover_stuck_publishing()
    assert recovered == 1

    post_after = db.get_post(p1["id"])
    assert post_after is not None
    assert post_after["status"] == "scheduled"
    assert post_after["ig_container_id"] == "container_999"


@pytest.mark.asyncio
async def test_instagram_client_photo_and_reel_flow(tmp_path: Path):
    calls: list[tuple[str, str]] = []
    status_polls = {"count": 0}

    def handler(request: httpx.Request) -> httpx.Response:
        calls.append((request.method, str(request.url)))
        assert request.headers.get("authorization") == "Bearer tok_abc"
        assert "access_token=" not in str(request.url)
        assert "access_token=" not in request.content.decode("utf-8")
        path = request.url.path

        if request.method == "POST" and path.endswith("/12345/media"):
            body = request.content.decode("utf-8")
            if "media_type=REELS" in body:
                assert "video_url=" in body
                assert "share_to_feed=false" in body
                assert "thumb_offset=1500" in body
                return httpx.Response(200, json={"id": "reel_container_1"})
            assert "image_url=" in body
            return httpx.Response(200, json={"id": "photo_container_1"})

        if request.method == "GET" and path.endswith("/reel_container_1"):
            status_polls["count"] += 1
            if status_polls["count"] == 1:
                return httpx.Response(200, json={"status_code": "IN_PROGRESS", "status": "Processing"})
            return httpx.Response(200, json={"status_code": "FINISHED", "status": "Finished"})

        if request.method == "GET" and path.endswith("/photo_container_1"):
            return httpx.Response(200, json={"status_code": "FINISHED"})

        if request.method == "POST" and path.endswith("/12345/media_publish"):
            body = request.content.decode("utf-8")
            if "reel_container_1" in body:
                return httpx.Response(200, json={"id": "ig_reel_777"})
            return httpx.Response(200, json={"id": "ig_photo_555"})

        if request.method == "GET" and path.endswith("/ig_photo_555"):
            return httpx.Response(200, json={"permalink": "https://www.instagram.com/p/photo555/"})

        if request.method == "GET" and path.endswith("/ig_reel_777"):
            return httpx.Response(200, json={"permalink": "https://www.instagram.com/reel/reel777/"})

        if request.method == "GET" and path.endswith("/content_publishing_limit"):
            return httpx.Response(200, json={"data": [{"quota_usage": 3, "config": {"quota_total": 50}}]})

        if request.method == "GET" and path.endswith("/12345"):
            return httpx.Response(200, json={"id": "12345", "username": "my_brand", "account_type": "BUSINESS"})

        return httpx.Response(404, json={"error": {"message": f"Unhandled {path}"}})

    cfg = _make_settings(
        tmp_path,
        dry_run=False,
        ig_user_id="12345",
        ig_access_token="tok_abc",
        ig_api_host="graph.instagram.com",
        ig_api_version="v22.0",
        public_base_url="https://bot.example.com",
        container_poll_interval_seconds=0.01,  # type: ignore[arg-type]
    )
    transport = httpx.MockTransport(handler)
    client = InstagramClient(cfg, transport=transport)

    acct = await client.get_account_info()
    assert acct["username"] == "my_brand"
    assert calls[0][1].startswith("https://graph.instagram.com/v22.0/12345")

    quota = await client.get_publishing_quota()
    assert quota["quota_usage"] == 3

    photo_cid = await client.create_photo_container(image_url="https://bot.example.com/media/sig/a.jpg", caption="Hello")
    assert await client.wait_for_container(photo_cid) == "FINISHED"
    photo_id = await client.publish_container(photo_cid)
    assert photo_id == "ig_photo_555"
    assert await client.get_permalink(photo_id) == "https://www.instagram.com/p/photo555/"

    reel_cid = await client.create_reel_container(
        video_url="https://bot.example.com/media/sig/r.mp4",
        caption="Watch this",
        share_to_feed=False,
        thumb_offset_ms=1500,
    )
    assert await client.wait_for_container(reel_cid) == "FINISHED"
    assert status_polls["count"] == 2
    reel_id = await client.publish_container(reel_cid)
    assert reel_id == "ig_reel_777"


@pytest.mark.asyncio
async def test_scheduler_live_retry_and_container_resume(tmp_path: Path):
    cfg = _make_settings(
        tmp_path,
        dry_run=False,
        ig_user_id="12345",
        ig_access_token="tok_abc",
        public_base_url="https://bot.example.com",
        max_retries=2,
        retry_backoff_seconds=5,
    )
    db = Database(cfg.db_path)
    (cfg.media_dir / "reel_1.mp4").write_bytes(b"fake-video")

    post = db.create_post(
        media_type="reel",
        caption="Retry test",
        filename="reel_1.mp4",
        original_filename="reel_1.mp4",
        mime_type="video/mp4",
        file_size=10,
        scheduled_at=utc_now() - timedelta(minutes=1),
        max_retries=2,
    )

    class FlakyClient:
        def __init__(self):
            self.create_calls = 0
            self.publish_calls = 0

        async def create_reel_container(self, **_kwargs):
            self.create_calls += 1
            return "c_resume_1"

        async def wait_for_container(self, _cid, on_status=None):
            if on_status:
                on_status("FINISHED", "")
            return "FINISHED"

        async def publish_container(self, _cid):
            self.publish_calls += 1
            if self.publish_calls == 1:
                raise InstagramAPIError("Temporary outage", status_code=503, retryable=True)
            return "ig_final_99"

        async def get_permalink(self, _mid):
            return "https://www.instagram.com/reel/final99/"

    fake = FlakyClient()
    sched = PostScheduler(cfg, db, fake)  # type: ignore[arg-type]

    # First attempt: creates container, fails transiently on publish -> back to scheduled
    after_first = await sched.publish_post(post["id"])
    assert after_first is not None
    assert after_first["status"] == "scheduled"
    assert after_first["ig_container_id"] == "c_resume_1"
    assert after_first["next_retry_at"] is not None
    assert fake.create_calls == 1

    # Second attempt: resumes c_resume_1 WITHOUT creating a duplicate container
    after_second = await sched.publish_post(post["id"])
    assert after_second is not None
    assert after_second["status"] == "published"
    assert after_second["ig_media_id"] == "ig_final_99"
    assert after_second["ig_permalink"] == "https://www.instagram.com/reel/final99/"
    assert fake.create_calls == 1
    assert fake.publish_calls == 2


def test_api_upload_png_to_jpeg_edit_and_dry_run_publish(tmp_path: Path):
    cfg = _make_settings(tmp_path, dry_run=True, dashboard_password="")
    app = create_app(cfg, start_scheduler=False)

    with TestClient(app) as client:
        assert client.get("/health").status_code == 200
        assert client.get("/").status_code == 200

        future_local = (datetime.now(cfg.timezone) + timedelta(hours=3)).strftime("%Y-%m-%dT%H:%M")
        resp = client.post(
            "/api/posts",
            files={"file": ("sunset.png", _make_png_bytes(), "image/png")},
            data={
                "caption": "Hello #instabot",
                "scheduled_at": future_local,
                "publish_now": "false",
            },
        )
        assert resp.status_code == 201, resp.text
        created = resp.json()["post"]
        assert created["media_type"] == "photo"
        assert created["mime_type"] == "image/jpeg"
        assert created["filename"].endswith(".jpg")
        assert created["status"] == "scheduled"

        # Signed expiring media route works; tampered/expired/legacy URLs rejected
        media_resp = client.get(created["media_url"])
        assert media_resp.status_code == 200
        assert media_resp.headers["content-type"].startswith("image/jpeg")
        assert media_resp.headers["cache-control"].startswith("public, max-age=")
        assert media_resp.headers["x-content-type-options"] == "nosniff"
        assert media_resp.headers["x-frame-options"] == "DENY"
        assert media_resp.headers["referrer-policy"] == "same-origin"

        _, _, exp_str, valid_sig, fname = created["media_url"].split("/")
        assert client.get(f"/media/{exp_str}/{'0' * 24}/{fname}").status_code == 403
        assert client.get(f"/media/{int(exp_str) + 1}/{valid_sig}/{fname}").status_code == 403
        expired_url = build_media_path(created["filename"], cfg, expires_at=int(time.time()) - 60)
        assert client.get(expired_url).status_code == 403
        legacy_sig = sign_media_filename(cfg.secret_key, created["filename"])
        assert client.get(f"/media/{legacy_sig}/{fname}").status_code == 404

        # API responses carry no-store
        status_resp = client.get("/api/status")
        assert status_resp.status_code == 200
        assert status_resp.headers["cache-control"] == "no-store"

        # Edit caption
        edit_resp = client.patch(f"/api/posts/{created['id']}", json={"caption": "Updated caption!"})
        assert edit_resp.status_code == 200
        assert edit_resp.json()["post"]["caption"] == "Updated caption!"

        # Trigger immediate publish (dry run)
        pub_resp = client.post(f"/api/posts/{created['id']}/publish-now")
        assert pub_resp.status_code == 200
        published = pub_resp.json()["post"]
        assert published["status"] == "published"
        assert published["ig_media_id"].startswith("dry_media_")

        # Logs recorded
        detail = client.get(f"/api/posts/{created['id']}").json()
        assert len(detail["logs"]) >= 3

        # Delete removes file
        del_resp = client.delete(f"/api/posts/{created['id']}")
        assert del_resp.status_code == 200
        assert resolve_safe_media_file(cfg.media_dir, created["filename"]) is None


def test_api_dashboard_auth_and_reel_upload(tmp_path: Path):
    cfg = _make_settings(
        tmp_path,
        dry_run=True,
        dashboard_username="owner",
        dashboard_password="super-secret-password",
    )
    app = create_app(cfg, start_scheduler=False)

    with TestClient(app) as client:
        # Unauthenticated API call blocked
        assert client.get("/api/posts").status_code == 401
        assert client.get("/api/auth/me").json()["authenticated"] is False

        # Wrong password rejected
        bad = client.post("/api/auth/login", json={"username": "owner", "password": "wrong"})
        assert bad.status_code == 401

        # Correct login grants access
        good = client.post("/api/auth/login", json={"username": "owner", "password": "super-secret-password"})
        assert good.status_code == 200
        assert client.get("/api/posts").status_code == 200

        # Upload a Reel with a custom PNG cover
        sched_utc = format_utc(utc_now() + timedelta(hours=1))
        reel_resp = client.post(
            "/api/posts",
            files={
                "file": ("clip.mp4", b"\x00\x00\x00\x18ftypmp42fakevideo", "video/mp4"),
                "cover": ("cover.png", _make_png_bytes((34, 197, 94, 255)), "image/png"),
            },
            data={
                "caption": "My new reel!",
                "scheduled_at": sched_utc,
                "share_to_feed": "true",
                "thumb_offset_ms": "1200",
            },
        )
        assert reel_resp.status_code == 201, reel_resp.text
        reel = reel_resp.json()["post"]
        assert reel["media_type"] == "reel"
        assert reel["cover_filename"] is not None
        assert reel["cover_filename"].endswith(".jpg")
        assert reel["thumb_offset_ms"] == 1200

        # Meta-accessible signed media URL works even WITHOUT dashboard auth cookie
        client.post("/api/auth/logout")
        assert client.get("/api/posts").status_code == 401
        assert client.get(reel["media_url"]).status_code == 200
        assert client.get(reel["cover_url"]).status_code == 200


def test_photo_aspect_ratio_and_reel_cover_validation(tmp_path: Path):
    cfg = _make_settings(tmp_path, dry_run=True)
    app = create_app(cfg, start_scheduler=False)

    with TestClient(app) as client:
        # Too tall (0.5:1)
        r_tall = client.post(
            "/api/posts",
            files={"file": ("tall.png", _make_png_bytes(size=(100, 200)), "image/png")},
            data={"caption": "too tall"},
        )
        assert r_tall.status_code == 400
        assert "aspect ratio" in r_tall.json()["detail"].lower()

        # Too wide (2.5:1)
        r_wide = client.post(
            "/api/posts",
            files={"file": ("wide.png", _make_png_bytes(size=(250, 100)), "image/png")},
            data={"caption": "too wide"},
        )
        assert r_wide.status_code == 400
        assert "aspect ratio" in r_wide.json()["detail"].lower()

        # Valid 4:5 photo accepted
        r_ok = client.post(
            "/api/posts",
            files={"file": ("portrait.png", _make_png_bytes(size=(100, 125)), "image/png")},
            data={"caption": "just right"},
        )
        assert r_ok.status_code == 201

        # Reel cover is allowed to be 9:16-like (e.g., 100x200)
        r_reel = client.post(
            "/api/posts",
            files={
                "file": ("clip.mp4", b"\x00\x00\x00\x18ftypmp42fakevideo", "video/mp4"),
                "cover": ("cover.png", _make_png_bytes(size=(100, 200)), "image/png"),
            },
            data={"caption": "reel with vertical cover"},
        )
        assert r_reel.status_code == 201


def test_video_header_and_ffprobe_validation(tmp_path: Path, monkeypatch: pytest.MonkeyPatch):
    cfg = _make_settings(tmp_path, dry_run=True)
    app = create_app(cfg, start_scheduler=False)

    # Disguised non-video file rejected by API
    with TestClient(app) as client:
        resp = client.post(
            "/api/posts",
            files={"file": ("fake.mp4", b"definitely not a video file", "video/mp4")},
            data={"caption": "nope"},
        )
        assert resp.status_code == 400
        assert "mp4 or mov" in resp.json()["detail"].lower()

    fake_video = tmp_path / "sample.mp4"
    fake_video.write_bytes(b"\x00\x00\x00\x18ftypmp42fakevideo")
    monkeypatch.setattr("app.media.shutil.which", lambda _name: "ffprobe")

    def _mock_probe(payload: dict[str, Any], returncode: int = 0, stderr: str = ""):
        def _fake_run(*_args, **_kwargs):
            return subprocess.CompletedProcess(
                args=["ffprobe"],
                returncode=returncode,
                stdout=json.dumps(payload),
                stderr=stderr,
            )

        monkeypatch.setattr("app.media.subprocess.run", _fake_run)

    # Valid H.264 + AAC, 10s
    _mock_probe(
        {
            "streams": [
                {"codec_type": "video", "codec_name": "h264"},
                {"codec_type": "audio", "codec_name": "aac"},
            ],
            "format": {"duration": "10.5"},
        }
    )
    validate_video_file(fake_video)

    # Too short (< 3s)
    _mock_probe(
        {
            "streams": [{"codec_type": "video", "codec_name": "h264"}],
            "format": {"duration": "1.5"},
        }
    )
    with pytest.raises(MediaValidationError, match="duration"):
        validate_video_file(fake_video)

    # Unsupported video codec
    _mock_probe(
        {
            "streams": [{"codec_type": "video", "codec_name": "vp9"}],
            "format": {"duration": "10.0"},
        }
    )
    with pytest.raises(MediaValidationError, match="vp9"):
        validate_video_file(fake_video)

    # Unsupported audio codec
    _mock_probe(
        {
            "streams": [
                {"codec_type": "video", "codec_name": "h264"},
                {"codec_type": "audio", "codec_name": "mp3"},
            ],
            "format": {"duration": "10.0"},
        }
    )
    with pytest.raises(MediaValidationError, match="mp3"):
        validate_video_file(fake_video)

    # Missing video stream
    _mock_probe({"streams": [{"codec_type": "audio", "codec_name": "aac"}], "format": {"duration": "10.0"}})
    with pytest.raises(MediaValidationError, match="video stream"):
        validate_video_file(fake_video)

    # Corrupted file
    _mock_probe({}, returncode=1, stderr="Invalid data found")
    with pytest.raises(MediaValidationError, match="Invalid or corrupted"):
        validate_video_file(fake_video)


def test_caption_hashtags_and_photo_patch_validation(tmp_path: Path):
    cfg = _make_settings(tmp_path, dry_run=True)
    app = create_app(cfg, start_scheduler=False)
    tags_30 = " ".join(f"#t{i}" for i in range(30))
    tags_31 = f"{tags_30} #extra"

    with TestClient(app) as client:
        # 31 hashtags rejected on create
        bad = client.post(
            "/api/posts",
            files={"file": ("ok.png", _make_png_bytes(), "image/png")},
            data={"caption": tags_31},
        )
        assert bad.status_code == 400
        assert "30 hashtags" in bad.json()["detail"]

        # 30 hashtags accepted on create
        good = client.post(
            "/api/posts",
            files={"file": ("ok.png", _make_png_bytes(), "image/png")},
            data={"caption": tags_30},
        )
        assert good.status_code == 201
        post_id = good.json()["post"]["id"]

        # 31 hashtags rejected on PATCH
        bad_patch = client.patch(f"/api/posts/{post_id}", json={"caption": tags_31})
        assert bad_patch.status_code == 400
        assert "30 hashtags" in bad_patch.json()["detail"]

        # Reel-only fields rejected on photo PATCH
        for payload in (
            {"share_to_feed": False},
            {"thumb_offset_ms": 500},
            {"clear_thumb_offset": True},
        ):
            r = client.patch(f"/api/posts/{post_id}", json=payload)
            assert r.status_code == 400
            assert "reel options" in r.json()["detail"].lower()


def test_create_post_cleans_up_media_on_db_error(tmp_path: Path, monkeypatch: pytest.MonkeyPatch):
    cfg = _make_settings(tmp_path, dry_run=True)
    app = create_app(cfg, start_scheduler=False)

    def _boom(**_kwargs):
        raise RuntimeError("simulated db failure")

    monkeypatch.setattr(app.state.db, "create_post", _boom)
    with TestClient(app, raise_server_exceptions=False) as client:
        resp = client.post(
            "/api/posts",
            files={"file": ("orphan.png", _make_png_bytes(), "image/png")},
            data={"caption": "should clean up"},
        )
        assert resp.status_code == 500
    assert list(cfg.media_dir.iterdir()) == []


@pytest.mark.asyncio
async def test_error_status_clears_container_and_token_redacted(tmp_path: Path):
    def handler(_request: httpx.Request) -> httpx.Response:
        return httpx.Response(
            400,
            json={"error": {"message": "Bad token secret_tok_999", "code": 190}},
        )

    cfg = _make_settings(
        tmp_path,
        dry_run=False,
        ig_user_id="12345",
        ig_access_token="secret_tok_999",
        public_base_url="https://bot.example.com",
    )
    client = InstagramClient(cfg, transport=httpx.MockTransport(handler))
    with pytest.raises(InstagramAPIError) as exc_info:
        await client.get_account_info()
    assert "secret_tok_999" not in str(exc_info.value)
    assert "[REDACTED]" in str(exc_info.value)

    # Processing ERROR clears ig_container_id so retries don't reuse a broken container
    db = Database(cfg.db_path)
    (cfg.media_dir / "bad.mp4").write_bytes(b"\x00\x00\x00\x18ftypmp42")
    post = db.create_post(
        media_type="reel",
        caption="Broken media",
        filename="bad.mp4",
        original_filename="bad.mp4",
        mime_type="video/mp4",
        file_size=12,
        scheduled_at=utc_now() - timedelta(minutes=1),
        max_retries=2,
    )

    class ErrorStatusClient:
        async def create_reel_container(self, **_kwargs):
            return "c_bad_1"

        async def wait_for_container(self, _cid, on_status=None):
            if on_status:
                on_status("ERROR", "Transcode failed")
            raise InstagramAPIError(
                "Instagram media processing error: Transcode failed",
                retryable=False,
                clear_container=True,
            )

    sched = PostScheduler(cfg, db, ErrorStatusClient())  # type: ignore[arg-type]
    failed = await sched.publish_post(post["id"])
    assert failed is not None
    assert failed["status"] == "failed"
    assert failed["ig_container_id"] is None


def test_failed_post_publish_now_resets_attempts(tmp_path: Path):
    cfg = _make_settings(
        tmp_path,
        dry_run=False,
        ig_user_id="12345",
        ig_access_token="tok_abc",
        public_base_url="https://bot.example.com",
        max_retries=1,
        retry_backoff_seconds=5,
    )
    created_containers: list[str] = []

    class TransientClient:
        async def create_photo_container(self, **_kwargs):
            cid = f"c_{len(created_containers) + 1}"
            created_containers.append(cid)
            return cid

        async def wait_for_container(self, _cid, on_status=None):
            return "FINISHED"

        async def publish_container(self, _cid):
            raise InstagramAPIError("Temporary outage", status_code=503, retryable=True)

    app = create_app(cfg, ig_client=TransientClient(), start_scheduler=False)  # type: ignore[arg-type]
    with TestClient(app) as client:
        resp = client.post(
            "/api/posts",
            files={"file": ("retry.png", _make_png_bytes(), "image/png")},
            data={"caption": "retry me"},
        )
        post_id = resp.json()["post"]["id"]
        app.state.db.claim_post_for_publishing(post_id)
        app.state.db.mark_failed(post_id, error="Attempt 1 failed")
        app.state.db.claim_post_for_publishing(post_id, allow_failed=True)
        app.state.db.set_container_id(post_id, "stale_container")
        app.state.db.mark_failed(post_id, error="Old permanent failure")
        assert app.state.db.get_post(post_id)["attempts"] == 2

        # Publish Now should reset attempts & clear stale container so transient error schedules retry
        pub = client.post(f"/api/posts/{post_id}/publish-now")
        assert pub.status_code == 200
        after = pub.json()["post"]
        assert after["status"] == "scheduled"
        assert after["attempts"] == 1
        assert after["next_retry_at"] is not None
        assert after["ig_container_id"] == "c_1"
        assert created_containers == ["c_1"]


def test_publish_now_non_blocking_background_task(tmp_path: Path):
    cfg = _make_settings(
        tmp_path,
        dry_run=False,
        ig_user_id="12345",
        ig_access_token="tok_abc",
        public_base_url="https://bot.example.com",
        publish_now_wait_seconds=0,
    )

    class SlowClient:
        async def create_photo_container(self, **_kwargs):
            await asyncio.sleep(0.25)
            return "c_slow_1"

        async def wait_for_container(self, _cid, on_status=None):
            return "FINISHED"

        async def publish_container(self, _cid):
            return "ig_slow_1"

        async def get_permalink(self, _mid):
            return "https://www.instagram.com/p/slow1/"

    app = create_app(cfg, ig_client=SlowClient(), start_scheduler=False)  # type: ignore[arg-type]
    with TestClient(app) as client:
        resp = client.post(
            "/api/posts",
            files={"file": ("slow.png", _make_png_bytes(), "image/png")},
            data={"caption": "slow publish"},
        )
        assert resp.status_code == 201
        post_id = resp.json()["post"]["id"]

        start = time.monotonic()
        pub = client.post(f"/api/posts/{post_id}/publish-now")
        elapsed = time.monotonic() - start
        assert pub.status_code == 200
        assert elapsed < 0.2
        initial_status = pub.json()["post"]["status"]
        assert initial_status in {"scheduled", "publishing"}

        # Wait briefly for the background task to complete
        deadline = time.time() + 2.0
        final_post = pub.json()["post"]
        while time.time() < deadline and final_post["status"] != "published":
            time.sleep(0.05)
            final_post = client.get(f"/api/posts/{post_id}").json()["post"]
        assert final_post["status"] == "published"
        assert final_post["ig_media_id"] == "ig_slow_1"


def test_login_rate_limiting(tmp_path: Path):
    cfg = _make_settings(
        tmp_path,
        dry_run=True,
        dashboard_username="owner",
        dashboard_password="correct-password",
    )
    app = create_app(cfg, start_scheduler=False)

    with TestClient(app) as client:
        # 10 failed attempts -> 401
        for _ in range(10):
            r = client.post("/api/auth/login", json={"username": "owner", "password": "wrong"})
            assert r.status_code == 401

        # 11th attempt blocked with 429 + Retry-After
        blocked = client.post("/api/auth/login", json={"username": "owner", "password": "correct-password"})
        assert blocked.status_code == 429
        assert int(blocked.headers["retry-after"]) >= 1

        # Reset clears lockout and allows login
        app.state.login_limiter.reset("testclient")
        ok = client.post("/api/auth/login", json={"username": "owner", "password": "correct-password"})
        assert ok.status_code == 200


def test_reel_cover_replace_remove_and_stale_container_clear(tmp_path: Path, monkeypatch: pytest.MonkeyPatch):
    cfg = _make_settings(tmp_path, dry_run=True)
    app = create_app(cfg, start_scheduler=False)

    with TestClient(app) as client:
        # Photo cannot be created with a cover image
        bad_photo = client.post(
            "/api/posts",
            files={
                "file": ("pic.png", _make_png_bytes(), "image/png"),
                "cover": ("cov.png", _make_png_bytes(), "image/png"),
            },
            data={"caption": "nope"},
        )
        assert bad_photo.status_code == 400
        assert "cover" in bad_photo.json()["detail"].lower()
        assert list(cfg.media_dir.iterdir()) == []

        # Create photo for photo-PATCH rejections
        photo_resp = client.post(
            "/api/posts",
            files={"file": ("pic.png", _make_png_bytes(), "image/png")},
            data={"caption": "photo"},
        )
        assert photo_resp.status_code == 201
        photo_id = photo_resp.json()["post"]["id"]
        assert client.patch(f"/api/posts/{photo_id}", json={"clear_cover": True}).status_code == 400
        assert (
            client.patch(
                f"/api/posts/{photo_id}",
                files={"cover": ("c.png", _make_png_bytes(), "image/png")},
            ).status_code
            == 400
        )

        # Validation error handling on PATCH
        assert client.patch(f"/api/posts/{photo_id}", json={"thumb_offset_ms": -1}).status_code == 422
        assert (
            client.patch(
                f"/api/posts/{photo_id}",
                content=b"{not-json",
                headers={"Content-Type": "application/json"},
            ).status_code
            == 400
        )
        assert (
            client.patch(
                f"/api/posts/{photo_id}",
                content=b"plain",
                headers={"Content-Type": "text/plain"},
            ).status_code
            == 415
        )

        # Create Reel with initial cover
        reel_resp = client.post(
            "/api/posts",
            files={
                "file": ("clip.mp4", b"\x00\x00\x00\x18ftypmp42fakevideo", "video/mp4"),
                "cover": ("cover1.png", _make_png_bytes((255, 0, 0, 255)), "image/png"),
            },
            data={"caption": "original"},
        )
        assert reel_resp.status_code == 201
        reel = reel_resp.json()["post"]
        reel_id = reel["id"]
        cover1 = reel["cover_filename"]
        assert cover1 is not None
        assert resolve_safe_media_file(cfg.media_dir, cover1) is not None

        # Contradictory cover + clear_cover rejected
        both = client.patch(
            f"/api/posts/{reel_id}",
            files={"cover": ("cover2.png", _make_png_bytes((0, 255, 0, 255)), "image/png")},
            data={"clear_cover": "true"},
        )
        assert both.status_code == 400

        # Invalid multipart fields rejected
        assert client.patch(f"/api/posts/{reel_id}", data={"share_to_feed": "maybe"}).status_code == 400
        assert client.patch(f"/api/posts/{reel_id}", data={"thumb_offset_ms": "-5"}).status_code == 400
        tags_31 = " ".join(f"#h{i}" for i in range(31))
        assert client.patch(f"/api/posts/{reel_id}", data={"caption": tags_31}).status_code == 400

        # Replace cover via multipart PATCH + invalidate stale container
        app.state.db.set_container_id(reel_id, "stale_c1")
        replaced = client.patch(
            f"/api/posts/{reel_id}",
            files={"cover": ("cover2.png", _make_png_bytes((0, 255, 0, 255)), "image/png")},
            data={"share_to_feed": "false", "thumb_offset_ms": "0"},
        )
        assert replaced.status_code == 200, replaced.text
        reel2 = replaced.json()["post"]
        cover2 = reel2["cover_filename"]
        assert cover2 is not None and cover2 != cover1
        assert reel2["share_to_feed"] is False
        assert reel2["thumb_offset_ms"] == 0
        assert reel2["ig_container_id"] is None
        assert resolve_safe_media_file(cfg.media_dir, cover1) is None
        assert resolve_safe_media_file(cfg.media_dir, cover2) is not None

        # Rescheduling alone preserves existing ig_container_id
        app.state.db.set_container_id(reel_id, "keep_c2")
        resched = client.patch(
            f"/api/posts/{reel_id}",
            data={"scheduled_at": format_utc(utc_now() + timedelta(hours=5))},
        )
        assert resched.status_code == 200
        assert resched.json()["post"]["ig_container_id"] == "keep_c2"

        # Editing caption clears stale container
        cap_edit = client.patch(f"/api/posts/{reel_id}", json={"caption": "edited caption"})
        assert cap_edit.status_code == 200
        assert cap_edit.json()["post"]["ig_container_id"] is None

        # DB failure during cover replacement cleans up new cover and keeps cover2
        orig_update = app.state.db.update_post

        def _boom_update(*_args, **_kwargs):
            raise RuntimeError("db write failed")

        monkeypatch.setattr(app.state.db, "update_post", _boom_update)
        with TestClient(app, raise_server_exceptions=False) as err_client:
            err = err_client.patch(
                f"/api/posts/{reel_id}",
                files={"cover": ("cover3.png", _make_png_bytes((0, 0, 255, 255)), "image/png")},
            )
            assert err.status_code == 500
        monkeypatch.setattr(app.state.db, "update_post", orig_update)
        assert resolve_safe_media_file(cfg.media_dir, cover2) is not None
        assert len([p for p in cfg.media_dir.iterdir() if p.name.startswith("cover_")]) == 1

        # Remove cover via JSON PATCH and clear stale container
        app.state.db.set_container_id(reel_id, "stale_c3")
        cleared = client.patch(f"/api/posts/{reel_id}", json={"clear_cover": True})
        assert cleared.status_code == 200
        assert cleared.json()["post"]["cover_filename"] is None
        assert cleared.json()["post"]["cover_url"] is None
        assert cleared.json()["post"]["ig_container_id"] is None
        assert resolve_safe_media_file(cfg.media_dir, cover2) is None

        # Race where post moves to 'publishing' while cover upload runs -> 409 & cleanup
        orig_get = app.state.db.get_post
        get_calls = {"n": 0}

        def _racy_get(pid: str):
            row = orig_get(pid)
            get_calls["n"] += 1
            if row is not None and get_calls["n"] == 2:
                mutated = dict(row)
                mutated["status"] = "publishing"
                return mutated
            return row

        monkeypatch.setattr(app.state.db, "get_post", _racy_get)
        racy = client.patch(
            f"/api/posts/{reel_id}",
            files={"cover": ("cover4.png", _make_png_bytes((12, 34, 56, 255)), "image/png")},
        )
        monkeypatch.setattr(app.state.db, "get_post", orig_get)
        assert racy.status_code == 409
        assert len([p for p in cfg.media_dir.iterdir() if p.name.startswith("cover_")]) == 0


@pytest.mark.asyncio
async def test_scheduler_deduplicates_tasks_checks_media_and_redacts_errors(tmp_path: Path):
    cfg = _make_settings(
        tmp_path,
        dry_run=False,
        ig_user_id="12345",
        ig_access_token="ultra_secret_tok",
        public_base_url="https://bot.example.com",
    )
    db = Database(cfg.db_path)

    # 1) Deduplicated concurrent manual publish tasks
    (cfg.media_dir / "photo_1.jpg").write_bytes(b"img")
    p_dup = db.create_post(
        media_type="photo",
        caption="dup",
        filename="photo_1.jpg",
        original_filename="photo_1.jpg",
        mime_type="image/jpeg",
        file_size=3,
        scheduled_at=utc_now() + timedelta(hours=1),
        max_retries=2,
    )

    class SlowOkClient:
        def __init__(self):
            self.create_calls = 0

        async def create_photo_container(self, **_kwargs):
            self.create_calls += 1
            await asyncio.sleep(0.05)
            return "c_dup_1"

        async def wait_for_container(self, _cid, on_status=None):
            return "FINISHED"

        async def publish_container(self, _cid):
            return "ig_dup_1"

        async def get_permalink(self, _mid):
            return None

    slow = SlowOkClient()
    sched = PostScheduler(cfg, db, slow)  # type: ignore[arg-type]
    t1 = sched.start_publish_task(p_dup["id"])
    t2 = sched.start_publish_task(p_dup["id"])
    assert t1 is t2
    await t1
    assert slow.create_calls == 1

    # 2) Missing media file fails cleanly without calling IG API
    p_missing = db.create_post(
        media_type="photo",
        caption="missing",
        filename="gone.jpg",
        original_filename="gone.jpg",
        mime_type="image/jpeg",
        file_size=10,
        scheduled_at=utc_now() - timedelta(minutes=1),
        max_retries=2,
    )
    after_missing = await sched.publish_post(p_missing["id"])
    assert after_missing is not None
    assert after_missing["status"] == "failed"
    assert "missing from disk" in (after_missing["last_error"] or "").lower()
    assert slow.create_calls == 1

    # 3) Missing custom cover fails cleanly without calling IG API
    (cfg.media_dir / "reel_ok.mp4").write_bytes(b"vid")
    p_missing_cov = db.create_post(
        media_type="reel",
        caption="missing cov",
        filename="reel_ok.mp4",
        original_filename="reel_ok.mp4",
        mime_type="video/mp4",
        file_size=3,
        cover_filename="gone_cover.jpg",
        scheduled_at=utc_now() - timedelta(minutes=1),
        max_retries=2,
    )
    after_cov = await sched.publish_post(p_missing_cov["id"])
    assert after_cov is not None
    assert after_cov["status"] == "failed"
    assert "cover image" in (after_cov["last_error"] or "").lower()

    # 4) Unexpected exception message redacts ig_access_token
    (cfg.media_dir / "photo_2.jpg").write_bytes(b"img")
    p_err = db.create_post(
        media_type="photo",
        caption="boom",
        filename="photo_2.jpg",
        original_filename="photo_2.jpg",
        mime_type="image/jpeg",
        file_size=3,
        scheduled_at=utc_now() - timedelta(minutes=1),
        max_retries=2,
    )

    class LeakyClient:
        async def create_photo_container(self, **_kwargs):
            raise RuntimeError("crash with ultra_secret_tok inside")

    sched_err = PostScheduler(cfg, db, LeakyClient())  # type: ignore[arg-type]
    after_err = await sched_err.publish_post(p_err["id"])
    assert after_err is not None
    assert after_err["status"] == "failed"
    assert "ultra_secret_tok" not in (after_err["last_error"] or "")
    assert "[REDACTED]" in (after_err["last_error"] or "")


def test_cleanup_media_skips_in_flight_uploads(tmp_path: Path):
    cfg = _make_settings(tmp_path, dry_run=True)
    app = create_app(cfg, start_scheduler=False)

    in_flight = cfg.media_dir / "reel_uploading.mp4"
    orphan = cfg.media_dir / "photo_orphan.jpg"
    in_flight.write_bytes(b"part")
    orphan.write_bytes(b"old")
    app.state.in_flight_media.add(in_flight.name)

    with TestClient(app) as client:
        res = client.post("/api/maintenance/cleanup-media")
        assert res.status_code == 200
        assert res.json()["removed_files"] == 1
        assert in_flight.exists()
        assert not orphan.exists()


def test_backup_script_creates_verified_snapshot_and_prunes(tmp_path: Path):
    from scripts.backup import create_backup, main as backup_main

    cfg = _make_settings(tmp_path, dry_run=True)
    db = Database(cfg.db_path)
    db.create_post(
        media_type="photo",
        caption="backed up",
        filename="p.jpg",
        original_filename="p.jpg",
        mime_type="image/jpeg",
        file_size=5,
        scheduled_at=utc_now(),
        max_retries=2,
    )
    (cfg.data_dir / ".secret_key").write_text("my-secret", encoding="utf-8")
    (cfg.media_dir / "p.jpg").write_bytes(b"bytes")

    backup_dir = tmp_path / "backups"
    b1 = create_backup(cfg.data_dir, backup_dir, include_media=False)
    assert (b1 / "instabot.db").is_file()
    assert (b1 / ".secret_key").read_text(encoding="utf-8") == "my-secret"
    assert not (b1 / "media").exists()
    manifest1 = json.loads((b1 / "manifest.json").read_text(encoding="utf-8"))
    assert manifest1["media_included"] is False
    assert manifest1["secret_key_backed_up"] is True
    restored_db = Database(b1 / "instabot.db")
    assert len(restored_db.list_posts()) == 1

    # CLI run with --include-media and --keep 2 (3 backups total -> oldest pruned)
    b2 = create_backup(cfg.data_dir, backup_dir, include_media=True, keep=2)
    assert (b2 / "media" / "p.jpg").read_bytes() == b"bytes"
    rc = backup_main(
        [
            "--data-dir",
            str(cfg.data_dir),
            "--backup-dir",
            str(backup_dir),
            "--include-media",
            "--keep",
            "2",
        ]
    )
    assert rc == 0
    remaining = sorted(p.name for p in backup_dir.iterdir() if p.is_dir())
    assert len(remaining) == 2

    with pytest.raises(FileNotFoundError):
        create_backup(tmp_path / "nope", backup_dir)
    with pytest.raises(ValueError):
        create_backup(cfg.data_dir, cfg.media_dir / "nested", include_media=True)


@pytest.mark.asyncio
async def test_config_warnings_rate_limiter_eviction_attached_pic_and_csp(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
):
    from app.auth import LoginRateLimiter

    cfg = _make_settings(
        tmp_path,
        dry_run=False,
        ig_user_id="123",
        ig_access_token="tok",
        public_base_url="https://bot.example.com",
        dashboard_password="pw",
        cookie_secure=False,
        container_poll_timeout_seconds=600,
        media_url_ttl_seconds=120,
    )
    warnings = cfg.config_warnings()
    assert any("COOKIE_SECURE" in w for w in warnings)
    assert any("MEDIA_URL_TTL_SECONDS" in w for w in warnings)

    # LoginRateLimiter must not evict an unrelated IP when recording for an existing IP
    limiter = LoginRateLimiter(max_attempts=5, window_seconds=900, max_keys=2)
    limiter.record_failure("ip1")
    limiter.record_failure("ip2")
    limiter.record_failure("ip1")
    assert len(limiter._failures) == 2
    assert "ip1" in limiter._failures and "ip2" in limiter._failures

    # ffprobe attached_pic-only video stream rejected
    fake_video = tmp_path / "audio_cover.mp4"
    fake_video.write_bytes(b"\x00\x00\x00\x18ftypmp42fakevideo")
    monkeypatch.setattr("app.media.shutil.which", lambda _name: "ffprobe")
    monkeypatch.setattr(
        "app.media.subprocess.run",
        lambda *_args, **_kwargs: subprocess.CompletedProcess(
            args=["ffprobe"],
            returncode=0,
            stdout=json.dumps(
                {
                    "streams": [
                        {"codec_type": "video", "codec_name": "mjpeg", "disposition": {"attached_pic": 1}},
                        {"codec_type": "audio", "codec_name": "aac"},
                    ],
                    "format": {"duration": "10.0"},
                }
            ),
            stderr="",
        ),
    )
    with pytest.raises(MediaValidationError, match="video stream"):
        validate_video_file(fake_video)

    # get_account_info does NOT retry on auth error 190
    auth_calls = {"n": 0}

    def auth_handler(_request: httpx.Request) -> httpx.Response:
        auth_calls["n"] += 1
        return httpx.Response(400, json={"error": {"message": "Invalid OAuth", "code": 190}})

    client_auth = InstagramClient(cfg, transport=httpx.MockTransport(auth_handler))
    with pytest.raises(InstagramAPIError):
        await client_auth.get_account_info()
    assert auth_calls["n"] == 1

    # get_account_info DOES retry with reduced fields on non-auth 400 error
    field_calls = {"n": 0}

    def field_handler(request: httpx.Request) -> httpx.Response:
        field_calls["n"] += 1
        if "account_type" in str(request.url):
            return httpx.Response(400, json={"error": {"message": "Nonexisting field", "code": 100}})
        return httpx.Response(200, json={"id": "123", "username": "ok_user"})

    client_field = InstagramClient(cfg, transport=httpx.MockTransport(field_handler))
    info = await client_field.get_account_info()
    assert info["username"] == "ok_user"
    assert field_calls["n"] == 2

    # CSP header present on dashboard and API responses
    app = create_app(_make_settings(tmp_path, dry_run=True), start_scheduler=False)
    with TestClient(app) as client:
        for path in ("/", "/api/status"):
            resp = client.get(path)
            assert resp.status_code == 200
            csp = resp.headers.get("content-security-policy", "")
            assert "default-src 'self'" in csp
            assert "frame-ancestors 'none'" in csp


def test_reset_race_returns_409_on_publish_now_and_retry(tmp_path: Path, monkeypatch: pytest.MonkeyPatch):
    cfg = _make_settings(tmp_path, dry_run=True)
    app = create_app(cfg, start_scheduler=False)

    with TestClient(app) as client:
        resp = client.post(
            "/api/posts",
            files={"file": ("race.png", _make_png_bytes(), "image/png")},
            data={"caption": "race"},
        )
        post_id = resp.json()["post"]["id"]
        app.state.db.claim_post_for_publishing(post_id)
        app.state.db.mark_failed(post_id, error="failed")

        orig_reset = app.state.db.reset_for_retry

        def _racy_reset(pid: str):
            row = app.state.db.get_post(pid)
            assert row is not None
            mutated = dict(row)
            mutated["status"] = "publishing"
            return mutated

        monkeypatch.setattr(app.state.db, "reset_for_retry", _racy_reset)
        assert client.post(f"/api/posts/{post_id}/publish-now").status_code == 409
        assert client.post(f"/api/posts/{post_id}/retry").status_code == 409
        monkeypatch.setattr(app.state.db, "reset_for_retry", orig_reset)


@pytest.mark.asyncio
async def test_save_image_upload_cleans_up_partial_file(tmp_path: Path, monkeypatch: pytest.MonkeyPatch):
    from fastapi import UploadFile
    from app.media import save_image_upload

    cfg = _make_settings(tmp_path, dry_run=True)

    def _fail_after_write(_raw: bytes, dest_path: Path, **_kwargs) -> int:
        dest_path.write_bytes(b"partial")
        raise MediaValidationError("boom")

    monkeypatch.setattr("app.media._convert_to_jpeg", _fail_after_write)
    upload = UploadFile(filename="x.png", file=io.BytesIO(_make_png_bytes()))
    with pytest.raises(MediaValidationError, match="boom"):
        await save_image_upload(upload, cfg, prefix="photo")
    assert list(cfg.media_dir.iterdir()) == []


def test_backup_active_wal_numeric_retention_and_manual_dir_ignored(tmp_path: Path, monkeypatch: pytest.MonkeyPatch):
    import sqlite3
    import scripts.backup as backup_mod

    data_dir = tmp_path / "data"
    data_dir.mkdir()
    db_path = data_dir / "instabot.db"
    conn1 = sqlite3.connect(str(db_path))
    conn1.execute("PRAGMA journal_mode=WAL;")
    conn1.execute("CREATE TABLE items (id INTEGER PRIMARY KEY, val TEXT);")
    conn1.execute("INSERT INTO items (val) VALUES ('before_wal');")
    conn1.commit()

    conn2 = sqlite3.connect(str(db_path))
    conn2.execute("PRAGMA wal_autocheckpoint=0;")
    conn2.execute("INSERT INTO items (val) VALUES ('in_wal_only');")
    conn2.commit()

    backup_dir = tmp_path / "backups"
    backup_dir.mkdir()
    manual_dir = backup_dir / "instabot-backup-manual"
    manual_dir.mkdir()

    try:
        wal_backup = backup_mod.create_backup(data_dir, backup_dir)
        check_conn = sqlite3.connect(str(wal_backup / "instabot.db"))
        try:
            vals = [row[0] for row in check_conn.execute("SELECT val FROM items ORDER BY id").fetchall()]
        finally:
            check_conn.close()
        assert vals == ["before_wal", "in_wal_only"]
    finally:
        conn2.close()
        conn1.close()

    # Same-second backups: keep=2 must keep the numerically newest (-10, -11), not (-8, -9),
    # and must ignore unrelated instabot-backup-manual directory.
    orig_dt = backup_mod.datetime

    class _FixedDT:
        @staticmethod
        def now(tz=None):
            return orig_dt(2026, 12, 21, 15, 0, 0, tzinfo=tz)

    monkeypatch.setattr(backup_mod, "datetime", _FixedDT)
    retention_dir = tmp_path / "retention"
    retention_dir.mkdir()
    (retention_dir / "instabot-backup-manual").mkdir()
    for i in range(12):
        backup_mod.create_backup(data_dir, retention_dir, keep=2 if i == 11 else 0)

    remaining = sorted(p.name for p in retention_dir.iterdir() if p.is_dir())
    assert remaining == [
        "instabot-backup-20261221T150000Z-10",
        "instabot-backup-20261221T150000Z-11",
        "instabot-backup-manual",
    ]


def test_patch_validation_canonical_expiry_and_atomic_status_guards(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
):
    cfg = _make_settings(tmp_path, dry_run=True)
    app = create_app(cfg, start_scheduler=False)

    with TestClient(app) as client:
        # Photo setup
        p_resp = client.post(
            "/api/posts",
            files={"file": ("p.png", _make_png_bytes(), "image/png")},
            data={"caption": "photo"},
        )
        assert p_resp.status_code == 201
        photo = p_resp.json()["post"]
        photo_id = photo["id"]

        # Non-canonical expires_at values and exact-now expiry rejected
        _, _, exp_s, sig, fname = photo["media_url"].split("/")
        assert client.get(f"/media/+00{exp_s}/{sig}/{fname}").status_code == 403
        assert client.get(f"/media/0{exp_s}/{sig}/{fname}").status_code == 403
        assert client.get(f"/media/{exp_s[:4]}_{exp_s[4:]}/{sig}/{fname}").status_code == 403
        now_ts = int(time.time())
        now_sig = sign_media_filename(cfg.secret_key, fname, expires_at=now_ts)
        assert not verify_media_signature(cfg.secret_key, fname, now_sig, expires_at=now_ts)

        # Photo PATCH rejects non-empty cover even when filename is empty
        photo_anon_cov = client.patch(
            f"/api/posts/{photo_id}",
            files={"cover": ("", _make_png_bytes(), "image/png")},
        )
        assert photo_anon_cov.status_code == 400

        # Reel setup
        r_resp = client.post(
            "/api/posts",
            files={
                "file": ("clip.mp4", b"\x00\x00\x00\x18ftypmp42fakevideo", "video/mp4"),
                "cover": ("c1.png", _make_png_bytes((255, 0, 0, 255)), "image/png"),
            },
            data={"caption": "reel", "scheduled_at": "2030-01-01T12:00", "thumb_offset_ms": "1200"},
        )
        assert r_resp.status_code == 201
        reel = r_resp.json()["post"]
        reel_id = reel["id"]
        orig_sched = reel["scheduled_at"]
        orig_cover = reel["cover_filename"]

        # JSON blank scheduled_at rejected instead of silently rescheduling to now
        for bad_sched in ("", "   "):
            r_bad = client.patch(f"/api/posts/{reel_id}", json={"scheduled_at": bad_sched})
            assert r_bad.status_code == 400
        assert client.get(f"/api/posts/{reel_id}").json()["post"]["scheduled_at"] == orig_sched

        # Contradictory thumb_offset_ms + clear_thumb_offset rejected (JSON & multipart)
        assert (
            client.patch(
                f"/api/posts/{reel_id}",
                json={"thumb_offset_ms": 500, "clear_thumb_offset": True},
            ).status_code
            == 400
        )
        assert (
            client.patch(
                f"/api/posts/{reel_id}",
                data={"thumb_offset_ms": "500", "clear_thumb_offset": "true"},
            ).status_code
            == 400
        )
        assert client.get(f"/api/posts/{reel_id}").json()["post"]["thumb_offset_ms"] == 1200

        # Multipart cover with empty filename + non-empty bytes is rejected (not silently dropped)
        anon_cov = client.patch(
            f"/api/posts/{reel_id}",
            files={"cover": ("", _make_png_bytes((0, 255, 0, 255)), "image/png")},
        )
        assert anon_cov.status_code == 400
        assert "filename" in anon_cov.json()["detail"].lower()

        # Empty cover field (browser empty file input: filename='', 0 bytes) is ignored cleanly
        empty_cov = client.patch(
            f"/api/posts/{reel_id}",
            files={"cover": ("", b"", "application/octet-stream")},
            data={"caption": "reel"},
        )
        assert empty_cov.status_code == 200
        assert empty_cov.json()["post"]["cover_filename"] == orig_cover

        # Valid cover replacement works and deletes previous cover
        valid_cov = client.patch(
            f"/api/posts/{reel_id}",
            files={"cover": ("c2.png", _make_png_bytes((0, 255, 0, 255)), "image/png")},
        )
        assert valid_cov.status_code == 200
        new_cover = valid_cov.json()["post"]["cover_filename"]
        assert new_cover is not None and new_cover != orig_cover
        assert resolve_safe_media_file(cfg.media_dir, orig_cover) is None

        # Atomic DB guard when post transitions to 'publishing' right before update/cancel/delete
        orig_update = app.state.db.update_post

        def _race_to_publishing_before_update(pid: str, **kwargs: Any):
            app.state.db.claim_post_for_publishing(pid)
            return orig_update(pid, **kwargs)

        monkeypatch.setattr(app.state.db, "update_post", _race_to_publishing_before_update)
        raced_patch = client.patch(
            f"/api/posts/{reel_id}",
            files={"cover": ("c3.png", _make_png_bytes((0, 0, 255, 255)), "image/png")},
            data={"caption": "should not apply"},
        )
        assert raced_patch.status_code == 409
        monkeypatch.setattr(app.state.db, "update_post", orig_update)
        after_race = app.state.db.get_post(reel_id)
        assert after_race is not None
        assert after_race["status"] == "publishing"
        assert after_race["caption"] == "reel"
        assert after_race["cover_filename"] == new_cover
        assert resolve_safe_media_file(cfg.media_dir, new_cover) is not None
        assert len([p for p in cfg.media_dir.iterdir() if p.name.startswith("cover_")]) == 1

        # Atomic delete guard returns 409 and preserves media
        raced_del = client.delete(f"/api/posts/{reel_id}")
        assert raced_del.status_code == 409
        assert resolve_safe_media_file(cfg.media_dir, reel["filename"]) is not None

        # Atomic cancel guard returns 409 when raced into publishing
        def _race_before_cancel(pid: str, **kwargs: Any):
            app.state.db.claim_post_for_publishing(pid)
            return orig_update(pid, **kwargs)

        monkeypatch.setattr(app.state.db, "update_post", _race_before_cancel)
        assert client.post(f"/api/posts/{photo_id}/cancel").status_code == 409
        monkeypatch.setattr(app.state.db, "update_post", orig_update)
        assert app.state.db.get_post(photo_id)["status"] == "publishing"


def test_validate_video_file_nan_dims_attached_pic_str_and_stream_duration(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
):
    fake_video = tmp_path / "edge.mp4"
    fake_video.write_bytes(b"\x00\x00\x00\x18ftypmp42fakevideo")
    monkeypatch.setattr("app.media.shutil.which", lambda _name: "ffprobe")

    def _mock(payload: dict[str, Any]):
        monkeypatch.setattr(
            "app.media.subprocess.run",
            lambda *_args, **_kwargs: subprocess.CompletedProcess(
                args=["ffprobe"],
                returncode=0,
                stdout=json.dumps(payload),
                stderr="",
            ),
        )

    _mock(
        {
            "streams": [{"codec_type": "video", "codec_name": "h264", "width": 1080, "height": 1920}],
            "format": {"duration": "NaN"},
        }
    )
    with pytest.raises(MediaValidationError, match="duration"):
        validate_video_file(fake_video)

    _mock(
        {
            "streams": [{"codec_type": "video", "codec_name": "h264", "width": 0, "height": 1920}],
            "format": {"duration": "10.0"},
        }
    )
    with pytest.raises(MediaValidationError, match="dimensions"):
        validate_video_file(fake_video)

    _mock(
        {
            "streams": [{"codec_type": "video", "codec_name": "h264", "width": 1080, "height": 1920, "duration": "1.2"}],
            "format": {},
        }
    )
    with pytest.raises(MediaValidationError, match="duration"):
        validate_video_file(fake_video)

    _mock(
        {
            "streams": [
                {
                    "codec_type": "video",
                    "codec_name": "h264",
                    "width": 1080,
                    "height": 1920,
                    "disposition": {"attached_pic": "0"},
                }
            ],
            "format": {"duration": "10.0"},
        }
    )
    validate_video_file(fake_video)


@pytest.mark.asyncio
async def test_secret_redaction_in_traceback_urlencoded_and_wait_error(
    tmp_path: Path,
    caplog: pytest.LogCaptureFixture,
):
    from app.instagram import redact_secret

    token = "secret|tok+123"
    assert token not in redact_secret(f"raw {token}", token)
    assert "secret%7Ctok%2B123" not in redact_secret("enc secret%7Ctok%2B123", token)

    cfg = _make_settings(
        tmp_path,
        dry_run=False,
        ig_user_id="12345",
        ig_access_token=token,
        public_base_url="https://bot.example.com",
    )

    # get_account_info must not retry on Meta permission error code 200
    calls = {"n": 0}

    def perm_handler(_request: httpx.Request) -> httpx.Response:
        calls["n"] += 1
        return httpx.Response(400, json={"error": {"message": "Permission denied", "code": 200}})

    client_perm = InstagramClient(cfg, transport=httpx.MockTransport(perm_handler))
    with pytest.raises(InstagramAPIError):
        await client_perm.get_account_info()
    assert calls["n"] == 1

    # wait_for_container redacts token from ERROR status detail
    def err_status_handler(_request: httpx.Request) -> httpx.Response:
        return httpx.Response(200, json={"status_code": "ERROR", "status": f"bad {token}"})

    client_err = InstagramClient(cfg, transport=httpx.MockTransport(err_status_handler))
    with pytest.raises(InstagramAPIError) as exc_info:
        await client_err.wait_for_container("cid_1")
    assert token not in str(exc_info.value)
    assert "[REDACTED]" in str(exc_info.value)

    # Scheduler logs unexpected traceback WITHOUT leaking token
    db = Database(cfg.db_path)
    (cfg.media_dir / "photo_tb.jpg").write_bytes(b"img")
    post = db.create_post(
        media_type="photo",
        caption="tb",
        filename="photo_tb.jpg",
        original_filename="photo_tb.jpg",
        mime_type="image/jpeg",
        file_size=3,
        scheduled_at=utc_now() - timedelta(minutes=1),
        max_retries=1,
    )

    class LeakyBoom:
        async def create_photo_container(self, **_kwargs):
            raise RuntimeError(f"boom {token}")

    caplog.clear()
    sched = PostScheduler(cfg, db, LeakyBoom())  # type: ignore[arg-type]
    with caplog.at_level("ERROR"):
        res = await sched.publish_post(post["id"])
    assert res is not None and res["status"] == "failed"
    assert token not in (res["last_error"] or "")
    assert token not in caplog.text
    assert "[REDACTED]" in caplog.text


@pytest.mark.asyncio
async def test_instagram_error_subcode_classification_and_scheduler_handling(tmp_path: Path):
    cfg = _make_settings(
        tmp_path,
        dry_run=False,
        ig_user_id="12345",
        ig_access_token="tok_subcode",
        public_base_url="https://bot.example.com",
        container_poll_interval_seconds=0.01,  # type: ignore[arg-type]
        max_retries=2,
        retry_backoff_seconds=5,
    )

    cases = [
        # (raw_code, raw_subcode, exp_code, exp_subcode, exp_retryable, exp_expired)
        (352, 2207026, 352, 2207026, False, False),  # Unsupported video format
        (2207026, None, 2207026, None, False, False),  # Must not treat as expired top-level code
        (9007, 2207027, 9007, 2207027, True, False),  # Media not ready for publishing
        (9007, None, 9007, None, True, False),  # Media not ready (code only)
        (24, 2207027, 24, 2207027, True, False),  # Media not ready (subcode only)
        (2207027, None, 2207027, None, False, False),  # Must not treat as expired top-level code
        (-2, 2207020, -2, 2207020, True, True),  # Expired container
        (-1, 2207001, -1, 2207001, True, False),  # IG server error subcode
        (2207001, None, 2207001, None, False, False),  # Subcode must not match top-level code
        (-2, 2207003, -2, 2207003, True, False),  # Download timeout subcode
        (2207003, None, 2207003, None, False, False),  # Subcode must not match top-level code
        (24, 2207008, 24, 2207008, True, True),  # Media builder missing/expired subcode
        (2207008, None, 2207008, None, False, False),  # Subcode must not match top-level code
        ("9007", "2207027", 9007, 2207027, True, False),  # String numeric codes/subcodes
        ("-2", "2207020", -2, 2207020, True, True),  # String negative code + expired subcode
        (True, None, None, None, False, False),  # Bool must not match code 1
        (["bad"], {"x": 1}, None, None, False, False),  # Unhashable JSON types must not crash
    ]

    for raw_code, raw_subcode, exp_code, exp_subcode, exp_retryable, exp_expired in cases:
        err_payload: dict[str, Any] = {"message": "Graph failure", "code": raw_code}
        if raw_subcode is not None:
            err_payload["error_subcode"] = raw_subcode

        def _handler(_request: httpx.Request, payload: dict[str, Any] = err_payload) -> httpx.Response:
            return httpx.Response(400, json={"error": payload})

        client = InstagramClient(cfg, transport=httpx.MockTransport(_handler))
        with pytest.raises(InstagramAPIError) as exc_info:
            await client.publish_container("cid_test")
        err = exc_info.value
        assert err.error_code == exp_code
        assert err.error_subcode == exp_subcode
        assert err.retryable is exp_retryable, f"retryable mismatch for {err_payload}"
        assert err.container_expired is exp_expired, f"container_expired mismatch for {err_payload}"

    db = Database(cfg.db_path)

    # 1) 9007/2207027 retries and keeps existing ig_container_id, then resumes it
    (cfg.media_dir / "reel_not_ready.mp4").write_bytes(b"\x00\x00\x00\x18ftypmp42")
    p_not_ready = db.create_post(
        media_type="reel",
        caption="Not ready yet",
        filename="reel_not_ready.mp4",
        original_filename="reel_not_ready.mp4",
        mime_type="video/mp4",
        file_size=12,
        scheduled_at=utc_now() - timedelta(minutes=1),
        max_retries=2,
    )
    state_9007 = {"create": 0, "publish": 0}

    def _handler_9007(request: httpx.Request) -> httpx.Response:
        path = request.url.path
        if request.method == "POST" and path.endswith("/12345/media"):
            state_9007["create"] += 1
            return httpx.Response(200, json={"id": "c_keep_9007"})
        if request.method == "GET" and path.endswith("/c_keep_9007"):
            return httpx.Response(200, json={"status_code": "FINISHED"})
        if request.method == "POST" and path.endswith("/12345/media_publish"):
            state_9007["publish"] += 1
            if state_9007["publish"] == 1:
                return httpx.Response(
                    400,
                    json={
                        "error": {
                            "message": "Media ID is not available",
                            "code": 9007,
                            "error_subcode": 2207027,
                        }
                    },
                )
            return httpx.Response(200, json={"id": "ig_9007_ok"})
        if request.method == "GET" and path.endswith("/ig_9007_ok"):
            return httpx.Response(200, json={"permalink": "https://www.instagram.com/reel/ok9007/"})
        return httpx.Response(404, json={"error": {"message": f"Unhandled {path}"}})

    sched_9007 = PostScheduler(cfg, db, InstagramClient(cfg, transport=httpx.MockTransport(_handler_9007)))
    after_first = await sched_9007.publish_post(p_not_ready["id"])
    assert after_first is not None
    assert after_first["status"] == "scheduled"
    assert after_first["ig_container_id"] == "c_keep_9007"
    assert after_first["next_retry_at"] is not None

    after_second = await sched_9007.publish_post(p_not_ready["id"])
    assert after_second is not None
    assert after_second["status"] == "published"
    assert after_second["ig_media_id"] == "ig_9007_ok"
    assert state_9007 == {"create": 1, "publish": 2}

    # 2) 352/2207026 fails immediately (non-retryable) and does not treat container as expired
    (cfg.media_dir / "reel_bad_fmt.mp4").write_bytes(b"\x00\x00\x00\x18ftypmp42")
    p_bad_fmt = db.create_post(
        media_type="reel",
        caption="Bad format",
        filename="reel_bad_fmt.mp4",
        original_filename="reel_bad_fmt.mp4",
        mime_type="video/mp4",
        file_size=12,
        scheduled_at=utc_now() - timedelta(minutes=1),
        max_retries=2,
    )
    db.set_container_id(p_bad_fmt["id"], "c_existing_352")

    def _handler_352(request: httpx.Request) -> httpx.Response:
        path = request.url.path
        if request.method == "GET" and path.endswith("/c_existing_352"):
            return httpx.Response(200, json={"status_code": "FINISHED"})
        if request.method == "POST" and path.endswith("/12345/media_publish"):
            return httpx.Response(
                400,
                json={
                    "error": {
                        "message": "Unsupported video format",
                        "code": 352,
                        "error_subcode": 2207026,
                    }
                },
            )
        return httpx.Response(404, json={"error": {"message": f"Unhandled {path}"}})

    sched_352 = PostScheduler(cfg, db, InstagramClient(cfg, transport=httpx.MockTransport(_handler_352)))
    after_352 = await sched_352.publish_post(p_bad_fmt["id"])
    assert after_352 is not None
    assert after_352["status"] == "failed"
    assert after_352["ig_container_id"] == "c_existing_352"

    # 3) -2/2207020 clears expired container ID and retries with a new container
    (cfg.media_dir / "reel_expired.mp4").write_bytes(b"\x00\x00\x00\x18ftypmp42")
    p_expired = db.create_post(
        media_type="reel",
        caption="Expired container",
        filename="reel_expired.mp4",
        original_filename="reel_expired.mp4",
        mime_type="video/mp4",
        file_size=12,
        scheduled_at=utc_now() - timedelta(minutes=1),
        max_retries=2,
    )
    db.set_container_id(p_expired["id"], "c_stale_2207020")
    state_exp = {"create": 0}

    def _handler_2207020(request: httpx.Request) -> httpx.Response:
        path = request.url.path
        if request.method == "GET" and path.endswith("/c_stale_2207020"):
            return httpx.Response(200, json={"status_code": "FINISHED"})
        if request.method == "POST" and path.endswith("/12345/media_publish"):
            body = request.content.decode("utf-8")
            if "c_stale_2207020" in body:
                return httpx.Response(
                    400,
                    json={
                        "error": {
                            "message": "The media you are trying to access has expired.",
                            "code": -2,
                            "error_subcode": 2207020,
                        }
                    },
                )
            return httpx.Response(200, json={"id": "ig_fresh_ok"})
        if request.method == "POST" and path.endswith("/12345/media"):
            state_exp["create"] += 1
            return httpx.Response(200, json={"id": "c_fresh_2207020"})
        if request.method == "GET" and path.endswith("/c_fresh_2207020"):
            return httpx.Response(200, json={"status_code": "FINISHED"})
        if request.method == "GET" and path.endswith("/ig_fresh_ok"):
            return httpx.Response(200, json={"permalink": None})
        return httpx.Response(404, json={"error": {"message": f"Unhandled {path}"}})

    sched_exp = PostScheduler(cfg, db, InstagramClient(cfg, transport=httpx.MockTransport(_handler_2207020)))
    exp_first = await sched_exp.publish_post(p_expired["id"])
    assert exp_first is not None
    assert exp_first["status"] == "scheduled"
    assert exp_first["ig_container_id"] is None
    assert exp_first["next_retry_at"] is not None

    exp_second = await sched_exp.publish_post(p_expired["id"])
    assert exp_second is not None
    assert exp_second["status"] == "published"
    assert exp_second["ig_media_id"] == "ig_fresh_ok"
    assert state_exp["create"] == 1

    # 4) -2/2207020 when retries are exhausted clears ig_container_id and marks failed
    (cfg.media_dir / "reel_expired_exhausted.mp4").write_bytes(b"\x00\x00\x00\x18ftypmp42")
    p_exhausted = db.create_post(
        media_type="reel",
        caption="Expired no retries left",
        filename="reel_expired_exhausted.mp4",
        original_filename="reel_expired_exhausted.mp4",
        mime_type="video/mp4",
        file_size=12,
        scheduled_at=utc_now() - timedelta(minutes=1),
        max_retries=0,
    )
    db.set_container_id(p_exhausted["id"], "c_stale_exhausted")

    def _handler_exhausted(request: httpx.Request) -> httpx.Response:
        if request.method == "GET" and request.url.path.endswith("/c_stale_exhausted"):
            return httpx.Response(
                400,
                json={
                    "error": {
                        "message": "The media you are trying to access has expired.",
                        "code": -2,
                        "error_subcode": 2207020,
                    }
                },
            )
        return httpx.Response(404, json={"error": {"message": f"Unhandled {request.url.path}"}})

    sched_exhausted = PostScheduler(cfg, db, InstagramClient(cfg, transport=httpx.MockTransport(_handler_exhausted)))
    exhausted_res = await sched_exhausted.publish_post(p_exhausted["id"])
    assert exhausted_res is not None
    assert exhausted_res["status"] == "failed"
    assert exhausted_res["ig_container_id"] is None

    # 5) 24/2207008 clears missing/expired builder container ID and retries with a fresh container
    (cfg.media_dir / "reel_builder_missing.mp4").write_bytes(b"\x00\x00\x00\x18ftypmp42")
    p_builder = db.create_post(
        media_type="reel",
        caption="Missing builder",
        filename="reel_builder_missing.mp4",
        original_filename="reel_builder_missing.mp4",
        mime_type="video/mp4",
        file_size=12,
        scheduled_at=utc_now() - timedelta(minutes=1),
        max_retries=2,
    )
    db.set_container_id(p_builder["id"], "c_missing_2207008")
    state_builder = {"create": 0}

    def _handler_2207008(request: httpx.Request) -> httpx.Response:
        path = request.url.path
        if request.method == "GET" and path.endswith("/c_missing_2207008"):
            return httpx.Response(200, json={"status_code": "FINISHED"})
        if request.method == "POST" and path.endswith("/12345/media_publish"):
            if "c_missing_2207008" in request.content.decode("utf-8"):
                return httpx.Response(
                    400,
                    json={
                        "error": {
                            "message": "The Media Builder with creation-ID does not exist or is expired.",
                            "code": 24,
                            "error_subcode": 2207008,
                        }
                    },
                )
            return httpx.Response(200, json={"id": "ig_2207008_ok"})
        if request.method == "POST" and path.endswith("/12345/media"):
            state_builder["create"] += 1
            return httpx.Response(200, json={"id": "c_fresh_2207008"})
        if request.method == "GET" and path.endswith("/c_fresh_2207008"):
            return httpx.Response(200, json={"status_code": "FINISHED"})
        if request.method == "GET" and path.endswith("/ig_2207008_ok"):
            return httpx.Response(200, json={"permalink": None})
        return httpx.Response(404, json={"error": {"message": f"Unhandled {path}"}})

    sched_builder = PostScheduler(cfg, db, InstagramClient(cfg, transport=httpx.MockTransport(_handler_2207008)))
    b_first = await sched_builder.publish_post(p_builder["id"])
    assert b_first is not None
    assert b_first["status"] == "scheduled"
    assert b_first["ig_container_id"] is None
    b_second = await sched_builder.publish_post(p_builder["id"])
    assert b_second is not None
    assert b_second["status"] == "published"
    assert b_second["ig_media_id"] == "ig_2207008_ok"
    assert state_builder["create"] == 1


@pytest.mark.asyncio
async def test_scheduler_log_status_redacts_detail_in_post_logs(tmp_path: Path):
    from urllib.parse import quote

    token = "secret|tok+log99"
    encoded = quote(token, safe="")
    cfg = _make_settings(
        tmp_path,
        dry_run=False,
        ig_user_id="12345",
        ig_access_token=token,
        public_base_url="https://bot.example.com",
        container_poll_interval_seconds=0.01,  # type: ignore[arg-type]
    )
    db = Database(cfg.db_path)
    (cfg.media_dir / "reel_log.mp4").write_bytes(b"\x00\x00\x00\x18ftypmp42")
    post = db.create_post(
        media_type="reel",
        caption="Log redaction",
        filename="reel_log.mp4",
        original_filename="reel_log.mp4",
        mime_type="video/mp4",
        file_size=12,
        scheduled_at=utc_now() - timedelta(minutes=1),
        max_retries=1,
    )

    polls = {"n": 0}

    def _handler(request: httpx.Request) -> httpx.Response:
        path = request.url.path
        if request.method == "POST" and path.endswith("/12345/media"):
            return httpx.Response(200, json={"id": "c_log_1"})
        if request.method == "GET" and path.endswith("/c_log_1"):
            polls["n"] += 1
            if polls["n"] == 1:
                return httpx.Response(
                    200,
                    json={"status_code": "IN_PROGRESS", "status": f"fetch failed for {token}"},
                )
            return httpx.Response(
                200,
                json={"status_code": "ERROR", "status": f"bad url {encoded}"},
            )
        return httpx.Response(404, json={"error": {"message": f"Unhandled {path}"}})

    sched = PostScheduler(cfg, db, InstagramClient(cfg, transport=httpx.MockTransport(_handler)))
    res = await sched.publish_post(post["id"])
    assert res is not None
    assert res["status"] == "failed"

    logs = db.get_logs(post["id"])
    status_logs = [entry["message"] for entry in logs if "status:" in entry["message"]]
    assert len(status_logs) == 2
    for entry in logs:
        assert token not in entry["message"]
        assert encoded not in entry["message"]
    assert any("IN_PROGRESS" in msg and "[REDACTED]" in msg for msg in status_logs)
    assert any("ERROR" in msg and "[REDACTED]" in msg for msg in status_logs)

    # wait_for_container also redacts raw & URL-encoded token on EXPIRED status directly
    def _expired_handler(_request: httpx.Request) -> httpx.Response:
        return httpx.Response(
            200,
            json={"status_code": "EXPIRED", "status": f"raw {token} enc {encoded}"},
        )

    client_exp = InstagramClient(cfg, transport=httpx.MockTransport(_expired_handler))
    with pytest.raises(InstagramAPIError) as exp_exc:
        await client_exp.wait_for_container("c_exp_secret")
    assert exp_exc.value.container_expired is True
    assert token not in str(exp_exc.value)
    assert encoded not in str(exp_exc.value)
    assert "[REDACTED]" in str(exp_exc.value)

    # wait_for_container redacts mixed-case token echoed in status_code before upper()
    # and reports UNKNOWN on the first poll when status_code is empty
    cfg_fast_timeout = _make_settings(
        tmp_path,
        dry_run=False,
        ig_user_id="12345",
        ig_access_token=token,
        public_base_url="https://bot.example.com",
        container_poll_interval_seconds=0.01,  # type: ignore[arg-type]
        container_poll_timeout_seconds=0,
    )
    seen_empty: list[tuple[str, str]] = []

    def _empty_handler(_request: httpx.Request) -> httpx.Response:
        return httpx.Response(200, json={"status_code": "", "status": "pending"})

    with pytest.raises(InstagramAPIError):
        await InstagramClient(
            cfg_fast_timeout, transport=httpx.MockTransport(_empty_handler)
        ).wait_for_container("c_empty", on_status=lambda s, d: seen_empty.append((s, d)))
    assert seen_empty == [("UNKNOWN", "pending")]

    p_code_leak = db.create_post(
        media_type="reel",
        caption="Status code redaction",
        filename="reel_log.mp4",
        original_filename="reel_log.mp4",
        mime_type="video/mp4",
        file_size=12,
        scheduled_at=utc_now() - timedelta(minutes=1),
        max_retries=0,
    )
    db.set_container_id(p_code_leak["id"], f"cid_{token}")

    def _code_leak_handler(_request: httpx.Request) -> httpx.Response:
        return httpx.Response(200, json={"status_code": f"err_{token}", "status": f"err_{token}"})

    sched_leak = PostScheduler(
        cfg_fast_timeout,
        db,
        InstagramClient(cfg_fast_timeout, transport=httpx.MockTransport(_code_leak_handler)),
    )
    await sched_leak.publish_post(p_code_leak["id"])
    for entry in db.get_logs(p_code_leak["id"]):
        assert token not in entry["message"]
        assert token.upper() not in entry["message"]
        assert encoded not in entry["message"]
    assert any("status:" in entry["message"] and "[REDACTED]" in entry["message"] for entry in db.get_logs(p_code_leak["id"]))

    # _log_status also redacts directly when a client emits identical status_code and detail containing token
    p_direct_cb = db.create_post(
        media_type="reel",
        caption="Direct callback redaction",
        filename="reel_log.mp4",
        original_filename="reel_log.mp4",
        mime_type="video/mp4",
        file_size=12,
        scheduled_at=utc_now() - timedelta(minutes=1),
        max_retries=0,
    )
    db.set_container_id(p_direct_cb["id"], f"cid_cb_{token}")

    class _LeakyCallbackClient:
        async def wait_for_container(self, _cid: str, on_status=None) -> str:
            if on_status:
                on_status(f"ERR_{token}", f"ERR_{token}")
            return "FINISHED"

        async def publish_container(self, _cid: str) -> str:
            return "ig_cb_ok"

        async def get_permalink(self, _mid: str) -> str | None:
            return None

    sched_cb = PostScheduler(cfg, db, _LeakyCallbackClient())  # type: ignore[arg-type]
    await sched_cb.publish_post(p_direct_cb["id"])
    cb_status_logs = [e["message"] for e in db.get_logs(p_direct_cb["id"]) if "status:" in e["message"]]
    assert len(cb_status_logs) == 1
    assert token not in cb_status_logs[0]
    assert cb_status_logs[0] == "Container cid_cb_[REDACTED] status: ERR_[REDACTED]"

SMTP_TEST_SETTINGS: dict[str, Any] = {
    "smtp_enabled": True,
    "smtp_host": "smtp.example.com",
    "smtp_port": 587,
    "smtp_username": "bot@example.com",
    "smtp_password": "smtp-pass-123",
    "smtp_from": "",
    "notify_email_to": "a@example.com, b@example.com",
    "smtp_use_tls": True,
    "smtp_use_ssl": False,
}


class _FakeSMTP:
    instances: list["_FakeSMTP"] = []
    login_error: Exception | None = None

    def __init__(self, host: str, port: int, **_kwargs: Any) -> None:
        self.address = (host, port)
        self.calls: list[str] = []
        self.messages: list[Any] = []
        _FakeSMTP.instances.append(self)

    def __enter__(self) -> "_FakeSMTP":
        return self

    def __exit__(self, *_exc: Any) -> None:
        return None

    def ehlo(self) -> None:
        pass

    def starttls(self, **_kwargs: Any) -> None:
        self.calls.append("starttls")

    def login(self, _user: str, _password: str) -> None:
        self.calls.append("login")
        if _FakeSMTP.login_error is not None:
            raise _FakeSMTP.login_error

    def send_message(self, msg: Any, *, from_addr: str, to_addrs: list[str]) -> None:
        self.messages.append((msg, from_addr, to_addrs))


@pytest.fixture
def fake_smtp(monkeypatch: pytest.MonkeyPatch):
    monkeypatch.setattr(_FakeSMTP, "instances", [])
    monkeypatch.setattr(_FakeSMTP, "login_error", None)
    monkeypatch.setattr("app.notifications.smtplib.SMTP", _FakeSMTP)
    return _FakeSMTP


def _create_due_photo(db: Database, caption: str = "Hello") -> dict[str, Any]:
    return db.create_post(
        media_type="photo",
        caption=caption,
        filename="photo_x.jpg",
        original_filename="x.jpg",
        mime_type="image/jpeg",
        file_size=1,
        scheduled_at=utc_now() - timedelta(minutes=1),
        max_retries=0,
    )


@pytest.mark.asyncio
async def test_publish_sends_one_email_and_survives_smtp_failure(tmp_path: Path, fake_smtp):
    cfg = _make_settings(tmp_path, **SMTP_TEST_SETTINGS)
    db = Database(cfg.db_path)
    sched = PostScheduler(cfg, db, InstagramClient(cfg))

    post = _create_due_photo(db, caption="Sunset caption")
    await sched.publish_post(post["id"])
    # Already published: must not send a second email.
    await sched.publish_post(post["id"])
    await sched.stop()

    assert len(fake_smtp.instances) == 1
    smtp = fake_smtp.instances[0]
    assert smtp.calls == ["starttls", "login"]
    msg, from_addr, to_addrs = smtp.messages[0]
    assert from_addr == "bot@example.com"
    assert to_addrs == ["a@example.com", "b@example.com"]
    assert "Published Photo" in msg["Subject"]
    assert "Sunset caption" in msg.get_content()
    assert any("Email notification sent" in e["message"] for e in db.get_logs(post["id"]))

    # An SMTP failure is logged without the password and leaves the post published.
    fake_smtp.login_error = RuntimeError("bad login smtp-pass-123")
    failing = _create_due_photo(db)
    await sched.publish_post(failing["id"])
    await sched.stop()
    assert db.get_post(failing["id"])["status"] == "published"
    logs = [e["message"] for e in db.get_logs(failing["id"])]
    assert any("Email notification failed" in m for m in logs)
    assert not any("smtp-pass-123" in m for m in logs)


@pytest.mark.asyncio
async def test_no_email_when_disabled_or_publish_fails(tmp_path: Path, fake_smtp):
    cfg_off = _make_settings(tmp_path / "off")
    db_off = Database(cfg_off.db_path)
    sched_off = PostScheduler(cfg_off, db_off, InstagramClient(cfg_off))
    await sched_off.publish_post(_create_due_photo(db_off)["id"])
    await sched_off.stop()

    # Live mode without PUBLIC_BASE_URL fails before reaching Instagram.
    cfg_fail = _make_settings(tmp_path / "fail", dry_run=False, **SMTP_TEST_SETTINGS)
    db_fail = Database(cfg_fail.db_path)
    sched_fail = PostScheduler(cfg_fail, db_fail, InstagramClient(cfg_fail))
    failed = await sched_fail.publish_post(_create_due_photo(db_fail)["id"])
    await sched_fail.stop()

    assert failed is not None and failed["status"] == "failed"
    assert fake_smtp.instances == []


def test_api_test_email(tmp_path: Path, fake_smtp):
    with TestClient(create_app(_make_settings(tmp_path / "off"), start_scheduler=False)) as client:
        resp = client.post("/api/settings/test-email")
        assert resp.status_code == 400
        assert "not fully configured" in resp.json()["error"]

    cfg = _make_settings(tmp_path / "on", dashboard_password="pw", **SMTP_TEST_SETTINGS)
    with TestClient(create_app(cfg, start_scheduler=False)) as client:
        assert client.post("/api/settings/test-email").status_code == 401
        assert fake_smtp.instances == []
        client.post("/api/auth/login", json={"username": cfg.dashboard_username, "password": "pw"})
        resp = client.post("/api/settings/test-email")
        assert resp.status_code == 200
        assert resp.json()["recipients"] == ["a@example.com", "b@example.com"]
        assert client.get("/api/status").json()["email_notifications_configured"] is True

        fake_smtp.login_error = RuntimeError("bad login smtp-pass-123")
        resp = client.post("/api/settings/test-email")
        assert resp.status_code == 400
        assert "smtp-pass-123" not in resp.text


def test_dashboard_assets_are_versioned(tmp_path: Path):
    with TestClient(create_app(_make_settings(tmp_path), start_scheduler=False)) as client:
        resp = client.get("/")
        assert resp.status_code == 200
        assert resp.headers["cache-control"] == "no-cache"
        for name in ("styles.css", "app.js"):
            match = re.search(rf'"(/static/{re.escape(name)}\?v=[0-9a-f]{{12}})"', resp.text)
            assert match, name
            assert client.get(match.group(1)).status_code == 200
