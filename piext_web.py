"""piext_web.py —— piext 的 WebUI + 常驻定时扫描（同一个 aiohttp 进程） + 常驻定时扫描（同一个 aiohttp 进程）

设计要点：
  * 用 aiohttp 起服务，不是标准库 http.server —— 后者阻塞单线程，会和扫描互相卡死
  * 扫描本来就跑在 asyncio 事件循环里，直接 add_routes 挂接口，不引第二个循环
  * 前端单个 HTML、零构建；字段由 schema 驱动，加配置只改一处
  * SQLite 已开 WAL，所有写操作共用一把 asyncio.Lock（这是比框架选型更要紧的事）

启动：
    python piext_web.py               默认 http://127.0.0.1:8765
    python piext_web.py --port 9000 --host 0.0.0.0

口令：config.json 里的 web_password，缺省 piext
"""

from __future__ import annotations

import argparse
import asyncio
import hashlib
import io
import json
import os
import re
import secrets
import shutil
import sqlite3
import subprocess
import time
from collections import deque
from datetime import datetime
from pathlib import Path
from typing import Any, Callable

import aiohttp
from aiohttp import web
from aiohttp.web_runner import GracefulExit

import piext_access as access
import piext_library as lib
import piext_ratelimit as rl
import piext_net as net
import piext_sauce as sauce
import pixiv_watch as pw


# --------------------------------------------------------------------------
# 数据库：统一下线程池，别阻塞事件循环
# --------------------------------------------------------------------------
async def db_run(fn, *args, **kwargs):
    """把同步 sqlite 操作丢进线程池执行。

    评审坑①：sqlite3 是同步阻塞的，直接在协程里跑会把整个事件循环钉死。
    典型症状是扫描时 WebUI 请求全部排队、10 秒后超时。
    """
    return await asyncio.to_thread(fn, *args, **kwargs)


def _q(sql: str, args: tuple = (), one: bool = False):
    """在线程里执行的查询。"""
    with pw.db_connect() as conn:
        cur = conn.execute(sql, args)
        rows = cur.fetchall()
        if one:
            return rows[0] if rows else None
        return rows


def _exec(sql: str, args: tuple = ()) -> int:
    """在线程里执行的写操作，返回 rowcount。"""
    with pw.db_connect() as conn:
        cur = conn.execute(sql, args)
        conn.commit()
        return cur.rowcount


BASE_DIR = Path(__file__).resolve().parent
HTML_PATH = BASE_DIR / "webui.html"
CONFIG_PATH = BASE_DIR / "config.json"

# 会话令牌（进程内存，重启即失效）
TOKENS: set[str] = set()
COOKIE_NAME = "piext_token"

# 实际监听的端口，main() 里会设；用于 Origin 校验
_BOUND_PORT: int = 8765
# 动态监听控制器（main() 启动后绑定；测试场景下可为 None）
_SERVER_CTRL: access.WebServerController | None = None

# 写锁：WebUI 改配置与扫描写队列互斥
DB_LOCK = asyncio.Lock()

# 日志环形缓冲
LOG_BUF: deque[dict[str, str]] = deque(maxlen=300)
LOG_FILE = BASE_DIR / "piext_web.log"

# 运行状态
STATE: dict[str, Any] = {
    "started_at": time.time(),
    "last_scan": 0,
    "last_scan_tag": 0,
    "last_scan_user": 0,
    "scanning": False,
}

CONFIG_KEYS = {
    "min_bookmark", "min_book_per_hour", "min_book_rate",
    "general_target", "ai_target", "r18_target",
    "min_age_hours",
    # 保质期按订阅类型分开：标签 24h、画师 12h
    "tag_shelf_life", "user_shelf_life",
    # 每轮最多看多少个（标签 200 / 画师 10）
    "max_scan", "user_max_scan",
    "scan_interval",
    "tag_scan_interval",
    "user_scan_interval",
    "exclude_ai", "exclude_ai_user", "img_size",
}

CACHE_KEYS = {"enabled", "clear_cron", "keep_hours", "max_size_mb"}
DEFAULT_CLEAR_CRON = "0 4 * * *"     # 每天 04:00

# 权限配置：推送能发到哪些群 / 哪些人
PERM_KEYS = {"groups", "users"}

# R18 处理相关：存在 sender 段里
SENDER_KEYS = {"allow_r18", "allow_ai", "image_retry",
               "send_images", "gif_send_max_mb",
               "r18_blur", "r18_blur_resize", "r18_blur_sigma",
               "r18_blur_width", "r18_send_image", "max_images",
               "per_msg_limit"}
# 缺键时页面按这里显示，不然没写进 config 的开关会显示成关（实际是开）
SENDER_DEFAULTS: dict[str, Any] = {
    "allow_r18": True,
    "allow_ai": False,
    # 图片第一次发送失败后的补发方式：none=原样 / rotate=转180° / blur=模糊
    "image_retry": "none",
    # 推送发图总闸：关了只发文字
    "send_images": True,
    # GIF 压到 240 宽之后还超过这个 MB 就跳过不发
    "gif_send_max_mb": 10.0,
    "r18_blur": True,
    "r18_blur_resize": True,
    "r18_blur_sigma": 5.0,
    "r18_blur_width": 1200,
    "r18_send_image": True,
    # 一个作品最多发几张；0 = 不设上限（发送端每条消息最多 10 张，超了分条）
    "max_images": 5,
    # 一条消息里最多塞几张（硬上限 10）
    "per_msg_limit": 10,
}

# 缓存目录：发送器下图的落地处，长期不清理会一直涨
CACHE_DIR = BASE_DIR / "Cache"
SHUTDOWN_FLAG = CACHE_DIR / ".shutdown_ts"
SENDER_PID_FILE = CACHE_DIR / "sender.pid"
_SHUTDOWN_REQUESTED = False
_CONTROL_FILES = {".shutdown_ts", "sender.pid"}


# --------------------------------------------------------------------------
# 缓存清理
# --------------------------------------------------------------------------
def _in_excluded_subdir(root: Path, f: Path, exclude_dirs: tuple[str, ...]) -> bool:
    if not exclude_dirs:
        return False
    try:
        rel = f.relative_to(root)
    except ValueError:
        return False
    return bool(rel.parts) and rel.parts[0] in exclude_dirs


def dir_size_mb(path: Path, exclude_dirs: tuple[str, ...] = ()) -> float:
    total = 0
    if not path.exists():
        return 0.0
    for f in path.rglob("*"):
        if f.is_file() and not _in_excluded_subdir(path, f, exclude_dirs):
            try:
                total += f.stat().st_size
            except OSError:
                pass
    return round(total / 1024 / 1024, 2)


def clear_cache(
    older_than_hours: float = 0,
    dry_run: bool = False,
    include_thumbs: bool = False,
    target_max_mb: float = 0.0,
) -> dict[str, Any]:
    """清理缓存目录。

    older_than_hours = 0 表示全清；否则先删修改时间早于 N 小时前的文件。
    默认跳过 Cache/thumbs（已下载库缩略图，不该被发送缓存清理连带清掉）。
    若给定 target_max_mb > 0 且按时间清完后体积仍超过该阈值，则按最老优先继续淘汰，
    防止 cache_loop 在超限时陷入每分钟空转。
    """
    if not CACHE_DIR.exists():
        return {"files": 0, "mb": 0.0}
    exclude = () if include_thumbs else ("thumbs",)
    cutoff = time.time() - older_than_hours * 3600 if older_than_hours > 0 else None
    removed = 0
    freed = 0
    survivors: list[tuple[float, int, Path]] = []
    for f in CACHE_DIR.rglob("*"):
        if not f.is_file() or f.name in _CONTROL_FILES or _in_excluded_subdir(CACHE_DIR, f, exclude):
            continue
        try:
            st = f.stat()
        except OSError:
            continue
        if cutoff is not None and st.st_mtime >= cutoff:
            survivors.append((st.st_mtime, st.st_size, f))
            continue
        if not dry_run:
            try:
                f.unlink()
            except OSError:
                survivors.append((st.st_mtime, st.st_size, f))
                continue
        removed += 1
        freed += st.st_size

    # 按体积上限兜底：仍然超限时按 mtime 从旧到新淘汰
    if target_max_mb > 0 and survivors:
        limit_bytes = int(target_max_mb * 1024 * 1024)
        total_left = sum(sz for _, sz, _ in survivors)
        if total_left > limit_bytes:
            survivors.sort(key=lambda x: x[0])
            for _mt, sz, f in survivors:
                if total_left <= limit_bytes:
                    break
                if not dry_run:
                    try:
                        f.unlink()
                    except OSError:
                        continue
                removed += 1
                freed += sz
                total_left -= sz

    # 顺手把空目录收掉（跳过被保护的 thumbs 根目录）
    if not dry_run:
        for d in sorted(CACHE_DIR.rglob("*"), key=lambda p: len(p.parts), reverse=True):
            if d.is_dir() and not _in_excluded_subdir(CACHE_DIR, d, exclude):
                try:
                    d.rmdir()
                except OSError:
                    pass
    return {"files": removed, "mb": round(freed / 1024 / 1024, 2)}


def cache_cfg() -> dict[str, Any]:
    cfg = read_config()
    c = cfg.get("cache") or {}
    return {
        "enabled": bool(c.get("enabled", True)),
        # 什么时候清（cron 表达式，5 段）
        "clear_cron": str(c.get("clear_cron") or DEFAULT_CLEAR_CRON),
        # 清掉多少小时以前的（不影响何时触发）
        "keep_hours": float(c.get("keep_hours", 24)),
        "max_size_mb": float(c.get("max_size_mb", 500)),
    }


def _cron_info(expr: str) -> dict[str, Any]:
    """表达式 -> 白话描述 + 接下来几次触发时间 + 校验错误。"""
    import piext_cron

    try:
        cron = piext_cron.Cron(expr)
    except piext_cron.CronError as e:
        return {"ok": False, "error": str(e), "describe": "", "next": []}
    runs = cron.next_runs(5)
    if not runs:
        return {
            "ok": False,
            "error": "这个时间永远不会到来（比如 2 月 30 号），换一个日子",
            "describe": cron.describe(),
            "next": [],
            "next_run": None,
        }
    return {
        "ok": True,
        "error": None,
        "describe": cron.describe(),
        "next": [r.strftime("%Y-%m-%d %H:%M") for r in runs],
        "next_run": runs[0].strftime("%Y-%m-%d %H:%M"),
    }



# --------------------------------------------------------------------------
# 日志
# --------------------------------------------------------------------------
def log(msg: str) -> None:
    ts = datetime.now().strftime("%H:%M:%S")
    full_ts = datetime.now().strftime("%Y-%m-%d %H:%M:%S")
    LOG_BUF.append({"t": ts, "m": msg})
    line = f"[{full_ts}] {msg}"
    print(line, flush=True)
    # 落盘：不依赖 stdout 重定向，自己写文件
    try:
        with LOG_FILE.open("a", encoding="utf-8") as f:
            f.write(line + "\n")
    except OSError:
        pass


# --------------------------------------------------------------------------
# 配置读写
# --------------------------------------------------------------------------
# 写配置的串行锁（线程安全的那把，给 to_thread 用）
_CONFIG_WRITE_LOCK = asyncio.Lock()


def read_config() -> dict[str, Any]:
    return json.loads(CONFIG_PATH.read_text(encoding="utf-8"))


def _write_config_sync(cfg: dict[str, Any]) -> None:
    """原子写：先写同目录临时文件，fsync，再 os.replace 覆盖。

    直接 CONFIG_PATH.write_text 中途崩掉会留下半截 JSON，
    下次启动 read_config 直接抛异常，整个服务起不来。
    """
    tmp = CONFIG_PATH.with_suffix(".json.tmp")
    data = json.dumps(cfg, ensure_ascii=False, indent=4) + "\n"
    with open(tmp, "w", encoding="utf-8") as f:
        f.write(data)
        f.flush()
        os.fsync(f.fileno())
    os.replace(tmp, CONFIG_PATH)  # 同一分区是原子的


async def write_config(cfg: dict[str, Any]) -> None:
    """旧接口：拿着整份配置覆盖写。新代码请用 update_config。

    保留它是因为还有几处「整段替换」（templates / commands）用它更直白；
    写盘前会顺手做当天备份。
    """
    async with _CONFIG_WRITE_LOCK:
        await asyncio.to_thread(_backup_config_sync)
        await asyncio.to_thread(_write_config_sync, cfg)


async def update_config(mutate: Callable[[dict[str, Any]], None]) -> dict[str, Any]:
    """读-改-写在同一把锁里完成，避免两个保存请求互相覆盖。

    页面、QQ 指令、后台任务都可能同时改配置；以前是「先读出来、改完再写」，
    锁只包了写这一段，并发时后写的会拿旧快照把前一个的键抹掉。
    """
    async with _CONFIG_WRITE_LOCK:
        cfg = read_config()
        mutate(cfg)
        await asyncio.to_thread(_backup_config_sync)
        await asyncio.to_thread(_write_config_sync, cfg)
        return cfg


def _backup_config_sync() -> None:
    """每天留一份 config.json.bak-YYYYMMDD，最多 7 份。

    迁移/误保存之后还能翻回去；跨天才会多一份，不会每次保存都堆文件。
    """
    if not CONFIG_PATH.exists():
        return
    dst = CONFIG_PATH.with_name(f"{CONFIG_PATH.name}.bak-{time.strftime('%Y%m%d')}")
    if not dst.exists():
        try:
            shutil.copy2(CONFIG_PATH, dst)
        except OSError:
            log("配置备份失败（不影响保存）")
    olds = sorted(CONFIG_PATH.parent.glob(f"{CONFIG_PATH.name}.bak-*"))
    for p in olds[:-7]:
        try:
            p.unlink()
        except OSError:
            pass


# setu 覆盖表的语义版本。2 = 三态（键缺席=继承，没有 scope 总闸）。
# 1（缺键同）= 旧两态 + scope 闸，由 _migrate_setu_overrides_sync 一次性升级。
SETU_SCHEMA_VERSION = 2


def _migrate_setu_overrides_sync() -> None:
    """旧 setu 覆盖表 → 三态，服务启动时跑一次；幂等、原子。

    判据：setu.schema_version == 2 就不再动——所以即使一行休眠行都没查到，
    也要把版本号写下去，否则每次启动都重判一遍。
      * scope=custom：行是现网正在生效的强制值，**原样保留**（删闸后自然继续生效）
      * scope=global（缺键按 global 算）：allow_r18 / allow_ai 是「存而不用」的
        休眠行，全部转继承（删键）；**r18_blur 的显式值一律保留**——旧规矩它
        不看 scope，本来就正在生效，转继承等于改现网行为
    「清休眠行 + 删 scope + 写版本号」在同一次原子落盘里完成（备份 → 原子写）。
    """
    try:
        cfg = read_config()
    except (OSError, ValueError):
        log("setu 迁移：config 读不了，跳过")
        return
    st = cfg.get("setu") or {}
    if st.get("schema_version") == SETU_SCHEMA_VERSION:
        return
    new_st = {k: v for k, v in st.items() if k != "scope"}
    new_st["schema_version"] = SETU_SCHEMA_VERSION
    if st.get("scope") != "custom":
        # global（或缺键）：休眠行转继承，其余键原样保留
        old_ov = st.get("overrides")
        if isinstance(old_ov, dict):
            new_ov: dict[str, dict[str, Any]] = {}
            for key, row in old_ov.items():
                if not isinstance(row, dict):
                    continue
                keep = {k: v for k, v in row.items()
                        if k not in ("allow_r18", "allow_ai")}
                if keep:
                    new_ov[key] = keep
            new_st["overrides"] = new_ov
    cfg["setu"] = new_st
    _backup_config_sync()
    _write_config_sync(cfg)
    log(f"setu 覆盖表已迁移到三态（schema_version={SETU_SCHEMA_VERSION}）")


def password_ok(pwd: str) -> bool:
    cfg = read_config()
    want = str(cfg.get("web_password") or access.DEFAULT_WEB_PASSWORD)
    return secrets.compare_digest(pwd, want)


# --------------------------------------------------------------------------
# 鉴权中间件
# --------------------------------------------------------------------------
@web.middleware
async def auth_mw(request: web.Request, handler):
    path = request.path
    try:
        lan_enabled = access.effective_lan_enabled(read_config(), _SERVER_CTRL)
    except (OSError, ValueError):
        lan_enabled = access.effective_lan_enabled(None, _SERVER_CTRL)

    # 来源 IP 检查必须早于白名单放行，防止未授权来源打开登录页或静态资源
    if not access.remote_allowed(request.remote, lan_enabled):
        peer = request.remote or "unknown"
        log(f"拒绝未授权来源访问：{peer} → {path}（lan_enabled={lan_enabled}）")
        if path.startswith("/api/"):
            return web.json_response(
                {"error": "当前未允许该来源访问（局域网访问已关闭或非局域网地址）"},
                status=403,
            )
        return web.Response(
            text=(
                "<!doctype html><html lang='zh-CN'><head><meta charset='utf-8'>"
                "<title>403 拒绝访问 - piext</title></head>"
                "<body style='font-family:system-ui,-apple-system,sans-serif;padding:40px;color:#222'>"
                "<h2>403 拒绝访问</h2>"
                "<p>piext 当前未允许该来源地址访问。</p>"
                "<p style='color:#666;font-size:13px'>如需在局域网内访问，请先在宿主机本机打开 WebUI，"
                "进入「系统 → 局域网访问」开启局域网访问开关。</p>"
                "</body></html>"
            ),
            status=403,
            content_type="text/html",
        )

    # 登录页、离线浏览独立入口、静态资源与登录接口放行
    if path in ("/", "/offline", "/api/login") or path.startswith("/static/"):
        return await handler(request)

    # ---- CSRF：写请求必须来自我们自己的页面 ----
    # 评审坑②：只绑 127.0.0.1 不等于只有自己的页面能发写请求。
    # 你浏览器里任何一个网页都能对本机发 POST，只是读不到响应而已。
    if request.method in ("POST", "PUT", "DELETE", "PATCH"):
        origin = request.headers.get("Origin") or request.headers.get("Referer") or ""
        if origin and not access.origin_allowed(origin, request.host, _BOUND_PORT, lan_enabled):
            log(f"拒绝跨站写请求：{origin} → {path}")
            return web.json_response({"error": "跨站请求被拒绝"}, status=403)
        # 完全没有 Origin/Referer 的（curl 等本机工具）允许——
        # 它们要拿 token 才能过下面这关。

    token = request.cookies.get(COOKIE_NAME) or ""
    if token not in TOKENS:
        return web.json_response({"error": "未登录"}, status=401)
    return await handler(request)


def _origin_allowed(origin: str, request_host: str | None = None) -> bool:
    """兼容旧调用签名；实际校验委派给 piext_access.origin_allowed。"""
    try:
        lan_enabled = access.effective_lan_enabled(read_config(), _SERVER_CTRL)
    except (OSError, ValueError):
        lan_enabled = access.effective_lan_enabled(None, _SERVER_CTRL)
    return access.origin_allowed(origin, request_host, _BOUND_PORT, lan_enabled)


# --------------------------------------------------------------------------
# 接口
# --------------------------------------------------------------------------
async def h_index(request: web.Request) -> web.Response:
    if not HTML_PATH.exists():
        return web.Response(text="webui.html 不见了", status=500)
    # 页面会一直改，别让浏览器拿旧副本——之前改完布局还看到旧版就是这个原因
    return web.Response(
        text=HTML_PATH.read_text(encoding="utf-8"), content_type="text/html",
        headers={"Cache-Control": "no-store, must-revalidate"},
    )


async def h_login(request: web.Request) -> web.Response:
    body = await request.json()
    pwd = str(body.get("password") or "")
    if not pwd:
        return web.json_response({"error": "请输入口令"}, status=400)
    if not password_ok(pwd):
        await asyncio.sleep(0.6)  # 拖一下暴力尝试
        return web.json_response({"error": "口令错误"}, status=401)
    token = hashlib.sha256(secrets.token_bytes(32)).hexdigest()
    TOKENS.add(token)
    resp = web.json_response({"ok": True})
    resp.set_cookie(COOKIE_NAME, token, httponly=True, samesite="Lax", max_age=86400 * 30)
    log("WebUI 登录成功")
    return resp


async def h_password(request: web.Request) -> web.Response:
    """改 WebUI 管理口令；改完只保留当前会话，其他已登录的一律失效。"""
    body = await request.json()
    old = str(body.get("old") or "")
    new = str(body.get("new") or "")
    # 旧口令打错要回 400 而不是 401——前端把 401 统一当成「未登录」
    # 直接刷新页面，那样会变成被踹回登录页。
    if not password_ok(old):
        await asyncio.sleep(0.6)  # 和登录一样拖一下暴力尝试
        return web.json_response({"error": "当前口令不对"}, status=400)
    if not new or len(new) < 4:
        return web.json_response({"error": "新口令至少要 4 位"}, status=400)
    if new == old:
        return web.json_response({"error": "新口令和当前口令一样，不用改"}, status=400)

    # update_config 的 mutate 是同步函数，别写成 async——
    # async 的话 update_config 里直接调用拿到的是协程对象，改不生效还不报错
    def _mut(cfg: dict[str, Any]) -> None:
        cfg["web_password"] = new

    await update_config(_mut)
    # 口令换了，旧 token 就不该再算数：留当前浏览器这个，其余全部下线
    cur = request.cookies.get(COOKIE_NAME) or ""
    for t in list(TOKENS):
        if t != cur:
            TOKENS.discard(t)
    log("WebUI 口令已修改（其他已登录会话已失效）")
    return web.json_response({"ok": True})


