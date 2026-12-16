# -*- coding: utf-8 -*-
"""照片筛选器 · 配置读写（原子写 / 字段校验 / 类目按图库继承）。


存放位置：%LOCALAPPDATA%\\PhotoSorter\\config.json（可用 PHOTO_SORTER_APP_HOME 改）。
设计要点：
  - **类目按图库各存一份**；没配过类目的图库不再盲目沿用别的图库类目（返回空列表），
    由 `AppState.open_library` / 重扫按该图库根目录下真实存在的一级子文件夹自动发现补齐。
  - 配置损坏不静默糊弄：备份成 `config.corrupt-<时间戳>.json`，回默认值并把
    `config_warning` 暴露给界面，让人知道发生过什么。
  - 原子写（临时文件 + os.replace），断电不会留下半个 JSON。
"""
from __future__ import annotations

import copy
import json
import os
import secrets
import time
from pathlib import Path

import library

DEFAULTS = {
    "version": 2,
    "last_library": "",
    "categories": [],                  # 数量不限的分类/快捷槽（0 预设起步）
    "library_categories": {},          # {"C:\\path": [槽位]}
    "category_covers": {},             # 手动指定封面 {"C:\\path": {"分类目录": "相对照片路径"}}
    "classify_breakpoints": {},        # {"C:\\path": {"rel": "上次分类停下的照片相对路径"}}
    "retention_days": 14,              # 0 = 永不自动清理
    "page_size": 60,
    "thumb_width": 320,
    "trash_dir_name": library.DEFAULT_TRASH_DIR,
    "mobile_quick_buttons": [],        # 手机端 5 个快捷分类按钮 [{target,label}]
    "autostart": False,                # 开机自启（Windows 启动项）
    "background_startup": False,       # 后台静默启动（仅托盘驻留不弹窗）
}
MAX_LIBRARY_ENTRIES = 50
MAX_MOBILE_QUICK_BUTTONS = 5

# 快捷键的内置动作目标（不是图库目录）：
#   未分类 = 移入「未分类」文件夹（实体图库互通，可撤回）
#   收藏夹 = 复制一份进「收藏夹」（原照片保留，可撤回）
#   回收站 = 移入内置回收站（可撤回）
#   跳过   = 不动文件，仅跳到下一张（并记录分类断点）
ACTION_PREFIX = "__action:"
ACTION_UNCLASSIFIED = "__action:unclassified"
ACTION_FAVORITE = "__action:favorite"
ACTION_TRASH = "__action:trash"
ACTION_SKIP = "__action:skip"
ACTION_TARGETS = (ACTION_UNCLASSIFIED, ACTION_FAVORITE, ACTION_TRASH, ACTION_SKIP)
ACTION_DEFAULT_NAMES = {
    ACTION_UNCLASSIFIED: "移到未分类",
    ACTION_FAVORITE: "复制到收藏夹",
    ACTION_TRASH: "删除",
    ACTION_SKIP: "跳过",
}


def looks_like_action_target(raw) -> bool:
    """字符串看起来是不是内置动作目标前缀（用于拦截 __action: 拼错/未知动作）。"""
    return isinstance(raw, str) and raw.strip().casefold().startswith(ACTION_PREFIX)


def is_legacy_removed_action(raw) -> bool:
    """历史兼容占位（Item 115 已恢复「跳过」动作，不再有被移除的动作目标）。"""
    return False


def is_action_target(raw) -> bool:
    """是否精确等于当前内置动作目标之一（unclassified / favorite / trash / skip）。"""
    return isinstance(raw, str) and raw.strip() in ACTION_TARGETS


def validate_action_target(raw) -> str:
    """校验内置动作目标：只放行 ACTION_TARGETS，其它 __action:* 一律拒绝。"""
    text = raw.strip() if isinstance(raw, str) else ""
    if text not in ACTION_TARGETS:
        shown = text[:64] if text else (str(raw)[:64] if raw is not None else "（空）")
        raise library.InvalidNameError(
            "未知的内置动作目标：%s（只支持 %s）" % (shown, "、".join(ACTION_TARGETS)))
    return text


def is_system_folder(raw) -> bool:
    """是否是系统实体库的目录名（未分类 / 收藏夹）。"""
    if not isinstance(raw, str):
        return False
    low = raw.strip().casefold()
    return low in (library.UNCLASSIFIED_DIR.casefold(), library.FAVORITES_DIR.casefold())


def canonical_system_folder(raw) -> str:
    """把系统库目录名归一成规范写法；不是系统库返回空串。"""
    text = raw.strip() if isinstance(raw, str) else ""
    if text.casefold() == library.UNCLASSIFIED_DIR.casefold():
        return library.UNCLASSIFIED_DIR
    if text.casefold() == library.FAVORITES_DIR.casefold():
        return library.FAVORITES_DIR
    return ""


