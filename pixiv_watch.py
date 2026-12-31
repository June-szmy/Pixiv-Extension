"""pixiv_watch.py —— Pixiv 订阅轮询器（独立进程，不依赖 NoneBot）

职责边界（重要）：
    本模块只负责「发现新作品 → 判断是否值得推送 → 写入 SQLite 队列」。
    它不发送任何 QQ 消息，不认识 bot，不 import nonebot。
    发送由 pixiv.py 那边读 pending 表完成。

对外接口就是 SQLite 的两张表：
    pending   待发送项（pixiv.py 消费后置 sent=1）
    seen      已见过的 pid（去重的唯一依据）
    sub       订阅配置（画师 / 标签）

用法：
    python pixiv_watch.py scan          跑一轮扫描
    python pixiv_watch.py list          看队列里有什么
    python pixiv_watch.py sub           列出订阅
    python pixiv_watch.py add-user 962896
    python pixiv_watch.py add-tag 猫耳
    python pixiv_watch.py rm <id>
    python pixiv_watch.py stats
"""

from __future__ import annotations

import asyncio
import json
import random
import re
import sqlite3
import sys
import time
from dataclasses import dataclass, field
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

import aiohttp

import piext_net as net

BASE_DIR = Path(__file__).resolve().parent
CONFIG_PATH = BASE_DIR / "config.json"
DB_PATH = BASE_DIR / "pixiv_watch.db"

# 反风控参数（沿用 main.py 的尺度）
BASE_DELAY = 1.0
RANDOM_DELAY = 0.5
CONCURRENT_LIMIT = 3
ERROR_THRESHOLD = 5

# 标签扫描里「详情没取到」的 pid → 连续失败次数；两次都失败才认定作品没了
_DETAIL_FAILS: dict[int, int] = {}

UA = (
    "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 "
    "(KHTML, like Gecko) Chrome/137.0.0.0 Safari/537.36"
)
PIXIV_BASE = "https://www.pixiv.net"
REFERER = "https://www.pixiv.net/"


# --------------------------------------------------------------------------
# 配置
# --------------------------------------------------------------------------
def load_config() -> dict[str, Any]:
    if not CONFIG_PATH.exists():
        raise SystemExit(f"找不到配置文件 {CONFIG_PATH}")
    cfg = json.loads(CONFIG_PATH.read_text(encoding="utf-8"))
    if not cfg.get("pixivcookie"):
        raise SystemExit("config.json 里 pixivcookie 为空，先填一个有效的 cookie")
    return cfg


def build_headers(cookie: str) -> dict[str, str]:
    return {"referer": REFERER, "user-agent": UA, "cookie": cookie}


# --------------------------------------------------------------------------
# 数据库
# --------------------------------------------------------------------------
SCHEMA = """
CREATE TABLE IF NOT EXISTS target (
    id          INTEGER PRIMARY KEY AUTOINCREMENT,
    kind        TEXT NOT NULL,              -- 'group' | 'user'
    target_id   INTEGER NOT NULL,           -- 群号 或 QQ 号
    name        TEXT DEFAULT '',
    enabled     INTEGER NOT NULL DEFAULT 1,
    created_at  INTEGER NOT NULL,
    UNIQUE(kind, target_id)
);

CREATE TABLE IF NOT EXISTS sub (
    id          INTEGER PRIMARY KEY AUTOINCREMENT,
    kind        TEXT NOT NULL,              -- 'user' | 'tag'
    code        TEXT NOT NULL,              -- userId 或 tag 名
    name        TEXT DEFAULT '',            -- 画师名，标签留空
    enabled     INTEGER NOT NULL DEFAULT 1,
    created_at  INTEGER NOT NULL,
    target_id   INTEGER NOT NULL DEFAULT 0, -- 属于哪个推送目标
    UNIQUE(kind, code, target_id)
);

CREATE TABLE IF NOT EXISTS seen (
    pid         INTEGER NOT NULL,
    target_id   INTEGER NOT NULL DEFAULT 0, -- 每个目标各自判定「见过」
    first_seen  INTEGER NOT NULL,
    kind        TEXT NOT NULL,
    code        TEXT NOT NULL,
    PRIMARY KEY (pid, target_id)
);

CREATE INDEX IF NOT EXISTS idx_seen_target ON seen(target_id, pid);
CREATE TABLE IF NOT EXISTS library_artist (
    folder       TEXT PRIMARY KEY,
    uid          INTEGER,
    name         TEXT NOT NULL DEFAULT '',
    name_at      INTEGER NOT NULL DEFAULT 0,
    status       TEXT NOT NULL DEFAULT 'ok',
    skip_migrate INTEGER NOT NULL DEFAULT 0
);

CREATE TABLE IF NOT EXISTS library_work (
    pid            INTEGER PRIMARY KEY,
    folder         TEXT NOT NULL,
    uid            INTEGER,
    title          TEXT NOT NULL DEFAULT '',
    description    TEXT NOT NULL DEFAULT '',
    tags           TEXT NOT NULL DEFAULT '[]',
    page_count     INTEGER NOT NULL DEFAULT 0,
    xrestrict      INTEGER,
    ai_type        INTEGER,
    illust_type    INTEGER NOT NULL DEFAULT 0,
    bookmark_count INTEGER NOT NULL DEFAULT 0,
    like_count     INTEGER NOT NULL DEFAULT 0,
    view_count     INTEGER NOT NULL DEFAULT 0,
    source_status   TEXT NOT NULL DEFAULT 'unknown',
    meta_source     TEXT NOT NULL DEFAULT '',
    meta_provenance TEXT NOT NULL DEFAULT '{}',
    ext_checked_at  INTEGER,
    ext_status      TEXT NOT NULL DEFAULT '',
    created_at      INTEGER,
    downloaded_at   INTEGER NOT NULL,
    enriched_at     INTEGER
);

CREATE TABLE IF NOT EXISTS library_image (
    pid         INTEGER NOT NULL,
    page        INTEGER NOT NULL,
    file        TEXT NOT NULL,
    bytes       INTEGER NOT NULL DEFAULT 0,
    size        TEXT NOT NULL DEFAULT 'original',
    missing     INTEGER NOT NULL DEFAULT 0,
    width       INTEGER NOT NULL DEFAULT 0,
    height      INTEGER NOT NULL DEFAULT 0,
    md5         TEXT NOT NULL DEFAULT '',
    phash       TEXT NOT NULL DEFAULT '',
    source_site TEXT NOT NULL DEFAULT 'pixiv',
    source_url  TEXT NOT NULL DEFAULT '',
    PRIMARY KEY (pid, page)
);

CREATE TABLE IF NOT EXISTS library_tag (
    tag      TEXT NOT NULL,
    pid      INTEGER NOT NULL,
    category TEXT NOT NULL DEFAULT 'general',
    source   TEXT NOT NULL DEFAULT 'pixiv',
    PRIMARY KEY (tag, pid)
);

CREATE TABLE IF NOT EXISTS library_external_ref (
    id           INTEGER PRIMARY KEY AUTOINCREMENT,
    pid          INTEGER NOT NULL,
    page         INTEGER,
    site         TEXT NOT NULL,
    external_id  TEXT NOT NULL,
    external_url TEXT NOT NULL DEFAULT '',
    md5          TEXT NOT NULL DEFAULT '',
    match_method TEXT NOT NULL DEFAULT '',
    confidence   REAL NOT NULL DEFAULT 1.0,
    status       TEXT NOT NULL DEFAULT 'ok',
    raw_meta     TEXT NOT NULL DEFAULT '{}',
    fetched_at   INTEGER NOT NULL DEFAULT 0,
    UNIQUE(site, external_id)
);

CREATE INDEX IF NOT EXISTS idx_lib_work_folder ON library_work(folder, downloaded_at);
CREATE INDEX IF NOT EXISTS idx_library_tag_pid ON library_tag(pid);
CREATE INDEX IF NOT EXISTS idx_lib_image_pid_missing ON library_image(pid, missing, page);
CREATE INDEX IF NOT EXISTS idx_lib_work_downloaded ON library_work(downloaded_at DESC, pid DESC);
CREATE INDEX IF NOT EXISTS idx_lib_work_created ON library_work(created_at DESC, pid DESC);
CREATE INDEX IF NOT EXISTS idx_ext_ref_pid_page ON library_external_ref(pid, page);
CREATE INDEX IF NOT EXISTS idx_ext_ref_site_status ON library_external_ref(site, status);
CREATE TABLE IF NOT EXISTS cmd_usage (
    day     TEXT NOT NULL,
    cmd     TEXT NOT NULL,
    target  TEXT NOT NULL,
    user    TEXT NOT NULL,
    count   INTEGER NOT NULL DEFAULT 0,
    PRIMARY KEY (day, cmd, target, user)
);

CREATE TABLE IF NOT EXISTS cmd_cooldown (
    cmd     TEXT NOT NULL,
    target  TEXT NOT NULL,
    user    TEXT NOT NULL,
    last_at REAL NOT NULL,
    PRIMARY KEY (cmd, target, user)
);



-- 屏蔽标签：命中这些标签的作品不推送
CREATE TABLE IF NOT EXISTS ban_tag (
    id          INTEGER PRIMARY KEY AUTOINCREMENT,
    tag         TEXT NOT NULL UNIQUE,
    created_at  INTEGER NOT NULL
);

-- 标签糖：关键词 → 真实 pixiv 标签的映射
-- 例：白丝 → 白タイツ，用户 #订阅标签 白丝 时实际用 白タイツ 去搜
CREATE TABLE IF NOT EXISTS sugar_tag (
    id          INTEGER PRIMARY KEY AUTOINCREMENT,
    keyword     TEXT NOT NULL UNIQUE,       -- 用户说的词
    bind_tags   TEXT NOT NULL,              -- 实际去搜的 pixiv 标签（可逗号分隔多个）
    created_at  INTEGER NOT NULL
);

CREATE TABLE IF NOT EXISTS pending (
    id          INTEGER PRIMARY KEY AUTOINCREMENT,
    pid         INTEGER NOT NULL,
    sub_id      INTEGER NOT NULL,
    target_id   INTEGER NOT NULL DEFAULT 0, -- 这条要发到哪个目标
    kind        TEXT NOT NULL,
    code        TEXT NOT NULL,
    url         TEXT NOT NULL,
    title       TEXT DEFAULT '',
    user_id     INTEGER NOT NULL DEFAULT 0,
    user_name   TEXT DEFAULT '',
    illust_type INTEGER NOT NULL DEFAULT 0,
    page_count  INTEGER NOT NULL DEFAULT 1,
    is_r18      INTEGER NOT NULL DEFAULT 0,
    is_ai       INTEGER NOT NULL DEFAULT 0,
    -- 下面三个给消息模板用（{BookmarkCount} / {LikeCount} / {ViewCount}）
    bookmark_count INTEGER NOT NULL DEFAULT 0,
    like_count  INTEGER NOT NULL DEFAULT 0,
    view_count  INTEGER NOT NULL DEFAULT 0,
    tags        TEXT DEFAULT '[]',
    images      TEXT DEFAULT '[]',
    created_at  INTEGER NOT NULL,
    sent        INTEGER NOT NULL DEFAULT 0,
    sent_at     INTEGER,
    -- 内容被按目标开关拒绝：终态离队（1=跳过，不再重判）
    skipped     INTEGER NOT NULL DEFAULT 0,
    -- 文字已发到目标：重试轮只补图，不把文案再发一遍
    text_sent   INTEGER NOT NULL DEFAULT 0,
    UNIQUE(pid, sub_id, target_id)
);

CREATE INDEX IF NOT EXISTS idx_pending_sent ON pending(sent, id);
CREATE INDEX IF NOT EXISTS idx_pending_target ON pending(target_id, sent);

CREATE TABLE IF NOT EXISTS work_cache (
    pid         INTEGER PRIMARY KEY,
    data        TEXT NOT NULL,
    fetched_at  INTEGER NOT NULL
);

CREATE TABLE IF NOT EXISTS booru_post_cache (
    site        TEXT NOT NULL,
    post_id     TEXT NOT NULL,
    pixiv_id    INTEGER,
    md5         TEXT NOT NULL DEFAULT '',
    rating      TEXT NOT NULL DEFAULT 'g',
    score       INTEGER NOT NULL DEFAULT 0,
    fav_count   INTEGER NOT NULL DEFAULT 0,
    width       INTEGER NOT NULL DEFAULT 0,
    height      INTEGER NOT NULL DEFAULT 0,
    artist      TEXT NOT NULL DEFAULT '',
    tags_json   TEXT NOT NULL DEFAULT '{}',
    file_url    TEXT NOT NULL DEFAULT '',
    sample_url  TEXT NOT NULL DEFAULT '',
    preview_url TEXT NOT NULL DEFAULT '',
    source_url  TEXT NOT NULL DEFAULT '',
    post_url    TEXT NOT NULL DEFAULT '',
    raw_json    TEXT NOT NULL DEFAULT '{}',
    fetched_at  INTEGER NOT NULL DEFAULT 0,
    PRIMARY KEY (site, post_id)
);

CREATE TABLE IF NOT EXISTS booru_work (
    id            INTEGER PRIMARY KEY AUTOINCREMENT,
    site          TEXT NOT NULL,
    post_id       TEXT NOT NULL,
    post_url      TEXT NOT NULL DEFAULT '',
    source_url    TEXT NOT NULL DEFAULT '',
    pixiv_id      INTEGER,
    md5           TEXT NOT NULL DEFAULT '',
    rating        TEXT NOT NULL DEFAULT 'g',
    xrestrict     INTEGER NOT NULL DEFAULT 0,
    ai_type       INTEGER NOT NULL DEFAULT 0,
    artist        TEXT NOT NULL DEFAULT '',
    score         INTEGER NOT NULL DEFAULT 0,
    width         INTEGER NOT NULL DEFAULT 0,
    height        INTEGER NOT NULL DEFAULT 0,
    file          TEXT NOT NULL DEFAULT '',
    bytes         INTEGER NOT NULL DEFAULT 0,
    missing       INTEGER NOT NULL DEFAULT 0,
    tags          TEXT NOT NULL DEFAULT '[]',
    raw_meta      TEXT NOT NULL DEFAULT '{}',
    downloaded_at INTEGER NOT NULL DEFAULT 0,
    UNIQUE(site, post_id)
);

CREATE TABLE IF NOT EXISTS booru_tag (
    work_id     INTEGER NOT NULL,
    tag         TEXT NOT NULL,
    category    TEXT NOT NULL DEFAULT 'general',
    PRIMARY KEY (work_id, tag)
);

CREATE TABLE IF NOT EXISTS sauce_recovery_cache (
    cache_key   TEXT PRIMARY KEY,      -- 'md5:<本地首图 md5>' 或 'pid:<pid>'
    result_json TEXT NOT NULL DEFAULT '{}',
    fetched_at  INTEGER NOT NULL DEFAULT 0
);

CREATE TABLE IF NOT EXISTS sauce_recovery_usage (
    day        TEXT PRIMARY KEY,       -- 本地日期 YYYY-MM-DD（Asia/Shanghai）
    used       INTEGER NOT NULL DEFAULT 0,
    updated_at INTEGER NOT NULL DEFAULT 0
);
"""


