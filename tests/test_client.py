# -*- coding: utf-8 -*-
r"""桌面入口 / 运行期托管测试：退出判定、互斥体、作业对象、服务托管、
以及 `client_app.py --no-window` 的端到端启停（验证不强杀也不留孤儿）。

"""
from __future__ import annotations

import json
import os
import re
import shutil
import socket
import subprocess
import sys
import tempfile
import time
import unittest
from pathlib import Path
from unittest import mock

ROOT = Path(__file__).resolve().parents[1]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

import client_app  # noqa: E402
import paths       # noqa: E402
import runtime as rt  # noqa: E402
import server      # noqa: E402
import tray        # noqa: E402

PY = sys.executable


def port_closed(port, host="127.0.0.1"):
    try:
        with socket.create_connection((host, int(port)), timeout=0.5):
            return False
    except OSError:
        return True


def wait_client_service_port(log_path: Path, timeout=25.0):
    """从 client.log 里解析实际监听端口：首选端口被占时客户端会换随机端口。"""
    deadline = time.time() + timeout
    pattern = re.compile(r"服务地址：http://127\.0\.0\.1:(\d+)/")
    while time.time() < deadline:
        try:
            text = log_path.read_text(encoding="utf-8", errors="replace")
        except OSError:
            text = ""
        m = pattern.search(text)
        if m:
            return int(m.group(1))
        time.sleep(0.2)
    return None