def _validate_action_label(raw, fallback: str) -> str:
    label = str(raw or "").strip() or fallback
    if len(label) > 64:
        raise library.InvalidNameError("分类名不能超过 64 个字符：%s" % label[:20])
    if any(ord(ch) < 32 or ch == "\x7f" for ch in label):
        raise library.InvalidNameError("动作名称不能包含控制字符")
    return label


def normalize_categories(raw, trash_dir_name: str = library.DEFAULT_TRASH_DIR) -> list[dict]:
    """规整分类/快捷键槽列表，除普通分类路径外额外放行内置动作目标（trash/favorite）；
    历史遗留的 __action:skip（不分类/跳过）会被兼容忽略过滤。

    行为与 library.normalize_categories 保持一致（旧版 dict 槽位迁移、稳定 id、
    快捷键全局唯一、folder 安全校验、显式空快捷键保持未绑定），只在目标校验处
    对 ACTION_TARGETS 做白名单放行；未知 __action:* 一律拒绝。
    """
    if raw is None:
        return []
    if isinstance(raw, dict):
        if any(str(k) not in library.SLOT_HOTKEYS for k in raw):
            entries = [raw]                       # 单个槽位对象
        else:
            entries = [raw.get(hk) if hk in raw else raw.get(int(hk))
                       for hk in library.SLOT_HOTKEYS]
    elif isinstance(raw, (list, tuple)):
        entries = list(raw)
    else:
        raise library.InvalidNameError("类目配置必须是列表或对象")

    out: list[dict] = []
    used_hotkeys: dict[str, str] = {}
    used_ids: set[str] = set()
    used_folders: dict[str, str] = {}
    for i, entry in enumerate(entries):
        if not isinstance(entry, dict):
            continue
        raw_name = str(entry.get("name") or "").strip()
        raw_folder = str(entry.get("folder") or "").strip() or raw_name
        if not raw_name and not raw_folder:
            continue
        if looks_like_action_target(raw_folder):
            folder = validate_action_target(raw_folder)
            name = _validate_action_label(raw_name, ACTION_DEFAULT_NAMES[folder])
            low_folder = folder.casefold()
            if low_folder in used_folders:
                raise library.InvalidNameError("动作目标重复：%s" % folder)
        else:
            folder = library.validate_target_path(raw_folder, trash_dir_name)
            name = raw_name or library.target_name(folder)
            if len(name) > 64:
                raise library.InvalidNameError("分类名不能超过 64 个字符：%s" % name[:20])
            low_folder = folder.casefold()
            if low_folder in used_folders:
                raise library.InvalidNameError("目录重复：%s" % folder)
        used_folders[low_folder] = folder

        raw_hotkey = str(entry.get("hotkey") or "").strip()
        if raw_hotkey:
            hotkey = library.normalize_hotkey(raw_hotkey)
        elif "hotkey" in entry:
            # 显式不绑快捷键（空串/空值）：保持未绑定，绝不再强配一个
            hotkey = ""
        else:
            # 只有老配置（压根没有 hotkey 字段）才按旧逻辑自动补键，兼容历史数据
            preferred = library.SLOT_HOTKEYS[i] if i < library.CATEGORY_SLOTS else ""
            hotkey = preferred if preferred and preferred.casefold() not in used_hotkeys \
                else library.next_free_hotkey(out)
        if hotkey:
            low_hotkey = hotkey.casefold()
            if low_hotkey in used_hotkeys:
                raise library.InvalidNameError(
                    "快捷键 %s 已被「%s」占用" % (hotkey, used_hotkeys[low_hotkey]))
            used_hotkeys[low_hotkey] = name

        cid = str(entry.get("id") or "").strip()
        if not cid or cid in used_ids:
            cid = secrets.token_hex(8)
            while cid in used_ids:
                cid = secrets.token_hex(8)
        used_ids.add(cid)
        enabled = bool(entry.get("enabled", True)) and bool(name)
        out.append({"id": cid, "hotkey": hotkey, "name": name,
                    "folder": folder, "enabled": enabled})
    return out


def split_categories(categories) -> tuple[list[dict], list[dict]]:
    """拆出内置动作槽位与普通分类路径槽位（内部操作 library 时只看普通槽位）。"""
    actions, regular = [], []
    for c in categories or []:
        if isinstance(c, dict) and is_action_target(c.get("folder")):
            actions.append(c)
        else:
            regular.append(c)
    return actions, regular


