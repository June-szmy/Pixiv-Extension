"""piext_sender.py —— 把 pending 队列里的作品发到 QQ 群

**连接方式**：走 OneBot v11 的 WebSocket 服务端
  ws://127.0.0.1:3001/api     发动作（send_group_msg 等）
  ws://127.0.0.1:3001/event   收事件（本模块目前不需要，留作扩展）
支持 Universal / 数组消息格式，可选配置 access_token。

设计：**独立进程**，跟 piext_web.py 不共享代码与进程。
两边唯一的耦合是 SQLite 的 pending 表（piext_web 写 sent=0，这里发完置 sent=1）。

用法：
    python piext_sender.py --once              发一轮就退出
    python piext_sender.py                     常驻，按 sender.interval 轮询
    python piext_sender.py --dry-run           只打印不发，不动队列
    python piext_sender.py --say "文字" --group 123456789   手动发一句（调试连通性）
"""

from __future__ import annotations

import argparse
import asyncio
import itertools
import json
import os
import re
import shutil
import sqlite3
import subprocess
import time
from datetime import datetime
from pathlib import Path
from typing import Any

import aiohttp

import piext_net as net

BASE_DIR = Path(__file__).resolve().parent
SHUTDOWN_FLAG = BASE_DIR / "Cache" / ".shutdown_ts"
SENDER_PID_FILE = BASE_DIR / "Cache" / "sender.pid"


FFMPEG = BASE_DIR / "tools" / "ffmpeg" / "bin" / "ffmpeg.exe"
GIF_SEND_MAX_MB = 10.0
GIF_LADDER = (512, 448, 384, 320, 272, 240)
# 一条消息里最多塞几张图（再多的分条发）
MAX_IMAGES_PER_MSG = 10


def pick_count(total: int, max_images: int) -> int:
    """按「最多发几张」算出这次发几张；max_images<=0 表示不设上限。"""
    total = max(0, int(total))
    if max_images is None or int(max_images) <= 0:
        return total
    return min(total, int(max_images))


def chunked(items: list, size: int) -> list[list]:
    """按 size 切片；size<=0 时整段返回。"""
    if size <= 0:
        return [items] if items else []
    return [items[i:i + size] for i in range(0, len(items), size)]


def _gif_cache_dir() -> Path:
    d = BASE_DIR / "Cache" / "gif_send"
    d.mkdir(parents=True, exist_ok=True)
    return d


async def _ffmpeg_gif(src: Path, dst: Path, width: int | None, half: bool) -> bool:
    if not FFMPEG.exists():
        return False
    vf = []
    if half:
        vf.append("select='not(mod(n\\,2))'")
    if width:
        vf.append(f"scale={width}:-1:flags=lanczos")
    vf.append("split[a][b];[a]palettegen=max_colors=128[p];[b][p]paletteuse=dither=bayer")
    try:
        proc = await asyncio.create_subprocess_exec(
            str(FFMPEG), "-y", "-i", str(src), "-vf", ",".join(vf), "-loop", "0", str(dst),
            stdout=asyncio.subprocess.DEVNULL, stderr=asyncio.subprocess.DEVNULL,
        )
        await proc.wait()
    except OSError:
        return False
    return dst.exists() and dst.stat().st_size > 1024


async def prepare_gif_for_send(path: Path, max_mb: float = GIF_SEND_MAX_MB) -> Path | None:
    """把超大 gif 压成能发的副本：先抽一半帧，再按宽度阶梯缩；都不行返回 None。

    归档文件永远不动；副本写到 Cache/gif_send，按参数命名，重复发送直接命中。
    """
    if not path or path.suffix.lower() != ".gif" or not path.exists():
        return path
    limit = max(1.0, float(max_mb)) * 1024 * 1024
    if path.stat().st_size <= limit:
        return path
    if not FFMPEG.exists():
        return path

    stem = path.stem
    cache = _gif_cache_dir()

    half = cache / f"{stem}_h.gif"
    if half.exists() and half.stat().st_size <= limit:
        return half
    if await _ffmpeg_gif(path, half, None, half=True) and half.stat().st_size <= limit:
        return half

    for w in GIF_LADDER:
        dst = cache / f"{stem}_w{w}.gif"
        if dst.exists() and dst.stat().st_size <= limit:
            return dst
        if await _ffmpeg_gif(path, dst, w, half=False) and dst.stat().st_size <= limit:
            return dst
    return None


def make_retry_image(path: Path, mode: str, cfg: dict[str, Any]) -> Path | None:
    """发送失败后的备用图：rotate=转 180°，blur=模糊。返回新文件路径。"""
    from PIL import Image

    mode = (mode or "none").lower()
    if mode not in ("rotate", "blur"):
        return None
    cache = BASE_DIR / "Cache" / "retry"
    cache.mkdir(parents=True, exist_ok=True)
    # 产物固定保存为 JPEG，后缀统一 .jpg，免得把 JPEG 字节写进 .png/.gif 文件名
    dst = cache / f"{path.stem}_{'r180' if mode == 'rotate' else 'blur'}.jpg"
    if dst.exists() and dst.stat().st_size > 512:
        return dst
    try:
        with Image.open(path) as im:
            if im.mode not in ("RGB", "RGBA"):
                im = im.convert("RGB")
            if mode == "rotate":
                out = im.transpose(Image.ROTATE_180)
            else:
                sigma = float((cfg.get("sender") or {}).get("r18_blur_sigma") or 8)
                width = int((cfg.get("sender") or {}).get("r18_blur_width") or 1200)
                if im.width > width > 0:
                    im = im.resize((width, max(1, int(width / im.width * im.height))), Image.LANCZOS)
                from PIL import ImageFilter

                out = im.filter(ImageFilter.GaussianBlur(radius=max(1.0, sigma / 4)))
            out.convert("RGB").save(dst, "JPEG", quality=90)
        return dst
    except Exception:  # noqa: BLE001
        return None

CONFIG_PATH = BASE_DIR / "config.json"
DB_PATH = BASE_DIR / "pixiv_watch.db"
SEND_LOG = BASE_DIR / "piext_sender.log"

