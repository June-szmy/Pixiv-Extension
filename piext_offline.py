"""离线版 Pixiv 浏览与绝版自管理路由模块。

由 piext_web.build_app() 注册：提供 /offline、/static/*、
作品流 /api/library/feed、标签云 /api/library/tags、画师元数据、
作品离线手工编辑/刷新/补页、纯离线抢救、以及可暂停/止损的补详情任务。
"""
from __future__ import annotations

import asyncio
import io
import time
from pathlib import Path
from typing import Any

import aiohttp
from aiohttp import web

import piext_library as lib
import piext_net as net
import pixiv_watch as pw

BASE_DIR = Path(__file__).resolve().parent
STATIC_DIR = BASE_DIR / "static"

_STATIC_MIME: dict[str, str] = {
    ".css": "text/css; charset=utf-8",
    ".js": "application/javascript; charset=utf-8",
    ".svg": "image/svg+xml",
    ".ico": "image/x-icon",
    ".png": "image/png",
    ".woff2": "font/woff2",
    ".ttf": "font/ttf",
}

_LIB_ENRICH: dict[str, Any] = {
    "running": False,
    "paused": False,
    "stop_requested": False,
    "mode": "full",
    "folder": "",
    "done": 0,
    "total": 0,
    "ok_count": 0,
    "deleted_count": 0,
    "failed_count": 0,
    "remaining": 0,
    "error": "",
}

_LIB_ENRICH_EXT: dict[str, Any] = {
    "running": False,
    "stop_requested": False,
    "include_checked": False,
    "only_dead": True,
    "force": False,
    "done": 0,
    "total": 0,
    "ok_count": 0,
    "not_found_count": 0,
    "failed_count": 0,
    "remaining": 0,
    "current_pid": 0,
    "error": "",
    "use_saucenao": False,
}

_EXT_ENRICH_LOCK = asyncio.Lock()


def _sauce_runtime_info(cfg: dict[str, Any] | None = None) -> dict[str, Any]:
    """SauceNAO 可用性 + 当日 L3 配额（异常时退回安全默认值）。"""
    out: dict[str, Any] = {
        "sauce_available": False,
        "sauce_used_today": 0,
        "sauce_daily_limit": 50,
    }
    try:
        import piext_sauce as sauce
        from piext_booru import sauce_recovery as sr

        if cfg is None:
            cfg = _web().read_config()
        sc = sauce.load_cfg(cfg)
        limit = int(sc.get("recovery_daily_limit", sr.DEFAULT_RECOVERY_DAILY_LIMIT))
        out["sauce_daily_limit"] = limit
        out["sauce_available"] = bool(sc.get("enabled") and sc.get("api_key") and limit > 0)
        conn = pw.db_connect()
        try:
            snap = sr.get_quota_snapshot(conn, cfg)
            out["sauce_used_today"] = int(snap.get("used_today", 0))
        finally:
            conn.close()
    except Exception:  # noqa: BLE001
        pass
    return out


def enrich_ext_snapshot() -> dict[str, Any]:
    out = {
        "running": bool(_LIB_ENRICH_EXT.get("running")),
        "stop_requested": bool(_LIB_ENRICH_EXT.get("stop_requested")),
        "include_checked": bool(_LIB_ENRICH_EXT.get("include_checked")),
        "only_dead": bool(_LIB_ENRICH_EXT.get("only_dead", True)),
        "force": bool(_LIB_ENRICH_EXT.get("force")),
        "done": int(_LIB_ENRICH_EXT.get("done", 0)),
        "total": int(_LIB_ENRICH_EXT.get("total", 0)),
        "ok_count": int(_LIB_ENRICH_EXT.get("ok_count", 0)),
        "not_found_count": int(_LIB_ENRICH_EXT.get("not_found_count", 0)),
        "failed_count": int(_LIB_ENRICH_EXT.get("failed_count", 0)),
        "remaining": int(_LIB_ENRICH_EXT.get("remaining", 0)),
        "current_pid": int(_LIB_ENRICH_EXT.get("current_pid", 0)),
        "error": str(_LIB_ENRICH_EXT.get("error", "")),
        "use_saucenao": bool(_LIB_ENRICH_EXT.get("use_saucenao", False)),
    }
    out.update(_sauce_runtime_info())
    return out


def enrich_snapshot() -> dict[str, Any]:
    return {
        "running": bool(_LIB_ENRICH.get("running")),
        "paused": bool(_LIB_ENRICH.get("paused")),
        "mode": _LIB_ENRICH.get("mode", "full"),
        "folder": _LIB_ENRICH.get("folder", ""),
        "done": int(_LIB_ENRICH.get("done", 0)),
        "total": int(_LIB_ENRICH.get("total", 0)),
        "ok_count": int(_LIB_ENRICH.get("ok_count", 0)),
        "deleted_count": int(_LIB_ENRICH.get("deleted_count", 0)),
        "failed_count": int(_LIB_ENRICH.get("failed_count", 0)),
        "remaining": int(_LIB_ENRICH.get("remaining", 0)),
        "error": str(_LIB_ENRICH.get("error", "")),
    }


def _web():
    import piext_web as webmod
    return webmod


def _root_and_cfg() -> tuple[Path, dict[str, Any]]:
    w = _web()
    cfg = w.read_config()
    return w._lib_root(cfg), cfg


_OFFLINE_HTML = """<!DOCTYPE html>
<html lang="zh-CN">
<head>
<meta charset="UTF-8">
<meta name="viewport" content="width=device-width, initial-scale=1.0, viewport-fit=cover">
<title>PiExt · 本地Pixiv</title>
<link rel="stylesheet" href="/static/fonts/emoji.css">
<link rel="stylesheet" href="/static/offline.css">
<style>
  * { box-sizing: border-box; }
  html, body { margin: 0; min-height: 100%; background: #f5f6f8; color: #1b1f24; overflow-x: clip;
    font-family: -apple-system, "Segoe UI", "Microsoft YaHei", "PiExtEmoji", sans-serif; font-size: 14px; }
  #ox-standalone-login { position: fixed; inset: 0; display: flex; align-items: center;
    justify-content: center; background: linear-gradient(135deg, #eef3fb, #f7f8fa); z-index: 100; }
  #ox-standalone-login .card { background: #fff; padding: 28px 22px; border-radius: 16px;
    box-shadow: 0 10px 44px rgba(0,0,0,.09); width: min(340px, calc(100vw - 32px)); }
  #ox-standalone-login h1 { font-size: 18px; margin: 0 0 6px; }
  #ox-standalone-login p { color: #6b7280; margin: 0 0 20px; font-size: 13px; }
  #ox-standalone-login input { width: 100%; padding: 10px 12px; border: 1px solid #e5e7eb;
    border-radius: 8px; font-size: 14px; margin-bottom: 12px; }
  #ox-standalone-login button { width: 100%; padding: 10px; border: 0; border-radius: 8px;
    background: #3b7ddd; color: #fff; font-size: 14px; font-weight: 600; cursor: pointer; }
  #ox-standalone-login .err { color: #d9534f; font-size: 13px; min-height: 18px; margin-bottom: 6px; }
  #ox-standalone-app { display: none; max-width: 1480px; margin: 0 auto;
    padding: calc(14px + env(safe-area-inset-top)) calc(clamp(12px, 2vw, 32px) + env(safe-area-inset-right)) calc(60px + env(safe-area-inset-bottom)) calc(clamp(12px, 2vw, 32px) + env(safe-area-inset-left)); }
  @media (max-width: 640px) {
    #ox-standalone-app {
      padding: calc(10px + env(safe-area-inset-top)) calc(10px + env(safe-area-inset-right)) calc(48px + env(safe-area-inset-bottom)) calc(10px + env(safe-area-inset-left));
    }
    #ox-standalone-login input { font-size: 16px; }
  }
</style>
</head>
<body>
<div id="ox-standalone-login">
  <div class="card">
    <h1>本地Pixiv</h1>
    <p>输入 WebUI 管理口令进入本地归档库</p>
    <input id="ox_pwd" type="password" placeholder="管理口令" autocomplete="current-password">
    <div class="err" id="ox_lerr"></div>
    <button id="ox_lbtn" type="button">进 入</button>
  </div>
</div>
<div id="ox-standalone-app"><div id="offline-root"></div></div>
<div id="toast" class="ox-toast"></div>
<script src="/static/offline.js"></script>
<script>
(function () {
  function showApp() {
    document.getElementById("ox-standalone-login").style.display = "none";
    document.getElementById("ox-standalone-app").style.display = "block";
    if (!location.hash || !location.hash.startsWith("#lib")) {
      history.replaceState(null, "", "#lib/works");
    }
    window.OfflinePixiv.mount(document.getElementById("offline-root"), { standalone: true });
  }
  async function login() {
    const pwd = document.getElementById("ox_pwd").value;
    const err = document.getElementById("ox_lerr");
    err.textContent = "";
    try {
      const r = await fetch("/api/login", {
        method: "POST",
        headers: { "Content-Type": "application/json" },
        body: JSON.stringify({ password: pwd }),
      });
      const j = await r.json();
      if (!r.ok) { err.textContent = j.error || "口令错误"; return; }
      showApp();
    } catch (e) { err.textContent = "连接失败：" + e.message; }
  }
  document.getElementById("ox_lbtn").addEventListener("click", login);
  document.getElementById("ox_pwd").addEventListener("keydown", function (e) {
    if (e.key === "Enter") login();
  });
  fetch("/api/status").then(function (r) { if (r.ok) showApp(); }).catch(function () {});
})();
</script>
</body>
</html>
"""


