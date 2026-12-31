# -*- coding: utf-8 -*-
"""外部图库双词库（Danbooru + Yande.re）SQLite 标签翻译、补全与反查引擎。

独立维护 booru_tags.db（WAL 模式），不写入 pixiv_watch.db。
"""
from __future__ import annotations

from contextlib import contextmanager
import csv
import json
import re
import sqlite3
import time
from pathlib import Path
from typing import Any, Iterable, Iterator

SCHEMA_VERSION = "1"

_TYPE_ID_TO_CATEGORY: dict[str, str] = {
    "0": "general",
    "1": "artist",
    "3": "copyright",
    "4": "character",
    "5": "meta",
    "6": "meta",
}

_VALID_CATEGORIES: frozenset[str] = frozenset(
    {"general", "artist", "copyright", "character", "meta", "circle", "faults"}
)

_ALIAS_SPLIT_RE = re.compile(r"[,|]")
_YANDERE_SITES: frozenset[str] = frozenset({"yandere", "konachan"})

_SCHEMA_SQL = """
CREATE TABLE IF NOT EXISTS meta (
    k TEXT PRIMARY KEY,
    v TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS tag_entry (
    scope    TEXT NOT NULL,
    name     TEXT NOT NULL,
    category TEXT NOT NULL DEFAULT 'general',
    count    INTEGER NOT NULL DEFAULT 0,
    zh_name  TEXT NOT NULL DEFAULT '',
    class1   TEXT NOT NULL DEFAULT '',
    class2   TEXT NOT NULL DEFAULT '',
    PRIMARY KEY (scope, name)
);

CREATE TABLE IF NOT EXISTS tag_alias (
    alias_lower TEXT NOT NULL,
    scope       TEXT NOT NULL,
    name        TEXT NOT NULL,
    priority    INTEGER NOT NULL DEFAULT 1,
    count       INTEGER NOT NULL DEFAULT 0
);
"""

_INDEX_SQL = (
    "CREATE INDEX IF NOT EXISTS idx_tag_alias_lookup ON tag_alias(alias_lower, scope, priority DESC, count DESC)",
    "CREATE INDEX IF NOT EXISTS idx_tag_entry_scope_count ON tag_entry(scope, count DESC)",
    "CREATE INDEX IF NOT EXISTS idx_tag_entry_name_nocase ON tag_entry(scope, name COLLATE NOCASE, count DESC)",
)


def default_tag_db_path(base_dir: Path | str | None = None) -> Path:
    """返回默认 booru_tags.db 路径（默认位于工作区根目录）。"""
    root = Path(base_dir) if base_dir is not None else Path(__file__).resolve().parents[1]
    return root / "booru_tags.db"


def _default_csv_paths(base_dir: Path | str | None = None) -> dict[str, Path]:
    root = Path(base_dir) if base_dir is not None else Path(__file__).resolve().parents[1]
    return {
        "danbooru": root / "data" / "danbooru_tags.csv",
        "yandere": root / "data" / "yande_tags.csv",
    }


def _resolve_csv_paths(csv_paths: dict[str, Path | str] | None = None) -> dict[str, Path]:
    paths = _default_csv_paths()
    if isinstance(csv_paths, dict):
        for scope_key in ("danbooru", "yandere"):
            val = csv_paths.get(scope_key)
            if val is not None and str(val).strip():
                paths[scope_key] = Path(str(val).strip())
    return paths


def _site_scopes(site: str) -> tuple[str, str]:
    s = (site or "danbooru").strip().lower()
    if s in _YANDERE_SITES:
        return ("yandere", "danbooru")
    return ("danbooru", "yandere")


def _connect(db_path: Path, *, read_only: bool = False) -> sqlite3.Connection:
    if read_only:
        conn = sqlite3.connect(f"{db_path.resolve().as_uri()}?mode=ro", uri=True, timeout=30)
    else:
        db_path.parent.mkdir(parents=True, exist_ok=True)
        conn = sqlite3.connect(str(db_path), timeout=30)
        conn.execute("PRAGMA journal_mode=WAL")
        conn.execute("PRAGMA synchronous=NORMAL")
    conn.execute("PRAGMA busy_timeout=30000")
    conn.row_factory = sqlite3.Row
    return conn


