# -*- coding: utf-8 -*-
"""照片筛选器 · 业务核心（扫描 / 时间线 / 未分类 / 类目 / 移动防覆盖 / 回收站 / 撤回）。


三条硬规则（用户逻辑图）：
  1. **时间相册只读**：按文件最后修改时间 mtime 倒序、按「年-月-日」分组，
     全库预览，绝不移动/改名/改内容。
  2. **分拣只移动、永不覆盖**：1~9、0 归到 10 个类目子目录，同名自动 `xxx (2).jpg`。
  3. **删除 = 进内置回收站**：`<图库>/.photo-sorter-trash`，index.json 记原路径与
     删除时间；只有到期清理或用户手动清空才会真正落盘删除。

安全边界：
  - 所有对外来的图片 id 一律解码后 `resolve()` 再校验仍在图库根内（防 `..`、
    盘符、UNC、NTFS 数据流、符号链接/ junction 逃逸）。
  - 类目文件夹名严格校验（单段、无保留字符、非设备名、不以 . 开头），
    避免把照片移到图库外或写进回收站。
"""
from __future__ import annotations

import base64
import binascii
import hashlib
import json
import math
import os
import secrets
import shutil
import sqlite3
import stat as stat_mod
import struct
import threading
import time
from collections import Counter, OrderedDict
from dataclasses import dataclass
from datetime import datetime
from pathlib import Path, PurePosixPath
from typing import Iterable, Sequence

try:                                            # 有 Pillow 就做真损坏校验/缩略图
    from PIL import Image as _PILImage
    PIL_AVAILABLE = True
except Exception:                               # noqa: BLE001
    _PILImage = None
    PIL_AVAILABLE = False

# 用户要求的常用图片格式（其余格式不列也不动）
IMAGE_EXTS = frozenset({".jpg", ".jpeg", ".png", ".webp", ".gif", ".bmp"})
# 2026-12-14 Item 68：常见视频格式与图片一视同仁（大小写不敏感）
VIDEO_EXTS = frozenset({".mp4", ".mov", ".mkv", ".avi", ".webm", ".m4v"})
MEDIA_EXTS = IMAGE_EXTS | VIDEO_EXTS
DEFAULT_TRASH_DIR = ".photo-sorter-trash"
FAVORITES_DIR = "收藏夹"          # 固定保留目录：收藏 = 复制进来，原图留在原地
UNCLASSIFIED_DIR = "未分类"       # 固定保留目录：投喂的照片默认复制进这里
# 图库根下这两个名字永远不是普通分类：不可新建、不可重命名、不可删除。
RESERVED_TOP_DIRS = frozenset({FAVORITES_DIR, UNCLASSIFIED_DIR})
TRASH_INDEX_NAME = "index.json"
WEEKDAYS = ("周一", "周二", "周三", "周四", "周五", "周六", "周日")
RESERVED_NAMES = frozenset(
    {"CON", "PRN", "AUX", "NUL"}
    | {"COM%d" % i for i in range(1, 10)}
    | {"LPT%d" % i for i in range(1, 10)}
)
SKIP_DIR_NAMES = frozenset({"$RECYCLE.BIN", "System Volume Information", "__pycache__"})


class PhotoSorterError(Exception):
    """业务错误基类：消息直接可展示给用户。"""


class InvalidPathError(PhotoSorterError):
    """路径/图片 id 不合规（含路径穿越尝试）。"""


class InvalidNameError(PhotoSorterError):
    """类目名 / 文件夹名不合规。"""


class TrashError(PhotoSorterError):
    """回收站索引或文件异常。"""


# --------------------------------------------------------------------------- 基础工具
def is_image_name(name: str) -> bool:
    return Path(str(name)).suffix.lower() in IMAGE_EXTS


def is_video_name(name: str) -> bool:
    return Path(str(name)).suffix.lower() in VIDEO_EXTS


def is_media_name(name: str) -> bool:
    """受支持的图片或视频文件名（按扩展名，大小写不敏感）。"""
    return Path(str(name)).suffix.lower() in MEDIA_EXTS


def media_type_for(name: str) -> str:
    """返回 `"video"` / `"image"`；未知扩展名返回空串（兼容旧调用方）。"""
    ext = Path(str(name or "")).suffix.lower()
    if ext in VIDEO_EXTS:
        return "video"
    if ext in IMAGE_EXTS:
        return "image"
    return ""


def normalize_media_filter(raw) -> str:
    """媒体过滤参数归一化：all / image / video（无法识别一律回 all，绝不报错）。"""
    text = str(raw or "").strip().lower()
    if text in ("video", "videos", "video_only", "仅视频"):
        return "video"
    if text in ("image", "images", "photo", "photos", "img", "仅图片"):
        return "image"
    return "all"


def filter_media(photos: Sequence["Photo"], media) -> list["Photo"]:
    """按媒体类型过滤照片/视频列表；all 原样返回。"""
    kind = normalize_media_filter(media)
    if kind == "all":
        return list(photos)
    return [p for p in photos if p.media_type == kind]


def _is_file_busy_error(err: OSError) -> bool:
    """Windows 上文件被其它进程（如 Edge 播放器）占用时的错误（WinError 32/33）。"""
    if isinstance(err, PermissionError):
        return True
    return int(getattr(err, "winerror", 0) or 0) in (32, 33)


def retry_file_op(fn, attempts: int = 8, delay: float = 0.05):
    """对 Windows 共享冲突做安全短重试：前端释放播放器句柄后可能还有极短尾延迟。

    只重试「文件被占用/拒绝访问」类错误，其它错误立刻抛出；最坏总等待约 0.35s。
    """
    last = None
    attempts = max(1, int(attempts))
    for i in range(attempts):
        try:
            return fn()
        except OSError as e:
            last = e
            if not _is_file_busy_error(e) or i + 1 >= attempts:
                raise
            time.sleep(delay)
    if last is not None:
        raise last


def unlink_file(path) -> None:
    """删除单个文件（带 Windows 共享冲突短重试；撤回副本/清理回收站共用）。"""
    p = Path(path)
    retry_file_op(lambda: p.unlink())


def is_within(path, root) -> bool:
    """path 解析后是否仍在 root 之内（同盘、区分大小写由 Windows 语义决定）。"""
    try:
        Path(path).resolve().relative_to(Path(root).resolve())
        return True
    except (ValueError, OSError):
        return False


def rel_posix(path, root) -> str:
    p = Path(path).resolve()
    return p.relative_to(Path(root).resolve()).as_posix()


def photo_id(rel: str) -> str:
    """相对路径 → URL 安全 id（前端只拿这个，不拿绝对路径）。"""
    return base64.urlsafe_b64encode(str(rel).encode("utf-8")).decode("ascii").rstrip("=")


def decode_photo_id(token: str, root) -> Path:
    """id → 绝对路径；任何越界/非法一律抛 InvalidPathError。"""
    if not isinstance(token, str) or not token:
        raise InvalidPathError("缺少图片 id")
    if len(token) > 4096:
        raise InvalidPathError("图片 id 过长")
    if any(c not in "ABCDEFGHIJKLMNOPQRSTUVWXYZabcdefghijklmnopqrstuvwxyz0123456789-_" for c in token):
        raise InvalidPathError("图片 id 含非法字符")
    pad = "=" * (-len(token) % 4)
    try:
        raw = base64.urlsafe_b64decode(token + pad)
        rel = raw.decode("utf-8")
    except (binascii.Error, UnicodeDecodeError, ValueError) as e:
        raise InvalidPathError("图片 id 无法解码：%s" % e) from e

    if not rel or "\x00" in rel or "\\" in rel:
        raise InvalidPathError("图片 id 路径非法")
    if rel.startswith("/") or ":" in rel:
        raise InvalidPathError("图片 id 只接受图库内的相对路径")
    parts = rel.split("/")
    if any(part in ("", ".", "..") for part in parts):
        raise InvalidPathError("图片 id 含越界路径段")
    if not is_media_name(rel):
        raise InvalidPathError("不是受支持的图片或视频格式")
    candidate = (Path(root) / Path(*parts)).resolve()
    if not is_within(candidate, root):
        raise InvalidPathError("图片路径越出图库根目录")
    if not candidate.is_file():
        raise InvalidPathError("图片不存在（可能已被移动或删除）")
    return candidate


def resolve_rel(root, rel: str) -> Path:
    """内部用：校验相对路径并返回绝对路径。"""
    return decode_photo_id(photo_id(rel), root)


def unique_path(dest: Path) -> Path:
    """目标已存在时生成 `名字 (2).扩展名`，绝不覆盖。"""
    dest = Path(dest)
    if not dest.exists():
        return dest
    stem, suffix = dest.stem, dest.suffix
    for i in range(2, 1000):
        cand = dest.with_name("%s (%d)%s" % (stem, i, suffix))
        if not cand.exists():
            return cand
    raise PhotoSorterError("同名文件太多，无法自动改名：%s" % dest.name)


def validate_folder_name(name, trash_dir_name: str = DEFAULT_TRASH_DIR,
                         allow_reserved: bool = False) -> str:
    """类目/子图库文件夹名：单段、可建、不越界、不撞回收站或保留目录。

    `未分类` 与 `收藏夹` 都是图库根下的保留目录（投喂/收藏用），不能当分类名；
    子图库同样禁用，避免「未分类」出现在分类内部造成歧义。
    """
    if not isinstance(name, str):
        raise InvalidNameError("文件夹名必须是文本")
    s = name.strip()
    if not s:
        raise InvalidNameError("文件夹名不能为空")
    if len(s) > 64:
        raise InvalidNameError("文件夹名不能超过 64 个字符")
    if s in (".", ".."):
        raise InvalidNameError("文件夹名不能是 . 或 ..")
    if s.startswith("."):
        raise InvalidNameError("文件夹名不能以 . 开头（隐藏目录留给程序自己用）")
    for ch in s:
        if ch in '<>:"/\\|?*' or ord(ch) < 32:
            raise InvalidNameError("文件夹名不能包含 < > : \" / \\ | ? * 或控制字符")
    if s[-1] in " .":
        raise InvalidNameError("文件夹名不能以空格或点结尾")
    if s.split(".")[0].upper() in RESERVED_NAMES:
        raise InvalidNameError("文件夹名不能是 Windows 设备名：%s" % s)
    if not allow_reserved and s.casefold() in {n.casefold() for n in RESERVED_TOP_DIRS}:
        raise InvalidNameError("「%s」是保留目录（收藏夹/未分类），不能当分类名或子图库名" % s)
    if trash_dir_name and s.casefold() == str(trash_dir_name).casefold():
        raise InvalidNameError("文件夹名不能和回收站目录同名")
    return s


def validate_target_path(rel, trash_dir_name: str = DEFAULT_TRASH_DIR,
                         min_parts: int = 1, max_parts: int = 8,
                         allow_reserved: bool = False) -> str:
    """把「分类/子图库」目标路径拆成安全的多级相对路径（用 `/` 分隔）。

    - 只接受图库内相对路径：拒绝盘符、UNC、`..`、隐藏段与保留目录；
    - 每一段都走 `validate_folder_name`（单段、非设备名、非保留名）；
    - 不做任何磁盘操作；符号链接/junction 由 `resolve_target_dir` 逐段拦。
    """
    text = str(rel or "").strip().replace("\\", "/")
    if "\x00" in text:
        raise InvalidNameError("目录路径含非法字符（NUL）")
    if not text:
        raise InvalidNameError("目录路径不能为空")
    if text.startswith("/") or ":" in text:
        raise InvalidPathError("目录只能是图库内的相对路径")
    parts = text.strip("/").split("/")
    if any(part in ("", ".", "..") for part in parts):
        raise InvalidPathError("目录含越界路径段")
    if len(parts) < max(1, int(min_parts)):
        raise InvalidNameError("目录层级不够：%s" % text)
    if len(parts) > max_parts:
        raise InvalidNameError("子图库层级最多 %d 级" % max_parts)
    cleaned = [validate_folder_name(part, trash_dir_name, allow_reserved=allow_reserved)
               for part in parts]
    if sum(len(p) for p in cleaned) + len(cleaned) - 1 > 400:
        raise InvalidNameError("目录路径太长")
    return "/".join(cleaned)


def target_name(rel: str) -> str:
    """目标路径最后一级（给人看的名字）。"""
    return str(rel or "").replace("\\", "/").rstrip("/").split("/")[-1]


def top_folder_of(rel: str) -> str:
    """目标路径的第一级（分类根目录）。"""
    return str(rel or "").replace("\\", "/").strip("/").split("/")[0]


def is_top_folder(rel: str) -> bool:
    return "/" not in str(rel or "").replace("\\", "/").strip("/")

# --------------------------------------------------------------------------- 类目
# 用户 2026-12-13 二次试用后拍板：**不再预置任何分类**，由用户自己添加。
# 下面这 9 个旧版预设名只用于识别「从没改过分类」的老配置并一次性清空。
LEGACY_DEFAULT_CATEGORY_NAMES = ("人物", "风景", "美食", "截图", "文档", "宠物", "旅行", "收藏", "其他")
# 旧版 10 槽位顺序（1~9、0）只用于老配置迁移；新版槽位数量不限。
SLOT_HOTKEYS = ("1", "2", "3", "4", "5", "6", "7", "8", "9", "0")
CATEGORY_SLOTS = len(SLOT_HOTKEYS)


def _empty_category(i: int) -> dict:
    """旧 10 槽配置里的空槽位（只用于迁移，运行时不再保留空槽位）。"""
    return {"hotkey": SLOT_HOTKEYS[i], "name": "", "folder": "", "enabled": False}


def default_categories() -> list[dict]:
    """默认 0 个分类（不占任何槽位）；用户自己添加才出现。"""
    return []


def _slot_is_legacy_preset(entry, index: int) -> bool:
    """该槽位是否还是旧版原样的预设（名字/文件夹/启用都没动过）。"""
    if index >= len(LEGACY_DEFAULT_CATEGORY_NAMES) or not isinstance(entry, dict):
        return False
    expected = LEGACY_DEFAULT_CATEGORY_NAMES[index]
    name = str(entry.get("name") or "").strip()
    folder = str(entry.get("folder") or "").strip() or name
    return (name == expected and folder == expected
            and bool(entry.get("enabled", True)))


def drop_legacy_preset_slots(raw):
    """清掉旧版 9 个默认预设，再交给 normalize_categories。

    安全闸：只有「整套 9 个预设都原样没动过」才清（含只额外加了 0 号槽的情况）；
    用户只要动过其中任意一个，就整份保留——绝不把用户自建的「人物」等名字误删。
    raw 支持 list / {"1": {...}} / None；返回 (清理后的列表或原值, 是否有改动)。
    """
    if raw is None:
        return None, False
    if isinstance(raw, dict):
        if any(str(k) not in SLOT_HOTKEYS for k in raw):
            return raw, False
        entries = [raw.get(hk) if hk in raw else raw.get(int(hk)) for hk in SLOT_HOTKEYS]
    elif isinstance(raw, (list, tuple)):
        entries = list(raw)
    else:
        return raw, False

    count = len(LEGACY_DEFAULT_CATEGORY_NAMES)
    if len(entries) < count:
        return raw, False
    if not all(_slot_is_legacy_preset(entries[i], i) for i in range(count)):
        return raw, False
    cleared = [_empty_category(i) for i in range(count)] + list(entries[count:])
    return cleared, True


# 快捷键：单键（字母/数字）或组合键（Ctrl/Alt/Shift + 键）。
# 这几个裸键被大图分拣页占用为导航/删除/返回，绝不允许再绑成分类快捷键。
RESERVED_BARE_KEYS = frozenset({
    "A", "D", "F",
    "ARROWLEFT", "ARROWRIGHT", "ARROWUP", "ARROWDOWN",
    "DELETE", "BACKSPACE", "ESCAPE", "ENTER", "SPACE", "TAB",
    "HOME", "END", "PAGEUP", "PAGEDOWN",
})
NAMED_KEYS = {
    "arrowleft": "ArrowLeft", "arrowright": "ArrowRight",
    "arrowup": "ArrowUp", "arrowdown": "ArrowDown",
    "delete": "Delete", "del": "Delete", "backspace": "Backspace",
    "escape": "Escape", "esc": "Escape", "enter": "Enter", "return": "Enter",
    "space": "Space", "tab": "Tab", "home": "Home", "end": "End",
    "pageup": "PageUp", "pagedown": "PageDown", "insert": "Insert",
}
MODIFIER_ALIASES = {
    "ctrl": "Ctrl", "control": "Ctrl", "ctl": "Ctrl",
    "alt": "Alt", "option": "Alt",
    "shift": "Shift",
}


def normalize_hotkey(raw) -> str:
    """把用户输入的快捷键规整成唯一规范串（Ctrl+Shift+A / 1 / Q / F5）。

    只支持：单键字母/数字、F1~F24、方向/编辑键；可与 Ctrl/Alt/Shift 组合。
    裸的 A/D/F/方向键/Delete/Backspace/Escape 等系统导航键一律拒绝。
    """
    text = str(raw or "").strip()
    if not text:
        raise InvalidNameError("快捷键不能为空")
    text = text.replace(" ", "")
    parts = text.split("+")
    if any(not p for p in parts):
        raise InvalidNameError("快捷键格式不对：%s" % raw)
    mods: list[str] = []
    key = ""
    for part in parts:
        low = part.casefold()
        if low in MODIFIER_ALIASES:
            name = MODIFIER_ALIASES[low]
            if name in mods:
                raise InvalidNameError("快捷键里修饰键重复：%s" % raw)
            mods.append(name)
        else:
            if key:
                raise InvalidNameError("快捷键只能有一个主键：%s" % raw)
            key = part
    if not key:
        raise InvalidNameError("快捷键缺少主键（例如 Ctrl+1）：%s" % raw)

    low_key = key.casefold()
    if low_key in NAMED_KEYS:
        key = NAMED_KEYS[low_key]
    elif len(key) == 1 and key.isalnum():
        key = key.upper()
    elif low_key.startswith("f") and low_key[1:].isdigit() and 1 <= int(low_key[1:]) <= 24:
        key = low_key.upper()
    else:
        raise InvalidNameError(
            "快捷键只支持单键字母/数字、F1~F24 或方向/编辑键（收到 %s）" % key)

    order = [m for m in ("Ctrl", "Alt", "Shift") if m in mods]
    if not order and key.upper() in RESERVED_BARE_KEYS:
        raise InvalidNameError(
            "快捷键 %s 是分拣页系统保留键（翻页/删除/撤回/返回），请换一个或加 Ctrl/Alt/Shift" % key)
    return "+".join(order + [key])


def hotkey_candidates():
    """自动分配快捷键时的候选顺序：1~9、0，再 A~Z（跳过裸保留键），最后组合键。"""
    for ch in "1234567890":
        yield ch
    for ch in "ABCDEFGHIJKLMNOPQRSTUVWXYZ":
        if ch not in RESERVED_BARE_KEYS:
            yield ch
    for mod in ("Ctrl", "Alt", "Shift"):
        for ch in "1234567890":
            yield "%s+%s" % (mod, ch)
        for ch in "ABCDEFGHIJKLMNOPQRSTUVWXYZ":
            yield "%s+%s" % (mod, ch)


def next_free_hotkey(categories) -> str:
    used = {str(c.get("hotkey") or "").casefold() for c in (categories or [])}
    for cand in hotkey_candidates():
        if cand.casefold() not in used:
            return cand
    raise InvalidNameError("可用快捷键已经用尽，请手动指定一个")


def normalize_categories(raw, trash_dir_name: str = DEFAULT_TRASH_DIR) -> list[dict]:
    """把任意输入规整成「数量不限」的类目/快捷槽列表。

    - 接受新版 list[{id,hotkey,name,folder,enabled}]、旧版 10 槽 list、旧版
      {"1": {...}} 映射；空槽位直接丢掉（不再保留 10 条空行）；
    - `folder` 可以是多级路径（分类/子图库），每一段都做安全校验；
    - 每个槽位有稳定 `id`（旧配置自动补），快捷键全局唯一；
    - **`hotkey` 显式传空串 = 这个图库不绑快捷键**（允许多个同时为空，绝不自动补键）；
      只有旧版配置里根本没有 `hotkey` 字段时才按老逻辑自动分配一个，兼容老数据；
    - 旧的 10 槽配置自动平滑迁移，未重新设定时沿用原热键与分类。
    """
    if raw is None:
        return []
    if isinstance(raw, dict):
        if any(str(k) not in SLOT_HOTKEYS for k in raw):
            entries = [raw]                       # 单个槽位对象
        else:
            entries = [raw.get(hk) if hk in raw else raw.get(int(hk)) for hk in SLOT_HOTKEYS]
    elif isinstance(raw, (list, tuple)):
        entries = list(raw)
    else:
        raise InvalidNameError("类目配置必须是列表或对象")

    out: list[dict] = []
    used_hotkeys: dict[str, str] = {}
    used_ids: set[str] = set()
    used_folders: dict[str, str] = {}
    for i, entry in enumerate(entries):
        if not isinstance(entry, dict):
            continue
        name = str(entry.get("name") or "").strip()
        folder = str(entry.get("folder") or "").strip() or name
        if not name and not folder:
            continue
        folder = validate_target_path(folder, trash_dir_name)
        if not name:
            name = target_name(folder)
        if len(name) > 64:
            raise InvalidNameError("分类名不能超过 64 个字符：%s" % name[:20])
        raw_hotkey = str(entry.get("hotkey") or "").strip()
        if raw_hotkey:
            hotkey = normalize_hotkey(raw_hotkey)
        elif "hotkey" in entry:
            # 显式不绑快捷键（空串/空值）：保持未绑定，绝不再强配一个
            hotkey = ""
        else:
            # 只有老配置（压根没有 hotkey 字段）才按旧逻辑自动补键，兼容历史数据
            preferred = SLOT_HOTKEYS[i] if i < CATEGORY_SLOTS else ""
            hotkey = preferred if preferred and preferred.casefold() not in used_hotkeys \
                else next_free_hotkey(out)
        if hotkey:
            low_hotkey = hotkey.casefold()
            if low_hotkey in used_hotkeys:
                raise InvalidNameError("快捷键 %s 已被「%s」占用" % (hotkey, used_hotkeys[low_hotkey]))
            used_hotkeys[low_hotkey] = name

        low_folder = folder.casefold()
        if low_folder in used_folders:
            raise InvalidNameError("目录重复：%s" % folder)
        used_folders[low_folder] = folder

        cid = str(entry.get("id") or "").strip()
        if not cid or cid in used_ids:
            cid = secrets.token_hex(8)
            while cid in used_ids:
                cid = secrets.token_hex(8)
        used_ids.add(cid)
        # 停用的槽位仍保留名字与目标：照片不会被当成「未分类」，重新启用时配置还在。
        enabled = bool(entry.get("enabled", True)) and bool(name)
        out.append({"id": cid, "hotkey": hotkey, "name": name,
                    "folder": folder, "enabled": enabled})
    return out


