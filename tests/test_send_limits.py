# 发图张数：0 = 全发；单条消息张数可设（硬上限 10，超过分条）
# 用法：.venv\Scripts\python.exe tests\test_send_limits.py
from __future__ import annotations

import asyncio
import json
import sys
import tempfile
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))

import piext_commands as cmd  # noqa: E402
import piext_sender as snd  # noqa: E402
import piext_web as webmod  # noqa: E402

FAILS = []


def check(name: str, cond: bool, extra: str = "") -> None:
    print(("ok   " if cond else "FAIL ") + name + (f"  [{extra}]" if extra else ""))
    if not cond:
        FAILS.append(name)


class FakeBot:
    def __init__(self):
        self.batches = []

    async def send_images(self, kind, target, paths):
        self.batches.append([Path(p).name for p in paths])
        return True


def test_chunks() -> None:
    check("23 张按 10 分三批",
          [len(c) for c in cmd._chunks(list(range(23)), 10)] == [10, 10, 3],
          str([len(c) for c in cmd._chunks(list(range(23)), 10)]))
    check("7 张按 5 分两批",
          [len(c) for c in cmd._chunks(list(range(7)), 5)] == [5, 2])
    check("空列表不出批", cmd._chunks([], 10) == [])


def test_batch_send() -> None:
    tmp = Path(tempfile.mkdtemp())
    files = []
    for i in range(12):
        p = tmp / f"t{i}.jpg"
        p.write_bytes(b"\xff\xd8\xff" + b"0" * 4096)
        files.append(p)

    async def run():
        bot = FakeBot()
        for chunk in cmd._chunks(files, 10):
            ok, _why = await cmd._send_images_smart(bot, "user", 1, chunk,
                                                    {"sender": {}})
            assert ok
        return bot

    bot = asyncio.run(run())
    check("12 张按 10+2 两条消息", [len(b) for b in bot.batches] == [10, 2],
          str([len(b) for b in bot.batches]))
    for p in files:
        p.unlink(missing_ok=True)


def test_sender_cfg_clamp() -> None:
    check("推送单条默认 10", snd.sender_cfg({"sender": {}})["per_msg_limit"] == 10)
    check("推送单条超 10 被夹到 10",
          snd.sender_cfg({"sender": {"per_msg_limit": 99}})["per_msg_limit"] == 10)
    check("推送单条 0 也被抬到 1",
          snd.sender_cfg({"sender": {"per_msg_limit": 0}})["per_msg_limit"] == 1)
    check("推送单条能设 3",
          snd.sender_cfg({"sender": {"per_msg_limit": 3}})["per_msg_limit"] == 3)


def test_setu_limits_api() -> None:
    lo, hi = webmod.SETU_INT_KEYS["max_images"]
    check("点播最多发几张下限是 0", lo == 0, f"{lo}~{hi}")
    lo2, hi2 = webmod.SETU_INT_KEYS["per_msg_limit"]
    check("点播单条张数 1~10", (lo2, hi2) == (1, 10), f"{lo2}~{hi2}")

    with tempfile.TemporaryDirectory(ignore_cleanup_errors=True) as td:
        cfg_path = Path(td) / "config.json"
        cfg_path.write_text(json.dumps({"setu": {}}, ensure_ascii=False),
                            encoding="utf-8")
        webmod.CONFIG_PATH = cfg_path

        class Req:
            def __init__(self, body):
                self.body = body

            async def json(self):
                return self.body

        r = asyncio.run(webmod.h_set_setu(Req({"max_images": 0})))
        check("max_images=0 能存", r.status == 200, str(r.status))
        cfg = json.loads(cfg_path.read_text(encoding="utf-8"))
        check("存进去是 0", cfg["setu"]["max_images"] == 0, str(cfg["setu"]["max_images"]))
        check("setu_cfg 读出来还是 0", cmd.setu_cfg(cfg, "group", 1)["max_images"] == 0)

        r = asyncio.run(webmod.h_set_setu(Req({"per_msg_limit": 6})))
        check("单条 6 能存", r.status == 200, str(r.status))
        r = asyncio.run(webmod.h_set_setu(Req({"per_msg_limit": 11})))
        check("单条 11 被拒 400", r.status == 400, str(r.status))
        r = asyncio.run(webmod.h_set_setu(Req({"max_images": 101})))
        check("最多发 101 被拒 400", r.status == 400, str(r.status))


def test_page_fields() -> None:
    html = (ROOT / "webui.html").read_text(encoding="utf-8")
    check("推送页有单条张数", 'key: "per_msg_limit"' in html)
    check("点播页有单条张数", 'su_per_msg' in html)
    check("点播页最多发几张下限 0", '"张", 0, 100' in html)
    check("推送页有 GIF 体积上限", 'key: "gif_send_max_mb"' in html)
    check("队列页有发送器启停", 'toggleSenderEnabled' in html)
    check("队列页有两轮间隔", 'q_interval' in html)


def test_queue_api() -> None:
    """发送器启停 / 两轮间隔 / 发图开关 / GIF 体积的读写。"""
    with tempfile.TemporaryDirectory(ignore_cleanup_errors=True) as td:
        cfg_path = Path(td) / "config.json"
        cfg_path.write_text(json.dumps({"sender": {"enabled": True}}),
                            encoding="utf-8")
        webmod.CONFIG_PATH = cfg_path

        class Req:
            def __init__(self, body):
                self.body = body

            async def json(self):
                return self.body

        r = asyncio.run(webmod.h_pause_queue(Req({
            "enabled": False, "interval": 90,
        })))
        check("启停+间隔保存 200", r.status == 200, f"status={r.status}")
        cfg = json.loads(cfg_path.read_text(encoding="utf-8"))
        check("发送器停用写入", cfg["sender"]["enabled"] is False)
        check("两轮间隔写入", cfg["sender"]["interval"] == 90)

        r = asyncio.run(webmod.h_pause_queue(Req({"interval": 5})))
        check("间隔低于 20 被 400", r.status == 400, f"status={r.status}")

        # 发图开关 + GIF 体积走 /api/config
        r = asyncio.run(webmod.h_set_config(Req({
            "send_images": False, "gif_send_max_mb": 15.5,
        })))
        check("发图/GIF 保存 200", r.status == 200, f"status={r.status}")
        cfg = json.loads(cfg_path.read_text(encoding="utf-8"))
        check("send_images 写入", cfg["sender"]["send_images"] is False)
        check("gif_send_max_mb 写入", cfg["sender"]["gif_send_max_mb"] == 15.5)

        r = asyncio.run(webmod.h_set_config(Req({"gif_send_max_mb": "abc"})))
        check("GIF 体积非数字 400", r.status == 400, f"status={r.status}")

        # 遗留键作废：sender_cfg 不再吐 groups / users
        s = snd.sender_cfg(json.loads(cfg_path.read_text(encoding="utf-8")))
        check("sender_cfg 已没有 groups/users",
              "groups" not in s and "users" not in s)
        check("sender_cfg 有 interval", s["interval"] == 90)


def main() -> int:
    test_chunks()
    test_batch_send()
    test_sender_cfg_clamp()
    test_setu_limits_api()
    test_queue_api()
    test_page_fields()

    print()
    if FAILS:
        print(f"FAILED {len(FAILS)}: {FAILS}")
        return 1
    print("ALL OK")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())