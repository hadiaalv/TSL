"""Back up the active SQLite database, then remove all task records."""

from __future__ import annotations

import argparse
import sqlite3
import sys
from datetime import datetime, timezone
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))

from app import db
from app.config import settings


def create_database_backup(db_path: Path) -> Path:
    stamp = datetime.now(timezone.utc).strftime("%Y%m%dT%H%M%SZ")
    backup_path = db_path.parent / "backups" / f"cos-before-task-purge-{stamp}.db"
    backup_path.parent.mkdir(parents=True, exist_ok=True)
    with sqlite3.connect(db_path) as source, sqlite3.connect(backup_path) as backup:
        source.backup(backup)
        integrity = backup.execute("PRAGMA integrity_check").fetchone()
        if not integrity or integrity[0] != "ok":
            backup_path.unlink(missing_ok=True)
            raise RuntimeError("The database backup failed its integrity check.")
    return backup_path


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument(
        "--confirm-delete-all-tasks",
        action="store_true",
        help="Create a database backup, then permanently delete all task records.",
    )
    args = parser.parse_args()
    db_path = settings.db_path
    if not db_path.is_file():
        raise SystemExit(f"Database not found: {db_path}")

    with db.connect() as conn:
        task_count = int(conn.execute("SELECT COUNT(*) FROM tasks").fetchone()[0])
    print(f"Tasks currently in database: {task_count}")
    if not args.confirm_delete_all_tasks:
        raise SystemExit(
            "No data changed. Re-run with --confirm-delete-all-tasks to proceed."
        )
    if not task_count:
        print("No task records to remove.")
        return

    backup_path = create_database_backup(db_path)
    print(f"Verified backup created: {backup_path}")
    deleted = db.delete_all_tasks()
    with db.connect() as conn:
        remaining = int(conn.execute("SELECT COUNT(*) FROM tasks").fetchone()[0])
    if remaining:
        raise RuntimeError(
            f"Task purge incomplete: {remaining} task records remain."
        )
    print(f"Deleted {deleted} task records. Database: {db_path}")


if __name__ == "__main__":
    main()
