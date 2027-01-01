"""使用独立 PostgreSQL 测试库验证业务、接口和约束。

运行：python -m unittest discover -s tests -v
TEST_DATABASE_URL 必须指向独立测试库，库名须包含独立的 test 段。
"""
import json
from datetime import datetime
from flask.testing import FlaskClient
import os
import secrets
import unittest
from pathlib import Path
from decimal import Decimal, ROUND_HALF_UP
from tests import isolated_database

import pg8000.dbapi
from dotenv import load_dotenv
from werkzeug.security import generate_password_hash, check_password_hash

from app import create_app
from app.db import connect


ROOT = Path(__file__).resolve().parents[1]
load_dotenv(ROOT / ".env")
PASSWORD = secrets.token_urlsafe(24)


class SystemTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.url = isolated_database()
        db = connect(cls.url)
        cur = db.cursor()
        cur.execute((ROOT / "schema.sql").read_text(encoding="utf-8"))
        cur.close()
        db.commit()
        db.close()
        cls.app = create_app({"DATABASE_URL": cls.url, "TESTING": True,
                              "SECRET_KEY": "test-only-not-for-running-site"})
        cls.app.test_client_class = DatabaseClient
        # 只读连接复用，每条查询都读取单独的已提交快照。
        reference_db = connect(cls.url)
        cls.addClassCleanup(reference_db.close)
        reference_db.autocommit = True
        reference_db.cursor().execute("SET default_transaction_read_only = on")
        cls.app.extensions["reference_db"] = reference_db
        cls.password_hash = generate_password_hash(PASSWORD)

    def sql(self, query, params=(), fetch=False):
        db = connect(self.url)
        try:
            cur = db.cursor()
            cur.execute(query, params)
            rows = cur.fetchall() if fetch else None
            db.commit()
            return rows
        except Exception:
            db.rollback()
            raise
        finally:
            db.close()

    def setUp(self):
        self.sql("TRUNCATE users, works, tags RESTART IDENTITY CASCADE")
        self.sql("INSERT INTO users(username,password_hash,nickname) VALUES (%s,%s,%s),(%s,%s,%s)",
                 ("alice", self.password_hash, "林间", "bob", self.password_hash, "小满"))
        self.sql("""INSERT INTO works(douban_id,title,year,creator,summary,source_url,
                 source_rating,source_rating_count,collected_at) VALUES
                 ('1001','围城',1991,'钱钟书','一部关于生活与选择的小说。',
                 'https://book.douban.com/subject/1001/',9.0,2000,CURRENT_TIMESTAMP),
                 ('1002','乡土中国',2019,'费孝通','关于乡土社会结构的研究。',
                 'https://book.douban.com/subject/1002/',9.2,3000,CURRENT_TIMESTAMP)""")
        self.sql("INSERT INTO tags(name) VALUES ('小说'),('社会学'),('中国文学')")
        self.sql("INSERT INTO work_tags(work_id,tag_id) VALUES (1,1),(1,3),(2,2)")
        self.alice, self.alice_token = self.login("alice")
        self.bob, self.bob_token = self.login("bob")
        self.guest = self.app.test_client()

    def status(self, response):
        self.assertIs(response.json["ok"], 200 <= response.status_code < 300)
        if response.status_code >= 400:
            error = response.json["error"]
            codes = {
                400: {"invalid_input", "csrf_failed", "no_comment", "own_review", "self_follow", "invalid_data", "http_400"},
                401: {"login_required", "invalid_credentials"}, 403: {"forbidden"}, 404: {"not_found", "http_404"},
                409: {"review_changed", "duplicate", "related_record_missing"}, 413: {"http_413"},
                500: {"database_error"},
            }
            self.assertIn(error["code"], codes[response.status_code])
            self.assertIsInstance(error["fields"], dict)
            self.assertTrue(error["message"].strip())
            for field, message in error["fields"].items():
                self.assertRegex(field, r"^[a-z][a-z_]*$")
                self.assertTrue(message.strip())
        return response.status_code

    def data(self, response):
        """成功查询的状态码、分页和评分统计必须与返回内容一致。"""
        self.assertEqual(self.status(response), 200)
        payload = response.json
        data = payload["data"]

        def check(value):
            if isinstance(value, list):
                for item in value:
                    check(item)
            if not isinstance(value, dict):
                return
            if "per_page" in value or "pages" in value:
                total, page = value["total"], value["page"]
                self.assertGreaterEqual(total, 0)
                self.assertGreaterEqual(page, 1)
                self.assertEqual(value["per_page"], 12)
                self.assertEqual(value["pages"], (total + 11) // 12)
                self.assertEqual(len(value["items"]), max(0, min(12, total - 12 * (page - 1))))
            if "star_counts" in value or "average_rating" in value:
                counts = value["star_counts"]
                self.assertEqual(set(counts), set("12345"))
                for count in counts.values():
                    self.assertIs(type(count), int)
                    self.assertGreaterEqual(count, 0)
                total = sum(counts.values())
                self.assertEqual(value["rating_count"], total)
                if total:
                    mean = Decimal(sum(int(star) * n for star, n in counts.items())) / total
                    self.assertEqual(value["average_rating"], float(mean.quantize(Decimal("0.01"), ROUND_HALF_UP)))
                    self.assertEqual(value["display_score"], float((2 * mean).quantize(Decimal("0.1"), ROUND_HALF_UP)))
                else:
                    self.assertIsNone(value["average_rating"])
                    self.assertIsNone(value["display_score"])
            for item in value.values():
                check(item)

        check(data)
        return data

    def session(self, client):
        response = client.get("/api/session")
        self.assertEqual(self.status(response), 200)
        return self.data(response)

    def login(self, username):
        client = self.app.test_client()
        token = self.session(client)["csrf_token"]
        response = client.post("/api/auth/login", json={"username": username, "password": PASSWORD},
                               headers={"X-CSRF-Token": token})
        self.assertEqual(self.status(response), 200, response.json)
        data = self.data(response)
        self.assertEqual(data["user"]["username"], username)
        return client, data["csrf_token"]

    def mutate(self, client, token, method, path, payload=None, expected=200):
        response = client.open(path, method=method, json={} if payload is None else payload,
                               headers={"X-CSRF-Token": token})
        self.assertEqual(self.status(response), expected, response.json)
        if expected >= 400:
            return response.json["error"]

        data = response.json["data"]
        parts = path.split("/")
        if path.endswith("/status"):
            self.assertEqual(data["status"], payload["status"] if method == "PUT" else None)
        elif path.endswith("/like"):
            self.assertIs(data["liked_by_me"], method == "POST")
        elif path.endswith("/follow"):
            self.assertEqual(str(data["id"]), parts[-2])
            self.assertIs(data["is_following"], method == "POST")
        elif method == "DELETE":
            self.assertIs(data["deleted"], True)
        elif path.endswith("/review"):
            self.assertEqual(str(data["work_id"]), parts[-2])
            self.assertEqual(data["rating"], payload["rating"])
            self.assertEqual(data["body"], payload.get("body", "").strip())
            account = {self.alice: (1, "alice"), self.bob: (2, "bob")}
            self.assertEqual((data["user_id"], data["username"]), account[client])
        elif path.endswith("/items"):
            self.assertIs(data["added"], True)
        elif path == "/api/lists":
            self.assertEqual(data["name"], payload["name"].strip())
            self.assertEqual(data["description"], payload.get("description", "").strip())
            self.assertIs(data["is_owner"], True)
            self.assertEqual(data["item_count"], 0)
        elif path in ("/api/auth/login", "/api/auth/register"):
            self.assertEqual(data["user"]["username"], payload["username"])
            if "nickname" in payload:
                self.assertEqual(data["user"]["nickname"], payload["nickname"])
        return data

    def invalid_field(self, method, path, payload, field):
        error = self.mutate(self.alice, self.alice_token, method, path, payload, expected=400)
        self.assertEqual(error["code"], "invalid_input")
        self.assertIn(field, error["fields"])

    def invalid_query(self, response, field):
        self.assertEqual(self.status(response), 400)
        self.assertEqual(response.json["error"]["code"], "invalid_input")
        self.assertIn(field, response.json["error"]["fields"])

    def review(self, client=None, token=None, work_id=1, rating=4, body="人物写得很生动。"):
        return self.mutate(client or self.alice, token or self.alice_token, "PUT",
                           f"/api/works/{work_id}/review", {"rating": rating, "body": body})

    def new_list(self):
        return self.mutate(self.alice, self.alice_token, "POST", "/api/lists",
                           {"name": "周末阅读", "description": "慢慢读完的几本书。"}, expected=201)

    def assert_db_rejects(self, statement, params=(), state="23514"):
        with self.assertRaises(pg8000.dbapi.DatabaseError) as caught:
            self.sql(statement, params)
        self.assertEqual(caught.exception.args[0].get("C"), state)

    def test_01_public_browse_search_and_tags(self):
        """访客可以同时按作品名称和标签筛选。"""
        def catalog(url, expected_ids):
            page = self.data(self.guest.get(url))
            self.assertEqual([item["id"] for item in page["items"]], expected_ids)
            self.assertEqual((page["total"], page["page"], page["pages"], page["per_page"]),
                             (len(expected_ids), 1, int(bool(expected_ids)), 12))
            return page

        all_data = catalog("/api/works", [2, 1])
        self.assertEqual(len(all_data["tags"]), 3)
        catalog("/api/works?q=围&tag=1", [1])
        catalog("/api/works?q=围&tag=2", [])
        self.sql("""INSERT INTO works(kind,douban_id,title,year,creator,summary,source_url,
                    source_rating,source_rating_count,collected_at) VALUES
                    ('movie','1001','测试电影',2025,'导演甲','模拟简介。',
                    'https://movie.douban.com/subject/1001/',8.1,100,CURRENT_TIMESTAMP)""")
        self.sql("INSERT INTO tags(name) VALUES ('剧情')")
        self.sql("INSERT INTO work_tags(work_id,tag_id) VALUES (3,1),(3,4)")
        movie = catalog("/api/works?kind=movie&q=未命中", [])
        self.assertEqual({tag["id"] for tag in movie["tags"]}, {1, 4})
        books = catalog("/api/works?kind=book", [2, 1])
        self.assertEqual({tag["id"] for tag in books["tags"]}, {1, 2, 3})
        self.assertEqual(catalog("/api/works?kind=music", [])["tags"], [])
        title = "长标题" * 66 + "终章"
        self.sql("UPDATE works SET title=%s WHERE id=3", (title,))
        exact = self.data(self.guest.get("/api/works", query_string={"q": title}))
        self.assertEqual([row["id"] for row in exact["items"]], [3])
        self.assertEqual((exact["total"], exact["page"], exact["pages"], exact["per_page"]), (1, 1, 1, 12))
        self.invalid_query(self.guest.get("/api/works", query_string={"q": title + "外"}), "q")
        catalog("/api/works?kind=movie&tag=1", [3])
        catalog("/api/works?kind=book&tag=1", [1])
        catalog("/api/works?kind=book&tag=4", [])

    def test_02_source_and_site_statistics_are_separate(self):
        """没有站内评价时，即使作品已有豆瓣评分，站内评分人数和各星级人数也都为零。"""
        work = self.data(self.guest.get("/api/works/1"))["work"]
        self.assertEqual(float(work["source_rating"]), 9.0)
        self.assertEqual(work["source_rating_count"], 2000)
        self.assertEqual(work["rating_count"], 0)
        self.assertIsNone(work["average_rating"])
        self.assertIsNone(work["display_score"])
        self.assertEqual(work["star_counts"], {"1": 0, "2": 0, "3": 0, "4": 0, "5": 0})

    def test_03_register_login_logout(self):
        """注册后自动登录。退出后当前会话没有登录用户，使用正确密码可以重新登录。"""
        client = self.app.test_client()
        token = self.session(client)["csrf_token"]
        data = self.mutate(client, token, "POST", "/api/auth/register",
                           {"username": "reader_3", "nickname": "用户丙", "password": PASSWORD}, expected=201)
        self.assertEqual(data["user"]["username"], "reader_3")
        self.assertNotEqual(data["csrf_token"], token)
        self.assertNotIn("password", json.dumps(data))
        self.assertEqual(self.session(client)["user"], data["user"])
        previous_token = data["csrf_token"]
        data = self.mutate(client, previous_token, "POST", "/api/auth/logout")
        self.assertIsNone(data["user"])
        self.assertNotEqual(data["csrf_token"], previous_token)
        self.assertIsNone(self.session(client)["user"])
        relogged = self.mutate(client, data["csrf_token"], "POST", "/api/auth/login",
                               {"username": "reader_3", "password": PASSWORD})
        self.assertNotEqual(relogged["csrf_token"], data["csrf_token"])
        self.assertEqual(self.session(client)["user"]["username"], "reader_3")
        self.assertEqual(relogged["user"]["nickname"], "用户丙")
        stored, created = self.sql(
            "SELECT password_hash, created_at FROM users WHERE username='reader_3'", fetch=True)[0]
        self.assertNotEqual(stored, PASSWORD)
        self.assertTrue(check_password_hash(stored, PASSWORD))
        profile = self.data(client.get(f"/api/users/{relogged['user']['id']}"))["user"]
        self.assertIsNotNone(created.tzinfo)
        self.assertEqual(profile["created_at"], created.isoformat())
        self.assertEqual((profile["id"], profile["username"], profile["nickname"]),
                         (relogged["user"]["id"], "reader_3", "用户丙"))

    def test_04_duplicate_and_invalid_registration(self):
        """用户名区分大小写。重复的用户名、空昵称和不符合要求的密码均无法通过注册。"""
        token = self.session(self.guest)["csrf_token"]
        error = self.mutate(self.guest, token, "POST", "/api/auth/register",
                            {"username": "alice", "nickname": "同名", "password": PASSWORD}, expected=409)
        self.assertEqual(error["code"], "duplicate")
        self.assertIn("username", error["fields"])
        for payload in [{"username": "new_user", "nickname": "  ", "password": PASSWORD},
                        {"username": "new_user", "nickname": "用户", "password": "123"}]:
            self.mutate(self.guest, token, "POST", "/api/auth/register", payload, expected=400)
        self.assertEqual(self.sql("SELECT count(*) FROM users", fetch=True)[0][0], 2)

        other_password = secrets.token_urlsafe(24)
        data = self.mutate(self.guest, token, "POST", "/api/auth/register",
                           {"username": "Alice", "nickname": "用户", "password": other_password}, expected=201)
        self.assertEqual(data["user"]["username"], "Alice")
        self.assertNotEqual(data["user"]["id"], self.session(self.alice)["user"]["id"])
        client = self.app.test_client()
        csrf = self.session(client)["csrf_token"]
        for name, password in [("ALICE", other_password), ("alice", other_password), ("Alice", PASSWORD)]:
            error = self.mutate(client, csrf, "POST", "/api/auth/login",
                                {"username": name, "password": password}, expected=401)
            self.assertEqual(error["code"], "invalid_credentials")
            self.assertIsNone(self.session(client)["user"])
        logged = self.mutate(client, csrf, "POST", "/api/auth/login",
                             {"username": "Alice", "password": other_password})
        self.assertEqual(logged["user"]["id"], data["user"]["id"])
        self.assertEqual(self.session(self.login("alice")[0])["user"]["username"], "alice")

        # 用户搜索忽略大小写，但关注关系必须落在选中的账号上。
        matches = self.data(self.bob.get("/api/users", query_string={"q": "ALICE"}))
        ids = {user["username"]: user["id"] for user in matches["items"]}
        self.assertEqual(matches["total"], 2)
        self.assertEqual(ids, {"alice": self.session(self.alice)["user"]["id"], "Alice": data["user"]["id"]})
        self.mutate(self.bob, self.bob_token, "POST", f"/api/users/{ids['Alice']}/follow")
        bob_id = self.session(self.bob)["user"]["id"]
        following = self.data(self.bob.get(f"/api/users/{bob_id}/following"))
        self.assertEqual([(user["id"], user["username"], user["is_following"])
                          for user in following["items"]], [(ids["Alice"], "Alice", True)])

    def test_05_wrong_password_and_csrf(self):
        """密码错误时无法登录。提交评价时缺少 CSRF 令牌或令牌无效，数据库都不会保存评价。"""
        token = self.session(self.guest)["csrf_token"]
        error = self.mutate(self.guest, token, "POST", "/api/auth/login",
                            {"username": "alice", "password": "incorrect"}, expected=401)
        self.assertEqual(error["code"], "invalid_credentials")
        self.assertIsNone(self.session(self.guest)["user"])
        session = self.mutate(self.guest, self.session(self.guest)["csrf_token"], "POST", "/api/auth/login",
                              {"username": "alice", "password": PASSWORD})
        self.assertEqual(session["user"]["username"], "alice")
        self.assertEqual(self.session(self.guest)["user"], session["user"])
        missing = self.guest.put("/api/works/1/review", json={"rating": 5})
        self.assertEqual(self.status(missing), 400)
        self.assertEqual(missing.json["error"]["code"], "csrf_failed")
        forged = self.mutate(self.guest, "forged", "PUT", "/api/works/1/review", {"rating": 5}, expected=400)
        self.assertEqual(forged["code"], "csrf_failed")
        self.assertEqual(self.sql("SELECT count(*) FROM reviews", fetch=True)[0][0], 0)

    def test_06_guest_cannot_write(self):
        """访客可读公开豆列与短评，不能写入数据或读取关注动态。"""
        review = self.review()
        booklist = self.new_list()
        list_url = f"/api/lists/{booklist['id']}"
        self.mutate(self.alice, self.alice_token, "POST", list_url + "/items",
                    {"work_id": 1, "recommendation": "适合周末慢读。"}, expected=201)
        token = self.session(self.guest)["csrf_token"]
        reviews = self.guest.get("/api/works/1/reviews")
        shared = self.guest.get(list_url)
        self.assertEqual((self.status(reviews), self.status(shared)), (200, 200))
        self.assertEqual(self.data(reviews)["items"][0]["body"], review["body"])
        self.assertEqual(self.data(shared)["items"][0]["recommendation"], "适合周末慢读。")

        # 每次拒绝后单独核对，防止后续取消点赞掩盖前一次写入。
        before = self.guest.stored_rows()
        like_url = f"/api/reviews/{review['id']}/like"
        for method, path, payload in [
            ("PUT", "/api/works/1/review", {"rating": 5}),
            ("PUT", "/api/works/1/status", {"status": "wish"}),
            ("POST", "/api/lists", {"name": "未登录豆列"}),
            ("POST", like_url, {}),
            ("DELETE", like_url, {}),
            ("POST", "/api/users/1/follow", {}),
        ]:
            with self.subTest(method=method, path=path):
                error = self.mutate(self.guest, token, method, path, payload, expected=401)
                self.assertEqual(error["code"], "login_required")
                self.assertEqual(self.guest.stored_rows(), before)
        feed = self.guest.get("/api/feed")
        self.assertEqual(self.status(feed), 401)
        self.assertEqual(feed.json["error"]["code"], "login_required")
        self.assertEqual(self.data(self.guest.get("/api/works/1/reviews")), self.data(reviews))
        self.assertEqual(self.data(self.guest.get(list_url)), self.data(shared))
        counts = self.sql("""SELECT (SELECT count(*) FROM reviews), (SELECT count(*) FROM work_statuses),
                                    (SELECT count(*) FROM lists), (SELECT count(*) FROM follows),
                                    (SELECT count(*) FROM review_likes), (SELECT count(*) FROM list_items)""", fetch=True)
        self.assertEqual(tuple(counts[0]), (1, 0, 1, 0, 0, 1))
        self.assertEqual(self.sql("SELECT rating FROM reviews", fetch=True)[0][0], 4)

    def test_07_review_create_update_delete_statistics(self):
        """新增、修改或删除评分后，核对平均分、评分人数和各星级人数。"""
        def assert_stats(average, count, stars):
            detail = self.data(self.guest.get("/api/works/1"))
            self.assertIsNone(detail["own_review"])
            work = detail["work"]
            self.assertEqual((work["id"], work["title"]), (1, "围城"))
            self.assertEqual((work["source_rating"], work["source_rating_count"]), (9.0, 2000))
            self.assertEqual((work["average_rating"], work["rating_count"]), (average, count))
            self.assertEqual(work["display_score"], None if average is None else 2 * average)
            self.assertEqual(work["star_counts"], {str(i): n for i, n in enumerate(stars, 1)})

        first = self.review(rating=5)
        assert_stats(5, 1, [0, 0, 0, 0, 1])
        self.review(self.bob, self.bob_token, rating=3)
        assert_stats(4, 2, [0, 0, 1, 0, 1])
        changed = self.review(rating=1, body="重新读后调整评分。")
        self.assertEqual(changed["id"], first["id"])
        public = self.data(self.guest.get("/api/works/1/reviews"))["items"]
        self.assertCountEqual([(r["work_id"], r["user_id"], r["rating"]) for r in public],
                              [(1, 1, 1), (1, 2, 3)])
        self.assertEqual([(r["rating"], r["body"]) for r in public if r["id"] == first["id"]],
                         [(1, "重新读后调整评分。")])
        self.assertEqual(self.sql("SELECT count(*) FROM reviews", fetch=True)[0][0], 2)
        assert_stats(2, 2, [1, 0, 1, 0, 0])
        self.mutate(self.alice, self.alice_token, "DELETE", "/api/works/1/review")
        assert_stats(3, 1, [0, 0, 1, 0, 0])
        self.mutate(self.bob, self.bob_token, "DELETE", "/api/works/1/review")
        assert_stats(None, 0, [0, 0, 0, 0, 0])

    def test_08_review_input_boundaries(self):
        """拒绝非法分值、布尔值、小数、错误类型及超长短评。"""
        for value in [0, 6, -1, True, 3.5, "5", None, [], {}]:
            self.invalid_field("PUT", "/api/works/1/review", {"rating": value, "body": "内容"}, "rating")
        for body in ["字" * 1001, [], 12, None]:
            self.invalid_field("PUT", "/api/works/1/review", {"rating": 4, "body": body}, "body")
        self.assertEqual(self.sql("SELECT count(*) FROM reviews", fetch=True)[0][0], 0)
        review = self.review(rating=1, body="字" * 1000)
        self.assertEqual(review["body"], "字" * 1000)
        rows = self.sql("SELECT user_id,work_id,rating,body FROM reviews", fetch=True)
        self.assertEqual([tuple(row) for row in rows], [(1, 1, 1, "字" * 1000)])

    def test_09_status_personal_records_and_clear(self):
        """用户可以更改或取消状态标记。删除评价不影响标记和豆列。"""
        self.mutate(self.alice, self.alice_token, "PUT", "/api/works/1/status", {"status": "wish"})
        self.assertEqual(self.data(self.alice.get("/api/works/1"))["status"], "wish")
        self.mutate(self.alice, self.alice_token, "PUT", "/api/works/1/status", {"status": "doing"})
        self.assertEqual(self.data(self.alice.get("/api/works/1"))["status"], "doing")
        self.mutate(self.alice, self.alice_token, "PUT", "/api/works/1/status", {"status": "done"})
        self.assertEqual(self.data(self.alice.get("/api/works/1"))["status"], "done")
        self.review()
        created = self.new_list()
        profile = self.data(self.alice.get("/api/users/1"))
        self.assertEqual([(s["work"]["id"], s["status"]) for s in profile["statuses"]], [(1, "done")])
        self.assertEqual(profile["reviews"]["total"], 1)
        review = profile["reviews"]["items"][0]
        self.assertEqual((review["work_id"], review["rating"], review["body"]), (1, 4, "人物写得很生动。"))
        self.assertEqual(profile["lists"], [created])
        self.mutate(self.alice, self.alice_token, "DELETE", "/api/works/1/review")
        profile = self.data(self.alice.get("/api/users/1"))
        self.assertEqual(profile["reviews"]["total"], 0)
        self.assertEqual([(s["work"]["id"], s["status"]) for s in profile["statuses"]], [(1, "done")])
        self.assertEqual(profile["lists"], [created])
        self.mutate(self.alice, self.alice_token, "DELETE", "/api/works/1/status")
        self.assertIsNone(self.data(self.alice.get("/api/works/1"))["status"])
        self.mutate(self.alice, self.alice_token, "PUT", "/api/works/1/status", {"status": "unknown"}, expected=400)
        profile = self.data(self.alice.get("/api/users/1"))
        self.assertEqual(profile["statuses"], [])
        self.assertEqual(profile["lists"], [created])
        self.assertEqual(profile["reviews"]["total"], 0)

    def test_10_reviews_include_all_users_and_owner_isolation(self):
        """访客可以看到不同用户的短评。用户删除自己的评价不影响其他人的评价。"""
        first = self.review(body="甲的短评")
        self.review(self.bob, self.bob_token, rating=2, body="乙的短评")
        items = self.data(self.guest.get("/api/works/1/reviews"))["items"]
        self.assertCountEqual([(r["username"], r["body"]) for r in items], [("alice", "甲的短评"), ("bob", "乙的短评")])
        self.mutate(self.bob, self.bob_token, "DELETE", "/api/works/1/review")
        self.assertEqual(self.data(self.alice.get("/api/works/1"))["own_review"], first)
        remaining = self.data(self.guest.get("/api/works/1/reviews"))["items"]
        self.assertEqual(remaining, [first])

    def test_11_like_unlike_and_cascade(self):
        """重复点赞不增加点赞数。取消点赞和删除评价会移除对应的点赞记录。"""
        review = self.review()
        self.mutate(self.bob, self.bob_token, "POST", "/api/users/1/follow")
        following = self.data(self.bob.get("/api/users/2/following"))["items"]
        self.assertEqual([u["id"] for u in following], [1])
        self.assertEqual(review["like_count"], 0)
        like = f"/api/reviews/{review['id']}/like"
        def check_likes(present):
            likes = self.sql("SELECT user_id,review_id FROM review_likes", fetch=True)
            self.assertEqual([tuple(row) for row in likes], [(2, review["id"])] if present else [])

        self.assertEqual(self.mutate(self.bob, self.bob_token, "POST", like)["like_count"], 1)
        check_likes(True)
        self.assertEqual(self.review(body="")["like_count"], 0)
        rows = self.sql("SELECT id,rating,body FROM reviews", fetch=True)
        self.assertEqual([tuple(row) for row in rows], [(review["id"], 4, "")])
        check_likes(False)
        self.assertEqual(self.data(self.bob.get("/api/users/2/following"))["items"], following)
        rejected = self.mutate(self.bob, self.bob_token, "POST", like, expected=400)
        self.assertEqual(rejected["code"], "no_comment")
        self.assertEqual(self.review()["like_count"], 0)
        path = f"/api/reviews/{review['id']}/like"
        error = self.mutate(self.alice, self.alice_token, "POST", path, expected=400)
        self.assertEqual(error["code"], "own_review")
        check_likes(False)
        data = self.mutate(self.bob, self.bob_token, "POST", path)
        self.assertEqual((data["like_count"], data["liked_by_me"]), (1, True))
        error = self.mutate(self.bob, self.bob_token, "POST", path, expected=409)
        self.assertEqual(error["code"], "duplicate")
        check_likes(True)
        data = self.mutate(self.bob, self.bob_token, "DELETE", path)
        self.assertEqual((data["like_count"], data["liked_by_me"]), (0, False))
        check_likes(False)
        self.assertEqual(self.mutate(self.bob, self.bob_token, "DELETE", path), data)
        restored = self.mutate(self.bob, self.bob_token, "POST", path)
        self.assertEqual(restored["like_count"], 1)
        check_likes(True)
        self.mutate(self.alice, self.alice_token, "DELETE", "/api/works/1/review")
        check_likes(False)
        self.assertEqual(self.data(self.bob.get("/api/users/2/following"))["items"], following)

    def test_12_follow_unfollow_followers_and_feed(self):
        """核对关注列表、粉丝列表和动态，确认用户不能重复关注同一人或关注自己。"""
        self.review(self.bob, self.bob_token, rating=3, body="刚刚读完。")
        self.assertEqual(self.data(self.alice.get("/api/feed"))["total"], 0)
        self.mutate(self.alice, self.alice_token, "POST", "/api/users/2/follow")
        duplicate = self.mutate(self.alice, self.alice_token, "POST", "/api/users/2/follow", expected=409)
        self.assertEqual(duplicate["code"], "duplicate")
        own = self.mutate(self.alice, self.alice_token, "POST", "/api/users/1/follow", expected=400)
        self.assertEqual(own["code"], "self_follow")
        following = self.data(self.alice.get("/api/users/1/following"))
        followers = self.data(self.bob.get("/api/users/2/followers"))
        self.assertEqual([(u["id"], u["username"]) for u in following["items"]], [(2, "bob")])
        self.assertIs(following["items"][0]["is_following"], True)
        self.assertEqual([(u["id"], u["username"]) for u in followers["items"]], [(1, "alice")])
        feed = self.data(self.alice.get("/api/feed"))
        self.assertEqual(feed["total"], 1)
        self.assertEqual((feed["items"][0]["work_id"], feed["items"][0]["work_title"]), (1, "围城"))
        self.assertEqual(feed["items"][0]["username"], "bob")
        self.assertEqual((feed["items"][0]["rating"], feed["items"][0]["body"]), (3, "刚刚读完。"))
        self.review(work_id=2, rating=1, body="自己的评价不应出现在关注动态里。")
        self.review(self.bob, self.bob_token, work_id=2, rating=4, body="重读了乡土社会这一章。")
        self.sql("INSERT INTO users(username,password_hash,nickname) VALUES ('carol','hash','丙')")
        self.sql("INSERT INTO reviews(user_id,work_id,rating,body) VALUES (3,1,2,'丙的短评')")

        def recent():
            rows = self.data(self.alice.get("/api/feed"))["items"]
            self.assertEqual([r["user_id"] for r in rows], [2] * len(rows))
            return [(r["work_id"], r["rating"], r["body"]) for r in rows]

        second = (2, 4, "重读了乡土社会这一章。")
        self.assertEqual(recent(), [second, (1, 3, "刚刚读完。")])
        self.review(self.bob, self.bob_token, rating=5, body="重读后更喜欢了。")
        self.assertEqual(recent(), [(1, 5, "重读后更喜欢了。"), second])
        self.mutate(self.bob, self.bob_token, "DELETE", "/api/works/1/review")
        self.assertEqual(recent(), [second])
        self.mutate(self.alice, self.alice_token, "DELETE", "/api/users/2/follow")
        self.assertEqual(self.data(self.alice.get("/api/feed"))["total"], 0)
        self.assertEqual(self.data(self.alice.get("/api/users/1/following"))["items"], [])
        self.assertEqual(self.data(self.bob.get("/api/users/2/followers"))["items"], [])
        public = self.data(self.alice.get("/api/works/2/reviews"))["items"]
        self.assertEqual([(r["work_id"], r["rating"], r["body"]) for r in public if r["user_id"] == 2],
                         [second])

    def test_13_list_management_and_foreign_owner_permissions(self):
        """创建者可以添加作品并填写推荐语、移除作品或删除豆列，其他用户只能查看。"""
        booklist = self.new_list()
        path = f"/api/lists/{booklist['id']}"
        self.mutate(self.alice, self.alice_token, "POST", path + "/items",
                    {"work_id": 1, "recommendation": "适合周末慢读。"}, expected=201)
        shared = self.data(self.bob.get(path))
        self.assertEqual(shared["items"][0]["recommendation"], "适合周末慢读。")
        created = self.sql("SELECT created_at FROM lists WHERE id=%s", (booklist["id"],), fetch=True)[0][0]
        self.assertIsNotNone(created.tzinfo)
        for item in (booklist, shared["list"]):
            self.assertEqual(item["name"], "周末阅读")
            self.assertEqual(item["description"], "慢慢读完的几本书。")
            self.assertEqual(item["created_at"], created.isoformat())
        duplicate = self.mutate(self.alice, self.alice_token, "POST", path + "/items",
                                {"work_id": 1, "recommendation": "重复"}, expected=409)
        self.assertEqual(duplicate["code"], "duplicate")
        self.mutate(self.bob, self.bob_token, "POST", path + "/items",
                    {"work_id": 2, "recommendation": "越权"}, expected=403)
        self.mutate(self.bob, self.bob_token, "DELETE", path + "/items/1", expected=403)
        self.mutate(self.bob, self.bob_token, "DELETE", path, expected=403)
        self.assertEqual(self.data(self.bob.get(path)), shared)
        self.mutate(self.alice, self.alice_token, "DELETE", path + "/items/1")
        self.assertEqual(self.data(self.alice.get(path))["items"], [])
        self.mutate(self.alice, self.alice_token, "DELETE", path)
        self.assertEqual(self.status(self.alice.get(path)), 404)

    def test_14_list_recommendation_required_and_fields_limited(self):
        """空豆列名、超长字段、非法作品ID及空推荐语均不能保存。"""
        for payload in [{"name": " "}, {"name": "字" * 81}, {"name": "读书", "description": "字" * 1001}]:
            self.invalid_field("POST", "/api/lists", payload, "description" if "description" in payload else "name")
        self.assertEqual(self.sql("SELECT count(*) FROM lists", fetch=True)[0][0], 0)
        path = f"/api/lists/{self.new_list()['id']}/items"
        for payload in [{"work_id": 1, "recommendation": " "},
                        {"work_id": 1, "recommendation": "字" * 501},
                        {"work_id": True, "recommendation": "布尔ID"}]:
            self.invalid_field("POST", path, payload, "work_id" if payload["work_id"] is True else "recommendation")
        self.assertEqual(self.sql("SELECT count(*) FROM list_items", fetch=True)[0][0], 0)

    def test_15_ranking_uses_site_average(self):
        """高分榜按站内平均分排序，豆瓣评分和豆瓣评分人数不影响排名。"""
        self.review(work_id=1, rating=5)
        self.review(work_id=2, rating=2)
        items = self.data(self.guest.get("/api/works?sort=rating"))["items"]
        self.assertEqual([w["id"] for w in items], [1, 2])
        self.assertEqual([float(w["source_rating"]) for w in items], [9.0, 9.2])
        self.assertEqual([(w["rating_count"], w["average_rating"]) for w in items], [(1, 5), (1, 2)])
        self.review(work_id=1, rating=1)
        items = self.data(self.guest.get("/api/works?sort=rating"))["items"]
        self.assertEqual([w["id"] for w in items], [2, 1])
        self.assertEqual([(w["rating_count"], w["average_rating"]) for w in items], [(1, 2), (1, 1)])

    def test_16_missing_resources_and_bad_pagination(self):
        """不存在的资源、非法分页和类型给出明确错误。"""
        for path in ["/api/works/9999", "/api/users/9999", "/api/lists/9999"]:
            self.assertEqual(self.status(self.guest.get(path)), 404)
        for endpoint in ["/api/works", "/api/users", "/api/lists", "/api/works/1/reviews"]:
            for page in ["0", "-1", "abc", "1.5"]:
                self.invalid_query(self.guest.get(endpoint + "?page=" + page), "page")
        self.mutate(self.alice, self.alice_token, "PUT", "/api/works/9999/review", {"rating": 4}, expected=404)
        self.mutate(self.alice, self.alice_token, "POST", "/api/reviews/9999/like", expected=404)

    def test_17_sql_injection_and_literal_keyword(self):
        """搜索关键词按参数处理，SQL片段不会改变查询结构。"""
        keyword = "' OR 1=1 --"
        def search(term):
            return self.data(self.guest.get("/api/works", query_string={"q": term}))

        self.assertEqual(search(keyword)["total"], 0)
        # 1 号书只含前缀，2 号书包含整个关键词。
        self.sql("UPDATE works SET title=%s WHERE id=1", (f"片段 {keyword[:-1]} 示例",))
        self.sql("UPDATE works SET title=%s WHERE id=2", (f"片段 {keyword} 示例",))
        self.assertEqual([item["id"] for item in search(keyword)["items"]], [2])
        for symbol in ("%", "_", "\\"):
            with self.subTest(symbol=symbol):
                self.sql("UPDATE works SET title=%s WHERE id=2", (f"上篇{symbol}下篇",))
                matches = search(symbol)
                self.assertEqual(matches["total"], 1)
                self.assertEqual([item["id"] for item in matches["items"]], [2])
        self.assertEqual(self.sql("SELECT count(*) FROM users", fetch=True)[0][0], 2)

    def test_18_bad_json_and_large_request(self):
        """非对象JSON、非法JSON及过大请求不产生服务器异常或写入。"""
        # 即使未超过 64 KiB，嵌套过深的 JSON 也可能使解析器触发递归限制。
        nested = '{"rating":4,"body":' + "[" * 24000 + "]" * 24000 + "}"
        invalid = [json.dumps(body) for body in ([], "text", 123, None)]
        for body in [*invalid, "{broken", nested]:
            response = self.alice.put("/api/works/1/review", data=body,
                                      content_type="application/json", headers={"X-CSRF-Token": self.alice_token})
            self.assertEqual(self.status(response), 400)
            self.assertEqual(response.json["error"]["code"], "invalid_input")
        response = self.alice.put("/api/works/1/review", json={"rating": 4, "body": "字" * 70000},
                                  headers={"X-CSRF-Token": self.alice_token})
        self.assertEqual(self.status(response), 413)
        self.assertEqual(self.sql("SELECT count(*) FROM reviews", fetch=True)[0][0], 0)

    def test_19_database_rating_and_unique_constraints(self):
        """直接执行 SQL 时，数据库也会拒绝超出范围的评分和重复评分。"""
        for rating in [0, 6]:
            self.assert_db_rejects("INSERT INTO reviews(user_id,work_id,rating) VALUES(1,1,%s)", (rating,))
        original = self.review()
        self.assert_db_rejects("INSERT INTO reviews(user_id,work_id,rating) VALUES(1,1,3)", state="23505")
        rows = self.sql("SELECT id,user_id,work_id,rating FROM reviews", fetch=True)
        self.assertEqual([tuple(row) for row in rows], [(original["id"], 1, 1, 4)])

    def test_20_database_follow_like_and_foreign_key_constraints(self):
        """直接执行 SQL，验证数据库能否拒绝重复关注、关注自己、重复点赞和无效的外键引用。"""
        review = self.review()
        self.sql("INSERT INTO follows VALUES (1,2,CURRENT_TIMESTAMP)")
        invalid = [("INSERT INTO follows VALUES (1,2,CURRENT_TIMESTAMP)", (), "23505"),
                   ("INSERT INTO follows VALUES (1,1,CURRENT_TIMESTAMP)", (), "23514"),
                   ("INSERT INTO reviews(user_id,work_id,rating) VALUES(999,1,4)", (), "23503")]
        self.sql("INSERT INTO review_likes(user_id,review_id) VALUES(2,%s)", (review["id"],))
        invalid.append(("INSERT INTO review_likes(user_id,review_id) VALUES(2,%s)", (review["id"],), "23505"))
        for statement, params, state in invalid:
            self.assert_db_rejects(statement, params, state)

    def test_21_database_null_and_required_constraints(self):
        """检查数据库对空值和仅含空格的文本分别执行哪些约束。"""
        for statement, state in [("INSERT INTO tags(name) VALUES(NULL)", "23502"),
                          ("INSERT INTO tags(name) VALUES('  ')", "23514"),
                          ("INSERT INTO users(username,password_hash,nickname) VALUES('abc','hash',' ')", "23514")]:
            self.assert_db_rejects(statement, state=state)
        listing = self.new_list()
        self.assert_db_rejects("INSERT INTO list_items(list_id,work_id,recommendation) VALUES(%s,1,' ')", (listing["id"],))

    def test_22_pagination_stability_and_count(self):
        """多页列表总数正确、页间没有重复、最后一页可正常读取。"""
        self.sql("""INSERT INTO works(douban_id,title,year,creator,summary,source_url,
                 source_rating,source_rating_count,collected_at)
                 SELECT 'test-'||g,'分页图书'||g,2000,'作者','简介','https://book.douban.com/',
                 8.0,10,CURRENT_TIMESTAMP FROM generate_series(1,25) g""")
        first = self.data(self.guest.get("/api/works?page=1"))
        self.assertEqual(first["total"], 27)
        self.assertEqual(first["page"], 1)
        seen = []
        for page in range(1, first["pages"] + 1):
            data = self.data(self.guest.get(f"/api/works?page={page}"))
            self.assertEqual((data["total"], data["page"]), (27, page))
            if page == 1:
                self.assertEqual(data["items"], first["items"])
            seen.extend(w["id"] for w in data["items"])
        self.assertEqual(seen, [2, *range(27, 2, -1), 1])  # 2019 年、2000 年（编号降序）、1991 年
        self.check_same_title_pages()

    def test_23_invalid_unicode_and_csrf_are_client_errors(self):
        """非法Unicode代理字符与非ASCII CSRF返回400而不是500。"""
        error = self.mutate(self.alice, "é", "PUT", "/api/works/1/review", {"rating": 4}, expected=400)
        self.assertEqual(error["code"], "csrf_failed")
        error = self.mutate(self.alice, self.alice_token, "PUT", "/api/works/1/review",
                            {"rating": 4, "body": "\ud800"}, expected=400)
        self.assertIn("body", error["fields"])
        token = self.session(self.guest)["csrf_token"]
        error = self.mutate(self.guest, token, "POST", "/api/auth/register",
                            {"username": "new_reader", "nickname": "\ud800", "password": PASSWORD}, expected=400)
        self.assertIn("nickname", error["fields"])
        self.assertEqual(self.sql("SELECT count(*) FROM reviews", fetch=True)[0][0], 0)
        accounts = self.sql("SELECT username FROM users ORDER BY id", fetch=True)
        self.assertEqual([row[0] for row in accounts], ["alice", "bob"])

    def test_24_database_error_mapping(self):
        """提交事务失败时，接口根据 SQLSTATE 返回相应的错误，数据库不保留本次写入。"""
        from unittest.mock import patch
        states = [("23505", 409), ("23503", 409), ("23514", 400), ("23502", 400)]
        for state, expected in states:
            def fail_commit():
                from app.db import get_db
                cur = get_db().cursor()
                cur.execute("SELECT user_id,work_id,rating,body FROM reviews")
                self.assertEqual([tuple(row) for row in cur.fetchall()], [(1, 1, 4, "这次提交应回滚。")])
                cur.close()
                raise pg8000.dbapi.DatabaseError({"C": state})

            with patch("app.api.commit", side_effect=fail_commit) as commit:
                error = self.mutate(self.alice, self.alice_token, "PUT", "/api/works/1/review",
                                    {"rating": 4, "body": "这次提交应回滚。"}, expected=expected)
                code = {"23505": "duplicate", "23503": "related_record_missing"}.get(state, "invalid_data")
                self.assertEqual(error["code"], code)
            commit.assert_called_once_with()
            self.assertEqual(self.sql("SELECT count(*) FROM reviews", fetch=True)[0][0], 0)


        # 写入后、返回结果前出现数据库错误，账号和关注关系也应维持原状。
        from app import api
        original_query = api.query

        def fail_profile(sql, *args, **kwargs):
            if sql.startswith(api.USER_SELECT):
                raise pg8000.dbapi.DatabaseError({"C": "57014"})
            return original_query(sql, *args, **kwargs)

        def failed_request(method, path, body, fault):
            with fault, self.assertLogs(self.app.logger, level="ERROR"):
                response = self.alice.open(path, method=method, json=body,
                                           headers={"X-CSRF-Token": self.alice_token})
            self.assertEqual(self.status(response), 500)
            self.assertEqual(self.session(self.alice), original_session)

        original_session = self.session(self.alice)

        def stored_state():
            return (self.sql("SELECT * FROM users ORDER BY id", fetch=True),
                    self.sql("SELECT follower_id,followed_id,created_at FROM follows "
                             "ORDER BY follower_id,followed_id", fetch=True))

        original = stored_state()
        for action, body in (("register", {"username": "reader_3", "nickname": "丙", "password": PASSWORD}),
                             ("login", {"username": "bob", "password": PASSWORD}), ("logout", {})):
            with self.subTest(action=action):
                failed_request("POST", "/api/auth/" + action, body,
                               patch("app.api.catalog_kinds", side_effect=pg8000.dbapi.DatabaseError({"C": "57014"})))
                self.assertEqual(stored_state(), original)
        for method in ("POST", "DELETE"):
            if method == "DELETE":
                self.mutate(self.alice, self.alice_token, "POST", "/api/users/2/follow")
            before = stored_state()
            expected = [(1, 2)] if method == "DELETE" else []
            self.assertEqual([tuple(row[:2]) for row in before[1]], expected)
            failed_request(method, "/api/users/2/follow", {}, patch("app.api.query", side_effect=fail_profile))
            self.assertEqual(stored_state(), before)

    def test_25_unchanged_review_does_not_bump_feed(self):
        first = self.review()
        second = self.review()
        self.assertEqual(first, second)
        other = self.review(self.bob, self.bob_token)
        self.review()
        detail = self.data(self.alice.get("/api/works/1?review_page=1"))
        self.assertEqual(detail["reviews"]["items"], [other, first])
        self.assertEqual(detail["reviews"]["total"], 2)
        self.assertEqual(detail["reviews"]["total"], detail["work"]["rating_count"])
        self.assertEqual(detail["own_review"], first)
        self.assertEqual(self.status(self.alice.get("/api/works/1?review_page=0")), 400)

    def test_26_rank_before_rounding_to_ten_point_score(self):
        self.sql("""INSERT INTO users(username,password_hash,nickname)
                    SELECT 'member_'||i,'test','用户'||i FROM generate_series(1,21) i""")
        self.sql("""INSERT INTO reviews(user_id,work_id,rating)
                    SELECT id,1,CASE WHEN id=1 THEN 5 ELSE 4 END FROM users WHERE id<=21""")
        self.sql("""INSERT INTO reviews(user_id,work_id,rating)
                    SELECT id,2,CASE WHEN id=1 THEN 5 ELSE 4 END FROM users WHERE id<=20""")
        rows = self.data(self.guest.get("/api/works?sort=rating"))["items"]
        self.assertEqual([w["id"] for w in rows], [2, 1])
        raw = self.sql("SELECT work_id, AVG(rating) FROM reviews GROUP BY work_id ORDER BY work_id", fetch=True)
        self.assertEqual([row[0] for row in raw], [1, 2])
        self.assertAlmostEqual(float(raw[0][1]), 85 / 21)
        self.assertAlmostEqual(float(raw[1][1]), 81 / 20)
        self.assertGreater(raw[1][1], raw[0][1])
        self.assertEqual([w["average_rating"] for w in rows], [4.05, 4.05])
        self.assertEqual([w["display_score"] for w in rows], [8.1, 8.1])
        detail = self.data(self.guest.get("/api/works/1?review_page=2"))
        self.assertEqual(len(detail["reviews"]["items"]), 9)
        self.assertEqual(sum(detail["work"]["star_counts"].values()), 21)

    def test_27_multi_book_list_and_marks(self):
        listing = self.new_list()
        url = f"/api/lists/{listing['id']}"
        for i in [2, 1]:
            self.mutate(self.alice, self.alice_token, "POST", url + "/items",
                        {"work_id": i, "recommendation": f"推荐第{i}本"}, 201)
            self.mutate(self.alice, self.alice_token, "PUT", f"/api/works/{i}/status", {"status":"wish"})
        review = self.review(work_id=2, rating=5)
        other = self.mutate(self.alice, self.alice_token, "POST", "/api/lists",
                            {"name": "社会学入门"}, expected=201)
        other_url = f"/api/lists/{other['id']}"
        recommendation = "从乡土社会看人际交往。"
        self.mutate(self.alice, self.alice_token, "POST", other_url + "/items",
                    {"work_id": 2, "recommendation": recommendation}, expected=201)
        second = self.data(self.bob.get(other_url))
        self.assertEqual([(i["work"]["id"], i["recommendation"]) for i in second["items"]],
                         [(2, recommendation)])
        data = self.data(self.bob.get(url))
        self.assertEqual(data["list"]["item_count"], 2)
        self.assertIs(data["list"]["is_owner"], False)
        self.assertEqual([(i["work"]["id"], i["recommendation"]) for i in data["items"]],
                         [(2, "推荐第2本"), (1, "推荐第1本")])
        marks = self.data(self.alice.get("/api/users/1"))["statuses"]
        self.assertEqual([(r["work"]["id"], r["status"]) for r in marks],
                         [(1, "wish"), (2, "wish")])
        self.assertEqual([r["work"]["rating_count"] for r in marks], [0, 1])
        self.mutate(self.alice, self.alice_token, "DELETE", url+"/items/2")
        remaining = self.data(self.bob.get(url))
        self.assertEqual(remaining["list"]["item_count"], 1)
        self.assertEqual(remaining["items"], data["items"][1:])
        self.assertEqual(self.data(self.bob.get(other_url)), second)
        self.assertEqual(self.data(self.alice.get("/api/works/2"))["own_review"], review)

    def test_28_test_database_guard(self):
        from unittest.mock import patch
        for name in ("contest", "latest", "douban%5Ftest"):
            with patch.dict(os.environ, DATABASE_URL="postgresql://localhost/douban_test",
                            TEST_DATABASE_URL="postgresql://127.0.0.1/"+name):
                with self.assertRaises(RuntimeError):
                    isolated_database()


    def test_29_stale_review_cannot_overwrite_or_delete(self):
        url = "/api/works/1/review"
        headers = {"X-CSRF-Token": self.alice_token, "X-Review-Version": "none"}
        response = self.alice.put(url, json={"rating": 2}, headers=headers)
        first = self.data(response)
        self.assertEqual((first["work_id"], first["rating"], first["body"]), (1, 2, ""))
        conflict = self.alice.put(url, json={"rating": 3}, headers=headers)
        self.assertEqual(self.status(conflict), 409)
        self.assertEqual(conflict.json["error"]["code"], "review_changed")
        self.assertEqual(self.data(self.alice.get("/api/works/1"))["own_review"], first)
        headers["X-Review-Version"] = f"{first['id']}:{first['updated_at']}"
        latest = self.data(self.alice.put(url, json={"rating": 5, "body": "重读后的评价"}, headers=headers))
        self.assertEqual((latest["id"], latest["created_at"]), (first["id"], first["created_at"]))
        self.assertEqual((latest["rating"], latest["body"]), (5, "重读后的评价"))
        for method in ("PUT", "DELETE"):
            response = self.alice.open(url, method=method, json={"rating": 1}, headers=headers)
            self.assertEqual(self.status(response), 409)
            self.assertEqual(response.json["error"]["code"], "review_changed")
        detail = self.data(self.alice.get("/api/works/1"))
        self.assertEqual(detail["own_review"], latest)
        self.assertEqual(detail["work"]["average_rating"], 5)
        self.assertEqual(detail["work"]["rating_count"], 1)
        headers["X-Review-Version"] = f"{latest['id']}:{latest['updated_at']}"
        self.assertIs(self.data(self.alice.delete(url, headers=headers))["deleted"], True)
        conflict = self.alice.put(url, json={"rating": 1}, headers=headers)
        self.assertEqual(self.status(conflict), 409)
        self.assertEqual(conflict.json["error"]["code"], "review_changed")
        empty = self.data(self.alice.get("/api/works/1"))
        self.assertIsNone(empty["own_review"])
        self.assertEqual(empty["work"]["rating_count"], 0)

        # 重新发表后，旧编号即使配上新记录的更新时间也无效。
        fresh = self.data(self.alice.put(url, json={"rating": 4, "body": "重新发表的短评"},
                                         headers={**headers, "X-Review-Version": "none"}))
        self.assertNotEqual(fresh["id"], latest["id"])
        self.assertEqual((fresh["rating"], fresh["body"]), (4, "重新发表的短评"))
        for version in (headers["X-Review-Version"], f"{latest['id']}:{fresh['updated_at']}"):
            for method in ("PUT", "DELETE"):
                response = self.alice.open(url, method=method, json={"rating": 1},
                                           headers={**headers, "X-Review-Version": version})
                self.assertEqual(self.status(response), 409)
                self.assertEqual(response.json["error"]["code"], "review_changed")
                current = self.data(self.alice.get("/api/works/1"))
                self.assertEqual(current["own_review"], fresh)
                self.assertEqual(current["work"]["rating_count"], 1)

    def test_30_list_membership_on_two_pages(self):
        self.sql("INSERT INTO lists(user_id,name) SELECT 1,'同名豆列' FROM generate_series(1,13)")
        self.sql("INSERT INTO lists(user_id,name) VALUES (2,'同名豆列')")
        self.sql("""INSERT INTO list_items(list_id,work_id,recommendation)
                    VALUES(1,1,'甲'),(13,1,'乙'),(14,1,'丙'),(2,2,'丁')""")
        url = "/api/lists?owner=me&work_id="
        pages = [self.data(self.alice.get(url+"1&page="+str(i))) for i in (1,2)]
        self.assertEqual([(p["page"], p["total"], len(p["items"])) for p in pages], [(1, 13, 12), (2, 13, 1)])
        self.assertEqual([r["id"] for p in pages for r in p["items"]], list(range(13, 0, -1)))
        for page in pages:
            for item in page["items"]:
                self.assertIs(item["contains_work"], item["id"] in (13, 1))
        bob_lists = self.data(self.bob.get(url+"1"))["items"]
        self.assertEqual([r["id"] for r in bob_lists], [14])
        self.assertIs(bob_lists[0]["contains_work"], True)
        guest = self.guest.get(url+"1")
        self.assertEqual(self.status(guest), 401)
        self.assertEqual(guest.json["error"]["code"], "login_required")
        self.assertEqual(self.status(self.alice.get(url+"0")),400)
        self.assertEqual(self.status(self.alice.get(url+"999")),404)


    def test_31_catalog_personal_marks_and_scores(self):
        self.sql("INSERT INTO work_statuses(user_id,work_id,status) VALUES (1,1,'doing'),(2,1,'done')")
        self.sql("INSERT INTO reviews(user_id,work_id,rating) VALUES (1,1,3),(2,1,5)")
        for client, mark, rating in [(self.alice,'doing',3),(self.bob,'done',5),(self.guest,None,None)]:
            for sort in ("recent","rating","title"):
                result = self.data(client.get("/api/works?tag=3&q=围&sort="+sort))
                self.assertEqual(result["total"], 1)
                book = result["items"][0]
                self.assertEqual((book["id"], book["title"]), (1, "围城"))
                self.assertEqual((book["my_status"],book["my_rating"]), (mark,rating))
                self.assertEqual((book["average_rating"],book["rating_count"]), (4,2))
                self.assertEqual(book["display_score"], 8.0)
        self.mutate(self.alice, self.alice_token, "DELETE", "/api/works/1/status")
        book = self.data(self.alice.get("/api/works?sort=rating"))["items"][0]
        self.assertEqual((book["id"],book["my_status"],book["my_rating"]), (1,None,3))
        other = self.data(self.bob.get("/api/works/1"))
        self.assertEqual((other["status"], other["own_review"]["rating"]), ("done", 5))

    def test_32_filtered_ranking_across_page_boundary(self):
        self.sql("""INSERT INTO works(douban_id,title,year,creator,summary,source_url,
                     source_rating,source_rating_count,collected_at)
                     SELECT ('bg'||i),'系列'||i,2020,'作者','简介','url',7.5,0,now()
                     FROM generate_series(1,15) i""")
        self.sql("INSERT INTO work_tags SELECT i,1 FROM generate_series(3,16) i")
        self.sql("INSERT INTO reviews(user_id,work_id,rating) SELECT 1,i,4 FROM generate_series(3,14) i")
        self.sql("INSERT INTO reviews(user_id,work_id,rating) VALUES (2,14,4),(2,15,5),(2,17,5)")
        path = "/api/works?sort=rating&q=系列&tag=1&page="
        pages = [self.data(self.guest.get(path+str(i))) for i in (1,2)]
        self.assertEqual([page["total"] for page in pages],[14,14])
        self.assertEqual([r["id"] for p in pages for r in p["items"]],[15,14,*range(3,14),16])
        self.assertEqual(pages[0]["items"][1]["star_counts"]["4"],2)
        self.assertIsNone(pages[1]["items"][-1]["average_rating"])
        # 页码按筛选结果计算。不符合标签条件的作品不能出现在结果中。
        for requested, work_id, expected in [(1, 16, 2), (2, 15, 1), (2, 17, 2)]:
            data = self.data(self.guest.get(f"{path}{requested}&locate={work_id}"))
            self.assertEqual(data, pages[expected - 1])
        for value in ("", "0", "1&locate=3", "9223372036854775808"):
            self.assertEqual(self.status(self.guest.get(path + "1&locate=" + value)), 400)


    def test_33_unicode_lengths_for_reviews_and_recommendations(self):
        review = self.review(body="📚" * 1000)
        self.assertEqual(review["body"], "📚" * 1000)
        self.invalid_field("PUT", "/api/works/1/review", {"rating": 1, "body": review["body"] + "书"}, "body")
        book_list = self.new_list()
        path = f"/api/lists/{book_list['id']}"
        data = {"work_id": 1, "recommendation": "读📚" * 250}
        self.invalid_field("POST", path + "/items",
                           {**data, "recommendation": data["recommendation"] + "书"}, "recommendation")
        self.mutate(self.alice, self.alice_token, "POST", path + "/items", data, 201)
        self.assertEqual(self.data(self.alice.get(path))["items"][0]["recommendation"], data["recommendation"])
        self.assertEqual(self.data(self.alice.get("/api/works/1"))["own_review"], review)

    def test_34_rating_filter_pagination_and_unchanged_statistics(self):
        self.sql("""INSERT INTO source_comments(work_id,source_id,author,body,rating,source_url,collected_at)
                    VALUES(1,'101','来源用户','结尾耐人寻味。',3,
                           'https://book.douban.com/comment/101/',CURRENT_TIMESTAMP)""")
        self.review(rating=2, body="铺垫稍长。")
        self.review(work_id=2, rating=5)
        self.sql("""INSERT INTO users(username,password_hash,nickname)
                    SELECT 'reader_'||i,'test','用户'||i FROM generate_series(1,13) i""")
        self.sql("""INSERT INTO reviews(user_id,work_id,rating,body)
                    SELECT id,1,5,'读后感 '||id FROM users WHERE id>2""")
        path = "/api/works/1"
        original = self.data(self.alice.get(path + "?review_page=1"))
        self.assertEqual([(c["rating"], c["body"]) for c in original["source_comments"]],
                         [(3, "结尾耐人寻味。")])
        self.assertEqual(original["reviews"]["total"], 14)
        filtered = self.data(self.alice.get(path + "?rating=5"))
        for key in ("work", "own_review", "source_comments"):
            self.assertEqual(filtered[key], original[key])
        self.assertEqual(filtered["own_review"]["rating"], 2)
        self.assertEqual(filtered["reviews"]["page"], 1)
        self.assertTrue(all(r["work_id"] == 1 for r in original["reviews"]["items"]))
        self.assertEqual(filtered["work"]["rating_count"], 14)
        self.assertEqual(filtered["work"]["star_counts"]["5"], 13)
        first = filtered["reviews"]
        self.assertEqual((first["total"], first["pages"], len(first["items"])), (13, 2, 12))
        second = self.data(self.alice.get(path + "/reviews?rating=5&page=2"))
        detail = self.data(self.alice.get(path + "?rating=5&review_page=2"))
        self.assertEqual(detail["reviews"], second)
        self.assertEqual(detail["work"], original["work"])
        self.assertEqual(detail["own_review"], original["own_review"])
        rows = first["items"] + second["items"]
        self.assertEqual(len(rows), 13)
        self.check_review_order(rows)
        self.assertTrue(all(r["rating"] == 5 and r["work_id"] == 1 for r in rows))
        self.assertCountEqual([r["user_id"] for r in rows], range(3, 16))
        for row in rows:
            self.assertEqual(row["body"], f"读后感 {row['user_id']}")
        self.assertEqual(self.data(self.guest.get(path + "/reviews?rating=3"))["total"], 0)
        self.review(rating=5)
        after = self.data(self.guest.get(path + "/reviews?rating=5"))
        self.assertEqual(after["total"], 14)
        self.assertEqual((after["page"], len(after["items"])), (1, 12))
        last = self.data(self.guest.get(path + "/reviews?rating=5&page=2"))
        rows = after["items"] + last["items"]
        self.assertEqual(last["total"], 14)
        self.assertEqual(rows[0]["user_id"], 1)
        self.check_review_order(rows)
        self.assertCountEqual([r["user_id"] for r in rows], [1, *range(3, 16)])
        self.assertTrue(all(row["rating"] == 5 and row["work_id"] == 1 for row in rows))
        self.assertEqual(self.data(self.guest.get(path + "/reviews?rating=2"))["total"], 0)
        updated = self.data(self.guest.get(path))["work"]
        self.assertEqual((updated["rating_count"], updated["star_counts"]["5"]), (14, 14))
        for endpoint in (path, path + "/reviews"):
            for value in ("", "0", "6", "1.0", "05", "abc", "1&rating=2"):
                response = self.guest.get(endpoint + "?rating=" + value)
                self.assertEqual(self.status(response), 400)
                self.assertIn("rating", response.json["error"]["fields"])

    def test_35_unambiguous_filters_and_bigint_tag(self):
        for endpoint, key, pair in [
            ("/api/works", "q", ("围", "乡")), ("/api/works", "tag", ("1", "2")),
            ("/api/works", "sort", ("title", "rating")), ("/api/users", "page", ("1", "2")),
            ("/api/works/1", "review_page", ("1", "2")), ("/api/lists", "owner", ("", "me")),
            ("/api/lists", "work_id", ("1", "2")),
        ]:
            with self.subTest(key=key):
                resp = self.guest.get(endpoint, query_string=[(key, v) for v in pair])
                self.assertEqual(self.status(resp), 400)
                self.assertIn(key, resp.json["error"]["fields"])
        invalid = self.guest.get("/api/works/1?review_page=0")
        self.assertEqual(self.status(invalid), 400)
        self.assertIn("review_page", invalid.json["error"]["fields"])
        limit = 2**63 - 1
        self.sql("INSERT INTO tags(id,name) OVERRIDING SYSTEM VALUE VALUES(%s,'人文')", (limit,))
        self.sql("INSERT INTO work_tags(work_id,tag_id) VALUES(2,%s)", (limit,))
        page = self.data(self.guest.get(f"/api/works?tag={limit}"))
        self.assertEqual([w["title"] for w in page["items"]], ["乡土中国"])
        self.invalid_query(self.guest.get(f"/api/works?tag={limit+1}"), "tag")
        for tags in (page["tags"], page["items"][0]["tags"]):
            self.assertEqual([tag["id"] for tag in tags if tag["name"] == "人文"], [str(limit)])

        self.sql("""INSERT INTO works(id,douban_id,title,creator,year,summary,source_url,
                     source_rating,source_rating_count,collected_at) OVERRIDING SYSTEM VALUE
                     VALUES (%s,'2003','大编号作品','作者',2020,'简介',
                             'https://book.douban.com/subject/2003/',8.2,10,CURRENT_TIMESTAMP)""", (limit,))
        work = self.data(self.guest.get(f"/api/works/{limit}"))["work"]
        self.assertEqual(work["id"], str(limit))
        path = f"/api/lists/{self.new_list()['id']}"
        self.mutate(self.alice, self.alice_token, "POST", path + "/items",
                    {"work_id": work["id"], "recommendation": "推荐"}, expected=201)
        item = self.data(self.guest.get(path))["items"][0]
        self.assertEqual(item["work"]["id"], str(limit))
        for invalid_id in ("1", str(limit + 1)):
            self.invalid_field("POST", path + "/items", {"work_id": invalid_id, "recommendation": "推荐"}, "work_id")
            self.assertEqual(self.data(self.alice.get(path))["items"], [item])


    def test_36_simulated_ranking(self):
        """S36：根据模拟评分独立计算每部作品的统计结果和排名，逐页核对高分榜。"""
        from collections import Counter, defaultdict
        from decimal import Decimal, ROUND_HALF_UP
        from fractions import Fraction
        from random import Random
        from scripts.import_data import import_dataset, read_default_dataset

        self.sql("TRUNCATE users, works, tags RESTART IDENTITY CASCADE")
        import_dataset(self.url, read_default_dataset())
        works = self.sql("SELECT id, kind FROM works ORDER BY kind, douban_id", fetch=True)
        self.assertEqual(len(works), 39)
        self.sql("""INSERT INTO users(username, nickname, password_hash)
                    SELECT 'sim_' || lpad(i::text,3,'0'), '模拟用户 ' || lpad(i::text,3,'0'), '!disabled'
                    FROM generate_series(1,200) AS i ORDER BY i""")
        rng = Random(20261221)
        # 分别生成每部作品被选中的权重和模拟评分的期望值，不使用豆瓣评分。
        params = {wid: (rng.uniform(.4, 2.1), rng.uniform(2.45, 4.45)) for wid, _ in works}
        ratings = defaultdict(dict)
        for uid in range(1, 201):
            preferred = rng.choice(['book', 'book', 'movie', 'music'])
            bias = rng.gauss(0, .36)

            def priority(work):
                weight = params[work[0]][0]
                return rng.expovariate(weight * (2.7 if work[1] == preferred else 1))

            choices = sorted(works, key=priority)
            for wid, kind in choices[:rng.randint(4, 18)]:
                center = params[wid][1] + bias + (.24 if kind == preferred else 0)
                ratings[wid][uid] = min(5, max(1, round(rng.gauss(center, .94))))

        rating_rows = [(uid, wid, score) for wid, group in ratings.items() for uid, score in group.items()]
        self.assertEqual(len(rating_rows), 2224)
        per_work = [len(group) for group in ratings.values()]
        self.assertEqual((min(per_work), max(per_work)), (23, 92))
        self.assertEqual(Counter(v[2] for v in rating_rows), {1: 79, 2: 319, 3: 622, 4: 730, 5: 474})
        self.sql("""INSERT INTO reviews(user_id, work_id, rating)
                    SELECT * FROM unnest(%s::int[], %s::int[], %s::int[])""",
                 tuple(map(list, zip(*rating_rows))))
        self.assertEqual(tuple(self.sql("""SELECT count(DISTINCT user_id), count(DISTINCT work_id),
                      count(*), count(DISTINCT (user_id, work_id)) FROM reviews""", fetch=True)[0]),
                         (200, 39, 2224, 2224))
        saved = self.sql("SELECT user_id,work_id,rating FROM reviews ORDER BY user_id,work_id", fetch=True)
        self.assertEqual([tuple(row) for row in saved], sorted(rating_rows))
        by_user = Counter(uid for uid, _, _ in saved)
        self.assertEqual(set(by_user), set(range(1, 201)))
        self.assertTrue(all(4 <= n <= 18 for n in by_user.values()))

        def order(wid):
            scores = ratings[wid].values()
            return -Fraction(sum(scores), len(scores)), -len(scores), wid

        expected = sorted(ratings, key=order)
        result = []
        for page in range(1, 5):
            r = self.guest.get(f"/api/works?sort=rating&page={page}")
            self.assertEqual(self.status(r), 200)
            data = self.data(r)
            self.assertEqual((data["page"], data["pages"], data["total"]), (page, 4, 39))
            items = data["items"]
            start = (page - 1) * 12
            self.assertEqual([w["id"] for w in items], expected[start:start + 12])
            result.extend(items)
        self.assertEqual([w["id"] for w in result], expected)

        # 报告中跨页的两个例子。按每档人数计算十分制总分，不从舍入后的均分反推。
        for item, title, voters, total, display in (
            (result[23], "机器人总动员", 60, 412, 6.9),
            (result[24], "世界诞生之日", 64, 434, 6.8),
        ):
            score_sum = sum(2 * int(star) * n for star, n in item["star_counts"].items())
            self.assertEqual((item["title"], item["rating_count"], score_sum, item["display_score"]),
                             (title, voters, total, display))
            self.assertEqual(2 * sum(ratings[item["id"]].values()), total)

        for w in result:
            scores = ratings[w["id"]].values()
            mean = Decimal(sum(scores)) / len(scores)
            self.assertEqual(w["rating_count"], len(scores))
            for field, unit in [("average_rating", ".01"), ("display_score", ".1")]:
                self.assertEqual(Decimal(str(w[field])), (mean * (2 if field == "display_score" else 1)).quantize(Decimal(unit), rounding=ROUND_HALF_UP))
            counts = Counter(scores)
            self.assertEqual(w["star_counts"], {str(i): counts[i] for i in range(1, 6)})

    def test_37_detail_keeps_one_snapshot_during_rating_change(self):
        """查完评分人数后，另一连接修改了评分。本次请求仍返回修改前的评价，下次请求才显示新评分。"""
        from unittest.mock import patch
        from app.api import get_work

        initial = self.review(rating=5, body="初读")
        url = "/api/works/1?review_page=1&rating=5"

        def read_then_change(work_id):
            work = get_work(work_id)
            # self.sql 使用另一条真实连接，返回前已提交事务。
            self.sql("UPDATE reviews SET rating=2, body='重读', updated_at=clock_timestamp() "
                     "WHERE work_id=%s AND user_id=1", (work_id,))
            return work

        with patch("app.api.get_work", side_effect=read_then_change) as read:
            # 首次请求读到旧快照，不能用并发提交后的数据库状态核对。
            self.guest.reading_old_snapshot = True
            try:
                during = self.guest.get(url)
            finally:
                self.guest.reading_old_snapshot = False
            read.assert_called_once_with(1)
        after = self.guest.get(url)
        for response, stars, count in [(during, 5, 1), (after, 2, 0)]:
            self.assertEqual(self.status(response), 200, response.json)
            work, page = (self.data(response)[key] for key in ("work", "reviews"))
            self.assertEqual((work["id"], work["title"]), (1, "围城"))
            self.assertEqual((work["rating_count"], work["average_rating"]), (1, stars))
            self.assertEqual((work["star_counts"]["5"], work["star_counts"]["2"]), (count, 1 - count))
            self.assertEqual((page["total"], len(page["items"])), (count, count))
        self.assertEqual(self.data(during)["reviews"]["items"], [initial])
        updated = self.data(self.guest.get("/api/works/1?review_page=1&rating=2"))["reviews"]
        self.assertEqual([(r["rating"], r["body"]) for r in updated["items"]], [(2, "重读")])

    def check_same_title_pages(self):
        self.sql("UPDATE works SET title='同名图书' WHERE id BETWEEN 3 AND 27")
        seen = []
        for page in (1, 2, 3):
            result = self.data(self.guest.get("/api/works", query_string={
                "q": "同名图书", "sort": "title", "page": page,
            }))
            self.assertEqual((result["total"], result["pages"]), (25, 3))
            seen.extend(item["id"] for item in result["items"])
        self.assertEqual(seen, list(range(3, 28)))

    def check_review_order(self, rows):
        self.assertEqual(len({row["id"] for row in rows}), len(rows))
        keys = [(datetime.fromisoformat(row["updated_at"]), row["id"]) for row in rows]
        self.assertEqual(keys, sorted(keys, reverse=True))


class DatabaseClient(FlaskClient):
    """请求完成后，在独立连接上读取测试数据，核对接口返回的关联记录。"""

    def reference(self, response):
        with self.session_transaction() as session:
            user_id = session.get("user_id", 0)
            token = session.get("csrf_token")
        args = response.request.args
        return self.stored_rows(), user_id, token, args.to_dict(), response.request.path, response.request.method

    def stored_rows(self):
        tables = ("works", "tags", "work_tags", "users", "reviews", "work_statuses",
                  "lists", "list_items", "review_likes", "follows", "source_comments")
        parts = [f"(SELECT jsonb_agg(to_jsonb(t) - 'password_hash') FROM {name} t)" for name in tables]
        cur = self.application.extensions["reference_db"].cursor()
        try:
            cur.execute("SELECT " + ", ".join(parts))
            rows = {name: values or [] for name, values in zip(tables, cur.fetchone())}
        finally:
            cur.close()
        return rows

    def open(self, *args, **kwargs):
        response = super().open(*args, **kwargs)
        if response.status_code < 300 and not getattr(self, "reading_old_snapshot", False):
            result = response.get_json(silent=True)
            if not isinstance(result, dict) or result.get("ok") is not True or "data" not in result:
                raise AssertionError(
                    f"{response.request.method} {response.request.path} 返回 HTTP {response.status_code}，"
                    "成功响应应包含 ok=true 和 data 字段"
                )
            self.check_records(result["data"], *self.reference(response))
        return response

    def check_records(self, data, tables, viewer, token, query, path, method):
        check = unittest.TestCase()
        users = {u["id"]: u for u in tables["users"]}
        works = {w["id"]: w for w in tables["works"]}
        lists = {l["id"]: l for l in tables["lists"]}
        reviews = {r["id"]: r for r in tables["reviews"]}
        by_user = {(r["user_id"], r["work_id"]): r for r in reviews.values()}
        scores = {wid: {str(i): 0 for i in range(1, 6)} for wid in works}
        for row in reviews.values():
            scores[row["work_id"]][str(row["rating"])] += 1
        marks = {(r["user_id"], r["work_id"]): r for r in tables["work_statuses"]}
        follows = {(f["follower_id"], f["followed_id"]) for f in tables["follows"]}
        likes = {(l["user_id"], l["review_id"]) for l in tables["review_likes"]}
        tags = {t["id"]: t["name"] for t in tables["tags"]}
        links = {(t["work_id"], t["tag_id"]) for t in tables["work_tags"]}

        def require(record, fields):
            check.assertIsInstance(record, dict, path)
            for key in fields.split():
                check.assertIn(key, record, f"{path} 缺少字段 {key}")

        def page_items(page):
            require(page, "items total page pages per_page")
            items = page["items"]
            check.assertIsInstance(items, list)
            for item in items:
                require(item, "id")
            ids = [str(item["id"]) for item in items]
            check.assertEqual(len(ids), len(set(ids)), f"{path} 同一页出现重复记录")
            return items

        # 按请求路径判断哪些字段必须返回，避免漏掉整个字段时跳过校验。
        profile = "id username nickname created_at following_count follower_count is_self is_following"
        rating = "id work_id user_id rating body work_title like_count liked_by_me"
        if path == "/api/session" or path.startswith("/api/auth/"):
            require(data, "user csrf_token kinds")
        elif path == "/api/works":
            require(data, "tags kinds")
            for item in page_items(data):
                require(item, "douban_id source_rating my_status my_rating")
                if item["my_rating"] is not None:
                    check.assertIs(type(item["my_rating"]), int)
        elif path.count("/") == 3 and path.startswith("/api/works/"):
            require(data, "work status own_review source_comments")
            require(data["work"], "id douban_id source_rating")
            if "review_page" in query or "rating" in query:
                require(data, "reviews")
        elif path.count("/") == 3 and path.startswith("/api/users/"):
            require(data, "user reviews statuses lists")
            require(data["user"], profile)
            for item in data["statuses"]:
                require(item, "work status updated_at")
                require(item["work"], "id douban_id source_rating")
        elif path.count("/") == 3 and path.startswith("/api/lists/") and method == "GET":
            require(data, "list items")
            require(data["list"], "id item_count is_owner")
            for item in data["items"]:
                require(item, "work recommendation added_at")
                require(item["work"], "id douban_id source_rating")
        elif path == "/api/lists" and method == "GET":
            for item in page_items(data):
                require(item, "item_count is_owner")
        elif path == "/api/users" or path.endswith(("/followers", "/following")):
            for item in page_items(data):
                require(item, profile)
        # 从数据库独立确定应出现的评价，避免只检查返回的记录而漏掉错页和漏项。
        if path == "/api/feed" or path.endswith("/reviews") or "reviews" in data:
            nested = "reviews" in data
            page = data["reviews"] if nested else data
            items = page_items(page)
            for item in items:
                require(item, rating)
            if path == "/api/feed":
                selected = [r for r in reviews.values() if (viewer, r["user_id"]) in follows]
            elif path.startswith("/api/users/"):
                uid = int(path.split("/")[3])
                selected = [r for r in reviews.values() if r["user_id"] == uid]
            else:
                wid = int(path.split("/")[3])
                selected = [r for r in reviews.values() if r["work_id"] == wid]
                if query.get("rating"):
                    selected = [r for r in selected if r["rating"] == int(query["rating"])]
            selected.sort(key=lambda r: (datetime.fromisoformat(r["updated_at"]), r["id"]), reverse=True)
            number = int(query.get("review_page" if nested else "page", 1))
            start = (number - 1) * 12
            check.assertEqual((page["page"], page["total"]), (number, len(selected)), path)
            check.assertEqual([int(r["id"]) for r in items],
                              [r["id"] for r in selected[start:start + 12]], path)

        def match(actual, expected, names):
            require(actual, names)
            check.assertIsNotNone(expected)
            for key in names.split():
                value = expected[key]
                if key.endswith("_at") and value:
                    check.assertIsInstance(actual[key], str)
                    try:
                        returned = datetime.fromisoformat(actual[key])
                    except ValueError:
                        check.fail(f"{key} 不是有效的日期时间")
                    check.assertEqual(returned, datetime.fromisoformat(value), key)
                    continue
                if key.endswith("id") and isinstance(value, int) and value > 2**53 - 1:
                    value = str(value)
                if type(value) is int:
                    check.assertIs(type(actual[key]), int, key)
                check.assertEqual(actual[key], value, key)

        def account(record, uid):
            check.assertIn(uid, users)
            match(record, users[uid], "username nickname")

        def review(row):
            rid = int(row["id"])
            check.assertIn(rid, reviews)
            r = reviews[rid]
            match(row, r, "id user_id work_id rating body created_at updated_at")
            account(row, r["user_id"])
            check.assertEqual(row["work_title"], works[r["work_id"]]["title"])
            check.assertEqual(row["like_count"], sum(x == rid for _, x in likes))
            check.assertIs(row["liked_by_me"], (viewer, rid) in likes)

        def inspect(row):
            if isinstance(row, list):
                for element in row:
                    inspect(element)
                return
            if not isinstance(row, dict):
                return
            # JSON 中 true 和 1 的含义不同，普通相等比较无法区分两者。
            for key, value in row.items():
                if key.endswith("_count") or key in ("total", "page", "pages", "per_page"):
                    check.assertIs(type(value), int, key)
                if key in ("average_rating", "display_score") and value is not None:
                    check.assertIn(type(value), (int, float), key)
                if key == "id" and type(value) is not int:
                    check.assertIsInstance(value, str)
                    check.assertTrue(value.isascii() and value.isdecimal() and int(value) > 2**53 - 1)
            if "items" in row and "list" not in row:
                for field in ("total", "page", "pages", "per_page"):
                    check.assertIn(field, row)
            if "douban_id" in row or "source_rating" in row:
                for field in ("douban_id", "star_counts", "rating_count", "average_rating", "display_score"):
                    check.assertIn(field, row)
                require(row, "id tags")
                wid = int(row["id"])
                match(row, works.get(wid), "id douban_id title kind year creator summary source_url "
                      "source_rating source_rating_count collected_at")
                check.assertEqual(row["star_counts"], scores[wid])
                check.assertEqual(row["rating_count"], sum(scores[wid].values()))
                check.assertEqual(len(row["tags"]), sum(w == wid for w, _ in links))
                check.assertCountEqual([(int(t["id"]), t["name"]) for t in row["tags"]],
                                       [(t, tags[t]) for w, t in links if w == wid])
                if "my_status" in row:
                    check.assertEqual(row["my_status"], marks.get((viewer, wid), {}).get("status"))
                    check.assertEqual(row["my_rating"], by_user.get((viewer, wid), {}).get("rating"))
            elif "work_title" in row or ("work_id" in row and "liked_by_me" in row):
                check.assertIn("work_title", row)
                check.assertIn("like_count", row)
                review(row)
            elif "item_count" in row or "is_owner" in row:
                check.assertIn("item_count", row)
                lid = int(row["id"])
                match(row, lists.get(lid), "id user_id name description created_at")
                account(row, lists[lid]["user_id"])
                check.assertIs(row["is_owner"], viewer == lists[lid]["user_id"])
                check.assertEqual(row["item_count"], sum(e["list_id"] == lid for e in tables["list_items"]))
            elif "is_self" in row:
                uid = int(row["id"])
                account(row, uid)
                match(row, users[uid], "id created_at")
                check.assertIs(row["is_self"], uid == viewer)
                check.assertIs(row["is_following"], (viewer, uid) in follows)
                check.assertEqual(row["following_count"], sum(a == uid for a, _ in follows))
                check.assertEqual(row["follower_count"], sum(b == uid for _, b in follows))
            for item in row.values():
                inspect(item)

        inspect(data)
        if "csrf_token" in data:
            check.assertEqual(data["csrf_token"], token)
            if viewer:
                match(data["user"], users[viewer], "id username nickname")
            else:
                check.assertIsNone(data["user"])
        if "kinds" in data:
            check.assertEqual(data["kinds"], sorted({w["kind"] for w in works.values()}))
        if "tags" in data:
            expected = []
            for tid, name in tags.items():
                kinds = sorted({works[w]["kind"] for w, t in links if t == tid})
                if kinds and (not query.get("kind") or query["kind"] in kinds):
                    expected.append((tid, name, kinds))
            check.assertEqual(len(data["tags"]), len(expected))
            check.assertCountEqual([(int(t["id"]), t["name"], t["kinds"]) for t in data["tags"]], expected)
        if "page" in data and "locate" not in query:
            check.assertEqual(data["page"], int(query.get("page", 1)))
        if "reviews" in data:
            check.assertEqual(data["reviews"]["page"], int(query.get("review_page", 1)))
        if "own_review" in data:
            wid = int(path.split("/")[-1])
            check.assertEqual(int(data["work"]["id"]), wid)
            mine = by_user.get((viewer, wid))
            if mine is None:
                check.assertIsNone(data["own_review"])
            else:
                check.assertIsInstance(data["own_review"], dict)
                check.assertEqual(int(data["own_review"]["id"]), mine["id"])
            check.assertEqual(data["status"], marks.get((viewer, wid), {}).get("status"))
            comments = [c for c in tables["source_comments"] if c["work_id"] == wid]
            check.assertEqual(len(data["source_comments"]), len(comments))
            for c in data["source_comments"]:
                source = next((s for s in comments if s["source_url"] == c["source_url"] and s["body"] == c["body"]), None)
                match(c, source, "author body rating published_at source_url")
                comments.remove(source)
        if "statuses" in data:
            uid = int(path.split("/")[-1])
            check.assertEqual(int(data["user"]["id"]), uid)
            check.assertEqual(len(data["lists"]), sum(l["user_id"] == uid for l in lists.values()))
            check.assertEqual(len(data["statuses"]), sum(u == uid for u, _ in marks))
            check.assertCountEqual([int(s["work"]["id"]) for s in data["statuses"]], [w for u, w in marks if u == uid])
            for s in data["statuses"]:
                match(s, marks[uid, int(s["work"]["id"])], "status updated_at")
            check.assertCountEqual([int(l["id"]) for l in data["lists"]], [i for i, l in lists.items() if l["user_id"] == uid])
        if "list" in data:
            lid = int(path.split("/")[-1])
            check.assertEqual(int(data["list"]["id"]), lid)
            entries = {e["work_id"]: e for e in tables["list_items"] if e["list_id"] == lid}
            check.assertCountEqual([int(e["work"]["id"]) for e in data["items"]], entries.keys())
            for e in data["items"]:
                match(e, entries[int(e["work"]["id"])], "recommendation added_at")


if __name__ == "__main__":
    unittest.main(verbosity=2)
