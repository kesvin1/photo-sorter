# -*- coding: utf-8 -*-
r"""手机端与纯搭桥 P2P 第一阶段测试（Item 82）。


覆盖：
  - lan_access：默认 127.0.0.1 行为不变、--lan 远端 401、PIN 正确换 Token（Cookie/Bearer）、
    错误 PIN 限流、Host 白名单（LAN IPv4 / 全局 IPv6 / 本机 .local）、Token 签名与过期、
    候选地址筛选（过滤 fe80:: / 回环 / 非私网 IPv4）与选路优先级（LAN IPv4 → 全局 IPv6）；
  - bridge_server：register / resolve / TTL 过期清理 / secret 冲突 / signal 32KB 严格上限 /
    媒体载荷拒绝 / 无媒体中继接口 / health 不泄露房间码与地址 / /connect 静态引导页；
  - 桌面端 LAN 服务与桥接服务的登记联动。

全部在临时目录与随机端口运行，不碰真实图库与 8795。
"""
from __future__ import annotations

import http.client
import json
import os
import shutil
import socket
import struct
import sys
import tempfile
import threading
import time
import unittest
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from unittest import mock
from pathlib import Path
from urllib.parse import urlencode

ROOT = Path(__file__).resolve().parents[1]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

import bridge_server  # noqa: E402
import lan_access      # noqa: E402
import library         # noqa: E402
import paths           # noqa: E402
import server          # noqa: E402


def make_state(tmp: Path):
    home = tmp / "home"
    lib = tmp / "lib"
    lib.mkdir(parents=True, exist_ok=True)
    paths.ensure_app_dirs(home)
    for idx, name in enumerate(("a.jpg", "b.jpg", "c.png")):
        p = lib / name
        p.write_bytes(b"\x89PNG\r\n\x1a\n" + b"x" * 16)
        ts = 1760000000 + idx * 10
        os.utime(p, (ts, ts))
    state = server.AppState(paths.config_file(home), home,
                            log=lambda _m: None, load_last=False)
    state.open_library(str(lib))
    state.save_categories([{"name": "人物"}])
    return state, home, lib


def closed_port() -> int:
    s = socket.socket()
    try:
        s.bind(("127.0.0.1", 0))
        return int(s.getsockname()[1])
    finally:
        s.close()


class HttpMixin:
    port = 0

    def request(self, method, path, body=None, headers=None, host="127.0.0.1"):
        conn = http.client.HTTPConnection(host, self.port, timeout=10)
        h = dict(headers or {})
        data = None
        if body is not None:
            if isinstance(body, (dict, list)):
                data = json.dumps(body, ensure_ascii=False).encode("utf-8")
                h.setdefault("Content-Type", "application/json")
            elif isinstance(body, str):
                data = body.encode("utf-8")
                h.setdefault("Content-Type", "application/json")
            else:
                data = body
        try:
            conn.request(method, path, body=data, headers=h)
            resp = conn.getresponse()
            raw = resp.read()
            hs = {k.lower(): v for k, v in resp.getheaders()}
            return resp.status, hs, raw
        finally:
            conn.close()

    def get_json(self, path, headers=None, host="127.0.0.1", **params):
        if params:
            path += "?" + urlencode(params)
        status, hs, raw = self.request("GET", path, headers=headers, host=host)
        try:
            data = json.loads(raw.decode("utf-8") or "{}")
        except Exception:                                       # noqa: BLE001
            data = {}
        return status, hs, data


# --------------------------------------------------------------------------- 地址探测 / 选路
class AddressAndRankTests(unittest.TestCase):
    def test_classify_ip_filters_link_local_and_non_private(self):
        self.assertEqual(lan_access.classify_ip("192.168.1.5"), "lan_ipv4")
        self.assertEqual(lan_access.classify_ip("10.0.0.8"), "lan_ipv4")
        self.assertEqual(lan_access.classify_ip("172.20.1.9"), "lan_ipv4")
        self.assertIsNone(lan_access.classify_ip("8.8.8.8"))
        self.assertEqual(lan_access.classify_ip("127.0.0.1"), "loopback")
        self.assertIsNone(lan_access.classify_ip("169.254.10.2"))
        self.assertEqual(lan_access.classify_ip("2408:8207:1234::5"), "global_ipv6")
        self.assertIsNone(lan_access.classify_ip("fe80::1"))
        self.assertIsNone(lan_access.classify_ip("fe80::abcd%12"))
        self.assertEqual(lan_access.classify_ip("::1"), "loopback")
        self.assertIsNone(lan_access.classify_ip("fd00::1"))
        self.assertIsNone(lan_access.classify_ip("not-an-ip"))

    def test_build_address_entries_and_urls(self):
        entries = lan_access.build_address_entries([
            "fe80::1", "2408:8207:1234::5", "192.168.1.5", "10.0.0.2",
            "8.8.8.8", "127.0.0.1", "169.254.1.2", "fd00::1", "192.168.1.5",
        ], 8795)
        self.assertEqual([e["kind"] for e in entries],
                         ["lan_ipv4", "lan_ipv4", "global_ipv6"])
        self.assertEqual(len(entries), 3)
        self.assertIn("http://[2408:8207:1234::5]:8795/", [e["url"] for e in entries])
        for entry in entries:
            self.assertTrue(entry["url"].startswith("http://"))

    def test_detect_local_addresses_only_returns_candidates(self):
        for entry in lan_access.detect_local_addresses(8795):
            self.assertIn(entry["kind"], ("lan_ipv4", "global_ipv6"))
            self.assertNotIn("fe80", entry["host"].lower())
            self.assertNotEqual(entry["host"], "127.0.0.1")
            self.assertTrue(entry["url"].startswith("http://"))

    def test_rank_candidates_priority_lan_ipv4_before_global_ipv6(self):
        candidates = [
            "http://[2408:8207::1]:8795/",
            "http://example.com:8795/",
            "http://192.168.1.10:8795/",
            "http://10.0.0.5:8795/",
            {"url": "http://[2408:8207::2]:8795/"},
        ]
        ranked = lan_access.rank_candidates(candidates)
        self.assertEqual(ranked[0], "http://192.168.1.10:8795/")
        self.assertEqual(ranked[1], "http://10.0.0.5:8795/")
        self.assertEqual(ranked[2], "http://[2408:8207::1]:8795/")
        self.assertEqual(ranked[3], {"url": "http://[2408:8207::2]:8795/"})
        self.assertEqual(ranked[4], "http://example.com:8795/")

    def test_probe_direct_url_and_probe_candidates(self):
        class HealthHandler(BaseHTTPRequestHandler):
            def log_message(self, fmt, *args):
                return

            def do_GET(self):
                body = b'{"ok":true,"service":"photo-sorter"}'
                self.send_response(200 if self.path.startswith("/api/health") else 404)
                self.send_header("Content-Type", "application/json")
                self.send_header("Content-Length", str(len(body)))
                self.end_headers()
                self.wfile.write(body)

        httpd = ThreadingHTTPServer(("127.0.0.1", 0), HealthHandler)
        httpd.daemon_threads = True
        port = int(httpd.server_address[1])
        thread = threading.Thread(target=httpd.serve_forever,
                                  kwargs={"poll_interval": 0.05}, daemon=True)
        thread.start()
        try:
            live = "http://127.0.0.1:%d/" % port
            dead = "http://127.0.0.1:%d/" % closed_port()
            self.assertTrue(lan_access.probe_direct_url(live, timeout=1.0))
            self.assertFalse(lan_access.probe_direct_url(dead, timeout=0.5))
            chosen = lan_access.probe_candidates([dead, live], timeout=0.5)
            self.assertEqual(chosen, live)
        finally:
            httpd.shutdown()
            httpd.server_close()
            thread.join(timeout=3)


# --------------------------------------------------------------------------- 虚拟网卡 / 并发探测 / 持久身份
IPCONFIG_SAMPLE = (
    "Windows IP 配置\r\n"
    "\r\n"
    "未知适配器 vgate0:\r\n"
    "\r\n"
    "   连接特定的 DNS 后缀 . . . . . . . : \r\n"
    "   描述. . . . . . . . . . . . . . . : Rust Wintun Tunnel Tunnel\r\n"
    "   IPv4 地址 . . . . . . . . . . . . : 172.16.0.6(首选)\r\n"
    "\r\n"
    "以太网适配器 以太网:\r\n"
    "\r\n"
    "   描述. . . . . . . . . . . . . . . : Realtek PCIe GbE Family Controller\r\n"
    "   本地链接 IPv6 地址. . . . . . . . : fe80::1dde:7cbf:d6d5:569c%19(首选)\r\n"
    "   IPv4 地址 . . . . . . . . . . . . : 192.168.1.10(首选)\r\n"
    "   IPv6 地址 . . . . . . . . . . . . : 2001:4860:4ce2:68e1::1002(首选)\r\n"
)