def slot_index(hotkey) -> int | None:
    """兼容旧调用：返回旧 10 槽位里的下标（新版请用 find_category）。"""
    key = str(hotkey).strip()
    try:
        return SLOT_HOTKEYS.index(key)
    except ValueError:
        return None


def find_category(categories, key) -> dict | None:
    """按「槽位 id」或「快捷键」找槽位（含停用槽位，重命名/删除时要用）。"""
    text = str(key or "").strip()
    if not text:
        return None
    for c in categories or []:
        if str(c.get("id") or "") == text:
            return c
    try:
        hotkey = normalize_hotkey(text).casefold()
    except InvalidNameError:
        return None
    for c in categories or []:
        if str(c.get("hotkey") or "").casefold() == hotkey:
            return c
    return None


def next_free_slot(categories) -> int | None:
    """兼容旧调用：新版槽位不限，永远还有位置，返回 0。"""
    return 0


def add_category(categories, name, trash_dir_name: str = DEFAULT_TRASH_DIR,
                 hotkey=None) -> tuple[list[dict], dict]:
    """添加一个顶级分类（数量不限；不再有 10 个槽位的上限）。

    返回 (规整后的完整列表, 新分类)。图库下已有同名文件夹时视为「认领」，
    不移动/不覆盖任何文件；文件夹名就是分类名。快捷键不传就自动挑一个没用过的。
    """
    cleaned = normalize_categories(categories, trash_dir_name)
    text = validate_folder_name(name, trash_dir_name)
    for c in cleaned:
        if str(c.get("name") or "").casefold() == text.casefold():
            raise InvalidNameError("已经有同名分类：%s" % c["name"])
        if str(c.get("folder") or "").casefold() == text.casefold():
            raise InvalidNameError("已经有分类使用文件夹「%s」" % c["folder"])
    hk = normalize_hotkey(hotkey) if hotkey else next_free_hotkey(cleaned)
    if any(str(c.get("hotkey") or "").casefold() == hk.casefold() for c in cleaned):
        raise InvalidNameError("快捷键 %s 已经被别的分类占用" % hk)
    cat = {"id": secrets.token_hex(8), "hotkey": hk, "name": text,
           "folder": text, "enabled": True}
    cleaned.append(cat)
    return cleaned, cat


def add_slot(categories, name, folder, trash_dir_name: str = DEFAULT_TRASH_DIR,
             hotkey=None, enabled: bool = True) -> tuple[list[dict], dict]:
    """给任意分类/子图库绑定一个快捷槽（用于「指定子图库」的自定义快捷键）。

    目录不必立刻存在（第一次移动/复制时会安全创建），但目标路径必须合规。
    """
    cleaned = normalize_categories(categories, trash_dir_name)
    text = validate_target_path(folder, trash_dir_name)
    label = str(name or "").strip() or target_name(text)
    if len(label) > 64:
        raise InvalidNameError("分类名不能超过 64 个字符")
    if any(str(c.get("folder") or "").casefold() == text.casefold() for c in cleaned):
        raise InvalidNameError("这个目录已经有快捷槽了：%s" % text)
    hk = normalize_hotkey(hotkey) if hotkey else next_free_hotkey(cleaned)
    if any(str(c.get("hotkey") or "").casefold() == hk.casefold() for c in cleaned):
        raise InvalidNameError("快捷键 %s 已经被别的分类占用" % hk)
    cat = {"id": secrets.token_hex(8), "hotkey": hk, "name": label,
           "folder": text, "enabled": bool(enabled)}
    cleaned.append(cat)
    return cleaned, cat


def rename_category(categories, key, new_name, root=None,
                    trash_dir_name: str = DEFAULT_TRASH_DIR) -> tuple[list[dict], dict]:
    """重命名分类：分类名必改；顶级分类的文件夹只在「原本跟随分类名」时同步改。

    安全边界：
      - 新名字必须通过 validate_folder_name（单段、非保留名、不能撞回收站）；
      - 顶级分类之间不允许重名；文件夹重名一律拒绝（不合并、不覆盖）；
      - 目录重命名只在图库根内进行；目标已存在且不是自己 → 拒绝（防合并）；
      - 分类改名后，所有指向它下面的子图库快捷槽路径一起改，撤回栈/回收站由调用方同步。
    返回 (规整后的完整列表, 变更明细)。
    """
    cleaned = normalize_categories(categories, trash_dir_name)
    cat = find_category(cleaned, key)
    if cat is None or not cat.get("name"):
        raise InvalidNameError("槽位 %s 还没有分类，先添加分类" % (key or "?"))
    text = validate_folder_name(new_name, trash_dir_name)

    old_name = cat["name"]
    old_folder = cat["folder"]
    old_is_top = is_top_folder(old_folder)
    auto_folder = old_is_top and old_folder == old_name
    new_folder = text if auto_folder else old_folder

    if old_is_top:
        for other in cleaned:
            if other is cat:
                continue
            if is_top_folder(other.get("folder")) and other["name"].casefold() == text.casefold():
                raise InvalidNameError("已经有同名分类：%s" % other["name"])
    for other in cleaned:
        if other is cat:
            continue
        if other.get("folder") and other["folder"].casefold() == new_folder.casefold():
            raise InvalidNameError("已经有分类使用文件夹「%s」" % other["folder"])

    if new_folder != old_folder:
        if root is not None:
            root_p = Path(root).resolve()
            src = root_p / old_folder
            dest = root_p / new_folder
            if dest.exists():
                same = os.path.normcase(str(dest.resolve())) == os.path.normcase(str(src.resolve()))
                if not same:
                    raise InvalidNameError(
                        "图库下已经有同名文件夹「%s」；为防两个目录被合并，请先手动处理" % new_folder)
                if src.name != new_folder:                  # 纯大小写改名
                    src.rename(dest)
            elif src.is_dir():
                if not is_within(src.resolve(), root_p):
                    raise InvalidPathError("分类目录越出图库根：%s" % old_folder)
                src.rename(dest)
        # 子图库快捷槽的目标路径跟着分类根一起改
        old_cf = old_folder.casefold()
        for other in cleaned:
            if other is cat:
                continue
            folder = str(other.get("folder") or "")
            if folder.casefold().startswith(old_cf + "/"):
                other["folder"] = new_folder + folder[len(old_folder):]

    cat["name"] = text
    cat["folder"] = new_folder
    cat["enabled"] = bool(cat.get("enabled"))
    return cleaned, {
        "id": cat.get("id"),
        "hotkey": cat["hotkey"],
        "old_name": old_name,
        "name": text,
        "old_folder": old_folder,
        "folder": new_folder,
        "folder_changed": new_folder != old_folder,
        "enabled": cat["enabled"],
    }


def enabled_categories(categories) -> list[dict]:
    return [c for c in (categories or []) if c.get("enabled")]


def category_by_hotkey(categories, hotkey) -> dict | None:
    try:
        key = normalize_hotkey(hotkey).casefold()
    except InvalidNameError:
        return None
    for c in enabled_categories(categories):
        if str(c.get("hotkey") or "").casefold() == key:
            return c
    return None


def category_by_folder(categories, folder) -> dict | None:
    target = str(folder or "").strip().casefold()
    for c in categories or []:
        if c.get("folder") and c["folder"].casefold() == target:
            return c
    return None


def all_category_folders(categories) -> set[str]:
    """所有槽位的目标路径（小写，含子图库与已停用槽位）。"""
    return {c["folder"].casefold() for c in (categories or []) if c.get("folder")}


def all_category_top_folders(categories) -> set[str]:
    """所有槽位的「第一级目录」（小写）——用于把它们的照片排除出未分类。"""
    return {top_folder_of(c["folder"]).casefold() for c in (categories or []) if c.get("folder")}


# --------------------------------------------------------------------------- 目标目录
def _mkdir_existing_ok(path: Path) -> bool:
    """建单层目录；已被并发（双击/另一个进程）建好时返回 False，不算失败。

    只建一层、绝不 parents=True：每一段都要单独走符号链接/junction/隐藏属性校验。
    竞态语义：`FileExistsError` 只表示「别人先建好了」，只要它现在是真实目录就放行，
    不能因此给界面报 403 让用户看到错误 toast。
    """
    try:
        path.mkdir()
        return True
    except FileExistsError:
        if not path.is_dir():
            raise
        return False


def resolve_target_dir(root, rel, trash_dir_name: str = DEFAULT_TRASH_DIR,
                       must_exist: bool = False, create: bool = False,
                       allow_reserved: bool = False, report: dict | None = None) -> Path:
    """校验分类/子图库目标路径并返回绝对目录（逐段防符号链接/junction 穿透）。

    - 已存在的每一段都必须是真实目录，且不带隐藏/系统属性；
    - `create=True` 时安全补建缺失段（每段都校验，绝不 parents=True 乱建）；
    - `must_exist=True` 时目录不存在直接报错（浏览/删除用）；
    - `report` 传入 dict 时写入 `created`：这次是否真的新建了目录（并发下别人先建好 = False）。
    """
    root_p = Path(root).resolve()
    parts = validate_target_path(rel, trash_dir_name, allow_reserved=allow_reserved).split("/")
    cur = root_p
    created_any = False
    for part in parts:
        cur = cur / part
        try:
            if cur.is_symlink() or (hasattr(os.path, "isjunction") and os.path.isjunction(cur)):
                raise InvalidPathError("不能进入符号链接/junction：%s" % part)
            if cur.exists():
                if not cur.is_dir():
                    raise PhotoSorterError("目标不是文件夹：%s" % part)
                if has_hidden_or_system_attr(cur):
                    raise InvalidPathError("目标目录带隐藏/系统属性，程序不操作：%s" % part)
            elif must_exist:
                raise InvalidPathError("目录不存在：%s" % "/".join(parts))
            elif create:
                # 并发双击时当作「已存在」，不报 403
                if _mkdir_existing_ok(cur):
                    created_any = True
        except OSError as e:
            raise InvalidPathError("目录读不到/建不了：%s（%s）" % (part, e)) from e
    target = cur.resolve()
    if not is_within(target, root_p):
        raise InvalidPathError("目录越出图库根")
    if report is not None:
        report["created"] = created_any
    return target


def ensure_target_dir(root, rel, trash_dir_name: str = DEFAULT_TRASH_DIR,
                      allow_reserved: bool = False, report: dict | None = None) -> Path:
    """确保目标目录存在（分类/子图库都适用），返回绝对路径。

    `report` 传入 dict 时写入 `created`：这次是否真的新建了目录；
    并发双击时另一个请求先建好就是 False，界面据此不再报错。
    """
    return resolve_target_dir(root, rel, trash_dir_name, create=True,
                              allow_reserved=allow_reserved, report=report)


# --------------------------------------------------------------------------- 删除分类
def category_dir(root, category, trash_dir_name: str = DEFAULT_TRASH_DIR) -> Path:
    """分类/子图库目录的绝对路径（校验多级路径、不出图库根；不要求目录存在）。"""
    folder = category.get("folder") if isinstance(category, dict) else category
    return resolve_target_dir(root, folder, trash_dir_name)


def category_usage(root, category, trash_dir_name: str = DEFAULT_TRASH_DIR) -> dict:
    """统计分类目录里到底有什么（只读，不跟随符号链接/junction）。

    用户要求删除分类前必须先看清楚：目录为空才直接移除，非空必须让他选
    「移回未分类」或「移入回收站」，绝不允许静默连目录带照片一起删。
    """
    target = category_dir(root, category, trash_dir_name)
    folder_rel = category.get("folder") if isinstance(category, dict) else str(category)
    usage = {
        "folder": target.name,
        "rel": str(folder_rel or target.name),
        "exists": target.exists(),
        "is_dir": target.is_dir(),
        "photos": 0,
        "files": 0,
        "dirs": 0,
        "blocked": 0,
        "empty": True,
    }
    if not usage["exists"] or not usage["is_dir"]:
        usage["empty"] = False if usage["exists"] else True
        return usage

    for dirpath, dirnames, filenames in os.walk(str(target), followlinks=False):
        cur = Path(dirpath)
        keep = []
        for name in dirnames:
            full = cur / name
            try:
                if full.is_symlink() or (hasattr(os.path, "isjunction") and os.path.isjunction(full)):
                    usage["blocked"] += 1
                    continue
            except OSError:
                usage["blocked"] += 1
                continue
            # 隐藏/系统属性子目录与符号链接同口径：不遍历内部文件，整块标记为 blocked
            if has_hidden_or_system_attr(full):
                usage["blocked"] += 1
                continue
            usage["dirs"] += 1
            keep.append(name)
        dirnames[:] = keep
        for name in filenames:
            full = cur / name
            try:
                st = os.lstat(full)
            except OSError:
                usage["blocked"] += 1
                continue
            if not stat_mod.S_ISREG(st.st_mode):
                usage["blocked"] += 1
            elif is_media_name(name):
                usage["photos"] += 1             # 图片与视频统一计入媒体数（键名兼容旧前端）
            else:
                usage["files"] += 1

    usage["count"] = usage["photos"]
    usage["media"] = usage["photos"]             # 新名字：图片+视频统一媒体数（photos 保留兼容）
    usage["items"] = usage["photos"] + usage["files"] + usage["dirs"]
    usage["empty"] = usage["items"] == 0 and usage["blocked"] == 0
    return usage


def list_category_files(root, category, trash_dir_name: str = DEFAULT_TRASH_DIR) -> dict:
    """列出分类目录里可安全移动的普通文件（递归、不跟随链接）与特殊条目。"""
    target = category_dir(root, category, trash_dir_name)
    files: list[Path] = []
    blocked: list[str] = []
    if not target.is_dir():
        return {"dir": target, "files": files, "blocked": blocked}
    for dirpath, dirnames, filenames in os.walk(str(target), followlinks=False):
        cur = Path(dirpath)
        keep = []
        for name in dirnames:
            full = cur / name
            try:
                if full.is_symlink() or (hasattr(os.path, "isjunction") and os.path.isjunction(full)):
                    blocked.append(str(full))
                    continue
                if has_hidden_or_system_attr(full):
                    blocked.append(str(full))
                    continue
            except OSError:
                blocked.append(str(full))
                continue
            keep.append(name)
        dirnames[:] = keep
        for name in filenames:
            full = cur / name
            try:
                st = os.lstat(full)
            except OSError:
                blocked.append(str(full))
                continue
            if stat_mod.S_ISREG(st.st_mode):
                files.append(full)
            else:
                blocked.append(str(full))
    files.sort(key=lambda p: str(p).casefold())
    return {"dir": target, "files": files, "blocked": blocked}


def non_media_files(files) -> list[Path]:
    """从待搬文件里挑出不受支持的普通文件（.txt/.psd/.heic/.raw 等）。

    回收站还原只认受支持的图片/视频扩展名；这些文件一旦进了回收站就再也
    还原不回来，所以删除分类/子图库选「移入回收站」前必须先拦下来。
    """
    out: list[Path] = []
    for p in files or ():
        path = Path(p)
        if not is_media_name(path.name):
            out.append(path)
    return out


def remove_empty_dirs(top) -> list[str]:
    """自底向上删掉空目录（只删真的空的；有任何东西就留着）。返回删掉的路径。

    绝不跟随符号链接 / junction：目录里只要还有一个链接，就把它当成「有东西」
    留着，宁可让调用方报「分类未删干净」，也不能顺着链接删到图库外面去。
    """
    removed: list[str] = []
    top = Path(top)
    if not top.is_dir():
        return removed

    def walk(p: Path) -> None:
        try:
            with os.scandir(p) as it:
                entries = list(it)
        except OSError:
            return
        for entry in entries:
            try:
                if not entry.is_dir(follow_symlinks=False):
                    continue
                if hasattr(os.path, "isjunction") and os.path.isjunction(entry.path):
                    continue
            except OSError:
                continue
            walk(Path(entry.path))
        try:
            with os.scandir(p) as it:
                if any(True for _ in it):
                    return
        except OSError:
            return
        try:
            p.rmdir()
            removed.append(str(p))
        except OSError:
            pass

    walk(top)
    return removed


def move_category_files_to_root(root, category, trash_dir_name: str = DEFAULT_TRASH_DIR,
                                dest_rel: str | None = None) -> dict:
    """把分类目录里的普通文件平铺移出，同名自动加序号。

    `dest_rel=None` 时移回图库根目录；传 `未分类` 时移进保留的 `未分类/` 文件夹
    （新版删除分类/子图库都走这里，配合图库同步更整洁）。平铺是为了：
    ① 绝不覆盖任何同名文件；② 不会把子目录名撞成另一个分类目录。
    """
    root_p = Path(root).resolve()
    if dest_rel:
        dest_dir = ensure_target_dir(root, dest_rel, trash_dir_name, allow_reserved=True)
    else:
        dest_dir = root_p
    listing = list_category_files(root, category, trash_dir_name)
    moved, errors = [], []
    for src in listing["files"]:
        try:
            try:
                from_rel = rel_posix(src, root_p)
            except (ValueError, OSError):
                from_rel = ""
            dest = move_file(src, dest_dir / src.name)
            moved.append({"from_rel": from_rel, "to_rel": rel_posix(dest, root_p)})
        except Exception as e:                                      # noqa: BLE001
            errors.append("%s：%s" % (src.name, e))
    removed = remove_empty_dirs(listing["dir"]) if not errors else []
    return {
        "moved": moved,
        "errors": errors,
        "blocked": listing["blocked"],
        "removed_dirs": removed,
        "folder_exists": listing["dir"].exists(),
    }


def remove_category(categories, key, trash_dir_name: str = DEFAULT_TRASH_DIR) -> tuple[list[dict], dict]:
    """只移除配置里的一个类目/快捷槽（不碰磁盘）；返回 (新列表, 被删槽位)。

    时间分类 / 未分类 / 收藏夹 / 回收站不是槽位，传它们的名字只会得到「没有这个槽位」。
    """
    cleaned = normalize_categories(categories, trash_dir_name)
    cat = find_category(cleaned, key)
    if cat is None:
        raise InvalidNameError("没有这个分类/快捷键：%s" % (key or "?"))
    return [c for c in cleaned if c is not cat], dict(cat)


# --------------------------------------------------------------------------- 目录浏览
def has_hidden_or_system_attr(path) -> bool:
    """Windows 下带隐藏（attrib +h）或系统（attrib +s）属性时返回 True。

    只看目录自身的属性，不跟随符号链接；其它平台一律 False。
    用户的图库里可能有 `attrib +h/+s` 的目录（备份工具/系统工具常见），
    它们不是照片目录，扫描与层级浏览都必须真正拦住，而不只是拦「. 开头」。
    """
    if os.name != "nt":
        return False
    try:
        st = os.lstat(path)
    except OSError:
        return False
    flags = (getattr(stat_mod, "FILE_ATTRIBUTE_HIDDEN", 0x2)
             | getattr(stat_mod, "FILE_ATTRIBUTE_SYSTEM", 0x4))
    return bool(getattr(st, "st_file_attributes", 0) & flags)


def has_system_attr(path) -> bool:
    """Windows 下只带系统（attrib +s）属性时返回 True；不看隐藏属性。

    回收站目录 `.photo-sorter-trash` 与 `files/` 自身是程序创建、故意带正常
    Hidden 属性（attrib +h）的隐藏目录，隐藏属性必须放行；系统属性仍视为异常。
    """
    if os.name != "nt":
        return False
    try:
        st = os.lstat(path)
    except OSError:
        return False
    flags = getattr(stat_mod, "FILE_ATTRIBUTE_SYSTEM", 0x4)
    return bool(getattr(st, "st_file_attributes", 0) & flags)


