"""#图 / #搜图 的冷却与日上限：落库计数，重启不清零；超管永远豁免。"""
from __future__ import annotations

import time
from typing import Any

import pixiv_watch as pw

DEFAULTS: dict[str, Any] = {
    "enabled": True,
    "scope": "global",
    "unlimited_groups": [],
    "private_unlimited": True,
    "setu": {"cooldown_seconds": 10, "daily_limit": 30},
    "sauce": {"cooldown_seconds": 30, "daily_limit": 20},
}


def cfg_of(cfg: dict[str, Any]) -> dict[str, Any]:
    raw = cfg.get("ratelimit") or {}
    out = {k: (dict(v) if isinstance(v, dict) else v) for k, v in DEFAULTS.items()}
    for k, v in raw.items():
        if isinstance(v, dict) and isinstance(out.get(k), dict):
            out[k].update(v)
        elif k in out:
            out[k] = v
    return out


def _today() -> str:
    return time.strftime("%Y-%m-%d")


def _cmd_cfg(rc: dict[str, Any], cmd: str) -> dict[str, Any]:
    per = rc.get(cmd) or {}
    return {
        "cooldown_seconds": max(0.0, float(per.get("cooldown_seconds") or 0)),
        "daily_limit": max(0, int(per.get("daily_limit") or 0)),
    }


def hit(cfg: dict[str, Any], cmd: str, kind: str, target: int, user: int,
        is_admin: bool = False) -> tuple[bool, str]:
    """放行就顺便计数；不放行返回 (False, 给用户的话)。"""
    if is_admin:
        return True, ""
    rc = cfg_of(cfg)
    if not rc.get("enabled", True):
        return True, ""
    if kind in ("user", "private") and rc.get("private_unlimited", True):
        return True, ""
    if rc.get("scope") == "custom":
        groups = {str(g) for g in (rc.get("unlimited_groups") or [])}
        if str(target) in groups:
            return True, ""
    per = _cmd_cfg(rc, cmd)
    now = time.time()
    day = _today()
    with pw.db_connect() as conn:
        row = conn.execute(
            "SELECT last_at FROM cmd_cooldown WHERE cmd=? AND target=? AND user=?",
            (cmd, str(target), str(user)),
        ).fetchone()
        if per["cooldown_seconds"] and row:
            left = per["cooldown_seconds"] - (now - float(row["last_at"]))
            if left > 0:
                return False, f"冷却中，还有 {int(left) + 1} 秒"
        used = conn.execute(
            "SELECT count FROM cmd_usage WHERE day=? AND cmd=? AND target=? AND user=?",
            (day, cmd, str(target), str(user)),
        ).fetchone()
        used_n = int(used["count"]) if used else 0
        if per["daily_limit"] and used_n >= per["daily_limit"]:
            return False, f"今天的 {per['daily_limit']} 次用完了（{cmd}）"
        conn.execute(
            "INSERT INTO cmd_cooldown(cmd, target, user, last_at) VALUES(?,?,?,?) "
            "ON CONFLICT(cmd, target, user) DO UPDATE SET last_at=excluded.last_at",
            (cmd, str(target), str(user), now),
        )
        conn.execute(
            "INSERT INTO cmd_usage(day, cmd, target, user, count) VALUES(?,?,?,?,1) "
            "ON CONFLICT(day, cmd, target, user) DO UPDATE SET count=count+1",
            (day, cmd, str(target), str(user)),
        )
        conn.commit()
    return True, ""