# 冒烟：路由注册 + 页面内容 + 新配置键（不起服务、不写 config）
# 用法：.venv\Scripts\python.exe tmp\test_smoke_wiring.py
from __future__ import annotations

import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))

import piext_web as webmod  # noqa: E402

FAILS = []


def check(name: str, cond: bool, extra: str = "") -> None:
    print(("ok   " if cond else "FAIL ") + name + (f"  [{extra}]" if extra else ""))
    if not cond:
        FAILS.append(name)


def main() -> int:
    app = webmod.build_app()
    routes = {(r.method, getattr(r, "resource", None) and r.resource.canonical)
              for r in app.router.routes()}
    posts = {r.resource.canonical for r in app.router.routes()
             if r.method == "POST" and getattr(r, "resource", None)}
    gets = {r.resource.canonical for r in app.router.routes()
            if r.method == "GET" and getattr(r, "resource", None)}
    check("POST /api/limits 已注册", "/api/limits" in posts, str(sorted(posts))[:200])
    check("POST /api/config 还在", "/api/config" in posts)
    check("POST /api/rules 还在", "/api/rules" in posts)
    check("GET / 还在", "/" in gets)

    check("CONFIG_KEYS 有 exclude_ai_user",
          "exclude_ai_user" in webmod.CONFIG_KEYS)

    # P0：推送内容准入两键走 sender 段
    check("SENDER_KEYS 有 allow_r18 / allow_ai",
          {"allow_r18", "allow_ai"} <= webmod.SENDER_KEYS)
    check("SENDER_DEFAULTS 补了 allow_r18=True / allow_ai=False",
          webmod.SENDER_DEFAULTS.get("allow_r18") is True
          and webmod.SENDER_DEFAULTS.get("allow_ai") is False)

    html = (ROOT / "webui.html").read_text(encoding="utf-8")
    for frag in ('["limits", "触发与限速"]', '["sendcfg", "Pixiv 全局"]',
                 '["config", "推送设置"]', '["tags", "标签过滤"]',
                 '["tpl", "文案设置"]', '["targets", "目标管理"]',
                 'renderLimits', 'saveLimits', 'switchCfgTab',
                 'exclude_ai_user', 'function renderConfig(page)',
                 'sendcfg: () => renderConfig("sendcfg")',
                 'saveSetuTpl', 'setuTplHtml', 'sauceTplHtml', 'switchTplTab',
                 'data-tplpane',
                 # P0：推送内容准入开关（sender.allow_r18 / allow_ai）
                 '"allow_r18"', '"allow_ai"', '推送内容准入',
                 # P2：目标管理页（卡片式三态开关 + 双覆盖表保存）
                 'renderTargets', 'saveTargetOverrides', 'loadTargetOverrides',
                 'data-rowkey', 'trisel', '继承（',
                 'tcard', 'trigroup', '移除覆盖', 'R18内容',
                 # 2026-12-08 追加：image_retry 下拉 + 点播模糊三态 + 推送行补键
                 'image_retry', '发送失败重试', 'su_r18_blur',
                 # 后端无前端项补齐：发图/GIF体积/发送器启停/两轮间隔
                 'send_images', 'gif_send_max_mb', 'q_interval',
                 'toggleSenderEnabled'):
        check(f"页面里有 {frag}", frag in html)
    for gone in ("renderRulesPanel", "perm_private", "savePermsPrivate",
                 'config: renderConfig,', 'saucetpl: ',
                 '["saucetpl", "搜图模板"]', '["limits", "限制范围"]',
                 '["sendcfg", "推送发送"]', '["tpl", "推送文案"]',
                 'tplClearDirty',
                 # P2：旧页面/总闸已删
                 '["limits", "指令限制"]', '["perms", "推送目标"]',
                 'renderPerms', 'setu_scope', 'rule_scope',
                 'libAddOverride', '生效范围'):
        check(f"页面里已没有 {gone}", gone not in html)

    # /api/target_overrides 双表端点注册
    check("GET/POST /api/target_overrides 已注册",
          "/api/target_overrides" in gets and "/api/target_overrides" in posts)
    # P3：群列表转发端点
    check("GET /api/qq_groups 已注册", "/api/qq_groups" in gets)

    # 文案改写第一批（设计稿 §4 病例表）：旧文案逐条不再出现
    for gone in ("方便你", "候选池", "两套参数——推送只推精品", "别一次太多",
                 "正在找…」那种", "pathHome 下两层目录"):
        check(f"旧文案已删：{gone}", gone not in html)

    # §6：凑数说明不再是硬编码，模板键 + 开关齐备
    import piext_templates as tplmod  # noqa: E402
    check("模板键 setu_fallback_note 已定义",
          "setu_fallback_note" in tplmod.DEFAULT_TEMPLATES)
    check("setu_fallback_note 有 meta（文案设置页自动出现）",
          any(m["key"] == "setu_fallback_note" for m in tplmod.TEMPLATE_META))
    cmds = (ROOT / "piext_commands.py").read_text(encoding="utf-8")
    check("凑数说明改读模板", 'tpl.is_on(cfg, "setu_fallback_note")' in cmds)
    check("硬编码凑数文案已删", "没挑到高收藏的" not in cmds)

    # SauceNAO 模板补全（2026-12-08）：占位符表 + 框接线
    check("SAUCE_PLACEHOLDERS 已定义（≥10 条）",
          len(tplmod.SAUCE_PLACEHOLDERS) >= 10)
    check("sauce 模板框接了补全", "', 'sauce')" in html)
    check("sauce 框带菜单容器", '<div class="tplmenu" id="menu-${m.key}"></div>' in html)

    # 旧页面标题不该再出现
    check("NAV 不再叫「质量门槛」", '["config", "质量门槛"]' not in html)

    # 本地Pixiv 重命名 & 排版顺序（本地浏览在前、下载器在后）
    check("NAV 组改名「本地Pixiv」且本地浏览在下载器前",
          '["本地Pixiv", [["lib", "本地浏览"], ["download", "下载器"]]]' in html)
    check("PAGE_META.lib 改名「本地浏览」", 'lib:      ["本地浏览"' in html)
    check("旧导航「下载」/「已下载」已替换",
          '["下载", [["download", "下载器"], ["lib", "已下载"]]]' not in html)

    offline_js = (ROOT / "static" / "offline.js").read_text(encoding="utf-8")
    for frag in ("dl-artist-modal", "openArtistDownloadModal", "/download/userpeek", 'kind: "user"'):
        check(f"offline.js 有 {frag}", frag in offline_js)

    print()
    if FAILS:
        print(f"FAILED {len(FAILS)}: {FAILS}")
        return 1
    print("ALL OK")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())