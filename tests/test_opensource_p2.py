# -*- coding: utf-8 -*-
"""Item 95 复核补修回归测试：P2-1 /bridge 鉴权、P2-2 自定义符号密码、P2-3 记住密码持久化，以及 P3-1 信号探测加固。"""
from __future__ import annotations

import http.client
import json
import shutil
import socket
import tempfile
import threading
import time
import unittest
import urllib.parse
import urllib.request
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path

import lan_access
import paths
import server

ROOT = Path(__file__).resolve().parents[1]
ENTRY_PATH = ROOT / "android" / "app" / "src" / "main" / "mobile-entry.html"


def _free_port() -> int:
    s = socket.socket()
    try:
        s.bind(("127.0.0.1", 0))
        return s.getsockname()[1]
    finally:
        s.close()


def _http(port, method, path, body=None, headers=None, host="127.0.0.1"):
    conn = http.client.HTTPConnection(host, port, timeout=10)
    h = dict(headers or {})
    data = None
    if body is not None:
        data = json.dumps(body, ensure_ascii=False).encode("utf-8")
        h.setdefault("Content-Type", "application/json")
    try:
        conn.request(method, path, body=data, headers=h)
        resp = conn.getresponse()
        raw = resp.read()
        return resp.status, {k.lower(): v for k, v in resp.getheaders()}, raw
    finally:
        conn.close()


def _json(raw):
    try:
        return json.loads(raw.decode("utf-8") or "{}")
    except Exception:                                            # noqa: BLE001
        return {}


class _FakePublicBridge:
    def __init__(self):
        self.calls = []

    def http_get(self, path, query, headers):
        self.calls.append(("GET", path))
        return 200, {"ok": True, "via": "get", "path": path}

    def http_post(self, path, body, headers):
        self.calls.append(("POST", path))
        return 200, {"ok": True, "via": "post", "path": path}


class BridgeAuthRegressionTests(unittest.TestCase):
    """P2-1：--lan 下非回环 LAN 对 /bridge/* 未鉴权必须 401；回环内部调用需带写头。"""

    def setUp(self):
        self.tmp = Path(tempfile.mkdtemp(prefix="ps-bridge-auth-"))
        self.state = server.AppState(paths.config_file(self.tmp), self.tmp,
                                     log=lambda m: None, load_last=False)
        self.lan = lan_access.LanAccess(enabled=True, pin="BridgePass#1",
                                        loopback_trusted=False,
                                        candidate_ips=["192.168.1.50"])
        self.httpd = server.make_server(self.state, port=0, lan=self.lan)
        self.pb = _FakePublicBridge()
        self.httpd.public_bridge = self.pb
        self.port = int(self.httpd.server_address[1])
        self.thread = threading.Thread(target=self.httpd.serve_forever,
                                       kwargs={"poll_interval": 0.05}, daemon=True)
        self.thread.start()

    def tearDown(self):
        try:
            self.httpd.shutdown()
            self.httpd.server_close()
        finally:
            self.thread.join(timeout=3)
            shutil.rmtree(self.tmp, ignore_errors=True)

    def test_api_requires_auth_includes_bridge(self):
        self.assertTrue(lan_access.api_requires_auth("/bridge/register"))
        self.assertTrue(lan_access.api_requires_auth("/bridge/health"))
        self.assertTrue(lan_access.api_requires_auth("/bridge"))
        self.assertTrue(lan_access.api_requires_auth("/api/state"))
        self.assertFalse(lan_access.api_requires_auth("/"))
        # 回环默认免登（loopback_trusted=True 时）
        local = lan_access.LanAccess(enabled=True, pin="BridgePass#1")
        self.assertTrue(local.is_authorized("127.0.0.1", {}))

    def test_bridge_remote_unauth_401_then_authorized(self):
        # 未鉴权 GET/POST /bridge/* 一律 401（即使带跨站 Origin 也是 401 优先）
        st, _h, raw = _http(self.port, "GET", "/bridge/health")
        self.assertEqual(st, 401, raw)
        self.assertTrue(_json(raw).get("auth_required"))
        st, _h, raw = _http(self.port, "POST", "/bridge/register",
                            {"code": "ABCDEF234567"},
                            headers={"X-PhotoSorter": "1"})
        self.assertEqual(st, 401, raw)
        self.assertTrue(_json(raw).get("auth_required"))
        st, _h, raw = _http(self.port, "POST", "/bridge/signal",
                            {"code": "ABCDEF234567"},
                            headers={"X-PhotoSorter": "1", "Origin": "https://evil.example"})
        self.assertEqual(st, 401, raw)
        self.assertEqual(self.pb.calls, [])
        # 正常登录拿 Token
        st, _h, raw = _http(self.port, "POST", "/api/lan/auth", {"pin": "BridgePass#1"})
        self.assertEqual(st, 200, raw)
        token = _json(raw)["token"]
        # 带 Bearer 的 /bridge/* 读写可用（POST 仍需 X-PhotoSorter 写头）
        st, _h, raw = _http(self.port, "GET", "/bridge/health",
                            headers={"Authorization": "Bearer " + token})
        self.assertEqual(st, 200, raw)
        self.assertTrue(_json(raw)["ok"])
        st, _h, raw = _http(self.port, "POST", "/bridge/register", {"code": "ABCDEF234567"},
                            headers={"Authorization": "Bearer " + token,
                                     "X-PhotoSorter": "1"})
        self.assertEqual(st, 200, raw)
        self.assertEqual(_json(raw)["via"], "post")
        # 缺 X-PhotoSorter 写头 → 403（写权限/同源校验在 bridge 分支之前）
        st, _h, raw = _http(self.port, "POST", "/bridge/register", {"code": "ABCDEF234567"},
                            headers={"Authorization": "Bearer " + token})
        self.assertEqual(st, 403, raw)
        self.assertEqual(self.pb.calls, [("GET", "/bridge/health"),
                                         ("POST", "/bridge/register")])

    def test_loopback_bridge_allowed_with_write_header(self):
        tmp2 = Path(tempfile.mkdtemp(prefix="ps-bridge-local-"))
        try:
            state = server.AppState(paths.config_file(tmp2), tmp2,
                                    log=lambda m: None, load_last=False)
            lan = lan_access.LanAccess(enabled=True, pin="BridgePass#1")  # 默认 loopback_trusted=True
            httpd = server.make_server(state, port=0, lan=lan)
            httpd.public_bridge = _FakePublicBridge()
            port = int(httpd.server_address[1])
            th = threading.Thread(target=httpd.serve_forever,
                                  kwargs={"poll_interval": 0.05}, daemon=True)
            th.start()
            try:
                st, _h, raw = _http(port, "GET", "/bridge/health")
                self.assertEqual(st, 200, raw)
                st, _h, raw = _http(port, "POST", "/bridge/register", {"code": "ABCDEF234567"})
                self.assertEqual(st, 403, raw)
                st, _h, raw = _http(port, "POST", "/bridge/register", {"code": "ABCDEF234567"},
                                    headers={"X-PhotoSorter": "1"})
                self.assertEqual(st, 200, raw)
            finally:
                httpd.shutdown()
                httpd.server_close()
                th.join(timeout=3)
        finally:
            shutil.rmtree(tmp2, ignore_errors=True)


