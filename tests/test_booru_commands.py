# -*- coding: utf-8 -*-
"""QQ 多图库点播核心模块（piext_booru/commands.py）与指令/模板配置单元测试。"""
from __future__ import annotations

import io
import sqlite3
import sys
import tempfile
import unittest
from pathlib import Path
from typing import Any
from unittest.mock import patch

from PIL import Image

ROOT = Path(__file__).resolve().parents[1]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

import piext_cmdcfg as cc  # noqa: E402
import piext_ratelimit as rl  # noqa: E402
import piext_templates as tpl  # noqa: E402
from piext_booru import commands as bcmd  # noqa: E402
from piext_booru import tagdict  # noqa: E402
from piext_booru.base import BooruError  # noqa: E402


def _make_png_bytes(color: tuple[int, int, int] = (80, 140, 220)) -> bytes:
    buf = io.BytesIO()
    img = Image.new("RGB", (16, 16), color)
    img.save(buf, format="PNG")
    return buf.getvalue()


def _make_post(
    post_id: str,
    *,
    site: str = "danbooru",
    rating: str = "g",
    sample_url: str | None = None,
    file_url: str | None = None,
) -> dict[str, Any]:
    return {
        "site": site,
        "post_id": post_id,
        "post_url": f"https://example.org/posts/{post_id}",
        "rating": rating,
        "score": 100,
        "artist_names": ["artist_a"],
        "tags": ["1girl", "solo"],
        "sample_url": (
            f"https://cdn.example.org/sample/{post_id}.jpg"
            if sample_url is None
            else sample_url
        ),
        "file_url": (
            f"https://cdn.example.org/original/{post_id}.png"
            if file_url is None
            else file_url
        ),
    }


def _init_test_db(db_path: Path) -> None:
    conn = sqlite3.connect(str(db_path))
    try:
        conn.executescript(
            """
            CREATE TABLE IF NOT EXISTS ban_tag (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                tag TEXT NOT NULL UNIQUE,
                created_at INTEGER NOT NULL DEFAULT 0
            );
            CREATE TABLE IF NOT EXISTS sugar_tag (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                keyword TEXT NOT NULL UNIQUE,
                bind_tags TEXT NOT NULL,
                created_at INTEGER NOT NULL DEFAULT 0
            );
            CREATE TABLE IF NOT EXISTS cmd_cooldown (
                cmd TEXT NOT NULL,
                target TEXT NOT NULL,
                user TEXT NOT NULL,
                last_at REAL NOT NULL,
                PRIMARY KEY (cmd, target, user)
            );
            CREATE TABLE IF NOT EXISTS cmd_usage (
                day TEXT NOT NULL,
                cmd TEXT NOT NULL,
                target TEXT NOT NULL,
                user TEXT NOT NULL,
                count INTEGER NOT NULL DEFAULT 0,
                PRIMARY KEY (day, cmd, target, user)
            );
            """
        )
        conn.commit()
    finally:
        conn.close()


class _FakeProvider:
    def __init__(self, *, payload: bytes | None = None, fail_urls: set[str] | None = None) -> None:
        self.payload = payload if payload is not None else _make_png_bytes()
        self.fail_urls = set(fail_urls or ())
        self.downloaded_urls: list[str] = []

    async def download_file(self, url: str, dest_path: Path | str, **_kwargs: Any) -> Path:
        self.downloaded_urls.append(url)
        if url in self.fail_urls:
            raise BooruError("network", f"simulated failure for {url}")
        dest = Path(dest_path)
        dest.parent.mkdir(parents=True, exist_ok=True)
        dest.write_bytes(self.payload)
        return dest


