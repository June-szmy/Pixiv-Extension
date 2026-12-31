# -*- coding: utf-8 -*-
"""QQ 机器人多图库点播核心业务逻辑（解析、R18 守卫、先查后扣冷却、选图去重、sample 优先下载）。

面向 `piext_commands.py` 的极简胶水接入指南：
  1. `parse_booru_command(trigger, args_text, cfg)`：
     将触发词与参数解析为 `{action, site, rating_mode, query, trigger}`。
  2. `handle_booru_command(...)`：
     在 `piext_commands.py` 中注册 `"booru"` 处理器后，仅需透传：
       - `trigger=name`, `args_text=" ".join(args)`
       - `cfg=cfg`, `db_path=pw.DB_PATH`, `cache_dir=BASE_DIR / "Cache"`
       - `target_key=str(ctx.target_no)`, `user_id=ctx.user_id`
       - `is_private=(ctx.kind != "group")`, `is_admin=(ctx.user_id in admins)`
       - `send_text=ctx.say`
       - `send_image`: 接收 `(file_path, is_r18=..., blur=..., post=...)`，
         内部复用 `_blur_for_r18` 与 `_send_images_smart` 即可完成发图与模糊/撤回。
  3. `format_no_result_message(suggestions)`：
     将词库建议格式化为旧项目风格的中文 Top-3 纠错提示。
  4. `clear_recent_sent()`：
     清空进程内近期已发队列（主要用于测试隔离）。
"""
from __future__ import annotations

import asyncio
from collections import deque
from contextlib import asynccontextmanager
from pathlib import Path
import random
import re
import sqlite3
import time
from typing import Any, AsyncIterator, Awaitable, Callable
from urllib.parse import urlparse

import aiohttp
from PIL import Image

import piext_cmdcfg as cc
import piext_net as net
import piext_ratelimit as rl
import piext_templates as tpl
from . import (
    SITE_PROFILES,
    BooruError,
    default_ssl_context,
    get_provider_by_site,
    normalize_booru_config,
    normalize_rating,
    search_booru,
    tagdict,
)

# 触发词直连映射：trigger -> (site, rating_mode)
_DIRECT_TRIGGERS: dict[str, tuple[str, str]] = {
    "dan": ("danbooru", "normal"),
    "danbooru": ("danbooru", "normal"),
    "dans": ("danbooru", "safe"),
    "danboorus": ("danbooru", "safe"),
    "ds": ("danbooru", "safe"),
    "danr": ("danbooru", "r18"),
    "danboorur": ("danbooru", "r18"),
    "yande": ("yandere", "normal"),
    "yande.re": ("yandere", "normal"),
    "yandes": ("yandere", "safe"),
    "yande.safe": ("yandere", "safe"),
    "yandesafe": ("yandere", "safe"),
    "ys": ("yandere", "safe"),
    "yander": ("yandere", "r18"),
}

_RELOAD_TRIGGERS: frozenset[str] = frozenset({"boorutags", "重载词库"})

