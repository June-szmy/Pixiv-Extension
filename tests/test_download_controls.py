# 下载任务控制（暂停/继续、清除已完成、缩略图预览开关）+ UI 交互修复回归测试
# 用法：.venv\Scripts\python.exe tests\test_download_controls.py
from __future__ import annotations

import asyncio
import json
import re
import sys
import tempfile
from pathlib import Path

import aiohttp
from aiohttp import web
from aiohttp.test_utils import TestClient, TestServer

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))

import piext_download as dl  # noqa: E402
import piext_web as webmod  # noqa: E402

FAILS: list[str] = []


def check(name: str, cond: bool, extra: str = "") -> None:
    print(("ok   " if cond else "FAIL ") + name + (f"  [{extra}]" if extra else ""))
    if not cond:
        FAILS.append(name)


def test_task_manager_pause_and_clear() -> None:
    saved = dict(dl.TASKS._tasks)
    try:
        dl.TASKS._tasks.clear()
        t_run = dl.TASKS.create("user", "111")
        t_run.status = "running"
        t_pend = dl.TASKS.create("pid", "222")
        t_done = dl.TASKS.create("pid", "333")
        t_done.status = "done"
        t_err = dl.TASKS.create("user", "444")
        t_err.status = "error"

        # 暂停与继续
        got = dl.TASKS.set_paused(t_run.id, True)
        check("set_paused(True) 切到 paused",
              got is t_run and t_run.paused is True and t_run.status == "paused")
        check("running() 包含 paused 与 pending",
              {t.id for t in dl.TASKS.running()} == {t_run.id, t_pend.id})
        check("已完成任务不可暂停（返回 None）",
              dl.TASKS.set_paused(t_done.id, True) is None)

        got2 = dl.TASKS.set_paused(t_run.id, False)
        check("set_paused(False) 恢复 running",
              got2 is t_run and t_run.paused is False and t_run.status == "running")

        # 清除已完成
        dl.TASKS.set_paused(t_run.id, True)
        removed = dl.TASKS.clear_finished()
        check("clear_finished 清掉 done 与 error 共 2 条", removed == 2, str(removed))
        left_ids = {t.id for t in dl.TASKS.all()}
        check("clear_finished 保留 paused 与 pending",
              left_ids == {t_run.id, t_pend.id}, str(left_ids))
    finally:
        dl.TASKS._tasks.clear()
        dl.TASKS._tasks.update(saved)


def test_wait_if_paused_async() -> None:
    async def run() -> None:
        t = dl.Task(id=999, kind="user", target="123", status="running", paused=True)
        stage: list[str] = []

        async def worker() -> None:
            stage.append("before")
            await dl._wait_if_paused(t)
            stage.append("after")

        coro = asyncio.create_task(worker())
        await asyncio.sleep(0.15)
        check("_wait_if_paused 暂停期间挂起协程",
              stage == ["before"] and t.status == "paused", str(stage))

        t.paused = False
        await asyncio.wait_for(coro, timeout=2.0)
        check("_wait_if_paused 恢复后继续执行并切回 running",
              stage == ["before", "after"] and t.status == "running", str(stage))

    asyncio.run(run())


