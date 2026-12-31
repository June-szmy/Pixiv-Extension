"""piext_download.py —— WebUI 版 Pixiv 下载器

把原来 main.py 的命令行下载功能搬成可被 WebUI 调用的服务：
    * 按作品 PID 下载（多页 + 动图 ugoira → gif）
    * 按画师 UID 批量下载（最近 N 个作品）
    * 下载任务在内存里排队执行，进度可查，不阻塞 WebUI 请求

与原 main.py 的差异：
    * 不再 print 进度，改成回调写进任务状态
    * 动图合成沿用原来 ffmpeg `-r 帧数` 的做法（等价固定帧率）
    * 保存路径仍是 {pathHome}/{画师名}/
"""

from __future__ import annotations

import asyncio
import itertools
import os
import re
import shutil
import subprocess
import time
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Awaitable, Callable

import aiohttp

import piext_library as lib
import piext_net as net
import pixiv_watch as pw

BASE_DIR = Path(__file__).resolve().parent
FFMPEG = BASE_DIR / "tools" / "ffmpeg" / "bin" / "ffmpeg.exe"
UNZIP = BASE_DIR / "tools" / "GnuWin32" / "bin" / "unzip.exe"

# 单文件大小上限（防呆，正常图远小于此）
MAX_FILE_BYTES = 200 * 1024 * 1024
# 单个作品最多抓多少页
MAX_PAGES = 100

IMG_HEADERS = {
    "referer": "https://www.pixiv.net/",
    "user-agent": (
        "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 "
        "(KHTML, like Gecko) Chrome/137.0.0.0 Safari/537.36"
    ),
}


# --------------------------------------------------------------------------
# 任务
# --------------------------------------------------------------------------
@dataclass
class Task:
    id: int
    kind: str                    # 'pid' | 'user'
    target: str                  # pid 或 uid
    status: str = "pending"      # pending | running | paused | done | error | cancelled
    message: str = ""
    total: int = 0               # 预估作品数（user 任务才有意义）
    done: int = 0                # 已完成作品数
    files: list[str] = field(default_factory=list)      # 文件名，给消息文本用
    paths: list[str] = field(default_factory=list)      # 绝对路径，给预览用
    skipped: int = 0                                     # 本地已有、跳过的作品数
    paused: bool = False
    cancel_requested: bool = False
    cur_file: str = ""
    cur_bytes: int = 0
    cur_total_bytes: int = 0
    created_at: float = field(default_factory=time.time)
    finished_at: float = 0.0

    def add_file(self, path: Path) -> None:
        """记一个刚落盘的文件。files 只留名字，paths 留完整路径供页面预览。"""
        self.files.append(path.name)
        self.paths.append(str(path))

    def clear_cur_progress(self) -> None:
        self.cur_file = ""
        self.cur_bytes = 0
        self.cur_total_bytes = 0

    def progress_cb(self, file_name: str) -> Callable[[int, int], None]:
        """初始化当前下载文件的字节计数，并返回更新回调。"""
        self.cur_file = file_name
        self.cur_bytes = 0
        self.cur_total_bytes = 0

        def _on_prog(got: int, total: int) -> None:
            self.cur_bytes = got
            self.cur_total_bytes = total

        return _on_prog

    def to_dict(self) -> dict[str, Any]:
        return {
            "id": self.id,
            "kind": self.kind,
            "target": self.target,
            "status": self.status,
            "message": self.message,
            "total": self.total,
            "done": self.done,
            "files": self.files[-50:],   # 只回传最近 50 个,别撑爆响应
            "paths": self.paths[-50:],
            "file_count": len(self.files),
            "skipped": self.skipped,
            "paused": self.paused,
            "cancel_requested": self.cancel_requested,
            "cur_file": self.cur_file,
            "cur_bytes": self.cur_bytes,
            "cur_total_bytes": self.cur_total_bytes,
            "created_at": self.created_at,
            "finished_at": self.finished_at,
        }


