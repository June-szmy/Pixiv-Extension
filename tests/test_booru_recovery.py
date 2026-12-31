# Phase 1 数据层迁移、代理扩展、MD5 回算与外站元数据安全合并测试
# 用法：.venv\Scripts\python.exe -m pytest tests/test_booru_recovery.py -q
from __future__ import annotations

import hashlib
import json
import sqlite3
import sys
import tempfile
from pathlib import Path

from PIL import Image

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))

import piext_library as lib  # noqa: E402
import piext_net as net  # noqa: E402
import pixiv_watch as pw  # noqa: E402


def _write_png(path: Path, color: tuple[int, int, int] = (100, 140, 200), size: tuple[int, int] = (32, 32)) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    Image.new("RGB", size, color).save(path, "PNG")


def test_proxy_booru_module_compat() -> None:
    assert "booru" in net.MODULES
    assert net.MODULES == ("pixiv", "saucenao", "booru")
    assert "booru" in net.MODULE_DESC

    # 老字符串代理格式：booru 默认走全局代理
    legacy_str = {"proxy": "http://127.0.0.1:7890"}
    norm = net.normalize_proxy(legacy_str)
    assert norm["enabled"] is True
    assert norm["modules"]["booru"] is True
    assert net.proxy_for(legacy_str, "booru") == "http://127.0.0.1:7890"
    assert net.effective(legacy_str)["booru"] == "proxy"

    # 旧字典配置缺少 booru 键：兼容默认继承全局代理
    legacy_dict = {
        "proxy": {
            "enabled": True,
            "url": "http://127.0.0.1:7890",
            "modules": {"pixiv": True, "saucenao": True},
        }
    }
    assert net.normalize_proxy(legacy_dict)["modules"]["booru"] is True
    assert net.proxy_for(legacy_dict, "booru") == "http://127.0.0.1:7890"

    # 显式关闭 booru 代理：仅 booru 直连
    booru_off = {
        "proxy": {
            "enabled": True,
            "url": "http://127.0.0.1:7890",
            "modules": {"pixiv": True, "saucenao": True, "booru": False},
        }
    }
    assert net.proxy_for(booru_off, "booru") is None
    assert net.proxy_for(booru_off, "pixiv") == "http://127.0.0.1:7890"
    assert net.effective(booru_off) == {"pixiv": "proxy", "saucenao": "proxy", "booru": "direct"}

    # 全局关闭代理
    disabled = {"proxy": {"enabled": False, "url": "http://127.0.0.1:7890"}}
    assert net.proxy_for(disabled, "booru") is None


