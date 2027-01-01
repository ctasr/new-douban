"""Exercise the actual PostgreSQL import transaction using the collected dataset."""

import copy
from datetime import datetime, timedelta
from concurrent.futures import ThreadPoolExecutor
from threading import Barrier
import json
import os
import secrets
from pathlib import Path
from urllib.parse import quote
from tempfile import TemporaryDirectory
import unittest
from tests import isolated_database

from dotenv import load_dotenv
import pg8000.dbapi
from werkzeug.security import generate_password_hash

from app import create_app
from app.db import connect
from scripts.import_data import import_dataset, read_dataset, read_default_dataset
from scripts.start_local import inspect_catalog, probe
from scripts.clean_data import normalize
from scripts.crawl_douban import ordered_candidates


ROOT = Path(__file__).resolve().parents[1]
load_dotenv(ROOT / ".env")


def film_fixture(book):
    """Synthetic entry for verifying the mixed catalog in an isolated database."""
    movie = copy.deepcopy(book)
    detail = f"https://movie.douban.com/subject/{movie['douban_id']}/"
    movie.update(kind="movie", title="电影回归测试条目", director="测试导演",
                 summary="仅用于隔离测试。", source_url=detail,
                 source_rating=8.1, source_rating_count=200, year=2025,
                 tags=["电影测试标签"], tag_sources=[detail])
    movie.pop("author")
    movie["comments"] = movie["comments"][:1]
    movie["comments"][0].update(source_url=detail + "comments", body="测试短评",
                                author="测试用户", published_at=None, rating=4)
    return movie


def music_fixture(book):
    """Synthetic album with an intentionally shared numeric source ID."""
    music = film_fixture(book)
    detail = f"https://music.douban.com/subject/{music['douban_id']}/"
    music.pop("director")
    music.update(kind="music", title="音乐回归测试专辑", performer="测试音乐人",
                 source_url=detail, tags=["音乐测试流派"], tag_sources=[detail])
    music["comments"][0].update(source_url=detail + "comments", body="音乐测试短评")
    return music


class ImportTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.url = isolated_database()
        cls.seed = json.loads((ROOT / "data" / "works.json").read_text(encoding="utf-8"))
        connection = connect(cls.url)
        try:
            cursor = connection.cursor()
            cursor.execute((ROOT / "schema.sql").read_text(encoding="utf-8"))
            cursor.close()
            connection.commit()
        finally:
            connection.close()
        cls.app = create_app({"DATABASE_URL": cls.url, "TESTING": True, "SECRET_KEY": "import-tests-only"})
        cls.password_hash = generate_password_hash(secrets.token_urlsafe(24))

    def sql(self, statement, parameters=(), fetch=False):
        connection = connect(self.url)
        try:
            cursor = connection.cursor()
            cursor.execute(statement, parameters)
            rows = cursor.fetchall() if fetch else None
            cursor.close()
            connection.commit()
            return rows
        except Exception:
            connection.rollback()
            raise
        finally:
            connection.close()

    def setUp(self):
        self.sql("ALTER TABLE works DROP CONSTRAINT IF EXISTS test_import_rejected_id")
        self.sql("TRUNCATE users,works,tags RESTART IDENTITY CASCADE")
        self.client = self.app.test_client()

    def tearDown(self):
        self.sql("ALTER TABLE works DROP CONSTRAINT IF EXISTS test_import_rejected_id")

    def counts(self):
        tables = ("works", "tags", "work_tags", "source_comments", "users", "reviews", "work_statuses", "lists", "list_items", "review_likes", "follows")
        columns = ", ".join(f"(SELECT count(*) FROM {table})" for table in tables)
        return dict(zip(tables, self.sql("SELECT " + columns, fetch=True)[0]))

    def catalog_rows(self):
        return {table: self.sql(f"SELECT * FROM {table} ORDER BY 1,2", fetch=True)
                for table in ("works", "tags", "work_tags", "source_comments")}

    def test_18_same_source_number_across_kinds_and_mixed_search(self):
        dataset = copy.deepcopy(self.seed)
        book = dataset["works"][0]
        movie = film_fixture(book)
        dataset["works"].append(movie)
        import_dataset(self.url, dataset)
        before = self.counts()
        original = self.catalog_rows()
        import_dataset(self.url, dataset)
        self.assertEqual(self.counts(), before)
        self.assertEqual(self.catalog_rows(), original)
        self.assertEqual(before["works"], 25)
        rows = self.sql("SELECT id,kind FROM works WHERE douban_id=%s ORDER BY kind", (book["douban_id"],), fetch=True)
        self.assertEqual([row[1] for row in rows], ["book", "movie"])
        book_id, movie_id = [row[0] for row in rows]
        self.assertNotEqual(book_id, movie_id)
        shared_id = book["comments"][0]["source_id"]
        self.assertEqual(movie["comments"][0]["source_id"], shared_id)
        comments = self.sql("SELECT work_id, kind, body FROM source_comments WHERE source_id=%s",
                            (shared_id,), fetch=True)
        self.assertCountEqual([tuple(row) for row in comments], [
            (book_id, "book", book["comments"][0]["body"]),
            (movie_id, "movie", movie["comments"][0]["body"]),
        ])
        result = self.client.get("/api/works", query_string={"kind":"movie", "q":"电影回归", "sort":"rating"}).json["data"]
        self.assertEqual((result["total"], result["kinds"]), (1, ["book", "movie"]))
        self.assertEqual(result["items"][0]["id"], movie_id)
        self.assertEqual(result["items"][0]["creator"], "测试导演")
        self.assertEqual(self.client.get("/api/works?kind=book").json["data"]["total"], 24)
        self.assertEqual(self.client.get("/api/works?kind=video").status_code, 400)
        self.assertEqual(self.client.get("/api/works?kind=&kind=movie").status_code, 400)
        self.assertEqual(self.client.get(f"/api/works/{movie_id}").json["data"]["source_comments"][0]["body"], "测试短评")
        self.assertEqual(self.client.get(f"/api/works/{book_id}").json["data"]["work"]["title"], book["title"])
        with self.assertRaises(pg8000.dbapi.DatabaseError) as wrong_kind:
            self.sql("UPDATE source_comments SET kind='book',source_id='999999999999999999' WHERE work_id=%s", (movie_id,))
        self.assertEqual(wrong_kind.exception.args[0]["C"], "23503")
        self.assertEqual(wrong_kind.exception.args[0]["n"], "source_comments_work_kind")
        self.sql("DELETE FROM works WHERE id=%s", (movie_id,))
        self.assertEqual(self.counts()["source_comments"], before["source_comments"]-1)

    def test_19_music_import_filter_review_and_mixed_list(self):
        dataset = copy.deepcopy(self.seed)
        book = dataset["works"][0]
        dataset["works"].extend([film_fixture(book), music_fixture(book)])
        import_dataset(self.url, dataset)
        before = self.counts()
        import_dataset(self.url, dataset)
        self.assertEqual(self.counts(), before)
        self.assertEqual(before["works"], 26)
        ids = dict(self.sql("SELECT kind,id FROM works WHERE douban_id=%s", (book["douban_id"],), fetch=True))
        self.assertEqual(set(ids), {"book", "movie", "music"})
        self.assertEqual(len(set(ids.values())), 3)
        samples = [book, *dataset["works"][-2:]]
        for sample in samples:
            kind = sample.get("kind", "book")
            result = self.client.get("/api/works", query_string={"kind": kind, "q": sample["title"]})
            self.assertEqual(result.status_code, 200)
            found = result.json["data"]
            self.assertEqual(found["total"], 1)
            self.assertEqual([(row["id"], row["kind"], row["douban_id"], row["title"]) for row in found["items"]],
                             [(ids[kind], kind, book["douban_id"], sample["title"])])
            for other in sorted(set(ids) - {kind}):
                with self.subTest(title=sample["title"], wrong_kind=other):
                    mismatch = self.client.get("/api/works", query_string={"kind": other, "q": sample["title"]})
                    self.assertEqual(mismatch.status_code, 200)
                    self.assertEqual((mismatch.json["data"]["total"], mismatch.json["data"]["items"]), (0, []))
        music_id = ids["music"]
        tag_id = self.sql("SELECT id FROM tags WHERE name='音乐测试流派'", fetch=True)[0][0]
        result = self.client.get("/api/works", query_string={
            "kind": "music", "tag": tag_id, "q": "测试专辑", "sort": "rating"
        }).json["data"]
        self.assertEqual(result["kinds"], ["book", "movie", "music"])
        self.assertEqual([(i["id"], i["creator"]) for i in result["items"]], [(music_id, "测试音乐人")])
        detail = self.client.get(f"/api/works/{music_id}").json["data"]
        self.assertEqual(detail["work"]["rating_count"], 0)
        self.assertEqual(detail["source_comments"][0]["body"], "音乐测试短评")
        user_id = self.sql("INSERT INTO users(username,password_hash,nickname) VALUES(%s,%s,%s) RETURNING id",
                           ("all_media", self.password_hash, "三类测试用户"), fetch=True)[0][0]
        list_id = self.sql("INSERT INTO lists(user_id,name) VALUES(%s,%s) RETURNING id",
                           (user_id, "影音书豆列"), fetch=True)[0][0]
        for kind, work_id in ids.items():
            self.sql("INSERT INTO list_items(list_id,work_id,recommendation) VALUES(%s,%s,%s)",
                     (list_id, work_id, kind))
        self.sql("INSERT INTO reviews(user_id,work_id,rating,body) VALUES(%s,%s,5,%s)",
                 (user_id, music_id, "音乐站内短评"))
        with self.client.session_transaction() as session:
            session["user_id"] = user_id
            session["csrf_token"] = "mixed-list-test"
        saved = self.sql("SELECT * FROM list_items ORDER BY work_id", fetch=True)
        self.assertEqual(len(saved), 3)
        for kind in ("movie", "music"):
            error = self.client.post(f"/api/lists/{list_id}/items",
                                     json={"work_id": ids[kind], "recommendation": "再推荐一次"},
                                     headers={"X-CSRF-Token": "mixed-list-test"})
            self.assertEqual(error.status_code, 409)
            self.assertEqual(error.json["error"]["code"], "duplicate")
            self.assertIn("作品", error.json["error"]["message"])
            self.assertEqual(self.sql("SELECT * FROM list_items ORDER BY work_id", fetch=True), saved)
        public_list = self.client.get(f"/api/lists/{list_id}").json["data"]["items"]
        self.assertCountEqual(
            [(i["work"]["id"], i["work"]["kind"], i["work"]["title"], i["recommendation"]) for i in public_list],
            [(ids[w["kind"]], w["kind"], w["title"], w["kind"]) for w in samples],
        )
        chart = self.client.get("/api/works?sort=rating").json["data"]
        self.assertEqual((chart["items"][0]["id"], chart["items"][0]["rating_count"]), (music_id, 1))

    def test_20_bundled_music_sources_and_default_import(self):
        manifest = json.loads((ROOT / "data" / "music-sources.json").read_text(encoding="utf-8"))
        pages = {page["url"]: page for page in manifest["pages"]}
        dataset = read_default_dataset()
        albums = [work for work in dataset["works"] if work["kind"] == "music"]
        self.assertEqual(len(albums), manifest["work_count"])
        self.assertEqual(len(albums), 9)
        self.assertEqual(manifest["comment_count"], 18)
        self.assertCountEqual([p["url"] for p in manifest["pages"]], [w["source_url"] for w in albums])
        self.assertEqual(sum(len(work["comments"]) for work in albums), manifest["comment_count"])
        for work in albums:
            self.assertEqual(work["source_url"], f"https://music.douban.com/subject/{work['douban_id']}/")
            self.assertEqual(pages[work["source_url"]]["retrieved_at"], work["collected_at"])
            for url in work["tag_sources"] + [comment["source_url"] for comment in work["comments"]]:
                self.assertEqual(url, work["source_url"])
                self.assertRegex(pages[url]["sha256"], r"^[0-9a-f]{64}$")
        totals = import_dataset(self.url, dataset)
        self.assertEqual(totals["works"], len(dataset["works"]))
        counts = self.counts()
        self.assertEqual(tuple(counts[t] for t in ("works", "tags", "work_tags", "source_comments")),
                         (39, 27, 80, 78))
        original = self.catalog_rows()
        import_dataset(self.url, dataset)
        self.assertEqual(self.counts(), counts)
        self.assertEqual(self.catalog_rows(), original)
        self.assertEqual(self.client.get("/api/works?kind=music").json["data"]["total"], len(albums))
        films = [work for work in dataset["works"] if work["kind"] == "movie"]
        self.assertEqual(self.client.get("/api/works?kind=movie").json["data"]["total"], len(films))

    def test_21_bundled_films_use_verified_search_and_linked_comments(self):
        dataset = read_default_dataset()
        films = [work for work in dataset["works"] if work["kind"] == "movie"]
        manifest = json.loads((ROOT / "data" / "film-sources.json").read_text(encoding="utf-8"))
        self.assertEqual(len(films), 6)
        self.assertEqual(sum(len(w["comments"]) for w in films), 12)
        self.assertEqual(len(films), manifest["work_count"])
        self.assertEqual(sum(len(work["comments"]) for work in films), manifest["comment_count"])
        pages = {page["url"]: page for page in manifest["pages"]}
        selection = {work["douban_id"]: work for work in manifest["selections"]}
        self.assertCountEqual([s["douban_id"] for s in manifest["selections"]], [w["douban_id"] for w in films])
        self.assertCountEqual([p["url"] for p in manifest["pages"]], [w["tag_sources"][0] for w in films])
        for work in films:
            self.assertEqual(work["source_url"], f"https://movie.douban.com/subject/{work['douban_id']}/")
            for field in ("title", "director", "tags", "summary"):
                self.assertEqual(work[field], selection[work["douban_id"]][field])
            for url in work["tag_sources"]:
                self.assertEqual(url, f"https://search.douban.com/movie/subject_search?search_text={quote(work['title'])}")
                self.assertEqual(pages[url]["retrieved_at"], work["collected_at"])
                self.assertRegex(pages[url]["sha256"], r"^[a-f0-9]{64}$")
            series = selection[work["douban_id"]]["comments"]
            fields = ("source_id", "author", "body", "rating", "published_at", "source_url")
            self.assertEqual(work["comments"], [{field: row[field] for field in fields} for row in series])
            for comment in work["comments"]:
                source_id = comment["source_id"]
                self.assertRegex(source_id, r"^[0-9]+$")
                self.assertEqual(comment["source_url"], f"https://movie.douban.com/comment/{source_id}/")
        before = self.counts()
        bad = copy.deepcopy(dataset)
        first, second = [work for work in bad["works"] if work["kind"] == "movie"][:2]
        first["tag_sources"][0] = second["tag_sources"][0]
        with self.assertRaisesRegex(ValueError, "标签与来源不对应"):
            import_dataset(self.url, bad)
        self.assertEqual(self.counts(), before)
        bad = copy.deepcopy(dataset)
        movie = next(work for work in bad["works"] if work["kind"] == "movie")
        comment = movie["comments"][0]
        comment["source_url"] = "https://movie.douban.com/review/1/"
        with self.assertRaisesRegex(ValueError, "来源地址"):
            import_dataset(self.url, bad)
        self.assertEqual(self.counts(), before)
        bad = copy.deepcopy(dataset)
        movie = next(work for work in bad["works"] if work["kind"] == "movie")
        movie["comments"][0]["source_id"] = "review-1"
        with self.assertRaisesRegex(ValueError, "短评ID"):
            import_dataset(self.url, bad)
        self.assertEqual(self.counts(), before)

    def test_01_seed_has_complete_source_records(self):
        """检查每本样书的标签、豆瓣评分和短评原文链接。"""
        self.assertEqual(self.seed["schema_version"], 1)
        manifest = json.loads((ROOT / "data" / "sources.json").read_text(encoding="utf-8"))
        works = self.seed["works"]
        self.assertEqual(len(works), 24)
        self.assertEqual(len({w["douban_id"] for w in works}), 24)
        self.assertEqual(len({c["source_id"] for w in works for c in w["comments"]}), 48)
        self.assertEqual(sum(len(w["comments"]) for w in works), 48)
        self.assertEqual(manifest["work_count"], len(works))
        self.assertEqual(manifest["comment_count"], sum(len(w["comments"]) for w in works))
        pages = {page["url"]: page for page in manifest["pages"]}
        urls = {w["source_url"] for w in works} | {url for w in works for url in w["tag_sources"]}
        self.assertCountEqual([p["url"] for p in manifest["pages"]], urls)
        for page in pages.values():
            self.assertRegex(page["sha256"], r"^[0-9a-f]{64}$")
        for work in self.seed["works"]:
            with self.subTest(book=work["title"]):
                for field in ("douban_id", "title", "author", "summary", "source_url", "collected_at"):
                    self.assertTrue(work[field].strip())
                self.assertRegex(work["douban_id"], r"^[1-9][0-9]{0,31}$")
                self.assertEqual(pages[work["source_url"]]["retrieved_at"], work["collected_at"])
                self.assertEqual(work["kind"], "book")
                self.assertEqual(work["source_url"], f"https://book.douban.com/subject/{work['douban_id']}/")
                self.assertEqual(work["tag_sources"], [f"https://book.douban.com/tag/{quote(t)}?type=T"
                                                       for t in work["tags"]])
                self.assertIs(type(work["year"]), int)
                self.assertGreaterEqual(len(set(work["tags"])), 2)
                self.assertEqual(len(work["tags"]), len(work["tag_sources"]))
                self.assertGreaterEqual(len(work["comments"]), 2)
                self.assertTrue(0 <= work["source_rating"] <= 10)
                self.assertGreater(work["source_rating_count"], 0)
                for comment in work["comments"]:
                    self.assertRegex(comment["source_id"], r"^[1-9][0-9]{0,99}$")
                    self.assertTrue(comment["body"].strip())
                    self.assertTrue(comment["author"].strip())
                    self.assertEqual(comment["source_url"], f"https://book.douban.com/comment/{comment['source_id']}/")

    def test_02_reimport_is_idempotent_and_keeps_ids(self):
        """整批重复导入不增加作品、关联或短评，原主键不变。"""
        first_result = import_dataset(self.url, self.seed)
        counts = self.counts()
        self.assertEqual((counts["works"], counts["work_tags"], counts["source_comments"]), (24, 51, 48))
        original = self.catalog_rows()
        with TemporaryDirectory() as directory:
            path = Path(directory) / "works.json"
            path.write_text(json.dumps(self.seed, ensure_ascii=False), encoding="utf-8-sig")
            try:
                second = read_dataset(path)
            except json.JSONDecodeError as exc:
                self.fail(f"第二次导入前无法解析带 BOM 的 UTF-8 文件：{exc.msg}")
            self.assertEqual(second, self.seed)
            second_result = import_dataset(self.url, second)
        self.assertEqual(first_result, second_result)
        self.assertEqual(first_result["works"], len(self.seed["works"]))
        self.assertEqual(first_result["comments"], sum(len(w["comments"]) for w in self.seed["works"]))
        self.assertEqual(counts, self.counts())
        self.assertEqual(self.catalog_rows(), original)
        self.assertEqual(counts["work_tags"], sum(len(w["tags"]) for w in self.seed["works"]))

    def test_03_source_import_does_not_create_local_ratings_or_users(self):
        """导入豆瓣评分和短评时，不创建站内账号或站内评分记录。"""
        import_dataset(self.url, self.seed)
        counts = self.counts()
        self.assertEqual((counts["works"], counts["source_comments"]), (24, 48))
        self.assertEqual(counts["users"], 0)
        self.assertEqual(counts["reviews"], 0)
        book = self.seed["works"][0]
        work_id = self.sql("SELECT id FROM works WHERE kind='book' AND douban_id=%s",
                           (book["douban_id"],), fetch=True)[0][0]
        response = self.client.get(f"/api/works/{work_id}")
        self.assertEqual(response.status_code, 200, response.json)
        data = response.json["data"]
        work = data["work"]
        self.assertEqual((work["title"], work["source_rating"], work["source_rating_count"]),
                         ("秦二世必须死", 6.7, 5475))
        self.assertEqual(work["rating_count"], 0)
        self.assertIsNone(work["average_rating"])
        self.assertIsNone(work["display_score"])
        self.assertEqual(work["star_counts"], {str(star): 0 for star in range(1, 6)})
        def comment_fields(c):
            return (c["author"], c["body"], c["rating"], c["source_url"], datetime.fromisoformat(c["published_at"]))

        self.assertEqual(len(data["source_comments"]), 2)
        self.assertCountEqual([comment_fields(c) for c in data["source_comments"]],
                              [comment_fields(c) for c in book["comments"]])

    def test_04_reimport_preserves_existing_local_activity(self):
        """更新来源资料时保留已有账号、评分、状态、豆列及点赞。"""
        import_dataset(self.url, self.seed)
        work_id = self.sql("SELECT id FROM works WHERE douban_id=%s", (self.seed["works"][0]["douban_id"],), True)[0][0]
        original = self.sql("SELECT title, source_rating::float, source_rating_count FROM works WHERE id=%s", (work_id,), True)
        self.assertEqual(tuple(original[0]), ("秦二世必须死", 6.7, 5475))
        for name in ("import_reader", "import_friend"):
            self.sql("INSERT INTO users(username,password_hash,nickname) VALUES(%s,%s,%s)", (name, self.password_hash, "导入验证用户"))
        user_id, friend_id = [r[0] for r in self.sql("SELECT id FROM users ORDER BY id", fetch=True)]
        self.sql("INSERT INTO reviews(user_id,work_id,rating,body) VALUES(%s,%s,5,%s)", (user_id, work_id, "注意到了人物说话方式与叙述节奏的变化。"))
        review_id = self.sql("SELECT id FROM reviews", fetch=True)[0][0]
        self.sql("INSERT INTO work_statuses(user_id,work_id,status) VALUES(%s,%s,'done')", (user_id, work_id))
        self.sql("INSERT INTO lists(user_id,name,description) VALUES(%s,%s,%s)", (user_id, "读完再回看的书", "记录值得再读的段落。"))
        list_id = self.sql("SELECT id FROM lists", fetch=True)[0][0]
        self.sql("INSERT INTO list_items(list_id,work_id,recommendation) VALUES(%s,%s,%s)", (list_id, work_id, "可以留意叙述者对时间的处理。"))
        self.sql("INSERT INTO review_likes(user_id,review_id) VALUES(%s,%s)", (friend_id, review_id))
        self.sql("INSERT INTO follows(follower_id,followed_id) VALUES(%s,%s)", (friend_id, user_id))
        before = self.counts()
        def community_records():
            tables = ("users", "reviews", "work_statuses", "lists", "list_items", "review_likes", "follows")
            return {table: self.sql(f"SELECT * FROM {table} ORDER BY 1,2", fetch=True)
                    for table in tables}

        original = community_records()
        changed = copy.deepcopy(self.seed)
        changed["works"][0]["source_rating"] = 8.6
        changed["works"][0]["source_rating_count"] += 1
        import_dataset(self.url, changed)
        self.assertEqual(before, self.counts())
        self.assertEqual(community_records(), original)
        self.assert_catalog_matches(changed["works"])
        review = self.sql("SELECT id,user_id,work_id,rating,body FROM reviews", fetch=True)[0]
        self.assertEqual(tuple(review), (review_id, user_id, work_id, 5, "注意到了人物说话方式与叙述节奏的变化。"))
        data = self.client.get(f"/api/works/{work_id}").json["data"]["work"]
        self.assertEqual(float(data["source_rating"]), 8.6)
        self.assertEqual(data["source_rating_count"], changed["works"][0]["source_rating_count"])
        self.assertEqual(data["rating_count"], 1)
        self.assertEqual((data["average_rating"], data["display_score"]), (5.0, 10.0))
        self.assertEqual(data["star_counts"]["5"], 1)

    def test_05_invalid_last_record_prevents_all_writes(self):
        """最后一条记录未通过校验时，整批作品均不入库。"""
        mutations = [
            ("年份无效", lambda w: w.update(year=True)),
            ("来源评分无效", lambda w: w.update(source_rating="NaN")),
            ("来源评分人数无效", lambda w: w.update(source_rating_count=2**31)),
            ("至少一个实际采集标签", lambda w: w.update(tags=[], tag_sources=[])),
            ("豆瓣 HTTPS 来源地址", lambda w: w.update(source_url="https://example.com/book")),
            ("缺少豆瓣短评", lambda w: w.update(comments=[])),
            ("短评星级无效", lambda w: w["comments"][0].update(rating=6)),
            ("必须包含时区", lambda w: w.update(collected_at="2026-12-10T12:30:00")),
            ("作品品类无效", lambda w: w.update(kind="video")),
        ]
        before = self.counts()
        for name, mutate in mutations:
            with self.subTest(case=name):
                malformed = copy.deepcopy(self.seed)
                mutate(malformed["works"][-1])
                with self.assertRaisesRegex(ValueError, name):
                    import_dataset(self.url, malformed)
                self.assertEqual(before, self.counts())

    def test_06_database_error_rolls_back_whole_import(self):
        """最后一本书写入时违反数据库约束，此前写入的记录随事务一起回滚。"""
        last_id = self.seed["works"][-1]["douban_id"]
        self.assertTrue(last_id.isdigit())
        # PostgreSQL utility statements do not accept bind parameters here.
        # Converting the collected numeric ID to int makes this test literal safe.
        rejected_literal = str(int(last_id))
        self.sql(f"ALTER TABLE works ADD CONSTRAINT test_import_rejected_id CHECK (douban_id <> '{rejected_literal}')")
        before = self.counts()
        from unittest.mock import patch

        expected = [book["douban_id"] for book in self.seed["works"][:-1]]
        self.assertEqual(len(expected), 23)
        execute = pg8000.dbapi.Cursor.execute
        previous = []
        links, comments = [], []

        def observe(cursor, sql, *args, **kwargs):
            if sql.startswith("INSERT INTO works(") and args[0][1] == last_id:
                execute(cursor, "SELECT douban_id FROM works")
                previous.extend(row[0] for row in cursor.fetchall())
                execute(cursor, """SELECT w.douban_id,t.name FROM work_tags wt
                                    JOIN works w ON w.id=wt.work_id JOIN tags t ON t.id=wt.tag_id""")
                links.extend(map(tuple, cursor.fetchall()))
                execute(cursor, """SELECT w.douban_id,c.source_id FROM source_comments c
                                    JOIN works w ON w.id=c.work_id""")
                comments.extend(map(tuple, cursor.fetchall()))
            return execute(cursor, sql, *args, **kwargs)

        with patch.object(pg8000.dbapi.Cursor, "execute", observe):
            with self.assertRaises(pg8000.dbapi.DatabaseError) as caught:
                import_dataset(self.url, self.seed)
        self.assertCountEqual(previous, expected)
        earlier = self.seed["works"][:-1]
        self.assertCountEqual(links, [(w["douban_id"], tag) for w in earlier for tag in w["tags"]])
        self.assertCountEqual(comments, [(w["douban_id"], c["source_id"]) for w in earlier for c in w["comments"]])
        self.assertEqual(caught.exception.args[0].get("n"), "test_import_rejected_id")
        self.assertEqual(caught.exception.args[0].get("C"), "23514")
        self.assertEqual(before, self.counts())

    def test_07_cleaning_rejects_values_the_database_cannot_store(self):
        """清洗与导入使用一致的年份、Unicode、精度和时间限制。"""
        self.assertEqual(normalize(self.seed), self.seed)
        without_kind = copy.deepcopy(self.seed)
        without_kind["works"][-1].pop("kind")
        self.assertEqual(normalize(without_kind), self.seed)
        for stamp in ("2026-12-10T04:30:00.125Z", "2026-12-10 12:30:00.125+08:00"):
            with self.subTest(stamp=stamp):
                self.assertEqual(normalize({**self.seed, "collected_at": stamp})["collected_at"], stamp)
        mutations = [
            ("年份越界", lambda w: w.update(year=2201)),
            ("无时区时间", lambda w: w.update(collected_at="2026-12-10T12:30:00")),
            ("时区偏移分钟越界", lambda w: w.update(collected_at="2026-12-10T12:30:00+08:60")),
            ("采集时间含代理字符", lambda w: w.update(collected_at="2026-12-10\ud80012:30:00+08:00")),
            ("发表时间含NUL", lambda w: w["comments"][0].update(published_at="2026-12-10\x0012:30:00Z")),
            ("采集时间用X分隔", lambda w: w.update(collected_at="2026-12-10X12:30:00Z")),
            ("未配对代理字符", lambda w: w.update(summary="无效字符\ud800")),
            ("NUL字符", lambda w: w["comments"][0].update(body="短评\x00正文")),
            ("来源分值精度", lambda w: w.update(source_rating=9.99)),
            ("人数越界", lambda w: w.update(source_rating_count=2**31)),
        ]
        for name, mutate in mutations:
            with self.subTest(case=name):
                malformed = copy.deepcopy(self.seed)
                mutate(malformed["works"][-1])
                with self.assertRaises(ValueError):
                    normalize(malformed)


    def test_08_source_pairing(self):
        errors = {"book": "作品.+与来源地址不对应", "tags": "标签与来源不对应",
                  "encoded_host": "标签与来源不对应", "encoded_query": "标签与来源不对应",
                  "comment": "短评.+与来源地址不对应", "missing": "缺少字段或字段结构不正确.*year"}
        before = self.counts()
        for field, reason in errors.items():
            sample = copy.deepcopy(self.seed)
            work = sample["works"][-1]
            if field == "book":
                work["source_url"] = sample["works"][0]["source_url"]
            elif field == "tags":
                work["tag_sources"].reverse()
            elif field == "encoded_host":
                work["tag_sources"][0] = work["tag_sources"][0].replace("/tag/", "%2Ftag%2F")
            elif field == "encoded_query":
                work["tag_sources"][0] = work["tag_sources"][0].replace("type=T", "type%3DT")
            elif field == "comment":
                work["comments"][0]["source_url"] = work["comments"][1]["source_url"]
            else:
                del work["year"]
            with self.subTest(field=field):
                with self.assertRaisesRegex(ValueError, reason):
                    import_dataset(self.url, sample)
                self.assertEqual(self.counts(), before)

    def test_09_source_records_round_trip(self):
        """倒序导入后，按品类和来源编号核对三份清洗后的数据文件与入库结果。"""
        sample = read_default_dataset()
        original = [row for file in ("works.json", "films.json", "music.json")
                    for row in json.loads((ROOT / "data" / file).read_text(encoding="utf-8"))["works"]]
        kinds = ("book", "movie", "music")
        self.assertEqual([sum(w["kind"] == kind for w in original) for kind in kinds], [24, 6, 9])
        sample["works"].reverse()
        import_dataset(self.url, sample)
        self.assert_catalog_matches(original)
        self.assertEqual(self.sql("SELECT count(*) FROM users", fetch=True)[0][0], 0)
        counts = self.counts()
        self.assertEqual(tuple(counts[t] for t in ("works", "tags", "work_tags", "source_comments")),
                         (39, 27, 80, 78))

    def assert_catalog_matches(self, original):
        """按品类和豆瓣编号核对作品、标签关系及短评的全部来源字段。"""
        from decimal import Decimal

        creators = {"book": "author", "movie": "director", "music": "performer"}
        works = self.sql("""SELECT kind,douban_id,title,creator,year,summary,source_url,
                            source_rating,source_rating_count,collected_at FROM works""", fetch=True)
        tags = self.sql("""SELECT w.kind,w.douban_id,t.name FROM works w
                           JOIN work_tags wt ON wt.work_id=w.id
                           JOIN tags t ON wt.tag_id=t.id""", fetch=True)
        comments = self.sql("""SELECT c.kind,w.douban_id,c.source_id,c.author,c.body,c.rating,
                               c.published_at,c.source_url,c.collected_at
                               FROM source_comments c JOIN works w ON w.id=c.work_id""", fetch=True)
        expected_works, expected_tags, expected_comments = [], [], []
        for work in original:
            kind = work["kind"]
            key = (kind, work["douban_id"])
            collected = datetime.fromisoformat(work["collected_at"])
            expected_works.append((*key, work["title"], work[creators[kind]], work["year"], work["summary"],
                                   work["source_url"], Decimal(str(work["source_rating"])),
                                   work["source_rating_count"], collected))
            expected_tags.extend((*key, tag) for tag in work["tags"])
            for comment in work["comments"]:
                published = comment.get("published_at")
                expected_comments.append((*key, comment["source_id"], comment["author"], comment["body"],
                                          comment.get("rating"), datetime.fromisoformat(published) if published else None,
                                          comment["source_url"], collected))
        self.assertCountEqual(map(tuple, works), expected_works)
        self.assertCountEqual(map(tuple, tags), expected_tags)
        self.assertCountEqual(map(tuple, comments), expected_comments)

    def test_10_tag_filter_after_reimport(self):
        sample = copy.deepcopy(self.seed)
        sample["works"] = sample["works"][:1]
        item = sample["works"][0]
        sample["collected_at"] = item["collected_at"]
        first_seen = datetime.fromisoformat(item["collected_at"])
        import_dataset(self.url, sample)
        def stored_tags():
            return [r[0] for r in self.sql("SELECT name FROM tags JOIN work_tags ON tag_id=tags.id", fetch=True)]

        self.assertCountEqual(stored_tags(), item["tags"])
        removed = item["tags"].pop()
        self.assertEqual((item["title"], removed), ("秦二世必须死", "历史"))
        self.assertCountEqual(item["tags"], ["小说", "中国文学"])
        item["tag_sources"].pop()
        omitted = item["comments"].pop()

        def omitted_record():
            return self.sql("SELECT * FROM source_comments WHERE source_id=%s", (omitted["source_id"],), True)

        original = omitted_record()
        self.assertEqual(len(original), 1)
        revised = item["comments"][0]
        revised["body"] = "本次采集更新的短评正文。"
        next_day = first_seen + timedelta(days=1)
        sample["collected_at"] = item["collected_at"] = next_day.isoformat()
        import_dataset(self.url, sample)
        data = self.client.get("/api/works").json["data"]
        self.assertCountEqual(stored_tags(), item["tags"])
        self.assertCountEqual([tag["name"] for tag in data["tags"]], item["tags"])
        self.assertCountEqual([tag["name"] for tag in data["items"][0]["tags"]], item["tags"])
        comments = self.sql("""SELECT c.source_id,c.body,c.collected_at,w.collected_at
                               FROM source_comments c JOIN works w ON w.id=c.work_id""", fetch=True)
        self.assertEqual(omitted_record(), original)
        self.assertCountEqual([tuple(row) for row in comments], [
            (revised["source_id"], revised["body"], next_day, next_day),
            (omitted["source_id"], omitted["body"], first_seen, next_day),
        ])

    def test_11_rejects_same_comment_on_two_books_in_one_batch(self):
        sample = copy.deepcopy(self.seed)
        sample["works"] = sample["works"][:2]
        first, second = sample["works"]
        shared = first["comments"][0]
        second["comments"][0].update(source_id=shared["source_id"], source_url=shared["source_url"])
        with self.assertRaisesRegex(ValueError, "重复"):
            normalize(sample)

        for prefix in ("0", "00"):
            sample = copy.deepcopy(self.seed)
            work = sample["works"][0]
            original_id = work["douban_id"]
            work["douban_id"] = prefix + original_id
            work["source_url"] = work["source_url"].replace(original_id, work["douban_id"])
            with self.assertRaisesRegex(ValueError, "豆瓣ID无效"):
                normalize(sample)

            sample = copy.deepcopy(self.seed)
            comment = sample["works"][0]["comments"][0]
            original_id = comment["source_id"]
            comment["source_id"] = prefix + original_id
            comment["source_url"] = comment["source_url"].replace(original_id, comment["source_id"])
            with self.assertRaisesRegex(ValueError, "短评ID无效"):
                normalize(sample)

    def test_12_rejects_wrong_comment_owner_across_batches(self):
        sample = copy.deepcopy(self.seed)
        first, second, third = sample["works"][:3]
        sample["works"] = [first]
        import_dataset(self.url, sample)
        before = self.counts()
        comment = first["comments"][0]
        original = self.catalog_rows()
        third["comments"][0].update(source_id=comment["source_id"], source_url=comment["source_url"])
        sample["works"] = [second, third]
        with self.assertRaisesRegex(ValueError, "已属于"):
            import_dataset(self.url, sample)
        self.assertEqual(self.counts(), before)
        self.assertEqual(self.catalog_rows(), original)
        rows = self.sql("""SELECT w.douban_id FROM works w
                           JOIN source_comments c ON c.work_id=w.id WHERE c.source_id=%s""",
                        (comment["source_id"],), fetch=True)
        self.assertEqual([row[0] for row in rows], [first["douban_id"]])

    def test_13_single_tag_fallback_and_import(self):
        sample = copy.deepcopy(self.seed)
        single, multi = sample["works"][:2]
        single["tags"] = single["tags"][:1]
        single["tag_sources"] = single["tag_sources"][:1]
        candidates = {item["douban_id"]: item for item in (single, multi)}
        self.assertEqual(ordered_candidates(candidates, single["tags"] + multi["tags"]), [multi, single])
        self.assertEqual(ordered_candidates({single["douban_id"]: single}, single["tags"]), [single])
        sample["works"] = [single]
        import_dataset(self.url, sample)
        data = self.client.get("/api/works").json["data"]
        self.assertEqual([tag["name"] for tag in data["items"][0]["tags"]], single["tags"])
        self.assertEqual(self.counts()["work_tags"], 1)
        single.update(tags=[], tag_sources=[])
        with self.assertRaisesRegex(ValueError, "至少一个"):
            normalize(sample)


    def test_14_direct_sql_rejects_cross_book_duplicate(self):
        sample = copy.deepcopy(self.seed)
        sample["works"] = sample["works"][:2]
        import_dataset(self.url, sample)
        with self.assertRaises(pg8000.dbapi.DatabaseError) as caught:
            self.sql("""INSERT INTO source_comments(work_id,source_id,author,body,source_url,collected_at)
                        SELECT w.id,c.source_id,c.author,c.body,c.source_url,c.collected_at
                        FROM source_comments c JOIN works w ON w.id<>c.work_id LIMIT 1""")
        self.assertEqual(caught.exception.args[0]["C"], "23505")
        self.assertEqual(caught.exception.args[0]["n"], "source_comments_kind_source_idx")
        self.assert_comment_unique_index()

    def test_15_concurrent_imports_cannot_share_a_comment(self):
        first, second = copy.deepcopy(self.seed["works"][:2])
        shared = first["comments"][0]
        second["comments"][0].update(source_id=shared["source_id"], source_url=shared["source_url"])
        start = Barrier(2)

        def submit(book):
            start.wait(timeout=10)
            try:
                import_dataset(self.url, {**self.seed, "works": [book]})
            except ValueError as exc:
                self.assertIn("已属于", str(exc))
                return None
            return book["douban_id"]

        with ThreadPoolExecutor(max_workers=2) as pool:
            winners = [key for key in pool.map(submit, [first, second]) if key]
        self.assertEqual(len(winners), 1)
        self.assertEqual([r[0] for r in self.sql("SELECT douban_id FROM works", fetch=True)], winners)
        winner = next(book for book in (first, second) if book["douban_id"] == winners[0])
        self.assertCountEqual([r[0] for r in self.sql("SELECT name FROM tags", fetch=True)], winner["tags"])
        self.assert_catalog_matches([winner])

    def test_16_older_import_cannot_revert_newer_data(self):
        sample = copy.deepcopy(self.seed)
        first, second = sample["works"][:2]
        sample["works"] = [second]
        import_dataset(self.url, sample)
        original = self.catalog_rows()
        self.assertEqual([r[0] for r in self.sql("SELECT douban_id FROM works", fetch=True)], [second["douban_id"]])
        second.update(collected_at="2020-01-01T00:00:00+08:00", source_rating=1.0, title="过期的采集数据")
        sample["works"] = [first, second]
        with self.assertRaisesRegex(ValueError, "更晚"):
            import_dataset(self.url, sample)
        self.assertEqual(self.catalog_rows(), original)


    def test_17_startup_distinguishes_missing_empty_partial_and_ready(self):
        db = connect(self.url)
        try:
            cur = db.cursor()
            cur.execute("SET LOCAL search_path TO pg_catalog")
            with self.assertRaisesRegex(RuntimeError, "init_db.py"):
                inspect_catalog(cur)
            db.rollback()
        finally:
            db.close()
        with self.assertRaisesRegex(RuntimeError, "import_data.py"):
            probe(self.url)
        import_dataset(self.url, self.seed)
        self.assertEqual(probe(self.url)[2], 24)
        self.sql("DELETE FROM work_tags WHERE work_id=(SELECT min(id) FROM works)")
        self.sql("DELETE FROM source_comments WHERE work_id=(SELECT max(id) FROM works)")
        with self.assertRaisesRegex(RuntimeError, r"(?<!\d)2 部作品缺少"):
            probe(self.url)
        import_dataset(self.url, self.seed)
        self.assertEqual(probe(self.url)[2], 24)
        self.assert_catalog_matches(self.seed["works"])

    def test_22_repeat_schema_with_existing_data(self):
        from scripts.init_db import initialize
        import_dataset(self.url, read_default_dataset())
        self.sql("INSERT INTO users(username,nickname,password_hash) VALUES('reader','用户',%s)",
                 (self.password_hash,))
        self.sql("INSERT INTO reviews(user_id,work_id,rating) VALUES(1,1,5)")
        def snapshot():
            return self.sql("""
                SELECT w.id, w.kind, w.douban_id, c.id, c.kind, c.source_id,
                       r.id, r.rating, r.updated_at
                FROM works w JOIN source_comments c ON c.work_id=w.id
                LEFT JOIN reviews r ON r.work_id=w.id ORDER BY w.id,c.id""", fetch=True)
        self.sql("ALTER TABLE source_comments ADD CONSTRAINT source_comments_identity UNIQUE (work_id, source_id)")
        before = snapshot()
        self.assertEqual(len(before), 78)
        self.assertEqual(before[0][7], 5)
        contents = self.catalog_rows()
        review = self.sql("SELECT * FROM reviews", fetch=True)
        for _ in range(2):
            initialize(self.url)
            self.assertEqual(snapshot(), before)
            self.assertEqual(self.catalog_rows(), contents)
            self.assertEqual(self.sql("SELECT * FROM reviews", fetch=True), review)
            indexes = self.sql("""SELECT indexname FROM pg_indexes
                WHERE schemaname = current_schema() AND tablename = 'source_comments'""", fetch=True)
            names = {row[0] for row in indexes}
            self.assertNotIn("source_comments_identity", names)
            self.assertIn("source_comments_kind_source_idx", names)
            self.assert_comment_unique_index()
        self.assertEqual(self.sql("SELECT count(*) FROM reviews", fetch=True)[0][0], 1)

    def assert_comment_unique_index(self):
        index = self.sql("""SELECT indisunique, indisvalid, indpred IS NULL,
                                   pg_get_indexdef(indexrelid, 1, true),
                                   pg_get_indexdef(indexrelid, 2, true), indnkeyatts
                            FROM pg_index WHERE indrelid='source_comments'::regclass
                            AND indexrelid='source_comments_kind_source_idx'::regclass""", fetch=True)
        self.assertEqual([tuple(row) for row in index], [(True, True, True, "kind", "source_id", 2)])


if __name__ == "__main__":
    unittest.main()
