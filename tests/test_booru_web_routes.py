# -*- coding: utf-8 -*-
"""Phase 3B 专项测试：piext_booru/web_routes.py 全链路与 piext_offline.py 外站标签中文附带。

用法：
  .venv\\Scripts\\python.exe -m unittest tests/test_booru_web_routes.py -v
"""
from __future__ import annotations

import io
import sqlite3
import sys
import tempfile
import unittest
from pathlib import Path
from typing import Any
from unittest.mock import patch

import aiohttp
from aiohttp import web
from aiohttp.test_utils import TestClient, TestServer
from PIL import Image

ROOT = Path(__file__).resolve().parents[1]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

import piext_booru  # noqa: E402
import piext_offline as offline  # noqa: E402
import pixiv_watch as pw  # noqa: E402
from piext_booru.base import ExternalPost  # noqa: E402
from piext_booru.tagdict import rebuild_tag_db  # noqa: E402
from piext_booru.web_routes import register_booru_routes  # noqa: E402


def _make_png_bytes(size: tuple[int, int] = (48, 64), color: tuple[int, int, int] = (80, 140, 220)) -> bytes:
    buf = io.BytesIO()
    Image.new("RGB", size, color).save(buf, format="PNG")
    return buf.getvalue()


def _init_temp_db(db_path: Path) -> None:
    conn = sqlite3.connect(str(db_path))
    try:
        conn.row_factory = sqlite3.Row
        conn.executescript(pw.SCHEMA)
        pw._migrate(conn)
        conn.commit()
    finally:
        conn.close()


def _write_sample_csvs(base_dir: Path) -> dict[str, Path]:
    data_dir = base_dir / "data"
    data_dir.mkdir(parents=True, exist_ok=True)
    dan_csv = data_dir / "danbooru_tags.csv"
    yan_csv = data_dir / "yande_tags.csv"

    dan_csv.write_text(
        "English_name,type_id,trend,Chinese_name,aliases,class1,class2\n"
        "blue_archive,3,150000,蔚蓝档案|碧蓝档案,ba,copyright,\n"
        "1girl,0,5000000,单人女性|独女,solo_girl,general,\n"
        "long_hair,0,3000000,长发,,general,\n"
        "sample_artist,1,2000,示例画师,,artist,\n",
        encoding="utf-8",
    )
    yan_csv.write_text(
        "name,type,type_id,count,aliases1,aliases2,aliases3,aliases4,aliases5\n"
        "seifuku,general,0,40000,水手服|制服,,,,\n",
        encoding="utf-8",
    )
    return {"danbooru": dan_csv, "yandere": yan_csv}


def _sample_post(post_id: str = "77001", site: str = "danbooru") -> ExternalPost:
    return ExternalPost(
        site=site,
        post_id=post_id,
        post_url=f"https://danbooru.donmai.us/posts/{post_id}",
        pixiv_id=987654,
        md5="abcdef1234567890abcdef1234567890",
        rating="g",
        tags_by_group={
            "artist": ["sample_artist"],
            "copyright": ["blue_archive"],
            "character": [],
            "general": ["1girl", "long_hair"],
            "meta": ["highres"],
        },
        artist_names=["sample_artist"],
        score=95,
        fav_count=200,
        width=800,
        height=1200,
        file_url=f"https://cdn.donmai.us/original/{post_id}.png",
        sample_url=f"https://cdn.donmai.us/sample/{post_id}.jpg",
        preview_url=f"https://cdn.donmai.us/preview/{post_id}.jpg",
        source_url="https://www.pixiv.net/artworks/987654",
    )


class _FakeStreamContent:
    def __init__(self, payload: bytes) -> None:
        self._payload = payload

    async def iter_chunked(self, size: int = 65536):
        if self._payload:
            yield self._payload


class _FakeUpstreamResponse:
    def __init__(
        self,
        status: int = 200,
        headers: dict[str, str] | None = None,
        body: bytes = b"",
    ) -> None:
        self.status = status
        self.headers = headers or {}
        self.content = _FakeStreamContent(body)

    async def __aenter__(self):
        return self

    async def __aexit__(self, exc_type, exc, tb):
        return False