def merge_categories(original, regular_updated) -> list[dict]:
    """把更新后的普通槽位按 id 合并回原顺序，动作槽位原样保留。

    普通槽位被 drop/删除时直接丢弃；更新后的普通槽位若没有原始位置则追加到末尾。
    """
    updated = list(regular_updated or [])
    by_id = {}
    by_folder = {}
    for c in updated:
        if not isinstance(c, dict):
            continue
        cid = str(c.get("id") or "").strip()
        if cid:
            by_id[cid] = c
        folder = str(c.get("folder") or "").strip().casefold()
        if folder:
            by_folder[folder] = c
    out: list[dict] = []
    used_ids: set[int] = set()
    for c in original or []:
        if isinstance(c, dict) and is_action_target(c.get("folder")):
            out.append(c)
            continue
        matched = None
        if isinstance(c, dict):
            cid = str(c.get("id") or "").strip()
            if cid and cid in by_id:
                matched = by_id[cid]
            else:
                matched = by_folder.get(str(c.get("folder") or "").strip().casefold())
        if matched is not None and id(matched) not in used_ids:
            out.append(matched)
            used_ids.add(id(matched))
    for c in updated:
        if id(c) not in used_ids:
            out.append(c)
            used_ids.add(id(c))
    return out


def add_category(categories, name, trash_dir_name: str = library.DEFAULT_TRASH_DIR,
                 hotkey=None) -> tuple[list[dict], dict]:
    """添加顶级分类（动作槽位保留，快捷键查重时一并算上）。"""
    cleaned = normalize_categories(categories, trash_dir_name)
    text = library.validate_folder_name(name, trash_dir_name)
    for c in cleaned:
        if str(c.get("name") or "").casefold() == text.casefold():
            raise library.InvalidNameError("已经有同名分类：%s" % c["name"])
        if str(c.get("folder") or "").casefold() == text.casefold():
            raise library.InvalidNameError("已经有分类使用文件夹「%s」" % c["folder"])
    hk = library.normalize_hotkey(hotkey) if hotkey else library.next_free_hotkey(cleaned)
    if any(str(c.get("hotkey") or "").casefold() == hk.casefold() for c in cleaned):
        raise library.InvalidNameError("快捷键 %s 已经被别的分类占用" % hk)
    cat = {"id": secrets.token_hex(8), "hotkey": hk, "name": text,
           "folder": text, "enabled": True}
    cleaned.append(cat)
    return cleaned, cat


def rename_category(categories, key, new_name, root=None,
                    trash_dir_name: str = library.DEFAULT_TRASH_DIR) -> tuple[list[dict], dict]:
    """重命名分类/槽位；动作槽位只改显示名，不动磁盘也不改动作目标。"""
    cleaned = normalize_categories(categories, trash_dir_name)
    cat = library.find_category(cleaned, key)
    if cat is None or not cat.get("name"):
        raise library.InvalidNameError("槽位 %s 还没有分类，先添加分类" % (key or "?"))
    if is_action_target(cat.get("folder")):
        label = str(new_name or "").strip()
        if not label:
            raise library.InvalidNameError("分类名不能为空")
        label = _validate_action_label(label, cat["name"])
        for other in cleaned:
            if other is cat:
                continue
            if str(other.get("name") or "").casefold() == label.casefold():
                raise library.InvalidNameError("已经有同名分类：%s" % other["name"])
        old_name = cat["name"]
        cat["name"] = label
        return cleaned, {
            "id": cat.get("id"), "hotkey": cat["hotkey"],
            "old_name": old_name, "name": label,
            "old_folder": cat["folder"], "folder": cat["folder"],
            "folder_changed": False, "enabled": cat["enabled"],
        }
    _actions, regular = split_categories(cleaned)
    updated, detail = library.rename_category(
        regular, key, new_name, root=root, trash_dir_name=trash_dir_name)
    return merge_categories(cleaned, updated), detail


def remove_category(categories, key,
                    trash_dir_name: str = library.DEFAULT_TRASH_DIR) -> tuple[list[dict], dict]:
    """只移除配置里的一个分类/动作快捷槽（不碰磁盘）。"""
    cleaned = normalize_categories(categories, trash_dir_name)
    cat = library.find_category(cleaned, key)
    if cat is None:
        raise library.InvalidNameError("没有这个分类/快捷键：%s" % (key or "?"))
    return [c for c in cleaned if c is not cat], dict(cat)


def remap_slot_prefix(categories, old_prefix: str, new_prefix: str,
                      trash_dir_name: str = library.DEFAULT_TRASH_DIR) -> tuple[list[dict], int]:
    """分类/子图库路径改名或移动时同步快捷槽路径；动作槽位不参与路径重映射。"""
    cleaned = normalize_categories(categories, trash_dir_name)
    _actions, regular = split_categories(cleaned)
    updated, changed = library.remap_slot_prefix(
        regular, old_prefix, new_prefix, trash_dir_name)
    return merge_categories(cleaned, updated), changed