# `booru` / `搜站` 首词站点与分级后缀映射
_SITE_TOKEN_MAP: dict[str, tuple[str, str]] = {
    # danbooru
    "danbooru": ("danbooru", "normal"),
    "dan": ("danbooru", "normal"),
    "danboorus": ("danbooru", "safe"),
    "dans": ("danbooru", "safe"),
    "ds": ("danbooru", "safe"),
    "danboorur": ("danbooru", "r18"),
    "danr": ("danbooru", "r18"),
    # yandere
    "yandere": ("yandere", "normal"),
    "yande": ("yandere", "normal"),
    "yande.re": ("yandere", "normal"),
    "yanderes": ("yandere", "safe"),
    "yandes": ("yandere", "safe"),
    "yande.safe": ("yandere", "safe"),
    "yandesafe": ("yandere", "safe"),
    "ys": ("yandere", "safe"),
    "yanderer": ("yandere", "r18"),
    "yander": ("yandere", "r18"),
    # konachan
    "konachan": ("konachan", "normal"),
    "kona": ("konachan", "normal"),
    "konachans": ("konachan", "safe"),
    "konas": ("konachan", "safe"),
    "konachanr": ("konachan", "r18"),
    "konar": ("konachan", "r18"),
    # gelbooru
    "gelbooru": ("gelbooru", "normal"),
    "gel": ("gelbooru", "normal"),
    "gelboorus": ("gelbooru", "safe"),
    "gels": ("gelbooru", "safe"),
    "gelboorur": ("gelbooru", "r18"),
    "gelr": ("gelbooru", "r18"),
    # rule34
    "rule34": ("rule34", "normal"),
    "r34": ("rule34", "normal"),
    "rule34s": ("rule34", "safe"),
    "r34s": ("rule34", "safe"),
    "rule34r": ("rule34", "r18"),
    "r34r": ("rule34", "r18"),
    # safebooru
    "safebooru": ("safebooru", "normal"),
    "safe": ("safebooru", "normal"),
    "safeboorus": ("safebooru", "safe"),
    "safes": ("safebooru", "safe"),
    "safeboorur": ("safebooru", "r18"),
    "safer": ("safebooru", "r18"),
}

_VALID_IMG_EXTS: frozenset[str] = frozenset({".jpg", ".jpeg", ".png", ".webp", ".gif", ".bmp"})
_SAFE_ID_RE = re.compile(r"[^A-Za-z0-9_.-]+")

# 进程内轻量最近已发队列：按 (target_key, site) 记住最近 30 张 post_id
RECENT_SENT_MAXLEN = 30
_RECENT_SENT: dict[tuple[str, str], deque[str]] = {}

_RATELIMIT_DDL = """
CREATE TABLE IF NOT EXISTS cmd_cooldown (
    cmd     TEXT NOT NULL,
    target  TEXT NOT NULL,
    user    TEXT NOT NULL,
    last_at REAL NOT NULL,
    PRIMARY KEY (cmd, target, user)
);
CREATE TABLE IF NOT EXISTS cmd_usage (
    day     TEXT NOT NULL,
    cmd     TEXT NOT NULL,
    target  TEXT NOT NULL,
    user    TEXT NOT NULL,
    count   INTEGER NOT NULL DEFAULT 0,
    PRIMARY KEY (day, cmd, target, user)
);
"""


def clear_recent_sent() -> None:
    """清空进程内最近已发去重队列。"""
    _RECENT_SENT.clear()


def _pick_default_site(cfg: dict[str, Any] | None) -> str:
    bcfg = normalize_booru_config(cfg)
    cmd_b = cc.get_cmd_cfg(cfg, "booru")
    preferred = str(cmd_b.get("default_site") or "danbooru").strip().lower()
    sites = bcfg.get("sites") or {}
    if preferred in sites and sites[preferred].get("enabled"):
        return preferred
    for site_key in bcfg.get("recovery_order") or ():
        if site_key in sites and sites[site_key].get("enabled"):
            return site_key
    return preferred if preferred in SITE_PROFILES else "danbooru"


def parse_booru_command(
    trigger: str,
    args_text: str,
    cfg: dict[str, Any] | None = None,
) -> dict[str, Any]:
    """解析多图库点播触发词与参数。

    返回字段：
      - action: "search" | "reload_tags"
      - site: 规范化站点名（reload_tags 时为空串）
      - rating_mode: "normal" | "safe" | "r18"（reload_tags 时为空串）
      - query: 检索标签文本
      - trigger: 归一化触发词
    """
    trig = (trigger or "").strip().lower()
    raw_args = (args_text or "").strip()

    if trig in _RELOAD_TRIGGERS:
        return {
            "action": "reload_tags",
            "site": "",
            "rating_mode": "",
            "query": "",
            "trigger": trig,
        }

    if trig in _DIRECT_TRIGGERS:
        site, rating_mode = _DIRECT_TRIGGERS[trig]
        return {
            "action": "search",
            "site": site,
            "rating_mode": rating_mode,
            "query": raw_args,
            "trigger": trig,
        }

    # `booru` / `搜站` 或自定义别名：先判断首词是否为站点/带分级后缀
    if raw_args:
        parts = raw_args.split(None, 1)
        head = parts[0].strip().lower()
        if head in _SITE_TOKEN_MAP:
            site, rating_mode = _SITE_TOKEN_MAP[head]
            rest = parts[1].strip() if len(parts) > 1 else ""
            return {
                "action": "search",
                "site": site,
                "rating_mode": rating_mode,
                "query": rest,
                "trigger": trig,
            }

    return {
        "action": "search",
        "site": _pick_default_site(cfg),
        "rating_mode": "normal",
        "query": raw_args,
        "trigger": trig,
    }


