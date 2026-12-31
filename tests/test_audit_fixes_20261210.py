# 2026-12-10 高优先 Bug 修复 + 旧库扫描/补详情/迁移闭环回归测试
# 用法：.venv\Scripts\python.exe tests\test_audit_fixes_20261210.py
from __future__ import annotations

import asyncio
import json
import os
import sys
import tempfile
import time
from datetime import datetime, timezone
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))

import piext_commands as cmd  # noqa: E402
import piext_library as lib  # noqa: E402
import piext_migrate as mg  # noqa: E402
import piext_sender as snd  # noqa: E402
import piext_web as webmod  # noqa: E402
import pixiv_watch as pw  # noqa: E402
from PIL import Image  # noqa: E402

FAILS: list[str] = []


def check(name: str, cond: bool, extra: str = "") -> None:
    print(("ok   " if cond else "FAIL ") + name + (f"  [{extra}]" if extra else ""))
    if not cond:
        FAILS.append(name)


def fresh_db(path: Path) -> None:
    pw.DB_PATH = path
    snd.DB_PATH = path
    lib.pw.DB_PATH = path
    mg.pw.DB_PATH = path
    pw.db_init()


# ---------------------------------------------------------------- 1. 中文标签补搜用 total
def test_tag_supplement_total() -> None:
    body_big = {
        "illust": {"total": 15162, "data": [{"id": 1}]},
        "tagTranslation": {"白タイツ": {"zh": "白丝"}},
    }
    body_small = {
        "illust": {"total": 7, "data": [{"id": 2}]},
        "tagTranslation": {"猫耳メイド": {"zh": "猫耳女仆"}},
    }
    check("search_total_from_body 取 illust.total",
          pw.search_total_from_body(body_big, 60) == 15162)
    check("大标签 total>=1000 不触发补搜",
          pw.tags_to_search("白丝", pw.search_total_from_body(body_big, 60), body_big) == ["白丝"])
    check("小标签 total<1000 触发日文补搜",
          pw.tags_to_search("猫耳女仆", pw.search_total_from_body(body_small, 1), body_small)
          == ["猫耳女仆", "猫耳メイド"])

    # 验证 _search_tags_merged 实际调用行为
    class FakeClient:
        def __init__(self, body):
            self.body = body
            self.calls: list[tuple[str, str]] = []

        async def search_tag_body(self, tag, mode="all", max_pages=5, s_mode="s_tag"):
            self.calls.append((tag, s_mode))
            if tag == "白丝":
                return [{"id": 100}], self.body
            if tag == "猫耳女仆":
                return [{"id": 200}], self.body
            return [{"id": 201}], {}

    c_big = FakeClient(body_big)
    asyncio.run(cmd._search_tags_merged(c_big, "白丝", 2))
    check("_search_tags_merged 大标签不额外补搜",
          len(c_big.calls) == 1 and c_big.calls[0] == ("白丝", "s_tag_full"),
          str(c_big.calls))

    c_small = FakeClient(body_small)
    items = asyncio.run(cmd._search_tags_merged(c_small, "猫耳女仆", 2))
    check("_search_tags_merged 小标签按 s_tag_full 补搜日文",
          c_small.calls == [("猫耳女仆", "s_tag_full"), ("猫耳メイド", "s_tag_full")]
          and {i["id"] for i in items} == {200, 201},
          str(c_small.calls))


