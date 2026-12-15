# -*- coding: utf-8 -*-
"""照片筛选器 · 本地 HTTP 服务（静态页 + JSON API + 流式原图 + 缩略图缓存）。

由 client_app.py 作为子进程拉起并托管生命周期；冻结包通过 `--serve` 自调用。

安全边界（每一轮验收都要复测）：
  - **默认只绑 127.0.0.1**（make_server 里硬校验，不监听 0.0.0.0）；显式 `--lan` /
    `PHOTO_SORTER_LAN=1` 时才由 lan_access 开启双栈 + 连接密码鉴权（远端 /api/* 与 /bridge/* 需 Token）。
  - 静态资源：unquote 后 resolve()，必须仍在 web/ 内，否则 403（含 `..%2f` 变体）。
  - 图片 id：只在图库根内解析，盘符 / UNC / `..` / NTFS 数据流 / 非图片扩展名一律拒绝。
  - 写操作（POST）：必须带 `X-PhotoSorter: 1`，且 Origin（若有）必须同源，
    防别的网页用表单/脚本偷偷指挥本地服务删照片（/api/lan/auth 用连接密码 + 限流保护）。
  - 请求体上限 2 MB；非 GET/HEAD/POST 一律 404。
"""
from __future__ import annotations

import argparse
import base64
import hashlib
import hmac
import ipaddress
import json
import mimetypes
import os
import re
import secrets
import shutil
import socket
import struct
import threading
import time
import urllib.error
import urllib.parse
import urllib.request
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from xml.sax.saxutils import escape as xml_escape

import config as config_mod
import lan_access
import library
import p2p_host
import public_signal
import paths
import thumb_warmer

try:                                            # 有 Pillow 就生成真缩略图
    from PIL import Image, ImageOps
    PIL_AVAILABLE = True
except Exception:                               # noqa: BLE001
    Image = ImageOps = None
    PIL_AVAILABLE = False

HOST = "127.0.0.1"
MAX_BODY = 2 * 1024 * 1024
MAX_UPLOAD = 256 * 1024 * 1024          # 拖拽投喂单个文件上限（浏览器上传走原始字节）
def static_dir() -> Path:
    """静态资源目录：冻结运行时优先 PyInstaller 的 sys._MEIPASS/web。"""
    return paths.resource_root() / "web"


STATIC_DIR = static_dir()

_mimetypes = mimetypes
_mimetypes.add_type("application/javascript", ".js")
_mimetypes.add_type("text/css", ".css")
_mimetypes.add_type("image/svg+xml", ".svg")

# Windows 的 mimetypes 会读注册表，个别机器上 .webp/.bmp 会返回 None；
# 本项目支持的六种图片格式用固定表，别让浏览器收到 octet-stream 而拒绝显示。
IMAGE_MIME = {
    ".jpg": "image/jpeg", ".jpeg": "image/jpeg", ".png": "image/png",
    ".webp": "image/webp", ".gif": "image/gif", ".bmp": "image/bmp",
}
# 视频 MIME 同样用固定表（不依赖 Windows 注册表，Edge 播放才能收到正确类型）
VIDEO_MIME = {
    ".mp4": "video/mp4", ".m4v": "video/x-m4v", ".webm": "video/webm",
    ".mov": "video/quicktime", ".mkv": "video/x-matroska", ".avi": "video/x-msvideo",
}


def content_type_for(path) -> str:
    ext = Path(path).suffix.lower()
    if ext in IMAGE_MIME:
        return IMAGE_MIME[ext]
    if ext in VIDEO_MIME:
        return VIDEO_MIME[ext]
    return _mimetypes.guess_type(str(path))[0] or "application/octet-stream"


def parse_byte_range(header, total: int):
    """解析单段 `Range: bytes=...`，返回 `(start, end)`（含）。

    - 返回 None：没有 Range / 多段 Range（忽略并回 200 全文件）；
    - 抛 ValueError：格式非法或越界（调用方回 416 + `Content-Range: bytes */total`）。
    """
    if not header:
        return None
    text = str(header).strip()
    if not text.lower().startswith("bytes="):
        return None
    spec = text[6:].strip()
    if not spec:
        raise ValueError("Range 为空")
    if "," in spec:
        return None                                   # 多段 Range 不支持：诚实忽略，回整文件 200
    if spec.count("-") != 1:
        raise ValueError("Range 格式非法")
    first, last = spec.split("-", 1)
    first, last = first.strip(), last.strip()
    total = max(0, int(total))
    if first == "":
        if not last.isdigit():
            raise ValueError("Range 后缀非法")
        suffix = int(last)
        if suffix <= 0 or total <= 0:
            raise ValueError("Range 越界")
        start = max(0, total - suffix)
        return start, total - 1
    if not first.isdigit():
        raise ValueError("Range 起点非法")
    start = int(first)
    if total <= 0 or start >= total:
        raise ValueError("Range 越界")
    if last == "":
        return start, total - 1
    if not last.isdigit():
        raise ValueError("Range 终点非法")
    end = int(last)
    if end < start:
        raise ValueError("Range 越界")
    if end >= total:
        end = total - 1
    return start, end


class ApiError(library.PhotoSorterError):
    def __init__(self, message, status=400, extra=None):
        super().__init__(message)
        self.status = int(status)
        # 附加到错误 JSON 里的字段（例如删除非空分类时的 count），前端据此弹选择框
        self.extra = dict(extra or {})


def _usage_summary(usage: dict) -> str:
    """把 category_usage() 的计数写成一句给人看的提示（照片 / 其它文件 / 子文件夹）。"""
    bits = []
    if usage.get("photos"):
        bits.append("%d 张照片" % usage["photos"])
    if usage.get("files"):
        bits.append("%d 个非照片/视频文件" % usage["files"])
    if usage.get("dirs"):
        bits.append("%d 个子文件夹" % usage["dirs"])
    return "、".join(bits) or "0 个文件"