def _resolve_effective_cmd_cfg(
    cfg: dict[str, Any] | None,
    cmd_cfg: dict[str, Any] | None,
    *,
    target_key: str | int,
    is_private: bool,
) -> dict[str, Any]:
    if cmd_cfg is None:
        return cc.effective_cfg(cfg, "booru", target_key=target_key, is_private=is_private)
    if isinstance(cmd_cfg, dict) and ("commands" in cmd_cfg or "booru_cmd" in cmd_cfg):
        return cc.effective_cfg(cmd_cfg, "booru", target_key=target_key, is_private=is_private)
    # 传入独立的 booru 指令配置 dict（可能带 overrides）
    return cc.effective_cfg({"booru_cmd": cmd_cfg}, "booru", target_key=target_key, is_private=is_private)


def _ratelimit_exempt(
    cfg: dict[str, Any] | None,
    *,
    target_key: str | int,
    is_private: bool,
    is_admin: bool,
) -> bool:
    if is_admin:
        return True
    rc = rl.cfg_of(cfg or {})
    if not rc.get("enabled", True):
        return True
    if is_private and rc.get("private_unlimited", True):
        return True
    if rc.get("scope") == "custom":
        groups = {str(g) for g in (rc.get("unlimited_groups") or [])}
        tk = str(target_key)
        tail = tk.split(":", 1)[1] if ":" in tk else tk
        if tk in groups or tail in groups:
            return True
    return False


def _ratelimit_params(cfg: dict[str, Any] | None, eff_cmd: dict[str, Any]) -> tuple[float, int]:
    cooldown_sec = max(0.0, float(eff_cmd.get("cooldown_sec", 10) or 0))
    daily_limit = max(0, int(eff_cmd.get("daily_limit", 0) or 0))
    raw_rl = (cfg or {}).get("ratelimit")
    if isinstance(raw_rl, dict) and isinstance(raw_rl.get("booru"), dict):
        rl_b = raw_rl["booru"]
        raw_cmd_b, _ = cc._extract_raw_booru_cmd(cfg)
        if "cooldown_sec" not in raw_cmd_b and "cooldown_seconds" in rl_b:
            cooldown_sec = max(0.0, float(rl_b.get("cooldown_seconds") or 0))
        if "daily_limit" not in raw_cmd_b and "daily_limit" in rl_b:
            daily_limit = max(0, int(rl_b.get("daily_limit") or 0))
    return cooldown_sec, daily_limit


def _open_db(db_path: Path) -> sqlite3.Connection:
    db_path.parent.mkdir(parents=True, exist_ok=True)
    conn = sqlite3.connect(str(db_path), timeout=30)
    conn.row_factory = sqlite3.Row
    return conn