def db_connect() -> sqlite3.Connection:
    conn = sqlite3.connect(DB_PATH, timeout=30)
    conn.row_factory = sqlite3.Row
    conn.execute("PRAGMA journal_mode=WAL")
    conn.execute("PRAGMA busy_timeout=30000")
    return conn


def db_init() -> None:
    conn = db_connect()
    try:
        conn.executescript(SCHEMA)
        _migrate(conn)
        conn.commit()
    finally:
        conn.close()


# 老库补列：CREATE TABLE IF NOT EXISTS 不会给已有表加列，
# 所以新增字段要在这儿补一遍（sqlite 的 ADD COLUMN 很便宜）。
_MIGRATIONS: dict[str, dict[str, str]] = {
    "pending": {
        "bookmark_count": "INTEGER NOT NULL DEFAULT 0",
        "like_count": "INTEGER NOT NULL DEFAULT 0",
        "view_count": "INTEGER NOT NULL DEFAULT 0",
        # 发送失败计数：失败不置 sent，留队重试；超过上限才放弃
        "send_try": "INTEGER NOT NULL DEFAULT 0",
        # 内容被按目标开关拒绝：置 1 终态离队，和 sent 一样不算待发送
        "skipped": "INTEGER NOT NULL DEFAULT 0",
        # 文字已发到目标：重试轮只补图，不把文案再发一遍
        "text_sent": "INTEGER NOT NULL DEFAULT 0",
    },
    "library_work": {
        "description": "TEXT NOT NULL DEFAULT ''",
        "bookmark_count": "INTEGER NOT NULL DEFAULT 0",
        "like_count": "INTEGER NOT NULL DEFAULT 0",
        "view_count": "INTEGER NOT NULL DEFAULT 0",
        "source_status": "TEXT NOT NULL DEFAULT 'unknown'",
        "meta_source": "TEXT NOT NULL DEFAULT ''",
        "meta_provenance": "TEXT NOT NULL DEFAULT '{}'",
        "ext_checked_at": "INTEGER",
        "ext_status": "TEXT NOT NULL DEFAULT ''",
    },
    "library_artist": {
        "status": "TEXT NOT NULL DEFAULT 'ok'",
        "skip_migrate": "INTEGER NOT NULL DEFAULT 0",
    },
    "library_image": {
        "width": "INTEGER NOT NULL DEFAULT 0",
        "height": "INTEGER NOT NULL DEFAULT 0",
        "md5": "TEXT NOT NULL DEFAULT ''",
        "phash": "TEXT NOT NULL DEFAULT ''",
        "source_site": "TEXT NOT NULL DEFAULT 'pixiv'",
        "source_url": "TEXT NOT NULL DEFAULT ''",
    },
    "library_tag": {
        "category": "TEXT NOT NULL DEFAULT 'general'",
        "source": "TEXT NOT NULL DEFAULT 'pixiv'",
    },
}