def _dir_rel_parts(rel, trash_dir_name: str = DEFAULT_TRASH_DIR) -> list[str]:
    """把前端传来的相对目录拆成安全的路径段；任何越界/隐藏/回收站段都拒绝。

    这里只做字符串层校验；目录真正落在盘上的隐藏/系统属性由
    `resolve_dir_rel` 逐段用 `has_hidden_or_system_attr` 复核。
    """
    text = str(rel or "").strip().replace("\\", "/")
    if "\x00" in text:
        # NUL 会让 Path.resolve()/os.scandir 抛 ValueError；必须在进系统调用前
        # 变成可展示的 400，而不是冒到最外层变成 500。
        raise InvalidNameError("目录路径含非法字符（NUL）")
    if text in ("", "."):
        return []
    if text.startswith("/") or ":" in text:
        raise InvalidPathError("目录只能是图库内的相对路径")
    parts = text.split("/")
    if any(part in ("", ".", "..") for part in parts):
        raise InvalidPathError("目录含越界路径段")
    banned = {n.casefold() for n in SKIP_DIR_NAMES} | {str(trash_dir_name).casefold()}
    for part in parts:
        low = part.casefold()
        if part.startswith(".") or low in banned or low.startswith(".photo-sorter"):
            raise InvalidPathError("不能浏览隐藏目录/回收站/系统目录：%s" % part)
    return parts


def resolve_dir_rel(root, rel, trash_dir_name: str = DEFAULT_TRASH_DIR) -> tuple[Path, str]:
    """校验相对目录并返回 (绝对目录, 规范化的相对路径)。

    逐段检查符号链接/junction，最后 resolve() 再确认仍在图库根内（防穿越）。
    """
    root_p = Path(root).resolve()
    parts = _dir_rel_parts(rel, trash_dir_name)
    cur = root_p
    for part in parts:
        cur = cur / part
        try:
            if cur.is_symlink() or (hasattr(os.path, "isjunction") and os.path.isjunction(cur)):
                raise InvalidPathError("不能进入符号链接/junction：%s" % part)
            if has_hidden_or_system_attr(cur):
                raise InvalidPathError("不能进入隐藏/系统属性目录：%s" % part)
        except OSError as e:
            raise InvalidPathError("目录读不到：%s（%s）" % (part, e)) from e
    target = cur.resolve()
    if not is_within(target, root_p):
        raise InvalidPathError("目录越出图库根")
    if not target.is_dir():
        raise InvalidPathError("目录不存在：%s" % (str(rel or "").strip() or "（图库根）"))
    return target, "/".join(parts)


def dir_photos(photos: Sequence["Photo"], rel_dir: str = "") -> list["Photo"]:
    """只看当前目录（不含子目录）的照片，保持扫描缓存里的 mtime 倒序。"""
    base = str(rel_dir or "").strip().strip("/")
    prefix = base + "/" if base else ""
    out = []
    for p in photos:
        if prefix:
            if not p.rel.startswith(prefix):
                continue
            rest = p.rel[len(prefix):]
        else:
            rest = p.rel
        if "/" in rest:
            continue
        out.append(p)
    return out


def browse_dir(root, rel_dir, photos: Sequence["Photo"], trash_dir_name: str = DEFAULT_TRASH_DIR,
               offset=0, limit=60, recursive: bool = False) -> dict:
    """目录层级浏览：返回当前目录的子文件夹（带递归张数）与本目录照片（分页）。

    照片张数一律从扫描缓存算（不额外走盘），子目录列表用 scandir 读真实目录。
    回收站 / 系统目录 / 隐藏目录 / 符号链接一律不列出。
    `recursive=True` 时 `photos` / `total` 换成整棵子树的照片（按 mtime 倒序）：
    主画布分类卡片的拼贴预览用——照片全在深层子图库里的分类也拿得到前几张缩略图。
    """
    target, base_rel = resolve_dir_rel(root, rel_dir, trash_dir_name)
    dirs = []
    try:
        entries = list(os.scandir(target))
    except OSError as e:
        raise PhotoSorterError("目录读不到：%s（%s）" % (target, e)) from e
    for entry in entries:
        try:
            if not entry.is_dir(follow_symlinks=False):
                continue
        except OSError:
            continue
        name = entry.name
        if _skip_dir(name, Path(entry.path), trash_dir_name):
            continue
        dirs.append({"name": name, "rel": (base_rel + "/" + name) if base_rel else name})
    dirs.sort(key=lambda d: d["name"].casefold())

    prefix = base_rel + "/" if base_rel else ""
    counts: Counter = Counter()
    for p in photos:
        if prefix:
            if not p.rel.startswith(prefix):
                continue
            rest = p.rel[len(prefix):]
        else:
            rest = p.rel
        if "/" in rest:
            counts[rest.split("/", 1)[0].casefold()] += 1
    for d in dirs:
        d["count"] = counts.get(d["name"].casefold(), 0)

    if recursive:
        current = sorted((p for p in photos if photo_in_folder(p.rel, base_rel)),
                         key=lambda ph: (-ph.mtime, ph.rel)) if base_rel else list(photos)
    else:
        current = dir_photos(photos, base_rel)
    total = len(current)
    offset, limit = _clamp_page(total, offset, limit)
    page = [p.to_dict() for p in current[offset:offset + limit]]
    return {
        "rel": base_rel,
        "name": target.name if base_rel else target.name,
        "is_root": not base_rel,
        "parent": "/".join(base_rel.split("/")[:-1]) if base_rel else "",
        "dirs": dirs,
        "total": total,
        "offset": offset,
        "limit": limit,
        "has_more": offset + len(page) < total,
        "photos": page,
        "recursive": bool(recursive),
    }


# --------------------------------------------------------------------------- 扫描与时间线
@dataclass(frozen=True)
class Photo:
    rel: str            # 相对图库根，POSIX 风格（a/b.jpg）
    mtime: float
    size: int

    @property
    def name(self) -> str:
        return PurePosixPath(self.rel).name

    @property
    def ext(self) -> str:
        return PurePosixPath(self.rel).suffix.lower()

    @property
    def media_type(self) -> str:
        """`"video"` 或 `"image"`（统一媒体模型，旧字段保持不变）。"""
        return "video" if self.ext in VIDEO_EXTS else "image"

    @property
    def id(self) -> str:
        return photo_id(self.rel)

    def to_dict(self) -> dict:
        return {
            "id": self.id,
            "rel": self.rel,
            "name": self.name,
            "mtime": self.mtime,
            "size": self.size,
            "date": date_key(self.mtime),
            "media_type": self.media_type,
        }


def _skip_dir(name: str, full: Path, trash_dir_name: str) -> bool:
    low = name.casefold()
    if low == str(trash_dir_name).casefold():
        return True
    if low in {n.casefold() for n in SKIP_DIR_NAMES}:
        return True
    if low.startswith(".photo-sorter"):
        return True
    try:
        if full.is_symlink():
            return True
        if hasattr(os.path, "isjunction") and os.path.isjunction(full):
            return True
        if has_hidden_or_system_attr(full):
            return True
    except OSError:
        return True
    return False


def discover_top_categories(root, trash_dir_name: str = DEFAULT_TRASH_DIR) -> list[str]:
    """扫描图库根目录下一级的真实子文件夹，返回可自动登记为一级分类的目录名。

    - 只认真实目录（不跟随符号链接/junction，跳过隐藏/系统属性目录与回收站）；
    - 跳过 `未分类` / `收藏夹` / 当前 `trash_dir_name` 等保留目录，以及
      `validate_folder_name` 不接受的目录名（含首尾空格等会被改写的名字）；
    - 只扫描第一级：更深层的子文件夹由 `targets_tree` / `browse_dir` 递归展示为子图库；
    - 按名称稳定排序（不区分大小写，同名大小写再按原名），只读不写盘。
    """
    root_p = Path(root)
    trash_dir_name = trash_dir_name or DEFAULT_TRASH_DIR
    try:
        entries = list(os.scandir(root_p))
    except OSError as e:
        raise PhotoSorterError("图库目录读不到：%s（%s）" % (root_p, e)) from e
    names: list[str] = []
    for entry in entries:
        try:
            if not entry.is_dir(follow_symlinks=False):
                continue
        except OSError:
            continue
        name = entry.name
        if _skip_dir(name, Path(entry.path), trash_dir_name):
            continue
        try:
            clean = validate_folder_name(name, trash_dir_name)
        except (InvalidNameError, InvalidPathError):
            continue
        if clean != name:
            # 例如首尾带空格：登记成 clean 会和磁盘上的真实目录名对不上，直接跳过。
            continue
        names.append(name)
    names.sort(key=lambda n: (n.casefold(), n))
    return names


def ensure_system_dirs(root, trash_dir_name: str = DEFAULT_TRASH_DIR) -> list[str]:
    """确保图库根下「未分类 / 收藏夹 / 当前回收站」三大实体文件夹存在（打开/重扫图库即调用）。

    - 只创建普通实体目录（exist_ok），返回本次新建的名称列表；
    - 已存在的文件/目录/符号链接/junction 一律不覆盖、不跟随；
    - 不可写或被占用时跳过（不阻断打开图库，后续真正用到时仍会按原路径报错）。
    - 这些保留目录继续被 discover_top_categories 排除，不会重复登记成自建分类。
    """
    root_p = Path(root).resolve()
    if not root_p.is_dir():
        raise PhotoSorterError("图库目录不存在或不是文件夹：%s" % root_p)
    trash_name = validate_trash_dir_name(trash_dir_name or DEFAULT_TRASH_DIR)
    created: list[str] = []
    for name in (UNCLASSIFIED_DIR, FAVORITES_DIR, trash_name):
        target = root_p / name
        try:
            if target.exists() or target.is_symlink():
                continue
            if hasattr(os.path, "isjunction") and os.path.isjunction(target):
                continue
            target.mkdir(exist_ok=False)
            created.append(name)
        except FileExistsError:
            continue
        except OSError:
            continue
    return created


def scan(root, trash_dir_name: str = DEFAULT_TRASH_DIR) -> list[Photo]:
    """递归扫描图库，跳过回收站 / 系统目录 / 符号链接与 junction；按 mtime 倒序。"""
    root_p = Path(root).resolve()
    if not root_p.is_dir():
        raise PhotoSorterError("图库目录不存在或不是文件夹：%s" % root_p)
    trash_dir_name = trash_dir_name or DEFAULT_TRASH_DIR
    out: list[Photo] = []
    for dirpath, dirnames, filenames in os.walk(str(root_p), followlinks=False):
        cur = Path(dirpath)
        dirnames[:] = [d for d in dirnames if not _skip_dir(d, cur / d, trash_dir_name)]
        for fname in filenames:
            p = cur / fname
            if not is_media_name(fname):
                continue
            try:
                st = p.stat()
            except OSError:
                continue
            if not stat_mod.S_ISREG(st.st_mode):
                continue
            try:
                rel = p.relative_to(root_p).as_posix()
            except ValueError:
                continue
            out.append(Photo(rel=rel, mtime=float(st.st_mtime), size=int(st.st_size)))
    out.sort(key=lambda ph: (-ph.mtime, ph.rel))
    return out


def date_key(ts: float) -> str:
    return time.strftime("%Y-%m-%d", time.localtime(float(ts)))


def date_label(key: str) -> str:
    try:
        d = datetime.strptime(key, "%Y-%m-%d")
    except ValueError:
        return key
    return "%d年%d月%d日 · %s" % (d.year, d.month, d.day, WEEKDAYS[d.weekday()])


def _clamp_page(total: int, offset, limit, default_limit=60) -> tuple[int, int]:
    try:
        offset = max(0, int(offset or 0))
    except (TypeError, ValueError):
        offset = 0
    try:
        limit = int(limit or default_limit)
    except (TypeError, ValueError):
        limit = default_limit
    limit = max(1, min(limit, 500))
    if offset > total:
        offset = total
    return offset, limit


def timeline_page(photos: Sequence[Photo], offset=0, limit=60) -> dict:
    """分页返回时间线；groups 只含本页照片，day_total 是全库当天的张数。"""
    total = len(photos)
    offset, limit = _clamp_page(total, offset, limit)
    page = list(photos[offset:offset + limit])
    totals = Counter(date_key(p.mtime) for p in photos)

    groups: "OrderedDict[str, dict]" = OrderedDict()
    for p in page:
        key = date_key(p.mtime)
        g = groups.get(key)
        if g is None:
            g = {"date": key, "label": date_label(key), "day_total": totals[key], "photos": []}
            groups[key] = g
        g["photos"].append(p.to_dict())
    return {
        "total": total,
        "offset": offset,
        "limit": limit,
        "has_more": offset + len(page) < total,
        "groups": list(groups.values()),
    }


def unclassified_photos(photos: Sequence[Photo], categories) -> list[Photo]:
    """不在任何分类（含子图库）里、也不在收藏夹里的照片。

    图库根下散落的老照片与 `未分类/` 文件夹里的照片都算「未分类」；
    回收站扫描时已被排除。
    """
    folders = all_category_top_folders(categories)
    favorites = FAVORITES_DIR.casefold()
    out = []
    for p in photos:
        top = p.rel.split("/", 1)[0].casefold()
        if top in folders or top == favorites:
            continue
        out.append(p)
    return out


def unclassified_page(photos, categories, offset=0, limit=60) -> dict:
    items = unclassified_photos(photos, categories)
    total = len(items)
    offset, limit = _clamp_page(total, offset, limit)
    page = [p.to_dict() for p in items[offset:offset + limit]]
    return {
        "total": total,
        "offset": offset,
        "limit": limit,
        "has_more": offset + len(page) < total,
        "photos": page,
    }


def photo_in_folder(rel: str, folder: str) -> bool:
    """照片相对路径是否落在该目标文件夹（含子目录）内。"""
    target = str(folder or "").strip().strip("/").casefold()
    text = str(rel or "").strip("/").casefold()
    return bool(target) and (text == target or text.startswith(target + "/"))


def category_photos(photos, folder: str) -> list[Photo]:
    return [p for p in photos if photo_in_folder(p.rel, folder)]


def category_counts(photos, categories) -> list[dict]:
    counts = Counter()
    for p in photos:
        counts[p.rel.split("/", 1)[0].casefold()] += 1
    out = []
    for c in categories or []:
        folder = c.get("folder") or ""
        # 分类卡片显示整棵子树的张数（含子图库）；子图库槽位显示自己的子树。
        n = sum(1 for p in photos if photo_in_folder(p.rel, folder))
        out.append({
            "id": c.get("id", ""),
            "hotkey": c["hotkey"],
            "name": c["name"],
            "folder": folder,
            "enabled": bool(c.get("enabled")),
            "depth": folder.count("/") + 1 if folder else 0,
            "is_top": is_top_folder(folder),
            "count": n,
        })
    return out


def favorites_page(photos: Sequence[Photo], offset=0, limit=60) -> dict:
    """收藏夹照片（平铺分页，按扫描缓存的 mtime 倒序）。"""
    items = category_photos(photos, FAVORITES_DIR)
    total = len(items)
    offset, limit = _clamp_page(total, offset, limit)
    page = [p.to_dict() for p in items[offset:offset + limit]]
    return {
        "folder": FAVORITES_DIR,
        "total": total,
        "offset": offset,
        "limit": limit,
        "has_more": offset + len(page) < total,
        "photos": page,
    }


def library_counts(photos, categories, trash_count: int = 0) -> dict:
    unclassified = len(unclassified_photos(photos, categories))
    return {
        "total": len(photos),
        "unclassified": unclassified,
        "favorites": len(category_photos(photos, FAVORITES_DIR)),
        "trash": int(trash_count),
        "categories": category_counts(photos, categories),
    }


# --------------------------------------------------------------------------- 移动
def is_system_folder_name(rel) -> bool:
    """是否是三大系统实体库的目录名（未分类 / 收藏夹）。"""
    text = str(rel or "").strip().strip("/")
    return text.casefold() in (FAVORITES_DIR.casefold(), UNCLASSIFIED_DIR.casefold())


def _checked_dest(root: Path, folder: str, allow_reserved: bool = False) -> Path:
    """校验并确保分类/子图库目标目录存在（逐段防链接、隐藏、越界）。"""
    return ensure_target_dir(root, folder, allow_reserved=allow_reserved)


def _category_allows_reserved(category: dict) -> bool:
    if not isinstance(category, dict):
        return False
    folder = str(category.get("folder") or "").strip().strip("/")
    return bool(category.get("system")) or is_system_folder_name(folder)


def move_file(src: Path, dest: Path) -> Path:
    """移动单个文件；目标存在则自动改名；跨盘也能用（shutil.move）。"""
    src = Path(src)
    dest = Path(dest)
    if not src.is_file():
        raise PhotoSorterError("源文件不存在：%s" % src.name)
    dest.parent.mkdir(parents=True, exist_ok=True)
    final = dest if not dest.exists() else unique_path(dest)
    try:
        if src.resolve() == final.resolve():
            raise PhotoSorterError("照片已经在目标位置：%s" % final.name)
    except OSError:
        pass
    retry_file_op(lambda: shutil.move(str(src), str(final)))
    return final


def validate_photo_name(name, original_ext: str) -> str:
    """校验重命名后的文件名（单段、保留原扩展名、不覆盖）。

    - 没写扩展名 → 自动补回原扩展名（JPEG 还是 JPEG，绝不让扩展名说谎）；
    - 写了别的图片扩展名（png→jpg）→ 拒绝；
    - 写了非图片点后缀（如 `v1.2`）→ 当成名字的一部分，补原扩展名。
    """
    text = str(name or "").strip()
    if not text:
        raise InvalidNameError("文件名不能为空")
    if len(text) > 200:
        raise InvalidNameError("文件名不能超过 200 个字符")
    if text in (".", ".."):
        raise InvalidNameError("文件名不能是 . 或 ..")
    for ch in text:
        if ch in '<>:"/\\|?*' or ord(ch) < 32:
            raise InvalidNameError("文件名不能包含 < > : \" / \\ | ? * 或控制字符")
    if text[-1] in " .":
        raise InvalidNameError("文件名不能以空格或点结尾")
    ext = str(original_ext or "").lower()
    suffix = PurePosixPath(text).suffix.lower()
    if suffix in MEDIA_EXTS:
        if suffix != ext:
            raise InvalidNameError("重命名不能改扩展名（原文件是 %s）" % ext)
    else:
        text += ext
    if text.split(".")[0].upper() in RESERVED_NAMES:
        raise InvalidNameError("文件名不能是 Windows 设备名：%s" % text)
    return text


def rename_photo(root, rel: str, new_name, trash_dir_name: str = DEFAULT_TRASH_DIR) -> dict:
    """重命名图库里的一张照片：只改本目录内的文件名，不移动、不覆盖。

    路径穿越由 resolve_rel 兜底；回收站目录里的照片由调用方先拦截。
    """
    root_p = Path(root).resolve()
    src = resolve_rel(root_p, rel)
    rel = rel_posix(src, root_p)
    final_name = validate_photo_name(new_name, src.suffix)
    target = src.with_name(final_name)
    if not is_within(target.resolve(), root_p):
        raise InvalidPathError("重命名后的路径越出图库根")
    same_file = os.path.normcase(str(target.resolve())) == os.path.normcase(str(src.resolve()))
    if target.exists() and not same_file:
        raise InvalidNameError("已经有同名文件或文件夹：%s" % final_name)
    renamed = final_name != src.name
    if renamed:
        if same_file:
            # 纯大小写改名：先改到临时名，避免 Windows 认为“目标已存在”
            tmp = src.with_name(".__ps_rename_%s%s" % (secrets.token_hex(4), src.suffix))
            try:
                src.rename(tmp)
                tmp.rename(target)
            except OSError as e:
                if tmp.exists() and not src.exists():
                    try:
                        tmp.rename(src)
                    except OSError:
                        pass
                raise PhotoSorterError("重命名失败：%s" % e) from e
        else:
            try:
                retry_file_op(lambda: src.rename(target))
            except OSError as e:
                raise PhotoSorterError("重命名失败：%s" % e) from e
    return {
        "old_name": src.name,
        "name": final_name,
        "old_rel": rel,
        "rel": rel_posix(target, root_p),
        "renamed": renamed,
        "media_type": media_type_for(final_name),
    }


def move_to_category(root, rel: str, category: dict, trash_dir_name: str = DEFAULT_TRASH_DIR) -> dict:
    """把图库里的一张照片归到分类/子图库目录（多级目标同样安全；支持系统实体库 未分类/收藏夹）。"""
    root_p = Path(root).resolve()
    src = resolve_rel(root_p, rel)
    rel = rel_posix(src, root_p)
    allow_reserved = _category_allows_reserved(category)
    folder = validate_target_path(category["folder"], trash_dir_name,
                                  allow_reserved=allow_reserved)
    dest_dir = _checked_dest(root_p, folder, allow_reserved=allow_reserved)
    if src.parent.resolve() == dest_dir.resolve():
        raise PhotoSorterError("这张照片已经在「%s」里了" % category["name"])
    final = move_file(src, dest_dir / src.name)
    return {
        "category": category["name"],
        "hotkey": category.get("hotkey", ""),
        "target": folder,
        "src_rel": rel,
        "dest_rel": rel_posix(final, root_p),
        "renamed": final.name != src.name,
        "name": src.name,
        "dest_name": final.name,
        "media_type": media_type_for(final.name),
    }


def copy_file(src: Path, dest: Path) -> Path:
    """复制单个文件；目标存在则自动改名，绝不覆盖，保留 mtime（时间线顺序不乱）。"""
    src = Path(src)
    dest = Path(dest)
    if not src.is_file():
        raise PhotoSorterError("源文件不存在：%s" % src.name)
    if dest.parent.exists() and not dest.parent.is_dir():
        raise PhotoSorterError("复制目标不是文件夹：%s" % dest.parent.name)
    dest.parent.mkdir(parents=True, exist_ok=True)
    final = dest if not dest.exists() else unique_path(dest)
    try:
        if src.resolve() == final.resolve():
            raise PhotoSorterError("复制目标就是原文件：%s" % final.name)
    except OSError:
        pass
    try:
        retry_file_op(lambda: shutil.copy2(str(src), str(final)))
    except OSError as e:
        # 复制中途失败会留下半个文件：清掉它，绝不让图库里多出损坏副本
        try:
            if final.exists():
                final.unlink()
        except OSError:
            pass
        raise PhotoSorterError("复制失败：%s（%s）" % (src.name, e)) from e
    return final


