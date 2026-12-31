"""piext_templates.py —— 消息文案模板

推送和 #图 的文案都从这里出，全部可在 WebUI 的「消息模板」里改。
模板里用 {占位符}，渲染时替换；不认识的占位符原样留着，方便发现自己打错。

存 config.json 的 templates 段，缺键用 DEFAULT_TEMPLATES。
"""

from __future__ import annotations

import re
from typing import Any

# 占位符 → 给人看的说明。WebUI 的下拉直接读这个列表。
PLACEHOLDERS: list[tuple[str, str]] = [
    ("{PixivId}", "作品 ID"),
    ("{IllustTitle}", "作品标题"),
    ("{UserId}", "画师 ID"),
    ("{UserName}", "画师名"),
    ("{BookmarkCount}", "收藏数"),
    ("{LikeCount}", "点赞数"),
    ("{ViewCount}", "浏览数"),
    ("{PageCount}", "页数"),
    ("{Tags}", "作品标签"),
    ("{Tag}", "订阅的标签 / 搜索词"),
    ("{Source}", "来源（画师订阅 / 标签订阅 / 指定标签）"),
    ("{Mode}", "随机模式"),
    ("{Query}", "这次搜的词或作品 ID"),
    ("{R18}", "R18 作品才有的标记"),
    ("{AI}", "AI 作品才有的标记"),
    ("{Date}", "今天日期"),
]

# #搜图（SauceNAO）模板的占位符，和上面 Pixiv 那套分开发：
# 文案设置页的补全按模板组选列表，别把推送的占位符混进搜图的框里
SAUCE_PLACEHOLDERS: list[tuple[str, str]] = [
    ("{Index}", "第几条结果"),
    ("{Similarity}", "相似度（%）"),
    ("{Creator}", "作者名"),
    ("{Source}", "来源站点"),
    ("{Title}", "作品名"),
    ("{Characters}", "角色"),
    ("{Material}", "素材"),
    ("{PixivId}", "Pixiv 作品 ID"),
    ("{Url}", "结果链接"),
    ("{IndexName}", "索引库名"),
    ("{Count}", "找到几条（开头模板用）"),
    ("{MinSimilarity}", "相似度门槛（没结果模板用）"),
    ("{Best}", "最高相似度（没结果模板用）"),
]

# 多图库点播（Booru）模板占位符
BOORU_PLACEHOLDERS: list[tuple[str, str]] = [
    ("{Site}", "站点名（如 danbooru / yandere）"),
    ("{PostId}", "帖子 ID"),
    ("{Artist}", "画师名"),
    ("{Rating}", "分级（g / s / q / e）"),
    ("{Score}", "评分"),
    ("{Tags}", "作品标签"),
    ("{Url}", "原帖链接"),
]

DEFAULT_TEMPLATES: dict[str, str] = {
    # #图：开搜前那句提示（可在 WebUI 关掉）
    "setu_hint": "正在找图（{Mode}）…",
    "setu_hint_query": "正在找「{Query}」…",
    # #图：找到之后发的那条文字
    "setu_result": "[{Source}]来一张：\n{UserName}({UserId})的{IllustTitle}\npixiv {PixivId}",
    # 多图库点播（#dan / #yande / #booru）：默认空串，保持纯图极简发送
    "booru_result": "",
    # #图：挑不到够门槛的图、又选了「只回提示」时发这一句
    "setu_not_found": "没找到达标的图（{Query}），换个标签或等会儿再试",
    # #图：挑不到够门槛的图、选了「发一张凑数」时跟在结果后面的说明
    "setu_fallback_note": "（没挑到达标的图，给你一张新的）",
    # #图：指定作品 ID 时被 R18 / AI 权限拦下发这一句
    "setu_r18_blocked": "作品 {PixivId} 是 R18，这边没开 R18 权限",
    "setu_ai_blocked": "作品 {PixivId} 是 AI 作品，这边没开 AI 权限",
    # #搜图：SauceNAO 结果（header 一条、每条一个 item 块、没结果一条）
    "sauce_header": "以图搜图：找到 {Count} 个",
    "sauce_item": "作者：{Creator}\n来源：{Source}\n作品：{Title}\n角色：{Characters}\n素材：{Material}\n相似度：{Similarity}% · {IndexName}",
    "sauce_none": "没搜到相似度 ≥ {MinSimilarity}% 的结果（最高 {Best}%）",
    # 推送：标签订阅 / 画师订阅
    "push_tag": "[{Tag}]出现了新作品：\n{UserName}({UserId})的{IllustTitle}\npixiv {PixivId}",
    "push_user": "{UserName}（{UserId}）发布了新作品：\n{IllustTitle}\npixiv {PixivId}",
}

