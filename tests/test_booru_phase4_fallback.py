"""Phase 4 专项测试：SauceNAO L3 兜底、缓存与日配额、dHash 多页对齐及 HTTP 接线。

用法：
  .venv\\Scripts\\python.exe tests/test_booru_phase4_fallback.py
"""
from __future__ import annotations

import asyncio
import io
import json
import sys
import tempfile
import unittest
from datetime import datetime, timedelta, timezone
from pathlib import Path
from unittest.mock import patch

from aiohttp import web
from aiohttp.test_utils import TestClient, TestServer
from PIL import Image

ROOT = Path(__file__).resolve().parents[1]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

import piext_booru as booru  # noqa: E402
import piext_library as lib  # noqa: E402
import piext_offline as offline  # noqa: E402
import piext_sauce as sauce  # noqa: E402
import piext_web as webmod  # noqa: E402
import pixiv_watch as pw  # noqa: E402
from piext_booru import dhash as dhash_mod  # noqa: E402
from piext_booru import sauce_recovery as sr  # noqa: E402
from piext_booru.base import (  # noqa: E402
    BooruError,
    BooruProvider,
    ExternalPost,
    ProviderCapabilities,
)
from piext_booru.gelbooru import Gelbooru02Provider  # noqa: E402
from piext_booru.recovery import (  # noqa: E402
    _default_dhash_fetcher,
    recover_pixiv_work,
)

_SHANGHAI = timezone(timedelta(hours=8))


def _shanghai_day(ts: float) -> str:
    return datetime.fromtimestamp(ts, _SHANGHAI).strftime("%Y-%m-%d")


def _today() -> str:
    return datetime.now(_SHANGHAI).strftime("%Y-%m-%d")


class _StubProvider(BooruProvider):
    """不发网络的 BooruProvider，测试里按需注入返回值。"""

    def __init__(
        self,
        site: str = "danbooru",
        capabilities: ProviderCapabilities | None = None,
        base_url: str = "https://example.invalid",
    ) -> None:
        super().__init__(base_url=base_url, rate_limit=0.0, max_retries=0)
        self.site = site
        self.capabilities = capabilities or ProviderCapabilities()
        self.l1_posts: list[ExternalPost] = []
        self.md5_posts: dict[str, list[ExternalPost]] = {}
        self.search_results: dict[str, list[ExternalPost]] = {}
        self.search_error: Exception | None = None
        self.commentary: dict[str, tuple[str, str]] = {}
        self.calls: list[tuple] = []

    async def search_posts(self, tags, *, limit: int = 20, page: int = 1):
        tag_list = list(tags or [])
        self.calls.append(("search_posts", tag_list, int(limit), int(page)))
        if self.search_error is not None:
            raise self.search_error
        key = tag_list[0] if tag_list else ""
        return list(self.search_results.get(key, []))

    async def lookup_by_pixiv_id(self, pid: int):
        self.calls.append(("lookup_by_pixiv_id", int(pid)))
        return list(self.l1_posts)

    async def lookup_by_md5(self, md5: str):
        self.calls.append(("lookup_by_md5", str(md5)))
        return list(self.md5_posts.get(md5, []))

    async def fetch_commentary(self, post_id: str) -> tuple[str, str]:
        self.calls.append(("fetch_commentary", str(post_id)))
        return self.commentary.get(str(post_id), ("", ""))

    async def lookup_artist_pixiv_uid(self, artist_name: str) -> int | None:
        self.calls.append(("lookup_artist_pixiv_uid", str(artist_name)))
        return None


def _post(
    post_id: str = "900",
    site: str = "danbooru",
    *,
    pixiv_id: int | None = None,
    page_hint: int | None = None,
    rating: str = "g",
    tags_by_group: dict[str, list[str]] | None = None,
    artist_names: list[str] | None = None,
    preview_url: str = "",
    sample_url: str = "",
    post_url: str = "",
    commentary_title: str = "",
    commentary_body: str = "",
    md5: str = "",
    score: int | None = None,
) -> ExternalPost:
    return ExternalPost(
        site=site,
        post_id=str(post_id),
        post_url=post_url or f"https://{site}.example/posts/{post_id}",
        pixiv_id=pixiv_id,
        md5=md5,
        rating=rating,
        tags_by_group=tags_by_group or {},
        artist_names=artist_names or [],
        score=score,
        file_url=f"https://cdn.example/{post_id}.png",
        sample_url=sample_url,
        preview_url=preview_url or f"https://cdn.example/{post_id}_preview.jpg",
        source_url=f"https://www.pixiv.net/artworks/{pixiv_id}" if pixiv_id else "",
        commentary_title=commentary_title,
        commentary_body=commentary_body,
        page_hint=page_hint,
    )


def _pixiv_payload(
    pid: int = 1234567,
    *,
    title: str = "原日文标题",
    creator: str = "hist_artist",
    member_id: int = 88888,
    similarity: float = 95.0,
    index_name: str = "Pixiv Historical",
) -> dict:
    return {
        "header": {
            "status": 0,
            "account_type": "test",
            "short_remaining": 10,
            "long_remaining": 100,
            "short_limit": 4,
            "long_limit": 100,
            "results_returned": 1,
        },
        "results": [
            {
                "header": {
                    "similarity": f"{similarity:.1f}",
                    "index_id": 6,
                    "index_name": index_name,
                },
                "data": {
                    "title": title,
                    "member_name": creator,
                    "member_id": member_id,
                    "pixiv_id": pid,
                    "source": "",
                    "ext_urls": [f"https://www.pixiv.net/artworks/{pid}"],
                },
            }
        ],
    }


def _booru_payload(entries: list[dict]) -> dict:
    results = []
    for e in entries:
        results.append({
            "header": {
                "similarity": f"{float(e.get('similarity', 80.0)):.1f}",
                "index_id": int(e.get("index_id", 9)),
                "index_name": str(e.get("index_name") or "Danbooru"),
            },
            "data": {
                "title": str(e.get("title") or ""),
                "source": str(e.get("source") or ""),
                "ext_urls": list(e.get("ext_urls") or []),
            },
        })
    return {
        "header": {
            "status": 0,
            "account_type": "test",
            "short_remaining": 10,
            "long_remaining": 100,
            "short_limit": 4,
            "long_limit": 100,
            "results_returned": len(results),
        },
        "results": results,
    }


def _empty_result() -> dict:
    return sauce.parse_response({"header": {"status": 0}, "results": []}, 0, 10, True)


def _write_texture_png(path: Path, seed: int = 1, size: tuple[int, int] = (180, 180)) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    w, h = size
    im = Image.new("RGB", (w, h))
    px = [
        (
            (x * 37 + y * 17 + seed * 11) % 256,
            (x * 13 + y * 53 + seed * 29) % 256,
            (x * 71 + y * 29 + seed * 7) % 256,
        )
        for y in range(h)
        for x in range(w)
    ]
    im.putdata(px)
    im.save(path, "PNG")