# ---------------------------------------------------------------- 2. scan_user is_ai 统一口径
def test_scan_user_ai_tag() -> None:
    class FakeClient:
        async def user_all_pids(self, uid):
            return [301]

        async def user_works(self, uid, pids):
            return {
                301: {
                    "id": 301,
                    "createDate": datetime.now(timezone.utc).isoformat(),
                    "aiType": 0,  # 未标 aiType，但打了 AI 标签
                    "xRestrict": 0,
                    "pageCount": 1,
                    "userName": "画师AI",
                    "urls": {"original": "https://i.pximg.net/img-original/a_p0.png"},
                    "tags": ["AI生成", "原创"],
                }
            }

        async def work_detail(self, pid):
            return {}

    async def run():
        with tempfile.TemporaryDirectory(ignore_cleanup_errors=True) as td:
            fresh_db(Path(td) / "t.db")
            conn = pw.db_connect()
            sub = {"id": 1, "target_id": 1, "code": "888", "name": ""}
            rule = pw.QualityRule(user_max_scan=5, user_shelf_life=0, exclude_ai_user=False)
            await pw.scan_user(FakeClient(), conn, sub, rule)
            conn.close()
            c = pw.db_connect()
            is_ai = c.execute("SELECT is_ai FROM pending WHERE pid=301").fetchone()["is_ai"]
            c.close()
            check("scan_user 标签兜底 AI 也写入 pending.is_ai=1", is_ai == 1, str(is_ai))

    asyncio.run(run())


# ---------------------------------------------------------------- 3. R18 模糊隔离 & 不受全局劫持 & 重试扩展名
def test_blur_and_retry() -> None:
    with tempfile.TemporaryDirectory(ignore_cleanup_errors=True) as td:
        root = Path(td)
        archive = root / "archive"
        archive.mkdir()
        src = archive / "12345_p0_original.png"
        Image.new("RGB", (120, 120), (200, 50, 80)).save(src, "PNG")

        old_base = cmd.BASE_DIR
        old_snd_base = snd.BASE_DIR
        try:
            cmd.BASE_DIR = root
            snd.BASE_DIR = root
            # 全局 sender.r18_blur=False，但点播按目标强制 enabled=True：仍必须打码
            cfg = {"sender": {"r18_blur": False, "r18_blur_sigma": 6, "r18_blur_width": 600,
                              "r18_blur_resize": True, "image_retry": "rotate"}}
            out = asyncio.run(cmd._blur_for_r18(cfg, [src], enabled=True))
            check("全局推送关模糊时，点播强制开仍打码", len(out) == 1 and out[0] != src, str(out))
            check("打码产物写到 Cache/blur 而不污染归档目录",
                  out[0].parent == root / "Cache" / "blur"
                  and list(archive.iterdir()) == [src],
                  str([p.name for p in archive.iterdir()]))

            # make_retry_image 对 .png 产物必须是 .jpg
            ret = snd.make_retry_image(src, "rotate", cfg)
            check("make_retry_image 产物后缀为 .jpg（与 JPEG 内容一致）",
                  ret is not None and ret.suffix == ".jpg" and ret.read_bytes()[:2] == b"\xff\xd8",
                  str(ret))
        finally:
            cmd.BASE_DIR = old_base
            snd.BASE_DIR = old_snd_base


# ---------------------------------------------------------------- 4. #图 合并发送走重试 + 分批
def test_mixed_smart_retry() -> None:
    with tempfile.TemporaryDirectory(ignore_cleanup_errors=True) as td:
        root = Path(td)
        p = root / "x.png"
        Image.new("RGB", (60, 60), (10, 20, 30)).save(p, "PNG")

        class FakeBot:
            def __init__(self):
                self.calls = []

            async def send_mixed(self, kind, target, text, paths):
                self.calls.append((text, [Path(x).name for x in paths]))
                return len(self.calls) >= 2  # 第一次失败，第二次换图成功

        old_snd_base = snd.BASE_DIR
        try:
            snd.BASE_DIR = root
            bot = FakeBot()
            ok, why = asyncio.run(cmd._send_images_smart(
                bot, "group", 1, [p], {"sender": {"image_retry": "rotate"}}, text="标题"
            ))
            check("合并发送失败后按 rotate 换图重试成功", ok is True and len(bot.calls) == 2,
                  str(bot.calls))
            check("重试时仍携带文案且图片已换形态",
                  bot.calls[1][0] == "标题" and bot.calls[1][1][0].endswith("_r180.jpg"),
                  str(bot.calls))
        finally:
            snd.BASE_DIR = old_snd_base


