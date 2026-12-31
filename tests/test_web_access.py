# 局域网访问支持与动态开关回归测试
# 用法：.venv\Scripts\python.exe tests\test_web_access.py
from __future__ import annotations

import asyncio
import json
import socket
import sys
import tempfile
from pathlib import Path
from typing import Any

import aiohttp
from aiohttp import web
from aiohttp.test_utils import TestClient, TestServer, make_mocked_request
from aiohttp.web_runner import GracefulExit

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))

import piext_access as access  # noqa: E402
import piext_web as webmod  # noqa: E402

FAILS: list[str] = []


def check(name: str, cond: bool, extra: str = "") -> None:
    print(("ok   " if cond else "FAIL ") + name + (f"  [{extra}]" if extra else ""))
    if not cond:
        FAILS.append(name)


def _pick_free_port() -> int:
    s = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
    try:
        s.bind(("0.0.0.0", 0))
        return int(s.getsockname()[1])
    finally:
        s.close()


# ------------------------------------------------------------------ 1. 配置规范化
def test_config_normalization() -> None:
    check("None 配置默认关闭", access.normalize_web_config(None) == {"lan_enabled": False})
    check("空配置默认关闭", access.is_lan_enabled({}) is False)
    check("损坏 web 字段默认关闭", access.is_lan_enabled({"web": "bad"}) is False)
    check("显式开启识别为 True", access.is_lan_enabled({"web": {"lan_enabled": True}}) is True)
    check("显式关闭识别为 False", access.is_lan_enabled({"web": {"lan_enabled": False}}) is False)

    check("缺口令视为默认口令", access.is_default_password({}) is True)
    check("空口令视为默认口令", access.is_default_password({"web_password": ""}) is True)
    check("piext 视为默认口令", access.is_default_password({"web_password": "piext"}) is True)
    check("自定义口令不是默认口令", access.is_default_password({"web_password": "secret99"}) is False)


# ------------------------------------------------------------------ 2. IP 判定
def test_ip_classification() -> None:
    for ip in ("127.0.0.1", "127.0.1.9", "::1", "[::1]", "::ffff:127.0.0.1"):
        check(f"环回 IP 允许: {ip}", access.is_loopback_ip(ip) is True)
        check(f"环回也是 LAN IP: {ip}", access.is_lan_ip(ip) is True)

    for ip in (
        "10.0.0.1",
        "172.16.0.1",
        "172.31.255.254",
        "192.168.1.50",
        "::ffff:192.168.1.50",
        "169.254.10.20",
        "100.64.0.1",
        "100.100.100.100",
        "100.127.255.254",
        "fe80::1",
        "fe80::1%12",
        "fc00::1",
        "fd12:3456:789a::1",
    ):
        check(f"私网/局域网 IP 允许: {ip}", access.is_lan_ip(ip) is True)
        check(f"私网非环回: {ip}", access.is_loopback_ip(ip) is False)

    for ip in (
        None,
        "",
        "not-an-ip",
        "0.0.0.0",
        "::",
        "8.8.8.8",
        "1.1.1.1",
        "223.5.5.5",
        "::ffff:8.8.8.8",
        "172.15.255.255",
        "172.32.0.1",
        "100.63.255.255",
        "100.128.0.1",
        "224.0.0.1",
        "ff02::1",
        "2001:4860:4860::8888",
    ):
        check(f"非局域网/无效 IP 拒绝: {ip!r}", access.is_lan_ip(ip) is False)

    check("关开关：本机允许", access.remote_allowed("127.0.0.1", False) is True)
    check("关开关：局域网拒绝", access.remote_allowed("192.168.1.50", False) is False)
    check("关开关：None 拒绝", access.remote_allowed(None, False) is False)
    check("开开关：局域网允许", access.remote_allowed("::ffff:192.168.1.50", True) is True)
    check("开开关：公网拒绝", access.remote_allowed("8.8.8.8", True) is False)
    check("开开关：None 拒绝", access.remote_allowed(None, True) is False)


