# -*- coding: utf-8 -*-
r"""业务核心单测：扫描 / 时间线 / 未分类 / 归类防覆盖 / 回收站 / 撤回 / 路径安全。

"""
from __future__ import annotations

import json
import os
import shutil
import sys
import tempfile
import time
import unittest
from datetime import datetime
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

import library  # noqa: E402


def ts(y, m, d, hh=12, mm=0):
    return datetime(y, m, d, hh, mm).timestamp()


def preset_cats(names=("人物", "风景", "美食", "截图", "文档", "宠物", "旅行", "收藏", "其他")):
    """测试用类目（默认 0 预设了，需要时显式建）。"""
    return library.normalize_categories([{"name": n} for n in names])


def set_windows_attrs(path, hidden=None, system=None) -> bool:
    """设置/清除 Windows 隐藏、系统属性（非 Windows 返回 False）。"""
    if os.name != "nt":
        return False
    import ctypes
    FILE_ATTRIBUTE_HIDDEN = 0x2
    FILE_ATTRIBUTE_SYSTEM = 0x4
    attrs = ctypes.windll.kernel32.GetFileAttributesW(str(path))
    if attrs == 0xFFFFFFFF:
        return False
    if hidden is not None:
        attrs = (attrs | FILE_ATTRIBUTE_HIDDEN) if hidden else (attrs & ~FILE_ATTRIBUTE_HIDDEN)
    if system is not None:
        attrs = (attrs | FILE_ATTRIBUTE_SYSTEM) if system else (attrs & ~FILE_ATTRIBUTE_SYSTEM)
    return bool(ctypes.windll.kernel32.SetFileAttributesW(str(path), attrs))


def make_dir_link(link: Path, target: Path) -> bool:
    """建目录符号链接；普通账户建不了就用 junction（不需要管理员权限）。"""
    try:
        link.symlink_to(target, target_is_directory=True)
        return True
    except (OSError, NotImplementedError):
        pass
    if os.name == "nt":
        import subprocess
        r = subprocess.run(["cmd", "/c", "mklink", "/J", str(link), str(target)],
                           capture_output=True, text=True, encoding="utf-8",
                           errors="replace")
        return r.returncode == 0
    return False


class Base(unittest.TestCase):
    def setUp(self):
        self.tmp = Path(tempfile.mkdtemp(prefix="photo-sorter-test-"))
        self.lib = self.tmp / "lib"
        self.lib.mkdir()

    def tearDown(self):
        shutil.rmtree(self.tmp, ignore_errors=True)

    def photo(self, rel, when=None, size=16, root=None):
        p = Path(root or self.lib) / Path(*str(rel).split("/"))
        p.parent.mkdir(parents=True, exist_ok=True)
        p.write_bytes(b"\x89PNG" + b"x" * max(0, size - 4))
        if when is not None:
            os.utime(p, (when, when))
        return p

    def real_photo(self, rel, when=None, color=(10, 20, 30), root=None, fmt="PNG"):
        """生成能被 Pillow 真正解码的图片（投喂的损坏校验需要真图）。"""
        from PIL import Image
        p = Path(root or self.lib) / Path(*str(rel).split("/"))
        p.parent.mkdir(parents=True, exist_ok=True)
        Image.new("RGB", (24, 18), color).save(str(p), fmt)
        if when is not None:
            os.utime(p, (when, when))
        return p


class ScanTests(Base):
    def test_only_supported_formats_sorted_by_mtime_desc(self):
        self.photo("a.jpg", ts(2026, 5, 1))
        self.photo("sub/b.PNG", ts(2026, 5, 3))
        self.photo("c.webp", ts(2026, 5, 2))
        self.photo("notes.txt", ts(2026, 5, 4))
        self.photo("sub/d.jpeg", ts(2026, 5, 1))
        photos = library.scan(self.lib)
        self.assertEqual([p.rel for p in photos], ["sub/b.PNG", "c.webp", "a.jpg", "sub/d.jpeg"])
        self.assertEqual(photos[0].ext, ".png")
        self.assertGreater(photos[0].size, 0)

    def test_skips_trash_and_system_dirs(self):
        self.photo("keep.jpg", ts(2026, 1, 1))
        self.photo(".photo-sorter-trash/files/deleted.jpg", ts(2026, 1, 2))
        self.photo("$RECYCLE.BIN/old.jpg", ts(2026, 1, 3))
        self.photo("System Volume Information/x.jpg", ts(2026, 1, 4))
        photos = library.scan(self.lib)
        self.assertEqual([p.rel for p in photos], ["keep.jpg"])

    def test_scan_missing_root_raises(self):
        with self.assertRaises(library.PhotoSorterError):
            library.scan(self.lib / "nope")

    def test_scan_ignores_non_regular(self):
        # 目录伪装成 .jpg 不应被当成照片
        (self.lib / "fake.jpg").mkdir()
        self.photo("real.jpg", ts(2026, 1, 1))
        self.assertEqual([p.rel for p in library.scan(self.lib)], ["real.jpg"])

    @unittest.skipUnless(os.name == "nt", "Windows 文件属性")
    def test_skips_hidden_and_system_attribute_dirs(self):
        self.photo("normal/keep.jpg", ts(2026, 1, 1))
        self.photo("hide/a.jpg", ts(2026, 1, 2))
        self.photo("sys/b.jpg", ts(2026, 1, 3))
        self.photo("both/c.jpg", ts(2026, 1, 4))
        try:
            self.assertTrue(set_windows_attrs(self.lib / "hide", hidden=True), "打隐藏属性失败")
            self.assertTrue(set_windows_attrs(self.lib / "sys", system=True), "打系统属性失败")
            self.assertTrue(set_windows_attrs(self.lib / "both", hidden=True, system=True))
            photos = library.scan(self.lib)
            self.assertEqual([p.rel for p in photos], ["normal/keep.jpg"],
                             "attrib +h/+s 的目录必须真正被扫描跳过")
            data = library.browse_dir(self.lib, "", photos)
            self.assertEqual([d["name"] for d in data["dirs"]], ["normal"])
            for bad in ("hide", "sys", "both"):
                with self.assertRaises(library.InvalidPathError, msg=bad):
                    library.browse_dir(self.lib, bad, photos)
        finally:
            for name in ("hide", "sys", "both"):
                set_windows_attrs(self.lib / name, hidden=False, system=False)


class DiscoverTopCategoriesTests(Base):
    """Item 109：图库根目录一级子文件夹自动发现（递归目录树的第一层入口）。"""

    def test_discovers_top_level_dirs_in_stable_order_and_skips_specials(self):
        # 故意乱序创建，验证返回顺序稳定（按名称 casefold 排序）
        for name in ("b2", "B", "a2", "A"):
            (self.lib / name).mkdir()
        (self.lib / "A" / "B" / "C").mkdir(parents=True)      # 深层目录只归属顶级 A
        (self.lib / "未分类").mkdir()
        (self.lib / "收藏夹").mkdir()
        (self.lib / library.DEFAULT_TRASH_DIR).mkdir()
        (self.lib / ".hidden").mkdir()
        (self.lib / "$RECYCLE.BIN").mkdir()
        (self.lib / "System Volume Information").mkdir()
        (self.lib / ("x" * 65)).mkdir()                       # 超过 64 字符，校验不通过
        (self.lib / "plain.jpg").write_bytes(b"\x89PNG")
        self.assertEqual(library.discover_top_categories(self.lib, library.DEFAULT_TRASH_DIR),
                         ["A", "a2", "B", "b2"])

    def test_custom_trash_dir_and_reserved_dirs_are_skipped(self):
        (self.lib / "相册").mkdir()
        (self.lib / "自建回收").mkdir()
        (self.lib / "未分类").mkdir()
        (self.lib / "收藏夹").mkdir()
        self.assertEqual(library.discover_top_categories(self.lib, "自建回收"), ["相册"])

    @unittest.skipUnless(os.name == "nt", "Windows 文件属性")
    def test_skips_hidden_attribute_dirs(self):
        (self.lib / "visible").mkdir()
        hidden = self.lib / "hidden"
        hidden.mkdir()
        try:
            self.assertTrue(set_windows_attrs(hidden, hidden=True), "打隐藏属性失败")
            self.assertEqual(library.discover_top_categories(self.lib), ["visible"])
        finally:
            set_windows_attrs(hidden, hidden=False)

    def test_skips_symlink_or_junction_dir(self):
        outside = self.tmp / "outside"
        outside.mkdir()
        (self.lib / "real").mkdir()
        if not make_dir_link(self.lib / "link", outside):
            self.skipTest("当前账户不能创建符号链接/junction")
        self.assertEqual(library.discover_top_categories(self.lib), ["real"])

    def test_missing_root_raises(self):
        with self.assertRaises(library.PhotoSorterError):
            library.discover_top_categories(self.lib / "nope")

    def test_discovered_top_folder_recurses_in_targets_browse_and_unclassified(self):
        self.photo("A/B/C/D/deep.jpg", ts(2026, 1, 4))
        self.photo("A/top.jpg", ts(2026, 1, 3))
        self.photo("loose.jpg", ts(2026, 1, 1))
        names = library.discover_top_categories(self.lib)
        self.assertEqual(names, ["A"])
        cats = library.normalize_categories(
            [{"name": n, "folder": n, "hotkey": "", "enabled": True} for n in names])
        photos = library.scan(self.lib)
        tree = library.targets_tree(self.lib, cats, photos)
        self.assertEqual([(t["path"], t["depth"]) for t in tree["targets"]],
                         [("A", 1), ("A/B", 2), ("A/B/C", 3), ("A/B/C/D", 4)])
        self.assertEqual(tree["targets"][0]["count"], 2, "A 的计数包含整棵子树")
        page = library.browse_dir(self.lib, "A/B/C", photos)
        self.assertEqual([d["name"] for d in page["dirs"]], ["D"])
        self.assertEqual(page["parent"], "A/B")
        deepest = library.browse_dir(self.lib, "A/B/C/D", photos)
        self.assertEqual([p["name"] for p in deepest["photos"]], ["deep.jpg"])
        self.assertEqual([p.rel for p in library.unclassified_photos(photos, cats)],
                         ["loose.jpg"], "已自动登记的 A 下照片不能再算未分类")


    def test_ensure_system_dirs_creates_three_entities_and_discover_excludes_them(self):
        empty = self.tmp / "sysdirs-empty"
        empty.mkdir()
        created = library.ensure_system_dirs(empty, library.DEFAULT_TRASH_DIR)
        self.assertEqual(created, [library.UNCLASSIFIED_DIR, library.FAVORITES_DIR,
                                   library.DEFAULT_TRASH_DIR])
        for name in (library.UNCLASSIFIED_DIR, library.FAVORITES_DIR, library.DEFAULT_TRASH_DIR):
            self.assertTrue((empty / name).is_dir(), name)
        self.assertEqual(library.discover_top_categories(empty, library.DEFAULT_TRASH_DIR), [])
        # 已存在目录再次确保幂等，不重复新建
        self.assertEqual(library.ensure_system_dirs(empty, library.DEFAULT_TRASH_DIR), [])
        # 自定义回收站名同样创建且被 discover_top_categories 排除
        custom = self.tmp / "sysdirs-custom"
        custom.mkdir()
        library.ensure_system_dirs(custom, "回收站")
        self.assertTrue((custom / library.UNCLASSIFIED_DIR).is_dir())
        self.assertTrue((custom / library.FAVORITES_DIR).is_dir())
        self.assertTrue((custom / "回收站").is_dir())
        self.assertFalse((custom / library.DEFAULT_TRASH_DIR).exists())
        self.assertEqual(library.discover_top_categories(custom, "回收站"), [])


class TimelineTests(Base):
    def test_groups_by_local_day_and_desc(self):
        self.photo("old.jpg", ts(2026, 5, 1, 23, 59))
        self.photo("new1.jpg", ts(2026, 5, 3, 8, 0))
        self.photo("new2.jpg", ts(2026, 5, 3, 9, 0))
        page = library.timeline_page(library.scan(self.lib), 0, 60)
        self.assertEqual([g["date"] for g in page["groups"]], ["2026-05-03", "2026-05-01"])
        self.assertEqual(page["groups"][0]["day_total"], 2)
        self.assertEqual(page["groups"][0]["photos"][0]["name"], "new2.jpg")
        self.assertIn("2026年5月3日", page["groups"][0]["label"])

    def test_pagination_keeps_day_totals(self):
        for i in range(5):
            self.photo("p%d.jpg" % i, ts(2026, 6, 1, 10, i))
        photos = library.scan(self.lib)
        p1 = library.timeline_page(photos, 0, 2)
        p2 = library.timeline_page(photos, 2, 2)
        self.assertTrue(p1["has_more"])
        self.assertEqual(p1["total"], 5)
        self.assertEqual(len(p1["groups"][0]["photos"]), 2)
        self.assertEqual(p1["groups"][0]["day_total"], 5)
        self.assertEqual(p2["offset"], 2)
        self.assertTrue(p2["has_more"])

    def test_last_page_has_more_false(self):
        for i in range(3):
            self.photo("p%d.jpg" % i, ts(2026, 6, 2, 10, i))
        page = library.timeline_page(library.scan(self.lib), 2, 5)
        self.assertFalse(page["has_more"])
        self.assertEqual(len(page["groups"]), 1)

    def test_date_label_weekday(self):
        # 2026-05-03 是周日
        self.assertIn("周日", library.date_label("2026-05-03"))
        self.assertEqual(library.date_label("坏日期"), "坏日期")


