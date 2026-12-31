# -*- coding: utf-8 -*-
"""Gelbooru 0.2 协议家族适配器（适配 gelbooru.com、api.rule34.xxx、safebooru.org）。"""
from __future__ import annotations

import re
from typing import Any
from urllib.parse import urlparse

import aiohttp

from .base import (
    DEFAULT_USER_AGENT,
    BooruError,
    BooruProvider,
    ExternalPost,
    ProviderCapabilities,
    match_pixiv_source_url,
    normalize_rating,
    normalize_url,
)

_PIXIV_ID_EXTRACT_RES: tuple[re.Pattern[str], ...] = (
    re.compile(r"pixiv\.net/(?:[a-z]{2}/)?artworks/(\d+)(?:[/?#&]|$)", re.IGNORECASE),
    re.compile(r"pixiv\.net/(?:[a-z]{2}/)?member_illust\.php\?[^#]*\billust_id=(\d+)(?:[&#]|$)", re.IGNORECASE),
    re.compile(r"(?:pximg\.net|pixiv\.net/img\d*)/[^?#]*/(\d+)(?:(?:_big)?_p\d+)?(?:_master\d+|_square\d+)?(?:\.[a-z0-9]+)?(?:[?#&]|$)", re.IGNORECASE),
)

_AUTH_ERR_MARKERS = (
    "missing authentication",
    "api_key",
    "user_id",
    "authentication required",
)


def _split_tags(raw_str: Any) -> list[str]:
    if not raw_str or not isinstance(raw_str, str):
        return []
    seen: set[str] = set()
    out: list[str] = []
    for tok in raw_str.split():
        t = tok.strip()
        if t and t not in seen:
            seen.add(t)
            out.append(t)
    return out


def _safe_int(val: Any) -> int | None:
    if val is None or isinstance(val, bool):
        return None
    try:
        return int(val)
    except (TypeError, ValueError):
        return None


def _guess_pixiv_id(source_url: str) -> int | None:
    if not source_url:
        return None
    for pat in _PIXIV_ID_EXTRACT_RES:
        m = pat.search(source_url)
        if m:
            pid = _safe_int(m.group(1))
            if pid and pid > 0:
                return pid
    return None


def _infer_web_base_url(site: str, base_url: str, web_base_url: str = "") -> str:
    if web_base_url and web_base_url.strip():
        return web_base_url.strip().rstrip("/")
    clean_base = (base_url or "").strip().rstrip("/")
    parsed = urlparse(clean_base)
    host = (parsed.hostname or "").lower()
    if site == "rule34" or host == "api.rule34.xxx":
        scheme = parsed.scheme if parsed.scheme in ("http", "https") else "https"
        if host == "api.rule34.xxx":
            return f"{scheme}://rule34.xxx"
        return clean_base or "https://rule34.xxx"
    return clean_base


