# 新豆瓣

新豆瓣是一个用 Flask 和 PostgreSQL 开发的影音书社区。用户可以检索图书、电影和音乐专辑，标记作品状态、打分、写短评，也可以创建豆列，向其他用户推荐作品。

[首次运行](#首次运行) · [启动网站](#启动网站) · [数据库设计](docs/数据库设计.md) · [测试用例与结果](docs/测试用例与结果.md)

## 文件结构

```text
.
├── README.md                配置与本地运行说明
├── run.py                   网站启动入口
├── .env.example             数据库连接与网站配置示例
├── .gitignore               排除本地配置、虚拟环境和缓存
├── requirements.txt         运行依赖
├── requirements-test.txt    浏览器测试依赖
├── schema.sql               建表语句、约束和索引
├── app/
│   ├── __init__.py          Flask 应用与错误处理
│   ├── api.py               业务接口与查询逻辑
│   └── db.py                数据库连接与参数化查询
├── templates/index.html     页面模板
├── static/
│   ├── app.js               页面交互与接口调用
│   └── style.css            页面样式
├── scripts/
│   ├── crawl_douban.py      采集豆瓣公开数据
│   ├── clean_data.py        清洗与校验数据
│   ├── init_db.py           执行建表脚本
│   ├── import_data.py       导入作品、标签和短评
│   └── start_local.py       检查数据库并启动本地服务
├── data/                    图书、电影、音乐的示例数据与来源文件
├── docs/                    数据库设计、测试用例与结果
└── tests/                   接口、数据库、并发写入、页面解析与浏览器测试
```

## 首次运行

本地运行需要 Python 3.11 或更高版本和 PostgreSQL 14 或更高版本。

### 1. 创建数据库

启动 PostgreSQL，以管理员身份在 psql 中连接到 postgres 数据库。将下列语句中的 `change_me` 换成你设置的密码，再依次执行这两条语句。

```sql
CREATE ROLE douban LOGIN PASSWORD 'change_me';
CREATE DATABASE douban OWNER douban ENCODING 'UTF8' TEMPLATE template0;
```

### 2. 安装依赖并配置连接

在项目根目录执行以下命令。

**Windows PowerShell**

```powershell
py -3 -m venv .venv
.\.venv\Scripts\python.exe -m pip install -r requirements.txt
if (-not (Test-Path -LiteralPath .env)) { Copy-Item -LiteralPath .env.example -Destination .env }
```

**Linux 和 macOS**

```bash
python3 -m venv .venv
.venv/bin/python -m pip install -r requirements.txt
cp -n .env.example .env
```

下文使用 PowerShell。Linux 和 macOS 请将 `.\.venv\Scripts\python.exe` 换成 `.venv/bin/python`。

在 `.env` 中设置数据库连接和会话密钥。

- `DATABASE_URL` 中的 `change_me` 改为建库时设置的密码。密码中的 `@`、`:`、`/` 等特殊字符需要进行 URL 编码。
- `SECRET_KEY` 用于会话签名。将下列命令生成的随机值填入该项。

```powershell
.\.venv\Scripts\python.exe -c "import secrets; print(secrets.token_hex(32))"
```

### 3. 建表并导入示例数据

`data/` 目录中的示例数据包括 24 本图书、6 部电影、9 张音乐专辑和 78 条豆瓣短评。

```powershell
.\.venv\Scripts\python.exe scripts/init_db.py
.\.venv\Scripts\python.exe scripts/import_data.py
.\.venv\Scripts\python.exe run.py --check
```

检查通过后，终端会显示 **11 张项目表、39 部作品**。可用[数据库设计文档中的 SQL](docs/数据库设计.md#按品类核对入库结果) 核对每类作品的数量、标签和短评。

## 启动网站

确认 PostgreSQL 服务正在运行后，在项目根目录执行下列命令。

```powershell
.\.venv\Scripts\python.exe run.py
```

在浏览器中打开终端显示的地址，默认为 <http://127.0.0.1:5002>。如果端口已被占用，修改 `.env` 中的 `PORT` 后重新启动。

选择“科幻”标签可以找到 2 本书和 3 部电影。用户按 1 至 5 星打分，站内平均星级乘 2 后按十分制显示。作品详情页分别列出站内评分和豆瓣评分。首次导入时还没有站内评分，注册并给作品评分后即可在高分榜查看排名。

用户名由 3 至 32 个英文字母、数字或下划线组成，登录时区分大小写。

## 测试

### 后端与数据库

**后端测试会清空测试库中的项目表。** 用管理员账号在 psql 中另建测试库，不能与网站共用。

```sql
CREATE DATABASE douban_test OWNER douban ENCODING 'UTF8' TEMPLATE template0;
```

保留 `.env` 中原有的 `DATABASE_URL`，将它的值复制到 `TEST_DATABASE_URL`，再把测试连接末尾的数据库名改成 `douban_test`。如果另取库名，请用下划线或连字符将 `test` 与其他单词分开。

```powershell
.\.venv\Scripts\python.exe -m unittest discover -s tests -v
```

### 浏览器

启动已导入示例数据的本地网站，再在项目根目录打开另一个终端。两个终端的 `DATABASE_URL` 应指向同一个数据库，`--base-url` 填写网站的实际地址。测试期间请勿手动修改数据。脚本结束时会清理两个临时账号。要复现测试文档中的浏览器结果，请在刚导入随附样本、尚无站内评分的网站上使用 `--sample`。已有评分时去掉 `--sample`，榜单排名和未评分作品数会随实际数据变化。

```powershell
.\.venv\Scripts\python.exe -m pip install -r requirements-test.txt
.\.venv\Scripts\python.exe -m playwright install chromium
.\.venv\Scripts\python.exe tests/browser_journey.py --base-url http://127.0.0.1:5002 --sample
```

## 数据来源与采集

`data/` 下的作品文件用于导入，来源文件记录了对应的豆瓣页面和采集时间。

|品类|作品文件|来源文件|
|---|---|---|
|图书|`works.json`|`sources.json`|
|电影|`films.json`|`film-sources.json`|
|音乐|`music.json`|`music-sources.json`|

### 图书

同一版本的图书可能出现在多个标签页中。脚本按豆瓣编号合并标签，保留书名相同但编号不同的版本。采集和清洗结果写入 `tmp/douban-raw/`，不会覆盖仓库中的示例文件。

```powershell
.\.venv\Scripts\python.exe scripts/crawl_douban.py --limit 24 --delay 2
.\.venv\Scripts\python.exe scripts/clean_data.py
```

导入新书目会更新同一编号的图书资料，保留站内评价。

```powershell
.\.venv\Scripts\python.exe scripts/import_data.py --input tmp/douban-raw/works.json
```

### 电影与音乐

随附电影的年份、导演和评分来自豆瓣公开搜索页。简介根据公开资料整理，每部附两条有原文链接的豆瓣短评。下列命令核对片名与类型，合并电影来源文件中的简介和短评，写入 `tmp/douban-film-search/records.json`。

```powershell
.\.venv\Scripts\python.exe scripts/crawl_douban.py --movie-search-evidence data/film-sources.json
```

若详情页和短评页可公开访问，可将“编号”换成豆瓣条目编号直接采集。

```powershell
.\.venv\Scripts\python.exe scripts/crawl_douban.py --movie-ids 编号
.\.venv\Scripts\python.exe scripts/crawl_douban.py --music-ids 编号
```

电影和专辑的结果分别写入 `tmp/douban-movies/records.json` 和 `tmp/douban-music/records.json`。使用 `scripts/clean_data.py` 的 `--input` 和 `--output` 指定原始文件和清洗结果，再用 `scripts/import_data.py --input` 导入清洗结果。
