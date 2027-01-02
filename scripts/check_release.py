#!/usr/bin/env python3
"""发布前自检门禁脚本。

检查版本与日志一致性、Git 追踪黑名单、模板配置安全性、隐私交叉泄漏、
Python/JS 语法及核心单元测试。绝不打印任何敏感明文。
"""

from __future__ import annotations

import argparse
import ast
import fnmatch
import json
import py_compile
import re
import shutil
import subprocess
import sys
from pathlib import Path
from typing import Any

ROOT = Path(__file__).resolve().parent.parent
SEMVER_RE = re.compile(r"^\d+\.\d+\.\d+$")

TRACKED_BLACKLIST_FILES = {"config.json", "config.json.tmp"}
TRACKED_BLACKLIST_GLOBS = (
    "config.json.bak-*",
    "*.db",
    "*.db-shm",
    "*.db-wal",
    "*.db.bak-*",
    "*.log",
)
TRACKED_BLACKLIST_DIRS = (
    "docs/",
    "todo/",
    "cache/",
    "_backup/",
    "tools/",
    ".venv/",
    "dist/",
    "tmp/",
    ".mcp-trash/",
)

SKIP_SCAN_FILES = {"LICENSE"}
SKIP_SCAN_EXTS = {".woff2", ".png", ".jpg", ".jpeg", ".ico", ".zip"}

EMAIL_RE = re.compile(r"[A-Za-z0-9._%+-]+@[A-Za-z0-9.-]+\.[A-Za-z]{2,}")
PHPSESSID_RE = re.compile(r"PHPSESSID=(\d+)_")
WIN_USER_DIR_LOWER = ("c:\\" + "users\\", "c:/" + "users/")

CORE_UNIT_TESTS = (
    "tests/test_web_access.py",
    "tests/test_offline_pixiv.py",
    "tests/test_booru_recovery.py",
    "tests/test_booru_web_routes.py",
    "tests/test_setu_send.py",
)


def _git_output(args: list[str]) -> tuple[int, str, str]:
    proc = subprocess.run(
        ["git", "-C", str(ROOT), *args],
        capture_output=True,
        text=True,
        encoding="utf-8",
        errors="replace",
        check=False,
    )
    return proc.returncode, proc.stdout.strip(), proc.stderr.strip()


def _git_ls_files() -> list[str]:
    proc = subprocess.run(
        ["git", "-C", str(ROOT), "ls-files", "-z"],
        capture_output=True,
        check=False,
    )
    if proc.returncode != 0:
        err = proc.stderr.decode("utf-8", errors="replace").strip()
        raise RuntimeError(f"git ls-files 失败：{err or proc.returncode}")
    raw = proc.stdout.decode("utf-8")
    return [item.replace("\\", "/") for item in raw.split("\0") if item]


def check_version_and_changelog() -> tuple[bool, str]:
    version_path = ROOT / "VERSION"
    changelog_path = ROOT / "CHANGELOG.md"
    if not version_path.is_file():
        return False, "缺少 VERSION 文件"
    ver = version_path.read_text(encoding="utf-8").strip()
    if not SEMVER_RE.match(ver):
        return False, f"VERSION 格式无效：{ver!r}"
    if not changelog_path.is_file():
        return False, "缺少 CHANGELOG.md 文件"
    changelog = changelog_path.read_text(encoding="utf-8")
    heading = f"## v{ver}"
    if heading not in changelog:
        return False, f"CHANGELOG.md 缺少 `{heading}` 章节"
    return True, f"VERSION={ver}，CHANGELOG.md 包含 `{heading}`"


def check_git_repo_hygiene(tracked: list[str]) -> tuple[bool, str]:
    rc, obj_fmt, err = _git_output(["rev-parse", "--show-object-format"])
    if rc != 0:
        return False, f"git rev-parse --show-object-format 失败：{err}"
    if obj_fmt != "sha256":
        return False, f"Git object-format 应为 sha256，实际为 {obj_fmt!r}"

    hits: list[str] = []
    for rel in tracked:
        lower = rel.lower()
        name = lower.rsplit("/", 1)[-1]
        if lower in TRACKED_BLACKLIST_FILES or name in TRACKED_BLACKLIST_FILES:
            hits.append(rel)
            continue
        if any(fnmatch.fnmatch(name, pat) or fnmatch.fnmatch(lower, pat) for pat in TRACKED_BLACKLIST_GLOBS):
            hits.append(rel)
            continue
        if any(lower.startswith(d) or f"/{d}" in lower for d in TRACKED_BLACKLIST_DIRS):
            hits.append(rel)
            continue
        if lower.startswith("data/") and lower.endswith(".csv"):
            hits.append(rel)
            continue

    if hits:
        return False, f"已追踪文件命中黑名单：{', '.join(hits[:10])}"
    return True, f"object-format=sha256，{len(tracked)} 个已追踪文件均不在黑名单内"


