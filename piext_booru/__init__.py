# -*- coding: utf-8 -*-
"""外部图库（Booru）适配器包入口、站点配置归一化与 Provider 工厂。"""
from __future__ import annotations

from typing import Any

import aiohttp

from .base import (
    DEFAULT_USER_AGENT,
    BooruError,
    BooruProvider,
    ExternalPost,
    ProviderCapabilities,
    default_ssl_context,
    match_pixiv_source_url,
    normalize_rating,
    normalize_url,
    validate_download_url,
)
from .danbooru import Danbooru2Provider
from .dhash import DHASH_MAX_DISTANCE, compute_file_dhash, hamming_dhash
from .gelbooru import Gelbooru02Provider
from .library import (
    booru_library_stats,
    booru_root,
    booru_top_tags,
    cache_posts,
    delete_booru_work,
    get_booru_work,
    get_booru_work_by_site_post,
    get_cached_post,
    list_booru_works,
    prune_post_cache,
    save_booru_work,
    scan_booru_missing,
)
from .moebooru import MoebooruProvider
from .recovery import AI_GENERATED_TAGS, GORE_TAGS, RecoveryResult, recover_pixiv_work
from .sauce_recovery import (
    DEFAULT_RECOVERY_DAILY_LIMIT,
    SAUCE_RECOVERY_MASK,
    SauceOutcome,
    get_quota_snapshot,
    lookup_sauce_with_cache,
    parse_booru_link,
)
from .search import search_booru
from .tagdict import (
    default_tag_db_path,
    ensure_tag_db,
    lookup_zh_names,
    rebuild_tag_db,
    suggest_tags,
    tag_db_stats,
    translate_query,
)

IMPLEMENTED_SITES: tuple[str, ...] = (
    "danbooru",
    "yandere",
    "konachan",
    "gelbooru",
    "rule34",
    "safebooru",
)

DEFAULT_RECOVERY_ORDER: tuple[str, ...] = (
    "danbooru",
    "yandere",
    "konachan",
    "gelbooru",
    "rule34",
    "safebooru",
)

SITE_PROFILES: dict[str, dict[str, Any]] = {
    "danbooru": {
        "label": "Danbooru",
        "family": "danbooru2",
        "default_base_url": "https://danbooru.donmai.us",
        "default_enabled": True,
        "default_rate_limit": 1.5,
        "requires_auth": False,
        "implemented": True,
        "auth_fields": ("login", "api_key"),
        "note": "Danbooru2 协议，支持 pixiv:/md5: 直查与原日文标题/简介恢复（可选填 login + api_key 提额）",
    },
    "yandere": {
        "label": "Yande.re",
        "family": "moebooru",
        "default_base_url": "https://yande.re",
        "default_enabled": False,
        "default_rate_limit": 1.0,
        "requires_auth": False,
        "implemented": True,
        "auth_fields": (),
        "note": "Moebooru 协议，高分辨率/无损 PNG 原图丰富（可匿名访问）",
    },
    "konachan": {
        "label": "Konachan",
        "family": "moebooru",
        "default_base_url": "https://konachan.com",
        "default_enabled": False,
        "default_rate_limit": 1.0,
        "requires_auth": False,
        "implemented": True,
        "auth_fields": (),
        "note": "Moebooru 协议，高清壁纸向图库（可匿名访问）",
    },
    "gelbooru": {
        "label": "Gelbooru",
        "family": "gelbooru02",
        "default_base_url": "https://gelbooru.com",
        "default_enabled": False,
        "default_rate_limit": 1.5,
        "requires_auth": True,
        "implemented": True,
        "auth_fields": ("user_id", "api_key"),
        "note": "Gelbooru 0.2 协议，强制要求填写 user_id + api_key",
    },
    "rule34": {
        "label": "Rule34.xxx",
        "family": "gelbooru02",
        "default_base_url": "https://api.rule34.xxx",
        "default_enabled": False,
        "default_rate_limit": 1.5,
        "requires_auth": True,
        "implemented": True,
        "auth_fields": ("user_id", "api_key"),
        "note": "Gelbooru 0.2 协议，强制要求填写 user_id + api_key",
    },
    "safebooru": {
        "label": "Safebooru",
        "family": "gelbooru02",
        "default_base_url": "https://safebooru.org",
        "default_enabled": False,
        "default_rate_limit": 1.5,
        "requires_auth": False,
        "implemented": True,
        "auth_fields": (),
        "note": "Gelbooru 0.2 全年龄站，可匿名访问",
    },
}


