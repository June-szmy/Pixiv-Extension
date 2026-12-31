# /api/limits 与 /api/rules 的写入语义（替换 / 整单拒绝 / clamp）
# 用法：.venv\Scripts\python.exe tmp\test_limits_api.py
from __future__ import annotations

import asyncio
import hashlib
import json
import sys
import tempfile
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

import piext_web as webmod  # noqa: E402

FAILS = []


def check(name: str, cond: bool, extra: str = "") -> None:
    print(("ok   " if cond else "FAIL ") + name + (f"  [{extra}]" if extra else ""))
    if not cond:
        FAILS.append(name)


class Req:
    def __init__(self, body):
        self._body = body

    async def json(self):
        return self._body


def read(path: Path) -> dict:
    return json.loads(path.read_text(encoding="utf-8"))


def digest(path: Path) -> str:
    return hashlib.sha256(path.read_bytes()).hexdigest()


def seeded_cfg() -> dict:
    return {
        "quality": {"img_size": "regular"},
        "setu": {"overrides": {"111": {"allow_r18": True}, "222": {"allow_ai": True}}},
        "triggers": {"pixiv_auto": {"enabled": True, "groups": [1, 2]}},
        "ratelimit": {"enabled": True, "scope": "custom", "private_unlimited": True,
                      "unlimited_groups": [], "setu": {"cooldown_seconds": 0, "daily_limit": 0},
                      "sauce": {"cooldown_seconds": 0, "daily_limit": 0}},
        "perms": {"private_enabled": True, "groups": [], "users": []},
    }


async def main() -> int:
    with tempfile.TemporaryDirectory() as td:
        cfg_path = Path(td) / "config.json"
        cfg_path.write_text(json.dumps(seeded_cfg(), ensure_ascii=False, indent=4),
                            encoding="utf-8")
        webmod.CONFIG_PATH = cfg_path

        # ---- 1. 正常保存：四块一起写 ----
        body = {
            "overrides": {"333": {"allow_r18": False, "allow_ai": True, "r18_blur": False},
                          "private": {"allow_r18": True}},
            "triggers": {"enabled": False, "groups": ["55", 44]},
            "ratelimit": {"enabled": True, "private_unlimited": False, "scope": "custom",
                          "unlimited_groups": ["9"],
                          "setu": {"cooldown_seconds": 9999, "daily_limit": -5},
                          "sauce": {"cooldown_seconds": 30, "daily_limit": 20}},
            "perms": {"private_enabled": False},
        }
        resp = await webmod.h_set_limits(Req(body))
        check("正常保存 200", resp.status == 200, f"status={resp.status}")
        cfg = read(cfg_path)
        check("不再写 scope 键", "scope" not in cfg["setu"])
        check("overrides 整体替换（旧的两条没了）",
              sorted(cfg["setu"]["overrides"].keys()) == sorted(["333", "private"]),
              str(list(cfg["setu"]["overrides"].keys())))
        check("触发白名单去重排序",
              cfg["triggers"]["pixiv_auto"]["groups"] == [44, 55],
              str(cfg["triggers"]["pixiv_auto"]["groups"]))
        check("触发开关写入", cfg["triggers"]["pixiv_auto"]["enabled"] is False)
        check("冷却上限 clamp 到 3600",
              cfg["ratelimit"]["setu"]["cooldown_seconds"] == 3600,
              str(cfg["ratelimit"]["setu"]["cooldown_seconds"]))
        check("日上限 -5 clamp 到 0",
              cfg["ratelimit"]["setu"]["daily_limit"] == 0,
              str(cfg["ratelimit"]["setu"]["daily_limit"]))
        check("私聊不计次写入", cfg["ratelimit"]["private_unlimited"] is False)
        check("私聊总开关写入", cfg["perms"]["private_enabled"] is False)
        check("perms 其它键没被抹", cfg["perms"].get("groups") == [])

        # ---- 2. 删掉一行覆盖，落盘也要消失 ----
        resp = await webmod.h_set_limits(Req({
            "overrides": {"private": {"allow_r18": True}},
        }))
        check("删行保存 200", resp.status == 200)
        cfg = read(cfg_path)
        check("删掉的覆盖项真的没了", list(cfg["setu"]["overrides"].keys()) == ["private"],
              str(list(cfg["setu"]["overrides"].keys())))

        # ---- 3. 一块不合法 → 400 且一个字节都不写 ----
        before = digest(cfg_path)
        resp = await webmod.h_set_limits(Req({
            "overrides": {"private": {}},
            "triggers": {"enabled": True, "groups": ["abc"]},
        }))
        check("非法群号 400", resp.status == 400, f"status={resp.status}")
        check("非法群号不写盘", digest(cfg_path) == before)

        resp = await webmod.h_set_limits(Req({
            "ratelimit": {"setu": {"cooldown_seconds": "abc"}},
        }))
        check("非数字冷却 400", resp.status == 400)
        check("非数字冷却不写盘", digest(cfg_path) == before)

        resp = await webmod.h_set_limits(Req({
            "overrides": {"123": {"no_hit_action": "乱写"}},
        }))
        check("非法 no_hit_action 400", resp.status == 400, f"status={resp.status}")
        check("非法 no_hit_action 不写盘", digest(cfg_path) == before)

        resp = await webmod.h_set_limits(Req({}))
        check("空请求体 400", resp.status == 400)

        # ---- 4. /api/rules 的 overrides 也是替换（顺手修的旧接口）----
        resp = await webmod.h_set_rules(Req({"overrides": {"999": {"allow_ai": False}}}))
        check("/api/rules 保存 200", resp.status == 200)
        cfg = read(cfg_path)
        check("/api/rules overrides 替换",
              list(cfg["setu"]["overrides"].keys()) == ["999"],
              str(list(cfg["setu"]["overrides"].keys())))

    print()
    if FAILS:
        print(f"FAILED {len(FAILS)}: {FAILS}")
        return 1
    print("ALL OK")
    return 0


if __name__ == "__main__":
    raise SystemExit(asyncio.run(main()))