@contextmanager
def _open_conn(db_path: Path, *, read_only: bool = False) -> Iterator[sqlite3.Connection]:
    conn = _connect(db_path, read_only=read_only)
    try:
        yield conn
    except Exception:
        if not read_only:
            try:
                conn.rollback()
            except sqlite3.DatabaseError:
                pass
        raise
    finally:
        conn.close()


def _detect_encoding(path: Path) -> str:
    """探测 CSV 文件编码（按 utf-8-sig -> utf-8 -> gb18030 顺序）。"""
    sample = path.read_bytes()[:131072]
    if sample.startswith(b"\xef\xbb\xbf"):
        try:
            sample.decode("utf-8-sig")
            return "utf-8-sig"
        except UnicodeDecodeError:
            pass
    for enc in ("utf-8", "gb18030"):
        try:
            sample.decode(enc)
            return enc
        except UnicodeDecodeError:
            continue
    return "gb18030"


def _file_signature(path: Path) -> dict[str, Any]:
    if not path.exists() or not path.is_file():
        return {"path": str(path), "exists": False, "mtime_ns": 0, "size": 0}
    st = path.stat()
    return {
        "path": str(path.resolve()),
        "exists": True,
        "mtime_ns": int(st.st_mtime_ns),
        "size": int(st.st_size),
    }


def _safe_int(val: Any) -> int:
    if val is None:
        return 0
    s = str(val).strip()
    if not s:
        return 0
    try:
        return int(float(s))
    except (TypeError, ValueError):
        return 0


def _norm_category(type_str: str = "", type_id: str = "") -> str:
    t = (type_str or "").strip().lower()
    if t in _VALID_CATEGORIES:
        return t
    return _TYPE_ID_TO_CATEGORY.get((type_id or "").strip(), "general")


def _parse_danbooru_csv(path: Path) -> tuple[list[tuple[Any, ...]], list[tuple[Any, ...]]]:
    entries: dict[str, tuple[Any, ...]] = {}
    aliases: list[tuple[Any, ...]] = []
    if not path.exists() or not path.is_file():
        return ([], [])

    enc = _detect_encoding(path)
    with open(path, "r", encoding=enc, errors="replace", newline="") as fp:
        reader = csv.DictReader(fp)
        for row in reader:
            name = (row.get("English_name") or "").strip()
            if not name:
                continue
            name_low = name.lower()
            category = _norm_category(type_id=row.get("type_id") or "")
            count = _safe_int(row.get("trend"))
            zh_raw = (row.get("Chinese_name") or "").strip()
            class1 = (row.get("class1") or "").strip()
            class2 = (row.get("class2") or "").strip()

            prev = entries.get(name)
            if prev is None or count >= prev[3]:
                entries[name] = ("danbooru", name, category, count, zh_raw, class1, class2)

            seen_alias: set[str] = set()
            if zh_raw:
                for part in zh_raw.split("|"):
                    a = part.strip().lower()
                    if a and a != name_low and a not in seen_alias:
                        seen_alias.add(a)
                        aliases.append((a, "danbooru", name, 3, count))

            raw_aliases = (row.get("aliases") or "").strip()
            if raw_aliases:
                for part in _ALIAS_SPLIT_RE.split(raw_aliases):
                    a = part.strip().lower()
                    if a and a != name_low and a not in seen_alias:
                        seen_alias.add(a)
                        aliases.append((a, "danbooru", name, 2, count))

    return (list(entries.values()), aliases)


