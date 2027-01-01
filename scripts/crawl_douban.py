"""Collect a small public Douban sample using regular HTTP requests."""

from __future__ import annotations

import argparse
from datetime import datetime, timezone, timedelta
import hashlib
import json
from pathlib import Path
import re
import time
from urllib.parse import parse_qs, quote, unquote, urljoin, urlsplit

import requests
from bs4 import BeautifulSoup

if __package__:
    from .clean_data import normalize
else:
    from clean_data import normalize


ZONE = timezone(timedelta(hours=8))
DEFAULT_TAGS = ["小说", "中国文学", "外国文学", "经典", "科幻", "推理", "历史", "社会学", "哲学", "散文"]


def stamp():
    return datetime.now(ZONE).isoformat(timespec="seconds")


def text(node):
    return node.get_text(" ", strip=True) if node else ""


def matches_movie_title(names, title):
    if names == title:
        return True
    # 搜索页会在中文片名后附外文名。仅有空格、数字或中文续名不足以判定匹配。
    han = r"[\u3400-\u4dbf\u4e00-\u9fff]"
    if not names.startswith(title + " ") or not re.search(han, title):
        return False
    alternate = names[len(title):].strip()
    # 搜索结果也可能在续集编号之后附上外文名，如“片名 2 Film II”。
    if re.match(r"[0-9]+(?:\s|[:：-]|$)", alternate):
        return False
    if re.search(han, alternate):
        # 日文附名可同时包含汉字和假名。
        return bool(re.search(r"[\u3041-\u3096\u30a1-\u30fa]", alternate))
    return any(char.isalpha() for char in alternate)


def info_field(page, *labels):
    """Read values that follow Douban's labelled rows in the detail panel."""
    for label in page.select("#info span.pl"):
        label_text = " ".join(n.strip() for n in label.find_all(string=True, recursive=False) if n.strip())
        split = re.fullmatch(r"([^:：]+)[:：]\s*(.*)", label_text)
        if not split or split[1].strip() not in labels:
            continue
        fragments = []
        if split[2]:
            fragments.append(split[2])
        fragments.extend(text(link) for link in label.find_all("a") if text(link))
        for sibling in label.next_siblings:
            name = getattr(sibling, "name", None)
            if name == "br" or (name == "span" and "pl" in sibling.get("class", [])):
                break
            value = text(sibling) if name else str(sibling).strip()
            if value.strip(" :：/"):
                fragments.append(value.strip(" :：/"))
        if fragments:
            return " / ".join(fragments)
    return ""