async def test_http_apis() -> None:
    saved_tasks = dict(dl.TASKS._tasks)
    old_cfg_path = webmod.CONFIG_PATH
    with tempfile.TemporaryDirectory(ignore_cleanup_errors=True) as td:
        cfg_path = Path(td) / "config.json"
        cfg_path.write_text(json.dumps({
            "web_password": "pw123",
            "download": {"preview": True},
        }), encoding="utf-8")
        webmod.CONFIG_PATH = cfg_path
        dl.TASKS._tasks.clear()

        try:
            t_active = dl.TASKS.create("user", "6049901")
            t_active.status = "running"
            t_done = dl.TASKS.create("pid", "151494082")
            t_done.status = "done"

            app = webmod.build_app()
            async with TestClient(TestServer(app)) as client:
                r = await client.post("/api/login", json={"password": "pw123"})
                check("测试登录 200", r.status == 200)

                # 1. task_thumbs 默认关闭，支持切换并写回配置
                r = await client.get("/api/download/settings")
                d = await r.json()
                check("GET /api/download/settings 默认 task_thumbs=False",
                      r.status == 200 and d.get("task_thumbs") is False, str(d))

                r = await client.post("/api/download/settings", json={"task_thumbs": True})
                d2 = await r.json()
                check("POST /api/download/settings 开启 task_thumbs",
                      r.status == 200 and d2.get("task_thumbs") is True, str(d2))

                r = await client.post("/api/download/settings", json={"task_thumbs": False})
                d3 = await r.json()
                check("POST /api/download/settings 关闭 task_thumbs",
                      r.status == 200 and d3.get("task_thumbs") is False, str(d3))

                # 2. 暂停 / 继续接口
                r = await client.post(f"/api/download/tasks/{t_active.id}/pause", json={"paused": True})
                dp = await r.json()
                check("POST /api/download/tasks/{id}/pause 暂停成功",
                      r.status == 200 and dp["task"]["status"] == "paused" and dp["task"]["paused"] is True,
                      str(dp))

                r = await client.post(f"/api/download/tasks/{t_active.id}/pause", json={"paused": False})
                dr = await r.json()
                check("POST /api/download/tasks/{id}/pause 继续成功",
                      r.status == 200 and dr["task"]["status"] == "running" and dr["task"]["paused"] is False,
                      str(dr))

                r404 = await client.post("/api/download/tasks/999999/pause", json={"paused": True})
                check("不存在任务暂停返回 404", r404.status == 404, str(r404.status))

                r409 = await client.post(f"/api/download/tasks/{t_done.id}/pause", json={"paused": True})
                check("已结束任务暂停返回 409", r409.status == 409, str(r409.status))

                # 3. 清除队列接口
                r_clr = await client.post("/api/download/tasks/clear", json={})
                dc = await r_clr.json()
                check("POST /api/download/tasks/clear 清除已完成并保留活跃任务",
                      r_clr.status == 200 and dc.get("removed") == 1
                      and [x["id"] for x in dc["items"]] == [t_active.id],
                      str(dc))

                # 4. 取消接口（活跃任务 200、取消中再暂停返回 409、已结束返回 409）
                r_cancel = await client.post(f"/api/download/tasks/{t_active.id}/cancel", json={})
                d_cancel = await r_cancel.json()
                check("POST /api/download/tasks/{id}/cancel 请求取消成功",
                      r_cancel.status == 200 and d_cancel["task"]["cancel_requested"] is True,
                      str(d_cancel))

                r_pause_after = await client.post(f"/api/download/tasks/{t_active.id}/pause", json={"paused": True})
                check("取消中任务不可再暂停（返回 409）", r_pause_after.status == 409, str(r_pause_after.status))

                t_cancelled = dl.TASKS.create("pid", "777")
                t_cancelled.status = "cancelled"
                r_c409 = await client.post(f"/api/download/tasks/{t_cancelled.id}/cancel", json={})
                check("已取消任务再取消返回 409", r_c409.status == 409, str(r_c409.status))
        finally:
            webmod.CONFIG_PATH = old_cfg_path
            dl.TASKS._tasks.clear()
            dl.TASKS._tasks.update(saved_tasks)


