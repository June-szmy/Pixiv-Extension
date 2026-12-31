# -*- coding: utf-8 -*-
"""piext_booru Phase 3A 专项测试：独立 3 表离线库、检索缓存、多站主动检索、安全加固。

用法：
  .venv\\Scripts\\python.exe tests\\test_booru_search_lib.py
  .venv\\Scripts\\python.exe -m unittest tests/test_booru_search_lib.py -v
"""
from __future__ import annotations

import json
import sqlite3
import sys
import tempfile
import time
import unittest
from pathlib import Path
from typing import Any

from aiohttp import web
from aiohttp.test_utils import TestServer
from PIL import Image

ROOT = Path(__file__).resolve().parents[1]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

import piext_library  # noqa: E402
import pixiv_watch as pw  # noqa: E402
from piext_booru import (  # noqa: E402
    BooruError,
    Danbooru2Provider,
    ExternalPost,
    booru_library_stats,
    booru_root,
    booru_top_tags,
    cache_posts,
    delete_booru_work,
    ensure_tag_db,
    get_booru_work,
    get_booru_work_by_site_post,
    get_cached_post,
    list_booru_works,
    normalize_booru_config,
    prune_post_cache,
    save_booru_work,
    scan_booru_missing,
    search_booru,
)


def _open_temp_db(tmp_dir: Path) -> sqlite3.Connection:
    db_file = tmp_dir / "test_pixiv_watch.db"
    conn = sqlite3.connect(str(db_file))
    conn.row_factory = sqlite3.Row
    conn.executescript(pw.SCHEMA)
    pw._migrate(conn)
    return conn


def _create_png(path: Path, size: tuple[int, int] = (32, 48), color: tuple[int, int, int] = (64, 128, 255)) -> Path:
    path.parent.mkdir(parents=True, exist_ok=True)
    img = Image.new("RGB", size, color)
    img.save(path, format="PNG")
    return path


def _make_sample_post(
    *,
    site: str = "danbooru",
    post_id: str = "9001",
    rating: str = "q",
    score: int = 88,
    tags_by_group: dict[str, list[str]] | None = None,
) -> ExternalPost:
    return ExternalPost(
        site=site,
        post_id=post_id,
        post_url=f"https://danbooru.donmai.us/posts/{post_id}",
        pixiv_id=123456,
        md5="11112222333344445555666677778888",
        rating=rating,
        tags_by_group=tags_by_group
        or {
            "artist": ["sample_artist"],
            "copyright": ["original"],
            "character": ["alice"],
            "general": ["1girl", "long_hair", "blue_eyes"],
            "meta": ["highres"],
        },
        artist_names=["sample_artist"],
        score=score,
        fav_count=120,
        width=1000,
        height=1500,
        file_url=f"https://cdn.donmai.us/original/{post_id}.png",
        sample_url=f"https://cdn.donmai.us/sample/{post_id}.jpg",
        preview_url=f"https://cdn.donmai.us/preview/{post_id}.jpg",
        source_url="https://www.pixiv.net/artworks/123456",
    )