class DecideExitTests(unittest.TestCase):
    def test_no_window_never_exits(self):
        self.assertIsNone(client_app.decide_exit(1000, 0, 0, False, None))

    def test_fresh_ping_keeps_running(self):
        self.assertIsNone(client_app.decide_exit(1000, 0, 980, True, True,
                                                 idle_limit=90, never_connected_limit=75))

    def test_stale_ping_exits(self):
        reason = client_app.decide_exit(1000, 0, 880, True, True,
                                        idle_limit=90, never_connected_limit=75)
        self.assertIsNotNone(reason)
        self.assertIn("心跳", reason)

    def test_dead_window_during_handoff_does_not_exit(self):
        # Edge 启动进程刚退出（进程交接期），心跳只停了 4 秒：不能误判窗口关闭
        self.assertIsNone(client_app.decide_exit(
            1000, 0, 996, True, False, idle_limit=90,
            never_connected_limit=75, window_visible=False))

    def test_dead_window_with_idle_over_8s_exits_fast(self):
        # 进程已不在且无可见窗口，心跳停 10 秒：立刻退出，不再死等 90s
        reason = client_app.decide_exit(
            1000, 0, 990, True, False, idle_limit=90,
            never_connected_limit=75, window_visible=False)
        self.assertIsNotNone(reason)
        self.assertIn("窗口已关闭", reason)
        self.assertIn("心跳", reason)

    def test_dead_window_without_visible_flag_exits_fast(self):
        # 向后兼容：不传 window_visible 时同样按 8s 快速退出
        reason = client_app.decide_exit(
            1000, 0, 990, True, False, idle_limit=90, never_connected_limit=75)
        self.assertIsNotNone(reason)
        self.assertIn("窗口已关闭", reason)

    def test_alive_window_still_waits_90s_fallback(self):
        # Edge 进程还在：即使没有可见窗口，也保持 90s 兜底，不提前退出
        self.assertIsNone(client_app.decide_exit(
            1000, 0, 980, True, True, idle_limit=90,
            never_connected_limit=75, window_visible=False))

    def test_dead_process_with_visible_window_keeps_running(self):
        # 进程交接但应用窗口仍可见：不按 8s 快速退出
        self.assertIsNone(client_app.decide_exit(
            1000, 0, 990, True, False, idle_limit=90,
            never_connected_limit=75, window_visible=True))

    def test_has_existing_window_returns_bool(self):
        self.assertIsInstance(client_app.has_existing_window(), bool)

    def test_window_died_before_any_ping(self):
        reason = client_app.decide_exit(100, 0, 0, False, False,
                                        idle_limit=90, never_connected_limit=75)
        self.assertIsNotNone(reason)
        self.assertIn("窗口进程已退出", reason)

    def test_still_loading_within_grace(self):
        self.assertIsNone(client_app.decide_exit(50, 0, 0, False, True,
                                                 idle_limit=90, never_connected_limit=75))

    def test_never_connected_timeout(self):
        reason = client_app.decide_exit(100, 0, 0, False, True,
                                        idle_limit=90, never_connected_limit=75)
        self.assertIsNotNone(reason)
        self.assertIn("没收到页面心跳", reason)

    def test_page_idle_default_is_90(self):
        self.assertEqual(client_app.PAGE_IDLE_EXIT_SEC, 90)

    def test_service_dead_exits_even_without_window(self):
        reason = client_app.decide_exit(100, 0, 0, False, None,
                                        service_alive=False, service_exit=1)
        self.assertIsNotNone(reason)
        self.assertIn("本地服务已退出", reason)

    def test_exit_code_mapping(self):
        window = object()
        self.assertEqual(client_app.exit_code_for(
            "本地服务已退出（exit=1），客户端收摊", False, window), 3)
        self.assertEqual(client_app.exit_code_for("窗口进程已退出且页面从未连上", False, window), 4)
        self.assertEqual(client_app.exit_code_for(
            "开了窗口但 75s 内没收到页面心跳", False, window), 4)
        self.assertEqual(client_app.exit_code_for(
            "到达 --seconds 限定时间，自动退出", False, window), 0)
        self.assertEqual(client_app.exit_code_for(
            "页面心跳断了 100s（窗口已关闭）", True, window), 0)
        self.assertEqual(client_app.exit_code_for(None, False, None), 0)

    def test_tray_mode_keeps_alive_when_window_closed(self):
        # 托盘模式：Edge 进程退出且心跳断超过 8 秒 → 不再退出（主循环转入托盘保活）
        self.assertIsNone(client_app.decide_exit(
            1000, 0, 990, True, False, idle_limit=90,
            never_connected_limit=75, window_visible=False, tray_mode=True))
        # 托盘模式：即使心跳超 90s 也不退出
        self.assertIsNone(client_app.decide_exit(
            2000, 0, 1800, True, True, idle_limit=90,
            never_connected_limit=75, window_visible=True, tray_mode=True))
        # 但 window_closed_reason 仍能识别窗口已关闭，供主循环记录并转托盘
        reason = client_app.window_closed_reason(
            1000, 0, 990, True, False, window_visible=False)
        self.assertIsNotNone(reason)
        self.assertIn("窗口已关闭", reason)
        self.assertIn("心跳", reason)

    def test_tray_mode_service_death_still_exits(self):
        reason = client_app.decide_exit(
            1000, 0, 999, True, False, idle_limit=90, window_visible=False,
            service_alive=False, service_exit=1, tray_mode=True)
        self.assertIsNotNone(reason)
        self.assertIn("本地服务已退出", reason)


