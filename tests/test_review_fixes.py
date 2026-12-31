# 2026-12-08 代码审查报告里已修项的回归测试
# 用法：.venv\Scripts\python.exe tests\test_review_fixes.py
from __future__ import annotations

import asyncio
import sqlite3
import sys
import tempfile
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))

import piext_commands as cmd  # noqa: E402
import piext_download as dl  # noqa: E402
import piext_library as lib  # noqa: E402
import piext_migrate as mg  # noqa: E402
import piext_sender as snd  # noqa: E402
import pixiv_watch as pw  # noqa: E402

FAILS = []


def check(name: str, cond: bool, extra: str = "") -> None:
    print(("ok   " if cond else "FAIL ") + name + (f"  [{extra}]" if extra else ""))
    if not cond:
        FAILS.append(name)


def fresh_db(path: Path) -> None:
    pw.DB_PATH = path
    snd.DB_PATH = path          # sender 有自己的 DB_PATH 常量，得一起指过去
    lib.pw.DB_PATH = path
    pw.db_init()


# ---------------------------------------------------------------- R-18G
def test_r18g() -> None:
    detail = {"id": 1, "xRestrict": 2, "pageCount": 1, "illustType": 0,
              "userId": 1, "userName": "a", "title": "t", "tags": {"tags": []}}
    info = cmd._info_from_detail(detail)
    check("xRestrict=2 判成 R18", info.is_r18 is True)

    rule = pw.QualityRule(min_bookmark=0, min_book_per_hour=0, min_book_rate=0,
                          general_target=1.0, r18_target=1.5, min_age_hours=0)
    ok, _ = pw.check_tag_work(info, rule)
    # R-18G 现在走 r18_target(1.5) 而不是 general_target(1.0)
    check("R-18G 用 r18 系数",
          pw.work_target(info.is_ai, info.is_r18, rule) == 1.5,
          str(pw.work_target(info.is_ai, info.is_r18, rule)))

    info1 = cmd._info_from_detail({**detail, "xRestrict": 1})
    info0 = cmd._info_from_detail({**detail, "xRestrict": 0})
    check("xRestrict=1 仍是 R18", info1.is_r18 is True)
    check("xRestrict=0 不是 R18", info0.is_r18 is False)


# ---------------------------------------------------------------- 发送失败留队
def test_send_retry() -> None:
    with tempfile.TemporaryDirectory(ignore_cleanup_errors=True) as td:
        fresh_db(Path(td) / "t.db")
        conn = pw.db_connect()
        conn.execute(
            "INSERT INTO pending(pid, sub_id, target_id, kind, code, url, title,"
            " user_id, user_name, illust_type, page_count, is_r18, is_ai,"
            " bookmark_count, like_count, view_count, tags, images, created_at)"
            " VALUES(?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)",
            (99, 1, 1, "tag", "x", "", "", 0, "", 0, 1, 0, 0, 0, 0, 0, "[]", "[]", 0),
        )
        row_id = conn.execute("SELECT id FROM pending WHERE pid=99").fetchone()["id"]
        conn.commit()
        conn.close()

        def sent_flag() -> int:
            c = pw.db_connect()
            v = c.execute("SELECT sent FROM pending WHERE id=?", (row_id,)).fetchone()["sent"]
            c.close()
            return v

        def tries() -> int:
            c = pw.db_connect()
            v = c.execute("SELECT send_try FROM pending WHERE id=?",
                          (row_id,)).fetchone()["send_try"]
            c.close()
            return v

        check("失败一次后仍在队列", snd.mark_failed(row_id, "测试") is False
              and sent_flag() == 0)
        check("send_try 记到 1", tries() == 1, str(tries()))
        snd.mark_failed(row_id, "测试")
        check("第二次仍在队列", sent_flag() == 0)
        gave_up = snd.mark_failed(row_id, "测试")
        check("第三次才放弃并置 sent", gave_up is True and sent_flag() == 1)
        check("放弃时 send_try 落到 3", tries() == 3, str(tries()))


# ---------------------------------------------------------------- 残留中间文件
def test_pid_scan() -> None:
    with tempfile.TemporaryDirectory() as td:
        d = Path(td)
        (d / "123_p0_original.jpg").write_bytes(b"0" * 2048)
        (d / "456.zip").write_bytes(b"0" * 2048)
        (d / "789_p0_original.jpg.part").write_bytes(b"0" * 2048)
        got = pw and dl.pids_already_downloaded(d)
        check("真作品算已下过", 123 in got)
        check("残留 .zip 不算", 456 not in got)
        check("残留 .part 不算", 789 not in got, str(sorted(got)))