class SignalTestHardeningTests(unittest.TestCase):
    """P3-1：/api/p2p/signal-test 不跟随重定向、拒绝链路本地/保留元数据地址。"""

    @classmethod
    def setUpClass(cls):
        cls.tmp = Path(tempfile.mkdtemp(prefix="ps-signal-test-"))
        cls.state = server.AppState(paths.config_file(cls.tmp), cls.tmp,
                                    log=lambda m: None, load_last=False)
        cls.httpd = server.make_server(cls.state, port=0)
        cls.port = int(cls.httpd.server_address[1])
        cls.thread = threading.Thread(target=cls.httpd.serve_forever,
                                      kwargs={"poll_interval": 0.05}, daemon=True)
        cls.thread.start()

    @classmethod
    def tearDownClass(cls):
        cls.httpd.shutdown()
        cls.httpd.server_close()

    def _post(self, path, body):
        st, _h, raw = _http(self.port, "POST", path, body,
                            headers={"X-PhotoSorter": "1"})
        return st, _json(raw)

    def test_rejects_link_local_metadata(self):
        st, data = self._post("/api/p2p/signal-test",
                              {"bridge_url": "http://169.254.169.254/latest/meta-data"})
        self.assertEqual(st, 200)
        self.assertFalse(data["ok"])
        self.assertIn("拒绝探测", data["error"])

    def test_does_not_follow_redirects(self):
        hits = []

        class Target(BaseHTTPRequestHandler):
            def do_GET(self):
                hits.append(self.path)
                body = b'{"ok":true,"service":"target"}'
                self.send_response(200)
                self.send_header("Content-Type", "application/json")
                self.send_header("Content-Length", str(len(body)))
                self.end_headers()
                self.wfile.write(body)

            def log_message(self, *a):
                pass

        target = ThreadingHTTPServer(("127.0.0.1", 0), Target)
        tport = target.server_address[1]
        threading.Thread(target=target.serve_forever, daemon=True).start()

        class Redirector(BaseHTTPRequestHandler):
            def do_GET(self):
                self.send_response(302)
                self.send_header("Location", "http://127.0.0.1:%d/bridge/health" % tport)
                self.send_header("Content-Length", "0")
                self.end_headers()

            def log_message(self, *a):
                pass

        red = ThreadingHTTPServer(("127.0.0.1", 0), Redirector)
        rport = red.server_address[1]
        threading.Thread(target=red.serve_forever, daemon=True).start()
        try:
            st, data = self._post("/api/p2p/signal-test",
                                  {"bridge_url": "http://127.0.0.1:%d" % rport})
            self.assertEqual(st, 200)
            self.assertFalse(data["ok"])
            self.assertIn("重定向", data["error"])
            time.sleep(0.15)
            self.assertEqual(hits, [])
        finally:
            red.shutdown()
            red.server_close()
            target.shutdown()
            target.server_close()


class _EntryServer:
    """最小静态服务器：/entry.html 提供手机入口页，/index.html 返回占位页用于导航后检查存储。"""

    def __init__(self):
        entry = ENTRY_PATH.read_bytes()

        class Handler(BaseHTTPRequestHandler):
            def do_GET(self):
                p = self.path.split("?", 1)[0]
                if p in ("/entry.html", "/", "/entry"):
                    body, ctype = entry, "text/html; charset=utf-8"
                elif p == "/index.html":
                    body, ctype = b"<!doctype html><meta charset=utf-8><title>app</title>", "text/html; charset=utf-8"
                else:
                    self.send_response(404)
                    self.end_headers()
                    return
                self.send_response(200)
                self.send_header("Content-Type", ctype)
                self.send_header("Content-Length", str(len(body)))
                self.end_headers()
                self.wfile.write(body)

            def log_message(self, *a):
                pass

        self.httpd = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
        self.port = self.httpd.server_address[1]
        self.url = "http://127.0.0.1:%d" % self.port
        self.thread = threading.Thread(target=self.httpd.serve_forever, daemon=True)
        self.thread.start()

    def close(self):
        self.httpd.shutdown()
        self.httpd.server_close()


ANDROID_PREFS_MOCK = """
window.__mockPrefs = {};
window.PhotoSorterAndroid = {
  hasQrScanner: function () { return true; },
  getPref: function (k) { return Object.prototype.hasOwnProperty.call(window.__mockPrefs, k) ? window.__mockPrefs[k] : (localStorage.getItem('__mockpref:' + k) || ''); },
  setPref: function (k, v) {
    window.__mockPrefs[k] = String(v == null ? '' : v);
    try { localStorage.setItem('__mockpref:' + k, String(v == null ? '' : v)); } catch (_) {}
  },
  scanQr: function (cid) {
    setTimeout(function () {
      if (window.__psQrResult) window.__psQrResult(cid, 'photosorter://pair?mode=public&code=NEWCODE23456', '');
    }, 15);
  }
};
"""


