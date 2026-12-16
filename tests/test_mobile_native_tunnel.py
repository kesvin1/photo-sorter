# -*- coding: utf-8 -*-
r"""Android 原生加密 UDP 隧道的前端（p2p_client.js）行为测试（Item 90 Part 2，Playwright/msedge）。


通过注入假的 window.PhotoSorterAndroid（nativeTunnelConnect / nativeTunnelStatus / nativeTunnelClose）
与本地桩桥接/桩回环代理，验证：
1. 连接顺序：无直连候选时第 2 级原生加密 UDP 直连成功 → mode=native、不走 WebRTC、
   状态标显示「⚡ 原生加密直连 · 浏览/下载/删除」；
2. 原生模式请求经本地回环代理（/api/state、/api/trash、Range 头转发、streaming onChunk），
   非白名单写请求本地 403 readonly_mode 且不打到代理；
3. 原生 UDP 超时/打洞失败 → 自动回落第 3 级 WebRTC（发出 offer 信令），并关闭原生隧道；
4. PIN 鉴权失败 → badge「⚡ 原生加密直连 · 需要 PIN」→ 重新输入正确 PIN 后恢复原生直连。
"""
from __future__ import annotations

import functools
import http.server
import json
import shutil
import tempfile
import threading
import time
import unittest
import urllib.error
import urllib.parse
import urllib.request
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]


class _QuietServer(http.server.ThreadingHTTPServer):
    daemon_threads = True

    def handle_error(self, request, client_address):
        import sys
        exc = sys.exc_info()[1]
        if isinstance(exc, (ConnectionResetError, ConnectionAbortedError, BrokenPipeError)):
            return
        super().handle_error(request, client_address)


class _NativeProxyHandler(http.server.BaseHTTPRequestHandler):
    protocol_version = "HTTP/1.1"

    def log_message(self, *args):
        return

    def _cors(self):
        self.send_header("Access-Control-Allow-Origin", "*")
        self.send_header("Access-Control-Allow-Methods", "GET, HEAD, POST, OPTIONS")
        self.send_header("Access-Control-Allow-Headers",
                         "Range, Content-Type, X-PhotoSorter, X-PS-Proxy-Token")
        self.send_header("Access-Control-Expose-Headers", "Content-Range, Content-Length")

    def _send_json(self, status, obj):
        body = json.dumps(obj, ensure_ascii=False).encode("utf-8")
        self.send_response(status)
        self.send_header("Content-Type", "application/json; charset=utf-8")
        self.send_header("Content-Length", str(len(body)))
        self._cors()
        self.end_headers()
        if self.command != "HEAD":
            self.wfile.write(body)

    def _record(self, body=b""):
        row = {
            "method": self.command,
            "path": self.path,
            "range": self.headers.get("Range") or "",
            "token": self.headers.get("X-PS-Proxy-Token") or "",
            "body": body.decode("utf-8", "replace"),
        }
        with self.server.lock:
            self.server.requests.append(row)

    def do_OPTIONS(self):
        self._record()
        self.send_response(204)
        self._cors()
        self.send_header("Content-Length", "0")
        self.end_headers()

    def do_GET(self):
        self._record()
        if getattr(self.server, "dead", False):
            self._send_json(504, {"ok": False, "error": "tunnel_timeout",
                                  "message": "隧道请求超时"})
            return
        self._send_json(200, {"ok": True, "via": "native-proxy", "method": "GET",
                              "path": self.path,
                              "range": self.headers.get("Range") or ""})

    def do_HEAD(self):
        self._record()
        self._send_json(200, {"ok": True})

    def do_POST(self):
        length = int(self.headers.get("Content-Length") or 0)
        body = self.rfile.read(length) if length > 0 else b""
        self._record(body)
        if getattr(self.server, "dead", False):
            self._send_json(504, {"ok": False, "error": "tunnel_timeout",
                                  "message": "隧道请求超时"})
            return
        self._send_json(200, {"ok": True, "via": "native-proxy", "method": "POST",
                              "path": self.path, "body": body.decode("utf-8", "replace")})