async def h_offline_page(request: web.Request) -> web.Response:
    return web.Response(
        text=_OFFLINE_HTML,
        content_type="text/html",
        headers={"Cache-Control": "no-store, must-revalidate"},
    )


async def h_static(request: web.Request) -> web.Response:
    name = str(request.match_info.get("name") or "")
    w = _web()
    p = w._safe_under(STATIC_DIR, str(STATIC_DIR / name))
    if p is None or not p.is_file():
        return web.json_response({"error": "静态文件不存在"}, status=404)
    mime = _STATIC_MIME.get(p.suffix.lower())
    if not mime:
        return web.json_response({"error": "不支持的静态文件类型"}, status=403)
    cc = (
        "public, max-age=31536000, immutable"
        if p.suffix.lower() in (".woff2", ".ttf")
        else "no-store, must-revalidate"
    )
    return web.FileResponse(p, headers={
        "Content-Type": mime,
        "Cache-Control": cc,
    })


async def h_library_feed(request: web.Request) -> web.Response:
    q = request.query
    try:
        page = max(1, int(q.get("page") or 1))
    except ValueError:
        page = 1
    try:
        page_size = max(1, min(120, int(q.get("page_size") or 48)))
    except ValueError:
        page_size = 48

    data = await asyncio.to_thread(
        lib.feed,
        folder=str(q.get("folder") or ""),
        tag=str(q.get("tag") or ""),
        tag2=str(q.get("tag2") or ""),
        q=str(q.get("q") or ""),
        r18=str(q.get("r18") or "all"),
        ai=str(q.get("ai") or "all"),
        wtype=str(q.get("type") or "all"),
        status=str(q.get("status") or "all"),
        missing=str(q.get("missing") or "all"),
        sort=str(q.get("sort") or "created"),
        order=str(q.get("order") or "desc"),
        page=page,
        page_size=page_size,
    )
    return web.json_response(data)


async def h_library_artists(request: web.Request) -> web.Response:
    q = str(request.query.get("q") or "")
    status = str(request.query.get("status") or "all")
    sort = str(request.query.get("sort") or "works")
    order = str(request.query.get("order") or "")
    items = await asyncio.to_thread(lib.artists, q, status, sort, 4, order)
    return web.json_response({"items": items})


async def h_library_tags(request: web.Request) -> web.Response:
    q = str(request.query.get("q") or "")
    folder = str(request.query.get("folder") or "")
    try:
        limit = max(1, min(500, int(request.query.get("limit") or 150)))
    except ValueError:
        limit = 150
    data = await asyncio.to_thread(lib.tags, q, limit, folder)
    return web.json_response(data)


def _sanitized_work_full(data: dict[str, Any], root: Path) -> dict[str, Any]:
    w = _web()
    safe_imgs: list[dict[str, Any]] = []
    for img in data.get("images") or []:
        abs_raw = str(img.get("abs") or "")
        safe = w._safe_under(root, abs_raw)
        if safe is None:
            continue
        item = dict(img)
        item["abs"] = str(safe)
        safe_imgs.append(item)
    data["images"] = safe_imgs
    return data


def _enrich_tag_details_zh(
    data: dict[str, Any] | None,
    *,
    db_path: Path | str | None = None,
) -> dict[str, Any]:
    """仅当 booru_tags.db 已存在时，为非 pixiv 来源的 tag_details 批量附带 zh_name（不自动建库、异常静默回退空串）。"""
    if not isinstance(data, dict):
        return {}
    lists: list[list[dict[str, Any]]] = []
    top_td = data.get("tag_details")
    if isinstance(top_td, list):
        lists.append(top_td)
    work_obj = data.get("work")
    if isinstance(work_obj, dict) and isinstance(work_obj.get("tag_details"), list):
        if work_obj["tag_details"] is not top_td:
            lists.append(work_obj["tag_details"])
    if not lists:
        return data

    by_site: dict[str, list[str]] = {}
    for td_list in lists:
        for td in td_list:
            if not isinstance(td, dict):
                continue
            src = str(td.get("source") or "pixiv").strip().lower()
            tag = str(td.get("tag") or "").strip()
            if src != "pixiv" and tag:
                td.setdefault("zh_name", "")
                by_site.setdefault(src, []).append(tag)

    if not by_site:
        return data

    try:
        from piext_booru import tagdict

        target_db = Path(db_path) if db_path is not None else tagdict.default_tag_db_path(BASE_DIR)
        if not target_db.is_file():
            return data
        zh_by_site: dict[str, dict[str, str]] = {}
        for src, tags in by_site.items():
            looked = tagdict.lookup_zh_names(tags, site=src, db_path=target_db)
            zh_by_site[src] = {en: str(info.get("zh_name") or "") for en, info in looked.items()}
        for td_list in lists:
            for td in td_list:
                if not isinstance(td, dict):
                    continue
                src = str(td.get("source") or "pixiv").strip().lower()
                if src == "pixiv":
                    continue
                tag = str(td.get("tag") or "").strip()
                td["zh_name"] = zh_by_site.get(src, {}).get(tag, "")
    except Exception:  # noqa: BLE001
        pass
    return data


async def h_library_work(request: web.Request) -> web.Response:
    raw = str(request.query.get("pid") or "").strip()
    if not raw.isdigit():
        return web.json_response({"error": "pid 要是数字"}, status=400)
    root, _cfg = _root_and_cfg()
    data = await asyncio.to_thread(lib.work_full, int(raw), root)
    if not data:
        return web.json_response({"error": "库里没有这个作品"}, status=404)
    sanitized = _sanitized_work_full(data, root)
    await asyncio.to_thread(_enrich_tag_details_zh, sanitized)
    return web.json_response(sanitized)


async def h_library_work_patch(request: web.Request) -> web.Response:
    raw = str(request.match_info.get("pid") or "").strip()
    if not raw.isdigit():
        return web.json_response({"error": "pid 要是数字"}, status=400)
    pid = int(raw)
    try:
        body = await request.json()
    except Exception:  # noqa: BLE001
        return web.json_response({"error": "请求体必须是 JSON"}, status=400)
    if not isinstance(body, dict) or not body:
        return web.json_response({"error": "没有可保存的字段"}, status=400)

    updated = await asyncio.to_thread(lib.edit_work_meta, pid, body)
    if not updated:
        return web.json_response({"error": "库里没有这个作品"}, status=404)
    root, _cfg = _root_and_cfg()
    full = await asyncio.to_thread(lib.work_full, pid, root)
    _web().log(f"离线编辑作品 {pid} 元数据（meta_source=manual）")
    return web.json_response({"ok": True, **(_sanitized_work_full(full, root) if full else {})})


