# -*- coding: utf-8 -*-
"""piext_booru.tagdict 单元测试（含小样本全功能 + 28.3 万真实双词库临时建库实测）。

用法：
  .venv\\Scripts\\python.exe tests\\test_booru_tagdict.py
  .venv\\Scripts\\python.exe -m unittest tests/test_booru_tagdict.py -v
"""
from __future__ import annotations

import os
import sys
import tempfile
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from piext_booru.tagdict import (  # noqa: E402
    default_tag_db_path,
    ensure_tag_db,
    lookup_zh_names,
    rebuild_tag_db,
    suggest_tags,
    tag_db_stats,
    translate_query,
)


def _write_sample_csvs(tmp_dir: Path) -> dict[str, Path]:
    dan_csv = tmp_dir / "danbooru_tags.csv"
    yan_csv = tmp_dir / "yande_tags.csv"

    dan_csv.write_text(
        "English_name,type_id,trend,aliases,Chinese_name,class1,class2,remark\n"
        '1girl,0,6421189,"1girls,sole_female",1个女孩|少女,人物,对象,\n'
        'long_hair,0,4677240,"/lh,longhair",长发|齐腰,人物,发型,\n'
        'smile,0,3103697,"smiling,微笑别名",微笑,人物,表情,\n'
        'blush,0,3145333,"blushing,flush",脸红,人物,表情,\n'
        'miku_popular,4,500000,"miku_alias",初音,角色,V家,\n'
        'miku_rare,4,100,"miku_alias",初音,角色,冷门,\n'
        'miku_zh_win,4,200,"other_alias",专属别名,角色,高优先级,\n'
        'miku_alias_lose,4,999999,"专属别名",其他,角色,低优先级,\n'
        'highres,5,5763262,"hires",高分辨率,画面,画质,\n',
        encoding="utf-8-sig",
    )

    yan_csv.write_text(
        "id,name,type,type_id,count,ambiguous,aliases1,aliases2,aliases3,aliases4,aliases5\n"
        "17,fate/stay_night,copyright,3,10158,FALSE,命运/stay night,命运之夜,,,\n"
        "100,yande_hot,general,0,8000,FALSE,重名测试,热词,,,\n"
        "101,yande_cold,general,0,50,FALSE,重名测试,冷词,,,\n"
        "102,yande_only_tag,character,4,1200,FALSE,仅Y站角色,,,,\n"
        "103,long_hair_yande,general,0,9000,FALSE,长发,,,,\n",
        encoding="gb18030",
    )
    return {"danbooru": dan_csv, "yandere": yan_csv}


