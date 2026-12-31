"""已下载库：把 pathHome 下的文件建成「画师 → 作品 → 图」的索引。

库是索引不是事实：文件才是。scan 只补空、不覆盖已有行；下载成功时直接写。
库里每页只留一行，永远指向最清晰的那份（original > regular > small）。
"""
from __future__ import annotations

import hashlib
import html
import json
import re
import shutil
import time
from datetime import datetime
from pathlib import Path
from typing import Any
from urllib.parse import unquote

import pixiv_watch as pw

_BLUR_RE = re.compile(r"_b\d+(?:\.\d+)?(?:-\d+|-full)?\.(jpg|jpeg|png|gif|webp)$", re.I)
_FRAME_RE = re.compile(r"^0\d{5}\.(jpg|jpeg|png|webp)$", re.I)
NEW_RE = re.compile(r"^([1-9]\d*)_p(\d+)_(original|regular|small)\.(jpg|jpeg|png|gif|webp)$", re.I)
OLD_RE = re.compile(
    r"^([1-9]\d*)(?:_p(\d+))?(?:_master1200)?(?:_dup\d+)?\.(jpg|jpeg|png|gif|webp)$", re.I
)
HASH_RE = re.compile(
    r"^([1-9]\d*)-[0-9a-f]{8,}_p(\d+)(?:_dup\d+)?\.(jpg|jpeg|png|gif|webp)$", re.I
)
TITLE_PAGE_RE = re.compile(
    r"^([1-9]\d{4,})_p(\d+)([^\\/]+)\.(jpg|jpeg|png|gif|webp)$", re.I
)
TITLE_SINGLE_RE = re.compile(
    r"^([1-9]\d{4,})(?![0-9_])[^\\/]+\.(jpg|jpeg|png|gif|webp)$", re.I
)
SIZE_RANK = {"original": 0, "regular": 1, "small": 2}


def _connect():
    return pw.db_connect()


def parse_name(name: str) -> tuple[int, int, str, str] | None:
    """文件名 → (pid, page, size, ext)；认不出返回 None。

    兼容：
      - 新版：{pid}_p{page}_{original|regular|small}.{ext}
      - 旧版标准：{pid}(_p{page})?(_master1200)?(_dupN)?.{ext}
      - 旧版哈希：{pid}-{hex}_p{page}.{ext}
      - 旧版带标题：{pid}_p{page}{标题}.{ext} / {pid}{标题}.{ext}
    自动排除模糊缓存文件（_b*）、动图拆帧文件（000000.jpg）与 _thumb 缩略图。
    """
    if _BLUR_RE.search(name) or _FRAME_RE.match(name):
        return None
    m = NEW_RE.match(name)
    if m:
        return int(m.group(1)), int(m.group(2)), m.group(3).lower(), m.group(4).lower()
    m = OLD_RE.match(name)
    if m:
        pid = int(m.group(1))
        page = int(m.group(2) or 0)
        ext = m.group(3).lower()
        size = "regular" if "_master1200" in name.lower() else "original"
        return pid, page, size, ext
    m = HASH_RE.match(name)
    if m:
        return int(m.group(1)), int(m.group(2)), "original", m.group(3).lower()
    m = TITLE_PAGE_RE.match(name)
    if m:
        tail = m.group(3).lower()
        if tail.startswith("_thumb"):
            return None
        size = "regular" if "_master1200" in tail else "original"
        return int(m.group(1)), int(m.group(2)), size, m.group(4).lower()
    m = TITLE_SINGLE_RE.match(name)
    if m:
        size = "regular" if "_master1200" in name.lower() else "original"
        return int(m.group(1)), 0, size, m.group(2).lower()
    return None


def _clean_extracted_title(raw: str) -> str:
    s = re.sub(r"_master1200(?:_dup\d+)?|_dup\d+", "", raw, flags=re.I)
    s = re.sub(r"(?:\.(?:gif|jpg|jpeg|png|webp))+$", "", s, flags=re.I)
    s = s.strip(" -_\t\r\n")
    return s[:200]


def extract_title_from_name(name: str) -> str:
    """从旧版带标题文件名里提取标题；标准无标题命名返回空串。"""
    if not parse_name(name):
        return ""
    if NEW_RE.match(name) or OLD_RE.match(name) or HASH_RE.match(name):
        return ""
    m = TITLE_PAGE_RE.match(name)
    if m:
        return _clean_extracted_title(m.group(3))
    m = TITLE_SINGLE_RE.match(name)
    if m:
        stem = Path(name).stem
        pid_str = m.group(1)
        if stem.startswith(pid_str):
            return _clean_extracted_title(stem[len(pid_str):])
    return ""


_BR_RE = re.compile(r"<\s*br\s*/?\s*>|<\s*/\s*(?:p|div|li)\s*>", re.I)
_A_RE = re.compile(r'<a\b[^>]*\bhref\s*=\s*["\']([^"\']+)["\'][^>]*>(.*?)</a>', re.I | re.S)
_TAG_STRIP_RE = re.compile(r"<[^>]+>")


def _unwrap_jump_url(href: str) -> str:
    href = html.unescape(href).strip()
    if "/jump.php?" in href:
        raw = href.split("/jump.php?", 1)[1]
        href = unquote(raw)
    elif href.startswith("/jump.php?"):
        href = unquote(href[len("/jump.php?"):])
    return href


def clean_description(raw: str, max_len: int = 4000) -> str:
    """把 Pixiv HTML 简介清洗为安全的换行纯文本。"""
    s = str(raw or "")
    if not s.strip():
        return ""
    if "<" not in s and "&" not in s:
        s = s.replace("\r\n", "\n").replace("\r", "\n")
        s = re.sub(r"\n{3,}", "\n\n", s).strip()
        return s[:max_len]

    s = _BR_RE.sub("\n", s)

    def _repl_a(m: re.Match[str]) -> str:
        href = _unwrap_jump_url(m.group(1))
        text = html.unescape(_TAG_STRIP_RE.sub("", m.group(2))).strip()
        if not href.startswith(("http://", "https://")):
            return text
        if not text or text == href or href in text:
            return href
        return f"{text} ({href})"

    s = _A_RE.sub(_repl_a, s)
    s = _TAG_STRIP_RE.sub("", s)
    s = html.unescape(s)
    s = s.replace("\r\n", "\n").replace("\r", "\n")
    lines = [ln.rstrip() for ln in s.split("\n")]
    s = "\n".join(lines)
    s = re.sub(r"\n{3,}", "\n\n", s).strip()
    return s[:max_len]


def _extract_tag_names(tags_raw: Any) -> list[str]:
    if isinstance(tags_raw, str):
        try:
            tags_raw = json.loads(tags_raw)
        except (TypeError, ValueError):
            tags_raw = [x.strip() for x in tags_raw.split(",") if x.strip()]
    if isinstance(tags_raw, dict):
        tags_raw = tags_raw.get("tags") or []
    if not isinstance(tags_raw, list):
        return []
    out: list[str] = []
    seen: set[str] = set()
    for t in tags_raw:
        val = str(t.get("tag") if isinstance(t, dict) else t).strip()
        if val and val not in seen:
            seen.add(val)
            out.append(val)
    return out


def _sync_tags(
    conn,
    pid: int,
    tag_names: list[str],
    *,
    source: str = "pixiv",
    category: str = "general",
    preserve_existing: bool = False,
) -> None:
    existing: dict[str, tuple[str, str]] = {}
    if preserve_existing:
        try:
            for r in conn.execute(
                "SELECT tag, category, source FROM library_tag WHERE pid=?", (int(pid),)
            ).fetchall():
                existing[str(r["tag"])] = (
                    str(r["category"] or "general"),
                    str(r["source"] or "pixiv"),
                )
        except Exception:  # noqa: BLE001
            existing = {}
    conn.execute("DELETE FROM library_tag WHERE pid=?", (int(pid),))
    if tag_names:
        rows = []
        for t in tag_names:
            cat, src = existing.get(t, (category, source))
            rows.append((t, int(pid), cat, src))
        conn.executemany(
            "INSERT OR IGNORE INTO library_tag(tag, pid, category, source) VALUES(?, ?, ?, ?)",
            rows,
        )


def _parse_provenance(raw: Any) -> dict[str, str]:
    if isinstance(raw, dict):
        return {str(k): str(v) for k, v in raw.items() if k and v is not None}
    try:
        parsed = json.loads(raw or "{}")
    except (TypeError, ValueError):
        return {}
    if not isinstance(parsed, dict):
        return {}
    return {str(k): str(v) for k, v in parsed.items() if k and v is not None}


def _tag_details_for(conn, pid: int, tag_names: list[str], fallback_source: str = "pixiv") -> list[dict[str, str]]:
    """读取作品标签明细（含 category 与 source），按 tag_names 顺序输出并保留全量兼容。"""
    meta_map: dict[str, dict[str, str]] = {}
    try:
        rows = conn.execute(
            "SELECT tag, COALESCE(category, 'general') AS category, COALESCE(source, 'pixiv') AS source "
            "FROM library_tag WHERE pid=?",
            (int(pid),),
        ).fetchall()
        for r in rows:
            t = str(r["tag"])
            meta_map[t] = {
                "tag": t,
                "category": str(r["category"] or "general"),
                "source": str(r["source"] or "pixiv"),
            }
    except Exception:  # noqa: BLE001
        meta_map = {}

    out: list[dict[str, str]] = []
    seen: set[str] = set()
    fb_src = fallback_source or "pixiv"
    for t in tag_names:
        if t in seen:
            continue
        seen.add(t)
        out.append(meta_map.get(t, {"tag": t, "category": "general", "source": fb_src}))
    for t, info in meta_map.items():
        if t not in seen:
            seen.add(t)
            out.append(info)
    return out


_VALID_TAG_CATEGORIES = frozenset({"artist", "character", "copyright", "general", "meta"})


def compute_file_md5(path: Path | str) -> str:
    """流式分块计算文件 MD5（32 位小写十六进制）；文件不存在或读取失败返回空串。"""
    p = Path(path)
    if not p.is_file():
        return ""
    h = hashlib.md5()
    try:
        with p.open("rb") as f:
            while True:
                chunk = f.read(65536)
                if not chunk:
                    break
                h.update(chunk)
    except OSError:
        return ""
    return h.hexdigest()


def compute_file_dhash(path: Path | str) -> str:
    """透出纯 Pillow 64-bit dHash 计算（16 位小写十六进制）；失败返回空串。"""
    try:
        from piext_booru.dhash import compute_file_dhash as _compute
    except Exception:  # noqa: BLE001
        return ""
    try:
        return _compute(path)
    except Exception:  # noqa: BLE001
        return ""


def ensure_work_dhash(conn, root: Path, pid: int) -> dict[int, str]:
    """补算作品下存活页（missing=0 且 phash=''）的 dHash 并写回 DB，返回 {page: dhash}。"""
    own = conn is None
    if own:
        conn = _connect()
    root = Path(root)
    pid = int(pid)
    result: dict[int, str] = {}
    updates: list[tuple[str, int, int]] = []
    try:
        rows = conn.execute(
            "SELECT page, file, COALESCE(phash, '') AS phash FROM library_image "
            "WHERE pid=? AND missing=0 ORDER BY page",
            (pid,),
        ).fetchall()
        for r in rows:
            pg = int(r["page"])
            existing = str(r["phash"] or "").strip().lower()
            if existing:
                result[pg] = existing
                continue
            p = root / r["file"]
            if not p.is_file():
                continue
            digest = compute_file_dhash(p)
            if digest:
                result[pg] = digest
                updates.append((digest, pid, pg))
        if updates:
            conn.executemany(
                "UPDATE library_image SET phash=? WHERE pid=? AND page=?",
                updates,
            )
            conn.commit()
    finally:
        if own:
            conn.close()
    return result


def ensure_work_md5(conn, root: Path, pid: int) -> dict[int, str]:
    """补算作品下存活页（missing=0 且 md5=''）的文件 MD5 并写回 DB，返回 {page: md5}。"""
    own = conn is None
    if own:
        conn = _connect()
    root = Path(root)
    pid = int(pid)
    result: dict[int, str] = {}
    updates: list[tuple[str, int, int]] = []
    try:
        rows = conn.execute(
            "SELECT page, file, COALESCE(md5, '') AS md5 FROM library_image "
            "WHERE pid=? AND missing=0 ORDER BY page",
            (pid,),
        ).fetchall()
        for r in rows:
            pg = int(r["page"])
            existing = str(r["md5"] or "").strip().lower()
            if existing:
                result[pg] = existing
                continue
            p = root / r["file"]
            if not p.is_file():
                continue
            digest = compute_file_md5(p)
            if digest:
                result[pg] = digest
                updates.append((digest, pid, pg))
        if updates:
            conn.executemany(
                "UPDATE library_image SET md5=? WHERE pid=? AND page=?",
                updates,
            )
            conn.commit()
    finally:
        if own:
            conn.close()
    return result


