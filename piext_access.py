"""piext_access.py —— piext WebUI 局域网访问控制、来源校验、IP 检测与热切换监听。

本模块将局域网访问相关逻辑与 piext_web.py 业务路由解耦：
  * 配置规范化（config.json["web"]["lan_enabled"]，默认关闭）
  * 来源 IP 判定（环回 / 局域网私网，正确解包 IPv4-mapped IPv6 与 IPv6 zone id）
  * CSRF Origin / Referer 校验（本机模式与局域网同源模式）
  * 局域网主出口与多网卡 IPv4 枚举
  * 动态监听控制器 WebServerController + run_app_managed（支持运行期热开/热关与 GracefulExit）
"""

from __future__ import annotations

import asyncio
import ipaddress
import logging
import socket
from contextlib import suppress
from typing import Any, Callable
from urllib.parse import urlparse

from aiohttp import web
from aiohttp.web_runner import GracefulExit

DEFAULT_WEB_PASSWORD = "piext"

# 显式 CIDR 白名单，避免受不同 Python 版本 ipaddress.is_private 语义差异影响
_IPV4_LAN_NETS = (
    ipaddress.IPv4Network("127.0.0.0/8"),     # Loopback
    ipaddress.IPv4Network("10.0.0.0/8"),      # RFC1918
    ipaddress.IPv4Network("172.16.0.0/12"),   # RFC1918
    ipaddress.IPv4Network("192.168.0.0/16"),  # RFC1918
    ipaddress.IPv4Network("169.254.0.0/16"),  # Link-local
    ipaddress.IPv4Network("100.64.0.0/10"),   # CGNAT / Tailscale
)

_IPV4_USABLE_LAN_NETS = (
    ipaddress.IPv4Network("10.0.0.0/8"),      # RFC1918
    ipaddress.IPv4Network("172.16.0.0/12"),   # RFC1918
    ipaddress.IPv4Network("192.168.0.0/16"),  # RFC1918
    ipaddress.IPv4Network("100.64.0.0/10"),   # CGNAT / Tailscale
)

_IPV6_LAN_NETS = (
    ipaddress.IPv6Network("::1/128"),         # Loopback
    ipaddress.IPv6Network("fe80::/10"),       # Link-local
    ipaddress.IPv6Network("fc00::/7"),        # ULA
)

_LAN_DOMAIN_SUFFIXES = (".local", ".lan", ".home", ".internal", ".arpa")

_IPAddress = ipaddress.IPv4Address | ipaddress.IPv6Address


# --------------------------------------------------------------------------
# 配置规范化
# --------------------------------------------------------------------------
def normalize_web_config(cfg: dict[str, Any] | None) -> dict[str, Any]:
    """规范化 config.json 的 web 配置段，默认关闭局域网访问。"""
    web_sec = cfg.get("web") if isinstance(cfg, dict) else None
    if not isinstance(web_sec, dict):
        web_sec = {}
    return {
        "lan_enabled": bool(web_sec.get("lan_enabled", False)),
    }


def is_lan_enabled(cfg: dict[str, Any] | None) -> bool:
    return normalize_web_config(cfg)["lan_enabled"]


def is_default_password(cfg: dict[str, Any] | None) -> bool:
    raw = cfg.get("web_password") if isinstance(cfg, dict) else None
    pwd = str(raw or DEFAULT_WEB_PASSWORD)
    return pwd == DEFAULT_WEB_PASSWORD


# --------------------------------------------------------------------------
# IP 与来源校验
# --------------------------------------------------------------------------
def _parse_ip(raw: str | None) -> _IPAddress | None:
    """解析 IP 字符串，自动去掉方括号、IPv6 zone id 并解包 IPv4-mapped IPv6。"""
    if not raw or not isinstance(raw, str):
        return None
    s = raw.strip()
    if not s:
        return None
    if s.startswith("[") and s.endswith("]"):
        s = s[1:-1].strip()
    if "%" in s:
        s = s.split("%", 1)[0]
    try:
        ip = ipaddress.ip_address(s)
    except ValueError:
        return None
    if isinstance(ip, ipaddress.IPv6Address) and ip.ipv4_mapped is not None:
        return ip.ipv4_mapped
    return ip


def normalize_ip(raw: str | None) -> str:
    ip = _parse_ip(raw)
    return str(ip) if ip is not None else ""