class RememberPasswordPersistenceTests(unittest.TestCase):
    """P2-3：取消勾选「记住密码」/ 删除档案 / 重新扫码旧码必须清理持久残留；p2p_client 遵循 remember 标志。"""

    @classmethod
    def setUpClass(cls):
        try:
            from playwright.sync_api import sync_playwright  # noqa: F401
        except Exception:
            raise unittest.SkipTest("缺少 playwright")

    def _launch(self, pw):
        try:
            return pw.chromium.launch(channel="msedge", headless=True)
        except Exception:
            return pw.chromium.launch(headless=True)

    def test_entry_uncheck_remember_keeps_only_session(self):
        from playwright.sync_api import sync_playwright
        srv = _EntryServer()
        pw = sync_playwright().start()
        browser = None
        try:
            browser = self._launch(pw)
            page = browser.new_page()
            page.add_init_script(ANDROID_PREFS_MOCK)
            page.goto(srv.url + "/entry.html", wait_until="load")
            code = "MEMCODE23456"
            page.fill("#pair-code", code)
            page.fill("#login-password", "NewPass#456")
            page.evaluate(
                "(c) => { localStorage.setItem('ps_p2p_pin:' + c, 'OldPass#123'); localStorage.setItem('__mockpref:ps_p2p_pin:' + c, 'OldPass#123'); }",
                code)
            page.uncheck("#remember-password")
            page.click("#btn-connect")
            page.wait_for_url("**/index.html*", timeout=8000)
            data = page.evaluate(
                """(c) => ({
                  local: localStorage.getItem('ps_p2p_pin:' + c),
                  pref: localStorage.getItem('__mockpref:ps_p2p_pin:' + c),
                  session: sessionStorage.getItem('ps_p2p_pin:' + c),
                  flag: sessionStorage.getItem('ps_p2p_remember:' + c),
                })""", code)
            self.assertIsNone(data["local"])
            self.assertEqual(data["pref"] or "", "")
            self.assertEqual(data["session"], "NewPass#456")
            self.assertEqual(data["flag"], "0")
        finally:
            if browser is not None:
                browser.close()
            pw.stop()
            srv.close()

    def test_entry_rescan_and_delete_clean_old_code(self):
        from playwright.sync_api import sync_playwright
        srv = _EntryServer()
        pw = sync_playwright().start()
        browser = None
        try:
            browser = self._launch(pw)
            page = browser.new_page()
            page.on("dialog", lambda d: d.accept())
            page.add_init_script(ANDROID_PREFS_MOCK)
            old_code = "OLDCODE23456"
            del_code = "DELCODE23456"
            page.goto(srv.url + "/entry.html", wait_until="load")
            profiles = [
                {"id": "p1", "name": "旧电脑", "mode": "public", "bridge": "",
                 "code": old_code, "password": "OldPass#123", "remember": True,
                 "autoLogin": False, "lastUsedAt": 2},
                {"id": "p2", "name": "待删除", "mode": "public", "bridge": "",
                 "code": del_code, "password": "DelPass#123", "remember": True,
                 "autoLogin": False, "lastUsedAt": 1},
            ]
            page.evaluate(
                """({profiles, oldCode, delCode}) => {
                  localStorage.setItem('ps_apk_profiles_v1', JSON.stringify(profiles));
                  localStorage.setItem('ps_apk_active_profile', 'p1');
                  localStorage.setItem('ps_apk_auto_login', '0');
                  for (const c of [oldCode, delCode]) {
                    localStorage.setItem('ps_p2p_pin:' + c, 'OldPass#123');
                    localStorage.setItem('__mockpref:ps_p2p_pin:' + c, 'OldPass#123');
                  }
                  sessionStorage.setItem('ps_p2p_pin:' + oldCode, 'OldPass#123');
                }""", {"profiles": profiles, "oldCode": old_code, "delCode": del_code})
            page.reload(wait_until="load")
            page.wait_for_selector(".profile-item", timeout=8000)
            # 重新扫码更新配对码：旧配对码的记住密码/会话标志必须清掉
            page.locator(".profile-item", has_text="旧电脑").locator("button", has_text="重新扫码").click()
            page.wait_for_function(
                "() => document.querySelector('#entry-status').textContent.includes('已更新')",
                timeout=8000)
            after = page.evaluate(
                """(oldCode) => {
                  const ps = JSON.parse(localStorage.getItem('ps_apk_profiles_v1') || '[]');
                  const p = ps.find(x => x.id === 'p1');
                  return {code: p && p.code, remember: p && p.remember,
                    local: localStorage.getItem('ps_p2p_pin:' + oldCode),
                    pref: localStorage.getItem('__mockpref:ps_p2p_pin:' + oldCode),
                    sess: sessionStorage.getItem('ps_p2p_pin:' + oldCode)};
                }""", old_code)
            self.assertEqual(after["code"], "NEWCODE23456")
            self.assertFalse(after["remember"])
            self.assertIsNone(after["local"])
            self.assertEqual(after["pref"] or "", "")
            self.assertIsNone(after["sess"])
            # 删除档案：旧配对码持久残留清掉
            page.locator(".profile-item", has_text="待删除").locator("button", has_text="删除").click()
            page.wait_for_function(
                "() => (JSON.parse(localStorage.getItem('ps_apk_profiles_v1') || '[]')).length === 1",
                timeout=8000)
            gone = page.evaluate(
                """(delCode) => ({
                  local: localStorage.getItem('ps_p2p_pin:' + delCode),
                  pref: localStorage.getItem('__mockpref:ps_p2p_pin:' + delCode),
                })""", del_code)
            self.assertIsNone(gone["local"])
            self.assertEqual(gone["pref"] or "", "")
        finally:
            if browser is not None:
                browser.close()
            pw.stop()
            srv.close()

    def test_p2p_client_storepin_respects_remember_flag(self):
        from playwright.sync_api import sync_playwright
        tmp = Path(tempfile.mkdtemp(prefix="ps-remember-js-"))
        state = server.AppState(paths.config_file(tmp), tmp, log=lambda m: None, load_last=False)
        httpd = server.make_server(state, port=0)
        port = int(httpd.server_address[1])
        th = threading.Thread(target=httpd.serve_forever,
                              kwargs={"poll_interval": 0.05}, daemon=True)
        th.start()
        pw = sync_playwright().start()
        browser = None
        try:
            browser = self._launch(pw)
            page = browser.new_page()
            page.add_init_script(ANDROID_PREFS_MOCK)
            page.goto("http://127.0.0.1:%d/connect" % port, wait_until="load")
            page.wait_for_function("() => !!window.P2PClient && !!window.P2PClient.storePin", timeout=8000)
            res = page.evaluate(
                """() => {
                  const code = 'RMCODE23456';
                  sessionStorage.clear();
                  localStorage.removeItem('ps_p2p_pin:' + code);
                  localStorage.removeItem('__mockpref:ps_p2p_pin:' + code);
                  const out = {};
                  window.P2PClient.storePin('public', code, 'Pass#123', false);
                  out.afterFalse = {
                    session: sessionStorage.getItem('ps_p2p_pin:' + code),
                    local: localStorage.getItem('ps_p2p_pin:' + code),
                    pref: localStorage.getItem('__mockpref:ps_p2p_pin:' + code),
                  };
                  window.P2PClient.storePin('public', code, 'Pass#123', true);
                  out.afterTrue = {
                    local: localStorage.getItem('ps_p2p_pin:' + code),
                    pref: localStorage.getItem('__mockpref:ps_p2p_pin:' + code),
                  };
                  window.P2PClient.storePin('public', code, 'Pass#123', false);
                  out.afterFalseAgain = {
                    local: localStorage.getItem('ps_p2p_pin:' + code),
                    pref: localStorage.getItem('__mockpref:ps_p2p_pin:' + code),
                    session: sessionStorage.getItem('ps_p2p_pin:' + code),
                  };
                  const fc = 'FLAGCODE23456';
                  sessionStorage.setItem('ps_p2p_remember:' + fc, '0');
                  out.flagOff = window.P2PClient.create({bridgeUrl: 'public', code: fc}).rememberPin;
                  sessionStorage.setItem('ps_p2p_remember:' + fc, '1');
                  out.flagOn = window.P2PClient.create({bridgeUrl: 'public', code: fc}).rememberPin;
                  return out;
                }""")
            self.assertEqual(res["afterFalse"]["session"], "Pass#123")
            self.assertIsNone(res["afterFalse"]["local"])
            self.assertEqual(res["afterFalse"]["pref"] or "", "")
            self.assertEqual(res["afterTrue"]["local"], "Pass#123")
            self.assertEqual(res["afterTrue"]["pref"], "Pass#123")
            self.assertIsNone(res["afterFalseAgain"]["local"])
            self.assertEqual(res["afterFalseAgain"]["pref"] or "", "")
            self.assertEqual(res["afterFalseAgain"]["session"], "Pass#123")
            self.assertFalse(res["flagOff"])
            self.assertTrue(res["flagOn"])
        finally:
            if browser is not None:
                browser.close()
            pw.stop()
            httpd.shutdown()
            httpd.server_close()
            shutil.rmtree(tmp, ignore_errors=True)