# ------------------------------------------------------------------ 3. Origin 校验
def test_origin_allowed() -> None:
    port = 8765
    # 局域网关闭时
    check("关：127.0.0.1:8765 放行", access.origin_allowed("http://127.0.0.1:8765", "127.0.0.1:8765", port, False))
    check("关：localhost 默认 80 放行", access.origin_allowed("http://localhost", "localhost", port, False))
    check("关：https://localhost 默认 443 放行", access.origin_allowed("https://localhost", "localhost", port, False))
    check("关：[::1]:8765 放行", access.origin_allowed("http://[::1]:8765", "[::1]:8765", port, False))
    check("关：错误端口拒绝", not access.origin_allowed("http://127.0.0.1:9999", "127.0.0.1:8765", port, False))
    check("关：局域网 IP 拒绝", not access.origin_allowed("http://192.168.1.50:8765", "192.168.1.50:8765", port, False))
    check("关：非法 scheme 拒绝", not access.origin_allowed("javascript://127.0.0.1:8765", "127.0.0.1:8765", port, False))

    # 局域网开启时
    check("开：本机空 Host 放行", access.origin_allowed("http://127.0.0.1:8765", None, port, True))
    check("开：本机环回 Host 放行", access.origin_allowed("http://localhost:8765", "127.0.0.1:8765", port, True))
    check("开：本机 Origin 跨到局域网 Host 拒绝", not access.origin_allowed("http://127.0.0.1:8765", "192.168.1.50:8765", port, True))
    check("开：同源局域网 IPv4 放行", access.origin_allowed("http://192.168.1.50:8765", "192.168.1.50:8765", port, True))
    check("开：同源局域网默认端口 80 放行", access.origin_allowed("http://192.168.1.50", "192.168.1.50:80", port, True))
    check("开：同源局域网 HTTPS 默认 443 放行", access.origin_allowed("https://192.168.1.50", "192.168.1.50", port, True))
    check("开：同源 IPv6 ULA 放行", access.origin_allowed("http://[fd00::1]:8765", "[fd00::1]:8765", port, True))
    check("开：同源无点主机名放行", access.origin_allowed("http://my-nas:8765", "my-nas:8765", port, True))
    check("开：同源 .local 域名放行", access.origin_allowed("http://my-pc.local:8765", "my-pc.local:8765", port, True))
    check("开：同源 .lan 域名放行", access.origin_allowed("http://piext.lan:8765", "piext.lan:8765", port, True))
    host_name = socket.gethostname()
    if host_name:
        check("开：同源本机主机名放行", access.origin_allowed(f"http://{host_name}:8765", f"{host_name}:8765", port, True))

    # 跨站 / 伪造拦截
    check("开：跨站公网域名拒绝", not access.origin_allowed("https://evil.example.com", "192.168.1.50:8765", port, True))
    check("开：伪造公网域名同 Host 拒绝", not access.origin_allowed("http://evil.com:8765", "evil.com:8765", port, True))
    check("开：伪造公网 IP 同 Host 拒绝", not access.origin_allowed("http://8.8.8.8:8765", "8.8.8.8:8765", port, True))
    check("开：跨主机局域网 IP 拒绝", not access.origin_allowed("http://192.168.1.99:8765", "192.168.1.50:8765", port, True))
    check("开：跨端口局域网 IP 拒绝", not access.origin_allowed("http://192.168.1.50:9999", "192.168.1.50:8765", port, True))
    check("开：局域网 Origin 缺 Host 拒绝", not access.origin_allowed("http://192.168.1.50:8765", None, port, True))


# ------------------------------------------------------------------ 4. LAN IP 检测
def test_detect_lan_ips() -> None:
    info = access.detect_lan_ips()
    check("detect_lan_ips 返回字典含必要字段",
          all(k in info for k in ("primary", "ips", "others", "hostname")),
          str(info))
    if info["primary"]:
        check("primary 排在 ips 第一位", info["ips"] and info["ips"][0] == info["primary"], str(info["ips"]))
        check("primary 不在 others 里", info["primary"] not in info["others"])
    check("ips 中不含环回和 169.254",
          all(not ip.startswith("127.") and not ip.startswith("169.254.") for ip in info["ips"]),
          str(info["ips"]))