class Gelbooru02Provider(BooruProvider):
    """Gelbooru 0.2 DAPI 适配器（兼容包裹式 JSON 与平铺数组、强制鉴权门禁）。"""

    site = "gelbooru"
    family = "gelbooru02"

    def __init__(
        self,
        *,
        site: str = "gelbooru",
        base_url: str = "https://gelbooru.com",
        web_base_url: str = "",
        user_id: str = "",
        api_key: str = "",
        requires_auth: bool = False,
        session: aiohttp.ClientSession | None = None,
        proxy: str | None = None,
        rate_limit: float = 1.5,
        user_agent: str = DEFAULT_USER_AGENT,
        timeout: float = 20.0,
        max_retries: int = 3,
        base_backoff: float = 1.0,
    ) -> None:
        super().__init__(
            base_url=base_url,
            session=session,
            proxy=proxy,
            rate_limit=rate_limit,
            user_agent=user_agent,
            timeout=timeout,
            max_retries=max_retries,
            base_backoff=base_backoff,
        )
        self.site = (site or "gelbooru").strip().lower()
        self.web_base_url = _infer_web_base_url(self.site, self.base_url, web_base_url)
        self.user_id = (user_id or "").strip()
        self.api_key = (api_key or "").strip()
        self.requires_auth = bool(requires_auth)
        self.capabilities = ProviderCapabilities(
            supports_pixiv_id=False,
            supports_md5=True,
            supports_source_wildcard=True,
            supports_commentary=False,
            supports_artist_lookup=False,
            max_tags=50,
            requires_auth=self.requires_auth,
            page_base=0,
        )

    def image_headers(self) -> dict[str, str]:
        headers = {"User-Agent": self.user_agent}
        ref_base = self.web_base_url or self.base_url
        if ref_base:
            headers["Referer"] = f"{ref_base}/"
        return headers

    def _ensure_credentials(self) -> None:
        if self.requires_auth and (not self.user_id or not self.api_key):
            raise BooruError(
                "auth_required",
                f"{self.site} requires both user_id and api_key to query DAPI",
                site=self.site,
            )

    def _extract_raw_posts(self, data: Any) -> list[dict[str, Any]]:
        if data is None or data == "" or data == []:
            return []
        if isinstance(data, str):
            low = data.strip().lower()
            if not low:
                return []
            if any(m in low for m in _AUTH_ERR_MARKERS):
                raise BooruError("auth_required", data.strip(), site=self.site)
            return []
        if isinstance(data, dict):
            # 识别错误载荷（如 {"success": false, "message": "Missing authentication"}）
            if "post" not in data:
                msg = str(data.get("message") or data.get("error") or data).lower()
                if any(m in msg for m in _AUTH_ERR_MARKERS):
                    raise BooruError("auth_required", str(data.get("message") or data), site=self.site)
                return []
            posts_val = data.get("post")
            if isinstance(posts_val, list):
                return [p for p in posts_val if isinstance(p, dict)]
            if isinstance(posts_val, dict):
                return [posts_val]
            return []
        if isinstance(data, list):
            return [p for p in data if isinstance(p, dict)]
        return []

    def _parse_post(self, item: dict[str, Any]) -> ExternalPost | None:
        raw_id = item.get("id")
        if raw_id is None:
            return None
        post_id = str(raw_id).strip()
        if not post_id:
            return None

        source_url = str(item.get("source") or "").strip()
        pixiv_id = _guess_pixiv_id(source_url)
        page_hint: int | None = None
        if pixiv_id is not None:
            matched, hint = match_pixiv_source_url(source_url, pixiv_id)
            if matched:
                page_hint = hint
            else:
                pixiv_id = None

        general_tags = _split_tags(item.get("tags"))
        tags_by_group: dict[str, list[str]] = {
            "artist": [],
            "copyright": [],
            "character": [],
            "general": general_tags,
            "meta": [],
        }

        ref_base = self.web_base_url or self.base_url
        file_url = normalize_url(str(item.get("file_url") or ""), ref_base)
        if not file_url and item.get("directory") and item.get("image") and ref_base:
            directory = str(item["directory"]).strip().strip("/")
            image = str(item["image"]).strip().lstrip("/")
            file_url = f"{ref_base}/images/{directory}/{image}"

        sample_url = normalize_url(str(item.get("sample_url") or ""), ref_base)
        preview_url = normalize_url(str(item.get("preview_url") or ""), ref_base)
        post_url = f"{ref_base}/index.php?page=post&s=view&id={post_id}" if ref_base else ""

        md5 = str(item.get("md5") or item.get("hash") or "").strip().lower()
        created_raw = item.get("created_at") if item.get("created_at") is not None else item.get("change")
        created_at = str(created_raw).strip() if created_raw is not None else ""

        return ExternalPost(
            site=self.site,
            post_id=post_id,
            post_url=post_url,
            pixiv_id=pixiv_id,
            md5=md5,
            rating=normalize_rating(str(item.get("rating") or "")),
            tags_by_group=tags_by_group,
            artist_names=[],
            score=_safe_int(item.get("score")),
            fav_count=None,
            width=_safe_int(item.get("width")),
            height=_safe_int(item.get("height")),
            file_url=file_url,
            sample_url=sample_url,
            preview_url=preview_url,
            source_url=source_url,
            created_at=created_at,
            commentary_title="",
            commentary_body="",
            page_hint=page_hint,
            raw=dict(item),
        )

    async def _dapi_query(
        self,
        *,
        tags: str = "",
        post_id: int | None = None,
        limit: int = 20,
        page: int = 1,
    ) -> list[ExternalPost]:
        self._ensure_credentials()
        params: dict[str, Any] = {
            "page": "dapi",
            "s": "post",
            "q": "index",
            "json": 1,
            "limit": max(1, min(int(limit), 100)),
            "pid": max(0, int(page) - 1),
        }
        if tags:
            params["tags"] = tags
        if post_id is not None and int(post_id) > 0:
            params["id"] = int(post_id)
        if self.user_id and self.api_key:
            params["user_id"] = self.user_id
            params["api_key"] = self.api_key

        try:
            data = await self._request_json("/index.php", params=params)
        except BooruError as exc:
            msg_low = exc.message.lower()
            if exc.kind == "auth" or "missing authentication" in msg_low:
                raise BooruError(
                    "auth_required",
                    exc.message,
                    status=exc.status,
                    site=self.site,
                ) from exc
            raise

        raw_posts = self._extract_raw_posts(data)
        posts: list[ExternalPost] = []
        for item in raw_posts:
            parsed = self._parse_post(item)
            if parsed is not None:
                posts.append(parsed)
        return posts

    async def search_posts(
        self,
        tags: list[str],
        *,
        limit: int = 20,
        page: int = 1,
    ) -> list[ExternalPost]:
        clean_tags = [str(t).strip() for t in (tags or []) if str(t or "").strip()]
        return await self._dapi_query(tags=" ".join(clean_tags), limit=limit, page=page)

    async def lookup_by_pixiv_id(self, pid: int) -> list[ExternalPost]:
        pid_int = int(pid)
        if pid_int <= 0:
            return []
        posts = await self._dapi_query(tags=f"source:*{pid_int}*", limit=100, page=1)
        matched_posts: list[ExternalPost] = []
        for post in posts:
            ok, page_hint = match_pixiv_source_url(post.source_url, pid_int)
            if not ok:
                continue
            post.pixiv_id = pid_int
            post.page_hint = page_hint
            matched_posts.append(post)
        return matched_posts

    async def lookup_by_md5(self, md5: str) -> list[ExternalPost]:
        norm = (md5 or "").strip().lower()
        if not norm:
            return []
        return await self._dapi_query(tags=f"md5:{norm}", limit=5, page=1)

    async def lookup_by_post_id(self, post_id: int | str) -> ExternalPost | None:
        if isinstance(post_id, bool):
            return None
        try:
            pid_int = int(str(post_id or "").strip())
        except (TypeError, ValueError):
            return None
        if pid_int <= 0:
            return None
        posts = await self._dapi_query(post_id=pid_int, limit=1)
        pid_str = str(pid_int)
        for cand in posts:
            if str(cand.post_id) == pid_str:
                return cand
        return None