class CustomPasswordUiTests(unittest.TestCase):
    """P2-2：LAN 解锁弹层使用 type=password 且允许含符号自定义密码登录成功。"""

    @classmethod
    def setUpClass(cls):
        try:
            from playwright.sync_api import sync_playwright  # noqa: F401
        except Exception:
            raise unittest.SkipTest("缺少 playwright")

    def test_lan_unlock_with_symbol_password_and_connect_page_fields(self):
        from playwright.sync_api import sync_playwright
        tmp = Path(tempfile.mkdtemp(prefix="ps-custom-pass-"))
        state = server.AppState(paths.config_file(tmp), tmp, log=lambda m: None, load_last=False)
        lan = lan_access.LanAccess(enabled=True, pin="MyCustom#123",
                                   loopback_trusted=False,
                                   candidate_ips=["192.168.1.50"])
        httpd = server.make_server(state, port=0, lan=lan)
        port = int(httpd.server_address[1])
        th = threading.Thread(target=httpd.serve_forever,
                              kwargs={"poll_interval": 0.05}, daemon=True)
        th.start()
        pw = sync_playwright().start()
        browser = None
        try:
            try:
                browser = pw.chromium.launch(channel="msedge", headless=True)
            except Exception:
                browser = pw.chromium.launch(headless=True)
            page = browser.new_page()
            errors = []
            page.on("pageerror", lambda e: errors.append(str(e)))
            page.goto("http://127.0.0.1:%d/index.html?mobile=1" % port, wait_until="load")
            page.wait_for_selector("#mobile-pin-overlay:not(.hidden)", timeout=8000)
            attrs = page.evaluate(
                """() => { const i = document.getElementById('mobile-pin-input'); return {
                  type: i.type, pattern: i.getAttribute('pattern'), maxlength: i.getAttribute('maxlength'),
                  title: document.getElementById('mobile-pin-title').textContent,
                }; }""")
            self.assertEqual(attrs["type"], "password")
            self.assertIsNone(attrs["pattern"])
            self.assertEqual(attrs["maxlength"], "64")
            self.assertIn("连接密码", attrs["title"])
            page.fill("#mobile-pin-input", "MyCustom#123")
            with page.expect_navigation(wait_until="load", timeout=10000):
                page.click("#mobile-pin-submit")
            page.wait_for_function(
                "() => !document.getElementById('mobile-pin-overlay') || "
                "document.getElementById('mobile-pin-overlay').classList.contains('hidden')",
                timeout=8000)
            page.wait_for_timeout(150)
            token = page.evaluate("() => localStorage.getItem('ps_lan_token') || ''")
            self.assertTrue(token)
            self.assertEqual(errors, [])
            # /connect 页面密码框同样支持自定义符号密码（不再 pattern/maxlength=6 限制）
            page2 = browser.new_page()
            page2.goto("http://127.0.0.1:%d/connect" % port, wait_until="load")
            cinfo = page2.evaluate(
                """() => { const i = document.getElementById('connect-pin'); const c = document.getElementById('connect-code'); return {
                  type: i.type, pattern: i.getAttribute('pattern'), maxlength: i.getAttribute('maxlength'),
                  codeMax: c.getAttribute('maxlength'), codeInputMode: c.getAttribute('inputmode'),
                  text: document.body.textContent,
                }; }""")
            self.assertEqual(cinfo["type"], "password")
            self.assertIsNone(cinfo["pattern"])
            self.assertEqual(cinfo["maxlength"], "64")
            self.assertEqual(cinfo["codeMax"], "16")
            self.assertNotIn("6 位 PIN", cinfo["text"])
            self.assertIn("连接密码", cinfo["text"])
        finally:
            if browser is not None:
                browser.close()
            pw.stop()
            httpd.shutdown()
            httpd.server_close()
            shutil.rmtree(tmp, ignore_errors=True)


