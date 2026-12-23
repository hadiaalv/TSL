from contextlib import closing
from pathlib import Path
import sqlite3
import sys
from datetime import datetime

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))

from app import db
from app.config import settings


def create_database_backup(source_path: Path, backup_path: Path) -> None:
    backup_path.parent.mkdir(parents=True, exist_ok=True)
    with closing(sqlite3.connect(source_path)) as source:
        with closing(sqlite3.connect(backup_path)) as destination:
            source.backup(destination)
    with closing(sqlite3.connect(backup_path)) as backup:
        integrity = backup.execute("PRAGMA integrity_check").fetchone()[0]
    if integrity != "ok":
        raise RuntimeError(f"Database backup integrity check failed: {integrity}")


def main() -> None:
    db_path = settings.db_path
    db_path.parent.mkdir(parents=True, exist_ok=True)
    if db_path.exists():
        stamp = datetime.now().strftime("%Y%m%dT%H%M%SZ")
        backup = db_path.parent / "backups" / f"cos-before-feature-migration-{stamp}.db"
        create_database_backup(db_path, backup)
        print(f"Backup created: {backup}")
    db.init_db()
    print(f"Migration complete: {db_path}")


if __name__ == "__main__":
    main()