def _check_ratelimit(
    db_path: Path,
    cfg: dict[str, Any] | None,
    eff_cmd: dict[str, Any],
    *,
    target_key: str | int,
    user_id: str | int,
    is_private: bool,
    is_admin: bool,
) -> tuple[bool, str]:
    """只读检查冷却与日限，绝不扣减。"""
    if _ratelimit_exempt(cfg, target_key=target_key, is_private=is_private, is_admin=is_admin):
        return True, ""
    cooldown_sec, daily_limit = _ratelimit_params(cfg, eff_cmd)
    if cooldown_sec <= 0 and daily_limit <= 0:
        return True, ""
    if not db_path.is_file():
        return True, ""

    now = time.time()
    day = time.strftime("%Y-%m-%d")
    t_str = str(target_key)
    u_str = str(user_id)

    conn = _open_db(db_path)
    try:
        if cooldown_sec > 0:
            try:
                row = conn.execute(
                    "SELECT last_at FROM cmd_cooldown WHERE cmd=? AND target=? AND user=?",
                    ("booru", t_str, u_str),
                ).fetchone()
            except sqlite3.OperationalError:
                row = None
            if row is not None:
                left = cooldown_sec - (now - float(row["last_at"]))
                if left > 0:
                    return False, f"冷却中，还有 {int(left) + 1} 秒"

        if daily_limit > 0:
            try:
                used = conn.execute(
                    "SELECT count FROM cmd_usage WHERE day=? AND cmd=? AND target=? AND user=?",
                    (day, "booru", t_str, u_str),
                ).fetchone()
            except sqlite3.OperationalError:
                used = None
            used_n = int(used["count"]) if used is not None else 0
            if used_n >= daily_limit:
                return False, f"今天的 {daily_limit} 次用完了（booru）"
    finally:
        conn.close()
    return True, ""


def _record_ratelimit(
    db_path: Path,
    cfg: dict[str, Any] | None,
    *,
    target_key: str | int,
    user_id: str | int,
    is_private: bool,
    is_admin: bool,
) -> None:
    """在图片下载校验成功、准备发送前正式扣减冷却与日限。"""
    if _ratelimit_exempt(cfg, target_key=target_key, is_private=is_private, is_admin=is_admin):
        return
    now = time.time()
    day = time.strftime("%Y-%m-%d")
    t_str = str(target_key)
    u_str = str(user_id)

    conn = _open_db(db_path)
    try:
        conn.executescript(_RATELIMIT_DDL)
        conn.execute(
            "INSERT INTO cmd_cooldown(cmd, target, user, last_at) VALUES(?,?,?,?) "
            "ON CONFLICT(cmd, target, user) DO UPDATE SET last_at=excluded.last_at",
            ("booru", t_str, u_str, now),
        )
        conn.execute(
            "INSERT INTO cmd_usage(day, cmd, target, user, count) VALUES(?,?,?,?,1) "
            "ON CONFLICT(day, cmd, target, user) DO UPDATE SET count=count+1",
            (day, "booru", t_str, u_str),
        )
        conn.commit()
    finally:
        conn.close()


def _load_ban_and_sugar(db_path: Path) -> tuple[set[str], dict[str, str]]:
    if not db_path.is_file():
        return set(), {}
    conn = _open_db(db_path)
    try:
        bans: set[str] = set()
        sugars: dict[str, str] = {}
        try:
            for r in conn.execute("SELECT tag FROM ban_tag"):
                t = str(r["tag"] or "").strip()
                if t:
                    bans.add(t)
        except sqlite3.DatabaseError:
            pass
        try:
            for r in conn.execute("SELECT keyword, bind_tags FROM sugar_tag"):
                k = str(r["keyword"] or "").strip()
                v = str(r["bind_tags"] or "").strip()
                if k and v:
                    sugars[k] = v
        except sqlite3.DatabaseError:
            pass
        return bans, sugars
    finally:
        conn.close()


def format_no_result_message(suggestions: list[dict[str, Any]] | None) -> str:
    """将零结果候选建议格式化为中文纠错提示（Top-3）。"""
    labels: list[str] = []
    for item in (suggestions or [])[:3]:
        if not isinstance(item, dict):
            continue
        name = str(item.get("name") or "").strip()
        zh_raw = str(item.get("zh_name") or "").strip()
        zh_first = zh_raw.split("|", 1)[0].strip() if zh_raw else ""
        if zh_first and name:
            label = f"{zh_first}({name})"
        elif zh_first:
            label = zh_first
        elif name:
            label = name
        else:
            continue
        if label not in labels:
            labels.append(label)
    if labels:
        return f"未找到相关图片，你要找的是否 [{'、'.join(labels)}] ？"
    return "未找到相关图片"