class AndroidHardeningSourceTests(unittest.TestCase):
    """P3-6 扫码防大图 OOM 与 P3-2 TLS 主机名校验源码回归断言。"""

    def test_mainactivity_bounded_decode_and_oom_guard(self):
        src = (ROOT / "android/app/src/main/java/com/photosorter/mobile/MainActivity.java").read_text(encoding="utf-8")
        self.assertIn("inJustDecodeBounds = true", src)
        self.assertIn("opts.inSampleSize = sample", src)
        self.assertIn('while (maxSide / sample > 1600) sample *= 2;', src)
        self.assertIn("try (java.io.InputStream in = getContentResolver().openInputStream(uri))", src)
        self.assertIn("catch (OutOfMemoryError", src)
        self.assertIn("catch (Throwable", src)
        self.assertIn("照片过大", src)

    def test_public_signal_tls_hostname_verification(self):
        src = (ROOT / "android/app/src/main/java/com/photosorter/mobile/PublicSignalClient.java").read_text(encoding="utf-8")
        self.assertIn("SSLParameters sslParams = ssl.getSSLParameters();", src)
        self.assertIn('sslParams.setEndpointIdentificationAlgorithm("HTTPS");', src)
        self.assertIn("ssl.setSSLParameters(sslParams);", src)
        self.assertIn("ssl.startHandshake();", src)


class UdpTunnelPasswordTests(unittest.TestCase):
    """原生加密 UDP 隧道连接密码校验：4-64 位可见字符，旧 6 位数字兼容且固定向量不变。"""

    def test_pin_bytes_accepts_custom_symbol_password(self):
        import udp_tunnel
        self.assertEqual(udp_tunnel._pin_bytes("MyCustom#123"), b"MyCustom#123")
        self.assertEqual(udp_tunnel._pin_bytes("123456"), b"123456")
        self.assertEqual(len(udp_tunnel._pin_bytes("A" * 64)), 64)
        for bad in ("abc", "bad pass", "x" * 65, "abc\tdef"):
            with self.assertRaises(ValueError):
                udp_tunnel._pin_bytes(bad)

    def test_123456_fixed_keys_unchanged_and_custom_password_differs(self):
        import udp_tunnel
        z = bytes(range(32))
        hn = bytes(range(16))
        cn = bytes(range(16, 32))
        legacy = udp_tunnel.derive_udp_session_keys(z, "123456", hn, cn)
        # 旧 6 位数字派生输入为 Z(32B)||PIN(6B) = 38B，与历史固定向量字节序完全一致
        self.assertEqual(udp_tunnel.hkdf_extract(hn + cn, z + b"123456"),
                         legacy["prk_traffic"])
        custom = udp_tunnel.derive_udp_session_keys(z, "MyCustom#123", hn, cn)
        self.assertNotEqual(custom["prk_traffic"], legacy["prk_traffic"])
        self.assertNotEqual(custom["k_c2s"], legacy["k_c2s"])
        self.assertEqual(custom["k_punch_c2s"], legacy["k_punch_c2s"])


APK_LOGOUT_MOCK = """
window.__nativeCalls = { close: 0 };
window.PhotoSorterAndroid = {
  hasQrScanner: function () { return true; },
  getPref: function (k) { return localStorage.getItem('__mockpref:' + k) || ''; },
  setPref: function (k, v) { try { localStorage.setItem('__mockpref:' + k, String(v == null ? '' : v)); } catch (_) {} },
  scanQr: function (cid) {},
  nativeTunnelClose: function () { window.__nativeCalls.close += 1; },
  nativeTunnelConnect: function () { return JSON.stringify({ ok: true }); },
  nativeTunnelStatus: function () { return JSON.stringify({ state: 'connected' }); },
  beginSave: function () { return JSON.stringify({ ok: true, token: 't1' }); },
  appendSaveChunk: function () { return JSON.stringify({ ok: true }); },
  finishSave: function () { return JSON.stringify({ ok: true, path: 'Download/PhotoSorter/x' }); }
};
"""


class _ApkAssetsServer:
    """模拟 APK 本地资源域 /assets/：/assets/index.html 走真实 web 前端，/assets/entry.html 走真实 mobile-entry。"""

    def __init__(self):
        entry = ENTRY_PATH.read_bytes()
        web_files = {p.name: p.read_bytes() for p in (ROOT / "web").iterdir() if p.is_file()}

        class Handler(BaseHTTPRequestHandler):
            def do_GET(self):
                parsed = urllib.parse.urlsplit(self.path)
                p = parsed.path
                body = None
                ctype = "text/html; charset=utf-8"
                if p.startswith("/assets/"):
                    name = p[len("/assets/"):]
                    if name in ("entry.html", "entry"):
                        body = entry
                    elif name == "index.html":
                        if "bridge=" in parsed.query or "code=" in parsed.query:
                            body = b"<!doctype html><meta charset=utf-8><title>app</title>"
                        else:
                            body = web_files.get("index.html")
                    elif name in web_files:
                        body = web_files[name]
                        if name.endswith(".js"):
                            ctype = "application/javascript; charset=utf-8"
                        elif name.endswith(".css"):
                            ctype = "text/css; charset=utf-8"
                        elif name.endswith(".svg"):
                            ctype = "image/svg+xml"
                if body is None:
                    self.send_response(404)
                    self.send_header("Content-Type", "application/json")
                    self.end_headers()
                    self.wfile.write(b'{"ok":false,"error":"not_found"}')
                    return
                self.send_response(200)
                self.send_header("Content-Type", ctype)
                self.send_header("Content-Length", str(len(body)))
                self.end_headers()
                self.wfile.write(body)

            def log_message(self, *a):
                pass

        self.httpd = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
        self.port = self.httpd.server_address[1]
        self.url = "http://127.0.0.1:%d" % self.port
        self.thread = threading.Thread(target=self.httpd.serve_forever, daemon=True)
        self.thread.start()

    def close(self):
        self.httpd.shutdown()
        self.httpd.server_close()


