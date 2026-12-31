# 本地浏览页码跳转 + #图 HTTP 状态码分级报错 回归测试
# 用法：.venv\Scripts\python.exe tests\test_pager_and_errors.py
from __future__ import annotations

import asyncio
import json
import sys
import tempfile
from pathlib import Path
from typing import Any

import aiohttp
from aiohttp.test_utils import TestClient, TestServer

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))

import piext_commands as cmd  # noqa: E402
import piext_download as dl  # noqa: E402
import piext_library as lib  # noqa: E402
import piext_templates as tpl  # noqa: E402
import piext_web as webmod  # noqa: E402
import pixiv_watch as pw  # noqa: E402

FAILS: list[str] = []


def check(name: str, cond: bool, extra: str = "") -> None:
    print(("ok   " if cond else "FAIL ") + name + (f"  [{extra}]" if extra else ""))
    if not cond:
        FAILS.append(name)


def test_describe_work_error() -> None:
    msg_404 = pw.describe_work_error(123, "deleted", {"status": "deleted", "http_status": 404})
    check("404 deleted 包含 HTTP 404 与不存在", "HTTP 404" in msg_404 and "不存在" in msg_404, msg_404)

    msg_priv = pw.describe_work_error(123, "private", {"status": "private", "http_status": 404})
    check("404 private 提示非公开且不误报 ID 不对", "非公开" in msg_priv and "ID 不对" not in msg_priv, msg_priv)

    msg_priv200 = pw.describe_work_error(123, "private", {"status": "private", "http_status": 200})
    check("200 private 提示非公开", "非公开" in msg_priv200 and "无法查看" in msg_priv200, msg_priv200)

    msg_401 = pw.describe_work_error(123, "auth", {"status": "auth", "http_status": 401})
    check("401 auth 提示 Cookie 失效", "HTTP 401" in msg_401 and "Cookie" in msg_401, msg_401)

    msg_403 = pw.describe_work_error(123, "auth", {"status": "auth", "http_status": 403})
    check("403 auth 提示拒绝访问/风控", "HTTP 403" in msg_403 and ("拒绝" in msg_403 or "风控" in msg_403), msg_403)

    msg_400 = pw.describe_work_error(123, "transient", {"status": "transient", "http_status": 400})
    check("400 提示参数无效", "HTTP 400" in msg_400, msg_400)

    msg_429 = pw.describe_work_error(123, "transient", {"status": "transient", "http_status": 429})
    check("429 提示限流", "HTTP 429" in msg_429 and "限流" in msg_429, msg_429)

    msg_502 = pw.describe_work_error(123, "transient", {"status": "transient", "http_status": 502})
    check("502 提示服务器异常", "HTTP 502" in msg_502 and "服务器异常" in msg_502, msg_502)

    msg_418 = pw.describe_work_error(123, "transient", {"status": "transient", "http_status": 418})
    check("其他状态码 418 带出 HTTP 418", "HTTP 418" in msg_418, msg_418)

    msg_to = pw.describe_work_error(123, "transient", {"status": "transient", "exc_type": "TimeoutError"})
    check("TimeoutError 提示超时与网络波动", "超时" in msg_to and "波动" in msg_to, msg_to)

    msg_proxy = pw.describe_work_error(
        123, "transient", {"status": "transient", "exc_type": "ClientProxyConnectionError"}
    )
    check("Proxy 错误提示代理连接失败", "代理连接失败" in msg_proxy, msg_proxy)

    msg_conn = pw.describe_work_error(
        123, "transient", {"status": "transient", "exc_type": "ClientConnectorError"}
    )
    check("Connector 错误提示网络连接失败", "网络连接失败" in msg_conn, msg_conn)

    msg_json = pw.describe_work_error(
        123, "transient", {"status": "transient", "exc_type": "JSONDecodeError"}
    )
    check("JSONDecodeError 提示返回内容异常", "返回内容异常" in msg_json, msg_json)

    msg_empty = pw.describe_work_error(
        123, "transient", {"status": "transient", "http_status": 200, "message": "empty body"}
    )
    check("200 empty body 提示返回内容异常", "返回内容异常" in msg_empty, msg_empty)

    msg_200_msg = pw.describe_work_error(
        123, "transient", {"status": "transient", "http_status": 200, "message": "維護中"}
    )
    check("200 error message 透传错误内容", "維護中" in msg_200_msg, msg_200_msg)

    msg_fb = pw.describe_work_error(123, "transient", None)
    check("兜底提示提及网络波动且不误报 ID 不对", "网络波动" in msg_fb and "ID 不对" not in msg_fb, msg_fb)


