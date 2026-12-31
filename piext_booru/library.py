# -*- coding: utf-8 -*-
"""独立外站（Booru）离线图库与检索缓存数据层（与 Pixiv library_work 完全隔离）。"""
from __future__ import annotations

import hashlib
import json
import sqlite3
import time
from pathlib import Path
from typing import Any, Iterable

from PIL import Image

from .base import ExternalPost, normalize_rating
from .recovery import AI_GENERATED_TAGS, GORE_TAGS

_TAG_CATEGORY_ORDER: tuple[str, ...] = (
    "artist",
    "copyright",
    "character",
    "general",
    "meta",
)


def booru_root(cfg: dict[str, Any] | None, base_dir: Path | str | None = None) -> Path:
    """返回外站离线图库根目录：优先 cfg['booru']['path_home']，否则 pathHome/_booru。"""
    if isinstance(cfg, dict):
        bcfg = cfg.get("booru")
        if isinstance(bcfg, dict):
            custom = str(bcfg.get("path_home") or "").strip()
            if custom:
                return Path(custom)
        path_home = str(cfg.get("pathHome") or "").strip()
        if path_home:
            return Path(path_home) / "_booru"
    fallback_base = Path(base_dir) if base_dir is not None else Path.cwd()
    return fallback_base / "_booru"


def _rel_safe(root: Path, p: Path) -> str:
    try:
        return p.relative_to(root).as_posix()
    except ValueError:
        try:
            return p.resolve().relative_to(root.resolve()).as_posix()
        except (ValueError, OSError):
            return p.as_posix()


def _file_md5(path: Path) -> str:
    h = hashlib.md5()
    with open(path, "rb") as fp:
        for chunk in iter(lambda: fp.read(65536), b""):
            h.update(chunk)
    return h.hexdigest().lower()


def _coerce_post_fields(post: ExternalPost | dict[str, Any]) -> dict[str, Any]:
    if isinstance(post, ExternalPost):
        return {
            "site": (post.site or "").strip().lower(),
            "post_id": str(post.post_id or "").strip(),
            "post_url": str(post.post_url or "").strip(),
            "source_url": str(post.source_url or "").strip(),
            "pixiv_id": int(post.pixiv_id) if post.pixiv_id else None,
            "md5": str(post.md5 or "").strip().lower(),
            "rating": normalize_rating(post.rating) or "g",
            "score": int(post.score or 0),
            "fav_count": int(post.fav_count or 0),
            "width": int(post.width or 0),
            "height": int(post.height or 0),
            "artist_names": list(post.artist_names or []),
            "tags_by_group": {k: list(v) for k, v in (post.tags_by_group or {}).items()},
            "file_url": str(post.file_url or "").strip(),
            "sample_url": str(post.sample_url or "").strip(),
            "preview_url": str(post.preview_url or "").strip(),
            "raw": dict(post.raw or {}),
        }
    d = dict(post or {})
    tags_by_group = d.get("tags_by_group")
    if not isinstance(tags_by_group, dict):
        raw_tags = d.get("tags")
        if isinstance(raw_tags, list):
            tags_by_group = {"general": [str(t).strip() for t in raw_tags if str(t).strip()]}
        else:
            tags_by_group = {}
    artist_names = d.get("artist_names")
    if isinstance(artist_names, list):
        artists = [str(a).strip() for a in artist_names if str(a).strip()]
    else:
        a_str = str(d.get("artist") or "").strip()
        artists = [x.strip() for x in a_str.split(",") if x.strip()] if a_str else []
    pixiv_raw = d.get("pixiv_id")
    pixiv_id = int(pixiv_raw) if pixiv_raw not in (None, "", 0) else None
    return {
        "site": str(d.get("site") or "").strip().lower(),
        "post_id": str(d.get("post_id") or "").strip(),
        "post_url": str(d.get("post_url") or "").strip(),
        "source_url": str(d.get("source_url") or "").strip(),
        "pixiv_id": pixiv_id,
        "md5": str(d.get("md5") or "").strip().lower(),
        "rating": normalize_rating(str(d.get("rating") or "")) or "g",
        "score": int(d.get("score") or 0),
        "fav_count": int(d.get("fav_count") or 0),
        "width": int(d.get("width") or 0),
        "height": int(d.get("height") or 0),
        "artist_names": artists,
        "tags_by_group": {k: [str(t).strip() for t in (v or []) if str(t).strip()] for k, v in tags_by_group.items()},
        "file_url": str(d.get("file_url") or "").strip(),
        "sample_url": str(d.get("sample_url") or "").strip(),
        "preview_url": str(d.get("preview_url") or "").strip(),
        "raw": dict(d.get("raw") or d.get("raw_meta") or {}),
    }