def backfill_md5(conn, root: Path, limit: int = 0) -> dict[str, int]:
    """批量回算 library_image 中缺失的 MD5；limit<=0 表示全量。"""
    own = conn is None
    if own:
        conn = _connect()
    root = Path(root)
    limit = int(limit or 0)
    hashed = 0
    missing = 0
    try:
        skipped = int(
            conn.execute(
                "SELECT COUNT(*) c FROM library_image WHERE missing=0 AND COALESCE(md5, '') <> ''"
            ).fetchone()["c"]
        )
        sql = (
            "SELECT pid, page, file FROM library_image "
            "WHERE missing=0 AND COALESCE(md5, '') = '' ORDER BY pid, page"
        )
        args: list[Any] = []
        if limit > 0:
            sql += " LIMIT ?"
            args.append(limit)
        rows = conn.execute(sql, args).fetchall()
        batch: list[tuple[str, int, int]] = []
        for r in rows:
            p = root / r["file"]
            if not p.is_file():
                missing += 1
                continue
            digest = compute_file_md5(p)
            if not digest:
                missing += 1
                continue
            batch.append((digest, int(r["pid"]), int(r["page"])))
            hashed += 1
            if len(batch) >= 100:
                conn.executemany(
                    "UPDATE library_image SET md5=? WHERE pid=? AND page=?",
                    batch,
                )
                conn.commit()
                batch.clear()
        if batch:
            conn.executemany(
                "UPDATE library_image SET md5=? WHERE pid=? AND page=?",
                batch,
            )
            conn.commit()
    finally:
        if own:
            conn.close()
    return {"hashed": hashed, "skipped": skipped, "missing": missing}


def save_external_refs(conn, pid: int, refs: list[dict[str, Any]]) -> int:
    """幂等保存作品关联的外站记录（按 (site, external_id) upsert）。"""
    own = conn is None
    if own:
        conn = _connect()
    pid = int(pid)
    now = int(time.time())
    saved = 0
    try:
        for ref in refs or []:
            if not isinstance(ref, dict):
                continue
            site = str(ref.get("site") or "").strip().lower()
            ext_id = str(ref.get("external_id") or "").strip()
            if not site or not ext_id:
                continue
            raw_page = ref.get("page")
            page = None if raw_page is None else int(raw_page)
            ext_url = str(ref.get("external_url") or "").strip()
            md5 = str(ref.get("md5") or "").strip().lower()
            match_method = str(ref.get("match_method") or "").strip()
            try:
                conf = float(ref.get("confidence") if ref.get("confidence") is not None else 1.0)
            except (TypeError, ValueError):
                conf = 1.0
            status = str(ref.get("status") or "ok").strip()
            raw_meta = ref.get("raw_meta")
            if isinstance(raw_meta, str):
                raw_meta_str = raw_meta
            else:
                raw_meta_str = json.dumps(raw_meta if isinstance(raw_meta, dict) else {}, ensure_ascii=False)
            fetched_at = int(ref.get("fetched_at") or now)
            conn.execute(
                "INSERT INTO library_external_ref("
                "  pid, page, site, external_id, external_url, md5, "
                "  match_method, confidence, status, raw_meta, fetched_at"
                ") VALUES(?,?,?,?,?,?,?,?,?,?,?) "
                "ON CONFLICT(site, external_id) DO UPDATE SET "
                "  pid=excluded.pid, "
                "  page=COALESCE(excluded.page, page), "
                "  external_url=CASE WHEN excluded.external_url<>'' THEN excluded.external_url ELSE external_url END, "
                "  md5=CASE WHEN excluded.md5<>'' THEN excluded.md5 ELSE md5 END, "
                "  match_method=CASE WHEN excluded.match_method<>'' THEN excluded.match_method ELSE match_method END, "
                "  confidence=excluded.confidence, "
                "  status=excluded.status, "
                "  raw_meta=CASE WHEN excluded.raw_meta<>'{}' THEN excluded.raw_meta ELSE raw_meta END, "
                "  fetched_at=excluded.fetched_at",
                (pid, page, site, ext_id, ext_url, md5, match_method, conf, status, raw_meta_str, fetched_at),
            )
            saved += 1
        if saved:
            conn.commit()
    finally:
        if own:
            conn.close()
    return saved


def get_external_refs(conn, pid: int) -> list[dict[str, Any]]:
    """查询作品关联的外站来源列表，反序列化 raw_meta 为 dict。"""
    own = conn is None
    if own:
        conn = _connect()
    pid = int(pid)
    try:
        rows = conn.execute(
            "SELECT id, pid, page, site, external_id, external_url, md5, "
            "match_method, confidence, status, raw_meta, fetched_at "
            "FROM library_external_ref WHERE pid=? "
            "ORDER BY CASE WHEN page IS NULL THEN 1 ELSE 0 END, page ASC, confidence DESC, id ASC",
            (pid,),
        ).fetchall()
    finally:
        if own:
            conn.close()
    out: list[dict[str, Any]] = []
    for r in rows:
        d = dict(r)
        try:
            parsed = json.loads(d.get("raw_meta") or "{}")
            d["raw_meta"] = parsed if isinstance(parsed, dict) else {}
        except (TypeError, ValueError):
            d["raw_meta"] = {}
        out.append(d)
    return out


def _normalize_ext_tags(raw_tags: Any) -> list[tuple[str, str]]:
    """将外站合并标签归一化为去重保序的 [(tag, category)] 列表。"""
    out: list[tuple[str, str]] = []
    seen: set[str] = set()
    if not isinstance(raw_tags, (list, tuple)):
        return out
    for item in raw_tags:
        tag = ""
        cat = "general"
        if isinstance(item, (list, tuple)) and item:
            tag = str(item[0] or "").strip()
            if len(item) >= 2 and item[1]:
                cat = str(item[1]).strip().lower()
        elif isinstance(item, dict):
            tag = str(item.get("tag") or "").strip()
            cat = str(item.get("category") or "general").strip().lower()
        elif isinstance(item, str):
            tag = item.strip()
        if not tag or tag in seen:
            continue
        if cat not in _VALID_TAG_CATEGORIES:
            cat = "general"
        seen.add(tag)
        out.append((tag, cat))
    return out


def apply_external_meta(
    conn,
    pid: int,
    merged_meta: dict[str, Any] | None,
    site: str,
    *,
    respect_manual: bool = True,
    status: str = "ok",
) -> dict[str, Any]:
    """按字段级防污染策略将外站元数据合并到 library_work / library_tag。

    规则：
    - 总是更新 ext_checked_at / ext_status；status != 'ok' 时不修改业务字段。
    - meta_source == 'manual' 且 respect_manual=True 时不覆盖任何业务字段。
    - title / description 仅在当前为空时才写入外站 commentary（绝不覆盖 pixiv/local）。
    - uid 仅在当前为 NULL 且外站给出有效正整数时写入。
    - xrestrict / ai_type 仅在当前为 NULL 时补齐（或 respect_manual=False 时刷新先前由外站写入的值）。
    - created_at 绝不覆写（Booru 时间为搬运时间）。
    - tags 分层并集追加写入 library_tag(tag, pid, category, source)，不覆盖原 source='pixiv' / 'manual' 的记录。
    """
    own = conn is None
    if own:
        conn = _connect()
    pid = int(pid)
    site_clean = str(site or "").strip().lower() or "booru"
    status_clean = str(status or "ok").strip()
    now = int(time.time())
    try:
        row = conn.execute("SELECT * FROM library_work WHERE pid=?", (pid,)).fetchone()
        if not row:
            return {"updated_fields": [], "added_tags": 0, "skipped_reason": "work_not_found"}

        if status_clean != "ok":
            conn.execute(
                "UPDATE library_work SET ext_checked_at=?, ext_status=? WHERE pid=?",
                (now, status_clean, pid),
            )
            conn.commit()
            return {"updated_fields": [], "added_tags": 0, "skipped_reason": status_clean}

        cur_meta_source = str(row["meta_source"] or "")
        if cur_meta_source == "manual" and respect_manual:
            conn.execute(
                "UPDATE library_work SET ext_checked_at=?, ext_status=? WHERE pid=?",
                (now, status_clean, pid),
            )
            conn.commit()
            return {"updated_fields": [], "added_tags": 0, "skipped_reason": "manual_protected"}

        meta = merged_meta if isinstance(merged_meta, dict) else {}
        prov = _parse_provenance(row["meta_provenance"] if "meta_provenance" in row.keys() else "{}")
        sets: list[str] = ["ext_checked_at=?", "ext_status=?"]
        args: list[Any] = [now, status_clean]
        updated_fields: list[str] = []

        # 1. title / description：仅在当前为空时填充，绝不覆盖 pixiv/local 已有内容
        ext_title = str(meta.get("title") or "").strip()[:200]
        if not (row["title"] or "").strip() and ext_title:
            sets.append("title=?")
            args.append(ext_title)
            prov["title"] = site_clean
            updated_fields.append("title")

        ext_desc = clean_description(str(meta.get("description") or ""))
        if not (row["description"] or "").strip() and ext_desc:
            sets.append("description=?")
            args.append(ext_desc)
            prov["description"] = site_clean
            updated_fields.append("description")

        # 2. uid：仅在当前为 NULL 时填充
        raw_uid = meta.get("artist_uid")
        try:
            ext_uid = int(raw_uid) if raw_uid is not None else 0
        except (TypeError, ValueError):
            ext_uid = 0
        if row["uid"] is None and ext_uid > 0:
            sets.append("uid=?")
            args.append(ext_uid)
            prov["uid"] = site_clean
            updated_fields.append("uid")

        # 3. xrestrict：仅 NULL 时补齐，或强制刷新已有外站来源值
        raw_xr = meta.get("xrestrict")
        if raw_xr is not None:
            try:
                val_xr = max(0, min(2, int(raw_xr)))
            except (TypeError, ValueError):
                val_xr = None
            if val_xr is not None:
                can_update_xr = row["xrestrict"] is None or (
                    not respect_manual
                    and prov.get("xrestrict") not in (None, "", "pixiv", "local", "manual")
                )
                if can_update_xr:
                    sets.append("xrestrict=?")
                    args.append(val_xr)
                    prov["xrestrict"] = site_clean
                    updated_fields.append("xrestrict")

        # 4. ai_type：仅 NULL 时补齐，或强制刷新已有外站来源值
        raw_ai = meta.get("ai_type")
        if raw_ai is not None:
            try:
                ai_int = int(raw_ai)
                val_ai = 2 if ai_int >= 2 else (1 if ai_int == 1 else 0)
            except (TypeError, ValueError):
                val_ai = None
            if val_ai is not None:
                can_update_ai = row["ai_type"] is None or (
                    not respect_manual
                    and prov.get("ai_type") not in (None, "", "pixiv", "local", "manual")
                )
                if can_update_ai:
                    sets.append("ai_type=?")
                    args.append(val_ai)
                    prov["ai_type"] = site_clean
                    updated_fields.append("ai_type")

        # 5. created_at：显式禁止由外站覆写

        # 6. tags：分层并集追加，不覆盖 pixiv/manual 原有 tag 的 source
        ext_tags = _normalize_ext_tags(meta.get("tags"))
        added_tags = 0
        if ext_tags:
            existing_tag_rows = conn.execute(
                "SELECT tag, COALESCE(category, 'general') AS category, COALESCE(source, 'pixiv') AS source "
                "FROM library_tag WHERE pid=?",
                (pid,),
            ).fetchall()
            existing_map = {
                str(r["tag"]): (str(r["category"] or "general"), str(r["source"] or "pixiv"))
                for r in existing_tag_rows
            }
            cur_tags = _extract_tag_names(row["tags"])
            cur_set = set(cur_tags)
            tags_json_changed = False
            for tag_name, cat in ext_tags:
                if tag_name not in existing_map:
                    conn.execute(
                        "INSERT INTO library_tag(tag, pid, category, source) VALUES(?, ?, ?, ?)",
                        (tag_name, pid, cat, site_clean),
                    )
                    existing_map[tag_name] = (cat, site_clean)
                    added_tags += 1
                else:
                    old_cat, old_src = existing_map[tag_name]
                    if old_src == site_clean and old_cat != cat:
                        conn.execute(
                            "UPDATE library_tag SET category=? WHERE tag=? AND pid=?",
                            (cat, tag_name, pid),
                        )
                        existing_map[tag_name] = (cat, old_src)
                if tag_name not in cur_set:
                    cur_tags.append(tag_name)
                    cur_set.add(tag_name)
                    tags_json_changed = True
            if tags_json_changed or added_tags > 0:
                sets.append("tags=?")
                args.append(json.dumps(cur_tags, ensure_ascii=False))
                if prov.get("tags") not in ("pixiv", "manual"):
                    prov["tags"] = site_clean
                updated_fields.append("tags")

        # 7. 若画师记录名称为空，按外站 artist_name 兜底补空（绝不覆盖已有画师名）
        ext_artist = str(meta.get("artist_name") or "").strip()[:120]
        if ext_artist:
            ar = conn.execute(
                "SELECT name FROM library_artist WHERE folder=?", (row["folder"],)
            ).fetchone()
            if ar and not (ar["name"] or "").strip():
                conn.execute(
                    "UPDATE library_artist SET name=?, name_at=? WHERE folder=?",
                    (ext_artist, now, row["folder"]),
                )
                prov["artist_name"] = site_clean
                updated_fields.append("artist_name")

        if cur_meta_source == "" and (updated_fields or added_tags > 0):
            sets.append("meta_source=?")
            args.append(site_clean)

        sets.append("meta_provenance=?")
        args.append(json.dumps(prov, ensure_ascii=False))
        args.append(pid)
        conn.execute(f"UPDATE library_work SET {', '.join(sets)} WHERE pid=?", args)
        conn.commit()
        return {
            "updated_fields": updated_fields,
            "added_tags": added_tags,
            "skipped_reason": "",
        }
    finally:
        if own:
            conn.close()