def test_pixiv_client_last_error() -> None:
    class FakeResp:
        def __init__(
            self,
            status: int,
            payload: dict[str, Any] | None = None,
            raise_exc: Exception | None = None,
        ) -> None:
            self.status = status
            self._payload = payload
            self._raise_exc = raise_exc

        async def __aenter__(self) -> FakeResp:
            if self._raise_exc is not None:
                raise self._raise_exc
            return self

        async def __aexit__(self, *exc: object) -> None:
            return None

        async def json(self, content_type: Any = None) -> Any:
            if isinstance(self._payload, Exception):
                raise self._payload
            return self._payload

    class FakeSession:
        def __init__(self, responder) -> None:
            self._responder = responder

        def get(self, url: str, proxy: Any = None):
            return self._responder(url)

    async def run() -> None:
        client = pw.PixivClient({"pixivcookie": "PHPSESSID=test", "proxy": ""})
        pw.BASE_DELAY = 0.0  # 加速测试
        pw.RANDOM_DELAY = 0.0

        # 404
        client.session = FakeSession(lambda _u: FakeResp(404, {"error": True, "message": "該当作品が見つかりません"}))
        d, st = await client._get_json_status("https://example.invalid/404", retries=1)
        check("404 记录 http_status=404", d is None and st == "deleted" and client.last_error["http_status"] == 404, str(client.last_error))

        # 401 & 403
        client.session = FakeSession(lambda _u: FakeResp(401))
        _, st401 = await client._get_json_status("https://example.invalid/401", retries=1)
        check("401 记录 http_status=401", st401 == "auth" and client.last_error["http_status"] == 401, str(client.last_error))

        client.session = FakeSession(lambda _u: FakeResp(403))
        _, st403 = await client._get_json_status("https://example.invalid/403", retries=1)
        check("403 记录 http_status=403", st403 == "auth" and client.last_error["http_status"] == 403, str(client.last_error))

        # 400
        client.session = FakeSession(lambda _u: FakeResp(400, {"error": True, "message": "bad"}))
        _, st400 = await client._get_json_status("https://example.invalid/400", retries=2)
        check("400 记录 http_status=400", st400 == "transient" and client.last_error["http_status"] == 400, str(client.last_error))

        # 429 & 502
        client.session = FakeSession(lambda _u: FakeResp(429))
        _, st429 = await client._get_json_status("https://example.invalid/429", retries=1)
        check("429 记录 http_status=429", st429 == "transient" and client.last_error["http_status"] == 429, str(client.last_error))

        client.session = FakeSession(lambda _u: FakeResp(502))
        _, st502 = await client._get_json_status("https://example.invalid/502", retries=1)
        check("502 记录 http_status=502", st502 == "transient" and client.last_error["http_status"] == 502, str(client.last_error))

        # TimeoutError
        client.session = FakeSession(lambda _u: FakeResp(200, raise_exc=asyncio.TimeoutError("timed out")))
        _, st_to = await client._get_json_status("https://example.invalid/to", retries=1)
        check(
            "TimeoutError 记录 exc_type 且 http_status=None",
            st_to == "transient"
            and client.last_error["http_status"] is None
            and client.last_error["exc_type"] == "TimeoutError",
            str(client.last_error),
        )

        # 200 成功清空旧错误
        client.session = FakeSession(lambda _u: FakeResp(200, {"error": False, "body": {"title": "ok"}}))
        d_ok, st_ok = await client._get_json_status("https://example.invalid/ok", retries=1)
        check(
            "200 成功重置 last_error",
            st_ok == "ok" and d_ok is not None and client.last_error["status"] == "ok" and client.last_error["http_status"] == 200,
            str(client.last_error),
        )

    old_base = pw.BASE_DELAY
    old_rand = pw.RANDOM_DELAY
    try:
        asyncio.run(run())
    finally:
        pw.BASE_DELAY = old_base
        pw.RANDOM_DELAY = old_rand


