"""Create project tables in the already-created PostgreSQL database."""
import os
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))
from dotenv import load_dotenv
from app.db import connect


def initialize(database_url):
    connection = connect(database_url)
    try:
        cursor = connection.cursor()
        cursor.execute((ROOT / "schema.sql").read_text(encoding="utf-8"))
        connection.commit()
        cursor.close()
    except Exception:
        connection.rollback()
        raise
    finally:
        connection.close()


if __name__ == "__main__":
    load_dotenv(ROOT / ".env")
    if not os.environ.get("DATABASE_URL"):
        raise SystemExit("请先在 .env 中配置 DATABASE_URL。")
    initialize(os.environ["DATABASE_URL"])
    print("数据库表和索引已就绪。")