class TestCmdCfgAndTemplates(unittest.TestCase):
    def test_booru_defaults_and_backward_compat(self) -> None:
        cfg = cc.load({})
        self.assertIn("setu", cfg["items"])
        self.assertIn("sauce", cfg["items"])
        self.assertIn("booru", cfg["items"])
        self.assertIn("booru", cfg)

        b = cc.get_cmd_cfg({}, "booru")
        self.assertTrue(b["enabled"])
        self.assertEqual(b["cooldown_sec"], 10)
        self.assertEqual(b["daily_limit"], 0)
        self.assertFalse(b["allow_r18"])
        self.assertTrue(b["r18_blur"])
        self.assertTrue(b["r18_send_image"])
        self.assertEqual(b["default_site"], "danbooru")
        self.assertEqual(b["overrides"], {})
        for alias in ("booru", "搜站", "dan", "dans", "ds", "danr", "yande", "ys", "yander", "boorutags", "重载词库"):
            self.assertIn(alias, b["aliases"])

        # validate 保留已有逻辑且支持所有 18 个 booru 别名
        clean, err = cc.validate({"prefixes": ["#"], "items": cfg["items"]})
        self.assertIsNone(err)
        self.assertIsNotNone(clean)
        self.assertEqual(len(clean["items"]["booru"]["keywords"]), len(cc.BOORU_DEFAULT_ALIASES))

    def test_effective_cfg_overrides_and_match(self) -> None:
        raw = {
            "commands": {
                "booru": {
                    "allow_r18": False,
                    "cooldown_sec": 15,
                    "overrides": {
                        "10001": {"allow_r18": True, "r18_blur": False},
                        "private": {"allow_r18": True},
                    },
                }
            }
        }
        g1 = cc.effective_cfg(raw, "booru", target_key="10001", is_private=False)
        self.assertTrue(g1["allow_r18"])
        self.assertFalse(g1["r18_blur"])
        self.assertEqual(g1["cooldown_sec"], 15.0)

        g2 = cc.effective_cfg(raw, "booru", target_key="10002", is_private=False)
        self.assertFalse(g2["allow_r18"])
        self.assertTrue(g2["r18_blur"])

        priv = cc.effective_cfg(raw, "booru", target_key="999", is_private=True)
        self.assertTrue(priv["allow_r18"])
        self.assertFalse(priv["r18_blur"])

        cid, trig, args_text = cc.match("#danr 初音未来", raw)
        self.assertEqual(cid, "booru")
        self.assertEqual(trig, "danr")
        self.assertEqual(args_text, "初音未来")

    def test_templates_booru_result_default_empty(self) -> None:
        self.assertIn("booru_result", tpl.DEFAULT_TEMPLATES)
        self.assertEqual(tpl.DEFAULT_TEMPLATES["booru_result"], "")
        self.assertTrue(any(m["key"] == "booru_result" for m in tpl.TEMPLATE_META))
        tmap = tpl.toggle_map({})
        self.assertEqual(len(tmap), len(tpl.DEFAULT_TEMPLATES))
        self.assertTrue(all(tmap.values()))


class TestParseBooruCommand(unittest.TestCase):
    def test_direct_triggers_and_suffixes(self) -> None:
        cases = [
            ("dan", "初音", "search", "danbooru", "normal", "初音"),
            ("danbooru", "miku", "search", "danbooru", "normal", "miku"),
            ("dans", "miku", "search", "danbooru", "safe", "miku"),
            ("danboorus", "miku", "search", "danbooru", "safe", "miku"),
            ("ds", "miku", "search", "danbooru", "safe", "miku"),
            ("danr", "miku", "search", "danbooru", "r18", "miku"),
            ("danboorur", "miku", "search", "danbooru", "r18", "miku"),
            ("yande", "rem", "search", "yandere", "normal", "rem"),
            ("yande.re", "rem", "search", "yandere", "normal", "rem"),
            ("yandes", "rem", "search", "yandere", "safe", "rem"),
            ("yande.safe", "rem", "search", "yandere", "safe", "rem"),
            ("yandesafe", "rem", "search", "yandere", "safe", "rem"),
            ("ys", "rem", "search", "yandere", "safe", "rem"),
            ("yander", "rem", "search", "yandere", "r18", "rem"),
            ("boorutags", "", "reload_tags", "", "", ""),
            ("重载词库", "", "reload_tags", "", "", ""),
        ]
        for trig, args, exp_action, exp_site, exp_mode, exp_q in cases:
            with self.subTest(trigger=trig):
                res = bcmd.parse_booru_command(trig, args, {})
                self.assertEqual(res["action"], exp_action)
                self.assertEqual(res["site"], exp_site)
                self.assertEqual(res["rating_mode"], exp_mode)
                self.assertEqual(res["query"], exp_q)

    def test_booru_generic_site_dispatch(self) -> None:
        cfg = {
            "booru": {
                "enabled": True,
                "sites": {
                    "danbooru": {"enabled": False},
                    "yandere": {"enabled": True},
                },
            }
        }
        r1 = bcmd.parse_booru_command("booru", "r34r white_hair", cfg)
        self.assertEqual((r1["site"], r1["rating_mode"], r1["query"]), ("rule34", "r18", "white_hair"))

        r2 = bcmd.parse_booru_command("搜站", "konas cat_ears", cfg)
        self.assertEqual((r2["site"], r2["rating_mode"], r2["query"]), ("konachan", "safe", "cat_ears"))

        r3 = bcmd.parse_booru_command("booru", "gelr blue_eyes", cfg)
        self.assertEqual((r3["site"], r3["rating_mode"], r3["query"]), ("gelbooru", "r18", "blue_eyes"))

        # 首词非站点名 -> 回落已启用的默认站点（此处 danbooru 关闭、yandere 开启）
        r4 = bcmd.parse_booru_command("booru", "white_hair solo", cfg)
        self.assertEqual((r4["site"], r4["rating_mode"], r4["query"]), ("yandere", "normal", "white_hair solo"))