def test_legacy_db_incremental_migration_idempotent() -> None:
    with tempfile.TemporaryDirectory(ignore_cleanup_errors=True) as td:
        dbp = Path(td) / "legacy_pre_booru.db"
        conn = sqlite3.connect(dbp)
        conn.executescript("""
            CREATE TABLE library_artist (
                folder TEXT PRIMARY KEY,
                uid INTEGER,
                name TEXT NOT NULL DEFAULT '',
                name_at INTEGER NOT NULL DEFAULT 0,
                status TEXT NOT NULL DEFAULT 'ok',
                skip_migrate INTEGER NOT NULL DEFAULT 0
            );
            CREATE TABLE library_work (
                pid INTEGER PRIMARY KEY,
                folder TEXT NOT NULL,
                uid INTEGER,
                title TEXT NOT NULL DEFAULT '',
                description TEXT NOT NULL DEFAULT '',
                tags TEXT NOT NULL DEFAULT '[]',
                page_count INTEGER NOT NULL DEFAULT 0,
                xrestrict INTEGER,
                ai_type INTEGER,
                illust_type INTEGER NOT NULL DEFAULT 0,
                bookmark_count INTEGER NOT NULL DEFAULT 0,
                like_count INTEGER NOT NULL DEFAULT 0,
                view_count INTEGER NOT NULL DEFAULT 0,
                source_status TEXT NOT NULL DEFAULT 'unknown',
                meta_source TEXT NOT NULL DEFAULT '',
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
                width INTEGER NOT NULL DEFAULT 0,
                height INTEGER NOT NULL DEFAULT 0,
                PRIMARY KEY (pid, page)
            );
            CREATE TABLE library_tag (
                tag TEXT NOT NULL,
                pid INTEGER NOT NULL,
                PRIMARY KEY (tag, pid)
            );
        """)
        conn.execute("INSERT INTO library_artist VALUES('100', 100, '旧画师', 1, 'ok', 0)")
        conn.execute(
            "INSERT INTO library_work VALUES(5001, '100', 100, '老作品', '', '[\"白髪\"]', "
            "1, 0, 1, 0, 10, 5, 100, 'ok', 'pixiv', 1700000000, 1700000100, 1700000200)"
        )
        conn.execute("INSERT INTO library_image VALUES(5001, 0, '100/5001_p0_original.png', 2048, 'original', 0, 64, 64)")
        conn.execute("INSERT INTO library_tag VALUES('白髪', 5001)")
        conn.commit()
        conn.close()

        old_db = pw.DB_PATH
        pw.DB_PATH = dbp
        try:
            # 连续执行两次 db_init 验证幂等性
            pw.db_init()
            pw.db_init()
            with pw.db_connect() as c2:
                wcols = {r["name"] for r in c2.execute("PRAGMA table_info(library_work)").fetchall()}
                icols = {r["name"] for r in c2.execute("PRAGMA table_info(library_image)").fetchall()}
                tcols = {r["name"] for r in c2.execute("PRAGMA table_info(library_tag)").fetchall()}
                rcols = {r["name"] for r in c2.execute("PRAGMA table_info(library_external_ref)").fetchall()}
                idxs = {r["name"] for r in c2.execute("SELECT name FROM sqlite_master WHERE type='index'").fetchall()}

                assert {"meta_provenance", "ext_checked_at", "ext_status"} <= wcols
                assert {"md5", "phash", "source_site", "source_url"} <= icols
                assert {"category", "source"} <= tcols
                assert {
                    "id", "pid", "page", "site", "external_id", "external_url",
                    "md5", "match_method", "confidence", "status", "raw_meta", "fetched_at",
                } <= rcols
                assert {"idx_lib_image_md5", "idx_ext_ref_pid_page", "idx_ext_ref_site_status"} <= idxs

                # 校验老数据默认值
                wrow = c2.execute("SELECT meta_provenance, ext_checked_at, ext_status FROM library_work WHERE pid=5001").fetchone()
                assert wrow["meta_provenance"] == "{}"
                assert wrow["ext_checked_at"] is None
                assert wrow["ext_status"] == ""

                irow = c2.execute("SELECT md5, phash, source_site, source_url FROM library_image WHERE pid=5001 AND page=0").fetchone()
                assert irow["md5"] == ""
                assert irow["source_site"] == "pixiv"

                trow = c2.execute("SELECT category, source FROM library_tag WHERE pid=5001 AND tag='白髪'").fetchone()
                assert trow["category"] == "general"
                assert trow["source"] == "pixiv"
        finally:
            pw.DB_PATH = old_db