# ---------------------------------------------------------------- 5. 缓存清理保护 thumbs + 超限按最老优先
def test_cache_clear_thumbs_and_cap() -> None:
    with tempfile.TemporaryDirectory(ignore_cleanup_errors=True) as td:
        cdir = Path(td) / "Cache"
        (cdir / "thumbs").mkdir(parents=True)
        (cdir / "send").mkdir(parents=True)
        thumb = cdir / "thumbs" / "100_p0.jpg"
        thumb.write_bytes(b"T" * 50000)
        f_old = cdir / "send" / "old.jpg"
        f_new = cdir / "send" / "new.jpg"
        f_old.write_bytes(b"A" * 60000)
        f_new.write_bytes(b"B" * 60000)
        now = time.time()
        os.utime(f_old, (now - 100, now - 100))
        os.utime(f_new, (now - 10, now - 10))

        old_cache = webmod.CACHE_DIR
        try:
            webmod.CACHE_DIR = cdir
            # keep_hours=360 不会按时间删，但 target_max_mb 强制按最老优先删掉 f_old，同时保留 thumbs
            r = webmod.clear_cache(older_than_hours=360, include_thumbs=False, target_max_mb=0.08)
            check("超限时按最老优先淘汰旧文件防空转",
                  r["files"] == 1 and not f_old.exists() and f_new.exists(),
                  f"r={r}, old={f_old.exists()}, new={f_new.exists()}")
            check("Cache/thumbs 缩略图不被发送缓存清理误删", thumb.exists())
            check("dir_size_mb 排除 thumbs 计算准确",
                  webmod.dir_size_mb(cdir, exclude_dirs=("thumbs",)) < webmod.dir_size_mb(cdir))
        finally:
            webmod.CACHE_DIR = old_cache