def is_loopback_ip(raw: str | None) -> bool:
    ip = _parse_ip(raw)
    return ip is not None and ip.is_loopback


def is_lan_ip(raw: str | None) -> bool:
    """允许环回 + RFC1918 + 链路本地 + CGNAT/Tailscale + IPv6 ULA；拒绝公网/未指定/组播。"""
    ip = _parse_ip(raw)
    if ip is None or ip.is_unspecified or ip.is_multicast:
        return False
    if isinstance(ip, ipaddress.IPv4Address):
        return any(ip in net for net in _IPV4_LAN_NETS)
    return any(ip in net for net in _IPV6_LAN_NETS)


def remote_allowed(remote: str | None, lan_enabled: bool) -> bool:
    """判断 TCP 对端地址是否允许访问。"""
    if lan_enabled:
        return is_lan_ip(remote)
    return is_loopback_ip(remote)


# --------------------------------------------------------------------------
# CSRF / Origin / Referer 校验
# --------------------------------------------------------------------------
def _is_loopback_host(host: str) -> bool:
    h = host.strip().lower().rstrip(".")
    return h == "localhost" or is_loopback_ip(h)


def _parse_host_header(request_host: str | None, default_port: int) -> tuple[str, int] | None:
    """解析 HTTP Host 头（兼容 IPv6 `[::1]:8765` 与缺省端口）。"""
    if not request_host or not isinstance(request_host, str):
        return None
    raw = request_host.strip()
    if not raw or any(ch in raw for ch in (" ", "\t", "\r", "\n", "/", "?", "#", "@")):
        return None
    try:
        parsed = urlparse(f"http://{raw}")
        host = parsed.hostname
        port = parsed.port
    except ValueError:
        return None
    if not host or parsed.path or parsed.params or parsed.query or parsed.fragment:
        return None
    return host.lower(), (port if port is not None else default_port)


def _is_lan_hostname(host: str) -> bool:
    """判断非 IP 域名是否属于允许的局域网主机名。"""
    h = host.strip().lower().rstrip(".")
    if not h:
        return False
    if h == "localhost" or "." not in h:
        return True
    try:
        local_name = socket.gethostname().strip().lower().rstrip(".")
    except OSError:
        local_name = ""
    if local_name and h == local_name:
        return True
    return any(h.endswith(suffix) for suffix in _LAN_DOMAIN_SUFFIXES)


def origin_allowed(
    origin: str,
    request_host: str | None,
    bound_port: int,
    lan_enabled: bool,
) -> bool:
    """校验写请求的 Origin / Referer 是否同源合法。"""
    if not origin or not isinstance(origin, str):
        return False
    try:
        parsed = urlparse(origin.strip())
        scheme = (parsed.scheme or "").lower()
        o_host = parsed.hostname
        raw_port = parsed.port
    except ValueError:
        return False

    if scheme not in ("http", "https") or not o_host:
        return False

    default_port = 443 if scheme == "https" else 80
    o_port = raw_port if raw_port is not None else default_port

    if not lan_enabled:
        return _is_loopback_host(o_host) and o_port in (80, 443, bound_port)

    # 局域网已开启：若 origin 是环回且端口匹配，且 Host 为空或同样是环回，则放行
    if _is_loopback_host(o_host) and o_port in (80, 443, bound_port):
        if not request_host:
            return True
        parsed_req = _parse_host_header(request_host, default_port)
        if parsed_req is not None and _is_loopback_host(parsed_req[0]):
            return True

    parsed_req = _parse_host_header(request_host, default_port)
    if parsed_req is None:
        return False
    r_host, r_port = parsed_req

    if o_host.lower() != r_host.lower() or o_port != r_port:
        return False

    if _parse_ip(o_host) is not None:
        return is_lan_ip(o_host)
    return _is_lan_hostname(o_host)


# --------------------------------------------------------------------------
# 局域网 IP 枚举
# --------------------------------------------------------------------------
def _is_usable_lan_ipv4(raw: str | None) -> bool:
    ip = _parse_ip(raw)
    if not isinstance(ip, ipaddress.IPv4Address):
        return False
    if ip.is_loopback or ip.is_link_local or ip.is_unspecified or ip.is_multicast:
        return False
    return any(ip in net for net in _IPV4_USABLE_LAN_NETS)


