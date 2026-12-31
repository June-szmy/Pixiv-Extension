"""Phase 4 L3：SauceNAO 反向识图兜底的本地缓存、日配额与帖子链接解析。"""
from __future__ import annotations

import asyncio
from dataclasses import dataclass
from datetime import datetime, timedelta, timezone
import inspect
import json
import re
import time
from typing import Any, Awaitable, Callable
from urllib.parse import parse_qs, urlparse
import weakref

SAUCE_RECOVERY_MASK = 0x01001260
DEFAULT_RECOVERY_DAILY_LIMIT = 50
RECOVERY_NUMRES = 10
DEFAULT_CACHE_TTL_SEC = 30 * 86400
EMPTY_CACHE_TTL_SEC = 7 * 86400

_LOOP_LOCKS: weakref.WeakKeyDictionary[asyncio.AbstractEventLoop, asyncio.Lock] = (
    weakref.WeakKeyDictionary()
)
_INFLIGHT_BY_DAY: dict[str, int] = {}


def _loop_lock() -> asyncio.Lock:
    loop = asyncio.get_running_loop()
    lock = _LOOP_LOCKS.get(loop)
    if lock is None:
        lock = asyncio.Lock()
        _LOOP_LOCKS[loop] = lock
    return lock

_TZ_SHANGHAI = timezone(timedelta(hours=8))

_SITE_BY_HOST: dict[str, str] = {
    "danbooru.donmai.us": "danbooru",
    "yande.re": "yandere",
    "konachan.com": "konachan",
    "konachan.net": "konachan",
    "gelbooru.com": "gelbooru",
    "rule34.xxx": "rule34",
    "api.rule34.xxx": "rule34",
    "safebooru.org": "safebooru",
}

_DANBOORU_POST_RE = re.compile(r"^/(?:posts?|post/show)/(\d+)(?:/|$)", re.IGNORECASE)
_MOEBOORU_POST_RE = re.compile(r"^/post/show/(\d+)(?:/|$)", re.IGNORECASE)
_GELBOORU_ID_RE = re.compile(r"^\d+$")


@dataclass
class SauceOutcome:
    """一次 L3 兜底查找的结果与配额信息。"""

    status: str  # "ok" | "skipped" | "error"
    result: dict[str, Any] | None = None
    reason: str = ""
    cached: bool = False
    used_today: int = 0
    daily_limit: int = DEFAULT_RECOVERY_DAILY_LIMIT
    retry_after: float = 0.0
    transient: bool = False


def _coerce_now(now: Any = None) -> float:
    if now is None:
        return time.time()
    if isinstance(now, datetime):
        if now.tzinfo is None:
            now = now.replace(tzinfo=_TZ_SHANGHAI)
        return now.timestamp()
    try:
        return float(now)
    except (TypeError, ValueError):
        return time.time()


def _day_and_ts(now: Any = None) -> tuple[str, int]:
    ts = _coerce_now(now)
    day = datetime.fromtimestamp(ts, _TZ_SHANGHAI).strftime("%Y-%m-%d")
    return day, int(ts)


def _load_sauce_cfg(cfg: dict[str, Any] | None) -> dict[str, Any]:
    import piext_sauce as sauce

    return sauce.load_cfg(cfg or {})


def parse_booru_link(url: str) -> tuple[str, int] | None:
    """识别 6 个已接入站的帖子 URL，返回 (site, post_id)；无法识别返回 None。"""
    raw = str(url or "").strip()
    if not raw:
        return None
    if raw.startswith("//"):
        raw = "https:" + raw
    try:
        parsed = urlparse(raw)
    except ValueError:
        return None
    if parsed.scheme not in ("http", "https"):
        return None
    host = (parsed.hostname or "").strip().lower().rstrip(".")
    if host.startswith("www."):
        host = host[4:]
    site = _SITE_BY_HOST.get(host)
    if not site:
        return None
    path = parsed.path or ""

    if site == "danbooru":
        m = _DANBOORU_POST_RE.match(path)
        if not m:
            return None
        post_id = int(m.group(1))
        return (site, post_id) if post_id > 0 else None

    if site in ("yandere", "konachan"):
        m = _MOEBOORU_POST_RE.match(path)
        if not m:
            return None
        post_id = int(m.group(1))
        return (site, post_id) if post_id > 0 else None

    # Gelbooru 系：?page=post&s=view&id=123
    if site in ("gelbooru", "rule34", "safebooru"):
        query = parse_qs(parsed.query, keep_blank_values=True)
        page_vals = [str(v).strip().lower() for v in query.get("page", [])]
        s_vals = [str(v).strip().lower() for v in query.get("s", [])]
        id_vals = [str(v).strip() for v in query.get("id", [])]
        if "post" not in page_vals or "view" not in s_vals or not id_vals:
            return None
        id_raw = id_vals[0]
        if not _GELBOORU_ID_RE.match(id_raw):
            return None
        post_id = int(id_raw)
        return (site, post_id) if post_id > 0 else None
    return None