class CategoryTests(Base):
    def test_unclassified_excludes_category_folders_and_trash(self):
        self.photo("loose.jpg", ts(2026, 1, 1))
        self.photo("人物/a.jpg", ts(2026, 1, 2))
        self.photo("人物/nested/b.jpg", ts(2026, 1, 3))
        self.photo(".photo-sorter-trash/files/t.jpg", ts(2026, 1, 4))
        cats = preset_cats()
        photos = library.scan(self.lib)
        loose = library.unclassified_photos(photos, cats)
        self.assertEqual([p.rel for p in loose], ["loose.jpg"])
        counts = library.category_counts(photos, cats)
        self.assertEqual(counts[0]["count"], 2)      # 人物
        self.assertEqual(counts[1]["count"], 0)      # 风景
        self.assertEqual(library.library_counts(photos, cats)["favorites"], 0)

    def test_favorites_excluded_from_unclassified_and_counted(self):
        self.photo("loose.jpg", ts(2026, 1, 1))
        self.photo("收藏夹/fav.jpg", ts(2026, 1, 2))
        self.photo("收藏夹/sub/fav2.png", ts(2026, 1, 3))
        cats = preset_cats()
        photos = library.scan(self.lib)
        self.assertEqual([p.rel for p in library.unclassified_photos(photos, cats)],
                         ["loose.jpg"])
        counts = library.library_counts(photos, cats)
        self.assertEqual(counts["favorites"], 2)
        page = library.favorites_page(photos, 0, 1)
        self.assertEqual(page["total"], 2)
        self.assertEqual(len(page["photos"]), 1)
        self.assertTrue(page["has_more"])

    def test_disabled_category_folder_still_excluded(self):
        self.photo("人物/a.jpg", ts(2026, 1, 1))
        cats = library.normalize_categories([
            {"name": "人物", "folder": "人物", "enabled": False},
        ])
        self.assertEqual(library.unclassified_photos(library.scan(self.lib), cats), [])
        self.assertEqual(library.category_counts(library.scan(self.lib), cats)[0]["count"], 1)

    def test_move_into_category_and_collision_rename(self):
        src = self.photo("a.jpg", ts(2026, 1, 1), size=24)
        self.photo("人物/a.jpg", ts(2026, 1, 2), size=99)
        cats = preset_cats()
        result = library.move_to_category(self.lib, "a.jpg", cats[0])
        self.assertFalse(src.exists())
        dest = self.lib / "人物" / "a (2).jpg"
        self.assertTrue(dest.exists())
        self.assertTrue(result["renamed"])
        self.assertEqual(result["dest_rel"], "人物/a (2).jpg")
        self.assertEqual(dest.stat().st_size, 24)
        # 原同名文件没有被覆盖
        self.assertEqual((self.lib / "人物" / "a.jpg").stat().st_size, 99)

    def test_move_same_category_is_error(self):
        self.photo("人物/a.jpg", ts(2026, 1, 1))
        with self.assertRaises(library.PhotoSorterError):
            library.move_to_category(self.lib, "人物/a.jpg", preset_cats()[0])

    def test_move_from_subfolder(self):
        self.photo("2024/trip/a.jpg", ts(2026, 1, 1))
        result = library.move_to_category(self.lib, "2024/trip/a.jpg", preset_cats()[1])
        self.assertEqual(result["dest_rel"], "风景/a.jpg")

    def test_restore_path_when_original_occupied(self):
        self.photo("人物/a.jpg", ts(2026, 1, 1))
        self.photo("a.jpg", ts(2026, 1, 2))
        result = library.restore_path(self.lib, "人物/a.jpg", "a.jpg")
        self.assertTrue(result["renamed"])
        self.assertEqual(result["restored_rel"], "a (2).jpg")
        self.assertTrue((self.lib / "a.jpg").exists())
        self.assertTrue((self.lib / "a (2).jpg").exists())

    def test_restore_path_rejects_traversal(self):
        self.photo("人物/a.jpg", ts(2026, 1, 1))
        with self.assertRaises(library.InvalidPathError):
            library.restore_path(self.lib, "人物/a.jpg", "../escape.jpg")

    def test_unique_path_series(self):
        p = self.lib / "x.jpg"
        p.write_bytes(b"1")
        second = library.unique_path(p)
        self.assertEqual(second.name, "x (2).jpg")
        second.write_bytes(b"2")
        self.assertEqual(library.unique_path(p).name, "x (3).jpg")


class CategoryValidationTests(unittest.TestCase):
    def test_valid_names(self):
        for name in ("人物", "trip", "a b", "2026-05"):
            self.assertEqual(library.validate_folder_name(name), name.strip())
        self.assertEqual(library.validate_folder_name("  x  "), "x")

    def test_invalid_names(self):
        for name in ("", "  ", ".", "..", ".hidden", "a/b", "a\\b", "a:b", "a?b",
                     "a*b", "CON", "con.txt", "x.", "x" * 65, "收藏夹"):
            with self.assertRaises(library.InvalidNameError, msg=name):
                library.validate_folder_name(name)

    def test_default_no_preset_categories(self):
        cats = library.default_categories()
        self.assertEqual(cats, [], "用户要求 0 个预设分类，也不再有 10 条空槽位")
        self.assertEqual(library.enabled_categories(cats), [])
        self.assertTrue(library.drop_legacy_preset_slots(preset_cats())[1],
                        "旧版 9 个预设必须能被整套识别出来并清空")

    def test_normalize_unlimited_and_marks_disabled(self):
        raw = [
            {"name": "甲"},
            {"name": "丙", "enabled": False},
            {"name": "丁", "folder": "ding"},
            {"name": "子图库槽", "folder": "甲/套图A"},
        ]
        cats = library.normalize_categories(raw)
        self.assertEqual(len(cats), 4)
        self.assertEqual(cats[0]["folder"], "甲")
        self.assertFalse(cats[1]["enabled"])
        self.assertEqual(cats[2]["folder"], "ding")
        self.assertEqual(cats[3]["folder"], "甲/套图A")
        self.assertTrue(all(c.get("id") for c in cats), "每个槽位都要有稳定 id")
        self.assertEqual(library.enabled_categories(cats)[0]["name"], "甲")

    def test_normalize_allows_explicit_empty_hotkey(self):
        """Item 65：显式 hotkey="" 表示「这个图库不绑快捷键」，允许多个并存、绝不自动补键。"""
        cats = library.normalize_categories([
            {"name": "人物", "folder": "人物", "hotkey": ""},
            {"name": "风景", "folder": "风景", "hotkey": ""},
            {"name": "写真", "folder": "写真", "hotkey": "Q"},
            {"name": "套图A", "folder": "写真/套图A", "hotkey": ""},
        ])
        self.assertEqual([c["hotkey"] for c in cats], ["", "", "Q", ""])
        self.assertTrue(all(c["enabled"] for c in cats), "空快捷键不影响启用状态")
        # 再规整一次（保存 → 读回）仍然是空的，不会偷偷补键
        again = library.normalize_categories(cats)
        self.assertEqual([c["hotkey"] for c in again], ["", "", "Q", ""])
        self.assertEqual([c["id"] for c in again], [c["id"] for c in cats], "id 稳定不重发")
        # 老配置（压根没有 hotkey 字段）仍然按旧逻辑自动补键，兼容历史数据
        legacy = library.normalize_categories([{"name": "甲"}, {"name": "乙"}])
        self.assertEqual([c["hotkey"] for c in legacy], ["1", "2"])
        # 空串不参与冲突检测：两个空 + 一个 Q 不报错；重复 Q 才报
        with self.assertRaises(library.InvalidNameError):
            library.normalize_categories([
                {"name": "甲", "hotkey": "Q"}, {"name": "乙", "hotkey": "Q"}],
            )
        # 只有空绑定、没有名字的空槽位照样被丢掉
        self.assertEqual(library.normalize_categories([{"name": "", "hotkey": ""}]), [])

    def test_legacy_nine_item_list_is_migrated(self):
        legacy = [{"name": "类%d" % i, "folder": "类%d" % i, "enabled": True}
                  for i in range(1, 10)]
        cats = library.normalize_categories(legacy)
        self.assertEqual(len(cats), 9)
        self.assertEqual([c["hotkey"] for c in cats], ["1", "2", "3", "4", "5", "6", "7", "8", "9"])
        self.assertFalse(library.drop_legacy_preset_slots(legacy)[1],
                         "名字改过的配置不能被当成旧预设清空")

    def test_drop_legacy_preset_slots_only_clears_whole_untouched_set(self):
        cats, changed = library.drop_legacy_preset_slots(preset_cats())
        self.assertTrue(changed)
        self.assertTrue(all(not c["enabled"] for c in cats))

        partial = preset_cats()
        partial[0] = {"hotkey": "1", "name": "家人", "folder": "家人", "enabled": True}
        partial.append({"hotkey": "0", "name": "库10", "folder": "库10", "enabled": True})
        cats, changed = library.drop_legacy_preset_slots(partial)
        self.assertFalse(changed, "用户改过任意一个预设就整份保留，绝不误删自建分类")
        self.assertEqual(cats[0]["name"], "家人")
        self.assertEqual(cats[9]["name"], "库10")

        preset_with_zero = preset_cats() + [{"hotkey": "0", "name": "库10",
                                             "folder": "库10", "enabled": True}]
        cats, changed = library.drop_legacy_preset_slots(preset_with_zero)
        self.assertTrue(changed, "整套 9 个预设原样没动，只加 0 号也要清 1~9")
        self.assertEqual(cats[9]["name"], "库10")

        self.assertFalse(library.drop_legacy_preset_slots(library.default_categories())[1])

    def test_dict_categories_with_zero_key(self):
        cats = library.normalize_categories({"1": {"name": "甲"}, "0": {"name": "库10"}})
        self.assertEqual([c["hotkey"] for c in cats], ["1", "0"])
        self.assertEqual([c["name"] for c in cats], ["甲", "库10"])
        self.assertTrue(all(c["enabled"] for c in cats))

    def test_custom_hotkeys_and_conflicts(self):
        cats = library.normalize_categories([
            {"name": "甲", "hotkey": "Ctrl+1"},
            {"name": "乙", "hotkey": "Q"},
            {"name": "丙", "hotkey": "Shift+A"},
        ])
        self.assertEqual([c["hotkey"] for c in cats], ["Ctrl+1", "Q", "Shift+A"])
        with self.assertRaises(library.InvalidNameError):
            library.normalize_categories([{"name": "甲", "hotkey": "Ctrl+1"},
                                          {"name": "乙", "hotkey": "ctrl+1"}])
        for bad in ("A", "D", "F", "ArrowLeft", "Delete", "Backspace", "Escape"):
            with self.assertRaises(library.InvalidNameError, msg=bad):
                library.normalize_hotkey(bad)
        self.assertEqual(library.normalize_hotkey("ctrl+alt+shift+a"), "Ctrl+Alt+Shift+A")
        self.assertEqual(library.normalize_hotkey("f5"), "F5")

    def test_reserved_unclassified_and_favorites_names_rejected(self):
        for name in ("收藏夹", "未分类"):
            with self.assertRaises(library.InvalidNameError, msg=name):
                library.validate_folder_name(name)
            with self.assertRaises(library.InvalidNameError, msg=name):
                library.normalize_categories([{"name": name}])
        with self.assertRaises(library.InvalidNameError):
            library.normalize_categories([{"name": "槽", "folder": "甲/未分类"}])

    def test_duplicate_folders_rejected(self):
        with self.assertRaises(library.InvalidNameError):
            library.normalize_categories([{"name": "甲"}, {"name": "甲"}])

    def test_folder_named_like_trash_rejected(self):
        with self.assertRaises(library.InvalidNameError):
            library.normalize_categories([{"name": ".photo-sorter-trash", "folder": ".photo-sorter-trash"}])

    def test_category_lookup(self):
        cats = preset_cats()
        self.assertEqual(library.category_by_hotkey(cats, "3")["name"], "美食")
        self.assertIsNone(library.category_by_hotkey(cats, "0"))
        self.assertEqual(library.category_by_folder(cats, "人物")["hotkey"], "1")
        self.assertIsNone(library.category_by_folder(cats, "不存在"))
        self.assertIsNone(library.category_by_hotkey(library.default_categories(), "1"),
                          "0 预设时任何数字键都没有类目")


