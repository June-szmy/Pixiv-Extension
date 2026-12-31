# -*- coding: utf-8 -*-
"""piext_booru（Danbooru2 协议适配器 + 绝版补全漏斗）单元测试。

用法：
  .venv\\Scripts\\python.exe tests\\test_booru_danbooru.py
  .venv\\Scripts\\python.exe -m unittest tests/test_booru_danbooru.py -v
"""
from __future__ import annotations

import base64
import json
import ssl
import sys
import time
import unittest
from pathlib import Path
from typing import Any

from aiohttp import web
from aiohttp.test_utils import TestServer

ROOT = Path(__file__).resolve().parents[1]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

import piext_booru  # noqa: E402
from piext_booru import (  # noqa: E402
    DEFAULT_USER_AGENT,
    IMPLEMENTED_SITES,
    SITE_PROFILES,
    BooruError,
    Danbooru2Provider,
    MoebooruProvider,
    default_ssl_context,
    get_enabled_providers,
    get_provider_by_site,
    normalize_booru_config,
    recover_pixiv_work,
)
from piext_booru.danbooru import _extract_page_hint  # noqa: E402


def _make_danbooru_post(
    post_id: int,
    *,
    pixiv_id: int | None = 12345678,
    md5: str = "aaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaa",
    rating: str = "s",
    source: str = "https://www.pixiv.net/artworks/12345678",
    artist: str = "sample_artist",
    copyright_tags: str = "original",
    character: str = "my_oc",
    general: str = "1girl solo blue_eyes",
    meta: str = "highres",
    score: int = 42,
    fav_count: int = 100,
) -> dict[str, Any]:
    return {
        "id": post_id,
        "pixiv_id": pixiv_id,
        "md5": md5,
        "rating": rating,
        "source": source,
        "tag_string_artist": artist,
        "tag_string_copyright": copyright_tags,
        "tag_string_character": character,
        "tag_string_general": general,
        "tag_string_meta": meta,
        "score": score,
        "fav_count": fav_count,
        "image_width": 1200,
        "image_height": 1800,
        "file_url": f"https://cdn.donmai.us/original/{md5}.png",
        "large_file_url": f"https://cdn.donmai.us/sample/{md5}.jpg",
        "preview_file_url": f"https://cdn.donmai.us/preview/{md5}.jpg",
        "created_at": "2024-05-01T12:00:00.000-04:00",
    }


