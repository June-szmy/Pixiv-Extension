# 离线版 Pixiv 浏览与绝版自管理专项测试（含 3,200+ 作品性能验收）
# 用法：.venv\Scripts\python.exe tests\test_offline_pixiv.py
from __future__ import annotations

import asyncio
import json
import sqlite3
import sys
import tempfile
import time
from pathlib import Path

from aiohttp import web
from aiohttp.test_utils import TestClient, TestServer
from PIL import Image

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))

import piext_library as lib  # noqa: E402
import piext_migrate as mg  # noqa: E402
import piext_offline as offline  # noqa: E402
import piext_web as webmod  # noqa: E402
import pixiv_watch as pw  # noqa: E402

FAILS: list[str] = []


def check(name: str, cond: bool, extra: str = "") -> None:
    print(("ok   " if cond else "FAIL ") + name + (f"  [{extra}]" if extra else ""))
    if not cond:
        FAILS.append(name)


def _write_png(path: Path, w: int = 32, h: int = 48) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    im = Image.new("RGB", (w, h), (120, 160, 220))
    im.save(path, "PNG")


def _write_gif(path: Path) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    im1 = Image.new("RGB", (24, 24), (200, 100, 100))
    im2 = Image.new("RGB", (24, 24), (100, 200, 100))
    im1.save(path, save_all=True, append_images=[im2], duration=100, loop=0)


# ---------------------------------------------------------------- 1. 旧库增量迁移 + tag 回填 + cache
def test_migration_and_cache() -> None:
    with tempfile.TemporaryDirectory(ignore_cleanup_errors=True) as td:
        dbp = Path(td) / "legacy.db"
        conn = sqlite3.connect(dbp)
        conn.executescript("""
            CREATE TABLE library_artist (
                folder TEXT PRIMARY KEY,
                uid INTEGER,
                name TEXT NOT NULL DEFAULT '',
                name_at INTEGER NOT NULL DEFAULT 0
            );
            CREATE TABLE library_work (
                pid INTEGER PRIMARY KEY,
                folder TEXT NOT NULL,
                uid INTEGER,
                title TEXT NOT NULL DEFAULT '',
                tags TEXT NOT NULL DEFAULT '[]',
                page_count INTEGER NOT NULL DEFAULT 0,
                xrestrict INTEGER,
                ai_type INTEGER,
                illust_type INTEGER NOT NULL DEFAULT 0,
                created_at INTEGER,
                downloaded_at INTEGER NOT NULL,
                enriched_at INTEGER
            );
            CREATE TABLE library_image (
                pid INTEGER NOT NULL,
                page INTEGER NOT NULL,
                file TEXT NOT NULL,
                bytes INTEGER NOT NULL DEFAULT 0,
                size TEXT NOT NULL DEFAULT 'original',
                missing INTEGER NOT NULL DEFAULT 0,
                PRIMARY KEY (pid, page)
            );
        """)
        conn.execute("INSERT INTO library_artist VALUES('6049901', 6049901, '鬼针草', 100)")
        conn.execute(
            "INSERT INTO library_work VALUES(1001, '6049901', 6049901, '旧图', "
            "'[\"白タイツ\", \"白髪\"]', 1, 0, 1, 0, 1700000000, 1700000100, 1700000200)"
        )
        conn.execute("INSERT INTO library_image VALUES(1001, 0, '6049901/1001_p0_original.png', 2048, 'original', 0)")
        conn.commit()
        conn.close()

        old_db = pw.DB_PATH
        pw.DB_PATH = dbp
        try:
            pw.db_init()
            with pw.db_connect() as c2:
                wcols = {r["name"] for r in c2.execute("PRAGMA table_info(library_work)").fetchall()}
                acols = {r["name"] for r in c2.execute("PRAGMA table_info(library_artist)").fetchall()}
                icols = {r["name"] for r in c2.execute("PRAGMA table_info(library_image)").fetchall()}
                trows = [r["tag"] for r in c2.execute("SELECT tag FROM library_tag WHERE pid=1001 ORDER BY tag").fetchall()]
            check("library_work 补齐全部新列",
                  {"description", "bookmark_count", "like_count", "view_count", "source_status", "meta_source"} <= wcols)
            check("library_artist 补齐 status/skip_migrate",
                  {"status", "skip_migrate"} <= acols)
            check("library_image 补齐 width/height", {"width", "height"} <= icols)
            check("旧库 tags 自动回填 library_tag", set(trows) == {"白髪", "白タイツ"}, str(trows))

            check("WORK_CACHE_FIELDS 含 description", "description" in pw.WORK_CACHE_FIELDS)
            pw.work_cache_put(1001, {"title": "x", "description": "A" * 3500, "createDate": "2024-01-01T00:00:00Z"})
            cached = pw.work_cache_get(1001, purpose="meta")
            check("work_cache description 截断至 2000 字符",
                  cached is not None and len(cached.get("description", "")) == 2000)
        finally:
            pw.DB_PATH = old_db