def get_quota_snapshot(conn: Any, cfg: dict[str, Any], now: Any = None) -> dict[str, Any]:
    """读取当日 L3 配额使用情况（Asia/Shanghai 日期），给接口/状态展示用。"""
    day, _ts = _day_and_ts(now)
    sc = _load_sauce_cfg(cfg)
    try:
        limit = int(sc.get("recovery_daily_limit", DEFAULT_RECOVERY_DAILY_LIMIT))
    except (TypeError, ValueError):
        limit = DEFAULT_RECOVERY_DAILY_LIMIT
    used = 0
    try:
        row = conn.execute(
            "SELECT used FROM sauce_recovery_usage WHERE day=?",
            (day,),
        ).fetchone()
        if row is not None:
            used = max(0, int(row[0] or 0))
    except Exception:  # noqa: BLE001
        used = 0
    return {
        "day": day,
        "used_today": used,
        "daily_limit": limit,
        "remaining": max(0, limit - used),
    }


def _read_cached_result(
    conn: Any,
    cache_key: str,
    *,
    now_ts: int | None = None,
    ttl_sec: int | None = None,
) -> dict[str, Any] | None:
    if not cache_key:
        return None
    try:
        row = conn.execute(
            "SELECT result_json, fetched_at FROM sauce_recovery_cache WHERE cache_key=?",
            (cache_key,),
        ).fetchone()
    except Exception:  # noqa: BLE001
        return None
    if row is None:
        return None
    try:
        data = json.loads(row[0] or "{}")
    except (TypeError, ValueError):
        return None
    if not isinstance(data, dict) or not data:
        return None
    try:
        fetched_at = int(row[1] or 0)
    except (TypeError, ValueError):
        fetched_at = 0
    if ttl_sec is not None:
        effective_ttl = int(ttl_sec)
    elif not data.get("hits"):
        effective_ttl = EMPTY_CACHE_TTL_SEC
    else:
        effective_ttl = DEFAULT_CACHE_TTL_SEC
    if now_ts is not None and fetched_at > 0 and (now_ts - fetched_at) > effective_ttl:
        return None
    return data