def missing_ext_works(
    conn,
    *,
    include_checked: bool = False,
    only_dead: bool = True,
) -> list[dict[str, Any]]:
    """查询待外站补全的作品清单（默认仅 deleted/private、跳过 manual 与已查过的 ok/not_found）。"""
    own = conn is None
    if own:
        conn = _connect()
    clauses = [_ACTIVE_WORK_COND, "COALESCE(w.meta_source, '') <> 'manual'"]
    if only_dead:
        clauses.append("w.source_status IN ('deleted', 'private')")
    if not include_checked:
        clauses.append("COALESCE(w.ext_status, '') NOT IN ('ok', 'not_found')")
    where = " AND ".join(clauses)
    try:
        rows = conn.execute(
            f"SELECT w.pid, COALESCE(w.source_status, 'unknown') AS source_status, "
            f"w.uid, COALESCE(w.title, '') AS title "
            f"FROM library_work w WHERE {where} "
            f"ORDER BY w.downloaded_at DESC, w.pid DESC"
        ).fetchall()
    finally:
        if own:
            conn.close()
    return [
        {
            "pid": int(r["pid"]),
            "source_status": str(r["source_status"] or "unknown"),
            "uid": int(r["uid"]) if r["uid"] is not None else None,
            "title": str(r["title"] or ""),
        }
        for r in rows
    ]


_EXT_SITE_RANK: dict[str, int] = {
    "danbooru": 0,
    "yandere": 1,
    "konachan": 2,
    "gelbooru": 3,
    "rule34": 4,
    "safebooru": 5,
}


def is_healthy_image(path: Path | str, min_bytes: int = 4096) -> bool:
    """判断磁盘图片是否存在、为普通文件且体积达到健康门槛（默认 >= 4096 字节）。"""
    try:
        p = Path(path)
        if not p.is_file():
            return False
        return p.stat().st_size >= max(0, int(min_bytes))
    except OSError:
        return False


def get_fillable_external_pages(
    conn,
    root: Path,
    pid: int,
    *,
    overwrite: bool = False,
) -> list[dict[str, Any]]:
    """从 library_external_ref 提取可用于外站补图的页清单（默认跳过本地已有健康图的页）。"""
    own = conn is None
    if own:
        conn = _connect()
    root = Path(root)
    pid = int(pid)
    try:
        ref_rows = conn.execute(
            "SELECT id, page, site, external_id, external_url, md5, confidence, raw_meta "
            "FROM library_external_ref WHERE pid=? AND status='ok' ORDER BY id ASC",
            (pid,),
        ).fetchall()

        valid_refs: list[dict[str, Any]] = []
        for r in ref_rows:
            try:
                raw_meta = json.loads(r["raw_meta"] or "{}")
                if not isinstance(raw_meta, dict):
                    raw_meta = {}
            except (TypeError, ValueError):
                raw_meta = {}
            file_url = str(raw_meta.get("file_url") or "").strip()
            sample_url = str(raw_meta.get("sample_url") or "").strip()
            if not file_url.startswith(("http://", "https://")):
                file_url = ""
            if not sample_url.startswith(("http://", "https://")):
                sample_url = ""
            if not file_url and not sample_url:
                continue
            valid_refs.append({
                "id": int(r["id"]),
                "page": None if r["page"] is None else int(r["page"]),
                "site": str(r["site"] or "").strip().lower(),
                "external_id": str(r["external_id"] or "").strip(),
                "external_url": str(r["external_url"] or "").strip(),
                "file_url": file_url,
                "sample_url": sample_url,
                "md5": str(r["md5"] or raw_meta.get("md5") or "").strip().lower(),
                "confidence": float(r["confidence"] if r["confidence"] is not None else 1.0),
            })

        if not valid_refs:
            return []

        explicit_pages = {r["page"] for r in valid_refs if r["page"] is not None and r["page"] >= 0}
        by_page: dict[int, tuple[tuple[int, int, float, int], dict[str, Any]]] = {}

        for r in valid_refs:
            pg = r["page"]
            if pg is None:
                if len(valid_refs) == 1 and 0 not in explicit_pages:
                    pg = 0
                else:
                    continue
            if pg < 0:
                continue
            score_key = (
                _EXT_SITE_RANK.get(r["site"], 99),
                0 if r["file_url"] else 1,
                -r["confidence"],
                r["id"],
            )
            cand = {
                "page": pg,
                "site": r["site"],
                "external_id": r["external_id"],
                "external_url": r["external_url"],
                "file_url": r["file_url"],
                "sample_url": r["sample_url"],
                "md5": r["md5"],
            }
            prev = by_page.get(pg)
            if prev is None or score_key < prev[0]:
                by_page[pg] = (score_key, cand)

        if not by_page:
            return []

        local_imgs: dict[int, dict[str, Any]] = {}
        if not overwrite:
            for ir in conn.execute(
                "SELECT page, file, missing FROM library_image WHERE pid=?",
                (pid,),
            ).fetchall():
                local_imgs[int(ir["page"])] = {
                    "file": str(ir["file"] or ""),
                    "missing": int(ir["missing"] or 0),
                }

        out: list[dict[str, Any]] = []
        for pg in sorted(by_page.keys()):
            if not overwrite:
                loc = local_imgs.get(pg)
                if loc and loc["missing"] == 0 and loc["file"]:
                    if is_healthy_image(root / loc["file"]):
                        continue
            out.append(by_page[pg][1])
        return out
    finally:
        if own:
            conn.close()


def record_external_image(
    conn,
    root: Path,
    pid: int,
    page: int,
    file_path: Path | str,
    *,
    site: str,
    source_url: str = "",
    size: str = "original",
    overwrite: bool = False,
) -> dict[str, Any]:
    """将从外站下载并校验后的图片登记进 library_image（默认不覆盖已有健康原图）。"""
    own = conn is None
    if own:
        conn = _connect()
    root = Path(root)
    pid = int(pid)
    page = int(page)
    if page < 0:
        raise ValueError(f"非法页码: {page}")
    fp = Path(file_path)
    site_clean = str(site or "").strip().lower() or "booru"
    size_clean = str(size or "original").strip().lower()
    if size_clean not in SIZE_RANK:
        size_clean = "original"
    source_url_clean = str(source_url or "").strip()

    try:
        if not overwrite:
            old = conn.execute(
                "SELECT file, bytes, missing FROM library_image WHERE pid=? AND page=?",
                (pid, page),
            ).fetchone()
            if old and int(old["missing"] or 0) == 0 and old["file"]:
                existing_path = root / old["file"]
                same_path = False
                try:
                    same_path = existing_path.resolve() == fp.resolve()
                except OSError:
                    same_path = False
                if same_path:
                    # 原地替换坏图时磁盘文件已是新图，需结合库内旧 bytes 判断原图是否健康
                    if int(old["bytes"] or 0) >= 4096 and is_healthy_image(existing_path):
                        return {"recorded": False, "reason": "healthy_exists"}
                elif is_healthy_image(existing_path):
                    return {"recorded": False, "reason": "healthy_exists"}

        if not fp.is_file():
            raise ValueError(f"图片文件不存在: {fp}")

        from PIL import Image

        try:
            with Image.open(fp) as im:
                im.verify()
            with Image.open(fp) as im:
                w_px, h_px = int(im.size[0] or 0), int(im.size[1] or 0)
        except Exception as e:  # noqa: BLE001
            raise ValueError(f"无效图片文件: {e}") from e
        if w_px <= 0 or h_px <= 0:
            raise ValueError("无效图片尺寸")

        nbytes = int(fp.stat().st_size)
        digest = compute_file_md5(fp)
        dhash = compute_file_dhash(fp)
        rel_file = _rel(root, fp)

        conn.execute(
            "INSERT INTO library_image("
            "  pid, page, file, bytes, size, missing, width, height, md5, phash, source_site, source_url"
            ") VALUES(?,?,?,?,?,0,?,?,?,?,?,?) "
            "ON CONFLICT(pid, page) DO UPDATE SET "
            "  file=excluded.file, "
            "  bytes=excluded.bytes, "
            "  size=excluded.size, "
            "  missing=0, "
            "  width=excluded.width, "
            "  height=excluded.height, "
            "  md5=excluded.md5, "
            "  phash=excluded.phash, "
            "  source_site=excluded.source_site, "
            "  source_url=excluded.source_url",
            (pid, page, rel_file, nbytes, size_clean, w_px, h_px, digest, dhash, site_clean, source_url_clean),
        )
        wrow = conn.execute(
            "SELECT page_count FROM library_work WHERE pid=?", (pid,)
        ).fetchone()
        if wrow is not None:
            cur_pc = wrow["page_count"]
            if cur_pc is None or int(cur_pc) < page + 1:
                conn.execute(
                    "UPDATE library_work SET page_count=? WHERE pid=?",
                    (page + 1, pid),
                )
        conn.commit()
        _invalidate_thumbs(pid, page)
        return {
            "recorded": True,
            "page": page,
            "file": rel_file,
            "bytes": nbytes,
            "width": w_px,
            "height": h_px,
            "md5": digest,
            "phash": dhash,
        }
    finally:
        if own:
            conn.close()


def rebuild_tags_index(conn=None) -> int:
    """为尚未入库到 library_tag 的作品补齐倒排索引。"""
    own = conn is None
    if own:
        conn = _connect()
    added = 0
    try:
        rows = conn.execute(
            "SELECT w.pid, w.tags FROM library_work w "
            "WHERE w.tags <> '[]' AND w.tags <> '' "
            "AND NOT EXISTS (SELECT 1 FROM library_tag t WHERE t.pid=w.pid)"
        ).fetchall()
        pairs: list[tuple[str, int]] = []
        for r in rows:
            pid = int(r["pid"])
            for t in _extract_tag_names(r["tags"]):
                pairs.append((t, pid))
        if pairs:
            conn.executemany("INSERT OR IGNORE INTO library_tag(tag, pid) VALUES(?, ?)", pairs)
            added = len(pairs)
        if own:
            conn.commit()
    finally:
        if own:
            conn.close()
    return added


def _image_size(p: Path) -> tuple[int, int]:
    """只读文件头获取图片宽高；损坏或非图片安静返回 (0, 0)。"""
    try:
        from PIL import Image

        with Image.open(p) as im:
            w, h = im.size
            return int(w or 0), int(h or 0)
    except Exception:  # noqa: BLE001
        return 0, 0


def _read_text_fallback(p: Path, max_len: int = 4000) -> str:
    try:
        raw = p.read_bytes()
    except OSError:
        return ""
    for enc in ("utf-8-sig", "utf-8", "gb18030", "cp932"):
        try:
            text = raw.decode(enc)
            text = text.replace("\r\n", "\n").replace("\r", "\n")
            text = re.sub(r"\n{3,}", "\n\n", text).strip()
            return text[:max_len]
        except UnicodeDecodeError:
            continue
    return ""


def find_companion_txt(
    root: Path, folder: str, pid: int, img_paths: list[Path] | None = None
) -> tuple[str, str]:
    """查找伴生 {pid}*-简介*.txt，返回 (提取标题, 简介正文)。"""
    dirs: list[Path] = []
    seen_dirs: set[Path] = set()
    for p in img_paths or []:
        d = p.parent
        if d not in seen_dirs:
            seen_dirs.add(d)
            dirs.append(d)
    artist_dir = Path(root) / folder
    if artist_dir not in seen_dirs:
        dirs.append(artist_dir)

    pat = re.compile(rf"^{int(pid)}(?![0-9]).*\.txt$", re.I)
    cands: list[Path] = []
    for d in dirs:
        if not d.is_dir():
            continue
        try:
            for item in sorted(d.iterdir()):
                if item.is_file() and pat.match(item.name):
                    cands.append(item)
        except OSError:
            continue
    if not cands:
        return "", ""
    cands.sort(key=lambda p: (0 if "简介" in p.name else 1, p.name))
    chosen = cands[0]
    desc = _read_text_fallback(chosen)
    stem = chosen.stem
    pid_s = str(int(pid))
    raw_title = stem[len(pid_s):] if stem.startswith(pid_s) else ""
    raw_title = re.sub(r"(?:[-_\s]*(?:简介(?:-links)?|links|info))+$", "", raw_title, flags=re.I)
    raw_title = raw_title.strip(" -_\t")
    return raw_title[:200], desc


def rescue_local_meta(root: Path, pid: int, conn=None) -> dict[str, bool]:
    """零联网本地抢救：从旧带标题文件名与伴生 txt 回填 title / description（绝不覆盖 manual）。"""
    own = conn is None
    if own:
        conn = _connect()
    changed = {"title": False, "description": False}
    try:
        w = conn.execute(
            "SELECT pid, folder, title, description, meta_source, meta_provenance FROM library_work WHERE pid=?",
            (int(pid),),
        ).fetchone()
        if not w or (w["meta_source"] or "") == "manual":
            return changed
        imgs = conn.execute(
            "SELECT file FROM library_image WHERE pid=? AND missing=0 ORDER BY page",
            (int(pid),),
        ).fetchall()
        img_paths = [Path(root) / r["file"] for r in imgs]
        need_title = not (w["title"] or "").strip()
        need_desc = not (w["description"] or "").strip()
        if not need_title and not need_desc:
            return changed

        new_title = ""
        if need_title:
            for p in img_paths:
                t = extract_title_from_name(p.name)
                if t:
                    new_title = t
                    break
        txt_title, txt_desc = ("", "")
        if need_desc or (need_title and not new_title):
            txt_title, txt_desc = find_companion_txt(root, w["folder"], int(pid), img_paths)
        if need_title and not new_title and txt_title:
            new_title = txt_title

        prov = _parse_provenance(w["meta_provenance"] if "meta_provenance" in w.keys() else "{}")
        sets: list[str] = []
        args: list[Any] = []
        if need_title and new_title:
            sets.append("title=?")
            args.append(new_title)
            prov["title"] = "local"
            changed["title"] = True
        if need_desc and txt_desc:
            sets.append("description=?")
            args.append(txt_desc)
            prov["description"] = "local"
            changed["description"] = True
        if sets:
            if not (w["meta_source"] or ""):
                sets.append("meta_source='local'")
            sets.append("meta_provenance=?")
            args.append(json.dumps(prov, ensure_ascii=False))
            args.append(int(pid))
            conn.execute(f"UPDATE library_work SET {', '.join(sets)} WHERE pid=?", args)
        if own and sets:
            conn.commit()
    finally:
        if own:
            conn.close()
    return changed