COPY_IDENTITY_CHANGED_MSG = "副本已被外部修改/替换，为防误删跳过"
COPY_NO_FINGERPRINT_MSG = "副本缺少身份校验记录，为防误删跳过"


def file_fingerprint(path) -> dict:
    """记录已落地副本的身份指纹 `(size, mtime_ns)`。

    只接受普通文件：用 lstat 核对，目录、符号链接、junction 一律拒绝。
    """
    p = Path(path)
    try:
        if p.is_symlink() or (hasattr(os.path, "isjunction") and os.path.isjunction(p)):
            raise PhotoSorterError("不是普通文件（符号链接/junction）：%s" % p.name)
        st = os.lstat(p)
    except FileNotFoundError as e:
        raise PhotoSorterError("副本不存在：%s" % p.name) from e
    except OSError as e:
        raise PhotoSorterError("副本读不到：%s（%s）" % (p.name, e)) from e
    if not stat_mod.S_ISREG(st.st_mode):
        raise PhotoSorterError("不是普通文件：%s" % p.name)
    return {"size": int(st.st_size), "mtime_ns": int(st.st_mtime_ns)}


def verify_copy_identity(path, size, mtime_ns):
    """核对副本是否仍是复制落地时的那个普通文件。

    返回 `(status, reason)`：status 为 `"ok"` / `"missing"` / `"changed"`。
    绝不跟随符号链接/junction；目标变成目录或链接一律判 changed 拒绝删除。
    """
    p = Path(path)
    try:
        if p.is_symlink() or (hasattr(os.path, "isjunction") and os.path.isjunction(p)):
            return "changed", "%s：%s（已变成符号链接/junction）" % (
                COPY_IDENTITY_CHANGED_MSG, p.name)
        st = os.lstat(p)
    except FileNotFoundError:
        return "missing", "副本已不存在：%s" % p.name
    except OSError as e:
        return "changed", "%s：%s（读不到：%s）" % (COPY_IDENTITY_CHANGED_MSG, p.name, e)
    if stat_mod.S_ISLNK(st.st_mode) or not stat_mod.S_ISREG(st.st_mode):
        return "changed", "%s：%s（已不是普通文件）" % (COPY_IDENTITY_CHANGED_MSG, p.name)
    if size is None or mtime_ns is None:
        return "changed", "%s：%s（缺少 size/mtime_ns）" % (COPY_NO_FINGERPRINT_MSG, p.name)
    try:
        want_size = int(size)
        want_mtime = int(mtime_ns)
    except (TypeError, ValueError):
        return "changed", "%s：%s（指纹格式非法）" % (COPY_NO_FINGERPRINT_MSG, p.name)
    if int(st.st_size) != want_size or int(st.st_mtime_ns) != want_mtime:
        return "changed", "%s：%s（大小或修改时间已变化）" % (
            COPY_IDENTITY_CHANGED_MSG, p.name)
    return "ok", ""


def undo_rel_path(root, rel: str) -> Path:
    """内部撤回用：把记录里的相对路径解析为图库内绝对路径（不跟随链接）。

    不要求目标存在；但任何一段是符号链接/junction、或含越界/盘符/NUL 一律拒绝，
    避免撤回删副本时被外部替换的链接骗到图库外。
    """
    root_p = Path(root).resolve()
    text = str(rel or "").replace("\\", "/")
    if not text or "\x00" in text or ":" in text or text.startswith("/"):
        raise InvalidPathError("撤回路径非法：%s" % (rel or "（空路径）"))
    parts = [p for p in text.split("/") if p not in ("", ".")]
    if not parts or any(p == ".." for p in parts):
        raise InvalidPathError("撤回路径含越界路径段：%s" % rel)
    cur = root_p
    for part in parts:
        cur = cur / part
        try:
            if cur.is_symlink() or (hasattr(os.path, "isjunction") and os.path.isjunction(cur)):
                raise InvalidPathError("撤回路径不能经过符号链接/junction：%s（%s）"
                                       % (part, COPY_IDENTITY_CHANGED_MSG))
        except OSError as e:
            raise InvalidPathError("撤回路径读不到：%s（%s）" % (part, e)) from e
    try:
        resolved = cur.resolve()
    except OSError as e:
        raise InvalidPathError("撤回路径无法解析：%s（%s）" % (rel, e)) from e
    if not is_within(resolved, root_p):
        raise InvalidPathError("撤回路径越出图库根：%s" % rel)
    return cur


def copy_to_category(root, rel: str, category: dict,
                     trash_dir_name: str = DEFAULT_TRASH_DIR) -> dict:
    """把图库里的一张照片复制到类目子目录（原照片保留在原地；支持系统实体库 未分类/收藏夹）。"""
    root_p = Path(root).resolve()
    src = resolve_rel(root_p, rel)
    rel = rel_posix(src, root_p)
    allow_reserved = _category_allows_reserved(category)
    folder = validate_target_path(category["folder"], trash_dir_name,
                                  allow_reserved=allow_reserved)
    if photo_in_folder(rel, folder):
        raise PhotoSorterError("这张照片已经在「%s」里了，不能复制到同一分类" % category["name"])
    dest_dir = _checked_dest(root_p, folder, allow_reserved=allow_reserved)
    final = copy_file(src, dest_dir / src.name)
    fp = file_fingerprint(final)
    return {
        "category": category["name"],
        "hotkey": category.get("hotkey", ""),
        "target": folder,
        "mode": "copy",
        "src_rel": rel,
        "dest_rel": rel_posix(final, root_p),
        "renamed": final.name != src.name,
        "name": src.name,
        "dest_name": final.name,
        "media_type": media_type_for(final.name),
        "size": fp["size"],
        "mtime_ns": fp["mtime_ns"],
    }


def _same_file_bytes(a: Path, b: Path) -> bool:
    """流式逐块比较两个已校验的普通文件内容是否完全一致（只读，不跟随链接）。"""
    try:
        with open(a, "rb") as fa, open(b, "rb") as fb:
            while True:
                ca = fa.read(1024 * 1024)
                cb = fb.read(1024 * 1024)
                if ca != cb:
                    return False
                if not ca:
                    return True
    except OSError:
        return False


def find_existing_favorite_copy(dest_dir: Path, src: Path):
    """在收藏夹根目录找源文件的同一份收藏副本（扩展名 + 大小 + 内容逐字节一致）。

    Item 113：手机端重复上滑收藏（或 App 重启后再次上滑）不应反复生成 `xxx (2).jpg` 副本；
    同名但内容不同/被外部改过的旧副本不算命中，仍由 copy_file 自动改名、绝不覆盖。
    只读 lstat + 流式比较，绝不跟随符号链接/junction。
    """
    dest_dir = Path(dest_dir)
    src = Path(src)
    try:
        st = os.lstat(src)
    except OSError:
        return None
    if not stat_mod.S_ISREG(st.st_mode):
        return None
    if not dest_dir.is_dir():
        return None
    try:
        entries = sorted(dest_dir.iterdir(), key=lambda p: (p.name != src.name, p.name.casefold()))
    except OSError:
        return None
    for cand in entries:
        try:
            cst = os.lstat(cand)
        except OSError:
            continue
        if not stat_mod.S_ISREG(cst.st_mode):
            continue
        if int(cst.st_size) != int(st.st_size):
            continue
        if cand.suffix.lower() != src.suffix.lower():
            continue
        if _same_file_bytes(cand, src):
            return cand
    return None


def copy_to_favorites(root, rel: str) -> dict:
    """收藏 = 复制到固定保留目录 `收藏夹`，原照片永远保留在原处。

    若收藏夹里已有与源文件逐字节一致的副本（例如同一张照片被重复收藏），
    直接返回已有副本并标记 `already: True`，不再生成 `xxx (2).jpg`。
    """
    root_p = Path(root).resolve()
    src = resolve_rel(root_p, rel)
    rel = rel_posix(src, root_p)
    if rel.split("/", 1)[0].casefold() == FAVORITES_DIR.casefold():
        raise PhotoSorterError("这张照片已经在收藏夹里了")
    raw_dest = root_p / FAVORITES_DIR
    if (raw_dest.is_symlink()
            or (hasattr(os.path, "isjunction") and os.path.isjunction(raw_dest))):
        raise InvalidPathError("收藏夹目录本身是符号链接/junction，程序不操作")
    dest_dir = raw_dest.resolve()
    if not is_within(dest_dir, root_p):
        raise InvalidPathError("收藏夹目录越出图库根")
    if dest_dir.exists() and not dest_dir.is_dir():
        raise PhotoSorterError("图库下的「%s」不是文件夹，不能当收藏夹" % FAVORITES_DIR)
    if dest_dir.exists() and has_hidden_or_system_attr(dest_dir):
        raise PhotoSorterError("「%s」带隐藏/系统属性，程序不往里复制" % FAVORITES_DIR)
    existing = find_existing_favorite_copy(dest_dir, src)
    if existing is not None:
        fp = file_fingerprint(existing)
        return {
            "category": FAVORITES_DIR,
            "hotkey": "",
            "mode": "copy",
            "src_rel": rel,
            "dest_rel": rel_posix(existing, root_p),
            "renamed": existing.name != src.name,
            "name": src.name,
            "dest_name": existing.name,
            "media_type": media_type_for(existing.name),
            "size": fp["size"],
            "mtime_ns": fp["mtime_ns"],
            "already": True,
        }
    final = copy_file(src, dest_dir / src.name)
    fp = file_fingerprint(final)
    return {
        "category": FAVORITES_DIR,
        "hotkey": "",
        "mode": "copy",
        "src_rel": rel,
        "dest_rel": rel_posix(final, root_p),
        "renamed": final.name != src.name,
        "name": src.name,
        "dest_name": final.name,
        "media_type": media_type_for(final.name),
        "size": fp["size"],
        "mtime_ns": fp["mtime_ns"],
        "already": False,
    }


def _check_restore_dir_segment(path: Path, label: str) -> None:
    """还原目标路径的目录段校验：拒绝符号链接/junction、隐藏/系统属性。"""
    try:
        if path.is_symlink() or (hasattr(os.path, "isjunction") and os.path.isjunction(path)):
            raise InvalidPathError("还原目标路径不能经过符号链接/junction：%s" % label)
    except OSError as e:
        raise InvalidPathError("还原目标路径读不到：%s（%s）" % (label, e)) from e
    if has_hidden_or_system_attr(path):
        raise InvalidPathError("还原目标目录带隐藏/系统属性，程序不操作：%s" % label)


def _prepare_restore_target(root_p: Path, original_rel: str,
                            trash_dir_name: str = DEFAULT_TRASH_DIR) -> Path:
    """校验并准备还原目标路径（逐段创建缺失父目录，绝不穿过链接/隐藏目录）。

    与 validate_target_path 不同：这里的目标来自历史路径，可能包含以点开头或
    保留名的合法目录（例如 收藏夹/未分类），因此只拦越界、链接与隐藏/系统属性，
    不按分类命名规则限制。
    """
    original_rel = str(original_rel).replace("\\", "/")
    parts = [p for p in original_rel.split("/") if p not in ("", ".")]
    if not parts or ".." in parts or ":" in original_rel:
        raise InvalidPathError("原路径非法：%s" % original_rel)
    if parts[0].casefold() == str(trash_dir_name).casefold():
        raise InvalidPathError("还原目标不能落进回收站：%s" % original_rel)
    cur = root_p
    try:
        for part in parts[:-1]:
            cur = cur / part
            _check_restore_dir_segment(cur, part)
            if not cur.exists():
                _mkdir_existing_ok(cur)
                _check_restore_dir_segment(cur, part)
            if not cur.is_dir():
                raise PhotoSorterError("还原目标路径里的「%s」不是文件夹" % part)
    except OSError as e:
        raise InvalidPathError("还原目标目录建不了：%s（%s）" % (original_rel, e)) from e
    target = cur / parts[-1]
    try:
        if target.is_symlink() or (hasattr(os.path, "isjunction") and os.path.isjunction(target)):
            raise InvalidPathError("还原目标不能是符号链接/junction：%s" % parts[-1])
    except OSError as e:
        raise InvalidPathError("还原目标读不到：%s（%s）" % (parts[-1], e)) from e
    if not is_within(target.resolve(), root_p):
        raise InvalidPathError("原路径越出图库根")
    return target


def restore_path(root, rel: str, original_rel: str,
                 trash_dir_name: str = DEFAULT_TRASH_DIR) -> dict:
    """把 rel 移回 original_rel（撤回 / 回收站还原共用）。原位置被占则自动改名。"""
    root_p = Path(root).resolve()
    src = resolve_rel(root_p, rel)
    original_rel = str(original_rel).replace("\\", "/")
    parts = [p for p in original_rel.split("/") if p not in ("", ".")]
    target = _prepare_restore_target(root_p, original_rel, trash_dir_name)
    final = move_file(src, target)
    return {
        "restored_rel": rel_posix(final, root_p),
        "requested_rel": original_rel,
        "renamed": final.name != parts[-1],
        "name": final.name,
        "media_type": media_type_for(final.name),
    }


# --------------------------------------------------------------------------- 子图库
def add_subalbum(root, parent_rel, name, trash_dir_name: str = DEFAULT_TRASH_DIR) -> dict:
    """在分类（或已有子图库）里新建一级子图库（安全目录校验 + 防重名覆盖）。"""
    parent = ensure_target_dir(root, parent_rel, trash_dir_name)
    text = validate_folder_name(name, trash_dir_name)
    rel = rel_posix(parent, root) + "/" + text
    target = parent / text
    if target.exists():
        raise InvalidNameError("这个位置已经有同名文件夹/子图库：%s" % text)
    try:
        target.mkdir()
    except OSError as e:
        raise PhotoSorterError("子图库创建失败：%s（%s）" % (text, e)) from e
    return {"rel": rel, "name": text, "parent": rel_posix(parent, root)}


def rename_subalbum(root, rel, new_name, trash_dir_name: str = DEFAULT_TRASH_DIR) -> dict:
    """重命名子图库目录；只改最后一级名字，绝不合并两个目录。"""
    parts = validate_target_path(rel, trash_dir_name).split("/")
    if len(parts) < 2:
        raise InvalidNameError("只能重命名分类里的子图库")
    src = resolve_target_dir(root, rel, trash_dir_name, must_exist=True)
    text = validate_folder_name(new_name, trash_dir_name)
    dest = src.with_name(text)
    same = os.path.normcase(str(src)) == os.path.normcase(str(dest))
    if dest.exists() and not same:
        raise InvalidNameError("这个位置已经有同名文件夹/子图库：%s" % text)
    renamed = src.name != text
    if renamed:
        if same:
            tmp = src.with_name(".__ps_subalbum_%s" % secrets.token_hex(4))
            try:
                src.rename(tmp)
                tmp.rename(dest)
            except OSError as e:
                if tmp.exists() and not src.exists():
                    try:
                        tmp.rename(src)
                    except OSError:
                        pass
                raise PhotoSorterError("子图库重命名失败：%s" % e) from e
        else:
            try:
                src.rename(dest)
            except OSError as e:
                raise PhotoSorterError("子图库重命名失败：%s" % e) from e
    parent_rel = "/".join(parts[:-1])
    return {
        "old_rel": "/".join(parts),
        "rel": rel_posix(dest, root),
        "old_name": parts[-1],
        "name": text,
        "parent": parent_rel,
        "renamed": renamed,
    }


def _checked_dir_source(root, rel, trash_dir_name: str = DEFAULT_TRASH_DIR) -> tuple[Path, str]:
    """校验「用户图库/子图库」源目录：非保留目录、真实存在、逐段防链接。"""
    text = validate_target_path(rel, trash_dir_name)
    if top_folder_of(text).casefold() in {n.casefold() for n in RESERVED_TOP_DIRS}:
        raise InvalidNameError("保留目录不能当图库移动/复制：%s" % text)
    if top_folder_of(text).casefold() == str(trash_dir_name).casefold():
        raise InvalidPathError("回收站目录不能当图库移动/复制：%s" % text)
    src = resolve_target_dir(root, text, trash_dir_name, must_exist=True)
    if not src.is_dir():
        raise PhotoSorterError("图库目录不存在或不是文件夹：%s" % text)
    return src, text


def _checked_dir_parent(root, parent_rel, trash_dir_name: str = DEFAULT_TRASH_DIR) -> tuple[Path, str]:
    """校验移动/复制目标父目录（必须是已存在的一级分类/子图库）。"""
    text = validate_target_path(parent_rel, trash_dir_name)
    if top_folder_of(text).casefold() in {n.casefold() for n in RESERVED_TOP_DIRS}:
        raise InvalidNameError("保留目录不能当目标图库：%s" % text)
    parent = resolve_target_dir(root, text, trash_dir_name, must_exist=True)
    if not parent.is_dir():
        raise PhotoSorterError("目标图库不存在或不是文件夹：%s" % text)
    return parent, text


def _guard_dir_destination(src: Path, parent: Path, dest: Path) -> None:
    """禁止把目录移动/复制到自身或自己的子目录里（防循环）。"""
    src_r = src.resolve()
    parent_r = parent.resolve()
    if parent_r == src_r or is_within(parent_r, src_r):
        raise InvalidPathError("不能把图库移动/复制到自身或它的子目录里")
    dest_r = dest.resolve()
    if dest_r == src_r or is_within(dest_r, src_r):
        raise InvalidPathError("不能把图库移动/复制到自身或它的子目录里")


def move_directory(root, rel, target_parent, trash_dir_name: str = DEFAULT_TRASH_DIR) -> dict:
    """把整个一级图库/子图库移动到另一个图库下（同级改名/防覆盖/防循环）。"""
    root_p = Path(root).resolve()
    src, rel = _checked_dir_source(root_p, rel, trash_dir_name)
    parent, parent_rel = _checked_dir_parent(root_p, target_parent, trash_dir_name)
    if parent.resolve() == src.parent.resolve():
        raise PhotoSorterError("图库已经在目标位置，不需要移动")
    dest = unique_path(parent / src.name)
    _guard_dir_destination(src, parent, dest)
    if not is_within(dest, root_p):
        raise InvalidPathError("目标目录越出图库根")
    old_rel = rel
    try:
        shutil.move(str(src), str(dest))
    except OSError as e:
        raise PhotoSorterError("图库移动失败：%s（%s）" % (src.name, e)) from e
    return {
        "old_rel": old_rel,
        "new_rel": rel_posix(dest, root_p),
        "parent": parent_rel,
        "name": dest.name,
        "renamed_collision": dest.name != src.name,
    }


def _copy_tree_safe(src: Path, dest: Path) -> dict:
    """复制整个目录（不跟随符号链接/junction，跳过隐藏/系统子目录）。

    只复制普通文件；中途失败清掉半成品，绝不在图库里留残缺目录。
    返回已复制文件的 `manifest`（相对路径 + size + mtime_ns）与 `dirs_manifest`，
    供撤回时逐项做身份校验，绝不直接 rmtree 整个副本目录。
    """
    src = Path(src)
    dest = Path(dest)
    files = 0
    dirs = 0
    manifest: list[dict] = []
    dirs_manifest: list[str] = []
    try:
        dest.mkdir()
        for dirpath, dirnames, filenames in os.walk(str(src), followlinks=False):
            cur = Path(dirpath)
            rel_dir = cur.relative_to(src)
            keep = []
            for name in dirnames:
                full = cur / name
                try:
                    if full.is_symlink() or (hasattr(os.path, "isjunction") and os.path.isjunction(full)):
                        continue
                    if has_hidden_or_system_attr(full):
                        continue
                except OSError:
                    continue
                target_dir = dest / rel_dir / name
                target_dir.mkdir(exist_ok=True)
                dirs += 1
                dirs_manifest.append((rel_dir / name).as_posix())
                keep.append(name)
            dirnames[:] = keep
            for name in filenames:
                full = cur / name
                try:
                    st = os.lstat(full)
                except OSError:
                    continue
                if not stat_mod.S_ISREG(st.st_mode):
                    continue
                target_file = dest / rel_dir / name
                shutil.copy2(str(full), str(target_file))
                files += 1
                try:
                    fp = file_fingerprint(target_file)
                except PhotoSorterError:
                    continue
                manifest.append({
                    "rel": (rel_dir / name).as_posix(),
                    "size": fp["size"],
                    "mtime_ns": fp["mtime_ns"],
                })
    except Exception:
        shutil.rmtree(dest, ignore_errors=True)
        raise
    return {"files": files, "dirs": dirs, "manifest": manifest,
            "dirs_manifest": dirs_manifest}


