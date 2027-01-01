"""JSON API. All writes use PostgreSQL transactions and CSRF validation."""
import hmac
import re
import secrets
from functools import wraps

from flask import Blueprint, jsonify, request, session
from werkzeug.security import check_password_hash, generate_password_hash

from .db import get_db, query

api = Blueprint("api", __name__, url_prefix="/api")
PER_PAGE = 12
MAX_SAFE_JS_ID = 2**53 - 1


class ApiError(Exception):
    def __init__(self, message, status=400, code="invalid_input", fields=None):
        self.message, self.status, self.code = message, status, code
        self.fields = fields or {}


def wire_ids(value):
    """Use decimal text only for identifiers a browser cannot represent exactly."""
    if isinstance(value, list):
        return [wire_ids(item) for item in value]
    if isinstance(value, dict):
        result = {}
        for key, item in value.items():
            is_id = key == "id" or key.endswith("_id")
            if is_id and type(item) is int and item > MAX_SAFE_JS_ID:
                result[key] = str(item)
            else:
                result[key] = wire_ids(item)
        return result
    return value


def success(data, status=200):
    return jsonify(ok=True, data=wire_ids(data)), status


def payload():
    if not request.is_json:
        raise ApiError("请使用 JSON 对象提交数据。")
    try:
        value = request.get_json(silent=True)
    except RecursionError:
        raise ApiError("提交的 JSON 嵌套层数过多。") from None
    if not isinstance(value, dict):
        raise ApiError("提交内容必须是有效的 JSON 对象。")
    return value


def text_field(data, key, minimum=0, maximum=1000, trim=True):
    value = data.get(key, "")
    if not isinstance(value, str):
        raise ApiError("请检查输入格式。", fields={key: "请输入文本。"})
    if trim:
        value = value.strip()
    try:
        value.encode("utf-8")
    except UnicodeError:
        raise ApiError("请检查输入内容。", fields={key: "文本包含无效字符。"}) from None
    if not minimum <= len(value) <= maximum or "\x00" in value:
        raise ApiError("请检查输入内容。", fields={key: f"长度须为 {minimum}～{maximum} 个字符。"})
    return value


def integer_field(data, key, minimum=1, maximum=9223372036854775807):
    value = data.get(key)
    if type(value) is not int or not minimum <= value <= maximum:
        raise ApiError("请检查输入内容。", fields={key: f"请输入 {minimum}～{maximum} 之间的整数。"})
    return value


def page_number(key="page"):
    value = request.args.get(key, "1")
    if not re.fullmatch(r"[1-9][0-9]{0,5}", value):
        raise ApiError("页码须为正整数。", fields={key: "请输入有效页码。"})
    return int(value)