_FINISHED_STATUSES = ("done", "error", "cancelled")


class TaskManager:
    """内存任务表。进程重启就清空，但文件已经落盘，不影响结果。"""

    def __init__(self, keep: int = 100) -> None:
        self._seq = itertools.count(1)
        self._tasks: dict[int, Task] = {}
        self._keep = keep
        self._running: set[int] = set()

    def create(self, kind: str, target: str) -> Task:
        t = Task(id=next(self._seq), kind=kind, target=target)
        self._tasks[t.id] = t
        self._trim()
        return t

    def get(self, tid: int) -> Task | None:
        return self._tasks.get(tid)

    def all(self) -> list[Task]:
        return sorted(self._tasks.values(), key=lambda t: t.id, reverse=True)

    def running(self) -> list[Task]:
        return [t for t in self._tasks.values()
                if t.status in ("pending", "running", "paused")]

    def set_paused(self, tid: int, paused: bool) -> Task | None:
        t = self._tasks.get(int(tid))
        if t is None or t.status in _FINISHED_STATUSES or t.cancel_requested:
            return None
        t.paused = bool(paused)
        t.status = "paused" if t.paused else "running"
        return t

    def request_cancel(self, tid: int) -> Task | None:
        """请求温和取消：标记取消并唤醒暂停中的任务，等当前图片下完后退出。"""
        t = self._tasks.get(int(tid))
        if t is None or t.status in _FINISHED_STATUSES:
            return None
        t.cancel_requested = True
        if t.paused or t.status == "paused":
            t.paused = False
            t.status = "running"
        return t

    def clear_finished(self) -> int:
        dead = [tid for tid, t in self._tasks.items() if t.status in _FINISHED_STATUSES]
        for tid in dead:
            self._tasks.pop(tid, None)
        return len(dead)

    def _trim(self) -> None:
        if len(self._tasks) <= self._keep:
            return
        done = sorted(
            (t for t in self._tasks.values()
             if t.status in _FINISHED_STATUSES),
            key=lambda t: t.id,
        )
        for t in done[: max(0, len(self._tasks) - self._keep)]:
            self._tasks.pop(t.id, None)


TASKS = TaskManager()


async def _wait_if_paused(task: Task | None) -> None:
    """若任务处于暂停状态则挂起等待，恢复或取消后切回 running。"""
    if task is None:
        return
    while task.paused and not task.cancel_requested:
        if task.status not in _FINISHED_STATUSES:
            task.status = "paused"
        await asyncio.sleep(0.3)
    if task.status == "paused":
        task.status = "running"


# --------------------------------------------------------------------------
# 底层：下载一个文件
# --------------------------------------------------------------------------
async def _fetch_file(
    session: aiohttp.ClientSession,
    url: str,
    dest: Path,
    proxy: str | None,
    retries: int = 3,
    overwrite: bool = False,
    on_progress: Callable[[int, int], None] | None = None,
) -> tuple[bool, str]:
    """下载单个文件。返回 (成功, 提示)。非 overwrite 时已存在且 >1KB 跳过。"""
    if not overwrite and dest.exists() and dest.stat().st_size > 1024:
        return True, "已存在，跳过"
    dest.parent.mkdir(parents=True, exist_ok=True)
    tmp = dest.with_suffix(dest.suffix + ".part")
    last = ""
    for attempt in range(1, retries + 1):
        try:
            async with session.get(url, proxy=proxy, headers=IMG_HEADERS) as r:
                if r.status == 404:
                    return False, "404 不存在"
                if r.status != 200:
                    last = f"HTTP {r.status}"
                else:
                    cl = int(r.headers.get("content-length") or 0)
                    if cl > MAX_FILE_BYTES:
                        return False, f"文件过大 {cl // 1024 // 1024}MB"
                    if on_progress:
                        on_progress(0, cl)
                    size = 0
                    too_big = False
                    with open(tmp, "wb") as f:
                        async for chunk in r.content.iter_chunked(64 * 1024):
                            f.write(chunk)
                            size += len(chunk)
                            if on_progress:
                                on_progress(size, cl)
                            if size > MAX_FILE_BYTES:
                                too_big = True
                                break
                    if too_big:
                        # 以前这里 break 之后照样 replace 转正，把截断的半截文件当成功
                        tmp.unlink(missing_ok=True)
                        return False, f"超过上限 {size // 1024 // 1024}MB"
                    if size < 512:
                        last = f"内容异常({size}B)"
                    else:
                        tmp.replace(dest)
                        return True, f"{size // 1024}KB"
        except Exception as e:  # noqa: BLE001
            last = f"{type(e).__name__}"
        if attempt < retries:
            await asyncio.sleep(1.5 * attempt)
    try:
        tmp.unlink(missing_ok=True)
    except OSError:
        pass
    return False, last or "失败"