def _backfill_library_tags(conn: sqlite3.Connection) -> None:
    """若 library_tag 为空而 library_work 已有 tags JSON，则一次性回填倒排索引。"""
    try:
        if conn.execute("SELECT 1 FROM library_tag LIMIT 1").fetchone() is not None:
            return
        rows = conn.execute(
            "SELECT pid, tags FROM library_work WHERE tags <> '[]' AND tags <> ''"
        ).fetchall()
    except sqlite3.DatabaseError:
        return
    pairs: list[tuple[str, int]] = []
    for r in rows:
        pid = int(r["pid"])
        try:
            raw = json.loads(r["tags"] or "[]")
        except (TypeError, ValueError):
            continue
        if isinstance(raw, dict):
            raw = raw.get("tags") or []
        if not isinstance(raw, list):
            continue
        for item in raw:
            t = str(item.get("tag") if isinstance(item, dict) else item).strip()
            if t:
                pairs.append((t, pid))
    if pairs:
        conn.executemany("INSERT OR IGNORE INTO library_tag(tag, pid) VALUES(?, ?)", pairs)


_POST_MIGRATE_INDEXES = (
    "CREATE INDEX IF NOT EXISTS idx_lib_work_bookmark ON library_work(bookmark_count DESC, pid DESC)",
    "CREATE INDEX IF NOT EXISTS idx_lib_work_status ON library_work(source_status)",
    "CREATE INDEX IF NOT EXISTS idx_lib_image_md5 ON library_image(md5)",
    "CREATE INDEX IF NOT EXISTS idx_ext_ref_pid_page ON library_external_ref(pid, page)",
    "CREATE INDEX IF NOT EXISTS idx_ext_ref_site_status ON library_external_ref(site, status)",
    "CREATE INDEX IF NOT EXISTS idx_booru_cache_fetched ON booru_post_cache(fetched_at)",
    "CREATE INDEX IF NOT EXISTS idx_booru_work_site ON booru_work(site)",
    "CREATE INDEX IF NOT EXISTS idx_booru_work_md5 ON booru_work(md5)",
    "CREATE INDEX IF NOT EXISTS idx_booru_work_pixiv ON booru_work(pixiv_id)",
    "CREATE INDEX IF NOT EXISTS idx_booru_tag_tag ON booru_tag(tag)",
)


def _migrate(conn: sqlite3.Connection) -> None:
    for table, cols in _MIGRATIONS.items():
        try:
            have = {r["name"] for r in conn.execute(f"PRAGMA table_info({table})")}
        except sqlite3.DatabaseError:
            continue
        for name, decl in cols.items():
            if name not in have:
                try:
                    conn.execute(f"ALTER TABLE {table} ADD COLUMN {name} {decl}")
                except sqlite3.DatabaseError:
                    pass
    for ddl in _POST_MIGRATE_INDEXES:
        try:
            conn.execute(ddl)
        except sqlite3.DatabaseError:
            pass
    _backfill_library_tags(conn)
    conn.commit()


# 中文标签结果少于这个数，才补搜一次反查出来的日文标签
TAG_SUPPLEMENT_BELOW = 1000


def ja_tag_from_body(tag: str, body: dict[str, Any] | None) -> str:
    """从搜索返回的 body.tagTranslation 里找 zh == tag 的日文标签。

    tagTranslation 形如 {"セーラー服": {"zh": "水手服", "en": "..."}}；
    少数接口版本直接给字符串，一并兼容。找不到返回空串。
    """
    tr = (body or {}).get("tagTranslation")
    if not isinstance(tr, dict):
        return ""
    for ja, meta in tr.items():
        if isinstance(meta, dict):
            if str(meta.get("zh") or "").strip() == tag:
                return str(ja)
        elif isinstance(meta, str) and meta.strip() == tag:
            return str(ja)
    return ""


def search_total_from_body(body: dict[str, Any] | None, fallback: int = 0) -> int:
    """从搜索返回的 body 里取 Pixiv 报告的标签总作品数；取不到时回退 fallback。"""
    if isinstance(body, dict):
        for key in ("illust", "illustManga"):
            node = body.get(key)
            if isinstance(node, dict) and node.get("total") is not None:
                try:
                    total = int(node["total"])
                    if total >= 0:
                        return total
                except (TypeError, ValueError):
                    pass
    return max(0, int(fallback))


def tags_to_search(tag: str, first_count: int, body: dict[str, Any] | None) -> list[str]:
    """给一个标签，返回要一起搜的列表。

    first_count 应传 Pixiv 返回的总作品数（body.illust.total）；
    第一次结果够多就只搜它；偏少（中文标签常见）才补搜反查出的日文。
    """
    out = [tag]
    if first_count >= TAG_SUPPLEMENT_BELOW:
        return out
    ja = ja_tag_from_body(tag, body)
    if ja and ja != tag:
        out.append(ja)
    return out


# --------------------------------------------------------------------------
# 作品详情缓存
#
# 拿收藏数只能逐个查 /ajax/illust/{pid}，搜索接口不带。同一批 pid 反复扫时
# 每次都重查很浪费，所以按「作品发布多久」分级缓存：
#   <6h   不吃缓存（收藏数还在涨，宁可重抓）
#   6~72h 缓存 2 小时
#   >72h  缓存 1 天
# 只缓存拿到的成功结果；失败返回 {} 不写库，免得一次网络抖动毒化一整天。
# urls 只留 original 一个（不带时效参数），small/regular 由调用方现拼。
# --------------------------------------------------------------------------
WORK_CACHE_FIELDS = (
    "title", "description", "userId", "userName", "illustType", "pageCount",
    "xRestrict", "aiType", "bookmarkCount", "viewCount", "likeCount",
    "tags", "createDate",
)
WORK_CACHE_MAX_ROWS = 20000
WORK_CACHE_TTL_HOUR = 2.0
WORK_CACHE_TTL_DAY = 24.0
WORK_CACHE_FRESH_HOUR = 6.0


def _parse_create_ts(create_date: str) -> float | None:
    """ISO 时间 → 时间戳。解析不了返回 None。"""
    s = str(create_date or "").strip()
    if not s:
        return None
    try:
        return datetime.fromisoformat(s.replace("Z", "+00:00")).timestamp()
    except ValueError:
        return None


def work_cache_ttl(create_date: str, now: float) -> float:
    """该作品在 quality 用途下的缓存有效期（秒）。0 = 不吃缓存。"""
    ts = _parse_create_ts(create_date)
    if ts is None:
        return WORK_CACHE_TTL_DAY * 3600      # 老库/异常数据按最久算
    age_h = max(0.0, (now - ts) / 3600.0)
    if age_h < WORK_CACHE_FRESH_HOUR:
        return 0.0
    if age_h <= 72.0:
        return WORK_CACHE_TTL_HOUR * 3600
    return WORK_CACHE_TTL_DAY * 3600


def _work_cache_row(pid: int) -> tuple[str, int] | None:
    try:
        with db_connect() as conn:
            row = conn.execute(
                "SELECT data, fetched_at FROM work_cache WHERE pid=?", (int(pid),)
            ).fetchone()
            return (row["data"], int(row["fetched_at"])) if row else None
    except sqlite3.DatabaseError:
        return None


def work_cache_get(pid: int, purpose: str = "quality",
                   now: float | None = None) -> dict[str, Any] | None:
    """命中就返回详情（形状与 /ajax/illust 的 body 一致）；不命中返回 None。"""
    row = _work_cache_row(pid)
    if not row:
        return None
    raw, fetched_at = row
    try:
        cached = json.loads(raw)
    except (TypeError, ValueError):
        return None
    if not isinstance(cached, dict) or not cached:
        return None
    if purpose != "meta":
        ttl = work_cache_ttl(str(cached.get("createDate") or ""),
                             time.time() if now is None else now)
        if ttl <= 0 or (time.time() if now is None else now) - fetched_at > ttl:
            return None
    return cached


def work_cache_put(pid: int, detail: dict[str, Any]) -> None:
    """写缓存。只留判定和拼地址要用的字段，几十 KB 的 detail 不整坨存。"""
    if not detail:
        return
    slim = {k: detail.get(k) for k in WORK_CACHE_FIELDS}
    if slim.get("description") is not None:
        slim["description"] = str(slim["description"] or "")[:2000]
    urls = detail.get("urls")
    if isinstance(urls, dict):
        # original 不带时效参数；small 只给动图兜底（动图的 original 是 zip，拼不出图）。
        slim["urls"] = {"original": urls.get("original") or "",
                        "small": urls.get("small") or ""}
    else:
        slim["urls"] = {"original": "", "small": ""}
    try:
        with db_connect() as conn:
            conn.execute(
                "INSERT INTO work_cache(pid, data, fetched_at) VALUES(?,?,?) "
                "ON CONFLICT(pid) DO UPDATE SET data=excluded.data, "
                "fetched_at=excluded.fetched_at",
                (int(pid), json.dumps(slim, ensure_ascii=False), int(time.time())),
            )
    except sqlite3.DatabaseError:
        pass


