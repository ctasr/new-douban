"""Shared safeguards for tests which reset PostgreSQL tables."""
import os
import re
from urllib.parse import unquote, urlparse


def isolated_database():
    url = os.environ.get("TEST_DATABASE_URL", "")
    name = unquote(urlparse(url).path.lstrip("/"))
    running = unquote(urlparse(os.environ.get("DATABASE_URL", "")).path.lstrip("/"))
    if not running or name == running or not re.search(r"(?:^|[_-])test(?:$|[_-])", name, re.I):
        raise RuntimeError("请分别配置网站数据库和独立测试库，测试库名须包含独立的 test 段，例如 douban_test。")
    return url