def _flatten_categorized_tags(tags_by_group: dict[str, list[str]]) -> list[tuple[str, str]]:
    tag_to_cat: dict[str, str] = {}
    order: list[str] = []
    for cat in _TAG_CATEGORY_ORDER:
        for t in tags_by_group.get(cat, []):
            clean = str(t or "").strip()
            if not clean:
                continue
            if clean not in tag_to_cat:
                tag_to_cat[clean] = cat
                order.append(clean)
            elif tag_to_cat[clean] == "general" and cat != "general":
                tag_to_cat[clean] = cat
    for cat, tags in tags_by_group.items():
        if cat in _TAG_CATEGORY_ORDER:
            continue
        for t in tags or []:
            clean = str(t or "").strip()
            if clean and clean not in tag_to_cat:
                tag_to_cat[clean] = str(cat or "general")
                order.append(clean)
    return [(t, tag_to_cat[t]) for t in order]


def cache_posts(conn: sqlite3.Connection, posts: Iterable[ExternalPost | dict[str, Any]]) -> int:
    """将外站检索结果批量写入 booru_post_cache。"""
    now_ts = int(time.time())
    rows: list[tuple[Any, ...]] = []
    for post in posts or ():
        f = _coerce_post_fields(post)
        if not f["site"] or not f["post_id"]:
            continue
        artist_str = ", ".join(f["artist_names"]) if f["artist_names"] else ", ".join(f["tags_by_group"].get("artist", []))
        rows.append(
            (
                f["site"],
                f["post_id"],
                f["pixiv_id"],
                f["md5"],
                f["rating"],
                f["score"],
                f["fav_count"],
                f["width"],
                f["height"],
                artist_str,
                json.dumps(f["tags_by_group"], ensure_ascii=False),
                f["file_url"],
                f["sample_url"],
                f["preview_url"],
                f["source_url"],
                f["post_url"],
                json.dumps(f["raw"], ensure_ascii=False),
                now_ts,
            )
        )
    if not rows:
        return 0
    conn.executemany(
        "INSERT OR REPLACE INTO booru_post_cache("
        "site, post_id, pixiv_id, md5, rating, score, fav_count, width, height, "
        "artist, tags_json, file_url, sample_url, preview_url, source_url, post_url, raw_json, fetched_at"
        ") VALUES(?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)",
        rows,
    )
    conn.commit()
    return len(rows)


def get_cached_post(conn: sqlite3.Connection, site: str, post_id: str | int) -> dict[str, Any] | None:
    """按 (site, post_id) 读取 booru_post_cache 缓存记录。"""
    row = conn.execute(
        "SELECT * FROM booru_post_cache WHERE site = ? AND post_id = ?",
        ((site or "").strip().lower(), str(post_id or "").strip()),
    ).fetchone()
    if row is None:
        return None
    d = dict(row)
    try:
        d["tags_by_group"] = json.loads(d.get("tags_json") or "{}")
    except ValueError:
        d["tags_by_group"] = {}
    try:
        d["raw"] = json.loads(d.get("raw_json") or "{}")
    except ValueError:
        d["raw"] = {}
    return d


def prune_post_cache(
    conn: sqlite3.Connection,
    max_age_sec: int = 86400 * 7,
    max_rows: int = 20000,
) -> int:
    """清理过期或超出上限的 booru_post_cache 缓存行，返回删除条数。"""
    deleted = 0
    if max_age_sec >= 0:
        cutoff = int(time.time()) - int(max_age_sec)
        cur = conn.execute("DELETE FROM booru_post_cache WHERE fetched_at < ?", (cutoff,))
        deleted += max(0, cur.rowcount)
    if max_rows >= 0:
        total = int(conn.execute("SELECT COUNT(*) FROM booru_post_cache").fetchone()[0])
        overflow = total - int(max_rows)
        if overflow > 0:
            cur = conn.execute(
                "DELETE FROM booru_post_cache WHERE rowid IN ("
                "SELECT rowid FROM booru_post_cache ORDER BY fetched_at ASC, rowid ASC LIMIT ?"
                ")",
                (overflow,),
            )
            deleted += max(0, cur.rowcount)
    if deleted > 0:
        conn.commit()
    return deleted