def test_md5_compute_ensure_and_backfill() -> None:
    with tempfile.TemporaryDirectory(ignore_cleanup_errors=True) as td:
        root = Path(td) / "archive"
        root.mkdir()
        old_db = pw.DB_PATH
        pw.DB_PATH = Path(td) / "t.db"
        pw.db_init()
        try:
            # 流式大文件 MD5 验证（>128KB，多块读取）
            big = root / "big.bin"
            payload = (b"0123456789abcdef" * 10000) + b"tail"
            big.write_bytes(payload)
            expected_big = hashlib.md5(payload).hexdigest()
            assert lib.compute_file_md5(big) == expected_big
            assert lib.compute_file_md5(root / "does_not_exist.png") == ""

            p0 = root / "101" / "9001_p0_original.png"
            p1 = root / "101" / "9001_p1_original.png"
            p2 = root / "101" / "9002_p0_original.png"
            _write_png(p0, (10, 20, 30))
            _write_png(p1, (40, 50, 60))
            _write_png(p2, (70, 80, 90))
            lib.scan(root)

            # 手动加一条磁盘不存在的 missing=0 行用于测试 backfill missing 统计
            with pw.db_connect() as conn:
                conn.execute(
                    "INSERT INTO library_image(pid, page, file, bytes, size, missing) "
                    "VALUES(9002, 1, '101/9002_p1_missing.png', 100, 'original', 0)"
                )
                conn.commit()

                # ensure_work_md5 只算 9001
                md5s = lib.ensure_work_md5(conn, root, 9001)
                assert md5s == {
                    0: hashlib.md5(p0.read_bytes()).hexdigest(),
                    1: hashlib.md5(p1.read_bytes()).hexdigest(),
                }
                # 确认已写库
                db_md5 = conn.execute(
                    "SELECT md5 FROM library_image WHERE pid=9001 AND page=0"
                ).fetchone()["md5"]
                assert db_md5 == md5s[0]

                # backfill_md5(limit=1) 只处理 1 条未算的（9002 p0）
                bf1 = lib.backfill_md5(conn, root, limit=1)
                assert bf1 == {"hashed": 1, "skipped": 2, "missing": 0}, bf1

                # 再跑全量 backfill_md5：3 条已跳过，1 条磁盘缺失
                bf2 = lib.backfill_md5(conn, root, limit=0)
                assert bf2 == {"hashed": 0, "skipped": 3, "missing": 1}, bf2

            # 覆盖磁盘文件并 reload_work 应清空旧 md5 并支持重算
            _write_png(p0, (250, 10, 10), (48, 48))
            lib.reload_work(root, 9001)
            with pw.db_connect() as conn:
                raw_md5 = conn.execute(
                    "SELECT md5 FROM library_image WHERE pid=9001 AND page=0"
                ).fetchone()["md5"]
                assert raw_md5 == ""
                new_md5s = lib.ensure_work_md5(conn, root, 9001)
                assert new_md5s[0] == hashlib.md5(p0.read_bytes()).hexdigest()
                assert new_md5s[0] != md5s[0]
        finally:
            pw.DB_PATH = old_db


def test_external_refs_upsert_and_cleanup() -> None:
    with tempfile.TemporaryDirectory(ignore_cleanup_errors=True) as td:
        root = Path(td) / "archive"
        root.mkdir()
        old_db = pw.DB_PATH
        pw.DB_PATH = Path(td) / "t.db"
        pw.db_init()
        try:
            _write_png(root / "200" / "8001_p0_original.png")
            _write_png(root / "200" / "8001_p1_original.png")
            lib.scan(root)

            refs = [
                {
                    "page": 0,
                    "site": "danbooru",
                    "external_id": "777001",
                    "external_url": "https://danbooru.donmai.us/posts/777001",
                    "md5": "aaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaa",
                    "match_method": "pixiv_id",
                    "confidence": 1.0,
                    "status": "ok",
                    "raw_meta": {"score": 42, "rating": "s"},
                },
                {
                    "page": 1,
                    "site": "danbooru",
                    "external_id": "777002",
                    "external_url": "https://danbooru.donmai.us/posts/777002",
                    "md5": "bbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbb",
                    "match_method": "md5",
                    "confidence": 0.95,
                    "status": "ok",
                    "raw_meta": {"score": 18, "rating": "q"},
                },
                {
                    "page": None,
                    "site": "yandere",
                    "external_id": "999111",
                    "external_url": "https://yande.re/post/show/999111",
                    "md5": "",
                    "match_method": "source_url",
                    "confidence": 0.9,
                    "status": "ok",
                    "raw_meta": {"score": 10},
                },
            ]
            with pw.db_connect() as conn:
                n1 = lib.save_external_refs(conn, 8001, refs)
                assert n1 == 3
                # 重复保存同一 (site, external_id) 更新字段且不重复插行
                n2 = lib.save_external_refs(conn, 8001, [{
                    **refs[0],
                    "confidence": 0.99,
                    "raw_meta": {"score": 99, "rating": "e"},
                }])
                assert n2 == 1
                got = lib.get_external_refs(conn, 8001)
                assert len(got) == 3
                # 排序：page 0 -> page 1 -> page None
                assert [r["page"] for r in got] == [0, 1, None]
                assert got[0]["raw_meta"] == {"score": 99, "rating": "e"}
                assert got[0]["confidence"] == 0.99

            # 删除作品连带清理 library_external_ref
            lib.delete_work(root, 8001, mode="db_only")
            with pw.db_connect() as conn:
                assert lib.get_external_refs(conn, 8001) == []
        finally:
            pw.DB_PATH = old_db