def _fake_getaddrinfo(entries):
    out = []
    for ip in entries:
        if ":" in ip:
            out.append((socket.AF_INET6, socket.SOCK_STREAM, 0, "", (ip, 0, 0, 0)))
        else:
            out.append((socket.AF_INET, socket.SOCK_STREAM, 0, "", (ip, 0)))
    return out


class VirtualAdapterAndConcurrencyTests(unittest.TestCase):
    def test_parse_ipconfig_adapters_marks_wintun_virtual_and_physical(self):
        adapters = lan_access.parse_ipconfig_adapters(IPCONFIG_SAMPLE)
        self.assertEqual(len(adapters), 2)
        self.assertEqual(adapters[0]["name"], "未知适配器 vgate0")
        self.assertEqual(adapters[0]["description"], "Rust Wintun Tunnel Tunnel")
        self.assertIn("172.16.0.6", adapters[0]["addresses"])
        self.assertTrue(lan_access.adapter_is_virtual(adapters[0]))
        self.assertFalse(lan_access.adapter_is_virtual(adapters[1]))
        self.assertEqual(adapters[1]["description"], "Realtek PCIe GbE Family Controller")
        self.assertIn("192.168.1.10", adapters[1]["addresses"])

    def test_detect_local_addresses_excludes_virtual_when_physical_exists(self):
        adapters = lan_access.parse_ipconfig_adapters(IPCONFIG_SAMPLE)
        infos = _fake_getaddrinfo(["172.16.0.6", "2001:4860:4ce2:68e1::1002", "192.168.1.10"])
        with mock.patch.object(lan_access.socket, "getaddrinfo", return_value=infos), \
                mock.patch.object(lan_access, "_try_socket_ip", return_value=None):
            entries = lan_access.detect_local_addresses(8795, adapters=adapters)
        hosts = [e["host"] for e in entries]
        self.assertEqual(hosts[0], "192.168.1.10")           # 物理局域网 IPv4 排第一
        self.assertIn("2001:4860:4ce2:68e1::1002", hosts)
        self.assertNotIn("172.16.0.6", hosts)             # 虚拟网卡地址直接剔除
        self.assertEqual([e["kind"] for e in entries], ["lan_ipv4", "global_ipv6"])

    def test_detect_local_addresses_virtual_only_falls_back(self):
        adapters = [{"name": "utun8", "description": "Rust Wintun Tunnel Tunnel #2",
                     "addresses": ["172.16.0.7"]}]
        infos = _fake_getaddrinfo(["172.16.0.7"])
        with mock.patch.object(lan_access.socket, "getaddrinfo", return_value=infos), \
                mock.patch.object(lan_access, "_try_socket_ip", return_value=None):
            entries = lan_access.detect_local_addresses(8795, adapters=adapters)
        self.assertEqual([e["host"] for e in entries], ["172.16.0.7"])
        self.assertTrue(entries[0]["virtual"])

    def test_detect_local_addresses_without_adapter_info_puts_172_after_ipv6(self):
        infos = _fake_getaddrinfo(["172.16.0.7", "192.168.1.10", "2001:4860:4ce2:68e1::1002"])
        with mock.patch.object(lan_access.socket, "getaddrinfo", return_value=infos), \
                mock.patch.object(lan_access, "_try_socket_ip", return_value=None):
            entries = lan_access.detect_local_addresses(8795, adapters=[])
        self.assertEqual([e["host"] for e in entries],
                         ["192.168.1.10", "2001:4860:4ce2:68e1::1002", "172.16.0.7"])

    def test_probe_candidates_concurrent_and_rank_first(self):
        def fake_probe(url, timeout=1.5):
            time.sleep(0.22)
            return ("2408:8207::1" in url) or ("10.0.0.5" in url)

        with mock.patch.object(lan_access, "probe_direct_url", side_effect=fake_probe):
            start = time.time()
            chosen = lan_access.probe_candidates([
                "http://[2408:8207::1]:8795/",
                "http://10.0.0.5:8795/",
                "http://dead.invalid:8795/",
            ], timeout=0.4)
            elapsed = time.time() - start
        # 3 个候选串行需要 0.66s；并发应约 0.22s（留足余量仍须 < 0.55s）
        self.assertLess(elapsed, 0.55)
        self.assertEqual(chosen, "http://10.0.0.5:8795/")     # 局域网 IPv4 优先于全局 IPv6

    def test_rank_order_lan_ipv4_then_ipv6_then_public_ipv4(self):
        """选路优先级：同局域网 IPv4 → IPv6（外网优先 v6）→ 公网 IPv4 兜底；CGNAT 不算公网 IPv4。"""
        cands = ["http://8.8.4.4:8795/", "http://[2408:8207:1234::5]:8795/",
                 "http://192.168.1.9:8795/"]
        ranked = lan_access.rank_candidates(cands)
        self.assertEqual(ranked, ["http://192.168.1.9:8795/",
                                  "http://[2408:8207:1234::5]:8795/",
                                  "http://8.8.4.4:8795/"])
        self.assertEqual(lan_access.classify_public_ipv4("8.8.8.8"), "public_ipv4")
        self.assertIsNone(lan_access.classify_public_ipv4("100.64.1.2"))   # CGNAT
        self.assertIsNone(lan_access.classify_public_ipv4("192.168.1.9"))
        self.assertIsNone(lan_access.classify_public_ipv4("2408:8207::5"))

    def test_rank_candidates_respects_entry_virtual_and_rank_fields(self):
        items = [
            {"url": "http://172.16.0.7:8795/", "virtual": True},
            {"url": "http://[2408:8207::1]:8795/", "kind": "global_ipv6", "rank": 1},
            {"url": "http://192.168.1.10:8795/", "kind": "lan_ipv4", "rank": 0},
        ]
        ranked = lan_access.rank_candidates(items)
        self.assertEqual([x["url"] for x in ranked],
                         ["http://192.168.1.10:8795/", "http://[2408:8207::1]:8795/",
                          "http://172.16.0.7:8795/"])


class MobileIdentityTests(unittest.TestCase):
    LONG_CODE_RE = r"^[23456789ABCDEFGHJKMNPQRSTVWXYZ]{20}$"
    DISPLAY_CODE_RE = r"^[23456789ABCDEFGHJKMNPQRSTVWXYZ]{5}(?:-[23456789ABCDEFGHJKMNPQRSTVWXYZ]{5}){3}$"

    def test_persists_pair_code_secret_pin_across_reload_and_reset(self):
        home = Path(tempfile.mkdtemp(prefix="photo-identity-"))
        try:
            ident = lan_access.MobileIdentity(home).load_or_create()
            self.assertRegex(ident.pair_code, self.LONG_CODE_RE)
            self.assertRegex(lan_access.format_pair_code(ident.pair_code), self.DISPLAY_CODE_RE)
            self.assertEqual(lan_access.normalize_pair_code(lan_access.format_pair_code(ident.pair_code)),
                             ident.pair_code)
            self.assertGreaterEqual(len(ident.pair_code), 20)
            self.assertRegex(ident.pin, r"^\d{6}$")
            self.assertGreaterEqual(len(ident.host_secret), 32)
            self.assertTrue((home / "mobile_identity.json").is_file())
            self.assertTrue(lan_access.is_valid_pair_code(ident.pair_code))
            self.assertTrue(lan_access.is_valid_pair_code(lan_access.format_pair_code(ident.pair_code)))
            self.assertFalse(lan_access.is_valid_pair_code("123456"))
            again = lan_access.MobileIdentity(home).load_or_create()
            self.assertEqual((again.pair_code, again.host_secret, again.pin),
                             (ident.pair_code, ident.host_secret, ident.pin))
            new_code = again.reset_pair_code()
            self.assertNotEqual(new_code, ident.pair_code)
            self.assertRegex(new_code, self.LONG_CODE_RE)
            self.assertEqual(lan_access.MobileIdentity(home).load_or_create().pair_code, new_code)
            new_pin = again.reset_pin()
            self.assertNotEqual(new_pin, ident.pin)
            self.assertEqual(lan_access.MobileIdentity(home).load_or_create().pin, new_pin)
            with self.assertRaises(ValueError):
                again.update(pair_code="123456")
            with self.assertRaises(ValueError):
                again.update(pair_code="ABCDE-FGHIJ-KLMNO-PQRST")  # 含易混淆非法字符 I/L/O
            # 分块连字符格式可被 update 规范化保存
            chunked = lan_access.format_pair_code(ident.pair_code)
            again.update(pair_code=chunked)
            self.assertEqual(again.pair_code, ident.pair_code)
        finally:
            shutil.rmtree(home, ignore_errors=True)

    def test_legacy_six_digit_code_migrates_to_long_code_keeping_secret_and_pin(self):
        home = Path(tempfile.mkdtemp(prefix="photo-identity-legacy-"))
        try:
            legacy_secret = "ab" * 16
            (home / "mobile_identity.json").write_text(json.dumps({
                "version": 1, "pair_code": "482913",
                "host_secret": legacy_secret, "pin": "246810",
            }), encoding="utf-8")
            ident = lan_access.MobileIdentity(home).load_or_create()
            self.assertRegex(ident.pair_code, self.LONG_CODE_RE)
            self.assertNotEqual(ident.pair_code, "482913")
            self.assertEqual(ident.host_secret, legacy_secret)
            self.assertEqual(ident.pin, "246810")
            saved = json.loads((home / "mobile_identity.json").read_text(encoding="utf-8"))
            self.assertEqual(saved["version"], 2)
            self.assertEqual(saved["pair_code"], ident.pair_code)
            # 再次加载保持长码不变
            again = lan_access.MobileIdentity(home).load_or_create()
            self.assertEqual(again.pair_code, ident.pair_code)
            # 分块展示与二维码密钥格式
            d = ident.as_dict()
            self.assertEqual(d["pair_code_display"], lan_access.format_pair_code(ident.pair_code))
        finally:
            shutil.rmtree(home, ignore_errors=True)

    def test_corrupt_or_partial_file_is_repaired_and_saved(self):
        home = Path(tempfile.mkdtemp(prefix="photo-identity-bad-"))
        try:
            (home / "mobile_identity.json").write_text("{not json", encoding="utf-8")
            ident = lan_access.MobileIdentity(home).load_or_create()
            self.assertRegex(ident.pair_code, self.LONG_CODE_RE)
            self.assertRegex(ident.pin, r"^\d{6}$")
            data = json.loads((home / "mobile_identity.json").read_text(encoding="utf-8"))
            self.assertEqual(data["pair_code"], ident.pair_code)
            self.assertEqual(data["pin"], ident.pin)
            # 只改坏一个字段：其余保留，坏字段补新值
            data["pin"] = "12"
            (home / "mobile_identity.json").write_text(json.dumps(data), encoding="utf-8")
            again = lan_access.MobileIdentity(home).load_or_create()
            self.assertEqual(again.pair_code, ident.pair_code)
            self.assertEqual(again.host_secret, ident.host_secret)
            self.assertRegex(again.pin, r"^\d{6}$")
        finally:
            shutil.rmtree(home, ignore_errors=True)