def rescue_all_local(root: Path) -> dict[str, int]:
    """纯离线批量抢救本地标题/简介、标签倒排与图片分辨率。"""
    root = Path(root)
    rescued_titles = 0
    rescued_descs = 0
    sized_imgs = 0
    with _connect() as conn:
        rows = conn.execute(
            "SELECT w.pid FROM library_work w "
            "WHERE COALESCE(w.meta_source,'') <> 'manual' "
            "AND (w.title='' OR w.description='') "
            f"AND {_ACTIVE_WORK_COND}"
        ).fetchall()
        for r in rows:
            ch = rescue_local_meta(root, int(r["pid"]), conn=conn)
            if ch["title"]:
                rescued_titles += 1
            if ch["description"]:
                rescued_descs += 1

        img_rows = conn.execute(
            "SELECT pid, page, file FROM library_image "
            "WHERE missing=0 AND (width=0 OR height=0)"
        ).fetchall()
        for r in img_rows:
            p = root / r["file"]
            if p.is_file():
                w, h = _image_size(p)
                if w > 0 and h > 0:
                    conn.execute(
                        "UPDATE library_image SET width=?, height=? WHERE pid=? AND page=?",
                        (w, h, r["pid"], r["page"]),
                    )
                    sized_imgs += 1

        tags_added = rebuild_tags_index(conn)
        conn.commit()
    return {
        "titles": rescued_titles,
        "descriptions": rescued_descs,
        "sized_images": sized_imgs,
        "tags_indexed": tags_added,
    }


def _iter_artist_files(top: Path):
    """递归遍历一个画师目录下的文件，跳过隐藏目录。"""
    try:
        for p in sorted(top.rglob("*")):
            if not p.is_file():
                continue
            try:
                rel = p.relative_to(top)
            except ValueError:
                continue
            if any(part.startswith(".") for part in rel.parts[:-1]):
                continue
            yield p
    except OSError:
        return


def _rel(root: Path, p: Path) -> str:
    try:
        return p.relative_to(root).as_posix()
    except ValueError:
        try:
            return p.resolve().relative_to(root.resolve()).as_posix()
        except (ValueError, OSError):
            return p.as_posix()


def _rank(size: str) -> int:
    return SIZE_RANK.get((size or "").lower(), 9)


_THUMBS_DIR = Path(__file__).resolve().parent / "Cache" / "thumbs"


def _invalidate_thumbs(pid: int, page: int | None = None) -> None:
    """删除某作品（或单页）的缓存缩略图，换新图/删图后立刻生效。"""
    if not _THUMBS_DIR.is_dir():
        return
    if page is not None:
        p = _THUMBS_DIR / f"{int(pid)}_p{int(page)}.jpg"
        try:
            if p.exists():
                p.unlink()
        except OSError:
            pass
        return
    for p in _THUMBS_DIR.glob(f"{int(pid)}_p*.jpg"):
        try:
            p.unlink()
        except OSError:
            pass


def _is_better_file(
    cand_size: str,
    cand_bytes: int,
    cand_is_new: bool,
    prev_size: str,
    prev_bytes: int,
    prev_is_new: bool,
) -> bool:
    """同作品同页多文件择优：健康(>4KB) > 清晰度(original>regular>small) > 新版命名 > 体积大。"""
    c_healthy = int(cand_bytes or 0) > 4096
    p_healthy = int(prev_bytes or 0) > 4096
    if c_healthy != p_healthy:
        return c_healthy
    cr, pr = _rank(cand_size), _rank(prev_size)
    if cr != pr:
        return cr < pr
    if cand_is_new != prev_is_new:
        return cand_is_new
    return int(cand_bytes or 0) > int(prev_bytes or 0)


def pid_of(detail: dict[str, Any]) -> int:
    """作品 id。P 站详情里是 id，有的地方回 illustId，两个都认。"""
    try:
        return int(detail.get("illustId") or detail.get("id") or 0)
    except (TypeError, ValueError):
        return 0


def created_at_of(detail: dict[str, Any]) -> int | None:
    """createDate → 时间戳。P 站给的是 ISO 串（2026-12-05T19:47:55+09:00），
    直接 int() 会抛 ValueError，以前就是这么把整次写库搞挂的。"""
    raw = detail.get("createDate")
    if raw is None or raw == "":
        return None
    if isinstance(raw, (int, float)):
        return int(raw) or None
    s = str(raw).strip()
    try:
        return int(s) or None
    except ValueError:
        pass
    try:
        return int(datetime.fromisoformat(s.replace("Z", "+00:00")).timestamp())
    except (TypeError, ValueError):
        return None


def record_work(root: Path, detail: dict[str, Any], files: list[str],
                size: str = "original", pid: int | None = None) -> int:
    """下载成功后按作品写一次库。返回写入/更新的图片行数。

    detail 是 work_detail 归一化后的字典，里面没有 id，所以 pid 要由调用方传；
    传了就用传的，没传再从 detail 里碰运气。
    """
    pid = int(pid or 0) or pid_of(detail)
    if not pid or not files:
        return 0
    uid = int(detail.get("userId") or 0)
    folder = str(uid) if uid else str(detail.get("userName") or "Unknown")
    now = int(time.time())
    tag_names = _extract_tag_names(detail.get("tags"))
    xr, ai = detail.get("xRestrict"), detail.get("aiType")
    desc = clean_description(str(detail.get("description") or ""))
    bm = int(detail.get("bookmarkCount") or 0)
    lk = int(detail.get("likeCount") or 0)
    vw = int(detail.get("viewCount") or 0)

    rows = []
    for f in files:
        p = Path(f)
        parsed = parse_name(p.name)
        if not parsed or not p.exists():
            continue
        w_px, h_px = _image_size(p)
        rows.append((parsed[1], _rel(root, p), p.stat().st_size, parsed[2], w_px, h_px))
    if not rows:
        return 0

    with _connect() as conn:
        conn.execute(
            "INSERT INTO library_artist(folder, uid, name, name_at) VALUES(?,?,?,?) "
            "ON CONFLICT(folder) DO UPDATE SET uid=excluded.uid, "
            "name=CASE WHEN excluded.name<>'' THEN excluded.name ELSE name END, "
            "name_at=CASE WHEN excluded.name<>'' THEN excluded.name_at ELSE name_at END",
            (folder, uid or None, str(detail.get("userName") or ""), now),
        )
        old_w = conn.execute(
            "SELECT meta_source FROM library_work WHERE pid=?", (pid,)
        ).fetchone()
        is_manual = bool(old_w and (old_w["meta_source"] or "") == "manual")
        if is_manual:
            conn.execute(
                "UPDATE library_work SET folder=?, uid=COALESCE(?, uid), page_count=?, "
                "illust_type=?, bookmark_count=?, like_count=?, view_count=?, "
                "source_status='ok', created_at=COALESCE(?, created_at), downloaded_at=? "
                "WHERE pid=?",
                (folder, uid or None, int(detail.get("pageCount") or 0),
                 int(detail.get("illustType") or 0), bm, lk, vw,
                 created_at_of(detail), now, pid),
            )
        else:
            conn.execute(
                "INSERT INTO library_work(pid, folder, uid, title, description, tags, page_count, "
                "xrestrict, ai_type, illust_type, bookmark_count, like_count, view_count, "
                "source_status, meta_source, created_at, downloaded_at) "
                "VALUES(?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?) "
                "ON CONFLICT(pid) DO UPDATE SET folder=excluded.folder, uid=excluded.uid, "
                "title=CASE WHEN excluded.title<>'' THEN excluded.title ELSE title END, "
                "description=CASE WHEN excluded.description<>'' THEN excluded.description ELSE description END, "
                "tags=CASE WHEN excluded.tags<>'[]' THEN excluded.tags ELSE tags END, "
                "page_count=excluded.page_count, "
                "xrestrict=COALESCE(excluded.xrestrict, xrestrict), "
                "ai_type=COALESCE(excluded.ai_type, ai_type), "
                "illust_type=excluded.illust_type, "
                "bookmark_count=MAX(bookmark_count, excluded.bookmark_count), "
                "like_count=MAX(like_count, excluded.like_count), "
                "view_count=MAX(view_count, excluded.view_count), "
                "source_status='ok', "
                "meta_source='pixiv', "
                "created_at=COALESCE(excluded.created_at, created_at), "
                "downloaded_at=excluded.downloaded_at",
                (pid, folder, uid or None, str(detail.get("title") or ""), desc,
                 json.dumps(tag_names, ensure_ascii=False), int(detail.get("pageCount") or 0),
                 int(xr) if xr is not None else None, int(ai) if ai is not None else None,
                 int(detail.get("illustType") or 0), bm, lk, vw, "ok", "pixiv",
                 created_at_of(detail), now),
            )
            _sync_tags(conn, pid, tag_names)

        for page, rel, nbytes, s, w_px, h_px in rows:
            old = conn.execute(
                "SELECT file, size, bytes, missing FROM library_image WHERE pid=? AND page=?", (pid, page)
            ).fetchone()
            if old is None:
                conn.execute(
                    "INSERT INTO library_image(pid, page, file, bytes, size, missing, width, height) "
                    "VALUES(?,?,?,?,?,0,?,?)", (pid, page, rel, nbytes, s, w_px, h_px),
                )
            elif (
                old["missing"]
                or not (root / old["file"]).exists()
                or _rank(s) <= _rank(old["size"])
                or (int(old["bytes"] or 0) <= 4096 and nbytes > int(old["bytes"] or 0))
            ):
                conn.execute(
                    "UPDATE library_image SET file=?, bytes=?, size=?, missing=0, width=?, height=?, md5='', phash='' "
                    "WHERE pid=? AND page=?", (rel, nbytes, s, w_px, h_px, pid, page),
                )
                _invalidate_thumbs(pid, page)
        conn.commit()
    return len(rows)


