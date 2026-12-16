# -*- coding: utf-8 -*-
r"""配置层单测：默认值 / 原子读写 / 校验 / 按图库保存类目 / 损坏恢复。

"""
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
                         "旧版默认预设必须清空（用户试用后要求去掉）")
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

    def test_new_library_does_not_inherit_previous_categories(self):
        cfg = config_mod.Config.load(self.path)
        custom = [
            {"name": "旅行", "folder": "旅行"},
            {"name": "家人", "folder": "家人"},
        ]
        cfg.set_categories(self.lib_a, library.normalize_categories(custom))
        self.assertEqual(cfg.categories_for(self.lib_b), [],
                         "没配过类目的新图库不能盲目沿用上一个图库的类目")
        self.assertEqual(cfg.categories_for(self.lib_a)[0]["name"], "旅行")
        self.assertEqual([c["name"] for c in cfg.categories_for(None)], ["旅行", "家人"],
                         "无图库时的全局上一次配置仍保留")
        # 显式配置过空分类列表的图库也返回空列表，不能掉回全局配置
        cfg.set_categories(self.lib_a, [])
        self.assertEqual(cfg.categories_for(self.lib_a), [])
        self.assertEqual(cfg.categories_for(self.lib_b), [])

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
        self.assertEqual(set(snap), {"retention_days", "page_size", "thumb_width",
                                     "trash_dir_name", "autostart", "background_startup"})
        self.assertFalse(snap["autostart"])
        self.assertFalse(snap["background_startup"])
        cfg.update_settings(autostart=True, background_startup=True)
        again = config_mod.Config.load(self.path)
        self.assertTrue(again.settings()["autostart"])
        self.assertTrue(again.settings()["background_startup"])

    def test_classify_breakpoint_per_library_persist_and_clear(self):
        cfg = config_mod.Config.load(self.path)
        self.assertEqual(cfg.get_breakpoint(self.lib_a), {})
        self.assertEqual(cfg.set_breakpoint(self.lib_a, "未分类/a.jpg"), {"rel": "未分类/a.jpg"})
        self.assertEqual(cfg.set_breakpoint(self.lib_b, "人物/b.jpg"), {"rel": "人物/b.jpg"})
        again = config_mod.Config.load(self.path)
        self.assertEqual(again.get_breakpoint(self.lib_a), {"rel": "未分类/a.jpg"})
        self.assertEqual(again.get_breakpoint(self.lib_b), {"rel": "人物/b.jpg"})
        with self.assertRaises(config_mod.ConfigError):
            cfg.set_breakpoint(self.lib_a, "../escape.jpg")
        with self.assertRaises(config_mod.ConfigError):
            cfg.set_breakpoint(self.lib_a, "a/../../b.jpg")
        self.assertEqual(cfg.clear_breakpoint(self.lib_a), {})
        self.assertEqual(config_mod.Config.load(self.path).get_breakpoint(self.lib_a), {})
        self.assertEqual(config_mod.Config.load(self.path).get_breakpoint(self.lib_b),
                         {"rel": "人物/b.jpg"})
        # 配置里损坏的断点项被安全丢弃
        self.path.write_text(json.dumps({
            "classify_breakpoints": {
                "C:/lib": {"rel": "../../evil.jpg"},
                "C:/ok": {"rel": "未分类/ok.jpg"},
            },
        }, ensure_ascii=False), encoding="utf-8")
        clean = config_mod.Config.load(self.path)
        self.assertEqual(clean.warning, "")
        self.assertEqual(clean.data["classify_breakpoints"],
                         {"C:/ok": {"rel": "未分类/ok.jpg"}})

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


    def test_action_targets_normalized_and_roundtrip(self):
        cfg = config_mod.Config.load(self.path)
        # Item 115：恢复并扩展为四个置顶动作目标（未分类/收藏夹/回收站/跳过）
        self.assertEqual(config_mod.ACTION_TARGETS,
                         (config_mod.ACTION_UNCLASSIFIED, config_mod.ACTION_FAVORITE,
                          config_mod.ACTION_TRASH, config_mod.ACTION_SKIP))
        self.assertEqual(config_mod.ACTION_DEFAULT_NAMES[config_mod.ACTION_SKIP], "跳过")
        self.assertEqual(config_mod.ACTION_DEFAULT_NAMES[config_mod.ACTION_UNCLASSIFIED], "移到未分类")
        cats = config_mod.normalize_categories([
            {"name": "人物", "folder": "人物", "hotkey": "1"},
            {"name": "删除", "folder": config_mod.ACTION_TRASH, "hotkey": "2"},
            {"name": "不分类", "folder": config_mod.ACTION_SKIP, "hotkey": "3"},
        ], cfg.trash_dir_name)
        self.assertEqual([c["folder"] for c in cats],
                         ["人物", config_mod.ACTION_TRASH, config_mod.ACTION_SKIP])
        self.assertEqual([c["hotkey"] for c in cats], ["1", "2", "3"])
        self.assertTrue(all(c["id"] for c in cats))
        cfg.set_categories(self.lib_a, cats)
        again = config_mod.Config.load(self.path)
        got = again.categories_for(self.lib_a)
        self.assertEqual([c["folder"] for c in got],
                         ["人物", config_mod.ACTION_TRASH, config_mod.ACTION_SKIP])
        self.assertEqual(got[1]["name"], "删除")
        # name 缺省用动作默认名；显式空 hotkey 保持未绑定
        defaults = config_mod.normalize_categories([
            {"folder": config_mod.ACTION_TRASH, "hotkey": "1"},
            {"folder": config_mod.ACTION_SKIP, "hotkey": "2"},
            {"folder": config_mod.ACTION_UNCLASSIFIED, "hotkey": "3"},
            {"folder": config_mod.ACTION_FAVORITE, "hotkey": "4"},
        ])
        self.assertEqual([c["name"] for c in defaults],
                         ["删除", "跳过", "移到未分类", "复制到收藏夹"])
        self.assertEqual([c["hotkey"] for c in defaults], ["1", "2", "3", "4"])
        self.assertEqual(config_mod.ACTION_DEFAULT_NAMES[config_mod.ACTION_FAVORITE], "复制到收藏夹")
        for target in config_mod.ACTION_TARGETS:
            self.assertTrue(config_mod.is_action_target(target))
            self.assertEqual(config_mod.validate_action_target(target), target)
        # 旧配置里带 skip 的动作槽位/快捷按钮现在合法保留
        legacy = {
            "categories": [
                {"name": "人物", "folder": "人物", "hotkey": "1"},
                {"name": "删除", "folder": config_mod.ACTION_TRASH, "hotkey": "2"},
                {"name": "不分类", "folder": config_mod.ACTION_SKIP, "hotkey": "3"},
                {"name": "复制到收藏夹", "folder": config_mod.ACTION_FAVORITE, "hotkey": "4"},
            ],
            "mobile_quick_buttons": [
                {"key": "1", "target": "人物"},
                {"key": "2", "target": config_mod.ACTION_SKIP},
                {"key": "3", "target": config_mod.ACTION_TRASH},
                {"key": "4", "target": config_mod.ACTION_FAVORITE},
                {"key": "5", "target": ""},
            ],
        }
        self.path.write_text(json.dumps(legacy, ensure_ascii=False), encoding="utf-8")
        old_cfg = config_mod.Config.load(self.path)
        self.assertEqual(old_cfg.warning, "")
        self.assertEqual([c["folder"] for c in old_cfg.data["categories"]],
                         ["人物", config_mod.ACTION_TRASH, config_mod.ACTION_SKIP,
                          config_mod.ACTION_FAVORITE])
        self.assertEqual(old_cfg.mobile_quick_buttons[1]["target"], config_mod.ACTION_SKIP)
        self.assertEqual([b["target"] for b in old_cfg.mobile_quick_buttons],
                         ["人物", config_mod.ACTION_SKIP, config_mod.ACTION_TRASH,
                          config_mod.ACTION_FAVORITE, ""])
        unbound = config_mod.normalize_categories([
            {"name": "删除动作", "folder": config_mod.ACTION_TRASH, "hotkey": ""}])
        self.assertEqual(unbound[0]["hotkey"], "")
        self.assertEqual(unbound[0]["name"], "删除动作")

    def test_action_targets_validation_and_corrupt_config(self):
        # Item 115：skip 已恢复为合法动作目标
        self.assertEqual(len(config_mod.normalize_categories([
            {"name": "不分类", "folder": config_mod.ACTION_SKIP, "hotkey": "1"}])), 1)
        self.assertEqual(config_mod.validate_action_target(config_mod.ACTION_SKIP),
                         config_mod.ACTION_SKIP)
        with self.assertRaises(library.InvalidNameError):
            config_mod.normalize_categories([{"folder": "__action:evil", "hotkey": "1"}])
        with self.assertRaises(library.InvalidNameError):
            config_mod.normalize_categories([{"folder": "__ACTION:trash", "hotkey": "1"}])
        with self.assertRaises(library.InvalidNameError):
            config_mod.normalize_categories([{"folder": "__action:trash/x", "hotkey": "1"}])
        with self.assertRaises(library.InvalidNameError):
            config_mod.normalize_categories([
                {"name": "甲", "folder": config_mod.ACTION_TRASH, "hotkey": "1"},
                {"name": "乙", "folder": config_mod.ACTION_TRASH, "hotkey": "2"},
            ])
        with self.assertRaises(library.InvalidNameError):
            config_mod.normalize_categories([
                {"name": "甲", "folder": "甲", "hotkey": "1"},
                {"name": "删除", "folder": config_mod.ACTION_TRASH, "hotkey": "1"},
            ])
        with self.assertRaises(library.InvalidNameError):
            config_mod.normalize_categories([
                {"name": "x" * 65, "folder": config_mod.ACTION_TRASH, "hotkey": "1"}])
        # 未知 __action 写进 config.json → 按配置损坏备份回默认值
        self.path.write_text(json.dumps({
            "categories": [{"name": "坏动作", "folder": "__action:evil", "hotkey": "1"}],
        }, ensure_ascii=False), encoding="utf-8")
        cfg = config_mod.Config.load(self.path)
        self.assertEqual(cfg.data["categories"], [])
        self.assertIn("损坏", cfg.warning)
        self.assertEqual(len(list(self.tmp.glob("config.corrupt-*.json"))), 1)

    def test_action_categories_helpers_preserve_actions(self):
        base = config_mod.normalize_categories([
            {"name": "人物", "folder": "人物", "hotkey": "1"},
            {"name": "删除", "folder": config_mod.ACTION_TRASH, "hotkey": "2"},
            {"name": "风景", "folder": "风景", "hotkey": ""},
            {"name": "不分类", "folder": config_mod.ACTION_SKIP, "hotkey": "3"},
        ])
        self.assertEqual([c["folder"] for c in base],
                         ["人物", config_mod.ACTION_TRASH, "风景", config_mod.ACTION_SKIP])
        # add_category：动作槽位原位保留，自动挑快捷键避开动作已占键
        added, cat = config_mod.add_category(base, "美食")
        self.assertEqual([c["folder"] for c in added],
                         ["人物", config_mod.ACTION_TRASH, "风景", config_mod.ACTION_SKIP, "美食"])
        self.assertNotIn(cat["hotkey"].casefold(),
                         {c["hotkey"].casefold() for c in base if c["hotkey"]})
        # rename_category 普通分类：动作槽位位置/内容不变
        renamed, _detail = config_mod.rename_category(added, cat["id"], "美食2")
        self.assertEqual([c["folder"] for c in renamed],
                         ["人物", config_mod.ACTION_TRASH, "风景", config_mod.ACTION_SKIP, "美食2"])
        self.assertEqual(renamed[1]["folder"], config_mod.ACTION_TRASH)
        self.assertEqual(renamed[3]["folder"], config_mod.ACTION_SKIP)
        # rename_category 动作槽位：只改显示名，folder 不变
        action_id = renamed[1]["id"]
        renamed2, detail2 = config_mod.rename_category(renamed, action_id, "移到回收站")
        self.assertEqual(renamed2[1]["name"], "移到回收站")
        self.assertEqual(renamed2[1]["folder"], config_mod.ACTION_TRASH)
        self.assertFalse(detail2["folder_changed"])
        # remap_slot_prefix / drop_slots_under 不影响动作槽位
        remapped, changed = config_mod.remap_slot_prefix(renamed2, "人物", "人像")
        self.assertEqual(changed, 1)
        self.assertEqual(remapped[0]["folder"], "人像")
        self.assertEqual(remapped[1]["folder"], config_mod.ACTION_TRASH)
        self.assertEqual(remapped[3]["folder"], config_mod.ACTION_SKIP)
        dropped, drop_list = config_mod.drop_slots_under(remapped, "风景")
        self.assertEqual([c["folder"] for c in drop_list], ["风景"])
        self.assertEqual([c["folder"] for c in dropped],
                         ["人像", config_mod.ACTION_TRASH, config_mod.ACTION_SKIP, "美食2"])
        # remove_category 动作槽位：只删配置项（服务端对系统动作另有防删保护）
        removed, info = config_mod.remove_category(dropped, dropped[1]["id"])
        self.assertEqual(info["folder"], config_mod.ACTION_TRASH)
        self.assertNotIn(config_mod.ACTION_TRASH, [c["folder"] for c in removed])
        self.assertIn(config_mod.ACTION_SKIP, [c["folder"] for c in removed])

    def test_mobile_quick_buttons_validation_and_persistence(self):
        cfg = config_mod.Config.load(self.path)
        self.assertEqual(cfg.mobile_quick_buttons, [])
        buttons = [
            {"target": "人物", "label": "人物"},
            {"target": "人物/家人", "label": "家人"},
            {"target": config_mod.ACTION_TRASH},
            {"target": config_mod.ACTION_SKIP, "label": ""},
            {"target": config_mod.ACTION_FAVORITE},
        ]
        saved = cfg.set_mobile_quick_buttons(buttons)
        self.assertEqual(len(saved), 5)
        self.assertEqual(saved[1]["target"], "人物/家人")
        self.assertEqual(saved[2], {"target": config_mod.ACTION_TRASH, "label": "删除"})
        self.assertEqual(saved[3], {"target": config_mod.ACTION_SKIP, "label": "跳过"})
        self.assertEqual(saved[4], {"target": config_mod.ACTION_FAVORITE, "label": "复制到收藏夹"})
        again = config_mod.Config.load(self.path)
        self.assertEqual(again.mobile_quick_buttons, saved)
        # 返回副本不串改配置内存
        saved[0]["label"] = "被外部改"
        self.assertEqual(again.mobile_quick_buttons[0]["label"], "人物")
        # 系统实体库目录名（未分类 / 收藏夹）也允许作为快捷绑定目标
        sys_saved = cfg.set_mobile_quick_buttons([
            {"key": "1", "target": "未分类"},
            {"key": "2", "target": "收藏夹"},
            {"key": "3", "target": config_mod.ACTION_UNCLASSIFIED},
        ])
        self.assertEqual([b["target"] for b in sys_saved], ["未分类", "收藏夹", config_mod.ACTION_UNCLASSIFIED])
        self.assertEqual(sys_saved[0]["label"], "未分类")
        self.assertEqual(sys_saved[2]["label"], "移到未分类")
        # 清空也允许
        self.assertEqual(cfg.set_mobile_quick_buttons([]), [])
        self.assertEqual(config_mod.Config.load(self.path).mobile_quick_buttons, [])
        # 前端契约格式 {buttons:[{key:"1".."5", target}]}：保留 key 回显，空 target 表示未绑定占位
        keyed = config_mod.validate_mobile_quick_buttons([
            {"key": "1", "target": "人物"},
            {"key": "2", "target": config_mod.ACTION_SKIP},
            {"key": "3", "target": config_mod.ACTION_TRASH},
            {"key": "4", "target": config_mod.ACTION_FAVORITE},
            {"key": "5", "target": ""},
        ])
        self.assertEqual([b["key"] for b in keyed], ["1", "2", "3", "4", "5"])
        self.assertEqual(keyed[0]["target"], "人物")
        self.assertEqual(keyed[0]["label"], "人物")
        self.assertEqual(keyed[1], {"key": "2", "target": config_mod.ACTION_SKIP, "label": "跳过"})
        self.assertEqual(keyed[2]["target"], config_mod.ACTION_TRASH)
        self.assertEqual(keyed[2]["label"], "删除")
        self.assertEqual(keyed[3]["target"], config_mod.ACTION_FAVORITE)
        self.assertEqual(keyed[3]["label"], "复制到收藏夹")
        self.assertEqual(keyed[4], {"key": "5", "target": "", "label": ""})
        # 各种非法输入一律 ConfigError
        invalid = [
            "not-list",
            [{"target": "人物"}] * 6,
            ["人物"],
            [{"label": "缺目标"}],
            [{"target": "", "label": "空"}],
            [{"key": "6", "target": "人物"}],
            [{"key": "1", "target": "人物"}, {"key": "1", "target": "人物"}],
            [{"key": "1", "target": config_mod.ACTION_TRASH + "/x"}],
            [{"target": config_mod.ACTION_TRASH + "/x"}],
            [{"target": "__action:evil"}],
            [{"target": "../escape"}],
            [{"target": "/abs/path"}],
            [{"target": "C:/abs"}],
            [{"target": "人物", "label": 123}],
            [{"target": "人物", "label": "x" * 65}],
            [{"target": "人物", "label": "bad\x01label"}],
        ]
        for raw in invalid:
            with self.assertRaises(config_mod.ConfigError, msg=repr(raw)):
                config_mod.validate_mobile_quick_buttons(raw)
        # 配置文件里出现非法 mobile_quick_buttons → 按损坏备份回默认值
        self.path.write_text(json.dumps({
            "mobile_quick_buttons": [{"target": "__action:evil", "label": "x"}],
        }, ensure_ascii=False), encoding="utf-8")
        broken = config_mod.Config.load(self.path)
        self.assertEqual(broken.mobile_quick_buttons, [])
        self.assertTrue(broken.warning)
        self.assertTrue(list(self.tmp.glob("config.corrupt-*.json")))