# ------------------------------------------------------------------ 5. 中间件与路由测试
async def test_middleware_and_routes() -> None:
    old_cfg_path = webmod.CONFIG_PATH
    old_ctrl = webmod._SERVER_CTRL
    old_port = webmod._BOUND_PORT
    old_tokens = set(webmod.TOKENS)

    with tempfile.TemporaryDirectory() as td:
        cfg_path = Path(td) / "config.json"
        cfg_path.write_text(
            json.dumps({"web_password": "pw_test_123", "web": {"lan_enabled": False}}, ensure_ascii=False),
            encoding="utf-8",
        )
        webmod.CONFIG_PATH = cfg_path
        webmod._SERVER_CTRL = None
        webmod._BOUND_PORT = 8765

        try:
            # 5a. 通过 TestClient 测 /api/web_access 与 /api/status
            app = webmod.build_app()
            async with TestClient(TestServer(app)) as client:
                r = await client.post("/api/login", json={"password": "pw_test_123"})
                check("测试账号登录 200", r.status == 200, f"status={r.status}")

                r = await client.get("/api/web_access")
                snap = await r.json()
                check("GET /api/web_access 200", r.status == 200)
                check("初始 lan_enabled=False", snap.get("lan_enabled") is False)
                check("自定义密码 default_password=False", snap.get("default_password") is False)
                check("本机请求 client_is_local=True", snap.get("client_is_local") is True)
                check("包含防火墙命令", "netsh advfirewall" in str(snap.get("firewall_cmd")))

                r = await client.get("/api/status")
                st = await r.json()
                check("/api/status 带 lan_enabled=False", st.get("lan_enabled") is False)
                check("/api/status 带 client_is_local=True", st.get("client_is_local") is True)

                # 非法请求体
                r = await client.post("/api/web_access", json={"lan_enabled": "yes"})
                check("POST /api/web_access 非布尔返回 400", r.status == 400, f"status={r.status}")

                # 开启局域网开关
                r = await client.post("/api/web_access", json={"lan_enabled": True})
                snap2 = await r.json()
                check("POST /api/web_access 开启 200", r.status == 200 and snap2.get("ok") is True)
                check("返回 lan_enabled=True", snap2.get("lan_enabled") is True)
                persisted = json.loads(cfg_path.read_text(encoding="utf-8"))
                check("临时 config.json 已持久化 lan_enabled=True",
                      persisted.get("web", {}).get("lan_enabled") is True)

                r = await client.get("/api/status")
                st2 = await r.json()
                check("/api/status 同步 lan_enabled=True", st2.get("lan_enabled") is True)

                # 关闭局域网开关
                r = await client.post("/api/web_access", json={"lan_enabled": False})
                snap3 = await r.json()
                check("POST /api/web_access 关闭 200", r.status == 200 and snap3.get("lan_enabled") is False)

            # 5b. 直接测 auth_mw + 宿主机保护（模拟不同 remote/Host/Origin）
            token = "test_token_lan_check"
            webmod.TOKENS.add(token)

            class _FakeTransport:
                def __init__(self, ip: str) -> None:
                    self._ip = ip

                def get_extra_info(self, name: str, default: Any = None) -> Any:
                    if name == "peername":
                        return (self._ip, 54321)
                    return default

            async def _dummy_ok(req: web.Request) -> web.Response:
                return web.json_response({"ok": True})

            # 关开关时：LAN IP 访问登录页、静态资源、API 全部 403
            req_lan_index = make_mocked_request("GET", "/", transport=_FakeTransport("192.168.1.50"))
            resp = await webmod.auth_mw(req_lan_index, _dummy_ok)
            check("关开关：LAN 访问 / 返回 403 HTML",
                  resp.status == 403 and resp.content_type == "text/html",
                  f"{resp.status} {resp.content_type}")

            req_lan_api = make_mocked_request("POST", "/api/login", transport=_FakeTransport("192.168.1.50"))
            resp = await webmod.auth_mw(req_lan_api, _dummy_ok)
            check("关开关：LAN 访问 /api/login 返回 403 JSON",
                  resp.status == 403 and resp.content_type == "application/json",
                  f"{resp.status} {resp.content_type}")

            req_lan_static = make_mocked_request("GET", "/static/offline.js", transport=_FakeTransport("192.168.1.50"))
            resp = await webmod.auth_mw(req_lan_static, _dummy_ok)
            check("关开关：LAN 访问 /static/* 返回 403", resp.status == 403)

            # 开启开关
            cfg_path.write_text(
                json.dumps({"web_password": "pw_test_123", "web": {"lan_enabled": True}}, ensure_ascii=False),
                encoding="utf-8",
            )

            # 开开关时：LAN IP 访问 / 放行，公网 IP 仍 403
            resp = await webmod.auth_mw(req_lan_index, _dummy_ok)
            check("开开关：LAN 访问 / 放行", resp.status == 200)

            req_pub_index = make_mocked_request("GET", "/", transport=_FakeTransport("8.8.8.8"))
            resp = await webmod.auth_mw(req_pub_index, _dummy_ok)
            check("开开关：公网 IP 访问 / 返回 403", resp.status == 403)

            req_pub_api = make_mocked_request("GET", "/api/status", transport=_FakeTransport("8.8.8.8"))
            resp = await webmod.auth_mw(req_pub_api, _dummy_ok)
            check("开开关：公网 IP 访问 /api/status 返回 403 JSON",
                  resp.status == 403 and resp.content_type == "application/json")

            # 开开关时：LAN 写请求 Origin 校验
            req_lan_good_post = make_mocked_request(
                "POST", "/api/web_access",
                headers={
                    "Host": "192.168.1.10:8765",
                    "Origin": "http://192.168.1.10:8765",
                    "Cookie": f"{webmod.COOKIE_NAME}={token}",
                },
                transport=_FakeTransport("192.168.1.50"),
            )
            resp = await webmod.auth_mw(req_lan_good_post, _dummy_ok)
            check("开开关：同源 LAN Origin 写请求放行", resp.status == 200)

            req_lan_bad_origin = make_mocked_request(
                "POST", "/api/web_access",
                headers={
                    "Host": "192.168.1.10:8765",
                    "Origin": "https://evil.com",
                    "Cookie": f"{webmod.COOKIE_NAME}={token}",
                },
                transport=_FakeTransport("192.168.1.50"),
            )
            resp = await webmod.auth_mw(req_lan_bad_origin, _dummy_ok)
            check("开开关：跨站公网 Origin 写请求 403", resp.status == 403)

            req_lan_bad_host = make_mocked_request(
                "POST", "/api/web_access",
                headers={
                    "Host": "192.168.1.10:8765",
                    "Origin": "http://192.168.1.99:8765",
                    "Cookie": f"{webmod.COOKIE_NAME}={token}",
                },
                transport=_FakeTransport("192.168.1.50"),
            )
            resp = await webmod.auth_mw(req_lan_bad_host, _dummy_ok)
            check("开开关：跨主机 LAN Origin 写请求 403", resp.status == 403)

            # 宿主机高危动作：远端调用返回 403
            req_remote_pick = make_mocked_request(
                "POST", "/api/fs/pickdir",
                headers={
                    "Host": "192.168.1.10:8765",
                    "Origin": "http://192.168.1.10:8765",
                    "Cookie": f"{webmod.COOKIE_NAME}={token}",
                },
                transport=_FakeTransport("192.168.1.50"),
            )
            resp = await webmod.auth_mw(req_remote_pick, webmod.h_fs_pickdir)
            check("远端调 /api/fs/pickdir 返回 403", resp.status == 403)

            req_remote_shutdown = make_mocked_request(
                "POST", "/api/shutdown",
                headers={
                    "Host": "192.168.1.10:8765",
                    "Origin": "http://192.168.1.10:8765",
                    "Cookie": f"{webmod.COOKIE_NAME}={token}",
                },
                transport=_FakeTransport("192.168.1.50"),
            )
            resp = await webmod.auth_mw(req_remote_shutdown, webmod.h_shutdown)
            check("远端调 /api/shutdown 返回 403", resp.status == 403)

            req_remote_open = make_mocked_request(
                "POST", "/api/download/open",
                headers={
                    "Host": "192.168.1.10:8765",
                    "Origin": "http://192.168.1.10:8765",
                    "Cookie": f"{webmod.COOKIE_NAME}={token}",
                    "Content-Type": "application/json",
                },
                payload=aiohttp.streams.EmptyStreamReader(),
                transport=_FakeTransport("192.168.1.50"),
            )
            # h_open_download_folder 需 JSON body，用 mock 的 json() 测即可
            async def _fake_json() -> dict[str, Any]:
                return {"kind": "root"}

            req_remote_open.json = _fake_json  # type: ignore[assignment]
            resp = await webmod.auth_mw(req_remote_open, webmod.h_open_download_folder)
            check("远端调 /api/download/open 返回 403", resp.status == 403)
        finally:
            webmod.CONFIG_PATH = old_cfg_path
            webmod._SERVER_CTRL = old_ctrl
            webmod._BOUND_PORT = old_port
            webmod.TOKENS.clear()
            webmod.TOKENS.update(old_tokens)