def db_prune_work_cache(max_rows: int = WORK_CACHE_MAX_ROWS) -> int:
    """清缓存：超过行数上限的按最老丢；顺手清掉 30 天没动过的。"""
    removed = 0
    try:
        with db_connect() as conn:
            cutoff = int(time.time()) - 30 * 86400
            cur = conn.execute("DELETE FROM work_cache WHERE fetched_at < ?", (cutoff,))
            removed += cur.rowcount if cur.rowcount > 0 else 0
            cur = conn.execute(
                "DELETE FROM work_cache WHERE pid NOT IN "
                "(SELECT pid FROM work_cache ORDER BY fetched_at DESC LIMIT ?)",
                (int(max_rows),),
            )
            removed += cur.rowcount if cur.rowcount > 0 else 0
    except sqlite3.DatabaseError:
        pass
    return removed


# --------------------------------------------------------------------------
# 数据结构
# --------------------------------------------------------------------------
@dataclass
class WorkInfo:
    """一个作品的全部推送所需信息。"""

    pid: int
    user_id: int
    user_name: str
    title: str
    illust_type: int
    page_count: int
    is_r18: bool
    is_ai: bool
    tags: list[str] = field(default_factory=list)
    images: list[str] = field(default_factory=list)
    like_count: int = 0
    bookmark_count: int = 0
    view_count: int = 0
    create_date: str = ""

    @property
    def url(self) -> str:
        return f"{PIXIV_BASE}/artworks/{self.pid}"


_PRIVATE_ERR_HINTS = (
    "非公开", "非公開", "マイピク", "mypixiv", "private",
    "閲覧制限", "查看限制", "公開範囲", "公开范围",
)
_DELETED_ERR_HINTS = (
    "削除", "已删除", "已被删除", "不存在", "not found", "deleted",
    "存在しません", "idが不正", "cannot be found", "該当作品",
)


def _classify_pixiv_error(http_status: int, data: dict[str, Any] | None) -> str:
    """区分明确失效（deleted / private）、鉴权失效（auth）与临时网络/限流故障（transient）。"""
    msg = str((data or {}).get("message") or "").lower()
    if any(k in msg for k in _PRIVATE_ERR_HINTS):
        return "private"
    if http_status == 404:
        return "deleted"
    if http_status in (401, 403):
        return "auth"
    if data and data.get("error"):
        if any(k in msg for k in _DELETED_ERR_HINTS):
            return "deleted"
    return "transient"


def describe_pixiv_error(status: str, err: dict[str, Any] | None = None) -> str:
    """将 Pixiv 请求失败的状态码、异常类型与分类转换为清晰的中文说明。"""
    info = err or {}
    http_status = info.get("http_status")
    exc_type = str(info.get("exc_type") or "")
    msg = str(info.get("message") or "").strip()

    if status == "private":
        suffix = f"（HTTP {http_status}）" if isinstance(http_status, int) else ""
        return f"该作品为非公开或仅限好P友可见{suffix}"
    if status == "deleted" or http_status == 404:
        code = http_status if isinstance(http_status, int) else 404
        return f"作品不存在或已被删除（HTTP {code}）"
    if http_status == 401:
        return "Pixiv Cookie 已失效或未登录（HTTP 401），请更新 Cookie"
    if http_status == 403:
        return "访问被拒绝（HTTP 403，可能是 Cookie 权限不足或触发风控）"
    if status == "auth":
        return "Pixiv 鉴权失败，请检查 Cookie 是否有效"
    if http_status == 400:
        return "请求参数无效（HTTP 400），请检查作品 ID 是否正确"
    if http_status == 429:
        return "请求过于频繁，被 Pixiv 限流（HTTP 429），请稍后再试"
    if isinstance(http_status, int) and 500 <= http_status < 600:
        return f"Pixiv 服务器异常（HTTP {http_status}），请稍后再试"
    if isinstance(http_status, int) and http_status != 200:
        return f"Pixiv 返回异常状态码（HTTP {http_status}），请稍后再试"
    if "Timeout" in exc_type:
        return "请求超时（网络或代理波动），请稍后再试"
    if "Proxy" in exc_type:
        return "代理连接失败，请检查代理服务是否正常"
    if any(k in exc_type for k in ("Connector", "Disconnected", "ClientOSError", "ClientConnectionError")):
        return "网络连接失败（网络波动或代理断流），请稍后再试"
    if exc_type in ("JSONDecodeError", "ValueError", "ContentTypeError") or (
        http_status == 200 and msg == "empty body"
    ):
        return "返回内容异常（可能遇到风控页或网络异常），请稍后再试"
    if http_status == 200 and msg:
        return f"Pixiv 返回错误（{msg}）"
    return "请求失败（网络波动或服务暂时不可用），请稍后再试"


def describe_work_error(pid: int, status: str, err: dict[str, Any] | None = None) -> str:
    """按作品拉取失败原因生成带 PID 的提示语。"""
    reason = describe_pixiv_error(status, err)
    if status == "private":
        return f"作品 {pid} 无法查看：{reason}"
    return f"取不到作品 {pid}：{reason}"


