"""Validate and normalize the crawler's collected records without network access."""

from __future__ import annotations

import argparse
from datetime import datetime
from decimal import Decimal, InvalidOperation
import json
from pathlib import Path
import re
import unicodedata
from urllib.parse import parse_qsl, unquote, urlparse


SOURCE_HOSTS = {"book": "book.douban.com", "movie": "movie.douban.com", "music": "music.douban.com"}
CREATOR_FIELDS = {"book": "author", "movie": "director", "music": "performer"}


def clean_text(value, field):
    if not isinstance(value, str):
        raise ValueError(f"{field} 必须是字符串")
    if "\x00" in value:
        raise ValueError(f"{field} 不能包含 NUL 字符")
    try:
        value.encode("utf-8")
    except UnicodeEncodeError as exc:
        raise ValueError(f"{field} 包含无效的 Unicode 字符") from exc
    value = unicodedata.normalize("NFC", value)
    return re.sub(r"\s+", " ", value).strip()


def aware_timestamp(value, field):
    if not isinstance(value, str):
        raise ValueError(f"{field} 必须是带时区的 ISO 时间")
    # fromisoformat 允许任意单字符分隔日期和时间，包括 NUL 和未配对的代理字符。
    if not re.fullmatch(r"[0-9W-]+[T ][0-9:.,+-]+Z?", value):
        raise ValueError(f"{field} 时间格式无效")
    try:
        parsed = datetime.fromisoformat(value)
    except ValueError as exc:
        raise ValueError(f"{field} 时间格式无效") from exc
    if parsed.tzinfo is None:
        raise ValueError(f"{field} 必须包含时区")
    # fromisoformat 会将 +08:60 进位为 +09:00，先核对原文中的偏移分钟和秒。
    offset = re.search(r"[+-][0-9]{2}:?([0-9]{2})(?::?([0-9]{2}))?(?:[.,][0-9]+)?$", value)
    if offset and any(int(part) >= 60 for part in offset.groups(default="0")):
        raise ValueError(f"{field} 时区偏移无效")
    return value


def source_url(value, field, kind):
    value = clean_text(value, field)
    parsed = urlparse(value)
    if parsed.scheme != "https" or parsed.netloc != SOURCE_HOSTS[kind]:
        raise ValueError(f"{field} 不是该品类的豆瓣 HTTPS 来源地址")
    return value


def is_book_tag_url(value, name):
    # 先划分网址各部分，只对标签名解码，避免编码后的 / 或 ? 改变地址结构。
    parsed = urlparse(value)
    return (parsed.scheme == "https" and parsed.netloc == SOURCE_HOSTS["book"]
            and parsed.path.startswith("/tag/") and not parsed.params
            and unquote(parsed.path[5:], errors="strict") == name
            and parsed.query == "type=T" and not parsed.fragment)


def is_movie_search_url(value, title):
    parsed = urlparse(value)
    pairs = parse_qsl(parsed.query, keep_blank_values=True)
    return (parsed.scheme == "https" and parsed.netloc == "search.douban.com"
            and parsed.path == "/movie/subject_search" and not parsed.params and not parsed.fragment
            and len(pairs) == 1 and pairs[0][0] == "search_text"
            and clean_text(pairs[0][1], "search_text") == title)


def normalize(payload):
    try:
        return _normalize(payload)
    except (KeyError, TypeError, AttributeError) as exc:
        raise ValueError(f"采集数据缺少字段或字段结构不正确：{exc}") from exc


