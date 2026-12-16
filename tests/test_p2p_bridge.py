# -*- coding: utf-8 -*-
r"""Item 83 Part 1 测试：WebRTC P2P 只读浏览宿主端 + bridge_server.py 纯信令升级。


覆盖：
  1. bridge_server：CORS 预检、host_secret 登记/心跳续期与 TTL 过期清理、
     双角色（host/client + client_id）Offer/Answer/ICE 队列隔离与游标、
     32KB 严格上限 / 媒体与 base64 媒体前缀拒绝 / 信令 type 白名单、
     /bridge/health 不泄密、单文件拷贝到临时目录独立运行 + 环境变量；
  2. p2p_host：严格只读白名单（所有 POST/PUT/DELETE/PATCH 与写/删/改路由
     一律 403 readonly_mode）、PIN 失败拒访问 + lan_access 限流、分片协议编解码、
     Range 代理转发；
  3. 真实 msedge --headless 端到端 WebRTC DataChannel 闭环：
     photo-sorter + bridge_server.py + PC webrtc_host + 手机端 p2p_client 两个无头页，
     走通 PIN 错误被拒 → PIN 正确解锁 → 按真实 RTCDataChannel 浏览目录/时间线/分类/
     收藏夹 → 缩略图/图片/视频 Range 分片与取消 → 写/删/改全部被只读拒绝 → 0 JS 错误。
"""
from __future__ import annotations

import base64
import functools
import hashlib
import hmac
import http.client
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
import urllib.error
import urllib.parse
import urllib.request
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from urllib.parse import urlencode

ROOT = Path(__file__).resolve().parents[1]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

import bridge_server  # noqa: E402
import config as config_mod  # noqa: E402
import lan_access      # noqa: E402
import p2p_host        # noqa: E402
import paths           # noqa: E402
import server          # noqa: E402


def free_port() -> int:
    s = socket.socket()
    try:
        s.bind(("127.0.0.1", 0))
        return int(s.getsockname()[1])
    finally:
        s.close()


def wait_until(fn, timeout=15.0, interval=0.1, desc="condition"):
    deadline = time.time() + timeout
    last = None
    while time.time() < deadline:
        try:
            value = fn()
            if value:
                return value
        except Exception as exc:                                # noqa: BLE001
            last = exc
        time.sleep(interval)
    raise AssertionError("等待超时：%s（last=%r）" % (desc, last))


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

    def get_json(self, path, headers=None, **params):
        if params:
            path += "?" + urlencode(params)
        status, hs, raw = self.request("GET", path, headers=headers)
        try:
            data = json.loads(raw.decode("utf-8") or "{}")
        except Exception:                                       # noqa: BLE001
            data = {}
        return status, hs, data


