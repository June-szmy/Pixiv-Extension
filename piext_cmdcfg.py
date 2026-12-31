"""piext_cmdcfg.py —— QQ 指令的配置：前缀、触发词、适用范围

原来指令表是写死在 piext_commands.py 里的 dict，改不了。现在挪到这里：
  * 前缀可以配多个（默认 # 和全角 ＃）
  * 一个功能可以有多个触发词
  * 每个功能能单独设「仅超管」还是「所有人」
  * 能整体关掉

存 config.json 的 commands 段，缺键用默认值。web 和 bot 两边都读这里。
"""

from __future__ import annotations

import re
from typing import Any

# 多图库点播默认触发词 / 别名
BOORU_DEFAULT_ALIASES: list[str] = [
    "booru", "搜站",
    "dan", "danbooru", "dans", "danboorus", "ds", "danr", "danboorur",
    "yande", "yande.re", "yandes", "yande.safe", "yandesafe", "ys", "yander",
    "boorutags", "重载词库",
]

BOORU_CMD_DEFAULTS: dict[str, Any] = {
    "enabled": True,
    "aliases": list(BOORU_DEFAULT_ALIASES),
    "cooldown_sec": 10,
    "daily_limit": 0,
    "allow_r18": False,
    "r18_blur": True,
    "r18_send_image": True,
    "default_site": "danbooru",
    "overrides": {},
}

BOORU_OVERRIDE_KEYS: tuple[str, ...] = (
    "enabled",
    "cooldown_sec",
    "daily_limit",
    "allow_r18",
    "r18_blur",
    "r18_send_image",
    "default_site",
)

# 每个功能的定义。id 是代码里的稳定标识，别改；keywords 是默认触发词。
COMMAND_DEFS: list[dict[str, Any]] = [
    {
        "id": "setu", "group": "通用", "label": "要一张图",
        "keywords": ["图", "涩图"], "scope": "admin", "sensitive": False,
        "usage": "图 [标签名 | 作品ID]", "desc": "来一张图；纯数字当作品 ID 直接发",
    },
    {
        "id": "booru", "group": "通用", "label": "多图库点播",
        "keywords": list(BOORU_DEFAULT_ALIASES), "scope": "all", "sensitive": False,
        "usage": "booru [站点] [标签]", "desc": "从 Danbooru / Yande.re 等外部图库按标签抽图",
    },
    {
        "id": "sauce", "group": "通用", "label": "以图搜图",
        "keywords": ["搜图", "以图搜图"], "scope": "all", "sensitive": False,
        "usage": "搜图（回复一张图）", "desc": "用 SauceNAO 反查这张图的出处",
    },
    {
        "id": "help", "group": "通用", "label": "帮助",
        # 帮助本身必须所有人可用，不然路人连菜单都看不到
        "keywords": ["帮助", "菜单"], "scope": "all", "sensitive": False,
        "fixed_scope": "all",
        "usage": "帮助", "desc": "显示这份清单",
    },
    {
        "id": "subscribe_user", "group": "订阅管理", "label": "订阅画师",
        "keywords": ["订阅画师"], "scope": "admin", "sensitive": False,
        "usage": "订阅画师 画师ID", "desc": "订阅 P 站画师（可一次给多个）",
    },
    {
        "id": "sync_following", "group": "订阅管理", "label": "同步画师",
        "keywords": ["同步画师"], "scope": "admin", "sensitive": False,
        "usage": "同步画师", "desc": "导入 P 站账号关注的全部画师",
    },
    {
        "id": "subscribe_tag", "group": "订阅管理", "label": "订阅标签",
        "keywords": ["订阅标签"], "scope": "admin", "sensitive": False,
        "usage": "订阅标签 标签名", "desc": "订阅 P 站标签",
    },
    {
        "id": "list_subs", "group": "订阅管理", "label": "查看订阅",
        "keywords": ["订阅列表", "已订列表"], "scope": "admin", "sensitive": False,
        "usage": "订阅列表", "desc": "查看当前群/私聊的订阅",
    },
    {
        "id": "remove_sub", "group": "订阅管理", "label": "取消订阅",
        "keywords": ["移除订阅", "取消订阅"], "scope": "admin", "sensitive": False,
        "usage": "移除订阅 ID", "desc": "取消某条订阅",
    },
    {
        "id": "ban_tag", "group": "标签控制", "label": "屏蔽标签",
        "keywords": ["禁止标签", "屏蔽标签"], "scope": "admin", "sensitive": False,
        "usage": "禁止标签 标签名", "desc": "屏蔽标签，命中的作品不推送",
    },
    {
        "id": "unban_tag", "group": "标签控制", "label": "解除屏蔽",
        "keywords": ["解禁标签", "解锁标签"], "scope": "admin", "sensitive": False,
        "usage": "解禁标签 标签名", "desc": "解除标签屏蔽",
    },
    {
        "id": "bind_tag", "group": "标签控制", "label": "绑定标签",
        "keywords": ["绑定标签", "标签糖"], "scope": "admin", "sensitive": False,
        "usage": "绑定标签 关键词 真实标签", "desc": "标签糖：让「白丝」去搜「白タイツ」",
    },
    {
        "id": "unbind_tag", "group": "标签控制", "label": "解绑标签",
        "keywords": ["解绑标签"], "scope": "admin", "sensitive": False,
        "usage": "解绑标签 关键词", "desc": "解除标签绑定",
    },
    {
        "id": "pixivcookie", "group": "凭据", "label": "换 Pixiv cookie",
        "keywords": ["pck"], "scope": "admin", "sensitive": True, "hidden": True,
        "usage": "pck <完整 cookie>", "desc": "在 QQ 里直接更新 Pixiv cookie（建议私聊发）",
    },
    {
        "id": "saucenaocookie", "group": "凭据", "label": "换 SauceNAO API Key",
        "keywords": ["sck", "sak"], "scope": "admin", "sensitive": True, "hidden": True,
        "usage": "sck <API Key>", "desc": "在 QQ 里直接更新 SauceNAO API Key（建议私聊发）",
    },
]