# 一次最多发几条的兜底值。真正生效的是 config.json 的 sender.batch_limit，
# 这里只是配置里没写时用多少。
BATCH_LIMIT = 5
# 两条消息之间的间隔（秒），同样可被 sender.send_gap 覆盖
SEND_GAP = 6
# 图片下载上限
MAX_IMG_BYTES = 12 * 1024 * 1024
# WS 动作超时
ACTION_TIMEOUT = 40


def log(msg: str) -> None:
    line = f"[{datetime.now():%Y-%m-%d %H:%M:%S}] {msg}"
    print(line, flush=True)
    try:
        with SEND_LOG.open("a", encoding="utf-8") as f:
            f.write(line + "\n")
    except OSError:
        pass


# --------------------------------------------------------------------------
# 配置
# --------------------------------------------------------------------------
def load_config() -> dict[str, Any]:
    return json.loads(CONFIG_PATH.read_text(encoding="utf-8"))


def sender_cfg(cfg: dict[str, Any]) -> dict[str, Any]:
    """发送配置。全部可在 config.json 的 sender 段里改。"""
    s = cfg.get("sender") or {}
    return {
        "ws_url": s.get("ws_url", "ws://127.0.0.1:3001/api"),
        "event_url": s.get("event_url", "ws://127.0.0.1:3001/event"),
        "token": s.get("token", ""),
        # 2026-12-08 作废：groups / users 老键不再读——推送目标只认
        # target 表（「目标管理」页）；config 里残留的旧键无害。
        "interval": int(s.get("interval", 60)),
        "enabled": bool(s.get("enabled", False)),
        "send_images": bool(s.get("send_images", True)),
        # 一个作品最多发几张；0 = 不设上限
        "max_images": max(0, int(s.get("max_images", 5))),
        # 一条消息里最多塞几张（硬上限 MAX_IMAGES_PER_MSG）
        "per_msg_limit": max(1, min(MAX_IMAGES_PER_MSG,
                                    int(s.get("per_msg_limit", MAX_IMAGES_PER_MSG)))),
        "revoke": int(s.get("revoke", 0)),
        "allow_r18": bool(s.get("allow_r18", True)),
        "allow_ai": bool(s.get("allow_ai", False)),
        # 按目标覆盖表（群号字符串 → 覆盖值；"private" → 所有私聊），
        # 键与 setu.overrides 同形。sender_target_cfg 在这里解析。
        "overrides": dict(s.get("overrides") or {}),
        # 图文分行（推送侧全局默认：True=文字和图各发一条，跟点播的 setu 键独立）
        "split_text_image": bool(s.get("split_text_image", True)),
        # R18 图片处理：是否模糊、模糊强度
        "r18_blur": bool(s.get("r18_blur", True)),
        "r18_blur_resize": bool(s.get("r18_blur_resize", True)),
        "r18_blur_sigma": float(s.get("r18_blur_sigma", 5)),
        "r18_blur_width": int(s.get("r18_blur_width", 1200)),
        # R18 图片是否允许直接发原图（false 时只发文字+模糊图）
        "r18_send_image": bool(s.get("r18_send_image", True)),
        # 暂停发送：队列照收、扫描照跑，只是不再往外发
        "paused": bool(s.get("paused", False)),
        # 一轮最多发几条、两条之间隔几秒。原来写死在代码里，
        # 队列一长（5 条 × 60 秒）要发很久，改成可配。
        "batch_limit": max(1, int(s.get("batch_limit", BATCH_LIMIT))),
        "send_gap": max(0, float(s.get("send_gap", SEND_GAP))),
        "gif_send_max_mb": max(1.0, float(s.get("gif_send_max_mb") or GIF_SEND_MAX_MB)),
        "image_retry": str(s.get("image_retry") or "none").lower(),
    }


# 按目标覆盖支持的键。表里只写强制值：键缺席 = 继承全局，显式 false =
# 强制关。内容准入（allow_*）和 R18 处理、图文分行都按目标生效；
# 动图（ugoira）的模糊版生成跟全局开关走，按目标的模糊只作用于静态图。
SENDER_OVERRIDE_KEYS = ("allow_r18", "allow_ai", "r18_blur",
                       "r18_send_image", "split_text_image")


def sender_target_cfg(s: dict, kind: str | None, no: Any) -> dict:
    """sender_cfg 的按目标版：全局值做默认，sender.overrides 做例外。

    群目标用群号（字符串键）查覆盖，私聊（user）一律用 "private"。
    所有「这个目标允许 R18/AI 吗」的判断只许走这里，不许散落业务代码。
    """
    out = {k: bool(s[k]) for k in SENDER_OVERRIDE_KEYS}
    ov = s.get("overrides") or {}
    row = ov.get(str(no) if kind == "group" else "private") or {}
    for k in SENDER_OVERRIDE_KEYS:
        if k in row:
            out[k] = bool(row[k])
    return out


def target_reject_reason(s: dict, kind: str | None, no: Any,
                         is_r18: Any, is_ai: Any) -> str:
    """这条待发行在这个目标下会被拒绝吗？空串 = 放行。

    阶梯从严：allow_r18 关则内容整体不进，r18_send_image / r18_blur
    设成什么都无意义，所以这里只判内容准入两键。
    """
    tc = sender_target_cfg(s, kind, no)
    if is_r18 and not tc["allow_r18"]:
        return "R18"
    if is_ai and not tc["allow_ai"]:
        return "AI"
    return ""