def _to_bool(val: Any, default: bool) -> bool:
    if isinstance(val, bool):
        return val
    if isinstance(val, (int, float)):
        return bool(val)
    if isinstance(val, str):
        low = val.strip().lower()
        if low in ("1", "true", "yes", "on"):
            return True
        if low in ("0", "false", "no", "off"):
            return False
    return default


def _to_rate_limit(val: Any, default: float) -> float:
    try:
        num = float(val)
        if num > 0:
            return round(min(max(num, 0.1), 10.0), 3)
    except (TypeError, ValueError):
        pass
    return default


def _to_non_neg_int(val: Any, default: int) -> int:
    try:
        num = int(val)
        if num >= 0:
            return num
    except (TypeError, ValueError):
        pass
    return default


def _extract_raw_booru(cfg: dict[str, Any] | None) -> dict[str, Any]:
    if not isinstance(cfg, dict):
        return {}
    if isinstance(cfg.get("booru"), dict):
        return cfg["booru"]
    if any(k in cfg for k in ("sites", "q_as_r18", "recovery_order", "path_home", "random_score", "tag_csv_paths")):
        return cfg
    if "enabled" in cfg and "pixivcookie" not in cfg and "proxy" not in cfg:
        return cfg
    return {}


def normalize_booru_config(cfg: dict[str, Any] | None) -> dict[str, Any]:
    """归一化 config.json 中的 booru 配置段，完全向后兼容缺省字段。"""
    raw = _extract_raw_booru(cfg)
    raw_sites = raw.get("sites") if isinstance(raw.get("sites"), dict) else {}

    sites_out: dict[str, dict[str, Any]] = {}
    for site_key, profile in SITE_PROFILES.items():
        r_site = raw_sites.get(site_key) if isinstance(raw_sites.get(site_key), dict) else {}
        base_url = str(r_site.get("base_url") or "").strip() or profile["default_base_url"]
        entry: dict[str, Any] = {
            "enabled": _to_bool(r_site.get("enabled"), bool(profile["default_enabled"])),
            "base_url": base_url.rstrip("/"),
            "rate_limit": _to_rate_limit(r_site.get("rate_limit"), float(profile["default_rate_limit"])),
        }
        for auth_field in profile["auth_fields"]:
            entry[auth_field] = str(r_site.get(auth_field) or "").strip()
        sites_out[site_key] = entry

    raw_order = raw.get("recovery_order")
    order_out: list[str] = []
    if isinstance(raw_order, (list, tuple)):
        for s in raw_order:
            sk = str(s or "").strip().lower()
            if sk in SITE_PROFILES and sk not in order_out:
                order_out.append(sk)
    for sk in DEFAULT_RECOVERY_ORDER:
        if sk not in order_out:
            order_out.append(sk)

    raw_csv_paths = raw.get("tag_csv_paths")
    csv_paths_out: dict[str, str] = {}
    if isinstance(raw_csv_paths, dict):
        for k, v in raw_csv_paths.items():
            kk = str(k or "").strip().lower()
            vv = str(v or "").strip()
            if kk and vv:
                csv_paths_out[kk] = vv

    return {
        "enabled": _to_bool(raw.get("enabled"), True),
        "q_as_r18": _to_bool(raw.get("q_as_r18"), True),
        "recovery_order": order_out,
        "path_home": str(raw.get("path_home") or "").strip(),
        "random_score": _to_non_neg_int(raw.get("random_score"), 50),
        "tag_csv_paths": csv_paths_out,
        "sites": sites_out,
    }


