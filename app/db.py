from __future__ import annotations

import json
import sqlite3
import threading
import uuid
from contextlib import contextmanager
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Iterator

UTC_FMT = "%Y-%m-%dT%H:%M:%SZ"


def utc_now() -> datetime:
    return datetime.now(timezone.utc)


def format_utc(dt: datetime) -> str:
    return dt.astimezone(timezone.utc).strftime(UTC_FMT)


def parse_utc(value: str) -> datetime:
    cleaned = value.strip()
    if cleaned.endswith("Z"):
        cleaned = cleaned[:-1] + "+00:00"
    dt = datetime.fromisoformat(cleaned)
    if dt.tzinfo is None:
        dt = dt.replace(tzinfo=timezone.utc)
    return dt.astimezone(timezone.utc)


SCHEMA_SQL = """
CREATE TABLE IF NOT EXISTS posts (
    id TEXT PRIMARY KEY,
    media_type TEXT NOT NULL CHECK(media_type IN ('photo', 'reel')),
    caption TEXT NOT NULL DEFAULT '',
    filename TEXT NOT NULL,
    original_filename TEXT NOT NULL,
    mime_type TEXT NOT NULL,
    file_size INTEGER NOT NULL DEFAULT 0,
    cover_filename TEXT,
    share_to_feed INTEGER NOT NULL DEFAULT 1,
    thumb_offset_ms INTEGER,
    scheduled_at TEXT NOT NULL,
    status TEXT NOT NULL CHECK(status IN ('scheduled', 'publishing', 'published', 'failed', 'cancelled')),
    attempts INTEGER NOT NULL DEFAULT 0,
    max_retries INTEGER NOT NULL DEFAULT 3,
    next_retry_at TEXT,
    ig_container_id TEXT,
    ig_media_id TEXT,
    ig_permalink TEXT,
    last_error TEXT,
    published_at TEXT,
    created_at TEXT NOT NULL,
    updated_at TEXT NOT NULL
);

CREATE INDEX IF NOT EXISTS idx_posts_status_schedule
    ON posts(status, scheduled_at, next_retry_at);

CREATE TABLE IF NOT EXISTS post_logs (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    post_id TEXT NOT NULL,
    level TEXT NOT NULL CHECK(level IN ('info', 'warning', 'error', 'success')),
    message TEXT NOT NULL,
    created_at TEXT NOT NULL,
    FOREIGN KEY(post_id) REFERENCES posts(id) ON DELETE CASCADE
);

CREATE INDEX IF NOT EXISTS idx_post_logs_post_id
    ON post_logs(post_id, id DESC);

CREATE TABLE IF NOT EXISTS app_state (
    key TEXT PRIMARY KEY,
    value TEXT NOT NULL
);
"""

# Columns added after the first release, for databases that already exist.
ADDED_POST_COLUMNS = {
    "website_section": "TEXT NOT NULL DEFAULT 'none'",
    "website_title": "TEXT NOT NULL DEFAULT ''",
    "website_summary": "TEXT NOT NULL DEFAULT ''",
    "website_cover": "TEXT",
    "website_synced_at": "TEXT",
}


def _row_to_post(row: sqlite3.Row) -> dict[str, Any]:
    data = dict(row)
    data["share_to_feed"] = bool(data.get("share_to_feed"))
    return data


