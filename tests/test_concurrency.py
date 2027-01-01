"""真实 PostgreSQL 并发测试。每个用例中的两个请求由屏障同时放行。

运行：python -m unittest tests.test_concurrency -v
只允许使用名称含 test、且不同于网站数据库的 TEST_DATABASE_URL。
"""
from concurrent.futures import ThreadPoolExecutor
import os
import secrets
from pathlib import Path
from threading import Barrier
import unittest
from tests import isolated_database

from dotenv import load_dotenv
from werkzeug.security import generate_password_hash

from app import create_app
from app.db import connect

ROOT = Path(__file__).resolve().parents[1]
load_dotenv(ROOT / ".env")
PASSWORD = secrets.token_urlsafe(24)


class ConcurrencyTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.url = isolated_database()
        cls.app = create_app({"TESTING": True, "DATABASE_URL": cls.url,
                              "SECRET_KEY": "isolated-concurrency-tests-only"})
        connection = connect(cls.url)
        try:
            cursor = connection.cursor()
            cursor.execute((ROOT / "schema.sql").read_text(encoding="utf-8"))
            connection.commit()
            cursor.close()
        finally:
            connection.close()
        cls.password_hash = generate_password_hash(PASSWORD)

    def sql(self, statement, params=(), fetch=False):
        connection = connect(self.url)
        try:
            cursor = connection.cursor()
            cursor.execute(statement, params)
            rows = [tuple(row) for row in cursor.fetchall()] if fetch else None
            connection.commit()
            cursor.close()
            return rows
        except Exception:
            connection.rollback()
            raise
        finally:
            connection.close()

    def setUp(self):
        self.sql("TRUNCATE users, works, tags RESTART IDENTITY CASCADE")
        self.sql("INSERT INTO users(username,password_hash,nickname) VALUES(%s,%s,%s),(%s,%s,%s)",
                 ("alice", self.password_hash, "林间", "bob", self.password_hash, "小满"))
        self.sql("""INSERT INTO works(douban_id,title,year,creator,summary,source_url,
                 source_rating,source_rating_count,collected_at) VALUES
                 ('concurrency1','并发测试图书',2020,'测试作者','仅供独立测试库使用。',
                 'https://book.douban.com/subject/1001/',8.5,100,CURRENT_TIMESTAMP)""")

    def client(self, username=None):
        client = self.app.test_client()
        session = client.get("/api/session")
        self.assertEqual(session.status_code, 200)
        token = session.json["data"]["csrf_token"]
        if username:
            login = client.post("/api/auth/login", json={"username": username, "password": PASSWORD},
                                headers={"X-CSRF-Token": token})
            self.assertEqual(login.status_code, 200, login.json)
            token = login.json["data"]["csrf_token"]
        return client, token

    def simultaneously(self, first, second, headers=None):
        """Each job gets a separate client/connection and reaches the same barrier."""
        barrier = Barrier(2, timeout=15)

        def run(job):
            client, token, method, path, body = job
            barrier.wait()
            response = client.open(path, method=method, json=body,
                                   headers={"X-CSRF-Token": token, **(headers or {})})
            self.assertIs(response.json["ok"], 200 <= response.status_code < 300)
            if response.status_code >= 400:
                self.assertTrue(response.json["error"]["message"].strip())
            return response.status_code, response.json

        with ThreadPoolExecutor(max_workers=2) as executor:
            futures = [executor.submit(run, job) for job in (first, second)]
            return [future.result(timeout=45) for future in futures]

    def test_same_user_concurrent_review_is_one_complete_row(self):
        first, second = self.client("alice"), self.client("alice")
        path = "/api/works/1/review"
        inputs = [{"rating": 4, "body": "窗口甲的短评"}, {"rating": 5, "body": "窗口乙的短评"}]
        responses = self.simultaneously(
            (*first, "PUT", path, inputs[0]),
            (*second, "PUT", path, inputs[1]),
        )
        self.assertEqual([code for code, _ in responses], [200, 200], responses)
        for (_, response), expected in zip(responses, inputs):
            saved = response["data"]
            self.assertEqual((saved["user_id"], saved["work_id"]), (1, 1))
            self.assertEqual((saved["rating"], saved["body"]), (expected["rating"], expected["body"]))
        rows = self.sql("SELECT id,user_id,work_id,rating,body FROM reviews", fetch=True)
        self.assertEqual(len(rows), 1)
        review_id, user_id, work_id, rating, body = rows[0]
        self.assertEqual((user_id, work_id), (1, 1))
        self.assertIn({"rating": rating, "body": body}, inputs)
        self.assertEqual([r["data"]["id"] for _, r in responses], [review_id, review_id])
        work = first[0].get("/api/works/1").json["data"]["work"]
        self.assertEqual(work["rating_count"], 1)
        self.assertEqual(work["average_rating"], rating)
        self.assertEqual(work["display_score"], rating * 2)
        self.assertEqual(work["star_counts"], {str(i): int(i == rating) for i in range(1, 6)})

    def test_two_tabs_publish_then_edit_same_review(self):
        first, second = self.client("alice"), self.client("alice")
        path = "/api/works/1/review"
        version, review_id = "none", None
        for a, b in [(2, 5), (4, 3)]:
            inputs = [{"rating": a, "body": "窗口甲"}, {"rating": b, "body": "窗口乙"}]
            responses = self.simultaneously(
                (*first, "PUT", path, inputs[0]),
                (*second, "PUT", path, inputs[1]),
                headers={"X-Review-Version": version},
            )
            self.assertEqual(sorted(code for code, _ in responses), [200, 409], responses)
            # simultaneously 按提交顺序返回结果，成功的请求不一定来自第一个窗口。
            for submitted, (code, response) in zip(inputs, responses):
                if code == 409:
                    self.assertEqual(response["error"]["code"], "review_changed")
                    continue
                saved = response["data"]
                if review_id is None:
                    review_id = saved["id"]
                self.assertEqual(saved["id"], review_id)
                self.assertEqual((saved["user_id"], saved["work_id"]), (1, 1))
                self.assertEqual((saved["rating"], saved["body"]), (submitted["rating"], submitted["body"]))
                rows = self.sql("SELECT id,user_id,work_id,rating,body,updated_at FROM reviews", fetch=True)
                self.assertEqual(len(rows), 1)
                self.assertEqual(rows[0][:5], (review_id, 1, 1, submitted["rating"], submitted["body"]))
                self.assertEqual(rows[0][5].isoformat(), saved["updated_at"])
                new_version = f"{review_id}:{saved['updated_at']}"
                self.assertNotEqual(new_version, version)
                version = new_version

    def test_duplicate_like_concurrently_returns_one_success_one_conflict(self):
        self.sql("INSERT INTO reviews(user_id,work_id,rating,body) VALUES(2,1,4,'另一位用户的短评')")
        first, first_token = self.client("alice")
        second, second_token = self.client("alice")
        responses = self.simultaneously(
            (first, first_token, "POST", "/api/reviews/1/like", {}),
            (second, second_token, "POST", "/api/reviews/1/like", {}),
        )
        self.assertEqual(sorted(code for code, _ in responses), [200, 409], responses)
        for code, response in responses:
            if code == 200:
                self.assertEqual(response["data"], {"liked_by_me": True, "like_count": 1})
            else:
                self.assertEqual(response["error"]["code"], "duplicate")
        self.assertEqual(self.sql("SELECT user_id,review_id FROM review_likes", fetch=True), [(1, 1)])
        response = first.get("/api/works/1/reviews")
        self.assertEqual(response.status_code, 200)
        page = response.json["data"]
        self.assertEqual((page["total"], len(page["items"])), (1, 1))
        review = page["items"][0]
        self.assertEqual((review["id"], review["work_id"], review["user_id"]), (1, 1, 2))
        self.assertEqual(review["like_count"], 1)
        self.assertIs(review["liked_by_me"], True)

    def test_duplicate_follow_concurrently_returns_one_success_one_conflict(self):
        first, first_token = self.client("alice")
        second, second_token = self.client("alice")
        responses = self.simultaneously(
            (first, first_token, "POST", "/api/users/2/follow", {}),
            (second, second_token, "POST", "/api/users/2/follow", {}),
        )
        self.assertEqual(sorted(code for code, _ in responses), [200, 409], responses)
        for code, response in responses:
            if code == 200:
                self.assertEqual(response["data"]["id"], 2)
                self.assertIs(response["data"]["is_following"], True)
                self.assertEqual(response["data"]["follower_count"], 1)
            else:
                self.assertEqual(response["error"]["code"], "duplicate")
        self.assertEqual(self.sql("SELECT follower_id,followed_id FROM follows", fetch=True), [(1, 2)])
        for uid, following_count, follower_count in ((1, 1, 0), (2, 0, 1)):
            profile = first.get(f"/api/users/{uid}")
            self.assertEqual(profile.status_code, 200)
            user = profile.json["data"]["user"]
            self.assertEqual((user["id"], user["following_count"], user["follower_count"]),
                             (uid, following_count, follower_count))
        for path, expected in (("1/following", (2, "bob")), ("2/followers", (1, "alice"))):
            response = first.get("/api/users/" + path)
            self.assertEqual(response.status_code, 200)
            page = response.json["data"]
            self.assertEqual(page["total"], 1)
            self.assertEqual([(user["id"], user["username"]) for user in page["items"]], [expected])

    def test_duplicate_username_concurrently_registers_once(self):
        first, first_token = self.client()
        second, second_token = self.client()
        responses = self.simultaneously(
            (first, first_token, "POST", "/api/auth/register",
             {"username": "new_reader", "nickname": "窗口一", "password": PASSWORD}),
            (second, second_token, "POST", "/api/auth/register",
             {"username": "new_reader", "nickname": "窗口二", "password": PASSWORD}),
        )
        self.assertEqual(sorted(code for code, _ in responses), [201, 409], responses)
        self.assertEqual(self.sql("SELECT username FROM users ORDER BY id", fetch=True),
                         [("alice",), ("bob",), ("new_reader",)])
        rows = self.sql("SELECT id,nickname FROM users WHERE username='new_reader'", fetch=True)
        self.assertEqual(len(rows), 1)
        for client, nickname, (code, response) in zip((first, second), ("窗口一", "窗口二"), responses):
            user = client.get("/api/session").json["data"]["user"]
            if code == 201:
                self.assertEqual(rows[0][1], nickname)
                self.assertEqual(user, response["data"]["user"])
                self.assertEqual((user["id"], user["username"], user["nickname"]), (rows[0][0], "new_reader", nickname))
            else:
                self.assertEqual(response["error"]["code"], "duplicate")
                self.assertIsNone(user)

    def test_delete_list_racing_add_item_leaves_no_orphan(self):
        from threading import Event
        from unittest.mock import patch
        from flask import request
        from app import api

        first, second = self.client("alice"), self.client("alice")
        owned_list = api.owned_list
        for first_method, expected in (("POST", 201), ("DELETE", 404)):
            with self.subTest(first=first_method):
                lid = self.sql("INSERT INTO lists(user_id,name) VALUES(1,'并发操作豆列') RETURNING id",
                               fetch=True)[0][0]
                locked = Event()
                other_ready = Event()

                def ordered_lock(list_id):
                    # 两个请求都到达后端。先让指定的一方取得行锁，再放行另一方。
                    if request.method == first_method:
                        row = owned_list(list_id)
                        locked.set()
                        self.assertTrue(other_ready.wait(10))
                        return row
                    self.assertTrue(locked.wait(10))
                    other_ready.set()
                    row = owned_list(list_id)
                    # 添加先提交时，删除事务取得锁后必须能读到刚提交的条目。
                    if request.method == "DELETE":
                        items = api.query("SELECT work_id,recommendation FROM list_items WHERE list_id=%s",
                                          (list_id,))
                        self.assertEqual(items, [{"work_id": 1, "recommendation": "同时提交的推荐语"}])
                    return row

                with patch("app.api.owned_list", new=ordered_lock):
                    deleted, added = self.simultaneously(
                        (*first, "DELETE", f"/api/lists/{lid}", {}),
                        (*second, "POST", f"/api/lists/{lid}/items",
                         {"work_id": 1, "recommendation": "同时提交的推荐语"}),
                    )
                self.assertEqual(deleted, (200, {"ok": True, "data": {"deleted": True}}))
                self.assertEqual(added[0], expected, added)
                if expected == 201:
                    self.assertEqual(added[1], {"ok": True, "data": {"added": True}})
                else:
                    self.assertFalse(added[1]["ok"])
                    self.assertEqual(added[1]["error"]["code"], "not_found")
                self.assertEqual(self.sql("SELECT count(*) FROM lists", fetch=True)[0][0], 0)
                self.assertEqual(self.sql("SELECT count(*) FROM list_items", fetch=True)[0][0], 0)


if __name__ == "__main__":
    unittest.main(verbosity=2)