def test_apply_external_meta_anti_pollution_and_missing_ext() -> None:
    with tempfile.TemporaryDirectory(ignore_cleanup_errors=True) as td:
        root = Path(td) / "archive"
        root.mkdir()
        old_db = pw.DB_PATH
        pw.DB_PATH = Path(td) / "t.db"
        pw.db_init()
        try:
            # 1) 完全空壳绝版作品（无标题/简介/uid/分级/AI/标签）
            _write_png(root / "dead_artist" / "300001_p0.png")
            # 2) 已本地抢救标题与简介的绝版作品（meta_source='local'；带标题文件名要求 pid>=5 位）
            _write_png(root / "dead_artist" / "300002_p0本地好标题.png")
            (root / "dead_artist" / "300002-简介.txt").write_text("本地抢救简介内容", encoding="utf-8")
            # 3) 手工锁定作品（meta_source='manual'）
            _write_png(root / "dead_artist" / "300003_p0.png")
            # 4) 正常 Pixiv 作品（已有 pixiv 标签、分级、created_at）
            _write_png(root / "555" / "300004_p0_original.png")

            lib.scan(root)
            lib.mark_source_status(300001, "deleted", root)
            lib.mark_source_status(300002, "deleted", root)
            lib.mark_source_status(300003, "private", root)
            lib.edit_work_meta(300003, {
                "title": "手工锁定标题",
                "description": "手工简介",
                "tags": ["手工标签"],
                "xrestrict": 0,
                "ai_type": 1,
            })
            lib.record_work(root, {
                "userId": 555, "userName": "正常画师", "title": "Pixiv原标题",
                "description": "Pixiv原简介", "tags": [{"tag": "白タイツ"}],
                "pageCount": 1, "xRestrict": 0, "aiType": 1, "illustType": 0,
                "createDate": "2026-01-15T00:00:00+09:00",
            }, [str(root / "555" / "300004_p0_original.png")], pid=300004)

            with pw.db_connect() as conn:
                # missing_ext_works 默认仅返回 deleted/private 且非 manual 的（300001, 300002）
                miss0 = lib.missing_ext_works(conn)
                assert {x["pid"] for x in miss0} == {300001, 300002}, miss0

                # ---- 场景 A：空壳绝版作品 300001 全量补齐 ----
                r1 = lib.apply_external_meta(conn, 300001, {
                    "title": "外站补全标题",
                    "description": "外站 commentary",
                    "artist_name": "dead_artist_en",
                    "artist_uid": 778899,
                    "xrestrict": 1,
                    "ai_type": 2,
                    "created_at": 1799999999,  # 必须被忽略！
                    "tags": [("cat_ears", "general"), ("dead_artist_en", "artist"), ("hatsune_miku", "character")],
                }, "danbooru")
                assert r1["skipped_reason"] == ""
                assert set(r1["updated_fields"]) == {
                    "title", "description", "uid", "xrestrict", "ai_type", "tags", "artist_name",
                }
                assert r1["added_tags"] == 3

                w1 = conn.execute("SELECT * FROM library_work WHERE pid=300001").fetchone()
                assert w1["title"] == "外站补全标题"
                assert w1["description"] == "外站 commentary"
                assert w1["uid"] == 778899
                assert w1["xrestrict"] == 1
                assert w1["ai_type"] == 2
                assert w1["created_at"] is None  # 严禁外站覆写 created_at
                assert w1["meta_source"] == "danbooru"
                assert w1["ext_status"] == "ok"
                assert w1["ext_checked_at"] is not None
                prov1 = json.loads(w1["meta_provenance"])
                assert prov1["title"] == "danbooru" and prov1["xrestrict"] == "danbooru"

                # 强制刷新外站来源的 xrestrict（例如用户调整 q_as_r18 后重跑）
                r1_force = lib.apply_external_meta(conn, 300001, {
                    "title": "新外站标题不应覆盖",
                    "xrestrict": 0,
                    "tags": [("cat_ears", "meta")],
                }, "danbooru", respect_manual=False)
                assert "xrestrict" in r1_force["updated_fields"]
                assert "title" not in r1_force["updated_fields"]
                w1_after = conn.execute("SELECT title, xrestrict FROM library_work WHERE pid=300001").fetchone()
                assert w1_after["title"] == "外站补全标题"
                assert w1_after["xrestrict"] == 0
                t_cat = conn.execute(
                    "SELECT category, source FROM library_tag WHERE pid=300001 AND tag='cat_ears'"
                ).fetchone()
                assert t_cat["category"] == "meta" and t_cat["source"] == "danbooru"

                # ---- 场景 B：已本地抢救的绝版作品 300002（绝不覆盖 local 标题/简介） ----
                r2 = lib.apply_external_meta(conn, 300002, {
                    "title": "外站企图覆盖标题",
                    "description": "外站企图覆盖简介",
                    "artist_uid": 778899,
                    "xrestrict": 1,
                    "ai_type": 0,
                    "tags": [("1girl", "general")],
                }, "danbooru")
                assert "title" not in r2["updated_fields"]
                assert "description" not in r2["updated_fields"]
                assert set(r2["updated_fields"]) == {"uid", "xrestrict", "ai_type", "tags"}
                w2 = conn.execute("SELECT * FROM library_work WHERE pid=300002").fetchone()
                assert w2["title"] == "本地好标题"
                assert "本地抢救简介内容" in w2["description"]
                assert w2["meta_source"] == "local"
                assert w2["xrestrict"] == 1
                prov2 = json.loads(w2["meta_provenance"])
                assert prov2.get("title") == "local"
                assert prov2.get("xrestrict") == "danbooru"

                # ---- 场景 C：manual 保护 ----
                r3 = lib.apply_external_meta(conn, 300003, {
                    "title": "外站标题",
                    "xrestrict": 1,
                    "tags": [("should_not_add", "general")],
                }, "danbooru", respect_manual=True)
                assert r3["skipped_reason"] == "manual_protected"
                assert r3["updated_fields"] == []
                assert r3["added_tags"] == 0
                w3 = conn.execute("SELECT * FROM library_work WHERE pid=300003").fetchone()
                assert w3["title"] == "手工锁定标题"
                assert w3["ext_status"] == "ok" and w3["ext_checked_at"] is not None

                # ---- 场景 D：Pixiv 作品不覆写已有值与 pixiv 标签来源，仅分层追加新外站标签 ----
                orig_created = conn.execute("SELECT created_at FROM library_work WHERE pid=300004").fetchone()["created_at"]
                r4 = lib.apply_external_meta(conn, 300004, {
                    "title": "外站标题",
                    "description": "外站简介",
                    "xrestrict": 2,
                    "ai_type": 2,
                    "created_at": 1111111111,
                    "tags": [("白タイツ", "general"), ("white_legwear", "general"), ("remilia_scarlet", "character")],
                }, "danbooru")
                assert r4["updated_fields"] == ["tags"]
                assert r4["added_tags"] == 2
                w4 = conn.execute("SELECT * FROM library_work WHERE pid=300004").fetchone()
                assert w4["title"] == "Pixiv原标题"
                assert w4["xrestrict"] == 0
                assert w4["ai_type"] == 1
                assert w4["created_at"] == orig_created
                t_pix = conn.execute(
                    "SELECT source FROM library_tag WHERE pid=300004 AND tag='白タイツ'"
                ).fetchone()["source"]
                assert t_pix == "pixiv"  # 不覆写 pixiv 原生标签来源

                # ---- 场景 E：not_found 与 error 状态 ----
                # 再插入一篇未查过的绝版作品 300005，分别测 error -> 仍进待查、not_found -> 跳过
                _write_png(root / "dead_artist" / "300005_p0.png")
                lib.scan(root)
                lib.mark_source_status(300005, "deleted", root)

                r5_err = lib.apply_external_meta(conn, 300005, {}, "danbooru", status="error")
                assert r5_err == {"updated_fields": [], "added_tags": 0, "skipped_reason": "error"}
                assert {x["pid"] for x in lib.missing_ext_works(conn)} == {300005}

                r5_nf = lib.apply_external_meta(conn, 300005, {}, "danbooru", status="not_found")
                assert r5_nf == {"updated_fields": [], "added_tags": 0, "skipped_reason": "not_found"}
                assert lib.missing_ext_works(conn) == []
                assert {x["pid"] for x in lib.missing_ext_works(conn, include_checked=True)} == {300001, 300002, 300005}
                assert 300004 in {x["pid"] for x in lib.missing_ext_works(conn, include_checked=True, only_dead=False)}

                # 写入 external_refs 后检查 work() 与 work_full() 返回完整兼容结构
                lib.save_external_refs(conn, 300004, [{
                    "page": 0, "site": "danbooru", "external_id": "123456",
                    "external_url": "https://danbooru.donmai.us/posts/123456",
                    "md5": "deadbeef" * 4, "match_method": "pixiv_id",
                    "confidence": 1.0, "status": "ok", "raw_meta": {"score": 55},
                }])

            wk_basic = lib.work(300004)
            assert wk_basic is not None
            assert len(wk_basic["external_refs"]) == 1
            assert len(wk_basic["tag_details"]) == 3
            assert isinstance(wk_basic["work"]["meta_provenance"], dict)
            assert wk_basic["work"]["ext_status"] == "ok"

            wk_full = lib.work_full(300004, root)
            assert wk_full is not None
            assert wk_full["work"]["tags"] == ["白タイツ", "white_legwear", "remilia_scarlet"]
            assert isinstance(wk_full["work"]["meta_provenance"], dict)
            assert wk_full["work"]["ext_status"] == "ok"
            assert wk_full["work"]["ext_checked_at"] is not None
            assert len(wk_full["external_refs"]) == 1
            assert wk_full["external_refs"][0]["external_id"] == "123456"
            td_map = {t["tag"]: t for t in wk_full["tag_details"]}
            assert td_map["白タイツ"] == {"tag": "白タイツ", "category": "general", "source": "pixiv"}
            assert td_map["remilia_scarlet"] == {"tag": "remilia_scarlet", "category": "character", "source": "danbooru"}
            assert wk_full["images"][0]["source_site"] == "pixiv"
            assert wk_full["images"][0]["source_url"] == ""
            assert "md5" in wk_full["images"][0]
        finally:
            pw.DB_PATH = old_db


