"""旧目录迁移：画师名目录 → uid 目录。

- 先 dry-run 出计划，再执行；逐文件写日志，中断可重跑。
- 递归迁移子目录文件；文件冲突一律 `_dup{n}`，绝不删源。
- 迁移/回滚都同步精确更新库里的 folder 与 file 前缀（merge 回滚不误伤目标原有作品）。
"""
from __future__ import annotations

import json
import re
import time
from pathlib import Path
from typing import Any

import piext_library as lib
import pixiv_watch as pw

PLAN_DIR = Path(__file__).resolve().parent / "docs" / "migrations"


def _iter_files_recursive(d: Path) -> list[Path]:
    out: list[Path] = []
    try:
        for p in sorted(d.rglob("*")):
            if not p.is_file():
                continue
            try:
                rel = p.relative_to(d)
            except ValueError:
                continue
            if any(part.startswith(".") for part in rel.parts[:-1]):
                continue
            out.append(p)
    except OSError:
        pass
    return out


def _pids_in_dir(d: Path) -> set[int]:
    out: set[int] = set()
    for p in _iter_files_recursive(d):
        parsed = lib.parse_name(p.name)
        if parsed:
            out.add(parsed[0])
    return out


def _uid_map_for_pids(pids: set[int]) -> dict[int, int]:
    """pid → userId，合并 work_cache 与 library_work.uid（分批查，防 SQLite 变量上限）。"""
    if not pids:
        return {}
    out: dict[int, int] = {}
    pid_list = sorted(pids)
    with pw.db_connect() as conn:
        for i in range(0, len(pid_list), 500):
            batch = pid_list[i:i + 500]
            marks = ",".join("?" * len(batch))
            try:
                for r in conn.execute(
                    f"SELECT pid, uid FROM library_work WHERE uid IS NOT NULL AND pid IN ({marks})",
                    tuple(batch),
                ).fetchall():
                    uid = int(r["uid"] or 0)
                    if uid > 0:
                        out[int(r["pid"])] = uid
            except Exception:  # noqa: BLE001
                pass
            rows = conn.execute(
                f"SELECT pid, data FROM work_cache WHERE pid IN ({marks})", tuple(batch)
            ).fetchall()
            for r in rows:
                pid = int(r["pid"])
                if pid in out:
                    continue
                try:
                    d = json.loads(r["data"])
                    uid = int(d.get("userId") or 0)
                except (ValueError, TypeError):
                    continue
                if uid > 0:
                    out[pid] = uid
    return out


def _clean(name: str) -> str:
    return re.sub(r'[\\/:*?"<>|]', "_", (name or "").strip())[:80]


def _name_uid_map() -> dict[str, set[int]]:
    """画师名 → uid 集合（sub / pending / work_cache / library_artist 并集）。

    原始名与清洗后的目录名都入索引，避免非法路径字符被替换成 `_` 后对不上。
    """
    m: dict[str, set[int]] = {}

    def add(name: Any, uid: Any) -> None:
        raw = str(name or "").strip()
        try:
            u = int(uid or 0)
        except (TypeError, ValueError):
            return
        if raw and u > 0:
            m.setdefault(raw, set()).add(u)
            cleaned = _clean(raw)
            if cleaned and cleaned != raw:
                m.setdefault(cleaned, set()).add(u)

    with pw.db_connect() as conn:
        for r in conn.execute("SELECT code, name FROM sub WHERE kind='user'").fetchall():
            add(r["name"], r["code"])
        try:
            for r in conn.execute("SELECT user_id, user_name FROM pending").fetchall():
                add(r["user_name"], r["user_id"])
        except Exception:  # noqa: BLE001
            pass
        try:
            for r in conn.execute(
                "SELECT uid, name FROM library_artist WHERE uid IS NOT NULL AND name<>''"
            ).fetchall():
                add(r["name"], r["uid"])
        except Exception:  # noqa: BLE001
            pass
        for r in conn.execute("SELECT data FROM work_cache").fetchall():
            try:
                d = json.loads(r["data"])
            except ValueError:
                continue
            add(d.get("userName"), d.get("userId"))
    return m


