"""piext_render.py —— 把订阅列表画成一张图

为什么不用文字：订阅一多，一条 QQ 消息塞不下，而且手机上表格会错位。
渲染成图片发出去，长度可控、排版稳定。

字体用系统自带的微软雅黑，缺了回落到黑体/宋体。
"""

from __future__ import annotations

import io
import sqlite3
from pathlib import Path
from typing import Any

from PIL import Image, ImageDraw, ImageFont

# --------------------------------------------------------------------------
# 字体
# --------------------------------------------------------------------------
FONT_CANDIDATES = [
    (r"C:\Windows\Fonts\msyh.ttc", 0),
    (r"C:\Windows\Fonts\msyhbd.ttc", 0),
    (r"C:\Windows\Fonts\simhei.ttf", 0),
    (r"C:\Windows\Fonts\simsun.ttc", 0),
]
BOLD_CANDIDATES = [
    (r"C:\Windows\Fonts\msyhbd.ttc", 0),
    (r"C:\Windows\Fonts\msyh.ttc", 0),
    (r"C:\Windows\Fonts\simhei.ttf", 0),
]

# 配色：浅色底，深字，蓝色表头
COL_BG = (255, 255, 255)
COL_TITLE = (32, 34, 38)
COL_HEAD = (108, 117, 133)
COL_TEXT = (32, 34, 38)
COL_SUB = (140, 148, 160)
COL_LINE = (232, 235, 240)
COL_HEADBG = (246, 248, 251)
COL_ACCENT = (232, 93, 117)


def _load_font(candidates: list[tuple[str, int]], size: int) -> ImageFont.FreeTypeFont:
    for path, index in candidates:
        if Path(path).exists():
            try:
                return ImageFont.truetype(path, size, index=index)
            except OSError:
                continue
    # 兜底：Pillow 自带位图字体（中文会显示成方块，但至少不崩）
    return ImageFont.load_default()


# --------------------------------------------------------------------------
# 渲染
# --------------------------------------------------------------------------
def _text_w(draw: ImageDraw.ImageDraw, text: str, font: ImageFont.FreeTypeFont) -> int:
    box = draw.textbbox((0, 0), text, font=font)
    return box[2] - box[0]


def render_subs(
    *,
    target_label: str,
    users: list[dict[str, Any]],
    tags: list[dict[str, Any]],
    users_total: int | None = None,
    tags_total: int | None = None,
    page_no: int = 0,
    page_total: int = 0,
) -> bytes:
    """画订阅列表，返回 PNG 字节。

    users / tags 每项形如 {"id": 40, "code": "127118519", "name": "め."}。
    不截断：传进来多少就画多少，超长的靠调用方分页。
    users_total / tags_total 是这一块的总数（分页时本页只是一部分），
    page_no / page_total 用来在标题旁标「第 2/3 张」。
    """
    SCALE = 1
    PAD = 28 * SCALE
    ROW_H = 34 * SCALE
    GAP = 26 * SCALE

    f_title = _load_font(BOLD_CANDIDATES, 22 * SCALE)
    f_label = _load_font(BOLD_CANDIDATES, 15 * SCALE)
    f_head = _load_font(FONT_CANDIDATES, 12 * SCALE)
    f_body = _load_font(FONT_CANDIDATES, 14 * SCALE)
    f_small = _load_font(FONT_CANDIDATES, 11 * SCALE)

    u_total = len(users) if users_total is None else users_total
    t_total = len(tags) if tags_total is None else tags_total

    # ---- 先估一个足够大的画布，画完按实际内容裁剪 ----
    probe = ImageDraw.Draw(Image.new("RGB", (1, 1)))
    width = 460 * SCALE

    def col_widths(rows: list[dict[str, Any]], is_tag: bool) -> tuple[int, int, int]:
        w_id = _text_w(probe, "#8888", f_body)
        w_code = _text_w(probe, "8888888888", f_body)
        w_name = 0
        for r in rows:
            w_id = max(w_id, _text_w(probe, f"#{r['id']}", f_body))
            w_code = max(w_code, _text_w(probe, str(r["code"]), f_body))
            if not is_tag:
                w_name = max(w_name, _text_w(probe, str(r.get("name") or ""), f_body))
        if is_tag:
            w_name = _text_w(probe, "标签名会显示在这里", f_body) // 2
        return w_id, w_code, w_name

    u_id, u_code, u_name = col_widths(users, False)
    t_id, t_code, _ = col_widths(tags, True)

    content_w = max(
        u_id + u_code + u_name + 60 * SCALE,
        t_id + t_code + 220 * SCALE,
        _text_w(probe, f"pixiv 订阅 · {target_label}", f_title),
    )
    width = max(width, content_w + PAD * 2)

    head_h = 46 * SCALE
    section_h = 30 * SCALE
    footer_h = 26 * SCALE

    est = (head_h + footer_h + PAD * 3
           + 2 * (section_h + ROW_H + GAP)
           + (len(users) + len(tags)) * ROW_H
           + 2 * ROW_H)
    height = max(est, 300 * SCALE)

    img = Image.new("RGB", (width, height), COL_BG)
    d = ImageDraw.Draw(img)

    # ---- 标题 ----
    y = PAD
    d.text((PAD, y), "pixiv 订阅", font=f_title, fill=COL_TITLE)
    title_w = _text_w(d, "pixiv 订阅", f_title)
    d.text((PAD + title_w + 10 * SCALE, y + 6 * SCALE),
           target_label, font=f_small, fill=COL_SUB)
    # 分页时右上角标页码，免得以为只有这么多
    if page_total > 1:
        tag_txt = f"第 {page_no}/{page_total} 张"
        d.text((width - PAD - _text_w(d, tag_txt, f_small), y + 6 * SCALE),
               tag_txt, font=f_small, fill=COL_ACCENT)
    y += head_h
    d.line([(PAD, y - 8 * SCALE), (width - PAD, y - 8 * SCALE)],
           fill=COL_LINE, width=1)

    def draw_section(
        rows: list[dict[str, Any]], label: str, is_tag: bool, y0: int, total: int
    ) -> int:
        if not rows:
            return y0
        # 小标题写总数（分页时本页只是其中一段）
        d.text((PAD, y0), f"{label}  {total}", font=f_label, fill=COL_ACCENT)

        hy = y0 + section_h - 4 * SCALE
        d.rectangle([(PAD, hy), (width - PAD, hy + ROW_H)], fill=COL_HEADBG)
        x = PAD + 12 * SCALE
        d.text((x, hy + 9 * SCALE), "Id", font=f_head, fill=COL_HEAD)
        x += max(u_id, t_id) + 28 * SCALE
        d.text((x, hy + 9 * SCALE),
               "标签名" if is_tag else "画师编号", font=f_head, fill=COL_HEAD)
        if not is_tag:
            x += max(u_code, t_code) + 28 * SCALE
            d.text((x, hy + 9 * SCALE), "画师名", font=f_head, fill=COL_HEAD)

        ry = hy + ROW_H
        for r in rows:
            x = PAD + 12 * SCALE
            d.text((x, ry + 8 * SCALE), f"#{r['id']}", font=f_body, fill=COL_SUB)
            x += max(u_id, t_id) + 28 * SCALE
            d.text((x, ry + 8 * SCALE), str(r["code"]), font=f_body, fill=COL_TEXT)
            if not is_tag:
                x += max(u_code, t_code) + 28 * SCALE
                name = str(r.get("name") or "(未知画师)")
                d.text((x, ry + 8 * SCALE), name, font=f_body, fill=COL_TEXT)
            ry += ROW_H
            d.line([(PAD, ry), (width - PAD, ry)], fill=COL_LINE, width=1)
        return ry + GAP

    y = draw_section(users, "画师", False, y, u_total)
    y = draw_section(tags, "标签", True, y, t_total)

    if not users and not tags:
        d.text((PAD, y + 10 * SCALE), "（还没有任何订阅）",
               font=f_body, fill=COL_SUB)
        y += ROW_H

    # ---- 页脚 ----
    y += 6 * SCALE
    d.text((PAD, y), "用 #订阅列表 随时查看 · 用 #移除订阅 ID 取消",
           font=f_small, fill=COL_SUB)
    final_h = y + 12 * SCALE + PAD
    final_h = min(final_h, height)
    img = img.crop((0, 0, width, final_h))

    buf = io.BytesIO()
    img.save(buf, format="PNG", optimize=True)
    return buf.getvalue()


