# -*- coding: utf-8 -*-
"""公共免费信令网络（public_signal.py）单元测试。

全部走内存总线 InMemoryPublicBus，不访问外网；另有一个需显式开启的真实 MQTT 冒烟测试
（环境变量 PS_TEST_PUBLIC_MQTT=1 时才跑）。
"""
from __future__ import annotations

import json
import os
import threading
import time
import unittest

import public_signal as ps


class SignalCryptoTests(unittest.TestCase):
    def test_seal_open_roundtrip_and_envelope_hides_plaintext(self):
        code = "ABCDEF123456"
        obj = {"t": "sig", "from": "client", "client_id": "c-1",
               "payload": {"type": "udp_offer", "candidates": [{"host": "203.0.113.10", "port": 5000}]}}
        topic, wire = ps.seal_signal(code, obj)
        self.assertTrue(topic.startswith(ps.TOPIC_PREFIX))
        self.assertNotIn(b"203.0.113.10", wire)
        self.assertNotIn(code.encode(), topic.encode())
        wire_obj = json.loads(wire.decode())
        self.assertEqual(wire_obj["v"], 1)
        self.assertIn("n", wire_obj)
        self.assertIn("c", wire_obj)
        self.assertEqual(ps.open_signal(code, topic, wire), obj)

    def test_wrong_code_or_tampered_or_wrong_topic_returns_none(self):
        code = "ABCDEF123456"
        topic, wire = ps.seal_signal(code, {"t": "resolve", "rid": "r1"})
        self.assertIsNone(ps.open_signal("ABCDEF123457", topic, wire))
        self.assertIsNone(ps.open_signal(code, ps.signal_topic("ZZZZZZ999999"), wire))
        tampered = bytearray(wire)
        tampered[-4] = ord("A") if tampered[-4] != ord("A") else ord("B")
        self.assertIsNone(ps.open_signal(code, topic, bytes(tampered)))
        self.assertIsNone(ps.open_signal(code, topic, b"not json"))
        self.assertIsNone(ps.open_signal(code, topic, b""))

    def test_key_is_deterministic_and_code_normalized(self):
        a = ps.derive_signal_key("abcdef123456")
        b = ps.derive_signal_key("ABCDEF123456")
        c = ps.derive_signal_key("ABCDEF123457")
        self.assertEqual(a, b)
        self.assertEqual(len(a), 32)
        self.assertNotEqual(a, c)

    def test_code_validation(self):
        self.assertEqual(ps.normalize_code(" abcdef123456 "), "ABCDEF123456")
        for bad in ("", "12345", "abc-def", "ABCDEF12345678901", None, "配对码"):
            with self.assertRaises(ps.PublicSignalError):
                ps.normalize_code(bad)


