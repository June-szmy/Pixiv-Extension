# -*- coding: utf-8 -*-
"""外部图库（Booru）多站检索、代理预览、词库管理与独立外站离线图库 HTTP 路由。

设计为可由 piext_web.py 一行 register_booru_routes(app) 注册，
也可在单元测试中挂载到独立 aiohttp.web.Application 并注入临时配置/数据库/目录。
"""
from __future__ import annotations

import asyncio
import hashlib
import os
import sqlite3
import time
from pathlib import Path
from typing import Any, Callable
from urllib.parse import quote, urljoin, urlparse

import aiohttp
from aiohttp import web
from PIL import Image

import piext_net as net
from . import (
    DEFAULT_USER_AGENT,
    IMPLEMENTED_SITES,
    SITE_PROFILES,
    BooruError,
    ExternalPost,
    booru_library_stats,
    booru_root,
    booru_top_tags,
    default_ssl_context,
    default_tag_db_path,
    delete_booru_work,
    get_booru_work,
    get_booru_work_by_site_post,
    get_cached_post,
    get_provider_by_site,
    list_booru_works,
    lookup_zh_names,
    normalize_booru_config,
    rebuild_tag_db,
    save_booru_work,
    scan_booru_missing,
    search_booru,
    suggest_tags,
    tag_db_stats,
    validate_download_url,
)
from .base import _looks_like_html_or_cf, normalize_url

_TRUSTED_IMAGE_DOMAINS: tuple[str, ...] = (
    "donmai.us",
    "yande.re",
    "konachan.com",
    "konachan.net",
    "gelbooru.com",
    "rule34.xxx",
    "safebooru.org",
)

_REDIRECT_STATUSES: frozenset[int] = frozenset({301, 302, 303, 307, 308})
_PROXY_MAX_BYTES: int = 25 * 1024 * 1024
_PROXY_MAX_REDIRECTS: int = 5
_VALID_IMG_EXTS: frozenset[str] = frozenset({".jpg", ".jpeg", ".png", ".webp", ".gif", ".bmp"})
_THUMB_MAX_SIZE: tuple[int, int] = (480, 480)


def _default_load_cfg() -> dict[str, Any]:
    try:
        import piext_web as webmod

        return webmod.read_config()
    except Exception:
        return {}


def _default_db_path() -> Path:
    import pixiv_watch as pw

    return Path(pw.DB_PATH)


def _safe_under(root: Path, raw: str | Path) -> Path | None:
    """将目标路径严格收敛在 root 目录内，防止路径穿越。"""
    try:
        base = root.resolve()
        raw_p = Path(raw)
        target = raw_p.resolve() if raw_p.is_absolute() else (base / raw_p).resolve()
    except (OSError, ValueError):
        return None
    if target == base or base not in target.parents:
        return None
    return target


def _host_matches_domain(host: str, domain: str) -> bool:
    h = (host or "").strip().lower().rstrip(".")
    d = (domain or "").strip().lower().rstrip(".")
    if not h or not d:
        return False
    return h == d or h.endswith("." + d)


def _is_trusted_proxy_host(host: str, extra_hosts: set[str]) -> bool:
    h = (host or "").strip().lower().rstrip(".")
    if not h:
        return False
    if h in extra_hosts:
        return True
    for dom in _TRUSTED_IMAGE_DOMAINS:
        if _host_matches_domain(h, dom):
            return True
    return False


def _site_extra_hosts(bcfg: dict[str, Any], site_key: str) -> set[str]:
    hosts: set[str] = set()
    scfg = (bcfg.get("sites") or {}).get(site_key) or {}
    base_url = str(scfg.get("base_url") or "").strip()
    if base_url:
        h = (urlparse(base_url).hostname or "").strip().lower().rstrip(".")
        if h:
            hosts.add(h)
    return hosts


def _open_conn(db_path: Path) -> sqlite3.Connection:
    conn = sqlite3.connect(str(db_path), timeout=30)
    conn.row_factory = sqlite3.Row
    return conn


def _load_ban_and_sugar(db_path: Path) -> tuple[set[str], dict[str, str]]:
    if not db_path.is_file():
        return (set(), {})
    conn = _open_conn(db_path)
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
        return (bans, sugars)
    finally:
        conn.close()


