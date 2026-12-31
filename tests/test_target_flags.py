# 按目标独立设置 P0.5 的测试：sender.overrides 解析矩阵 + skipped 终态
# 用法：.venv\Scripts\python.exe tests\test_target_flags.py
from __future__ import annotations

import sqlite3
import sys
import tempfile
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))

import piext_sender as snd  # noqa: E402
import pixiv_watch as pw  # noqa: E402

FAILS = []


def check(name: str, cond: bool, extra: str = "") -> None:
    print(("ok   " if cond else "FAIL ") + name + (f"  [{extra}]" if extra else ""))
    if not cond:
        FAILS.append(name)


def fresh_db(path: Path) -> None:
    pw.DB_PATH = path
    snd.DB_PATH = path
    pw.db_init()


# ---------------------------------------------------------------- 解析矩阵（纯函数）
def test_resolution() -> None:
    # 全局：R18 开、AI 关（sender_cfg 的默认形状）
    s = {
        "allow_r18": True, "allow_ai": False,
        "r18_blur": True, "r18_send_image": True,
        "split_text_image": True,
        "overrides": {
            # 群 123：R18 强制关
            "123": {"allow_r18": False},
            # 私聊：AI 强制开
            "private": {"allow_ai": True},
            # 群 456：只动模糊，内容两键缺席 = 继承全局
            "456": {"r18_blur": False},
            # 群 788：图文合并（分行强制关）
            "788": {"split_text_image": False},
        },
    }

    tc = snd.sender_target_cfg(s, "group", 123)
    check("群覆盖：R18 强制关", tc["allow_r18"] is False)
    check("群覆盖：AI 键缺席 = 继承全局", tc["allow_ai"] is False)
    check("群覆盖：r18_blur 键缺席 = 继承全局", tc["r18_blur"] is True)
    check("群覆盖：图文分行键缺席 = 继承全局", tc["split_text_image"] is True)

    tc = snd.sender_target_cfg(s, "group", 788)
    check("推送图文分行可按目标强制关", tc["split_text_image"] is False)
    check("图文分行关不影响内容准入", tc["allow_r18"] is True)

    tc = snd.sender_target_cfg(s, "user", 999)
    check("私聊统一走 private 键", tc["allow_ai"] is True)
    check("私聊：R18 继承全局", tc["allow_r18"] is True)

    tc = snd.sender_target_cfg(s, "group", 789)
    check("不在表里的群：全继承", tc["allow_r18"] is True and tc["allow_ai"] is False)

    tc = snd.sender_target_cfg(s, "group", 456)
    check("只写模糊不影响内容准入", tc["allow_r18"] is True and tc["r18_blur"] is False)

    # 显式 false 与键缺席分开：空表 ≡ 全继承
    tc = snd.sender_target_cfg({"allow_r18": True, "allow_ai": False,
                                "r18_blur": True, "r18_send_image": True,
                                "split_text_image": True,
                                "overrides": {}}, "group", 123)
    check("空覆盖表 = 全继承", tc["allow_r18"] is True and tc["allow_ai"] is False)

    # 目标 × 全局 × 覆盖 × 内容 的拒绝矩阵
    cases = [
        # (kind, no, is_r18, is_ai, 期望)
        ("group", 123, 1, 0, "R18"),   # 群 123 关 R18 → R18 行被拒
        ("group", 123, 0, 1, "AI"),    # 全局 AI 关 → AI 行被拒
        ("group", 123, 0, 0, ""),      # 普通行放行
        ("user", 999, 0, 1, ""),       # 私聊开了 AI → AI 行放行
        ("user", 999, 1, 0, ""),       # 私聊 R18 继承全局开 → 放行
        ("group", 789, 1, 0, ""),      # 没例外的群：全局开 → 放行
        ("group", 456, 1, 0, ""),      # 只动模糊的群：内容照放
    ]
    for kind, no, r18, ai, want in cases:
        got = snd.target_reject_reason(s, kind, no, r18, ai)
        check(f"矩阵 {kind}:{no} r18={r18} ai={ai} → {want!r}",
              got == want, f"got {got!r}")

    # 阶梯从严：r18_send_image 开也救不了 allow_r18 关的内容
    s2 = dict(s)
    s2 = {**s, "overrides": {"123": {"allow_r18": False, "r18_send_image": True}}}
    got = snd.target_reject_reason(s2, "group", 123, 1, 0)
    check("矛盾组合从严：内容关则整体拒", got == "R18", f"got {got!r}")