def _write_large_png(path: Path, size: tuple[int, int] = (240, 240)) -> None:
    """生成体积 > 4096 字节的健康真图 PNG（带伪随机纹理防止过度压缩）。"""
    path.parent.mkdir(parents=True, exist_ok=True)
    im = Image.new("RGB", size)
    px = [((x * 37 + y * 17) % 256, (x * 13 + y * 53) % 256, (x * 71 + y * 29) % 256)
          for y in range(size[1]) for x in range(size[0])]
    im.putdata(px)
    im.save(path, "PNG")
    assert path.stat().st_size >= 4096, path.stat().st_size


def test_is_healthy_image() -> None:
    with tempfile.TemporaryDirectory(ignore_cleanup_errors=True) as td:
        root = Path(td)
        assert lib.is_healthy_image(root / "nope.png") is False
        assert lib.is_healthy_image(root) is False  # 目录不是普通文件

        small = root / "small.png"
        small.write_bytes(b"x" * 1024)
        assert lib.is_healthy_image(small) is False
        assert lib.is_healthy_image(small, min_bytes=512) is True

        exact = root / "exact.png"
        exact.write_bytes(b"x" * 4096)
        assert lib.is_healthy_image(exact) is True


def test_get_fillable_external_pages_and_record_external_image() -> None:
    with tempfile.TemporaryDirectory(ignore_cleanup_errors=True) as td:
        root = Path(td) / "archive"
        root.mkdir()
        old_db = pw.DB_PATH
        pw.DB_PATH = Path(td) / "t.db"
        pw.db_init()
        try:
            # 作品 600001：p0 健康原图（>=4KB），p1 损坏小文件（<4KB），p2 缺失
            p0 = root / "777" / "600001_p0_original.png"
            p1_bad = root / "777" / "600001_p1_original.png"
            _write_large_png(p0, (220, 220))
            _write_png(p1_bad, (10, 10, 10), (16, 16))
            assert p1_bad.stat().st_size < 4096

            # 作品 600002：本地 p0 缺失（missing=1），仅 1 条 page=None 的外站记录
            p2_0 = root / "777" / "600002_p0_original.png"
            _write_png(p2_0, (20, 30, 40), (16, 16))
            lib.scan(root)
            p2_0.unlink()
            lib.scan(root)  # p2_0 标为 missing=1

            with pw.db_connect() as conn:
                # 600001 外站引用：p0 有 danbooru，p1 同时有 yandere 与 danbooru（验证站点优先级），p2 仅 yandere，另有一条无图 URL 的应被忽略
                lib.save_external_refs(conn, 600001, [
                    {
                        "page": 0, "site": "danbooru", "external_id": "10001",
                        "external_url": "https://danbooru.donmai.us/posts/10001",
                        "md5": "1" * 32, "match_method": "pixiv_id", "confidence": 1.0, "status": "ok",
                        "raw_meta": {"file_url": "https://cdn.donmai.us/10001.png", "sample_url": "https://cdn.donmai.us/s10001.jpg"},
                    },
                    {
                        "page": 1, "site": "yandere", "external_id": "20001",
                        "external_url": "https://yande.re/post/show/20001",
                        "md5": "2" * 32, "match_method": "pixiv_id", "confidence": 1.0, "status": "ok",
                        "raw_meta": {"file_url": "https://files.yande.re/20001.png", "sample_url": "https://files.yande.re/s20001.jpg"},
                    },
                    {
                        "page": 1, "site": "danbooru", "external_id": "10002",
                        "external_url": "https://danbooru.donmai.us/posts/10002",
                        "md5": "3" * 32, "match_method": "md5", "confidence": 0.9, "status": "ok",
                        "raw_meta": {"file_url": "https://cdn.donmai.us/10002.png", "sample_url": ""},
                    },
                    {
                        "page": 2, "site": "yandere", "external_id": "20002",
                        "external_url": "https://yande.re/post/show/20002",
                        "md5": "4" * 32, "match_method": "pixiv_id", "confidence": 0.95, "status": "ok",
                        "raw_meta": {"file_url": "", "sample_url": "https://files.yande.re/s20002.jpg"},
                    },
                    {
                        "page": 3, "site": "rule34", "external_id": "30001",
                        "external_url": "https://rule34.xxx/index.php?page=post&s=view&id=30001",
                        "md5": "", "match_method": "pixiv_id", "confidence": 0.8, "status": "ok",
                        "raw_meta": {},  # 无可用图片 URL，应过滤掉
                    },
                ])

                # overwrite=False：跳过健康的 p0，选出坏图 p1（danbooru 优先于 yandere）和缺页 p2（yandere）
                fillable = lib.get_fillable_external_pages(conn, root, 600001, overwrite=False)
                assert [x["page"] for x in fillable] == [1, 2], fillable
                assert fillable[0]["site"] == "danbooru"
                assert fillable[0]["external_id"] == "10002"
                assert fillable[0]["file_url"] == "https://cdn.donmai.us/10002.png"
                assert fillable[1]["site"] == "yandere"
                assert fillable[1]["sample_url"] == "https://files.yande.re/s20002.jpg"

                # overwrite=True：包含 p0
                fillable_all = lib.get_fillable_external_pages(conn, root, 600001, overwrite=True)
                assert [x["page"] for x in fillable_all] == [0, 1, 2]

                # 600002：仅 1 条 page=None 的外站记录自动对齐 page 0
                lib.save_external_refs(conn, 600002, [{
                    "page": None, "site": "konachan", "external_id": "55001",
                    "external_url": "https://konachan.com/post/show/55001",
                    "md5": "5" * 32, "match_method": "source_url", "confidence": 0.9, "status": "ok",
                    "raw_meta": {"file_url": "https://konachan.com/image/55001.png"},
                }])
                f2 = lib.get_fillable_external_pages(conn, root, 600002, overwrite=False)
                assert len(f2) == 1 and f2[0]["page"] == 0 and f2[0]["site"] == "konachan", f2

                # ---- record_external_image 测试 ----
                # 1) 拒绝覆盖健康的 p0（overwrite=False）
                p0_new = root / "777" / "600001_p0_alt.png"
                _write_large_png(p0_new, (180, 180))
                res_skip = lib.record_external_image(
                    conn, root, 600001, 0, p0_new,
                    site="danbooru", source_url="https://cdn.donmai.us/10001.png", overwrite=False,
                )
                assert res_skip == {"recorded": False, "reason": "healthy_exists"}
                row0 = conn.execute(
                    "SELECT file, source_site FROM library_image WHERE pid=600001 AND page=0"
                ).fetchone()
                assert row0["file"] == "777/600001_p0_original.png"
                assert row0["source_site"] == "pixiv"

                # 2) 坏图（非图片字节）直接抛 ValueError，不污染 DB
                bad_file = root / "777" / "600001_p2_original.png"
                bad_file.write_bytes(b"<html>cloudflare challenge</html>" * 200)
                raised = False
                try:
                    lib.record_external_image(
                        conn, root, 600001, 2, bad_file,
                        site="yandere", source_url="https://files.yande.re/s20002.jpg",
                    )
                except ValueError:
                    raised = True
                assert raised, "坏图应当抛 ValueError"
                assert conn.execute(
                    "SELECT 1 FROM library_image WHERE pid=600001 AND page=2"
                ).fetchone() is None

                # 3) 正常补录缺失页 p2，更新 source_site/source_url/md5/width/height 及 library_work.page_count
                _write_large_png(bad_file, (160, 200))
                expected_md5 = hashlib.md5(bad_file.read_bytes()).hexdigest()
                res_ok = lib.record_external_image(
                    conn, root, 600001, 2, bad_file,
                    site="yandere", source_url="https://files.yande.re/s20002.jpg",
                )
                assert res_ok["recorded"] is True
                assert res_ok["page"] == 2
                assert res_ok["file"] == "777/600001_p2_original.png"
                assert res_ok["width"] == 160 and res_ok["height"] == 200
                assert res_ok["md5"] == expected_md5
                assert res_ok["bytes"] == bad_file.stat().st_size

                w600 = conn.execute("SELECT page_count FROM library_work WHERE pid=600001").fetchone()
                assert w600["page_count"] == 3  # 从 2 自动抬升至 page+1=3

                # 4) 覆盖本地坏图 p1（<4096 字节，即使 overwrite=False 也允许替换为健康图）
                _write_large_png(p1_bad, (200, 150))
                res_p1 = lib.record_external_image(
                    conn, root, 600001, 1, p1_bad,
                    site="danbooru", source_url="https://cdn.donmai.us/10002.png", overwrite=False,
                )
                assert res_p1["recorded"] is True
                assert res_p1["width"] == 200 and res_p1["height"] == 150

            # 校验 work_full().images 携带 source_site / source_url / md5
            wf = lib.work_full(600001, root)
            assert wf is not None
            img_map = {img["page"]: img for img in wf["images"]}
            assert img_map[0]["source_site"] == "pixiv"
            assert img_map[1]["source_site"] == "danbooru"
            assert img_map[1]["source_url"] == "https://cdn.donmai.us/10002.png"
            assert img_map[2]["source_site"] == "yandere"
            assert img_map[2]["source_url"] == "https://files.yande.re/s20002.jpg"
            assert img_map[2]["md5"] == expected_md5
        finally:
            pw.DB_PATH = old_db


if __name__ == "__main__":
    tests = [
        test_proxy_booru_module_compat,
        test_legacy_db_incremental_migration_idempotent,
        test_md5_compute_ensure_and_backfill,
        test_external_refs_upsert_and_cleanup,
        test_apply_external_meta_anti_pollution_and_missing_ext,
        test_is_healthy_image,
        test_get_fillable_external_pages_and_record_external_image,
    ]
    for fn in tests:
        fn()
        print(f"ok   {fn.__name__}")
    print(f"\nALL OK ({len(tests)} tests)")