def scan(root: Path) -> dict[str, Any]:
    """扫 pathHome 建库（含画师下级子目录）：补空、择优替换清晰/健康文件、清已删目录幽灵行。"""
    root = Path(root)
    started = time.time()
    seen_pages: set[tuple[int, int]] = set()
    found_dirs = 0
    # per_pid[pid][page] = (rel, nbytes, size, ext, is_new_name)
    per_pid: dict[int, dict[int, tuple[str, int, str, str, bool]]] = {}
    info: dict[int, dict[str, Any]] = {}

    if root.is_dir():
        for top in sorted(root.iterdir()):
            if not top.is_dir() or top.name.startswith("."):
                continue
            folder = top.name
            uid = int(folder) if folder.isdigit() else None
            parsed_files = []
            for p in _iter_artist_files(top):
                x = parse_name(p.name)
                if x:
                    parsed_files.append((p, x))
            if not parsed_files:
                continue
            found_dirs += 1
            for p, (pid, page, size, ext) in parsed_files:
                try:
                    st = p.stat()
                except OSError:
                    continue
                rel = _rel(root, p)
                is_new = bool(NEW_RE.match(p.name))
                pages_map = per_pid.setdefault(pid, {})
                prev = pages_map.get(page)
                if prev is None or _is_better_file(size, st.st_size, is_new, prev[2], prev[1], prev[4]):
                    pages_map[page] = (rel, st.st_size, size, ext, is_new)
                seen_pages.add((pid, page))
                cur = info.setdefault(pid, {"folder": folder, "uid": uid, "mtime": 0})
                cur["folder"] = folder
                if uid is not None:
                    cur["uid"] = uid
                cur["mtime"] = max(cur["mtime"], int(st.st_mtime))

    inserted_imgs = 0
    pruned_works = 0
    with _connect() as conn:
        folders = {v["folder"] for v in info.values()}
        for folder in folders:
            uid = int(folder) if folder.isdigit() else None
            conn.execute(
                "INSERT INTO library_artist(folder, uid, name, name_at) VALUES(?,?,?,0) "
                "ON CONFLICT(folder) DO UPDATE SET uid=COALESCE(excluded.uid, uid)",
                (folder, uid, ""),
            )
        for pid, meta in info.items():
            page_map = per_pid[pid]
            all_gif = bool(page_map) and all(v[3] == "gif" for v in page_map.values())
            row = conn.execute(
                "SELECT pid, folder, uid, illust_type, enriched_at, meta_source FROM library_work WHERE pid=?",
                (pid,),
            ).fetchone()
            if row is None:
                conn.execute(
                    "INSERT INTO library_work(pid, folder, uid, page_count, illust_type, downloaded_at) "
                    "VALUES(?,?,?,?,?,?)",
                    (pid, meta["folder"], meta["uid"], len(page_map), 2 if all_gif else 0, meta["mtime"]),
                )
            else:
                if row["folder"] != meta["folder"] or (meta["uid"] is not None and row["uid"] is None):
                    conn.execute(
                        "UPDATE library_work SET folder=?, uid=COALESCE(?, uid) WHERE pid=?",
                        (meta["folder"], meta["uid"], pid),
                    )
                if (
                    all_gif
                    and int(row["illust_type"] or 0) == 0
                    and row["enriched_at"] is None
                    and (row["meta_source"] or "") != "manual"
                ):
                    conn.execute("UPDATE library_work SET illust_type=2 WHERE pid=?", (pid,))
            for page, (rel, nbytes, size, _ext, is_new) in page_map.items():
                hit = conn.execute(
                    "SELECT file, bytes, size, missing, width, height FROM library_image WHERE pid=? AND page=?",
                    (pid, page),
                ).fetchone()
                if hit is None:
                    w_px, h_px = _image_size(root / rel)
                    conn.execute(
                        "INSERT INTO library_image(pid, page, file, bytes, size, missing, width, height) "
                        "VALUES(?,?,?,?,?,0,?,?)", (pid, page, rel, nbytes, size, w_px, h_px),
                    )
                    inserted_imgs += 1
                else:
                    hit_is_new = bool(NEW_RE.match(Path(hit["file"]).name))
                    need_replace = (
                        bool(hit["missing"])
                        or not (root / hit["file"]).exists()
                        or (hit["file"] == rel and int(hit["bytes"] or 0) != nbytes)
                        or _is_better_file(size, nbytes, is_new, hit["size"], int(hit["bytes"] or 0), hit_is_new)
                    )
                    if need_replace:
                        w_px, h_px = _image_size(root / rel)
                        conn.execute(
                            "UPDATE library_image SET file=?, bytes=?, size=?, missing=0, width=?, height=?, md5='', phash='' "
                            "WHERE pid=? AND page=?",
                            (rel, nbytes, size, w_px, h_px, pid, page),
                        )
                        _invalidate_thumbs(pid, page)
                    elif not hit["width"] or not hit["height"]:
                        w_px, h_px = _image_size(root / rel)
                        if w_px > 0 and h_px > 0:
                            conn.execute(
                                "UPDATE library_image SET width=?, height=? WHERE pid=? AND page=?",
                                (w_px, h_px, pid, page),
                            )
        for r in conn.execute("SELECT pid, page, file FROM library_image").fetchall():
            if (r["pid"], r["page"]) in seen_pages:
                conn.execute("UPDATE library_image SET missing=0 WHERE pid=? AND page=?",
                             (r["pid"], r["page"]))
            elif not (root / r["file"]).exists():
                conn.execute("UPDATE library_image SET missing=1 WHERE pid=? AND page=?",
                             (r["pid"], r["page"]))
        if found_dirs:
            # 清理「整个目录已从硬盘删掉、且该作品没有任何存活图片」的幽灵记录，
            # 避免残留上千条死记录长期占用补详情配额；目录仍在的缺页作品保留 missing=1。
            dead_works = conn.execute(
                "SELECT w.pid, w.folder FROM library_work w "
                "WHERE NOT EXISTS (SELECT 1 FROM library_image i WHERE i.pid=w.pid AND i.missing=0)"
            ).fetchall()
            for dw in dead_works:
                if not (root / dw["folder"]).exists():
                    conn.execute("DELETE FROM library_external_ref WHERE pid=?", (dw["pid"],))
                    conn.execute("DELETE FROM library_tag WHERE pid=?", (dw["pid"],))
                    conn.execute("DELETE FROM library_image WHERE pid=?", (dw["pid"],))
                    conn.execute("DELETE FROM library_work WHERE pid=?", (dw["pid"],))
                    pruned_works += 1
            ghost = conn.execute(
                "SELECT folder FROM library_artist WHERE folder NOT IN "
                "(SELECT DISTINCT w.folder FROM library_work w "
                " JOIN library_image i ON i.pid=w.pid WHERE i.missing=0)"
            ).fetchall()
            for g in ghost:
                conn.execute("DELETE FROM library_artist WHERE folder=?", (g["folder"],))

        # 离线兜底抢救：把新扫进来的旧文件名标题 / 伴生 txt 简介补全（不覆盖 manual）
        need_rescue = conn.execute(
            "SELECT w.pid FROM library_work w "
            "WHERE COALESCE(w.meta_source,'') <> 'manual' "
            "AND (w.title='' OR w.description='') "
            f"AND {_ACTIVE_WORK_COND}"
        ).fetchall()
        for r in need_rescue:
            rescue_local_meta(root, int(r["pid"]), conn=conn)
        rebuild_tags_index(conn)
        conn.commit()

        total_imgs = conn.execute("SELECT COUNT(*) c FROM library_image WHERE missing=0").fetchone()["c"]
        total_works = conn.execute(
            "SELECT COUNT(DISTINCT w.pid) c FROM library_work w "
            "JOIN library_image i ON i.pid=w.pid WHERE i.missing=0"
        ).fetchone()["c"]
        total_artists = conn.execute("SELECT COUNT(*) c FROM library_artist").fetchone()["c"]

    return {"artists": int(total_artists), "works": int(total_works),
            "images": int(total_imgs), "new_images": inserted_imgs,
            "pruned_works": pruned_works,
            "seconds": round(time.time() - started, 2)}


def update_meta(pid: int, detail: dict[str, Any], *, respect_manual: bool = True) -> None:
    """enrich：把详情里的 uid/标题/简介/标签/统计/R18/AI/页数写回。"""
    names = _extract_tag_names(detail.get("tags"))
    xr, ai = detail.get("xRestrict"), detail.get("aiType")
    try:
        uid = int(detail.get("userId") or 0) or None
    except (TypeError, ValueError):
        uid = None
    now = int(time.time())
    desc = clean_description(str(detail.get("description") or ""))
    bm = int(detail.get("bookmarkCount") or 0)
    lk = int(detail.get("likeCount") or 0)
    vw = int(detail.get("viewCount") or 0)
    with _connect() as conn:
        row = conn.execute("SELECT meta_source FROM library_work WHERE pid=?", (pid,)).fetchone()
        is_manual = bool(respect_manual and row and (row["meta_source"] or "") == "manual")
        if is_manual:
            conn.execute(
                "UPDATE library_work SET uid=COALESCE(?, uid), page_count=?, illust_type=?, "
                "bookmark_count=?, like_count=?, view_count=?, "
                "source_status='ok', created_at=COALESCE(?, created_at), enriched_at=? WHERE pid=?",
                (uid, int(detail.get("pageCount") or 0), int(detail.get("illustType") or 0),
                 bm, lk, vw, created_at_of(detail), now, pid),
            )
        else:
            conn.execute(
                "UPDATE library_work SET uid=COALESCE(?, uid), title=?, "
                "description=CASE WHEN ?<>'' THEN ? ELSE description END, "
                "tags=?, page_count=?, "
                "xrestrict=COALESCE(?, xrestrict), ai_type=COALESCE(?, ai_type), "
                "illust_type=?, bookmark_count=?, like_count=?, view_count=?, "
                "source_status='ok', meta_source='pixiv', "
                "created_at=COALESCE(?, created_at), enriched_at=? WHERE pid=?",
                (uid, str(detail.get("title") or ""), desc, desc,
                 json.dumps(names, ensure_ascii=False),
                 int(detail.get("pageCount") or 0),
                 int(xr) if xr is not None else None,
                 int(ai) if ai is not None else None,
                 int(detail.get("illustType") or 0),
                 bm, lk, vw,
                 created_at_of(detail), now, pid),
            )
            _sync_tags(conn, pid, names)
        name = str(detail.get("userName") or "")
        if name:
            conn.execute(
                "UPDATE library_artist SET name=?, name_at=? "
                "WHERE folder=(SELECT folder FROM library_work WHERE pid=?)",
                (name, now, pid),
            )
        conn.commit()


def mark_source_status(pid: int, status: str, root: Path | None = None) -> dict[str, Any]:
    """把明确 404 / 非公开作品标为 deleted/private，避免补详情死循环，并触发本地抢救。"""
    status = status if status in ("deleted", "private", "ok", "unknown") else "deleted"
    now = int(time.time())
    with _connect() as conn:
        conn.execute(
            "UPDATE library_work SET source_status=?, enriched_at=? WHERE pid=?",
            (status, now, int(pid)),
        )
        rescued = rescue_local_meta(Path(root), int(pid), conn=conn) if root is not None else {}
        conn.commit()
    return {"pid": int(pid), "source_status": status, "rescued": rescued}


def edit_work_meta(pid: int, patch: dict[str, Any]) -> dict[str, Any] | None:
    """离线手工编辑作品元数据：标记 meta_source='manual' 并同步 library_tag。"""
    pid = int(pid)
    with _connect() as conn:
        row = conn.execute("SELECT * FROM library_work WHERE pid=?", (pid,)).fetchone()
        if not row:
            return None
        sets = ["meta_source='manual'"]
        args: list[Any] = []
        if "title" in patch:
            sets.append("title=?")
            args.append(str(patch.get("title") or "").strip()[:200])
        if "description" in patch:
            sets.append("description=?")
            args.append(clean_description(str(patch.get("description") or "")))
        if "xrestrict" in patch:
            xr = patch.get("xrestrict")
            if xr is None or xr == "":
                sets.append("xrestrict=NULL")
            else:
                val = max(0, min(2, int(xr)))
                sets.append("xrestrict=?")
                args.append(val)
        if "ai_type" in patch:
            ai = patch.get("ai_type")
            if ai is None or ai == "":
                sets.append("ai_type=NULL")
            else:
                val = 2 if int(ai) >= 2 else (1 if int(ai) == 1 else 0)
                sets.append("ai_type=?")
                args.append(val)
        if "illust_type" in patch:
            sets.append("illust_type=?")
            args.append(max(0, min(2, int(patch.get("illust_type") or 0))))
        if "source_status" in patch:
            st = str(patch.get("source_status") or "unknown")
            if st in ("unknown", "ok", "deleted", "private"):
                sets.append("source_status=?")
                args.append(st)
        if "tags" in patch:
            tag_names = _extract_tag_names(patch.get("tags"))
            sets.append("tags=?")
            args.append(json.dumps(tag_names, ensure_ascii=False))
            _sync_tags(conn, pid, tag_names, source="manual", preserve_existing=True)
        args.append(pid)
        conn.execute(f"UPDATE library_work SET {', '.join(sets)} WHERE pid=?", args)
        conn.commit()
        updated = conn.execute("SELECT * FROM library_work WHERE pid=?", (pid,)).fetchone()
    return dict(updated) if updated else None


def update_artist_meta(
    folder: str,
    *,
    name: str | None = None,
    status: str | None = None,
    skip_migrate: bool | None = None,
) -> dict[str, Any] | None:
    """更新画师备注名、注销状态（ok/deleted）或迁移跳过标记。"""
    folder = str(folder or "").strip()
    if not folder:
        return None
    now = int(time.time())
    with _connect() as conn:
        row = conn.execute("SELECT * FROM library_artist WHERE folder=?", (folder,)).fetchone()
        if not row:
            return None
        sets: list[str] = []
        args: list[Any] = []
        if name is not None:
            sets.extend(["name=?", "name_at=?"])
            args.extend([str(name).strip()[:120], now])
        if status is not None and status in ("ok", "deleted"):
            sets.append("status=?")
            args.append(status)
        if skip_migrate is not None:
            sets.append("skip_migrate=?")
            args.append(1 if skip_migrate else 0)
        if sets:
            args.append(folder)
            conn.execute(f"UPDATE library_artist SET {', '.join(sets)} WHERE folder=?", args)
            conn.commit()
        out = conn.execute("SELECT * FROM library_artist WHERE folder=?", (folder,)).fetchone()
    return dict(out) if out else None


_ACTIVE_WORK_COND = (
    "EXISTS (SELECT 1 FROM library_image i WHERE i.pid=w.pid AND i.missing=0)"
)
_SKIP_SOURCE_COND = (
    "COALESCE(w.source_status, 'unknown') NOT IN ('deleted', 'private')"
)
_MISSING_META_COND = (
    "(w.title='' OR w.xrestrict IS NULL OR w.ai_type IS NULL OR w.uid IS NULL)"
)


def missing_meta_count(folder: str = "") -> int:
    """仍有存活图片、未确认为删稿/非公开、非手工冻结、且缺元数据的作品总数。"""
    where = (
        f"{_ACTIVE_WORK_COND} AND {_SKIP_SOURCE_COND} "
        f"AND COALESCE(w.meta_source,'') <> 'manual' AND {_MISSING_META_COND}"
    )
    args: list[Any] = []
    if folder.strip():
        where += " AND w.folder=?"
        args.append(folder.strip())
    with _connect() as conn:
        row = conn.execute(f"SELECT COUNT(*) c FROM library_work w WHERE {where}", args).fetchone()
    return int(row["c"]) if row else 0