# 模板的展示信息：分组、标题、说明
TEMPLATE_META: list[dict[str, Any]] = [
    {
        "key": "setu_hint",
        "group": "点播",
        "label": "随机找图时的提示",
        "desc": "没有指定标签也没有指定作品时，开搜前先发这一句",
        "default": DEFAULT_TEMPLATES["setu_hint"],
    },
    {
        "key": "setu_hint_query",
        "group": "点播",
        "label": "指定标签 / 作品时的提示",
        "desc": "指定标签名或作品 ID 时用的那一句",
        "default": DEFAULT_TEMPLATES["setu_hint_query"],
    },
    {
        "key": "setu_result",
        "group": "点播",
        "label": "找到图之后发什么",
        "desc": "文字单独一条发出；清空就只发图不发字",
        "default": DEFAULT_TEMPLATES["setu_result"],
    },
    {
        "key": "booru_result",
        "group": "点播",
        "label": "多图库点播附带文案",
        "desc": "留空则纯图极简发送；可用 {Site} {PostId} {Artist} {Rating} {Score} {Tags} {Url}",
        "default": DEFAULT_TEMPLATES["booru_result"],
    },
    {
        "key": "setu_not_found",
        "group": "点播",
        "label": "没挑到图时的提示",
        "desc": "「挑不到时」选了只回提示才会发；可用 {Query} 占位",
        "default": DEFAULT_TEMPLATES["setu_not_found"],
    },
    {
        "key": "setu_fallback_note",
        "group": "点播",
        "label": "降级凑数时的说明",
        "desc": "「挑不到时」选了发一张凑数才会发，跟在结果文字后面；可用 {Query} 占位，关掉就不发",
        "default": DEFAULT_TEMPLATES["setu_fallback_note"],
    },
    {
        "key": "setu_r18_blocked",
        "group": "点播",
        "label": "点播 R18 被拦截时的提示",
        "desc": "未开 R18 权限却指定 R18 作品 ID 时发送；可用 {PixivId} {IllustTitle} {UserName} 等占位符，关掉就不回复",
        "default": DEFAULT_TEMPLATES["setu_r18_blocked"],
    },
    {
        "key": "setu_ai_blocked",
        "group": "点播",
        "label": "点播 AI 作品被拦截时的提示",
        "desc": "未开 AI 权限却指定 AI 作品 ID 时发送；可用 {PixivId} {IllustTitle} {UserName} 等占位符，关掉就不回复",
        "default": DEFAULT_TEMPLATES["setu_ai_blocked"],
    },
    {
        "key": "sauce_header",
        "group": "SauceNAO",
        "label": "搜到结果时的开头",
        "desc": "有结果才发；{Count} 是条数",
        "default": DEFAULT_TEMPLATES["sauce_header"],
    },
    {
        "key": "sauce_item",
        "group": "SauceNAO",
        "label": "每条结果的格式",
        "desc": "一行一个字段，值为空的那行会自动不显示；可用 {Creator} {Source} {Title} {Characters} {Material} {Similarity} {IndexName} {PixivId} {Url}",
        "default": DEFAULT_TEMPLATES["sauce_item"],
    },
    {
        "key": "sauce_none",
        "group": "SauceNAO",
        "label": "没搜到时的提示",
        "desc": "可用 {MinSimilarity} 和 {Best}（实际最高相似度）",
        "default": DEFAULT_TEMPLATES["sauce_none"],
    },
    {
        "key": "push_tag",
        "group": "推送",
        "label": "标签订阅的文案",
        "desc": "订阅标签扫到新作品时发这一条",
        "default": DEFAULT_TEMPLATES["push_tag"],
    },
    {
        "key": "push_user",
        "group": "推送",
        "label": "画师订阅的文案",
        "desc": "订阅画师发了新作品时发这一条",
        "default": DEFAULT_TEMPLATES["push_user"],
    },
]

# #图 的「正在找…」提示总开关，单独放，不写进模板本身
DEFAULT_SETU_HINT_ENABLED = True