class TrayTests(unittest.TestCase):
    def setUp(self):
        self.tmp = Path(tempfile.mkdtemp(prefix="photo-sorter-tray-"))

    def tearDown(self):
        shutil.rmtree(self.tmp, ignore_errors=True)

    def test_menu_action_mapping(self):
        self.assertEqual(tray.menu_action(tray.IDM_OPEN), "open")
        self.assertEqual(tray.menu_action(tray.IDM_COPY_PAIRING), "copy")
        self.assertEqual(tray.menu_action(tray.IDM_EXIT), "exit")
        self.assertIsNone(tray.menu_action(0))
        self.assertIsNone(tray.menu_action(999))
        self.assertIn("退出程序", tray.MENU_LABELS[tray.IDM_EXIT])
        self.assertIn("停止后台服务", tray.MENU_LABELS[tray.IDM_EXIT])

    def test_tray_window_class_scoped_by_app_home(self):
        a = tray.tray_window_class(self.tmp / "a")
        b = tray.tray_window_class(self.tmp / "b")
        self.assertTrue(a.startswith("PhotoSorterTrayHost_"))
        self.assertNotEqual(a, b)

    def test_second_instance_notifies_tray_to_reopen_without_window(self):
        """无 Edge 窗口的托盘后台实例：单实例第二次启动必须通知它重新打开主窗口。"""
        home = self.tmp / "home-no-window"
        tray_icon = tray.TrayIcon(home, enable_icon=False)
        try:
            self.assertTrue(tray_icon.start(5.0), tray_icon.error)
            self.assertGreater(tray_icon.hwnd, 0)
            self.assertEqual(tray.find_tray_window(home), tray_icon.hwnd)
            how = client_app.activate_existing_instance(home)
            self.assertEqual(how, "notified_tray")
            acts = []
            deadline = time.time() + 2.0
            while time.time() < deadline and "open" not in acts:
                acts.extend(tray_icon.drain_actions())
                time.sleep(0.05)
            self.assertIn("open", acts)
        finally:
            tray_icon.stop(3.0)
        # 托盘实例停止后隐藏窗口销毁，不会误报已通知
        self.assertEqual(tray.find_tray_window(home), 0)
        self.assertFalse(tray.notify_tray_activate(home))
        self.assertEqual(client_app.activate_existing_instance(home, focus_fn=lambda: False),
                         "none")

    def test_tray_menu_exit_dispatches_exit_action(self):
        """右键菜单「退出程序（停止后台服务）」→ 主循环收到 exit 动作并映射为退出原因。"""
        home = self.tmp / "home-exit"
        tray_icon = tray.TrayIcon(home, enable_icon=False)
        try:
            self.assertTrue(tray_icon.start(5.0), tray_icon.error)
            self.assertEqual(tray_icon.dispatch_menu_command(tray.IDM_EXIT), "exit")
            acts = tray_icon.drain_actions()
            self.assertEqual(acts, ["exit"])
            reason = client_app.tray_exit_reason(acts[0])
            self.assertIn("托盘菜单", reason)
            self.assertIn("退出程序", reason)
            self.assertEqual(client_app.exit_code_for(reason, True, object()), 0)
            self.assertEqual(client_app.tray_exit_reason("open"), "")
            self.assertEqual(client_app.tray_exit_reason("copy"), "")
        finally:
            tray_icon.stop(3.0)

    def test_format_pairing_info(self):
        status = {
            "enabled": True, "registered": True,
            "code": "ABC123", "pin": "246810",
            "bridge_url": "https://your-bridge.example.com:8799",
            "sessions": 2, "authed_sessions": 1,
            "udp_tunnel": {"enabled": True, "port": 57400},
        }
        text = client_app.format_pairing_info(status)
        for token in ("ABC123", "246810", "已连上搭桥服务",
                      "https://your-bridge.example.com:8799", "手机会话：2（已认证 1）",
                      "UDP 隧道端口：57400"):
            self.assertIn(token, text)
        off = client_app.format_pairing_info({"enabled": False})
        self.assertIn("未启用", off)
        self.assertNotIn("UDP 隧道端口", off)
        self.assertEqual(client_app.format_pairing_info(None), "")

    def test_no_tray_cli_flag(self):
        r = subprocess.run([PY, str(ROOT / "client_app.py"), "--help"],
                           cwd=str(ROOT), capture_output=True, text=True,
                           encoding="utf-8", errors="replace", timeout=20)
        self.assertEqual(r.returncode, 0, r.stdout + r.stderr)
        self.assertIn("--no-tray", r.stdout)


class ServeModeTests(unittest.TestCase):
    def test_split_serve_argv_extracts_server_args(self):
        serve, rest = client_app.split_serve_argv(["--serve", "--port", "1234", "--no-open"])
        self.assertTrue(serve)
        self.assertEqual(rest, ["--port", "1234", "--no-open"])
        serve, rest = client_app.split_serve_argv(["--no-window", "--seconds", "5"])
        self.assertFalse(serve)
        self.assertEqual(rest, ["--no-window", "--seconds", "5"])

    def test_main_serve_dispatches_to_server_main(self):
        with mock.patch("server.main", return_value=7) as mocked:
            rc = client_app.main(["--serve", "--port", "1234", "--no-open",
                                  "--app-home", "C:/tmp/home", "--library", "C:/tmp/lib"])
        self.assertEqual(rc, 7)
        mocked.assert_called_once_with(["--port", "1234", "--no-open",
                                        "--app-home", "C:/tmp/home", "--library", "C:/tmp/lib"])