def missing_meta(limit: int = 500, sample_per_folder: int = 3,
                 identify_only: bool = False, folder: str = "") -> list[int]:
    """返回待补详情的 pid 列表（跳过已删幽灵、已确认删稿/非公开与手工编辑作品）。

    优先从每个「还没凑够 sample_per_folder 个已知 uid 样本」的非数字旧目录各抽几条，
    让旧目录迁移能极快认出全部画师；identify_only=True 时只返回这批样本。
    其余配额按下载时间倒序补齐。
    """
    limit = max(1, int(limit))
    sample_per_folder = max(0, int(sample_per_folder))
    target_folder = str(folder or "").strip()
    picked: list[int] = []
    seen: set[int] = set()

    with _connect() as conn:
        if sample_per_folder > 0:
            # 找出非数字目录里，未标 skip_migrate、已知 uid 不足样本数的目录
            folder_sql = (
                "SELECT DISTINCT w.folder FROM library_work w "
                "LEFT JOIN library_artist a ON a.folder=w.folder "
                f"WHERE {_ACTIVE_WORK_COND} AND COALESCE(a.skip_migrate, 0)=0 "
            )
            folder_args: list[Any] = []
            if target_folder:
                folder_sql += "AND w.folder=? "
                folder_args.append(target_folder)
            folder_sql += "ORDER BY w.folder"
            folders = [
                r["folder"]
                for r in conn.execute(folder_sql, folder_args).fetchall()
                if not str(r["folder"]).isdigit()
            ]
            for fld in folders:
                if len(picked) >= limit:
                    break
                have_uid = conn.execute(
                    f"SELECT COUNT(*) c FROM library_work w "
                    f"WHERE w.folder=? AND {_ACTIVE_WORK_COND} "
                    f"AND (w.uid IS NOT NULL OR EXISTS (SELECT 1 FROM work_cache c WHERE c.pid=w.pid))",
                    (fld,),
                ).fetchone()["c"]
                need = sample_per_folder - int(have_uid)
                if need <= 0:
                    continue
                rows = conn.execute(
                    f"SELECT w.pid FROM library_work w "
                    f"WHERE w.folder=? AND {_ACTIVE_WORK_COND} AND {_SKIP_SOURCE_COND} "
                    f"AND w.uid IS NULL "
                    f"AND NOT EXISTS (SELECT 1 FROM work_cache c WHERE c.pid=w.pid) "
                    f"ORDER BY w.downloaded_at DESC LIMIT ?",
                    (fld, min(need, limit - len(picked))),
                ).fetchall()
                for r in rows:
                    pid = int(r["pid"])
                    if pid not in seen:
                        seen.add(pid)
                        picked.append(pid)

        if identify_only or len(picked) >= limit:
            return picked[:limit]

        rest_where = (
            f"{_ACTIVE_WORK_COND} AND {_SKIP_SOURCE_COND} "
            f"AND COALESCE(w.meta_source,'') <> 'manual' AND {_MISSING_META_COND}"
        )
        rest_args: list[Any] = []
        if target_folder:
            rest_where += " AND w.folder=?"
            rest_args.append(target_folder)
        rest_args.append(limit + len(picked))
        rest = conn.execute(
            f"SELECT w.pid FROM library_work w WHERE {rest_where} "
            f"ORDER BY w.downloaded_at DESC LIMIT ?",
            rest_args,
        ).fetchall()
        for r in rest:
            if len(picked) >= limit:
                break
            pid = int(r["pid"])
            if pid not in seen:
                seen.add(pid)
                picked.append(pid)
    return picked


def _build_feed_where(
    *,
    folder: str = "",
    tag: str = "",
    tag2: str = "",
    q: str = "",
    r18: str = "all",
    ai: str = "all",
    wtype: str = "all",
    status: str = "all",
    missing: str = "all",
) -> tuple[str, list[Any]]:
    clauses = [_ACTIVE_WORK_COND]
    args: list[Any] = []

    if folder.strip():
        clauses.append("w.folder=?")
        args.append(folder.strip())
    if tag.strip():
        clauses.append("EXISTS (SELECT 1 FROM library_tag t1 WHERE t1.pid=w.pid AND t1.tag=?)")
        args.append(tag.strip())
    if tag2.strip():
        clauses.append("EXISTS (SELECT 1 FROM library_tag t2 WHERE t2.pid=w.pid AND t2.tag=?)")
        args.append(tag2.strip())
    if r18 == "safe":
        clauses.append("COALESCE(w.xrestrict, 0)=0")
    elif r18 == "r18":
        clauses.append("COALESCE(w.xrestrict, 0) >= 1")
    elif r18 == "r18g":
        clauses.append("COALESCE(w.xrestrict, 0)=2")

    if ai == "no":
        clauses.append("COALESCE(w.ai_type, 0) <= 1")
    elif ai == "only":
        clauses.append("COALESCE(w.ai_type, 0) >= 2")

    if wtype == "illust":
        clauses.append("w.illust_type <> 2")
    elif wtype == "ugoira":
        clauses.append("w.illust_type=2")

    if status == "ok":
        clauses.append("COALESCE(w.source_status, 'unknown') NOT IN ('deleted', 'private')")
    elif status == "deleted":
        clauses.append("w.source_status IN ('deleted', 'private')")
    elif status == "private":
        clauses.append("w.source_status='private'")

    if missing == "only":
        clauses.append(
            "w.page_count > (SELECT COUNT(*) FROM library_image mi WHERE mi.pid=w.pid AND mi.missing=0)"
        )

    kw = q.strip()
    if kw:
        like = f"%{kw}%"
        clauses.append(
            "(w.title LIKE ? OR CAST(w.pid AS TEXT) LIKE ? OR COALESCE(a.name,'') LIKE ? "
            "OR w.folder LIKE ? OR EXISTS (SELECT 1 FROM library_tag tq WHERE tq.pid=w.pid AND tq.tag LIKE ?))"
        )
        args.extend([like, like, like, like, like])

    return " AND ".join(clauses), args