async def h_library_work_refresh(request: web.Request) -> web.Response:
    raw = str(request.match_info.get("pid") or "").strip()
    if not raw.isdigit():
        return web.json_response({"error": "pid 要是数字"}, status=400)
    pid = int(raw)
    body: dict[str, Any] = {}
    try:
        j = await request.json()
        if isinstance(j, dict):
            body = j
    except Exception:  # noqa: BLE001
        pass
    force = bool(body.get("force", False))

    root, cfg = _root_and_cfg()
    existing = await asyncio.to_thread(lib.work, pid)
    if not existing:
        return web.json_response({"error": "库里没有这个作品"}, status=404)

    try:
        async with pw.PixivClient(cfg) as client:
            detail, status = await client.work_detail_with_status(
                pid, use_cache=False, purpose="meta"
            )
    except Exception as e:  # noqa: BLE001
        return web.json_response({"error": f"刷新失败：{type(e).__name__}: {e}"}, status=502)

    if status == "ok" and detail:
        await asyncio.to_thread(pw.work_cache_put, pid, detail)
        await asyncio.to_thread(lib.update_meta, pid, detail, respect_manual=not force)
        full = await asyncio.to_thread(lib.work_full, pid, root)
        _web().log(f"刷新作品 {pid} 详情成功")
        return web.json_response({
            "ok": True,
            "source_status": "ok",
            **(_sanitized_work_full(full, root) if full else {}),
        })
    if status in ("deleted", "private"):
        await asyncio.to_thread(lib.mark_source_status, pid, status, root)
        full = await asyncio.to_thread(lib.work_full, pid, root)
        _web().log(f"作品 {pid} 原站已失效（{status}），已标为本地绝版留存")
        return web.json_response({
            "ok": True,
            "source_status": status,
            "deleted": True,
            **(_sanitized_work_full(full, root) if full else {}),
        })
    if status == "auth":
        return web.json_response({"error": "Pixiv Cookie 已失效或被拒绝（401/403）"}, status=502)
    return web.json_response(
        {"error": "请求 Pixiv 失败（网络波动或限流），已保留本地信息"},
        status=502,
    )


async def _fill_work_task(
    task: Any, pid: int, cfg: dict[str, Any], root: Path, force: bool = False
) -> None:
    import piext_download as dl

    task.status = "running"
    task.total = 1
    proxy = net.proxy_for(cfg, "pixiv")
    try:
        async with pw.PixivClient(cfg) as client:
            detail, status = await client.work_detail_with_status(
                pid, use_cache=False, purpose="meta"
            )
            if status in ("deleted", "private"):
                await asyncio.to_thread(lib.mark_source_status, pid, status, root)
                task.done = 1
                task.status = "error"
                task.message = "作品在原站已删除或非公开，无法补下"
                return
            if status != "ok" or not detail:
                task.done = 1
                task.status = "error"
                task.message = "Cookie 失效或网络失败，补下中断" if status == "auth" else "取作品详情失败"
                return
            await asyncio.to_thread(pw.work_cache_put, pid, detail)
            async with aiohttp.ClientSession(timeout=aiohttp.ClientTimeout(total=300)) as session:
                size = getattr(task, "size", "original")
                n, files, errors = await dl.download_work(
                    client, session, pid, root, proxy,
                    on_file=task.add_file, size=size, detail=detail, overwrite=force,
                )
            if files:
                await asyncio.to_thread(lib.record_work, root, detail, files, size, pid)
                await asyncio.to_thread(lib.update_meta, pid, detail, respect_manual=True)
                await asyncio.to_thread(lib.reload_work, root, pid)
            task.done = 1
            if n:
                task.status = "done"
                task.message = f"{'重新下载' if force else '补页'}完成，{n} 个文件"
            else:
                task.status = "error"
                task.message = "；".join(errors[:3]) or "下载失败"
    except Exception as e:  # noqa: BLE001
        task.status = "error"
        task.message = f"{type(e).__name__}: {e}"
    finally:
        task.finished_at = time.time()


async def h_library_work_fill(request: web.Request) -> web.Response:
    import piext_download as dl

    raw = str(request.match_info.get("pid") or "").strip()
    if not raw.isdigit():
        return web.json_response({"error": "pid 要是数字"}, status=400)
    pid = int(raw)
    body: dict[str, Any] = {}
    try:
        j = await request.json()
        if isinstance(j, dict):
            body = j
    except Exception:  # noqa: BLE001
        pass
    force = bool(body.get("force", False))

    root, cfg = _root_and_cfg()
    existing = await asyncio.to_thread(lib.work, pid)
    if not existing:
        return web.json_response({"error": "库里没有这个作品"}, status=404)
    st = (existing.get("work") or {}).get("source_status") or "unknown"
    if st in ("deleted", "private"):
        import piext_booru as booru

        bcfg = booru.normalize_booru_config(cfg)
        if not bcfg.get("enabled"):
            return web.json_response(
                {"error": "该作品已标为原站失效，且外部图库未开启，无法联网下载"},
                status=409,
            )
        ext_payload, ext_status = await _fill_ext_work(
            pid, cfg, root, overwrite=force, pages=None
        )
        if ext_status == 200 and (
            ext_payload.get("filled_pages") or ext_payload.get("skipped_pages")
        ):
            return web.json_response(ext_payload, status=200)
        return web.json_response(
            {
                "error": ext_payload.get("error")
                or "该作品已标为原站失效，且外部图库未找到可用备份图",
                "source": "booru",
                "failed_pages": ext_payload.get("failed_pages") or [],
            },
            status=409,
        )

    for t in dl.TASKS.running():
        if t.kind == "pid" and t.target == str(pid):
            return web.json_response({"ok": True, "task": t.to_dict(), "already_running": True})

    task = dl.TASKS.create("pid", str(pid))
    dl_cfg = _web()._download_cfg()
    task.size = dl_cfg.get("size", "original")
    asyncio.create_task(_fill_work_task(task, pid, cfg, root, force=force))
    _web().log(f"{'重新下载' if force else '补下缺失页'}任务 #{task.id}：作品 {pid}")
    return web.json_response({"ok": True, "task": task.to_dict()})


async def h_library_work_reload(request: web.Request) -> web.Response:
    raw = str(request.match_info.get("pid") or "").strip()
    if not raw.isdigit():
        return web.json_response({"error": "pid 要是数字"}, status=400)
    pid = int(raw)
    root, _cfg = _root_and_cfg()
    res = await asyncio.to_thread(lib.reload_work, root, pid)
    if not res:
        return web.json_response({"error": "库里没有这个作品"}, status=404)
    wf = res.pop("work_full", None) or {}
    _web().log(f"重新加载作品 {pid}：更新 {res['updated']} 条，存活 {res['pages']} 页")
    return web.json_response({"ok": True, **res, **_sanitized_work_full(wf, root)})


async def h_library_folder_reload(request: web.Request) -> web.Response:
    try:
        body = await request.json()
    except Exception:  # noqa: BLE001
        return web.json_response({"error": "请求体必须是 JSON"}, status=400)
    folder = str((body or {}).get("folder") or "").strip()
    if not folder or not lib._valid_folder_name(folder):
        return web.json_response({"error": "非法的画师目录"}, status=400)
    root, _cfg = _root_and_cfg()
    res = await asyncio.to_thread(lib.reload_folder, root, folder)
    _web().log(f"重新加载画师目录 {folder}：{res['works']} 作品，更新 {res['updated_images']} 张图")
    return web.json_response({"ok": True, **res})


def _read_del_mode(request: web.Request, body: dict[str, Any] | None = None) -> str:
    raw = (body or {}).get("mode") or request.query.get("mode") or "trash"
    s = str(raw).strip()
    return s if s in ("trash", "delete", "db_only") else "trash"