# --------------------------------------------------------------------------- 状态
class AppState:
    """服务进程里的全部可变状态（配置、扫描缓存、撤回栈、心跳）。"""

    def __init__(self, config_path, app_home, log=None, load_last=True):
        self.app_home = Path(app_home)
        self.config = config_mod.Config.load(config_path)
        self.lock = threading.RLock()
        self.thumb_lock = threading.Lock()
        self.pick_lock = threading.Lock()
        self.thumb_misses: dict[str, float] = {}      # 视频缩略图失败短缓存，避免反复走 COM
        self.undo = library.UndoStack(50)
        self.page_ping = 0.0
        self.photos: list[library.Photo] = []
        self.root: Path | None = None
        self.categories = self.config.categories_for(None)
        self.scanned_at = 0.0
        self.scan_error = ""
        self.trash_error = ""
        self.last_cleanup: dict | None = None
        self.started_at = time.time()
        self.warnings: list[str] = []
        self.log = log or (lambda msg: None)
        if self.config.warning:
            self.warn(self.config.warning)

        if load_last:
            last = str(self.config.get("last_library") or "")
            if last and Path(last).is_dir():
                try:
                    self.open_library(last, persist=False)
                except Exception as e:                          # noqa: BLE001
                    self.warn("上次的图库打不开（%s），请重新选择：%s" % (last, e))
            elif last:
                self.warn("上次的图库已不存在：%s" % last)
            else:
                # 只有在显式设置了 PHOTO_SORTER_DEFAULT_LIBRARY 时才自动打开/创建它
                # （测试隔离或部署显式指定）。普通首次启动没有上次图库：绝不自动
                # 创建任何目录（包括 C 盘根目录），停留在引导页让用户自选图库。
                env_default = (os.environ.get("PHOTO_SORTER_DEFAULT_LIBRARY") or "").strip()
                if env_default:
                    try:
                        default = paths.ensure_default_library(env_default)
                        self.open_library(default, persist=True)
                    except Exception as e:                      # noqa: BLE001
                        self.warn("默认图库打不开/建不了（%s），请手动选择图库" % e)

    # ------------------------------------------------------------ 基础
    def warn(self, msg: str) -> None:
        msg = str(msg)
        if msg not in self.warnings:
            self.warnings.append(msg)
            del self.warnings[:-8]
        self.log("警告：%s" % msg)

    def require_root(self) -> Path:
        if self.root is None:
            raise ApiError("还没有选择图库：先点右上角「选择图库」", 409)
        return self.root

    def trash(self) -> library.Trash:
        root = self.require_root()
        return library.Trash(root, self.config.trash_dir_name, self.config.retention_days)

    def _safe_trash_count(self) -> int:
        try:
            n = self.trash().count()
            self.trash_error = ""
            return n
        except library.TrashError as e:
            self.trash_error = str(e)
            return 0
        except Exception:                                       # noqa: BLE001
            return 0

    def _trash_expired(self) -> int:
        """按当前保留天数统计已到期条数（只读，绝不删除）。"""
        if self.root is None:
            return 0
        try:
            return self.trash().count_expired(self.config.retention_days)
        except Exception as e:                                  # noqa: BLE001
            self.warn("统计回收站到期数量失败：%s" % e)
            return 0

    def _purge_expired(self) -> dict:
        if self.root is None:
            return {"removed": [], "missing": [], "kept": 0}
        try:
            result = self.trash().purge_expired()
            result["at"] = time.time()
            self.last_cleanup = result
            if result.get("removed"):
                # 到期清理掉的照片也等于「那条删除撤不回来了」：同步清掉撤回栈里的
                # trash 记录，否则下次按 Backspace 会去还原一条已不存在的记录、卡在 409。
                self.undo.drop_trash_ids(result["removed"])
                self.log("回收站到期清理：删除 %d 条" % len(result["removed"]))
            return result
        except Exception as e:                                  # noqa: BLE001
            self.warn("回收站到期清理失败：%s" % e)
            return {"error": str(e), "removed": [], "missing": [], "kept": 0}

    # ------------------------------------------------------------ 图库
    def open_library(self, raw_path, persist: bool = True) -> dict:
        text = str(raw_path or "").strip().strip('"')
        if not text:
            raise ApiError("图库路径不能为空")
        root = Path(text).expanduser()
        try:
            root = root.resolve()
        except OSError as e:
            raise ApiError("图库路径无法解析：%s" % e)
        if not root.is_dir():
            raise ApiError("图库目录不存在或不是文件夹：%s" % root, 409)
        with self.lock:
            photos = library.scan(root, self.config.trash_dir_name)
            self.root = root
            self.categories = self.config.categories_for(root)
            self.photos = photos
            self.scanned_at = time.time()
            self.scan_error = ""
            self.undo.clear()
            if persist:
                self.config.set_last_library(root, persist=True)
            else:
                self.config.data["last_library"] = str(root)
            self.log("打开图库：%s（%d 张照片）" % (root, len(photos)))
            # 只检查、只标记，绝不在这里删照片：到期清理必须由用户在回收站确认。
            try:
                self.trash().reconcile()
            except library.TrashError as e:
                self.warn("回收站索引异常，暂不对账：%s" % e)
            expired = self._trash_expired()
        result = {"root": str(root), "total": len(photos), "expired": expired, "cleanup": None}
        return result

    def _rescan(self) -> int:
        root = self.require_root()
        self.photos = library.scan(root, self.config.trash_dir_name)
        self.scanned_at = time.time()
        self.scan_error = ""
        return len(self.photos)

    def _move_in_cache(self, old_rel: str, new_rel: str) -> None:
        try:
            st = (self.root / new_rel).stat()
        except OSError:
            self._remove_from_cache(old_rel)
            return
        photo = library.Photo(new_rel, float(st.st_mtime), int(st.st_size))
        for i, p in enumerate(self.photos):
            if p.rel == old_rel:
                self.photos[i] = photo
                break
        else:
            self.photos.append(photo)
        self.photos.sort(key=lambda ph: (-ph.mtime, ph.rel))

    def _remove_from_cache(self, rel: str) -> None:
        self.photos = [p for p in self.photos if p.rel != rel]

    def _add_to_cache(self, rel: str) -> None:
        try:
            st = (self.root / rel).stat()
        except OSError:
            return
        photo = library.Photo(rel, float(st.st_mtime), int(st.st_size))
        if any(p.rel == rel for p in self.photos):
            self._move_in_cache(rel, rel)
            return
        self.photos.append(photo)
        self.photos.sort(key=lambda ph: (-ph.mtime, ph.rel))

    # ------------------------------------------------------------ 视图
    def counts(self) -> dict:
        return library.library_counts(self.photos, self.categories, self._safe_trash_count())

    def state_payload(self) -> dict:
        with self.lock:
            counts = self.counts()
            media_counts = {
                "images": sum(1 for p in self.photos if p.media_type == "image"),
                "videos": sum(1 for p in self.photos if p.media_type == "video"),
            }
            trash_dir = ""
            if self.root is not None:
                try:
                    trash_dir = str(self.trash().path)
                except Exception:                           # noqa: BLE001
                    trash_dir = ""
            return {
                "ok": True,
                "version": paths.APP_VERSION,
                "root": str(self.root) if self.root else "",
                "library_exists": bool(self.root and self.root.is_dir()),
                "counts": counts,
                "media_counts": media_counts,
                "default_library": str(paths.default_library()),
                "last_categories_count": len(self.config.last_categories()),
                "settings": self.config.settings(),
                "paths": {
                    "config": str(self.config.path),
                    "logs": str(paths.log_dir(self.app_home)),
                    "thumbs": str(paths.thumb_dir(self.app_home)),
                    "trash": trash_dir,
                },
                "undo_depth": self.undo.depth(),
                "trash_expired": self._trash_expired(),
                "page_last_ping": self.page_ping,
                "thumbnails": PIL_AVAILABLE,
                "video_thumbnails": bool(PIL_AVAILABLE and os.name == "nt"),
                "scan_error": self.scan_error,
                "trash_error": self.trash_error,
                "warnings": list(self.warnings),
                "started_at": self.started_at,
                "now": time.time(),
            }

    def timeline(self, offset=0, limit=None, media="all") -> dict:
        with self.lock:
            self.require_root()
            limit = limit or self.config.page_size
            kind = library.normalize_media_filter(media)
            photos = library.filter_media(self.photos, kind)
            page = library.timeline_page(photos, offset, limit)
            page["media"] = kind
            page["all_total"] = len(self.photos)
            return page

    def unclassified(self, offset=0, limit=None, media="all") -> dict:
        with self.lock:
            self.require_root()
            limit = limit or self.config.page_size
            kind = library.normalize_media_filter(media)
            photos = library.filter_media(self.photos, kind)
            page = library.unclassified_page(photos, self.categories, offset, limit)
            page["categories"] = [c for c in self.categories if c.get("enabled")]
            page["media"] = kind
            all_unclassified = library.unclassified_photos(self.photos, self.categories)
            page["all_total"] = len(all_unclassified)
            return page

    def category_page(self, hotkey, offset=0, limit=None, media="all") -> dict:
        with self.lock:
            self.require_root()
            cat = library.category_by_hotkey(self.categories, hotkey)
            if cat is None:
                raise ApiError("没有这个类目：%s" % hotkey, 404)
            kind = library.normalize_media_filter(media)
            all_items = library.category_photos(self.photos, cat["folder"])
            items = library.filter_media(all_items, kind)
            page = library.timeline_page(items, offset, limit or self.config.page_size)
            page["category"] = cat
            page["media"] = kind
            page["all_total"] = len(all_items)
            return page

    def browse(self, rel_dir, offset=0, limit=None, recursive=False, media="all") -> dict:
        """目录层级浏览（主画布进入下一级 / 分拣页取某个子目录的照片 / 卡片拼贴递归取图）。"""
        with self.lock:
            root = self.require_root()
            kind = library.normalize_media_filter(media)
            filtered = library.filter_media(self.photos, kind)
            result = library.browse_dir(root, rel_dir or "", filtered,
                                        self.config.trash_dir_name, offset,
                                        limit or self.config.page_size,
                                        recursive=bool(recursive))
            rel = result["rel"]
            if recursive:
                all_current = ([p for p in self.photos if library.photo_in_folder(p.rel, rel)]
                               if rel else list(self.photos))
            else:
                all_current = library.dir_photos(self.photos, rel)
            result["media"] = kind
            result["all_total"] = len(all_current)
            result["all_videos"] = sum(1 for p in all_current if p.media_type == "video")
            result["all_images"] = sum(1 for p in all_current if p.media_type == "image")
            return result

    def _guard_not_trash(self, rel: str) -> None:
        """回收站里的文件不能参与分拣（只能先还原），否则会绕开 index.json。"""
        top = str(rel).split("/", 1)[0].casefold()
        if top == self.config.trash_dir_name.casefold():
            raise ApiError("回收站里的文件不能参与分拣，请先还原", 409)

    # ------------------------------------------------------------ 分拣
    def _classify_target(self, hotkey="", target="") -> dict:
        """归类目标：既支持快捷键槽位，也支持任意分类/子图库路径。"""
        text = str(target or "").strip()
        if text:
            folder = library.validate_target_path(text, self.config.trash_dir_name)
            top = library.top_folder_of(folder).casefold()
            tops = {str(c.get("folder") or "").casefold()
                    for c in self.categories if library.is_top_folder(c.get("folder"))}
            if top not in tops:
                raise ApiError("目标不在任何分类里：%s" % folder, 404)
            slot = library.category_by_folder(self.categories, folder)
            return {
                "id": slot.get("id") if slot else "",
                "hotkey": slot.get("hotkey") if slot else "",
                "name": slot.get("name") if slot else library.target_name(folder),
                "folder": folder,
                "enabled": True,
                "is_top": library.is_top_folder(folder),
            }
        cat = library.category_by_hotkey(self.categories, hotkey)
        if cat is None:
            raise ApiError("快捷键 %s 还没有设置分类（去「设置」里添加）" % (str(hotkey).strip() or "?"), 409)
        return cat

    def classify(self, token, hotkey, mode="move", target="") -> dict:
        mode = str(mode or "move").strip() or "move"
        if mode not in ("move", "copy"):
            raise ApiError("归类方式只能是 move（移动）或 copy（复制）")
        with self.lock:
            root = self.require_root()
            cat = self._classify_target(hotkey, target)
            src = library.decode_photo_id(token, root)
            rel = library.rel_posix(src, root)
            self._guard_not_trash(rel)
            if mode == "move":
                result = library.move_to_category(root, rel, cat, self.config.trash_dir_name)
                self._move_in_cache(rel, result["dest_rel"])
                self.undo.push({"kind": "move", "src_rel": rel, "dest_rel": result["dest_rel"],
                                "category": cat["name"], "hotkey": cat["hotkey"]})
            else:
                result = library.copy_to_category(root, rel, cat, self.config.trash_dir_name)
                self._add_to_cache(result["dest_rel"])
                self.undo.push({"kind": "copy_batch", "category": cat["name"],
                                "hotkey": cat["hotkey"],
                                "items": [{"src_rel": rel, "dest_rel": result["dest_rel"],
                                           "size": result.get("size"),
                                           "mtime_ns": result.get("mtime_ns")}]})
            result["mode"] = mode
            return result

    def classify_batch(self, tokens, hotkey, mode="move", target="") -> dict:
        """批量归类：多张照片一次移进/复制到同一个分类或子图库，一条撤回记录。"""
        if not isinstance(tokens, list) or not tokens:
            raise ApiError("没有指定要归类的图片")
        if len(tokens) > 200:
            raise ApiError("一次最多处理 200 张")
        mode = str(mode or "move").strip() or "move"
        if mode not in ("move", "copy"):
            raise ApiError("归类方式只能是 move（移动）或 copy（复制）")
        with self.lock:
            root = self.require_root()
            cat = self._classify_target(hotkey, target)
            moved, errors = [], []
            for token in tokens:
                try:
                    src = library.decode_photo_id(token, root)
                    rel = library.rel_posix(src, root)
                    self._guard_not_trash(rel)
                    if mode == "move":
                        result = library.move_to_category(root, rel, cat, self.config.trash_dir_name)
                        self._move_in_cache(rel, result["dest_rel"])
                    else:
                        result = library.copy_to_category(root, rel, cat, self.config.trash_dir_name)
                        self._add_to_cache(result["dest_rel"])
                    moved.append(result)
                except Exception as e:                          # noqa: BLE001
                    errors.append(str(e))
            if not moved:
                raise ApiError("批量归类失败：%s" % ("；".join(errors) or "未知原因"), 400)
            undo_items = []
            for m in moved:
                item = {"src_rel": m["src_rel"], "dest_rel": m["dest_rel"]}
                if "size" in m:
                    item["size"] = m["size"]
                if "mtime_ns" in m:
                    item["mtime_ns"] = m["mtime_ns"]
                undo_items.append(item)
            self.undo.push({
                "kind": "move_batch" if mode == "move" else "copy_batch",
                "category": cat["name"],
                "hotkey": cat["hotkey"],
                "items": undo_items,
            })
            return {"moved": moved, "errors": errors, "category": cat, "mode": mode}

    def favorite_photos(self, tokens) -> dict:
        """收藏 = 复制一份到固定 `收藏夹`，原照片保留原地；整批一条 copy 撤回记录。"""
        if not isinstance(tokens, list) or not tokens:
            raise ApiError("没有指定要收藏的图片")
        if len(tokens) > 200:
            raise ApiError("一次最多处理 200 张")
        with self.lock:
            root = self.require_root()
            copied, errors = [], []
            for token in tokens:
                try:
                    src = library.decode_photo_id(token, root)
                    rel = library.rel_posix(src, root)
                    self._guard_not_trash(rel)
                    result = library.copy_to_favorites(root, rel)
                    self._add_to_cache(result["dest_rel"])
                    copied.append(result)
                except Exception as e:                          # noqa: BLE001
                    errors.append(str(e))
            if not copied:
                raise ApiError("收藏失败：%s" % ("；".join(errors) or "未知原因"), 400)
            self.undo.push({
                "kind": "copy_batch",
                "category": library.FAVORITES_DIR,
                "hotkey": "",
                "items": [{"src_rel": c["src_rel"], "dest_rel": c["dest_rel"],
                           "size": c.get("size"), "mtime_ns": c.get("mtime_ns")}
                          for c in copied],
            })
            return {"copied": copied, "errors": errors, "folder": library.FAVORITES_DIR}

    def favorites(self, offset=0, limit=None, media="all") -> dict:
        with self.lock:
            self.require_root()
            limit = limit or self.config.page_size
            kind = library.normalize_media_filter(media)
            all_items = library.category_photos(self.photos, library.FAVORITES_DIR)
            items = library.filter_media(all_items, kind)
            page = library.favorites_page(items, offset, limit)
            page["media"] = kind
            page["all_total"] = len(all_items)
            return page

    def rename_photo(self, token, name) -> dict:
        """右键重命名照片：只改文件名，不移动、不覆盖、不改扩展名。"""
        with self.lock:
            root = self.require_root()
            src = library.decode_photo_id(token, root)
            rel = library.rel_posix(src, root)
            self._guard_not_trash(rel)
            result = library.rename_photo(root, rel, name, self.config.trash_dir_name)
            self.undo.remap_photo(rel, result["rel"])
            self._move_in_cache(rel, result["rel"])
            photo = next((p.to_dict() for p in self.photos if p.rel == result["rel"]), None)
            return {"renamed": result, "photo": photo}

    def trash_photos(self, tokens) -> dict:
        if not isinstance(tokens, list) or not tokens:
            raise ApiError("没有指定要移入回收站的图片")
        if len(tokens) > 200:
            raise ApiError("一次最多处理 200 张")
        with self.lock:
            root = self.require_root()
            trash = self.trash()
            items, errors = [], []
            for token in tokens:
                try:
                    src = library.decode_photo_id(token, root)
                    rel = library.rel_posix(src, root)
                    self._guard_not_trash(rel)
                    item = trash.add(src)
                    self._remove_from_cache(rel)
                    items.append(item)
                except Exception as e:                          # noqa: BLE001
                    errors.append(str(e))
            if not items:
                raise ApiError("移入回收站失败：%s" % ("；".join(errors) or "未知原因"), 400)
            self.undo.push({"kind": "trash", "items": [
                {"id": it["id"], "original_rel": it["original_rel"]} for it in items]})
            return {"trashed": items, "errors": errors}

    def _trash_stale_ids(self, entry) -> list:
        """`trash` 撤回记录里已经不在回收站索引中的条目 id。

        用户在回收站里手动点「还原」/「清空」/「清理到期」之后，栈里那条删除记录
        就再也还原不了；这种失效项必须能被识别出来跳过，不能永远压在栈顶。
        回收站索引本身损坏时照旧抛 TrashError，由上层明确报错，绝不当作“失效”吞掉。
        """
        trash = self.trash()
        out = []
        for it in entry.get("items") or []:
            item_id = str(it.get("id"))
            if trash.find(item_id) is None:
                out.append(item_id)
        return out

    def _undo_rel_exists(self, root, rel) -> bool:
        """内部撤回用的相对路径在磁盘上是否还存在（不跟随链接）。"""
        text = str(rel or "").strip()
        if not text:
            return False
        try:
            path = library.undo_rel_path(root, text)
        except library.PhotoSorterError:
            return True          # 非法路径不是「被外部移走」，交给实际处理明确报错
        except OSError:
            return True
        try:
            return os.path.lexists(str(path))
        except OSError:
            return True

    def _entry_paths_stale(self, root, entry) -> bool:
        """栈顶记录引用的文件/目录是否已全部在外部消失（已失效可自动跳过）。"""
        kind = entry.get("kind")
        if kind == "move":
            return not self._undo_rel_exists(root, entry.get("dest_rel"))
        if kind in ("move_batch", "copy_batch"):
            items = entry.get("items") or []
            return not items or all(
                not self._undo_rel_exists(root, it.get("dest_rel")) for it in items)
        if kind == "dir_move":
            return not self._undo_rel_exists(root, entry.get("new_rel"))
        if kind == "dir_copy":
            return not self._undo_rel_exists(root, entry.get("dest_rel"))
        if kind == "dir_move_batch":
            items = entry.get("items") or []
            return not items or all(
                not self._undo_rel_exists(root, it.get("new_rel")) for it in items)
        if kind == "dir_copy_batch":
            items = entry.get("items") or []
            return not items or all(
                not self._undo_rel_exists(root, it.get("dest_rel")) for it in items)
        if kind == "rename":
            new_rel = entry.get("new_rel") or entry.get("dest_rel") or entry.get("rel")
            return not self._undo_rel_exists(root, new_rel)
        return False

    @staticmethod
    def _undo_skip_prefix(skipped_trash: int, skipped_stale: int) -> str:
        bits = []
        if skipped_trash:
            bits.append("已跳过 %d 条已手动还原的删除记录" % skipped_trash)
        if skipped_stale:
            bits.append("已跳过 %d 条已失效的撤回记录" % skipped_stale)
        return ("；".join(bits) + "；") if bits else ""

    def undo_last(self) -> dict:
        with self.lock:
            root = self.require_root()
            # 先把栈顶「已在外部失效」的记录清掉（可能连续多条），与 trash 失效跳过语义一致：
            # 否则过期记录会永远占着栈顶，每次 Backspace 都撞 409，后面全部撤不回来。
            skipped_trash = 0
            skipped_stale = 0
            while True:
                top = self.undo.peek()
                if top is None:
                    break
                kind = top.get("kind")
                if kind == "trash":
                    items = top.get("items") or []
                    if len(self._trash_stale_ids(top)) >= len(items):
                        self.undo.pop()
                        skipped_trash += 1
                        continue
                    break
                if self._entry_paths_stale(root, top):
                    self.undo.pop()
                    skipped_stale += 1
                    continue
                break
            # 先看栈顶、真正还原成功后才 pop：失败不能把用户最后一步撤回吞掉。
            entry = self.undo.peek()
            if entry is None:
                if skipped_trash and not skipped_stale:
                    raise ApiError("撤回栈里的删除记录都已在回收站手动还原（已自动清理 %d 条）；"
                                   "没有其它可撤回的操作" % skipped_trash, 409)
                if skipped_stale and not skipped_trash:
                    raise ApiError("撤回栈里的记录都已失效（目标已被外部移走或删除，"
                                   "已自动清理 %d 条）；没有其它可撤回的操作" % skipped_stale, 409)
                if skipped_trash and skipped_stale:
                    raise ApiError("撤回栈里的记录都已失效（已跳过 %d 条手动还原的删除记录、"
                                   "%d 条失效记录）；没有其它可撤回的操作"
                                   % (skipped_trash, skipped_stale), 409)
                raise ApiError("没有可撤回的操作（撤回栈是空的）", 409)
            kind = entry.get("kind")
            prefix = self._undo_skip_prefix(skipped_trash, skipped_stale)
            if kind in ("move", "rename"):
                src_rel = entry.get("src_rel") or entry.get("old_rel")
                dest_rel = entry.get("dest_rel") or entry.get("new_rel")
                if kind == "rename" and (not src_rel or not dest_rel):
                    raise ApiError("未知的撤回类型：rename", 500)
                result = library.restore_path(root, dest_rel, src_rel,
                                              self.config.trash_dir_name)
                self._move_in_cache(dest_rel, result["restored_rel"])
                self.undo.pop()
                label = entry.get("category")
                return {"undone": kind, "category": label, "result": result,
                        "detail": prefix + ("已从「%s」移回：%s" % (label, result["restored_rel"])
                                            if kind == "move" else "已撤回重命名：%s"
                                            % result["restored_rel"])}
            if kind == "move_batch":
                items = list(entry.get("items") or [])
                restored, errors, failed, stale = [], [], [], 0
                for item in reversed(items):
                    dest_rel = str(item.get("dest_rel") or "")
                    src_rel = str(item.get("src_rel") or "")
                    if not self._undo_rel_exists(root, dest_rel):
                        stale += 1          # 外部已移走/删除：按已失效跳过
                        continue
                    try:
                        result = library.restore_path(root, dest_rel, src_rel,
                                                      self.config.trash_dir_name)
                        self._move_in_cache(dest_rel, result["restored_rel"])
                        restored.append(result)
                    except Exception as e:                      # noqa: BLE001
                        errors.append("%s：%s" % (dest_rel or "（空路径）", e))
                        failed.append(item)
                failed.reverse()
                if not restored:
                    if failed:
                        self.undo.update_top(items=failed)
                        raise ApiError("撤回失败：%s" % "；".join(errors), 409)
                    self.undo.pop()
                    raise ApiError("撤回失败：这批记录都已失效（目标已被外部移走或删除），"
                                   "已自动清理", 409)
                if failed:
                    # 部分成功：移除已撤回项，把未成功子项保留在栈顶
                    self.undo.update_top(items=failed)
                else:
                    self.undo.pop()
                detail = prefix + "已把 %d 张照片从「%s」移回原位置" % (
                    len(restored), entry.get("category"))
                if stale:
                    detail += "（其中 %d 张已不在原处，已跳过）" % stale
                if failed:
                    detail += "；还有 %d 张未撤回（已保留在撤回栈）：%s" % (
                        len(failed), "；".join(errors))
                result = {"undone": "move_batch", "category": entry.get("category"),
                          "restored": restored, "errors": errors, "detail": detail}
                if stale:
                    result["skipped"] = stale
                return result
            if kind == "copy_batch":
                items = list(entry.get("items") or [])
                removed, errors, failed, stale = [], [], [], 0
                focus = ""
                for item in items:
                    if item.get("src_rel"):
                        focus = str(item["src_rel"])
                        break
                for item in reversed(items):
                    dest_rel = str(item.get("dest_rel") or "")
                    src_rel = str(item.get("src_rel") or "")
                    if not dest_rel or dest_rel.casefold() == src_rel.casefold():
                        # 安全闸：宁可撤回失败，也绝不把原文件删掉
                        errors.append("拒绝删除原文件：%s" % (dest_rel or "（空路径）"))
                        failed.append(item)
                        continue
                    if not self._undo_rel_exists(root, dest_rel):
                        stale += 1          # 副本已不在磁盘上：跳过失效项
                        continue
                    try:
                        path = library.undo_rel_path(root, dest_rel)
                        status, reason = library.verify_copy_identity(
                            path, item.get("size"), item.get("mtime_ns"))
                        if status == "missing":
                            stale += 1
                            continue
                        if status != "ok":
                            raise library.PhotoSorterError(reason)
                        library.unlink_file(path)
                        self._remove_from_cache(dest_rel)
                        removed.append(dest_rel)
                    except Exception as e:                      # noqa: BLE001
                        errors.append("%s：%s" % (dest_rel, e))
                        failed.append(item)
                failed.reverse()
                if not removed:
                    if failed:
                        self.undo.update_top(items=failed)
                        msg = "；".join(errors)
                        if stale:
                            msg += "（另有 %d 个副本已不存在，已跳过）" % stale
                        raise ApiError("撤回复制失败：%s" % msg, 409)
                    self.undo.pop()
                    raise ApiError("撤回复制失败：副本都已不存在或已失效，已自动清理这条撤回记录",
                                   409)
                if failed:
                    # 部分成功：已删的移除，未成功子项保留在栈顶
                    self.undo.update_top(items=failed)
                else:
                    self.undo.pop()
                detail = prefix + "已删除刚复制的 %d 个副本（原照片未动）" % len(removed)
                if stale:
                    detail += "（其中 %d 个副本已不存在，已跳过）" % stale
                if failed:
                    detail += "；还有 %d 个未撤回（已保留在撤回栈）：%s" % (
                        len(failed), "；".join(errors))
                result = {"undone": "copy_batch", "category": entry.get("category"),
                          "removed": removed, "errors": errors, "focus_rel": focus,
                          "detail": detail}
                if stale:
                    result["skipped"] = stale
                return result
            if kind == "trash":
                restored, errors, stale_ids, failed = [], [], [], []
                trash = self.trash()
                for it in entry.get("items", []):
                    item_id = str(it.get("id"))
                    if trash.find(item_id) is None:
                        stale_ids.append(item_id)   # 手动还原/清理过：跳过失效项
                        continue
                    try:
                        res = trash.restore(item_id)
                        self._add_to_cache(res["restored_rel"])
                        restored.append(res)
                    except Exception as e:                      # noqa: BLE001
                        errors.append(str(e))
                        failed.append({"id": item_id,
                                       "original_rel": it.get("original_rel")})
                if not restored:
                    if failed:
                        self.undo.update_top(items=failed)      # 摘掉失效项，真实失败保留
                        raise ApiError("撤回失败：%s" % "；".join(errors), 409)
                    self.undo.pop()
                    raise ApiError("撤回失败：回收站里没有这些记录（已自动清理）", 409)
                if failed:
                    # 部分成功：还原成功的项移除，未成功子项保留在栈顶
                    self.undo.update_top(items=failed)
                else:
                    self.undo.pop()
                detail = prefix + "已从回收站还原 %d 张" % len(restored)
                if stale_ids:
                    detail += "（其中 %d 张已被手动还原，已跳过）" % len(stale_ids)
                if failed:
                    detail += "；还有 %d 张未还原（已保留在撤回栈）：%s" % (
                        len(failed), "；".join(errors))
                return {"undone": "trash", "restored": restored, "errors": errors,
                        "skipped": len(stale_ids), "detail": detail}
            if kind in ("dir_copy", "dir_copy_batch"):
                single = kind == "dir_copy"
                raw_items = ([{"source_rel": entry.get("source_rel"),
                               "dest_rel": entry.get("dest_rel"),
                               "manifest": entry.get("manifest"),
                               "dirs_manifest": entry.get("dirs_manifest")}]
                             if single else list(entry.get("items") or []))
                removed, errors, notes, failed = [], [], [], []
                gone = 0
                handled_with_leftovers = 0
                removed_files_total = 0
                for item in reversed(raw_items):
                    dest_rel = str(item.get("dest_rel") or "")
                    source_rel = str(item.get("source_rel") or "")
                    if not dest_rel or len([p for p in dest_rel.split("/") if p]) < 2:
                        errors.append("%s：目录副本路径非法" % (dest_rel or "（空路径）"))
                        failed.append(item)
                        continue
                    if source_rel and dest_rel.casefold() == source_rel.casefold():
                        # 安全闸：宁可撤回失败，也绝不删除原图库
                        errors.append("拒绝删除原图库：%s" % dest_rel)
                        failed.append(item)
                        continue
                    if not self._undo_rel_exists(root, dest_rel):
                        gone += 1
                        continue
                    try:
                        res = library.undo_copy_directory(
                            root, dest_rel, item.get("manifest"),
                            self.config.trash_dir_name,
                            dirs_manifest=item.get("dirs_manifest"))
                    except Exception as e:                      # noqa: BLE001
                        errors.append("%s：%s" % (dest_rel, e))
                        failed.append(item)
                        continue
                    removed_files_total += int(res.get("files_removed") or 0)
                    skipped = res.get("skipped") or []
                    if skipped:
                        for s in skipped:
                            reason = str(s.get("reason") or "")
                            if reason:
                                errors.append("%s：%s" % (dest_rel, reason))
                        # 被修改/替换的副本拒删：未成功子项保留在栈顶
                        skipped_rels = {str(s.get("rel") or "").casefold() for s in skipped}
                        kept_manifest = [
                            m for m in (item.get("manifest") or [])
                            if str(m.get("rel") or "").replace("\\", "/").casefold()
                            in skipped_rels
                        ]
                        kept_item = dict(item)
                        kept_item["manifest"] = kept_manifest or item.get("manifest")
                        failed.append(kept_item)
                        left = [f for f in (res.get("leftover_files") or [])
                                if f.casefold() not in skipped_rels]
                        if left:
                            notes.append("目录副本「%s」里有新增文件，已完整保留"
                                         "（不在复制清单中，绝不误删）：%s"
                                         % (dest_rel, "、".join(left[:5])))
                        continue
                    if res.get("dest_removed"):
                        removed.append(dest_rel)
                    else:
                        handled_with_leftovers += 1
                        left = res.get("leftover_files") or []
                        if left:
                            notes.append("目录副本「%s」里有新增文件，已完整保留"
                                         "（不在复制清单中，绝不误删）：%s"
                                         % (dest_rel, "、".join(left[:5])))
                        else:
                            notes.append("目录副本「%s」里还有新增内容，已完整保留" % dest_rel)
                failed.reverse()
                if not removed and not handled_with_leftovers and not removed_files_total:
                    if failed:
                        if single:
                            self.undo.update_top(manifest=failed[0].get("manifest"))
                        else:
                            self.undo.update_top(items=failed)
                        msg = "；".join(list(errors) + list(notes))
                        if gone:
                            msg += "（另有 %d 个目录副本已不存在，已跳过）" % gone
                        raise ApiError("撤回图库复制失败：%s" % msg, 409)
                    self.undo.pop()
                    raise ApiError("撤回图库复制失败：副本目录都已不存在或已失效，"
                                   "已自动清理这条撤回记录", 409)
                if failed:
                    if single:
                        self.undo.update_top(manifest=failed[0].get("manifest"))
                    else:
                        self.undo.update_top(items=failed)
                else:
                    self.undo.pop()
                self._rescan()
                bits = []
                if removed:
                    bits.append("已删除刚复制的 %d 个图库目录（%d 个副本文件）"
                                % (len(removed), removed_files_total))
                elif removed_files_total:
                    bits.append("已删除刚复制的 %d 个副本文件" % removed_files_total)
                if gone:
                    bits.append("%d 个目录副本已不存在，已跳过" % gone)
                bits.extend(notes)
                if failed:
                    bits.append("还有 %d 个未撤回（已保留在撤回栈）：%s"
                                % (len(failed), "；".join(errors)))
                result = {"undone": kind, "removed": removed, "errors": errors,
                          "detail": prefix + "；".join(bits),
                          "files_removed": removed_files_total}
                if notes:
                    result["preserved"] = notes
                if gone:
                    result["skipped"] = gone
                if single and removed:
                    result["dest_rel"] = removed[0]
                return result
            if kind in ("dir_move", "dir_move_batch"):
                # 目录移动撤回：`old_rel` = 原位，`new_rel` = 现在的落点（移动后已被
                # 改名/移动过的，由 rename_category / rename_subalbum / dir_classify
                # 处的 `self.undo.remap_prefix(旧前缀, 新前缀)` 同步过）。
                # 所以整批移动后又把目标目录改名，这里拿到的仍是改名后的真实路径，
                # 撤回答按它把目录挪回原位；原位若已被占（例如又建了同名目录），
                # `library.restore_directory` 会自动加序号，绝不覆盖、绝不报错丢数据。
                single = kind == "dir_move"
                raw_items = ([{"old_rel": entry.get("old_rel"), "new_rel": entry.get("new_rel")}]
                             if single else list(entry.get("items") or []))
                restored, errors, failed, gone = [], [], [], 0
                for item in reversed(raw_items):
                    old_rel = str(item.get("old_rel") or "")
                    new_rel = str(item.get("new_rel") or "")
                    if not old_rel or not new_rel:
                        errors.append("撤回失败：目录移动路径为空")
                        failed.append(item)
                        continue
                    if not self._undo_rel_exists(root, new_rel):
                        gone += 1
                        continue
                    try:
                        result = library.restore_directory(root, new_rel, old_rel,
                                                           self.config.trash_dir_name)
                        restored_rel = result["restored_rel"]
                        cats, changed = library.remap_slot_prefix(
                            self.categories, new_rel, restored_rel,
                            self.config.trash_dir_name)
                        if changed:
                            self._persist_categories(cats)
                        self.undo.remap_prefix(new_rel, restored_rel)
                        try:
                            self.trash().remap_original_prefix(new_rel, restored_rel)
                        except (library.TrashError, OSError) as e:
                            self.warn("图库移动撤回后回收站索引同步失败：%s" % e)
                        restored.append({"from_rel": new_rel, "restored_rel": restored_rel})
                    except Exception as e:                      # noqa: BLE001
                        errors.append("%s：%s" % (new_rel, e))
                        failed.append(item)
                failed.reverse()
                if not restored:
                    if failed:
                        if not single:
                            self.undo.update_top(items=failed)
                        raise ApiError("撤回图库移动失败：%s" % "；".join(errors), 409)
                    self.undo.pop()
                    raise ApiError("撤回图库移动失败：目录副本都已不存在或已失效，"
                                   "已自动清理这条撤回记录", 409)
                if failed:
                    if not single:
                        self.undo.update_top(items=failed)
                else:
                    self.undo.pop()
                self._rescan()
                detail = prefix + "已把 %d 个图库目录移回原位" % len(restored)
                if gone:
                    detail += "（%d 个目录已不在原处，已跳过）" % gone
                if failed:
                    detail += "；还有 %d 个未撤回（已保留在撤回栈）：%s" % (
                        len(failed), "；".join(errors))
                result = {"undone": kind, "restored": restored, "errors": errors,
                          "detail": detail}
                if single and restored:
                    result["restored_rel"] = restored[0]["restored_rel"]
                return result
            raise ApiError("未知的撤回类型：%s" % kind, 500)

    # ------------------------------------------------------------ 回收站
    def trash_items(self, offset=0, limit=500) -> dict:
        with self.lock:
            trash = self.trash()
            try:
                trash.reconcile()
            except library.TrashError as e:
                self.warn("回收站对账失败：%s" % e)
            items = trash.list_items()
            total = len(items)
            try:
                offset = max(0, int(offset or 0))
            except (TypeError, ValueError):
                offset = 0
            try:
                limit = max(1, min(int(limit or 500), 2000))
            except (TypeError, ValueError):
                limit = 500
            return {
                "total": total,
                "offset": offset,
                "limit": limit,
                "has_more": offset + len(items[offset:offset + limit]) < total,
                "retention_days": trash.retention_days,
                "dir": str(trash.path),
                "expired": sum(1 for it in items if it.get("expired")),
                "items": items[offset:offset + limit],
            }

    def restore_items(self, ids) -> dict:
        if not isinstance(ids, list) or not ids:
            raise ApiError("没有指定要还原的条目")
        with self.lock:
            trash = self.trash()
            restored, errors, restored_ids = [], [], []
            for item_id in ids:
                item_id = str(item_id)
                try:
                    res = trash.restore(item_id)
                    self._add_to_cache(res["restored_rel"])
                    restored.append(res)
                    restored_ids.append(item_id)
                except Exception as e:                          # noqa: BLE001
                    errors.append(str(e))
            if not restored:
                raise ApiError("还原失败：%s" % ("；".join(errors) or "未知原因"), 409)
            # 手动还原 = 已经撤回了那次删除：把撤回栈里对应的 trash 记录同步清掉。
            # 不清的话，之后每次按 Backspace 都会去还原一条已不存在的记录，卡死在 409。
            cleaned = self.undo.drop_trash_ids(restored_ids)
            return {"restored": restored, "errors": errors, "undo_cleaned": cleaned}

    def empty_trash(self, confirm) -> dict:
        if confirm is not True:
            raise ApiError("清空回收站需要二次确认（confirm=true）", 409)
        with self.lock:
            trash = self.trash()
            # 先记下被清空的条目 id：Trash.empty() 只回删除条数，撤回栈要按 id 清。
            ids = [str(it.get("id")) for it in trash.items()]
            result = trash.empty()
            if result.get("errors"):
                self.warn("清空回收站时部分文件删不掉：%s" % "；".join(result["errors"][:3]))
            self.undo.drop_trash_ids(ids)
            return result

    def cleanup_trash(self, confirm=False) -> dict:
        if confirm is not True:
            raise ApiError("清理到期照片需要二次确认（confirm=true）", 409)
        with self.lock:
            return self._purge_expired()

    # ------------------------------------------------------------ 设置 / 类目
    def _persist_categories(self, cats) -> list[dict]:
        """把类目列表写进当前图库配置（没有图库时写全局），返回规整后的列表。"""
        if self.root is not None:
            self.categories = self.config.set_categories(self.root, cats)
            self.config.set_last_library(self.root)
        else:
            self.categories = cats
            self.config.data["categories"] = cats
            self.config.save()
        return self.categories

    def add_category(self, name, hotkey=None) -> dict:
        """添加分类（数量不限）；文件夹名=分类名，目录安全创建/认领。"""
        with self.lock:
            cats, cat = library.add_category(self.categories, name,
                                             self.config.trash_dir_name, hotkey=hotkey)
            if self.root is not None:
                library.ensure_target_dir(self.root, cat["folder"], self.config.trash_dir_name)
            self._persist_categories(cats)
            return {"category": cat, "categories": self.categories}

    def rename_category(self, key, name) -> dict:
        """右键重命名分类：同步改分类名与（自动跟随的）文件夹名，防重名合并。"""
        with self.lock:
            root = self.require_root()
            cats, detail = library.rename_category(
                self.categories, key, name, root=root,
                trash_dir_name=self.config.trash_dir_name)
            try:
                self._persist_categories(cats)
            except Exception:
                # 配置落盘失败：把刚刚改名的目录改回去，保持「磁盘 = 配置」
                if detail.get("folder_changed"):
                    try:
                        src = root / detail["folder"]
                        dest = root / detail["old_folder"]
                        if src.exists() and not dest.exists():
                            src.rename(dest)
                    except OSError:
                        pass
                raise
            if detail.get("folder_changed"):
                self.undo.remap_prefix(detail["old_folder"], detail["folder"])
                try:
                    self.trash().remap_original_prefix(detail["old_folder"], detail["folder"])
                except (library.TrashError, OSError) as e:
                    # 索引损坏/写盘失败时改名仍要继续（不能因为回收站坏了就锁死分类），
                    # 但必须把「还原会回旧目录」的风险明确告诉界面。
                    self.warn("分类改名后回收站索引同步失败：%s" % e)
                self._rescan()          # 缓存里的相对路径前缀全部刷新
            return {"changed": detail,
                    "category": library.find_category(self.categories, key),
                    "categories": self.categories}

    def delete_category(self, key, mode=None) -> dict:
        """安全删除分类：空目录直接移除；非空必须选「移回未分类」或「移入回收站」。

        安全红线：分类里的照片只能移动（回未分类 / 进内置回收站），绝不静默物理删除。
        子图库快捷槽走这里时只删槽位，绝不删目录（目录删除走 /api/subalbum/delete）。
        """
        with self.lock:
            cat = library.find_category(self.categories, key)
            if cat is None or not str(cat.get("name") or "").strip():
                raise ApiError("分类 %s 不存在" % (str(key).strip() or "?"), 404)
            mode = str(mode or "").strip() or None
            if mode not in (None, "unclassified", "trash"):
                raise ApiError("删除分类的处理方式只能选「移回未分类」(unclassified) 或「移入回收站」(trash)")
            root = self.root
            detail = {
                "category": dict(cat),
                "mode": mode,
                "moved": [],
                "trashed": [],
                "removed_dirs": [],
                "slots_dropped": [],
                "slot_only": False,
            }
            if not library.is_top_folder(cat["folder"]):
                # 子图库快捷槽：只解除快捷键绑定，目录与照片原样保留。
                detail["slot_only"] = True
                cats, removed = library.remove_category(self.categories, cat.get("id") or key,
                                                        self.config.trash_dir_name)
                detail["category"] = removed
                self._persist_categories(cats)
                return {"deleted": detail, "moved_count": 0, "trashed_count": 0,
                        "categories": self.categories}

            if root is not None:
                usage = library.category_usage(root, cat, self.config.trash_dir_name)
                if usage["exists"] and not usage["is_dir"]:
                    raise ApiError("图库下「%s」是一个文件，不是分类文件夹，不能当分类删除"
                                   % cat["folder"], 409)
                if usage["blocked"]:
                    raise ApiError("分类目录里有符号链接或特殊条目，程序不自动处理，"
                                   "请先手动清理：%s" % cat["folder"], 409)
                if not usage["empty"]:
                    if mode is None:
                        raise ApiError(
                            "分类「%s」里还有 %s。请选择把照片移回「未分类」，"
                            "或移入内置回收站（照片/视频随时能还原，绝不直接物理删除）。"
                            % (cat["name"], _usage_summary(usage)),
                            409,
                            extra={"count": usage["photos"], "files": usage["files"],
                                   "dirs": usage["dirs"], "hotkey": cat["hotkey"],
                                   "name": cat["name"], "folder": cat["folder"]})
                    if mode == "unclassified":
                        result = library.move_category_files_to_root(
                            root, cat, self.config.trash_dir_name,
                            dest_rel=library.UNCLASSIFIED_DIR)
                        detail["moved"] = result["moved"]
                        if result["errors"]:
                            raise ApiError("有 %d 个文件没能移回「未分类」，分类未删除：%s"
                                           % (len(result["errors"]),
                                              "；".join(result["errors"][:3])), 409)
                        if result["blocked"]:
                            raise ApiError("分类目录里还有程序不处理的条目（符号链接等），"
                                           "分类未删除：%s" % "；".join(result["blocked"][:3]), 409)
                        detail["removed_dirs"] = result["removed_dirs"]
                    else:
                        listing = library.list_category_files(root, cat, self.config.trash_dir_name)
                        if listing["blocked"]:
                            raise ApiError("分类目录里还有程序不处理的条目（符号链接等），"
                                           "分类未删除：%s" % "；".join(listing["blocked"][:3]), 409)
                        non_media = library.non_media_files(listing["files"])
                        if non_media:
                            shown = "、".join(p.name for p in non_media[:5])
                            more = (" 等 %d 个" % len(non_media)) if len(non_media) > 5 else ""
                            raise ApiError(
                                "分类「%s」里有 %d 个非照片/视频文件（%s%s），移入回收站后无法还原；"
                                "请先手动移出这些文件，或改用「移回未分类」。"
                                % (cat["name"], len(non_media), shown, more),
                                409,
                                extra={"non_media": [p.name for p in non_media[:20]],
                                       "non_media_count": len(non_media)})
                        trash = self.trash()
                        errors = []
                        for src in listing["files"]:
                            try:
                                detail["trashed"].append(trash.add(src))
                            except Exception as e:                  # noqa: BLE001
                                errors.append("%s：%s" % (src.name, e))
                        if errors:
                            raise ApiError("有 %d 个文件没能移进回收站，分类未删除：%s"
                                           % (len(errors), "；".join(errors[:3])), 409)
                        detail["removed_dirs"] = library.remove_empty_dirs(listing["dir"])
                else:
                    target = library.category_dir(root, cat, self.config.trash_dir_name)
                    detail["removed_dirs"] = library.remove_empty_dirs(target)
                leftover = library.category_dir(root, cat, self.config.trash_dir_name)
                if leftover.exists():
                    raise ApiError("分类目录里仍有程序不能自动处理的条目，分类未删除：%s"
                                   % leftover, 409)

            # 分类删掉后，指向它或它下面子图库的快捷槽全部失效 → 一起移除
            cats, dropped = library.drop_slots_under(self.categories, cat["folder"],
                                                     self.config.trash_dir_name)
            detail["slots_dropped"] = [c["hotkey"] + ":" + c["folder"] for c in dropped]
            if not any(str(c.get("id")) == str(cat.get("id")) for c in dropped):
                cats, removed = library.remove_category(cats, cat.get("id") or key,
                                                        self.config.trash_dir_name)
                detail["category"] = removed
            try:
                self._persist_categories(cats)
            except Exception:
                # 配置写不进去：尽量把文件搬回分类目录，保持「磁盘 = 配置」
                if root is not None:
                    self._revert_category_delete(root, detail)
                self.warn("删除分类时保存配置失败，已尝试把文件挪回原目录")
                raise

            # 撤回栈 / 回收站索引同步：分类目录已不存在，旧路径不能再把它复活
            if detail["moved"]:
                self.undo.remap_paths({m["from_rel"]: m["to_rel"] for m in detail["moved"]})
            self.undo.purge_prefix(cat["folder"])
            if root is not None:
                try:
                    self.trash().remap_original_prefix(cat["folder"], "")
                except (library.TrashError, OSError) as e:
                    self.warn("分类删除后回收站索引同步失败：%s" % e)
                self._rescan()
            return {
                "deleted": detail,
                "moved_count": len(detail["moved"]),
                "trashed_count": len(detail["trashed"]),
                "categories": self.categories,
            }

    def _revert_category_delete(self, root, detail) -> None:
        """配置保存失败时尽力把已移动的文件挪回分类目录（不掩盖原始异常）。"""
        root_p = Path(root)
        for move in reversed(detail.get("moved") or []):
            try:
                src = root_p / str(move.get("to_rel") or "")
                dest = root_p / str(move.get("from_rel") or "")
                if not move.get("from_rel"):
                    continue
                dest.parent.mkdir(parents=True, exist_ok=True)
                if src.exists() and not dest.exists():
                    src.rename(dest)
            except OSError:
                pass
        if detail.get("trashed"):
            try:
                trash = self.trash()
                for item in detail["trashed"]:
                    trash.restore(item["id"])
            except Exception as e:                                  # noqa: BLE001
                self.warn("删除分类失败后从回收站挪回文件也失败：%s" % e)

    def import_last_categories(self) -> list[dict]:
        """显式把上一次保存的分类配置导入当前图库（不覆盖已有分类）。"""
        with self.lock:
            root = self.require_root()
            if self.categories:
                raise ApiError("当前图库已经有分类，不能再用「导入上次分类配置」覆盖", 409)
            last = self.config.last_categories()
            if not last:
                raise ApiError("没有可导入的上一次分类配置", 409)
            cats = self.config.import_last_categories(root)
            self.categories = cats
            self.config.set_last_library(root)
            self.log("导入上次分类配置：%d 个分类" % len(cats))
            return cats

    def save_categories(self, raw) -> list[dict]:
        cats = library.normalize_categories(raw, self.config.trash_dir_name)
        tops = {str(c.get("folder") or "").casefold()
                for c in cats if library.is_top_folder(c.get("folder"))}
        for c in cats:
            folder = str(c.get("folder") or "")
            if not library.is_top_folder(folder) \
                    and library.top_folder_of(folder).casefold() not in tops:
                raise ApiError("子图库目标必须先有顶级分类：%s" % folder, 400)
        with self.lock:
            return self._persist_categories(cats)

    def remove_slot(self, key) -> dict:
        """只删除一个快捷槽（不动目录/照片）；子图库槽位删除走这里。"""
        with self.lock:
            cats, removed = library.remove_category(self.categories, key,
                                                    self.config.trash_dir_name)
            self._persist_categories(cats)
            return {"removed": removed, "categories": self.categories}

    # ------------------------------------------------------------ 子图库
    def _require_category_path(self, rel, *, require_sub=False) -> str:
        """目标必须落在某个已启用分类下面；子图库操作还要求层级 >= 2。"""
        text = library.validate_target_path(rel, self.config.trash_dir_name)
        if require_sub and library.is_top_folder(text):
            raise ApiError("这个操作只能用于分类里的子图库：%s" % text, 409)
        top = library.top_folder_of(text).casefold()
        tops = {str(c.get("folder") or "").casefold() for c in self.categories
                if library.is_top_folder(c.get("folder")) and c.get("enabled")}
        if top not in tops:
            raise ApiError("只能在分类图库里操作子图库：%s" % text, 409)
        return text

    def add_subalbum(self, parent, name) -> dict:
        with self.lock:
            root = self.require_root()
            parent_rel = self._require_category_path(parent)
            result = library.add_subalbum(root, parent_rel, name,
                                          self.config.trash_dir_name)
            return result

    def rename_subalbum(self, rel, name) -> dict:
        with self.lock:
            root = self.require_root()
            rel = self._require_category_path(rel, require_sub=True)
            result = library.rename_subalbum(root, rel, name, self.config.trash_dir_name)
            cats, changed = library.remap_slot_prefix(
                self.categories, result["old_rel"], result["rel"], self.config.trash_dir_name)
            if changed:
                self._persist_categories(cats)
            self.undo.remap_prefix(result["old_rel"], result["rel"])
            try:
                self.trash().remap_original_prefix(result["old_rel"], result["rel"])
            except (library.TrashError, OSError) as e:
                self.warn("子图库改名后回收站索引同步失败：%s" % e)
            self._rescan()
            return {"changed": result, "slots_remapped": changed,
                    "categories": self.categories}

    def delete_subalbum(self, rel, mode=None) -> dict:
        """安全删除子图库：空目录直接移除；非空必须移回未分类或进回收站。"""
        with self.lock:
            root = self.require_root()
            rel = self._require_category_path(rel, require_sub=True)
            mode = str(mode or "").strip() or None
            if mode not in (None, "unclassified", "trash"):
                raise ApiError("删除子图库的处理方式只能选「移回未分类」(unclassified) 或「移入回收站」(trash)")
            cat = {"folder": rel, "name": library.target_name(rel)}
            detail = {"category": cat, "mode": mode, "moved": [], "trashed": [],
                      "removed_dirs": [], "slots_dropped": []}
            usage = library.category_usage(root, cat, self.config.trash_dir_name)
            if usage["exists"] and not usage["is_dir"]:
                raise ApiError("「%s」是一个文件，不是子图库" % rel, 409)
            if usage["blocked"]:
                raise ApiError("子图库里有符号链接或特殊条目，程序不自动处理，"
                               "请先手动清理：%s" % rel, 409)
            if not usage["empty"]:
                if mode is None:
                    raise ApiError(
                        "子图库「%s」里还有 %s。请选择把照片移回「未分类」，"
                        "或移入内置回收站（照片/视频随时能还原，绝不直接物理删除）。"
                        % (rel, _usage_summary(usage)),
                        409,
                        extra={"count": usage["photos"], "files": usage["files"],
                               "dirs": usage["dirs"], "folder": rel, "name": cat["name"]})
                if mode == "unclassified":
                    result = library.move_category_files_to_root(
                        root, cat, self.config.trash_dir_name,
                        dest_rel=library.UNCLASSIFIED_DIR)
                    detail["moved"] = result["moved"]
                    if result["errors"]:
                        raise ApiError("有 %d 个文件没能移回「未分类」，子图库未删除：%s"
                                       % (len(result["errors"]),
                                          "；".join(result["errors"][:3])), 409)
                    if result["blocked"]:
                        raise ApiError("子图库里还有程序不处理的条目（符号链接等），"
                                       "子图库未删除：%s" % "；".join(result["blocked"][:3]), 409)
                    detail["removed_dirs"] = result["removed_dirs"]
                else:
                    listing = library.list_category_files(root, cat, self.config.trash_dir_name)
                    if listing["blocked"]:
                        raise ApiError("子图库里还有程序不处理的条目（符号链接等），"
                                       "子图库未删除：%s" % "；".join(listing["blocked"][:3]), 409)
                    non_media = library.non_media_files(listing["files"])
                    if non_media:
                        shown = "、".join(p.name for p in non_media[:5])
                        more = (" 等 %d 个" % len(non_media)) if len(non_media) > 5 else ""
                        raise ApiError(
                            "子图库「%s」里有 %d 个非照片/视频文件（%s%s），移入回收站后无法还原；"
                            "请先手动移出这些文件，或改用「移回未分类」。"
                            % (cat["name"], len(non_media), shown, more),
                            409,
                            extra={"non_media": [p.name for p in non_media[:20]],
                                   "non_media_count": len(non_media)})
                    trash = self.trash()
                    errors = []
                    for src in listing["files"]:
                        try:
                            detail["trashed"].append(trash.add(src))
                        except Exception as e:                  # noqa: BLE001
                            errors.append("%s：%s" % (src.name, e))
                    if errors:
                        raise ApiError("有 %d 个文件没能移进回收站，子图库未删除：%s"
                                       % (len(errors), "；".join(errors[:3])), 409)
                    detail["removed_dirs"] = library.remove_empty_dirs(listing["dir"])
            else:
                target = library.category_dir(root, cat, self.config.trash_dir_name)
                detail["removed_dirs"] = library.remove_empty_dirs(target)
            leftover = library.category_dir(root, cat, self.config.trash_dir_name)
            if leftover.exists():
                raise ApiError("子图库目录里仍有程序不能自动处理的条目，未删除：%s" % leftover, 409)

            cats, dropped = library.drop_slots_under(self.categories, rel,
                                                     self.config.trash_dir_name)
            detail["slots_dropped"] = [c["hotkey"] + ":" + c["folder"] for c in dropped]
            self._persist_categories(cats)
            if detail["moved"]:
                self.undo.remap_paths({m["from_rel"]: m["to_rel"] for m in detail["moved"]})
            self.undo.purge_prefix(rel)
            try:
                self.trash().remap_original_prefix(rel, "")
            except (library.TrashError, OSError) as e:
                self.warn("子图库删除后回收站索引同步失败：%s" % e)
            self._rescan()
            return {"deleted": detail,
                    "moved_count": len(detail["moved"]),
                    "trashed_count": len(detail["trashed"]),
                    "categories": self.categories}

    def targets(self) -> dict:
        with self.lock:
            root = self.require_root()
            data = library.targets_tree(root, self.categories, self.photos,
                                        self.config.trash_dir_name)
            return data

    # ------------------------------------------------------------ 图库/子图库目录操作
    def _dir_path(self, rel) -> str:
        """校验源目录：必须是已存在的一级分类或子图库。"""
        path = self._require_category_path(rel)
        library.resolve_target_dir(self.require_root(), path, self.config.trash_dir_name,
                                   must_exist=True)
        return path

    def ensure_category_dir(self, rel) -> dict:
        """点分类卡片时目录还没建：只对配置里的分类/子图库安全补建缺失目录。

        点分类先进普通文件夹浏览视图，绝不因为目录不存在就跳去
        带快捷键的分拣页。这里只处理「配置里已有、磁盘上还没建（或被手动
        移走）」的目录：逐段校验符号链接/junction，绝不跟随、绝不越出图库根，
        也不认领配置之外的名字——`/api/dir/ensure` 只认配置里已有的分类/子图库
        完整路径，任意其它子路径（包括分类下随手编的新名字）一律拒绝，
        真要建子图库请走 `/api/subalbum/add`（它先把槽位写进配置再建目录）。
        """
        with self.lock:
            root = self.require_root()
            rel = self._require_category_path(rel)
            if library.category_by_folder(self.categories, rel) is None:
                raise ApiError("只能在配置里已有的分类/子图库上补建目录：%s"
                               "（新增子图库请用「添加子图库」）" % rel, 409)
            report = {}
            path = library.ensure_target_dir(root, rel, self.config.trash_dir_name,
                                             report=report)
            return {"rel": rel, "path": str(path),
                    "created": bool(report.get("created"))}

    def dir_classify(self, rels, target, mode="move") -> dict:
        if not isinstance(rels, list) or not rels:
            raise ApiError("没有指定要操作的图库/子图库")
        if len(rels) > 50:
            raise ApiError("一次最多处理 50 个图库/子图库")
        mode = str(mode or "move").strip() or "move"
        if mode not in ("move", "copy"):
            raise ApiError("图库处理方式只能是 move（移动）或 copy（复制）")
        with self.lock:
            root = self.require_root()
            target = self._require_category_path(target)
            results, errors, undo_items = [], [], []
            for raw in rels:
                try:
                    rel = self._dir_path(raw)
                    if mode == "move":
                        result = library.move_directory(root, rel, target,
                                                        self.config.trash_dir_name)
                        cats, changed = library.remap_slot_prefix(
                            self.categories, result["old_rel"], result["new_rel"],
                            self.config.trash_dir_name)
                        if changed:
                            try:
                                self._persist_categories(cats)
                            except Exception:
                                try:
                                    library.restore_directory(root, result["new_rel"], result["old_rel"],
                                                              self.config.trash_dir_name)
                                except Exception:                   # noqa: BLE001
                                    self.warn("图库移动后保存配置失败，且无法自动移回：%s" % rel)
                                raise
                        self.undo.remap_prefix(result["old_rel"], result["new_rel"])
                        try:
                            self.trash().remap_original_prefix(result["old_rel"], result["new_rel"])
                        except (library.TrashError, OSError) as e:
                            self.warn("图库移动后回收站索引同步失败：%s" % e)
                        undo_items.append({"old_rel": result["old_rel"],
                                           "new_rel": result["new_rel"]})
                        result["slots_remapped"] = changed
                    else:
                        result = library.copy_directory(root, rel, target_parent=target,
                                                        trash_dir_name=self.config.trash_dir_name)
                        undo_items.append({"source_rel": rel,
                                           "dest_rel": result["dest_rel"],
                                           "manifest": result.get("manifest", []),
                                           "dirs_manifest": result.get("dirs_manifest", [])})
                    results.append(result)
                except Exception as e:                          # noqa: BLE001
                    errors.append("%s：%s" % (raw, e))
            if not results:
                raise ApiError("图库操作失败：%s" % ("；".join(errors) or "未知原因"), 400)
            # 一批一条撤回记录：多选右键批量移动/复制时 Backspace 一次撤整批，
            # 不再是「按目录逐条入栈、要按 N 次才能撤完」。
            self.undo.push({"kind": "dir_move_batch" if mode == "move" else "dir_copy_batch",
                            "items": undo_items})
            self._rescan()
            return {"results": results, "errors": errors, "mode": mode,
                    "target": target, "categories": self.categories}

    def dir_favorite(self, rels) -> dict:
        if not isinstance(rels, list) or not rels:
            raise ApiError("没有指定要收藏的图库/子图库")
        if len(rels) > 50:
            raise ApiError("一次最多处理 50 个图库/子图库")
        with self.lock:
            root = self.require_root()
            copied, errors, undo_items = [], [], []
            for raw in rels:
                try:
                    rel = self._dir_path(raw)
                    result = library.copy_directory(root, rel, favorites=True,
                                                    trash_dir_name=self.config.trash_dir_name)
                    undo_items.append({"source_rel": rel, "dest_rel": result["dest_rel"],
                                       "manifest": result.get("manifest", []),
                                       "dirs_manifest": result.get("dirs_manifest", [])})
                    copied.append(result)
                except Exception as e:                          # noqa: BLE001
                    errors.append("%s：%s" % (raw, e))
            if not copied:
                raise ApiError("图库收藏失败：%s" % ("；".join(errors) or "未知原因"), 400)
            # 同 dir_classify：多选收藏整批只入栈一条，Backspace 一次撤整批副本。
            self.undo.push({"kind": "dir_copy_batch", "items": undo_items})
            self._rescan()
            return {"copied": copied, "errors": errors}

    def dir_rename(self, rel, name) -> dict:
        with self.lock:
            path = self._dir_path(rel)
            if library.is_top_folder(path):
                cat = library.category_by_folder(self.categories, path)
                if cat is None:
                    raise ApiError("找不到这个图库：%s" % path, 404)
                return self.rename_category(cat.get("id") or cat["hotkey"], name)
            return self.rename_subalbum(path, name)

    def dir_delete(self, rel, mode=None) -> dict:
        with self.lock:
            path = self._dir_path(rel)
            if library.is_top_folder(path):
                cat = library.category_by_folder(self.categories, path)
                if cat is None:
                    raise ApiError("找不到这个图库：%s" % path, 404)
                return self.delete_category(cat.get("id") or cat["hotkey"], mode)
            return self.delete_subalbum(path, mode)

    # ------------------------------------------------------------ 投喂图库
    def feed(self, paths_list, keep_structure=False) -> dict:
        if not isinstance(paths_list, list):
            raise ApiError("paths 必须是路径数组")
        if len(paths_list) > 500:
            raise ApiError("一次最多投喂 500 个路径")
        with self.lock:
            root = self.require_root()
            result = library.feed_paths(root, paths_list,
                                        keep_structure=bool(keep_structure),
                                        trash_dir_name=self.config.trash_dir_name)
            result["total"] = self._rescan()
            result["counts"] = self.counts()
            return result

    def feed_upload(self, temp_path, name, mtime=None, rel_dirs=(), refresh=True) -> dict:
        """浏览器拖拽/选择上传的单个文件：落到 `未分类`（可选保留子目录）。"""
        with self.lock:
            root = self.require_root()
            result = library.ingest_file(root, temp_path, library.UNCLASSIFIED_DIR,
                                         tuple(rel_dirs or ()),
                                         self.config.trash_dir_name, verify=True,
                                         mtime=mtime, dest_name=name)
            if refresh:
                result["total"] = self._rescan()
                result["counts"] = self.counts()
            return result


    def save_settings(self, payload: dict) -> dict:
        if not isinstance(payload, dict):
            raise ApiError("设置必须是对象")
        cleanup_requested = bool(payload.get("cleanup"))
        with self.lock:
            try:
                self.config.update_settings(
                    retention_days=payload.get("retention_days") if "retention_days" in payload else None,
                    page_size=payload.get("page_size") if "page_size" in payload else None,
                    thumb_width=payload.get("thumb_width") if "thumb_width" in payload else None,
                )
            except config_mod.ConfigError as e:
                raise ApiError(str(e))
            if "categories" in payload:
                self.save_categories(payload.get("categories"))
            # 改小保留天数绝不自动删照片：只有用户在前面确认了 cleanup=true，
            # 这里才执行到期清理；否则只保存天数，回收站提示条继续显示到期数量。
            cleanup = None
            if cleanup_requested and self.root is not None:
                cleanup = self._purge_expired()
            return {"settings": self.config.settings(), "cleanup": cleanup,
                    "expired": self._trash_expired()}

    def preview_expired(self, raw_days) -> dict:
        """按“假如保留 N 天”算到期张数，只读，供界面确认弹窗使用。"""
        try:
            days = config_mod.validate_retention(raw_days)
        except config_mod.ConfigError as e:
            raise ApiError(str(e))
        with self.lock:
            if self.root is None:
                return {"retention_days": days, "expired": 0}
            try:
                n = self.trash().count_expired(days)
            except library.TrashError as e:
                raise ApiError("回收站索引异常：%s" % e, 409)
            return {"retention_days": days, "expired": n}

    def refresh(self) -> int:
        with self.lock:
            n = self._rescan()
            return n

    # ------------------------------------------------------------ 选择文件夹
    def pick_folder(self) -> str:
        with self.pick_lock:
            try:
                import tkinter as tk
                from tkinter import filedialog
            except Exception as e:                              # noqa: BLE001
                raise ApiError("本机没有 tkinter，无法弹出选择框；请直接粘贴图库路径（%s）" % e, 501)
            try:
                root = tk.Tk()
                root.withdraw()
                try:
                    root.attributes("-topmost", True)
                except Exception:                               # noqa: BLE001
                    pass
                root.update()
                chosen = filedialog.askdirectory(title="选择照片图库文件夹", mustexist=True)
                root.destroy()
                return str(chosen or "")
            except Exception as e:                              # noqa: BLE001
                raise ApiError("选择文件夹对话框打不开（%s）；请直接粘贴路径" % e, 501)