class LogoutConnectionTests(unittest.TestCase):
    """手机端「退出连接」：断开通道、清会话临时态/Token、保留档案与记住密码、manual=1 暂停自动登录回弹。"""

    CODE = "LOGOUT23456"
    PASS = "LogPass#123"

    @classmethod
    def setUpClass(cls):
        try:
            from playwright.sync_api import sync_playwright  # noqa: F401
        except Exception:
            raise unittest.SkipTest("缺少 playwright")

    def _launch(self, pw):
        try:
            return pw.chromium.launch(channel="msedge", headless=True)
        except Exception:
            return pw.chromium.launch(headless=True)

    def test_browser_direct_logout_button_and_connect_redirect(self):
        from playwright.sync_api import sync_playwright
        tmp = Path(tempfile.mkdtemp(prefix="ps-logout-web-"))
        state = server.AppState(paths.config_file(tmp), tmp, log=lambda m: None, load_last=False)
        httpd = server.make_server(state, port=0)
        port = int(httpd.server_address[1])
        th = threading.Thread(target=httpd.serve_forever,
                              kwargs={"poll_interval": 0.05}, daemon=True)
        th.start()
        pw = sync_playwright().start()
        browser = None
        try:
            browser = self._launch(pw)
            ctx = browser.new_context(viewport={"width": 390, "height": 844})
            page = ctx.new_page()
            page.goto("http://127.0.0.1:%d/index.html?mobile=1&readonly=1" % port, wait_until="load")
            page.wait_for_selector("#btn-mobile-logout", state="visible", timeout=8000)
            profiles = [{"id": "p1", "name": "家里的电脑", "mode": "public", "bridge": "",
                         "code": self.CODE, "password": self.PASS, "remember": True,
                         "autoLogin": True, "lastUsedAt": 1}]
            page.evaluate(
                """({profiles, code, pass}) => {
                  localStorage.setItem('ps_apk_profiles_v1', JSON.stringify(profiles));
                  localStorage.setItem('ps_apk_active_profile', 'p1');
                  localStorage.setItem('ps_apk_auto_login', '1');
                  localStorage.setItem('ps_p2p_pin:' + code, pass);
                  localStorage.setItem('ps_lan_token', 'LOCAL_TOK');
                  sessionStorage.setItem('ps_lan_token', 'SESS_TOK');
                  sessionStorage.setItem('ps_p2p_pin:' + code, pass);
                  sessionStorage.setItem('ps_p2p_remember:' + code, '1');
                }""", {"profiles": profiles, "code": self.CODE, "pass": self.PASS})
            # 顶部状态入口（#heartbeat）可打开连接状态弹窗，弹窗内也有「退出连接」按钮
            page.click("#heartbeat")
            page.wait_for_selector("#mobile-conn-sheet #mobile-conn-logout", state="visible", timeout=5000)
            self.assertIn("退出连接", page.inner_text("#mobile-conn-logout"))
            page.click("#mobile-conn-close")
            page.wait_for_selector("#mobile-conn-sheet", state="detached", timeout=3000)
            page.click("#btn-mobile-logout")
            page.wait_for_url("**/connect?manual=1", timeout=8000)
            self.assertTrue(page.url.endswith("/connect?manual=1"))
            self.assertIn("手机连接照片筛选器", page.inner_text("body"))
            st = page.evaluate(
                """(code) => ({
                  localTok: localStorage.getItem('ps_lan_token'),
                  sessTok: sessionStorage.getItem('ps_lan_token'),
                  sessPin: sessionStorage.getItem('ps_p2p_pin:' + code),
                  keepPin: localStorage.getItem('ps_p2p_pin:' + code),
                  profiles: JSON.parse(localStorage.getItem('ps_apk_profiles_v1') || '[]'),
                })""", self.CODE)
            self.assertIsNone(st["localTok"])
            self.assertIsNone(st["sessTok"])
            self.assertIsNone(st["sessPin"])
            self.assertEqual(st["keepPin"], self.PASS)
            self.assertEqual(len(st["profiles"]), 1)
            self.assertEqual(st["profiles"][0]["password"], self.PASS)
            self.assertEqual(st["profiles"][0]["name"], "家里的电脑")
        finally:
            if browser is not None:
                browser.close()
            pw.stop()
            httpd.shutdown()
            httpd.server_close()
            shutil.rmtree(tmp, ignore_errors=True)

    def test_logout_closes_channels_and_keeps_persistent_profile(self):
        from playwright.sync_api import sync_playwright
        tmp = Path(tempfile.mkdtemp(prefix="ps-logout-probe-"))
        state = server.AppState(paths.config_file(tmp), tmp, log=lambda m: None, load_last=False)
        httpd = server.make_server(state, port=0)
        port = int(httpd.server_address[1])
        th = threading.Thread(target=httpd.serve_forever,
                              kwargs={"poll_interval": 0.05}, daemon=True)
        th.start()
        pw = sync_playwright().start()
        browser = None
        try:
            browser = self._launch(pw)
            page = browser.new_page()
            page.add_init_script(APK_LOGOUT_MOCK)
            page.goto("http://127.0.0.1:%d/index.html?mobile=1&readonly=1" % port, wait_until="load")
            page.wait_for_function("() => !!window.P2PClient && !!window.photoSorter", timeout=8000)
            page.wait_for_timeout(150)
            res = page.evaluate(
                """(code) => (async () => {
                  const profiles = [{id: 'p1', name: '保留电脑', mode: 'public', bridge: '',
                    code, password: 'Persist#123', remember: true, autoLogin: true, lastUsedAt: 1}];
                  localStorage.setItem('ps_apk_profiles_v1', JSON.stringify(profiles));
                  localStorage.setItem('ps_p2p_pin:' + code, 'Persist#123');
                  localStorage.setItem('__mockpref:ps_p2p_pin:' + code, 'Persist#123');
                  localStorage.setItem('ps_lan_token', 'LOCAL_TOK');
                  sessionStorage.setItem('ps_lan_token', 'SESS_TOK');
                  sessionStorage.setItem('ps_p2p_pin:' + code, 'Temp#123');
                  sessionStorage.setItem('ps_p2p_remember:' + code, '0');
                  window.__probe = { closedPc: 0, closedDc: 0, native: 0 };
                  window.PhotoSorterAndroid.nativeTunnelClose = function () { window.__probe.native += 1; };
                  const inst = window.P2PClient.create({bridgeUrl: 'public', code, setCurrent: true});
                  inst.mode = 'native';
                  inst.connected = true;
                  inst.authOk = true;
                  inst.autoReconnect = true;
                  inst.pc = { signalingState: 'connected', close: function () { window.__probe.closedPc += 1; } };
                  inst.dc = { readyState: 'open', close: function () { window.__probe.closedDc += 1; } };
                  const out = await window.P2PClient.logout({ navigate: false });
                  return {
                    out,
                    probe: window.__probe,
                    connected: inst.connected,
                    autoReconnect: inst.autoReconnect,
                    currentNull: window.P2PClient.current === null,
                    loggedOut: window.P2PClient.loggedOut === true,
                    loggedOutGlobal: window.__psLoggedOut === true,
                    heartbeatStopped: window.__psHeartbeatStopped === true,
                    sessTok: sessionStorage.getItem('ps_lan_token'),
                    sessPin: sessionStorage.getItem('ps_p2p_pin:' + code),
                    sessRemember: sessionStorage.getItem('ps_p2p_remember:' + code),
                    manual: sessionStorage.getItem('ps_manual_logout'),
                    localTok: localStorage.getItem('ps_lan_token'),
                    keepPin: localStorage.getItem('ps_p2p_pin:' + code),
                    keepPref: localStorage.getItem('__mockpref:ps_p2p_pin:' + code),
                    profiles: JSON.parse(localStorage.getItem('ps_apk_profiles_v1') || '[]'),
                  };
                })()""", self.CODE)
            self.assertTrue(res["out"]["ok"])
            self.assertGreaterEqual(res["probe"]["closedPc"], 1)
            self.assertGreaterEqual(res["probe"]["closedDc"], 1)
            self.assertGreaterEqual(res["probe"]["native"], 1)
            self.assertFalse(res["connected"])
            self.assertFalse(res["autoReconnect"])
            self.assertTrue(res["currentNull"])
            self.assertTrue(res["loggedOut"])
            self.assertTrue(res["loggedOutGlobal"])
            self.assertTrue(res["heartbeatStopped"])
            self.assertIsNone(res["sessTok"])
            self.assertIsNone(res["sessPin"])
            self.assertIsNone(res["sessRemember"])
            self.assertEqual(res["manual"], "1")
            self.assertIsNone(res["localTok"])
            self.assertEqual(res["keepPin"], "Persist#123")
            self.assertEqual(res["keepPref"], "Persist#123")
            self.assertEqual(len(res["profiles"]), 1)
            self.assertEqual(res["profiles"][0]["password"], "Persist#123")
            self.assertEqual(res["profiles"][0]["name"], "保留电脑")
        finally:
            if browser is not None:
                browser.close()
            pw.stop()
            httpd.shutdown()
            httpd.server_close()
            shutil.rmtree(tmp, ignore_errors=True)

    def test_apk_logout_returns_to_entry_without_auto_login_and_fresh_open_autologins(self):
        from playwright.sync_api import sync_playwright
        srv = _ApkAssetsServer()
        pw = sync_playwright().start()
        browser = None
        try:
            browser = self._launch(pw)
            ctx = browser.new_context(viewport={"width": 390, "height": 844})
            page = ctx.new_page()
            page.add_init_script(APK_LOGOUT_MOCK)
            page.goto(srv.url + "/assets/entry.html", wait_until="load")
            profiles = [{"id": "p1", "name": "家里的电脑", "mode": "public", "bridge": "",
                         "code": self.CODE, "password": self.PASS, "remember": True,
                         "autoLogin": True, "lastUsedAt": 1}]
            page.evaluate(
                """({profiles, code, pass}) => {
                  localStorage.setItem('ps_apk_profiles_v1', JSON.stringify(profiles));
                  localStorage.setItem('ps_apk_active_profile', 'p1');
                  localStorage.setItem('ps_apk_auto_login', '1');
                  localStorage.setItem('ps_p2p_pin:' + code, pass);
                  localStorage.setItem('__mockpref:ps_p2p_pin:' + code, pass);
                  localStorage.setItem('ps_lan_token', 'LOCAL_TOK');
                  sessionStorage.setItem('ps_lan_token', 'SESS_TOK');
                  sessionStorage.setItem('ps_p2p_pin:' + code, pass);
                }""", {"profiles": profiles, "code": self.CODE, "pass": self.PASS})
            page.goto(srv.url + "/assets/index.html?mobile=1&readonly=1", wait_until="load")
            page.wait_for_selector("#btn-mobile-logout", state="visible", timeout=8000)
            page.click("#heartbeat")
            page.wait_for_selector("#mobile-conn-sheet #mobile-conn-logout", state="visible", timeout=5000)
            with page.expect_navigation(wait_until="load", timeout=8000):
                page.click("#mobile-conn-logout")
            self.assertTrue(page.url.endswith("/assets/entry.html?manual=1"), page.url)
            page.wait_for_timeout(650)
            self.assertTrue(page.url.endswith("/assets/entry.html?manual=1"), page.url)
            self.assertIn("已退出连接", page.inner_text("#entry-status"))
            self.assertEqual(page.locator(".profile-item").count(), 1)
            self.assertIn("家里的电脑", page.inner_text(".profile-item"))
            st = page.evaluate(
                """(code) => ({
                  localTok: localStorage.getItem('ps_lan_token'),
                  sessTok: sessionStorage.getItem('ps_lan_token'),
                  sessPin: sessionStorage.getItem('ps_p2p_pin:' + code),
                  manual: sessionStorage.getItem('ps_manual_logout'),
                  keepPin: localStorage.getItem('ps_p2p_pin:' + code),
                  keepPref: localStorage.getItem('__mockpref:ps_p2p_pin:' + code),
                  profiles: JSON.parse(localStorage.getItem('ps_apk_profiles_v1') || '[]'),
                })""", self.CODE)
            self.assertIsNone(st["localTok"])
            self.assertIsNone(st["sessTok"])
            self.assertIsNone(st["sessPin"])
            self.assertIsNone(st["manual"])
            self.assertEqual(st["keepPin"], self.PASS)
            self.assertEqual(st["keepPref"], self.PASS)
            self.assertEqual(st["profiles"][0]["password"], self.PASS)
            self.assertTrue(st["profiles"][0]["remember"])
            # 下次全新打开 App（不带 manual=1）：仍正常遵循自动登录开关 → 自动跳回图库页
            page.goto(srv.url + "/assets/entry.html", wait_until="load")
            page.wait_for_url("**/assets/index.html?mobile=1*", timeout=10000)
            self.assertIn("bridge=public", page.url)
            self.assertIn("code=" + self.CODE, page.url)
        finally:
            if browser is not None:
                browser.close()
            pw.stop()
            srv.close()


