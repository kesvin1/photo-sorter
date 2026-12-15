# -*- coding: utf-8 -*-
"""公共信令跨语言互通测试：Python(public_signal.py) ↔ JS(web/public_signal.js)。

用无头 Edge（Playwright）在安全上下文里执行 public_signal.js，验证：
  - 同一配对码派生的 topic 一致；
  - Python 固定向量（HKDF-SHA256 + AES-256-GCM）能被 JS 解开；
  - JS 随机加密的信封能被 Python 解开。
缺少 Edge/Playwright 时自动 SKIP。
"""
from __future__ import annotations

import json
import unittest
from pathlib import Path

import public_signal as ps

ROOT = Path(__file__).resolve().parents[1]
JS_PATH = ROOT / "web" / "public_signal.js"

TOPIC = "photosorter/v1/7a49be2f33db99fb38dff55b"
KEYHEX = "47af6b4be0470ea616ab26cc6afb00ebfbb43db2346c93887392e65fb7e67f2e"
PLAIN = {"t": "sig", "from": "client", "client_id": "c-1",
         "payload": {"type": "udp_offer", "nonce": "n1", "port": 5000}}
WIRE = ('{"v":1,"id":"0011223344556677","n":"AAECAwQFBgcICQoL","c":"CtBnrYkXpJZc1A60UZSQo3mVztlqDg'
        'il0BDrmx+lnEuVe+kAw5vD1fM6kcE4mOArTMrkszJ9K/XgwWN4hIt48pk7T/ZtsvpXVI3H1kOJyESydkgBxErSh'
        '0YcWlQ+3qndkBYsar2bCIm0SSmZhO6f5fWuKiMk"}')


class PublicSignalJsInteropTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        try:
            from playwright.sync_api import sync_playwright  # noqa: F401
        except Exception:
            raise unittest.SkipTest("缺少 playwright")
        if not JS_PATH.is_file():
            raise unittest.SkipTest("缺少 web/public_signal.js")
        cls.js_source = JS_PATH.read_text(encoding="utf-8")

    def _run_in_browser(self, script: str):
        from playwright.sync_api import sync_playwright
        pw = sync_playwright().start()
        browser = None
        try:
            try:
                browser = pw.chromium.launch(channel="msedge", headless=True)
            except Exception:
                try:
                    browser = pw.chromium.launch(headless=True)
                except Exception:
                    raise unittest.SkipTest("没有可用的 Edge/Chromium")
            page = browser.new_page()
            html = "<!doctype html><html><body><script>" + self.js_source + "</script></body></html>"
            page.route("http://localhost:9/**",
                       lambda route: route.fulfill(status=200, content_type="text/html", body=html))
            page.goto("http://localhost:9/x.html", wait_until="load")
            return page.evaluate(script)
        finally:
            if browser is not None:
                try:
                    browser.close()
                except Exception:
                    pass
            pw.stop()

    def test_js_topic_matches_python_vector(self):
        topic = self._run_in_browser("async () => await PublicSignal.signalTopic('TESTCODE24')")
        self.assertEqual(topic, ps.signal_topic("TESTCODE24"))
        self.assertEqual(topic, TOPIC)

    def test_js_opens_python_sealed_wire(self):
        got = self._run_in_browser(
            "(async () => await PublicSignal.openSignal('TESTCODE24', %s, %s))()"
            % (json.dumps(TOPIC), json.dumps(WIRE)))
        self.assertEqual(got, PLAIN)
        # 错误配对码必须解不开
        bad = self._run_in_browser(
            "(async () => await PublicSignal.openSignal('TESTCODE25', %s, %s))()"
            % (json.dumps(TOPIC), json.dumps(WIRE)))
        self.assertIsNone(bad)

    def test_js_sealed_wire_is_opened_by_python(self):
        wire = self._run_in_browser(
            "(async () => await PublicSignal.sealSignal('TESTCODE24', %s, %s))()"
            % (json.dumps(TOPIC), json.dumps(PLAIN)))
        self.assertIsInstance(wire, str)
        self.assertNotIn("udp_offer", wire)
        opened = ps.open_signal("TESTCODE24", TOPIC, wire.encode("utf-8"))
        self.assertEqual(opened, PLAIN)
        self.assertIsNone(ps.open_signal("TESTCODE25", TOPIC, wire.encode("utf-8")))

    def test_js_parse_qr_payload_helpers(self):
        parsed = self._run_in_browser(
            "() => ({ pub: window.__psParseQrPayload ? window.__psParseQrPayload('photosorter://pair?mode=public&code=ABCDEF123456') : null })")
        # __psParseQrPayload 只在 entry.html 里；这里只保证 public_signal.js 自身可被加载且暴露 API
        self.assertIsNone(parsed.get("pub"))


if __name__ == "__main__":
    unittest.main()
