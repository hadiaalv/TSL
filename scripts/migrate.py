from pathlib import Path
import shutil
import sys
from datetime import datetime

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))

from app import db
from app.config import settings


def main() -> None:
    db_path = settings.db_path
    db_path.parent.mkdir(parents=True, exist_ok=True)
    if db_path.exists():
        stamp = datetime.now().strftime("%Y%m%dT%H%M%SZ")
        backup = db_path.parent / "backups" / f"cos-before-feature-migration-{stamp}.db"
        backup.parent.mkdir(parents=True, exist_ok=True)
        shutil.copy2(db_path, backup)
        print(f"Backup created: {backup}")
    db.init_db()
    print(f"Migration complete: {db_path}")


if __name__ == "__main__":
    main()