# --------------------------------------------------------------------------- LanAccess 单元
class LanAccessUnitTests(unittest.TestCase):
    def test_generate_pin_and_defaults(self):
        pin = lan_access.generate_pin()
        self.assertRegex(pin, r"^\d{6}$")
        lan = lan_access.LanAccess(enabled=True, pin="123456", candidate_ips=["192.168.1.5"])
        self.assertEqual(lan.pin, "123456")
        self.assertTrue(len(lan.secret) >= 32)
        with self.assertRaises(ValueError):
            lan_access.LanAccess(enabled=True, pin="12345")

    def test_env_flag_parsing(self):
        self.assertTrue(lan_access.env_lan_enabled({"PHOTO_SORTER_LAN": "1"}))
        self.assertTrue(lan_access.env_lan_enabled({"PHOTO_SORTER_LAN": "true"}))
        self.assertTrue(lan_access.env_lan_enabled({"PHOTO_SORTER_LAN": "YES"}))
        self.assertFalse(lan_access.env_lan_enabled({}))
        self.assertFalse(lan_access.env_lan_enabled({"PHOTO_SORTER_LAN": "0"}))

    def test_host_allowed_lan_vs_default(self):
        lan = lan_access.LanAccess(
            enabled=True, pin="123456", hostname="my-pc",
            candidate_ips=["192.168.1.50", "2408:8207:abcd::9"])
        self.assertTrue(lan.host_allowed("127.0.0.1:8795"))
        self.assertTrue(lan.host_allowed("localhost:8795"))
        self.assertTrue(lan.host_allowed("[::1]:8795"))
        self.assertTrue(lan.host_allowed("192.168.1.50:8795"))
        self.assertTrue(lan.host_allowed("192.168.1.50"))
        self.assertTrue(lan.host_allowed("[2408:8207:abcd::9]:8795"))
        self.assertTrue(lan.host_allowed("my-pc.local:8795"))
        self.assertFalse(lan.host_allowed("other-pc.local:8795"))
        self.assertFalse(lan.host_allowed("192.168.1.51:8795"))
        self.assertFalse(lan.host_allowed("[2408:8207:abcd::10]:8795"))
        self.assertFalse(lan.host_allowed("[fe80::1]:8795"))
        self.assertFalse(lan.host_allowed("evil.com"))
        self.assertFalse(lan.host_allowed("127.0.0.1.evil.com"))
        self.assertFalse(lan.host_allowed("my-pc.local.evil.com"))
        self.assertFalse(lan.host_allowed(""))

        off = lan_access.LanAccess(enabled=False)
        self.assertTrue(off.host_allowed("127.0.0.1:8795"))
        self.assertTrue(off.host_allowed("localhost"))
        self.assertFalse(off.host_allowed("192.168.1.50:8795"))
        self.assertFalse(off.host_allowed("my-pc.local:8795"))
        self.assertFalse(off.host_allowed("evil.com"))

    def test_token_sign_verify_expiry_and_headers(self):
        now = [1000.0]
        lan = lan_access.LanAccess(
            enabled=True, pin="123456", secret="s" * 32,
            clock=lambda: now[0], session_ttl=60, loopback_trusted=False,
            candidate_ips=["192.168.1.5"])
        token = lan.issue_token()
        payload = lan.verify_token(token)
        self.assertIsNotNone(payload)
        self.assertEqual(payload["exp"], 1060)
        self.assertIsNone(lan.verify_token(token + "x"))
        self.assertIsNone(lan.verify_token("garbage"))
        self.assertEqual(lan.token_from_headers({"Authorization": "Bearer " + token}), token)
        self.assertEqual(lan.token_from_headers({"Cookie": "a=1; ps_lan_token=%s; b=2" % token}),
                         token)
        self.assertTrue(lan.is_authorized("192.168.1.99", {"Authorization": "Bearer " + token}))
        self.assertFalse(lan.is_authorized("192.168.1.99", {"Cookie": "ps_lan_token=bad"}))
        self.assertFalse(lan.is_authorized("127.0.0.1", {}))      # 本实例 loopback_trusted=False
        default_local = lan_access.LanAccess(enabled=True, pin="123456")
        self.assertTrue(default_local.is_authorized("127.0.0.1", {}))
        self.assertTrue(default_local.is_authorized("::1", {}))
        self.assertTrue(lan_access.is_loopback_ip("::1"))
        self.assertTrue(lan_access.is_loopback_ip("::ffff:127.0.0.1"))
        now[0] = 1061.0
        self.assertIsNone(lan.verify_token(token))

    def test_authenticate_rate_limit_and_recovery(self):
        now = [2000.0]
        lan = lan_access.LanAccess(
            enabled=True, pin="135790", secret="k" * 32,
            clock=lambda: now[0], session_ttl=120,
            max_attempts=3, attempt_window=10.0,
            loopback_trusted=False, candidate_ips=["192.168.1.5"])
        ok, info = lan.authenticate("000000", "10.0.0.9")
        self.assertFalse(ok)
        self.assertEqual(info["status"], 401)
        self.assertEqual(info["remaining"], 2)
        ok, info = lan.authenticate("111111", "10.0.0.9")
        self.assertEqual(info["status"], 401)
        self.assertEqual(info["remaining"], 1)
        ok, info = lan.authenticate("222222", "10.0.0.9")
        self.assertFalse(ok)
        self.assertEqual(info["status"], 429)
        self.assertGreaterEqual(info["retry_after"], 1)
        # 锁定期间即使 PIN 正确也拒绝
        ok, info = lan.authenticate("135790", "10.0.0.9")
        self.assertFalse(ok)
        self.assertEqual(info["status"], 429)
        # 另一个 IP 不受影响
        ok, info = lan.authenticate("135790", "10.0.0.10")
        self.assertTrue(ok)
        self.assertIn("token", info)
        self.assertIn("ps_lan_token=", info["cookie"])
        self.assertIn("HttpOnly", info["cookie"])
        self.assertIn("SameSite=Lax", info["cookie"])
        # 窗口过期后恢复
        now[0] += 11.0
        ok, info = lan.authenticate("135790", "10.0.0.9")
        self.assertTrue(ok)
        self.assertEqual(info["expires_in"], 120)


