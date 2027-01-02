#!/usr/bin/env python3
"""使用 GitHub Releases API 发布 Pixiv-Extension。

仅依赖 Python 标准库、aiohttp 与 certifi（均已包含在 requirements.txt 中）。
"""

from __future__ import annotations

import argparse
import asyncio
import hashlib
import json
import os
import re
import ssl
import subprocess
import sys
from pathlib import Path
from typing import Any
from urllib.parse import quote, unquote, urlsplit

import aiohttp
import certifi

SCRIPT_DIR = Path(__file__).resolve().parent
ROOT = SCRIPT_DIR.parent
if str(SCRIPT_DIR) not in sys.path:
    sys.path.insert(0, str(SCRIPT_DIR))

import pack_release  # noqa: E402

APP_NAME = "Pixiv-Extension"
GITHUB_API_BASE = "https://api.github.com"
REPO_SLUG_RE = re.compile(r"^[A-Za-z0-9_.-]+/[A-Za-z0-9_.-]+$")


def _git_output(args: list[str], root: Path = ROOT) -> tuple[int, str, str]:
    proc = subprocess.run(
        ["git", "-C", str(root), *args],
        capture_output=True,
        text=True,
        encoding="utf-8",
        errors="replace",
        check=False,
    )
    return proc.returncode, proc.stdout.strip(), proc.stderr.strip()


def parse_github_repo(remote_url: str) -> str:
    """从 Git remote URL 解析 GitHub 的 owner/repo。"""
    url = remote_url.strip()
    if not url:
        raise ValueError("空的 remote URL")

    m_https = re.match(
        r"^https?://(?:[^/@]+@)?github\.com/([^/]+/[^/]+?)(?:\.git)?/?$",
        url,
        flags=re.IGNORECASE,
    )
    if m_https:
        return m_https.group(1)

    m_ssh = re.match(
        r"^(?:ssh://)?[^/@]+@github\.com[:/]([^/]+/[^/]+?)(?:\.git)?/?$",
        url,
        flags=re.IGNORECASE,
    )
    if m_ssh:
        return m_ssh.group(1)

    raise ValueError(f"无法从 remote URL 解析 GitHub 仓库：{url}")


def detect_repo(root: Path = ROOT) -> str:
    rc, out, err = _git_output(["config", "--get", "remote.origin.url"], root=root)
    if rc != 0 or not out:
        raise RuntimeError(f"无法读取 remote.origin.url（请使用 --repo 指定）：{err or '未配置 origin'}")
    return parse_github_repo(out)


def find_github_token() -> str:
    """优先从 ~/.git-credentials 读取 github.com 凭据，其次读取 GITHUB_TOKEN。"""
    cred_path = Path.home() / ".git-credentials"
    if cred_path.is_file():
        try:
            for line in cred_path.read_text(encoding="utf-8", errors="replace").splitlines():
                stripped = line.strip()
                if not stripped or stripped.startswith("#"):
                    continue
                parsed = urlsplit(stripped)
                if (parsed.hostname or "").lower() == "github.com" and parsed.password:
                    return unquote(parsed.password)
        except OSError:
            pass
    return os.environ.get("GITHUB_TOKEN", "").strip()


def detect_proxy(root: Path = ROOT) -> str | None:
    """按 git https.proxy -> git http.proxy -> HTTPS_PROXY -> HTTP_PROXY 探测代理。"""
    for key in ("https.proxy", "http.proxy"):
        rc, out, _ = _git_output(["config", "--get", key], root=root)
        if rc == 0 and out:
            return out
    for env_key in ("HTTPS_PROXY", "https_proxy", "HTTP_PROXY", "http_proxy"):
        val = os.environ.get(env_key, "").strip()
        if val:
            return val
    return None


def _sha256_file(path: Path) -> str:
    h = hashlib.sha256()
    with path.open("rb") as f:
        for chunk in iter(lambda: f.read(1024 * 1024), b""):
            h.update(chunk)
    return h.hexdigest()


def extract_changelog_section(tag: str, root: Path = ROOT) -> str:
    """从 CHANGELOG.md 提取匹配 `## <tag>` 的更新段落。"""
    changelog_path = Path(root) / "CHANGELOG.md"
    if not changelog_path.is_file():
        raise FileNotFoundError(f"未找到更新日志：{changelog_path}")
    lines = changelog_path.read_text(encoding="utf-8").splitlines()
    header_re = re.compile(rf"^##\s+{re.escape(tag)}(?:\s|\(|$)")

    start_idx: int | None = None
    for idx, line in enumerate(lines):
        if header_re.match(line.strip()):
            start_idx = idx
            break
    if start_idx is None:
        raise ValueError(f"CHANGELOG.md 中未找到匹配 `## {tag}` 的段落")

    section: list[str] = []
    for line in lines[start_idx + 1 :]:
        if re.match(r"^##\s+", line.strip()):
            break
        section.append(line)

    body = "\n".join(section).strip()
    if not body:
        raise ValueError(f"CHANGELOG.md 中 `## {tag}` 段落内容为空")
    return body