class Collector:
    def __init__(self, raw_dir: Path, delay: float):
        self.raw_dir = raw_dir
        self.raw_dir.mkdir(parents=True, exist_ok=True)
        self.delay = max(1.0, delay)
        self.last_request = 0.0
        self.session = requests.Session()
        self.session.headers.update({"User-Agent": "Mozilla/5.0", "Accept-Language": "zh-CN,zh;q=0.9"})
        self.pages = []
        self.errors = []

    def get(self, url, key):
        remaining = self.delay - (time.monotonic() - self.last_request)
        if remaining > 0:
            time.sleep(remaining)
        self.last_request = time.monotonic()
        response = self.session.get(url, timeout=(10, 30))
        response.raise_for_status()
        requested, final = urlsplit(url), urlsplit(response.url)
        if final.scheme != "https" or final.hostname != requested.hostname:
            raise ValueError("跳转后不再是原站的 HTTPS 页面。")
        if unquote(requested.path.rstrip("/")) != unquote(final.path.rstrip("/")):
            raise ValueError("跳转后标签、作品编号或页面类型不符，已停止读取该页。")
        before = parse_qs(requested.query, keep_blank_values=True)
        after = parse_qs(final.query, keep_blank_values=True)
        if any(before.get(k) != after.get(k) for k in ("search_text", "type", "start")):
            raise ValueError("跳转后搜索词、分类或分页条件不符，已停止读取该页。")
        response.encoding = "utf-8"
        body = response.content
        (self.raw_dir / f"{key}.html").write_bytes(body)
        record = {"url": url, "retrieved_at": stamp(), "sha256": hashlib.sha256(body).hexdigest()}
        if response.url != url:
            record["final_url"] = response.url
        self.pages.append(record)
        soup = BeautifulSoup(response.text, "html.parser")
        if "载入中" in text(soup) and len(body) < 10000:
            raise ValueError("页面仅返回载入提示，未获取作品数据")
        return soup

    def candidates(self, tags):
        candidates = {}
        for index, tag in enumerate(tags):
            url = f"https://book.douban.com/tag/{quote(tag)}?type=T"
            soup = self.get(url, f"tag-{index:02d}")
            items = soup.select(".subject-item h2 a")
            if not items:
                raise ValueError(f"标签页未返回图书列表：{tag}")
            for link in items:
                match = re.search(r"/subject/([1-9][0-9]{0,31})/", link.get("href", ""))
                if not match:
                    continue
                book_id = match.group(1)
                item = candidates.setdefault(book_id, {"douban_id": book_id, "tags": [], "tag_sources": []})
                if tag not in item["tags"]:
                    item["tags"].append(tag)
                    item["tag_sources"].append(url)
            print(f"标签 {tag}：{len(items)} 个公开条目", flush=True)
        return candidates

    def book(self, candidate):
        book_id = candidate["douban_id"]
        url = f"https://book.douban.com/subject/{book_id}/"
        soup = self.get(url, f"book-{book_id}")
        title = text(soup.select_one("h1 span"))
        info = text(soup.select_one("#info"))
        structured = {}
        for block in soup.select('script[type="application/ld+json"]'):
            try:
                value = json.loads(block.get_text())
            except (ValueError, TypeError):
                continue
            if isinstance(value, dict) and value.get("@type") == "Book":
                structured = value
                break
        authors = structured.get("author", [])
        if isinstance(authors, dict):
            authors = [authors]
        author = " / ".join(a.get("name", "").strip() for a in authors if isinstance(a, dict) and a.get("name"))
        if not author:
            author_match = re.search(r"作者\s*:\s*(.+?)(?=出版社|出品方|译者|出版时间|出版年|ISBN|$)", info)
            author = author_match.group(1).strip() if author_match else ""
        year_match = re.search(r"(?:出版时间|出版年)\s*:\s*(\d{4})", info)
        intros = soup.select("#link-report .intro")
        summary = max((text(n) for n in intros), key=len, default="")
        score = text(soup.select_one("#interest_sectl .rating_num"))
        votes = text(soup.select_one('span[property="v:votes"]'))
        comments = []
        for item in soup.select(".comment-item"):
            body = text(item.select_one(".comment-content .full") or item.select_one(".comment-content .short"))
            when = item.select_one(".comment-info .comment-time")
            href = when.get("href", "") if when else ""
            comment_match = re.search(r"/comment/([1-9][0-9]{0,99})/", href)
            if not comment_match or not body:
                continue
            stars = item.select_one(".comment-info .user-stars")
            star_match = re.search(r"allstar([1-5])0", " ".join(stars.get("class", []))) if stars else None
            published = text(when)
            try:
                published = datetime.strptime(published, "%Y-%m-%d %H:%M:%S").replace(tzinfo=ZONE).isoformat()
            except ValueError:
                published = None
            comments.append({"source_id": comment_match.group(1), "author": text(item.select_one(".comment-info a")),
                             "body": body, "rating": int(star_match.group(1)) if star_match else None,
                             "published_at": published, "source_url": urljoin(url, href).split("?")[0]})
            if len(comments) == 2:
                break
        if not all([title, author, year_match, summary, score, votes, comments]):
            missing = [name for name, value in [("title", title), ("author", author), ("year", year_match),
                       ("summary", summary), ("source_rating", score), ("votes", votes), ("comments", comments)] if not value]
            raise ValueError(f"作品 {book_id} 缺少必要公开字段：{', '.join(missing)}")
        return {"douban_id": book_id, "kind": "book", "title": title, "year": int(year_match.group(1)),
                "author": author, "tags": candidate["tags"], "tag_sources": candidate["tag_sources"],
                "summary": summary, "source_url": url, "source_rating": float(score),
                "source_rating_count": int(votes), "collected_at": self.pages[-1]["retrieved_at"], "comments": comments}

    def movie(self, work_id):
        detail = f"https://movie.douban.com/subject/{work_id}/"
        page = self.get(detail, f"movie-{work_id}")
        collected_at = self.pages[-1]["retrieved_at"]
        title = text(page.select_one('[property="v:itemreviewed"]'))
        year = re.search(r"\d{4}", text(page.select_one("h1 .year")))
        director = " / ".join(text(n) for n in page.select('[rel="v:directedBy"]') if text(n))
        tags = list(dict.fromkeys(text(n) for n in page.select('[property="v:genre"]') if text(n)))
        summary = max((text(n) for n in page.select('[property="v:summary"], #link-report .all.hidden')), key=len, default="")
        score = text(page.select_one('[property="v:average"]'))
        votes = text(page.select_one('[property="v:votes"]'))
        if not all((title, year, director, tags, summary, score, votes)):
            raise ValueError(f"电影 {work_id} 的详情页缺少完整信息。")

        comments = self.media_comments(detail, "movie", work_id)
        return {"douban_id": work_id, "kind": "movie", "title": title, "year": int(year[0]),
                "director": director, "tags": tags, "tag_sources": [detail] * len(tags),
                "summary": summary, "source_url": detail, "source_rating": float(score),
                "source_rating_count": int(votes), "collected_at": collected_at, "comments": comments}

    def movie_search(self, evidence):
        """Join verified film comments to the official public search record."""
        work_id, title = str(evidence["douban_id"]), evidence["title"]
        if not re.fullmatch(r"[1-9][0-9]{0,31}", work_id) or not 1 <= len(title.strip()) <= 200:
            raise ValueError("电影的豆瓣编号或搜索名称无效。")
        detail = f"https://movie.douban.com/subject/{work_id}/"
        search = f"https://search.douban.com/movie/subject_search?search_text={quote(title)}"
        page = self.get(search, f"movie-search-{work_id}")
        payload = next(
            (node.string.split("window.__DATA__ = ", 1)[1].lstrip()
             for node in page.find_all("script") if node.string and "window.__DATA__ = " in node.string),
            "",
        )
        if not payload:
            raise ValueError("豆瓣电影搜索页没有返回公开条目数据。")
        found = json.JSONDecoder().raw_decode(payload)[0]
        row = next((item for item in found["items"]
                    if str(item.get("id")) == work_id and item.get("url") == detail), None)
        display = row["title"].replace("\u200e", "").strip() if row else ""
        year = re.search(r"\((\d{4})\)$", display)
        names = display[:year.start()].strip() if year else ""
        if not names or not matches_movie_title(names, title):
            raise ValueError(f"搜索结果与指定电影 {work_id} 不一致。")
        credits = row["abstract_2"].split(" / ")
        tags = evidence["tags"]
        if (not year or credits[0] != evidence["director"]
                or not set(tags).issubset(row["abstract"].split(" / "))
                or not row["rating"]["count"]):
            raise ValueError(f"电影 {work_id} 的年份、导演、类型或评分未通过核对。")
        return {"douban_id": work_id, "kind": "movie", "title": title, "year": int(year[1]),
                "director": credits[0], "tags": tags, "tag_sources": [search] * len(tags),
                "summary": evidence["summary"], "source_url": detail,
                "source_rating": row["rating"]["value"], "source_rating_count": row["rating"]["count"],
                "collected_at": self.pages[-1]["retrieved_at"], "comments": evidence["comments"]}

    def music(self, work_id):
        detail = f"https://music.douban.com/subject/{work_id}/"
        page = self.get(detail, f"music-{work_id}")
        collected_at = self.pages[-1]["retrieved_at"]
        title = text(page.select_one('[property="v:itemreviewed"]') or page.select_one("h1 span"))
        year = re.search(r"\d{4}", info_field(page, "发行时间", "发行日期"))
        performer = info_field(page, "表演者", "演唱者")
        genre = info_field(page, "流派") or info_field(page, "专辑类型")
        tags = list(dict.fromkeys(tag.strip() for tag in re.split(r"\s*/\s*", genre) if tag.strip()))
        summary = max((text(n) for n in page.select('[property="v:summary"], #link-report .all.hidden, #link-report .indent, #link-report .short')),
                      key=len, default="")
        if not summary:
            heading = page.find("h2", string=lambda value: bool(value and "简介" in value))
            summary = text(heading.find_next_sibling("div")) if heading else ""
        score = text(page.select_one('[property="v:average"]') or page.select_one(".rating_num"))
        votes = text(page.select_one('[property="v:votes"]'))
        if not all((title, year, performer, tags, score, votes)):
            raise ValueError(f"音乐 {work_id} 的详情页缺少完整信息。")
        if not summary:
            summary = f"《{title}》由{performer}表演，发行于 {year[0]} 年。豆瓣条目标注为{'、'.join(tags)}。"
            tracks = []
            for node in page.select(".track-list .track-items li[data-track-order]"):
                track = text(node).lstrip("• ").split(" - ", 1)[0].strip()
                if track and track not in tracks:
                    tracks.append(track)
                if len(tracks) == 2:
                    break
            if tracks:
                summary += "豆瓣曲目表列有" + "、".join(f"《{track}》" for track in tracks) + "。"

        comments = self.media_comments(detail, "music", work_id, detail_page=page)
        return {"douban_id": work_id, "kind": "music", "title": title, "year": int(year[0]),
                "performer": performer, "tags": tags, "tag_sources": [detail] * len(tags),
                "summary": summary, "source_url": detail, "source_rating": float(score),
                "source_rating_count": int(votes), "collected_at": collected_at, "comments": comments}

    def media_comments(self, detail, kind, work_id, detail_page=None):
        if detail_page and detail_page.select_one(".comment-item[data-cid] .short"):
            source, comment_page = detail, detail_page
        else:
            source = detail + "comments"
            comment_page = self.get(source, f"{kind}-comments-{work_id}")
        comments = []
        for item in comment_page.select(".comment-item[data-cid]"):
            comment_id = item["data-cid"]
            body = text(item.select_one(".short"))
            author = text(item.select_one(".comment-info a"))
            if not re.fullmatch(r"[1-9][0-9]{0,99}", comment_id) or not body or not author:
                continue
            star = item.select_one(".comment-info span.rating")
            match = re.search(r"allstar([1-5])0", " ".join(star.get("class", []))) if star else None
            time_node = item.select_one(".comment-time")
            time_value = (time_node.get("title") or text(time_node)) if time_node else ""
            try:
                published = datetime.strptime(time_value, "%Y-%m-%d %H:%M:%S").replace(tzinfo=ZONE).isoformat()
            except ValueError:
                published = None
            comments.append({"source_id": comment_id, "body": body, "author": author,
                             "rating": int(match.group(1)) if match else None,
                             "published_at": published, "source_url": source})
            if len(comments) == 2:
                break
        if not comments:
            raise ValueError(f"作品 {work_id} 的公开短评未成功采集。")
        return comments


