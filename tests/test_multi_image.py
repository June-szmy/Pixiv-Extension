# 多图推送：页地址展开 / 张数上限 / 每消息 10 张分条
# 用法：.venv\Scripts\python.exe tests\test_multi_image.py
from __future__ import annotations

import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

import piext_sender as snd  # noqa: E402
import pixiv_watch as pw  # noqa: E402

FAILS = []


def check(name: str, cond: bool, extra: str = "") -> None:
    print(("ok   " if cond else "FAIL ") + name + (f"  [{extra}]" if extra else ""))
    if not cond:
        FAILS.append(name)


ORIG = ("https://i.pximg.net/img-original/img/2026/12/05/19/47/55/"
        "152872872_p0.png")


def main() -> int:
    # ---- 页地址展开 ----
    urls = pw.page_image_urls(ORIG, 4, "original")
    check("4 页展开成 4 条", len(urls) == 4, str(len(urls)))
    check("页码递增", [u.rsplit("_p", 1)[-1].split(".")[0] for u in urls] ==
          ["0", "1", "2", "3"], str(urls[:2]))
    check("original 不改写", urls[0] == ORIG.replace("_p0.", "_p0."))

    small = pw.page_image_urls(ORIG, 2, "small")
    check("small 走 master1200",
          all("540x540_70/img-master" in u and "_master1200.jpg" in u for u in small),
          small[0])
    check("small 页码正确", "_p1_master1200" in small[1], small[1])

    check("pageCount 为 0 时按 1 页", len(pw.page_image_urls(ORIG, 0, "original")) == 1)
    check("pageCount 超 100 截断",
          len(pw.page_image_urls(ORIG, 500, "original")) == 100)
    check("空地址返回空", pw.page_image_urls("", 3, "original") == [])
    check("反代域名换回官方",
          pw.page_image_urls("https://i.pixiv.re/img-original/a/b/x_p0.jpg",
                             1, "original")[0].startswith("https://i.pximg.net/"))

    # ---- 张数上限 ----
    check("默认值 5", snd.pick_count(20, 5) == 5)
    check("0 = 不设上限", snd.pick_count(20, 0) == 20)
    check("负数当不设上限", snd.pick_count(20, -3) == 20)
    check("作品页数少于上限时全发", snd.pick_count(3, 5) == 3)
    check("上限大于页数不出界", snd.pick_count(0, 5) == 0)

    # ---- 每消息 10 张 ----
    check("23 张分 3 批", [len(c) for c in snd.chunked(list(range(23)), 10)] ==
          [10, 10, 3], str([len(c) for c in snd.chunked(list(range(23)), 10)]))
    check("正好 10 张一批",
          [len(c) for c in snd.chunked(list(range(10)), 10)] == [10])
    check("空列表不出批", snd.chunked([], 10) == [])
    check("size<=0 整段一批", [len(c) for c in snd.chunked(list(range(7)), 0)] == [7])

    # ---- 一条消息真的塞多张图 ----
    class FakeWS:
        def __init__(self):
            self.sent = []

        async def send_group(self, group, segments):
            self.sent.append((group, segments))
            return 1

    import asyncio

    ws = FakeWS()
    tmp = Path(__file__).resolve().parents[1] / "tmp"
    files = []
    for i in range(3):
        p = tmp / f"_multi_{i}.jpg"
        p.write_bytes(b"\xff\xd8\xff" + b"0" * 64)
        files.append(p)
    asyncio.run(snd.OneBotWS.send_images(ws, 123, files))
    group, segs = ws.sent[0]
    check("send_images 一条消息", len(ws.sent) == 1 and group == 123)
    check("消息里有 3 个 image 段",
          len(segs) == 3 and all(s["type"] == "image" for s in segs), str(len(segs)))
    for p in files:
        p.unlink(missing_ok=True)

    # ---- sender_cfg 读 max_images ----
    cfg = {"sender": {"max_images": 0}}
    check("sender_cfg 读到 0", snd.sender_cfg(cfg)["max_images"] == 0)
    check("缺键默认 5", snd.sender_cfg({"sender": {}})["max_images"] == 5)

    print()
    if FAILS:
        print(f"FAILED {len(FAILS)}: {FAILS}")
        return 1
    print("ALL OK")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())