class LanTokenRevocationTests(unittest.TestCase):
    """POST /api/lan/logout 服务端支撑：token 吊销 + 过期清理。"""

    def test_revoke_token_blocks_bearer_and_cookie_and_purges_expired(self):
        now = [1000.0]
        lan = lan_access.LanAccess(enabled=True, pin="MyCustom#123", loopback_trusted=False,
                                   clock=lambda: now[0], session_ttl=60)
        ok, info = lan.authenticate("MyCustom#123", "192.168.1.50")
        self.assertTrue(ok)
        token = info["token"]
        bearer = {"Authorization": "Bearer " + token}
        cookie = {"Cookie": "ps_lan_token=" + token}
        self.assertTrue(lan.is_authorized("192.168.1.50", bearer))
        self.assertTrue(lan.is_authorized("192.168.1.50", cookie))
        self.assertTrue(lan.revoke_headers_token(bearer))
        self.assertIsNone(lan.verify_token(token))
        self.assertFalse(lan.is_authorized("192.168.1.50", bearer))
        self.assertFalse(lan.is_authorized("192.168.1.50", cookie))
        self.assertFalse(lan.revoke_token(token))              # 已吊销不可重复
        # 过期清理：吊销集合随 exp 清理，不无限增长
        ok2, info2 = lan.authenticate("MyCustom#123", "192.168.1.50")
        self.assertTrue(ok2)
        self.assertTrue(lan.revoke_token(info2["token"]))
        self.assertGreaterEqual(len(lan._revoked_tokens), 1)
        self.assertFalse(lan.revoke_token(info2["token"]))
        now[0] += 120
        lan._purge_revoked(now[0])
        self.assertEqual(lan._revoked_tokens, {})


