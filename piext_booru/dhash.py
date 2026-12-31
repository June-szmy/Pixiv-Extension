"""纯 Pillow 实现的 64-bit dHash（9×8 灰度 LANCZOS 横向差分）与汉明距离。"""
from __future__ import annotations

from pathlib import Path
from typing import Any

from PIL import Image

DHASH_MAX_DISTANCE = 10

_LANCZOS = getattr(Image, "Resampling", Image).LANCZOS


def _normalize_dhash(value: Any) -> str:
    s = str(value or "").strip().lower()
    if len(s) != 16:
        return ""
    try:
        int(s, 16)
    except ValueError:
        return ""
    return s


def compute_file_dhash(path: Path | str) -> str:
    """计算图片文件的 64-bit dHash（16 位小写十六进制）；文件不存在或无法读取返回空串。"""
    p = Path(path)
    if not p.is_file():
        return ""
    try:
        with Image.open(p) as im:
            if im.mode in ("RGBA", "LA") or (im.mode == "P" and "transparency" in im.info):
                rgba = im.convert("RGBA")
                bg = Image.new("RGBA", rgba.size, (255, 255, 255, 255))
                gray = Image.alpha_composite(bg, rgba).convert("L").resize((9, 8), _LANCZOS)
            else:
                gray = im.convert("L").resize((9, 8), _LANCZOS)
            pixels = gray.tobytes()
    except Exception:  # noqa: BLE001
        return ""
    if len(pixels) < 72:
        return ""
    bits = 0
    for row in range(8):
        base = row * 9
        for col in range(8):
            bits = (bits << 1) | (1 if pixels[base + col] > pixels[base + col + 1] else 0)
    return f"{bits:016x}"


def hamming_dhash(a: Any, b: Any) -> int | None:
    """两个 64-bit dHash 的汉明距离；任一无效返回 None。"""
    sa = _normalize_dhash(a)
    sb = _normalize_dhash(b)
    if not sa or not sb:
        return None
    return bin(int(sa, 16) ^ int(sb, 16)).count("1")