# ---------------------------------------------------------------- 2. 404 状态分类 & 假 Pixiv HTTP 测试
def test_pixiv_status_classification() -> None:
    async def run() -> None:
        async def handle_illust(request: web.Request) -> web.Response:
            pid = request.match_info["pid"]
            if pid == "1":
                return web.json_response({"error": False, "body": {
                    "id": 1, "title": "正常作品", "description": "第一行<br>第二行 <a href=\"/jump.php?https%3A%2F%2Fexample.com%2Fx\">主页</a>",
                    "userId": 100, "userName": "画师A", "pageCount": 1, "illustType": 0,
                    "xRestrict": 0, "aiType": 1, "bookmarkCount": 123, "likeCount": 45, "viewCount": 678,
                    "tags": {"tags": [{"tag": "白タイツ"}]}, "createDate": "2026-01-01T00:00:00+09:00",
                    "urls": {"original": "https://i.pximg.net/img-original/1_p0.png"},
                }})
            if pid == "404":
                return web.json_response({"error": True, "message": "該当作品は削除されたか、存在しない作品IDです。"}, status=404)
            if pid == "4042":
                return web.json_response({"error": True, "message": "この作品は非公開です。"}, status=200)
            if pid == "403":
                return web.Response(text="forbidden", status=403)
            return web.Response(text="server error", status=500)

        app = web.Application()
        app.router.add_get("/ajax/illust/{pid}", handle_illust)

        with tempfile.TemporaryDirectory(ignore_cleanup_errors=True) as td:
            old_db, old_base, old_delay, old_rand = pw.DB_PATH, pw.PIXIV_BASE, pw.BASE_DELAY, pw.RANDOM_DELAY
            pw.DB_PATH = Path(td) / "t.db"
            pw.db_init()
            pw.BASE_DELAY = 0.0
            pw.RANDOM_DELAY = 0.0
            try:
                async with TestServer(app) as srv:
                    pw.PIXIV_BASE = str(srv.make_url("")).rstrip("/")
                    cfg = {"pixivcookie": "PHPSESSID=1_test", "proxy": {"enabled": False}}
                    async with pw.PixivClient(cfg) as client:
                        d1, s1 = await client.work_detail_with_status(1, use_cache=False)
                        d2, s2 = await client.work_detail_with_status(404, use_cache=False)
                        d3, s3 = await client.work_detail_with_status(4042, use_cache=False)
                        d4, s4 = await client.work_detail_with_status(403, use_cache=False)
                        _j5, s5 = await client._get_json_status(f"{pw.PIXIV_BASE}/ajax/illust/500", retries=1)
                    check("正常作品返回 ok", s1 == "ok" and d1.get("title") == "正常作品")
                    check("404 返回 deleted", s2 == "deleted" and not d2)
                    check("非公开 JSON 返回 private", s3 == "private" and not d3)
                    check("403 返回 auth", s4 == "auth" and not d4)
                    check("500 返回 transient", s5 == "transient")
            finally:
                pw.DB_PATH, pw.PIXIV_BASE, pw.BASE_DELAY, pw.RANDOM_DELAY = old_db, old_base, old_delay, old_rand

    asyncio.run(run())