# --------------------------------------------------------------------------- 默认模式（127.0.0.1 不变）
class DefaultModeServerTests(unittest.TestCase, HttpMixin):
    def setUp(self):
        self.tmp = Path(tempfile.mkdtemp(prefix="photo-mobile-default-"))
        self.state, self.home, self.lib = make_state(self.tmp)
        self.httpd = server.make_server(self.state, port=0)
        self.port = int(self.httpd.server_address[1])
        self.thread = threading.Thread(
            target=self.httpd.serve_forever, kwargs={"poll_interval": 0.05}, daemon=True)
        self.thread.start()

    def tearDown(self):
        try:
            self.httpd.shutdown()
            self.httpd.server_close()
        finally:
            self.thread.join(timeout=3)
            shutil.rmtree(self.tmp, ignore_errors=True)

    def test_default_listens_loopback_only_and_needs_no_pin(self):
        self.assertEqual(self.httpd.server_address[0], "127.0.0.1")
        with self.assertRaises(ValueError):
            server.make_server(self.state, host="0.0.0.0")
        status, _hs, data = self.get_json("/api/state")
        self.assertEqual(status, 200)
        self.assertEqual(data["counts"]["total"], 3)
        status, _hs, data = self.get_json("/api/health")
        self.assertEqual(status, 200)
        self.assertTrue(data["ok"])
        self.assertIn("pid", data)
        self.assertNotIn("lan", data)
        status, _hs, data = self.get_json("/api/lan/info")
        self.assertEqual(status, 200)
        self.assertFalse(data["enabled"])
        self.assertEqual(data["pin"], "")
        self.assertEqual(data["address_urls"], [])
        # 未开启 --lan 时登录接口明确拒绝
        status, _hs, raw = self.request("POST", "/api/lan/auth", {"pin": "123456"})
        self.assertEqual(status, 400)
        self.assertIn("未开启局域网模式", raw.decode("utf-8"))
        # 默认 Host 白名单不变
        status, _hs, raw = self.request("GET", "/api/health", headers={"Host": "evil.com"})
        self.assertEqual(status, 403)
        self.assertIn("Host", raw.decode("utf-8"))
        status, _hs, _raw = self.request(
            "GET", "/api/health", headers={"Host": "192.168.1.50:%d" % self.port})
        self.assertEqual(status, 403)
        # 新静态页在默认模式也能访问（不改变 API 行为）
        status, _hs, raw = self.request("GET", "/connect")
        self.assertEqual(status, 200)
        self.assertIn("手机连接照片筛选器", raw.decode("utf-8"))
        status, _hs, raw = self.request("GET", "/mobile.js")
        self.assertEqual(status, 200)
        self.assertIn("PSConnect", raw.decode("utf-8"))
        status, _hs, raw = self.request("GET", "/mobile.css")
        self.assertEqual(status, 200)
        self.assertGreater(len(raw), 100)


# --------------------------------------------------------------------------- 缩略图批量接口
class ThumbsBatchTests(unittest.TestCase, HttpMixin):
    """GET /api/thumbs?w=&ids=a,b,c：最多 27 张一批的二进制包（PSB1）。"""

    def setUp(self):
        self.tmp = Path(tempfile.mkdtemp(prefix="photo-thumbs-batch-"))
        self.state, self.home, self.lib = make_state(self.tmp)
        self.httpd = server.make_server(self.state, port=0)
        self.port = int(self.httpd.server_address[1])
        self.thread = threading.Thread(
            target=self.httpd.serve_forever, kwargs={"poll_interval": 0.05}, daemon=True)
        self.thread.start()

    def tearDown(self):
        try:
            self.httpd.shutdown()
            self.httpd.server_close()
        finally:
            self.thread.join(timeout=3)
            shutil.rmtree(self.tmp, ignore_errors=True)

    def _parse_batch(self, raw):
        self.assertEqual(raw[:4], b"PSB1")
        count = struct.unpack(">I", raw[4:8])[0]
        off = 8
        out = []
        for _ in range(count):
            idlen = struct.unpack(">H", raw[off:off + 2])[0]
            off += 2
            token = raw[off:off + idlen].decode("utf-8")
            off += idlen
            status, type_code, dlen = struct.unpack(">IBI", raw[off:off + 9])
            off += 9
            data = raw[off:off + dlen]
            off += dlen
            out.append((token, status, type_code, data))
        self.assertEqual(off, len(raw))
        return out

    def test_batch_returns_all_thumbs_in_one_binary_packet(self):
        names = ("a.jpg", "b.jpg", "c.png")
        ids = [library.photo_id(n) for n in names]
        status, hs, raw = self.request(
            "GET", "/api/thumbs?w=220&ids=" + ",".join(ids))
        self.assertEqual(status, 200)
        self.assertEqual(hs.get("content-type"), "application/vnd.ps.thumbs")
        entries = self._parse_batch(raw)
        self.assertEqual([e[0] for e in entries], ids)
        by_id = {e[0]: e for e in entries}
        for name, token in zip(names, ids):
            _t, st, type_code, data = by_id[token]
            self.assertEqual(st, 0)
            # 测试素材是假图，Pillow 解不开 → 走原图降级，字节应等于原文件
            self.assertEqual(data, (self.lib / name).read_bytes())
            self.assertEqual(type_code, 2 if name.endswith(".png") else 0)
        # 单张 /api/thumb 行为不变
        status, hs, raw = self.request("GET", "/api/thumb?w=220&id=" + ids[0])
        self.assertEqual(status, 200)
        self.assertEqual(raw, (self.lib / "a.jpg").read_bytes())

    def test_batch_validates_count_and_reports_bad_ids_per_entry(self):
        status, _hs, raw = self.request("GET", "/api/thumbs?w=220&ids=")
        self.assertEqual(status, 400)
        self.assertIn("ids", raw.decode("utf-8"))
        status, _hs, raw = self.request(
            "GET", "/api/thumbs?w=220&ids=" + ",".join(["x"] * 28))
        self.assertEqual(status, 400)
        # 单个坏 id 不让整批失败：包照回，坏项 status 非 0、data 为空；好项正常
        good = library.photo_id("a.jpg")
        status, _hs, raw = self.request(
            "GET", "/api/thumbs?w=220&ids=" + good + ",!!!bad")
        self.assertEqual(status, 200)
        entries = {e[0]: e for e in self._parse_batch(raw)}
        self.assertEqual(entries[good][1], 0)
        self.assertEqual(entries[good][3], (self.lib / "a.jpg").read_bytes())
        bad = entries["!!!bad"]
        self.assertIn(bad[1], (403, 404))
        self.assertEqual(bad[3], b"")