async def h_library_work_delete(request: web.Request) -> web.Response:
    raw = str(request.match_info.get("pid") or "").strip()
    if not raw.isdigit():
        return web.json_response({"error": "pid 要是数字"}, status=400)
    pid = int(raw)
    body: dict[str, Any] = {}
    try:
        j = await request.json()
        if isinstance(j, dict):
            body = j
    except Exception:  # noqa: BLE001
        pass
    mode = _read_del_mode(request, body)
    root, _cfg = _root_and_cfg()
    res = await asyncio.to_thread(lib.delete_work, root, pid, mode)
    if not res:
        return web.json_response({"error": "库里没有这个作品"}, status=404)
    _web().log(f"删除作品 {pid}（mode={mode}，处理文件 {res['files_removed']} 个）")
    return web.json_response({"ok": True, **res})


async def h_library_page_delete(request: web.Request) -> web.Response:
    raw_pid = str(request.match_info.get("pid") or "").strip()
    raw_page = str(request.match_info.get("page") or "").strip()
    if not raw_pid.isdigit() or not raw_page.isdigit():
        return web.json_response({"error": "pid 和 page 要是数字"}, status=400)
    mode = _read_del_mode(request)
    root, _cfg = _root_and_cfg()
    pid, page = int(raw_pid), int(raw_page)
    res = await asyncio.to_thread(lib.delete_page, root, pid, page, mode)
    if not res:
        return web.json_response({"error": "找不到该页"}, status=404)
    wf = None if res["work_removed"] else await asyncio.to_thread(lib.work_full, pid, root)
    _web().log(f"删除作品 {pid} 第 P{page + 1} 页（mode={mode}）")
    return web.json_response({
        "ok": True,
        **res,
        **(_sanitized_work_full(wf, root) if wf else {}),
    })


async def h_library_artist_delete(request: web.Request) -> web.Response:
    body: dict[str, Any] = {}
    try:
        j = await request.json()
        if isinstance(j, dict):
            body = j
    except Exception:  # noqa: BLE001
        pass
    folder = str(body.get("folder") or request.query.get("folder") or "").strip()
    if not folder or not lib._valid_folder_name(folder):
        return web.json_response({"error": "非法的画师目录"}, status=400)
    mode = _read_del_mode(request, body)
    root, _cfg = _root_and_cfg()
    res = await asyncio.to_thread(lib.delete_artist, root, folder, mode)
    if not res:
        return web.json_response({"error": "库里没有这个画师目录"}, status=404)
    _web().log(f"删除画师 {folder}（mode={mode}，清理 {res['works_removed']} 个作品）")
    return web.json_response({"ok": True, **res})


async def h_library_batch(request: web.Request) -> web.Response:
    try:
        body = await request.json()
    except Exception:  # noqa: BLE001
        return web.json_response({"error": "请求体必须是 JSON"}, status=400)
    if not isinstance(body, dict):
        return web.json_response({"error": "请求体必须是对象"}, status=400)
    action = str(body.get("action") or "").strip()
    pids = body.get("pids")
    if not isinstance(pids, list) or not pids:
        return web.json_response({"error": "请选择至少一个作品"}, status=400)

    root, _cfg = _root_and_cfg()
    if action == "delete":
        mode = _read_del_mode(request, body)
        res = await asyncio.to_thread(lib.delete_works_batch, root, pids, mode)
        _web().log(f"批量删除作品 {res['works_removed']} 个（mode={mode}）")
        return web.json_response({"ok": True, **res})
    if action == "add_tags":
        res = await asyncio.to_thread(lib.batch_edit_works, pids, add_tags=body.get("tags") or [])
        return web.json_response({"ok": True, **res})
    if action == "remove_tags":
        res = await asyncio.to_thread(lib.batch_edit_works, pids, remove_tags=body.get("tags") or [])
        return web.json_response({"ok": True, **res})
    if action == "set_flags":
        kwargs: dict[str, Any] = {}
        if "xrestrict" in body:
            kwargs["xrestrict"] = body.get("xrestrict")
        if "ai_type" in body:
            kwargs["ai_type"] = body.get("ai_type")
        if "source_status" in body:
            kwargs["source_status"] = body.get("source_status")
        res = await asyncio.to_thread(lib.batch_edit_works, pids, **kwargs)
        return web.json_response({"ok": True, **res})
    return web.json_response({"error": "不支持的批量 action"}, status=400)


async def h_library_trash(request: web.Request) -> web.Response:
    root, _cfg = _root_and_cfg()
    st = await asyncio.to_thread(lib.trash_stats, root)
    return web.json_response({"ok": True, **st})


async def h_library_trash_empty(request: web.Request) -> web.Response:
    root, _cfg = _root_and_cfg()
    res = await asyncio.to_thread(lib.empty_trash, root)
    _web().log(f"清空本地回收站：清理 {res['files']} 个文件")
    return web.json_response({"ok": True, **res})


async def h_library_artist_meta(request: web.Request) -> web.Response:
    try:
        body = await request.json()
    except Exception:  # noqa: BLE001
        return web.json_response({"error": "请求体必须是 JSON"}, status=400)
    if not isinstance(body, dict):
        return web.json_response({"error": "请求体必须是对象"}, status=400)

    folder = str(body.get("folder") or "").strip()
    if not folder:
        return web.json_response({"error": "缺 folder"}, status=400)

    kwargs: dict[str, Any] = {}
    if "name" in body:
        kwargs["name"] = str(body.get("name") or "")
    if "status" in body:
        st = str(body.get("status") or "")
        if st not in ("ok", "deleted"):
            return web.json_response({"error": "status 只能是 ok / deleted"}, status=400)
        kwargs["status"] = st
    if "skip_migrate" in body:
        kwargs["skip_migrate"] = bool(body.get("skip_migrate"))

    if not kwargs:
        return web.json_response({"error": "没有可修改的字段"}, status=400)

    updated = await asyncio.to_thread(lib.update_artist_meta, folder, **kwargs)
    if not updated:
        return web.json_response({"error": "库里没有这个画师目录"}, status=404)
    _web().log(f"更新画师元数据 {folder}：{kwargs}")
    return web.json_response({"ok": True, "artist": updated})


async def h_library_rescue(request: web.Request) -> web.Response:
    root, _cfg = _root_and_cfg()
    res = await asyncio.to_thread(lib.rescue_all_local, root)
    rem = await asyncio.to_thread(lib.missing_meta_count)
    _web().log(
        f"离线元数据抢救：标题 +{res['titles']} / 简介 +{res['descriptions']} / "
        f"尺寸 +{res['sized_images']} / 标签索引 +{res['tags_indexed']}"
    )
    return web.json_response({"ok": True, **res, "remaining": rem})


async def _enrich_job(limit: int = 300, mode: str = "full", folder: str = "") -> None:
    root, cfg = _root_and_cfg()
    state = _LIB_ENRICH
    identify_only = (mode == "identify")
    state.update({
        "running": True,
        "paused": False,
        "stop_requested": False,
        "mode": mode,
        "folder": folder,
        "done": 0,
        "total": 0,
        "ok_count": 0,
        "deleted_count": 0,
        "failed_count": 0,
        "remaining": 0,
        "error": "",
    })
    try:
        pids = await asyncio.to_thread(lib.missing_meta, limit, 3, identify_only, folder)
        state["total"] = len(pids)
        if not pids:
            state["remaining"] = await asyncio.to_thread(lib.missing_meta_count, folder)
            return
        async with pw.PixivClient(cfg) as client:
            for i, pid in enumerate(pids, 1):
                while state["paused"] and not state["stop_requested"]:
                    await asyncio.sleep(0.3)
                if state["stop_requested"]:
                    break
                try:
                    detail, status = await client.work_detail_with_status(pid, purpose="meta")
                    if status == "ok" and detail:
                        await asyncio.to_thread(lib.update_meta, pid, detail)
                        state["ok_count"] += 1
                    elif status in ("deleted", "private"):
                        await asyncio.to_thread(lib.mark_source_status, pid, status, root)
                        state["deleted_count"] += 1
                    elif status == "auth":
                        state["error"] = "Pixiv Cookie 已失效（401/403），已停止补详情"
                        state["failed_count"] += 1
                        state["done"] = i
                        break
                    else:
                        state["failed_count"] += 1
                except Exception as e:  # noqa: BLE001
                    state["error"] = f"{type(e).__name__}: {e}"
                    state["failed_count"] += 1
                state["done"] = i
                await asyncio.sleep(0.25)
    finally:
        try:
            state["remaining"] = await asyncio.to_thread(lib.missing_meta_count)
        except Exception:  # noqa: BLE001
            pass
        state["running"] = False
        state["paused"] = False
        state["stop_requested"] = False


