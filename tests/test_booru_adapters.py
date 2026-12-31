# -*- coding: utf-8 -*-
"""piext_booru Phase 2 专项测试：Moebooru / Gelbooru02 / 多站协同恢复 / 安全下载。

用法：
  .venv\\Scripts\\python.exe tests\\test_booru_adapters.py
  .venv\\Scripts\\python.exe -m unittest tests/test_booru_adapters.py -v
"""
from __future__ import annotations

import json
import sys
import tempfile
import unittest
from pathlib import Path
from typing import Any

from aiohttp import web
from aiohttp.test_utils import TestServer

ROOT = Path(__file__).resolve().parents[1]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from piext_booru import (  # noqa: E402
    DEFAULT_USER_AGENT,
    BooruError,
    Danbooru2Provider,
    Gelbooru02Provider,
    MoebooruProvider,
    get_provider_by_site,
    match_pixiv_source_url,
    normalize_rating,
    normalize_url,
    recover_pixiv_work,
)


class TestBooruCommonHelpers(unittest.TestCase):
    def test_normalize_url(self) -> None:
        self.assertEqual(
            normalize_url("//files.yande.re/image/abc.png", "https://yande.re"),
            "https://files.yande.re/image/abc.png",
        )
        self.assertEqual(
            normalize_url("/images/1/abc.jpg", "https://safebooru.org/"),
            "https://safebooru.org/images/1/abc.jpg",
        )
        self.assertEqual(
            normalize_url("https://cdn.example.com/a.png", "https://yande.re"),
            "https://cdn.example.com/a.png",
        )
        self.assertEqual(normalize_url("", "https://yande.re"), "")

    def test_normalize_rating(self) -> None:
        self.assertEqual(normalize_rating("general"), "g")
        self.assertEqual(normalize_rating("G"), "g")
        self.assertEqual(normalize_rating("safe"), "s")
        self.assertEqual(normalize_rating("sensitive"), "s")
        self.assertEqual(normalize_rating("questionable"), "q")
        self.assertEqual(normalize_rating("Q"), "q")
        self.assertEqual(normalize_rating("explicit"), "e")
        self.assertEqual(normalize_rating("unknown"), "")

    def test_match_pixiv_source_url_strict(self) -> None:
        # 合法命中
        self.assertEqual(
            match_pixiv_source_url("https://www.pixiv.net/artworks/12345678", 12345678),
            (True, None),
        )
        self.assertEqual(
            match_pixiv_source_url("https://www.pixiv.net/en/artworks/12345678?ref=1", 12345678),
            (True, None),
        )
        self.assertEqual(
            match_pixiv_source_url(
                "https://www.pixiv.net/member_illust.php?mode=medium&illust_id=12345678",
                12345678,
            ),
            (True, None),
        )
        self.assertEqual(
            match_pixiv_source_url(
                "https://i.pximg.net/img-original/img/2024/05/01/00/00/00/12345678_p2.png",
                12345678,
            ),
            (True, 2),
        )
        self.assertEqual(
            match_pixiv_source_url(
                "https://i.pximg.net/img-master/img/2024/05/01/00/00/00/12345678_p0_master1200.jpg",
                12345678,
            ),
            (True, 0),
        )
        self.assertEqual(
            match_pixiv_source_url(
                "http://i2.pixiv.net/img22/img/artist/12345678_big_p1.jpg",
                12345678,
            ),
            (True, 1),
        )

        # 严格拒绝纯数字误撞（前缀重叠、日期、非 Pixiv 站点）
        self.assertEqual(
            match_pixiv_source_url("https://www.pixiv.net/artworks/123456789", 12345678),
            (False, None),
        )
        self.assertEqual(
            match_pixiv_source_url("https://twitter.com/foo/status/12345678", 12345678),
            (False, None),
        )
        self.assertEqual(
            match_pixiv_source_url("https://example.com/2024/12345678.png", 12345678),
            (False, None),
        )
        self.assertEqual(
            match_pixiv_source_url("https://i.pximg.net/img-original/img/12345678/99999999_p0.png", 12345678),
            (False, None),
        )

    def test_get_provider_by_site_all_six(self) -> None:
        cfg = {
            "booru": {
                "enabled": True,
                "sites": {
                    "gelbooru": {"enabled": False, "user_id": "10", "api_key": "k10"},
                    "rule34": {"enabled": False, "user_id": "20", "api_key": "k20"},
                },
            }
        }
        p_dan = get_provider_by_site(cfg, "danbooru")
        p_yan = get_provider_by_site(cfg, "yandere")
        p_kon = get_provider_by_site(cfg, "konachan")
        p_gel = get_provider_by_site(cfg, "gelbooru")
        p_r34 = get_provider_by_site(cfg, "rule34")
        p_saf = get_provider_by_site(cfg, "safebooru")

        self.assertIsInstance(p_dan, Danbooru2Provider)
        self.assertIsInstance(p_yan, MoebooruProvider)
        self.assertIsInstance(p_kon, MoebooruProvider)
        self.assertIsInstance(p_gel, Gelbooru02Provider)
        self.assertIsInstance(p_r34, Gelbooru02Provider)
        self.assertIsInstance(p_saf, Gelbooru02Provider)

        assert isinstance(p_r34, Gelbooru02Provider)
        self.assertEqual(p_r34.web_base_url, "https://rule34.xxx")
        self.assertEqual(p_r34.image_headers()["Referer"], "https://rule34.xxx/")
        self.assertTrue(p_r34.requires_auth)
        assert isinstance(p_saf, Gelbooru02Provider)
        self.assertFalse(p_saf.requires_auth)