# --------------------------------------------------------------------------
# OneBot v11 WebSocket 客户端
# --------------------------------------------------------------------------
class OneBotWS:
    """一个 WS 长连接，边发动作边收结果。数组格式。"""

    def __init__(self, url: str, token: str = "") -> None:
        self.url = url
        self.token = token
        self.ws: aiohttp.ClientWebSocketResponse | None = None
        self.session: aiohttp.ClientSession | None = None
        self._echo = itertools.count(1)
        self._pending: dict[int, asyncio.Future] = {}
        self._reader: asyncio.Task | None = None

    async def __aenter__(self) -> OneBotWS:
        headers = {"Authorization": f"Bearer {self.token}"} if self.token else {}
        self.session = aiohttp.ClientSession(timeout=aiohttp.ClientTimeout(total=None))
        self.ws = await self.session.ws_connect(self.url, headers=headers, heartbeat=30)
        self._reader = asyncio.create_task(self._read_loop())
        return self

    async def __aexit__(self, *exc: object) -> None:
        if self._reader:
            self._reader.cancel()
        if self.ws:
            await self.ws.close()
        if self.session:
            await self.session.close()

    async def _read_loop(self) -> None:
        assert self.ws is not None
        try:
            async for msg in self.ws:
                if msg.type != aiohttp.WSMsgType.TEXT:
                    continue
                try:
                    data = json.loads(msg.data)
                except json.JSONDecodeError:
                    continue
                echo = data.get("echo")
                if echo is None:
                    continue  # 事件帧，本模块忽略
                try:
                    key = int(echo)
                except (TypeError, ValueError):
                    continue
                fut = self._pending.pop(key, None)
                if fut and not fut.done():
                    fut.set_result(data)
        except asyncio.CancelledError:
            raise
        except Exception:  # noqa: BLE001
            pass

    async def call(self, action: str, params: dict[str, Any] | None = None) -> dict[str, Any]:
        assert self.ws is not None
        n = next(self._echo)
        fut: asyncio.Future = asyncio.get_running_loop().create_future()
        self._pending[n] = fut
        payload = {"action": action, "params": params or {}, "echo": str(n)}
        await self.ws.send_json(payload)
        try:
            return await asyncio.wait_for(fut, timeout=ACTION_TIMEOUT)
        except asyncio.TimeoutError:
            self._pending.pop(n, None)
            return {"status": "failed", "wording": f"{action} 超时"}
        except Exception as e:  # noqa: BLE001
            self._pending.pop(n, None)
            return {"status": "failed", "wording": f"{type(e).__name__}: {e}"}

    # ---- 便捷方法 ----
    async def send_group(self, group: int, segments: list[dict]) -> int | None:
        r = await self.call("send_group_msg", {"group_id": group, "message": segments})
        if r.get("status") == "ok":
            return (r.get("data") or {}).get("message_id")
        log(f"  发送失败：{r.get('wording') or r}")
        return None

    async def send_private(self, user: int, segments: list[dict]) -> int | None:
        r = await self.call("send_private_msg", {"user_id": user, "message": segments})
        if r.get("status") == "ok":
            return (r.get("data") or {}).get("message_id")
        log(f"  私聊发送失败：{r.get('wording') or r}")
        return None

    async def send_text(self, group: int, text: str) -> int | None:
        return await self.send_group(group, [{"type": "text", "data": {"text": text}}])

    async def send_private_text(self, user: int, text: str) -> int | None:
        return await self.send_private(user, [{"type": "text", "data": {"text": text}}])

    async def send_private_image(self, user: int, path: Path) -> int | None:
        return await self.send_private(user, [
            {"type": "image", "data": {"file": path.resolve().as_uri()}},
        ])

    async def send_image(self, group: int, path: Path) -> int | None:
        return await self.send_group(group, [
            {"type": "image", "data": {"file": path.resolve().as_uri()}},
        ])

    async def send_images(self, group: int, paths: list[Path]) -> int | None:
        """多张图塞进同一条消息发。"""
        return await self.send_group(group, [
            {"type": "image", "data": {"file": p.resolve().as_uri()}}
            for p in paths
        ])

    async def send_private_images(self, user: int, paths: list[Path]) -> int | None:
        return await self.send_private(user, [
            {"type": "image", "data": {"file": p.resolve().as_uri()}}
            for p in paths
        ])

    async def recall(self, message_id: int) -> None:
        await self.call("delete_msg", {"message_id": message_id})


# --------------------------------------------------------------------------
# 队列
# --------------------------------------------------------------------------
def db_connect() -> sqlite3.Connection:
    conn = sqlite3.connect(DB_PATH, timeout=30)
    conn.row_factory = sqlite3.Row
    conn.execute("PRAGMA journal_mode=WAL")
    conn.execute("PRAGMA busy_timeout=30000")
    return conn


def fetch_pending(limit: int) -> list[sqlite3.Row]:
    """取待发送项，**连带目标的 kind/target_id 一起取**。

    订阅是按目标独立的：同一条 pending 只属于一个 target_id，
    发送时直接按它投递，不再全局广播。

    内容准入不在这里过滤：允许 R18/AI 按目标各有例外，config 里的覆盖
    表 SQL 表达不了，取出来由 run_once 逐行判，被拒行置 skipped 终态
    离队（不置的话每轮重复取到同一批，把 batch_limit 全占住）。
    """
    sql = (
        "SELECT p.*, t.kind AS target_kind, t.target_id AS target_no, t.name AS target_name "
        "FROM pending p LEFT JOIN target t ON t.id = p.target_id "
        "WHERE p.sent=0 AND p.skipped=0 AND (t.enabled=1 OR t.id IS NULL) "
        "ORDER BY p.id ASC LIMIT ?"
    )
    with db_connect() as conn:
        return conn.execute(sql, (limit,)).fetchall()


def mark_sent(item_id: int) -> None:
    with db_connect() as conn:
        conn.execute(
            "UPDATE pending SET sent=1, sent_at=? WHERE id=?", (int(time.time()), item_id)
        )
        conn.commit()


SEND_MAX_TRY = 3


def mark_text_sent(item_id: int) -> None:
    """文字已经发到目标。

    图片失败留队重试时，下一轮看到这标记就只补图——
    以前文字+图绑在一行上，图一失败重试连文案也重发一遍。
    """
    with db_connect() as conn:
        conn.execute("UPDATE pending SET text_sent=1 WHERE id=?", (item_id,))
        conn.commit()