# ---------------------------------------------------------------- 标签扫描失败重试
def test_tag_detail_fail() -> None:
    class FakeClient:
        def __init__(self):
            self.calls = 0

        async def search_tag_body(self, tag, mode="all", max_pages=5, s_mode="s_tag"):
            return [{"id": 555}], {}

        async def search_tag(self, tag, mode="all", max_pages=5):
            return []

        async def work_detail(self, pid):
            self.calls += 1
            return {}

    async def run():
        with tempfile.TemporaryDirectory(ignore_cleanup_errors=True) as td:
            fresh_db(Path(td) / "t.db")
            pw._DETAIL_FAILS.clear()
            client = FakeClient()
            sub = {"id": 1, "target_id": 7, "code": "标签", "name": ""}
            rule = pw.QualityRule()
            conn = pw.db_connect()
            await pw.scan_tag(client, conn, sub, rule, set())
            conn.close()
            c = pw.db_connect()
            n1 = c.execute("SELECT COUNT(*) FROM seen WHERE pid=555").fetchone()[0]
            c.close()
            check("第一次拿不到详情：不标 seen", n1 == 0, str(n1))

            conn = pw.db_connect()
            await pw.scan_tag(client, conn, sub, rule, set())
            conn.close()
            c = pw.db_connect()
            n2 = c.execute("SELECT COUNT(*) FROM seen WHERE pid=555").fetchone()[0]
            c.close()
            check("第二次还拿不到：才认定没有这个作品", n2 == 1, str(n2))

    asyncio.run(run())


# ---------------------------------------------------------------- 迁移事务边界
def test_migrate_rerun() -> None:
    with tempfile.TemporaryDirectory(ignore_cleanup_errors=True) as td:
        root = Path(td) / "lib"
        root.mkdir()
        (root / "画师甲").mkdir()
        (root / "画师甲" / "123_p0_original.jpg").write_bytes(b"0" * 2048)
        fresh_db(Path(td) / "t.db")
        conn = pw.db_connect()
        conn.execute("INSERT INTO library_work(pid, folder, uid, page_count, downloaded_at)"
                     " VALUES(123, '画师甲', NULL, 1, 0)")
        conn.execute("INSERT INTO library_image(pid, page, file, bytes, size, missing)"
                     " VALUES(123, 0, '画师甲/123_p0_original.jpg', 2048, 'original', 0)")
        conn.execute("INSERT INTO library_artist(folder, uid, name, name_at)"
                     " VALUES('画师甲', NULL, '画师甲', 0)")
        conn.commit()
        conn.close()

        mg.PLAN_DIR = Path(td) / "plans"
        plan = {"items": [{"from": "画师甲", "target": "999", "action": "rename",
                           "files": 1, "bytes": 2048}],
                "summary": {}}

        # 模拟「文件已经搬走、库里还是旧前缀」的中断现场
        (root / "999").mkdir()
        (root / "999" / "123_p0_original.jpg").write_bytes(b"0" * 2048)
        (root / "画师甲" / "123_p0_original.jpg").unlink()
        (root / "画师甲").rmdir()

        r = mg.run_plan(root, plan, dry_run=False)
        check("重跑时把已搬目录计为跳过", r["skipped"] == 1, str(r["skipped"]))
        conn = pw.db_connect()
        folder = conn.execute("SELECT folder FROM library_work WHERE pid=123").fetchone()[0]
        path = conn.execute("SELECT file FROM library_image WHERE pid=123").fetchone()[0]
        conn.close()
        check("重跑也把库里的旧前缀改掉", folder == "999", folder)
        check("图片路径跟着改", path == "999/123_p0_original.jpg", path)


# ---------------------------------------------------------------- 回滚路径白名单
def test_rollback_guard() -> None:
    src = (ROOT / "piext_web.py").read_text(encoding="utf-8")
    check("回滚有路径白名单", "relative_to(plan_dir)" in src)
    check("回滚也查下载任务", "还有下载任务在跑" in src)
    check("暂停队列改用 update_config",
          "await update_config(_apply)" in src)


def main() -> int:
    test_r18g()
    test_send_retry()
    test_pid_scan()
    test_tag_detail_fail()
    test_migrate_rerun()
    test_rollback_guard()

    print()
    if FAILS:
        print(f"FAILED {len(FAILS)}: {FAILS}")
        return 1
    print("ALL OK")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
