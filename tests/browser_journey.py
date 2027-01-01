"""浏览器自动化测试。需要 Playwright 和已启动的本地服务。

运行：python tests/browser_journey.py --base-url http://127.0.0.1:5002
截图和运行结果默认写到项目外的 tmp/douban-ui。
"""
import argparse
import traceback
import json
import re
import os
from pathlib import Path
import subprocess
import sys
import time
import secrets
import urllib.request
import urllib.parse

from playwright.sync_api import sync_playwright, expect

ROOT = Path(__file__).resolve().parents[1]
PASSWORD = secrets.token_urlsafe(24)


def cleanup_usernames(attempted, created):
    """响应丢失也要核对本轮注册请求，只清理密码匹配的临时账号。"""
    code = """
import json, re, sys
from werkzeug.security import check_password_hash
from app import create_app
from app.db import query, get_db
data = json.load(sys.stdin)
missing = []
app = create_app()
with app.app_context():
    for name in data["names"]:
        if not re.fullmatch("uitest_[0-9a-f]{16}_[Ab]", name):
            raise ValueError("拒绝清理非测试账号。")
        row = query("SELECT id, password_hash FROM users WHERE username=%s FOR UPDATE",
                    (name,), one=True)
        if not row or not check_password_hash(row["password_hash"], data["password"]):
            if name in data["created"]:
                missing.append(name)
            continue
        removed = query("DELETE FROM users WHERE id=%s AND username=%s RETURNING username",
                        (row["id"], name), one=True)
        if not removed or removed["username"] != name:
            missing.append(name)
    get_db().commit()
if missing:
    raise RuntimeError("无法确认或清理已注册的测试账号，请核对数据库配置。")
"""
    candidates = [ROOT / ".venv/Scripts/python.exe", ROOT / ".venv/bin/python"]
    python = next((str(path) for path in candidates if path.exists()), sys.executable)
    payload = {"names": sorted(attempted | created), "created": sorted(created), "password": PASSWORD}
    cleanup = subprocess.run([python, "-c", code], cwd=ROOT, input=json.dumps(payload).encode("utf-8"),
                             capture_output=True, timeout=30)
    if cleanup.returncode:
        raise RuntimeError("请核对网站和测试使用的数据库、账号归属以及删除权限。")