def paginated(items, total, page):
    return {"items": items, "total": total, "page": page,
            "pages": (total + PER_PAGE - 1) // PER_PAGE, "per_page": PER_PAGE}


def viewer_id():
    return session.get("user_id", 0)


def login_required(func):
    @wraps(func)
    def wrapped(*args, **kwargs):
        if not viewer_id() or not query("SELECT id FROM users WHERE id=%s", (viewer_id(),), one=True):
            session.pop("user_id", None)
            raise ApiError("请先登录。", 401, "login_required")
        return func(*args, **kwargs)
    return wrapped


def require_work(work_id):
    if not query("SELECT id FROM works WHERE id=%s", (work_id,), one=True):
        raise ApiError("该作品不存在。", 404, "not_found")


def require_user(user_id):
    if not query("SELECT id FROM users WHERE id=%s", (user_id,), one=True):
        raise ApiError("用户不存在。", 404, "not_found")


def owned_list(list_id):
    row = query("SELECT id,user_id FROM lists WHERE id=%s FOR UPDATE", (list_id,), one=True)
    if not row:
        raise ApiError("豆列不存在。", 404, "not_found")
    if row["user_id"] != viewer_id():
        raise ApiError("只能修改自己的豆列。", 403, "forbidden")
    return row


def commit():
    get_db().commit()


def session_data():
    if "csrf_token" not in session:
        session["csrf_token"] = secrets.token_urlsafe(32)
    user = query("SELECT id,username,nickname FROM users WHERE id=%s", (viewer_id(),), one=True) if viewer_id() else None
    if viewer_id() and not user:
        session.pop("user_id", None)
    return {"user": user, "csrf_token": session["csrf_token"], "kinds": catalog_kinds()}


def catalog_kinds():
    return [row["kind"] for row in query("SELECT DISTINCT kind FROM works ORDER BY kind")]


@api.before_request
def check_csrf():
    for value in (request.view_args or {}).values():
        if isinstance(value, int) and not 1 <= value <= 9223372036854775807:
            raise ApiError("记录编号不正确。", 404, "not_found")
    if request.method in {"GET", "HEAD"}:
        for key in ("page", "review_page", "q", "tag", "kind", "sort", "rating", "owner", "work_id", "locate"):
            if len(request.args.getlist(key)) > 1:
                raise ApiError("查询参数重复。", fields={key: "该参数只能指定一次。"})
    if request.method not in {"GET", "HEAD", "OPTIONS"}:
        supplied = request.headers.get("X-CSRF-Token", "")
        expected = session.get("csrf_token", "")
        if not expected or not supplied or not supplied.isascii() or not hmac.compare_digest(supplied, expected):
            raise ApiError("页面会话已更新，请刷新后重试。", 400, "csrf_failed")


@api.get("/session")
def get_session():
    return success(session_data())


def account_response(user=None, *, registered=False):
    # 先准备完整响应。读取品类失败时，不能改变登录身份或留下未确认的注册记录。
    token = secrets.token_urlsafe(32)
    result = success({"user": user, "csrf_token": token, "kinds": catalog_kinds()},
                     201 if registered else 200)
    if registered:
        commit()
    session.clear()
    session["csrf_token"] = token
    if user:
        session["user_id"] = user["id"]
    return result


@api.post("/auth/register")
def register():
    data = payload()
    username = text_field(data, "username", 3, 32)
    if not re.fullmatch(r"[A-Za-z0-9_]{3,32}", username):
        raise ApiError("用户名格式不正确。", fields={"username": "使用 3～32 位英文字母、数字或下划线，区分大小写。"})
    nickname = text_field(data, "nickname", 1, 40)
    password = text_field(data, "password", 8, 128, trim=False)
    if not password.strip():
        raise ApiError("密码不能全部为空格。", fields={"password": "请输入有效密码。"})
    if query("SELECT id FROM users WHERE username=%s", (username,), one=True):
        raise ApiError("这个用户名已被使用。", 409, "duplicate", {"username": "请换一个用户名。"})
    row = query("""INSERT INTO users(username,password_hash,nickname) VALUES(%s,%s,%s)
                   RETURNING id,username,nickname""",
                (username, generate_password_hash(password), nickname), one=True)
    return account_response(row, registered=True)


@api.post("/auth/login")
def login():
    data = payload()
    username = text_field(data, "username", 1, 32)
    password = text_field(data, "password", 1, 128, trim=False)
    row = query("SELECT id,username,nickname,password_hash FROM users WHERE username=%s", (username,), one=True)
    if not row or not check_password_hash(row["password_hash"], password):
        raise ApiError("用户名或密码不正确。", 401, "invalid_credentials")
    return account_response({key: row[key] for key in ("id", "username", "nickname")})


@api.post("/auth/logout")
def logout():
    payload()
    return account_response()


WORK_SELECT = """
SELECT w.*,
    COALESCE((SELECT jsonb_agg(jsonb_build_object('id',t.id,'name',t.name) ORDER BY t.name)
        FROM work_tags wt JOIN tags t ON t.id=wt.tag_id WHERE wt.work_id=w.id),'[]'::jsonb) AS tags,
    round(stats.mean,2) AS average_rating, round(stats.mean * 2,1) AS display_score,
    stats.rating_count, stats.star_counts
FROM works w
CROSS JOIN LATERAL (
    SELECT avg(r.rating) AS mean, count(*) AS rating_count,
        jsonb_build_object('1',count(*) FILTER(WHERE r.rating=1),
                           '2',count(*) FILTER(WHERE r.rating=2),
                           '3',count(*) FILTER(WHERE r.rating=3),
                           '4',count(*) FILTER(WHERE r.rating=4),
                           '5',count(*) FILTER(WHERE r.rating=5)) AS star_counts
    FROM reviews r WHERE r.work_id=w.id
) stats
"""


def related_works(relation, params):
    # Keep one nested work object per association in a single query.
    rows = query("SELECT links.*, to_jsonb(book) AS work FROM (" + WORK_SELECT +
                 ") book JOIN (" + relation + ") links ON links.work_id=book.id ORDER BY links.position", params)
    for row in rows:
        del row["work_id"], row["position"]
    return rows


def get_work(work_id):
    row = query(WORK_SELECT + " WHERE w.id=%s", (work_id,), one=True)
    if not row:
        raise ApiError("该作品不存在。", 404, "not_found")
    return row


def like_pattern(value):
    return "%" + value.replace("\\", "\\\\").replace("%", "\\%").replace("_", "\\_") + "%"


def catalog_query(sort, where, locate=False):
    # Rank on the exact mean. Only load summaries, tags and star counts for the selected page.
    if sort == "rating":
        candidates = """SELECT w.id, avg(r.rating) AS mean, count(r.id) AS voters
                        FROM works w LEFT JOIN reviews r ON r.work_id=w.id""" + where + " GROUP BY w.id"
        order = "p.mean DESC NULLS LAST, p.voters DESC, p.id"
    else:
        candidates = "SELECT w.id,w.year,w.title FROM works w" + where
        order = "p.year DESC, p.id DESC" if sort == "recent" else "p.title, p.id"
    if locate:
        # 从详情返回时，按当前筛选和排序定位作品。目标已不在结果中时保留请求页。
        pages = f"""ranked AS MATERIALIZED (
            SELECT p.*, (row_number() OVER (ORDER BY {order}) - 1) / {PER_PAGE} + 1 AS page_no
            FROM ({candidates}) p
        ), page_books AS MATERIALIZED (
            SELECT * FROM ranked
            WHERE page_no = COALESCE((SELECT page_no FROM ranked WHERE id=%s), %s)
        )"""
    else:
        pages = f"""page_books AS MATERIALIZED (
            SELECT * FROM ({candidates}) p ORDER BY {order} LIMIT %s OFFSET %s
        )"""
    return f"""
        WITH {pages}
        SELECT book.*, mark.status AS my_status, mine.rating AS my_rating
               {", p.page_no" if locate else ""}
        FROM page_books p
        CROSS JOIN LATERAL ({WORK_SELECT} WHERE w.id=p.id) book
        LEFT JOIN work_statuses mark ON mark.work_id=p.id AND mark.user_id=%s
        LEFT JOIN reviews mine ON mine.work_id=p.id AND mine.user_id=%s
        ORDER BY {order}
    """


@api.get("/works")
def works():
    page = page_number()
    keyword = text_field(request.args, "q", 0, 200)
    sort = request.args.get("sort", "recent")
    if sort not in {"recent", "title", "rating"}:
        raise ApiError("排序方式不正确。", fields={"sort": "请选择有效排序。"})
    filters, params = [], []
    kind = request.args.get("kind", "")
    if kind and kind not in {"book", "movie", "music"}:
        raise ApiError("作品品类不正确。", fields={"kind": "请选择图书、电影或音乐。"})
    if kind:
        filters.append("w.kind=%s")
        params.append(kind)
    if keyword:
        filters.append("w.title ILIKE %s")
        params.append(like_pattern(keyword))
    tag = request.args.get("tag", "")
    if tag:
        if not re.fullmatch(r"[1-9][0-9]{0,18}", tag) or int(tag) > 9223372036854775807:
            raise ApiError("标签参数不正确。", fields={"tag": "请选择有效标签。"})
        filters.append("EXISTS(SELECT 1 FROM work_tags wt WHERE wt.work_id=w.id AND wt.tag_id=%s)")
        params.append(int(tag))
    where = " WHERE " + " AND ".join(filters) if filters else ""
    locate = request.args.get("locate")
    if locate is not None:
        if not re.fullmatch(r"[1-9][0-9]{0,18}", locate) or int(locate) > 9223372036854775807:
            raise ApiError("定位作品的编号不正确。", fields={"locate": "请输入有效的作品编号。"})
        bounds = [int(locate), page]
    else:
        bounds = [PER_PAGE, (page - 1) * PER_PAGE]
    total = query("SELECT count(*) AS n FROM works w" + where, tuple(params), one=True)["n"]
    items = query(catalog_query(sort, where, locate is not None),
                  tuple(params + bounds + [viewer_id(), viewer_id()]))
    if locate is not None and items:
        page = items[0]["page_no"]
        for item in items:
            del item["page_no"]
    result = paginated(items, total, page)
    result["tags"] = query("""SELECT t.id,t.name,
        ARRAY(SELECT DISTINCT x.kind FROM work_tags xt JOIN works x ON x.id=xt.work_id
              WHERE xt.tag_id=t.id ORDER BY x.kind) AS kinds
        FROM tags t WHERE EXISTS (
        SELECT 1 FROM work_tags wt JOIN works w ON w.id=wt.work_id
        WHERE wt.tag_id=t.id AND (%s='' OR w.kind=%s)
    ) ORDER BY t.name,t.id""", (kind, kind))
    result["kinds"] = catalog_kinds()
    return success(result)


REVIEW_SELECT = """
SELECT r.id,r.work_id,r.user_id,u.username,u.nickname,r.rating,r.body,r.created_at,r.updated_at,w.title AS work_title,
    (SELECT count(*) FROM review_likes rl WHERE rl.review_id=r.id) AS like_count,
    EXISTS(SELECT 1 FROM review_likes rl WHERE rl.review_id=r.id AND rl.user_id=%s) AS liked_by_me
FROM reviews r JOIN users u ON u.id=r.user_id JOIN works w ON w.id=r.work_id
"""


def review_page(where, params, page):
    total = query("SELECT count(*) AS n FROM reviews r WHERE " + where, params, one=True)["n"]
    items = query(REVIEW_SELECT + " WHERE " + where + " ORDER BY r.updated_at DESC,r.id DESC LIMIT %s OFFSET %s", (viewer_id(),) + tuple(params) + (PER_PAGE, (page - 1) * PER_PAGE))
    return paginated(items, total, page)


def work_review_page(work_id, page):
    rating = request.args.get("rating")
    if rating is None:
        return review_page("r.work_id=%s", (work_id,), page)
    if not re.fullmatch(r"[1-5]", rating):
        raise ApiError("请选择一个星级。", fields={"rating": "星级须为 1～5 的整数。"})
    return review_page("r.work_id=%s AND r.rating=%s", (work_id, int(rating)), page)


@api.get("/works/<int:work_id>")
def work_detail(work_id):
    work = get_work(work_id)
    own_review = query(REVIEW_SELECT + " WHERE r.work_id=%s AND r.user_id=%s", (viewer_id(), work_id, viewer_id()), one=True) if viewer_id() else None
    status = query("SELECT status FROM work_statuses WHERE work_id=%s AND user_id=%s", (work_id, viewer_id()), one=True) if viewer_id() else None
    comments = query("SELECT author,body,rating,published_at,source_url FROM source_comments WHERE work_id=%s ORDER BY published_at DESC NULLS LAST,id DESC", (work_id,))
    data = {"work": work, "own_review": own_review, "status": status["status"] if status else None, "source_comments": comments}
    if "review_page" in request.args or "rating" in request.args:
        data["reviews"] = work_review_page(work_id, page_number("review_page"))
    return success(data)


@api.get("/works/<int:work_id>/reviews")
def work_reviews(work_id):
    require_work(work_id)
    return success(work_review_page(work_id, page_number()))


@api.route("/works/<int:work_id>/review", methods=["PUT", "DELETE"])
@login_required
def own_review(work_id):
    require_work(work_id)
    expected = request.headers.get("X-Review-Version")
    if expected is not None:
        existing = query("""SELECT id,updated_at FROM reviews
                          WHERE user_id=%s AND work_id=%s FOR UPDATE""",
                         (viewer_id(), work_id), one=True)
        version = f"{existing['id']}:{existing['updated_at'].isoformat()}" if existing else "none"
        if expected != version:
            raise ApiError("评价已在其他页面更新，请先核对最新内容。", 409, "review_changed")
    if request.method == "DELETE":
        if expected != "none":
            query("DELETE FROM reviews WHERE user_id=%s AND work_id=%s", (viewer_id(), work_id))
        commit()
        return success({"deleted": True})
    data = payload()
    rating = integer_field(data, "rating", 1, 5)
    body = text_field(data, "body", 0, 1000)
    row = query("""INSERT INTO reviews(user_id,work_id,rating,body) VALUES(%s,%s,%s,%s)
        ON CONFLICT(user_id,work_id) DO UPDATE SET rating=EXCLUDED.rating,body=EXCLUDED.body,updated_at=
            CASE WHEN (reviews.rating,reviews.body) IS DISTINCT FROM (EXCLUDED.rating,EXCLUDED.body)
                 THEN clock_timestamp() ELSE reviews.updated_at END
        WHERE %s RETURNING id""", (viewer_id(), work_id, rating, body, expected != "none"), one=True)
    # No existing row can be locked on first publication. Let the unique index decide the race.
    if not row:
        raise ApiError("评价已在其他页面发表，请先核对最新内容。", 409, "review_changed")
    if not body:
        query("DELETE FROM review_likes WHERE review_id=%s", (row["id"],))
    result = query(REVIEW_SELECT + " WHERE r.id=%s", (viewer_id(), row["id"]), one=True)
    commit()
    return success(result)


@api.route("/works/<int:work_id>/status", methods=["PUT", "DELETE"])
@login_required
def work_status(work_id):
    require_work(work_id)
    if request.method == "DELETE":
        query("DELETE FROM work_statuses WHERE user_id=%s AND work_id=%s", (viewer_id(), work_id))
        commit()
        return success({"status": None})
    data = payload()
    status = data.get("status")
    if not isinstance(status, str) or status not in {"wish", "doing", "done"}:
        raise ApiError("请选择有效的作品状态。", fields={"status": "作品状态无效。"})
    query("""INSERT INTO work_statuses(user_id,work_id,status) VALUES(%s,%s,%s)
       ON CONFLICT(user_id,work_id) DO UPDATE SET status=EXCLUDED.status,updated_at=clock_timestamp()
       WHERE work_statuses.status IS DISTINCT FROM EXCLUDED.status""", (viewer_id(), work_id, status))
    commit()
    return success({"status": status})


@api.route("/reviews/<int:review_id>/like", methods=["POST", "DELETE"])
@login_required
def review_like(review_id):
    row = query("SELECT id,user_id,body FROM reviews WHERE id=%s FOR UPDATE", (review_id,), one=True)
    if not row:
        raise ApiError("这条短评已不存在。", 404, "not_found")
    if request.method == "POST":
        payload()
        if not row["body"].strip():
            raise ApiError("这条评价没有短评，无法点赞。", 400, "no_comment")
        if row["user_id"] == viewer_id():
            raise ApiError("请为其他用户的短评点赞。", 400, "own_review")
        if query("SELECT 1 FROM review_likes WHERE user_id=%s AND review_id=%s", (viewer_id(), review_id), one=True):
            raise ApiError("你已经赞过这条短评。", 409, "duplicate")
        query("INSERT INTO review_likes(user_id,review_id) VALUES(%s,%s)", (viewer_id(), review_id))
    else:
        query("DELETE FROM review_likes WHERE user_id=%s AND review_id=%s", (viewer_id(), review_id))
    count = query("SELECT count(*) AS n FROM review_likes WHERE review_id=%s", (review_id,), one=True)["n"]
    commit()
    return success({"like_count": count, "liked_by_me": request.method == "POST"})


USER_SELECT = """
SELECT u.id,u.username,u.nickname,u.created_at,
    (SELECT count(*) FROM follows f WHERE f.follower_id=u.id) AS following_count,
    (SELECT count(*) FROM follows f WHERE f.followed_id=u.id) AS follower_count,
    EXISTS(SELECT 1 FROM follows f WHERE f.follower_id=%s AND f.followed_id=u.id) AS is_following,
    (u.id=%s) AS is_self FROM users u
"""


def user_page(where="TRUE", params=(), page=1):
    total = query("SELECT count(*) AS n FROM users u WHERE " + where, params, one=True)["n"]
    items = query(USER_SELECT + " WHERE " + where + " ORDER BY u.created_at DESC,u.id DESC LIMIT %s OFFSET %s", (viewer_id(), viewer_id()) + tuple(params) + (PER_PAGE, (page - 1) * PER_PAGE))
    return paginated(items, total, page)


@api.get("/users")
def users():
    keyword = text_field(request.args, "q", 0, 100)
    where = "u.username ILIKE %s OR u.nickname ILIKE %s" if keyword else "TRUE"
    params = (like_pattern(keyword), like_pattern(keyword)) if keyword else ()
    return success(user_page(where, params, page_number()))


LIST_SELECT = """
SELECT l.id,l.user_id,u.username,u.nickname,l.name,l.description,l.created_at,
    (SELECT count(*) FROM list_items li WHERE li.list_id=l.id) AS item_count,
    (l.user_id=%s) AS is_owner FROM lists l JOIN users u ON u.id=l.user_id
"""


@api.get("/users/<int:user_id>")
def user_detail(user_id):
    user = query(USER_SELECT + " WHERE u.id=%s", (viewer_id(), viewer_id(), user_id), one=True)
    if not user:
        raise ApiError("用户不存在。", 404, "not_found")
    statuses = related_works("""SELECT work_id,status,updated_at,
        row_number() OVER (ORDER BY updated_at DESC,work_id DESC) AS position
        FROM work_statuses WHERE user_id=%s""", (user_id,))
    lists = query(LIST_SELECT + " WHERE l.user_id=%s ORDER BY l.created_at DESC,l.id DESC", (viewer_id(), user_id))
    return success({"user": user, "reviews": review_page("r.user_id=%s", (user_id,), 1), "statuses": statuses, "lists": lists})


@api.get("/users/<int:user_id>/reviews")
def user_reviews(user_id):
    require_user(user_id)
    return success(review_page("r.user_id=%s", (user_id,), page_number()))


@api.route("/users/<int:user_id>/follow", methods=["POST", "DELETE"])
@login_required
def follow(user_id):
    require_user(user_id)
    if user_id == viewer_id():
        raise ApiError("不能关注自己。", 400, "self_follow")
    if request.method == "POST":
        payload()
        if query("SELECT 1 FROM follows WHERE follower_id=%s AND followed_id=%s", (viewer_id(), user_id), one=True):
            raise ApiError("你已经关注了这位用户。", 409, "duplicate")
        query("INSERT INTO follows(follower_id,followed_id) VALUES(%s,%s)", (viewer_id(), user_id))
    else:
        query("DELETE FROM follows WHERE follower_id=%s AND followed_id=%s", (viewer_id(), user_id))
    user = query(USER_SELECT + " WHERE u.id=%s", (viewer_id(), viewer_id(), user_id), one=True)
    commit()
    return success(user)


@api.get("/users/<int:user_id>/following")
def following(user_id):
    require_user(user_id)
    return success(user_page("EXISTS(SELECT 1 FROM follows f WHERE f.follower_id=%s AND f.followed_id=u.id)", (user_id,), page_number()))


@api.get("/users/<int:user_id>/followers")
def followers(user_id):
    require_user(user_id)
    return success(user_page("EXISTS(SELECT 1 FROM follows f WHERE f.followed_id=%s AND f.follower_id=u.id)", (user_id,), page_number()))


@api.get("/feed")
@login_required
def feed():
    return success(review_page("EXISTS(SELECT 1 FROM follows f WHERE f.follower_id=%s AND f.followed_id=r.user_id)", (viewer_id(),), page_number()))


@api.route("/lists", methods=["GET", "POST"])
def lists():
    if request.method == "POST":
        return create_list()
    owner = request.args.get("owner", "")
    if owner not in {"", "me"}:
        raise ApiError("豆列筛选参数不正确。")
    if owner == "me" and not viewer_id():
        raise ApiError("请先登录。", 401, "login_required")
    work_id = request.args.get("work_id")
    if work_id is not None:
        if owner != "me" or not re.fullmatch(r"[1-9][0-9]{0,18}", work_id) or int(work_id) > 9223372036854775807:
            raise ApiError("按作品筛选时，请指定自己的豆列并提供有效的作品编号。")
        work_id = int(work_id)
        require_work(work_id)
    page = page_number()
    where, params = (" WHERE l.user_id=%s", (viewer_id(),)) if owner else ("", ())
    total = query("SELECT count(*) AS n FROM lists l" + where, params, one=True)["n"]
    items = query(LIST_SELECT + where + " ORDER BY l.created_at DESC,l.id DESC LIMIT %s OFFSET %s", (viewer_id(),) + params + (PER_PAGE, (page - 1) * PER_PAGE))
    if work_id is not None and items:
        included = query("""SELECT list_id FROM list_items WHERE work_id=%s
                           AND list_id = ANY(%s::bigint[])""", (work_id, [item["id"] for item in items]))
        ids = {row["list_id"] for row in included}
        for item in items:
            item["contains_work"] = item["id"] in ids
    return success(paginated(items, total, page))


@login_required
def create_list():
    data = payload()
    name = text_field(data, "name", 1, 80)
    description = text_field(data, "description", 0, 1000)
    row = query("INSERT INTO lists(user_id,name,description) VALUES(%s,%s,%s) RETURNING id", (viewer_id(), name, description), one=True)
    result = query(LIST_SELECT + " WHERE l.id=%s", (viewer_id(), row["id"]), one=True)
    commit()
    return success(result, 201)


@api.route("/lists/<int:list_id>", methods=["GET", "DELETE"])
def list_detail(list_id):
    if request.method == "DELETE":
        return delete_list(list_id)
    row = query(LIST_SELECT + " WHERE l.id=%s", (viewer_id(), list_id), one=True)
    if not row:
        raise ApiError("豆列不存在。", 404, "not_found")
    items = related_works("""SELECT work_id,recommendation,added_at,
        row_number() OVER (ORDER BY added_at,work_id) AS position
        FROM list_items WHERE list_id=%s""", (list_id,))
    return success({"list": row, "items": items})


@login_required
def delete_list(list_id):
    owned_list(list_id)
    query("DELETE FROM lists WHERE id=%s", (list_id,))
    commit()
    return success({"deleted": True})


@api.post("/lists/<int:list_id>/items")
@login_required
def add_list_item(list_id):
    owned_list(list_id)
    data = payload()
    # Accept a large ID exactly as returned by the work catalogue.
    identifier = data.get("work_id")
    if (isinstance(identifier, str) and re.fullmatch(r"[1-9][0-9]{15,18}", identifier)
            and int(identifier) > MAX_SAFE_JS_ID):
        data["work_id"] = int(identifier)
    work_id = integer_field(data, "work_id")
    recommendation = text_field(data, "recommendation", 1, 500)
    require_work(work_id)
    if query("SELECT 1 FROM list_items WHERE list_id=%s AND work_id=%s", (list_id, work_id), one=True):
        raise ApiError("这部作品已在豆列中。", 409, "duplicate")
    query("INSERT INTO list_items(list_id,work_id,recommendation) VALUES(%s,%s,%s)", (list_id, work_id, recommendation))
    commit()
    return success({"added": True}, 201)


@api.delete("/lists/<int:list_id>/items/<int:work_id>")
@login_required
def remove_list_item(list_id, work_id):
    owned_list(list_id)
    query("DELETE FROM list_items WHERE list_id=%s AND work_id=%s", (list_id, work_id))
    commit()
    return success({"deleted": True})