# --------------------------------------------------------------------------- LAN 模式集成
class LanServerIntegrationTests(unittest.TestCase, HttpMixin):
    def setUp(self):
        self.tmp = Path(tempfile.mkdtemp(prefix="photo-mobile-lan-"))
        self.state, self.home, self.lib = make_state(self.tmp)
        self.lan = lan_access.LanAccess(
            enabled=True, pin="246810", secret="u" * 32,
            loopback_trusted=False,
            candidate_ips=["192.168.1.50", "2408:8207:abcd::9"],
            hostname="test-pc", max_attempts=3, attempt_window=60.0,
            session_ttl=3600)
        self.httpd = server.make_server(self.state, port=0, lan=self.lan)
        self.port = int(self.httpd.server_address[1])
        self.thread = threading.Thread(
            target=self.httpd.serve_forever, kwargs={"poll_interval": 0.05}, daemon=True)
        self.thread.start()

    def tearDown(self):
        try:
            self.httpd.shutdown()
            self.httpd.server_close()
        finally:
            self.thread.join(timeout=3)
            shutil.rmtree(self.tmp, ignore_errors=True)

    def _token(self):
        status, _hs, raw = self.request("POST", "/api/lan/auth", {"pin": "246810"})
        self.assertEqual(status, 200, raw)
        return json.loads(raw.decode("utf-8"))["token"]

    def _auth_headers(self, token, **extra):
        headers = {"Authorization": "Bearer " + token}
        headers.update(extra)
        return headers

    def test_remote_unauth_401_with_exemptions(self):
        status, _hs, data = self.get_json("/api/state")
        self.assertEqual(status, 401)
        self.assertFalse(data["ok"])
        self.assertTrue(data["auth_required"])
        status, _hs, data = self.get_json("/api/lan/info")
        self.assertEqual(status, 401)
        self.assertNotIn("246810", json.dumps(data))
        # 极简健康状态：免认证但不泄露 pid/version
        status, _hs, data = self.get_json("/api/health")
        self.assertEqual(status, 200)
        self.assertTrue(data["ok"])
        self.assertTrue(data["auth_required"])
        self.assertNotIn("pid", data)
        self.assertNotIn("version", data)
        # 静态页免认证
        status, _hs, raw = self.request("GET", "/")
        self.assertEqual(status, 200)
        self.assertIn("照片筛选器", raw.decode("utf-8"))
        status, _hs, raw = self.request("GET", "/connect")
        self.assertEqual(status, 200)
        self.assertIn("手机连接照片筛选器", raw.decode("utf-8"))
        status, _hs, raw = self.request("GET", "/app.js")
        self.assertEqual(status, 200)
        status, _hs, raw = self.request("GET", "/mobile.js")
        self.assertEqual(status, 200)
        # 写接口未认证 401
        status, _hs, raw = self.request("POST", "/api/refresh", {},
                                        headers={"X-PhotoSorter": "1"})
        self.assertEqual(status, 401)

    def test_pin_auth_issues_token_and_cookie(self):
        status, hs, raw = self.request("POST", "/api/lan/auth", {"pin": "000000"})
        self.assertEqual(status, 401)
        data = json.loads(raw.decode("utf-8"))
        self.assertFalse(data["ok"])
        self.assertEqual(data["remaining"], 2)
        self.assertNotIn("set-cookie", hs)

        status, hs, raw = self.request("POST", "/api/lan/auth", {"pin": "246810"})
        self.assertEqual(status, 200)
        data = json.loads(raw.decode("utf-8"))
        self.assertTrue(data["ok"])
        token = data["token"]
        self.assertTrue(token)
        self.assertEqual(data["expires_in"], 3600)
        cookie = hs.get("set-cookie", "")
        self.assertIn("ps_lan_token=", cookie)
        self.assertIn("HttpOnly", cookie)
        self.assertIn("SameSite=Lax", cookie)

        # Bearer 访问受保护 API
        status, _hs, st = self.get_json("/api/state",
                                        headers={"Authorization": "Bearer " + token})
        self.assertEqual(status, 200)
        self.assertEqual(st["root"], str(self.lib.resolve()))
        self.assertEqual(st["counts"]["total"], 3)
        # Cookie 访问受保护 API
        status, _hs, st2 = self.get_json("/api/state",
                                         headers={"Cookie": "ps_lan_token=" + token})
        self.assertEqual(status, 200)
        self.assertEqual(st2["root"], str(self.lib.resolve()))
        # 错误/篡改 Token 拒绝
        status, _hs, _ = self.get_json("/api/state",
                                       headers={"Authorization": "Bearer " + token + "x"})
        self.assertEqual(status, 401)
        status, _hs, _ = self.get_json("/api/state",
                                       headers={"Authorization": "Bearer invalid"})
        self.assertEqual(status, 401)
        # 认证后 /api/lan/info 可读，health 也回到完整版
        status, _hs, info = self.get_json("/api/lan/info",
                                          headers={"Authorization": "Bearer " + token})
        self.assertEqual(status, 200)
        self.assertTrue(info["enabled"])
        self.assertEqual(info["pin"], "246810")
        self.assertEqual([a["kind"] for a in info["addresses"]],
                         ["lan_ipv4", "global_ipv6"])
        self.assertIn("192.168.1.50", info["allowed_ips"])
        status, _hs, health = self.get_json("/api/health",
                                            headers={"Authorization": "Bearer " + token})
        self.assertEqual(status, 200)
        self.assertIn("pid", health)

    def test_wrong_pin_rate_limit_locks_correct_pin(self):
        for idx in range(2):
            status, _hs, raw = self.request("POST", "/api/lan/auth", {"pin": "111111"})
            self.assertEqual(status, 401, raw)
        status, hs, raw = self.request("POST", "/api/lan/auth", {"pin": "111111"})
        self.assertEqual(status, 429)
        data = json.loads(raw.decode("utf-8"))
        self.assertGreaterEqual(data["retry_after"], 1)
        self.assertTrue(hs.get("retry-after"))
        # 锁定期内正确 PIN 也被限流
        status, _hs, raw = self.request("POST", "/api/lan/auth", {"pin": "246810"})
        self.assertEqual(status, 429)
        self.assertFalse(json.loads(raw.decode("utf-8"))["ok"])

    def test_lan_host_whitelist(self):
        for host in ("127.0.0.1:%d" % self.port, "localhost:%d" % self.port,
                     "192.168.1.50:%d" % self.port,
                     "[2408:8207:abcd::9]:%d" % self.port,
                     "test-pc.local:%d" % self.port):
            status, _hs, _raw = self.request("GET", "/api/health", headers={"Host": host})
            self.assertEqual(status, 200, host)
        for host in ("evil.com", "192.168.1.51:%d" % self.port,
                     "[2408:8207:abcd::10]:%d" % self.port,
                     "[fe80::1]:%d" % self.port, "test-pc.local.evil.com"):
            status, _hs, raw = self.request("GET", "/api/health", headers={"Host": host})
            self.assertEqual(status, 403, host)
            self.assertIn("Host", raw.decode("utf-8"))

    def test_write_origin_and_xphototsorter_still_enforced(self):
        token = self._token()
        status, _hs, raw = self.request("POST", "/api/refresh", {},
                                        headers={"Authorization": "Bearer " + token})
        self.assertEqual(status, 403)       # 缺 X-PhotoSorter
        status, _hs, raw = self.request(
            "POST", "/api/refresh", {},
            headers={"Authorization": "Bearer " + token, "X-PhotoSorter": "1",
                     "Origin": "http://evil.com"})
        self.assertEqual(status, 403)
        status, _hs, raw = self.request(
            "POST", "/api/refresh", {},
            headers={"Authorization": "Bearer " + token, "X-PhotoSorter": "1",
                     "Origin": "http://127.0.0.1:%d" % self.port})
        self.assertEqual(status, 200)

    def test_bridge_register_via_desktop_api(self):
        now = [1000.0]
        store = bridge_server.BridgeStore(ttl=900, clock=lambda: now[0])
        bhttpd = bridge_server.make_bridge_server("127.0.0.1", 0, store=store)
        bport = int(bhttpd.server_address[1])
        bthread = threading.Thread(target=bhttpd.serve_forever,
                                   kwargs={"poll_interval": 0.05}, daemon=True)
        bthread.start()
        try:
            token = self._token()
            bridge_url = "http://127.0.0.1:%d" % bport
            status, _hs, raw = self.request(
                "POST", "/api/lan/bridge/register",
                {"bridge_url": bridge_url, "ttl": 120},
                headers={"Authorization": "Bearer " + token, "X-PhotoSorter": "1"})
            self.assertEqual(status, 200, raw)
            data = json.loads(raw.decode("utf-8"))
            self.assertTrue(data["ok"])
            self.assertRegex(data["code"], r"^[23456789ABCDEFGHJKMNPQRSTVWXYZ]{20}$")
            self.assertEqual(len(data["candidates"]), 2)
            self.assertIn("/connect?", data["connect_url"])
            # 手机端凭配对码在桥接服务换取候选地址
            conn = http.client.HTTPConnection("127.0.0.1", bport, timeout=5)
            try:
                conn.request("GET", "/bridge/resolve?code=" + data["code"])
                resp = conn.getresponse()
                body = json.loads(resp.read().decode("utf-8"))
            finally:
                conn.close()
            self.assertEqual(resp.status, 200)
            self.assertEqual(body["candidates"], data["candidates"])
            # 桌面 info 展示桥接配对状态
            status, _hs, info = self.get_json(
                "/api/lan/info", headers={"Authorization": "Bearer " + token})
            self.assertEqual(status, 200)
            self.assertTrue(info["bridge"]["configured"])
            self.assertEqual(info["bridge"]["url"], bridge_url)
            self.assertTrue(info["bridge"]["reachable"])
            self.assertEqual(info["bridge"]["active_rooms"], 1)
            self.assertEqual(info["bridge"]["last"]["code"], data["code"])
            self.assertFalse(info["bridge"]["last"]["expired"])
            # Item 112：/api/lan/info 也回显持久身份里的长配对码（含分块展示）
            self.assertRegex(info["pair_code"], r"^[23456789ABCDEFGHJKMNPQRSTVWXYZ]{20}$")
            self.assertRegex(info["pair_code_display"],
                             r"^[23456789ABCDEFGHJKMNPQRSTVWXYZ]{5}(?:-[23456789ABCDEFGHJKMNPQRSTVWXYZ]{5}){3}$")
            # 桥接服务同时接受带分块连字符的同一配对码（normalize_code 去分隔符）
            conn = http.client.HTTPConnection("127.0.0.1", bport, timeout=5)
            try:
                chunked = lan_access.format_pair_code(data["code"])
                conn.request("GET", "/bridge/resolve?code=" + chunked)
                resp = conn.getresponse()
                body2 = json.loads(resp.read().decode("utf-8"))
            finally:
                conn.close()
            self.assertEqual(resp.status, 200)
            self.assertEqual(body2["code"], data["code"])
        finally:
            bhttpd.shutdown()
            bhttpd.server_close()
            bthread.join(timeout=3)

    def test_bridge_register_without_url_reports_error(self):
        """Item 115：未显式配置时默认走免费公共信标（不绑定私人 IP）；断网时如实返回错误。"""
        old = os.environ.pop(lan_access.BRIDGE_ENV, None)
        try:
            token = self._token()
            status, _hs, info = self.get_json(
                "/api/lan/info", headers={"Authorization": "Bearer " + token})
            self.assertEqual(status, 200)
            self.assertTrue(info["bridge"]["configured"])
            self.assertEqual(info["bridge"]["url"], "https://ntfy.sh/photosorter-v1")
            self.assertEqual(info["bridge"]["mode"], "ntfy-public")
            status, _hs, raw = self.request(
                "POST", "/api/lan/bridge/register", {},
                headers={"Authorization": "Bearer " + token, "X-PhotoSorter": "1"})
            # 零配置默认走公共免费 ntfy 信标：联网时直接登记成功（不落私人 IP）；离线时如实报错
            if status == 200:
                reg = json.loads(raw.decode("utf-8"))
                self.assertTrue(reg.get("ok"))
                self.assertEqual(reg.get("bridge_url"), "https://ntfy.sh/photosorter-v1")
                self.assertRegex(reg.get("code") or "", r"^[A-Z0-9]{20}$")
                self.assertTrue(reg.get("candidates"))
                self.assertTrue(all(not str(c).startswith("http://203.0.113.") for c in reg["candidates"]))
            else:
                self.assertIn(status, (400, 502), raw[:200])
                text = raw.decode("utf-8", "replace")
                self.assertTrue("信标" in text or "桥接" in text, text)
        finally:
            if old is not None:
                os.environ[lan_access.BRIDGE_ENV] = old