def ordered_candidates(candidates, tags):
    """Prefer works found on multiple tag pages, then use single-tag works as backups."""
    ranked = sorted((c for c in candidates.values() if len(c["tags"]) >= 2),
                    key=lambda c: -len(c["tags"]))
    ordered = []
    selected = set()
    for tag in tags:
        choice = next((c for c in ranked if tag in c["tags"] and c["douban_id"] not in selected), None)
        if choice:
            ordered.append(choice)
            selected.add(choice["douban_id"])
    ordered.extend(c for c in ranked if c["douban_id"] not in selected)
    ordered.extend(c for c in candidates.values() if len(c["tags"]) == 1)
    return ordered


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--limit", type=int, default=12, help="完整作品条数，1 至 30")
    parser.add_argument("--delay", type=float, default=2.0, help="请求间隔秒数，最低 1 秒")
    parser.add_argument("--tags", nargs="+", default=DEFAULT_TAGS)
    category = parser.add_mutually_exclusive_group()
    category.add_argument("--movie-ids", nargs="+", help="采集指定的公开豆瓣电影条目编号")
    category.add_argument("--music-ids", nargs="+", help="采集指定的公开豆瓣音乐条目编号")
    category.add_argument("--movie-search-evidence", type=Path, help="按来源清单核对豆瓣电影搜索结果，并关联清单中的简介和评论")
    parser.add_argument("--output", type=Path)
    parser.add_argument("--raw-dir", type=Path)
    parser.add_argument("--manifest", type=Path)
    args = parser.parse_args()
    if not 1 <= args.limit <= 30:
        parser.error("--limit 必须在 1 至 30 之间")
    if args.movie_search_evidence:
        evidence = json.loads(args.movie_search_evidence.read_text(encoding="utf-8-sig"))["selections"]
        if not 1 <= len(evidence) <= 30:
            parser.error("一次须采集 1 至 30 部电影。")
        prefix = args.raw_dir or Path("tmp/douban-film-search")
        collector = Collector(prefix, args.delay)
        try:
            works = [collector.movie_search(item) for item in evidence]
            save(works, collector, args.output or prefix/"records.json", args.manifest or prefix/"sources.json",
                 "豆瓣电影公开搜索页与电影来源清单", "从公开搜索页读取年份、导演和评分，核对片名与类型。简介和评论取自输入清单。",
                 selections=evidence)
        except (requests.RequestException, ValueError, KeyError) as exc:
            raise SystemExit(f"电影公开来源未通过核对，保留现有文件。{exc}") from None
        return
    ids = args.movie_ids or args.music_ids
    if ids:
        ids = list(dict.fromkeys(ids))
        if len(ids) > 30 or any(not re.fullmatch(r"[1-9][0-9]{0,31}", item) for item in ids):
            parser.error("作品编号须为不含前导零的正整数，一次至多采集 30 部")
        label = "电影" if args.movie_ids else "音乐"
        prefix = args.raw_dir or Path("tmp/douban-movies" if args.movie_ids else "tmp/douban-music")
        collector = Collector(prefix, args.delay)
        parse = collector.movie if args.movie_ids else collector.music
        try:
            works = [parse(work_id) for work_id in ids]
        except (requests.RequestException, ValueError) as exc:
            raise SystemExit(f"未取得完整{label}数据，保留现有文件。{exc}") from None
        save(works, collector, args.output or prefix/"records.json", args.manifest or prefix/"sources.json",
             f"豆瓣{label}公开详情页及短评页", "标签取自详情页公开的类型或流派字段。")
        return
    prefix = args.raw_dir or Path("tmp/douban-raw")
    collector = Collector(prefix, args.delay)
    candidates = collector.candidates(args.tags)
    works = []
    for candidate in ordered_candidates(candidates, args.tags):
        try:
            work = collector.book(candidate)
            works.append(work)
            print(f"作品 {len(works)}/{args.limit}：{work['title']}，{len(work['comments'])} 条短评", flush=True)
        except (requests.RequestException, ValueError) as exc:
            collector.errors.append({"douban_id": candidate["douban_id"], "error": str(exc), "at": stamp()})
            print(f"未采入 {candidate['douban_id']}：{exc}", flush=True)
            # Stop rather than retrying other pages after a rate/access restriction.
            if isinstance(exc, requests.HTTPError) and exc.response is not None and exc.response.status_code in (403, 418, 429):
                print("服务端限制访问，停止采集。", flush=True)
                break
        if len(works) >= args.limit:
            break
    if len(works) < args.limit:
        raise SystemExit(f"只获取 {len(works)} 条完整作品，保留原有记录和来源清单。")
    save(works, collector, args.output or prefix/"records.json",
         args.manifest or prefix/"sources.json", "豆瓣读书公开标签页及作品详情页",
         "标签来自该版本作品所在的公开标签列表。")


def save(works, collector, output, manifest, source, tag_method, selections=None):
    if output.resolve() == manifest.resolve():
        raise SystemExit("作品数据和来源清单必须写入不同文件。")
    collected = stamp()
    dataset = normalize({"schema_version": 1, "collected_at": collected, "works": works})
    output.parent.mkdir(parents=True, exist_ok=True)
    output.write_text(json.dumps(dataset, ensure_ascii=False, indent=2), encoding="utf-8")
    manifest.parent.mkdir(parents=True, exist_ok=True)
    provenance = {"collected_at": collected, "source": source, "method": "普通 HTTP 请求。" + tag_method,
                  "work_count": len(works), "comment_count": sum(len(w["comments"]) for w in works),
                  "pages": collector.pages, "failures": collector.errors}
    if selections is not None:
        provenance["selections"] = selections
    manifest.write_text(json.dumps(provenance, ensure_ascii=False, indent=2), encoding="utf-8")
    print(f"已保存 {len(works)} 部作品到 {output}", flush=True)


if __name__ == "__main__":
    main()