def append_zip_checksum(body: str, zip_path: Path) -> str:
    if not zip_path.is_file():
        return body
    size_bytes = zip_path.stat().st_size
    size_kb = size_bytes / 1024.0
    sha256 = _sha256_file(zip_path)
    checksum_block = (
        f"### 发布包校验\n\n"
        f"- 文件：`{zip_path.name}`（{size_kb:.1f} KiB / {size_bytes:,} bytes）\n"
        f"- SHA-256：`{sha256}`"
    )
    if not body:
        return checksum_block
    return f"{body}\n\n{checksum_block}"


def ensure_and_push_tag(tag: str, message: str, root: Path = ROOT) -> None:
    rc, _, _ = _git_output(["rev-parse", "-q", "--verify", f"refs/tags/{tag}"], root=root)
    if rc != 0:
        rc_tag, _, err_tag = _git_output(["tag", "-a", tag, "-m", message], root=root)
        if rc_tag != 0:
            raise RuntimeError(f"创建本地 tag 失败：{err_tag}")
        print(f"[OK] 已创建本地 annotated tag：{tag}")
    else:
        print(f"[INFO] 本地 tag 已存在，直接推送：{tag}")

    rc_push, _, err_push = _git_output(["push", "origin", tag], root=root)
    if rc_push != 0:
        raise RuntimeError(f"推送 tag 失败：{err_push}")
    print(f"[OK] 已推送 tag 到 origin：{tag}")


async def _publish_release(
    *,
    repo: str,
    tag: str,
    name: str,
    target: str,
    body: str,
    zip_path: Path,
    token: str,
    proxy: str | None,
) -> tuple[str, str]:
    if not zip_path.is_file():
        raise FileNotFoundError(f"发布包不存在：{zip_path}（可加上 --pack 自动打包）")

    ssl_ctx = ssl.create_default_context(cafile=certifi.where())
    timeout = aiohttp.ClientTimeout(total=300)
    connector = aiohttp.TCPConnector(ssl=ssl_ctx, force_close=True)
    headers = {
        "Authorization": f"Bearer {token}",
        "Accept": "application/vnd.github+json",
        "X-GitHub-Api-Version": "2022-11-28",
        "User-Agent": f"{APP_NAME}-Release/1.0",
    }

    async with aiohttp.ClientSession(
        headers=headers,
        connector=connector,
        timeout=timeout,
        trust_env=False,
    ) as session:
        tag_url = f"{GITHUB_API_BASE}/repos/{repo}/releases/tags/{quote(tag, safe='')}"
        async with session.get(tag_url, proxy=proxy) as resp:
            if resp.status == 200:
                rel: dict[str, Any] = await resp.json()
                print(f"[INFO] 复用已有 Release：{rel.get('html_url', '')}")
            elif resp.status == 404:
                create_url = f"{GITHUB_API_BASE}/repos/{repo}/releases"
                payload = {
                    "tag_name": tag,
                    "target_commitish": target,
                    "name": name,
                    "body": body,
                    "draft": False,
                    "prerelease": False,
                }
                async with session.post(create_url, json=payload, proxy=proxy) as cresp:
                    if cresp.status not in (200, 201):
                        detail = await cresp.text()
                        raise RuntimeError(f"创建 Release 失败（HTTP {cresp.status}）：{detail[:500]}")
                    rel = await cresp.json()
                    print(f"[OK] 已创建 Release：{rel.get('html_url', '')}")
            else:
                detail = await resp.text()
                raise RuntimeError(f"查询 Release 失败（HTTP {resp.status}）：{detail[:500]}")

        html_url = str(rel.get("html_url", ""))
        existing_assets = rel.get("assets") or []
        for asset in existing_assets:
            if isinstance(asset, dict) and asset.get("name") == zip_path.name:
                dl_url = str(asset.get("browser_download_url", ""))
                print(f"[INFO] 同名附件已存在，跳过上传：{dl_url}")
                return html_url, dl_url

        upload_tpl = str(rel.get("upload_url", ""))
        if not upload_tpl:
            raise RuntimeError("Release 响应缺少 upload_url")
        upload_base = re.sub(r"\{[^}]*\}$", "", upload_tpl)
        upload_url = f"{upload_base}?name={quote(zip_path.name, safe='')}"
        zip_bytes = zip_path.read_bytes()
        upload_headers = {"Content-Type": "application/zip"}

        async with session.post(
            upload_url,
            data=zip_bytes,
            headers=upload_headers,
            proxy=proxy,
        ) as uresp:
            if uresp.status not in (200, 201):
                detail = await uresp.text()
                raise RuntimeError(f"上传附件失败（HTTP {uresp.status}）：{detail[:500]}")
            asset_data = await uresp.json()
            dl_url = str(asset_data.get("browser_download_url", ""))
            return html_url, dl_url