def detect_lan_ips() -> dict[str, Any]:
    """检测本机首选局域网 IPv4（按主路由出口）及其余可用私网 IPv4。"""
    try:
        hostname = socket.gethostname()
    except OSError:
        hostname = ""

    primary: str | None = None
    for target in (("223.5.5.5", 53), ("8.8.8.8", 80), ("10.255.255.255", 1)):
        sock = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
        try:
            sock.connect(target)
            cand = sock.getsockname()[0]
            if _is_usable_lan_ipv4(cand):
                primary = cand
                break
        except OSError:
            continue
        finally:
            sock.close()

    found: list[str] = []
    if primary:
        found.append(primary)

    if hostname:
        try:
            infos = socket.getaddrinfo(hostname, None, socket.AF_INET)
        except OSError:
            infos = []
        for info in infos:
            addr = info[4][0]
            if _is_usable_lan_ipv4(addr) and addr not in found:
                found.append(addr)

    if primary is None and found:
        primary = found[0]

    others = [ip for ip in found if ip != primary]
    return {
        "primary": primary,
        "ips": found,
        "others": others,
        "hostname": hostname,
    }


def firewall_rule_command(port: int) -> str:
    return (
        f'netsh advfirewall firewall add rule name="piext WebUI ({port})" '
        f"dir=in action=allow protocol=TCP localport={port}"
    )