async def h_library_enrich(request: web.Request) -> web.Response:
    body: dict[str, Any] = {}
    try:
        raw = await request.json()
        if isinstance(raw, dict):
            body = raw
    except Exception:  # noqa: BLE001
        pass

    action = str(body.get("action") or "start").strip().lower()
    if action == "pause":
        if _LIB_ENRICH.get("running"):
            _LIB_ENRICH["paused"] = True
        return web.json_response({"ok": True, **enrich_snapshot()})
    if action == "resume":
        if _LIB_ENRICH.get("running"):
            _LIB_ENRICH["paused"] = False
        return web.json_response({"ok": True, **enrich_snapshot()})
    if action == "stop":
        if _LIB_ENRICH.get("running"):
            _LIB_ENRICH["stop_requested"] = True
            _LIB_ENRICH["paused"] = False
        return web.json_response({"ok": True, **enrich_snapshot()})

    if _LIB_ENRICH.get("running"):
        return web.json_response({"ok": True, **enrich_snapshot()})

    mode = "identify" if str(body.get("mode") or "") == "identify" else "full"
    folder = str(body.get("folder") or "").strip()
    try:
        raw_lim = int(body.get("limit") if body.get("limit") is not None else 300)
        limit = 5000 if raw_lim <= 0 else max(1, min(5000, raw_lim))
    except (TypeError, ValueError):
        limit = 300

    asyncio.create_task(_enrich_job(limit=limit, mode=mode, folder=folder))
    await asyncio.sleep(0.05)
    return web.json_response({"ok": True, **enrich_snapshot()})


async def h_library_enrich_status(request: web.Request) -> web.Response:
    out = enrich_snapshot()
    if not out.get("running"):
        try:
            out["remaining"] = await asyncio.to_thread(lib.missing_meta_count)
        except Exception:  # noqa: BLE001
            pass
    return web.json_response(out)


def _count_missing_ext(include_checked: bool = False, only_dead: bool = True) -> int:
    try:
        conn = pw.db_connect()
        try:
            rows = lib.missing_ext_works(
                conn, include_checked=include_checked, only_dead=only_dead
            )
            return len(rows)
        finally:
            conn.close()
    except Exception:  # noqa: BLE001
        return 0


def _booru_ssl_context():
    import ssl

    try:
        import piext_booru as booru

        if hasattr(booru, "default_ssl_context"):
            return booru.default_ssl_context()
    except Exception:  # noqa: BLE001
        pass
    try:
        import certifi

        return ssl.create_default_context(cafile=certifi.where())
    except Exception:  # noqa: BLE001
        return ssl.create_default_context()


def _booru_check_ready(cfg: dict[str, Any]) -> tuple[dict[str, Any] | None, str | None]:
    import piext_booru as booru

    bcfg = booru.normalize_booru_config(cfg)
    if not bcfg.get("enabled"):
        return None, "外部图库总开关未开启，请先在 WebUI「外部图库」页启用"
    sites = bcfg.get("sites") or {}
    enabled_impl = [
        s for s in (bcfg.get("recovery_order") or [])
        if s in booru.IMPLEMENTED_SITES and bool((sites.get(s) or {}).get("enabled"))
    ]
    if not enabled_impl:
        return None, "没有已启用且已接入的外部图库站点（请先在「外部图库」页启用 Danbooru）"
    return bcfg, None


def _ensure_md5_sync(root: Path, pid: int) -> dict[int, str]:
    conn = pw.db_connect()
    try:
        md5_map = lib.ensure_work_md5(conn, root, pid)
        conn.commit()
        return md5_map
    finally:
        conn.close()


def _ensure_dhash_sync(root: Path, pid: int) -> dict[int, str]:
    conn = pw.db_connect()
    try:
        dhash_map = lib.ensure_work_dhash(conn, root, pid)
        conn.commit()
        return dhash_map
    finally:
        conn.close()


def _encode_image_to_jpeg(p: Path) -> bytes:
    """将单张本地图片转 JPEG（透明图白底合成，长边 <= 1600 LANCZOS，quality=90）。"""
    from PIL import Image

    with Image.open(p) as im:
        if im.mode in ("RGBA", "LA") or (im.mode == "P" and "transparency" in im.info):
            rgba = im.convert("RGBA")
            bg = Image.new("RGBA", rgba.size, (255, 255, 255, 255))
            rgb = Image.alpha_composite(bg, rgba).convert("RGB")
        else:
            rgb = im.convert("RGB")
        w, h = rgb.size
        long_side = max(int(w), int(h))
        if long_side > 1600:
            scale = 1600.0 / float(long_side)
            new_size = (
                max(1, int(round(w * scale))),
                max(1, int(round(h * scale))),
            )
            try:
                resample = Image.Resampling.LANCZOS
            except AttributeError:
                resample = Image.LANCZOS
            rgb = rgb.resize(new_size, resample)
        buf = io.BytesIO()
        rgb.save(buf, format="JPEG", quality=90)
        return buf.getvalue()


def _encode_first_healthy_jpeg_sync(root: Path, pid: int) -> bytes:
    """读取作品首张本地健康图并转 JPEG（长边 1600、quality 90，透明图白底合成）。"""
    conn = pw.db_connect()
    try:
        rows = conn.execute(
            "SELECT page, file FROM library_image "
            "WHERE pid=? AND missing=0 ORDER BY page ASC",
            (int(pid),),
        ).fetchall()
    finally:
        conn.close()

    for r in rows:
        p = root / str(r["file"] or "")
        if not lib.is_healthy_image(p):
            continue
        try:
            jpeg = _encode_image_to_jpeg(p)
        except Exception:  # noqa: BLE001
            continue
        if jpeg:
            return jpeg
    return b""


def _sauce_inputs_sync(root: Path, pid: int) -> tuple[bytes, str]:
    """读取作品首张本地健康图并转 JPEG（长边 1600、quality 90），返回 (jpeg, cache_key)。"""
    conn = pw.db_connect()
    try:
        rows = conn.execute(
            "SELECT page, file, COALESCE(md5, '') AS md5 FROM library_image "
            "WHERE pid=? AND missing=0 ORDER BY page ASC",
            (int(pid),),
        ).fetchall()
    finally:
        conn.close()

    jpeg = _encode_first_healthy_jpeg_sync(root, pid)
    if not jpeg:
        return b"", f"pid:{int(pid)}"
    for r in rows:
        p = root / str(r["file"] or "")
        if not lib.is_healthy_image(p):
            continue
        md5_val = str(r["md5"] or "").strip().lower()
        if not md5_val:
            md5_val = lib.compute_file_md5(p)
        cache_key = f"md5:{md5_val}" if md5_val else f"pid:{int(pid)}"
        return jpeg, cache_key
    return jpeg, f"pid:{int(pid)}"


def _make_sauce_lookup(
    cfg: dict[str, Any], jpeg: bytes, cache_key: str, proxy: str | None
):
    """构造单篇 L3 回调；每次调用用短的 pw.db_connect() 并在 finally 关闭。"""
    from piext_booru import sauce_recovery as sr

    async def _lookup():
        return await sr.lookup_sauce_with_cache(
            cfg, None, jpeg, proxy, cache_key, conn_factory=pw.db_connect
        )

    return _lookup


async def _prepare_sauce_lookup(
    cfg: dict[str, Any],
    root: Path,
    pid: int,
    *,
    md5_map: dict[int, str] | None = None,
    force: bool = False,
    wait_rate_limit: bool = False,
    stop_check: Any = None,
):
    from piext_booru import sauce_recovery as sr

    md5_val = ""
    if md5_map:
        for _pg, raw_m in sorted(md5_map.items(), key=lambda kv: int(kv[0])):
            m = str(raw_m or "").strip().lower()
            if m:
                md5_val = m
                break
    cache_key = f"md5:{md5_val}" if md5_val else f"pid:{int(pid)}"
    proxy = net.proxy_for(cfg, "saucenao")

    async def _lookup():
        return await sr.lookup_sauce_with_cache(
            cfg,
            None,
            b"",
            proxy,
            cache_key,
            conn_factory=pw.db_connect,
            image_loader=lambda: asyncio.to_thread(
                _encode_first_healthy_jpeg_sync, root, pid
            ),
            force_refresh=force,
            wait_rate_limit=wait_rate_limit,
            stop_check=stop_check,
        )

    return _lookup