class LanBrowserLogoutEndToEndTests(unittest.TestCase):
    """真实 LAN 浏览器模式：解锁 /?mobile=1 → 退出连接 → HttpOnly Cookie 清除 + 旧 token 吊销 + 回到密码框。"""

    @classmethod
    def setUpClass(cls):
        try:
            from playwright.sync_api import sync_playwright  # noqa: F401
        except Exception:
            raise unittest.SkipTest("缺少 playwright")

    def test_lan_browser_logout_clears_cookie_and_revokes_token(self):
        from playwright.sync_api import sync_playwright
        tmp = Path(tempfile.mkdtemp(prefix="ps-logout-lan-"))
        state = server.AppState(paths.config_file(tmp), tmp, log=lambda m: None, load_last=False)
        lan = lan_access.LanAccess(enabled=True, pin="MyCustom#123",
                                   loopback_trusted=False,
                                   candidate_ips=["192.168.1.50"])
        httpd = server.make_server(state, port=0, lan=lan)
        port = int(httpd.server_address[1])
        th = threading.Thread(target=httpd.serve_forever,
                              kwargs={"poll_interval": 0.05}, daemon=True)
        th.start()
        pw = sync_playwright().start()
        browser = None
        try:
            # 先直接验证 POST /api/lan/logout 契约：Set-Cookie 清除 HttpOnly Cookie + token 立即吊销
            st, _h, raw = _http(port, "POST", "/api/lan/auth", {"pin": "MyCustom#123"})
            self.assertEqual(st, 200, raw)
            direct_token = _json(raw)["token"]
            st, hs, raw = _http(port, "POST", "/api/lan/logout", {},
                                headers={"Authorization": "Bearer " + direct_token,
                                         "X-PhotoSorter": "1"})
            self.assertEqual(st, 200, raw)
            self.assertTrue(_json(raw)["ok"])
            cookie_header = hs.get("set-cookie", "")
            self.assertIn("ps_lan_token=;", cookie_header)
            self.assertIn("Max-Age=0", cookie_header)
            self.assertIn("HttpOnly", cookie_header)
            self.assertIn("SameSite=Lax", cookie_header)
            st, _h, _raw = _http(port, "GET", "/api/state",
                                 headers={"Authorization": "Bearer " + direct_token})
            self.assertEqual(st, 401)
            # 缺 X-PhotoSorter 写头仍被写权限闸门拒绝（logout 走现有闸门）
            st, _h, _raw = _http(port, "POST", "/api/lan/auth", {"pin": "MyCustom#123"})
            tok2 = _json(_raw)["token"]
            st, _h, _raw = _http(port, "POST", "/api/lan/logout", {},
                                 headers={"Authorization": "Bearer " + tok2})
            self.assertEqual(st, 403)

            try:
                browser = pw.chromium.launch(channel="msedge", headless=True)
            except Exception:
                browser = pw.chromium.launch(headless=True)
            ctx = browser.new_context(viewport={"width": 390, "height": 844})
            page = ctx.new_page()
            page.goto("http://127.0.0.1:%d/index.html?mobile=1" % port, wait_until="load")
            page.wait_for_selector("#mobile-pin-overlay:not(.hidden)", timeout=8000)
            page.fill("#mobile-pin-input", "MyCustom#123")
            with page.expect_navigation(wait_until="load", timeout=10000):
                page.click("#mobile-pin-submit")
            page.wait_for_function(
                "() => !document.getElementById('mobile-pin-overlay') || "
                "document.getElementById('mobile-pin-overlay').classList.contains('hidden')",
                timeout=8000)
            page.wait_for_timeout(150)
            token = page.evaluate("() => localStorage.getItem('ps_lan_token') || ''")
            self.assertTrue(token)
            cookies = ctx.cookies()
            self.assertTrue(any(c["name"] == "ps_lan_token" for c in cookies), cookies)
            # 解锁后带该 token 访问 /api/state 应为 200
            st, _h, _raw = _http(port, "GET", "/api/state",
                                 headers={"Authorization": "Bearer " + token})
            self.assertEqual(st, 200)
            # 点退出连接 → 必须先调用 /api/lan/logout 清 Cookie + 吊销 token，再跳 /connect?manual=1
            page.wait_for_selector("#btn-mobile-logout", state="visible", timeout=8000)
            page.click("#btn-mobile-logout")
            page.wait_for_url("**/connect?manual=1", timeout=8000)
            self.assertTrue(page.url.endswith("/connect?manual=1"))
            cookies_after = ctx.cookies()
            self.assertFalse(any(c["name"] == "ps_lan_token" and c.get("value") for c in cookies_after),
                             cookies_after)
            self.assertIsNone(page.evaluate("() => localStorage.getItem('ps_lan_token')"))
            # 旧 token 作 Bearer / Cookie 复用均立即 401
            st, _h, _raw = _http(port, "GET", "/api/state",
                                 headers={"Authorization": "Bearer " + token})
            self.assertEqual(st, 401)
            st, _h, _raw = _http(port, "GET", "/api/state",
                                 headers={"Cookie": "ps_lan_token=" + token})
            self.assertEqual(st, 401)
            # 重开 /?mobile=1：必须 401 并弹出密码输入框，不能免密进图库
            page.goto("http://127.0.0.1:%d/index.html?mobile=1" % port, wait_until="load")
            page.wait_for_selector("#mobile-pin-overlay:not(.hidden)", timeout=8000)
        finally:
            if browser is not None:
                browser.close()
            pw.stop()
            httpd.shutdown()
            httpd.server_close()
            shutil.rmtree(tmp, ignore_errors=True)


if __name__ == "__main__":
    unittest.main()