def _parse_yandere_csv(path: Path) -> tuple[list[tuple[Any, ...]], list[tuple[Any, ...]]]:
    entries: dict[str, tuple[Any, ...]] = {}
    aliases: list[tuple[Any, ...]] = []
    if not path.exists() or not path.is_file():
        return ([], [])

    enc = _detect_encoding(path)
    with open(path, "r", encoding=enc, errors="replace", newline="") as fp:
        reader = csv.DictReader(fp)
        for row in reader:
            name = (row.get("name") or "").strip()
            if not name:
                continue
            name_low = name.lower()
            category = _norm_category(
                type_str=row.get("type") or "",
                type_id=row.get("type_id") or "",
            )
            count = _safe_int(row.get("count"))

            alias_vals: list[str] = []
            seen_alias: set[str] = set()
            for col in ("aliases1", "aliases2", "aliases3", "aliases4", "aliases5"):
                raw_val = (row.get(col) or "").strip()
                if not raw_val:
                    continue
                for part in raw_val.split("|"):
                    cleaned = part.strip()
                    if not cleaned:
                        continue
                    if cleaned not in alias_vals:
                        alias_vals.append(cleaned)
                    a = cleaned.lower()
                    if a != name_low and a not in seen_alias:
                        seen_alias.add(a)
                        aliases.append((a, "yandere", name, 2, count))

            zh_name = "|".join(alias_vals)
            prev = entries.get(name)
            if prev is None or count >= prev[3]:
                entries[name] = ("yandere", name, category, count, zh_name, "", "")

    return (list(entries.values()), aliases)


def _is_db_fresh(db_path: Path, sources: dict[str, Path]) -> bool:
    if not db_path.exists() or not db_path.is_file():
        return False
    try:
        with _open_conn(db_path, read_only=True) as conn:
            meta = {
                r["k"]: r["v"]
                for r in conn.execute("SELECT k, v FROM meta").fetchall()
            }
            if meta.get("schema_version") != SCHEMA_VERSION:
                return False
            for scope_key, csv_path in sources.items():
                expected = _file_signature(csv_path)
                stored_raw = meta.get(f"src:{scope_key}")
                if not stored_raw:
                    return False
                try:
                    stored = json.loads(stored_raw)
                except ValueError:
                    return False
                if stored != expected:
                    return False
            return True
    except sqlite3.DatabaseError:
        return False


def rebuild_tag_db(
    db_path: Path | str | None = None,
    csv_paths: dict[str, Path | str] | None = None,
) -> dict[str, Any]:
    """从 CSV 全量重建独立 SQLite 标签词库（单事务批量写入 + 后置建索引）。"""
    target = Path(db_path) if db_path is not None else default_tag_db_path()
    sources = _resolve_csv_paths(csv_paths)

    dan_entries, dan_aliases = _parse_danbooru_csv(sources["danbooru"])
    yan_entries, yan_aliases = _parse_yandere_csv(sources["yandere"])

    all_entries = dan_entries + yan_entries
    all_aliases = dan_aliases + yan_aliases
    now_ts = int(time.time())

    with _open_conn(target) as conn:
        conn.executescript(_SCHEMA_SQL)
        conn.execute("BEGIN IMMEDIATE")
        conn.execute("DROP INDEX IF EXISTS idx_tag_alias_lookup")
        conn.execute("DROP INDEX IF EXISTS idx_tag_entry_scope_count")
        conn.execute("DROP INDEX IF EXISTS idx_tag_entry_name_nocase")
        conn.execute("DELETE FROM tag_alias")
        conn.execute("DELETE FROM tag_entry")
        conn.execute("DELETE FROM meta")

        if all_entries:
            conn.executemany(
                "INSERT OR REPLACE INTO tag_entry(scope, name, category, count, zh_name, class1, class2) "
                "VALUES(?, ?, ?, ?, ?, ?, ?)",
                all_entries,
            )
        if all_aliases:
            conn.executemany(
                "INSERT INTO tag_alias(alias_lower, scope, name, priority, count) "
                "VALUES(?, ?, ?, ?, ?)",
                all_aliases,
            )

        meta_rows = [
            ("schema_version", SCHEMA_VERSION),
            ("built_at", str(now_ts)),
            ("src:danbooru", json.dumps(_file_signature(sources["danbooru"]), ensure_ascii=False)),
            ("src:yandere", json.dumps(_file_signature(sources["yandere"]), ensure_ascii=False)),
            ("entry_count", str(len(all_entries))),
            ("alias_count", str(len(all_aliases))),
        ]
        conn.executemany("INSERT OR REPLACE INTO meta(k, v) VALUES(?, ?)", meta_rows)

        for ddl in _INDEX_SQL:
            conn.execute(ddl)
        conn.commit()

    return {
        "db_path": str(target),
        "built_at": now_ts,
        "entries": len(all_entries),
        "aliases": len(all_aliases),
        "danbooru_entries": len(dan_entries),
        "yandere_entries": len(yan_entries),
    }


