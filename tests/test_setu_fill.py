# #图 定点取图：命中不下载 / 下不齐不删旧套 / 下齐才清旧规格 / gif 命中
# 用法：.venv\Scripts\python.exe tmp\test_setu_fill.py
from __future__ import annotations

import asyncio
import sys
import tempfile
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

import piext_download as dl  # noqa: E402

FAILS = []


def check(name: str, cond: bool, extra: str = "") -> None:
    print(("ok   " if cond else "FAIL ") + name + (f"  [{extra}]" if extra else ""))
    if not cond:
        FAILS.append(name)


def touch(path: Path, size: int = 2048) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_bytes(b"\x00" * size)


async def main() -> int:
    with tempfile.TemporaryDirectory() as td:
        root = Path(td)

        # ---- 1. 缓存命中：不下载 ----
        d = root / "100"
        for i in range(3):
            touch(d / f"555_p{i}_original.png")
        calls = []

        async def fetch_hit(size):
            calls.append(size)
            return [], []

        files, errs, how = await dl.fill_setu_cache(
            root, 555, 100, "A", 0, 3, "regular", fetch_hit)
        check("命中：来源 cache", how == "cache", how)
        check("命中：没有发起下载", calls == [], str(calls))
        check("命中：用 original 那一套", all("_original" in f for f in files))

        # ---- 2. 下不齐：旧套留着 ----
        d2 = root / "200"
        for i in range(3):
            touch(d2 / f"666_p{i}_regular.jpg")
            touch(d2 / f"666_p{i}_regular_b5-1200.jpg")

        async def fetch_partial(size):
            # 只下到第 0、1 页就断了
            touch(d2 / f"666_p0_{size}.png")
            touch(d2 / f"666_p1_{size}.png")
            return [str(d2 / f"666_p0_{size}.png"), str(d2 / f"666_p1_{size}.png")], ["p2 失败"]

        files, errs, how = await dl.fill_setu_cache(
            root, 666, 200, "B", 0, 3, "original", fetch_partial)
        left = sorted(p.name for p in d2.iterdir())
        check("下不齐：来源 download", how == "download", how)
        check("下不齐：旧 regular 套还在",
              all(f"666_p{i}_regular.jpg" in left for i in range(3)), str(left))
        check("下不齐：旧模糊副本还在",
              all(f"666_p{i}_regular_b5-1200.jpg" in left for i in range(3)))
        check("下不齐：错误带回来", errs == ["p2 失败"], str(errs))

        # ---- 3. 下齐了：旧规格被清 ----
        d3 = root / "300"
        for i in range(3):
            touch(d3 / f"777_p{i}_regular.jpg")

        async def fetch_full(size):
            paths = []
            for i in range(3):
                p = d3 / f"777_p{i}_{size}.png"
                touch(p)
                paths.append(str(p))
            return paths, []

        files, errs, how = await dl.fill_setu_cache(
            root, 777, 300, "C", 0, 3, "original", fetch_full)
        left = sorted(p.name for p in d3.iterdir())
        check("下齐：来源 download", how == "download", how)
        check("下齐：新 original 三页在",
              all(f"777_p{i}_original.png" in left for i in range(3)), str(left))
        check("下齐：旧 regular 被清",
              not any(name.endswith("_regular.jpg") for name in left), str(left))

        # ---- 4. 全失败：旧套不动 ----
        d4 = root / "400"
        for i in range(2):
            touch(d4 / f"888_p{i}_small.jpg")

        async def fetch_fail(size):
            return [], ["拿不到图"]

        files, errs, how = await dl.fill_setu_cache(
            root, 888, 400, "D", 0, 2, "original", fetch_fail)
        left = sorted(p.name for p in d4.iterdir())
        check("全失败：来源 fail", how == "fail", how)
        check("全失败：旧 small 套还在",
              left == ["888_p0_small.jpg", "888_p1_small.jpg"], str(left))

        # ---- 5. 同 pid 并发：只下一次，两个请求都拿到文件 ----
        d6 = root / "600"
        n_calls = []

        async def fetch_slow(size):
            n_calls.append(size)
            await asyncio.sleep(0.15)
            paths = []
            for i in range(2):
                p = d6 / f"1111_p{i}_{size}.png"
                touch(p)
                paths.append(str(p))
            return paths, []

        res = await asyncio.gather(
            dl.fill_setu_cache(root, 1111, 600, "F", 0, 2, "regular", fetch_slow),
            dl.fill_setu_cache(root, 1111, 600, "F", 0, 2, "regular", fetch_slow),
        )
        check("并发：只下载一次", len(n_calls) == 1,
              str([r[2] for r in res]))
        check("并发：两个请求都拿到文件", all(r[0] for r in res))

        # ---- 6. 100 页大图集：缓存齐了直接命中 ----
        d7 = root / "700"
        for i in range(100):
            touch(d7 / f"2222_p{i}_original.jpg")
        calls3 = []

        async def fetch_100(size):
            calls3.append(size)
            return [], []

        files, errs, how = await dl.fill_setu_cache(
            root, 2222, 700, "G", 0, 100, "regular", fetch_100)
        check("100 页：命中不下载", how == "cache" and calls3 == [], how)
        check("100 页：文件数对得上", len(files) == 100, str(len(files)))

        # ---- 7. 动图：有可用 gif 就不下载 ----
        from PIL import Image
        import random

        d5 = root / "500"
        d5.mkdir(parents=True, exist_ok=True)
        frames = []
        for _ in range(2):
            im = Image.new("RGB", (48, 48))
            im.putdata([(random.randint(0, 255), 0, 0) for _ in range(48 * 48)])
            frames.append(im)
        frames[0].save(d5 / "999.gif", save_all=True, append_images=frames[1:],
                       duration=100, loop=0)
        calls2 = []

        async def fetch_gif(size):
            calls2.append(size)
            return [], []

        files, errs, how = await dl.fill_setu_cache(
            root, 999, 500, "E", 2, 1, "regular", fetch_gif)
        check("gif 命中：来源 gif", how == "gif", how)
        check("gif 命中：没下载", calls2 == [], str(calls2))

    print()
    if FAILS:
        print(f"FAILED {len(FAILS)}: {FAILS}")
        return 1
    print("ALL OK")
    return 0


if __name__ == "__main__":
    raise SystemExit(asyncio.run(main()))