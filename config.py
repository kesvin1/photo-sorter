# -*- coding: utf-8 -*-
"""照片筛选器 · 配置读写（原子写 / 字段校验 / 类目按图库独立保存）。

存放位置：%LOCALAPPDATA%\\PhotoSorter\\config.json（可用 PHOTO_SORTER_APP_HOME 改）。
设计要点：
  - **类目按图库各存一份**；打开一个从未配置过的新图库时默认空分类 `[]`，
    不隐式继承上一个图库的配置。需要沿用时可显式调用
    「导入上次分类配置」（`import_last_categories`）。
  - 配置损坏不静默糊弄：备份成 `config.corrupt-<时间戳>.json`，回默认值并把
    `config_warning` 暴露给界面，让人知道发生过什么。
  - 原子写（临时文件 + os.replace），断电不会留下半个 JSON。
"""
from __future__ import annotations

import copy
import json
import os
import re
import time
from pathlib import Path

import library

DEFAULTS = {
    "version": 2,
    "last_library": "",
    "categories": [],                  # 数量不限的分类/快捷槽（0 预设起步）
    "library_categories": {},          # {"C:\\path": [槽位]}
    "retention_days": 14,              # 0 = 永不自动清理
    "page_size": 60,
    "thumb_width": 320,
    "trash_dir_name": library.DEFAULT_TRASH_DIR,
    "mobile_signal_mode": "public",    # public=公共免费信令（默认） / custom=自建信标服务器
    "mobile_signal_custom_url": "",    # 自定义信标服务器地址（如 http://your-server:8799）
    "mobile_turn_urls": "",            # 可选 TURN 兜底（对称 NAT IPv4）：逗号/空格分隔的 turn:/turns: URL，默认留空
    "mobile_turn_secret": "",          # TURN 凭据：user:pass 静态凭据，或共享 secret（REST 临时凭据）；默认留空
}
MAX_LIBRARY_ENTRIES = 50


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
        out["categories"] = library.normalize_categories(raw.get("categories"), trash_name)

        libs = raw.get("library_categories") or {}
        if not isinstance(libs, dict):
            raise ConfigError("library_categories 必须是对象")
        cleaned: dict[str, list] = {}
        for key, cats in libs.items():
            if not isinstance(key, str) or not key.strip():
                continue
            try:
                cleaned[key] = library.normalize_categories(cats, trash_name)
            except library.InvalidNameError:
                continue          # 单个图库的类目坏了不拖垮整份配置
            if len(cleaned) >= MAX_LIBRARY_ENTRIES:
                break
        out["library_categories"] = cleaned
        mode = str(raw.get("mobile_signal_mode") or out["mobile_signal_mode"]).strip().lower()
        if mode not in ("public", "custom"):
            mode = "public"
        out["mobile_signal_mode"] = mode
        custom = str(raw.get("mobile_signal_custom_url") or "").strip().rstrip("/")
        if custom and not (custom.startswith("http://") or custom.startswith("https://")):
            custom = ""
        out["mobile_signal_custom_url"] = custom
        turn_urls = str(raw.get("mobile_turn_urls") or "").strip()
        out["mobile_turn_urls"] = turn_urls[:600]
        out["mobile_turn_secret"] = str(raw.get("mobile_turn_secret") or "").strip()[:256]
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
        """该图库专属的分类配置；从未配置过的新图库返回空列表（不隐式继承）。"""
        if not root:
            return []
        entry = self.data["library_categories"].get(library_key(root))
        if entry is not None:
            return entry
        return []

    def last_categories(self) -> list[dict]:
        """上一次保存的非空分类配置（深拷贝，供显式「导入上次分类配置」使用）。"""
        return copy.deepcopy(self.data.get("categories") or [])

    def import_last_categories(self, root, persist: bool = True) -> list[dict]:
        """显式把上一次保存的分类配置复制给指定图库。"""
        cats = library.normalize_categories(self.last_categories(), self.trash_dir_name)
        return self.set_categories(root, cats, persist=persist)

    def set_categories(self, root, categories: list[dict], persist: bool = True) -> list[dict]:
        cats = library.normalize_categories(categories, self.trash_dir_name)
        if cats:
            # 全局「上一次分类配置」只记录非空配置：在尚未配置的新图库里点保存
            # （空列表）不会把上一个图库的配置擦掉，导入入口仍可用。
            self.data["categories"] = cats
        if root:
            libs = self.data["library_categories"]
            libs[library_key(root)] = cats
            while len(libs) > MAX_LIBRARY_ENTRIES:
                libs.pop(next(iter(libs)))                   # 丢最久没动过的一条
        if persist:
            self.save()
        return cats

    def set_last_library(self, root, persist: bool = True) -> None:
        self.data["last_library"] = str(Path(root).resolve())
        if persist:
            self.save()

    def update_settings(self, *, retention_days=None, page_size=None, thumb_width=None,
                        persist: bool = True) -> dict:
        # 先把所有传入字段校验成局部值：任何一个非法都在改内存/落盘前抛错，杜绝半写入。
        changes = {}
        if retention_days is not None:
            changes["retention_days"] = _norm_retention(retention_days)
        if page_size is not None:
            changes["page_size"] = _norm_page_size(page_size)
        if thumb_width is not None:
            changes["thumb_width"] = _norm_thumb_width(thumb_width)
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
        }

    # ---------------------------------------------------------------- 手机信标模式
    def mobile_signal_mode(self) -> str:
        return str(self.data.get("mobile_signal_mode") or "public")

    def mobile_signal_custom_url(self) -> str:
        return str(self.data.get("mobile_signal_custom_url") or "")

    def set_mobile_signal(self, mode: str, custom_url: str = "", persist: bool = True) -> dict:
        norm_mode = str(mode or "public").strip().lower()
        if norm_mode not in ("public", "custom"):
            raise ConfigError("信标模式只支持 public / custom")
        url = str(custom_url or "").strip().rstrip("/")
        if norm_mode == "custom":
            if not url or not (url.startswith("http://") or url.startswith("https://")):
                raise ConfigError("自定义信标服务器地址必须以 http:// 或 https:// 开头")
        self.data["mobile_signal_mode"] = norm_mode
        self.data["mobile_signal_custom_url"] = url if norm_mode == "custom" else ""
        if persist:
            self.save()
        return {"mode": norm_mode, "custom_url": self.data["mobile_signal_custom_url"]}

    # ---------------------------------------------------------------- 手机 TURN 兜底（可选）
    def mobile_turn_urls(self) -> str:
        return str(self.data.get("mobile_turn_urls") or "")

    def mobile_turn_secret(self) -> str:
        return str(self.data.get("mobile_turn_secret") or "")

    @staticmethod
    def parse_turn_urls(raw) -> list:
        if isinstance(raw, (list, tuple)):
            parts = [str(x).strip() for x in raw]
        else:
            text = str(raw or "").replace("\n", ",").replace(";", ",")
            parts = [p.strip() for p in text.replace(" ", ",").split(",")]
        urls = []
        for p in parts:
            if not p:
                continue
            if not re.match(r"^turns?:", p, re.IGNORECASE):
                raise ConfigError("TURN 地址必须以 turn: 或 turns: 开头：%s" % p[:40])
            if p not in urls:
                urls.append(p)
        if len(urls) > 4:
            raise ConfigError("TURN 服务器地址最多 4 个")
        return urls

    def set_mobile_turn(self, urls, secret: str = "", persist: bool = True) -> dict:
        parsed = Config.parse_turn_urls(urls)
        cred = str(secret or "").strip()
        if len(cred) > 256:
            raise ConfigError("TURN 凭据过长（最多 256 字符）")
        if not parsed:
            cred = ""
        self.data["mobile_turn_urls"] = ",".join(parsed)
        self.data["mobile_turn_secret"] = cred
        if persist:
            self.save()
        return {"configured": bool(parsed), "urls": parsed, "has_secret": bool(cred)}
