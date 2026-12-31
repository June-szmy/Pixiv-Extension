# 订阅类型过滤（kind=user/tag）与批量管理接口（/api/subs/batch）
# 用法：.venv\Scripts\python.exe tests\test_subs_batch.py
from __future__ import annotations

import asyncio
import json
import sys
import tempfile
import time
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))

import piext_web as webmod  # noqa: E402
import pixiv_watch as pw  # noqa: E402
from aiohttp.test_utils import TestClient, TestServer  # noqa: E402

FAILS = []


def check(name: str, cond: bool, extra: str = "") -> None:
    print(("ok   " if cond else "FAIL ") + name + (f"  [{extra}]" if extra else ""))
    if not cond:
        FAILS.append(name)


async def run_tests() -> int:
    cfg = json.loads((ROOT / "config.json").read_text(encoding="utf-8"))
    pwd = str(cfg.get("web_password") or "piext")

    orig_db = pw.DB_PATH
    with tempfile.TemporaryDirectory(ignore_cleanup_errors=True) as td:
        pw.DB_PATH = Path(td) / "subs_test.db"
        try:
            pw.db_init()
            now = int(time.time())
            with pw.db_connect() as conn:
                conn.execute(
                    "INSERT INTO target(kind,target_id,enabled,created_at) VALUES('group','10001',1,?)",
                    (now,),
                )
                conn.execute(
                    "INSERT INTO target(kind,target_id,enabled,created_at) VALUES('group','10002',1,?)",
                    (now,),
                )
                conn.execute(
                    "INSERT INTO sub(kind,code,name,enabled,created_at,target_id) "
                    "VALUES('user','90001','画师甲',1,?,1)",
                    (now,),
                )
                conn.execute(
                    "INSERT INTO sub(kind,code,name,enabled,created_at,target_id) "
                    "VALUES('user','90002','画师乙',0,?,2)",
                    (now,),
                )
                conn.commit()

            app = webmod.build_app()
            async with TestClient(TestServer(app)) as client:
                r = await client.post("/api/login", json={"password": pwd})
                check("登录 200", r.status == 200)

                # 1. 批量添加画师（含链接提取、重复、无效）
                r = await client.post("/api/subs/batch", json={
                    "action": "add",
                    "target_id": 1,
                    "kind": "user",
                    "codes": [
                        "90001",
                        "https://www.pixiv.net/users/90003",
                        "https://www.pixiv.net/en/users/90004?p=1",
                        "not_a_uid",
                    ],
                })
                d = await r.json()
                check("批量添画师 200", r.status == 200 and d.get("ok") is True, str(d))
                check("批量添画师 added=2 existed=1 invalid=1",
                      d.get("added") == 2 and d.get("existed") == 1 and d.get("invalid") == ["not_a_uid"],
                      str(d))

                # 2. 批量添加标签（含空格与重复）
                r = await client.post("/api/subs/batch", json={
                    "action": "add",
                    "target_id": 1,
                    "kind": "tag",
                    "codes": ["Blue Archive", "原创", "Blue Archive"],
                })
                d = await r.json()
                check("批量添标签 200", r.status == 200 and d.get("added") == 2 and d.get("existed") == 0, str(d))

                # 3. GET /api/subs 按 kind / q 过滤 + counts / all_total / page clamp
                r = await client.get("/api/subs?target=1&page=9&size=10")
                d = await r.json()
                check("全部列表 counts 正确",
                      d.get("total") == 5 and d.get("all_total") == 5
                      and d.get("counts") == {"user": 3, "tag": 2, "all": 5},
                      str(d))
                check("越界页码夹回第 1 页", d.get("page") == 1 and len(d.get("items", [])) == 5)

                r = await client.get("/api/subs?target=1&kind=user&page=1&size=10")
                du = await r.json()
                check("只看画师过滤正确",
                      du.get("total") == 3 and du.get("all_total") == 5
                      and all(x["kind"] == "user" for x in du["items"]),
                      str(du["counts"]))

                r = await client.get("/api/subs?target=1&kind=tag&page=1&size=10")
                dt = await r.json()
                check("只看标签过滤正确",
                      dt.get("total") == 2 and dt.get("all_total") == 5
                      and all(x["kind"] == "tag" for x in dt["items"]),
                      str(dt["counts"]))

                r = await client.get("/api/subs?target=1&kind=user&q=90001")
                dq = await r.json()
                check("类型+搜索联合过滤 counts 反映搜索命中",
                      dq.get("total") == 1 and dq.get("all_total") == 5
                      and dq.get("counts") == {"user": 1, "tag": 0, "all": 1},
                      str(dq["counts"]))

                # 4. 批量停用 / 启用
                sub_90001_id = dq["items"][0]["id"]
                tag_ids = [x["id"] for x in dt["items"]]
                r = await client.post("/api/subs/batch", json={
                    "action": "disable",
                    "ids": [sub_90001_id, *tag_ids],
                })
                dd = await r.json()
                check("批量停用 3 条", r.status == 200 and dd.get("affected") == 3, str(dd))

                r = await client.get("/api/subs?target=1&kind=tag")
                dt2 = await r.json()
                check("停用状态已落库", all(x["enabled"] == 0 for x in dt2["items"]))

                r = await client.post("/api/subs/batch", json={
                    "action": "enable",
                    "ids": tag_ids,
                })
                de = await r.json()
                check("批量启用 2 条", r.status == 200 and de.get("affected") == 2, str(de))

                # 5. 批量复制（保留画师名与状态，跳过已存在和同目标）
                user_90002_row = (await (await client.get("/api/subs?target=2")).json())["items"][0]
                r = await client.post("/api/subs/batch", json={
                    "action": "copy",
                    "ids": [sub_90001_id, user_90002_row["id"], *tag_ids],
                    "dest_target_id": 2,
                })
                dc = await r.json()
                check("批量复制结果正确",
                      r.status == 200 and dc.get("affected") == 3
                      and dc.get("same_target") == 1 and dc.get("existed") == 0,
                      str(dc))

                t2_all = (await (await client.get("/api/subs?target=2")).json())["items"]
                copied_90001 = [x for x in t2_all if x["code"] == "90001"]
                check("复制保留 name 和 enabled=0",
                      len(copied_90001) == 1 and copied_90001[0]["name"] == "画师甲"
                      and copied_90001[0]["enabled"] == 0,
                      str(copied_90001))

                # 6. 批量移动（目的已有 90001 -> existed=1 且仍移除源订阅；90003 新增并移除源）
                r = await client.get("/api/subs?target=1&kind=user&q=90003")
                id_90003 = (await r.json())["items"][0]["id"]
                r = await client.post("/api/subs/batch", json={
                    "action": "move",
                    "ids": [sub_90001_id, id_90003],
                    "dest_target_id": 2,
                })
                dm = await r.json()
                check("批量移动结果正确",
                      r.status == 200 and dm.get("affected") == 1
                      and dm.get("existed") == 1 and dm.get("removed") == 2,
                      str(dm))
                t1_after_move = await (await client.get("/api/subs?target=1")).json()
                check("移动后源目标减少 2 条", t1_after_move.get("all_total") == 3, str(t1_after_move["all_total"]))

                # 7. 批量删除
                r = await client.post("/api/subs/batch", json={
                    "action": "delete",
                    "ids": tag_ids,
                })
                ddel = await r.json()
                check("批量删除 2 条", r.status == 200 and ddel.get("affected") == 2, str(ddel))
                t1_after_del = await (await client.get("/api/subs?target=1")).json()
                check("删除后目标 1 剩 1 条", t1_after_del.get("all_total") == 1, str(t1_after_del["all_total"]))

                # 8. 异常参数校验 400
                r = await client.post("/api/subs/batch", json={"action": "unknown", "ids": [1]})
                check("不支持的 action 返回 400", r.status == 400)
                r = await client.post("/api/subs/batch", json={"action": "copy", "ids": [1], "dest_target_id": 9999})
                check("不存在的 dest_target_id 返回 400", r.status == 400)
        finally:
            pw.DB_PATH = orig_db

    return 1 if FAILS else 0


if __name__ == "__main__":
    rc = asyncio.run(run_tests())
    if FAILS:
        print(f"\nFAIL: {len(FAILS)} 项未通过：{FAILS}")
        sys.exit(1)
    print("\nALL OK")
    sys.exit(rc)
