# -*- coding: utf-8 -*-
"""Moebooru 协议家族适配器（适配 yande.re、konachan.com/.net 等）。"""
from __future__ import annotations

import re
from typing import Any

import aiohttp

from .base import (
    DEFAULT_USER_AGENT,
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


class MoebooruProvider(BooruProvider):
    """Moebooru API 适配器（GET /post.json，覆盖 yande.re 与 konachan）。"""

    site = "yandere"
    family = "moebooru"
    capabilities = ProviderCapabilities(
        supports_pixiv_id=False,
        supports_md5=True,
        supports_source_wildcard=True,
        supports_commentary=False,
        supports_artist_lookup=False,
        max_tags=6,
        requires_auth=False,
        page_base=1,
    )

    def __init__(
        self,
        *,
        site: str = "yandere",
        base_url: str = "https://yande.re",
        session: aiohttp.ClientSession | None = None,
        proxy: str | None = None,
        rate_limit: float = 1.0,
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
        self.site = (site or "yandere").strip().lower()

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

        created_raw = item.get("created_at")
        created_at = str(created_raw).strip() if created_raw is not None else ""
        post_url = f"{self.base_url}/post/show/{post_id}" if self.base_url else ""

        return ExternalPost(
            site=self.site,
            post_id=post_id,
            post_url=post_url,
            pixiv_id=pixiv_id,
            md5=str(item.get("md5") or "").strip().lower(),
            rating=normalize_rating(str(item.get("rating") or "")),
            tags_by_group=tags_by_group,
            artist_names=[],
            score=_safe_int(item.get("score")),
            fav_count=None,
            width=_safe_int(item.get("width")),
            height=_safe_int(item.get("height")),
            file_url=normalize_url(str(item.get("file_url") or ""), self.base_url),
            sample_url=normalize_url(str(item.get("sample_url") or ""), self.base_url),
            preview_url=normalize_url(str(item.get("preview_url") or ""), self.base_url),
            source_url=source_url,
            created_at=created_at,
            commentary_title="",
            commentary_body="",
            page_hint=page_hint,
            raw=dict(item),
        )

    def _parse_posts(self, data: Any) -> list[ExternalPost]:
        if not isinstance(data, list):
            return []
        posts: list[ExternalPost] = []
        for item in data:
            if not isinstance(item, dict):
                continue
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
        params: dict[str, Any] = {
            "limit": max(1, min(int(limit), 100)),
            "page": max(1, int(page)),
        }
        if clean_tags:
            params["tags"] = " ".join(clean_tags)
        data = await self._request_json("/post.json", params=params)
        return self._parse_posts(data)

    async def lookup_by_pixiv_id(self, pid: int) -> list[ExternalPost]:
        pid_int = int(pid)
        if pid_int <= 0:
            return []
        data = await self._request_json(
            "/post.json",
            params={"tags": f"source:*{pid_int}*", "limit": 100, "page": 1},
        )
        matched_posts: list[ExternalPost] = []
        for post in self._parse_posts(data):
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
        data = await self._request_json(
            "/post.json",
            params={"tags": f"md5:{norm}", "limit": 5, "page": 1},
        )
        return self._parse_posts(data)