# ---------------------------------------------------------------- 6. 旧库扫描 + 补详情 + 迁移 + Merge 回滚
def test_library_and_migration() -> None:
    # parse_name 覆盖全部旧命名与排除项
    check("解析新版命名", lib.parse_name("151494082_p0_original.jpg") == (151494082, 0, "original", "jpg"))
    check("解析旧版带标题多页", lib.parse_name("100981786_p12アンジェリーナ2.jpg") == (100981786, 12, "original", "jpg"))
    check("解析旧版带标题单页", lib.parse_name("125427292 OLコスプレ.png") == (125427292, 0, "original", "png"))
    check("解析旧版紧贴标题 gif", lib.parse_name("114349634未覚醒のサキュバス.gif") == (114349634, 0, "original", "gif"))
    check("解析旧版哈希命名", lib.parse_name("118308937-b15f3181410c3d25f4b07eb95b232a81_p2.png")
          == (118308937, 2, "original", "png"))
    check("排除动图拆帧 000000.jpg", lib.parse_name("000000.jpg") is None)
    check("排除动图拆帧 000001.jpg", lib.parse_name("000001.jpg") is None)
    check("排除模糊缓存副本", lib.parse_name("151494082_p0_original_b5-1200.jpg") is None)
    check("排除非图片 txt", lib.parse_name("127014240-简介.txt") is None)

    with tempfile.TemporaryDirectory(ignore_cleanup_errors=True) as td:
        root = Path(td) / "archive"
        root.mkdir()
        fresh_db(Path(td) / "t.db")
        old_plan_dir = mg.PLAN_DIR
        mg.PLAN_DIR = Path(td) / "plans"
        try:
            # 构造 4 个目录：
            # 1) aphelion：旧带标题 + 子目录 + txt
            d_aph = root / "aphelion"
            (d_aph / "127014240-sub").mkdir(parents=True)
            (d_aph / "100981786_p0アンジェリーナ2.jpg").write_bytes(b"1" * 2048)
            (d_aph / "127014240-sub" / "127014240_p1-标题.png").write_bytes(b"2" * 2048)
            (d_aph / "127014240-sub" / "127014240-简介.txt").write_text("info", encoding="utf-8")

            # 2) a_b：含下划线目录名（测试精确前缀替换不误伤 aXb）
            d_ab = root / "a_b"
            d_ab.mkdir()
            (d_ab / "200001_p0.jpg").write_bytes(b"3" * 2048)
            d_axb = root / "aXb"
            d_axb.mkdir()
            (d_axb / "300001_p0.jpg").write_bytes(b"4" * 2048)

            # 3) 已有数字目标目录 777（与 old_merge 发生 merge，并验证回滚不误伤 777 原有作品）
            d_777 = root / "777"
            d_777.mkdir()
            (d_777 / "700001_p0_original.jpg").write_bytes(b"5" * 2048)
            d_m = root / "old_merge"
            d_m.mkdir()
            (d_m / "700002_p0.jpg").write_bytes(b"6" * 2048)

            # 4) 提前在库里种一条已删目录的幽灵作品，验证 scan 清理 + missing_meta 跳过
            with pw.db_connect() as conn:
                conn.execute("INSERT INTO library_artist(folder, uid, name, name_at) VALUES('已删目录', NULL, '', 0)")
                conn.execute("INSERT INTO library_work(pid, folder, uid, page_count, downloaded_at) VALUES(999999, '已删目录', NULL, 1, 9999999999)")
                conn.execute("INSERT INTO library_image(pid, page, file, bytes, size, missing) VALUES(999999, 0, '已删目录/999999_p0.jpg', 100, 'original', 0)")
                conn.commit()

            sc = lib.scan(root)
            check("scan 扫进 aphelion 子目录并清理已删幽灵作品",
                  sc["pruned_works"] == 1 and sc["works"] == 6,
                  str(sc))

            # works() 的 cover_page：127014240 只有 p1，cover_page 应为 1
            ws = lib.works("aphelion")["items"]
            w127 = next((x for x in ws if x["pid"] == 127014240), None)
            check("缺 p0 时 cover_page 指向首个存活页", w127 is not None and w127["cover_page"] == 1, str(w127))

            # missing_meta identify_only 均匀覆盖未迁移目录且跳过已删幽灵
            ids = lib.missing_meta(limit=20, sample_per_folder=1, identify_only=True)
            check("identify_only 不含幽灵作品且覆盖全部旧目录",
                  999999 not in ids and len(ids) == 4, str(ids))

            # update_meta 回写 library_work.uid
            lib.update_meta(100981786, {"userId": 555, "userName": "aphelion", "title": "t1", "pageCount": 1, "xRestrict": 0, "aiType": 0, "tags": []})
            lib.update_meta(127014240, {"userId": 555, "userName": "aphelion", "title": "t2", "pageCount": 1, "xRestrict": 0, "aiType": 0, "tags": []})
            lib.update_meta(200001, {"userId": 666, "userName": "a/b", "title": "t3", "pageCount": 1, "xRestrict": 0, "aiType": 0, "tags": []})
            lib.update_meta(700002, {"userId": 777, "userName": "七七七", "title": "t4", "pageCount": 1, "xRestrict": 0, "aiType": 0, "tags": []})

            with pw.db_connect() as conn:
                u1 = conn.execute("SELECT uid FROM library_work WHERE pid=100981786").fetchone()["uid"]
            check("update_meta 回写 library_work.uid", u1 == 555, str(u1))

            # 迁移预演：aphelion(rename→555), a_b(rename→666), old_merge(merge→777), 777(self), aXb(unresolved)
            plan = mg.make_plan(root)
            by_from = {x["from"]: x for x in plan["items"]}
            check("预演识别带标题/子目录的 aphelion",
                  by_from.get("aphelion", {}).get("target") == "555"
                  and by_from["aphelion"]["files"] == 3,
                  str(by_from.get("aphelion")))
            check("预演识别 old_merge 为 merge→777",
                  by_from.get("old_merge", {}).get("action") == "merge")

            # 执行迁移
            res = mg.run_plan(root, plan, dry_run=False)
            check("执行迁移搬完含子目录和 txt 的全部文件",
                  res["moved"] == 5 and (root / "555" / "127014240-sub" / "127014240-简介.txt").exists()
                  and not d_aph.exists(),
                  str(res))

            # 检查精确前缀：a_b 改到 666，但 aXb 绝没被 LIKE `_` 误改！
            with pw.db_connect() as conn:
                f_ab = conn.execute("SELECT file FROM library_image WHERE pid=200001").fetchone()["file"]
                f_axb = conn.execute("SELECT file FROM library_image WHERE pid=300001").fetchone()["file"]
                f_m = conn.execute("SELECT folder FROM library_work WHERE pid=700002").fetchone()["folder"]
            check("下划线目录改库不误伤 aXb",
                  f_ab == "666/200001_p0.jpg" and f_axb == "aXb/300001_p0.jpg",
                  f"ab={f_ab}, axb={f_axb}")
            check("merge 后 700002 归入 777", f_m == "777")

            # list_plans 能查出刚刚那条记录
            listed = mg.list_plans(root, only_matching_root=True)
            check("list_plans 返回当前目录的迁移日志",
                  len(listed) == 1 and listed[0]["moved_records"] == 5, str(listed))

            # 回滚：700002 回到 old_merge，777 原有的 700001 留在 777 不被误伤！
            rb = mg.rollback(Path(res["plan"]), root)
            with pw.db_connect() as conn:
                f_orig777 = conn.execute("SELECT folder FROM library_work WHERE pid=700001").fetchone()["folder"]
                f_restored = conn.execute("SELECT folder FROM library_work WHERE pid=700002").fetchone()["folder"]
                p_sub = conn.execute("SELECT file FROM library_image WHERE pid=127014240").fetchone()["file"]
            check("merge 回滚只还原 700002，不误伤 777 原有作品 700001",
                  rb["moved"] == 5 and f_orig777 == "777" and f_restored == "old_merge",
                  f"orig777={f_orig777}, restored={f_restored}")
            check("子目录文件回滚路径正确",
                  (root / "aphelion" / "127014240-sub" / "127014240_p1-标题.png").exists()
                  and p_sub == "aphelion/127014240-sub/127014240_p1-标题.png",
                  p_sub)
        finally:
            mg.PLAN_DIR = old_plan_dir