def _url_ext(url: str) -> str:
    path = urlparse(url).path or ""
    ext = Path(path).suffix.lower()
    if ext in _VALID_IMG_EXTS:
        return ext
    return ".jpg"


def _safe_post_id(post_id: Any) -> str:
    cleaned = _SAFE_ID_RE.sub("_", str(post_id or "").strip()).strip("_")
    return cleaned or "unknown"


def _verify_image_file(path: Path) -> bool:
    """用 Pillow 验证落盘文件为可读真图（避免坏图或 HTML 误存）。"""
    if not path.is_file() or path.stat().st_size <= 0:
        return False
    try:
        with Image.open(path) as img:
            img.verify()
        return True
    except Exception:
        return False


def _pick_post(posts: list[dict[str, Any]], *, target_key: str | int, site: str) -> dict[str, Any] | None:
    usable = [
        p for p in posts
        if isinstance(p, dict) and ((p.get("sample_url") or "").strip() or (p.get("file_url") or "").strip())
    ]
    if not usable:
        return None
    key = (str(target_key), site)
    recent = set(_RECENT_SENT.get(key) or ())
    fresh = [p for p in usable if str(p.get("post_id") or "") not in recent]
    pool = fresh if fresh else usable
    return random.choice(pool)


def _remember_sent(target_key: str | int, site: str, post_id: str) -> None:
    key = (str(target_key), site)
    q = _RECENT_SENT.get(key)
    if q is None:
        q = deque(maxlen=RECENT_SENT_MAXLEN)
        _RECENT_SENT[key] = q
    if post_id:
        q.append(post_id)


@asynccontextmanager
async def _acquire_http_session(
    session: aiohttp.ClientSession | None,
) -> AsyncIterator[aiohttp.ClientSession]:
    if session is not None and not session.closed:
        yield session
        return
    timeout = aiohttp.ClientTimeout(total=30.0)
    connector = aiohttp.TCPConnector(ssl=default_ssl_context())
    async with aiohttp.ClientSession(timeout=timeout, connector=connector) as temp:
        yield temp


async def _download_with_cache(
    provider: Any,
    post: dict[str, Any],
    *,
    site: str,
    cache_dir: Path,
) -> tuple[Path | None, str, bool]:
    """sample_url 优先（回退 file_url）下载并验真图；命中健康缓存直接复用。"""
    sample_url = str(post.get("sample_url") or "").strip()
    file_url = str(post.get("file_url") or "").strip()
    candidates: list[str] = []
    if sample_url:
        candidates.append(sample_url)
    if file_url and file_url not in candidates:
        candidates.append(file_url)
    if not candidates:
        return None, "", False

    booru_cache = cache_dir / "booru"
    pid = _safe_post_id(post.get("post_id"))

    # 先检查首选 URL 对应缓存是否已存在且健康
    first_ext = _url_ext(candidates[0])
    first_path = booru_cache / f"{site}_{pid}{first_ext}"
    if await asyncio.to_thread(_verify_image_file, first_path):
        return first_path, candidates[0], True

    for url in candidates:
        ext = _url_ext(url)
        dest_path = booru_cache / f"{site}_{pid}{ext}"
        if await asyncio.to_thread(_verify_image_file, dest_path):
            return dest_path, url, True
        try:
            await provider.download_file(url, dest_path)
        except Exception:
            dest_path.unlink(missing_ok=True)
            continue
        if await asyncio.to_thread(_verify_image_file, dest_path):
            return dest_path, url, False
        dest_path.unlink(missing_ok=True)

    return None, "", False