# --------------------------------------------------------------------------- BridgeStore 单元
class BridgeStoreUnitTests(unittest.TestCase):
    def setUp(self):
        self.now = [1000.0]
        self.store = bridge_server.BridgeStore(ttl=900, clock=lambda: self.now[0])

    def test_register_resolve_secret_conflict_and_ttl(self):
        res = self.store.register("ab12", [
            "http://192.168.1.5:8795/",
            {"host": "2408:8207::1", "port": 8795},
        ], "secret-1", ttl=60)
        self.assertTrue(res["ok"])
        self.assertEqual(res["code"], "AB12")
        self.assertEqual(res["expires_in"], 60)
        resolved = self.store.resolve(" ab12 ")
        self.assertEqual(len(resolved["candidates"]), 2)
        self.assertIn("http://192.168.1.5:8795/", resolved["candidates"])
        self.assertIn("http://[2408:8207::1]:8795/", resolved["candidates"])
        self.assertNotIn("secret", json.dumps(resolved))
        # 同码不同 secret 拒绝
        with self.assertRaises(bridge_server.BridgeError) as ctx:
            self.store.register("AB12", ["http://192.168.1.6:8795/"], "wrong-secret")
        self.assertEqual(ctx.exception.status, 409)
        # 同码同 secret 更新候选与 TTL
        updated = self.store.register("AB12", ["http://192.168.1.7:8795/"],
                                      "secret-1", ttl=120)
        self.assertTrue(updated["updated"])
        self.assertEqual(updated["expires_in"], 120)
        self.assertEqual(self.store.resolve("AB12")["candidates"],
                         ["http://192.168.1.7:8795/"])
        # 查无此码 404
        with self.assertRaises(bridge_server.BridgeError) as ctx:
            self.store.resolve("NOPE")
        self.assertEqual(ctx.exception.status, 404)
        # TTL 过期自动清理
        self.now[0] += 121.0
        with self.assertRaises(bridge_server.BridgeError) as ctx:
            self.store.resolve("AB12")
        self.assertEqual(ctx.exception.status, 404)
        self.assertEqual(self.store.health()["active_rooms"], 0)

    def test_explicit_url_string_candidates_preserved(self):
        res = self.store.register(
            "URL001", ["http://192.168.1.5:8795", "http://192.168.1.6:8795/"], "sec")
        self.assertTrue(res["ok"])
        self.assertEqual(self.store.resolve("URL001")["candidates"],
                         ["http://192.168.1.5:8795", "http://192.168.1.6:8795/"])

    def test_long_high_entropy_pair_code_and_hyphen_normalization(self):
        # Item 112：20 位长配对码 + 分块连字符输入规范化；超过 32 位或非法字符仍拒绝
        long_code = "K7M2PQRSTVWXYZ234567"
        chunked = "K7M2P-QRSTV-WXYZ2-34567"
        res = self.store.register(chunked, ["http://192.168.1.5:8795/"], "secret-long")
        self.assertTrue(res["ok"])
        self.assertEqual(res["code"], long_code)
        self.assertEqual(self.store.resolve(long_code.lower())["code"], long_code)
        self.assertEqual(self.store.resolve(chunked)["candidates"],
                         ["http://192.168.1.5:8795/"])
        self.assertEqual(bridge_server.validate_code(chunked), long_code)
        self.assertEqual(bridge_server.normalize_code(" abcde-fghij klmno "), "ABCDEFGHIJKLMNO")
        with self.assertRaises(bridge_server.BridgeError):
            bridge_server.validate_code("A" * 33)
        with self.assertRaises(bridge_server.BridgeError):
            bridge_server.validate_code("ABC-DEF!")

    def test_register_validation(self):
        with self.assertRaises(bridge_server.BridgeError):
            self.store.register("bad!", ["http://192.168.1.5:8795/"], "secret")
        with self.assertRaises(bridge_server.BridgeError):
            self.store.register("GOOD1", [], "secret")
        with self.assertRaises(bridge_server.BridgeError):
            self.store.register("GOOD1", ["ftp://192.168.1.5/"], "secret")
        with self.assertRaises(bridge_server.BridgeError):
            self.store.register("GOOD1", ["http://192.168.1.5:8795/"], "")
        with self.assertRaises(bridge_server.BridgeError):
            self.store.register("GOOD1", ["http://192.168.1.5:8795/"], "secret", ttl=0)
        with self.assertRaises(bridge_server.BridgeError):
            self.store.register("GOOD1", ["http://192.168.1.5:8795/"] * 1
                                + ["http://192.168.1.%d:8795/" % i for i in range(2, 25)],
                                "secret")

    def test_signal_exchange_size_limit_and_no_media(self):
        self.store.register("ROOM1", ["http://192.168.1.5:8795/"], "sec")
        posted = self.store.post_signal("ROOM1", "pc", "phone",
                                        {"type": "offer", "sdp": "v=0\r\nm=video 9 UDP/TLS/RTP/SAVPF 96"})
        self.assertTrue(posted["ok"])
        self.assertEqual(posted["id"], 1)
        got = self.store.get_signals("ROOM1", peer="phone")
        self.assertEqual(len(got["messages"]), 1)
        self.assertEqual(got["messages"][0]["payload"]["type"], "offer")
        self.assertEqual(self.store.get_signals("ROOM1", peer="pc")["messages"], [])
        self.assertEqual(self.store.get_signals("ROOM1", peer="phone", after=1)["messages"], [])
        # 严格 32 KB 上限
        with self.assertRaises(bridge_server.BridgeError) as ctx:
            self.store.post_signal("ROOM1", "pc", "phone", {"type": "candidate"},
                                   raw_size=bridge_server.MAX_SIGNAL_BYTES + 1)
        self.assertEqual(ctx.exception.status, 413)
        with self.assertRaises(bridge_server.BridgeError) as ctx:
            self.store.post_signal("ROOM1", "pc", "phone",
                                   {"type": "candidate", "candidate": "a" * 33000})
        self.assertEqual(ctx.exception.status, 413)
        # 拒绝媒体数据
        with self.assertRaises(bridge_server.BridgeError) as ctx:
            self.store.post_signal("ROOM1", "pc", "phone",
                                   {"type": "candidate", "blob": "data:image/jpeg;base64,AAAA"})
        self.assertEqual(ctx.exception.status, 400)
        with self.assertRaises(bridge_server.BridgeError) as ctx:
            self.store.post_signal("ROOM1", "pc", "phone",
                                   {"type": "image", "data": "abc"})
        self.assertEqual(ctx.exception.status, 400)
        # 未知房间 404
        with self.assertRaises(bridge_server.BridgeError) as ctx:
            self.store.post_signal("NOPE", "pc", "phone", {"type": "offer"})
        self.assertEqual(ctx.exception.status, 404)