# ---------------------------------------------------------------- 7. 路由与代码接线校验
def test_wiring() -> None:
    app = webmod.build_app()
    gets = {r.resource.canonical for r in app.router.routes()
            if r.method == "GET" and getattr(r, "resource", None)}
    check("GET /api/library/migrations 已注册", "/api/library/migrations" in gets)

    cmds_src = (ROOT / "piext_commands.py").read_text(encoding="utf-8")
    check("#图 同步 rule.exclude_ai = not allow_ai", "rule.exclude_ai = not allow_ai" in cmds_src)

    html = (ROOT / "webui.html").read_text(encoding="utf-8")
    offline_js = (ROOT / "static" / "offline.js").read_text(encoding="utf-8")
    check("webui 有迁移预演面板 renderLibMigPanel", "renderLibMigPanel" in html)
    check("webui 画师打开文件夹传 folder 参数",
          "folder: '${jsAttr(a.folder)}'" in html or "folder: actEl.dataset.folder" in offline_js)
    check("webui 推送内容准入旧提示已更新", "目标管理页上线后有界面" not in html)


def main() -> int:
    test_tag_supplement_total()
    test_scan_user_ai_tag()
    test_blur_and_retry()
    test_mixed_smart_retry()
    test_cache_clear_thumbs_and_cap()
    test_library_and_migration()
    test_wiring()
    print()
    if FAILS:
        print(f"FAILED {len(FAILS)}: {FAILS}")
        return 1
    print("ALL OK")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