class CategoryManageTests(Base):
    def test_add_category_fills_first_free_hotkey(self):
        cats, cat = library.add_category(library.default_categories(), "人物")
        self.assertEqual(cat["hotkey"], "1")
        self.assertEqual(cat["name"], "人物")
        self.assertEqual(len(cats), 1)
        self.assertEqual((cat["name"], cat["folder"], cat["enabled"]), ("人物", "人物", True))
        self.assertTrue(cat.get("id"))
        self.assertIs(library.find_category(cats, "1"), cats[0])
        self.assertIs(library.find_category(cats, cat["id"]), cats[0])
        self.assertIsNotNone(library.category_by_hotkey(cats, "1"))

    def test_add_category_uses_zero_slot_after_nine(self):
        cats = library.default_categories()
        for i in range(9):
            cats, cat = library.add_category(cats, "类%d" % (i + 1))
            self.assertEqual(cat["hotkey"], str(i + 1))
        cats, cat = library.add_category(cats, "库10")
        self.assertEqual(cat["hotkey"], "0", "1~9 占满后才轮到 0")
        self.assertTrue(all(c["enabled"] for c in cats))

    def test_more_than_ten_categories_unlimited(self):
        cats = library.default_categories()
        for i in range(14):
            cats, cat = library.add_category(cats, "类%d" % (i + 1))
        self.assertEqual(len(cats), 14, "取消 10 个分类上限")
        self.assertEqual(len({c["hotkey"].casefold() for c in cats}), 14)
        self.assertNotIn(cats[10]["hotkey"], ("A", "D", "F"))

    def test_add_category_duplicate_or_invalid_rejected(self):
        cats = preset_cats()
        with self.assertRaises(library.InvalidNameError):
            library.add_category(cats, "人物")
        with self.assertRaises(library.InvalidNameError):
            library.add_category(cats, "a/b")
        with self.assertRaises(library.InvalidNameError):
            library.add_category(cats, ".photo-sorter-trash")
        with self.assertRaises(library.InvalidNameError):
            library.add_category(cats, "未分类")
        with self.assertRaises(library.InvalidNameError):
            library.add_category(cats, "新分类", hotkey="1")

    def test_rename_category_moves_folder(self):
        self.photo("人物/2026/a.jpg", ts(2026, 1, 1))
        cats = preset_cats()
        cats2, detail = library.rename_category(cats, "1", "人像", root=self.lib)
        self.assertTrue(detail["folder_changed"])
        self.assertEqual(detail["old_folder"], "人物")
        self.assertEqual(detail["folder"], "人像")
        self.assertFalse((self.lib / "人物").exists())
        self.assertTrue((self.lib / "人像" / "2026" / "a.jpg").exists())
        self.assertEqual(cats2[0]["name"], "人像")
        self.assertEqual(library.category_by_hotkey(cats2, "1")["folder"], "人像")

    def test_rename_category_custom_folder_kept(self):
        self.photo("folderA/a.jpg", ts(2026, 1, 1))
        cats = library.normalize_categories([{"name": "甲", "folder": "folderA"}])
        cats2, detail = library.rename_category(cats, "1", "乙", root=self.lib)
        self.assertFalse(detail["folder_changed"])
        self.assertEqual(cats2[0]["name"], "乙")
        self.assertEqual(cats2[0]["folder"], "folderA")
        self.assertTrue((self.lib / "folderA" / "a.jpg").exists())

    def test_rename_category_existing_folder_rejected(self):
        self.photo("人物/a.jpg", ts(2026, 1, 1))
        (self.lib / "已存在").mkdir()
        with self.assertRaises(library.InvalidNameError):
            library.rename_category(preset_cats(), "1", "已存在", root=self.lib)
        self.assertTrue((self.lib / "人物" / "a.jpg").exists(), "拒绝时不能动原目录")

    def test_rename_category_duplicate_other_category_rejected(self):
        with self.assertRaises(library.InvalidNameError):
            library.rename_category(preset_cats(), "1", "风景", root=self.lib)

    def test_rename_category_invalid_or_unset_rejected(self):
        for bad in ("a/b", ".hidden", ".photo-sorter-trash", ""):
            with self.assertRaises(library.InvalidNameError, msg=bad):
                library.rename_category(preset_cats(), "1", bad, root=self.lib)
        with self.assertRaises(library.InvalidNameError):
            library.rename_category(preset_cats(), "0", "库10", root=self.lib)


class CategoryDeleteTests(Base):
    def test_usage_counts_photos_files_and_subdirs(self):
        cats = preset_cats()
        usage = library.category_usage(self.lib, cats[0])
        self.assertFalse(usage["exists"])
        self.assertTrue(usage["empty"])
        (self.lib / "人物").mkdir()
        self.assertTrue(library.category_usage(self.lib, cats[0])["empty"], "空目录可安全移除")
        self.photo("人物/a.jpg", ts(2026, 1, 1))
        self.photo("人物/sub/b.png", ts(2026, 1, 2))
        self.photo("人物/说明.txt", ts(2026, 1, 3))
        usage = library.category_usage(self.lib, cats[0])
        self.assertEqual((usage["photos"], usage["files"], usage["dirs"]), (2, 1, 1))
        self.assertEqual(usage["count"], 2)
        self.assertFalse(usage["empty"])

    def test_non_media_files_helper_detects_unsupported_formats(self):
        files = [Path("a.jpg"), Path("b.MP4"), Path("说明.txt"),
                 Path("草稿.psd"), Path("手机.heic"), Path("相机.CR2")]
        got = library.non_media_files(files)
        self.assertEqual([p.name for p in got], ["说明.txt", "草稿.psd", "手机.heic", "相机.CR2"])
        self.assertEqual(library.non_media_files([]), [])

    def test_move_files_to_root_flattens_and_never_overwrites(self):
        self.photo("人物/a.jpg", ts(2026, 1, 1), size=10)
        self.photo("a.jpg", ts(2026, 1, 2), size=99)          # 根目录同名占位
        self.photo("人物/sub/b.png", ts(2026, 1, 3))
        cats = preset_cats()
        result = library.move_category_files_to_root(self.lib, cats[0])
        self.assertEqual(result["errors"], [])
        self.assertEqual(sorted(m["to_rel"] for m in result["moved"]), ["a (2).jpg", "b.png"])
        self.assertEqual((self.lib / "a.jpg").stat().st_size, 99, "同名文件绝不能被覆盖")
        self.assertEqual((self.lib / "a (2).jpg").stat().st_size, 10)
        self.assertTrue((self.lib / "b.png").exists())
        self.assertFalse((self.lib / "人物").exists(), "移空后分类目录要一并清掉")

    def test_move_files_to_root_keeps_non_image_files(self):
        self.photo("人物/a.jpg", ts(2026, 1, 1))
        (self.lib / "人物" / "说明.txt").write_text("别丢", encoding="utf-8")
        cats = preset_cats()
        result = library.move_category_files_to_root(self.lib, cats[0])
        self.assertEqual(len(result["moved"]), 2)
        self.assertTrue((self.lib / "说明.txt").exists(), "非图片文件也不能神秘消失")

    def test_remove_category_clears_only_one_slot(self):
        cats, cat = library.remove_category(preset_cats(), "2")
        self.assertEqual(cat["name"], "风景")
        self.assertEqual(len(cats), 8)
        self.assertEqual(cats[0]["name"], "人物")
        self.assertNotIn("风景", [c["name"] for c in cats])
        for bad in ("0", "timeline", ""):
            with self.assertRaises(library.InvalidNameError, msg=bad):
                library.remove_category(preset_cats(), bad)

    def test_usage_does_not_follow_symlink_or_junction(self):
        cats = preset_cats()
        target = self.tmp / "outside"
        target.mkdir()
        self.photo("outside/secret.jpg", ts(2026, 1, 1), root=self.tmp)
        (self.lib / "人物").mkdir()
        link = self.lib / "人物" / "link"
        if not make_dir_link(link, target):
            self.skipTest("当前账户不能创建符号链接/junction")
        usage = library.category_usage(self.lib, cats[0])
        self.assertGreaterEqual(usage["blocked"], 1, "符号链接/junction 必须被标成不可自动处理")
        self.assertFalse(usage["empty"])

    def test_remove_empty_dirs_never_follows_links(self):
        target = self.tmp / "outside"
        (target / "empty-inside").mkdir(parents=True)
        (self.lib / "人物").mkdir()
        link = self.lib / "人物" / "link"
        if not make_dir_link(link, target):
            self.skipTest("当前账户不能创建符号链接/junction")
        removed = library.remove_empty_dirs(self.lib / "人物")
        self.assertTrue((target / "empty-inside").exists(),
                        "绝不能顺着 junction 删到图库外的空目录")
        self.assertTrue((self.lib / "人物").exists(), "含链接的目录不能被当成空目录删掉")
        self.assertFalse(any("empty-inside" in r for r in removed))

    def test_category_dir_rejects_itself_junction(self):
        self.photo("a.jpg")
        (self.lib / "safe").mkdir()
        link = self.lib / "人物"
        if not make_dir_link(link, self.lib / "safe"):
            self.skipTest("当前账户不能创建符号链接/junction")
        try:
            with self.assertRaises(library.InvalidPathError):
                library.category_dir(self.lib, preset_cats()[0])
            with self.assertRaises(library.InvalidPathError):
                library.category_usage(self.lib, preset_cats()[0])
            with self.assertRaises(library.InvalidPathError):
                library.copy_to_category(self.lib, "a.jpg", preset_cats()[0])
        finally:
            try:
                os.rmdir(link)
            except OSError:
                pass

    def test_move_into_junction_category_rejected(self):
        self.photo("a.jpg")
        (self.lib / "safe").mkdir()
        link = self.lib / "人物"
        if not make_dir_link(link, self.lib / "safe"):
            self.skipTest("当前账户不能创建符号链接/junction")
        try:
            with self.assertRaises(library.InvalidPathError):
                library.move_to_category(self.lib, "a.jpg", preset_cats()[0])
        finally:
            try:
                os.rmdir(link)
            except OSError:
                pass

    def test_favorites_junction_rejected(self):
        self.photo("a.jpg")
        (self.lib / "safe").mkdir()
        link = self.lib / "收藏夹"
        if not make_dir_link(link, self.lib / "safe"):
            self.skipTest("当前账户不能创建符号链接/junction")
        try:
            with self.assertRaises(library.InvalidPathError):
                library.copy_to_favorites(self.lib, "a.jpg")
        finally:
            try:
                os.rmdir(link)
            except OSError:
                pass

    @unittest.skipUnless(os.name == "nt", "Windows 文件属性")
    def test_hidden_subdir_blocked_consistently(self):
        (self.lib / "人物" / "隐藏子目录").mkdir(parents=True)
        self.photo("人物/a.jpg", ts(2026, 1, 1))
        self.photo("人物/隐藏子目录/b.jpg", ts(2026, 1, 2))
        try:
            set_windows_attrs(self.lib / "人物" / "隐藏子目录", hidden=True)
            usage = library.category_usage(self.lib, preset_cats()[0])
            self.assertEqual(usage["photos"], 1, "隐藏子目录内部文件不能被算成可搬照片")
            self.assertGreaterEqual(usage["blocked"], 1)
            self.assertFalse(usage["empty"])
            listing = library.list_category_files(self.lib, preset_cats()[0])
            self.assertEqual([p.name for p in listing["files"]], ["a.jpg"])
            self.assertTrue(any("隐藏子目录" in p for p in listing["blocked"]))
            result = library.move_category_files_to_root(self.lib, preset_cats()[0])
            self.assertEqual([m["to_rel"] for m in result["moved"]], ["a.jpg"])
            self.assertTrue((self.lib / "人物" / "隐藏子目录" / "b.jpg").exists(),
                            "隐藏/系统属性子目录里的文件绝不能被悄悄搬走")
        finally:
            set_windows_attrs(self.lib / "人物" / "隐藏子目录", hidden=False)


