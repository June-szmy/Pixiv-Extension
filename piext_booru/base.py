# -*- coding: utf-8 -*-
"""外部图库（Booru）协议抽象基类、标准化数据模型与通用网络风控层。"""
from __future__ import annotations

import asyncio
from functools import lru_cache
import ipaddress
import json
import os
from pathlib import Path
import re
import ssl
import time
from abc import ABC, abstractmethod
from contextlib import asynccontextmanager
from dataclasses import dataclass, field
from typing import Any, AsyncIterator
from urllib.parse import urljoin, urlparse

import aiohttp

DEFAULT_USER_AGENT = "piext/1.0 (+https://github.com/local/piext)"

_CF_HTML_MARKERS = (
    "just a moment",
    "cf-browser-verification",
    "challenge-platform",
    "__cf_chl_",
    "cloudflare",
    "attention required",
    "turnstile",
)

_PIXIV_ARTWORK_URL_RE = re.compile(
    r"(?:^|://|[./])pixiv\.net/(?:[a-z]{2}/)?artworks/(\d+)(?:[/?#&]|$)",
    re.IGNORECASE,
)
_PIXIV_LEGACY_ILLUST_RE = re.compile(
    r"(?:^|://|[./])pixiv\.net/(?:[a-z]{2}/)?member_illust\.php\?[^#]*\billust_id=(\d+)(?:[&#]|$)",
    re.IGNORECASE,
)
_PIXIV_PXIMG_URL_RE = re.compile(
    r"(?:^|://|[./])(?:pximg\.net|pixiv\.net/img\d*)/[^?#]*/(\d+)(?:(?:_big)?_p(\d+))?(?:_master\d+|_square\d+)?(?:\.[a-z0-9]+)?(?:[?#&]|$)",
    re.IGNORECASE,
)
_PIXIV_PAGE_SUFFIX_RE = re.compile(r"(?:_big)?_p(\d+)(?:[._/?#&]|$)", re.IGNORECASE)

_RATING_MAP: dict[str, str] = {
    "g": "g",
    "general": "g",
    "s": "s",
    "safe": "s",
    "sensitive": "s",
    "q": "q",
    "questionable": "q",
    "e": "e",
    "explicit": "e",
}

_LOCAL_HOSTNAMES: frozenset[str] = frozenset(
    {
        "localhost",
        "localhost.localdomain",
        "ip6-localhost",
        "ip6-loopback",
    }
)


@lru_cache(maxsize=1)
def default_ssl_context() -> ssl.SSLContext:
    """构造并缓存标准 TLS 校验上下文（优先使用 certifi CA 包，规避 Windows 系统根证书库陈旧问题）。"""
    try:
        import certifi

        return ssl.create_default_context(cafile=certifi.where())
    except Exception:
        return ssl.create_default_context()


def normalize_url(url: str | None, base_url: str = "") -> str:
    """规范化外站返回的图片/资源 URL（补齐 //cdn... 协议头与相对路径）。"""
    raw = (url or "").strip()
    if not raw:
        return ""
    if raw.startswith(("http://", "https://")):
        return raw
    if raw.startswith("//"):
        scheme = "https"
        if base_url:
            parsed = urlparse(base_url.strip())
            if parsed.scheme in ("http", "https"):
                scheme = parsed.scheme
        return f"{scheme}:{raw}"
    if raw.startswith("/") and base_url:
        return f"{base_url.strip().rstrip('/')}{raw}"
    return raw


def normalize_rating(raw: str | None) -> str:
    """将各站分级标识统一归一化为 g / s / q / e（未知返回空串）。"""
    key = (raw or "").strip().lower()
    return _RATING_MAP.get(key, "")


