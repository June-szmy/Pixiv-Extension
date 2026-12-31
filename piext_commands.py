"""piext_commands.py —— 超管 QQ 指令引擎

只在收到「超级管理员」的 # 指令时响应，其他消息一律不理。

指令一览：
    #订阅画师 <uid> [uid2 ...]     订阅 P 站画师
    #同步画师                        把 Cookie 账号关注的画师全导入当前群
    #订阅标签 <tag>                 订阅 P 站标签
    #订阅列表 / #已订列表            查询当前群/私聊的订阅
    #移除订阅 <id|code>             取消订阅
    #禁止标签 <tag>                 屏蔽标签（命中就不推）
    #解禁标签 <tag>                 解除标签屏蔽
    #绑定标签 <关键词> <tag>         标签糖：关键词映射到真实 P 站标签
    #解绑标签 <关键词>               解除绑定

设计要点：
  * 群聊、私聊都响应，订阅落到「发指令的那个群/私聊」上
  * 目标不在 target 表里时自动创建
  * 只认超管，其他人和非指令消息直接丢弃，不回任何话
"""

from __future__ import annotations

import asyncio
import io
import json
import re
import sqlite3
import time
from datetime import datetime
from pathlib import Path
from types import SimpleNamespace
from typing import Any

import aiohttp

import piext_cmdcfg as cc
import piext_library as lib
import piext_ratelimit as rl
import piext_net as net
import piext_templates as tpl
import pixiv_watch as pw

BASE_DIR = Path(__file__).resolve().parent
CONFIG_PATH = BASE_DIR / "config.json"
CMD_LOG = BASE_DIR / "piext_commands.log"

RECONNECT_SECONDS = 5

# 群友先发图、紧接着发指令是常见操作，用来兜「没回复、也没同条带图」的情况
RECENT_IMAGE_TTL = 120.0
_LAST_IMAGE: dict[str, tuple[str, float]] = {}


def log(msg: str) -> None:
    line = f"[{datetime.now():%Y-%m-%d %H:%M:%S}] {msg}"
    print(line, flush=True)
    try:
        with CMD_LOG.open("a", encoding="utf-8") as f:
            f.write(line + "\n")
    except OSError:
        pass


# --------------------------------------------------------------------------
# 配置
# --------------------------------------------------------------------------
def load_config() -> dict[str, Any]:
    return json.loads(CONFIG_PATH.read_text(encoding="utf-8"))


def super_admins() -> set[int]:
    cfg = load_config()
    a = cfg.get("admin") or {}
    return {int(x) for x in (a.get("super_admins") or [])}


def ws_url() -> str:
    cfg = load_config()
    return (cfg.get("sender") or {}).get("ws_url", "ws://127.0.0.1:3001/").rstrip("/")


def bot_ws_url() -> str:
    """指令用 Universal 端点：一个连接既能收事件也能发动作。"""
    u = ws_url()
    # sender 里存的是 .../api，指令要用根路径
    if u.endswith("/api"):
        u = u[: -len("/api")]
    return u + "/"


# --------------------------------------------------------------------------
# 数据库小工具
# --------------------------------------------------------------------------
def db_q(sql: str, args: tuple = (), one: bool = False):
    with pw.db_connect() as conn:
        conn.row_factory = sqlite3.Row
        rows = conn.execute(sql, args).fetchall()
        if one:
            return rows[0] if rows else None
        return rows


def db_x(sql: str, args: tuple = ()) -> int:
    with pw.db_connect() as conn:
        cur = conn.execute(sql, args)
        conn.commit()
        return cur.rowcount


def ensure_target(kind: str, target_no: int) -> int:
    """确保 target 存在，返回它的 id。群 kind=group，私聊 kind=user。"""
    row = db_q("SELECT id FROM target WHERE kind=? AND target_id=?",
               (kind, target_no), one=True)
    if row:
        return int(row["id"])
    with pw.db_connect() as conn:
        cur = conn.execute(
            "INSERT INTO target(kind,target_id,name,enabled,created_at) VALUES(?,?,?,1,?)",
            (kind, target_no, "", int(time.time())),
        )
        conn.commit()
        return int(cur.lastrowid)


def find_target(kind: str, target_no: int) -> int | None:
    """只查不建。给只读指令用——别因为看一眼订阅就往库里塞个 target。"""
    row = db_q("SELECT id FROM target WHERE kind=? AND target_id=?",
               (kind, target_no), one=True)
    return int(row["id"]) if row else None


def source_allowed(kind: str, target_no: int, user_id: int,
                   admins: set[int]) -> tuple[bool, str]:
    """判断这条指令的来源是否放行。返回 (是否放行, 原因)。

    规矩：只有「可用群 / 可用私聊」里登记过的来源才响应。
    判定依据是 target 表——WebUI 的「权限配置」页增删的就是这张表。

    例外：超管的私聊始终放行，不然他自己都没法私聊做管理。
    群不放这个例外——超管在没登记的群里发指令一样不响应，
    这正是要堵的口子：否则他随手在哪都能让 bot 往那个群推东西。
    """
    if kind == "user":
        if user_id in admins:
            return True, "超管私聊"
        perms = load_config().get("perms") or {}
        if not bool(perms.get("private_enabled", True)):
            return False, "私聊总开关关着"
        return True, "私聊放行"

    row = db_q("SELECT id FROM target WHERE kind=? AND target_id=?",
               (kind, target_no), one=True)
    if row:
        return True, f"target#{row['id']}"

    where = "群" if kind == "group" else "私聊"
    return False, f"{where} {target_no} 不在可用列表里"


# --------------------------------------------------------------------------
# 指令上下文
# --------------------------------------------------------------------------

async def _send_image_smart(bot, kind: str, target: int, path, cfg: dict) -> tuple[bool, str]:
    """发单张图（保留给单图路径用；多图走 _send_images_smart）。"""
    return await _send_images_smart(bot, kind, target, [path], cfg)


def _chunks(items: list, size: int) -> list[list]:
    if size <= 0:
        return [items] if items else []
    return [items[i:i + size] for i in range(0, len(items), size)]


async def _send_images_smart(bot, kind: str, target: int, paths: list,
                             cfg: dict, text: str = "") -> tuple[bool, str]:
    """一批图塞进同一条消息发。gif 先压体积，失败按 image_retry 整批换形态重试一次。

    传入 text 时图文合并成一条发送（send_mixed），同样享受 GIF 压缩和失败重试。
    返回 (是否成功, 原因)；原因 "too_big" 表示压完仍超限，调用方可以回一句提示。
    """
    import piext_sender as snd

    sender_cfg = cfg.get("sender") or {}
    max_mb = float(sender_cfg.get("gif_send_max_mb") or 10)
    ready = []
    for p in paths:
        # prepare_gif_for_send 是 async 的（内部起 ffmpeg），不能再丢 to_thread——
        # 以前那样 await 回来的是 coroutine 对象，接着 .resolve() 就 AttributeError
        send_path = await snd.prepare_gif_for_send(Path(p), max_mb)
        if send_path is None:
            log(f"[{kind}:{target}] gif 压完仍超 {max_mb:.0f}MB，没发：{Path(p).name}")
            continue
        ready.append(send_path)
    if not ready:
        if text:
            await bot.send_text(kind, target, text)
        return False, "too_big"

    async def _deliver(batch: list[Path]) -> bool:
        if text:
            return bool(await bot.send_mixed(kind, target, text, batch))
        return bool(await bot.send_images(kind, target, batch))

    ok = await _deliver(ready)
    if ok:
        return True, ""
    mode = str(sender_cfg.get("image_retry") or "none").lower()
    if mode in ("rotate", "blur"):
        alts = []
        for p in ready:
            alt = await asyncio.to_thread(snd.make_retry_image, Path(p), mode, cfg)
            if alt:
                alts.append(alt)
        if alts:
            log(f"[{kind}:{target}] 发送失败，按 {mode} 换形态重发一次")
            return await _deliver(alts), ""
    return False, ""


class Ctx:
    """一条指令的执行上下文。"""

    def __init__(self, kind: str, target_no: int, user_id: int, bot: CommandBot,
                 msg_id: str = "", images: list[str] | None = None,
                 reply_id: str = "", trigger: str = ""):
        self.kind = kind          # 'group' | 'user'
        self.target_no = target_no
        self.user_id = user_id
        self.bot = bot
        self.reply_to = target_no  # 回到哪里
        self.msg_id = msg_id        # 触发这条指令的消息 id
        self.images = list(images or [])   # 同一条消息里带的图（url 或本地路径）
        self.reply_id = reply_id    # 如果是「回复某条消息」，被回复的消息 id
        self.trigger = trigger      # 实际命中的触发词（如 dan / yande / booru）

    async def say(self, text: str) -> None:
        await self.bot.send_text(self.kind, self.reply_to, text)