def check_config_example() -> tuple[bool, str]:
    path = ROOT / "config.example.json"
    if not path.is_file():
        return False, "缺少 config.example.json"
    try:
        cfg = json.loads(path.read_text(encoding="utf-8"))
    except Exception as exc:
        return False, f"config.example.json 不是合法 JSON：{exc}"

    errors: list[str] = []
    if cfg.get("web_password") != "piext":
        errors.append("web_password 必须为 'piext'")
    if cfg.get("pixivcookie") != "":
        errors.append("pixivcookie 必须为空字符串")
    saucenao = cfg.get("saucenao")
    if not isinstance(saucenao, dict) or saucenao.get("api_key") != "":
        errors.append("saucenao.api_key 必须为空字符串")
    admin = cfg.get("admin")
    if not isinstance(admin, dict) or admin.get("super_admins") != []:
        errors.append("admin.super_admins 必须为空列表")

    booru = cfg.get("booru")
    sites = booru.get("sites") if isinstance(booru, dict) else None
    if not isinstance(sites, dict) or not sites:
        errors.append("booru.sites 缺失或为空")
    else:
        for site_name, site_cfg in sites.items():
            if not isinstance(site_cfg, dict):
                errors.append(f"booru.sites.{site_name} 结构无效")
                continue
            for field in ("api_key", "login", "user_id"):
                if field in site_cfg and site_cfg[field] != "":
                    errors.append(f"booru.sites.{site_name}.{field} 必须为空字符串")

    if errors:
        return False, "; ".join(errors)
    return True, "config.example.json 结构合法且敏感字段已清空"


def check_default_web_password() -> tuple[bool, str]:
    path = ROOT / "piext_access.py"
    if not path.is_file():
        return False, "缺少 piext_access.py"
    tree = ast.parse(path.read_text(encoding="utf-8"), filename=str(path))
    for node in tree.body:
        if isinstance(node, ast.Assign):
            for target in node.targets:
                if isinstance(target, ast.Name) and target.id == "DEFAULT_WEB_PASSWORD":
                    if isinstance(node.value, ast.Constant) and node.value.value == "piext":
                        return True, "piext_access.py DEFAULT_WEB_PASSWORD == 'piext'"
                    return False, "piext_access.py DEFAULT_WEB_PASSWORD 不是 'piext'"
    return False, "piext_access.py 未定义 DEFAULT_WEB_PASSWORD"