async def lookup_sauce_with_cache(
    cfg: dict[str, Any],
    conn: Any,
    image_jpeg: bytes,
    proxy: str | None,
    cache_key: str,
    *,
    now: Any = None,
    searcher: Callable[[], Awaitable[dict[str, Any]]] | None = None,
    conn_factory: Callable[[], Any] | None = None,
    image_loader: Callable[[], Any] | None = None,
    force_refresh: bool = False,
    cache_ttl_sec: int | None = None,
    wait_rate_limit: bool = False,
    stop_check: Callable[[], bool] | None = None,
    max_rate_wait: float = 35.0,
) -> SauceOutcome:
    """执行一次带缓存与日配额熔断的 L3 SauceNAO 查找。"""
    sc = _load_sauce_cfg(cfg)
    try:
        limit = int(sc.get("recovery_daily_limit", DEFAULT_RECOVERY_DAILY_LIMIT))
    except (TypeError, ValueError):
        limit = DEFAULT_RECOVERY_DAILY_LIMIT
    day, ts = _day_and_ts(now)
    key = str(cache_key or "").strip()

    def _with_conn(fn: Callable[[Any], Any]) -> Any:
        if conn_factory is not None:
            c = conn_factory()
            try:
                return fn(c)
            finally:
                try:
                    c.close()
                except Exception:  # noqa: BLE001
                    pass
        return fn(conn)

    def _read_used(c: Any) -> int:
        snap = get_quota_snapshot(c, cfg, now=now)
        return int(snap.get("used_today", 0))

    if not sc.get("enabled"):
        used = _with_conn(_read_used)
        return SauceOutcome(
            status="skipped",
            reason="SauceNAO 未启用（WebUI 的「以图搜图」页）",
            used_today=used,
            daily_limit=limit,
        )
    if not sc.get("api_key"):
        used = _with_conn(_read_used)
        return SauceOutcome(
            status="skipped",
            reason="未配置 SauceNAO API Key",
            used_today=used,
            daily_limit=limit,
        )
    if limit <= 0:
        used = _with_conn(_read_used)
        return SauceOutcome(
            status="skipped",
            reason=f"SauceNAO 每日兜底上限为 0（已禁用 L3，已用/上限 {used}/{limit}）",
            used_today=used,
            daily_limit=limit,
        )

    lock = _loop_lock()
    async with lock:
        used = _with_conn(_read_used)
        if not force_refresh:
            # 缓存优先：即使当日配额用完也允许复用，不重复消耗额度。
            cached = _with_conn(
                lambda c: _read_cached_result(
                    c, key, now_ts=ts, ttl_sec=cache_ttl_sec
                )
            )
            if cached is not None:
                return SauceOutcome(
                    status="ok",
                    result=cached,
                    reason="命中 SauceNAO 缓存，未消耗额度",
                    cached=True,
                    used_today=used,
                    daily_limit=limit,
                )

        inflight = _INFLIGHT_BY_DAY.get(day, 0)
        if used + inflight >= limit:
            return SauceOutcome(
                status="skipped",
                reason=f"SauceNAO 每日兜底额度已用完（已用/上限 {used}/{limit}），跳过 L3",
                used_today=used,
                daily_limit=limit,
            )

        if not image_jpeg and image_loader is None:
            return SauceOutcome(
                status="skipped",
                reason="没有可送检的本地健康图片",
                used_today=used,
                daily_limit=limit,
            )

        _INFLIGHT_BY_DAY[day] = inflight + 1

    try:
        if not image_jpeg and image_loader is not None:
            try:
                loader_res = image_loader()
                if inspect.isawaitable(loader_res):
                    loader_res = await loader_res
                image_jpeg = bytes(loader_res) if loader_res else b""
            except Exception as exc:  # noqa: BLE001
                msg = str(exc).strip() or type(exc).__name__
                return SauceOutcome(
                    status="skipped",
                    reason=f"读取本地送检图片失败：{msg}",
                    used_today=used,
                    daily_limit=limit,
                )
            if not image_jpeg:
                return SauceOutcome(
                    status="skipped",
                    reason="没有可送检的本地健康图片",
                    used_today=used,
                    daily_limit=limit,
                )

        import piext_sauce as sauce

        result: Any = None
        for attempt in range(3):
            try:
                if searcher is None:
                    result = await sauce.search(
                        cfg,
                        image_jpeg,
                        proxy,
                        dbmask=SAUCE_RECOVERY_MASK,
                        numres=RECOVERY_NUMRES,
                        dedupe_by_pixiv=False,
                    )
                else:
                    result = await searcher()
                break
            except sauce.RateLimited as exc:
                retry_after = max(0.0, float(getattr(exc, "wait", 0.0) or 0.0))
                if wait_rate_limit and attempt < 2:
                    wait_s = min(float(max_rate_wait), retry_after + 0.3)
                    remaining = max(0.0, wait_s)
                    while remaining > 0:
                        if stop_check is not None and stop_check():
                            return SauceOutcome(
                                status="skipped",
                                reason="批量任务已停止，跳过 SauceNAO 等待",
                                used_today=used,
                                daily_limit=limit,
                                transient=True,
                            )
                        step = min(0.5, remaining)
                        await asyncio.sleep(step)
                        remaining -= step
                        if stop_check is not None and stop_check():
                            return SauceOutcome(
                                status="skipped",
                                reason="批量任务已停止，跳过 SauceNAO 等待",
                                used_today=used,
                                daily_limit=limit,
                                transient=True,
                            )
                    if stop_check is not None and stop_check():
                        return SauceOutcome(
                            status="skipped",
                            reason="批量任务已停止，跳过 SauceNAO 等待",
                            used_today=used,
                            daily_limit=limit,
                            transient=True,
                        )
                    continue
                return SauceOutcome(
                    status="error",
                    reason=f"SauceNAO 触发限速：{exc}",
                    used_today=used,
                    daily_limit=limit,
                    retry_after=retry_after,
                    transient=True,
                )
            except Exception as exc:  # noqa: BLE001
                msg = str(exc).strip() or type(exc).__name__
                transient = not ("API Key 被拒" in msg or "HTTP 403" in msg)
                return SauceOutcome(
                    status="error",
                    reason=f"SauceNAO 检索失败：{msg}",
                    used_today=used,
                    daily_limit=limit,
                    transient=transient,
                )

        if not isinstance(result, dict):
            return SauceOutcome(
                status="error",
                reason="SauceNAO 返回结构异常",
                used_today=used,
                daily_limit=limit,
                transient=True,
            )

        def _persist(c: Any) -> int:
            try:
                if key:
                    c.execute(
                        "INSERT INTO sauce_recovery_cache(cache_key, result_json, fetched_at) "
                        "VALUES(?,?,?) ON CONFLICT(cache_key) DO UPDATE SET "
                        "result_json=excluded.result_json, fetched_at=excluded.fetched_at",
                        (key, json.dumps(result, ensure_ascii=False), ts),
                    )
                c.execute(
                    "INSERT INTO sauce_recovery_usage(day, used, updated_at) VALUES(?, 1, ?) "
                    "ON CONFLICT(day) DO UPDATE SET used = used + 1, "
                    "updated_at = excluded.updated_at",
                    (day, ts),
                )
                row = c.execute(
                    "SELECT used FROM sauce_recovery_usage WHERE day=?",
                    (day,),
                ).fetchone()
                c.commit()
                if row is not None:
                    return max(0, int(row[0] or 0))
            except Exception:  # noqa: BLE001
                try:
                    c.rollback()
                except Exception:  # noqa: BLE001
                    pass
            return used + 1

        async with lock:
            new_used = _with_conn(_persist)

        return SauceOutcome(
            status="ok",
            result=result,
            reason="",
            cached=False,
            used_today=new_used,
            daily_limit=limit,
        )
    finally:
        async with lock:
            cur = _INFLIGHT_BY_DAY.get(day, 0) - 1
            if cur <= 0:
                _INFLIGHT_BY_DAY.pop(day, None)
            else:
                _INFLIGHT_BY_DAY[day] = cur