def main():
    parser = argparse.ArgumentParser()
    parser.add_argument("--sample", action="store_true", help="按新导入的随附样本验证分页和评分结果")
    parser.add_argument("--base-url", default="http://127.0.0.1:5002")
    parser.add_argument("--artifacts", type=Path,
                        default=ROOT.parent / "tmp/douban-ui")
    args = parser.parse_args()
    base = args.base_url.rstrip("/")
    args.artifacts.mkdir(parents=True, exist_ok=True)
    suffix = secrets.token_hex(8)
    usernames = [f"uitest_{suffix}_A", f"uitest_{suffix}_b"]
    names = ["界面测试甲", "界面测试乙"]
    checks, browser_errors, network_errors = [], [], []
    browser_info = {}

    attempted, created = set(), set()

    def track_registration(request, *, confirmed=False):
        if request.method == "POST" and request.url == base + "/api/auth/register":
            user = json.loads(request.post_data)["username"]
            if user in usernames:
                attempted.add(user)
                if confirmed:
                    created.add(user)

    def track_account(response):
        if response.status == 201:
            track_registration(response.request, confirmed=True)

    def passed(name, expected, actual):
        checks.append({"步骤": name, "输入": {"本轮目录首项":work_title,"临时账号":usernames},
                       "预期": expected, "实际": actual, "结果": "通过"})

    def idle(page):
        page.locator("#main[aria-busy='false']").wait_for(timeout=15000)

    def visit(page, path):
        page.goto(base + "/#" + path)
        idle(page)

    def expect_error(page, action, method, endpoint, status, code):
        with page.expect_response(lambda response: response.url == base + "/api" + endpoint
                                  and response.request.method == method) as observed:
            action()
        response = observed.value
        assert response.status == status and response.json()["error"]["code"] == code

    def check_work_links(page, items):
        links = page.locator(".work-card h2 a")
        expect(links).to_have_text([item["title"] for item in items])
        assert links.evaluate_all("xs => xs.map(a => a.getAttribute('href'))") == [
            f"#/works/{item['id']}" for item in items
        ]

    def check_genre_cards(page, films):
        for card in page.locator(".work-card").all():
            title = card.locator("h2 a")
            expect(title).to_be_visible()
            kind = "电影 · 导演 " if title.inner_text() in films else "图书 · 作者 "
            expect(card.locator(".card-meta")).to_be_visible()
            expect(card.locator(".card-meta")).to_contain_text(kind)


    def confirm_action(page, action, *, accept):
        # 等本次确认框处理完毕，再触发下一次操作。
        def handle(dialog):
            dialog.accept() if accept else dialog.dismiss()

        page.once("dialog", handle)
        with page.expect_event("dialog", timeout=4000) as event:
            action()
        assert event.value.type == "confirm", event.value.message
        page.wait_for_function("document.readyState === 'complete'")

    def delay_response(page, method, ending, *, before_send=False):
        # 切页时可以先拦住请求，也可以让服务写入后再推迟响应。
        page.evaluate("""([method, ending, before]) => {
            const original = window.fetch;
            const hold = () => new Promise(resolve => { window.resumeResponse = resolve; });
            window.fetch = async (url, options) => {
                if (options?.method !== method || !url.endsWith(ending))
                    return original(url, options);
                window.fetch = original;
                if (before) await hold();
                const response = await original(url, options);
                if (!before) {
                    await response.clone().json();
                    await hold();
                }
                return response;
            };
        }""", [method, ending, before_send])

    def switch_before_save(page, method, endpoint, action, destination):
        delay_response(page, method, endpoint, before_send=True)
        action()
        page.wait_for_function("typeof window.resumeResponse === 'function'")
        page.evaluate("""path => new Promise(resolve => {
            window.addEventListener('hashchange', () => resolve(), {once:true});
            location.hash = '#' + path;
        })""", destination)
        expect(page.locator("#main")).to_have_attribute("aria-busy","true")
        release_response(page)
        idle(page)

    def release_response(page):
        page.evaluate("""async () => {
            window.resumeResponse();
            delete window.resumeResponse;
            await new Promise(requestAnimationFrame);
        }""")

    def miss_response(page, endpoint, *, method="PUT", commit):
        # 模拟请求未到达服务器，或服务器处理成功后浏览器未收到完整响应。
        page.evaluate("""([endpoint, method, commit]) => {
            const original = window.fetch;
            delete window.responseHeld;
            window.fetch = async (url, options) => {
                if (options?.method !== method || !url.endsWith(endpoint))
                    return original(url, options);
                window.fetch = original;
                if (commit) {
                    const result = await (await original(url, options)).json();
                    if (!result.ok) throw new Error('测试请求未成功');
                }
                return new Promise((resolve, reject) => {
                    options.signal?.addEventListener('abort', () => {
                        reject(new DOMException('请求已取消', 'AbortError'));
                    }, {once: true});
                    window.responseHeld = true;
                });
            };
        }""", [endpoint, method, commit])

    def truncate_response(page, method, endpoint):
        # 保留服务器的实际写入和成功状态码，只截断返回给网页的内容。
        page.evaluate("""([method, endpoint]) => {
            const original = window.fetch;
            window.fetch = async (url, options) => {
                if (options?.method !== method || !url.endsWith(endpoint)) return original(url, options);
                window.fetch = original;
                const res = await original(url, options);
                if (!res.ok) return res;
                const text = await res.text();
                return new Response(text.trim().slice(0, -1), {status:res.status});
            };
        }""", [method, endpoint])

    def no_overflow(page):
        sizes = page.evaluate("({width:innerWidth, document:document.documentElement.scrollWidth})")
        assert sizes["document"] <= min(sizes["width"], page.viewport_size["width"]) + 1, sizes

    def fits_container(locator):
        sizes = locator.evaluate("el => [el.scrollWidth, el.clientWidth]")
        assert 0 < sizes[0] <= sizes[1] + 1, sizes

    def register(page, user, nickname, next_path=None):
        visit(page, "/register" + ("?next=" + urllib.parse.quote("#" + next_path, safe="") if next_path else ""))
        page.get_by_label("用户名", exact=True).fill(user)
        page.get_by_label("昵称", exact=True).fill(nickname)
        page.get_by_label("密码", exact=True).fill(PASSWORD)
        page.get_by_role("button", name="注册并登录", exact=True).click()
        expect(page.locator("#account-nav .account-name")).to_have_text(nickname)
        idle(page)

    failed = None
    try:
        # 从目录首页选取第一部作品。
        with urllib.request.urlopen(base + "/api/works", timeout=10) as response:
            catalog = json.load(response)["data"]
            assert catalog.get("items"), "目录首页为空，需先导入样本"
            work = catalog["items"][0]
        if args.sample:
            counts = (catalog["total"], catalog["per_page"], catalog["pages"])
            assert counts == (39, 12, 4), f"预期作品数、每页条数和页数为 (39, 12, 4)，实际为 {counts}"
            assert set(catalog["kinds"]) == {"book", "movie", "music"}
            assert work["title"] == "灰姑娘谜局" and work["rating_count"] == 0
            assert work["star_counts"] == {str(star): 0 for star in range(1, 6)}
        mixed_catalog = any(kind in catalog["kinds"] for kind in ("movie", "music"))
        work_label = "作品" if mixed_catalog else "图书"
        work_id, work_title = work["id"], work["title"]
        review_body = "读后想再看一遍。<b>这里是文字，不是 HTML。</b>"
        list_name = "一起读的书"
        with sync_playwright() as p:
            channel="chromium" if Path(p.chromium.executable_path).exists() else "msedge"
            browser = p.chromium.launch(channel=channel, headless=True)
            browser_info = {"channel":channel, "version":browser.version}
            context_a = browser.new_context(viewport={"width": 1360, "height": 960}, locale="zh-CN")
            context_b = browser.new_context(viewport={"width": 1360, "height": 960}, locale="zh-CN")
            def record_failure(request):
                if request.resource_type in ("fetch", "xhr"):
                    network_errors.append({
                        "方法": request.method,
                        "路径": urllib.parse.urlsplit(request.url).path,
                        "错误": request.failure,
                    })

            def observe(page):
                page.on("request", track_registration)
                page.on("response", track_account)
                page.on("requestfailed", record_failure)
                page.on("pageerror", lambda error: browser_errors.append(str(error)))

            for context in (context_a, context_b):
                context.on("page", observe)
            page_a, page_b = context_a.new_page(), context_b.new_page()

            visit(page_a, "/works")
            expect(page_a.get_by_role("heading", name="发现作品", exact=True)).to_be_visible()
            assert page_a.locator(".work-card").count() > 0
            no_overflow(page_a)
            first_card = page_a.locator(".work-card").first
            expect(first_card.locator(".card-meta")).to_contain_text("图书 · 作者 ")
            tag = first_card.locator("a.tag").first
            if args.sample:
                tag = first_card.get_by_role("link", name="中国文学", exact=True)
            tag_name = tag.inner_text()
            tag_id = urllib.parse.parse_qs(urllib.parse.urlsplit(tag.get_attribute("href")[1:]).query)["tag"][0]
            if args.sample:
                assert tag_name == "中国文学"
                assert any(tag["name"] == tag_name and str(tag["id"]) == tag_id for tag in work["tags"])
            tag.click()
            expect(page_a.locator(".current-filter")).to_contain_text(tag_name)
            expect(page_a.locator("#work-tag option:checked")).to_have_text(tag_name)
            tagged = page_a.request.get(base + "/api/works", params={"tag": tag_id}).json()["data"]
            assert tagged["items"] and all(
                any(tag["name"] == tag_name for tag in item["tags"]) for item in tagged["items"]
            )
            check_work_links(page_a, tagged["items"])
            page_a.get_by_role("link", name="清除筛选", exact=True).click()
            expect(page_a.locator(".current-filter")).to_have_count(0)
            expect(first_card.get_by_role("link", name=work_title, exact=True)).to_be_visible()
            visit(page_a, "/works?kind=book&tag="+tag_id)
            page_a.get_by_role("link", name="清除筛选", exact=True).click()
            expect(page_a.get_by_role("navigation", name="作品品类").locator('[aria-current="page"]')).to_have_text("图书")
            for kind,label,credit in (("movie","电影","导演"),("music","音乐","表演者")):
                if kind not in catalog["kinds"]:
                    continue
                visit(page_a, "/works?kind=book")
                sample=page_a.request.get(base+"/api/works",params={"kind":kind}).json()["data"]["items"][0]
                query=sample["title"][:20].strip()
                page_a.get_by_label("作品名称",exact=True).fill(query)
                page_a.locator("#work-sort").select_option("title")
                page_a.get_by_role("navigation",name="作品品类").get_by_role("link",name=label,exact=True).click()
                expect(page_a.get_by_label("作品名称",exact=True)).to_have_value(query)
                expect(page_a.locator("#work-sort")).to_have_value("title")
                filters = {"q": query, "sort": "title", "kind": kind}
                params = urllib.parse.parse_qs(page_a.url.partition("?")[2])
                assert all(params.get(key) == [value] for key, value in filters.items())
                check_work_links(page_a, page_a.request.get(base + "/api/works", params=filters).json()["data"]["items"])
                title_link=page_a.get_by_role("link",name=sample["title"],exact=True)
                card=page_a.locator(".work-card").filter(has=title_link)
                byline=f"{label} · {credit} {sample['creator']}"
                expect(card.locator(".card-meta")).to_contain_text(byline)
                title_link.click()
                expect(page_a.locator(".detail-heading .director")).to_contain_text(byline)
                expect(page_a.get_by_role("heading",name="豆瓣短评摘录",exact=True)).to_be_visible()
            visit(page_a, "/works")
            first_card.click(position={"x": 45, "y": 58})
            expect(page_a.locator(".detail-intro h1")).to_have_text(work_title)
            expect(page_a.locator(".detail-intro .director")).to_contain_text("图书 · 作者 ")
            expect(page_a.get_by_role("link", name="豆瓣原条目 ↗")).to_be_visible()
            expect(page_a.get_by_role("link", name="豆瓣原条目 ↗")).to_have_attribute("href", work["source_url"])
            visit(page_a, "/works")
            expect(first_card).to_be_visible()
            if mixed_catalog and "movie" in catalog["kinds"] and "book" in catalog["kinds"]:
                catalog = page_a.request.get(base+"/api/works").json()["data"]
                shared = next((t for t in catalog["tags"] if t["name"]=="科幻" and "movie" in t["kinds"]), None)
                assert shared is not None, "示例数据中缺少图书和电影共用的科幻标签"
                if shared:
                    visit(page_a, "/works?tag="+str(shared["id"]))
                    if args.sample:
                        films = {"星际穿越", "流浪地球", "机器人总动员"}
                        titles = page_a.locator(".work-card h2 a")
                        expect(titles).to_have_count(5)
                        assert set(titles.all_text_contents()) == films | {"献给阿尔吉侬的花束", "世界诞生之日"}
                        check_genre_cards(page_a, films)
                    page_a.locator('[data-catalog-kind="movie"]').click()
                    expect(page_a.locator('#work-tag')).to_have_value(str(shared["id"]))
                    expect(page_a.locator('[aria-label="作品品类"] [aria-current]')).to_have_text("电影")
                    expect(page_a.locator('#work-tag option:checked')).to_have_text("科幻")
                    if args.sample:
                        expect(titles).to_have_count(3)
                        assert set(titles.all_text_contents()) == films
                        check_genre_cards(page_a, films)
                    visit(page_a, "/works")
            passed("访客浏览", "桌面无横向溢出，标签筛选与卡片跳转各自生效", f"首页显示 {page_a.locator('.work-card').count()} 部作品，按{tag_name}筛选，从作品卡片进入详情，可查看豆瓣原条目")
            page_a.get_by_label("作品名称", exact=True).fill(work_title)
            page_a.get_by_role("button", name="搜索", exact=True).click()
            expect(page_a.locator(".work-card")).to_have_count(1)
            check_work_links(page_a, [work])
            page_a.locator(".work-card h2 a").first.click()
            expect(page_a.get_by_role("heading", name=work_title, exact=True)).to_be_visible()
            expect(page_a.locator(".score-label").filter(has_text="豆瓣评分")).to_be_visible()
            expect(page_a.locator(".score-label").filter(has_text="站内评分")).to_be_visible()

            def check_scores(site, count):
                panel = page_a.locator("#scores .score-pair")
                expect(panel.locator(".score-label")).to_have_text(["站内评分", "豆瓣评分"])
                expect(panel.locator(".score-value")).to_have_text([
                    f"{site} / 10 分", f"{float(work['source_rating']):.1f} / 10 分"
                ])
                expect(panel.locator(".tiny")).to_have_text([
                    f"{count} 人评分", f"{work['source_rating_count']:,} 人评价"
                ])
                for field in panel.locator(".score-label, .score-value, .tiny").all():
                    expect(field).to_be_visible()

            if args.sample:
                check_scores("—", 0)
            expect(page_a.get_by_role("heading", name="豆瓣短评摘录", exact=True)).to_be_visible()
            expect(page_a.locator(".source-comment a").first).to_have_attribute("href", re.compile(r"^https://"))
            sources = page_a.request.get(f"{base}/api/works/{work_id}").json()["data"]["source_comments"]
            assert sources
            rows = page_a.locator(".source-comment")
            expect(rows).to_have_count(len(sources))
            for index, source in enumerate(sources):
                expect(rows.nth(index).locator("p")).to_have_text(source["body"])
                expect(rows.nth(index).locator("a")).to_have_attribute("href", source["source_url"])
                expect(rows.nth(index).locator("a")).to_be_visible()
                expect(rows.nth(index).locator("p")).to_be_visible()
            passed("关键词与详情", "按书名查找图书，分别显示豆瓣评分和站内评分，并注明豆瓣短评的出处", f"只查到《{work_title}》。两种评分分别显示，豆瓣短评附原文链接")

            assert len(work["summary"]) > 450, "请使用随附的长简介样本运行浏览器测试"
            expand = page_a.get_by_role("button", name="展开完整简介", exact=True)
            expect(expand).to_be_visible()
            expect(page_a.locator("#summary-full")).not_to_be_visible()
            expand.click()
            full = page_a.locator("#summary-full")
            expect(full).to_be_visible()
            assert full.text_content() == work["summary"]
            page_a.get_by_role("button", name="收起简介", exact=True).click()
            expect(full).not_to_be_visible()
            passed("长简介展开收起", "默认收起，展开后与接口全文一致", "全文逐字相同，可再次收起")

            page_a.get_by_role("link", name="登录后记录", exact=True).click()
            page_a.locator("#account-nav").get_by_role("link",name="注册",exact=True).click()
            page_a.locator("#account-nav").get_by_role("link",name="登录",exact=True).click()
            next_target=urllib.parse.parse_qs(urllib.parse.urlparse(page_a.url).fragment.split("?",1)[1])["next"][0]
            assert next_target==f"#/works/{work_id}?edit=status",next_target
            page_a.get_by_role("link", name="创建账号", exact=True).click()
            page_a.get_by_label("用户名", exact=True).fill(usernames[0])
            page_a.get_by_label("昵称", exact=True).fill(names[0])
            password_input = page_a.get_by_label("密码", exact=True)
            password_input.fill("📚" * 7)
            assert not password_input.evaluate("el=>el.checkValidity()")
            password_input.fill("📚" * 8)
            assert password_input.evaluate("el=>el.checkValidity()")
            page_a.get_by_label("密码", exact=True).fill(PASSWORD)
            page_a.get_by_role("button", name="注册并登录", exact=True).click()
            expect(page_a.get_by_role("heading", name=work_title, exact=True)).to_be_visible()
            expect(page_a.locator("#account-nav .account-name")).to_have_text(names[0])
            expect(page_a.locator("#my-review")).to_be_focused()
            expect(page_a).to_have_url(base + "/" + next_target)
            passed("注册后返回原作品", "在图书详情页注册后自动返回该书的详情页", page_a.url)

            page_a.get_by_role("link",name="写我的评价",exact=True).click()
            placement=page_a.evaluate("({panel:document.querySelector('#my-review').getBoundingClientRect().top, input:document.querySelector('#review-body').getBoundingClientRect().top,header:document.querySelector('.site-header').getBoundingClientRect().bottom,height:innerHeight,focused:document.activeElement.id})")
            assert placement["panel"]>=placement["header"] and placement["input"]<placement["height"],placement
            assert placement["focused"]=="review-body",placement
            star_positions=page_a.locator(".rating-options label").evaluate_all("nodes=>nodes.map(n=>n.getBoundingClientRect().top)")
            assert max(star_positions)-min(star_positions)<2,star_positions
            page_a.set_viewport_size({"width":740,"height":360})
            page_a.get_by_role("link",name="写我的评价",exact=True).click()
            expect(page_a.locator("#review-body")).to_be_focused()
            expect(page_a.locator("#review-body")).to_be_in_viewport(ratio=0.95)
            assert page_a.locator("#review-body").evaluate(
                "el=>el.getBoundingClientRect().top>=document.querySelector('.site-header').getBoundingClientRect().bottom")
            page_a.set_viewport_size({"width":1360,"height":960})
            page_a.locator(".rating-options label").filter(has=page_a.locator("input[value='1']")).click()
            discard = page_a.get_by_role("button", name="放弃草稿", exact=True)
            confirm_action(page_a, discard.click, accept=False)
            expect(page_a.locator(".rating-options input:checked")).to_have_value("1")
            confirm_action(page_a, discard.click, accept=True)
            expect(page_a.locator(".rating-options input:checked")).to_have_count(0)
            expect(discard).to_be_hidden()
            passed("星级选择与放弃草稿", "取消操作时保留星级，确认放弃后清空", "取消后仍选中 1 星，确认放弃后无选中项")

            expand.click()
            page_a.locator("#review-body").fill("临时短评")
            delay_response(page_a, "PUT", f"/works/{work_id}/status")
            page_a.get_by_role("button", name="想读", exact=True).click()
            page_a.wait_for_function("typeof window.resumeResponse === 'function'")
            expect(page_a.locator(".status-controls button:disabled")).to_have_count(3)
            page_a.locator("#review-body").fill("临时短评，继续输入")
            release_response(page_a)
            expect(page_a.get_by_text("当前：想读", exact=True)).to_be_visible()
            expect(page_a.locator("#review-body")).to_have_value("临时短评，继续输入")
            expect(page_a.locator(".personal-panel .counter")).to_have_text("9 / 1000")
            expect(full).to_be_visible()
            assert full.text_content() == work["summary"]
            page_a.get_by_role("button",name="收起简介",exact=True).click()
            expect(page_a.locator(".status-controls [aria-pressed=true]")).to_have_text("想读")
            truncate_response(page_a, "PUT", f"/works/{work_id}/status")
            page_a.get_by_role("button", name="在读", exact=True).click()
            expect(page_a.locator("#reading-state")).to_have_text("当前：在读")
            expect(page_a.locator("#review-body")).to_have_value("临时短评，继续输入")
            assert page_a.request.get(f"{base}/api/works/{work_id}").json()["data"]["status"] == "doing"
            page_a.get_by_role("button", name="想读", exact=True).click()
            expect(page_a.locator("#reading-state")).to_have_text("当前：想读")
            page_a.locator(".rating-options label").filter(has=page_a.locator("input[value='4']")).click()
            page_a.get_by_label("短评 （选填）").fill(review_body)
            switch_before_save(page_a,"PUT",f"/works/{work_id}/review",
                               page_a.get_by_role("button", name="发表评价", exact=True).click,
                               f"/works/{work_id}?rating=4")
            expect(page_a.locator("#reviews .inline-count")).to_contain_text("4 星")
            expect(page_a.get_by_role("button", name="保存修改", exact=True)).to_be_visible()
            expect(page_a.locator(".review-body").filter(has_text=review_body)).to_be_visible()
            expect(page_a.locator(".review-card").filter(has_text=review_body).locator(".stars")).to_have_attribute("aria-label", "4 星")
            expect(page_a.get_by_role("radio", name="4 星", exact=True)).to_be_checked()
            assert page_a.locator(".review-body b").count() == 0
            visit(page_a,f"/works/{work_id}")
            expect(page_a.locator("#review-body")).to_have_value(review_body)
            expect(page_a.locator("#scores .score-value").first).to_contain_text("/ 10 分")
            expect(page_a.locator("#reading-state")).to_have_text("当前：想读")
            expect(page_a.locator(".review-body").filter(has_text=review_body)).to_have_text(review_body)
            if args.sample:
                check_scores("8.0", 1)
            passed("状态标记与评价", "显示“想读”标记、4 星评分和短评，短评中的 HTML 标签作为普通文本显示", "记录和评价均可见，短评中的标签按普通文本显示")

            page_a.locator(".rating-options label").filter(has=page_a.locator("input[value='5']")).click()
            updated_body = "第二次阅读后，人物的选择更清楚了。"
            page_a.get_by_label("短评 （选填）").fill(updated_body)
            page_a.route(f"**/api/works/{work_id}/review", lambda route: route.abort(), times=1)
            page_a.get_by_role("button", name="保存修改", exact=True).click()
            expect(page_a.locator("form[data-form='review'] .form-error")).to_contain_text("暂未查到这次变更")
            expect(page_a.get_by_label("短评 （选填）")).to_have_value(updated_body)
            expect(page_a.get_by_role("radio", name="5 星", exact=True)).to_be_checked()
            previous = page_a.request.get(f"{base}/api/works/{work_id}").json()["data"]["own_review"]
            assert (previous["rating"], previous["body"]) == (4, review_body)
            expect(page_a.get_by_role("button", name="保存修改", exact=True)).to_be_enabled()
            delay_response(page_a, "PUT", f"/works/{work_id}/review")
            page_a.get_by_role("button", name="保存修改", exact=True).click()
            page_a.wait_for_function("typeof window.resumeResponse === 'function'")
            expect(page_a.locator("#review-body")).to_be_disabled()
            expect(page_a.get_by_role("radio", name="4 星", exact=True)).to_be_disabled()
            expect(page_a.locator('[data-action="delete-review"]')).to_be_disabled()
            expect(page_a.locator('form[data-form="review"] [type="submit"]')).to_be_disabled()
            release_response(page_a)
            expect(page_a.locator(".review-body").filter(has_text=updated_body)).to_be_visible()
            expect(page_a.locator(".review-body").filter(has_text=updated_body)).to_have_text(updated_body)
            expect(page_a.locator("#review-body")).to_be_enabled()
            expect(page_a.get_by_role("radio", name="5 星", exact=True)).to_be_checked()
            retried = page_a.request.get(f"{base}/api/works/{work_id}").json()["data"]["own_review"]
            assert (retried["rating"], retried["body"]) == (5, updated_body)
            def lose_reply(route):
                response = route.fetch()
                assert response.status == 200
                route.abort("connectionreset")

            updated_body = "再次阅读时，我更理解人物的选择。"
            page_a.locator("#review-body").fill(updated_body)
            # 保留拦截直到页面收到核对结果，避免在紧随 PUT 的 GET 发出时切换拦截状态。
            review_url = f"**/api/works/{work_id}/review"
            page_a.route(review_url, lose_reply)
            with page_a.expect_response(lambda rr: rr.request.method=="GET" and
                                        rr.url.split("?")[0]==f"{base}/api/works/{work_id}") as checked:
                page_a.get_by_role("button", name="保存修改", exact=True).click()
            assert checked.value.status == 200
            saved = checked.value.json()["data"]["own_review"]
            page_a.unroute(review_url, lose_reply)
            assert saved["body"] == updated_body and saved["rating"] == 5
            expect(page_a.locator(".review-body").filter(has_text=updated_body)).to_be_visible()
            expect(page_a.locator(".review-body").filter(has_text=updated_body)).to_have_text(updated_body)
            expect(page_a.locator("#review-body")).to_be_enabled()
            passed("保存失败与重试", "断线后核对评价，未保存时保留输入", "请求未送达时可以重试，保存后丢失响应时能读回新短评")
            page_a.clock.install()
            pending_body = "这条短评在等待超时后仍应保留。"
            page_a.locator("#review-body").fill(pending_body)
            miss_response(page_a, f"/works/{work_id}/review", commit=False)
            page_a.get_by_role("button", name="保存修改", exact=True).click()
            page_a.wait_for_function("window.responseHeld === true")
            expect(page_a.locator("#review-body")).to_be_disabled()
            page_a.clock.fast_forward(21_000)
            expect(page_a.locator("form[data-form='review'] .form-error")).to_contain_text("暂未查到这次变更")
            expect(page_a.locator("#review-body")).to_have_value(pending_body)
            expect(page_a.get_by_role("radio", name="5 星", exact=True)).to_be_checked()
            expect(page_a.get_by_role("button", name="保存修改", exact=True)).to_be_enabled()
            expect(page_a.locator(".review-body").filter(has_text=updated_body)).to_be_visible()
            expect(page_a.locator(".review-body").filter(has_text=updated_body)).to_have_text(updated_body)
            unchanged = page_a.request.get(f"{base}/api/works/{work_id}").json()["data"]["own_review"]
            assert (unchanged["rating"], unchanged["body"]) == (5, updated_body)
            writes = []

            def record_review_write(request):
                if request.method == "PUT" and request.url == f"{base}/api/works/{work_id}/review":
                    writes.append(request.url)

            page_a.on("request", record_review_write)
            miss_response(page_a, f"/works/{work_id}/review", commit=True)
            page_a.get_by_role("button", name="保存修改", exact=True).click()
            page_a.wait_for_function("window.responseHeld === true")
            page_a.locator("#review-body").evaluate("el => el.dataset.original = 'yes'")
            page_a.route(f"**/api/works/{work_id}?review_page=*", lambda route: route.abort(), times=1)
            page_a.clock.fast_forward(21_000)
            expect(page_a.locator("#review-body[data-original=yes]")).to_have_value(pending_body)
            expect(page_a.locator("#review-body")).to_be_enabled()
            expect(page_a.locator(".form-error")).to_contain_text("暂时无法核对评价")
            continued_body = pending_body + "恢复连接前补写的一句。"
            page_a.locator("#review-body").fill(continued_body)
            with page_a.expect_response(lambda response: response.request.method == "GET" and f"/api/works/{work_id}?" in response.url):
                page_a.get_by_role("button", name="重新核对评价", exact=True).click()
            expect(page_a.get_by_text("已核对，评价已保存。", exact=True)).to_be_visible()
            expect(page_a.locator(".review-body").filter(has_text=pending_body)).to_have_count(1)
            expect(page_a.locator(".review-body").filter(has_text=pending_body)).to_have_text(pending_body)
            expect(page_a.locator("#review-body")).to_be_enabled()
            expect(page_a.locator("#review-body")).to_have_value(continued_body)
            expect(page_a.locator(".review-conflict")).to_have_count(0)
            page_a.remove_listener("request", record_review_write)
            assert len(writes) == 1, f"保存和重新核对期间共发出 {len(writes)} 次评价写入请求"
            # 模拟超时时浏览器时钟会跳过提示的显示时间，先记录提示，再核对接口和页面。
            page_a.evaluate("""() => {
                const box = document.getElementById("notifications");
                window.reviewMessages = [];
                window.reviewObserver = new MutationObserver(records => {
                    for (const record of records)
                        for (const node of record.addedNodes) window.reviewMessages.push(node.textContent);
                });
                window.reviewObserver.observe(box, {childList: true});
            }""")
            miss_response(page_a, f"/works/{work_id}/review", method="DELETE", commit=True)
            confirm_action(page_a, lambda: page_a.get_by_role("button", name="删除我的评分与短评", exact=True).click(), accept=True)
            page_a.wait_for_function("window.responseHeld === true")
            with page_a.expect_response(lambda r: r.request.method == "GET" and r.url.startswith(f"{base}/api/works/{work_id}?")) as checked:
                page_a.clock.fast_forward(21_000)
            assert checked.value.ok and checked.value.json()["data"]["own_review"] is None
            page_a.wait_for_function("window.reviewMessages.includes('已核对，评价已删除。')")
            page_a.evaluate("window.reviewObserver.disconnect()")
            expect(page_a.get_by_role("button", name="发表评价", exact=True)).to_be_enabled()
            expect(page_a.locator(".review-body").filter(has_text=pending_body)).to_have_count(0)
            truncate_response(page_a, "PUT", f"/works/{work_id}/review")
            page_a.locator(".rating-options label").filter(has=page_a.locator("input[value='5']")).click()
            page_a.locator("#review-body").fill(updated_body)
            page_a.get_by_role("button", name="发表评价", exact=True).click()
            expect(page_a.locator(".review-body").filter(has_text=updated_body)).to_be_visible()
            expect(page_a.locator(".review-body").filter(has_text=updated_body)).to_have_text(updated_body)
            expect(page_a.locator(".review-body").filter(has_text=updated_body)).to_have_count(1)
            expect(page_a.get_by_role("button", name="保存修改", exact=True)).to_be_enabled()
            passed("评价超时、核对失败与恢复", "核对失败时保留原表单，可以继续编辑并再次读取结果。", "未写入时可重试。从再次提交到重新核对结束只发出一次保存请求，页面只显示一条已保存短评，核对前补写的草稿仍在。删除后可重新发表。")

            page_a.locator("#review-body").fill("还没有保存的内容")
            original_entry = page_a.evaluate("[history.length, location.href]")
            confirm_action(page_a, lambda: page_a.get_by_role("link", name="作品", exact=True).click(), accept=False)
            expect(page_a.get_by_label("短评 （选填）")).to_have_value("还没有保存的内容")
            assert page_a.evaluate("[history.length, location.href]") == original_entry
            expect(page_a.locator(".detail-intro h1")).to_have_text(work_title)
            page_a.get_by_label("短评 （选填）").fill(updated_body)
            page_a.get_by_role("button", name="保存修改", exact=True).click()
            expect(page_a.locator(".review-body").filter(has_text=updated_body)).to_be_visible()
            passed("未保存的评价", "取消离开后仍显示原作品和草稿", "取消离开，原输入保留")

            register(page_b, usernames[1], names[1], f"/works/{work_id}")
            review_a = page_b.locator(".review-card").filter(has_text=updated_body)
            peer_b=context_b.new_page()
            visit(peer_b,f"/works/{work_id}")
            peer_review=peer_b.locator(".review-card").filter(has_text=updated_body)
            expect(peer_review.get_by_role("button",name="有用 0",exact=True)).to_be_visible()
            reviewer_path=review_a.locator(".review-name").get_attribute("href")[1:]
            switch_before_save(page_b, "POST", "/like",
                               review_a.get_by_role("button", name="有用 0", exact=True).click, reviewer_path)
            expect(review_a.get_by_role("button", name="已点赞 1", exact=True)).to_be_visible()
            visit(page_b, f"/works/{work_id}")
            expect(review_a.get_by_role("button", name="已点赞 1", exact=True)).to_be_visible()
            like_path = "/reviews/" + review_a.locator(".like-button").get_attribute("data-review-id") + "/like"
            expect_error(peer_b, peer_review.get_by_role("button", name="有用 0", exact=True).click,
                         "POST", like_path, 409, "duplicate")
            expect(peer_review.get_by_role("button",name="已点赞 1",exact=True)).to_be_visible()
            expect(review_a.get_by_role("button", name="已点赞 1", exact=True)).to_be_visible()
            visit(page_a,"/me")
            own_card=page_a.locator(".review-card").filter(has_text=updated_body)
            expect(own_card.get_by_text("有用 1", exact=True)).to_be_visible()
            expect(own_card.locator('.like-button, [data-action="like"]')).to_have_count(0)
            passed("作者查看短评点赞数", "作者可以查看点赞数，但不能给自己的短评点赞", "页面显示“有用 1”，作者看不到点赞按钮")
            review_a.get_by_role("button", name="已点赞 1", exact=True).click()
            expect(review_a.get_by_role("button", name="有用 0", exact=True)).to_be_visible()
            passed("短评点赞与取消", "点赞数从 0 增至 1，取消后回到 0。重复点赞时，另一页面也显示已点赞", "两个标签页均显示“已点赞 1”，在第一个标签页取消后，该页显示“有用 0”")

            visit(peer_b,reviewer_path)
            expect(peer_b.get_by_role("button",name="关注",exact=True)).to_be_visible()
            review_a.locator(".review-name").click()
            switch_before_save(page_b,"POST","/follow",
                               page_b.get_by_role("button", name="关注", exact=True).click, "/feed")
            expect(page_b.locator(".review-body").filter(has_text=updated_body)).to_be_visible()
            expect(page_b.locator(".review-body").filter(has_text=updated_body)).to_have_text(updated_body)
            visit(page_b,reviewer_path)
            expect(page_b.get_by_role("button", name="已关注 · 取消", exact=True)).to_be_visible()
            expect_error(peer_b, peer_b.get_by_role("button", name="关注", exact=True).click,
                         "POST", reviewer_path + "/follow", 409, "duplicate")
            expect(peer_b.get_by_role("button",name="已关注 · 取消",exact=True)).to_be_visible()
            expect(page_b.get_by_role("button", name="已关注 · 取消", exact=True)).to_be_visible()
            peer_b.close()
            page_b.get_by_role("link", name="关注动态", exact=True).click()
            expect(page_b.locator(".review-body").filter(has_text=updated_body)).to_be_visible()
            expect(page_b.locator(".review-body").filter(has_text=updated_body)).to_have_text(updated_body)
            expect(review_a.locator(".review-name")).to_have_text(names[0])
            expect(review_a.locator(".review-person .small a")).to_have_attribute("href", f"#/works/{work_id}")
            def long_title(route):
                response = route.fetch()
                payload = response.json()
                payload["data"]["items"][0]["work_title"] = "W" * 200
                route.fulfill(response=response, json=payload)

            feed_view = context_b.new_page()
            feed_view.set_viewport_size({"width": 320, "height": 780})
            feed_view.route("**/api/feed?*", long_title)
            visit(feed_view, "/feed")
            expect(feed_view.get_by_role("link", name="W" * 200, exact=True)).to_be_visible()
            fits_container(feed_view.locator(".review-person").first)
            no_overflow(feed_view)
            feed_view.close()
            passed("关注与动态", "关注甲后可查看甲的评价，重复关注后两页状态一致", "两页均显示已关注，动态中可见甲的评价")

            visit(page_a, "/me?tab=followers")
            follower = page_a.locator(".person-info").filter(has=page_a.get_by_role("link", name=names[1], exact=True))
            expect(follower.locator("p")).to_contain_text(f"@{usernames[1]} ·")
            expect(follower.locator("p")).to_be_visible()
            visit(page_a, "/me?tab=statuses")
            status_card=page_a.locator(".status-card").filter(has_text=work_title)
            expect(status_card.locator("h3 a")).to_have_text(work_title)
            expect(status_card.locator(".small")).to_have_text(f"图书 · 作者 {work['creator']} · {work['year']} 年")
            wish,done=("想读 / 想看 / 想听","已完成") if mixed_catalog else ("想读","读过")
            page_a.get_by_role("link",name=f"{done} 0",exact=True).click()
            expect(page_a.get_by_text(f"暂无“{done}”的{work_label}",exact=True)).to_be_visible()
            expect(page_a.locator(".status-card")).to_have_count(0)
            page_a.get_by_role("link",name=f"{wish} 1",exact=True).click()
            expect(status_card.locator(".badge")).to_have_text("想读")
            expect(status_card.locator(".small")).to_have_text(f"图书 · 作者 {work['creator']} · {work['year']} 年")
            expect(status_card.locator(".badge")).to_be_visible()
            expect(status_card.locator(".small")).to_be_visible()
            passed("个人记录", "粉丝和状态标记与之前的操作一致，筛选后仍显示对应的阅读状态", "甲的粉丝中有乙，想读的图书显示作者和阅读状态")

            visit(page_b, f"/works/{work_id}")
            page_b.get_by_role("button", name="＋ 加入我的豆列", exact=True).click()
            expect(page_b.get_by_role("dialog")).to_be_visible()
            expect(page_b.get_by_role("heading", name="创建豆列", exact=True)).to_be_visible()
            page_b.get_by_label("豆列名称", exact=True).fill(list_name)
            confirm_action(page_b, lambda: page_b.keyboard.press("Escape"), accept=False)
            expect(page_b.get_by_label("豆列名称", exact=True)).to_have_value(list_name)
            page_b.get_by_label("简介 （选填）").fill("从一本书开始。\n记录愿意再次翻开的篇章。")
            page_b.get_by_role("button", name="创建豆列", exact=True).click()
            expect(page_b.get_by_label("选择豆列", exact=True)).to_be_visible()
            page_b.get_by_label("推荐语", exact=True).fill("人物和日常细节都值得慢慢读。")
            delay_response(page_b, "POST", "/items")
            page_b.get_by_role("button", name="加入豆列", exact=True).click()
            page_b.wait_for_function("typeof window.resumeResponse === 'function'")
            expect(page_b.locator("#recommendation")).to_be_disabled()
            confirm_action(page_b, lambda: page_b.keyboard.press("Escape"), accept=True)
            expect(page_b.get_by_role("dialog")).not_to_be_visible()
            page_b.get_by_role("button",name="＋ 加入我的豆列",exact=True).click()
            page_b.get_by_label("推荐语",exact=True).fill("再次加入时仍保留的推荐语")
            release_response(page_b)
            expect(page_b.get_by_role("dialog")).to_be_visible()
            expect(page_b.locator("#recommendation")).to_have_value("再次加入时仍保留的推荐语")
            passed("延迟响应与推荐语保存", "上次提交的结果不能覆盖新输入", "关闭后重新填写，第一次请求返回时新推荐语仍在")
            expect(page_b.locator("#target-list option:checked")).to_contain_text("已加入")
            expect(page_b.locator("#membership-note")).to_contain_text("已在你的所有豆列中")
            expect(page_b.get_by_role("button",name="加入豆列",exact=True)).to_be_disabled()
            expect(page_b.get_by_label("推荐语",exact=True)).to_have_value("再次加入时仍保留的推荐语")
            page_b.get_by_role("button",name="＋ 新建一个豆列").click()
            page_b.keyboard.press("Escape")
            expect(page_b.locator("#recommendation")).to_have_value("再次加入时仍保留的推荐语")
            page_b.get_by_role("button",name="＋ 新建一个豆列").click()
            second_name="另一个豆列"+"秋"*74+"末"
            page_b.locator("#list-name").fill(second_name)
            with page_b.expect_response(lambda r: r.url == base + "/api/lists" and r.request.method == "POST") as new_list:
                page_b.get_by_role("button",name="创建豆列",exact=True).click()
            expect(page_b.locator("#recommendation")).to_have_value("再次加入时仍保留的推荐语")
            expect(page_b.locator("#target-list option:checked")).to_contain_text("另一个豆列")
            expect(page_b.locator("#selected-list-name")).to_contain_text(second_name)
            expect(page_b.get_by_role("button",name="加入豆列",exact=True)).to_be_enabled()
            assert new_list.value.status == 201
            created_list = new_list.value.json()["data"]
            assert created_list["name"] == second_name
            expect(page_b.locator("#target-list")).to_have_value(str(created_list["id"]))
            page_b.locator("#target-list").select_option(index=1)
            expect(page_b.get_by_role("button",name="加入豆列",exact=True)).to_be_disabled()
            page_b.locator("#target-list").select_option(index=0)
            expect(page_b.get_by_role("button",name="加入豆列",exact=True)).to_be_enabled()
            expect(page_b.locator("#recommendation")).to_have_value("再次加入时仍保留的推荐语")
            passed("新建豆列时保留推荐语","取消或完成创建后均保留推荐语","两次操作后推荐语都没有变化，创建成功后自动选中新豆列")
            target=page_b.locator("#target-list").input_value()
            token_b=page_b.request.get(base+"/api/session").json()["data"]["csrf_token"]
            added_elsewhere=page_b.request.post(
                base+f"/api/lists/{target}/items",headers={"X-CSRF-Token":token_b},
                data={"work_id":work_id,"recommendation":"先从会话的另一处写入。"})
            assert added_elsewhere.status==201
            expect_error(page_b, page_b.get_by_role("button", name="加入豆列", exact=True).click,
                         "POST", f"/lists/{target}/items", 409, "duplicate")
            expect(page_b.locator("#target-list option:checked")).to_contain_text("已加入")
            expect(page_b.get_by_role("button",name="加入豆列",exact=True)).to_be_disabled()
            expect(page_b.locator("#recommendation")).to_have_value("再次加入时仍保留的推荐语")
            stored = page_b.request.get(base + f"/api/lists/{target}").json()["data"]["items"]
            assert [(item["work"]["id"], item["recommendation"]) for item in stored] == [
                (work_id, "先从会话的另一处写入。")
            ]
            confirm_action(page_b, lambda: page_b.keyboard.press("Escape"), accept=False)
            expect(page_b.locator("#recommendation")).to_have_value("再次加入时仍保留的推荐语")
            confirm_action(page_b, lambda: page_b.keyboard.press("Escape"), accept=True)
            expect(page_b.get_by_role("dialog")).not_to_be_visible()
            obsolete=page_b.request.post(base+"/api/lists",headers={"X-CSRF-Token":token_b},
                data={"name":"测试用临时豆列","description":""})
            assert obsolete.status==201
            obsolete_id=obsolete.json()["data"]["id"]
            page_b.get_by_role("button",name="＋ 加入我的豆列",exact=True).click()
            page_b.locator("#target-list").select_option(str(obsolete_id))
            page_b.locator("#recommendation").fill("豆列失效后保留的推荐语。")
            removal=page_b.request.delete(base+f"/api/lists/{obsolete_id}",headers={"X-CSRF-Token":token_b})
            assert removal.status==200
            expect_error(page_b, page_b.get_by_role("button", name="加入豆列", exact=True).click,
                         "POST", f"/lists/{obsolete_id}/items", 404, "not_found")
            expect(page_b.locator("#target-list option:checked")).to_contain_text("已删除")
            expect(page_b.get_by_role("button",name="加入豆列",exact=True)).to_be_disabled()
            expect(page_b.locator("#recommendation")).to_have_value("豆列失效后保留的推荐语。")
            confirm_action(page_b, lambda: page_b.keyboard.press("Escape"), accept=True)
            expect(page_b.get_by_role("dialog")).not_to_be_visible()
            passed("提交前豆列内容发生变化", "豆列已删除或作品已加入时禁止重复提交并保留推荐语", "分别提示已加入和已删除，不能重复提交，保留原推荐语")
            visit(page_b, "/lists?owner=me")
            page_b.get_by_role("link", name=list_name, exact=True).click()
            entry = page_b.locator(f'[data-entry="{work_id}"]')
            expect(entry.locator("h2 a")).to_have_text(work_title)
            expect(entry.locator(".recommendation")).to_have_text("人物和日常细节都值得慢慢读。")
            expect(entry.locator("h2 a")).to_be_visible()
            expect(entry.locator(".recommendation")).to_be_visible()
            list_hash=page_b.url.split("#",1)[1]
            page_b.screenshot(path=str(args.artifacts / "desktop-list.png"), full_page=True)
            passed("核对新建豆列的内容", "从“我的豆列”能查到新加入的作品和推荐语", "豆列包含目标书与推荐语")

            visit(page_a, list_hash)
            expect(page_a.get_by_role("heading", name=list_name, exact=True)).to_be_visible()
            expect(page_a.get_by_text("人物和日常细节都值得慢慢读。", exact=True)).to_be_visible()
            expect(page_a.get_by_role("link", name=work_title, exact=True).first).to_be_visible()
            expect(page_a.locator("#pick-book")).to_have_count(0)
            expect(page_a.get_by_role("button", name="删除豆列", exact=True)).not_to_be_visible()
            expect(page_a.get_by_role("button", name="移出豆列", exact=True)).not_to_be_visible()
            expect(page_a.locator('#pick-book, [data-action="delete-list"], [data-action="remove-item"]')).to_have_count(0)
            owner_path = page_a.locator(".count-line a").first.get_attribute("href")
            owner = page_b.request.get(base + "/api/session").json()["data"]["user"]
            assert owner["username"] == usernames[1] and owner_path == f"#/users/{owner['id']}"
            profile_lists = owner_path + "?tab=lists"

            # 只在这个窄屏窗口里替换返回值，数据库中保留原有测试账号和豆列。
            narrow=browser.new_page(viewport={"width":390,"height":844},locale="zh-CN")
            observe(narrow)
            def long_names(route):
                response=route.fetch()
                payload=response.json()
                data=payload["data"]
                def rename(row):
                    row.update(username="M"*32,nickname="W"*40)
                    if "name" in row:
                        row["name"]="N"*80
                if "user" in data:
                    rename(data["user"])
                    for entry in data["lists"]:
                        rename(entry)
                elif "list" in data:
                    rename(data["list"])
                else:
                    for entry in data["items"]:
                        rename(entry)
                route.fulfill(response=response,json=payload)
            narrow.route(re.compile(r"/api/(?:users(?:\?|/\d+$)|lists/\d+$)"),long_names)
            for path,word in [("/people","W"*40),(owner_path[1:],"W"*40),
                              (profile_lists[1:],"N"*80),(list_hash,"N"*80)]:
                visit(narrow,path)
                expect(narrow.get_by_text(word,exact=True).first).to_be_visible()
                no_overflow(narrow)
            narrow.close()

            owner_view=context_b.new_page()
            owner_view.route(re.compile(r"/api/lists/\d+$"),long_names)
            visit(owner_view,list_hash)
            expect(owner_view.get_by_role("heading",name="N"*80,exact=True)).to_be_visible()
            for width in (320,390,701,840,1024):
                owner_view.set_viewport_size({"width":width,"height":844})
                no_overflow(owner_view)
                for selector in ("#pick-book",'[data-action="delete-list"]'):
                    rect=owner_view.locator(selector).bounding_box()
                    assert rect and rect["x"]>=0 and rect["x"]+rect["width"]<=width+1,rect
                owner_view.locator("#pick-book").click()
                expect(owner_view.locator(".dialog-note")).to_contain_text("N" * 80)
                expect(owner_view.locator(".pick-row").first).to_be_visible()
                fits_container(owner_view.locator("dialog[open]"))
                fits_container(owner_view.locator(".dialog-note"))
                owner_view.keyboard.press("Escape")
                expect(owner_view.locator("dialog[open]")).to_have_count(0)
            owner_view.close()
            visit(page_a, "/lists?owner=me")
            visit(page_a, profile_lists[1:])
            page_a.get_by_role("link", name=list_name, exact=True).click()
            expect(page_a.get_by_role("heading", name=list_name, exact=True)).to_be_visible()
            page_a.reload()
            expect(page_a.get_by_role("heading", name=list_name, exact=True)).to_be_visible()
            expect(page_a.locator('#pick-book, [data-action="delete-list"], [data-action="remove-item"]')).to_have_count(0)
            page_a.get_by_role("link", name="← 返回个人主页", exact=True).click()
            expect(page_a).to_have_url(base + "/" + profile_lists)
            expect(page_a.locator(".profile-heading h1")).to_have_text(names[1])
            expect(page_a.get_by_role("link", name=list_name, exact=True)).to_be_visible()
            passed("他人豆列权限", "甲只能浏览乙的豆列，刷新后能回到乙的主页", "甲看不到编辑按钮，返回乙的个人主页后仍能看到该豆列")

            page_b.get_by_role("link", name=work_title, exact=True).click()
            expect(page_b.get_by_role("heading", name=work_title, exact=True)).to_be_visible()
            page_b.reload()
            page_b.get_by_role("link", name="← 返回豆列详情", exact=True).click()
            expect(page_b.get_by_role("heading", name=list_name, exact=True)).to_be_visible()
            expect(page_b.get_by_role("link", name="← 返回豆列", exact=True)).to_have_attribute("href", "#/lists?owner=me")
            confirm_action(page_b, lambda: page_b.get_by_role("button", name="移出豆列", exact=True).click(), accept=False)
            expect(page_b.get_by_text("人物和日常细节都值得慢慢读。", exact=True)).to_be_visible()
            delay_response(page_b,"DELETE",f"/items/{work_id}",before_send=True)
            confirm_action(page_b, lambda: page_b.get_by_role("button", name="移出豆列", exact=True).click(), accept=True)
            page_b.wait_for_function("typeof window.resumeResponse === 'function'")
            page_b.get_by_role("link",name=work_title,exact=True).click()
            page_b.get_by_role("button",name="＋ 加入我的豆列",exact=True).click()
            release_response(page_b)
            option=page_b.locator("#target-list option").filter(has_text=list_name)
            expect(option).to_have_count(1)
            expect(option).not_to_contain_text("已加入")
            page_b.locator("#target-list").select_option(option.get_attribute("value"))
            expect(page_b.get_by_role("button",name="加入豆列",exact=True)).to_be_enabled()
            page_b.keyboard.press("Escape")
            page_b.get_by_role("link",name="← 返回豆列详情",exact=True).click()
            expect(page_b.get_by_text("豆列还没有"+work_label, exact=True)).to_be_visible()
            expect(page_b.locator(".list-item")).to_have_count(0)
            # 未送达、核对时仍断线、删除成功但响应截断。三种情况下均不自动重发。
            endpoint = base + "/api" + list_hash
            delete_list = page_b.get_by_role("button", name="删除豆列", exact=True)
            requests = []
            def record_list_request(request):
                if request.url == endpoint:
                    requests.append(request.method)
            page_b.on("request", record_list_request)
            for failures, message in [(1, "豆列仍在"), (2, "暂时无法核对豆列")]:
                requests.clear()
                def simulate_disconnect(route):
                    if route.request.method == "DELETE" or failures == 2:
                        route.abort()
                    else:
                        route.continue_()
                page_b.route(endpoint, simulate_disconnect)
                confirm_action(page_b, delete_list.click, accept=True)
                expect(page_b.locator(".toast.error")).to_contain_text(message)
                page_b.unroute(endpoint, simulate_disconnect)
                expect(delete_list).to_be_enabled()
                expect(page_b.get_by_role("heading", name=list_name, exact=True)).to_be_visible()
                assert requests == ["DELETE", "GET"], requests
            requests.clear()
            truncate_response(page_b, "DELETE", "/api" + list_hash)
            with page_b.expect_response(lambda r: r.url == endpoint and r.request.method == "GET") as checked:
                confirm_action(page_b, delete_list.click, accept=True)
            assert checked.value.status == 404 and checked.value.json()["error"]["code"] == "not_found"
            assert requests == ["DELETE", "GET"], requests
            page_b.remove_listener("request", record_list_request)
            expect(page_b.get_by_role("heading", name="我的豆列", exact=True)).to_be_visible()
            expect(page_b.get_by_role("link", name=list_name, exact=True)).not_to_be_visible()
            passed("移除图书与删除豆列", "移除后为空，确认删除后列表不再出现", "移除后豆列为空。删除未送达或无法核对时保留详情，截断删除成功响应后核对并返回我的豆列，每次只发送一次删除请求")

            visit(page_b, "/people?q=" + names[0])
            delay_response(page_b, "DELETE", "/follow")
            page_b.get_by_role("button", name="已关注 · 取消", exact=True).click()
            page_b.wait_for_function("typeof window.resumeResponse === 'function'")
            query = page_b.locator("#people-query")
            query.fill(names[1])
            query.evaluate("input => input.setSelectionRange(1,3)")
            release_response(page_b)
            expect(page_b.get_by_role("button", name="关注", exact=True)).to_be_visible()
            expect(query).to_have_value(names[1])
            expect(query).to_be_focused()
            assert query.evaluate("input => [input.selectionStart,input.selectionEnd]") == [1,3]
            visit(page_b, "/feed")
            expect(page_b.get_by_text("这里还没有新动态", exact=True)).to_be_visible()
            expect(page_b.locator(".review-card")).to_have_count(0)
            passed("取消关注", "取消关注后，动态不再显示甲的评价", "乙看到按钮恢复为“关注”，关注动态为空")

            visit(page_a, f"/works/{work_id}")
            page_a.screenshot(path=str(args.artifacts / "desktop-detail.png"), full_page=True)
            if len(catalog["items"]) > 1:
                delay_response(page_a, "DELETE", f"/works/{work_id}/review")
            confirm_action(page_a, lambda: page_a.get_by_role("button", name="删除我的评分与短评", exact=True).click(), accept=True)
            if len(catalog["items"]) > 1:
                page_a.wait_for_function("typeof window.resumeResponse === 'function'")
                other = catalog["items"][1]
                page_a.evaluate("id => location.hash = '#/works/' + id", other["id"])
                expect(page_a.get_by_role("heading", name=other["title"], exact=True)).to_be_visible()
                page_a.locator("#review-body").fill("另一本书的草稿")
                page_a.locator("#review-body").evaluate("el => el.dataset.original = 'yes'")
                release_response(page_a)
                expect(page_a.locator("#review-body[data-original=yes]")).to_have_value("另一本书的草稿")
                expect(page_a.locator(".detail-intro h1")).to_have_text(other["title"])
                expect(page_a.locator('form[data-form="review"]')).to_have_attribute("data-work-id", str(other["id"]))
                page_a.locator("#review-body").fill("")
                visit(page_a, f"/works/{work_id}")
                expect(page_a.get_by_role("heading", name=work_title, exact=True)).to_be_visible()
                passed("删除评价时换书", "删除第一本书的评价不影响第二本书的草稿", "另一本书的输入框和草稿均保留")
            expect(page_a.get_by_role("button", name="发表评价", exact=True)).to_be_visible()
            expect(page_a.locator(".review-body").filter(has_text=updated_body)).not_to_be_visible()
            expect(page_a.locator("#reading-state")).to_have_text("当前：想读")
            page_a.get_by_role("button", name="取消标记", exact=True).click()
            expect(page_a.get_by_text("当前：还未标记", exact=True)).to_be_visible()
            passed("删除评价后回到原书并取消标记", "原评价不再显示，页面提供发表评价的入口，允许取消标记", "页面显示“发表评价”，原短评不可见，取消后显示“当前：还未标记”")

            page_a.get_by_role("button", name="退出", exact=True).click()
            expect(page_a.get_by_role("link", name="登录", exact=True)).to_be_visible()
            visit(page_a, f"/works/{work_id}")
            page_a.get_by_role("link", name="登录后写评价", exact=True).click()
            page_a.get_by_label("用户名", exact=True).fill(usernames[0].lower())
            page_a.get_by_label("密码", exact=True).fill(PASSWORD)
            expect_error(page_a, page_a.get_by_role("button", name="登录", exact=True).click,
                         "POST", "/auth/login", 401, "invalid_credentials")
            expect(page_a.locator(".form-error")).to_contain_text("用户名或密码不正确")
            page_a.get_by_label("用户名", exact=True).fill(usernames[0])
            page_a.get_by_label("密码", exact=True).fill(PASSWORD)
            miss_response(page_a, "/auth/login", method="POST", commit=False)
            login = page_a.get_by_role("button", name="登录", exact=True)
            login.click()
            expect(page_a.locator(".form-error")).to_contain_text("请求超时", timeout=30000)
            expect(page_a.locator("#username")).to_have_value(usernames[0])
            expect(login).to_be_enabled()
            login.click()
            expect(page_a.get_by_role("heading", name=work_title, exact=True)).to_be_visible()
            expect(page_a.locator("#review-body")).to_be_focused()
            expect(page_a.locator(".account-name")).to_have_text(names[0])
            miss_response(page_a, "/auth/logout", method="POST", commit=True)
            page_a.get_by_role("button", name="退出", exact=True).click()
            expect(page_a.locator('#account-nav a').first).to_have_text("登录", timeout=30000)
            expect(page_a.locator("#notifications")).to_contain_text("已核对，当前已退出登录")
            assert page_a.request.get(base + "/api/session").json()["data"]["user"] is None
            # 同一会话中，旧登录响应晚于另一页的退出，不能恢复已退出的账号。
            visit(page_a, "/login")
            page_a.locator("#username").fill(usernames[0])
            page_a.locator("#password").fill(PASSWORD)
            delay_response(page_a, "POST", "/auth/login")
            page_a.get_by_role("button", name="登录", exact=True).click()
            page_a.wait_for_function("typeof window.resumeResponse === 'function'")
            recent = context_a.new_page()
            visit(recent, "/works")
            expect(recent.locator(".account-name")).to_have_text(names[0])
            truncate_response(recent, "POST", "/auth/logout")
            with page_a.expect_response("**/api/session") as confirmed:
                recent.get_by_role("button", name="退出", exact=True).click()
            assert confirmed.value.json()["data"]["user"] is None
            expect(recent.locator("#account-nav a").first).to_have_text("登录")
            with page_a.expect_response("**/api/session") as current:
                release_response(page_a)
            assert current.value.json()["data"]["user"] is None
            expect(page_a.locator(".account-name")).to_have_count(0)
            expect(page_a.get_by_role("button",name="登录",exact=True)).to_be_enabled()
            recent.close()
            visit(page_a, f"/works/{work_id}")
            page_a.get_by_role("link",name="登录后记录",exact=True).click()
            page_a.locator("#username").fill(usernames[0])
            page_a.locator("#password").fill(PASSWORD)
            delay_response(page_a, "POST", "/auth/login", before_send=True)
            page_a.get_by_role("button",name="登录",exact=True).click()
            page_a.wait_for_function("typeof window.resumeResponse === 'function'")
            page_a.locator('[data-nav="ranking"]').click()
            page_a.locator("#work-query").fill("星际")
            release_response(page_a)
            expect(page_a.locator("#account-nav .account-name")).to_have_text(names[0])
            idle(page_a)
            assert page_a.url.endswith("#/ranking")
            expect(page_a.locator("#work-query")).to_have_value("星际")
            recovery = context_a.new_page()
            recovery.route("**/api/session", lambda route: route.abort(), times=1)
            visit(recovery, "/ranking")
            expect(recovery.locator("#start-retry")).to_be_visible()
            recovery.locator('[data-nav="works"]').click()
            expect(recovery.locator("#account-nav .account-name")).to_have_text(names[0])
            expect(recovery.get_by_role("heading", name="发现作品", exact=True)).to_be_visible()
            recovery.close()
            passed("退出与重新登录", "区分大小写，超时后核对会话，切页后保留搜索词", f"重试后返回《{work_title}》，退出响应丢失后确认已退出，再次登录后保留榜单搜索词")

            mobile=browser.new_context(viewport={"width":390,"height":844},locale="zh-CN",is_mobile=True,has_touch=True)
            mobile.on("page", observe)
            phone=mobile.new_page()
            for path,title in [("/works","发现作品"),(f"/works/{work_id}",work_title),("/ranking","站内高分榜"),("/lists","全部豆列"),("/people","查找用户"),("/feed","关注动态"),("/login","欢迎回来"),("/register","创建账号")]:
                visit(phone,path)
                expect(phone.get_by_role("heading",name=title,exact=True)).to_be_visible()
                no_overflow(phone)
                if path==f"/works/{work_id}":
                    for section in ("scores","my-review","reviews","douban-comments"):
                        phone.locator(f'.book-shortcuts [data-section="{section}"]').click()
                        expect(phone.locator("#"+section)).to_be_focused()
                        top=phone.locator("#"+section).bounding_box()["y"]
                        assert phone.locator(".site-header").bounding_box()["height"] <= top < 844,top
                    expect(phone.locator(".site-header #back-top")).to_be_visible()
                    phone.locator("#back-top").click()
                    phone.wait_for_function("window.scrollY===0")
            visit(phone,"/works")
            phone.screenshot(path=str(args.artifacts / "mobile-home.png"),full_page=True)
            phone.set_viewport_size({"width": 320, "height": 780})
            phone.locator("#work-query").fill("W" * 200)
            phone.get_by_role("button", name="搜索", exact=True).click()
            expect(phone.locator(".current-filter span")).to_contain_text("W" * 200)
            fits_container(phone.locator(".current-filter"))
            fits_container(phone.locator(".current-filter span"))
            phone.get_by_role("link", name="清除筛选", exact=True).click()
            expect(phone.locator("#work-query")).to_have_value("")
            phone.set_viewport_size({"width": 390, "height": 844})
            stalled=mobile.new_page()
            stalled.clock.install()
            visit(stalled,"/works?kind=book")
            stalled.evaluate("""() => {
                const original = window.fetch;
                window.fetch = (url, options) => {
                    if (options?.method !== 'GET' || !url.includes('/api/works?q='))
                        return original(url, options);
                    window.fetch = original;
                    window.readPending = true;
                    return new Promise((_, reject) => {
                        options.signal?.addEventListener('abort', () => {
                            reject(new DOMException('读取已取消', 'AbortError'));
                        }, {once:true});
                    });
                };
            }""")
            stalled.get_by_label("作品名称",exact=True).fill(work_title)
            stalled.get_by_role("button",name="搜索",exact=True).click()
            stalled.wait_for_function("window.readPending === true")
            stalled.clock.fast_forward(16000)
            expect(stalled.locator("#main [role=alert]")).to_contain_text("读取超时")
            stalled.get_by_role("button",name="重试",exact=True).click()
            expect(stalled.get_by_label("作品名称",exact=True)).to_have_value(work_title)
            expect(stalled.locator('[aria-label="作品品类"] [aria-current]')).to_have_text("图书")
            expect(stalled.locator(".work-card").get_by_role("link",name=work_title,exact=True)).to_be_visible()
            check_work_links(stalled, [work])
            stalled.close()
            passed("手机浏览与搜索重试", "手机上能浏览各页，搜索超时后能按原条件重试", "8 个页面的标题均可见，页面无横向溢出，重试时保留关键词和品类并查到目标图书")

            visit(phone,"/register")
            phone.get_by_label("用户名",exact=True).fill(usernames[0])
            phone.get_by_label("昵称",exact=True).fill("用户甲")
            phone.get_by_label("密码",exact=True).fill(PASSWORD)
            expect_error(phone, phone.get_by_role("button", name="注册并登录", exact=True).click,
                         "POST", "/auth/register", 409, "duplicate")
            expect(phone.locator(".form-error")).to_contain_text("这个用户名已被使用。")
            expect(phone.get_by_label("用户名",exact=True)).to_have_value(usernames[0])
            expect(phone.locator(".form-error")).to_be_visible()
            expect(phone.locator("#username")).to_be_visible()
            passed("表单校验失败", "重复用户名显示错误，用户名保留", "提示用户名已使用，原用户名仍在")

            visit(page_a,"/ranking?page=999")
            expect(page_a.locator(".work-card").first).to_be_visible()
            cards=page_a.locator(".work-card")
            total, size = catalog["total"], catalog["per_page"]
            last_page = (total + size - 1) // size
            assert last_page == catalog["pages"]
            expect(cards).to_have_count(total - (last_page - 1) * size)
            if last_page > 1:
                expect(page_a.locator(".page-info")).to_contain_text(f"第 {last_page} / {last_page} 页")
            ranked_page = page_a.request.get(base + "/api/works", params={"sort": "rating", "page": last_page}).json()["data"]
            expected = ranked_page["items"]
            assert len(expected) == cards.count()
            expect(cards.locator("h2 a")).to_have_text([item["title"] for item in expected])
            for i, item in enumerate(expected):
                card = cards.nth(i)
                if item["rating_count"]:
                    rank = (last_page - 1) * size + i + 1
                    expect(card.locator(".ranking-number")).to_have_attribute("aria-label", f"榜单第 {rank} 名")
                else:
                    expect(card).to_contain_text("暂未上榜")
                    expect(card.locator(".ranking-number")).to_have_count(0)
                    expect(card.locator(".unranked")).to_have_text("暂未上榜")
                    expect(card.locator(".unranked")).to_be_visible()
            unranked=cards.filter(has_text="站内暂无评分")
            expect(unranked).to_have_count(sum(item["rating_count"] == 0 for item in expected))
            expect(unranked.locator(".ranking-number")).to_have_count(0)
            expect(unranked.filter(has_text="暂未上榜")).to_have_count(unranked.count())
            expect(cards.locator(".ranking-number")).to_have_count(cards.count()-unranked.count())
            if args.sample:
                assert (last_page, cards.count(), unranked.count()) == (4, 3, 3)
                assert size == 12 and total == 39
            passed("未评分作品", "末页条数与总数相符，只有获得站内评分的作品显示名次",
                   f"第 {last_page} 页共 {cards.count()} 部作品，未评分 {unranked.count()} 部，有名次 {cards.locator('.ranking-number').count()} 部")
            last_item = expected[-1]
            selected = page_a.locator(f'.work-card h2 a[href="#/works/{last_item["id"]}"]')
            expect(selected).to_have_text(last_item["title"])
            selected.scroll_into_view_if_needed()
            selected.click()
            expect(page_a.get_by_role("link",name="← 返回高分榜")).to_be_visible()
            page_a.reload()
            page_a.get_by_role("link",name="← 返回高分榜").click()
            expect(selected).to_be_in_viewport()
            expect(selected).to_be_focused()
            expect(page_a.locator(".work-card").first).to_be_visible()
            assert urllib.parse.parse_qs(page_a.url.partition("#/ranking?")[2]).get("page") == [str(last_page)]
            rank_tag=page_a.locator(".work-card a.tag").last
            tag_name=rank_tag.inner_text()
            rank_tag.click()
            expect(page_a.locator(".current-filter")).to_contain_text(tag_name)
            expect(page_a.get_by_role("heading",name="站内高分榜",exact=True)).to_be_visible()
            result = f"《{last_item['title']}》刷新后返回第 {last_page} 页原位置，按标签筛选后仍在榜单"
            if last_page > 1 and expected[0]["rating_count"] == 0:
                visit(page_a, f"/ranking?page={last_page}")
                target = expected[0]
                if args.sample:
                    assert target["title"] == "让子弹飞"
                link = page_a.locator(f'.work-card h2 a[href="#/works/{target["id"]}"]')
                link.click()
                page_a.locator('.rating-options label').filter(has=page_a.locator("input[value='5']")).click()
                page_a.get_by_role("button", name="发表评价", exact=True).click()
                remove = page_a.get_by_role("button", name="删除我的评分与短评", exact=True)
                expect(remove).to_be_visible()
                page_a.get_by_role("link", name="← 返回高分榜").click()
                expect(link).to_be_focused()
                expect(link).to_be_in_viewport()
                current = int(urllib.parse.parse_qs(page_a.url.partition("?")[2])["page"][0])
                expect(page_a.locator(".page-info")).to_contain_text(f"第 {current} /")
                first = page_a.request.get(base + "/api/works?sort=rating").json()["data"]["items"]
                if args.sample:
                    assert first[1]["rating_count"] == 0
                    assert first[0]["id"] == target["id"] and first[0]["rating_count"] == 1
                    assert first[0]["average_rating"] == 5 and first[0]["display_score"] == 10
                if not first[1]["rating_count"]:
                    assert current == 1
                    expect(page_a.locator(".work-card h2 a").first).to_have_attribute("href", f"#/works/{target['id']}")
                    expect(page_a.locator(".work-card").first.locator(".ranking-number")).to_have_attribute("aria-label", "榜单第 1 名")
                    expect(page_a.locator(".work-card").first.locator(".ranking-number")).to_have_text("01")
                link.click()
                confirm_action(page_a, remove.click, accept=True)
                expect(page_a.get_by_role("button", name="发表评价", exact=True)).to_be_visible()
                page_a.go_back()
                expect(link).to_be_focused()
                expect(link).to_be_in_viewport()
                expect(page_a.locator(".page-info")).to_contain_text(f"第 {last_page} /")
                expect(page_a.locator(".work-card h2 a").first).to_have_attribute("href", f"#/works/{target['id']}")
                expect(page_a.locator(".work-card").first).to_contain_text("暂未上榜")
                expect(page_a.locator(".work-card").first.locator(".ranking-number")).to_have_count(0)
                expect(page_a.locator(".work-card").first).to_contain_text("站内暂无评分")
                expect(page_a.locator(".work-card").first.locator(".unranked")).to_have_text("暂未上榜")
                expect(page_a.locator(".work-card").first.locator(".unranked")).to_be_visible()
                result += f"。《{target['title']}》在评分前、评分后和删除评价后依次位于第 {last_page}、{current}、{last_page} 页"
            passed("榜单返回与越界页", "越界回到有效页，返回时定位到目标作品当前所在页，标签筛选仍在榜单", result)
            if last_page > 1:
                visit(page_a,"/works")
                expect(page_a.get_by_role("heading",name="发现作品")).to_be_visible()
                links=page_a.locator(".work-card h2 a")
                def check_excerpts(items):
                    check_work_links(page_a, items)
                    excerpts = page_a.locator(".work-card .card-summary").all_text_contents()
                    assert len(excerpts) == len(items)
                    for item, excerpt in zip(items, excerpts):
                        original = item["summary"]
                        assert excerpt and excerpt in original, item["title"]
                        if "【内容简介】" in original and original.split("【内容简介】",1)[1].strip():
                            assert excerpt == original.split("【内容简介】",1)[1].lstrip(" ：:"), item["title"]
                        assert "————" not in excerpt[:65], item["title"]

                check_excerpts(catalog["items"])
                first=links.evaluate_all("links => links.map(a=>a.href)")
                next_page=page_a.get_by_role("link",name="下一页",exact=True)
                next_page.focus()
                page_a.keyboard.press("Enter")
                expect(page_a.locator(".page-info")).to_contain_text("第 2 /")
                expect(page_a.get_by_role("heading",name="发现作品",exact=True)).to_be_focused()
                with urllib.request.urlopen(base + "/api/works?page=2", timeout=10) as response:
                    check_excerpts(json.load(response)["data"]["items"])
                second=links.evaluate_all("links => links.map(a=>a.href)")
                if args.sample:
                    assert (len(first), len(second)) == (12, 12)
                assert len(set(first+second)) == len(first)+len(second) == min(catalog["total"], 2*catalog["per_page"])
                page_a.get_by_role("link",name="上一页",exact=True).click()
                expect(page_a.locator(".page-info")).to_contain_text("第 1 /")
                assert links.evaluate_all("links => links.map(a=>a.href)") == first
                check_excerpts(catalog["items"])
                result = f"目录前两页分别有 {len(first)}、{len(second)} 项，返回后顺序一致"
                if mixed_catalog and "book" in catalog["kinds"]:
                    visit(page_a, "/works?kind=book")
                    book_links = []
                    for number in (1, 2):
                        data = page_a.request.get(base + "/api/works", params={"kind": "book", "page": number}).json()["data"]
                        assert all(item["kind"] == "book" for item in data["items"])
                        if args.sample:
                            assert (data["total"], data["pages"], len(data["items"])) == (24, 2, 12)
                        expected_links = [f"#/works/{item['id']}" for item in data["items"]]
                        if number == 1:
                            first_books = data["items"]
                        expect(links).to_have_count(len(expected_links))
                        assert links.evaluate_all("xs => xs.map(a => a.getAttribute('href'))") == expected_links
                        check_excerpts(data["items"])
                        book_links.append(expected_links)
                        if number == 1:
                            if data["pages"] < 2:
                                break
                            next_page.click()
                            expect(page_a.locator(".page-info")).to_contain_text("第 2 /")
                    if len(book_links) == 2:
                        assert set(book_links[0]).isdisjoint(book_links[1])
                        page_a.get_by_role("link", name="上一页", exact=True).click()
                        expect(page_a.locator(".page-info")).to_contain_text("第 1 /")
                        assert links.evaluate_all("xs => xs.map(a => a.getAttribute('href'))") == book_links[0]
                        check_excerpts(first_books)
                        result += f"。图书前两页共 {len(set(book_links[0] + book_links[1]))} 个不同编号，返回后与接口顺序一致"
                passed("目录翻页","翻页后作品不重复，摘要取自作品简介，返回首页时顺序不变",result)
            phone.get_by_role("link", name="去登录", exact=True).click()
            phone.locator("#username").fill(usernames[0])
            phone.locator("#password").fill(PASSWORD)
            phone.get_by_role("button",name="登录",exact=True).click()
            expect(phone.locator(".account-name")).to_have_text(names[0])
            tabs = {"reviews": "评分与短评", "statuses": "作品标记" if mixed_catalog else "阅读标记",
                    "lists": "豆列", "following": "关注", "followers": "粉丝"}
            for tab, title in tabs.items():
                visit(phone,"/me?tab="+tab)
                expect(phone.locator('.profile-tabs[aria-label="个人记录"] .active')).to_have_attribute("href", f"#/me?tab={tab}")
                active = phone.locator('.profile-tabs[aria-label="个人记录"] .active')
                expect(active).to_have_text(title)
                expect(active).to_be_visible()
                no_overflow(phone)
            passed("手机个人记录","登录后五个标签页无横向溢出","评价、标记、豆列、关注和粉丝五栏均未超出屏幕宽度")
            visit(page_a, f"/works/{work_id}")
            page_a.locator("#review-body").fill("甲的未保存内容")
            search_tab = context_a.new_page()
            visit(search_tab, "/works")
            search_tab.locator("#work-sort").select_option("title")
            search_tab.locator("#work-tag").select_option(index=1)
            selected_tag = search_tab.locator("#work-tag").input_value()
            search_tab.locator("#work-query").fill("未提交的关键词")
            interrupted = context_a.new_page()
            visit(interrupted, f"/works/{work_id}")
            interrupted.locator("#review-body").fill("断网前甲的草稿")
            other_tab = context_a.new_page()
            visit(other_tab, "/works")
            interrupted.route("**/api/session", lambda route: route.abort())
            other_tab.get_by_role("button", name="退出", exact=True).click()
            expect(interrupted.locator("#start-retry")).to_be_visible()
            expect(interrupted.locator(".account-name, #review-body")).to_have_count(0)
            expect(page_a.locator("#account-nav").get_by_role("link", name="登录", exact=True)).to_be_visible()
            expect(page_a.locator("#review-body")).to_have_count(0)
            expect(search_tab.locator('#account-nav a').first).to_have_text("登录")
            idle(search_tab)
            expect(search_tab.locator("#work-query")).to_have_value("未提交的关键词")
            expect(search_tab.locator("#work-sort")).to_have_value("title")
            expect(search_tab.locator("#work-tag")).to_have_value(selected_tag)
            search_tab.close()
            visit(other_tab, "/login")
            other_tab.locator("#username").fill(usernames[1])
            other_tab.locator("#password").fill(PASSWORD)
            other_tab.get_by_role("button", name="登录", exact=True).click()
            expect(page_a.locator("#account-nav .account-name")).to_have_text(names[1])
            expect(page_a.get_by_role("heading", name=work_title, exact=True)).to_be_visible()
            expect(page_a.locator("#review-body")).to_have_value("")
            expect(interrupted.locator("#start-retry")).to_be_visible()
            expect(interrupted.locator(".account-name, #review-body")).to_have_count(0)
            interrupted.unroute("**/api/session")
            interrupted.evaluate("window.dispatchEvent(new Event('online'))")
            expect(interrupted.locator(".account-name")).to_have_text(names[1])
            expect(interrupted.locator(".detail-intro h1")).to_have_text(work_title)
            expect(interrupted.locator("#review-body")).to_have_value("")
            assert interrupted.request.get(f"{base}/api/works/{work_id}").json()["data"]["own_review"] is None
            interrupted.close()
            passed("跨标签页切换账号", "退出后关闭原表单，切换账号后不显示甲的草稿", "原标签页仍显示同一本书，昵称已更新为乙的昵称，评价表单为空")
            visit(other_tab, f"/works/{work_id}")
            full_review="先保存的短评"+"书"*994
            assert len(full_review) == 1000
            for tab, rating, body in [(other_tab,2,"另一页草稿"),(page_a,5,full_review)]:
                tab.locator(".rating-options label").filter(has=tab.locator(f"input[value='{rating}']")).click()
                tab.locator("#review-body").fill(body)
            page_a.get_by_role("button",name="发表评价",exact=True).click()
            expect(page_a.locator(".review-body").filter(has_text="先保存的短评")).to_be_visible()
            expect_error(other_tab, other_tab.get_by_role("button", name="发表评价", exact=True).click,
                         "PUT", f"/works/{work_id}/review", 409, "review_changed")
            expect(other_tab.locator(".review-conflict summary")).to_be_visible()
            expect(other_tab.locator(".review-conflict details p")).not_to_be_visible()
            other_tab.locator(".review-conflict summary").click()
            expect(other_tab.locator(".review-conflict details p")).to_have_text(full_review)
            other_tab.locator(".review-conflict summary").click()
            expect(other_tab.locator("#review-body")).to_have_value("另一页草稿")
            expect(other_tab.locator("input[name=rating]:checked")).to_have_value("2")
            expect(other_tab.get_by_role("button", name="继续编辑草稿")).to_be_enabled()
            expect(other_tab.locator("[data-action='delete-review']")).to_be_disabled()
            other_tab.get_by_role("button",name="使用已保存的评价").click()
            expect(other_tab.locator("#review-body")).to_have_value(full_review)
            expect(other_tab.locator("input[name=rating]:checked")).to_have_value("5")
            other_tab.locator("#review-body").fill("再次修改的草稿")
            page_a.locator("#review-body").fill("已更新的短评")
            page_a.get_by_role("button",name="保存修改",exact=True).click()
            expect(page_a.locator(".review-body").filter(has_text="已更新的短评")).to_be_visible()
            expect_error(other_tab, other_tab.get_by_role("button", name="保存修改", exact=True).click,
                         "PUT", f"/works/{work_id}/review", 409, "review_changed")
            expect(other_tab.locator(".review-conflict")).to_contain_text("已更新的短评")
            expect(other_tab.locator(".review-conflict")).to_be_visible()
            expect(other_tab.locator("#review-body")).to_have_value("再次修改的草稿")
            expect(other_tab.get_by_role("button", name="使用已保存的评价")).to_be_enabled()
            other_tab.get_by_role("button",name="继续编辑草稿").click()
            expect(other_tab.locator("#review-body")).to_have_value("再次修改的草稿")
            other_tab.get_by_role("button",name="保存修改",exact=True).click()
            expect(other_tab.locator(".review-body").filter(has_text="再次修改的草稿")).to_be_visible()
            other_tab.close()
            passed("跨页评价冲突","冲突时保留草稿，由用户决定使用哪份内容","首次发表和再次编辑均提示冲突，两种选择都能完成")
            page_a.set_viewport_size({"width":320,"height":780})
            visit(page_a,"/works")
            mark=page_a.locator(f'[data-mark-id="{work_id}"]')
            expect(mark).to_be_visible()
            expect(mark.locator("..")).to_contain_text("我评 5 星")
            no_overflow(page_a)
            context_a.set_offline(True)
            try:
                mark.select_option("doing")
                expect(mark).to_have_value("")
                expect(mark).to_be_enabled()
                expect(mark.locator("..").locator(".mark-message")).to_contain_text("连接暂时失败")
                no_overflow(page_a)
            finally:
                context_a.set_offline(False)
            page_a.route(f"**/api/works/{work_id}/status", lambda route: route.abort(), times=1)
            mark.select_option("wish")
            expect(mark.locator("..").locator(".mark-message")).to_have_text("未能确认这次标记，已显示当前状态。")
            expect(mark).to_have_value("")
            assert page_a.request.get(f"{base}/api/works/{work_id}").json()["data"]["status"] is None
            status_url = f"**/api/works/{work_id}/status"
            page_a.route(status_url, lose_reply)
            mark.select_option("wish")
            expect(mark).to_have_attribute("data-status","wish")
            expect(mark.locator("option:checked")).to_have_text("✓ 想读")
            assert page_a.request.get(f"{base}/api/works/{work_id}").json()["data"]["status"] == "wish"
            page_a.unroute(status_url, lose_reply)
            truncate_response(page_a, "PUT", f"/works/{work_id}/status")
            mark.select_option("doing")
            expect(mark).to_have_attribute("data-status","doing")
            expect(mark.locator("option:checked")).to_have_text("✓ 在读")
            expect(mark.locator("..").locator(".mark-message")).to_have_text("已标记为“在读”。")
            assert page_a.request.get(f"{base}/api/works/{work_id}").json()["data"]["status"] == "doing"
            mark.scroll_into_view_if_needed()
            page_a.evaluate("window.scrollBy(0,100)")
            assert page_a.url.endswith("#/works")
            expect(page_a.locator(".toast")).to_have_count(0)
            page_a.screenshot(path=str(args.artifacts/"catalog-record.png"))
            if len(catalog["items"]) > 1:
                first_add=mark.locator("..").get_by_role("button")
                second_add=page_a.locator(f'.work-card button[data-action="add-to-list"]:not([data-work-id="{work_id}"])').first
                other_title=second_add.get_attribute("data-work-title")
                delay_response(page_a,"GET",f"work_id={work_id}&page=1")
                first_add.click()
                page_a.wait_for_function("typeof window.resumeResponse === 'function'")
                second_add.click()
                expect(page_a.locator(".dialog-note")).to_contain_text(other_title)
                page_a.locator("#recommendation").fill("第二部作品的推荐语")
                release_response(page_a)
                expect(first_add).to_be_enabled()
                expect(page_a.locator(".dialog-note")).to_contain_text(other_title)
                expect(page_a.locator("#recommendation")).to_have_value("第二部作品的推荐语")
                confirm_action(page_a, lambda: page_a.keyboard.press("Escape"), accept=True)
            mark.locator("..").get_by_role("button").click()
            expect(page_a.locator("#target-list")).to_be_visible()
            page_a.keyboard.press("Escape")
            expect(page_a.get_by_role("dialog")).not_to_be_visible()
            mark.locator("..").get_by_role("link").click()
            expect(page_a.locator("#review-body")).to_be_focused()
            expect(page_a.locator("#review-body")).to_have_value("再次修改的草稿")
            visit(page_a,"/ranking")
            expect(mark).to_have_value("doing")
            switch_before_save(page_a,"PUT",f"/works/{work_id}/status",
                               lambda:mark.select_option("wish"),f"/works/{work_id}")
            expect(page_a.locator("#reading-state")).to_have_text("当前：想读")
            switch_before_save(page_a,"PUT",f"/works/{work_id}/status",
                               page_a.get_by_role("button",name="在读",exact=True).click,"/me?tab=statuses")
            expect(page_a.locator(".status-card").filter(has_text=work_title).locator(".badge")).to_have_text("在读")
            visit(page_a,"/ranking")
            expect(mark).to_have_value("doing")
            switch_before_save(page_a,"DELETE",f"/works/{work_id}/status",
                               lambda:mark.select_option(""),f"/works/{work_id}")
            expect(page_a.locator("#reading-state")).to_contain_text("还未标记")
            expect(page_a.locator("#review-body")).to_have_value("再次修改的草稿")
            expect(page_a.get_by_role("radio", name="5 星", exact=True)).to_be_checked()
            current = page_a.request.get(f"{base}/api/works/{work_id}").json()["data"]
            assert current["status"] is None
            assert current["own_review"]["rating"] == 5
            assert current["own_review"]["body"] == "再次修改的草稿"
            passed("在目录标记作品状态，在高分榜取消标记后查看评价","高分榜显示最新状态，取消标记不影响评价","榜单显示“在读”，取消标记后仍能看到 5 星评分和短评")
            visit(page_a,"/lists?owner=me")
            page_a.get_by_role("button",name="＋ 创建豆列",exact=True).click()
            page_a.locator("#list-name").fill("借阅笔记")
            page_a.locator("#list-description").fill("这周读过的书")
            miss_response(page_a, "/lists", method="POST", commit=True)
            create = page_a.get_by_role("button",name="创建豆列",exact=True)
            create.click()
            page_a.wait_for_function("window.responseHeld === true")
            page_a.clock.fast_forward(21_000)
            expect(page_a.locator("dialog .form-error")).to_contain_text("未能确认豆列是否已创建")
            expect(create).to_be_disabled()
            expect(page_a.locator("#list-name")).to_have_value("借阅笔记")
            expect(page_a.locator("#list-description")).to_have_value("这周读过的书")
            expect(page_a.locator("dialog .form-error a")).to_have_attribute("href", "#/lists?owner=me")
            page_a.locator("#list-name").press("Enter")
            mine = page_a.request.get(base+"/api/lists?owner=me").json()["data"]["items"]
            assert sum(item["name"]=="借阅笔记" for item in mine)==1
            assert next(item for item in mine if item["name"] == "借阅笔记")["description"] == "这周读过的书"
            confirm_action(page_a, lambda: page_a.keyboard.press("Escape"), accept=True)
            page_a.get_by_role("button",name="＋ 创建豆列",exact=True).click()
            page_a.locator("#list-name").fill("通勤读物")
            page_a.route("**/api/lists", lambda route: route.abort(), times=1)
            create.click()
            expect(create).to_be_disabled()
            expect(page_a.locator("#list-name")).to_have_value("通勤读物")
            mine = page_a.request.get(base+"/api/lists?owner=me").json()["data"]["items"]
            assert not any(item["name"]=="通勤读物" for item in mine)
            page_a.get_by_role("button",name="已确认未创建，允许重试",exact=True).click()
            expect(create).to_be_enabled()
            page_a.get_by_role("button",name="创建豆列",exact=True).click()
            expect(page_a.get_by_role("heading", name="通勤读物", exact=True)).to_be_visible()
            mine = page_a.request.get(base + "/api/lists?owner=me").json()["data"]["items"]
            assert sum(item["name"] == "通勤读物" for item in mine) == 1
            page_a.locator("#pick-book").click()
            expect(page_a.locator("#dialog-title")).to_have_text("添加作品" if mixed_catalog else "添加图书")
            expect(page_a.locator(".pick-row").first).to_be_visible()
            if catalog["pages"]>1:
                page_a.route("**/api/works?page=2", lambda route: route.abort(), times=1)
                page_a.locator(".pick-pages").get_by_text("下一页").click()
                expect(page_a.locator(".pick-result")).to_contain_text("暂时无法加载第 2 页")
                page_a.get_by_role("button",name="重试本页").click()
                expect(page_a.locator(".pick-pages")).to_contain_text("第 2 /")
            search=page_a.get_by_label("搜索作品" if mixed_catalog else "搜索书名",exact=True)
            search.fill("找不到的书名123456")
            expect(page_a.locator(".pick-result")).to_contain_text("没有找到")
            search.fill(work_title)
            row=page_a.locator(".pick-row").filter(has_text=work_title).first
            expect(row).to_be_enabled()
            expect(row.locator("small")).to_contain_text("图书 · 作者 ")
            no_overflow(page_a)
            row.click()
            page_a.locator("#recommendation").fill("适合在地铁上分段阅读。")
            reselect_name="重选作品" if mixed_catalog else "重选图书"
            confirm_action(page_a, lambda: page_a.get_by_role("button",name=reselect_name).click(), accept=False)
            expect(page_a.locator("#recommendation")).to_have_value("适合在地铁上分段阅读。")
            page_a.get_by_role("button",name="加入豆列",exact=True).click()
            expect(page_a.locator(".recommendation")).to_have_text("适合在地铁上分段阅读。")
            more = page_a.get_by_role("button", name="继续添加", exact=True)
            expect(more).to_be_focused()
            expect(more).to_be_in_viewport()
            expect(page_a.locator(".list-item h2 a")).to_have_text(work_title)
            expect(page_a.locator(".list-item .card-meta")).to_contain_text("图书 · 作者 ")
            more.click()
            expect(row).to_be_disabled()
            expect(page_a.locator(".toast")).to_have_count(0)
            page_a.screenshot(path=str(args.artifacts/"book-picker.png"))
            if len(catalog["items"])>1:
                second_row = page_a.locator(".pick-row:enabled").first
                second_work = catalog["items"][int(second_row.get_attribute("data-index"))]
                assert second_work["id"] != work_id
                expect(second_row.locator("strong")).to_have_text(second_work["title"])
                second_row.click()
                page_a.locator("#recommendation").fill("每次坐车读一章。")
                list_id = page_a.locator('[data-action="delete-list"]').get_attribute("data-list-id")
                truncate_response(page_a, "POST", f"/api/lists/{list_id}/items")
                with page_a.expect_response(base + f"/api/lists/{list_id}") as checked:
                    page_a.get_by_role("button",name="加入豆列",exact=True).click()
                assert checked.value.request.method == "GET" and checked.value.status == 200
                stored = checked.value.json()["data"]["items"]
                assert [(item["work"]["id"], item["recommendation"]) for item in stored] == [
                    (work_id, "适合在地铁上分段阅读。"), (second_work["id"], "每次坐车读一章。")
                ]
                expect(page_a.locator("[data-added]")).to_have_attribute("data-entry", str(second_work["id"]))
                expect(page_a.locator(".recommendation")).to_have_count(2)
                expect(page_a.locator("[data-added] .recommendation")).to_have_text("每次坐车读一章。")
                expect(page_a.locator(f'[data-entry="{work_id}"] .recommendation')).to_have_text("适合在地铁上分段阅读。")
                expect(more).to_be_in_viewport()
                page_a.screenshot(path=str(args.artifacts/"list-added.png"))
                no_overflow(page_a)
            else:
                page_a.keyboard.press("Escape")
            if args.sample:
                # 选中第三部作品后，同一账号从另一处先提交推荐语。
                list_id = page_a.locator('[data-action="delete-list"]').get_attribute("data-list-id")
                endpoint = base + f"/api/lists/{list_id}/items"
                headers = {"X-CSRF-Token": page_a.request.get(base+"/api/session").json()["data"]["csrf_token"]}
                more.click()
                third = page_a.locator(".pick-row:enabled").first
                title = third.locator("strong").inner_text()
                other_work = catalog["items"][int(third.get_attribute("data-index"))]
                assert other_work["title"] == title
                selected = page_a.locator(".pick-row").filter(has_text=title)
                entry = page_a.locator(f'[data-entry="{other_work["id"]}"] .recommendation')
                third.click()
                page_a.locator("#recommendation").fill("尚未提交的推荐语")
                added = page_a.request.post(endpoint, headers=headers,
                                            data={"work_id": other_work["id"], "recommendation": "已保存的推荐语"})
                assert added.status == 201
                submit = page_a.get_by_role("button", name="加入豆列", exact=True)
                with page_a.expect_response(lambda res: res.url == endpoint and res.request.method == "POST") as response:
                    submit.click()
                assert response.value.status == 409
                expect(submit).to_be_disabled()
                expect(page_a.locator("#recommendation")).to_have_value("尚未提交的推荐语")
                confirm_action(page_a, lambda: page_a.keyboard.press("Escape"), accept=True)
                expect(entry).to_have_text("已保存的推荐语")
                page_a.locator("#pick-book").click()
                expect(selected).to_be_disabled()
                page_a.keyboard.press("Escape")
                deleted = page_a.request.delete(endpoint + "/" + str(other_work["id"]), headers=headers)
                assert deleted.status == 200
                page_a.locator("#pick-book").click()
                expect(selected).to_be_enabled()
                expect(entry).to_have_count(0)
                page_a.keyboard.press("Escape")
            passed("在豆列内选书","可以搜索并连续添加作品，不能重复添加","已收录的图书不能再选，取消重选后推荐语仍在" +
                   ("。第二次添加时截断响应，核对后显示两条推荐语。另一处添加或移出作品后，重新打开时可选状态与豆列一致" if args.sample else ""))
            visit(page_a, f"/works/{work_id}")
            body = page_a.locator("#review-body")
            expect(body).to_have_value("再次修改的草稿")
            for field, limit, counter in [(body, 1000, "#my-review .counter"),
                                          (page_a.locator("#recommendation"), 500, "dialog .counter")]:
                if limit == 500:
                    page_a.get_by_role("button", name="＋ 加入我的豆列", exact=True).click()
                content = "读📚" * (limit // 2)
                field.fill(content + "甲")
                expect(field).to_have_value(content + "甲")
                expect(page_a.locator(counter)).to_contain_text("超出 1 个字符")
                expect(page_a.locator(counter)).to_be_visible()
                assert not field.evaluate("el=>el.checkValidity()")
                no_overflow(page_a)
                field.fill(content)
                expect(page_a.locator(counter)).to_have_text(f"{limit} / {limit}")
                assert field.evaluate("el=>el.checkValidity()")
                if limit == 1000:
                    page_a.get_by_role("button", name="保存修改", exact=True).click()
                    expect(page_a.locator(".review-body").filter(has_text="读📚读📚").first).to_have_text(content)
                else:
                    page_a.get_by_role("button", name="＋ 新建一个豆列").click()
                    page_a.keyboard.press("Escape")
                    expect(field).to_have_value(content)
                    confirm_action(page_a, lambda: page_a.keyboard.press("Escape"), accept=True)
                    expect(page_a.get_by_role("dialog")).not_to_be_visible()
            passed("含表情的短评与推荐语", "按字符计数，超限保留原文并提示", "短评完整保存 1000 字符，推荐语返回后保留 500 字符，超限均提示多 1 个字符")
            visit(phone,f"/works/{work_id}")
            phone.locator(".rating-options label").filter(has=phone.locator("input[value='2']")).click()
            phone.locator("#review-body").fill("人物很鲜活，结尾有些仓促。")
            phone.get_by_role("button",name="发表评价",exact=True).click()
            expect(phone.locator(".review-body").filter(has_text="结尾有些仓促")).to_be_visible()
            page_a.reload()
            # 以启动时的分布为基准，保留网站数据库里已有用户的评价。
            bins = work["star_counts"]
            total = work["rating_count"] + 2
            visible = min(total, catalog["per_page"])
            low_count = bins["2"] + 1
            if args.sample:
                assert (low_count, total, bins["3"]) == (1, 2, 0)
            low=page_a.locator("#scores a.star-row").filter(has_text="2 星")
            expect(low).to_be_visible()
            score=page_a.locator(".score-pair").inner_text()
            rows = page_a.locator("#scores .star-row")
            distribution = [
                f"{star} 星 {bins[str(star)] + int(star in (2, 5))} 人"
                for star in range(5, 0, -1)
            ]
            expect(rows).to_have_text(distribution)
            if args.sample:
                check_scores("7.0", 2)
            draft="\n这句暂时不提交。"
            body.fill(draft)
            low.click()
            expect(page_a.locator("#reviews")).to_be_focused()
            expect(page_a.locator(".review-filter [aria-current]")).to_have_text(f"2 星 {low_count}")
            expect(page_a.locator("#reviews .review-body").first).to_have_text("人物很鲜活，结尾有些仓促。")
            expect(page_a.locator("#reviews .review-card").first.locator(".stars")).to_have_attribute("aria-label", "2 星")
            expect(body).to_have_value(draft)
            assert score==page_a.locator(".score-pair").inner_text()
            expect(rows).to_have_text(distribution)
            expect(page_a.locator("#reviews .review-card")).to_have_count(min(low_count, catalog["per_page"]))
            no_overflow(page_a)
            expect(page_a.locator("#reviews .inline-count")).to_have_text(f"2 星 · {low_count} 条")
            def check_position():
                header = page_a.locator(".site-header").bounding_box()
                title = page_a.locator("#reviews h2").bounding_box()
                text = page_a.locator("#reviews .review-body").first.bounding_box()
                assert header["y"] + header["height"] <= title["y"] < text["y"]
                assert text["y"] + text["height"] <= page_a.viewport_size["height"]
            check_position()
            low.click()
            check_position()
            page_a.screenshot(path=str(args.artifacts/"filter-narrow.png"))
            page_a.locator(".review-filter a").filter(has_text="全部").click()
            expect(page_a.locator(".review-filter [aria-current]")).to_have_text(f"全部 {total}")
            expect(rows).to_have_text(distribution)
            assert score == page_a.locator(".score-pair").inner_text()
            expect(page_a.locator("#reviews .review-card")).to_have_count(visible)
            if args.sample:
                for author, rating, content in [(names[0], 2, "人物很鲜活，结尾有些仓促。"), (names[1], 5, "读📚" * 500)]:
                    card = page_a.locator("#reviews .review-card").filter(has_text=author)
                    expect(card.locator(".review-body")).to_have_text(content)
                    expect(card.locator(".stars")).to_have_attribute("aria-label", f"{rating} 星")
            expect(body).to_have_value(draft)
            assert body.input_value()==draft
            before_discard=page_a.url
            confirm_action(page_a,page_a.get_by_role("button",name="撤销修改",exact=True).click,accept=True)
            expect(body).to_have_value("读📚"*500)
            expect(page_a.get_by_role("radio", name="5 星", exact=True)).to_be_checked()
            assert page_a.url==before_discard
            passed("按星级查看评价", "筛选不改变全书统计或草稿，能恢复全部评价", f"2 星共 {low_count} 条，切回全部共 {total} 条，评分和草稿保持不变")
            def check_three_stars():
                expect(page_a.locator("#reviews .inline-count")).to_have_text(f"3 星 · {bins['3']} 条")
                expect(page_a.locator(".review-filter [aria-current]")).to_have_text(f"3 星 {bins['3']}")
                assert urllib.parse.parse_qs(page_a.url.partition("?")[2]).get("rating") == ["3"]
                if not bins["3"]:
                    expect(page_a.locator("#reviews")).to_contain_text("暂时没有 3 星评价")
                    expect(page_a.locator("#reviews .review-card")).to_have_count(0)
            visit(page_a,f"/works/{work_id}?review_page=1&rating=3")
            check_three_stars()
            page_a.locator(".review-filter a").filter(has_text="5 星").click()
            expect(page_a.locator("#reviews .review-body").first).to_have_text("读📚"*500)
            expect(page_a.locator(".review-filter [aria-current]")).to_have_text(f"5 星 {bins['5'] + 1}")
            if args.sample:
                expect(page_a.locator("#reviews .review-card")).to_have_count(1)
                expect(page_a.locator("#reviews .stars")).to_have_attribute("aria-label", "5 星")
            filtered_url = page_a.url
            body.fill(draft)
            page_a.locator("#reviews").get_by_role("link",name="修改评价",exact=True).click()
            expect(body).to_be_focused()
            expect(body).to_have_value(draft)
            expect(page_a).to_have_url(filtered_url)
            body.fill("读📚"*500)
            page_a.go_back()
            check_three_stars()
            page_a.locator(".review-filter a").filter(has_text="全部").click()
            expect(page_a.locator("#reviews .review-card")).to_have_count(visible)
            no_overflow(page_a)
            passed("返回尚无评价的星级筛选页", "所选星级没有评价时仍能切换星级，浏览器后退可恢复原筛选条件", f"3 星共 {bins['3']} 条，切到 5 星看到完整短评，后退回到 3 星，全部可恢复")
            page_a.get_by_role("button",name="＋ 加入我的豆列",exact=True).click()
            page_a.get_by_role("button",name="＋ 新建一个豆列").click()
            page_a.locator("#list-name").fill("短篇与长篇")
            long_description="https://example.com/"+"reference"*58
            page_a.locator("#list-description").fill(long_description)
            page_a.get_by_role("button",name="创建豆列",exact=True).click()
            note = "晚上读了前几章，第二天还在想故事里的那幅画。"
            page_a.locator("#recommendation").fill(note)
            note_field = page_a.locator(f'[data-entry="{work_id}"] .recommendation')
            list_id = page_a.locator("#target-list").input_value()
            truncate_response(page_a, "POST", f"/api/lists/{list_id}/items")
            with page_a.expect_response(base + f"/api/lists/{list_id}") as checked:
                page_a.get_by_role("button",name="加入豆列",exact=True).click()
            assert checked.value.request.method == "GET" and checked.value.status == 200
            saved_items = checked.value.json()["data"]["items"]
            assert checked.value.json()["data"]["list"]["name"] == "短篇与长篇"
            assert [(item["work"]["id"], item["recommendation"]) for item in saved_items] == [(work_id, note)]
            expect(page_a.locator("#my-review .entry-saved")).to_contain_text("短篇与长篇")
            page_a.get_by_role("link",name="查看豆列 →",exact=True).click()
            expect(page_a.locator(".page-heading .lead")).to_have_text(long_description)
            expect(page_a.locator(f'[data-entry="{work_id}"]')).to_be_focused()
            expect(note_field).to_have_text(note)
            expect(note_field).to_be_in_viewport()
            no_overflow(page_a)
            page_a.locator(".list-item h2").get_by_role("link", name=work_title, exact=True).click()
            expect(page_a.locator(".detail-intro h1")).to_have_text(work_title)
            page_a.get_by_role("link",name="← 返回豆列详情",exact=True).click()
            expect(note_field).to_have_text(note)
            expect(page_a.get_by_role("heading", name="短篇与长篇", exact=True)).to_be_visible()
            expect(note_field).to_be_in_viewport()
            passed("从作品详情查看新豆列", "从作品详情打开豆列时能直接找到新条目，返回豆列后仍可查看推荐语", "截断添加响应后，重新查询确认作品和推荐语已保存。往返作品详情后推荐语仍可见")
            assert not browser_errors,browser_errors
            passed("网页运行异常检查", "全流程无未捕获脚本异常", "pageerror=0")
            assert len(checks) == 38, f"浏览器测试未完整执行，实际通过 {len(checks)} 组"
            browser.close()
    except Exception as error:
        frames = traceback.extract_tb(error.__traceback__)
        line = next((f.lineno for f in reversed(frames) if Path(f.filename).resolve()==Path(__file__).resolve()), None)
        failed={"type":type(error).__name__,"message":str(error) or "检查未通过",
                "脚本行号":line,"最近的网络错误":network_errors[-5:]}
        raise
    finally:
        cleanup_error=None
        try:
            if attempted or created:
                cleanup_usernames(attempted, created)
        except Exception as error:cleanup_error=str(error)
        report={"浏览器":browser_info,"类型":"浏览器自动化测试","运行时间":time.strftime("%Y-%m-%dT%H:%M:%S%z"),"base_url":base,
                "样本模式":args.sample,"通过数":len(checks),"检查":checks,"失败":failed,"脚本异常":browser_errors,"清理错误":cleanup_error}
        (args.artifacts/"browser-journey.json").write_text(json.dumps(report,ensure_ascii=False,indent=2),encoding="utf-8")
        print(json.dumps(report,ensure_ascii=False,indent=2))
        if cleanup_error:raise RuntimeError("临时测试账号清理失败："+cleanup_error)


if __name__=="__main__":
    main()
