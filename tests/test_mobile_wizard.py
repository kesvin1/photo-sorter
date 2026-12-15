# -*- coding: utf-8 -*-
"""PC 端「手机外网连接分步配置向导」与 TURN / 信标连通性接口测试。"""
from __future__ import annotations

import base64
import hashlib
import hmac
import json
import socket
import tempfile
import threading
import unittest
import urllib.error
import urllib.request
from pathlib import Path

import config as config_mod
import paths
import server


def _free_port() -> int:
    s = socket.socket()
    try:
        s.bind(("127.0.0.1", 0))
        return s.getsockname()[1]
    finally:
        s.close()


class FakeP2P:
    """给向导测试用的最小 P2P 宿主桩：所有 5 层信息齐全（TURN 由 config 另行保存）。"""

    def __init__(self, port: int):
        self.enabled = True
        self.registered = True
        self.extra_ice_servers = []
        self.bridge_url = "http://127.0.0.1:%d" % port
        self.code = "WIZCODE23456"
        self.pin = "WizardPass!42"
        self.signal_mode = "public"
        self.custom_bridge_url = ""
        self.last_error = ""
        self.sessions = 0
        self.authed_sessions = 0
        self.host_page_alive = True
        self.host_page_ready = True

    def status_payload(self):
        return {
            "ok": True, "enabled": True, "readonly": True,
            "bridge_url": self.bridge_url, "code": self.code, "pin": self.pin,
            "signal_mode": self.signal_mode, "custom_bridge_url": self.custom_bridge_url,
            "registered": True, "reachable": True, "code_persisted": True,
            "expires_in": 0, "sessions": 0, "authed_sessions": 0,
            "host_page_alive": True, "host_page_ready": True, "last_error": "",
            "udp_tunnel": {
                "ok": True, "enabled": True, "port": 54321,
                "ports": {"ipv4": 54321, "ipv6": 54321},
                "protocol": "photo-sorter-udp-v1", "version": 1,
                "pubkey_alg": "ECDH-P256", "pubkey_fingerprint": "ab:cd:ef:01",
                "aead": "AES-256-GCM", "kdf": "HKDF-SHA256",
                "candidates": [
                    {"kind": "lan_ipv4", "host": "192.168.1.10", "port": 54321},
                    {"kind": "srflx_ipv4", "host": "203.0.113.10", "port": 45678},
                    {"kind": "global_ipv6", "host": "2001:db8::1234", "port": 54321},
                ],
                "srflx": {"ipv4": {"ip": "203.0.113.10", "port": 45678,
                                    "server": "stun:stun.l.google.com:19302"}},
                "sessions": 0, "authed_sessions": 0, "active_streams": 0,
                "last_error": "",
            },
        }

    def host_config_payload(self):
        ice = list(getattr(self, "ice_servers", None) or []) + list(self.extra_ice_servers or [])
        return {"ok": True, "bridge_url": self.bridge_url, "code": self.code,
                "host_secret": "a" * 32, "ice_servers": ice}


