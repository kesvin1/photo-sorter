# -*- coding: utf-8 -*-
r"""Android 原生加密 UDP 隧道的 Java 端自测（Item 90 Part 2）。


1. TunnelCrypto 固定跨端互通向量（docs/udp_tunnel_protocol.md §6）用 C:\\Android\\jdk-17 编译运行，
   证明 Java 端 Z/prk_punch/prk_traffic/k_*/prefix_* 与 Python 逐字节一致；
2. NativeUdpTunnel + LocalTunnelProxy 在桌面 JDK 17 上与真实 Python bridge_server.py + udp_tunnel.py
   做 UDP 回环端到端互通：信令（含 ack 清理信箱）→ PUNCH/PUNCH_ACK → AUTH → 本地回环 HTTP 代理
   转发 /api/state、/api/thumbs、/api/thumb、/api/file 206 Range、/api/trash、只读拒绝、CORS 预检；
3. PIN 错误 401（remaining 递减）→ 正确 PIN 成功 → 5 次失败锁定 429（retry_after）以及配对码 404。
"""
from __future__ import annotations

import hashlib
import json
import os
import shutil
import subprocess
import tempfile
import threading
import time
import unittest
import urllib.parse
import urllib.request
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path

import bridge_server
import lan_access
import p2p_host
import udp_tunnel

ROOT = Path(__file__).resolve().parents[1]
JAVA_SOURCES = [
    "android/app/src/main/java/com/photosorter/mobile/TunnelCrypto.java",
    "android/app/src/main/java/com/photosorter/mobile/MiniJson.java",
    "android/app/src/main/java/com/photosorter/mobile/BeaconBridge.java",
    "android/app/src/main/java/com/photosorter/mobile/QrDecoder.java",
    "android/app/src/main/java/com/photosorter/mobile/NativeUdpTunnel.java",
    "android/app/src/main/java/com/photosorter/mobile/LocalTunnelProxy.java",
    "android/tools/TunnelCryptoSelfTest.java",
    "android/tools/TunnelIntegrationSelfTest.java",
    "android/tools/QrDecoderSelfTest.java",
]

THUMBS_BYTES = b"".join(hashlib.sha1(i.to_bytes(4, "big")).digest() for i in range(2048))
BIG_BYTES = bytes((i * 37 + 11) % 256 for i in range(300000))


def _sha256(data: bytes) -> str:
    return hashlib.sha256(data).hexdigest()


def _find_java_tools():
    candidates = []
    env_home = os.environ.get("ANDROID_JAVA_HOME") or os.environ.get("JAVA_HOME")
    if env_home:
        candidates.append(Path(env_home))
    candidates.append(Path(r"C:\Android\jdk-17"))
    for home in candidates:
        javac = home / "bin" / ("javac.exe" if os.name == "nt" else "javac")
        java = home / "bin" / ("java.exe" if os.name == "nt" else "java")
        if javac.is_file() and java.is_file():
            return str(javac), str(java)
    javac = shutil.which("javac")
    java = shutil.which("java")
    if javac and java:
        return javac, java
    return None, None