def _first_enabled_site(bcfg: dict[str, Any]) -> str:
    if not bcfg.get("enabled", True):
        return ""
    sites = bcfg.get("sites") or {}
    for sk in bcfg.get("recovery_order") or IMPLEMENTED_SITES:
        if sk in IMPLEMENTED_SITES and (sites.get(sk) or {}).get("enabled"):
            return sk
    return ""


def _proxy_img_url(site_key: str, raw_url: str) -> str:
    u = str(raw_url or "").strip()
    if not u:
        return ""
    return f"/api/booru/proxyimg?site={quote(site_key, safe='')}&url={quote(u, safe='')}"


def _extract_ext_from_url(url: str) -> str:
    path = urlparse(url or "").path or ""
    ext = Path(path).suffix.lower()
    if ext in _VALID_IMG_EXTS:
        return ext
    return ".jpg"


def _verify_image_sync(path: Path) -> None:
    with Image.open(path) as im:
        im.verify()


def _ensure_booru_thumb_sync(src: Path, thumb_path: Path) -> Path:
    thumb_path.parent.mkdir(parents=True, exist_ok=True)
    try:
        if thumb_path.is_file() and thumb_path.stat().st_mtime >= src.stat().st_mtime:
            return thumb_path
    except OSError:
        pass

    tmp_path = thumb_path.with_name(f".{thumb_path.name}.{os.getpid()}.{time.monotonic_ns()}.tmp")
    try:
        with Image.open(src) as im:
            im.thumbnail(_THUMB_MAX_SIZE)
            if im.mode not in ("RGB", "L"):
                if im.mode in ("RGBA", "LA") or (im.mode == "P" and "transparency" in im.info):
                    bg = Image.new("RGB", im.size, (255, 255, 255))
                    rgba = im.convert("RGBA")
                    bg.paste(rgba, mask=rgba.split()[-1])
                    out_im = bg
                else:
                    out_im = im.convert("RGB")
            else:
                out_im = im.convert("RGB") if im.mode == "L" else im
            out_im.save(tmp_path, format="JPEG", quality=85, optimize=True)
        os.replace(tmp_path, thumb_path)
        return thumb_path
    finally:
        if tmp_path.exists():
            tmp_path.unlink(missing_ok=True)


def _post_from_cached_or_dict(raw: dict[str, Any], site_key: str, post_id: str) -> dict[str, Any]:
    out = dict(raw or {})
    out["site"] = str(out.get("site") or site_key).strip().lower()
    out["post_id"] = str(out.get("post_id") or post_id).strip()
    return out