# --------------------------------------------------------------------------
# 指令实现
# --------------------------------------------------------------------------
async def cmd_subscribe_user(ctx: Ctx, args: list[str]) -> None:
    """#订阅画师 <uid> [uid2 ...]"""
    if not args:
        await ctx.say("用法：#订阅画师 画师ID\n可以一次给多个，用空格或逗号隔开")
        return

    # 允许空格或逗号分隔
    raw = " ".join(args).replace("，", ",").replace(",", " ").split()
    uids: list[int] = []
    for x in raw:
        x = x.strip()
        if not x:
            continue
        if not x.isdigit():
            await ctx.say(f"「{x}」不是数字，画师ID 只能是数字")
            return
        uids.append(int(x))

    if not uids:
        await ctx.say("没解析出有效的画师ID")
        return

    tid = ensure_target(ctx.kind, ctx.target_no)
    cfg = load_config()
    ok, skipped, failed = [], [], []

    async with pw.PixivClient(cfg) as client:
        for uid in uids:
            exists = db_q(
                "SELECT id FROM sub WHERE kind='user' AND code=? AND target_id=?",
                (str(uid), tid), one=True,
            )
            if exists:
                skipped.append(str(uid))
                continue
            # 查一下画师名，顺手验证这个 id 是否存在
            try:
                name = await client.user_name(uid)
            except Exception:  # noqa: BLE001
                name = ""
            if not name:
                failed.append(str(uid))
                continue
            try:
                db_x(
                    "INSERT INTO sub(kind,code,name,enabled,created_at,target_id) "
                    "VALUES('user',?,?,1,?,?)",
                    (str(uid), name, int(time.time()), tid),
                )
                ok.append(f"{name}({uid})")
            except sqlite3.IntegrityError:
                skipped.append(str(uid))
            await asyncio.sleep(1.0)

    lines = []
    if ok:
        lines.append("订阅成功：\n" + "\n".join(ok))
    if skipped:
        lines.append("已经订过了：" + "、".join(skipped))
    if failed:
        lines.append("查无此画师（id 可能不对）：" + "、".join(failed))
    await ctx.say("\n".join(lines) if lines else "什么都没做")
    log(f"[{ctx.kind}:{ctx.target_no}] 订阅画师 {uids} → ok={len(ok)} skip={len(skipped)} fail={len(failed)}")


async def cmd_sync_following(ctx: Ctx, args: list[str]) -> None:
    """#同步画师 —— 把 Cookie 账号关注的画师全部导入当前目标"""
    cfg = load_config()
    tid = ensure_target(ctx.kind, ctx.target_no)

    await ctx.say("正在读取 P 站关注列表…")

    async with pw.PixivClient(cfg) as client:
        follows = await client.follow_users()
    if not follows:
        await ctx.say("没读到关注列表（可能 cookie 失效，或这个账号没关注任何人）")
        return

    await ctx.say(f"共 {len(follows)} 个画师，开始导入…")

    existing = {
        r["code"] for r in db_q(
            "SELECT code FROM sub WHERE kind='user' AND target_id=?", (tid,)
        )
    }
    added = 0
    for u in follows:
        uid = str(u["user_id"])
        if uid in existing:
            continue
        try:
            db_x(
                "INSERT OR IGNORE INTO sub(kind,code,name,enabled,created_at,target_id) "
                "VALUES('user',?,?,1,?,?)",
                (uid, u.get("user_name") or "", int(time.time()), tid),
            )
            added += 1
        except sqlite3.IntegrityError:
            pass

    await ctx.say(
        f"同步完毕：新增 {added} 个，跳过已订阅 {len(follows) - added} 个"
    )
    log(f"[{ctx.kind}:{ctx.target_no}] 同步关注画师 新增 {added}/{len(follows)}")


async def cmd_subscribe_tag(ctx: Ctx, args: list[str]) -> None:
    """#订阅标签 <tag>"""
    tag = " ".join(args).strip()
    if not tag:
        await ctx.say("用法：#订阅标签 标签名")
        return

    tid = ensure_target(ctx.kind, ctx.target_no)
    exists = db_q(
        "SELECT id FROM sub WHERE kind='tag' AND code=? AND target_id=?",
        (tag, tid), one=True,
    )
    if exists:
        await ctx.say(f"标签【{tag}】已经订阅了")
        return

    # 用标签糖换算真实标签
    actual = resolve_tag(tag)

    cfg = load_config()
    async with pw.PixivClient(cfg) as client:
        items = await client.search_tag(actual, mode="all", max_pages=1)
    if not items:
        await ctx.say(f"标签【{tag}】下没有任何作品，订阅失败")
        return

    try:
        db_x(
            "INSERT INTO sub(kind,code,name,enabled,created_at,target_id) "
            "VALUES('tag',?,?,1,?,?)",
            (tag, "", int(time.time()), tid),
        )
    except sqlite3.IntegrityError:
        await ctx.say(f"标签【{tag}】已经订阅了")
        return

    hint = "" if actual == tag else f"（实际搜索：{actual}）"
    await ctx.say(f"标签【{tag}】订阅成功{hint}，本轮搜到 {len(items)} 个作品")
    log(f"[{ctx.kind}:{ctx.target_no}] 订阅标签 {tag} → {actual}")


async def cmd_list_subs(ctx: Ctx, args: list[str]) -> None:
    """#订阅列表 / #已订列表 —— 只读，不创建 target。

    渲染成图片发出去：订阅一多，纯文字会撑爆一条消息，手机上表格也会错位。
    渲染失败时退回文字，保证总能看到内容。
    """
    import piext_render as pr

    tid = find_target(ctx.kind, ctx.target_no)
    if tid is None:
        await ctx.say("当前还没有任何订阅")
        return
    rows = db_q(
        "SELECT id,kind,code,name,enabled FROM sub WHERE target_id=? "
        "ORDER BY kind, code", (tid,),
    )
    if not rows:
        await ctx.say("当前还没有任何订阅")
        return

    users = [r for r in rows if r["kind"] == "user"]
    tags = [r for r in rows if r["kind"] == "tag"]

    label = (f"群 {ctx.target_no}" if ctx.kind == "group"
             else f"私聊 {ctx.target_no}")

    # ---- 优先出图（订阅多就分多张，不截断） ----
    try:
        out = BASE_DIR / "Cache" / "cmd" / f"subs_{ctx.kind}_{ctx.target_no}.png"
        # 先清掉上次留下的分页图，免得张数变少时发到旧图
        for old in out.parent.glob(f"{out.stem}_p*.png"):
            old.unlink(missing_ok=True)
        paths = await asyncio.to_thread(
            pr.render_subs_from_db, tid, label, out, 500
        )
        paths = [p for p in paths if p.exists() and p.stat().st_size > 1024]
        if paths:
            sent = 0
            for p in paths:
                if await ctx.bot.send_image(ctx.kind, ctx.reply_to, p):
                    sent += 1
                await asyncio.sleep(0.8)
            if sent:
                log(f"[{ctx.kind}:{ctx.target_no}] #订阅列表 → {sent} 张图"
                    f"（{len(users)} 画师 / {len(tags)} 标签）")
                return
            log(f"[{ctx.kind}:{ctx.target_no}] #订阅列表 图片发送失败，退回文字")
    except Exception as e:  # noqa: BLE001
        log(f"#订阅列表 渲染失败：{type(e).__name__}: {e}，退回文字")

    # ---- 兜底：文字版（同样不截断） ----
    lines = [f"共 {len(rows)} 条订阅"]
    if users:
        lines.append(f"\n画师 {len(users)} 个：")
        for r in users:
            state = "" if r["enabled"] else "（已停用）"
            lines.append(f"  #{r['id']} {r['name'] or '?'}({r['code']}){state}")
    if tags:
        lines.append(f"\n标签 {len(tags)} 个：")
        for r in tags:
            state = "" if r["enabled"] else "（已停用）"
            lines.append(f"  #{r['id']} {r['code']}{state}")

    await ctx.say("\n".join(lines))


async def cmd_remove_sub(ctx: Ctx, args: list[str]) -> None:
    """#移除订阅 <id 或 画师id/标签名>"""
    if not args:
        await ctx.say("用法：#移除订阅 订阅ID\n先用 #订阅列表 看 ID")
        return

    tid = find_target(ctx.kind, ctx.target_no)
    if tid is None:
        await ctx.say("当前还没有任何订阅")
        return
    key = " ".join(args).strip().lstrip("#")
    removed = 0

    if key.isdigit():
        # 先按订阅 ID 删
        removed = db_x("DELETE FROM sub WHERE id=? AND target_id=?",
                       (int(key), tid))
        if not removed:
            # 也可能给的是画师 uid
            removed = db_x(
                "DELETE FROM sub WHERE kind='user' AND code=? AND target_id=?",
                (key, tid),
            )
    else:
        removed = db_x(
            "DELETE FROM sub WHERE kind='tag' AND code=? AND target_id=?",
            (key, tid),
        )

    if removed:
        await ctx.say(f"已移除 {removed} 条订阅")
        log(f"[{ctx.kind}:{ctx.target_no}] 移除订阅 {key}")
    else:
        await ctx.say(f"没找到「{key}」对应的订阅")


async def cmd_ban_tag(ctx: Ctx, args: list[str]) -> None:
    """#禁止标签 / #屏蔽标签 <tag> [tag2 ...]"""
    raw = " ".join(args).replace("，", ",").replace(",", " ").split()
    if not raw:
        await ctx.say("用法：#禁止标签 标签名\n可以一次给多个，用空格或逗号隔开")
        return

    added, skipped = [], []
    for t in raw:
        try:
            db_x("INSERT INTO ban_tag(tag,created_at) VALUES(?,?)",
                 (t, int(time.time())))
            added.append(t)
        except sqlite3.IntegrityError:
            skipped.append(t)

    lines = []
    if added:
        lines.append("已屏蔽：" + "、".join(added))
    if skipped:
        lines.append("本来就屏蔽着：" + "、".join(skipped))
    lines.append("命中这些标签的作品不会再推送")
    await ctx.say("\n".join(lines))
    log(f"[{ctx.kind}:{ctx.target_no}] 屏蔽标签 {added}")


