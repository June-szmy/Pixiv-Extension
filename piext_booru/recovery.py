# -*- coding: utf-8 -*-
"""绝版 Pixiv 作品跨站补全编排（L1 Pixiv ID -> L2 MD5 -> L3 SauceNAO -> dHash 多页对齐与元数据合并）。"""
from __future__ import annotations

from dataclasses import dataclass, field
import inspect
import os
from pathlib import Path
import tempfile
from typing import Any, Awaitable, Callable

from .base import BooruError, BooruProvider, ExternalPost
from .dhash import DHASH_MAX_DISTANCE, compute_file_dhash, hamming_dhash
from .sauce_recovery import SauceOutcome, parse_booru_link

AI_GENERATED_TAGS: frozenset[str] = frozenset(
    {
        "ai-generated",
        "ai_generated",
        "novelai",
        "stable_diffusion",
        "midjourney",
        "nai_diffusion",
        "dall-e",
        "nijijourney",
    }
)

GORE_TAGS: frozenset[str] = frozenset({"gore", "guro"})

_TAG_CATEGORY_ORDER: tuple[str, ...] = (
    "artist",
    "copyright",
    "character",
    "general",
    "meta",
)

_HEX_CHARS: frozenset[str] = frozenset("0123456789abcdef")


@dataclass
class RecoveryResult:
    """单篇 Pixiv 作品跨站补全聚合结果。"""

    status: str  # "ok" | "not_found" | "error"
    primary_site: str = ""
    merged_meta: dict[str, Any] = field(default_factory=dict)
    refs: list[dict[str, Any]] = field(default_factory=list)
    errors: list[str] = field(default_factory=list)
    sauce: dict[str, Any] = field(default_factory=dict)


@dataclass
class _MatchedHit:
    provider: BooruProvider
    provider_rank: int
    post: ExternalPost
    page: int | None
    match_method: str
    confidence: float
    dhash_distance: int | None = None
    sauce_similarity: float | None = None
    sauce_index_name: str = ""
    sauce_url: str = ""


def _empty_merged_meta() -> dict[str, Any]:
    return {
        "title": "",
        "description": "",
        "artist_name": "",
        "artist_uid": None,
        "xrestrict": None,
        "ai_type": None,
        "tags": [],
    }


def _all_post_tags_lower(post: ExternalPost) -> set[str]:
    out: set[str] = set()
    for tags in post.tags_by_group.values():
        for t in tags:
            if t:
                out.add(t.strip().lower())
    return out


def _compute_xrestrict(posts: list[ExternalPost], *, q_as_r18: bool) -> int | None:
    """多 post 取最严格分级：e(+gore/guro)->2, e->1, q->(1 if q_as_r18 else 0), g/s->0。"""
    levels: list[int] = []
    for post in posts:
        rating = (post.rating or "").strip().lower()
        if rating == "e":
            tags_lower = _all_post_tags_lower(post)
            levels.append(2 if (tags_lower & GORE_TAGS) else 1)
        elif rating == "q":
            levels.append(1 if q_as_r18 else 0)
        elif rating in ("g", "s"):
            levels.append(0)
    return max(levels) if levels else None


def _compute_ai_type(posts: list[ExternalPost]) -> int | None:
    """仅当命中至少 1 条 post 时判定：命中 AI 标签 -> 2，否则 -> 0。"""
    if not posts:
        return None
    for post in posts:
        if _all_post_tags_lower(post) & AI_GENERATED_TAGS:
            return 2
    return 0


def _merge_tags(posts: list[ExternalPost]) -> list[tuple[str, str]]:
    """按固定分类顺序合并去重所有 post 的 (tag, category)。"""
    tag_to_cat: dict[str, str] = {}
    order: list[str] = []

    for cat in _TAG_CATEGORY_ORDER:
        for post in posts:
            for tag in post.tags_by_group.get(cat, []):
                t = tag.strip()
                if not t:
                    continue
                if t not in tag_to_cat:
                    tag_to_cat[t] = cat
                    order.append(t)
                elif tag_to_cat[t] == "general" and cat != "general":
                    tag_to_cat[t] = cat

    # 保留任何未知分类里的标签
    for post in posts:
        for cat, tags in post.tags_by_group.items():
            if cat in _TAG_CATEGORY_ORDER:
                continue
            for tag in tags:
                t = tag.strip()
                if t and t not in tag_to_cat:
                    tag_to_cat[t] = cat
                    order.append(t)

    return [(t, tag_to_cat[t]) for t in order]