# ---------------------------------------------------------------- 3. 本地抢救 + manual 保护 + 迁移人工兜底
def test_rescue_manual_and_migration() -> None:
    with tempfile.TemporaryDirectory(ignore_cleanup_errors=True) as td:
        root = Path(td) / "archive"
        root.mkdir()
        old_db, old_plan = pw.DB_PATH, mg.PLAN_DIR
        pw.DB_PATH = Path(td) / "t.db"
        mg.PLAN_DIR = Path(td) / "plans"
        pw.db_init()
        try:
            # aphelion 旧目录（含根目录 txt、子目录 txt、带标题图、gif）
            aph = root / "aphelion"
            _write_png(aph / "100981786_p0アンジェリーナ2.jpg", 64, 96)
            _write_png(aph / "125427292OLコスプレ" / "125427292 OLコスプレ.png", 40, 60)
            (aph / "125427292OLコスプレ-简介-links.txt").write_text("根目录下伴生简介\nhttps://example.com", encoding="utf-8")
            _write_png(aph / "127014240-sub" / "127014240_p0-三角木馬+バニーガール.png", 50, 50)
            (aph / "127014240-sub" / "127014240-简介.txt").write_text("子目录伴生简介", encoding="utf-8")
            _write_gif(aph / "112283358九条璃雨.gif.gif")

            # 彻底删号目录（无法识别 uid）
            dead = root / "deleted_artist"
            _write_png(dead / "998877_p0.png", 20, 20)

            sc = lib.scan(root)
            check("scan 扫进 5 篇作品", sc["works"] == 5, str(sc))

            w100 = lib.work_full(100981786, root)
            w125 = lib.work_full(125427292, root)
            w127 = lib.work_full(127014240, root)
            w112 = lib.work_full(112283358, root)
            check("旧带标题多页抽标题", w100["work"]["title"] == "アンジェリーナ2", w100["work"]["title"])
            check("旧单页 + 画师根目录伴生 txt 抢救",
                  w125["work"]["title"] == "OLコスプレ" and "根目录下伴生简介" in w125["work"]["description"],
                  str(w125["work"]["description"]))
            check("子目录伴生 txt 抢救",
                  w127["work"]["title"] == "三角木馬+バニーガール" and w127["work"]["description"] == "子目录伴生简介")
            check("旧 gif 抽标题且识别为动图",
                  w112["work"]["title"] == "九条璃雨" and w112["work"]["illust_type"] == 2)
            check("图片宽高读取成功", w100["images"][0]["width"] == 64 and w100["images"][0]["height"] == 96)

            # 标 998877 为原站已删，验证 missing_meta 自动跳过
            lib.mark_source_status(998877, "deleted", root)
            miss_ids = lib.missing_meta(limit=100, sample_per_folder=1)
            check("deleted 作品被 missing_meta 自动跳过", 998877 not in miss_ids, str(miss_ids))

            # 手工编辑置 manual，后续 update_meta 不覆盖
            edited = lib.edit_work_meta(100981786, {
                "title": "手工锁定标题",
                "description": "手工简介",
                "tags": ["白タイツ", "手工标签"],
                "xrestrict": 1,
                "ai_type": 2,
            })
            check("edit_work_meta 置 meta_source=manual", edited and edited["meta_source"] == "manual")
            lib.update_meta(100981786, {
                "userId": 88888, "userName": "aphelion",
                "title": "远端标题", "description": "远端简介",
                "tags": [{"tag": "远端标签"}], "pageCount": 2,
                "xRestrict": 0, "aiType": 0, "illustType": 0,
                "bookmarkCount": 500, "likeCount": 100, "viewCount": 1000,
            })
            after = lib.work_full(100981786, root)
            check("update_meta 不覆盖 manual 标题/标签/R18/AI，但同步统计与 uid",
                  after["work"]["title"] == "手工锁定标题"
                  and after["work"]["tags"] == ["白タイツ", "手工标签"]
                  and after["work"]["xrestrict"] == 1
                  and after["work"]["ai_type"] == 2
                  and after["work"]["bookmark_count"] == 500
                  and after["work"]["uid"] == 88888)

            # skip_migrate=1 从 unresolved 移到 kept
            lib.update_artist_meta("deleted_artist", status="deleted", skip_migrate=True)
            plan = mg.make_plan(root, overrides={"aphelion": 88888})
            check("skip_migrate=1 归入 kept 且不再报 unresolved",
                  len(plan["kept"]) == 1 and plan["kept"][0]["from"] == "deleted_artist"
                  and len(plan["unresolved"]) == 0,
                  str(plan["summary"]))
            check("overrides 人工指定 uid 生效",
                  any(x["from"] == "aphelion" and x["target"] == "88888" and x["source"] == "manual" for x in plan["items"]))

            res = mg.run_plan(root, plan, dry_run=False)
            check("带 overrides 迁移完成", res["moved"] == 6 and (root / "88888").is_dir(), str(res))
        finally:
            pw.DB_PATH, mg.PLAN_DIR = old_db, old_plan