class TestBooruConfigAndProfiles(unittest.TestCase):
    def test_profiles_and_defaults(self) -> None:
        self.assertEqual(
            IMPLEMENTED_SITES,
            ("danbooru", "yandere", "konachan", "gelbooru", "rule34", "safebooru"),
        )
        self.assertEqual(
            set(SITE_PROFILES.keys()),
            {"danbooru", "yandere", "konachan", "gelbooru", "rule34", "safebooru"},
        )
        for site_key in IMPLEMENTED_SITES:
            self.assertTrue(SITE_PROFILES[site_key]["implemented"])
        self.assertTrue(SITE_PROFILES["gelbooru"]["requires_auth"])
        self.assertTrue(SITE_PROFILES["rule34"]["requires_auth"])
        self.assertFalse(SITE_PROFILES["safebooru"]["requires_auth"])

        # 旧 config.json 缺 booru 字段时的向后兼容默认值
        bcfg = normalize_booru_config({"pixivcookie": "PHPSESSID=1_abc"})
        self.assertTrue(bcfg["enabled"])
        self.assertTrue(bcfg["q_as_r18"])
        self.assertEqual(
            bcfg["recovery_order"],
            ["danbooru", "yandere", "konachan", "gelbooru", "rule34", "safebooru"],
        )
        self.assertTrue(bcfg["sites"]["danbooru"]["enabled"])
        for other in ("yandere", "konachan", "gelbooru", "rule34", "safebooru"):
            self.assertFalse(bcfg["sites"][other]["enabled"])

    def test_normalize_direct_subdict_and_provider_factory(self) -> None:
        direct = normalize_booru_config(
            {
                "enabled": True,
                "q_as_r18": False,
                "recovery_order": ["yandere", "danbooru"],
                "sites": {
                    "danbooru": {
                        "enabled": True,
                        "base_url": "https://danbooru.donmai.us/",
                        "login": "tester",
                        "api_key": "secret123",
                        "rate_limit": 2.0,
                    },
                    "yandere": {"enabled": True},
                },
            }
        )
        self.assertFalse(direct["q_as_r18"])
        self.assertEqual(direct["recovery_order"][:2], ["yandere", "danbooru"])
        self.assertEqual(direct["sites"]["danbooru"]["base_url"], "https://danbooru.donmai.us")

        providers = get_enabled_providers({"booru": direct}, proxy="http://127.0.0.1:7890")
        self.assertEqual([p.site for p in providers], ["yandere", "danbooru"])
        self.assertIsInstance(providers[0], MoebooruProvider)
        self.assertIsInstance(providers[1], Danbooru2Provider)
        self.assertEqual(providers[1].site, "danbooru")
        self.assertEqual(providers[1].proxy, "http://127.0.0.1:7890")
        self.assertEqual(providers[1].login, "tester")
        self.assertEqual(providers[1].api_key, "secret123")

        # get_provider_by_site 可按站名构造（即使该站当前 enabled=False）
        sb = get_provider_by_site({"booru": direct}, "safebooru", proxy="http://127.0.0.1:7890")
        self.assertIsNotNone(sb)
        assert sb is not None
        self.assertEqual(sb.site, "safebooru")
        self.assertIsNone(get_provider_by_site({"booru": direct}, "unknown_site"))

        # 总开关关闭 -> 返回空列表
        disabled_providers = get_enabled_providers({"booru": {"enabled": False}})
        self.assertEqual(disabled_providers, [])

    def test_no_ssl_false_in_package(self) -> None:
        pkg_dir = ROOT / "piext_booru"
        for py_file in pkg_dir.glob("*.py"):
            content = py_file.read_text(encoding="utf-8")
            # 检查实际代码行不包含 ssl=False 参数调用
            code_lines = [
                ln for ln in content.splitlines() if not ln.lstrip().startswith("#")
            ]
            self.assertNotIn("ssl=False", "\n".join(code_lines), f"ssl=False found in {py_file}")

    def test_default_ssl_context_strict_verification(self) -> None:
        ctx = default_ssl_context()
        self.assertIsInstance(ctx, ssl.SSLContext)
        self.assertEqual(ctx.verify_mode, ssl.CERT_REQUIRED)
        self.assertTrue(ctx.check_hostname)

    def test_extract_page_hint_pid_mismatch_guard(self) -> None:
        self.assertEqual(
            _extract_page_hint(
                "https://i.pximg.net/img-original/img/2024/01/01/00/00/00/12345678_p2.png",
                expected_pid=12345678,
            ),
            2,
        )
        # source 中的 pid 与当前作品不一致时，不应落入 _pN 兜底误提页码
        self.assertIsNone(
            _extract_page_hint(
                "https://i.pximg.net/img-original/img/2024/01/01/00/00/00/99999999_p3.png",
                expected_pid=12345678,
            )
        )
        # 不含 pid 前缀的 _pN 文件名仍可正常提取
        self.assertEqual(
            _extract_page_hint("https://example.com/assets/illustration_p4.jpg", expected_pid=12345678),
            4,
        )


