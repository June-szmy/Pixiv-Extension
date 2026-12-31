# 模板开关 / 私聊不糊 / 发送图片规格 / setu 保存不抹 overrides
# 用法：.venv\Scripts\python.exe tests\test_templates_toggle.py
from __future__ import annotations

import asyncio
import json
import sqlite3
import sys
import tempfile
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))

import piext_commands as cmd  # noqa: E402
import piext_sauce as sauce  # noqa: E402
import piext_sender as snd  # noqa: E402
import piext_templates as tpl  # noqa: E402
import piext_web as webmod  # noqa: E402
import pixiv_watch as pw  # noqa: E402

FAILS = []


def check(name: str, cond: bool, extra: str = "") -> None:
    print(("ok   " if cond else "FAIL ") + name + (f"  [{extra}]" if extra else ""))
    if not cond:
        FAILS.append(name)


def test_toggle() -> None:
    base = {"templates": {}}
    m = tpl.toggle_map(base)
    check("默认全开", all(m.values()) and len(m) == len(tpl.DEFAULT_TEMPLATES))

    cfg = {"templates": {"toggle": {"push_tag": False}}}
    check("单条能关", tpl.is_on(cfg, "push_tag") is False)
    check("别的没跟着关", tpl.is_on(cfg, "push_user") is True)

    legacy = {"templates": {"setu_hint_enabled": False}}
    check("老的 setu_hint_enabled 兼容为两条提示都关",
          tpl.is_on(legacy, "setu_hint") is False
          and tpl.is_on(legacy, "setu_hint_query") is False)
    both = {"templates": {"setu_hint_enabled": False,
                          "toggle": {"setu_hint": True}}}
    check("新开关优先于老开关", tpl.is_on(both, "setu_hint") is True)


def test_build_text_toggle() -> None:
    with tempfile.TemporaryDirectory(ignore_cleanup_errors=True) as td:
        db = Path(td) / "t.db"
        pw.DB_PATH = db
        snd.DB_PATH = db
        pw.db_init()
        conn = sqlite3.connect(db)
        conn.row_factory = sqlite3.Row
        conn.execute(
            "INSERT INTO pending(pid, sub_id, target_id, kind, code, url, title,"
            " user_id, user_name, illust_type, page_count, is_r18, is_ai,"
            " bookmark_count, like_count, view_count, tags, images, created_at)"
            " VALUES(1,1,1,'tag','猫耳','','作品',2,'画师',0,1,0,0,0,0,0,'[]','[]',0)")
        conn.commit()
        row = conn.execute("SELECT * FROM pending").fetchone()
        conn.close()

        cfg = {"templates": {}}
        check("推送文案默认有字", bool(snd.build_text(row, cfg)))
        cfg_off = {"templates": {"toggle": {"push_tag": False}}}
        check("关掉后推送文案为空", snd.build_text(row, cfg_off) == "")


def test_sauce_toggle() -> None:
    result = {"hits": [{"similarity": 90.0, "creator": "c", "source": "s",
                        "title": "t", "characters": "", "material": "",
                        "pixiv_id": 1, "url": "u", "index_name": "i"}],
              "best_similarity": 90.0}
    on = sauce.render_message(result, 60, tpl.load_templates({}), {"templates": {}})
    check("搜图结果默认有内容", bool(on.strip()))

    off_head = sauce.render_message(
        result, 60, tpl.load_templates({}),
        {"templates": {"toggle": {"sauce_header": False}}})
    check("关掉开头就没有开头那行", "找到" not in off_head, off_head[:30])

    off_item = sauce.render_message(
        result, 60, tpl.load_templates({}),
        {"templates": {"toggle": {"sauce_item": False}}})
    check("关掉条目就只剩开头", "作者" not in off_item, off_item[:30])


