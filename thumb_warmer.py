# -*- coding: utf-8 -*-
r"""PC 端后台低优先级 .webp 缩略图温和预热（Item 90 Part 2）。


设计目标：
- 仅在服务空闲时（无人打开页面：`state.page_ping` 超过空闲阈值，或尚无页面 ping）后台逐张生成当前
  图库缺失的 `.webp` 缩略图到 `%LOCALAPPDATA%\\PhotoSorter\\thumbs`（走 server.thumb_cache_path 同一套
  sha1 缓存键与 Pillow WebP 编码；不改原图、不移动/删除任何照片）；
- 温和节流：每张之间 sleep `interval`（默认 0.12s），同一时刻最多一张；用 `state.thumb_lock` 非阻塞
  互斥——前台正在生成缩略图时立刻让路（不等待、不锁住浏览/移动/删除）；
- `stop()` 触发 `stop_event` 并 join，server 退出时立刻停止；`enabled=False` 或环境变量
  `PHOTO_SORTER_THUMB_WARM=0` 时不启动（测试默认可直接关闭）；
- 对生成失败的文件按 (路径, mtime, size, width) 记入跳过集合，避免坏图反复重试刷日志。

环境变量（均可选）：
  PHOTO_SORTER_THUMB_WARM=0|1          总开关（默认 1 开启）
  PHOTO_SORTER_THUMB_WARM_WIDTHS=256   逗号分隔宽度列表（默认 256，手机/桌面网格同款）
  PHOTO_SORTER_THUMB_WARM_IDLE=15      空闲判定秒数（默认 15；page_ping 超过该时长才认为空闲）
"""
from __future__ import annotations

import os
import threading
import time
from pathlib import Path

ENV_ENABLE = "PHOTO_SORTER_THUMB_WARM"
ENV_WIDTHS = "PHOTO_SORTER_THUMB_WARM_WIDTHS"
ENV_IDLE = "PHOTO_SORTER_THUMB_WARM_IDLE"
DEFAULT_WIDTHS = (256,)
DEFAULT_IDLE_SECONDS = 15.0
DEFAULT_INTERVAL = 0.12
DEFAULT_POLL_INTERVAL = 2.0
MAX_FILE_BYTES = 32 * 1024 * 1024


def env_enabled(environ=None) -> bool:
    env = os.environ if environ is None else environ
    raw = str(env.get(ENV_ENABLE, "1") or "1").strip().lower()
    return raw not in ("0", "false", "no", "off", "disable", "disabled")


def resolve_widths(state=None, environ=None) -> tuple:
    env = os.environ if environ is None else environ
    raw = str(env.get(ENV_WIDTHS, "") or "").strip()
    widths = []
    if raw:
        for part in raw.replace("，", ",").split(","):
            part = part.strip()
            if not part:
                continue
            try:
                value = int(part)
            except ValueError:
                continue
            if 96 <= value <= 1600 and value not in widths:
                widths.append(value)
    if not widths:
        widths = list(DEFAULT_WIDTHS)
    return tuple(widths)


def resolve_idle_seconds(environ=None) -> float:
    env = os.environ if environ is None else environ
    raw = str(env.get(ENV_IDLE, "") or "").strip()
    if not raw:
        return DEFAULT_IDLE_SECONDS
    try:
        value = float(raw)
    except ValueError:
        return DEFAULT_IDLE_SECONDS
    return max(0.0, min(600.0, value))