async def test_fetch_progress_and_graceful_cancel() -> None:
    payload_p0 = b"A" * 2048
    requested_pages: list[str] = []

    with tempfile.TemporaryDirectory(ignore_cleanup_errors=True) as td:
        root = Path(td)

        async def handle_img(request: web.Request) -> web.StreamResponse:
            name = request.match_info["name"]
            requested_pages.append(name)
            resp = web.StreamResponse(
                status=200,
                headers={"Content-Length": str(len(payload_p0)), "Content-Type": "image/jpeg"},
            )
            await resp.prepare(request)
            await resp.write(payload_p0[:1024])
            await asyncio.sleep(0.05)
            # 模拟下载第 1 张图途中点击取消
            t.cancel_requested = True
            await resp.write(payload_p0[1024:])
            await resp.write_eof()
            return resp

        img_app = web.Application()
        img_app.router.add_get("/img/{name}", handle_img)

        t = dl.Task(id=888, kind="pid", target="55555", status="running")
        recorded: list[tuple[int, int]] = []

        async with TestServer(img_app) as srv:
            base = str(srv.make_url("/img"))

            class StubClient:
                pass

            detail = {
                "userId": 1001,
                "userName": "画师Test",
                "illustType": 0,
                "pageCount": 3,
                "urls": {"original": f"{base}/55555_p0.jpg"},
            }
            async with aiohttp.ClientSession() as sess:
                # 1) 单文件 on_progress 回调收到中间字节数与总大小
                out1 = root / "direct.jpg"
                ok1, msg1 = await dl._fetch_file(
                    sess, f"{base}/direct.jpg", out1, None,
                    on_progress=lambda g, tot: recorded.append((g, tot)),
                )
                check(
                    "_fetch_file 上报已下载字节数与总大小",
                    ok1 and out1.read_bytes() == payload_p0
                    and (0, len(payload_p0)) in recorded
                    and (1024, len(payload_p0)) in recorded
                    and (len(payload_p0), len(payload_p0)) in recorded,
                    f"{ok1} {msg1} {recorded}",
                )

                # 2) download_work 在第 0 张图中途收到 cancel_requested 后，下完第 0 张并取消第 1/2 张
                t.cancel_requested = False
                requested_pages.clear()
                n, files, errs = await dl.download_work(
                    StubClient(), sess, 55555, root, None,
                    on_file=t.add_file, size="original", detail=detail, task=t,
                )
                check(
                    "download_work 下完当前图后停止后续页",
                    n == 1 and len(files) == 1 and requested_pages == ["55555_p0.jpg"]
                    and Path(files[0]).read_bytes() == payload_p0 and not errs,
                    f"n={n} req={requested_pages} files={files} errs={errs}",
                )
                check("download_work 结束后清空 cur_file/cur_bytes 进度",
                      t.cur_file == "" and t.cur_bytes == 0 and t.cur_total_bytes == 0)

        # 3) 暂停中的任务调用 request_cancel 立即唤醒 _wait_if_paused 并可被 clear_finished 清理
        saved = dict(dl.TASKS._tasks)
        try:
            dl.TASKS._tasks.clear()
            tp = dl.TASKS.create("user", "999")
            tp.status = "running"
            dl.TASKS.set_paused(tp.id, True)
            waiter = asyncio.create_task(dl._wait_if_paused(tp))
            await asyncio.sleep(0.1)
            dl.TASKS.request_cancel(tp.id)
            await asyncio.wait_for(waiter, timeout=2.0)
            check("暂停任务取消后立即唤醒 _wait_if_paused",
                  tp.cancel_requested is True and tp.paused is False)
            tp.status = "cancelled"
            cleared = dl.TASKS.clear_finished()
            check("clear_finished 可清除 cancelled 状态任务", cleared == 1, str(cleared))
        finally:
            dl.TASKS._tasks.clear()
            dl.TASKS._tasks.update(saved)


def test_static_ui_checks() -> None:
    css = (ROOT / "static" / "offline.css").read_text(encoding="utf-8")
    check("offline.css 在 :root 定义 --ox-accent 使弹窗按钮可见",
          bool(re.search(r":root\s*,\s*\.ox-wrap\s*\{[\s\S]*--ox-accent:", css)))

    html = (ROOT / "webui.html").read_text(encoding="utf-8")
    for frag in ("window.goWebPage", "isUserBusyInMain", "toggleDlTaskThumbs",
                 "toggleDlTaskPause", "cancelDlTask", "fmtTaskByteProg",
                 "clearFinishedDlTasks", "清除队列", "取消下载"):
        check(f"webui.html 包含 {frag}", frag in html)

    # 3 秒日志轮询内不能再调用 OfflinePixiv.mount
    m_boot = re.search(r"async function boot\(\) \{[\s\S]*?\n\}", html)
    check("boot() 日志轮询已移除 OfflinePixiv.mount 防止清空选中",
          bool(m_boot) and "OfflinePixiv.mount" not in m_boot.group(0))

    js = (ROOT / "static" / "offline.js").read_text(encoding="utf-8")
    for frag in ("open-active-dl", "没有正在下载中的任务", "dl-task-pause",
                 "dl-task-cancel", "ox-mdl-cancel", "fmtTaskByteProg",
                 "isUserBusy", "global.goWebPage"):
        check(f"offline.js 包含 {frag}", frag in js)


def main() -> int:
    test_task_manager_pause_and_clear()
    test_wait_if_paused_async()
    asyncio.run(test_http_apis())
    asyncio.run(test_fetch_progress_and_graceful_cancel())
    test_static_ui_checks()
    print()
    if FAILS:
        print(f"FAILED {len(FAILS)}: {FAILS}")
        return 1
    print("ALL OK")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