# --------------------------------------------------------------------------
# Pixiv 客户端
# --------------------------------------------------------------------------
class PixivClient:
    def __init__(self, cfg: dict[str, Any]) -> None:
        self.cookie = cfg["pixivcookie"]
        self.headers = build_headers(self.cookie)
        self.proxy = net.proxy_for(cfg, "pixiv")
        self.sem = asyncio.Semaphore(CONCURRENT_LIMIT)
        self.session: aiohttp.ClientSession | None = None
        self.errors = 0
        self.last_error: dict[str, Any] = {
            "status": "ok",
            "http_status": None,
            "exc_type": "",
            "message": "",
        }

    def _set_last_error(
        self,
        status: str,
        http_status: int | None = None,
        exc_type: str = "",
        message: str = "",
    ) -> None:
        self.last_error = {
            "status": status,
            "http_status": http_status,
            "exc_type": exc_type,
            "message": message,
        }

    async def __aenter__(self) -> PixivClient:
        self.session = aiohttp.ClientSession(
            headers=self.headers,
            timeout=aiohttp.ClientTimeout(total=40),
        )
        return self

    async def __aexit__(self, *exc: object) -> None:
        if self.session:
            await self.session.close()

    async def _get_json_status(
        self, url: str, retries: int = 3
    ) -> tuple[dict[str, Any] | None, str]:
        """带重试的 JSON GET，同时返回状态码分类：ok / deleted / private / auth / transient。"""
        assert self.session is not None
        self._set_last_error("ok")
        for attempt in range(1, retries + 1):
            attempt_http: int | None = None
            try:
                async with self.sem:
                    async with self.session.get(url, proxy=self.proxy) as resp:
                        attempt_http = resp.status
                        if resp.status == 404:
                            body: dict[str, Any] | None = None
                            try:
                                raw = await resp.json(content_type=None)
                                if isinstance(raw, dict):
                                    body = raw
                            except Exception:  # noqa: BLE001
                                pass
                            st = _classify_pixiv_error(404, body)
                            self._set_last_error(
                                st,
                                http_status=404,
                                message=str((body or {}).get("message") or ""),
                            )
                            return None, st
                        if resp.status in (401, 403):
                            self._set_last_error("auth", http_status=resp.status)
                            print(f"  [cookies失效?] {resp.status} {url}")
                            return None, "auth"
                        if resp.status == 400:
                            body = None
                            try:
                                raw = await resp.json(content_type=None)
                                if isinstance(raw, dict):
                                    body = raw
                            except Exception:  # noqa: BLE001
                                pass
                            self._set_last_error(
                                "transient",
                                http_status=400,
                                message=str((body or {}).get("message") or ""),
                            )
                            return None, "transient"
                        if resp.status != 200:
                            raise aiohttp.ClientError(f"HTTP {resp.status}")
                        data = await resp.json(content_type=None)
                await asyncio.sleep(BASE_DELAY + random.uniform(0, RANDOM_DELAY))
                if isinstance(data, dict) and data.get("error"):
                    st = _classify_pixiv_error(200, data)
                    self._set_last_error(
                        st,
                        http_status=200,
                        message=str(data.get("message") or ""),
                    )
                    return data, st
                self._set_last_error("ok", http_status=200)
                return data, "ok"
            except (aiohttp.ClientError, asyncio.TimeoutError, ValueError) as e:
                # ValueError 包括 JSON 解码失败：Cloudflare 挑战页是 HTML，
                # 以前这里会直接抛出去，把整轮标签扫描打断
                if attempt >= retries:
                    self._set_last_error(
                        "transient",
                        http_status=attempt_http,
                        exc_type=type(e).__name__,
                        message=str(e),
                    )
                    print(f"  [失败] {type(e).__name__}: {e}")
                    self.errors += 1
                    return None, "transient"
                await asyncio.sleep(BASE_DELAY * (2 ** (attempt - 1)))
        return None, "transient"

    async def _get_json(self, url: str, retries: int = 3) -> dict[str, Any] | None:
        """带重试的 JSON GET。失败返回 None 而不是抛异常。"""
        data, _status = await self._get_json_status(url, retries=retries)
        return data

    # ---------------- 接口封装 ----------------
    async def search_tag(
        self, tag: str, mode: str = "all", max_pages: int = 5,
        s_mode: str = "s_tag",
    ) -> list[dict[str, Any]]:
        """标签搜索，只回作品列表（老接口，调用方不用关心 body）。"""
        items, _body = await self.search_tag_body(tag, mode, max_pages, s_mode=s_mode)
        return items

    async def search_tag_body(
        self, tag: str, mode: str = "all", max_pages: int = 5,
        s_mode: str = "s_tag",
    ) -> tuple[list[dict[str, Any]], dict[str, Any]]:
        """标签搜索，顺带把 body 回出去。

        body 里有 relatedTags / tagTranslation，可以用来反查日文标签，
        所以别像以前那样拿到 items 就把整坨丢掉。

        mode: all / r18；s_mode: s_tag(部分一致) / s_tag_full(完全一致)。
        单页 60 条，取 max_pages 页凑够样本量，
        否则「按时间排序的最新一批」全是刚发布、收藏还没涨起来的新图，
        质量门槛会全部卡掉。
        """
        from urllib.parse import quote

        q = quote(tag)
        collected: list[dict[str, Any]] = []
        first_body: dict[str, Any] = {}
        for page in range(1, max_pages + 1):
            url = (
                f"{PIXIV_BASE}/ajax/search/illustrations/{q}"
                f"?word={q}&order=date_d&mode={mode}&p={page}"
                f"&s_mode={s_mode}&type=illust_and_ugoira&lang=zh"
            )
            data = await self._get_json(url)
            if not data or data.get("error"):
                break
            body = data.get("body") or {}
            if not first_body:
                first_body = body
            items: list[dict[str, Any]] = []
            # 新版结构是 body.illust.data；兼容旧的 body.illustManga.data
            for key in ("illust", "illustManga"):
                node = body.get(key)
                if isinstance(node, dict) and isinstance(node.get("data"), list):
                    items = node["data"]
                    break
            if not items:
                break
            collected.extend(items)
            if len(items) < 60:  # 最后一页
                break
        return collected, first_body

    async def user_all_pids(self, user_id: int) -> list[int]:
        """画师公开作品的 pid 列表（新→旧）。"""
        url = f"{PIXIV_BASE}/ajax/user/{user_id}/profile/all?lang=zh"
        data = await self._get_json(url)
        if not data or data.get("error"):
            return []
        body = data.get("body") or {}
        pids: list[int] = []
        for key in ("illusts", "manga"):
            node = body.get(key)
            if isinstance(node, dict):
                for pid in node.keys():
                    try:
                        pids.append(int(pid))
                    except (TypeError, ValueError):
                        continue
        return sorted(pids, reverse=True)

    async def user_works(
        self, user_id: int, pids: list[int], is_first_page: bool = True
    ) -> dict[str, Any]:
        """批量取画师作品详情（body.works，键是 pid）。一次最多传 48 个比较稳。

        调用方会一次给到 user_max_scan*3（默认 180）个，所以这里按 48 个一批切开，
        别把接口的稳定上限撑爆。注意：is_first_page 必须是 1/0，
        传 true/false 会被 Pixiv 打回 400。
        """
        if not pids:
            return {}
        out: dict[str, Any] = {}
        for i in range(0, len(pids), 48):
            batch = pids[i:i + 48]
            ids_q = "&".join(f"ids%5B%5D={p}" for p in batch)
            url = (
                f"{PIXIV_BASE}/ajax/user/{user_id}/profile/illusts"
                f"?{ids_q}&work_category=illustManga"
                f"&is_first_page={'1' if is_first_page else '0'}&lang=zh"
            )
            data = await self._get_json(url)
            if not data or data.get("error"):
                continue
            out.update(((data.get("body") or {}).get("works") or {}))
        return out

    async def work_detail_with_status(
        self,
        pid: int,
        use_cache: bool = True,
        purpose: str = "quality",
        now: float | None = None,
    ) -> tuple[dict[str, Any], str]:
        """获取作品详情并附带状态：ok / deleted / private / auth / transient。"""
        if use_cache:
            hit = work_cache_get(pid, purpose=purpose, now=now)
            if hit:
                self._set_last_error("ok")
                return hit, "ok"
        url = f"{PIXIV_BASE}/ajax/illust/{pid}?lang=zh"
        data, status = await self._get_json_status(url)
        if status != "ok":
            return {}, status
        if not data or data.get("error"):
            self._set_last_error("transient", http_status=200, message="empty body")
            return {}, "transient"
        detail = data.get("body") or {}
        if not isinstance(detail, dict) or not detail:
            self._set_last_error("transient", http_status=200, message="empty body")
            return {}, "transient"
        if use_cache:
            work_cache_put(pid, detail)
        return detail, "ok"

    async def work_detail(
        self,
        pid: int,
        use_cache: bool = True,
        purpose: str = "quality",
        now: float | None = None,
    ) -> dict[str, Any]:
        """作品详情。bookmarkCount / viewCount 只有这里才有。

        use_cache=True 时先查 work_cache：
          purpose="quality" 按发布时长分级 TTL（判定要新鲜）；
          purpose="meta"    只要缓存里有就命中（标题/画师/原图地址不随时间变）。
        """
        detail, _status = await self.work_detail_with_status(
            pid, use_cache=use_cache, purpose=purpose, now=now
        )
        return detail

    async def user_name(self, user_id: int) -> str:
        url = f"{PIXIV_BASE}/ajax/user/{user_id}?lang=zh"
        data = await self._get_json(url)
        if not data or data.get("error"):
            return ""
        return (data.get("body") or {}).get("name") or ""

    async def ugoira_meta(self, pid: int) -> dict[str, Any]:
        """动图元数据。返回 {originalSrc, frames:[{file,delay}]}，非动图返回空 dict。"""
        url = f"{PIXIV_BASE}/ajax/illust/{pid}/ugoira_meta?lang=zh"
        data = await self._get_json(url)
        if not data or data.get("error"):
            return {}
        body = data.get("body") or {}
        return body if isinstance(body, dict) else {}

    def account_uid(self) -> str:
        """从 PHPSESSID 里取账号 uid（形如 `12345678_xxxx` 的前段）。"""
        import re as _re

        m = _re.search(r"PHPSESSID=(\d+)_", self.cookie)
        return m.group(1) if m else ""

    async def bookmark_works(self, limit: int = 48) -> list[dict[str, Any]]:
        """拉自己收藏夹里的作品（#图 的「随机收藏」用）。

        注意：这个账号收藏可能很少，调用方要自己判断空列表。
        """
        uid = self.account_uid()
        if not uid:
            return []
        url = (
            f"{PIXIV_BASE}/ajax/user/{uid}/illusts/bookmarks"
            f"?tag=&offset=0&limit={limit}&rest=show&lang=zh"
        )
        data = await self._get_json(url)
        if not data or data.get("error"):
            return []
        works = (data.get("body") or {}).get("works") or []
        return [w for w in works if isinstance(w, dict)]

    async def follow_users(self, limit: int = 24, max_pages: int = 20) -> list[dict[str, Any]]:
        """拉 Cookie 账号关注的画师列表（#同步画师 用）。

        Cookie 里 PHPSESSID 形如 `12345678_xxxx`，前段就是账号 uid。
        接口：/ajax/user/{uid}/following?offset=&limit=（0 起偏移）。
        """
        import re as _re
        from urllib.parse import quote  # noqa: F401  (保持与其他方法一致)

        m = _re.search(r"PHPSESSID=(\d+)_", self.cookie)
        if not m:
            return []
        uid = m.group(1)

        out: list[dict[str, Any]] = []
        seen_ids: set[int] = set()
        for page in range(max_pages):
            offset = page * limit
            url = (
                f"{PIXIV_BASE}/ajax/user/{uid}/following"
                f"?offset={offset}&limit={limit}&rest=show&tag=&lang=zh"
            )
            data = await self._get_json(url)
            if not data or data.get("error"):
                break
            body = data.get("body") or {}
            users = body.get("users") or []
            if not users:
                break
            for u in users:
                try:
                    u_id = int(u.get("userId") or 0)
                except (TypeError, ValueError):
                    continue
                if u_id <= 0 or u_id in seen_ids:
                    continue
                seen_ids.add(u_id)
                out.append({
                    "user_id": u_id,
                    "user_name": u.get("userName") or "",
                })
            total = int(body.get("total") or 0)
            if total and len(out) >= total:
                break
            if len(users) < limit:
                break
        return out


# --------------------------------------------------------------------------
# 图片规格
# --------------------------------------------------------------------------
IMG_SIZE_OPTIONS = ("thumb", "small", "regular", "original")