def _artist_display_names() -> dict[int, str]:
    """uid → 画师名，方便预演表展示目标目录对应哪位画师。"""
    names: dict[int, str] = {}
    with pw.db_connect() as conn:
        for sql in (
            "SELECT uid, name FROM library_artist WHERE uid IS NOT NULL AND name<>''",
            "SELECT CAST(code AS INTEGER) AS uid, name FROM sub WHERE kind='user' AND name<>''",
        ):
            try:
                for r in conn.execute(sql).fetchall():
                    u = int(r["uid"] or 0)
                    if u > 0 and u not in names:
                        names[u] = str(r["name"]).strip()
            except Exception:  # noqa: BLE001
                pass
        for r in conn.execute("SELECT data FROM work_cache").fetchall():
            try:
                d = json.loads(r["data"])
                u = int(d.get("userId") or 0)
                n = str(d.get("userName") or "").strip()
            except (ValueError, TypeError):
                continue
            if u > 0 and n and u not in names:
                names[u] = n
    return names


def _artist_flags_map() -> dict[str, dict[str, Any]]:
    """读取 library_artist 的 status 与 skip_migrate 标记。"""
    out: dict[str, dict[str, Any]] = {}
    try:
        with pw.db_connect() as conn:
            for r in conn.execute(
                "SELECT folder, COALESCE(status,'ok') AS status, COALESCE(skip_migrate,0) AS skip_migrate "
                "FROM library_artist"
            ).fetchall():
                out[str(r["folder"])] = {
                    "status": str(r["status"] or "ok"),
                    "skip_migrate": bool(r["skip_migrate"]),
                }
    except Exception:  # noqa: BLE001
        pass
    return out


def make_plan(root: Path, overrides: dict[str, Any] | None = None) -> dict[str, Any]:
    root = Path(root)
    clean_ov: dict[str, int] = {}
    if isinstance(overrides, dict):
        for k, v in overrides.items():
            key = str(k or "").strip()
            try:
                u = int(v)
            except (TypeError, ValueError):
                continue
            if key and u > 0:
                clean_ov[key] = u

    name_map = _name_uid_map()
    uid_names = _artist_display_names()
    flags_map = _artist_flags_map()
    items: list[dict[str, Any]] = []
    ambiguous: list[dict[str, Any]] = []
    unresolved: list[dict[str, Any]] = []
    kept: list[dict[str, Any]] = []

    for d in sorted(root.iterdir()) if root.is_dir() else []:
        if not d.is_dir() or d.name.startswith("."):
            continue
        files = _iter_files_recursive(d)
        subdirs = sum(1 for x in d.iterdir() if x.is_dir() and not x.name.startswith("."))
        total_bytes = 0
        for p in files:
            try:
                total_bytes += p.stat().st_size
            except OSError:
                pass
        if d.name.isdigit():
            uid = int(d.name)
            source = "digit"
        elif d.name in clean_ov:
            uid = clean_ov[d.name]
            source = "manual"
        else:
            pids = _pids_in_dir(d)
            uid_hits = _uid_map_for_pids(pids)
            votes: dict[int, int] = {}
            for uid_v in uid_hits.values():
                votes[uid_v] = votes.get(uid_v, 0) + 1
            known = sum(votes.values())
            min_samples = min(3, len(pids)) if pids else 1
            if votes and known >= min_samples:
                top_uid = max(votes, key=votes.get)
                ratio = votes[top_uid] / known
                if ratio >= 0.8:
                    uid = top_uid
                    source = "cache"
                else:
                    ambiguous.append({
                        "from": d.name,
                        "candidates": sorted(votes.keys()),
                        "files": len(files),
                        "reason": f"目录内混有多个画师（{votes}）",
                    })
                    continue
            else:
                cands = set(name_map.get(d.name) or set()) | set(name_map.get(_clean(d.name)) or set())
                if len(cands) == 1:
                    uid = next(iter(cands))
                    source = "name"
                elif len(cands) > 1:
                    ambiguous.append({
                        "from": d.name,
                        "candidates": sorted(cands),
                        "files": len(files),
                        "reason": "多个画师重名",
                    })
                    continue
                else:
                    fl = flags_map.get(d.name) or {}
                    if fl.get("skip_migrate"):
                        kept.append({
                            "from": d.name,
                            "files": len(files),
                            "pids": len(pids),
                            "subdirs": subdirs,
                            "status": fl.get("status", "ok"),
                            "reason": "已确认保持原目录（绝版归档）",
                        })
                        continue
                    unresolved.append({
                        "from": d.name,
                        "files": len(files),
                        "pids": len(pids),
                        "known": known,
                        "subdirs": subdirs,
                        "reason": "未识别到可解析的作品文件名" if not pids else f"已查到 {known}/{len(pids)} 个作品归属，先点「快速识别画师」",
                    })
                    continue

        target = root / str(uid)
        if target.resolve() == d.resolve():
            action = "self"
        elif target.exists():
            action = "merge"
        else:
            action = "rename"
        conflicts = 0
        if action == "merge":
            for p in files:
                rel = p.relative_to(d)
                if (target / rel).exists():
                    conflicts += 1
        items.append({
            "from": d.name,
            "uid": uid,
            "artist_name": uid_names.get(uid, ""),
            "target": str(uid),
            "source": source,
            "files": len(files),
            "subdirs": subdirs,
            "bytes": total_bytes,
            "action": action,
            "conflicts": conflicts,
        })

    return {
        "root": str(root),
        "items": items,
        "ambiguous": ambiguous,
        "unresolved": unresolved,
        "kept": kept,
        "summary": {
            "dirs": len(items) + len(ambiguous) + len(unresolved) + len(kept),
            "self": sum(1 for x in items if x["action"] == "self"),
            "rename": sum(1 for x in items if x["action"] == "rename"),
            "merge": sum(1 for x in items if x["action"] == "merge"),
            "files": sum(x["files"] for x in items if x["action"] != "self"),
            "bytes": sum(x["bytes"] for x in items if x["action"] != "self"),
            "ambiguous": len(ambiguous),
            "unresolved": len(unresolved),
            "kept": len(kept),
        },
    }