def match_pixiv_source_url(source: str | None, expected_pid: int) -> tuple[bool, int | None]:
    """严格校验外站 source 字段是否指向指定 Pixiv 作品，并提取页码提示（防纯数字误撞）。"""
    src = (source or "").strip()
    if not src:
        return (False, None)
    try:
        pid = int(expected_pid)
    except (TypeError, ValueError):
        return (False, None)
    if pid <= 0:
        return (False, None)

    m_pximg = _PIXIV_PXIMG_URL_RE.search(src)
    if m_pximg:
        if int(m_pximg.group(1)) == pid:
            page = int(m_pximg.group(2)) if m_pximg.group(2) is not None else None
            return (True, page)
        return (False, None)

    m_art = _PIXIV_ARTWORK_URL_RE.search(src)
    if m_art:
        if int(m_art.group(1)) == pid:
            m_pg = _PIXIV_PAGE_SUFFIX_RE.search(src)
            page = int(m_pg.group(1)) if m_pg else None
            return (True, page)
        return (False, None)

    m_leg = _PIXIV_LEGACY_ILLUST_RE.search(src)
    if m_leg:
        if int(m_leg.group(1)) == pid:
            m_pg = _PIXIV_PAGE_SUFFIX_RE.search(src)
            page = int(m_pg.group(1)) if m_pg else None
            return (True, page)
        return (False, None)

    return (False, None)


def _is_forbidden_ip(ip_obj: ipaddress.IPv4Address | ipaddress.IPv6Address) -> bool:
    if isinstance(ip_obj, ipaddress.IPv6Address) and ip_obj.ipv4_mapped is not None:
        return _is_forbidden_ip(ip_obj.ipv4_mapped)
    return bool(
        ip_obj.is_loopback
        or ip_obj.is_private
        or ip_obj.is_link_local
        or ip_obj.is_multicast
        or ip_obj.is_reserved
        or ip_obj.is_unspecified
    )


def validate_download_url(
    url: str,
    *,
    site: str = "",
    allow_local: bool = False,
) -> str:
    """下载前校验 URL 合法性与 SSRF 防护（仅放行公网 http/https）。"""
    clean = (url or "").strip()
    parsed = urlparse(clean)
    if parsed.scheme not in ("http", "https"):
        raise BooruError("ssrf", f"unsupported URL scheme: {parsed.scheme or 'empty'}", site=site)
    host = (parsed.hostname or "").strip().lower().rstrip(".")
    if not host:
        raise BooruError("ssrf", "missing URL hostname", site=site)
    if parsed.port is not None and not (1 <= parsed.port <= 65535):
        raise BooruError("ssrf", f"invalid URL port: {parsed.port}", site=site)

    if not allow_local:
        if (
            host in _LOCAL_HOSTNAMES
            or host.endswith(".localhost")
            or host.endswith(".local")
            or host.endswith(".internal")
        ):
            raise BooruError("ssrf", f"refused local hostname: {host}", site=site)
        try:
            ip_obj = ipaddress.ip_address(host)
        except ValueError:
            ip_obj = None
        if ip_obj is not None and _is_forbidden_ip(ip_obj):
            raise BooruError("ssrf", f"refused private/loopback IP: {host}", site=site)

    return clean


@dataclass(frozen=True)
class ProviderCapabilities:
    """声明图库适配器支持的检索与元数据能力。"""

    supports_pixiv_id: bool = False
    supports_md5: bool = False
    supports_source_wildcard: bool = False
    supports_commentary: bool = False
    supports_artist_lookup: bool = False
    max_tags: int = 2
    requires_auth: bool = False
    page_base: int = 1


@dataclass
class ExternalPost:
    """跨站标准化图库帖子模型。"""

    site: str
    post_id: str
    post_url: str
    pixiv_id: int | None = None
    md5: str = ""
    rating: str = ""
    tags_by_group: dict[str, list[str]] = field(default_factory=dict)
    artist_names: list[str] = field(default_factory=list)
    score: int | None = None
    fav_count: int | None = None
    width: int | None = None
    height: int | None = None
    file_url: str = ""
    sample_url: str = ""
    preview_url: str = ""
    source_url: str = ""
    created_at: str = ""
    commentary_title: str = ""
    commentary_body: str = ""
    page_hint: int | None = None
    raw: dict[str, Any] = field(default_factory=dict)