def test_private_blur() -> None:
    # 全局都没写 r18_blur → 群里糊、私聊不糊
    cfg = {"setu": {}}
    check("群里默认糊", cmd.setu_cfg(cfg, "group", 123)["r18_blur"] is True)
    check("私聊默认不糊", cmd.setu_cfg(cfg, "user", 456)["r18_blur"] is False)

    # 私聊覆盖勾上「要糊」→ 生效
    cfg2 = {"setu": {"scope": "global",
                     "overrides": {"private": {"r18_blur": True}}}}
    check("覆盖不看 scope 也生效", cmd.setu_cfg(cfg2, "user", 456)["r18_blur"] is True)

    # 群覆盖关掉糊 → 生效
    cfg3 = {"setu": {"scope": "global",
                     "overrides": {"123": {"r18_blur": False}}}}
    check("群覆盖关糊也生效", cmd.setu_cfg(cfg3, "group", 123)["r18_blur"] is False)

    # 2026-12-08 三态化：scope 总闸已删，覆盖键写了就生效（键缺席 = 继承）
    cfg4 = {"setu": {"overrides": {"123": {"allow_r18": False}}}}
    check("allow_r18 覆盖不再看 scope",
          cmd.setu_cfg(cfg4, "group", 123)["allow_r18"] is False)
    cfg5 = {"setu": {"overrides": {"123": {"allow_r18": False}}}}
    check("没有 scope 键也一样生效",
          cmd.setu_cfg(cfg5, "group", 123)["allow_r18"] is False)
    cfg6 = {"setu": {"overrides": {"123": {"allow_r18": False}}}}
    check("别的群不受影响（继承全局开）",
          cmd.setu_cfg(cfg6, "group", 456)["allow_r18"] is True)


def test_setu_save_keeps_overrides() -> None:
    """保存「点播规则」不能把「限制范围」存的 scope/overrides 抹掉。"""
    with tempfile.TemporaryDirectory(ignore_cleanup_errors=True) as td:
        cfg_path = Path(td) / "config.json"
        cfg_path.write_text(json.dumps({
            "setu": {"scope": "custom",
                     "overrides": {"private": {"r18_blur": True}},
                     "allow_r18": True},
        }, ensure_ascii=False), encoding="utf-8")
        webmod.CONFIG_PATH = cfg_path

        class Req:
            async def json(self):
                return {"allow_ai": True, "img_size": "small"}

        resp = asyncio.run(webmod.h_set_setu(Req()))
        check("保存点播配置 200", resp.status == 200, str(resp.status))
        cfg = json.loads(cfg_path.read_text(encoding="utf-8"))
        st = cfg["setu"]
        check("allow_ai 写进去", st["allow_ai"] is True)
        check("img_size 写进去", st["img_size"] == "small", st.get("img_size"))
        check("scope 没被抹", st.get("scope") == "custom", str(st.get("scope")))
        check("overrides 没被抹",
              st.get("overrides") == {"private": {"r18_blur": True}},
              str(st.get("overrides")))

        class BadReq:
            async def json(self):
                return {"img_size": "huge"}

        resp = asyncio.run(webmod.h_set_setu(BadReq()))
        check("非法规格 400", resp.status == 400)


def test_send_size() -> None:
    cfg = {"setu": {"img_size": "small"}}
    sc = cmd.setu_cfg(cfg, "group", 1)
    check("发送规格读得到", sc["img_size"] == "small")
    check("缺省是 regular", cmd.setu_cfg({"setu": {}}, "group", 1)["img_size"] == "regular")


def test_setu_defaults_sync() -> None:
    """piext_web 里那份 SETU_DEFAULTS 是副本，漏同步会让页面读不到新键。"""
    a = dict(cmd.SETU_DEFAULTS)
    b = dict(webmod.SETU_DEFAULTS)
    only_a = sorted(set(a) - set(b))
    only_b = sorted(set(b) - set(a))
    check("两份 SETU_DEFAULTS 键一致", not only_a and not only_b,
          f"web 缺 {only_a} / web 多 {only_b}")
    diff = {k: (a[k], b[k]) for k in a if k in b and a[k] != b[k]}
    check("两份默认值一致", not diff, str(diff))


def main() -> int:
    test_toggle()
    test_build_text_toggle()
    test_sauce_toggle()
    test_private_blur()
    test_setu_save_keeps_overrides()
    test_send_size()
    test_setu_defaults_sync()

    print()
    if FAILS:
        print(f"FAILED {len(FAILS)}: {FAILS}")
        return 1
    print("ALL OK")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())