class SubalbumTests(Base):
    def test_add_rename_and_nested_subalbum(self):
        self.real_photo("写真/a.jpg", ts(2026, 1, 1))
        cats = preset_cats(("写真",))
        first = library.add_subalbum(self.lib, "写真", "2026-12 套图A")
        self.assertEqual(first["rel"], "写真/2026-12 套图A")
        self.assertTrue((self.lib / "写真" / "2026-12 套图A").is_dir())
        nested = library.add_subalbum(self.lib, first["rel"], "第二套")
        self.assertEqual(nested["rel"], "写真/2026-12 套图A/第二套")
        with self.assertRaises(library.InvalidNameError):
            library.add_subalbum(self.lib, "写真", "2026-12 套图A")
        with self.assertRaises(library.InvalidNameError):
            library.add_subalbum(self.lib, "写真", "未分类")
        changed = library.rename_subalbum(self.lib, first["rel"], "套图B")
        self.assertEqual(changed["rel"], "写真/套图B")
        self.assertFalse((self.lib / "写真" / "2026-12 套图A").exists())
        self.assertTrue((self.lib / "写真" / "套图B" / "第二套").is_dir())
        library.add_subalbum(self.lib, "写真", "已存在")
        with self.assertRaises(library.InvalidNameError):
            library.rename_subalbum(self.lib, "写真/套图B", "已存在")

    def test_subalbum_rejects_symlink_parent(self):
        target = self.tmp / "outside"
        target.mkdir()
        (self.lib / "写真").mkdir()
        link = self.lib / "写真" / "link"
        if not make_dir_link(link, target):
            self.skipTest("当前账户不能创建符号链接/junction")
        with self.assertRaises(library.InvalidPathError):
            library.add_subalbum(self.lib, "写真/link", "套图")

    def test_slot_prefix_remap_and_drop(self):
        cats = library.normalize_categories([
            {"name": "写真", "folder": "写真"},
            {"name": "套图A", "folder": "写真/2026-12 套图A"},
            {"name": "别的", "folder": "别的"},
        ])
        cats2, changed = library.remap_slot_prefix(cats, "写真/2026-12 套图A", "写真/套图B")
        self.assertEqual(changed, 1)
        self.assertEqual(library.category_by_folder(cats2, "写真/套图B")["name"], "套图A",
                         "快捷槽显示名是用户自定义的，改名只同步路径")
        cats3, dropped = library.drop_slots_under(cats2, "写真")
        self.assertEqual([d["folder"] for d in dropped], ["写真", "写真/套图B"])
        self.assertEqual([c["folder"] for c in cats3], ["别的"])

    def test_targets_tree_lists_multilevel_with_hotkeys(self):
        cats = preset_cats(("写真",))
        library.add_subalbum(self.lib, "写真", "2026-12 套图A")
        library.add_subalbum(self.lib, "写真/2026-12 套图A", "第二套")
        self.real_photo("写真/2026-12 套图A/a.jpg", ts(2026, 1, 1))
        cats, _ = library.add_slot(cats, "套图A", "写真/2026-12 套图A", hotkey="Q")
        photos = library.scan(self.lib)
        data = library.targets_tree(self.lib, cats, photos)
        paths = [t["path"] for t in data["targets"]]
        self.assertEqual(paths, ["写真", "写真/2026-12 套图A", "写真/2026-12 套图A/第二套"])
        self.assertEqual(data["targets"][1]["hotkey"], "Q")
        self.assertEqual(data["targets"][1]["count"], 1)

    def test_classify_into_subalbum_move_and_copy(self):
        cats = preset_cats(("写真",))
        library.add_subalbum(self.lib, "写真", "套图A")
        target = {"name": "套图A", "hotkey": "Q", "folder": "写真/套图A"}
        self.real_photo("a.jpg", ts(2026, 1, 1))
        result = library.move_to_category(self.lib, "a.jpg", target)
        self.assertEqual(result["dest_rel"], "写真/套图A/a.jpg")
        self.assertFalse((self.lib / "a.jpg").exists())
        self.real_photo("b.jpg", ts(2026, 1, 2), color=(4, 5, 6))
        copy = library.copy_to_category(self.lib, "b.jpg",
                                        {"name": "写真", "hotkey": "1", "folder": "写真"})
        self.assertEqual(copy["dest_rel"], "写真/b.jpg")
        self.assertTrue((self.lib / "写真" / "套图A" / "a.jpg").exists())


class FeedTests(Base):
    def test_default_library_is_configurable_and_safe(self):
        import paths
        old = os.environ.get("PHOTO_SORTER_DEFAULT_LIBRARY")
        try:
            target = self.tmp / "图库"
            os.environ["PHOTO_SORTER_DEFAULT_LIBRARY"] = str(target)
            self.assertEqual(paths.default_library(), target.resolve())
            made = paths.ensure_default_library()
            self.assertEqual(made, target.resolve())
            self.assertTrue(target.is_dir())
            self.assertEqual(paths.ensure_default_library(), target.resolve(), "幂等")
            bad = self.tmp / "not-a-dir"
            bad.write_text("x", encoding="utf-8")
            with self.assertRaises(NotADirectoryError):
                paths.ensure_default_library(bad)
        finally:
            if old is None:
                os.environ.pop("PHOTO_SORTER_DEFAULT_LIBRARY", None)
            else:
                os.environ["PHOTO_SORTER_DEFAULT_LIBRARY"] = old

    def test_ingest_preserves_format_mtime_and_renames_collision(self):
        src = self.real_photo("src/a.PNG", ts(2026, 5, 1), root=self.tmp)
        src2 = self.real_photo("src2/a.PNG", ts(2026, 5, 2), color=(1, 2, 3), root=self.tmp)
        self.real_photo("未分类/a.PNG", ts(2020, 1, 1), color=(9, 9, 9))
        result = library.ingest_file(self.lib, src)
        self.assertEqual(result["dest_rel"], "未分类/a (2).PNG")
        self.assertAlmostEqual((self.lib / result["dest_rel"]).stat().st_mtime,
                               ts(2026, 5, 1), delta=2)
        self.assertTrue(src.exists(), "投喂是复制，源文件不能动")
        result2 = library.ingest_file(self.lib, src2, rel_dirs=("sub",), dest_name="a.PNG")
        self.assertEqual(result2["dest_rel"], "未分类/sub/a.PNG")
        result3 = library.ingest_file(self.lib, src2, rel_dirs=("sub",), dest_name="a.PNG")
        self.assertEqual(result3["dest_rel"], "未分类/sub/a (2).PNG")

    def test_ingest_rejects_corrupt_non_image_and_source_inside_library(self):
        bad = self.tmp / "bad.jpg"
        bad.write_bytes(b"not an image at all")
        with self.assertRaises(library.PhotoSorterError):
            library.ingest_file(self.lib, bad)
        txt = self.tmp / "note.txt"
        txt.write_text("x", encoding="utf-8")
        with self.assertRaises(library.InvalidNameError):
            library.ingest_file(self.lib, txt)
        inside = self.real_photo("a.jpg", ts(2026, 1, 1))
        with self.assertRaises(library.PhotoSorterError):
            library.ingest_file(self.lib, inside)

    def test_feed_folder_flat_and_keep_structure(self):
        src = self.tmp / "src"
        self.real_photo("src/one.jpg", ts(2026, 1, 1), root=self.tmp)
        self.real_photo("src/sub/two.png", ts(2026, 1, 2), root=self.tmp)
        (src / "sub" / "note.txt").write_text("x", encoding="utf-8")
        (src / "bad.webp").write_bytes(b"broken")
        result = library.feed_paths(self.lib, [str(src)], keep_structure=False)
        self.assertEqual(result["archived_count"], 2)
        self.assertEqual(sorted(a["dest_rel"] for a in result["archived"]),
                         ["未分类/one.jpg", "未分类/two.png"])
        self.assertGreaterEqual(result["skipped_count"], 2)
        result2 = library.feed_paths(self.lib, [str(src)], keep_structure=True)
        self.assertEqual(result2["archived_count"], 2)
        self.assertTrue((self.lib / "未分类" / "sub" / "two.png").exists(),
                        "保留子目录结构时按 source/sub 落盘，同名不覆盖")

    def test_unclassified_includes_root_and_unclassified_folder(self):
        photos = [
            library.Photo("root.jpg", ts(2026, 1, 1), 1),
            library.Photo("未分类/fed.jpg", ts(2026, 1, 2), 1),
            library.Photo("人物/a.jpg", ts(2026, 1, 3), 1),
            library.Photo("收藏夹/fav.jpg", ts(2026, 1, 4), 1),
        ]
        cats = preset_cats(("人物",))
        self.assertEqual([p.rel for p in library.unclassified_photos(photos, cats)],
                         ["root.jpg", "未分类/fed.jpg"])

    def test_feed_source_inside_library_is_skipped(self):
        inside = self.real_photo("未分类/a.jpg", ts(2026, 1, 1))
        result = library.feed_paths(self.lib, [str(inside)])
        self.assertEqual(result["archived_count"], 0)
        self.assertEqual(len(result["skipped"]), 1)


class CopyTests(Base):
    def test_copy_to_favorites_keeps_original_and_renames_on_collision(self):
        src = self.photo("人物/a.jpg", ts(2026, 1, 1), size=10)
        self.photo("收藏夹/a.jpg", ts(2026, 1, 2), size=99)
        result = library.copy_to_favorites(self.lib, "人物/a.jpg")
        self.assertTrue(src.exists(), "收藏是复制，原照片必须还在")
        self.assertEqual(src.stat().st_size, 10)
        self.assertTrue((self.lib / "收藏夹" / "a.jpg").exists())
        self.assertTrue((self.lib / "收藏夹" / "a (2).jpg").exists())
        self.assertEqual((self.lib / "收藏夹" / "a.jpg").stat().st_size, 99,
                         "收藏夹里已有的同名文件绝不能被覆盖")
        self.assertEqual((self.lib / "收藏夹" / "a (2).jpg").stat().st_size, 10)
        self.assertEqual(result["dest_rel"], "收藏夹/a (2).jpg")
        self.assertEqual(result["src_rel"], "人物/a.jpg")
        self.assertAlmostEqual((self.lib / "收藏夹" / "a (2).jpg").stat().st_mtime,
                               (self.lib / "人物" / "a.jpg").stat().st_mtime, delta=2)

    def test_copy_to_favorites_from_favorites_rejected(self):
        self.photo("收藏夹/a.jpg", ts(2026, 1, 1))
        with self.assertRaises(library.PhotoSorterError):
            library.copy_to_favorites(self.lib, "收藏夹/a.jpg")

    def test_copy_to_category_keeps_original_and_collision(self):
        src = self.photo("a.jpg", ts(2026, 1, 1), size=10)
        self.photo("人物/a.jpg", ts(2026, 1, 2), size=99)
        result = library.copy_to_category(self.lib, "a.jpg", preset_cats()[0])
        self.assertTrue(src.exists(), "复制到分类不能把原照片搬走")
        self.assertEqual(src.stat().st_size, 10)
        self.assertEqual((self.lib / "人物" / "a.jpg").stat().st_size, 99)
        self.assertEqual((self.lib / "人物" / "a (2).jpg").stat().st_size, 10)
        self.assertEqual(result["dest_rel"], "人物/a (2).jpg")
        self.assertEqual(result["mode"], "copy")

    def test_copy_to_same_category_rejected(self):
        self.photo("人物/a.jpg", ts(2026, 1, 1))
        with self.assertRaises(library.PhotoSorterError):
            library.copy_to_category(self.lib, "人物/a.jpg", preset_cats()[0])
        self.photo("人物/2026/b.jpg", ts(2026, 1, 2))
        with self.assertRaises(library.PhotoSorterError):
            library.copy_to_category(self.lib, "人物/2026/b.jpg", preset_cats()[0])

    def test_favorites_name_reserved_for_categories(self):
        cats = preset_cats()
        with self.assertRaises(library.InvalidNameError):
            library.add_category(cats, "收藏夹")
        with self.assertRaises(library.InvalidNameError):
            library.rename_category(cats, "1", "收藏夹", root=self.lib)

    def test_copy_target_parent_file_rejected(self):
        self.photo("a.jpg")
        (self.lib / "人物").write_bytes(b"not a dir")
        with self.assertRaises(library.PhotoSorterError):
            library.copy_to_category(self.lib, "a.jpg", preset_cats()[0])

    @unittest.skipUnless(os.name == "nt", "Windows 文件属性")
    def test_copy_into_hidden_category_rejected(self):
        self.photo("a.jpg")
        (self.lib / "人物").mkdir()
        try:
            set_windows_attrs(self.lib / "人物", hidden=True)
            with self.assertRaises(library.InvalidPathError):
                library.copy_to_category(self.lib, "a.jpg", preset_cats()[0])
        finally:
            set_windows_attrs(self.lib / "人物", hidden=False)