# --------------------------------------------------------------------------
# 动态监听控制器
# --------------------------------------------------------------------------
class WebServerController:
    """管理 aiohttp AppRunner 与动态 TCPSite，支持运行期热开启/热关闭局域网监听。"""

    def __init__(
        self,
        app: web.Application,
        port: int,
        cli_host: str | None = None,
        initial_lan_enabled: bool = False,
    ) -> None:
        self.app = app
        self.port = int(port)
        clean_cli = cli_host.strip() if isinstance(cli_host, str) else ""
        self.cli_host: str | None = clean_cli or None
        self.cli_locked: bool = self.cli_host is not None
        self.initial_lan_enabled: bool = bool(initial_lan_enabled)

        self.bound_all: bool = False
        self.restart_needed: bool = False
        self.last_bind_error: str | None = None
        # 当命令行显式传 --host 0.0.0.0 / 局域网 IP（如 启动.ps1 -Lan）时，
        # 本次运行默认放行局域网访问；一旦用户在 WebUI 手动切过开关，立即以用户切换为准。
        self._runtime_lan_override: bool | None = (
            True
            if (
                self.cli_host is not None
                and (self.cli_host in ("0.0.0.0", "::") or not is_loopback_ip(self.cli_host))
            )
            else None
        )

        self._runner: web.AppRunner | None = None
        self._primary_site: web.TCPSite | None = None
        self._primary_host: str | None = None
        self._dynamic_sites: dict[str, web.TCPSite] = {}
        self._pending_stops: dict[web.TCPSite, asyncio.TimerHandle] = {}
        self._stop_tasks: set[asyncio.Task[Any]] = set()
        self._lock = asyncio.Lock()

    async def start(self) -> None:
        async with self._lock:
            if self._runner is not None:
                return
            runner = web.AppRunner(self.app)
            await runner.setup()
            self._runner = runner

            if self.cli_host is not None:
                bind_host = self.cli_host
                self.bound_all = bind_host in ("0.0.0.0", "::")
            elif self.initial_lan_enabled:
                bind_host = "0.0.0.0"
                self.bound_all = True
            else:
                bind_host = "127.0.0.1"
                self.bound_all = False

            site = web.TCPSite(runner, bind_host, self.port)
            await site.start()
            self._primary_site = site
            self._primary_host = bind_host

            # 测试传 port=0 时，回填系统分配的实际端口
            if self.port == 0 and getattr(site, "_server", None) is not None:
                sockets = getattr(site._server, "sockets", None) or []
                if sockets:
                    self.port = int(sockets[0].getsockname()[1])

    async def _stop_site_safely(self, site: web.TCPSite, timeout: float = 3.0) -> None:
        try:
            server = getattr(site, "_server", None)
            if server is not None:
                server.close()
            await asyncio.wait_for(site.stop(), timeout=timeout)
        except Exception:  # noqa: BLE001
            pass

    def _schedule_delayed_stop(self, site: web.TCPSite, delay: float = 0.25) -> None:
        """先关监听 socket 停收新连接，再延迟清理 site，避免阻塞当前响应返回。"""
        server = getattr(site, "_server", None)
        if server is not None:
            with suppress(Exception):
                server.close()

        loop = asyncio.get_running_loop()

        def _kick() -> None:
            self._pending_stops.pop(site, None)
            task = loop.create_task(self._stop_site_safely(site))
            self._stop_tasks.add(task)
            task.add_done_callback(self._stop_tasks.discard)

        handle = loop.call_later(delay, _kick)
        self._pending_stops[site] = handle

    async def _flush_pending_stops(self) -> None:
        """在重新绑定前或停机前收尾所有待释放的动态 site，防止端口冲突。"""
        for site, handle in list(self._pending_stops.items()):
            handle.cancel()
            self._pending_stops.pop(site, None)
            await self._stop_site_safely(site, timeout=1.5)
        if self._stop_tasks:
            tasks = list(self._stop_tasks)
            await asyncio.gather(*tasks, return_exceptions=True)

    async def apply_lan_enabled(self, enabled: bool) -> dict[str, Any]:
        """运行期热切换局域网监听状态。"""
        want = bool(enabled)
        async with self._lock:
            self._runtime_lan_override = None
            if self._runner is None:
                return {"bound_hosts": self.bound_hosts(), "restart_needed": self.restart_needed}

            self.last_bind_error = None

            if self.cli_locked:
                if want:
                    listening = self.bound_all or (
                        self._primary_host is not None and not is_loopback_ip(self._primary_host)
                    )
                    self.restart_needed = not listening
                else:
                    self.restart_needed = self.bound_all or (
                        self._primary_host is not None and not is_loopback_ip(self._primary_host)
                    )
                return {
                    "bound_hosts": self.bound_hosts(),
                    "restart_needed": self.restart_needed,
                    "last_bind_error": self.last_bind_error,
                }

            if want:
                if self.bound_all:
                    self.restart_needed = False
                else:
                    await self._flush_pending_stops()
                    lan_info = detect_lan_ips()
                    ips = lan_info["ips"]
                    if not ips:
                        self.last_bind_error = "未检测到可用的局域网 IPv4 地址"
                        self.restart_needed = True
                    else:
                        errors: list[str] = []
                        for ip in ips:
                            if ip in self._dynamic_sites:
                                continue
                            site = web.TCPSite(self._runner, ip, self.port)
                            try:
                                await site.start()
                                self._dynamic_sites[ip] = site
                            except OSError as e:
                                errors.append(f"{ip}:{self.port} 绑定失败（{e}）")
                        if errors:
                            self.last_bind_error = "；".join(errors)
                        self.restart_needed = len(self._dynamic_sites) == 0
            else:
                for ip, site in list(self._dynamic_sites.items()):
                    self._dynamic_sites.pop(ip, None)
                    self._schedule_delayed_stop(site, delay=0.25)
                self.restart_needed = bool(self.bound_all)

            return {
                "bound_hosts": self.bound_hosts(),
                "restart_needed": self.restart_needed,
                "last_bind_error": self.last_bind_error,
            }

    def bound_hosts(self) -> list[str]:
        hosts: list[str] = []
        if self._primary_host:
            hosts.append(self._primary_host)
        for ip in self._dynamic_sites:
            if ip not in hosts:
                hosts.append(ip)
        return hosts

    def is_listening_lan(self) -> bool:
        if self.bound_all or self._dynamic_sites:
            return True
        if self._primary_host and not is_loopback_ip(self._primary_host):
            return True
        return False

    async def stop(self) -> None:
        async with self._lock:
            for ip, site in list(self._dynamic_sites.items()):
                self._dynamic_sites.pop(ip, None)
                await self._stop_site_safely(site, timeout=1.5)
            await self._flush_pending_stops()
            if self._runner is not None:
                runner = self._runner
                self._runner = None
                self._primary_site = None
                await runner.cleanup()

    def snapshot(
        self,
        cfg: dict[str, Any] | None,
        request_remote: str | None = None,
    ) -> dict[str, Any]:
        return build_snapshot(
            cfg,
            port=self.port,
            ctrl=self,
            request_remote=request_remote,
        )