class TestBooruTagDictUnit(unittest.TestCase):
    def test_default_path_and_missing_db_graceful(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            p = default_tag_db_path(td)
            self.assertEqual(p, Path(td) / "booru_tags.db")
            self.assertEqual(lookup_zh_names(["1girl", "long_hair"], db_path=p), {})
            self.assertEqual(suggest_tags("long", db_path=p), [])
            tokens, changed = translate_query("长发 -脸红 rating:g", db_path=p)
            self.assertEqual(tokens, ["长发", "-脸红", "rating:g"])
            self.assertFalse(changed)
            st = tag_db_stats(db_path=p)
            self.assertFalse(st["exists"])
            self.assertTrue(st["stale"])

    def test_build_translate_priority_scope_and_protections(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            tmp = Path(td)
            csvs = _write_sample_csvs(tmp)
            db_path = tmp / "test_tags.db"

            info = rebuild_tag_db(db_path=db_path, csv_paths=csvs)
            self.assertEqual(info["danbooru_entries"], 9)
            self.assertEqual(info["yandere_entries"], 5)

            # 1) Chinese_name (priority=3) 反查 + 负向词保护 + 元标签保护 + 未命中保留
            tokens, changed = translate_query(
                "齐腰 -脸红 rating:g score:>50 order:score pixiv:12345 unknown_raw",
                site="danbooru",
                db_path=db_path,
            )
            self.assertTrue(changed)
            self.assertEqual(
                tokens,
                ["long_hair", "-blush", "rating:g", "score:>50", "order:score", "pixiv:12345", "unknown_raw"],
            )

            # 2) priority=3 (Chinese_name) 严格优先于 priority=2 (aliases)，即便后者热度更高
            t_pri, c_pri = translate_query("专属别名", site="danbooru", db_path=db_path)
            self.assertTrue(c_pri)
            self.assertEqual(t_pri, ["miku_zh_win"])

            # 3) 同 priority 按 count DESC 消歧（Danbooru 与 Yande.re）
            t_dan, _ = translate_query("初音 miku_alias", site="danbooru", db_path=db_path)
            self.assertEqual(t_dan, ["miku_popular", "miku_popular"])

            t_yan, _ = translate_query("重名测试 命运之夜", site="yandere", db_path=db_path)
            self.assertEqual(t_yan, ["yande_hot", "fate/stay_night"])

            # 4) 站点作用域：danbooru 主查 danbooru 回退 yandere；yandere/konachan 主查 yandere 回退 danbooru
            t_dan_scope, _ = translate_query("长发 仅Y站角色", site="gelbooru", db_path=db_path)
            self.assertEqual(t_dan_scope, ["long_hair", "yande_only_tag"])

            t_yan_scope, _ = translate_query("长发 微笑", site="konachan", db_path=db_path)
            self.assertEqual(t_yan_scope, ["long_hair_yande", "smile"])

            # 5) sugar_map 大小写不敏感覆写噪点词（优先于词库）
            t_sugar, c_sugar = translate_query(
                "MIKU -长发",
                site="danbooru",
                sugar_map={"miku": "hatsune_miku", "长发": "very_long_hair"},
                db_path=db_path,
            )
            self.assertTrue(c_sugar)
            self.assertEqual(t_sugar, ["hatsune_miku", "-very_long_hair"])

    def test_suggest_lookup_and_rebuild_on_csv_change(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            tmp = Path(td)
            csvs = _write_sample_csvs(tmp)
            db_path = tmp / "test_tags.db"
            ensure_tag_db(db_path=db_path, csv_paths=csvs)

            # 前缀建议按热度排序
            sugs = suggest_tags("miku_", site="danbooru", limit=5, db_path=db_path)
            self.assertGreaterEqual(len(sugs), 3)
            self.assertEqual(sugs[0]["name"], "miku_alias_lose")
            self.assertEqual(sugs[1]["name"], "miku_popular")

            # 中文子串建议
            zh_sugs = suggest_tags("命运", site="yandere", limit=5, db_path=db_path)
            self.assertTrue(any(s["name"] == "fate/stay_night" for s in zh_sugs))

            # 批量英译中 lookup_zh_names（主库 + 回退库）
            zh_map = lookup_zh_names(["1girl", "yande_only_tag", "nonexistent"], site="danbooru", db_path=db_path)
            self.assertIn("1girl", zh_map)
            self.assertIn("1个女孩", zh_map["1girl"]["zh_name"])
            self.assertEqual(zh_map["1girl"]["category"], "general")
            self.assertIn("yande_only_tag", zh_map)
            self.assertEqual(zh_map["yande_only_tag"]["category"], "character")
            self.assertNotIn("nonexistent", zh_map)

            # CSV 变化自动检测重建
            st_before = tag_db_stats(db_path=db_path, csv_paths=csvs)
            self.assertTrue(st_before["exists"])
            self.assertFalse(st_before["stale"])

            with open(csvs["danbooru"], "a", encoding="utf-8") as fp:
                fp.write('brand_new_tag,0,9999,"new_alias",全新词条,其他,,\n')
            # 确保 mtime/size 变化可见
            os.utime(csvs["danbooru"], None)

            st_dirty = tag_db_stats(db_path=db_path, csv_paths=csvs)
            self.assertTrue(st_dirty["stale"])

            ensure_tag_db(db_path=db_path, csv_paths=csvs)
            st_after = tag_db_stats(db_path=db_path, csv_paths=csvs)
            self.assertFalse(st_after["stale"])
            tokens, changed = translate_query("全新词条", site="danbooru", db_path=db_path)
            self.assertTrue(changed)
            self.assertEqual(tokens, ["brand_new_tag"])


class TestRealDualCsvBuild(unittest.TestCase):
    def test_real_283k_csv_build_and_lookup(self) -> None:
        dan_real = ROOT / "data" / "danbooru_tags.csv"
        yan_real = ROOT / "data" / "yande_tags.csv"
        if not (dan_real.is_file() and yan_real.is_file()):
            self.skipTest("real CSV files not present in workspace data/")

        with tempfile.TemporaryDirectory() as td:
            db_path = Path(td) / "real_booru_tags.db"
            ensure_tag_db(db_path=db_path, csv_paths={"danbooru": dan_real, "yandere": yan_real})
            stats = tag_db_stats(db_path=db_path, csv_paths={"danbooru": dan_real, "yandere": yan_real})

            self.assertTrue(stats["exists"])
            self.assertFalse(stats["stale"])
            self.assertGreater(stats["entries"], 250000)
            self.assertGreater(stats["aliases"], 200000)

            # 中文搜（Danbooru 主库）
            tokens, changed = translate_query("长发 微笑 -脸红 rating:g", site="danbooru", db_path=db_path)
            self.assertTrue(changed)
            self.assertEqual(tokens, ["long_hair", "smile", "-blush", "rating:g"])

            # 中文搜（Yande.re 主库）
            y_tokens, y_changed = translate_query("命运之夜", site="yandere", db_path=db_path)
            self.assertTrue(y_changed)
            self.assertEqual(y_tokens, ["fate/stay_night"])

            # 英译中
            zh = lookup_zh_names(["1girl", "long_hair", "highres"], site="danbooru", db_path=db_path)
            self.assertIn("1girl", zh)
            self.assertIn("long_hair", zh)
            self.assertIn("highres", zh)
            self.assertEqual(zh["highres"]["category"], "meta")
            self.assertTrue(bool(zh["long_hair"]["zh_name"]))

            # 快速前缀建议
            sugs = suggest_tags("long_h", site="danbooru", limit=5, db_path=db_path)
            self.assertTrue(any(s["name"] == "long_hair" for s in sugs))


if __name__ == "__main__":
    unittest.main(verbosity=2)
