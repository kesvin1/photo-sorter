# -*- coding: utf-8 -*-
"""照片筛选器 · 路径与端口单点真相。

运行期要往仓库外写配置、日志、缩略图缓存、Edge 窗口 profile。这些位置
只在这里定义一次，避免各处硬编码路径不一致。

设计约束：
  - 只用标准库；import 本模块不得有副作用（不建目录、不绑端口）。
  - 目录创建一律走 ensure_app_dirs()，由启动方显式调用。
  - 测试通过环境变量 PHOTO_SORTER_APP_HOME / PHOTO_SORTER_PORT /
    PHOTO_SORTER_DEFAULT_LIBRARY 隔离，不碰真实用户目录。
"""
from __future__ import annotations

import os
import socket
import sys
from pathlib import Path

APP_NAME = "photo-sorter"
APP_TITLE = "照片筛选器"
APP_VERSION = "1.3.0"

# 源码运行时的项目根目录（本文件所在目录）。干净 git archive 导出后依然成立。
PROJECT_ROOT = Path(__file__).resolve().parent


def is_frozen() -> bool:
    """是否运行在 PyInstaller 冻结包（onedir/onefile）里。"""
    return bool(getattr(sys, "frozen", False))


def resource_root() -> Path:
    """静态资源（web/ 等）根目录。

    冻结运行时优先读取 PyInstaller 的 ``sys._MEIPASS`` 解包目录；源码运行时
    使用项目根目录。打包配置把 web/ 放在解包目录根下，因此两边都是
    ``resource_root() / "web"``。
    """
    if is_frozen():
        meipass = getattr(sys, "_MEIPASS", None)
        if meipass:
            return Path(meipass)
    return PROJECT_ROOT


def default_library() -> Path:
    """默认图库的建议路径（只作建议，不自动创建）。

    - 有 ``PHOTO_SORTER_DEFAULT_LIBRARY`` 环境变量时返回它（测试隔离 / 显式指定用）；
    - 否则返回 ``~/Pictures/PhotoSorter``，仅作为界面里的建议位置。
    """
    raw = (os.environ.get("PHOTO_SORTER_DEFAULT_LIBRARY") or "").strip()
    if raw:
        return Path(raw).expanduser().resolve()
    return Path.home() / "Pictures" / "PhotoSorter"


def ensure_default_library(path: Path | None = None) -> Path:
    """安全创建默认图库目录（幂等）；同名位置是文件时明确报错，绝不覆盖。

    只应在用户显式选择该路径或设置了 PHOTO_SORTER_DEFAULT_LIBRARY 时调用；
    普通首次启动停留在引导页，不会调用本函数。
    """
    p = Path(path or default_library()).expanduser()
    if p.exists():
        if not p.is_dir():
            raise NotADirectoryError("默认图库位置已存在但不是文件夹：%s" % p)
        return p.resolve()
    try:
        p.mkdir(parents=True, exist_ok=False)
    except FileExistsError:
        if not p.is_dir():
            raise NotADirectoryError("默认图库位置已存在但不是文件夹：%s" % p)
    return p.resolve()


def app_home() -> Path:
    """运行期根目录：配置 / 日志 / 缩略图缓存 / Edge profile 都在它下面。"""
    raw = (os.environ.get("PHOTO_SORTER_APP_HOME") or "").strip()
    if raw:
        return Path(raw).expanduser().resolve()
    base = os.environ.get("LOCALAPPDATA") or str(Path.home() / "AppData" / "Local")
    return Path(base) / "PhotoSorter"


def config_file(home: Path | None = None) -> Path:
    return Path(home or app_home()) / "config.json"


def log_dir(home: Path | None = None) -> Path:
    return Path(home or app_home()) / "logs"


def thumb_dir(home: Path | None = None) -> Path:
    return Path(home or app_home()) / "thumbs"


def edge_profile_dir(home: Path | None = None) -> Path:
    return Path(home or app_home()) / "edge-profile"


def ensure_app_dirs(home: Path | None = None) -> Path:
    """建齐运行期目录（幂等）；返回 app_home。"""
    h = Path(home or app_home())
    for d in (h, h / "logs", h / "thumbs"):
        d.mkdir(parents=True, exist_ok=True)
    return h


def default_port() -> int:
    raw = (os.environ.get("PHOTO_SORTER_PORT") or "").strip()
    try:
        return int(raw) if raw else 8795
    except ValueError:
        return 8795


def port_open(port: int, host: str = "127.0.0.1", timeout: float = 0.6) -> bool:
    try:
        with socket.create_connection((host, int(port)), timeout=timeout):
            return True
    except OSError:
        return False


def free_port(preferred: int, host: str = "127.0.0.1") -> int:
    """先试首选端口；被占就挑一个「真的能绑上」的高位端口（不杀别人进程）。

    不要直接 bind(0) 拿动态段端口再关掉——系统给的可能是 49152+，真到子进程
    bind 时偶发 WinError 10013。这里逐个真绑一次 SO_EXCLUSIVEADDRUSE，优先
    20000~32000，远离默认动态段。
    """
    if preferred and not port_open(preferred, host):
        return int(preferred)

    lo, hi = 20000, 32000
    span = hi - lo
    for _ in range(24):
        cand = lo + int.from_bytes(os.urandom(4), "little") % span
        s = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
        try:
            s.setsockopt(socket.SOL_SOCKET, socket.SO_EXCLUSIVEADDRUSE, 1)
            s.bind((host, cand))
            return int(cand)
        except OSError:
            continue
        finally:
            s.close()

    s = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
    try:
        s.bind((host, 0))
        return int(s.getsockname()[1])
    finally:
        s.close()


def describe(home: Path | None = None) -> dict:
    """给人看的路径快照（启动横幅 / 健康接口 / 测试断言都用它）。"""
    h = Path(home or app_home())
    return {
        "project_root": str(PROJECT_ROOT),
        "resource_root": str(resource_root()),
        "app_home": str(h),
        "config": str(config_file(h)),
        "logs": str(log_dir(h)),
        "thumbs": str(thumb_dir(h)),
        "edge_profile": str(edge_profile_dir(h)),
        "default_library": str(default_library()),
        "python": sys.executable,
        "frozen": is_frozen(),
    }