class FrozenModeTests(unittest.TestCase):
    def setUp(self):
        self.tmp = Path(tempfile.mkdtemp(prefix="photo-sorter-frozen-"))
        self.home = self.tmp / "home"
        self.lib = self.tmp / "lib"
        self.lib.mkdir()
        paths.ensure_app_dirs(self.home)

    def tearDown(self):
        shutil.rmtree(self.tmp, ignore_errors=True)

    def test_frozen_supervisor_command_uses_serve_self_call(self):
        sup = rt.Supervisor(ROOT / "server.py", ROOT, paths.log_dir(self.home), self.home,
                            port=23123, library=str(self.lib))
        with mock.patch.object(rt, "is_frozen", return_value=True):
            svc = sup._make_service(23123)
            cmd = svc.build_command(foreground=False)
        self.assertEqual(cmd[0], sys.executable)
        self.assertEqual(cmd[1], "--serve")
        self.assertNotIn(str(ROOT / "server.py"), cmd)
        self.assertFalse(any("pythonw" in str(part).lower() for part in cmd))
        self.assertEqual(cmd[2:4], ["--port", "23123"])
        self.assertIn("--app-home", cmd)
        self.assertIn("--no-open", cmd)
        self.assertEqual(cmd[-2:], ["--library", str(self.lib)])

    def test_non_frozen_supervisor_command_runs_server_script(self):
        sup = rt.Supervisor(ROOT / "server.py", ROOT, paths.log_dir(self.home), self.home,
                            port=23124, library=str(self.lib))
        with mock.patch.object(rt, "is_frozen", return_value=False):
            svc = sup._make_service(23124)
            cmd = svc.build_command(foreground=True)
        self.assertEqual(cmd[0], sys.executable)
        self.assertEqual(cmd[1], str(ROOT / "server.py"))
        self.assertNotIn("--serve", cmd)
        self.assertIn("23124", cmd)

    def test_frozen_resource_root_prefers_meipass(self):
        meipass = self.tmp / "meipass"
        (meipass / "web").mkdir(parents=True)
        (meipass / "web" / "index.html").write_text("ok", encoding="utf-8")
        with mock.patch.object(paths, "is_frozen", return_value=False):
            self.assertEqual(paths.resource_root(), paths.PROJECT_ROOT)
        with mock.patch.object(paths, "is_frozen", return_value=True), \
                mock.patch.object(paths.sys, "_MEIPASS", str(meipass), create=True):
            self.assertEqual(paths.resource_root(), meipass)
            self.assertEqual(server.static_dir(), meipass / "web")
        self.assertEqual(server.static_dir(), paths.PROJECT_ROOT / "web")


class EdgeWindowTests(unittest.TestCase):
    def setUp(self):
        self.tmp = Path(tempfile.mkdtemp(prefix="photo-sorter-edge-"))

    def tearDown(self):
        shutil.rmtree(self.tmp, ignore_errors=True)

    def test_build_args_has_no_address_bar_and_antithrottle_flags(self):
        profile = self.tmp / "edge-profile"
        win = client_app.EdgeWindow("http://127.0.0.1:8795/", edge=PY, profile_dir=profile)
        args = win.build_args()
        joined = " ".join(args)
        self.assertIn("--app=http://127.0.0.1:8795/", args)
        self.assertIn("--user-data-dir=%s" % profile, args)
        self.assertIn("--disable-background-timer-throttling", args)
        self.assertIn("--disable-renderer-backgrounding", args)
        self.assertIn("--disable-backgrounding-occluded-windows", args)
        self.assertNotIn("--new-window", joined)
        self.assertIn(str(profile), joined)

    def test_launch_fails_cleanly_without_edge(self):
        win = client_app.EdgeWindow("http://127.0.0.1:1/", edge=self.tmp / "no-edge.exe",
                                    profile_dir=self.tmp / "p")
        with self.assertRaises(FileNotFoundError):
            win.launch()