def _write_bars_image(path: Path, values: tuple[int, ...], fmt: str = "PNG") -> None:
    """9 列竖向条纹图（每列 10px），用确定性的灰度差分得到可预期的 dHash。"""
    path.parent.mkdir(parents=True, exist_ok=True)
    w, h = len(values) * 10, 80
    im = Image.new("L", (w, h))
    px = []
    for _y in range(h):
        for x in range(w):
            idx = min(x // 10, len(values) - 1)
            px.append(values[idx])
    im.putdata(px)
    if fmt.upper() == "JPEG":
        im.save(path, "JPEG", quality=50)
    else:
        im.save(path, "PNG")


class TestSauceRecovery(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self) -> None:
        self._td = tempfile.TemporaryDirectory(ignore_cleanup_errors=True)
        self.tmp = Path(self._td.name)
        self._old_db = pw.DB_PATH
        pw.DB_PATH = self.tmp / "phase4.db"
        pw.db_init()
        self.cfg = {
            "saucenao": {
                "enabled": True,
                "api_key": "K" * 32,
                "min_similarity": 70,
                "recovery_daily_limit": 2,
            }
        }

    async def asyncTearDown(self) -> None:
        pw.DB_PATH = self._old_db
        self._td.cleanup()

    async def test_cache_reuse_zero_result_and_quota(self) -> None:
        calls: list[str] = []
        pixiv_result = sauce.parse_response(_pixiv_payload(), 70, 10, True)

        async def searcher_ok() -> dict:
            calls.append("ok")
            return pixiv_result

        async def searcher_zero() -> dict:
            calls.append("zero")
            return _empty_result()

        now = 1767000000
        key_a = "md5:" + "a" * 32
        key_z = "md5:" + "z" * 32
        conn = pw.db_connect()
        try:
            # 1) 首次真实请求成功：写缓存、used +1
            out1 = await sr.lookup_sauce_with_cache(
                self.cfg, conn, b"jpeg-bytes", None, key_a,
                now=now, searcher=searcher_ok,
            )
            self.assertEqual(out1.status, "ok")
            self.assertFalse(out1.cached)
            self.assertEqual(out1.used_today, 1)
            self.assertEqual(len(out1.result["hits"]), 1)
            self.assertEqual(len(calls), 1)

            # 2) 同 key 直接复用缓存，不再调接口
            out2 = await sr.lookup_sauce_with_cache(
                self.cfg, conn, b"jpeg-bytes", None, key_a,
                now=now, searcher=searcher_ok,
            )
            self.assertTrue(out2.cached)
            self.assertEqual(out2.status, "ok")
            self.assertEqual(out2.used_today, 1)
            self.assertEqual(len(calls), 1)
            self.assertIn("缓存", out2.reason)

            # 3) 零结果也缓存：只消耗一次额度
            out3 = await sr.lookup_sauce_with_cache(
                self.cfg, conn, b"jpeg-bytes", None, key_z,
                now=now, searcher=searcher_zero,
            )
            self.assertEqual(out3.status, "ok")
            self.assertFalse(out3.cached)
            self.assertEqual(out3.used_today, 2)
            self.assertEqual(out3.result["hits"], [])
            self.assertEqual(len(calls), 2)

            out4 = await sr.lookup_sauce_with_cache(
                self.cfg, conn, b"jpeg-bytes", None, key_z,
                now=now, searcher=searcher_zero,
            )
            self.assertTrue(out4.cached)
            self.assertEqual(out4.result["hits"], [])
            self.assertEqual(out4.used_today, 2)
            self.assertEqual(len(calls), 2)

            # 4) 当日额度已满仍可复用已有缓存
            out5 = await sr.lookup_sauce_with_cache(
                self.cfg, conn, b"jpeg-bytes", None, key_a,
                now=now, searcher=searcher_ok,
            )
            self.assertTrue(out5.cached)
            self.assertEqual(out5.used_today, 2)
            self.assertEqual(len(calls), 2)

            # 5) 新 key 在额度满时熔断，不调接口
            out6 = await sr.lookup_sauce_with_cache(
                self.cfg, conn, b"jpeg-bytes", None, "md5:" + "b" * 32,
                now=now, searcher=searcher_ok,
            )
            self.assertEqual(out6.status, "skipped")
            self.assertIn("2/2", out6.reason)
            self.assertEqual(len(calls), 2)

            snap = sr.get_quota_snapshot(conn, self.cfg, now=now)
            self.assertEqual(snap["used_today"], 2)
            self.assertEqual(snap["daily_limit"], 2)
            self.assertEqual(snap["day"], _shanghai_day(now))
        finally:
            conn.close()

    async def test_quota_breaker_gates_and_l3_does_not_block_l1_l2(self) -> None:
        now = 1767000000
        day = _shanghai_day(now)
        calls: list[int] = []

        async def searcher() -> dict:
            calls.append(1)
            return _empty_result()

        conn = pw.db_connect()
        try:
            conn.execute(
                "INSERT INTO sauce_recovery_usage(day, used, updated_at) VALUES(?,?,?)",
                (day, 2, now),
            )
            conn.commit()

            out = await sr.lookup_sauce_with_cache(
                self.cfg, conn, b"jpeg", None, "pid:1",
                now=now, searcher=searcher,
            )
            self.assertEqual(out.status, "skipped")
            self.assertIn("2/2", out.reason)
            self.assertEqual(calls, [])

            cfg0 = {"saucenao": {**self.cfg["saucenao"], "recovery_daily_limit": 0}}
            out0 = await sr.lookup_sauce_with_cache(
                cfg0, conn, b"jpeg", None, "pid:2", now=now, searcher=searcher,
            )
            self.assertEqual(out0.status, "skipped")
            self.assertIn("0", out0.reason)
            self.assertEqual(calls, [])

            cfg_disabled = {"saucenao": {**self.cfg["saucenao"], "enabled": False}}
            out_dis = await sr.lookup_sauce_with_cache(
                cfg_disabled, conn, b"jpeg", None, "pid:3", now=now, searcher=searcher,
            )
            self.assertEqual(out_dis.status, "skipped")
            self.assertIn("未启用", out_dis.reason)
            self.assertEqual(calls, [])

            cfg_no_key = {"saucenao": {**self.cfg["saucenao"], "api_key": ""}}
            out_key = await sr.lookup_sauce_with_cache(
                cfg_no_key, conn, b"jpeg", None, "pid:4", now=now, searcher=searcher,
            )
            self.assertEqual(out_key.status, "skipped")
            self.assertIn("API Key", out_key.reason)
            self.assertEqual(calls, [])

            cfg_bad_limit = {"saucenao": {**self.cfg["saucenao"], "recovery_daily_limit": 9999}}
            self.assertEqual(sauce.load_cfg(cfg_bad_limit)["recovery_daily_limit"], 1000)
            self.assertEqual(sauce.load_cfg({"saucenao": {"recovery_daily_limit": -5}})["recovery_daily_limit"], 0)
            self.assertEqual(sauce.load_cfg({})["recovery_daily_limit"], 50)
        finally:
            conn.close()

        # L1 命中时 L3 绝不触发、额度不消耗
        provider = _StubProvider("danbooru", ProviderCapabilities(supports_pixiv_id=True))
        provider.l1_posts = [_post("900", "danbooru", pixiv_id=1234567)]
        lookup_calls: list[int] = []

        async def lookup_should_not_run():
            lookup_calls.append(1)
            return sr.SauceOutcome(status="skipped", reason="不该被调用")

        res = await recover_pixiv_work(
            [provider], 1234567, {},
            use_saucenao=True, sauce_lookup=lookup_should_not_run,
        )
        self.assertEqual(res.status, "ok")
        self.assertEqual(res.primary_site, "danbooru")
        self.assertEqual(lookup_calls, [])
        self.assertTrue(res.sauce.get("requested"))
        self.assertFalse(res.sauce.get("executed"))
        self.assertEqual(len(res.refs), 1)

        # L1/L2 全空时 L3 skipped 不影响恢复流程：返回 not_found 且带原因
        provider2 = _StubProvider("danbooru", ProviderCapabilities())

        async def lookup_skipped():
            return sr.SauceOutcome(
                status="skipped",
                reason="SauceNAO 每日兜底额度已用完（已用/上限 2/2），跳过 L3",
                used_today=2,
                daily_limit=2,
            )

        res2 = await recover_pixiv_work(
            [provider2], 1234567, {},
            use_saucenao=True, sauce_lookup=lookup_skipped,
        )
        self.assertEqual(res2.status, "not_found")
        self.assertEqual(res2.refs, [])
        self.assertEqual(res2.errors, [])
        self.assertTrue(res2.sauce.get("executed"))
        self.assertEqual(res2.sauce.get("status"), "skipped")
        self.assertIn("2/2", res2.sauce.get("reason", ""))
        self.assertEqual(res2.sauce.get("used_today"), 2)
        self.assertEqual(res2.sauce.get("daily_limit"), 2)

    async def test_pixiv_historical_backfill_and_apply_external_meta(self) -> None:
        provider = _StubProvider("danbooru", ProviderCapabilities())
        parsed = sauce.parse_response(_pixiv_payload(), 70, 10, True)
        hit = parsed["hits"][0]
        self.assertEqual(hit["ext_urls"], ["https://www.pixiv.net/artworks/1234567"])
        self.assertIn("raw_source", hit)
        self.assertEqual(hit["raw_source"], "")
        self.assertEqual(hit["member_id"], 88888)

        async def lookup():
            return sr.SauceOutcome(
                status="ok", result=parsed, used_today=1, daily_limit=50,
            )

        res = await recover_pixiv_work(
            [provider], 1234567, {},
            use_saucenao=True, sauce_lookup=lookup,
        )
        self.assertEqual(res.status, "ok")
        self.assertEqual(res.primary_site, "saucenao")
        self.assertEqual(res.merged_meta["title"], "原日文标题")
        self.assertEqual(res.merged_meta["artist_name"], "hist_artist")
        self.assertEqual(res.merged_meta["artist_uid"], 88888)
        self.assertIsNone(res.merged_meta["xrestrict"])
        self.assertIsNone(res.merged_meta["ai_type"])
        self.assertEqual(res.merged_meta["tags"], [])
        self.assertEqual(len(res.refs), 1)
        ref = res.refs[0]
        self.assertEqual(ref["site"], "pixiv")
        self.assertEqual(ref["external_id"], "1234567")
        self.assertEqual(ref["external_url"], "https://www.pixiv.net/artworks/1234567")
        self.assertEqual(ref["match_method"], "saucenao")
        self.assertEqual(ref["confidence"], 0.95)
        self.assertEqual(ref["raw_meta"]["sauce_similarity"], 95.0)
        self.assertEqual(ref["raw_meta"]["sauce_index_name"], "Pixiv Historical")
        self.assertEqual(
            ref["raw_meta"]["sauce_url"], "https://www.pixiv.net/artworks/1234567"
        )

        # apply_external_meta 落库效果
        root = self.tmp / "archive"
        _write_texture_png(root / "hist_artist" / "1234567_p0_original.png", seed=3)
        lib.scan(root)
        lib.mark_source_status(1234567, "deleted", root)
        conn = pw.db_connect()
        try:
            saved = lib.save_external_refs(conn, 1234567, res.refs)
            self.assertEqual(saved, 1)
            applied = lib.apply_external_meta(
                conn, 1234567, res.merged_meta, res.primary_site, status=res.status,
            )
            self.assertEqual(applied["skipped_reason"], "")
            self.assertIn("title", applied["updated_fields"])
            self.assertIn("uid", applied["updated_fields"])
            w = conn.execute(
                "SELECT title, uid, meta_source, ext_status FROM library_work WHERE pid=?",
                (1234567,),
            ).fetchone()
            self.assertEqual(w["title"], "原日文标题")
            self.assertEqual(w["uid"], 88888)
            self.assertEqual(w["meta_source"], "saucenao")
            self.assertEqual(w["ext_status"], "ok")
            ar = conn.execute(
                "SELECT name FROM library_artist WHERE folder=?", ("hist_artist",)
            ).fetchone()
            self.assertEqual(ar["name"], "hist_artist")
            db_refs = lib.get_external_refs(conn, 1234567)
            self.assertEqual(len(db_refs), 1)
            self.assertEqual(db_refs[0]["site"], "pixiv")
            self.assertEqual(db_refs[0]["match_method"], "saucenao")
        finally:
            conn.close()

    async def test_saucenao_booru_links_refetch_full_posts(self) -> None:
        dan = _StubProvider("danbooru", ProviderCapabilities(supports_commentary=True))
        yan = _StubProvider("yandere", ProviderCapabilities())
        dan_post = _post(
            "555", "danbooru",
            post_url="https://danbooru.donmai.us/posts/555",
            rating="e",
            tags_by_group={
                "artist": ["artist_a"],
                "copyright": ["copyright_a"],
                "character": ["char_a"],
                "general": ["general_a", "ai-generated"],
                "meta": ["highres"],
            },
            artist_names=["artist_a"],
            commentary_title="日文标题",
            commentary_body="日文简介",
            md5="f" * 32,
            score=77,
        )
        yan_post = _post(
            "777", "yandere",
            post_url="https://yande.re/post/show/777",
            rating="g",
            tags_by_group={"general": ["1girl", "general_a"]},
            score=12,
        )
        dan.search_results = {"id:555": [dan_post]}
        yan.search_results = {"id:777": [yan_post]}

        parsed = sauce.parse_response(
            _booru_payload([
                {
                    "similarity": 88.0,
                    "index_name": "Danbooru",
                    "title": "Danbooru post title",
                    "ext_urls": ["https://danbooru.donmai.us/posts/555"],
                },
                {
                    "similarity": 81.0,
                    "index_name": "Yande.re",
                    "title": "Yande post title",
                    "ext_urls": ["https://yande.re/post/show/777"],
                },
            ]),
            0, 10, True,
        )

        async def lookup():
            return sr.SauceOutcome(
                status="ok", result=parsed, used_today=3, daily_limit=50,
            )

        res = await recover_pixiv_work(
            [dan, yan], 999999, {},
            use_saucenao=True, sauce_lookup=lookup,
        )
        self.assertEqual(res.status, "ok")
        self.assertEqual(res.primary_site, "danbooru")
        self.assertEqual(res.sauce["status"], "ok")
        self.assertTrue(res.sauce["executed"])
        self.assertTrue(res.sauce["found"])
        self.assertEqual(res.sauce["used_today"], 3)

        self.assertIn(("search_posts", ["id:555"], 1, 1), dan.calls)
        self.assertIn(("search_posts", ["id:777"], 1, 1), yan.calls)

        self.assertEqual(res.merged_meta["title"], "日文标题")
        self.assertEqual(res.merged_meta["description"], "日文简介")
        self.assertEqual(res.merged_meta["xrestrict"], 1)
        self.assertEqual(res.merged_meta["ai_type"], 2)
        tag_map = {t: c for t, c in res.merged_meta["tags"]}
        self.assertEqual(tag_map["artist_a"], "artist")
        self.assertEqual(tag_map["copyright_a"], "copyright")
        self.assertEqual(tag_map["char_a"], "character")
        self.assertEqual(tag_map["general_a"], "general")
        self.assertEqual(tag_map["highres"], "meta")

        refs = {r["site"]: r for r in res.refs}
        self.assertEqual(set(refs), {"danbooru", "yandere"})
        dref = refs["danbooru"]
        self.assertEqual(dref["external_id"], "555")
        self.assertEqual(dref["match_method"], "saucenao")
        self.assertEqual(dref["confidence"], 0.88)
        self.assertIsNone(dref["page"])
        self.assertEqual(dref["raw_meta"]["sauce_similarity"], 88.0)
        self.assertEqual(dref["raw_meta"]["sauce_index_name"], "Danbooru")
        self.assertEqual(
            dref["raw_meta"]["sauce_url"], "https://danbooru.donmai.us/posts/555"
        )
        self.assertEqual(dref["raw_meta"]["commentary_title"], "日文标题")
        self.assertEqual(dref["raw_meta"]["tags_by_group"]["artist"], ["artist_a"])

        yref = refs["yandere"]
        self.assertEqual(yref["external_id"], "777")
        self.assertEqual(yref["match_method"], "saucenao")
        self.assertEqual(yref["confidence"], 0.81)
        self.assertEqual(yref["raw_meta"]["sauce_index_name"], "Yande.re")

    async def test_l3_booru_fetch_failure_keeps_other_sources(self) -> None:
        dan = _StubProvider("danbooru", ProviderCapabilities())
        dan.search_error = BooruError("http", "boom", site="danbooru")
        yan = _StubProvider("yandere", ProviderCapabilities())
        yan.search_results = {
            "id:778": [_post("778", "yandere", tags_by_group={"general": ["1girl"]})]
        }
        parsed = sauce.parse_response(
            _booru_payload([
                {
                    "similarity": 90.0,
                    "index_name": "Danbooru",
                    "ext_urls": ["https://danbooru.donmai.us/posts/556"],
                },
                {
                    "similarity": 85.0,
                    "index_name": "Yande.re",
                    "ext_urls": ["https://yande.re/post/show/778"],
                },
            ]),
            0, 10, True,
        )

        async def lookup():
            return sr.SauceOutcome(status="ok", result=parsed, used_today=1, daily_limit=50)

        res = await recover_pixiv_work(
            [dan, yan], 111111, {},
            use_saucenao=True, sauce_lookup=lookup,
        )
        self.assertEqual(res.status, "ok")
        self.assertEqual(res.primary_site, "yandere")
        self.assertEqual([r["site"] for r in res.refs], ["yandere"])
        self.assertTrue(any("danbooru(sauce:id:556)" in e for e in res.errors), res.errors)
        self.assertTrue(res.sauce["found"])

    async def test_l3_error_does_not_break_existing_l1_result(self) -> None:
        provider = _StubProvider("danbooru", ProviderCapabilities(supports_pixiv_id=True))
        provider.l1_posts = [_post("901", "danbooru", pixiv_id=1234567)]

        async def lookup():
            return sr.SauceOutcome(status="error", reason="SauceNAO 检索失败：timeout")

        res = await recover_pixiv_work(
            [provider], 1234567, {},
            use_saucenao=True, sauce_lookup=lookup,
        )
        self.assertEqual(res.status, "ok")
        self.assertEqual(res.primary_site, "danbooru")
        self.assertEqual(res.errors, [])
        self.assertEqual(len(res.refs), 1)

    async def test_sauce_callback_exception_is_recorded_not_raised(self) -> None:
        provider = _StubProvider("danbooru", ProviderCapabilities())

        async def lookup():
            raise RuntimeError("callback boom")

        res = await recover_pixiv_work(
            [provider], 222222, {},
            use_saucenao=True, sauce_lookup=lookup,
        )
        self.assertEqual(res.status, "error")
        self.assertEqual(res.sauce["status"], "error")
        self.assertIn("callback boom", res.sauce["reason"])
        self.assertTrue(any("SauceNAO" in e for e in res.errors))


class TestDhashAndLibrary(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self) -> None:
        self._td = tempfile.TemporaryDirectory(ignore_cleanup_errors=True)
        self.tmp = Path(self._td.name)
        self._old_db = pw.DB_PATH
        pw.DB_PATH = self.tmp / "phase4_dhash.db"
        pw.db_init()

    async def asyncTearDown(self) -> None:
        pw.DB_PATH = self._old_db
        self._td.cleanup()

    async def test_pure_pillow_dhash_and_hamming(self) -> None:
        png = self.tmp / "a.png"
        jpg = self.tmp / "a.jpg"
        b_png = self.tmp / "b.png"
        inc = (0, 30, 60, 90, 120, 150, 180, 210, 240)
        dec = (240, 210, 180, 150, 120, 90, 60, 30, 0)
        _write_bars_image(png, inc)
        _write_bars_image(jpg, inc, "JPEG")
        _write_bars_image(b_png, dec)

        da = dhash_mod.compute_file_dhash(png)
        db = dhash_mod.compute_file_dhash(b_png)
        dj = dhash_mod.compute_file_dhash(jpg)
        self.assertEqual(len(da), 16)
        self.assertEqual(da, da.lower())
        int(da, 16)
        self.assertEqual(da, "0" * 16)
        self.assertEqual(db, "f" * 16)
        self.assertEqual(dhash_mod.hamming_dhash(da, da), 0)
        self.assertEqual(dhash_mod.hamming_dhash(da, db), 64)
        self.assertLessEqual(dhash_mod.hamming_dhash(da, dj), dhash_mod.DHASH_MAX_DISTANCE)
        self.assertEqual(lib.compute_file_dhash(png), da)
        self.assertEqual(lib.compute_file_dhash(self.tmp / "missing.png"), "")
        self.assertIsNone(dhash_mod.hamming_dhash("", da))
        self.assertIsNone(dhash_mod.hamming_dhash("xyz", da))
        self.assertIsNone(dhash_mod.hamming_dhash(da, None))
        self.assertEqual(dhash_mod.DHASH_MAX_DISTANCE, 10)

    async def test_ensure_work_dhash_record_external_image_and_reload_reset(self) -> None:
        root = self.tmp / "archive"
        p0 = root / "777" / "777001_p0_original.png"
        p1 = root / "777" / "777001_p1_original.png"
        _write_texture_png(p0, seed=1)
        _write_texture_png(p1, seed=2)
        lib.scan(root)

        conn = pw.db_connect()
        try:
            dmap = lib.ensure_work_dhash(conn, root, 777001)
            self.assertEqual(set(dmap), {0, 1})
            self.assertEqual(dmap[0], lib.compute_file_dhash(p0))
            self.assertEqual(dmap[1], lib.compute_file_dhash(p1))
            row0 = conn.execute(
                "SELECT phash FROM library_image WHERE pid=? AND page=0", (777001,)
            ).fetchone()
            self.assertEqual(row0["phash"], dmap[0])

            # 首图转 JPEG + 缓存键
            jpeg, cache_key = offline._sauce_inputs_sync(root, 777001)
            self.assertTrue(jpeg.startswith(b"\xff\xd8"))
            self.assertEqual(cache_key, f"md5:{lib.compute_file_md5(p0)}")
            with Image.open(io.BytesIO(jpeg)) as im:
                self.assertEqual(im.format, "JPEG")
                self.assertLessEqual(max(im.size), 1600)

            # record_external_image 落 phash
            p2 = root / "777" / "777001_p2_original.png"
            _write_texture_png(p2, seed=3)
            rec = lib.record_external_image(
                conn, root, 777001, 2, p2,
                site="danbooru", source_url="https://cdn.example/p2.png",
            )
            self.assertTrue(rec["recorded"])
            self.assertEqual(rec["phash"], lib.compute_file_dhash(p2))
            row2 = conn.execute(
                "SELECT phash, md5 FROM library_image WHERE pid=? AND page=2", (777001,)
            ).fetchone()
            self.assertEqual(row2["phash"], rec["phash"])
            self.assertEqual(row2["md5"], rec["md5"])
        finally:
            conn.close()

        # 换图后 reload 同步清空 md5 与 phash
        _write_texture_png(p0, seed=40)
        lib.reload_work(root, 777001)
        conn = pw.db_connect()
        try:
            row0 = conn.execute(
                "SELECT md5, phash FROM library_image WHERE pid=? AND page=0", (777001,)
            ).fetchone()
            self.assertEqual(row0["md5"], "")
            self.assertEqual(row0["phash"], "")
            row1 = conn.execute(
                "SELECT phash FROM library_image WHERE pid=? AND page=1", (777001,)
            ).fetchone()
            self.assertEqual(row1["phash"], "")  # reload 同步清空所有页的 phash
            dmap2 = lib.ensure_work_dhash(conn, root, 777001)
            self.assertEqual(dmap2[0], lib.compute_file_dhash(p0))
            self.assertEqual(dmap2[1], dmap[1])
            self.assertNotEqual(dmap2[0], dmap[0])
        finally:
            conn.close()

    async def test_dhash_multipage_alignment_and_mismatch_threshold(self) -> None:
        root = self.tmp / "pages"
        inc = (0, 30, 60, 90, 120, 150, 180, 210, 240)
        dec = (240, 210, 180, 150, 120, 90, 60, 30, 0)
        alt = (0, 240, 0, 240, 0, 240, 0, 240, 0)
        patterns = [inc, dec, alt]
        local_hash: dict[int, str] = {}
        variant_hash: dict[int, str] = {}
        for i, pat in enumerate(patterns):
            png = root / f"local_p{i}.png"
            jpg = root / f"variant_p{i}.jpg"
            _write_bars_image(png, pat)
            _write_bars_image(jpg, pat, "JPEG")
            local_hash[i] = dhash_mod.compute_file_dhash(png)
            variant_hash[i] = dhash_mod.compute_file_dhash(jpg)
            dist = dhash_mod.hamming_dhash(local_hash[i], variant_hash[i])
            self.assertIsNotNone(dist)
            self.assertLessEqual(dist, dhash_mod.DHASH_MAX_DISTANCE)

        provider = _StubProvider(
            "danbooru", ProviderCapabilities(supports_pixiv_id=True)
        )
        provider.l1_posts = [
            _post("105", "danbooru", pixiv_id=424242),
            _post("103", "danbooru", pixiv_id=424242),
            _post("102", "danbooru", pixiv_id=424242),
            _post("101", "danbooru", pixiv_id=424242),
        ]
        remote_map = {
            "101": variant_hash[2],
            "102": variant_hash[0],
            "103": variant_hash[1],
            "105": variant_hash[0],
        }

        async def fetcher(_provider, post: ExternalPost) -> str:
            return remote_map[post.post_id]

        res = await recover_pixiv_work(
            [provider],
            424242,
            {0: "a" * 32, 1: "b" * 32, 2: "c" * 32},
            local_pages_dhash=local_hash,
            dhash_fetcher=fetcher,
            dhash_threshold=10,
        )
        self.assertEqual(res.status, "ok")
        refs = {r["external_id"]: r for r in res.refs}
        self.assertEqual(set(refs), {"101", "102", "103", "105"})
        self.assertEqual(refs["102"]["page"], 0)
        self.assertEqual(refs["103"]["page"], 1)
        self.assertEqual(refs["101"]["page"], 2)
        for pid_str, page in (("102", 0), ("103", 1), ("101", 2)):
            ref = refs[pid_str]
            self.assertEqual(ref["match_method"], "phash")
            dist = ref["raw_meta"]["phash_distance"]
            self.assertEqual(dist, dhash_mod.hamming_dhash(local_hash[page], variant_hash[page]))
            self.assertEqual(
                ref["confidence"],
                round(max(0.5, 1.0 - (dist / 64.0)), 3),
            )
        # 同页重复命中只配一页，另一条保持未配对
        self.assertIsNone(refs["105"]["page"])
        self.assertEqual(refs["105"]["match_method"], "pixiv_id")
        self.assertNotIn("phash_distance", refs["105"]["raw_meta"])

        # 距离超阈值不误配
        provider2 = _StubProvider(
            "danbooru", ProviderCapabilities(supports_pixiv_id=True)
        )
        provider2.l1_posts = [_post("201", "danbooru", pixiv_id=424242)]

        async def far_fetcher(_provider, _post) -> str:
            return "f" * 16

        res2 = await recover_pixiv_work(
            [provider2],
            424242,
            {0: "a" * 32, 1: "b" * 32},
            local_pages_dhash={0: "0" * 16, 1: "0" * 14 + "ff"},
            dhash_fetcher=far_fetcher,
            dhash_threshold=10,
        )
        self.assertEqual(res2.status, "ok")
        ref2 = res2.refs[0]
        self.assertIsNone(ref2["page"])
        self.assertEqual(ref2["match_method"], "pixiv_id")
        self.assertNotIn("phash_distance", ref2["raw_meta"])

    async def test_dhash_alignment_skips_ambiguous_tied_pages(self) -> None:
        # 真实样例风险：多页本地 dHash 相同（如 127014240 的 1/2/4 页都是
        # f2607071f130f0cc），未带页码的 Booru 命中 preview dHash 也相同。
        # 最小距离并列时该命中必须整条跳过，不能随机配到其中一页。
        tied_hash = "f2607071f130f0cc"
        provider = _StubProvider(
            "danbooru", ProviderCapabilities(supports_pixiv_id=True)
        )
        provider.l1_posts = [
            _post("301", "danbooru", pixiv_id=127014240),
            _post("302", "danbooru", pixiv_id=127014240),
        ]

        async def tied_fetcher(_provider, _post) -> str:
            return tied_hash

        res = await recover_pixiv_work(
            [provider],
            127014240,
            {0: "a" * 32, 1: "b" * 32, 2: "c" * 32},
            local_pages_dhash={0: tied_hash, 1: tied_hash, 2: tied_hash},
            dhash_fetcher=tied_fetcher,
            dhash_threshold=10,
        )
        self.assertEqual(res.status, "ok")
        refs = {r["external_id"]: r for r in res.refs}
        self.assertEqual(set(refs), {"301", "302"})
        for pid_str in ("301", "302"):
            ref = refs[pid_str]
            self.assertIsNone(ref["page"], f"{pid_str} 不应被误配页码")
            self.assertEqual(ref["match_method"], "pixiv_id")
            self.assertNotIn("phash_distance", ref["raw_meta"])


class TestParseBooruLink(unittest.TestCase):
    def test_parse_booru_link_and_mask(self) -> None:
        self.assertEqual(sr.SAUCE_RECOVERY_MASK, 0x01001260)
        self.assertEqual(sr.SAUCE_RECOVERY_MASK, 16781920)
        self.assertEqual(booru.SAUCE_RECOVERY_MASK, 0x01001260)
        self.assertEqual(sr.DEFAULT_RECOVERY_DAILY_LIMIT, 50)

        cases = [
            ("https://danbooru.donmai.us/posts/123", ("danbooru", 123)),
            ("https://danbooru.donmai.us/posts/124?q=x", ("danbooru", 124)),
            ("https://www.danbooru.donmai.us/post/show/125/legacy", ("danbooru", 125)),
            ("https://yande.re/post/show/789", ("yandere", 789)),
            ("https://konachan.com/post/show/321", ("konachan", 321)),
            ("https://konachan.net/post/show/322", ("konachan", 322)),
            (
                "https://gelbooru.com/index.php?page=post&s=view&id=111",
                ("gelbooru", 111),
            ),
            (
                "https://rule34.xxx/index.php?page=post&s=view&id=222",
                ("rule34", 222),
            ),
            (
                "https://safebooru.org/index.php?page=post&s=view&id=333",
                ("safebooru", 333),
            ),
        ]
        for url, expected in cases:
            with self.subTest(url=url):
                self.assertEqual(sr.parse_booru_link(url), expected)

        negatives = [
            "",
            "not a url",
            "https://www.pixiv.net/artworks/1234567",
            "https://x.com/i/status/1",
            "https://gelbooru.com/index.php?page=post&s=list&id=111",
            "https://gelbooru.com/index.php?page=post&s=view&id=abc",
            "https://danbooru.donmai.us/posts/0",
            "https://example.com/posts/123",
            "ftp://danbooru.donmai.us/posts/123",
        ]
        for url in negatives:
            with self.subTest(url=url):
                self.assertIsNone(sr.parse_booru_link(url))


class TestWebPhase4(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self) -> None:
        self._td = tempfile.TemporaryDirectory(ignore_cleanup_errors=True)
        self.tmp = Path(self._td.name)
        self._old_config = webmod.CONFIG_PATH
        self._old_db = pw.DB_PATH
        self.cfg_path = self.tmp / "config.json"
        self.cfg_path.write_text("{}", encoding="utf-8")
        webmod.CONFIG_PATH = self.cfg_path
        pw.DB_PATH = self.tmp / "phase4_web.db"
        pw.db_init()

        app = web.Application()
        app.router.add_get("/api/templates", webmod.h_get_templates)
        app.router.add_get("/api/saucenao", webmod.h_get_saucenao)
        app.router.add_post("/api/saucenao", webmod.h_set_saucenao)
        self.client = TestClient(TestServer(app))
        await self.client.start_server()

    async def asyncTearDown(self) -> None:
        await self.client.close()
        webmod.CONFIG_PATH = self._old_config
        pw.DB_PATH = self._old_db
        self._td.cleanup()

    async def test_templates_booru_placeholders_and_saucenao_recovery_fields(self) -> None:
        r = await self.client.get("/api/templates")
        self.assertEqual(r.status, 200)
        tdata = await r.json()
        self.assertIn("booru_placeholders", tdata)
        tokens = {item["token"] for item in tdata["booru_placeholders"]}
        self.assertEqual(
            tokens,
            {"{Site}", "{PostId}", "{Artist}", "{Rating}", "{Score}", "{Tags}", "{Url}"},
        )
        self.assertIn("sauce_placeholders", tdata)

        r = await self.client.get("/api/saucenao")
        self.assertEqual(r.status, 200)
        sdata = await r.json()
        self.assertEqual(sdata["recovery_daily_limit"], 50)
        self.assertEqual(sdata["recovery_used_today"], 0)

        conn = pw.db_connect()
        try:
            conn.execute(
                "INSERT INTO sauce_recovery_usage(day, used, updated_at) VALUES(?,?,?)",
                (_today(), 3, 1767000000),
            )
            conn.commit()
        finally:
            conn.close()

        r = await self.client.get("/api/saucenao")
        sdata = await r.json()
        self.assertEqual(sdata["recovery_used_today"], 3)

        r = await self.client.post("/api/saucenao", json={"recovery_daily_limit": 120})
        self.assertEqual(r.status, 200)
        saved = await r.json()
        self.assertTrue(saved["ok"])
        self.assertEqual(saved["recovery_daily_limit"], 120)
        on_disk = json.loads(self.cfg_path.read_text(encoding="utf-8"))
        self.assertEqual(on_disk["saucenao"]["recovery_daily_limit"], 120)

        for bad in (1001, -1, "abc"):
            with self.subTest(bad=bad):
                r = await self.client.post(
                    "/api/saucenao", json={"recovery_daily_limit": bad}
                )
                self.assertEqual(r.status, 400)

        r = await self.client.get("/api/saucenao")
        sdata = await r.json()
        self.assertEqual(sdata["recovery_daily_limit"], 120)
        self.assertEqual(sdata["recovery_used_today"], 3)

    async def test_enrich_ext_snapshot_sauce_fields(self) -> None:
        cfg = {
            "saucenao": {
                "enabled": True,
                "api_key": "Z" * 32,
                "recovery_daily_limit": 7,
            }
        }
        self.cfg_path.write_text(json.dumps(cfg), encoding="utf-8")
        conn = pw.db_connect()
        try:
            conn.execute(
                "INSERT OR REPLACE INTO sauce_recovery_usage(day, used, updated_at) "
                "VALUES(?,?,?)",
                (_today(), 2, 1767000000),
            )
            conn.commit()
        finally:
            conn.close()

        old_use = offline._LIB_ENRICH_EXT.get("use_saucenao", False)
        old_running = offline._LIB_ENRICH_EXT.get("running", False)
        try:
            offline._LIB_ENRICH_EXT["use_saucenao"] = True
            offline._LIB_ENRICH_EXT["running"] = False
            snap = offline.enrich_ext_snapshot()
            self.assertTrue(snap["use_saucenao"])
            self.assertTrue(snap["sauce_available"])
            self.assertEqual(snap["sauce_used_today"], 2)
            self.assertEqual(snap["sauce_daily_limit"], 7)
            for key in (
                "running", "stop_requested", "include_checked", "only_dead",
                "force", "done", "total", "ok_count", "not_found_count",
                "failed_count", "remaining", "current_pid", "error",
            ):
                self.assertIn(key, snap)

            cfg_no_key = {"saucenao": {"enabled": True, "api_key": "", "recovery_daily_limit": 7}}
            self.cfg_path.write_text(json.dumps(cfg_no_key), encoding="utf-8")
            snap2 = offline.enrich_ext_snapshot()
            self.assertFalse(snap2["sauce_available"])
            self.assertEqual(snap2["sauce_used_today"], 2)
        finally:
            offline._LIB_ENRICH_EXT["use_saucenao"] = old_use
            offline._LIB_ENRICH_EXT["running"] = old_running

    async def test_enrich_ext_endpoint_sauce_wiring(self) -> None:
        root = self.tmp / "archive"
        pids = (555001, 555002, 555003)
        for i, pid in enumerate(pids):
            _write_texture_png(root / "777" / f"{pid}_p0_original.png", seed=10 + i)
        lib.scan(root)
        cfg = {
            "pathHome": str(root),
            "proxy": {
                "enabled": False,
                "url": "",
                "modules": {"pixiv": True, "saucenao": True, "booru": True},
            },
            "booru": {
                "enabled": True,
                "sites": {
                    "danbooru": {
                        "enabled": True,
                        "base_url": "https://danbooru.donmai.us",
                        "rate_limit": 1.0,
                    }
                },
            },
            "saucenao": {
                "enabled": True,
                "api_key": "",
                "recovery_daily_limit": 5,
            },
        }

        class _DummyWeb:
            @staticmethod
            def log(*_args, **_kwargs):
                return None

            @staticmethod
            def _safe_under(base, candidate):
                base_p = Path(base).resolve()
                try:
                    cand_p = Path(candidate).resolve()
                    cand_p.relative_to(base_p)
                except (OSError, ValueError):
                    return None
                return cand_p

        # 1) 勾选 SauceNAO 但无 Key：不 400 阻断，响应带 skipped 原因
        provider = _StubProvider("danbooru", ProviderCapabilities())
        app = web.Application()
        app.router.add_post(
            "/api/library/work/{pid}/enrich_ext",
            offline.h_library_work_enrich_ext,
        )
        with patch.object(
            offline, "_root_and_cfg", return_value=(root, cfg)
        ), patch.object(offline, "_web", return_value=_DummyWeb()), patch.object(
            booru, "get_enabled_providers", return_value=[provider]
        ):
            async with TestClient(TestServer(app)) as client:
                r = await client.post(
                    "/api/library/work/555001/enrich_ext",
                    json={"use_saucenao": True},
                )
                self.assertEqual(r.status, 200)
                data = await r.json()
                self.assertEqual(data["status"], "not_found")
                self.assertEqual(data["sauce"]["status"], "skipped")
                self.assertIn("API Key", data["sauce"]["reason"])
                self.assertTrue(data["sauce"]["executed"])
                self.assertEqual(data["sauce"]["daily_limit"], 5)
                self.assertEqual(data["errors"], [])

                # 2) 默认不勾选：不构造 L3 回调，sauce 为空对象
                r2 = await client.post(
                    "/api/library/work/555003/enrich_ext", json={}
                )
                data2 = await r2.json()
                self.assertEqual(data2["status"], "not_found")
                self.assertEqual(data2["sauce"], {})

                # 3) 有 Key + L1 命中：L3 不触发、不消耗额度，响应仍带 sauce 信息
                cfg["saucenao"]["api_key"] = "Q" * 32
                provider.l1_posts = [
                    _post("902", "danbooru", pixiv_id=555002)
                ]
                provider.capabilities = ProviderCapabilities(supports_pixiv_id=True)
                r3 = await client.post(
                    "/api/library/work/555002/enrich_ext",
                    json={"use_saucenao": True},
                )
                data3 = await r3.json()
                self.assertEqual(r3.status, 200)
                self.assertEqual(data3["status"], "ok")
                self.assertEqual(data3["primary_site"], "danbooru")
                self.assertTrue(data3["sauce"]["requested"])
                self.assertFalse(data3["sauce"]["executed"])
                self.assertEqual(data3["refs_count"], 1)

        conn = pw.db_connect()
        try:
            used = conn.execute(
                "SELECT COALESCE(SUM(used), 0) AS u FROM sauce_recovery_usage"
            ).fetchone()["u"]
            self.assertEqual(int(used), 0)
        finally:
            conn.close()

    async def test_sauce_inputs_uses_first_healthy_local_image(self) -> None:
        root = self.tmp / "archive"
        # p0 是 <4KB 的坏图，应被跳过；p1 才是首张健康图
        p0 = root / "888" / "888001_p0_original.png"
        p0.parent.mkdir(parents=True, exist_ok=True)
        Image.new("RGB", (16, 16), (1, 2, 3)).save(p0, "PNG")
        self.assertLess(p0.stat().st_size, 4096)
        p1 = root / "888" / "888001_p1_original.png"
        _write_texture_png(p1, seed=5, size=(180, 180))
        self.assertGreaterEqual(p1.stat().st_size, 4096)
        lib.scan(root)
        jpeg, key = offline._sauce_inputs_sync(root, 888001)
        self.assertTrue(jpeg.startswith(b"\xff\xd8"))
        self.assertEqual(key, f"md5:{lib.compute_file_md5(p1)}")
        with Image.open(io.BytesIO(jpeg)) as im:
            self.assertEqual(im.format, "JPEG")
            self.assertEqual(im.size, (180, 180))


class TestPhase4Hardening(unittest.IsolatedAsyncioTestCase):
    """Phase 4 审查加固回归测试（H2~H5 / M1~M7）。"""

    async def asyncSetUp(self) -> None:
        self._td = tempfile.TemporaryDirectory()
        self.tmp = Path(self._td.name)
        self._old_db = pw.DB_PATH
        pw.DB_PATH = self.tmp / "watch.db"
        pw.db_init()

    async def asyncTearDown(self) -> None:
        pw.DB_PATH = self._old_db
        self._td.cleanup()

    async def test_h2_dedupe_by_pixiv_false_keeps_pixiv_and_booru_hits(self) -> None:
        pid = 1234567
        payload = {
            "header": {
                "status": 0,
                "account_type": "test",
                "short_remaining": 10,
                "long_remaining": 100,
                "short_limit": 4,
                "long_limit": 100,
                "results_returned": 2,
            },
            "results": [
                {
                    "header": {
                        "similarity": "96.2",
                        "index_id": 6,
                        "index_name": "Pixiv Historical",
                    },
                    "data": {
                        "title": "绝版标题H2",
                        "member_name": "hist_author",
                        "member_id": 666777,
                        "pixiv_id": pid,
                        "source": "",
                        "ext_urls": [f"https://www.pixiv.net/artworks/{pid}"],
                    },
                },
                {
                    "header": {
                        "similarity": "94.5",
                        "index_id": 9,
                        "index_name": "Danbooru",
                    },
                    "data": {
                        "title": "",
                        "source": f"https://www.pixiv.net/artworks/{pid}",
                        "ext_urls": ["https://danbooru.donmai.us/posts/912345"],
                    },
                },
            ],
        }
        # 默认 dedupe_by_pixiv=True 保持 QQ #搜图 兼容：同 pid 只保留 1 条
        parsed_default = sauce.parse_response(payload, 70, 10, True)
        self.assertEqual(len(parsed_default["hits"]), 1)

        # L3 模式 dedupe_by_pixiv=False：跨库同时保留 Pixiv Historical 与 Danbooru
        parsed_l3 = sauce.parse_response(
            payload, 70, 10, True, dedupe_by_pixiv=False
        )
        self.assertEqual(len(parsed_l3["hits"]), 2)
        self.assertEqual({h["index_id"] for h in parsed_l3["hits"]}, {6, 9})

        dan = _StubProvider("danbooru", ProviderCapabilities())
        dan.search_results = {
            "id:912345": [
                _post(
                    "912345",
                    "danbooru",
                    post_url="https://danbooru.donmai.us/posts/912345",
                    tags_by_group={"general": ["1girl", "blue_sky"]},
                )
            ]
        }

        async def lookup():
            return sr.SauceOutcome(status="ok", result=parsed_l3, used_today=1, daily_limit=50)

        res = await recover_pixiv_work(
            [dan], pid, {}, use_saucenao=True, sauce_lookup=lookup
        )
        self.assertEqual(res.status, "ok")
        self.assertEqual(res.merged_meta["title"], "绝版标题H2")
        self.assertEqual(res.merged_meta["artist_uid"], 666777)
        tag_names = {t for t, _ in res.merged_meta["tags"]}
        self.assertIn("blue_sky", tag_names)
        self.assertEqual({r["site"] for r in res.refs}, {"danbooru", "pixiv"})

    async def test_h3_gelbooru_lookup_by_post_id_and_strict_l3_refetch_and_auth_skip(self) -> None:
        # 1) Gelbooru02Provider.lookup_by_post_id 发 id=<post_id> 且丢弃不匹配 post_id
        recorded_params: list[dict] = []
        gel = Gelbooru02Provider(
            site="gelbooru",
            base_url="https://gelbooru.com",
            user_id="u1",
            api_key="k1",
            requires_auth=True,
        )

        async def fake_req_match(path, *, params=None, **_kw):
            recorded_params.append(dict(params or {}))
            return {"post": [{"id": 12345, "tags": "1girl", "rating": "general"}]}

        with patch.object(gel, "_request_json", side_effect=fake_req_match):
            got = await gel.lookup_by_post_id(12345)
        self.assertIsNotNone(got)
        assert got is not None
        self.assertEqual(got.post_id, "12345")
        self.assertEqual(recorded_params[-1].get("id"), 12345)
        self.assertNotIn("tags", recorded_params[-1])

        async def fake_req_mismatch(path, *, params=None, **_kw):
            return {"post": [{"id": 99999, "tags": "wrong", "rating": "general"}]}

        with patch.object(gel, "_request_json", side_effect=fake_req_mismatch):
            got_wrong = await gel.lookup_by_post_id(12345)
        self.assertIsNone(got_wrong)
        self.assertIsNone(await gel.lookup_by_post_id(0))
        self.assertIsNone(await gel.lookup_by_post_id("abc"))

        # 2) L3 二次拉取返回错误 post_id 时严格丢弃且记 errors（不回退 posts[0]）
        dan = _StubProvider("danbooru", ProviderCapabilities())
        dan.search_results = {
            "id:555": [_post("999999", "danbooru", tags_by_group={"general": ["wrong_post"]})]
        }
        parsed = sauce.parse_response(
            _booru_payload([
                {"ext_urls": ["https://danbooru.donmai.us/posts/555"], "similarity": 93.0}
            ]),
            70,
            10,
            True,
            dedupe_by_pixiv=False,
        )

        async def lookup_mismatch():
            return sr.SauceOutcome(status="ok", result=parsed, used_today=1, daily_limit=50)

        res = await recover_pixiv_work(
            [dan], 1234567, {}, use_saucenao=True, sauce_lookup=lookup_mismatch
        )
        self.assertEqual(res.status, "not_found")
        self.assertEqual(res.refs, [])
        self.assertTrue(any("danbooru(sauce:id:555)" in e for e in res.errors), res.errors)

        # 3) L3 跳过已在 L1/L2 触发 auth_required 的 auth_failed_sites
        auth_prov = _StubProvider(
            "gelbooru",
            ProviderCapabilities(supports_pixiv_id=True, supports_md5=True),
        )

        async def l1_auth_fail(_pid: int):
            auth_prov.calls.append(("lookup_by_pixiv_id", _pid))
            raise BooruError("auth_required", "missing credentials", site="gelbooru")

        auth_prov.lookup_by_pixiv_id = l1_auth_fail  # type: ignore[method-assign]
        parsed_gel = sauce.parse_response(
            _booru_payload([
                {
                    "index_id": 25,
                    "index_name": "Gelbooru",
                    "ext_urls": ["https://gelbooru.com/index.php?page=post&s=view&id=777"],
                    "similarity": 92.0,
                }
            ]),
            70,
            10,
            True,
            dedupe_by_pixiv=False,
        )

        async def lookup_gel():
            return sr.SauceOutcome(status="ok", result=parsed_gel, used_today=1, daily_limit=50)

        res_auth = await recover_pixiv_work(
            [auth_prov], 1234567, {}, use_saucenao=True, sauce_lookup=lookup_gel
        )
        self.assertEqual(res_auth.status, "not_found")
        self.assertFalse(any(c[0] == "search_posts" for c in auth_prov.calls))
        self.assertFalse(any("gelbooru(sauce:id:777)" in e for e in res_auth.errors))

    async def test_h4_l3_error_sets_status_error_and_rate_limit_wait_retry_and_stop(self) -> None:
        # 1) L1 正常返回空列表且 L3 报 error -> RecoveryResult.status == "error"
        prov = _StubProvider("danbooru", ProviderCapabilities(supports_pixiv_id=True))

        async def lookup_err():
            return sr.SauceOutcome(
                status="error",
                reason="SauceNAO 触发限速：搜得太快了",
                retry_after=5.0,
                transient=True,
            )

        res = await recover_pixiv_work(
            [prov], 1234567, {}, use_saucenao=True, sauce_lookup=lookup_err
        )
        self.assertEqual(res.status, "error")
        self.assertTrue(any("SauceNAO" in e for e in res.errors))

        # 2) wait_rate_limit=True 等待后重试成功
        cfg = {
            "saucenao": {
                "enabled": True,
                "api_key": "K" * 32,
                "recovery_daily_limit": 10,
            }
        }
        attempts = [0]

        async def flaky_searcher():
            attempts[0] += 1
            if attempts[0] == 1:
                raise sauce.RateLimited(0.02)
            return {"hits": [], "best_similarity": 0.0}

        out_ok = await sr.lookup_sauce_with_cache(
            cfg,
            None,
            b"\xff\xd8\xff\xd9",
            None,
            "md5:retry_ok_key",
            now=1767000000,
            searcher=flaky_searcher,
            conn_factory=pw.db_connect,
            wait_rate_limit=True,
            max_rate_wait=0.05,
        )
        self.assertEqual(out_ok.status, "ok")
        self.assertEqual(attempts[0], 2)

        # 3) stop_check 中途停止立即返回 skipped
        stop_flag = [True]

        async def always_limited():
            raise sauce.RateLimited(15.0)

        out_stop = await sr.lookup_sauce_with_cache(
            cfg,
            None,
            b"\xff\xd8\xff\xd9",
            None,
            "md5:retry_stop_key",
            now=1767000000,
            searcher=always_limited,
            conn_factory=pw.db_connect,
            wait_rate_limit=True,
            stop_check=lambda: stop_flag[0],
            max_rate_wait=5.0,
        )
        self.assertEqual(out_stop.status, "skipped")
        self.assertTrue(out_stop.transient)
        self.assertIn("已停止", out_stop.reason)

    async def test_h5_mismatched_pixiv_id_rejected_and_recorded(self) -> None:
        prov = _StubProvider("danbooru", ProviderCapabilities())
        wrong_parsed = sauce.parse_response(
            _pixiv_payload(
                pid=9999999,
                title="他人作品标题",
                creator="other_artist",
                member_id=54321,
            ),
            70,
            10,
            True,
            dedupe_by_pixiv=False,
        )

        async def lookup_wrong():
            return sr.SauceOutcome(status="ok", result=wrong_parsed, used_today=1, daily_limit=50)

        res = await recover_pixiv_work(
            [prov], 1234567, {}, use_saucenao=True, sauce_lookup=lookup_wrong
        )
        self.assertEqual(res.status, "not_found")
        self.assertEqual(res.merged_meta["title"], "")
        self.assertEqual(res.merged_meta["artist_name"], "")
        self.assertIsNone(res.merged_meta["artist_uid"])
        self.assertEqual(res.refs, [])
        self.assertEqual(res.sauce.get("mismatched_pixiv_ids"), [9999999])

    async def test_m1_concurrent_quota_enforcement_with_conn_factory(self) -> None:
        cfg = {
            "saucenao": {
                "enabled": True,
                "api_key": "M" * 32,
                "recovery_daily_limit": 2,
            }
        }
        now = 1767001000
        calls = [0]

        async def slow_searcher():
            calls[0] += 1
            await asyncio.sleep(0.03)
            return {"hits": [], "best_similarity": 0.0}

        outcomes = await asyncio.gather(
            *[
                sr.lookup_sauce_with_cache(
                    cfg,
                    None,
                    b"\xff\xd8\xff\xd9",
                    None,
                    f"md5:conc_{i}",
                    now=now,
                    searcher=slow_searcher,
                    conn_factory=pw.db_connect,
                )
                for i in range(5)
            ]
        )
        ok_list = [o for o in outcomes if o.status == "ok"]
        skip_list = [o for o in outcomes if o.status == "skipped"]
        self.assertEqual(len(ok_list), 2)
        self.assertEqual(len(skip_list), 3)
        self.assertEqual(calls[0], 2)

        conn = pw.db_connect()
        try:
            snap = sr.get_quota_snapshot(conn, cfg, now=now)
            self.assertEqual(snap["used_today"], 2)
        finally:
            conn.close()

    async def test_m2_force_refresh_and_cache_ttl_expiry(self) -> None:
        cfg = {
            "saucenao": {
                "enabled": True,
                "api_key": "T" * 32,
                "recovery_daily_limit": 20,
            }
        }
        t0 = 1767000000
        non_empty = sauce.parse_response(_pixiv_payload(), 70, 10, True, dedupe_by_pixiv=False)
        empty = {"hits": [], "best_similarity": 0.0}
        calls = [0]

        async def search_hit():
            calls[0] += 1
            return non_empty

        async def search_empty():
            calls[0] += 1
            return empty

        # 1) 有结果缓存：30 天内命中，超过 30 天过期
        o1 = await sr.lookup_sauce_with_cache(
            cfg, None, b"\xff\xd8", None, "md5:ttl_hit", now=t0,
            searcher=search_hit, conn_factory=pw.db_connect,
        )
        self.assertFalse(o1.cached)
        o2 = await sr.lookup_sauce_with_cache(
            cfg, None, b"\xff\xd8", None, "md5:ttl_hit", now=t0 + 29 * 86400,
            searcher=search_hit, conn_factory=pw.db_connect,
        )
        self.assertTrue(o2.cached)
        o3 = await sr.lookup_sauce_with_cache(
            cfg, None, b"\xff\xd8", None, "md5:ttl_hit", now=t0 + 30 * 86400 + 1,
            searcher=search_hit, conn_factory=pw.db_connect,
        )
        self.assertFalse(o3.cached)

        # 2) 空结果缓存：7 天内命中，超过 7 天过期
        t1 = t0 + 40 * 86400
        e1 = await sr.lookup_sauce_with_cache(
            cfg, None, b"\xff\xd8", None, "md5:ttl_empty", now=t1,
            searcher=search_empty, conn_factory=pw.db_connect,
        )
        self.assertFalse(e1.cached)
        e2 = await sr.lookup_sauce_with_cache(
            cfg, None, b"\xff\xd8", None, "md5:ttl_empty", now=t1 + 6 * 86400,
            searcher=search_empty, conn_factory=pw.db_connect,
        )
        self.assertTrue(e2.cached)
        e3 = await sr.lookup_sauce_with_cache(
            cfg, None, b"\xff\xd8", None, "md5:ttl_empty", now=t1 + 7 * 86400 + 1,
            searcher=search_empty, conn_factory=pw.db_connect,
        )
        self.assertFalse(e3.cached)

        # 3) force_refresh=True 穿透未过期缓存
        e4 = await sr.lookup_sauce_with_cache(
            cfg, None, b"\xff\xd8", None, "md5:ttl_empty", now=t1 + 7 * 86400 + 10,
            searcher=search_empty, conn_factory=pw.db_connect, force_refresh=True,
        )
        self.assertFalse(e4.cached)
        self.assertEqual(calls[0], 5)

    async def test_m6_lazy_image_loader_not_called_on_cache_quota_or_l1_hit(self) -> None:
        cfg = {
            "saucenao": {
                "enabled": True,
                "api_key": "L" * 32,
                "recovery_daily_limit": 1,
            }
        }
        now = 1767002000
        loader_calls = [0]

        def loader():
            loader_calls[0] += 1
            return b"\xff\xd8\xff\xd9"

        async def ok_search():
            return {"hits": [], "best_similarity": 0.0}

        # 首次调用触发 loader 并消耗全部配额 (1/1)
        o1 = await sr.lookup_sauce_with_cache(
            cfg, None, b"", None, "md5:lazy_1", now=now,
            searcher=ok_search, conn_factory=pw.db_connect, image_loader=loader,
        )
        self.assertEqual(o1.status, "ok")
        self.assertEqual(loader_calls[0], 1)

        # 缓存命中不调 loader
        o2 = await sr.lookup_sauce_with_cache(
            cfg, None, b"", None, "md5:lazy_1", now=now,
            searcher=ok_search, conn_factory=pw.db_connect, image_loader=loader,
        )
        self.assertTrue(o2.cached)
        self.assertEqual(loader_calls[0], 1)

        # 配额已满不调 loader
        o3 = await sr.lookup_sauce_with_cache(
            cfg, None, b"", None, "md5:lazy_2", now=now,
            searcher=ok_search, conn_factory=pw.db_connect, image_loader=loader,
        )
        self.assertEqual(o3.status, "skipped")
        self.assertEqual(loader_calls[0], 1)

        # L1 命中不调 sauce_lookup，也不调 loader
        prov = _StubProvider("danbooru", ProviderCapabilities(supports_pixiv_id=True))
        prov.l1_posts = [_post("1001", "danbooru", pixiv_id=777888)]

        async def l3_cb():
            return await sr.lookup_sauce_with_cache(
                cfg, None, b"", None, "md5:lazy_3", now=now,
                searcher=ok_search, conn_factory=pw.db_connect, image_loader=loader,
            )

        res = await recover_pixiv_work(
            [prov], 777888, {}, use_saucenao=True, sauce_lookup=l3_cb
        )
        self.assertEqual(res.status, "ok")
        self.assertFalse(res.sauce.get("executed"))
        self.assertEqual(loader_calls[0], 1)

    async def test_m3_m4_m5_rgba_dhash_no_diff_overflow_and_max_bytes(self) -> None:
        # M4: RGBA 透明 PNG 与白底合成 JPEG 的 dHash 距离 <= 10
        rgba = Image.new("RGBA", (180, 180), (0, 0, 0, 0))
        px = rgba.load()
        for y in range(180):
            for x in range(180):
                if 30 <= x < 150 and 20 <= y < 160:
                    val = int((x * 255) / 180)
                    px[x, y] = (val, (val + y) % 256, 80, 255)
        png_path = self.tmp / "alpha.png"
        jpg_path = self.tmp / "white_bg.jpg"
        rgba.save(png_path, "PNG")
        bg = Image.new("RGBA", rgba.size, (255, 255, 255, 255))
        Image.alpha_composite(bg, rgba).convert("RGB").save(jpg_path, "JPEG", quality=90)

        d_png = dhash_mod.compute_file_dhash(png_path)
        d_jpg = dhash_mod.compute_file_dhash(jpg_path)
        dist = dhash_mod.hamming_dhash(d_png, d_jpg)
        self.assertIsNotNone(dist)
        assert dist is not None
        self.assertLessEqual(dist, 10)

        # M3: 差分多页作品中跨站重复 P0 帖不会溢出误配到 P1
        h0 = "0000000000000000"
        h1 = "000000000000000f"  # 汉明距离 = 4 (<= 10)
        dan = _StubProvider("danbooru", ProviderCapabilities(supports_pixiv_id=True))
        yan = _StubProvider("yandere", ProviderCapabilities(supports_pixiv_id=True))
        dan.l1_posts = [_post("100", "danbooru", pixiv_id=333444)]
        yan.l1_posts = [_post("200", "yandere", pixiv_id=333444)]

        async def fetcher(_prov, _post):
            return h0

        res = await recover_pixiv_work(
            [dan, yan],
            333444,
            {0: "1" * 32, 1: "2" * 32},
            local_pages_dhash={0: h0, 1: h1},
            dhash_fetcher=fetcher,
        )
        self.assertEqual(res.status, "ok")
        by_site = {r["site"]: r for r in res.refs}
        self.assertEqual(by_site["danbooru"]["page"], 0)
        self.assertEqual(by_site["danbooru"]["match_method"], "phash")
        self.assertIsNone(by_site["yandere"]["page"])
        self.assertEqual(by_site["yandere"]["match_method"], "pixiv_id")

        # M5: _default_dhash_fetcher 传 max_bytes=10 * 1024 * 1024
        seen_max_bytes: list[int | None] = []

        class _DlStub(_StubProvider):
            async def download_file(self, url, dest, *, max_bytes=None, **_kw):
                seen_max_bytes.append(max_bytes)
                Path(dest).write_bytes(jpg_path.read_bytes())
                return Path(dest)

        dl_prov = _DlStub("danbooru")
        got_hash = await _default_dhash_fetcher(
            dl_prov, _post("301", "danbooru", preview_url="https://cdn.example/p.jpg")
        )
        self.assertEqual(seen_max_bytes, [10 * 1024 * 1024])
        self.assertEqual(got_hash, d_jpg)

    async def test_m7_daily_limit_zero_marks_sauce_unavailable(self) -> None:
        cfg = {
            "saucenao": {
                "enabled": True,
                "api_key": "Z" * 32,
                "recovery_daily_limit": 0,
            }
        }
        info = offline._sauce_runtime_info(cfg)
        self.assertEqual(info["sauce_daily_limit"], 0)
        self.assertFalse(info["sauce_available"])


if __name__ == "__main__":
    unittest.main(verbosity=2)