# --------------------------------------------------------------------------- HTTP
def thumb_cache_path(state: AppState, src: Path, width: int) -> Path:
    st = src.stat()
    key = hashlib.sha1(("%s|%d|%d|%d" % (str(src).lower(), st.st_mtime_ns,
                                        st.st_size, width)).encode("utf-8")).hexdigest()
    # 新版缩略图统一 WebP 编码（体积约为 JPEG 的 45–60%）；后缀改为 .webp 让旧 JPEG 缓存自然淘汰
    return paths.thumb_dir(state.app_home) / key[:2] / (key + ".webp")


def _extract_shell_thumbnail(src: Path, cache: Path, width: int) -> bool:
    """用 Windows Shell `IShellItemImageFactory` 提取视频首帧/系统缩略图（零重型依赖）。

    不调用 ffmpeg/cv2：直接问资源管理器缩略图处理器要一张 HBITMAP，再用 Pillow
    写成 JPEG 缓存。任何失败（缺解码器/坏文件/非 Windows/没有 Pillow）一律返回 False，
    由调用方回退轻量 SVG 占位图，绝不抛异常、绝不阻塞成 500。
    """
    if os.name != "nt" or not PIL_AVAILABLE:
        return False
    import ctypes
    from ctypes import wintypes, byref, POINTER, c_void_p, c_ubyte, c_long, c_int
    import uuid

    class _GUID(ctypes.Structure):
        _fields_ = [("Data1", wintypes.DWORD), ("Data2", wintypes.WORD),
                    ("Data3", wintypes.WORD), ("Data4", c_ubyte * 8)]

    class _SIZE(ctypes.Structure):
        _fields_ = [("cx", c_long), ("cy", c_long)]

    class _BITMAP(ctypes.Structure):
        _fields_ = [("bmType", c_long), ("bmWidth", c_long), ("bmHeight", c_long),
                    ("bmWidthBytes", c_long), ("bmPlanes", wintypes.WORD),
                    ("bmBitsPixel", wintypes.WORD), ("bmBits", c_void_p)]

    class _BITMAPINFOHEADER(ctypes.Structure):
        _fields_ = [("biSize", wintypes.DWORD), ("biWidth", c_long),
                    ("biHeight", c_long), ("biPlanes", wintypes.WORD),
                    ("biBitCount", wintypes.WORD), ("biCompression", wintypes.DWORD),
                    ("biSizeImage", wintypes.DWORD), ("biXPelsPerMeter", c_long),
                    ("biYPelsPerMeter", c_long), ("biClrUsed", wintypes.DWORD),
                    ("biClrImportant", wintypes.DWORD)]

    class _BITMAPINFO(ctypes.Structure):
        _fields_ = [("bmiHeader", _BITMAPINFOHEADER), ("bmiColors", wintypes.DWORD * 3)]

    tmp = cache.with_name(cache.name + ".tmp")
    ole32 = ctypes.windll.ole32
    shell32 = ctypes.windll.shell32
    gdi32 = ctypes.windll.gdi32
    user32 = ctypes.windll.user32
    shell32.SHCreateItemFromParsingName.argtypes = [
        wintypes.LPCWSTR, c_void_p, POINTER(_GUID), POINTER(c_void_p)]
    shell32.SHCreateItemFromParsingName.restype = c_long
    co_init = None
    factory = c_void_p()
    hbm = c_void_p()
    hdc = None
    try:
        co_init = ole32.CoInitializeEx(None, 0x2)           # COINIT_APARTMENTTHREADED
        if co_init not in (0, 1):                           # 0=S_OK, 1=S_FALSE
            return False
        iid = _GUID()
        u = uuid.UUID("bcc18b79-ba16-442f-80c4-8a59c30c463b")
        iid.Data1, iid.Data2, iid.Data3 = u.fields[0], u.fields[1], u.fields[2]
        for i, b in enumerate(u.bytes[8:]):
            iid.Data4[i] = b
        hr = shell32.SHCreateItemFromParsingName(
            str(src), None, byref(iid), byref(factory))
        if hr != 0 or not factory.value:
            return False
        vtbl = ctypes.cast(factory, POINTER(POINTER(c_void_p)))[0]
        get_image = ctypes.WINFUNCTYPE(c_long, c_void_p, _SIZE, c_int,
                                       POINTER(c_void_p))(vtbl[3])
        # SIIGBF_THUMBNAILONLY(0x8) | SIIGBF_BIGGERSIZEOK(0x1)
        hr = get_image(factory, _SIZE(int(width), int(width * 2)), 0x8 | 0x1, byref(hbm))
        if hr != 0 or not hbm.value:
            return False
        bmp = _BITMAP()
        if not gdi32.GetObjectW(hbm, ctypes.sizeof(bmp), byref(bmp)):
            return False
        w, h = int(bmp.bmWidth), int(bmp.bmHeight)
        if w <= 0 or h <= 0:
            return False
        hdc = user32.GetDC(None)
        if not hdc:
            return False
        bmi = _BITMAPINFO()
        bmi.bmiHeader.biSize = ctypes.sizeof(_BITMAPINFOHEADER)
        bmi.bmiHeader.biWidth = w
        bmi.bmiHeader.biHeight = -h                       # 负数 = top-down DIB
        bmi.bmiHeader.biPlanes = 1
        bmi.bmiHeader.biBitCount = 32
        bmi.bmiHeader.biCompression = 0                   # BI_RGB
        buf = (c_ubyte * (w * h * 4))()
        if gdi32.GetDIBits(hdc, hbm, 0, h, buf, byref(bmi), 0) != h:
            return False
        im = Image.frombuffer("RGBA", (w, h), bytes(buf), "raw", "BGRA", 0, 1).convert("RGB")
        im.thumbnail((width, width * 2), Image.LANCZOS)
        cache.parent.mkdir(parents=True, exist_ok=True)
        im.save(str(tmp), "WEBP", quality=70, method=4)
        os.replace(tmp, cache)
        return True
    except Exception:                                       # noqa: BLE001
        try:
            if tmp.exists():
                tmp.unlink()
        except OSError:
            pass
        return False
    finally:
        try:
            if hdc:
                user32.ReleaseDC(None, hdc)
        except Exception:                                   # noqa: BLE001
            pass
        try:
            if hbm.value:
                gdi32.DeleteObject(hbm)
        except Exception:                                   # noqa: BLE001
            pass
        try:
            if factory.value:
                vtbl = ctypes.cast(factory, POINTER(POINTER(c_void_p)))[0]
                release = ctypes.WINFUNCTYPE(wintypes.ULONG, c_void_p)(vtbl[2])
                release(factory)
        except Exception:                                   # noqa: BLE001
            pass
        try:
            if co_init in (0, 1):
                ole32.CoUninitialize()
        except Exception:                                   # noqa: BLE001
            pass