def ensure_tag_db(
    db_path: Path | str | None = None,
    csv_paths: dict[str, Path | str] | None = None,
) -> Path:
    """确保词库存在且与源 CSV（路径/mtime/size）同步，不一致时自动重建。"""
    target = Path(db_path) if db_path is not None else default_tag_db_path()
    sources = _resolve_csv_paths(csv_paths)
    if not _is_db_fresh(target, sources):
        rebuild_tag_db(db_path=target, csv_paths=sources)
    return target


def tag_db_stats(
    db_path: Path | str | None = None,
    csv_paths: dict[str, Path | str] | None = None,
) -> dict[str, Any]:
    """返回词库统计信息与源 CSV 新鲜度状态。"""
    target = Path(db_path) if db_path is not None else default_tag_db_path()
    sources = _resolve_csv_paths(csv_paths)
    if not target.exists() or not target.is_file():
        return {
            "exists": False,
            "db_path": str(target),
            "stale": True,
            "entries": 0,
            "aliases": 0,
            "by_scope": {},
            "built_at": 0,
        }
    stale = not _is_db_fresh(target, sources)
    try:
        with _open_conn(target, read_only=True) as conn:
            meta = {r["k"]: r["v"] for r in conn.execute("SELECT k, v FROM meta").fetchall()}
            by_scope: dict[str, dict[str, int]] = {}
            for r in conn.execute("SELECT scope, COUNT(*) AS cnt FROM tag_entry GROUP BY scope"):
                by_scope.setdefault(r["scope"], {})["entries"] = int(r["cnt"])
            for r in conn.execute("SELECT scope, COUNT(*) AS cnt FROM tag_alias GROUP BY scope"):
                by_scope.setdefault(r["scope"], {})["aliases"] = int(r["cnt"])
            total_entries = sum(v.get("entries", 0) for v in by_scope.values())
            total_aliases = sum(v.get("aliases", 0) for v in by_scope.values())
            return {
                "exists": True,
                "db_path": str(target),
                "stale": stale,
                "entries": total_entries,
                "aliases": total_aliases,
                "by_scope": by_scope,
                "built_at": _safe_int(meta.get("built_at")),
                "schema_version": meta.get("schema_version", ""),
            }
    except sqlite3.DatabaseError:
        return {
            "exists": False,
            "db_path": str(target),
            "stale": True,
            "entries": 0,
            "aliases": 0,
            "by_scope": {},
            "built_at": 0,
        }