class TestDanbooruProviderAndRecovery(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self) -> None:
        self.requests_log: list[dict[str, Any]] = []
        self.posts_by_tag: dict[str, list[dict[str, Any]]] = {}
        self.commentaries_by_post: dict[str, list[dict[str, Any]]] = {}
        self.artists_by_name: dict[str, list[dict[str, Any]]] = {}
        self.force_responses: dict[str, list[tuple[int, str, dict[str, str]]]] = {}

        async def handle_posts(req: web.Request) -> web.Response:
            self.requests_log.append(
                {
                    "path": req.path,
                    "query": dict(req.query),
                    "ua": req.headers.get("User-Agent", ""),
                    "auth": req.headers.get("Authorization", ""),
                }
            )
            forced = self.force_responses.get("/posts.json")
            if forced:
                status, body, hdrs = forced.pop(0)
                return web.Response(status=status, text=body, headers=hdrs)
            tags = req.query.get("tags", "")
            items = self.posts_by_tag.get(tags, [])
            return web.json_response(items)

        async def handle_commentaries(req: web.Request) -> web.Response:
            self.requests_log.append({"path": req.path, "query": dict(req.query)})
            forced = self.force_responses.get("/artist_commentaries.json")
            if forced:
                status, body, hdrs = forced.pop(0)
                return web.Response(status=status, text=body, headers=hdrs)
            pid = req.query.get("search[post_id]", "")
            return web.json_response(self.commentaries_by_post.get(pid, []))

        async def handle_artists(req: web.Request) -> web.Response:
            self.requests_log.append({"path": req.path, "query": dict(req.query)})
            name = req.query.get("search[name]", "")
            return web.json_response(self.artists_by_name.get(name, []))

        app = web.Application()
        app.router.add_get("/posts.json", handle_posts)
        app.router.add_get("/artist_commentaries.json", handle_commentaries)
        app.router.add_get("/artists.json", handle_artists)
        self.server = TestServer(app)
        await self.server.start_server()
        self.base_url = str(self.server.make_url("")).rstrip("/")

    async def asyncTearDown(self) -> None:
        await self.server.close()

    def _make_provider(self, **kwargs: Any) -> Danbooru2Provider:
        defaults = {
            "base_url": self.base_url,
            "rate_limit": 0,  # 测试默认关闭间隔等待
            "base_backoff": 0.0,
            "max_retries": 3,
        }
        defaults.update(kwargs)
        return Danbooru2Provider(**defaults)

    async def test_danbooru_lookup_auth_and_headers(self) -> None:
        self.posts_by_tag["pixiv:12345678"] = [
            _make_danbooru_post(
                9001,
                pixiv_id=12345678,
                source="https://i.pximg.net/img-original/img/2024/01/01/00/00/00/12345678_p1.png",
            )
        ]
        prov = self._make_provider(login="alice", api_key="key999")
        posts = await prov.lookup_by_pixiv_id(12345678)

        self.assertEqual(len(posts), 1)
        p = posts[0]
        self.assertEqual(p.site, "danbooru")
        self.assertEqual(p.post_id, "9001")
        self.assertEqual(p.post_url, f"{self.base_url}/posts/9001")
        self.assertEqual(p.pixiv_id, 12345678)
        self.assertEqual(p.page_hint, 1)
        self.assertEqual(p.artist_names, ["sample_artist"])
        self.assertEqual(p.tags_by_group["copyright"], ["original"])
        self.assertEqual(p.tags_by_group["character"], ["my_oc"])
        self.assertEqual(p.tags_by_group["general"], ["1girl", "solo", "blue_eyes"])
        self.assertEqual(p.tags_by_group["meta"], ["highres"])

        # 验证 User-Agent 与 BasicAuth
        req = self.requests_log[-1]
        self.assertEqual(req["ua"], DEFAULT_USER_AGENT)
        expected_b64 = base64.b64encode(b"alice:key999").decode("ascii")
        self.assertEqual(req["auth"], f"Basic {expected_b64}")

        # 验证图片下载请求头
        hdrs = prov.image_headers()
        self.assertEqual(hdrs["User-Agent"], DEFAULT_USER_AGENT)
        self.assertEqual(hdrs["Referer"], f"{self.base_url}/")

    async def test_cloudflare_html_raises_booru_error(self) -> None:
        self.force_responses["/posts.json"] = [
            (
                403,
                "<!DOCTYPE html><html><head><title>Just a moment...</title></head><body>Cloudflare</body></html>",
                {"Content-Type": "text/html; charset=utf-8"},
            )
        ]
        prov = self._make_provider()
        with self.assertRaises(BooruError) as ctx:
            await prov.lookup_by_pixiv_id(111)
        self.assertEqual(ctx.exception.kind, "cloudflare")
        self.assertEqual(ctx.exception.status, 403)
        # Cloudflare HTML 不应盲目重试
        self.assertEqual(len(self.requests_log), 1)

    async def test_retry_on_429_and_5xx_then_succeed(self) -> None:
        self.force_responses["/posts.json"] = [
            (429, json.dumps({"message": "too many requests"}), {"Content-Type": "application/json"}),
            (502, json.dumps({"message": "bad gateway"}), {"Content-Type": "application/json"}),
        ]
        self.posts_by_tag["md5:deadbeef"] = [_make_danbooru_post(9002, md5="deadbeef")]

        prov = self._make_provider(max_retries=3, base_backoff=0.0)
        posts = await prov.lookup_by_md5("DEADBEEF")
        self.assertEqual(len(posts), 1)
        self.assertEqual(posts[0].post_id, "9002")
        self.assertEqual(len(self.requests_log), 3)

    async def test_retry_exhausted_raises_rate_limit(self) -> None:
        self.force_responses["/posts.json"] = [
            (429, "{}", {"Content-Type": "application/json"}),
            (429, "{}", {"Content-Type": "application/json"}),
            (429, "{}", {"Content-Type": "application/json"}),
        ]
        prov = self._make_provider(max_retries=2, base_backoff=0.0)
        with self.assertRaises(BooruError) as ctx:
            await prov.lookup_by_pixiv_id(999)
        self.assertEqual(ctx.exception.kind, "rate_limit")
        self.assertEqual(len(self.requests_log), 3)

    async def test_rate_limiter_enforces_interval(self) -> None:
        prov = self._make_provider(rate_limit=20.0)  # min interval = 0.05s
        t0 = time.monotonic()
        await prov.lookup_by_pixiv_id(1)
        await prov.lookup_by_pixiv_id(2)
        elapsed = time.monotonic() - t0
        self.assertGreaterEqual(elapsed, 0.04)

    async def test_commentary_and_artist_uid_lookup(self) -> None:
        self.commentaries_by_post["9001"] = [
            {
                "id": 50,
                "post_id": 9001,
                "original_title": "夏の海",
                "original_description": "描きました！",
                "translated_title": "Summer Sea",
                "translated_description": "I drew this!",
            }
        ]
        self.artists_by_name["sample_artist"] = [
            {
                "id": 77,
                "name": "sample_artist",
                "urls": [
                    {"url": "https://twitter.com/sample", "is_active": True},
                    {"url": "https://www.pixiv.net/users/889900", "is_active": False},
                ],
            }
        ]
        prov = self._make_provider()
        title, desc = await prov.fetch_commentary("9001")
        self.assertEqual(title, "夏の海")
        self.assertEqual(desc, "描きました！")

        uid = await prov.lookup_artist_pixiv_uid("sample_artist")
        self.assertEqual(uid, 889900)
        artist_reqs = [r for r in self.requests_log if r["path"] == "/artists.json"]
        self.assertTrue(artist_reqs)
        self.assertEqual(artist_reqs[-1]["query"].get("only"), "id,name,urls")

        # commentary 接口持续出错时不抛异常阻塞主流程
        self.force_responses["/artist_commentaries.json"] = [
            (500, "error", {"Content-Type": "text/plain"})
            for _ in range(4)
        ]
        t2, d2 = await prov.fetch_commentary("9001")
        self.assertEqual((t2, d2), ("", ""))

    async def test_recover_multipage_l1_plus_l2_and_metadata_merge(self) -> None:
        md5_p0 = "11111111111111111111111111111111"
        md5_p1 = "22222222222222222222222222222222"

        # L1 只命中 p0（有 _p0 来源提示），p1 缺失 pixiv_id 需要走 L2 MD5 补查
        self.posts_by_tag["pixiv:555000"] = [
            _make_danbooru_post(
                1001,
                pixiv_id=555000,
                md5=md5_p0,
                rating="g",
                source="https://i.pximg.net/img-original/img/2023/05/01/00/00/00/555000_p0.png",
                artist="kuro_sensei",
                general="1girl smile",
                score=50,
            )
        ]
        self.posts_by_tag[f"md5:{md5_p1}"] = [
            _make_danbooru_post(
                1002,
                pixiv_id=None,
                md5=md5_p1,
                rating="q",
                source="",
                artist="kuro_sensei",
                general="1girl swimsuit",
                score=80,
            )
        ]
        self.commentaries_by_post["1001"] = [
            {
                "post_id": 1001,
                "original_title": "水着まとめ",
                "original_description": "2枚セット",
            }
        ]
        self.artists_by_name["kuro_sensei"] = [
            {
                "name": "kuro_sensei",
                "urls": [{"url": "https://www.pixiv.net/member.php?id=334455", "is_active": True}],
            }
        ]

        prov = self._make_provider()
        res = await recover_pixiv_work(
            [prov],
            555000,
            {0: md5_p0, 1: md5_p1},
            q_as_r18=True,
            need_artist_uid=True,
        )

        self.assertEqual(res.status, "ok")
        self.assertEqual(res.primary_site, "danbooru")
        self.assertEqual(res.merged_meta["title"], "水着まとめ")
        self.assertEqual(res.merged_meta["description"], "2枚セット")
        self.assertEqual(res.merged_meta["artist_name"], "kuro_sensei")
        self.assertEqual(res.merged_meta["artist_uid"], 334455)
        # g + q，在 q_as_r18=True 时最严格为 1
        self.assertEqual(res.merged_meta["xrestrict"], 1)
        self.assertEqual(res.merged_meta["ai_type"], 0)

        tag_dict = dict(res.merged_meta["tags"])
        self.assertEqual(tag_dict["kuro_sensei"], "artist")
        self.assertEqual(tag_dict["swimsuit"], "general")
        self.assertEqual(tag_dict["smile"], "general")

        self.assertEqual(len(res.refs), 2)
        by_page = {r["page"]: r for r in res.refs}
        self.assertEqual(by_page[0]["external_id"], "1001")
        self.assertEqual(by_page[0]["match_method"], "pixiv_id")
        self.assertEqual(by_page[1]["external_id"], "1002")
        self.assertEqual(by_page[1]["match_method"], "md5")

        # q_as_r18=False 时 g + q 应映射为 0
        res_loose = await recover_pixiv_work(
            [prov],
            555000,
            {0: md5_p0, 1: md5_p1},
            q_as_r18=False,
            need_artist_uid=False,
        )
        self.assertEqual(res_loose.merged_meta["xrestrict"], 0)
        self.assertIsNone(res_loose.merged_meta["artist_uid"])

    async def test_recover_single_page_alignment_ai_and_r18g(self) -> None:
        # 本地图片被压缩导致 MD5 不匹配，且 source 仅为主页无 _p0，单页作品应自动对齐到 page=0
        self.posts_by_tag["pixiv:777000"] = [
            _make_danbooru_post(
                2001,
                pixiv_id=777000,
                md5="ffffffffffffffffffffffffffffffff",
                rating="e",
                source="https://www.pixiv.net/artworks/777000",
                general="1girl gore",
                meta="ai-generated highres",
            )
        ]
        prov = self._make_provider()
        res = await recover_pixiv_work(
            [prov],
            777000,
            {0: "00000000000000000000000000000000"},
            q_as_r18=True,
        )
        self.assertEqual(res.status, "ok")
        self.assertEqual(len(res.refs), 1)
        self.assertEqual(res.refs[0]["page"], 0)
        self.assertEqual(res.merged_meta["xrestrict"], 2)  # e + gore -> R-18G (2)
        self.assertEqual(res.merged_meta["ai_type"], 2)  # ai-generated -> 2

    async def test_recover_not_found_and_error_states(self) -> None:
        prov = self._make_provider()
        res_nf = await recover_pixiv_work([prov], 888888, {0: "abcdef0123456789"})
        self.assertEqual(res_nf.status, "not_found")
        self.assertEqual(res_nf.refs, [])
        self.assertIsNone(res_nf.merged_meta["xrestrict"])
        self.assertIsNone(res_nf.merged_meta["ai_type"])

        # 全部请求触发 Cloudflare -> status="error"
        self.force_responses["/posts.json"] = [
            (403, "<html>Cloudflare</html>", {"Content-Type": "text/html"}),
            (403, "<html>Cloudflare</html>", {"Content-Type": "text/html"}),
        ]
        res_err = await recover_pixiv_work([prov], 888888, {0: "abcdef0123456789"})
        self.assertEqual(res_err.status, "error")
        self.assertTrue(len(res_err.errors) >= 1)


if __name__ == "__main__":
    unittest.main(verbosity=2)