def feed(
    *,
    folder: str = "",
    tag: str = "",
    tag2: str = "",
    q: str = "",
    r18: str = "all",
    ai: str = "all",
    wtype: str = "all",
    status: str = "all",
    missing: str = "all",
    sort: str = "created",
    order: str = "desc",
    page: int = 1,
    page_size: int = 48,
) -> dict[str, Any]:
    """统一作品流查询：支持全库、画师主页、标签聚合页与多维筛选排序。"""
    page = max(1, int(page))
    page_size = max(1, min(120, int(page_size)))
    where, args = _build_feed_where(
        folder=folder, tag=tag, tag2=tag2, q=q,
        r18=r18, ai=ai, wtype=wtype, status=status, missing=missing,
    )
    dir_sql = "ASC" if str(order or "").lower() == "asc" else "DESC"
    created_sql = (
        "CASE WHEN COALESCE(w.created_at, 0)=0 THEN 1 ELSE 0 END ASC, "
        "w.created_at ASC, w.downloaded_at ASC, w.pid ASC"
        if dir_sql == "ASC"
        else "COALESCE(w.created_at, 0) DESC, w.downloaded_at DESC, w.pid DESC"
    )
    order_map = {
        "downloaded": f"w.downloaded_at {dir_sql}, w.pid {dir_sql}",
        "created": created_sql,
        "bookmark": f"w.bookmark_count {dir_sql}, w.downloaded_at DESC, w.pid DESC",
        "pages": f"w.page_count {dir_sql}, w.downloaded_at DESC, w.pid DESC",
    }
    order_sql = order_map.get(sort, order_map["created"])
    need_artist_join = bool(q.strip())

    with _connect() as conn:
        count_from = (
            "library_work w LEFT JOIN library_artist a ON a.folder=w.folder"
            if need_artist_join
            else "library_work w"
        )
        total = int(
            conn.execute(f"SELECT COUNT(*) c FROM {count_from} WHERE {where}", args).fetchone()["c"]
        )
        rows = conn.execute(
            f"SELECT w.pid, w.folder, w.uid, w.title, w.tags, w.page_count, "
            f"w.xrestrict, w.ai_type, w.illust_type, w.bookmark_count, w.like_count, "
            f"w.view_count, w.source_status, w.meta_source, w.created_at, w.downloaded_at, "
            f"COALESCE(a.name, '') AS artist_name, COALESCE(a.status, 'ok') AS artist_status, "
            f"(SELECT COUNT(*) FROM library_image i WHERE i.pid=w.pid AND i.missing=0) AS ok_pages, "
            f"COALESCE((SELECT MIN(i.page) FROM library_image i WHERE i.pid=w.pid AND i.missing=0), 0) AS cover_page "
            f"FROM library_work w LEFT JOIN library_artist a ON a.folder=w.folder "
            f"WHERE {where} ORDER BY {order_sql} LIMIT ? OFFSET ?",
            args + [page_size, (page - 1) * page_size],
        ).fetchall()

        pids = [int(r["pid"]) for r in rows]
        cover_dims: dict[tuple[int, int], tuple[int, int]] = {}
        if pids:
            marks = ",".join("?" * len(pids))
            for ir in conn.execute(
                f"SELECT pid, page, width, height FROM library_image WHERE missing=0 AND pid IN ({marks})",
                tuple(pids),
            ).fetchall():
                cover_dims[(int(ir["pid"]), int(ir["page"]))] = (
                    int(ir["width"] or 0),
                    int(ir["height"] or 0),
                )

    items: list[dict[str, Any]] = []
    for r in rows:
        d = dict(r)
        cp = int(d.get("cover_page") or 0)
        cw, ch = cover_dims.get((int(d["pid"]), cp), (0, 0))
        d["cover_width"] = cw
        d["cover_height"] = ch
        d["tags"] = _extract_tag_names(d.get("tags"))
        items.append(d)

    pages = max(1, (total + page_size - 1) // page_size)
    return {"total": total, "page": page, "page_size": page_size, "pages": pages, "items": items}


def artists(
    q: str = "",
    status: str = "all",
    sort: str = "works",
    preview_limit: int = 4,
    order: str = "",
) -> list[dict[str, Any]]:
    """画师列表（含代表作封面预览图与注销/迁移跳过状态）。"""
    clauses = [_ACTIVE_WORK_COND]
    args: list[Any] = []
    if q.strip():
        like = f"%{q.strip()}%"
        clauses.append("(a.name LIKE ? OR a.folder LIKE ? OR CAST(a.uid AS TEXT) LIKE ?)")
        args.extend([like, like, like])
    if status == "deleted":
        clauses.append("COALESCE(a.status, 'ok')='deleted'")
    elif status == "ok":
        clauses.append("COALESCE(a.status, 'ok')='ok'")

    where = " AND ".join(clauses)
    ord_low = str(order or "").strip().lower()
    if ord_low not in ("asc", "desc"):
        ord_low = "asc" if sort == "name" else "desc"
    dir_sql = "ASC" if ord_low == "asc" else "DESC"
    order_sql = {
        "works": f"works {dir_sql}, a.name, a.folder",
        "recent": f"last_dl {dir_sql}, works DESC",
        "name": f"CASE WHEN a.name<>'' THEN a.name ELSE a.folder END COLLATE NOCASE {dir_sql}",
    }.get(sort, f"works {dir_sql}, a.name, a.folder")

    with _connect() as conn:
        rows = conn.execute(
            f"SELECT a.folder, a.uid, a.name, COALESCE(a.status, 'ok') AS status, "
            f"COALESCE(a.skip_migrate, 0) AS skip_migrate, "
            f"COUNT(w.pid) AS works, COALESCE(SUM(w.page_count),0) AS pages, "
            f"MAX(w.downloaded_at) AS last_dl "
            f"FROM library_artist a JOIN library_work w ON w.folder=a.folder "
            f"WHERE {where} GROUP BY a.folder ORDER BY {order_sql}",
            args,
        ).fetchall()

        previews_map: dict[str, list[dict[str, int]]] = {}
        if rows and preview_limit > 0:
            p_rows = conn.execute(
                "SELECT folder, pid, cover_page FROM ("
                "  SELECT w.folder, w.pid, "
                "  COALESCE((SELECT MIN(i.page) FROM library_image i WHERE i.pid=w.pid AND i.missing=0), 0) AS cover_page, "
                "  ROW_NUMBER() OVER (PARTITION BY w.folder ORDER BY w.downloaded_at DESC, w.pid DESC) AS rn "
                f"  FROM library_work w WHERE {_ACTIVE_WORK_COND}"
                ") WHERE rn <= ?",
                (int(preview_limit),),
            ).fetchall()
            for pr in p_rows:
                previews_map.setdefault(pr["folder"], []).append(
                    {"pid": int(pr["pid"]), "cover_page": int(pr["cover_page"])}
                )

    return [
        {
            "folder": r["folder"],
            "uid": r["uid"],
            "name": r["name"] or "",
            "status": r["status"] or "ok",
            "skip_migrate": bool(r["skip_migrate"]),
            "works": int(r["works"]),
            "pages": int(r["pages"]),
            "last_downloaded": int(r["last_dl"] or 0),
            "previews": previews_map.get(r["folder"], []),
        }
        for r in rows
    ]


def tags(q: str = "", limit: int = 150, folder: str = "") -> dict[str, Any]:
    """标签云统计（走 library_tag 索引）。"""
    limit = max(1, min(500, int(limit)))
    clauses = [_ACTIVE_WORK_COND]
    args: list[Any] = []
    if folder.strip():
        clauses.append("w.folder=?")
        args.append(folder.strip())
    if q.strip():
        clauses.append("t.tag LIKE ?")
        args.append(f"%{q.strip()}%")
    where = " AND ".join(clauses)
    with _connect() as conn:
        total_tags = int(
            conn.execute(
                f"SELECT COUNT(DISTINCT t.tag) c FROM library_tag t "
                f"JOIN library_work w ON w.pid=t.pid WHERE {where}",
                args,
            ).fetchone()["c"]
        )
        rows = conn.execute(
            f"SELECT t.tag, COUNT(*) AS count FROM library_tag t "
            f"JOIN library_work w ON w.pid=t.pid WHERE {where} "
            f"GROUP BY t.tag ORDER BY count DESC, t.tag ASC LIMIT ?",
            args + [limit],
        ).fetchall()
    return {"total": total_tags, "items": [{"tag": r["tag"], "count": int(r["count"])} for r in rows]}


def works(folder: str, q: str = "", page: int = 1, page_size: int = 60) -> dict[str, Any]:
    page = max(1, int(page))
    where = f"w.folder=? AND {_ACTIVE_WORK_COND}"
    args: list[Any] = [folder]
    if q.strip():
        where += " AND (w.title LIKE ? OR CAST(w.pid AS TEXT) LIKE ?)"
        args += [f"%{q.strip()}%", f"%{q.strip()}%"]
    with _connect() as conn:
        total = conn.execute(f"SELECT COUNT(*) c FROM library_work w WHERE {where}",
                             args).fetchone()["c"]
        rows = conn.execute(
            f"SELECT w.pid, w.title, w.page_count, w.xrestrict, w.ai_type, w.downloaded_at, "
            f"(SELECT COUNT(*) FROM library_image i WHERE i.pid=w.pid AND i.missing=0) AS ok_pages, "
            f"COALESCE((SELECT MIN(i.page) FROM library_image i WHERE i.pid=w.pid AND i.missing=0), 0) AS cover_page "
            f"FROM library_work w WHERE {where} ORDER BY w.downloaded_at DESC LIMIT ? OFFSET ?",
            args + [page_size, (page - 1) * page_size],
        ).fetchall()
    return {"total": int(total), "page": page, "page_size": page_size,
            "items": [dict(r) for r in rows]}


def work(pid: int) -> dict[str, Any] | None:
    pid = int(pid)
    with _connect() as conn:
        w = conn.execute("SELECT * FROM library_work WHERE pid=?", (pid,)).fetchone()
        if not w:
            return None
        w_dict = dict(w)
        w_dict["meta_provenance"] = _parse_provenance(w_dict.get("meta_provenance"))
        w_dict.setdefault("ext_status", "")
        w_dict.setdefault("ext_checked_at", None)
        tag_names = _extract_tag_names(w_dict.get("tags"))
        tag_details = _tag_details_for(conn, pid, tag_names, fallback_source=str(w_dict.get("meta_source") or "pixiv"))
        ext_refs = get_external_refs(conn, pid)
        imgs = conn.execute(
            "SELECT page, file, bytes, size, missing, width, height, "
            "COALESCE(md5, '') AS md5, COALESCE(phash, '') AS phash, "
            "COALESCE(source_site, 'pixiv') AS source_site, COALESCE(source_url, '') AS source_url "
            "FROM library_image WHERE pid=? ORDER BY page",
            (pid,),
        ).fetchall()
    return {
        "work": w_dict,
        "images": [dict(r) for r in imgs],
        "external_refs": ext_refs,
        "tag_details": tag_details,
    }


def work_full(pid: int, root: Path) -> dict[str, Any] | None:
    """详情页全量数据：作品信息 + 图片尺寸 + 缺页页码 + 画师信息 + 同画师相邻作品 + 外站引用与标签明细。"""
    pid = int(pid)
    root = Path(root)
    with _connect() as conn:
        w = conn.execute("SELECT * FROM library_work WHERE pid=?", (pid,)).fetchone()
        if not w:
            return None
        w_dict = dict(w)
        w_dict["tags"] = _extract_tag_names(w_dict.get("tags"))
        w_dict["meta_provenance"] = _parse_provenance(w_dict.get("meta_provenance"))
        w_dict.setdefault("ext_status", "")
        w_dict.setdefault("ext_checked_at", None)
        tag_details = _tag_details_for(
            conn, pid, w_dict["tags"], fallback_source=str(w_dict.get("meta_source") or "pixiv")
        )
        external_refs = get_external_refs(conn, pid)
        w_dict["tag_details"] = tag_details
        w_dict["external_refs"] = external_refs

        img_rows = conn.execute(
            "SELECT page, file, bytes, size, missing, width, height, "
            "COALESCE(md5, '') AS md5, COALESCE(phash, '') AS phash, "
            "COALESCE(source_site, 'pixiv') AS source_site, COALESCE(source_url, '') AS source_url "
            "FROM library_image WHERE pid=? ORDER BY page",
            (pid,),
        ).fetchall()
        images: list[dict[str, Any]] = []
        size_updates: list[tuple[int, int, int, int]] = []
        for ir in img_rows:
            d = dict(ir)
            p = root / d["file"]
            d["abs"] = str(p)
            d["thumb"] = f"/api/library/thumb?pid={pid}&p={d['page']}"
            if not d["missing"] and (not d["width"] or not d["height"]) and p.is_file():
                w_px, h_px = _image_size(p)
                if w_px > 0 and h_px > 0:
                    d["width"] = w_px
                    d["height"] = h_px
                    size_updates.append((w_px, h_px, pid, int(d["page"])))
            images.append(d)
        if size_updates:
            conn.executemany(
                "UPDATE library_image SET width=?, height=? WHERE pid=? AND page=?",
                size_updates,
            )
            conn.commit()

        ok_pages = [int(i["page"]) for i in images if not i["missing"]]
        ok_set = set(ok_pages)
        declared = int(w_dict.get("page_count") or 0)
        if declared > 0:
            missing_pages = [p for p in range(min(declared, 500)) if p not in ok_set]
        else:
            missing_pages = [int(i["page"]) for i in images if i["missing"]]
        w_dict["ok_pages"] = len(ok_pages)
        w_dict["missing_pages"] = missing_pages

        folder = w_dict["folder"]
        ar = conn.execute(
            "SELECT a.folder, a.uid, a.name, COALESCE(a.status,'ok') AS status, "
            "COALESCE(a.skip_migrate,0) AS skip_migrate, "
            "COUNT(w2.pid) AS works, COALESCE(SUM(w2.page_count),0) AS pages "
            "FROM library_artist a JOIN library_work w2 ON w2.folder=a.folder "
            f"WHERE a.folder=? AND EXISTS (SELECT 1 FROM library_image i2 WHERE i2.pid=w2.pid AND i2.missing=0) "
            "GROUP BY a.folder",
            (folder,),
        ).fetchone()
        artist = dict(ar) if ar else {
            "folder": folder, "uid": w_dict.get("uid"), "name": "",
            "status": "ok", "skip_migrate": 0, "works": 1, "pages": declared or len(ok_pages),
        }
        artist["skip_migrate"] = bool(artist.get("skip_migrate"))

        all_pids = [
            int(r["pid"])
            for r in conn.execute(
                f"SELECT w.pid FROM library_work w WHERE w.folder=? AND {_ACTIVE_WORK_COND} "
                f"ORDER BY w.pid DESC",
                (folder,),
            ).fetchall()
        ]
        prev_pid = None
        next_pid = None
        siblings: list[dict[str, Any]] = []
        if pid in all_pids:
            idx = all_pids.index(pid)
            if idx > 0:
                prev_pid = all_pids[idx - 1]
            if idx + 1 < len(all_pids):
                next_pid = all_pids[idx + 1]
            lo = max(0, idx - 4)
            hi = min(len(all_pids), lo + 9)
            lo = max(0, hi - 9)
            win = all_pids[lo:hi]
        else:
            win = all_pids[:9]

        if win:
            marks = ",".join("?" * len(win))
            sib_rows = conn.execute(
                f"SELECT w.pid, w.title, w.page_count, w.xrestrict, w.ai_type, w.illust_type, w.source_status, "
                f"COALESCE((SELECT MIN(i.page) FROM library_image i WHERE i.pid=w.pid AND i.missing=0), 0) AS cover_page "
                f"FROM library_work w WHERE w.pid IN ({marks})",
                tuple(win),
            ).fetchall()
            sib_map = {int(sr["pid"]): dict(sr) for sr in sib_rows}
            siblings = [sib_map[p] for p in win if p in sib_map]

    return {
        "work": w_dict,
        "images": images,
        "artist": artist,
        "prev_pid": prev_pid,
        "next_pid": next_pid,
        "siblings": siblings,
        "external_refs": external_refs,
        "tag_details": tag_details,
    }


def local_images(pid: int, root: Path) -> list[Path] | None:
    """本地优先：R18/AI 已知且文件齐才返回；否则 None（走爬取）。"""
    data = work(pid)
    if not data or not data["images"]:
        return None
    w = data["work"]
    if w.get("xrestrict") is None or w.get("ai_type") is None:
        return None
    paths = []
    for r in data["images"]:
        p = Path(root) / r["file"]
        if r["missing"] or not p.exists():
            return None
        paths.append(p)
    return paths


def thumb_path(root: Path, pid: int, page: int, long_side: int = 480) -> Path | None:
    data = work(pid)
    if not data:
        return None
    row = next((r for r in data["images"] if r["page"] == page), None)
    if not row:
        return None
    src = Path(root) / row["file"]
    if not src.exists():
        return None
    dst_dir = Path(__file__).resolve().parent / "Cache" / "thumbs"
    dst_dir.mkdir(parents=True, exist_ok=True)
    dst = dst_dir / f"{pid}_p{page}.jpg"
    try:
        if dst.exists() and dst.stat().st_mtime >= src.stat().st_mtime:
            return dst
        from PIL import Image

        with Image.open(src) as im:
            im = im.convert("RGB")
            im.thumbnail((long_side, long_side), Image.LANCZOS)
            im.save(dst, "JPEG", quality=82)
        return dst
    except Exception:  # noqa: BLE001
        return None

def artist_name(folder: str) -> str:
    with _connect() as conn:
        r = conn.execute("SELECT name FROM library_artist WHERE folder=?", (folder,)).fetchone()
    return str(r["name"]) if r else ""


# --------------------------------------------------------------------------
# 单作品 / 单目录重新加载 与 删除 / 批量管理 / 本地回收站
# --------------------------------------------------------------------------
def _safe_under_path(root: Path, p: Path) -> bool:
    try:
        base = Path(root).resolve()
        target = Path(p).resolve()
    except OSError:
        return False
    return target == base or base in target.parents


def _valid_folder_name(folder: str) -> bool:
    f = str(folder or "").strip()
    return bool(f) and f not in (".", "..") and "/" not in f and "\\" not in f and not f.startswith(".")


def reload_work(root: Path, pid: int) -> dict[str, Any] | None:
    """重新扫描单个作品在磁盘上的全部文件：择优换新图、标记失效页、清缩略图缓存。"""
    root = Path(root)
    pid = int(pid)
    with _connect() as conn:
        w = conn.execute("SELECT * FROM library_work WHERE pid=?", (pid,)).fetchone()
        if not w:
            return None
        folder = str(w["folder"] or "")
        search_dirs: list[Path] = []
        if _valid_folder_name(folder) and (root / folder).is_dir():
            search_dirs.append(root / folder)
        # 若库里记录的文件分布在其它子路径也一并确认
        existing_rows = conn.execute(
            "SELECT page, file, bytes, size, missing FROM library_image WHERE pid=?", (pid,)
        ).fetchall()
        for r in existing_rows:
            parent = (root / r["file"]).parent
            if parent.is_dir() and parent not in search_dirs and _safe_under_path(root, parent):
                if parent != root:
                    search_dirs.append(parent)

        page_map: dict[int, tuple[str, int, str, str, bool]] = {}
        for d in search_dirs:
            for p in _iter_artist_files(d):
                parsed = parse_name(p.name)
                if not parsed or parsed[0] != pid:
                    continue
                _pid, page, size, ext = parsed
                try:
                    st = p.stat()
                except OSError:
                    continue
                rel = _rel(root, p)
                is_new = bool(NEW_RE.match(p.name))
                prev = page_map.get(page)
                if prev is None or _is_better_file(size, st.st_size, is_new, prev[2], prev[1], prev[4]):
                    page_map[page] = (rel, st.st_size, size, ext, is_new)

        updated = 0
        for page, (rel, nbytes, size, _ext, _is_new) in page_map.items():
            w_px, h_px = _image_size(root / rel)
            hit = conn.execute(
                "SELECT 1 FROM library_image WHERE pid=? AND page=?", (pid, page)
            ).fetchone()
            if hit is None:
                conn.execute(
                    "INSERT INTO library_image(pid, page, file, bytes, size, missing, width, height) "
                    "VALUES(?,?,?,?,?,0,?,?)",
                    (pid, page, rel, nbytes, size, w_px, h_px),
                )
            else:
                conn.execute(
                    "UPDATE library_image SET file=?, bytes=?, size=?, missing=0, width=?, height=?, md5='', phash='' "
                    "WHERE pid=? AND page=?",
                    (rel, nbytes, size, w_px, h_px, pid, page),
                )
            updated += 1

        for r in existing_rows:
            pg = int(r["page"])
            if pg not in page_map and not (root / r["file"]).exists():
                conn.execute(
                    "UPDATE library_image SET missing=1 WHERE pid=? AND page=?",
                    (pid, pg),
                )
                updated += 1

        if (w["meta_source"] or "") != "manual":
            rescue_local_meta(root, pid, conn=conn)
        conn.commit()

    _invalidate_thumbs(pid)
    return {"pid": pid, "updated": updated, "pages": len(page_map), "work_full": work_full(pid, root)}


def reload_folder(root: Path, folder: str) -> dict[str, Any]:
    """仅重新扫描单个画师目录（刷新该画师下所有新图/换图/缺失标记并清缩略图）。"""
    root = Path(root)
    folder = str(folder or "").strip()
    if not _valid_folder_name(folder):
        return {"folder": folder, "works": 0, "updated_images": 0}
    top = root / folder
    uid = int(folder) if folder.isdigit() else None
    per_pid: dict[int, dict[int, tuple[str, int, str, str, bool]]] = {}
    mtime_map: dict[int, int] = {}
    if top.is_dir():
        for p in _iter_artist_files(top):
            parsed = parse_name(p.name)
            if not parsed:
                continue
            pid, page, size, ext = parsed
            try:
                st = p.stat()
            except OSError:
                continue
            rel = _rel(root, p)
            is_new = bool(NEW_RE.match(p.name))
            pages_map = per_pid.setdefault(pid, {})
            prev = pages_map.get(page)
            if prev is None or _is_better_file(size, st.st_size, is_new, prev[2], prev[1], prev[4]):
                pages_map[page] = (rel, st.st_size, size, ext, is_new)
            mtime_map[pid] = max(mtime_map.get(pid, 0), int(st.st_mtime))

    updated_images = 0
    with _connect() as conn:
        if per_pid:
            conn.execute(
                "INSERT INTO library_artist(folder, uid, name, name_at) VALUES(?,?,?,0) "
                "ON CONFLICT(folder) DO UPDATE SET uid=COALESCE(excluded.uid, uid)",
                (folder, uid, ""),
            )
        for pid, page_map in per_pid.items():
            all_gif = bool(page_map) and all(v[3] == "gif" for v in page_map.values())
            row = conn.execute(
                "SELECT pid, folder, uid, illust_type, enriched_at, meta_source FROM library_work WHERE pid=?",
                (pid,),
            ).fetchone()
            if row is None:
                conn.execute(
                    "INSERT INTO library_work(pid, folder, uid, page_count, illust_type, downloaded_at) "
                    "VALUES(?,?,?,?,?,?)",
                    (pid, folder, uid, len(page_map), 2 if all_gif else 0, mtime_map.get(pid, int(time.time()))),
                )
            elif row["folder"] != folder or (uid is not None and row["uid"] is None):
                conn.execute(
                    "UPDATE library_work SET folder=?, uid=COALESCE(?, uid) WHERE pid=?",
                    (folder, uid, pid),
                )
            for page, (rel, nbytes, size, _ext, is_new) in page_map.items():
                hit = conn.execute(
                    "SELECT file, bytes, size, missing FROM library_image WHERE pid=? AND page=?",
                    (pid, page),
                ).fetchone()
                if hit is None or hit["missing"] or not (root / hit["file"]).exists() or (
                    hit["file"] == rel and int(hit["bytes"] or 0) != nbytes
                ) or _is_better_file(
                    size, nbytes, is_new, hit["size"], int(hit["bytes"] or 0),
                    bool(NEW_RE.match(Path(hit["file"]).name)),
                ):
                    w_px, h_px = _image_size(root / rel)
                    if hit is None:
                        conn.execute(
                            "INSERT INTO library_image(pid, page, file, bytes, size, missing, width, height) "
                            "VALUES(?,?,?,?,?,0,?,?)",
                            (pid, page, rel, nbytes, size, w_px, h_px),
                        )
                    else:
                        conn.execute(
                            "UPDATE library_image SET file=?, bytes=?, size=?, missing=0, width=?, height=?, md5='', phash='' "
                            "WHERE pid=? AND page=?",
                            (rel, nbytes, size, w_px, h_px, pid, page),
                        )
                    _invalidate_thumbs(pid, page)
                    updated_images += 1
            if (row is None) or (row["meta_source"] or "") != "manual":
                rescue_local_meta(root, pid, conn=conn)

        # 检查该画师原有记录里已消失的文件
        for r in conn.execute(
            "SELECT i.pid, i.page, i.file FROM library_image i "
            "JOIN library_work w ON w.pid=i.pid WHERE w.folder=?",
            (folder,),
        ).fetchall():
            pid, pg = int(r["pid"]), int(r["page"])
            if pid not in per_pid or pg not in per_pid[pid]:
                if not (root / r["file"]).exists():
                    conn.execute(
                        "UPDATE library_image SET missing=1 WHERE pid=? AND page=?", (pid, pg)
                    )
                    _invalidate_thumbs(pid, pg)
        conn.commit()
    return {"folder": folder, "works": len(per_pid), "updated_images": updated_images}


def _trash_or_unlink(root: Path, p: Path, mode: str, stamp: str) -> bool:
    """安全删除或移入 {root}/.trash/{stamp}/...（绝不越出 root）。"""
    if mode == "db_only":
        return False
    if not p.exists() or not _safe_under_path(root, p):
        return False
    if mode == "delete":
        try:
            if p.is_dir():
                shutil.rmtree(p)
            else:
                p.unlink()
            return True
        except OSError:
            return False
    # 默认 mode == "trash"
    try:
        rel = p.resolve().relative_to(Path(root).resolve())
    except ValueError:
        return False
    dst = Path(root) / ".trash" / stamp / rel
    dst.parent.mkdir(parents=True, exist_ok=True)
    if dst.exists():
        dst = dst.with_name(f"{dst.stem}_{int(time.time())}{dst.suffix}")
    try:
        p.replace(dst)
        return True
    except OSError:
        try:
            shutil.move(str(p), str(dst))
            return True
        except OSError:
            return False


def _prune_empty_artist_if_needed(conn, folder: str) -> None:
    if not folder:
        return
    left = conn.execute(
        f"SELECT COUNT(*) c FROM library_work w WHERE w.folder=? AND {_ACTIVE_WORK_COND}",
        (folder,),
    ).fetchone()["c"]
    if int(left or 0) == 0:
        conn.execute("DELETE FROM library_artist WHERE folder=?", (folder,))


def delete_page(root: Path, pid: int, page: int, mode: str = "trash") -> dict[str, Any] | None:
    """删除单个作品的指定页；若删完后已无存活页，则连带清理该作品记录。"""
    root = Path(root)
    pid, page = int(pid), int(page)
    mode = mode if mode in ("trash", "delete", "db_only") else "trash"
    stamp = time.strftime("%Y%m%d-%H%M%S")
    with _connect() as conn:
        w = conn.execute("SELECT folder FROM library_work WHERE pid=?", (pid,)).fetchone()
        img = conn.execute(
            "SELECT file FROM library_image WHERE pid=? AND page=?", (pid, page)
        ).fetchone()
        if not w or not img:
            return None
        folder = str(w["folder"] or "")
        moved_file = _trash_or_unlink(root, root / img["file"], mode, stamp)
        conn.execute("DELETE FROM library_image WHERE pid=? AND page=?", (pid, page))
        _invalidate_thumbs(pid, page)
        rem = conn.execute(
            "SELECT COUNT(*) c FROM library_image WHERE pid=? AND missing=0", (pid,)
        ).fetchone()["c"]
        work_removed = False
        if int(rem or 0) == 0:
            conn.execute("DELETE FROM library_external_ref WHERE pid=?", (pid,))
            conn.execute("DELETE FROM library_tag WHERE pid=?", (pid,))
            conn.execute("DELETE FROM library_image WHERE pid=?", (pid,))
            conn.execute("DELETE FROM library_work WHERE pid=?", (pid,))
            _prune_empty_artist_if_needed(conn, folder)
            work_removed = True
        conn.commit()
    return {
        "pid": pid, "page": page, "mode": mode,
        "file_removed": moved_file, "work_removed": work_removed,
    }


def delete_work(root: Path, pid: int, mode: str = "trash") -> dict[str, Any] | None:
    """删除单个作品（图片 + 伴生 txt + 缩略图 + DB 行）；默认移入 .trash。"""
    root = Path(root)
    pid = int(pid)
    mode = mode if mode in ("trash", "delete", "db_only") else "trash"
    stamp = time.strftime("%Y%m%d-%H%M%S")
    with _connect() as conn:
        w = conn.execute("SELECT folder FROM library_work WHERE pid=?", (pid,)).fetchone()
        if not w:
            return None
        folder = str(w["folder"] or "")
        imgs = conn.execute("SELECT file FROM library_image WHERE pid=?", (pid,)).fetchall()
        files_removed = 0
        touched_dirs: set[Path] = set()
        for r in imgs:
            fp = root / r["file"]
            touched_dirs.add(fp.parent)
            if _trash_or_unlink(root, fp, mode, stamp):
                files_removed += 1
        # 一并处理同目录下的伴生 txt（{pid}*.txt）及该目录下同一 pid 残留文件
        if _valid_folder_name(folder) and (root / folder).is_dir():
            touched_dirs.add(root / folder)
        if mode != "db_only":
            pat_txt = re.compile(rf"^{pid}(?![0-9]).*\.txt$", re.I)
            for d in touched_dirs:
                if not d.is_dir() or not _safe_under_path(root, d):
                    continue
                for f in list(d.iterdir()):
                    if not f.is_file():
                        continue
                    parsed = parse_name(f.name)
                    if (parsed and parsed[0] == pid) or pat_txt.match(f.name):
                        if _trash_or_unlink(root, f, mode, stamp):
                            files_removed += 1
            # 清理变空的子目录（保留画师顶层目录，由用户决定是否删画师）
            artist_top = (root / folder).resolve() if _valid_folder_name(folder) else None
            for d in sorted(touched_dirs, key=lambda x: len(x.parts), reverse=True):
                if artist_top and d.resolve() != artist_top and _safe_under_path(root, d):
                    try:
                        d.rmdir()
                    except OSError:
                        pass

        conn.execute("DELETE FROM library_external_ref WHERE pid=?", (pid,))
        conn.execute("DELETE FROM library_tag WHERE pid=?", (pid,))
        conn.execute("DELETE FROM library_image WHERE pid=?", (pid,))
        conn.execute("DELETE FROM library_work WHERE pid=?", (pid,))
        _prune_empty_artist_if_needed(conn, folder)
        conn.commit()
    _invalidate_thumbs(pid)
    return {"pid": pid, "mode": mode, "files_removed": files_removed}


def delete_works_batch(root: Path, pids: list[int], mode: str = "trash") -> dict[str, Any]:
    removed_works = 0
    removed_files = 0
    for pid in pids:
        try:
            res = delete_work(root, int(pid), mode=mode)
        except (TypeError, ValueError):
            continue
        if res:
            removed_works += 1
            removed_files += int(res.get("files_removed") or 0)
    return {"works_removed": removed_works, "files_removed": removed_files, "mode": mode}


def batch_edit_works(
    pids: list[int],
    *,
    add_tags: list[str] | None = None,
    remove_tags: list[str] | None = None,
    xrestrict: Any = ...,
    ai_type: Any = ...,
    source_status: str | None = None,
) -> dict[str, Any]:
    """批量修改多个作品标签与分级/AI/状态，并标记 meta_source='manual'。"""
    clean_pids = []
    for p in pids:
        try:
            v = int(p)
            if v > 0:
                clean_pids.append(v)
        except (TypeError, ValueError):
            pass
    if not clean_pids:
        return {"updated": 0}
    add_list = _extract_tag_names(add_tags or [])
    rem_set = set(_extract_tag_names(remove_tags or []))
    updated = 0
    with _connect() as conn:
        for pid in clean_pids:
            row = conn.execute("SELECT pid, tags FROM library_work WHERE pid=?", (pid,)).fetchone()
            if not row:
                continue
            sets = ["meta_source='manual'"]
            args: list[Any] = []
            if add_list or rem_set:
                cur_tags = _extract_tag_names(row["tags"])
                merged = [t for t in cur_tags if t not in rem_set]
                for t in add_list:
                    if t not in merged:
                        merged.append(t)
                sets.append("tags=?")
                args.append(json.dumps(merged, ensure_ascii=False))
                _sync_tags(conn, pid, merged, source="manual", preserve_existing=True)
            if xrestrict is not ...:
                if xrestrict is None or xrestrict == "":
                    sets.append("xrestrict=NULL")
                else:
                    sets.append("xrestrict=?")
                    args.append(max(0, min(2, int(xrestrict))))
            if ai_type is not ...:
                if ai_type is None or ai_type == "":
                    sets.append("ai_type=NULL")
                else:
                    val = 2 if int(ai_type) >= 2 else (1 if int(ai_type) == 1 else 0)
                    sets.append("ai_type=?")
                    args.append(val)
            if source_status and source_status in ("unknown", "ok", "deleted", "private"):
                sets.append("source_status=?")
                args.append(source_status)
            args.append(pid)
            conn.execute(f"UPDATE library_work SET {', '.join(sets)} WHERE pid=?", args)
            updated += 1
        conn.commit()
    return {"updated": updated}


def delete_artist(root: Path, folder: str, mode: str = "trash") -> dict[str, Any] | None:
    """删除整个画师目录与库内全部关联作品；仅限 root 下单层非隐藏目录。"""
    root = Path(root)
    folder = str(folder or "").strip()
    if not _valid_folder_name(folder):
        return None
    mode = mode if mode in ("trash", "delete", "db_only") else "trash"
    stamp = time.strftime("%Y%m%d-%H%M%S")
    with _connect() as conn:
        pids = [
            int(r["pid"])
            for r in conn.execute("SELECT pid FROM library_work WHERE folder=?", (folder,)).fetchall()
        ]
        had_artist = conn.execute("SELECT 1 FROM library_artist WHERE folder=?", (folder,)).fetchone() is not None
        top = root / folder
        if not pids and not had_artist and not top.is_dir():
            return None
        for pid in pids:
            conn.execute("DELETE FROM library_external_ref WHERE pid=?", (pid,))
            conn.execute("DELETE FROM library_tag WHERE pid=?", (pid,))
            conn.execute("DELETE FROM library_image WHERE pid=?", (pid,))
            conn.execute("DELETE FROM library_work WHERE pid=?", (pid,))
            _invalidate_thumbs(pid)
        conn.execute("DELETE FROM library_artist WHERE folder=?", (folder,))
        conn.commit()
    dir_removed = _trash_or_unlink(root, top, mode, stamp) if top.exists() else False
    return {"folder": folder, "works_removed": len(pids), "dir_removed": dir_removed, "mode": mode}


def trash_stats(root: Path) -> dict[str, int]:
    tdir = Path(root) / ".trash"
    if not tdir.is_dir():
        return {"files": 0, "bytes": 0}
    files = 0
    total_bytes = 0
    for p in tdir.rglob("*"):
        if p.is_file():
            files += 1
            try:
                total_bytes += p.stat().st_size
            except OSError:
                pass
    return {"files": files, "bytes": total_bytes}


def empty_trash(root: Path) -> dict[str, int]:
    root = Path(root)
    tdir = root / ".trash"
    if not tdir.is_dir() or not _safe_under_path(root, tdir):
        return {"files": 0, "bytes": 0}
    st = trash_stats(root)
    try:
        shutil.rmtree(tdir)
    except OSError:
        pass
    return st