def build_thumbnail(state: AppState, src: Path, width: int, cache: Path) -> bool:
    """生成 JPEG 缩略图到 cache；图片走 Pillow，视频走 Windows Shell 系统缩略图。

    没有 Pillow 或文件坏了返回 False（图片调用方回退原图；视频回退轻量 SVG 占位图）。
    """
    if not PIL_AVAILABLE:
        return False
    if library.is_video_name(src.name):
        return _extract_shell_thumbnail(src, cache, width)
    try:
        cache.parent.mkdir(parents=True, exist_ok=True)
        with Image.open(str(src)) as im:
            im = ImageOps.exif_transpose(im)
            im.thumbnail((width, width * 2), Image.LANCZOS)
            if im.mode not in ("RGB", "L"):
                im = im.convert("RGB")
            # WebP 编码（体积约为同画质 JPEG 的 45–60%，手机 WebView 原生支持解码）：
            # 小网格缩略图（≤320）q60，中等（640 海报）q66，手机预览大图（1000–1600）q70
            if width <= 320:
                quality = 60
            elif width <= 800:
                quality = 66
            else:
                quality = 70
            tmp = cache.with_name(cache.name + ".tmp")
            im.save(str(tmp), "WEBP", quality=quality, method=4)
            os.replace(tmp, cache)
        return True
    except Exception as e:                                      # noqa: BLE001
        state.warn("缩略图生成失败（%s）：%s" % (src.name, e))
        return False