def test_cmd_random_setu_direct_pid_errors() -> None:
    class FakeCtx:
        def __init__(self) -> None:
            self.kind = "group"
            self.target_no = 10001
            self.sender_no = 20002
            self.replies: list[str] = []

        async def say(self, text: str) -> None:
            self.replies.append(text)

    scenarios = [
        ("502", {}, "transient", {"status": "transient", "http_status": 502, "exc_type": "ClientError", "message": "HTTP 502"}, "HTTP 502"),
        ("429", {}, "transient", {"status": "transient", "http_status": 429, "exc_type": "ClientError", "message": "HTTP 429"}, "HTTP 429"),
        ("404", {}, "deleted", {"status": "deleted", "http_status": 404, "exc_type": "", "message": ""}, "HTTP 404"),
        ("Timeout", {}, "transient", {"status": "transient", "http_status": None, "exc_type": "TimeoutError", "message": ""}, "超时"),
    ]

    with tempfile.TemporaryDirectory(ignore_cleanup_errors=True) as td:
        db_path = Path(td) / "t.db"
        old_db = pw.DB_PATH
        old_cfg_loader = cmd.load_config
        old_pw_cfg = pw.load_config
        old_client_cls = pw.PixivClient
        old_local_imgs = lib.local_images
        try:
            pw.DB_PATH = db_path
            pw.db_init()
            cfg = {
                "pixivcookie": "PHPSESSID=test",
                "proxy": "",
                "pathHome": str(Path(td) / "dl"),
                "setu": {"enabled": True, "hint_enabled": False},
            }
            cmd.load_config = lambda: cfg
            pw.load_config = lambda: cfg
            lib.local_images = lambda pid, root: None

            for label, detail, st, err_info, expect_substr in scenarios:
                class StubClient:
                    def __init__(self, _cfg) -> None:
                        self.last_error = dict(err_info)

                    async def __aenter__(self):
                        return self

                    async def __aexit__(self, *exc):
                        return None

                    async def work_detail_with_status(self, pid: int):
                        return dict(detail), st

                pw.PixivClient = StubClient
                ctx = FakeCtx()
                asyncio.run(cmd.cmd_random_setu(ctx, ["98765432"]))
                reply = ctx.replies[-1] if ctx.replies else ""
                check(
                    f"cmd_random_setu {label} 返回对应原因",
                    expect_substr in reply and "ID 不对，或者不存在" not in reply,
                    reply,
                )
        finally:
            pw.DB_PATH = old_db
            cmd.load_config = old_cfg_loader
            pw.load_config = old_pw_cfg
            pw.PixivClient = old_client_cls
            lib.local_images = old_local_imgs


def test_offline_pager_static() -> None:
    js = (ROOT / "static" / "offline.js").read_text(encoding="utf-8")
    css = (ROOT / "static" / "offline.css").read_text(encoding="utf-8")
    check("offline.js 包含页码输入框 ox_page_jump", 'id="ox_page_jump"' in js)
    check("offline.js 包含跳转按钮 data-act=page-jump", 'data-act="page-jump"' in js)
    check("offline.js 处理 page-jump 点击", 'act === "page-jump"' in js)
    check("offline.js 处理 ox_page_jump 回车", 'ev.target.id === "ox_page_jump" && ev.key === "Enter"' in js)
    check("offline.css 包含 .ox-pager-jump 与 .ox-pager-input", ".ox-pager-jump" in css and ".ox-pager-input" in css)


