# 画师扫描的「排除 AI」开关：默认不排，开了跳过并且不再反复查
# 用法：.venv\Scripts\python.exe tmp\test_user_scan_ai.py
from __future__ import annotations

import asyncio
import sqlite3
import sys
import tempfile
from datetime import datetime, timezone
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

import pixiv_watch as pw  # noqa: E402

FAILS = []


def check(name: str, cond: bool, extra: str = "") -> None:
    print(("ok   " if cond else "FAIL ") + name + (f"  [{extra}]" if extra else ""))
    if not cond:
        FAILS.append(name)


def now_iso() -> str:
    return datetime.now(timezone.utc).isoformat()


class FakeClient:
    def __init__(self):
        self.detail_calls = 0

    async def user_all_pids(self, uid: int):
        return [11, 12]

    async def user_works(self, uid: int, pids):
        return {
            11: {"id": 11, "createDate": now_iso(), "aiType": 2, "xRestrict": 0,
                 "pageCount": 1, "userName": "画师X",
                 "urls": {"original": "https://i.pximg.net/img-original/a_p0.png"},
                 "tags": {"tags": []}},
            12: {"id": 12, "createDate": now_iso(), "aiType": 0, "xRestrict": 0,
                 "pageCount": 1, "userName": "画师X",
                 "urls": {"original": "https://i.pximg.net/img-original/b_p0.png"},
                 "tags": {"tags": []}},
        }

    async def work_detail(self, pid: int):
        self.detail_calls += 1
        return None


def fresh_db(path: Path):
    pw.DB_PATH = path
    pw.db_init()
    return sqlite3.connect(path)


async def run_case(exclude: bool, db_path: Path, label: str) -> None:
    client = FakeClient()
    conn = fresh_db(db_path)
    sub = {"id": 1, "target_id": 100, "code": "555", "name": ""}
    rule = pw.QualityRule(user_max_scan=5, user_shelf_life=0,
                          exclude_ai_user=exclude, img_size="regular")
    added = await pw.scan_user(client, conn, sub, rule)
    conn.commit()
    conn.close()
    rows_c = sqlite3.connect(db_path)
    rows = rows_c.execute("SELECT pid FROM pending ORDER BY pid").fetchall()
    rows_c.close()
    seen_c = sqlite3.connect(db_path)
    seen = seen_c.execute("SELECT pid FROM seen ORDER BY pid").fetchall()
    seen_c.close()
    pids = [r[0] for r in rows]
    seen_pids = [r[0] for r in seen]
    print(f"  [{label}] added={added} pending={pids} seen={seen_pids}")
    return added, pids, seen_pids


async def main() -> int:
    with tempfile.TemporaryDirectory(ignore_cleanup_errors=True) as td:
        # 默认关：AI 照推
        added, pids, seen_pids = await run_case(False, Path(td) / "a.db", "默认关")
        check("默认关时两条都入队", added == 2 and pids == [11, 12], str(pids))

        # 打开：AI 跳过，但标 seen 免得反复查
        added, pids, seen_pids = await run_case(True, Path(td) / "b.db", "开着")
        check("开着时只入队非 AI", added == 1 and pids == [12], str(pids))
        check("被排掉的 AI 也标 seen", seen_pids == [11, 12], str(seen_pids))

    # 默认值：QualityRule 不带参数时是关
    check("QualityRule 默认 exclude_ai_user=False",
          pw.QualityRule().exclude_ai_user is False)
    # build_rule 读得到新键
    r = pw.build_rule({"quality": {"exclude_ai_user": True}})
    check("build_rule 读到 exclude_ai_user", r.exclude_ai_user is True)
    r2 = pw.build_rule({"quality": {}})
    check("build_rule 缺键时为 False", r2.exclude_ai_user is False)

    print()
    if FAILS:
        print(f"FAILED {len(FAILS)}: {FAILS}")
        return 1
    print("ALL OK")
    return 0


if __name__ == "__main__":
    raise SystemExit(asyncio.run(main()))