class CategoryCoverConfigTests(unittest.TestCase):
    def setUp(self):
        self.tmp = Path(tempfile.mkdtemp(prefix="photo-cfg-cover-"))
        self.path = self.tmp / "config.json"
        self.lib = self.tmp / "lib"

    def tearDown(self):
        shutil.rmtree(self.tmp, ignore_errors=True)

    def test_category_covers_roundtrip_replace_clear_and_sanitize(self):
        cfg = config_mod.Config(self.path)
        cfg.set_category_cover(self.lib, "人物", "人物/子/a.jpg")
        cfg.set_category_cover(self.lib, "风景", "风景/b.jpg")
        again = config_mod.Config.load(self.path)
        self.assertEqual(again.category_covers_for(self.lib),
                         {"人物": "人物/子/a.jpg", "风景": "风景/b.jpg"})
        # 同一分类再次设置覆盖旧值，不产生重复键
        again.set_category_cover(self.lib, "人物", "人物/c.jpg")
        self.assertEqual(again.category_covers_for(self.lib).get("人物"), "人物/c.jpg")
        self.assertEqual(len(again.category_covers_for(self.lib)), 2)
        again.set_category_cover(self.lib, "人物", "")
        self.assertEqual(again.category_covers_for(self.lib), {"风景": "风景/b.jpg"})
        # 加载时清理非法目录/非法照片路径/非媒体文件名
        raw = config_mod.Config.defaults()
        raw["category_covers"] = {
            "C:\\lib": {
                "人物": "人物/ok.jpg",
                "坏目录": "../escape.jpg",
                "空路径": "",
                "非媒体": "人物/a.txt",
                "逃逸": " ../x.jpg",
            },
         "": {"人物": "人物/a.jpg"},
            "C:\\badtype": "not-a-dict",
        }
        norm = config_mod.Config.normalize(raw)
        self.assertEqual(norm["category_covers"], {"C:\\lib": {"人物": "人物/ok.jpg"}})


if __name__ == "__main__":
    unittest.main(verbosity=2)
