# 已下载库：下载入库（record_work）与元数据写回（update_meta）
# 用法：.venv\Scripts\python.exe tests\test_library_record.py
from __future__ import annotations

import sys
import tempfile
from datetime import datetime
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))

import piext_library as lib  # noqa: E402
import pixiv_watch as pw  # noqa: E402

FAILS = []


def check(name: str, cond: bool, extra: str = "") -> None:
    print(("ok   " if cond else "FAIL ") + name + (f"  [{extra}]" if extra else ""))
    if not cond:
        FAILS.append(name)


DETAIL = {
    # 注意：work_detail 归一化后的字典里没有 id/illustId
    "userId": 6049901,
    "userName": "鬼针草",
    "title": "雫莓露",
    "pageCount": 2,
    "illustType": 0,
    "xRestrict": 0,
    "aiType": 0,
    "tags": {"tags": [{"tag": "オリジナル"}]},
    "createDate": "2026-10-31T05:15:00+00:00",
    "urls": {"original": "https://i.pximg.net/img-original/a/b/151494082_p0.png"},
}


def main() -> int:
    # ---- createDate 解析 ----
    check("ISO 串转时间戳",
          lib.created_at_of(DETAIL) == int(
              datetime.fromisoformat("2026-10-31T05:15:00+00:00").timestamp()),
          str(lib.created_at_of(DETAIL)))
    check("空值返回 None", lib.created_at_of({}) is None)
    check("数字原样", lib.created_at_of({"createDate": 1796000000}) == 1796000000)
    check("数字串原样", lib.created_at_of({"createDate": "1796000000"}) == 1796000000)
    check("乱写返回 None 不抛", lib.created_at_of({"createDate": "昨天"}) is None)
    check("Z 结尾能解析", lib.created_at_of({"createDate": "2026-10-31T05:15:00Z"}) is not None)

    # ---- pid ----
    check("detail 有 id 时取 id", lib.pid_of({"id": 123}) == 123)
    check("detail 有 illustId 时取它", lib.pid_of({"illustId": "456"}) == 456)
    check("都没有返回 0", lib.pid_of({}) == 0)

    with tempfile.TemporaryDirectory(ignore_cleanup_errors=True) as td:
        root = Path(td)
        pw.DB_PATH = root / "t.db"
        pw.db_init()
        work_dir = root / "6049901"
        work_dir.mkdir()
        files = []
        for i in range(2):
            p = work_dir / f"151494082_p{i}_original.png"
            p.write_bytes(b"\x89PNG" + b"0" * 2048)
            files.append(str(p))

        # ---- 下载入库：pid 由调用方传 ----
        n = lib.record_work(root, DETAIL, files, "original", 151494082)
        check("写进 2 张图", n == 2, str(n))
        conn = pw.db_connect()
        check("画师行有名字",
              conn.execute("SELECT name FROM library_artist WHERE folder='6049901'"
                           ).fetchone()["name"] == "鬼针草")
        w = conn.execute("SELECT * FROM library_work WHERE pid=151494082").fetchone()
        check("作品行写进去了", w is not None)
        check("标题写对", w["title"] == "雫莓露")
        check("页数写对", w["page_count"] == 2)
        check("createDate 落成时间戳",
              w["created_at"] == int(datetime.fromisoformat(
                  "2026-10-31T05:15:00+00:00").timestamp()), str(w["created_at"]))
        check("图片行 2 条",
              conn.execute("SELECT COUNT(*) FROM library_image WHERE pid=151494082"
                           ).fetchone()[0] == 2)
        conn.close()

        # ---- 同一作品再写一次不重复 ----
        n2 = lib.record_work(root, DETAIL, files, "original", 151494082)
        conn = pw.db_connect()
        check("重复写入不新增图片行",
              conn.execute("SELECT COUNT(*) FROM library_image WHERE pid=151494082"
                           ).fetchone()[0] == 2)
        check("返回仍是 2（本次处理的文件数）", n2 == 2, str(n2))
        conn.close()

        # ---- 不传 pid 且 detail 没 id：不写、不抛 ----
        n3 = lib.record_work(root, {"userId": 1}, files, "original")
        check("没 pid 时安静返回 0", n3 == 0, str(n3))

        # ---- update_meta：不再被 createDate 搞挂 ----
        lib.update_meta(151494082, {**DETAIL, "title": "改过的标题",
                                    "createDate": "2026-11-01T00:00:00+09:00"})
        conn = pw.db_connect()
        w = conn.execute("SELECT * FROM library_work WHERE pid=151494082").fetchone()
        check("update_meta 改标题", w["title"] == "改过的标题")
        check("update_meta 改 created_at",
              w["created_at"] == int(datetime.fromisoformat(
                  "2026-11-01T00:00:00+09:00").timestamp()), str(w["created_at"]))
        check("update_meta 打 enriched_at", w["enriched_at"] is not None)
        conn.close()

        # ---- scan 能把磁盘上没入库的文件补进来 ----
        p = work_dir / "160000000_p0_regular.jpg"
        p.write_bytes(b"\xff\xd8\xff" + b"0" * 2048)
        r = lib.scan(root)
        check("scan 补进新图", r["new_images"] >= 1, str(r))
        conn = pw.db_connect()
        check("scan 建出作品行",
              conn.execute("SELECT COUNT(*) FROM library_work WHERE pid=160000000"
                           ).fetchone()[0] == 1)
        conn.close()

    print()
    if FAILS:
        print(f"FAILED {len(FAILS)}: {FAILS}")
        return 1
    print("ALL OK")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())