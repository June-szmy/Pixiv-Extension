"""piext_net.py —— 网络出口：代理配置的归一化与按模块取用

config.json 里 proxy 段支持两种形态：
  旧： "proxy": "http://127.0.0.1:7890"
  新： "proxy": {"enabled": true, "url": "...",
                 "modules": {"pixiv": true, "saucenao": true}}

旧的按「总开关开、两个模块都开」解释，只在读取时转换，不写盘；
第一次在代理页保存后才会落成新结构。
"""

from __future__ import annotations

from typing import Any
from urllib.parse import urlparse

MODULES = ("pixiv", "saucenao", "booru")

# 代理只分这三个出口；QQ 媒体、OneBot WS、本地 Web 恒直连，不在这里管。
MODULE_DESC = {
    "pixiv": "P 站接口 + i.pximg.net 图床 + 下载器",
    "saucenao": "SauceNAO 搜图接口",
    "booru": "外部图库接口与图片（Danbooru / Yande.re / Rule34 等）",
}


def normalize_proxy(cfg: dict[str, Any]) -> dict[str, Any]:
    """把 proxy 段统一成 {enabled, url, modules}。"""
    raw = cfg.get("proxy")
    if isinstance(raw, str):
        url = raw.strip()
        return {
            "enabled": bool(url),
            "url": url,
            "modules": {m: True for m in MODULES},
        }
    if isinstance(raw, dict):
        url = str(raw.get("url") or "").strip()
        mods = raw.get("modules")
        if not isinstance(mods, dict):
            mods = {}
        return {
            "enabled": bool(raw.get("enabled", bool(url))),
            "url": url,
            "modules": {m: bool(mods.get(m, True)) for m in MODULES},
        }
    return {"enabled": False, "url": "", "modules": {m: True for m in MODULES}}


def proxy_for(cfg: dict[str, Any], module: str) -> str | None:
    """该模块这次请求该用的代理；None = 直连。"""
    p = normalize_proxy(cfg)
    if not p["enabled"] or not p["url"]:
        return None
    if not p["modules"].get(module, True):
        return None
    return p["url"]


def effective(cfg: dict[str, Any]) -> dict[str, str]:
    """给页面看的两模块实际出口：proxy / direct。"""
    return {m: ("proxy" if proxy_for(cfg, m) else "direct") for m in MODULES}


def validate_url(raw: str) -> tuple[str, str | None]:
    """校验并规范化代理地址。返回 (地址, 错误)。"""
    url = str(raw or "").strip()
    if not url:
        return "", None  # 空地址合法：等于直连
    try:
        p = urlparse(url)
    except ValueError:
        return "", "代理地址格式不对"
    if p.scheme not in ("http", "https"):
        return "", "代理只支持 http:// 或 https://"
    if not p.hostname:
        return "", "代理地址里没有主机名"
    try:
        port = p.port
    except ValueError:
        return "", "代理端口不是数字"
    if port is not None and not (1 <= port <= 65535):
        return "", "代理端口要在 1~65535"
    return url, None