DEF_BY_ID: dict[str, dict[str, Any]] = {d["id"]: d for d in COMMAND_DEFS}

DEFAULT_PREFIXES = ["#", "＃"]

# 前缀限制：太长的前缀会误伤正常聊天
MAX_PREFIXES = 6
MAX_PREFIX_LEN = 3
MAX_KEYWORDS_PER_CMD = 32
MAX_KEYWORD_LEN = 24


def default_booru_cfg() -> dict[str, Any]:
    """返回多图库点播（booru）指令配置节默认值。"""
    return {
        "enabled": bool(BOORU_CMD_DEFAULTS["enabled"]),
        "aliases": list(BOORU_CMD_DEFAULTS["aliases"]),
        "cooldown_sec": int(BOORU_CMD_DEFAULTS["cooldown_sec"]),
        "daily_limit": int(BOORU_CMD_DEFAULTS["daily_limit"]),
        "allow_r18": bool(BOORU_CMD_DEFAULTS["allow_r18"]),
        "r18_blur": bool(BOORU_CMD_DEFAULTS["r18_blur"]),
        "r18_send_image": bool(BOORU_CMD_DEFAULTS["r18_send_image"]),
        "default_site": str(BOORU_CMD_DEFAULTS["default_site"]),
        "overrides": {},
    }


def _clean_aliases(raw: Any) -> list[str]:
    if isinstance(raw, str):
        raw = re.split(r"[,，、\s]+", raw)
    if not isinstance(raw, (list, tuple)):
        return list(BOORU_DEFAULT_ALIASES)
    out: list[str] = []
    for item in raw:
        s = str(item or "").strip()
        if s and s not in out:
            out.append(s)
    return out[:MAX_KEYWORDS_PER_CMD]


def _coerce_non_neg_float(val: Any, default: float) -> float:
    try:
        num = float(val)
        if num >= 0:
            return num
    except (TypeError, ValueError):
        pass
    return default