# --------------------------------------------------------------------------
# 动图：zip → 帧 → gif
# --------------------------------------------------------------------------
async def _run_cmd(args: list[str], timeout: int = 180) -> tuple[int, str]:
    """跑外部命令（ffmpeg/unzip），异步等它结束。"""
    def _run() -> tuple[int, str]:
        try:
            p = subprocess.run(
                args, capture_output=True, timeout=timeout,
                creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0),
            )
            out = (p.stdout or b"") + (p.stderr or b"")
            return p.returncode, out.decode("utf-8", errors="replace")[-1500:]
        except subprocess.TimeoutExpired:
            return -1, "执行超时"
        except FileNotFoundError:
            return -2, f"找不到程序：{args[0]}"
        except Exception as e:  # noqa: BLE001
            return -3, f"{type(e).__name__}: {e}"

    return await asyncio.to_thread(_run)


async def _download_ugoira(
    session: aiohttp.ClientSession,
    pid: int,
    zip_url: str,
    work_dir: Path,
    proxy: str | None,
    blur_sigma: float | None = None,
    task: Task | None = None,
) -> tuple[bool, str]:
    """下 ugoira 的 zip，解压，用 ffmpeg 合成 gif。

    blur_sigma 给了就多合成一份 {pid}_b{sigma}.gif：PIL 直接糊 gif 只取第一帧，
    所以必须在合成前逐帧模糊；两份都从同一批帧出，原图不删。
    """
    gif_path = work_dir / f"{pid}.gif"
    blur_path = (
        work_dir / f"{pid}_b{float(blur_sigma):g}.gif" if blur_sigma else None
    )
    need_plain = not gif_ok(gif_path)
    need_blur = blur_path is not None and not gif_ok(blur_path)
    if not need_plain and not need_blur:
        return True, "gif 已存在，跳过"

    if not UNZIP.exists():
        return False, f"缺 unzip：{UNZIP}"
    if not FFMPEG.exists():
        return False, f"缺 ffmpeg：{FFMPEG}"

    work_dir.mkdir(parents=True, exist_ok=True)
    zip_path = work_dir / f"{pid}.zip"
    frame_dir = work_dir / f"{pid}_frames"

    # 不管成功失败都清掉中间产物：残留的 zip 会被 pids_already_downloaded 当成
    # 「这个作品已经下过」，那个 pid 就永远卡住不再重试
    try:
        prog_cb = task.progress_cb(zip_path.name) if task is not None else None
        try:
            ok, msg = await _fetch_file(
                session, zip_url, zip_path, proxy, on_progress=prog_cb
            )
        finally:
            if task is not None:
                task.clear_cur_progress()
        if not ok:
            return False, f"zip 下载失败：{msg}"

        if frame_dir.exists():
            shutil.rmtree(frame_dir, ignore_errors=True)
        frame_dir.mkdir(parents=True, exist_ok=True)

        code, out = await _run_cmd([str(UNZIP), "-o", str(zip_path), "-d", str(frame_dir)])
        if code != 0:
            return False, f"解压失败：{out[:200]}"

        frames = sorted(p for p in frame_dir.iterdir() if p.is_file())
        if not frames:
            return False, "解压后没有帧"

        # 沿用原做法：按帧数设帧率，-r N 表示 1 秒放 N 帧
        out = ""
        if need_plain:
            code, out = await _run_cmd([
                str(FFMPEG), "-y", "-r", str(len(frames)),
                "-i", str(frame_dir / "%06d.jpg"),
                str(gif_path),
            ])
            if code != 0 or not gif_path.exists():
                return False, f"gif 合成失败：{out[:200]}"

        blur_note = ""
        if need_blur and blur_path is not None:
            # 模糊是「多要一份」：糊不出来就退回原图，别把整条下载判失败
            try:
                await asyncio.to_thread(_blur_frames, frames, float(blur_sigma or 0))
                code, out = await _run_cmd([
                    str(FFMPEG), "-y", "-r", str(len(frames)),
                    "-i", str(frame_dir / "%06d.jpg"),
                    str(blur_path),
                ])
                if code != 0 or not blur_path.exists():
                    blur_note = "；模糊版没合出来"
            except Exception as e:  # noqa: BLE001
                blur_note = f"；模糊版没合出来（{type(e).__name__}）"

        if not gif_path.exists() and (blur_path is None or not blur_path.exists()):
            return False, f"gif 合成失败：{out[:200]}"

        size = gif_path.stat().st_size // 1024 if gif_path.exists() else 0
        return True, f"{size}KB{blur_note}"
    finally:
        try:
            zip_path.unlink(missing_ok=True)
        except OSError:
            pass
        shutil.rmtree(frame_dir, ignore_errors=True)


