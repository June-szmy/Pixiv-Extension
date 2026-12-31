"""piext_sauce.py —— SauceNAO 以图搜图

接口（官方 search-api）：
    POST https://saucenao.com/search.php
      query: api_key / output_type=2 / numres(1~40) / minsim(0~100) / db=999 / hide=0
      body : multipart 的 file=<图片>
    返回 JSON：
      header  { status, account_type, short_limit, short_remaining,
                long_limit, long_remaining, results_returned, ... }
      results [{ header: { similarity, index_id, index_name },
                 data:   { title, pixiv_id, member_name, member_id, ext_urls } }]

这里拆成三层：
    parse_response() 纯函数，吃 dict 吐结构化结果（单测用录制的 fixture）
    search()         发请求，处理 key/限速/超时/状态码
    render()         变成群里那条文字
"""

from __future__ import annotations

import json
import re
import time
from typing import Any
from urllib.parse import urlencode

import aiohttp

SEARCH_URL = "https://saucenao.com/search.php"
UA = (
    "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 "
    "(KHTML, like Gecko) Chrome/137.0.0.0 Safari/537.36"
)

DEFAULT_CFG: dict[str, Any] = {
    "enabled": False,
    "api_key": "",
    "min_similarity": 70,
    "numres": 3,
    "db": 999,
    "timeout": 20,
    "pixiv_first": True,
    "recovery_daily_limit": 50,
}

# 免费档：30 秒 4 次。真实值以返回的 short_limit 为准，这里只是本地保险。
RATE_LIMIT = 4
RATE_WINDOW = 30.0


class SauceError(Exception):
    """搜图失败。message 直接能回给群里。"""


class RateLimited(SauceError):
    def __init__(self, wait: float):
        super().__init__(f"搜得太快了，{int(wait) + 1} 秒后再试")
        self.wait = wait


def load_cfg(cfg: dict[str, Any]) -> dict[str, Any]:
    raw = cfg.get("saucenao") or {}
    out = dict(DEFAULT_CFG)
    if isinstance(raw, dict):
        out.update({k: raw[k] for k in DEFAULT_CFG if k in raw})
    try:
        out["min_similarity"] = max(0, min(100, int(float(out["min_similarity"]))))
    except (TypeError, ValueError):
        out["min_similarity"] = 70
    try:
        out["numres"] = max(1, min(10, int(float(out["numres"]))))
    except (TypeError, ValueError):
        out["numres"] = 3
    try:
        out["db"] = max(0, min(999, int(float(out["db"]))))
    except (TypeError, ValueError):
        out["db"] = 999
    try:
        out["timeout"] = max(5, min(60, int(float(out["timeout"]))))
    except (TypeError, ValueError):
        out["timeout"] = 20
    try:
        out["recovery_daily_limit"] = max(
            0, min(1000, int(float(out["recovery_daily_limit"])))
        )
    except (TypeError, ValueError):
        out["recovery_daily_limit"] = 50
    out["pixiv_first"] = bool(out.get("pixiv_first", True))
    out["api_key"] = str(out.get("api_key") or "").strip()
    out["enabled"] = bool(out.get("enabled", False))
    return out


def key_ok(key: str) -> tuple[bool, str]:
    """Key 只做形状校验：16~64 位字母数字。不同时期下发的长度不一定一样，不卡死。"""
    s = (key or "").strip()
    if not s:
        return False, "API Key 不能为空"
    if not s.isascii() or not s.isalnum():
        return False, "API Key 只能是字母和数字"
    if not (16 <= len(s) <= 64):
        return False, "API Key 长度不对（应为 16~64 位）"
    return True, ""


def mask_key(key: str) -> dict[str, Any]:
    s = key or ""
    if not s:
        return {"length": 0, "preview": ""}
    return {"length": len(s), "preview": f"{s[:4]}…{s[-4:]}" if len(s) > 10 else "…"}