def _coerce_non_neg_int(val: Any, default: int) -> int:
    try:
        num = int(val)
        if num >= 0:
            return num
    except (TypeError, ValueError):
        pass
    return default


def normalize_booru_cfg(raw: Any) -> dict[str, Any]:
    """归一化 booru 指令配置节，缺省键回落 BOORU_CMD_DEFAULTS。"""
    out = default_booru_cfg()
    if not isinstance(raw, dict):
        return out
    if "enabled" in raw:
        out["enabled"] = bool(raw["enabled"])
    if "aliases" in raw:
        out["aliases"] = _clean_aliases(raw["aliases"])
    if "cooldown_sec" in raw:
        out["cooldown_sec"] = _coerce_non_neg_float(raw["cooldown_sec"], float(out["cooldown_sec"]))
    if "daily_limit" in raw:
        out["daily_limit"] = _coerce_non_neg_int(raw["daily_limit"], int(out["daily_limit"]))
    if "allow_r18" in raw:
        out["allow_r18"] = bool(raw["allow_r18"])
    if "r18_blur" in raw:
        out["r18_blur"] = bool(raw["r18_blur"])
    if "r18_send_image" in raw:
        out["r18_send_image"] = bool(raw["r18_send_image"])
    if "default_site" in raw:
        ds = str(raw.get("default_site") or "").strip().lower()
        if ds:
            out["default_site"] = ds

    raw_ov = raw.get("overrides")
    if isinstance(raw_ov, dict):
        clean_ov: dict[str, dict[str, Any]] = {}
        for k, patch in raw_ov.items():
            kk = str(k or "").strip()
            if not kk or not isinstance(patch, dict):
                continue
            item: dict[str, Any] = {}
            for ok in BOORU_OVERRIDE_KEYS:
                if ok not in patch:
                    continue
                if ok == "cooldown_sec":
                    item[ok] = _coerce_non_neg_float(patch[ok], float(out["cooldown_sec"]))
                elif ok == "daily_limit":
                    item[ok] = _coerce_non_neg_int(patch[ok], int(out["daily_limit"]))
                elif ok == "default_site":
                    ds = str(patch[ok] or "").strip().lower()
                    if ds:
                        item[ok] = ds
                else:
                    item[ok] = bool(patch[ok])
            if item:
                clean_ov[kk] = item
        out["overrides"] = clean_ov
    return out


def _extract_raw_booru_cmd(cfg: dict[str, Any] | None) -> tuple[dict[str, Any], dict[str, Any]]:
    """从整份配置或独立 booru 指令配置中提取 (raw_booru_cmd, raw_booru_item)。"""
    if not isinstance(cfg, dict):
        return {}, {}
    cmds = cfg.get("commands")
    if isinstance(cmds, dict):
        raw_b = cmds.get("booru") if isinstance(cmds.get("booru"), dict) else {}
        items = cmds.get("items") if isinstance(cmds.get("items"), dict) else {}
        raw_item = items.get("booru") if isinstance(items.get("booru"), dict) else {}
        if raw_b or raw_item:
            return raw_b, raw_item
    if isinstance(cfg.get("booru_cmd"), dict):
        return cfg["booru_cmd"], {}
    if any(k in cfg for k in ("aliases", "cooldown_sec", "daily_limit", "allow_r18", "r18_blur", "r18_send_image", "default_site", "overrides")):
        return cfg, {}
    return {}, {}


def get_cmd_cfg(cfg: dict[str, Any] | None, cmd_id: str) -> dict[str, Any]:
    """读取指定指令的配置节；cmd_id=='booru' 返回归一化后的 booru 指令配置节。"""
    if cmd_id == "booru":
        raw_b, raw_item = _extract_raw_booru_cmd(cfg)
        out = normalize_booru_cfg(raw_b)
        if "enabled" not in raw_b and "enabled" in raw_item:
            out["enabled"] = bool(raw_item["enabled"])
        if "aliases" not in raw_b and isinstance(raw_item.get("keywords"), list):
            out["aliases"] = _clean_aliases(raw_item["keywords"])
        return out
    loaded = load(cfg or {})
    return dict(loaded["items"].get(cmd_id) or {})