# ---------------------------------------------------------------- skipped 终态（临时库）
def test_skipped_lifecycle() -> None:
    with tempfile.TemporaryDirectory(ignore_cleanup_errors=True) as td:
        fresh_db(Path(td) / "t.db")
        conn = pw.db_connect()
        conn.execute(
            "INSERT INTO target(kind, target_id, name, created_at)"
            " VALUES('group', 123, '群A', 0)")
        conn.execute(
            "INSERT INTO target(kind, target_id, name, created_at)"
            " VALUES('user', 999, '某人', 0)")
        conn.commit()
        t_group = conn.execute(
            "SELECT id FROM target WHERE kind='group'").fetchone()["id"]
        t_user = conn.execute(
            "SELECT id FROM target WHERE kind='user'").fetchone()["id"]

        def add_pending(pid: int, target_id: int, is_r18: int, is_ai: int) -> int:
            conn.execute(
                "INSERT INTO pending(pid, sub_id, target_id, kind, code, url,"
                " title, user_id, user_name, illust_type, page_count,"
                " is_r18, is_ai, created_at)"
                " VALUES(?,?,?,?,?,?,?,?,?,?,?,?,?,?)",
                (pid, 1, target_id, "tag", "x", "", "", 0, "", 0, 1,
                 is_r18, is_ai, 0),
            )
            conn.commit()
            return conn.execute("SELECT id FROM pending WHERE pid=?",
                                 (pid,)).fetchone()["id"]

        id_r18 = add_pending(101, t_group, 1, 0)   # 群A 的 R18 行（覆盖关）
        id_ai = add_pending(102, t_group, 0, 1)    # 群A 的 AI 行（全局关）
        id_ok = add_pending(103, t_group, 0, 0)    # 普通行
        id_priv = add_pending(104, t_user, 0, 1)   # 私聊的 AI 行（private 开）

        # fetch_pending 不再做内容过滤：全局关 AI 也照样取出来
        rows = snd.fetch_pending(10)
        pids = sorted(r["pid"] for r in rows)
        check("取行不再按全局内容过滤", pids == [101, 102, 103, 104], str(pids))

        # 模拟 run_once 的逐行判（同一份配置快照）
        s = snd.sender_cfg({
            "sender": {
                "allow_r18": True, "allow_ai": False,
                "overrides": {"123": {"allow_r18": False},
                              "private": {"allow_ai": True}},
            }
        })
        kept, skipped = [], []
        for r in rows:
            why = snd.target_reject_reason(
                s, r["target_kind"], r["target_no"], r["is_r18"], r["is_ai"])
            (skipped if why else kept).append((r["pid"], why))
        check("被拒的是 101(R18) 和 102(AI)",
              sorted(skipped) == [(101, "R18"), (102, "AI")], str(skipped))
        check("放行 103/104", sorted(p for p, _ in kept) == [103, 104])

        # 置位后离队：sent 不动、skipped=1、不再被取到
        snd.mark_skipped(id_r18)
        snd.mark_skipped(id_ai)
        c = pw.db_connect()
        row = c.execute("SELECT sent, skipped FROM pending WHERE id=?",
                        (id_r18,)).fetchone()
        check("置位后 sent 仍为 0（不是发过）", row["sent"] == 0)
        check("置位后 skipped=1", row["skipped"] == 1)
        c.close()

        rows2 = snd.fetch_pending(10)
        pids2 = sorted(r["pid"] for r in rows2)
        check("被拒行不再进批次，队列不被占住", pids2 == [103, 104], str(pids2))

        # 老库迁移：新列由 _migrate 补上
        cols = {r["name"] for r in pw.db_connect().execute(
            "PRAGMA table_info(pending)")}
        check("skipped 列存在（新库自带）", "skipped" in cols)

        # 终态重判保护：再跑一遍判，被拒行已不在队里，不会被重复置位
        rows3 = snd.fetch_pending(10)
        check("重跑批次取不到被拒行", 101 not in [r["pid"] for r in rows3])