class TurnConfigUnitTests(unittest.TestCase):
    def test_turn_url_validation_and_normalization(self):
        cfg = config_mod.Config(Path(tempfile.mkdtemp(prefix="ps-turn-")) / "config.json")
        res = cfg.set_mobile_turn(
            "turn:203.0.113.9:3478?transport=udp, turns:198.51.100.7:5349",
            "user:secret")
        self.assertTrue(res["configured"])
        self.assertEqual(res["urls"], ["turn:203.0.113.9:3478?transport=udp",
                                      "turns:198.51.100.7:5349"])
        self.assertTrue(cfg.mobile_turn_secret() == "user:secret")
        with self.assertRaises(config_mod.ConfigError):
            cfg.set_mobile_turn("http://not-a-turn.example:3478", "")
        with self.assertRaises(config_mod.ConfigError):
            cfg.set_mobile_turn("turn:a:1,turn:b:1,turn:c:1,turn:d:1,turn:e:1", "")

    def test_build_turn_ice_servers_static_and_shared_secret(self):
        cfg = config_mod.Config(Path(tempfile.mkdtemp(prefix="ps-turn-")) / "config.json")
        self.assertEqual(server.build_turn_ice_servers(cfg), [])
        cfg.set_mobile_turn("turn:203.0.113.9:3478", "alice:pa55")
        ice = server.build_turn_ice_servers(cfg)
        self.assertEqual(ice[0]["urls"], ["turn:203.0.113.9:3478"])
        self.assertEqual(ice[0]["username"], "alice")
        self.assertEqual(ice[0]["credential"], "pa55")
        cfg.set_mobile_turn("turn:203.0.113.9:3478", "sharedsecret")
        ice2 = server.build_turn_ice_servers(cfg)
        user = ice2[0]["username"]
        self.assertTrue(user.endswith(":photosorter"))
        expected = base64.b64encode(
            hmac.new(b"sharedsecret", user.encode(), hashlib.sha1).digest()).decode()
        self.assertEqual(ice2[0]["credential"], expected)
        # 合并进 P2P 宿主 ice_servers（去重且不破坏原 bridge 下发项）
        fake = FakeP2P(8799)
        fake.ice_servers = [{"urls": ["stun:stun.l.google.com:19302"]}]
        fake.extra_ice_servers = ice2
        self.assertEqual(len(fake.host_config_payload()["ice_servers"]), 2)
        host = server.__dict__  # noqa: F841 - keep module imported


class MobileWizardApiTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.tmp = Path(tempfile.mkdtemp(prefix="ps-wiz-api-"))
        cls.state = server.AppState(paths.config_file(cls.tmp), cls.tmp,
                                    log=lambda m: None, load_last=False)
        cls.httpd = server.make_server(cls.state, port=0)
        cls.port = cls.httpd.server_address[1]
        cls.httpd.p2p_host = FakeP2P(cls.port)
        cls.thread = threading.Thread(target=cls.httpd.serve_forever,
                                      kwargs={"poll_interval": 0.05}, daemon=True)
        cls.thread.start()
        cls.base = "http://127.0.0.1:%d" % cls.port

    @classmethod
    def tearDownClass(cls):
        cls.httpd.shutdown()
        cls.httpd.server_close()

    def _get(self, path):
        with urllib.request.urlopen(self.base + path, timeout=5) as r:
            return json.loads(r.read().decode("utf-8"))

    def _post(self, path, body, header=True):
        headers = {"Content-Type": "application/json"}
        if header:
            headers["X-PhotoSorter"] = "1"
        req = urllib.request.Request(self.base + path, data=json.dumps(body).encode("utf-8"),
                                     headers=headers, method="POST")
        try:
            with urllib.request.urlopen(req, timeout=6) as r:
                return r.status, json.loads(r.read().decode("utf-8"))
        except urllib.error.HTTPError as e:
            return e.code, json.loads(e.read().decode("utf-8"))

    def test_lan_info_includes_turn_and_signal_fields(self):
        data = self._get("/api/lan/info")
        self.assertTrue(data["ok"])
        self.assertIn("turn", data)
        self.assertIn("signal_mode", data["p2p"])

    def test_turn_save_preserve_secret_and_clear(self):
        code, res = self._post("/api/p2p/turn",
                               {"urls": "turn:203.0.113.9:3478", "secret": "user:pass1"})
        self.assertEqual(code, 200)
        self.assertTrue(res["turn"]["configured"])
        self.assertTrue(res["turn"]["has_secret"])
        fake = self.httpd.p2p_host
        self.assertEqual(len(fake.extra_ice_servers), 1)
        self.assertEqual(fake.extra_ice_servers[0]["username"], "user")
        # 修改 URL 但不传 secret → 保留原凭据
        code, res = self._post("/api/p2p/turn", {"urls": "turn:203.0.113.9:3479?transport=tcp"})
        self.assertEqual(code, 200)
        self.assertTrue(res["turn"]["has_secret"])
        self.assertEqual(fake.extra_ice_servers[0]["credential"], "pass1")
        # 清空
        code, res = self._post("/api/p2p/turn", {"urls": "", "secret": ""})
        self.assertEqual(code, 200)
        self.assertFalse(res["turn"]["configured"])
        self.assertEqual(fake.extra_ice_servers, [])
        # 非法 URL → 400
        code, res = self._post("/api/p2p/turn", {"urls": "http://bad.example", "secret": ""})
        self.assertEqual(code, 400)

    def test_signal_test_public_and_custom(self):
        code, res = self._post("/api/p2p/signal-test", {"bridge_url": "public"})
        self.assertEqual(code, 200)
        self.assertTrue(res["ok"])
        code, res = self._post("/api/p2p/signal-test", {"bridge_url": "ftp://bad.example"})
        self.assertEqual(code, 400)
        # 本地起一个假 bridge /bridge/health 供连通性测试
        from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

        class H(BaseHTTPRequestHandler):
            def do_GET(self):
                if self.path == "/bridge/health":
                    body = json.dumps({"ok": True, "service": "fake-bridge",
                                       "version": 9, "active_rooms": 0}).encode()
                    self.send_response(200)
                    self.send_header("Content-Type", "application/json")
                    self.send_header("Content-Length", str(len(body)))
                    self.end_headers()
                    self.wfile.write(body)
                else:
                    self.send_response(404)
                    self.end_headers()

            def log_message(self, *a):
                pass

        httpd = ThreadingHTTPServer(("127.0.0.1", 0), H)
        pt = httpd.server_address[1]
        threading.Thread(target=httpd.serve_forever, daemon=True).start()
        try:
            code, res = self._post("/api/p2p/signal-test",
                                   {"bridge_url": "http://127.0.0.1:%d" % pt})
            self.assertEqual(code, 200)
            self.assertTrue(res["ok"])
            self.assertEqual(res["health"]["service"], "fake-bridge")
        finally:
            httpd.shutdown()
            httpd.server_close()
        # 不可达地址返回 ok:false + 友好错误（不抛 500）
        dead = _free_port()
        code, res = self._post("/api/p2p/signal-test",
                               {"bridge_url": "http://127.0.0.1:%d" % dead})
        self.assertEqual(code, 200)
        self.assertFalse(res["ok"])
        self.assertIn("无法连通信标", res["error"])


class MobileWizardUiTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        try:
            from playwright.sync_api import sync_playwright  # noqa: F401
        except Exception:
            raise unittest.SkipTest("缺少 playwright")
        cls.tmp = Path(tempfile.mkdtemp(prefix="ps-wiz-ui-"))
        cls.state = server.AppState(paths.config_file(cls.tmp), cls.tmp,
                                    log=lambda m: None, load_last=False)
        cls.httpd = server.make_server(cls.state, port=0)
        cls.port = cls.httpd.server_address[1]
        cls.httpd.p2p_host = FakeP2P(cls.port)
        cls.thread = threading.Thread(target=cls.httpd.serve_forever,
                                      kwargs={"poll_interval": 0.05}, daemon=True)
        cls.thread.start()
        cls.base = "http://127.0.0.1:%d" % cls.port

    @classmethod
    def tearDownClass(cls):
        cls.httpd.shutdown()
        cls.httpd.server_close()

    def _run(self, fn):
        from playwright.sync_api import sync_playwright
        pw = sync_playwright().start()
        browser = None
        try:
            try:
                browser = pw.chromium.launch(channel="msedge", headless=True)
            except Exception:
                browser = pw.chromium.launch(headless=True)
            ctx = browser.new_context(viewport={"width": 1280, "height": 900})
            page = ctx.new_page()
            errors = []
            page.on("pageerror", lambda e: errors.append(str(e)))
            page.goto(self.base + "/", wait_until="load")
            page.click("#btn-mobile-connect")
            page.wait_for_selector("#mobile-connect-modal:not(.hidden)", timeout=8000)
            page.wait_for_selector("#mc-wizard .mc-wiz-body .mc-wiz-step-title", timeout=8000)
            out = fn(page) or {}
            out["errors"] = errors
            return out
        finally:
            if browser is not None:
                browser.close()
            pw.stop()

    def test_wizard_five_steps_skip_and_summary(self):
        def body(page):
            page.evaluate("() => { try { localStorage.removeItem('ps_mobile_wizard_v1'); } catch (_) {} }")
            page.reload(wait_until="load")
            page.click("#btn-mobile-connect")
            page.wait_for_selector("#mc-wizard .mc-wiz-step-title", timeout=8000)
            assert "每多配置一层，外网就多一个兜底通道" in page.inner_text("#mc-wizard")
            steps_seen = []
            steps_seen.append(page.inner_text("#mc-wiz-body .mc-wiz-step-title"))
            # 第 1 步：公共/自定义按钮都在
            assert page.locator("#mc-wiz-public").count() == 1
            assert page.locator("#mc-wiz-custom").count() == 1
            page.click("#mc-wiz-next")
            page.wait_for_function("() => document.querySelector('#mc-wiz-body .mc-wiz-step-title').textContent.includes('第 2 步')")
            steps_seen.append(page.inner_text("#mc-wiz-body .mc-wiz-step-title"))
            assert "WIZCODE23456" in page.inner_text("#mc-wiz-body")
            assert "WizardPass!42" in page.inner_text("#mc-wiz-body")
            assert page.locator("#mc-wiz-qr svg").count() == 1
            assert "记住密码" in page.inner_text("#mc-wiz-body")
            page.click("#mc-wiz-next")
            page.wait_for_function("() => document.querySelector('#mc-wiz-body .mc-wiz-step-title').textContent.includes('第 3 步')")
            steps_seen.append(page.inner_text("#mc-wiz-body .mc-wiz-step-title"))
            t3 = page.inner_text("#mc-wiz-body")
            assert "54321" in t3 and "203.0.113.10:45678" in t3 and "锥型 NAT" in t3
            assert page.locator("#mc-wiz-copy-fw").count() == 1
            page.click("#mc-wiz-next")
            page.wait_for_function("() => document.querySelector('#mc-wiz-body .mc-wiz-step-title').textContent.includes('第 4 步')")
            steps_seen.append(page.inner_text("#mc-wiz-body .mc-wiz-step-title"))
            t4 = page.inner_text("#mc-wiz-body")
            assert "TURN" in t4 and "可跳过" in t4
            assert page.locator("#mc-wiz-turn-urls").count() == 1
            assert page.locator("#mc-wiz-turn-secret").count() == 1
            # 第 4 步点「跳过」
            page.click("#mc-wiz-skip")
            page.wait_for_function("() => document.querySelector('#mc-wiz-body .mc-wiz-step-title').textContent.includes('第 5 步')")
            steps_seen.append(page.inner_text("#mc-wiz-body .mc-wiz-step-title"))
            t5 = page.inner_text("#mc-wiz-body")
            assert "2001:db8::1234" in t5 and "IPv6" in t5
            page.click("#mc-wiz-next")
            page.wait_for_function("() => document.querySelector('#mc-wiz-body .mc-wiz-step-title').textContent.includes('配置汇总')")
            t6 = page.inner_text("#mc-wiz-body")
            assert page.locator(".mc-wiz-sum-item").count() == 5
            assert "已就绪" in t6 and "已跳过" in t6
            assert "每多配置一层，外网就多一个兜底通道" in t6
            # 汇总可回到第 1 步重新补配
            page.click("#mc-wiz-redo")
            page.wait_for_function("() => document.querySelector('#mc-wiz-body .mc-wiz-step-title').textContent.includes('第 1 步')")
            # 第 1 步点「跳过」→ 第 2 步，再直接点进度圆点回汇总
            page.click("#mc-wiz-skip")
            page.wait_for_function("() => document.querySelector('#mc-wiz-body .mc-wiz-step-title').textContent.includes('第 2 步')")
            page.click(".mc-wiz-dot[data-wiz-step='6']")
            page.wait_for_function("() => document.querySelector('#mc-wiz-body .mc-wiz-step-title').textContent.includes('配置汇总')")
            assert page.locator(".mc-wiz-sum-item").count() == 5
            # 重新配置后未点跳过的未配置层（TURN 留空）显示「未配置」，与主动跳过的「已跳过」区分
            t6b = page.inner_text("#mc-wiz-body")
            assert "未配置" in t6b
            return {"steps": steps_seen}

        out = self._run(body)
        self.assertEqual(len(out["steps"]), 5)
        self.assertEqual(out["errors"], [])


if __name__ == "__main__":
    unittest.main()