def _serialize_ref(hit: _MatchedHit) -> dict[str, Any]:
    post = hit.post
    raw_meta: dict[str, Any] = {
        "pixiv_id": post.pixiv_id,
        "md5": post.md5,
        "rating": post.rating,
        "score": post.score,
        "fav_count": post.fav_count,
        "width": post.width,
        "height": post.height,
        "file_url": post.file_url,
        "sample_url": post.sample_url,
        "preview_url": post.preview_url,
        "source_url": post.source_url,
        "created_at": post.created_at,
        "artist_names": list(post.artist_names),
        "tags_by_group": {k: list(v) for k, v in post.tags_by_group.items()},
        "commentary_title": post.commentary_title,
        "commentary_body": post.commentary_body,
    }
    if hit.dhash_distance is not None:
        raw_meta["phash_distance"] = int(hit.dhash_distance)
    if hit.sauce_similarity is not None:
        raw_meta["sauce_similarity"] = float(hit.sauce_similarity)
    if hit.sauce_index_name:
        raw_meta["sauce_index_name"] = hit.sauce_index_name
    if hit.sauce_url:
        raw_meta["sauce_url"] = hit.sauce_url
    return {
        "page": hit.page,
        "site": post.site,
        "external_id": post.post_id,
        "external_url": post.post_url,
        "md5": post.md5,
        "match_method": hit.match_method,
        "confidence": hit.confidence,
        "status": "ok",
        "raw_meta": raw_meta,
    }


def _normalize_dhash(value: Any) -> str:
    s = str(value or "").strip().lower()
    if len(s) != 16 or any(c not in _HEX_CHARS for c in s):
        return ""
    return s


def _sauce_int(value: Any, default: int = 0) -> int:
    try:
        return int(value)
    except (TypeError, ValueError):
        return default


def _sauce_float(value: Any, default: float = 0.0) -> float:
    try:
        return float(value)
    except (TypeError, ValueError):
        return default


async def _default_dhash_fetcher(provider: BooruProvider, post: ExternalPost) -> str:
    """默认 dHash 获取：下载 preview_url（缺失时回退 sample_url）到临时文件后计算。"""
    url = (post.preview_url or post.sample_url or "").strip()
    if not url:
        return ""
    fd, tmp_name = tempfile.mkstemp(prefix="piext_dhash_", suffix=".img")
    os.close(fd)
    tmp_path = Path(tmp_name)
    try:
        await provider.download_file(url, tmp_path, max_bytes=10 * 1024 * 1024)
        return compute_file_dhash(tmp_path)
    finally:
        try:
            tmp_path.unlink(missing_ok=True)
        except OSError:
            pass


async def _call_dhash_fetcher(
    fetcher: Callable[[BooruProvider, ExternalPost], Awaitable[str]],
    provider: BooruProvider,
    post: ExternalPost,
) -> str:
    result = fetcher(provider, post)
    if inspect.isawaitable(result):
        result = await result
    return _normalize_dhash(result)


def _post_id_sort_key(post_id: Any) -> tuple[int, Any]:
    s = str(post_id or "").strip()
    if s.isdigit():
        return (0, int(s))
    return (1, s)