def _append(path: Path, rec: dict[str, Any]) -> None:
    with path.open("a", encoding="utf-8") as f:
        f.write(json.dumps(rec, ensure_ascii=False) + "\n")


def _unique(dst: Path) -> Path:
    if not dst.exists():
        return dst
    stem, suffix = dst.stem, dst.suffix
    n = 1
    while True:
        cand = dst.with_name(f"{stem}_dup{n}{suffix}")
        if not cand.exists():
            return cand
        n += 1


def _rewrite_library(conn, old: str, new: str,
                     file_renames: list[tuple[str, str]] | None = None) -> None:
    """精确替换库里的目录与路径前缀（不用 LIKE 通配符，避免 `_`/`%` 误匹配）。"""
    new_uid = int(new) if new.isdigit() else None
    conn.execute("UPDATE library_work SET folder=?, uid=COALESCE(?, uid) WHERE folder=?",
                 (new, new_uid, old))
    old_prefix = old + "/"
    new_prefix = new + "/"
    conn.execute(
        "UPDATE library_image SET file = ? || substr(file, length(?) + 1) "
        "WHERE substr(file, 1, length(?)) = ?",
        (new_prefix, old_prefix, old_prefix, old_prefix),
    )
    # 若有文件因重名被改成了 _dupN，同步修正对应行的路径
    if file_renames:
        for old_rel, new_rel in file_renames:
            # _rewrite_library 上一句已把 old/... 改成 new/...，因此查找改完前缀后的路径
            expected = new_prefix + old_rel[len(old_prefix):] if old_rel.startswith(old_prefix) else old_rel
            if expected != new_rel:
                conn.execute(
                    "UPDATE library_image SET file=? WHERE file=?",
                    (new_rel, expected),
                )
    row = conn.execute(
        "SELECT name, name_at, COALESCE(status,'ok') AS status FROM library_artist WHERE folder=?",
        (old,),
    ).fetchone()
    if row:
        conn.execute(
            "INSERT INTO library_artist(folder, uid, name, name_at, status, skip_migrate) VALUES(?,?,?,?,?,0) "
            "ON CONFLICT(folder) DO UPDATE SET "
            "uid=COALESCE(excluded.uid, uid), "
            "name=CASE WHEN excluded.name<>'' THEN excluded.name ELSE name END, "
            "status=CASE WHEN excluded.status='deleted' THEN 'deleted' ELSE status END, "
            "skip_migrate=0",
            (new, new_uid, row["name"], row["name_at"], row["status"]),
        )
        conn.execute("DELETE FROM library_artist WHERE folder=?", (old,))