# --------------------------------------------------------------------------
# 限速：30 秒一个滑动窗。clock 可注入，单测不睡真时间。
# --------------------------------------------------------------------------
class RateLimiter:
    def __init__(self, limit: int = RATE_LIMIT, window: float = RATE_WINDOW,
                 clock=time.monotonic) -> None:
        self.limit = limit
        self.window = window
        self.clock = clock
        self.hits: list[float] = []

    def wait_seconds(self) -> float:
        now = self.clock()
        self.hits = [t for t in self.hits if now - t < self.window]
        if len(self.hits) < self.limit:
            return 0.0
        return max(0.0, self.window - (now - self.hits[0]))

    def hit(self) -> None:
        self.hits.append(self.clock())


_limiter = RateLimiter()
# 最近一次响应的额度，配置页展示用；重启清空（同进程，够用）
LAST_QUOTA: dict[str, Any] = {}


def _int(v: Any, default: int | None = None) -> int | None:
    try:
        return int(v)
    except (TypeError, ValueError):
        return default


def _float(v: Any, default: float = 0.0) -> float:
    try:
        return float(v)
    except (TypeError, ValueError):
        return default


PIXIV_ID_RE = re.compile(
    r"pixiv\.net/(?:artworks/|i/|member_illust\.php\?illust_id=)(\d+)", re.I
)
_LABEL_ONLY_RE = re.compile(r"^\s*[^:：]{1,16}[:：]\s*$")


def _pixiv_id_from(*vals: Any) -> int:
    for v in vals:
        m = PIXIV_ID_RE.search(str(v or ""))
        if m:
            return int(m.group(1))
    return 0


def _host_of(url: str) -> str:
    from urllib.parse import urlparse

    try:
        host = urlparse(str(url or "")).hostname or ""
    except ValueError:
        return ""
    return host[4:] if host.startswith("www.") else host


def _join_field(v: Any) -> str:
    if isinstance(v, (list, tuple)):
        return ", ".join(str(x).strip() for x in v if str(x).strip())
    return str(v or "").strip()


def parse_response(payload: dict[str, Any], min_similarity: float = 0,
                   numres: int = 3, pixiv_first: bool = True,
                   *, dedupe_by_pixiv: bool = True) -> dict[str, Any]:
    """把 SauceNAO 的 JSON 变成结构化结果。纯函数，不碰网络。

    ★ 先把所有过线结果收齐、排序，再按 numres 截断。
      pixiv 优先如果放在截断之后，排第 4 的 pixiv 结果会被切掉。
    """
    header = payload.get("header") if isinstance(payload.get("header"), dict) else {}
    raw_results = payload.get("results")
    results = raw_results if isinstance(raw_results, list) else []

    hits: list[dict[str, Any]] = []
    best = 0.0
    seen: set[str] = set()
    for item in results:
        if not isinstance(item, dict):
            continue
        h = item.get("header") if isinstance(item.get("header"), dict) else {}
        d = item.get("data") if isinstance(item.get("data"), dict) else {}
        sim = _float(h.get("similarity"))
        best = max(best, sim)
        if sim < float(min_similarity):
            continue

        ext_urls = d.get("ext_urls") if isinstance(d.get("ext_urls"), list) else []
        pixiv_id = _int(d.get("pixiv_id")) or _pixiv_id_from(
            d.get("source"), *(ext_urls[:3])
        )
        is_pixiv = bool(pixiv_id)
        raw_source = str(d.get("source") or "").strip()
        if is_pixiv:                       # 直接 pixiv 结果，或 danbooru 的 source 指向 pixiv
            source = f"pixiv #{pixiv_id}"
        elif raw_source:
            source = _host_of(raw_source) or raw_source
        elif ext_urls:
            source = _host_of(ext_urls[0])
        else:
            source = ""

        url = (str(ext_urls[0]) if ext_urls
               else f"https://www.pixiv.net/artworks/{pixiv_id}" if pixiv_id else "")
        if dedupe_by_pixiv:
            # 同一个 pixiv 作品在不同库里可能各出现一次，按 pid 去重
            dedupe = (f"pixiv:{pixiv_id}" if pixiv_id
                      else f"url:{url}" if url else f"t:{d.get('title') or ''}")
        else:
            index_id = _int(h.get("index_id")) or 0
            dedupe = (
                f"idx:{index_id}:url:{url}" if url
                else f"idx:{index_id}:pixiv:{pixiv_id}" if pixiv_id
                else f"idx:{index_id}:t:{d.get('title') or ''}"
            )
        if dedupe in seen:
            continue
        seen.add(dedupe)

        hits.append({
            "similarity": round(sim, 1),
            "title": str(d.get("title") or "").strip(),
            "creator": str(d.get("member_name") or d.get("creator") or "").strip(),
            "source": source,
            "material": _join_field(d.get("material")),
            "characters": _join_field(d.get("characters")),
            "pixiv_id": pixiv_id or 0,
            "is_pixiv": is_pixiv,
            "member_id": _int(d.get("member_id")) or 0,
            "index_id": _int(h.get("index_id")) or 0,
            "index_name": str(h.get("index_name") or "").strip(),
            "url": url,
            "ext_urls": [str(u).strip() for u in ext_urls if str(u or "").strip()],
            "raw_source": raw_source,
        })

    if pixiv_first:
        hits.sort(key=lambda x: (0 if x["is_pixiv"] else 1, -x["similarity"]))
    else:
        hits.sort(key=lambda x: -x["similarity"])
    hits = hits[:max(1, min(40, int(numres)))]

    return {
        "status": _int(header.get("status"), 0),
        "account_type": str(header.get("account_type") or ""),
        "short_remaining": _int(header.get("short_remaining")),
        "long_remaining": _int(header.get("long_remaining")),
        "short_limit": _int(header.get("short_limit")),
        "long_limit": _int(header.get("long_limit")),
        "results_returned": _int(header.get("results_returned"), len(results)),
        "best_similarity": round(best, 1),
        "hits": hits,
    }