def _blur_frames(frames: list[Path], sigma: float) -> None:
    """把解出来的帧逐张糊掉（原地覆盖）。PIL 糊 gif 只取第一帧，只能这么做。"""
    from PIL import Image, ImageFilter

    sigma = max(0.0, float(sigma))
    for p in frames:
        try:
            with Image.open(p) as im:
                im = im.convert("RGB")
                im.filter(ImageFilter.GaussianBlur(radius=sigma)).save(
                    p, "JPEG", quality=92
                )
        except Exception:  # noqa: BLE001
            continue


# --------------------------------------------------------------------------
# 下载一个作品
# --------------------------------------------------------------------------
async def download_work(
    client: pw.PixivClient,
    session: aiohttp.ClientSession,
    pid: int,
    root: Path,
    proxy: str | None,
    on_file: Callable[[Path], None] | None = None,
    size: str = "original",
    ugoira_src: bool = False,
    detail: dict[str, Any] | None = None,
    ugoira_blur: float | None = None,
    overwrite: bool = False,
    task: Task | None = None,
) -> tuple[int, list[str], list[str]]:
    """下载一个作品的全部图片（或动图）。返回 (成功数, 文件名列表, 错误列表)。

    detail 传了就复用，不再查一次 /ajax/illust/{pid}。
    ugoira_blur 给了 sigma 时，动图额外合成一份帧内模糊的 {pid}_b{sigma}.gif。
    """
    detail = detail or await client.work_detail(pid)
    if not detail:
        return 0, [], [f"pid {pid}：取不到作品信息"]

    uid = int(detail.get("userId") or 0)
    artist = (detail.get("userName") or "").strip() or "Unknown"
    work_dir = work_dir_for(root, uid, artist)

    files: list[str] = []
    errors: list[str] = []

    # 动图？
    illust_type = int(detail.get("illustType") or 0)
    if illust_type == 2:
        await _wait_if_paused(task)
        if task is not None and task.cancel_requested:
            return 0, files, errors
        meta = await client.ugoira_meta(pid)
        meta = meta or {}
        zip_url = (meta.get("src") if ugoira_src else meta.get("originalSrc"))
        zip_url = zip_url or meta.get("originalSrc")
        if not zip_url:
            return 0, [], [f"pid {pid}：拿不到动图地址"]
        ok, msg = await _download_ugoira(
            session, pid, zip_url, work_dir, proxy, blur_sigma=ugoira_blur, task=task
        )
        if ok:
            plain = work_dir / f"{pid}.gif"
            chosen = plain
            if ugoira_blur:
                blurred = work_dir / f"{pid}_b{float(ugoira_blur):g}.gif"
                if gif_ok(blurred):
                    chosen = blurred
            files.append(str(chosen))
            if on_file:
                on_file(chosen)
        else:
            errors.append(f"pid {pid}：{msg}")
        return (1 if ok else 0), files, errors

    # 普通插画：按 _p0.._pN 翻页
    urls = detail.get("urls") or {}
    original = urls.get("original")
    if not original:
        return 0, [], [f"pid {pid}：没有原图地址"]

    page_count = int(detail.get("pageCount") or 1)
    page_count = min(page_count, MAX_PAGES)

    size = size if size in pw.IMG_SIZE_OPTIONS else "original"
    for i in range(page_count):
        await _wait_if_paused(task)
        if task is not None and task.cancel_requested:
            break
        page_url = re.sub(r"_p\d+(\.\w+)$", f"_p{i}\\1", original)
        url = pw.resize_img_url(page_url, size)
        ext = url.rsplit(".", 1)[-1].lower() if "." in url.rsplit("/", 1)[-1] else "jpg"
        name = f"{pid}_p{i}_{size}.{ext}"
        dest = work_dir / name
        prog_cb = task.progress_cb(name) if task is not None else None
        try:
            ok, msg = await _fetch_file(
                session, url, dest, proxy, overwrite=overwrite, on_progress=prog_cb
            )
        finally:
            if task is not None:
                task.clear_cur_progress()
        if ok:
            files.append(str(dest))
            if on_file:
                on_file(dest)
        else:
            errors.append(f"{name}：{msg}")
        if task is not None and task.cancel_requested:
            break
        await asyncio.sleep(0.4)   # 轻微间隔，别把图床打爆

    return len(files), files, errors