class BooruError(Exception):
    """统一的外部图库调用异常。"""

    def __init__(
        self,
        kind: str,
        message: str,
        *,
        status: int | None = None,
        site: str = "",
    ) -> None:
        self.kind = kind
        self.message = message
        self.status = status
        self.site = site
        prefix = f"[{site}:{kind}]" if site else f"[{kind}]"
        if status is not None:
            prefix = f"{prefix}(HTTP {status})"
        super().__init__(f"{prefix} {message}")


def _looks_like_html_or_cf(content_type: str, body: str) -> bool:
    """检测响应是否为 HTML 或 Cloudflare 质询拦截页，避免直接喂给 JSON 解析器或写入图片文件。"""
    ct = (content_type or "").lower()
    if "text/html" in ct or "application/xhtml" in ct:
        return True
    sample = (body or "").lstrip()[:2048].lower()
    if not sample:
        return False
    if sample.startswith("<!doctype html") or sample.startswith("<html"):
        return True
    if sample.startswith("<") and any(m in sample for m in _CF_HTML_MARKERS):
        return True
    return False


def _parse_retry_after(header_val: str | None) -> float | None:
    if not header_val:
        return None
    try:
        secs = float(header_val.strip())
        if secs > 0:
            return min(secs, 30.0)
    except ValueError:
        return None
    return None