# ---------------------------------------------------------------- 4. HTTP 全接口与鉴权 + 3,200 作品性能验收
def test_http_and_perf() -> None:
    async def run() -> None:
        with tempfile.TemporaryDirectory(ignore_cleanup_errors=True) as td:
            root = Path(td) / "archive"
            root.mkdir()
            old_db, old_read_cfg, old_plan = pw.DB_PATH, webmod.read_config, mg.PLAN_DIR
            pw.DB_PATH = Path(td) / "perf.db"
            mg.PLAN_DIR = Path(td) / "plans"
            pw.db_init()
            webmod.read_config = lambda: {"pathHome": str(root), "web_password": "testpwd", "pixivcookie": "", "proxy": {"enabled": False}}

            try:
                # 造 3 篇不同属性的作品（含 R18 / ai_type=1人类 / ai_type=2 AI / 动图 / 缺页 / deleted）
                _write_png(root / "101" / "1001_p0_original.png", 100, 120)
                _write_png(root / "101" / "1001_p1_original.png", 100, 120)
                _write_png(root / "101" / "1002_p0_original.png", 80, 90)
                _write_gif(root / "101" / "1003.gif")
                _write_png(root / "old_dir" / "2001_p0.png", 50, 50)

                lib.record_work(root, {
                    "userId": 101, "userName": "画师一", "title": "双页白丝",
                    "description": "简介A", "tags": [{"tag": "白タイツ"}, {"tag": "オリジナル"}],
                    "pageCount": 3, "xRestrict": 0, "aiType": 1, "illustType": 0,
                    "bookmarkCount": 900, "likeCount": 80, "viewCount": 2000,
                    "createDate": "2026-05-01T00:00:00+09:00",
                }, [str(root / "101" / "1001_p0_original.png"), str(root / "101" / "1001_p1_original.png")], pid=1001)
                lib.record_work(root, {
                    "userId": 101, "userName": "画师一", "title": "R18 AI 图",
                    "description": "简介B", "tags": [{"tag": "白タイツ"}, {"tag": "AI"}],
                    "pageCount": 1, "xRestrict": 1, "aiType": 2, "illustType": 0,
                    "bookmarkCount": 300, "createDate": "2026-06-01T00:00:00+09:00",
                }, [str(root / "101" / "1002_p0_original.png")], pid=1002)
                lib.record_work(root, {
                    "userId": 101, "userName": "画师一", "title": "动图作品",
                    "description": "", "tags": [{"tag": "うごイラ"}],
                    "pageCount": 1, "xRestrict": 0, "aiType": 1, "illustType": 2,
                    "bookmarkCount": 600, "createDate": "2026-07-01T00:00:00+09:00",
                }, [str(root / "101" / "1003.gif")], pid=1003)
                lib.scan(root)
                lib.mark_source_status(2001, "deleted", root)

                app = webmod.build_app()
                async with TestClient(TestServer(app)) as client:
                    # 鉴权校验
                    r_unauth = await client.get("/api/library/feed")
                    check("未登录 /api/library/feed 返回 401", r_unauth.status == 401)
                    r_off = await client.get("/offline")
                    check("/offline 200", r_off.status == 200)
                    r_js = await client.get("/static/offline.js")
                    check("/static/offline.js 200", r_js.status == 200)
                    r_trav = await client.get("/static/%2e%2e/config.json")
                    check("静态目录路径穿越被拒绝", r_trav.status in (400, 401, 403, 404), str(r_trav.status))
                    from aiohttp.test_utils import make_mocked_request
                    r_direct = await offline.h_static(make_mocked_request("GET", "/static/x", match_info={"name": "../config.json"}))
                    check("h_static _safe_under 拦截 ../config.json", r_direct.status == 404, str(r_direct.status))

                    # 登录
                    r_login = await client.post("/api/login", json={"password": "testpwd"})
                    check("测试登录 200", r_login.status == 200)

                    # feed 各种筛选
                    f_all = await (await client.get("/api/library/feed")).json()
                    check("feed 全量 4 条", f_all["total"] == 4, str(f_all["total"]))
                    check("feed 默认按发布时间降序(无发布时间垫底)",
                          [x["pid"] for x in f_all["items"]] == [1003, 1002, 1001, 2001],
                          str([x["pid"] for x in f_all["items"]]))
                    f_all_asc = await (await client.get("/api/library/feed?order=asc")).json()
                    check("feed 默认排序升序(无发布时间仍垫底)",
                          [x["pid"] for x in f_all_asc["items"]] == [1001, 1002, 1003, 2001],
                          str([x["pid"] for x in f_all_asc["items"]]))
                    f_safe = await (await client.get("/api/library/feed?r18=safe")).json()
                    check("r18=safe 排除 R18", {x["pid"] for x in f_safe["items"]} == {1001, 1003, 2001})
                    f_noai = await (await client.get("/api/library/feed?ai=no")).json()
                    check("ai=no 保留 ai_type=1 人类作品", {x["pid"] for x in f_noai["items"]} == {1001, 1003, 2001})
                    f_onlyai = await (await client.get("/api/library/feed?ai=only")).json()
                    check("ai=only 只留 ai_type>=2", [x["pid"] for x in f_onlyai["items"]] == [1002])
                    f_ugo = await (await client.get("/api/library/feed?type=ugoira")).json()
                    check("type=ugoira 筛选动图", [x["pid"] for x in f_ugo["items"]] == [1003])
                    f_del = await (await client.get("/api/library/feed?status=deleted")).json()
                    check("status=deleted 筛选绝版", [x["pid"] for x in f_del["items"]] == [2001])
                    f_miss = await (await client.get("/api/library/feed?missing=only")).json()
                    check("missing=only 筛选缺页", [x["pid"] for x in f_miss["items"]] == [1001])
                    f_t2 = await (await client.get("/api/library/feed?tag=%E7%99%BD%E3%82%BF%E3%82%A4%E3%83%84&tag2=AI")).json()
                    check("双标签叠加筛选", [x["pid"] for x in f_t2["items"]] == [1002])
                    f_bm = await (await client.get("/api/library/feed?sort=bookmark")).json()
                    check("按收藏数排序(降序)", f_bm["items"][0]["pid"] == 1001)
                    f_bm_asc = await (await client.get("/api/library/feed?sort=bookmark&order=asc")).json()
                    check("按收藏数排序(升序)", f_bm_asc["items"][0]["pid"] == 2001 and f_bm_asc["items"][-1]["pid"] == 1001)

                    # artists / tags / work
                    arts = await (await client.get("/api/library/artists")).json()
                    arts_asc = await (await client.get("/api/library/artists?sort=works&order=asc")).json()
                    check("artists 升序排序作品数少的在前", arts_asc["items"][0]["works"] <= arts_asc["items"][-1]["works"])
                    a101 = next(a for a in arts["items"] if a["folder"] == "101")
                    check("artists 返回预览封面数组", len(a101["previews"]) == 3)

                    tags = await (await client.get("/api/library/tags")).json()
                    check("tags 统计白タイツ=2", next(t for t in tags["items"] if t["tag"] == "白タイツ")["count"] == 2)

                    # 验证同画师相邻作品按 pid 降序（不受 downloaded_at 顺序干扰）
                    with lib._connect() as conn:
                        conn.execute("UPDATE library_work SET downloaded_at=1000 WHERE pid=1003")
                        conn.execute("UPDATE library_work SET downloaded_at=2000 WHERE pid=1002")
                        conn.execute("UPDATE library_work SET downloaded_at=3000 WHERE pid=1001")
                        conn.commit()
                    wk = await (await client.get("/api/library/work?pid=1001")).json()
                    check("work_full 返回缺页 [2] 与相邻作品",
                          wk["work"]["missing_pages"] == [2] and len(wk["siblings"]) == 3 and wk["artist"]["folder"] == "101")
                    wk2 = await (await client.get("/api/library/work?pid=1002")).json()
                    check("work_full 相邻作品按 pid 降序排列",
                          [x["pid"] for x in wk2["siblings"]] == [1003, 1002, 1001]
                          and wk2["prev_pid"] == 1003 and wk2["next_pid"] == 1001,
                          str(([x["pid"] for x in wk2["siblings"]], wk2["prev_pid"], wk2["next_pid"])))

                    # PATCH 手工编辑 + artist meta + rescue + migrate overrides
                    r_patch = await client.patch("/api/library/work/2001", json={"title": "人工修标题", "tags": ["绝版留存"], "xrestrict": 1})
                    p_json = await r_patch.json()
                    check("PATCH 编辑成功且返回新标签", r_patch.status == 200 and p_json["work"]["tags"] == ["绝版留存"])

                    r_am = await client.post("/api/library/artist/meta", json={"folder": "old_dir", "name": "旧画师", "status": "deleted", "skip_migrate": True})
                    check("POST artist/meta 成功", r_am.status == 200 and (await r_am.json())["artist"]["skip_migrate"] == 1)

                    r_mig = await client.post("/api/library/migrate", json={"dry_run": True, "overrides": {"old_dir": "999"}})
                    mig_j = await r_mig.json()
                    check("POST migrate 支持 overrides", any(x["from"] == "old_dir" and x["target"] == "999" for x in mig_j["items"]))

                    r_res = await client.post("/api/library/rescue", json={})
                    check("POST /api/library/rescue 200", r_res.status == 200)

                    # enrich pause/resume/stop 接口响应
                    r_en = await client.post("/api/library/enrich", json={"action": "pause"})
                    check("POST /api/library/enrich pause 200", r_en.status == 200)

                # 3,200 作品性能测试
                with pw.db_connect() as conn:
                    conn.execute("INSERT OR IGNORE INTO library_artist(folder, uid, name, name_at) VALUES('999999', 999999, '压测画师', 1)")
                    works_batch = []
                    imgs_batch = []
                    tags_batch = []
                    for i in range(1, 3201):
                        pid = 10_000_000 + i
                        t1 = f"tag_{i % 40}"
                        t2 = f"tag_{(i + 7) % 40}"
                        works_batch.append((
                            pid, "999999", 999999, f"压测作品 {i}", "",
                            json.dumps([t1, t2]), 2, i % 2, 1 if i % 3 else 2, 0,
                            i * 10, i, i * 20, "ok", "pixiv", 1700000000 + i, 1700000000 + i, 1700000000,
                        ))
                        imgs_batch.append((pid, 0, f"999999/{pid}_p0.jpg", 1024, "original", 0, 800, 1200))
                        imgs_batch.append((pid, 1, f"999999/{pid}_p1.jpg", 1024, "original", 0, 800, 1200))
                        tags_batch.append((t1, pid))
                        tags_batch.append((t2, pid))
                    conn.executemany(
                        "INSERT INTO library_work(pid, folder, uid, title, description, tags, page_count, "
                        "xrestrict, ai_type, illust_type, bookmark_count, like_count, view_count, "
                        "source_status, meta_source, created_at, downloaded_at, enriched_at) "
                        "VALUES(?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)",
                        works_batch,
                    )
                    conn.executemany(
                        "INSERT INTO library_image(pid, page, file, bytes, size, missing, width, height) VALUES(?,?,?,?,?,?,?,?)",
                        imgs_batch,
                    )
                    conn.executemany("INSERT OR IGNORE INTO library_tag(tag, pid) VALUES(?, ?)", tags_batch)
                    conn.commit()

                t0 = time.perf_counter()
                r1 = lib.feed(page=1, page_size=48)
                ms1 = (time.perf_counter() - t0) * 1000

                t1 = time.perf_counter()
                r2 = lib.feed(tag="tag_5", r18="safe", ai="no", sort="bookmark", page=1, page_size=48)
                ms2 = (time.perf_counter() - t1) * 1000

                t2 = time.perf_counter()
                r3 = lib.tags(limit=150)
                ms3 = (time.perf_counter() - t2) * 1000

                check("3200+ 作品首页 feed < 100ms", r1["total"] >= 3200 and ms1 < 100, f"{ms1:.1f}ms")
                check("3200+ 作品标签+组合筛选 < 100ms", r2["total"] > 0 and ms2 < 100, f"{ms2:.1f}ms")
                check("3200+ 作品标签云统计 < 100ms", len(r3["items"]) >= 40 and ms3 < 100, f"{ms3:.1f}ms")
            finally:
                pw.DB_PATH, webmod.read_config, mg.PLAN_DIR = old_db, old_read_cfg, old_plan

    asyncio.run(run())