class MutexTests(unittest.TestCase):
    def test_mutex_name_is_stable_and_scoped(self):
        a = rt.instance_mutex_name(r"C:\Users\x\AppData\Local\PhotoSorter")
        b = rt.instance_mutex_name(r"C:\Users\x\AppData\Local\PhotoSorter")
        c = rt.instance_mutex_name(r"C:\Users\x\AppData\Local\OtherApp")
        self.assertTrue(a.startswith(r"Local\PhotoSorter-Client-"))
        self.assertEqual(a, b)
        self.assertNotEqual(a, c)
        self.assertEqual(len(a.rsplit("-", 1)[-1]), 12)

    def test_second_acquire_fails_until_release(self):
        name = r"Local\PhotoSorter-Test-%d" % os.getpid()
        first = rt.InstanceLock(name=name)
        second = rt.InstanceLock(name=name)
        self.assertTrue(first.acquire())
        try:
            self.assertFalse(second.acquire())
        finally:
            first.release()
        third = rt.InstanceLock(name=name)
        self.assertTrue(third.acquire())
        third.release()


class JobObjectTests(unittest.TestCase):
    def test_close_job_kills_child(self):
        job = rt.KillOnCloseJob()
        self.assertTrue(job.usable, "作业对象不可用：%s" % job.error)
        proc = subprocess.Popen([PY, "-c", "import time; time.sleep(60)"])
        try:
            self.assertTrue(job.assign(proc), "AssignProcessToJobObject 失败：%s" % job.error)
            self.assertIsNone(proc.poll())
            job.close()
            proc.wait(timeout=10)
            self.assertIsNotNone(proc.poll())
        finally:
            if proc.poll() is None:
                proc.kill()
            job.close()


class SupervisorTests(unittest.TestCase):
    def setUp(self):
        self.tmp = Path(tempfile.mkdtemp(prefix="photo-sorter-sup-"))
        self.home = self.tmp / "home"
        self.lib = self.tmp / "lib"
        self.lib.mkdir()
        (self.lib / "a.jpg").write_bytes(b"\xff\xd8\xff\xe0test")
        paths.ensure_app_dirs(self.home)

    def tearDown(self):
        shutil.rmtree(self.tmp, ignore_errors=True)

    def test_start_health_and_stop(self):
        port = paths.free_port(0)
        sup = rt.Supervisor(ROOT / "server.py", ROOT, paths.log_dir(self.home), self.home,
                            port=port, library=str(self.lib))
        try:
            svc = sup.start()
        except Exception:
            sup.stop()
            raise
        try:
            self.assertEqual(svc.port, port)
            self.assertGreater(svc.proc.pid, 0)
            self.assertFalse(port_closed(port))
            data = rt.http_json("http://127.0.0.1:%d/api/state" % port)
            self.assertEqual(data["counts"]["total"], 1)
            st = sup.state()
            self.assertTrue(st["job_usable"])
            self.assertTrue(st["job_assigned"])
        finally:
            pid = svc.proc.pid
            sup.stop()
        time.sleep(0.8)
        self.assertTrue(port_closed(port))
        self.assertGreater(pid, 0)