def copy_directory(root, rel, target_parent=None, favorites: bool = False,
                   trash_dir_name: str = DEFAULT_TRASH_DIR) -> dict:
    """把整个图库/子图库复制到另一个图库下，或复制进固定 `收藏夹`。

    - `favorites=True`：复制到 `<图库>/收藏夹/<目录名>`，原目录与照片完全不动；
    - 否则复制到 `target_parent/<目录名>`；
    - 同名自动 `(2)`，绝不覆盖；禁止复制到自身/子目录。
    """
    root_p = Path(root).resolve()
    src, rel = _checked_dir_source(root_p, rel, trash_dir_name)
    if favorites:
        if top_folder_of(rel).casefold() == FAVORITES_DIR.casefold():
            raise PhotoSorterError("这个目录已经在收藏夹里了")
        parent = resolve_target_dir(root_p, FAVORITES_DIR, trash_dir_name,
                                    create=True, allow_reserved=True)
        parent_rel = FAVORITES_DIR
    else:
        if not target_parent:
            raise InvalidNameError("缺少目标图库")
        parent, parent_rel = _checked_dir_parent(root_p, target_parent, trash_dir_name)
    dest = unique_path(parent / src.name)
    _guard_dir_destination(src, parent, dest)
    if not is_within(dest, root_p):
        raise InvalidPathError("目标目录越出图库根")
    stats = _copy_tree_safe(src, dest)
    return {
        "src_rel": rel,
        "dest_rel": rel_posix(dest, root_p),
        "parent": parent_rel,
        "name": dest.name,
        "renamed_collision": dest.name != src.name,
        "files": stats["files"],
        "dirs": stats["dirs"],
        "manifest": stats["manifest"],
        "dirs_manifest": stats["dirs_manifest"],
    }


def restore_directory(root, rel, original_rel, trash_dir_name: str = DEFAULT_TRASH_DIR) -> dict:
    """把目录移回原相对路径（目录移动撤回用）；原位置被占则自动改名。"""
    root_p = Path(root).resolve()
    src, rel = _checked_dir_source(root_p, rel, trash_dir_name)
    text = str(original_rel or "").replace("\\", "/").strip("/")
    parts = [p for p in text.split("/") if p]
    if not parts or any(p in ("", ".", "..") for p in parts) or ":" in text:
        raise InvalidPathError("原目录路径非法：%s" % original_rel)
    parent_rel = "/".join(parts[:-1])
    parent = resolve_target_dir(root_p, parent_rel, trash_dir_name, create=True) \
        if parent_rel else root_p
    target = parent / parts[-1]
    if not is_within(target.resolve(), root_p):
        raise InvalidPathError("原目录路径越出图库根")
    final = unique_path(target) if target.exists() else target
    _guard_dir_destination(src, parent, final)
    try:
        shutil.move(str(src), str(final))
    except OSError as e:
        raise PhotoSorterError("目录还原失败：%s（%s）" % (src.name, e)) from e
    return {
        "restored_rel": rel_posix(final, root_p),
        "requested_rel": text,
        "renamed": final.name != parts[-1],
        "name": final.name,
    }


def _real_subdirs_postorder(dest: Path) -> list[Path]:
    """收集 dest 下所有真实子目录（跳过符号链接/junction/隐藏目录），从最深向上返回。"""
    out: list[Path] = []

    def walk(d: Path) -> None:
        try:
            entries = list(os.scandir(d))
        except OSError:
            return
        for entry in entries:
            try:
                full = Path(entry.path)
                if full.is_symlink() or (hasattr(os.path, "isjunction") and os.path.isjunction(full)):
                    continue
                if has_hidden_or_system_attr(full):
                    continue
                if not entry.is_dir(follow_symlinks=False):
                    continue
            except OSError:
                continue
            walk(full)
            out.append(full)

    walk(dest)
    return out


def _leftover_files_under(dest: Path, limit: int = 20) -> list[str]:
    """列出副本目录里还剩下的普通文件/链接（相对路径，供撤回提示原因）。"""
    out: list[str] = []

    def walk(d: Path) -> None:
        if len(out) >= limit:
            return
        try:
            entries = list(os.scandir(d))
        except OSError:
            return
        for entry in entries:
            if len(out) >= limit:
                return
            full = Path(entry.path)
            try:
                if full.is_symlink() or (hasattr(os.path, "isjunction") and os.path.isjunction(full)):
                    out.append(full.relative_to(dest).as_posix())
                    continue
                if entry.is_dir(follow_symlinks=False):
                    if has_hidden_or_system_attr(full):
                        out.append(full.relative_to(dest).as_posix())
                        continue
                    walk(full)
                else:
                    out.append(full.relative_to(dest).as_posix())
            except (OSError, ValueError):
                continue

    walk(dest)
    return out


def undo_copy_directory(root, dest_rel, manifest, trash_dir_name: str = DEFAULT_TRASH_DIR,
                        dirs_manifest=None) -> dict:
    """撤回目录复制：逐项校验指纹只删未改动的副本文件，再自底向上 rmdir 真正空的目录。

    绝不使用 shutil.rmtree：
      - 被外部修改/替换、或变成目录/链接的副本文件一律保留并给出原因；
      - 复制后用户往目录里放的新文件完整保留；
      - 只清理清单里由本次复制创建的目录，且只在真正为空时 rmdir。
    """
    root_p = Path(root).resolve()
    try:
        dest = resolve_target_dir(root_p, dest_rel, trash_dir_name, must_exist=True,
                                  allow_reserved=True)
    except InvalidPathError as e:
        text = str(e)
        if "符号链接" in text or "junction" in text:
            raise InvalidPathError("%s（%s）" % (text, COPY_IDENTITY_CHANGED_MSG)) from e
        raise
    if dest == root_p or not is_within(dest, root_p):
        raise InvalidPathError("拒绝删除越出图库的目录：%s" % dest_rel)
    if dest.is_symlink() or (hasattr(os.path, "isjunction") and os.path.isjunction(dest)):
        raise InvalidPathError("目录副本不支持符号链接/junction：%s" % dest_rel)
    if not dest.is_dir():
        raise PhotoSorterError("目录副本不是文件夹：%s" % dest_rel)
    if not isinstance(manifest, (list, tuple)):
        raise PhotoSorterError("目录副本缺少身份校验清单，为防误删跳过：%s" % dest_rel)

    removed_files: list[str] = []
    missing: list[str] = []
    skipped: list[dict] = []
    errors: list[str] = []
    protected: set[str] = set()
    seen: set[str] = set()

    for raw in manifest:
        if not isinstance(raw, dict):
            errors.append("目录副本清单条目非法：%r" % (raw,))
            continue
        rel = str(raw.get("rel") or "").replace("\\", "/")
        if not rel or "\x00" in rel or ":" in rel or rel.startswith("/"):
            errors.append("目录副本清单路径非法：%s" % (rel or "（空）"))
            continue
        parts = [p for p in rel.split("/") if p not in ("", ".")]
        if not parts or any(p == ".." for p in parts):
            errors.append("目录副本清单路径越界：%s" % rel)
            continue
        norm_rel = "/".join(parts)
        key = norm_rel.casefold()
        if key in seen:
            continue
        seen.add(key)

        # 逐段确认中间目录都是真实目录（不跟随链接），再核对文件指纹
        cur = dest
        blocked = ""
        for part in parts[:-1]:
            cur = cur / part
            try:
                if cur.is_symlink() or (hasattr(os.path, "isjunction") and os.path.isjunction(cur)):
                    blocked = "%s：%s（路径经过符号链接/junction）" % (
                        COPY_IDENTITY_CHANGED_MSG, norm_rel)
                    break
                if not cur.exists() or not cur.is_dir():
                    blocked = "__MISSING_DIR__"
                    break
            except OSError as e:
                blocked = "%s：%s（读不到：%s）" % (COPY_IDENTITY_CHANGED_MSG, norm_rel, e)
                break
        if blocked == "__MISSING_DIR__":
            missing.append(norm_rel)
            continue
        if blocked:
            skipped.append({"rel": norm_rel, "reason": blocked})
            protected.add(key)
            continue

        target = cur / parts[-1]
        status, reason = verify_copy_identity(target, raw.get("size"), raw.get("mtime_ns"))
        if status == "missing":
            missing.append(norm_rel)
            continue
        if status == "changed":
            skipped.append({"rel": norm_rel, "reason": reason})
            protected.add(key)
            continue
        try:
            unlink_file(target)
            removed_files.append(norm_rel)
        except OSError as e:
            errors.append("删除副本失败：%s（%s）" % (norm_rel, e))
            protected.add(key)

    # 只清理真正为空的目录，自底向上 rmdir；绝不跟随/删除符号链接与 junction。
    allowed_dirs = None
    if isinstance(dirs_manifest, (list, tuple)):
        allowed_dirs = set()
        for d in dirs_manifest:
            text = str(d or "").replace("\\", "/").strip("/")
            if not text or "\x00" in text or ":" in text:
                continue
            bits = [p for p in text.split("/") if p not in ("", ".")]
            if not bits or any(p == ".." for p in bits):
                continue
            allowed_dirs.add("/".join(bits).casefold())
    dirs_removed = 0
    if dest.exists() and dest.is_dir():
        for d in _real_subdirs_postorder(dest):
            try:
                rel_d = d.relative_to(dest).as_posix().casefold()
            except ValueError:
                continue
            if rel_d in protected:
                continue
            if allowed_dirs is not None and rel_d not in allowed_dirs:
                continue                  # 用户新增的目录不替用户删
            try:
                os.rmdir(d)
                dirs_removed += 1
            except OSError:
                pass

    dest_removed = False
    if dest.exists() and dest.is_dir():
        try:
            os.rmdir(dest)
            dest_removed = True
        except OSError:
            dest_removed = False
    leftover = [] if not dest.exists() else _leftover_files_under(dest)
    return {
        "dest_rel": str(dest_rel),
        "dest_removed": dest_removed,
        "files_removed": len(removed_files),
        "removed_files": removed_files,
        "missing": missing,
        "skipped": skipped,
        "errors": errors,
        "dirs_removed": dirs_removed,
        "leftover_files": leftover,
    }


def remap_slot_prefix(categories, old_prefix: str, new_prefix: str,
                      trash_dir_name: str = DEFAULT_TRASH_DIR) -> tuple[list[dict], int]:
    """把快捷槽里指向 old_prefix（含其下所有子路径）的目标改到 new_prefix。"""
    cleaned = normalize_categories(categories, trash_dir_name)
    old_cf = str(old_prefix or "").casefold()
    new_prefix = str(new_prefix or "").strip()
    if not old_cf or not new_prefix:
        return cleaned, 0
    changed = 0
    old_leaf = target_name(old_prefix)
    new_leaf = target_name(new_prefix)
    for c in cleaned:
        folder = str(c.get("folder") or "")
        folded = folder.casefold()
        if folded == old_cf:
            c["folder"] = new_prefix
            if str(c.get("name") or "").casefold() == old_leaf.casefold():
                c["name"] = new_leaf
            changed += 1
        elif folded.startswith(old_cf + "/"):
            c["folder"] = new_prefix + folder[len(old_prefix):]
            changed += 1
    return cleaned, changed


def drop_slots_under(categories, prefix: str,
                     trash_dir_name: str = DEFAULT_TRASH_DIR) -> tuple[list[dict], list[dict]]:
    """删除目录前，把指向该目录（含其下子目录）的快捷槽全部移除。"""
    cleaned = normalize_categories(categories, trash_dir_name)
    pre = str(prefix or "").strip().casefold()
    if not pre:
        return cleaned, []
    keep, dropped = [], []
    for c in cleaned:
        folded = str(c.get("folder") or "").casefold()
        if folded == pre or folded.startswith(pre + "/"):
            dropped.append(dict(c))
        else:
            keep.append(c)
    return keep, dropped


def targets_tree(root, categories, photos=None, trash_dir_name: str = DEFAULT_TRASH_DIR,
                 max_depth: int = 8, max_targets: int = 2000) -> dict:
    """列出所有可作为归类目标的位置：每个顶级分类 + 其下所有真实子图库（多级）。

    只读、不跟随符号链接/junction、跳过隐藏/系统目录；数量有上限，避免病态目录
    把界面撑爆。带 hotkey 的槽位会标注出来，前端据此显示快捷键。
    """
    root_p = Path(root).resolve()
    slot_by_folder = {}
    for c in categories or []:
        slot_by_folder[str(c.get("folder") or "").casefold()] = c

    targets: list[dict] = []
    seen: set[str] = set()
    truncated = False

    def add(path_rel: str, name: str, depth: int) -> None:
        nonlocal truncated
        if len(targets) >= max_targets:
            truncated = True
            return
        key = path_rel.casefold()
        if key in seen:
            return
        seen.add(key)
        slot = slot_by_folder.get(key)
        targets.append({
            "path": path_rel,
            "name": name,
            "depth": depth,
            "is_top": depth == 1,
            "hotkey": slot.get("hotkey") if slot else "",
            "slot_id": slot.get("id") if slot else "",
            "count": sum(1 for p in (photos or []) if photo_in_folder(p.rel, path_rel)),
        })

    def walk(dir_path: Path, rel: str, depth: int) -> None:
        nonlocal truncated
        if depth >= max_depth or len(targets) >= max_targets:
            truncated = True
            return
        try:
            entries = sorted(os.scandir(dir_path), key=lambda e: e.name.casefold())
        except OSError:
            return
        for entry in entries:
            try:
                if not entry.is_dir(follow_symlinks=False):
                    continue
                full = Path(entry.path)
                if _skip_dir(entry.name, full, trash_dir_name):
                    continue
            except OSError:
                continue
            child_rel = rel + "/" + entry.name
            add(child_rel, entry.name, depth + 1)
            walk(Path(entry.path), child_rel, depth + 1)

    for c in categories or []:
        folder = str(c.get("folder") or "")
        if not folder or not is_top_folder(folder):
            continue
        add(folder, c.get("name") or target_name(folder), 1)
        try:
            top = root_p / folder
            if top.is_dir() and not top.is_symlink() \
                    and not (hasattr(os.path, "isjunction") and os.path.isjunction(top)):
                walk(top, folder, 1)
        except OSError:
            continue
    return {"targets": targets, "truncated": truncated}


# --------------------------------------------------------------------------- 投喂图库
def _validate_feed_source(raw):
    """投喂源路径校验：只接受本机绝对路径；拒绝 UNC/设备路径与相对路径。"""
    text = str(raw or "").strip().strip('"')
    if not text:
        raise InvalidPathError("投喂路径不能为空")
    if "\x00" in text:
        raise InvalidPathError("投喂路径含非法字符（NUL）")
    if text.startswith("\\\\") or text.startswith("//"):
        raise InvalidPathError("投喂不接受网络共享/UNC 路径：%s" % text)
    p = Path(text).expanduser()
    if not p.is_absolute():
        raise InvalidPathError("投喂只接受本机绝对路径：%s" % text)
    drive, _ = os.path.splitdrive(str(p))
    if os.name == "nt" and (not drive or len(drive) != 2):
        raise InvalidPathError("投喂只接受带盘符的本机路径：%s" % text)
    try:
        return p.resolve()
    except OSError as e:
        raise InvalidPathError("投喂路径无法解析：%s" % e) from e


def verify_image_file(path) -> tuple[bool, str]:
    """尽力校验是不是能解开的图片；没有 Pillow 时只按扩展名放行并如实标注。"""
    if not PIL_AVAILABLE:
        return True, "没有 Pillow，未做损坏校验"
    try:
        with _PILImage.open(str(path)) as im:
            im.verify()
        return True, ""
    except Exception as e:                                      # noqa: BLE001
        return False, "图片损坏或无法解码：%s" % e


def verify_media_file(path) -> tuple[bool, str]:
    """投喂校验：图片用 Pillow 解码校验；视频不依赖重型解码器，只校验非空。

    视频内容是否可播放由浏览器/Windows Shell 在展示时兜底（缩略图失败回退占位图），
    投喂阶段绝不因为缺 ffmpeg/cv2 就把正常视频拒之门外。
    """
    if is_video_name(str(path)):
        try:
            if Path(path).stat().st_size <= 0:
                return False, "视频文件为空或损坏：%s" % Path(path).name
        except OSError as e:
            return False, "视频文件读不到：%s" % e
        return True, "视频按扩展名与文件大小校验"
    return verify_image_file(path)


def _feed_subdirs(root, dest_rel: str, rel_dirs, trash_dir_name: str) -> Path:
    """在未分类下安全创建（可选的）保留子目录，返回最终目标目录。"""
    clean = []
    for part in rel_dirs or ():
        name = validate_folder_name(part, trash_dir_name)
        if name.casefold() in {n.casefold() for n in RESERVED_TOP_DIRS}:
            raise InvalidNameError("子目录不能使用保留名：%s" % name)
        clean.append(name)
    rel = dest_rel + (("/" + "/".join(clean)) if clean else "")
    return ensure_target_dir(root, rel, trash_dir_name, allow_reserved=True)


def ingest_file(root, src, dest_rel: str = UNCLASSIFIED_DIR, rel_dirs=(),
                trash_dir_name: str = DEFAULT_TRASH_DIR, verify: bool = True,
                mtime: float | None = None, dest_name: str | None = None) -> dict:
    """把一张外部图片/视频复制进图库（默认 `未分类/`），保留原格式、扩展名与 mtime。

    - 同名绝不覆盖：`xxx (2).jpg`；
    - 源必须真实存在且扩展名受支持（图片/视频）；图片可选解码校验（损坏跳过），
      视频只校验非空（不依赖 ffmpeg/cv2）；
    - 源路径不得落在图库内（避免把库内照片再复制一份），回收站尤其拒绝；
    - `dest_name` 用于浏览器上传（临时文件名不能污染目标文件名）。
    """
    root_p = Path(root).resolve()
    src = Path(src)
    if not src.is_file():
        raise PhotoSorterError("源文件不存在：%s" % src)
    if not is_media_name(src.name):
        raise InvalidNameError("不是受支持的图片或视频格式：%s" % src.name)
    if is_within(src, root_p):
        raise PhotoSorterError("源文件已经在图库里，不需要再投喂：%s" % src)
    name = str(dest_name or src.name).replace("\\", "/").split("/")[-1].strip()
    if not name or not is_media_name(name):
        raise InvalidNameError("目标文件名不是受支持的图片或视频：%s" % name)
    if verify:
        ok, why = verify_media_file(src)
        if not ok:
            raise PhotoSorterError(why)
    dest_dir = _feed_subdirs(root_p, dest_rel, rel_dirs, trash_dir_name)
    target = dest_dir / name
    if target.exists():
        final = unique_path(target)
    else:
        final = target
    try:
        if src.resolve() == final.resolve():
            raise PhotoSorterError("源文件和目标是同一个文件：%s" % final.name)
    except OSError:
        pass
    final = copy_file(src, target)
    if mtime is not None:
        try:
            ts = float(mtime)
            os.utime(final, (ts, ts))
        except (OSError, ValueError, OverflowError):
            pass
    return {
        "source": str(src),
        "dest_rel": rel_posix(final, root_p),
        "name": final.name,
        "renamed": final.name != name,
        "media_type": media_type_for(final.name),
        "size": int(final.stat().st_size) if final.exists() else 0,
        "mtime": float(mtime) if mtime is not None else float(final.stat().st_mtime),
    }


def feed_paths(root, sources, keep_structure: bool = False,
               trash_dir_name: str = DEFAULT_TRASH_DIR, verify: bool = True,
               max_files: int = 5000, max_depth: int = 8,
               dedupe: bool = False, existing_hashes=None) -> dict:
    """「📥 投喂进未分类」：把一批外部文件/文件夹按原格式复制进 `<图库>/未分类`。

    - 支持图片与常见视频；文件夹默认平铺，`keep_structure=True` 时保留相对子目录结构；
    - 不跟随符号链接/junction，跳过隐藏/系统目录与回收站；
    - 非图片/视频、损坏图片、图库内文件都进 `skipped`，绝不冒充成功；
    - 同名自动 `(2)`，原 mtime 保持（时间线顺序不乱）；
    - `dedupe=True` 时按 SHA-256 对 `existing_hashes` 与本批内容去重（同内容跳过不复制）。
    """
    if not isinstance(sources, (list, tuple)):
        raise InvalidPathError("投喂源必须是路径列表")
    if not sources:
        raise InvalidPathError("没有选择要投喂的文件或文件夹")
    root_p = Path(root).resolve()
    archived: list[dict] = []
    skipped: list[dict] = []
    truncated = False
    deduped_count = 0
    seen_hashes = set()
    for raw_hash in (existing_hashes or ()):
        h = str(raw_hash or "").strip().lower()
        if len(h) == 64:
            seen_hashes.add(h)

    def note(path, reason):
        skipped.append({"path": str(path), "reason": str(reason)})

    def ingest_one(path: Path, rel_dirs=()):
        nonlocal truncated, deduped_count
        if len(archived) >= max_files:
            truncated = True
            note(path, "超过单批 %d 个文件上限，未处理" % max_files)
            return
        sha = ""
        if dedupe:
            try:
                sha = compute_file_sha256(path)
            except Exception as e:                              # noqa: BLE001
                note(path, "计算 SHA-256 失败：%s" % e)
                return
            if sha and sha in seen_hashes:
                deduped_count += 1
                note(path, "内容重复（SHA-256），已跳过")
                return
        try:
            entry = ingest_file(root_p, path, UNCLASSIFIED_DIR, rel_dirs,
                                trash_dir_name, verify=verify)
            if dedupe and sha:
                entry["sha256"] = sha
                seen_hashes.add(sha)
            archived.append(entry)
        except Exception as e:                                  # noqa: BLE001
            note(path, str(e))

    for raw in sources:
        try:
            src = _validate_feed_source(raw)
        except Exception as e:                                  # noqa: BLE001
            note(raw, e)
            continue
        if not src.exists():
            note(src, "路径不存在")
            continue
        if src.is_symlink():
            note(src, "符号链接/junction 不投喂")
            continue
        if is_within(src, root_p):
            note(src, "源路径在本次图库内，跳过（不重复复制）")
            continue
        if src.is_file():
            ingest_one(src)
            continue
        if not src.is_dir():
            note(src, "既不是文件也不是文件夹")
            continue
        root_depth = len(src.parts)
        try:
            walker = os.walk(str(src), followlinks=False)
            for dirpath, dirnames, filenames in walker:
                cur = Path(dirpath)
                kept = []
                for name in dirnames:
                    full = cur / name
                    if _skip_dir(name, full, trash_dir_name):
                        continue
                    kept.append(name)
                dirnames[:] = kept
                rel = cur.relative_to(src)
                depth = len(rel.parts)
                if depth > max_depth:
                    dirnames[:] = []
                    note(cur, "子目录超过 %d 层，跳过" % max_depth)
                    continue
                for fname in filenames:
                    full = cur / fname
                    if full.is_symlink():
                        note(full, "符号链接不投喂")
                        continue
                    if not is_media_name(fname):
                        note(full, "不是受支持的图片或视频")
                        continue
                    rel_dirs = () if not keep_structure or not rel.parts else tuple(rel.parts)
                    ingest_one(full, rel_dirs)
        except OSError as e:
            note(src, "文件夹读不到：%s" % e)
    return {
        "archived": archived,
        "skipped": skipped,
        "archived_count": len(archived),
        "skipped_count": len(skipped),
        "truncated": truncated,
        "deduped_count": deduped_count,
        "dest": UNCLASSIFIED_DIR,
        "mode": "unclassified",
        "verified": bool(PIL_AVAILABLE) and bool(verify),
    }