def mark_skipped(item_id: int) -> None:
    """内容被目标开关拒绝：置 skipped 终态离队。

    终态 = 不重判：之后放开开关只影响新进队的作品。
    """
    with db_connect() as conn:
        conn.execute("UPDATE pending SET skipped=1 WHERE id=?", (item_id,))
        conn.commit()


def mark_failed(item_id: int, why: str = "") -> bool:
    """发送失败：不置 sent，留队重试；连续失败 SEND_MAX_TRY 次才放弃。

    返回 True 表示这次已经放弃（置了 sent），False 表示还在队列里等下一轮。
    以前失败也直接 mark_sent，一次 WS 抖动就把整批推送永久丢掉。
    """
    with db_connect() as conn:
        row = conn.execute(
            "SELECT send_try FROM pending WHERE id=?", (item_id,)).fetchone()
        tries = int(row["send_try"] or 0) if row else 0
        tries += 1
        if tries >= SEND_MAX_TRY:
            conn.execute(
                "UPDATE pending SET sent=1, sent_at=?, send_try=? WHERE id=?",
                (int(time.time()), tries, item_id),
            )
            conn.commit()
            log(f"  第 {tries} 次发送失败，放弃（{why}）")
            return True
        conn.execute("UPDATE pending SET send_try=? WHERE id=?", (tries, item_id))
        conn.commit()
        log(f"  发送失败，留在队列第 {tries}/{SEND_MAX_TRY} 次（{why}）")
        return False


# --------------------------------------------------------------------------
# 文案 / 图片
# --------------------------------------------------------------------------
def build_text(row: sqlite3.Row, cfg: dict | None = None) -> str:
    """组装推送文案。文案本身来自 config.json 的 templates 段。

    默认模板：
    画师订阅：{UserName}（{UserId}）发布了新作品：\n{IllustTitle}\npixiv {PixivId}
    标签订阅：[{Tag}]出现了新作品：\n{UserName}({UserId})的{IllustTitle}\npixiv {PixivId}
    **不放链接**：外链在群里容易被吞，图片走本地文件上传。

    模板渲染成空串时不发文字（只发图）。
    """
    import piext_templates as tpl

    cfg = cfg or load_config()
    templates = tpl.load_templates(cfg)
    key = "push_tag" if row["kind"] == "tag" else "push_user"
    if not tpl.is_on(cfg, key):
        return ""
    values = tpl.row_values(row)
    raw_tags = []
    if "tags" in row.keys():
        try:
            raw_tags = json.loads(row["tags"] or "[]")
        except (TypeError, ValueError):
            raw_tags = []
    values["Tags"] = tpl.fmt_tags(raw_tags, tpl.tags_limit(cfg))
    values["Source"] = "标签订阅" if row["kind"] == "tag" else "画师订阅"
    return tpl.render(templates.get(key, ""), values)


PIXIV_IMG_REFERER = "https://www.pixiv.net/"


def img_headers() -> dict[str, str]:
    """下载官方图床必须带 Referer，否则 i.pximg.net 回 403。"""
    return {
        "referer": PIXIV_IMG_REFERER,
        "user-agent": (
            "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 "
            "(KHTML, like Gecko) Chrome/137.0.0.0 Safari/537.36"
        ),
    }


async def download_image(
    session: aiohttp.ClientSession,
    url: str,
    proxy: str | None,
    headers: dict[str, str],
    out_dir: Path,
    stem: str,
    retries: int = 3,
) -> Path | None:
    """把图下到本地，返回本地路径。

    为什么要先落盘再发：直接把外链丢给 OneBot，QQ 服务端自己去抓，
    i.pximg.net 有 Referer 校验会 403；有些实现还会把外链渲染成卡片。
    落盘后发本地文件，走的是 QQ 自己的图片上传通道，最稳。
    """
    out_dir.mkdir(parents=True, exist_ok=True)
    ext = url.rsplit(".", 1)[-1].split("?")[0].lower()
    if ext not in ("jpg", "jpeg", "png", "gif", "webp"):
        ext = "jpg"
    path = out_dir / f"{stem}.{ext}"
    # 已经下过就直接用（同一张图重发不重复下载）
    if path.exists() and path.stat().st_size > 1024:
        return path

    last_err = ""
    for attempt in range(1, retries + 1):
        try:
            async with session.get(url, proxy=proxy, headers=headers) as r:
                if r.status == 403:
                    last_err = "403（Referer 被拒）"
                elif r.status != 200:
                    last_err = f"HTTP {r.status}"
                else:
                    cl = int(r.headers.get("content-length") or 0)
                    if cl > MAX_IMG_BYTES:
                        log(f"  图片太大 {cl // 1024 // 1024}MB，跳过")
                        return None
                    data = await r.read()
                    if len(data) > MAX_IMG_BYTES:
                        log(f"  图片太大 {len(data) // 1024 // 1024}MB，跳过")
                        return None
                    if len(data) < 512:
                        last_err = f"内容异常（{len(data)} 字节）"
                    else:
                        # 先写 .part 再替换：崩在半路留下的半截图会被下次当成
                        # 「已经下过」直接发进群
                        tmp = path.with_suffix(path.suffix + ".part")
                        tmp.write_bytes(data)
                        tmp.replace(path)
                        log(f"  图片已存本地 {path.name}（{len(data) // 1024}KB）")
                        return path
        except Exception as e:  # noqa: BLE001
            last_err = f"{type(e).__name__}（可能代理断流）"
        if attempt < retries:
            log(f"  图片下载第 {attempt} 次失败（{last_err}），重试…")
            await asyncio.sleep(2 * attempt)

    log(f"  图片下载最终失败：{last_err} {url[:70]}")
    return None


async def ensure_local_image(
    row_images: list[str],
    idx: int,
    http: aiohttp.ClientSession,
    proxy: str | None,
    out_dir: Path,
    pid: int,
) -> Path | None:
    """取第 idx 张图并保证在本地。多图作品按 _p0/_p1 推。"""
    if not row_images:
        return None
    url = row_images[min(idx, len(row_images) - 1)]
    return await download_image(http, url, proxy, img_headers(), out_dir, f"{pid}_p{idx}")