async def _align_unpaged_hits_by_dhash(
    hits: dict[tuple[str, str], _MatchedHit],
    matched_pages: set[int],
    local_pages_dhash: dict[int, str] | None,
    *,
    fetcher: Callable[[BooruProvider, ExternalPost], Awaitable[str]] | None,
    threshold: int,
    errors: list[str],
) -> None:
    """本地 dHash 与无页码命中一对一贪心对齐；最小距离并列或超阈值不配对。"""
    local: dict[int, str] = {}
    for raw_page, raw_hash in (local_pages_dhash or {}).items():
        try:
            pg = int(raw_page)
        except (TypeError, ValueError):
            continue
        h = _normalize_dhash(raw_hash)
        if h:
            local[pg] = h
    if len(local) < 2:
        return

    unassigned_pages = [p for p in sorted(local) if p not in matched_pages]
    unpaged_hits = [h for h in hits.values() if h.page is None]
    if not unassigned_pages or not unpaged_hits:
        return

    try:
        max_dist = max(0, min(64, int(threshold)))
    except (TypeError, ValueError):
        max_dist = DHASH_MAX_DISTANCE

    candidates: list[tuple[int, int, int, tuple[int, Any], tuple[str, str]]] = []
    for hit in unpaged_hits:
        post = hit.post
        key = (post.site, post.post_id)
        if fetcher is None and not (post.preview_url or post.sample_url):
            continue
        try:
            remote = await _call_dhash_fetcher(
                fetcher or _default_dhash_fetcher, hit.provider, post
            )
        except Exception as exc:  # noqa: BLE001
            errors.append(f"{post.site}(dhash:{post.post_id}): {exc}")
            continue
        if not remote:
            continue
        dists: list[tuple[int, int]] = []
        for page in unassigned_pages:
            dist = hamming_dhash(remote, local[page])
            if dist is not None:
                dists.append((dist, page))
        if not dists:
            continue
        min_dist = min(d for d, _ in dists)
        if min_dist > max_dist or sum(1 for d, _ in dists if d == min_dist) > 1:
            # 超阈值或多页与命中同样接近：整条跳过不配，防差分多页溢出误配
            continue
        best_page = min(p for d, p in dists if d == min_dist)
        candidates.append(
            (min_dist, best_page, hit.provider_rank, _post_id_sort_key(post.post_id), key)
        )

    candidates.sort(key=lambda item: item[:4])
    used_pages: set[int] = set()
    used_hits: set[tuple[str, str]] = set()
    for dist, page, _rank, _post_id, key in candidates:
        if page in used_pages or key in used_hits:
            continue
        hit = hits.get(key)
        if hit is None or hit.page is not None:
            continue
        hit.page = page
        hit.match_method = "phash"
        hit.confidence = round(max(0.5, 1.0 - (dist / 64.0)), 3)
        hit.dhash_distance = dist
        used_pages.add(page)
        used_hits.add(key)
        matched_pages.add(page)


def _pick_pixiv_sauce_hit(hits: list[Any], expected_pid: int) -> dict[str, Any] | None:
    """从 SauceNAO 命中里挑选与 expected_pid 一致、信息最完整/相似度最高的 Pixiv 结果。"""
    target_pid = _sauce_int(expected_pid)
    if target_pid <= 0:
        return None
    candidates: list[tuple[int, float, int, dict[str, Any]]] = []
    for raw in hits:
        if not isinstance(raw, dict):
            continue
        pixiv_id = _sauce_int(raw.get("pixiv_id"))
        if pixiv_id != target_pid:
            continue
        completeness = sum(
            1
            for key in ("title", "creator", "member_id")
            if raw.get(key) not in (None, "", 0)
        )
        sim = _sauce_float(raw.get("similarity"))
        candidates.append((completeness, sim, pixiv_id, raw))
    if not candidates:
        return None
    candidates.sort(key=lambda item: (item[0], item[1], item[2]), reverse=True)
    return candidates[0][3]


def _collect_mismatched_pixiv_ids(hits: list[Any], expected_pid: int) -> list[int]:
    """收集 SauceNAO 命中里与 expected_pid 不一致的其他 Pixiv ID（去重排序）。"""
    target_pid = _sauce_int(expected_pid)
    mismatched: set[int] = set()
    for raw in hits:
        if not isinstance(raw, dict):
            continue
        pixiv_id = _sauce_int(raw.get("pixiv_id"))
        if pixiv_id > 0 and pixiv_id != target_pid:
            mismatched.add(pixiv_id)
    return sorted(mismatched)


def _sauce_candidates_for_post(
    hit: dict[str, Any],
    provider_map: dict[str, tuple[int, BooruProvider]],
) -> list[tuple[int, str, BooruProvider, int, str]]:
    """从 SauceNAO 命中的 ext_urls / raw_source / url 中找出已启用站点的帖子链接。"""
    urls: list[str] = []
    ext_urls = hit.get("ext_urls")
    if isinstance(ext_urls, (list, tuple)):
        urls.extend(str(u).strip() for u in ext_urls if str(u or "").strip())
    raw_source = str(hit.get("raw_source") or "").strip()
    if raw_source:
        urls.append(raw_source)
    url_field = str(hit.get("url") or "").strip()
    if url_field:
        urls.append(url_field)

    found: list[tuple[int, str, BooruProvider, int, str]] = []
    seen: set[tuple[str, int]] = set()
    for u in urls:
        parsed = parse_booru_link(u)
        if not parsed:
            continue
        site, post_id = parsed
        if (site, post_id) in seen:
            continue
        entry = provider_map.get(site)
        if entry is None:
            continue
        seen.add((site, post_id))
        rank, provider = entry
        found.append((rank, site, provider, post_id, u))
    return found