def artist_dirname(name: str) -> str:
    """画师名 → 目录名。和 download_work 里用的是同一套清洗规则。"""
    clean = re.sub(r'[\\/:*?"<>|]', "_", (name or "").strip())[:80]
    return clean or "Unknown"


def work_dir_for(root: Path, uid: int, artist: str) -> Path:
    """下载目录：按 uid 分子目录，拿不到 uid 时用清洗过的画师名。

    缓存扫描和 download_work 都走这里，避免两边各写一套规则对不上。
    """
    try:
        uid = int(uid or 0)
    except (TypeError, ValueError):
        uid = 0
    if uid > 0:
        return root / str(uid)
    return root / artist_dirname(artist)


# 缓存套：{pid}_p{页}_{规格}.{ext}；_b{sigma}-{width}.jpg 是模糊副本，不算套内文件
SIZE_ORDER = ("original", "regular", "small", "thumb")
SIZE_RANK = {name: i for i, name in enumerate(SIZE_ORDER)}


def want_size(img_size: str, floor: str = "regular") -> str:
    """#图 定点要下的规格：不比 floor 更糊。

    img_size 是推送口径（thumb/small/regular/original），定点 #图 按 regular 起步，
    免得 240px 的缩略图发进群；想省流量时把 floor 调低即可。
    """
    size = img_size if img_size in SIZE_RANK else "regular"
    floor = floor if floor in SIZE_RANK else "regular"
    return size if SIZE_RANK[size] <= SIZE_RANK[floor] else floor
