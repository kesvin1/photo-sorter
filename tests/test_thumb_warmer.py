# -*- coding: utf-8 -*-
r"""PC 端后台 .webp 缩略图温和预热测试（Item 90 Part 2）。

"""
from __future__ import annotations

import json
import os
import shutil
import socket
import subprocess
import sys
import tempfile
import threading
import time
import unittest
import urllib.request
from pathlib import Path

import paths
import server
import thumb_warmer

ROOT = Path(__file__).resolve().parents[1]
PY = sys.executable


def _make_image(path: Path, color=(180, 90, 60)):
    from PIL import Image
    im = Image.new("RGB", (80, 60), color)
    im.save(str(path), "JPEG", quality=88)


def _wait_until(predicate, timeout=6.0, step=0.03):
    deadline = time.time() + timeout
    while time.time() < deadline:
        if predicate():
            return True
        time.sleep(step)
    return bool(predicate())


def _free_port():
    s = socket.socket()
    try:
        s.bind(("127.0.0.1", 0))
        return int(s.getsockname()[1])
    finally:
        s.close()


class ThumbWarmerTests(unittest.TestCase):
    def setUp(self):
        self.tmp = Path(tempfile.mkdtemp(prefix="ps-thumb-warmer-"))
        self.home = self.tmp / "home"
        self.lib = self.tmp / "lib"
        self.lib.mkdir()
        paths.ensure_app_dirs(self.home)
        _make_image(self.lib / "a.jpg", (200, 80, 80))
        _make_image(self.lib / "b.png", (80, 160, 220))
        self.state = server.AppState(paths.config_file(self.home), self.home,
                                     log=lambda _m: None, load_last=False)
        self.state.open_library(str(self.lib), persist=False)

    def tearDown(self):
        shutil.rmtree(self.tmp, ignore_errors=True)

    def _warmer(self, **kwargs):
        opts = dict(build_thumbnail=server.build_thumbnail,
                    cache_path_fn=server.thumb_cache_path,
                    widths=(256,), idle_seconds=0.0, interval=0.01, poll_interval=0.05)
        opts.update(kwargs)
        return thumb_warmer.ThumbWarmer(self.state, **opts)

    def test_env_switch_widths_and_idle_resolution(self):
        self.assertTrue(thumb_warmer.env_enabled({}))
        self.assertTrue(thumb_warmer.env_enabled({"PHOTO_SORTER_THUMB_WARM": "1"}))
        for off in ("0", "false", "no", "off", "disable", "DISABLED"):
            self.assertFalse(thumb_warmer.env_enabled({"PHOTO_SORTER_THUMB_WARM": off}))
        self.assertEqual(thumb_warmer.resolve_widths(self.state, {}), (256,))
        self.assertEqual(
            thumb_warmer.resolve_widths(self.state,
                                        {"PHOTO_SORTER_THUMB_WARM_WIDTHS": "192, 256,9999,bad,640,256"}),
            (192, 256, 640))
        self.assertEqual(thumb_warmer.resolve_idle_seconds({}), 15.0)
        self.assertEqual(thumb_warmer.resolve_idle_seconds(
            {"PHOTO_SORTER_THUMB_WARM_IDLE": "2.5"}), 2.5)
        self.assertEqual(thumb_warmer.resolve_idle_seconds(
            {"PHOTO_SORTER_THUMB_WARM_IDLE": "bad"}), 15.0)

    def test_generates_missing_webp_when_idle_without_touching_originals(self):
        originals = {}
        for name in ("a.jpg", "b.png"):
            src = self.lib / name
            originals[name] = (src.read_bytes(), src.stat().st_mtime_ns)
        self.state.page_ping = 0.0
        warmer = self._warmer()
        warmer.start()
        self.assertTrue(_wait_until(lambda: warmer.status()["generated"] >= 2, 8.0),
                        warmer.status())
        stopped = warmer.stop(2.0)
        self.assertTrue(stopped)
        self.assertFalse(warmer.is_alive())
        status = warmer.status()
        self.assertEqual(status["generated"], 2)
        self.assertEqual(status["failed"], 0)
        self.assertEqual(status["widths"], [256])
        for name in ("a.jpg", "b.png"):
            # AppState.open_library 会把 root resolve() 成长路径（Windows 8.3 短路径如 RUNNER~1 会被展开），
            # 这里同步 resolve，确保缓存 SHA1 与 warmer 使用的 self.state.root / name 完全一致。
            src = (self.lib / name).resolve()
            cache = server.thumb_cache_path(self.state, src, 256)
            self.assertTrue(cache.is_file(), "缺少缓存：%s" % cache)
            raw = cache.read_bytes()
            self.assertEqual(raw[:4], b"RIFF")
            self.assertEqual(raw[8:12], b"WEBP")
            # 原图内容与 mtime 完全没被动过
            self.assertEqual((src.read_bytes(), src.stat().st_mtime_ns), originals[name])
        # 已有缓存时不重复生成
        warmer2 = self._warmer()
        warmer2.start()
        time.sleep(0.25)
        self.assertEqual(warmer2.status()["generated"], 0)
        self.assertTrue(warmer2.stop(2.0))

    def test_idle_gate_defers_while_page_recently_pinged(self):
        self.state.page_ping = time.time()
        warmer = self._warmer(idle_seconds=15.0)
        warmer.start()
        time.sleep(0.25)
        self.assertEqual(warmer.status()["generated"], 0)
        for name in ("a.jpg", "b.png"):
            cache = server.thumb_cache_path(self.state, (self.lib / name).resolve(), 256)
            self.assertFalse(cache.exists(), "页面刚活动过，不应开始预热")
        self.assertGreater(warmer.status()["idle_waits"], 0)
        # 页面闲置超过阈值后才开始温和生成
        self.state.page_ping = time.time() - 30.0
        self.assertTrue(_wait_until(lambda: warmer.status()["generated"] >= 1, 5.0),
                        warmer.status())
        self.assertTrue(warmer.stop(2.0))

    def test_thumb_lock_busy_yields_and_stop_is_prompt(self):
        self.state.page_ping = 0.0
        self.state.thumb_lock.acquire()
        warmer = self._warmer(poll_interval=0.2)
        warmer.start()
        time.sleep(0.35)
        st = warmer.status()
        self.assertEqual(st["generated"], 0)
        self.assertGreaterEqual(st["busy_skips"], 1)
        self.state.thumb_lock.release()
        self.assertTrue(_wait_until(lambda: warmer.status()["generated"] >= 1, 5.0),
                        warmer.status())
        t0 = time.time()
        self.assertTrue(warmer.stop(2.0))
        elapsed = time.time() - t0
        self.assertLess(elapsed, 1.5)
        self.assertFalse(warmer.is_alive())

    def test_stop_timeout_keeps_thread_reference_and_true_alive_status(self):
        self.state.page_ping = 0.0
        entered = threading.Event()
        release = threading.Event()

        def blocking_build(state, src, width, cache):
            entered.set()
            release.wait(5.0)
            return False

        warmer = self._warmer(build_thumbnail=blocking_build, interval=0.0, poll_interval=0.2)
        try:
            warmer.start()
            self.assertTrue(entered.wait(3.0), "预热线程未进入生成")
            stopped = warmer.stop(0.05)
            self.assertFalse(stopped)
            self.assertTrue(warmer.is_alive(), "join 超时后 is_alive 必须仍为 True")
            self.assertTrue(warmer.status()["alive"], "status() 必须如实反映线程仍存活")
        finally:
            release.set()
        self.assertTrue(warmer.stop(2.0))
        self.assertFalse(warmer.is_alive())
        self.assertFalse(warmer.status()["alive"])

    def test_disabled_warmer_does_not_start(self):
        warmer = self._warmer(enabled=False)
        self.assertIsNone(warmer.start())
        time.sleep(0.1)
        self.assertFalse(warmer.is_alive())
        self.assertEqual(warmer.status()["generated"], 0)

    def test_server_main_wires_warmer_and_generates_webp(self):
        port = _free_port()
        env = dict(os.environ)
        env["PHOTO_SORTER_THUMB_WARM"] = "1"
        env["PHOTO_SORTER_THUMB_WARM_IDLE"] = "0"
        env["PHOTO_SORTER_THUMB_WARM_WIDTHS"] = "256"
        env["PYTHONIOENCODING"] = "utf-8"
        proc = subprocess.Popen(
            [PY, "server.py", "--port", str(port), "--app-home", str(self.home),
             "--library", str(self.lib), "--no-open"],
            cwd=str(ROOT), env=env, stdout=subprocess.PIPE, stderr=subprocess.STDOUT,
            text=True, encoding="utf-8", errors="replace")
        try:
            deadline = time.time() + 15
            healthy = False
            while time.time() < deadline:
                try:
                    with urllib.request.urlopen(
                            "http://127.0.0.1:%d/api/health" % port, timeout=1.0) as r:
                        if json.loads(r.read().decode("utf-8")).get("ok"):
                            healthy = True
                            break
                except Exception:                               # noqa: BLE001
                    time.sleep(0.15)
            self.assertTrue(healthy, "服务未在 15s 内就绪")
            thumbs_dir = paths.thumb_dir(self.home)

            def _webps():
                if not thumbs_dir.is_dir():
                    return []
                return [p for p in thumbs_dir.rglob("*.webp") if p.is_file()]
            self.assertTrue(_wait_until(lambda: len(_webps()) >= 2, 8.0),
                            "后台预热未生成 .webp：%s" % list(thumbs_dir.rglob("*")))
            for p in _webps():
                raw = p.read_bytes()
                self.assertEqual(raw[:4], b"RIFF")
                self.assertEqual(raw[8:12], b"WEBP")
        finally:
            proc.terminate()
            try:
                proc.communicate(timeout=10)
            except subprocess.TimeoutExpired:
                proc.kill()
                proc.communicate()


if __name__ == "__main__":
    unittest.main()
