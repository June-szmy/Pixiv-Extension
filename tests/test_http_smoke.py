# HTTP 冒烟：登录 → 页面 → 配置读取 → /api/limits 400（不跑启动钩子、不写 config）
# 用法：.venv\Scripts\python.exe tmp\test_http_smoke.py
from __future__ import annotations

import asyncio
import json
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))

import piext_web as webmod  # noqa: E402
from aiohttp.test_utils import TestClient, TestServer  # noqa: E402

FAILS = []


def check(name: str, cond: bool, extra: str = "") -> None:
    print(("ok   " if cond else "FAIL ") + name + (f"  [{extra}]" if extra else ""))
    if not cond:
        FAILS.append(name)


async def main() -> int:
    cfg = json.loads((ROOT / "config.json").read_text(encoding="utf-8"))
    pwd = str(cfg.get("web_password") or "piext")

    app = webmod.build_app()
    async with TestClient(TestServer(app)) as client:
        r = await client.post("/api/login", json={"password": pwd})
        check("登录 200", r.status == 200, f"status={r.status}")
        check("登录后带 cookie", bool(client.session.cookie_jar.filter_cookies(
            client.server.make_url("/"))), )

        r = await client.get("/")
        html = await r.text()
        check("/ 200", r.status == 200)
        check("页面有「目标管理」", "目标管理" in html)
        check("页面有「触发与限速」", "触发与限速" in html)
        check("页面有「Pixiv 全局」", "Pixiv 全局" in html)
        check("页面有「推送设置」", "推送设置" in html)
        check("页面有用 exclude_ai_user", "exclude_ai_user" in html)

        r = await client.get("/api/config")
        data = await r.json()
        check("/api/config 200", r.status == 200)
        check("config 有 img_size", "img_size" in data, str(sorted(data)[:4]))
        check("config 有 exclude_ai_user", "exclude_ai_user" in data,
              str(data.get("exclude_ai_user")))
        check("exclude_ai_user 默认关", data.get("exclude_ai_user") is False)

        r = await client.get("/api/rules")
        rules = await r.json()
        check("/api/rules 200", r.status == 200)
        check("rules 不再带 setu_scope", "setu_scope" not in rules)
        check("rules 带 triggers", "triggers" in rules)

        r = await client.get("/api/target_overrides")
        tov = await r.json()
        check("/api/target_overrides 200", r.status == 200)
        check("target_overrides 有两张表",
              "setu_overrides" in tov and "sender_overrides" in tov)

        # 非法请求 → 400，且不写盘（这里只验状态码；写盘不变由单测覆盖）
        before = (ROOT / "config.json").read_bytes()
        r = await client.post("/api/limits", json={"triggers": {"groups": ["abc"]}})
        text = await r.text()
        check("/api/limits 非法群号 400", r.status == 400, f"{r.status} {text[:60]}")
        check("/api/limits 非法请求没写盘",
              (ROOT / "config.json").read_bytes() == before)

        # 无 cookie 的写请求应 401（中间件没被新路由绕过）
        client.session.cookie_jar.clear()
        r = await client.post("/api/limits", json={"triggers": {"enabled": True}})
        check("无登录写 /api/limits 401", r.status == 401, f"status={r.status}")

    print()
    if FAILS:
        print(f"FAILED {len(FAILS)}: {FAILS}")
        return 1
    print("ALL OK")
    return 0


if __name__ == "__main__":
    raise SystemExit(asyncio.run(main()))