def _extract_local_config_secrets() -> list[tuple[str, str]]:
    """仅在内存中从本地 config.json 提取待交叉比对的敏感片段（绝不打印）。"""
    cfg_path = ROOT / "config.json"
    if not cfg_path.is_file():
        return []
    try:
        cfg: dict[str, Any] = json.loads(cfg_path.read_text(encoding="utf-8"))
    except Exception:
        return []

    secrets: list[tuple[str, str]] = []
    seen: set[str] = set()

    def add(label: str, val: str) -> None:
        if val and val not in seen:
            seen.add(val)
            secrets.append((label, val))

    wp = cfg.get("web_password")
    if isinstance(wp, str):
        wp_s = wp.strip()
        if len(wp_s) >= 4 and wp_s != "piext":
            add("config.json:web_password", wp_s)

    pc = cfg.get("pixivcookie")
    if isinstance(pc, str):
        pc_s = pc.strip()
        if len(pc_s) >= 6:
            add("config.json:pixivcookie", pc_s)
        m_uid = PHPSESSID_RE.search(pc_s)
        if m_uid and len(m_uid.group(1)) >= 5 and m_uid.group(1) not in ("12345678", "1"):
            add("config.json:pixiv_uid", m_uid.group(1))

    saucenao = cfg.get("saucenao")
    if isinstance(saucenao, dict):
        ak = saucenao.get("api_key")
        if isinstance(ak, str) and len(ak.strip()) >= 6:
            add("config.json:saucenao.api_key", ak.strip())

    admin = cfg.get("admin")
    if isinstance(admin, dict):
        sa = admin.get("super_admins")
        if isinstance(sa, list):
            for item in sa:
                s = str(item).strip()
                if s:
                    add("config.json:admin.super_admins", s)

    for sec_name in ("sender", "setu"):
        sec = cfg.get(sec_name)
        if isinstance(sec, dict):
            overrides = sec.get("overrides")
            if isinstance(overrides, dict):
                for key in overrides.keys():
                    ks = str(key).strip()
                    if ks.isdigit() and len(ks) >= 5:
                        add(f"config.json:{sec_name}.overrides", ks)

    sender = cfg.get("sender")
    if isinstance(sender, dict):
        glc = sender.get("group_list_cache")
        if isinstance(glc, dict):
            groups = glc.get("groups")
            if isinstance(groups, list):
                for grp in groups:
                    if not isinstance(grp, dict):
                        continue
                    gid = str(grp.get("group_id", "")).strip()
                    if gid.isdigit() and len(gid) >= 5:
                        add("config.json:group_id", gid)
                    gname = grp.get("group_name")
                    if isinstance(gname, str) and len(gname.strip()) >= 2:
                        add("config.json:group_name", gname.strip())

    path_home = cfg.get("pathHome")
    if isinstance(path_home, str):
        ph = path_home.strip()
        if ph and ph not in ("D:\\PixivArchive", "D:/PixivArchive"):
            add("config.json:pathHome", ph)
            ph_norm = ph.replace("\\", "/")
            if ph_norm != ph:
                add("config.json:pathHome", ph_norm)

    return secrets


def check_privacy_scan(tracked: list[str]) -> tuple[bool, str]:
    local_secrets = _extract_local_config_secrets()
    findings: list[str] = []
    scanned = 0

    for rel in tracked:
        p = ROOT / rel
        if not p.is_file():
            continue
        if rel in SKIP_SCAN_FILES or p.suffix.lower() in SKIP_SCAN_EXTS:
            continue
        try:
            text = p.read_text(encoding="utf-8")
        except UnicodeDecodeError:
            continue

        scanned += 1
        for label, needle in local_secrets:
            if needle in text:
                findings.append(f"{rel}: 命中本地敏感项 ({label})")

        if EMAIL_RE.search(text):
            findings.append(f"{rel}: 检测到邮箱地址模式")

        lower_text = text.lower()
        if any(marker in lower_text for marker in WIN_USER_DIR_LOWER):
            findings.append(f"{rel}: 检测到本机用户目录路径")

        for m in PHPSESSID_RE.finditer(text):
            if m.group(1) not in ("12345678", "1"):
                findings.append(f"{rel}: 检测到非占位 PHPSESSID")
                break

    if findings:
        return False, "; ".join(findings[:10])
    extra = f"（已对照本地 config.json {len(local_secrets)} 项）" if local_secrets else "（无本地 config.json）"
    return True, f"已扫描 {scanned} 个文本文件，0 命中 {extra}"


def _extract_last_inline_script(html_text: str) -> str:
    matches = list(re.finditer(r"<script(?:\s[^>]*)?>([\s\S]*?)</script>", html_text, flags=re.IGNORECASE))
    inline_scripts: list[str] = []
    for m in matches:
        open_tag = html_text[m.start() : m.start() + html_text[m.start() : m.end()].find(">") + 1]
        if re.search(r"\bsrc\s*=", open_tag, flags=re.IGNORECASE):
            continue
        inline_scripts.append(m.group(1))
    if not inline_scripts:
        raise ValueError("webui.html 中未找到内联 <script> 标签")
    return inline_scripts[-1]