class TestBooruSchemaAndLibrary(unittest.TestCase):
    def test_schema_migration_idempotent_and_isolated(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            conn = _open_temp_db(Path(td))
            try:
                # 二次执行幂等
                conn.executescript(pw.SCHEMA)
                pw._migrate(conn)

                tables = {
                    r["name"]
                    for r in conn.execute("SELECT name FROM sqlite_master WHERE type='table'").fetchall()
                }
                self.assertIn("booru_post_cache", tables)
                self.assertIn("booru_work", tables)
                self.assertIn("booru_tag", tables)
                self.assertIn("library_work", tables)

                indexes = {
                    r["name"]
                    for r in conn.execute("SELECT name FROM sqlite_master WHERE type='index'").fetchall()
                }
                for idx_name in (
                    "idx_booru_cache_fetched",
                    "idx_booru_work_site",
                    "idx_booru_work_md5",
                    "idx_booru_work_pixiv",
                    "idx_booru_tag_tag",
                ):
                    self.assertIn(idx_name, indexes)

                # 确认 library_work 主键未被修改
                lw_pk = [
                    r["name"]
                    for r in conn.execute("PRAGMA table_info(library_work)").fetchall()
                    if r["pk"]
                ]
                self.assertEqual(lw_pk, ["pid"])
            finally:
                conn.close()

    def test_booru_root_and_config_defaults(self) -> None:
        bcfg = normalize_booru_config({"pixivcookie": "abc"})
        self.assertEqual(bcfg["path_home"], "")
        self.assertEqual(bcfg["random_score"], 50)
        self.assertEqual(bcfg["tag_csv_paths"], {})

        self.assertEqual(
            booru_root({"pathHome": "G:/pixiv_lib", "booru": {"path_home": ""}}),
            Path("G:/pixiv_lib") / "_booru",
        )
        self.assertEqual(
            booru_root({"pathHome": "G:/pixiv_lib", "booru": {"path_home": "G:/booru_custom"}}),
            Path("G:/booru_custom"),
        )

    def test_post_cache_and_prune(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            conn = _open_temp_db(Path(td))
            try:
                p1 = _make_sample_post(post_id="101", score=10)
                p2 = _make_sample_post(post_id="102", score=20)
                p3 = _make_sample_post(post_id="103", score=30)
                self.assertEqual(cache_posts(conn, [p1, p2, p3]), 3)

                got = get_cached_post(conn, "danbooru", "102")
                self.assertIsNotNone(got)
                assert got is not None
                self.assertEqual(got["score"], 20)
                self.assertEqual(got["tags_by_group"]["character"], ["alice"])

                # 设 p1 为过期
                old_ts = int(time.time()) - 86400 * 10
                conn.execute("UPDATE booru_post_cache SET fetched_at = ? WHERE post_id = '101'", (old_ts,))
                conn.commit()

                deleted_age = prune_post_cache(conn, max_age_sec=86400 * 7, max_rows=100)
                self.assertEqual(deleted_age, 1)
                self.assertIsNone(get_cached_post(conn, "danbooru", "101"))

                # max_rows 裁剪到 1 条
                deleted_cap = prune_post_cache(conn, max_age_sec=86400 * 7, max_rows=1)
                self.assertEqual(deleted_cap, 1)
                cnt = conn.execute("SELECT COUNT(*) FROM booru_post_cache").fetchone()[0]
                self.assertEqual(cnt, 1)
            finally:
                conn.close()

    def test_booru_work_crud_missing_and_delete_safety(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            tmp = Path(td)
            root = tmp / "booru_lib"
            conn = _open_temp_db(tmp)
            try:
                img1 = _create_png(root / "danbooru" / "9001.png", size=(64, 96))
                post1 = _make_sample_post(post_id="9001", rating="q", score=88)
                w1 = save_booru_work(conn, root, post1, img1, q_as_r18=True)
                self.assertEqual(w1["width"], 64)
                self.assertEqual(w1["height"], 96)
                self.assertGreater(w1["bytes"], 0)
                self.assertEqual(w1["xrestrict"], 1)
                self.assertEqual(w1["ai_type"], 0)
                self.assertEqual(w1["file"], "danbooru/9001.png")
                self.assertTrue(any(t["tag"] == "alice" and t["category"] == "character" for t in w1["tag_details"]))

                # 同一 post 更新，q_as_r18=False + AI 标签
                img2 = _create_png(root / "yandere" / "9002.png", size=(80, 80))
                post2 = _make_sample_post(
                    site="yandere",
                    post_id="9002",
                    rating="g",
                    score=120,
                    tags_by_group={"general": ["1girl", "ai-generated"], "artist": ["bot_a"]},
                )
                w2 = save_booru_work(conn, root, post2, img2, q_as_r18=False)
                self.assertEqual(w2["ai_type"], 2)
                self.assertEqual(w2["xrestrict"], 0)

                # 损坏图片应被 Pillow verify 拒绝
                bad_img = root / "danbooru" / "corrupt.png"
                bad_img.write_bytes(b"not a real png")
                with self.assertRaises(Exception):
                    save_booru_work(conn, root, _make_sample_post(post_id="9999"), bad_img)

                # list / filter / sort / get_by_site_post / stats / top_tags
                res_all = list_booru_works(conn, sort="score")
                self.assertEqual(res_all["total"], 2)
                self.assertEqual(res_all["items"][0]["post_id"], "9002")

                res_tag = list_booru_works(conn, tag="alice")
                self.assertEqual(res_tag["total"], 1)
                self.assertEqual(res_tag["items"][0]["post_id"], "9001")

                by_sp = get_booru_work_by_site_post(conn, "danbooru", "9001")
                self.assertIsNotNone(by_sp)
                assert by_sp is not None
                self.assertEqual(by_sp["id"], w1["id"])

                stats = booru_library_stats(conn)
                self.assertEqual(stats["total"], 2)
                self.assertEqual(stats["by_site"]["danbooru"], 1)
                self.assertEqual(stats["by_site"]["yandere"], 1)

                top_tags = booru_top_tags(conn, limit=10)
                self.assertEqual(top_tags[0]["tag"], "1girl")
                self.assertEqual(top_tags[0]["count"], 2)

                # scan_booru_missing
                img2.unlink()
                scan = scan_booru_missing(conn, root)
                self.assertEqual(scan["checked"], 2)
                self.assertEqual(scan["missing"], 1)
                self.assertEqual(scan["marked_missing"], 1)

                # 路径逃逸防护：篡改 file 指向 root 之外的文件，delete_file=True 不得删除外部文件
                outside = tmp / "outside_secret.txt"
                outside.write_text("do not delete", encoding="utf-8")
                conn.execute("UPDATE booru_work SET file = ? WHERE id = ?", ("../outside_secret.txt", w2["id"]))
                conn.commit()
                self.assertTrue(delete_booru_work(conn, root, w2["id"], delete_file=True))
                self.assertTrue(outside.exists())
                self.assertIsNone(get_booru_work(conn, w2["id"]))

                # 正常库内删除文件
                self.assertTrue(delete_booru_work(conn, root, w1["id"], delete_file=True))
                self.assertFalse(img1.exists())
            finally:
                conn.close()

    def test_piext_library_rel_resolve_fallback(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            root = Path(td) / "sub"
            root.mkdir()
            target = root / "artist" / "123_p0_original.jpg"
            target.parent.mkdir()
            target.write_bytes(b"x")
            # 模拟 Windows 盘符大小写或未规范化路径（如 root/../sub）
            unnorm_root = root / ".." / "sub"
            rel = piext_library._rel(unnorm_root, target)
            self.assertEqual(rel, "artist/123_p0_original.jpg")


class TestBooruSearchAndRedirectSecurity(unittest.IsolatedAsyncioTestCase):
    async def test_search_danbooru_2tag_protection_fallback_ban_and_suggestions(self) -> None:
        recorded_requests: list[dict[str, str]] = []

        async def handle_posts(request: web.Request) -> web.Response:
            tags_q = request.query.get("tags", "")
            limit_q = request.query.get("limit", "")
            recorded_requests.append({"tags": tags_q, "limit": limit_q})
            toks = [t for t in tags_q.split() if t.strip()]
            # 严格模拟 Danbooru2 匿名 2-tag 限制（>2 立刻 422）
            if len(toks) > 2:
                return web.json_response({"message": "You cannot search for more than 2 tags at a time."}, status=422)

            if "long_hair" in toks and "smile" in toks:
                return web.json_response(
                    [
                        {
                            "id": 5001,
                            "rating": "g",
                            "score": 90,
                            "tag_string_general": "1girl long_hair smile blue_eyes",
                            "tag_string_artist": "good_artist",
                            "file_url": "https://cdn.donmai.us/5001.png",
                        },
                        {
                            "id": 5002,
                            "rating": "e",
                            "score": 200,
                            "tag_string_general": "1girl long_hair smile",
                            "file_url": "https://cdn.donmai.us/5002.png",
                        },
                        {
                            "id": 5003,
                            "rating": "g",
                            "score": 10,
                            "tag_string_general": "1girl long_hair smile",
                            "file_url": "https://cdn.donmai.us/5003.png",
                        },
                        {
                            "id": 5004,
                            "rating": "g",
                            "score": 95,
                            "tag_string_general": "1girl long_hair smile gore",
                            "file_url": "https://cdn.donmai.us/5004.png",
                        },
                    ]
                )
            if "原词可命中" in toks:
                return web.json_response(
                    [
                        {
                            "id": 6001,
                            "rating": "s",
                            "score": 77,
                            "tag_string_general": "1girl",
                            "file_url": "https://cdn.donmai.us/6001.png",
                        }
                    ]
                )
            if any(t.startswith("score:>") for t in toks):
                return web.json_response(
                    [
                        {
                            "id": 7001,
                            "rating": "g",
                            "score": 80,
                            "tag_string_general": "1girl",
                            "file_url": "https://cdn.donmai.us/7001.png",
                        }
                    ]
                )
            return web.json_response([])

        app = web.Application()
        app.router.add_get("/posts.json", handle_posts)

        with tempfile.TemporaryDirectory() as td:
            tmp = Path(td)
            conn = _open_temp_db(tmp)
            dan_csv = tmp / "dan.csv"
            dan_csv.write_text(
                "English_name,type_id,trend,aliases,Chinese_name,class1,class2,remark\n"
                'long_hair,0,500000,"lh",长发,人物,发型,\n'
                'smile,0,400000,"smiling",微笑,人物,表情,\n'
                'wrong_translation,0,300000,"",原词可命中,测试,,\n'
                'long_sleeves,0,350000,"",长袖,服饰,,\n',
                encoding="utf-8",
            )
            yan_csv = tmp / "yan.csv"
            yan_csv.write_text(
                "id,name,type,type_id,count,ambiguous,aliases1,aliases2,aliases3,aliases4,aliases5\n",
                encoding="utf-8",
            )
            tag_db = tmp / "tags.db"
            ensure_tag_db(db_path=tag_db, csv_paths={"danbooru": dan_csv, "yandere": yan_csv})

            # 预先将 5001 入库外站离线库，验证 saved_work_id 回填
            root = tmp / "booru_lib"
            p_saved = _create_png(root / "danbooru" / "5001.png")
            saved_w = save_booru_work(conn, root, _make_sample_post(post_id="5001"), p_saved)

            async with TestServer(app) as server:
                base_url = str(server.make_url("")).rstrip("/")
                cfg = {
                    "booru": {
                        "random_score": 60,
                        "sites": {
                            "danbooru": {"enabled": True, "base_url": base_url, "rate_limit": 10.0},
                        },
                    }
                }

                # 1) 2 个中文词 + rating_mode="normal" + min_score=50 + ban_tags=["GORE"]
                #    服务端不得超过 2 tag，rating/score 下沉客户端过滤，且过滤掉 e(5002)、低分(5003)、ban(5004)
                res = await search_booru(
                    conn,
                    cfg,
                    site="danbooru",
                    query="长发 微笑",
                    rating_mode="normal",
                    min_score=50,
                    limit=20,
                    ban_tags=["GORE"],
                    tag_db_path=tag_db,
                )
                self.assertTrue(res["ok"])
                self.assertEqual(res["translated_tags"], ["long_hair", "smile"])
                self.assertFalse(res["fallback_used"])
                self.assertEqual([p["post_id"] for p in res["posts"]], ["5001"])
                self.assertEqual(res["posts"][0]["saved_work_id"], saved_w["id"])
                # 确认已写入 booru_post_cache
                self.assertIsNotNone(get_cached_post(conn, "danbooru", "5001"))

                # 2) 翻译后 0 结果 -> 自动回退原文重搜 (fallback_used=True)
                res_fb = await search_booru(
                    conn,
                    cfg,
                    site="danbooru",
                    query="原词可命中",
                    rating_mode="normal",
                    tag_db_path=tag_db,
                )
                self.assertTrue(res_fb["fallback_used"])
                self.assertEqual([p["post_id"] for p in res_fb["posts"]], ["6001"])

                # 3) 空 query 自动附加 score:>random_score (60)
                recorded_requests.clear()
                res_empty = await search_booru(
                    conn,
                    cfg,
                    site="danbooru",
                    query="",
                    rating_mode="normal",
                    tag_db_path=tag_db,
                )
                self.assertEqual([p["post_id"] for p in res_empty["posts"]], ["7001"])
                self.assertIn("score:>60", recorded_requests[-1]["tags"])

                # 4) 零结果返回 suggestions
                res_zero = await search_booru(
                    conn,
                    cfg,
                    site="danbooru",
                    query="long_ rating:g",
                    rating_mode="normal",
                    tag_db_path=tag_db,
                )
                self.assertEqual(res_zero["posts"], [])
                self.assertTrue(any(s["name"] == "long_hair" for s in res_zero["suggestions"]))

            conn.close()

    async def test_download_file_redirect_ssrf_blocked_and_hop_limit(self) -> None:
        hit_secret = False

        async def handle_redir_private(request: web.Request) -> web.Response:
            raise web.HTTPFound("http://169.254.169.254/latest/meta-data/")

        async def handle_redir_ok(request: web.Request) -> web.Response:
            raise web.HTTPFound("/final.png")

        async def handle_final(request: web.Request) -> web.Response:
            return web.Response(body=b"\x89PNG\r\n\x1a\nOK", content_type="image/png")

        async def handle_loop(request: web.Request) -> web.Response:
            n = int(request.query.get("n", "0"))
            raise web.HTTPFound(f"/loop?n={n + 1}")

        async def handle_secret(request: web.Request) -> web.Response:
            nonlocal hit_secret
            hit_secret = True
            return web.Response(body=b"secret", content_type="image/png")

        app = web.Application()
        app.router.add_get("/redir-private", handle_redir_private)
        app.router.add_get("/redir-ok", handle_redir_ok)
        app.router.add_get("/final.png", handle_final)
        app.router.add_get("/loop", handle_loop)
        app.router.add_get("/secret", handle_secret)

        with tempfile.TemporaryDirectory() as td:
            tmp = Path(td)
            async with TestServer(app) as server:
                base_url = str(server.make_url("")).rstrip("/")
                prov = Danbooru2Provider(base_url=base_url, rate_limit=0, max_retries=0)

                # 1) 合法 302 重定向（allow_local_test=True）正常下载
                ok_dest = tmp / "ok.png"
                await prov.download_file(f"{base_url}/redir-ok", ok_dest, allow_local_test=True)
                self.assertTrue(ok_dest.is_file())
                self.assertTrue(ok_dest.read_bytes().startswith(b"\x89PNG"))

                # 2) 超过 5 跳重定向报错
                with self.assertRaises(BooruError) as cm_loop:
                    await prov.download_file(f"{base_url}/loop?n=0", tmp / "loop.png", allow_local_test=True)
                self.assertEqual(cm_loop.exception.kind, "http")

                # 3) 302 跳往内网/元数据 IP：在未开启 allow_local_test 时必须被 validate_download_url 拦截
                #    通过 monkeypatch 初始 URL 校验放行首跳（模拟公网域名 302 到内网 169.254.169.254）
                orig_validate = __import__("piext_booru.base", fromlist=["validate_download_url"]).validate_download_url
                import piext_booru.base as booru_base

                calls: list[str] = []

                def _spy_validate(url: str, *, site: str = "", allow_local: bool = False) -> str:
                    calls.append(url)
                    if url.endswith("/redir-private"):
                        return url
                    return orig_validate(url, site=site, allow_local=allow_local)

                booru_base.validate_download_url = _spy_validate
                try:
                    with self.assertRaises(BooruError) as cm_ssrf:
                        await prov.download_file(f"{base_url}/redir-private", tmp / "ssrf.png", allow_local_test=False)
                    self.assertEqual(cm_ssrf.exception.kind, "ssrf")
                    self.assertEqual(len(calls), 2)
                    self.assertIn("169.254.169.254", calls[1])
                    self.assertFalse(hit_secret)
                finally:
                    booru_base.validate_download_url = orig_validate


if __name__ == "__main__":
    unittest.main(verbosity=2)