def _clean_block(text: str) -> str:
    """模板渲染后的清理：空行、以及「标签后面什么都没有」的行都不显示。"""
    out: list[str] = []
    for line in (text or "").splitlines():
        s = line.rstrip()
        if not s.strip() or _LABEL_ONLY_RE.match(s):
            continue
        out.append(s)
    return "\n".join(out)


def render_message(result: dict[str, Any], min_similarity: float,
                   templates: dict[str, str] | None = None,
                   cfg: dict[str, Any] | None = None) -> str:
    """用 templates 里的 sauce_header / sauce_item / sauce_none 拼群消息。

    cfg 传了就按模板开关过滤：关掉的那条不发。
    """
    import piext_templates as tpl

    tpls = templates or tpl.load_templates({})

    def _on(key: str) -> bool:
        return True if cfg is None else tpl.is_on(cfg, key)

    hits = result.get("hits") or []

    if not hits:
        best = result.get("best_similarity") or 0.0
        if best > 0:
            if not _on("sauce_none"):
                return ""
            return tpl.render(tpls.get("sauce_none") or "", {
                "MinSimilarity": int(float(min_similarity)),
                "Best": f"{best:.1f}",
            })
        return "没搜到任何结果（可能被成人内容过滤，或图太小）"

    head = ""
    if _on("sauce_header"):
        head = _clean_block(tpl.render(tpls.get("sauce_header") or "",
                                       {"Count": len(hits)}))
    blocks: list[str] = []
    if not _on("sauce_item"):
        return head
    for i, h in enumerate(hits, 1):
        values = {
            "Index": i,
            "Similarity": f"{h.get('similarity', 0):.1f}",
            "Creator": h.get("creator", ""),
            "Source": h.get("source", ""),
            "Title": h.get("title", ""),
            "Characters": h.get("characters", ""),
            "Material": h.get("material", ""),
            "PixivId": h.get("pixiv_id") or "",
            "Url": h.get("url", ""),
            "IndexName": h.get("index_name", ""),
        }
        block = _clean_block(tpl.render(tpls.get("sauce_item") or "", values))
        if block:
            blocks.append(block)
    parts = ([head] if head else []) + blocks
    return "\n\n".join(parts)

def _update_quota(result: dict[str, Any]) -> None:
    LAST_QUOTA.clear()
    LAST_QUOTA.update({
        "account_type": result.get("account_type"),
        "short_remaining": result.get("short_remaining"),
        "short_limit": result.get("short_limit"),
        "long_remaining": result.get("long_remaining"),
        "long_limit": result.get("long_limit"),
        "checked_at": int(time.time()),
    })


