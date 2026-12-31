# -*- coding: utf-8 -*-
"""多站外站图库主动检索引擎（中译英、Danbooru 2-tag 防 422、客户端过滤、缓存与纠错建议）。"""
from __future__ import annotations

import sqlite3
from pathlib import Path
from typing import Any, Iterable

import aiohttp

from .base import BooruError, ExternalPost, normalize_rating
from .library import cache_posts
from .tagdict import suggest_tags, translate_query

_RATING_MODES: dict[str, frozenset[str]] = {
    "safe": frozenset({"g", "s"}),
    "normal": frozenset({"g", "s", "q"}),
    "r18": frozenset({"e"}),
    "all": frozenset({"g", "s", "q", "e"}),
    "g": frozenset({"g"}),
    "s": frozenset({"s"}),
    "q": frozenset({"q"}),
    "e": frozenset({"e"}),
}


def _allowed_ratings(rating_mode: str) -> tuple[str, frozenset[str]]:
    mode = (rating_mode or "normal").strip().lower()
    if mode not in _RATING_MODES:
        mode = "normal"
    return (mode, _RATING_MODES[mode])


def _server_rating_tag(site_key: str, mode: str) -> str:
    if mode == "all":
        return ""
    if site_key == "danbooru":
        if mode == "safe":
            return "rating:g,s"
        if mode == "normal":
            return "-rating:e"
        if mode == "r18":
            return "rating:e"
        return f"rating:{mode}"
    # Moebooru / Gelbooru 0.2
    if mode == "r18" or mode == "e":
        return "rating:e"
    if mode == "normal":
        return "-rating:e"
    if mode in ("safe", "g", "s"):
        return "rating:s"
    if mode == "q":
        return "rating:q"
    return ""


def _has_metatag(tags: list[str], prefix: str) -> bool:
    p = f"{prefix.lower()}:"
    neg_p = f"-{p}"
    return any(t.lower().startswith((p, neg_p)) for t in tags)


def _post_all_tags_lower(post: ExternalPost) -> set[str]:
    out: set[str] = set()
    for grp_tags in (post.tags_by_group or {}).values():
        for t in grp_tags:
            if t:
                out.add(t.strip().lower())
    return out


def _plan_query_tags(
    base_tags: list[str],
    *,
    site_key: str,
    max_tags: int,
    mode: str,
    eff_min_score: int,
) -> tuple[list[str], list[str], bool]:
    """拆分服务端标签与下沉到客户端的过滤条件，确保不超过 max_tags（特别是 Danbooru 2-tag 限制）。"""
    cap = max(1, int(max_tags or 2))
    clean_base = [t.strip() for t in base_tags if t and t.strip()]

    server_tags: list[str] = list(clean_base[:cap])
    overflow_tags: list[str] = list(clean_base[cap:])
    pushed_down = bool(overflow_tags)

    # rating 标签（若用户未手动写 rating: 且非 all）
    if mode != "all" and not _has_metatag(clean_base, "rating"):
        rtag = _server_rating_tag(site_key, mode)
        if rtag:
            if len(server_tags) + 1 <= cap:
                server_tags.append(rtag)
            else:
                pushed_down = True

    # score 标签（若 eff_min_score > 0 且用户未手动写 score:）
    if eff_min_score > 0 and not _has_metatag(clean_base, "score"):
        stag = f"score:>{eff_min_score}"
        if len(server_tags) + 1 <= cap:
            server_tags.append(stag)
        else:
            pushed_down = True

    return (server_tags, overflow_tags, pushed_down)


def _filter_posts_client(
    posts: list[ExternalPost],
    *,
    mode: str,
    allowed_ratings: frozenset[str],
    eff_min_score: int,
    overflow_tags: list[str],
    ban_set: set[str],
    user_has_rating: bool,
    limit: int,
) -> list[ExternalPost]:
    out: list[ExternalPost] = []
    for post in posts:
        if not user_has_rating and mode != "all":
            r = normalize_rating(post.rating) or "g"
            if r not in allowed_ratings:
                continue

        if eff_min_score > 0:
            sc = post.score if post.score is not None else 0
            if sc < eff_min_score:
                continue

        tags_lower = _post_all_tags_lower(post)
        if ban_set and (tags_lower & ban_set):
            continue

        if overflow_tags:
            matched = True
            for ot in overflow_tags:
                if ":" in ot:
                    continue
                if ot.startswith("-") and len(ot) > 1:
                    if ot[1:].lower() in tags_lower:
                        matched = False
                        break
                else:
                    if ot.lower() not in tags_lower:
                        matched = False
                        break
            if not matched:
                continue

        out.append(post)
        if len(out) >= limit:
            break
    return out


def _serialize_post(post: ExternalPost, *, saved_work_id: int | None = None) -> dict[str, Any]:
    flat_tags: list[str] = []
    seen: set[str] = set()
    for grp in ("artist", "copyright", "character", "general", "meta"):
        for t in (post.tags_by_group or {}).get(grp, []):
            if t and t not in seen:
                seen.add(t)
                flat_tags.append(t)
    for grp, grp_tags in (post.tags_by_group or {}).items():
        if grp in ("artist", "copyright", "character", "general", "meta"):
            continue
        for t in grp_tags:
            if t and t not in seen:
                seen.add(t)
                flat_tags.append(t)

    return {
        "site": post.site,
        "post_id": post.post_id,
        "post_url": post.post_url,
        "pixiv_id": post.pixiv_id,
        "md5": post.md5,
        "rating": post.rating,
        "tags_by_group": {k: list(v) for k, v in (post.tags_by_group or {}).items()},
        "tags": flat_tags,
        "artist_names": list(post.artist_names or []),
        "score": post.score,
        "fav_count": post.fav_count,
        "width": post.width,
        "height": post.height,
        "file_url": post.file_url,
        "sample_url": post.sample_url,
        "preview_url": post.preview_url,
        "source_url": post.source_url,
        "created_at": post.created_at,
        "saved_work_id": saved_work_id,
    }