def video_placeholder_svg(src: Path, width: int) -> bytes:
    """视频缩略图提取失败时的轻量占位图（内联 SVG，不读原视频、不阻塞）。"""
    try:
        label = xml_escape(Path(src).name[:48])
    except Exception:                                           # noqa: BLE001
        label = "video"
    w = max(96, min(int(width), 640))
    h = int(round(w * 0.75))
    svg = (
        '<svg xmlns="http://www.w3.org/2000/svg" width="%d" height="%d" '
        'viewBox="0 0 320 240" role="img" aria-label="video placeholder">'
        '<defs><linearGradient id="g" x1="0" y1="0" x2="1" y2="1">'
        '<stop offset="0" stop-color="#1e293b"/><stop offset="1" stop-color="#334155"/>'
        '</linearGradient></defs>'
        '<rect width="320" height="240" fill="url(#g)"/>'
        '<circle cx="160" cy="100" r="34" fill="rgba(255,255,255,0.16)"/>'
        '<path d="M150 82 L150 118 L180 100 Z" fill="#ffffff"/>'
        '<text x="160" y="172" text-anchor="middle" fill="#e2e8f0" '
        'font-family="Segoe UI,Arial,sans-serif" font-size="15">视频缩略图暂不可用</text>'
        '<text x="160" y="198" text-anchor="middle" fill="#94a3b8" '
        'font-family="Segoe UI,Arial,sans-serif" font-size="12">%s</text>'
        '</svg>'
    ) % (w, h, label)
    return svg.encode("utf-8")


def _thumb_content_type(data: bytes) -> str:
    """缩略图缓存文件头嗅探：新版是 WebP，兼容残留 JPEG/PNG。"""
    if len(data) >= 12 and data[:4] == b"RIFF" and data[8:12] == b"WEBP":
        return "image/webp"
    if data[:2] == b"\xff\xd8":
        return "image/jpeg"
    if data[:8] == b"\x89PNG\r\n\x1a\n":
        return "image/png"
    return "application/octet-stream"


def thumb_payload(state: AppState, src: Path, width: int):
    """生成/读取单张缩略图：返回 (bytes, content_type, tag)。与 _send_thumb_for 原逻辑一致。

    tag: cache / generated / fallback（视频占位或原图降级）/ missing。
    """
    cache = thumb_cache_path(state, src, width)
    is_video = library.is_video_name(src.name)
    if cache.is_file():
        data = cache.read_bytes()
        return data, _thumb_content_type(data), "cache"
    with state.thumb_lock:
        if cache.is_file():
            data = cache.read_bytes()
            return data, _thumb_content_type(data), "cache"
        if is_video:
            miss_key = str(cache)
            missed_at = state.thumb_misses.get(miss_key)
            if missed_at is not None and time.time() - missed_at < 300:
                return video_placeholder_svg(src, width), "image/svg+xml; charset=utf-8", "fallback"
            ok = build_thumbnail(state, src, width, cache)
            if ok and cache.is_file():
                state.thumb_misses.pop(miss_key, None)
                data = cache.read_bytes()
                return data, _thumb_content_type(data), "generated"
            state.thumb_misses[miss_key] = time.time()
            if len(state.thumb_misses) > 1000:
                state.thumb_misses.clear()
            return video_placeholder_svg(src, width), "image/svg+xml; charset=utf-8", "fallback"
        ok = build_thumbnail(state, src, width, cache)
    if ok and cache.is_file():
        data = cache.read_bytes()
        return data, _thumb_content_type(data), "generated"
    # 没有 Pillow / 图片解不开：老实回原图（批量接口里为避免把整批撑爆，>3MB 的原图直接记 missing）
    try:
        if src.stat().st_size <= 3 * 1024 * 1024:
            return src.read_bytes(), content_type_for(src), "fallback"
    except OSError:
        pass
    return b"", "application/octet-stream", "missing"