class ClientEndToEndTests(unittest.TestCase):
    def setUp(self):
        self.tmp = Path(tempfile.mkdtemp(prefix="photo-sorter-e2e-"))
        self.home = self.tmp / "home"
        self.lib = self.tmp / "lib"
        self.lib.mkdir()
        (self.lib / "a.jpg").write_bytes(b"\x89PNG\r\n\x1a\n" + b"x" * 64)

    def tearDown(self):
        shutil.rmtree(self.tmp, ignore_errors=True)

    def test_no_window_runs_and_exits_cleanly(self):
        port = paths.free_port(0)
        env = dict(os.environ)
        env["PYTHONIOENCODING"] = "utf-8"
        proc = subprocess.Popen(
            [PY, str(ROOT / "client_app.py"), "--no-window", "--seconds", "5",
             "--port", str(port), "--app-home", str(self.home), "--library", str(self.lib),
             "--no-single-instance"],
            cwd=str(ROOT), env=env, stdout=subprocess.PIPE, stderr=subprocess.STDOUT,
            text=True, encoding="utf-8", errors="replace")
        try:
            service_port = wait_client_service_port(self.home / "logs" / "client.log")
            self.assertIsNotNone(service_port, "客户端日志里没出现服务地址")
            deadline = time.time() + 25
            healthy = False
            while time.time() < deadline and proc.poll() is None:
                try:
                    d = rt.http_json("http://127.0.0.1:%d/api/state" % service_port, timeout=1.0)
                    if d.get("counts", {}).get("total") == 1:
                        healthy = True
                        break
                except Exception:                               # noqa: BLE001
                    time.sleep(0.25)
            self.assertTrue(healthy, "客户端没能在限时内把服务起起来")
            out, _ = proc.communicate(timeout=40)
        finally:
            if proc.poll() is None:
                proc.kill()
                proc.communicate()
        self.assertEqual(proc.returncode, 0, out)
        self.assertIn("退出原因", out)
        self.assertIn("到达 --seconds 限定时间", out)
        time.sleep(0.8)
        self.assertTrue(port_closed(service_port), "客户端退出后服务端口仍在监听（孤儿进程）")
        log = (self.home / "logs" / "client.log").read_text(encoding="utf-8")
        self.assertIn("服务就绪", log)
        server_log = (self.home / "logs" / "server.log").read_text(encoding="utf-8", errors="replace")
        self.assertIn("已启动", server_log)

    def test_service_death_makes_client_exit_3_not_zombie(self):
        """服务被外力杀掉时，客户端必须立刻收摊并返回 3，不能死占互斥体。"""
        port = paths.free_port(0)
        env = dict(os.environ)
        env["PYTHONIOENCODING"] = "utf-8"
        proc = subprocess.Popen(
            [PY, str(ROOT / "client_app.py"), "--no-window", "--seconds", "40",
             "--port", str(port), "--app-home", str(self.home), "--library", str(self.lib),
             "--no-single-instance"],
            cwd=str(ROOT), env=env, stdout=subprocess.PIPE, stderr=subprocess.STDOUT,
            text=True, encoding="utf-8", errors="replace")
        out = ""
        try:
            service_port = wait_client_service_port(self.home / "logs" / "client.log")
            self.assertIsNotNone(service_port, "客户端日志里没出现服务地址")
            deadline = time.time() + 25
            server_pid = None
            while time.time() < deadline and proc.poll() is None:
                try:
                    data = rt.http_json("http://127.0.0.1:%d/api/health" % service_port, timeout=1.0)
                    server_pid = data.get("pid")
                    if server_pid:
                        break
                except Exception:                           # noqa: BLE001
                    time.sleep(0.25)
            self.assertTrue(server_pid, "客户端没能在限时内把服务起起来")
            killed = subprocess.run(["taskkill", "/PID", str(server_pid), "/F"],
                                    capture_output=True, text=True,
                                    encoding="utf-8", errors="replace")
            self.assertEqual(killed.returncode, 0, killed.stderr)
            try:
                out, _ = proc.communicate(timeout=30)
            except subprocess.TimeoutExpired:
                logp = self.home / "logs" / "client.log"
                if logp.exists():
                    print("--- client.log ---\n" + logp.read_text(encoding="utf-8")[-3000:])
                raise
        finally:
            if proc.poll() is None:
                proc.kill()
                out, _ = proc.communicate()
        self.assertEqual(proc.returncode, 3, out)
        self.assertIn("本地服务已退出", out)
        time.sleep(0.5)
        self.assertTrue(port_closed(service_port), "服务死后客户端退出，但端口仍在监听")

    def test_invalid_library_does_not_crash_client(self):
        port = paths.free_port(0)
        env = dict(os.environ)
        env["PYTHONIOENCODING"] = "utf-8"
        proc = subprocess.run(
            [PY, str(ROOT / "client_app.py"), "--no-window", "--seconds", "3",
             "--port", str(port), "--app-home", str(self.home),
             "--library", str(self.tmp / "does-not-exist"), "--no-single-instance"],
            cwd=str(ROOT), env=env, capture_output=True, text=True, encoding="utf-8",
            errors="replace", timeout=40)
        self.assertEqual(proc.returncode, 0, proc.stdout + proc.stderr)
        server_log = (self.home / "logs" / "server.log").read_text(encoding="utf-8", errors="replace")
        self.assertIn("打开图库失败", server_log)


if __name__ == "__main__":
    unittest.main(verbosity=2)