class _StubBridgeHandler(http.server.BaseHTTPRequestHandler):
    protocol_version = "HTTP/1.1"

    def log_message(self, *args):
        return

    def _send_json(self, status, obj):
        body = json.dumps(obj, ensure_ascii=False).encode("utf-8")
        self.send_response(status)
        self.send_header("Content-Type", "application/json; charset=utf-8")
        self.send_header("Content-Length", str(len(body)))
        self.send_header("Access-Control-Allow-Origin", "*")
        self.send_header("Access-Control-Allow-Headers", "Content-Type")
        self.send_header("Access-Control-Allow-Methods", "GET, POST, OPTIONS")
        self.end_headers()
        self.wfile.write(body)

    def do_OPTIONS(self):
        self.send_response(204)
        self.send_header("Access-Control-Allow-Origin", "*")
        self.send_header("Access-Control-Allow-Headers", "Content-Type")
        self.send_header("Access-Control-Allow-Methods", "GET, POST, OPTIONS")
        self.send_header("Content-Length", "0")
        self.end_headers()

    def do_GET(self):
        if self.path.startswith("/bridge/resolve"):
            self._send_json(200, {"ok": True, "code": "ABC123", "candidates": [],
                                  "ice_servers": []})
            return
        if self.path.startswith("/bridge/signal"):
            self._send_json(200, {"ok": True, "messages": [], "latest_id": 0})
            return
        self._send_json(404, {"ok": False})

    def do_POST(self):
        length = int(self.headers.get("Content-Length") or 0)
        raw = self.rfile.read(length) if length > 0 else b""
        try:
            data = json.loads(raw.decode("utf-8"))
        except Exception:                                       # noqa: BLE001
            data = {}
        if self.path.startswith("/bridge/signal/ack"):
            self._send_json(200, {"ok": True})
            return
        if self.path.startswith("/bridge/signal"):
            with self.server.lock:
                self.server.signals.append(data)
            self._send_json(200, {"ok": True})
            return
        self._send_json(404, {"ok": False})


def _start_http(server_cls, handler):
    httpd = server_cls(("127.0.0.1", 0), handler)
    httpd.daemon_threads = True
    port = int(httpd.server_address[1])
    thread = threading.Thread(target=httpd.serve_forever,
                              kwargs={"poll_interval": 0.03}, daemon=True)
    thread.start()
    return httpd, port


class _ForwardProxyHandler(http.server.BaseHTTPRequestHandler):
    """E2E 用：模拟 LocalTunnelProxy（校验 X-PS-Proxy-Token，转发到真实 server.py；可切 504 模拟断开）。"""

    protocol_version = "HTTP/1.1"

    def log_message(self, *args):
        return

    def _send(self, status, body, ctype="application/octet-stream", headers=None):
        self.send_response(status)
        self.send_header("Content-Type", ctype)
        self.send_header("Content-Length", str(len(body)))
        for k, v in (headers or {}).items():
            self.send_header(k, v)
        self.send_header("Access-Control-Allow-Origin", "*")
        self.send_header("Access-Control-Allow-Methods", "GET, HEAD, POST, OPTIONS")
        self.send_header("Access-Control-Allow-Headers",
                         "Range, Content-Type, X-PhotoSorter, X-PS-Proxy-Token")
        self.send_header("Access-Control-Expose-Headers", "Content-Range, Content-Length")
        self.send_header("Connection", "close")
        self.end_headers()
        if self.command != "HEAD" and body:
            try:
                self.wfile.write(body)
            except (BrokenPipeError, ConnectionResetError, OSError):
                pass

    def _send_json(self, status, obj):
        self._send(status, json.dumps(obj, ensure_ascii=False).encode("utf-8"),
                   "application/json; charset=utf-8")

    def do_OPTIONS(self):
        self._send(204, b"", "text/plain")

    def _handle(self):
        token = getattr(self.server, "token", "")
        if token and self.headers.get("X-PS-Proxy-Token") != token:
            self._send_json(403, {"ok": False, "error": "forbidden_origin"})
            return
        if getattr(self.server, "dead", False):
            self._send_json(504, {"ok": False, "error": "tunnel_timeout",
                                  "message": "隧道请求超时"})
            return
        try:
            length = int(self.headers.get("Content-Length") or 0)
        except ValueError:
            length = 0
        body = self.rfile.read(length) if length > 0 else None
        fwd = {}
        for name in ("Range", "Content-Type", "X-PhotoSorter"):
            val = self.headers.get(name)
            if val:
                fwd[name] = val
        req = urllib.request.Request(self.server.upstream + self.path, data=body,
                                     headers=fwd, method=self.command)
        opener = urllib.request.build_opener(urllib.request.ProxyHandler({}))
        try:
            with opener.open(req, timeout=15) as r:
                data = b"" if self.command == "HEAD" else r.read()
                pass_headers = {}
                for name in ("Content-Range", "Accept-Ranges", "X-PhotoSorter-Thumb"):
                    val = r.headers.get(name)
                    if val:
                        pass_headers[name] = val
                self._send(int(r.status), data,
                           r.headers.get("Content-Type", "application/octet-stream"),
                           pass_headers)
        except urllib.error.HTTPError as e:
            data = e.read()
            pass_headers = {}
            for name in ("Content-Range", "Accept-Ranges", "X-PhotoSorter-Thumb"):
                val = e.headers.get(name)
                if val:
                    pass_headers[name] = val
            self._send(int(e.code), data,
                       e.headers.get("Content-Type", "application/json"), pass_headers)
        except Exception as exc:                                # noqa: BLE001
            self._send_json(502, {"ok": False, "error": "upstream_unreachable",
                                  "message": str(exc)})

    def do_GET(self):
        self._handle()

    def do_HEAD(self):
        self._handle()

    def do_POST(self):
        self._handle()