def _compute_single_xrestrict(rating: str, tags_lower: set[str], *, q_as_r18: bool) -> int:
    r = (rating or "g").strip().lower()
    if r == "e":
        return 2 if (tags_lower & GORE_TAGS) else 1
    if r == "q":
        return 1 if q_as_r18 else 0
    return 0


def _compute_single_ai_type(tags_lower: set[str]) -> int:
    return 2 if (tags_lower & AI_GENERATED_TAGS) else 0


def _row_to_work_dict(row: sqlite3.Row) -> dict[str, Any]:
    d = dict(row)
    try:
        d["tags"] = json.loads(d.get("tags") or "[]")
    except ValueError:
        d["tags"] = []
    try:
        d["raw_meta"] = json.loads(d.get("raw_meta") or "{}")
    except ValueError:
        d["raw_meta"] = {}
    return d


def save_booru_work(
    conn: sqlite3.Connection,
    root: Path | str,
    post: ExternalPost | dict[str, Any],
    file_path: Path | str,
    *,
    q_as_r18: bool = True,
) -> dict[str, Any]:
    """校验下载图片并入库/更新 booru_work + booru_tag，返回完整记录。"""
    f = _coerce_post_fields(post)
    if not f["site"] or not f["post_id"]:
        raise ValueError("post requires non-empty site and post_id")

    fp = Path(file_path)
    if not fp.is_file():
        raise FileNotFoundError(f"booru work file not found: {fp}")

    # 严格 Pillow 真图校验与尺寸读取
    with Image.open(fp) as im:
        im.verify()
    with Image.open(fp) as im:
        img_w, img_h = im.size

    file_bytes = int(fp.stat().st_size)
    file_md5 = _file_md5(fp)
    width = int(img_w or f["width"] or 0)
    height = int(img_h or f["height"] or 0)

    cat_tags = _flatten_categorized_tags(f["tags_by_group"])
    flat_tags = [t for t, _ in cat_tags]
    tags_lower = {t.lower() for t in flat_tags}

    xrestrict = _compute_single_xrestrict(f["rating"], tags_lower, q_as_r18=q_as_r18)
    ai_type = _compute_single_ai_type(tags_lower)

    artist_str = ", ".join(f["artist_names"]) if f["artist_names"] else ", ".join(f["tags_by_group"].get("artist", []))
    rel_file = _rel_safe(Path(root), fp)
    now_ts = int(time.time())

    raw_meta = {
        "tags_by_group": f["tags_by_group"],
        "artist_names": f["artist_names"],
        "fav_count": f["fav_count"],
        "file_url": f["file_url"],
        "sample_url": f["sample_url"],
        "preview_url": f["preview_url"],
        "post_md5": f["md5"],
        "raw": f["raw"],
    }

    conn.execute(
        "INSERT INTO booru_work("
        "site, post_id, post_url, source_url, pixiv_id, md5, rating, xrestrict, ai_type, "
        "artist, score, width, height, file, bytes, missing, tags, raw_meta, downloaded_at"
        ") VALUES(?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, 0, ?, ?, ?) "
        "ON CONFLICT(site, post_id) DO UPDATE SET "
        "post_url=excluded.post_url, source_url=excluded.source_url, pixiv_id=excluded.pixiv_id, "
        "md5=excluded.md5, rating=excluded.rating, xrestrict=excluded.xrestrict, ai_type=excluded.ai_type, "
        "artist=excluded.artist, score=excluded.score, width=excluded.width, height=excluded.height, "
        "file=excluded.file, bytes=excluded.bytes, missing=0, tags=excluded.tags, "
        "raw_meta=excluded.raw_meta, downloaded_at=excluded.downloaded_at",
        (
            f["site"],
            f["post_id"],
            f["post_url"],
            f["source_url"],
            f["pixiv_id"],
            file_md5,
            f["rating"],
            xrestrict,
            ai_type,
            artist_str,
            f["score"],
            width,
            height,
            rel_file,
            file_bytes,
            json.dumps(flat_tags, ensure_ascii=False),
            json.dumps(raw_meta, ensure_ascii=False),
            now_ts,
        ),
    )

    id_row = conn.execute(
        "SELECT id FROM booru_work WHERE site = ? AND post_id = ?",
        (f["site"], f["post_id"]),
    ).fetchone()
    work_id = int(id_row["id"])

    conn.execute("DELETE FROM booru_tag WHERE work_id = ?", (work_id,))
    if cat_tags:
        conn.executemany(
            "INSERT OR REPLACE INTO booru_tag(work_id, tag, category) VALUES(?, ?, ?)",
            [(work_id, t, cat) for t, cat in cat_tags],
        )
    conn.commit()
    result = get_booru_work(conn, work_id)
    assert result is not None
    return result