class CopyIdentityTests(Base):
    """Item 74 P1-1：复制落盘指纹 + 撤回身份校验（单文件 / 目录清单）。"""

    def test_copy_returns_fingerprint_and_verify_detects_changes(self):
        self.photo("a.jpg", ts(2026, 1, 1), size=32)
        fav = library.copy_to_favorites(self.lib, "a.jpg")
        cat = library.copy_to_category(self.lib, "a.jpg", preset_cats()[0])
        for result in (fav, cat):
            path = self.lib / Path(result["dest_rel"])
            st = os.lstat(path)
            self.assertEqual(result["size"], st.st_size)
            self.assertEqual(result["mtime_ns"], st.st_mtime_ns)
            self.assertEqual(library.verify_copy_identity(
                path, result["size"], result["mtime_ns"]), ("ok", ""))

        copy_path = self.lib / fav["dest_rel"]
        copy_path.write_bytes(copy_path.read_bytes() + b"EXTRA")
        status, reason = library.verify_copy_identity(
            copy_path, fav["size"], fav["mtime_ns"])
        self.assertEqual(status, "changed")
        self.assertIn(library.COPY_IDENTITY_CHANGED_MSG, reason)

        # 目标被替换成目录：必须拒绝删除
        copy_path.unlink()
        copy_path.mkdir()
        status, reason = library.verify_copy_identity(
            copy_path, fav["size"], fav["mtime_ns"])
        self.assertEqual(status, "changed")
        self.assertIn(library.COPY_IDENTITY_CHANGED_MSG, reason)

        # 目标已不存在：报 missing 供上层按失效跳过
        copy_path.rmdir()
        self.assertEqual(library.verify_copy_identity(
            copy_path, fav["size"], fav["mtime_ns"])[0], "missing")

        # 目标被替换成 junction：必须判 changed 并带明确拒绝原因
        outside = self.tmp / "outside-dir"
        outside.mkdir()
        if make_dir_link(copy_path, outside):
            try:
                status, reason = library.verify_copy_identity(
                    copy_path, fav["size"], fav["mtime_ns"])
                self.assertEqual(status, "changed")
                self.assertIn(library.COPY_IDENTITY_CHANGED_MSG, reason)
            finally:
                try:
                    os.rmdir(copy_path)
                except OSError:
                    pass

    def test_copy_directory_manifest_and_undo_only_removes_unmodified(self):
        self.photo("源/a.jpg", ts(2026, 2, 1), size=20)
        self.photo("源/sub/b.png", ts(2026, 2, 2), size=30)
        (self.lib / "源" / "sub" / "deep").mkdir(parents=True)
        (self.lib / "源" / "sub" / "deep" / "note.txt").write_text("hello", encoding="utf-8")
        (self.lib / "归档").mkdir()
        result = library.copy_directory(self.lib, "源", target_parent="归档")
        dest_rel = result["dest_rel"]
        self.assertEqual(dest_rel, "归档/源")
        by_rel = {m["rel"]: m for m in result["manifest"]}
        self.assertEqual(set(by_rel), {"a.jpg", "sub/b.png", "sub/deep/note.txt"})
        for rel, meta in by_rel.items():
            st = os.lstat(self.lib / dest_rel / Path(*rel.split("/")))
            self.assertEqual(meta["size"], st.st_size)
            self.assertEqual(meta["mtime_ns"], st.st_mtime_ns)
        self.assertEqual(set(result["dirs_manifest"]), {"sub", "sub/deep"})

        dest = self.lib / dest_rel
        (dest / "a.jpg").write_bytes((dest / "a.jpg").read_bytes() + b"MODIFIED")
        (dest / "新增.txt").write_text("new", encoding="utf-8")
        (dest / "sub" / "新加2.txt").write_text("new2", encoding="utf-8")
        res = library.undo_copy_directory(self.lib, dest_rel, result["manifest"],
                                          dirs_manifest=result["dirs_manifest"])
        self.assertFalse(res["dest_removed"])
        self.assertEqual([s["rel"] for s in res["skipped"]], ["a.jpg"])
        self.assertIn(library.COPY_IDENTITY_CHANGED_MSG, res["skipped"][0]["reason"])
        self.assertIn("sub/b.png", res["removed_files"])
        self.assertIn("sub/deep/note.txt", res["removed_files"])
        self.assertFalse((dest / "sub" / "b.png").exists())
        self.assertFalse((dest / "sub" / "deep" / "note.txt").exists())
        self.assertTrue((dest / "a.jpg").exists(), "被修改的副本必须保留")
        self.assertTrue((dest / "新增.txt").exists(), "用户新增文件必须保留")
        self.assertTrue((dest / "sub" / "新加2.txt").exists())
        self.assertTrue((self.lib / "源" / "a.jpg").exists())
        self.assertTrue((self.lib / "源" / "sub" / "b.png").exists())
        self.assertIn("新增.txt", res["leftover_files"])

    def test_copy_directory_undo_preserves_new_files_and_removes_clean_copy(self):
        self.photo("源/a.jpg", ts(2026, 2, 1))
        (self.lib / "归档").mkdir()
        result = library.copy_directory(self.lib, "源", target_parent="归档")
        dest = self.lib / result["dest_rel"]
        (dest / "用户新放.txt").write_text("keep me", encoding="utf-8")
        res = library.undo_copy_directory(self.lib, result["dest_rel"],
                                          result["manifest"],
                                          dirs_manifest=result["dirs_manifest"])
        self.assertTrue(dest.is_dir(), "新文件还在，目录保留")
        self.assertFalse((dest / "a.jpg").exists(), "未改动的副本文件已删除")
        self.assertTrue((dest / "用户新放.txt").exists(), "新文件完整保留")
        self.assertFalse(res["dest_removed"], "新文件还在，目录不能删")
        self.assertEqual(res["skipped"], [])
        self.assertIn("用户新放.txt", res["leftover_files"])
        self.assertTrue((self.lib / "源" / "a.jpg").exists())

    def test_copy_directory_undo_never_follows_junction(self):
        self.photo("源/sub/a.jpg", ts(2026, 2, 1))
        (self.lib / "归档").mkdir()
        result = library.copy_directory(self.lib, "源", target_parent="归档")
        dest = self.lib / result["dest_rel"]
        outside = self.tmp / "outside"
        outside.mkdir()
        (outside / "keep.txt").write_text("outside", encoding="utf-8")
        shutil.rmtree(dest / "sub")
        link = dest / "sub"
        if not make_dir_link(link, outside):
            self.skipTest("当前账户不能创建符号链接/junction")
        res = library.undo_copy_directory(self.lib, result["dest_rel"],
                                          result["manifest"],
                                          dirs_manifest=result["dirs_manifest"])
        self.assertTrue((outside / "keep.txt").exists(), "绝不能顺着 junction 删到图库外")
        self.assertTrue(link.exists(), "junction 本身也不能被当空目录删掉")
        self.assertFalse(res["dest_removed"])
        self.assertTrue(any(library.COPY_IDENTITY_CHANGED_MSG in s["reason"]
                            for s in res["skipped"]))
        try:
            os.rmdir(link)
        except OSError:
            pass

    def test_undo_rel_path_rejects_traversal_and_links(self):
        self.photo("a.jpg", ts(2026, 1, 1))
        (self.lib / "safe").mkdir()
        for bad in ("", "../a.jpg", "a/b/../../x.jpg", "C:/x.jpg",
                    "a\\..\\..\\x.jpg", "a\x00b.jpg"):
            with self.assertRaises(library.InvalidPathError, msg=bad):
                library.undo_rel_path(self.lib, bad)
        link = self.lib / "link"
        if make_dir_link(link, self.lib / "safe"):
            try:
                with self.assertRaises(library.InvalidPathError):
                    library.undo_rel_path(self.lib, "link/a.jpg")
            finally:
                try:
                    os.rmdir(link)
                except OSError:
                    pass


class PhotoRenameTests(Base):
    def test_rename_simple(self):
        self.photo("a.jpg", ts(2026, 1, 1))
        result = library.rename_photo(self.lib, "a.jpg", "新的名字")
        self.assertTrue(result["renamed"])
        self.assertEqual(result["rel"], "新的名字.jpg")
        self.assertTrue((self.lib / "新的名字.jpg").exists())
        self.assertFalse((self.lib / "a.jpg").exists())

    def test_rename_keeps_original_extension(self):
        self.photo("a.png", ts(2026, 1, 1))
        result = library.rename_photo(self.lib, "a.png", "trip.v1")
        self.assertEqual(result["rel"], "trip.v1.png")

    def test_rename_rejects_extension_change(self):
        self.photo("a.jpg", ts(2026, 1, 1))
        with self.assertRaises(library.InvalidNameError):
            library.rename_photo(self.lib, "a.jpg", "a.png")
        self.assertTrue((self.lib / "a.jpg").exists())

    def test_rename_never_overwrites(self):
        self.photo("a.jpg", ts(2026, 1, 1), size=10)
        self.photo("b.jpg", ts(2026, 1, 2), size=99)
        with self.assertRaises(library.InvalidNameError):
            library.rename_photo(self.lib, "a.jpg", "b.jpg")
        self.assertEqual((self.lib / "a.jpg").stat().st_size, 10)
        self.assertEqual((self.lib / "b.jpg").stat().st_size, 99)

    def test_rename_rejects_path_segments_and_reserved(self):
        self.photo("a.jpg", ts(2026, 1, 1))
        for bad in ("../escape.jpg", "sub/b.jpg", "a\\b.jpg", "CON", "a:b.jpg", ""):
            with self.assertRaises(library.InvalidNameError, msg=bad):
                library.rename_photo(self.lib, "a.jpg", bad)
        self.assertTrue((self.lib / "a.jpg").exists())

    def test_rename_case_only(self):
        self.photo("a.jpg", ts(2026, 1, 1))
        result = library.rename_photo(self.lib, "a.jpg", "A.JPG")
        self.assertEqual(result["name"], "A.JPG")
        names = [p.name for p in self.lib.iterdir()]
        self.assertIn("A.JPG", names)


class BrowseTests(Base):
    def setUp(self):
        super().setUp()
        self.photo("root.jpg", ts(2026, 1, 1))
        self.photo("人物/合影.jpg", ts(2026, 1, 2))
        self.photo("人物/2026/聚会.png", ts(2026, 1, 3))
        self.photo(".photo-sorter-trash/files/deleted.jpg", ts(2026, 1, 4))
        self.photos = library.scan(self.lib)

    def test_root_level(self):
        data = library.browse_dir(self.lib, "", self.photos)
        self.assertTrue(data["is_root"])
        self.assertEqual([d["name"] for d in data["dirs"]], ["人物"])
        self.assertEqual(data["dirs"][0]["count"], 2)
        self.assertEqual([p["name"] for p in data["photos"]], ["root.jpg"])
        self.assertEqual(data["total"], 1)

    def test_subdir_level(self):
        data = library.browse_dir(self.lib, "人物", self.photos)
        self.assertEqual([d["name"] for d in data["dirs"]], ["2026"])
        self.assertEqual(data["dirs"][0]["count"], 1)
        self.assertEqual([p["name"] for p in data["photos"]], ["合影.jpg"])
        data2 = library.browse_dir(self.lib, "人物/2026", self.photos)
        self.assertEqual([p["name"] for p in data2["photos"]], ["聚会.png"])
        self.assertEqual(data2["dirs"], [])

    def test_trash_not_browsable(self):
        with self.assertRaises(library.InvalidPathError):
            library.browse_dir(self.lib, ".photo-sorter-trash", self.photos)
        with self.assertRaises(library.InvalidPathError):
            library.browse_dir(self.lib, ".photo-sorter-trash/files", self.photos)

    def test_traversal_rejected(self):
        for rel in ("..", "../x", "人物/../..", "/abs", "C:/Windows", "a\\b", ".hidden"):
            with self.assertRaises(library.InvalidPathError, msg=rel):
                library.browse_dir(self.lib, rel, self.photos)

    def test_nul_char_is_business_error(self):
        # NUL 进 Path/os.scandir 会抛 ValueError；必须提前变成可展示的业务错误（HTTP 400）。
        with self.assertRaises(library.InvalidNameError):
            library.browse_dir(self.lib, "人物/\x00x", self.photos)

    def test_pagination(self):
        for i in range(5):
            self.photo("p%d.jpg" % i, ts(2026, 2, 1, i))
        photos = library.scan(self.lib)
        page1 = library.browse_dir(self.lib, "", photos, offset=0, limit=2)
        page2 = library.browse_dir(self.lib, "", photos, offset=2, limit=2)
        self.assertTrue(page1["has_more"])
        self.assertEqual(len(page1["photos"]), 2)
        self.assertTrue(page2["has_more"])
        self.assertEqual(page2["offset"], 2)