BLUR_SIGMA_MIN = 3.0
BLUR_SIGMA_MAX = 80.0
BLUR_MAX_SIDE = 4096      # 不缩放时给超大图兜底，免得 24MP 原图把内存吃掉


def blur_image(src: Path, sigma: float, width: int = 300,
               resize_first: bool = True, out_dir: Path | None = None) -> Path | None:
    """R18 图打码。

    resize_first=True：先等比缩到 width 宽再模糊（默认；只缩不放）。
    resize_first=False：按原图直接模糊，只把长边超过 4096 的压下来。
    两种模式的产物文件名不同（_b{sigma}-{width} / _b{sigma}-full），
    免得先开后关时命中同一张旧图。
    传了 out_dir 就把产物写到指定缓存目录，避免污染归档原目录。
    """
    try:
        sigma = float(sigma)
    except (TypeError, ValueError):
        sigma = 5.0
    sigma = max(BLUR_SIGMA_MIN, min(BLUR_SIGMA_MAX, sigma))
    tag = f"{sigma:g}-{int(width)}" if resize_first else f"{sigma:g}-full"
    name = f"{src.stem}_b{tag}.jpg"
    if out_dir is not None:
        out_dir.mkdir(parents=True, exist_ok=True)
        dst = out_dir / name
    else:
        dst = src.with_name(name)
    if dst.exists() and dst.stat().st_size > 1024:
        return dst
    try:
        from PIL import Image, ImageFilter
    except ImportError:
        log("  没装 Pillow，跳过模糊")
        return None

    try:
        with Image.open(src) as im:
            im = im.convert("RGB")
            if resize_first and width > 0 and im.width > width:
                h = max(1, int(width / im.width * im.height))
                im = im.resize((width, h), Image.LANCZOS)
            elif not resize_first and max(im.size) > BLUR_MAX_SIDE:
                scale = BLUR_MAX_SIDE / max(im.size)
                im = im.resize(
                    (max(1, int(im.width * scale)), max(1, int(im.height * scale))),
                    Image.LANCZOS,
                )
            im = im.filter(ImageFilter.GaussianBlur(radius=sigma))
            im.save(dst, "JPEG", quality=88)
        return dst
    except Exception as e:  # noqa: BLE001
        log(f"  模糊处理失败 {type(e).__name__}: {e}")
        return None


# --------------------------------------------------------------------------
# 发送一轮
# --------------------------------------------------------------------------
def plan_image_tasks(
    rows, max_images: int, http, proxy, img_dir: Path,
    r18_blur: bool = False, blur_sigma: float = 5.0,
) -> dict:
    """按 (pid, 页码) 排下载任务：同一张图被画师/标签订阅同时命中时只下一次。"""
    tasks: dict[tuple, Any] = {}
    for row in rows:
        imgs = json.loads(row["images"] or "[]")
        n = pick_count(len(imgs), max_images) if imgs else 0
        if n == 0:
            log(f"  pid {row['pid']} 没有图片地址，只发文字")
            continue
        if int(row["illust_type"] or 0) == 2:
            sigma = blur_sigma if (r18_blur and int(row["is_r18"] or 0)) else None
            key = ("gif", row["pid"])
            if key not in tasks:
                tasks[key] = ensure_ugoira_gif(
                    row["pid"], http, proxy, img_dir, blur_sigma=sigma
                )
            continue
        for i in range(n):
            key = ("img", row["pid"], i)
            if key in tasks:
                continue
            tasks[key] = ensure_local_image(imgs, i, http, proxy, img_dir, row["pid"])
    return tasks