class TestMoebooruGelbooruMultiSiteAndDownload(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self) -> None:
        self.reqs: list[dict[str, Any]] = []
        self.dan_posts: dict[str, list[dict[str, Any]]] = {}
        self.dan_force: list[tuple[int, str, dict[str, str]]] = []
        self.moe_posts: dict[str, list[dict[str, Any]]] = {}
        self.gel_handler_mode: str = "wrapped"  # wrapped | wrapped_empty | flat | empty_str | missing_auth_str | missing_auth_json
        self.gel_posts: dict[str, list[dict[str, Any]]] = {}

        async def handle_dan_posts(req: web.Request) -> web.Response:
            self.reqs.append({"ep": "dan", "query": dict(req.query)})
            if self.dan_force:
                st, body, hdrs = self.dan_force.pop(0)
                return web.Response(status=st, text=body, headers=hdrs)
            tags = req.query.get("tags", "")
            return web.json_response(self.dan_posts.get(tags, []))

        async def handle_dan_comm(req: web.Request) -> web.Response:
            self.reqs.append({"ep": "dan_comm", "query": dict(req.query)})
            return web.json_response([])

        async def handle_moe_posts(req: web.Request) -> web.Response:
            self.reqs.append({"ep": "moe", "query": dict(req.query), "ua": req.headers.get("User-Agent", "")})
            tags = req.query.get("tags", "")
            return web.json_response(self.moe_posts.get(tags, []))

        async def handle_gel_dapi(req: web.Request) -> web.Response:
            self.reqs.append({"ep": "gel", "query": dict(req.query)})
            mode = self.gel_handler_mode
            if mode == "empty_str":
                return web.Response(status=200, text="   ", content_type="application/json")
            if mode == "missing_auth_str":
                return web.Response(
                    status=200,
                    text="Missing authentication. Go to api.rule34.xxx for more information",
                    content_type="text/plain",
                )
            if mode == "missing_auth_json":
                return web.json_response("Missing authentication. Go to api.rule34.xxx for more information")
            tags = req.query.get("tags", "")
            items = self.gel_posts.get(tags, [])
            if mode == "wrapped_empty":
                return web.json_response({"@attributes": {"limit": 100, "offset": 0, "count": 0}})
            if mode == "flat":
                return web.json_response(items)
            return web.json_response({"@attributes": {"limit": 100, "offset": 0, "count": len(items)}, "post": items})

        async def handle_file_ok(req: web.Request) -> web.Response:
            self.reqs.append(
                {
                    "ep": "file_ok",
                    "ua": req.headers.get("User-Agent", ""),
                    "referer": req.headers.get("Referer", ""),
                }
            )
            return web.Response(status=200, body=b"\x89PNG\r\n\x1a\n" + b"A" * 1024, content_type="image/png")

        async def handle_file_html(req: web.Request) -> web.Response:
            return web.Response(
                status=200,
                text="<!DOCTYPE html><html><title>Just a moment...</title></html>",
                headers={"Content-Type": "text/html; charset=utf-8"},
            )

        async def handle_file_big(req: web.Request) -> web.Response:
            return web.Response(status=200, body=b"X" * 4096, content_type="image/jpeg")

        app = web.Application()
        app.router.add_get("/posts.json", handle_dan_posts)
        app.router.add_get("/artist_commentaries.json", handle_dan_comm)
        app.router.add_get("/post.json", handle_moe_posts)
        app.router.add_get("/index.php", handle_gel_dapi)
        app.router.add_get("/files/sample.png", handle_file_ok)
        app.router.add_get("/files/cf.png", handle_file_html)
        app.router.add_get("/files/big.jpg", handle_file_big)

        self.server = TestServer(app)
        await self.server.start_server()
        self.base_url = str(self.server.make_url("")).rstrip("/")

    async def asyncTearDown(self) -> None:
        await self.server.close()

    async def test_danbooru_search_posts(self) -> None:
        self.dan_posts["1girl solo"] = [
            {
                "id": 5001,
                "pixiv_id": 10010,
                "md5": "abc123",
                "rating": "g",
                "tag_string_general": "1girl solo",
                "file_url": "/data/5001.png",
            }
        ]
        prov = Danbooru2Provider(base_url=self.base_url, rate_limit=0, base_backoff=0.0)
        res = await prov.search_posts(["1girl", "solo"], limit=10, page=2)
        self.assertEqual(len(res), 1)
        self.assertEqual(res[0].post_id, "5001")
        self.assertEqual(res[0].file_url, f"{self.base_url}/data/5001.png")
        self.assertEqual(self.reqs[-1]["query"]["page"], "2")
        self.assertEqual(self.reqs[-1]["query"]["limit"], "10")

    async def test_moebooru_search_pixiv_filter_and_md5(self) -> None:
        self.moe_posts["source:*123456*"] = [
            {
                "id": 7001,
                "md5": "md5valid",
                "rating": "q",
                "tags": "1girl swimsuit",
                "source": "https://i.pximg.net/img-original/img/2024/01/01/00/00/00/123456_p1.png",
                "file_url": "//files.yande.re/image/md5valid/7001.png",
                "sample_url": "//files.yande.re/sample/md5valid/7001.jpg",
                "preview_url": "//assets.yande.re/preview/7001.jpg",
                "width": 2000,
                "height": 1500,
                "score": 88,
                "created_at": 1700000000,
            },
            {
                # 纯数字误撞（非 Pixiv 站点）-> 必须被严格过滤掉！
                "id": 7002,
                "md5": "md5false",
                "rating": "s",
                "tags": "1girl",
                "source": "https://twitter.com/foo/status/123456",
                "file_url": "https://files.yande.re/image/7002.png",
            },
            {
                # 前缀重叠（1234567 != 123456）-> 必须被过滤掉！
                "id": 7003,
                "md5": "md5prefix",
                "rating": "s",
                "tags": "1girl",
                "source": "https://www.pixiv.net/artworks/1234567",
                "file_url": "https://files.yande.re/image/7003.png",
            },
        ]
        self.moe_posts["md5:md5valid"] = [self.moe_posts["source:*123456*"][0]]
        self.moe_posts["swimsuit"] = [self.moe_posts["source:*123456*"][0]]

        prov = MoebooruProvider(site="yandere", base_url=self.base_url, rate_limit=0, base_backoff=0.0)
        by_pid = await prov.lookup_by_pixiv_id(123456)
        self.assertEqual(len(by_pid), 1)
        p = by_pid[0]
        self.assertEqual(p.post_id, "7001")
        self.assertEqual(p.post_url, f"{self.base_url}/post/show/7001")
        self.assertEqual(p.pixiv_id, 123456)
        self.assertEqual(p.page_hint, 1)
        self.assertEqual(p.rating, "q")
        self.assertTrue(p.file_url.startswith("http://files.yande.re/"))
        self.assertEqual(prov.image_headers()["Referer"], f"{self.base_url}/")

        by_md5 = await prov.lookup_by_md5("MD5VALID")
        self.assertEqual(len(by_md5), 1)
        self.assertEqual(by_md5[0].post_id, "7001")

        searched = await prov.search_posts(["swimsuit"], limit=15, page=3)
        self.assertEqual(len(searched), 1)
        self.assertEqual(self.reqs[-1]["query"]["page"], "3")

    async def test_gelbooru_envelopes_auth_guard_and_filtering(self) -> None:
        # 1. requires_auth=True 缺凭据 -> 请求前直接抛 auth_required，零网络请求
        r34_no_auth = Gelbooru02Provider(
            site="rule34",
            base_url=self.base_url,
            web_base_url="https://rule34.xxx",
            requires_auth=True,
            rate_limit=0,
            base_backoff=0.0,
        )
        with self.assertRaises(BooruError) as ctx:
            await r34_no_auth.lookup_by_pixiv_id(888)
        self.assertEqual(ctx.exception.kind, "auth_required")
        self.assertEqual(len(self.reqs), 0)

        # 2. 包裹式 JSON（Gelbooru）+ source 严格过滤 + pid=page-1
        self.gel_handler_mode = "wrapped"
        self.gel_posts["source:*888*"] = [
            {
                "id": 3001,
                "md5": "gelmd5",
                "rating": "explicit",
                "tags": "1girl nsfw",
                "source": "https://www.pixiv.net/artworks/888",
                "file_url": "https://img3.gelbooru.com/images/aa/bb/gelmd5.png",
                "sample_url": "https://img3.gelbooru.com/samples/aa/bb/sample_gelmd5.jpg",
                "preview_url": "https://img3.gelbooru.com/thumbnails/aa/bb/thumb_gelmd5.jpg",
                "width": 1600,
                "height": 2200,
                "score": 12,
            },
            {
                "id": 3002,
                "md5": "falsemd5",
                "rating": "general",
                "tags": "1girl",
                "source": "https://example.com/888",
                "file_url": "https://img3.gelbooru.com/images/false.png",
            },
        ]
        gel = Gelbooru02Provider(
            site="gelbooru",
            base_url=self.base_url,
            user_id="42",
            api_key="secret",
            requires_auth=True,
            rate_limit=0,
            base_backoff=0.0,
        )
        res = await gel.lookup_by_pixiv_id(888)
        self.assertEqual(len(res), 1)
        self.assertEqual(res[0].post_id, "3001")
        self.assertEqual(res[0].rating, "e")
        self.assertEqual(self.reqs[-1]["query"]["user_id"], "42")
        self.assertEqual(self.reqs[-1]["query"]["api_key"], "secret")
        self.assertEqual(self.reqs[-1]["query"]["pid"], "0")

        # 3. 包裹式 JSON 无 post 键 -> 安全返回 []
        self.gel_handler_mode = "wrapped_empty"
        self.assertEqual(await gel.search_posts(["nonexistent"], page=2), [])
        self.assertEqual(self.reqs[-1]["query"]["pid"], "1")

        # 4. 平铺数组 + directory/image/hash 兼容（Safebooru 匿名）
        self.gel_handler_mode = "flat"
        self.gel_posts["md5:safemd5"] = [
            {
                "id": 4001,
                "hash": "safemd5",
                "rating": "safe",
                "tags": "1girl cat_ears",
                "directory": "1234",
                "image": "cat.png",
                "source": "https://www.pixiv.net/artworks/999",
            }
        ]
        safebooru = Gelbooru02Provider(
            site="safebooru",
            base_url=self.base_url,
            requires_auth=False,
            rate_limit=0,
            base_backoff=0.0,
        )
        sb_res = await safebooru.lookup_by_md5("safemd5")
        self.assertEqual(len(sb_res), 1)
        self.assertEqual(sb_res[0].md5, "safemd5")
        self.assertEqual(sb_res[0].rating, "s")
        self.assertEqual(sb_res[0].file_url, f"{self.base_url}/images/1234/cat.png")
        self.assertEqual(sb_res[0].post_url, f"{self.base_url}/index.php?page=post&s=view&id=4001")

        # 5. 空响应串 -> 安全返回 []
        self.gel_handler_mode = "empty_str"
        self.assertEqual(await safebooru.lookup_by_md5("empty"), [])

        # 6. 响应体含 "Missing authentication"（纯文本与 JSON 字符串两种情况）-> 抛 auth_required
        r34_with_dummy = Gelbooru02Provider(
            site="rule34",
            base_url=self.base_url,
            web_base_url="https://rule34.xxx",
            user_id="1",
            api_key="bad",
            requires_auth=True,
            rate_limit=0,
            base_backoff=0.0,
        )
        self.gel_handler_mode = "missing_auth_str"
        with self.assertRaises(BooruError) as ctx1:
            await r34_with_dummy.search_posts(["1girl"])
        self.assertEqual(ctx1.exception.kind, "auth_required")

        self.gel_handler_mode = "missing_auth_json"
        with self.assertRaises(BooruError) as ctx2:
            await r34_with_dummy.search_posts(["1girl"])
        self.assertEqual(ctx2.exception.kind, "auth_required")

    async def test_multi_site_recovery_fault_tolerance_and_page_fill(self) -> None:
        md5_p0 = "11111111111111111111111111111111"
        md5_p1 = "22222222222222222222222222222222"

        # Site 1: Gelbooru 缺凭据（应记录 error 并继续后续站点）
        gel_broken = Gelbooru02Provider(
            site="gelbooru",
            base_url=self.base_url,
            requires_auth=True,
            rate_limit=0,
            base_backoff=0.0,
        )
        # Site 2: Danbooru 命中 p0（未收录 p1）
        self.dan_posts["pixiv:666000"] = [
            {
                "id": 8001,
                "pixiv_id": 666000,
                "md5": md5_p0,
                "rating": "s",
                "source": "https://i.pximg.net/img-original/img/2024/01/01/00/00/00/666000_p0.png",
                "tag_string_artist": "cool_artist",
                "tag_string_general": "1girl",
                "file_url": "https://cdn.donmai.us/original/p0.png",
                "large_file_url": "https://cdn.donmai.us/sample/p0.jpg",
                "preview_file_url": "https://cdn.donmai.us/preview/p0.jpg",
                "image_width": 1000,
                "image_height": 1400,
            }
        ]
        dan = Danbooru2Provider(base_url=self.base_url, rate_limit=0, base_backoff=0.0)

        # Site 3: Yande.re 通过 L2 MD5 补齐缺失的 p1
        self.moe_posts[f"md5:{md5_p1}"] = [
            {
                "id": 9002,
                "md5": md5_p1,
                "rating": "q",
                "tags": "1girl beach",
                "source": "",
                "file_url": "https://files.yande.re/image/p1.png",
                "sample_url": "https://files.yande.re/sample/p1.jpg",
                "preview_url": "https://assets.yande.re/preview/p1.jpg",
                "width": 1200,
                "height": 1600,
                "score": 55,
            }
        ]
        yan = MoebooruProvider(site="yandere", base_url=self.base_url, rate_limit=0, base_backoff=0.0)

        res = await recover_pixiv_work(
            [gel_broken, dan, yan],
            666000,
            {0: md5_p0, 1: md5_p1},
            q_as_r18=True,
        )

        self.assertEqual(res.status, "ok")
        self.assertEqual(res.primary_site, "danbooru")
        # Gelbooru auth_required 记录到 errors 且只在 L1 报错一次（L2 不重复刷错）
        self.assertEqual(len(res.errors), 1)
        self.assertIn("auth_required", res.errors[0])

        self.assertEqual(len(res.refs), 2)
        by_page = {r["page"]: r for r in res.refs}
        self.assertEqual(by_page[0]["site"], "danbooru")
        self.assertEqual(by_page[1]["site"], "yandere")
        for ref in res.refs:
            rm = ref["raw_meta"]
            for key in ("file_url", "sample_url", "preview_url", "width", "height", "rating", "source_url", "md5"):
                self.assertIn(key, rm)
        # p0=s + p1=q (q_as_r18=True) -> 最严格 1
        self.assertEqual(res.merged_meta["xrestrict"], 1)

    async def test_multi_site_fallback_when_first_site_hits_cloudflare(self) -> None:
        self.dan_force = [
            (403, "<!DOCTYPE html><html>Cloudflare</html>", {"Content-Type": "text/html"})
        ]
        self.gel_handler_mode = "flat"
        self.gel_posts["source:*444555*"] = [
            {
                "id": 5501,
                "md5": "sbmd5",
                "rating": "safe",
                "tags": "1girl sky",
                "source": "https://www.pixiv.net/artworks/444555",
                "file_url": "https://safebooru.org/images/1/sbmd5.png",
                "sample_url": "https://safebooru.org/samples/1/sbmd5.jpg",
                "preview_url": "https://safebooru.org/thumbnails/1/sbmd5.jpg",
                "width": 800,
                "height": 600,
            }
        ]
        dan = Danbooru2Provider(base_url=self.base_url, rate_limit=0, base_backoff=0.0)
        sb = Gelbooru02Provider(site="safebooru", base_url=self.base_url, rate_limit=0, base_backoff=0.0)

        res = await recover_pixiv_work([dan, sb], 444555, {0: "other_local_md5"})
        self.assertEqual(res.status, "ok")
        self.assertEqual(res.primary_site, "safebooru")
        self.assertEqual(len(res.refs), 1)
        self.assertEqual(res.refs[0]["page"], 0)
        self.assertTrue(any("cloudflare" in e for e in res.errors))

    async def test_download_file_ssrf_atomic_html_and_size_limit(self) -> None:
        prov = MoebooruProvider(site="yandere", base_url=self.base_url, rate_limit=0, base_backoff=0.0)

        with tempfile.TemporaryDirectory(ignore_cleanup_errors=True) as td:
            td_path = Path(td)

            # 1. SSRF 默认严格拒绝回环/内网/非 http 协议
            for bad_url in (
                f"{self.base_url}/files/sample.png",
                "http://localhost/a.png",
                "http://127.0.0.1/a.png",
                "http://192.168.1.10/a.png",
                "http://10.0.0.1/a.png",
                "http://[::1]/a.png",
                "http://[::ffff:127.0.0.1]/a.png",
                "file:///C:/Windows/win.ini",
                "ftp://example.com/a.png",
            ):
                with self.assertRaises(BooruError, msg=f"should reject {bad_url}") as ctx:
                    await prov.download_file(bad_url, td_path / "blocked.png")
                self.assertEqual(ctx.exception.kind, "ssrf")
            self.assertFalse((td_path / "blocked.png").exists())

            # 2. 正常原子落盘（allow_local_test=True）
            dest = td_path / "sub" / "ok.png"
            out = await prov.download_file(f"{self.base_url}/files/sample.png", dest, allow_local_test=True)
            self.assertEqual(out, dest)
            self.assertTrue(dest.exists())
            self.assertEqual(dest.stat().st_size, 8 + 1024)
            self.assertEqual(list(dest.parent.glob("*.part")), [])
            file_reqs = [r for r in self.reqs if r["ep"] == "file_ok"]
            self.assertEqual(file_reqs[-1]["ua"], DEFAULT_USER_AGENT)
            self.assertEqual(file_reqs[-1]["referer"], f"{self.base_url}/")

            # 3. HTML/Cloudflare 响应拒绝落盘且无 .part 残留
            cf_dest = td_path / "cf.png"
            with self.assertRaises(BooruError) as ctx_cf:
                await prov.download_file(f"{self.base_url}/files/cf.png", cf_dest, allow_local_test=True)
            self.assertEqual(ctx_cf.exception.kind, "cloudflare")
            self.assertFalse(cf_dest.exists())
            self.assertEqual(list(td_path.glob("*.part")), [])

            # 4. 超过 max_bytes 拒绝并清理临时文件
            big_dest = td_path / "big.jpg"
            with self.assertRaises(BooruError) as ctx_big:
                await prov.download_file(
                    f"{self.base_url}/files/big.jpg",
                    big_dest,
                    max_bytes=1024,
                    allow_local_test=True,
                )
            self.assertEqual(ctx_big.exception.kind, "size_limit")
            self.assertFalse(big_dest.exists())
            self.assertEqual(list(td_path.glob("*.part")), [])


if __name__ == "__main__":
    unittest.main(verbosity=2)
