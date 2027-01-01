"""PostgreSQL connections and small parameterized-query helpers."""
from urllib.parse import unquote, urlparse

import pg8000.dbapi
from flask import current_app, g, has_request_context, request


def connect(database_url):
    url = urlparse(database_url)
    if url.scheme not in {"postgres", "postgresql"}:
        raise ValueError("DATABASE_URL 必须使用 PostgreSQL")
    return pg8000.dbapi.connect(
        user=unquote(url.username or ""), password=unquote(url.password or ""),
        host=url.hostname or "127.0.0.1", port=url.port or 5432,
        database=unquote(url.path.lstrip("/")), timeout=15,
    )


def get_db():
    if "db" not in g:
        g.db = connect(current_app.config["DATABASE_URL"])
        if has_request_context() and request.method in {"GET", "HEAD"}:
            cursor = g.db.cursor()
            try:
                cursor.execute("SET TRANSACTION ISOLATION LEVEL REPEATABLE READ, READ ONLY")
            finally:
                cursor.close()
    return g.db


def query(sql, params=(), one=False):
    cursor = get_db().cursor()
    try:
        cursor.execute(sql, params)
        if cursor.description is None:
            return None
        names = [item[0] for item in cursor.description]
        rows = [dict(zip(names, row)) for row in cursor.fetchall()]
        return (rows[0] if rows else None) if one else rows
    finally:
        cursor.close()


def finish(error=None):
    connection = g.pop("db", None)
    if connection is not None:
        try:
            connection.rollback()
        finally:
            connection.close()
