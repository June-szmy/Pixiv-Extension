# -*- coding: utf-8 -*-
"""Danbooru2 协议家族适配器（默认适配 danbooru.donmai.us）。"""
from __future__ import annotations

import base64
import re
from typing import Any

import aiohttp

from .base import (
    DEFAULT_USER_AGENT,
    BooruError,
    BooruProvider,
    ExternalPost,
    ProviderCapabilities,
    normalize_rating,
    normalize_url,
)

_TAG_GROUP_FIELDS: tuple[tuple[str, str], ...] = (
    ("artist", "tag_string_artist"),
    ("copyright", "tag_string_copyright"),
    ("character", "tag_string_character"),
    ("general", "tag_string_general"),
    ("meta", "tag_string_meta"),
)

_PIXIV_PAGE_RES: tuple[re.Pattern[str], ...] = (
    re.compile(r"(?:/|^)(\d{4,})_p(\d+)(?:[._/?#&]|$)", re.IGNORECASE),
    re.compile(r"_p(\d+)(?:_master\d+|_square\d+)?\.(?:jpe?g|png|gif|webp|avif)\b", re.IGNORECASE),
)

_PIXIV_ID_RES: tuple[re.Pattern[str], ...] = (
    re.compile(r"pixiv\.net/(?:[a-z]{2}/)?artworks/(\d+)(?:[/?#&]|$)", re.IGNORECASE),
    re.compile(r"pixiv\.net/member_illust\.php\?[^#]*\billust_id=(\d+)(?:[&#]|$)", re.IGNORECASE),
    re.compile(r"(?:pximg\.net|pixiv\.net/img\d*)/[^?#]*/(\d+)(?:(?:_big)?_p\d+)?(?:_master\d+|_square\d+)?(?:\.[a-z0-9]+)?(?:[?#&]|$)", re.IGNORECASE),
)