def _persist_ext_result_sync(
    pid: int, res: Any, *, respect_manual: bool = True
) -> dict[str, Any]:
    conn = pw.db_connect()
    try:
        if res.refs:
            lib.save_external_refs(conn, pid, res.refs)
        applied = lib.apply_external_meta(
            conn,
            pid,
            res.merged_meta,
            res.primary_site or "",
            respect_manual=respect_manual,
            status=res.status,
        )
        conn.commit()
        return applied
    finally:
        conn.close()


async def h_library_work_enrich_ext(request: web.Request) -> web.Response:
    import piext_booru as booru
    from piext_booru import recovery as booru_rec

    raw = str(request.match_info.get("pid") or "").strip()
    if not raw.isdigit():
        return web.json_response({"ok": False, "error": "pid 要是数字"}, status=400)
    pid = int(raw)

    body: dict[str, Any] = {}
    try:
        j = await request.json()
        if isinstance(j, dict):
            body = j
    except Exception:  # noqa: BLE001
        pass
    force = bool(body.get("force", False))
    use_saucenao = bool(body.get("use_saucenao", False))

    root, cfg = _root_and_cfg()
    bcfg, err = _booru_check_ready(cfg)
    if err or bcfg is None:
        return web.json_response({"ok": False, "error": err or "外部图库不可用"}, status=400)

    existing = await asyncio.to_thread(lib.work, pid)
    if not existing:
        return web.json_response({"ok": False, "error": "库里没有这个作品"}, status=404)
    w_row = existing.get("work") or {}
    need_artist_uid = not bool(w_row.get("uid"))

    local_pages_md5 = await asyncio.to_thread(_ensure_md5_sync, root, pid)
    local_pages_dhash = await asyncio.to_thread(_ensure_dhash_sync, root, pid)
    sauce_lookup = None
    if use_saucenao:
        sauce_lookup = await _prepare_sauce_lookup(
            cfg,
            root,
            pid,
            md5_map=local_pages_md5,
            force=force,
            wait_rate_limit=False,
        )
    proxy = net.proxy_for(cfg, "booru")
    q_as_r18 = bool(bcfg.get("q_as_r18", True))

    try:
        connector = aiohttp.TCPConnector(ssl=_booru_ssl_context())
        async with aiohttp.ClientSession(
            timeout=aiohttp.ClientTimeout(total=45),
            connector=connector,
        ) as sess:
            providers = booru.get_enabled_providers(cfg, session=sess, proxy=proxy)
            if not providers:
                return web.json_response(
                    {"ok": False, "error": "没有可用的外部图库站点"}, status=400
                )
            res = await booru_rec.recover_pixiv_work(
                providers,
                pid,
                local_pages_md5,
                q_as_r18=q_as_r18,
                need_artist_uid=need_artist_uid,
                use_saucenao=use_saucenao,
                sauce_lookup=sauce_lookup,
                local_pages_dhash=local_pages_dhash,
            )
    except Exception as e:  # noqa: BLE001
        return web.json_response(
            {"ok": False, "error": f"外站补全失败：{type(e).__name__}: {e}"},
            status=502,
        )

    applied = await asyncio.to_thread(
        _persist_ext_result_sync, pid, res, respect_manual=not force
    )
    full = await asyncio.to_thread(lib.work_full, pid, root)
    _web().log(
        f"外站补全作品 {pid}：status={res.status} site={res.primary_site or '-'} "
        f"更新字段={len(applied.get('updated_fields') or [])} "
        f"新增标签={applied.get('added_tags', 0)} 外站引用={len(res.refs)}"
    )
    return web.json_response({
        "ok": True,
        "status": res.status,
        "primary_site": res.primary_site,
        "updated_fields": applied.get("updated_fields") or [],
        "added_tags": int(applied.get("added_tags") or 0),
        "skipped_reason": str(applied.get("skipped_reason") or ""),
        "refs_count": len(res.refs),
        "errors": list(res.errors or []),
        "sauce": dict(res.sauce or {}),
        **(_sanitized_work_full(full, root) if full else {}),
    })


async def _enrich_ext_job(
    include_checked: bool = False,
    only_dead: bool = True,
    force: bool = False,
    use_saucenao: bool = False,
) -> None:
    import piext_booru as booru
    from piext_booru import recovery as booru_rec

    root, cfg = _root_and_cfg()
    state = _LIB_ENRICH_EXT
    state.update({
        "running": True,
        "stop_requested": False,
        "include_checked": bool(include_checked),
        "only_dead": bool(only_dead),
        "force": bool(force),
        "use_saucenao": bool(use_saucenao),
        "done": 0,
        "total": 0,
        "ok_count": 0,
        "not_found_count": 0,
        "failed_count": 0,
        "remaining": 0,
        "current_pid": 0,
        "error": "",
    })
    try:
        bcfg, err = _booru_check_ready(cfg)
        if err or bcfg is None:
            state["error"] = err or "外部图库不可用"
            return

        def _load_targets() -> list[dict[str, Any]]:
            conn = pw.db_connect()
            try:
                return lib.missing_ext_works(
                    conn, include_checked=include_checked, only_dead=only_dead
                )
            finally:
                conn.close()

        items = await asyncio.to_thread(_load_targets)
        state["total"] = len(items)
        state["remaining"] = len(items)
        if not items:
            return

        proxy = net.proxy_for(cfg, "booru")
        q_as_r18 = bool(bcfg.get("q_as_r18", True))
        _web().log(
            f"开始批量外站补全：共 {len(items)} 篇"
            f"（only_dead={only_dead}, include_checked={include_checked}, force={force}）"
        )

        connector = aiohttp.TCPConnector(ssl=_booru_ssl_context())
        async with aiohttp.ClientSession(
            timeout=aiohttp.ClientTimeout(total=45),
            connector=connector,
        ) as sess:
            providers = booru.get_enabled_providers(cfg, session=sess, proxy=proxy)
            if not providers:
                state["error"] = "没有可用的外部图库站点"
                return
            for i, item in enumerate(items, 1):
                if state["stop_requested"]:
                    break
                pid = int(item["pid"])
                state["current_pid"] = pid
                need_artist_uid = not bool(item.get("uid"))
                try:
                    md5_map = await asyncio.to_thread(_ensure_md5_sync, root, pid)
                    dhash_map = await asyncio.to_thread(_ensure_dhash_sync, root, pid)
                    sauce_lookup = None
                    if use_saucenao:
                        sauce_lookup = await _prepare_sauce_lookup(
                            cfg,
                            root,
                            pid,
                            md5_map=md5_map,
                            force=force,
                            wait_rate_limit=True,
                            stop_check=lambda: bool(state["stop_requested"]),
                        )
                    res = await booru_rec.recover_pixiv_work(
                        providers,
                        pid,
                        md5_map,
                        q_as_r18=q_as_r18,
                        need_artist_uid=need_artist_uid,
                        use_saucenao=use_saucenao,
                        sauce_lookup=sauce_lookup,
                        local_pages_dhash=dhash_map,
                    )
                    await asyncio.to_thread(
                        _persist_ext_result_sync, pid, res, respect_manual=not force
                    )
                    if res.status == "ok":
                        state["ok_count"] += 1
                    elif res.status == "not_found":
                        state["not_found_count"] += 1
                    else:
                        state["failed_count"] += 1
                        if res.errors:
                            state["error"] = str(res.errors[-1])
                except Exception as e:  # noqa: BLE001
                    state["failed_count"] += 1
                    state["error"] = f"{type(e).__name__}: {e}"
                state["done"] = i
                state["remaining"] = max(0, state["total"] - i)
                await asyncio.sleep(0.2)
    finally:
        try:
            state["remaining"] = await asyncio.to_thread(
                _count_missing_ext, False, True
            )
        except Exception:  # noqa: BLE001
            pass
        state["current_pid"] = 0
        state["running"] = False
        state["stop_requested"] = False
        _web().log(
            f"批量外站补全结束：完成 {state['done']}/{state['total']}，"
            f"命中 {state['ok_count']} · 未找到 {state['not_found_count']} · 失败 {state['failed_count']}"
        )