# --------------------------------------------------------------------------- Bridge HTTP 集成
class BridgeServerIntegrationTests(unittest.TestCase, HttpMixin):
    def setUp(self):
        self.now = [1000.0]
        self.store = bridge_server.BridgeStore(ttl=900, clock=lambda: self.now[0])
        self.httpd = bridge_server.make_bridge_server("127.0.0.1", 0, store=self.store)
        self.port = int(self.httpd.server_address[1])
        self.thread = threading.Thread(
            target=self.httpd.serve_forever, kwargs={"poll_interval": 0.05}, daemon=True)
        self.thread.start()

    def tearDown(self):
        try:
            self.httpd.shutdown()
            self.httpd.server_close()
        finally:
            self.thread.join(timeout=3)

    def _register(self, code="ABC123", secret="s3cr3t", ttl=900):
        status, hs, raw = self.request("POST", "/bridge/register", {
            "code": code,
            "candidates": ["http://192.168.1.9:8795/", "http://[2408:8207::2]:8795/"],
            "secret": secret,
            "ttl": ttl,
        })
        return status, hs, json.loads(raw.decode("utf-8"))

    def test_register_resolve_health_and_ttl(self):
        status, _hs, health = self.get_json("/bridge/health")
        self.assertEqual(status, 200)
        self.assertEqual(health["service"], "photo-sorter-bridge")
        self.assertEqual(health["active_rooms"], 0)
        self.assertEqual(health["max_signal_bytes"], 32768)

        status, _hs, data = self._register()
        self.assertEqual(status, 200, data)
        self.assertTrue(data["ok"])
        self.assertEqual(data["code"], "ABC123")
        # 健康检查不泄露房间码与地址
        status, _hs, raw = self.request("GET", "/bridge/health")
        self.assertEqual(status, 200)
        text = raw.decode("utf-8")
        self.assertNotIn("ABC123", text)
        self.assertNotIn("192.168.1.9", text)
        self.assertNotIn("s3cr3t", text)
        self.assertEqual(json.loads(text)["active_rooms"], 1)

        status, hs, resolved = self.get_json("/bridge/resolve", code="abc123")
        self.assertEqual(status, 200)
        self.assertEqual(resolved["candidates"],
                         ["http://192.168.1.9:8795/", "http://[2408:8207::2]:8795/"])
        self.assertEqual(hs.get("access-control-allow-origin"), "*")
        # 查无此码统一 404 且响应相同（防遍历）
        s1, _h1, r1 = self.request("GET", "/bridge/resolve?code=ZZZZ")
        s2, _h2, r2 = self.request("GET", "/bridge/resolve?code=YYYY")
        self.assertEqual(s1, 404)
        self.assertEqual(s2, 404)
        self.assertEqual(r1, r2)
        # 同码错误 secret 409
        status, _hs, bad = self._register(secret="other")
        self.assertEqual(status, 409)
        self.assertFalse(bad["ok"])
        # TTL 过期自动清理
        self.now[0] += 901.0
        status, _hs, data = self.get_json("/bridge/resolve", code="ABC123")
        self.assertEqual(status, 404)
        self.assertNotIn("192.168.1.9", json.dumps(data))
        status, _hs, health = self.get_json("/bridge/health")
        self.assertEqual(health["active_rooms"], 0)

    def test_signal_http_size_limit_and_no_media_relay(self):
        self.assertEqual(bridge_server.MAX_SIGNAL_BYTES, 32 * 1024)
        status, _hs, data = self._register(code="SIG001", secret="sec")
        self.assertEqual(status, 200)
        # 恰好 32768 字节可通过
        wrapper = {
            "code": "SIG001", "from": "pc", "to": "phone",
            "payload": {"type": "candidate", "candidate": "x"},
        }
        base = json.dumps(wrapper, separators=(",", ":"), ensure_ascii=False)
        pad = bridge_server.MAX_SIGNAL_BYTES - len(base.encode("utf-8"))
        wrapper["payload"]["candidate"] = "x" + ("a" * pad)
        exact = json.dumps(wrapper, separators=(",", ":"), ensure_ascii=False).encode("utf-8")
        self.assertEqual(len(exact), bridge_server.MAX_SIGNAL_BYTES)
        status, _hs, raw = self.request(
            "POST", "/bridge/signal", exact,
            headers={"Content-Type": "application/json"})
        self.assertEqual(status, 200, raw.decode("utf-8", "replace")[:200])
        self.assertTrue(json.loads(raw.decode("utf-8"))["ok"])
        # 多 1 字节立刻 413
        wrapper["payload"]["candidate"] += "a"
        over = json.dumps(wrapper, separators=(",", ":"), ensure_ascii=False).encode("utf-8")
        self.assertEqual(len(over), bridge_server.MAX_SIGNAL_BYTES + 1)
        status, _hs, raw = self.request(
            "POST", "/bridge/signal", over,
            headers={"Content-Type": "application/json"})
        self.assertEqual(status, 413)
        # 信令交换
        status, _hs, raw = self.request("POST", "/bridge/signal", {
            "code": "SIG001", "from": "pc", "to": "phone",
            "payload": {"type": "offer", "sdp": "v=0"},
        })
        self.assertEqual(status, 200)
        status, _hs, got = self.get_json("/bridge/signal", code="SIG001", peer="phone")
        self.assertEqual(status, 200)
        self.assertGreaterEqual(len(got["messages"]), 2)
        status, _hs, none = self.get_json("/bridge/signal", code="SIG001", peer="pc")
        self.assertEqual(status, 200)
        self.assertEqual(none["messages"], [])
        # 媒体数据被拒绝
        status, _hs, raw = self.request("POST", "/bridge/signal", {
            "code": "SIG001", "from": "pc", "to": "phone",
            "payload": {"type": "candidate", "blob": "data:video/mp4;base64,AAAA"},
        })
        self.assertEqual(status, 400)
        # 没有媒体上传/中继接口
        for path in ("/bridge/upload", "/bridge/media", "/bridge/file"):
            status, _hs, _raw = self.request("GET", path)
            self.assertEqual(status, 404, path)
            status, _hs, _raw = self.request("POST", path, {"code": "SIG001"})
            self.assertEqual(status, 404, path)

    def test_bridge_serves_connect_page_assets_and_cors(self):
        status, _hs, raw = self.request("GET", "/connect")
        self.assertEqual(status, 200)
        html = raw.decode("utf-8")
        self.assertIn("手机连接照片筛选器", html)
        self.assertIn("window.PS_BRIDGE_DEFAULT", html)
        self.assertIn('"http://127.0.0.1:%d"' % self.port, html)
        self.assertIn('id="connect-code"', html)
        status, _hs, raw = self.request("GET", "/mobile.js")
        self.assertEqual(status, 200)
        self.assertIn("PSConnect", raw.decode("utf-8"))
        status, _hs, raw = self.request("GET", "/mobile.css")
        self.assertEqual(status, 200)
        self.assertIn("connect-page", raw.decode("utf-8"))
        status, hs, _raw = self.request("OPTIONS", "/bridge/resolve")
        self.assertEqual(status, 204)
        self.assertEqual(hs.get("access-control-allow-origin"), "*")
        self.assertIn("POST", hs.get("access-control-allow-methods", ""))
        # Content-Type 非 JSON 拒绝
        status, _hs, _raw = self.request(
            "POST", "/bridge/register", b'{"code":"A"}',
            headers={"Content-Type": "text/plain"})
        self.assertEqual(status, 415)

    def test_resolve_miss_throttle(self):
        last = None
        for i in range(bridge_server.RESOLVE_MISS_LIMIT + 1):
            status, _hs, _raw = self.request("GET", "/bridge/resolve?code=M%05d" % i)
            last = status
        self.assertEqual(last, 429)
        status, _hs, _raw = self.request("GET", "/bridge/resolve?code=VALID1")
        self.assertEqual(status, 429)       # 限流期间合法查询也拒绝，防暴力遍历


# --------------------------------------------------------------------------- 桌面入口接线
class WiringTests(unittest.TestCase):
    def test_supervisor_passes_lan_flag_and_env(self):
        import runtime as rt
        tmp = Path(tempfile.mkdtemp(prefix="photo-mobile-wire-"))
        try:
            sup = rt.Supervisor(ROOT / "server.py", ROOT, tmp / "logs", tmp,
                                port=0, lan=True)
            svc = sup._make_service(23456)
            args = svc.args_for()
            self.assertIn("--lan", args)
            self.assertEqual(svc.env.get("PHOTO_SORTER_LAN"), "1")
            sup_off = rt.Supervisor(ROOT / "server.py", ROOT, tmp / "logs", tmp,
                                    port=0)
            self.assertNotIn("--lan", sup_off._make_service(23456).args_for())
            self.assertNotIn("PHOTO_SORTER_LAN", sup_off._make_service(23456).env)
        finally:
            shutil.rmtree(tmp, ignore_errors=True)

    def test_client_app_has_lan_argument(self):
        import inspect
        import client_app
        source = inspect.getsource(client_app.main)
        self.assertIn("--lan", source)
        self.assertIn("lan_access.env_lan_enabled", inspect.getsource(client_app))