def get_booru_work(conn: sqlite3.Connection, work_id: int) -> dict[str, Any] | None:
    """按自增 ID 读取单条外站离线作品（附带 tag_details 与 raw_meta）。"""
    row = conn.execute("SELECT * FROM booru_work WHERE id = ?", (int(work_id),)).fetchone()
    if row is None:
        return None
    d = _row_to_work_dict(row)
    tag_rows = conn.execute(
        "SELECT tag, category FROM booru_tag WHERE work_id = ? ORDER BY category ASC, tag ASC",
        (int(work_id),),
    ).fetchall()
    d["tag_details"] = [{"tag": str(r["tag"]), "category": str(r["category"])} for r in tag_rows]
    return d


def get_booru_work_by_site_post(
    conn: sqlite3.Connection,
    site: str,
    post_id: str | int,
) -> dict[str, Any] | None:
    """按 (site, post_id) 读取外站离线作品。"""
    row = conn.execute(
        "SELECT id FROM booru_work WHERE site = ? AND post_id = ?",
        ((site or "").strip().lower(), str(post_id or "").strip()),
    ).fetchone()
    if row is None:
        return None
    return get_booru_work(conn, int(row["id"]))


def list_booru_works(
    conn: sqlite3.Connection,
    *,
    site: str = "",
    tag: str = "",
    rating: str = "",
    q: str = "",
    sort: str = "newest",
    page: int = 1,
    per_page: int = 60,
) -> dict[str, Any]:
    """分页检索外站离线图库，返回 {total, page, per_page, items}。"""
    where: list[str] = []
    params: list[Any] = []

    site_clean = (site or "").strip().lower()
    if site_clean:
        where.append("w.site = ?")
        params.append(site_clean)

    tag_clean = (tag or "").strip().lower()
    if tag_clean:
        where.append(
            "EXISTS (SELECT 1 FROM booru_tag bt WHERE bt.work_id = w.id AND LOWER(bt.tag) = ?)"
        )
        params.append(tag_clean)

    rating_clean = (rating or "").strip().lower()
    if rating_clean:
        where.append("w.rating = ?")
        params.append(rating_clean)

    q_clean = (q or "").strip()
    if q_clean:
        like_pat = f"%{q_clean}%"
        where.append(
            "(w.artist LIKE ? OR w.post_id LIKE ? OR w.tags LIKE ? OR w.source_url LIKE ? "
            "OR EXISTS (SELECT 1 FROM booru_tag bt WHERE bt.work_id = w.id AND bt.tag LIKE ?))"
        )
        params.extend([like_pat, like_pat, like_pat, like_pat, like_pat])

    where_sql = f"WHERE {' AND '.join(where)}" if where else ""

    sort_key = (sort or "newest").strip().lower()
    order_map = {
        "newest": "w.downloaded_at DESC, w.id DESC",
        "oldest": "w.downloaded_at ASC, w.id ASC",
        "score": "w.score DESC, w.id DESC",
        "bytes": "w.bytes DESC, w.id DESC",
        "size": "w.bytes DESC, w.id DESC",
    }
    order_sql = order_map.get(sort_key, order_map["newest"])

    page_num = max(1, int(page or 1))
    per_num = max(1, min(int(per_page or 60), 200))
    offset = (page_num - 1) * per_num

    total = int(conn.execute(f"SELECT COUNT(*) FROM booru_work w {where_sql}", params).fetchone()[0])
    rows = conn.execute(
        f"SELECT w.* FROM booru_work w {where_sql} ORDER BY {order_sql} LIMIT ? OFFSET ?",
        [*params, per_num, offset],
    ).fetchall()
    items = [_row_to_work_dict(r) for r in rows]
    return {
        "total": total,
        "page": page_num,
        "per_page": per_num,
        "items": items,
    }