# --------------------------------------------------------------------------- bridge_server 单元与 HTTP
class BridgeUpgradeTests(unittest.TestCase, HttpMixin):
    def setUp(self):
        self.now = [1000.0]
        self.store = bridge_server.BridgeStore(
            ttl=60, clock=lambda: self.now[0],
            stun_urls=("stun:test.local:3478", "stun:test2.local:3478"))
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

    def _register(self, code="ROOM01", secret=None, ttl=60):
        payload = {
            "code": code,
            "candidates": ["http://192.168.1.9:8795/"],
            "ttl": ttl,
        }
        if secret is not None:
            payload["secret"] = secret
        status, _hs, raw = self.request("POST", "/bridge/register", payload)
        return status, json.loads(raw.decode("utf-8"))

    def test_cors_preflight_and_cors_headers(self):
        status, hs, raw = self.request("OPTIONS", "/bridge/signal")
        self.assertEqual(status, 204)
        self.assertEqual(hs.get("access-control-allow-origin"), "*")
        methods = hs.get("access-control-allow-methods", "")
        for method in ("GET", "POST", "OPTIONS"):
            self.assertIn(method, methods)
        allow_headers = hs.get("access-control-allow-headers", "").lower()
        self.assertIn("content-type", allow_headers)
        self.assertIn("authorization", allow_headers)
        self.assertEqual(raw, b"")
        # 实际 JSON 响应也带完整 CORS 头
        status, hs, _raw = self.request("GET", "/bridge/health")
        self.assertEqual(status, 200)
        self.assertEqual(hs.get("access-control-allow-origin"), "*")
        self.assertIn("POST", hs.get("access-control-allow-methods", ""))
        self.assertIn("Authorization", hs.get("access-control-allow-headers", ""))

    def test_signal_unknown_code_counts_toward_resolve_miss_throttle(self):
        # 未知配对码的 GET/POST /bridge/signal 同样计入防枚举限流
        last_status = None
        total = bridge_server.RESOLVE_MISS_LIMIT + 1
        for i in range(total):
            code = "NOPE%04d" % i
            if i % 2 == 0:
                status, _hs, _raw = self.request("GET", "/bridge/signal?code=" + code)
            else:
                status, _hs, _raw = self.request(
                    "POST", "/bridge/signal",
                    {"code": code, "from": "client", "client_id": "p1",
                     "payload": {"type": "offer", "sdp": "v=0"}})
            last_status = status
        self.assertEqual(last_status, 429)
        status, _hs, _raw = self.request("GET", "/bridge/signal?code=NOPE9999")
        self.assertEqual(status, 429)
        status, _hs, _raw = self.request(
            "POST", "/bridge/signal",
            {"code": "NOPE9998", "from": "client", "client_id": "p1",
             "payload": {"type": "offer", "sdp": "v=0"}})
        self.assertEqual(status, 429)

    def test_serves_web_p2p_fallback_assets(self):
        for path, needle in (
            ("/connect", "手机连接照片筛选器"),
            ("/p2p_client.js", "P2PClient"),
            ("/app", "照片筛选器"),
            ("/app.js", "photoSorter"),
            ("/style.css", ""),
            ("/mobile.css", "connect-page"),
        ):
            status, _hs, raw = self.request("GET", path)
            self.assertEqual(status, 200, path)
            text = raw.decode("utf-8", "replace")
            if needle:
                self.assertIn(needle, text, path)
        # 信令服务本身不提供任何媒体/文件上传中继接口
        for path in ("/bridge/media", "/bridge/upload", "/bridge/file"):
            status, _hs, _raw = self.request("POST", path, {"code": "X"})
            self.assertEqual(status, 404, path)

    def test_register_returns_host_secret_and_resolve_has_stun_no_leak(self):
        status, data = self._register(code="ABC123", secret=None, ttl=60)
        self.assertEqual(status, 200, data)
        self.assertTrue(data["ok"])
        self.assertEqual(data["code"], "ABC123")
        host_secret = data["host_secret"]
        self.assertTrue(isinstance(host_secret, str) and len(host_secret) >= 16)
        self.assertIn("ice_servers", data)
        self.assertEqual(data["ice_servers"][0]["urls"],
                         ["stun:test.local:3478", "stun:test2.local:3478"])
        # 自带 secret 登记也回显为 host_secret
        status, data2 = self._register(code="DEF456", secret="my-secret", ttl=60)
        self.assertEqual(status, 200)
        self.assertEqual(data2["host_secret"], "my-secret")

        status, _hs, resolved = self.get_json("/bridge/resolve", code="abc123")
        self.assertEqual(status, 200)
        self.assertEqual(resolved["code"], "ABC123")
        self.assertEqual(resolved["candidates"], ["http://192.168.1.9:8795/"])
        self.assertEqual(resolved["ice_servers"][0]["urls"],
                         ["stun:test.local:3478", "stun:test2.local:3478"])
        self.assertEqual(resolved["stun_urls"],
                         ["stun:test.local:3478", "stun:test2.local:3478"])
        self.assertEqual(resolved["relay_policy"], "address-exchange-only")
        self.assertNotIn(host_secret, json.dumps(resolved))
        self.assertNotIn("host_secret", resolved)

        status, _hs, raw = self.request("GET", "/bridge/health")
        self.assertEqual(status, 200)
        text = raw.decode("utf-8")
        self.assertNotIn("ABC123", text)
        self.assertNotIn(host_secret, text)
        self.assertNotIn("192.168.1.9", text)
        health = json.loads(text)
        self.assertFalse(health["media_relay"])
        self.assertEqual(health["active_rooms"], 2)
        self.assertEqual(health["max_signal_bytes"], 32768)

    def test_heartbeat_refresh_ttl_and_expiry_cleanup(self):
        status, data = self._register(code="TTL001", secret="sec", ttl=60)
        self.assertEqual(status, 200)
        # 错误/缺失 host_secret 续期被拒
        status, _hs, raw = self.request("POST", "/bridge/refresh",
                                        {"code": "TTL001", "ttl": 60})
        self.assertEqual(status, 403)
        status, _hs, raw = self.request(
            "POST", "/bridge/refresh", {"code": "TTL001", "secret": "wrong"})
        self.assertEqual(status, 403)
        # Bearer host_secret 心跳续期
        self.now[0] += 50.0
        status, _hs, raw = self.request(
            "POST", "/bridge/heartbeat", {"code": "TTL001", "ttl": 60},
            headers={"Authorization": "Bearer sec"})
        self.assertEqual(status, 200, raw)
        refreshed = json.loads(raw.decode("utf-8"))
        self.assertTrue(refreshed["refreshed"])
        self.assertEqual(refreshed["expires_in"], 60)
        self.now[0] += 30.0
        status, _hs, resolved = self.get_json("/bridge/resolve", code="TTL001")
        self.assertEqual(status, 200)
        # 超过 TTL 自动清理
        self.now[0] += 61.0
        status, _hs, _raw = self.request("GET", "/bridge/resolve?code=TTL001")
        self.assertEqual(status, 404)
        self.assertEqual(self.store.active_rooms(), 0)
        # keepalive 别名也可用（重新登记后）
        status, _data = self._register(code="TTL002", secret="sec2", ttl=30)
        self.assertEqual(status, 200)
        self.now[0] += 20.0
        status, _hs, raw = self.request(
            "POST", "/bridge/keepalive", {"code": "TTL002", "ttl": 30},
            headers={"Authorization": "Bearer sec2"})
        self.assertEqual(status, 200)
        self.assertEqual(json.loads(raw.decode("utf-8"))["expires_in"], 30)

    def test_role_queues_offer_answer_ice_isolated_and_cursor(self):
        status, reg = self._register(code="SIG100", secret="host-secret")
        self.assertEqual(status, 200)
        # client c1 发 Offer，client c2 发 ICE（无需 host_secret，凭配对码加入）
        status, _hs, raw = self.request(
            "POST", "/bridge/signal",
            {"code": "SIG100", "from": "client", "client_id": "phone-1",
             "payload": {"type": "offer", "sdp": "v=0 offer-c1"}})
        self.assertEqual(status, 200, raw)
        c1_offer_id = json.loads(raw.decode("utf-8"))["id"]
        status, _hs, raw = self.request(
            "POST", "/bridge/signal",
            {"code": "SIG100", "from": "client", "client_id": "phone-2",
             "payload": {"type": "ice", "candidate": {"candidate": "c=2"}}})
        self.assertEqual(status, 200, raw)

        # host 拉取必须带 host_secret，且能看到所有 client 的消息
        status, _hs, _raw = self.request("GET", "/bridge/signal?code=SIG100&role=host")
        self.assertEqual(status, 403)
        status, _hs, _raw = self.request(
            "GET", "/bridge/signal?code=SIG100&role=host&after=0",
            headers={"Authorization": "Bearer wrong"})
        self.assertEqual(status, 403)
        status, _hs, host_box = self.get_json(
            "/bridge/signal", code="SIG100", role="host", after=0,
            headers={"Authorization": "Bearer host-secret"})
        self.assertEqual(status, 200)
        self.assertEqual([m["id"] for m in host_box["messages"]], [1, 2])
        self.assertEqual([m["client_id"] for m in host_box["messages"]],
                         ["phone-1", "phone-2"])
        self.assertEqual(host_box["messages"][0]["payload"]["type"], "offer")
        self.assertEqual(host_box["next"], 2)
        # 游标：after=2 后没有未读
        status, _hs, host_box2 = self.get_json(
            "/bridge/signal", code="SIG100", role="host", after=2,
            headers={"Authorization": "Bearer host-secret"})
        self.assertEqual(host_box2["messages"], [])

        # host 回复 phone-1 的 answer + ICE，回复 phone-2 的 answer
        for cid, payload in (
            ("phone-1", {"type": "answer", "sdp": "v=0 answer-c1"}),
            ("phone-1", {"type": "ice", "candidate": {"candidate": "h=1"}}),
            ("phone-2", {"type": "answer", "sdp": "v=0 answer-c2"}),
        ):
            status, _hs, raw = self.request(
                "POST", "/bridge/signal",
                {"code": "SIG100", "from": "host", "to": "client",
                 "client_id": cid, "payload": payload},
                headers={"Authorization": "Bearer host-secret"})
            self.assertEqual(status, 200, raw)
        # host 发信缺 secret / 错 secret 被拒
        status, _hs, _raw = self.request(
            "POST", "/bridge/signal",
            {"code": "SIG100", "from": "host", "client_id": "phone-1",
             "payload": {"type": "answer", "sdp": "fake"}})
        self.assertEqual(status, 403)
        status, _hs, _raw = self.request(
            "POST", "/bridge/signal",
            {"code": "SIG100", "from": "host", "client_id": "phone-1",
             "payload": {"type": "answer", "sdp": "fake"}},
            headers={"Authorization": "Bearer wrong"})
        self.assertEqual(status, 403)

        # 防止 host 消费自己发的 Answer/ICE
        status, _hs, host_again = self.get_json(
            "/bridge/signal", code="SIG100", role="host", after=2,
            headers={"Authorization": "Bearer host-secret"})
        self.assertEqual(host_again["messages"], [])
        self.assertEqual(host_again["latest_id"], 5)

        # phone-1 只看到发给自己的 host 消息，看不到自己 Offer，也看不到 phone-2 的
        status, _hs, c1_box = self.get_json(
            "/bridge/signal", code="SIG100", role="client",
            client_id="phone-1", after=0)
        self.assertEqual(status, 200)
        types = [(m["payload"]["type"], m["to_client"]) for m in c1_box["messages"]]
        self.assertEqual(types, [("answer", "phone-1"), ("ice", "phone-1")])
        self.assertTrue(all(int(m["id"]) > c1_offer_id for m in c1_box["messages"]))
        status, _hs, c1_after = self.get_json(
            "/bridge/signal", code="SIG100", role="client",
            client_id="phone-1", after=c1_box["next"])
        self.assertEqual(c1_after["messages"], [])
        # phone-2 只看到自己的 answer
        status, _hs, c2_box = self.get_json(
            "/bridge/signal", code="SIG100", role="client",
            client_id="phone-2", after=0)
        self.assertEqual([(m["payload"]["type"], m["to_client"]) for m in c2_box["messages"]],
                         [("answer", "phone-2")])
        # 即使 client_id 缺失也有独立 default 信箱且不吞 c1/c2 消息
        status, _hs, c3_box = self.get_json(
            "/bridge/signal", code="SIG100", role="client",
            client_id="phone-3", after=0)
        self.assertEqual(c3_box["messages"], [])

        # ack 只清自己信箱
        status, _hs, raw = self.request(
            "POST", "/bridge/signal/ack",
            {"code": "SIG100", "role": "client", "client_id": "phone-1", "up_to": 10})
        self.assertEqual(status, 200, raw)
        self.assertEqual(json.loads(raw.decode("utf-8"))["removed"], 2)
        status, _hs, c1_clear = self.get_json(
            "/bridge/signal", code="SIG100", role="client",
            client_id="phone-1", after=0)
        self.assertEqual(c1_clear["messages"], [])
        status, _hs, c2_still = self.get_json(
            "/bridge/signal", code="SIG100", role="client",
            client_id="phone-2", after=0)
        self.assertEqual(len(c2_still["messages"]), 1)

    def test_signal_32kb_media_base64_and_type_rejects(self):
        self._register(code="LIMIT1", secret="sec")
        # 超过 32KB -> 413
        big = {"code": "LIMIT1", "from": "client", "client_id": "p1",
               "payload": {"type": "ice", "candidate": "a" * (32 * 1024)}}
        status, _hs, _raw = self.request("POST", "/bridge/signal", big)
        self.assertEqual(status, 413)
        # 媒体前缀 / 嵌套媒体字段 / 媒体 type 一律拒绝
        bad_payloads = [
            {"type": "ice", "candidate": "data:image/jpeg;base64,AAAA"},
            {"type": "ice", "candidate": "/9j/4AAQSkZJRgABAQ"},
            {"type": "ice", "extra": {"blob": "data:video/mp4;base64,AAAA"}},
            {"type": "image", "data": "abc"},
            {"type": "chat", "text": "bridge not relay"},
        ]
        for payload in bad_payloads:
            status, _hs, raw = self.request(
                "POST", "/bridge/signal",
                {"code": "LIMIT1", "from": "client", "client_id": "p1", "payload": payload})
            self.assertEqual(status, 400, (payload, raw))
        # offer / answer / ice 正常通过
        for payload in (
            {"type": "offer", "sdp": "v=0\r\nm=video 9 UDP/TLS/RTP/SAVPF 96"},
            {"type": "answer", "sdp": "v=0"},
            {"type": "ice", "candidate": {"candidate": "candidate:1 1 udp 1 127.0.0.1 9 typ host"}},
        ):
            status, _hs, raw = self.request(
                "POST", "/bridge/signal",
                {"code": "LIMIT1", "from": "client", "client_id": "p1", "payload": payload})
            self.assertEqual(status, 200, raw)
        # 旧协议字段 from=pc/to=phone 仍兼容
        status, _hs, raw = self.request(
            "POST", "/bridge/signal",
            {"code": "LIMIT1", "from": "pc", "to": "phone",
             "payload": {"type": "offer", "sdp": "v=0"}})
        self.assertEqual(status, 200, raw)
        status, _hs, got = self.get_json("/bridge/signal", code="LIMIT1", peer="phone")
        self.assertEqual(len(got["messages"]), 1)
        self.assertEqual(got["messages"][0]["payload"]["type"], "offer")

    def test_turn_dynamic_credentials_hmac_and_no_secret_leak(self):
        tmp = Path(tempfile.mkdtemp(prefix="bridge-turn-"))
        turn_secret = "turn-shared-secret-xyz"
        turn_urls = ["turn:203.0.113.10:3478?transport=udp",
                     "turn:203.0.113.10:3478?transport=tcp"]
        now = [5000.0]
        store = bridge_server.BridgeStore(
            ttl=900, clock=lambda: now[0],
            stun_urls=("stun:test.local:3478",),
            turn_urls=turn_urls, turn_secret=turn_secret)
        self.assertTrue(store.turn_enabled)
        httpd = bridge_server.make_bridge_server("127.0.0.1", 0, store=store)
        port = int(httpd.server_address[1])
        thread = threading.Thread(target=httpd.serve_forever,
                                  kwargs={"poll_interval": 0.05}, daemon=True)
        thread.start()
        try:
            # 用 HTTP 直接请求，验证 register/resolve/health 全链路
            def req(method, path, body=None):
                conn = http.client.HTTPConnection("127.0.0.1", port, timeout=5)
                data = json.dumps(body).encode() if body is not None else None
                headers = {"Content-Type": "application/json"} if body is not None else {}
                conn.request(method, path, body=data, headers=headers)
                resp = conn.getresponse()
                raw = resp.read()
                conn.close()
                return resp.status, json.loads(raw.decode())

            status, reg = req("POST", "/bridge/register",
                              {"code": "TURN01", "candidates": ["http://192.168.1.5:8795/"],
                               "ttl": 900})
            self.assertEqual(status, 200, reg)
            servers = reg["ice_servers"]
            self.assertEqual(len(servers), 2)
            self.assertEqual(servers[0]["urls"], ["stun:test.local:3478"])
            turn = servers[1]
            self.assertEqual(turn["urls"], turn_urls)
            expire_ts = int(now[0]) + 900
            username = "%d:TURN01" % expire_ts
            expected = base64.b64encode(hmac.new(
                turn_secret.encode(), username.encode(), hashlib.sha1).digest()).decode("ascii")
            self.assertEqual(turn["username"], username)
            self.assertEqual(turn["credential"], expected)
            self.assertNotIn(turn_secret, json.dumps(reg))
            self.assertNotIn(turn_secret, json.dumps(reg["ice_servers"]))

            status, resolved = req("GET", "/bridge/resolve?code=TURN01")
            self.assertEqual(status, 200, resolved)
            self.assertEqual(len(resolved["ice_servers"]), 2)
            self.assertEqual(resolved["ice_servers"][1]["username"], username)
            self.assertEqual(resolved["ice_servers"][1]["credential"], expected)
            self.assertNotIn(turn_secret, json.dumps(resolved))
            self.assertNotIn("turn-secret", json.dumps(resolved))
            # host ack 用 host_secret 仍正常
            self.assertTrue(reg["host_secret"])
            # health 返回 turn_enabled 布尔，但绝不泄露 secret / TURN URL
            status, health = req("GET", "/bridge/health")
            self.assertEqual(status, 200)
            self.assertIs(health["turn_enabled"], True)
            text = json.dumps(health)
            self.assertNotIn(turn_secret, text)
            self.assertNotIn("8.8.8.8", text)
            self.assertNotIn("turn:", text)

            # ttl 下限 60 / 上限 3600 截断
            status, reg2 = req("POST", "/bridge/register",
                               {"code": "TURN02", "candidates": ["http://192.168.1.5:8795/"],
                                "ttl": 10})
            self.assertEqual(status, 200, reg2)
            self.assertEqual(reg2["ice_servers"][1]["username"], "%d:TURN02" % (int(now[0]) + 60))
            status, reg3 = req("POST", "/bridge/register",
                               {"code": "TURN03", "candidates": ["http://192.168.1.5:8795/"],
                                "ttl": 99999})
            self.assertEqual(status, 200, reg3)
            self.assertEqual(reg3["ice_servers"][1]["username"], "%d:TURN03" % (int(now[0]) + 3600))

            # 未配置 turn_secret 时只下发 STUN，不生成 TURN 条目
            store_off = bridge_server.BridgeStore(
                ttl=60, clock=lambda: now[0], stun_urls=("stun:test.local:3478",),
                turn_urls=turn_urls, turn_secret="")
            self.assertFalse(store_off.turn_enabled)
            self.assertEqual(store_off.ice_servers_payload("CODE", ttl=60),
                             [{"urls": ["stun:test.local:3478"]}])
            # 环境变量/CLI 配置也能启用 TURN
            env = dict(os.environ)
            env.update({"BRIDGE_HOST": "127.0.0.1", "BRIDGE_TURN_URLS": ",".join(turn_urls),
                        "BRIDGE_TURN_SECRET": turn_secret})
            self.assertEqual(bridge_server._csv_list(env["BRIDGE_TURN_URLS"]), turn_urls)
        finally:
            httpd.shutdown()
            httpd.server_close()
            thread.join(timeout=3)
            shutil.rmtree(tmp, ignore_errors=True)

    def test_standalone_single_file_runs_with_env_vars(self):
        tmp = Path(tempfile.mkdtemp(prefix="bridge-solo-"))
        try:
            solo = tmp / "bridge_server.py"
            shutil.copy2(ROOT / "bridge_server.py", solo)
            port = free_port()
            env = dict(os.environ)
            env.update({
                "PYTHONIOENCODING": "utf-8",
                "BRIDGE_HOST": "127.0.0.1",
                "BRIDGE_PORT": str(port),
                "BRIDGE_TTL_SEC": "42",
                "BRIDGE_STUN_URLS": "stun:solo.local:3478",
            })
            proc = subprocess.Popen(
                [sys.executable, str(solo)],
                cwd=str(tmp), env=env,
                stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
            try:
                def health():
                    with urllib.request.urlopen(
                            "http://127.0.0.1:%d/bridge/health" % port, timeout=1.5) as resp:
                        data = json.loads(resp.read().decode("utf-8"))
                        if data.get("ok"):
                            return data
                    return None
                data = wait_until(health, timeout=10, desc="standalone bridge health")
                self.assertEqual(data["service"], "photo-sorter-bridge")
                self.assertEqual(data["ttl_seconds"], 42)
                # 拷贝目录里只有 bridge_server.py：/connect 用内置兜底页
                with urllib.request.urlopen(
                        "http://127.0.0.1:%d/connect" % port, timeout=3) as resp:
                    html = resp.read().decode("utf-8")
                self.assertIn("手机连接照片筛选器", html)
                self.assertIn("window.PS_BRIDGE_DEFAULT", html)
                # 登记后 resolve 返回环境变量里的 STUN
                req = urllib.request.Request(
                    "http://127.0.0.1:%d/bridge/register" % port,
                    data=json.dumps({
                        "code": "SOLO1",
                        "candidates": ["http://192.168.1.2:8795/"],
                        "secret": "solo-secret", "ttl": 42,
                    }).encode("utf-8"),
                    headers={"Content-Type": "application/json"}, method="POST")
                with urllib.request.urlopen(req, timeout=3) as resp:
                    reg = json.loads(resp.read().decode("utf-8"))
                self.assertEqual(reg["host_secret"], "solo-secret")
                with urllib.request.urlopen(
                        "http://127.0.0.1:%d/bridge/resolve?code=SOLO1" % port,
                        timeout=3) as resp:
                    resolved = json.loads(resp.read().decode("utf-8"))
                self.assertEqual(resolved["stun_urls"], ["stun:solo.local:3478"])
                self.assertNotIn("solo-secret", json.dumps(resolved))
            finally:
                proc.terminate()
                try:
                    proc.wait(timeout=5)
                except subprocess.TimeoutExpired:
                    proc.kill()
                    proc.wait(timeout=5)
        finally:
            shutil.rmtree(tmp, ignore_errors=True)


# --------------------------------------------------------------------------- p2p_host 单元
class P2PHostUnitTests(unittest.TestCase):
    WRITE_ROUTES = (
        "/api/trash", "/api/trash/restore", "/api/trash/empty", "/api/trash/cleanup",
        "/api/classify", "/api/classify/batch", "/api/classify-batch", "/api/favorite",
        "/api/undo", "/api/mobile/quick-buttons", "/api/categories/add",
        "/api/category/add", "/api/category/rename",
        "/api/category/delete", "/api/subalbum/add", "/api/subalbum/rename",
        "/api/subalbum/delete", "/api/dir/ensure", "/api/dir/classify",
        "/api/dir/favorite", "/api/dir/rename", "/api/dir/delete",
        "/api/photo/rename", "/api/feed", "/api/feed/upload", "/api/library",
        "/api/library/pick", "/api/settings", "/api/settings/preview",
        "/api/refresh", "/api/slot/remove", "/api/lan/auth", "/api/lan/bridge/register",
        "/api/p2p/auth", "/api/p2p/proxy", "/api/p2p/start",
    )

    def test_readonly_whitelist_blocks_all_write_and_non_readonly_routes(self):
        # 白名单只读 GET/HEAD 放行（含 Range）
        for path in ("/api/state", "/api/categories", "/api/browse?dir=%E4%BA%BA%E7%89%A9",
                     "/api/timeline?offset=0&limit=10", "/api/unclassified",
                     "/api/favorites", "/api/category?hotkey=1", "/api/targets",
                     "/api/thumb?id=abc&w=200", "/api/thumbs?w=220&ids=abc,def",
                     "/api/file?id=abc", "/api/health"):
            target, range_value = p2p_host.readonly_check("GET", path)
            self.assertEqual(target, path)
            self.assertIsNone(range_value)
        target, range_value = p2p_host.readonly_check(
            "GET", "/api/file?id=abc", {"Range": "bytes=0-1023"})
        self.assertEqual(range_value, "bytes=0-1023")
        self.assertEqual(target, "/api/file?id=abc")
        target, _ = p2p_host.readonly_check("HEAD", "/api/thumb?id=abc&w=120")
        self.assertEqual(target, "/api/thumb?id=abc&w=120")

        # 手机端已鉴权写白名单：精确 POST 路由放行（不接受 query / 尾斜杠 / 编码绕路）
        for writable in sorted(p2p_host.MOBILE_WRITE_PATHS):
            target, range_value = p2p_host.readonly_check("POST", writable)
            self.assertEqual(target, writable)
            self.assertIsNone(range_value)
        allowed_posts = {("POST", path) for path in p2p_host.MOBILE_WRITE_PATHS}
        self.assertIn("/api/favorite", p2p_host.MOBILE_WRITE_PATHS)

        # 其余所有写/删/改/设置方法在任意路径（哪怕白名单路径/回收站）一律 403 readonly_mode
        for method in ("POST", "PUT", "DELETE", "PATCH"):
            for path in ("/api/state", "/api/file?id=abc", "/api/trash",
                         "/api/classify", "/api/categories", "/api/undo",
                         "/api/settings", "/api/photo/rename", "/api/dir/delete"):
                if (method, path) in allowed_posts:
                    continue
                with self.assertRaises(p2p_host.ProxyDenied) as ctx:
                    p2p_host.readonly_check(method, path)
                self.assertEqual(ctx.exception.status, 403, (method, path))
                self.assertEqual(ctx.exception.error, "readonly_mode", (method, path))
        # 高危操作严格 403 readonly_mode（合同矩阵 + 路径变体）
        high_risk = (
            ("POST", "/api/trash/empty"), ("POST", "/api/trash/restore"),
            ("POST", "/api/trash/cleanup"), ("POST", "/api/move"), ("POST", "/api/copy"),
            ("POST", "/api/categories"), ("POST", "/api/categories/rename"),
            ("POST", "/api/categories/delete"), ("POST", "/api/category/add"),
            ("POST", "/api/category/rename"), ("POST", "/api/category/delete"),
            ("POST", "/api/subalbum/add"), ("POST", "/api/subalbum/rename"),
            ("POST", "/api/subalbum/delete"),
            ("POST", "/api/dir/rename"), ("POST", "/api/dir/delete"),
            ("POST", "/api/dir/classify"), ("POST", "/api/dir/favorite"),
            ("POST", "/api/dir/ensure"), ("POST", "/api/feed"),
            ("POST", "/api/library"),
            ("POST", "/api/library/pick"), ("POST", "/api/settings"),
            ("POST", "/api/settings/preview"), ("POST", "/api/refresh"),
            ("POST", "/api/slot/remove"), ("POST", "/api/shortcuts"),
            ("POST", "/api/p2p/auth"), ("POST", "/api/p2p/proxy"),
            ("POST", "/api/p2p/start"), ("POST", "/api/p2p/reset-code"),
            ("POST", "/api/p2p/refresh"), ("POST", "/api/p2p/host-event"),
            ("POST", "/api/lan/auth"), ("POST", "/api/lan/bridge/register"),
            ("POST", "/api/trash?x=1"), ("POST", "/api/trash/"),
            ("POST", "/api/classify?x=1"), ("POST", "/api/classify/"),
            ("POST", "/api/%74rash"), ("POST", "/api/%63lassify"),
            ("POST", "/api/state/../trash"), ("POST", "/api/state/../classify"),
            ("DELETE", "/api/trash"), ("PUT", "/api/trash"), ("PATCH", "/api/trash"),
            ("DELETE", "/api/classify"), ("PUT", "/api/undo"),
        )
        for method, path in high_risk:
            with self.assertRaises(p2p_host.ProxyDenied) as ctx:
                p2p_host.readonly_check(method, path)
            self.assertEqual(ctx.exception.status, 403, (method, path))
            self.assertEqual(ctx.exception.error, "readonly_mode", (method, path))

        # 所有写/删/移/改路由的 GET 也被拒绝（不在只读白名单，包括 GET /api/trash）
        for path in self.WRITE_ROUTES + (
                "/api/trash", "/api/trash/thumb?id=x", "/api/lan/info", "/api/category-defaults",
                "/api/state/../trash", "/api/%2e%2e/trash", "/api/file/../trash",
                "//api/state", "http://evil.example/api/state", "/api/state#x",
                "/api/state\\..\\trash", "/api/unknown"):
            with self.assertRaises(p2p_host.ProxyDenied) as ctx:
                p2p_host.readonly_check("GET", path)
            self.assertEqual(ctx.exception.status, 403, path)
            self.assertEqual(ctx.exception.error, "readonly_mode", path)

        # POST /api/trash 请求体必须是合法 JSON 且 ids 非空字符串数组
        for bad_body in (b"", b"not-json", b"[]", b"{}", b'{"ids":[]}',
                         b'{"ids":[1,2]}', b'{"ids":[""]}', b"x" * (p2p_host.MAX_TRASH_BODY_BYTES + 1)):
            with self.assertRaises(p2p_host.ProxyDenied) as ctx:
                p2p_host.validate_trash_body(bad_body)
            self.assertIn(ctx.exception.status, (400, 413))
        self.assertEqual(p2p_host.validate_trash_body(b'{"ids":["abc"], "extra":1}'),
                         b'{"ids":["abc"]}')
        # 其它白名单 POST 请求体：统一 JSON 对象 + 体积上限（/api/undo 允许空体）
        self.assertEqual(p2p_host.validate_write_body("/api/undo", b""), b"")
        self.assertEqual(p2p_host.validate_write_body("/api/undo", b"{}"), b"{}")
        for target in ("/api/classify", "/api/classify/batch", "/api/classify-batch",
                       "/api/categories/add", "/api/mobile/quick-buttons"):
            for bad in (b"", b"not-json", b"[]", b'"x"'):
                with self.assertRaises(p2p_host.ProxyDenied) as ctx:
                    p2p_host.validate_write_body(target, bad)
                self.assertEqual(ctx.exception.status, 400, (target, bad))
            with self.assertRaises(p2p_host.ProxyDenied) as ctx:
                p2p_host.validate_write_body(
                    target, b"x" * (p2p_host.MAX_TRASH_BODY_BYTES + 1))
            self.assertEqual(ctx.exception.status, 413, target)
            self.assertEqual(p2p_host.validate_write_body(target, b'{"a": 1}'),
                             b'{"a":1}')

        # 非法 Range 头 400（防 CRLF 注入）
        with self.assertRaises(p2p_host.ProxyDenied) as ctx:
            p2p_host.readonly_check("GET", "/api/file?id=abc",
                                    {"Range": "bytes=0-1\r\nX-Inject: 1"})
        self.assertEqual(ctx.exception.status, 400)
        # urlsplit 会抛 ValueError 的畸形 URL 也必须返回 400/403，绝不能 500
        for bad_url in ("http://[", "//[", "http://[::1", "https://[bad", "/api/[::1"):
            with self.assertRaises(p2p_host.ProxyDenied) as ctx:
                p2p_host.readonly_check("GET", bad_url)
            self.assertEqual(ctx.exception.status, 403, bad_url)
            self.assertEqual(ctx.exception.error, "readonly_mode", bad_url)

    def test_pin_failure_rejected_and_rate_limited_then_unlock(self):
        now = [2000.0]
        lan = lan_access.LanAccess(
            enabled=False, pin="123456", clock=lambda: now[0],
            max_attempts=2, attempt_window=60.0, loopback_trusted=False)
        sessions = p2p_host.P2PSessionManager(lan=lan)
        proxy = p2p_host.P2PProxy(sessions, upstream_port=1)
        # 未登录访问全拒 401 auth_required
        with self.assertRaises(p2p_host.ProxyDenied) as ctx:
            proxy.check_access("c1", "GET", "/api/state")
        self.assertEqual(ctx.exception.status, 401)
        self.assertEqual(ctx.exception.error, "auth_required")
        # 错误 PIN 拒绝 + 剩余次数
        bad1 = sessions.authenticate("c1", "000000")
        self.assertFalse(bad1["ok"])
        self.assertEqual(bad1["status"], 401)
        self.assertEqual(bad1["remaining"], 1)
        self.assertFalse(sessions.is_authed("c1"))
        with self.assertRaises(p2p_host.ProxyDenied) as ctx:
            proxy.check_access("c1", "GET", "/api/state")
        self.assertEqual(ctx.exception.status, 401)
        # 连续错误触发 lan_access 限流，此时正确 PIN 也被锁
        bad2 = sessions.authenticate("c1", "111111")
        self.assertFalse(bad2["ok"])
        self.assertEqual(bad2["status"], 429)
        self.assertGreaterEqual(bad2["retry_after"], 1)
        locked = sessions.authenticate("c2", "123456")
        self.assertFalse(locked["ok"])
        self.assertEqual(locked["status"], 429)
        # 换 client_id 也不能绕过（限流 key 固定为 p2p）
        self.assertFalse(sessions.is_authed("c2"))
        # 过了限流窗口，正确 PIN 解锁
        now[0] += 61.0
        good = sessions.authenticate("c1", "123456")
        self.assertTrue(good["ok"], good)
        self.assertEqual(good["status"], 200)
        self.assertTrue(sessions.is_authed("c1"))
        self.assertFalse(sessions.is_authed("c2"))
        with self.assertRaises(p2p_host.ProxyDenied) as ctx:
            proxy.check_access("c2", "GET", "/api/state")
        self.assertEqual(ctx.exception.status, 401)
        target, _range = proxy.check_access("c1", "GET", "/api/state")
        self.assertEqual(target, "/api/state")
        for writable in sorted(p2p_host.MOBILE_WRITE_PATHS):
            target, _range = proxy.check_access("c1", "POST", writable)
            self.assertEqual(target, writable)
        # 已登录也不允许其它写（高危操作仍 403 readonly_mode）
        for method, path in (("POST", "/api/state"), ("POST", "/api/trash/empty"),
                             ("POST", "/api/trash/restore"), ("POST", "/api/move"),
                             ("POST", "/api/copy"), ("POST", "/api/settings")):
            with self.assertRaises(p2p_host.ProxyDenied) as ctx:
                proxy.check_access("c1", method, path)
            self.assertEqual(ctx.exception.status, 403, (method, path))
            self.assertEqual(ctx.exception.error, "readonly_mode", (method, path))

    def test_chunk_protocol_codec(self):
        self.assertEqual(p2p_host.CHUNK_SIZE, 16 * 1024)
        self.assertEqual(p2p_host.MAX_CHUNK_SIZE, 64 * 1024)
        # 控制帧
        text = p2p_host.encode_control({"t": "res", "id": 7, "状态": "只读"})
        self.assertEqual(p2p_host.decode_control(text)["状态"], "只读")
        self.assertEqual(p2p_host.decode_control(text.encode("utf-8"))["id"], 7)
        for bad in ("[]", "not-json", "123"):
            with self.assertRaises(p2p_host.ProtocolError):
                p2p_host.decode_control(bad)
        with self.assertRaises(p2p_host.ProtocolError):
            p2p_host.encode_control(["list"])
        with self.assertRaises(p2p_host.ProtocolError):
            p2p_host.encode_control({"t": "x" * (p2p_host.MAX_CONTROL_BYTES + 10)})
        # 二进制分片帧：4 字节大端请求号 + 负载
        payload = bytes(range(256)) * 4
        frame = p2p_host.encode_data_frame(0x01020304, payload)
        self.assertEqual(frame[:4], b"\x01\x02\x03\x04")
        rid, decoded = p2p_host.decode_data_frame(frame)
        self.assertEqual(rid, 0x01020304)
        self.assertEqual(decoded, payload)
        max_frame = p2p_host.encode_data_frame(0xFFFFFFFF, b"x" * p2p_host.MAX_CHUNK_SIZE)
        self.assertEqual(len(max_frame), 4 + p2p_host.MAX_CHUNK_SIZE)
        rid2, decoded2 = p2p_host.decode_data_frame(max_frame)
        self.assertEqual(rid2, 0xFFFFFFFF)
        self.assertEqual(len(decoded2), p2p_host.MAX_CHUNK_SIZE)
        with self.assertRaises(p2p_host.ProtocolError):
            p2p_host.encode_data_frame(1, b"x" * (p2p_host.MAX_CHUNK_SIZE + 1))
        with self.assertRaises(p2p_host.ProtocolError):
            p2p_host.encode_data_frame(-1, b"x")
        with self.assertRaises(p2p_host.ProtocolError):
            p2p_host.encode_data_frame(1.5, b"x")
        with self.assertRaises(p2p_host.ProtocolError):
            p2p_host.decode_data_frame(b"\x01\x02")
        with self.assertRaises(p2p_host.ProtocolError):
            p2p_host.decode_data_frame(b"\x00\x00\x00\x01" + b"x" * (p2p_host.MAX_CHUNK_SIZE + 1))
        with self.assertRaises(p2p_host.ProtocolError):
            p2p_host.decode_data_frame("not-bytes")

    def test_proxy_forwards_range_and_blocks_writes_before_upstream(self):
        seen = []

        class DummyUpstream(BaseHTTPRequestHandler):
            def log_message(self, fmt, *args):
                return

            def do_GET(self):
                seen.append((self.path, self.headers.get("Range")))
                if self.path.startswith("/api/file"):
                    rng = self.headers.get("Range") or ""
                    if rng == "bytes=0-4":
                        body = b"01234"
                        self.send_response(206)
                        self.send_header("Content-Type", "image/jpeg")
                        self.send_header("Content-Range", "bytes 0-4/10")
                        self.send_header("Content-Length", str(len(body)))
                        self.end_headers()
                        self.wfile.write(body)
                        return
                body = json.dumps({"ok": True, "path": self.path}).encode("utf-8")
                self.send_response(200)
                self.send_header("Content-Type", "application/json")
                self.send_header("Content-Length", str(len(body)))
                self.end_headers()
                self.wfile.write(body)

            def do_POST(self):
                length = int(self.headers.get("Content-Length") or 0)
                raw = self.rfile.read(length) if length else b""
                seen.append(("POST", self.path, raw,
                             self.headers.get("X-PhotoSorter"),
                             self.headers.get("Origin"), self.headers.get("Host")))
                body = json.dumps({"ok": True, "path": self.path,
                                   "received": raw.decode("utf-8", "replace")}).encode("utf-8")
                self.send_response(200)
                self.send_header("Content-Type", "application/json")
                self.send_header("Content-Length", str(len(body)))
                self.end_headers()
                self.wfile.write(body)

        httpd = ThreadingHTTPServer(("127.0.0.1", 0), DummyUpstream)
        httpd.daemon_threads = True
        port = int(httpd.server_address[1])
        thread = threading.Thread(target=httpd.serve_forever,
                                  kwargs={"poll_interval": 0.05}, daemon=True)
        thread.start()
        try:
            lan = lan_access.LanAccess(enabled=False, pin="246810", clock=time.time)
            sessions = p2p_host.P2PSessionManager(lan=lan)
            proxy = p2p_host.P2PProxy(sessions, upstream_port=port)
            # 未鉴权：不会碰上游
            with self.assertRaises(p2p_host.ProxyDenied) as ctx:
                proxy.fetch_bytes("c1", "GET", "/api/state")
            self.assertEqual(ctx.exception.status, 401)
            self.assertEqual(seen, [])
            self.assertTrue(sessions.authenticate("c1", "246810")["ok"])
            status, headers, body = proxy.fetch_bytes("c1", "GET", "/api/state")
            self.assertEqual(status, 200)
            self.assertEqual(json.loads(body.decode("utf-8"))["path"], "/api/state")
            status, headers, body = proxy.fetch_bytes(
                "c1", "GET", "/api/file?id=x", {"Range": "bytes=0-4"})
            self.assertEqual(status, 206)
            self.assertEqual(headers.get("Content-Range"), "bytes 0-4/10")
            self.assertEqual(body, b"01234")
            self.assertEqual(seen[-1], ("/api/file?id=x", "bytes=0-4"))
            # 唯一放行的写操作：POST /api/trash 带合法 JSON + 同源头（X-PhotoSorter + Origin）
            status, _headers, body = proxy.fetch_bytes(
                "c1", "POST", "/api/trash", body=b'{"ids":["photo-1","photo-2"]}')
            self.assertEqual(status, 200)
            data = json.loads(body.decode("utf-8"))
            self.assertTrue(data["ok"])
            self.assertEqual(json.loads(data["received"]), {"ids": ["photo-1", "photo-2"]})
            last_post = seen[-1]
            self.assertEqual(last_post[0], "POST")
            self.assertEqual(last_post[1], "/api/trash")
            self.assertEqual(last_post[2], b'{"ids":["photo-1","photo-2"]}')
            self.assertEqual(last_post[3], "1")
            self.assertEqual(last_post[4], "http://127.0.0.1:%d" % port)
            self.assertEqual(last_post[5], "127.0.0.1:%d" % port)
            # 非法 JSON / 缺 ids 不会到达上游
            before_bad = len(seen)
            for bad_body in (b"", b"{}", b"not-json", b'{"ids":[]}'):
                with self.assertRaises(p2p_host.ProxyDenied) as ctx:
                    proxy.fetch_bytes("c1", "POST", "/api/trash", body=bad_body)
                self.assertEqual(ctx.exception.status, 400, bad_body)
            self.assertEqual(len(seen), before_bad)
            # 已鉴权手机整理的其它白名单 POST：转发给上游（同样带同源头 + X-PhotoSorter）
            for path, payload in (
                    ("/api/categories/add", {"name": "x"}),
                    ("/api/classify", {"id": "i", "hotkey": "1"}),
                    ("/api/classify/batch", {"ids": ["i"], "hotkey": "1"}),
                    ("/api/classify-batch", {"ids": ["i"], "hotkey": "1"}),
                    ("/api/undo", {}),
                    ("/api/mobile/quick-buttons", {"mobile_quick_buttons": []})):
                status, _headers, body = proxy.fetch_bytes(
                    "c1", "POST", path, body=json.dumps(payload).encode("utf-8"))
                self.assertEqual(status, 200, path)
                entry = seen[-1]
                self.assertEqual(entry[0], "POST", path)
                self.assertEqual(entry[1], path)
                self.assertEqual(json.loads(entry[2].decode("utf-8")), payload)
                self.assertEqual(entry[3], "1")
                self.assertEqual(entry[4], "http://127.0.0.1:%d" % port)
            # /api/undo 允许空请求体
            status, _headers, _body = proxy.fetch_bytes("c1", "POST", "/api/undo", body=b"")
            self.assertEqual(status, 200)
            self.assertEqual(seen[-1][2], b"")
            # 白名单 POST 的非法请求体在到达上游前就 400
            before_bad = len(seen)
            for target in ("/api/classify", "/api/classify/batch", "/api/classify-batch",
                           "/api/categories/add", "/api/mobile/quick-buttons"):
                for bad_body in (b"", b"not-json", b"[]"):
                    with self.assertRaises(p2p_host.ProxyDenied) as ctx:
                        proxy.fetch_bytes("c1", "POST", target, body=bad_body)
                    self.assertEqual(ctx.exception.status, 400, (target, bad_body))
            self.assertEqual(len(seen), before_bad)
            # 其它高危写/删/清空/还原/移动/复制/设置等在到达上游前就 403 readonly_mode
            before = len(seen)
            for method, path, body in (
                    ("POST", "/api/trash/empty", b'{"confirm":true}'),
                    ("POST", "/api/trash/restore", b'{"ids":["x"]}'),
                    ("POST", "/api/move", b'{"ids":["x"],"target":"y"}'),
                    ("POST", "/api/copy", b'{"ids":["x"],"target":"y"}'),
                    ("POST", "/api/categories", b'{"categories":[]}'),
                    ("POST", "/api/category/add", b'{"name":"x"}'),
                    ("POST", "/api/category/delete", b'{"slot":"1"}'),
                    ("POST", "/api/categories/rename", b'{"name":"x"}'),
                    ("POST", "/api/settings", b"{}"),
                    ("POST", "/api/library", b'{"path":"C:/"}'),
                    ("POST", "/api/feed", b'{"paths":["C:/x"]}'),
                    ("POST", "/api/shortcuts", b"{}"),
                    ("POST", "/api/dir/delete", b'{"rel":"x"}'),
                    ("POST", "/api/p2p/start", b'{"bridge_url":"http://x"}'),
                    ("POST", "/api/p2p/proxy", b"{}"),
                    ("DELETE", "/api/file?id=x", None), ("PUT", "/api/state", b"{}"),
                    ("PATCH", "/api/settings", b"{}"),
                    ("GET", "/api/trash", None), ("GET", "/api/lan/info", None)):
                with self.assertRaises(p2p_host.ProxyDenied) as ctx:
                    proxy.fetch_bytes("c1", method, path, body=body)
                self.assertEqual(ctx.exception.status, 403, (method, path))
                self.assertEqual(ctx.exception.error, "readonly_mode", (method, path))
            self.assertEqual(len(seen), before)
        finally:
            httpd.shutdown()
            httpd.server_close()
            thread.join(timeout=3)

    def test_feed_upload_query_binary_body_and_large_payload(self):
        """Item 116 P2 回归：带 query 的 /api/feed/upload 按二进制上传处理（>256KB 走 32MB 上限）。"""
        import base64 as _b64
        import io as _io

        path = ("/api/feed/upload?name=big.png&target=%E6%9C%AA%E5%88%86%E7%B1%BB&refresh=1")
        # 1) 白名单允许 query 且原样放行
        target_ok, rng = p2p_host.readonly_check("POST", path)
        self.assertEqual(target_ok, path)
        self.assertIsNone(rng)
        # 2) validate_write_body 按 base path 识别二进制，300KB 不被 256KB JSON 上限拦
        big = b"\x89PNG\r\n\x1a\n" + bytes(range(256)) * 1200
        self.assertGreater(len(big), 256 * 1024)
        self.assertEqual(p2p_host.validate_write_body(path, big), big)
        # 3) 32MB 上限仍生效（临时缩小上限验证 413）
        old_limit = p2p_host.MAX_BACKUP_BODY_BYTES
        try:
            p2p_host.MAX_BACKUP_BODY_BYTES = 4096
            with self.assertRaises(p2p_host.ProxyDenied) as ctx:
                p2p_host.validate_write_body(path, b"x" * 4097)
            self.assertEqual(ctx.exception.status, 413)
        finally:
            p2p_host.MAX_BACKUP_BODY_BYTES = old_limit

        seen = []

        class UploadUpstream(BaseHTTPRequestHandler):
            def log_message(self, fmt, *args):
                return

            def do_POST(self):
                n = int(self.headers.get("Content-Length") or 0)
                raw = self.rfile.read(n) if n else b""
                seen.append((self.path, dict(self.headers.items()), raw))
                body = json.dumps({
                    "ok": True, "path": self.path, "len": len(raw),
                    "filename": self.headers.get("X-PS-Filename"),
                    "source": self.headers.get("X-PS-Source"),
                    "content_type": self.headers.get("Content-Type"),
                    "x_photo": self.headers.get("X-PhotoSorter"),
                }).encode("utf-8")
                self.send_response(200)
                self.send_header("Content-Type", "application/json")
                self.send_header("Content-Length", str(len(body)))
                self.end_headers()
                self.wfile.write(body)

        httpd = ThreadingHTTPServer(("127.0.0.1", 0), UploadUpstream)
        httpd.daemon_threads = True
        port = int(httpd.server_address[1])
        thread = threading.Thread(target=httpd.serve_forever,
                                  kwargs={"poll_interval": 0.03}, daemon=True)
        thread.start()
        try:
            lan = lan_access.LanAccess(enabled=False, pin="246810", clock=time.time)
            sessions = p2p_host.P2PSessionManager(lan=lan)
            proxy = p2p_host.P2PProxy(sessions, upstream_port=port)
            self.assertTrue(sessions.authenticate("c1", "246810")["ok"])
            # fetch_bytes 走真实 HTTP 转发：query 保留、二进制体完整、上传头转发、不误判 JSON
            headers = {"X-PS-Filename": "big.png", "X-PS-Source": "相机"}
            status, _hs, body = proxy.fetch_bytes("c1", "POST", path,
                                                 headers=headers, body=big)
            self.assertEqual(status, 200, body[:300])
            data = json.loads(body.decode("utf-8"))
            self.assertTrue(data["ok"])
            self.assertEqual(data["path"], path)
            self.assertEqual(data["len"], len(big))
            self.assertEqual(data["filename"], "big.png")
            self.assertEqual(data["x_photo"], "1")
            self.assertEqual(data["content_type"], "application/octet-stream")
            self.assertEqual(seen[-1][0], path)
            self.assertEqual(seen[-1][2], big)
            self.assertEqual(seen[-1][1].get("X-PS-Filename"), "big.png")
            # _decode_proxy_body（webrtc-host base64 路径）同样按二进制放行 >256KB
            decoded = proxy._decode_proxy_body(
                {"body_b64": _b64.b64encode(big).decode("ascii")}, "POST", path)
            self.assertEqual(decoded, big)
            # serve_proxy（宿主页转发入口）上传头正确转发
            class FakeHandler:
                def __init__(self):
                    self.wfile = _io.BytesIO()
                    self.headers_out = {}
                    self.status = 0
                    self.close_connection = False

                def send_response(self, code):
                    self.status = int(code)

                def send_header(self, k, v):
                    self.headers_out[k] = v

                def end_headers(self):
                    return

            fh = FakeHandler()
            small = b"\x89PNG\r\n\x1a\n" + b"s" * 64
            proxy.serve_proxy(fh, {
                "client_id": "c1", "method": "POST", "path": path,
                "headers": {"X-PS-Filename": "small.png", "X-PS-Source": "相机"},
                "body_b64": _b64.b64encode(small).decode("ascii"),
            })
            self.assertEqual(fh.status, 200)
            meta = json.loads(_b64.b64decode(
                fh.headers_out[p2p_host.PROXY_META_HEADER]).decode("utf-8"))
            self.assertEqual(meta["status"], 200)
            self.assertEqual(seen[-1][0], path)
            self.assertEqual(seen[-1][1].get("Content-Type"), "application/octet-stream")
            self.assertEqual(seen[-1][1].get("X-PS-Filename"), "small.png")
            self.assertEqual(seen[-1][2], small)
            self.assertEqual(json.loads(fh.wfile.getvalue().decode("utf-8"))["len"], len(small))
        finally:
            httpd.shutdown()
            httpd.server_close()
            thread.join(timeout=3)

    def test_proxy_post_trash_really_moves_photo_to_trash(self):
        """经 P2P 代理真实调用 POST /api/trash，照片进入 .photo-sorter-trash；其它写被拒。"""
        tmp = Path(tempfile.mkdtemp(prefix="photo-p2p-trash-"))
        httpd = None
        thread = None
        try:
            home = tmp / "home"
            lib = tmp / "lib"
            lib.mkdir()
            paths.ensure_app_dirs(home)
            (lib / "a.jpg").write_bytes(b"\x89PNG\r\n\x1a\n" + b"x" * 16)
            (lib / "b.jpg").write_bytes(b"\x89PNG\r\n\x1a\n" + b"y" * 16)
            state = server.AppState(paths.config_file(home), home,
                                    log=lambda _m: None, load_last=False)
            state.open_library(str(lib))
            photo_by_rel = {p.to_dict()["rel"]: p.to_dict()["id"] for p in state.photos}
            self.assertEqual(set(photo_by_rel), {"a.jpg", "b.jpg"})
            id_a = photo_by_rel["a.jpg"]
            id_b = photo_by_rel["b.jpg"]
            httpd = server.make_server(state, port=0)
            httpd.handle_error = lambda *args, **kwargs: None
            port = int(httpd.server_address[1])
            thread = threading.Thread(target=httpd.serve_forever,
                                      kwargs={"poll_interval": 0.05}, daemon=True)
            thread.start()
            lan = lan_access.LanAccess(enabled=False, pin="654321", clock=time.time)
            sessions = p2p_host.P2PSessionManager(lan=lan)
            proxy = p2p_host.P2PProxy(sessions, upstream_port=port)
            # 未解锁时 POST /api/trash 也是 401 auth_required
            with self.assertRaises(p2p_host.ProxyDenied) as ctx:
                proxy.fetch_bytes("c1", "POST", "/api/trash",
                                  body=json.dumps({"ids": [id_a]}).encode())
            self.assertEqual(ctx.exception.status, 401)
            self.assertTrue(sessions.authenticate("c1", "654321")["ok"])
            # 非法请求体 400 且不改动图库
            with self.assertRaises(p2p_host.ProxyDenied) as ctx:
                proxy.fetch_bytes("c1", "POST", "/api/trash", body=b"{}")
            self.assertEqual(ctx.exception.status, 400)
            self.assertEqual(state.counts()["total"], 2)
            # 合法 POST /api/trash 真实把 a.jpg 移入回收站
            status, _headers, raw = proxy.fetch_bytes(
                "c1", "POST", "/api/trash",
                body=json.dumps({"ids": [id_a]}).encode("utf-8"))
            data = json.loads(raw.decode("utf-8"))
            self.assertEqual(status, 200, data)
            self.assertTrue(data["ok"], data)
            self.assertEqual(len(data.get("trashed") or []), 1, data)
            self.assertEqual(state.counts()["total"], 1)
            trash_dir = lib / ".photo-sorter-trash"
            self.assertTrue((trash_dir / "index.json").is_file())
            stored = [p for p in (trash_dir / "files").iterdir() if p.is_file()]
            self.assertEqual(len(stored), 1)
            self.assertFalse((lib / "a.jpg").exists())
            self.assertTrue((lib / "b.jpg").is_file())
            # 依然严格拒绝清空/还原/移动/复制/批量保存/设置/高危接口
            for method, path, body in (
                    ("POST", "/api/trash/empty", b'{"confirm":true}'),
                    ("POST", "/api/trash/restore", json.dumps({"ids": [id_a]}).encode()),
                    ("POST", "/api/move", json.dumps({"ids": [id_b], "target": "x"}).encode()),
                    ("POST", "/api/copy", json.dumps({"ids": [id_b], "target": "x"}).encode()),
                    ("POST", "/api/categories", b'{"categories":[]}'),
                    ("POST", "/api/category/add", b'{"name":"x","hotkey":"2"}'),
                    ("POST", "/api/category/delete", b'{"slot":"1"}'),
                    ("POST", "/api/dir/delete", b'{"rel":"x"}'),
                    ("POST", "/api/feed", b'{"paths":["C:/x"]}'),
                    ("POST", "/api/shortcuts", b"{}"),
                    ("POST", "/api/library", b'{"path":"C:/"}'),
                    ("POST", "/api/categories/rename", b'{"slot":"1","name":"y"}'),
                    ("POST", "/api/settings", b'{"retention_days":7}')):
                with self.assertRaises(p2p_host.ProxyDenied) as ctx:
                    proxy.fetch_bytes("c1", method, path, body=body)
                self.assertEqual(ctx.exception.status, 403, (method, path))
                self.assertEqual(ctx.exception.error, "readonly_mode", (method, path))
            self.assertEqual(state.counts()["total"], 1)
            self.assertEqual(len([p for p in (trash_dir / "files").iterdir() if p.is_file()]), 1)
        finally:
            if httpd is not None:
                httpd.shutdown()
                httpd.server_close()
            if thread is not None:
                thread.join(timeout=3)
            shutil.rmtree(tmp, ignore_errors=True)

    def test_proxy_mobile_actions_quick_buttons_and_high_risk_matrix(self):
        """P2P 已鉴权白名单：动作快捷键/批量/撤回/加分类/快捷按钮放行，高危操作 403 且无副作用。"""
        tmp = Path(tempfile.mkdtemp(prefix="photo-p2p-actions-"))
        httpd = None
        thread = None
        try:
            home = tmp / "home"
            lib = tmp / "lib"
            lib.mkdir()
            paths.ensure_app_dirs(home)
            for name in ("a.jpg", "b.png", "c.webp"):
                (lib / name).write_bytes(b"\x89PNG\r\n\x1a\n" + name.encode() * 3)
            state = server.AppState(paths.config_file(home), home,
                                    log=lambda _m: None, load_last=False)
            state.open_library(str(lib))
            state.save_categories([
                {"name": "人物", "folder": "人物", "hotkey": "1"},
                {"name": "删除", "folder": config_mod.ACTION_TRASH, "hotkey": "2"},
                {"name": "不分类", "folder": config_mod.ACTION_SKIP, "hotkey": "3"},
            ])
            ids = {p.rel: p.to_dict()["id"] for p in state.photos}
            httpd = server.make_server(state, port=0)
            httpd.handle_error = lambda *args, **kwargs: None
            port = int(httpd.server_address[1])
            thread = threading.Thread(target=httpd.serve_forever,
                                      kwargs={"poll_interval": 0.05}, daemon=True)
            thread.start()
            lan = lan_access.LanAccess(enabled=False, pin="654321", clock=time.time)
            sessions = p2p_host.P2PSessionManager(lan=lan)
            proxy = p2p_host.P2PProxy(sessions, upstream_port=port)

            def call(method, path, body=None):
                status, _headers, raw = proxy.fetch_bytes(
                    "c1", method, path,
                    body=None if body is None else json.dumps(body).encode("utf-8"))
                return status, json.loads(raw.decode("utf-8") or "{}")

            # 未鉴权：所有白名单写接口（以及高危接口）一律 401 auth_required，不触达上游
            for writable in sorted(p2p_host.MOBILE_WRITE_PATHS):
                with self.assertRaises(p2p_host.ProxyDenied) as ctx:
                    proxy.fetch_bytes("c1", "POST", writable, body=b"{}")
                self.assertEqual(ctx.exception.status, 401, writable)
                self.assertEqual(ctx.exception.error, "auth_required", writable)
            with self.assertRaises(p2p_host.ProxyDenied) as ctx:
                proxy.fetch_bytes("c1", "POST", "/api/settings", body=b"{}")
            self.assertEqual(ctx.exception.status, 401)
            self.assertTrue(sessions.authenticate("c1", "654321")["ok"])

            # 高危操作矩阵：已鉴权也严格 403 readonly_mode，且不产生任何副作用
            cfg_before = paths.config_file(home).read_text(encoding="utf-8")
            high_risk = (
                ("/api/trash/empty", {"confirm": True}),
                ("/api/trash/restore", {"ids": ["x"]}),
                ("/api/trash/cleanup", {"confirm": True}),
                ("/api/settings", {"retention_days": 1}),
                ("/api/library", {"path": str(tmp)}),
                ("/api/category/delete", {"slot": "1"}),
                ("/api/category/rename", {"slot": "1", "name": "改"}),
                ("/api/category/add", {"name": "私加"}),
                ("/api/categories", {"categories": []}),
                ("/api/dir/delete", {"rel": "人物"}),
                ("/api/feed", {"paths": [str(tmp)]}),
                ("/api/shortcuts", {}),
                ("/api/subalbum/add", {"parent": "人物", "name": "子"}),
                ("/api/slot/remove", {"slot": "1"}),
                ("/api/refresh", {}),
                ("/api/p2p/start", {"bridge_url": "http://127.0.0.1:9"}),
                ("/api/p2p/reset-code", {}),
            )
            for path, payload in high_risk:
                with self.assertRaises(p2p_host.ProxyDenied) as ctx:
                    proxy.fetch_bytes("c1", "POST", path,
                                      body=json.dumps(payload).encode("utf-8"))
                self.assertEqual(ctx.exception.status, 403, path)
                self.assertEqual(ctx.exception.error, "readonly_mode", path)
            self.assertEqual(state.counts()["total"], 3)
            self.assertEqual([c["folder"] for c in state.categories],
                             ["人物", config_mod.ACTION_TRASH, config_mod.ACTION_SKIP])
            self.assertEqual(state.config.retention_days, 14)
            self.assertEqual(paths.config_file(home).read_text(encoding="utf-8"), cfg_before)

            # 收藏（新增白名单）：已鉴权 P2P 放行，副本进收藏夹原图保留；/api/undo 只删副本
            status, data = call("POST", "/api/favorite", {"ids": [ids["b.png"]]})
            self.assertEqual(status, 200, data)
            self.assertEqual(len(data.get("copied") or []), 1, data)
            self.assertTrue((lib / "b.png").is_file())
            self.assertTrue((lib / "收藏夹" / "b.png").is_file())
            status, undo = call("POST", "/api/undo", {})
            self.assertEqual(status, 200, undo)
            self.assertEqual(undo.get("undone"), "copy_batch")
            self.assertFalse((lib / "收藏夹" / "b.png").exists())
            self.assertTrue((lib / "b.png").is_file())

            # Item 115：__action:skip 已恢复——只跳过，不移动文件、不压撤回栈，并记录断点
            status, data = call("POST", "/api/classify", {"id": ids["a.jpg"], "hotkey": "3"})
            self.assertEqual(status, 200, data)
            self.assertEqual(data.get("action"), config_mod.ACTION_SKIP)
            status, data = call("POST", "/api/classify",
                                {"id": ids["b.png"], "target": config_mod.ACTION_SKIP})
            self.assertEqual(status, 200, data)
            self.assertEqual(data.get("action"), config_mod.ACTION_SKIP)
            status, data = call("POST", "/api/classify-batch",
                                {"ids": [ids["a.jpg"], ids["b.png"]],
                                 "target": config_mod.ACTION_SKIP})
            self.assertEqual(status, 200, data)
            self.assertEqual(data.get("action"), config_mod.ACTION_SKIP)
            self.assertEqual(state.undo.depth(), 0)
            self.assertTrue((lib / "a.jpg").is_file() and (lib / "b.png").is_file())

            # 普通归类 + /api/undo（空请求体也接受）
            status, data = call("POST", "/api/classify",
                                {"id": ids["a.jpg"], "hotkey": "1", "mode": "move"})
            self.assertEqual(status, 200, data)
            self.assertTrue((lib / "人物" / "a.jpg").is_file())
            self.assertFalse((lib / "a.jpg").exists())
            status, data = call("POST", "/api/undo", None)
            self.assertEqual(status, 200, data)
            self.assertTrue((lib / "a.jpg").is_file())
            self.assertEqual(state.undo.depth(), 0)

            # 新增分类（保留动作槽位）+ 手机 5 按钮持久化 + /api/state 回显
            status, data = call("POST", "/api/categories/add", {"name": "风景", "hotkey": "4"})
            self.assertEqual(status, 200, data)
            self.assertIn("风景", [c["name"] for c in state.categories])
            self.assertEqual([c["folder"] for c in state.categories][:2],
                             ["人物", config_mod.ACTION_TRASH])
            status, data = call("POST", "/api/mobile/quick-buttons", {
                "mobile_quick_buttons": [
                    {"target": "人物", "label": "人物"},
                    {"target": "风景", "label": "风景"},
                    {"target": config_mod.ACTION_TRASH, "label": "删除"},
                    {"target": config_mod.ACTION_SKIP, "label": "跳过"},
                    {"target": "人物", "label": "人物2"},
                ]})
            self.assertEqual(status, 200, data)
            self.assertTrue(data["ok"])
            self.assertEqual(len(data["mobile_quick_buttons"]), 5)
            self.assertEqual(data["mobile_quick_buttons"][3]["target"],
                             config_mod.ACTION_SKIP)
            persisted = json.loads(paths.config_file(home).read_text(encoding="utf-8"))
            self.assertEqual(persisted["mobile_quick_buttons"][2]["target"],
                             config_mod.ACTION_TRASH)
            self.assertEqual(persisted["mobile_quick_buttons"][3]["target"],
                             config_mod.ACTION_SKIP)
            status, state_data = call("GET", "/api/state")
            self.assertEqual(status, 200)
            self.assertEqual(len(state_data["mobile_quick_buttons"]), 5)
            # 超 5 个由服务端 400 校验拒绝；代理层非法 JSON 400 不触达上游
            status, data = call("POST", "/api/mobile/quick-buttons", {
                "mobile_quick_buttons":
                    [{"target": "人物", "label": "x"}] * 6})
            self.assertEqual(status, 400, data)
            self.assertFalse(data["ok"])

            # __action:trash（快捷键）→ 进回收站且可 /api/undo 撤回
            status, data = call("POST", "/api/classify", {"id": ids["c.webp"], "hotkey": "2"})
            self.assertEqual(status, 200, data)
            self.assertEqual(data.get("action"), config_mod.ACTION_TRASH)
            self.assertEqual(len(data.get("trashed") or []), 1)
            self.assertFalse((lib / "c.webp").exists())
            self.assertTrue((lib / ".photo-sorter-trash" / "index.json").is_file())
            self.assertEqual(state.undo.depth(), 1)
            status, data = call("POST", "/api/undo", {})
            self.assertEqual(status, 200, data)
            self.assertEqual(data.get("undone"), "trash")
            self.assertTrue((lib / "c.webp").is_file())
            self.assertEqual(state.undo.depth(), 0)

            # 批量归类（/api/classify-batch 别名）与批量删除动作 + 撤回
            status, data = call("POST", "/api/classify-batch", {
                "ids": [ids["a.jpg"], ids["b.png"]], "hotkey": "1", "mode": "move"})
            self.assertEqual(status, 200, data)
            self.assertEqual(len(data.get("moved") or []), 2)
            self.assertEqual(state.undo.depth(), 1)
            status, data = call("POST", "/api/undo", {})
            self.assertEqual(status, 200, data)
            self.assertTrue((lib / "a.jpg").is_file() and (lib / "b.png").is_file())
            self.assertEqual(state.undo.depth(), 0)
            status, data = call("POST", "/api/classify/batch", {
                "ids": [ids["a.jpg"], ids["b.png"]], "target": config_mod.ACTION_TRASH})
            self.assertEqual(status, 200, data)
            self.assertEqual(data.get("action"), config_mod.ACTION_TRASH)
            self.assertEqual(len(data.get("trashed") or []), 2)
            self.assertFalse((lib / "a.jpg").exists())
            self.assertFalse((lib / "b.png").exists())
            status, data = call("POST", "/api/undo", {})
            self.assertEqual(status, 200, data)
            self.assertTrue((lib / "a.jpg").is_file() and (lib / "b.png").is_file())
        finally:
            if httpd is not None:
                httpd.shutdown()
                httpd.server_close()
            if thread is not None:
                thread.join(timeout=3)
            shutil.rmtree(tmp, ignore_errors=True)

    def test_host_status_payload_has_pairing_pin_sessions_and_no_secret(self):
        host = p2p_host.P2PHost(9012, "http://127.0.0.1:9", pin="654321",
                                launch_browser=False)
        status = host.status_payload()
        self.assertTrue(status["readonly"])
        self.assertEqual(status["pin"], "654321")
        self.assertEqual(status["sessions"], 0)
        self.assertEqual(status["chunk_size"], 16 * 1024)
        self.assertNotIn("host_secret", status)
        self.assertFalse(host.host_config_payload()["ok"])
        host.start()          # 桥接不可达也不抛异常（记录 last_error），不启动浏览器
        self.assertFalse(host.status_payload()["reachable"])
        self.assertTrue(host.status_payload()["last_error"])
        host.stop()


# --------------------------------------------------------------------------- TURN 透传 / APK 直连 CORS / 入口页
class P2PHostTurnPassthroughTests(unittest.TestCase):
    def test_host_register_and_refresh_passthrough_turn_ice_servers(self):
        tmp = Path(tempfile.mkdtemp(prefix="p2p-turn-pass-"))
        now = [3000.0]
        turn_secret = "very-secret-turn-key"
        turn_urls = ["turn:203.0.113.10:3478?transport=udp"]
        store = bridge_server.BridgeStore(
            ttl=120, clock=lambda: now[0], stun_urls=("stun:stun.local:3478",),
            turn_urls=turn_urls, turn_secret=turn_secret)
        bhttpd = bridge_server.make_bridge_server("127.0.0.1", 0, store=store)
        bport = int(bhttpd.server_address[1])
        thread = threading.Thread(target=bhttpd.serve_forever,
                                  kwargs={"poll_interval": 0.05}, daemon=True)
        thread.start()
        host = None
        try:
            host = p2p_host.P2PHost(
                9876, "http://127.0.0.1:%d" % bport, pin="135790",
                launch_browser=False, ttl=120, heartbeat_interval=9999)
            reg = host.register()
            self.assertTrue(reg["ok"], reg)
            self.assertEqual(len(host.ice_servers), 2)
            turn1 = host.ice_servers[1]
            self.assertEqual(turn1["urls"], turn_urls)
            expire1 = int(now[0]) + 120
            self.assertEqual(turn1["username"], "%d:%s" % (expire1, host.code))
            expected1 = base64.b64encode(hmac.new(
                turn_secret.encode(), turn1["username"].encode(), hashlib.sha1).digest()).decode("ascii")
            self.assertEqual(turn1["credential"], expected1)
            cfg1 = host.get_host_config()
            self.assertEqual(cfg1["ice_servers"], host.host_config_payload()["ice_servers"])
            self.assertEqual(cfg1["ice_servers"][1]["username"], turn1["username"])
            self.assertNotIn(turn_secret, json.dumps(cfg1))
            status = host.status_payload()
            self.assertNotIn(turn_secret, json.dumps(status))
            self.assertNotIn(turn1["credential"], json.dumps(status))

            # refresh 后同步拿到新的临时 TURN 凭据
            now[0] += 15.0
            ref = host.refresh()
            self.assertTrue(ref["ok"], ref)
            turn2 = host.ice_servers[1]
            expire2 = int(now[0]) + 120
            self.assertEqual(turn2["username"], "%d:%s" % (expire2, host.code))
            self.assertNotEqual(turn2["username"], turn1["username"])
            expected2 = base64.b64encode(hmac.new(
                turn_secret.encode(), turn2["username"].encode(), hashlib.sha1).digest()).decode("ascii")
            self.assertEqual(turn2["credential"], expected2)
            cfg2 = host.host_config_payload()
            self.assertEqual(cfg2["ice_servers"][1]["username"], turn2["username"])
            self.assertEqual(cfg2["ice_servers"][1]["credential"], expected2)
            self.assertNotIn(turn_secret, json.dumps(cfg2))
            self.assertNotIn(turn_secret, json.dumps(ref))
        finally:
            if host is not None:
                host.stop()
            bhttpd.shutdown()
            bhttpd.server_close()
            thread.join(timeout=3)
            shutil.rmtree(tmp, ignore_errors=True)


class LanApkDirectCorsTests(unittest.TestCase, HttpMixin):
    def setUp(self):
        self.tmp = Path(tempfile.mkdtemp(prefix="photo-lan-apk-"))
        home = self.tmp / "home"
        lib = self.tmp / "lib"
        lib.mkdir()
        paths.ensure_app_dirs(home)
        for name in ("a.jpg", "b.jpg"):
            (lib / name).write_bytes(b"\x89PNG\r\n\x1a\n" + name.encode() * 4)
        self.state = server.AppState(paths.config_file(home), home,
                                     log=lambda _m: None, load_last=False)
        self.state.open_library(str(lib))
        self.lib = lib
        self.lan = lan_access.LanAccess(
            enabled=True, pin="135790", secret="k" * 32,
            loopback_trusted=False, candidate_ips=["127.0.0.1"],
            hostname="test-pc", max_attempts=5, attempt_window=60.0,
            session_ttl=3600)
        self.httpd = server.make_server(self.state, port=0, lan=self.lan)
        self.httpd.handle_error = lambda *a, **k: None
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

    def test_apk_origin_cors_preflight_and_bearer_direct_flow(self):
        apk = lan_access.APK_ORIGIN
        # 非法 Origin 预检被拒且无 CORS 头
        status, hs, _raw = self.request(
            "OPTIONS", "/api/state",
            headers={"Origin": "https://evil.example",
                     "Access-Control-Request-Method": "GET"})
        self.assertEqual(status, 403)
        self.assertNotIn("access-control-allow-origin", hs)

        # APK Origin 预检 /api/lan/auth：204 + 完整 CORS 头
        status, hs, _raw = self.request(
            "OPTIONS", "/api/lan/auth",
            headers={"Origin": apk, "Access-Control-Request-Method": "POST",
                     "Access-Control-Request-Headers": "content-type, x-photosorter"})
        self.assertEqual(status, 204)
        self.assertEqual(hs.get("access-control-allow-origin"), apk)
        self.assertIn("POST", hs.get("access-control-allow-methods", ""))
        allow_headers = hs.get("access-control-allow-headers", "").lower()
        for name in ("content-type", "authorization", "x-photosorter", "range"):
            self.assertIn(name, allow_headers)
        expose = hs.get("access-control-expose-headers", "").lower()
        self.assertIn("content-range", expose)
        self.assertIn("content-length", expose)
        self.assertIn("accept-ranges", expose)
        # APK Origin 预检 GET /api/state（带 Authorization/Range）
        status, hs, _raw = self.request(
            "OPTIONS", "/api/state",
            headers={"Origin": apk, "Access-Control-Request-Method": "GET",
                     "Access-Control-Request-Headers": "authorization, range"})
        self.assertEqual(status, 204)
        self.assertEqual(hs.get("access-control-allow-origin"), apk)

        # 未带 token 的 /api/health 探测：200 极简健康 + CORS
        status, hs, health = self.get_json("/api/health", headers={"Origin": apk})
        self.assertEqual(status, 200)
        self.assertEqual(hs.get("access-control-allow-origin"), apk)
        self.assertTrue(health.get("ok"))
        self.assertTrue(health.get("auth_required"))
        self.assertNotIn("pid", health)

        # 用 PIN 换 Bearer Token（APK Origin 跨源 POST）
        status, hs, raw = self.request(
            "POST", "/api/lan/auth", {"pin": "135790"},
            headers={"Origin": apk, "Content-Type": "application/json"})
        self.assertEqual(status, 200, raw)
        self.assertEqual(hs.get("access-control-allow-origin"), apk)
        token = json.loads(raw.decode("utf-8"))["token"]
        self.assertTrue(token)
        # 非法 Origin 登录被拒
        status, _hs, _raw = self.request(
            "POST", "/api/lan/auth", {"pin": "135790"},
            headers={"Origin": "https://evil.example", "Content-Type": "application/json"})
        self.assertEqual(status, 403)

        # 带 Bearer 跨源 GET /api/state（直连适配器核心读路径）
        status, hs, st = self.get_json(
            "/api/state", headers={"Origin": apk, "Authorization": "Bearer " + token})
        self.assertEqual(status, 200)
        self.assertEqual(hs.get("access-control-allow-origin"), apk)
        self.assertEqual(st["counts"]["total"], 2)
        self.assertEqual(st["root"], str(self.lib.resolve()))
        # 无 Bearer 跨源 GET 受保护接口仍 401
        status, _hs, _data = self.get_json("/api/state", headers={"Origin": apk})
        self.assertEqual(status, 401)

        # 带 Bearer 跨源 Range 读取 /api/file（视频/图片 Range 拖动）
        photo_by_rel = {p.to_dict()["rel"]: p.to_dict()["id"] for p in self.state.photos}
        id_a = photo_by_rel["a.jpg"]
        id_b = photo_by_rel["b.jpg"]
        status, hs, raw = self.request(
            "GET", "/api/file?id=%s" % id_a,
            headers={"Origin": apk, "Authorization": "Bearer " + token,
                     "Range": "bytes=0-4"})
        self.assertEqual(status, 206, raw)
        self.assertEqual(hs.get("access-control-allow-origin"), apk)
        self.assertEqual(hs.get("content-range"), "bytes 0-4/%d" % (self.lib / "a.jpg").stat().st_size)
        self.assertEqual(len(raw), 5)

        # 无 Bearer 跨源 POST /api/trash -> 403（不是 401/200），且不删文件
        status, _hs, raw = self.request(
            "POST", "/api/trash", {"ids": [id_a]},
            headers={"Origin": apk, "X-PhotoSorter": "1",
                     "Content-Type": "application/json"})
        self.assertEqual(status, 403, raw)
        self.assertEqual(self.state.counts()["total"], 2)

        # 有效 Bearer + X-PhotoSorter 跨源 POST /api/trash -> 200 真实移入回收站
        status, hs, raw = self.request(
            "POST", "/api/trash", {"ids": [id_a]},
            headers={"Origin": apk, "Authorization": "Bearer " + token,
                     "X-PhotoSorter": "1", "Content-Type": "application/json"})
        self.assertEqual(status, 200, raw)
        self.assertEqual(hs.get("access-control-allow-origin"), apk)
        data = json.loads(raw.decode("utf-8"))
        self.assertTrue(data.get("ok"), data)
        self.assertEqual(self.state.counts()["total"], 1)
        self.assertFalse((self.lib / "a.jpg").exists())
        self.assertTrue((self.lib / ".photo-sorter-trash" / "index.json").is_file())

        # 有效 Bearer 跨源 POST /api/favorite（新增白名单）→ 200 进收藏夹、原图保留；undo 删副本
        status, hs, raw = self.request(
            "POST", "/api/favorite", {"ids": [id_b]},
            headers={"Origin": apk, "Authorization": "Bearer " + token,
                     "X-PhotoSorter": "1", "Content-Type": "application/json"})
        self.assertEqual(status, 200, raw)
        self.assertEqual(hs.get("access-control-allow-origin"), apk)
        fav_data = json.loads(raw.decode("utf-8"))
        self.assertTrue(fav_data.get("ok"), fav_data)
        self.assertEqual(len(fav_data.get("copied") or []), 1, fav_data)
        self.assertTrue((self.lib / "b.jpg").is_file())
        self.assertTrue((self.lib / "收藏夹" / "b.jpg").is_file())
        status, _hs, raw = self.request(
            "POST", "/api/undo", {},
            headers={"Origin": apk, "Authorization": "Bearer " + token,
                     "X-PhotoSorter": "1", "Content-Type": "application/json"})
        self.assertEqual(status, 200, raw)
        self.assertEqual(json.loads(raw.decode("utf-8")).get("undone"), "copy_batch")
        self.assertFalse((self.lib / "收藏夹" / "b.jpg").exists())
        self.assertTrue((self.lib / "b.jpg").is_file())

        # 即使带有效 Bearer，跨源高危写操作仍一律 403（只放行手机整理白名单）
        for path, payload in (
                ("/api/trash/empty", {"confirm": True}),
                ("/api/trash/restore", {"ids": [id_b]}),
                ("/api/trash/cleanup", {"confirm": True}),
                ("/api/settings", {"retention_days": 7}),
                ("/api/library", {"path": "C:/"}),
                ("/api/category/delete", {"slot": "1"}),
                ("/api/dir/delete", {"rel": "x"}),
                ("/api/feed", {"paths": ["C:/x"]}),
                ("/api/shortcuts", {}),
                ("/api/p2p/start", {"bridge_url": "http://127.0.0.1:9"}),
                ("/api/categories", {"categories": []})):
            status, _hs, raw = self.request(
                "POST", path, payload,
                headers={"Origin": apk, "Authorization": "Bearer " + token,
                         "X-PhotoSorter": "1", "Content-Type": "application/json"})
            self.assertEqual(status, 403, (path, raw))
        # 有效 Bearer + APK Origin 的 POST /api/trash 即使不带 X-PhotoSorter 也放行（Bearer 本身防 CSRF）
        status, hs, raw = self.request(
            "POST", "/api/trash", {"ids": [id_b]},
            headers={"Origin": apk, "Authorization": "Bearer " + token,
                     "Content-Type": "application/json"})
        self.assertEqual(status, 200, raw)
        self.assertEqual(hs.get("access-control-allow-origin"), apk)
        self.assertEqual(self.state.counts()["total"], 0)
        # 但同源请求仍必须带 X-PhotoSorter（不降低原有 CSRF 门槛）
        status, _hs, _raw = self.request(
            "POST", "/api/refresh", {},
            headers={"Content-Type": "application/json",
                     "Authorization": "Bearer " + token})
        self.assertEqual(status, 403)


    def test_mobile_authenticated_write_allowlist_vs_high_risk_matrix(self):
        """APK 跨源 Bearer 写闸门：已鉴权放行手机整理白名单，高危操作仍 403，未鉴权 401/403。"""
        apk = lan_access.APK_ORIGIN
        status, _hs, raw = self.request(
            "POST", "/api/lan/auth", {"pin": "135790"},
            headers={"Origin": apk, "Content-Type": "application/json"})
        self.assertEqual(status, 200, raw)
        token = json.loads(raw.decode("utf-8"))["token"]
        photo_by_rel = {p.to_dict()["rel"]: p.to_dict()["id"] for p in self.state.photos}
        id_a = photo_by_rel["a.jpg"]
        id_b = photo_by_rel["b.jpg"]
        auth = {"Origin": apk, "Authorization": "Bearer " + token}
        auth_x = dict(auth, **{"X-PhotoSorter": "1"})

        def post(path, payload, headers=None):
            h = dict(auth if headers is None else headers)
            if payload is not None:
                h.setdefault("Content-Type", "application/json")
            status, hs, raw = self.request("POST", path, payload, headers=h)
            try:
                data = json.loads(raw.decode("utf-8") or "{}")
            except Exception:                                   # noqa: BLE001
                data = {}
            return status, data

        # 同源 LAN 未鉴权：白名单写接口也仍一律 401 auth_required
        same = {"X-PhotoSorter": "1",
                "Origin": "http://127.0.0.1:%d" % self.port}
        for path in sorted(p2p_host.MOBILE_WRITE_PATHS):
            status, _hs, raw = self.request("POST", path, {"x": 1}, headers=same)
            self.assertEqual(status, 401, path)
            self.assertTrue(json.loads(raw.decode("utf-8") or "{}").get("auth_required"),
                            path)
        # APK 跨源无 Bearer：全部 403（跨站写闸门，不降级、不改状态）
        for path in sorted(p2p_host.MOBILE_WRITE_PATHS):
            status, _hs, raw = self.request(
                "POST", path, {"x": 1},
                headers={"Origin": apk, "X-PhotoSorter": "1",
                         "Content-Type": "application/json"})
            self.assertEqual(status, 403, (path, raw))

        # 有效 Bearer + APK Origin（不带 X-PhotoSorter 也放行，Bearer 本身防 CSRF）
        status, data = post("/api/categories/add", {"name": "人物", "hotkey": "1"})
        self.assertEqual(status, 200, data)
        self.assertTrue(data["ok"])
        self.assertIn("人物", [c["name"] for c in self.state.categories])

        status, data = post("/api/mobile/quick-buttons", {
            "mobile_quick_buttons": [
                {"target": "人物", "label": "人物"},
                {"target": config_mod.ACTION_TRASH, "label": "删除"},
                {"target": config_mod.ACTION_SKIP, "label": "跳过"},
            ]})
        self.assertEqual(status, 200, data)
        self.assertTrue(data["ok"])
        self.assertEqual(len(data["mobile_quick_buttons"]), 3)
        self.assertEqual(data["mobile_quick_buttons"][1]["target"],
                         config_mod.ACTION_TRASH)
        self.assertEqual(data["mobile_quick_buttons"][2]["target"],
                         config_mod.ACTION_SKIP)

        # 动作快捷键（Item 115：__action:skip 已恢复为合法动作目标并保留）
        self.state.save_categories([
            {"name": "人物", "folder": "人物", "hotkey": "1"},
            {"name": "删除", "folder": config_mod.ACTION_TRASH, "hotkey": "2"},
            {"name": "不分类", "folder": config_mod.ACTION_SKIP, "hotkey": "3"},
        ])
        self.assertEqual([c["folder"] for c in self.state.categories],
                         ["人物", config_mod.ACTION_TRASH, config_mod.ACTION_SKIP])
        # Item 115：快捷键 3 = 跳过（不移动文件，只记断点）
        status, data = post("/api/classify", {"id": id_a, "hotkey": "3"})
        self.assertEqual(status, 200, data)
        self.assertEqual(data.get("action"), config_mod.ACTION_SKIP)
        self.assertTrue((self.lib / "a.jpg").is_file())
        status, data = post("/api/classify", {"id": id_a, "hotkey": "2"})
        self.assertEqual(status, 200, data)
        self.assertEqual(data.get("action"), config_mod.ACTION_TRASH)
        self.assertEqual(len(data.get("trashed") or []), 1)
        self.assertFalse((self.lib / "a.jpg").exists())
        status, data = post("/api/undo", {})
        self.assertEqual(status, 200, data)
        self.assertTrue((self.lib / "a.jpg").is_file())
        # 批量别名 + 撤销
        status, data = post("/api/classify-batch", {"ids": [id_b], "hotkey": "1"})
        self.assertEqual(status, 200, data)
        self.assertTrue((self.lib / "人物" / "b.jpg").is_file())
        status, data = post("/api/undo", {})
        self.assertEqual(status, 200, data)
        self.assertTrue((self.lib / "b.jpg").is_file())
        # 普通删除接口 + 撤销
        status, data = post("/api/trash", {"ids": [id_a]})
        self.assertEqual(status, 200, data)
        self.assertEqual(len(data.get("trashed") or []), 1)
        status, data = post("/api/undo", {})
        self.assertEqual(status, 200, data)
        self.assertTrue((self.lib / "a.jpg").is_file())
        # 收藏（新增白名单）：APK 跨源 Bearer 即使不带 X-PhotoSorter 也放行（Bearer 本身防 CSRF），可撤回
        status, data = post("/api/favorite", {"ids": [id_a]})
        self.assertEqual(status, 200, data)
        self.assertTrue(data.get("ok"), data)
        self.assertEqual(len(data.get("copied") or []), 1, data)
        self.assertTrue((self.lib / "a.jpg").is_file())
        self.assertTrue((self.lib / "收藏夹" / "a.jpg").is_file())
        status, data = post("/api/undo", {})
        self.assertEqual(status, 200, data)
        self.assertEqual(data.get("undone"), "copy_batch")
        self.assertFalse((self.lib / "收藏夹" / "a.jpg").exists())
        self.assertTrue((self.lib / "a.jpg").is_file())
        # 手机快捷按钮上限校验（>5 → 400）
        status, data = post("/api/mobile/quick-buttons", {
            "mobile_quick_buttons": [{"target": "人物", "label": "x"}] * 6})
        self.assertEqual(status, 400, data)
        self.assertFalse(data["ok"])
        # /api/state 返回 mobile_quick_buttons
        status, _hs, st = self.get_json("/api/state", headers=auth)
        self.assertEqual(status, 200)
        self.assertEqual(len(st["mobile_quick_buttons"]), 3)

        # 高危操作：即使带有效 Bearer + APK Origin + X-PhotoSorter 也一律 403，无副作用
        cfg_before = paths.config_file(self.state.app_home).read_text(encoding="utf-8")
        high_risk = (
            ("/api/trash/empty", {"confirm": True}),
            ("/api/trash/restore", {"ids": ["x"]}),
            ("/api/trash/cleanup", {"confirm": True}),
            ("/api/settings", {"retention_days": 1}),
            ("/api/library", {"path": str(self.tmp)}),
            ("/api/category/delete", {"slot": "1"}),
            ("/api/category/rename", {"slot": "1", "name": "改"}),
            ("/api/category/add", {"name": "私加"}),
            ("/api/categories", {"categories": []}),
            ("/api/dir/delete", {"rel": "人物"}),
            ("/api/dir/classify", {"rels": ["人物"], "target": "人物"}),
            ("/api/feed", {"paths": [str(self.tmp)]}),
            ("/api/shortcuts", {}),
            ("/api/subalbum/add", {"parent": "人物", "name": "子"}),
            ("/api/slot/remove", {"slot": "1"}),
            ("/api/refresh", {}),
            ("/api/p2p/auth", {"client_id": "x", "pin": "135790"}),
            ("/api/p2p/proxy", {}),
            ("/api/p2p/start", {"bridge_url": "http://127.0.0.1:9"}),
            ("/api/p2p/reset-code", {}),
            ("/api/lan/bridge/register", {}),
        )
        for path, payload in high_risk:
            status, data = post(path, payload, headers=auth_x)
            self.assertEqual(status, 403, (path, data))
        self.assertEqual(self.state.counts()["total"], 2)
        self.assertEqual([c["name"] for c in self.state.categories],
                         ["人物", "删除", "不分类"])
        self.assertEqual(self.state.config.retention_days, 14)
        self.assertEqual(paths.config_file(self.state.app_home).read_text(encoding="utf-8"),
                         cfg_before)
        # 伪造 Bearer 的跨源白名单写仍 403，不改文件
        status, _hs, raw = self.request(
            "POST", "/api/classify", {"id": id_b, "hotkey": "1"},
            headers={"Origin": apk, "Authorization": "Bearer bad",
                     "X-PhotoSorter": "1", "Content-Type": "application/json"})
        self.assertEqual(status, 403, raw)
        self.assertTrue((self.lib / "b.jpg").is_file())

    def test_unauthenticated_post_with_small_body_stable_401_json_no_rst(self):
        """P2 回归：401/403 早拒前有界排空小请求体，连续 10 次带 body 的未鉴权 POST
        必须稳定收到 401 JSON（不能出现 ConnectionAbortedError WinError 10053 / RST）。"""
        same_origin = {
            "X-PhotoSorter": "1",
            "Origin": "http://127.0.0.1:%d" % self.port,
            "Content-Type": "application/json",
        }
        for i in range(10):
            payload = {"name": "分类" + ("x" * 240) + str(i), "parent": "", "hotkey": str(i)}
            try:
                status, _hs, raw = self.request(
                    "POST", "/api/categories/add", payload, headers=same_origin)
            except OSError as exc:                          # 含 WinError 10053 / RemoteDisconnected
                self.fail("第 %d/10 次未鉴权 POST 出现连接异常（WinError 10053/RST）：%r"
                          % (i + 1, exc))
            self.assertEqual(status, 401, raw)
            data = json.loads(raw.decode("utf-8") or "{}")
            self.assertFalse(data.get("ok"))
            self.assertTrue(data.get("auth_required"), data)
        # 403 早拒（跨站 Origin 无有效 Bearer）同样必须稳定拿到 JSON，不 RST
        apk = lan_access.APK_ORIGIN
        cross_origin = {"X-PhotoSorter": "1", "Origin": apk,
                        "Content-Type": "application/json"}
        for i in range(10):
            payload = {"buttons": [{"key": "1", "target": "x" * 256}], "seq": i}
            try:
                status, _hs, raw = self.request(
                    "POST", "/api/mobile/quick-buttons", payload, headers=cross_origin)
            except OSError as exc:                          # 含 WinError 10053 / RemoteDisconnected
                self.fail("第 %d/10 次跨站 403 POST 出现连接异常（WinError 10053/RST）：%r"
                          % (i + 1, exc))
            self.assertEqual(status, 403, raw)
            data = json.loads(raw.decode("utf-8") or "{}")
            self.assertFalse(data.get("ok"))
        # 早拒不能产生任何副作用
        self.assertEqual(self.state.categories, [])
        self.assertEqual(self.state.config.mobile_quick_buttons, [])


class DefaultModeCorsDeniedTests(unittest.TestCase, HttpMixin):
    def setUp(self):
        self.tmp = Path(tempfile.mkdtemp(prefix="photo-default-cors-"))
        home = self.tmp / "home"
        lib = self.tmp / "lib"
        lib.mkdir()
        paths.ensure_app_dirs(home)
        (lib / "a.jpg").write_bytes(b"\x89PNG\r\n\x1a\n" + b"x" * 32)
        self.state = server.AppState(paths.config_file(home), home,
                                     log=lambda _m: None, load_last=False)
        self.state.open_library(str(lib))
        self.httpd = server.make_server(self.state, port=0)
        self.httpd.handle_error = lambda *a, **k: None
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

    def test_default_non_lan_mode_never_allows_cors_or_cross_origin_writes(self):
        apk = lan_access.APK_ORIGIN
        # 默认模式 OPTIONS 预检 403，无任何 CORS 头
        status, hs, _raw = self.request(
            "OPTIONS", "/api/state",
            headers={"Origin": apk, "Access-Control-Request-Method": "GET"})
        self.assertEqual(status, 403)
        self.assertNotIn("access-control-allow-origin", hs)
        # 普通 GET /api/health、/api/state 也不带 CORS 头
        status, hs, data = self.get_json("/api/health", headers={"Origin": apk})
        self.assertEqual(status, 200)
        self.assertNotIn("access-control-allow-origin", hs)
        status, hs, _st = self.get_json("/api/state", headers={"Origin": apk})
        self.assertEqual(status, 200)
        self.assertNotIn("access-control-allow-origin", hs)
        # 伪造 Bearer 的跨源 POST /api/trash 在默认模式仍 403（Origin 校验不降级）
        photo_id = self.state.photos[0].to_dict()["id"]
        status, hs, raw = self.request(
            "POST", "/api/trash", {"ids": [photo_id]},
            headers={"Origin": apk, "Authorization": "Bearer fake-token",
                     "X-PhotoSorter": "1", "Content-Type": "application/json"})
        self.assertEqual(status, 403, raw)
        self.assertNotIn("access-control-allow-origin", hs)
        self.assertEqual(self.state.counts()["total"], 1)
        # 默认模式 /api/lan/auth 仍未开启且无 CORS
        status, hs, _raw = self.request(
            "POST", "/api/lan/auth", {"pin": "135790"},
            headers={"Origin": apk, "Content-Type": "application/json"})
        self.assertEqual(status, 400)
        self.assertNotIn("access-control-allow-origin", hs)


class MobileEntryDefaultUrlTests(unittest.TestCase):
    def test_entry_default_does_not_force_p2p_and_checkbox_unchecked(self):
        html = (ROOT / "android" / "app" / "src" / "main" / "mobile-entry.html").read_text(
            encoding="utf-8")
        # 默认跳转不得强带 p2p=1；只有勾选「仅外网 P2P」才通过参数设置
        self.assertNotIn("p2p=1", html)
        self.assertNotIn("&p2p", html)
        self.assertIn("params.set('p2p', '1')", html)
        self.assertIn('<input type="checkbox" id="only-p2p">', html)
        self.assertIn("buildTargetUrl", html)
        self.assertNotIn('id="only-p2p" checked', html)


class Item113And114ContractTests(unittest.TestCase):
    """Item 113（旧版电脑端中文提示/取消收藏）+ Item 114（冷启动/首帧防闪）静态契约。"""

    LEGACY_MSG = "当前连接的电脑端版本较旧（暂不支持分类/收藏），请重新扫码连接新版电脑端或升级电脑端"

    def test_item113_legacy_allowed_writes_and_favorite_contract(self):
        mobile_src = (ROOT / "web" / "mobile.js").read_text(encoding="utf-8")
        p2p_src = (ROOT / "web" / "p2p_client.js").read_text(encoding="utf-8")
        app_src = (ROOT / "web" / "app.js").read_text(encoding="utf-8")
        self.assertIn(self.LEGACY_MSG, mobile_src)
        self.assertIn("allowed_writes", mobile_src)
        self.assertIn("allowedWritesInclude(writes, '/api/classify')", mobile_src)
        self.assertIn("allowedWritesInclude(writes, '/api/favorite')", mobile_src)
        self.assertIn("readonly_mode", mobile_src)
        self.assertIn("跨站请求被拒绝", mobile_src)
        self.assertIn("mobile-legacy-banner", mobile_src)
        self.assertIn("已在收藏夹中", mobile_src)
        self.assertNotIn("/api/unfavorite", mobile_src)
        self.assertIn("'/api/p2p/status'", p2p_src)
        self.assertIn("/api/p2p/status", p2p_host.READONLY_PATHS)
        self.assertIn(self.LEGACY_MSG, app_src)
        # 旧文案（分类/收藏仅在电脑端开放）已随 10 条写白名单同步更新
        self.assertNotIn("分类/收藏/清空回收站等写操作仅在电脑端开放", mobile_src)
        self.assertIn("分类（单张/批量）、收藏（复制到收藏夹）", mobile_src)
        # mobile_actions / allowed_writes 元数据补全 favorite
        tmp = Path(tempfile.mkdtemp(prefix="p2p-status-"))
        try:
            identity = lan_access.MobileIdentity(tmp).load_or_create()
            host = p2p_host.P2PHost(
                10001, "http://127.0.0.1:9", identity=identity,
                launch_browser=False, ttl=120, heartbeat_interval=9999)
            payload = host.status_payload()
            self.assertIn("POST /api/favorite", payload["allowed_writes"])
            self.assertIn("POST /api/classify", payload["allowed_writes"])
            self.assertEqual(len(payload["allowed_writes"]),
                             len(p2p_host.MOBILE_WRITE_PATHS))
            self.assertIn("favorite", payload["mobile_actions"])
            self.assertIn("classify_batch", payload["mobile_actions"])
        finally:
            shutil.rmtree(tmp, ignore_errors=True)

    def test_item114_android_theme_entry_boot_and_prerender_contract(self):
        themes = (ROOT / "android/app/src/main/res/values/themes.xml").read_text(
            encoding="utf-8")
        night = (ROOT / "android/app/src/main/res/values-night/themes.xml").read_text(
            encoding="utf-8")
        manifest = (ROOT / "android/app/src/main/AndroidManifest.xml").read_text(
            encoding="utf-8")
        main_java = (ROOT / "android/app/src/main/java/com/photosorter/mobile/MainActivity.java").read_text(
            encoding="utf-8")
        bridge_java = (ROOT / "android/app/src/main/java/com/photosorter/mobile/DownloadBridge.java").read_text(
            encoding="utf-8")
        entry = (ROOT / "android/app/src/main/mobile-entry.html").read_text(encoding="utf-8")
        index = (ROOT / "web/index.html").read_text(encoding="utf-8")
        app_src = (ROOT / "web/app.js").read_text(encoding="utf-8")
        mobile_src = (ROOT / "web/mobile.js").read_text(encoding="utf-8")
        mobile_css = (ROOT / "web/mobile.css").read_text(encoding="utf-8")

        # Android 主题 + Manifest
        self.assertIn('name="PhotoSorterTheme"', themes)
        self.assertIn('parent="android:Theme.Material.NoActionBar"', themes)
        self.assertIn("#F2F3F5", themes)
        self.assertIn('name="PhotoSorterTheme"', night)
        self.assertIn("#0A0A0C", night)
        self.assertIn('@style/PhotoSorterTheme', manifest)
        self.assertNotIn("Theme.Material.Light.NoActionBar", manifest)
        # MainActivity：读原生主题 pref / 系统 night / 状态栏导航栏明暗 / 已配对直载 index
        for token in ("photo_sorter_prefs", "ps_theme_mode", "UiModeManager",
                      "setApplicationNightMode", "MODE_NIGHT_AUTO", "MODE_NIGHT_YES",
                      "MODE_NIGHT_NO", "#0A0A0C", "#F2F3F5", "LIGHT_STATUS_BAR",
                      "LIGHT_NAVIGATION_BAR", "resolveInitialUrl", "loadUrl(resolveInitialUrl())",
                      "ps_apk_bridge_url", "ps_apk_code", "ps_p2p_pin:"):
            self.assertIn(token, main_java, token)
        self.assertIn("applyThemeMode", bridge_java)
        self.assertIn('"ps_theme_mode".equals(key)', bridge_java)
        # mobile-entry.html：深色首帧 + head 同步 autoResume（无 120ms 延迟）
        self.assertIn('content="light dark"', entry)
        self.assertIn("#0A0A0C", entry)
        self.assertIn("ps_theme_mode", entry)
        self.assertIn("data-autoresume", entry)
        self.assertIn("location.replace(target)", entry)
        self.assertNotIn("}, 120);", entry)
        self.assertNotIn("setTimeout(() => { connectWith(savedBridge, savedCode, savedPin); }, 120)", entry)
        # index.html：view-empty 默认 hidden + boot 连接中占位
        self.assertRegex(index, r'<section[^>]*id="view-empty"[^>]*\bhidden\b')
        self.assertIn('id="view-boot"', index)
        self.assertIn("连接中", index)
        # app.js：等 /api/state 返回后才 showCards/showEmpty；主题写原生 pref；轨道激活不重复赋 src
        self.assertIn("setPref(THEME_KEY, m)", app_src)
        self.assertIn("showBoot()", app_src)
        self.assertIn("syncPreviewTrack()", app_src)
        self.assertIn("syncSortTrack()", app_src)
        # mobile.js：深色主题、缩略图占位、FLIP 保持相关
        self.assertIn("findLoadedThumbUrl", mobile_src)
        self.assertIn("--ps-slide-placeholder", mobile_src)
        self.assertIn("has-placeholder", mobile_src)
        self.assertIn(".prerender-slide.is-loaded", mobile_css)
        self.assertIn(".prerender-slide img.has-placeholder", mobile_css)


# --------------------------------------------------------------------------- PIN fragment 规范回归
class PinFragmentRegressionTests(unittest.TestCase):
    def test_connect_redirect_uses_fragment_and_scrubs_it(self):
        mobile_src = (ROOT / "web" / "mobile.js").read_text(encoding="utf-8")
        p2p_src = (ROOT / "web" / "p2p_client.js").read_text(encoding="utf-8")
        # /connect 跳转 /app 不得把 pin 放 query string
        self.assertNotIn("&pin=", mobile_src)
        self.assertNotIn("?pin=", mobile_src)
        self.assertIn("#pin=", mobile_src)
        # p2p_client 只从 fragment 读取临时的 #pin=，读完立即 replaceState 清除；不读取 query pin
        self.assertNotIn("query.get('pin')", p2p_src)
        self.assertIn("consumePinFromFragment", p2p_src)
        self.assertIn("history.replaceState", p2p_src)


# --------------------------------------------------------------------------- 真实 msedge headless 端到端
def _make_e2e_library(tmp: Path):
    from PIL import Image, ImageDraw, ImageOps  # noqa: F401
    home = tmp / "home"
    lib = tmp / "图库"
    paths.ensure_app_dirs(home)
    lib.mkdir()
    (lib / "人物").mkdir()

    def save_img(path, color, when, size=(640, 480)):
        img = Image.new("RGB", size, color)
        draw = ImageDraw.Draw(img)
        draw.rectangle([40, 40, size[0] - 40, size[1] - 40], outline=(255, 255, 255), width=8)
        img.save(str(path), "JPEG", quality=82)
        ts = when
        os.utime(path, (ts, ts))

    save_img(lib / "日落.jpg", (220, 120, 60), 1777600000)
    save_img(lib / "海边.jpg", (40, 120, 200), 1777686400)
    shutil.copy2(ROOT / "tests" / "fixtures" / "sample.webm", lib / "小视频.webm")
    os.utime(lib / "小视频.webm", (1777772800, 1777772800))
    save_img(lib / "人物" / "人像.jpg", (120, 200, 120), 1777859200)
    # 大图：用于验证视频/大文件分片的取消（> 1MB，多片传输）
    noise = Image.effect_noise((900, 720), 90).convert("RGB")
    noise.save(str(lib / "大图.png"), "PNG")
    ts = 1777945600
    os.utime(lib / "大图.png", (ts, ts))

    state = server.AppState(paths.config_file(home), home,
                            log=lambda _m: None, load_last=False)
    state.open_library(str(lib))
    state.save_categories([{"name": "人物", "hotkey": "1"}])
    state.refresh()
    photos = [p.to_dict() for p in state.photos]
    by_rel = {p["rel"]: p for p in photos}
    cat = state.categories[0]
    if by_rel["人物/人像.jpg"]["rel"].startswith(cat["folder"]):
        pass
    else:
        state.classify(by_rel["人物/人像.jpg"]["id"], target=cat["folder"])
    state.favorite_photos([by_rel["日落.jpg"]["id"]])
    state.refresh()
    by_rel = {p.rel: p.to_dict() for p in state.photos}
    return state, home, lib, by_rel


class P2PWebRTCEndToEndTests(unittest.TestCase):
    def test_real_msedge_headless_webrtc_datachannel_readonly_loop(self):
        try:
            from playwright.sync_api import sync_playwright
        except Exception as exc:                                # noqa: BLE001
            raise unittest.SkipTest("缺少 Playwright：%s" % exc)
        edge = p2p_host.find_edge()
        if not edge:
            raise unittest.SkipTest("找不到 msedge.exe，无法跑真实 WebRTC 端到端")
        try:
            from PIL import Image  # noqa: F401
        except Exception as exc:                                # noqa: BLE001
            raise unittest.SkipTest("缺少 Pillow：%s" % exc)

        tmp = Path(tempfile.mkdtemp(prefix="photo-p2p-e2e-"))
        bridge_proc = None
        httpd = None
        state = None
        p2p = None
        pw = None
        browser = None
        try:
            state, home, lib, by_rel = _make_e2e_library(tmp)
            port = None
            httpd = server.make_server(state, port=0)
            httpd.handle_error = lambda *args, **kwargs: None   # 页面重载时浏览器断开 keep-alive 的噪声
            port = int(httpd.server_address[1])
            http_thread = threading.Thread(
                target=httpd.serve_forever, kwargs={"poll_interval": 0.05}, daemon=True)
            http_thread.start()

            # 真实独立进程 bridge_server.py（单文件标准库）
            bridge_port = free_port()
            env = dict(os.environ)
            env.update({
                "PYTHONIOENCODING": "utf-8",
                "BRIDGE_HOST": "127.0.0.1",
                "BRIDGE_PORT": str(bridge_port),
                "BRIDGE_TTL_SEC": "120",
                "BRIDGE_STUN_URLS": "",          # 本地闭环不需要外部 STUN，加速 ICE
            })
            bridge_proc = subprocess.Popen(
                [sys.executable, str(ROOT / "bridge_server.py")],
                cwd=str(ROOT), env=env,
                stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)

            def bridge_health():
                with urllib.request.urlopen(
                        "http://127.0.0.1:%d/bridge/health" % bridge_port, timeout=1.5) as r:
                    data = json.loads(r.read().decode("utf-8"))
                    return data if data.get("ok") else None
            wait_until(bridge_health, timeout=10, desc="bridge health")
            bridge_url = "http://127.0.0.1:%d" % bridge_port

            # PC 端 WebRTC 只读宿主（Python 注册房间 + 启动 msedge --headless 宿主页）
            p2p = p2p_host.P2PHost(
                port, bridge_url, pin="135790", app_home=home,
                candidates=["http://127.0.0.1:%d/" % port],
                heartbeat_interval=10, launch_browser=True)
            httpd.p2p_host = p2p
            p2p.start()
            status = wait_until(
                lambda: (lambda s: s if (s.get("code") and s.get("host_page_ready")) else None)(
                    p2p.status_payload()),
                timeout=25, interval=0.2, desc="PC 宿主页就绪")
            self.assertTrue(status["host_page_alive"], status)
            self.assertTrue(status["registered"], status)
            self.assertTrue(status["reachable"], status)
            code = status["code"]
            self.assertRegex(code, r"^[23456789ABCDEFGHJKMNPQRSTVWXYZ]{20}$")
            self.assertRegex(status.get("code_display") or "",
                             r"^[23456789ABCDEFGHJKMNPQRSTVWXYZ]{5}(?:-[23456789ABCDEFGHJKMNPQRSTVWXYZ]{5}){3}$")

            pw = sync_playwright().start()
            try:
                browser = pw.chromium.launch(channel="msedge", headless=True)
                engine = "msedge(headless)"
            except Exception as exc:                            # noqa: BLE001
                pw.stop()
                pw = None
                raise unittest.SkipTest("msedge 无法通过 Playwright 启动：%s" % exc)
            self.assertIn("msedge", engine)

            errors = []
            downloads = []
            context = browser.new_context(viewport={"width": 390, "height": 844},
                                          has_touch=True, accept_downloads=True)
            page = context.new_page()
            page.on("console", lambda m: errors.append("console.%s: %s" % (m.type, m.text))
                    if m.type == "error" else None)
            page.on("pageerror", lambda e: errors.append("pageerror: %s" % e))
            page.on("download", lambda d: downloads.append(d))

            def wait_download_count(count, timeout=20.0):
                deadline = time.time() + timeout
                while time.time() < deadline:
                    if len(downloads) >= count:
                        return downloads[count - 1]
                    page.wait_for_timeout(50)          # 驱动 Playwright 事件分发
                raise AssertionError("等待超时：浏览器下载事件 %d（当前 %d）"
                                     % (count, len(downloads)))

            def download_bytes(download):
                path = download.path()
                return Path(path).read_bytes()
            phone_url = (
                "http://127.0.0.1:%d/?mobile=1&readonly=1&p2p=1&bridge=%s&code=%s&client_id=phone-e2e"
                % (port, urllib.parse.quote(bridge_url, safe=""), urllib.parse.quote(code)))
            page.goto(phone_url, wait_until="load", timeout=30000)

            # 1) 真正建立 RTCDataChannel（非 mock），未验 PIN 前被拒
            page.wait_for_function(
                "() => window.P2PClient && window.P2PClient.current "
                "&& window.P2PClient.current.connected "
                "&& window.P2PClient.current.dc "
                "&& window.P2PClient.current.dc.readyState === 'open'",
                timeout=30000)
            conn = page.evaluate(
                "() => ({mode: window.P2PClient.current.mode,"
                " dc: window.P2PClient.current.dc.readyState,"
                " pc: window.P2PClient.current.pc.connectionState,"
                " authOk: window.P2PClient.current.authOk})")
            self.assertEqual(conn["mode"], "p2p")
            self.assertEqual(conn["dc"], "open")
            self.assertIn(conn["pc"], ("connected", "completed"), conn)
            self.assertFalse(conn["authOk"])
            self.assertIn(errors, ([],), "连接阶段出现 JS 错误：%s" % errors)

            page.wait_for_selector("#mobile-pin-overlay:not(.hidden)", timeout=25000)
            # 未解锁时数据请求被宿主端 401 auth_required 拒绝
            unauth = page.evaluate(
                "async () => { const r = await window.P2PClient.current.request('/api/state');"
                " let j = {}; try { j = await r.json(); } catch (_) {}"
                " return {status: r.status, error: j.error || '', hasRoot: 'root' in j}; }")
            self.assertEqual(unauth["status"], 401, unauth)
            self.assertEqual(unauth["error"], "auth_required", unauth)
            self.assertFalse(unauth["hasRoot"], unauth)
            # 未解锁时 POST /api/trash 也必须先被 PIN 拦住（401 而不是 403/放行）
            unauth_trash = page.evaluate(
                "async () => { const r = await window.P2PClient.current.request('/api/trash',"
                " {method: 'POST', body: JSON.stringify({ids: ['x']})});"
                " let j = {}; try { j = await r.json(); } catch (_) {}"
                " return {status: r.status, error: j.error || ''}; }")
            self.assertEqual(unauth_trash["status"], 401, unauth_trash)
            self.assertEqual(unauth_trash["error"], "auth_required", unauth_trash)

            # 2) 错误 PIN 被拒 + 错误提示
            page.fill("#mobile-pin-input", "000000")
            page.click("#mobile-pin-submit")
            page.wait_for_function(
                "() => (document.getElementById('mobile-pin-error').textContent || '').includes('PIN')",
                timeout=8000)
            wrong = page.evaluate(
                "async () => { const st = window.P2PClient.getState();"
                " const r = await window.P2PClient.current.request('/api/state');"
                " return {authOk: st.authOk, status: r.status}; }")
            self.assertFalse(wrong["authOk"])
            self.assertEqual(wrong["status"], 401)
            err_text = page.inner_text("#mobile-pin-error")
            self.assertRegex(err_text, r"PIN|剩余|尝试")
            self.assertIn(errors, ([],), "错误 PIN 阶段出现 JS 错误：%s" % errors)

            # 3) 正确 PIN 解锁 → 页面重载自动 PIN 鉴权并载入图库
            page.fill("#mobile-pin-input", "135790")
            page.click("#mobile-pin-submit")
            page.wait_for_function(
                "() => window.photoSorter && window.photoSorter.state "
                "&& window.photoSorter.state.root",
                timeout=35000)
            page.wait_for_function(
                "() => window.P2PClient.current && window.P2PClient.current.authOk "
                "&& window.P2PClient.current.connected",
                timeout=25000)
            # Item 116：手机端默认进入「📱 手机相册」页签；切到「☁️ 云端相册」才看到电脑图库
            page.wait_for_selector("#mobile-main-tabs:not(.hidden)", timeout=10000)
            self.assertTrue(page.locator("#mobile-phone-panel").is_visible(),
                            "手机端默认应显示「📱 手机相册」面板")
            self.assertTrue(page.locator("#mobile-tab-phone").get_attribute("aria-selected") == "true")
            page.click("#mobile-tab-cloud")
            page.wait_for_selector("#view-cards:not(.hidden)", timeout=15000)
            state_info = page.evaluate(
                "() => ({root: window.photoSorter.state.root,"
                " total: window.photoSorter.state.counts.total,"
                " categories: window.photoSorter.state.counts.categories.length})")
            self.assertEqual(state_info["root"], str(lib.resolve()))
            # 5 个原始媒体 + 收藏夹复制 1 份 = 6
            self.assertEqual(state_info["total"], 6)
            self.assertEqual(state_info["categories"], 1)

            # UI 层进入 P2P 受限浏览（浏览/下载/删除到回收站）+ 顶部状态胶囊/连接 sheet
            # （Item 105 前端 v2 手机端不再显示常驻 #p2p-readonly-badge，改为顶栏状态胶囊 + 连接 sheet）
            page.wait_for_selector("#mobile-conn-pill", timeout=10000)
            self.assertEqual(page.inner_text("#mobile-conn-pill .conn-label"), "直连")
            badge = page.get_attribute("#mobile-conn-pill", "title") or ""
            self.assertIn("P2P 安全直连", badge)
            self.assertIn("浏览/下载/删除", badge)
            self.assertNotIn("仅查看", badge)
            page.click("#mobile-conn-pill")
            page.wait_for_selector("#mobile-conn-sheet .conn-summary b", timeout=8000)
            sheet_summary = page.inner_text("#mobile-conn-sheet .conn-summary b")
            self.assertIn("P2P 安全直连", sheet_summary)
            self.assertIn("浏览/下载/删除", sheet_summary)
            page.click("#conn-close")
            self.assertTrue(page.evaluate("document.body.classList.contains('ps-readonly')"))
            self.assertTrue(page.evaluate("window.P2PClient.isMobileWhitelistContext()"))
            for sel in ("#btn-feed", "#btn-add-category", "#btn-settings",
                        "#btn-delete-selected", "#btn-classify-selected"):
                self.assertFalse(page.locator(sel).first.is_visible(), "桌面型写入口在手机布局仍隐藏：" + sel)
            # 手机白名单上下文（?mobile=1 / mobile-ui）：不再被只读样式隐藏手机可写入口
            for sel in (".cat-card[data-kind='add']", ".cat-card[data-kind='trash']"):
                self.assertTrue(page.locator(sel).first.is_visible(),
                                "手机白名单上下文应显示相册/回收站入口：" + sel)
            self.assertTrue(page.locator("#mobile-top-actions #btn-mobile-start").is_visible(),
                            "手机顶栏「开始分类」不被只读守卫隐藏")
            self.assertFalse(page.locator("#ps-grid-toolbar").is_visible(),
                             "卡片视图不应显示网格选择操作栏")

            # 4) UI 浏览虚拟图库「时间」维度（缩略图 Blob URL）+ 图片/视频预览 + 预览下载
            # Item 110：主画布不再有独立「时间分类」卡，时间分类并入虚拟图库四维（默认 时间）
            lib_resolved = lib.resolve()
            img_bytes = (lib_resolved / "日落.jpg").read_bytes()
            video_bytes = (lib_resolved / "小视频.webm").read_bytes()
            big_bytes = (lib_resolved / "大图.png").read_bytes()
            self.assertEqual(
                page.locator("#card-grid .cat-card[data-kind='timeline']").count(), 0,
                "主画布不应再有独立时间分类卡（Item 110）")
            self.assertEqual(
                page.locator("#card-grid .cat-card[data-kind='vlibrary']").count(), 1,
                "主画布应有虚拟图库卡（Item 110）")
            page.click("#card-grid .cat-card[data-kind='vlibrary']")
            page.wait_for_selector("#view-vlibrary:not(.hidden)", timeout=10000)
            self.assertEqual(
                page.evaluate("window.photoSorter.vlib && window.photoSorter.vlib.facet"),
                "time", "虚拟图库默认应进入「时间」维度")
            self.assertEqual(
                [t.strip() for t in page.locator('#vlib-segments [data-vlib-facet]').all_inner_texts()],
                ["时间", "来源", "相机", "地点"])
            page.wait_for_selector("#view-timeline:not(.hidden)", timeout=10000)
            page.wait_for_function(
                "() => window.photoSorter.timeline && "
                "window.photoSorter.timeline.items.length === 6", timeout=15000)
            page.wait_for_selector("#ps-grid-toolbar:not(.hidden)", timeout=8000)
            self.assertTrue(page.locator("#ps-grid-select").is_visible())
            self.assertIn("下载", page.inner_text("#ps-grid-download"))
            self.assertIn("删除", page.inner_text("#ps-grid-delete"))
            page.wait_for_function(
                "() => { const img = document.querySelector('#timeline .photo-card img');"
                " return img && img.complete && img.naturalWidth > 0"
                " && String(img.src).startsWith('blob:'); }", timeout=25000)
            image_card = page.locator("#timeline .photo-card[data-rel='日落.jpg']").first
            image_card.scroll_into_view_if_needed()
            image_card.click()
            page.wait_for_selector("#preview-modal:not(.hidden)", timeout=10000)
            page.wait_for_function(
                "() => { const slide = Array.from(document.querySelectorAll("
                " '#preview-modal .prerender-track .prerender-slide')).find("
                " (el) => el.style.visibility === 'visible');"
                " const img = (slide && slide.querySelector('img'))"
                " || document.getElementById('preview-img');"
                " return img && !img.classList.contains('hidden') && img.complete"
                " && img.naturalWidth > 0 && String(img.src).startsWith('blob:'); }",
                timeout=25000)
            # 手机大图底栏：分类/下载/收藏/删除/撤回/关闭（去掉上下张）；
            # 桌面预览写按钮在手机端由底部拇指栏承载
            page.wait_for_selector("#mobile-action-bar:not(.hidden)", timeout=6000)
            bar_labels = page.locator("#mobile-action-bar button .mab-label").all_inner_texts()
            self.assertEqual(bar_labels, ["分类", "下载", "收藏", "重命名", "信息", "删除", "撤回", "关闭"])
            for action in ("classify", "download", "favorite", "rename", "info", "delete", "undo", "close"):
                self.assertTrue(
                    page.locator("#mobile-action-bar button[data-action='%s']" % action).is_visible(),
                    "手机白名单上下文预览底栏应显示：" + action)
            self.assertEqual(page.locator("#mobile-action-bar button[data-action='prev']").count(), 0)
            self.assertEqual(page.locator("#mobile-action-bar button[data-action='next']").count(), 0)
            page.click("#mobile-action-bar button[data-action='download']")
            dl_img = wait_download_count(1)
            self.assertEqual(dl_img.suggested_filename, "日落.jpg")
            self.assertEqual(hashlib.sha256(download_bytes(dl_img)).hexdigest(),
                             hashlib.sha256(img_bytes).hexdigest())
            page.click("#preview-close")
            page.wait_for_selector("#preview-modal.hidden", state="attached", timeout=8000)
            video_card = page.locator("#timeline .photo-card[data-media='video']").first
            video_card.scroll_into_view_if_needed()
            video_card.click()
            page.wait_for_selector("#preview-modal:not(.hidden)", timeout=10000)
            page.wait_for_selector("#preview-video:not(.hidden)", timeout=10000)
            page.wait_for_function(
                "() => { const v = document.getElementById('preview-video');"
                " return v && String(v.src).startsWith('blob:') && v.readyState >= 1; }",
                timeout=30000)
            video_ready = page.evaluate(
                "() => { const v = document.getElementById('preview-video');"
                " return {src: v.src.slice(0, 5), ready: v.readyState,"
                " duration: v.duration || 0}; }")
            self.assertEqual(video_ready["src"], "blob:")
            self.assertGreaterEqual(video_ready["ready"], 1)
            page.click("#mobile-action-bar button[data-action='download']")
            dl_video = wait_download_count(2)
            self.assertEqual(dl_video.suggested_filename, "小视频.webm")
            self.assertEqual(hashlib.sha256(download_bytes(dl_video)).hexdigest(),
                             hashlib.sha256(video_bytes).hexdigest())
            page.click("#preview-close")
            page.wait_for_selector("#preview-modal.hidden", state="attached", timeout=8000)

            # 5) 走真实 DataChannel 拉取分类/时间线/收藏夹/分类视图/缩略图/图片/视频 Range 分片/取消
            photo_info = {}
            for p in state.photos:
                photo_info[p.rel] = p.to_dict()
            ids = {
                "img": by_rel["日落.jpg"]["id"],
                "video": by_rel["小视频.webm"]["id"],
                "big": by_rel["大图.png"]["id"],
                "person": by_rel["人物/人像.jpg"]["id"],
            }
            # by_rel 来自 setup 的扫描，id 与磁盘一致
            api_result = page.evaluate(
                """async (args) => {
                  const inst = window.P2PClient.current;
                  const sha = async (buf) => {
                    const d = await crypto.subtle.digest('SHA-256', buf);
                    return Array.from(new Uint8Array(d)).map(b => b.toString(16).padStart(2, '0')).join('');
                  };
                  const out = {};
                  const stateRes = await inst.request('/api/state');
                  out.state = await stateRes.json();
                  const catRes = await inst.request('/api/categories');
                  out.categories = await catRes.json();
                  const tlRes = await inst.request('/api/timeline?limit=50');
                  out.timeline = await tlRes.json();
                  const browseRes = await inst.request('/api/browse?dir=' + encodeURIComponent('人物') + '&limit=20');
                  out.browse = await browseRes.json();
                  const favRes = await inst.request('/api/favorites?limit=20');
                  out.favorites = await favRes.json();
                  const thumbRes = await inst.request('/api/thumb?id=' + encodeURIComponent(args.ids.img) + '&w=160');
                  const thumbBuf = new Uint8Array(await thumbRes.arrayBuffer());
                  out.thumb = {status: thumbRes.status, type: thumbRes.headers.get('content-type') || '',
                               size: thumbBuf.length, head: thumbBuf.slice(0, 3)};
                  const imgRes = await inst.request('/api/file?id=' + encodeURIComponent(args.ids.img));
                  const imgBuf = await imgRes.arrayBuffer();
                  out.image = {status: imgRes.status, size: imgBuf.byteLength, sha: await sha(imgBuf)};
                  const v1Res = await inst.request('/api/file?id=' + encodeURIComponent(args.ids.video),
                    {headers: {Range: 'bytes=0-1023'}});
                  const v1Buf = await v1Res.arrayBuffer();
                  out.videoRange1 = {status: v1Res.status,
                    contentRange: v1Res.headers.get('content-range') || '',
                    acceptRanges: v1Res.headers.get('accept-ranges') || '',
                    size: v1Buf.byteLength, sha: await sha(v1Buf)};
                  const v2Res = await inst.request('/api/file?id=' + encodeURIComponent(args.ids.video),
                    {headers: {Range: 'bytes=10000-12287'}});
                  const v2Buf = await v2Res.arrayBuffer();
                  out.videoRange2 = {status: v2Res.status,
                    contentRange: v2Res.headers.get('content-range') || '',
                    size: v2Buf.byteLength, sha: await sha(v2Buf)};
                  const vfRes = await inst.request('/api/file?id=' + encodeURIComponent(args.ids.video));
                  const vfBuf = await vfRes.arrayBuffer();
                  out.videoFull = {status: vfRes.status, size: vfBuf.byteLength, sha: await sha(vfBuf)};
                  // 取消：大文件分片下载收到第一片后立刻 abort
                  const ctrl = new AbortController();
                  let chunks = 0;
                  let aborted = false;
                  let cancelResult = {completed: false, error: '', chunks: 0, aborted: false};
                  try {
                    const p = inst.request('/api/file?id=' + encodeURIComponent(args.ids.big), {
                      headers: {Range: 'bytes=0-' + (args.bigSize - 1)},
                      signal: ctrl.signal,
                      onChunk: () => { chunks += 1; if (!aborted && chunks >= 1) { aborted = true; ctrl.abort(); } },
                    });
                    const r = await p;
                    await r.arrayBuffer();
                    cancelResult = {completed: true, error: '', chunks, aborted};
                  } catch (e) {
                    cancelResult = {completed: false, error: (e && e.name) || String(e), chunks, aborted};
                  }
                  out.cancel = cancelResult;
                  const afterCancel = await inst.request('/api/state');
                  out.afterCancel = {status: afterCancel.status, ok: (await afterCancel.json()).ok};
                  // 手机整理写白名单：已鉴权 P2P 通道放行 categories/add、classify、
                  // classify-batch、undo、mobile/quick-buttons，且都真正经 DataChannel 到达服务端
                  const wpost = async (path, body) => {
                    const r = await window.fetch(path, {
                      method: 'POST',
                      headers: {'Content-Type': 'application/json', 'X-PhotoSorter': '1'},
                      body: JSON.stringify(body || {}),
                    });
                    let d = {};
                    try { d = await r.json(); } catch (_) {}
                    return {status: r.status, data: d};
                  };
                  const qb = await wpost('/api/mobile/quick-buttons', {buttons: [
                    {key: '1', target: '人物'}, {key: '2', target: ''},
                    {key: '3', target: ''}, {key: '4', target: ''}, {key: '5', target: ''}]});
                  const ac = await wpost('/api/categories/add', {name: '新分类', parent: ''});
                  const mv = await wpost('/api/classify',
                    {id: args.ids.img, target: '人物', mode: 'move'});
                  const ud = await wpost('/api/undo', {});
                  // setup 已收藏过 日落.jpg（Item 113 起同内容重复收藏幂等不再生成副本），这里换未收藏的大图验证新复制+撤回
                  const fav = await wpost('/api/favorite', {ids: [args.ids.big]});
                  const favUndo = await wpost('/api/undo', {});
                  out.allowed = {
                    quick: {status: qb.status, ok: !!qb.data.ok,
                            keys: (qb.data.mobile_quick_buttons || []).map((b) => b.key)},
                    add: {status: ac.status, ok: !!ac.data.ok,
                          name: (ac.data.category || {}).name || ''},
                    undo: {moveStatus: mv.status, undoStatus: ud.status, ok: !!ud.data.ok},
                    favorite: {status: fav.status, ok: !!fav.data.ok,
                               copied: (fav.data.copied || []).length,
                               undoStatus: favUndo.status, undoOk: !!favUndo.data.ok},
                  };
                  // 高危写/删/改/设置 + 非白名单路由全部必须 403 readonly_mode
                  // （手机整理白名单：POST /api/trash、/api/favorite、/api/categories/add、
                  //  /api/classify、/api/classify/batch|/api/classify-batch、/api/undo、
                  //  /api/mobile/quick-buttons、backup/check|upload 已放行）
                  const attempts = [
                    ['POST', '/api/categories', {categories: []}],
                    ['POST', '/api/settings', {retention_days: 7}],
                    ['POST', '/api/dir/delete', {rel: '人物'}],
                    ['POST', '/api/library', {path: 'C:/'}],
                    ['POST', '/api/refresh', {}],
                    ['POST', '/api/trash/restore', {ids: ['x']}],
                    ['POST', '/api/trash/empty', {confirm: true}],
                    ['POST', '/api/trash/cleanup', {confirm: true}],
                    ['POST', '/api/move', {ids: [args.ids.img], target: '人物'}],
                    ['POST', '/api/copy', {ids: [args.ids.img], target: '人物'}],
                    ['POST', '/api/categories/rename', {slot: '1', name: 'y'}],
                    ['POST', '/api/categories/delete', {slot: '1'}],
                    ['POST', '/api/category/add', {name: 'z'}],
                    ['POST', '/api/category/delete', {slot: '1'}],
                    ['POST', '/api/feed', {paths: ['C:/x']}],
                    ['POST', '/api/shortcuts', {}],
                    ['POST', '/api/subalbum/add', {parent: '人物', name: 'x'}],
                    ['DELETE', '/api/file?id=' + encodeURIComponent(args.ids.img), null],
                    ['GET', '/api/trash', null],
                    ['GET', '/api/trash/thumb?id=x&w=100', null],
                    ['GET', '/api/lan/info', null],
                    ['GET', '/api/settings', null],
                  ];
                  out.readonly = [];
                  for (const [method, path, body] of attempts) {
                    let res;
                    if (method === 'POST') {
                      res = await window.fetch(path, {
                        method, headers: {'Content-Type': 'application/json', 'X-PhotoSorter': '1'},
                        body: JSON.stringify(body || {}),
                      });
                    } else {
                      res = await inst.request(path, {method});
                    }
                    let data = {};
                    try { data = await res.json(); } catch (_) {}
                    out.readonly.push({method, path, status: res.status, error: data.error || ''});
                  }
                  out.stats = Object.assign({}, inst.stats);
                  out.pcState = inst.pc ? inst.pc.connectionState : '';
                  out.dcState = inst.dc ? inst.dc.readyState : '';
                  out.authOk = inst.authOk;
                  return out;
                }""",
                {"ids": ids, "bigSize": len(big_bytes)})

            self.assertEqual(api_result["state"]["counts"]["total"], 6)
            self.assertTrue(api_result["state"]["root"])
            cat_names = [c.get("name") for c in api_result["categories"]["categories"]]
            self.assertIn("人物", cat_names)
            tl_photos = [p for g in api_result["timeline"].get("groups", [])
                         for p in g.get("photos", [])]
            self.assertEqual(len(tl_photos), 6)
            self.assertEqual(len(api_result["browse"]["photos"]), 1)
            self.assertEqual(api_result["browse"]["photos"][0]["rel"], "人物/人像.jpg")
            self.assertEqual(len(api_result["favorites"]["photos"]), 1)
            self.assertEqual(api_result["thumb"]["status"], 200)
            self.assertTrue(api_result["thumb"]["type"].startswith("image/"), api_result["thumb"])
            self.assertGreater(api_result["thumb"]["size"], 100)
            self.assertEqual(api_result["image"]["status"], 200)
            self.assertEqual(api_result["image"]["size"], len(img_bytes))
            self.assertEqual(api_result["image"]["sha"], hashlib.sha256(img_bytes).hexdigest())
            # 视频 Range 分片（拖动进度条）：206 + Content-Range + 字节精确相等
            self.assertEqual(api_result["videoRange1"]["status"], 206)
            self.assertEqual(api_result["videoRange1"]["size"], 1024)
            self.assertEqual(api_result["videoRange1"]["contentRange"],
                             "bytes 0-1023/%d" % len(video_bytes))
            self.assertEqual(api_result["videoRange1"]["acceptRanges"], "bytes")
            self.assertEqual(api_result["videoRange1"]["sha"],
                             hashlib.sha256(video_bytes[:1024]).hexdigest())
            self.assertEqual(api_result["videoRange2"]["status"], 206)
            self.assertEqual(api_result["videoRange2"]["size"], 2288)
            self.assertEqual(api_result["videoRange2"]["contentRange"],
                             "bytes 10000-12287/%d" % len(video_bytes))
            self.assertEqual(api_result["videoRange2"]["sha"],
                             hashlib.sha256(video_bytes[10000:12288]).hexdigest())
            self.assertEqual(api_result["videoFull"]["status"], 200)
            self.assertEqual(api_result["videoFull"]["size"], len(video_bytes))
            self.assertEqual(api_result["videoFull"]["sha"],
                             hashlib.sha256(video_bytes).hexdigest())
            # 取消：真实发出 cancel，接收中断且通道继续可用
            self.assertTrue(api_result["cancel"]["aborted"], api_result["cancel"])
            self.assertGreaterEqual(api_result["cancel"]["chunks"], 1, api_result["cancel"])
            self.assertFalse(api_result["cancel"]["completed"], api_result["cancel"])
            self.assertEqual(api_result["cancel"]["error"], "AbortError", api_result["cancel"])
            self.assertEqual(api_result["afterCancel"]["status"], 200)
            self.assertTrue(api_result["afterCancel"]["ok"])
            al = api_result["allowed"]
            self.assertEqual(al["quick"]["status"], 200, al)
            self.assertTrue(al["quick"]["ok"], al)
            self.assertEqual(al["quick"]["keys"], ["1", "2", "3", "4", "5"], al)
            self.assertEqual(al["add"]["status"], 200, al)
            self.assertEqual(al["add"]["name"], "新分类", al)
            self.assertEqual(al["undo"]["moveStatus"], 200, al)
            self.assertEqual(al["undo"]["undoStatus"], 200, al)
            self.assertTrue(al["undo"]["ok"], al)
            self.assertTrue((lib / "日落.jpg").is_file(), "P2P classify 后 undo 应恢复原文件")
            self.assertEqual(al["favorite"]["status"], 200, al)
            self.assertTrue(al["favorite"]["ok"], al)
            self.assertEqual(al["favorite"]["copied"], 1, al)
            self.assertEqual(al["favorite"]["undoStatus"], 200, al)
            self.assertTrue(al["favorite"]["undoOk"], al)
            # 所有其它写/删/改/设置/非白名单路由 403 readonly_mode
            for item in api_result["readonly"]:
                self.assertEqual(item["status"], 403, item)
                self.assertEqual(item["error"], "readonly_mode", item)
            self.assertEqual(len(api_result["readonly"]), 22)
            self.assertGreater(api_result["stats"]["requests"], 20)
            self.assertGreater(api_result["stats"]["chunks"], 20)
            self.assertGreater(api_result["stats"]["bytesReceived"], len(video_bytes))
            self.assertGreaterEqual(api_result["stats"]["cancels"], 1)
            self.assertTrue(api_result["authOk"])
            self.assertEqual(api_result["dcState"], "open")
            self.assertIn(api_result["pcState"], ("connected", "completed"))

            # 5.0) 模拟安卓原生流式桥：大图经 beginSave → appendSaveChunk(base64) → finishSave
            # 多分片写入，校验字节完全一致且不走一次性大字符串
            native_result = page.evaluate(
                """async (args) => {
                  const chunks = {};
                  let seq = 0;
                  let totalCalls = 0;
                  let lastBytes = null;
                  window.PhotoSorterAndroid = {
                    _chunks: chunks,
                    beginSave(name, mime) {
                      const token = 'tok-' + (++seq);
                      chunks[token] = [];
                      return JSON.stringify({ok: true, token, name, mime});
                    },
                    appendSaveChunk(token, b64) {
                      totalCalls += 1;
                      const bin = atob(b64);
                      const u8 = new Uint8Array(bin.length);
                      for (let i = 0; i < bin.length; i += 1) u8[i] = bin.charCodeAt(i);
                      if (!chunks[token]) return JSON.stringify({ok: false, error: 'bad token'});
                      chunks[token].push(u8);
                      return '{"ok":true}';
                    },
                    finishSave(token) {
                      const parts = chunks[token] || [];
                      let len = 0; parts.forEach((p) => { len += p.length; });
                      const out = new Uint8Array(len); let off = 0;
                      parts.forEach((p) => { out.set(p, off); off += p.length; });
                      lastBytes = out;
                      delete chunks[token];
                      return JSON.stringify({ok: true, path: 'Download/PhotoSorter/' + token + '.png',
                        uri: 'content://downloads/' + token});
                    },
                    cancelSave(token) { delete chunks[token]; return '{"ok":true}'; },
                  };
                  try {
                    const res = await window.PSMobile.downloadPhoto(
                      {id: args.id, name: '大图.png', media_type: 'image'});
                    const digest = await crypto.subtle.digest('SHA-256', lastBytes);
                    const sha = Array.from(new Uint8Array(digest))
                      .map((b) => b.toString(16).padStart(2, '0')).join('');
                    const toasts = Array.from(document.querySelectorAll('.toast'))
                      .map((x) => x.textContent || '');
                    return {res, sha, size: lastBytes ? lastBytes.length : 0,
                            calls: totalCalls, toasts};
                  } finally {
                    try { delete window.PhotoSorterAndroid; } catch (_) {}
                  }
                }""", {"id": ids["big"]})
            self.assertTrue(native_result["res"] and native_result["res"]["ok"], native_result)
            self.assertEqual(native_result["res"]["mode"], "android")
            self.assertEqual(native_result["size"], len(big_bytes))
            self.assertEqual(native_result["sha"], hashlib.sha256(big_bytes).hexdigest())
            self.assertGreater(native_result["calls"], 10, "大图应分多片经原生桥写入")
            self.assertTrue(any("Download/PhotoSorter" in t for t in native_result["toasts"]),
                            native_result["toasts"])

            # 5.1) 网格多选逐个下载 + 网格选中操作栏删除进回收站
            page.wait_for_selector("#view-timeline:not(.hidden)", timeout=8000)
            page.wait_for_selector("#ps-grid-toolbar:not(.hidden)", timeout=8000)
            page.click("#ps-grid-select")
            page.wait_for_function("() => window.photoSorter.multi === true", timeout=8000)
            for rel in ("海边.jpg", "日落.jpg"):
                card = page.locator("#timeline .photo-card[data-rel='%s']" % rel).first
                card.scroll_into_view_if_needed()
                card.click()
            page.wait_for_function("() => window.photoSorter.selection.length === 2", timeout=8000)
            page.wait_for_function(
                "() => (document.getElementById('ps-grid-count').textContent || '').includes('2')",
                timeout=8000)
            before_multi = len(downloads)
            page.click("#ps-grid-download")
            wait_download_count(before_multi + 2, timeout=30.0)
            multi_dls = downloads[before_multi:before_multi + 2]
            multi_names = {d.suggested_filename for d in multi_dls}
            self.assertEqual(multi_names, {"海边.jpg", "日落.jpg"})
            multi_hashes = sorted(hashlib.sha256(download_bytes(d)).hexdigest() for d in multi_dls)
            expected_hashes = sorted([
                hashlib.sha256((lib_resolved / "海边.jpg").read_bytes()).hexdigest(),
                hashlib.sha256((lib_resolved / "日落.jpg").read_bytes()).hexdigest(),
            ])
            self.assertEqual(multi_hashes, expected_hashes)

            # 网格选中操作栏删除：确认弹窗 → POST /api/trash → 2 张进入回收站、列表减 2
            page.click("#ps-grid-delete")
            page.wait_for_selector("#modal:not(.hidden)", timeout=8000)
            page.click("#modal-ok")
            page.wait_for_function(
                "() => window.photoSorter.state && window.photoSorter.state.counts.total === 4",
                timeout=15000)
            page.wait_for_function(
                "() => window.photoSorter.timeline && window.photoSorter.timeline.items.length === 4",
                timeout=15000)
            self.assertEqual(state.counts()["total"], 4)
            trash_dir = lib / ".photo-sorter-trash"
            self.assertTrue((trash_dir / "index.json").is_file())
            trash_files = [p for p in (trash_dir / "files").iterdir() if p.is_file()]
            self.assertEqual(len(trash_files), 2)
            self.assertFalse((lib / "海边.jpg").exists())
            self.assertFalse((lib / "日落.jpg").exists())
            self.assertTrue((lib / "小视频.webm").is_file())
            self.assertTrue((lib / "大图.png").is_file())

            # 5.2) 预览页底部「🗑️ 删除」：删除当前照片并自动步进到下一张
            person_card = page.locator("#timeline .photo-card[data-rel='人物/人像.jpg']").first
            person_card.scroll_into_view_if_needed()
            page.wait_for_function(
                "() => !!document.querySelector(\"#timeline .photo-card[data-rel='人物/人像.jpg']\")",
                timeout=8000)
            # 退出多选后单击打开预览
            if page.evaluate("window.photoSorter.multi"):
                page.click("#ps-grid-select")
                page.wait_for_function("() => window.photoSorter.multi === false", timeout=8000)
            person_card.scroll_into_view_if_needed()
            person_card.click()
            page.wait_for_selector("#preview-modal:not(.hidden)", timeout=10000)
            page.wait_for_function(
                "() => (document.getElementById('preview-title').textContent || '').includes('人像.jpg')",
                timeout=10000)
            page.click("#mobile-action-bar button[data-action='delete']")
            page.wait_for_selector("#modal:not(.hidden)", timeout=8000)
            page.click("#modal-ok")
            page.wait_for_function(
                "() => window.photoSorter.state && window.photoSorter.state.counts.total === 3",
                timeout=15000)
            page.wait_for_function(
                "() => !document.getElementById('preview-modal').classList.contains('hidden')"
                " && !(document.getElementById('preview-title').textContent || '').includes('人像.jpg')",
                timeout=15000)
            self.assertFalse((lib / "人物" / "人像.jpg").exists())
            self.assertEqual(state.counts()["total"], 3)
            trash_files = [p for p in (trash_dir / "files").iterdir() if p.is_file()]
            self.assertEqual(len(trash_files), 3)
            # 删除后：清空回收站仍被 403 readonly_mode 拒绝，回收站与撤回栈都不受影响
            depth_before = state.undo.depth()
            empty_denied = page.evaluate(
                "async () => { const r = await window.fetch('/api/trash/empty',"
                " {method: 'POST', headers: {'Content-Type': 'application/json',"
                " 'X-PhotoSorter': '1'}, body: '{\"confirm\":true}'}); let j = {};"
                " try { j = await r.json(); } catch (_) {}"
                " return {status: r.status, error: j.error || ''}; }")
            self.assertEqual(empty_denied["status"], 403, empty_denied)
            self.assertEqual(empty_denied["error"], "readonly_mode", empty_denied)
            self.assertEqual(state.undo.depth(), depth_before)
            self.assertEqual(len([p for p in (trash_dir / "files").iterdir() if p.is_file()]), 3)
            page.click("#preview-close")
            page.wait_for_selector("#preview-modal.hidden", state="attached", timeout=8000)

            # 6) 宿主端状态：P2P 只读会话数 > 0、无错误、无 JS 错误
            host_status = wait_until(
                lambda: (lambda s: s if s.get("sessions", 0) >= 1 else None)(p2p.status_payload()),
                timeout=10, interval=0.2, desc="宿主端 P2P 只读会话数")
            self.assertTrue(host_status["host_page_alive"])
            self.assertTrue(host_status["host_page_ready"])
            self.assertGreaterEqual(host_status["authed_sessions"], 1)
            self.assertEqual(host_status["last_error"], "")
            self.assertEqual(errors, [], "端到端页面出现 JS 错误：%s" % errors)

            # 7) 确认只有已授权手机整理写操作生效，高危写操作均未改动图库/配置
            self.assertEqual(state.counts()["total"], 3)
            self.assertEqual([c.get("name") for c in state.categories], ["人物", "新分类"])
            self.assertFalse((lib / "日落.jpg").exists())
            self.assertFalse((lib / "海边.jpg").exists())
            self.assertFalse((lib / "人物" / "人像.jpg").exists())
            self.assertTrue((lib / "小视频.webm").is_file())
            self.assertTrue((lib / "大图.png").is_file())
            self.assertTrue((lib / "收藏夹" / "日落.jpg").is_file())
            self.assertTrue((trash_dir / "index.json").is_file())
            media_in_trash = [p for p in trash_dir.rglob("*")
                              if p.is_file() and p.suffix.lower()
                              in (".jpg", ".jpeg", ".png", ".webm")]
            self.assertEqual(len(media_in_trash), 3)
            self.assertEqual(len([p for p in (lib / "人物").glob("*") if p.is_file()]), 0)
            self.assertGreaterEqual(state.undo.depth(), 3)   # setup 收藏 + 两次删除记录

            # 8) /connect 走 WebRTC P2P 跳转 /app：PIN 只能走 fragment，query/path 绝不含 pin=，
            # 落地后 p2p_client 立即 history.replaceState 清除 #pin=
            cctx = browser.new_context(viewport={"width": 390, "height": 844}, has_touch=True)
            cctx.route("**/api/health", lambda route: route.abort())
            cpage = cctx.new_page()
            connect_errors = []

            def on_connect_console(m):
                if m.type != "error":
                    return
                loc = getattr(m, "location", None) or {}
                u = loc.get("url", "") if isinstance(loc, dict) else ""
                # 测试刻意用 route 掐断 /api/health 探测以强制走 P2P 分支，忽略这条预期网络错误
                if "/api/health" in u and "ERR_FAILED" in m.text:
                    return
                connect_errors.append("console.%s: %s [%s]" % (m.type, m.text, u))

            cpage.on("console", on_connect_console)
            cpage.on("pageerror", lambda e: connect_errors.append("pageerror: %s" % e))
            nav_urls = []
            cpage.on("framenavigated", lambda frame: nav_urls.append(frame.url)
                     if frame == cpage.main_frame and "/app" in frame.url else None)
            cpage.goto(("http://127.0.0.1:%d/connect?bridge=%s&code=%s"
                        % (port, urllib.parse.quote(bridge_url, safe=""),
                           urllib.parse.quote(code))), wait_until="load", timeout=30000)
            cpage.wait_for_selector("#connect-p2p-card:not(.hidden)", timeout=15000)
            cpage.fill("#connect-pin", "135790")
            cpage.click("#connect-p2p-submit")
            cpage.wait_for_function(
                "() => window.photoSorter && window.photoSorter.state "
                "&& window.photoSorter.state.root", timeout=40000)
            cpage.wait_for_function(
                "() => window.P2PClient && window.P2PClient.current "
                "&& window.P2PClient.current.authOk", timeout=25000)
            final_url = cpage.url
            parts = urllib.parse.urlsplit(final_url)
            self.assertEqual(parts.path, "/app")
            self.assertNotIn("pin", urllib.parse.parse_qs(parts.query))
            self.assertNotIn("pin=", parts.path + "?" + parts.query)
            self.assertEqual(parts.fragment, "", "落地后必须清除 #pin= fragment")
            self.assertTrue(nav_urls, "应捕获到 /app 导航")
            for nav in nav_urls:
                nav_parts = urllib.parse.urlsplit(nav)
                self.assertEqual(nav_parts.path, "/app")
                self.assertNotIn("pin", urllib.parse.parse_qs(nav_parts.query), nav)
                self.assertNotIn("pin=", nav_parts.path + "?" + nav_parts.query, nav)
            self.assertEqual(connect_errors, [], "connect P2P 页面出现 JS 错误：%s" % connect_errors)
            cpage.close()
            cctx.close()
        finally:
            if browser is not None:
                try:
                    browser.close()
                except Exception:                               # noqa: BLE001
                    pass
            if pw is not None:
                try:
                    pw.stop()
                except Exception:                               # noqa: BLE001
                    pass
            if p2p is not None:
                try:
                    p2p.stop()
                except Exception:                               # noqa: BLE001
                    pass
            if httpd is not None:
                try:
                    httpd.shutdown()
                    httpd.server_close()
                except Exception:                               # noqa: BLE001
                    pass
            if bridge_proc is not None and bridge_proc.poll() is None:
                bridge_proc.terminate()
                try:
                    bridge_proc.wait(timeout=5)
                except subprocess.TimeoutExpired:
                    bridge_proc.kill()
                    bridge_proc.wait(timeout=5)
            shutil.rmtree(tmp, ignore_errors=True)


class ApkInPlaceDirectEndToEndTests(unittest.TestCase):
    def test_apk_origin_inplace_direct_adapter_download_delete_and_cors(self):
        """模拟 APK 本地资源域 https://appassets.androidplatform.net 首次进入：
        默认（不带 p2p=1）先探直连 → 原地直连适配器（不跳走 WebView）→ PIN 换 Bearer →
        fetch/缩略图/媒体/下载/删除全部走 --lan 直连 CORS 通道，且保持浏览/下载/删除边界。"""
        try:
            from playwright.sync_api import sync_playwright
        except Exception as exc:                                # noqa: BLE001
            raise unittest.SkipTest("缺少 Playwright：%s" % exc)
        edge = p2p_host.find_edge()
        if not edge:
            raise unittest.SkipTest("找不到 msedge.exe")
        try:
            from PIL import Image  # noqa: F401
        except Exception as exc:                                # noqa: BLE001
            raise unittest.SkipTest("缺少 Pillow：%s" % exc)

        tmp = Path(tempfile.mkdtemp(prefix="photo-apk-direct-e2e-"))
        httpd = None
        bhttpd = None
        pw = None
        browser = None
        ctx = None
        try:
            state, home, lib, by_rel = _make_e2e_library(tmp)
            # --lan 模式 + 固定 PIN（loopback_trusted=False，模拟真实手机经局域网 IP 访问）
            lan = lan_access.LanAccess(
                enabled=True, pin="135790", secret="q" * 32, loopback_trusted=False,
                candidate_ips=["127.0.0.1"], hostname="test-pc",
                max_attempts=5, attempt_window=60.0, session_ttl=3600)
            httpd = server.make_server(state, port=0, lan=lan)
            httpd.handle_error = lambda *a, **k: None
            port = int(httpd.server_address[1])
            hthread = threading.Thread(target=httpd.serve_forever,
                                       kwargs={"poll_interval": 0.05}, daemon=True)
            hthread.start()
            direct_url = "http://127.0.0.1:%d/" % port

            bhttpd = bridge_server.make_bridge_server("127.0.0.1", 0)
            bport = int(bhttpd.server_address[1])
            bthread = threading.Thread(target=bhttpd.serve_forever,
                                       kwargs={"poll_interval": 0.05}, daemon=True)
            bthread.start()
            reg_req = urllib.request.Request(
                "http://127.0.0.1:%d/bridge/register" % bport,
                data=json.dumps({"code": "DIRECT01", "candidates": [direct_url],
                                 "secret": "s" * 16, "ttl": 120}).encode(),
                headers={"Content-Type": "application/json"}, method="POST")
            with urllib.request.urlopen(reg_req, timeout=5) as r:
                self.assertEqual(r.status, 200)
            bridge_url = "http://127.0.0.1:%d" % bport

            pw = sync_playwright().start()
            try:
                browser = pw.chromium.launch(
                    channel="msedge", headless=True,
                    args=["--allow-running-insecure-content",
                          "--disable-features=LocalNetworkAccessChecks,"
                          "PrivateNetworkAccessRespectPreflightResults,"
                          "PrivateNetworkAccessSendPreflights"])
            except Exception as exc:                            # noqa: BLE001
                raise unittest.SkipTest("msedge 无法启动：%s" % exc)
            ctx = browser.new_context(viewport={"width": 390, "height": 844},
                                      has_touch=True, accept_downloads=True)
            ctype_map = {".html": "text/html; charset=utf-8",
                         ".js": "application/javascript; charset=utf-8",
                         ".css": "text/css; charset=utf-8"}

            def serve_asset(route):
                u = urllib.parse.urlsplit(route.request.url)
                rel = u.path.replace("/assets/", "", 1) or "index.html"
                f = ROOT / "web" / rel
                if not f.is_file():
                    route.fulfill(status=404, body="not found")
                    return
                route.fulfill(status=200,
                              content_type=ctype_map.get(f.suffix, "application/octet-stream"),
                              body=f.read_bytes())

            ctx.route("https://appassets.androidplatform.net/assets/**", serve_asset)
            errors = []
            downloads = []
            page = ctx.new_page()
            page.on("console", lambda m: errors.append("console.%s: %s" % (m.type, m.text))
                    if m.type == "error" else None)
            page.on("pageerror", lambda e: errors.append("pageerror: %s" % e))
            page.on("download", lambda d: downloads.append(d))
            url = ("https://appassets.androidplatform.net/assets/index.html"
                   "?mobile=1&readonly=1&bridge=%s&code=DIRECT01#pin=135790"
                   % urllib.parse.quote(bridge_url, safe=""))
            page.goto(url, wait_until="load", timeout=30000)
            page.wait_for_function(
                "() => window.P2PClient && window.P2PClient.current "
                "&& window.P2PClient.current.mode === 'direct' "
                "&& window.P2PClient.current.authOk === true", timeout=25000)
            page.wait_for_function(
                "() => window.photoSorter && window.photoSorter.state "
                "&& window.photoSorter.state.root", timeout=30000)
            # Item 116：默认进「📱 手机相册」，点「☁️ 云端相册」才显示电脑图库与开始分类
            page.wait_for_selector("#mobile-main-tabs:not(.hidden)", timeout=10000)
            self.assertTrue(page.locator("#mobile-phone-panel").is_visible(),
                            "手机端默认页签应为「📱 手机相册」")
            page.click("#mobile-tab-cloud")
            page.wait_for_selector("#view-cards:not(.hidden)", timeout=15000)
            page.wait_for_selector("#mobile-conn-pill", timeout=10000)
            state_info = page.evaluate(
                "() => ({st: window.P2PClient.getState(),"
                " root: window.photoSorter.state.root,"
                " total: window.photoSorter.state.counts.total,"
                " pill: (document.getElementById('mobile-conn-pill') || {}).getAttribute"
                " ? (document.getElementById('mobile-conn-pill').getAttribute('title') || '') : '',"
                " pillLabel: (document.querySelector('#mobile-conn-pill .conn-label') || {}).textContent || '',"
                " hash: location.hash, search: location.search})")
            self.assertEqual(state_info["st"]["mode"], "direct")
            self.assertTrue(state_info["st"]["directInPlace"])
            self.assertTrue(state_info["st"]["authOk"])
            self.assertEqual(state_info["st"]["directUrl"], direct_url)
            self.assertEqual(state_info["root"], str(lib.resolve()))
            self.assertEqual(state_info["total"], 6)
            self.assertEqual(state_info["pillLabel"], "直连")
            self.assertIn("直连", state_info["pill"])
            self.assertIn("浏览/下载/删除", state_info["pill"])
            self.assertNotIn("P2P 安全直连", state_info["pill"])
            self.assertNotIn("仅查看", state_info["pill"])
            self.assertEqual(state_info["hash"], "")
            self.assertNotIn("pin=", state_info["search"])
            self.assertTrue(page.evaluate("document.body.classList.contains('ps-readonly')"))
            self.assertTrue(page.evaluate("window.P2PClient.isMobileWhitelistContext()"))
            for sel in ("#btn-feed", "#btn-add-category", "#btn-settings"):
                self.assertFalse(page.locator(sel).first.is_visible(), sel)
            self.assertTrue(page.locator(".cat-card[data-kind='trash']").first.is_visible(),
                            "手机白名单上下文（APK appassets）显示回收站入口")
            self.assertTrue(page.locator("#mobile-top-actions #btn-mobile-start").is_visible(),
                            "手机顶栏「开始分类」不被只读守卫隐藏")

            # 直连适配器：走 --lan CORS + Bearer 读 /api/state、缩略图、Range 视频与下载
            ids = {"img": by_rel["日落.jpg"]["id"], "video": by_rel["小视频.webm"]["id"],
                   "other": by_rel["海边.jpg"]["id"]}
            img_bytes = (lib.resolve() / "日落.jpg").read_bytes()
            video_bytes = (lib.resolve() / "小视频.webm").read_bytes()
            api_result = page.evaluate(
                """async (args) => {
                  const inst = window.P2PClient.current;
                  const sha = async (buf) => {
                    const d = await crypto.subtle.digest('SHA-256', buf);
                    return Array.from(new Uint8Array(d)).map(b => b.toString(16).padStart(2, '0')).join('');
                  };
                  const out = {};
                  const thumbRes = await inst.request('/api/thumb?id=' + encodeURIComponent(args.ids.img) + '&w=160');
                  const thumbBuf = await thumbRes.arrayBuffer();
                  out.thumb = {status: thumbRes.status, size: thumbBuf.byteLength,
                               type: thumbRes.headers.get('content-type') || ''};
                  const imgRes = await inst.request('/api/file?id=' + encodeURIComponent(args.ids.img));
                  const imgBuf = await imgRes.arrayBuffer();
                  out.image = {status: imgRes.status, size: imgBuf.byteLength, sha: await sha(imgBuf)};
                  const vRes = await inst.request('/api/file?id=' + encodeURIComponent(args.ids.video),
                    {headers: {Range: 'bytes=0-1023'}});
                  const vBuf = await vRes.arrayBuffer();
                  out.videoRange = {status: vRes.status, size: vBuf.byteLength,
                    contentRange: vRes.headers.get('content-range') || '',
                    sha: await sha(vBuf)};
                  // 手机整理白名单（已鉴权 + APK Origin Bearer）：直连适配器必须放行
                  const quickRes = await window.fetch('/api/mobile/quick-buttons', {
                    method: 'POST',
                    headers: {'Content-Type': 'application/json'},
                    body: JSON.stringify({buttons: [
                      {key: '1', target: '人物'},
                      {key: '2', target: ''},
                      {key: '3', target: ''},
                      {key: '4', target: ''},
                      {key: '5', target: ''},
                    ]}),
                  });
                  let quickData = {}; try { quickData = await quickRes.json(); } catch (_) {}
                  out.allowed = {quick: {status: quickRes.status, ok: !!quickData.ok,
                    buttons: quickData.mobile_quick_buttons || []}};
                  const addRes = await window.fetch('/api/categories/add', {
                    method: 'POST', headers: {'Content-Type': 'application/json'},
                    body: JSON.stringify({name: '新分类', parent: ''}),
                  });
                  let addData = {}; try { addData = await addRes.json(); } catch (_) {}
                  out.allowed.add = {status: addRes.status, ok: !!addData.ok,
                    name: (addData.category || {}).name || ''};
                  const moveRes = await window.fetch('/api/classify', {
                    method: 'POST', headers: {'Content-Type': 'application/json'},
                    body: JSON.stringify({id: args.ids.img, target: '人物', mode: 'move'}),
                  });
                  let moveData = {}; try { moveData = await moveRes.json(); } catch (_) {}
                  const undoRes = await window.fetch('/api/undo', {
                    method: 'POST', headers: {'Content-Type': 'application/json'}, body: '{}'});
                  let undoData = {}; try { undoData = await undoRes.json(); } catch (_) {}
                  out.allowed.moveUndo = {moveStatus: moveRes.status, moveOk: !!moveData.ok,
                    undoStatus: undoRes.status, undoOk: !!undoData.ok};
                  // setup 已收藏过 日落.jpg（Item 113 起重复收藏幂等），这里用未收藏的视频验证新复制+撤回
                  const favRes = await window.fetch('/api/favorite', {
                    method: 'POST', headers: {'Content-Type': 'application/json'},
                    body: JSON.stringify({ids: [args.ids.video]}),
                  });
                  let favData = {}; try { favData = await favRes.json(); } catch (_) {}
                  const favUndoRes = await window.fetch('/api/undo', {
                    method: 'POST', headers: {'Content-Type': 'application/json'},
                    body: '{}',
                  });
                  let favUndoData = {}; try { favUndoData = await favUndoRes.json(); } catch (_) {}
                  out.allowed.favorite = {status: favRes.status, ok: !!favData.ok,
                    copied: (favData.copied || []).length,
                    undoStatus: favUndoRes.status, undoOk: !!favUndoData.ok};
                  // 非白名单/高危写操作在直连适配器本地就被 403 readonly_mode 拒绝
                  const attempts = [
                    ['GET', '/api/trash', null],
                    ['GET', '/api/lan/info', null],
                    ['POST', '/api/trash/empty', {confirm: true}],
                    ['POST', '/api/trash/restore', {ids: [args.ids.img]}],
                    ['POST', '/api/settings', {retention_days: 7}],
                    ['POST', '/api/categories', {categories: []}],
                    ['POST', '/api/category/delete', {slot: '1'}],
                    ['DELETE', '/api/file?id=' + encodeURIComponent(args.ids.img), null],
                  ];
                  out.denied = [];
                  for (const [method, path, body] of attempts) {
                    const res = await window.fetch(path, {
                      method,
                      headers: method === 'GET' ? {} : {'Content-Type': 'application/json', 'X-PhotoSorter': '1'},
                      body: body == null ? undefined : JSON.stringify(body),
                    });
                    let data = {};
                    try { data = await res.json(); } catch (_) {}
                    out.denied.push({method, path, status: res.status, error: data.error || ''});
                  }
                  return out;
                }""", {"ids": ids})
            self.assertEqual(api_result["thumb"]["status"], 200)
            self.assertGreater(api_result["thumb"]["size"], 50)
            self.assertEqual(api_result["image"]["status"], 200)
            self.assertEqual(api_result["image"]["size"], len(img_bytes))
            self.assertEqual(api_result["image"]["sha"], hashlib.sha256(img_bytes).hexdigest())
            self.assertEqual(api_result["videoRange"]["status"], 206)
            self.assertEqual(api_result["videoRange"]["size"], 1024)
            self.assertEqual(api_result["videoRange"]["contentRange"],
                             "bytes 0-1023/%d" % len(video_bytes))
            self.assertEqual(api_result["videoRange"]["sha"],
                             hashlib.sha256(video_bytes[:1024]).hexdigest())
            for item in api_result["denied"]:
                self.assertEqual(item["status"], 403, item)
                self.assertEqual(item["error"], "readonly_mode", item)
            allowed = api_result["allowed"]
            self.assertEqual(allowed["quick"]["status"], 200, allowed)
            self.assertTrue(allowed["quick"]["ok"], allowed)
            self.assertEqual(len(allowed["quick"]["buttons"]), 5, allowed)
            self.assertEqual(allowed["quick"]["buttons"][0]["key"], "1", allowed)
            self.assertEqual(allowed["quick"]["buttons"][0]["target"], "人物", allowed)
            self.assertEqual(allowed["quick"]["buttons"][2]["target"], "", allowed)
            self.assertEqual(allowed["add"]["status"], 200, allowed)
            self.assertEqual(allowed["add"]["name"], "新分类", allowed)
            self.assertEqual(allowed["moveUndo"]["moveStatus"], 200, allowed)
            self.assertTrue(allowed["moveUndo"]["moveOk"], allowed)
            self.assertEqual(allowed["moveUndo"]["undoStatus"], 200, allowed)
            self.assertTrue(allowed["moveUndo"]["undoOk"], allowed)
            self.assertTrue((lib / "日落.jpg").is_file(), "classify 后 undo 应恢复原文件")
            self.assertEqual(allowed["favorite"]["status"], 200, allowed)
            self.assertTrue(allowed["favorite"]["ok"], allowed)
            self.assertEqual(allowed["favorite"]["copied"], 1, allowed)
            self.assertEqual(allowed["favorite"]["undoStatus"], 200, allowed)
            self.assertTrue(allowed["favorite"]["undoOk"], allowed)

            # 浏览器下载走直连适配器 → 字节一致
            page.evaluate(
                "async (p) => { await window.P2PClient.downloadPhoto(p); }",
                {"id": ids["img"], "name": "日落.jpg", "media_type": "image"})
            deadline = time.time() + 15
            while time.time() < deadline and not downloads:
                page.wait_for_timeout(50)
            self.assertTrue(downloads, "直连下载未触发浏览器下载事件")
            dl_bytes = Path(downloads[0].path()).read_bytes()
            self.assertEqual(hashlib.sha256(dl_bytes).hexdigest(),
                             hashlib.sha256(img_bytes).hexdigest())

            # 直连适配器允许 POST /api/trash（带 X-PhotoSorter + Bearer + Origin appassets）
            trash_res = page.evaluate(
                """async (id) => {
                  const res = await window.fetch('/api/trash', {
                    method: 'POST',
                    headers: {'Content-Type': 'application/json', 'X-PhotoSorter': '1'},
                    body: JSON.stringify({ids: [id]}),
                  });
                  let data = {}; try { data = await res.json(); } catch (_) {}
                  return {status: res.status, ok: !!data.ok, trashed: (data.trashed || []).length,
                          total: data.counts ? data.counts.total : null};
                }""", ids["other"])
            self.assertEqual(trash_res["status"], 200, trash_res)
            self.assertTrue(trash_res["ok"])
            self.assertEqual(trash_res["trashed"], 1)
            self.assertEqual(state.counts()["total"], 5)
            self.assertFalse((lib / "海边.jpg").exists())
            self.assertTrue((lib / ".photo-sorter-trash" / "index.json").is_file())
            self.assertEqual(errors, [], "APK 原地直连页面出现 JS 错误：%s" % errors)
            # 入口页实际脚本：默认勾选不勾 → 目标 URL 不带 p2p；勾选后才带
            epage = ctx.new_page()
            epage.goto((ROOT / "android" / "app" / "src" / "main" / "mobile-entry.html").as_uri(),
                       wait_until="load", timeout=15000)
            entry_info = epage.evaluate(
                """() => {
                  const box = document.getElementById('only-p2p');
                  const def = new URL(window.__psEntryBuildUrl('http://127.0.0.1:8799', 'ABC123', false),
                                      location.href);
                  const forced = new URL(window.__psEntryBuildUrl('http://127.0.0.1:8799', 'ABC123', true),
                                         location.href);
                  return {checked: box.checked, defSearch: def.search, forceSearch: forced.search};
                }""")
            epage.close()
            self.assertFalse(entry_info["checked"])
            self.assertNotIn("p2p=", entry_info["defSearch"])
            self.assertIn("mobile=1", entry_info["defSearch"])
            self.assertIn("bridge=", entry_info["defSearch"])
            self.assertIn("p2p=1", entry_info["forceSearch"])
        finally:
            if ctx is not None:
                try: ctx.close()
                except Exception: pass
            if browser is not None:
                try: browser.close()
                except Exception: pass
            if pw is not None:
                try: pw.stop()
                except Exception: pass
            if bhttpd is not None:
                try:
                    bhttpd.shutdown(); bhttpd.server_close()
                except Exception: pass
            if httpd is not None:
                try:
                    httpd.shutdown(); httpd.server_close()
                except Exception: pass
            shutil.rmtree(tmp, ignore_errors=True)


class PersistentPairingTests(unittest.TestCase):
    """固定配对码 / host_secret / PIN 持久化，重启同码续期，409 换码，手动重置。"""

    @staticmethod
    def _bridge(store):
        httpd = bridge_server.make_bridge_server("127.0.0.1", 0, store=store)
        thread = threading.Thread(target=httpd.serve_forever,
                                  kwargs={"poll_interval": 0.05}, daemon=True)
        thread.start()
        return httpd, "http://127.0.0.1:%d" % int(httpd.server_address[1])

    @staticmethod
    def _resolve(bridge_url, code):
        try:
            with urllib.request.urlopen(
                    "%s/bridge/resolve?code=%s" % (bridge_url, code), timeout=3) as r:
                return r.status, json.loads(r.read().decode("utf-8"))
        except urllib.error.HTTPError as exc:
            return exc.code, {}

    def test_pair_code_and_pin_persist_across_host_restart_and_room_expiry(self):
        tmp = Path(tempfile.mkdtemp(prefix="p2p-persist-"))
        now = [5000.0]
        store = bridge_server.BridgeStore(ttl=120, clock=lambda: now[0], stun_urls=())
        bhttpd, bridge_url = self._bridge(store)
        hosts = []
        try:
            home = tmp / "home"
            identity = lan_access.MobileIdentity(home).load_or_create()
            code0, pin0, secret0 = identity.pair_code, identity.pin, identity.host_secret
            host1 = p2p_host.P2PHost(
                10001, bridge_url, pin=identity.pin, identity=identity,
                launch_browser=False, ttl=120, heartbeat_interval=9999,
                candidates=["http://192.168.1.10:10001/"])
            hosts.append(host1)
            reg1 = host1.register()
            self.assertTrue(reg1["ok"], reg1)
            self.assertEqual(host1.code, code0)                 # 首次登记就是持久化的码
            self.assertEqual(host1.status_payload()["pin"], pin0)
            self.assertTrue(host1.status_payload()["code_persisted"])
            self.assertEqual(self._resolve(bridge_url, code0)[0], 200)
            host1.stop()

            # “重启”：从磁盘重新加载身份，用同一配对码 + 同一 host_secret 重新登记 → 同码续期
            identity2 = lan_access.MobileIdentity(home).load_or_create()
            self.assertEqual((identity2.pair_code, identity2.host_secret, identity2.pin),
                             (code0, secret0, pin0))
            host2 = p2p_host.P2PHost(
                10001, bridge_url, pin=identity2.pin, identity=identity2,
                launch_browser=False, ttl=120, heartbeat_interval=9999,
                candidates=["http://192.168.1.10:10001/"])
            hosts.append(host2)
            reg2 = host2.register()
            self.assertTrue(reg2["ok"], reg2)
            self.assertEqual(host2.code, code0)
            status, data = self._resolve(bridge_url, code0)
            self.assertEqual(status, 200)
            self.assertIn("http://192.168.1.10:10001/", data["candidates"])

            # 房间过期后：refresh 遇到 404 → 用原码原 secret 重新登记，配对码不变
            now[0] += 600.0
            store.purge_expired()
            self.assertEqual(self._resolve(bridge_url, code0)[0], 404)
            ref = host2.refresh()
            self.assertTrue(ref["ok"], ref)
            self.assertEqual(host2.code, code0)
            self.assertEqual(self._resolve(bridge_url, code0)[0], 200)
        finally:
            for host in hosts:
                try:
                    host.stop()
                except Exception:
                    pass
            bhttpd.shutdown()
            bhttpd.server_close()
            shutil.rmtree(tmp, ignore_errors=True)

    def test_code_collision_switches_to_new_code_and_persists(self):
        tmp = Path(tempfile.mkdtemp(prefix="p2p-collision-"))
        store = bridge_server.BridgeStore(ttl=120, stun_urls=())
        bhttpd, bridge_url = self._bridge(store)
        host = None
        try:
            home = tmp / "home"
            identity = lan_access.MobileIdentity(home).load_or_create()
            old_code = identity.pair_code
            # 公共桥接上这个码已被别人的 secret 占着 → 409
            req = urllib.request.Request(
                bridge_url + "/bridge/register",
                data=json.dumps({"code": old_code, "candidates": ["http://10.9.9.9:1/"],
                                 "secret": "f" * 32, "ttl": 120}).encode(),
                headers={"Content-Type": "application/json"}, method="POST")
            with urllib.request.urlopen(req, timeout=5) as r:
                self.assertEqual(r.status, 200)
            host = p2p_host.P2PHost(10002, bridge_url, pin=identity.pin, identity=identity,
                                    launch_browser=False, ttl=120, heartbeat_interval=9999,
                                    candidates=["http://192.168.1.10:10002/"])
            reg = host.register()
            self.assertTrue(reg["ok"], reg)
            self.assertNotEqual(host.code, old_code)
            self.assertEqual(identity.pair_code, host.code)
            self.assertEqual(lan_access.MobileIdentity(home).load_or_create().pair_code,
                             host.code)
            self.assertEqual(self._resolve(bridge_url, host.code)[0], 200)
        finally:
            if host is not None:
                try:
                    host.stop()
                except Exception:
                    pass
            bhttpd.shutdown()
            bhttpd.server_close()
            shutil.rmtree(tmp, ignore_errors=True)

    def test_reset_code_endpoint_changes_code_and_persists(self):
        tmp = Path(tempfile.mkdtemp(prefix="p2p-reset-"))
        try:
            home = tmp / "home"
            paths.ensure_app_dirs(home)
            store = bridge_server.BridgeStore(ttl=120, stun_urls=())
            bhttpd, bridge_url = self._bridge(store)
            httpd = None
            host = None
            try:
                state = server.AppState(paths.config_file(home), home,
                                        log=lambda _m: None, load_last=False)
                state.mobile_identity = lan_access.MobileIdentity(home).load_or_create()
                identity = state.mobile_identity
                httpd = server.make_server(state, port=0)
                port = int(httpd.server_address[1])
                hthread = threading.Thread(target=httpd.serve_forever,
                                           kwargs={"poll_interval": 0.05}, daemon=True)
                hthread.start()
                host = p2p_host.P2PHost(port, bridge_url, pin=identity.pin, identity=identity,
                                        launch_browser=False, ttl=120, heartbeat_interval=9999,
                                        candidates=["http://192.168.1.10:%d/" % port])
                httpd.p2p_host = host
                host.register()
                old_code = host.code
                req = urllib.request.Request(
                    "http://127.0.0.1:%d/api/p2p/reset-code" % port, data=b"{}",
                    headers={"Content-Type": "application/json", "X-PhotoSorter": "1"},
                    method="POST")
                with urllib.request.urlopen(req, timeout=10) as r:
                    data = json.loads(r.read().decode("utf-8"))
                self.assertTrue(data.get("ok"), data)
                self.assertNotEqual(data["code"], old_code)
                self.assertEqual(data["code"], identity.pair_code)
                self.assertEqual(lan_access.MobileIdentity(home).load_or_create().pair_code,
                                 data["code"])
                self.assertEqual(self._resolve(bridge_url, data["code"])[0], 200)
                self.assertEqual(self._resolve(bridge_url, old_code)[0], 404)
            finally:
                if host is not None:
                    try:
                        host.stop()
                    except Exception:
                        pass
                if httpd is not None:
                    httpd.shutdown()
                    httpd.server_close()
                bhttpd.shutdown()
                bhttpd.server_close()
        finally:
            shutil.rmtree(tmp, ignore_errors=True)


class MobileClientJsBehaviourTests(unittest.TestCase):
    """前端纯逻辑（Playwright/msedge）：连接状态文案、虚拟网卡候选排序、入口页自动重连。"""

    def _start_static(self, root: Path):
        class Quiet(http.server.SimpleHTTPRequestHandler):
            def log_message(self, *args):
                return
        handler = functools.partial(Quiet, directory=str(root))
        httpd = http.server.ThreadingHTTPServer(("127.0.0.1", 0), handler)
        httpd.daemon_threads = True
        thread = threading.Thread(target=httpd.serve_forever,
                                  kwargs={"poll_interval": 0.05}, daemon=True)
        thread.start()
        return httpd, int(httpd.server_address[1])

    def test_connection_labels_ranking_and_entry_autoresume(self):
        try:
            from playwright.sync_api import sync_playwright
        except Exception as exc:                                # noqa: BLE001
            raise unittest.SkipTest("缺少 Playwright：%s" % exc)
        if not p2p_host.find_edge():
            raise unittest.SkipTest("找不到 msedge.exe")
        pw = None
        browser = None
        httpd = None
        tmp = None
        try:
            tmp = Path(tempfile.mkdtemp(prefix="photo-mobile-js-"))
            (tmp / "entry.html").write_text(
                (ROOT / "android" / "app" / "src" / "main" / "mobile-entry.html")
                .read_text(encoding="utf-8"), encoding="utf-8")
            (tmp / "index.html").write_text(
                "<!doctype html><meta charset='utf-8'><body>stub index</body>", encoding="utf-8")
            httpd, port = self._start_static(tmp)
            base = "http://127.0.0.1:%d" % port
            pw = sync_playwright().start()
            browser = pw.chromium.launch(channel="msedge", headless=True)

            # 1) 连接状态文案 + 候选排序（直接加载真实 p2p_client.js）
            ctx = browser.new_context()
            page = ctx.new_page()
            page.goto((ROOT / "web" / "index.html").as_uri(), wait_until="load", timeout=15000)
            info = page.evaluate("""() => {
              const P = window.P2PClient;
              const ranked = P.rankCandidates([
                {url: 'http://172.16.0.7:8795/', virtual: true},
                {url: 'http://[2408:8207::1]:8795/'},
                {url: 'http://192.168.1.10:8795/'},
              ]).map((x) => x.url);
              const inst = P.create({bridgeUrl: 'http://127.0.0.1:9', code: 'ABC123', setCurrent: true});
              const set = (patch) => Object.assign(inst, {
                connected: true, mode: 'direct', directUrl: 'http://192.168.1.10:8795/',
                authOk: true, failedReason: '', retrying: false}, patch);
              const out = {ranked};
              set({});
              out.lan = P.connectionInfo().text;
              set({directUrl: 'http://[2408:8207::1]:8795/'});
              out.ipv6 = P.connectionInfo().text;
              set({mode: 'p2p', directUrl: ''});
              out.p2p = P.connectionInfo().text;
              set({mode: 'native', directUrl: '', authOk: true});
              out.native = P.connectionInfo().text;
              set({connected: false, failedReason: 'pair_code'});
              out.bad = P.connectionInfo().text;
              set({connected: false, retrying: true});
              out.retry = P.connectionInfo().text;
              set({connected: false, retrying: false, failedReason: ''});
              inst._reconnecting = {};
              out.reconnecting = P.connectionInfo().text;
              inst._reconnecting = null;
              out.hasReconnect = typeof inst.reconnect === 'function';
              return out;
            }""")
            ctx.close()
            self.assertEqual(info["ranked"], [
                "http://192.168.1.10:8795/", "http://[2408:8207::1]:8795/",
                "http://172.16.0.7:8795/"])
            self.assertEqual(info["lan"], "局域网直连")
            self.assertEqual(info["ipv6"], "IPv6 直连")
            self.assertEqual(info["p2p"], "P2P 直连")
            self.assertEqual(info["native"], "⚡ 原生加密直连")
            self.assertEqual(info["bad"], "配对码失效，请重新输入")
            self.assertIn("重试", info["retry"])
            self.assertIn("重新连接", info["reconnecting"])
            self.assertTrue(info["hasReconnect"])

            # 2) 入口页：记住 bridge+code+PIN → 自动跳到 index.html?mobile=1&readonly=1&bridge&code，不带 p2p=1
            ctx2 = browser.new_context()
            ctx2.add_init_script("""
              try {
                localStorage.setItem('ps_apk_bridge_url', 'https://your-bridge.example.com:8799');
                localStorage.setItem('ps_apk_code', '474493');
                localStorage.setItem('ps_p2p_pin:474493', '135790');
              } catch (_) {}
            """)
            ep = ctx2.new_page()
            ep.goto(base + "/entry.html", wait_until="load", timeout=15000)
            ep.wait_for_url("**/index.html?**", timeout=8000)
            target = ep.url
            ctx2.close()

            # 3) 配对码失效回来：提示重新登记，但保留已填的搭桥地址/配对码/PIN 输入框、不自动跳转
            ctx3 = browser.new_context()
            ctx3.add_init_script("""
              try {
                localStorage.setItem('ps_apk_bridge_url', 'https://your-bridge.example.com:8799');
                localStorage.setItem('ps_apk_code', '474493');
                localStorage.setItem('ps_p2p_pin:474493', '135790');
              } catch (_) {}
            """)
            ep3 = ctx3.new_page()
            ep3.goto(base + "/entry.html?reason=pair_code", wait_until="load", timeout=15000)
            ep3.wait_for_timeout(400)
            invalid = ep3.evaluate("""() => ({
              url: location.href,
              status: (document.getElementById('entry-status') || {}).textContent || '',
              storedCode: localStorage.getItem('ps_apk_code') || '',
              storedPin: localStorage.getItem('ps_p2p_pin:474493') || '',
              bridge: (document.getElementById('bridge-url') || {}).value || '',
              code: (document.getElementById('pair-code') || {}).value || '',
              pin: (document.getElementById('pin-code') || {}).value || '',
            })""")
            ctx3.close()
        finally:
            if httpd is not None:
                httpd.shutdown()
                httpd.server_close()
            if browser is not None:
                try:
                    browser.close()
                except Exception:
                    pass
            if pw is not None:
                try:
                    pw.stop()
                except Exception:
                    pass
            if tmp is not None:
                shutil.rmtree(tmp, ignore_errors=True)

        parsed = urllib.parse.urlsplit(target)
        q = urllib.parse.parse_qs(parsed.query)
        self.assertEqual(parsed.path, "/index.html")
        self.assertEqual(q.get("mobile"), ["1"])
        self.assertEqual(q.get("readonly"), ["1"])
        self.assertEqual(q.get("code"), ["474493"])
        self.assertEqual(q.get("bridge"), ["https://your-bridge.example.com:8799"])
        self.assertNotIn("p2p", q)                                 # 不再写死 p2p=1
        self.assertIn("/entry.html", invalid["url"])
        self.assertIn("配对码失效", invalid["status"])
        # Item 90 Part 2：404 配对码失效不再清空已填内容，搭桥地址/配对码/PIN 三项输入框全部保留
        self.assertEqual(invalid["storedCode"], "474493")
        self.assertEqual(invalid["storedPin"], "135790")
        self.assertEqual(invalid["bridge"], "https://your-bridge.example.com:8799")
        self.assertEqual(invalid["code"], "474493")
        self.assertEqual(invalid["pin"], "135790")

    def test_item113_114_legacy_banner_boot_placeholder_and_dark_entry(self):
        try:
            from playwright.sync_api import sync_playwright
        except Exception as exc:                                # noqa: BLE001
            raise unittest.SkipTest("缺少 Playwright：%s" % exc)
        if not p2p_host.find_edge():
            raise unittest.SkipTest("找不到 msedge.exe")
        pw = None
        browser = None
        httpd = None
        httpd2 = None
        tmp = None
        try:
            httpd, port = self._start_static(ROOT)
            base = "http://127.0.0.1:%d" % port
            tmp = Path(tempfile.mkdtemp(prefix="photo-entry-113-"))
            (tmp / "entry.html").write_text(
                (ROOT / "android/app/src/main/mobile-entry.html").read_text(encoding="utf-8"),
                encoding="utf-8")
            (tmp / "index.html").write_text(
                "<!doctype html><meta charset='utf-8'><body>stub index</body>", encoding="utf-8")
            httpd2, port2 = self._start_static(tmp)
            base2 = "http://127.0.0.1:%d" % port2
            pw = sync_playwright().start()
            browser = pw.chromium.launch(channel="msedge", headless=True)

            # 1) 手机桥接上下文 + /api/state 失败：保持 #view-boot「● 连接中」，不闪 onboarding
            ctx = browser.new_context(viewport={"width": 390, "height": 844}, has_touch=True)
            page = ctx.new_page()
            page.goto(base + "/web/index.html?mobile=1&readonly=1",
                      wait_until="load", timeout=15000)
            page.wait_for_timeout(450)
            boot = page.evaluate("""() => ({
              bootHidden: document.getElementById('view-boot').classList.contains('hidden'),
              bootText: (document.getElementById('view-boot').innerText || '').trim(),
              emptyHiddenAttr: document.getElementById('view-empty').hasAttribute('hidden'),
              emptyHiddenClass: document.getElementById('view-empty').classList.contains('hidden'),
              view: window.photoSorter ? window.photoSorter.view : '',
              indexSourceHidden: document.documentElement.innerHTML.indexOf('id="view-empty" hidden') >= 0,
            })""")
            self.assertFalse(boot["bootHidden"], "桥接未就绪时应显示 boot 占位：%s" % boot)
            self.assertIn("●", boot["bootText"])
            self.assertIn("连接中", boot["bootText"])
            self.assertTrue(boot["emptyHiddenAttr"])
            self.assertTrue(boot["emptyHiddenClass"])
            self.assertEqual(boot["view"], "boot")

            # 2) 旧版电脑端 allowed_writes 缺 /api/classify、/api/favorite：中文横幅+toast
            page.evaluate("""() => {
              const P = window.P2PClient;
              P.connectionInfo = () => ({ state: 'direct', kind: 'lan', mode: 'ok', text: '局域网直连' });
              P.current = {
                mode: 'direct', directUrl: 'http://192.168.1.10:8795/',
                bridgeUrl: 'https://your-bridge.example.com:8799',
                rawRequest: async (path) => {
                  if (path === '/api/p2p/status') {
                    return new Response(JSON.stringify({ ok: true, enabled: true,
                      allowed_writes: ['POST /api/trash'],
                      mobile_actions: ['browse', 'download', 'delete_to_trash'] }),
                      { status: 200, headers: { 'Content-Type': 'application/json' } });
                  }
                  return new Response('{}', { status: 404 });
                },
              };
            }""")
            legacy_res = page.evaluate(
                "async () => await window.PSMobile.checkHostCapabilities({ force: true })")
            self.assertTrue(legacy_res["legacy"], legacy_res)
            self.assertEqual(legacy_res["allowed_writes"], ["POST /api/trash"])
            banner = page.evaluate("""() => ({
              hidden: document.getElementById('mobile-legacy-banner').classList.contains('hidden'),
              text: (document.getElementById('mobile-legacy-banner').innerText || '').trim(),
              toast: ((document.querySelector('#toast-wrap .toast') || {}).textContent || ''),
              legacy: window.PSMobile.isLegacyHost(),
            })""")
            self.assertFalse(banner["hidden"])
            self.assertIn(Item113And114ContractTests.LEGACY_MSG, banner["text"])
            self.assertEqual(banner["toast"], Item113And114ContractTests.LEGACY_MSG)
            self.assertTrue(banner["legacy"])

            # 2b) readonly_mode / Origin 403 映射为可读中文，其它错误原样
            mapped = page.evaluate("""() => ({
              ro: window.PSMobile.mapMobileApiErrorText('readonly_mode', 403, ''),
              origin: window.PSMobile.mapMobileApiErrorText(
                '跨站请求被拒绝（Origin=https://appassets.androidplatform.net）', 403, ''),
              plain: window.PSMobile.mapMobileApiErrorText('没有这个文件', 404, ''),
            })""")
            self.assertEqual(mapped["ro"], Item113And114ContractTests.LEGACY_MSG)
            self.assertEqual(mapped["origin"], Item113And114ContractTests.LEGACY_MSG)
            self.assertEqual(mapped["plain"], "没有这个文件")

            # 2c) 连回新版电脑端（allowed_writes 含 classify/favorite）→ 横幅收起
            page.evaluate("""() => {
              window.P2PClient.current.rawRequest = async () => new Response(
                JSON.stringify({ ok: true, enabled: true,
                  allowed_writes: ['POST /api/trash', 'POST /api/favorite',
                    'POST /api/classify', 'POST /api/classify-batch'],
                  mobile_actions: ['browse', 'favorite', 'classify'] }),
                { status: 200, headers: { 'Content-Type': 'application/json' } });
            }""")
            fresh = page.evaluate(
                "async () => await window.PSMobile.checkHostCapabilities({ force: true })")
            self.assertFalse(fresh["legacy"], fresh)
            self.assertFalse(page.evaluate("window.PSMobile.isLegacyHost()"))
            self.assertTrue(page.evaluate(
                "document.getElementById('mobile-legacy-banner').classList.contains('hidden')"))
            ctx.close()

            # 3) mobile-entry.html：深色首帧（#0A0A0C）+ manual=1 不自动跳转
            ctx2 = browser.new_context(viewport={"width": 390, "height": 844})
            ctx2.add_init_script("""
              try {
                localStorage.setItem('ps_theme_mode', 'dark');
                localStorage.setItem('ps_apk_bridge_url', 'https://your-bridge.example.com:8799');
                localStorage.setItem('ps_apk_code', '474493');
                localStorage.setItem('ps_p2p_pin:474493', '135790');
              } catch (_) {}
            """)
            ep = ctx2.new_page()
            ep.goto(base2 + "/entry.html?manual=1", wait_until="load", timeout=15000)
            ep.wait_for_timeout(150)
            entry_info = ep.evaluate("""() => ({
              url: location.href,
              theme: document.documentElement.getAttribute('data-theme'),
              htmlBg: getComputedStyle(document.documentElement).backgroundColor,
              bodyBg: getComputedStyle(document.body).backgroundColor,
              status: (document.getElementById('entry-status') || {}).textContent || '',
            })""")
            self.assertTrue(entry_info["url"].endswith("/entry.html?manual=1"), entry_info)
            self.assertEqual(entry_info["theme"], "dark")
            self.assertEqual(entry_info["htmlBg"], "rgb(10, 10, 12)")
            self.assertEqual(entry_info["bodyBg"], "rgb(10, 10, 12)")
            self.assertIn("核对", entry_info["status"])
            ctx2.close()

            # 4) 无 manual / 非 pair_code 且有 PIN：head 同步 replace 到 index（无 p2p 参数）
            ctx3 = browser.new_context(viewport={"width": 390, "height": 844})
            ctx3.add_init_script("""
              try {
                localStorage.setItem('ps_apk_bridge_url', 'https://your-bridge.example.com:8799');
                localStorage.setItem('ps_apk_code', '474493');
                localStorage.setItem('ps_p2p_pin:474493', '135790');
              } catch (_) {}
            """)
            ep3 = ctx3.new_page()
            ep3.goto(base2 + "/entry.html", wait_until="load", timeout=15000)
            ep3.wait_for_url("**/index.html?**", timeout=5000)
            tgt = urllib.parse.urlsplit(ep3.url)
            tq = urllib.parse.parse_qs(tgt.query)
            ctx3.close()
            self.assertEqual(tgt.path, "/index.html")
            self.assertEqual(tq.get("mobile"), ["1"])
            self.assertEqual(tq.get("readonly"), ["1"])
            self.assertEqual(tq.get("bridge"), ["https://your-bridge.example.com:8799"])
            self.assertEqual(tq.get("code"), ["474493"])
            self.assertNotIn("p2p", tq)
        finally:
            for h in (httpd, httpd2):
                if h is not None:
                    try:
                        h.shutdown(); h.server_close()
                    except Exception:
                        pass
            if browser is not None:
                try:
                    browser.close()
                except Exception:
                    pass
            if pw is not None:
                try:
                    pw.stop()
                except Exception:
                    pass
            if tmp is not None:
                shutil.rmtree(tmp, ignore_errors=True)


if __name__ == "__main__":
    unittest.main()