class UndoRemapTests(unittest.TestCase):
    def test_remap_prefix_updates_move_and_trash_paths(self):
        st = library.UndoStack()
        st.push({"kind": "move", "src_rel": "人物/2026/a.jpg", "dest_rel": "人物/a.jpg"})
        st.push({"kind": "trash", "items": [{"id": "x", "original_rel": "人物/b.jpg"}]})
        changed = st.remap_prefix("人物", "人像")
        self.assertEqual(changed, 3, "move 的 src/dest + trash 的 original_rel 共 3 个字段")
        self.assertEqual(st._items[0]["src_rel"], "人像/2026/a.jpg")
        self.assertEqual(st._items[0]["dest_rel"], "人像/a.jpg")
        self.assertEqual(st._items[1]["items"][0]["original_rel"], "人像/b.jpg")

    def test_remap_prefix_ignores_other_directories(self):
        st = library.UndoStack()
        st.push({"kind": "move", "src_rel": "a.jpg", "dest_rel": "风景/a.jpg"})
        st.push({"kind": "trash", "items": [{"id": "x", "original_rel": "风景/b.jpg"}]})
        self.assertEqual(st.remap_prefix("人物", "人像"), 0)
        self.assertEqual(st._items[0]["dest_rel"], "风景/a.jpg")
        self.assertEqual(st._items[1]["items"][0]["original_rel"], "风景/b.jpg")

    def test_remap_prefix_updates_move_batch(self):
        st = library.UndoStack()
        st.push({"kind": "move_batch", "items": [
            {"src_rel": "a.jpg", "dest_rel": "人物/a.jpg"},
            {"src_rel": "b.png", "dest_rel": "人物/b.png"}]})
        changed = st.remap_prefix("人物", "人像")
        self.assertEqual(changed, 2)
        self.assertEqual(st._items[0]["items"][0]["dest_rel"], "人像/a.jpg")
        self.assertEqual(st._items[0]["items"][1]["dest_rel"], "人像/b.png")

    def test_remap_photo_updates_move_batch(self):
        st = library.UndoStack()
        st.push({"kind": "move_batch", "items": [
            {"src_rel": "a.jpg", "dest_rel": "人物/a.jpg"},
            {"src_rel": "b.png", "dest_rel": "人物/b.png"}]})
        self.assertEqual(st.remap_photo("人物/a.jpg", "人物/c.jpg"), 1)
        self.assertEqual(st._items[0]["items"][0]["dest_rel"], "人物/c.jpg")
        self.assertEqual(st._items[0]["items"][1]["dest_rel"], "人物/b.png")

    def test_purge_prefix_filters_move_batch(self):
        st = library.UndoStack()
        st.push({"kind": "move_batch", "items": [
            {"src_rel": "a.jpg", "dest_rel": "人物/a.jpg"},
            {"src_rel": "b.png", "dest_rel": "风景/b.png"}]})
        dropped = st.purge_prefix("人物")
        self.assertEqual(dropped, 1)
        self.assertEqual(st.depth(), 1)
        self.assertEqual(st._items[0]["items"],
                         [{"src_rel": "b.png", "dest_rel": "风景/b.png"}])

    def test_remap_paths_drops_degenerate_move_batch(self):
        st = library.UndoStack()
        st.push({"kind": "move_batch", "items": [
            {"src_rel": "a.jpg", "dest_rel": "人物/a.jpg"},
            {"src_rel": "b.png", "dest_rel": "人物/b.png"}]})
        st.remap_paths({"人物/a.jpg": "a.jpg", "人物/b.png": "b (2).png"})
        self.assertEqual(st.depth(), 1)
        self.assertEqual(st._items[0]["items"],
                         [{"src_rel": "b.png", "dest_rel": "b (2).png"}])

    def test_remap_prefix_updates_copy_batch(self):
        st = library.UndoStack()
        st.push({"kind": "copy_batch", "items": [
            {"src_rel": "a.jpg", "dest_rel": "人物/a.jpg"},
            {"src_rel": "b.png", "dest_rel": "人物/b.png"}]})
        changed = st.remap_prefix("人物", "人像")
        self.assertEqual(changed, 2)
        self.assertEqual(st._items[0]["items"][0]["dest_rel"], "人像/a.jpg")

    def test_purge_prefix_drops_copy_only_when_dest_inside(self):
        st = library.UndoStack()
        st.push({"kind": "copy_batch", "items": [
            {"src_rel": "人物/a.jpg", "dest_rel": "风景/a.jpg"},
            {"src_rel": "人物/b.jpg", "dest_rel": "人物/b.jpg"}]})
        dropped = st.purge_prefix("人物")
        self.assertEqual(dropped, 1, "只丢副本落在被删分类里的那条")
        self.assertEqual(st.depth(), 1)
        self.assertEqual(st._items[0]["items"],
                         [{"src_rel": "人物/a.jpg", "dest_rel": "风景/a.jpg"}])

    def test_remap_paths_drops_degenerate_copy_items(self):
        st = library.UndoStack()
        st.push({"kind": "copy_batch", "items": [
            {"src_rel": "a.jpg", "dest_rel": "人物/a.jpg"},
            {"src_rel": "b.png", "dest_rel": "人物/b.png"}]})
        st.remap_paths({"人物/a.jpg": "a.jpg", "人物/b.png": "b (2).png"})
        self.assertEqual(st.depth(), 1)
        self.assertEqual(st._items[0]["items"],
                         [{"src_rel": "b.png", "dest_rel": "b (2).png"}],
                         "副本被平铺回原路径时，撤回条目必须丢弃（否则会删原文件）")

    def test_remap_photo_updates_move_dest_and_trash_origin(self):
        st = library.UndoStack()
        st.push({"kind": "move", "src_rel": "a.jpg", "dest_rel": "人物/a.jpg"})
        st.push({"kind": "trash", "items": [{"id": "t", "original_rel": "人物/a.jpg"}]})
        changed = st.remap_photo("人物/a.jpg", "人物/b.jpg")
        self.assertEqual(changed, 2)
        self.assertEqual(st._items[0]["src_rel"], "a.jpg")
        self.assertEqual(st._items[0]["dest_rel"], "人物/b.jpg")
        self.assertEqual(st._items[1]["items"][0]["original_rel"], "人物/b.jpg")

    def test_remap_paths_follows_flattened_files_and_drops_noop(self):
        st = library.UndoStack()
        st.push({"kind": "move", "src_rel": "a.jpg", "dest_rel": "人物/a.jpg"})
        st.push({"kind": "move", "src_rel": "b.png", "dest_rel": "人物/b.png"})
        st.push({"kind": "trash", "items": [{"id": "t", "original_rel": "人物/c.jpg"}]})
        changed = st.remap_paths({"人物/a.jpg": "a.jpg", "人物/c.jpg": "c (2).jpg"})
        self.assertGreaterEqual(changed, 3)
        self.assertEqual(st.depth(), 2, "移动后起点=终点的空条目要丢掉，避免 Backspace 空转 400")
        self.assertEqual(st._items[0]["dest_rel"], "人物/b.png")
        self.assertEqual(st._items[1]["items"][0]["original_rel"], "c (2).jpg")

    def test_purge_prefix_drops_only_deleted_folder_entries(self):
        st = library.UndoStack()
        st.push({"kind": "move", "src_rel": "a.jpg", "dest_rel": "人物/a.jpg"})
        st.push({"kind": "move", "src_rel": "b.jpg", "dest_rel": "风景/b.jpg"})
        st.push({"kind": "trash", "items": [
            {"id": "1", "original_rel": "人物/c.jpg"},
            {"id": "2", "original_rel": "风景/d.jpg"}]})
        dropped = st.purge_prefix("人物")
        self.assertEqual(dropped, 2)
        self.assertEqual(st.depth(), 2)
        self.assertEqual(st._items[0]["dest_rel"], "风景/b.jpg")
        self.assertEqual(st._items[1]["items"], [{"id": "2", "original_rel": "风景/d.jpg"}])


class PhotoIdTests(Base):
    def test_roundtrip(self):
        p = self.photo("sub/a 1.jpg", ts(2026, 1, 1))
        token = library.photo_id("sub/a 1.jpg")
        self.assertRegex(token, r"^[A-Za-z0-9_-]+$")
        self.assertEqual(library.decode_photo_id(token, self.lib), p.resolve())

    def test_rejects_traversal_tokens(self):
        self.photo("ok.jpg", ts(2026, 1, 1))
        self.photo("outside.jpg", ts(2026, 1, 1), root=self.tmp)
        bad = [
            library.photo_id("../outside.jpg"),
            library.photo_id("a/../../outside.jpg"),
            library.photo_id("/abs.jpg"),
            library.photo_id("C:/Windows/win.ini"),
            library.photo_id("a\\b.jpg"),
            library.photo_id("a//b.jpg"),
            library.photo_id("notes.txt"),
            library.photo_id(".."),
            "not-base64!!",
            "",
        ]
        for token in bad:
            with self.assertRaises(library.InvalidPathError, msg=token):
                library.decode_photo_id(token, self.lib)

    def test_missing_file_is_invalid(self):
        with self.assertRaises(library.InvalidPathError):
            library.decode_photo_id(library.photo_id("missing.jpg"), self.lib)