def translate_query(
    query: str,
    site: str = "danbooru",
    *,
    sugar_map: dict[str, str] | None = None,
    db_path: Path | str | None = None,
) -> tuple[list[str], bool]:
    """将用户输入检索词分词并翻译为目标站点英文标签。

    - 保护 `-tag` 负向词前缀（仅翻译词干）；
    - 跳过含 `:` 的元标签（rating:/score:/order:/id:/md5:/pixiv:/source: 等）；
    - 优先命中 sugar_map（大小写不敏感）覆写噪点词；
    - 再按站点主/备作用域查 tag_alias（严格按 priority DESC, count DESC 消歧）；
    - 未命中保留原词；返回 (tokens, changed)。
    """
    raw_tokens = [t for t in (query or "").split() if t.strip()]
    if not raw_tokens:
        return ([], False)

    sugar_ci: dict[str, str] = {}
    if isinstance(sugar_map, dict):
        for k, v in sugar_map.items():
            kk = str(k or "").strip().lower()
            vv = str(v or "").strip()
            if kk and vv:
                sugar_ci[kk] = vv

    primary_scope, fallback_scope = _site_scopes(site)
    target_db = Path(db_path) if db_path is not None else default_tag_db_path()
    conn: sqlite3.Connection | None = None
    if target_db.exists() and target_db.is_file():
        try:
            conn = _connect(target_db, read_only=True)
        except sqlite3.DatabaseError:
            conn = None

    out: list[str] = []
    changed = False
    try:
        for tok in raw_tokens:
            if tok.startswith("-") and len(tok) > 1:
                neg = "-"
                stem = tok[1:]
            else:
                neg = ""
                stem = tok

            # 元标签原样保留
            if ":" in stem:
                out.append(tok)
                continue

            stem_low = stem.lower()
            if stem_low in sugar_ci:
                mapped = sugar_ci[stem_low]
                mapped_parts = mapped.split()
                if len(mapped_parts) > 1:
                    for mp in mapped_parts:
                        out.append(f"{neg}{mp}" if neg and not mp.startswith("-") else mp)
                else:
                    out.append(f"{neg}{mapped}")
                if mapped != stem:
                    changed = True
                continue

            translated: str | None = None
            if conn is not None:
                for scope in (primary_scope, fallback_scope):
                    row = conn.execute(
                        "SELECT name FROM tag_alias "
                        "WHERE alias_lower = ? AND scope = ? "
                        "ORDER BY priority DESC, count DESC LIMIT 1",
                        (stem_low, scope),
                    ).fetchone()
                    if row is not None:
                        translated = str(row["name"])
                        break

            if translated:
                out.append(f"{neg}{translated}")
                if translated != stem:
                    changed = True
            else:
                out.append(tok)
    finally:
        if conn is not None:
            conn.close()

    return (out, changed)


def _escape_like(text: str) -> str:
    return text.replace("\\", "\\\\").replace("%", "\\%").replace("_", "\\_")


def suggest_tags(
    token: str,
    site: str = "danbooru",
    *,
    limit: int = 5,
    db_path: Path | str | None = None,
) -> list[dict[str, Any]]:
    """基于 SQLite 前缀 + 子串索引按热度排序返回候选标签建议（绝不使用全表 difflib）。"""
    tok = (token or "").strip()
    if tok.startswith("-") and len(tok) > 1:
        tok = tok[1:]
    tok_low = tok.lower()
    cap = max(1, min(int(limit), 50))
    if not tok_low or ":" in tok_low:
        return []

    target_db = Path(db_path) if db_path is not None else default_tag_db_path()
    if not target_db.exists() or not target_db.is_file():
        return []

    primary_scope, fallback_scope = _site_scopes(site)
    escaped = _escape_like(tok_low)
    prefix_pat = f"{escaped}%"
    substr_pat = f"%{escaped}%"

    results: list[dict[str, Any]] = []
    seen_names: set[str] = set()

    def _add_entry(row: sqlite3.Row) -> None:
        name = str(row["name"])
        if name in seen_names:
            return
        seen_names.add(name)
        results.append(
            {
                "name": name,
                "category": str(row["category"] or "general"),
                "count": int(row["count"] or 0),
                "zh_name": str(row["zh_name"] or ""),
                "scope": str(row["scope"] or ""),
            }
        )

    try:
        with _open_conn(target_db, read_only=True) as conn:
            # 1) 前缀命中（先主作用域后回退作用域：英文名 + 别名）
            for scope in (primary_scope, fallback_scope):
                if len(results) >= cap:
                    break
                need = cap - len(results)
                rows = conn.execute(
                    "SELECT scope, name, category, count, zh_name FROM tag_entry "
                    "WHERE scope = ? AND name LIKE ? ESCAPE '\\' "
                    "ORDER BY count DESC LIMIT ?",
                    (scope, prefix_pat, need * 2),
                ).fetchall()
                for r in rows:
                    _add_entry(r)
                    if len(results) >= cap:
                        break

                if len(results) >= cap:
                    break
                alias_rows = conn.execute(
                    "SELECT e.scope, e.name, e.category, e.count, e.zh_name "
                    "FROM tag_alias a "
                    "JOIN tag_entry e ON e.scope = a.scope AND e.name = a.name "
                    "WHERE a.scope = ? AND a.alias_lower LIKE ? ESCAPE '\\' "
                    "ORDER BY a.priority DESC, a.count DESC LIMIT ?",
                    (scope, prefix_pat, cap * 3),
                ).fetchall()
                for r in alias_rows:
                    _add_entry(r)
                    if len(results) >= cap:
                        break

            # 2) 不足 limit 时补充子串命中
            if len(results) < cap:
                for scope in (primary_scope, fallback_scope):
                    if len(results) >= cap:
                        break
                    rows = conn.execute(
                        "SELECT scope, name, category, count, zh_name FROM tag_entry "
                        "WHERE scope = ? AND name LIKE ? ESCAPE '\\' "
                        "ORDER BY count DESC LIMIT ?",
                        (scope, substr_pat, cap * 2),
                    ).fetchall()
                    for r in rows:
                        _add_entry(r)
                        if len(results) >= cap:
                            break

                    if len(results) >= cap:
                        break
                    alias_rows = conn.execute(
                        "SELECT e.scope, e.name, e.category, e.count, e.zh_name "
                        "FROM tag_alias a "
                        "JOIN tag_entry e ON e.scope = a.scope AND e.name = a.name "
                        "WHERE a.scope = ? AND a.alias_lower LIKE ? ESCAPE '\\' "
                        "ORDER BY a.priority DESC, a.count DESC LIMIT ?",
                        (scope, substr_pat, cap * 3),
                    ).fetchall()
                    for r in alias_rows:
                        _add_entry(r)
                        if len(results) >= cap:
                            break
    except sqlite3.DatabaseError:
        return []

    return results[:cap]