def _work_path(original_url: str) -> tuple[str, str]:
    """把 https://i.pximg.net/img-original/img/2026/12/05/19/47/55/152872872_p0.png
    拆成 (host, 'img/2026/12/05/19/47/55/152872872_p0')。

    pximg 的规则：原始图在 img-original 下、文件名带扩展名；
    各种规格图在 img-master 下、文件名统一用 _master1200.jpg。
    """
    from urllib.parse import urlparse

    p = urlparse(original_url)
    host = f"{p.scheme}://{p.netloc}"
    # 去掉 /img-original/ 前缀
    path = p.path
    for prefix in ("/img-original/", "/img-master/"):
        if path.startswith(prefix):
            path = path[len(prefix):]
            break
    # 去掉扩展名
    if "." in path.rsplit("/", 1)[-1]:
        path = path.rsplit(".", 1)[0]
    return host, path


def resize_img_url(original_url: str, size: str) -> str:
    """按规格改写图片 URL。size: thumb / small / regular / original。"""
    if not original_url:
        return original_url
    size = (size or "regular").lower()
    if size == "original":
        return original_url
    host, path = _work_path(original_url)
    if size == "thumb":
        return f"{host}/c/240x240/img-master/{path}_master1200.jpg"
    if size == "small":
        return f"{host}/c/540x540_70/img-master/{path}_master1200.jpg"
    return f"{host}/img-master/{path}_master1200.jpg"


def page_image_urls(original: str, page_count: int, img_size: str,
                    max_pages: int = 100) -> list[str]:
    """一个作品所有页的图片地址（p0..pN-1），按规格缩放。

    以前队列里只存 p0 一个地址，发送端「最多发几张」再大也只有一张可发。
    """
    if not original:
        return []
    public = to_public_url(original)
    n = max(1, min(int(page_count or 1), max_pages))
    out: list[str] = []
    for i in range(n):
        page = re.sub(r"_p\d+(\.\w+)$", f"_p{i}\\1", public)
        out.append(resize_img_url(page, img_size))
    return out


# 图片一律走官方图床 i.pximg.net。
# 它确实校验 Referer，但下载时带上 pixiv 的 Referer 就能正常返回，
# 不需要（也不应该）依赖 i.pixiv.re 这类第三方反代。
# 下载统一走 config 里的 proxy，等于「挂梯子拿官方图」。
IMG_HOST = "https://i.pximg.net"
IMG_REFERER = "https://www.pixiv.net/"


def to_public_url(url: str) -> str:
    """规整图片 URL。

    历史数据里可能有反代域名或别的 host，统一改回官方 i.pximg.net。
    队列里存官方地址，发送端下载时带 Referer + 代理。
    """
    if not url:
        return url
    for alt in ("https://i.pixiv.re", "https://i.pixiv.cat", "https://i.pixiv.nl"):
        url = url.replace(alt, IMG_HOST)
    return url


# --------------------------------------------------------------------------
# 质量判定
# --------------------------------------------------------------------------
def normalize_tags(raw: Any) -> list[str]:
    """tags 在搜索接口里是字符串数组，在详情接口里是 {tag:...} 对象数组。"""
    if not raw:
        return []
    out: list[str] = []
    for t in raw:
        if isinstance(t, str):
            out.append(t)
        elif isinstance(t, dict):
            tag = t.get("tag")
            if tag:
                out.append(str(tag))
    return out


@dataclass
class QualityRule:
    """标签订阅的质量门槛。

    注意 min_bookmark / min_book_per_hour 会被 work_target 放大：
      普通作品 ×GeneralTarget(1.0) / AI ×AITarget(0.5) / R18 ×R18Target(1.5)
    """

    min_bookmark: int = 200
    min_book_per_hour: int = 50
    min_book_rate: float = 0.20
    general_target: float = 1.0
    ai_target: float = 0.5
    r18_target: float = 1.5
    # 发布不足这个小时数的作品不参与判定（收藏数尚在爬升，判了也是误杀）
    min_age_hours: float = 1.0
    # 保质期：超过这个秒数的旧作品不再推送。
    # 标签和画师要分开：标签 24h、画师 12h，画师更短。
    tag_shelf_life: int = 86400
    user_shelf_life: int = 43200
    # 画师扫描每次最多看几个作品
    user_max_scan: int = 10
    max_scan: int = 200
    # 标签 / 画师各自一个扫描间隔（老的 scan_interval 作为两边的兜底）
    tag_scan_interval: int = 21600
    user_scan_interval: int = 21600
    scan_interval: int = 21600
    # 排除 AI 作品
    exclude_ai: bool = True
    # 画师订阅是否也排 AI：独立开关，默认不排
    exclude_ai_user: bool = False
    # 推送图片规格：thumb / small / regular / original
    img_size: str = "regular"


def is_ai_work(detail: dict[str, Any], tags: list[str]) -> bool:
    """aiType>1 即 AI，否则再看标签兜底。"""
    if int(detail.get("aiType") or 0) > 1:
        return True
    lowered = {t.lower() for t in tags}
    ai_markers = {"ai", "ai生成", "aiイラスト", "ai-art", "aiart", "novelai", "stablediffusion"}
    return bool(lowered & ai_markers)


def work_target(is_ai: bool, is_r18: bool, rule: QualityRule) -> float:
    if is_ai:
        return rule.ai_target
    if is_r18:
        return rule.r18_target
    return rule.general_target


def check_tag_work(
    info: WorkInfo, rule: QualityRule, ban_tags: set[str] | None = None
) -> tuple[bool, str]:
    """返回 (是否通过, 原因)。"""
    # AI 排除放最前面：AI 图无论如何都不推
    if rule.exclude_ai and info.is_ai:
        return False, "AI 作品已排除"

    target = work_target(info.is_ai, info.is_r18, rule)

    if ban_tags:
        hit = {t.lower() for t in info.tags} & {t.lower() for t in ban_tags}
        if hit:
            return False, f"命中屏蔽标签 {sorted(hit)}"

    # createDate 形如 2026-12-05T19:47:55+09:00
    try:
        created = datetime.fromisoformat(info.create_date)
        now = datetime.now(timezone.utc)
        age_seconds = (now - created.astimezone(timezone.utc)).total_seconds()
        hours = age_seconds / 3600
    except (ValueError, TypeError):
        age_seconds, hours = 3600.0, 1.0

    # 保质期：太旧的作品不再推
    if rule.tag_shelf_life > 0 and age_seconds > rule.tag_shelf_life:
        return False, f"超出保质期 {rule.tag_shelf_life}s"

    if hours < rule.min_age_hours:
        return False, f"发布 {hours:.1f}h < {rule.min_age_hours}h，收藏未稳定"

    # 收藏数按小时折算时用整小时，且至少按 1 小时算
    hours_int = max(1, int(hours))

    min_book = rule.min_bookmark * target
    need_by_hour = hours_int * rule.min_book_per_hour * target
    rate = info.bookmark_count / info.view_count if info.view_count else 0.0
    need_rate = rule.min_book_rate * target

    if info.bookmark_count < min_book:
        return False, f"收藏 {info.bookmark_count} < {min_book:.0f}"
    if info.bookmark_count < need_by_hour:
        return False, f"收藏 {info.bookmark_count} < 每小时门槛 {need_by_hour:.0f}"
    if rate < need_rate:
        return False, f"收藏率 {rate:.3f} < {need_rate:.3f}"
    return True, "通过"