async def run_once(dry_run: bool = False, force: bool = False) -> int:
    cfg = load_config()
    s = sender_cfg(cfg)
    if not s["enabled"] and not dry_run and not force:
        log("发送未启用（config.json 的 sender.enabled = false），跳过")
        return 0
    if s["paused"] and not dry_run and not force:
        log("发送已暂停（在 WebUI 的「待发送队列」里恢复），本轮不发")
        return 0

    rows = fetch_pending(s["batch_limit"])
    if not rows:
        return 0

    log(f"取到 {len(rows)} 条待发送")

    # 内容准入按目标判（target_reject_reason 收敛，批内共用这份配置快照 s）。
    # 被拒行置 skipped 终态离队；dry-run 只报不写。放在下图之前，
    # 免得给马上要跳过的行白下载图片。
    kept: list[sqlite3.Row] = []
    for row in rows:
        why = ""
        if row["target_kind"] and row["target_no"]:
            why = target_reject_reason(
                s, row["target_kind"], row["target_no"],
                row["is_r18"], row["is_ai"])
        if not why:
            kept.append(row)
            continue
        if dry_run:
            log(f"[dry-run] pid {row['pid']} 是 {why}，"
                f"目标 {row['target_kind']} {row['target_no']} 不允许，会跳过")
        else:
            log(f"  pid {row['pid']} 是 {why}，"
                f"目标 {row['target_kind']} {row['target_no']} 不允许，跳过")
            mark_skipped(row["id"])
    if len(kept) != len(rows):
        log(f"  其中 {len(rows) - len(kept)} 条被目标开关拒绝，置跳过")
    rows = kept
    if not rows:
        return 0

    proxy = net.proxy_for(cfg, "pixiv")
    img_dir = BASE_DIR / "Cache" / "send"
    sent = 0

    async with aiohttp.ClientSession(
        timeout=aiohttp.ClientTimeout(total=180)
    ) as http:
        # ---- 先把所有图并发下完，再开始发 ----
        if s["send_images"] and not dry_run:
            tasks = plan_image_tasks(
                rows, s["max_images"], http, proxy, img_dir,
                r18_blur=s["r18_blur"], blur_sigma=s["r18_blur_sigma"],
            )
            if tasks:
                log(f"  并发下载 {len(tasks)} 张图片…")
                await asyncio.gather(*tasks.values(), return_exceptions=True)

        # ---- 开始发送：按每条自己的 target 投递 ----
        async with OneBotWS(s["ws_url"], s["token"]) as bot:
            for row in rows:
                target_kind = row["target_kind"]
                target_no = row["target_no"]
                text = build_text(row, cfg)

                if dry_run:
                    dest = f"{target_kind}:{target_no}" if target_kind else "(无目标)"
                    log(f"[dry-run] → {dest}\n{text}")
                    continue

                # 每发一条前重读暂停状态：暂停后最多再多发一条，不会把整批发完
                if not force and _is_paused():
                    log(f"  发送已暂停，本轮提前收手（还剩 {len(rows)} 条留在队列）")
                    break

                if not target_kind or not target_no:
                    log(f"  pid {row['pid']} 没有有效目标（target_id={row['target_id']}），跳过")
                    mark_sent(row["id"])
                    continue

                # 按目标解析推送开关（收敛在 sender_target_cfg，批内共用快照 s）
                tc = sender_target_cfg(s, target_kind, target_no)
                imgs = json.loads(row["images"] or "[]") if s["send_images"] else []
                n = pick_count(len(imgs), s["max_images"]) if imgs else 0
                is_r18 = bool(row["is_r18"])
                if is_r18 and not tc["r18_send_image"]:
                    log(f"  pid {row['pid']} 是 R18，目标配置为不发图")
                    n = 0
                # 图文合并：这目标关了「图文分行」且要发图时，文字跟图合成一条
                # 消息；重试轮（text_sent=1）只补图，不再把文字捎上
                merge_mode = (bool(text) and not tc["split_text_image"]
                              and n > 0 and not row["text_sent"])

                # 文字（模板留空就只发图）
                row_ok = True
                if not text:
                    log(f"  pid {row['pid']} 文案模板是空的，跳过文字直接发图")
                elif row["text_sent"]:
                    log(f"  pid {row['pid']} 文字上一轮已发出，这轮只补图")
                elif merge_mode:
                    log(f"  pid {row['pid']} 文字跟图合并成一条消息发")
                else:
                    if target_kind == "group":
                        mid = await bot.send_text(int(target_no), text)
                    else:
                        mid = await bot.send_private_text(int(target_no), text)
                    if mid:
                        sent += 1
                        mark_text_sent(row["id"])
                        log(f"  已发文字 → {target_kind} {target_no}（pid {row['pid']}）")
                        if s["revoke"] > 0:
                            asyncio.create_task(_later_recall(bot, mid, s["revoke"]))
                    else:
                        row_ok = False
                    await asyncio.sleep(1.2)

                # 图片
                if s["send_images"]:
                    is_r18 = bool(row["is_r18"])
                    if int(row["illust_type"] or 0) == 2:
                        # 动图按目标选糊版/原图；糊版的**生成**跟全局开关走
                        # （下图阶段是按 pid 共享的，做不了按目标），静态图才完全按目标
                        if is_r18 and tc["r18_blur"]:
                            path = img_dir / (
                                f"{row['pid']}_b{s['r18_blur_sigma']:g}.gif")
                            if not path.exists():
                                plain = img_dir / f"{row['pid']}.gif"
                                if plain.exists():
                                    # 糊版没合出来：宁可不发，也不把原图丢进群
                                    log(f"  pid {row['pid']} 模糊版没合出来，按 R18 规则不发图")
                                    path = None
                        else:
                            path = img_dir / f"{row['pid']}.gif"
                        if path is None:
                            pass
                        elif not path.exists():
                            log(f"  pid {row['pid']} 动图没合出来，跳过图")
                            row_ok = False
                        else:
                            send_path = await prepare_gif_for_send(
                                path, s["gif_send_max_mb"])
                            if send_path is None:
                                log(f"  pid {row['pid']} 动图压到 240 宽还超 "
                                    f"{s['gif_send_max_mb']:.0f}MB，跳过")
                            else:
                                if merge_mode:
                                    seg = [{"type": "text", "data": {"text": text}},
                                           {"type": "image",
                                            "data": {"file": send_path.resolve().as_uri()}}]
                                    if target_kind == "group":
                                        imid = await bot.send_group(int(target_no), seg)
                                    else:
                                        imid = await bot.send_private(int(target_no), seg)
                                elif target_kind == "group":
                                    imid = await bot.send_image(int(target_no), send_path)
                                else:
                                    imid = await bot.send_private_image(
                                        int(target_no), send_path)
                                if imid:
                                    sent += 1
                                    if merge_mode:
                                        mark_text_sent(row["id"])
                                    log(f"  已发动图 → {target_kind} {target_no}"
                                        f"（pid {row['pid']}）")
                                    if s["revoke"] > 0:
                                        asyncio.create_task(
                                            _later_recall(bot, imid, s["revoke"]))
                                else:
                                    row_ok = False
                                await asyncio.sleep(1.0)
                        if row_ok:
                            mark_sent(row["id"])
                        else:
                            mark_failed(row["id"], "动图没发出去")
                        await asyncio.sleep(s["send_gap"])
                        continue
                    # 先把这次要发的图都准备好，再按 10 张一批塞进同一条消息
                    batch: list[Path] = []
                    img_sent = 0
                    for i in range(n):
                        ext = imgs[i].rsplit(".", 1)[-1].split("?")[0].lower()
                        if ext not in ("jpg", "jpeg", "png", "gif", "webp"):
                            ext = "jpg"
                        path = img_dir / f"{row['pid']}_p{i}.{ext}"
                        if not path.exists():
                            log(f"  pid {row['pid']} 第{i+1}张图没下到，跳过")
                            continue
                        if is_r18 and tc["r18_blur"]:
                            blurred = await asyncio.to_thread(
                                blur_image, path, s["r18_blur_sigma"],
                                s["r18_blur_width"], s["r18_blur_resize"],
                            )
                            if blurred:
                                path = blurred
                            else:
                                log(f"  R18 模糊失败，跳过第{i+1}张")
                                continue

                        send_path = await prepare_gif_for_send(
                            path, s["gif_send_max_mb"])
                        if send_path is None:
                            log(f"  gif 压到 240 宽还超 {s['gif_send_max_mb']:.0f}MB，"
                                f"跳过 {path.name}")
                            continue
                        batch.append(send_path)

                    if is_r18 and tc["r18_blur"] and batch:
                        log(f"  R18 已模糊（sigma={s['r18_blur_sigma']}，"
                            f"{'缩到宽 ' + str(s['r18_blur_width']) if s['r18_blur_resize'] else '原尺寸'}）")

                    async def _send_chunk(paths: list[Path]) -> int | None:
                        """一批图发出去；合并模式把文字捎在第一批里。"""
                        if merge_mode and group_no == 1:
                            seg = [{"type": "text", "data": {"text": text}}]
                            seg += [{"type": "image",
                                     "data": {"file": p.resolve().as_uri()}}
                                    for p in paths]
                            if target_kind == "group":
                                return await bot.send_group(int(target_no), seg)
                            return await bot.send_private(int(target_no), seg)
                        if target_kind == "group":
                            return await bot.send_images(int(target_no), paths)
                        return await bot.send_private_images(int(target_no), paths)

                    for group_no, chunk in enumerate(
                            chunked(batch, s["per_msg_limit"]), 1):
                        imid = await _send_chunk(chunk)
                        if not imid and s["image_retry"] in ("rotate", "blur"):
                            alts = []
                            for p in chunk:
                                alt = make_retry_image(
                                    p, s["image_retry"], {"sender": s})
                                if alt:
                                    alts.append(alt)
                            if alts:
                                log(f"  发送失败，按 {s['image_retry']} 换形态重发一次")
                                imid = await _send_chunk(alts)
                        if imid:
                            sent += 1
                            img_sent += 1
                            if merge_mode and group_no == 1:
                                mark_text_sent(row["id"])
                            log(
                                f"  已发图片 → {target_kind} {target_no}"
                                f"（pid {row['pid']} 第 {group_no} 批，"
                                f"{len(chunk)} 张）"
                            )
                            if s["revoke"] > 0:
                                asyncio.create_task(
                                    _later_recall(bot, imid, s["revoke"])
                                )
                        else:
                            row_ok = False
                            log(f"  pid {row['pid']} 第 {group_no} 批 {len(chunk)} 张发送失败")
                        await asyncio.sleep(1.0)

                    if batch and not img_sent:
                        row_ok = False

                if row_ok:
                    mark_sent(row["id"])
                else:
                    mark_failed(row["id"], "有内容没发出去")
                await asyncio.sleep(s["send_gap"])

    return sent


