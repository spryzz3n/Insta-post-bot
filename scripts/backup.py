"""Create a consistent backup of InstaBot's SQLite database, secret key, and optional media."""

from __future__ import annotations

import argparse
import json
import os
import re
import shutil
import sqlite3
import sys
from datetime import datetime, timezone
from pathlib import Path

BACKUP_PREFIX = "instabot-backup-"
BACKUP_NAME_RE = re.compile(r"^instabot-backup-(\d{8}T\d{6}Z)(?:-(\d+))?$")


def _backup_sort_key(path: Path) -> tuple[str, int] | None:
    match = BACKUP_NAME_RE.match(path.name)
    if not match:
        return None
    return (match.group(1), int(match.group(2) or 0))


def _is_relative_to(child: Path, parent: Path) -> bool:
    try:
        child.relative_to(parent)
        return True
    except ValueError:
        return False


def create_backup(
    data_dir: Path,
    backup_dir: Path,
    *,
    include_media: bool = False,
    keep: int = 0,
) -> Path:
    data_dir = Path(data_dir).resolve()
    backup_dir = Path(backup_dir).resolve()
    db_path = data_dir / "instabot.db"

    if not db_path.is_file():
        raise FileNotFoundError(f"Database not found: {db_path}")

    media_dir = data_dir / "media"
    if include_media and media_dir.exists() and _is_relative_to(backup_dir, media_dir):
        raise ValueError("backup_dir cannot be inside data_dir/media when --include-media is set.")
    if keep < 0:
        raise ValueError("keep must be >= 0.")

    backup_dir.mkdir(parents=True, exist_ok=True)
    stamp = datetime.now(timezone.utc).strftime("%Y%m%dT%H%M%SZ")
    staging = backup_dir / f".tmp-{BACKUP_PREFIX}{stamp}-{os.getpid()}"
    if staging.exists():
        shutil.rmtree(staging)
    staging.mkdir(parents=True, exist_ok=False)

    try:
        dst_db = staging / "instabot.db"
        src_conn = sqlite3.connect(f"{db_path.as_uri()}?mode=ro", uri=True, timeout=30.0)
        try:
            dst_conn = sqlite3.connect(str(dst_db), timeout=30.0)
            try:
                src_conn.backup(dst_conn)
                dst_conn.commit()
                result = dst_conn.execute("PRAGMA integrity_check;").fetchone()
                if not result or str(result[0]).lower() != "ok":
                    raise RuntimeError(f"Backup integrity check failed: {result}")
            finally:
                dst_conn.close()
        finally:
            src_conn.close()

        secret_src = data_dir / ".secret_key"
        secret_copied = False
        if secret_src.is_file():
            secret_dst = staging / ".secret_key"
            shutil.copy2(secret_src, secret_dst)
            try:
                os.chmod(secret_dst, 0o600)
            except OSError:
                pass
            secret_copied = True

        media_files = 0
        if include_media and media_dir.is_dir():
            media_dst = staging / "media"
            shutil.copytree(media_dir, media_dst)
            media_files = sum(1 for item in media_dst.rglob("*") if item.is_file())

        manifest = {
            "created_at": stamp,
            "db_bytes": dst_db.stat().st_size,
            "secret_key_backed_up": secret_copied,
            "media_included": include_media,
            "media_files": media_files,
        }
        (staging / "manifest.json").write_text(json.dumps(manifest, indent=2) + "\n", encoding="utf-8")

        counter = 0
        while True:
            name = f"{BACKUP_PREFIX}{stamp}" if counter == 0 else f"{BACKUP_PREFIX}{stamp}-{counter}"
            candidate = backup_dir / name
            if candidate.exists():
                counter += 1
                continue
            try:
                staging.rename(candidate)
                final_path = candidate
                break
            except OSError:
                if not candidate.exists():
                    raise
                counter += 1
    except Exception:
        if staging.exists():
            shutil.rmtree(staging, ignore_errors=True)
        raise

    if keep > 0:
        matched: list[tuple[tuple[str, int], Path]] = []
        for p in backup_dir.iterdir():
            if not p.is_dir():
                continue
            key = _backup_sort_key(p)
            if key is not None:
                matched.append((key, p))
        matched.sort(key=lambda item: item[0])
        for _, old in matched[:-keep]:
            shutil.rmtree(old, ignore_errors=True)

    return final_path


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="Back up InstaBot data safely (SQLite online backup).")
    default_data = Path(os.getenv("DATA_DIR", "./data")).resolve()
    parser.add_argument(
        "--data-dir",
        type=Path,
        default=default_data,
        help="Path to InstaBot DATA_DIR (default: $DATA_DIR or ./data).",
    )
    parser.add_argument(
        "--backup-dir",
        type=Path,
        default=None,
        help="Destination directory for backups (default: <data-dir>/../backups).",
    )
    parser.add_argument(
        "--include-media",
        action="store_true",
        help="Also copy uploaded media files from <data-dir>/media.",
    )
    parser.add_argument(
        "--keep",
        type=int,
        default=0,
        help="Keep only the newest N backups (0 keeps all).",
    )
    args = parser.parse_args(argv)
    backup_dir = args.backup_dir if args.backup_dir is not None else args.data_dir.resolve().parent / "backups"

    try:
        dest = create_backup(
            args.data_dir,
            backup_dir,
            include_media=args.include_media,
            keep=args.keep,
        )
    except Exception as exc:
        print(f"Backup failed: {exc}", file=sys.stderr)
        return 1

    print(f"Backup created: {dest}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