def _render_booru_caption(cfg: dict[str, Any] | None, post: dict[str, Any]) -> str:
    if not tpl.is_on(cfg or {}, "booru_result"):
        return ""
    templates = tpl.load_templates(cfg or {})
    raw_tpl = templates.get("booru_result") or ""
    if not raw_tpl.strip():
        return ""
    artists = post.get("artist_names") or []
    artist_str = ", ".join(str(a) for a in artists if a)
    tags_str = tpl.fmt_tags(post.get("tags") or [], tpl.tags_limit(cfg or {}))
    return tpl.render(
        raw_tpl,
        {
            "Site": str(post.get("site") or ""),
            "PostId": str(post.get("post_id") or ""),
            "Artist": artist_str,
            "Rating": str(post.get("rating") or ""),
            "Score": post.get("score") if post.get("score") is not None else 0,
            "Tags": tags_str,
            "Url": str(post.get("post_url") or ""),
        },
    )


async def handle_booru_command(
    *,
    trigger: str,
    args_text: str,
    cfg: dict[str, Any],
    db_path: Path | str,
    cache_dir: Path | str,
    target_key: str | int,
    user_id: str | int,
    is_private: bool,
    is_admin: bool,
    send_text: Callable[[str], Awaitable[Any]],
    send_image: Callable[..., Awaitable[Any]],
    cmd_cfg: dict[str, Any] | None = None,
    tag_db_path: Path | str | None = None,
    session: aiohttp.ClientSession | None = None,
    proxy: str | None = None,
) -> dict[str, Any]:
    """执行 QQ 多图库点播或词库重载指令。"""
    bcfg = normalize_booru_config(cfg)
    parsed = parse_booru_command(trigger, args_text, cfg)

    # 1. 重载词库：仅超管可用，异步线程池执行不阻塞事件循环
    if parsed["action"] == "reload_tags":
        if not is_admin:
            await send_text("该指令仅超级管理员可用")
            return {"ok": False, "action": "reload_tags", "reason": "admin_only"}
        csv_paths = bcfg.get("tag_csv_paths") or None
        stats = await asyncio.to_thread(
            tagdict.rebuild_tag_db,
            db_path=tag_db_path,
            csv_paths=csv_paths,
        )
        await send_text(
            f"词库重建完成：共 {stats['entries']} 条词条"
            f"（Danbooru {stats['danbooru_entries']} / Yande.re {stats['yandere_entries']}），"
            f"{stats['aliases']} 条别名"
        )
        return {"ok": True, "action": "reload_tags", "stats": stats}

    # 2. 校验 booru 总开关、指令开关与目标站点开关
    eff_cmd = _resolve_effective_cmd_cfg(cfg, cmd_cfg, target_key=target_key, is_private=is_private)
    if not bcfg.get("enabled", True) or not eff_cmd.get("enabled", True):
        await send_text("多图库点播功能未开启")
        return {"ok": False, "action": "search", "reason": "disabled"}

    site = parsed["site"]
    site_cfg = (bcfg.get("sites") or {}).get(site)
    if not site_cfg:
        await send_text(f"不支持的图库站点：{site}")
        return {"ok": False, "action": "search", "reason": "unsupported_site", "site": site}
    if not site_cfg.get("enabled", False):
        label = SITE_PROFILES.get(site, {}).get("label", site)
        await send_text(f"站点 {label} 未开启")
        return {"ok": False, "action": "search", "reason": "site_disabled", "site": site}

    # 3. 群级 R18 权限守卫
    allow_r18 = bool(eff_cmd.get("allow_r18", False))
    r18_blur = bool(eff_cmd.get("r18_blur", not is_private))
    r18_send_image = bool(eff_cmd.get("r18_send_image", True))
    q_as_r18 = bool(bcfg.get("q_as_r18", True))

    req_rating_mode = parsed["rating_mode"]
    if req_rating_mode == "r18" and not allow_r18:
        await send_text("当前会话未开启 R18" if is_private else "本群未开启 R18")
        return {"ok": False, "action": "search", "reason": "r18_forbidden", "site": site}

    if req_rating_mode == "normal" and not allow_r18 and q_as_r18:
        effective_rating_mode = "safe"
    else:
        effective_rating_mode = req_rating_mode

    # 4. 持久化冷却与日限只读检查（先查后扣）
    db_file = Path(db_path)
    ok_rl, why_rl = _check_ratelimit(
        db_file,
        cfg,
        eff_cmd,
        target_key=target_key,
        user_id=user_id,
        is_private=is_private,
        is_admin=is_admin,
    )
    if not ok_rl:
        await send_text(why_rl)
        return {"ok": False, "action": "search", "reason": "ratelimited", "message": why_rl}

    # 5. 读 ban_tag / sugar_tag，执行检索、去重选图与 sample_url 优先下载
    ban_tags, sugar_map = _load_ban_and_sugar(db_file)
    eff_proxy = proxy if proxy is not None else net.proxy_for(cfg, "booru")

    async with _acquire_http_session(session) as http_session:
        try:
            search_res = await search_booru(
                None,
                cfg,
                site=site,
                query=parsed["query"],
                rating_mode=effective_rating_mode,
                ban_tags=ban_tags,
                sugar_map=sugar_map,
                tag_db_path=tag_db_path,
                session=http_session,
                proxy=eff_proxy,
            )
        except BooruError as exc:
            await send_text(f"检索失败：{exc.message}")
            return {
                "ok": False,
                "action": "search",
                "reason": "search_error",
                "site": site,
                "error": str(exc),
            }
        except Exception as exc:  # noqa: BLE001
            await send_text(f"检索失败：{type(exc).__name__}")
            return {
                "ok": False,
                "action": "search",
                "reason": "search_error",
                "site": site,
                "error": str(exc),
            }

        posts = search_res.get("posts") or []
        if not posts:
            suggestions = search_res.get("suggestions") or []
            msg = format_no_result_message(suggestions)
            await send_text(msg)
            return {
                "ok": False,
                "action": "search",
                "reason": "no_results",
                "site": site,
                "rating_mode": effective_rating_mode,
                "suggestions": suggestions[:3],
            }

        picked = _pick_post(posts, target_key=target_key, site=site)
        if picked is None:
            await send_text("未找到相关图片")
            return {
                "ok": False,
                "action": "search",
                "reason": "no_results",
                "site": site,
                "rating_mode": effective_rating_mode,
                "suggestions": [],
            }

        provider = get_provider_by_site(cfg, site, session=http_session, proxy=eff_proxy)
        if provider is None:
            await send_text(f"不支持的图库站点：{site}")
            return {"ok": False, "action": "search", "reason": "unsupported_site", "site": site}

        file_path, chosen_url, reused_cache = await _download_with_cache(
            provider,
            picked,
            site=site,
            cache_dir=Path(cache_dir),
        )
        if file_path is None:
            await send_text("图片下载失败，请稍后再试")
            return {
                "ok": False,
                "action": "search",
                "reason": "download_failed",
                "site": site,
                "post": picked,
            }

    # 下载并验真图成功，准备发送前才扣减冷却与日限，并写入最近已发队列
    post_rating = normalize_rating(picked.get("rating"))
    is_r18 = (post_rating == "e") or (q_as_r18 and post_rating == "q")
    blur = bool(is_r18 and r18_blur)

    _record_ratelimit(
        db_file,
        cfg,
        target_key=target_key,
        user_id=user_id,
        is_private=is_private,
        is_admin=is_admin,
    )
    _remember_sent(target_key, site, str(picked.get("post_id") or ""))

    caption = _render_booru_caption(cfg, picked)
    if caption:
        await send_text(caption)

    if is_r18 and not r18_send_image:
        fallback_txt = str(picked.get("post_url") or f"{site} #{picked.get('post_id') or ''}").strip()
        if fallback_txt and not caption:
            await send_text(fallback_txt)
    else:
        await send_image(file_path, is_r18=is_r18, blur=blur, post=picked)

    return {
        "ok": True,
        "action": "search",
        "site": site,
        "rating_mode": effective_rating_mode,
        "post": picked,
        "file_path": str(file_path),
        "download_url": chosen_url,
        "cached": reused_cache,
        "is_r18": is_r18,
        "blur": blur,
    }


__all__ = [
    "RECENT_SENT_MAXLEN",
    "clear_recent_sent",
    "format_no_result_message",
    "handle_booru_command",
    "parse_booru_command",
]