def drop_slots_under(categories, prefix: str,
                     trash_dir_name: str = library.DEFAULT_TRASH_DIR) -> tuple[list[dict], list[dict]]:
    """删除目录前移除指向它（含子路径）的快捷槽；动作槽位永远保留。"""
    cleaned = normalize_categories(categories, trash_dir_name)
    _actions, regular = split_categories(cleaned)
    updated, dropped = library.drop_slots_under(regular, prefix, trash_dir_name)
    return merge_categories(cleaned, updated), dropped


def validate_mobile_quick_buttons(raw,
                                  trash_dir_name: str = library.DEFAULT_TRASH_DIR) -> list[dict]:
    """校验手机端快捷分类按钮列表：最多 5 个。

    兼容两种入参格式：
      1) 前端契约格式 ``{key: "1".."5", target}``：保留 key 回显；target 为空串表示该键
         未绑定（保留占位，不能被丢弃导致后面的键错位）。
      2) 旧接口格式 ``{target, label}``（无 key）：输出仍为 ``{target, label}``，
         target 必须是非空合法目标。
    """
    if raw is None:
        return []
    if not isinstance(raw, (list, tuple)):
        raise ConfigError("mobile_quick_buttons 必须是数组")
    if len(raw) > MAX_MOBILE_QUICK_BUTTONS:
        raise ConfigError("手机快捷按钮最多 %d 个" % MAX_MOBILE_QUICK_BUTTONS)
    out: list[dict] = []
    used_keys: set[str] = set()
    for idx, item in enumerate(raw, 1):
        if not isinstance(item, dict):
            raise ConfigError("第 %d 个手机快捷按钮必须是对象 {key, target} 或 {target, label}" % idx)
        raw_key = item.get("key")
        key = None
        if raw_key is not None:
            if isinstance(raw_key, bool) or not isinstance(raw_key, (str, int)):
                raise ConfigError("第 %d 个手机快捷按钮 key 必须是 1~5 的字符串" % idx)
            key = str(raw_key).strip()
            if len(key) != 1 or key not in "12345":
                raise ConfigError("第 %d 个手机快捷按钮 key 必须是 1~5：%s" % (idx, key[:8]))
            if key in used_keys:
                raise ConfigError("第 %d 个手机快捷按钮 key 重复：%s" % (idx, key))
            used_keys.add(key)
        raw_target = item.get("target")
        if raw_target is None and key is not None:
            raw_target = ""                      # 带 key 的未绑定按钮允许缺省 target
        if not isinstance(raw_target, str):
            raise ConfigError("第 %d 个手机快捷按钮缺少 target" % idx)
        target_text = raw_target.strip()
        raw_label = item.get("label")
        if raw_label is not None and not isinstance(raw_label, str):
            raise ConfigError("第 %d 个手机快捷按钮 label 必须是字符串" % idx)
        if not target_text:
            if key is None:
                raise ConfigError("第 %d 个手机快捷按钮缺少 target" % idx)
            label = str(raw_label or "").strip()
            if len(label) > 64:
                raise ConfigError("第 %d 个手机快捷按钮 label 不能超过 64 个字符" % idx)
            if any(ord(ch) < 32 or ch == "\x7f" for ch in label):
                raise ConfigError("第 %d 个手机快捷按钮 label 不能包含控制字符" % idx)
            out.append({"key": key, "target": "", "label": label})
            continue
        try:
            if looks_like_action_target(target_text):
                target = validate_action_target(target_text)
                default_label = ACTION_DEFAULT_NAMES[target]
            elif is_system_folder(target_text):
                target = canonical_system_folder(target_text)
                default_label = target
            else:
                target = library.validate_target_path(target_text, trash_dir_name)
                default_label = library.target_name(target)
        except (library.InvalidNameError, library.InvalidPathError) as e:
            raise ConfigError("第 %d 个手机快捷按钮 target 非法：%s" % (idx, e))
        label = str(raw_label or "").strip() or default_label
        if len(label) > 64:
            raise ConfigError("第 %d 个手机快捷按钮 label 不能超过 64 个字符" % idx)
        if any(ord(ch) < 32 or ch == "\x7f" for ch in label):
            raise ConfigError("第 %d 个手机快捷按钮 label 不能包含控制字符" % idx)
        entry = {"target": target, "label": label}
        if key is not None:
            entry = {"key": key, **entry}
        out.append(entry)
    return out


class ConfigError(Exception):
    pass


def library_key(root) -> str:
    return os.path.normcase(str(Path(root).resolve()))