async def recover_pixiv_work(
    providers: list[BooruProvider],
    pid: int,
    local_pages_md5: dict[int, str],
    *,
    q_as_r18: bool = True,
    need_artist_uid: bool = False,
    use_saucenao: bool = False,
    sauce_lookup: Callable[[], Awaitable[SauceOutcome]] | None = None,
    local_pages_dhash: dict[int, str] | None = None,
    dhash_fetcher: Callable[[BooruProvider, ExternalPost], Awaitable[str]] | None = None,
    dhash_threshold: int = DHASH_MAX_DISTANCE,
) -> RecoveryResult:
    """执行单篇绝版 Pixiv 作品的跨站元数据补全（L1 Pixiv ID -> L2 MD5 -> dHash / L3）。"""
    if not providers and not use_saucenao:
        return RecoveryResult(
            status="not_found",
            primary_site="",
            merged_meta=_empty_merged_meta(),
            refs=[],
            errors=[],
        )

    norm_local_md5: dict[int, str] = {}
    md5_to_pages: dict[str, list[int]] = {}
    for page, md5 in sorted((local_pages_md5 or {}).items(), key=lambda kv: int(kv[0])):
        p_int = int(page)
        m_str = str(md5 or "").strip().lower()
        if m_str:
            norm_local_md5[p_int] = m_str
            md5_to_pages.setdefault(m_str, []).append(p_int)

    hits: dict[tuple[str, str], _MatchedHit] = {}
    matched_pages: set[int] = set()
    errors: list[str] = []
    any_success_call = False
    auth_failed_sites: set[str] = set()

    def _pick_page_for_md5(md5_val: str) -> int | None:
        pages = md5_to_pages.get(md5_val)
        if not pages:
            return None
        for p in pages:
            if p not in matched_pages:
                return p
        return pages[0]

    # ---------- L1: 按 Pixiv ID 直查 ----------
    for rank, provider in enumerate(providers):
        if not (provider.capabilities.supports_pixiv_id or provider.capabilities.supports_source_wildcard):
            continue
        try:
            posts = await provider.lookup_by_pixiv_id(pid)
            any_success_call = True
        except BooruError as exc:
            if exc.kind == "auth_required":
                auth_failed_sites.add(provider.site)
            errors.append(f"{provider.site}(pixiv:{pid}): {exc}")
            continue
        except Exception as exc:
            errors.append(f"{provider.site}(pixiv:{pid}): {exc}")
            continue

        site_l1_keys: list[tuple[str, str]] = []
        for post in posts:
            key = (post.site, post.post_id)
            page: int | None = None
            confidence = 0.85

            if post.page_hint is not None:
                page = post.page_hint
                confidence = 0.95
            if post.md5 and post.md5 in md5_to_pages:
                md5_page = _pick_page_for_md5(post.md5)
                if page is None:
                    page = md5_page
                confidence = 1.0

            if key not in hits:
                hits[key] = _MatchedHit(
                    provider=provider,
                    provider_rank=rank,
                    post=post,
                    page=page,
                    match_method="pixiv_id",
                    confidence=confidence,
                )
                site_l1_keys.append(key)
            elif hits[key].page is None and page is not None:
                hits[key].page = page
                hits[key].confidence = max(hits[key].confidence, confidence)

            if page is not None:
                matched_pages.add(page)

        # 单页作品自动对齐：本地仅 page 0（或无本地文件）且当前站点 L1 仅命中 1 条无页码提示的 post
        is_single_page_local = (not norm_local_md5) or (set(norm_local_md5.keys()) == {0})
        if is_single_page_local and len(site_l1_keys) == 1:
            only_hit = hits[site_l1_keys[0]]
            if only_hit.page is None:
                only_hit.page = 0
                matched_pages.add(0)

    # ---------- L2: 对未匹配页按 MD5 补查 ----------
    unmatched_md5_pages: list[tuple[int, str]] = [
        (p, m) for p, m in sorted(norm_local_md5.items()) if p not in matched_pages
    ]
    queried_md5s: dict[str, list[tuple[BooruProvider, int, ExternalPost]]] = {}

    for page, md5 in unmatched_md5_pages:
        if md5 in queried_md5s:
            for provider, rank, post in queried_md5s[md5]:
                key = (post.site, post.post_id)
                if key not in hits:
                    hits[key] = _MatchedHit(
                        provider=provider,
                        provider_rank=rank,
                        post=post,
                        page=page,
                        match_method="md5",
                        confidence=1.0,
                    )
                    matched_pages.add(page)
            continue

        found_for_md5: list[tuple[BooruProvider, int, ExternalPost]] = []
        for rank, provider in enumerate(providers):
            if not provider.capabilities.supports_md5:
                continue
            if provider.site in auth_failed_sites:
                continue
            try:
                posts = await provider.lookup_by_md5(md5)
                any_success_call = True
            except BooruError as exc:
                if exc.kind == "auth_required":
                    auth_failed_sites.add(provider.site)
                errors.append(f"{provider.site}(md5:{md5[:8]}): {exc}")
                continue
            except Exception as exc:
                errors.append(f"{provider.site}(md5:{md5[:8]}): {exc}")
                continue

            if not posts:
                continue

            for post in posts:
                found_for_md5.append((provider, rank, post))
                key = (post.site, post.post_id)
                if key in hits:
                    if hits[key].page is None:
                        hits[key].page = page
                    hits[key].confidence = 1.0
                else:
                    hits[key] = _MatchedHit(
                        provider=provider,
                        provider_rank=rank,
                        post=post,
                        page=page,
                        match_method="md5",
                        confidence=1.0,
                    )
                matched_pages.add(page)
            # 按优先级瀑布流命中即止，节省后续站点配额
            break

        queried_md5s[md5] = found_for_md5

    # ---------- dHash 多页对齐（L2 之后、元数据聚合之前） ----------
    await _align_unpaged_hits_by_dhash(
        hits,
        matched_pages,
        local_pages_dhash,
        fetcher=dhash_fetcher,
        threshold=dhash_threshold,
        errors=errors,
    )

    # ---------- L3: SauceNAO 兜底（仅 L1/L2 全无命中时） ----------
    sauce_info: dict[str, Any] = {}
    pixiv_best: dict[str, Any] | None = None
    l3_error = False
    if use_saucenao:
        sauce_info = {"requested": True, "executed": False}
        if hits:
            sauce_info.update({
                "status": "skipped",
                "reason": "L1/L2 已命中，未触发 SauceNAO 兜底",
                "cached": False,
            })
        elif sauce_lookup is None:
            sauce_info.update({
                "status": "skipped",
                "reason": "未提供 sauce_lookup 回调，跳过 L3",
                "cached": False,
            })
        else:
            outcome: Any
            try:
                outcome = await sauce_lookup()
            except Exception as exc:  # noqa: BLE001
                outcome = SauceOutcome(
                    status="error",
                    reason=f"SauceNAO 回调异常：{type(exc).__name__}: {exc}",
                )
            status = str(getattr(outcome, "status", "") or "error")
            result_obj = getattr(outcome, "result", None)
            reason = str(getattr(outcome, "reason", "") or "")
            cached = bool(getattr(outcome, "cached", False))
            used_today = _sauce_int(getattr(outcome, "used_today", 0))
            daily_limit = _sauce_int(getattr(outcome, "daily_limit", 0))
            sauce_info.update({
                "executed": True,
                "status": status,
                "cached": cached,
                "used_today": used_today,
                "daily_limit": daily_limit,
                "reason": reason,
                "found": False,
            })

            if status == "error":
                l3_error = True
                errors.append("SauceNAO: " + (reason or "L3 兜底失败"))
            elif status == "ok" and isinstance(result_obj, dict):
                any_success_call = True
                raw_hits = result_obj.get("hits")
                if not isinstance(raw_hits, list):
                    raw_hits = []

                provider_map: dict[str, tuple[int, BooruProvider]] = {}
                for rank, prov in enumerate(providers):
                    provider_map.setdefault(prov.site, (rank, prov))

                l3_added = False
                for raw_hit in raw_hits:
                    if not isinstance(raw_hit, dict):
                        continue
                    sim = _sauce_float(raw_hit.get("similarity"))
                    hit_conf = round(max(0.0, min(1.0, sim / 100.0)), 3)
                    index_name = str(raw_hit.get("index_name") or "").strip()
                    sauce_url = str(raw_hit.get("url") or "").strip()
                    targets = _sauce_candidates_for_post(raw_hit, provider_map)
                    for rank, site, provider, post_id, _link in targets:
                        if site in auth_failed_sites:
                            continue
                        post: ExternalPost | None = None
                        try:
                            if hasattr(provider, "lookup_by_post_id"):
                                post = await provider.lookup_by_post_id(post_id)
                                any_success_call = True
                                if post is None:
                                    errors.append(
                                        f"{site}(sauce:id:{post_id}): post_id mismatch or missing"
                                    )
                                    continue
                                if str(post.post_id) != str(post_id):
                                    errors.append(
                                        f"{site}(sauce:id:{post_id}): post_id mismatch"
                                    )
                                    continue
                            else:
                                posts = await provider.search_posts(
                                    [f"id:{post_id}"], limit=1
                                )
                                any_success_call = True
                                if not posts:
                                    continue
                                for cand in posts:
                                    if str(cand.post_id) == str(post_id):
                                        post = cand
                                        break
                                if post is None:
                                    errors.append(
                                        f"{site}(sauce:id:{post_id}): post_id mismatch"
                                    )
                                    continue
                        except BooruError as exc:
                            if exc.kind == "auth_required":
                                auth_failed_sites.add(site)
                            errors.append(f"{site}(sauce:id:{post_id}): {exc}")
                            continue
                        except Exception as exc:  # noqa: BLE001
                            errors.append(f"{site}(sauce:id:{post_id}): {exc}")
                            continue
                        key = (post.site, post.post_id)
                        if key in hits:
                            continue
                        page: int | None = post.page_hint
                        if page is None and post.md5 and post.md5 in md5_to_pages:
                            page = _pick_page_for_md5(post.md5)
                        hits[key] = _MatchedHit(
                            provider=provider,
                            provider_rank=rank,
                            post=post,
                            page=page,
                            match_method="saucenao",
                            confidence=hit_conf,
                            sauce_similarity=round(sim, 1),
                            sauce_index_name=index_name,
                            sauce_url=sauce_url,
                        )
                        l3_added = True
                        if page is not None:
                            matched_pages.add(page)

                pixiv_best = _pick_pixiv_sauce_hit(raw_hits, pid)
                mismatched_pids = _collect_mismatched_pixiv_ids(raw_hits, pid)
                if mismatched_pids:
                    sauce_info["mismatched_pixiv_ids"] = mismatched_pids
                sauce_info["found"] = bool(l3_added or pixiv_best is not None)
                if l3_added:
                    await _align_unpaged_hits_by_dhash(
                        hits,
                        matched_pages,
                        local_pages_dhash,
                        fetcher=dhash_fetcher,
                        threshold=dhash_threshold,
                        errors=errors,
                    )
    # ---------- 无命中处理 ----------
    if not hits and pixiv_best is None:
        status = "error" if (l3_error or (errors and not any_success_call)) else "not_found"
        return RecoveryResult(
            status=status,
            primary_site="",
            merged_meta=_empty_merged_meta(),
            refs=[],
            errors=errors,
            sauce=sauce_info,
        )

    # ---------- 排序与元数据聚合 ----------
    ordered_hits = sorted(
        hits.values(),
        key=lambda h: (
            h.provider_rank,
            h.page if h.page is not None else 999999,
            -(h.post.score if h.post.score is not None else -10**9),
            h.post.post_id,
        ),
    )

    primary_site = ordered_hits[0].post.site if ordered_hits else "saucenao"

    # 拉取 commentary（优先首个/最高分支持 commentary 的命中，最多尝试 2 个候选 post 避免多页刷爆接口）
    commentary_candidates = sorted(
        [h for h in ordered_hits if h.provider.capabilities.supports_commentary],
        key=lambda h: (
            h.provider_rank,
            0 if h.page == 0 else 1,
            -(h.post.score if h.post.score is not None else -10**9),
            h.post.post_id,
        ),
    )
    title = ""
    description = ""
    fetched_comm_count = 0
    for cand in commentary_candidates:
        if cand.post.commentary_title or cand.post.commentary_body:
            title = cand.post.commentary_title
            description = cand.post.commentary_body
            break
        if fetched_comm_count >= 2:
            break
        fetched_comm_count += 1
        c_title, c_desc = await cand.provider.fetch_commentary(cand.post.post_id)
        cand.post.commentary_title = c_title
        cand.post.commentary_body = c_desc
        if c_title or c_desc:
            title = c_title
            description = c_desc
            break

    # L3 Pixiv 兜底：comments/commentary 未给标题时才回填
    if not title and pixiv_best is not None:
        title = str(pixiv_best.get("title") or "").strip()

    all_posts = [h.post for h in ordered_hits]

    # 画师名 & 按需反查 Pixiv UID
    artist_names: list[str] = []
    seen_artists: set[str] = set()
    for post in all_posts:
        for a in post.artist_names:
            an = a.strip()
            if an and an not in seen_artists:
                seen_artists.add(an)
                artist_names.append(an)

    artist_name = artist_names[0] if artist_names else ""
    artist_uid: int | None = None
    if need_artist_uid and artist_names:
        lookup_providers = [p for p in providers if p.capabilities.supports_artist_lookup]
        for prov in lookup_providers:
            for an in artist_names[:2]:
                uid = await prov.lookup_artist_pixiv_uid(an)
                if uid and uid > 0:
                    artist_uid = uid
                    break
            if artist_uid:
                break

    if pixiv_best is not None:
        if not artist_name:
            artist_name = str(pixiv_best.get("creator") or "").strip()
        if not artist_uid:
            member_id = _sauce_int(pixiv_best.get("member_id"))
            if member_id > 0:
                artist_uid = member_id

    merged_meta: dict[str, Any] = {
        "title": title,
        "description": description,
        "artist_name": artist_name,
        "artist_uid": artist_uid,
        "xrestrict": _compute_xrestrict(all_posts, q_as_r18=q_as_r18),
        "ai_type": _compute_ai_type(all_posts),
        "tags": _merge_tags(all_posts),
    }

    # 按 (site, external_id) 去重输出 refs
    refs: list[dict[str, Any]] = []
    seen_ref_keys: set[tuple[str, str]] = set()
    for hit in ordered_hits:
        rk = (hit.post.site, hit.post.post_id)
        if rk in seen_ref_keys:
            continue
        seen_ref_keys.add(rk)
        refs.append(_serialize_ref(hit))

    if pixiv_best is not None:
        pixiv_id = _sauce_int(pixiv_best.get("pixiv_id"))
        if pixiv_id > 0:
            rk = ("pixiv", str(pixiv_id))
            if rk not in seen_ref_keys:
                seen_ref_keys.add(rk)
                sim = _sauce_float(pixiv_best.get("similarity"))
                ext_urls_raw = pixiv_best.get("ext_urls")
                ext_urls_list = (
                    [str(u).strip() for u in ext_urls_raw if str(u or "").strip()]
                    if isinstance(ext_urls_raw, (list, tuple))
                    else []
                )
                raw_meta: dict[str, Any] = {
                    "pixiv_id": pixiv_id,
                    "title": str(pixiv_best.get("title") or "").strip(),
                    "artist_name": str(pixiv_best.get("creator") or "").strip(),
                    "member_id": _sauce_int(pixiv_best.get("member_id")),
                    "raw_source": str(pixiv_best.get("raw_source") or "").strip(),
                    "ext_urls": ext_urls_list,
                    "sauce_similarity": round(sim, 1),
                    "sauce_index_name": str(pixiv_best.get("index_name") or "").strip(),
                    "sauce_url": str(pixiv_best.get("url") or "").strip(),
                }
                refs.append({
                    "page": None,
                    "site": "pixiv",
                    "external_id": str(pixiv_id),
                    "external_url": f"https://www.pixiv.net/artworks/{pixiv_id}",
                    "md5": "",
                    "match_method": "saucenao",
                    "confidence": round(max(0.0, min(1.0, sim / 100.0)), 3),
                    "status": "ok",
                    "raw_meta": raw_meta,
                })

    if use_saucenao and sauce_info.get("executed"):
        sauce_info["found"] = bool(hits or pixiv_best is not None)

    return RecoveryResult(
        status="ok",
        primary_site=primary_site,
        merged_meta=merged_meta,
        refs=refs,
        errors=errors,
        sauce=sauce_info,
    )