def _rewrite_library_merge_rollback(
    conn, src_folder: str, target_folder: str,
    restored_files: list[tuple[str, str]],
) -> None:
    """merge 回滚专用：只把本次日志里实际搬回的文件与对应作品还原到 src_folder，
    不动 target_folder 里原本就有的其他作品。"""
    if not restored_files:
        return
    src_uid = int(src_folder) if src_folder.isdigit() else None
    affected_pids: set[int] = set()
    for moved_rel, orig_rel in restored_files:
        rows = conn.execute(
            "SELECT pid, page FROM library_image WHERE file=?", (moved_rel,)
        ).fetchall()
        for r in rows:
            affected_pids.add(int(r["pid"]))
        conn.execute(
            "UPDATE library_image SET file=? WHERE file=?", (orig_rel, moved_rel)
        )
        # 兜底：若合并时该 pid 的页早已在 target 存在、未更新到 dup 文件名，但解析出了 pid，也按需恢复
        parsed = lib.parse_name(Path(orig_rel).name)
        if parsed and not rows:
            # 仅当目标路径在磁盘已不存在且原路径已回来时再改
            affected_pids.add(parsed[0])

    if affected_pids:
        for pid in affected_pids:
            # 只有当该作品在库里的现存图片已属于 src_folder 才把作品归回 src_folder
            in_src = conn.execute(
                "SELECT COUNT(*) c FROM library_image WHERE pid=? AND substr(file, 1, length(?))=?",
                (pid, src_folder + "/", src_folder + "/"),
            ).fetchone()["c"]
            if in_src:
                conn.execute(
                    "UPDATE library_work SET folder=?, uid=? WHERE pid=?",
                    (src_folder, src_uid, pid),
                )
        trow = conn.execute(
            "SELECT name, name_at FROM library_artist WHERE folder=?", (target_folder,)
        ).fetchone()
        name = trow["name"] if trow else ""
        name_at = trow["name_at"] if trow else 0
        conn.execute(
            "INSERT OR IGNORE INTO library_artist(folder, uid, name, name_at) VALUES(?,?,?,?)",
            (src_folder, src_uid, name, name_at),
        )


def _prune_empty_dirs(d: Path) -> None:
    if not d.exists():
        return
    for sub in sorted(d.rglob("*"), key=lambda p: len(p.parts), reverse=True):
        if sub.is_dir():
            try:
                sub.rmdir()
            except OSError:
                pass
    try:
        d.rmdir()
    except OSError:
        pass


def run_plan(root: Path, plan: dict[str, Any] | None = None,
             dry_run: bool = True, overrides: dict[str, Any] | None = None) -> dict[str, Any]:
    root = Path(root)
    plan = plan or make_plan(root, overrides=overrides)
    if dry_run:
        return {"dry_run": True, **plan}

    PLAN_DIR.mkdir(parents=True, exist_ok=True)
    stamp = time.strftime("%Y%m%d-%H%M%S")
    plan_path = PLAN_DIR / f"dirs-{stamp}.json"
    journal = PLAN_DIR / f"dirs-{stamp}.jsonl"
    plan_path.write_text(json.dumps(plan, ensure_ascii=False, indent=2), encoding="utf-8")

    moved = 0
    skipped = 0
    dups = 0
    with pw.db_connect() as conn:
        for item in plan["items"]:
            src_dir = root / item["from"]
            dst_dir = root / item["target"]
            if item.get("action") == "self":
                continue
            if not src_dir.exists():
                # 已经搬过了（上次中断后重跑）：目录不在了，但库里的旧前缀还得改，
                # 否则这些作品的路径永远指着一个空目录
                _rewrite_library(conn, item["from"], item["target"])
                conn.commit()
                skipped += 1
                continue
            dst_dir.mkdir(parents=True, exist_ok=True)
            renames: list[tuple[str, str]] = []
            for p in _iter_files_recursive(src_dir):
                rel_in_artist = p.relative_to(src_dir)
                dst = dst_dir / rel_in_artist
                dst.parent.mkdir(parents=True, exist_ok=True)
                status = "moved"
                if dst.exists():
                    dst = _unique(dst)
                    status = "dup"
                    dups += 1
                old_rel = p.relative_to(root).as_posix()
                p.replace(dst)
                new_rel = dst.relative_to(root).as_posix()
                if status == "dup":
                    renames.append((old_rel, new_rel))
                moved += 1
                _append(journal, {
                    "item_from": item["from"],
                    "item_target": item["target"],
                    "action": item.get("action", "rename"),
                    "from": str(p),
                    "to": str(dst),
                    "rel_from": old_rel,
                    "rel_to": new_rel,
                    "status": status,
                })
            _prune_empty_dirs(src_dir)
            # 一个目录一批：文件搬完立刻改库并提交。
            # 以前是全部搬完才一次 commit，中途异常会文件已动、库回滚。
            _rewrite_library(conn, item["from"], item["target"], renames)
            conn.commit()

    return {"dry_run": False, "plan": str(plan_path), "journal": str(journal),
            "moved": moved, "skipped": skipped, "dup": dups,
            "summary": plan["summary"]}