class Database:
    def __init__(self, db_path: Path) -> None:
        self.db_path = Path(db_path)
        self.db_path.parent.mkdir(parents=True, exist_ok=True)
        self._lock = threading.RLock()
        self.init_schema()

    @contextmanager
    def _connect(self) -> Iterator[sqlite3.Connection]:
        with self._lock:
            conn = sqlite3.connect(str(self.db_path), timeout=30.0)
            conn.row_factory = sqlite3.Row
            conn.execute("PRAGMA foreign_keys = ON;")
            conn.execute("PRAGMA journal_mode = WAL;")
            conn.execute("PRAGMA busy_timeout = 5000;")
            try:
                yield conn
                conn.commit()
            except Exception:
                conn.rollback()
                raise
            finally:
                conn.close()

    def init_schema(self) -> None:
        with self._connect() as conn:
            conn.executescript(SCHEMA_SQL)
            existing = {row["name"] for row in conn.execute("PRAGMA table_info(posts)")}
            for name, definition in ADDED_POST_COLUMNS.items():
                if name not in existing:
                    conn.execute(f"ALTER TABLE posts ADD COLUMN {name} {definition}")

    def get_state(self, key: str, default: str = "") -> str:
        with self._connect() as conn:
            row = conn.execute("SELECT value FROM app_state WHERE key = ?", (key,)).fetchone()
            return row["value"] if row else default

    def set_state(self, key: str, value: str) -> None:
        with self._connect() as conn:
            conn.execute(
                "INSERT INTO app_state (key, value) VALUES (?, ?) "
                "ON CONFLICT(key) DO UPDATE SET value = excluded.value",
                (key, value),
            )

    def is_scheduler_paused(self) -> bool:
        return self.get_state("scheduler_paused", "false") == "true"

    def set_scheduler_paused(self, paused: bool) -> None:
        self.set_state("scheduler_paused", "true" if paused else "false")

    def create_post(
        self,
        *,
        media_type: str,
        caption: str,
        filename: str,
        original_filename: str,
        mime_type: str,
        file_size: int,
        scheduled_at: datetime,
        max_retries: int,
        cover_filename: str | None = None,
        share_to_feed: bool = True,
        thumb_offset_ms: int | None = None,
        website_section: str = "none",
        website_title: str = "",
        website_summary: str = "",
    ) -> dict[str, Any]:
        post_id = uuid.uuid4().hex
        now_str = format_utc(utc_now())
        sched_str = format_utc(scheduled_at)
        with self._connect() as conn:
            conn.execute(
                """
                INSERT INTO posts (
                    id, media_type, caption, filename, original_filename, mime_type,
                    file_size, cover_filename, share_to_feed, thumb_offset_ms,
                    scheduled_at, status, attempts, max_retries, created_at, updated_at,
                    website_section, website_title, website_summary
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, 'scheduled', 0, ?, ?, ?, ?, ?, ?)
                """,
                (
                    post_id,
                    media_type,
                    caption,
                    filename,
                    original_filename,
                    mime_type,
                    file_size,
                    cover_filename,
                    1 if share_to_feed else 0,
                    thumb_offset_ms,
                    sched_str,
                    max_retries,
                    now_str,
                    now_str,
                    website_section,
                    website_title,
                    website_summary,
                ),
            )
            conn.execute(
                "INSERT INTO post_logs (post_id, level, message, created_at) VALUES (?, ?, ?, ?)",
                (post_id, "info", f"Post scheduled for {sched_str}", now_str),
            )
            row = conn.execute("SELECT * FROM posts WHERE id = ?", (post_id,)).fetchone()
            return _row_to_post(row)

    def get_post(self, post_id: str) -> dict[str, Any] | None:
        with self._connect() as conn:
            row = conn.execute("SELECT * FROM posts WHERE id = ?", (post_id,)).fetchone()
            return _row_to_post(row) if row else None

    def list_posts(
        self,
        *,
        status: str | None = None,
        media_type: str | None = None,
        limit: int = 200,
    ) -> list[dict[str, Any]]:
        clauses: list[str] = []
        params: list[Any] = []
        if status and status != "all":
            clauses.append("status = ?")
            params.append(status)
        if media_type and media_type != "all":
            clauses.append("media_type = ?")
            params.append(media_type)
        where = f"WHERE {' AND '.join(clauses)}" if clauses else ""
        sql = (
            f"SELECT * FROM posts {where} "
            "ORDER BY CASE status WHEN 'publishing' THEN 0 WHEN 'scheduled' THEN 1 "
            "WHEN 'failed' THEN 2 WHEN 'published' THEN 3 ELSE 4 END, "
            "scheduled_at DESC LIMIT ?"
        )
        params.append(limit)
        with self._connect() as conn:
            rows = conn.execute(sql, params).fetchall()
            return [_row_to_post(r) for r in rows]

    def get_stats(self) -> dict[str, int]:
        with self._connect() as conn:
            rows = conn.execute(
                "SELECT status, COUNT(*) AS cnt FROM posts GROUP BY status"
            ).fetchall()
            stats = {
                "scheduled": 0,
                "publishing": 0,
                "published": 0,
                "failed": 0,
                "cancelled": 0,
                "total": 0,
            }
            for row in rows:
                status = row["status"]
                cnt = int(row["cnt"])
                stats[status] = cnt
                stats["total"] += cnt
            return stats

    def update_post(
        self,
        post_id: str,
        *,
        caption: str | None = None,
        scheduled_at: datetime | None = None,
        share_to_feed: bool | None = None,
        thumb_offset_ms: int | None = None,
        clear_thumb_offset: bool = False,
        status: str | None = None,
        cover_filename: str | None = None,
        clear_cover_filename: bool = False,
        clear_container_id: bool = False,
        clear_error: bool = False,
        allowed_statuses: tuple[str, ...] | None = None,
    ) -> dict[str, Any] | None:
        sets: list[str] = []
        params: list[Any] = []
        if caption is not None:
            sets.append("caption = ?")
            params.append(caption)
        if scheduled_at is not None:
            sets.append("scheduled_at = ?")
            params.append(format_utc(scheduled_at))
            sets.append("next_retry_at = NULL")
        if share_to_feed is not None:
            sets.append("share_to_feed = ?")
            params.append(1 if share_to_feed else 0)
        if clear_thumb_offset:
            sets.append("thumb_offset_ms = NULL")
        elif thumb_offset_ms is not None:
            sets.append("thumb_offset_ms = ?")
            params.append(thumb_offset_ms)
        if status is not None:
            sets.append("status = ?")
            params.append(status)
        if clear_cover_filename:
            sets.append("cover_filename = NULL")
        elif cover_filename is not None:
            sets.append("cover_filename = ?")
            params.append(cover_filename)
        if clear_container_id:
            sets.append("ig_container_id = NULL")
        if clear_error:
            sets.append("last_error = NULL")
            sets.append("next_retry_at = NULL")

        if not sets:
            return self.get_post(post_id)

        sets.append("updated_at = ?")
        params.append(format_utc(utc_now()))
        where_clause = "id = ?"
        where_params: list[Any] = [post_id]
        if allowed_statuses:
            placeholders = ",".join("?" for _ in allowed_statuses)
            where_clause += f" AND status IN ({placeholders})"
            where_params.extend(allowed_statuses)

        with self._connect() as conn:
            conn.execute(
                f"UPDATE posts SET {', '.join(sets)} WHERE {where_clause}",
                (*params, *where_params),
            )
            row = conn.execute("SELECT * FROM posts WHERE id = ?", (post_id,)).fetchone()
            return _row_to_post(row) if row else None

    def delete_post(self, post_id: str) -> dict[str, Any] | None:
        with self._connect() as conn:
            row = conn.execute("SELECT * FROM posts WHERE id = ?", (post_id,)).fetchone()
            if not row:
                return None
            post = _row_to_post(row)
            conn.execute("DELETE FROM posts WHERE id = ?", (post_id,))
            self._queue_cover_removal(conn, post["website_cover"])
            return post

    def delete_post_if_allowed(
        self,
        post_id: str,
        *,
        forbidden_statuses: tuple[str, ...] = ("publishing",),
    ) -> tuple[bool, dict[str, Any] | None]:
        with self._connect() as conn:
            row = conn.execute("SELECT * FROM posts WHERE id = ?", (post_id,)).fetchone()
            if not row:
                return False, None
            post = _row_to_post(row)
            if post["status"] in forbidden_statuses:
                return False, post
            conn.execute("DELETE FROM posts WHERE id = ?", (post_id,))
            self._queue_cover_removal(conn, post["website_cover"])
            return True, post

    def add_log(self, post_id: str, level: str, message: str) -> None:
        with self._connect() as conn:
            conn.execute(
                "INSERT INTO post_logs (post_id, level, message, created_at) VALUES (?, ?, ?, ?)",
                (post_id, level, message, format_utc(utc_now())),
            )

    def get_logs(self, post_id: str, limit: int = 100) -> list[dict[str, Any]]:
        with self._connect() as conn:
            rows = conn.execute(
                "SELECT id, post_id, level, message, created_at "
                "FROM post_logs WHERE post_id = ? ORDER BY id DESC LIMIT ?",
                (post_id, limit),
            ).fetchall()
            return [dict(r) for r in rows]

    def get_due_posts(self, now: datetime | None = None, limit: int = 5) -> list[dict[str, Any]]:
        now_str = format_utc(now or utc_now())
        with self._connect() as conn:
            rows = conn.execute(
                """
                SELECT * FROM posts
                WHERE status = 'scheduled'
                  AND COALESCE(next_retry_at, scheduled_at) <= ?
                ORDER BY COALESCE(next_retry_at, scheduled_at) ASC
                LIMIT ?
                """,
                (now_str, limit),
            ).fetchall()
            return [_row_to_post(r) for r in rows]

    def claim_post_for_publishing(self, post_id: str, *, allow_failed: bool = False) -> bool:
        allowed = ("scheduled", "failed") if allow_failed else ("scheduled",)
        placeholders = ",".join("?" for _ in allowed)
        now_str = format_utc(utc_now())
        with self._connect() as conn:
            cursor = conn.execute(
                f"""
                UPDATE posts
                SET status = 'publishing',
                    attempts = attempts + 1,
                    next_retry_at = NULL,
                    updated_at = ?
                WHERE id = ? AND status IN ({placeholders})
                """,
                (now_str, post_id, *allowed),
            )
            return cursor.rowcount == 1

    def set_container_id(self, post_id: str, container_id: str) -> None:
        now_str = format_utc(utc_now())
        with self._connect() as conn:
            conn.execute(
                "UPDATE posts SET ig_container_id = ?, updated_at = ? WHERE id = ?",
                (container_id, now_str, post_id),
            )

    def clear_container_id(self, post_id: str) -> None:
        now_str = format_utc(utc_now())
        with self._connect() as conn:
            conn.execute(
                "UPDATE posts SET ig_container_id = NULL, updated_at = ? WHERE id = ?",
                (now_str, post_id),
            )

    def mark_published(
        self,
        post_id: str,
        *,
        ig_media_id: str,
        ig_permalink: str | None = None,
    ) -> dict[str, Any] | None:
        now_str = format_utc(utc_now())
        with self._connect() as conn:
            conn.execute(
                """
                UPDATE posts
                SET status = 'published',
                    ig_media_id = ?,
                    ig_permalink = ?,
                    last_error = NULL,
                    next_retry_at = NULL,
                    published_at = ?,
                    updated_at = ?
                WHERE id = ?
                """,
                (ig_media_id, ig_permalink, now_str, now_str, post_id),
            )
            row = conn.execute("SELECT * FROM posts WHERE id = ?", (post_id,)).fetchone()
            return _row_to_post(row) if row else None

    def mark_retry(
        self,
        post_id: str,
        *,
        error: str,
        next_retry_at: datetime,
    ) -> dict[str, Any] | None:
        now_str = format_utc(utc_now())
        retry_str = format_utc(next_retry_at)
        with self._connect() as conn:
            conn.execute(
                """
                UPDATE posts
                SET status = 'scheduled',
                    last_error = ?,
                    next_retry_at = ?,
                    updated_at = ?
                WHERE id = ?
                """,
                (error, retry_str, now_str, post_id),
            )
            row = conn.execute("SELECT * FROM posts WHERE id = ?", (post_id,)).fetchone()
            return _row_to_post(row) if row else None

    def mark_failed(self, post_id: str, *, error: str) -> dict[str, Any] | None:
        now_str = format_utc(utc_now())
        with self._connect() as conn:
            conn.execute(
                """
                UPDATE posts
                SET status = 'failed',
                    last_error = ?,
                    next_retry_at = NULL,
                    updated_at = ?
                WHERE id = ?
                """,
                (error, now_str, post_id),
            )
            row = conn.execute("SELECT * FROM posts WHERE id = ?", (post_id,)).fetchone()
            return _row_to_post(row) if row else None

    def reset_for_retry(self, post_id: str) -> dict[str, Any] | None:
        now_str = format_utc(utc_now())
        with self._connect() as conn:
            conn.execute(
                """
                UPDATE posts
                SET status = 'scheduled',
                    attempts = 0,
                    next_retry_at = NULL,
                    scheduled_at = ?,
                    last_error = NULL,
                    ig_container_id = NULL,
                    updated_at = ?
                WHERE id = ? AND status IN ('failed', 'cancelled')
                """,
                (now_str, now_str, post_id),
            )
            row = conn.execute("SELECT * FROM posts WHERE id = ?", (post_id,)).fetchone()
            return _row_to_post(row) if row else None

    def recover_stuck_publishing(self) -> int:
        """Recover posts left in 'publishing' after an unclean server restart.

        Moves them back to 'scheduled' while preserving any existing ig_container_id
        so the scheduler resumes polling/publishing instead of creating duplicates.
        """
        now_str = format_utc(utc_now())
        with self._connect() as conn:
            rows = conn.execute(
                "SELECT id, ig_container_id FROM posts WHERE status = 'publishing'"
            ).fetchall()
            for row in rows:
                conn.execute(
                    """
                    UPDATE posts
                    SET status = 'scheduled',
                        next_retry_at = ?,
                        updated_at = ?
                    WHERE id = ?
                    """,
                    (now_str, now_str, row["id"]),
                )
                msg = (
                    f"Recovered after restart; will resume existing container {row['ig_container_id']}."
                    if row["ig_container_id"]
                    else "Recovered after restart; queued for publishing retry."
                )
                conn.execute(
                    "INSERT INTO post_logs (post_id, level, message, created_at) VALUES (?, ?, ?, ?)",
                    (row["id"], "warning", msg, now_str),
                )
            return len(rows)

    def get_active_filenames(self) -> set[str]:
        with self._connect() as conn:
            rows = conn.execute("SELECT filename, cover_filename FROM posts").fetchall()
            names: set[str] = set()
            for row in rows:
                if row["filename"]:
                    names.add(row["filename"])
                if row["cover_filename"]:
                    names.add(row["cover_filename"])
            return names

    # ------------------------------------------------------------------
    # Website
    # ------------------------------------------------------------------
    @staticmethod
    def _get_state(conn: sqlite3.Connection, key: str, default: str = "") -> str:
        row = conn.execute("SELECT value FROM app_state WHERE key = ?", (key,)).fetchone()
        return row["value"] if row else default

    @staticmethod
    def _set_state(conn: sqlite3.Connection, key: str, value: str) -> None:
        conn.execute(
            "INSERT INTO app_state (key, value) VALUES (?, ?) "
            "ON CONFLICT(key) DO UPDATE SET value = excluded.value",
            (key, value),
        )

    def _queue_cover_removal(self, conn: sqlite3.Connection, cover: str | None) -> None:
        if not cover:
            return
        covers = json.loads(self._get_state(conn, "website_removed_covers", "[]"))
        if cover not in covers:
            self._set_state(conn, "website_removed_covers", json.dumps([*covers, cover]))

    def unused_website_covers(self, limit: int = 500) -> list[str]:
        """Covers to delete from the website: queued, and not used by any other post."""
        with self._connect() as conn:
            covers = json.loads(self._get_state(conn, "website_removed_covers", "[]"))
            used = {
                row["website_cover"]
                for row in conn.execute("SELECT website_cover FROM posts WHERE website_cover IS NOT NULL")
            }
            return [cover for cover in covers if cover not in used][:limit]

    def set_website(self, post_id: str, *, section: str, title: str, summary: str) -> dict[str, Any] | None:
        with self._connect() as conn:
            row = conn.execute("SELECT website_cover FROM posts WHERE id = ?", (post_id,)).fetchone()
            if row is None:
                return None
            conn.execute(
                """
                UPDATE posts
                SET website_section = ?, website_title = ?, website_summary = ?, updated_at = ?
                WHERE id = ?
                """,
                (section, title, summary, format_utc(utc_now()), post_id),
            )
            if section == "none":
                conn.execute("UPDATE posts SET website_cover = NULL WHERE id = ?", (post_id,))
                self._queue_cover_removal(conn, row["website_cover"])
            updated = conn.execute("SELECT * FROM posts WHERE id = ?", (post_id,)).fetchone()
            return _row_to_post(updated)

    def set_website_cover(self, post_id: str, cover: str) -> None:
        with self._connect() as conn:
            updated = conn.execute(
                "UPDATE posts SET website_cover = ? WHERE id = ? AND website_section != 'none'",
                (cover, post_id),
            )
            if not updated.rowcount:
                # Deleted or taken off the website while its cover was uploading.
                self._queue_cover_removal(conn, cover)

    def set_permalink(self, post_id: str, permalink: str) -> None:
        with self._connect() as conn:
            conn.execute("UPDATE posts SET ig_permalink = ? WHERE id = ?", (permalink, post_id))

    def list_website_posts(self, section: str, limit: int, *, include_dry_run: bool) -> list[dict[str, Any]]:
        dry_filter = "" if include_dry_run else "AND ig_media_id NOT LIKE 'dry_%'"
        with self._connect() as conn:
            rows = conn.execute(
                f"""
                SELECT * FROM posts
                WHERE status = 'published' AND website_section = ? {dry_filter}
                ORDER BY published_at DESC, created_at DESC
                LIMIT ?
                """,
                (section, limit),
            ).fetchall()
            return [_row_to_post(r) for r in rows]

    def request_website_sync(self) -> None:
        with self._connect() as conn:
            version = int(self._get_state(conn, "website_requested", "0")) + 1
            self._set_state(conn, "website_requested", str(version))
            self._set_state(conn, "website_retry_at", "")

    def website_requested_version(self) -> int:
        return int(self.get_state("website_requested", "0"))

    def website_sync_pending(self) -> bool:
        return self.website_requested_version() > int(self.get_state("website_sent", "0"))

    def fail_website_sync(self, error: str, failures: int, retry_at: datetime) -> None:
        with self._connect() as conn:
            self._set_state(conn, "website_error", error)
            self._set_state(conn, "website_failures", str(failures))
            self._set_state(conn, "website_retry_at", format_utc(retry_at))

    def finish_website_sync(self, version: int, post_ids: list[str], removed_covers: list[str]) -> list[str]:
        """Record a successful sync. Returns the posts that were not on the website before."""
        now_str = format_utc(utc_now())
        with self._connect() as conn:
            before = {
                row["id"] for row in conn.execute("SELECT id FROM posts WHERE website_synced_at IS NOT NULL")
            }
            conn.execute("UPDATE posts SET website_synced_at = NULL WHERE website_synced_at IS NOT NULL")
            conn.executemany(
                "UPDATE posts SET website_synced_at = ? WHERE id = ?",
                [(now_str, post_id) for post_id in post_ids],
            )
            covers = json.loads(self._get_state(conn, "website_removed_covers", "[]"))
            left = [cover for cover in covers if cover not in removed_covers]
            self._set_state(conn, "website_removed_covers", json.dumps(left))
            self._set_state(conn, "website_sent", str(version))
            self._set_state(conn, "website_synced_at", now_str)
            self._set_state(conn, "website_error", "")
            self._set_state(conn, "website_failures", "0")
            self._set_state(conn, "website_retry_at", "")
            existing = {row["id"] for row in conn.execute("SELECT id FROM posts")}
            return [post_id for post_id in post_ids if post_id not in before and post_id in existing]