# ------------------------------------------------------------------ 6. 真实热切换测试
async def test_controller_hot_toggle() -> None:
    old_cfg_path = webmod.CONFIG_PATH
    old_ctrl = webmod._SERVER_CTRL
    old_port = webmod._BOUND_PORT
    old_tokens = set(webmod.TOKENS)

    lan_info = access.detect_lan_ips()
    primary_ip = lan_info["primary"]

    with tempfile.TemporaryDirectory() as td:
        cfg_path = Path(td) / "config.json"
        cfg_path.write_text(
            json.dumps({"web_password": "hot_toggle_pw", "web": {"lan_enabled": False}}, ensure_ascii=False),
            encoding="utf-8",
        )
        webmod.CONFIG_PATH = cfg_path
        port = _pick_free_port()
        webmod._BOUND_PORT = port

        app = webmod.build_app()
        ctrl = access.WebServerController(app, port=port, cli_host=None, initial_lan_enabled=False)
        webmod._SERVER_CTRL = ctrl

        try:
            await ctrl.start()
            check("初始 OFF 仅绑 127.0.0.1", ctrl.bound_hosts() == ["127.0.0.1"], str(ctrl.bound_hosts()))

            timeout = aiohttp.ClientTimeout(total=5)
            async with aiohttp.ClientSession(
                timeout=timeout, cookie_jar=aiohttp.CookieJar(unsafe=True)
            ) as local_cli:
                # 本机登录
                r = await local_cli.post(f"http://127.0.0.1:{port}/api/login", json={"password": "hot_toggle_pw"})
                check("热切换测试：本机登录 200", r.status == 200)

                if primary_ip:
                    # 初始 OFF 时，LAN IP 应连不上
                    refused = False
                    try:
                        async with aiohttp.ClientSession(timeout=aiohttp.ClientTimeout(total=1.5)) as lan_cli:
                            await lan_cli.get(f"http://{primary_ip}:{port}/")
                    except (aiohttp.ClientConnectorError, OSError, asyncio.TimeoutError):
                        refused = True
                    check(f"OFF 状态 LAN {primary_ip}:{port} 不可达", refused)

                # OFF -> ON
                r = await local_cli.post(
                    f"http://127.0.0.1:{port}/api/web_access",
                    json={"lan_enabled": True},
                    headers={"Origin": f"http://127.0.0.1:{port}"},
                )
                d1 = await r.json()
                check("热切换 OFF -> ON 200", r.status == 200 and d1.get("lan_enabled") is True)

                if primary_ip:
                    check("ON 后 bound_hosts 包含 primary_ip",
                          primary_ip in d1.get("bound_hosts", []),
                          str(d1.get("bound_hosts")))
                    check("ON 后 restart_needed=False", d1.get("restart_needed") is False)
                    check("ON 后 last_bind_error=None", d1.get("last_bind_error") is None, str(d1.get("last_bind_error")))

                    async with aiohttp.ClientSession(
                        timeout=timeout, cookie_jar=aiohttp.CookieJar(unsafe=True)
                    ) as lan_cli:
                        r = await lan_cli.get(f"http://{primary_ip}:{port}/")
                        check(f"ON 后真实 HTTP 访问 {primary_ip}:{port}/ 返回 200", r.status == 200)

                        r = await lan_cli.post(
                            f"http://{primary_ip}:{port}/api/login",
                            json={"password": "hot_toggle_pw"},
                        )
                        check("LAN 客户端真实登录 200", r.status == 200)

                        r = await lan_cli.get(f"http://{primary_ip}:{port}/api/web_access")
                        lan_snap = await r.json()
                        check("LAN 客户端 client_is_local=False",
                              lan_snap.get("client_is_local") is False,
                              f"client_ip={lan_snap.get('client_ip')}")

                        # 真实 LAN 连接测宿主机保护
                        r = await lan_cli.post(
                            f"http://{primary_ip}:{port}/api/fs/pickdir",
                            json={},
                            headers={"Origin": f"http://{primary_ip}:{port}"},
                        )
                        check("真实 LAN 调 /api/fs/pickdir 403", r.status == 403)

                        r = await lan_cli.post(
                            f"http://{primary_ip}:{port}/api/shutdown",
                            json={},
                            headers={"Origin": f"http://{primary_ip}:{port}"},
                        )
                        check("真实 LAN 调 /api/shutdown 403", r.status == 403)

                # ON -> OFF
                r = await local_cli.post(
                    f"http://127.0.0.1:{port}/api/web_access",
                    json={"lan_enabled": False},
                    headers={"Origin": f"http://127.0.0.1:{port}"},
                )
                d2 = await r.json()
                check("热切换 ON -> OFF 200", r.status == 200 and d2.get("lan_enabled") is False)
                check("OFF 后 bound_hosts 恢复仅 127.0.0.1",
                      d2.get("bound_hosts") == ["127.0.0.1"],
                      str(d2.get("bound_hosts")))
                check("OFF 后 restart_needed=False", d2.get("restart_needed") is False)

                if primary_ip:
                    await asyncio.sleep(0.35)
                    blocked_after_off = False
                    try:
                        async with aiohttp.ClientSession(timeout=aiohttp.ClientTimeout(total=1.5)) as lan_cli:
                            rr = await lan_cli.get(f"http://{primary_ip}:{port}/")
                            blocked_after_off = rr.status == 403
                    except (aiohttp.ClientConnectorError, OSError, asyncio.TimeoutError):
                        blocked_after_off = True
                    check("OFF 后 LAN 不可访问", blocked_after_off)

                # OFF -> ON 再次开启（验证端口释放无冲突）
                r = await local_cli.post(
                    f"http://127.0.0.1:{port}/api/web_access",
                    json={"lan_enabled": True},
                    headers={"Origin": f"http://127.0.0.1:{port}"},
                )
                d3 = await r.json()
                check("二次热切换 OFF -> ON 200 无绑定错误",
                      r.status == 200 and d3.get("last_bind_error") is None,
                      str(d3.get("last_bind_error")))
                if primary_ip:
                    check("二次 ON 后 restart_needed=False", d3.get("restart_needed") is False)
                    async with aiohttp.ClientSession(
                        timeout=timeout, cookie_jar=aiohttp.CookieJar(unsafe=True)
                    ) as lan_cli:
                        r = await lan_cli.get(f"http://{primary_ip}:{port}/")
                        check("二次 ON 后 LAN 再次可访问 200", r.status == 200)
        finally:
            await ctrl.stop()
            webmod._SERVER_CTRL = None

        # 6b. 启动时 initial_lan_enabled=True (0.0.0.0) -> 切 OFF 立即中间件 403 且标 restart_needed
        cfg_path.write_text(
            json.dumps({"web_password": "hot_toggle_pw", "web": {"lan_enabled": True}}, ensure_ascii=False),
            encoding="utf-8",
        )
        port2 = _pick_free_port()
        webmod._BOUND_PORT = port2
        app2 = webmod.build_app()
        ctrl2 = access.WebServerController(app2, port=port2, cli_host=None, initial_lan_enabled=True)
        webmod._SERVER_CTRL = ctrl2
        try:
            await ctrl2.start()
            check("initial_lan_enabled=True 启动绑 0.0.0.0",
                  ctrl2.bound_hosts() == ["0.0.0.0"] and ctrl2.bound_all is True)

            async with aiohttp.ClientSession(
                timeout=aiohttp.ClientTimeout(total=5),
                cookie_jar=aiohttp.CookieJar(unsafe=True),
            ) as local_cli:
                await local_cli.post(f"http://127.0.0.1:{port2}/api/login", json={"password": "hot_toggle_pw"})
                r = await local_cli.post(
                    f"http://127.0.0.1:{port2}/api/web_access",
                    json={"lan_enabled": False},
                    headers={"Origin": f"http://127.0.0.1:{port2}"},
                )
                d_off = await r.json()
                check("0.0.0.0 启动后切 OFF 标 restart_needed=True", d_off.get("restart_needed") is True)

                if primary_ip:
                    async with aiohttp.ClientSession(timeout=aiohttp.ClientTimeout(total=3)) as lan_cli:
                        r = await lan_cli.get(f"http://{primary_ip}:{port2}/")
                        check("0.0.0.0 切 OFF 后中间件立即 403 拦截 LAN", r.status == 403)
        finally:
            await ctrl2.stop()
            webmod.CONFIG_PATH = old_cfg_path
            webmod._SERVER_CTRL = old_ctrl
            webmod._BOUND_PORT = old_port
            webmod.TOKENS.clear()
            webmod.TOKENS.update(old_tokens)