async def h_library_enrich_ext_start(request: web.Request) -> web.Response:
    body: dict[str, Any] = {}
    try:
        raw = await request.json()
        if isinstance(raw, dict):
            body = raw
    except Exception:  # noqa: BLE001
        pass

    _root, cfg = _root_and_cfg()
    _bcfg, err = _booru_check_ready(cfg)
    if err:
        return web.json_response({"ok": False, "error": err}, status=400)

    include_checked = bool(body.get("include_checked", False))
    only_dead = bool(body.get("only_dead", True))
    force = bool(body.get("force", False))
    use_saucenao = bool(body.get("use_saucenao", False))

    async with _EXT_ENRICH_LOCK:
        if _LIB_ENRICH_EXT.get("running"):
            return web.json_response(
                {"ok": True, "already_running": True, **enrich_ext_snapshot()}
            )
        _LIB_ENRICH_EXT["running"] = True
        _LIB_ENRICH_EXT["stop_requested"] = False
        _LIB_ENRICH_EXT["use_saucenao"] = use_saucenao
        asyncio.create_task(
            _enrich_ext_job(
                include_checked=include_checked,
                only_dead=only_dead,
                force=force,
                use_saucenao=use_saucenao,
            )
        )
    await asyncio.sleep(0.05)
    return web.json_response({"ok": True, **enrich_ext_snapshot()})


async def h_library_enrich_ext_status(request: web.Request) -> web.Response:
    out = enrich_ext_snapshot()
    if not out.get("running"):
        out["remaining"] = await asyncio.to_thread(_count_missing_ext, False, True)
    return web.json_response(out)


async def h_library_enrich_ext_stop(request: web.Request) -> web.Response:
    if _LIB_ENRICH_EXT.get("running"):
        _LIB_ENRICH_EXT["stop_requested"] = True
    return web.json_response({"ok": True, **enrich_ext_snapshot()})


_IMG_FMT_EXT: dict[str, str] = {
    "jpeg": "jpg",
    "jpg": "jpg",
    "png": "png",
    "webp": "webp",
    "gif": "gif",
    "bmp": "bmp",
}


def _verify_downloaded_image(path: Path, url: str = "") -> tuple[bool, str, str]:
    """用 Pillow 严格校验下载的临时文件确为可读图片，返回 (是否有效, 推导扩展名, 错误原因)。"""
    from PIL import Image

    try:
        if not path.is_file() or path.stat().st_size < 128:
            return False, "", "文件过小或不存在"
        with Image.open(path) as im:
            fmt = str(im.format or "").strip().lower()
            im.verify()
    except Exception as e:  # noqa: BLE001
        return False, "", f"非有效图片（{type(e).__name__}）"

    ext = _IMG_FMT_EXT.get(fmt, "")
    if not ext:
        url_ext = url.rsplit(".", 1)[-1].split("?")[0].lower() if "." in url.rsplit("/", 1)[-1] else ""
        ext = _IMG_FMT_EXT.get(url_ext, "")
    if not ext:
        return False, "", f"不支持的图片格式（{fmt or 'unknown'}）"
    return True, ext, ""


def _get_fillable_ext_pages_sync(
    root: Path, pid: int, overwrite: bool = False
) -> list[dict[str, Any]]:
    conn = pw.db_connect()
    try:
        return lib.get_fillable_external_pages(conn, root, pid, overwrite=overwrite)
    finally:
        conn.close()


def _get_ext_refs_sync(pid: int) -> list[dict[str, Any]]:
    conn = pw.db_connect()
    try:
        return lib.get_external_refs(conn, pid)
    finally:
        conn.close()


def _record_ext_image_sync(
    root: Path,
    pid: int,
    page: int,
    dest: Path,
    *,
    site: str,
    source_url: str,
    size: str,
    overwrite: bool,
) -> dict[str, Any]:
    conn = pw.db_connect()
    try:
        res = lib.record_external_image(
            conn,
            root,
            pid,
            page,
            dest,
            site=site,
            source_url=source_url,
            size=size,
            overwrite=overwrite,
        )
        conn.commit()
        return res
    finally:
        conn.close()


def _invalidate_page_thumb(pid: int, page: int) -> None:
    try:
        if hasattr(lib, "_invalidate_thumbs"):
            lib._invalidate_thumbs(pid)
            return
    except Exception:  # noqa: BLE001
        pass
    try:
        thumb = BASE_DIR / "Cache" / "thumbs" / f"{int(pid)}_p{int(page)}.jpg"
        thumb.unlink(missing_ok=True)
    except OSError:
        pass


