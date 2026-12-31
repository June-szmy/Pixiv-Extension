# #图 发图链路：prepare_gif_for_send 是 async，不能被 to_thread 包（会拿到 coroutine）
# 用法：.venv\Scripts\python.exe tests\test_setu_send.py
from __future__ import annotations

import asyncio
import inspect
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))

import piext_commands as cmd  # noqa: E402
import piext_sender as snd  # noqa: E402

FAILS = []


def check(name: str, cond: bool, extra: str = "") -> None:
    print(("ok   " if cond else "FAIL ") + name + (f"  [{extra}]" if extra else ""))
    if not cond:
        FAILS.append(name)


class FakeBot:
    def __init__(self):
        self.sent = []
        self.fail_first = False

    async def send_images(self, kind, target, paths):
        # 这里就是线上炸的那一步：coroutine 没有 resolve()
        uri = [p.resolve().as_uri() for p in paths]
        self.sent.append((kind, target, uri))
        if self.fail_first and len(self.sent) == 1:
            return False
        return True


async def main() -> int:
    # ---- 静态：函数还是 async ----
    check("prepare_gif_for_send 仍是 async",
          inspect.iscoroutinefunction(snd.prepare_gif_for_send))

    src = (ROOT / "piext_commands.py").read_text(encoding="utf-8")
    bad = [ln.strip() for ln in src.splitlines()
           if "to_thread" in ln and "prepare_gif_for_send" in ln
           and not ln.lstrip().startswith("#")]
    check("没有再被 to_thread 包住", not bad, str(bad[:1]))

    tmp = ROOT / "tmp"
    tmp.mkdir(exist_ok=True)
    jpg = tmp / "_setu_send_test.jpg"
    jpg.write_bytes(b"\xff\xd8\xff" + b"0" * 4096)

    cfg = {"sender": {"gif_send_max_mb": 10, "image_retry": "none"}}

    # ---- 正常一张图 ----
    bot = FakeBot()
    ok, why = await cmd._send_image_smart(bot, "user", 10001, jpg, cfg)
    check("发图返回成功", ok is True, f"{ok} {why}")
    check("确实调了一次 send_image", len(bot.sent) == 1, str(len(bot.sent)))
    check("传给 bot 的是真路径",
          bot.sent and bot.sent[0][2][0].startswith("file:"),
          bot.sent[0][2][0] if bot.sent else "")

    # ---- 小图不会被当成 gif 压（原样发）----
    check("小 jpg 原样发", bot.sent[0][2][0].endswith("_setu_send_test.jpg"),
          bot.sent[0][2][0])

    # ---- 失败且没配 retry：返回 False 不抛 ----
    bot2 = FakeBot()
    bot2.fail_first = True
    ok2, _ = await cmd._send_image_smart(bot2, "group", 123, jpg, cfg)
    check("失败时安静返回 False", ok2 is False)

    jpg.unlink(missing_ok=True)

    print()
    if FAILS:
        print(f"FAILED {len(FAILS)}: {FAILS}")
        return 1
    print("ALL OK")
    return 0


if __name__ == "__main__":
    raise SystemExit(asyncio.run(main()))