def lookup_zh_names(
    tags: Iterable[str],
    site: str = "danbooru",
    *,
    db_path: Path | str | None = None,
) -> dict[str, dict[str, Any]]:
    """批量查询英文标签对应的中文名与分类；词库不存在时优雅返回 {}。"""
    clean_tags: list[str] = []
    seen: set[str] = set()
    for t in tags or ():
        s = str(t or "").strip()
        if s and s not in seen:
            seen.add(s)
            clean_tags.append(s)
    if not clean_tags:
        return {}

    target_db = Path(db_path) if db_path is not None else default_tag_db_path()
    if not target_db.exists() or not target_db.is_file():
        return {}

    primary_scope, fallback_scope = _site_scopes(site)
    out: dict[str, dict[str, Any]] = {}
    remaining = list(clean_tags)

    try:
        with _open_conn(target_db, read_only=True) as conn:
            for scope in (primary_scope, fallback_scope):
                if not remaining:
                    break
                next_remaining: list[str] = []
                # 分批 IN 查询（SQLite 参数上限保护）
                for idx in range(0, len(remaining), 400):
                    chunk = remaining[idx : idx + 400]
                    placeholders = ",".join("?" for _ in chunk)
                    rows = conn.execute(
                        f"SELECT name, category, count, zh_name, class1, class2, scope "
                        f"FROM tag_entry WHERE scope = ? AND name IN ({placeholders})",
                        [scope, *chunk],
                    ).fetchall()
                    found_map = {str(r["name"]): r for r in rows}
                    for tag in chunk:
                        r = found_map.get(tag)
                        if r is not None:
                            out[tag] = {
                                "zh_name": str(r["zh_name"] or ""),
                                "category": str(r["category"] or "general"),
                                "count": int(r["count"] or 0),
                                "class1": str(r["class1"] or ""),
                                "class2": str(r["class2"] or ""),
                                "scope": str(r["scope"] or scope),
                            }
                        else:
                            next_remaining.append(tag)
                remaining = next_remaining
    except sqlite3.DatabaseError:
        return {}

    return out
