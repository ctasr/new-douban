"""Validate and import cleaned Douban data in one PostgreSQL transaction."""
import argparse
import json
import os
import sys
from datetime import datetime
from decimal import Decimal
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))
from dotenv import load_dotenv
from app.db import connect
from scripts.clean_data import CREATOR_FIELDS, normalize


def normalize_dataset(dataset):
    works = normalize(dataset)["works"]
    for item in works:
        item["creator"] = item[CREATOR_FIELDS[item["kind"]]]
        item["source_rating"] = Decimal(str(item["source_rating"]))
        item["collected_at"] = datetime.fromisoformat(item["collected_at"])
        for comment in item["comments"]:
            if comment["published_at"] is not None:
                comment["published_at"] = datetime.fromisoformat(comment["published_at"])
    return works


def import_dataset(database_url, dataset):
    works = normalize_dataset(dataset)
    connection = connect(database_url)
    totals = {"works": 0, "comments": 0}
    try:
        cursor = connection.cursor()
        for item in works:
            cursor.execute("""INSERT INTO works(kind,douban_id,title,year,creator,summary,source_url,source_rating,source_rating_count,collected_at)
               VALUES(%s,%s,%s,%s,%s,%s,%s,%s,%s,%s)
               ON CONFLICT(kind,douban_id) DO UPDATE SET title=EXCLUDED.title,year=EXCLUDED.year,creator=EXCLUDED.creator,
               summary=EXCLUDED.summary,source_url=EXCLUDED.source_url,source_rating=EXCLUDED.source_rating,
               source_rating_count=EXCLUDED.source_rating_count,collected_at=EXCLUDED.collected_at
               WHERE works.collected_at<=EXCLUDED.collected_at RETURNING id""",
               tuple(item[key] for key in ("kind", "douban_id", "title", "year", "creator", "summary", "source_url", "source_rating", "source_rating_count", "collected_at")))
            row = cursor.fetchone()
            if row is None:
                raise ValueError(f"作品{item['douban_id']}已有更晚的采集记录，已取消整批导入。")
            work_id = row[0]
            cursor.execute("DELETE FROM work_tags WHERE work_id=%s", (work_id,))
            for name in item["tags"]:
                cursor.execute("INSERT INTO tags(name) VALUES(%s) ON CONFLICT(name) DO UPDATE SET name=EXCLUDED.name RETURNING id", (name,))
                tag_id = cursor.fetchone()[0]
                cursor.execute("INSERT INTO work_tags(work_id,tag_id) VALUES(%s,%s) ON CONFLICT DO NOTHING", (work_id, tag_id))
            for comment in item["comments"]:
                cursor.execute("""INSERT INTO source_comments(work_id,kind,source_id,author,body,rating,published_at,source_url,collected_at)
                   VALUES(%s,%s,%s,%s,%s,%s,%s,%s,%s) ON CONFLICT(kind,source_id) DO UPDATE SET
                   author=EXCLUDED.author,body=EXCLUDED.body,rating=EXCLUDED.rating,published_at=EXCLUDED.published_at,
                   source_url=EXCLUDED.source_url,collected_at=EXCLUDED.collected_at
                   WHERE source_comments.work_id=EXCLUDED.work_id RETURNING id""",
                   (work_id, item["kind"], comment["source_id"], comment["author"], comment["body"], comment["rating"], comment["published_at"], comment["source_url"], item["collected_at"]))
                if cursor.fetchone() is None:
                    raise ValueError(f"短评{comment['source_id']}已属于同品类的其他作品，不能归入作品{item['douban_id']}")
                totals["comments"] += 1
            totals["works"] += 1
        connection.commit()
        cursor.close()
    except Exception:
        connection.rollback()
        raise
    finally:
        connection.close()
    return totals


def read_dataset(path):
    return json.loads(path.read_text(encoding="utf-8-sig"))


def read_default_dataset():
    datasets = [normalize(read_dataset(ROOT / "data" / filename))
                for filename in ("works.json", "music.json", "films.json")]
    collected_at = max(
        (dataset["collected_at"] for dataset in datasets),
        key=lambda value: datetime.fromisoformat(value.replace("Z", "+00:00"))
    )
    return {"schema_version": 1, "collected_at": collected_at,
            "works": [work for dataset in datasets for work in dataset["works"]]}


def main():
    load_dotenv(ROOT / ".env")
    parser = argparse.ArgumentParser(description="导入清洗后的豆瓣作品数据。")
    parser.add_argument("--input", type=Path, help="仅导入指定文件。省略时导入随附的图书、音乐和电影。")
    arguments = parser.parse_args()
    if not os.environ.get("DATABASE_URL"):
        raise SystemExit("请先配置 DATABASE_URL。")
    dataset = read_dataset(arguments.input) if arguments.input else read_default_dataset()
    totals = import_dataset(os.environ["DATABASE_URL"], dataset)
    print(f"导入完成：{totals['works']} 部作品、{totals['comments']} 条豆瓣短评。重复导入不增加重复记录。")


if __name__ == "__main__":
    main()