async def cmd_unban_tag(ctx: Ctx, args: list[str]) -> None:
    """#解禁标签 / #解锁标签 <tag>"""
    raw = " ".join(args).replace("，", ",").replace(",", " ").split()
    if not raw:
        await ctx.say("用法：#解禁标签 标签名")
        return

    done, miss = [], []
    for t in raw:
        n = db_x("DELETE FROM ban_tag WHERE tag=?", (t,))
        (done if n else miss).append(t)

    lines = []
    if done:
        lines.append("已解除屏蔽：" + "、".join(done))
    if miss:
        lines.append("本来就没屏蔽：" + "、".join(miss))
    await ctx.say("\n".join(lines))
    log(f"[{ctx.kind}:{ctx.target_no}] 解禁标签 {done}")


async def cmd_bind_tag(ctx: Ctx, args: list[str]) -> None:
    """#绑定标签 / #标签糖 <关键词> <真实标签>"""
    if len(args) < 2:
        await ctx.say(
            "用法：#绑定标签 关键词 真实标签\n"
            "例：#绑定标签 白丝 白タイツ\n"
            "之后 #订阅标签 白丝 会实际去搜 白タイツ"
        )
        return
    keyword, target = args[0], " ".join(args[1:]).strip()
    try:
        db_x(
            "INSERT INTO sugar_tag(keyword,bind_tags,created_at) VALUES(?,?,?) "
            "ON CONFLICT(keyword) DO UPDATE SET bind_tags=excluded.bind_tags",
            (keyword, target, int(time.time())),
        )
    except sqlite3.DatabaseError as e:
        await ctx.say(f"绑定失败：{e}")
        return
    await ctx.say(f"已绑定：{keyword} → {target}")
    log(f"[{ctx.kind}:{ctx.target_no}] 绑定标签 {keyword} → {target}")


async def cmd_unbind_tag(ctx: Ctx, args: list[str]) -> None:
    """#解绑标签 <关键词>"""
    if not args:
        await ctx.say("用法：#解绑标签 关键词")
        return
    keyword = args[0]
    n = db_x("DELETE FROM sugar_tag WHERE keyword=?", (keyword,))
    if n:
        await ctx.say(f"已解绑：{keyword}")
        log(f"[{ctx.kind}:{ctx.target_no}] 解绑标签 {keyword}")
    else:
        await ctx.say(f"没有「{keyword}」这个绑定")


async def cmd_set_saucenao_key(ctx: Ctx, args: list[str]) -> None:
    """#sck <API Key> —— 在 QQ 里直接换 SauceNAO API Key。"""
    import piext_sauce as sauce

    raw = " ".join(args).strip()
    if not raw:
        await ctx.say(
            "用法：#sck <SauceNAO API Key>\n"
            "建议私聊发，群里发等于公开"
        )
        return
    ok, err = sauce.key_ok(raw)
    if not ok:
        await ctx.say(f"没保存：{err}")
        log(f"[{ctx.kind}:{ctx.target_no}] sck 失败：{err}")
        return

    import piext_web as W

    try:
        await W.update_config(
            lambda c: c.setdefault("saucenao", {}).update({"api_key": raw})
        )
    except Exception as e:  # noqa: BLE001
        await ctx.say(f"保存失败：{type(e).__name__}")
        log(f"[{ctx.kind}:{ctx.target_no}] sck 写入异常：{type(e).__name__}: {e}")
        return

    await ctx.say(f"SauceNAO API Key 已保存（{len(raw)} 位）")
    log(f"[{ctx.kind}:{ctx.target_no}] 已更新 SauceNAO API Key（{len(raw)} 位）")


async def cmd_set_pixiv_cookie(ctx: Ctx, args: list[str]) -> None:
    """#pck <cookie> —— 在 QQ 里直接换 Pixiv cookie。

    cookie 里可能有空格，所以整个参数当一条串收，不按空格拆。
    """
    import piext_web as W

    raw = " ".join(args).strip()
    if not raw:
        await ctx.say(
            "用法：pck <完整 cookie>\n"
            "例：pck PHPSESSID=12345678_xxxx; device_token=...;"
        )
        return

    value = W.clean_cookie(raw)
    err = W.validate_pixiv_cookie(value)
    if err:
        await ctx.say(f"Pixiv cookie 不对：{err}")
        log(f"[{ctx.kind}:{ctx.target_no}] pck 失败：{err}")
        return

    try:
        await W.update_config(lambda c: c.__setitem__("pixivcookie", value))
    except Exception as e:  # noqa: BLE001
        await ctx.say(f"保存失败：{type(e).__name__}")
        log(f"[{ctx.kind}:{ctx.target_no}] pck 写入异常：{type(e).__name__}: {e}")
        return

    preview = W.mask_cookie(value)
    await ctx.say(
        f"已更新 Pixiv cookie（{preview['length']} 字符）\n"
        f"字段：{' '.join(preview['keys'][:6])}"
        + (" …" if len(preview["keys"]) > 6 else "")
    )
    log(f"[{ctx.kind}:{ctx.target_no}] 已更新 Pixiv cookie（{len(value)} 字符）")


def resolve_tag(tag: str) -> str:
    """标签糖换算：关键词 → 真实 pixiv 标签。没有绑定就原样返回。"""
    row = db_q("SELECT bind_tags FROM sugar_tag WHERE keyword=?", (tag,), one=True)
    if row and row["bind_tags"]:
        return str(row["bind_tags"])
    return tag


# #图 配置的默认值。config.json 里有 setu 段就用它的，缺的键回落到这里。
SETU_DEFAULTS: dict[str, Any] = {
    "enabled": True,
    "allow_r18": True,
    "allow_ai": False,
    "sample_size": 18,
    "max_images": 3,
    "fallback": True,
    # 挑不到够门槛的图时怎么办：
    #   fallback = 拿第一张没达标的凑数（老行为）
    #   notice   = 不发图，只回一句「没挑到」
    #   retry    = 换一批候选重挑，最多 retry_rounds 轮
    "no_hit_action": "fallback",
    "retry_rounds": 2,
    "min_bookmark": 0,
    "min_book_rate": 0.0,
    "min_book_per_hour": 0,
    "shelf_life_days": 0,
    "min_age_hours": 0.0,
    "random_tags": [],
    # 随机模式：tag | subscribe | follow | bookmark
    "random_mode": "tag",
    # 图文分离：True = 文字和图各发一条，False = 合成一条
    "split_text_image": True,
    # R18 是否糊：全局默认糊，私聊默认不糊；群覆盖可单独改
    "r18_blur": True,
    # #图 发送图片规格（和「推送图片规格」分开）
    "img_size": "regular",
    # 一条消息里最多塞几张图（硬上限 10，多了分条）
    "per_msg_limit": 10,
}

# 四种随机模式
RANDOM_MODES: dict[str, str] = {
    "tag": "随机指定标签中的作品",
    "subscribe": "随机订阅中的作品",
    "follow": "随机关注画师的作品",
    "bookmark": "随机收藏中的作品",
}

# 挑不到时怎么办
NO_HIT_ACTIONS = ("fallback", "notice", "retry")
NO_HIT_LABELS = {
    "fallback": "发一张没达标的凑数",
    "notice": "不发图，只回一句没挑到",
    "retry": "换一批候选重挑",
}

# 重试的硬闸：一轮最多查 40 个详情，整条指令最多 80 个 / 35 秒
PICK_MAX_PER_ROUND = 40
PICK_MAX_TOTAL = 80
PICK_MAX_SECONDS = 35.0


SETU_OVERRIDE_KEYS = ("allow_r18", "allow_ai", "split_text_image",
                      "no_hit_action", "r18_blur", "r18_send_image")


def setu_cfg(cfg: dict[str, Any], kind: str | None = None,
             target: int | None = None) -> dict[str, Any]:
    """取 #图 配置，缺键回落默认；按目标覆盖是三态。

    三态（2026-12-08 定稿，v2.1 设计稿 §3.1）：
      * 键缺席 = 继承全局，写了 = 强制值（显式 false 与缺键分开）
      * 没有 scope 总闸了：空表 ≡ 全继承 ≡ 旧 global。
        旧配置里 scope=global 下「存而不用」的休眠行由服务启动时的
        迁移清掉（piext_web._migrate_setu_overrides_sync），这儿不做副作用。
    保留的老规矩：私聊默认不糊——全局没显式写 r18_blur 时，私聊按 False 算。
    r18_send_image 不在 SETU_DEFAULTS 里：没覆盖时消费方回落 sender 段
    的全局值，用 sc.get("r18_send_image", sender全局) 取。
    """
    raw = cfg.get("setu") or {}
    out = dict(SETU_DEFAULTS)
    out.update({k: v for k, v in raw.items() if k in SETU_DEFAULTS})
    if kind in ("user", "private") and "r18_blur" not in raw:
        out["r18_blur"] = False
    # 旧键迁移先算成全局值，再让按目标覆盖盖上去——反过来会把覆盖悄悄抹掉
    if "no_hit_action" not in raw:
        out["no_hit_action"] = "fallback" if raw.get("fallback", True) else "notice"
    if kind:
        key = "private" if kind in ("user", "private") else str(target)
        patch = (raw.get("overrides") or {}).get(key)
        if isinstance(patch, dict):
            for k in SETU_OVERRIDE_KEYS:
                if k in patch:
                    out[k] = patch[k]
    if out.get("random_mode") not in RANDOM_MODES:
        out["random_mode"] = "tag"
    if out.get("no_hit_action") not in NO_HIT_ACTIONS:
        out["no_hit_action"] = "fallback"
    try:
        out["retry_rounds"] = max(1, min(2, int(out.get("retry_rounds") or 2)))
    except (TypeError, ValueError):
        out["retry_rounds"] = 2
    return out