class ThumbWarmer:
    """低优先级后台缩略图预热线程。线程为 daemon，且 stop_event 可立刻打断等待。"""

    def __init__(self, state, *, build_thumbnail=None, cache_path_fn=None, widths=None,
                 idle_seconds=None, interval=None, poll_interval=None, log=None,
                 enabled=True, stop_event=None, include_videos=False,
                 max_file_bytes=MAX_FILE_BYTES, clock=time.time):
        self.state = state
        self._build_thumbnail = build_thumbnail
        self._cache_path_fn = cache_path_fn
        self.widths = tuple(int(w) for w in (widths or DEFAULT_WIDTHS)
                            if 96 <= int(w) <= 1600) or DEFAULT_WIDTHS
        self.idle_seconds = max(0.0, float(DEFAULT_IDLE_SECONDS if idle_seconds is None
                                           else idle_seconds))
        self.interval = max(0.0, float(DEFAULT_INTERVAL if interval is None else interval))
        self.poll_interval = max(0.2, float(DEFAULT_POLL_INTERVAL if poll_interval is None
                                             else poll_interval))
        self.enabled = bool(enabled)
        self.include_videos = bool(include_videos)
        self.max_file_bytes = int(max_file_bytes)
        self.log = log or (lambda _msg: None)
        self.stop_event = stop_event if stop_event is not None else threading.Event()
        self._clock = clock
        self._thread = None
        self._lock = threading.Lock()
        self._skipped = set()
        self._stats = {
            "started_at": 0.0, "stopped_at": 0.0, "generated": 0, "failed": 0,
            "busy_skips": 0, "idle_waits": 0, "passes": 0,
            "last_generated_at": 0.0, "last_error": "",
        }

    # ------------------------------------------------------------ 生命周期
    def start(self):
        if not self.enabled:
            return None
        with self._lock:
            if self._thread is not None and self._thread.is_alive():
                return self._thread
            self.stop_event.clear()
            self._stats["started_at"] = time.time()
            thread = threading.Thread(target=self._run, name="thumb-warmer", daemon=True)
            self._thread = thread
            thread.start()
            return thread

    def stop(self, timeout: float = 2.0) -> bool:
        self.stop_event.set()
        with self._lock:
            thread = self._thread
        if thread is not None and thread.is_alive() and thread is not threading.current_thread():
            thread.join(timeout=max(0.05, float(timeout)))
        alive = bool(thread is not None and thread.is_alive())
        if not alive:
            with self._lock:
                if self._thread is thread:
                    self._thread = None
        self._stats["stopped_at"] = time.time()
        return not alive

    def is_alive(self) -> bool:
        thread = self._thread
        return bool(thread is not None and thread.is_alive())

    def status(self) -> dict:
        with self._lock:
            snap = dict(self._stats)
        snap.update({
            "enabled": self.enabled,
            "alive": self.is_alive(),
            "widths": list(self.widths),
            "idle_seconds": self.idle_seconds,
            "interval": self.interval,
            "skipped": len(self._skipped),
        })
        return snap

    # ------------------------------------------------------------ 内部实现
    def _is_idle(self, now: float) -> bool:
        try:
            last_ping = float(getattr(self.state, "page_ping", 0.0) or 0.0)
        except Exception:                                       # noqa: BLE001
            last_ping = 0.0
        if last_ping <= 0.0:
            return True
        return (now - last_ping) >= self.idle_seconds

    def _run(self) -> None:
        while not self.stop_event.is_set():
            try:
                now = float(self._clock())
                if not self._is_idle(now):
                    with self._lock:
                        self._stats["idle_waits"] += 1
                    if self.stop_event.wait(min(self.poll_interval, 0.25)):
                        break
                    continue
                if self.stop_event.is_set():
                    break
                attempted = self._run_one()
                if self.stop_event.is_set():
                    break
                wait_for = max(self.interval, 0.005) if attempted else self.poll_interval
                if self.stop_event.wait(wait_for):
                    break
            except Exception as exc:                            # noqa: BLE001
                with self._lock:
                    self._stats["last_error"] = "%s: %s" % (type(exc).__name__, exc)
                if self.stop_event.wait(min(self.poll_interval, 1.0)):
                    break

    def _cache_path(self, src: Path, width: int) -> Path:
        if self._cache_path_fn is not None:
            return Path(self._cache_path_fn(self.state, src, width))
        import server as server_mod
        return Path(server_mod.thumb_cache_path(self.state, src, width))

    def _build(self, src: Path, width: int, cache: Path) -> bool:
        if self._build_thumbnail is not None:
            return bool(self._build_thumbnail(self.state, src, width, cache))
        import server as server_mod
        return bool(server_mod.build_thumbnail(self.state, src, width, cache))

    def _run_one(self) -> bool:
        """扫描当前图库，找到第一张缺失缩略图并生成一张；返回是否真正尝试过。"""
        state = self.state
        root = getattr(state, "root", None)
        if root is None:
            return False
        try:
            with state.lock:
                photos = list(getattr(state, "photos", []) or [])
        except Exception:                                       # noqa: BLE001
            return False
        root_path = Path(root)
        for photo in photos:
            if self.stop_event.is_set():
                return False
            rel = getattr(photo, "rel", None)
            if not rel:
                continue
            if (not self.include_videos
                    and str(getattr(photo, "media_type", "") or "") == "video"):
                continue
            src = root_path / str(rel)
            try:
                if not src.is_file():
                    continue
                st = src.stat()
            except OSError:
                continue
            if st.st_size <= 0 or st.st_size > self.max_file_bytes:
                continue
            for width in self.widths:
                if self.stop_event.is_set():
                    return False
                key = (str(src).lower(), int(st.st_mtime_ns), int(st.st_size), int(width))
                if key in self._skipped:
                    continue
                try:
                    cache = self._cache_path(src, width)
                except Exception:                               # noqa: BLE001
                    continue
                if cache.is_file():
                    continue
                # 非阻塞让路：前台正在生成缩略图时绝不等待，更不干扰浏览/移动/删除
                thumb_lock = getattr(state, "thumb_lock", None)
                acquired = True
                if thumb_lock is not None:
                    acquired = bool(thumb_lock.acquire(blocking=False))
                    if not acquired:
                        with self._lock:
                            self._stats["busy_skips"] += 1
                        return False
                ok = False
                try:
                    if not cache.is_file() and not self.stop_event.is_set():
                        ok = self._build(src, width, cache)
                finally:
                    if thumb_lock is not None and acquired:
                        try:
                            thumb_lock.release()
                        except RuntimeError:
                            pass
                now = time.time()
                with self._lock:
                    self._stats["passes"] += 1
                    if ok and cache.is_file():
                        self._stats["generated"] += 1
                        self._stats["last_generated_at"] = now
                    else:
                        self._stats["failed"] += 1
                        if len(self._skipped) < 4096:
                            self._skipped.add(key)
                return True
        return False
