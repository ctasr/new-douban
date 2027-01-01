"""Check public page parsing and redirects against synthetic responses."""

import json
from pathlib import Path
from tempfile import TemporaryDirectory
import unittest
from unittest.mock import Mock

from bs4 import BeautifulSoup
from scripts.clean_data import normalize
from scripts.crawl_douban import Collector


DETAIL = """
<h1><span property="v:itemreviewed">电影解析测试</span><span class="year">(2025)</span></h1>
<a rel="v:directedBy">导演甲</a><a rel="v:directedBy">导演乙</a>
<span property="v:genre">剧情</span><span property="v:genre">冒险</span>
<span property="v:summary">短简介。</span>
<strong property="v:average">8.1</strong><span property="v:votes">200</span>
"""
COMMENTS = """
<div class="comment-item" data-cid="100">
  <span class="comment-info">
    <a>测试用户</a><span class="rating allstar40"></span>
    <span class="comment-time" title="2025-02-02 03:04:05">2025-02-02</span>
  </span>
  <span class="short">短评测试文本。</span>
</div>
"""

MUSIC_DETAIL = """
<h1><span property="v:itemreviewed">专辑解析测试</span></h1>
<div id="info">
  <span class="pl">表演者:</span> <a>音乐人甲</a> / <a>音乐人乙</a><br>
  <span class="pl">专辑类型:</span> 录音室专辑<br>
  <span class="pl">流派:</span> 流行 / 爵士<br>
  <span class="pl">发行时间:</span> 2024-09-13<br>
</div>
<div id="link-report"><span class="short">这是专辑测试简介。</span></div>
<div class="track-list">
  <ul class="track-items">
    <li data-track-order="1.">• 片头曲 - 音乐人甲</li>
    <li data-track-order="2.">主题曲</li>
    <li data-track-order="3.">片尾曲</li>
  </ul>
</div>
<strong class="rating_num">8.3</strong><span property="v:votes">300</span>
"""