def effective_lan_enabled(
    cfg: dict[str, Any] | None,
    ctrl: WebServerController | None = None,
) -> bool:
    """计算当前生效的局域网开关：兼顾命令行 -Lan/--host 0.0.0.0 启动覆盖与配置开关。"""
    if ctrl is not None and ctrl._runtime_lan_override is not None:
        return ctrl._runtime_lan_override
    return is_lan_enabled(cfg)


def build_snapshot(
    cfg: dict[str, Any] | None,
    *,
    port: int,
    ctrl: WebServerController | None = None,
    request_remote: str | None = None,
) -> dict[str, Any]:
    """构建 /api/web_access 返回给前端的完整状态快照（兼容无 controller 的测试场景）。"""
    lan_enabled = effective_lan_enabled(cfg, ctrl)
    eff_port = ctrl.port if ctrl is not None else int(port)
    lan_info = detect_lan_ips()
    ips = lan_info["ips"]

    if ctrl is not None:
        bound_hosts = ctrl.bound_hosts()
        listening_lan = ctrl.is_listening_lan()
        cli_host = ctrl.cli_host
        restart_needed = ctrl.restart_needed
        last_bind_error = ctrl.last_bind_error
    else:
        bound_hosts = ["0.0.0.0"] if lan_enabled else ["127.0.0.1"]
        listening_lan = lan_enabled
        cli_host = None
        restart_needed = False
        last_bind_error = None

    return {
        "lan_enabled": lan_enabled,
        "port": eff_port,
        "cli_host": cli_host,
        "bound_hosts": bound_hosts,
        "listening_lan": listening_lan,
        "restart_needed": restart_needed,
        "last_bind_error": last_bind_error,
        "primary_ip": lan_info["primary"],
        "lan_ips": ips,
        "other_ips": lan_info["others"],
        "urls": [f"http://{ip}:{eff_port}" for ip in ips],
        "offline_urls": [f"http://{ip}:{eff_port}/offline" for ip in ips],
        "default_password": is_default_password(cfg),
        "client_is_local": is_loopback_ip(request_remote),
        "client_ip": normalize_ip(request_remote),
        "firewall_cmd": firewall_rule_command(eff_port),
    }


def _cancel_remaining_tasks(loop: asyncio.AbstractEventLoop) -> None:
    to_cancel = [t for t in asyncio.all_tasks(loop) if not t.done()]
    if not to_cancel:
        return
    for task in to_cancel:
        task.cancel()
    loop.run_until_complete(asyncio.gather(*to_cancel, return_exceptions=True))
    for task in to_cancel:
        if task.cancelled():
            continue
        exc = task.exception()
        if exc is not None:
            loop.call_exception_handler({
                "message": "unhandled exception during managed shutdown",
                "exception": exc,
                "task": task,
            })


def run_app_managed(
    app: web.Application,
    *,
    port: int,
    cli_host: str | None = None,
    initial_lan_enabled: bool = False,
    on_controller: Callable[[WebServerController | None], None] | None = None,
) -> None:
    """替代 web.run_app 运行 aiohttp 应用，完整兼容 on_startup/on_cleanup/GracefulExit。"""
    loop = asyncio.new_event_loop()
    if loop.get_debug():
        access_log = logging.getLogger("aiohttp.access")
        if not access_log.hasHandlers():
            access_log.addHandler(logging.StreamHandler())

    ctrl = WebServerController(
        app,
        port=port,
        cli_host=cli_host,
        initial_lan_enabled=initial_lan_enabled,
    )

    async def _serve() -> None:
        if on_controller is not None:
            on_controller(ctrl)
        await ctrl.start()
        try:
            while True:
                await asyncio.sleep(3600)
        finally:
            try:
                await ctrl.stop()
            finally:
                if on_controller is not None:
                    on_controller(None)

    main_task = loop.create_task(_serve())
    try:
        asyncio.set_event_loop(loop)
        loop.run_until_complete(main_task)
    except (GracefulExit, KeyboardInterrupt):
        pass
    finally:
        try:
            if not main_task.done():
                main_task.cancel()
                with suppress(asyncio.CancelledError):
                    loop.run_until_complete(main_task)
        finally:
            _cancel_remaining_tasks(loop)
            loop.run_until_complete(loop.shutdown_asyncgens())
            loop.close()