def _normalize(payload):
    if not isinstance(payload, dict) or type(payload.get("schema_version")) is not int or payload.get("schema_version") != 1 or not isinstance(payload.get("works"), list):
        raise ValueError("需要 schema_version=1 且 works 是数组")
    aware_timestamp(payload["collected_at"], "collected_at")
    result = []
    seen = set()
    comment_ids = set()
    for index, raw in enumerate(payload["works"], 1):
        kind = raw.get("kind", "book")
        if not isinstance(kind, str) or kind not in SOURCE_HOSTS:
            raise ValueError(f"第{index}条作品品类无效，支持 book、movie 和 music")
        book_id = str(raw["douban_id"])
        key = (kind, book_id)
        if not re.fullmatch(r"[1-9][0-9]{0,31}", book_id) or key in seen:
            raise ValueError(f"第{index}条豆瓣ID无效或重复")
        seen.add(key)
        work = {"douban_id": book_id, "kind": kind}
        creator_field = CREATOR_FIELDS[kind]
        detail_url = f"https://{SOURCE_HOSTS[kind]}/subject/{book_id}/"
        for field in ("title", creator_field, "summary"):
            work[field] = clean_text(raw[field], field)
            if not work[field]:
                raise ValueError(f"作品{book_id}缺少{field}")
        if len(work["title"]) > 200 or len(work[creator_field]) > 300:
            raise ValueError(f"作品{book_id}名称或创作者过长")
        year = raw["year"]
        if isinstance(year, bool) or not isinstance(year, int) or not 1 <= year <= 2200:
            raise ValueError(f"作品{book_id}年份无效")
        work["year"] = year
        tags = raw["tags"]
        if not isinstance(tags, list):
            raise ValueError(f"作品{book_id}标签必须是数组")
        sources = raw.get("tag_sources")
        if not isinstance(sources, list) or len(sources) != len(tags):
            raise ValueError(f"作品{book_id}标签与来源数量不一致")
        pairs = {}
        for name, url in zip(tags, sources):
            name, url = clean_text(name, "tag"), clean_text(url, "tag_sources")
            matches = (is_book_tag_url(url, name) if kind == "book" else
                       url == detail_url or (kind == "movie" and is_movie_search_url(url, work["title"])))
            if not name or not matches:
                raise ValueError(f"作品{book_id}标签与来源不对应")
            pairs[name] = url
        work["tags"] = list(pairs)
        if not work["tags"]:
            raise ValueError(f"作品{book_id}需包含至少一个实际采集标签")
        if any(len(tag) > 60 for tag in work["tags"]):
            raise ValueError(f"作品{book_id}标签过长")
        work["tag_sources"] = list(pairs.values())
        work["source_url"] = source_url(raw["source_url"], "source_url", kind)
        if work["source_url"] != detail_url:
            raise ValueError(f"作品{book_id}与来源地址不对应")
        score = raw["source_rating"]
        if isinstance(score, bool) or not isinstance(score, (int, float)) or not 0 <= score <= 10:
            raise ValueError(f"作品{book_id}来源评分无效")
        try:
            decimal_score = Decimal(str(score))
            if not decimal_score.is_finite() or decimal_score != decimal_score.quantize(Decimal("0.1")):
                raise ValueError(f"作品{book_id}来源评分最多保留一位小数")
        except InvalidOperation as exc:
            raise ValueError(f"作品{book_id}来源评分无效") from exc
        work["source_rating"] = score
        count = raw["source_rating_count"]
        if isinstance(count, bool) or not isinstance(count, int) or not 0 <= count <= 2147483647:
            raise ValueError(f"作品{book_id}来源评分人数无效")
        work["source_rating_count"] = count
        work["collected_at"] = aware_timestamp(raw["collected_at"], "work.collected_at")
        comments = []
        if not isinstance(raw["comments"], list):
            raise ValueError(f"作品{book_id}短评必须是数组")
        for raw_comment in raw["comments"]:
            comment_id = str(raw_comment["source_id"])
            comment_key = (kind, comment_id)
            if not re.fullmatch(r"[1-9][0-9]{0,99}", comment_id) or comment_key in comment_ids:
                raise ValueError(f"作品{book_id}短评ID无效或重复")
            comment_url = source_url(raw_comment["source_url"], "comment.source_url", kind)
            expected_comments = (
                {f"https://book.douban.com/comment/{comment_id}/"}
                if kind == "book"
                else {detail_url, detail_url + "comments"}
            )
            if kind == "movie":
                expected_comments.add(f"https://movie.douban.com/comment/{comment_id}/")
            if comment_url not in expected_comments:
                raise ValueError(f"短评{comment_id}与来源地址不对应")
            comment_ids.add(comment_key)
            body = clean_text(raw_comment["body"], "comment.body")
            author = clean_text(raw_comment["author"], "comment.author")
            if not body or not author:
                raise ValueError(f"作品{book_id}的短评缺少正文或作者")
            if len(author) > 200:
                raise ValueError(f"作品{book_id}的短评作者过长")
            rating = raw_comment.get("rating")
            if rating is not None and (isinstance(rating, bool) or not isinstance(rating, int) or not 1 <= rating <= 5):
                raise ValueError(f"作品{book_id}短评星级无效")
            published = raw_comment.get("published_at")
            if published is not None:
                aware_timestamp(published, "comment.published_at")
            comments.append({"source_id": comment_id, "author": author, "body": body, "rating": rating,
                             "published_at": published, "source_url": comment_url})
        if not comments:
            raise ValueError(f"作品{book_id}缺少豆瓣短评")
        work["comments"] = comments
        result.append(work)
    if not result:
        raise ValueError("没有可用作品，不写入空示例数据")
    return {"schema_version": 1, "collected_at": payload["collected_at"], "works": result}


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--input", type=Path, default=Path("tmp/douban-raw/records.json"))
    parser.add_argument("--output", type=Path, default=Path("tmp/douban-raw/works.json"))
    args = parser.parse_args()
    payload = normalize(json.loads(args.input.read_text(encoding="utf-8-sig")))
    args.output.parent.mkdir(parents=True, exist_ok=True)
    args.output.write_text(json.dumps(payload, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
    print(f"已校验并清洗 {len(payload['works'])} 部作品，共 {sum(len(w['comments']) for w in payload['works'])} 条豆瓣短评。")


if __name__ == "__main__":
    main()