def _write_shutdown_flag(ts: float | None = None) -> None:
    try:
        CACHE_DIR.mkdir(parents=True, exist_ok=True)
        SHUTDOWN_FLAG.write_text(str(ts if ts is not None else time.time()), encoding="utf-8")
    except OSError:
        pass


def _pid_alive(pid: int) -> bool:
    if pid <= 0 or pid == os.getpid():
        return False
    try:
        os.kill(pid, 0)
        return True
    except OSError:
        return False


def stop_sender_processes(grace_wait: float = 1.5) -> int:
    """写退出信号并等待 piext_sender.py 优雅退出，超时则仅强停本目录下的发送器进程。"""
    _write_shutdown_flag()
    deadline = time.time() + max(0.0, float(grace_wait))
    while time.time() < deadline:
        if not SENDER_PID_FILE.exists():
            break
        try:
            pid = int(SENDER_PID_FILE.read_text(encoding="utf-8").strip() or "0")
        except (OSError, ValueError):
            pid = 0
        if pid <= 0 or not _pid_alive(pid):
            break
        time.sleep(0.2)

    killed = 0
    if os.name == "nt":
        escaped_root = str(BASE_DIR).replace("'", "''")
        script = (
            f"$root = '{escaped_root}'; "
            f"$selfPid = {os.getpid()}; "
            "$procs = Get-CimInstance Win32_Process -Filter \"Name='python.exe'\" -ErrorAction SilentlyContinue | "
            "Where-Object { $_.ProcessId -ne $selfPid -and $_.CommandLine -and "
            "$_.CommandLine -match 'piext_sender\\.py' -and "
            "($_.CommandLine -like \"*$root*\" -or $_.CommandLine -match '^[^\\\\/]*piext_sender\\.py') }; "
            "$killed = 0; "
            "foreach ($p in ($procs | Sort-Object ParentProcessId -Descending)) { "
            "try { Stop-Process -Id $p.ProcessId -Force -ErrorAction Stop; $killed++ } catch {} }; "
            "Write-Output $killed"
        )
        try:
            res = subprocess.run(
                ["powershell", "-NoProfile", "-Command", script],
                capture_output=True, text=True, creationflags=CREATE_NO_WINDOW, timeout=10,
            )
            val = (res.stdout or "").strip().splitlines()[-1] if (res.stdout or "").strip() else "0"
            killed = int(val) if val.isdigit() else 0
        except Exception:  # noqa: BLE001
            pass
    elif SENDER_PID_FILE.exists():
        try:
            pid = int(SENDER_PID_FILE.read_text(encoding="utf-8").strip() or "0")
            if _pid_alive(pid):
                import signal
                os.kill(pid, signal.SIGTERM)
                killed = 1
        except Exception:  # noqa: BLE001
            pass

    if SENDER_PID_FILE.exists():
        try:
            pid = int(SENDER_PID_FILE.read_text(encoding="utf-8").strip() or "0")
            if not _pid_alive(pid):
                SENDER_PID_FILE.unlink()
        except Exception:  # noqa: BLE001
            pass
    return killed


async def h_shutdown(request: web.Request) -> web.Response:
    """WebUI 上点「退出」：把 WebUI 与发送器一并停掉。

    抛 GracefulExit 而不是 os._exit / loop.stop：托管事件循环会捕获它，
    在 finally 里做 runner.cleanup()，on_cleanup 那几个后台任务的取消
    逻辑照样走得全——是正常收摊，不是硬杀进程。
    """
    if not access.is_loopback_ip(request.remote):
        return web.json_response(
            {"error": "为防误关宿主机服务，仅允许本机退出服务"},
            status=403,
        )
    global _SHUTDOWN_REQUESTED
    _SHUTDOWN_REQUESTED = True
    _write_shutdown_flag()
    log("WebUI 请求停止服务，正在退出（含发送器）…")

    def _graceful() -> None:
        raise GracefulExit()

    # 拖半秒先把响应送回浏览器，再触发退出
    asyncio.get_running_loop().call_later(0.5, _graceful)
    return web.json_response({"ok": True})


async def h_get_web_access(request: web.Request) -> web.Response:
    """读取局域网访问状态、推荐地址与监听信息。"""
    cfg = read_config()
    snap = access.build_snapshot(
        cfg,
        port=_BOUND_PORT,
        ctrl=_SERVER_CTRL,
        request_remote=request.remote,
    )
    return web.json_response(snap)


async def h_set_web_access(request: web.Request) -> web.Response:
    """切换局域网访问开关，写入 config.json 并尝试动态热切换监听。"""
    try:
        body = await request.json()
    except Exception:  # noqa: BLE001
        return web.json_response({"error": "请求体必须是合法 JSON"}, status=400)
    if not isinstance(body, dict) or not isinstance(body.get("lan_enabled"), bool):
        return web.json_response({"error": "lan_enabled 必须是布尔值"}, status=400)

    enabled = body["lan_enabled"]

    def _mut(cfg: dict[str, Any]) -> None:
        web_sec = cfg.get("web")
        if not isinstance(web_sec, dict):
            web_sec = {}
            cfg["web"] = web_sec
        web_sec["lan_enabled"] = enabled

    cfg = await update_config(_mut)
    if _SERVER_CTRL is not None:
        await _SERVER_CTRL.apply_lan_enabled(enabled)

    snap = access.build_snapshot(
        cfg,
        port=_BOUND_PORT,
        ctrl=_SERVER_CTRL,
        request_remote=request.remote,
    )
    log(
        f"局域网访问已{'开启' if enabled else '关闭'}"
        f"（监听：{', '.join(snap['bound_hosts']) or '—'}）"
    )
    return web.json_response({"ok": True, **snap})


async def h_status(request: web.Request) -> web.Response:
    def _stat():
        with pw.db_connect() as conn:
            return (
                conn.execute("SELECT COUNT(*) FROM sub WHERE enabled=1").fetchone()[0],
                conn.execute(
                    "SELECT COUNT(*) FROM pending WHERE sent=0 AND skipped=0"
                ).fetchone()[0],
                conn.execute("SELECT COUNT(*) FROM pending WHERE sent=1").fetchone()[0],
                conn.execute("SELECT COUNT(*) FROM seen").fetchone()[0],
            )

    subs_total, pending, sent, seen = await asyncio.to_thread(_stat)
    try:
        lan_enabled = access.effective_lan_enabled(read_config(), _SERVER_CTRL)
    except (OSError, ValueError):
        lan_enabled = access.effective_lan_enabled(None, _SERVER_CTRL)
    return web.json_response({
        "subs_total": subs_total,
        "pending": pending,
        "sent": sent,
        "seen": seen,
        "last_scan": STATE["last_scan"],
        "scanning": STATE["scanning"],
        "uptime": time.time() - STATE["started_at"],
        "lan_enabled": lan_enabled,
        "client_is_local": access.is_loopback_ip(request.remote),
    })


def validate_config(parts: dict[str, Any]) -> str | None:
    """服务端业务校验，返回错误信息或 None。

    评审坑⑤：前端描述表的校验只是体验层，curl 一样能绕过。
    更要命的是这类值不会在页面报错，只在后台悄悄出事：
      * scan_interval 太小 → 疯狂请求 Pixiv，很快被风控
      * scan_interval ≤ 0   → 循环空转
      * max_scan 太大      → 单轮跑几小时
    """
    if "scan_interval" in parts:
        v = parts["scan_interval"]
        if v < 60:
            return "扫描间隔不能小于 60 秒（会造成高频请求 Pixiv）"
        if v > 86400 * 7:
            return "扫描间隔不能大于 7 天"
    for iv_key in ("tag_scan_interval", "user_scan_interval"):
        if iv_key in parts:
            v = parts[iv_key]
            if v < 60:
                return "扫描间隔不能小于 60 秒（会造成高频请求 Pixiv）"
            if v > 86400 * 7:
                return "扫描间隔不能大于 7 天"
    if "max_scan" in parts:
        v = parts["max_scan"]
        if v < 10:
            return "单标签扫描量不能小于 10"
        if v > 2000:
            return "单标签扫描量不能大于 2000（单轮会跑很久）"
    if "min_bookmark" in parts:
        if parts["min_bookmark"] < 0:
            return "最低收藏数不能为负"
    if "min_book_per_hour" in parts:
        if parts["min_book_per_hour"] < 0:
            return "每小时收藏增速不能为负"
    if "min_book_rate" in parts:
        v = parts["min_book_rate"]
        if v < 0 or v > 1:
            return "最低收藏率必须在 0~1 之间"
    for k in ("general_target", "ai_target", "r18_target"):
        if k in parts and parts[k] <= 0:
            return f"{k} 必须大于 0"
    if "shelf_life" in parts and parts["shelf_life"] < 0:
        return "保质期不能为负"
    if "min_age_hours" in parts and parts["min_age_hours"] < 0:
        return "最短发布时长不能为负"
    return None


async def h_get_config(request: web.Request) -> web.Response:
    """配置页要同时看 quality 和 sender 里的 R18 字段，合并成一个扁平对象。"""
    cfg = read_config()
    q = dict(cfg.get("quality") or {})
    s = cfg.get("sender") or {}
    for k in SENDER_KEYS:
        if k in s:
            q[k] = s[k]
        elif k in SENDER_DEFAULTS:
            q[k] = SENDER_DEFAULTS[k]
    # 缺的键用 QualityRule 的默认值补上（新加的扫描间隔在旧配置里没有）
    defaults = pw.QualityRule()
    for k in CONFIG_KEYS:
        if k not in q:
            v = getattr(defaults, k, None)
            if v is not None:
                q[k] = v
    legacy = int(q.get("scan_interval") or 21600)
    q.setdefault("tag_scan_interval", legacy)
    q.setdefault("user_scan_interval", legacy)
    return web.json_response(q)


async def h_set_config(request: web.Request) -> web.Response:
    body = await request.json()
    # 分流：R18 字段写 sender，其余写 quality
    sender_part = {k: v for k, v in body.items() if k in SENDER_KEYS}
    quality_part = {k: v for k, v in body.items() if k in CONFIG_KEYS}

    if not sender_part and not quality_part:
        return web.json_response({"error": "没有可保存的字段"}, status=400)

    # 类型与范围兜底。这里以前对 img_size 也走 float()，
    # 一页全量保存就必 500（'regular' 转不了数字）——分成按字段处理，转不动就回 400。
    for k, v in list(quality_part.items()):
        if k in ("exclude_ai", "exclude_ai_user"):
            quality_part[k] = bool(v)
            continue
        if k == "img_size":
            s = str(v if v is not None else "").strip()
            if s not in pw.IMG_SIZE_OPTIONS:
                return web.json_response(
                    {"error": f"图片尺寸只能是 {' / '.join(pw.IMG_SIZE_OPTIONS)}"},
                    status=400,
                )
            quality_part[k] = s
            continue
        if v is None or str(v).strip() == "":
            return web.json_response({"error": f"{k} 不能留空"}, status=400)
        try:
            if k in ("tag_shelf_life", "user_shelf_life", "max_scan",
                     "user_max_scan", "scan_interval",
                     "tag_scan_interval", "user_scan_interval"):
                quality_part[k] = int(float(v))
            else:
                quality_part[k] = float(v)
        except (TypeError, ValueError):
            return web.json_response({"error": f"{k} 要填数字"}, status=400)

    for k, v in list(sender_part.items()):
        if k == "image_retry":
            mode = str(v or "none").lower()
            if mode not in ("none", "rotate", "blur"):
                return web.json_response(
                    {"error": "image_retry 只能是 none / rotate / blur"}, status=400)
            sender_part[k] = mode
            continue
        if k in ("allow_r18", "allow_ai", "send_images",
                 "r18_blur", "r18_blur_resize", "r18_send_image"):
            sender_part[k] = bool(v)
            continue
        if k == "gif_send_max_mb":
            try:
                sender_part[k] = max(1.0, min(50.0, float(v)))
            except (TypeError, ValueError):
                return web.json_response(
                    {"error": "gif_send_max_mb 要是数字"}, status=400)
            continue
        if v is None or str(v).strip() == "":
            return web.json_response({"error": f"{k} 不能留空"}, status=400)
        try:
            if k == "r18_blur_sigma":
                sender_part[k] = max(3.0, min(80.0, float(v)))
            elif k == "r18_blur_width":
                sender_part[k] = max(100, min(2000, int(float(v))))
            elif k == "max_images":
                # 0 = 不设上限；上限 100 与 download_work 的 MAX_PAGES 一致
                sender_part[k] = max(0, min(100, int(float(v))))
            elif k == "per_msg_limit":
                # 一条消息最多 10 张，这是硬上限
                sender_part[k] = max(1, min(10, int(float(v))))
        except (TypeError, ValueError):
            return web.json_response({"error": f"{k} 要填数字"}, status=400)

    # ---- 业务约束：这些值填错了不会报错，只会在后台悄悄出事 ----
    err = validate_config(quality_part)
    if err:
        return web.json_response({"error": err}, status=400)

    def _apply(cfg: dict[str, Any]) -> None:
        if quality_part:
            cfg.setdefault("quality", {}).update(quality_part)
        if sender_part:
            cfg.setdefault("sender", {}).update(sender_part)

    async with DB_LOCK:
        await update_config(_apply)

    changed = {**quality_part, **sender_part}
    log(f"配置已更新：{', '.join(f'{k}={v}' for k, v in changed.items())}")
    return web.json_response({"ok": True})