def _override_keys_for(target_key: str | int | None, is_private: bool) -> list[str]:
    keys: list[str] = []
    if is_private:
        keys.append("private")
    if target_key is not None:
        raw_s = str(target_key).strip()
        if raw_s and raw_s not in keys:
            keys.append(raw_s)
        if ":" in raw_s:
            tail = raw_s.split(":", 1)[1].strip()
            if tail and tail not in keys:
                keys.append(tail)
        elif raw_s:
            pref = f"user:{raw_s}" if is_private else f"group:{raw_s}"
            if pref not in keys:
                keys.append(pref)
    return keys


def effective_cfg(
    cfg: dict[str, Any] | None,
    cmd_id: str = "booru",
    *,
    target_key: str | int | None = None,
    is_private: bool = False,
) -> dict[str, Any]:
    """计算目标会话上的有效指令配置（三态 overrides：缺键继承，显式键覆盖）。"""
    if cmd_id != "booru":
        return get_cmd_cfg(cfg, cmd_id)
    raw_b, _ = _extract_raw_booru_cmd(cfg)
    out = get_cmd_cfg(cfg, "booru")
    # 沿用 setu_cfg 约定：全局未显式指定 r18_blur 时，私聊默认不模糊
    if is_private and "r18_blur" not in raw_b:
        out["r18_blur"] = False
    overrides = out.get("overrides") or {}
    for k in _override_keys_for(target_key, is_private):
        patch = overrides.get(k)
        if isinstance(patch, dict):
            for ok in BOORU_OVERRIDE_KEYS:
                if ok in patch:
                    out[ok] = patch[ok]
    return out


def _default_items() -> dict[str, dict[str, Any]]:
    return {
        d["id"]: {"keywords": list(d["keywords"]), "scope": d["scope"], "enabled": True}
        for d in COMMAND_DEFS
    }


def default_config() -> dict[str, Any]:
    return {
        "prefixes": list(DEFAULT_PREFIXES),
        "items": _default_items(),
        "booru": default_booru_cfg(),
    }


def load(cfg: dict[str, Any]) -> dict[str, Any]:
    """从 config.json 里取指令配置，缺的键回落到默认值。"""
    raw = cfg.get("commands") or {}
    out = default_config()

    prefixes = raw.get("prefixes")
    if isinstance(prefixes, list):
        clean = [str(p) for p in prefixes if str(p).strip()]
        if clean:
            out["prefixes"] = clean[:MAX_PREFIXES]

    items = raw.get("items")
    if isinstance(items, dict):
        for cid, spec in items.items():
            if cid not in DEF_BY_ID or not isinstance(spec, dict):
                continue
            cur = out["items"][cid]
            kws = spec.get("keywords")
            if isinstance(kws, list):
                kws = [str(k).strip() for k in kws if str(k).strip()]
                # 允许清空？清空等于这个功能没有触发词，等于关掉。保留空列表也行。
                cur["keywords"] = kws[:MAX_KEYWORDS_PER_CMD]
            scope = str(spec.get("scope") or cur["scope"])
            cur["scope"] = "all" if scope == "all" else "admin"
            if "enabled" in spec:
                cur["enabled"] = bool(spec["enabled"])
            # 敏感指令（改凭据）永远仅超管，配置写错也不放开
            if DEF_BY_ID[cid].get("sensitive"):
                cur["scope"] = "admin"
            # 帮助必须所有人可用，否则路人看不到菜单
            fixed = DEF_BY_ID[cid].get("fixed_scope")
            if fixed:
                cur["scope"] = fixed

    if isinstance(raw.get("booru"), dict):
        out["booru"] = normalize_booru_cfg(raw.get("booru"))
        # 若 commands.booru 显式配置了 aliases，同步到 items.booru.keywords（未单独覆盖 items.booru 时）
        raw_items = raw.get("items") if isinstance(raw.get("items"), dict) else {}
        if "booru" not in raw_items:
            out["items"]["booru"]["keywords"] = list(out["booru"]["aliases"])
            out["items"]["booru"]["enabled"] = bool(out["booru"]["enabled"])
    return out