# --------------------------------------------------------------------------
# 扫描逻辑
# --------------------------------------------------------------------------
async def scan_user(
    client: PixivClient,
    conn: sqlite3.Connection,
    sub_row: sqlite3.Row,
    rule: QualityRule | None = None,
) -> int:
    """扫描单个画师。画师推送不做收藏数门槛。

    但有三个硬限制，缺了就会把画师的历史作品全当成新作推出去：
      1. 按发布时间降序，每次最多看 user_max_scan 个
      2. 遇到超出保质期的作品直接停（降序排列，后面的只会更旧）
      3. 已经推过的跳过（seen 表）
    """
    if rule is None:
        rule = QualityRule()
    user_id = int(sub_row["code"])
    pids = await client.user_all_pids(user_id)
    if not pids:
        print(f"  画师 {user_id} 没有取到作品列表")
        return 0

    # seen 按目标独立：不同订阅目标各自判定「见过」，互不影响
    seen = {
        r["pid"]
        for r in conn.execute(
            "SELECT pid FROM seen WHERE target_id=?", (sub_row["target_id"],)
        ).fetchall()
    }

    # 只取没见过的那批，按 id 从大到小（pixiv 的 pid 越大越新）
    fresh = sorted((p for p in pids if p not in seen), reverse=True)
    if not fresh:
        print(f"  画师 {user_id}: 无新作品（共 {len(pids)} 个）")
        return 0

    # 先批量拉详情，才能按真实发布时间排序（pid 顺序近似但不等于时间）
    cap = max(1, rule.user_max_scan)
    works = await client.user_works(user_id, fresh[: max(cap * 3, 12)])
    if not works:
        print(f"  画师 {user_id}: 取不到作品详情")
        return 0

    def created_of(w: dict[str, Any]) -> str:
        return str(w.get("createDate") or "")

    # 按发布时间降序（ISO 时间串直接比大小即可）
    ordered = sorted(works.values(), key=created_of, reverse=True)

    now = int(time.time())
    added = 0
    checked = 0
    name = ""
    for w in ordered:
        if checked >= cap:
            break
        try:
            pid = int(w.get("id") or 0)
        except (TypeError, ValueError):
            continue
        if pid <= 0:
            continue

        # ---- 保质期：太旧的直接停（降序排列，后面只会更旧）----
        if rule.user_shelf_life > 0:
            try:
                created = datetime.fromisoformat(created_of(w))
                age = (datetime.now(timezone.utc) - created.astimezone(timezone.utc)).total_seconds()
            except (ValueError, TypeError):
                age = 0.0
            if age > rule.user_shelf_life:
                print(
                    f"  画师 {user_id}: 后续作品超出保质期"
                    f"（{age / 3600:.1f}h > {rule.user_shelf_life / 3600:.0f}h），停止本次扫描"
                )
                break

        checked += 1
        if not name:
            name = w.get("userName") or ""
        tags = normalize_tags(w.get("tags"))
        page_count = int(w.get("pageCount") or 1)
        images: list[str] = []
        original = (w.get("urls") or {}).get("original")
        detail: dict[str, Any] | None = None
        if not original:
            # profile/illusts 的 urls 是 null，必须再查一次详情才有图片地址
            detail = await client.work_detail(pid)
            if detail:
                original = (detail.get("urls") or {}).get("original")
                page_count = int(detail.get("pageCount") or page_count)
                if not tags:
                    tags = normalize_tags((detail.get("tags") or {}).get("tags"))

        # 画师订阅的「排除 AI」是独立开关，默认关（标签那边是 exclude_ai）；
        # 无论是否排除，落库 pending.is_ai 都统一走 is_ai_work（含标签兜底），
        # 与 scan_tag 口径一致。
        work_is_ai = is_ai_work(detail or w, tags)
        if rule.exclude_ai_user and work_is_ai:
            print(f"    pid {pid} 是 AI 作品，按「画师排除 AI」跳过")
            _mark_seen_short(pid, now, "user", str(user_id), sub_row["target_id"])
            continue

        if original:
            images = page_image_urls(original, page_count, rule.img_size)

        xr_val = (detail or w).get("xRestrict")
        if xr_val is None:
            xr_val = w.get("xRestrict")
        with db_connect() as wconn:
            wconn.execute(
                """INSERT OR IGNORE INTO pending
                (pid, sub_id, target_id, kind, code, url, title, user_id, user_name,
                 illust_type, page_count, is_r18, is_ai,
                 bookmark_count, like_count, view_count, tags, images, created_at)
                VALUES(?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)""",
                (
                    pid,
                    sub_row["id"],
                    sub_row["target_id"],
                    "user",
                    str(user_id),
                    f"{PIXIV_BASE}/artworks/{pid}",
                    w.get("title") or "",
                    user_id,
                    w.get("userName") or name,
                    int(w.get("illustType") or 0),
                    page_count,
                    1 if (xr_val or 0) >= 1 else 0,
                    1 if work_is_ai else 0,
                    int(w.get("bookmarkCount") or 0),
                    int(w.get("likeCount") or 0),
                    int(w.get("viewCount") or 0),
                    json.dumps(tags, ensure_ascii=False),
                    json.dumps(images, ensure_ascii=False),
                    now,
                ),
            )
            wconn.execute(
                "INSERT OR IGNORE INTO seen(pid, target_id, first_seen, kind, code) "
                "VALUES(?,?,?,?,?)",
                (pid, sub_row["target_id"], now, "user", str(user_id)),
            )
            wconn.commit()
        added += 1

    if name and not sub_row["name"]:
        with db_connect() as wconn:
            wconn.execute("UPDATE sub SET name=? WHERE id=?", (name, sub_row["id"]))
            wconn.commit()
    print(f"  画师 {user_id}({name or '?'}): 新增 {added} 个")
    return added


async def scan_tag(
    client: PixivClient,
    conn: sqlite3.Connection,
    sub_row: sqlite3.Row,
    rule: QualityRule,
    ban_tags: set[str] | None = None,
    on_batch=None,
) -> int:
    """扫描单个标签。必须过质量门槛才入队。

    流程：
      1. 按时间倒序拉足够多的候选（200 个的量级）
      2. 过滤掉已见过的 pid
      3. 逐个查详情拿 bookmark/view（列表接口不返回这两个字段）
      4. 过质量门槛才入队

    性能提示：每个候选都要一次详情请求，这是原有架构的固有成本。
    所以先按「已见过」筛掉绝大部分，只对新鲜候选查详情。

    并发提示：本函数会跑几分钟。传入 on_batch(conn) 回调的话，
    每攒够一批就回调一次让调用方短事务提交，避免长时间占着写锁。
    """
    tag = sub_row["code"]
    # 中文标签常见「作品量只有日文的几十分之一」：先按完全一致搜一次，
    # 结果偏少再从 tagTranslation 反查日文标签补搜一次。
    all_items, body = await client.search_tag_body(
        tag, mode="all", max_pages=5, s_mode="s_tag_full"
    )
    if not all_items:
        all_items, body = await client.search_tag_body(tag, mode="all", max_pages=5)
    # 拿 Pixiv 返回的总作品数（body.illust.total）判断是否偏少，
    # 不能拿 len(all_items)（最多 5 页=300 条，永远小于 1000）
    first_total = search_total_from_body(body, len(all_items))
    extra_tags = tags_to_search(tag, first_total, body)[1:]
    for ja in extra_tags:
        more, _ = await client.search_tag_body(
            ja, mode="all", max_pages=3, s_mode="s_tag_full"
        )
        if not more:
            more, _ = await client.search_tag_body(ja, mode="all", max_pages=3)
        print(f"  标签 [{tag}]: 结果偏少（共 {first_total} 件），补搜日文「{ja}」{len(more)} 条")
        all_items.extend(more)

    r18_items, _ = await client.search_tag_body(
        tag, mode="r18", max_pages=2, s_mode="s_tag_full"
    )
    if not r18_items:
        r18_items = await client.search_tag(tag, mode="r18", max_pages=2)
    for ja in extra_tags:
        r18_more, _ = await client.search_tag_body(
            ja, mode="r18", max_pages=1, s_mode="s_tag_full"
        )
        if not r18_more:
            r18_more = await client.search_tag(ja, mode="r18", max_pages=1)
        r18_items.extend(r18_more)
    candidates = all_items + r18_items
    if not candidates:
        print(f"  标签 [{tag}]: 搜索无结果")
        return 0

    seen = {
        r["pid"]
        for r in conn.execute(
            "SELECT pid FROM seen WHERE target_id=?", (sub_row["target_id"],)
        ).fetchall()
    }
    fresh: list[dict[str, Any]] = []
    dup: set[int] = set()
    for it in candidates:
        try:
            pid = int(it.get("id") or 0)
        except (TypeError, ValueError):
            continue
        if pid <= 0 or pid in seen or pid in dup:
            continue
        dup.add(pid)
        fresh.append(it)

    if not fresh:
        print(f"  标签 [{tag}]: 无新作品（候选 {len(candidates)}）")
        return 0

    print(f"  标签 [{tag}]: 候选 {len(candidates)}，新鲜 {len(fresh)}，逐个验质...")

    now = int(time.time())
    added = 0
    passed = 0
    checked = 0
    for it in fresh:
        pid = int(it.get("id"))
        if checked >= 60:  # 单轮最多检查 60 个，防止一个标签吃光时间预算
            break
        checked += 1

        # 质量门槛要看 bookmark/view，只能再查详情
        detail = await client.work_detail(pid)
        if not detail:
            # 详情拿不到分不清「作品没了」还是「被限流/网络抖动」，直接标 seen
            # 会把一批新鲜候选永久判死。先记一次失败，连续两次才认定没这个作品。
            fails = _DETAIL_FAILS.get(pid, 0) + 1
            if fails >= 2:
                _DETAIL_FAILS.pop(pid, None)
                _mark_seen_short(pid, now, "tag", tag, sub_row["target_id"])
            else:
                _DETAIL_FAILS[pid] = fails
                print(f"    pid {pid} 详情没取到，留到下一轮再试")
            if len(_DETAIL_FAILS) > 5000:
                _DETAIL_FAILS.clear()
            continue
        _DETAIL_FAILS.pop(pid, None)

        info = WorkInfo(
            pid=pid,
            user_id=int(detail.get("userId") or 0),
            user_name=detail.get("userName") or "",
            title=detail.get("title") or "",
            illust_type=int(detail.get("illustType") or 0),
            page_count=int(detail.get("pageCount") or 1),
            is_r18=(detail.get("xRestrict") or 0) >= 1,
            is_ai=is_ai_work(detail, normalize_tags((detail.get("tags") or {}).get("tags"))),
            tags=normalize_tags((detail.get("tags") or {}).get("tags")),
            bookmark_count=int(detail.get("bookmarkCount") or 0),
            view_count=int(detail.get("viewCount") or 0),
            like_count=int(detail.get("likeCount") or 0),
            create_date=detail.get("createDate") or "",
        )
        urls = detail.get("urls") or {}
        original = urls.get("original")
        if original:
            info.images = page_image_urls(
                original, int(detail.get("pageCount") or 1), rule.img_size)

        ok, reason = check_tag_work(info, rule, ban_tags)
        if not ok:
            print(f"    pid {pid} 不合格：{reason}")
            _mark_seen_short(pid, now, "tag", tag, sub_row["target_id"])
            continue

        passed += 1
        # 同样用短连接写：入队 + seen 一起提交，不挂在扫描的长事务上
        with db_connect() as wconn:
            wconn.execute(
                """INSERT OR IGNORE INTO pending
                (pid, sub_id, target_id, kind, code, url, title, user_id, user_name,
                 illust_type, page_count, is_r18, is_ai,
                 bookmark_count, like_count, view_count, tags, images, created_at)
                VALUES(?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)""",
                (
                    pid,
                    sub_row["id"],
                    sub_row["target_id"],
                    "tag",
                    tag,
                    info.url,
                    info.title,
                    info.user_id,
                    info.user_name,
                    info.illust_type,
                    info.page_count,
                    1 if info.is_r18 else 0,
                    1 if info.is_ai else 0,
                    info.bookmark_count,
                    info.like_count,
                    info.view_count,
                    json.dumps(info.tags, ensure_ascii=False),
                    json.dumps(info.images, ensure_ascii=False),
                    now,
                ),
            )
            wconn.execute(
                "INSERT OR IGNORE INTO seen(pid, target_id, first_seen, kind, code) "
                "VALUES(?,?,?,?,?)",
                (pid, sub_row["target_id"], now, "tag", tag),
            )
            wconn.commit()
        added += 1

    print(f"  标签 [{tag}]: 候选 {len(fresh)}，合格 {passed}，入队 {added}")
    return added


