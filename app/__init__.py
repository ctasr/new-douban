import json
import logging
import os
import secrets
from datetime import date, datetime
from decimal import Decimal
from pathlib import Path

from dotenv import load_dotenv
from flask import Flask, jsonify, render_template, request
from flask.json.provider import DefaultJSONProvider
from werkzeug.exceptions import HTTPException
import pg8000.dbapi


class JSONProvider(DefaultJSONProvider):
    @staticmethod
    def default(value):
        if isinstance(value, Decimal):
            return float(value)
        if isinstance(value, (date, datetime)):
            return value.isoformat()
        return DefaultJSONProvider.default(value)


def create_app(config=None):
    load_dotenv(Path(__file__).resolve().parent.parent / ".env")
    app = Flask(__name__, template_folder="../templates", static_folder="../static")
    app.json = JSONProvider(app)
    app.config.update(
        DATABASE_URL=os.environ.get("DATABASE_URL", "postgresql://douban:change_me@127.0.0.1:5432/douban"),
        SECRET_KEY=os.environ.get("SECRET_KEY") or secrets.token_hex(32),
        MAX_CONTENT_LENGTH=64 * 1024,
        SESSION_COOKIE_HTTPONLY=True,
        SESSION_COOKIE_SAMESITE="Lax",
        SESSION_COOKIE_SECURE=os.environ.get("COOKIE_SECURE", "0") == "1",
    )
    if config:
        app.config.update(config)
    from . import db
    from .api import api, ApiError
    app.register_blueprint(api)
    app.teardown_appcontext(db.finish)

    @app.get("/")
    def index():
        return render_template("index.html")

    @app.errorhandler(ApiError)
    def api_error(error):
        return jsonify(ok=False, error={"code": error.code, "message": error.message, "fields": error.fields}), error.status

    @app.errorhandler(pg8000.dbapi.DatabaseError)
    def integrity_error(error):
        # Teardown rolls back open transactions, including failed writes.
        details = error.args[0] if error.args and isinstance(error.args[0], dict) else {}
        if details.get("C") == "23505":
            return jsonify(ok=False, error={"code": "duplicate", "message": "该记录已存在，请刷新后再试。", "fields": {}}), 409
        if details.get("C") == "23503":
            return jsonify(ok=False, error={"code": "related_record_missing", "message": "相关记录已不存在，请刷新后再试。", "fields": {}}), 409
        if details.get("C") in {"23502", "23514", "22001", "22003", "22P02"}:
            return jsonify(ok=False, error={"code": "invalid_data", "message": "数据不符合约束，请检查输入。", "fields": {}}), 400
        app.logger.exception("Database request failed")
        return jsonify(ok=False, error={"code": "database_error", "message": "数据库暂时不可用，请稍后重试。", "fields": {}}), 500

    @app.errorhandler(HTTPException)
    def http_error(error):
        messages = {400: "请求格式不正确。", 404: "页面或接口不存在。", 405: "不支持此请求方式。", 413: "提交内容过大。"}
        return jsonify(ok=False, error={"code": f"http_{error.code}", "message": messages.get(error.code, "请求无法完成。"), "fields": {}}), error.code

    @app.errorhandler(Exception)
    def unexpected_error(error):
        app.logger.exception("Request failed")
        return jsonify(ok=False, error={"code": "server_error", "message": "服务暂时不可用，请稍后重试。", "fields": {}}), 500

    @app.after_request
    def response_headers(response):
        response.headers["X-Content-Type-Options"] = "nosniff"
        response.headers["X-Frame-Options"] = "DENY"
        response.headers["Referrer-Policy"] = "strict-origin-when-cross-origin"
        if request.path.startswith("/api/"):
            response.headers["Cache-Control"] = "no-store"
        return response

    return app