class MovieCollectionTests(unittest.TestCase):
    def test_public_field_contract(self):
        stamp = "2026-12-17T14:00:00+08:00"

        class FixtureCollector(Collector):
            def get(self, url, name):
                self.pages.append({"url": url, "retrieved_at": stamp})
                return BeautifulSoup(COMMENTS if name.startswith("movie-comments-") else DETAIL, "html.parser")

        with TemporaryDirectory() as directory:
            collector = FixtureCollector(Path(directory), 1)
            movie = collector.movie("123")
        clean = normalize({"schema_version": 1, "collected_at": stamp, "works": [movie]})
        work = clean["works"][0]
        self.assertEqual((work["kind"], work["year"], work["director"]), ("movie", 2025, "导演甲 / 导演乙"))
        self.assertEqual((work["douban_id"], work["title"], work["summary"]), ("123", "电影解析测试", "短简介。"))
        self.assertEqual(work["tags"], ["剧情", "冒险"])
        self.assertEqual([(c["source_id"], c["author"], c["body"]) for c in work["comments"]],
                         [("100", "测试用户", "短评测试文本。")])
        self.assertEqual((work["source_rating"], work["source_rating_count"]), (8.1, 200))
        self.assertEqual(work["comments"][0]["rating"], 4)
        self.assertEqual(work["comments"][0]["published_at"], "2025-02-02T03:04:05+08:00")

        class SearchCollector(Collector):
            result_id = 123
            result_url = "https://movie.douban.com/subject/123/"
            display_title = "电影解析测试 Film Test\u200e (2025)"

            def get(self, url, name):
                self.pages.append({"url": url, "retrieved_at": stamp})
                row = {"id": self.result_id, "url": self.result_url,
                       "title": self.display_title, "abstract_2": "导演甲 / 演员乙",
                       "abstract": "剧情 / 冒险", "rating": {"value": 8.1, "count": 200}}
                data = json.dumps({"items": [row]})
                return BeautifulSoup(f"<script>window.__DATA__ = {data}</script>", "html.parser")

        with TemporaryDirectory() as directory:
            search = SearchCollector(Path(directory), 1)
            evidence = dict(movie, director="导演甲")
            self.assertEqual(search.movie_search(evidence)["title"], "电影解析测试")
            with self.assertRaisesRegex(ValueError, "不一致"):
                search.movie_search(dict(evidence, title="电影解析"))
            for suffix in ("第二部", "2", "2 Film Test II"):
                search.display_title = f"电影解析测试 {suffix} (2025)"
                with self.subTest(suffix=suffix), self.assertRaisesRegex(ValueError, "不一致"):
                    search.movie_search(evidence)
            search.display_title = "电影解析测试 映画のテスト (2025)"
            self.assertEqual(search.movie_search(evidence)["title"], "电影解析测试")

            # 片名一致时仍须分别核对搜索结果中的编号和详情链接。
            for result_id, result_url in ((456, search.result_url), (123, "https://movie.douban.com/subject/456/")):
                search.result_id, search.result_url = result_id, result_url
                with self.subTest(result_id=result_id, result_url=result_url), self.assertRaisesRegex(ValueError, "不一致"):
                    search.movie_search(evidence)

    def test_music_field_contract_and_source_pairing(self):
        stamp = "2026-12-17T14:00:00+08:00"

        class FixtureCollector(Collector):
            def get(self, url, name):
                self.pages.append({"url": url, "retrieved_at": stamp})
                return BeautifulSoup(COMMENTS if name.startswith("music-comments-") else MUSIC_DETAIL, "html.parser")

        with TemporaryDirectory() as directory:
            collector = FixtureCollector(Path(directory), 1)
            music = collector.music("123")
        dataset = {"schema_version": 1, "collected_at": stamp, "works": [music]}
        work = normalize(dataset)["works"][0]
        self.assertEqual((work["kind"], work["year"], work["performer"]), ("music", 2024, "音乐人甲 / 音乐人乙"))
        self.assertEqual((work["douban_id"], work["title"]), ("123", "专辑解析测试"))
        self.assertEqual(work["tags"], ["流行", "爵士"])
        self.assertEqual((work["source_rating"], work["source_rating_count"]), (8.3, 300))
        self.assertEqual(work["summary"], "这是专辑测试简介。")
        self.assertEqual(work["comments"], [{
            "source_id": "100", "author": "测试用户", "body": "短评测试文本。", "rating": 4,
            "published_at": "2025-02-02T03:04:05+08:00",
            "source_url": "https://music.douban.com/subject/123/comments",
        }])
        detail_without_summary = MUSIC_DETAIL.replace(
            '<div id="link-report"><span class="short">这是专辑测试简介。</span></div>', ""
        )

        detail_without_summary = detail_without_summary.replace(
            '<span class="pl">流派:</span> 流行 / 爵士<br>', ""
        )

        class TracksOnlyCollector(FixtureCollector):
            def get(self, url, name):
                if name.startswith("music-comments-"):
                    return super().get(url, name)
                self.pages.append({"url": url, "retrieved_at": stamp})
                return BeautifulSoup(detail_without_summary, "html.parser")

        with TemporaryDirectory() as directory:
            tracks_only = TracksOnlyCollector(Path(directory), 1).music("123")
        self.assertEqual(tracks_only["tags"], ["录音室专辑"])
        self.assertEqual(tracks_only["summary"], "《专辑解析测试》由音乐人甲 / 音乐人乙表演，发行于 2024 年。"
                         "豆瓣条目标注为录音室专辑。豆瓣曲目表列有《片头曲》、《主题曲》。")
        music["comments"][0]["source_url"] = "https://movie.douban.com/subject/123/comments"
        with self.assertRaisesRegex(ValueError, "品类"):
            normalize(dataset)

    def test_redirects_preserve_source_identity(self):
        detail = "https://music.douban.com/subject/123/"
        with TemporaryDirectory() as directory:
            collector = Collector(Path(directory), 1)
            collector.session.get = Mock()
            response = collector.session.get.return_value
            response.text = MUSIC_DETAIL
            response.content = MUSIC_DETAIL.encode()
            for target in ("https://music.douban.com/subject/456/", detail + "comments"):
                collector.last_request = 0
                response.url = target
                with self.assertRaisesRegex(ValueError, "编号或页面类型"):
                    collector.get(detail, "mismatch")
            self.assertFalse(collector.pages)
            self.assertFalse((Path(directory) / "mismatch.html").exists())
            collector.last_request = 0
            response.url = detail.rstrip("/") + "?from=search"
            collector.get(detail, "same")
            self.assertEqual(collector.pages[0]["url"], detail)
            self.assertEqual(collector.pages[0]["final_url"], response.url)

            tag = "https://book.douban.com/tag/科幻?type=T"
            search = "https://search.douban.com/movie/subject_search?search_text=甲"
            cases = [(detail, detail.replace("https:", "http:")), (detail, detail.replace("music.", "movie.")),
                     (tag, tag.replace("科幻", "数学")), (tag, tag + "&start=20"), (tag, tag.replace("type=T", "type=S")),
                     (search, search.replace("甲", "乙")), (search, search + "&search_text=乙")]
            for requested, redirected in cases:
                collector.last_request = 0
                response.url = redirected
                with self.assertRaisesRegex(ValueError, "跳转后"):
                    collector.get(requested, "wrong-page")
            self.assertEqual(len(collector.pages), 1)
            self.assertFalse((Path(directory) / "wrong-page.html").exists())
            collector.last_request = 0
            response.url = "https://book.douban.com/tag/%E7%A7%91%E5%B9%BB?type=T&from=books"
            collector.get(tag, "same-tag")
            self.assertEqual(len(collector.pages), 2)
            self.assertEqual(collector.pages[-1]["url"], tag)
            self.assertEqual(collector.pages[-1]["final_url"], response.url)
            for key in ("same", "same-tag"):
                self.assertEqual((Path(directory) / f"{key}.html").read_bytes(), response.content)