def index_of(cmd_cfg: dict[str, Any]) -> dict[str, str]:
    """触发词 → 功能 id。同一个词被两个功能占用时，靠前的赢（保存时已校验不许冲突）。"""
    idx: dict[str, str] = {}
    for d in COMMAND_DEFS:
        cid = d["id"]
        spec = cmd_cfg["items"].get(cid) or {}
        if not spec.get("enabled", True):
            continue
        for kw in spec.get("keywords") or []:
            idx.setdefault(kw, cid)
    return idx


def split_prefix(text: str, prefixes: list[str]) -> str | None:
    """看这行是不是以某个前缀开头，是就把前缀剥掉返回正文。

    长前缀优先，免得 "%" 和 "%%" 同时配着时认错。
    """
    for p in sorted((x for x in prefixes if x), key=len, reverse=True):
        if text.startswith(p):
            return text[len(p):].strip()
    return None


def match(text: str, cmd_cfg: dict[str, Any] | None = None) -> tuple[str | None, str, str]:
    """解析一条消息是否命中已启用指令。返回 (cmd_id, trigger, args_text)。"""
    cfg = cmd_cfg if isinstance(cmd_cfg, dict) and "items" in cmd_cfg else load(cmd_cfg or {})
    body = split_prefix((text or "").strip(), cfg.get("prefixes") or DEFAULT_PREFIXES)
    if body is None or not body:
        return None, "", ""
    parts = body.split(None, 1)
    trigger = parts[0]
    args_text = parts[1].strip() if len(parts) > 1 else ""
    idx = index_of(cfg)
    cid = idx.get(trigger)
    if cid is None:
        trig_low = trigger.lower()
        for kw, mapped_cid in idx.items():
            if kw.lower() == trig_low:
                cid = mapped_cid
                break
    return cid, trigger, args_text


def _usage_for(d: dict[str, Any], kws: list[str]) -> str:
    """用法里的开头那个词要跟着当前触发词走，别写死默认词。

    usage 都是「默认词 + 参数」的写法，比如 "图 [标签名 | 作品ID]"。
    """
    u = str(d.get("usage") or d["keywords"][0])
    default_head = d["keywords"][0]
    if kws and u.startswith(default_head):
        return kws[0] + u[len(default_head):]
    return u


def _collect(cmd_cfg: dict[str, Any], scope: str) -> dict[str, list[str]]:
    """按分组收集某一档（all / admin）的指令行。隐藏的不进帮助。"""
    p = (cmd_cfg.get("prefixes") or ["#"])[0]
    groups: dict[str, list[str]] = {}
    for d in COMMAND_DEFS:
        if d.get("hidden"):
            continue
        spec = cmd_cfg["items"].get(d["id"]) or {}
        if not spec.get("enabled", True):
            continue
        if spec.get("scope", "admin") != scope:
            continue
        kws = spec.get("keywords") or []
        if not kws:
            continue
        line = f"{p}{_usage_for(d, kws):<16} {d['desc']}"
        if len(kws) > 1:
            line += f"（也可用 {'、'.join(p + k for k in kws[1:])}）"
        groups.setdefault(d["group"], []).append(line)
    return groups


def _render(head: str, groups: dict[str, list[str]]) -> str:
    out = [head, ""]
    for name, lines in groups.items():
        out.append(f"【{name}】")
        out.extend(lines)
        out.append("")
    return "\n".join(out).rstrip()


def _head(cmd_cfg: dict[str, Any], title: str) -> str:
    prefixes = [p for p in (cmd_cfg.get("prefixes") or ["#"]) if p]
    if len(prefixes) <= 1:
        return f"{title}："
    return f"{title}（前缀 {' '.join(prefixes)} 任选其一）："