def _strict_ssl_context():
    """严格 TLS 校验上下文（优先复用 piext_booru.default_ssl_context 的 certifi CA）。"""
    try:
        from piext_booru.base import default_ssl_context

        return default_ssl_context()
    except Exception:  # noqa: BLE001
        pass
    try:
        import ssl

        try:
            import certifi

            return ssl.create_default_context(cafile=certifi.where())
        except Exception:  # noqa: BLE001
            return ssl.create_default_context()
    except Exception:  # noqa: BLE001
        raise SauceError("无法初始化 TLS 校验上下文")


async def search(cfg: dict[str, Any], image_jpeg: bytes, proxy: str | None,
                 testmode: int = 0, *, dbmask: int | None = None,
                 numres: int | None = None,
                 dedupe_by_pixiv: bool = True) -> dict[str, Any]:
    """发一次搜图。成功返回 parse_response() 的结构，失败抛 SauceError。"""
    sc = load_cfg(cfg)
    if not sc["enabled"]:
        raise SauceError("搜图功能还没开（WebUI 的「以图搜图」页）")
    if not sc["api_key"]:
        raise SauceError("还没配置 SauceNAO API Key")

    wait = _limiter.wait_seconds()
    if wait > 0 and testmode == 0:
        raise RateLimited(wait)

    effective_numres = sc["numres"]
    if numres is not None:
        try:
            effective_numres = max(1, min(40, int(numres)))
        except (TypeError, ValueError):
            effective_numres = sc["numres"]

    params = {
        "output_type": "2",
        "api_key": sc["api_key"],
        "numres": str(effective_numres),
        "minsim": str(sc["min_similarity"]),
        "hide": "0",
    }
    if dbmask is not None:
        try:
            mask_val = int(dbmask)
        except (TypeError, ValueError):
            mask_val = -1
        if mask_val >= 0:
            params["dbmask"] = str(mask_val)
        else:
            params["db"] = str(sc["db"])
    else:
        params["db"] = str(sc["db"])
    if testmode:
        params["testmode"] = "1"

    form = aiohttp.FormData()
    form.add_field("file", image_jpeg, filename="query.jpg",
                   content_type="image/jpeg")

    url = f"{SEARCH_URL}?{urlencode(params)}"
    timeout = aiohttp.ClientTimeout(total=sc["timeout"] + 10)
    try:
        connector = aiohttp.TCPConnector(ssl=_strict_ssl_context())
        async with aiohttp.ClientSession(timeout=timeout, connector=connector) as s:
            async with s.post(url, data=form, proxy=proxy,
                              headers={"user-agent": UA}) as r:
                http_status = r.status
                try:
                    payload = await r.json(content_type=None)
                except (json.JSONDecodeError, ValueError, TypeError):
                    payload = None
                if http_status != 200:
                    msg = ""
                    if isinstance(payload, dict):
                        header = payload.get("header")
                        if isinstance(header, dict):
                            msg = str(header.get("message") or "").strip()
                    if http_status == 403:
                        # 实测：key 不对时 SauceNAO 就回 403 + anonymous 提示
                        raise SauceError(
                            "SauceNAO API Key 被拒" + (f"：{msg}" if msg else "")
                        )
                    raise SauceError(
                        f"SauceNAO 返回 HTTP {http_status}"
                        + (f"：{msg}" if msg else "")
                    )
    except aiohttp.ClientError as e:
        raise SauceError(f"SauceNAO 请求失败：{type(e).__name__}") from e
    except TimeoutError as e:
        raise SauceError("SauceNAO 请求超时") from e

    if not isinstance(payload, dict):
        raise SauceError("SauceNAO 返回的不是 JSON")

    result = parse_response(payload, sc["min_similarity"], effective_numres,
                             sc["pixiv_first"], dedupe_by_pixiv=dedupe_by_pixiv)
    if testmode == 0:
        _limiter.hit()
    _update_quota(result)

    status = result.get("status") or 0
    if status != 0:
        # 不猜状态码含义：原样带出来，用户对着官方账户页看
        raise SauceError(f"SauceNAO 返回状态 {status}")
    if not result.get("hits") and (result.get("long_remaining") is not None
                                   and result["long_remaining"] <= 0):
        raise SauceError("今天的额度用完了（免费档约 100 次/天）")
    return result