class GlobalIpv6DetectionTests(unittest.TestCase):
    """Item 116：公网/全局单播 IPv6 检测（排除 ::1 / fe80:: / ULA）与接口字段。"""

    def test_detect_global_ipv6_excludes_loopback_link_local_ula(self):
        adapters = lan_access.parse_ipconfig_adapters(IPCONFIG_SAMPLE)
        infos = _fake_getaddrinfo([
            "::1", "fe80::1", "fe80::1%19", "fd00::1234",
            "2001:4860:4ce2:68e1::1002", "192.168.1.10"])
        with mock.patch.object(lan_access.socket, "getaddrinfo", return_value=infos), \
                mock.patch.object(lan_access, "_try_socket_ip", return_value=None):
            addrs = lan_access.detect_global_ipv6_addresses(adapters=adapters)
            self.assertEqual(addrs, ["2001:4860:4ce2:68e1::1002"])
            self.assertTrue(lan_access.has_global_ipv6(adapters=adapters))
        self.assertEqual(lan_access.classify_ip("::1"), "loopback")
        for bad in ("fe80::1", "fe80::1%19", "fd00::1"):
            self.assertIsNone(lan_access.classify_ip(bad))
        infos4 = _fake_getaddrinfo(["192.168.1.10", "::1", "fe80::1"])
        with mock.patch.object(lan_access.socket, "getaddrinfo", return_value=infos4), \
                mock.patch.object(lan_access, "_try_socket_ip", return_value=None):
            self.assertEqual(lan_access.detect_global_ipv6_addresses(adapters=adapters), [])
            self.assertFalse(lan_access.has_global_ipv6(adapters=adapters))

    def test_lan_info_has_global_ipv6_flag_deterministic_with_candidates(self):
        lan4 = lan_access.LanAccess(enabled=True, pin="123456",
                                    candidate_ips=["192.168.1.50"])
        self.assertFalse(lan4.info_payload()["has_global_ipv6"])
        lan6 = lan_access.LanAccess(
            enabled=True, pin="123456",
            candidate_ips=["192.168.1.50", "2408:8207:abcd::20"])
        self.assertTrue(lan6.info_payload()["has_global_ipv6"])
        lan_bad = lan_access.LanAccess(
            enabled=True, pin="123456", candidate_ips=["::1", "fe80::1", "fd00::1"])
        self.assertFalse(lan_bad.info_payload()["has_global_ipv6"])


class PinChangeEndpointTests(unittest.TestCase, HttpMixin):
    """Item 116：桌面端自定义修改 6 位 PIN（仅本机回环同源、落盘、立即四通道生效）。"""

    def setUp(self):
        self.tmp = Path(tempfile.mkdtemp(prefix="photo-pin-change-"))
        self.state, self.home, self.lib = make_state(self.tmp)
        self.identity = lan_access.MobileIdentity(self.home)
        self.identity.load_or_create()
        self.identity.set_pin("246810")
        self.state.mobile_identity = self.identity
        self.lan = lan_access.LanAccess(
            enabled=True, pin="246810", secret="q" * 32,
            loopback_trusted=True,
            candidate_ips=["192.168.1.50"], hostname="pin-pc")
        self.httpd = server.make_server(self.state, port=0, lan=self.lan)
        self.port = int(self.httpd.server_address[1])
        self.thread = threading.Thread(
            target=self.httpd.serve_forever, kwargs={"poll_interval": 0.05}, daemon=True)
        self.thread.start()

    def tearDown(self):
        try:
            self.httpd.shutdown()
            self.httpd.server_close()
        finally:
            self.thread.join(timeout=3)
            shutil.rmtree(self.tmp, ignore_errors=True)

    def _post_pin(self, body, headers=None):
        h = {"X-PhotoSorter": "1"}
        h.update(headers or {})
        status, _hs, raw = self.request("POST", "/api/lan/pin", body, headers=h)
        try:
            data = json.loads(raw.decode("utf-8") or "{}")
        except Exception:                                       # noqa: BLE001
            data = {}
        return status, data

    def test_set_pin_validation_persistence_access_and_immediate_effect(self):
        status, hs, raw = self.request("POST", "/api/lan/auth", {"pin": "246810"})
        self.assertEqual(status, 200, raw)
        old_token = json.loads(raw.decode("utf-8"))["token"]
        self.assertTrue(self.lan.verify_token(old_token))

        # 非 6 位数字一律 400 且不改配置
        for bad in ("12345", "1234567", "abcdef", "", None):
            status, data = self._post_pin({"pin": bad})
            self.assertEqual(status, 400, (bad, data))
            self.assertFalse(data.get("ok"))
        self.assertEqual(self.identity.pin, "246810")
        self.assertEqual(self.lan.pin, "246810")

        # 自定义 6 位 PIN：保存落盘 + 立即生效（旧 PIN/旧 Token 失效）
        status, data = self._post_pin({"pin": "654321"})
        self.assertEqual(status, 200, data)
        self.assertEqual(data["pin"], "654321")
        self.assertEqual(self.identity.pin, "654321")
        self.assertEqual(self.lan.pin, "654321")
        disk = json.loads((self.home / "mobile_identity.json").read_text(encoding="utf-8"))
        self.assertEqual(disk["pin"], "654321")
        self.assertIsNone(self.lan.verify_token(old_token))
        self.assertEqual(self.request("POST", "/api/lan/auth", {"pin": "246810"})[0], 401)
        status, _hs, raw = self.request("POST", "/api/lan/auth", {"pin": "654321"})
        self.assertEqual(status, 200, raw)
        new_token = json.loads(raw.decode("utf-8"))["token"]
        self.assertTrue(self.lan.verify_token(new_token))

        # 仅本机回环同源：缺 X-PhotoSorter / 跨站 Origin / 非回环客户端都拒绝
        status, hs, raw = self.request("POST", "/api/lan/pin", {"pin": "111111"})
        self.assertEqual(status, 403, raw)
        status, data = self._post_pin({"pin": "111111"}, headers={"Origin": "http://evil.example"})
        self.assertEqual(status, 403, data)
        with mock.patch.object(lan_access, "is_loopback_ip", return_value=False):
            status, data = self._post_pin(
                {"pin": "111111"},
                headers={"Authorization": "Bearer " + new_token,
                         "Origin": "http://127.0.0.1:%d" % self.port})
        self.assertEqual(status, 403, data)
        self.assertEqual(self.identity.pin, "654321")

        # random=true：生成并保存不同的 6 位 PIN
        status, data = self._post_pin({"random": True})
        self.assertEqual(status, 200, data)
        self.assertRegex(data["pin"], r"^\d{6}$")
        self.assertNotEqual(data["pin"], "654321")
        self.assertEqual(self.identity.pin, data["pin"])
        self.assertEqual(self.lan.pin, data["pin"])

    def test_info_and_p2p_status_expose_has_global_ipv6(self):
        status, _hs, info = self.get_json("/api/lan/info")
        self.assertEqual(status, 200)
        self.assertIn("has_global_ipv6", info)
        self.assertFalse(info["has_global_ipv6"])
        self.lan.candidate_ips = ["192.168.1.50", "2408:8207:abcd::20"]
        self.lan.refresh_addresses()
        status, _hs, info = self.get_json("/api/lan/info")
        self.assertEqual(status, 200)
        self.assertTrue(info["has_global_ipv6"])
        self.assertTrue(any(a.get("kind") == "global_ipv6" for a in info["addresses"]))
        status, _hs, p2p = self.get_json("/api/p2p/status")
        self.assertEqual(status, 200)
        self.assertIn("has_global_ipv6", p2p)
        self.assertIsInstance(p2p["has_global_ipv6"], bool)

    def test_set_pin_propagates_to_p2p_sessions_and_udp_tunnel(self):
        import p2p_host
        import udp_tunnel
        sessions = p2p_host.P2PSessionManager(lan=self.lan, pin=self.lan.pin)
        first = sessions.authenticate("phone-1", "246810")
        self.assertTrue(first.get("ok"), first)
        self.assertTrue(sessions.is_authed("phone-1"))
        tunnel = object.__new__(udp_tunnel.UdpTunnelHost)
        tunnel.lan = self.lan
        tunnel.pin = self.lan.pin
        host = object.__new__(p2p_host.P2PHost)
        host.sessions = sessions
        host.udp_tunnel = tunnel
        host._lock = threading.RLock()
        host.log = lambda _m: None
        self.httpd.p2p_host = host

        status, data = self._post_pin({"pin": "888888"})
        self.assertEqual(status, 200, data)
        self.assertEqual(data["pin"], "888888")
        self.assertEqual(sessions.pin, "888888")
        self.assertEqual(self.lan.pin, "888888")
        self.assertEqual(tunnel.pin, "888888")
        self.assertEqual(tunnel.lan.pin, "888888")
        self.assertFalse(sessions.is_authed("phone-1"), "改 PIN 后旧 P2P 会话应失效")
        self.assertEqual(sessions.authenticate("phone-1", "246810")["status"], 401)
        ok = sessions.authenticate("phone-1", "888888")
        self.assertTrue(ok.get("ok"), ok)
        self.assertTrue(sessions.is_authed("phone-1"))
        with self.assertRaises(ValueError):
            tunnel.set_pin("123")


if __name__ == "__main__":
    unittest.main()