def delete_booru_work(
    conn: sqlite3.Connection,
    root: Path | str,
    work_id: int,
    *,
    delete_file: bool = False,
) -> bool:
    """删除外站离线作品记录（可选删除本地文件，带严格路径逃逸防护）。"""
    row = conn.execute("SELECT id, file FROM booru_work WHERE id = ?", (int(work_id),)).fetchone()
    if row is None:
        return False

    if delete_file:
        rel = str(row["file"] or "").strip()
        if rel:
            root_res = Path(root).resolve()
            raw_p = Path(rel)
            target = raw_p.resolve() if raw_p.is_absolute() else (root_res / raw_p).resolve()
            try:
                target.relative_to(root_res)
                is_inside = target != root_res
            except ValueError:
                is_inside = False
            if is_inside and target.is_file():
                target.unlink(missing_ok=True)

    conn.execute("DELETE FROM booru_tag WHERE work_id = ?", (int(work_id),))
    conn.execute("DELETE FROM booru_work WHERE id = ?", (int(work_id),))
    conn.commit()
    return True


def booru_library_stats(conn: sqlite3.Connection) -> dict[str, Any]:
    """返回外站离线图库整体统计信息。"""
    row = conn.execute(
        "SELECT COUNT(*) AS total, COALESCE(SUM(bytes), 0) AS total_bytes, "
        "COALESCE(SUM(CASE WHEN missing != 0 THEN 1 ELSE 0 END), 0) AS missing_count "
        "FROM booru_work"
    ).fetchone()
    by_site = {
        str(r["site"]): int(r["cnt"])
        for r in conn.execute("SELECT site, COUNT(*) AS cnt FROM booru_work GROUP BY site ORDER BY cnt DESC")
    }
    by_rating = {
        str(r["rating"]): int(r["cnt"])
        for r in conn.execute("SELECT rating, COUNT(*) AS cnt FROM booru_work GROUP BY rating ORDER BY cnt DESC")
    }
    return {
        "total": int(row["total"] or 0),
        "total_bytes": int(row["total_bytes"] or 0),
        "missing": int(row["missing_count"] or 0),
        "by_site": by_site,
        "by_rating": by_rating,
    }


def booru_top_tags(
    conn: sqlite3.Connection,
    *,
    site: str = "",
    limit: int = 80,
) -> list[dict[str, Any]]:
    """统计外站离线图库高频标签（可按站点筛选）。"""
    cap = max(1, min(int(limit or 80), 500))
    site_clean = (site or "").strip().lower()
    if site_clean:
        rows = conn.execute(
            "SELECT bt.tag, bt.category, COUNT(*) AS cnt "
            "FROM booru_tag bt JOIN booru_work w ON w.id = bt.work_id "
            "WHERE w.site = ? "
            "GROUP BY bt.tag, bt.category "
            "ORDER BY cnt DESC, bt.tag ASC LIMIT ?",
            (site_clean, cap),
        ).fetchall()
    else:
        rows = conn.execute(
            "SELECT tag, category, COUNT(*) AS cnt "
            "FROM booru_tag "
            "GROUP BY tag, category "
            "ORDER BY cnt DESC, tag ASC LIMIT ?",
            (cap,),
        ).fetchall()
    return [
        {"tag": str(r["tag"]), "category": str(r["category"]), "count": int(r["cnt"])}
        for r in rows
    ]


def scan_booru_missing(conn: sqlite3.Connection, root: Path | str) -> dict[str, int]:
    """扫描 booru_work 本地文件是否存在并同步 missing 标记。"""
    root_path = Path(root)
    rows = conn.execute("SELECT id, file, missing FROM booru_work").fetchall()
    checked = 0
    missing_total = 0
    marked_missing = 0
    restored = 0
    updates: list[tuple[int, int]] = []

    for r in rows:
        checked += 1
        rel = str(r["file"] or "").strip()
        if not rel:
            exists = False
        else:
            p = Path(rel)
            target = p if p.is_absolute() else (root_path / p)
            exists = target.is_file()
        new_missing = 0 if exists else 1
        if new_missing:
            missing_total += 1
        old_missing = int(r["missing"] or 0)
        if new_missing != old_missing:
            updates.append((new_missing, int(r["id"])))
            if new_missing == 1:
                marked_missing += 1
            else:
                restored += 1

    if updates:
        conn.executemany("UPDATE booru_work SET missing = ? WHERE id = ?", updates)
        conn.commit()

    return {
        "checked": checked,
        "missing": missing_total,
        "marked_missing": marked_missing,
        "restored": restored,
    }