def import_folders_as_gallery(root, sources, trash_dir_name: str = DEFAULT_TRASH_DIR,
                              verify: bool = True, existing_hashes=None,
                              max_files: int = 5000, max_depth: int = 8) -> dict:
    """「🗂️ 导入文件夹成图库」：把选中的文件夹直接复制到图库根目录并保留原有子目录层级。

    - 选中文件夹 `旅行` 会落到 `<图库>/旅行/...`（含 `京都` 等子目录自动成为多级子图库）；
    - 绝不打散进 `未分类`；文件夹名/子目录名按图库规则校验（保留名/隐藏/链接一律跳过）；
    - SHA-256 对 `existing_hashes` 与本批去重，重复内容跳过不生成副本；
    - 媒体校验与非媒体跳过同 feed_paths；同名不同内容仍自动 `(2)` 防覆盖；保留原 mtime。
    """
    if not isinstance(sources, (list, tuple)):
        raise InvalidPathError("导入源必须是路径列表")
    if not sources:
        raise InvalidPathError("没有选择要导入的文件夹")
    root_p = Path(root).resolve()
    archived: list[dict] = []
    skipped: list[dict] = []
    galleries: list[str] = []
    truncated = False
    deduped_count = 0
    seen_hashes = set()
    for raw_hash in (existing_hashes or ()):
        h = str(raw_hash or "").strip().lower()
        if len(h) == 64:
            seen_hashes.add(h)

    def note(path, reason):
        skipped.append({"path": str(path), "reason": str(reason)})

    def ingest_one(path: Path, top_name: str, rel_dirs=()):
        nonlocal truncated, deduped_count
        if len(archived) >= max_files:
            truncated = True
            note(path, "超过单批 %d 个文件上限，未处理" % max_files)
            return
        try:
            sha = compute_file_sha256(path)
        except Exception as e:                                  # noqa: BLE001
            note(path, "计算 SHA-256 失败：%s" % e)
            return
        if sha and sha in seen_hashes:
            deduped_count += 1
            note(path, "内容重复（SHA-256），已跳过")
            return
        try:
            entry = ingest_file(root_p, path, top_name, rel_dirs,
                                trash_dir_name, verify=verify)
            entry["sha256"] = sha
            entry["top"] = top_name
            if sha:
                seen_hashes.add(sha)
            archived.append(entry)
        except Exception as e:                                  # noqa: BLE001
            note(path, str(e))

    for raw in sources:
        try:
            src = _validate_feed_source(raw)
        except Exception as e:                                  # noqa: BLE001
            note(raw, e)
            continue
        if not src.exists():
            note(src, "路径不存在")
            continue
        if src.is_symlink() or (hasattr(os.path, "isjunction") and os.path.isjunction(src)):
            note(src, "符号链接/junction 不导入")
            continue
        if is_within(src, root_p):
            note(src, "源路径在本次图库内，跳过（不重复复制）")
            continue
        if not src.is_dir():
            note(src, "只支持导入文件夹（零散照片/视频请用「投喂进未分类」）")
            continue
        try:
            top_name = validate_folder_name(src.name, trash_dir_name)
        except Exception as e:                                  # noqa: BLE001
            note(src, "文件夹不能作为图库导入：%s" % e)
            continue
        try:
            ensure_target_dir(root_p, top_name, trash_dir_name)
        except Exception as e:                                  # noqa: BLE001
            note(src, "图库目录建不了：%s" % e)
            continue
        if top_name not in galleries:
            galleries.append(top_name)
        try:
            for dirpath, dirnames, filenames in os.walk(str(src), followlinks=False):
                cur = Path(dirpath)
                kept = []
                for name in dirnames:
                    full = cur / name
                    if _skip_dir(name, full, trash_dir_name):
                        continue
                    if hasattr(os.path, "isjunction") and os.path.isjunction(full):
                        note(full, "junction 不导入")
                        continue
                    try:
                        validate_folder_name(name, trash_dir_name)
                    except Exception as e:                      # noqa: BLE001
                        note(full, "子目录不能作为图库层级：%s" % e)
                        continue
                    kept.append(name)
                dirnames[:] = kept
                rel = cur.relative_to(src)
                depth = len(rel.parts)
                if depth > max_depth:
                    dirnames[:] = []
                    note(cur, "子目录超过 %d 层，跳过" % max_depth)
                    continue
                for fname in filenames:
                    full = cur / fname
                    if full.is_symlink() or (hasattr(os.path, "isjunction") and os.path.isjunction(full)):
                        note(full, "符号链接/junction 不导入")
                        continue
                    if not is_media_name(fname):
                        note(full, "不是受支持的图片或视频")
                        continue
                    try:
                        st = full.stat()
                        if not stat_mod.S_ISREG(st.st_mode):
                            note(full, "不是普通文件")
                            continue
                    except OSError as e:
                        note(full, "文件读不到：%s" % e)
                        continue
                    rel_dirs = tuple(rel.parts) if rel.parts else ()
                    ingest_one(full, top_name, rel_dirs)
        except OSError as e:
            note(src, "文件夹读不到：%s" % e)
    return {
        "archived": archived,
        "skipped": skipped,
        "archived_count": len(archived),
        "skipped_count": len(skipped),
        "truncated": truncated,
        "deduped_count": deduped_count,
        "dest": "图库根目录",
        "mode": "gallery",
        "galleries": galleries,
        "verified": bool(PIL_AVAILABLE) and bool(verify),
    }


# --------------------------------------------------------------------------- 回收站
def _atomic_write_json(path: Path, data) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_name(path.name + ".tmp")
    text = json.dumps(data, ensure_ascii=False, indent=2)
    tmp.write_text(text, encoding="utf-8")
    os.replace(tmp, path)