def test_blocked_templates() -> None:
    check(
        "DEFAULT_TEMPLATES 包含 setu_r18_blocked 与 setu_ai_blocked",
        "setu_r18_blocked" in tpl.DEFAULT_TEMPLATES and "setu_ai_blocked" in tpl.DEFAULT_TEMPLATES,
    )
    r18_meta = next((m for m in tpl.TEMPLATE_META if m["key"] == "setu_r18_blocked"), None)
    ai_meta = next((m for m in tpl.TEMPLATE_META if m["key"] == "setu_ai_blocked"), None)
    check(
        "TEMPLATE_META 包含点播组 R18/AI 拦截模板",
        bool(r18_meta and r18_meta.get("group") == "点播" and ai_meta and ai_meta.get("group") == "点播"),
    )
    tmap = tpl.toggle_map({})
    check(
        "默认 toggle_map 中 R18/AI 拦截模板为开启",
        tmap.get("setu_r18_blocked") is True and tmap.get("setu_ai_blocked") is True,
    )

    class FakeCtx:
        def __init__(self) -> None:
            self.kind = "group"
            self.target_no = 10001
            self.sender_no = 20002
            self.replies: list[str] = []

        async def say(self, text: str) -> None:
            self.replies.append(text)

    r18_detail = {
        "id": 98765432,
        "title": "测试插画",
        "userId": "555",
        "userName": "画师A",
        "xRestrict": 1,
        "aiType": 0,
        "pageCount": 1,
        "tags": {"tags": [{"tag": "原创"}]},
        "urls": {"original": "https://i.pximg.net/img-original/a_p0.jpg"},
    }
    ai_detail = {
        "id": 88887777,
        "title": "AI插画",
        "userId": "666",
        "userName": "画师B",
        "xRestrict": 0,
        "aiType": 2,
        "pageCount": 1,
        "tags": {"tags": []},
        "urls": {"original": "https://i.pximg.net/img-original/b_p0.jpg"},
    }

    with tempfile.TemporaryDirectory(ignore_cleanup_errors=True) as td:
        db_path = Path(td) / "t.db"
        cfg_path = Path(td) / "config.json"
        old_db = pw.DB_PATH
        old_cfg_loader = cmd.load_config
        old_pw_cfg = pw.load_config
        old_client_cls = pw.PixivClient
        old_local_imgs = lib.local_images
        old_web_cfg = webmod.CONFIG_PATH
        try:
            pw.DB_PATH = db_path
            pw.db_init()
            lib.local_images = lambda pid, root: None

            def make_client(detail: dict[str, Any]):
                class StubClient:
                    def __init__(self, _cfg) -> None:
                        self.last_error = {"status": "ok", "http_status": 200, "exc_type": "", "message": ""}

                    async def __aenter__(self):
                        return self

                    async def __aexit__(self, *exc):
                        return None

                    async def work_detail_with_status(self, pid: int):
                        return dict(detail), "ok"

                return StubClient

            # 1) 默认模板（关掉开搜提示，只测拦截回执）
            cfg1 = {
                "pixivcookie": "PHPSESSID=test",
                "proxy": "",
                "pathHome": str(Path(td) / "dl"),
                "setu": {"enabled": True, "allow_r18": False, "allow_ai": False},
                "templates": {"setu_hint_enabled": False},
            }
            cmd.load_config = lambda: cfg1
            pw.load_config = lambda: cfg1
            pw.PixivClient = make_client(r18_detail)
            c1 = FakeCtx()
            asyncio.run(cmd.cmd_random_setu(c1, ["98765432"]))
            check("R18 拦截默认文案正确", c1.replies == ["作品 98765432 是 R18，这边没开 R18 权限"], str(c1.replies))

            # 2) 自定义 R18 文案 + 占位符
            cfg2 = {
                **cfg1,
                "templates": {"setu_hint_enabled": False, "setu_r18_blocked": "不许看 {IllustTitle}（{PixivId}）！"},
            }
            cmd.load_config = lambda: cfg2
            pw.load_config = lambda: cfg2
            c2 = FakeCtx()
            asyncio.run(cmd.cmd_random_setu(c2, ["98765432"]))
            check("R18 拦截支持自定义占位符", c2.replies == ["不许看 测试插画（98765432）！"], str(c2.replies))

            # 3) 关闭 R18 拦截开关 -> 不回复任何文字且不发图
            cfg3 = {
                **cfg1,
                "templates": {"setu_hint_enabled": False, "toggle": {"setu_r18_blocked": False}},
            }
            cmd.load_config = lambda: cfg3
            pw.load_config = lambda: cfg3
            c3 = FakeCtx()
            asyncio.run(cmd.cmd_random_setu(c3, ["98765432"]))
            check("R18 拦截关掉提示开关时不发提示", c3.replies == [], str(c3.replies))

            # 4) 自定义 AI 拦截文案
            cfg4 = {
                **cfg1,
                "templates": {"setu_hint_enabled": False, "setu_ai_blocked": "{PixivId} 是 {UserName} 的 AI 图"},
            }
            cmd.load_config = lambda: cfg4
            pw.load_config = lambda: cfg4
            pw.PixivClient = make_client(ai_detail)
            c4 = FakeCtx()
            asyncio.run(cmd.cmd_random_setu(c4, ["88887777"]))
            check("AI 拦截支持自定义占位符", c4.replies == ["88887777 是 画师B 的 AI 图"], str(c4.replies))

            # 5) Web API 读取与保存 /api/templates
            cfg_path.write_text(json.dumps({"web_password": "pw123", "templates": {}}), encoding="utf-8")
            webmod.CONFIG_PATH = cfg_path

            async def run_web() -> None:
                app = webmod.build_app()
                async with TestClient(TestServer(app)) as wc:
                    r = await wc.post("/api/login", json={"password": "pw123"})
                    check("templates 测试登录 200", r.status == 200)
                    r_get = await wc.get("/api/templates")
                    dg = await r_get.json()
                    meta_keys = {m["key"] for m in dg.get("meta") or []}
                    check(
                        "GET /api/templates 返回 R18/AI 拦截模板",
                        r_get.status == 200
                        and "setu_r18_blocked" in (dg.get("templates") or {})
                        and {"setu_r18_blocked", "setu_ai_blocked"}.issubset(meta_keys),
                    )
                    r_post = await wc.post(
                        "/api/templates",
                        json={
                            "setu_r18_blocked": "禁止色色 {PixivId}",
                            "toggle": {"setu_r18_blocked": False},
                        },
                    )
                    dp = await r_post.json()
                    check(
                        "POST /api/templates 保存自定义 R18 拦截文案与开关",
                        r_post.status == 200
                        and dp["templates"]["setu_r18_blocked"] == "禁止色色 {PixivId}"
                        and dp["toggle"]["setu_r18_blocked"] is False,
                        str(dp),
                    )

            asyncio.run(run_web())
        finally:
            pw.DB_PATH = old_db
            cmd.load_config = old_cfg_loader
            pw.load_config = old_pw_cfg
            pw.PixivClient = old_client_cls
            lib.local_images = old_local_imgs
            webmod.CONFIG_PATH = old_web_cfg


