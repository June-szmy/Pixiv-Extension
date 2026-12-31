# P1/P2：setu 覆盖表三态化 + 旧表迁移 + 目标管理双表端点的测试
# 用法：.venv\Scripts\python.exe tests\test_setu_tri_state.py
from __future__ import annotations

import asyncio
import json
import sys
import tempfile
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))

import piext_commands as cmd  # noqa: E402
import piext_web as webmod  # noqa: E402

FAILS = []


def check(name: str, cond: bool, extra: str = "") -> None:
    print(("ok   " if cond else "FAIL ") + name + (f"  [{extra}]" if extra else ""))
    if not cond:
        FAILS.append(name)


# ---------------------------------------------------------------- setu_cfg 三态
def test_setu_cfg_tri_state() -> None:
    cfg = {"setu": {
        "allow_r18": True, "allow_ai": False, "r18_blur": True,
        "split_text_image": True,
        "overrides": {
            "123": {"allow_r18": False, "r18_send_image": False},
            "private": {"r18_blur": True},
            "456": {"split_text_image": False},   # 只动一键，其余继承
        },
    }}
    # 目标 × 覆盖 × 内容 的解析矩阵
    g123 = cmd.setu_cfg(cfg, "group", 123)
    check("群 123：R18 强制关", g123["allow_r18"] is False)
    check("群 123：AI 键缺席 = 继承全局关", g123["allow_ai"] is False)
    check("群 123：r18_send_image 强制关", g123["r18_send_image"] is False)
    check("群 123：模糊键缺席 = 继承全局开", g123["r18_blur"] is True)

    g456 = cmd.setu_cfg(cfg, "group", 456)
    check("群 456：R18 继承全局开", g456["allow_r18"] is True)
    check("群 456：图文分行强制关", g456["split_text_image"] is False)

    g789 = cmd.setu_cfg(cfg, "group", 789)
    check("不在表里的群：全继承", g789["allow_r18"] is True and g789["allow_ai"] is False)

    u777 = cmd.setu_cfg(cfg, "user", 777)
    check("私聊走 private 键：模糊强制开", u777["r18_blur"] is True)
    check("私聊：R18 继承全局开", u777["allow_r18"] is True)

    # 私聊缺省不糊的老规矩保留：全局没写 r18_blur 时
    cfg2 = {"setu": {}}
    check("全局没写模糊：群默认糊", cmd.setu_cfg(cfg2, "group", 1)["r18_blur"] is True)
    check("全局没写模糊：私聊默认不糊", cmd.setu_cfg(cfg2, "user", 1)["r18_blur"] is False)

    # 显式 false 与键缺席分开：显式写 r18_blur=False 的全局，私聊也糊
    cfg3 = {"setu": {"r18_blur": False}}
    check("全局显式关模糊：私聊也关",
          cmd.setu_cfg(cfg3, "user", 1)["r18_blur"] is False)

    # r18_send_image 不在 SETU_DEFAULTS：没覆盖时不在输出里，消费方回落 sender 段
    check("r18_send_image 没覆盖时不出现（回落 sender 段）",
          "r18_send_image" not in cmd.setu_cfg(cfg, "group", 789))


# ---------------------------------------------------------------- 旧表迁移
def run_migrate(cfg: dict, path: Path) -> dict:
    path.write_text(json.dumps(cfg, ensure_ascii=False, indent=4), encoding="utf-8")
    webmod.CONFIG_PATH = path
    webmod._migrate_setu_overrides_sync()
    return json.loads(path.read_text(encoding="utf-8"))