_CACHE_SET_RE = re.compile(r"^(\d+)_p(\d+)_(original|regular|small|thumb)(\.\w+)$")
_CACHE_ANY_RE = re.compile(
    r"^(\d+)_p(\d+)_(original|regular|small|thumb)(?:_b[\w.-]+)?\.\w+$"
)


def scan_cache(work_dir: Path, pid: int) -> dict[str, dict[int, Path]]:
    """扫一个作品目录，返回 {规格: {页码: 路径}}。一次 scandir，不逐页 glob。"""
    out: dict[str, dict[int, Path]] = {}
    try:
        with os.scandir(work_dir) as it:
            for entry in it:
                m = _CACHE_SET_RE.match(entry.name)
                if not m or int(m.group(1)) != int(pid):
                    continue
                out.setdefault(m.group(3), {})[int(m.group(2))] = Path(entry.path)
    except OSError:
        return out
    return out


def pick_cached_set(
    work_dir: Path, pid: int, pages: int, want_size: str
) -> tuple[str, list[Path]] | None:
    """挑最大的一套完整缓存。

    返回 (规格, 文件列表)；没有完整的套、或唯一齐的那套比 want_size 还糊，返回 None。
    """
    sets = scan_cache(work_dir, pid)
    want_rank = SIZE_RANK.get(want_size, 0)
    for size in SIZE_ORDER:
        got = sets.get(size) or {}
        if not got:
            continue
        files = [got.get(i) for i in range(pages)]
        if any(f is None for f in files):
            continue
        if SIZE_RANK[size] > want_rank:
            return None
        return size, [f for f in files if f is not None]
    return None


def prune_cache_sizes(work_dir: Path, pid: int, keep_size: str) -> int:
    """删掉同作品其它规格的文件与它们的 _b* 模糊副本。返回删了几个。"""
    removed = 0
    try:
        with os.scandir(work_dir) as it:
            names = [e.name for e in it if e.is_file()]
    except OSError:
        return 0
    for name in names:
        m = _CACHE_ANY_RE.match(name)
        if not m or int(m.group(1)) != int(pid):
            continue
        if m.group(3) == keep_size:
            continue
        try:
            (work_dir / name).unlink()
            removed += 1
        except OSError:
            pass
    return removed


def gif_ok(path: Path) -> bool:
    """动图能不能用：存在、不太小、PIL 能打开且有帧（半截文件不算）。"""
    try:
        if not path.is_file() or path.stat().st_size <= 1024:
            return False
        from PIL import Image

        with Image.open(path) as im:
            return int(getattr(im, "n_frames", 1) or 1) >= 1
    except Exception:  # noqa: BLE001
        return False


_GIF_LOCKS: dict[int, asyncio.Lock] = {}


def gif_lock(pid: int) -> asyncio.Lock:
    """同一个 pid 的命中判定/下载/清理串行，免得两个请求互删对方的文件。"""
    lock = _GIF_LOCKS.get(int(pid))
    if lock is None:
        lock = asyncio.Lock()
        _GIF_LOCKS[int(pid)] = lock
    return lock


async def fill_setu_cache(
    root: Path,
    pid: int,
    uid: int,
    artist: str,
    illust_type: int,
    pages: int,
    want: str,
    fetch: Callable[[str], Awaitable[tuple[list[str], list[str]]]],
) -> tuple[list[str], list[str], str]:
    """#图 定点取图：缓存命中就用，不命中再下，下齐了才清旧规格。

    返回 (文件, 错误, 来源)，来源 = gif / cache / download / fail。
    fetch(size) 负责真正下载，返回 (files, errs)；抽出来是为了能测「失败不删旧套」。
    """
    work_dir = work_dir_for(root, uid, artist)
    async with gif_lock(pid):
        if int(illust_type or 0) == 2:
            gif = work_dir / f"{pid}.gif"
            if gif_ok(gif):
                return [str(gif)], [], "gif"
            files, errs = await fetch(want)
            return files, errs, ("download" if files else "fail")

        hit = pick_cached_set(work_dir, pid, pages, want)
        if hit:
            return [str(p) for p in hit[1]], [], "cache"

        files, errs = await fetch(want)
        # 页齐了才清旧规格：下到一半就失败时，旧的还能继续用
        if files and len(files) >= pages:
            prune_cache_sizes(work_dir, pid, want)
        return files, errs, ("download" if files else "fail")