class Handler(BaseHTTPRequestHandler):
    server_version = "PhotoSorter/1.0"
    protocol_version = "HTTP/1.1"

    # ------------------------------------------------------------ 基础
    @property
    def app(self) -> AppState:
        return self.server.app                                    # type: ignore[attr-defined]

    def log_message(self, fmt, *args):                            # 静音逐请求日志
        return

    @property
    def lan(self):
        return getattr(self.server, "lan", None)

    @property
    def p2p(self):
        return getattr(self.server, "p2p_host", None)

    def _host_allowed(self) -> bool:
        """Host 白名单：默认只接受 127.0.0.1[:port] / localhost[:port]，防 DNS 重绑定。

        --lan 模式交给 lan_access.LanAccess.host_allowed()：在回环之外同步放行
        本机探测到的局域网 IPv4、全局 IPv6（[...]:port）与本机 .local 主机名。
        """
        host = (self.headers.get("Host") or "").strip().lower()
        if not host:
            return False
        lan = self.lan
        if lan is not None and getattr(lan, "enabled", False):
            return lan.host_allowed(host)
        return bool(re.fullmatch(r"(127\.0\.0\.1|localhost)(:\d{1,5})?", host))

    # ------------------------------------------------------------ APK 跨源直连 CORS/Bearer
    def _cors_origin(self) -> str:
        """仅 --lan 模式对合法 Origin（APK 本地资源域）或带合法 Bearer 放行 CORS。"""
        lan = self.lan
        if lan is None or not getattr(lan, "enabled", False):
            return ""
        origin = str(self.headers.get("Origin") or "").strip()
        if not origin:
            return ""
        if lan.cors_origin_allowed(origin):
            return origin
        if lan.verify_bearer(self.headers) is not None:
            return origin
        return ""

    def _is_same_origin(self, origin: str) -> bool:
        host = str(self.headers.get("Host") or "").strip()
        return origin in ("http://%s" % host, "https://%s" % host)

    def _rebuild_mobile_host(self):
        """按当前配置重建手机 P2P 宿主（改密码 / 切换信标模式后立即生效）。"""
        state = self.app
        httpd = self.server
        identity = self._mobile_identity()
        lan = self.lan
        if identity is not None and lan is not None and getattr(lan, "enabled", False):
            lan.pin = identity.pin
        old = getattr(httpd, "p2p_host", None)
        if old is not None:
            try:
                old.stop()
            except Exception:                                   # noqa: BLE001
                pass
        old_pb = getattr(httpd, "public_bridge", None)
        if old_pb is not None:
            try:
                old_pb.stop()
            except Exception:                                   # noqa: BLE001
                pass
            httpd.public_bridge = None
        mode = state.config.mobile_signal_mode()
        custom_url = state.config.mobile_signal_custom_url()
        if mode == "custom" and custom_url:
            bridge_url = custom_url
        else:
            mode = "public"
            fb = public_signal.PublicBridge(log=state.log)
            fb.start()
            httpd.public_bridge = fb
            bridge_url = "http://127.0.0.1:%d" % int(httpd.server_address[1])
        host = p2p_host.P2PHost(
            int(httpd.server_address[1]), bridge_url,
            lan=lan if (lan is not None and getattr(lan, "enabled", False)) else None,
            pin=(identity.pin if identity is not None else None),
            identity=identity,
            app_home=state.app_home, edge_path=os.environ.get("P2P_EDGE_PATH", ""),
            log=state.log)
        host.signal_mode = mode
        host.custom_bridge_url = custom_url if mode == "custom" else ""
        host.extra_ice_servers = build_turn_ice_servers(state.config)
        httpd.p2p_host = host
        httpd.signal_mode = mode
        host.start()
        return host

    def _mobile_identity(self):
        """懒加载持久身份（配对码 / host_secret / 连接密码），落在 app_home 的 mobile_identity.json。"""
        state = self.app
        identity = getattr(state, "mobile_identity", None)
        if identity is None:
            try:
                identity = lan_access.MobileIdentity(state.app_home).load_or_create()
            except Exception:                                   # noqa: BLE001
                identity = None
            try:
                state.mobile_identity = identity
            except Exception:                                   # noqa: BLE001
                pass
        return identity

    def _apk_bearer_write_allowed(self) -> bool:
        """--lan 下仅放行 APK Origin + 有效 Bearer 的 POST /api/trash（Bearer 头本身防 CSRF）。"""
        lan = self.lan
        if lan is None or not getattr(lan, "enabled", False):
            return False
        origin = str(self.headers.get("Origin") or "").strip()
        if not lan.cors_origin_allowed(origin):
            return False
        if lan.verify_bearer(self.headers) is None:
            return False
        path = urllib.parse.urlsplit(self.path).path
        return (self.command or "").upper() == "POST" and path == "/api/trash"

    def end_headers(self):
        try:
            origin = self._cors_origin()
            if origin:
                self.send_header("Access-Control-Allow-Origin", origin)
                self.send_header("Vary", "Origin")
                self.send_header("Access-Control-Allow-Methods", "GET, POST, OPTIONS")
                self.send_header("Access-Control-Allow-Headers",
                                 "Content-Type, Authorization, X-PhotoSorter, Range")
                self.send_header(
                    "Access-Control-Expose-Headers",
                    "Content-Type, Content-Length, Content-Range, Accept-Ranges, "
                    "X-PhotoSorter-Thumb, Content-Disposition")
                self.send_header("Access-Control-Max-Age", "600")
                self.send_header("Access-Control-Allow-Private-Network", "true")
        except Exception:                                       # noqa: BLE001
            pass
        super().end_headers()

    def _send(self, code, body=b"", ctype="application/json; charset=utf-8", extra=None):
        self.send_response(code)
        self.send_header("Content-Type", ctype)
        self.send_header("Content-Length", str(len(body)))
        self.send_header("X-Content-Type-Options", "nosniff")
        self.send_header("Referrer-Policy", "no-referrer")
        self.send_header("Cache-Control", "no-store, no-cache, must-revalidate")
        for k, v in (extra or {}).items():
            self.send_header(k, v)
        self.end_headers()
        if body and self.command != "HEAD":
            try:
                self.wfile.write(body)
            except (BrokenPipeError, ConnectionResetError, ConnectionAbortedError, OSError):
                self.close_connection = True

    def _json(self, obj, code=200, extra=None):
        self._send(code, json.dumps(obj, ensure_ascii=False).encode("utf-8"), extra=extra)

    def _err(self, msg, code=400, extra=None):
        payload = {"ok": False, "error": str(msg)}
        payload.update(extra or {})
        self._json(payload, code)

    def _query(self) -> dict:
        return {k: v[-1] for k, v in urllib.parse.parse_qs(
            urllib.parse.urlsplit(self.path).query, keep_blank_values=True).items()}

    def _body_json(self) -> dict:
        try:
            n = int(self.headers.get("Content-Length") or 0)
        except ValueError:
            raise ApiError("Content-Length 非法")
        if n < 0 or n > MAX_BODY:
            self.close_connection = True        # 没读 body，不能复用这条连接
            raise ApiError("请求体过大（上限 2 MB）", 413)
        raw = self.rfile.read(n) if n else b""
        if not raw:
            return {}
        try:
            data = json.loads(raw.decode("utf-8"))
        except (UnicodeDecodeError, json.JSONDecodeError) as e:
            raise ApiError("请求体不是合法 JSON：%s" % e)
        if not isinstance(data, dict):
            raise ApiError("请求体必须是 JSON 对象")
        return data

    def _drain_request_body(self, limit: int = 256 * 1024) -> None:
        """提前拒绝（401/403）且要关连接时，有上限地读掉已发送请求体，避免客户端仍在写时
        收到 TCP RST 吞掉响应（Windows 偶发 ConnectionAbortedError）。"""
        try:
            length = int(self.headers.get("Content-Length") or 0)
        except (TypeError, ValueError):
            return
        remaining = min(max(0, length), limit)
        while remaining > 0:
            try:
                chunk = self.rfile.read(min(65536, remaining))
            except OSError:
                break
            if not chunk:
                break
            remaining -= len(chunk)

    def _write_allowed(self) -> bool:
        """写操作防跨站：自定义头 + 同源 Origin；--lan 下仅额外放行 APK 的 POST /api/trash。"""
        origin = str(self.headers.get("Origin") or "").strip()
        if origin and not self._is_same_origin(origin) and self._apk_bearer_write_allowed():
            return True
        if self.headers.get("X-PhotoSorter") != "1":
            self._err("缺少 X-PhotoSorter 请求头（写操作只接受本应用页面）", 403)
            return False
        if origin and not self._is_same_origin(origin):
            self._err("跨站请求被拒绝（Origin=%s）" % origin, 403)
            return False
        return True

    def _handle_feed_upload(self):
        """浏览器拖拽/选择上传的原始字节：查 Host/头/Origin 后落临时文件再安全入库。"""
        state = self.app
        q = self._query()
        try:
            n = int(self.headers.get("Content-Length") or 0)
        except ValueError:
            self.close_connection = True
            return self._err("Content-Length 非法")
        if n <= 0:
            self.close_connection = True
            return self._err("上传内容为空")
        if n > MAX_UPLOAD:
            self.close_connection = True
            return self._err("单个文件超过 %d MB 上限" % (MAX_UPLOAD // 1024 // 1024), 413)
        name = Path(str(q.get("name") or "").replace("\\", "/")).name
        if not name or name in (".", "..") or "/" in name or "\\" in name:
            self.close_connection = True
            return self._err("文件名非法")
        if not library.is_media_name(name):
            self.close_connection = True
            return self._err("不是受支持的图片或视频格式：%s" % name)
        rel = str(q.get("rel") or "").replace("\\", "/")
        rel_dirs = tuple(p for p in rel.split("/") if p)
        if any(p in (".", "..") for p in rel_dirs):
            self.close_connection = True
            return self._err("上传子目录含越界路径段", 403)
        try:
            raw_mtime = str(q.get("mtime") or "").strip()
            mtime = (float(raw_mtime) / 1000.0) if raw_mtime else None
        except (TypeError, ValueError):
            mtime = None
        refresh = str(q.get("refresh", "1")) != "0"

        tmp_dir = state.app_home / "tmp-feed"
        try:
            tmp_dir.mkdir(parents=True, exist_ok=True)
        except OSError as e:
            return self._err("上传临时目录建不了：%s" % e, 500)
        tmp = tmp_dir / (secrets.token_hex(8) + Path(name).suffix.lower())
        remaining = n
        try:
            with open(tmp, "wb") as f:
                while remaining > 0:
                    chunk = self.rfile.read(min(64 * 1024, remaining))
                    if not chunk:
                        raise OSError("上传中断（客户端提前断开）")
                    f.write(chunk)
                    remaining -= len(chunk)
            result = state.feed_upload(tmp, name, mtime, rel_dirs, refresh=refresh)
            payload = {"ok": True, **result}
            if refresh:
                payload["state"] = state.state_payload()
            return self._json(payload)
        except Exception:
            self.close_connection = True
            raise
        finally:
            try:
                if tmp.exists():
                    tmp.unlink()
            except OSError:
                pass


    # ------------------------------------------------------------ 静态资源
    def _static(self, path):
        rel = urllib.parse.unquote(path.lstrip("/")) or "index.html"
        if rel in ("connect", "connect/"):
            rel = "connect.html"
        elif rel in ("webrtc-host.html", "webrtc-host.js"):
            rel = rel.replace("-", "_")
        base = static_dir().resolve()
        p = (base / rel).resolve()
        try:
            p.relative_to(base)
        except ValueError:
            return self._send(403, b"forbidden", "text/plain; charset=utf-8")
        if not p.exists() or p.is_dir():
            if Path(rel).suffix:
                return self._send(404, b"not found", "text/plain; charset=utf-8")
            p = base / "index.html"
            if not p.exists():
                return self._send(404, b"ui not found", "text/plain; charset=utf-8")
        try:
            data = p.read_bytes()
        except OSError as e:
            return self._send(500, ("读取静态文件失败：%s" % e).encode("utf-8"),
                              "text/plain; charset=utf-8")
        ctype = _mimetypes.guess_type(str(p))[0] or "application/octet-stream"
        if ctype.startswith("text/") or ctype in ("application/javascript", "application/json",
                                                   "image/svg+xml"):
            ctype += "; charset=utf-8"
        self._send(200, data, ctype, {"Cache-Control": "no-cache"})

    # ------------------------------------------------------------ 图片 / 视频
    def _serve_file(self):
        state = self.app
        token = self._query().get("id", "")
        try:
            src = library.decode_photo_id(token, state.require_root())
        except library.PhotoSorterError as e:
            return self._err(e, 403 if isinstance(e, library.InvalidPathError) else 404)
        try:
            st = src.stat()
        except OSError as e:
            return self._err("文件读不到：%s" % e, 404)
        total = int(st.st_size)
        try:
            byte_range = parse_byte_range(self.headers.get("Range"), total)
        except ValueError:
            body = json.dumps({"ok": False, "error": "Range 越界或格式不支持"},
                              ensure_ascii=False).encode("utf-8")
            self.send_response(416)
            self.send_header("Content-Type", "application/json; charset=utf-8")
            self.send_header("Content-Range", "bytes */%d" % total)
            self.send_header("Accept-Ranges", "bytes")
            self.send_header("Content-Length", str(len(body)))
            self.send_header("Cache-Control", "no-store")
            self.send_header("X-Content-Type-Options", "nosniff")
            self.end_headers()
            if self.command != "HEAD":
                try:
                    self.wfile.write(body)
                except (BrokenPipeError, ConnectionResetError, ConnectionAbortedError, OSError):
                    self.close_connection = True
            return
        if byte_range is None:
            status, start, end = 200, 0, total - 1
        else:
            status = 206
            start, end = byte_range
        length = max(0, end - start + 1) if total > 0 else 0
        ctype = content_type_for(src)
        quoted = urllib.parse.quote(src.name, safe="")
        self.send_response(status)
        self.send_header("Content-Type", ctype)
        self.send_header("Content-Length", str(length))
        self.send_header("Accept-Ranges", "bytes")
        if status == 206:
            self.send_header("Content-Range", "bytes %d-%d/%d" % (start, end, total))
        self.send_header("Cache-Control", "private, max-age=120")
        self.send_header("X-Content-Type-Options", "nosniff")
        self.send_header("Content-Disposition", "inline; filename*=UTF-8''%s" % quoted)
        self.end_headers()
        if self.command == "HEAD" or length <= 0:
            return
        try:
            with open(src, "rb") as f:
                if start:
                    f.seek(start)
                remaining = length
                while remaining > 0:
                    chunk = f.read(min(64 * 1024, remaining))
                    if not chunk:
                        break
                    self.wfile.write(chunk)
                    remaining -= len(chunk)
        except (BrokenPipeError, ConnectionResetError, ConnectionAbortedError, OSError):
            # 播放器拖动进度条/关闭时会中途断开连接：安静收尾，不刷错误、不卡线程
            self.close_connection = True
            return

    def _serve_thumb(self):
        state = self.app
        q = self._query()
        width = self._thumb_width(q.get("w"))
        try:
            src = library.decode_photo_id(q.get("id", ""), state.require_root())
        except library.PhotoSorterError as e:
            return self._err(e, 403 if isinstance(e, library.InvalidPathError) else 404)
        return self._send_thumb_for(src, width)

    def _serve_trash_thumb(self):
        """回收站条目的缩略图：原文件已经被移走，只能从 files/ 里的存储副本生成。"""
        state = self.app
        q = self._query()
        width = self._thumb_width(q.get("w"))
        try:
            trash = state.trash()
        except library.PhotoSorterError as e:
            return self._err(e, 409)
        item = trash.find(q.get("id", ""))
        if item is None:
            return self._err("回收站里没有这条记录", 404)
        stored = (trash.files_dir / str(item.get("stored_name") or "")).resolve()
        if not library.is_within(stored, trash.files_dir) or not stored.is_file():
            return self._err("回收站文件已丢失", 404)
        return self._send_thumb_for(stored, width)

    def _thumb_width(self, raw):
        try:
            width = int(raw or self.app.config.thumb_width)
        except (TypeError, ValueError):
            width = self.app.config.thumb_width
        return max(96, min(width, 1600))

    def _send_thumb_for(self, src: Path, width: int):
        data, ctype, tag = thumb_payload(self.app, src, width)
        if not data:
            return self._err("缩略图生成失败", 500)
        self.send_response(200)
        self.send_header("Content-Type", ctype)
        self.send_header("Content-Length", str(len(data)))
        self.send_header("Cache-Control", "private, max-age=%d" % (60 if tag == "fallback" else 86400))
        self.send_header("X-PhotoSorter-Thumb", tag)
        self.send_header("X-Content-Type-Options", "nosniff")
        self.end_headers()
        if self.command != "HEAD":
            try:
                self.wfile.write(data)
            except (BrokenPipeError, ConnectionResetError, ConnectionAbortedError, OSError):
                self.close_connection = True

    def _serve_thumbs(self):
        """批量缩略图接口：GET /api/thumbs?ids=a,b,c&w=320（一次最多 27 张）。

        自定义二进制包（Content-Type: application/vnd.ps.thumbs）：
          magic 'PSB1' + uint32 count +
          每项: uint16 idlen + id(utf8) + uint32 status(0=ok) + uint8 type_code + uint32 datalen + data
        type_code: 0 jpeg, 1 svg, 2 png, 3 webp, 4 other。
        手机端「页面刷新」每 27 张打包一次请求，比 27 个独立 /api/thumb 省掉大量协议往返。
        """
        state = self.app
        q = self._query()
        width = self._thumb_width(q.get("w"))
        ids = [part.strip() for part in str(q.get("ids") or "").split(",") if part.strip()]
        if not ids:
            return self._err("缺少 ids 参数", 400)
        if len(ids) > 27:
            return self._err("一次最多批量取 27 张缩略图", 400)
        try:
            root = state.require_root()
        except library.PhotoSorterError as e:
            return self._err(str(e), 409)
        type_codes = {"image/jpeg": 0, "image/svg+xml": 1, "image/png": 2, "image/webp": 3}
        parts = [b"PSB1", struct.pack(">I", len(ids))]
        for token in ids:
            token_bytes = token.encode("utf-8")
            data = b""
            ctype = "application/octet-stream"
            status = 0
            try:
                src = library.decode_photo_id(token, root)
                data, ctype, tag = thumb_payload(state, src, width)
                if not data or tag == "missing":
                    status = 404
                    data = b""
            except library.InvalidPathError:
                status = 403
            except library.PhotoSorterError:
                status = 404
            except Exception:                                   # noqa: BLE001
                status = 500
            code = type_codes.get(str(ctype).split(";")[0].strip().lower(), 4)
            parts.append(struct.pack(">H", len(token_bytes)) + token_bytes)
            parts.append(struct.pack(">IBI", status, code, len(data)) + data)
        body = b"".join(parts)
        self.send_response(200)
        self.send_header("Content-Type", "application/vnd.ps.thumbs")
        self.send_header("Content-Length", str(len(body)))
        self.send_header("Cache-Control", "no-store")
        self.send_header("X-PhotoSorter-Thumb", "batch")
        self.send_header("X-Content-Type-Options", "nosniff")
        self.end_headers()
        if self.command != "HEAD":
            try:
                self.wfile.write(body)
            except (BrokenPipeError, ConnectionResetError, ConnectionAbortedError, OSError):
                self.close_connection = True

    def _send_video_placeholder(self, src: Path, width: int):
        """视频缩略图提取失败：回 200 + 轻量 SVG 占位图，接口绝不 500。"""
        data = video_placeholder_svg(src, width)
        self.send_response(200)
        self.send_header("Content-Type", "image/svg+xml; charset=utf-8")
        self.send_header("Content-Length", str(len(data)))
        self.send_header("Cache-Control", "private, max-age=60")
        self.send_header("X-PhotoSorter-Thumb", "fallback")
        self.send_header("X-Content-Type-Options", "nosniff")
        self.end_headers()
        if self.command != "HEAD":
            try:
                self.wfile.write(data)
            except (BrokenPipeError, ConnectionResetError, ConnectionAbortedError, OSError):
                pass

    def _send_bytes(self, data, ctype, tag):
        self.send_response(200)
        self.send_header("Content-Type", ctype)
        self.send_header("Content-Length", str(len(data)))
        self.send_header("Cache-Control", "private, max-age=86400")
        self.send_header("X-PhotoSorter-Thumb", tag)
        self.send_header("X-Content-Type-Options", "nosniff")
        self.end_headers()
        if self.command != "HEAD":
            try:
                self.wfile.write(data)
            except (BrokenPipeError, ConnectionResetError, ConnectionAbortedError, OSError):
                self.close_connection = True

    def _fallback_original(self, src: Path):
        """没有 Pillow / 图片解不开：老实回原图，并标记这是降级，不假装有缩略图。"""
        try:
            st = src.stat()
            ctype = content_type_for(src)
            self.send_response(200)
            self.send_header("Content-Type", ctype)
            self.send_header("Content-Length", str(st.st_size))
            self.send_header("Cache-Control", "no-store")
            self.send_header("X-PhotoSorter-Thumb", "fallback")
            self.end_headers()
            if self.command != "HEAD":
                with open(src, "rb") as f:
                    shutil.copyfileobj(f, self.wfile, 64 * 1024)
        except (BrokenPipeError, ConnectionResetError, ConnectionAbortedError, OSError):
            self.close_connection = True

    # ------------------------------------------------------------ 路由
    def _handle_get(self, path: str):
        state = self.app
        q = self._query()
        if path.startswith("/bridge/"):
            pb = getattr(self.server, "public_bridge", None)
            if pb is None:
                return self._err("公共信标未启用（当前为自定义信标模式或未开启手机连接）", 404)
            code_status, payload = pb.http_get(path, q, self.headers)
            return self._json(payload, code_status)
        if path in ("/api/health", "/api/healthz"):
            lan = self.lan
            if (lan is not None and getattr(lan, "enabled", False)
                    and not lan.is_authorized(self.client_address[0], self.headers)):
                # 局域网未认证请求：只给极简健康状态，不泄露 pid / 图库信息
                return self._json({"ok": True, "service": "photo-sorter",
                                   "lan": True, "auth_required": True})
            return self._json({"ok": True, "service": "photo-sorter", "pid": os.getpid(),
                               "version": paths.APP_VERSION,
                               "page_last_ping": state.page_ping})
        if path == "/api/lan/info":
            lan = self.lan
            if lan is not None:
                payload = lan.info_payload()
            else:
                bridge_url = str(os.environ.get(lan_access.BRIDGE_ENV, "") or "").strip()
                payload = {
                    "ok": True, "lan": False, "enabled": False, "port": None, "pin": "",
                    "addresses": [], "address_urls": [], "allowed_ips": [],
                    "local_hostnames": ["localhost"], "auth_required": True,
                    "bind_mode": "",
                    "bridge": {"configured": bool(bridge_url), "url": bridge_url,
                               "reachable": None, "active_rooms": None, "last": None},
                }
            p2p = self.p2p
            if p2p is not None:
                p2p_status = p2p.status_payload()
                payload["p2p"] = p2p_status
                if p2p_status.get("enabled") and p2p_status.get("pin"):
                    payload["pin"] = p2p_status["pin"]
                    payload["p2p_enabled"] = True
                bridge = dict(payload.get("bridge") or {})
                if p2p_status.get("bridge_url"):
                    bridge["configured"] = True
                    bridge["url"] = p2p_status.get("bridge_url")
                    bridge["reachable"] = bool(p2p_status.get("reachable"))
                    bridge["active_rooms"] = 1 if p2p_status.get("registered") else 0
                    payload["bridge"] = bridge
            else:
                payload["p2p"] = {"ok": True, "enabled": False, "readonly": True,
                                  "bridge_url": "", "code": "", "registered": False,
                                  "reachable": None, "pin": "", "sessions": 0,
                                  "authed_sessions": 0, "host_page_alive": False,
                                  "host_page_ready": False, "last_error": ""}
            try:
                turn_urls = state.config.parse_turn_urls(state.config.mobile_turn_urls())
            except Exception:                                   # noqa: BLE001
                turn_urls = []
            payload["turn"] = {"configured": bool(turn_urls), "urls": turn_urls,
                               "has_secret": bool(state.config.mobile_turn_secret())}
            return self._json(payload)
        if path == "/api/p2p/status":
            p2p = self.p2p
            if p2p is None:
                return self._json({"ok": True, "enabled": False, "readonly": True,
                                   "sessions": 0, "authed_sessions": 0, "pin": "",
                                   "code": "", "bridge_url": "",
                                   "udp_tunnel": {"enabled": False, "port": None,
                                                  "ports": {}, "pubkey_fingerprint": ""}})
            return self._json(p2p.status_payload())
        if path == "/api/p2p/host-config":
            if not lan_access.is_loopback_ip(self.client_address[0]):
                return self._err("host-config 只允许本机回环访问", 403)
            p2p = self.p2p
            if p2p is None:
                return self._json({"ok": False, "error": "p2p_not_enabled", "retry": True})
            return self._json(p2p.host_config_payload())
        if path == "/api/state":
            return self._json(state.state_payload())
        if path == "/api/timeline":
            return self._json({"ok": True, **state.timeline(
                q.get("offset", 0), q.get("limit"), media=q.get("media", "all"))})
        if path == "/api/unclassified":
            return self._json({"ok": True, **state.unclassified(
                q.get("offset", 0), q.get("limit"), media=q.get("media", "all"))})
        if path == "/api/favorites":
            return self._json({"ok": True, **state.favorites(
                q.get("offset", 0), q.get("limit"), media=q.get("media", "all"))})
        if path == "/api/categories":
            return self._json({"ok": True, "categories": state.categories,
                               "counts": state.counts()["categories"]})
        if path == "/api/targets":
            return self._json({"ok": True, **state.targets()})
        if path == "/api/category":
            return self._json({"ok": True, **state.category_page(
                q.get("hotkey", ""), q.get("offset", 0), q.get("limit"),
                media=q.get("media", "all"))})
        if path == "/api/browse":
            return self._json({"ok": True, **state.browse(
                q.get("dir", ""), q.get("offset", 0), q.get("limit"),
                recursive=q.get("recursive", "") in ("1", "true", "yes"),
                media=q.get("media", "all"))})
        if path == "/api/trash":
            return self._json({"ok": True, **state.trash_items(q.get("offset", 0), q.get("limit"))})
        if path == "/api/trash/thumb":
            return self._serve_trash_thumb()
        if path == "/api/category-defaults":
            return self._json({"ok": True, "categories": library.default_categories()})
        if path == "/api/file":
            return self._serve_file()
        if path == "/api/thumb":
            return self._serve_thumb()
        if path == "/api/thumbs":
            return self._serve_thumbs()
        if path.startswith("/api/"):
            return self._err("未知接口：%s" % path, 404)
        return self._static(path)

    def _handle_post(self, path: str):
        state = self.app
        # 投喂上传是原始字节流（不是 JSON），必须在 _body_json 之前分流。
        if path == "/api/feed/upload":
            if not self._write_allowed():
                self.close_connection = True
                return None
            return self._handle_feed_upload()
        # 先读掉请求体：403/心跳等分支如果提前返回而不消费 body，keep-alive 连接上
        # 残留的 JSON 会被当成下一条请求的请求行，导致串包（实测会把后续请求打成
        # 「{}POST /api/...」）。体积上限在 _body_json 里校验。
        body = self._body_json()
        if path == "/api/page/ping":
            state.page_ping = time.time()
            return self._json({"ok": True, "t": state.page_ping})
        if path == "/api/lan/auth":
            lan = self.lan
            if lan is None or not getattr(lan, "enabled", False):
                return self._err("未开启局域网模式（请用 --lan 启动）", 400)
            origin = str(self.headers.get("Origin") or "").strip()
            if origin and not self._is_same_origin(origin) and not lan.cors_origin_allowed(origin):
                self.close_connection = True
                return self._err("跨站请求被拒绝（Origin=%s）" % origin, 403)
            ok, info = lan.authenticate(body.get("pin", ""), self.client_address[0])
            if ok:
                return self._json({
                    "ok": True,
                    "token": info["token"],
                    "expires_in": info["expires_in"],
                    "expires_at": info["expires_at"],
                    "auth_required": False,
                }, 200, {"Set-Cookie": info["cookie"]})
            payload = {
                "ok": False,
                "error": info.get("error", "连接密码不正确"),
                "remaining": info.get("remaining", 0),
                "auth_required": True,
            }
            extra = {}
            if info.get("retry_after"):
                payload["retry_after"] = info["retry_after"]
                extra["Retry-After"] = str(info["retry_after"])
            return self._json(payload, info.get("status", 401), extra)
        if not self._write_allowed():
            return None
        # /bridge/* 写操作放在写权限/同源校验之后：非回环 LAN 未鉴权请求在 _respond 已 401，
        # 回环宿主页/内部服务需带 X-PhotoSorter 头；防止被局域网/跨站页面当成匿名写接口。
        if path == "/bridge" or path.startswith("/bridge/"):
            pb = getattr(self.server, "public_bridge", None)
            if pb is None:
                return self._err("公共信标未启用（当前为自定义信标模式或未开启手机连接）", 404)
            code_status, payload = pb.http_post(path, body if isinstance(body, dict) else {}, self.headers)
            return self._json(payload, code_status)
        if path == "/api/lan/logout":
            lan = self.lan
            revoked = False
            if lan is not None:
                try:
                    revoked = bool(lan.revoke_headers_token(self.headers))
                except Exception:                           # noqa: BLE001
                    revoked = False
            return self._json({"ok": True, "revoked": revoked}, 200,
                              {"Set-Cookie": lan_access.LOGOUT_COOKIE})
        if path == "/api/p2p/auth":
            p2p = self.p2p
            if p2p is None:
                return self._json({"ok": False, "status": 503, "error": "p2p_not_enabled",
                                   "remaining": 0})
            result = p2p.authenticate(body.get("client_id"), body.get("pin", ""))
            result.setdefault("status", 200)
            return self._json(result)
        if path == "/api/p2p/proxy":
            p2p = self.p2p
            if p2p is None:
                return self._err("P2P 宿主未启用", 503)
            p2p.proxy_to_handler(self, body)
            return None
        if path == "/api/p2p/host-event":
            p2p = self.p2p
            if p2p is None:
                return self._json({"ok": True, "ignored": True})
            return self._json(p2p.host_event(
                body.get("event"), body.get("client_id"),
                body.get("client_ids"), body.get("message")))
        if path == "/api/p2p/refresh":
            if not lan_access.is_loopback_ip(self.client_address[0]):
                return self._err("refresh 只允许本机宿主页访问", 403)
            p2p = self.p2p
            if p2p is None:
                return self._json({"ok": False, "error": "p2p_not_enabled"})
            try:
                return self._json(p2p.refresh())
            except Exception as e:                              # noqa: BLE001
                return self._err("刷新桥接登记失败：%s" % e, 502)
        if path == "/api/p2p/start":
            bridge_url = str(body.get("bridge_url") or os.environ.get(
                lan_access.BRIDGE_ENV, "") or "").strip().rstrip("/")
            if not bridge_url or not bridge_url.startswith(("http://", "https://")):
                return self._err("请填写合法的桥接服务地址（http:// 或 https://）", 400)
            existing = self.p2p
            if existing is not None and existing.enabled:
                return self._json(existing.status_payload())
            if existing is not None:
                try:
                    existing.stop()
                except Exception:                               # noqa: BLE001
                    pass
            lan = self.lan
            identity = self._mobile_identity()
            host = p2p_host.P2PHost(
                int(self.server.server_address[1]), bridge_url,
                lan=lan if (lan is not None and getattr(lan, "enabled", False)) else None,
                pin=(identity.pin if identity is not None else None),
                identity=identity,
                app_home=self.app.app_home, edge_path=os.environ.get("P2P_EDGE_PATH", ""),
                log=self.app.log)
            self.server.p2p_host = host
            host.start()
            return self._json(host.status_payload())
        if path == "/api/p2p/reset-code":
            p2p = self.p2p
            if p2p is None:
                return self._err("WebRTC P2P 宿主未启用，无法重置配对码", 400)
            try:
                payload = p2p.reset_code()
            except Exception as e:                              # noqa: BLE001
                return self._err("重置配对码失败：%s" % e, 502)
            payload["ok"] = True
            return self._json(payload)
        if path == "/api/p2p/password":
            identity = self._mobile_identity()
            if identity is None:
                return self._err("手机连接身份不可用", 400)
            try:
                identity.set_password(body.get("password", ""))
            except ValueError as e:
                return self._err(str(e), 400)
            except OSError as e:
                return self._err("保存新密码失败：%s" % e, 500)
            lan = self.lan
            if lan is not None and getattr(lan, "enabled", False):
                lan.pin = identity.pin
            try:
                host = self._rebuild_mobile_host()
            except Exception as e:                              # noqa: BLE001
                return self._err("更新密码后重启手机宿主失败：%s" % e, 500)
            return self._json({"ok": True, "status": host.status_payload()})
        if path == "/api/p2p/turn":
            try:
                urls_raw = body.get("urls", "")
                if "secret" in body:
                    secret_raw = body.get("secret")
                    if secret_raw is None:
                        secret_raw = state.config.mobile_turn_secret()
                else:
                    secret_raw = state.config.mobile_turn_secret()
                result = state.config.set_mobile_turn(urls_raw, secret_raw)
            except Exception as e:                              # noqa: BLE001
                return self._err(str(e), 400)
            p2p = self.p2p
            if p2p is not None:
                try:
                    p2p.extra_ice_servers = build_turn_ice_servers(state.config)
                except Exception:                               # noqa: BLE001
                    pass
            return self._json({"ok": True, "turn": result})
        if path == "/api/p2p/signal-test":
            raw = str(body.get("bridge_url") or "").strip().rstrip("/")
            if raw in ("", "public", "public:"):
                return self._json({"ok": True, "mode": "public", "url": "public",
                                   "service": "photo-sorter-public-signal"})
            if not (raw.startswith("http://") or raw.startswith("https://")):
                return self._err("信标地址必须以 http:// 或 https:// 开头", 400)
            try:
                parsed = urllib.parse.urlsplit(raw)
                if parsed.scheme not in ("http", "https") or not parsed.hostname:
                    return self._err("信标地址格式非法", 400)
                port = parsed.port or (443 if parsed.scheme == "https" else 80)
                infos = socket.getaddrinfo(parsed.hostname, port, type=socket.SOCK_STREAM)
                for info in infos:
                    addr_text = str(info[4][0]).split("%")[0]
                    ip = ipaddress.ip_address(addr_text)
                    # 防误探测：拒绝链路本地 / 保留 / 组播 / 未指定 / 云元数据地址（含 169.254.0.0/16）
                    if (ip.is_link_local or ip.is_reserved or ip.is_multicast
                            or ip.is_unspecified
                            or addr_text in ("169.254.169.254", "100.100.100.200")):
                        return self._json({"ok": False, "url": raw,
                                           "error": "拒绝探测链路本地/保留/元数据地址：%s" % addr_text})
            except Exception as e:                              # noqa: BLE001
                return self._json({"ok": False, "url": raw,
                                   "error": "无法解析信标主机：%s" % e})

            class _NoRedirect(urllib.request.HTTPRedirectHandler):
                def redirect_request(self, req, fp, code, msg, headers, newurl):
                    return None

            try:
                opener = urllib.request.build_opener(urllib.request.ProxyHandler({}), _NoRedirect)
                req = urllib.request.Request(
                    raw + "/bridge/health",
                    headers={"Accept": "application/json", "Cache-Control": "no-store"})
                with opener.open(req, timeout=3.5) as resp:
                    health = json.loads(resp.read(65536).decode("utf-8", "replace"))
                return self._json({"ok": True, "url": raw, "health": health})
            except urllib.error.HTTPError as e:
                if 300 <= int(e.code) < 400:
                    return self._json({"ok": False, "url": raw,
                                       "error": "信标返回重定向（HTTP %d），已拒绝自动跟随" % e.code})
                return self._json({"ok": False, "url": raw,
                                   "error": "无法连通信标 %s：HTTP %s" % (raw, e.code)})
            except Exception as e:                              # noqa: BLE001
                return self._json({"ok": False, "url": raw, "error": "无法连通信标 %s：%s" % (raw, e)})
        if path == "/api/p2p/signal-mode":
            mode = str(body.get("mode") or "public").strip().lower()
            custom_url = str(body.get("bridge_url") or body.get("custom_url") or "").strip()
            try:
                self.app.config.set_mobile_signal(mode, custom_url)
            except Exception as e:                              # noqa: BLE001
                return self._err(str(e), 400)
            try:
                host = self._rebuild_mobile_host()
            except Exception as e:                              # noqa: BLE001
                return self._err("切换信标模式失败：%s" % e, 500)
            return self._json({"ok": True, "status": host.status_payload()})
        if path == "/api/lan/bridge/register":
            lan = self.lan
            if lan is None or not getattr(lan, "enabled", False):
                return self._err("未开启局域网模式（请用 --lan 启动）", 400)
            identity = self._mobile_identity()
            try:
                result = lan.register_bridge(
                    bridge_url=body.get("bridge_url") or None,
                    ttl=body.get("ttl"),
                    code=body.get("code") or (identity.pair_code if identity else None),
                    secret=identity.host_secret if identity else None,
                )
            except ValueError as e:
                return self._err(str(e), 400)
            except RuntimeError as e:
                return self._err(str(e), 502)
            if identity is not None and result.get("code") and result["code"] != identity.pair_code:
                try:
                    identity.update(pair_code=result["code"])
                except Exception:                               # noqa: BLE001
                    pass
            return self._json(result)
        if path == "/api/library":
            result = state.open_library(body.get("path", ""))
            return self._json({"ok": True, **result, "state": state.state_payload()})
        if path == "/api/library/pick":
            return self._json({"ok": True, "path": state.pick_folder()})
        if path == "/api/categories":
            cats = state.save_categories(body.get("categories"))
            return self._json({"ok": True, "categories": cats, "state": state.state_payload()})
        if path == "/api/categories/import-last":
            cats = state.import_last_categories()
            return self._json({"ok": True, "categories": cats, "state": state.state_payload(),
                               "targets": state.targets()})
        if path == "/api/slot/remove":
            result = state.remove_slot(body.get("slot") or body.get("hotkey") or "")
            return self._json({"ok": True, **result, "state": state.state_payload()})
        if path == "/api/category/add":
            result = state.add_category(body.get("name", ""), body.get("hotkey"))
            return self._json({"ok": True, **result, "state": state.state_payload()})
        if path == "/api/category/rename":
            result = state.rename_category(
                body.get("slot") or body.get("hotkey", ""), body.get("name", ""))
            return self._json({"ok": True, **result, "state": state.state_payload()})
        if path == "/api/category/delete":
            result = state.delete_category(
                body.get("slot") or body.get("hotkey", ""), body.get("mode"))
            return self._json({"ok": True, **result, "state": state.state_payload()})
        if path == "/api/subalbum/add":
            result = state.add_subalbum(body.get("parent", ""), body.get("name", ""))
            return self._json({"ok": True, **result, "state": state.state_payload(),
                               "targets": state.targets()})
        if path == "/api/subalbum/rename":
            result = state.rename_subalbum(body.get("rel", ""), body.get("name", ""))
            return self._json({"ok": True, **result, "state": state.state_payload(),
                               "targets": state.targets()})
        if path == "/api/subalbum/delete":
            result = state.delete_subalbum(body.get("rel", ""), body.get("mode"))
            return self._json({"ok": True, **result, "state": state.state_payload(),
                               "targets": state.targets()})
        if path == "/api/dir/ensure":
            result = state.ensure_category_dir(body.get("rel", ""))
            return self._json({"ok": True, **result, "state": state.state_payload()})
        if path == "/api/dir/classify":
            result = state.dir_classify(body.get("rels"), body.get("target", ""),
                                        body.get("mode", "move"))
            return self._json({"ok": True, **result, "state": state.state_payload(),
                               "targets": state.targets()})
        if path == "/api/dir/favorite":
            result = state.dir_favorite(body.get("rels"))
            return self._json({"ok": True, **result, "state": state.state_payload()})
        if path == "/api/dir/rename":
            result = state.dir_rename(body.get("rel", ""), body.get("name", ""))
            return self._json({"ok": True, **result, "state": state.state_payload(),
                               "targets": state.targets()})
        if path == "/api/dir/delete":
            result = state.dir_delete(body.get("rel", ""), body.get("mode"))
            return self._json({"ok": True, **result, "state": state.state_payload(),
                               "targets": state.targets()})
        if path == "/api/feed":
            result = state.feed(body.get("paths"), body.get("keep_structure"))
            return self._json({"ok": True, **result, "state": state.state_payload()})
        if path == "/api/photo/rename":
            result = state.rename_photo(body.get("id", ""), body.get("name", ""))
            return self._json({"ok": True, **result, "state": state.state_payload()})
        if path == "/api/classify":
            result = state.classify(body.get("id", ""), body.get("hotkey", ""),
                                    body.get("mode", "move"), body.get("target", ""))
            return self._json({"ok": True, "moved": result,
                               "counts": state.counts(), "undo_depth": state.undo.depth()})
        if path == "/api/classify/batch":
            result = state.classify_batch(body.get("ids"), body.get("hotkey", ""),
                                          body.get("mode", "move"), body.get("target", ""))
            return self._json({"ok": True, **result,
                               "counts": state.counts(), "undo_depth": state.undo.depth()})
        if path == "/api/favorite":
            result = state.favorite_photos(body.get("ids"))
            return self._json({"ok": True, **result,
                               "counts": state.counts(), "undo_depth": state.undo.depth()})
        if path == "/api/trash":
            result = state.trash_photos(body.get("ids"))
            return self._json({"ok": True, **result,
                               "counts": state.counts(), "undo_depth": state.undo.depth()})
        if path == "/api/trash/restore":
            result = state.restore_items(body.get("ids"))
            return self._json({"ok": True, **result, "counts": state.counts()})
        if path == "/api/trash/empty":
            result = state.empty_trash(body.get("confirm"))
            return self._json({"ok": True, **result, "counts": state.counts()})
        if path == "/api/trash/cleanup":
            result = state.cleanup_trash(body.get("confirm"))
            return self._json({"ok": True, "cleanup": result, "counts": state.counts()})
        if path == "/api/undo":
            result = state.undo_last()
            return self._json({"ok": True, **result, "counts": state.counts(),
                               "undo_depth": state.undo.depth()})
        if path == "/api/settings":
            result = state.save_settings(body)
            return self._json({"ok": True, **result, "state": state.state_payload()})
        if path == "/api/settings/preview":
            result = state.preview_expired(body.get("retention_days"))
            return self._json({"ok": True, **result})
        if path == "/api/refresh":
            n = state.refresh()
            return self._json({"ok": True, "total": n, "state": state.state_payload()})
        return self._err("未知接口：%s" % path, 404)

    def _respond(self, fn):
        if not self._host_allowed():
            self.close_connection = True      # 没读 body，不能复用连接
            lan = self.lan
            if lan is not None and getattr(lan, "enabled", False):
                msg = "Host 不被允许（--lan 只接受本机回环 / 局域网 IP / .local 主机名）：%s" \
                    % (self.headers.get("Host") or "")
            else:
                msg = "Host 不被允许（只接受 127.0.0.1 / localhost）：%s" \
                    % (self.headers.get("Host") or "")
            return self._err(msg, 403)
        lan = self.lan
        if lan is not None and getattr(lan, "enabled", False):
            req_path = urllib.parse.urlsplit(self.path).path
            origin = str(self.headers.get("Origin") or "").strip()
            method = (self.command or "GET").upper()
            # /bridge/* 已纳入鉴权：非回环 LAN 未鉴权请求一律先回 401（即使带了 Origin），
            # 避免未认证的局域网/跨站页面把 /bridge/* 当成匿名写接口。
            if req_path == "/bridge" or req_path.startswith("/bridge/"):
                if (lan_access.api_requires_auth(req_path)
                        and not lan.is_authorized(self.client_address[0], self.headers)):
                    self.close_connection = True  # 没读 body，不能复用连接
                    return self._json({"ok": False, "error": "需要输入连接密码解锁",
                                       "auth_required": True}, 401)
            if (origin and not self._is_same_origin(origin)
                    and method in ("POST", "PUT", "DELETE", "PATCH")
                    and req_path != "/api/lan/auth"
                    and not self._apk_bearer_write_allowed()):
                self.close_connection = True  # 没读 body，不能复用连接
                self._drain_request_body()
                return self._err("跨站请求被拒绝（Origin=%s）" % origin, 403)
            if (lan_access.api_requires_auth(req_path)
                    and not lan.is_authorized(self.client_address[0], self.headers)):
                self.close_connection = True  # 没读 body，不能复用连接
                self._drain_request_body()
                return self._json({"ok": False, "error": "需要输入连接密码解锁",
                                   "auth_required": True}, 401)
        try:
            out = fn()
            if isinstance(out, dict):
                self._json(out)
            return out
        except ApiError as e:
            return self._err(e, e.status, e.extra)
        except library.InvalidPathError as e:
            return self._err(e, 403)
        except library.PhotoSorterError as e:
            return self._err(e, 400)
        except BrokenPipeError:
            return None
        except Exception as e:                                  # noqa: BLE001
            self.app.warn("请求处理异常：%s: %s" % (type(e).__name__, e))
            try:
                return self._err("服务内部错误：%s: %s" % (type(e).__name__, e), 500)
            except Exception:                                   # noqa: BLE001
                return None

    def do_GET(self):
        path = urllib.parse.urlsplit(self.path).path
        return self._respond(lambda: self._handle_get(path))

    do_HEAD = do_GET

    def do_POST(self):
        path = urllib.parse.urlsplit(self.path).path
        return self._respond(lambda: self._handle_post(path))

    def do_OPTIONS(self):
        """仅 --lan 模式对合法 Origin（APK 本地资源域 / 有效 Bearer）回 204 CORS 预检。"""
        if not self._host_allowed():
            self.close_connection = True
            return self._err("Host 不被允许", 403)
        lan = self.lan
        origin = str(self.headers.get("Origin") or "").strip()
        allowed = False
        if lan is not None and getattr(lan, "enabled", False) and origin:
            allowed = bool(lan.cors_origin_allowed(origin) or lan.verify_bearer(self.headers))
        if not allowed:
            self.close_connection = True
            return self._err("跨域预检未开启", 403)
        self.send_response(204)
        self.send_header("Content-Length", "0")
        self.end_headers()

    def do_PUT(self):
        self.close_connection = True
        return self._err("不支持的方法", 404)

    do_DELETE = do_PUT
    do_PATCH = do_PUT


def build_turn_ice_servers(cfg) -> list:
    """把用户在配置向导第 4 步可选填的 TURN 转成 WebRTC iceServers 条目（默认留空 = 不启用）。"""
    try:
        urls = cfg.parse_turn_urls(cfg.mobile_turn_urls())
    except Exception:                                           # noqa: BLE001
        urls = []
    if not urls:
        return []
    secret = str(cfg.mobile_turn_secret() or "").strip()
    entry = {"urls": urls}
    if secret:
        if ":" in secret:
            user, _, pwd = secret.partition(":")
            if user:
                entry["username"] = user
                entry["credential"] = pwd
        else:
            expiry = int(time.time()) + 12 * 3600
            username = "%d:photosorter" % expiry
            digest = hmac.new(secret.encode("utf-8"), username.encode("utf-8"), hashlib.sha1).digest()
            entry["username"] = username
            entry["credential"] = base64.b64encode(digest).decode("ascii")
    return [entry]


def mobile_signal_config(state, explicit_bridge: str = ""):
    """决定手机信标模式：显式 --bridge-url/env > 配置 > 默认公共免费信令。"""
    explicit = str(explicit_bridge or "").strip().rstrip("/")
    if explicit:
        return "custom", explicit
    try:
        mode = state.config.mobile_signal_mode()
        url = state.config.mobile_signal_custom_url()
    except Exception:                                           # noqa: BLE001
        mode, url = "public", ""
    if mode == "custom" and url:
        return "custom", str(url).strip().rstrip("/")
    return "public", ""


def make_server(state: AppState, port=0, host=HOST, lan=None) -> ThreadingHTTPServer:
    """建服务（不阻塞）；测试用 port=0 拿随机端口。

    默认只允许 127.0.0.1；显式传入启用的 LanAccess（--lan 模式）时交给
    lan_access.make_lan_server 监听双栈 / 0.0.0.0，并挂上连接密码鉴权配置。
    """
    if lan is not None and getattr(lan, "enabled", False):
        return lan_access.make_lan_server(Handler, state, int(port), lan=lan)
    if host != HOST:
        raise ValueError("照片筛选器只允许绑定 127.0.0.1（收到 %r）" % host)
    httpd = ThreadingHTTPServer((host, int(port)), Handler)
    httpd.daemon_threads = True
    httpd.app = state                                       # type: ignore[attr-defined]
    if lan is not None:
        httpd.lan = lan                                     # type: ignore[attr-defined]
    return httpd


def main(argv=None) -> int:
    ap = argparse.ArgumentParser(description="照片筛选器 · 本地服务")
    ap.add_argument("--port", type=int, default=paths.default_port())
    ap.add_argument("--app-home", default="")
    ap.add_argument("--library", default="")
    ap.add_argument("--no-open", action="store_true", help="兼容参数：服务模式本来就不开浏览器")
    ap.add_argument("--lan", action="store_true",
                    help="开启局域网访问（0.0.0.0/双栈 + 连接密码鉴权）；默认仍只监听 127.0.0.1")
    ap.add_argument("--bridge-url", default="",
                    help="可选：启动 WebRTC P2P 只读宿主并登记到搭桥信令服务（如 http://203.0.113.10:8799）；默认关闭")
    args = ap.parse_args(argv)

    home = Path(args.app_home).expanduser() if args.app_home else paths.app_home()
    paths.ensure_app_dirs(home)

    def log(msg):
        line = "[%s] %s" % (time.strftime("%H:%M:%S"), msg)
        try:
            print(line, flush=True)
        except Exception:                                       # noqa: BLE001
            pass

    state = AppState(paths.config_file(home), home, log=log,
                     load_last=not bool(args.library))
    if args.library:
        try:
            state.open_library(args.library, persist=True)
        except library.PhotoSorterError as e:
            log("打开图库失败：%s" % e)

    # 手机连接的持久身份（配对码 / host_secret / 连接密码）：放用户数据目录，重启后保持不变
    identity = lan_access.MobileIdentity(home)
    try:
        identity.load_or_create()
        if identity.last_error:
            log("手机连接身份持久化提示：%s" % identity.last_error)
    except Exception as e:                                      # noqa: BLE001
        log("手机连接身份加载异常（将使用临时随机值）：%s" % e)
    state.mobile_identity = identity

    log("照片筛选器服务启动中：home=%s" % home)
    lan = None
    if args.lan or lan_access.env_lan_enabled():
        lan = lan_access.LanAccess(enabled=True, pin=identity.pin or None)
    try:
        httpd = make_server(state, args.port, lan=lan)
    except OSError as e:
        log("端口 %s 绑定失败：%s" % (args.port, e))
        return 1
    log("已启动：http://127.0.0.1:%d/  （缩略图=%s，视频缩略图=%s）"
        % (httpd.server_address[1], "Pillow" if PIL_AVAILABLE else "回退原图",
           "Windows Shell" if (PIL_AVAILABLE and os.name == "nt") else "SVG 占位图"))
    if lan is not None and lan.enabled:
        urls = [item["url"] for item in lan.addresses]
        log("局域网模式已开启：连接密码=%s（本机 127.0.0.1 免登；手机访问请用 /connect 或直连地址，"
            "首次需输入连接密码）" % lan.pin)
        log("候选直连地址：%s" % ("、".join(urls) if urls else "未探测到可用局域网 IPv4/全局 IPv6"))
    explicit_bridge = str(args.bridge_url or os.environ.get(lan_access.BRIDGE_ENV, "") or "").strip()
    mobile_enabled = (bool(lan is not None and getattr(lan, "enabled", False))
                      or bool(explicit_bridge)
                      or str(os.environ.get("PHOTO_SORTER_MOBILE") or "").strip().lower()
                      in ("1", "true", "yes"))
    signal_mode, signal_custom_url = mobile_signal_config(state, explicit_bridge)
    httpd.signal_mode = signal_mode if mobile_enabled else "off"   # type: ignore[attr-defined]
    httpd.signal_custom_url = signal_custom_url                     # type: ignore[attr-defined]
    httpd.public_bridge = None                                      # type: ignore[attr-defined]
    serve_thread = threading.Thread(target=httpd.serve_forever,
                                    kwargs={"poll_interval": 0.4},
                                    name="photo-sorter-http", daemon=True)
    serve_thread.start()
    p2p = None
    if mobile_enabled:
        if signal_mode == "public":
            try:
                httpd.public_bridge = public_signal.PublicBridge(log=log).start()
                log("手机信标：公共免费信令（MQTT 多节点自动切换 + 配对码派生密钥端到端加密）")
            except Exception as e:                              # noqa: BLE001
                log("公共免费信令启动失败（可改用自定义信标服务器）：%s" % e)
            bridge_url = "http://127.0.0.1:%d" % int(httpd.server_address[1])
        else:
            bridge_url = signal_custom_url
            log("手机信标：自定义信标服务器 %s" % bridge_url)
        if bridge_url:
            try:
                p2p = p2p_host.P2PHost(
                    int(httpd.server_address[1]), bridge_url,
                    lan=lan if (lan is not None and lan.enabled) else None,
                    pin=identity.pin or None,
                    identity=identity,
                    app_home=home, edge_path=os.environ.get("P2P_EDGE_PATH", ""), log=log)
                p2p.signal_mode = signal_mode
                p2p.custom_bridge_url = signal_custom_url if signal_mode == "custom" else ""
                p2p.extra_ice_servers = build_turn_ice_servers(state.config)
                httpd.p2p_host = p2p                     # type: ignore[attr-defined]
                status = p2p.start()
                log("手机 P2P 宿主已开启：配对码=%s（持久化）信标模式=%s 宿主页=%s"
                    % (status.get("code") or "-", signal_mode,
                       "已启动" if status.get("host_page_alive") else "未启动"))
                udp_status = status.get("udp_tunnel") or {}
                if udp_status.get("enabled"):
                    log("原生 UDP 穿透通道已开启：端口 %s 公钥指纹 %s"
                        % (udp_status.get("port") or "-",
                           udp_status.get("pubkey_fingerprint") or "-"))
            except Exception as e:                              # noqa: BLE001
                log("手机 P2P 宿主启动失败：%s" % e)
    warmer = None
    if thumb_warmer.env_enabled() and PIL_AVAILABLE:
        try:
            warm_widths = thumb_warmer.resolve_widths(state)
            warm_idle = thumb_warmer.resolve_idle_seconds()
            warmer = thumb_warmer.ThumbWarmer(
                state, build_thumbnail=build_thumbnail, cache_path_fn=thumb_cache_path,
                widths=warm_widths, idle_seconds=warm_idle, log=log)
            state.thumb_warmer = warmer          # type: ignore[attr-defined]
            warmer.start()
            log("WebP 缩略图后台预热已开启：宽度=%s 空闲阈值=%.1fs（仅空闲时温和生成缺失缓存，不改原图）"
                % ("/".join(str(w) for w in warm_widths), warm_idle))
        except Exception as e:                                  # noqa: BLE001
            warmer = None
            log("WebP 缩略图后台预热启动失败（不影响主服务）：%s" % e)
    try:
        while serve_thread.is_alive():
            serve_thread.join(timeout=0.5)
    except KeyboardInterrupt:
        pass
    finally:
        if warmer is not None:
            try:
                stopped = warmer.stop()
                log("WebP 缩略图后台预热已停止：生成 %d 张（%s）"
                    % (int(warmer.status().get("generated") or 0),
                       "已停止" if stopped else "线程未及时退出"))
            except Exception:                                   # noqa: BLE001
                pass
        p2p = getattr(httpd, "p2p_host", None)
        if p2p is not None:
            try:
                p2p.stop()
            except Exception:                                   # noqa: BLE001
                pass
        public_bridge = getattr(httpd, "public_bridge", None)
        if public_bridge is not None:
            try:
                public_bridge.stop()
            except Exception:                                   # noqa: BLE001
                pass
        try:
            httpd.shutdown()
        except Exception:                                       # noqa: BLE001
            pass
        httpd.server_close()
        log("服务已退出")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