async def h_subs(request: web.Request) -> web.Response:
    """订阅列表：支持按 target、类型(kind)过滤 + 搜索 + 分页。

    分页参数：page（从 1 开始）、size（10/20/50）。
    过滤参数：target（目标 id）、kind（user/tag）、q（匹配 code 和 name）。
    """
    target = request.query.get("target")
    kind = (request.query.get("kind") or "").strip()
    if kind not in ("user", "tag"):
        kind = ""
    q = (request.query.get("q") or "").strip()
    try:
        page = max(1, int(request.query.get("page") or 1))
    except ValueError:
        page = 1
    try:
        size = int(request.query.get("size") or 10)
    except ValueError:
        size = 10
    if size not in (10, 20, 50):
        size = 10

    target_where: list[str] = []
    target_args: list[Any] = []
    if target:
        # 先转再拼：以前 append 在 int() 前面，传个非数字就留下半截 WHERE，
        # SQL 参数对不上直接 500。
        try:
            target_id = int(target)
        except (TypeError, ValueError):
            target_id = 0
        if target_id > 0:
            target_where.append("s.target_id=?")
            target_args.append(target_id)

    base_where = list(target_where)
    base_args = list(target_args)
    if q:
        base_where.append("(s.code LIKE ? OR s.name LIKE ?)")
        like = f"%{q}%"
        base_args.extend([like, like])

    where = list(base_where)
    args = list(base_args)
    if kind:
        where.append("s.kind=?")
        args.append(kind)

    target_where_sql = ("WHERE " + " AND ".join(target_where)) if target_where else ""
    base_where_sql = ("WHERE " + " AND ".join(base_where)) if base_where else ""
    where_sql = ("WHERE " + " AND ".join(where)) if where else ""

    def _fetch():
        with pw.db_connect() as conn:
            all_total = conn.execute(
                f"SELECT COUNT(*) FROM sub s {target_where_sql}", target_args
            ).fetchone()[0]
            user_c = 0
            tag_c = 0
            for k, c in conn.execute(
                f"SELECT s.kind, COUNT(*) FROM sub s {base_where_sql} GROUP BY s.kind",
                base_args,
            ).fetchall():
                if k == "user":
                    user_c += int(c)
                elif k == "tag":
                    tag_c += int(c)
            counts = {"user": user_c, "tag": tag_c, "all": user_c + tag_c}
            total = (
                counts["user"] if kind == "user"
                else counts["tag"] if kind == "tag"
                else counts["all"]
            )
            pages = max(1, (total + size - 1) // size)
            page_clamped = min(page, pages)
            offset = (page_clamped - 1) * size
            rows = conn.execute(
                "SELECT s.id,s.kind,s.code,s.name,s.enabled,s.created_at,s.target_id,"
                "t.kind AS target_kind,t.target_id AS target_no,t.name AS target_name,"
                "t.enabled AS target_enabled "
                "FROM sub s LEFT JOIN target t ON t.id=s.target_id "
                f"{where_sql} ORDER BY s.id DESC LIMIT ? OFFSET ?",
                [*args, size, offset],
            ).fetchall()
            return total, all_total, counts, page_clamped, pages, [dict(r) for r in rows]

    total, all_total, counts, page_clamped, pages, items = await asyncio.to_thread(_fetch)
    return web.json_response({
        "items": items,
        "total": total,
        "all_total": all_total,
        "counts": counts,
        "page": page_clamped,
        "size": size,
        "pages": pages,
    })


async def h_targets(request: web.Request) -> web.Response:
    """推送目标列表（群 / 私聊）。"""

    def _fetch():
        with pw.db_connect() as conn:
            return [dict(r) for r in conn.execute(
                "SELECT t.*, "
                "(SELECT COUNT(*) FROM sub s WHERE s.target_id=t.id AND s.enabled=1) AS sub_count, "
                "(SELECT COUNT(*) FROM pending p WHERE p.target_id=t.id "
                "AND p.sent=0 AND p.skipped=0) AS pending_count "
                "FROM target t ORDER BY t.kind, t.target_id"
            ).fetchall()]

    items = await asyncio.to_thread(_fetch)
    return web.json_response({"items": items})


async def h_add_target(request: web.Request) -> web.Response:
    body = await request.json()
    kind = str(body.get("kind") or "")
    if kind not in ("group", "user"):
        return web.json_response({"error": "类型只能是 group 或 user"}, status=400)
    try:
        target_no = int(str(body.get("target_id") or "").strip())
    except (TypeError, ValueError):
        return web.json_response({"error": "号码必须是数字"}, status=400)
    if target_no <= 0:
        return web.json_response({"error": "号码不合法"}, status=400)

    async with DB_LOCK:
        def _insert():
            with pw.db_connect() as conn:
                cur = conn.execute(
                    "INSERT INTO target(kind,target_id,name,enabled,created_at) "
                    "VALUES(?,?,?,1,?)",
                    (kind, target_no, str(body.get("name") or ""), int(time.time())),
                )
                conn.commit()
                return cur.lastrowid

        try:
            new_id = await asyncio.to_thread(_insert)
        except sqlite3.IntegrityError:
            return web.json_response({"error": "这个目标已经有了"}, status=400)
    log(f"新增推送目标 {kind}:{target_no}")
    return web.json_response({"ok": True, "id": new_id})


async def h_del_target(request: web.Request) -> web.Response:
    tid = int(request.match_info["id"])

    async with DB_LOCK:
        def _del():
            with pw.db_connect() as conn:
                conn.execute("DELETE FROM sub WHERE target_id=?", (tid,))
                conn.execute("DELETE FROM pending WHERE target_id=? AND sent=0", (tid,))
                conn.execute("DELETE FROM target WHERE id=?", (tid,))
                conn.commit()

        await asyncio.to_thread(_del)
    log(f"删除推送目标 #{tid}（连带其订阅）")
    return web.json_response({"ok": True})


async def h_toggle_target(request: web.Request) -> web.Response:
    """总开关：启用/停用某个群或私聊的全部订阅。"""
    tid = int(request.match_info["id"])
    body = await request.json()
    enabled = 1 if body.get("enabled") else 0

    async with DB_LOCK:
        def _upd():
            with pw.db_connect() as conn:
                conn.execute("UPDATE target SET enabled=? WHERE id=?", (enabled, tid))
                conn.commit()
                return conn.execute(
                    "SELECT kind,target_id FROM target WHERE id=?", (tid,)
                ).fetchone()

        row = await asyncio.to_thread(_upd)
    if not row:
        return web.json_response({"error": "目标不存在"}, status=404)
    state = "启用" if enabled else "停用"
    log(f"目标 {row['kind']}:{row['target_id']} 已{state}（连带全部订阅）")
    return web.json_response({"ok": True})


# --------------------------------------------------------------------------
# 目标管理页：两张按目标三态覆盖表（setu 点播侧 / sender 推送侧）
# --------------------------------------------------------------------------
TRI_KEYS_SETU = ("allow_r18", "allow_ai", "r18_blur",
                 "r18_send_image", "split_text_image")
TRI_KEYS_SENDER = ("allow_r18", "allow_ai", "r18_blur", "r18_send_image")


def _clean_tri_overrides(raw: Any, bool_keys: tuple[str, ...],
                         with_no_hit: bool, field: str) -> dict[str, dict[str, Any]]:
    """把目标管理页的覆盖表洗成三态存储：只收强制值，行全空就整个消失。

    键缺席 = 继承全局，显式 false = 强制关——两态页面的「勾/不勾都是强制值」
    已经废弃。
    """
    if not isinstance(raw, dict):
        raise ValueError(f"{field} 要是对象")
    out: dict[str, dict[str, Any]] = {}
    for key, val in raw.items():
        k = str(key).strip()
        if not (k == "private" or (k.isdigit() and int(k) > 0)):
            raise ValueError(f"{field} 的「{k}」只能是群号或 private")
        if not isinstance(val, dict):
            raise ValueError(f"{field} 的「{k}」要是对象")
        one: dict[str, Any] = {}
        for ok_key in bool_keys:
            if ok_key in val:
                one[ok_key] = bool(val[ok_key])
        if with_no_hit and "no_hit_action" in val:
            if val["no_hit_action"] not in ("fallback", "notice", "retry"):
                raise ValueError(f"{field} 的「{k}」no_hit_action 不合法")
            one["no_hit_action"] = val["no_hit_action"]
        if one:
            out[k] = one
    return out


async def h_get_target_overrides(request: web.Request) -> web.Response:
    """目标管理页一次拿全：两张覆盖表 + 全局默认值（「继承」格子的实际值）。"""
    cfg = read_config()
    st = cfg.get("setu") or {}
    sd = cfg.get("sender") or {}
    return web.json_response({
        "setu_overrides": st.get("overrides") or {},
        "sender_overrides": sd.get("overrides") or {},
        "globals": {
            "sender": {k: bool(sd.get(k, dft)) for k, dft in
                       (("allow_r18", True), ("allow_ai", False),
                        ("r18_blur", True), ("r18_send_image", True),
                        ("split_text_image", True))},
            # 私聊特例：setu 全局没显式写 r18_blur 时按 False 算（老规矩保留）
            "setu": {
                "allow_r18": bool(st.get("allow_r18", True)),
                "allow_ai": bool(st.get("allow_ai", False)),
                "r18_blur": bool(st.get("r18_blur", True)),
                "r18_blur_private": bool(st.get("r18_blur", False)),
                "r18_send_image": bool(sd.get("r18_send_image", True)),
                "split_text_image": bool(st.get("split_text_image", True)),
                "no_hit_action": st.get("no_hit_action",
                                        "fallback" if st.get("fallback", True)
                                        else "notice"),
            },
        },
    })


async def h_set_target_overrides(request: web.Request) -> web.Response:
    """目标管理页保存：两张覆盖表整表替换，一次写盘、整单校验。"""
    try:
        body = await request.json()
    except Exception:  # noqa: BLE001
        return _bad("请求体不是合法 JSON")
    if not isinstance(body, dict):
        return _bad("请求体要是对象")
    patch: dict[str, Any] = {}
    try:
        if "setu_overrides" in body:
            patch["setu_overrides"] = _clean_tri_overrides(
                body["setu_overrides"], TRI_KEYS_SETU, True, "点播覆盖")
        if "sender_overrides" in body:
            patch["sender_overrides"] = _clean_tri_overrides(
                body["sender_overrides"], TRI_KEYS_SENDER, False, "推送覆盖")
    except ValueError as e:
        return _bad(str(e))
    if not patch:
        return _bad("没有可保存的字段")

    def _apply(c: dict[str, Any]) -> None:
        # 只替换 overrides 键本身，setu 段其余键（含 schema_version）原样保留
        if "setu_overrides" in patch:
            c.setdefault("setu", {})["overrides"] = patch["setu_overrides"]
        if "sender_overrides" in patch:
            c.setdefault("sender", {})["overrides"] = patch["sender_overrides"]

    async with DB_LOCK:
        await update_config(_apply)
    log("目标管理已更新（点播/推送按目标覆盖）")
    cfg2 = read_config()
    return web.json_response({
        "ok": True,
        "setu_overrides": (cfg2.get("setu") or {}).get("overrides") or {},
        "sender_overrides": (cfg2.get("sender") or {}).get("overrides") or {},
    })


async def h_add_sub(request: web.Request) -> web.Response:
    body = await request.json()
    kind = str(body.get("kind") or "")
    code = str(body.get("code") or "").strip()
    target_id = int(body.get("target_id") or 0)
    if kind not in ("user", "tag"):
        return web.json_response({"error": "类型只能是 user 或 tag"}, status=400)
    if not code:
        return web.json_response({"error": "内容不能为空"}, status=400)
    if kind == "user" and not code.isdigit():
        return web.json_response({"error": "画师要填纯数字的 userId"}, status=400)
    if target_id <= 0:
        return web.json_response({"error": "必须先选推送目标"}, status=400)
    # 目标要存在
    def _get_target():
        with pw.db_connect() as conn:
            return conn.execute(
                "SELECT * FROM target WHERE id=?", (target_id,)
            ).fetchone()

    t = await asyncio.to_thread(_get_target)
    if not t:
        return web.json_response({"error": "推送目标不存在"}, status=400)

    async with DB_LOCK:
        def _insert():
            with pw.db_connect() as conn:
                conn.execute(
                    "INSERT INTO sub(kind,code,created_at,target_id) VALUES(?,?,?,?)",
                    (kind, code, int(time.time()), target_id),
                )
                conn.commit()

        try:
            await asyncio.to_thread(_insert)
        except sqlite3.IntegrityError:
            return web.json_response({"error": "这个目标下已有相同订阅"}, status=400)
    log(f"新增订阅 [{kind}] {code} → {t['kind']}:{t['target_id']}")
    return web.json_response({"ok": True})


async def h_toggle_sub(request: web.Request) -> web.Response:
    sub_id = int(request.match_info["id"])
    body = await request.json()
    enabled = 1 if body.get("enabled") else 0

    async with DB_LOCK:
        def _upd():
            with pw.db_connect() as conn:
                conn.execute("UPDATE sub SET enabled=? WHERE id=?", (enabled, sub_id))
                conn.commit()

        await asyncio.to_thread(_upd)
    log(f"订阅 #{sub_id} {'启用' if enabled else '停用'}")
    return web.json_response({"ok": True})


async def h_del_sub(request: web.Request) -> web.Response:
    sub_id = int(request.match_info["id"])

    async with DB_LOCK:
        def _del():
            with pw.db_connect() as conn:
                conn.execute("DELETE FROM sub WHERE id=?", (sub_id,))
                conn.commit()

        await asyncio.to_thread(_del)
    log(f"删除订阅 #{sub_id}")
    return web.json_response({"ok": True})


def _parse_sub_ids(raw: Any) -> list[int]:
    if not isinstance(raw, list):
        return []
    out: list[int] = []
    seen: set[int] = set()
    for x in raw:
        if isinstance(x, bool):
            continue
        try:
            v = int(x)
        except (TypeError, ValueError):
            continue
        if v > 0 and v not in seen:
            seen.add(v)
            out.append(v)
            if len(out) >= 1000:
                break
    return out


async def h_batch_subs(request: web.Request) -> web.Response:
    """批量管理订阅：enable / disable / delete / copy / move / add。"""
    try:
        body = await request.json()
    except Exception:
        return web.json_response({"error": "请求体必须是 JSON"}, status=400)
    if not isinstance(body, dict):
        return web.json_response({"error": "请求体必须是 JSON 对象"}, status=400)

    action = str(body.get("action") or "").strip()

    if action in ("enable", "disable", "delete"):
        ids = _parse_sub_ids(body.get("ids"))
        if not ids:
            return web.json_response({"error": "请先选择至少一条订阅"}, status=400)
        ph = ",".join("?" for _ in ids)

        async with DB_LOCK:
            def _run():
                with pw.db_connect() as conn:
                    if action in ("enable", "disable"):
                        enabled = 1 if action == "enable" else 0
                        cur = conn.execute(
                            f"UPDATE sub SET enabled=? WHERE id IN ({ph})",
                            [enabled, *ids],
                        )
                    else:
                        cur = conn.execute(
                            f"DELETE FROM sub WHERE id IN ({ph})",
                            ids,
                        )
                    conn.commit()
                    return int(cur.rowcount or 0)

            affected = await asyncio.to_thread(_run)

        label = "启用" if action == "enable" else "停用" if action == "disable" else "删除"
        log(f"批量{label}订阅 {affected} 条")
        return web.json_response({"ok": True, "affected": affected})

    if action in ("copy", "move"):
        ids = _parse_sub_ids(body.get("ids"))
        if not ids:
            return web.json_response({"error": "请先选择至少一条订阅"}, status=400)
        try:
            dest_target_id = int(body.get("dest_target_id") or 0)
        except (TypeError, ValueError):
            dest_target_id = 0
        if dest_target_id <= 0:
            return web.json_response({"error": "请选择目标群或私聊"}, status=400)

        ph = ",".join("?" for _ in ids)

        async with DB_LOCK:
            def _transfer():
                with pw.db_connect() as conn:
                    dest_t = conn.execute(
                        "SELECT * FROM target WHERE id=?", (dest_target_id,)
                    ).fetchone()
                    if not dest_t:
                        return None, 0, 0, 0, 0
                    rows = conn.execute(
                        f"SELECT id,kind,code,name,enabled,target_id FROM sub WHERE id IN ({ph})",
                        ids,
                    ).fetchall()
                    now = int(time.time())
                    inserted = 0
                    existed = 0
                    same_target = 0
                    removed = 0
                    for r in rows:
                        if int(r["target_id"]) == dest_target_id:
                            same_target += 1
                            continue
                        try:
                            conn.execute(
                                "INSERT INTO sub(kind,code,name,enabled,created_at,target_id) "
                                "VALUES(?,?,?,?,?,?)",
                                (r["kind"], r["code"], r["name"] or "",
                                 int(r["enabled"]), now, dest_target_id),
                            )
                            inserted += 1
                        except sqlite3.IntegrityError:
                            existed += 1
                        if action == "move":
                            conn.execute("DELETE FROM sub WHERE id=?", (r["id"],))
                            removed += 1
                    conn.commit()
                    return dict(dest_t), inserted, existed, same_target, removed

            dest_t, inserted, existed, same_target, removed = await asyncio.to_thread(_transfer)

        if dest_t is None:
            return web.json_response({"error": "目标不存在"}, status=400)
        op_label = "复制" if action == "copy" else "移动"
        log(
            f"批量{op_label}订阅 → {dest_t['kind']}:{dest_t['target_id']}"
            f"（新增 {inserted}，已存在 {existed}，同目标跳过 {same_target}）"
        )
        return web.json_response({
            "ok": True,
            "affected": inserted,
            "existed": existed,
            "same_target": same_target,
            "removed": removed,
        })

    if action == "add":
        try:
            target_id = int(body.get("target_id") or 0)
        except (TypeError, ValueError):
            target_id = 0
        kind = str(body.get("kind") or "").strip()
        raw_codes = body.get("codes")
        if target_id <= 0:
            return web.json_response({"error": "必须先选推送目标"}, status=400)
        if kind not in ("user", "tag"):
            return web.json_response({"error": "类型只能是 user 或 tag"}, status=400)
        if not isinstance(raw_codes, list) or not raw_codes:
            return web.json_response({"error": "请填写至少一条订阅内容"}, status=400)
        if len(raw_codes) > 500:
            return web.json_response({"error": "单次最多批量添加 500 条"}, status=400)

        valid_codes: list[str] = []
        seen_codes: set[str] = set()
        invalid: list[str] = []
        for entry in raw_codes:
            raw = str(entry or "").strip()
            if not raw:
                continue
            if kind == "user":
                if raw.isdigit():
                    code = raw
                else:
                    m = re.search(r"/users/(\d+)", raw) or re.search(r"[?&]id=(\d+)", raw)
                    if not m:
                        invalid.append(raw)
                        continue
                    code = m.group(1)
            else:
                code = raw
            if code not in seen_codes:
                seen_codes.add(code)
                valid_codes.append(code)

        if not valid_codes and not invalid:
            return web.json_response({"error": "内容不能为空"}, status=400)

        async with DB_LOCK:
            def _add():
                with pw.db_connect() as conn:
                    t = conn.execute(
                        "SELECT * FROM target WHERE id=?", (target_id,)
                    ).fetchone()
                    if not t:
                        return None, 0, 0
                    now = int(time.time())
                    added = 0
                    existed = 0
                    for code in valid_codes:
                        try:
                            conn.execute(
                                "INSERT INTO sub(kind,code,created_at,target_id) VALUES(?,?,?,?)",
                                (kind, code, now, target_id),
                            )
                            added += 1
                        except sqlite3.IntegrityError:
                            existed += 1
                    conn.commit()
                    return dict(t), added, existed

            t, added, existed = await asyncio.to_thread(_add)

        if t is None:
            return web.json_response({"error": "推送目标不存在"}, status=400)
        log(
            f"批量新增订阅 [{kind}] → {t['kind']}:{t['target_id']}"
            f"（新增 {added}，已存在 {existed}，无效 {len(invalid)}）"
        )
        return web.json_response({
            "ok": True,
            "added": added,
            "existed": existed,
            "invalid": invalid,
        })

    return web.json_response({"error": f"不支持的批量操作：{action}"}, status=400)


async def h_queue(request: web.Request) -> web.Response:
    def _fetch():
        with pw.db_connect() as conn:
            return [dict(r) for r in conn.execute(
                "SELECT id,pid,kind,code,url,title,user_name,illust_type,"
                "page_count,is_r18,is_ai,created_at,target_id FROM pending "
                "WHERE sent=0 AND skipped=0 ORDER BY id DESC LIMIT 200"
            ).fetchall()]

    items = await asyncio.to_thread(_fetch)
    s = read_config().get("sender") or {}
    return web.json_response({
        "items": items,
        "paused": bool(s.get("paused", False)),
        "enabled": bool(s.get("enabled", False)),
        "interval": int(s.get("interval", 60)),
        "batch_limit": int(s.get("batch_limit", 5)),
        "send_gap": float(s.get("send_gap", 6)),
    })


async def h_pause_queue(request: web.Request) -> web.Response:
    """暂停/恢复/启停发送器，顺带调一輪发几条、两条隔多久、两轮隔多久。"""
    body = await request.json()
    if not any(k in body for k in ("paused", "batch_limit", "send_gap",
                                   "enabled", "interval")):
        return web.json_response(
            {"error": "至少要给 paused / batch_limit / send_gap / enabled / interval 之一"},
            status=400,
        )

    patch: dict[str, Any] = {}
    if "paused" in body:
        patch["paused"] = bool(body["paused"])
    if "enabled" in body:
        # 发送器总闸：关了整个发送循环直接跳过（入队照常）
        patch["enabled"] = bool(body["enabled"])
    if "interval" in body:
        try:
            n = int(float(body["interval"]))
        except (TypeError, ValueError):
            return web.json_response({"error": "interval 要是整数"}, status=400)
        if not (20 <= n <= 86400):
            return web.json_response(
                {"error": "interval 要在 20~86400 秒之间"}, status=400
            )
        patch["interval"] = n
    if "batch_limit" in body:
        try:
            n = int(body["batch_limit"])
        except (TypeError, ValueError):
            return web.json_response({"error": "batch_limit 要是整数"}, status=400)
        if not (1 <= n <= 200):
            return web.json_response(
                {"error": "batch_limit 要在 1~200 之间"}, status=400
            )
        patch["batch_limit"] = n
    if "send_gap" in body:
        try:
            g = float(body["send_gap"])
        except (TypeError, ValueError):
            return web.json_response({"error": "send_gap 要是数字"}, status=400)
        if not (0 <= g <= 600):
            return web.json_response(
                {"error": "send_gap 要在 0~600 秒之间"}, status=400
            )
        patch["send_gap"] = g

    # 以前这里 read_config() 拿整份快照再 write_config() 覆盖写，
    # 和 update_config 走的是两把不同的锁，并发时会吞掉别人的修改。
    def _apply(c: dict[str, Any]) -> None:
        c.setdefault("sender", {}).update(patch)

    async with DB_LOCK:
        cfg = await update_config(_apply)
    sender = cfg.get("sender") or {}
    out = {
        "paused": bool(sender.get("paused", False)),
        "enabled": bool(sender.get("enabled", False)),
        "interval": int(sender.get("interval", 60)),
        "batch_limit": int(sender.get("batch_limit", 5)),
        "send_gap": float(sender.get("send_gap", 6)),
    }

    if "paused" in body:
        log("发送已暂停（队列继续接收）" if out["paused"] else "发送已恢复")
    if "enabled" in body:
        log("发送器已启用" if out["enabled"] else "发送器已停用（入队照常，不往外发）")
    log(f"发送参数已更新：一轮 {out['batch_limit']} 条，间隔 {out['send_gap']} 秒，"
        f"两轮间隔 {out['interval']} 秒")
    return web.json_response({"ok": True, **out})


async def h_drop_queue(request: web.Request) -> web.Response:
    qid = int(request.match_info["id"])

    async with DB_LOCK:
        def _drop():
            with pw.db_connect() as conn:
                conn.execute("UPDATE pending SET sent=1, sent_at=? WHERE id=?",
                             (int(time.time()), qid))
                conn.commit()

        await asyncio.to_thread(_drop)
    log(f"队列 #{qid} 已丢弃")
    return web.json_response({"ok": True})


async def h_logs(request: web.Request) -> web.Response:
    return web.json_response({"items": list(LOG_BUF)})


async def h_get_perms(request: web.Request) -> web.Response:
    """读推送权限：可用群 / 可用私聊。"""
    cfg = read_config()
    s = cfg.get("sender") or {}
    return web.json_response({
        "groups": [int(g) for g in (s.get("groups") or [])],
        "users": [int(u) for u in (s.get("users") or [])],
        "enabled": bool(s.get("enabled", False)),
        "private_enabled": bool((cfg.get("perms") or {}).get("private_enabled", True)),
    })


async def h_set_perms(request: web.Request) -> web.Response:
    """写推送权限。只接受整数列表，去重排序。"""
    body = await request.json()
    clean: dict[str, Any] = {}
    for key in PERM_KEYS:
        if key not in body:
            continue
        raw = body[key]
        if not isinstance(raw, list):
            return web.json_response({"error": f"{key} 必须是列表"}, status=400)
        nums: list[int] = []
        for v in raw:
            try:
                n = int(str(v).strip())
            except (TypeError, ValueError):
                return web.json_response(
                    {"error": f"{key} 里有非数字项：{v}"}, status=400
                )
            if n > 0:
                nums.append(n)
        clean[key] = sorted(set(nums))

    priv = body.get("private_enabled")
    has_priv = isinstance(priv, bool)
    if not clean and not has_priv:
        return web.json_response({"error": "没有可保存的字段"}, status=400)

    async with DB_LOCK:
        if clean:
            await update_config(lambda c: c.setdefault("sender", {}).update(clean))
        if has_priv:
            await update_config(lambda c: c.setdefault("perms", {}).__setitem__(
                "private_enabled", bool(priv)))

    parts = []
    if "groups" in clean:
        parts.append(f"可用群 {len(clean['groups'])} 个")
    if "users" in clean:
        parts.append(f"可用私聊 {len(clean['users'])} 个")
    log("权限已更新：" + "，".join(parts))
    return web.json_response({"ok": True, **clean})


# --------------------------------------------------------------------------
# Cookie 配置
# --------------------------------------------------------------------------
def mask_cookie(raw: str) -> dict[str, Any]:
    """脱敏展示：只回长度和头尾，绝不把完整 cookie 交给前端。"""
    raw = raw or ""
    if not raw:
        return {"set": False, "length": 0, "preview": "", "keys": []}
    keys = []
    for part in raw.split(";"):
        k = part.split("=", 1)[0].strip()
        if k and k not in keys:
            keys.append(k)
    head = raw[:18]
    tail = raw[-12:] if len(raw) > 30 else ""
    preview = f"{head}…{tail}" if tail else head
    return {
        "set": True,
        "length": len(raw),
        "preview": preview,
        "keys": keys[:30],
    }


def clean_cookie(raw: str) -> str:
    """去掉换行、引号，压缩多余空格。"""
    s = (raw or "").replace("\r", "").replace("\n", "")
    s = s.replace('"', "").replace("'", "")
    # 分号后统一一个空格
    parts = [p.strip() for p in s.split(";") if p.strip()]
    return "; ".join(parts)


def validate_pixiv_cookie(cookie: str) -> str | None:
    """校验并规整 Pixiv cookie。返回错误信息，None 表示通过。

    PHPSESSID 形如 `12345678_xxxx`，前段是 Pixiv 账号 uid。
    """
    pairs: dict[str, str] = {}
    for part in cookie.split(";"):
        if "=" in part:
            k, v = part.split("=", 1)
            pairs[k.strip()] = v.strip()

    php = pairs.get("PHPSESSID", "")
    if not php:
        return "cookie 里缺少 PHPSESSID。在 P 站按 F12 → Network → 随便搜个标签 → 复制请求头里的 cookie"
    uid = php.split("_", 1)[0]
    if not uid.isdigit():
        return "PHPSESSID 格式不对（应该是 数字_一串字符），请重新复制"
    return None


async def h_get_cookies(request: web.Request) -> web.Response:
    cfg = read_config()
    # SauceNAO 的凭据改成 API Key，在「以图搜图」页维护，这里只剩 Pixiv
    return web.json_response({"pixiv": mask_cookie(cfg.get("pixivcookie") or "")})


async def h_set_cookies(request: web.Request) -> web.Response:
    """保存 cookie。现在只有 kind=pixiv；SauceNAO 走 API Key（/api/saucenao/key）。"""
    body = await request.json()
    kind = str(body.get("kind") or "")
    value = clean_cookie(str(body.get("value") or ""))

    if kind == "saucenao":
        return web.json_response(
            {"error": "SauceNAO 已改成 API Key，请到「以图搜图」页配置"}, status=400
        )
    if kind != "pixiv":
        return web.json_response({"error": "kind 只能是 pixiv"}, status=400)
    if not value:
        return web.json_response({"error": "cookie 不能为空"}, status=400)

    err = validate_pixiv_cookie(value)
    if err:
        return web.json_response({"error": err}, status=400)

    async with DB_LOCK:
        await update_config(lambda cfg: cfg.__setitem__("pixivcookie", value))

    log(f"已更新 pixiv cookie（长度 {len(value)}）")
    return web.json_response({"ok": True, **mask_cookie(value)})


async def h_test_cookie(request: web.Request) -> web.Response:
    """实测 cookie 是否还有效：pixiv 拉一次 /ajax/user/{uid}，saucenao 查一次接口。"""
    body = await request.json()
    kind = str(body.get("kind") or "")
    cfg = read_config()

    if kind == "pixiv":
        cookie = cfg.get("pixivcookie") or ""
        m = re.search(r"PHPSESSID=(\d+)_", cookie)
        if not m:
            return web.json_response({"ok": False, "error": "cookie 里没有可用的 PHPSESSID"})
        uid = m.group(1)
        url = f"https://www.pixiv.net/ajax/user/{uid}/profile/all?lang=zh"
        headers = {
            "referer": "https://www.pixiv.net/",
            "user-agent": (
                "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 "
                "(KHTML, like Gecko) Chrome/137.0.0.0 Safari/537.36"
            ),
            "cookie": cookie,
        }
        try:
            async with aiohttp.ClientSession() as s:
                async with s.get(url, headers=headers,
                                proxy=net.proxy_for(cfg, "pixiv"),
                                timeout=aiohttp.ClientTimeout(total=25)) as r:
                    if r.status == 200:
                        return web.json_response({"ok": True, "detail": f"账号 uid {uid} 可用"})
                    return web.json_response({
                        "ok": False,
                        "error": f"P 站返回 {r.status}，cookie 可能已失效",
                    })
        except Exception as e:  # noqa: BLE001
            return web.json_response({"ok": False, "error": f"请求失败：{type(e).__name__}"})

    if kind == "saucenao":
        return web.json_response(
            {"ok": False, "error": "SauceNAO 已改成 API Key，请到「以图搜图」页点「测一下」"}
        )

    return web.json_response({"error": "kind 只能是 pixiv"}, status=400)


# --------------------------------------------------------------------------
# #图 配置
# --------------------------------------------------------------------------
SETU_DEFAULTS: dict[str, Any] = {
    "enabled": True,
    "allow_r18": True,
    "allow_ai": False,
    "sample_size": 18,
    "max_images": 3,
    "fallback": True,
    "no_hit_action": "fallback",
    "retry_rounds": 2,
    "min_bookmark": 0,
    "min_book_rate": 0.0,
    "min_book_per_hour": 0,
    "shelf_life_days": 0,
    "min_age_hours": 0.0,
    "random_tags": [],
    "random_mode": "tag",
    "split_text_image": True,
    # 和 piext_commands.SETU_DEFAULTS 保持一致（那边是运行时真源，
    # 这里是页面读写的副本；tests 里有一条断言两份完全相同）
    "r18_blur": True,
    "img_size": "regular",
    "per_msg_limit": 10,
}

RANDOM_MODES: dict[str, str] = {
    "tag": "随机指定标签中的作品",
    "subscribe": "随机订阅中的作品",
    "follow": "随机关注画师的作品",
    "bookmark": "随机收藏中的作品",
}

SETU_BOOL_KEYS = ("enabled", "allow_r18", "allow_ai", "fallback",
                  "split_text_image")
SETU_INT_KEYS = {
    "sample_size": (1, 1000),
    # 0 = 不设上限（多页作品全发）
    "max_images": (0, 100),
    # 一条消息里最多几张，硬上限 10
    "per_msg_limit": (1, 10),
    "min_bookmark": (0, 100000),
    "min_book_per_hour": (0, 500),
    "shelf_life_days": (0, 3650),
    "retry_rounds": (1, 2),
}
NO_HIT_ACTIONS = ("fallback", "notice", "retry")


async def h_get_setu(request: web.Request) -> web.Response:
    cfg = read_config()
    raw_setu = cfg.get("setu") or {}
    cur = dict(SETU_DEFAULTS)
    cur.update({k: v for k, v in raw_setu.items()
                if k in SETU_DEFAULTS})
    # 顺带把「沿用推送门槛」时的实际值告诉前端，好让人知道 0 代表什么
    q = cfg.get("quality") or {}
    return web.json_response({
        "setu": cur,
        # r18_blur 是三态：没显式写 = 群里默认糊、私聊默认不糊。
        # 页面要能区分「未设置」和「显式开」，所以单独告诉它写没写。
        "r18_blur_explicit": "r18_blur" in raw_setu,
        "modes": [{"v": k, "t": v} for k, v in RANDOM_MODES.items()],
        "quality_ref": {
            "min_bookmark": q.get("min_bookmark", 200),
            "min_book_rate": q.get("min_book_rate", 0.2),
        },
    })


async def h_set_setu(request: web.Request) -> web.Response:
    body = await request.json()
    clean: dict[str, Any] = {}
    # r18_blur 三态：'' = 删键（回到「群里糊、私聊不糊」的缺省），开/关 = 显式写
    r18_blur_unset = False
    if "r18_blur" in body:
        v = body["r18_blur"]
        if v is None or v == "":
            r18_blur_unset = True
        elif isinstance(v, bool):
            clean["r18_blur"] = v
        else:
            return web.json_response(
                {"error": "r18_blur 只能是 开 / 关 / 未设置"}, status=400)

    for k in SETU_BOOL_KEYS:
        if k in body:
            clean[k] = bool(body[k])

    for k, (lo, hi) in SETU_INT_KEYS.items():
        if k in body:
            try:
                v = int(float(body[k]))
            except (TypeError, ValueError):
                return web.json_response({"error": f"{k} 要是整数"}, status=400)
            if not (lo <= v <= hi):
                return web.json_response(
                    {"error": f"{k} 要在 {lo}~{hi} 之间"}, status=400
                )
            clean[k] = v

    if "min_book_rate" in body:
        try:
            r = float(body["min_book_rate"])
        except (TypeError, ValueError):
            return web.json_response({"error": "min_book_rate 要是数字"}, status=400)
        if not (0 <= r <= 100):
            return web.json_response(
                {"error": "min_book_rate 要在 0~100 之间"}, status=400
            )
        clean["min_book_rate"] = r

    if "min_age_hours" in body:
        try:
            h = float(body["min_age_hours"])
        except (TypeError, ValueError):
            return web.json_response({"error": "min_age_hours 要是数字"}, status=400)
        if not (0 <= h <= 72):
            return web.json_response(
                {"error": "min_age_hours 要在 0~72 之间"}, status=400
            )
        clean["min_age_hours"] = h

    if "random_tags" in body:
        raw = body["random_tags"]
        if isinstance(raw, str):
            raw = re.split(r"[,，\s]+", raw)
        if not isinstance(raw, list):
            return web.json_response({"error": "random_tags 要是列表"}, status=400)
        tags, seen = [], set()
        for t in raw:
            s = str(t).strip()
            if not s or s in seen:
                continue
            if len(s) > 60:
                return web.json_response(
                    {"error": f"标签太长：{s[:20]}…"}, status=400
                )
            seen.add(s)
            tags.append(s)
        clean["random_tags"] = tags[:50]

    if "no_hit_action" in body:
        a = str(body["no_hit_action"]).strip()
        if a not in NO_HIT_ACTIONS:
            return web.json_response(
                {"error": f"no_hit_action 只能是 {'/'.join(NO_HIT_ACTIONS)}"},
                status=400,
            )
        clean["no_hit_action"] = a

    if "random_mode" in body:
        m = str(body["random_mode"]).strip()
        if m not in RANDOM_MODES:
            return web.json_response(
                {"error": f"random_mode 只能是 {'/'.join(RANDOM_MODES)}"},
                status=400,
            )
        clean["random_mode"] = m

    if "img_size" in body:
        s = str(body["img_size"]).strip()
        if s not in pw.IMG_SIZE_OPTIONS:
            return web.json_response(
                {"error": f"发送图片规格只能是 {' / '.join(pw.IMG_SIZE_OPTIONS)}"},
                status=400,
            )
        clean["img_size"] = s

    if not clean and not r18_blur_unset:
        return web.json_response({"error": "没有可保存的字段"}, status=400)

    merged: dict[str, Any] = {}

    def _apply(cfg: dict[str, Any]) -> None:
        # 在现有 setu 段上改，不能从 SETU_DEFAULTS 重建——
        # 那样会把 overrides（「目标管理」存的）整段抹掉。
        # 也不做 setdefault 补全：把默认值显式写进 config 会废掉
        # 「r18_blur 没写 = 私聊不糊」这类缺省魔法，页面读值自己补默认。
        cur = dict(cfg.get("setu") or {})
        if r18_blur_unset:
            cur.pop("r18_blur", None)
        cur.update(clean)
        cfg["setu"] = cur
        merged.clear()
        merged.update(cur)

    async with DB_LOCK:
        await update_config(_apply)

    log(f"#图 配置已更新：{list(clean.keys())}")
    return web.json_response({"ok": True, "setu": merged})


# --------------------------------------------------------------------------
# 代理
# --------------------------------------------------------------------------
PROXY_TEST_URLS = {
    "pixiv": "https://www.pixiv.net/",
    "saucenao": "https://saucenao.com/",
    "booru": "https://danbooru.donmai.us/posts.json?limit=1",
}
PROXY_TEST_UA = (
    "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 "
    "(KHTML, like Gecko) Chrome/137.0.0.0 Safari/537.36"
)


async def h_get_proxy(request: web.Request) -> web.Response:
    cfg = read_config()
    return web.json_response({
        **net.normalize_proxy(cfg),
        "effective": net.effective(cfg),
        "desc": net.MODULE_DESC,
    })


async def h_set_proxy(request: web.Request) -> web.Response:
    body = await request.json()
    url, err = net.validate_url(body.get("url"))
    if err:
        return web.json_response({"error": err}, status=400)

    enabled = bool(body.get("enabled", True))
    if enabled and not url:
        return web.json_response({"error": "总开关开着就得填代理地址"}, status=400)

    raw_mods = body.get("modules") or {}
    mods = {m: bool(raw_mods.get(m, True)) for m in net.MODULES}

    def _apply(cfg: dict[str, Any]) -> None:
        cfg["proxy"] = {"enabled": enabled, "url": url, "modules": mods}

    async with DB_LOCK:
        await update_config(_apply)

    log(f"代理已更新：{'开' if enabled else '关'} {url or '（空）'} "
        f"模块={ '、'.join(f'{k}:{"开" if v else "关"}' for k, v in mods.items()) }")
    cfg = read_config()
    return web.json_response({
        "ok": True,
        **net.normalize_proxy(cfg),
        "effective": net.effective(cfg),
    })


async def h_test_proxy(request: web.Request) -> web.Response:
    """分别用当前（可覆盖）配置请求 pixiv / saucenao，报出口与耗时。"""
    cfg = read_config()
    try:
        body = await request.json()
    except Exception:  # noqa: BLE001
        body = {}
    if isinstance(body, dict) and ("url" in body or "enabled" in body):
        url, err = net.validate_url(body.get("url"))
        if err:
            return web.json_response({"error": err}, status=400)
        raw_mods = body.get("modules") or {}
        cfg = dict(cfg)
        cfg["proxy"] = {
            "enabled": bool(body.get("enabled", True)),
            "url": url,
            "modules": {m: bool(raw_mods.get(m, True)) for m in net.MODULES},
        }

    async def one(module: str, url: str) -> dict[str, Any]:
        proxy = net.proxy_for(cfg, module)
        t0 = time.monotonic()
        headers = {"user-agent": PROXY_TEST_UA}
        session_kwargs: dict[str, Any] = {}
        if module == "booru":
            headers = {
                "user-agent": _booru_ua(),
                "accept": "application/json",
            }
            session_kwargs["connector"] = aiohttp.TCPConnector(
                ssl=_booru_ssl_context()
            )
        try:
            async with aiohttp.ClientSession(**session_kwargs) as s:
                async with s.get(url, proxy=proxy, allow_redirects=False,
                                 headers=headers,
                                 timeout=aiohttp.ClientTimeout(total=8)) as r:
                    return {
                        "ok": r.status < 400,
                        "status": r.status,
                        "ms": int((time.monotonic() - t0) * 1000),
                        "via": "proxy" if proxy else "direct",
                    }
        except Exception as e:  # noqa: BLE001
            return {
                "ok": False,
                "error": type(e).__name__,
                "ms": int((time.monotonic() - t0) * 1000),
                "via": "proxy" if proxy else "direct",
            }

    out: dict[str, Any] = {}
    for module, url in PROXY_TEST_URLS.items():
        out[module] = await one(module, url)

    return web.json_response({
        "ok": all(v["ok"] for v in out.values()),
        "results": out,
    })


# --------------------------------------------------------------------------
# 以图搜图（SauceNAO）
# --------------------------------------------------------------------------
def _sauce_public() -> dict[str, Any]:
    """给页面的视图：key 只回长度和头尾，明文不出后端。"""
    cfg = read_config()
    sc = sauce.load_cfg(cfg)
    recovery_used_today = 0
    try:
        import piext_booru.sauce_recovery as sauce_recovery

        conn = pw.db_connect()
        try:
            recovery_used_today = int(
                sauce_recovery.get_quota_snapshot(conn, cfg).get("used_today", 0)
            )
        finally:
            conn.close()
    except Exception:  # noqa: BLE001
        recovery_used_today = 0
    return {
        "enabled": sc["enabled"],
        "configured": bool(sc["api_key"]),
        **sauce.mask_key(sc["api_key"]),
        "min_similarity": sc["min_similarity"],
        "pixiv_first": sc["pixiv_first"],
        "numres": sc["numres"],
        "db": sc["db"],
        "timeout": sc["timeout"],
        "recovery_daily_limit": sc["recovery_daily_limit"],
        "recovery_used_today": recovery_used_today,
        "quota": dict(sauce.LAST_QUOTA) or None,
    }


async def h_get_saucenao(request: web.Request) -> web.Response:
    return web.json_response(_sauce_public())


async def h_set_saucenao(request: web.Request) -> web.Response:
    body = await request.json()
    clean: dict[str, Any] = {}
    if "enabled" in body:
        clean["enabled"] = bool(body["enabled"])
    if "pixiv_first" in body:
        clean["pixiv_first"] = bool(body["pixiv_first"])
    for key, (lo, hi) in {
        "min_similarity": (0, 100),
        "numres": (1, 10),
        "db": (0, 999),
        "timeout": (5, 60),
        "recovery_daily_limit": (0, 1000),
    }.items():
        if key in body:
            try:
                v = int(float(body[key]))
            except (TypeError, ValueError):
                return web.json_response({"error": f"{key} 要是数字"}, status=400)
            if not (lo <= v <= hi):
                return web.json_response(
                    {"error": f"{key} 要在 {lo}~{hi} 之间"}, status=400
                )
            clean[key] = v

    if not clean:
        return web.json_response({"error": "没有可保存的字段"}, status=400)

    async with DB_LOCK:
        await update_config(lambda c: c.setdefault("saucenao", {}).update(clean))
    log("搜图配置已更新：" + "、".join(f"{k}={v}" for k, v in clean.items()))
    return web.json_response({"ok": True, **_sauce_public()})


async def h_set_sauce_key(request: web.Request) -> web.Response:
    body = await request.json()
    key = str(body.get("api_key") or "").strip()
    ok, err = sauce.key_ok(key)
    if not ok:
        return web.json_response({"error": err}, status=400)

    async with DB_LOCK:
        await update_config(
            lambda c: c.setdefault("saucenao", {}).update({"api_key": key})
        )
    log(f"SauceNAO API Key 已更新（长度 {len(key)}）")
    return web.json_response({"ok": True, **_sauce_public()})


async def h_clear_sauce_key(request: web.Request) -> web.Response:
    async with DB_LOCK:
        await update_config(
            lambda c: c.setdefault("saucenao", {}).update({"api_key": ""})
        )
    log("SauceNAO API Key 已清空")
    return web.json_response({"ok": True, **_sauce_public()})


async def h_test_saucenao(request: web.Request) -> web.Response:
    """测 key：走 testmode=1（SauceNAO 仍会消耗 1 次搜图额度，官方无免额度校验接口）。"""
    cfg = read_config()
    sc = sauce.load_cfg(cfg)
    if not sc["enabled"]:
        return web.json_response({"ok": False, "error": "搜图开关还没打开"})
    if not sc["api_key"]:
        return web.json_response({"ok": False, "error": "还没配置 API Key"})

    from PIL import Image

    buf = io.BytesIO()
    Image.new("RGB", (64, 64), (128, 128, 128)).save(buf, "JPEG", quality=70)
    try:
        await sauce.search(cfg, buf.getvalue(),
                           net.proxy_for(cfg, "saucenao"), testmode=1)
    except sauce.SauceError as e:
        return web.json_response({"ok": False, "error": str(e)})
    raw_acct = str(sauce.LAST_QUOTA.get("account_type") or "").strip()
    acct_label = {"0": "匿名", "1": "免费档", "2": "付费档"}.get(
        raw_acct, f"档位 {raw_acct}" if raw_acct else "未知档位"
    )
    return web.json_response({
        "ok": True,
        "detail": f"可用（{acct_label}）",
        "quota": dict(sauce.LAST_QUOTA),
    })


# --------------------------------------------------------------------------
# 外部图库（Booru）
# --------------------------------------------------------------------------
def _booru_ssl_context():
    import ssl

    try:
        import piext_booru as booru

        if hasattr(booru, "default_ssl_context"):
            return booru.default_ssl_context()
    except Exception:  # noqa: BLE001
        pass
    try:
        import certifi

        return ssl.create_default_context(cafile=certifi.where())
    except Exception:  # noqa: BLE001
        return ssl.create_default_context()


def _booru_ua() -> str:
    try:
        import piext_booru as booru

        ua = getattr(booru, "DEFAULT_USER_AGENT", "")
        if ua:
            return str(ua)
        from piext_booru import base as booru_base

        ua = getattr(booru_base, "DEFAULT_USER_AGENT", "")
        if ua:
            return str(ua)
    except Exception:  # noqa: BLE001
        pass
    return "piext/1.0 (+https://github.com/local/piext)"


def _mask_secret(val: str) -> dict[str, Any]:
    s = str(val or "").strip()
    if not s:
        return {"configured": False, "length": 0, "preview": ""}
    preview = f"{s[:4]}…{s[-4:]}" if len(s) > 10 else "…"
    return {"configured": True, "length": len(s), "preview": preview}


def _booru_public(cfg: dict[str, Any]) -> dict[str, Any]:
    import piext_booru as booru

    norm = booru.normalize_booru_config(cfg)
    pub_sites: dict[str, Any] = {}
    for site_id, sc in (norm.get("sites") or {}).items():
        one = dict(sc)
        if "api_key" in one:
            key_info = _mask_secret(str(one.pop("api_key") or ""))
            one["api_key_configured"] = key_info["configured"]
            one["api_key_length"] = key_info["length"]
            one["api_key_preview"] = key_info["preview"]
        pub_sites[site_id] = one
    return {
        "enabled": bool(norm.get("enabled", True)),
        "q_as_r18": bool(norm.get("q_as_r18", True)),
        "path_home": str(norm.get("path_home") or ""),
        "random_score": int(norm.get("random_score", 50)),
        "recovery_order": list(norm.get("recovery_order") or []),
        "sites": pub_sites,
    }


async def h_get_booru_profiles(request: web.Request) -> web.Response:
    import piext_booru as booru

    cfg = read_config()
    return web.json_response({
        "profiles": booru.SITE_PROFILES,
        "implemented": list(booru.IMPLEMENTED_SITES),
        "config": _booru_public(cfg),
    })


async def h_set_booru(request: web.Request) -> web.Response:
    import math
    from urllib.parse import urlparse
    import piext_booru as booru

    try:
        body = await request.json()
    except Exception:  # noqa: BLE001
        return web.json_response({"error": "请求体必须是 JSON"}, status=400)
    if not isinstance(body, dict):
        return web.json_response({"error": "请求体必须是对象"}, status=400)

    cur_cfg = read_config()
    cur = booru.normalize_booru_config(cur_cfg)
    known_sites = list(booru.SITE_PROFILES.keys())

    new_enabled = bool(body.get("enabled", cur.get("enabled", True)))
    new_q_as_r18 = bool(body.get("q_as_r18", cur.get("q_as_r18", True)))

    if "path_home" in body:
        raw_ph = body.get("path_home")
        if raw_ph is None:
            new_path_home = ""
        elif not isinstance(raw_ph, str):
            return web.json_response({"error": "path_home 必须是字符串"}, status=400)
        else:
            ph_str = raw_ph.strip()
            if ph_str:
                if len(ph_str) > 260:
                    return web.json_response(
                        {"error": "外站离线库目录路径过长（最多 260 字符）"},
                        status=400,
                    )
                if any(ord(ch) < 32 for ch in ph_str):
                    return web.json_response(
                        {"error": "外站离线库目录路径不能包含控制字符"},
                        status=400,
                    )
                if any(ch in '*?"<>|' for ch in ph_str):
                    return web.json_response(
                        {"error": "外站离线库目录路径包含非法字符"},
                        status=400,
                    )
                colon_idx = ph_str.find(":")
                if colon_idx != -1 and not (
                    colon_idx == 1 and ph_str[0].isalpha() and ":" not in ph_str[2:]
                ):
                    return web.json_response(
                        {"error": "外站离线库目录路径格式不合法"},
                        status=400,
                    )
                if ".." in re.split(r"[\\/]+", ph_str):
                    return web.json_response(
                        {"error": "外站离线库目录路径不能包含 .. 路径跳转"},
                        status=400,
                    )
            new_path_home = ph_str
    else:
        new_path_home = str(cur.get("path_home") or "").strip()

    if "random_score" in body:
        raw_rs = body.get("random_score")
        if isinstance(raw_rs, bool) or raw_rs is None:
            return web.json_response(
                {"error": "random_score 需为 0~100000 之间的整数"},
                status=400,
            )
        try:
            if isinstance(raw_rs, float):
                if not math.isfinite(raw_rs) or not raw_rs.is_integer():
                    raise ValueError("not integer")
                new_random_score = int(raw_rs)
            elif isinstance(raw_rs, str):
                s_rs = raw_rs.strip()
                if not s_rs:
                    raise ValueError("empty")
                new_random_score = int(s_rs)
            elif isinstance(raw_rs, int):
                new_random_score = raw_rs
            else:
                raise TypeError("bad type")
        except (TypeError, ValueError):
            return web.json_response(
                {"error": "random_score 需为 0~100000 之间的整数"},
                status=400,
            )
        if not (0 <= new_random_score <= 100000):
            return web.json_response(
                {"error": "random_score 需在 0~100000 之间"},
                status=400,
            )
    else:
        new_random_score = max(0, min(100000, int(cur.get("random_score", 50))))

    raw_order = body.get("recovery_order")
    if isinstance(raw_order, list):
        order: list[str] = []
        for s in raw_order:
            k = str(s).strip()
            if k in booru.SITE_PROFILES and k not in order:
                order.append(k)
        for k in known_sites:
            if k not in order:
                order.append(k)
    else:
        order = list(cur.get("recovery_order") or known_sites)

    raw_sites = body.get("sites")
    if raw_sites is not None and not isinstance(raw_sites, dict):
        return web.json_response({"error": "sites 必须是对象"}, status=400)
    raw_sites = raw_sites or {}

    new_sites: dict[str, dict[str, Any]] = {}
    for site_id in known_sites:
        prev = dict((cur.get("sites") or {}).get(site_id) or {})
        prof = booru.SITE_PROFILES.get(site_id) or {}
        auth_fields = set(prof.get("auth_fields") or ())
        patch = raw_sites.get(site_id)
        if not isinstance(patch, dict):
            new_sites[site_id] = prev
            continue

        item = dict(prev)
        if "enabled" in patch:
            item["enabled"] = bool(patch["enabled"])
        if "base_url" in patch:
            u = str(patch.get("base_url") or "").strip().rstrip("/")
            try:
                parsed = urlparse(u)
                _port = parsed.port
            except ValueError:
                return web.json_response(
                    {"error": f"{site_id} 的接口地址格式或端口不合法"},
                    status=400,
                )
            if parsed.scheme not in ("http", "https") or not parsed.hostname:
                return web.json_response(
                    {"error": f"{site_id} 的接口地址须为有效的 http:// 或 https:// URL"},
                    status=400,
                )
            if _port is not None and not (1 <= _port <= 65535):
                return web.json_response(
                    {"error": f"{site_id} 的接口端口要在 1~65535 之间"},
                    status=400,
                )
            item["base_url"] = u
        if "rate_limit" in patch:
            try:
                rl_v = float(patch["rate_limit"])
            except (TypeError, ValueError):
                return web.json_response(
                    {"error": f"{site_id} 的速率上限要是数字"}, status=400
                )
            if not math.isfinite(rl_v):
                return web.json_response(
                    {"error": f"{site_id} 的速率上限不能是 NaN 或无限大"}, status=400
                )
            item["rate_limit"] = round(max(0.1, min(10.0, rl_v)), 2)

        for field_name in ("login", "user_id"):
            if field_name in auth_fields:
                if field_name in patch:
                    item[field_name] = str(patch.get(field_name) or "").strip()
            else:
                item.pop(field_name, None)

        if "api_key" in auth_fields:
            if patch.get("clear_api_key"):
                item["api_key"] = ""
            elif "api_key" in patch:
                k_in = str(patch.get("api_key") or "").strip()
                if k_in:
                    item["api_key"] = k_in
        else:
            item.pop("api_key", None)

        new_sites[site_id] = item

    new_booru: dict[str, Any] = {
        "enabled": new_enabled,
        "q_as_r18": new_q_as_r18,
        "path_home": new_path_home,
        "random_score": new_random_score,
        "recovery_order": order,
        "sites": new_sites,
    }
    if cur.get("tag_csv_paths"):
        new_booru["tag_csv_paths"] = dict(cur["tag_csv_paths"])

    async with DB_LOCK:
        await update_config(lambda c: c.__setitem__("booru", new_booru))

    enabled_names = [s for s, v in new_sites.items() if v.get("enabled")]
    log(
        f"外部图库配置已更新：总开关={'开' if new_enabled else '关'}，"
        f"q_as_r18={'开' if new_q_as_r18 else '关'}，random_score={new_random_score}，"
        f"启用站点={enabled_names}"
    )
    cfg2 = read_config()
    return web.json_response({
        "ok": True,
        "profiles": booru.SITE_PROFILES,
        "implemented": list(booru.IMPLEMENTED_SITES),
        "config": _booru_public(cfg2),
    })


async def h_get_admin(request: web.Request) -> web.Response:
    """读超级管理员列表。"""
    cfg = read_config()
    a = cfg.get("admin") or {}
    return web.json_response({
        "super_admins": [int(x) for x in (a.get("super_admins") or [])],
    })


async def h_set_admin(request: web.Request) -> web.Response:
    """写超级管理员列表。只接受正整数 QQ 号，去重排序。"""
    body = await request.json()
    raw = body.get("super_admins")
    if not isinstance(raw, list):
        return web.json_response({"error": "super_admins 必须是列表"}, status=400)

    admins: list[int] = []
    for v in raw:
        try:
            n = int(str(v).strip())
        except (TypeError, ValueError):
            return web.json_response(
                {"error": f"有非数字项：{v}"}, status=400
            )
        if n <= 0:
            return web.json_response({"error": f"QQ 号不合法：{v}"}, status=400)
        admins.append(n)

    admins = sorted(set(admins))
    def _apply(cfg: dict[str, Any]) -> None:
        cfg.setdefault("admin", {})["super_admins"] = admins

    async with DB_LOCK:
        await update_config(_apply)

    log(f"超管列表已更新：{len(admins)} 人 {admins}")
    return web.json_response({"ok": True, "super_admins": admins})


async def h_get_conn(request: web.Request) -> web.Response:
    """读 QQ 机器人（OneBot v11）的连接方式。"""
    s = read_config().get("sender") or {}
    ws_url = str(s.get("ws_url") or "ws://127.0.0.1:3001/api")
    return web.json_response({
        "ws_url": ws_url,
        "event_url": str(s.get("event_url") or ""),
        "token": str(s.get("token") or ""),
        # 指令服务用的端点：从 /api 去掉，接根路径
        "bot_url": _bot_url(ws_url),
        "enabled": bool(s.get("enabled", False)),
    })


def _bot_url(ws_url: str) -> str:
    u = (ws_url or "").rstrip("/")
    if u.endswith("/api"):
        u = u[: -len("/api")]
    return u + "/" if u else ""


async def h_set_conn(request: web.Request) -> web.Response:
    """改连接方式。只校验协议头，端口/路径随便填。"""
    body = await request.json()
    s = read_config().get("sender") or {}

    ws_url = str(body.get("ws_url") if body.get("ws_url") is not None
                 else s.get("ws_url") or "").strip()
    event_url = str(body.get("event_url") if body.get("event_url") is not None
                    else s.get("event_url") or "").strip()
    token = str(body.get("token") if body.get("token") is not None
                else s.get("token") or "").strip()

    if not ws_url:
        return web.json_response({"error": "WS 地址不能为空"}, status=400)
    for label, u in (("WS 地址", ws_url), ("事件地址", event_url)):
        if not u:
            continue
        if not (u.startswith("ws://") or u.startswith("wss://")):
            return web.json_response(
                {"error": f"{label} 要以 ws:// 或 wss:// 开头"}, status=400
            )
        if len(u) > 300:
            return web.json_response({"error": f"{label} 太长了"}, status=400)

    def _apply(cfg: dict[str, Any]) -> None:
        sender = cfg.setdefault("sender", {})
        sender["ws_url"] = ws_url
        sender["event_url"] = event_url
        sender["token"] = token

    async with DB_LOCK:
        await update_config(_apply)

    log(f"连接设置已更新：{ws_url}" + ("（带 token）" if token else ""))
    return web.json_response({
        "ok": True,
        "ws_url": ws_url,
        "event_url": event_url,
        "token": token,
        "bot_url": _bot_url(ws_url),
    })


async def _onebot_call(url: str, token: str, action: str,
                       timeout: float = 8.0) -> tuple[bool, Any]:
    """连上 OneBot 调一次 action。回 (ok, data) 或 (False, 错误文案)。"""
    import aiohttp

    headers = {"Authorization": f"Bearer {token}"} if token else {}
    t0 = time.perf_counter()
    try:
        async with aiohttp.ClientSession() as session:
            async with session.ws_connect(
                url, headers=headers, timeout=aiohttp.ClientTimeout(total=timeout),
                heartbeat=None,
            ) as ws:
                await ws.send_json({"action": action, "params": {}, "echo": "probe"})
                loop = asyncio.get_running_loop()
                deadline = loop.time() + timeout
                while True:
                    left = deadline - loop.time()
                    if left <= 0:
                        return False, f"连上了，但 {timeout:.0f} 秒内没回话"
                    msg = await ws.receive(timeout=left)
                    if msg.type in (aiohttp.WSMsgType.CLOSED, aiohttp.WSMsgType.CLOSE):
                        return False, "对面把连接关了"
                    if msg.type != aiohttp.WSMsgType.TEXT:
                        continue
                    try:
                        data = json.loads(msg.data)
                    except json.JSONDecodeError:
                        continue
                    # 事件帧（没有 echo）跳过，等我们的回执
                    if data.get("echo") != "probe":
                        continue
                    if data.get("status") != "ok":
                        return False, (data.get("wording") or data.get("message")
                                       or "对面返回失败")
                    return True, data.get("data")
    except aiohttp.ClientConnectorError as e:
        return False, f"{e.host}:{e.port} 端口没开，或被拒绝连接"
    except aiohttp.WSServerHandshakeError as e:
        hint = "（可能需要 token）" if e.status in (401, 403) else ""
        return False, f"握手失败 HTTP {e.status}{hint}"
    except asyncio.TimeoutError:
        return False, f"连接超时（{timeout:.0f} 秒）"
    except Exception as e:  # noqa: BLE001
        return False, f"{type(e).__name__}: {e}"


async def _onebot_probe(url: str, token: str, timeout: float = 8.0) -> dict[str, Any]:
    """连上去问一次 get_login_info，看对面是不是活的 OneBot。"""
    ok, data = await _onebot_call(url, token, "get_login_info", timeout)
    if not ok:
        return {"ok": False, "error": str(data)}
    d = data or {}
    return {
        "ok": True,
        "nickname": d.get("nickname") or "",
        "user_id": d.get("user_id") or 0,
    }


async def h_get_qq_groups(request: web.Request) -> web.Response:
    """群列表：现场问 OneBot 的 get_group_list；桥不在线回落上次成功的缓存。

    缓存存在 config 的 sender.group_list_cache（groups + at），
    每次现场拉取成功都会更新——离线时页面拿 stale=true 的缓存列表照常可选。
    """
    s = read_config().get("sender") or {}
    url = str(s.get("ws_url") or "").strip()
    token = str(s.get("token") or "").strip()
    cache = s.get("group_list_cache") or {}
    if not url:
        return web.json_response({
            "ok": False, "stale": False, "groups": [], "at": cache.get("at") or 0,
            "error": "还没填 WS 地址（连接设置页）",
        })
    ok, data = await _onebot_call(url, token, "get_group_list", timeout=10.0)
    if ok:
        groups = [[int(g.get("group_id") or 0), str(g.get("group_name") or "")]
                  for g in (data or []) if g.get("group_id")]

        def _keep(c: dict[str, Any]) -> None:
            c.setdefault("sender", {})["group_list_cache"] = {
                "groups": groups, "at": int(time.time()),
            }

        async with DB_LOCK:
            await update_config(_keep)
        return web.json_response({
            "ok": True, "stale": False, "groups": groups, "at": int(time.time()),
        })
    return web.json_response({
        "ok": False, "stale": True, "error": str(data),
        "groups": cache.get("groups") or [], "at": cache.get("at") or 0,
    })


async def h_test_conn(request: web.Request) -> web.Response:
    """测连通。可以带 ws_url / token 覆盖，方便「先测再保存」。"""
    body = {}
    try:
        body = await request.json()
    except Exception:  # noqa: BLE001
        pass
    s = read_config().get("sender") or {}
    url = str(body.get("ws_url") or s.get("ws_url") or "").strip()
    token = str(body.get("token") if body.get("token") is not None
                else s.get("token") or "").strip()
    if not url:
        return web.json_response({"ok": False, "error": "还没填 WS 地址"}, status=400)

    result = await _onebot_probe(url, token)
    if result.get("ok"):
        log(f"连接测试成功：{url} → {result.get('nickname')}（{result.get('user_id')}）")
    else:
        log(f"连接测试失败：{url} → {result.get('error')}")
    return web.json_response(result)


async def h_get_commands(request: web.Request) -> web.Response:
    """读指令配置：前缀 + 每个功能的触发词 / 适用范围 / 开关。"""
    import piext_cmdcfg as cc

    cfg = read_config()
    cur = cc.load(cfg)
    items = []
    for d in cc.COMMAND_DEFS:
        spec = cur["items"].get(d["id"]) or {}
        items.append({
            "id": d["id"],
            "group": d["group"],
            "label": d["label"],
            "desc": d["desc"],
            "usage": d["usage"],
            "sensitive": bool(d.get("sensitive")),
            "hidden": bool(d.get("hidden")),
            "fixed_scope": d.get("fixed_scope") or "",
            "default_keywords": list(d["keywords"]),
            "keywords": spec.get("keywords") or [],
            "scope": spec.get("scope", "admin"),
            "enabled": bool(spec.get("enabled", True)),
        })
    return web.json_response({
        "prefixes": cur["prefixes"],
        "items": items,
        "max_prefixes": cc.MAX_PREFIXES,
        "max_prefix_len": cc.MAX_PREFIX_LEN,
        "max_keywords": cc.MAX_KEYWORDS_PER_CMD,
        "help_preview": cc.help_text(cur, True),
    })


async def h_set_commands(request: web.Request) -> web.Response:
    """保存指令配置。触发词冲突、前缀非法都在这里挡掉。"""
    import piext_cmdcfg as cc

    body = await request.json()
    clean, err = cc.validate(body)
    if err:
        return web.json_response({"error": err}, status=400)

    async with DB_LOCK:
        await update_config(lambda c: c.__setitem__("commands", clean))

    log(f"指令配置已更新：前缀 {' '.join(clean['prefixes'])}")
    cur = cc.load(read_config())
    return web.json_response({
        "ok": True,
        "prefixes": cur["prefixes"],
        "help_preview": cc.help_text(cur, True),
    })


async def h_get_templates(request: web.Request) -> web.Response:
    """消息模板 + 占位符清单，供前端渲染编辑页。"""
    import piext_templates as tpl

    cfg = read_config()
    return web.json_response({
        "templates": tpl.load_templates(cfg),
        "toggle": tpl.toggle_map(cfg),
        "setu_hint_enabled": tpl.hint_enabled(cfg),
        "tags_limit": tpl.tags_limit(cfg),
        "tags_limit_max": tpl.MAX_TAGS_LIMIT,
        "meta": tpl.TEMPLATE_META,
        "placeholders": [{"token": t, "label": d} for t, d in tpl.PLACEHOLDERS],
        "sauce_placeholders": [
            {"token": t, "label": d} for t, d in tpl.SAUCE_PLACEHOLDERS],
        "booru_placeholders": [
            {"token": t, "label": d} for t, d in tpl.BOORU_PLACEHOLDERS],
    })


async def h_set_templates(request: web.Request) -> web.Response:
    """保存模板。空模板是合法的（表示这一类不发文字）。"""
    import piext_templates as tpl

    body = await request.json()
    known = set(tpl.DEFAULT_TEMPLATES)
    clean: dict[str, Any] = {}
    toggle_in: dict[str, bool] = {}
    for k, v in body.items():
        if k == "toggle":
            if not isinstance(v, dict):
                return web.json_response({"error": "toggle 要是对象"}, status=400)
            for tk, tv in v.items():
                if tk in known:
                    toggle_in[tk] = bool(tv)
            continue
        if k == "setu_hint_enabled":
            clean[k] = bool(v)
            continue
        if k == "tags_limit":
            try:
                n = int(v)
            except (TypeError, ValueError):
                return web.json_response({"error": "标签条数要是整数"}, status=400)
            if n < 0 or n > tpl.MAX_TAGS_LIMIT:
                return web.json_response(
                    {"error": f"标签条数要在 0~{tpl.MAX_TAGS_LIMIT} 之间（0 = 全部显示）"},
                    status=400,
                )
            clean[k] = n
            continue
        if k not in known:
            continue
        if not isinstance(v, str):
            return web.json_response({"error": f"{k} 要是文本"}, status=400)
        if len(v) > 2000:
            return web.json_response({"error": f"{k} 太长了（上限 2000 字）"}, status=400)
        # 换行统一成 \n，Windows 复制粘贴进来的 \r\n 会多出空行
        clean[k] = v.replace("\r\n", "\n").replace("\r", "\n")

    if not clean and not toggle_in:
        return web.json_response({"error": "没有可保存的字段"}, status=400)

    def _apply(c: dict[str, Any]) -> None:
        node = c.setdefault("templates", {})
        node.update(clean)
        if toggle_in:
            cur = dict(node.get("toggle") or {})
            cur.update(toggle_in)
            node["toggle"] = cur

    async with DB_LOCK:
        await update_config(_apply)

    log(f"消息模板已更新：{', '.join(list(clean) + list(toggle_in))}")
    cfg2 = read_config()
    return web.json_response({
        "ok": True,
        "templates": tpl.load_templates(cfg2),
        "toggle": tpl.toggle_map(cfg2),
        "setu_hint_enabled": tpl.hint_enabled(cfg2),
        "tags_limit": tpl.tags_limit(cfg2),
    })


def _load_tag_rules() -> tuple[list[dict[str, Any]], list[dict[str, Any]]]:
    """读屏蔽标签和标签糖。"""
    with pw.db_connect() as conn:
        conn.row_factory = sqlite3.Row
        bans = [dict(r) for r in conn.execute(
            "SELECT id,tag,created_at FROM ban_tag ORDER BY tag"
        )]
        sugars = [dict(r) for r in conn.execute(
            "SELECT id,keyword,bind_tags,created_at FROM sugar_tag ORDER BY keyword"
        )]
    return bans, sugars


async def h_get_bantags(request: web.Request) -> web.Response:
    """读屏蔽标签 / 标签糖。"""
    bans, sugars = await asyncio.to_thread(_load_tag_rules)
    return web.json_response({"ban_tags": bans, "sugar_tags": sugars})


async def h_set_bantags(request: web.Request) -> web.Response:
    """增删屏蔽标签 / 标签糖。

    action:
      add_ban   tag（可逗号分隔多个）
      del_ban   id
      add_sugar keyword + tags（可逗号分隔）
      del_sugar id
    """
    body = await request.json()
    act = str(body.get("action") or "").strip()
    now = int(time.time())

    def _split(raw: Any) -> list[str]:
        if isinstance(raw, list):
            items = [str(x) for x in raw]
        else:
            items = re.split(r"[,，、\s]+", str(raw or ""))
        out: list[str] = []
        for s in items:
            s = s.strip()
            if s and s not in out:
                out.append(s)
        return out

    async with DB_LOCK:
        def _run() -> str | None:
            with pw.db_connect() as conn:
                if act == "add_ban":
                    tags = _split(body.get("tag"))
                    if not tags:
                        return "标签不能为空"
                    for t in tags:
                        if len(t) > 60:
                            return f"标签太长：{t[:20]}…"
                        conn.execute(
                            "INSERT INTO ban_tag(tag,created_at) VALUES(?,?) "
                            "ON CONFLICT(tag) DO NOTHING", (t, now)
                        )
                    conn.commit()
                    log(f"屏蔽标签已新增：{tags}")
                    return None

                if act == "del_ban":
                    conn.execute("DELETE FROM ban_tag WHERE id=?",
                                 (int(body.get("id") or 0),))
                    conn.commit()
                    log(f"屏蔽标签已删除：#%s" % body.get("id"))
                    return None

                if act == "add_sugar":
                    keyword = str(body.get("keyword") or "").strip()
                    tags = _split(body.get("tags"))
                    if not keyword:
                        return "关键词不能为空"
                    if not tags:
                        return "要绑定至少一个真实标签"
                    if len(keyword) > 60:
                        return "关键词太长"
                    conn.execute(
                        "INSERT INTO sugar_tag(keyword,bind_tags,created_at) "
                        "VALUES(?,?,?) ON CONFLICT(keyword) DO UPDATE "
                        "SET bind_tags=excluded.bind_tags",
                        (keyword, ", ".join(tags), now),
                    )
                    conn.commit()
                    log(f"标签糖已绑定：{keyword} → {', '.join(tags)}")
                    return None

                if act == "del_sugar":
                    conn.execute("DELETE FROM sugar_tag WHERE id=?",
                                 (int(body.get("id") or 0),))
                    conn.commit()
                    log(f"标签糖已解绑：#%s" % body.get("id"))
                    return None

                return "action 只能是 add_ban / del_ban / add_sugar / del_sugar"

        err = await asyncio.to_thread(_run)

    if err:
        return web.json_response({"error": err}, status=400)
    bans, sugars = await asyncio.to_thread(_load_tag_rules)
    return web.json_response({"ok": True, "ban_tags": bans, "sugar_tags": sugars})


def _task_size(body: dict[str, Any], cfg: dict[str, Any]) -> str:
    size = str(body.get("size") or (cfg.get("download") or {}).get("size") or "original")
    return size if size in ("original", "regular", "small") else "original"


async def h_download_start(request: web.Request) -> web.Response:
    """发起下载任务：kind=pid 或 user。任务后台跑，立刻返回 task id。"""
    import piext_download as dl

    body = await request.json()
    kind = str(body.get("kind") or "")
    cfg = read_config()

    if kind == "pid":
        raw = str(body.get("pid") or "").strip()
        if not raw.isdigit():
            return web.json_response({"error": "作品 ID 必须是数字"}, status=400)
        pid = int(raw)
        # 别让同一个 pid 重复排队
        for t in dl.TASKS.running():
            if t.kind == "pid" and t.target == str(pid):
                return web.json_response(
                    {"error": f"这个作品已经在下载中（任务 #{t.id}）"}, status=409
                )
        task = dl.TASKS.create("pid", str(pid))
        task.size = _task_size(body, cfg)
        asyncio.create_task(dl.run_pid_task(task, pid, cfg))
        log(f"下载任务 #{task.id}：作品 {pid}")
        return web.json_response({"ok": True, "task": task.to_dict()})

    if kind == "user":
        raw = str(body.get("uid") or "").strip()
        if not raw.isdigit():
            return web.json_response({"error": "画师 ID 必须是数字"}, status=400)
        uid = int(raw)
        # 留空 / 0 = 全部。以前写死 10 再夹到 500，想下全部做不到。
        lim_raw = str(body.get("limit") if body.get("limit") is not None else "").strip()
        if lim_raw in ("", "0"):
            limit = 0
        else:
            try:
                limit = int(float(lim_raw))
            except (TypeError, ValueError):
                return web.json_response({"error": "作品数要填数字，或者留空"}, status=400)
            if limit < 0:
                limit = 0
        for t in dl.TASKS.running():
            if t.kind == "user" and t.target == str(uid):
                return web.json_response(
                    {"error": f"这个画师已经在下载中（任务 #{t.id}）"}, status=409
                )
        task = dl.TASKS.create("user", str(uid))
        task.size = _task_size(body, cfg)
        asyncio.create_task(dl.run_user_task(task, uid, limit, cfg))
        log(f"下载任务 #{task.id}：画师 {uid} " + ("全部作品" if limit <= 0 else f"最近 {limit} 个"))
        return web.json_response({"ok": True, "task": task.to_dict()})

    return web.json_response({"error": "kind 只能是 pid 或 user"}, status=400)


async def h_download_tasks(request: web.Request) -> web.Response:
    """下载任务列表 + 保存路径，供前端轮询。"""
    import piext_download as dl

    root = _dl_root()
    items = [t.to_dict() for t in dl.TASKS.all()[:30]]
    return web.json_response({
        "items": items,
        "save_path": str(root),
        "path_exists": root.is_dir(),
        "running": len(dl.TASKS.running()),
    })


async def h_download_task_pause(request: web.Request) -> web.Response:
    """暂停或继续指定下载任务。"""
    import piext_download as dl

    tid_raw = str(request.match_info.get("id") or "").strip()
    if not tid_raw.isdigit():
        return web.json_response({"error": "任务 ID 要是数字"}, status=400)
    task = dl.TASKS.get(int(tid_raw))
    if task is None:
        return web.json_response({"error": "找不到这个下载任务"}, status=404)
    if task.status in ("done", "error", "cancelled") or task.cancel_requested:
        return web.json_response({"error": "任务已结束或正在取消，无法暂停/继续"}, status=409)

    body: dict[str, Any] = {}
    try:
        raw = await request.json()
        if isinstance(raw, dict):
            body = raw
    except Exception:  # noqa: BLE001
        pass

    if "paused" in body:
        want = bool(body["paused"])
    elif str(body.get("action") or "") == "pause":
        want = True
    elif str(body.get("action") or "") == "resume":
        want = False
    else:
        want = not (task.paused or task.status == "paused")

    dl.TASKS.set_paused(task.id, want)
    log(f"下载任务 #{task.id}：{'已暂停' if want else '已继续'}")
    return web.json_response({"ok": True, "task": task.to_dict()})


async def h_download_task_cancel(request: web.Request) -> web.Response:
    """温和取消指定下载任务：等当前图片下载完成后停止后续下载。"""
    import piext_download as dl

    tid_raw = str(request.match_info.get("id") or "").strip()
    if not tid_raw.isdigit():
        return web.json_response({"error": "任务 ID 要是数字"}, status=400)
    task = dl.TASKS.get(int(tid_raw))
    if task is None:
        return web.json_response({"error": "找不到这个下载任务"}, status=404)
    if task.status in ("done", "error", "cancelled"):
        return web.json_response({"error": "任务已结束，无法取消"}, status=409)

    dl.TASKS.request_cancel(task.id)
    log(f"下载任务 #{task.id}：已请求取消（当前图片下完后停止）")
    return web.json_response({"ok": True, "task": task.to_dict()})


async def h_download_tasks_clear(request: web.Request) -> web.Response:
    """清除已完成（done / error）的下载历史，保留正在运行或暂停的任务。"""
    import piext_download as dl

    removed = dl.TASKS.clear_finished()
    log(f"清理已完成下载任务：{removed} 条")
    return web.json_response({
        "ok": True,
        "removed": removed,
        "items": [t.to_dict() for t in dl.TASKS.all()[:30]],
        "running": len(dl.TASKS.running()),
    })


async def h_get_download_path(request: web.Request) -> web.Response:
    """当前下载保存目录。"""
    root = _dl_root()
    return web.json_response({
        "path": str(root),
        "exists": root.is_dir(),
    })


# --------------------------------------------------------------------------
# 选目录：给前端弹窗列目录用
# --------------------------------------------------------------------------
def _win_drives() -> list[dict[str, str]]:
    """Windows 上枚举存在的盘符。"""
    out: list[dict[str, str]] = []
    for letter in "CDEFGHIJKLMNOPQRSTUVWXYZAB":
        root = f"{letter}:\\"
        if os.path.isdir(root):
            out.append({"name": f"{letter}:", "path": root})
    return out


def _shortcuts() -> list[dict[str, str]]:
    """常用位置，省得一层层点进去。"""
    home = Path.home()
    raw = [
        ("主目录", home),
        ("桌面", home / "Desktop"),
        ("下载", home / "Downloads"),
        ("文档", home / "Documents"),
        ("图片", home / "Pictures"),
    ]
    return [
        {"name": name, "path": str(p)}
        for name, p in raw if p.is_dir()
    ]


def _list_dirs(path: Path) -> list[dict[str, str]]:
    """列一个目录下的子目录。没权限的跳过，不报错。"""
    skip = {"$recycle.bin", "system volume information", "config.msi"}
    items: list[dict[str, str]] = []
    try:
        with os.scandir(path) as it:
            for entry in it:
                if entry.name.lower() in skip:
                    continue
                try:
                    if not entry.is_dir(follow_symlinks=False):
                        continue
                except OSError:
                    continue
                items.append({"name": entry.name, "path": os.path.join(str(path), entry.name)})
    except (PermissionError, OSError):
        return []
    items.sort(key=lambda d: d["name"].lower())
    return items[:2000]      # 超大目录别一次全吐给前端


async def h_fs_list(request: web.Request) -> web.Response:
    """列目录：path 为空时给盘符 + 常用位置。"""
    raw = (request.query.get("path") or "").strip()

    if not raw:
        return web.json_response({
            "path": "",
            "parent": None,
            "dirs": [],
            "drives": _win_drives(),
            "shortcuts": _shortcuts(),
        })

    expanded = os.path.expandvars(os.path.expanduser(raw))
    p = Path(expanded)
    if not p.is_absolute():
        return web.json_response({"error": "要绝对路径"}, status=400)

    def _walk():
        if not p.is_dir():
            return None
        # 盘符根目录没有「上一级」
        parent = None if p.parent == p else str(p.parent)
        return {
            "path": os.path.normpath(str(p)),
            "parent": parent,
            "dirs": _list_dirs(p),
            "drives": _win_drives(),
            "shortcuts": _shortcuts(),
        }

    data = await asyncio.to_thread(_walk)
    if data is None:
        return web.json_response({"error": f"目录不存在或打不开：{raw}"}, status=404)
    return web.json_response(data)


# 系统选择框同一时间只该有一个，否则用户会看到好几个叠着
_PICK_LOCK = asyncio.Lock()


async def h_fs_pickdir(request: web.Request) -> web.Response:
    """弹 Windows 系统的「选择文件夹」对话框，等用户选完再返回路径。

    服务跑在本机，直接起原生对话框比在网页里自己做目录树顺手。
    tkinter 的 askdirectory 在 Windows 上就是资源管理器那个框。
    请求会一直挂着直到用户选定或取消 —— 前端那边别设短超时。
    """
    if not access.is_loopback_ip(request.remote):
        return web.json_response(
            {"error": "系统选目录窗口仅支持在宿主机本机使用，请使用网页内目录浏览或直接粘贴路径"},
            status=403,
        )
    body = {}
    try:
        body = await request.json()
    except Exception:  # noqa: BLE001
        pass
    initial = str(body.get("initial") or "").strip()

    if _PICK_LOCK.locked():
        return web.json_response({"error": "已经有一个选择窗口开着了"}, status=409)

    try:
        async with _PICK_LOCK:
            path, err = await asyncio.wait_for(
                asyncio.to_thread(_pick_dir_blocking, initial), timeout=300
            )
    except asyncio.TimeoutError:
        return web.json_response(
            {"error": "等了 5 分钟没选，窗口可能被挡住了，再点一次试试"}, status=408
        )

    if err:
        return web.json_response({"error": err}, status=400)
    if not path:
        return web.json_response({"ok": True, "cancelled": True, "path": None})
    log(f"选目录对话框返回：{path}")
    return web.json_response({"ok": True, "cancelled": False, "path": path})


def _pick_dir_blocking(initial: str) -> tuple[str | None, str | None]:
    """开系统对话框选目录。返回 (路径, 错误原因)。阻塞式，得丢线程里跑。"""
    try:
        import tkinter as tk
        from tkinter import filedialog
    except Exception as e:  # noqa: BLE001
        return None, f"这台机器用不了系统对话框（{type(e).__name__}），换成网页里浏览"

    try:
        root = tk.Tk()
    except Exception as e:  # noqa: BLE001
        return None, f"打不开窗口（{type(e).__name__}），换成网页里浏览"

    try:
        root.withdraw()
        # 不置顶的话，对话框容易藏在浏览器窗口后面，看着像没反应
        try:
            root.attributes("-topmost", True)
            root.lift()
            root.focus_force()
        except Exception:  # noqa: BLE001
            pass
        root.update_idletasks()

        kwargs: dict[str, Any] = {"title": "选择下载保存目录", "mustexist": False}
        if initial:
            seed = Path(os.path.expandvars(os.path.expanduser(initial)))
            if seed.is_dir():
                kwargs["initialdir"] = str(seed)
        picked = filedialog.askdirectory(parent=root, **kwargs)
        return (str(picked) if picked else None), None
    finally:
        try:
            root.destroy()
        except Exception:  # noqa: BLE001
            pass


async def h_fs_mkdir(request: web.Request) -> web.Response:
    """在指定目录下新建文件夹（选目录时经常要即建即选）。"""
    body = await request.json()
    base = str(body.get("path") or "").strip()
    name = str(body.get("name") or "").strip()
    if not base or not name:
        return web.json_response({"error": "目录和名称都要填"}, status=400)
    if re.search(r'[\\/:*?"<>|]', name) or name in (".", ".."):
        return web.json_response({"error": "名称里不能有 \\ / : * ? \" < > |"}, status=400)

    target = Path(os.path.expandvars(os.path.expanduser(base))) / name

    def _mk() -> str | None:
        try:
            target.mkdir(parents=True, exist_ok=True)
            return None
        except OSError as e:
            return f"建不了：{e.strerror or e}"

    err = await asyncio.to_thread(_mk)
    if err:
        return web.json_response({"error": err}, status=400)
    return web.json_response({"ok": True, "path": str(target)})


async def h_set_download_path(request: web.Request) -> web.Response:
    """改下载保存目录。不做目录白名单，只要求是个绝对路径。

    相对路径会落到服务进程的工作目录里，很容易下到不知道哪儿去，所以要求写全。
    """
    body = await request.json()
    raw = str(body.get("path") or "").strip().strip('"').strip("'")
    if not raw:
        return web.json_response({"error": "路径不能为空"}, status=400)
    if len(raw) > 260:
        return web.json_response({"error": "路径太长了"}, status=400)

    # 展开 %USERPROFILE%、~ 这类写法，省得用户自己算
    expanded = os.path.expandvars(os.path.expanduser(raw))
    p = Path(expanded)
    if not p.is_absolute():
        return web.json_response(
            {"error": "要写完整路径，比如 D:\\PixivArchive"}, status=400
        )
    try:
        norm = os.path.normpath(expanded)
    except (OSError, ValueError):
        norm = expanded

    old_box: list[Any] = [None]

    def _apply(cfg: dict[str, Any]) -> None:
        old_box[0] = cfg.get("pathHome")
        cfg["pathHome"] = norm

    async with DB_LOCK:
        await update_config(_apply)
    old = old_box[0]

    root = Path(norm)
    exists = root.is_dir()
    log(f"下载保存目录：{old} → {norm}" + ("" if exists else "（目录还不存在）"))
    return web.json_response({
        "ok": True,
        "path": norm,
        "exists": exists,
    })


# --------------------------------------------------------------------------
# 下载器：图片预览
# --------------------------------------------------------------------------
PREVIEW_EXT = {".jpg", ".jpeg", ".png", ".gif", ".webp", ".bmp"}
PREVIEW_MIME = {
    ".jpg": "image/jpeg", ".jpeg": "image/jpeg", ".png": "image/png",
    ".gif": "image/gif", ".webp": "image/webp", ".bmp": "image/bmp",
}
# 起外命令时别弹黑框（explorer / ffmpeg 都一样）
CREATE_NO_WINDOW = 0x08000000 if os.name == "nt" else 0


def _dl_root() -> Path:
    """下载保存目录。

    不在这里 resolve()：Windows 上 resolve 会把路径大小写改成磁盘上的规范形式，
    页面显示出来就和用户填的不一样了。需要真路径的地方（越权校验）自己 resolve。
    """
    return Path((read_config().get("pathHome")) or (BASE_DIR / "download"))


def _safe_under(root: Path, raw: str) -> Path | None:
    """把前端给的路径收敛回下载目录里，防止 ../ 读到别处。"""
    try:
        base = root.resolve()
        p = Path(raw).resolve()
    except (OSError, ValueError):
        return None
    if p != base and base not in p.parents:
        return None
    return p


def _download_cfg() -> dict[str, Any]:
    """下载器相关开关。缺省：预览开、任务缩略图预览关、打开文件夹仅本机。"""
    d = read_config().get("download") or {}
    return {
        "preview": bool(d.get("preview", True)),
        "task_thumbs": bool(d.get("task_thumbs", False)),
        "open_local_only": bool(d.get("open_local_only", True)),
        "size": str(d.get("size") or "original") if d.get("size") in ("original", "regular", "small") else "original",
    }


async def h_get_download_settings(request: web.Request) -> web.Response:
    return web.json_response(_download_cfg())


async def h_set_download_settings(request: web.Request) -> web.Response:
    body = await request.json()
    clean = {k: bool(body[k]) for k in ("preview", "open_local_only", "task_thumbs") if k in body}
    if "size" in body:
        if body["size"] not in ("original", "regular", "small"):
            return web.json_response({"error": "size 只能是 original/regular/small"}, status=400)
        clean["size"] = body["size"]
    if not clean:
        return web.json_response({"error": "没有可保存的字段"}, status=400)

    async with DB_LOCK:
        await update_config(lambda c: c.setdefault("download", {}).update(clean))

    log("下载器设置已更新：" + "、".join(f"{k}={v}" for k, v in clean.items()))
    return web.json_response({"ok": True, **_download_cfg()})


async def h_open_download_folder(request: web.Request) -> web.Response:
    """在宿主机上打开下载目录（只允许 pathHome 子树）。"""
    import piext_download as dl

    body = await request.json()
    kind = str(body.get("kind") or "")

    if _download_cfg()["open_local_only"]:
        if not access.is_loopback_ip(request.remote):
            return web.json_response({"error": "仅本机可以打开文件夹"}, status=403)

    root = _dl_root()
    if kind == "root":
        target = root
    elif kind == "artist":
        folder_raw = str(body.get("folder") or "").strip()
        uid_raw = str(body.get("uid") or "").strip()
        if folder_raw and "/" not in folder_raw and "\\" not in folder_raw and folder_raw not in (".", ".."):
            target = root / folder_raw
        elif uid_raw.isdigit():
            target = root / uid_raw
        else:  # 兼容旧前端：按画师名找目录
            name = dl.artist_dirname(str(body.get("artist") or ""))
            target = root / name
    elif kind == "task":
        try:
            tid = int(body.get("task_id") or 0)
        except (TypeError, ValueError):
            return web.json_response({"error": "task_id 要是数字"}, status=400)
        task = dl.TASKS.get(tid)
        if task is None:
            return web.json_response({"error": "没有这个任务"}, status=404)
        paths = [Path(p) for p in (task.paths or [])]
        if not paths:
            return web.json_response({"error": "这个任务没有已下载的文件"}, status=404)
        target = paths[0].parent
    elif kind == "work":
        try:
            pid = int(body.get("pid") or 0)
        except (TypeError, ValueError):
            return web.json_response({"error": "pid 要是数字"}, status=400)
        data = await asyncio.to_thread(lib.work, pid)
        if not data:
            return web.json_response({"error": "库里没有这个作品"}, status=404)
        imgs = [i for i in (data.get("images") or []) if not i.get("missing")]
        if imgs:
            target = (root / imgs[0]["file"]).parent
        else:
            target = root / str((data.get("work") or {}).get("folder") or "")
    elif kind == "trash":
        target = root / ".trash"
        target.mkdir(parents=True, exist_ok=True)
    else:
        return web.json_response({"error": "kind 只能是 root / artist / task / work / trash"}, status=400)

    safe = _safe_under(root, str(target))
    if safe is None:
        return web.json_response({"error": "路径不在下载目录里"}, status=400)
    if not safe.is_dir():
        return web.json_response({"error": "目录还不存在（还没下过？）"}, status=404)

    try:
        await asyncio.to_thread(
            subprocess.run, ["explorer.exe", str(safe)],
            creationflags=CREATE_NO_WINDOW, timeout=10,
        )
    except Exception as e:  # noqa: BLE001
        return web.json_response(
            {"error": f"打不开资源管理器：{type(e).__name__}"}, status=502
        )
    log(f"打开文件夹：{safe}")
    return web.json_response({"ok": True, "path": str(safe)})


async def h_download_file(request: web.Request) -> web.Response:
    """读已下载到本地的图片给页面预览。只允许读下载目录下的图片文件。"""
    raw = request.query.get("path") or ""
    p = _safe_under(_dl_root(), raw)
    if p is None or not p.is_file():
        return web.json_response({"error": "文件不在下载目录里，或已经没了"}, status=404)
    if p.suffix.lower() not in PREVIEW_EXT:
        return web.json_response({"error": "只给预览图片文件"}, status=403)
    return web.FileResponse(p, headers={
        "Content-Type": PREVIEW_MIME.get(p.suffix.lower(), "application/octet-stream"),
        "Cache-Control": "private, max-age=3600",
    })


async def h_download_peek(request: web.Request) -> web.Response:
    """按 pid 看作品——只取信息和小图，不下载、不落盘。

    下载前先看一眼要下的是什么，免得填错 ID 白等一轮。
    """
    raw = (request.query.get("pid") or "").strip()
    if not raw.isdigit():
        return web.json_response({"error": "作品 ID 必须是数字"}, status=400)
    pid = int(raw)
    cfg = read_config()

    try:
        async with pw.PixivClient(cfg) as client:
            detail = await client.work_detail(pid, purpose="meta")
    except Exception as e:  # noqa: BLE001
        return web.json_response({"error": f"取作品信息失败：{type(e).__name__}"}, status=502)
    if not detail:
        return web.json_response({"error": "取不到这个作品（ID 不对，或 cookie 失效）"}, status=404)

    urls = detail.get("urls") or {}
    original = urls.get("original") or ""
    page_count = min(int(detail.get("pageCount") or 1), 12)
    is_ugoira = int(detail.get("illustType") or 0) == 2
    preview_on = _download_cfg()["preview"]
    thumbs = []
    if not preview_on:
        pass
    elif original and not is_ugoira:
        for i in range(page_count):
            thumbs.append({
                "name": re.sub(r"_p\d+(\.\w+)$", f"_p{i}\\1", original).rsplit("/", 1)[-1],
                "src": f"/api/download/peekimg?pid={pid}&p={i}&size=small",
            })
    elif is_ugoira:
        thumbs.append({
            "name": f"{pid}.gif",
            "src": f"/api/download/peekimg?pid={pid}&p=0&size=small",
        })

    # 详情接口的 tags 是 {tags:[...]} 结构；搜索接口才是裸数组
    raw_tags = detail.get("tags")
    if isinstance(raw_tags, dict):
        raw_tags = raw_tags.get("tags")
    tag_list = pw.normalize_tags(raw_tags)

    return web.json_response({
        "pid": pid,
        "title": detail.get("title") or "",
        "user_id": int(detail.get("userId") or 0),
        "user_name": detail.get("userName") or "",
        "page_count": int(detail.get("pageCount") or 1),
        "illust_type": int(detail.get("illustType") or 0),
        "is_ugoira": is_ugoira,
        "bookmark_count": int(detail.get("bookmarkCount") or 0),
        "view_count": int(detail.get("viewCount") or 0),
        "tags": tag_list,
        "url": f"https://www.pixiv.net/artworks/{pid}",
        "preview": preview_on,
        "thumbs": thumbs,
    })


# 画师预览用的小图地址：userpeek 塞进来，peekimg 优先命中，避免 N 次详情请求
_PREVIEW_URLS: dict[int, tuple[str, float]] = {}
_PREVIEW_TTL = 600.0
_PREVIEW_MAX = 2000


def _preview_put(pid: int, url: str) -> None:
    import time as _t

    if not url:
        return
    _PREVIEW_URLS[pid] = (url, _t.time())
    if len(_PREVIEW_URLS) > _PREVIEW_MAX:
        for k in sorted(_PREVIEW_URLS, key=lambda x: _PREVIEW_URLS[x][1])[:500]:
            _PREVIEW_URLS.pop(k, None)


def _preview_get(pid: int) -> str | None:
    import time as _t

    hit = _PREVIEW_URLS.get(pid)
    if not hit:
        return None
    url, ts = hit
    if _t.time() - ts > _PREVIEW_TTL:
        _PREVIEW_URLS.pop(pid, None)
        return None
    return url


async def h_download_userpeek(request: web.Request) -> web.Response:
    """画师预览：取最近 N 个作品的头像/标题/页数，小图地址塞 LRU 供 peekimg 命中。"""
    raw = (request.query.get("uid") or "").strip()
    if not raw.isdigit():
        return web.json_response({"error": "画师 ID 必须是数字"}, status=400)
    uid = int(raw)
    try:
        limit = int(request.query.get("limit") or 12)
    except ValueError:
        limit = 12
    limit = max(1, min(24, limit))
    cfg = read_config()
    preview_on = bool((cfg.get("download") or {}).get("preview", True))

    try:
        async with pw.PixivClient(cfg) as client:
            pids = await client.user_all_pids(uid)
            if not pids:
                return web.json_response({"error": "取不到这个画师的作品"}, status=404)
            picked = pids[:limit]
            works = await client.user_works(uid, picked)
            name = await client.user_name(uid)
    except Exception as e:  # noqa: BLE001
        return web.json_response({"error": f"{type(e).__name__}: {e}"}, status=502)

    items = []
    for pid in picked:
        w = works.get(str(pid)) or {}
        if preview_on:
            small = ((w.get("urls") or {}).get("small")) or ""
            _preview_put(pid, small)
            thumb = f"/api/download/peekimg?pid={pid}&p=0&size=small"
        else:
            thumb = ""
        items.append({
            "pid": pid,
            "title": str(w.get("title") or "").strip(),
            "page_count": int(w.get("pageCount") or 1),
            "is_ugoira": int(w.get("illustType") or 0) == 2,
            "thumb": thumb,
        })
    return web.json_response({
        "uid": uid, "user_name": name, "total": len(pids), "count": len(items),
        "preview": preview_on,
        "items": items,
    })


async def h_download_peekimg(request: web.Request) -> web.Response:
    """取 P 站小图转给页面。浏览器直接开 i.pximg.net 会因为没有 Referer 被拒。"""
    raw = (request.query.get("pid") or "").strip()
    if not raw.isdigit():
        return web.json_response({"error": "作品 ID 必须是数字"}, status=400)
    try:
        page = max(0, int(request.query.get("p") or 0))
    except ValueError:
        page = 0
    size = request.query.get("size") or "small"
    if size not in pw.IMG_SIZE_OPTIONS:
        size = "small"
    pid = int(raw)
    cfg = read_config()
    if not bool((cfg.get("download") or {}).get("preview", True)):
        return web.json_response({"error": "预览已关闭"}, status=403)
    cached = _preview_get(pid) if (page == 0 and size == "small") else None
    if cached:
        try:
            async with aiohttp.ClientSession() as sess:
                async with sess.get(
                    pw.to_public_url(cached),
                    headers={"referer": pw.IMG_REFERER},
                    proxy=net.proxy_for(cfg, "pixiv"),
                    timeout=aiohttp.ClientTimeout(total=30),
                ) as r:
                    if r.status == 200:
                        return web.Response(
                            body=await r.read(), content_type="image/jpeg",
                            headers={"Cache-Control": "private, max-age=3600"},
                        )
        except Exception:  # noqa: BLE001
            pass

    try:
        async with pw.PixivClient(cfg) as client:
            detail = await client.work_detail(pid, purpose="meta")
            if not detail:
                return web.json_response({"error": "取不到这个作品"}, status=404)
            urls = detail.get("urls") or {}
            original = urls.get("original") or ""
            if int(detail.get("illustType") or 0) == 2:
                # 动图：给第一帧当预览
                original = (detail.get("urls") or {}).get("small") or original
            if not original:
                return web.json_response({"error": "这个作品没有图片地址"}, status=404)
            url = pw.to_public_url(pw.resize_img_url(original, size))
            if page:
                url = re.sub(r"_p\d+(\.\w+)$", f"_p{page}\\1", url)
            assert client.session is not None
            async with client.session.get(
                url,
                headers={"referer": pw.IMG_REFERER},
                proxy=net.proxy_for(cfg, "pixiv"),
                timeout=aiohttp.ClientTimeout(total=30),
            ) as r:
                if r.status != 200:
                    return web.json_response(
                        {"error": f"P 站图床返回 {r.status}"}, status=502
                    )
                data = await r.read()
    except Exception as e:  # noqa: BLE001
        return web.json_response({"error": f"取图失败：{type(e).__name__}"}, status=502)

    if len(data) > 12 * 1024 * 1024:
        return web.json_response({"error": "图片太大，不给预览"}, status=413)
    # 图床给的是 jpg/png，用文件头猜比信 header 稳
    if data[:8] == b"\x89PNG\r\n\x1a\n":
        ctype = "image/png"
    elif data[:6] in (b"GIF87a", b"GIF89a"):
        ctype = "image/gif"
    elif data[:4] == b"RIFF" and data[8:12] == b"WEBP":
        ctype = "image/webp"
    else:
        ctype = "image/jpeg"
    return web.Response(body=data, headers={
        "Content-Type": ctype,
        "Cache-Control": "private, max-age=600",
    })


async def h_get_cache(request: web.Request) -> web.Response:
    import piext_cron

    c = cache_cfg()
    return web.json_response({
        **c,
        **_cron_info(c["clear_cron"]),
        "size_mb": dir_size_mb(CACHE_DIR, exclude_dirs=("thumbs",)),
        "thumbs_mb": dir_size_mb(CACHE_DIR / "thumbs"),
        "presets": piext_cron.PRESETS,
    })


async def h_preview_cron(request: web.Request) -> web.Response:
    """前端每改一下时间就问一次：不落盘，只回答这表达式什么时候跑。"""
    expr = " ".join((request.query.get("cron") or "").split())
    if not expr:
        return web.json_response(
            {"ok": False, "error": "表达式为空", "describe": "", "next": []},
            status=400,
        )
    return web.json_response(_cron_info(expr))


async def h_set_cache(request: web.Request) -> web.Response:
    import piext_cron

    body = await request.json()
    clean = {k: v for k, v in body.items() if k in CACHE_KEYS}
    if not clean:
        return web.json_response({"error": "没有可保存的字段"}, status=400)

    if "enabled" in clean:
        clean["enabled"] = bool(clean["enabled"])

    if "clear_cron" in clean:
        expr = " ".join(str(clean["clear_cron"]).split())
        err = piext_cron.validate(expr)
        if err:
            return web.json_response({"error": f"cron 表达式有问题：{err}"}, status=400)
        nxt = piext_cron.next_run(expr)
        if nxt is None:
            return web.json_response(
                {"error": "这个 cron 永远不会触发，检查一下日/月组合"}, status=400
            )
        clean["clear_cron"] = expr

    for k in ("keep_hours", "max_size_mb"):
        if k in clean:
            try:
                clean[k] = float(clean[k])
            except (TypeError, ValueError):
                return web.json_response({"error": f"{k} 要是数字"}, status=400)
            if clean[k] < 0:
                return web.json_response({"error": f"{k} 不能是负数"}, status=400)

    async with DB_LOCK:
        await update_config(lambda c: c.setdefault("cache", {}).update(clean))

    log(f"缓存配置已更新：{clean}")
    return web.json_response({"ok": True, **cache_cfg()})


async def h_clear_cache(request: web.Request) -> web.Response:
    body = {}
    try:
        body = await request.json()
    except Exception:  # noqa: BLE001
        pass
    all_files = bool(body.get("all"))
    include_thumbs = bool(body.get("include_thumbs", False))
    c = cache_cfg()
    hours = 0 if all_files else c["keep_hours"]
    r = clear_cache(older_than_hours=hours, include_thumbs=include_thumbs)
    log(f"清理缓存：删除 {r['files']} 个文件，释放 {r['mb']} MB")
    return web.json_response({
        **r,
        "size_mb": dir_size_mb(CACHE_DIR, exclude_dirs=("thumbs",)),
        "thumbs_mb": dir_size_mb(CACHE_DIR / "thumbs"),
    })


async def h_scan(request: web.Request) -> web.Response:
    if STATE["scanning"]:
        return web.json_response({"error": "正在扫描中"}, status=409)
    STATE["scanning"] = True
    log("手动触发扫描…")
    try:
        added = await do_scan()
        return web.json_response({"ok": True, "added": added})
    except Exception as e:  # noqa: BLE001
        log(f"扫描失败：{type(e).__name__}: {e}")
        return web.json_response({"error": str(e)}, status=500)
    finally:
        STATE["scanning"] = False


# --------------------------------------------------------------------------
# 扫描（复用 pixiv_watch 的逻辑）
# --------------------------------------------------------------------------
async def do_scan(kinds: set[str] | None = None) -> int:
    """扫描一轮。

    锁的粒度很重要：**不能整段持有 DB_LOCK**。
    标签扫描要逐个查详情，可能跑几分钟；如果这期间一直攥着锁，
    WebUI 的读请求（翻页、看队列）会全部排队直到超时。
    所以这里只用锁保护「读取订阅列表」这一步，写队列各自加锁。
    """
    cfg = read_config()
    pw.db_init()
    rule = pw.build_rule(cfg)

    def _load_subs():
        with pw.db_connect() as conn:
            return conn.execute(
                "SELECT s.* FROM sub s "
                "LEFT JOIN target t ON t.id = s.target_id "
                "WHERE s.enabled=1 AND (t.id IS NULL OR t.enabled=1)"
            ).fetchall()

    subs = await asyncio.to_thread(_load_subs)
    if kinds:
        subs = [r for r in subs if r["kind"] in kinds]
    if not subs:
        log("没有启用的订阅（检查目标总开关），跳过")
        return 0

    log(f"开始扫描 {len(subs)} 条订阅")
    total = 0
    ban_tags = await asyncio.to_thread(pw.load_ban_tags)
    if ban_tags:
        log(f"生效中的屏蔽标签 {len(ban_tags)} 个")
    async with pw.PixivClient(cfg) as client:
        for row in subs:
            tag = f"[{row['kind']}] {row['code']}"
            try:
                # 扫描函数内部自己开短连接写库，这里不需要持 DB_LOCK，
                # 否则标签扫描跑几分钟会把 WebUI 的写请求全堵死。
                if row["kind"] == "user":
                    with pw.db_connect() as conn:
                        n = await pw.scan_user(client, conn, row, rule)
                else:
                    with pw.db_connect() as conn:
                        n = await pw.scan_tag(client, conn, row, rule, ban_tags)
                total += n
                log(f"{tag} → 新增 {n}")
            except Exception as e:  # noqa: BLE001
                log(f"{tag} 扫描异常：{type(e).__name__}: {e}")
            await asyncio.sleep(pw.BASE_DELAY + 0.3)

    ts = int(time.time())
    STATE["last_scan"] = ts
    # 手动 /api/scan 也要打上分类时间戳，否则定时循环 60 秒内会再扫一遍
    for kind in (kinds or {"tag", "user"}):
        STATE["last_scan_" + kind] = ts
    log(f"扫描完成，本轮入队 {total} 个")
    return total


async def scan_loop() -> None:
    """常驻定时扫描。

    不用「睡满 interval 再扫」——那样改了 scan_interval 要等旧的一觉睡完才生效。
    改成每 60 秒醒一次，检查「距上次扫描是否已超过 interval」：
      * 质量门槛、排除 AI、图片规格 → 下一轮扫描立刻用新值
      * scan_interval 调小 → 最多 60 秒后就开始按新间隔走
      * 调大 → 同样最多 60 秒后生效，不会提前扫
    """
    await asyncio.sleep(5)  # 让 Web 服务先起来

    while True:
        try:
            cfg = read_config()
            q = cfg.get("quality") or {}
            fallback = int(q.get("scan_interval", 21600))
            intervals = {
                "tag": max(60, int(q.get("tag_scan_interval", fallback))),
                "user": max(60, int(q.get("user_scan_interval", fallback))),
            }
            now = time.time()
            due = [
                kind for kind, iv in intervals.items()
                if not STATE["last_scan_" + kind]
                or now - STATE["last_scan_" + kind] >= iv
            ]

            if due and not STATE["scanning"]:
                STATE["scanning"] = True
                try:
                    await do_scan(set(due))
                finally:
                    STATE["scanning"] = False
                log("下一轮扫描："
                    + "、".join(f"{k} {intervals[k] // 60} 分钟" for k in intervals))
            await asyncio.sleep(60)  # 每分钟检查一次，改配置最多 1 分钟生效
        except asyncio.CancelledError:
            raise
        except Exception as e:  # noqa: BLE001
            log(f"定时扫描异常：{type(e).__name__}: {e}，60 秒后重试")
            await asyncio.sleep(60)


# --------------------------------------------------------------------------
# 应用
# --------------------------------------------------------------------------
# --------------------------------------------------------------------------
# 已下载库
# --------------------------------------------------------------------------
def _lib_root(cfg: dict[str, Any]) -> Path:
    return Path(cfg.get("pathHome") or (BASE_DIR / "download"))


async def h_library_works(request: web.Request) -> web.Response:
    folder = str(request.query.get("folder") or "").strip()
    if not folder:
        return web.json_response({"error": "缺 folder"}, status=400)
    q = str(request.query.get("q") or "")
    try:
        page = int(request.query.get("page") or 1)
    except ValueError:
        page = 1
    data = await asyncio.to_thread(lib.works, folder, q, page)
    return web.json_response(data)


async def h_library_thumb(request: web.Request) -> web.Response:
    raw = str(request.query.get("pid") or "").strip()
    if not raw.isdigit():
        return web.json_response({"error": "pid 要是数字"}, status=400)
    try:
        page = max(0, int(request.query.get("p") or 0))
    except ValueError:
        page = 0
    cfg = read_config()
    path = await asyncio.to_thread(lib.thumb_path, _lib_root(cfg), int(raw), page)
    if not path:
        return web.json_response({"error": "生成不了缩略图"}, status=404)
    return web.FileResponse(path, headers={"Cache-Control": "private, max-age=86400"})


async def h_library_scan(request: web.Request) -> web.Response:
    import piext_offline as offline

    cfg = read_config()
    counts = await asyncio.to_thread(lib.scan, _lib_root(cfg))
    rem = await asyncio.to_thread(lib.missing_meta_count)
    extra = f"，清理幽灵作品 {counts['pruned_works']} 条" if counts.get("pruned_works") else ""
    log(f"已下载库回填：{counts['artists']} 个画师 / {counts['works']} 个作品 / "
        f"{counts['images']} 张图，新增 {counts['new_images']} 张{extra}")
    return web.json_response({"ok": True, **counts, **offline.enrich_snapshot(), "remaining": rem})


async def h_library_migrations(request: web.Request) -> web.Response:
    import piext_migrate as mg

    root = _lib_root(read_config())
    plans = await asyncio.to_thread(mg.list_plans, root, True)
    return web.json_response({"items": plans})



async def h_get_rules(request: web.Request) -> web.Response:
    cfg = read_config()
    st = cfg.get("setu") or {}
    tg = (cfg.get("triggers") or {}).get("pixiv_auto") or {}
    return web.json_response({
        "overrides": st.get("overrides") or {},
        "triggers": {"enabled": bool(tg.get("enabled", True)),
                     "groups": [int(g) for g in (tg.get("groups") or [])]},
        "ratelimit": rl.cfg_of(cfg),
    })


async def h_set_rules(request: web.Request) -> web.Response:
    body = await request.json()
    patch: dict[str, Any] = {}

    if "overrides" in body:
        raw = body["overrides"]
        if not isinstance(raw, dict):
            return web.json_response({"error": "overrides 要是对象"}, status=400)
        clean_ov: dict[str, dict[str, Any]] = {}
        for key, val in raw.items():
            k = str(key).strip()
            if not (k == "private" or k.isdigit()) or not isinstance(val, dict):
                continue
            one = {}
            for ok_key in ("allow_r18", "allow_ai", "r18_blur",
                           "r18_send_image", "split_text_image"):
                if ok_key in val:
                    one[ok_key] = bool(val[ok_key])
            if "no_hit_action" in val and val["no_hit_action"] in ("fallback", "notice", "retry"):
                one["no_hit_action"] = val["no_hit_action"]
            if one:
                clean_ov[k] = one
        patch.setdefault("setu", {})["overrides"] = clean_ov
    if "triggers" in body:
        t = body["triggers"] or {}
        groups = []
        for g in (t.get("groups") or []):
            try:
                groups.append(int(g))
            except (TypeError, ValueError):
                continue
        patch.setdefault("triggers", {})["pixiv_auto"] = {
            "enabled": bool(t.get("enabled", True)), "groups": sorted(set(groups)),
        }
    if "ratelimit" in body:
        r = body["ratelimit"] or {}
        clean_r: dict[str, Any] = {}
        if "enabled" in r:
            clean_r["enabled"] = bool(r["enabled"])
        if "scope" in r:
            clean_r["scope"] = "custom" if str(r["scope"]) == "custom" else "global"
        if "private_unlimited" in r:
            clean_r["private_unlimited"] = bool(r["private_unlimited"])
        if "unlimited_groups" in r:
            gs = []
            for g in (r.get("unlimited_groups") or []):
                try:
                    gs.append(int(g))
                except (TypeError, ValueError):
                    continue
            clean_r["unlimited_groups"] = sorted(set(gs))
        for cmd_key in ("setu", "sauce"):
            if isinstance(r.get(cmd_key), dict):
                one = {}
                for k, hi in (("cooldown_seconds", 3600), ("daily_limit", 10000)):
                    if k in r[cmd_key]:
                        try:
                            v = int(float(r[cmd_key][k]))
                        except (TypeError, ValueError):
                            return web.json_response({"error": f"{k} 要是数字"}, status=400)
                        one[k] = max(0, min(hi, v))
                if one:
                    clean_r[cmd_key] = one
        patch.setdefault("ratelimit", clean_r)

    if not patch:
        return web.json_response({"error": "没有可保存的字段"}, status=400)

    def _merge(c: dict[str, Any]) -> None:
        for top, val in patch.items():
            if isinstance(val, dict):
                node = c.setdefault(top, {})
                for k, v in val.items():
                    # overrides 是替换：删掉的行要真的消失，合并会留着旧键
                    if isinstance(v, dict) and k != "overrides":
                        node.setdefault(k, {}).update(v)
                    else:
                        node[k] = v
            else:
                c[top] = val

    async with DB_LOCK:
        await update_config(_merge)
    log("规则范围/触发/限速已更新")
    cfg2 = read_config()
    st = cfg2.get("setu") or {}
    tg = cfg2.get("triggers", {}).get("pixiv_auto") or {}
    return web.json_response({
        "ok": True,
        "overrides": st.get("overrides") or {},
        "triggers": {"enabled": bool(tg.get("enabled", True)),
                     "groups": [int(g) for g in (tg.get("groups") or [])]},
        "ratelimit": rl.cfg_of(cfg2),
    })


def _bad(msg: str) -> web.Response:
    return web.json_response({"error": msg}, status=400)


def _clean_group_list(raw: Any, field: str) -> list[int]:
    """群号白名单：只收正整数；有一个不合法就整单拒绝。"""
    out: list[int] = []
    for g in (raw or []):
        try:
            v = int(str(g).strip())
        except (TypeError, ValueError):
            raise ValueError(f"{field} 里的「{g}」不是群号")
        if v <= 0:
            raise ValueError(f"{field} 里的「{g}」不是群号")
        out.append(v)
    return sorted(set(out))


def _clean_limits(body: dict[str, Any]) -> dict[str, Any]:
    """把「触发与限速」页的提交洗成 patch；任何一块不合法都抛 ValueError（整单拒绝）。

    按目标的三态覆盖不在这页（在「目标管理」），这里只剩触发/限速/私聊开关。
    """
    patch: dict[str, Any] = {}

    if "overrides" in body:
        # 兼容旧页面整单提交；三态语义：只收强制值，行空了就整个消失
        raw = body["overrides"]
        if not isinstance(raw, dict):
            raise ValueError("overrides 要是对象")
        clean_ov: dict[str, dict[str, Any]] = {}
        for key, val in raw.items():
            k = str(key).strip()
            if not (k == "private" or (k.isdigit() and int(k) > 0)):
                raise ValueError(f"覆盖项「{k}」只能是群号或 private")
            if not isinstance(val, dict):
                raise ValueError(f"覆盖项「{k}」要是对象")
            one: dict[str, Any] = {}
            for ok_key in ("allow_r18", "allow_ai", "r18_blur",
                           "r18_send_image", "split_text_image"):
                if ok_key in val:
                    one[ok_key] = bool(val[ok_key])
            if "no_hit_action" in val:
                if val["no_hit_action"] not in ("fallback", "notice", "retry"):
                    raise ValueError(f"覆盖项「{k}」的 no_hit_action 不合法")
                one["no_hit_action"] = val["no_hit_action"]
            if one:
                clean_ov[k] = one
        # 替换语义：页面上删掉的行，落盘也要消失
        patch.setdefault("setu", {})["overrides"] = clean_ov

    if "triggers" in body:
        t = body["triggers"] or {}
        patch.setdefault("triggers", {})["pixiv_auto"] = {
            "enabled": bool(t.get("enabled", True)),
            "groups": _clean_group_list(t.get("groups"), "链接触发的群"),
        }

    if "ratelimit" in body:
        r = body["ratelimit"] or {}
        clean_r: dict[str, Any] = {
            "enabled": bool(r.get("enabled", True)),
            "scope": "custom" if str(r.get("scope", "custom")) == "custom" else "global",
            "private_unlimited": bool(r.get("private_unlimited", True)),
            "unlimited_groups": _clean_group_list(r.get("unlimited_groups"), "不限的群"),
        }
        for cmd_key in ("setu", "sauce"):
            src = r.get(cmd_key) or {}
            one: dict[str, Any] = {}
            for k, hi in (("cooldown_seconds", 3600), ("daily_limit", 10000)):
                if k not in src:
                    continue
                try:
                    v = int(float(src[k]))
                except (TypeError, ValueError):
                    raise ValueError(f"{cmd_key}.{k} 要填数字")
                one[k] = max(0, min(hi, v))
            clean_r[cmd_key] = one
        patch["ratelimit"] = clean_r

    if "perms" in body:
        p = body["perms"] or {}
        if "private_enabled" in p:
            patch["perms"] = {"private_enabled": bool(p["private_enabled"])}

    return patch


async def h_set_limits(request: web.Request) -> web.Response:
    """「触发与限速」页一次提交：触发 + 限速 + 私聊总开关（覆盖表在目标管理页）。

    先全量校验，再一次性写盘；任一块不合法整单 400，不会出现半保存。
    """
    try:
        body = await request.json()
    except Exception:  # noqa: BLE001
        return _bad("请求体不是合法 JSON")
    if not isinstance(body, dict):
        return _bad("请求体要是对象")
    try:
        patch = _clean_limits(body)
    except ValueError as e:
        return _bad(str(e))
    if not patch:
        return _bad("没有可保存的字段")

    def _apply(c: dict[str, Any]) -> None:
        for top, val in patch.items():
            if isinstance(val, dict):
                node = c.setdefault(top, {})
                for k, v in val.items():
                    node[k] = v      # 整块替换：overrides / pixiv_auto / perms
            else:
                c[top] = val

    async with DB_LOCK:
        await update_config(_apply)
    log("触发与限速已更新（触发/限速/私聊开关）")
    cfg2 = read_config()
    return web.json_response({
        "ok": True,
        "overrides": (cfg2.get("setu") or {}).get("overrides") or {},
        "triggers": {
            "enabled": bool(
                ((cfg2.get("triggers") or {}).get("pixiv_auto") or {}).get(
                    "enabled", True)),
            "groups": [int(g) for g in
                       (((cfg2.get("triggers") or {}).get("pixiv_auto") or {}
                         ).get("groups") or [])],
        },
        "ratelimit": rl.cfg_of(cfg2),
        "perms": {"private_enabled": bool(
            (cfg2.get("perms") or {}).get("private_enabled", True))},
    })


async def h_library_migrate(request: web.Request) -> web.Response:
    import piext_download as dl
    import piext_migrate as mg

    body = await request.json()
    cfg = read_config()
    root = _lib_root(cfg)
    if body.get("rollback"):
        # 只认 docs/migrations 下真实存在的日志文件：以前这里直接把客户端给的
        # 路径交给 rollback，等于「登录后即可按任意日志搬任意文件」
        try:
            plan_path = Path(str(body["rollback"])).resolve()
            plan_dir = mg.PLAN_DIR.resolve()
            plan_path.relative_to(plan_dir)
        except (ValueError, OSError):
            return web.json_response(
                {"error": "回滚只能指定 docs/migrations 下的日志文件"}, status=400)
        if not plan_path.exists():
            return web.json_response({"error": f"找不到日志：{plan_path.name}"}, status=404)
        if dl.TASKS.running():
            return web.json_response({"error": "还有下载任务在跑，先等它结束"}, status=409)
        r = await asyncio.to_thread(mg.rollback, plan_path, root)
        log(f"目录迁移回滚：搬回 {r['moved']} 个文件")
        return web.json_response({"ok": True, **r})
    if dl.TASKS.running():
        return web.json_response({"error": "还有下载任务在跑，先等它结束"}, status=409)
    dry = bool(body.get("dry_run", True))
    overrides = body.get("overrides") if isinstance(body.get("overrides"), dict) else None
    r = await asyncio.to_thread(mg.run_plan, root, None, dry, overrides)
    if dry:
        log(f"目录迁移预演：{r['summary']}")
    else:
        log(f"目录迁移执行：搬 {r.get('moved')} 个 / 重名 {r.get('dup')} 个")
    return web.json_response({"ok": True, **r})

def build_app() -> web.Application:
    app = web.Application(middlewares=[auth_mw])
    app.router.add_get("/", h_index)
    app.router.add_post("/api/login", h_login)
    app.router.add_post("/api/password", h_password)
    app.router.add_post("/api/shutdown", h_shutdown)
    app.router.add_get("/api/web_access", h_get_web_access)
    app.router.add_post("/api/web_access", h_set_web_access)
    app.router.add_get("/api/status", h_status)
    app.router.add_get("/api/config", h_get_config)
    app.router.add_post("/api/config", h_set_config)
    app.router.add_get("/api/subs", h_subs)
    app.router.add_post("/api/subs", h_add_sub)
    app.router.add_post("/api/subs/batch", h_batch_subs)
    app.router.add_post("/api/subs/{id}/toggle", h_toggle_sub)
    app.router.add_delete("/api/subs/{id}", h_del_sub)
    app.router.add_get("/api/targets", h_targets)
    app.router.add_post("/api/targets", h_add_target)
    app.router.add_post("/api/targets/{id}/toggle", h_toggle_target)
    app.router.add_delete("/api/targets/{id}", h_del_target)
    app.router.add_get("/api/target_overrides", h_get_target_overrides)
    app.router.add_post("/api/target_overrides", h_set_target_overrides)
    app.router.add_get("/api/qq_groups", h_get_qq_groups)
    app.router.add_get("/api/queue", h_queue)
    app.router.add_post("/api/queue/pause", h_pause_queue)
    app.router.add_delete("/api/queue/{id}", h_drop_queue)
    app.router.add_get("/api/logs", h_logs)
    app.router.add_get("/api/cache", h_get_cache)
    app.router.add_get("/api/cache/preview", h_preview_cron)
    app.router.add_post("/api/cache", h_set_cache)
    app.router.add_post("/api/cache/clear", h_clear_cache)
    app.router.add_get("/api/admin", h_get_admin)
    app.router.add_post("/api/admin", h_set_admin)
    app.router.add_get("/api/bantags", h_get_bantags)
    app.router.add_post("/api/bantags", h_set_bantags)
    app.router.add_get("/api/templates", h_get_templates)
    app.router.add_post("/api/templates", h_set_templates)
    app.router.add_get("/api/conn", h_get_conn)
    app.router.add_post("/api/conn", h_set_conn)
    app.router.add_post("/api/conn/test", h_test_conn)
    app.router.add_get("/api/commands", h_get_commands)
    app.router.add_post("/api/commands", h_set_commands)
    app.router.add_get("/api/cookies", h_get_cookies)
    app.router.add_post("/api/cookies", h_set_cookies)
    app.router.add_post("/api/cookies/test", h_test_cookie)
    app.router.add_get("/api/saucenao", h_get_saucenao)
    app.router.add_post("/api/saucenao", h_set_saucenao)
    app.router.add_post("/api/saucenao/key", h_set_sauce_key)
    app.router.add_delete("/api/saucenao/key", h_clear_sauce_key)
    app.router.add_post("/api/saucenao/test", h_test_saucenao)
    from piext_booru.web_routes import register_booru_routes

    app.router.add_get("/api/booru/profiles", h_get_booru_profiles)
    app.router.add_post("/api/booru", h_set_booru)
    register_booru_routes(
        app,
        load_cfg=read_config,
        save_cfg=write_config,
        db_path_fn=lambda: pw.DB_PATH,
        base_dir=BASE_DIR,
        thumb_dir=CACHE_DIR / "thumbs",
    )
    app.router.add_get("/api/proxy", h_get_proxy)
    app.router.add_post("/api/proxy", h_set_proxy)
    app.router.add_post("/api/proxy/test", h_test_proxy)
    app.router.add_get("/api/setu", h_get_setu)
    app.router.add_post("/api/setu", h_set_setu)
    app.router.add_post("/api/download", h_download_start)
    app.router.add_get("/api/download/tasks", h_download_tasks)
    app.router.add_post("/api/download/tasks/clear", h_download_tasks_clear)
    app.router.add_post("/api/download/tasks/{id}/pause", h_download_task_pause)
    app.router.add_post("/api/download/tasks/{id}/cancel", h_download_task_cancel)
    app.router.add_get("/api/download/path", h_get_download_path)
    app.router.add_post("/api/download/path", h_set_download_path)
    app.router.add_get("/api/fs/list", h_fs_list)
    app.router.add_post("/api/fs/pickdir", h_fs_pickdir)
    app.router.add_post("/api/fs/mkdir", h_fs_mkdir)
    app.router.add_get("/api/download/file", h_download_file)
    app.router.add_get("/api/download/peek", h_download_peek)
    app.router.add_get("/api/download/peekimg", h_download_peekimg)
    app.router.add_get("/api/download/userpeek", h_download_userpeek)
    import piext_offline as offline

    app.router.add_get("/api/library/migrations", h_library_migrations)
    app.router.add_post("/api/library/migrate", h_library_migrate)
    app.router.add_get("/api/rules", h_get_rules)
    app.router.add_post("/api/rules", h_set_rules)
    app.router.add_post("/api/limits", h_set_limits)
    app.router.add_get("/api/library/works", h_library_works)
    app.router.add_get("/api/library/thumb", h_library_thumb)
    app.router.add_post("/api/library/scan", h_library_scan)
    offline.register_routes(app)
    app.router.add_get("/api/download/settings", h_get_download_settings)
    app.router.add_post("/api/download/settings", h_set_download_settings)
    app.router.add_post("/api/download/open", h_open_download_folder)
    app.router.add_get("/api/perms", h_get_perms)
    app.router.add_post("/api/perms", h_set_perms)
    app.router.add_post("/api/scan", h_scan)
    return app


async def cache_loop() -> None:
    """按 cron 定时清缓存。

    配置里的 clear_cron 决定「什么时候清」，keep_hours 决定「清多久以前的」。
    每分钟醒一次判断是否到点，这样在 WebUI 改完最晚一分钟就生效，不用重启。
    另外超过 max_size_mb 时立即清（按最老优先）。
    """
    import piext_cron

    await asyncio.sleep(20)
    last_key = ""            # 上次执行的「分钟」标记，避免同一分钟重复触发
    while True:
        try:
            c = cache_cfg()
            if not c["enabled"]:
                await asyncio.sleep(60)
                continue

            now = datetime.now()
            minute_key = now.strftime("%Y%m%d%H%M")

            # ---- 看 cron 是否命中这一分钟 ----
            due_by_cron = False
            if minute_key != last_key:
                try:
                    due_by_cron = piext_cron.Cron(c["clear_cron"]).matches(now)
                except piext_cron.CronError as e:
                    log(f"缓存清理的 cron 表达式有问题：{e}，本轮跳过")
                    await asyncio.sleep(60)
                    continue

            size = dir_size_mb(CACHE_DIR, exclude_dirs=("thumbs",))
            due_by_size = c["max_size_mb"] > 0 and size > c["max_size_mb"]

            if due_by_cron or due_by_size:
                if due_by_size:
                    reason = f"超过 {c['max_size_mb']}MB"
                else:
                    reason = f"cron「{c['clear_cron']}」到点"
                target_mb = c["max_size_mb"] * 0.9 if due_by_size else 0.0
                r = clear_cache(
                    older_than_hours=c["keep_hours"],
                    include_thumbs=False,
                    target_max_mb=target_mb,
                )
                last_key = minute_key
                pruned = await asyncio.to_thread(pw.db_prune_work_cache)
                log(
                    f"自动清理缓存（{reason}，删 {c['keep_hours']} 小时前的"
                    + (f"；超限按最老优先压到 {target_mb:.0f}MB 内" if due_by_size else "")
                    + f"）：删除 {r['files']} 个文件，释放 {r['mb']} MB"
                    + (f"，作品详情缓存清 {pruned} 条" if pruned else "")
                )
            await asyncio.sleep(60)
        except asyncio.CancelledError:
            raise
        except Exception as e:  # noqa: BLE001
            log(f"清理缓存异常：{type(e).__name__}: {e}")
            await asyncio.sleep(60)


async def on_startup(app: web.Application) -> None:
    pw.db_init()
    # setu 覆盖表三态迁移：必须在指令 bot 起来之前完成（bot 的 setu_cfg
    # 直接读三态语义，休眠行不迁掉会被激活）
    await asyncio.to_thread(_migrate_setu_overrides_sync)
    app["scan_task"] = asyncio.create_task(scan_loop())
    app["cache_task"] = asyncio.create_task(cache_loop())
    # 指令服务：连同一套 OneBot WS，只响应超管的 # 指令
    app["cmd_task"] = asyncio.create_task(_run_command_bot())
    log("服务已启动，后台定时扫描、缓存清理、QQ 指令已就绪")


async def _run_command_bot() -> None:
    """把 piext_commands 的 bot 跑起来；它自己带重连，这里只兜异常。"""
    try:
        import piext_commands

        log("指令服务启动（监听超管 # 指令）")
        bot = piext_commands.CommandBot()
        await bot.run_forever()
    except asyncio.CancelledError:
        raise
    except Exception as e:  # noqa: BLE001
        log(f"指令服务异常退出：{type(e).__name__}: {e}")


async def on_cleanup(app: web.Application) -> None:
    for key in ("scan_task", "cache_task", "cmd_task"):
        task = app.get(key)
        if task:
            task.cancel()
            try:
                await task
            except asyncio.CancelledError:
                pass
    if _SHUTDOWN_REQUESTED:
        killed = await asyncio.to_thread(stop_sender_processes)
        if killed:
            log(f"已联动停止 {killed} 个发送器进程")
    log("服务已停止")


def main() -> int:
    global _BOUND_PORT, _SERVER_CTRL
    ap = argparse.ArgumentParser(description="piext WebUI")
    ap.add_argument("--host", default=None)
    ap.add_argument("--port", type=int, default=8765)
    args = ap.parse_args()
    _BOUND_PORT = args.port

    if not CONFIG_PATH.exists():
        print(f"找不到 {CONFIG_PATH}")
        return 1

    cfg = read_config()
    lan_enabled = access.is_lan_enabled(cfg)
    lan_info = access.detect_lan_ips()

    app = build_app()
    app.on_startup.append(on_startup)
    app.on_cleanup.append(on_cleanup)

    print("=" * 56)
    print("  piext 订阅推送 · WebUI")
    print(f"  本机访问：http://127.0.0.1:{args.port}")
    if args.host:
        print(f"  指定监听：{args.host}:{args.port}")
    if lan_enabled or args.host in ("0.0.0.0", "::"):
        primary = lan_info.get("primary")
        if primary:
            print(f"  局域网访问：http://{primary}:{args.port}")
            print(f"  离线图库：  http://{primary}:{args.port}/offline")
        else:
            print("  局域网访问：已开启（暂未检测到局域网 IPv4）")
    else:
        print("  局域网访问：已关闭（可在 WebUI「系统 → 局域网访问」开启）")
    print(f"  口令见 config.json 的 web_password（缺省 {access.DEFAULT_WEB_PASSWORD}）")
    print("=" * 56)

    def _bind_ctrl(ctrl: access.WebServerController | None) -> None:
        global _SERVER_CTRL
        _SERVER_CTRL = ctrl

    access.run_app_managed(
        app,
        port=args.port,
        cli_host=args.host,
        initial_lan_enabled=lan_enabled,
        on_controller=_bind_ctrl,
    )
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