async def _fill_ext_work(
    pid: int,
    cfg: dict[str, Any],
    root: Path,
    *,
    overwrite: bool = False,
    pages: list[int] | None = None,
    use_saucenao: bool = False,
) -> tuple[dict[str, Any], int]:
    import os
    import piext_booru as booru
    from piext_booru import recovery as booru_rec

    bcfg = booru.normalize_booru_config(cfg)
    if not bcfg.get("enabled"):
        return {
            "ok": False,
            "error": "外部图库总开关未开启，请先在 WebUI「外部图库」页启用",
        }, 400

    existing = await asyncio.to_thread(lib.work, pid)
    if not existing:
        return {"ok": False, "error": "库里没有这个作品"}, 404
    w_row = existing.get("work") or {}
    folder = str(w_row.get("folder") or "").strip()
    if not folder or not lib._valid_folder_name(folder):
        return {"ok": False, "error": "作品画师目录异常，无法落盘"}, 400
    work_dir = _web()._safe_under(root, str(root / folder))
    if work_dir is None:
        return {"ok": False, "error": "作品目录越界，已拒绝"}, 400

    proxy = net.proxy_for(cfg, "booru")
    candidates = await asyncio.to_thread(_get_fillable_ext_pages_sync, root, pid, overwrite)

    # 若候选为空且尚未查过外站（或无外站引用），自动先做一次外站恢复写入 refs 再取候选
    if not candidates:
        ext_status = str(w_row.get("ext_status") or "").strip()
        existing_refs = await asyncio.to_thread(_get_ext_refs_sync, pid)
        if not ext_status or not existing_refs:
            _b_ok, _b_err = _booru_check_ready(cfg)
            if _b_ok is not None and not _b_err:
                md5_map = await asyncio.to_thread(_ensure_md5_sync, root, pid)
                dhash_map = await asyncio.to_thread(_ensure_dhash_sync, root, pid)
                sauce_lookup = None
                if use_saucenao:
                    sauce_lookup = await _prepare_sauce_lookup(
                        cfg,
                        root,
                        pid,
                        md5_map=md5_map,
                        force=False,
                        wait_rate_limit=False,
                    )
                connector_rec = aiohttp.TCPConnector(ssl=_booru_ssl_context())
                try:
                    async with aiohttp.ClientSession(
                        timeout=aiohttp.ClientTimeout(total=45),
                        connector=connector_rec,
                    ) as rec_sess:
                        providers = booru.get_enabled_providers(
                            cfg, session=rec_sess, proxy=proxy
                        )
                        if providers:
                            rec_res = await booru_rec.recover_pixiv_work(
                                providers,
                                pid,
                                md5_map,
                                q_as_r18=bool(bcfg.get("q_as_r18", True)),
                                need_artist_uid=not bool(w_row.get("uid")),
                                use_saucenao=use_saucenao,
                                sauce_lookup=sauce_lookup,
                                local_pages_dhash=dhash_map,
                            )
                            await asyncio.to_thread(
                                _persist_ext_result_sync,
                                pid,
                                rec_res,
                                respect_manual=True,
                            )
                except Exception:  # noqa: BLE001
                    pass
                candidates = await asyncio.to_thread(
                    _get_fillable_ext_pages_sync, root, pid, overwrite
                )

    if pages is not None:
        wanted = {int(p) for p in pages}
        candidates = [c for c in candidates if int(c.get("page", -1)) in wanted]

    filled_pages: list[dict[str, Any]] = []
    skipped_pages: list[dict[str, Any]] = []
    failed_pages: list[dict[str, Any]] = []

    if candidates:
        work_dir.mkdir(parents=True, exist_ok=True)
        connector = aiohttp.TCPConnector(ssl=_booru_ssl_context())
        provider_cache: dict[str, Any] = {}
        async with aiohttp.ClientSession(
            timeout=aiohttp.ClientTimeout(total=120),
            connector=connector,
        ) as sess:
            for item in candidates:
                page = int(item.get("page") or 0)
                site = str(item.get("site") or "").strip().lower()
                if site not in provider_cache:
                    provider_cache[site] = booru.get_provider_by_site(
                        cfg, site, session=sess, proxy=proxy
                    )
                provider = provider_cache[site]
                if provider is None:
                    failed_pages.append({
                        "page": page,
                        "site": site,
                        "error": f"无法构造站点 {site or 'unknown'} 下载客户端",
                    })
                    continue

                url_attempts: list[tuple[str, str]] = []
                file_url = str(item.get("file_url") or "").strip()
                sample_url = str(item.get("sample_url") or "").strip()
                if file_url:
                    url_attempts.append((file_url, "original"))
                if sample_url and sample_url != file_url:
                    url_attempts.append((sample_url, "regular"))
                if not url_attempts:
                    failed_pages.append({
                        "page": page,
                        "site": site,
                        "error": "外站记录缺少可用图片链接",
                    })
                    continue

                tmp_path = work_dir / f".ext_fill_{pid}_p{page}_{time.time_ns()}.tmp"
                dl_ok = False
                used_url = ""
                used_size = "original"
                verified_ext = ""
                last_err = ""

                try:
                    for try_url, size_label in url_attempts:
                        try:
                            if tmp_path.exists():
                                tmp_path.unlink(missing_ok=True)
                            await provider.download_file(try_url, tmp_path)
                            ok_img, ext, why = await asyncio.to_thread(
                                _verify_downloaded_image, tmp_path, try_url
                            )
                            if ok_img:
                                dl_ok = True
                                used_url = try_url
                                used_size = size_label
                                verified_ext = ext
                                break
                            last_err = why
                        except Exception as e:  # noqa: BLE001
                            last_err = f"{type(e).__name__}: {e}"

                    if not dl_ok:
                        failed_pages.append({
                            "page": page,
                            "site": site,
                            "error": last_err or "下载失败",
                        })
                        continue

                    dest = work_dir / f"{pid}_p{page}_original.{verified_ext}"
                    if not overwrite and dest.exists() and await asyncio.to_thread(
                        lib.is_healthy_image, dest
                    ):
                        skipped_pages.append({
                            "page": page,
                            "site": site,
                            "reason": "healthy_exists",
                        })
                        continue

                    await asyncio.to_thread(os.replace, tmp_path, dest)
                    rec = await asyncio.to_thread(
                        _record_ext_image_sync,
                        root,
                        pid,
                        page,
                        dest,
                        site=site,
                        source_url=used_url,
                        size=used_size,
                        overwrite=overwrite,
                    )
                    if rec.get("recorded"):
                        await asyncio.to_thread(_invalidate_page_thumb, pid, page)
                        filled_pages.append({
                            "page": page,
                            "site": site,
                            "size": used_size,
                            "file": rec.get("file") or "",
                            "bytes": rec.get("bytes") or 0,
                            "width": rec.get("width") or 0,
                            "height": rec.get("height") or 0,
                        })
                    else:
                        skipped_pages.append({
                            "page": page,
                            "site": site,
                            "reason": str(rec.get("reason") or "skipped"),
                        })
                except Exception as e:  # noqa: BLE001
                    failed_pages.append({
                        "page": page,
                        "site": site,
                        "error": f"{type(e).__name__}: {e}",
                    })
                finally:
                    try:
                        if tmp_path.exists():
                            tmp_path.unlink(missing_ok=True)
                    except OSError:
                        pass

    full = await asyncio.to_thread(lib.work_full, pid, root)
    sanitized = _sanitized_work_full(full, root) if full else {}
    _web().log(
        f"外站补图作品 {pid}：成功 {len(filled_pages)} 页 · "
        f"跳过 {len(skipped_pages)} 页 · 失败 {len(failed_pages)} 页"
    )
    return {
        "ok": True,
        "source": "booru",
        "filled_pages": filled_pages,
        "skipped_pages": skipped_pages,
        "failed_pages": failed_pages,
        "work": sanitized,
    }, 200


async def h_library_work_fill_ext(request: web.Request) -> web.Response:
    raw = str(request.match_info.get("pid") or "").strip()
    if not raw.isdigit():
        return web.json_response({"ok": False, "error": "pid 要是数字"}, status=400)
    pid = int(raw)

    body: dict[str, Any] = {}
    try:
        j = await request.json()
        if isinstance(j, dict):
            body = j
    except Exception:  # noqa: BLE001
        pass

    overwrite = bool(body.get("overwrite", False))
    use_saucenao = bool(body.get("use_saucenao", False))
    raw_pages = body.get("pages")
    pages: list[int] | None = None
    if raw_pages is not None:
        if not isinstance(raw_pages, list):
            return web.json_response({"ok": False, "error": "pages 必须是整数列表"}, status=400)
        pages = []
        for p in raw_pages:
            try:
                pi = int(p)
            except (TypeError, ValueError):
                return web.json_response({"ok": False, "error": f"无效页码：{p}"}, status=400)
            if pi < 0:
                return web.json_response({"ok": False, "error": f"页码不能为负数：{pi}"}, status=400)
            pages.append(pi)

    root, cfg = _root_and_cfg()
    payload, status = await _fill_ext_work(
        pid, cfg, root, overwrite=overwrite, pages=pages,
        use_saucenao=use_saucenao,
    )
    return web.json_response(payload, status=status)


def register_routes(app: web.Application) -> None:
    app.router.add_get("/offline", h_offline_page)
    app.router.add_get("/static/{name:.+}", h_static)
    app.router.add_get("/api/library/feed", h_library_feed)
    app.router.add_get("/api/library/artists", h_library_artists)
    app.router.add_get("/api/library/tags", h_library_tags)
    app.router.add_get("/api/library/work", h_library_work)
    app.router.add_patch("/api/library/work/{pid}", h_library_work_patch)
    app.router.add_post("/api/library/work/{pid}/refresh", h_library_work_refresh)
    app.router.add_post("/api/library/work/{pid}/enrich_ext", h_library_work_enrich_ext)
    app.router.add_post("/api/library/work/{pid}/fill", h_library_work_fill)
    app.router.add_post("/api/library/work/{pid}/fill_ext", h_library_work_fill_ext)
    app.router.add_post("/api/library/work/{pid}/reload", h_library_work_reload)
    app.router.add_post("/api/library/folder/reload", h_library_folder_reload)
    app.router.add_delete("/api/library/work/{pid}", h_library_work_delete)
    app.router.add_delete("/api/library/work/{pid}/page/{page}", h_library_page_delete)
    app.router.add_delete("/api/library/artist", h_library_artist_delete)
    app.router.add_post("/api/library/batch", h_library_batch)
    app.router.add_get("/api/library/trash", h_library_trash)
    app.router.add_post("/api/library/trash/empty", h_library_trash_empty)
    app.router.add_post("/api/library/artist/meta", h_library_artist_meta)
    app.router.add_post("/api/library/rescue", h_library_rescue)
    app.router.add_post("/api/library/enrich", h_library_enrich)
    app.router.add_get("/api/library/enrich/status", h_library_enrich_status)
    app.router.add_post("/api/library/enrich_ext/start", h_library_enrich_ext_start)
    app.router.add_get("/api/library/enrich_ext/status", h_library_enrich_ext_status)
    app.router.add_post("/api/library/enrich_ext/stop", h_library_enrich_ext_stop)