def test_setu_independent_thresholds() -> None:
    from datetime import datetime, timedelta, timezone

    class FakeCtx:
        def __init__(self) -> None:
            self.kind = "group"
            self.target_no = 10001
            self.sender_no = 20002
            self.bot = None
            self.reply_to = 10001
            self.replies: list[str] = []

        async def say(self, text: str) -> None:
            self.replies.append(text)

    # 模拟涂山小玉场景：10 天前发布，浏览 1556，收藏 374（收藏率 ~24%）
    old_ts = (datetime.now(timezone.utc) - timedelta(days=10)).isoformat()
    sample_detail = {
        "id": 152727076,
        "title": "涂山小玉测试",
        "userId": "999",
        "userName": "Mmu目",
        "xRestrict": 1,  # 即便还是 R18，也不应被推送侧 r18_target=1.5 放大门槛
        "aiType": 0,
        "bookmarkCount": 374,
        "likeCount": 100,
        "viewCount": 1556,
        "pageCount": 1,
        "createDate": old_ts,
        "tags": {"tags": [{"tag": "涂山小玉"}]},
        "urls": {"regular": "https://i.pximg.net/img-master/a_p0.jpg"},
    }

    with tempfile.TemporaryDirectory(ignore_cleanup_errors=True) as td:
        db_path = Path(td) / "t.db"
        cfg_path = Path(td) / "config.json"
        fake_img = Path(td) / "152727076_p0_regular.jpg"
        fake_img.write_bytes(b"\xff\xd8\xff\xd9")

        old_db = pw.DB_PATH
        old_cfg_loader = cmd.load_config
        old_pw_cfg = pw.load_config
        old_client_cls = pw.PixivClient
        old_cands = cmd._candidates_by_mode
        old_fill = dl.fill_setu_cache
        old_send = cmd._send_images_smart
        old_blur = cmd._blur_for_r18
        old_web_cfg = webmod.CONFIG_PATH
        try:
            pw.DB_PATH = db_path
            pw.db_init()

            class StubClient:
                def __init__(self, _cfg) -> None:
                    self.last_error = {"status": "ok", "http_status": 200, "exc_type": "", "message": ""}

                async def __aenter__(self):
                    return self

                async def __aexit__(self, *exc):
                    return None

                async def work_detail(self, pid: int):
                    return dict(sample_detail)

            async def fake_cands(*_a, **_kw):
                return [152727076], "涂山小玉", "指定标签"

            async def fake_fill(*_a, **_kw):
                return [str(fake_img)], [], "cache"

            async def fake_send(*_a, **_kw):
                return True, ""

            async def fake_blur(_cfg, imgs, _is_r18):
                return imgs

            pw.PixivClient = StubClient
            cmd._candidates_by_mode = fake_cands
            dl.fill_setu_cache = fake_fill
            cmd._send_images_smart = fake_send
            cmd._blur_for_r18 = fake_blur

            # 1) 推送侧设了严格门槛（每小时 40、保质期 1 天、R18倍率 1.5），点播只设 30 收藏 + 0.05 收藏率，其余 0
            cfg1 = {
                "pixivcookie": "PHPSESSID=test",
                "proxy": "",
                "pathHome": str(Path(td) / "dl"),
                "quality": {
                    "min_bookmark": 500,
                    "min_book_per_hour": 40,
                    "min_book_rate": 0.2,
                    "tag_shelf_life": 86400,
                    "min_age_hours": 1.0,
                    "r18_target": 1.5,
                },
                "setu": {
                    "enabled": True,
                    "allow_r18": True,
                    "allow_ai": True,
                    "no_hit_action": "fallback",
                    "min_bookmark": 30,
                    "min_book_rate": 0.05,
                    "min_book_per_hour": 0,
                    "shelf_life_days": 0,
                    "min_age_hours": 0,
                    "split_text_image": True,
                },
                "templates": {"setu_hint_enabled": False},
            }
            cmd.load_config = lambda: cfg1
            pw.load_config = lambda: cfg1
            c1 = FakeCtx()
            asyncio.run(cmd.cmd_random_setu(c1, ["涂山小玉"]))
            joined1 = "\n".join(c1.replies)
            check(
                "点播不继承推送侧增速/保质期/倍率，10天老图直接达标（无兜底提示）",
                "没挑到达标的图" not in joined1 and "152727076" in joined1,
                joined1,
            )

            # 2) 当点播自身显式设置 shelf_life_days=7 时，10 天老图应落入兜底
            cfg2 = {
                **cfg1,
                "setu": {**cfg1["setu"], "shelf_life_days": 7},
            }
            cmd.load_config = lambda: cfg2
            pw.load_config = lambda: cfg2
            c2 = FakeCtx()
            asyncio.run(cmd.cmd_random_setu(c2, ["涂山小玉"]))
            joined2 = "\n".join(c2.replies)
            check("点播自身开启 shelf_life_days=7 会正确过滤 10 天老图", "没挑到达标的图" in joined2, joined2)

            # 3) 当点播自身显式设置 min_book_per_hour=50 时，240h * 50 = 12000 > 374 应落入兜底
            cfg3 = {
                **cfg1,
                "setu": {**cfg1["setu"], "min_book_per_hour": 50},
            }
            cmd.load_config = lambda: cfg3
            pw.load_config = lambda: cfg3
            c3 = FakeCtx()
            asyncio.run(cmd.cmd_random_setu(c3, ["涂山小玉"]))
            joined3 = "\n".join(c3.replies)
            check("点播自身开启 min_book_per_hour=50 会正确生效", "没挑到达标的图" in joined3, joined3)

            # 4) Web API 读写与校验新增点播门槛字段
            cfg_path.write_text(json.dumps({"web_password": "pw123", "setu": {}}), encoding="utf-8")
            webmod.CONFIG_PATH = cfg_path

            async def run_web() -> None:
                app = webmod.build_app()
                async with TestClient(TestServer(app)) as wc:
                    await wc.post("/api/login", json={"password": "pw123"})
                    r_get = await wc.get("/api/setu")
                    dg = await r_get.json()
                    check(
                        "GET /api/setu 返回默认 min_book_per_hour/shelf_life_days/min_age_hours",
                        r_get.status == 200
                        and dg["setu"]["min_book_per_hour"] == 0
                        and dg["setu"]["shelf_life_days"] == 0
                        and dg["setu"]["min_age_hours"] == 0.0,
                        str(dg.get("setu")),
                    )
                    r_post = await wc.post(
                        "/api/setu",
                        json={"min_book_per_hour": 12, "shelf_life_days": 30, "min_age_hours": 1.5},
                    )
                    dp = await r_post.json()
                    check(
                        "POST /api/setu 保存新增点播门槛",
                        r_post.status == 200
                        and dp["setu"]["min_book_per_hour"] == 12
                        and dp["setu"]["shelf_life_days"] == 30
                        and dp["setu"]["min_age_hours"] == 1.5,
                        str(dp.get("setu")),
                    )
                    r_bad = await wc.post("/api/setu", json={"min_age_hours": 100})
                    check("POST /api/setu min_age_hours 超范围返回 400", r_bad.status == 400)

            asyncio.run(run_web())
        finally:
            pw.DB_PATH = old_db
            cmd.load_config = old_cfg_loader
            pw.load_config = old_pw_cfg
            pw.PixivClient = old_client_cls
            cmd._candidates_by_mode = old_cands
            dl.fill_setu_cache = old_fill
            cmd._send_images_smart = old_send
            cmd._blur_for_r18 = old_blur
            webmod.CONFIG_PATH = old_web_cfg