async def ensure_ugoira_gif(
    pid: int, http, proxy, img_dir: Path, blur_sigma: float | None = None
) -> Path | None:
    """推送动图：用 ugoira_meta 的 src（600×600）合 gif，不用 originalSrc。

    blur_sigma 给了就同时合一份 {pid}_b{sigma}.gif（逐帧糊，不是只糊第一帧）。
    """
    import piext_download as dl
    import pixiv_watch as pw

    out = img_dir / f"{pid}.gif"
    blur_out = img_dir / f"{pid}_b{float(blur_sigma):g}.gif" if blur_sigma else None
    if dl.gif_ok(out) and (blur_out is None or dl.gif_ok(blur_out)):
        return blur_out if blur_out is not None else out
    try:
        cfg = pw.load_config()
        async with pw.PixivClient(cfg) as client:
            meta = await client.ugoira_meta(pid) or {}
    except Exception as e:  # noqa: BLE001
        log(f"  pid {pid} 取动图信息失败：{type(e).__name__}: {e}")
        return None
    url = meta.get("src") or meta.get("originalSrc")
    if not url:
        return None
    ok, msg = await dl._download_ugoira(
        http, pid, url, img_dir, proxy, blur_sigma=blur_sigma
    )
    if not ok:
        log(f"  pid {pid} 动图合成失败：{msg}")
        return None
    if blur_out is not None and dl.gif_ok(blur_out):
        return blur_out
    return out


def blur_gif(src: Path, sigma: float, out_dir: Path | None = None) -> Path | None:
    """给动图做帧内模糊：拆帧 → 逐帧高斯 → 重新合成，产物 {stem}_b{sigma}.gif。

    PIL 直接糊 gif 只取第一帧（会变静图），所以只能拆帧；已有同参数产物直接复用。
    传了 out_dir 就把产物和临时拆帧目录都放在 out_dir，不污染原目录。
    """
    if not src or src.suffix.lower() != ".gif" or not src.exists():
        return None
    try:
        sigma = max(BLUR_SIGMA_MIN, min(BLUR_SIGMA_MAX, float(sigma)))
    except (TypeError, ValueError):
        sigma = 5.0
    name = f"{src.stem}_b{sigma:g}.gif"
    if out_dir is not None:
        out_dir.mkdir(parents=True, exist_ok=True)
        dst = out_dir / name
    else:
        dst = src.with_name(name)
    if dst.exists() and dst.stat().st_size > 1024:
        return dst
    if not FFMPEG.exists():
        log("  缺 ffmpeg，跳过动图模糊")
        return None
    try:
        from PIL import Image, ImageFilter
    except ImportError:
        log("  没装 Pillow，跳过动图模糊")
        return None

    frame_dir = dst.parent / f"{src.stem}_blurframes"
    if frame_dir.exists():
        shutil.rmtree(frame_dir, ignore_errors=True)
    frame_dir.mkdir(parents=True, exist_ok=True)
    try:
        with Image.open(src) as im:
            frames = int(getattr(im, "n_frames", 1) or 1)
            duration = int(im.info.get("duration") or 0)
        fps = max(1, round(frames * 1000 / duration)) if duration > 0 else max(1, frames)

        proc = subprocess.run(
            [str(FFMPEG), "-y", "-i", str(src), "-vsync", "0",
             str(frame_dir / "%06d.png")],
            stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
        )
        if proc.returncode != 0:
            return None
        files = sorted(frame_dir.glob("*.png"))
        if not files:
            return None
        for p in files:
            with Image.open(p) as im:
                im = im.convert("RGB")
                im.filter(ImageFilter.GaussianBlur(radius=sigma)).save(p, "PNG")
        proc = subprocess.run(
            [str(FFMPEG), "-y", "-r", str(fps), "-i",
             str(frame_dir / "%06d.png"), str(dst)],
            stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
        )
        if proc.returncode != 0 or not dst.exists() or dst.stat().st_size <= 1024:
            return None
        return dst
    except Exception as e:  # noqa: BLE001
        log(f"  动图模糊失败 {type(e).__name__}: {e}")
        return None
    finally:
        shutil.rmtree(frame_dir, ignore_errors=True)