class _UpstreamHandler(BaseHTTPRequestHandler):
    protocol_version = "HTTP/1.1"

    def log_message(self, *args):
        return

    def _send(self, status, body, ctype="application/octet-stream", headers=None):
        self.send_response(status)
        self.send_header("Content-Type", ctype)
        self.send_header("Content-Length", str(len(body)))
        for k, v in (headers or {}).items():
            self.send_header(k, v)
        self.end_headers()
        if self.command != "HEAD" and body:
            try:
                self.wfile.write(body)
            except (BrokenPipeError, ConnectionResetError, OSError):
                pass

    def do_GET(self):
        parsed = urllib.parse.urlsplit(self.path)
        path = parsed.path
        query = urllib.parse.parse_qs(parsed.query)
        if path == "/api/state":
            self._send(200, json.dumps({"ok": True, "total": 8530}).encode("utf-8"),
                       "application/json")
            return
        if path == "/api/thumbs":
            self._send(200, THUMBS_BYTES, "application/vnd.ps.thumbs")
            return
        if path == "/api/thumb":
            self._send(200, THUMBS_BYTES[:1024], "image/webp",
                       {"X-PhotoSorter-Thumb": "1"})
            return
        if path == "/api/file":
            if (query.get("id") or [""])[0] != "big":
                self._send(404, b"{}", "application/json")
                return
            data = BIG_BYTES
            range_header = self.headers.get("Range")
            if range_header:
                text = range_header.strip()
                if not text.lower().startswith("bytes="):
                    self._send(416, b"", headers={"Content-Range": "bytes */%d" % len(data)})
                    return
                part = text[6:]
                try:
                    start_s, end_s = part.split("-", 1)
                    start = int(start_s)
                    end = int(end_s) if end_s else len(data) - 1
                except ValueError:
                    self._send(416, b"", headers={"Content-Range": "bytes */%d" % len(data)})
                    return
                if start < 0 or start >= len(data) or end < start:
                    self._send(416, b"", headers={"Content-Range": "bytes */%d" % len(data)})
                    return
                end = min(end, len(data) - 1)
                self._send(206, data[start:end + 1], "application/octet-stream",
                           {"Content-Range": "bytes %d-%d/%d" % (start, end, len(data)),
                            "Accept-Ranges": "bytes"})
                return
            self._send(200, data, "application/octet-stream", {"Accept-Ranges": "bytes"})
            return
        self._send(404, b"{}", "application/json")

    def do_HEAD(self):
        # 模拟真实 server.py：HEAD 只给响应头不写 body
        body = json.dumps({"ok": True, "total": 8530}).encode("utf-8")
        self.send_response(200)
        self.send_header("Content-Type", "application/json")
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()

    def do_POST(self):
        path = urllib.parse.urlsplit(self.path).path
        try:
            length = int(self.headers.get("Content-Length") or 0)
        except ValueError:
            length = 0
        body = self.rfile.read(length) if length > 0 else b""
        if path == "/api/trash":
            try:
                data = json.loads(body.decode("utf-8"))
            except Exception:                                   # noqa: BLE001
                self._send(400, b'{"ok":false,"error":"bad_json"}', "application/json")
                return
            out = {"ok": True, "trashed": data.get("ids"),
                   "origin": self.headers.get("Origin"),
                   "x_photo": self.headers.get("X-PhotoSorter")}
            self._send(200, json.dumps(out).encode("utf-8"), "application/json")
            return
        self._send(200, b'{"ok":true}', "application/json")


class _QuietServer(ThreadingHTTPServer):
    daemon_threads = True

    def handle_error(self, request, client_address):
        import sys
        exc = sys.exc_info()[1]
        if isinstance(exc, (ConnectionResetError, ConnectionAbortedError, BrokenPipeError)):
            return
        super().handle_error(request, client_address)


