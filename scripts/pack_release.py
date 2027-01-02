#!/usr/bin/env python3
"""将已追踪的运行文件打包为可分发的发布版 ZIP。

纯 Python 标准库实现，供命令行与 release_github.py 共同调用。
"""

from __future__ import annotations

import argparse
import fnmatch
import hashlib
import json
import re
import subprocess
import sys
import zipfile
from pathlib import Path
from typing import Any

ROOT = Path(__file__).resolve().parent.parent
APP_NAME = "Pixiv-Extension"
SEMVER_RE = re.compile(r"^\d+\.\d+\.\d+$")

# 打包时正常排除的已追踪路径
EXCLUDED_FILES = {".gitignore"}
EXCLUDED_PREFIXES = ("tests/", "scripts/")

# 硬性黑名单：命中即视为高风险泄漏或污染，直接报错退出
HARD_BLACKLIST_FILES = {"config.json"}
HARD_BLACKLIST_FILE_GLOBS = ("config.json.bak-*", "*.db", "*.db-shm", "*.db-wal", "*.log")
HARD_BLACKLIST_DIRS = (
    "docs/",
    "todo/",
    "tools/",
    "cache/",
    "_backup/",
    ".git/",
    "tests/",
    "scripts/",
)
# 仓库级黑名单（不含正常受追踪的 tests/ 与 scripts/）
REPO_HARD_BLACKLIST_DIRS = (
    "docs/",
    "todo/",
    "tools/",
    "cache/",
    "_backup/",
    ".git/",
)


def read_version(root: Path = ROOT) -> str:
    """读取 VERSION 文件并校验语义化版本号（自动去掉可能的前导 v）。"""
    version_file = Path(root) / "VERSION"
    if not version_file.is_file():
        raise FileNotFoundError(f"未找到版本文件：{version_file}")
    raw = version_file.read_text(encoding="utf-8").strip()
    ver = raw.lstrip("vV")
    if not SEMVER_RE.match(ver):
        raise ValueError(f"VERSION 格式无效（期望 X.Y.Z）：{raw!r}")
    return ver


def _normalize_relpath(rel: str) -> str:
    norm = rel.replace("\\", "/").strip()
    while norm.startswith("./"):
        norm = norm[2:]
    return norm


def _git_ls_files(root: Path) -> list[str]:
    proc = subprocess.run(
        ["git", "-C", str(root), "ls-files", "-z"],
        capture_output=True,
        check=False,
    )
    if proc.returncode != 0:
        err = proc.stderr.decode("utf-8", errors="replace").strip()
        raise RuntimeError(f"git ls-files 执行失败：{err or proc.returncode}")
    raw = proc.stdout.decode("utf-8")
    return [_normalize_relpath(item) for item in raw.split("\0") if item]


def _match_blacklist(rel: str, dir_prefixes: tuple[str, ...]) -> str | None:
    lower = rel.lower()
    name = lower.rsplit("/", 1)[-1]
    if lower in HARD_BLACKLIST_FILES or name in HARD_BLACKLIST_FILES:
        return "config.json"
    for pat in HARD_BLACKLIST_FILE_GLOBS:
        if fnmatch.fnmatch(name, pat) or fnmatch.fnmatch(lower, pat):
            return pat
    for prefix in dir_prefixes:
        if lower.startswith(prefix) or f"/{prefix}" in lower:
            return prefix
    return None


def _is_excluded(rel: str) -> bool:
    if rel in EXCLUDED_FILES:
        return True
    return any(rel.startswith(prefix) for prefix in EXCLUDED_PREFIXES)


def collect_release_files(root: Path = ROOT) -> list[str]:
    """从 git ls-files 收集发布文件列表并执行硬性黑名单校验。"""
    tracked = _git_ls_files(root)
    repo_violations: list[str] = []
    selected: list[str] = []

    for rel in tracked:
        hit = _match_blacklist(rel, REPO_HARD_BLACKLIST_DIRS)
        if hit:
            repo_violations.append(f"{rel} (命中 {hit})")
            continue
        if _is_excluded(rel):
            continue
        selected.append(rel)

    if repo_violations:
        detail = "\n  - ".join(repo_violations)
        raise RuntimeError(f"仓库已追踪文件命中硬性黑名单，中止打包：\n  - {detail}")

    final_violations: list[str] = []
    for rel in selected:
        hit = _match_blacklist(rel, HARD_BLACKLIST_DIRS)
        if hit:
            final_violations.append(f"{rel} (命中 {hit})")
    if final_violations:
        detail = "\n  - ".join(final_violations)
        raise RuntimeError(f"待打包文件命中硬性黑名单，中止打包：\n  - {detail}")

    missing = [rel for rel in selected if not (root / rel).is_file()]
    if missing:
        detail = "\n  - ".join(missing)
        raise RuntimeError(f"以下已追踪文件在工作区不存在：\n  - {detail}")

    return sorted(selected)