class _QuietStaticHandler(http.server.SimpleHTTPRequestHandler):
    def log_message(self, *args):
        return


class MobileNativeTunnelJsTests(unittest.TestCase):
    def setUp(self):
        self.tmp = Path(tempfile.mkdtemp(prefix="ps-native-js-"))
        self.httpds = []

    def tearDown(self):
        for httpd in reversed(self.httpds):
            try:
                httpd.shutdown()
                httpd.server_close()
            except Exception:                                   # noqa: BLE001
                pass
        shutil.rmtree(self.tmp, ignore_errors=True)

    def _servers(self):
        proxy = _QuietServer(("127.0.0.1", 0), _NativeProxyHandler)
        proxy.requests = []
        proxy.lock = threading.Lock()
        proxy.dead = False
        threading.Thread(target=proxy.serve_forever, kwargs={"poll_interval": 0.03},
                         daemon=True).start()
        self.httpds.append(proxy)

        bridge = _QuietServer(("127.0.0.1", 0), _StubBridgeHandler)
        bridge.signals = []
        bridge.lock = threading.Lock()
        threading.Thread(target=bridge.serve_forever, kwargs={"poll_interval": 0.03},
                         daemon=True).start()
        self.httpds.append(bridge)

        (self.tmp / "p2p_client.js").write_text(
            (ROOT / "web" / "p2p_client.js").read_text(encoding="utf-8"), encoding="utf-8")
        (self.tmp / "native.html").write_text(
            "<!doctype html><html><head><meta charset='utf-8'></head><body>"
            "<script src='p2p_client.js'></script></body></html>", encoding="utf-8")
        handler = functools.partial(_QuietStaticHandler, directory=str(self.tmp))
        static = _QuietServer(("127.0.0.1", 0), handler)
        threading.Thread(target=static.serve_forever, kwargs={"poll_interval": 0.03},
                         daemon=True).start()
        self.httpds.append(static)
        return {
            "proxy": proxy,
            "bridge": bridge,
            "bridge_url": "http://127.0.0.1:%d" % int(bridge.server_address[1]),
            "static_url": "http://127.0.0.1:%d" % int(static.server_address[1]),
        }

    def _stub_init_script(self, mode, proxy_port):
        return """
(() => {
  let mode = %s;
  const PROXY_PORT = %d;
  const PROXY_TOKEN = 'tok123';
  const calls = { connect: [], close: 0, status: [] };
  window.__nativeCalls = calls;
  window.__nativeControl = { setMode: (m) => { mode = m; } };
  let status = { ok: true, state: 'idle', connected: false, authOk: false,
                 proxyPort: PROXY_PORT, proxyToken: PROXY_TOKEN };
  function connectedStatus() {
    return { ok: true, state: 'connected', connected: true, authOk: true,
             proxyPort: PROXY_PORT, proxyUrl: 'http://127.0.0.1:' + PROXY_PORT,
             proxyToken: PROXY_TOKEN };
  }
  window.PhotoSorterAndroid = {
    getPref: (k) => { try { return localStorage.getItem('pref:' + k) || ''; } catch (e) { return ''; } },
    setPref: (k, v) => { try { localStorage.setItem('pref:' + k, v == null ? '' : String(v)); } catch (e) {} },
    beginSave: () => '{"ok":false,"error":"stub"}',
    appendSaveChunk: () => '{"ok":false,"error":"stub"}',
    finishSave: () => '{"ok":false,"error":"stub"}',
    cancelSave: () => '{"ok":true}',
    nativeTunnelSupported: () => true,
    nativeTunnelConnect: function (bridge, code, pin, clientId) {
      calls.connect.push({ bridge: bridge, code: code, pin: pin, clientId: clientId });
      if (mode === 'connected') {
        status = connectedStatus();
        return '{"ok":true}';
      }
      if (mode === 'authfail') {
        if (String(pin) === '135790') {
          status = connectedStatus();
          return '{"ok":true}';
        }
        status = { ok: true, state: 'auth_failed', connected: false, authOk: false,
                   error: 'PIN 不正确，还可以尝试 4 次', status: 401, remaining: 4, retryAfter: 0 };
        return '{"ok":true}';
      }
      status = { ok: true, state: 'failed', connected: false, authOk: false,
                 error: 'UDP 打洞失败：未收到合法 PUNCH_ACK' };
      return '{"ok":true}';
    },
    nativeTunnelStatus: () => { calls.status.push(status.state); return JSON.stringify(status); },
    nativeTunnelClose: () => { calls.close += 1; status = { ok: true, state: 'closed', connected: false, authOk: false }; },
  };
})();
""" % (json.dumps(mode), int(proxy_port))

    def _launch(self, mode):
        try:
            from playwright.sync_api import sync_playwright
        except Exception as exc:                                # noqa: BLE001
            raise unittest.SkipTest("缺少 Playwright：%s" % exc)
        import p2p_host
        if not p2p_host.find_edge():
            raise unittest.SkipTest("找不到 msedge.exe")
        return sync_playwright().start()

    def _start_stub_bridge(self):
        bridge = _QuietServer(("127.0.0.1", 0), _StubBridgeHandler)
        bridge.signals = []
        bridge.lock = threading.Lock()
        threading.Thread(target=bridge.serve_forever, kwargs={"poll_interval": 0.03},
                         daemon=True).start()
        self.httpds.append(bridge)
        return bridge, "http://127.0.0.1:%d" % int(bridge.server_address[1])

    def _start_forward_proxy(self, upstream, token="e2etok"):
        proxy = _QuietServer(("127.0.0.1", 0), _ForwardProxyHandler)
        proxy.dead = False
        proxy.token = token
        proxy.upstream = upstream
        threading.Thread(target=proxy.serve_forever, kwargs={"poll_interval": 0.03},
                         daemon=True).start()
        self.httpds.append(proxy)
        return proxy

    @staticmethod
    def _wait_offer(bridge, timeout=8.0):
        deadline = time.time() + timeout
        while time.time() < deadline:
            with bridge.lock:
                for sig in bridge.signals:
                    payload = sig.get("payload") or {}
                    if payload.get("type") == "offer":
                        return payload
            time.sleep(0.05)
        return None

    def _e2e_init_script(self, proxy_port, token):
        return """
(() => {
  const PROXY_PORT = %d;
  const PROXY_TOKEN = %s;
  let dead = false;
  let status = { ok: true, state: 'idle', connected: false, authOk: false,
                 proxyPort: PROXY_PORT, proxyToken: PROXY_TOKEN };
  function connectedStatus() {
    return { ok: true, state: 'connected', connected: true, authOk: true,
             proxyPort: PROXY_PORT, proxyUrl: 'http://127.0.0.1:' + PROXY_PORT,
             proxyToken: PROXY_TOKEN };
  }
  window.__e2eNativeCalls = { connect: [], close: 0 };
  window.__e2eKillNative = () => {
    dead = true;
    status = { ok: true, state: 'failed', connected: false, authOk: false,
               error: '原生 UDP 隧道失活：超过 3 秒未收到合法回包',
               proxyPort: PROXY_PORT, proxyToken: PROXY_TOKEN };
  };
  window.PhotoSorterAndroid = {
    getPref: (k) => { try { return localStorage.getItem('pref:' + k) || localStorage.getItem(k) || ''; } catch (e) { return ''; } },
    setPref: (k, v) => { try { localStorage.setItem('pref:' + k, v == null ? '' : String(v)); } catch (e) {} },
    beginSave: () => '{"ok":false,"error":"stub"}',
    appendSaveChunk: () => '{"ok":false,"error":"stub"}',
    finishSave: () => '{"ok":false,"error":"stub"}',
    cancelSave: () => '{"ok":true}',
    nativeTunnelSupported: () => true,
    nativeTunnelConnect: function (bridge, code, pin, clientId) {
      window.__e2eNativeCalls.connect.push({ bridge: bridge, code: code, pin: String(pin || ''), clientId: clientId });
      if (dead) {
        status = { ok: true, state: 'failed', connected: false, authOk: false,
                   error: 'UDP 打洞失败：未收到合法 PUNCH_ACK',
                   proxyPort: PROXY_PORT, proxyToken: PROXY_TOKEN };
        return '{"ok":true}';
      }
      if (String(pin) === '135790') {
        status = connectedStatus();
        return '{"ok":true}';
      }
      status = { ok: true, state: 'auth_failed', connected: false, authOk: false,
                 error: 'PIN 不正确，还可以尝试 4 次', status: 401, remaining: 4, retryAfter: 0,
                 proxyPort: PROXY_PORT, proxyToken: PROXY_TOKEN };
      return '{"ok":true}';
    },
    nativeTunnelStatus: () => JSON.stringify(status),
    nativeTunnelClose: () => { window.__e2eNativeCalls.close += 1;
      status = { ok: true, state: 'closed', connected: false, authOk: false };
    },
  };
})();
""" % (int(proxy_port), json.dumps(token))

    def test_native_connected_uses_local_proxy_and_skips_webrtc(self):
        env = self._servers()
        pw = self._launch("connected")
        browser = None
        try:
            browser = pw.chromium.launch(channel="msedge", headless=True)
            ctx = browser.new_context()
            ctx.add_init_script(self._stub_init_script("connected",
                                                       int(env["proxy"].server_address[1])))
            page = ctx.new_page()
            errors = []
            page.on("pageerror", lambda e: errors.append(str(e)))
            url = env["static_url"] + "/native.html?readonly=1&bridge=" + \
                urllib.parse.quote(env["bridge_url"], safe="") + "&code=ABC123"
            page.goto(url, wait_until="load", timeout=15000)
            page.wait_for_function(
                "() => window.P2PClient && window.P2PClient.current && "
                "window.P2PClient.current.mode === 'native' && "
                "window.P2PClient.current.connected && window.P2PClient.current.authOk",
                timeout=10000)
            page.wait_for_function(
                "() => (document.getElementById('p2p-readonly-badge') || {}).textContent === "
                "'⚡ 原生加密直连 · 浏览/下载/删除'", timeout=5000)
            info = page.evaluate("""() => ({
              conn: window.P2PClient.connectionInfo(),
              badge: document.getElementById('p2p-readonly-badge').textContent,
              calls: window.__nativeCalls,
              state: window.P2PClient.getState(),
            })""")
            self.assertEqual(info["conn"]["state"], "native")
            self.assertEqual(info["conn"]["text"], "⚡ 原生加密直连")
            self.assertEqual(info["badge"], "⚡ 原生加密直连 · 浏览/下载/删除")
            self.assertEqual(len(info["calls"]["connect"]), 1)
            self.assertEqual(info["calls"]["connect"][0]["bridge"], env["bridge_url"])
            self.assertEqual(info["calls"]["connect"][0]["code"], "ABC123")
            # 没有走 WebRTC：桩桥接未收到 offer 信令
            with env["bridge"].lock:
                offer_signals = [s for s in env["bridge"].signals
                                 if str((s.get("payload") or {}).get("type")) == "offer"]
            self.assertEqual(offer_signals, [], "原生 UDP 打通后不应再走 WebRTC")

            # 原生模式请求经本地回环代理（patchFetch 劫持 /api/*）
            state_res = page.evaluate("""async () => {
              const res = await window.fetch('/api/state');
              return { status: res.status, body: await res.json() };
            }""")
            self.assertEqual(state_res["status"], 200)
            self.assertEqual(state_res["body"]["via"], "native-proxy")
            self.assertIn("/api/state", state_res["body"]["path"])

            trash_res = page.evaluate("""async () => {
              const res = await window.fetch('/api/trash', {
                method: 'POST', headers: { 'Content-Type': 'application/json' },
                body: JSON.stringify({ ids: ['p1'] }),
              });
              return { status: res.status, body: await res.json() };
            }""")
            self.assertEqual(trash_res["status"], 200)
            self.assertEqual(trash_res["body"]["method"], "POST")
            self.assertIn('"ids":["p1"]', trash_res["body"]["body"])

            # 手机整理写白名单：原生隧道适配器与后端 MOBILE_WRITE_PATHS 对齐放行
            mobile_writes = (
                ("/api/favorite", {"ids": ["p1"]}),
                ("/api/categories/add", {"name": "人物"}),
                ("/api/classify", {"id": "p1", "hotkey": "1"}),
                ("/api/classify-batch", {"ids": ["p1"], "hotkey": "1"}),
                ("/api/mobile/quick-buttons",
                 {"buttons": [{"key": "1", "target": "人物"},
                              {"key": "2", "target": ""}]}),
                ("/api/undo", {}),
            )
            for path, payload in mobile_writes:
                res = page.evaluate("""async ([path, payload]) => {
                  const r = await window.fetch(path, {
                    method: 'POST', headers: { 'Content-Type': 'application/json' },
                    body: JSON.stringify(payload),
                  });
                  return { status: r.status, body: await r.json() };
                }""", [path, payload])
                self.assertEqual(res["status"], 200, (path, res))
                self.assertEqual(res["body"]["via"], "native-proxy", path)
                self.assertEqual(res["body"]["path"], path, path)

            denied = page.evaluate("""async () => {
              const res = await window.fetch('/api/category/add', {
                method: 'POST', headers: { 'Content-Type': 'application/json' },
                body: JSON.stringify({ name: 'x' }),
              });
              return { status: res.status, body: await res.json() };
            }""")
            self.assertEqual(denied["status"], 403)
            self.assertEqual(denied["body"]["error"], "readonly_mode")

            range_res = page.evaluate("""async () => {
              const res = await window.P2PClient.current.rawRequest('/api/file?id=f1', {
                method: 'GET', headers: { Range: 'bytes=0-99' },
              });
              return { status: res.status, body: await res.json() };
            }""")
            self.assertEqual(range_res["status"], 200)
            self.assertEqual(range_res["body"]["range"], "bytes=0-99")

            stream_res = page.evaluate("""async () => {
              let got = 0;
              const result = await window.P2PClient.current.rawRequest('/api/state', {
                method: 'GET', streaming: true, onChunk: (chunk, received) => { got = received; },
              });
              return { status: result.status, received: result.received, got: got };
            }""")
            self.assertEqual(stream_res["status"], 200)
            self.assertGreater(stream_res["received"], 0)
            self.assertEqual(stream_res["got"], stream_res["received"])

            with env["proxy"].lock:
                rows = list(env["proxy"].requests)
                paths = [(r["method"], r["path"]) for r in rows]
            self.assertIn(("GET", "/api/state"), paths)
            self.assertIn(("POST", "/api/trash"), paths)
            for path, _payload in mobile_writes:
                self.assertIn(("POST", path), paths)
            self.assertIn(("GET", "/api/file?id=f1"), paths)
            self.assertNotIn(("POST", "/api/category/add"), paths)
            self.assertTrue(rows)
            actual_rows = [r for r in rows if r["method"] != "OPTIONS"]
            self.assertTrue(actual_rows)
            self.assertTrue(all(r["token"] == "tok123" for r in actual_rows), actual_rows)
            self.assertEqual(errors, [], "原生直连页面出现 JS 错误：%s" % errors)
        finally:
            if browser is not None:
                try:
                    browser.close()
                except Exception:                               # noqa: BLE001
                    pass
            pw.stop()

    def test_native_failure_falls_back_to_webrtc_and_closes_tunnel(self):
        env = self._servers()
        pw = self._launch("fallback")
        browser = None
        try:
            browser = pw.chromium.launch(channel="msedge", headless=True)
            ctx = browser.new_context()
            ctx.add_init_script(self._stub_init_script("fallback",
                                                       int(env["proxy"].server_address[1])))
            page = ctx.new_page()
            url = env["static_url"] + "/native.html?readonly=1&bridge=" + \
                urllib.parse.quote(env["bridge_url"], safe="") + "&code=ABC123"
            page.goto(url, wait_until="load", timeout=15000)
            page.wait_for_function(
                "() => window.P2PClient && window.P2PClient.current && "
                "window.P2PClient.current.mode === 'p2p'", timeout=10000)
            deadline = time.time() + 8
            offer = None
            while time.time() < deadline:
                with env["bridge"].lock:
                    for sig in env["bridge"].signals:
                        payload = sig.get("payload") or {}
                        if payload.get("type") == "offer":
                            offer = payload
                            break
                if offer is not None:
                    break
                time.sleep(0.05)
            self.assertIsNotNone(offer, "原生 UDP 失败后未回落 WebRTC 发 offer")
            snap = page.evaluate("""() => ({
              mode: window.P2PClient.current.mode,
              calls: window.__nativeCalls,
              lastError: window.P2PClient.current._nativeLastError || '',
              state: window.P2PClient.getState(),
            })""")
            self.assertEqual(snap["mode"], "p2p")
            self.assertGreaterEqual(len(snap["calls"]["connect"]), 1)
            self.assertGreaterEqual(snap["calls"]["close"], 1)
            self.assertIn("打洞失败", snap["lastError"])
            self.assertIn("UDP 打洞失败", snap["state"].get("nativeLastError", ""))
        finally:
            if browser is not None:
                try:
                    browser.close()
                except Exception:                               # noqa: BLE001
                    pass
            pw.stop()

    def test_native_auth_failure_badge_then_retry_with_pin_succeeds(self):
        env = self._servers()
        pw = self._launch("authfail")
        browser = None
        try:
            browser = pw.chromium.launch(channel="msedge", headless=True)
            ctx = browser.new_context()
            ctx.add_init_script(self._stub_init_script("authfail",
                                                       int(env["proxy"].server_address[1])))
            page = ctx.new_page()
            url = env["static_url"] + "/native.html?readonly=1&bridge=" + \
                urllib.parse.quote(env["bridge_url"], safe="") + "&code=ABC123"
            page.goto(url, wait_until="load", timeout=15000)
            page.wait_for_function(
                "() => window.P2PClient && window.P2PClient.current && "
                "window.P2PClient.current.mode === 'native' && "
                "window.P2PClient.current.connected && !window.P2PClient.current.authOk",
                timeout=10000)
            page.wait_for_function(
                "() => (document.getElementById('p2p-readonly-badge') || {}).textContent === "
                "'⚡ 原生加密直连 · 需要 PIN'", timeout=5000)
            before = page.evaluate("""() => ({
              conn: window.P2PClient.connectionInfo(),
              badge: document.getElementById('p2p-readonly-badge').textContent,
              authError: window.P2PClient.current.authError ? window.P2PClient.current.authError.message : '',
              remaining: window.P2PClient.current.authError ? window.P2PClient.current.authError.remaining : 0,
            })""")
            self.assertEqual(before["conn"]["state"], "auth_needed")
            self.assertEqual(before["badge"], "⚡ 原生加密直连 · 需要 PIN")
            self.assertIn("PIN 不正确", before["authError"])
            self.assertEqual(before["remaining"], 4)

            retry = page.evaluate("""async () => {
              const result = await window.P2PClient.current.authenticate('135790');
              return result;
            }""")
            self.assertTrue(retry.get("ok"), retry)
            page.wait_for_function(
                "() => window.P2PClient.current.authOk && "
                "(document.getElementById('p2p-readonly-badge') || {}).textContent === "
                "'⚡ 原生加密直连 · 浏览/下载/删除'", timeout=5000)
            after = page.evaluate("""async () => {
              const res = await window.fetch('/api/state');
              return { conn: window.P2PClient.connectionInfo(),
                       body: await res.json() };
            }""")
            self.assertEqual(after["conn"]["state"], "native")
            self.assertEqual(after["body"]["via"], "native-proxy")
        finally:
            if browser is not None:
                try:
                    browser.close()
                except Exception:                               # noqa: BLE001
                    pass
            pw.stop()


    def test_native_proxy_504_triggers_reconnect_and_falls_back_to_webrtc(self):
        env = self._servers()
        pw = self._launch("504")
        browser = None
        try:
            browser = pw.chromium.launch(channel="msedge", headless=True)
            ctx = browser.new_context()
            ctx.add_init_script(self._stub_init_script(
                "connected", int(env["proxy"].server_address[1])))
            page = ctx.new_page()
            url = env["static_url"] + "/native.html?readonly=1&bridge=" + \
                urllib.parse.quote(env["bridge_url"], safe="") + "&code=ABC123"
            page.goto(url, wait_until="load", timeout=15000)
            page.wait_for_function(
                "() => window.P2PClient && window.P2PClient.current && "
                "window.P2PClient.current.mode === 'native' && "
                "window.P2PClient.current.connected && window.P2PClient.current.authOk",
                timeout=10000)
            # 模拟宿主断开：本机代理回 504 tunnel_timeout，且下次原生重连失败 → 应触发 reconnect 并回落 WebRTC
            env["proxy"].dead = True
            page.evaluate("() => { window.__nativeControl.setMode('fallback'); "
                          "window.fetch('/api/state').catch(() => null); }")
            page.wait_for_function(
                "() => window.P2PClient.current.mode === 'p2p'", timeout=10000)
            offer = self._wait_offer(env["bridge"], 8.0)
            self.assertIsNotNone(offer, "代理 504 后未触发重连并回落 WebRTC")
            snap = page.evaluate("() => ({ calls: window.__nativeCalls, "
                                 "mode: window.P2PClient.current.mode })")
            self.assertEqual(snap["mode"], "p2p")
            self.assertGreaterEqual(len(snap["calls"]["connect"]), 2)
            self.assertGreaterEqual(snap["calls"]["close"], 1)
            with env["proxy"].lock:
                rows = list(env["proxy"].requests)
            self.assertTrue(any(r["path"].startswith("/api/state") and r["token"] == "tok123"
                                for r in rows), rows)
        finally:
            if browser is not None:
                try:
                    browser.close()
                except Exception:                               # noqa: BLE001
                    pass
            pw.stop()

    def test_native_state_callback_failed_triggers_reconnect(self):
        env = self._servers()
        pw = self._launch("callback")
        browser = None
        try:
            browser = pw.chromium.launch(channel="msedge", headless=True)
            ctx = browser.new_context()
            ctx.add_init_script(self._stub_init_script(
                "connected", int(env["proxy"].server_address[1])))
            page = ctx.new_page()
            url = env["static_url"] + "/native.html?readonly=1&bridge=" + \
                urllib.parse.quote(env["bridge_url"], safe="") + "&code=ABC123"
            page.goto(url, wait_until="load", timeout=15000)
            page.wait_for_function(
                "() => window.P2PClient && window.P2PClient.current && "
                "window.P2PClient.current.mode === 'native' && "
                "window.P2PClient.current.connected && window.P2PClient.current.authOk",
                timeout=10000)
            # 模拟 MainActivity 回调：原生层 nativeTunnelStatus 变为 failed 并通知 JS
            page.evaluate("() => { window.__nativeControl.setMode('fallback'); "
                          "window.__psNativeTunnelState({ state: 'failed', "
                          "error: '原生 UDP 隧道失活：超过 45 秒未收到合法回包' }); }")
            page.wait_for_function(
                "() => window.P2PClient.current.mode === 'p2p'", timeout=10000)
            offer = self._wait_offer(env["bridge"], 8.0)
            self.assertIsNotNone(offer, "原生失活回调未触发重连回落 WebRTC")
            snap = page.evaluate("() => ({ calls: window.__nativeCalls, "
                                 "error: window.P2PClient.current._nativeLastError || '' })")
            self.assertGreaterEqual(len(snap["calls"]["connect"]), 2)
            self.assertIn("打洞失败", snap["error"])
        finally:
            if browser is not None:
                try:
                    browser.close()
                except Exception:                               # noqa: BLE001
                    pass
            pw.stop()

    def test_real_app_wrong_pin_auto_overlay_then_correct_pin_loads_and_heartbeat_reconnect(self):
        """P2-2 + P2-1 E2E：真实 index.html+app.js+mobile.js+p2p_client.js + 错 PIN 启动。"""
        import paths
        import server
        from PIL import Image
        home = self.tmp / "e2e-home"
        lib = self.tmp / "e2e-lib"
        lib.mkdir()
        paths.ensure_app_dirs(home)
        Image.new("RGB", (64, 48), (180, 90, 60)).save(str(lib / "a.jpg"), "JPEG")
        state = server.AppState(paths.config_file(home), home,
                                log=lambda _m: None, load_last=False)
        state.open_library(str(lib), persist=False)
        httpd = server.make_server(state, port=0)
        port = int(httpd.server_address[1])
        threading.Thread(target=httpd.serve_forever, kwargs={"poll_interval": 0.05},
                         daemon=True).start()
        self.httpds.append(httpd)
        bridge, bridge_url = self._start_stub_bridge()
        proxy = self._start_forward_proxy("http://127.0.0.1:%d" % port, token="e2etok")
        proxy_port = int(proxy.server_address[1])
        pw = self._launch("e2e")
        browser = None
        try:
            browser = pw.chromium.launch(channel="msedge", headless=True)
            ctx = browser.new_context()
            ctx.add_init_script(self._e2e_init_script(proxy_port, "e2etok"))
            page = ctx.new_page()
            errors = []
            page.on("pageerror", lambda e: errors.append(str(e)))
            url = "http://127.0.0.1:%d/?mobile=1&readonly=1&bridge=%s&code=ABC123" % (
                port, urllib.parse.quote(bridge_url, safe=""))
            t0 = time.time()
            page.goto(url, wait_until="load", timeout=15000)
            # P2-2：首次原生 PIN 为空/错误 → <5s 自动弹出 PIN 解锁层（不是卡在等待 /api/state）
            page.wait_for_selector("#mobile-pin-overlay:not(.hidden)", timeout=5000)
            overlay_elapsed = time.time() - t0
            self.assertLess(overlay_elapsed, 5.0,
                            "PIN 解锁层弹出过慢：%.2fs" % overlay_elapsed)
            pre = page.evaluate("""() => ({
              mode: window.P2PClient.current.mode,
              connected: window.P2PClient.current.connected,
              authOk: window.P2PClient.current.authOk,
              state: window.P2PClient.connectionInfo().state,
            })""")
            self.assertEqual(pre["mode"], "native")
            self.assertTrue(pre["connected"])
            self.assertFalse(pre["authOk"])
            self.assertEqual(pre["state"], "auth_needed")

            # 错误 PIN：保持解锁层并显示后端 401 错误
            page.fill("#mobile-pin-input", "000000")
            page.click("#mobile-pin-submit")
            page.wait_for_function(
                "() => ((document.getElementById('mobile-pin-error') || {}).textContent || '')"
                ".includes('PIN')", timeout=5000)
            self.assertTrue(page.locator("#mobile-pin-overlay").is_visible())

            # 正确 PIN：立刻重连并载入图库（location.reload 后持久化 PIN 自动连回）
            page.fill("#mobile-pin-input", "135790")
            page.click("#mobile-pin-submit")
            page.wait_for_function(
                "() => window.photoSorter && window.photoSorter.state && "
                "window.photoSorter.state.counts && window.photoSorter.state.counts.total === 1",
                timeout=10000)
            page.wait_for_function(
                "() => window.P2PClient.current.mode === 'native' && "
                "window.P2PClient.current.authOk && "
                "((document.getElementById('mobile-conn-pill') || {}).getAttribute"
                " ? (document.getElementById('mobile-conn-pill').getAttribute('title') || '') : '')"
                " === '⚡ 原生加密直连 · 浏览/下载/删除 · 分类/收藏'", timeout=8000)
            hidden = page.evaluate(
                "() => !document.getElementById('mobile-pin-overlay') || "
                "document.getElementById('mobile-pin-overlay').classList.contains('hidden')")
            self.assertTrue(hidden, "PIN 正确解锁后解锁层未隐藏")
            calls_before = page.evaluate("() => window.__e2eNativeCalls")

            # P2-1：模拟宿主断开 → app.js heartbeat 对 native 走 /api/health 探活 → 代理 504 →
            # 自动重走 3 级选路，原生失败回落 WebRTC 发出 offer
            page.evaluate("() => window.__e2eKillNative()")
            proxy.dead = True
            page.wait_for_function(
                "() => window.P2PClient.current.mode === 'p2p'", timeout=12000)
            offer = self._wait_offer(bridge, 8.0)
            self.assertIsNotNone(offer, "native 失活后 heartbeat 未触发重连回落 WebRTC")
            calls_after = page.evaluate("() => window.__e2eNativeCalls")
            self.assertGreaterEqual(len(calls_after["connect"]),
                                    len(calls_before["connect"]) + 1)
            self.assertGreaterEqual(calls_after["close"], calls_before["close"] + 1)
            self.assertEqual(errors, [], "真实 App 原生隧道 E2E 出现 JS 错误：%s" % errors)
        finally:
            if browser is not None:
                try:
                    browser.close()
                except Exception:                               # noqa: BLE001
                    pass
            pw.stop()


if __name__ == "__main__":
    unittest.main()