def _parse_args(argv: list[str] | None = None) -> argparse.Namespace:
    parser = argparse.ArgumentParser(description="通过 GitHub Releases API 发布 Pixiv-Extension")
    parser.add_argument("--tag", help="发布 Tag（默认 v + VERSION）")
    parser.add_argument("--name", help="Release 标题（默认 Pixiv-Extension <tag>）")
    parser.add_argument("--target", default="main", help="目标分支或提交（默认 main）")
    parser.add_argument("--repo", help="GitHub 仓库 owner/repo（默认自动从 origin 解析）")
    parser.add_argument("--zip", dest="zip_path", help="待上传 ZIP 路径（默认 dist/Pixiv-Extension-<tag>.zip）")
    body_group = parser.add_mutually_exclusive_group()
    body_group.add_argument("--body", help="直接指定 Release 说明文本")
    body_group.add_argument("--body-file", help="从指定文件读取 Release 说明")
    body_group.add_argument(
        "--from-changelog",
        action="store_true",
        help="从 CHANGELOG.md 提取对应版本的更新说明",
    )
    parser.add_argument("--pack", action="store_true", help="发布前先调用 pack_release 生成并校验 ZIP")
    parser.add_argument("--push-tag", action="store_true", help="若本地无该 tag 则创建并推送到 origin")
    parser.add_argument("--dry-run", action="store_true", help="仅校验参数、凭据与代理，不发起任何写操作或网络请求")
    return parser.parse_args(argv)


def main(argv: list[str] | None = None) -> int:
    args = _parse_args(argv)
    try:
        if args.tag:
            tag = args.tag.strip()
            if not tag.startswith("v"):
                tag = f"v{tag}"
            ver = tag.lstrip("vV")
        else:
            ver = pack_release.read_version(ROOT)
            tag = f"v{ver}"

        name = args.name.strip() if args.name else f"{APP_NAME} {tag}"
        target = args.target.strip()
        repo = args.repo.strip() if args.repo else detect_repo(ROOT)
        if not REPO_SLUG_RE.match(repo):
            raise ValueError(f"仓库名格式无效（期望 owner/repo）：{repo!r}")

        if args.zip_path:
            zp = Path(args.zip_path)
            zip_path = zp if zp.is_absolute() else (ROOT / zp)
        else:
            zip_path = ROOT / "dist" / f"{APP_NAME}-{tag}.zip"

        if args.pack:
            pack_info = pack_release.build_release_zip(
                version=ver,
                out_path=zip_path,
                dry_run=args.dry_run,
                root=ROOT,
            )
            if not args.dry_run:
                print(
                    f"[OK] 已打包：{pack_info['zip_path']} "
                    f"({pack_info['file_count']} files, {pack_info['size_bytes']} bytes)"
                )

        if args.body is not None:
            body = args.body
        elif args.body_file:
            bf = Path(args.body_file)
            body_file = bf if bf.is_absolute() else (ROOT / bf)
            if not body_file.is_file():
                raise FileNotFoundError(f"未找到说明文件：{body_file}")
            body = body_file.read_text(encoding="utf-8").strip()
        elif args.from_changelog:
            body = extract_changelog_section(tag, root=ROOT)
            body = append_zip_checksum(body, zip_path)
        else:
            body = ""

        token = find_github_token()
        token_found = bool(token)
        proxy = detect_proxy(ROOT)

        if args.dry_run:
            summary = {
                "dryRun": True,
                "repo": repo,
                "tag": tag,
                "name": name,
                "target": target,
                "zip": str(zip_path),
                "zipExists": zip_path.is_file(),
                "bodyLength": len(body),
                "tokenFound": token_found,
                "proxy": proxy,
            }
            print(json.dumps(summary, ensure_ascii=False, indent=2))
            if not token_found:
                print("[ERROR] 未找到 GitHub 凭据（~/.git-credentials 或 GITHUB_TOKEN）", file=sys.stderr)
                return 1
            return 0

        if not token_found:
            raise RuntimeError("未找到 GitHub 凭据：请配置 ~/.git-credentials 或设置环境变量 GITHUB_TOKEN")

        if args.push_tag:
            ensure_and_push_tag(tag, name, root=ROOT)

        html_url, download_url = asyncio.run(
            _publish_release(
                repo=repo,
                tag=tag,
                name=name,
                target=target,
                body=body,
                zip_path=zip_path,
                token=token,
                proxy=proxy,
            )
        )
        print(f"Release URL : {html_url}")
        print(f"Asset URL   : {download_url}")
        return 0
    except Exception as exc:
        print(f"[ERROR] {exc}", file=sys.stderr)
        return 1


if __name__ == "__main__":
    raise SystemExit(main())