def rollback(plan_file: Path, root: Path) -> dict[str, Any]:
    """按逐文件日志反向搬；rename 整目录回写，merge 只还原日志里实际搬回的文件。"""
    plan_path = Path(plan_file)
    plan = json.loads(plan_path.read_text(encoding="utf-8"))
    journal = plan_path.with_suffix(".jsonl")
    root = Path(root)
    moved = 0
    missed = 0
    records: list[dict[str, Any]] = []
    if journal.exists():
        for line in journal.read_text(encoding="utf-8").splitlines():
            line = line.strip()
            if line:
                try:
                    records.append(json.loads(line))
                except ValueError:
                    continue

    # 记录每个 merge 项实际搬回的文件 (rel_to, rel_from)
    restored_by_pair: dict[tuple[str, str], list[tuple[str, str]]] = {}
    for rec in reversed(records):
        src = Path(rec.get("to") or "")
        dst = Path(rec.get("from") or "")
        if not src or not dst or not src.exists():
            missed += 1
            continue
        dst.parent.mkdir(parents=True, exist_ok=True)
        if dst.exists():
            dst = _unique(dst)
        src.replace(dst)
        moved += 1
        rel_to = rec.get("rel_to")
        rel_from = rec.get("rel_from")
        if not rel_to:
            try:
                rel_to = src.relative_to(root).as_posix()
            except ValueError:
                rel_to = ""
        if not rel_from:
            try:
                rel_from = dst.relative_to(root).as_posix()
            except ValueError:
                rel_from = ""
        pair = (str(rec.get("item_from") or ""), str(rec.get("item_target") or ""))
        if not pair[0] and rel_from and "/" in rel_from:
            pair = (rel_from.split("/", 1)[0], rel_to.split("/", 1)[0] if "/" in rel_to else "")
        if rel_to and rel_from:
            restored_by_pair.setdefault(pair, []).append((rel_to, rel_from))

    with pw.db_connect() as conn:
        for item in reversed(plan.get("items") or []):
            action = item.get("action")
            if action == "self":
                continue
            if action == "merge":
                pair = (str(item["from"]), str(item["target"]))
                _rewrite_library_merge_rollback(
                    conn, item["from"], item["target"], restored_by_pair.get(pair, [])
                )
            else:
                _rewrite_library(conn, item["target"], item["from"])
            _prune_empty_dirs(root / item["target"])
        conn.commit()
    return {"moved": moved, "missed": missed, "plan": str(plan_path)}


def list_plans(root: Path | None = None, only_matching_root: bool = True) -> list[dict[str, Any]]:
    """列出 docs/migrations 下可回滚的迁移记录（新→旧）。"""
    if not PLAN_DIR.is_dir():
        return []
    want_root = ""
    if root is not None:
        try:
            want_root = str(Path(root).resolve()).lower()
        except OSError:
            want_root = str(root).lower()
    out: list[dict[str, Any]] = []
    for p in sorted(PLAN_DIR.glob("dirs-*.json"), reverse=True):
        try:
            data = json.loads(p.read_text(encoding="utf-8"))
        except (OSError, ValueError):
            continue
        plan_root = str(data.get("root") or "")
        matches = True
        if want_root:
            try:
                matches = str(Path(plan_root).resolve()).lower() == want_root
            except OSError:
                matches = plan_root.lower() == want_root
        if only_matching_root and not matches:
            continue
        journal = p.with_suffix(".jsonl")
        moved_lines = 0
        if journal.exists():
            try:
                moved_lines = sum(1 for ln in journal.read_text(encoding="utf-8").splitlines() if ln.strip())
            except OSError:
                pass
        stamp = p.stem.removeprefix("dirs-")
        out.append({
            "file": p.name,
            "path": str(p),
            "stamp": stamp,
            "root": plan_root,
            "matches_root": matches,
            "moved_records": moved_lines,
            "summary": data.get("summary") or {},
        })
    return out