def help_parts(cmd_cfg: dict[str, Any]) -> tuple[str, str]:
    """拆成两份菜单：公共的（所有人可用）、超管的。

    非超管只该看到公共那份；超管两份都要。凭据类标了 hidden，两份都不出现。
    """
    public = _collect(cmd_cfg, "all")
    admin_only = _collect(cmd_cfg, "admin")

    pub_text = _render(_head(cmd_cfg, "可用指令"), public) if public else ""
    adm_text = _render(_head(cmd_cfg, "超管指令"), admin_only) if admin_only else ""
    return pub_text, adm_text


def help_text(cmd_cfg: dict[str, Any], is_admin: bool) -> str:
    """拼成一份文本，给网页预览用。"""
    pub, adm = help_parts(cmd_cfg)
    parts = [x for x in ((pub, adm) if is_admin else (pub,)) if x]
    return "\n\n".join(parts) if parts else "现在没有可用的指令。"


# --------------------------------------------------------------------------
# 校验 / 归一
# --------------------------------------------------------------------------
_WS_RE = re.compile(r"\s+")


def validate(payload: Any) -> tuple[dict[str, Any] | None, str | None]:
    """校验前端提交的配置。返回 (干净配置, 错误)。"""
    if not isinstance(payload, dict):
        return None, "提交的数据格式不对"

    raw_prefixes = payload.get("prefixes")
    if not isinstance(raw_prefixes, list):
        return None, "prefixes 要是列表"
    prefixes: list[str] = []
    for p in raw_prefixes:
        s = str(p)
        if not s.strip():
            continue
        if _WS_RE.search(s):
            return None, f"前缀里不能有空格：{s!r}"
        if len(s) > MAX_PREFIX_LEN:
            return None, f"前缀太长（最多 {MAX_PREFIX_LEN} 个字）：{s}"
        if s not in prefixes:
            prefixes.append(s)
    if not prefixes:
        return None, "至少要留一个前缀"
    if len(prefixes) > MAX_PREFIXES:
        return None, f"前缀最多 {MAX_PREFIXES} 个"

    raw_items = payload.get("items")
    if not isinstance(raw_items, dict):
        return None, "items 要是对象"

    items: dict[str, dict[str, Any]] = {}
    used: dict[str, str] = {}
    for cid, spec in raw_items.items():
        if cid not in DEF_BY_ID:
            continue
        if not isinstance(spec, dict):
            return None, f"{cid} 的配置格式不对"

        kws_raw = spec.get("keywords")
        if isinstance(kws_raw, str):
            kws_raw = re.split(r"[,，、\s]+", kws_raw)
        if not isinstance(kws_raw, list):
            return None, f"{cid} 的触发词要是列表"

        kws: list[str] = []
        for k in kws_raw:
            s = str(k).strip()
            if not s:
                continue
            if _WS_RE.search(s):
                return None, f"触发词里不能有空格：{s!r}"
            if len(s) > MAX_KEYWORD_LEN:
                return None, f"触发词太长：{s[:12]}…"
            if s in used and used[s] != cid:
                return None, f"触发词「{s}」被两个功能同时占用了（{used[s]} / {cid}）"
            used[s] = cid
            if s not in kws:
                kws.append(s)
        if len(kws) > MAX_KEYWORDS_PER_CMD:
            return None, f"{cid} 的触发词最多 {MAX_KEYWORDS_PER_CMD} 个"

        scope = "all" if str(spec.get("scope")) == "all" else "admin"
        if DEF_BY_ID[cid].get("sensitive"):
            scope = "admin"      # 改凭据的不许放开给别人
        fixed = DEF_BY_ID[cid].get("fixed_scope")
        if fixed:
            scope = fixed        # 帮助固定所有人可用
        items[cid] = {
            "keywords": kws,
            "scope": scope,
            "enabled": bool(spec.get("enabled", True)),
        }

    # 缺的功能补默认，免得前端只提交了一部分就丢配置
    for d in COMMAND_DEFS:
        items.setdefault(d["id"], {
            "keywords": list(d["keywords"]),
            "scope": d["scope"],
            "enabled": True,
        })

    out: dict[str, Any] = {"prefixes": prefixes, "items": items}
    if "booru" in payload:
        out["booru"] = normalize_booru_cfg(payload.get("booru"))
    return out, None