class _Fixture:
    """真实 Python bridge_server + UdpTunnelHost + 假上游 HTTP。"""

    def __init__(self, code="UDP001", pin="123456", register_code=None):
        self.code = code
        self.pin = pin
        self.secret = "s" * 32
        self.upstream = _QuietServer(("127.0.0.1", 0), _UpstreamHandler)
        self.upstream.daemon_threads = True
        self.upstream_port = int(self.upstream.server_address[1])
        self.up_thread = threading.Thread(target=self.upstream.serve_forever,
                                          kwargs={"poll_interval": 0.03}, daemon=True)
        self.up_thread.start()
        self.store = bridge_server.BridgeStore(ttl=120, stun_urls=())
        self.bridge = bridge_server.make_bridge_server("127.0.0.1", 0, store=self.store)
        self.bridge_port = int(self.bridge.server_address[1])
        self.bridge_url = "http://127.0.0.1:%d" % self.bridge_port
        self.bridge_thread = threading.Thread(target=self.bridge.serve_forever,
                                              kwargs={"poll_interval": 0.03}, daemon=True)
        self.bridge_thread.start()
        req = urllib.request.Request(
            self.bridge_url + "/bridge/register",
            data=json.dumps({"code": register_code or code,
                             "candidates": ["http://127.0.0.1:9/"],
                             "secret": self.secret, "ttl": 120}).encode("utf-8"),
            headers={"Content-Type": "application/json"}, method="POST")
        with urllib.request.urlopen(req, timeout=5) as resp:
            data = json.loads(resp.read().decode("utf-8"))
        assert data.get("ok"), data
        self.lan = lan_access.LanAccess(enabled=False, pin=pin, loopback_trusted=False)
        self.host = udp_tunnel.UdpTunnelHost(
            self.upstream_port, pin=pin, lan=self.lan, bridge_url=self.bridge_url,
            code=code, host_secret=self.secret, stun_servers=[],
            local_candidates=[{"host": "127.0.0.1", "kind": "loopback"}],
            signal_poll_interval=0.03, log=lambda _m: None)
        self.host.start()

    def close(self):
        try:
            self.host.stop()
        except Exception:                                       # noqa: BLE001
            pass
        for obj in (self.bridge, self.upstream):
            try:
                obj.shutdown()
                obj.server_close()
            except Exception:                                   # noqa: BLE001
                pass


class AndroidJavaTunnelTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.javac, cls.java = _find_java_tools()
        if not cls.javac or not cls.java:
            raise unittest.SkipTest("找不到 JDK 17（C:\\Android\\jdk-17）无法编译 Java 隧道自测")
        cls.tmp = Path(tempfile.mkdtemp(prefix="ps-android-java-"))
        cls.classes = cls.tmp / "classes"
        cls.classes.mkdir()
        sources = [str(ROOT / rel) for rel in JAVA_SOURCES]
        r = subprocess.run(
            [cls.javac, "-encoding", "UTF-8", "-Xlint:none", "-d", str(cls.classes)] + sources,
            capture_output=True, text=True, encoding="utf-8", errors="replace", timeout=120)
        if r.returncode != 0:
            raise AssertionError("javac 编译失败：\n%s\n%s" % (r.stdout[-2000:], r.stderr[-4000:]))

    @classmethod
    def tearDownClass(cls):
        shutil.rmtree(getattr(cls, "tmp", None), ignore_errors=True)

    def test_qr_decoder_models_and_camera_frame(self):
        """Item 116：纯 Java QrDecoder 能解码版本 1-10/纠错 M 的二维码矩阵与灰度预览帧。"""
        try:
            import qrcode
        except Exception as exc:                                # noqa: BLE001
            self.skipTest("缺少 Python qrcode 生成器：%s" % exc)
        work = Path(tempfile.mkdtemp(prefix="ps-qr-", dir=str(self.tmp)))
        payloads = [
            "http://192.168.1.10:8795/connect?bridge=https%3A%2F%2Fntfy.sh%2Fphotosorter-v1"
            "&code=K7M2PQRSTVWXYZ234567#pin=246810",
            "https://ntfy.sh/photosorter-v1/short",
            "HELLO WORLD 1234567890",
            "中文配对测试：照片筛选器",
        ]
        for idx, text in enumerate(payloads):
            qr = qrcode.QRCode(error_correction=qrcode.constants.ERROR_CORRECT_M,
                               box_size=1, border=0)
            qr.add_data(text.encode("utf-8"))
            qr.make(fit=True)
            matrix = qr.get_matrix()
            dim = len(matrix)
            matrix_file = work / ("m%d.txt" % idx)
            lines = [str(dim)] + ["".join("1" if cell else "0" for cell in row)
                                  for row in matrix]
            matrix_file.write_text("\n".join(lines) + "\n", encoding="utf-8")
            expected_file = work / ("e%d.txt" % idx)
            expected_file.write_text(text, encoding="utf-8")
            r = self._run_java("com.photosorter.mobile.QrDecoderSelfTest",
                               ["matrix", str(matrix_file), str(expected_file)], timeout=30)
            self.assertEqual(r.returncode, 0, "matrix %d failed: %s %s" % (idx, r.stdout, r.stderr))
            # 灰度预览帧（模块 8px + 静区 + 轻微噪声）
            scale, border = 8, 4
            size = (dim + 2 * border) * scale
            header = b"P5\n%d %d\n255\n" % (size, size)
            pixels = bytearray()
            for y in range(size):
                my = y // scale - border
                for x in range(size):
                    mx = x // scale - border
                    dark = 0 <= my < dim and 0 <= mx < dim and matrix[my][mx]
                    pixels.append((20 + (x * 13 + y * 7) % 9) if dark
                                  else (232 - (x * 5 + y * 11) % 9))
            pgm_file = work / ("g%d.pgm" % idx)
            pgm_file.write_bytes(header + bytes(pixels))
            r2 = self._run_java("com.photosorter.mobile.QrDecoderSelfTest",
                                ["pgm", str(pgm_file), str(expected_file)], timeout=45)
            self.assertEqual(r2.returncode, 0, "pgm %d failed: %s %s" % (idx, r2.stdout, r2.stderr))

    def _run_java(self, main, args, timeout=45):
        r = subprocess.run(
            [self.java, "-cp", str(self.classes), main] + list(args),
            capture_output=True, text=True, encoding="utf-8", errors="replace",
            timeout=timeout)
        return r

    def _run_harness(self, fixture, mode, pin, client_id, extra=None):
        args = [mode, fixture.bridge_url, fixture.code, pin, client_id]
        if extra:
            args.append(extra)
        r = self._run_java("com.photosorter.mobile.TunnelIntegrationSelfTest", args)
        result = None
        for line in (r.stdout or "").splitlines():
            if line.startswith("RESULT "):
                result = json.loads(line[len("RESULT "):])
        self.assertIsNotNone(
            result, "harness 未输出 RESULT：rc=%s\nstdout=%s\nstderr=%s"
            % (r.returncode, r.stdout[-4000:], r.stderr[-4000:]))
        return result

    def test_fixed_cross_platform_vector_matches_python(self):
        r = self._run_java("com.photosorter.mobile.TunnelCryptoSelfTest", [])
        self.assertEqual(r.returncode, 0, r.stdout + "\n" + r.stderr)
        out = r.stdout
        self.assertIn("TunnelCrypto self-test OK", out)
        for expected in (
            "PASS Z(A,B) = fb0bac40f0ae1f4780a42453b277b89b00aac5f46175426267c10262f790524e",
            "PASS prk_punch = 584c70a43448188ef6fc6b92be54996210754afda703a2e261921ff0e07bb77c",
            "PASS prk_traffic = c75fcfe885be7f02d5dfea8bcbbb0fb5a81dcf157f737fdc68ee8130475a0f16",
            "PASS k_punch_c2s = 028a90a8bb3d5af9a1af7fe06f3a3441dd5e5fa53ccf62b32add65b5f5919b02",
            "PASS k_punch_s2c = 5122031a7384482fba262ad50be298a18c445cf208e6a42923bbe872cbdff0ab",
            "PASS k_c2s = 9715f6fc7a4ce751b8817b524d5ba942005fe098db8a3b8108775cb85bdfafec",
            "PASS k_s2c = 319dc61f01e4146c8a5c2f49850b02b5c6fed95477759c47f4bb4033fc4a3c8e",
            "PASS prefix_punch_c2s = a5ea12e0",
            "PASS prefix_punch_s2c = e7f9a434",
            "PASS prefix_c2s = debe9306",
            "PASS prefix_s2c = 9c19b850",
            "PASS RFC5869-TC1 = 3cb25f25faacd57a90434f64d0362f2a2d2d0a90cf1a5a4c5db02d56ecc4c5bf34007208d5b887185865",
        ):
            self.assertIn(expected, out)

    def test_native_tunnel_and_local_proxy_end_to_end(self):
        fx = _Fixture()
        try:
            res = self._run_harness(fx, "full", fx.pin, "java-e2e")
            status = res.get("status") or {}
            self.assertTrue(res.get("started"), res)
            self.assertEqual(status.get("state"), "connected",
                             "原生 UDP 隧道未连接：%s" % json.dumps(status, ensure_ascii=False))
            self.assertTrue(status.get("connected"))
            self.assertTrue(status.get("authOk"))
            self.assertGreater(int(res.get("proxyPort") or 0), 0)
            self.assertTrue(str(status.get("peer") or "").startswith("127.0.0.1:"), status)
            self.assertEqual(int(res.get("tokenLength") or 0), 32)
            self.assertTrue(status.get("proxyToken"), status)

            st = res["state"]
            self.assertEqual(st["status"], 200)
            self.assertIn("8530", st.get("text", ""))
            self.assertEqual(res["state_cors"]["headers"].get("access-control-allow-origin"),
                             "https://appassets.androidplatform.net")
            # 合法 Origin（appassets）单独即可访问；无 Origin 无 token 必须 403；仅 token 可访问
            self.assertEqual(res["state_origin_only"]["status"], 200)
            self.assertEqual(res["no_auth"]["status"], 403)
            self.assertIn("forbidden_origin", res["no_auth"].get("text", ""))
            self.assertEqual(res["token_only"]["status"], 200)
            self.assertIn("8530", res["token_only"].get("text", ""))
            # 403 回显 Origin 前已过滤控制字符（无头注入）
            self.assertTrue(res["origin_control"].get("status403"), res["origin_control"])
            self.assertFalse(res["origin_control"].get("hasControl"), res["origin_control"])

            thumbs = res["thumbs"]
            self.assertEqual(thumbs["status"], 200)
            self.assertEqual(thumbs["len"], len(THUMBS_BYTES))
            self.assertEqual(thumbs["sha256"], _sha256(THUMBS_BYTES))

            thumb = res["thumb"]
            self.assertEqual(thumb["status"], 200)
            self.assertEqual(thumb["len"], 1024)
            self.assertEqual(thumb["sha256"], _sha256(THUMBS_BYTES[:1024]))
            self.assertEqual(thumb["headers"].get("x-photosorter-thumb"), "1")
            self.assertEqual(thumb["headers"].get("content-type"), "image/webp")

            fr = res["file_range"]
            self.assertEqual(fr["status"], 206)
            self.assertEqual(fr["len"], 1024)
            self.assertEqual(fr["sha256"], _sha256(BIG_BYTES[100:1124]))
            self.assertEqual(fr["headers"].get("content-range"),
                             "bytes 100-1123/%d" % len(BIG_BYTES))
            self.assertEqual(fr["headers"].get("accept-ranges"), "bytes")

            ff = res["file_full"]
            self.assertEqual(ff["status"], 200)
            self.assertEqual(ff["len"], len(BIG_BYTES))
            self.assertEqual(ff["sha256"], _sha256(BIG_BYTES))

            self.assertEqual(res["head"]["status"], 200)
            self.assertEqual(res["head"]["len"], 0)

            trash = res["trash"]
            self.assertEqual(trash["status"], 200)
            trash_body = json.loads(trash["text"])
            self.assertTrue(trash_body.get("ok"))
            self.assertEqual(trash_body.get("trashed"), ["a"])
            self.assertEqual(trash_body.get("origin"), "http://127.0.0.1:%d" % fx.upstream_port)
            self.assertEqual(trash_body.get("x_photo"), "1")

            denied = res["readonly_denied"]
            self.assertEqual(denied["status"], 403)
            self.assertIn("readonly_mode", denied.get("text", ""))

            pre = res["preflight"]
            self.assertEqual(pre["status"], 204)
            self.assertEqual(pre["headers"].get("access-control-allow-origin"),
                             "https://appassets.androidplatform.net")
            self.assertEqual(pre["headers"].get("access-control-allow-private-network"), "true")
            self.assertIn("GET", pre["headers"].get("access-control-allow-methods", ""))
            self.assertIn("x-ps-proxy-token",
                          pre["headers"].get("access-control-allow-headers", "").lower())

            self.assertEqual(res["bad_origin"]["status"], 403)
            self.assertIn("forbidden_origin", res["bad_origin"].get("text", ""))

            fr2 = res["file_range2"]
            self.assertEqual(fr2["status"], 206)
            self.assertEqual(fr2["len"], 4096)
            self.assertEqual(fr2["sha256"], _sha256(BIG_BYTES[200000:204096]))
            self.assertEqual(fr2["headers"].get("content-range"),
                             "bytes 200000-204095/%d" % len(BIG_BYTES))

            host_status = fx.host.status_payload()
            stats = host_status.get("stats") or {}
            self.assertGreaterEqual(int(stats.get("auth_ok") or 0), 1)
            self.assertGreaterEqual(int(stats.get("requests") or 0), 9)
            self.assertGreaterEqual(int(stats.get("policy_denied") or 0), 1)
            self.assertGreaterEqual(int(stats.get("sessions_opened") or 0), 1)
        finally:
            fx.close()

    def test_long_formatted_pair_code_connects(self):
        """Item 112：Android 原生隧道接受 20 位长配对码（含分块连字符）并规范化后连上。"""
        chunked = "K7M2P-QRSTV-WXYZ2-34567"
        fx = _Fixture(code=chunked, register_code=chunked)
        try:
            res = self._run_harness(fx, "status", fx.pin, "java-longcode")
            self.assertTrue(res.get("started"), res)
            st = res.get("status") or {}
            self.assertEqual(st.get("state"), "connected",
                             json.dumps(st, ensure_ascii=False))
            self.assertTrue(st.get("authOk"))
        finally:
            fx.close()

    def test_runtime_idle_detection_after_host_stops(self):
        """P2-1：宿主 UDP 断开后 NativeUdpTunnel 靠 3*KEEPALIVE 无回包检测失活并置 failed/断开会话。"""
        import queue
        fx = _Fixture()
        proc = None
        try:
            proc = subprocess.Popen(
                [self.java, "-cp", str(self.classes),
                 "com.photosorter.mobile.TunnelIntegrationSelfTest",
                 "deadcheck", fx.bridge_url, fx.code, fx.pin, "java-deadcheck"],
                stdout=subprocess.PIPE, stderr=subprocess.DEVNULL, text=True,
                encoding="utf-8", errors="replace")
            lines_q = queue.Queue()

            def _pump():
                try:
                    for line in proc.stdout:
                        lines_q.put(line)
                finally:
                    lines_q.put(None)
            threading.Thread(target=_pump, daemon=True).start()
            deadline = time.time() + 15
            connected = False
            result = None
            logs = []
            while time.time() < deadline:
                try:
                    line = lines_q.get(timeout=max(0.05, deadline - time.time()))
                except queue.Empty:
                    break
                if line is None:
                    break
                logs.append(line)
                if line.startswith("CONNECTED"):
                    connected = True
                    fx.host.stop()          # 模拟宿主/网络断开：停止宿主 UDP 套接字与保活
                    break
                if line.startswith("RESULT "):
                    result = json.loads(line[len("RESULT "):])
                    break
            self.assertTrue(connected, "Java deadcheck 未连上：%s" % "".join(logs))
            deadline2 = time.time() + 16
            while time.time() < deadline2:
                try:
                    line = lines_q.get(timeout=max(0.05, deadline2 - time.time()))
                except queue.Empty:
                    break
                if line is None:
                    break
                logs.append(line)
                if line.startswith("RESULT "):
                    result = json.loads(line[len("RESULT "):])
                    break
            try:
                proc.wait(timeout=5)
            except subprocess.TimeoutExpired:
                proc.kill()
            self.assertIsNotNone(result, "deadcheck 未输出 RESULT：%s" % "".join(logs))
            self.assertTrue(result.get("transitioned"), result)
            final = result.get("final") or {}
            self.assertEqual(final.get("state"), "failed", final)
            self.assertFalse(final.get("connected"))
            self.assertFalse(final.get("authOk"))
            self.assertTrue(any(k in final.get("error", "")
                                for k in ("失活", "超时", "失败")), final)
            self.assertLess(int(result.get("delayMs") or 999999), 12000, result)
        finally:
            if proc is not None:
                if proc.poll() is None:
                    try:
                        proc.kill()
                    except Exception:                           # noqa: BLE001
                        pass
                try:
                    if proc.stdout is not None:
                        proc.stdout.close()
                except Exception:                               # noqa: BLE001
                    pass
            fx.close()

    def test_pin_failure_401_then_success_then_lockout_429_and_404(self):
        fx = _Fixture(pin="123456")
        try:
            # 1) PIN 错误 → 宿主回 AUTH_FAIL 401，remaining 递减
            wrong = self._run_harness(fx, "status", "000000", "java-wrong")
            st = wrong.get("status") or {}
            self.assertEqual(st.get("state"), "auth_failed", json.dumps(st, ensure_ascii=False))
            self.assertEqual(int(st.get("status") or 0), 401)
            self.assertEqual(int(st.get("remaining") or -1), 4)
            self.assertIn("PIN 不正确", st.get("error", ""))

            # 2) 正确 PIN 成功（成功会清空失败计数）
            ok = self._run_harness(fx, "status", fx.pin, "java-ok")
            st_ok = ok.get("status") or {}
            self.assertEqual(st_ok.get("state"), "connected", json.dumps(st_ok, ensure_ascii=False))
            self.assertTrue(st_ok.get("authOk"))

            # 3) 连续失败 5 次锁定 → 即使 PIN 正确也回 AUTH_FAIL 429 + retry_after
            info = None
            for _ in range(5):
                _ok, info = fx.lan.authenticate("", "p2p")
            self.assertEqual((info or {}).get("status"), 429)
            locked = self._run_harness(fx, "status", fx.pin, "java-locked")
            st_lock = locked.get("status") or {}
            self.assertEqual(st_lock.get("state"), "auth_failed",
                             json.dumps(st_lock, ensure_ascii=False))
            self.assertEqual(int(st_lock.get("status") or 0), 429)
            self.assertGreater(int(st_lock.get("retryAfter") or 0), 0)
            self.assertIn("频繁", st_lock.get("error", ""))

            # 4) 配对码不存在 → 信令 404 → codeInvalid
            r = self._run_java("com.photosorter.mobile.TunnelIntegrationSelfTest",
                               ["status", fx.bridge_url, "NOPE99", fx.pin, "java-404"])
            res404 = None
            for line in (r.stdout or "").splitlines():
                if line.startswith("RESULT "):
                    res404 = json.loads(line[len("RESULT "):])
            self.assertIsNotNone(res404, r.stdout + "\n" + r.stderr)
            st404 = res404.get("status") or {}
            self.assertEqual(st404.get("state"), "failed",
                             json.dumps(st404, ensure_ascii=False))
            self.assertTrue(st404.get("codeInvalid"))
            self.assertEqual(int(st404.get("status") or 0), 404)
        finally:
            fx.close()


if __name__ == "__main__":
    unittest.main()