def test_reload_delete_emoji_shutdown() -> None:
    import piext_sender as snd

    async def run() -> None:
        with tempfile.TemporaryDirectory(ignore_cleanup_errors=True) as td:
            root = Path(td) / "archive"
            root.mkdir()
            thumbs_dir = Path(td) / "thumbs"
            old_db, old_read_cfg = pw.DB_PATH, webmod.read_config
            old_thumbs, old_flag = lib._THUMBS_DIR, snd.SHUTDOWN_FLAG
            pw.DB_PATH = Path(td) / "t.db"
            lib._THUMBS_DIR = thumbs_dir
            snd.SHUTDOWN_FLAG = Path(td) / ".shutdown_ts"
            pw.db_init()
            webmod.read_config = lambda: {
                "pathHome": str(root), "web_password": "p", "pixivcookie": "", "proxy": {"enabled": False}
            }
            try:
                # 1. 复现 125684013 场景：旧 1KB 损坏文件先入库，然后重下新命名 20KB 文件
                d = root / "66371932"
                d.mkdir()
                old_p0 = d / "125684013_p0.png"
                old_p0.write_bytes(b"BAD" * 300)  # 900B (< 4KB)
                _write_png(d / "125684013_p1_original.png", 40, 40)
                lib.scan(root)

                # 为旧图造个假缩略图缓存
                thumbs_dir.mkdir(parents=True, exist_ok=True)
                old_thumb = thumbs_dir / "125684013_p0.jpg"
                old_thumb.write_bytes(b"OLDTHUMB")

                # 新下载了 125684013_p0_original.png（>4KB 真实噪声 PNG）
                import os as _os
                new_p0 = d / "125684013_p0_original.png"
                Image.frombytes("RGB", (120, 180), _os.urandom(120 * 180 * 3)).save(new_p0, "PNG")

                # reload_work 应立刻替换为新图并清旧缩略图
                rw = lib.reload_work(root, 125684013)
                p0_row = next(x for x in rw["work_full"]["images"] if x["page"] == 0)
                check("reload_work 自动将坏旧图换为新命名大图",
                      p0_row["file"] == "66371932/125684013_p0_original.png"
                      and p0_row["width"] == 120 and p0_row["bytes"] > 4096
                      and not old_thumb.exists(),
                      str(p0_row))

                # record_work 同清晰度重下也替换并清缩略图
                old_thumb.write_bytes(b"OLDTHUMB2")
                _write_png(d / "125684013_p0.png", 120, 180)  # 旧命名哪怕也有大图
                lib.record_work(root, {
                    "userId": 66371932, "userName": "hagi", "title": "t",
                    "pageCount": 2, "xRestrict": 1, "aiType": 1, "illustType": 0, "tags": [],
                }, [str(new_p0)], size="original", pid=125684013)
                check("record_work 同规格重下更新路径并清缩略图", not old_thumb.exists())

                # scan 也能自动择优替换坏文件
                bad_w = root / "102" / "5555_p0.png"
                bad_w.parent.mkdir(parents=True, exist_ok=True)
                bad_w.write_bytes(b"X" * 900)
                lib.scan(root)
                _write_png(root / "102" / "5555_p0_original.png", 88, 99)
                lib.scan(root)
                w55 = lib.work_full(5555, root)
                check("scan 遇到新命名健康大图自动替换旧坏图",
                      w55["images"][0]["file"] == "102/5555_p0_original.png" and w55["images"][0]["width"] == 88)

                # 2. HTTP 删除、批量管理、画师重载、回收站、Emoji 字体路由
                _write_png(root / "102" / "6666_p0_original.png", 50, 50)
                _write_png(root / "102" / "6666_p1_original.png", 50, 50)
                lib.scan(root)

                app = webmod.build_app()
                async with TestClient(TestServer(app)) as client:
                    # Emoji 静态字体
                    r_css = await client.get("/static/fonts/emoji.css")
                    css_txt = await r_css.text()
                    r_wf = await client.get("/static/fonts/emoji.2.woff2")
                    check("本地 emoji.css 200 且含心形码位",
                          r_css.status == 200 and "PiExtEmoji" in css_txt and "1fa75-1fa77" in css_txt)
                    check("本地 emoji.2.woff2 200", r_wf.status == 200)

                    await client.post("/api/login", json={"password": "p"})

                    # reload 路由
                    r_rl = await client.post("/api/library/work/125684013/reload", json={})
                    check("POST /reload 200", r_rl.status == 200 and (await r_rl.json())["pages"] == 2)

                    r_frl = await client.post("/api/library/folder/reload", json={"folder": "102"})
                    check("POST /folder/reload 200", r_frl.status == 200 and (await r_frl.json())["works"] == 2)

                    # 删除单页 (trash)
                    r_dp = await client.delete("/api/library/work/6666/page/1?mode=trash")
                    dp_j = await r_dp.json()
                    check("DELETE 单页进回收站且作品仍存",
                          r_dp.status == 200 and dp_j["work_removed"] is False and len(dp_j["images"]) == 1)

                    # 批量改标签 + 批量删除
                    r_bt = await client.post("/api/library/batch", json={"action": "add_tags", "pids": [5555, 6666], "tags": ["批量精选"]})
                    check("批量加标签 200", r_bt.status == 200 and (await r_bt.json())["updated"] == 2)
                    check("批量加标签写入库", "批量精选" in lib.work_full(5555, root)["work"]["tags"])

                    r_bd = await client.post("/api/library/batch", json={"action": "delete", "pids": [5555], "mode": "trash"})
                    check("批量删除进回收站", r_bd.status == 200 and (await r_bd.json())["works_removed"] == 1 and lib.work(5555) is None)

                    # 回收站统计与清空
                    tr1 = await (await client.get("/api/library/trash")).json()
                    check("回收站统计 > 0", tr1["files"] >= 2, str(tr1))
                    await client.post("/api/library/trash/empty", json={})
                    tr2 = await (await client.get("/api/library/trash")).json()
                    check("清空回收站后为 0", tr2["files"] == 0, str(tr2))

                    # 删除整个画师 (delete)
                    r_da = await client.delete("/api/library/artist?folder=102&mode=delete")
                    check("DELETE 画师 200 且清库与目录",
                          r_da.status == 200 and not (root / "102").exists() and lib.work(6666) is None)

                # 3. 发送器退出信号判断
                started_at = 2000.0
                snd.SHUTDOWN_FLAG.write_text("1500.0", encoding="utf-8")
                check("早于启动时间的旧退出信号不触发", snd._shutdown_requested(started_at) is False)
                snd.SHUTDOWN_FLAG.write_text("2001.5", encoding="utf-8")
                check("新退出信号触发发送器停止", snd._shutdown_requested(started_at) is True)
            finally:
                pw.DB_PATH, webmod.read_config = old_db, old_read_cfg
                lib._THUMBS_DIR, snd.SHUTDOWN_FLAG = old_thumbs, old_flag

    asyncio.run(run())


def main() -> int:
    test_migration_and_cache()
    test_pixiv_status_classification()
    test_rescue_manual_and_migration()
    test_http_and_perf()
    test_reload_delete_emoji_shutdown()
    print()
    if FAILS:
        print(f"FAILED {len(FAILS)}: {FAILS}")
        return 1
    print("ALL OK")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