def test_userpeek_fix() -> None:
    html = (ROOT / "webui.html").read_text(encoding="utf-8")
    m_start = html.find("async function peekUser()")
    m_end = html.find("function renderUserPeek()", m_start)
    peek_user_src = html[m_start:m_end] if m_start != -1 and m_end != -1 else ""
    check(
        "peekUser() 仅更新 renderUserPeek() 而不重绘整个页面",
        "renderUserPeek();" in peek_user_src and "\n    render();" not in peek_user_src,
    )
    check(
        "render() 下载页同时调用 renderPeek 和 renderUserPeek",
        'if (S.page === "download") { renderPeek(); renderUserPeek();' in html,
    )

    with tempfile.TemporaryDirectory(ignore_cleanup_errors=True) as td:
        cfg_path = Path(td) / "config.json"
        cfg_path.write_text(
            json.dumps({
                "web_password": "pw123",
                "pixivcookie": "PHPSESSID=test",
                "download": {"preview": False},
            }),
            encoding="utf-8",
        )
        old_web_cfg = webmod.CONFIG_PATH
        old_client_cls = pw.PixivClient
        try:
            webmod.CONFIG_PATH = cfg_path

            class StubClient:
                def __init__(self, _cfg) -> None:
                    pass

                async def __aenter__(self):
                    return self

                async def __aexit__(self, *exc):
                    return None

                async def user_all_pids(self, uid: int):
                    return [101, 102]

                async def user_works(self, uid: int, pids):
                    return {
                        "101": {"title": "图一", "pageCount": 2, "illustType": 0, "urls": {"small": "https://x/1.jpg"}},
                        "102": {"title": "动图二", "pageCount": 1, "illustType": 2, "urls": {"small": "https://x/2.jpg"}},
                    }

                async def user_name(self, uid: int):
                    return "画师测试"

            pw.PixivClient = StubClient

            async def run_web() -> None:
                app = webmod.build_app()
                async with TestClient(TestServer(app)) as wc:
                    await wc.post("/api/login", json={"password": "pw123"})
                    r = await wc.get("/api/download/userpeek?uid=777&limit=12")
                    d = await r.json()
                    check(
                        "preview=False 时 GET /api/download/userpeek 返回 200 且保留元数据/清空 thumb",
                        r.status == 200
                        and d.get("preview") is False
                        and d.get("user_name") == "画师测试"
                        and d.get("count") == 2
                        and all(it.get("thumb") == "" for it in d.get("items") or []),
                        str(d),
                    )
                    r_img = await wc.get("/api/download/peekimg?pid=101&p=0&size=small")
                    check("preview=False 时 peekimg 仍拦截图床返回 403", r_img.status == 403)

            asyncio.run(run_web())
        finally:
            webmod.CONFIG_PATH = old_web_cfg
            pw.PixivClient = old_client_cls


if __name__ == "__main__":
    test_describe_work_error()
    test_pixiv_client_last_error()
    test_cmd_random_setu_direct_pid_errors()
    test_offline_pager_static()
    test_blocked_templates()
    test_setu_independent_thresholds()
    test_userpeek_fix()
    print(f"\n总计失败：{len(FAILS)}")
    if FAILS:
        raise SystemExit(1)