class TestBooruWebRoutes(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self) -> None:
        self._td = tempfile.TemporaryDirectory(ignore_cleanup_errors=True)
        self.tmp = Path(self._td.name)
        self.db_path = self.tmp / "pixiv_watch.db"
        self.booru_dir = self.tmp / "booru_lib"
        self.thumb_dir = self.tmp / "thumbs"
        _init_temp_db(self.db_path)
        self.csvs = _write_sample_csvs(self.tmp)

        self.cfg: dict[str, Any] = {
            "pathHome": str(self.tmp / "pixiv_home"),
            "proxy": {"enabled": False, "url": "", "modules": {"pixiv": True, "saucenao": True, "booru": True}},
            "booru": {
                "enabled": True,
                "q_as_r18": True,
                "path_home": str(self.booru_dir),
                "random_score": 50,
                "sites": {
                    "danbooru": {"enabled": True, "base_url": "https://danbooru.donmai.us", "rate_limit": 2.0},
                    "yandere": {"enabled": True, "base_url": "https://yande.re", "rate_limit": 2.0},
                },
            },
        }

        self.app = web.Application()
        register_booru_routes(
            self.app,
            load_cfg=lambda: self.cfg,
            db_path_fn=lambda: self.db_path,
            base_dir=self.tmp,
            thumb_dir=self.thumb_dir,
        )
        self.server = TestServer(self.app)
        self.client = TestClient(self.server)
        await self.client.start_server()

    async def asyncTearDown(self) -> None:
        await self.client.close()
        self._td.cleanup()

    async def test_tags_stats_reload_and_suggest(self) -> None:
        # 1) 未建库前：suggest 不阻塞且 db_ready=False；stats exists=False
        r_sug0 = await self.client.get("/api/booru/suggest", params={"q": "蔚蓝", "site": "danbooru"})
        self.assertEqual(r_sug0.status, 200)
        d_sug0 = await r_sug0.json()
        self.assertTrue(d_sug0["ok"])
        self.assertFalse(d_sug0["db_ready"])
        self.assertEqual(d_sug0["items"], [])

        r_st0 = await self.client.get("/api/booru/tags/stats")
        self.assertEqual(r_st0.status, 200)
        d_st0 = await r_st0.json()
        self.assertFalse(d_st0["exists"])

        # 2) 重载构建双词库
        r_rel = await self.client.post("/api/booru/tags/reload")
        self.assertEqual(r_rel.status, 200)
        d_rel = await r_rel.json()
        self.assertTrue(d_rel["ok"])
        self.assertTrue(d_rel["exists"])
        self.assertGreaterEqual(d_rel["entries"], 5)

        # 3) 建库后 suggest 命中中文别名
        r_sug1 = await self.client.get("/api/booru/suggest", params={"q": "蔚蓝", "site": "danbooru", "limit": "5"})
        self.assertEqual(r_sug1.status, 200)
        d_sug1 = await r_sug1.json()
        self.assertTrue(d_sug1["db_ready"])
        self.assertTrue(any(it["name"] == "blue_archive" for it in d_sug1["items"]))

    async def test_search_endpoint_with_tag_zh_and_proxy_url(self) -> None:
        rebuild_tag_db(db_path=self.tmp / "booru_tags.db", csv_paths=self.csvs)

        # 写入 ban_tag 与 sugar_tag
        conn = sqlite3.connect(str(self.db_path))
        try:
            conn.execute("INSERT INTO ban_tag(tag, created_at) VALUES('banned_tag', 1)")
            conn.execute("INSERT INTO sugar_tag(keyword, bind_tags, created_at) VALUES('白丝', '1girl', 1)")
            conn.commit()
        finally:
            conn.close()

        good_post = _sample_post("77001")
        banned_post = _sample_post("77002")
        banned_post.tags_by_group["general"].append("banned_tag")

        async def _fake_search_posts(prov_self, tags, *, limit=20, page=1):
            return [good_post, banned_post]

        with patch("piext_booru.danbooru.Danbooru2Provider.search_posts", new=_fake_search_posts):
            r = await self.client.get("/api/booru/search", params={"q": "白丝", "rating": "normal", "limit": "30"})
            self.assertEqual(r.status, 200)
            data = await r.json()
            self.assertTrue(data["ok"])
            self.assertEqual(data["site"], "danbooru")
            self.assertEqual(len(data["posts"]), 1)
            p0 = data["posts"][0]
            self.assertEqual(p0["post_id"], "77001")
            self.assertIn("/api/booru/proxyimg?site=danbooru&url=", p0["proxy_preview_url"])
            self.assertEqual(data["tag_zh"].get("1girl"), "单人女性|独女")
            self.assertEqual(data["tag_zh"].get("blue_archive"), "蔚蓝档案|碧蓝档案")

    async def test_proxyimg_security_and_success(self) -> None:
        png_bytes = _make_png_bytes()

        # 1) 非白名单域名拦截
        r_bad_host = await self.client.get(
            "/api/booru/proxyimg",
            params={"site": "danbooru", "url": "https://evil.example.com/a.png"},
        )
        self.assertIn(r_bad_host.status, (400, 403))

        # 2) 内网/回环 IP SSRF 拦截
        for bad_ip in ("http://127.0.0.1/secret.png", "http://192.168.1.10/a.jpg", "file:///etc/passwd"):
            r_ssrf = await self.client.get(
                "/api/booru/proxyimg",
                params={"site": "danbooru", "url": bad_ip},
            )
            self.assertIn(r_ssrf.status, (400, 403))

        # 3) HTML 响应拦截
        def _fake_get_html(sess_self, url, **kwargs):
            return _FakeUpstreamResponse(
                status=200,
                headers={"Content-Type": "text/html; charset=utf-8"},
                body=b"<html><body>Just a moment...</body></html>",
            )

        with patch.object(aiohttp.ClientSession, "get", new=_fake_get_html):
            r_html = await self.client.get(
                "/api/booru/proxyimg",
                params={"site": "danbooru", "url": "https://cdn.donmai.us/sample/1.jpg"},
            )
            self.assertEqual(r_html.status, 502)

        # 4) 白名单合法图片放行 + Cache-Control 头
        def _fake_get_png(sess_self, url, **kwargs):
            return _FakeUpstreamResponse(
                status=200,
                headers={"Content-Type": "image/png", "Content-Length": str(len(png_bytes))},
                body=png_bytes,
            )

        with patch.object(aiohttp.ClientSession, "get", new=_fake_get_png):
            r_ok = await self.client.get(
                "/api/booru/proxyimg",
                params={"site": "danbooru", "url": "https://cdn.donmai.us/sample/1.png"},
            )
            self.assertEqual(r_ok.status, 200)
            self.assertEqual(r_ok.headers.get("Cache-Control"), "private, max-age=3600")
            self.assertEqual(await r_ok.read(), png_bytes)

    async def test_save_and_booru_lib_full_lifecycle(self) -> None:
        rebuild_tag_db(db_path=self.tmp / "booru_tags.db", csv_paths=self.csvs)
        png_bytes = _make_png_bytes((120, 160))
        post = _sample_post("88001")

        # 预先写入检索缓存
        conn = sqlite3.connect(str(self.db_path))
        try:
            conn.row_factory = sqlite3.Row
            piext_booru.cache_posts(conn, [post])
        finally:
            conn.close()

        async def _fake_download(prov_self, url, dest_path, **kwargs):
            p = Path(dest_path)
            p.parent.mkdir(parents=True, exist_ok=True)
            p.write_bytes(png_bytes)
            return p

        with patch("piext_booru.base.BooruProvider.download_file", new=_fake_download):
            # 1) 首次保存：落盘 + 入库
            r1 = await self.client.post("/api/booru/save", json={"site": "danbooru", "post_id": "88001"})
            self.assertEqual(r1.status, 200)
            d1 = await r1.json()
            self.assertTrue(d1["ok"])
            self.assertFalse(d1["already_exists"])
            work_id = d1["work"]["id"]
            rel_file = d1["work"]["file"]
            saved_disk = self.booru_dir / rel_file
            self.assertTrue(saved_disk.is_file())

            # 2) 重复保存：幂等返回 already_exists=True
            r2 = await self.client.post("/api/booru/save", json={"site": "danbooru", "post_id": "88001"})
            self.assertEqual(r2.status, 200)
            d2 = await r2.json()
            self.assertTrue(d2["ok"])
            self.assertTrue(d2["already_exists"])
            self.assertEqual(d2["work"]["id"], work_id)

        # 3) /api/booru_lib/stats
        r_stats = await self.client.get("/api/booru_lib/stats")
        self.assertEqual(r_stats.status, 200)
        d_stats = await r_stats.json()
        self.assertEqual(d_stats["total"], 1)
        self.assertEqual(d_stats["by_site"].get("danbooru"), 1)
        self.assertIn("danbooru", d_stats["site_labels"])

        # 4) /api/booru_lib/works
        r_works = await self.client.get("/api/booru_lib/works", params={"site": "danbooru", "sort": "score"})
        self.assertEqual(r_works.status, 200)
        d_works = await r_works.json()
        self.assertEqual(d_works["total"], 1)
        self.assertEqual(d_works["items"][0]["post_id"], "88001")
        self.assertEqual(d_works["tag_zh"].get("blue_archive"), "蔚蓝档案|碧蓝档案")

        # 5) /api/booru_lib/work/{id}
        r_work = await self.client.get(f"/api/booru_lib/work/{work_id}")
        self.assertEqual(r_work.status, 200)
        d_work = await r_work.json()
        td_map = {td["tag"]: td for td in d_work["work"]["tag_details"]}
        self.assertEqual(td_map["blue_archive"]["zh_name"], "蔚蓝档案|碧蓝档案")
        self.assertEqual(d_work["work"]["pixiv_id"], 987654)

        # 6) /api/booru_lib/img/{id} 原图 + ?thumb=1 缩略图
        r_img = await self.client.get(f"/api/booru_lib/img/{work_id}")
        self.assertEqual(r_img.status, 200)
        self.assertEqual(await r_img.read(), png_bytes)

        r_thumb = await self.client.get(f"/api/booru_lib/img/{work_id}", params={"thumb": "1"})
        self.assertEqual(r_thumb.status, 200)
        thumb_bytes = await r_thumb.read()
        self.assertTrue(len(thumb_bytes) > 0)
        thumb_file = self.thumb_dir / f"booru_{work_id}.jpg"
        self.assertTrue(thumb_file.is_file())

        # 7) /api/booru_lib/tags
        r_tags = await self.client.get("/api/booru_lib/tags", params={"site": "danbooru"})
        self.assertEqual(r_tags.status, 200)
        d_tags = await r_tags.json()
        tag_items = {it["tag"]: it for it in d_tags["items"]}
        self.assertEqual(tag_items["blue_archive"]["zh_name"], "蔚蓝档案|碧蓝档案")

        # 8) /api/booru_lib/scan
        r_scan = await self.client.post("/api/booru_lib/scan")
        self.assertEqual(r_scan.status, 200)
        d_scan = await r_scan.json()
        self.assertEqual(d_scan["checked"], 1)
        self.assertEqual(d_scan["missing"], 0)

        # 9) DELETE /api/booru_lib/work/{id}?delete_file=1
        r_del = await self.client.delete(f"/api/booru_lib/work/{work_id}", params={"delete_file": "1"})
        self.assertEqual(r_del.status, 200)
        d_del = await r_del.json()
        self.assertTrue(d_del["deleted"])
        self.assertFalse(saved_disk.exists())
        self.assertFalse(thumb_file.exists())

    def test_offline_work_tag_details_zh_with_and_without_tag_db(self) -> None:
        sample = {
            "work": {
                "pid": 10001,
                "tag_details": [
                    {"tag": "原画", "category": "general", "source": "pixiv"},
                    {"tag": "blue_archive", "category": "copyright", "source": "danbooru"},
                    {"tag": "seifuku", "category": "general", "source": "yandere"},
                ],
            },
            "tag_details": [
                {"tag": "原画", "category": "general", "source": "pixiv"},
                {"tag": "blue_archive", "category": "copyright", "source": "danbooru"},
                {"tag": "seifuku", "category": "general", "source": "yandere"},
            ],
        }
        missing_db = self.tmp / "nonexistent_tags.db"
        out1 = offline._enrich_tag_details_zh(sample, db_path=missing_db)
        self.assertFalse(missing_db.exists())
        td1 = {x["tag"]: x for x in out1["tag_details"]}
        self.assertNotIn("zh_name", td1["原画"])
        self.assertEqual(td1["blue_archive"].get("zh_name"), "")

        built_db = self.tmp / "booru_tags.db"
        rebuild_tag_db(db_path=built_db, csv_paths=self.csvs)
        out2 = offline._enrich_tag_details_zh(sample, db_path=built_db)
        td2 = {x["tag"]: x for x in out2["tag_details"]}
        self.assertEqual(td2["blue_archive"]["zh_name"], "蔚蓝档案|碧蓝档案")
        self.assertEqual(td2["seifuku"]["zh_name"], "水手服|制服")
        self.assertNotIn("zh_name", td2["原画"])


if __name__ == "__main__":
    unittest.main()