class PublicBridgeHttpTests(unittest.TestCase):
    def setUp(self):
        self.bus = ps.InMemoryPublicBus()
        self.bridge = ps.PublicBridge(transport=self.bus, clock=lambda: self.now,
                                      public_ipv4="203.0.113.10")
        self.now = 1000.0
        self.bridge.start()
        self.code = "TESTCODE24"
        self.secret = "a" * 32

    def tearDown(self):
        self.bridge.stop()

    def _register(self, code=None, secret=None):
        return self.bridge.http_post("/bridge/register", {
            "code": code or self.code, "secret": secret or self.secret, "ttl": 120,
            "candidates": ["http://192.168.1.10:8795/", "http://[2001:4860::1002]:8795/"],
        })

    def test_health_and_register_refresh_unregister(self):
        st, health = self.bridge.http_get("/bridge/health", {})
        self.assertEqual(st, 200)
        self.assertTrue(health["ok"])
        self.assertEqual(health["service"], "photo-sorter-public-signal")
        self.assertEqual(health["e2e"], "hkdf-sha256+aes-256-gcm")

        st, data = self._register()
        self.assertEqual(st, 200, data)
        self.assertEqual(data["code"], self.code)
        self.assertEqual(data["observed_ip"], "203.0.113.10")
        self.assertEqual(data["ice_servers"][0]["urls"][0], "stun:stun.miwifi.com:3478")

        # 同码同 secret 续期；同码异 secret 409
        st2, data2 = self._register(secret="b" * 32)
        self.assertEqual(st2, 409)
        st3, ref = self.bridge.http_post("/bridge/refresh", {"code": self.code, "ttl": 200},
                                         {"Authorization": "Bearer " + self.secret})
        self.assertEqual(st3, 200)
        self.assertEqual(ref["expires_in"], 200)
        st4, ref_bad = self.bridge.http_post("/bridge/refresh", {"code": self.code, "ttl": 200},
                                             {"Authorization": "Bearer " + "c" * 32})
        self.assertEqual(st4, 403)
        self.assertFalse(ref_bad["ok"])

        st5, res = self.bridge.http_get("/bridge/resolve", {"code": self.code})
        self.assertEqual(st5, 200)
        self.assertIn("http://192.168.1.10:8795/", res["candidates"])
        self.assertEqual(res["ice_servers"][0]["urls"][0], "stun:stun.miwifi.com:3478")

        st6, _ = self.bridge.http_post("/bridge/unregister", {"code": self.code},
                                       {"Authorization": "Bearer " + self.secret})
        self.assertEqual(st6, 200)
        st7, res404 = self.bridge.http_get("/bridge/resolve", {"code": self.code})
        self.assertEqual(st7, 404)
        self.assertFalse(res404["ok"])

    def test_signal_client_to_host_mailbox_and_ack(self):
        self._register()
        topic, wire = ps.seal_signal(self.code, {
            "t": "sig", "from": "client", "client_id": "c-abc",
            "payload": {"type": "udp_offer", "nonce": "n1"},
        })
        self.bus.publish(topic, wire)
        st, data = self.bridge.http_get("/bridge/signal",
                                        {"code": self.code, "role": "host", "after": "0"},
                                        {"Authorization": "Bearer " + self.secret})
        self.assertEqual(st, 200, data)
        self.assertEqual(len(data["messages"]), 1)
        msg = data["messages"][0]
        self.assertEqual(msg["client_id"], "c-abc")
        self.assertEqual(msg["payload"]["nonce"], "n1")
        self.assertEqual(data["latest_id"], 1)
        # 错误 secret 取不到宿主信箱
        st_bad, _ = self.bridge.http_get("/bridge/signal",
                                         {"code": self.code, "role": "host", "after": "0"},
                                         {"Authorization": "Bearer " + "d" * 32})
        self.assertEqual(st_bad, 403)
        # ack 清掉 <= up_to
        st2, ack = self.bridge.http_post("/bridge/signal/ack",
                                         {"code": self.code, "role": "host", "up_to": 1},
                                         {"Authorization": "Bearer " + self.secret})
        self.assertEqual(st2, 200)
        self.assertEqual(ack["removed"], 1)
        self.assertEqual(ack["queued"], 0)

    def test_signal_host_to_client_encrypted_and_requires_secret(self):
        self._register()
        received = []
        client_topic = ps.signal_topic(self.code)
        self.bus.add_subscription(client_topic, lambda t, d: received.append((t, d)))
        st, data = self.bridge.http_post("/bridge/signal", {
            "code": self.code, "from": "host", "to": "client", "client_id": "c-abc",
            "payload": {"type": "udp_answer", "candidates": [{"host": "198.51.100.7"}]},
        }, {"Authorization": "Bearer " + self.secret})
        self.assertEqual(st, 200, data)
        self.assertEqual(len(received), 1)
        topic, wire = received[0]
        self.assertNotIn(b"198.51.100.7", wire)
        obj = ps.open_signal(self.code, topic, wire)
        self.assertEqual(obj["from"], "host")
        self.assertEqual(obj["to_client"], "c-abc")
        self.assertEqual(obj["payload"]["candidates"][0]["host"], "198.51.100.7")
        # 无 secret 的 host 发布被拒
        st2, err = self.bridge.http_post("/bridge/signal", {
            "code": self.code, "from": "host", "client_id": "c-abc", "payload": {"type": "ice"},
        })
        self.assertEqual(st2, 403)

    def test_signal_client_invalid_payload_or_unknown_code_rejected(self):
        st, _ = self.bridge.http_post("/bridge/signal", {
            "code": "NOSUCHCODE1", "from": "client", "client_id": "c-1",
            "payload": {"type": "offer"},
        })
        self.assertEqual(st, 404)
        self._register()
        st2, _ = self.bridge.http_post("/bridge/signal", {
            "code": self.code, "from": "client", "client_id": "c-1", "payload": "x",
        })
        self.assertEqual(st2, 400)
        st3, _ = self.bridge.http_post("/bridge/signal", {
            "code": self.code, "from": "client", "client_id": "bad id!", "payload": {},
        })
        self.assertEqual(st3, 400)

    def test_resolve_request_over_mqtt_gets_encrypted_answer(self):
        self._register()
        replies = []
        topic = ps.signal_topic(self.code)
        self.bus.add_subscription(topic, lambda t, d: replies.append((t, d)))
        _, wire = ps.seal_signal(self.code, {"t": "resolve", "rid": "r-1"})
        self.bus.publish(topic, wire)
        answers = []
        for t, d in replies:
            obj = ps.open_signal(self.code, t, d)
            if obj and obj.get("t") == "resolve_ok":
                answers.append(obj)
        self.assertEqual(len(answers), 1)
        ans = answers[0]
        self.assertTrue(ans["ok"])
        self.assertEqual(ans["rid"], "r-1")
        self.assertEqual(ans["code"], self.code)
        self.assertIn("http://192.168.1.10:8795/", ans["candidates"])
        self.assertIn("ice_servers", ans)
        # 未知码 resolve 不得有明文可读回答
        self.assertIsNone(ps.open_signal("WRONGCODE99", topic, wire))

    def test_expired_room_purged_and_resolve_404(self):
        self._register()
        self.now = 1000.0 + 121.0
        st, data = self.bridge.http_get("/bridge/resolve", {"code": self.code})
        self.assertEqual(st, 404)
        self.assertFalse(data["ok"])
        self.assertEqual(self.bridge.health()["active_rooms"], 0)