_PID_RE = re.compile(r"^(\d+)(?=[_.])")
# 这些是下载中间产物 / 压缩包，出现同名 pid 不代表作品已经下好
_SKIP_SUFFIX = (".part", ".zip")


def pids_already_downloaded(folder: Path) -> set[int]:
    """扫一遍画师目录，把「已经下过」的作品 id 捞出来。

    文件名形如 152872872_p0.png / 152872872.gif，取前面那段数字。
    比 pdl 那种 startswith(pid) 稳一点：123 不会误匹配 1234_p0.jpg。
    """
    found: set[int] = set()
    if not folder.is_dir():
        return found
    try:
        with os.scandir(folder) as it:
            for entry in it:
                try:
                    if not entry.is_file():
                        continue
                    # 残留的 .part / .zip 会让这个 pid 被永久判成「已下过」
                    if entry.name.lower().endswith(_SKIP_SUFFIX):
                        continue
                    if entry.stat().st_size < 512:
                        continue
                except OSError:
                    continue
                m = _PID_RE.match(entry.name)
                if m:
                    found.add(int(m.group(1)))
    except OSError:
        pass
    return found


# --------------------------------------------------------------------------
# 任务执行
# --------------------------------------------------------------------------
async def run_pid_task(task: Task, pid: int, cfg: dict[str, Any]) -> None:
    task.status = "paused" if task.paused else "running"
    task.total = 1
    root = Path(cfg.get("pathHome") or (BASE_DIR / "download"))
    proxy = net.proxy_for(cfg, "pixiv")

    try:
        await _wait_if_paused(task)
        if task.cancel_requested:
            task.status = "cancelled"
            task.message = "已取消下载"
            return
        async with pw.PixivClient(cfg) as client:
            async with aiohttp.ClientSession(
                timeout=aiohttp.ClientTimeout(total=300)
            ) as session:
                n, files, errors = await download_work(
                    client, session, pid, root, proxy,
                    on_file=task.add_file, size=getattr(task, "size", "original"),
                    task=task,
                )
                if files:
                    detail = await client.work_detail(pid, purpose="meta")
                    if detail:
                        await asyncio.to_thread(
                            lib.record_work, root, detail, files,
                            getattr(task, "size", "original"), pid)
        if task.cancel_requested:
            task.done = 1 if n else 0
            task.status = "cancelled"
            task.message = (
                f"已取消，已保留 {n} 个已下文件 → {root}" if n else "已取消下载"
            )
        elif n:
            task.done = 1
            task.status = "done"
            task.message = f"下载完成，{n} 个文件（{getattr(task, 'size', 'original')}）→ {root}"
        else:
            task.done = 1
            task.status = "error"
            task.message = "；".join(errors[:3]) or "下载失败"
    except Exception as e:  # noqa: BLE001
        task.status = "error"
        task.message = f"{type(e).__name__}: {e}"
    finally:
        task.paused = False
        task.clear_cur_progress()
        task.finished_at = time.time()