def register_booru_routes(
    app: web.Application,
    *,
    load_cfg: Callable[[], dict[str, Any]] | None = None,
    save_cfg: Callable[[dict[str, Any]], Any] | None = None,
    db_path_fn: Callable[[], Path | str] | None = None,
    base_dir: Path | str | None = None,
    thumb_dir: Path | str | None = None,
) -> None:
    """向 aiohttp.web.Application 注册全部外部图库检索与独立离线库 API。"""
    _cfg_fn = load_cfg or _default_load_cfg
    _db_fn = db_path_fn or _default_db_path
    _base = Path(base_dir).resolve() if base_dir is not None else Path(__file__).resolve().parents[1]
    _thumbs = Path(thumb_dir).resolve() if thumb_dir is not None else (_base / "Cache" / "thumbs")
    _ = save_cfg  # 保留参数签名，兼容外部调用约定

    reload_lock = asyncio.Lock()

    def _get_db_path() -> Path:
        return Path(_db_fn())

    def _get_tag_db_path() -> Path:
        return default_tag_db_path(_base)

    def _get_csv_paths(cfg: dict[str, Any]) -> dict[str, Path | str] | None:
        bcfg = normalize_booru_config(cfg)
        raw_paths = bcfg.get("tag_csv_paths")
        if isinstance(raw_paths, dict) and raw_paths:
            return dict(raw_paths)
        return {
            "danbooru": _base / "data" / "danbooru_tags.csv",
            "yandere": _base / "data" / "yande_tags.csv",
        }

    # ------------------------------------------------------------------
    # 1. GET /api/booru/search
    # ------------------------------------------------------------------
    async def h_booru_search(request: web.Request) -> web.Response:
        cfg = _cfg_fn()
        bcfg = normalize_booru_config(cfg)
        q = request.query

        site_key = str(q.get("site") or "").strip().lower()
        if not site_key:
            site_key = _first_enabled_site(bcfg)
        if not site_key:
            return web.json_response(
                {"ok": False, "error": "没有已启用的外部图库站点，请先在「Booru 图库」设置页开启"},
                status=400,
            )
        if site_key not in IMPLEMENTED_SITES:
            return web.json_response(
                {"ok": False, "error": f"不支持的外部图库站点：{site_key}"},
                status=400,
            )

        query_str = str(q.get("q") or "").strip()
        rating = str(q.get("rating") or "normal").strip().lower()
        try:
            min_score = max(0, int(q.get("min_score") or 0))
        except ValueError:
            min_score = 0
        try:
            page = max(1, int(q.get("page") or 1))
        except ValueError:
            page = 1
        try:
            limit = max(1, min(60, int(q.get("limit") or 30)))
        except ValueError:
            limit = 30

        db_path = _get_db_path()
        tag_db = _get_tag_db_path()
        ban_tags, sugar_map = await asyncio.to_thread(_load_ban_and_sugar, db_path)
        proxy = net.proxy_for(cfg, "booru")

        conn: sqlite3.Connection | None = None
        if db_path.is_file():
            conn = _open_conn(db_path)

        connector = aiohttp.TCPConnector(ssl=default_ssl_context())
        try:
            async with aiohttp.ClientSession(
                timeout=aiohttp.ClientTimeout(total=30),
                connector=connector,
            ) as sess:
                result = await search_booru(
                    conn,
                    cfg,
                    site=site_key,
                    query=query_str,
                    rating_mode=rating,
                    min_score=min_score,
                    page=page,
                    limit=limit,
                    ban_tags=ban_tags,
                    sugar_map=sugar_map,
                    tag_db_path=tag_db,
                    session=sess,
                    proxy=proxy,
                )
        except BooruError as exc:
            status_code = 400 if exc.kind == "config" else (429 if exc.kind == "rate_limit" else 502)
            return web.json_response(
                {"ok": False, "error": exc.message, "kind": exc.kind, "site": site_key},
                status=status_code,
            )
        except Exception as exc:  # noqa: BLE001
            return web.json_response(
                {"ok": False, "error": f"{type(exc).__name__}: {exc}", "site": site_key},
                status=502,
            )
        finally:
            if conn is not None:
                conn.close()

        posts = result.get("posts") or []
        all_tags: list[str] = []
        for post in posts:
            prev_u = str(post.get("preview_url") or post.get("sample_url") or post.get("file_url") or "").strip()
            samp_u = str(post.get("sample_url") or post.get("file_url") or prev_u).strip()
            post["proxy_preview_url"] = _proxy_img_url(site_key, prev_u)
            post["proxy_sample_url"] = _proxy_img_url(site_key, samp_u)
            for t in post.get("tags") or []:
                if t:
                    all_tags.append(str(t))

        tag_zh: dict[str, str] = {}
        if tag_db.is_file() and all_tags:
            try:
                looked = await asyncio.to_thread(lookup_zh_names, all_tags, site=site_key, db_path=tag_db)
                tag_zh = {
                    en: str(info.get("zh_name") or "")
                    for en, info in looked.items()
                    if info.get("zh_name")
                }
            except Exception:
                tag_zh = {}

        result["tag_zh"] = tag_zh
        return web.json_response(result)

    # ------------------------------------------------------------------
    # 2. GET /api/booru/suggest
    # ------------------------------------------------------------------
    async def h_booru_suggest(request: web.Request) -> web.Response:
        q = str(request.query.get("q") or "").strip()
        site_key = str(request.query.get("site") or "danbooru").strip().lower()
        try:
            limit = max(1, min(30, int(request.query.get("limit") or 8)))
        except ValueError:
            limit = 8

        tag_db = _get_tag_db_path()
        if not tag_db.is_file():
            return web.json_response({"ok": True, "items": [], "db_ready": False})
        if not q:
            return web.json_response({"ok": True, "items": [], "db_ready": True})

        items = await asyncio.to_thread(suggest_tags, q, site=site_key, limit=limit, db_path=tag_db)
        return web.json_response({"ok": True, "items": items, "db_ready": True})

    # ------------------------------------------------------------------
    # 3. GET /api/booru/proxyimg
    # ------------------------------------------------------------------
    async def h_booru_proxyimg(request: web.Request) -> web.Response:
        site_key = str(request.query.get("site") or "danbooru").strip().lower()
        raw_url = str(request.query.get("url") or "").strip()
        if not raw_url:
            return web.json_response({"ok": False, "error": "缺少图片 url 参数"}, status=400)

        cfg = _cfg_fn()
        bcfg = normalize_booru_config(cfg)
        extra_hosts = _site_extra_hosts(bcfg, site_key)

        try:
            current_url = validate_download_url(raw_url, site=site_key, allow_local=False)
        except BooruError as exc:
            return web.json_response({"ok": False, "error": exc.message}, status=403)

        init_host = (urlparse(current_url).hostname or "").strip().lower().rstrip(".")
        if not _is_trusted_proxy_host(init_host, extra_hosts):
            return web.json_response(
                {"ok": False, "error": f"拒绝代理非白名单域名：{init_host}"},
                status=403,
            )

        proxy = net.proxy_for(cfg, "booru")
        prov = get_provider_by_site(cfg, site_key, proxy=proxy)
        req_headers = prov.image_headers() if prov is not None else {"User-Agent": DEFAULT_USER_AGENT}

        connector = aiohttp.TCPConnector(ssl=default_ssl_context())
        try:
            async with aiohttp.ClientSession(
                timeout=aiohttp.ClientTimeout(total=30),
                connector=connector,
            ) as sess:
                for hop in range(_PROXY_MAX_REDIRECTS + 1):
                    async with sess.get(
                        current_url,
                        headers=req_headers,
                        proxy=proxy,
                        allow_redirects=False,
                    ) as resp:
                        status = resp.status
                        if status in _REDIRECT_STATUSES:
                            location = str(resp.headers.get("Location") or "").strip()
                            if not location:
                                return web.json_response({"ok": False, "error": "重定向缺少 Location"}, status=502)
                            if hop >= _PROXY_MAX_REDIRECTS:
                                return web.json_response({"ok": False, "error": "图片代理重定向次数过多"}, status=502)
                            next_url = urljoin(current_url, location)
                            try:
                                current_url = validate_download_url(next_url, site=site_key, allow_local=False)
                            except BooruError as exc:
                                return web.json_response({"ok": False, "error": exc.message}, status=403)
                            next_host = (urlparse(current_url).hostname or "").strip().lower().rstrip(".")
                            if not _is_trusted_proxy_host(next_host, extra_hosts):
                                return web.json_response(
                                    {"ok": False, "error": f"重定向目标域名不在白名单：{next_host}"},
                                    status=403,
                                )
                            continue

                        content_type = str(resp.headers.get("Content-Type") or "")
                        if _looks_like_html_or_cf(content_type, ""):
                            return web.json_response(
                                {"ok": False, "error": f"上游返回了 HTML/风控页（{content_type}）"},
                                status=502,
                            )

                        if status != 200:
                            return web.json_response(
                                {"ok": False, "error": f"上游图片请求失败：HTTP {status}"},
                                status=502,
                            )

                        cl_header = resp.headers.get("Content-Length")
                        if cl_header:
                            try:
                                if int(cl_header) > _PROXY_MAX_BYTES:
                                    return web.json_response(
                                        {"ok": False, "error": "图片体积超过 25MB 代理上限"},
                                        status=413,
                                    )
                            except ValueError:
                                pass

                        buf = bytearray()
                        first_chunk = True
                        async for chunk in resp.content.iter_chunked(65536):
                            if not chunk:
                                continue
                            if first_chunk:
                                first_chunk = False
                                head_txt = chunk[:512].decode("utf-8", errors="ignore")
                                if _looks_like_html_or_cf(content_type, head_txt):
                                    return web.json_response(
                                        {"ok": False, "error": "上游响应内容为 HTML/风控页"},
                                        status=502,
                                    )
                            buf.extend(chunk)
                            if len(buf) > _PROXY_MAX_BYTES:
                                return web.json_response(
                                    {"ok": False, "error": "图片体积超过 25MB 代理上限"},
                                    status=413,
                                )

                        if not buf:
                            return web.json_response({"ok": False, "error": "上游图片响应为空"}, status=502)

                        mime = content_type.split(";", 1)[0].strip().lower()
                        if not mime or not mime.startswith("image/"):
                            mime = "application/octet-stream"
                        return web.Response(
                            body=bytes(buf),
                            content_type=mime,
                            headers={"Cache-Control": "private, max-age=3600"},
                        )
        except (aiohttp.ClientError, asyncio.TimeoutError) as exc:
            return web.json_response({"ok": False, "error": f"图片代理网络错误：{exc}"}, status=502)

        return web.json_response({"ok": False, "error": "图片代理未收到有效响应"}, status=502)

    # ------------------------------------------------------------------
    # 4. POST /api/booru/save
    # ------------------------------------------------------------------
    async def h_booru_save(request: web.Request) -> web.Response:
        try:
            body = await request.json()
        except Exception:
            return web.json_response({"ok": False, "error": "请求体必须是 JSON"}, status=400)
        if not isinstance(body, dict):
            return web.json_response({"ok": False, "error": "请求体必须是对象"}, status=400)

        site_key = str(body.get("site") or "").strip().lower()
        post_id = str(body.get("post_id") or "").strip()
        if not site_key or site_key not in IMPLEMENTED_SITES:
            return web.json_response({"ok": False, "error": f"不支持的站点：{site_key}"}, status=400)
        if not post_id:
            return web.json_response({"ok": False, "error": "缺少 post_id"}, status=400)

        cfg = _cfg_fn()
        bcfg = normalize_booru_config(cfg)
        root = booru_root(cfg, base_dir=_base)
        db_path = _get_db_path()
        proxy = net.proxy_for(cfg, "booru")

        def _check_existing_and_cache() -> tuple[dict[str, Any] | None, dict[str, Any] | None]:
            conn = _open_conn(db_path)
            try:
                existing = get_booru_work_by_site_post(conn, site_key, post_id)
                if existing and int(existing.get("missing") or 0) == 0:
                    rel = str(existing.get("file") or "").strip()
                    safe_p = _safe_under(root, rel) if rel else None
                    if safe_p is not None and safe_p.is_file():
                        return (existing, None)
                cached = get_cached_post(conn, site_key, post_id)
                return (None, cached)
            finally:
                conn.close()

        existing, cached = await asyncio.to_thread(_check_existing_and_cache)
        if existing is not None:
            return web.json_response({"ok": True, "already_exists": True, "work": existing})

        post_data: ExternalPost | dict[str, Any] | None = cached
        connector = aiohttp.TCPConnector(ssl=default_ssl_context())
        async with aiohttp.ClientSession(
            timeout=aiohttp.ClientTimeout(total=60),
            connector=connector,
        ) as sess:
            provider = get_provider_by_site(cfg, site_key, session=sess, proxy=proxy)
            if provider is None:
                return web.json_response({"ok": False, "error": f"无法初始化站点适配器：{site_key}"}, status=400)

            if post_data is None:
                try:
                    found = await provider.search_posts([f"id:{post_id}"], limit=1, page=1)
                    if found:
                        post_data = found[0]
                except BooruError:
                    post_data = None

            if post_data is None and isinstance(body.get("post"), dict):
                fallback_post = _post_from_cached_or_dict(body["post"], site_key, post_id)
                if fallback_post.get("file_url") or fallback_post.get("sample_url"):
                    post_data = fallback_post

            if post_data is None:
                return web.json_response(
                    {"ok": False, "error": f"未找到 {site_key} #{post_id} 的帖子元数据"},
                    status=404,
                )

            if isinstance(post_data, ExternalPost):
                file_url = normalize_url(post_data.file_url, provider.base_url)
                sample_url = normalize_url(post_data.sample_url, provider.base_url)
                md5_val = str(post_data.md5 or "").strip().lower()
            else:
                file_url = normalize_url(str(post_data.get("file_url") or ""), provider.base_url)
                sample_url = normalize_url(str(post_data.get("sample_url") or ""), provider.base_url)
                md5_val = str(post_data.get("md5") or "").strip().lower()

            urls_to_try = [u for u in (file_url, sample_url) if u]
            if not urls_to_try:
                return web.json_response(
                    {"ok": False, "error": f"{site_key} #{post_id} 缺少可下载图片地址"},
                    status=400,
                )

            md58 = (md5_val[:8] if len(md5_val) >= 8 else hashlib.md5(f"{site_key}:{post_id}".encode()).hexdigest()[:8])
            site_dir = root / site_key
            site_dir.mkdir(parents=True, exist_ok=True)

            last_err: str = ""
            final_path: Path | None = None
            for cand_url in urls_to_try:
                ext = _extract_ext_from_url(cand_url)
                dest = site_dir / f"{post_id}_{md58}{ext}"
                tmp_path = site_dir / f".{post_id}_{md58}.{os.getpid()}.{time.monotonic_ns()}.tmp{ext}"
                try:
                    await provider.download_file(cand_url, tmp_path)
                    await asyncio.to_thread(_verify_image_sync, tmp_path)
                    await asyncio.to_thread(os.replace, tmp_path, dest)
                    final_path = dest
                    break
                except Exception as exc:  # noqa: BLE001
                    last_err = str(exc)
                    if tmp_path.exists():
                        tmp_path.unlink(missing_ok=True)

            if final_path is None:
                return web.json_response(
                    {"ok": False, "error": f"下载或校验图片失败：{last_err or '未知错误'}"},
                    status=502,
                )

        def _save_to_db() -> dict[str, Any]:
            conn = _open_conn(db_path)
            try:
                return save_booru_work(
                    conn,
                    root,
                    post_data,
                    final_path,
                    q_as_r18=bool(bcfg.get("q_as_r18", True)),
                )
            finally:
                conn.close()

        try:
            work = await asyncio.to_thread(_save_to_db)
        except Exception as exc:  # noqa: BLE001
            return web.json_response({"ok": False, "error": f"入库失败：{exc}"}, status=500)

        return web.json_response({"ok": True, "already_exists": False, "work": work})

    # ------------------------------------------------------------------
    # 5. GET /api/booru/tags/stats & POST /api/booru/tags/reload
    # ------------------------------------------------------------------
    async def h_booru_tags_stats(request: web.Request) -> web.Response:
        cfg = _cfg_fn()
        tag_db = _get_tag_db_path()
        csv_paths = _get_csv_paths(cfg)
        stats = await asyncio.to_thread(tag_db_stats, db_path=tag_db, csv_paths=csv_paths)
        return web.json_response({"ok": True, **stats})

    async def h_booru_tags_reload(request: web.Request) -> web.Response:
        if reload_lock.locked():
            return web.json_response(
                {"ok": False, "error": "词库正在构建/重载中，请稍候"},
                status=409,
            )
        async with reload_lock:
            cfg = _cfg_fn()
            tag_db = _get_tag_db_path()
            csv_paths = _get_csv_paths(cfg)
            try:
                rebuilt = await asyncio.to_thread(rebuild_tag_db, db_path=tag_db, csv_paths=csv_paths)
                stats = await asyncio.to_thread(tag_db_stats, db_path=tag_db, csv_paths=csv_paths)
            except Exception as exc:  # noqa: BLE001
                return web.json_response({"ok": False, "error": f"词库重建失败：{exc}"}, status=500)
            return web.json_response({"ok": True, "rebuilt": rebuilt, **stats})

    # ------------------------------------------------------------------
    # 6. GET /api/booru_lib/stats
    # ------------------------------------------------------------------
    async def h_booru_lib_stats(request: web.Request) -> web.Response:
        cfg = _cfg_fn()
        root = booru_root(cfg, base_dir=_base)
        db_path = _get_db_path()

        def _query() -> dict[str, Any]:
            conn = _open_conn(db_path)
            try:
                return booru_library_stats(conn)
            finally:
                conn.close()

        stats = await asyncio.to_thread(_query)
        site_labels = {k: str(v.get("label") or k) for k, v in SITE_PROFILES.items()}
        return web.json_response({"ok": True, **stats, "root": str(root), "site_labels": site_labels})

    # ------------------------------------------------------------------
    # 7. GET /api/booru_lib/works
    # ------------------------------------------------------------------
    async def h_booru_lib_works(request: web.Request) -> web.Response:
        q = request.query
        site = str(q.get("site") or "").strip().lower()
        tag = str(q.get("tag") or "").strip()
        rating = str(q.get("rating") or "").strip().lower()
        search_q = str(q.get("q") or "").strip()
        sort = str(q.get("sort") or "newest").strip().lower()
        try:
            page = max(1, int(q.get("page") or 1))
        except ValueError:
            page = 1
        try:
            per_page = max(1, min(200, int(q.get("per_page") or 60)))
        except ValueError:
            per_page = 60

        db_path = _get_db_path()
        tag_db = _get_tag_db_path()

        def _query() -> dict[str, Any]:
            conn = _open_conn(db_path)
            try:
                return list_booru_works(
                    conn,
                    site=site,
                    tag=tag,
                    rating=rating,
                    q=search_q,
                    sort=sort,
                    page=page,
                    per_page=per_page,
                )
            finally:
                conn.close()

        res = await asyncio.to_thread(_query)
        tag_zh: dict[str, str] = {}
        if tag_db.is_file() and res.get("items"):
            all_tags: list[str] = []
            for item in res["items"]:
                for t in item.get("tags") or []:
                    if t:
                        all_tags.append(str(t))
            if all_tags:
                try:
                    looked = await asyncio.to_thread(
                        lookup_zh_names,
                        all_tags,
                        site=site or "danbooru",
                        db_path=tag_db,
                    )
                    tag_zh = {
                        en: str(info.get("zh_name") or "")
                        for en, info in looked.items()
                        if info.get("zh_name")
                    }
                except Exception:
                    tag_zh = {}

        return web.json_response({"ok": True, **res, "tag_zh": tag_zh})

    # ------------------------------------------------------------------
    # 8. GET /api/booru_lib/work/{id}
    # ------------------------------------------------------------------
    async def h_booru_lib_work(request: web.Request) -> web.Response:
        raw_id = str(request.match_info.get("id") or "").strip()
        if not raw_id.isdigit():
            return web.json_response({"ok": False, "error": "id 必须是数字"}, status=400)
        work_id = int(raw_id)
        db_path = _get_db_path()
        tag_db = _get_tag_db_path()

        def _query() -> dict[str, Any] | None:
            conn = _open_conn(db_path)
            try:
                return get_booru_work(conn, work_id)
            finally:
                conn.close()

        work = await asyncio.to_thread(_query)
        if work is None:
            return web.json_response({"ok": False, "error": "外站作品不存在"}, status=404)

        tag_details = work.get("tag_details") or []
        if tag_details:
            zh_map: dict[str, str] = {}
            if tag_db.is_file():
                try:
                    looked = await asyncio.to_thread(
                        lookup_zh_names,
                        [str(td.get("tag") or "") for td in tag_details if td.get("tag")],
                        site=str(work.get("site") or "danbooru"),
                        db_path=tag_db,
                    )
                    zh_map = {en: str(info.get("zh_name") or "") for en, info in looked.items()}
                except Exception:
                    zh_map = {}
            for td in tag_details:
                td["zh_name"] = zh_map.get(str(td.get("tag") or ""), "")

        return web.json_response({"ok": True, "work": work})

    # ------------------------------------------------------------------
    # 9. GET /api/booru_lib/img/{id}
    # ------------------------------------------------------------------
    async def h_booru_lib_img(request: web.Request) -> web.Response:
        raw_id = str(request.match_info.get("id") or "").strip()
        if not raw_id.isdigit():
            return web.json_response({"ok": False, "error": "id 必须是数字"}, status=400)
        work_id = int(raw_id)
        want_thumb = str(request.query.get("thumb") or "").strip() == "1"

        cfg = _cfg_fn()
        root = booru_root(cfg, base_dir=_base)
        db_path = _get_db_path()

        def _query() -> dict[str, Any] | None:
            conn = _open_conn(db_path)
            try:
                return get_booru_work(conn, work_id)
            finally:
                conn.close()

        work = await asyncio.to_thread(_query)
        if work is None:
            return web.json_response({"ok": False, "error": "外站作品不存在"}, status=404)

        rel = str(work.get("file") or "").strip()
        if not rel:
            return web.json_response({"ok": False, "error": "作品缺少本地文件路径"}, status=404)

        safe_path = _safe_under(root, rel)
        if safe_path is None:
            return web.json_response({"ok": False, "error": "非法文件路径"}, status=403)
        if not safe_path.is_file():
            return web.json_response({"ok": False, "error": "本地图片文件不存在"}, status=404)

        if want_thumb:
            thumb_path = _thumbs / f"booru_{work_id}.jpg"
            try:
                served = await asyncio.to_thread(_ensure_booru_thumb_sync, safe_path, thumb_path)
            except Exception:
                served = safe_path
            return web.FileResponse(served, headers={"Cache-Control": "private, max-age=86400"})

        return web.FileResponse(safe_path, headers={"Cache-Control": "private, max-age=86400"})

    # ------------------------------------------------------------------
    # 10. DELETE /api/booru_lib/work/{id}
    # ------------------------------------------------------------------
    async def h_booru_lib_work_delete(request: web.Request) -> web.Response:
        raw_id = str(request.match_info.get("id") or "").strip()
        if not raw_id.isdigit():
            return web.json_response({"ok": False, "error": "id 必须是数字"}, status=400)
        work_id = int(raw_id)
        del_file = str(request.query.get("delete_file") or "").strip().lower() in ("1", "true", "yes")

        cfg = _cfg_fn()
        root = booru_root(cfg, base_dir=_base)
        db_path = _get_db_path()

        def _delete() -> bool:
            conn = _open_conn(db_path)
            try:
                return delete_booru_work(conn, root, work_id, delete_file=del_file)
            finally:
                conn.close()

        ok = await asyncio.to_thread(_delete)
        if not ok:
            return web.json_response({"ok": False, "error": "外站作品不存在"}, status=404)

        thumb_path = _thumbs / f"booru_{work_id}.jpg"
        try:
            thumb_path.unlink(missing_ok=True)
        except OSError:
            pass

        return web.json_response({"ok": True, "deleted": True, "id": work_id, "delete_file": del_file})

    # ------------------------------------------------------------------
    # 11. GET /api/booru_lib/tags & POST /api/booru_lib/scan
    # ------------------------------------------------------------------
    async def h_booru_lib_tags(request: web.Request) -> web.Response:
        site = str(request.query.get("site") or "").strip().lower()
        try:
            limit = max(1, min(500, int(request.query.get("limit") or 80)))
        except ValueError:
            limit = 80
        db_path = _get_db_path()
        tag_db = _get_tag_db_path()

        def _query() -> list[dict[str, Any]]:
            conn = _open_conn(db_path)
            try:
                return booru_top_tags(conn, site=site, limit=limit)
            finally:
                conn.close()

        items = await asyncio.to_thread(_query)
        zh_map: dict[str, str] = {}
        if tag_db.is_file() and items:
            try:
                looked = await asyncio.to_thread(
                    lookup_zh_names,
                    [it["tag"] for it in items if it.get("tag")],
                    site=site or "danbooru",
                    db_path=tag_db,
                )
                zh_map = {en: str(info.get("zh_name") or "") for en, info in looked.items()}
            except Exception:
                zh_map = {}

        for it in items:
            it["zh_name"] = zh_map.get(str(it.get("tag") or ""), "")

        return web.json_response({"ok": True, "items": items})

    async def h_booru_lib_scan(request: web.Request) -> web.Response:
        cfg = _cfg_fn()
        root = booru_root(cfg, base_dir=_base)
        db_path = _get_db_path()

        def _scan() -> dict[str, int]:
            conn = _open_conn(db_path)
            try:
                return scan_booru_missing(conn, root)
            finally:
                conn.close()

        res = await asyncio.to_thread(_scan)
        return web.json_response({"ok": True, **res})

    app.router.add_get("/api/booru/search", h_booru_search)
    app.router.add_get("/api/booru/suggest", h_booru_suggest)
    app.router.add_get("/api/booru/proxyimg", h_booru_proxyimg)
    app.router.add_post("/api/booru/save", h_booru_save)
    app.router.add_get("/api/booru/tags/stats", h_booru_tags_stats)
    app.router.add_post("/api/booru/tags/reload", h_booru_tags_reload)

    app.router.add_get("/api/booru_lib/stats", h_booru_lib_stats)
    app.router.add_get("/api/booru_lib/works", h_booru_lib_works)
    app.router.add_get("/api/booru_lib/work/{id}", h_booru_lib_work)
    app.router.add_get("/api/booru_lib/img/{id}", h_booru_lib_img)
    app.router.add_delete("/api/booru_lib/work/{id}", h_booru_lib_work_delete)
    app.router.add_get("/api/booru_lib/tags", h_booru_lib_tags)
    app.router.add_post("/api/booru_lib/scan", h_booru_lib_scan)
