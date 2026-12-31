# 缓存复用：work_dir / 尺寸挑选 / 清理 / gif 校验
# 用法：.venv\Scripts\python.exe tmp\test_cache_reuse.py
from __future__ import annotations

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


def touch(path: Path, size: int = 4096) -> Path:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_bytes(b"\x00" * size)
    return path


def main() -> int:
    with tempfile.TemporaryDirectory() as td:
        root = Path(td)

        # ---- work_dir_for ----
        check("uid 优先", dl.work_dir_for(root, 12345, "画师A") == root / "12345")
        check("无 uid 用清洗后的画师名",
              dl.work_dir_for(root, 0, 'a/b:c*?"<>|d') == root / "a_b_c______d",
              str(dl.work_dir_for(root, 0, 'a/b:c*?"<>|d')))
        check("无 uid 也没名字", dl.work_dir_for(root, 0, "") == root / "Unknown")

        # ---- want_size ----
        check("small 抬到 regular", dl.want_size("small") == "regular")
        check("thumb 抬到 regular", dl.want_size("thumb") == "regular")
        check("original 保持", dl.want_size("original") == "original")
        check("非法值回落 regular", dl.want_size("huge") == "regular")

        # ---- 命中：缓存 original，设置 regular ----
        d = root / "hit"
        for i in range(3):
            touch(d / f"777_p{i}_original.png")
        got = dl.pick_cached_set(d, 777, 3, "regular")
        check("大套优于设置 → 命中 original",
              bool(got) and got[0] == "original" and len(got[1]) == 3,
              str(got[0] if got else None))

        # ---- 缓存只有 regular，设置 original → 不命中（要重下）----
        d2 = root / "miss"
        for i in range(3):
            touch(d2 / f"888_p{i}_regular.jpg")
        check("只有更糊的一套 → 不命中",
              dl.pick_cached_set(d2, 888, 3, "original") is None)

        # ---- 缺页 → 不命中 ----
        d3 = root / "hole"
        touch(d3 / "999_p0_original.jpg")
        touch(d3 / "999_p2_original.jpg")
        check("缺一页 → 不命中",
              dl.pick_cached_set(d3, 999, 3, "regular") is None)

        # ---- 模糊副本不算套内文件 ----
        d4 = root / "blur"
        touch(d4 / "111_p0_original.jpg")
        touch(d4 / "111_p0_original_b5-1200.jpg")
        check("模糊副本不凑页数",
              dl.pick_cached_set(d4, 111, 1, "regular") is not None,
              "单页有原件应命中")
        d5 = root / "bluronly"
        touch(d5 / "222_p0_original_b5-1200.jpg")
        check("只有模糊副本 → 不命中",
              dl.pick_cached_set(d5, 222, 1, "regular") is None)

        # ---- 清理：保留目标规格，删别的规格连模糊副本，不动 gif ----
        d6 = root / "prune"
        touch(d6 / "333_p0_regular.jpg")
        touch(d6 / "333_p0_regular_b5-1200.jpg")
        touch(d6 / "333_p0_original.png")
        touch(d6 / "333_p0_original_b5-1200.jpg")
        touch(d6 / "333.gif")
        touch(d6 / "33345_p0_original.jpg")     # 别的 pid，不能误删
        gone = dl.prune_cache_sizes(d6, 333, "regular")
        left = sorted(p.name for p in d6.iterdir())
        check("删掉非目标规格 2 个", gone == 2, f"gone={gone}")
        check("目标规格与模糊副本保留",
              "333_p0_regular.jpg" in left and "333_p0_regular_b5-1200.jpg" in left)
        check("旧规格与它的模糊副本删掉",
              "333_p0_original.png" not in left
              and "333_p0_original_b5-1200.jpg" not in left)
        check("gif 与别的 pid 不动",
              "333.gif" in left and "33345_p0_original.jpg" in left)

        # ---- gif 校验 ----
        from PIL import Image

        gif = root / "g" / "444.gif"
        gif.parent.mkdir(parents=True, exist_ok=True)
        import random as _rnd

        frames = []
        for _ in range(3):
            im = Image.new("RGB", (64, 64))
            im.putdata([(_rnd.randint(0, 255), _rnd.randint(0, 255),
                         _rnd.randint(0, 255)) for _ in range(64 * 64)])
            frames.append(im)
        frames[0].save(gif, save_all=True, append_images=frames[1:], duration=100, loop=0)
        check("正常 gif 可用", dl.gif_ok(gif), f"{gif.stat().st_size}B")
        bad = root / "g" / "445.gif"
        bad.write_bytes(b"GIF89a" + b"\x00" * 4096)
        check("半截 gif 不可用", not dl.gif_ok(bad))
        check("不存在不可用", not dl.gif_ok(root / "g" / "nope.gif"))

    print()
    if FAILS:
        print(f"FAILED {len(FAILS)}: {FAILS}")
        return 1
    print("ALL OK")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())