# ------------------------------------------------------------------ 7. run_app_managed GracefulExit
def test_run_app_managed_graceful_exit() -> None:
    events: list[str] = []
    seen_ctrls: list[Any] = []

    app = web.Application()

    async def _on_start(_app: web.Application) -> None:
        events.append("startup")

        def _trigger() -> None:
            raise GracefulExit()

        asyncio.get_running_loop().call_later(0.08, _trigger)

    async def _on_clean(_app: web.Application) -> None:
        events.append("cleanup")

    app.on_startup.append(_on_start)
    app.on_cleanup.append(_on_clean)

    port = _pick_free_port()
    access.run_app_managed(
        app,
        port=port,
        cli_host="127.0.0.1",
        initial_lan_enabled=False,
        on_controller=lambda c: seen_ctrls.append(c),
    )
    check("run_app_managed 触发 startup 与 cleanup", events == ["startup", "cleanup"], str(events))
    check("on_controller 先绑定后置空",
          len(seen_ctrls) == 2 and isinstance(seen_ctrls[0], access.WebServerController) and seen_ctrls[1] is None)


# ------------------------------------------------------------------ 8. CLI -Lan (--host 0.0.0.0) 覆盖语义
async def test_cli_lan_override() -> None:
    app = web.Application()
    ctrl = access.WebServerController(app, port=0, cli_host="0.0.0.0", initial_lan_enabled=False)
    cfg = {"web": {"lan_enabled": False}}
    check("cli --host 0.0.0.0 初始有效开启 LAN", access.effective_lan_enabled(cfg, ctrl) is True)
    snap = ctrl.snapshot(cfg, request_remote="127.0.0.1")
    check("snapshot 同步反映 cli 覆盖开启", snap["lan_enabled"] is True)
    await ctrl.apply_lan_enabled(False)
    check("UI 手动切关后清除 cli 覆盖立即生效", access.effective_lan_enabled(cfg, ctrl) is False)


def main() -> int:
    test_config_normalization()
    test_ip_classification()
    test_origin_allowed()
    test_detect_lan_ips()
    asyncio.run(test_middleware_and_routes())
    asyncio.run(test_controller_hot_toggle())
    test_run_app_managed_graceful_exit()
    asyncio.run(test_cli_lan_override())

    print()
    if FAILS:
        print(f"FAILED {len(FAILS)}: {FAILS}")
        return 1
    print("ALL OK")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
