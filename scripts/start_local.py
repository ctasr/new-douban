"""检查本地数据库连接并启动网页，支持可选的本地 PostgreSQL 启动配置。"""
import argparse
import os
from pathlib import Path
import shlex
import subprocess
import sys
from urllib.parse import urlparse

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))
from dotenv import load_dotenv
from app import create_app
from app.db import connect
from pg8000.dbapi import DatabaseError, InterfaceError


TABLES = ("users", "works", "tags", "work_tags", "reviews", "work_statuses",
          "lists", "list_items", "review_likes", "follows", "source_comments")


def inspect_catalog(cursor):
    """Check the actual search path, without creating objects or importing data."""
    cursor.execute("""SELECT name FROM unnest(%s::text[]) AS expected(name)
                      WHERE to_regclass(name) IS NULL ORDER BY name""", (list(TABLES),))
    missing = [row[0] for row in cursor.fetchall()]
    if missing:
        raise RuntimeError("缺少项目表 " + "、".join(missing) +
                           "。请确认网站数据库，先执行 scripts/init_db.py，再执行 scripts/import_data.py。")
    cursor.execute("""SELECT count(*) FROM pg_attribute
                      WHERE attrelid IN ('works'::regclass, 'source_comments'::regclass)
                        AND attname='kind' AND NOT attisdropped""")
    if cursor.fetchone()[0] != 2:
        raise RuntimeError("作品表或豆瓣短评表缺少品类字段。请核对 DATABASE_URL，再执行 scripts/init_db.py 更新表结构。")
    cursor.execute("""SELECT count(*),
                       count(*) FILTER (WHERE
                         NOT EXISTS (SELECT 1 FROM work_tags t WHERE t.work_id=w.id)
                         OR NOT EXISTS (SELECT 1 FROM source_comments c WHERE c.work_id=w.id))
                       FROM works w""")
    total, incomplete = cursor.fetchone()
    if not total:
        raise RuntimeError("项目表已建好，尚无作品。请执行 scripts/import_data.py 导入示例数据。")
    if incomplete:
        raise RuntimeError(f"有 {incomplete} 部作品缺少标签或豆瓣短评，请核对网站数据库和导入数据。")
    return total


def probe(url):
    connection = connect(url)
    try:
        cursor = connection.cursor()
        cursor.execute("SET TRANSACTION ISOLATION LEVEL REPEATABLE READ, READ ONLY")
        cursor.execute("SELECT current_database(),current_setting('server_version')")
        database, version = cursor.fetchone()
        total = inspect_catalog(cursor)
        cursor.close()
        return database, version, total
    finally:
        connection.close()


def ensure_database(url):
    try:
        return probe(url)
    except InterfaceError:
        ctl, data = os.environ.get("LOCAL_PG_CTL"), os.environ.get("LOCAL_PG_DATA")
        parsed = urlparse(url)
        if not ctl or not data or parsed.hostname not in {"127.0.0.1", "localhost", "::1"}:
            raise RuntimeError("无法连接数据库，请先启动 PostgreSQL，并检查 .env 的连接配置。") from None
        distro = os.environ.get("LOCAL_PG_WSL_DISTRO")
        prefix = ["wsl", "-d", distro, "--"] if os.name == "nt" and distro else []
        log = os.environ.get("LOCAL_PG_LOG", str(Path(data).parent / "server.log"))
        options = f"-p {parsed.port or 5432} -h 127.0.0.1"
        if os.environ.get("LOCAL_PG_SOCKET"):
            options += " -k " + shlex.quote(os.environ["LOCAL_PG_SOCKET"])
        result = subprocess.run(prefix + [ctl, "-D", data, "-l", log, "-o", options, "-w", "start"],
                                stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL, timeout=45,
                                creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0))
        if result.returncode:
            raise RuntimeError("本地数据库启动失败，请查看 PostgreSQL 日志。")
        return probe(url)


def main(app=None):
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--check", action="store_true", help="检查数据库连接、项目表和作品数据，不启动网页服务")
    args = parser.parse_args()
    load_dotenv(ROOT / ".env")
    if not os.environ.get("DATABASE_URL"):
        raise SystemExit("请先按 README 配置 .env。")
    try:
        database, version, total = ensure_database(os.environ["DATABASE_URL"])
        port = int(os.environ.get("PORT", "5002"))
        if not 1 <= port <= 65535:
            raise ValueError
    except ValueError:
        raise SystemExit("请检查 .env 中的 DATABASE_URL 和 PORT，端口须为 1～65535 的整数。") from None
    except DatabaseError as error:
        info = error.args[0] if error.args and isinstance(error.args[0], dict) else {}
        message = {
            "28P01": "数据库登录失败，请核对 DATABASE_URL 中的用户名和密码。",
            "3D000": "网站数据库不存在，请先按 README 建库并核对 DATABASE_URL。",
            "42501": "当前角色没有访问项目数据的权限，请核对数据库角色和表的所有者。",
            "42703": "表结构与项目不一致，请核对网站数据库和 schema.sql。",
        }.get(info.get("C"), "数据库检查失败，请核对网站数据库、表结构及访问权限。")
        raise SystemExit(message) from None
    except InterfaceError:
        raise SystemExit("未能连接 PostgreSQL，请检查数据库服务与连接地址。") from None
    except (RuntimeError, subprocess.TimeoutExpired, OSError) as error:
        raise SystemExit(str(error)) from None
    print(f"数据库已就绪：{database}，PostgreSQL {version}，{len(TABLES)} 张项目表，{total} 部作品。", flush=True)
    if args.check:
        return
    host = os.environ.get("HOST", "127.0.0.1")
    print(f"打开 http://{host}:{port}，按 Ctrl+C 停止网页服务。", flush=True)
    (app or create_app()).run(host=host, port=port, debug=False)


if __name__ == "__main__":
    main()