class BooruProvider(ABC):
    """按协议家族实现的外部图库适配器基类。"""

    site: str = ""
    family: str = ""
    capabilities: ProviderCapabilities = ProviderCapabilities()
    _allow_local_downloads: bool = False

    def __init__(
        self,
        *,
        base_url: str,
        session: aiohttp.ClientSession | None = None,
        proxy: str | None = None,
        rate_limit: float = 1.5,
        user_agent: str = DEFAULT_USER_AGENT,
        timeout: float = 20.0,
        max_retries: int = 3,
        base_backoff: float = 1.0,
    ) -> None:
        self.base_url = (base_url or "").strip().rstrip("/")
        self.session = session
        self.proxy = (proxy or "").strip() or None
        self.rate_limit = float(rate_limit) if rate_limit and rate_limit > 0 else 0.0
        self._min_interval = (1.0 / self.rate_limit) if self.rate_limit > 0 else 0.0
        self.user_agent = (user_agent or DEFAULT_USER_AGENT).strip()
        self.timeout = float(timeout) if timeout and timeout > 0 else 20.0
        self.max_retries = max(0, int(max_retries))
        self.base_backoff = max(0.0, float(base_backoff))
        self._last_request_at: float = 0.0
        self._rate_lock: asyncio.Lock | None = None
        self._rate_lock_loop: asyncio.AbstractEventLoop | None = None

    def _get_rate_lock(self) -> asyncio.Lock:
        loop = asyncio.get_running_loop()
        if self._rate_lock is None or self._rate_lock_loop is not loop:
            self._rate_lock = asyncio.Lock()
            self._rate_lock_loop = loop
        return self._rate_lock

    async def _throttle(self) -> None:
        if self._min_interval <= 0:
            return
        async with self._get_rate_lock():
            now = time.monotonic()
            wait = self._min_interval - (now - self._last_request_at)
            if self._last_request_at > 0 and wait > 0:
                await asyncio.sleep(wait)
            self._last_request_at = time.monotonic()

    @asynccontextmanager
    async def _acquire_session(self) -> AsyncIterator[aiohttp.ClientSession]:
        if self.session is not None and not self.session.closed:
            yield self.session
            return
        timeout = aiohttp.ClientTimeout(total=self.timeout)
        connector = aiohttp.TCPConnector(ssl=default_ssl_context())
        async with aiohttp.ClientSession(timeout=timeout, connector=connector) as temp_session:
            yield temp_session

    def image_headers(self) -> dict[str, str]:
        """返回下载该站点图片/预览图时建议附带的 HTTP 请求头。"""
        headers = {"User-Agent": self.user_agent}
        if self.base_url:
            headers["Referer"] = f"{self.base_url}/"
        return headers

    def _build_url(self, path: str) -> str:
        if path.startswith(("http://", "https://")):
            return path
        return f"{self.base_url}/{path.lstrip('/')}"

    async def _request_json(
        self,
        path: str,
        *,
        params: dict[str, Any] | None = None,
        auth: aiohttp.BasicAuth | None = None,
        headers: dict[str, str] | None = None,
    ) -> Any:
        """发送带限速、UA、代理、CF 检测与 429/5xx 指数退避的 JSON GET 请求。"""
        if not self.base_url and not path.startswith(("http://", "https://")):
            raise BooruError("config", "missing base_url", site=self.site)

        url = self._build_url(path)
        req_headers = {
            "User-Agent": self.user_agent,
            "Accept": "application/json",
        }
        if headers:
            req_headers.update(headers)
        if auth is not None and "Authorization" not in req_headers:
            req_headers["Authorization"] = auth.encode()

        req_timeout = aiohttp.ClientTimeout(total=self.timeout)
        last_err: BooruError | None = None

        async with self._acquire_session() as sess:
            for attempt in range(self.max_retries + 1):
                await self._throttle()
                try:
                    # 严格保持标准 TLS 证书校验（绝不使用 ssl=False）
                    async with sess.get(
                        url,
                        params=params,
                        headers=req_headers,
                        proxy=self.proxy,
                        timeout=req_timeout,
                    ) as resp:
                        status = resp.status
                        content_type = resp.headers.get("Content-Type", "")
                        body = await resp.text(errors="replace")

                        if _looks_like_html_or_cf(content_type, body):
                            raise BooruError(
                                "cloudflare",
                                f"received HTML/Cloudflare challenge page (Content-Type: {content_type or 'unknown'})",
                                status=status,
                                site=self.site,
                            )

                        if status == 200:
                            text = body.strip()
                            if not text:
                                return []
                            try:
                                return json.loads(text)
                            except json.JSONDecodeError as exc:
                                snippet = text[:160]
                                raise BooruError(
                                    "parse",
                                    f"invalid JSON payload: {exc} (body={snippet!r})",
                                    status=status,
                                    site=self.site,
                                ) from exc

                        if status == 429:
                            last_err = BooruError(
                                "rate_limit",
                                "rate limited by upstream",
                                status=status,
                                site=self.site,
                            )
                            if attempt < self.max_retries:
                                retry_after = _parse_retry_after(resp.headers.get("Retry-After"))
                                delay = (
                                    retry_after
                                    if (retry_after is not None and self.base_backoff > 0)
                                    else self.base_backoff * (2**attempt)
                                )
                                if delay > 0:
                                    await asyncio.sleep(delay)
                                continue
                            raise last_err

                        if status >= 500:
                            last_err = BooruError(
                                "http",
                                f"upstream server error: HTTP {status}",
                                status=status,
                                site=self.site,
                            )
                            if attempt < self.max_retries:
                                delay = self.base_backoff * (2**attempt)
                                if delay > 0:
                                    await asyncio.sleep(delay)
                                continue
                            raise last_err

                        if status in (401, 403):
                            raise BooruError(
                                "auth",
                                f"authentication or permission rejected: HTTP {status}",
                                status=status,
                                site=self.site,
                            )

                        snippet = body.strip()[:200]
                        raise BooruError(
                            "http",
                            f"unexpected HTTP {status}: {snippet}" if snippet else f"unexpected HTTP {status}",
                            status=status,
                            site=self.site,
                        )
                except BooruError:
                    raise
                except (aiohttp.ClientError, asyncio.TimeoutError) as exc:
                    last_err = BooruError(
                        "network",
                        f"network error: {exc}",
                        site=self.site,
                    )
                    if attempt < self.max_retries:
                        delay = self.base_backoff * (2**attempt)
                        if delay > 0:
                            await asyncio.sleep(delay)
                        continue
                    raise last_err from exc

        if last_err is not None:
            raise last_err
        raise BooruError("network", "request failed without response", site=self.site)

    async def download_file(
        self,
        url: str,
        dest_path: Path | str,
        *,
        max_bytes: int = 64 * 1024 * 1024,
        allow_local_test: bool = False,
    ) -> Path:
        """安全流式下载图片并原子落盘（SSRF 防护、手动校验 302 重定向、标准 TLS、HTML 拦截、大小上限与 .part 原子替换）。"""
        allow_local = bool(allow_local_test or self._allow_local_downloads)
        norm_url = normalize_url(url, self.base_url)
        clean_url = validate_download_url(norm_url, site=self.site, allow_local=allow_local)

        dest = Path(dest_path)
        dest.parent.mkdir(parents=True, exist_ok=True)
        limit_bytes = max(1, int(max_bytes))
        req_timeout = aiohttp.ClientTimeout(total=max(self.timeout, 60.0))
        req_headers = self.image_headers()
        last_err: BooruError | None = None
        redirect_statuses = frozenset({301, 302, 303, 307, 308})
        max_redirects = 5

        async with self._acquire_session() as sess:
            for attempt in range(self.max_retries + 1):
                part_path = dest.with_name(f".{dest.name}.{os.getpid()}.{time.monotonic_ns()}.part")
                current_url = clean_url
                retry_delay: float | None = None
                try:
                    for hop in range(max_redirects + 1):
                        await self._throttle()
                        async with sess.get(
                            current_url,
                            headers=req_headers,
                            proxy=self.proxy,
                            timeout=req_timeout,
                            allow_redirects=False,
                        ) as resp:
                            status = resp.status

                            if status in redirect_statuses:
                                location = (resp.headers.get("Location") or "").strip()
                                if not location:
                                    raise BooruError(
                                        "http",
                                        f"download redirect missing Location: HTTP {status}",
                                        status=status,
                                        site=self.site,
                                    )
                                if hop >= max_redirects:
                                    raise BooruError(
                                        "http",
                                        f"download exceeded maximum redirects ({max_redirects})",
                                        status=status,
                                        site=self.site,
                                    )
                                next_url = urljoin(current_url, location)
                                current_url = validate_download_url(
                                    next_url,
                                    site=self.site,
                                    allow_local=allow_local,
                                )
                                continue

                            content_type = resp.headers.get("Content-Type", "")

                            if _looks_like_html_or_cf(content_type, ""):
                                raise BooruError(
                                    "cloudflare",
                                    f"download received HTML/Cloudflare page (Content-Type: {content_type})",
                                    status=status,
                                    site=self.site,
                                )

                            if status == 429:
                                last_err = BooruError("rate_limit", "download rate limited", status=status, site=self.site)
                                if attempt < self.max_retries:
                                    retry_after = _parse_retry_after(resp.headers.get("Retry-After"))
                                    retry_delay = (
                                        retry_after
                                        if (retry_after is not None and self.base_backoff > 0)
                                        else self.base_backoff * (2**attempt)
                                    )
                                    break
                                raise last_err

                            if status >= 500:
                                last_err = BooruError(
                                    "http",
                                    f"download server error: HTTP {status}",
                                    status=status,
                                    site=self.site,
                                )
                                if attempt < self.max_retries:
                                    retry_delay = self.base_backoff * (2**attempt)
                                    break
                                raise last_err

                            if status in (401, 403):
                                raise BooruError(
                                    "auth",
                                    f"download rejected: HTTP {status}",
                                    status=status,
                                    site=self.site,
                                )

                            if status != 200:
                                raise BooruError(
                                    "http",
                                    f"download failed: HTTP {status}",
                                    status=status,
                                    site=self.site,
                                )

                            cl_header = resp.headers.get("Content-Length")
                            if cl_header:
                                try:
                                    if int(cl_header) > limit_bytes:
                                        raise BooruError(
                                            "size_limit",
                                            f"content length {cl_header} exceeds max_bytes {limit_bytes}",
                                            status=status,
                                            site=self.site,
                                        )
                                except ValueError:
                                    pass

                            total = 0
                            first_chunk = True
                            with open(part_path, "wb") as fp:
                                async for chunk in resp.content.iter_chunked(65536):
                                    if not chunk:
                                        continue
                                    if first_chunk:
                                        first_chunk = False
                                        head_text = chunk[:512].decode("utf-8", errors="ignore")
                                        if _looks_like_html_or_cf(content_type, head_text):
                                            raise BooruError(
                                                "cloudflare",
                                                "download body looks like HTML/Cloudflare challenge page",
                                                status=status,
                                                site=self.site,
                                            )
                                    total += len(chunk)
                                    if total > limit_bytes:
                                        raise BooruError(
                                            "size_limit",
                                            f"downloaded bytes exceeded max_bytes ({limit_bytes})",
                                            status=status,
                                            site=self.site,
                                        )
                                    fp.write(chunk)

                            if total <= 0:
                                raise BooruError("http", "download returned empty body", status=status, site=self.site)

                            os.replace(part_path, dest)
                            return dest

                    if retry_delay is not None:
                        if part_path.exists():
                            part_path.unlink(missing_ok=True)
                        if retry_delay > 0:
                            await asyncio.sleep(retry_delay)
                        continue
                except BooruError:
                    if part_path.exists():
                        part_path.unlink(missing_ok=True)
                    raise
                except (aiohttp.ClientError, asyncio.TimeoutError) as exc:
                    if part_path.exists():
                        part_path.unlink(missing_ok=True)
                    last_err = BooruError("network", f"download network error: {exc}", site=self.site)
                    if attempt < self.max_retries:
                        delay = self.base_backoff * (2**attempt)
                        if delay > 0:
                            await asyncio.sleep(delay)
                        continue
                    raise last_err from exc
                except Exception:
                    if part_path.exists():
                        part_path.unlink(missing_ok=True)
                    raise

        if last_err is not None:
            raise last_err
        raise BooruError("network", "download failed without response", site=self.site)

    @abstractmethod
    async def search_posts(
        self,
        tags: list[str],
        *,
        limit: int = 20,
        page: int = 1,
    ) -> list[ExternalPost]:
        """按标签列表分页检索外站帖子。"""

    @abstractmethod
    async def lookup_by_pixiv_id(self, pid: int) -> list[ExternalPost]:
        """按 Pixiv 作品 ID 检索对应的外站帖子列表。"""

    @abstractmethod
    async def lookup_by_md5(self, md5: str) -> list[ExternalPost]:
        """按文件 MD5 哈希精确检索对应的外站帖子列表。"""

    async def lookup_by_post_id(self, post_id: int | str) -> ExternalPost | None:
        """按外站帖子 ID 精确查贴（默认委派给 search_posts 并严格校验 post_id）。"""
        pid_str = str(post_id or "").strip()
        if not pid_str:
            return None
        posts = await self.search_posts([f"id:{pid_str}"], limit=1)
        for cand in posts:
            if str(cand.post_id) == pid_str:
                return cand
        return None

    async def fetch_commentary(self, post_id: str) -> tuple[str, str]:
        """可选：拉取原作者标题与简介（默认不支持，返回空串）。"""
        return ("", "")

    async def lookup_artist_pixiv_uid(self, artist_name: str) -> int | None:
        """可选：按外站画师标签反查其 Pixiv UID（默认不支持）。"""
        return None