def render_subs_pages(
    *,
    target_label: str,
    users: list[dict[str, Any]],
    tags: list[dict[str, Any]],
    page_rows: int = 500,
) -> list[bytes]:
    """按行数切成多张图。

    画师和标签当成一条连续的列表：前 len(users) 行是画师，后面是标签。
    一页跨了边界就两块都画，各自带自己的小标题和表头。
    """
    total = len(users) + len(tags)
    if total == 0:
        return [render_subs(target_label=target_label, users=[], tags=[])]

    size = max(1, int(page_rows))
    n_pages = (total + size - 1) // size
    out: list[bytes] = []

    for page in range(n_pages):
        start = page * size
        end = min(start + size, total)

        u_slice = users[start:min(end, len(users))] if start < len(users) else []
        t_from = max(0, start - len(users))
        t_to = max(0, end - len(users))
        t_slice = tags[t_from:t_to] if t_to > t_from else []

        out.append(render_subs(
            target_label=target_label,
            users=u_slice, tags=t_slice,
            users_total=len(users), tags_total=len(tags),
            page_no=page + 1, page_total=n_pages,
        ))
    return out


def render_subs_from_db(
    target_id: int, target_label: str, output: Path, page_rows: int = 500
) -> list[Path]:
    """从数据库读订阅并画图，写到 output（多张时按 _p1/_p2 命名）。"""
    conn = sqlite3.connect(str(DB_PATH), timeout=30)
    conn.row_factory = sqlite3.Row
    try:
        rows = conn.execute(
            "SELECT id, kind, code, name, enabled FROM sub "
            "WHERE target_id=? ORDER BY kind DESC, id",
            (target_id,),
        ).fetchall()
    finally:
        conn.close()

    users = [
        {"id": r["id"], "code": r["code"], "name": r["name"]}
        for r in rows if r["kind"] == "user"
    ]
    tags = [
        {"id": r["id"], "code": r["code"], "name": r["name"]}
        for r in rows if r["kind"] == "tag"
    ]

    pages = render_subs_pages(
        target_label=target_label, users=users, tags=tags, page_rows=page_rows
    )
    output.parent.mkdir(parents=True, exist_ok=True)
    paths: list[Path] = []
    for i, png in enumerate(pages, 1):
        # 单张沿用老文件名，多张才加 _pN，方便清理旧的
        dst = output if len(pages) == 1 else output.with_name(
            f"{output.stem}_p{i}{output.suffix}")
        dst.write_bytes(png)
        paths.append(dst)
    return paths


# 延迟导入避免循环依赖（pixiv_watch 不依赖本模块）
from pixiv_watch import DB_PATH  # noqa: E402