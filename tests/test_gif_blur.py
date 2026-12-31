# 动图模糊：帧数不丢、明显更糊（不是静图）
# 用法：.venv\Scripts\python.exe tmp\test_gif_blur.py
from __future__ import annotations

import statistics
import sys
import tempfile
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

import piext_sender as snd  # noqa: E402
from PIL import Image, ImageChops  # noqa: E402

FAILS = []


def check(name: str, cond: bool, extra: str = "") -> None:
    print(("ok   " if cond else "FAIL ") + name + (f"  [{extra}]" if extra else ""))
    if not cond:
        FAILS.append(name)


def sharpness(path: Path) -> float:
    """相邻像素差的平均值：越糊越小。"""
    vals = []
    with Image.open(path) as im:
        for i in range(int(getattr(im, "n_frames", 1) or 1)):
            im.seek(i)
            g = im.convert("L")
            diff = ImageChops.difference(g, ImageChops.offset(g, 1, 0))
            vals.append(statistics.mean(diff.getdata()))
    return statistics.mean(vals)


def frames_of(path: Path) -> int:
    with Image.open(path) as im:
        return int(getattr(im, "n_frames", 1) or 1)


def main() -> int:
    with tempfile.TemporaryDirectory() as td:
        root = Path(td)
        src = root / "123.gif"
        # 棋盘格，糊了以后相邻像素差会明显下降
        frames = []
        for k in range(4):
            im = Image.new("RGB", (120, 120), (255, 255, 255))
            px = im.load()
            for y in range(120):
                for x in range(120):
                    if (x // 4 + y // 4 + k) % 2 == 0:
                        px[x, y] = (0, 0, 0)
            frames.append(im)
        frames[0].save(src, save_all=True, append_images=frames[1:],
                       duration=100, loop=0)

        out = snd.blur_gif(src, 10)
        check("生成了模糊 gif", out is not None and out.exists(), str(out))
        if out:
            check("产物文件名带 sigma", out.name == "123_b10.gif", out.name)
            check("帧数不变", frames_of(out) == frames_of(src),
                  f"{frames_of(out)} vs {frames_of(src)}")
            s1, s2 = sharpness(src), sharpness(out)
            check("帧确实糊了（相邻像素差下降 >50%）", s2 < s1 * 0.5,
                  f"sharp {s1:.1f} -> {s2:.1f}")
            again = snd.blur_gif(src, 10)
            check("同参数复用已有产物", again == out)
            other = snd.blur_gif(src, 20)
            check("换 sigma 生成新文件",
                  other is not None and other.name == "123_b20.gif",
                  str(other and other.name))

        # 静图不该走 gif 分支
        jpg = root / "x.jpg"
        Image.new("RGB", (10, 10)).save(jpg)
        check("非 gif 返回 None", snd.blur_gif(jpg, 10) is None)

    print()
    if FAILS:
        print(f"FAILED {len(FAILS)}: {FAILS}")
        return 1
    print("ALL OK")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())