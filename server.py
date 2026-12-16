# -*- coding: utf-8 -*-
"""照片筛选器 · 本地 HTTP 服务（静态页 + JSON API + 流式原图 + 缩略图缓存）。


安全边界（每一轮验收都要复测）：
  - **默认只绑 127.0.0.1**（make_server 里硬校验，不监听 0.0.0.0）；显式 `--lan` /
    `PHOTO_SORTER_LAN=1` 时才由 lan_access 开启双栈 + 6 位 PIN 鉴权（远端 /api/* 需 Token）。
  - 静态资源：unquote 后 resolve()，必须仍在 web/ 内，否则 403（含 `..%2f` 变体）。
  - 图片 id：只在图库根内解析，盘符 / UNC / `..` / NTFS 数据流 / 非图片扩展名一律拒绝。
  - 写操作（POST）：必须带 `X-PhotoSorter: 1`，且 Origin（若有）必须同源，
    防别的网页用表单/脚本偷偷指挥本地服务删照片（/api/lan/auth 用 PIN + 限流保护）。
  - 请求体上限 2 MB；非 GET/HEAD/POST 一律 404。
"""
from __future__ import annotations

import argparse
import base64
import hashlib
import ipaddress
import json
import math
import mimetypes
import os
import re
import secrets
import shutil
import socket
import struct
import subprocess
import sys
import threading
import time
import urllib.error
import urllib.parse
import urllib.request
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from xml.sax.saxutils import escape as xml_escape

import autostart as autostart_mod
import config as config_mod
import lan_access
import library
import p2p_host
import paths
import public_beacon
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
MAX_BACKUP_UPLOAD = 512 * 1024 * 1024   # 手机备份单文件上限（流式写临时文件，不整包进内存）
MAX_BACKUP_JSON_UPLOAD = 32 * 1024 * 1024  # JSON base64 兼容上传体上限（给 WebView 前端旧路径用，防大包 OOM）
MAX_BACKUP_CHECK_ITEMS = 5000           # /api/backup/check 单次最多查询条数
MULTIPART_FIELD_LIMIT = 64 * 1024       # multipart 普通表单字段单值上限
REJECT_DRAIN_LIMIT = 256 * 1024         # 401/403 早拒关连接前最多排空 256KB 小请求体（防 Windows RST 10053）
def static_dir() -> Path:
    """静态资源目录：冻结运行时优先 PyInstaller 的 sys._MEIPASS/web。"""
    return paths.resource_root() / "web"


STATIC_DIR = static_dir()

# Item 108：手机版 APK 本地缓存 / 局域网直传（国内免梯子下载）
APK_FILENAME = "PhotoSorter-mobile.apk"
APK_GITHUB_URL = "https://github.com/kesvin1/photo-sorter/releases/latest"
APK_RELEASE_DOWNLOAD_URL = APK_GITHUB_URL + "/download/" + APK_FILENAME
APK_DOWNLOAD_PATH = "/api/apk/download"
APK_MAX_DOWNLOAD_BYTES = 50 * 1024 * 1024
APK_MAX_REDIRECTS = 5
APK_FETCH_TIMEOUT = 30.0
_APK_FETCH_LOCK = threading.Lock()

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


class _UploadTooLarge(Exception):
    """multipart 文件字段超过 MAX_BACKUP_UPLOAD。"""


class _MultipartError(ValueError):
    """multipart/form-data 结构非法。"""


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


# --------------------------------------------------------------------------- 手机版 APK 本地缓存 / 局域网直传（Item 108）
class ApkFetchError(Exception):
    """从 GitHub Release 下载 APK 失败（带 HTTP 状态码与中文提示）。"""

    def __init__(self, message, status=502):
        super().__init__(message)
        self.status = int(status)


def _resource_root() -> Path:
    """绿色打包资源根目录：优先 paths.resource_root()（PyInstaller _MEIPASS），旧分支回退项目根。"""
    fn = getattr(paths, "resource_root", None)
    if callable(fn):
        try:
            return Path(fn())
        except Exception:                                       # noqa: BLE001
            pass
    return Path(paths.PROJECT_ROOT)


def apk_search_paths(app_home=None) -> list[Path]:
    """本地 APK 查找顺序：app_home 缓存 → 资源根（绿色包）→ android/dist 源码构建产物。"""
    home = Path(app_home) if app_home is not None else paths.app_home()
    return [
        home / APK_FILENAME,
        _resource_root() / APK_FILENAME,
        Path(paths.PROJECT_ROOT) / "android" / "dist" / APK_FILENAME,
    ]


def find_mobile_apk(app_home=None, *, resource_root=None, source_root=None) -> Path | None:
    """按优先级返回第一个存在且非空的 PhotoSorter-mobile.apk。"""
    home = Path(app_home) if app_home is not None else paths.app_home()
    res_root = Path(resource_root) if resource_root is not None else _resource_root()
    src_dir = (Path(source_root) if source_root is not None
               else Path(paths.PROJECT_ROOT) / "android" / "dist")
    for candidate in (home / APK_FILENAME, res_root / APK_FILENAME, src_dir / APK_FILENAME):
        try:
            if candidate.is_file() and candidate.stat().st_size > 0:
                return candidate
        except OSError:
            continue
    return None


def _file_sha256(path) -> str:
    hasher = hashlib.sha256()
    with open(path, "rb") as fh:
        while True:
            chunk = fh.read(256 * 1024)
            if not chunk:
                break
            hasher.update(chunk)
    return hasher.hexdigest()


def apk_lan_download_urls(lan, port=None) -> list[str]:
    """--lan 模式下按候选优先级生成局域网 APK 下载 URL（局域网 IPv4 优先）。"""
    if lan is None or not getattr(lan, "enabled", False):
        return []
    fallback_port = int(port or getattr(lan, "port", 0) or 0)
    urls = []
    for item in list(getattr(lan, "addresses", None) or []):
        if not isinstance(item, dict):
            continue
        host = str(item.get("host") or "").strip()
        if not host:
            continue
        item_port = int(item.get("port") or fallback_port or 0)
        base = lan_access.format_direct_url(host, item_port)
        url = base.rstrip("/") + APK_DOWNLOAD_PATH
        if url not in urls:
            urls.append(url)
    return urls


def cleanup_tmp_backup_dir(app_home) -> int:
    """服务启动时清掉遗留的 tmp-backup 上传临时文件（上次崩溃/强杀残留）。"""
    tmp_dir = Path(app_home) / "tmp-backup"
    if not tmp_dir.is_dir():
        return 0
    try:
        entries = list(tmp_dir.iterdir())
    except OSError:
        return 0
    removed = 0
    for entry in entries:
        try:
            if entry.is_dir() and not entry.is_symlink():
                shutil.rmtree(entry, ignore_errors=True)
            else:
                entry.unlink()
            removed += 1
        except OSError:
            pass
    return removed


def sanitize_error_text(message) -> str:
    """对外错误脱敏：坏图 400 绝不透传 Pillow 异常里的本机绝对路径。"""
    text = str(message)
    if "图片损坏或无法解码" in text:
        return "图片损坏或无法解码（请确认文件完整且为受支持的图片格式）"
    return text


def _is_public_ip(ip) -> bool:
    if isinstance(ip, ipaddress.IPv6Address) and ip.ipv4_mapped is not None:
        ip = ip.ipv4_mapped
    return bool(ip.is_global and not (
        ip.is_private or ip.is_loopback or ip.is_link_local
        or ip.is_reserved or ip.is_multicast or ip.is_unspecified))


def _validate_apk_redirect_url(url, resolver=None) -> None:
    """校验下载重定向目标：只许 https 公网地址，禁止内网 / 回环 / link-local。"""
    text = str(url or "").strip()
    parsed = urllib.parse.urlsplit(text)
    if parsed.scheme.lower() != "https":
        raise ApkFetchError("下载重定向地址不是 https，已拒绝：%s" % text)
    host = (parsed.hostname or "").strip().lower()
    if not host:
        raise ApkFetchError("下载重定向地址缺少主机名，已拒绝")
    if host == "localhost" or host.endswith((
            ".local", ".localhost", ".internal", ".lan", ".home", ".corp")):
        raise ApkFetchError("下载被重定向到内网/本机地址，已拒绝：%s" % host)
    try:
        literal = ipaddress.ip_address(host)
    except ValueError:
        literal = None
    if literal is not None:
        if not _is_public_ip(literal):
            raise ApkFetchError("下载被重定向到内网/link-local 地址，已拒绝：%s" % host)
        return
    if "." not in host:
        raise ApkFetchError("下载重定向主机名不受信任，已拒绝：%s" % host)
    resolve = resolver or socket.getaddrinfo
    try:
        infos = resolve(host, parsed.port or 443, type=socket.SOCK_STREAM)
    except Exception as exc:                                    # noqa: BLE001
        raise ApkFetchError("无法解析下载主机名 %s，已拒绝该重定向" % host) from exc
    if not infos:
        raise ApkFetchError("下载主机名 %s 解析为空，已拒绝该重定向" % host)
    for info in infos:
        addr = str(info[4][0])
        if "%" in addr:
            addr = addr.split("%", 1)[0]
        try:
            ip = ipaddress.ip_address(addr)
        except ValueError:
            raise ApkFetchError("下载重定向地址解析异常，已拒绝：%s" % host)
        if not _is_public_ip(ip):
            raise ApkFetchError("下载被重定向到内网/link-local 地址，已拒绝：%s -> %s"
                                % (host, addr))


class _NoRedirectHandler(urllib.request.HTTPRedirectHandler):
    """不自动跟随跳转：由 fetch_mobile_apk 逐跳校验 Location 后再决定是否继续。"""

    def redirect_request(self, req, fp, code, msg, headers, newurl):
        return None


def _apk_download_opener():
    # 不传 ProxyHandler({})：沿用系统代理（Windows 注册表/环境变量），国内网络可经本机代理访问 GitHub
    return urllib.request.build_opener(_NoRedirectHandler())