def test_migrate() -> None:
    with tempfile.TemporaryDirectory(ignore_cleanup_errors=True) as td:
        p = Path(td) / "config.json"

        # 1. scope=global：休眠 allow_* 转继承，r18_blur 显式值保留，scope 删除，版本号写入
        cfg = {"setu": {"scope": "global", "allow_r18": True,
                        "overrides": {
                            "111": {"allow_r18": False, "allow_ai": True,
                                    "r18_blur": False},
                            "222": {"allow_r18": True},        # 只休眠键 → 整行消失
                            "private": {"allow_ai": False, "r18_blur": True},
                        }}}
        out = run_migrate(cfg, p)
        st = out["setu"]
        check("scope 键已删", "scope" not in st)
        check("版本号写入", st.get("schema_version") == webmod.SETU_SCHEMA_VERSION)
        check("休眠行 allow_* 转继承（键删）",
              "allow_r18" not in st["overrides"]["111"]
              and "allow_ai" not in st["overrides"]["111"])
        check("r18_blur 显式值保留",
              st["overrides"]["111"]["r18_blur"] is False)
        check("只含休眠键的行整个消失", "222" not in st["overrides"],
              str(sorted(st["overrides"])))
        check("private 行同样处理",
              "allow_ai" not in st["overrides"]["private"]
              and st["overrides"]["private"]["r18_blur"] is True)
        # 行为不变断言：迁移后按三态读，R18 全局开、模糊保持显式关
        sc = cmd.setu_cfg(out, "group", 111)
        check("迁移后 111 群 R18 继承全局开", sc["allow_r18"] is True)
        check("迁移后 111 群模糊仍强制关", sc["r18_blur"] is False)

        # 2. 幂等：再跑一遍一个字节都不多动
        once = p.read_text(encoding="utf-8")
        webmod._migrate_setu_overrides_sync()
        check("迁移幂等（重跑不改动）", p.read_text(encoding="utf-8") == once)

        # 3. scope=custom：现网生效值原样保留
        cfg = {"setu": {"scope": "custom",
                        "overrides": {"333": {"allow_r18": False, "r18_blur": False}}}}
        out = run_migrate(cfg, p)
        check("custom 行原样保留",
              out["setu"]["overrides"]["333"] == {"allow_r18": False, "r18_blur": False})
        check("custom 也删 scope 写版本",
              "scope" not in out["setu"]
              and out["setu"]["schema_version"] == webmod.SETU_SCHEMA_VERSION)

        # 4. 没有 setu 段：空迁移也写版本号
        out = run_migrate({}, p)
        check("空配置也写版本号",
              out.get("setu", {}).get("schema_version") == webmod.SETU_SCHEMA_VERSION)

        # 5. 缺 scope 键按 global 算（休眠行也清）
        cfg = {"setu": {"overrides": {"444": {"allow_ai": True, "r18_blur": True}}}}
        out = run_migrate(cfg, p)
        check("缺 scope 键按 global 处理（休眠 allow_ai 清掉）",
              "allow_ai" not in out["setu"]["overrides"]["444"])
        check("缺 scope 时 r18_blur 保留",
              out["setu"]["overrides"]["444"]["r18_blur"] is True)

        # 6. 新用户后来设的强制值不会被重跑清掉（版本号已写，不再迁移）
        cfg = {"setu": {"schema_version": webmod.SETU_SCHEMA_VERSION,
                        "overrides": {"555": {"allow_r18": False}}}}
        out = run_migrate(cfg, p)
        check("有版本号就不动（新设的强制值保留）",
              out["setu"]["overrides"]["555"] == {"allow_r18": False})


# ---------------------------------------------------------------- 目标管理双表
class Req:
    def __init__(self, body):
        self._body = body

    async def json(self):
        return self._body


def test_target_overrides_api() -> None:
    with tempfile.TemporaryDirectory(ignore_cleanup_errors=True) as td:
        p = Path(td) / "config.json"
        p.write_text(json.dumps({
            "setu": {"schema_version": 2, "allow_r18": True},
            "sender": {"allow_r18": True},
        }), encoding="utf-8")
        webmod.CONFIG_PATH = p

        # 三态保存：只收强制值，全继承行消失
        body = {
            "setu_overrides": {
                "111": {"allow_r18": False, "r18_blur": False, "no_hit_action": "notice"},
                "private": {"allow_ai": True},
                "222": {},                      # 全继承 → 行消失
            },
            "sender_overrides": {
                "111": {"allow_r18": False, "r18_send_image": False},
            },
        }
        resp = asyncio.run(webmod.h_set_target_overrides(Req(body)))
        check("目标覆盖保存 200", resp.status == 200, f"status={resp.status}")
        cfg = json.loads(p.read_text(encoding="utf-8"))
        st, sd = cfg["setu"], cfg["sender"]
        check("点播表只留强制键",
              st["overrides"]["111"] == {"allow_r18": False, "r18_blur": False,
                                         "no_hit_action": "notice"})
        check("全继承行消失", "222" not in st["overrides"])
        check("推送表独立成表",
              sd["overrides"]["111"] == {"allow_r18": False, "r18_send_image": False})
        check("保存不动版本号", st.get("schema_version") == 2)
        check("保存不抹全局键", st.get("allow_r18") is True)

        # 非法键整单 400 且不写盘
        before = p.read_bytes()
        resp = asyncio.run(webmod.h_set_target_overrides(Req({
            "sender_overrides": {"abc": {"allow_r18": False}}})))
        check("非法目标键 400", resp.status == 400, f"status={resp.status}")
        check("非法请求不写盘", p.read_bytes() == before)

        # GET：双表 + 全局默认值
        resp = asyncio.run(webmod.h_get_target_overrides(Req({})))
        data = json.loads(resp.text)
        check("GET 回两张表", "setu_overrides" in data and "sender_overrides" in data)
        g = data["globals"]
        check("GET 带全局默认（推送侧）", g["sender"]["allow_r18"] is True)
        check("GET 私聊模糊特例（全局没写=关）", g["setu"]["r18_blur_private"] is False)

        # 点播侧消费闭环：setu_cfg 读到目标管理页写的值
        sc = cmd.setu_cfg(cfg, "group", 111)
        check("目标管理页写的点播值能被 setu_cfg 读到",
              sc["allow_r18"] is False and sc["r18_blur"] is False
              and sc["no_hit_action"] == "notice")

        # 推送侧消费闭环：sender_target_cfg 读到
        import piext_sender as snd  # noqa: E402
        s = snd.sender_cfg(cfg)
        check("目标管理页写的推送值能被 sender_target_cfg 读到",
              snd.sender_target_cfg(s, "group", 111)["r18_send_image"] is False)