def check_syntax(tracked: list[str]) -> tuple[bool, str]:
    py_files = [rel for rel in tracked if rel.endswith(".py") and (ROOT / rel).is_file()]
    for rel in py_files:
        try:
            py_compile.compile(str(ROOT / rel), doraise=True)
        except py_compile.PyCompileError as exc:
            return False, f"Python 语法错误 {rel}: {exc.msg}"

    node_bin = shutil.which("node")
    if not node_bin:
        return False, "未找到 node 可执行文件，无法执行前端 JS 语法与脚本校验"

    offline_js = ROOT / "static" / "offline.js"
    proc_off = subprocess.run(
        [node_bin, "--check", str(offline_js)],
        cwd=str(ROOT),
        capture_output=True,
        text=True,
        encoding="utf-8",
        errors="replace",
        check=False,
    )
    if proc_off.returncode != 0:
        return False, f"static/offline.js 语法校验失败：{proc_off.stderr.strip()}"

    webui_html = ROOT / "webui.html"
    try:
        inline_js = _extract_last_inline_script(webui_html.read_text(encoding="utf-8"))
    except Exception as exc:
        return False, str(exc)

    proc_web = subprocess.run(
        [node_bin, "--check", "-"],
        cwd=str(ROOT),
        input=inline_js,
        capture_output=True,
        text=True,
        encoding="utf-8",
        errors="replace",
        check=False,
    )
    if proc_web.returncode != 0:
        return False, f"webui.html 内联脚本语法校验失败：{proc_web.stderr.strip()}"

    test_js = ROOT / "tests" / "test_webui_js.cjs"
    proc_cjs = subprocess.run(
        [node_bin, str(test_js)],
        cwd=str(ROOT),
        capture_output=True,
        text=True,
        encoding="utf-8",
        errors="replace",
        check=False,
    )
    if proc_cjs.returncode != 0:
        err_msg = (proc_cjs.stderr or proc_cjs.stdout).strip()
        return False, f"tests/test_webui_js.cjs 失败：{err_msg[:300]}"

    return True, f"已校验 {len(py_files)} 个 .py、offline.js、webui.html 内联脚本与 test_webui_js.cjs"


def check_unit_tests() -> tuple[bool, str]:
    tmp_dir = ROOT / "tmp"
    tmp_existed = tmp_dir.exists()
    failed: list[str] = []
    try:
        for rel in CORE_UNIT_TESTS:
            test_path = ROOT / rel
            if not test_path.is_file():
                failed.append(f"{rel} (文件不存在)")
                continue
            proc = subprocess.run(
                [sys.executable, str(test_path)],
                cwd=str(ROOT),
                capture_output=True,
                text=True,
                encoding="utf-8",
                errors="replace",
                check=False,
            )
            if proc.returncode != 0:
                tail = (proc.stderr or proc.stdout).strip().splitlines()
                hint = tail[-1] if tail else f"exit={proc.returncode}"
                failed.append(f"{rel} ({hint})")
    finally:
        if not tmp_existed and tmp_dir.exists():
            shutil.rmtree(tmp_dir, ignore_errors=True)

    if failed:
        return False, "; ".join(failed)
    return True, f"全部 {len(CORE_UNIT_TESTS)} 个核心单元测试通过"


def _parse_args(argv: list[str] | None = None) -> argparse.Namespace:
    parser = argparse.ArgumentParser(description="Pixiv-Extension 发布前自检门禁")
    parser.add_argument("--fast", action="store_true", help="仅运行快速检查，跳过核心单元测试")
    return parser.parse_args(argv)


def main(argv: list[str] | None = None) -> int:
    args = _parse_args(argv)
    try:
        tracked = _git_ls_files()
    except Exception as exc:
        print(f"[FAIL] Git 追踪文件读取: {exc}")
        return 1

    checks: list[tuple[str, tuple[bool, str]]] = [
        ("版本与更新日志", check_version_and_changelog()),
        ("Git 仓库与黑名单", check_git_repo_hygiene(tracked)),
        ("config.example.json 校验", check_config_example()),
        ("默认口令常量", check_default_web_password()),
        ("隐私交叉扫描", check_privacy_scan(tracked)),
        ("Python 与 JS 语法", check_syntax(tracked)),
    ]
    if not args.fast:
        checks.append(("核心单元测试", check_unit_tests()))

    all_ok = True
    for label, (ok, detail) in checks:
        tag = "[PASS]" if ok else "[FAIL]"
        print(f"{tag} {label}: {detail}")
        if not ok:
            all_ok = False

    return 0 if all_ok else 1


if __name__ == "__main__":
    raise SystemExit(main())