class TestHandleBooruCommand(unittest.IsolatedAsyncioTestCase):
    def setUp(self) -> None:
        bcmd.clear_recent_sent()
        self.td = tempfile.TemporaryDirectory(ignore_cleanup_errors=True)
        self.root = Path(self.td.name)
        self.db_path = self.root / "test.db"
        self.cache_dir = self.root / "Cache"
        _init_test_db(self.db_path)

    def tearDown(self) -> None:
        bcmd.clear_recent_sent()
        self.td.cleanup()

    def _base_cfg(self, **overrides: Any) -> dict[str, Any]:
        cfg: dict[str, Any] = {
            "booru": {
                "enabled": True,
                "q_as_r18": True,
                "sites": {
                    "danbooru": {"enabled": True},
                    "yandere": {"enabled": True},
                    "rule34": {"enabled": False},
                },
            },
            "commands": {
                "booru": {
                    "enabled": True,
                    "cooldown_sec": 30,
                    "daily_limit": 0,
                    "allow_r18": False,
                    "r18_blur": True,
                    "r18_send_image": True,
                    "overrides": {},
                }
            },
            "ratelimit": {
                "enabled": True,
                "private_unlimited": True,
            },
        }
        cfg.update(overrides)
        return cfg

    async def test_disabled_global_and_site_blocks_without_network(self) -> None:
        texts: list[str] = []
        images: list[tuple[Any, dict[str, Any]]] = []

        async def send_text(t: str) -> None:
            texts.append(t)

        async def send_image(p: Path, **kw: Any) -> None:
            images.append((p, kw))

        cfg_off = self._base_cfg()
        cfg_off["booru"]["enabled"] = False
        with patch.object(bcmd, "search_booru") as m_search:
            res = await bcmd.handle_booru_command(
                trigger="dan",
                args_text="miku",
                cfg=cfg_off,
                db_path=self.db_path,
                cache_dir=self.cache_dir,
                target_key="1001",
                user_id="2001",
                is_private=False,
                is_admin=False,
                send_text=send_text,
                send_image=send_image,
            )
            self.assertFalse(res["ok"])
            self.assertEqual(res["reason"], "disabled")
            m_search.assert_not_called()

        cfg_site_off = self._base_cfg()
        with patch.object(bcmd, "search_booru") as m_search:
            res2 = await bcmd.handle_booru_command(
                trigger="booru",
                args_text="r34 miku",
                cfg=cfg_site_off,
                db_path=self.db_path,
                cache_dir=self.cache_dir,
                target_key="1001",
                user_id="2001",
                is_private=False,
                is_admin=False,
                send_text=send_text,
                send_image=send_image,
            )
            self.assertFalse(res2["ok"])
            self.assertEqual(res2["reason"], "site_disabled")
            m_search.assert_not_called()
            self.assertTrue(any("未开启" in t for t in texts))

    async def test_r18_guard_and_q_as_r18_tightening(self) -> None:
        texts: list[str] = []
        sent: list[dict[str, Any]] = []

        async def send_text(t: str) -> None:
            texts.append(t)

        async def send_image(p: Path, **kw: Any) -> None:
            sent.append({"path": p, **kw})

        cfg = self._base_cfg()
        # 1) 未开 R18 群拒 danr / yander，不搜不扣 CD
        with patch.object(bcmd, "search_booru") as m_search:
            res = await bcmd.handle_booru_command(
                trigger="danr",
                args_text="miku",
                cfg=cfg,
                db_path=self.db_path,
                cache_dir=self.cache_dir,
                target_key="1001",
                user_id="2001",
                is_private=False,
                is_admin=False,
                send_text=send_text,
                send_image=send_image,
            )
            self.assertFalse(res["ok"])
            self.assertEqual(res["reason"], "r18_forbidden")
            m_search.assert_not_called()
            self.assertIn("未开启 R18", texts[-1])

        # 2) 未开 R18 且 q_as_r18=True 时，dan（normal）自动收紧为 safe
        fake_prov = _FakeProvider()
        captured_modes: list[str] = []

        async def fake_search(_conn: Any, _cfg: Any, **kw: Any) -> dict[str, Any]:
            captured_modes.append(kw["rating_mode"])
            return {"ok": True, "posts": [_make_post("101", rating="g")], "suggestions": []}

        with (
            patch.object(bcmd, "search_booru", side_effect=fake_search),
            patch.object(bcmd, "get_provider_by_site", return_value=fake_prov),
        ):
            res2 = await bcmd.handle_booru_command(
                trigger="dan",
                args_text="miku",
                cfg=cfg,
                db_path=self.db_path,
                cache_dir=self.cache_dir,
                target_key="1001",
                user_id="2002",
                is_private=False,
                is_admin=False,
                send_text=send_text,
                send_image=send_image,
            )
            self.assertTrue(res2["ok"])
            self.assertEqual(captured_modes, ["safe"])
            self.assertFalse(sent[-1]["is_r18"])
            self.assertFalse(sent[-1]["blur"])

        # 3) 群开了 R18 -> 放行 danr 并正确传 is_r18=True, blur=True
        cfg["commands"]["booru"]["overrides"]["1001"] = {"allow_r18": True, "r18_blur": True}

        async def fake_search_r18(_conn: Any, _cfg: Any, **kw: Any) -> dict[str, Any]:
            captured_modes.append(kw["rating_mode"])
            return {"ok": True, "posts": [_make_post("202", rating="e")], "suggestions": []}

        with (
            patch.object(bcmd, "search_booru", side_effect=fake_search_r18),
            patch.object(bcmd, "get_provider_by_site", return_value=fake_prov),
        ):
            res3 = await bcmd.handle_booru_command(
                trigger="danr",
                args_text="miku",
                cfg=cfg,
                db_path=self.db_path,
                cache_dir=self.cache_dir,
                target_key="1001",
                user_id="2003",
                is_private=False,
                is_admin=False,
                send_text=send_text,
                send_image=send_image,
            )
            self.assertTrue(res3["ok"])
            self.assertEqual(captured_modes[-1], "r18")
            self.assertTrue(sent[-1]["is_r18"])
            self.assertTrue(sent[-1]["blur"])

    async def test_cooldown_only_deducted_on_success_and_exemptions(self) -> None:
        texts: list[str] = []
        sent: list[Path] = []

        async def send_text(t: str) -> None:
            texts.append(t)

        async def send_image(p: Path, **_kw: Any) -> None:
            sent.append(p)

        cfg = self._base_cfg()

        # 1) 零结果不扣 CD，并输出 Top-3 中文纠错文案
        async def fake_empty(_conn: Any, _cfg: Any, **_kw: Any) -> dict[str, Any]:
            return {
                "ok": True,
                "posts": [],
                "suggestions": [
                    {"name": "hatsune_miku", "zh_name": "初音未来|MIKU"},
                    {"name": "kagamine_rin", "zh_name": "镜音铃"},
                    {"name": "megurine_luka", "zh_name": "巡音流歌"},
                    {"name": "extra_tag", "zh_name": "多余"},
                ],
            }

        with patch.object(bcmd, "search_booru", side_effect=fake_empty):
            r_empty = await bcmd.handle_booru_command(
                trigger="dan",
                args_text="初音",
                cfg=cfg,
                db_path=self.db_path,
                cache_dir=self.cache_dir,
                target_key="1001",
                user_id="3001",
                is_private=False,
                is_admin=False,
                send_text=send_text,
                send_image=send_image,
            )
            self.assertFalse(r_empty["ok"])
            self.assertEqual(r_empty["reason"], "no_results")
            self.assertIn("未找到相关图片，你要找的是否 [", texts[-1])
            self.assertIn("初音未来(hatsune_miku)", texts[-1])
            self.assertNotIn("多余", texts[-1])

        # 2) 下载失败（坏图/网络错）同样不扣 CD
        bad_prov = _FakeProvider(payload=b"<html>not an image</html>")

        async def fake_hit(_conn: Any, _cfg: Any, **_kw: Any) -> dict[str, Any]:
            return {"ok": True, "posts": [_make_post("301", rating="g")], "suggestions": []}

        with (
            patch.object(bcmd, "search_booru", side_effect=fake_hit),
            patch.object(bcmd, "get_provider_by_site", return_value=bad_prov),
        ):
            r_fail = await bcmd.handle_booru_command(
                trigger="dan",
                args_text="miku",
                cfg=cfg,
                db_path=self.db_path,
                cache_dir=self.cache_dir,
                target_key="1001",
                user_id="3001",
                is_private=False,
                is_admin=False,
                send_text=send_text,
                send_image=send_image,
            )
            self.assertFalse(r_fail["ok"])
            self.assertEqual(r_fail["reason"], "download_failed")

        # 3) 此时同一用户马上再发（正常下载）应成功放行并扣 CD
        good_prov = _FakeProvider()
        with (
            patch.object(bcmd, "search_booru", side_effect=fake_hit),
            patch.object(bcmd, "get_provider_by_site", return_value=good_prov),
        ):
            r_ok = await bcmd.handle_booru_command(
                trigger="dan",
                args_text="miku",
                cfg=cfg,
                db_path=self.db_path,
                cache_dir=self.cache_dir,
                target_key="1001",
                user_id="3001",
                is_private=False,
                is_admin=False,
                send_text=send_text,
                send_image=send_image,
            )
            self.assertTrue(r_ok["ok"])
            self.assertEqual(len(sent), 1)

            # 4) 立刻再次请求应被冷却拦截
            r_cd = await bcmd.handle_booru_command(
                trigger="dan",
                args_text="miku",
                cfg=cfg,
                db_path=self.db_path,
                cache_dir=self.cache_dir,
                target_key="1001",
                user_id="3001",
                is_private=False,
                is_admin=False,
                send_text=send_text,
                send_image=send_image,
            )
            self.assertFalse(r_cd["ok"])
            self.assertEqual(r_cd["reason"], "ratelimited")
            self.assertIn("冷却中", texts[-1])

            # 5) 超管与私聊豁免冷却
            r_admin = await bcmd.handle_booru_command(
                trigger="dan",
                args_text="miku",
                cfg=cfg,
                db_path=self.db_path,
                cache_dir=self.cache_dir,
                target_key="1001",
                user_id="3001",
                is_private=False,
                is_admin=True,
                send_text=send_text,
                send_image=send_image,
            )
            self.assertTrue(r_admin["ok"])

            r_priv = await bcmd.handle_booru_command(
                trigger="dan",
                args_text="miku",
                cfg=cfg,
                db_path=self.db_path,
                cache_dir=self.cache_dir,
                target_key="3001",
                user_id="3001",
                is_private=True,
                is_admin=False,
                send_text=send_text,
                send_image=send_image,
            )
            self.assertTrue(r_priv["ok"])

    async def test_sample_url_preferred_cache_reuse_and_dedup(self) -> None:
        sent_posts: list[str] = []

        async def send_text(_t: str) -> None:
            pass

        async def send_image(_p: Path, **kw: Any) -> None:
            sent_posts.append(str(kw["post"]["post_id"]))

        cfg = self._base_cfg()
        cfg["commands"]["booru"]["cooldown_sec"] = 0

        p1 = _make_post("501", rating="g")
        p2 = _make_post("502", rating="g")
        fake_prov = _FakeProvider()

        async def fake_search_two(_conn: Any, _cfg: Any, **_kw: Any) -> dict[str, Any]:
            return {"ok": True, "posts": [p1, p2], "suggestions": []}

        with (
            patch.object(bcmd, "search_booru", side_effect=fake_search_two),
            patch.object(bcmd, "get_provider_by_site", return_value=fake_prov),
        ):
            r1 = await bcmd.handle_booru_command(
                trigger="dan",
                args_text="miku",
                cfg=cfg,
                db_path=self.db_path,
                cache_dir=self.cache_dir,
                target_key="1001",
                user_id="4001",
                is_private=False,
                is_admin=False,
                send_text=send_text,
                send_image=send_image,
            )
            r2 = await bcmd.handle_booru_command(
                trigger="dan",
                args_text="miku",
                cfg=cfg,
                db_path=self.db_path,
                cache_dir=self.cache_dir,
                target_key="1001",
                user_id="4001",
                is_private=False,
                is_admin=False,
                send_text=send_text,
                send_image=send_image,
            )
            self.assertTrue(r1["ok"] and r2["ok"])
            # 连续两次在 2 张候选中不重复抽到同一张
            self.assertEqual(set(sent_posts), {"501", "502"})
            # 全部优先下载 sample_url 而非 file_url
            self.assertEqual(len(fake_prov.downloaded_urls), 2)
            for u in fake_prov.downloaded_urls:
                self.assertIn("/sample/", u)

            # 第 3 次抽中已缓存的图 -> 直接复用缓存，不产生新下载
            r3 = await bcmd.handle_booru_command(
                trigger="dan",
                args_text="miku",
                cfg=cfg,
                db_path=self.db_path,
                cache_dir=self.cache_dir,
                target_key="1001",
                user_id="4001",
                is_private=False,
                is_admin=False,
                send_text=send_text,
                send_image=send_image,
            )
            self.assertTrue(r3["ok"])
            self.assertTrue(r3["cached"])
            self.assertEqual(len(fake_prov.downloaded_urls), 2)

    async def test_boorutags_admin_only_and_rebuild_stats(self) -> None:
        texts: list[str] = []

        async def send_text(t: str) -> None:
            texts.append(t)

        async def send_image(_p: Path, **_kw: Any) -> None:
            pass

        dan_csv = self.root / "dan.csv"
        dan_csv.write_text(
            "English_name,type_id,trend,Chinese_name,aliases,class1,class2\n"
            "hatsune_miku,4,1000,初音未来|MIKU,miku,,\n",
            encoding="utf-8",
        )
        yan_csv = self.root / "yan.csv"
        yan_csv.write_text(
            "name,type,count,aliases1,aliases2,aliases3,aliases4,aliases5\n"
            "rem,character,500,蕾姆,,,,\n",
            encoding="utf-8",
        )
        tag_db = self.root / "tags.db"
        cfg = self._base_cfg()
        cfg["booru"]["tag_csv_paths"] = {"danbooru": str(dan_csv), "yandere": str(yan_csv)}

        # 非超管拒绝
        r_deny = await bcmd.handle_booru_command(
            trigger="boorutags",
            args_text="",
            cfg=cfg,
            db_path=self.db_path,
            cache_dir=self.cache_dir,
            target_key="1001",
            user_id="5001",
            is_private=False,
            is_admin=False,
            send_text=send_text,
            send_image=send_image,
            tag_db_path=tag_db,
        )
        self.assertFalse(r_deny["ok"])
        self.assertEqual(r_deny["reason"], "admin_only")
        self.assertIn("超", texts[-1])

        # 超管正常重建并返回统计
        r_ok = await bcmd.handle_booru_command(
            trigger="重载词库",
            args_text="",
            cfg=cfg,
            db_path=self.db_path,
            cache_dir=self.cache_dir,
            target_key="1001",
            user_id="1",
            is_private=True,
            is_admin=True,
            send_text=send_text,
            send_image=send_image,
            tag_db_path=tag_db,
        )
        self.assertTrue(r_ok["ok"])
        self.assertEqual(r_ok["stats"]["entries"], 2)
        self.assertGreaterEqual(r_ok["stats"]["aliases"], 3)
        self.assertIn("2 条词条", texts[-1])
        self.assertTrue(tag_db.is_file())


if __name__ == "__main__":
    unittest.main()