def _sha256_file(path: Path) -> str:
    h = hashlib.sha256()
    with path.open("rb") as f:
        for chunk in iter(lambda: f.read(1024 * 1024), b""):
            h.update(chunk)
    return h.hexdigest()


def build_release_zip(
    version: str | None = None,
    out_path: str | Path | None = None,
    dry_run: bool = False,
    root: Path = ROOT,
) -> dict[str, Any]:
    """打包发布 ZIP 并执行完整性校验。"""
    root_path = Path(root).resolve()
    if version is None:
        ver = read_version(root_path)
    else:
        ver = version.strip().lstrip("vV")
        if not SEMVER_RE.match(ver):
            raise ValueError(f"版本号格式无效（期望 X.Y.Z）：{version!r}")

    tag = f"v{ver}"
    if out_path is None:
        dest = root_path / "dist" / f"{APP_NAME}-{tag}.zip"
    else:
        p = Path(out_path)
        dest = p if p.is_absolute() else (root_path / p)

    files = collect_release_files(root_path)
    prefix = f"{APP_NAME}-{tag}"

    if dry_run:
        return {
            "version": ver,
            "tag": tag,
            "zip_path": str(dest),
            "file_count": len(files),
            "size_bytes": 0,
            "sha256": "",
            "dry_run": True,
        }

    dest.parent.mkdir(parents=True, exist_ok=True)
    with zipfile.ZipFile(dest, "w", compression=zipfile.ZIP_DEFLATED, compresslevel=9) as zf:
        for rel in files:
            arcname = f"{prefix}/{rel}"
            zf.write(root_path / rel, arcname=arcname)

    with zipfile.ZipFile(dest, "r") as zf:
        bad_member = zf.testzip()
        if bad_member is not None:
            raise RuntimeError(f"ZIP 完整性校验失败，损坏条目：{bad_member}")

    size_bytes = dest.stat().st_size
    sha256 = _sha256_file(dest)
    return {
        "version": ver,
        "tag": tag,
        "zip_path": str(dest),
        "file_count": len(files),
        "size_bytes": size_bytes,
        "sha256": sha256,
        "dry_run": False,
    }


def _parse_args(argv: list[str] | None = None) -> argparse.Namespace:
    parser = argparse.ArgumentParser(description="打包 Pixiv-Extension 发布版 ZIP")
    parser.add_argument("--version", help="覆盖 VERSION 文件中的版本号（可带或不带 v 前缀）")
    parser.add_argument("--out", help="自定义输出 ZIP 路径")
    parser.add_argument("--dry-run", action="store_true", help="仅校验文件列表与黑名单，不写入 ZIP")
    parser.add_argument("--json", action="store_true", help="以 JSON 格式输出结果")
    return parser.parse_args(argv)


def main(argv: list[str] | None = None) -> int:
    args = _parse_args(argv)
    try:
        result = build_release_zip(
            version=args.version,
            out_path=args.out,
            dry_run=args.dry_run,
            root=ROOT,
        )
    except Exception as exc:
        print(f"[ERROR] {exc}", file=sys.stderr)
        return 1

    if args.json:
        print(json.dumps(result, ensure_ascii=False, indent=2))
        return 0

    if result["dry_run"]:
        print(f"[DRY-RUN] 校验通过：共 {result['file_count']} 个文件")
        print(f"  Version : {result['version']} ({result['tag']})")
        print(f"  Output  : {result['zip_path']}")
    else:
        size_kb = result["size_bytes"] / 1024.0
        print(f"[OK] 已生成发布包：{result['zip_path']}")
        print(f"  Version : {result['version']} ({result['tag']})")
        print(f"  Files   : {result['file_count']}")
        print(f"  Size    : {result['size_bytes']} bytes ({size_kb:.1f} KiB)")
        print(f"  SHA-256 : {result['sha256']}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