class TrashTests(Base):
    def setUp(self):
        super().setUp()
        self.base = ts(2026, 7, 1, 12, 0)
        self.trash = library.Trash(self.lib, retention_days=7)

    def test_add_moves_and_indexes(self):
        src = self.photo("a.jpg", self.base, size=32)
        item = self.trash.add(src, now=self.base)
        self.assertFalse(src.exists())
        self.assertTrue((self.trash.files_dir / item["stored_name"]).exists())
        self.assertEqual(item["original_rel"], "a.jpg")
        self.assertEqual(item["deleted_at"], self.base)
        data = json.loads(self.trash.index_path.read_text(encoding="utf-8"))
        self.assertEqual(len(data["items"]), 1)
        self.assertEqual(self.trash.count(), 1)

    def test_index_keeps_original_absolute_path(self):
        src = self.photo("sub/a.jpg", self.base)
        item = self.trash.add(src)
        # 统一 canonical 化，避免 Windows 8.3 短路径（如 RUNNER~1）与长路径比较误报
        self.assertEqual(Path(item["original_path"]).resolve(), src.resolve())

    def test_restore_back_to_original_path(self):
        src = self.photo("sub/a.jpg", self.base)
        item = self.trash.add(src)
        result = self.trash.restore(item["id"])
        self.assertEqual(result["restored_rel"], "sub/a.jpg")
        self.assertTrue(src.exists())
        self.assertEqual(self.trash.count(), 0)

    def test_restore_collision_renames(self):
        src = self.photo("a.jpg", self.base)
        item = self.trash.add(src)
        src.write_bytes(b"new occupant")
        result = self.trash.restore(item["id"])
        self.assertTrue(result["renamed"])
        self.assertEqual(result["restored_rel"], "a (2).jpg")

    def test_restore_unknown_id(self):
        with self.assertRaises(library.TrashError):
            self.trash.restore("nope")

    def test_purge_only_expired(self):
        old = self.photo("old.jpg", self.base - 10 * 86400)
        new = self.photo("new.jpg", self.base - 86400)
        it_old = self.trash.add(old, now=self.base - 10 * 86400)
        it_new = self.trash.add(new, now=self.base - 86400)
        result = self.trash.purge_expired(now=self.base)
        self.assertEqual(result["removed"], [it_old["id"]])
        self.assertEqual(result["kept"], 1)
        self.assertFalse((self.trash.files_dir / it_old["stored_name"]).exists())
        self.assertTrue((self.trash.files_dir / it_new["stored_name"]).exists())

    def test_retention_zero_never_purges(self):
        src = self.photo("old.jpg", self.base - 100 * 86400)
        item = self.trash.add(src, now=self.base - 100 * 86400)
        self.trash.retention_days = 0
        result = self.trash.purge_expired(now=self.base)
        self.assertEqual(result["removed"], [])
        self.assertTrue((self.trash.files_dir / item["stored_name"]).exists())
        listed = self.trash.list_items(now=self.base)[0]
        self.assertFalse(listed["expired"])
        self.assertEqual(listed["expires_label"], "永不自动清理")

    def test_count_expired_for_hypothetical_days(self):
        old = self.photo("old.jpg", self.base)
        new = self.photo("new.jpg", self.base)
        self.trash.add(old, now=self.base - 10 * 86400)
        self.trash.add(new, now=self.base - 1 * 86400)
        self.assertEqual(self.trash.count_expired(7, now=self.base), 1)
        self.assertEqual(self.trash.count_expired(30, now=self.base), 0)
        self.assertEqual(self.trash.count_expired(0, now=self.base), 0)
        # 只读统计，绝不删文件
        self.assertEqual(self.trash.count(), 2)

    def test_reconcile_orphan_file_back_into_index(self):
        self.trash.ensure()
        orphan = self.trash.files_dir / "20200101-000000-9999.jpg"
        orphan.write_bytes(b"orphan")
        self.assertEqual(self.trash.count(), 0)
        result = self.trash.reconcile()
        self.assertEqual(len(result["added"]), 1)
        items = self.trash.list_items(now=self.base)
        self.assertEqual(len(items), 1)
        self.assertTrue(items[0]["orphan"])
        self.assertEqual(items[0]["original_rel"], "")
        restored = self.trash.restore(items[0]["id"])
        self.assertEqual(restored["requested_rel"], "")
        self.assertTrue((self.lib / restored["restored_rel"]).exists())
        self.assertFalse(orphan.exists())
        self.assertEqual(self.trash.count(), 0)

    def test_reconcile_is_idempotent(self):
        self.trash.ensure()
        (self.trash.files_dir / "x1.png").write_bytes(b"x")
        self.trash.reconcile()
        second = self.trash.reconcile()
        self.assertEqual(second["added"], [])
        self.assertEqual(self.trash.count(), 1)

    def test_reconcile_same_stem_different_ext_gets_unique_ids(self):
        self.trash.ensure()
        (self.trash.files_dir / "same.jpg").write_bytes(b"jpg")
        (self.trash.files_dir / "same.png").write_bytes(b"png")
        result = self.trash.reconcile()
        self.assertEqual(len(result["added"]), 2)
        ids = [it["id"] for it in self.trash.items()]
        self.assertEqual(len(ids), 2)
        self.assertEqual(len(set(ids)), 2, "同 stem 不同扩展名不能共用 id")
        self.assertIn("same", ids)
        self.assertTrue(any(i.startswith("orphan-") for i in ids),
                        "撞名时必须生成新 id（secrets.token_hex）")

    def test_reconcile_old_mtime_orphan_not_expired_immediately(self):
        self.trash.ensure()
        old = self.trash.files_dir / "2020-old.jpg"
        old.write_bytes(b"old")
        old_ts = ts(2020, 1, 1)
        os.utime(old, (old_ts, old_ts))
        before = time.time()
        self.trash.reconcile()
        item = self.trash.items()[0]
        self.assertGreaterEqual(item["deleted_at"], before)
        self.assertLess(abs(item["deleted_at"] - time.time()), 60)
        self.assertAlmostEqual(item["original_mtime"], old_ts, delta=2)
        listed = self.trash.list_items()[0]
        self.assertFalse(listed["expired"], "老 mtime 不能让它刚对账就到期")
        result = self.trash.purge_expired()
        self.assertEqual(result["removed"], [])
        self.assertTrue(old.exists())

    def test_list_items_expired_flags(self):
        old = self.photo("old.jpg", self.base)
        new = self.photo("new.jpg", self.base)
        self.trash.add(old, now=self.base - 8 * 86400)
        self.trash.add(new, now=self.base - 86400)
        items = self.trash.list_items(now=self.base)
        self.assertEqual(len(items), 2)
        self.assertTrue(items[0]["expired"] or items[1]["expired"])
        self.assertEqual(sum(1 for it in items if it["expired"]), 1)

    def test_empty_removes_files_and_index(self):
        a = self.photo("a.jpg", self.base)
        b = self.photo("b.jpg", self.base)
        self.trash.add(a)
        self.trash.add(b)
        (self.trash.files_dir / "stray.tmp").write_bytes(b"x")
        result = self.trash.empty()
        self.assertEqual(result["removed"], 2)
        self.assertEqual(list(self.trash.files_dir.iterdir()), [])
        self.assertEqual(self.trash.count(), 0)
        self.assertTrue(self.lib.exists())

    def test_corrupt_index_raises_not_silently_resets(self):
        self.trash.ensure()
        self.trash.index_path.write_text("{not json", encoding="utf-8")
        with self.assertRaises(library.TrashError):
            self.trash.items()

    def test_add_outside_library_rejected(self):
        outside = self.photo("outside.jpg", self.base, root=self.tmp)
        with self.assertRaises(library.InvalidPathError):
            self.trash.add(outside)

    def test_remap_original_prefix_updates_index_and_restore_target(self):
        src = self.photo("人物/a.jpg", self.base)
        item = self.trash.add(src, now=self.base)
        changed = self.trash.remap_original_prefix("人物", "人像")
        self.assertEqual(changed, 1)
        again = self.trash.find(item["id"])
        self.assertEqual(again["original_rel"], "人像/a.jpg")
        self.assertEqual(Path(again["original_path"]).resolve(),
                         (self.lib / "人像" / "a.jpg").resolve())
        result = self.trash.restore(item["id"])
        self.assertEqual(result["restored_rel"], "人像/a.jpg")
        self.assertTrue((self.lib / "人像" / "a.jpg").exists())
        self.assertFalse((self.lib / "人物" / "a.jpg").exists())

    def test_remap_original_prefix_to_root_after_category_delete(self):
        a = self.photo("人物/a.jpg", self.base)
        b = self.photo("人物/sub/b.jpg", self.base)
        it_a = self.trash.add(a, now=self.base)
        it_b = self.trash.add(b, now=self.base)
        changed = self.trash.remap_original_prefix("人物", "")
        self.assertEqual(changed, 2)
        self.assertEqual(self.trash.find(it_a["id"])["original_rel"], "a.jpg")
        self.assertEqual(self.trash.find(it_b["id"])["original_rel"], "sub/b.jpg")
        self.assertEqual(Path(self.trash.find(it_a["id"])["original_path"]).resolve(),
                         (self.lib / "a.jpg").resolve())
        result = self.trash.restore(it_a["id"])
        self.assertEqual(result["restored_rel"], "a.jpg")
        self.assertTrue((self.lib / "a.jpg").exists())
        self.assertFalse((self.lib / "人物" / "a.jpg").exists(), "删除分类后还原不能复活旧目录")

    def test_validate_trash_dir_name(self):
        self.assertEqual(library.validate_trash_dir_name(".trash"), ".trash")
        for bad in ("a/b", "a\\b", "C:", "..", "收藏夹"):
            with self.assertRaises(library.InvalidNameError):
                library.validate_trash_dir_name(bad)

    # ------------------------------------------------------------ P1-3 链接/隐藏属性
    def test_normal_trash_dir_is_not_treated_as_hidden(self):
        self.trash.ensure()
        self.assertTrue(self.trash.path.is_dir())
        self.assertFalse(library.has_hidden_or_system_attr(self.trash.path),
                         "正常新建的 .photo-sorter-trash 不能被误判成隐藏/系统目录")
        src = self.photo("ok.jpg", self.base)
        item = self.trash.add(src)
        self.assertTrue((self.trash.files_dir / item["stored_name"]).exists())

    def test_trash_dir_junction_rejected(self):
        outside = self.tmp / "outside-trash"
        outside.mkdir()
        link = self.lib / library.DEFAULT_TRASH_DIR
        if not make_dir_link(link, outside):
            self.skipTest("当前账户不能创建符号链接/junction")
        try:
            src = self.photo("a.jpg", self.base)
            with self.assertRaises(library.TrashError):
                self.trash.add(src)
            self.assertTrue(src.exists(), "回收站目录是 junction 时绝不能把照片搬出图库")
            self.assertEqual(list(outside.iterdir()), [])
            with self.assertRaises(library.TrashError):
                self.trash.ensure()
            with self.assertRaises(library.TrashError):
                self.trash.empty()
            with self.assertRaises(library.TrashError):
                self.trash.items()
        finally:
            try:
                os.rmdir(link)
            except OSError:
                pass

    def test_trash_files_dir_junction_rejected(self):
        self.trash.ensure()
        outside = self.tmp / "outside-files"
        outside.mkdir()
        self.trash.files_dir.rmdir()
        if not make_dir_link(self.trash.files_dir, outside):
            self.skipTest("当前账户不能创建符号链接/junction")
        try:
            src = self.photo("b.jpg", self.base)
            with self.assertRaises(library.TrashError):
                self.trash.add(src)
            self.assertTrue(src.exists())
            self.assertEqual(list(outside.iterdir()), [])
            with self.assertRaises(library.TrashError):
                self.trash.empty()
        finally:
            try:
                os.rmdir(self.trash.files_dir)
            except OSError:
                pass

    @unittest.skipUnless(os.name == "nt", "Windows 文件属性")
    def test_hidden_trash_dir_allows_load_add_restore_and_count(self):
        """真实图库下 .photo-sorter-trash 与 files/ 带正常 Hidden：必须能正常用。"""
        self.trash.ensure()
        try:
            self.assertTrue(set_windows_attrs(self.trash.path, hidden=True))
            self.assertTrue(set_windows_attrs(self.trash.files_dir, hidden=True))
            self.assertFalse(library.has_system_attr(self.trash.path),
                             "Hidden 不等于 System，不能误判")
            self.assertTrue(library.has_hidden_or_system_attr(self.trash.path))
            # 重新加载（模拟真实带 Hidden 的回收站在启动时被打开）
            trash = library.Trash(self.lib, retention_days=7)
            self.assertEqual(trash.count(), 0)
            self.assertEqual(trash.items(), [])
            src = self.photo("c.jpg", self.base)
            item = trash.add(src, now=self.base)
            self.assertFalse(src.exists())
            self.assertEqual(trash.count(), 1)
            listed = trash.list_items(now=self.base)
            self.assertEqual(len(listed), 1)
            self.assertEqual(listed[0]["id"], item["id"])
            self.assertEqual(trash.count_expired(7, now=self.base), 0)
            restored = trash.restore(item["id"])
            self.assertEqual(restored["restored_rel"], "c.jpg")
            self.assertTrue(src.exists())
            self.assertEqual(trash.count(), 0)
        finally:
            set_windows_attrs(self.trash.path, hidden=False)
            set_windows_attrs(self.trash.files_dir, hidden=False)

    @unittest.skipUnless(os.name == "nt", "Windows 文件属性")
    def test_hidden_trash_files_dir_allows_add_and_restore(self):
        self.trash.ensure()
        try:
            self.assertTrue(set_windows_attrs(self.trash.files_dir, hidden=True))
            self.assertFalse(library.has_system_attr(self.trash.files_dir))
            src = self.photo("d.jpg", self.base)
            item = self.trash.add(src, now=self.base)
            self.assertTrue((self.trash.files_dir / item["stored_name"]).exists())
            self.assertEqual(self.trash.count(), 1)
            restored = self.trash.restore(item["id"])
            self.assertEqual(restored["restored_rel"], "d.jpg")
            self.assertTrue(src.exists())
        finally:
            set_windows_attrs(self.trash.files_dir, hidden=False)

    @unittest.skipUnless(os.name == "nt", "Windows 文件属性")
    def test_system_trash_dir_rejected(self):
        self.trash.ensure()
        try:
            self.assertTrue(set_windows_attrs(self.trash.path, system=True))
            self.assertTrue(library.has_system_attr(self.trash.path))
            src = self.photo("e.jpg", self.base)
            with self.assertRaises(library.TrashError):
                self.trash.add(src)
            self.assertTrue(src.exists())
            with self.assertRaises(library.TrashError):
                self.trash.empty()
            with self.assertRaises(library.TrashError):
                self.trash.items()
        finally:
            set_windows_attrs(self.trash.path, system=False)

    @unittest.skipUnless(os.name == "nt", "Windows 文件属性")
    def test_system_trash_files_dir_rejected(self):
        self.trash.ensure()
        try:
            self.assertTrue(set_windows_attrs(self.trash.files_dir, system=True))
            src = self.photo("f.jpg", self.base)
            with self.assertRaises(library.TrashError):
                self.trash.add(src)
            self.assertTrue(src.exists())
        finally:
            set_windows_attrs(self.trash.files_dir, system=False)

    def test_trash_dir_symlink_rejected(self):
        outside = self.tmp / "outside-symlink-trash"
        outside.mkdir()
        link = self.lib / library.DEFAULT_TRASH_DIR
        try:
            link.symlink_to(outside, target_is_directory=True)
        except (OSError, NotImplementedError):
            self.skipTest("当前账户不能创建符号链接")
        try:
            src = self.photo("g.jpg", self.base)
            with self.assertRaises(library.TrashError):
                self.trash.add(src)
            self.assertTrue(src.exists(), "回收站目录是符号链接时绝不能把照片搬出图库")
            self.assertEqual(list(outside.iterdir()), [])
        finally:
            try:
                link.unlink()
            except OSError:
                pass

    def test_trash_files_dir_symlink_rejected(self):
        self.trash.ensure()
        outside = self.tmp / "outside-symlink-files"
        outside.mkdir()
        self.trash.files_dir.rmdir()
        try:
            self.trash.files_dir.symlink_to(outside, target_is_directory=True)
        except (OSError, NotImplementedError):
            self.skipTest("当前账户不能创建符号链接")
        try:
            src = self.photo("h.jpg", self.base)
            with self.assertRaises(library.TrashError):
                self.trash.add(src)
            self.assertTrue(src.exists())
            self.assertEqual(list(outside.iterdir()), [])
        finally:
            try:
                self.trash.files_dir.unlink()
            except OSError:
                pass

    def test_restore_rejects_junction_in_target_path(self):
        src = self.photo("sub/a.jpg", self.base)
        item = self.trash.add(src, now=self.base)
        self.assertFalse(src.exists())
        sub = self.lib / "sub"
        sub.rmdir()
        outside = self.tmp / "outside-restore"
        outside.mkdir()
        if not make_dir_link(sub, outside):
            self.skipTest("当前账户不能创建符号链接/junction")
        try:
            with self.assertRaises(library.InvalidPathError):
                self.trash.restore(item["id"])
            self.assertTrue((self.trash.files_dir / item["stored_name"]).exists(),
                            "被拦截时文件必须还在回收站里")
            self.assertEqual(list(outside.iterdir()), [])
        finally:
            try:
                os.rmdir(sub)
            except OSError:
                pass
        restored = self.trash.restore(item["id"])
        self.assertEqual(restored["restored_rel"], "sub/a.jpg")
        self.assertTrue((self.lib / "sub" / "a.jpg").exists())

    @unittest.skipUnless(os.name == "nt", "Windows 文件属性")
    def test_restore_rejects_hidden_target_dir(self):
        src = self.photo("隐藏目标/a.jpg", self.base)
        item = self.trash.add(src, now=self.base)
        target_dir = self.lib / "隐藏目标"
        try:
            self.assertTrue(set_windows_attrs(target_dir, hidden=True))
            with self.assertRaises(library.InvalidPathError):
                self.trash.restore(item["id"])
            self.assertTrue((self.trash.files_dir / item["stored_name"]).exists())
        finally:
            set_windows_attrs(target_dir, hidden=False)
        restored = self.trash.restore(item["id"])
        self.assertEqual(restored["restored_rel"], "隐藏目标/a.jpg")

    def test_restore_target_cannot_be_trash_dir(self):
        src = self.photo("a.jpg", self.base)
        item = self.trash.add(src, now=self.base)
        data = json.loads(self.trash.index_path.read_text(encoding="utf-8"))
        data["items"][0]["original_rel"] = library.DEFAULT_TRASH_DIR + "/a.jpg"
        self.trash.index_path.write_text(json.dumps(data, ensure_ascii=False), encoding="utf-8")
        with self.assertRaises(library.InvalidPathError):
            self.trash.restore(item["id"])
        self.assertTrue((self.trash.files_dir / item["stored_name"]).exists())


class UndoTests(unittest.TestCase):
    def test_stack_order_and_limit(self):
        st = library.UndoStack(limit=2)
        st.push({"kind": "move", "n": 1})
        st.push({"kind": "move", "n": 2})
        st.push({"kind": "move", "n": 3})
        self.assertEqual(st.depth(), 2)
        self.assertEqual(st.peek()["n"], 3)
        self.assertEqual(st.pop()["n"], 3)
        self.assertEqual(st.pop()["n"], 2)
        self.assertIsNone(st.pop())
        self.assertEqual(st.depth(), 0)

    def test_clear(self):
        st = library.UndoStack()
        st.push({"kind": "trash"})
        st.clear()
        self.assertEqual(st.depth(), 0)

    def test_update_top_replaces_top_fields_only(self):
        st = library.UndoStack()
        st.push({"kind": "copy_batch", "items": [{"dest_rel": "a.jpg"}]})
        st.update_top(items=[{"dest_rel": "b.jpg"}])
        self.assertEqual(st.peek()["items"], [{"dest_rel": "b.jpg"}])
        st.clear()
        self.assertIsNone(st.update_top(items=[]))


