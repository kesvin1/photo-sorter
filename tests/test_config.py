# -*- coding: utf-8 -*-
r"""配置层单测：默认值 / 原子读写 / 校验 / 按图库独立类目 / 损坏恢复。"""
from __future__ import annotations

import json
import shutil
import sys
import tempfile
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

import config as config_mod  # noqa: E402
import library  # noqa: E402


class ConfigTests(unittest.TestCase):
    def setUp(self):
        self.tmp = Path(tempfile.mkdtemp(prefix="photo-sorter-config-"))
        self.path = self.tmp / "config.json"
        self.lib_a = self.tmp / "a"
        self.lib_b = self.tmp / "b"
        self.lib_a.mkdir()
        self.lib_b.mkdir()

    def tearDown(self):
        shutil.rmtree(self.tmp, ignore_errors=True)

    def test_defaults(self):
        cfg = config_mod.Config.load(self.path)
        self.assertEqual(cfg.retention_days, 14)
        self.assertEqual(cfg.page_size, 60)
        self.assertEqual(cfg.data["categories"], [], "0 个预设分类，也没有空槽位")
        self.assertEqual(cfg.data["trash_dir_name"], library.DEFAULT_TRASH_DIR)
        self.assertEqual(cfg.data["version"], 2)

    def test_legacy_nine_slot_config_is_upgraded_and_persisted(self):
        legacy = [{"name": "类%d" % i, "folder": "类%d" % i, "enabled": True}
                  for i in range(1, 10)]
        self.path.write_text(json.dumps({"categories": legacy}, ensure_ascii=False),
                             encoding="utf-8")
        cfg = config_mod.Config.load(self.path)
        self.assertEqual(len(cfg.data["categories"]), 9)
        self.assertEqual([c["hotkey"] for c in cfg.data["categories"]],
                         ["1", "2", "3", "4", "5", "6", "7", "8", "9"])
        self.assertTrue(all(c.get("id") for c in cfg.data["categories"]))
        on_disk = json.loads(self.path.read_text(encoding="utf-8"))
        self.assertEqual(on_disk["version"], 2, "迁移后要落盘")
        self.assertTrue(on_disk["categories"][0]["id"])

    def test_legacy_preset_config_is_reset_to_empty_once(self):
        legacy = [{"hotkey": h, "name": n, "folder": n, "enabled": True}
                  for h, n in zip(("1", "2", "3", "4", "5", "6", "7", "8", "9"),
                                  library.LEGACY_DEFAULT_CATEGORY_NAMES)]
        legacy.append({"hotkey": "0", "name": "", "folder": "", "enabled": False})
        self.path.write_text(json.dumps({"categories": legacy}, ensure_ascii=False),
                             encoding="utf-8")
        cfg = config_mod.Config.load(self.path)
        self.assertEqual(cfg.data["categories"], [],
                         "旧版默认预设必须清空")
        on_disk = json.loads(self.path.read_text(encoding="utf-8"))
        self.assertEqual(on_disk["categories"], [])
        self.assertEqual(on_disk["version"], 2)

    def test_customized_categories_are_not_treated_as_legacy_presets(self):
        custom = [{"name": library.LEGACY_DEFAULT_CATEGORY_NAMES[0]},
                  {"name": "家人"},
                  {"name": library.LEGACY_DEFAULT_CATEGORY_NAMES[2]}]
        self.path.write_text(json.dumps({"categories": custom}, ensure_ascii=False),
                             encoding="utf-8")
        cfg = config_mod.Config.load(self.path)
        self.assertEqual([c["name"] for c in cfg.data["categories"]],
                         ["人物", "家人", "美食"],
                         "只要不是整套 9 个预设，就整份保留，绝不误删用户自建分类")

    def test_user_added_zero_slot_does_not_keep_preset_1_to_9(self):
        preset = [{"hotkey": h, "name": n, "folder": n, "enabled": True}
                  for h, n in zip(("1", "2", "3", "4", "5", "6", "7", "8", "9"),
                                  library.LEGACY_DEFAULT_CATEGORY_NAMES)]
        preset.append({"hotkey": "0", "name": "库10", "folder": "库10", "enabled": True})
        self.path.write_text(json.dumps({"categories": preset}, ensure_ascii=False),
                             encoding="utf-8")
        cfg = config_mod.Config.load(self.path)
        self.assertEqual([c["name"] for c in cfg.data["categories"]], ["库10"],
                         "只加了 0 号槽，原样没动过的 1~9 预设也要清空")

    def test_version_two_config_never_drops_presets(self):
        preset = [{"hotkey": h, "name": n, "folder": n, "enabled": True}
                  for h, n in zip(("1", "2", "3", "4", "5", "6", "7", "8", "9"),
                                  library.LEGACY_DEFAULT_CATEGORY_NAMES)]
        self.path.write_text(json.dumps({"version": 2, "categories": preset},
                                        ensure_ascii=False), encoding="utf-8")
        cfg = config_mod.Config.load(self.path)
        self.assertEqual(len(cfg.data["categories"]), 9, "新版配置绝不再清用户分类")

    def test_reserved_favorites_category_is_repaired_not_corrupt(self):
        raw = {"categories": [{"name": "收藏夹", "folder": "收藏夹"},
                              {"name": "家人", "folder": "家人"}]}
        self.path.write_text(json.dumps(raw, ensure_ascii=False), encoding="utf-8")
        cfg = config_mod.Config.load(self.path)
        self.assertEqual(cfg.warning, "", "保留名冲突不能当成配置损坏")
        self.assertFalse(list(self.tmp.glob("config.corrupt-*.json")))
        self.assertTrue(cfg.data["categories"][0]["name"].startswith("收藏夹-旧"))
        self.assertNotEqual(cfg.data["categories"][0]["folder"].casefold(),
                            library.FAVORITES_DIR.casefold())
        self.assertEqual(cfg.data["categories"][1]["name"], "家人",
                         "其它分类一个都不能丢")
        on_disk = json.loads(self.path.read_text(encoding="utf-8"))
        self.assertTrue(on_disk["categories"][0]["name"].startswith("收藏夹-旧"))

    def test_reserved_favorites_trash_dir_is_repaired(self):
        raw = {"trash_dir_name": "收藏夹", "categories": [{"name": "家人"}]}
        self.path.write_text(json.dumps(raw, ensure_ascii=False), encoding="utf-8")
        cfg = config_mod.Config.load(self.path)
        self.assertEqual(cfg.warning, "")
        self.assertEqual(cfg.trash_dir_name, library.DEFAULT_TRASH_DIR)
        self.assertEqual(cfg.data["categories"][0]["name"], "家人")

    def test_per_library_reserved_favorites_is_repaired(self):
        key = config_mod.library_key(self.lib_a)
        raw = {"library_categories": {key: [{"name": "收藏夹", "folder": "收藏夹"}]}}
        self.path.write_text(json.dumps(raw, ensure_ascii=False), encoding="utf-8")
        cfg = config_mod.Config.load(self.path)
        self.assertEqual(cfg.warning, "")
        self.assertTrue(cfg.categories_for(self.lib_a)[0]["name"].startswith("收藏夹-旧"))

    def test_reserved_favorites_name_with_custom_folder_keeps_folder(self):
        raw = {"categories": [{"name": "收藏夹", "folder": "custom"},
                              {"name": "家人", "folder": "家人"}]}
        self.path.write_text(json.dumps(raw, ensure_ascii=False), encoding="utf-8")
        cfg = config_mod.Config.load(self.path)
        self.assertTrue(cfg.data["categories"][0]["name"].startswith("收藏夹-旧"))
        self.assertEqual(cfg.data["categories"][0]["folder"], "custom")

    def test_per_library_legacy_presets_are_reset_too(self):
        legacy = [{"name": n, "folder": n, "enabled": True}
                  for n in library.LEGACY_DEFAULT_CATEGORY_NAMES]
        key = config_mod.library_key(self.lib_a)
        self.path.write_text(json.dumps({
            "categories": legacy,
            "library_categories": {key: legacy},
        }, ensure_ascii=False), encoding="utf-8")
        cfg = config_mod.Config.load(self.path)
        self.assertEqual(cfg.categories_for(self.lib_a), [])

    def test_save_load_roundtrip(self):
        cfg = config_mod.Config.load(self.path)
        cfg.update_settings(retention_days=30, page_size=120)
        cfg.set_last_library(self.lib_a)
        self.assertTrue(self.path.exists())
        self.assertFalse(self.path.with_name("config.json.tmp").exists())
        again = config_mod.Config.load(self.path)
        self.assertEqual(again.retention_days, 30)
        self.assertEqual(again.page_size, 120)
        self.assertEqual(again.data["last_library"], str(self.lib_a.resolve()))

    def test_invalid_values_rejected(self):
        cfg = config_mod.Config.load(self.path)
        for kwargs in ({"retention_days": -1}, {"retention_days": 9999},
                       {"page_size": 5}, {"page_size": 999}, {"thumb_width": 10}):
            with self.assertRaises(config_mod.ConfigError, msg=str(kwargs)):
                cfg.update_settings(**kwargs)

    def test_new_library_does_not_inherit_categories_implicitly(self):
        cfg = config_mod.Config.load(self.path)
        custom = [
            {"name": "旅行", "folder": "旅行"},
            {"name": "家人", "folder": "家人"},
        ]
        cfg.set_categories(self.lib_a, library.normalize_categories(custom))
        self.assertEqual(cfg.categories_for(self.lib_b), [],
                         "未配置过的新图库默认空分类，不隐式继承上一个图库")
        self.assertEqual(cfg.categories_for(None), [],
                         "没有当前图库时不暴露其它图库的分类")
        self.assertEqual(cfg.categories_for(self.lib_a)[0]["name"], "旅行")

    def test_explicit_import_last_categories(self):
        cfg = config_mod.Config.load(self.path)
        custom = [{"name": "旅行", "folder": "旅行"},
                  {"name": "家人", "folder": "家人"}]
        cfg.set_categories(self.lib_a, library.normalize_categories(custom))
        imported = cfg.import_last_categories(self.lib_b)
        self.assertEqual([c["name"] for c in imported], ["旅行", "家人"])
        self.assertEqual([c["name"] for c in cfg.categories_for(self.lib_b)],
                         ["旅行", "家人"])
        # 新图库里保存空分类不会擦掉「上一次分类配置」来源
        cfg.set_categories(self.lib_b, [])
        self.assertEqual(cfg.categories_for(self.lib_b), [])
        self.assertEqual([c["name"] for c in cfg.last_categories()], ["旅行", "家人"])
        cfg.import_last_categories(self.lib_b)
        self.assertEqual([c["name"] for c in cfg.categories_for(self.lib_b)],
                         ["旅行", "家人"])

    def test_per_library_categories_do_not_leak(self):
        cfg = config_mod.Config.load(self.path)
        cfg.set_categories(self.lib_a, library.normalize_categories([{"name": "甲"}]))
        cfg.set_categories(self.lib_b, library.normalize_categories([{"name": "乙"}]))
        self.assertEqual(cfg.categories_for(self.lib_a)[0]["name"], "甲")
        self.assertEqual(cfg.categories_for(self.lib_b)[0]["name"], "乙")
        # 全局「上一次配置」跟随最后一次保存
        self.assertEqual(cfg.data["categories"][0]["name"], "乙")

    def test_version_two_missing_ids_are_persisted(self):
        raw = {"version": 2, "categories": [{"name": "甲", "hotkey": "1"}]}
        self.path.write_text(json.dumps(raw, ensure_ascii=False), encoding="utf-8")
        cfg = config_mod.Config.load(self.path)
        first_id = cfg.data["categories"][0]["id"]
        self.assertTrue(first_id)
        on_disk = json.loads(self.path.read_text(encoding="utf-8"))
        self.assertEqual(on_disk["categories"][0]["id"], first_id,
                         "补出来的稳定 id 必须落盘")
        again = config_mod.Config.load(self.path)
        self.assertEqual(again.data["categories"][0]["id"], first_id)

    def test_corrupt_config_backed_up_and_defaults(self):
        self.path.write_text("{ this is not json", encoding="utf-8")
        cfg = config_mod.Config.load(self.path)
        self.assertEqual(cfg.retention_days, 14)
        self.assertIn("损坏", cfg.warning)
        backups = list(self.tmp.glob("config.corrupt-*.json"))
        self.assertEqual(len(backups), 1)
        self.assertFalse(self.path.exists())

    def test_wrong_types_fall_back_to_backup(self):
        self.path.write_text(json.dumps({"retention_days": "abc"}), encoding="utf-8")
        cfg = config_mod.Config.load(self.path)
        self.assertEqual(cfg.retention_days, 14)
        self.assertTrue(cfg.warning)

    def test_dict_style_categories_accepted(self):
        raw = {"1": {"name": "甲"}, "3": {"name": "丙"}}
        cfg = config_mod.Config(self.path, {"categories": raw})
        cats = cfg.data["categories"]
        self.assertEqual([(c["hotkey"], c["name"]) for c in cats], [("1", "甲"), ("3", "丙")])

    def test_unlimited_categories_and_custom_hotkeys_roundtrip(self):
        def hk(i):
            if i < 9:
                return str(i + 1)
            if i == 9:
                return "0"
            return "QWERTYUIOPASGHJKLZXCVBNM"[i - 10]
        cats = library.normalize_categories(
            [{"name": "类%d" % i, "hotkey": hk(i)} for i in range(14)])
        cfg = config_mod.Config.load(self.path)
        cfg.set_categories(self.lib_a, cats)
        again = config_mod.Config.load(self.path)
        self.assertEqual(len(again.categories_for(self.lib_a)), 14)
        self.assertEqual(again.categories_for(self.lib_a)[10]["hotkey"], "Q")
        self.assertTrue(all(c["id"] for c in again.categories_for(self.lib_a)))

    def test_reserved_unclassified_name_is_repaired(self):
        raw = {"categories": [{"name": "未分类", "folder": "未分类"},
                              {"name": "家人", "folder": "家人"}]}
        self.path.write_text(json.dumps(raw, ensure_ascii=False), encoding="utf-8")
        cfg = config_mod.Config.load(self.path)
        self.assertTrue(cfg.data["categories"][0]["name"].startswith("未分类-旧"))
        self.assertEqual(cfg.data["categories"][1]["name"], "家人")

    def test_library_entries_pruned(self):
        cfg = config_mod.Config.load(self.path)
        for i in range(config_mod.MAX_LIBRARY_ENTRIES + 3):
            cfg.set_categories(self.tmp / ("l%d" % i), library.normalize_categories([{"name": "x"}]),
                               persist=False)
        cfg.save()
        self.assertLessEqual(len(cfg.data["library_categories"]), config_mod.MAX_LIBRARY_ENTRIES)

    def test_trash_dir_name_validated(self):
        with self.assertRaises(library.InvalidNameError):
            config_mod.Config(self.path, {"trash_dir_name": "a/b"})

    def test_settings_snapshot(self):
        cfg = config_mod.Config.load(self.path)
        snap = cfg.settings()
        self.assertEqual(set(snap), {"retention_days", "page_size", "thumb_width", "trash_dir_name"})

    def test_invalid_path_category_is_backed_up_not_crashing(self):
        self.path.write_text(json.dumps({
            "categories": [{"name": "坏路径", "folder": "../escape"}],
        }, ensure_ascii=False), encoding="utf-8")
        cfg = config_mod.Config.load(self.path)
        self.assertEqual(cfg.data["categories"], [])
        self.assertIn("损坏", cfg.warning)
        self.assertEqual(len(list(self.tmp.glob("config.corrupt-*.json"))), 1)
        self.assertFalse(self.path.exists())

    def test_invalid_path_in_library_categories_is_backed_up(self):
        key = config_mod.library_key(self.lib_a)
        self.path.write_text(json.dumps({
            "library_categories": {key: [{"name": "坏", "folder": "C:/abs"}]},
        }, ensure_ascii=False), encoding="utf-8")
        cfg = config_mod.Config.load(self.path)
        self.assertEqual(cfg.categories_for(self.lib_a), [])
        self.assertTrue(cfg.warning)
        self.assertEqual(len(list(self.tmp.glob("config.corrupt-*.json"))), 1)

    def test_update_settings_validates_all_before_mutating(self):
        cfg = config_mod.Config.load(self.path)
        cfg.update_settings(retention_days=30, page_size=120)
        snapshot = self.path.read_text(encoding="utf-8")
        with self.assertRaises(config_mod.ConfigError):
            cfg.update_settings(retention_days=45, page_size=5)
        self.assertEqual(cfg.retention_days, 30, "后一个字段非法时前一个字段不能留在内存")
        self.assertEqual(cfg.page_size, 120)
        self.assertEqual(self.path.read_text(encoding="utf-8"), snapshot,
                         "校验失败时不能落盘半套设置")
        with self.assertRaises(config_mod.ConfigError):
            cfg.update_settings(page_size=90, thumb_width=10)
        self.assertEqual(cfg.page_size, 120)
        self.assertEqual(cfg.thumb_width, 320)


if __name__ == "__main__":
    unittest.main(verbosity=2)