async def _later_recall(bot: OneBotWS, mid: int, secs: int) -> None:
    await asyncio.sleep(secs)
    try:
        await bot.recall(mid)
    except Exception:  # noqa: BLE001
        pass


async def say(group: int, text: str, user: int = 0) -> None:
    """手动发一句话，用于验证连通性。group 或 user 二选一。"""
    cfg = load_config()
    s = sender_cfg(cfg)
    async with OneBotWS(s["ws_url"], s["token"]) as bot:
        info = await bot.call("get_login_info")
        me = (info.get("data") or {})
        log(f"当前账号：{me.get('nickname')}（{me.get('user_id')}）")
        if user:
            mid = await bot.send_private_text(user, text)
            target = f"私聊 {user}"
        else:
            mid = await bot.send_text(group, text)
            target = f"群 {group}"
        if mid:
            log(f"已发送到{target}，message_id={mid}")
        else:
            log(f"发送到{target}失败")


# --------------------------------------------------------------------------
# 常驻循环
# --------------------------------------------------------------------------
def _is_paused() -> bool:
    """现读现判，不缓存——WebUI 点了暂停要立刻生效。"""
    try:
        return bool(sender_cfg(load_config())["paused"])
    except Exception:  # noqa: BLE001
        return False


def _shutdown_requested(started_at: float) -> bool:
    """检查 WebUI 是否在当前发送器启动后发出了退出信号。"""
    try:
        if not SHUTDOWN_FLAG.exists():
            return False
        ts = float(SHUTDOWN_FLAG.read_text(encoding="utf-8").strip() or "0")
        return ts >= float(started_at)
    except (OSError, ValueError):
        return False


def _write_sender_pid() -> None:
    try:
        SENDER_PID_FILE.parent.mkdir(parents=True, exist_ok=True)
        SENDER_PID_FILE.write_text(str(os.getpid()), encoding="utf-8")
    except OSError:
        pass


def _clear_sender_pid() -> None:
    try:
        if SENDER_PID_FILE.exists() and SENDER_PID_FILE.read_text(encoding="utf-8").strip() == str(os.getpid()):
            SENDER_PID_FILE.unlink()
    except OSError:
        pass


async def _sleep_unless_paused(
    seconds: float, step: float = 1.0, started_at: float = 0.0
) -> tuple[bool, bool]:
    """分段睡眠，中途一旦被暂停或收到退出信号立刻返回 (paused, shutdown)。"""
    left = max(0.0, float(seconds))
    while left > 0:
        if started_at and _shutdown_requested(started_at):
            return False, True
        if _is_paused():
            return True, False
        chunk = min(step, left)
        await asyncio.sleep(chunk)
        left -= chunk
    if started_at and _shutdown_requested(started_at):
        return False, True
    return _is_paused(), False


async def loop() -> None:
    started_at = time.time()
    _write_sender_pid()
    log("发送器已启动（WS 模式）")
    paused_logged = False
    try:
        while True:
            try:
                if _shutdown_requested(started_at):
                    log("收到 WebUI 退出信号，发送器已停止")
                    return
                cfg = load_config()
                s = sender_cfg(cfg)

                if s["paused"]:
                    if not paused_logged:
                        log("发送已暂停，等待恢复…")
                        paused_logged = True
                    await asyncio.sleep(1.0)
                    continue
                if paused_logged:
                    log("发送已恢复")
                    paused_logged = False

                n = await run_once()
                if n:
                    log(f"本轮发出 {n} 条")
                paused_now, shut_now = await _sleep_unless_paused(
                    max(20, s["interval"]), step=1.0, started_at=started_at
                )
                if shut_now:
                    log("收到 WebUI 退出信号，发送器已停止")
                    return
                if paused_now:
                    log("发送已暂停，中断本次等待")
            except asyncio.CancelledError:
                raise
            except Exception as e:  # noqa: BLE001
                log(f"发送异常：{type(e).__name__}: {e}")
                for _ in range(30):
                    if _shutdown_requested(started_at):
                        log("收到 WebUI 退出信号，发送器已停止")
                        return
                    await asyncio.sleep(1.0)
    finally:
        _clear_sender_pid()


def main() -> int:
    ap = argparse.ArgumentParser(description="piext 发送器（OneBot v11 WebSocket）")
    ap.add_argument("--once", action="store_true", help="只跑一轮")
    ap.add_argument("--dry-run", action="store_true", help="只打印不发")
    ap.add_argument("--say", type=str, default="", help="手动发一句到群")
    ap.add_argument("--group", type=int, default=0, help="配合 --say 指定群号")
    ap.add_argument("--user", type=int, default=0, help="配合 --say 指定私聊 QQ 号")
    args = ap.parse_args()

    if args.say:
        if args.user:
            asyncio.run(say(0, args.say, user=args.user))
            return 0
        if not args.group:
            print("--say 要配 --group 群号（老的 sender.groups 兜底已作废）")
            return 1
        asyncio.run(say(args.group, args.say))
        return 0

    if args.dry_run:
        n = asyncio.run(run_once(dry_run=True))
        print(f"dry-run 完成（入队 {n}）")
        return 0

    if args.once:
        n = asyncio.run(run_once(force=True))
        print(f"完成，发出 {n} 条")
        return 0

    try:
        asyncio.run(loop())
    except KeyboardInterrupt:
        log("已停止")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