class LibraryCountsTests(Base):
    def test_counts(self):
        self.photo("a.jpg", ts(2026, 1, 1))
        self.photo("b.jpg", ts(2026, 1, 2))
        self.photo("人物/c.jpg", ts(2026, 1, 3))
        cats = preset_cats()
        counts = library.library_counts(library.scan(self.lib), cats, trash_count=4)
        self.assertEqual(counts["total"], 3)
        self.assertEqual(counts["unclassified"], 2)
        self.assertEqual(counts["trash"], 4)
        self.assertEqual(counts["categories"][0]["count"], 1)


class VideoLibraryTests(Base):
    """Item 68：视频格式与统一媒体模型（扫描/投喂/移动/复制/收藏/回收站/撤回）。"""

    def video(self, rel, when=None, data=b"VIDEO-DATA-0123456789", root=None):
        p = Path(root or self.lib) / Path(*str(rel).split("/"))
        p.parent.mkdir(parents=True, exist_ok=True)
        p.write_bytes(data)
        if when is not None:
            os.utime(p, (when, when))
        return p

    def test_media_helpers_and_extensions_case_insensitive(self):
        for ext in (".mp4", ".mov", ".mkv", ".avi", ".webm", ".m4v"):
            self.assertTrue(library.is_video_name("x" + ext))
            self.assertTrue(library.is_video_name("X" + ext.upper()))
            self.assertTrue(library.is_media_name("x" + ext))
            self.assertFalse(library.is_image_name("x" + ext))
            self.assertEqual(library.media_type_for("x" + ext.upper()), "video")
        for ext in (".jpg", ".jpeg", ".png", ".webp", ".gif", ".bmp"):
            self.assertTrue(library.is_image_name("x" + ext))
            self.assertTrue(library.is_media_name("x" + ext))
            self.assertEqual(library.media_type_for("x" + ext), "image")
        self.assertFalse(library.is_media_name("notes.txt"))
        self.assertEqual(library.media_type_for("notes.txt"), "")
        self.assertEqual(library.normalize_media_filter(" VIDEO "), "video")
        self.assertEqual(library.normalize_media_filter("image"), "image")
        self.assertEqual(library.normalize_media_filter("nonsense"), "all")
        self.assertEqual(library.normalize_media_filter(None), "all")

    def test_scan_supports_video_formats_with_media_type(self):
        self.video("a.mp4", ts(2026, 5, 1))
        self.video("sub/B.MOV", ts(2026, 5, 3))
        self.video("c.mkv", ts(2026, 5, 2))
        self.video("d.AVI", ts(2026, 5, 2, 13))
        self.video("e.webm", ts(2026, 5, 4))
        self.video("f.m4v", ts(2026, 5, 5))
        self.photo("g.jpg", ts(2026, 5, 6))
        self.photo("h.png", ts(2026, 5, 7))
        (self.lib / "skip.txt").write_text("x", encoding="utf-8")
        (self.lib / "skip.mp3").write_bytes(b"audio")
        photos = library.scan(self.lib)
        rels = [p.rel for p in photos]
        self.assertEqual(len(rels), 8)
        self.assertIn("sub/B.MOV", rels)
        self.assertNotIn("skip.txt", rels)
        self.assertNotIn("skip.mp3", rels)
        by_rel = {p.rel: p for p in photos}
        self.assertEqual(by_rel["a.mp4"].media_type, "video")
        self.assertEqual(by_rel["sub/B.MOV"].media_type, "video")
        self.assertEqual(by_rel["g.jpg"].media_type, "image")
        self.assertEqual(by_rel["h.png"].media_type, "image")
        d = by_rel["e.webm"].to_dict()
        self.assertEqual(d["media_type"], "video")
        self.assertEqual(d["name"], "e.webm")
        self.assertIn("id", d)

    def test_decode_photo_id_accepts_video_and_rejects_unknown(self):
        self.video("sub/clip.mp4", ts(2026, 5, 1))
        token = library.photo_id("sub/clip.mp4")
        self.assertEqual(library.decode_photo_id(token, self.lib),
                         (self.lib / "sub" / "clip.mp4").resolve())
        for bad in ("notes.txt", "clip.mp3", "../clip.mp4"):
            with self.assertRaises(library.InvalidPathError):
                library.decode_photo_id(library.photo_id(bad), self.lib)

    def test_filter_media_helper(self):
        photos = [
            library.Photo("a.jpg", 1, 1),
            library.Photo("v.mp4", 2, 1),
            library.Photo("b.png", 3, 1),
            library.Photo("w.webm", 4, 1),
        ]
        self.assertEqual([p.rel for p in library.filter_media(photos, "video")],
                         ["v.mp4", "w.webm"])
        self.assertEqual([p.rel for p in library.filter_media(photos, "image")],
                         ["a.jpg", "b.png"])
        self.assertEqual([p.rel for p in library.filter_media(photos, "all")],
                         ["a.jpg", "v.mp4", "b.png", "w.webm"])
        self.assertEqual(len(library.filter_media(photos, "bogus")), 4)

    def test_ingest_video_preserves_name_mtime_format_and_collision(self):
        src_dir = self.tmp / "src"
        src = self.video("演示.MP4", when=ts(2026, 4, 1, 10), root=src_dir,
                         data=b"mp4-real-bytes")
        first = library.ingest_file(self.lib, src)
        self.assertEqual(first["dest_rel"], "未分类/演示.MP4")
        dest = self.lib / "未分类" / "演示.MP4"
        self.assertTrue(dest.is_file())
        self.assertEqual(dest.read_bytes(), b"mp4-real-bytes")
        self.assertAlmostEqual(dest.stat().st_mtime, ts(2026, 4, 1, 10), delta=2)
        second = library.ingest_file(self.lib, src)
        self.assertEqual(second["dest_rel"], "未分类/演示 (2).MP4")
        self.assertTrue(second["renamed"])
        with self.assertRaises(library.InvalidNameError):
            library.ingest_file(self.lib, src, dest_name="bad.txt")

    def test_verify_media_file_video_nonempty_only(self):
        v = self.video("ok.mp4", data=b"x")
        self.assertEqual(library.verify_media_file(v)[0], True)
        empty = self.video("empty.mp4", data=b"")
        ok, why = library.verify_media_file(empty)
        self.assertFalse(ok)
        self.assertIn("视频", why)
        bad_image = self.tmp / "bad.jpg"
        bad_image.write_bytes(b"not an image")
        if library.PIL_AVAILABLE:
            self.assertFalse(library.verify_media_file(bad_image)[0])

    def test_feed_paths_copies_videos_and_skips_non_media(self):
        src_dir = self.tmp / "feed"
        self.video("mp4/a.mp4", when=ts(2026, 4, 1, 1), root=src_dir)
        self.video("mp4/sub/b.mkv", when=ts(2026, 4, 2, 1), root=src_dir)
        self.real_photo("mp4/c.jpg", when=ts(2026, 4, 3, 1), root=src_dir)
        (src_dir / "mp4/note.txt").write_text("no", encoding="utf-8")
        (src_dir / "mp4/empty.webm").write_bytes(b"")
        result = library.feed_paths(self.lib, [str(src_dir / "mp4")])
        names = sorted(x["name"] for x in result["archived"])
        self.assertEqual(names, ["a.mp4", "b.mkv", "c.jpg"])
        self.assertTrue(result["archived_count"] == 3)
        reasons = {Path(s["path"]).name: s["reason"] for s in result["skipped"]}
        self.assertIn("note.txt", reasons)
        self.assertIn("empty.webm", reasons)
        self.assertTrue((self.lib / "未分类" / "a.mp4").is_file())
        self.assertTrue((self.lib / "未分类" / "b.mkv").is_file())
        self.assertAlmostEqual((self.lib / "未分类" / "a.mp4").stat().st_mtime,
                               ts(2026, 4, 1, 1), delta=2)
        # keep_structure 保留视频子目录
        res2 = library.feed_paths(self.lib, [str(src_dir / "mp4")], keep_structure=True)
        self.assertTrue((self.lib / "未分类" / "sub" / "b.mkv").is_file())
        self.assertTrue((self.lib / "未分类" / "a (2).mp4").is_file())
        self.assertEqual(res2["archived_count"], 3)

    def test_move_copy_favorite_video_rules(self):
        self.video("clip.mp4", when=ts(2026, 6, 1), data=b"original-video")
        cats = preset_cats()
        self.video("人物/clip.mp4", when=ts(2026, 6, 2), data=b"existing")
        moved = library.move_to_category(self.lib, "clip.mp4", cats[0])
        self.assertEqual(moved["dest_rel"], "人物/clip (2).mp4")
        self.assertTrue((self.lib / "人物" / "clip (2).mp4").is_file())
        self.assertEqual((self.lib / "人物" / "clip.mp4").read_bytes(), b"existing",
                         "同名不覆盖")
        # 复制到收藏夹与分类
        self.video("raw.mov", when=ts(2026, 6, 3), data=b"raw-video")
        fav = library.copy_to_favorites(self.lib, "raw.mov")
        self.assertEqual(fav["dest_rel"], "收藏夹/raw.mov")
        self.assertEqual((self.lib / "收藏夹" / "raw.mov").read_bytes(), b"raw-video")
        self.assertAlmostEqual((self.lib / "收藏夹" / "raw.mov").stat().st_mtime,
                               (self.lib / "raw.mov").stat().st_mtime, delta=2)
        self.assertTrue((self.lib / "raw.mov").is_file(), "收藏只复制")
        copied = library.copy_to_category(self.lib, "raw.mov", cats[1])
        self.assertEqual(copied["dest_rel"], "风景/raw.mov")
        self.assertTrue((self.lib / "风景" / "raw.mov").is_file())
        self.assertTrue((self.lib / "raw.mov").is_file())

    def test_rename_video_keeps_extension_and_rejects_type_switch(self):
        self.video("clip.mp4", when=ts(2026, 6, 1))
        result = library.rename_photo(self.lib, "clip.mp4", "新视频")
        self.assertEqual(result["rel"], "新视频.mp4")
        self.assertTrue((self.lib / "新视频.mp4").is_file())
        with self.assertRaises(library.InvalidNameError):
            library.rename_photo(self.lib, "新视频.mp4", "改名.jpg")
        with self.assertRaises(library.InvalidNameError):
            library.rename_photo(self.lib, "新视频.mp4", "改名.mkv")
        result2 = library.rename_photo(self.lib, "新视频.mp4", "clip.v1")
        self.assertEqual(result2["name"], "clip.v1.mp4")

    def test_category_usage_counts_video_as_media(self):
        self.video("人物/a.mp4", when=ts(2026, 6, 1))
        self.video("人物/sub/b.webm", when=ts(2026, 6, 2))
        self.photo("人物/c.jpg", when=ts(2026, 6, 3))
        (self.lib / "人物" / "说明.txt").write_text("x", encoding="utf-8")
        usage = library.category_usage(self.lib, preset_cats()[0])
        self.assertEqual(usage["photos"], 3)
        self.assertEqual(usage["media"], 3)
        self.assertEqual(usage["files"], 1)
        self.assertEqual(usage["dirs"], 1)

    def test_trash_video_add_restore_reconcile_and_media_type(self):
        self.video("clip.mp4", when=ts(2026, 6, 1), data=b"vid")
        trash = library.Trash(self.lib)
        item = trash.add(self.lib / "clip.mp4", now=1000.0)
        self.assertEqual(item["media_type"], "video")
        self.assertEqual(item["stored_name"].endswith(".mp4"), True)
        listed = trash.list_items(now=1000.0)[0]
        self.assertEqual(listed["media_type"], "video")
        restored = trash.restore(item["id"])
        self.assertEqual(restored["restored_rel"], "clip.mp4")
        self.assertTrue((self.lib / "clip.mp4").is_file())
        # 对账孤儿视频要能补回索引
        trash.ensure()
        orphan = trash.files_dir / "20200101-000000-9999.webm"
        orphan.write_bytes(b"orphan-video")
        added = trash.reconcile()["added"]
        self.assertEqual(len(added), 1)
        self.assertEqual(trash.find(added[0])["media_type"], "video")
        self.assertEqual(trash.find(added[0])["name"], orphan.name)

    def test_undo_stack_remap_handles_video_paths(self):
        st = library.UndoStack()
        st.push({"kind": "move", "src_rel": "a.mp4", "dest_rel": "人物/a.mp4"})
        st.push({"kind": "trash", "items": [{"id": "t", "original_rel": "人物/v.webm"}]})
        self.assertEqual(st.remap_photo("人物/a.mp4", "人物/b.mp4"), 1)
        self.assertEqual(st._items[0]["dest_rel"], "人物/b.mp4")
        self.assertEqual(st.remap_prefix("人物", "人像"), 2)
        self.assertEqual(st._items[0]["dest_rel"], "人像/b.mp4")
        self.assertEqual(st._items[1]["items"][0]["original_rel"], "人像/v.webm")


if __name__ == "__main__":
    unittest.main(verbosity=2)