# ---------------------------------------------------------------- 重试只补图（text_sent）
def test_text_retry_flag() -> None:
    with tempfile.TemporaryDirectory(ignore_cleanup_errors=True) as td:
        fresh_db(Path(td) / "t.db")
        conn = pw.db_connect()
        conn.execute(
            "INSERT INTO target(kind, target_id, name, created_at)"
            " VALUES('group', 123, '群A', 0)")
        conn.commit()
        t_group = conn.execute(
            "SELECT id FROM target WHERE kind='group'").fetchone()["id"]
        conn.execute(
            "INSERT INTO pending(pid, sub_id, target_id, kind, code, url,"
            " title, user_id, user_name, illust_type, page_count,"
            " is_r18, is_ai, created_at)"
            " VALUES(?,?,?,?,?,?,?,?,?,?,?,?,?,?)",
            (201, 1, t_group, "tag", "x", "", "", 0, "", 0, 1, 0, 0, 0),
        )
        conn.commit()
        rid = conn.execute("SELECT id FROM pending WHERE pid=201").fetchone()["id"]

        row = snd.fetch_pending(10)[0]
        check("新行 text_sent=0（首轮要发文字）", row["text_sent"] == 0)

        # 模拟首轮：文字发出成功、图片失败留队
        snd.mark_text_sent(rid)
        snd.mark_failed(rid, "图片失败")
        row = snd.fetch_pending(10)[0]
        check("文字发出后标记置位", row["text_sent"] == 1)
        check("失败留队不置 sent", row["sent"] == 0)
        check("重试计数在涨", row["send_try"] == 1)

        # text_sent 不影响行进批次（重试轮照常取到，只补图）
        check("标记行仍在批次里", [r["pid"] for r in snd.fetch_pending(10)] == [201])


# ---------------------------------------------------------------- 老库补列（迁移）
def test_migrate_old_db() -> None:
    with tempfile.TemporaryDirectory(ignore_cleanup_errors=True) as td:
        path = Path(td) / "old.db"
        conn = sqlite3.connect(path)
        # 手搓一个没有 skipped/send_try 的老 pending 表
        conn.execute(
            "CREATE TABLE pending (id INTEGER PRIMARY KEY AUTOINCREMENT,"
            " pid INTEGER NOT NULL, sub_id INTEGER NOT NULL,"
            " target_id INTEGER NOT NULL DEFAULT 0, kind TEXT NOT NULL,"
            " code TEXT NOT NULL, url TEXT NOT NULL, title TEXT DEFAULT '',"
            " user_id INTEGER NOT NULL DEFAULT 0, user_name TEXT DEFAULT '',"
            " illust_type INTEGER NOT NULL DEFAULT 0,"
            " page_count INTEGER NOT NULL DEFAULT 1,"
            " is_r18 INTEGER NOT NULL DEFAULT 0,"
            " is_ai INTEGER NOT NULL DEFAULT 0,"
            " created_at INTEGER NOT NULL,"
            " sent INTEGER NOT NULL DEFAULT 0, sent_at INTEGER,"
            " UNIQUE(pid, sub_id, target_id))"
        )
        conn.commit()
        conn.close()

        fresh_db(path)  # db_init 会对老表跑 _migrate
        cols = {r["name"] for r in pw.db_connect().execute(
            "PRAGMA table_info(pending)")}
        check("老库启动后补上 skipped", "skipped" in cols)
        check("老库启动后补上 text_sent", "text_sent" in cols)
        check("老库补列后缺省为 0", pw.db_connect().execute(
            "SELECT skipped, text_sent FROM pending LIMIT 1").fetchone() is None)


def main() -> int:
    test_resolution()
    test_skipped_lifecycle()
    test_text_retry_flag()
    test_migrate_old_db()
    if FAILS:
        print(f"\n{len(FAILS)} 项失败")
        return 1
    print("\n全部通过")
    return 0


if __name__ == "__main__":
    sys.exit(main())