def _build_provider_from_site_cfg(
    site_key: str,
    scfg: dict[str, Any],
    *,
    session: aiohttp.ClientSession | None = None,
    proxy: str | None = None,
) -> BooruProvider | None:
    profile = SITE_PROFILES.get(site_key)
    if not profile or site_key not in IMPLEMENTED_SITES:
        return None
    family = profile["family"]
    base_url = scfg["base_url"]
    rate_limit = scfg["rate_limit"]

    if family == "danbooru2":
        return Danbooru2Provider(
            site=site_key,
            base_url=base_url,
            login=scfg.get("login", ""),
            api_key=scfg.get("api_key", ""),
            rate_limit=rate_limit,
            session=session,
            proxy=proxy,
        )
    if family == "moebooru":
        return MoebooruProvider(
            site=site_key,
            base_url=base_url,
            rate_limit=rate_limit,
            session=session,
            proxy=proxy,
        )
    if family == "gelbooru02":
        return Gelbooru02Provider(
            site=site_key,
            base_url=base_url,
            user_id=scfg.get("user_id", ""),
            api_key=scfg.get("api_key", ""),
            requires_auth=bool(profile["requires_auth"]),
            rate_limit=rate_limit,
            session=session,
            proxy=proxy,
        )
    return None


def get_provider_by_site(
    cfg: dict[str, Any] | None,
    site: str,
    *,
    session: aiohttp.ClientSession | None = None,
    proxy: str | None = None,
) -> BooruProvider | None:
    """按站点名构造对应的 BooruProvider（不受该站当前 enabled 状态限制，用于外站补图等精准调用）。"""
    site_key = (site or "").strip().lower()
    if site_key not in IMPLEMENTED_SITES:
        return None
    bcfg = normalize_booru_config(cfg)
    scfg = bcfg["sites"].get(site_key)
    if not scfg:
        return None
    return _build_provider_from_site_cfg(site_key, scfg, session=session, proxy=proxy)


def get_enabled_providers(
    cfg: dict[str, Any] | None,
    session: aiohttp.ClientSession | None = None,
    proxy: str | None = None,
) -> list[BooruProvider]:
    """按 recovery_order 返回已启用且已实现的 BooruProvider 实例列表。"""
    bcfg = normalize_booru_config(cfg)
    if not bcfg["enabled"]:
        return []

    providers: list[BooruProvider] = []
    for site_key in bcfg["recovery_order"]:
        if site_key not in IMPLEMENTED_SITES:
            continue
        scfg = bcfg["sites"].get(site_key) or {}
        if not scfg.get("enabled"):
            continue
        prov = _build_provider_from_site_cfg(site_key, scfg, session=session, proxy=proxy)
        if prov is not None:
            providers.append(prov)
    return providers


__all__ = [
    "AI_GENERATED_TAGS",
    "BooruError",
    "BooruProvider",
    "DEFAULT_RECOVERY_ORDER",
    "DEFAULT_USER_AGENT",
    "DEFAULT_RECOVERY_DAILY_LIMIT",
    "DHASH_MAX_DISTANCE",
    "Danbooru2Provider",
    "ExternalPost",
    "GORE_TAGS",
    "Gelbooru02Provider",
    "IMPLEMENTED_SITES",
    "MoebooruProvider",
    "ProviderCapabilities",
    "RecoveryResult",
    "SAUCE_RECOVERY_MASK",
    "SITE_PROFILES",
    "SauceOutcome",
    "compute_file_dhash",
    "get_quota_snapshot",
    "hamming_dhash",
    "lookup_sauce_with_cache",
    "parse_booru_link",
    "booru_library_stats",
    "booru_root",
    "booru_top_tags",
    "cache_posts",
    "default_ssl_context",
    "default_tag_db_path",
    "delete_booru_work",
    "ensure_tag_db",
    "get_booru_work",
    "get_booru_work_by_site_post",
    "get_cached_post",
    "get_enabled_providers",
    "get_provider_by_site",
    "list_booru_works",
    "lookup_zh_names",
    "match_pixiv_source_url",
    "normalize_booru_config",
    "normalize_rating",
    "normalize_url",
    "prune_post_cache",
    "rebuild_tag_db",
    "recover_pixiv_work",
    "save_booru_work",
    "scan_booru_missing",
    "search_booru",
    "suggest_tags",
    "tag_db_stats",
    "translate_query",
    "validate_download_url",
]