def fetch_mobile_apk(app_home, *, opener=None, source_url=None, max_bytes=None,
                     timeout=APK_FETCH_TIMEOUT, resolver=None) -> dict:
    """从 GitHub Release 下载最新 APK 到 app_home 缓存：校验跳转/大小/PK 头后原子替换。"""
    home = Path(app_home)
    limit = int(max_bytes if max_bytes is not None else APK_MAX_DOWNLOAD_BYTES)
    url = str(source_url or APK_RELEASE_DOWNLOAD_URL)
    opener_obj = opener if opener is not None else _apk_download_opener()
    tmp_path = None
    try:
        home.mkdir(parents=True, exist_ok=True)
        tmp_path = home / (".%s.%s.download" % (APK_FILENAME, secrets.token_hex(6)))
        hasher = hashlib.sha256()
        size = 0
        with open(tmp_path, "wb") as out:
            current = url
            redirects = 0
            while True:
                req = urllib.request.Request(current, headers={
                    "User-Agent": "PhotoSorter/%s" % paths.APP_VERSION,
                    "Accept": "application/octet-stream, */*",
                    "Cache-Control": "no-store",
                })
                try:
                    resp = opener_obj.open(req, timeout=timeout)
                except urllib.error.HTTPError as exc:
                    code = int(getattr(exc, "code", 0) or 0)
                    loc = ""
                    try:
                        loc = exc.headers.get("Location") if exc.headers else ""
                    except Exception:                           # noqa: BLE001
                        loc = ""
                    try:
                        exc.close()
                    except Exception:                           # noqa: BLE001
                        pass
                    if code in (301, 302, 303, 307, 308) and loc:
                        if redirects >= APK_MAX_REDIRECTS:
                            raise ApkFetchError("下载跳转次数过多，已中止")
                        next_url = urllib.parse.urljoin(current, str(loc))
                        _validate_apk_redirect_url(next_url, resolver=resolver)
                        current = next_url
                        redirects += 1
                        continue
                    if code == 404:
                        raise ApkFetchError(
                            "官方 Release 暂未提供 %s（HTTP 404），请稍后重试或检查 GitHub Release"
                            % APK_FILENAME)
                    raise ApkFetchError("从 GitHub 下载安装包失败（HTTP %s）" % code)
                except ApkFetchError:
                    raise
                except urllib.error.URLError as exc:
                    raise ApkFetchError(
                        "无法连接 GitHub 下载安装包，请检查网络或代理后重试：%s"
                        % (exc.reason or exc))
                except (TimeoutError, socket.timeout):
                    raise ApkFetchError("从 GitHub 下载安装包超时，请检查网络后重试")
                except Exception as exc:                        # noqa: BLE001
                    raise ApkFetchError("从 GitHub 下载安装包失败：%s: %s"
                                        % (type(exc).__name__, exc))
                try:
                    with resp:
                        status = int(getattr(resp, "status", 0)
                                     or getattr(resp, "code", 0) or 200)
                        if status != 200:
                            raise ApkFetchError("从 GitHub 下载安装包失败（HTTP %s）" % status)
                        headers = getattr(resp, "headers", None)
                        clen = ""
                        try:
                            clen = headers.get("Content-Length") if headers else ""
                        except Exception:                       # noqa: BLE001
                            clen = ""
                        if clen:
                            try:
                                if int(str(clen).strip()) > limit:
                                    raise ApkFetchError(
                                        "安装包超过 %d MB 上限，已中止"
                                        % (limit // 1024 // 1024), 413)
                            except ValueError:
                                pass
                        while True:
                            chunk = resp.read(64 * 1024)
                            if not chunk:
                                break
                            size += len(chunk)
                            if size > limit:
                                raise ApkFetchError(
                                    "安装包超过 %d MB 上限，已中止"
                                    % (limit // 1024 // 1024), 413)
                            hasher.update(chunk)
                            out.write(chunk)
                except ApkFetchError:
                    raise
                except (TimeoutError, socket.timeout):
                    raise ApkFetchError("从 GitHub 下载安装包超时，请检查网络后重试")
                except urllib.error.URLError as exc:
                    raise ApkFetchError(
                        "无法连接 GitHub 下载安装包，请检查网络或代理后重试：%s"
                        % (exc.reason or exc))
                except Exception as exc:                        # noqa: BLE001
                    raise ApkFetchError("从 GitHub 下载安装包中断：%s: %s"
                                        % (type(exc).__name__, exc))
                break
        if size <= 0:
            raise ApkFetchError("下载到的安装包为空，已丢弃")
        with open(tmp_path, "rb") as fh:
            head = fh.read(4)
        if head[:2] != b"PK":
            raise ApkFetchError("下载到的文件不是有效的 APK/ZIP 安装包（缺少 PK 文件头），已丢弃")
        sha = hasher.hexdigest()
        os.replace(str(tmp_path), str(home / APK_FILENAME))
        tmp_path = None
        return {"ok": True, "size": int(size), "sha256": sha, "url": APK_DOWNLOAD_PATH}
    finally:
        if tmp_path is not None:
            try:
                if tmp_path.exists():
                    tmp_path.unlink()
            except OSError:
                pass


def reveal_in_explorer(path) -> None:
    """在系统文件管理器中打开并高亮选中指定文件（Windows 用 explorer.exe /select）。"""
    p = Path(path)
    if os.name == "nt":
        subprocess.Popen(["explorer.exe", "/select,", str(p)], close_fds=True)
    elif sys.platform == "darwin":
        subprocess.Popen(["open", "-R", str(p)], close_fds=True)
    else:
        subprocess.Popen(["xdg-open", str(p.parent)], close_fds=True)


# --------------------------------------------------------------------------- 状态
class AppState:
    """服务进程里的全部可变状态（配置、扫描缓存、撤回栈、心跳）。"""

    def __init__(self, config_path, app_home, log=None, load_last=True,
                 startup_manager=None):
        self.app_home = Path(app_home)
        self.config = config_mod.Config.load(config_path)
        # 开机自启管理器：测试可注入内存版；默认真实读写 HKCU Run
        self.startup_manager = startup_manager or autostart_mod.WindowsStartup()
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
                # 创建任何目录，停留在引导页让用户自选图库。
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
    def _sync_categories_from_disk(self, root=None) -> list[dict]:
        """把图库根下真实存在但尚未登记的一级文件夹自动补登记为一级分类并落盘。

        保留已有分类的顺序、快捷键、启用状态和 `__action:*` 动作槽位；绝不移动任何文件。
        只追加、不删除：目录被外部改名后旧分类槽保留，新目录按稳定顺序追加到末尾。
        无子文件夹的图库保持原样（全新空图库仍是 0 个分类，不恢复旧版 9 个预设）。
        """
        root = root if root is not None else self.root
        if root is None:
            return self.categories
        discovered = library.discover_top_categories(root, self.config.trash_dir_name)
        known = {
            str(c.get("folder") or "").casefold()
            for c in (self.categories or [])
            if c.get("folder")
            and not config_mod.is_action_target(c.get("folder"))
            and library.is_top_folder(c.get("folder"))
        }
        cats = [dict(c) for c in (self.categories or [])]
        added: list[str] = []
        for name in discovered:
            low = name.casefold()
            if low in known:
                continue
            cats.append({"hotkey": "", "name": name, "folder": name, "enabled": True})
            known.add(low)
            added.append(name)
        if added:
            self.categories = self.config.set_categories(root, cats)
            self.log("自动同步图库文件夹为一级分类：%s" % "、".join(added))
        return self.categories

    def _ensure_system_dirs(self, root) -> None:
        """打开/切换或重扫图库后立即确保 未分类 / 收藏夹 / 当前回收站 实体文件夹存在。"""
        if root is None:
            return
        try:
            created = library.ensure_system_dirs(root, self.config.trash_dir_name)
        except Exception as e:                              # noqa: BLE001
            self.warn("初始化图库系统文件夹失败：%s" % e)
            return
        if created:
            self.log("初始化图库系统文件夹：%s" % "、".join(created))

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
            self._ensure_system_dirs(root)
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
            self._sync_categories_from_disk(root)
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
        self._ensure_system_dirs(root)
        self.photos = library.scan(root, self.config.trash_dir_name)
        self._sync_categories_from_disk(root)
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
    def _cover_for_folder(self, folder, covers=None) -> dict | None:
        """计算某个图库（含子图库）的封面：人工指定优先；失效/缺失自动回退最新一张（mtime 倒序）。"""
        folder_text = str(folder or "").strip().replace("\\", "/").strip("/")
        if not folder_text:
            return None
        candidates = [p for p in self.photos if library.photo_in_folder(p.rel, folder_text)]
        if not candidates:
            return None
        if covers is None:
            covers = self.config.category_covers_for(self.root) if self.root else {}
        manual_rel = ""
        for key, value in (covers or {}).items():
            if str(key or "").strip().replace("\\", "/").strip("/").casefold() == folder_text.casefold():
                manual_rel = str(value or "").strip().replace("\\", "/")
                break
        if manual_rel:
            for photo in candidates:
                if photo.rel.casefold() == manual_rel.casefold():
                    return {**photo.to_dict(), "manual": True, "source": "manual"}
        latest = min(candidates, key=lambda ph: (-ph.mtime, ph.rel))
        return {**latest.to_dict(), "manual": False, "source": "latest"}

    def set_category_cover(self, folder="", photo_id="", rel="", category="") -> dict:
        """设置图库/分类卡片的封面照片（持久化；照片必须在目标一级图库内，否则报错）。"""
        with self.lock:
            root = self.require_root()
            photo_ref = str(photo_id or "").strip()
            rel_text = str(rel or "").strip().replace("\\", "/")
            if not rel_text and photo_ref and ("/" in photo_ref or "\\" in photo_ref):
                rel_text = photo_ref.replace("\\", "/")
                photo_ref = ""
            target = str(folder or category or "").strip().replace("\\", "/").strip("/")
            if photo_ref:
                try:
                    src = library.decode_photo_id(photo_ref, root)
                except (library.InvalidPathError, library.PhotoSorterError) as exc:
                    raise ApiError("封面照片无效：%s" % exc, 400)
                photo_rel = library.rel_posix(src, root)
            elif rel_text:
                # 兼容只给文件名（相对当前分类目录）的调用
                candidates_rel = [rel_text]
                if target and "/" not in rel_text:
                    candidates_rel.insert(0, target + "/" + rel_text)
                src = None
                last_err = None
                for cand in candidates_rel:
                    try:
                        src = library.resolve_rel(root, cand)
                        photo_rel = library.rel_posix(src, root)
                        break
                    except (library.InvalidPathError, library.PhotoSorterError) as exc:
                        last_err = exc
                if src is None:
                    raise ApiError("封面照片无效：%s" % (last_err or rel_text), 400)
            else:
                raise ApiError("缺少封面照片", 400)
            trash_name = str(self.config.trash_dir_name or library.DEFAULT_TRASH_DIR)
            top_from_photo = library.top_folder_of(photo_rel)
            if top_from_photo.casefold() == trash_name.casefold():
                raise ApiError("回收站里的照片不能设为封面", 400)
            requested = target or top_from_photo
            top_name = library.top_folder_of(requested)
            regular_tops = [
                c for c in self.categories
                if not config_mod.is_action_target(c.get("folder"))
                and library.is_top_folder(c.get("folder"))
                and str(c.get("folder") or "").strip().strip("/").casefold()
                    not in (library.FAVORITES_DIR.casefold(), library.UNCLASSIFIED_DIR.casefold())
            ]
            match = next((c for c in regular_tops
                          if str(c.get("folder") or "").casefold() == top_name.casefold()), None)
            if match is None:
                raise ApiError("没有这个图库分类：%s" % requested, 404)
            folder_final = str(match.get("folder") or top_name)
            photo = next((p for p in self.photos if p.rel.casefold() == photo_rel.casefold()), None)
            if photo is None:
                raise ApiError("封面照片不在当前图库中：%s" % photo_rel, 404)
            if not library.photo_in_folder(photo.rel, folder_final):
                raise ApiError("这张照片不在图库「%s」内，不能设为它的封面" % folder_final, 400)
            self.config.set_category_cover(root, folder_final, photo.rel)
            cover = self._cover_for_folder(folder_final)
            return {"category": folder_final, "folder": folder_final,
                    "photo": photo.rel, "cover": cover}

    def counts(self) -> dict:
        # 内置动作快捷键（__action:trash / __action:favorite）不是分类目录，不计入分类统计
        regular = [c for c in self.categories
                   if not config_mod.is_action_target(c.get("folder"))]
        counts = library.library_counts(self.photos, regular, self._safe_trash_count())
        covers = self.config.category_covers_for(self.root) if self.root else {}
        for entry in counts.get("categories") or []:
            entry["cover"] = self._cover_for_folder(entry.get("folder") or "", covers)
        return counts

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
                # 完整分类配置（含 __action:trash / __action:favorite 动作槽位）：前端设置页与
                # 分拣页靠这里读回动作快捷键绑定；counts.categories 仍只统计真实分类目录。
                "categories": [dict(c) for c in self.categories],
                "media_counts": media_counts,
                "default_library": str(paths.default_library()),
                "settings": self.config.settings(),
                "mobile_quick_buttons": self.config.mobile_quick_buttons,
                "paths": {
                    "config": str(self.config.path),
                    "logs": str(paths.log_dir(self.app_home)),
                    "thumbs": str(paths.thumb_dir(self.app_home)),
                    "trash": trash_dir,
                },
                "undo_depth": self.undo.depth(),
                "trash_expired": self._trash_expired(),
                "classify_resume": self.classify_resume(),
                "startup": self.startup_status(),
                "page_last_ping": self.page_ping,
                "thumbnails": PIL_AVAILABLE,
                "video_thumbnails": bool(PIL_AVAILABLE and os.name == "nt"),
                "scan_error": self.scan_error,
                "trash_error": self.trash_error,
                "warnings": list(self.warnings),
                "started_at": self.started_at,
                "now": time.time(),
            }

    # ------------------------------------------------------------ 分类断点 / 启动项
    def classify_resume(self) -> dict:
        """当前图库上次分类断点：{"rel": ..., "id": ...}，没有则空字典。"""
        with self.lock:
            if self.root is None:
                return {}
            try:
                bp = self.config.get_breakpoint(self.root)
            except Exception:                                   # noqa: BLE001
                return {}
            rel = str(bp.get("rel") or "").strip()
            if not rel:
                return {}
            return {"rel": rel, "id": library.photo_id(rel)}

    def set_classify_progress(self, payload) -> dict:
        """记录/重置当前图库的分类断点（POST /api/classify/progress）。"""
        if not isinstance(payload, dict):
            raise ApiError("请求体必须是 JSON 对象")
        with self.lock:
            root = self.require_root()
            if payload.get("reset") is True or str(payload.get("action") or "") == "reset":
                self.config.clear_breakpoint(root)
                return {"classify_resume": {}, "reset": True}
            token = str(payload.get("id") or "").strip()
            rel = str(payload.get("rel") or "").strip().replace("\\", "/")
            if token and not rel:
                try:
                    src = library.decode_photo_id(token, root)
                    rel = library.rel_posix(src, root)
                except Exception as e:                          # noqa: BLE001
                    raise ApiError("分类断点定位失败：%s" % e, 400)
            if not rel:
                self.config.clear_breakpoint(root)
                return {"classify_resume": {}, "reset": True}
            try:
                saved = self.config.set_breakpoint(root, rel)
            except config_mod.ConfigError as e:
                raise ApiError(str(e), 400)
            return {"classify_resume": {"rel": saved["rel"],
                                        "id": library.photo_id(saved["rel"])}}

    def startup_status(self) -> dict:
        background = bool(self.config.get("background_startup", False))
        try:
            return self.startup_manager.status(background=background)
        except Exception as e:                                  # noqa: BLE001
            return {"supported": False, "enabled": False, "background": background,
                    "value_name": autostart_mod.VALUE_NAME,
                    "key": "HKCU\\" + autostart_mod.RUN_KEY,
                    "method": "registry-run", "error": str(e)}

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
            resume = self.classify_resume()
            if resume:
                resume_kind = library.normalize_media_filter(media)
                filtered = library.filter_media(all_unclassified, resume_kind)
                idx = next((i for i, p in enumerate(filtered) if p.rel == resume["rel"]), -1)
                page["resume"] = {"rel": resume["rel"], "id": resume["id"], "index": idx}
            else:
                page["resume"] = {}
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
        """归类目标：快捷键槽位、任意分类/子图库路径、系统实体库（未分类/收藏夹）与内置动作目标（未分类/收藏夹/回收站/跳过）。"""
        text = str(target or "").strip()
        if text:
            if config_mod.looks_like_action_target(text):
                try:
                    action = config_mod.validate_action_target(text)
                except library.InvalidNameError as e:
                    raise ApiError(str(e), 400)
                return {
                    "id": "",
                    "hotkey": "",
                    "name": config_mod.ACTION_DEFAULT_NAMES[action],
                    "folder": action,
                    "enabled": True,
                    "is_top": True,
                    "action": action,
                    "system": True,
                    "pinned": True,
                }
            if config_mod.is_system_folder(text):
                folder = config_mod.canonical_system_folder(text)
                slot = library.category_by_folder(self.categories, folder)
                return {
                    "id": slot.get("id") if slot else "",
                    "hotkey": slot.get("hotkey") if slot else "",
                    "name": folder,
                    "folder": folder,
                    "enabled": True,
                    "is_top": True,
                    "system": True,
                    "pinned": True,
                }
            folder = library.validate_target_path(text, self.config.trash_dir_name)
            top = library.top_folder_of(folder).casefold()
            tops = {str(c.get("folder") or "").casefold()
                    for c in self.categories
                    if library.is_top_folder(c.get("folder"))
                    and not config_mod.is_action_target(c.get("folder"))}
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
        if config_mod.is_action_target(cat.get("folder")):
            out = dict(cat)
            out["action"] = cat["folder"]
            out["system"] = True
            out["pinned"] = True
            return out
        if config_mod.is_system_folder(cat.get("folder")):
            out = dict(cat)
            out["system"] = True
            out["pinned"] = True
            return out
        return cat

    def classify(self, token, hotkey, mode="move", target="") -> dict:
        mode = str(mode or "move").strip() or "move"
        if mode not in ("move", "copy"):
            raise ApiError("归类方式只能是 move（移动）或 copy（复制）")
        with self.lock:
            root = self.require_root()
            cat = self._classify_target(hotkey, target)
            action = str(cat.get("action") or "")
            if action == config_mod.ACTION_SKIP:
                # 跳过：只跳到下一张，不移动/不修改原文件；同时记录分类断点
                src = library.decode_photo_id(token, root)
                rel = library.rel_posix(src, root)
                self._guard_not_trash(rel)
                try:
                    self.config.set_breakpoint(root, rel)
                except config_mod.ConfigError:
                    pass
                return {"action": action, "skipped": [{"id": library.photo_id(rel),
                                                        "rel": rel}],
                        "errors": [], "mode": mode,
                        "category": cat.get("name") or "跳过"}
            if action == config_mod.ACTION_UNCLASSIFIED:
                cat = {"id": "", "hotkey": cat.get("hotkey") or "",
                       "name": library.UNCLASSIFIED_DIR,
                       "folder": library.UNCLASSIFIED_DIR, "enabled": True,
                       "system": True, "pinned": True}
                action = ""
            if action == config_mod.ACTION_TRASH:
                # 删除动作 = 移入内置回收站，走与 /api/trash 相同的可撤回记录
                src = library.decode_photo_id(token, root)
                rel = library.rel_posix(src, root)
                self._guard_not_trash(rel)
                item = self.trash().add(src)
                self._remove_from_cache(rel)
                self.undo.push({"kind": "trash", "items": [
                    {"id": item["id"], "original_rel": item["original_rel"]}]})
                return {"action": action, "trashed": [item], "errors": [],
                        "mode": "move", "category": cat.get("name") or ""}
            if action == config_mod.ACTION_FAVORITE:
                # 收藏夹动作 = 复制一份进固定「收藏夹」，原照片保留；走 copy_batch 可撤回
                src = library.decode_photo_id(token, root)
                rel = library.rel_posix(src, root)
                self._guard_not_trash(rel)
                result = library.copy_to_favorites(root, rel)
                self._add_to_cache(result["dest_rel"])
                if result.get("already"):
                    # Item 113：已是同一份收藏副本 → 不再压撤回记录（否则撤回会误删原有副本）
                    return {"action": action, "copied": [], "already": [result], "errors": [],
                            "mode": "copy", "category": cat.get("name") or library.FAVORITES_DIR}
                self.undo.push({
                    "kind": "copy_batch",
                    "category": library.FAVORITES_DIR,
                    "hotkey": cat.get("hotkey") or "",
                    "items": [{"src_rel": result["src_rel"], "dest_rel": result["dest_rel"],
                               "size": result.get("size"), "mtime_ns": result.get("mtime_ns")}],
                })
                return {"action": action, "copied": [result], "already": [], "errors": [],
                        "mode": "copy", "category": cat.get("name") or library.FAVORITES_DIR}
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
            action = str(cat.get("action") or "")
            if action == config_mod.ACTION_SKIP:
                skipped, errors = [], []
                for token in tokens:
                    try:
                        src = library.decode_photo_id(token, root)
                        rel = library.rel_posix(src, root)
                        self._guard_not_trash(rel)
                        skipped.append({"id": library.photo_id(rel), "rel": rel})
                    except Exception as e:                      # noqa: BLE001
                        errors.append(str(e))
                if not skipped:
                    raise ApiError("批量跳过失败：%s" % ("；".join(errors) or "未知原因"), 400)
                try:
                    self.config.set_breakpoint(root, skipped[-1]["rel"])
                except config_mod.ConfigError:
                    pass
                return {"action": action, "skipped": skipped, "errors": errors,
                        "moved": [], "category": cat, "mode": mode}
            if action == config_mod.ACTION_UNCLASSIFIED:
                cat = {"id": "", "hotkey": cat.get("hotkey") or "",
                       "name": library.UNCLASSIFIED_DIR,
                       "folder": library.UNCLASSIFIED_DIR, "enabled": True,
                       "system": True, "pinned": True}
                action = ""
            if action == config_mod.ACTION_TRASH:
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
                    except Exception as e:                      # noqa: BLE001
                        errors.append(str(e))
                if not items:
                    raise ApiError("批量移入回收站失败：%s" % ("；".join(errors) or "未知原因"), 400)
                self.undo.push({"kind": "trash", "items": [
                    {"id": it["id"], "original_rel": it["original_rel"]} for it in items]})
                return {"action": action, "trashed": items, "errors": errors,
                        "moved": [], "category": cat, "mode": "move"}
            if action == config_mod.ACTION_FAVORITE:
                copied, already, errors = [], [], []
                for token in tokens:
                    try:
                        src = library.decode_photo_id(token, root)
                        rel = library.rel_posix(src, root)
                        self._guard_not_trash(rel)
                        result = library.copy_to_favorites(root, rel)
                        self._add_to_cache(result["dest_rel"])
                        if result.get("already"):
                            already.append(result)
                        else:
                            copied.append(result)
                    except Exception as e:                      # noqa: BLE001
                        errors.append(str(e))
                if not copied and not already:
                    raise ApiError("批量收藏失败：%s" % ("；".join(errors) or "未知原因"), 400)
                if copied:
                    self.undo.push({
                        "kind": "copy_batch",
                        "category": library.FAVORITES_DIR,
                        "hotkey": cat.get("hotkey") or "",
                        "items": [{"src_rel": c["src_rel"], "dest_rel": c["dest_rel"],
                                   "size": c.get("size"), "mtime_ns": c.get("mtime_ns")}
                                  for c in copied],
                    })
                return {"action": action, "copied": copied, "already": already, "errors": errors,
                        "moved": [], "category": cat, "mode": "copy"}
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
        """收藏 = 复制一份到固定 `收藏夹`，原照片保留原地；整批一条 copy 撤回记录。

        Item 113：已有同一份逐字节副本时不再重复复制（返回 already 列表），避免生成 `xxx (2).jpg`。
        """
        if not isinstance(tokens, list) or not tokens:
            raise ApiError("没有指定要收藏的图片")
        if len(tokens) > 200:
            raise ApiError("一次最多处理 200 张")
        with self.lock:
            root = self.require_root()
            copied, already, errors = [], [], []
            for token in tokens:
                try:
                    src = library.decode_photo_id(token, root)
                    rel = library.rel_posix(src, root)
                    self._guard_not_trash(rel)
                    result = library.copy_to_favorites(root, rel)
                    self._add_to_cache(result["dest_rel"])
                    if result.get("already"):
                        already.append(result)
                    else:
                        copied.append(result)
                except Exception as e:                          # noqa: BLE001
                    errors.append(str(e))
            if not copied and not already:
                raise ApiError("收藏失败：%s" % ("；".join(errors) or "未知原因"), 400)
            if copied:
                self.undo.push({
                    "kind": "copy_batch",
                    "category": library.FAVORITES_DIR,
                    "hotkey": "",
                    "items": [{"src_rel": c["src_rel"], "dest_rel": c["dest_rel"],
                               "size": c.get("size"), "mtime_ns": c.get("mtime_ns")}
                              for c in copied],
                })
            return {"copied": copied, "already": already, "errors": errors,
                    "folder": library.FAVORITES_DIR}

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
            try:
                self.ledger().rename_path(rel, result["rel"], file_name=result["name"])
            except Exception as e:                              # noqa: BLE001
                self.warn("重命名后同步元数据账本失败（下次扫描会自动修正）：%s" % e)
            try:
                self.config.remap_photo_paths(root, rel, result["rel"])
            except Exception as e:                              # noqa: BLE001
                self.warn("重命名后同步封面/分类断点失败：%s" % e)
            photo = next((p.to_dict() for p in self.photos if p.rel == result["rel"]), None)
            return {"renamed": result, "photo": photo}

    def photo_info(self, token) -> dict:
        """照片「ⓘ 具体信息」：文件名/路径/大小/分辨率/拍摄时间/相机/地点/来源等（带兜底值）。"""
        with self.lock:
            root = self.require_root()
            src = library.decode_photo_id(token, root)
            rel = library.rel_posix(src, root)
            self._guard_not_trash(rel)
            try:
                st = src.stat()
                size = int(st.st_size)
                mtime = float(st.st_mtime)
            except OSError as e:
                raise ApiError("照片信息读取失败：%s" % e, 404)
            meta = None
            try:
                meta = self.ledger().get_by_rel(rel)
            except Exception:                                   # noqa: BLE001
                meta = None
            if not meta:
                try:
                    built = library.build_photo_metadata(
                        src, file_name=src.name, file_size=size, mtime=mtime,
                        source_fallback=library.source_fallback_from_rel(rel))
                    meta = {
                        "taken_at": built["taken_at"],
                        "taken_at_ts": built["taken_at_ts"],
                        "location": built["location"],
                        "camera": built["camera"],
                        "source": built["source"],
                        "sha256": "",
                    }
                except Exception:                               # noqa: BLE001
                    meta = {}
            width, height = library.media_dimensions(src)
            resolution = ("%d × %d" % (width, height)) if (width and height) else "未知"
            media_type = library.media_type_for(src.name) or "image"
            name = src.name
            return {
                "ok": True,
                "photo": {
                    "id": library.photo_id(rel),
                    "rel": rel,
                    "name": name,
                    "path": str(src),
                    "folder": str(src.parent),
                    "size": size,
                    "mtime": mtime,
                    "modified_at": time.strftime("%Y-%m-%d %H:%M:%S", time.localtime(mtime)),
                    "media_type": media_type,
                    "width": width,
                    "height": height,
                    "resolution": resolution,
                    "taken_at": (meta or {}).get("taken_at") or time.strftime(
                        "%Y-%m-%d %H:%M:%S", time.localtime(mtime)),
                    "camera": (meta or {}).get("camera") or library.META_DEFAULT_CAMERA,
                    "location": (meta or {}).get("location") or library.META_DEFAULT_LOCATION,
                    "source": (meta or {}).get("source") or library.META_DEFAULT_SOURCE,
                    "sha256": (meta or {}).get("sha256") or "",
                },
            }

    def reveal_photo(self, token) -> dict:
        """校验照片严格位于当前图库目录内后，在资源管理器中高亮选中（仅本机回环接口调用）。"""
        with self.lock:
            root = self.require_root()
            text = str(token or "").strip()
            if not text:
                raise ApiError("缺少照片 id", 400)
            try:
                src = library.decode_photo_id(text, root)
            except library.InvalidPathError as e:
                if "不存在" in str(e):
                    raise ApiError("照片不存在：%s" % e, 404)
                raise ApiError("照片路径不在当前图库内或非法：%s" % e, 403)
            except library.PhotoSorterError as e:
                raise ApiError("照片不存在：%s" % e, 404)
            rel = library.rel_posix(src, root)
            self._guard_not_trash(rel)
            try:
                resolved = src.resolve()
                root_resolved = Path(root).resolve()
            except OSError as e:
                raise ApiError("照片路径无法解析：%s" % e, 404)
            if not library.is_within(resolved, root_resolved):
                raise ApiError("照片不在当前图库目录内", 403)
            if not resolved.is_file():
                raise ApiError("照片文件不存在", 404)
            try:
                reveal_in_explorer(resolved)
            except OSError as e:
                raise ApiError("无法在资源管理器中打开：%s" % e, 500)
            return {"ok": True, "rel": rel, "name": resolved.name}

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
                        cats, changed = config_mod.remap_slot_prefix(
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

    def _guard_system_delete(self, folder, name="") -> None:
        """三大系统库（未分类/收藏夹/回收站）及其动作快捷方式不可删除。"""
        text = str(folder or "").strip().replace("\\", "/").strip("/")
        top = text.split("/", 1)[0] if text else ""
        if (config_mod.is_system_folder(text) or config_mod.is_system_folder(top)
                or config_mod.is_action_target(text)
                or top.casefold() == self.config.trash_dir_name.casefold()
                or top.casefold() == library.DEFAULT_TRASH_DIR.casefold()):
            raise ApiError("系统图库「%s」不可删除（只能解绑快捷键，文件夹和照片永远保留）"
                           % (str(name or top or text).strip() or text), 403)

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
            cats, cat = config_mod.add_category(self.categories, name,
                                                self.config.trash_dir_name, hotkey=hotkey)
            if self.root is not None and not config_mod.is_action_target(cat["folder"]):
                library.ensure_target_dir(self.root, cat["folder"], self.config.trash_dir_name)
            self._persist_categories(cats)
            return {"category": cat, "categories": self.categories}

    def rename_category(self, key, name) -> dict:
        """右键重命名分类：同步改分类名与（自动跟随的）文件夹名，防重名合并。"""
        with self.lock:
            root = self.require_root()
            cats, detail = config_mod.rename_category(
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

        用户红线：分类里的照片只能移动（回未分类 / 进内置回收站），绝不静默物理删除。
        子图库快捷槽走这里时只删槽位，绝不删目录（目录删除走 /api/subalbum/delete）。
        """
        with self.lock:
            cat = library.find_category(self.categories, key)
            if cat is None or not str(cat.get("name") or "").strip():
                raise ApiError("分类 %s 不存在" % (str(key).strip() or "?"), 404)
            self._guard_system_delete(cat.get("folder"), cat.get("name"))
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
            if config_mod.is_action_target(cat.get("folder")):
                # 内置动作快捷键：只移除配置里的动作槽位，绝不碰磁盘/照片
                detail["slot_only"] = True
                detail["action"] = cat["folder"]
                cats, removed = config_mod.remove_category(
                    self.categories, cat.get("id") or key,
                    self.config.trash_dir_name)
                detail["category"] = removed
                self._persist_categories(cats)
                return {"deleted": detail, "moved_count": 0, "trashed_count": 0,
                        "categories": self.categories}
            if not library.is_top_folder(cat["folder"]):
                # 子图库快捷槽：只解除快捷键绑定，目录与照片原样保留。
                detail["slot_only"] = True
                cats, removed = config_mod.remove_category(
                    self.categories, cat.get("id") or key,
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
            cats, dropped = config_mod.drop_slots_under(self.categories, cat["folder"],
                                                     self.config.trash_dir_name)
            detail["slots_dropped"] = [c["hotkey"] + ":" + c["folder"] for c in dropped]
            if not any(str(c.get("id")) == str(cat.get("id")) for c in dropped):
                cats, removed = config_mod.remove_category(cats, cat.get("id") or key,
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

    def save_categories(self, raw) -> list[dict]:
        cats = config_mod.normalize_categories(raw, self.config.trash_dir_name)
        tops = {str(c.get("folder") or "").casefold()
                for c in cats
                if library.is_top_folder(c.get("folder"))
                and not config_mod.is_action_target(c.get("folder"))}
        for c in cats:
            folder = str(c.get("folder") or "")
            if config_mod.is_action_target(folder):
                continue
            if not library.is_top_folder(folder) \
                    and library.top_folder_of(folder).casefold() not in tops:
                raise ApiError("子图库目标必须先有顶级分类：%s" % folder, 400)
        with self.lock:
            return self._persist_categories(cats)

    def set_mobile_quick_buttons(self, raw) -> list[dict]:
        """校验并持久化手机端 5 个快捷分类按钮（最多 5 项，全局配置）。"""
        with self.lock:
            try:
                return self.config.set_mobile_quick_buttons(raw)
            except config_mod.ConfigError as e:
                raise ApiError(str(e), 400)

    def _action_targets_payload(self) -> list[dict]:
        """内置动作快捷键槽位（供 /api/targets 展示/保留，非图库目录）。"""
        out = []
        for c in self.categories:
            folder = str(c.get("folder") or "")
            if not config_mod.is_action_target(folder):
                continue
            out.append({
                "path": folder,
                "name": c.get("name") or config_mod.ACTION_DEFAULT_NAMES.get(folder, folder),
                "depth": 1,
                "is_top": True,
                "hotkey": c.get("hotkey") or "",
                "slot_id": c.get("id") or "",
                "count": 0,
                "action": True,
                "enabled": bool(c.get("enabled", True)),
            })
        return out

    def remove_slot(self, key) -> dict:
        """只删除一个快捷槽（不动目录/照片）；子图库槽位删除走这里。"""
        with self.lock:
            cat = library.find_category(self.categories, key)
            if cat is not None:
                self._guard_system_delete(cat.get("folder"), cat.get("name"))
            cats, removed = config_mod.remove_category(self.categories, key,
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
                if library.is_top_folder(c.get("folder")) and c.get("enabled")
                and not config_mod.is_action_target(c.get("folder"))}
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
            cats, changed = config_mod.remap_slot_prefix(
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
            self._guard_system_delete(rel)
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

            cats, dropped = config_mod.drop_slots_under(self.categories, rel,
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
            regular = [c for c in self.categories
                       if not config_mod.is_action_target(c.get("folder"))]
            data = dict(library.targets_tree(root, regular, self.photos,
                                             self.config.trash_dir_name))
            actions = self._action_targets_payload()
            action_by_folder = {}
            for item in actions:
                action_by_folder[str(item.get("path") or "")] = item
            counts = self.counts()
            def _hotkey_of(action_path):
                hit = action_by_folder.get(action_path) or {}
                return {"hotkey": hit.get("hotkey") or "",
                        "slot_id": hit.get("slot_id") or ""}
            pinned = [
                {
                    "path": library.UNCLASSIFIED_DIR,
                    "name": library.UNCLASSIFIED_DIR,
                    "depth": 1, "is_top": True, "count": counts.get("unclassified", 0),
                    "system": True, "pinned": True, "kind": "unclassified",
                    "action": False, "enabled": True,
                    **_hotkey_of(config_mod.ACTION_UNCLASSIFIED),
                },
                {
                    "path": library.FAVORITES_DIR,
                    "name": library.FAVORITES_DIR,
                    "depth": 1, "is_top": True, "count": counts.get("favorites", 0),
                    "system": True, "pinned": True, "kind": "favorites",
                    "action": False, "enabled": True,
                    "hotkey": "", "slot_id": "",
                },
                {
                    "path": config_mod.ACTION_TRASH,
                    "name": "回收站",
                    "depth": 1, "is_top": True, "count": counts.get("trash", 0),
                    "system": True, "pinned": True, "kind": "trash",
                    "action": True, "enabled": True,
                    **_hotkey_of(config_mod.ACTION_TRASH),
                },
                {
                    "path": config_mod.ACTION_SKIP,
                    "name": "跳过",
                    "depth": 1, "is_top": True, "count": 0,
                    "system": True, "pinned": True, "kind": "skip",
                    "action": True, "enabled": True,
                    **_hotkey_of(config_mod.ACTION_SKIP),
                },
            ]
            data["targets"] = pinned + list(data.get("targets") or [])
            data["actions"] = actions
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

        用户要求点分类先进普通文件夹浏览视图，绝不因为目录不存在就跳去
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
                        cats, changed = config_mod.remap_slot_prefix(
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
            self._guard_system_delete(rel)
            path = self._dir_path(rel)
            if library.is_top_folder(path):
                cat = library.category_by_folder(self.categories, path)
                if cat is None:
                    raise ApiError("找不到这个图库：%s" % path, 404)
                return self.delete_category(cat.get("id") or cat["hotkey"], mode)
            return self.delete_subalbum(path, mode)

    # ------------------------------------------------------------ 投喂图库（两条入口：进未分类 / 导入成图库）
    def _existing_ledger_hashes(self) -> set:
        """先懒补扫元数据账本，再取当前图库全部已入账 SHA-256 供投喂去重。"""
        try:
            self._ensure_meta_index()
        except Exception as e:                                  # noqa: BLE001
            self.warn("补扫元数据账本失败（去重集可能不完整）：%s" % e)
        try:
            return self.ledger().all_hashes()
        except Exception as e:                                  # noqa: BLE001
            self.warn("读取元数据账本哈希失败：%s" % e)
            return set()

    def feed(self, paths_list, keep_structure=False) -> dict:
        if not isinstance(paths_list, list):
            raise ApiError("paths 必须是路径数组")
        if len(paths_list) > 500:
            raise ApiError("一次最多投喂 500 个路径")
        with self.lock:
            root = self.require_root()
            existing = self._existing_ledger_hashes()
            result = library.feed_paths(root, paths_list,
                                        keep_structure=bool(keep_structure),
                                        trash_dir_name=self.config.trash_dir_name,
                                        dedupe=True, existing_hashes=existing)
            result["total"] = self._rescan()
            try:
                self._ensure_meta_index()
            except Exception as e:                              # noqa: BLE001
                self.warn("投喂后元数据入账失败（不影响落盘）：%s" % e)
            result["counts"] = self.counts()
            result["mode"] = "unclassified"
            return result

    def import_folders_as_gallery(self, paths_list) -> dict:
        """🗂️ 导入文件夹成图库：直接复制到图库根目录保留层级，立即同步成一级/多级图库。"""
        if not isinstance(paths_list, list):
            raise ApiError("paths 必须是文件夹路径数组")
        if len(paths_list) > 500:
            raise ApiError("一次最多导入 500 个文件夹")
        with self.lock:
            root = self.require_root()
            existing = self._existing_ledger_hashes()
            before = {str(c.get("folder") or "") for c in self.categories}
            result = library.import_folders_as_gallery(
                root, paths_list, trash_dir_name=self.config.trash_dir_name,
                existing_hashes=existing)
            result["total"] = self._rescan()
            self._sync_categories_from_disk(root)
            after = [str(c.get("folder") or "") for c in self.categories]
            result["categories_added"] = [f for f in after if f and f not in before]
            try:
                self._ensure_meta_index()
            except Exception as e:                              # noqa: BLE001
                self.warn("导入图库后元数据入账失败（不影响落盘）：%s" % e)
            result["categories"] = [str(c.get("folder") or "") for c in self.categories
                                    if library.is_top_folder(c.get("folder"))]
            result["targets"] = self.targets()
            result["counts"] = self.counts()
            result["mode"] = "gallery"
            return result

    def _import_target_rel(self, target) -> str:
        """解析直接导入目标图库：未分类 / 收藏夹 / 已配置分类（含多级子图库）下的相对路径。"""
        text = str(target or "").strip().replace("\\", "/").strip("/")
        if not text:
            return library.UNCLASSIFIED_DIR
        if config_mod.is_system_folder(text):
            return config_mod.canonical_system_folder(text)
        folder = library.validate_target_path(text, self.config.trash_dir_name)
        top = library.top_folder_of(folder).casefold()
        tops = {str(c.get("folder") or "").casefold() for c in self.categories
                if library.is_top_folder(c.get("folder"))
                and not config_mod.is_action_target(c.get("folder"))}
        if top not in tops:
            raise ApiError("目标图库不存在：%s" % folder, 404)
        return folder

    def feed_upload(self, temp_path, name, mtime=None, rel_dirs=(), refresh=True,
                    target="", source="", gallery=False) -> dict:
        """浏览器拖拽/选择上传的单个文件：进未分类 / 直投指定图库 / 导入文件夹成图库（均 SHA-256 去重 + 元数据入账）。"""
        with self.lock:
            root = self.require_root()
            rel_parts = tuple(str(p).strip() for p in (rel_dirs or ()) if str(p).strip())
            if gallery:
                if not rel_parts:
                    raise ApiError("导入文件夹成图库需要保留文件夹层级（顶层文件夹/子目录）", 400)
                rel_path = library.validate_target_path(
                    "/".join(rel_parts), self.config.trash_dir_name)
                parts = rel_path.split("/")
                target_rel = parts[0]
                rel_parts = tuple(parts[1:])
                target_explicit = True
                gallery_import = True
            else:
                target_explicit = bool(str(target or "").strip())
                target_rel = self._import_target_rel(target)
                gallery_import = False
            sha = library.compute_file_sha256(temp_path)
            try:
                self._ensure_meta_index()
            except Exception:                                   # noqa: BLE001
                pass
            existing = self.ledger().get(sha) if sha else None
            if existing is not None:
                payload = {
                    "ok": True, "duplicate": True, "skipped": True, "sha256": sha,
                    "target": target_rel, "gallery": bool(gallery_import),
                    "rel": str(existing.get("rel_path") or ""),
                    "dest_rel": str(existing.get("rel_path") or ""),
                    "name": str(existing.get("file_name") or ""),
                    "media_type": library.media_type_for(
                        str(existing.get("file_name") or name)),
                    "message": "检测到相同内容（SHA-256 重复），已跳过",
                }
                if refresh:
                    payload["total"] = len(self.photos)
                    payload["counts"] = self.counts()
                return payload
            result = library.ingest_file(root, temp_path, target_rel,
                                         rel_parts,
                                         self.config.trash_dir_name, verify=True,
                                         mtime=mtime, dest_name=name)
            rel = str(result["dest_rel"])
            final_path = root / Path(*rel.split("/"))
            try:
                st = final_path.stat()
                actual_size = int(st.st_size)
                actual_mtime = float(st.st_mtime)
            except OSError as e:
                raise ApiError("上传文件落盘后读不到：%s" % e, 500)
            source_hint = library.clean_meta_text(source, 64) or (
                "导入图库" if gallery_import or (
                    target_explicit and target_rel != library.UNCLASSIFIED_DIR)
                else "投喂图库")
            meta = library.build_photo_metadata(
                final_path, file_name=final_path.name, file_size=actual_size,
                mtime=actual_mtime, source_hint=source_hint,
                source_fallback=library.source_fallback_from_rel(rel))
            if sha:
                try:
                    self.ledger().record(
                        sha, rel_path=rel, file_name=final_path.name,
                        file_size=actual_size, meta=meta, mtime=actual_mtime)
                    self.ledger().set_file_index(rel, sha, actual_size, actual_mtime)
                except Exception as e:                          # noqa: BLE001
                    self.warn("导入后写入元数据账本失败（不影响落盘）：%s" % e)
            result.update({
                "ok": True, "duplicate": False, "skipped": False,
                "sha256": sha, "rel": rel, "dest_rel": rel, "target": target_rel,
                "gallery": bool(gallery_import),
                "size": actual_size, "mtime": actual_mtime,
                "photo": library.photo_meta_dict(
                    library.Photo(rel, actual_mtime, actual_size), {
                        "sha256": sha, **meta}),
            })
            if refresh:
                result["total"] = self._rescan()
                result["counts"] = self.counts()
            return result

    # ------------------------------------------------------------ 手机备份 / 元数据
    def ledger(self) -> library.BackupLedger:
        """懒加载 SQLite 去重/元数据账本（app_home/backup_ledger.db，绝不写进照片目录）。"""
        with self.lock:
            led = getattr(self, "_backup_ledger", None)
            if led is None:
                led = library.BackupLedger(self.app_home / library.BACKUP_LEDGER_FILENAME)
                self._backup_ledger = led
            return led

    def _ensure_meta_index(self) -> dict:
        """惰性补扫当前图库：未入账照片补算 sha256 + 元数据，未变化照片直接复用路径缓存。"""
        root = self.require_root()
        return self.ledger().sync_photos(root, self.photos, self.config.trash_dir_name)

    def backup_check(self, payload) -> dict:
        """手机端上传前批量查重：返回已在账本中的哈希与需要上传的哈希。"""
        if not isinstance(payload, dict):
            raise ApiError("请求体必须是 JSON 对象")
        items = payload.get("items")
        if not isinstance(items, list):
            raise ApiError("items 必须是数组")
        if len(items) > MAX_BACKUP_CHECK_ITEMS:
            raise ApiError("items 数量超过上限 %d" % MAX_BACKUP_CHECK_ITEMS, 413)
        hashes = []
        seen = set()
        for idx, item in enumerate(items):
            if not isinstance(item, dict):
                raise ApiError("items[%d] 必须是对象" % idx)
            raw_sha = item.get("sha256")
            sha = library.BackupLedger.normalize_sha256(raw_sha)
            if not sha:
                raise ApiError("items[%d].sha256 必须是 64 位十六进制" % idx)
            if item.get("size") is not None:
                try:
                    size_val = int(item.get("size"))
                except (TypeError, ValueError):
                    raise ApiError("items[%d].size 非法" % idx)
                if size_val < 0:
                    raise ApiError("items[%d].size 非法" % idx)
            if item.get("name") is not None and not isinstance(item.get("name"), str):
                raise ApiError("items[%d].name 必须是字符串" % idx)
            if sha not in seen:
                seen.add(sha)
                hashes.append(sha)
        with self.lock:
            self._ensure_meta_index()
            existing_set = self.ledger().existing_hashes(hashes)
        existing = [h for h in hashes if h in existing_set]
        need = [h for h in hashes if h not in existing_set]
        # existing_hashes / need_hashes 是契约字段；existing / pending 是给当前前端
        # normalizeBackupCheck 的兼容别名（内容相同）
        return {"ok": True, "existing_hashes": existing, "need_hashes": need,
                "existing": existing, "pending": need}

    def backup_upload(self, temp_path, computed_sha256, *, claimed_sha256="",
                      filename="", source="", device="", mtime=None) -> dict:
        """保存手机备份上传文件：服务端哈希去重 → 新文件提取 EXIF/兜底元数据 → 安全入库。"""
        sha = library.BackupLedger.normalize_sha256(computed_sha256)
        if not sha:
            raise ApiError("服务端计算 sha256 失败", 500)
        claimed = library.BackupLedger.normalize_sha256(claimed_sha256) if claimed_sha256 else ""
        safe_name = library.safe_upload_filename(filename)
        source_text = library.clean_meta_text(source, 64)
        source_label = library.normalize_source_label(source_text, fallback="")
        source_folder = library.safe_folder_segment(source_label, self.config.trash_dir_name)
        if not source_text:
            # 未上报来源时，兜底来源文件夹名（手机备份/<folder>）
            source_label = source_folder
        device_model = library.clean_device_model(device)
        mtime_val = None
        if mtime is not None:
            try:
                mtime_val = float(mtime)
            except (TypeError, ValueError):
                mtime_val = None
            if mtime_val is not None and (mtime_val <= 0 or not math.isfinite(mtime_val)):
                mtime_val = None
        with self.lock:
            root = self.require_root()
            # 惰性补扫已有图库后再查账本：已有照片同样参与严格去重
            self._ensure_meta_index()
            if self.ledger().get(sha) is not None:
                return {"ok": True, "duplicate": True, "skipped": True, "sha256": sha}
            # Item 115：手机相册备份与电脑端投喂统一落进 `未分类/<来源>/`（仍走 SHA-256 去重与元数据入账）
            result = library.ingest_file(
                root, temp_path, library.UNCLASSIFIED_DIR, (source_folder,),
                self.config.trash_dir_name, verify=True, mtime=mtime_val,
                dest_name=safe_name)
            rel = str(result["dest_rel"])
            final_path = root / Path(*rel.split("/"))
            try:
                st = final_path.stat()
                file_size = int(st.st_size)
                actual_mtime = float(st.st_mtime)
            except OSError as e:
                raise ApiError("上传文件落盘后读不到：%s" % e, 500)
            meta = library.build_photo_metadata(
                final_path, file_name=final_path.name, file_size=file_size,
                mtime=actual_mtime, source_hint=source_label,
                source_fallback=source_folder, device_model=device_model)
            row = self.ledger().record(
                sha, rel_path=rel, file_name=final_path.name, file_size=file_size,
                meta=meta, mtime=actual_mtime)
            self.ledger().set_file_index(rel, sha, file_size, actual_mtime)
            self._add_to_cache(rel)
            photo = next((p for p in self.photos if p.rel == rel), None)
            if photo is None:
                photo = library.Photo(rel, actual_mtime, file_size)
            photo_dict = library.photo_meta_dict(photo, row)
            payload = {
                "ok": True,
                "duplicate": False,
                "skipped": False,
                "sha256": sha,
                "rel": rel,
                "name": final_path.name,
                "size": file_size,
                "mtime": actual_mtime,
                "taken_at": meta["taken_at"],
                "taken_at_ts": meta["taken_at_ts"],
                "location": meta["location"],
                "camera": meta["camera"],
                "source": meta["source"],
                "photo": photo_dict,
                "total": len(self.photos),
            }
            if claimed and claimed != sha:
                # 服务端始终以重新计算出的真实 sha256 为准，只如实标注客户端哈希不一致
                payload["claimed_sha256_mismatch"] = True
            return payload

    def meta_facets(self) -> dict:
        """虚拟图库分面：来源 / 相机 / 地点（基于当前图库全部照片的账本元数据）。"""
        with self.lock:
            self.require_root()
            self._ensure_meta_index()
            metas = self.ledger().meta_by_rels([p.rel for p in self.photos])
            ordered = [metas.get(p.rel) or {} for p in self.photos]
            sources = library.facet_counts(ordered, "source",
                                           library.META_DEFAULT_SOURCE)
            cameras = library.facet_counts(ordered, "camera",
                                           library.META_DEFAULT_CAMERA)
            locations = library.facet_counts(ordered, "location",
                                             library.META_DEFAULT_LOCATION)
            # sources/cameras/locations 是契约字段；source/camera/location 是给当前前端
            # normalizeFacetsPayload 的兼容别名（内容相同）
            return {
                "ok": True,
                "sources": sources,
                "cameras": cameras,
                "locations": locations,
                "source": sources,
                "camera": cameras,
                "location": locations,
            }

    def meta_photos(self, facet, value, offset=0, limit=None, media="all") -> dict:
        """按虚拟图库分面（source/camera/location + 值）返回照片卡片列表（分页）。"""
        facet_key = str(facet or "").strip().lower()
        if facet_key not in ("source", "camera", "location"):
            raise ApiError("facet 必须是 source / camera / location")
        value_text = str(value or "").strip()
        if not value_text:
            raise ApiError("缺少 value 参数")
        default_map = {
            "source": library.META_DEFAULT_SOURCE,
            "camera": library.META_DEFAULT_CAMERA,
            "location": library.META_DEFAULT_LOCATION,
        }
        with self.lock:
            self.require_root()
            self._ensure_meta_index()
            metas = self.ledger().meta_by_rels([p.rel for p in self.photos])
            kind = library.normalize_media_filter(media)
            photos = library.filter_media(self.photos, kind)
            matched = []
            for photo in photos:
                meta = metas.get(photo.rel) or {}
                if (meta.get(facet_key) or default_map[facet_key]) == value_text:
                    matched.append((photo, meta))
            total = len(matched)
            # 前端虚拟图库一次拉完当前维度（无分页加载按钮）；默认最多 500，仍支持 offset/limit
            offset_i, limit_i = library._clamp_page(total, offset, limit or 500)
            page = matched[offset_i:offset_i + limit_i]
            return {
                "ok": True,
                "facet": facet_key,
                "value": value_text,
                "media": kind,
                "total": total,
                "offset": offset_i,
                "limit": limit_i,
                "has_more": offset_i + len(page) < total,
                "photos": [library.photo_meta_dict(photo, meta) for photo, meta in page],
            }


    def save_settings(self, payload: dict) -> dict:
        if not isinstance(payload, dict):
            raise ApiError("设置必须是对象")
        cleanup_requested = bool(payload.get("cleanup"))
        with self.lock:
            old_autostart = bool(self.config.get("autostart", False))
            old_background = bool(self.config.get("background_startup", False))
            new_autostart = (bool(payload.get("autostart"))
                             if "autostart" in payload else old_autostart)
            new_background = (bool(payload.get("background_startup"))
                              if "background_startup" in payload else old_background)
            # 开机自启/后台静默启动先改启动项，失败则保持原配置并如实报错
            if "autostart" in payload or ("background_startup" in payload
                                          and new_autostart):
                try:
                    if new_autostart:
                        self.startup_manager.set_enabled(True, background=new_background)
                    else:
                        self.startup_manager.set_enabled(False)
                except autostart_mod.StartupError as e:
                    raise ApiError("设置开机自启失败：%s" % e, 400)
                except Exception as e:                          # noqa: BLE001
                    raise ApiError("设置开机自启失败：%s: %s" % (type(e).__name__, e), 500)
            try:
                self.config.update_settings(
                    retention_days=payload.get("retention_days") if "retention_days" in payload else None,
                    page_size=payload.get("page_size") if "page_size" in payload else None,
                    thumb_width=payload.get("thumb_width") if "thumb_width" in payload else None,
                    autostart=new_autostart,
                    background_startup=new_background,
                )
            except config_mod.ConfigError as e:
                # 配置落盘失败：尽量把启动项恢复到改前状态
                try:
                    if new_autostart != old_autostart:
                        self.startup_manager.set_enabled(old_autostart, background=old_background)
                    elif new_autostart and new_background != old_background:
                        self.startup_manager.set_enabled(True, background=old_background)
                except Exception:                               # noqa: BLE001
                    pass
                raise ApiError(str(e))
            if "categories" in payload:
                self.save_categories(payload.get("categories"))
            # 改小保留天数绝不自动删照片：只有用户在前面确认了 cleanup=true，
            # 这里才执行到期清理；否则只保存天数，回收站提示条继续显示到期数量。
            cleanup = None
            if cleanup_requested and self.root is not None:
                cleanup = self._purge_expired()
            return {"settings": self.config.settings(), "cleanup": cleanup,
                    "expired": self._trash_expired(),
                    "startup": self.startup_status()}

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


# --------------------------------------------------------------------------- 备份上传解析（raw / multipart）
def decode_header_text(raw) -> str:
    """请求头文本解码：支持 UTF-8 百分号编码（Android/JS 传中文）与 latin-1 包着的原始 UTF-8。"""
    if raw is None:
        return ""
    text = str(raw).strip()
    if not text:
        return ""
    if "%" in text:
        try:
            return urllib.parse.unquote(text, encoding="utf-8", errors="strict")
        except Exception:                                       # noqa: BLE001
            pass
    try:
        return text.encode("latin-1").decode("utf-8")
    except (UnicodeEncodeError, UnicodeDecodeError):
        return text


def parse_client_mtime(raw):
    """解析客户端 mtime（秒或毫秒都兼容），非法/非正数返回 None。"""
    if raw is None:
        return None
    text = str(raw).strip()
    if not text:
        return None
    try:
        val = float(text)
    except (TypeError, ValueError):
        return None
    if not math.isfinite(val) or val <= 0:
        return None
    if val > 1e11:                       # 毫秒时间戳（13 位）→ 秒
        val = val / 1000.0
    if val > 4102444800.0:               # 超过 2100 年视为非法
        return None
    return val


class _BoundedBodyReader:
    """按 Content-Length 限制读取请求体，绝不多读到下一条 keep-alive 请求。"""

    def __init__(self, rfile, length):
        self.rfile = rfile
        self.remaining = int(length)

    def read(self, size):
        if self.remaining <= 0 or size <= 0:
            return b""
        chunk = self.rfile.read(min(int(size), self.remaining))
        if not chunk:
            raise OSError("上传中断（客户端提前断开）")
        self.remaining -= len(chunk)
        return chunk

    def drain(self, limit=None):
        total = 0
        while self.remaining > 0:
            n = min(64 * 1024, self.remaining)
            try:
                chunk = self.rfile.read(n)
            except OSError:
                break
            if not chunk:
                break
            self.remaining -= len(chunk)
            total += len(chunk)
            if limit is not None and total > limit:
                break
        return total


def _parse_multipart_disposition(header: str):
    """解析 `Content-Disposition: form-data; name="..."; filename="..."`。"""
    text = str(header or "")
    main = text.split(";", 1)[0].strip().lower()
    params = {}
    pattern = re.compile(r'([\w*-]+)\s*=\s*(?:"((?:[^"\\]|\\.)*)"|([^;]*))')
    for match in pattern.finditer(text):
        key = match.group(1).lower()
        if match.group(2) is not None:
            value = re.sub(r"\\(.)", r"\1", match.group(2))
        else:
            value = (match.group(3) or "").strip()
        params[key] = value
    if "filename*" in params:
        raw = params["filename*"]
        if "''" in raw:
            charset, _, encoded = raw.partition("''")
            try:
                params["filename"] = urllib.parse.unquote(
                    encoded, encoding=charset or "utf-8", errors="replace")
            except Exception:                                   # noqa: BLE001
                params["filename"] = encoded
        else:
            params["filename"] = raw
    return main, params


class _FilePartSink:
    def __init__(self, path: Path, max_bytes: int):
        self.path = Path(path)
        self.max_bytes = int(max_bytes)
        self.hasher = hashlib.sha256()
        self.size = 0
        self._fh = open(self.path, "wb")

    def write(self, data: bytes):
        if not data:
            return
        if self.size + len(data) > self.max_bytes:
            raise _UploadTooLarge()
        self._fh.write(data)
        self.hasher.update(data)
        self.size += len(data)

    def close(self):
        try:
            self._fh.close()
        except Exception:                                       # noqa: BLE001
            pass

    def abort(self):
        self.close()
        try:
            if self.path.exists():
                self.path.unlink()
        except OSError:
            pass

    def hexdigest(self):
        return self.hasher.hexdigest()


class _BytesPartSink:
    def __init__(self, max_bytes: int):
        self.data = bytearray()
        self.max_bytes = int(max_bytes)

    def write(self, data: bytes):
        if not data:
            return
        if len(self.data) + len(data) > self.max_bytes:
            raise _MultipartError("multipart 表单字段过大")
        self.data += data


class _MultipartReader:
    """流式 multipart 解析：边读边定位 `\\r\\n--boundary`，不把整包读进内存。"""

    def __init__(self, body_reader: _BoundedBodyReader, boundary: bytes):
        self.body = body_reader
        self.boundary = boundary
        self.delimiter = b"\r\n--" + boundary
        self.buf = bytearray()
        self.eof = False

    def _fill(self, want=1):
        while len(self.buf) < want and not self.eof:
            chunk = self.body.read(64 * 1024)
            if not chunk:
                self.eof = True
                break
            self.buf += chunk

    def readline(self, limit=16384):
        while True:
            idx = self.buf.find(b"\n")
            if idx >= 0:
                if idx + 1 > limit:
                    raise _MultipartError("multipart 行过长")
                line = bytes(self.buf[:idx + 1])
                del self.buf[:idx + 1]
                return line
            if len(self.buf) > limit:
                raise _MultipartError("multipart 行过长")
            if self.eof:
                if not self.buf:
                    return b""
                line = bytes(self.buf)
                self.buf.clear()
                return line
            self._fill(len(self.buf) + 1)

    def read_body_to(self, sink) -> bool:
        """把当前分段内容写入 sink，直到遇到边界；返回 True=最后一段，False=还有下一段。"""
        while True:
            idx = self.buf.find(self.delimiter)
            if idx >= 0:
                chunk = bytes(self.buf[:idx])
                if chunk:
                    sink.write(chunk)
                del self.buf[:idx + len(self.delimiter)]
                self._fill(2)
                if len(self.buf) < 2:
                    raise _MultipartError("multipart 结束边界截断")
                suffix = bytes(self.buf[:2])
                if suffix == b"--":
                    del self.buf[:2]
                    if self.buf[:2] == b"\r\n":
                        del self.buf[:2]
                    return True
                if suffix == b"\r\n":
                    del self.buf[:2]
                    return False
                raise _MultipartError("multipart 边界后缀非法")
            keep = len(self.delimiter) - 1
            if len(self.buf) > keep:
                flush_len = len(self.buf) - keep
                sink.write(bytes(self.buf[:flush_len]))
                del self.buf[:flush_len]
            if self.eof:
                raise _MultipartError("multipart 缺少结束边界")
            self._fill(len(self.buf) + 64 * 1024)
            if not self.buf:
                raise _MultipartError("multipart 请求体截断")


def parse_multipart_upload(body_reader: _BoundedBodyReader, content_type: str,
                           tmp_dir: Path, max_file_bytes: int, created_paths=None):
    """解析 multipart/form-data 单文件上传，返回 (fields, file_info, boundary)。

    created_paths: 可选列表；每落盘一个临时文件就追加进去，供调用方 try...finally 清理
    （第二文件段 / 表单超限等中途抛 _MultipartError 时也不会漏删已落盘的临时文件）。
    """
    match = re.search(r'boundary=(?:"([^"]+)"|([^;\s]+))', content_type, re.IGNORECASE)
    if not match:
        raise _MultipartError("缺少 boundary")
    boundary_text = match.group(1) or match.group(2) or ""
    if (not boundary_text or len(boundary_text) > 70
            or any(ord(ch) < 32 or ord(ch) > 126 for ch in boundary_text)):
        raise _MultipartError("boundary 非法")
    boundary = boundary_text.encode("ascii")
    reader = _MultipartReader(body_reader, boundary)
    preamble = 0
    while True:
        line = reader.readline(8192)
        if not line:
            raise _MultipartError("请求体为空")
        stripped = line.rstrip(b"\r\n")
        if stripped == b"--" + boundary:
            break
        if stripped == b"--" + boundary + b"--":
            raise _MultipartError("没有文件内容")
        preamble += len(line)
        if preamble > 64 * 1024:
            raise _MultipartError("起始边界缺失")
    fields = {}
    file_info = None
    while True:
        headers = {}
        header_bytes = 0
        while True:
            line = reader.readline(16384)
            if not line:
                raise _MultipartError("分段头截断")
            header_bytes += len(line)
            if header_bytes > 32 * 1024:
                raise _MultipartError("分段头过大")
            if line in (b"\r\n", b"\n"):
                break
            text = line.decode("utf-8", "replace").rstrip("\r\n")
            if ":" not in text:
                continue
            key, value = text.split(":", 1)
            headers[key.strip().lower()] = value.strip()
        _kind, params = _parse_multipart_disposition(headers.get("content-disposition", ""))
        field_name = params.get("name", "")
        filename = params.get("filename")
        is_file_part = (filename is not None) or field_name in ("file", "photo", "media", "upload")
        if is_file_part:
            if file_info is not None:
                raise _MultipartError("一次只能上传一个文件")
            part_name = filename if filename is not None else (field_name or "upload")
            suffix = Path(str(part_name).replace("\\", "/")).suffix.lower()
            if not suffix or not library.is_media_name("x" + suffix):
                suffix = ".part"
            tmp_path = Path(tmp_dir) / (secrets.token_hex(12) + suffix)
            if created_paths is not None:
                created_paths.append(tmp_path)
            sink = _FilePartSink(tmp_path, max_file_bytes)
            try:
                done = reader.read_body_to(sink)
            except Exception:
                sink.abort()
                raise
            sink.close()
            file_info = {
                "path": tmp_path,
                "filename": str(part_name),
                "field": field_name,
                "size": sink.size,
                "sha256": sink.hexdigest(),
                "content_type": headers.get("content-type", ""),
            }
        else:
            sink = _BytesPartSink(MULTIPART_FIELD_LIMIT)
            try:
                done = reader.read_body_to(sink)
            except Exception:
                raise
            fields[field_name] = bytes(sink.data).decode("utf-8", "replace")
        if done:
            break
    try:
        body_reader.drain(limit=1024 * 1024)
    except Exception:                                           # noqa: BLE001
        pass
    if file_info is None:
        raise _MultipartError("缺少文件字段")
    return fields, file_info, boundary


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

    def _mobile_identity(self):
        """懒加载持久身份（配对码 / host_secret / PIN），落在 app_home 的 mobile_identity.json。"""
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

    def _set_mobile_pin(self, pin_value="", *, randomize: bool = False) -> str:
        """设置/随机更换手机连接 6 位 PIN：落盘 mobile_identity.json 并同步 LAN/P2P/原生 UDP/APK。"""
        identity = self._mobile_identity()
        if identity is None:
            raise ApiError("手机连接身份不可用，无法设置 PIN", 500)
        try:
            if randomize:
                new_pin = identity.reset_pin()
            else:
                new_pin = identity.set_pin(pin_value)
        except ValueError as exc:
            raise ApiError(str(exc), 400)
        lan = self.lan
        if lan is not None:
            try:
                lan.set_pin(new_pin)
            except ValueError as exc:
                raise ApiError(str(exc), 400)
        p2p = self.p2p
        if p2p is not None:
            setter = getattr(p2p, "set_pin", None)
            if callable(setter):
                try:
                    setter(new_pin)
                except Exception as exc:                        # noqa: BLE001
                    self.app.warn("同步 P2P/UDP 隧道新 PIN 失败：%s" % exc)
        return new_pin

    def _apk_bearer_write_allowed(self) -> bool:
        """--lan 下仅放行 APK Origin + 有效 Bearer 的手机整理白名单 POST（Bearer 头本身防 CSRF）。"""
        lan = self.lan
        if lan is None or not getattr(lan, "enabled", False):
            return False
        origin = str(self.headers.get("Origin") or "").strip()
        if not lan.cors_origin_allowed(origin):
            return False
        if lan.verify_bearer(self.headers) is None:
            return False
        path = urllib.parse.urlsplit(self.path).path
        return (self.command or "").upper() == "POST" \
            and path in p2p_host.MOBILE_WRITE_PATHS

    def end_headers(self):
        try:
            origin = self._cors_origin()
            if origin:
                self.send_header("Access-Control-Allow-Origin", origin)
                self.send_header("Vary", "Origin")
                self.send_header("Access-Control-Allow-Methods", "GET, POST, OPTIONS")
                self.send_header("Access-Control-Allow-Headers",
                                 "Content-Type, Authorization, X-PhotoSorter, Range, "
                                 "X-PS-Sha256, X-PS-Filename, X-PS-Source, X-PS-Device, X-PS-Mtime")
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
        payload = {"ok": False, "error": sanitize_error_text(msg)}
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

    def _drain_rejected_body(self) -> None:
        """401/403 早拒并关连接前，有界排空 ≤256KB 的小请求体。

        Windows 上服务端未读完 POST body 就直接 close socket 会发 RST，
        客户端（http.client / fetch）常收到 ConnectionAbortedError [WinError 10053]
        并吞掉已经写出的 401/403 JSON；先把小 body 读掉再优雅关闭即可稳定拿到响应。
        超过上限/非法 Content-Length 不排空（沿用直接关闭）；加短超时避免慢速连接挂死线程。
        """
        try:
            raw_len = self.headers.get("Content-Length")
        except Exception:                                  # noqa: BLE001
            raw_len = None
        if not raw_len:
            return
        try:
            length = int(raw_len)
        except (TypeError, ValueError):
            return
        if length <= 0 or length > REJECT_DRAIN_LIMIT:
            return
        conn = getattr(self, "connection", None)
        old_timeout = None
        try:
            if conn is not None:
                old_timeout = conn.gettimeout()
                if old_timeout is None or old_timeout > 1.0:
                    conn.settimeout(1.0)
            remaining = length
            while remaining > 0:
                chunk = self.rfile.read(min(remaining, 64 * 1024))
                if not chunk:
                    break
                remaining -= len(chunk)
        except Exception:                                  # noqa: BLE001
            pass
        finally:
            try:
                if conn is not None:
                    conn.settimeout(old_timeout)
            except Exception:                              # noqa: BLE001
                pass

    def _write_allowed(self) -> bool:
        """写操作防跨站：自定义头 + 同源 Origin；--lan 下额外放行 APK 已鉴权手机整理白名单。"""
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

    # ------------------------------------------------------------ 手机版 APK 本地缓存 / 局域网直传
    def _handle_apk_info(self):
        state = self.app
        apk = find_mobile_apk(state.app_home)
        payload = {
            "ok": True,
            "available": False,
            "lan_download_urls": apk_lan_download_urls(self.lan),
            "github_url": APK_GITHUB_URL,
        }
        if apk is not None:
            try:
                size = int(apk.stat().st_size)
                sha = _file_sha256(apk)
            except OSError:
                return self._json(payload)
            if size > 0:
                payload.update({
                    "available": True,
                    "size": size,
                    "sha256": sha,
                    "url": APK_DOWNLOAD_PATH,
                })
        return self._json(payload)

    def _handle_apk_download(self):
        apk = find_mobile_apk(self.app.app_home)
        if apk is None:
            return self._err(
                "本机还没有安卓安装包 %s，请先在电脑端下载或从 GitHub Release 获取"
                % APK_FILENAME, 404)
        fh = None
        try:
            fh = open(apk, "rb")
            st = os.fstat(fh.fileno())
            total = int(st.st_size)
        except OSError as e:
            if fh is not None:
                try:
                    fh.close()
                except OSError:
                    pass
            return self._err("安装包读不到：%s" % e, 404)
        if total <= 0:
            try:
                fh.close()
            except OSError:
                pass
            return self._err("安装包文件为空：%s" % APK_FILENAME, 404)
        try:
            with fh:
                self.send_response(200)
                self.send_header("Content-Type", "application/vnd.android.package-archive")
                self.send_header("Content-Length", str(total))
                self.send_header("Content-Disposition",
                                 'attachment; filename="%s"' % APK_FILENAME)
                self.send_header("Cache-Control", "no-store, no-cache, must-revalidate")
                self.send_header("X-Content-Type-Options", "nosniff")
                self.send_header("Referrer-Policy", "no-referrer")
                self.end_headers()
                if self.command == "HEAD":
                    return
                while True:
                    chunk = fh.read(64 * 1024)
                    if not chunk:
                        break
                    self.wfile.write(chunk)
        except (BrokenPipeError, ConnectionResetError, ConnectionAbortedError, OSError):
            self.close_connection = True
        return None

    def _handle_apk_fetch(self):
        # 只允许本机回环：用户在电脑端点击「下载手机版」时由电脑代下，再经局域网 /api/apk/download 推给手机
        if not lan_access.is_loopback_ip(self.client_address[0]):
            return self._err("仅限本机电脑端触发 APK 下载（手机请在局域网内直接下载安装包）", 403)
        if not _APK_FETCH_LOCK.acquire(blocking=False):
            return self._err("正在从 GitHub 下载安装包，请稍候再试", 409)
        try:
            result = fetch_mobile_apk(self.app.app_home)
        except ApkFetchError as e:
            return self._err(str(e), e.status)
        except Exception as e:                                  # noqa: BLE001
            return self._err("下载安装包失败：%s: %s" % (type(e).__name__, e), 502)
        finally:
            _APK_FETCH_LOCK.release()
        return self._json(result)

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
            gallery = (str(q.get("gallery") or "").strip().lower() in ("1", "true", "yes")
                       or str(q.get("mode") or "").strip().lower() in ("gallery", "library"))
            result = state.feed_upload(
                tmp, name, mtime, rel_dirs, refresh=refresh,
                target=str(q.get("target") or ""), source=str(q.get("source") or ""),
                gallery=gallery)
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

    def _upload_error(self, msg, code=400):
        """备份上传错误：小 body 先有界排空再关连接，避免 Windows RST 吞掉错误 JSON。"""
        self._drain_rejected_body()
        self.close_connection = True
        return self._err(msg, code)

    def _handle_backup_upload(self):
        """手机备份上传：支持 raw body + X-PS-* 头 或 multipart/form-data，流式落盘并重算 sha256。"""
        state = self.app
        ctype = str(self.headers.get("Content-Type") or "").strip()
        is_multipart = ctype.lower().startswith("multipart/form-data")
        te = str(self.headers.get("Transfer-Encoding") or "").strip().lower()
        if te and te != "identity":
            return self._upload_error("不支持分块传输编码，请提供 Content-Length", 411)
        try:
            n = int(self.headers.get("Content-Length") or 0)
        except ValueError:
            return self._upload_error("Content-Length 非法")
        if n <= 0:
            return self._upload_error("上传内容为空")
        if n > MAX_BACKUP_UPLOAD:
            self.close_connection = True
            return self._err("单个备份文件超过 %d MB 上限"
                             % (MAX_BACKUP_UPLOAD // 1024 // 1024), 413)
        header_sha = decode_header_text(self.headers.get("X-PS-Sha256")).strip()
        header_name = decode_header_text(self.headers.get("X-PS-Filename")).strip()
        header_source = decode_header_text(self.headers.get("X-PS-Source")).strip()
        header_device = decode_header_text(self.headers.get("X-PS-Device")).strip()
        header_mtime = decode_header_text(self.headers.get("X-PS-Mtime")).strip()
        tmp_dir = state.app_home / "tmp-backup"
        try:
            tmp_dir.mkdir(parents=True, exist_ok=True)
        except OSError as e:
            return self._upload_error("上传临时目录建不了：%s" % e, 500)
        tmp_path = None
        created_tmp_paths = []

        def cleanup_tmp_files():
            cleanup_candidates = list(created_tmp_paths)
            if tmp_path is not None:
                cleanup_candidates.append(tmp_path)
            seen_paths = set()
            for raw_path in cleanup_candidates:
                try:
                    p = Path(raw_path)
                except (TypeError, ValueError):
                    continue
                key = str(p)
                if key in seen_paths:
                    continue
                seen_paths.add(key)
                try:
                    if p.exists():
                        p.unlink()
                except OSError:
                    pass

        try:
            if ctype.lower().startswith("application/json"):
                # 兼容旧/降级前端：{name, sha256, album, data(base64)}；仍由服务端重算 sha256 入库
                if n > MAX_BACKUP_JSON_UPLOAD:
                    return self._upload_error(
                        "JSON 上传体超过 %d MB 上限"
                        % (MAX_BACKUP_JSON_UPLOAD // 1024 // 1024), 413)
                raw = b""
                while len(raw) < n:
                    chunk = self.rfile.read(min(64 * 1024, n - len(raw)))
                    if not chunk:
                        raise OSError("上传中断（客户端提前断开）")
                    raw += chunk
                try:
                    obj = json.loads(raw.decode("utf-8"))
                except (UnicodeDecodeError, json.JSONDecodeError) as e:
                    return self._err("请求体不是合法 JSON：%s" % e, 400)
                if not isinstance(obj, dict):
                    return self._err("请求体必须是 JSON 对象", 400)
                data_b64 = str(obj.get("data") or "").strip()
                if data_b64.startswith("data:") and "," in data_b64:
                    data_b64 = data_b64.split(",", 1)[1]
                if not data_b64:
                    return self._err("JSON 上传缺少 data(base64)", 400)
                try:
                    decoded = base64.b64decode(data_b64, validate=True)
                except Exception:                               # noqa: BLE001
                    return self._err("data 不是合法 base64", 400)
                if not decoded:
                    return self._err("上传内容为空", 400)
                if len(decoded) > MAX_BACKUP_UPLOAD:
                    self.close_connection = True
                    return self._err("单个备份文件超过 %d MB 上限"
                                     % (MAX_BACKUP_UPLOAD // 1024 // 1024), 413)
                filename = (header_name or str(obj.get("name") or "")
                            or str(obj.get("filename") or ""))
                source = (header_source or str(obj.get("source") or "")
                          or str(obj.get("album") or ""))
                device = (header_device or str(obj.get("device") or "")
                          or str(obj.get("device_model") or ""))
                mtime_raw = header_mtime or obj.get("mtime") or ""
                claimed = header_sha or str(obj.get("sha256") or "")
                try:
                    safe_name = library.safe_upload_filename(filename)
                except library.InvalidNameError as e:
                    return self._err(str(e), 400)
                tmp_path = tmp_dir / (secrets.token_hex(12)
                                      + (Path(safe_name).suffix.lower() or ".bin"))
                with open(tmp_path, "wb") as f:
                    f.write(decoded)
                computed = hashlib.sha256(decoded).hexdigest()
            elif is_multipart:
                body_reader = _BoundedBodyReader(self.rfile, n)
                fields, file_info, _boundary = parse_multipart_upload(
                    body_reader, ctype, tmp_dir, MAX_BACKUP_UPLOAD,
                    created_paths=created_tmp_paths)
                if body_reader.remaining > 0:
                    # 尾部 epilogue 超出排空上限：不复用连接，防串包
                    self.close_connection = True
                tmp_path = file_info["path"]
                computed = file_info["sha256"]
                filename = (header_name or file_info.get("filename")
                            or fields.get("filename") or fields.get("name") or "")
                source = header_source or fields.get("source") or fields.get("album") or ""
                device = (header_device or fields.get("device")
                          or fields.get("device_model") or "")
                mtime_raw = header_mtime or fields.get("mtime") or ""
                claimed = header_sha or fields.get("sha256") or ""
                # 若 X-PS-Filename 头覆盖了 multipart 文件名，临时文件后缀需与最终文件名一致
                try:
                    want_suffix = Path(library.safe_upload_filename(filename)).suffix.lower()
                    if tmp_path is not None and want_suffix and tmp_path.suffix.lower() != want_suffix:
                        renamed_tmp = tmp_path.with_name(tmp_path.stem + want_suffix)
                        os.replace(tmp_path, renamed_tmp)
                        tmp_path = renamed_tmp
                except library.PhotoSorterError:
                    pass
            else:
                filename = header_name or decode_header_text(
                    self._query().get("name") or "").strip()
                if not filename:
                    return self._upload_error("缺少文件名（X-PS-Filename）")
                try:
                    early_safe = library.safe_upload_filename(filename)
                except library.InvalidNameError as e:
                    return self._upload_error(str(e), 400)
                suffix = Path(early_safe).suffix.lower() or ".bin"
                tmp_path = tmp_dir / (secrets.token_hex(12) + suffix)
                hasher = hashlib.sha256()
                written = 0
                with open(tmp_path, "wb") as f:
                    while written < n:
                        chunk = self.rfile.read(min(64 * 1024, n - written))
                        if not chunk:
                            raise OSError("上传中断（客户端提前断开）")
                        f.write(chunk)
                        hasher.update(chunk)
                        written += len(chunk)
                computed = hasher.hexdigest()
                source = header_source
                device = header_device
                mtime_raw = header_mtime
                claimed = header_sha
            mtime = parse_client_mtime(mtime_raw)
            payload = state.backup_upload(
                tmp_path, computed, claimed_sha256=claimed, filename=filename,
                source=source, device=device, mtime=mtime)
            cleanup_tmp_files()
            return self._json(payload)
        except _UploadTooLarge:
            cleanup_tmp_files()
            self.close_connection = True
            return self._err("单个备份文件超过 %d MB 上限"
                             % (MAX_BACKUP_UPLOAD // 1024 // 1024), 413)
        except _MultipartError as e:
            cleanup_tmp_files()
            self.close_connection = True
            return self._err("multipart 解析失败：%s" % e, 400)
        except library.PhotoSorterError:
            raise
        except OSError as e:
            cleanup_tmp_files()
            self.close_connection = True
            return self._err("上传失败：%s" % e, 400)
        finally:
            cleanup_tmp_files()

    # ------------------------------------------------------------ 静态资源
    def _static(self, path):
        rel = urllib.parse.unquote(path.lstrip("/")) or "index.html"
        if rel in ("connect", "connect/"):
            rel = "connect.html"
        elif rel in ("webrtc-host.html", "webrtc-host.js"):
            rel = rel.replace("-", "_")
        base = STATIC_DIR.resolve()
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
        ctype = content_type_for(p)
        if ctype.startswith("text/") or ctype in ("application/javascript", "application/json",
                                                   "image/svg+xml"):
            ctype += "; charset=utf-8"
        self._send(200, data, ctype, {"Cache-Control": "no-cache"})

    # ------------------------------------------------------------ 图片 / 视频
    def _serve_file(self):
        state = self.app
        q = self._query()
        token = q.get("id", "")
        download = str(q.get("download", "")).strip().lower() in ("1", "true", "yes")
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
        if download:
            ascii_name = src.name.encode("ascii", "ignore").decode("ascii").replace('"', "")
            if not ascii_name or not Path(ascii_name).suffix:
                ascii_name = "photo" + (src.suffix.lower() or ".bin")
            self.send_header(
                "Content-Disposition",
                "attachment; filename=\"%s\"; filename*=UTF-8''%s" % (ascii_name, quoted))
        else:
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
            if not src.is_file():
                # 照片在解码校验后、读图前被并发移动/删除：按不存在返回 404，不报 500
                return self._err("图片不存在（可能已被移动或删除）", 404)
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
        if path == "/api/apk/download":
            return self._handle_apk_download()
        if path == "/api/apk/info":
            return self._handle_apk_info()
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
                bridge_url = bridge_url or public_beacon.DEFAULT_BEACON_URL
                payload = {
                    "ok": True, "lan": False, "enabled": False, "port": None, "pin": "",
                    "addresses": [], "address_urls": [], "allowed_ips": [],
                    "local_hostnames": ["localhost"], "auth_required": True,
                    "bind_mode": "",
                    "bridge": {"configured": bool(bridge_url), "url": bridge_url,
                               "mode": "ntfy-public" if public_beacon.is_beacon_url(bridge_url)
                               else "bridge-http",
                               "reachable": None, "active_rooms": None, "last": None},
                    "has_global_ipv6": bool(lan_access.has_global_ipv6()),
                }
            p2p = self.p2p
            if p2p is not None:
                p2p_status = p2p.status_payload()
                payload["p2p"] = p2p_status
                if p2p_status.get("enabled") and p2p_status.get("pin"):
                    if not payload.get("pin"):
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
            # Item 112：把当前配对码也带上（P2P 未启用时手机连接弹层也能显示/复制/生成二维码）
            p2p_now = payload.get("p2p") if isinstance(payload.get("p2p"), dict) else {}
            pair_code = str(p2p_now.get("code") or "") if p2p_now.get("enabled") or p2p_now.get("code") else ""
            if not pair_code:
                identity = self._mobile_identity()
                if identity is not None:
                    pair_code = str(getattr(identity, "pair_code", "") or "")
            payload["pair_code"] = pair_code
            payload["pair_code_display"] = lan_access.format_pair_code(pair_code)
            if "has_global_ipv6" not in payload:
                payload["has_global_ipv6"] = bool(lan_access.has_global_ipv6())
            return self._json(payload)
        if path == "/api/p2p/status":
            p2p = self.p2p
            if p2p is None:
                return self._json({"ok": True, "enabled": False, "readonly": True,
                                   "sessions": 0, "authed_sessions": 0, "pin": "",
                                   "code": "", "bridge_url": "",
                                   "has_global_ipv6": bool(lan_access.has_global_ipv6()),
                                   "udp_tunnel": {"enabled": False, "port": None,
                                                  "ports": {}, "pubkey_fingerprint": ""}})
            p2p_payload = dict(p2p.status_payload())
            if "has_global_ipv6" not in p2p_payload:
                p2p_payload["has_global_ipv6"] = bool(lan_access.has_global_ipv6())
            return self._json(p2p_payload)
        if path == "/api/p2p/host-config":
            if not lan_access.is_loopback_ip(self.client_address[0]):
                return self._err("host-config 只允许本机回环访问", 403)
            p2p = self.p2p
            if p2p is None:
                return self._json({"ok": False, "error": "p2p_not_enabled", "retry": True})
            return self._json(p2p.host_config_payload())
        if path == "/api/state":
            return self._json(state.state_payload())
        if path == "/api/photo/info":
            return self._json(state.photo_info(q.get("id", "")))
        if path == "/api/meta/facets":
            return self._json(state.meta_facets())
        if path == "/api/meta/photos":
            return self._json(state.meta_photos(
                q.get("facet", ""), q.get("value", ""), q.get("offset", 0),
                q.get("limit"), media=q.get("media", "all")))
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
        # 手机备份上传是原始字节流或 multipart（不是 JSON），必须在 _body_json 之前分流。
        if path == "/api/backup/upload":
            if not self._write_allowed():
                self.close_connection = True
                return None
            return self._handle_backup_upload()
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
                "error": info.get("error", "PIN 不正确"),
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
        if path == "/api/photo/reveal":
            if not lan_access.is_loopback_ip(self.client_address[0]):
                return self._err("打开所在位置只允许本机桌面回环访问", 403)
            origin = str(self.headers.get("Origin") or "").strip()
            if origin and not self._is_same_origin(origin):
                return self._err("跨站请求被拒绝（Origin=%s）" % origin, 403)
            if not isinstance(body, dict):
                return self._err("请求体必须是 JSON 对象", 400)
            return self._json(state.reveal_photo(body.get("id", "")))
        if path == "/api/lan/pin":
            # 仅本机回环桌面 + 同源（_write_allowed 已要求 X-PhotoSorter 且 Origin 同源）
            if not lan_access.is_loopback_ip(self.client_address[0]):
                return self._err("设置 PIN 只允许本机桌面回环访问", 403)
            origin = str(self.headers.get("Origin") or "").strip()
            if origin and not self._is_same_origin(origin):
                return self._err("跨站请求被拒绝（Origin=%s）" % origin, 403)
            randomize = body.get("random") is True
            new_pin = self._set_mobile_pin("" if randomize else body.get("pin", ""),
                                           randomize=randomize)
            return self._json({"ok": True, "pin": new_pin})
        if path == "/api/apk/fetch":
            return self._handle_apk_fetch()
        if path == "/api/backup/check":
            return self._json(state.backup_check(body))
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
                lan_access.BRIDGE_ENV, "") or public_beacon.DEFAULT_BEACON_URL
            ).strip().rstrip("/")
            if not bridge_url or not (bridge_url.startswith(("http://", "https://"))
                                      or public_beacon.is_beacon_url(bridge_url)):
                return self._err("请填写合法的桥接服务地址（http:// 或 https://；默认已内置公共免费信标）", 400)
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
        if path == "/api/lan/bridge/register":
            lan = self.lan
            if lan is None or not getattr(lan, "enabled", False):
                return self._err("未开启局域网模式（请用 --lan 启动）", 400)
            identity = self._mobile_identity()
            try:
                req_code = body.get("code") or (identity.pair_code if identity else None)
                if req_code:
                    req_code = lan_access.normalize_pair_code(req_code)
                result = lan.register_bridge(
                    bridge_url=body.get("bridge_url") or None,
                    ttl=body.get("ttl"),
                    code=req_code,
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
        if path == "/api/slot/remove":
            result = state.remove_slot(body.get("slot") or body.get("hotkey") or "")
            return self._json({"ok": True, **result, "state": state.state_payload()})
        if path in ("/api/category/add", "/api/categories/add"):
            parent = str(body.get("parent") or "").strip()
            if path == "/api/categories/add" and parent:
                # 手机端新建分类 sheet 支持选已有分类作为父级：建子图库（不再静默建成一级分类）
                result = state.add_subalbum(parent, body.get("name", ""))
                return self._json({
                    "ok": True,
                    "subalbum": result,
                    "category": {"name": result["name"], "folder": result["rel"]},
                    "categories": state.categories,
                    "targets": state.targets(),
                    "state": state.state_payload(),
                })
            result = state.add_category(body.get("name", ""), body.get("hotkey"))
            return self._json({"ok": True, **result, "state": state.state_payload()})
        if path == "/api/mobile/quick-buttons":
            if "mobile_quick_buttons" in body:
                raw_buttons = body.get("mobile_quick_buttons")
            elif "buttons" in body:
                raw_buttons = body.get("buttons")
            elif "quick_buttons" in body:
                raw_buttons = body.get("quick_buttons")
            else:
                raise ApiError("缺少 mobile_quick_buttons 数组", 400)
            buttons = state.set_mobile_quick_buttons(raw_buttons)
            return self._json({"ok": True, "mobile_quick_buttons": buttons})
        if path == "/api/category/rename":
            result = state.rename_category(
                body.get("slot") or body.get("hotkey", ""), body.get("name", ""))
            return self._json({"ok": True, **result, "state": state.state_payload()})
        if path == "/api/category/cover":
            folder = body.get("folder", "") or body.get("category", "")
            photo_ref = body.get("id", "") or body.get("photo", "")
            rel = body.get("rel", "")
            result = state.set_category_cover(folder=folder, photo_id=photo_ref, rel=rel)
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
        if path in ("/api/feed", "/api/feed/gallery", "/api/feed/folders"):
            raw_paths = body.get("paths")
            if raw_paths is None and body.get("path") is not None:
                raw_paths = [body.get("path")]
            mode = ""
            if path != "/api/feed":
                mode = "gallery"
            else:
                mode = str(body.get("mode") or body.get("feed_mode") or "").strip().lower()
            if mode in ("gallery", "library", "folders", "into_library"):
                result = state.import_folders_as_gallery(raw_paths)
            else:
                result = state.feed(raw_paths, body.get("keep_structure"))
            return self._json({"ok": True, **result, "state": state.state_payload()})
        if path == "/api/photo/rename":
            result = state.rename_photo(body.get("id", ""), body.get("name", ""))
            return self._json({"ok": True, **result, "state": state.state_payload()})
        if path == "/api/classify/progress":
            result = state.set_classify_progress(body)
            return self._json({"ok": True, **result, "state": state.state_payload()})
        if path == "/api/classify":
            result = state.classify(body.get("id", ""), body.get("hotkey", ""),
                                    body.get("mode", "move"), body.get("target", ""))
            payload = {"ok": True, "moved": result,
                       "counts": state.counts(), "undo_depth": state.undo.depth()}
            if result.get("action"):
                payload["action"] = result["action"]
                payload["trashed"] = result.get("trashed") or []
                payload["errors"] = result.get("errors") or []
                if result.get("copied") is not None:
                    payload["copied"] = result.get("copied") or []
                if result.get("already") is not None:
                    payload["already"] = result.get("already") or []
                if result.get("skipped") is not None:
                    payload["skipped"] = result.get("skipped") or []
            return self._json(payload)
        if path in ("/api/classify/batch", "/api/classify-batch"):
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
            self._drain_rejected_body()       # 排空小 body 再关，防 Windows RST 吞 403 JSON
            self.close_connection = True      # 已排空也不能复用连接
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
            if (origin and not self._is_same_origin(origin)
                    and method in ("POST", "PUT", "DELETE", "PATCH")
                    and req_path != "/api/lan/auth"
                    and not self._apk_bearer_write_allowed()):
                self._drain_rejected_body()   # 排空小 body 再关，防 Windows RST 吞 403 JSON
                self.close_connection = True  # 已排空也不能复用连接
                return self._err("跨站请求被拒绝（Origin=%s）" % origin, 403)
            if (lan_access.api_requires_auth(req_path)
                    and not lan.is_authorized(self.client_address[0], self.headers)):
                self._drain_rejected_body()   # 排空小 body 再关，防 Windows RST 吞 401 JSON
                self.close_connection = True  # 已排空也不能复用连接
                return self._json({"ok": False, "error": "需要输入 6 位 PIN 解锁",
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


def make_server(state: AppState, port=0, host=HOST, lan=None) -> ThreadingHTTPServer:
    """建服务（不阻塞）；测试用 port=0 拿随机端口。

    默认只允许 127.0.0.1；显式传入启用的 LanAccess（--lan 模式）时交给
    lan_access.make_lan_server 监听双栈 / 0.0.0.0，并挂上 PIN 鉴权配置。
    """
    try:
        cleanup_tmp_backup_dir(state.app_home)      # 启动清理上次异常残留的上传临时文件
    except Exception:                                       # noqa: BLE001
        pass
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
                    help="开启局域网访问（0.0.0.0/双栈 + 6 位 PIN 鉴权）；默认仍只监听 127.0.0.1")
    ap.add_argument("--bridge-url", default="",
                    help="桥接/信令服务器地址（默认内置免费公共信标 %s，无需自建服务器）"
                         % public_beacon.DEFAULT_BEACON_URL)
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

    # 手机连接的持久身份（配对码 / host_secret / PIN）：放用户数据目录，重启后保持不变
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
        log("局域网模式已开启：PIN=%s（本机 127.0.0.1 免登；手机访问请用 /connect 或直连地址，"
            "首次需输入 PIN）" % lan.pin)
        log("候选直连地址：%s" % ("、".join(urls) if urls else "未探测到可用局域网 IPv4/全局 IPv6"))
    bridge_url = str(args.bridge_url or os.environ.get(lan_access.BRIDGE_ENV, "")
                     or public_beacon.DEFAULT_BEACON_URL).strip()
    p2p = None
    if bridge_url:
        try:
            p2p = p2p_host.P2PHost(
                int(httpd.server_address[1]), bridge_url,
                lan=lan if (lan is not None and lan.enabled) else None,
                pin=identity.pin or None,
                identity=identity,
                app_home=home, edge_path=os.environ.get("P2P_EDGE_PATH", ""), log=log)
            httpd.p2p_host = p2p                     # type: ignore[attr-defined]
            status = p2p.start()
            log("WebRTC P2P 只读宿主已开启：桥接=%s 配对码=%s（持久化） PIN=%s 宿主页=%s"
                % (bridge_url, status.get("code") or "-", p2p.sessions.pin,
                   "已启动" if status.get("host_page_alive") else "未启动"))
            udp_status = status.get("udp_tunnel") or {}
            if udp_status.get("enabled"):
                log("原生 UDP 穿透通道已开启：端口 %s 公钥指纹 %s"
                    % (udp_status.get("port") or "-",
                       udp_status.get("pubkey_fingerprint") or "-"))
        except Exception as e:                                  # noqa: BLE001
            log("WebRTC P2P 只读宿主启动失败：%s" % e)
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
        httpd.serve_forever(poll_interval=0.4)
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
        httpd.server_close()
        log("服务已退出")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