_PIXIV_UID_RES: tuple[re.Pattern[str], ...] = (
    re.compile(r"pixiv\.net/(?:[a-z]{2}/)?users/(\d+)", re.IGNORECASE),
    re.compile(r"pixiv\.net/member(?:_illust)?\.php\?[^#]*\bid=(\d+)", re.IGNORECASE),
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


def _extract_pixiv_id_from_source(source_url: str) -> int | None:
    if not source_url:
        return None
    for pat in _PIXIV_ID_RES:
        m = pat.search(source_url)
        if m:
            pid = _safe_int(m.group(1))
            if pid and pid > 0:
                return pid
    return None


def _extract_page_hint(source_url: str, expected_pid: int | None = None) -> int | None:
    if not source_url:
        return None
    m1 = _PIXIV_PAGE_RES[0].search(source_url)
    if m1:
        matched_pid = _safe_int(m1.group(1))
        page = _safe_int(m1.group(2))
        if expected_pid is not None and matched_pid != expected_pid:
            return None
        if page is not None and page >= 0:
            return page
        return None
    m2 = _PIXIV_PAGE_RES[1].search(source_url)
    if m2:
        page = _safe_int(m2.group(1))
        if page is not None and page >= 0:
            return page
    return None


def _extract_pixiv_uid_from_url(url: str) -> int | None:
    if not url:
        return None
    for pat in _PIXIV_UID_RES:
        m = pat.search(url)
        if m:
            uid = _safe_int(m.group(1))
            if uid and uid > 0:
                return uid
    return None


class Danbooru2Provider(BooruProvider):
    """Danbooru2 API 适配器（支持 pixiv:/md5: 检索、artist_commentaries 与 artists 反查）。"""

    site = "danbooru"
    family = "danbooru2"
    capabilities = ProviderCapabilities(
        supports_pixiv_id=True,
        supports_md5=True,
        supports_source_wildcard=True,
        supports_commentary=True,
        supports_artist_lookup=True,
        max_tags=2,
        requires_auth=False,
        page_base=1,
    )

    def __init__(
        self,
        *,
        base_url: str = "https://danbooru.donmai.us",
        login: str = "",
        api_key: str = "",
        site: str = "danbooru",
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
        self.site = site or "danbooru"
        self.login = (login or "").strip()
        self.api_key = (api_key or "").strip()
        self._auth_headers: dict[str, str] | None = None
        if self.login and self.api_key:
            token = base64.b64encode(f"{self.login}:{self.api_key}".encode("utf-8")).decode("ascii")
            self._auth_headers = {"Authorization": f"Basic {token}"}

    def _parse_post(self, item: dict[str, Any]) -> ExternalPost | None:
        raw_id = item.get("id")
        if raw_id is None:
            return None
        post_id = str(raw_id).strip()
        if not post_id:
            return None

        source_url = str(item.get("source") or "").strip()
        pixiv_id = _safe_int(item.get("pixiv_id"))
        if not pixiv_id or pixiv_id <= 0:
            pixiv_id = _extract_pixiv_id_from_source(source_url)

        tags_by_group: dict[str, list[str]] = {}
        has_grouped = False
        for group_name, field_name in _TAG_GROUP_FIELDS:
            tags = _split_tags(item.get(field_name))
            tags_by_group[group_name] = tags
            if tags:
                has_grouped = True
        if not has_grouped and item.get("tag_string"):
            tags_by_group["general"] = _split_tags(item.get("tag_string"))

        commentary_title = ""
        commentary_body = ""
        comm = item.get("artist_commentary")
        if isinstance(comm, dict):
            commentary_title = str(comm.get("original_title") or "").strip()
            commentary_body = str(comm.get("original_description") or "").strip()

        rating = normalize_rating(str(item.get("rating") or ""))
        md5 = str(item.get("md5") or "").strip().lower()
        post_url = f"{self.base_url}/posts/{post_id}" if self.base_url else ""

        return ExternalPost(
            site=self.site,
            post_id=post_id,
            post_url=post_url,
            pixiv_id=pixiv_id,
            md5=md5,
            rating=rating,
            tags_by_group=tags_by_group,
            artist_names=list(tags_by_group.get("artist", [])),
            score=_safe_int(item.get("score")),
            fav_count=_safe_int(item.get("fav_count")),
            width=_safe_int(item.get("image_width")),
            height=_safe_int(item.get("image_height")),
            file_url=normalize_url(str(item.get("file_url") or ""), self.base_url),
            sample_url=normalize_url(str(item.get("large_file_url") or ""), self.base_url),
            preview_url=normalize_url(str(item.get("preview_file_url") or ""), self.base_url),
            source_url=source_url,
            created_at=str(item.get("created_at") or "").strip(),
            commentary_title=commentary_title,
            commentary_body=commentary_body,
            page_hint=_extract_page_hint(source_url, pixiv_id),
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
            "limit": max(1, min(int(limit), 200)),
            "page": max(1, int(page)),
        }
        if clean_tags:
            params["tags"] = " ".join(clean_tags)
        data = await self._request_json(
            "/posts.json",
            params=params,
            headers=self._auth_headers,
        )
        return self._parse_posts(data)

    async def lookup_by_pixiv_id(self, pid: int) -> list[ExternalPost]:
        pid_int = int(pid)
        if pid_int <= 0:
            return []
        data = await self._request_json(
            "/posts.json",
            params={"tags": f"pixiv:{pid_int}", "limit": 100},
            headers=self._auth_headers,
        )
        return self._parse_posts(data)

    async def lookup_by_md5(self, md5: str) -> list[ExternalPost]:
        norm = (md5 or "").strip().lower()
        if not norm:
            return []
        data = await self._request_json(
            "/posts.json",
            params={"tags": f"md5:{norm}", "limit": 5},
            headers=self._auth_headers,
        )
        return self._parse_posts(data)

    async def fetch_commentary(self, post_id: str) -> tuple[str, str]:
        pid_str = str(post_id or "").strip()
        if not pid_str:
            return ("", "")
        try:
            data = await self._request_json(
                "/artist_commentaries.json",
                params={"search[post_id]": pid_str, "limit": 1},
                headers=self._auth_headers,
            )
        except BooruError:
            return ("", "")

        if isinstance(data, list) and data:
            first = data[0]
            if isinstance(first, dict):
                title = str(first.get("original_title") or "").strip()
                desc = str(first.get("original_description") or "").strip()
                return (title, desc)
        elif isinstance(data, dict):
            title = str(data.get("original_title") or "").strip()
            desc = str(data.get("original_description") or "").strip()
            return (title, desc)
        return ("", "")

    async def lookup_artist_pixiv_uid(self, artist_name: str) -> int | None:
        name = (artist_name or "").strip()
        if not name:
            return None
        try:
            data = await self._request_json(
                "/artists.json",
                params={"search[name]": name, "limit": 5, "only": "id,name,urls"},
                headers=self._auth_headers,
            )
        except BooruError:
            return None

        if not isinstance(data, list) or not data:
            return None

        # 优先精确匹配画师名，其次遍历返回列表
        target_lower = name.lower()
        ordered = sorted(
            [a for a in data if isinstance(a, dict)],
            key=lambda a: (str(a.get("name") or "").strip().lower() != target_lower,),
        )
        for artist in ordered:
            urls = artist.get("urls")
            if not isinstance(urls, list):
                continue
            active_urls: list[str] = []
            inactive_urls: list[str] = []
            for entry in urls:
                if isinstance(entry, dict):
                    u = str(entry.get("url") or "").strip()
                    if not u:
                        continue
                    if entry.get("is_active", True):
                        active_urls.append(u)
                    else:
                        inactive_urls.append(u)
                elif isinstance(entry, str) and entry.strip():
                    active_urls.append(entry.strip())

            for u in (*active_urls, *inactive_urls):
                uid = _extract_pixiv_uid_from_url(u)
                if uid:
                    return uid
        return None