def _lookup_saved_work_ids(
    conn: sqlite3.Connection | None,
    site_key: str,
    post_ids: list[str],
) -> dict[str, int]:
    if conn is None or not post_ids:
        return {}
    out: dict[str, int] = {}
    try:
        for idx in range(0, len(post_ids), 400):
            chunk = post_ids[idx : idx + 400]
            placeholders = ",".join("?" for _ in chunk)
            rows = conn.execute(
                f"SELECT post_id, id FROM booru_work WHERE site = ? AND post_id IN ({placeholders})",
                [site_key, *chunk],
            ).fetchall()
            for r in rows:
                out[str(r["post_id"])] = int(r["id"])
    except sqlite3.DatabaseError:
        return {}
    return out


def _last_non_metatag(query: str) -> str:
    tokens = [t.strip() for t in (query or "").split() if t.strip()]
    for tok in reversed(tokens):
        stem = tok[1:] if tok.startswith("-") and len(tok) > 1 else tok
        if stem and ":" not in stem:
            return stem
    return ""


async def search_booru(
    conn: sqlite3.Connection | None,
    cfg: dict[str, Any] | None,
    *,
    site: str,
    query: str = "",
    rating_mode: str = "normal",
    min_score: int = 0,
    page: int = 1,
    limit: int = 40,
    ban_tags: Iterable[str] | None = None,
    sugar_map: dict[str, str] | None = None,
    tag_db_path: Path | str | None = None,
    session: aiohttp.ClientSession | None = None,
    proxy: str | None = None,
) -> dict[str, Any]:
    """多站主动检索引擎：中译英 -> Danbooru 2-tag 保护 -> 翻译回退 -> 过滤 -> 缓存 -> 建议。"""
    from . import get_provider_by_site, normalize_booru_config

    site_key = (site or "").strip().lower()
    provider = get_provider_by_site(cfg, site_key, session=session, proxy=proxy)
    if provider is None:
        raise BooruError("config", f"unsupported booru site: {site_key}", site=site_key)

    bcfg = normalize_booru_config(cfg)
    mode, allowed_ratings = _allowed_ratings(rating_mode)
    page_num = max(1, int(page or 1))
    limit_num = max(1, min(int(limit or 40), 100))
    ban_set = {str(t).strip().lower() for t in (ban_tags or ()) if str(t or "").strip()}

    raw_tokens = [t.strip() for t in (query or "").split() if t.strip()]
    translated_tags, changed = translate_query(
        query,
        site=site_key,
        sugar_map=sugar_map,
        db_path=tag_db_path,
    )

    eff_min_score = max(0, int(min_score or 0))
    if not translated_tags and not raw_tokens:
        eff_min_score = max(eff_min_score, int(bcfg.get("random_score", 50)))

    max_tags = int(getattr(provider.capabilities, "max_tags", 2) or 2)
    if site_key == "danbooru":
        max_tags = min(max_tags, 2)

    async def _run_once(base_tags: list[str]) -> list[ExternalPost]:
        server_tags, overflow_tags, pushed_down = _plan_query_tags(
            base_tags,
            site_key=site_key,
            max_tags=max_tags,
            mode=mode,
            eff_min_score=eff_min_score,
        )
        fetch_limit = min(100, max(limit_num * 2, 60)) if (pushed_down or ban_set) else limit_num
        raw_posts = await provider.search_posts(
            server_tags,
            limit=fetch_limit,
            page=page_num,
        )
        return _filter_posts_client(
            raw_posts,
            mode=mode,
            allowed_ratings=allowed_ratings,
            eff_min_score=eff_min_score,
            overflow_tags=overflow_tags,
            ban_set=ban_set,
            user_has_rating=_has_metatag(base_tags, "rating"),
            limit=limit_num,
        )

    fallback_used = False
    posts = await _run_once(translated_tags)
    if not posts and changed and raw_tokens:
        fallback_used = True
        posts = await _run_once(raw_tokens)

    if conn is not None and posts:
        cache_posts(conn, posts)

    suggestions: list[dict[str, Any]] = []
    if not posts:
        last_tok = _last_non_metatag(query)
        if last_tok:
            suggestions = suggest_tags(last_tok, site=site_key, limit=5, db_path=tag_db_path)

    saved_map = _lookup_saved_work_ids(conn, site_key, [p.post_id for p in posts])
    serialized = [_serialize_post(p, saved_work_id=saved_map.get(p.post_id)) for p in posts]

    return {
        "ok": True,
        "site": site_key,
        "query": query,
        "translated_tags": translated_tags,
        "fallback_used": fallback_used,
        "rating_mode": mode,
        "page": page_num,
        "posts": serialized,
        "suggestions": suggestions,
    }