# ---------------------------------------------------------------- 点播模糊三态 + image_retry 校验
def test_setu_blur_tri_state() -> None:
    with tempfile.TemporaryDirectory(ignore_cleanup_errors=True) as td:
        p = Path(td) / "config.json"
        p.write_text(json.dumps({"setu": {"allow_r18": True}}), encoding="utf-8")
        webmod.CONFIG_PATH = p

        # '' = 删键：回到「群里糊、私聊不糊」的缺省
        r = asyncio.run(webmod.h_set_setu(Req({"r18_blur": ""})))
        check("模糊选未设置 200", r.status == 200, f"status={r.status}")
        cfg = json.loads(p.read_text(encoding="utf-8"))
        check("未设置 = 键不存在（缺省魔法保留）",
              "r18_blur" not in cfg["setu"])
        check("缺省魔法生效：群糊、私聊不糊",
              cmd.setu_cfg(cfg, "group", 1)["r18_blur"] is True
              and cmd.setu_cfg(cfg, "user", 1)["r18_blur"] is False)

        r = asyncio.run(webmod.h_set_setu(Req({"r18_blur": False})))
        cfg = json.loads(p.read_text(encoding="utf-8"))
        check("显式关写入", cfg["setu"].get("r18_blur") is False)

        r = asyncio.run(webmod.h_set_setu(Req({"r18_blur": "乱写"})))
        check("非三态值 400", r.status == 400, f"status={r.status}")

        # 保存别的键不再把默认值显式灌进 config（老 setdefault 的坑）
        p.write_text(json.dumps({"setu": {"enabled": True}}), encoding="utf-8")
        r = asyncio.run(webmod.h_set_setu(Req({"sample_size": 30})))
        cfg = json.loads(p.read_text(encoding="utf-8"))
        check("保存别的键不显式写默认值",
              "r18_blur" not in cfg["setu"] and "allow_ai" not in cfg["setu"],
              str(sorted(cfg["setu"])))

        # GET 带显式标记
        resp = asyncio.run(webmod.h_get_setu(Req({})))
        data = json.loads(resp.text)
        check("GET 带 r18_blur_explicit", "r18_blur_explicit" in data)


def test_image_retry_api() -> None:
    with tempfile.TemporaryDirectory(ignore_cleanup_errors=True) as td:
        p = Path(td) / "config.json"
        p.write_text(json.dumps({"sender": {}}), encoding="utf-8")
        webmod.CONFIG_PATH = p

        r = asyncio.run(webmod.h_set_config(Req({"image_retry": "rotate"})))
        check("image_retry=rotate 保存 200", r.status == 200, f"status={r.status}")
        cfg = json.loads(p.read_text(encoding="utf-8"))
        check("rotate 写进 sender 段", cfg["sender"]["image_retry"] == "rotate")

        before = p.read_bytes()
        r = asyncio.run(webmod.h_set_config(Req({"image_retry": "bogus"})))
        check("非法值 400", r.status == 400, f"status={r.status}")
        check("非法值不写盘", p.read_bytes() == before)


def main() -> int:
    test_setu_cfg_tri_state()
    test_migrate()
    test_target_overrides_api()
    test_setu_blur_tri_state()
    test_image_retry_api()
    if FAILS:
        print(f"\n{len(FAILS)} 项失败")
        return 1
    print("\n全部通过")
    return 0


if __name__ == "__main__":
    sys.exit(main())