# 取候选时最少翻 2 页（120 个）。实测翻更多页收益很小：
# 搜索结果按最新排序，第 2、3 页的作品更旧、收藏反而更低
# （猫耳实测：第 1 页最高收藏 501，第 2 页 87，第 3 页 198）。
# 但如果用户把「抽查数量」调大，候选就得跟着变多——不然抽无可抽。
MIN_CANDIDATE_PAGES = 2
# 搜索每页固定 60 个（pixiv 的死数）
PAGE_SIZE = 60


def _candidate_pages(sample_size: int) -> int:
    """抽查 N 个，至少要有 N 个候选。页数按需扩，但不少于下限。"""
    try:
        need = int(sample_size)
    except (TypeError, ValueError):
        need = 18
    return max(MIN_CANDIDATE_PAGES, -(-need // PAGE_SIZE))   # 向上取整


async def _search_tags_merged(client, tag: str, max_pages: int) -> list[dict]:
    """按标签搜，中文词结果偏少时补搜反查出的日文标签，按 pid 去重合并。

    先用 s_tag_full（完全一致）：「水手服」部分一致会捞进「水手服少女」这类，
    订阅/点播都会变吵。完全一致搜不到东西时才退回 s_tag。
    """
    base, body = await client.search_tag_body(
        tag, mode="all", max_pages=max_pages, s_mode="s_tag_full"
    )
    if not base:
        base, body = await client.search_tag_body(
            tag, mode="all", max_pages=max_pages, s_mode="s_tag"
        )

    out: list[dict] = []
    seen: set[int] = set()

    def add(items: list[dict]) -> None:
        for it in items:
            try:
                pid = int(it.get("id") or 0)
            except (TypeError, ValueError):
                pid = 0
            if pid and pid not in seen:
                seen.add(pid)
                out.append(it)

    add(base)
    first_total = pw.search_total_from_body(body, len(base))
    for ja in pw.tags_to_search(tag, first_total, body)[1:]:
        more, _ = await client.search_tag_body(
            ja, mode="all", max_pages=max_pages, s_mode="s_tag_full"
        )
        if not more:
            more, _ = await client.search_tag_body(
                ja, mode="all", max_pages=max_pages, s_mode="s_tag"
            )
        log(f"  标签「{tag}」结果偏少（共 {first_total} 件），补搜日文「{ja}」：{len(more)} 条")
        add(more)
    return out


async def _candidates_by_mode(
    ctx: Ctx,
    client: pw.PixivClient,
    sc: dict[str, Any],
    cfg: dict[str, Any],
    tid: int | None,
    explicit_tag: str | None,
    bans: set[str],
    allow_r18: bool,
    allow_ai: bool,
) -> tuple[list[int], str, str]:
    """按随机模式取候选 pid。

    返回 (pid 列表, 标签/来源显示名, 来源说明)。
    四种模式最终都归一到「一堆 pid」，后面的抽查和门槛判定是共用的。
    """
    import random

    def coarse_ok(it: dict) -> bool:
        """用列表接口就有的字段粗筛，省掉不必要的详情请求。"""
        if not allow_r18 and int(it.get("xRestrict") or 0) >= 1:
            return False
        if not allow_ai and int(it.get("aiType") or 0) in (2, 3):
            return False
        if bans:
            lt = {str(t).lower() for t in (it.get("tags") or [])}
            if bans & lt:
                return False
        return True

    def pids_of(items: list[dict]) -> list[int]:
        out: list[int] = []
        for it in items:
            try:
                pid = int(it.get("id") or 0)
            except (TypeError, ValueError):
                continue
            if pid > 0:
                out.append(pid)
        return out

    mode = sc["random_mode"]

    # ---- 指定了标签，优先按标签走（不管当前模式） ----
    if explicit_tag:
        items = await _search_tags_merged(
            client, explicit_tag, _candidate_pages(int(sc["sample_size"]))
        )
        return pids_of([it for it in items if coarse_ok(it)]), explicit_tag, "指定标签"

    # ---- 模式一：随机指定标签 ----
    if mode == "tag":
        pool = [str(t).strip() for t in (sc.get("random_tags") or []) if str(t).strip()]
        if pool:
            tag = random.choice(pool)
            src = "标签池"
        elif tid is not None:
            rows = db_q(
                "SELECT code FROM sub WHERE kind='tag' AND enabled=1 AND target_id=?",
                (tid,),
            )
            tags = [r["code"] for r in rows]
            if not tags:
                return [], "", "没有可用的标签订阅"
            tag = random.choice(tags)
            src = "群内标签订阅"
        else:
            return [], "", "标签池是空的，也没有标签订阅"

        actual = resolve_tag(tag)
        items = await _search_tags_merged(
            client, actual, _candidate_pages(int(sc["sample_size"]))
        )
        return pids_of([it for it in items if coarse_ok(it)]), tag, src

    # ---- 模式二：随机订阅 ----
    if mode == "subscribe":
        if tid is None:
            return [], "", "当前还没有任何订阅"
        rows = db_q(
            "SELECT kind, code, name FROM sub WHERE enabled=1 AND target_id=?",
            (tid,),
        )
        if not rows:
            return [], "", "当前还没有任何订阅"
        sub = random.choice(rows)
        if sub["kind"] == "tag":
            actual = resolve_tag(sub["code"])
            items = await _search_tags_merged(
                client, actual, _candidate_pages(int(sc["sample_size"]))
            )
            return (pids_of([it for it in items if coarse_ok(it)]),
                    sub["code"], "订阅里的标签")
        # 画师订阅：取其作品 pid
        uid = int(sub["code"])
        pids = await client.user_all_pids(uid)
        if not pids:
            return [], sub["name"] or str(uid), "画师没有作品"
        return random.sample(pids, min(len(pids), 40)), \
            sub["name"] or str(uid), "订阅里的画师"

    # ---- 模式三：随机关注画师 ----
    if mode == "follow":
        follows = await client.follow_users()
        if not follows:
            return [], "", "没读到关注列表（cookie 可能失效）"
        u = random.choice(follows)
        uid = int(u["user_id"])
        pids = await client.user_all_pids(uid)
        if not pids:
            return [], u.get("user_name") or str(uid), "这个画师没有作品"
        return random.sample(pids, min(len(pids), 40)), \
            u.get("user_name") or str(uid), "关注的画师"

    # ---- 模式四：随机收藏 ----
    if mode == "bookmark":
        works = await client.bookmark_works(limit=48)
        if not works:
            return [], "", "收藏夹是空的（或 cookie 读不到收藏）"
        kept = [w for w in works if coarse_ok(w)]
        pids = pids_of(kept)
        if not pids:
            return [], "", "收藏里的作品都被筛掉了"
        return random.sample(pids, min(len(pids), 40)), "", "收藏夹"

    return [], "", f"未知的随机模式 {mode}"


async def cmd_random_setu(ctx: Ctx, args: list[str]) -> None:
    """#图 / #涩图 [标签 | 作品ID] —— 要一张图。

    四种随机模式，在 WebUI 的「点播规则」里选：
      tag       随机指定标签中的作品（用标签池，池空则用本群标签订阅）
      subscribe 随机当前群订阅里的作品（标签或画师）
      follow    随机 Cookie 账号关注的画师的作品
      bookmark  随机 Cookie 账号收藏的作品

    带参数时分两种：
      * 纯数字 → 当作品 ID，直接发那一个，不抽候选也不过质量门槛
      * 其它   → 当标签搜，不管当前是哪种随机模式

    流程说明（这里踩过坑，写清楚）：
      * pixiv 的搜索接口不认 order 参数，永远按最新返回，
        所以「按热门搜」这条路不通，只能拿最新的一批再挑。
      * 列表接口不返回收藏数，必须逐个查 /ajax/illust/{pid} 才有，
        所以先按列表字段粗筛（排除 AI、命中屏蔽标签的），再抽查详情，
        避免一上来就查 60 个详情拖到一分钟。
      * 严门槛挑不出东西时降级：给一张「新的但没达标」的，并说清楚。
    """
    import random

    import piext_download as dl

    cfg = load_config()
    tid = find_target(ctx.kind, ctx.target_no)

    # ---- 总开关 ----
    sc = setu_cfg(cfg, ctx.kind, ctx.target_no)
    if not sc["enabled"]:
        await ctx.say("#图 功能已被关掉（在 WebUI 的「点播规则」里可以打开）")
        log(f"[{ctx.kind}:{ctx.target_no}] #图 中止：功能已关闭")
        return

    # ---- 门槛与会话参数（点播完全独立于推送侧 quality，填 0 = 不限制）----
    rule = pw.build_rule(cfg)
    rule.min_bookmark = max(0, int(sc.get("min_bookmark") or 0))
    rule.min_book_rate = max(0.0, float(sc.get("min_book_rate") or 0.0))
    rule.min_book_per_hour = max(0, int(sc.get("min_book_per_hour") or 0))
    rule.tag_shelf_life = max(0, int(sc.get("shelf_life_days") or 0)) * 86400
    rule.min_age_hours = max(0.0, float(sc.get("min_age_hours") or 0.0))
    rule.general_target = 1.0
    rule.ai_target = 1.0
    rule.r18_target = 1.0
    rule.img_size = str(sc.get("img_size") or rule.img_size)
    ban_tags = pw.load_ban_tags()
    bans = {b.lower() for b in ban_tags}
    allow_r18 = bool(sc["allow_r18"])
    allow_ai = bool(sc["allow_ai"])
    # 点播的 AI 准入由 setu_cfg 按目标决定，不能被推送侧 quality.exclude_ai 静默杀死
    rule.exclude_ai = not allow_ai
    sample_size = max(1, int(sc["sample_size"]))
    # 0 = 不设上限（多页作品全发），和推送那边一个口径
    try:
        max_images = max(0, int(sc["max_images"]))
    except (TypeError, ValueError):
        max_images = 3
    explicit_tag = " ".join(args).strip() or None
    # 纯数字当作品 ID 直接发那一个；带别的字才走标签搜索
    direct_pid = int(explicit_tag) if explicit_tag and explicit_tag.isdigit() else None

    mode_label = RANDOM_MODES.get(sc["random_mode"], sc["random_mode"])
    templates = tpl.load_templates(cfg)
    query = str(direct_pid) if direct_pid else (explicit_tag or "")
    hint_key = "setu_hint_query" if query else "setu_hint"
    head = tpl.render(templates[hint_key], {"Query": query, "Mode": mode_label})
    hint_on = tpl.hint_enabled(cfg) and tpl.is_on(cfg, hint_key)
    if hint_on and head:
        await ctx.say(head)
    log(
        f"[{ctx.kind}:{ctx.target_no}] #图 开始：mode={sc['random_mode']}"
        f" explicit_tag={explicit_tag or '-'} pid={direct_pid or '-'}"
        + ("" if hint_on else "（提示已关）")
    )

    files: list[str] = []
    errs: list[str] = []
    picked_detail: dict | None = None
    try:
        async with pw.PixivClient(cfg) as client:
            if direct_pid:
                local_root = Path(cfg.get("pathHome") or (BASE_DIR / "download"))
                local_paths = await asyncio.to_thread(lib.local_images, direct_pid, local_root)
                librow = await asyncio.to_thread(lib.work, direct_pid) if local_paths else {}
                if local_paths and int((librow.get("work") or {}).get("illust_type") or 0) == 2:
                    local_paths = None   # 动图 QQ 用 600×600 的 src，不走本地存档
                if local_paths:
                    meta = (librow or {}).get("work") or {}
                    is_r18 = bool(meta.get("xrestrict"))
                    is_ai = int(meta.get("ai_type") or 0) in (2, 3)
                    artist = await asyncio.to_thread(lib.artist_name, meta.get("folder") or "")
                    picked = SimpleNamespace(
                        pid=direct_pid, title=meta.get("title") or "",
                        user_id=meta.get("uid") or 0, user_name=artist,
                        bookmark_count=0, like_count=0, view_count=0,
                        page_count=meta.get("page_count") or len(local_paths),
                        tags=json.loads(meta.get("tags") or "[]"),
                        is_r18=is_r18, is_ai=is_ai, images=[],
                        illust_type=meta.get("illust_type") or 0,
                    )
                    files = [str(p) for p in local_paths]
                    source = "本地库"
                    log(f"[{ctx.kind}:{ctx.target_no}] #图 pid {direct_pid} 本地命中（{len(files)} 页）")
                # ---- 指定作品：不抽候选、不过质量门槛，只按群开关验一下 R18/AI ----
                fetch_status = "ok"
                if not local_paths:
                    if hasattr(client, "work_detail_with_status"):
                        picked_detail, fetch_status = await client.work_detail_with_status(direct_pid)
                    else:
                        picked_detail = await client.work_detail(direct_pid)
                        fetch_status = "ok" if picked_detail else "transient"
                    picked = _info_from_detail(picked_detail) if picked_detail else None
                    if picked:
                        picked.pid = int(direct_pid)
                if picked is None:
                    err_info = getattr(client, "last_error", None)
                    err_text = pw.describe_work_error(direct_pid, fetch_status, err_info)
                    await ctx.say(err_text)
                    log(
                        f"[{ctx.kind}:{ctx.target_no}] #图 结束：{err_text}"
                        f" [status={fetch_status} http={(err_info or {}).get('http_status')}"
                        f" exc={(err_info or {}).get('exc_type')}]"
                    )
                    return
                shown_name, source = "", ("本地库" if local_paths else "指定作品")
                if picked.is_r18 and not allow_r18:
                    if tpl.is_on(cfg, "setu_r18_blocked"):
                        msg = tpl.render(
                            templates["setu_r18_blocked"],
                            _setu_tpl_values(picked, source, mode_label, query, shown_name, cfg),
                        )
                        if msg:
                            await ctx.say(msg)
                    log(f"[{ctx.kind}:{ctx.target_no}] #图 中止：R18 未开启")
                    return
                if picked.is_ai and not allow_ai:
                    if tpl.is_on(cfg, "setu_ai_blocked"):
                        msg = tpl.render(
                            templates["setu_ai_blocked"],
                            _setu_tpl_values(picked, source, mode_label, query, shown_name, cfg),
                        )
                        if msg:
                            await ctx.say(msg)
                    log(f"[{ctx.kind}:{ctx.target_no}] #图 中止：AI 未开启")
                    return
                degraded = False
            else:
                action = str(sc.get("no_hit_action") or "fallback")
                rounds = (max(1, min(2, int(sc.get("retry_rounds") or 2)))
                          if action == "retry" else 1)
                deadline = time.monotonic() + PICK_MAX_SECONDS
                tried: set[int] = set()
                checked_total = 0
                picked = None
                fallback = None
                fallback_detail: dict | None = None
                fallback_reason = ""
                shown_name, source = "", "随机"

                # ---- 第二/三步：抽查详情，过了门槛就停 ----
                # 一轮挑不到、且策略是 retry 时换一批候选再来；每次都记下查过的 pid，
                # 免得下一轮把同一批又查一遍。硬闸：一轮 40、总共 80、总时长 35 秒。
                for round_no in range(rounds):
                    if time.monotonic() > deadline:
                        log("  #图 抽图超时，提前收手")
                        break
                    pids, round_name, round_source = await _candidates_by_mode(
                        ctx, client, sc, cfg, tid, explicit_tag,
                        bans, allow_r18, allow_ai,
                    )
                    if not pids:
                        if round_no == 0:
                            await ctx.say(f"没找到可用的作品：{round_source}")
                            log(f"[{ctx.kind}:{ctx.target_no}] #图 结束：{round_source}")
                            return
                        break
                    shown_name, source = round_name, round_source

                    fresh = [p for p in pids if p not in tried][:sample_size]
                    random.shuffle(fresh)
                    checked = 0
                    for pid in fresh:
                        if checked >= PICK_MAX_PER_ROUND or checked_total >= PICK_MAX_TOTAL:
                            break
                        if time.monotonic() > deadline:
                            break
                        checked += 1
                        checked_total += 1
                        tried.add(pid)
                        detail = await client.work_detail(pid)
                        if not detail:
                            continue
                        info = _info_from_detail(detail)
                        ok, reason = pw.check_tag_work(info, rule, ban_tags)
                        if ok:
                            picked = info
                            picked.images = _orig_images(detail, rule.img_size)
                            picked_detail = detail
                            break
                        if fallback is None:
                            fallback = info
                            fallback.images = _orig_images(detail, rule.img_size)
                            fallback_detail = detail
                            fallback_reason = reason
                        await asyncio.sleep(0.35)

                    if picked:
                        break
                    if explicit_tag:
                        break      # 指定标签换不了来源，重试只是重复查同一批
                    if round_no + 1 < rounds:
                        log(f"  #图 第 {round_no + 1} 轮没挑到，换一批"
                            f"（累计查 {checked_total} 个）")

                degraded = False
                if picked is None:
                    if fallback is None:
                        err_info = getattr(client, "last_error", None)
                        err_st = str((err_info or {}).get("status") or "")
                        if err_info and err_st not in ("", "ok") and (
                            err_info.get("http_status") in (401, 403, 429)
                            or (isinstance(err_info.get("http_status"), int) and err_info.get("http_status") >= 500)
                            or err_info.get("exc_type")
                        ):
                            reason = pw.describe_pixiv_error(err_st, err_info)
                            await ctx.say(f"这边没找到可用的图（{reason}）")
                            log(
                                f"[{ctx.kind}:{ctx.target_no}] #图 结束：详情全失败"
                                f" [status={err_st} http={err_info.get('http_status')}"
                                f" exc={err_info.get('exc_type')}]"
                            )
                        else:
                            await ctx.say("这边没找到可用的图")
                            log(f"[{ctx.kind}:{ctx.target_no}] #图 结束：详情全失败")
                        return
                    if action == "fallback":
                        picked = fallback
                        picked_detail = fallback_detail
                        degraded = True
                        log(f"  #图 兜底凑数 pid={fallback.pid}（未过门槛原因：{fallback_reason}）")
                    else:
                        if tpl.is_on(cfg, "setu_not_found"):
                            not_found = (templates.get("setu_not_found")
                                         or "没找到达标的图（{Query}）")
                            await ctx.say(tpl.render(not_found, {"Query": query or "随机"}))
                        log(f"[{ctx.kind}:{ctx.target_no}] #图 结束："
                            f"{action}，未发（查了 {checked_total} 个，示例未过原因：{fallback_reason}）")
                        return

            # ---- 第三步：本地库命中就不下载；否则先看缓存，再按规格补下 ----
            if not files:
                img_dir = BASE_DIR / "Cache" / "cmd"
                img_dir.mkdir(parents=True, exist_ok=True)
                # 发送规格：点播页单独设的 setu.img_size 优先，缺了回落推送规格
                send_size = str(sc.get("img_size") or rule.img_size)
                want = send_size if send_size in dl.SIZE_RANK else dl.want_size(rule.img_size)
                pages = min(max(1, int(picked.page_count or 1)), dl.MAX_PAGES)
                send_cfg = cfg.get("sender") or {}
                blur_on = bool(sc.get("r18_blur", True))
                ugoira_blur = None
                if (picked.is_r18 and blur_on
                        and bool(sc.get("r18_send_image",
                                         send_cfg.get("r18_send_image", True)))):
                    ugoira_blur = float(send_cfg.get("r18_blur_sigma", 5))

                async def _fetch(size: str) -> tuple[list[str], list[str]]:
                    async with aiohttp.ClientSession(
                        timeout=aiohttp.ClientTimeout(total=180)
                    ) as session:
                        _n, got, got_errs = await dl.download_work(
                            client, session, picked.pid, img_dir,
                            net.proxy_for(cfg, "pixiv"), ugoira_src=True,
                            size=size, detail=picked_detail,
                            ugoira_blur=ugoira_blur,
                        )
                    return got, got_errs

                files, errs, how = await dl.fill_setu_cache(
                    img_dir, picked.pid, picked.user_id, picked.user_name,
                    int(picked.illust_type or 0), pages, want, _fetch,
                )
                if how == "cache":
                    log(f"[{ctx.kind}:{ctx.target_no}] #图 pid {picked.pid} 缓存命中")
                elif how == "gif":
                    log(f"[{ctx.kind}:{ctx.target_no}] #图 pid {picked.pid} 缓存命中 gif")
                elif how == "download":
                    log(f"[{ctx.kind}:{ctx.target_no}] #图 pid {picked.pid} "
                        f"重新缓存 size={want}")

        if not files:
            await ctx.say(f"找到了但下载失败：{'；'.join(errs[:2])}")
            log(f"[{ctx.kind}:{ctx.target_no}] #图 结束：下载失败 {errs[:1]}")
            return

        # ---- 组装文字（走 config.json 的 templates.setu_result）----
        values = _setu_tpl_values(picked, source, mode_label, query, shown_name, cfg)
        text = tpl.render(templates["setu_result"], values)
        if not tpl.is_on(cfg, "setu_result"):
            text = ""
        # 凑数说明也是模板（setu_fallback_note）：能改能关，关了就一个字不发
        note = ""
        if degraded and tpl.is_on(cfg, "setu_fallback_note"):
            note = tpl.render(templates["setu_fallback_note"], values)
        if note:
            text = (text + "\n" + note).strip() if text else note

        picked_files = files if max_images <= 0 else files[:max_images]
        imgs = [Path(f) for f in picked_files if Path(f).exists()]

        # ---- R18：先模糊再发（发送器那边也是这么做的）----
        blurred_r18 = False
        if picked.is_r18:
            sender_cfg = cfg.get("sender") or {}
            # R18 原图档：按目标覆盖（setu.overrides 的 r18_send_image），
            # 没覆盖回落 sender 段全局值
            if not bool(sc.get("r18_send_image",
                               sender_cfg.get("r18_send_image", True))):
                imgs = []
                log(f"[{ctx.kind}:{ctx.target_no}] R18 配置为不发图，只发文字")
            elif imgs:
                want_blur = bool(sc.get("r18_blur", True))
                if want_blur:
                    imgs = await _blur_for_r18(cfg, imgs, True)
                    blurred_r18 = bool(imgs)

        # ---- 按「图文分离」开关决定发法 ----
        per_msg = max(1, min(10, int(sc.get("per_msg_limit") or 10)))
        sent = 0
        if sc.get("split_text_image", True):
            # 分离：文字一条，图片按 per_msg 一批（模板留空就只发图）
            if text:
                await ctx.say(text)
            for chunk in _chunks(imgs, per_msg):
                ok2, why = await _send_images_smart(
                    ctx.bot, ctx.kind, ctx.reply_to, chunk, cfg)
                if ok2:
                    sent += len(chunk)
                elif why == "too_big":
                    await ctx.say("GIF 太大，压到 240 宽还发不出去")
                await asyncio.sleep(0.6)
        else:
            # 合并：首批图带文字一起发，超出 per_msg 的后续批次续发；
            # 统一走 _send_images_smart，保证 GIF 压缩、分批、失败重试都生效。
            if not imgs:
                if text:
                    await ctx.say(text)
            else:
                for idx_c, chunk in enumerate(_chunks(imgs, per_msg)):
                    ok2, why = await _send_images_smart(
                        ctx.bot, ctx.kind, ctx.reply_to, chunk, cfg,
                        text=(text if idx_c == 0 else ""),
                    )
                    if ok2:
                        sent += len(chunk)
                    elif why == "too_big":
                        await ctx.say("GIF 太大，压到 240 宽还发不出去")
                    await asyncio.sleep(0.6)

        log(
            f"[{ctx.kind}:{ctx.target_no}] #图 {shown_name or '-'}（{source}）"
            f"→ pid {picked.pid}，收藏 {picked.bookmark_count}，发图 {sent} 张"
            + ("（合并发送）" if not sc.get("split_text_image", True) else "")
            + ("（降级）" if degraded else "")
            + ("（R18 已模糊）" if blurred_r18 else "")
        )
    except Exception as e:  # noqa: BLE001
        await ctx.say(f"出错了：{type(e).__name__}")
        log(f"#图 异常：{type(e).__name__}: {e}")


def _setu_tpl_values(
    picked: Any,
    source: str,
    mode_label: str,
    query: str,
    shown_name: str,
    cfg: dict[str, Any],
) -> dict[str, Any]:
    """构造点播文案（含结果与 R18/AI 拦截提示）共用的占位符字典。"""
    return {
        "PixivId": picked.pid,
        "IllustTitle": picked.title or "（无标题）",
        "UserId": picked.user_id,
        "UserName": picked.user_name or "未知画师",
        "BookmarkCount": picked.bookmark_count,
        "LikeCount": picked.like_count,
        "ViewCount": picked.view_count,
        "PageCount": picked.page_count,
        "Tags": tpl.fmt_tags(picked.tags, tpl.tags_limit(cfg)),
        "Tag": query or shown_name,
        "Source": source,
        "Mode": mode_label,
        "Query": query,
        "R18": "R18" if picked.is_r18 else "",
        "AI": "AI" if picked.is_ai else "",
        "Date": datetime.now().strftime("%Y-%m-%d"),
    }


def _info_from_detail(detail: dict) -> pw.WorkInfo:
    """把 /ajax/illust/{pid} 的返回转成 WorkInfo。"""
    raw_tags = pw.normalize_tags((detail.get("tags") or {}).get("tags"))
    return pw.WorkInfo(
        pid=int(detail.get("id") or detail.get("illustId") or 0),
        user_id=int(detail.get("userId") or 0),
        user_name=detail.get("userName") or "",
        title=detail.get("title") or "",
        illust_type=int(detail.get("illustType") or 0),
        page_count=int(detail.get("pageCount") or 1),
        is_r18=(detail.get("xRestrict") or 0) >= 1,
        is_ai=pw.is_ai_work(detail, raw_tags),
        tags=raw_tags,
        bookmark_count=int(detail.get("bookmarkCount") or 0),
        view_count=int(detail.get("viewCount") or 0),
        like_count=int(detail.get("likeCount") or 0),
        create_date=detail.get("createDate") or "",
    )


async def _info_of(client: pw.PixivClient, pid: int) -> pw.WorkInfo | None:
    """按 pid 取一个作品，转成 WorkInfo（图地址留给调用方按规格填）。"""
    detail = await client.work_detail(int(pid))
    if not detail:
        return None
    info = _info_from_detail(detail)
    info.pid = int(pid)
    return info


# --------------------------------------------------------------------------
# #搜图（SauceNAO）
# --------------------------------------------------------------------------
def _img_key(ctx: Ctx) -> str:
    return f"{ctx.kind}:{ctx.target_no}:{ctx.user_id}"


def _remember_image(ctx: Ctx, url: str) -> None:
    _LAST_IMAGE[_img_key(ctx)] = (url, time.time())


def _recent_image(ctx: Ctx) -> str:
    item = _LAST_IMAGE.get(_img_key(ctx))
    if not item:
        return ""
    url, ts = item
    if time.time() - ts > RECENT_IMAGE_TTL:
        _LAST_IMAGE.pop(_img_key(ctx), None)
        return ""
    return url


async def _image_from_reply(ctx: Ctx) -> str:
    """回复某条消息时，去把那条消息里的图捞出来（get_msg）。"""
    if not ctx.reply_id:
        return ""
    try:
        r = await ctx.bot.call("get_msg", {"message_id": ctx.reply_id})
    except Exception:  # noqa: BLE001
        return ""
    if not isinstance(r, dict) or r.get("status") == "failed":
        return ""
    data = r.get("data") or {}
    segs = data.get("message") or []
    if isinstance(segs, str):
        return ""
    for seg in segs if isinstance(segs, list) else []:
        if isinstance(seg, dict) and seg.get("type") == "image":
            d = seg.get("data") or {}
            u = str(d.get("url") or d.get("file") or "").strip()
            if u:
                return u
    return ""


async def _fetch_media(src: str) -> bytes:
    """取一张图。QQ 的图走直连（不过 P 站/搜图那两个代理）。"""
    if src.startswith(("http://", "https://")):
        timeout = aiohttp.ClientTimeout(total=25)
        async with aiohttp.ClientSession(timeout=timeout) as s:
            async with s.get(src, headers={"user-agent": "Mozilla/5.0"}) as r:
                if r.status != 200:
                    raise RuntimeError(f"取图返回 {r.status}")
                data = await r.read()
        if len(data) > 25 * 1024 * 1024:
            raise RuntimeError("这张图太大（>25MB）")
        return data
    p = Path(src)
    if p.is_file():
        return p.read_bytes()
    raise RuntimeError("拿不到这张图")


def _to_jpeg(data: bytes, max_side: int = 1600) -> bytes:
    """上传前统一转 JPEG、长边压到 1600：省时间，也避开大图超时。"""
    from PIL import Image

    with Image.open(io.BytesIO(data)) as im:
        im = im.convert("RGB")
        im.thumbnail((max_side, max_side), Image.LANCZOS)
        out = io.BytesIO()
        im.save(out, "JPEG", quality=90)
    return out.getvalue()


async def cmd_sauce(ctx: Ctx, args: list[str]) -> None:
    """#搜图 —— 回复一张图发，或者把图和指令发在同一条消息里。"""
    import piext_sauce as sauce

    cfg = load_config()
    sc = sauce.load_cfg(cfg)
    if not sc["enabled"]:
        await ctx.say("搜图功能还没开（WebUI 的「以图搜图」页里打开）")
        log(f"[{ctx.kind}:{ctx.target_no}] #搜图 中止：功能未启用")
        return
    if not sc["api_key"]:
        await ctx.say("还没配置 SauceNAO API Key（WebUI 的「以图搜图」页）")
        log(f"[{ctx.kind}:{ctx.target_no}] #搜图 中止：没有 key")
        return

    src = ctx.images[-1] if ctx.images else ""
    if not src:
        src = await _image_from_reply(ctx)
    if not src:
        src = _recent_image(ctx)
    if not src:
        await ctx.say(
            "用法：回复一张图发「搜图」，或者把图和指令放在同一条消息里"
        )
        return

    try:
        raw = await _fetch_media(src)
        jpeg = await asyncio.to_thread(_to_jpeg, raw)
    except Exception as e:  # noqa: BLE001
        await ctx.say(f"这张图我取不到：{type(e).__name__}")
        log(f"[{ctx.kind}:{ctx.target_no}] #搜图 取图失败：{type(e).__name__}: {e}")
        return

    log(f"[{ctx.kind}:{ctx.target_no}] #搜图 开始：图 {len(jpeg)} 字节")
    try:
        result = await sauce.search(cfg, jpeg, net.proxy_for(cfg, "saucenao"))
    except sauce.RateLimited as e:
        await ctx.say(str(e))
        return
    except sauce.SauceError as e:
        await ctx.say(str(e))
        log(f"[{ctx.kind}:{ctx.target_no}] #搜图 失败：{e}")
        return

    text = sauce.render_message(result, sc["min_similarity"],
                               tpl.load_templates(cfg), cfg)
    if text:
        await ctx.say(text)
    log(f"[{ctx.kind}:{ctx.target_no}] #搜图 完成：{len(result['hits'])} 条，"
        f"最高 {result['best_similarity']}%")


async def _blur_for_r18(cfg: dict[str, Any], paths: list[Path],
                         enabled: bool = True) -> list[Path]:
    """R18 图片先模糊再发。强度/宽度/是否先缩放取 config.json 的 sender.r18_blur_*。

    开关本身由调用方按 setu_cfg 三态决定（enabled），不再被全局 sender.r18_blur 劫持。
    打码产物统一落到 Cache/blur，避免命中本地归档时把临时糊图写进归档目录。
    模糊是同步 PIL 操作（原尺寸 + 大 sigma 能到几百毫秒），丢线程池别卡事件循环。
    """
    if not enabled:
        return paths
    s = cfg.get("sender") or {}
    try:
        import piext_sender as snd
    except Exception as e:  # noqa: BLE001
        log(f"  R18 模糊不可用（{type(e).__name__}），按原图发")
        return paths

    sigma = float(s.get("r18_blur_sigma", 5))
    width = int(s.get("r18_blur_width", 1200))
    resize_first = bool(s.get("r18_blur_resize", True))
    blur_dir = BASE_DIR / "Cache" / "blur"
    out: list[Path] = []
    for p in paths:
        if p.suffix.lower() == ".gif":
            if re.search(r"_b[\d.]+\.gif$", p.name):
                out.append(p)     # 合成时就逐帧糊好了
                continue
            blurred = await asyncio.to_thread(snd.blur_gif, p, sigma, blur_dir)
        else:
            blurred = await asyncio.to_thread(
                snd.blur_image, p, sigma, width, resize_first, blur_dir
            )
        if blurred:
            out.append(blurred)
        else:
            log(f"  R18 模糊失败，跳过 {p.name}")
    log(f"  R18 已模糊 {len(out)}/{len(paths)} 张"
        f"（sigma={sigma}，{'宽=' + str(width) if resize_first else '原尺寸'}）")
    return out


def _orig_images(detail: dict, img_size: str) -> list[str]:
    """从详情里拿原图地址并按配置缩放。"""
    original = (detail.get("urls") or {}).get("original")
    if not original:
        return []
    return [pw.resize_img_url(pw.to_public_url(original), img_size)]


async def cmd_booru(ctx: Ctx, args: list[str]) -> None:
    """#dan / #yande / #booru / #搜站 / #boorutags 等多图库点播指令胶水。"""
    from piext_booru.commands import handle_booru_command

    cfg = load_config()
    admins = super_admins()
    is_private = ctx.kind != "group"
    is_admin = ctx.user_id in admins
    target_key = str(ctx.target_no)
    trigger = ctx.trigger or "booru"
    args_text = " ".join(args)

    # 若 commands.booru（含当前会话 overrides）未显式指定 r18_send_image，
    # 则沿用 sender.r18_send_image 全局策略，与 #图 行为一致。
    raw_b, _ = cc._extract_raw_booru_cmd(cfg)
    raw_ov = raw_b.get("overrides") if isinstance(raw_b.get("overrides"), dict) else {}
    ov_keys = cc._override_keys_for(target_key, is_private)
    has_explicit_r18_send = ("r18_send_image" in raw_b) or any(
        isinstance(raw_ov.get(k), dict) and "r18_send_image" in raw_ov[k]
        for k in ov_keys
    )
    sender_cfg = cfg.get("sender") or {}
    booru_cmd_cfg: dict[str, Any] | None = None
    if not has_explicit_r18_send and not bool(sender_cfg.get("r18_send_image", True)):
        booru_cmd_cfg = dict(
            cc.effective_cfg(cfg, "booru", target_key=target_key, is_private=is_private)
        )
        booru_cmd_cfg["overrides"] = {}
        booru_cmd_cfg["r18_send_image"] = False

    sent_image = False
    actually_blurred = False

    async def _send_image(
        file_path: Path,
        *,
        is_r18: bool = False,
        blur: bool = False,
        post: dict[str, Any] | None = None,
    ) -> None:
        nonlocal sent_image, actually_blurred
        paths = [Path(file_path)]
        if is_r18 and blur:
            paths = await _blur_for_r18(cfg, paths, True)
            if not paths:
                await ctx.say("R18 图片模糊处理失败，已跳过发送")
                return
            actually_blurred = True
        ok_send, why_send = await _send_images_smart(
            ctx.bot, ctx.kind, ctx.reply_to, paths, cfg
        )
        if ok_send:
            sent_image = True
        else:
            if why_send == "too_big":
                await ctx.say("GIF 太大，压到 240 宽还发不出去")
            else:
                await ctx.say("图片发送失败，请稍后再试")

    try:
        res = await handle_booru_command(
            trigger=trigger,
            args_text=args_text,
            cfg=cfg,
            db_path=pw.DB_PATH,
            cache_dir=BASE_DIR / "Cache",
            target_key=target_key,
            user_id=ctx.user_id,
            is_private=is_private,
            is_admin=is_admin,
            send_text=ctx.say,
            send_image=_send_image,
            cmd_cfg=booru_cmd_cfg,
            tag_db_path=BASE_DIR / "booru_tags.db",
        )
    except Exception as e:  # noqa: BLE001
        await ctx.say(f"多图库点播异常：{type(e).__name__}")
        log(f"[{ctx.kind}:{ctx.target_no}] #{trigger} 异常：{type(e).__name__}: {e}")
        return

    if res.get("ok"):
        if res.get("action") == "reload_tags":
            st = res.get("stats") or {}
            log(f"[{ctx.kind}:{ctx.target_no}] #{trigger} 词库重建完成：entries={st.get('entries', 0)}")
        else:
            post = res.get("post") or {}
            r18_note = (
                "，R18 已模糊"
                if actually_blurred
                else ("，R18 未发图" if (res.get("is_r18") and not sent_image) else "")
            )
            log(
                f"[{ctx.kind}:{ctx.target_no}] #{trigger} → {res.get('site')} "
                f"#{post.get('post_id') or '?'}（rating={post.get('rating') or '?'}，"
                f"{'缓存命中' if res.get('cached') else '新下载'}"
                f"{r18_note}）"
            )
    else:
        log(f"[{ctx.kind}:{ctx.target_no}] #{trigger} 未出图：reason={res.get('reason')}")


# --------------------------------------------------------------------------
# 指令表
# --------------------------------------------------------------------------
COMMANDS: dict[str, Any] = {
    "setu": cmd_random_setu,
    "booru": cmd_booru,
    "help": None,          # 帮助在 handle 里现生成，不在这里挂
    "subscribe_user": cmd_subscribe_user,
    "sync_following": cmd_sync_following,
    "subscribe_tag": cmd_subscribe_tag,
    "list_subs": cmd_list_subs,
    "remove_sub": cmd_remove_sub,
    "ban_tag": cmd_ban_tag,
    "unban_tag": cmd_unban_tag,
    "bind_tag": cmd_bind_tag,
    "unbind_tag": cmd_unbind_tag,
    "pixivcookie": cmd_set_pixiv_cookie,
    "saucenaocookie": cmd_set_saucenao_key,
    "sauce": cmd_sauce,
}


# --------------------------------------------------------------------------
# Bot
# --------------------------------------------------------------------------
class CommandBot:
    def __init__(self) -> None:
        self.ws: aiohttp.ClientWebSocketResponse | None = None
        self.session: aiohttp.ClientSession | None = None
        self._seq = 0
        self._pending: dict[str, asyncio.Future] = {}
        self._reader: asyncio.Task | None = None

    # ---- 发送 ----
    async def call(self, action: str, params: dict[str, Any] | None = None) -> dict:
        assert self.ws is not None
        self._seq += 1
        echo = f"c{self._seq}"
        fut: asyncio.Future = asyncio.get_running_loop().create_future()
        self._pending[echo] = fut
        await self.ws.send_json({
            "action": action, "params": params or {}, "echo": echo
        })
        try:
            return await asyncio.wait_for(fut, timeout=30)
        except asyncio.TimeoutError:
            self._pending.pop(echo, None)
            return {"status": "failed", "wording": "超时"}

    async def send_text(self, kind: str, target_no: int, text: str) -> None:
        seg = [{"type": "text", "data": {"text": text}}]
        if kind == "group":
            await self.call("send_group_msg",
                            {"group_id": target_no, "message": seg})
        else:
            await self.call("send_private_msg",
                            {"user_id": target_no, "message": seg})

    async def send_image(self, kind: str, target_no: int, path: Path) -> bool:
        """发本地图片。外链会被 QQ 吞，所以必须先落盘再发。"""
        seg = [{"type": "image",
                "data": {"file": path.resolve().as_uri()}}]
        if kind == "group":
            r = await self.call("send_group_msg",
                                {"group_id": target_no, "message": seg})
        else:
            r = await self.call("send_private_msg",
                                {"user_id": target_no, "message": seg})
        return r.get("status") == "ok"

    async def send_images(self, kind: str, target_no: int,
                          paths: list[Path]) -> bool:
        """一批图塞进同一条消息发。"""
        seg = [{"type": "image", "data": {"file": p.resolve().as_uri()}}
               for p in paths]
        if not seg:
            return False
        if kind == "group":
            r = await self.call("send_group_msg",
                                {"group_id": target_no, "message": seg})
        else:
            r = await self.call("send_private_msg",
                                {"user_id": target_no, "message": seg})
        return r.get("status") == "ok"

    async def send_mixed(
        self, kind: str, target_no: int, text: str, images: list[Path]
    ) -> bool:
        """文字和图片合成一条消息发出去（图文不分离时用）。"""
        seg: list[dict[str, Any]] = []
        if text:
            seg.append({"type": "text", "data": {"text": text}})
        for p in images:
            if p.exists():
                seg.append({"type": "image",
                            "data": {"file": p.resolve().as_uri()}})
        if not seg:
            return False
        if kind == "group":
            r = await self.call("send_group_msg",
                                {"group_id": target_no, "message": seg})
        else:
            r = await self.call("send_private_msg",
                                {"user_id": target_no, "message": seg})
        return r.get("status") == "ok"

    # ---- 收事件 ----
    async def _read_loop(self) -> None:
        assert self.ws is not None
        async for msg in self.ws:
            if msg.type != aiohttp.WSMsgType.TEXT:
                continue
            try:
                data = json.loads(msg.data)
            except json.JSONDecodeError:
                continue
            echo = data.get("echo")
            if echo and echo in self._pending:
                fut = self._pending.pop(echo)
                if not fut.done():
                    fut.set_result(data)
                continue
            if data.get("post_type") == "message":
                asyncio.create_task(self._safe_handle(data))

    async def _safe_handle(self, data: dict) -> None:
        try:
            await self.handle(data)
        except Exception as e:  # noqa: BLE001
            log(f"处理消息异常：{type(e).__name__}: {e}")

    # ---- 指令解析 ----
    def _pixiv_trigger(self, text: str, cfg: dict[str, Any],
                       kind: str, target: int) -> int | None:
        """无前缀触发：`pixiv 123456` / pixiv 作品链接。"""
        auto = (cfg.get("triggers") or {}).get("pixiv_auto") or {}
        if not auto.get("enabled", True):
            return None
        s = (text or "").strip()
        m = re.match(r"(?i)^pixiv[\s:：]*(\d{6,})$", s)
        if m:
            return int(m.group(1))
        m = re.search(r"pixiv\.net/(?:artworks/|i/|member_illust\.php\?illust_id=)(\d+)",
                      s, re.I)
        if not m:
            return None
        if kind == "group":
            groups = {str(g) for g in (auto.get("groups") or [])}
            if str(target) not in groups:
                return None   # 群里贴链接默认不响应
        return int(m.group(1))

    async def handle(self, data: dict) -> None:
        text = self._plain_text(data)
        if not text:
            return
        text = text.strip()
        if not text:
            return

        cfg = load_config()
        cmd_cfg = cc.load(cfg)
        kind, target_no = self._route(data)
        auto_pid = self._pixiv_trigger(text, cfg, kind, target_no)
        if auto_pid is not None:
            name, args, cid = "pixiv", [str(auto_pid)], "setu"
        else:
            body = cc.split_prefix(text, cmd_cfg["prefixes"])
            if body is None or not body:
                return
            parts = body.split()
            name = parts[0]
            args = parts[1:]
            idx = cc.index_of(cmd_cfg)
            cid = idx.get(name)
            if not cid:
                low = name.lower()
                for kw, mapped in idx.items():
                    if kw.lower() == low:
                        cid = mapped
                        break
            if not cid:
                return  # 不认识的指令，静默（避免刷屏）

        spec = cmd_cfg["items"].get(cid) or {}
        if not spec.get("enabled", True):
            return

        admins = super_admins()
        user_id = int(data.get("user_id") or 0)
        is_admin = user_id in admins

        # 仅超管的指令：非超管连"没这条指令"都不该知道，直接静默
        if spec.get("scope", "admin") == "admin" and not is_admin:
            return

        # ---- 来源过滤：只有「可用群 / 可用私聊」里登记过的才响应 ----
        ok, why = source_allowed(kind, target_no, user_id, admins)
        if not ok:
            log(f"已忽略 {kind}:{target_no} uid={user_id} 的 {name} —— {why}")
            return

        images, reply_id = self._collect_media(data)
        ctx = Ctx(kind, target_no, user_id, self,
                  msg_id=str(data.get("message_id") or ""),
                  images=images, reply_id=reply_id, trigger=name)
        if images:
            _remember_image(ctx, images[-1])

        if cid in ("setu", "sauce"):
            ok_rate, why_rate = rl.hit(cfg, cid, kind, target_no, user_id, is_admin)
            if not ok_rate:
                await ctx.say(why_rate)
                log(f"已拦截 {kind}:{target_no} uid={user_id} 的 {name} —— {why_rate}")
                return

        if cid == "help":
            # 路人只给公共菜单；超管两份都发（先公共后超管）
            pub, adm = cc.help_parts(cmd_cfg)
            if is_admin:
                if pub:
                    await ctx.say(pub)
                if adm:
                    if pub:
                        await asyncio.sleep(1.2)
                    await ctx.say(adm)
                if not pub and not adm:
                    await ctx.say("现在没有可用的指令。")
            else:
                await ctx.say(pub or "现在没有可用的指令。")
            return

        handler = COMMANDS.get(cid)
        if not handler:
            return

        log(f"收到指令 {kind}:{target_no} uid={user_id} → {name}（{cid}）{args}（{why}）")
        await handler(ctx, args)

    @staticmethod
    def _route(data: dict) -> tuple[str, int]:
        if data.get("message_type") == "group":
            return "group", int(data.get("group_id") or 0)
        return "user", int(data.get("user_id") or 0)

    @staticmethod
    def _collect_media(data: dict) -> tuple[list[str], str]:
        """从消息段里取图片（url 或本地路径）和被回复的消息 id。"""
        imgs: list[str] = []
        reply_id = ""
        msg = data.get("message")
        if not isinstance(msg, list):
            return imgs, reply_id
        for seg in msg:
            if not isinstance(seg, dict):
                continue
            t = seg.get("type")
            d = seg.get("data") or {}
            if t == "image":
                u = str(d.get("url") or d.get("file") or "").strip()
                if u:
                    imgs.append(u)
            elif t == "reply":
                rid = str(d.get("id") or "").strip()
                if rid:
                    reply_id = rid
        return imgs, reply_id

    @staticmethod
    def _plain_text(data: dict) -> str:
        msg = data.get("message")
        if isinstance(msg, str):
            return msg
        if isinstance(msg, list):
            out = []
            for seg in msg:
                if seg.get("type") == "text":
                    out.append((seg.get("data") or {}).get("text") or "")
            return "".join(out)
        return ""

    # ---- 主循环 ----
    async def run_forever(self) -> None:
        url = bot_ws_url()
        while True:
            try:
                log(f"连接 {url}")
                async with aiohttp.ClientSession(
                    timeout=aiohttp.ClientTimeout(total=None)
                ) as session:
                    self.session = session
                    async with session.ws_connect(url, heartbeat=30) as ws:
                        self.ws = ws
                        log("已连接，等待指令")
                        self._reader = asyncio.create_task(self._read_loop())
                        await self._reader
            except asyncio.CancelledError:
                raise
            except Exception as e:  # noqa: BLE001
                log(f"连接断开：{type(e).__name__}: {e}，{RECONNECT_SECONDS}s 后重连")
                await asyncio.sleep(RECONNECT_SECONDS)
            finally:
                self.ws = None
                self._pending.clear()


async def main() -> None:
    pw.db_init()
    log("指令服务启动")
    bot = CommandBot()
    await bot.run_forever()


if __name__ == "__main__":
    try:
        asyncio.run(main())
    except KeyboardInterrupt:
        log("已停止")