def _norm_retention(v) -> int:
    try:
        days = int(v)
    except (TypeError, ValueError):
        raise ConfigError("自动清理天数必须是整数")
    if days < 0 or days > 3650:
        raise ConfigError("自动清理天数必须在 0~3650 之间（0 = 永不清理）")
    return days


def validate_retention(v) -> int:
    """公开校验入口（服务端预览“改成 N 天后到期多少张”时复用）。"""
    return _norm_retention(v)


def _norm_page_size(v) -> int:
    try:
        n = int(v)
    except (TypeError, ValueError):
        raise ConfigError("每页张数必须是整数")
    if n < 12 or n > 300:
        raise ConfigError("每页张数必须在 12~300 之间")
    return n


def _norm_thumb_width(v) -> int:
    try:
        n = int(v)
    except (TypeError, ValueError):
        raise ConfigError("缩略图宽度必须是整数")
    if n < 160 or n > 640:
        raise ConfigError("缩略图宽度必须在 160~640 之间")
    return n


class Config:
    """配置对象：load 时做规整，save 时原子落盘。"""

    def __init__(self, path, data: dict | None = None, warning: str = ""):
        self.path = Path(path)
        self.data = self.normalize(data or self.defaults())
        self.warning = warning
        self._recovered_from = ""

    # ---------------------------------------------------------------- 读写
    @staticmethod
    def defaults() -> dict:
        return copy.deepcopy(DEFAULTS)

    @staticmethod
    def normalize(raw: dict) -> dict:
        if not isinstance(raw, dict):
            raise ConfigError("配置根节点必须是对象")
        out = Config.defaults()
        out["version"] = 2
        trash_name = library.validate_trash_dir_name(raw.get("trash_dir_name") or out["trash_dir_name"])
        out["trash_dir_name"] = trash_name
        out["retention_days"] = _norm_retention(raw.get("retention_days", out["retention_days"]))
        out["page_size"] = _norm_page_size(raw.get("page_size", out["page_size"]))
        out["thumb_width"] = _norm_thumb_width(raw.get("thumb_width", out["thumb_width"]))
        last = str(raw.get("last_library") or "").strip()
        out["last_library"] = last
        out["categories"] = normalize_categories(raw.get("categories"), trash_name)
        out["mobile_quick_buttons"] = validate_mobile_quick_buttons(
            raw.get("mobile_quick_buttons"), trash_name)
        out["autostart"] = bool(raw.get("autostart", False))
        out["background_startup"] = bool(raw.get("background_startup", False))
        breaks = raw.get("classify_breakpoints") or {}
        clean_breaks: dict[str, dict] = {}
        if isinstance(breaks, dict):
            for key, val in breaks.items():
                if not isinstance(key, str) or not key.strip():
                    continue
                rel = ""
                if isinstance(val, dict):
                    rel = str(val.get("rel") or "").strip()
                elif isinstance(val, str):
                    rel = val.strip()
                if not rel or len(rel) > 1024 or "\\" in rel or "\x00" in rel:
                    continue
                if rel.startswith("/") or ":" in rel or ".." in rel.split("/"):
                    continue
                clean_breaks[key] = {"rel": rel}
                if len(clean_breaks) >= MAX_LIBRARY_ENTRIES:
                    break
        out["classify_breakpoints"] = clean_breaks

        libs = raw.get("library_categories") or {}
        if not isinstance(libs, dict):
            raise ConfigError("library_categories 必须是对象")
        cleaned: dict[str, list] = {}
        for key, cats in libs.items():
            if not isinstance(key, str) or not key.strip():
                continue
            try:
                cleaned[key] = normalize_categories(cats, trash_name)
            except library.InvalidNameError:
                continue          # 单个图库的类目坏了不拖垮整份配置
            if len(cleaned) >= MAX_LIBRARY_ENTRIES:
                break
        out["library_categories"] = cleaned
        covers = raw.get("category_covers") or {}
        if not isinstance(covers, dict):
            raise ConfigError("category_covers 必须是对象")
        cleaned_covers: dict[str, dict] = {}
        for key, mapping in covers.items():
            if not isinstance(key, str) or not key.strip() or not isinstance(mapping, dict):
                continue
            book: dict[str, str] = {}
            for folder, rel in mapping.items():
                f = str(folder or "").strip().replace("\\", "/").strip("/")
                r = str(rel or "").strip().replace("\\", "/")
                if not f or not r or len(f) > 400 or len(r) > 1024:
                    continue
                try:
                    f = library.validate_target_path(f, trash_name)
                except (library.InvalidNameError, library.InvalidPathError):
                    continue
                if r.startswith("/") or ":" in r or "\x00" in r or ".." in r.split("/"):
                    continue
                if not library.is_media_name(r):
                    continue
                book[f] = r
            if book:
                cleaned_covers[key] = book
            if len(cleaned_covers) >= MAX_LIBRARY_ENTRIES:
                break
        out["category_covers"] = cleaned_covers
        return out

    @staticmethod
    def _needs_slot_migration(raw: dict) -> bool:
        """老配置（version < 2）或缺少稳定 id 的配置，加载后要落盘。"""
        if not isinstance(raw, dict):
            return False
        try:
            version = int(raw.get("version") or 1)
        except (TypeError, ValueError):
            version = 1
        if version < 2:
            return True

        def missing_id(payload):
            if isinstance(payload, dict):
                if any(str(k) not in library.SLOT_HOTKEYS for k in payload):
                    entries = [payload]
                else:
                    entries = list(payload.values())
            elif isinstance(payload, (list, tuple)):
                entries = list(payload)
            else:
                return False
            for entry in entries:
                if isinstance(entry, dict) and (entry.get("name") or entry.get("folder")) \
                        and not str(entry.get("id") or "").strip():
                    return True
            return False

        if missing_id(raw.get("categories")):
            return True
        libs = raw.get("library_categories")
        if isinstance(libs, dict):
            return any(missing_id(v) for v in libs.values())
        return False

    @staticmethod
    def _drop_legacy_presets(raw):
        """只对 version < 2 的旧配置清掉整套旧版 9 个预设（新版配置绝不误清）。"""
        if not isinstance(raw, dict):
            return raw, False
        try:
            version = int(raw.get("version") or 1)
        except (TypeError, ValueError):
            version = 1
        if version >= 2:
            return raw, False
        data = dict(raw)
        changed = False
        cats, cats_changed = library.drop_legacy_preset_slots(data.get("categories"))
        if cats_changed:
            data["categories"] = cats
            changed = True
        libs = data.get("library_categories")
        if isinstance(libs, dict):
            cleaned = {}
            for key, value in libs.items():
                fixed, touched = library.drop_legacy_preset_slots(value)
                cleaned[key] = fixed
                if touched:
                    changed = True
            data["library_categories"] = cleaned
        return data, changed

    @staticmethod
    def _repair_reserved_names(raw):
        """`收藏夹` / `未分类` 是保留目录；旧配置里若有同名分类，温和改名而不是整份重置。

        返回 (修复后的 raw, 是否有改动)。只动保留名冲突的字段，其它分类原样保留；
        冲突分类改名为 `收藏夹-旧` / `未分类-旧`（与现有名字/目录都不撞）。
        多级子图库路径里任何一段撞保留名，也只替换那一段。
        """
        if not isinstance(raw, dict):
            return raw, False
        data = dict(raw)
        changed = False
        reserved = {n.casefold() for n in library.RESERVED_TOP_DIRS}
        trash = str(data.get("trash_dir_name") or "").strip()
        if trash.casefold() in reserved:
            data["trash_dir_name"] = library.DEFAULT_TRASH_DIR
            changed = True

        def repair_categories(raw_cats):
            if raw_cats is None:
                return raw_cats, False
            if isinstance(raw_cats, dict):
                if any(str(k) not in library.SLOT_HOTKEYS for k in raw_cats):
                    return raw_cats, False
                entries = [raw_cats.get(hk) if hk in raw_cats else raw_cats.get(int(hk))
                           for hk in library.SLOT_HOTKEYS]
            elif isinstance(raw_cats, (list, tuple)):
                entries = list(raw_cats)
            else:
                return raw_cats, False

            used = set()
            for entry in entries:
                if not isinstance(entry, dict):
                    continue
                name = str(entry.get("name") or "").strip().casefold()
                folder = str(entry.get("folder") or "").strip().casefold()
                if name:
                    used.add(name)
                if folder:
                    used.add(folder)

            def unique(base: str) -> str:
                candidate = base
                n = 2
                while candidate.casefold() in used:
                    candidate = "%s%d" % (base, n)
                    n += 1
                used.add(candidate.casefold())
                return candidate

            fixed = []
            touched = False
            for entry in entries:
                if not isinstance(entry, dict):
                    fixed.append(entry)
                    continue
                item = dict(entry)
                name = str(item.get("name") or "").strip()
                folder = str(item.get("folder") or "").strip() or name
                name_reserved = name.casefold() in reserved
                parts = folder.replace("\\", "/").split("/")
                folder_hit = any(p.casefold() in reserved for p in parts)
                if not name_reserved and not folder_hit:
                    fixed.append(item)
                    continue
                if name_reserved:
                    item["name"] = unique("%s-旧" % name)
                if folder_hit:
                    new_parts = []
                    for part in parts:
                        if part.casefold() in reserved:
                            new_parts.append(unique("%s-旧" % part))
                        else:
                            new_parts.append(part)
                    item["folder"] = "/".join(new_parts)
                fixed.append(item)
                touched = True
            return fixed, touched

        cats, cats_changed = repair_categories(data.get("categories"))
        if cats_changed:
            data["categories"] = cats
            changed = True
        libs = data.get("library_categories")
        if isinstance(libs, dict):
            cleaned = {}
            for key, value in libs.items():
                fixed, touched = repair_categories(value)
                cleaned[key] = fixed
                if touched:
                    changed = True
            data["library_categories"] = cleaned
        return data, changed

    @classmethod
    def load(cls, path) -> "Config":
        path = Path(path)
        if not path.exists():
            return cls(path)
        try:
            raw = json.loads(path.read_text(encoding="utf-8") or "{}")
            raw, reserved_fixed = cls._repair_reserved_names(raw)
            raw, legacy_reset = cls._drop_legacy_presets(raw)
            cfg = cls(path, raw)
            if reserved_fixed or legacy_reset or cls._needs_slot_migration(raw):
                try:
                    cfg.save()                  # 补 0 号槽位 / 清旧预设 / 修保留名，只写一次
                except OSError:
                    pass                        # 写不了也不影响本次运行
            return cfg
        except (OSError, UnicodeDecodeError, json.JSONDecodeError, ConfigError,
                library.InvalidNameError, library.InvalidPathError) as e:
            backup = path.with_name("config.corrupt-%s.json" % time.strftime("%Y%m%d-%H%M%S"))
            try:
                os.replace(path, backup)
            except OSError:
                backup = None
            cfg = cls(path)
            cfg.warning = "配置文件损坏，已备份为 %s 并回到默认值：%s" % (
                backup.name if backup else "（备份失败）", e)
            return cfg

    def save(self) -> None:
        self.path.parent.mkdir(parents=True, exist_ok=True)
        tmp = self.path.with_name(self.path.name + ".tmp")
        tmp.write_text(json.dumps(self.data, ensure_ascii=False, indent=2), encoding="utf-8")
        os.replace(tmp, self.path)

    # ---------------------------------------------------------------- 取值
    def get(self, key, default=None):
        return self.data.get(key, default)

    @property
    def retention_days(self) -> int:
        return int(self.data["retention_days"])

    @property
    def page_size(self) -> int:
        return int(self.data["page_size"])

    @property
    def thumb_width(self) -> int:
        return int(self.data["thumb_width"])

    @property
    def trash_dir_name(self) -> str:
        return str(self.data["trash_dir_name"])

    # ---------------------------------------------------------------- 图库 & 类目
    def categories_for(self, root) -> list[dict]:
        """该图库生效的类目：有专属配置用专属；没配过的新图库返回空列表。

        不沿用上一个图库的类目（每个图库的文件夹结构不同）：`open_library` / 重扫会按
        磁盘一级子文件夹自动发现补齐。`root=None` 仍返回全局「上一次配置」供无图库时使用。
        """
        if not root:
            return self.data["categories"]
        entry = self.data["library_categories"].get(library_key(root))
        if entry is not None:
            return entry
        return []

    def set_categories(self, root, categories: list[dict], persist: bool = True) -> list[dict]:
        cats = normalize_categories(categories, self.trash_dir_name)
        self.data["categories"] = cats                       # 全局 = 上一次配置
        if root:
            libs = self.data["library_categories"]
            libs[library_key(root)] = cats
            while len(libs) > MAX_LIBRARY_ENTRIES:
                libs.pop(next(iter(libs)))                   # 丢最久没动过的一条
        if persist:
            self.save()
        return cats

    def category_covers_for(self, root) -> dict:
        """该图库的手动封面映射 {分类目录: 相对照片路径}（返回副本）。"""
        if not root:
            return {}
        table = self.data.get("category_covers") or {}
        book = table.get(library_key(root)) if isinstance(table, dict) else None
        return dict(book) if isinstance(book, dict) else {}

    def set_category_cover(self, root, folder, rel, persist: bool = True) -> dict:
        """持久化指定分类的手动封面（rel 为空表示清除该分类手动封面）。"""
        if not root:
            raise ConfigError("没有打开图库，无法保存封面")
        folder_text = str(folder or "").strip().replace("\\", "/").strip("/")
        if not folder_text:
            raise ConfigError("分类目录不能为空")
        rel_text = str(rel or "").strip().replace("\\", "/")
        key = library_key(root)
        table = self.data.setdefault("category_covers", {})
        if not isinstance(table, dict):
            table = {}
            self.data["category_covers"] = table
        book = dict(table.get(key) or {}) if isinstance(table.get(key), dict) else {}
        for old_key in list(book):
            if str(old_key or "").strip().strip("/").casefold() == folder_text.casefold():
                book.pop(old_key, None)
        if rel_text:
            book[folder_text] = rel_text
        if book:
            table[key] = book
        else:
            table.pop(key, None)
        while len(table) > MAX_LIBRARY_ENTRIES:
            table.pop(next(iter(table)))
        if persist:
            self.save()
        return dict(book)

    @property
    def mobile_quick_buttons(self) -> list[dict]:
        return copy.deepcopy(self.data.get("mobile_quick_buttons") or [])

    def set_mobile_quick_buttons(self, raw, persist: bool = True) -> list[dict]:
        buttons = validate_mobile_quick_buttons(raw, self.trash_dir_name)
        self.data["mobile_quick_buttons"] = buttons
        if persist:
            self.save()
        return copy.deepcopy(buttons)

    def set_last_library(self, root, persist: bool = True) -> None:
        self.data["last_library"] = str(Path(root).resolve())
        if persist:
            self.save()

    # ---------------------------------------------------------------- 分类断点
    def get_breakpoint(self, root) -> dict:
        """取当前图库上次分类停下的位置：{"rel": "相对路径"} 或空字典。"""
        if not root:
            return {}
        entry = (self.data.get("classify_breakpoints") or {}).get(library_key(root))
        if isinstance(entry, dict) and str(entry.get("rel") or "").strip():
            return {"rel": str(entry["rel"]).strip()}
        return {}

    def set_breakpoint(self, root, rel, persist: bool = True) -> dict:
        if not root:
            return {}
        text = str(rel or "").strip()
        if not text:
            return self.clear_breakpoint(root, persist=persist)
        if len(text) > 1024 or "\\" in text or "\x00" in text or text.startswith("/") \
                or ":" in text or ".." in text.split("/"):
            raise ConfigError("分类断点路径非法")
        table = self.data.setdefault("classify_breakpoints", {})
        table[library_key(root)] = {"rel": text}
        if len(table) > MAX_LIBRARY_ENTRIES:
            while len(table) > MAX_LIBRARY_ENTRIES:
                table.pop(next(iter(table)))
        if persist:
            self.save()
        return {"rel": text}

    def clear_breakpoint(self, root, persist: bool = True) -> dict:
        if root:
            table = self.data.get("classify_breakpoints") or {}
            if library_key(root) in table:
                table.pop(library_key(root), None)
                if persist:
                    self.save()
        return {}

    def remap_photo_paths(self, root, old_rel, new_rel, persist: bool = True) -> dict:
        """照片重命名后同步该图库的手动封面与分类断点里的旧相对路径。

        只改 exact match 的旧 rel（分类封面映射值 + 当前图库断点 rel），其余条目原样保留。
        """
        def norm(value):
            return str(value or "").strip().replace("\\", "/").lstrip("/")

        old = norm(old_rel)
        new = norm(new_rel)
        out = {"covers": 0, "breakpoint": False}
        if not root or not old or not new or old == new:
            return out
        key = library_key(root)
        changed = False
        table = self.data.get("category_covers")
        if isinstance(table, dict):
            book = table.get(key)
            if isinstance(book, dict):
                for folder in list(book.keys()):
                    if norm(book.get(folder)) == old:
                        book[folder] = new
                        out["covers"] += 1
                        changed = True
        breaks = self.data.get("classify_breakpoints")
        if isinstance(breaks, dict):
            entry = breaks.get(key)
            if isinstance(entry, dict) and norm(entry.get("rel")) == old:
                entry["rel"] = new
                out["breakpoint"] = True
                changed = True
        if changed and persist:
            self.save()
        return out

    def update_settings(self, *, retention_days=None, page_size=None, thumb_width=None,
                        autostart=None, background_startup=None,
                        persist: bool = True) -> dict:
        # 先把所有传入字段校验成局部值：任何一个非法都在改内存/落盘前抛错，杜绝半写入。
        changes = {}
        if retention_days is not None:
            changes["retention_days"] = _norm_retention(retention_days)
        if page_size is not None:
            changes["page_size"] = _norm_page_size(page_size)
        if thumb_width is not None:
            changes["thumb_width"] = _norm_thumb_width(thumb_width)
        if autostart is not None:
            changes["autostart"] = bool(autostart)
        if background_startup is not None:
            changes["background_startup"] = bool(background_startup)
        self.data.update(changes)
        if persist:
            self.save()
        return self.settings()

    def settings(self) -> dict:
        return {
            "retention_days": self.retention_days,
            "page_size": self.page_size,
            "thumb_width": self.thumb_width,
            "trash_dir_name": self.trash_dir_name,
            "autostart": bool(self.data.get("autostart", False)),
            "background_startup": bool(self.data.get("background_startup", False)),
        }