class LiveMqttSmokeTest(unittest.TestCase):
    @unittest.skipUnless(os.environ.get("PS_TEST_PUBLIC_MQTT") == "1",
                         "需要联网：设置 PS_TEST_PUBLIC_MQTT=1 才跑真实公共 MQTT 冒烟")
    def test_real_public_broker_roundtrip_e2e(self):
        host = ps.PublicBridge(transport=ps.MqttClient(connect_timeout=8.0))
        host.start()
        client = ps.MqttClient(connect_timeout=8.0)
        client.start()
        try:
            code = "LIVETEST" + "%04d" % int(time.time() % 10000)
            st, reg = host.http_post("/bridge/register", {
                "code": code, "secret": "a" * 32, "ttl": 120,
                "candidates": ["http://192.168.1.10:8795/"]})
            self.assertEqual(st, 200, reg)
            deadline = time.time() + 12.0
            while time.time() < deadline and not client.connected and not host.transport.connected:
                time.sleep(0.2)
            got = []

            def on_msg(topic, data):
                obj = ps.open_signal(code, topic, data)
                if obj:
                    got.append(obj)

            topic = ps.signal_topic(code)
            client.add_subscription(topic, on_msg)
            time.sleep(0.8)
            # 客户端发 resolve 请求
            _, wire = ps.seal_signal(code, {"t": "resolve", "rid": "live-1"})
            client.publish(topic, wire)
            # 客户端发一条 udp_offer 信令
            _, wire2 = ps.seal_signal(code, {
                "t": "sig", "from": "client", "client_id": "live-c1",
                "payload": {"type": "udp_offer", "nonce": "live"}})
            client.publish(topic, wire2)
            deadline = time.time() + 8.0
            while time.time() < deadline:
                if any(o.get("t") == "resolve_ok" for o in got) and host.http_get(
                        "/bridge/signal", {"code": code, "role": "host", "after": "0"},
                        {"Authorization": "Bearer " + "a" * 32})[1].get("messages"):
                    break
                time.sleep(0.2)
            kinds = [o.get("t") for o in got]
            self.assertIn("resolve_ok", kinds)
            st2, polled = host.http_get("/bridge/signal",
                                        {"code": code, "role": "host", "after": "0"},
                                        {"Authorization": "Bearer " + "a" * 32})
            self.assertEqual(st2, 200)
            self.assertTrue(any(m["client_id"] == "live-c1" for m in polled["messages"]))
        finally:
            client.stop()
            host.stop()


if __name__ == "__main__":
    unittest.main()