class Trash:
    """内置回收站：文件进 `files/`，`index.json` 记原相对路径与删除时间。

    - 绝不直接物理删除：进入这里就是「软删除」。
    - 到期清理只删 `files/` 里被索引到的文件；原图库与用户其它文件一律不碰。
    - index.json 损坏时明确报错（TrashError），不静默重建、不猜数据。
    """

    def __init__(self, root, dir_name: str = DEFAULT_TRASH_DIR, retention_days: int = 14):
        self.root = Path(root).resolve()
        self.dir_name = validate_trash_dir_name(dir_name)
        self.path = self.root / self.dir_name
        self.files_dir = self.path / "files"
        self.index_path = self.path / TRASH_INDEX_NAME
        self.retention_days = max(0, int(retention_days))
        self.lock = threading.RLock()
        self._validate_layout()

    # ---------------------------------------------------------------- 目录校验
    def _validate_dir_segment(self, path: Path, label: str) -> None:
        """回收站目录/子目录必须是真实目录，不能是链接/junction，也不能带系统属性。

        回收站自身与 `files/` 带正常的 Hidden 属性（attrib +h，资源管理器中隐藏）
        必须放行；只有系统属性（attrib +s）仍拒绝。
        """
        try:
            if path.is_symlink() or (hasattr(os.path, "isjunction") and os.path.isjunction(path)):
                raise TrashError("回收站%s不能是符号链接/junction，程序不操作：%s" % (label, path))
            if path.exists():
                if not path.is_dir():
                    raise TrashError("回收站%s不是文件夹：%s" % (label, path))
                if has_system_attr(path):
                    raise TrashError("回收站%s带系统属性，程序不操作：%s" % (label, path))
        except OSError as e:
            raise TrashError("回收站%s读不到：%s（%s）" % (label, path, e)) from e

    def _validate_layout(self) -> None:
        """每次操作前校验 `.photo-sorter-trash` 与 `files/`（允许正常 Hidden，拒绝链接/系统属性）。"""
        self._validate_dir_segment(self.path, "目录")
        self._validate_dir_segment(self.files_dir, "files 目录")

    # ---------------------------------------------------------------- 索引
    def _load(self) -> dict:
        self._validate_layout()
        if not self.index_path.exists():
            return {"version": 1, "items": []}
        try:
            raw = self.index_path.read_text(encoding="utf-8")
            data = json.loads(raw or "{}")
        except (OSError, UnicodeDecodeError, json.JSONDecodeError) as e:
            raise TrashError("回收站索引损坏（%s）：%s；请先备份后手工修复，程序不会擅自重建"
                             % (self.index_path, e)) from e
        if not isinstance(data, dict) or not isinstance(data.get("items"), list):
            raise TrashError("回收站索引格式不对：%s" % self.index_path)
        return data

    def _save(self, data: dict) -> None:
        self._validate_layout()
        data["version"] = 1
        data["updated_at"] = time.time()
        _atomic_write_json(self.index_path, data)

    def ensure(self) -> None:
        self._validate_layout()
        try:
            self.path.mkdir(exist_ok=True)
            self.files_dir.mkdir(exist_ok=True)
        except OSError as e:
            raise TrashError("回收站目录建不了：%s（%s）" % (self.path, e)) from e
        self._validate_layout()

    # ---------------------------------------------------------------- 查询
    def items(self) -> list[dict]:
        with self.lock:
            return list(self._load()["items"])

    def find(self, item_id: str) -> dict | None:
        for item in self.items():
            if str(item.get("id")) == str(item_id):
                return dict(item)
        return None

    def count_expired(self, days, now: float | None = None) -> int:
        """按指定保留天数算「当前已到期」的条数（只读，不删任何东西）。

        给界面做「改成 N 天后将有 M 张到期」的确认提示用；
        days<=0 永远返回 0（永不自动清理）。
        """
        days = int(days)
        if days <= 0:
            return 0
        now = time.time() if now is None else float(now)
        cutoff = now - days * 86400
        return sum(1 for it in self.items() if float(it.get("deleted_at") or 0) <= cutoff)

    def reconcile(self) -> dict:
        """把 `files/` 里没进索引的孤儿文件补回索引，防止强杀后留下「盘内黑户」。

        只补记，不删除、不改名；原名未知的条目标 `orphan=True`，
        还原时放到图库根目录。index.json 损坏时照旧抛 TrashError，不猜。
        """
        with self.lock:
            self.ensure()
            data = self._load()
            known = {str(it.get("stored_name")) for it in data["items"]}
            ids = {str(it.get("id")) for it in data["items"]}
            added = []
            now = time.time()
            try:
                entries = sorted(self.files_dir.iterdir(), key=lambda p: p.name)
            except OSError:
                entries = []
            for p in entries:
                try:
                    if not p.is_file() or p.name in known:
                        continue
                    if not is_media_name(p.name):
                        continue
                    st = p.stat()
                except OSError:
                    continue
                item_id = p.stem
                if not item_id or item_id in ids:
                    item_id = "orphan-%s" % secrets.token_hex(4)
                while item_id in ids:
                    item_id = "orphan-%s" % secrets.token_hex(4)
                item = {
                    "id": item_id,
                    "name": p.name,
                    "original_rel": "",
                    "original_path": "",
                    "stored_name": p.name,
                    # 对账时间才是“进入回收站”的时间：不能拿老照片的 mtime 当删除时间，
                    # 否则 2020 年的照片刚被救回索引就会被判成已到期、马上被清掉。
                    "deleted_at": now,
                    "original_mtime": float(st.st_mtime),
                    "size": int(st.st_size),
                    "media_type": media_type_for(p.name),
                    "orphan": True,
                    "note": "索引缺失的孤儿文件：原名未知，可还原到图库根目录；删除时间按对账时间记",
                }
                data["items"].append(item)
                added.append(item_id)
                ids.add(item_id)
                known.add(p.name)
            if added:
                self._save(data)
            return {"added": added}

    def remap_original_prefix(self, old_folder: str, new_folder: str) -> int:
        """分类目录改名/删除后，把回收站索引里的 original_rel / original_path 同步过去。

        `original_rel` 是「还原」时的目标路径；不改会把已经改名/删除的旧目录重新
        造出来（改名时应该指向新目录；删除分类时 `new_folder=""` 表示还原到图库根）。
        索引损坏照旧抛 TrashError（不静默重建），由调用方决定是否继续并提示。
        返回改动的条目数。
        """
        old = str(old_folder or "").strip()
        new = str(new_folder or "").strip()
        if not old or old == new:
            return 0
        old_cf = old.casefold()
        with self.lock:
            data = self._load()
            changed = 0
            for item in data["items"]:
                rel = str(item.get("original_rel") or "").replace("\\", "/")
                if not rel:
                    continue
                new_rel = ""
                if rel.casefold() == old_cf:
                    new_rel = new
                elif rel.casefold().startswith(old_cf + "/"):
                    rest = rel[len(old):].lstrip("/")
                    new_rel = (new + "/" + rest) if new else rest
                else:
                    continue
                item["original_rel"] = new_rel
                if new_rel:
                    item["original_path"] = str(self.root / Path(*new_rel.split("/")))
                else:
                    # 分类已删除：还原目标是图库根目录下的同名文件
                    item["original_path"] = str(self.root / str(item.get("name") or ""))
                changed += 1
            if changed:
                self._save(data)
            return changed

    def count(self) -> int:
        return len(self.items())

    def list_items(self, now: float | None = None) -> list[dict]:
        now = time.time() if now is None else float(now)
        out = []
        for item in self.items():
            deleted_at = float(item.get("deleted_at") or 0)
            item = dict(item)
            item["media_type"] = media_type_for(
                item.get("stored_name") or item.get("name") or "")
            item["deleted_label"] = time.strftime("%Y-%m-%d %H:%M", time.localtime(deleted_at))
            item["age_days"] = max(0, int((now - deleted_at) // 86400))
            item["orphan"] = bool(item.get("orphan"))
            if self.retention_days > 0:
                expires_at = deleted_at + self.retention_days * 86400
                item["expires_at"] = expires_at
                item["expires_label"] = time.strftime("%Y-%m-%d", time.localtime(expires_at))
                item["expired"] = now >= expires_at
            else:
                item["expires_at"] = None
                item["expires_label"] = "永不自动清理"
                item["expired"] = False
            out.append(item)
        out.sort(key=lambda x: float(x.get("deleted_at") or 0), reverse=True)
        return out

    # ---------------------------------------------------------------- 写入
    def add(self, src, now: float | None = None) -> dict:
        src = Path(src)
        now = time.time() if now is None else float(now)
        with self.lock:
            self._validate_layout()
            if not src.is_file():
                raise PhotoSorterError("要删除的文件不存在：%s" % src.name)
            if is_within(src, self.path):
                raise PhotoSorterError("文件已经在回收站里：%s" % src.name)
            if not is_within(src, self.root):
                raise InvalidPathError("只允许把图库内的照片移入回收站")
            self.ensure()
            self.reconcile()
            data = self._load()
            taken = {str(it.get("id")) for it in data["items"]}
            base = time.strftime("%Y%m%d-%H%M%S", time.localtime(now))
            seq = 1
            while True:
                item_id = "%s-%04d" % (base, seq)
                if item_id not in taken:
                    break
                seq += 1
            stored_name = item_id + src.suffix.lower()
            dest = self.files_dir / stored_name
            if dest.exists():
                raise TrashError("回收站里已有同名存储文件：%s" % stored_name)
            retry_file_op(lambda: shutil.move(str(src), str(dest)))
            item = {
                "id": item_id,
                "name": src.name,
                "original_rel": rel_posix(src, self.root) if is_within(src, self.root) else src.name,
                "original_path": str(src),
                "stored_name": stored_name,
                "deleted_at": now,
                "media_type": media_type_for(src.name),
                "size": int(dest.stat().st_size) if dest.exists() else 0,
            }
            data["items"].append(item)
            try:
                self._save(data)
            except Exception:
                # 索引没写成功就不能让文件「消失在回收站里」：把文件搬回原处再抛错
                try:
                    retry_file_op(lambda: shutil.move(str(dest), str(src)))
                except Exception:                               # noqa: BLE001
                    pass
                raise
            return dict(item)

    def restore(self, item_id: str, now: float | None = None) -> dict:
        with self.lock:
            data = self._load()
            idx = next((i for i, it in enumerate(data["items"]) if str(it.get("id")) == str(item_id)), None)
            if idx is None:
                raise TrashError("回收站里没有这条记录：%s" % item_id)
            item = data["items"][idx]
            stored = (self.files_dir / str(item.get("stored_name"))).resolve()
            if not is_within(stored, self.files_dir):
                raise TrashError("回收站索引里的存储路径越界：%s" % item.get("stored_name"))
            if not stored.is_file():
                raise TrashError("回收站文件已丢失：%s（索引保留，请人工确认）" % item.get("stored_name"))
            original_rel = str(item.get("original_rel") or "")
            if original_rel:
                result = restore_path(self.root, rel_posix(stored, self.root), original_rel,
                                      self.dir_name)
            else:
                # 孤儿条目：原名未知，恢复到图库根目录，重名自动加序号
                target_name = Path(str(item.get("name") or stored.name)).name or stored.name
                try:
                    target = _prepare_restore_target(self.root, target_name, self.dir_name)
                except PhotoSorterError as e:
                    raise TrashError("孤儿条目的恢复路径非法：%s" % e) from e
                final = move_file(stored, target)
                result = {
                    "restored_rel": rel_posix(final, self.root),
                    "requested_rel": "",
                    "renamed": final.name != target_name,
                    "name": final.name,
                    "media_type": media_type_for(final.name),
                }
            data["items"].pop(idx)
            try:
                self._save(data)
            except Exception:
                # 索引没更新成功：把文件放回回收站，保持索引与磁盘一致
                try:
                    shutil.move(str((self.root / result["restored_rel"])), str(stored))
                except Exception:                               # noqa: BLE001
                    pass
                raise
            return result

    def purge_expired(self, now: float | None = None) -> dict:
        """只清理「已到期」条目；retention_days=0 时永不自动清理。"""
        now = time.time() if now is None else float(now)
        if self.retention_days <= 0:
            return {"removed": [], "missing": [], "kept": self.count(), "retention_days": 0}
        with self.lock:
            data = self._load()
            keep, removed, missing, errors = [], [], [], []
            for item in data["items"]:
                deleted_at = float(item.get("deleted_at") or 0)
                if now - deleted_at < self.retention_days * 86400:
                    keep.append(item)
                    continue
                stored = (self.files_dir / str(item.get("stored_name"))).resolve()
                if not is_within(stored, self.files_dir):
                    errors.append("索引路径越界：%s" % item.get("stored_name"))
                    keep.append(item)
                    continue
                if stored.exists():
                    try:
                        unlink_file(stored)
                        removed.append(item.get("id"))
                    except OSError as e:
                        keep.append(item)          # 删不掉就留着，下次再试，绝不假装成功
                        errors.append("%s: %s" % (stored.name, e))
                else:
                    missing.append(item.get("id"))
            changed = len(keep) != len(data["items"])
            data["items"] = keep
            if changed:
                self._save(data)
            return {"removed": removed, "missing": missing, "kept": len(keep),
                    "errors": errors, "retention_days": self.retention_days}

    def empty(self) -> dict:
        """手动清空（调用方必须先让用户二次确认）。"""
        with self.lock:
            data = self._load()
            indexed = len(data["items"])
            errors = []
            for item in data["items"]:
                stored = (self.files_dir / str(item.get("stored_name"))).resolve()
                if not is_within(stored, self.files_dir):
                    errors.append("索引路径越界：%s" % item.get("stored_name"))
                    continue
                try:
                    if stored.exists():
                        unlink_file(stored)
                except OSError as e:
                    errors.append("%s: %s" % (stored.name, e))
            # 顺手清掉 files/ 里没有被索引到的残留（崩溃后可能留下）
            try:
                for p in self.files_dir.iterdir():
                    if p.is_file():
                        try:
                            unlink_file(p)
                        except OSError as e:
                            errors.append("%s: %s" % (p.name, e))
            except OSError:
                pass
            data["items"] = []
            self._save(data)
            return {"removed": indexed, "errors": errors}

    def summary(self, now: float | None = None) -> dict:
        items = self.list_items(now)
        return {
            "dir": str(self.path),
            "count": len(items),
            "expired": sum(1 for it in items if it.get("expired")),
            "retention_days": self.retention_days,
            "items": items,
        }


def validate_trash_dir_name(name) -> str:
    name = str(name or "").strip() or DEFAULT_TRASH_DIR
    if name in (".", "..") or "/" in name or "\\" in name or ":" in name:
        raise InvalidNameError("回收站目录名必须是单段名字：%s" % name)
    if len(name) > 64:
        raise InvalidNameError("回收站目录名太长")
    if name.casefold() == FAVORITES_DIR.casefold():
        raise InvalidNameError("回收站目录名不能是收藏夹保留目录「%s」" % FAVORITES_DIR)
    return name


# --------------------------------------------------------------------------- 撤回
class UndoStack:
    """服务端撤回栈：刷新页面不丢；切换图库时由调用方 clear()，避免跨库误还原。"""

    def __init__(self, limit: int = 50):
        self.limit = max(1, int(limit))
        self.lock = threading.RLock()
        self._items: list[dict] = []

    def push(self, entry: dict) -> dict:
        with self.lock:
            entry = dict(entry)
            entry.setdefault("at", time.time())
            self._items.append(entry)
            if len(self._items) > self.limit:
                del self._items[: len(self._items) - self.limit]
            return entry

    def pop(self) -> dict | None:
        with self.lock:
            return self._items.pop() if self._items else None

    def update_top(self, **fields) -> dict | None:
        """更新栈顶记录的字段（批量撤回部分失败时保留未成功子项在栈顶）。"""
        with self.lock:
            if not self._items:
                return None
            self._items[-1].update(fields)
            return dict(self._items[-1])

    def clear(self) -> None:
        with self.lock:
            self._items.clear()

    def drop_trash_ids(self, item_ids) -> int:
        """回收站条目被手动还原/清空后，把撤回栈里对应的 `trash` 记录清掉。

        手动还原本身就等于「撤回了那次删除」；栈里那条记录再留着，下一次按
        Backspace 就会去还原一条已经不存在的记录，把整个撤回栈卡死在 409
        「撤回失败：回收站里没有这条记录」，后面的有效操作全都撤不回来。
        一条记录里的照片全部没了就整条丢掉；只少了部分就只摘掉那几张。
        返回移除的条数（照片张数，不是撤回记录条数）。
        """
        wanted = {str(i) for i in (item_ids or []) if str(i)}
        if not wanted:
            return 0
        dropped = 0
        with self.lock:
            keep = []
            for entry in self._items:
                if entry.get("kind") != "trash":
                    keep.append(entry)
                    continue
                items = entry.get("items") or []
                kept = [it for it in items if str(it.get("id")) not in wanted]
                if len(kept) == len(items):
                    keep.append(entry)
                    continue
                dropped += len(items) - len(kept)
                if not kept:
                    continue                     # 整条失效：直接从撤回栈剔除
                entry["items"] = kept
                keep.append(entry)
            self._items = keep
        return dropped

    def remap_prefix(self, old_folder: str, new_folder: str) -> int:
        """分类文件夹改名后，把撤回栈里所有指向旧目录的路径同步到新目录。

        - `move` 条目：`src_rel` 与 `dest_rel` 都要改（移动前后都可能落在该分类下）；
        - `trash` 条目：`items[].original_rel` 也要改，否则从回收站还原时会复活旧目录。
        返回实际改动的路径字段数（不是条目数），便于测试断言。
        """
        old = str(old_folder or "").strip()
        new = str(new_folder or "").strip()
        if not old or not new or old == new:
            return 0
        old_cf = old.casefold()

        def remap(rel: str) -> tuple[str, bool]:
            if not rel:
                return rel, False
            folded = rel.casefold()
            if folded == old_cf:
                return new, True
            if folded.startswith(old_cf + "/"):
                return new + rel[len(old):], True
            return rel, False

        changed = 0
        with self.lock:
            for entry in self._items:
                kind = entry.get("kind")
                if kind == "move":
                    for key in ("src_rel", "dest_rel"):
                        value, hit = remap(str(entry.get(key) or ""))
                        if hit:
                            entry[key] = value
                            changed += 1
                elif kind in ("move_batch", "copy_batch"):
                    for item in entry.get("items") or []:
                        for key in ("src_rel", "dest_rel"):
                            value, hit = remap(str(item.get(key) or ""))
                            if hit:
                                item[key] = value
                                changed += 1
                elif kind == "trash":
                    for item in entry.get("items") or []:
                        value, hit = remap(str(item.get("original_rel") or ""))
                        if hit:
                            item["original_rel"] = value
                            changed += 1
                elif kind == "dir_move":
                    for key in ("old_rel", "new_rel"):
                        value, hit = remap(str(entry.get(key) or ""))
                        if hit:
                            entry[key] = value
                            changed += 1
                elif kind == "dir_copy":
                    value, hit = remap(str(entry.get("dest_rel") or ""))
                    if hit:
                        entry["dest_rel"] = value
                        changed += 1
                elif kind == "dir_move_batch":
                    for item in entry.get("items") or []:
                        for key in ("old_rel", "new_rel"):
                            value, hit = remap(str(item.get(key) or ""))
                            if hit:
                                item[key] = value
                                changed += 1
                elif kind == "dir_copy_batch":
                    for item in entry.get("items") or []:
                        value, hit = remap(str(item.get("dest_rel") or ""))
                        if hit:
                            item["dest_rel"] = value
                            changed += 1
        return changed

    def remap_photo(self, old_rel: str, new_rel: str) -> int:
        """照片改名后，把撤回栈里匹配的同一路径同步成新文件名。

        撤回 `move` 要看 `dest_rel`（移动后的当前位置）也看 `src_rel`（兜底）；
        撤回 `trash` 用 `items[].original_rel`。不改的话，改名后按 Backspace
        会去还原一个不存在的旧文件名，服务端只能报 400。
        """
        old = str(old_rel or "")
        new = str(new_rel or "")
        if not old or not new or old == new:
            return 0
        old_cf = old.casefold()
        changed = 0
        with self.lock:
            for entry in self._items:
                kind = entry.get("kind")
                if kind == "move":
                    for key in ("src_rel", "dest_rel"):
                        if str(entry.get(key) or "").casefold() == old_cf:
                            entry[key] = new
                            changed += 1
                elif kind in ("move_batch", "copy_batch"):
                    for item in entry.get("items") or []:
                        for key in ("src_rel", "dest_rel"):
                            if str(item.get(key) or "").casefold() == old_cf:
                                item[key] = new
                                changed += 1
                elif kind == "trash":
                    for item in entry.get("items") or []:
                        if str(item.get("original_rel") or "").casefold() == old_cf:
                            item["original_rel"] = new
                            changed += 1
        return changed

    def remap_paths(self, mapping: dict[str, str]) -> int:
        """按「旧相对路径 → 新相对路径」精确同步撤回栈里的路径。

        删除分类时，里面的照片被平铺移回图库根（可能因为同名改成了 `x (2).jpg`）。
        这里用真实移动结果改路径，避免 Backspace 去还原一个已经不在原处的文件；
        改完变成「起点 = 终点」的空移动条目直接丢掉（已经无可撤回）。
        """
        clean = {str(k).casefold(): str(v) for k, v in (mapping or {}).items() if k and v}
        if not clean:
            return 0
        changed = 0
        with self.lock:
            keep = []
            for entry in self._items:
                kind = entry.get("kind")
                if kind == "move":
                    for key in ("src_rel", "dest_rel"):
                        value = str(entry.get(key) or "")
                        new = clean.get(value.casefold())
                        if new and new != value:
                            entry[key] = new
                            changed += 1
                    if (str(entry.get("src_rel") or "")
                            and str(entry.get("src_rel")) == str(entry.get("dest_rel"))):
                        changed += 1
                        continue
                elif kind == "trash":
                    for item in entry.get("items") or []:
                        value = str(item.get("original_rel") or "")
                        new = clean.get(value.casefold())
                        if new and new != value:
                            item["original_rel"] = new
                            changed += 1
                elif kind in ("move_batch", "copy_batch"):
                    items = entry.get("items") or []
                    kept = []
                    for item in items:
                        for key in ("src_rel", "dest_rel"):
                            value = str(item.get(key) or "")
                            new = clean.get(value.casefold())
                            if new and new != value:
                                item[key] = new
                                changed += 1
                        if (str(item.get("src_rel") or "")
                                and str(item.get("src_rel")) == str(item.get("dest_rel"))):
                            changed += 1
                            continue
                        kept.append(item)
                    if not kept:
                        continue
                    entry["items"] = kept
                keep.append(entry)
            self._items = keep
        return changed

    def purge_prefix(self, folder: str) -> int:
        """分类目录被删除后，丢掉撤回栈里仍指向该目录的条目（它们已无法撤回）。

        一个 `trash` 条目里可能有多张照片：只丢来自该分类的，其它照片的撤回不受影响；
        整条都来自该分类时才整条丢掉。返回丢掉的路径条数。
        """
        old = str(folder or "").strip()
        if not old:
            return 0
        old_cf = old.casefold()

        def hit(rel) -> bool:
            text = str(rel or "").casefold()
            return text == old_cf or text.startswith(old_cf + "/")

        dropped = 0
        with self.lock:
            keep = []
            for entry in self._items:
                kind = entry.get("kind")
                if kind == "move":
                    if hit(entry.get("src_rel")) or hit(entry.get("dest_rel")):
                        dropped += 1
                        continue
                elif kind == "trash":
                    items = entry.get("items") or []
                    kept_items = [it for it in items if not hit(it.get("original_rel"))]
                    if len(kept_items) != len(items):
                        dropped += len(items) - len(kept_items)
                        if not kept_items:
                            continue
                        entry["items"] = kept_items
                elif kind == "move_batch":
                    items = entry.get("items") or []
                    kept_items = [it for it in items
                                  if not (hit(it.get("src_rel")) or hit(it.get("dest_rel")))]
                    if len(kept_items) != len(items):
                        dropped += len(items) - len(kept_items)
                        if not kept_items:
                            continue
                        entry["items"] = kept_items
                elif kind == "copy_batch":
                    # 只按副本路径判断：原图路径即使来自被删分类，副本还在别处时撤回仍有效
                    items = entry.get("items") or []
                    kept_items = [it for it in items if not hit(it.get("dest_rel"))]
                    if len(kept_items) != len(items):
                        dropped += len(items) - len(kept_items)
                        if not kept_items:
                            continue
                        entry["items"] = kept_items
                elif kind == "dir_move":
                    if hit(entry.get("old_rel")) or hit(entry.get("new_rel")):
                        dropped += 1
                        continue
                elif kind == "dir_copy":
                    if hit(entry.get("dest_rel")):
                        dropped += 1
                        continue
                elif kind == "dir_move_batch":
                    items = entry.get("items") or []
                    kept_items = [it for it in items
                                  if not (hit(it.get("old_rel")) or hit(it.get("new_rel")))]
                    if len(kept_items) != len(items):
                        dropped += len(items) - len(kept_items)
                        if not kept_items:
                            continue
                        entry["items"] = kept_items
                elif kind == "dir_copy_batch":
                    items = entry.get("items") or []
                    kept_items = [it for it in items if not hit(it.get("dest_rel"))]
                    if len(kept_items) != len(items):
                        dropped += len(items) - len(kept_items)
                        if not kept_items:
                            continue
                        entry["items"] = kept_items
                keep.append(entry)
            self._items = keep
        return dropped

    def depth(self) -> int:
        with self.lock:
            return len(self._items)

    def peek(self) -> dict | None:
        with self.lock:
            return dict(self._items[-1]) if self._items else None


# --------------------------------------------------------------------------- 手机备份：账本 / 元数据 / 去重
BACKUP_DIR = "手机备份"
META_DEFAULT_LOCATION = "默认地点"
META_DEFAULT_CAMERA = "未知设备"
META_DEFAULT_SOURCE = "未知来源"
BACKUP_LEDGER_FILENAME = "backup_ledger.db"

# 常见手机相册/应用英文名统一成中文来源标签（大小写不敏感，仅做精确别名映射）
_SOURCE_ALIASES = {
    "camera": "相机", "dcim": "相机", "相机": "相机",
    "wechat": "微信", "weixin": "微信", "微信": "微信",
    "screenshots": "截图", "screenshot": "截图", "截屏": "截图", "截图": "截图",
    "qq": "QQ", "腾讯qq": "QQ",
    "download": "下载", "downloads": "下载", "下载": "下载",
    "manual": "手动选择", "手动选择": "手动选择",
}


def clean_meta_text(raw, limit: int = 80) -> str:
    """把 EXIF/请求头里的文本清理成单行可读标签（去 NUL/控制字符，压缩空白）。"""
    if raw is None:
        return ""
    if isinstance(raw, (bytes, bytearray)):
        try:
            raw = bytes(raw).decode("utf-8", "ignore")
        except Exception:                                       # noqa: BLE001
            return ""
    text = str(raw).replace("\x00", " ")
    text = "".join(ch if (ord(ch) >= 32 and ch != "\x7f") else " " for ch in text)
    text = " ".join(text.split()).strip()
    if limit and len(text) > limit:
        text = text[:limit].rstrip()
    return text


def normalize_source_label(raw, fallback: str = "") -> str:
    """来源标签：客户端/相册上报值 → 友好中文别名；空值兜底来源文件夹名/未知来源。"""
    text = clean_meta_text(raw, 64)
    if text:
        mapped = _SOURCE_ALIASES.get(text.casefold())
        if mapped:
            text = mapped
        # 标签是展示用的单段文字，不允许路径分隔符混进 facet 值
        text = text.replace("/", "_").replace("\\", "_").strip().strip(".").strip()
    if not text:
        text = clean_meta_text(fallback, 64)
    if not text:
        text = META_DEFAULT_SOURCE
    if text in (".", ".."):
        text = META_DEFAULT_SOURCE
    return text[:64]


def safe_folder_segment(label: str, trash_dir_name: str = DEFAULT_TRASH_DIR) -> str:
    """把来源标签变成手机备份目录下的安全单段文件夹名（不越界、不撞保留目录）。"""
    base = normalize_source_label(label)
    chars = []
    for ch in base:
        if ch in '<>:"/\\|?*' or ord(ch) < 32:
            chars.append("_")
        else:
            chars.append(ch)
    text = "".join(chars).strip().strip(".").strip()
    while ".." in text:
        text = text.replace("..", "_")
    if len(text) > 60:
        text = text[:60].rstrip()
    if not text or text in (".", ".."):
        text = META_DEFAULT_SOURCE
    reserved = {n.casefold() for n in RESERVED_TOP_DIRS}
    if trash_dir_name:
        reserved.add(str(trash_dir_name).casefold())
    if text.casefold() in reserved or text.split(".")[0].upper() in RESERVED_NAMES:
        text = text[:56] + "_"
    try:
        return validate_folder_name(text, trash_dir_name, allow_reserved=False)
    except InvalidNameError:
        return META_DEFAULT_SOURCE


def safe_upload_filename(raw_name) -> str:
    """校验上传文件名：拒绝路径分隔符/穿越/控制字符，不支持的格式一律拒绝。"""
    if raw_name is None:
        raise InvalidNameError("缺少文件名")
    name = str(raw_name).strip()
    if not name or name in (".", ".."):
        raise InvalidNameError("文件名非法")
    if "/" in name or "\\" in name or "\x00" in name:
        raise InvalidNameError("文件名不能包含路径分隔符")
    for ch in name:
        if ord(ch) < 32 or ch == "\x7f":
            raise InvalidNameError("文件名含控制字符")
    name = "".join("_" if ch in '<>:"|?*' else ch for ch in name)
    name = name.strip().rstrip(". ")
    if not name or name in (".", ".."):
        raise InvalidNameError("文件名非法")
    if len(name) > 200:
        stem = Path(name).stem
        suffix = Path(name).suffix
        keep = max(1, 200 - len(suffix))
        name = stem[:keep].rstrip() + suffix
    if not is_media_name(name):
        raise InvalidNameError("不是受支持的图片或视频格式：%s" % name)
    if name.split(".")[0].upper() in RESERVED_NAMES:
        name = "_" + name
    return name


def source_fallback_from_rel(rel: str) -> str:
    """已有图库照片的来源兜底：所在文件夹名（根目录散图兜底「根目录」）。"""
    parent = PurePosixPath(str(rel or "")).parent
    name = parent.name if str(parent) not in ("", ".") else ""
    return clean_meta_text(name, 64) or "根目录"


def clean_device_model(raw) -> str:
    return clean_meta_text(raw, 80)


def compute_file_sha256(path, chunk_size: int = 64 * 1024) -> str:
    h = hashlib.sha256()
    with open(path, "rb") as f:
        while True:
            chunk = f.read(chunk_size)
            if not chunk:
                break
            h.update(chunk)
    return h.hexdigest()


def _parse_exif_datetime_ts(value):
    """解析 EXIF 日期（YYYY:MM:DD HH:MM:SS 等）为本地时间戳；失败返回 None。"""
    text = clean_meta_text(value, 40)
    if not text:
        return None
    import re as _re
    m = _re.match(r"^(\d{4})[:\-/](\d{1,2})[:\-/](\d{1,2})"
                  r"(?:[ T](\d{1,2}):(\d{1,2})(?::(\d{1,2}))?)?", text)
    if not m:
        return None
    try:
        year, month, day = int(m.group(1)), int(m.group(2)), int(m.group(3))
        hour = int(m.group(4) or 0)
        minute = int(m.group(5) or 0)
        second = int(m.group(6) or 0)
        if year < 1970 or year > 2100:
            return None
        dt = datetime(year, month, day, hour, minute, second)
        ts = time.mktime(dt.timetuple())
        if ts <= 0:
            return None
        return float(ts)
    except (ValueError, OverflowError, OSError):
        return None


def _format_taken_at(ts: float) -> str:
    try:
        return time.strftime("%Y-%m-%d %H:%M:%S", time.localtime(float(ts)))
    except (ValueError, OverflowError, OSError):
        return ""


def _gps_coordinate(values, ref) -> float | None:
    if values is None:
        return None
    try:
        vals = list(values)
    except TypeError:
        return None
    if len(vals) < 3:
        return None
    try:
        deg = float(vals[0])
        minutes = float(vals[1])
        seconds = float(vals[2])
    except (TypeError, ValueError):
        return None
    val = deg + minutes / 60.0 + seconds / 3600.0
    if not math.isfinite(val):
        return None
    ref_text = clean_meta_text(ref, 4).upper()[:1]
    if ref_text in ("S", "W"):
        val = -val
    return val


def format_gps_location(lat, lon) -> str:
    """可读坐标：31.230400°N, 121.473700°E；无效/全零坐标返回空串交兜底。"""
    if lat is None or lon is None:
        return ""
    try:
        lat_f = float(lat)
        lon_f = float(lon)
    except (TypeError, ValueError):
        return ""
    if not (math.isfinite(lat_f) and math.isfinite(lon_f)):
        return ""
    if lat_f < -90 or lat_f > 90 or lon_f < -180 or lon_f > 180:
        return ""
    if abs(lat_f) < 1e-9 and abs(lon_f) < 1e-9:
        return ""
    return "%.6f°%s, %.6f°%s" % (
        abs(lat_f), "N" if lat_f >= 0 else "S",
        abs(lon_f), "E" if lon_f >= 0 else "W")


def _combine_camera(make, model) -> str:
    make_text = clean_meta_text(make, 40)
    model_text = clean_meta_text(model, 60)
    if not make_text and not model_text:
        return ""
    if make_text and model_text:
        if model_text.casefold().startswith(make_text.casefold()):
            return model_text[:80]
        return ("%s %s" % (make_text, model_text))[:80]
    return (make_text or model_text)[:80]


def _extract_exif_pillow(path) -> dict:
    if not PIL_AVAILABLE:
        return {}
    out = {}
    try:
        with _PILImage.open(str(path)) as im:
            exif = im.getexif()
            if not exif:
                return {}
            out["camera"] = _combine_camera(exif.get(271), exif.get(272))
            dt_raw = None
            try:
                exif_ifd = exif.get_ifd(0x8769) or {}
            except Exception:                                   # noqa: BLE001
                exif_ifd = {}
            for tag in (0x9003, 0x9004):
                if isinstance(exif_ifd, dict) and exif_ifd.get(tag):
                    dt_raw = exif_ifd.get(tag)
                    break
                # 有些写入器（含 Pillow 直接写 0x9003）把 DateTimeOriginal 放在 IFD0 顶层
                if exif.get(tag):
                    dt_raw = exif.get(tag)
                    break
            if not dt_raw:
                dt_raw = exif.get(0x0132) or exif.get(306)
            if dt_raw:
                out["datetime_raw"] = dt_raw
            try:
                gps_ifd = exif.get_ifd(0x8825) or {}
            except Exception:                                   # noqa: BLE001
                gps_ifd = {}
            if isinstance(gps_ifd, dict):
                lat = _gps_coordinate(gps_ifd.get(2), gps_ifd.get(1))
                lon = _gps_coordinate(gps_ifd.get(4), gps_ifd.get(3))
                out["location"] = format_gps_location(lat, lon)
    except Exception:                                           # noqa: BLE001
        return out
    return out


def _parse_tiff_exif(tiff: bytes) -> dict:
    """无 Pillow 时的最小 TIFF/EXIF 解析（Make/Model/DateTime/DateTimeOriginal/GPS）。"""
    if len(tiff) < 8:
        return {}
    bo = tiff[:2]
    if bo == b"II":
        endian = "<"
    elif bo == b"MM":
        endian = ">"
    else:
        return {}
    try:
        if struct.unpack(endian + "H", tiff[2:4])[0] != 42:
            return {}
        ifd0_off = struct.unpack(endian + "I", tiff[4:8])[0]
    except struct.error:
        return {}
    size_map = {1: 1, 2: 1, 3: 2, 4: 4, 5: 8, 6: 1, 7: 1, 8: 2, 9: 4, 10: 8, 11: 4, 12: 8}

    def read_ifd(offset):
        entries = {}
        if offset <= 0 or offset + 2 > len(tiff):
            return entries
        try:
            count = struct.unpack(endian + "H", tiff[offset:offset + 2])[0]
        except struct.error:
            return entries
        pos = offset + 2
        for _ in range(min(count, 512)):
            if pos + 12 > len(tiff):
                break
            try:
                tag, typ, cnt = struct.unpack(endian + "HHI", tiff[pos:pos + 8])
            except struct.error:
                break
            raw_val = tiff[pos + 8:pos + 12]
            size = size_map.get(typ, 0) * int(cnt)
            if size <= 4:
                val_bytes = raw_val[:size]
            else:
                try:
                    voff = struct.unpack(endian + "I", raw_val)[0]
                except struct.error:
                    voff = 0
                val_bytes = tiff[voff:voff + size] if voff + size <= len(tiff) else b""
            if typ in (1, 6, 7):                            # BYTE / SBYTE / UNDEFINED
                value = list(val_bytes)
            elif typ == 2:                                  # ASCII
                value = val_bytes.split(b"\x00", 1)[0].decode("ascii", "ignore")
            elif typ == 3:                                  # SHORT
                value = [struct.unpack(endian + "H", val_bytes[i:i + 2])[0]
                         for i in range(0, len(val_bytes) - 1, 2)]
            elif typ == 4:                                  # LONG
                value = [struct.unpack(endian + "I", val_bytes[i:i + 4])[0]
                         for i in range(0, len(val_bytes) - 3, 4)]
            elif typ == 5:                                  # RATIONAL
                rats = []
                for i in range(0, len(val_bytes) - 7, 8):
                    num, den = struct.unpack(endian + "II", val_bytes[i:i + 8])
                    rats.append(float(num) / den if den else 0.0)
                value = rats
            else:
                value = []
            entries[tag] = value
            pos += 12
        return entries

    try:
        ifd0 = read_ifd(ifd0_off)
        out = {}
        out["camera"] = _combine_camera(ifd0.get(271), ifd0.get(272))
        exif_off = ifd0.get(34665)
        exif_off = exif_off[0] if isinstance(exif_off, list) and exif_off else 0
        exif_ifd = read_ifd(int(exif_off)) if exif_off else {}
        dt_raw = (exif_ifd.get(36867) or exif_ifd.get(36868)
                  or ifd0.get(36867) or ifd0.get(36868) or ifd0.get(306))
        if dt_raw:
            out["datetime_raw"] = dt_raw
        gps_off = ifd0.get(34853)
        gps_off = gps_off[0] if isinstance(gps_off, list) and gps_off else 0
        gps_ifd = read_ifd(int(gps_off)) if gps_off else {}
        lat_ref = gps_ifd.get(1)
        lon_ref = gps_ifd.get(3)
        lat_ref = lat_ref[0] if isinstance(lat_ref, list) and lat_ref else ""
        lon_ref = lon_ref[0] if isinstance(lon_ref, list) and lon_ref else ""
        lat = _gps_coordinate(gps_ifd.get(2), lat_ref)
        lon = _gps_coordinate(gps_ifd.get(4), lon_ref)
        out["location"] = format_gps_location(lat, lon)
        return out
    except Exception:                                           # noqa: BLE001
        return {}


def _extract_exif_jpeg_basic(path) -> dict:
    """无 Pillow 时的 JPEG EXIF 兜底解析（只读 APP1 段，绝不把整图读进内存）。"""
    try:
        with open(path, "rb") as f:
            if f.read(2) != b"\xff\xd8":
                return {}
            read_total = 0
            while read_total < 4 * 1024 * 1024:
                b = f.read(1)
                read_total += 1
                if not b:
                    break
                if b != b"\xff":
                    continue
                marker = f.read(1)
                read_total += 1
                while marker == b"\xff":
                    marker = f.read(1)
                    read_total += 1
                if not marker:
                    break
                m = marker[0]
                if m in (0xd8, 0xd9) or 0xd0 <= m <= 0xd7:
                    continue
                seg_len_b = f.read(2)
                read_total += 2
                if len(seg_len_b) < 2:
                    break
                seg_len = struct.unpack(">H", seg_len_b)[0]
                if seg_len < 2:
                    break
                if m == 0xe1:
                    data = f.read(seg_len - 2)
                    read_total += seg_len - 2
                    if data.startswith(b"Exif\x00\x00"):
                        return _parse_tiff_exif(data[6:])
                elif m == 0xda:                                  # Start Of Scan
                    break
                else:
                    f.seek(seg_len - 2, os.SEEK_CUR)
                    read_total += seg_len - 2
    except Exception:                                           # noqa: BLE001
        return {}
    return {}


def media_dimensions(path) -> tuple[int | None, int | None]:
    """尽力读取图片分辨率（宽, 高）；读不到返回 (None, None)，绝不抛错。"""
    p = Path(path)
    if not is_image_name(p.name) or not PIL_AVAILABLE:
        return None, None
    try:
        with _PILImage.open(str(p)) as im:
            w, h = im.size
            if w and h:
                return int(w), int(h)
    except Exception:                                           # noqa: BLE001
        pass
    return None, None


def extract_photo_exif(path, file_name: str = "") -> dict:
    """提取 EXIF 元数据（失败/非图片一律返回空 dict，由调用方兜底）。"""
    data = _extract_exif_pillow(path)
    name_low = str(file_name or Path(path).name).lower()
    if name_low.endswith((".jpg", ".jpeg")):
        if not data.get("camera") or not data.get("datetime_raw") or not data.get("location"):
            basic = _extract_exif_jpeg_basic(path)
            for key, value in basic.items():
                if value and not data.get(key):
                    data[key] = value
    return data


def build_photo_metadata(path, *, file_name: str, file_size: int, mtime: float | None,
                         source_hint: str = "", source_fallback: str = "",
                         device_model: str = "") -> dict:
    """新入库/补扫照片的元数据（EXIF 优先，缺省兜底 mtime/默认地点/设备/来源文件夹名）。"""
    try:
        mtime_f = float(mtime) if mtime is not None else float(Path(path).stat().st_mtime)
    except (OSError, TypeError, ValueError):
        mtime_f = time.time()
    exif = extract_photo_exif(path, file_name=file_name)
    taken_ts = _parse_exif_datetime_ts(exif.get("datetime_raw"))
    if taken_ts is None:
        taken_ts = mtime_f
    location = exif.get("location") or META_DEFAULT_LOCATION
    camera = exif.get("camera") or clean_device_model(device_model) or META_DEFAULT_CAMERA
    source = normalize_source_label(source_hint, fallback=source_fallback)
    return {
        "taken_at": _format_taken_at(taken_ts),
        "taken_at_ts": float(taken_ts),
        "location": location,
        "camera": camera,
        "source": source,
        "device_model": clean_device_model(device_model),
    }


def photo_meta_dict(photo: "Photo", meta: dict | None) -> dict:
    """原照片卡片字段 + 元数据字段（兼容时间线/收藏夹卡片结构）。"""
    payload = photo.to_dict()
    meta = meta or {}
    payload.update({
        "sha256": meta.get("sha256", ""),
        "taken_at": meta.get("taken_at") or _format_taken_at(photo.mtime),
        "taken_at_ts": float(meta.get("taken_at_ts") or photo.mtime),
        "location": meta.get("location") or META_DEFAULT_LOCATION,
        "camera": meta.get("camera") or META_DEFAULT_CAMERA,
        "source": meta.get("source") or META_DEFAULT_SOURCE,
    })
    return payload


class BackupLedger:
    """手机备份的 SHA-256 去重账本 + 元数据索引（SQLite，存放于 app_home）。

    - `backup_ledger`：sha256 主键，记录照片元数据与最后已知相对路径；
    - `backup_file_index`：rel_path → sha256（按路径缓存，文件未变时无需重复哈希）；
    - 每次操作独立连接 + 进程内锁，兼容 ThreadingHTTPServer 多线程访问。
    """

    def __init__(self, path):
        self.path = Path(path)
        self.path.parent.mkdir(parents=True, exist_ok=True)
        self._lock = threading.RLock()
        self._init_schema()

    def _connect(self):
        conn = sqlite3.connect(str(self.path), timeout=15.0)
        conn.row_factory = sqlite3.Row
        try:
            conn.execute("PRAGMA busy_timeout=15000")
        except sqlite3.Error:
            pass
        return conn

    def _init_schema(self) -> None:
        with self._lock:
            conn = self._connect()
            try:
                conn.executescript(
                    """
                    CREATE TABLE IF NOT EXISTS backup_ledger (
                        sha256 TEXT PRIMARY KEY,
                        rel_path TEXT NOT NULL DEFAULT '',
                        file_name TEXT NOT NULL DEFAULT '',
                        file_size INTEGER NOT NULL DEFAULT 0,
                        taken_at TEXT NOT NULL DEFAULT '',
                        taken_at_ts REAL NOT NULL DEFAULT 0,
                        location TEXT NOT NULL DEFAULT '默认地点',
                        camera TEXT NOT NULL DEFAULT '未知设备',
                        source TEXT NOT NULL DEFAULT '未知来源',
                        created_at REAL NOT NULL DEFAULT 0,
                        device_model TEXT NOT NULL DEFAULT '',
                        mtime REAL NOT NULL DEFAULT 0
                    );
                    CREATE INDEX IF NOT EXISTS idx_backup_ledger_rel_path
                        ON backup_ledger(rel_path);
                    CREATE TABLE IF NOT EXISTS backup_file_index (
                        rel_path TEXT PRIMARY KEY,
                        sha256 TEXT NOT NULL,
                        file_size INTEGER NOT NULL DEFAULT 0,
                        mtime REAL NOT NULL DEFAULT 0,
                        indexed_at REAL NOT NULL DEFAULT 0
                    );
                    """
                )
                conn.commit()
            finally:
                conn.close()

    @staticmethod
    def normalize_sha256(raw) -> str:
        text = str(raw or "").strip().lower()
        if len(text) != 64:
            return ""
        try:
            int(text, 16)
        except ValueError:
            return ""
        return text

    def all_hashes(self) -> set:
        with self._lock:
            conn = self._connect()
            try:
                rows = conn.execute("SELECT sha256 FROM backup_ledger").fetchall()
                return {str(r[0]).lower() for r in rows if r and r[0]}
            finally:
                conn.close()

    def existing_hashes(self, hashes) -> set:
        wanted = [self.normalize_sha256(h) for h in hashes]
        wanted = [h for h in wanted if h]
        found = set()
        if not wanted:
            return found
        with self._lock:
            conn = self._connect()
            try:
                for i in range(0, len(wanted), 400):
                    chunk = wanted[i:i + 400]
                    marks = ",".join("?" for _ in chunk)
                    rows = conn.execute(
                        "SELECT sha256 FROM backup_ledger WHERE sha256 IN (%s)" % marks,
                        chunk).fetchall()
                    found.update(str(r[0]).lower() for r in rows)
            finally:
                conn.close()
        return found

    def get(self, sha256: str) -> dict | None:
        sha = self.normalize_sha256(sha256)
        if not sha:
            return None
        with self._lock:
            conn = self._connect()
            try:
                row = conn.execute(
                    "SELECT * FROM backup_ledger WHERE sha256 = ?", (sha,)).fetchone()
                return dict(row) if row else None
            finally:
                conn.close()

    def get_by_rel(self, rel_path: str) -> dict | None:
        with self._lock:
            conn = self._connect()
            try:
                row = conn.execute(
                    "SELECT b.* FROM backup_file_index f "
                    "JOIN backup_ledger b ON b.sha256 = f.sha256 "
                    "WHERE f.rel_path = ?", (str(rel_path),)).fetchone()
                return dict(row) if row else None
            finally:
                conn.close()

    def meta_by_rels(self, rels) -> dict:
        rels = [str(r) for r in rels if r]
        result = {}
        if not rels:
            return result
        with self._lock:
            conn = self._connect()
            try:
                for i in range(0, len(rels), 400):
                    chunk = rels[i:i + 400]
                    marks = ",".join("?" for _ in chunk)
                    rows = conn.execute(
                        "SELECT f.rel_path AS _index_rel, b.sha256 AS sha256, "
                        "b.rel_path AS rel_path, b.file_name AS file_name, "
                        "b.file_size AS file_size, b.taken_at AS taken_at, "
                        "b.taken_at_ts AS taken_at_ts, b.location AS location, "
                        "b.camera AS camera, b.source AS source, "
                        "b.created_at AS created_at, b.device_model AS device_model, "
                        "b.mtime AS mtime "
                        "FROM backup_file_index f "
                        "JOIN backup_ledger b ON b.sha256 = f.sha256 "
                        "WHERE f.rel_path IN (%s)" % marks, chunk).fetchall()
                    for row in rows:
                        item = dict(row)
                        rel = item.pop("_index_rel", "")
                        if rel:
                            result[rel] = item
            finally:
                conn.close()
        return result

    def record(self, sha256: str, *, rel_path: str, file_name: str, file_size: int,
               meta: dict, mtime: float | None = None, created_at: float | None = None) -> dict:
        sha = self.normalize_sha256(sha256)
        if not sha:
            raise PhotoSorterError("sha256 非法")
        now = float(created_at if created_at is not None else time.time())
        mtime_val = float(mtime if mtime is not None else 0.0)
        params = {
            "sha256": sha,
            "rel_path": str(rel_path or ""),
            "file_name": str(file_name or ""),
            "file_size": int(file_size or 0),
            "taken_at": str(meta.get("taken_at") or ""),
            "taken_at_ts": float(meta.get("taken_at_ts") or 0.0),
            "location": str(meta.get("location") or META_DEFAULT_LOCATION),
            "camera": str(meta.get("camera") or META_DEFAULT_CAMERA),
            "source": str(meta.get("source") or META_DEFAULT_SOURCE),
            "created_at": now,
            "device_model": str(meta.get("device_model") or ""),
            "mtime": mtime_val,
        }
        with self._lock:
            conn = self._connect()
            try:
                conn.execute(
                    "INSERT INTO backup_ledger (sha256, rel_path, file_name, file_size, "
                    "taken_at, taken_at_ts, location, camera, source, created_at, "
                    "device_model, mtime) VALUES (:sha256, :rel_path, :file_name, "
                    ":file_size, :taken_at, :taken_at_ts, :location, :camera, :source, "
                    ":created_at, :device_model, :mtime) "
                    "ON CONFLICT(sha256) DO UPDATE SET "
                    "rel_path = excluded.rel_path, file_name = excluded.file_name, "
                    "file_size = excluded.file_size, taken_at = excluded.taken_at, "
                    "taken_at_ts = excluded.taken_at_ts, location = excluded.location, "
                    "camera = excluded.camera, source = excluded.source, "
                    "device_model = excluded.device_model, mtime = excluded.mtime",
                    params)
                conn.commit()
                row = conn.execute(
                    "SELECT * FROM backup_ledger WHERE sha256 = ?", (sha,)).fetchone()
                return dict(row)
            finally:
                conn.close()

    def set_file_index(self, rel_path: str, sha256: str, file_size: int,
                       mtime: float) -> None:
        with self._lock:
            conn = self._connect()
            try:
                conn.execute(
                    "INSERT INTO backup_file_index (rel_path, sha256, file_size, mtime, indexed_at) "
                    "VALUES (?, ?, ?, ?, ?) ON CONFLICT(rel_path) DO UPDATE SET "
                    "sha256 = excluded.sha256, file_size = excluded.file_size, "
                    "mtime = excluded.mtime, indexed_at = excluded.indexed_at",
                    (str(rel_path), str(sha256), int(file_size), float(mtime), time.time()))
                conn.commit()
            finally:
                conn.close()

    def rename_path(self, old_rel: str, new_rel: str, *,
                    file_name: str = "", file_size: int | None = None,
                    mtime: float | None = None) -> dict:
        """重命名/移动后同步账本与路径缓存（元数据与 created_at 原样保留）。"""
        old = str(old_rel or "").strip()
        new = str(new_rel or "").strip()
        if not old or not new or old == new:
            return {"updated": 0, "old_rel": old, "new_rel": new}
        updated = 0
        with self._lock:
            conn = self._connect()
            try:
                row = conn.execute(
                    "SELECT sha256, file_size, mtime FROM backup_file_index WHERE rel_path = ?",
                    (old,)).fetchone()
                if row is not None:
                    sha = str(row["sha256"])
                    size = int(row["file_size"] if file_size is None else file_size)
                    mt = float(row["mtime"] if mtime is None else mtime)
                    name = str(file_name or new.rsplit("/", 1)[-1])
                    conn.execute("DELETE FROM backup_file_index WHERE rel_path = ?", (old,))
                    conn.execute(
                        "INSERT INTO backup_file_index (rel_path, sha256, file_size, mtime, indexed_at) "
                        "VALUES (?, ?, ?, ?, ?) ON CONFLICT(rel_path) DO UPDATE SET "
                        "sha256 = excluded.sha256, file_size = excluded.file_size, "
                        "mtime = excluded.mtime, indexed_at = excluded.indexed_at",
                        (new, sha, size, mt, time.time()))
                    cur = conn.execute(
                        "UPDATE backup_ledger SET rel_path = ?, file_name = ?, "
                        "file_size = ?, mtime = ? WHERE sha256 = ?",
                        (new, name, size, mt, sha))
                    updated = int(cur.rowcount or 0)
                    conn.commit()
            finally:
                conn.close()
        return {"updated": updated, "old_rel": old, "new_rel": new}

    def sync_photos(self, root, photos, trash_dir_name: str = DEFAULT_TRASH_DIR) -> dict:
        """惰性补扫图库已有照片：新增/变化文件计算 sha256 并补全元数据，未变文件走路径缓存。

        返回 `{"total": 当前照片数, "indexed_now": 本次补扫数, "hashed_bytes": 本次哈希字节数}`。
        """
        root_p = Path(root).resolve()
        photo_list = list(photos or [])
        current = {p.rel: p for p in photo_list}
        indexed_now = 0
        hashed_bytes = 0
        with self._lock:
            conn = self._connect()
            try:
                index_rows = {
                    str(row["rel_path"]): dict(row)
                    for row in conn.execute(
                        "SELECT rel_path, sha256, file_size, mtime FROM backup_file_index").fetchall()
                }
                ledger_shas = {
                    str(row[0]).lower()
                    for row in conn.execute("SELECT sha256 FROM backup_ledger").fetchall()
                }
                now = time.time()
                for photo in photo_list:
                    row = index_rows.get(photo.rel)
                    if (row
                            and int(row.get("file_size") or 0) == int(photo.size)
                            and abs(float(row.get("mtime") or 0.0) - float(photo.mtime)) < 1e-6
                            and str(row.get("sha256") or "").lower() in ledger_shas):
                        continue
                    path = root_p / Path(*photo.rel.split("/"))
                    if not path.is_file():
                        continue
                    try:
                        sha = compute_file_sha256(path)
                    except OSError:
                        continue
                    if not sha:
                        continue
                    if sha not in ledger_shas:
                        meta = build_photo_metadata(
                            path, file_name=path.name, file_size=int(photo.size),
                            mtime=float(photo.mtime),
                            source_fallback=source_fallback_from_rel(photo.rel))
                        conn.execute(
                            "INSERT OR IGNORE INTO backup_ledger (sha256, rel_path, file_name, "
                            "file_size, taken_at, taken_at_ts, location, camera, source, "
                            "created_at, device_model, mtime) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)",
                            (sha, photo.rel, path.name, int(photo.size),
                             meta["taken_at"], float(meta["taken_at_ts"]),
                             meta["location"], meta["camera"], meta["source"],
                             now, meta["device_model"], float(photo.mtime)))
                        ledger_shas.add(sha)
                    else:
                        # 分类移动/重命名后同步账本里的当前路径（元数据/created_at 保持不变）
                        conn.execute(
                            "UPDATE backup_ledger SET rel_path = ?, file_name = ?, "
                            "file_size = ?, mtime = ? WHERE sha256 = ?",
                            (photo.rel, path.name, int(photo.size), float(photo.mtime), sha))
                    conn.execute(
                        "INSERT INTO backup_file_index (rel_path, sha256, file_size, mtime, indexed_at) "
                        "VALUES (?, ?, ?, ?, ?) ON CONFLICT(rel_path) DO UPDATE SET "
                        "sha256 = excluded.sha256, file_size = excluded.file_size, "
                        "mtime = excluded.mtime, indexed_at = excluded.indexed_at",
                        (photo.rel, sha, int(photo.size), float(photo.mtime), now))
                    index_rows[photo.rel] = {
                        "rel_path": photo.rel, "sha256": sha,
                        "file_size": int(photo.size), "mtime": float(photo.mtime),
                    }
                    indexed_now += 1
                    hashed_bytes += int(photo.size)
                stale = [rel for rel in index_rows if rel not in current]
                for i in range(0, len(stale), 400):
                    chunk = stale[i:i + 400]
                    marks = ",".join("?" for _ in chunk)
                    conn.execute(
                        "DELETE FROM backup_file_index WHERE rel_path IN (%s)" % marks, chunk)
                conn.commit()
            finally:
                conn.close()
        return {
            "total": len(photo_list),
            "indexed_now": indexed_now,
            "hashed_bytes": hashed_bytes,
        }


def facet_counts(metas: Sequence[dict], key: str, default: str = "") -> list[dict]:
    counter = Counter()
    for meta in metas or ():
        value = clean_meta_text((meta or {}).get(key), 80) or default
        if value:
            counter[value] += 1
    return [{"value": value, "count": count}
            for value, count in sorted(counter.items(), key=lambda pair: (-pair[1], pair[0]))]