def _mark_seen_short(
    pid: int, now: int, kind: str, code: str, target_id: int = 0
) -> None:
    """用独立短连接写 seen 并立刻提交。

    标签扫描一轮要几分钟，如果这些写入挂在同一个事务里，
    整个库会被写锁占住，WebUI 的删除/保存全部卡死。
    """
    with db_connect() as conn:
        conn.execute(
            "INSERT OR IGNORE INTO seen(pid, target_id, first_seen, kind, code) "
            "VALUES(?,?,?,?,?)",
            (pid, target_id, now, kind, code),
        )
        conn.commit()


def load_ban_tags() -> set[str]:
    """读屏蔽标签表。命中这些标签的作品不推送。"""
    with db_connect() as conn:
        conn.row_factory = sqlite3.Row
        try:
            return {str(r["tag"]).lower() for r in conn.execute("SELECT tag FROM ban_tag")}
        except sqlite3.OperationalError:
            return set()


def build_rule(cfg: dict[str, Any]) -> QualityRule:
    """从 config.json 的 quality 段读门槛，缺省用 QualityRule 的默认值。"""
    q = cfg.get("quality") or {}
    return QualityRule(
        min_bookmark=int(q.get("min_bookmark", 200)),
        min_book_per_hour=int(q.get("min_book_per_hour", 50)),
        min_book_rate=float(q.get("min_book_rate", 0.20)),
        general_target=float(q.get("general_target", 1.0)),
        ai_target=float(q.get("ai_target", 0.5)),
        r18_target=float(q.get("r18_target", 1.5)),
        min_age_hours=float(q.get("min_age_hours", 1.0)),
        tag_shelf_life=int(q.get("tag_shelf_life", q.get("shelf_life", 86400))),
        user_shelf_life=int(q.get("user_shelf_life", 43200)),
        user_max_scan=int(q.get("user_max_scan", 10)),
        max_scan=int(q.get("max_scan", 200)),
        scan_interval=int(q.get("scan_interval", 21600)),
        tag_scan_interval=int(q.get("tag_scan_interval", q.get("scan_interval", 21600))),
        user_scan_interval=int(q.get("user_scan_interval", q.get("scan_interval", 21600))),
        exclude_ai=bool(q.get("exclude_ai", True)),
        exclude_ai_user=bool(q.get("exclude_ai_user", False)),
        img_size=str(q.get("img_size", "regular")),
    )


async def run_scan() -> int:
    cfg = load_config()
    db_init()
    rule = build_rule(cfg)

    with db_connect() as conn:
        # 只扫「启用的订阅」且「其所属目标也启用」的
        subs = conn.execute(
            "SELECT s.* FROM sub s "
            "LEFT JOIN target t ON t.id = s.target_id "
            "WHERE s.enabled=1 AND (t.id IS NULL OR t.enabled=1)"
        ).fetchall()
        if not subs:
            print("没有任何启用的订阅（检查 target 总开关）。")
            return 1

        print(f"开始扫描 {len(subs)} 条订阅（{datetime.now():%Y-%m-%d %H:%M:%S}）")
        total = 0
        ban_tags = load_ban_tags()
        if ban_tags:
            print(f"生效中的屏蔽标签 {len(ban_tags)} 个：{'、'.join(sorted(ban_tags))}")
        async with PixivClient(cfg) as client:
            for row in subs:
                print(f"[{row['kind']}] {row['code']}")
                try:
                    if row["kind"] == "user":
                        total += await scan_user(client, conn, row, rule)
                    elif row["kind"] == "tag":
                        total += await scan_tag(client, conn, row, rule, ban_tags)
                except Exception as e:  # noqa: BLE001
                    print(f"  扫描异常 {type(e).__name__}: {e}")
                await asyncio.sleep(BASE_DELAY + random.uniform(0, RANDOM_DELAY))

        print(f"扫描完成，本轮入队 {total} 个作品")
        return 0


# --------------------------------------------------------------------------
# 命令行
# --------------------------------------------------------------------------
def cmd_list() -> None:
    db_init()
    with db_connect() as conn:
        rows = conn.execute(
            "SELECT * FROM pending WHERE sent=0 AND skipped=0 "
            "ORDER BY id DESC LIMIT 30"
        ).fetchall()
        if not rows:
            print("队列为空")
            return
        for r in rows:
            flag = "R18" if r["is_r18"] else "   "
            ai = "AI" if r["is_ai"] else "  "
            print(
                f"#{r['id']:<5} pid={r['pid']:<12} [{r['kind']}:{r['code']}] "
                f"{flag} {ai} {r['user_name']} - {r['title'][:30]}"
            )


def cmd_stats() -> None:
    db_init()
    with db_connect() as conn:
        for label, sql in (
            ("订阅数", "SELECT COUNT(*) FROM sub WHERE enabled=1"),
            ("已见作品", "SELECT COUNT(*) FROM seen"),
            ("待发送", "SELECT COUNT(*) FROM pending WHERE sent=0 AND skipped=0"),
            ("已发送", "SELECT COUNT(*) FROM pending WHERE sent=1"),
        ):
            n = conn.execute(sql).fetchone()[0]
            print(f"{label:8} {n}")


def cmd_add(kind: str, code: str) -> None:
    db_init()
    with db_connect() as conn:
        try:
            conn.execute(
                "INSERT INTO sub(kind, code, created_at) VALUES(?,?,?)",
                (kind, code, int(time.time())),
            )
            conn.commit()
            print(f"已添加订阅 {kind}:{code}")
        except sqlite3.IntegrityError:
            print(f"订阅 {kind}:{code} 已存在")


def cmd_sub() -> None:
    db_init()
    with db_connect() as conn:
        rows = conn.execute("SELECT * FROM sub ORDER BY kind, code").fetchall()
        if not rows:
            print("还没有订阅")
            return
        for r in rows:
            state = "启用" if r["enabled"] else "停用"
            print(f"#{r['id']:<4} [{r['kind']}] {r['code']:<14} {r['name']}  {state}")


def cmd_rm(sub_id: int) -> None:
    db_init()
    with db_connect() as conn:
        conn.execute("DELETE FROM sub WHERE id=?", (sub_id,))
        conn.commit()
        print(f"已删除订阅 #{sub_id}")


def main() -> int:
    if len(sys.argv) < 2:
        print(__doc__)
        return 1
    cmd = sys.argv[1]
    if cmd == "scan":
        return asyncio.run(run_scan())
    if cmd == "list":
        cmd_list()
        return 0
    if cmd == "stats":
        cmd_stats()
        return 0
    if cmd == "sub":
        cmd_sub()
        return 0
    if cmd == "add-user" and len(sys.argv) >= 3:
        cmd_add("user", sys.argv[2])
        return 0
    if cmd == "add-tag" and len(sys.argv) >= 3:
        cmd_add("tag", sys.argv[2])
        return 0
    if cmd == "rm" and len(sys.argv) >= 3:
        cmd_rm(int(sys.argv[2]))
        return 0
    print(__doc__)
    return 1


if __name__ == "__main__":
    sys.exit(main())