def toggle_map(cfg: dict[str, Any]) -> dict[str, bool]:
    """每条模板各自的开关。默认全开。

    老的 setu_hint_enabled 仍然兼容：没单独设过 setu_hint 时按它算。
    """
    raw = cfg.get("templates") or {}
    saved = raw.get("toggle") or {}
    out: dict[str, bool] = {k: True for k in DEFAULT_TEMPLATES}
    for k in out:
        if k in saved:
            out[k] = bool(saved[k])
    legacy = raw.get("setu_hint_enabled")
    if legacy is not None:
        if "setu_hint" not in saved:
            out["setu_hint"] = bool(legacy)
        if "setu_hint_query" not in saved:
            out["setu_hint_query"] = bool(legacy)
    return out


def is_on(cfg: dict[str, Any], key: str) -> bool:
    """这条模板要不要发。"""
    return bool(toggle_map(cfg).get(key, True))

# {Tags} 最多显示几个（0 = 全显示）。超了就写「a, b等5个标签」。
DEFAULT_TAGS_LIMIT = 0
MAX_TAGS_LIMIT = 50

# 占位符名允许数字（{R18} 这种），所以不能只认字母
_VAR_RE = re.compile(r"\{([A-Za-z][A-Za-z0-9]*)\}")


def load_templates(cfg: dict[str, Any]) -> dict[str, str]:
    """从 config 里取模板，缺的键回落默认值。"""
    raw = cfg.get("templates") or {}
    out = dict(DEFAULT_TEMPLATES)
    for k in DEFAULT_TEMPLATES:
        if k in raw and isinstance(raw[k], str):
            out[k] = raw[k]
    return out


def hint_enabled(cfg: dict[str, Any]) -> bool:
    """#图 开搜前那条提示是否发送。"""
    t = cfg.get("templates") or {}
    v = t.get("setu_hint_enabled", DEFAULT_SETU_HINT_ENABLED)
    return bool(v)


def tags_limit(cfg: dict[str, Any]) -> int:
    """{Tags} 最多显示几个标签，0 表示不截断。"""
    t = cfg.get("templates") or {}
    try:
        n = int(t.get("tags_limit", DEFAULT_TAGS_LIMIT))
    except (TypeError, ValueError):
        return DEFAULT_TAGS_LIMIT
    return max(0, min(MAX_TAGS_LIMIT, n))


def fmt_tags(tags: Any, limit: int) -> str:
    """把标签列表拼成一行。超过 limit 个就写成「a, b等7个标签」。"""
    if isinstance(tags, str):
        items = [s.strip() for s in tags.split(",") if s.strip()]
    else:
        items = [str(t).strip() for t in (tags or []) if str(t).strip()]
    if not items:
        return ""
    if limit <= 0 or len(items) <= limit:
        return ", ".join(items)
    return ", ".join(items[:limit]) + f"等{len(items)}个标签"


def render(template: str, values: dict[str, Any]) -> str:
    """把 {占位符} 换成值。

    没给值的占位符原样留着——发出来能看见，比悄悄变成空更好查。
    """
    tpl = template or ""

    def sub(m: re.Match) -> str:
        name = m.group(1)
        if name not in values:
            return m.group(0)
        v = values[name]
        if v is None:
            return ""
        if isinstance(v, bool):
            return "1" if v else ""
        return str(v)

    return _VAR_RE.sub(sub, tpl).strip()


_TAG_RE = re.compile(r"\{([A-Za-z][A-Za-z0-9]*)\}")


def linter(template: str) -> list[str]:
    """挑出模板里不认识的占位符，给 WebUI 提示用。"""
    known = {p.strip("{}") for p, _ in PLACEHOLDERS}
    bad: list[str] = []
    for m in _TAG_RE.finditer(template or ""):
        if m.group(1) not in known and m.group(1) not in bad:
            bad.append(m.group(1))
    return bad


def row_values(row: Any) -> dict[str, Any]:
    """把 pending 一行转成占位符取值。行可以是 sqlite3.Row 或 dict。"""
    def g(key: str, dft: Any = "") -> Any:
        try:
            v = row[key]
        except (IndexError, KeyError):
            return dft
        return dft if v is None else v

    return {
        "PixivId": g("pid"),
        "IllustTitle": (str(g("title")).strip() or "（无标题）"),
        "UserId": g("user_id"),
        "UserName": (str(g("user_name")).strip() or "未知画师"),
        "BookmarkCount": g("bookmark_count", 0),
        "LikeCount": g("like_count", 0),
        "ViewCount": g("view_count", 0),
        "PageCount": g("page_count", 1),
        "Tag": g("code"),
        "R18": "R18" if g("is_r18", 0) else "",
        "AI": "AI" if g("is_ai", 0) else "",
    }