async def run_user_task(task: Task, uid: int, limit: int, cfg: dict[str, Any]) -> None:
    """按画师下载。limit<=0 表示全部。

    先看本地画师目录里已经有哪些作品，把它们从待下清单里剔掉：
    已有的不再请求详情、不再逐个文件 stat，省掉大部分时间和流量。
    """
    task.status = "paused" if task.paused else "running"
    root = Path(cfg.get("pathHome") or (BASE_DIR / "download"))
    proxy = net.proxy_for(cfg, "pixiv")

    try:
        await _wait_if_paused(task)
        if task.cancel_requested:
            task.status = "cancelled"
            task.message = "已取消下载"
            return
        async with pw.PixivClient(cfg) as client:
            all_pids = await client.user_all_pids(uid)
            if not all_pids:
                task.status = "error"
                task.message = f"画师 {uid} 没有取到作品（id 不对或画师不存在）"
                return

            pids = all_pids if limit <= 0 else all_pids[:limit]

            # ---- 本地已有就跳过（不需要画师名也能跳过；有了更准）----
            artist = await client.user_name(uid)
            dirs = [root / str(uid)]
            if artist:
                legacy = root / artist_dirname(artist)
                if legacy.is_dir() and legacy != root / str(uid):
                    dirs.append(legacy)   # 兼容窗口：旧名目录也算已下
            known: set[int] = set()
            for d in dirs:
                known |= await asyncio.to_thread(pids_already_downloaded, d)
            pending = [p for p in pids if p not in known]
            skipped = len(pids) - len(pending)
            task.skipped = skipped
            task.total = len(pending)

            head = f"共 {len(all_pids)} 个作品，本次范围 {len(pids)} 个"
            if skipped:
                head += f"，已有 {skipped} 个跳过"
            head += f"，待下 {len(pending)} 个"
            task.message = head
            print(f"[下载] {head}（画师 {artist or uid}）", flush=True)

            if task.cancel_requested:
                task.status = "cancelled"
                task.message = "已取消下载"
                return

            if not pending:
                task.status = "done"
                task.message = head + "；没有需要下载的"
                return

            errors: list[str] = []
            async with aiohttp.ClientSession(
                timeout=aiohttp.ClientTimeout(total=300)
            ) as session:
                for idx, pid in enumerate(pending, 1):
                    await _wait_if_paused(task)
                    if task.cancel_requested:
                        break
                    try:
                        n, files, errs = await download_work(
                            client, session, pid, root, proxy,
                            on_file=task.add_file, size=getattr(task, "size", "original"),
                            task=task,
                        )
                        errors.extend(errs)
                        if files:
                            detail = await client.work_detail(pid, purpose="meta")
                            if detail:
                                await asyncio.to_thread(
                                    lib.record_work, root, detail, files,
                                    getattr(task, "size", "original"), pid)
                    except Exception as e:  # noqa: BLE001
                        errors.append(f"pid {pid}: {type(e).__name__}")
                    task.done = idx
                    task.message = f"进度 {idx}/{len(pending)}（已有 {skipped} 个跳过）"
                    if task.cancel_requested:
                        break
                    await _wait_if_paused(task)
                    if task.cancel_requested:
                        break
                    await asyncio.sleep(0.8)
                    await _wait_if_paused(task)
                    if task.cancel_requested:
                        break

        if task.cancel_requested:
            task.status = "cancelled"
            task.message = (
                f"已取消，已保留 {len(task.files)} 个文件（完成 {task.done}/{task.total}）"
                + (f"（跳过已有 {task.skipped} 个）" if task.skipped else "")
            )
        else:
            task.status = "done" if task.files else "error"
            if task.files:
                task.message = (
                    f"下载完成，{len(task.files)} 个文件 → {root}"
                    + (f"（跳过已有 {task.skipped} 个）" if task.skipped else "")
                    + (f"（{len(errors)} 个失败）" if errors else "")
                )
            elif task.skipped and not errors:
                task.message = f"没有需要下载的（已有 {task.skipped} 个）"
            else:
                task.message = "；".join(errors[:3]) or "没有下到任何文件"
    except Exception as e:  # noqa: BLE001
        task.status = "error"
        task.message = f"{type(e).__name__}: {e}"
    finally:
        task.paused = False
        task.clear_cur_progress()
        task.finished_at = time.time()