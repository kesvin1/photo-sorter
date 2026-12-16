# -*- coding: utf-8 -*-
r"""Item 90 Part 1 测试：PC 端原生加密 UDP 穿透通道（udp_tunnel.py）。


覆盖：
  1. Crypto 互通性：bcrypt.dll CNG Aes256Gcm（NIST 向量、AAD、篡改密文/tag/AAD 必抛异常）、
     EcdhP256 + HKDF-SHA256（RFC 5869 向量 + 固定跨端互通向量，供 Part 2 Java 对齐）；
  2. STUN RFC 5389 报文编解码 + 本地假 STUN 服务器真实 UDP 探测 + 端口预测 +1..+12；
  3. 帧编解码 / MAX_PAYLOAD 1200 / 防重放窗口（重复包、过旧包拒绝、失败不污染窗口）；
  4. 真实 UDP 回环端到端：信令（bridge_server udp_offer/udp_answer/udp_ice）→ 打洞 →
     PIN 鉴权 → 只读白名单（写路由 403 readonly_mode、仅 POST /api/trash、Range 206）；
  5. 5% 随机丢包 + 乱序 + 重复包代理下，2MB 媒体数据 + 4 路缩略图 + 并发 cancel：
     字节 SHA-256 100% 一致、有重传、防重放丢弃 > 0、发送窗口不缩死、无死锁无泄漏；
  6. PIN 错误限流（复用 LanAccess.authenticate：401 remaining 递减 → 429 retry_after →
     锁定期内正确 PIN 也拒 → 时钟推进后恢复）；
  7. 接线：bridge_server SIGNAL_TYPES 接受 udp_*（仍受 32KB / 禁媒体限制）、
     P2PHost / server.py 状态返回 udp_tunnel 端口与公钥指纹且不泄露私钥。
"""
from __future__ import annotations

import concurrent.futures
import hashlib
import heapq
import http.client
import ipaddress
import json
import os
import random
import re
import selectors
import shutil
import socket
import struct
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

ROOT = Path(__file__).resolve().parents[1]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

import bridge_server  # noqa: E402
import lan_access      # noqa: E402
import p2p_host        # noqa: E402
import paths           # noqa: E402
import server          # noqa: E402
import udp_tunnel      # noqa: E402


# --------------------------------------------------------------------------- 固定互通向量（Part 2 Java 端对齐用）
VECTOR_DA_HEX = "a228ddd36f532418b1066268d78618c721aa3a828727207bd30184483078046c"
VECTOR_DB_HEX = "371fc65d9b5d5f809ec686394da0b6b674d51abbe2c20e84e0793910b2db72e3"
VECTOR_PUB_A_HEX = (
    "0402fc40524b8e8f00de21ae6a8897f7c1ffea9c17d7031466e3fed5ab825df240"
    "01fac3e243cbc27f24b98bfca84b14945cb454b3cb82ebc7fc036a86f79432f0")
VECTOR_PUB_B_HEX = (
    "0473e10165ae3f4923da482dd575ad66a27df860319c5d1cba0014e163a34adb2a"
    "a152f4a238aacf9d1b9d402154e70de404c4feeb344221c1fe19764f4cb2d4dc")
VECTOR_HOST_NONCE_HEX = "000102030405060708090a0b0c0d0e0f"
VECTOR_CLIENT_NONCE_HEX = "101112131415161718191a1b1c1d1e1f"
VECTOR_PIN = "123456"
VECTOR_Z_HEX = "fb0bac40f0ae1f4780a42453b277b89b00aac5f46175426267c10262f790524e"
VECTOR_KEYS = {
    "prk_punch": "584c70a43448188ef6fc6b92be54996210754afda703a2e261921ff0e07bb77c",
    "prk_traffic": "c75fcfe885be7f02d5dfea8bcbbb0fb5a81dcf157f737fdc68ee8130475a0f16",
    "k_punch_c2s": "028a90a8bb3d5af9a1af7fe06f3a3441dd5e5fa53ccf62b32add65b5f5919b02",
    "k_punch_s2c": "5122031a7384482fba262ad50be298a18c445cf208e6a42923bbe872cbdff0ab",
    "k_c2s": "9715f6fc7a4ce751b8817b524d5ba942005fe098db8a3b8108775cb85bdfafec",
    "k_s2c": "319dc61f01e4146c8a5c2f49850b02b5c6fed95477759c47f4bb4033fc4a3c8e",
    "prefix_punch_c2s": "a5ea12e0",
    "prefix_punch_s2c": "e7f9a434",
    "prefix_c2s": "debe9306",
    "prefix_s2c": "9c19b850",
}
VECTOR_FP_A = "ed6df4c626e71f26f810982bb8fd46dc"

# 确定性媒体负载（2 MiB 与 ~221 KB）
BIG_BYTES = b"".join(hashlib.sha256(i.to_bytes(4, "big")).digest() for i in range(65536))
THUMBS_BYTES = b"".join(hashlib.sha1(i.to_bytes(4, "big")).digest() for i in range(6912))
BIG_SHA = hashlib.sha256(BIG_BYTES).hexdigest()
THUMBS_SHA = hashlib.sha256(THUMBS_BYTES).hexdigest()


def wait_until(fn, timeout=8.0, interval=0.02, desc="condition"):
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


def ipv6_available() -> bool:
    try:
        s = socket.socket(socket.AF_INET6, socket.SOCK_DGRAM)
        s.bind(("::1", 0))
        s.close()
        return True
    except OSError:
        return False


# --------------------------------------------------------------------------- Crypto 单测
class CryptoAesGcmTests(unittest.TestCase):
    def test_backend_is_bcrypt_cng_on_windows(self):
        if os.name == "nt":
            self.assertEqual(udp_tunnel.crypto_backend_name(), "bcrypt-cng")

    def test_nist_aes256_gcm_vectors(self):
        aead = udp_tunnel.Aes256Gcm(bytes(32))
        # NIST GCM 测试向量 1（空明文/空 AAD）
        out = aead.encrypt(bytes(12), b"", b"")
        self.assertEqual(out.hex(), "530f8afbc74536b9a963b4f1c4cb738b")
        self.assertEqual(aead.decrypt(bytes(12), out, b""), b"")
        # NIST GCM 测试向量 2（16 字节 0 明文）
        out2 = aead.encrypt(bytes(12), bytes(16), b"")
        self.assertEqual(
            out2.hex(),
            "cea7403d4d606b6e074ec5d3baf39d18d0d1c8a799996bf0265b98b5d48ab919")
        self.assertEqual(aead.decrypt(bytes(12), out2, b""), bytes(16))
        aead.close()

    def test_roundtrip_aad_and_tamper_detection(self):
        key = bytes(range(32))
        nonce = bytes(range(12))
        aad = b"PSU1"
        pt = (b"photo-sorter encrypted udp tunnel " * 80) + bytes(range(256))
        aead = udp_tunnel.Aes256Gcm(key)
        ct = aead.encrypt(nonce, pt, aad)
        self.assertEqual(len(ct), len(pt) + 16)
        self.assertEqual(aead.decrypt(nonce, ct, aad), pt)
        # 密文篡改
        bad = bytearray(ct)
        bad[0] ^= 0x01
        with self.assertRaises(udp_tunnel.CryptoError):
            aead.decrypt(nonce, bytes(bad), aad)
        # tag 篡改
        bad_tag = bytearray(ct)
        bad_tag[-1] ^= 0x80
        with self.assertRaises(udp_tunnel.CryptoError):
            aead.decrypt(nonce, bytes(bad_tag), aad)
        # AAD 篡改
        with self.assertRaises(udp_tunnel.CryptoError):
            aead.decrypt(nonce, ct, b"PSU2")
        with self.assertRaises(udp_tunnel.CryptoError):
            aead.decrypt(nonce, ct, b"")
        # nonce 篡改
        bad_nonce = bytearray(nonce)
        bad_nonce[0] ^= 0x40
        with self.assertRaises(udp_tunnel.CryptoError):
            aead.decrypt(bytes(bad_nonce), ct, aad)
        # 截断（缺 tag）
        with self.assertRaises(udp_tunnel.CryptoError):
            aead.decrypt(nonce, ct[:-1], aad)
        with self.assertRaises(udp_tunnel.CryptoError):
            aead.decrypt(nonce, ct[:10], aad)
        # 错密钥
        other = udp_tunnel.Aes256Gcm(bytes([1]) * 32)
        with self.assertRaises(udp_tunnel.CryptoError):
            other.decrypt(nonce, ct, aad)
        other.close()
        aead.close()

    def test_key_and_nonce_validation(self):
        with self.assertRaises(ValueError):
            udp_tunnel.Aes256Gcm(b"short")
        aead = udp_tunnel.Aes256Gcm(bytes(32))
        with self.assertRaises(ValueError):
            aead.encrypt(bytes(11), b"x", b"")
        with self.assertRaises(ValueError):
            aead.decrypt(bytes(13), b"x" * 20, b"")
        # 空明文 + AAD
        ct = aead.encrypt(bytes(12), b"", b"PSU1")
        self.assertEqual(len(ct), 16)
        self.assertEqual(aead.decrypt(bytes(12), ct, b"PSU1"), b"")
        aead.close()


class HkdfEcdhTests(unittest.TestCase):
    def test_hkdf_rfc5869_case1(self):
        ikm = bytes.fromhex("0b" * 22)
        salt = bytes.fromhex("000102030405060708090a0b0c")
        info = bytes.fromhex("f0f1f2f3f4f5f6f7f8f9")
        okm = udp_tunnel.hkdf_sha256(ikm, salt, info, 42)
        self.assertEqual(
            okm.hex(),
            "3cb25f25faacd57a90434f64d0362f2a2d2d0a90cf1a5a4c5db02d56ecc4c5bf"
            "34007208d5b887185865")
        self.assertEqual(udp_tunnel.hkdf_extract(salt, ikm),
                         bytes.fromhex("077709362c2e32df0ddc3f0dc47bba63"
                                       "90b6c73bb50f9c3122ec844ad7c2b3e5"))

    def test_p256_curve_reference_points_and_invalid_peers(self):
        # d=1 → 生成元 G；d=2 → 已知 2G（独立验证椭圆曲线运算）
        pub1, x1, y1 = udp_tunnel._p256_public_from_scalar(1)
        self.assertEqual(x1, udp_tunnel._P256_GX)
        self.assertEqual(y1, udp_tunnel._P256_GY)
        pub2, x2, y2 = udp_tunnel._p256_public_from_scalar(2)
        self.assertEqual(
            (x2, y2),
            (0x7cf27b188d034f7e8a52380304b51ac3c08969e277f21b35a60b48fc47669978,
             0x07775510db8ed040293d9ac69f7430dbba7dade63ce982299e04b79d227873d1))
        key = udp_tunnel.EcdhP256.from_private_scalar((1).to_bytes(32, "big"))
        self.assertEqual(key.public_key_bytes, pub1)
        peer = udp_tunnel.EcdhP256.generate()
        # 非法对端公钥：长度 / 前缀 / 不在曲线 / 坐标越界
        with self.assertRaises(ValueError):
            key.shared_secret(b"\x04" + bytes(63))
        with self.assertRaises(ValueError):
            key.shared_secret(b"\x02" + pub2[1:])
        off_curve = b"\x04" + (1).to_bytes(32, "big") + (1).to_bytes(32, "big")
        with self.assertRaises(ValueError):
            key.shared_secret(off_curve)
        with self.assertRaises(ValueError):
            key.shared_secret(b"\x04" + b"\xff" * 32 + pub2[33:])

    def test_ecdh_agreement_and_private_scalar_roundtrip(self):
        a = udp_tunnel.EcdhP256.generate()
        b = udp_tunnel.EcdhP256.generate()
        self.assertEqual(len(a.public_key_bytes), 65)
        self.assertEqual(a.public_key_bytes[0], 0x04)
        s1 = a.shared_secret(b.public_key_bytes)
        s2 = b.shared_secret(a.public_key_bytes)
        self.assertEqual(s1, s2)
        self.assertEqual(len(s1), 32)
        scalar = a.export_private_scalar()
        self.assertEqual(len(scalar), 32)
        a2 = udp_tunnel.EcdhP256.from_private_scalar(scalar)
        self.assertEqual(a2.public_key_bytes, a.public_key_bytes)
        self.assertEqual(a2.shared_secret(b.public_key_bytes), s1)
        self.assertEqual(udp_tunnel.public_key_fingerprint(a.public_key_bytes),
                         hashlib.sha256(a.public_key_bytes).hexdigest()[:32])
        with self.assertRaises(ValueError):
            udp_tunnel.EcdhP256.from_private_scalar(b"\x00" * 32)
        a.close()
        b.close()
        a2.close()

    def test_fixed_cross_platform_interop_vector(self):
        """Part 2 Android Java 端必须能复现本组固定向量（见 docs/udp_tunnel_protocol.md）。"""
        a = udp_tunnel.EcdhP256.from_private_scalar(VECTOR_DA_HEX)
        b = udp_tunnel.EcdhP256.from_private_scalar(VECTOR_DB_HEX)
        self.assertEqual(a.public_key_bytes.hex(), VECTOR_PUB_A_HEX)
        self.assertEqual(b.public_key_bytes.hex(), VECTOR_PUB_B_HEX)
        self.assertEqual(udp_tunnel.public_key_fingerprint(a.public_key_bytes), VECTOR_FP_A)
        z_ab = a.shared_secret(b.public_key_bytes)
        z_ba = b.shared_secret(a.public_key_bytes)
        self.assertEqual(z_ab, z_ba)
        self.assertEqual(z_ab.hex(), VECTOR_Z_HEX)
        keys = udp_tunnel.derive_udp_session_keys(
            z_ab, VECTOR_PIN, bytes.fromhex(VECTOR_HOST_NONCE_HEX),
            bytes.fromhex(VECTOR_CLIENT_NONCE_HEX))
        for name, expected in VECTOR_KEYS.items():
            self.assertEqual(keys[name].hex(), expected, name)
        a.close()
        b.close()

    def test_pin_changes_traffic_keys_but_not_punch_keys(self):
        z = bytes.fromhex(VECTOR_Z_HEX)
        hn = bytes.fromhex(VECTOR_HOST_NONCE_HEX)
        cn = bytes.fromhex(VECTOR_CLIENT_NONCE_HEX)
        good = udp_tunnel.derive_udp_session_keys(z, "123456", hn, cn)
        bad = udp_tunnel.derive_udp_session_keys(z, "654321", hn, cn)
        self.assertNotEqual(good["k_c2s"], bad["k_c2s"])
        self.assertNotEqual(good["k_s2c"], bad["k_s2c"])
        # PUNCH 密钥与全部 nonce prefix 不含 PIN（prefix 仅作会话路由标签，不泄露 PIN）
        self.assertEqual(good["k_punch_c2s"], bad["k_punch_c2s"])
        self.assertEqual(good["k_punch_s2c"], bad["k_punch_s2c"])
        self.assertEqual(good["prefix_punch_c2s"], bad["prefix_punch_c2s"])
        self.assertEqual(good["prefix_c2s"], bad["prefix_c2s"])
        self.assertEqual(good["prefix_s2c"], bad["prefix_s2c"])
        with self.assertRaises(ValueError):
            udp_tunnel.derive_udp_session_keys(z, "12345", hn, cn)
        with self.assertRaises(ValueError):
            udp_tunnel.derive_udp_session_keys(z[:31], "123456", hn, cn)
        with self.assertRaises(ValueError):
            udp_tunnel.derive_udp_session_keys(z, "123456", hn[:15], cn)


# --------------------------------------------------------------------------- STUN 单测
def build_stun_success(txid: bytes, ip: str, port: int, *, xor: bool = True) -> bytes:
    addr = ipaddress.ip_address(ip)
    family = 0x01 if isinstance(addr, ipaddress.IPv4Address) else 0x02
    raw = addr.packed
    if xor:
        port_v = int(port) ^ (udp_tunnel.STUN_MAGIC_COOKIE >> 16)
        mask = udp_tunnel.STUN_MAGIC_BYTES + txid
        raw = bytes(a ^ b for a, b in zip(raw, mask[:len(raw)]))
        attr_type = udp_tunnel.STUN_ATTR_XOR_MAPPED_ADDRESS
    else:
        port_v = int(port)
        attr_type = udp_tunnel.STUN_ATTR_MAPPED_ADDRESS
    value = struct.pack(">BBH", 0, family, port_v) + raw
    attr = struct.pack(">HH", attr_type, len(value)) + value
    if len(value) % 4:
        attr += b"\x00" * (4 - len(value) % 4)
    header = struct.pack(">HHI", udp_tunnel.STUN_BINDING_SUCCESS, len(attr),
                         udp_tunnel.STUN_MAGIC_COOKIE) + txid
    return header + attr


class StunTests(unittest.TestCase):
    def test_build_binding_request_format(self):
        req, txid = udp_tunnel.build_stun_binding_request()
        self.assertEqual(len(req), 20)
        self.assertEqual(len(txid), 12)
        msg_type, msg_len, cookie = struct.unpack(">HHI", req[:8])
        self.assertEqual(msg_type, 0x0001)
        self.assertEqual(msg_len, 0)
        self.assertEqual(cookie, 0x2112A442)
        self.assertEqual(req[8:], txid)
        self.assertTrue(udp_tunnel.is_stun_message(req))
        self.assertFalse(udp_tunnel.is_stun_message(b"\x00" * 30))
        self.assertFalse(udp_tunnel.is_stun_message(b"\x00" * 10))
        fixed = bytes(range(12))
        req2, txid2 = udp_tunnel.build_stun_binding_request(fixed)
        self.assertEqual(txid2, fixed)
        self.assertEqual(req2[8:], fixed)
        with self.assertRaises(ValueError):
            udp_tunnel.build_stun_binding_request(b"short")

    def test_parse_xor_mapped_ipv4_and_ipv6_and_mapped_fallback(self):
        txid = bytes(range(100, 112))
        data4 = build_stun_success(txid, "203.0.113.7", 54321)
        res = udp_tunnel.parse_stun_binding_response(data4, expected_txid=txid)
        self.assertEqual((res["family"], res["ip"], res["port"], res["xor"]),
                         ("ipv4", "203.0.113.7", 54321, True))
        data6 = build_stun_success(txid, "2001:db8::1", 40000)
        res6 = udp_tunnel.parse_stun_binding_response(data6)
        self.assertEqual((res6["family"], res6["ip"], res6["port"]),
                         ("ipv6", "2001:db8::1", 40000))
        plain = build_stun_success(txid, "198.51.100.9", 3478, xor=False)
        resp = udp_tunnel.parse_stun_binding_response(plain)
        self.assertEqual((resp["family"], resp["ip"], resp["port"], resp["xor"]),
                         ("ipv4", "198.51.100.9", 3478, False))
        with self.assertRaises(udp_tunnel.StunError):
            udp_tunnel.parse_stun_binding_response(data4, expected_txid=b"\x00" * 12)
        with self.assertRaises(udp_tunnel.StunError):
            udp_tunnel.parse_stun_binding_response(data4[:16])
        bad_cookie = bytearray(data4)
        bad_cookie[4] ^= 0xFF
        with self.assertRaises(udp_tunnel.StunError):
            udp_tunnel.parse_stun_binding_response(bytes(bad_cookie))
        bad_type = bytearray(data4)
        bad_type[1] = 0x11
        with self.assertRaises(udp_tunnel.StunError):
            udp_tunnel.parse_stun_binding_response(bytes(bad_type))
        # 只有未知属性 → 缺 MAPPED 报错
        unknown = struct.pack(">HHI", 0x0101, 4, 0x2112A442) + txid + struct.pack(">HH", 0x9999, 0)
        with self.assertRaises(udp_tunnel.StunError):
            udp_tunnel.parse_stun_binding_response(unknown)

    def test_parse_stun_server_url(self):
        self.assertEqual(udp_tunnel.parse_stun_server_url("stun:stun.l.google.com:19302"),
                         ("stun.l.google.com", 19302))
        self.assertEqual(udp_tunnel.parse_stun_server_url("stun:stun.miwifi.com:3478"),
                         ("stun.miwifi.com", 3478))
        self.assertEqual(udp_tunnel.parse_stun_server_url("stun:[2001:db8::1]:3479"),
                         ("2001:db8::1", 3479))
        self.assertEqual(udp_tunnel.parse_stun_server_url("stun.example.com"),
                         ("stun.example.com", 3478))
        with self.assertRaises(ValueError):
            udp_tunnel.parse_stun_server_url("")

    def test_udp_punch_host_stun_probe_with_fake_server(self):
        server_sock = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
        server_sock.bind(("127.0.0.1", 0))
        server_sock.settimeout(0.1)
        server_port = server_sock.getsockname()[1]
        seen = []
        stop = threading.Event()

        def serve():
            while not stop.is_set():
                try:
                    data, addr = server_sock.recvfrom(2048)
                except socket.timeout:
                    continue
                except OSError:
                    break
                if len(data) < 20 or data[:2] != b"\x00\x01":
                    continue
                seen.append(addr)
                txid = data[8:20]
                # 模拟 NAT 映射：返回与本地绑定端口不同的公网 srflx 地址
                server_sock.sendto(build_stun_success(txid, "203.0.113.9", 45678), addr)

        thread = threading.Thread(target=serve, daemon=True)
        thread.start()
        punch = None
        try:
            punch = udp_tunnel.UdpPunchHost(
                listen_port=0, stun_servers=["stun:127.0.0.1:%d" % server_port],
                local_candidates=[{"host": "127.0.0.1", "port": 0, "kind": "loopback"}])
            punch.endpoint.start()
            result = punch.probe_stun(timeout=1.0)
            self.assertIn("ipv4", result)
            self.assertEqual(result["ipv4"]["ip"], "203.0.113.9")
            self.assertEqual(result["ipv4"]["port"], 45678)
            self.assertTrue(seen)
            cands = punch.candidates()
            srflx = [c for c in cands if c["kind"] == "srflx_ipv4"]
            self.assertTrue(srflx, cands)
            self.assertEqual(srflx[0]["host"], "203.0.113.9")
            self.assertEqual(srflx[0]["port"], 45678)
            self.assertTrue(any(c["host"] == "127.0.0.1" and c["kind"] == "loopback" for c in cands))
        finally:
            stop.set()
            if punch is not None:
                punch.stop()
            try:
                server_sock.close()
            except OSError:
                pass
            thread.join(timeout=1.0)

    def test_expand_punch_targets_port_prediction(self):
        cands = [
            {"host": "203.0.113.7", "port": 40000, "kind": "srflx_ipv4"},
            {"host": "192.168.0.5", "port": 41000, "kind": "lan_ipv4"},
            {"host": "2409:8a00::1", "port": 42000, "kind": "global_ipv6"},
            {"host": "203.0.113.7", "port": 40000, "kind": "srflx_ipv4"},
            {"host": "not-an-ip", "port": 1, "kind": "lan_ipv4"},
        ]
        targets = udp_tunnel.expand_punch_targets(cands)
        self.assertIn(("203.0.113.7", 40000), targets)
        for delta in range(1, 13):
            self.assertIn(("203.0.113.7", 40000 + delta), targets)
        self.assertNotIn(("203.0.113.7", 40013), targets)
        self.assertIn(("192.168.0.5", 41000), targets)
        self.assertNotIn(("192.168.0.5", 41001), targets)   # 非 srflx 不做端口预测
        self.assertIn(("2409:8a00::1", 42000), targets)
        self.assertEqual(len(targets), 15)
        # 端口上限边界
        edge = udp_tunnel.expand_punch_targets(
            [{"host": "203.0.113.7", "port": 65530, "kind": "srflx_ipv4"}])
        self.assertEqual(edge[-1], ("203.0.113.7", 65535))
        self.assertEqual(len(edge), 6)
        self.assertEqual(udp_tunnel.expand_punch_targets([]), [])


# --------------------------------------------------------------------------- 帧 / 防重放
class FrameCodecReplayTests(unittest.TestCase):
    def test_stream_frames_roundtrip(self):
        frame = udp_tunnel.encode_stream_open(
            7, "GET", "/api/file?id=big", {"Range": "bytes=0-99", "X-Test": "值"})
        self.assertLessEqual(len(frame), udp_tunnel.MAX_PAYLOAD)
        parsed = udp_tunnel.parse_frame(frame)
        self.assertEqual(parsed["type"], udp_tunnel.FRAME_STREAM_OPEN)
        self.assertEqual(parsed["stream_id"], 7)
        self.assertEqual(parsed["flavor"], udp_tunnel.STREAM_OPEN_REQUEST)
        self.assertEqual(parsed["method"], "GET")
        self.assertEqual(parsed["path"], "/api/file?id=big")
        self.assertEqual(parsed["headers"], {"Range": "bytes=0-99", "X-Test": "值"})

        resp = udp_tunnel.encode_stream_open_response(
            9, 206, {"Content-Range": "bytes 0-99/200", "Accept-Ranges": "bytes"})
        parsed_r = udp_tunnel.parse_frame(resp)
        self.assertEqual(parsed_r["flavor"], udp_tunnel.STREAM_OPEN_RESPONSE)
        self.assertEqual(parsed_r["status"], 206)
        self.assertEqual(parsed_r["headers"]["Content-Range"], "bytes 0-99/200")

        chunk = bytes(range(256)) * 3
        data = udp_tunnel.encode_stream_data(7, 123456, chunk[:udp_tunnel.MAX_DATA_CHUNK])
        parsed_d = udp_tunnel.parse_frame(data)
        self.assertEqual((parsed_d["stream_id"], parsed_d["offset"]),
                         (7, 123456))
        self.assertEqual(parsed_d["chunk"], chunk[:udp_tunnel.MAX_DATA_CHUNK])
        self.assertLessEqual(len(data), udp_tunnel.MAX_PAYLOAD)

        fin = udp_tunnel.parse_frame(udp_tunnel.encode_stream_fin(7, 2097152))
        self.assertEqual((fin["type"], fin["stream_id"], fin["total_len"]),
                         (udp_tunnel.FRAME_STREAM_FIN, 7, 2097152))
        rst = udp_tunnel.parse_frame(udp_tunnel.encode_stream_rst(7, udp_tunnel.RST_CANCEL))
        self.assertEqual((rst["stream_id"], rst["code"]), (7, 1))

    def test_control_frames_roundtrip(self):
        p = udp_tunnel.parse_frame(udp_tunnel.encode_punch(0x1122334455667788))
        self.assertEqual((p["type"], p["token"]),
                         (udp_tunnel.FRAME_PUNCH, 0x1122334455667788))
        pa = udp_tunnel.parse_frame(udp_tunnel.encode_punch_ack(0x99))
        self.assertEqual((pa["type"], pa["token"]), (udp_tunnel.FRAME_PUNCH_ACK, 0x99))
        auth = udp_tunnel.parse_frame(udp_tunnel.encode_auth("client-1"))
        self.assertEqual(auth["client_id"], "client-1")
        ok = udp_tunnel.parse_frame(udp_tunnel.encode_auth_ok(200))
        self.assertEqual(ok["status"], 200)
        fail = udp_tunnel.parse_frame(udp_tunnel.encode_auth_fail(429, 0, 60))
        self.assertEqual((fail["status"], fail["remaining"], fail["retry_after"]),
                         (429, 0, 60))
        ka = udp_tunnel.parse_frame(udp_tunnel.encode_keepalive())
        self.assertEqual(ka["type"], udp_tunnel.FRAME_KEEPALIVE)
        # SACK 掩码位序：bit i ↔ seq (ack_seq - i)，byte i//8 bit i%8（小端位序）
        bits = (1 << 0) | (1 << 3) | (1 << 255)
        raw = udp_tunnel.encode_sack(1000, bits)
        self.assertEqual(len(raw), 1 + 8 + 32)
        self.assertEqual(raw[9], 0b00001001)
        self.assertEqual(raw[9 + 31], 0x80)
        sack = udp_tunnel.parse_frame(raw)
        self.assertEqual(sack["ack_seq"], 1000)
        self.assertEqual(sack["bits"], bits)

    def test_frame_size_limits_and_validation(self):
        with self.assertRaises(udp_tunnel.ProtocolError):
            udp_tunnel.encode_stream_data(
                1, 0, bytes(udp_tunnel.MAX_DATA_CHUNK + 1))
        with self.assertRaises(udp_tunnel.ProtocolError):
            udp_tunnel.encode_stream_data(1, 0, b"")
        with self.assertRaises(udp_tunnel.ProtocolError):
            udp_tunnel.encode_stream_open(1, "GET", "/" + "a" * 1300, {})
        with self.assertRaises(udp_tunnel.ProtocolError):
            udp_tunnel.encode_stream_open(1, "GET", "/api/state", {"Bad\r\n": "x"})
        with self.assertRaises(udp_tunnel.ProtocolError):
            udp_tunnel.parse_frame(b"")
        with self.assertRaises(udp_tunnel.ProtocolError):
            udp_tunnel.parse_frame(b"\x77")
        with self.assertRaises(udp_tunnel.ProtocolError):
            udp_tunnel.parse_frame(b"\x11\x00\x00")
        with self.assertRaises(udp_tunnel.ProtocolError):
            udp_tunnel.parse_frame(b"\x10\x00\x00\x00\x01\x00\x09")

    def test_packet_cipher_nonce_replay_and_tamper(self):
        key = bytes(range(32))
        prefix = b"\x9f\xbd\xb8\x98"
        cipher = udp_tunnel.PacketCipher(key, prefix)
        d1, s1 = cipher.seal(b"hello")
        d2, s2 = cipher.seal(b"world")
        self.assertEqual((s1, s2), (1, 2))
        self.assertEqual(d1[:4], prefix)
        self.assertEqual(struct.unpack(">Q", d1[4:12])[0], 1)
        # 密文长度 = 明文长度（GCM 流密码），后附 16B tag
        self.assertEqual(len(d1), 12 + 5 + 16)
        self.assertEqual(len(d2), 12 + 5 + 16)
        # 解密端（同 key/prefix，独立实例）
        recv = udp_tunnel.PacketCipher(key, prefix)
        self.assertEqual(recv.open(d1), (b"hello", 1))
        # 重复包 → ReplayError
        with self.assertRaises(udp_tunnel.ReplayError):
            recv.open(d1)
        # 乱序（窗口内）可接受
        self.assertEqual(recv.open(d2), (b"world", 2))
        with self.assertRaises(udp_tunnel.ReplayError):
            recv.open(d2)
        # 篡改密文 / tag → CryptoError，且不污染窗口
        d3, _ = cipher.seal(b"third")
        bad = bytearray(d3)
        bad[-1] ^= 0x01
        with self.assertRaises(udp_tunnel.CryptoError):
            recv.open(bytes(bad))
        self.assertEqual(recv.open(d3), (b"third", 3))
        # 错 prefix / 错密钥
        with self.assertRaises(udp_tunnel.CryptoError):
            recv.open(b"\x00\x00\x00\x00" + d3[4:])
        wrong = udp_tunnel.PacketCipher(bytes([9]) * 32, prefix)
        d4, _ = cipher.seal(b"fourth")
        with self.assertRaises(udp_tunnel.CryptoError):
            wrong.open(d4)
        # 超大明文拒绝
        with self.assertRaises(udp_tunnel.ProtocolError):
            cipher.seal(bytes(udp_tunnel.MAX_PAYLOAD + 1))
        # 超过最大 datagram 长度
        with self.assertRaises(udp_tunnel.CryptoError):
            recv.open(b"\x00" * (udp_tunnel.MAX_DATAGRAM + 1))
        cipher.close()
        recv.close()
        wrong.close()

    def test_replay_window_old_packets_rejected(self):
        win = udp_tunnel.ReplayWindow(1024)
        self.assertFalse(win.is_fresh(0))
        self.assertFalse(win.mark(0))
        self.assertTrue(win.mark(1))
        self.assertTrue(win.mark(2000))
        self.assertFalse(win.is_fresh(2000))
        self.assertFalse(win.is_fresh(900))     # 2000-900=1100 >= 1024
        self.assertFalse(win.mark(900))
        self.assertTrue(win.is_fresh(1200))
        self.assertTrue(win.mark(1200))
        self.assertFalse(win.mark(1200))
        small = udp_tunnel.ReplayWindow(256)
        self.assertTrue(small.mark(500))
        self.assertTrue(small.is_fresh(245))
        self.assertFalse(small.is_fresh(244))
        self.assertTrue(small.mark(245))
        self.assertFalse(small.mark(245))
        # P3-1：超大 seq 跨过整个窗口时不得左移大整数（防 DoS），直接重置 bits=1
        huge = 10 ** 12
        self.assertTrue(win.mark(huge))
        self.assertFalse(win.is_fresh(huge - 1024))
        self.assertTrue(win.is_fresh(huge - 1023))
        self.assertLessEqual(win.bits.bit_length(), 1024)
        with self.assertRaises(ValueError):
            udp_tunnel.ReplayWindow(32)
        # 至少 256 包窗口
        self.assertGreaterEqual(udp_tunnel.REPLAY_WINDOW, 256)
        self.assertGreaterEqual(udp_tunnel.SACK_WINDOW, 256)


# --------------------------------------------------------------------------- 测试用上游 HTTP / 桥接 / 有损代理
class _UpstreamHandler(BaseHTTPRequestHandler):
    protocol_version = "HTTP/1.1"

    def log_message(self, *args):
        return

    def _record(self, method):
        headers = {k.lower(): v for k, v in self.headers.items()}
        self.server.requests_log.append((method, self.path, headers))

    def _send(self, status, body, ctype="application/octet-stream", headers=None):
        self.send_response(status)
        self.send_header("Content-Type", ctype)
        self.send_header("Content-Length", str(len(body)))
        for key, value in (headers or {}).items():
            self.send_header(key, value)
        self.end_headers()
        if self.command != "HEAD" and body:
            try:
                self.wfile.write(body)
            except (BrokenPipeError, ConnectionResetError, OSError):
                pass

    def do_GET(self):
        self._record("GET")
        parsed = urllib.parse.urlsplit(self.path)
        path = parsed.path
        query = urllib.parse.parse_qs(parsed.query)
        if path == "/api/state":
            self._send(200, json.dumps({"ok": True, "total": 8530}).encode("utf-8"),
                       "application/json")
            return
        if path == "/api/thumbs":
            self._send(200, THUMBS_BYTES, "image/jpeg")
            return
        if path == "/api/thumb":
            self._send(200, THUMBS_BYTES[:1024], "image/jpeg",
                       {"X-PhotoSorter-Thumb": "1"})
            return
        if path == "/api/file":
            fid = (query.get("id") or [""])[0]
            if fid == "big":
                data = BIG_BYTES
                range_header = self.headers.get("Range")
                if range_header:
                    match = re.fullmatch(r"bytes=(\d+)-(\d*)", range_header.strip())
                    if not match:
                        self._send(416, b"", headers={"Content-Range": "bytes */%d" % len(data)})
                        return
                    start = int(match.group(1))
                    end = int(match.group(2)) if match.group(2) else len(data) - 1
                    if start >= len(data) or end < start:
                        self._send(416, b"", headers={"Content-Range": "bytes */%d" % len(data)})
                        return
                    end = min(end, len(data) - 1)
                    self._send(206, data[start:end + 1],
                               "application/octet-stream",
                               {"Content-Range": "bytes %d-%d/%d" % (start, end, len(data)),
                                "Accept-Ranges": "bytes"})
                    return
                self._send(200, data, "application/octet-stream", {"Accept-Ranges": "bytes"})
                return
            if fid == "slow":
                total = 256 * 1024
                self.send_response(200)
                self.send_header("Content-Type", "application/octet-stream")
                self.send_header("Content-Length", str(total))
                self.end_headers()
                for pos in range(0, total, 4096):
                    try:
                        self.wfile.write(BIG_BYTES[pos:pos + 4096])
                        self.wfile.flush()
                    except (BrokenPipeError, ConnectionResetError, OSError):
                        self.server.slow_aborted_at = time.time()
                        return
                    time.sleep(0.03)
                return
            self._send(404, b"{}", "application/json")
            return
        self._send(404, b"{}", "application/json")

    def do_HEAD(self):
        self._record("HEAD")
        self._send(200, b"", "application/octet-stream")

    def do_POST(self):
        self._record("POST")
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
            out = {
                "ok": True,
                "trashed": data.get("ids"),
                "origin": self.headers.get("Origin"),
                "x_photo": self.headers.get("X-PhotoSorter"),
            }
            self._send(200, json.dumps(out).encode("utf-8"), "application/json")
            return
        self._send(200, b'{"ok":true}', "application/json")

    do_PUT = do_POST
    do_DELETE = do_POST
    do_PATCH = do_POST


class FakeUpstream:
    def __init__(self):
        self.httpd = ThreadingHTTPServer(("127.0.0.1", 0), _UpstreamHandler)
        self.httpd.daemon_threads = True
        self.httpd.requests_log = []
        self.httpd.slow_aborted_at = None
        self.port = int(self.httpd.server_address[1])
        self.thread = threading.Thread(
            target=self.httpd.serve_forever, kwargs={"poll_interval": 0.03}, daemon=True)
        self.thread.start()

    def close(self):
        try:
            self.httpd.shutdown()
            self.httpd.server_close()
        finally:
            self.thread.join(timeout=3)


class BridgeFixture:
    def __init__(self, ttl=120):
        self.store = bridge_server.BridgeStore(ttl=ttl, stun_urls=())
        self.httpd = bridge_server.make_bridge_server("127.0.0.1", 0, store=self.store)
        self.port = int(self.httpd.server_address[1])
        self.url = "http://127.0.0.1:%d" % self.port
        self.thread = threading.Thread(
            target=self.httpd.serve_forever, kwargs={"poll_interval": 0.03}, daemon=True)
        self.thread.start()

    def register(self, code="UDP001", secret="s" * 32):
        req = urllib.request.Request(
            self.url + "/bridge/register",
            data=json.dumps({"code": code, "candidates": ["http://127.0.0.1:9/"],
                             "secret": secret, "ttl": 120}).encode("utf-8"),
            headers={"Content-Type": "application/json"}, method="POST")
        with urllib.request.urlopen(req, timeout=5) as resp:
            data = json.loads(resp.read().decode("utf-8"))
        assert data.get("ok"), data
        return data["code"], secret

    def close(self):
        try:
            self.httpd.shutdown()
            self.httpd.server_close()
        finally:
            self.thread.join(timeout=3)


class LossyUdpProxy:
    """串在客户端与宿主之间的 UDP 转发代理：随机丢包 + 延迟乱序 + 重复包。"""

    def __init__(self, target_addr, *, drop=0.05, reorder=0.08, dup=0.015,
                 seed=20261215, max_delay=0.02):
        self.target = (str(target_addr[0]), int(target_addr[1]))
        self.drop = float(drop)
        self.reorder = float(reorder)
        self.dup = float(dup)
        self.rng = random.Random(seed)
        self.max_delay = float(max_delay)
        self.front = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
        self.front.bind(("127.0.0.1", 0))
        self.front.setblocking(False)
        self.back = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
        self.back.bind(("127.0.0.1", 0))
        self.back.setblocking(False)
        self.front_port = int(self.front.getsockname()[1])
        self.back_port = int(self.back.getsockname()[1])
        self.client_addr = None
        self.stats = {"forwarded": 0, "dropped": 0, "reordered": 0, "duplicated": 0}
        self._stop = threading.Event()
        self._heap = []
        self._thread = None
        self._seq = 0

    def start(self):
        self._thread = threading.Thread(target=self._loop, name="lossy-udp-proxy",
                                        daemon=True)
        self._thread.start()

    def stop(self):
        self._stop.set()
        if self._thread is not None and self._thread.is_alive():
            self._thread.join(timeout=1.5)
        for sock in (self.front, self.back):
            try:
                sock.close()
            except OSError:
                pass

    def _delay(self, delay, sock, dst, data):
        self._seq += 1
        heapq.heappush(self._heap, (time.monotonic() + delay, self._seq, sock, dst, data))

    def _forward(self, data, sock, dst):
        roll = self.rng.random()
        if roll < self.drop:
            self.stats["dropped"] += 1
            return
        if roll < self.drop + self.reorder:
            self.stats["reordered"] += 1
            self._delay(self.rng.uniform(0.002, self.max_delay), sock, dst, data)
        else:
            try:
                sock.sendto(data, dst)
                self.stats["forwarded"] += 1
            except OSError:
                pass
        if self.rng.random() < self.dup:
            self.stats["duplicated"] += 1
            self._delay(0.012, sock, dst, data)

    def _loop(self):
        selector = selectors.DefaultSelector()
        selector.register(self.front, selectors.EVENT_READ, "front")
        selector.register(self.back, selectors.EVENT_READ, "back")
        try:
            while not self._stop.is_set():
                for key, _mask in selector.select(0.002):
                    sock = key.fileobj
                    while True:
                        try:
                            data, addr = sock.recvfrom(65535)
                        except (BlockingIOError, InterruptedError):
                            break
                        except OSError:
                            break
                        if key.data == "front":
                            self.client_addr = (addr[0], int(addr[1]))
                            self._forward(data, self.back, self.target)
                        elif self.client_addr is not None:
                            self._forward(data, self.front, self.client_addr)
                now = time.monotonic()
                while self._heap and self._heap[0][0] <= now:
                    _when, _seq, sock, dst, data = heapq.heappop(self._heap)
                    try:
                        sock.sendto(data, dst)
                        self.stats["forwarded"] += 1
                    except OSError:
                        pass
        finally:
            try:
                selector.close()
            except Exception:                                   # noqa: BLE001
                pass


# --------------------------------------------------------------------------- 隧道端到端基类
LOOPBACK_V4 = [{"host": "127.0.0.1", "port": 0, "kind": "loopback"}]


class TunnelEnv:
    def __init__(self, pin="135790", host_kwargs=None, bridge_code="UDP001",
                 fake_clock=False):
        self.pin = pin
        self.now = [1000.0]
        self.upstream = FakeUpstream()
        self.bridge = BridgeFixture()
        self.code, self.secret = self.bridge.register(bridge_code)
        if fake_clock:
            self.lan = lan_access.LanAccess(
                enabled=False, pin=pin, loopback_trusted=False, clock=lambda: self.now[0])
        else:
            self.lan = lan_access.LanAccess(enabled=False, pin=pin, loopback_trusted=False)
        kwargs = dict(
            stun_servers=[], signal_poll_interval=0.03, punch_interval=0.05,
            keepalive_interval=0.25, punch_timeout=2.0,
            local_candidates=list(LOOPBACK_V4))
        if host_kwargs:
            kwargs.update(host_kwargs)
        self.host = udp_tunnel.UdpTunnelHost(
            self.upstream.port, lan=self.lan, bridge_url=self.bridge.url,
            code=self.code, host_secret=self.secret, **kwargs)
        self.clients = []

    def start(self):
        self.host.start()
        return self

    def make_client(self, pin=None, client_id="c-test", local_candidates=None, **kw):
        kwargs = dict(
            stun_servers=[], signal_poll_interval=0.02, offer_retry_interval=0.35,
            auth_retry_interval=0.2, punch_interval=0.05, punch_timeout=2.5,
            connect_timeout=8.0, keepalive_interval=0.25)
        if local_candidates is not None:
            kwargs["local_candidates"] = local_candidates
        else:
            kwargs["local_candidates"] = list(LOOPBACK_V4)
        kwargs.update(kw)
        client = udp_tunnel.UdpTunnelClient(
            self.bridge.url, self.code, self.pin if pin is None else pin,
            client_id=client_id, **kwargs)
        self.clients.append(client)
        return client

    def close(self):
        for client in self.clients:
            try:
                client.close()
            except Exception:                                   # noqa: BLE001
                pass
        try:
            self.host.stop()
        except Exception:                                       # noqa: BLE001
            pass
        try:
            self.bridge.close()
        except Exception:                                       # noqa: BLE001
            pass
        try:
            self.upstream.close()
        except Exception:                                       # noqa: BLE001
            pass


# --------------------------------------------------------------------------- 基础端到端
class TunnelBasicTests(unittest.TestCase):
    def setUp(self):
        self.env = TunnelEnv().start()

    def tearDown(self):
        self.env.close()

    def test_connect_status_keepalive_and_readonly_policy(self):
        env = self.env
        client = env.make_client(client_id="c-basic")
        status = client.connect()
        self.assertTrue(status["connected"])
        self.assertTrue(status["authed"])
        self.assertTrue(status["path_locked"])
        self.assertEqual(status["protocol"], udp_tunnel.UDP_PROTOCOL_NAME)
        self.assertEqual(status["version"], 1)
        self.assertIsNotNone(status["peer"])
        self.assertEqual(status["peer"][0], "127.0.0.1")

        hstatus = env.host.status_payload()
        self.assertTrue(hstatus["enabled"])
        self.assertIsInstance(hstatus["port"], int)
        self.assertGreater(hstatus["port"], 0)
        self.assertRegex(hstatus["pubkey_fingerprint"], r"^[0-9a-f]{32}$")
        self.assertEqual(hstatus["pubkey_alg"], "ECDH-P256")
        self.assertEqual(hstatus["aead"], "AES-256-GCM")
        self.assertEqual(hstatus["kdf"], "HKDF-SHA256")
        self.assertEqual(hstatus["max_payload"], 1200)
        self.assertGreaterEqual(hstatus["replay_window"], 256)
        self.assertEqual(hstatus["sessions"], 1)
        self.assertEqual(hstatus["authed_sessions"], 1)
        self.assertEqual(hstatus["protocol"], udp_tunnel.UDP_PROTOCOL_NAME)
        # 不泄露私钥 / 共享密钥 / host_secret
        serialized = json.dumps(hstatus, ensure_ascii=False)
        self.assertNotIn("host_secret", serialized)
        self.assertNotIn("private", serialized.lower())
        for forbidden in ("priv", "private_key", "k_c2s", "k_s2c", "shared_secret",
                          "host_secret", "pin"):
            self.assertNotIn(forbidden, hstatus.keys())
        cfg = env.host.host_config_payload()
        self.assertTrue(cfg["ok"])
        self.assertEqual(cfg["pubkey_fingerprint"], hstatus["pubkey_fingerprint"])
        self.assertEqual(cfg["port"], hstatus["port"])
        self.assertNotIn("host_secret", json.dumps(cfg))
        self.assertNotIn("private", json.dumps(cfg).lower())

        # 基础只读 GET
        resp = client.request("GET", "/api/state")
        self.assertEqual(resp.status, 200)
        self.assertTrue(resp.ok)
        self.assertEqual(resp.json()["total"], 8530)
        # 单缩略图（/api/thumb）也走只读白名单并保留 X-PhotoSorter-Thumb 响应头
        thumb = client.request("GET", "/api/thumb?id=a.jpg")
        self.assertEqual(thumb.status, 200)
        self.assertEqual(thumb.headers.get("X-PhotoSorter-Thumb"), "1")
        self.assertEqual(thumb.body, THUMBS_BYTES[:1024])

        # Range 206 分片
        resp = client.request("GET", "/api/file?id=big", headers={"Range": "bytes=100-355"})
        self.assertEqual(resp.status, 206)
        self.assertEqual(resp.headers.get("Content-Range"),
                         "bytes 100-355/%d" % len(BIG_BYTES))
        self.assertEqual(resp.headers.get("Accept-Ranges"), "bytes")
        self.assertEqual(resp.body, BIG_BYTES[100:356])
        # 非法 Range → 400 bad_range（不转发上游）
        denied = client.request("GET", "/api/file?id=big", headers={"Range": "bytes=abc"})
        self.assertEqual(denied.status, 400)
        self.assertEqual(denied.json()["error"], "bad_range")

        # 只读白名单：所有写/删/改与未白名单 GET 一律 403 readonly_mode
        denied_cases = [
            ("GET", "/api/trash", None, None),
            ("GET", "/api/category-defaults", None, None),
            ("GET", "/api/lan/info", None, None),
            ("POST", "/api/categories", "{}", None),
            ("POST", "/api/state", "{}", None),
            ("POST", "/api/library", "{}", None),
            ("PUT", "/api/file", "x", None),
            ("DELETE", "/api/file", None, None),
            ("PATCH", "/api/state", "{}", None),
            ("POST", "/api/trash/x", "{}", None),
        ]
        for method, path, body, headers in denied_cases:
            r = client.request(method, path, headers=headers, body=body)
            self.assertEqual(r.status, 403, (method, path, r.status, r.body[:120]))
            data = r.json()
            self.assertEqual(data["error"], "readonly_mode", (method, path))
            self.assertFalse(data["ok"])

        # 唯一放行的写操作 POST /api/trash
        r = client.request("POST", "/api/trash", body=json.dumps({"ids": ["a.jpg", "b.jpg"]}))
        self.assertEqual(r.status, 200, r.body[:200])
        data = r.json()
        self.assertTrue(data["ok"])
        self.assertEqual(data["trashed"], ["a.jpg", "b.jpg"])
        self.assertEqual(data["origin"], "http://127.0.0.1:%d" % env.upstream.port)
        self.assertEqual(data["x_photo"], "1")
        # 非法 trash body → 400 bad_request，不转发上游
        bad = client.request("POST", "/api/trash", body="not json")
        self.assertEqual(bad.status, 400)
        self.assertEqual(bad.json()["error"], "bad_request")
        bad2 = client.request("POST", "/api/trash", body=json.dumps({"ids": []}))
        self.assertEqual(bad2.status, 400)
        empty = client.request("POST", "/api/trash", body=b"")
        self.assertEqual(empty.status, 400)

        # 上游只收到合法的 /api/state、/api/file Range 与唯一一次 POST /api/trash
        posts = [item for item in env.upstream.httpd.requests_log if item[0] == "POST"]
        self.assertEqual(len(posts), 1, posts)
        self.assertEqual(posts[0][1], "/api/trash")
        paths = [item[1] for item in env.upstream.httpd.requests_log]
        self.assertNotIn("/api/trash", [p for item, p in zip(env.upstream.httpd.requests_log, paths)
                                         if item[0] == "GET"])
        self.assertNotIn("/api/categories", paths)
        self.assertNotIn("/api/lan/info", paths)

        # 心跳保活：等待若干周期后双方都应发出 KEEPALIVE
        wait_until(lambda: client.status_payload()["stats"]["keepalives_sent"] >= 1,
                   timeout=2.0, desc="客户端 KEEPALIVE")
        wait_until(lambda: env.host.status_payload()["stats"].get("session_keepalives_sent", 0) >= 1,
                   timeout=2.0, desc="宿主 KEEPALIVE")
        self.assertTrue(client.status_payload()["connected"])

    def test_authenticated_write_allowlist_and_high_risk_matrix(self):
        """原生 UDP 通道：已鉴权放行手机整理白名单写接口，高危操作仍 403 readonly_mode。"""
        env = self.env
        # 未通过 PIN 鉴权：401 且不转发上游
        bad = env.make_client(pin="000000", client_id="c-write-bad")
        with self.assertRaises(udp_tunnel.PinAuthError) as ctx:
            bad.connect(timeout=6.0)
        self.assertEqual(ctx.exception.status, 401)
        self.assertEqual(env.upstream.httpd.requests_log, [])

        client = env.make_client(client_id="c-writes")
        status = client.connect()
        self.assertTrue(status["connected"])
        self.assertTrue(status["authed"])

        def posts():
            return [item for item in env.upstream.httpd.requests_log if item[0] == "POST"]

        # 已鉴权白名单写接口全部放行并转发到上游
        resp = client.request("POST", "/api/trash", body=json.dumps({"ids": ["a.jpg"]}))
        self.assertEqual(resp.status, 200, resp.body[:200])
        self.assertEqual(resp.json()["trashed"], ["a.jpg"])
        self.assertEqual(resp.json()["origin"], "http://127.0.0.1:%d" % env.upstream.port)
        self.assertEqual(resp.json()["x_photo"], "1")
        for path, payload in (
                ("/api/favorite", {"ids": ["x"]}),
                ("/api/categories/add", {"name": "人物", "hotkey": "1"}),
                ("/api/classify", {"id": "x", "hotkey": "1"}),
                ("/api/classify/batch", {"ids": ["x"], "hotkey": "1"}),
                ("/api/classify-batch", {"ids": ["x"], "hotkey": "1"}),
                ("/api/mobile/quick-buttons",
                 {"mobile_quick_buttons": [{"target": "人物", "label": "人物"}]})):
            resp = client.request("POST", path, body=json.dumps(payload))
            self.assertEqual(resp.status, 200, (path, resp.body[:200]))
            self.assertTrue(resp.json()["ok"], path)
        # /api/undo 允许空请求体
        resp = client.request("POST", "/api/undo", body="")
        self.assertEqual(resp.status, 200, resp.body[:200])
        forwarded = [(item[1], item[2].get("x-photosorter"), item[2].get("origin"))
                     for item in posts()]
        self.assertEqual([p for p, _x, _o in forwarded],
                         ["/api/trash", "/api/favorite", "/api/categories/add",
                          "/api/classify", "/api/classify/batch", "/api/classify-batch",
                          "/api/mobile/quick-buttons", "/api/undo"])
        for path, x_photo, origin in forwarded:
            self.assertEqual(x_photo, "1", path)
            self.assertEqual(origin, "http://127.0.0.1:%d" % env.upstream.port, path)

        # Item 116 P2：带 query 的 /api/feed/upload 按二进制上传转发（>256KB 走 32MB 上限，不误判 JSON）
        upload_path = ("/api/feed/upload?name=big.png&target=%E6%9C%AA%E5%88%86%E7%B1%BB&refresh=1")
        big_upload = b"\x89PNG\r\n\x1a\n" + bytes(range(256)) * 1200
        self.assertGreater(len(big_upload), 256 * 1024)
        resp = client.request("POST", upload_path, headers={
            "X-PS-Filename": "big.png", "X-PS-Source": "%E7%9B%B8%E6%9C%BA",
        }, body=big_upload)
        self.assertEqual(resp.status, 200, resp.body[:200])
        up_last = posts()[-1]
        self.assertEqual(up_last[1], upload_path)
        self.assertEqual(up_last[2].get("x-photosorter"), "1")
        self.assertEqual(up_last[2].get("x-ps-filename"), "big.png")
        self.assertEqual(up_last[2].get("content-type"), "application/octet-stream")

        # 白名单 POST 的非法请求体：400 且不转发上游
        before = len(posts())
        for path, body in (
                ("/api/classify", ""),
                ("/api/classify", "not-json"),
                ("/api/classify", "[]"),
                ("/api/categories/add", ""),
                ("/api/classify-batch", ""),
                ("/api/mobile/quick-buttons", "not-json")):
            resp = client.request("POST", path, body=body)
            self.assertEqual(resp.status, 400, (path, body, resp.body[:120]))
            self.assertEqual(resp.json()["error"], "bad_request", (path, body))
        self.assertEqual(len(posts()), before)

        # 高危操作矩阵：已鉴权也 403 readonly_mode 且不转发上游
        before_all = len(env.upstream.httpd.requests_log)
        high_risk = (
            ("/api/trash/empty", {"confirm": True}),
            ("/api/trash/restore", {"ids": ["x"]}),
            ("/api/trash/cleanup", {"confirm": True}),
            ("/api/settings", {"retention_days": 1}),
            ("/api/library", {"path": "C:/"}),
            ("/api/category/delete", {"slot": "1"}),
            ("/api/category/rename", {"slot": "1", "name": "改"}),
            ("/api/category/add", {"name": "私加"}),
            ("/api/categories", {"categories": []}),
            ("/api/dir/delete", {"rel": "人物"}),
            ("/api/dir/classify", {"rels": ["人物"], "target": "人物"}),
            ("/api/feed", {"paths": ["C:/x"]}),
            ("/api/shortcuts", {}),
            ("/api/subalbum/add", {"parent": "人物", "name": "子"}),
            ("/api/slot/remove", {"slot": "1"}),
            ("/api/refresh", {}),
            ("/api/p2p/auth", {"client_id": "x", "pin": "135790"}),
            ("/api/p2p/proxy", {}),
            ("/api/p2p/start", {"bridge_url": "http://127.0.0.1:9"}),
            ("/api/p2p/reset-code", {}),
        )
        for path, payload in high_risk:
            resp = client.request("POST", path, body=json.dumps(payload))
            self.assertEqual(resp.status, 403, (path, resp.body[:200]))
            data = resp.json()
            self.assertFalse(data["ok"], path)
            self.assertEqual(data["error"], "readonly_mode", path)
        self.assertEqual(len(env.upstream.httpd.requests_log), before_all)

    def test_status_payload_keys_no_private_material(self):
        env = self.env
        keys = set(env.host.status_payload().keys())
        self.assertTrue({"enabled", "port", "ports", "pubkey_fingerprint",
                         "protocol", "version", "sessions", "authed_sessions",
                         "active_streams", "max_payload", "replay_window",
                         "send_window", "stats", "last_error"} <= keys)
        cfg_keys = set(env.host.host_config_payload().keys())
        self.assertTrue({"enabled", "port", "pubkey_fingerprint", "protocol",
                         "version"} <= cfg_keys)
        for name in keys | cfg_keys:
            self.assertNotIn("priv", name.lower())
            self.assertNotIn("secret", name.lower())

    def test_pin_failure_rate_limit_and_lockout_window(self):
        env = TunnelEnv(fake_clock=True).start()
        try:
            expected_remaining = [4, 3, 2, 1]
            for idx, remaining in enumerate(expected_remaining):
                c = env.make_client(pin="000000", client_id="bad-%d" % idx)
                with self.assertRaises(udp_tunnel.PinAuthError) as ctx:
                    c.connect(timeout=6.0)
                self.assertEqual(ctx.exception.status, 401)
                self.assertEqual(ctx.exception.remaining, remaining)
                c.close()
            # 第 5 次错 PIN → 429 锁定
            c5 = env.make_client(pin="000000", client_id="bad-4")
            with self.assertRaises(udp_tunnel.PinAuthError) as ctx:
                c5.connect(timeout=6.0)
            self.assertEqual(ctx.exception.status, 429)
            self.assertGreaterEqual(ctx.exception.retry_after, 1)
            self.assertEqual(ctx.exception.remaining, 0)
            c5.close()
            # 锁定期内正确 PIN 也被拒（复用 LanAccess.authenticate 的锁定判断）
            c_locked = env.make_client(pin=env.pin, client_id="locked-ok")
            with self.assertRaises(udp_tunnel.PinAuthError) as ctx:
                c_locked.connect(timeout=6.0)
            self.assertEqual(ctx.exception.status, 429)
            self.assertGreater(ctx.exception.retry_after, 0)
            c_locked.close()
            self.assertEqual(env.upstream.httpd.requests_log, [])
            self.assertGreaterEqual(env.host.status_payload()["stats"]["pin_failures"], 5)
            # 时钟推进超过 60s 窗口 → 正确 PIN 恢复连接
            env.now[0] += 61.0
            c_ok = env.make_client(pin=env.pin, client_id="good-after-window")
            status = c_ok.connect(timeout=6.0)
            self.assertTrue(status["connected"])
            self.assertEqual(c_ok.request("GET", "/api/state").status, 200)
        finally:
            env.close()

    def test_ipv6_host_path_punch(self):
        if not ipv6_available():
            self.skipTest("本机无 IPv6 回环")
        env = TunnelEnv(host_kwargs={
            "local_candidates": [{"host": "::1", "port": 0, "kind": "loopback6"}]
        }).start()
        try:
            client = env.make_client(
                client_id="c-v6",
                local_candidates=[{"host": "::1", "port": 0, "kind": "loopback6"}])
            status = client.connect(timeout=8.0)
            self.assertTrue(status["connected"])
            self.assertIn(":", status["peer"][0])
            resp = client.request("GET", "/api/state")
            self.assertEqual(resp.status, 200)
            self.assertEqual(resp.json()["total"], 8530)
        finally:
            env.close()

    def test_host_punches_srflx_port_prediction(self):
        """假 udp_offer 把客户端 srflx 端口报小 3 → 宿主 +1..+12 预测打到真实端口。"""
        env = self.env
        probe = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
        probe.bind(("127.0.0.1", 0))
        probe.settimeout(2.0)
        probe_port = int(probe.getsockname()[1])
        self.assertGreater(probe_port, 10)
        try:
            fake = udp_tunnel.EcdhP256.generate()
            client_nonce = bytes(range(16, 32))
            offer = {
                "type": "udp_offer", "proto": 1, "client_id": "fake-pred",
                "pub": udp_tunnel._b64e(fake.public_key_bytes),
                "nonce": client_nonce.hex(),
                "candidates": [{"host": "127.0.0.1", "port": probe_port - 3,
                                "kind": "srflx_ipv4"}],
            }
            status, data = udp_tunnel._http_json(
                "POST", env.bridge.url + "/bridge/signal",
                {"code": env.code, "from": "client", "to": "host",
                 "client_id": "fake-pred", "payload": offer}, timeout=3.0)
            self.assertEqual(status, 200, data)
            # 取回 host 的 udp_answer
            answer = None
            deadline = time.time() + 4.0
            while time.time() < deadline and answer is None:
                st, body = udp_tunnel._http_json(
                    "GET", env.bridge.url + "/bridge/signal?code=%s&role=client"
                           "&client_id=fake-pred&after=0" % env.code, timeout=2.0)
                if st == 200 and body.get("ok"):
                    for msg in body.get("messages") or []:
                        payload = msg.get("payload") if isinstance(msg, dict) else None
                        if isinstance(payload, dict) and payload.get("type") == "udp_answer":
                            answer = payload
                            break
                if answer is None:
                    time.sleep(0.03)
            self.assertIsNotNone(answer, "未收到 udp_answer")
            # 真实探测套接字应收到宿主发来的 +3 预测 PUNCH 包，并能用派生的 punch 密钥解开
            data = None
            for _ in range(8):
                try:
                    data, _addr = probe.recvfrom(2048)
                    break
                except socket.timeout:
                    continue
            self.assertIsNotNone(data, "预测端口未收到 PUNCH 包")
            host_pub = udp_tunnel._b64d(answer["pub"])
            host_nonce = bytes.fromhex(answer["nonce"])
            shared = fake.shared_secret(host_pub)
            keys = udp_tunnel.derive_udp_session_keys(
                shared, env.pin, host_nonce, client_nonce)
            recv = udp_tunnel.PacketCipher(keys["k_punch_s2c"], keys["prefix_punch_s2c"])
            plaintext, seq = recv.open(data)
            frame = udp_tunnel.parse_frame(plaintext)
            self.assertEqual(frame["type"], udp_tunnel.FRAME_PUNCH)
            self.assertGreaterEqual(seq, 1)
            recv.close()
        finally:
            probe.close()
            fake.close()


# --------------------------------------------------------------------------- 5% 丢包 + 乱序 + 并发多流
class LossyTunnelTests(unittest.TestCase):
    def test_2mb_concurrent_streams_with_5pct_loss_reorder_cancel_and_replay(self):
        pin = "135790"
        upstream = FakeUpstream()
        bridge = BridgeFixture()
        code, secret = bridge.register("UDP002")
        lan = lan_access.LanAccess(enabled=False, pin=pin, loopback_trusted=False)
        host = None
        proxy = None
        decoy = None
        client = None
        try:
            host = udp_tunnel.UdpTunnelHost(
                upstream.port, lan=lan, bridge_url=bridge.url, code=code,
                host_secret=secret, stun_servers=[], local_candidates=list(LOOPBACK_V4),
                signal_poll_interval=0.03, punch_interval=0.05, keepalive_interval=1.0,
                punch_timeout=3.0)
            host_port = host.punch.port_v4
            self.assertIsInstance(host_port, int)
            proxy = LossyUdpProxy(("127.0.0.1", host_port), drop=0.05, reorder=0.08,
                                  dup=0.015, seed=20261215, max_delay=0.02)
            proxy.start()
            host.punch.set_local_candidates(
                [{"host": "127.0.0.1", "port": proxy.front_port, "kind": "loopback"}])
            host.start()
            # 客户端把假候选（诱饵端口）报给宿主；真实流量全部经代理（源地址学习）
            decoy = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
            decoy.bind(("127.0.0.1", 0))
            decoy_port = int(decoy.getsockname()[1])
            client = udp_tunnel.UdpTunnelClient(
                bridge.url, code, pin, client_id="lossy-client",
                stun_servers=[],
                local_candidates=[{"host": "127.0.0.1", "port": decoy_port,
                                   "kind": "loopback"}],
                signal_poll_interval=0.02, offer_retry_interval=0.35,
                auth_retry_interval=0.25, punch_interval=0.05, punch_timeout=6.0,
                connect_timeout=15.0, keepalive_interval=1.0, send_window=128)
            status = client.connect(timeout=15.0)
            self.assertTrue(status["connected"])
            self.assertTrue(status["authed"])
            self.assertTrue(status["path_locked"])
            self.assertEqual(status["peer"][1], proxy.front_port)
            wait_until(lambda: host.status_payload()["authed_sessions"] == 1,
                       timeout=3.0, desc="宿主已鉴权")
            host_peer = host.status_payload()["session_list"][0]["peer"]
            self.assertEqual(host_peer[1], proxy.back_port)

            # 并发：4 路缩略图 + 1 路 2MB 大文件 + 2 路小请求 + 1 路慢流 cancel
            started = time.time()
            pool = concurrent.futures.ThreadPoolExecutor(max_workers=8)
            try:
                thumbs_futs = [
                    pool.submit(client.request, "GET", "/api/thumbs", None, None, 30.0)
                    for _ in range(4)
                ]
                big_fut = pool.submit(client.request, "GET", "/api/file?id=big",
                                      None, None, 30.0)
                state_futs = [
                    pool.submit(client.request, "GET", "/api/state", None, None, 30.0)
                    for _ in range(2)
                ]
                slow_req = client.request_async("GET", "/api/file?id=slow")
                # 等慢流开始收到数据后取消（此时其它流仍在传输）
                wait_until(lambda: slow_req.received_bytes > 0, timeout=8.0,
                           desc="慢流开始回传")
                cancel_t0 = time.time()
                self.assertTrue(slow_req.cancel())
                with self.assertRaises(udp_tunnel.StreamCancelled):
                    slow_req.result(3.0)
                cancel_elapsed = time.time() - cancel_t0
                self.assertLess(cancel_elapsed, 2.0)

                for fut in thumbs_futs:
                    resp = fut.result(timeout=25.0)
                    self.assertEqual(resp.status, 200)
                    self.assertEqual(hashlib.sha256(resp.body).hexdigest(), THUMBS_SHA)
                    self.assertEqual(len(resp.body), len(THUMBS_BYTES))
                big_resp = big_fut.result(timeout=30.0)
                self.assertEqual(big_resp.status, 200)
                self.assertEqual(len(big_resp.body), len(BIG_BYTES))
                self.assertEqual(hashlib.sha256(big_resp.body).hexdigest(), BIG_SHA)
                for fut in state_futs:
                    self.assertEqual(fut.result(timeout=10.0).status, 200)
            finally:
                pool.shutdown(wait=True)
            total_elapsed = time.time() - started
            total_bytes = 4 * len(THUMBS_BYTES) + len(BIG_BYTES)
            # 5% 丢包下仍应保持可观吞吐（防止异常退化；正常回环远高于此）
            self.assertGreater(total_bytes / max(total_elapsed, 1e-6), 80 * 1024,
                               "吞吐异常偏低：%.1f KB/s，耗时 %.2fs" % (
                                   total_bytes / total_elapsed / 1024.0, total_elapsed))

            # 代理确实注入了丢包/乱序/重复
            self.assertGreater(proxy.stats["dropped"], 0)
            self.assertGreater(proxy.stats["reordered"], 0)
            self.assertGreater(proxy.stats["duplicated"], 0)

            # 等宿主活动流清零、客户端在途表清零
            wait_until(lambda: host.status_payload()["active_streams"] == 0,
                       timeout=6.0, desc="宿主活动流清零")
            wait_until(lambda: client.pending_requests() == 0,
                       timeout=3.0, desc="客户端在途请求清零")

            hstats = host.status_payload()["stats"]
            cstats = client.status_payload()["stats"]
            self.assertGreater(hstats.get("session_retransmits", 0), 0, hstats)
            # 客户端只发 ~16 个请求帧（5% 丢包下约 44% 概率一帧不丢，原逐方向断言会偶发误报）；
            # 宿主发数千个数据帧必丢包，这里校验双向合计有重传即可，下面仍要求宿主重传 ≥1。
            self.assertGreater(
                int(hstats.get("session_retransmits", 0) or 0)
                + int(cstats.get("retransmits", 0) or 0), 0,
                {"host": hstats, "client": cstats})
            # 防重放：代理重复投递的包被会话丢弃且计入 replay_dropped
            self.assertGreater(
                hstats.get("session_replay_dropped", 0) + cstats.get("replay_dropped", 0),
                0, {"host": hstats, "client": cstats})
            # 单流丢包不应把发送窗口缩死（>= 最小 64 包）
            self.assertGreaterEqual(cstats.get("window", 0), udp_tunnel.MIN_SEND_WINDOW)
            hwin = host.status_payload()["session_list"][0]["window"]
            self.assertGreaterEqual(hwin, udp_tunnel.MIN_SEND_WINDOW)
            self.assertGreaterEqual(hstats.get("session_retransmits", 0), 1)

            # 取消之后隧道仍可用（无死锁）
            after = client.request("GET", "/api/state", timeout=8.0)
            self.assertEqual(after.status, 200)
            wait_until(lambda: host.status_payload()["active_streams"] == 0,
                       timeout=3.0, desc="取消后活动流清零")
            # 等可靠窗口排空（无未确认帧残留）
            wait_until(lambda: host.status_payload()["session_list"][0].get("window") is not None
                       and client.status_payload()["stats"].get("unacked", 0) == 0,
                       timeout=5.0, desc="客户端未确认帧排空")
        finally:
            if client is not None:
                client.close()
            if host is not None:
                host.stop()
            if proxy is not None:
                proxy.stop()
            if decoy is not None:
                decoy.close()
            bridge.close()
            upstream.close()


# --------------------------------------------------------------------------- 接线测试
class WiringTests(unittest.TestCase,):
    def test_bridge_server_accepts_udp_signals_with_limits(self):
        bridge = BridgeFixture()
        try:
            code, secret = bridge.register("UDP003")
            self.assertTrue({"udp_offer", "udp_answer", "udp_ice"} <= bridge_server.SIGNAL_TYPES)
            payload = {
                "type": "udp_offer", "proto": 1, "client_id": "c1",
                "pub": udp_tunnel._b64e(b"\x04" + bytes(64)),
                "nonce": "00" * 16,
                "candidates": [{"host": "127.0.0.1", "port": 1234, "kind": "loopback"}],
            }
            st, body = udp_tunnel._http_json(
                "POST", bridge.url + "/bridge/signal",
                {"code": code, "from": "client", "to": "host", "client_id": "c1",
                 "payload": payload}, timeout=3.0)
            self.assertEqual(st, 200, body)
            self.assertTrue(body.get("ok"))
            # host 读取到自己信箱里的 udp_offer
            st, body = udp_tunnel._http_json(
                "GET", bridge.url + "/bridge/signal?code=%s&role=host&after=0" % code,
                headers={"Authorization": "Bearer " + secret}, timeout=3.0)
            self.assertEqual(st, 200, body)
            types = [(m["payload"] or {}).get("type") for m in body["messages"]]
            self.assertIn("udp_offer", types)
            # host 发送 udp_answer / udp_ice 均被接受
            for ptype in ("udp_answer", "udp_ice"):
                st, body = udp_tunnel._http_json(
                    "POST", bridge.url + "/bridge/signal",
                    {"code": code, "from": "host", "to": "client", "client_id": "c1",
                     "payload": {"type": ptype, "proto": 1,
                                 "pub": udp_tunnel._b64e(b"\x04" + bytes(64)),
                                 "nonce": "11" * 16,
                                 "candidates": [{"host": "127.0.0.1", "port": 4321,
                                                 "kind": "loopback"}]}},
                    headers={"Authorization": "Bearer " + secret}, timeout=3.0)
                self.assertEqual(st, 200, (ptype, body))
            # 未知类型仍拒
            st, body = udp_tunnel._http_json(
                "POST", bridge.url + "/bridge/signal",
                {"code": code, "from": "client", "to": "host", "client_id": "c1",
                 "payload": {"type": "udp_evil"}}, timeout=3.0)
            self.assertEqual(st, 400)
            # 媒体键 / 媒体前缀仍拒
            for bad_payload in (
                {"type": "udp_offer", "file": "x"},
                {"type": "udp_offer", "pub": "data:image/png;base64,AAAA"},
                {"type": "udp_offer", "pub": "/9j/AAAA"},
            ):
                st, _body = udp_tunnel._http_json(
                    "POST", bridge.url + "/bridge/signal",
                    {"code": code, "from": "client", "to": "host", "client_id": "c1",
                     "payload": bad_payload}, timeout=3.0)
                self.assertEqual(st, 400, bad_payload)
            # 超过 32KB 仍 413
            big = {"type": "udp_offer", "pub": "A" * (40 * 1024)}
            st, _body = udp_tunnel._http_json(
                "POST", bridge.url + "/bridge/signal",
                {"code": code, "from": "client", "to": "host", "client_id": "c1",
                 "payload": big}, timeout=3.0)
            self.assertEqual(st, 413)
        finally:
            bridge.close()

    def test_long_pair_code_hyphen_normalization_in_udp_host_and_client(self):
        # Item 112：UDP 宿主/客户端对分块连字符长配对码统一规范化（去连字符转大写）
        chunked = "K7M2P-QRSTV-WXYZ2-34567"
        canonical = "K7M2PQRSTVWXYZ234567"
        client = udp_tunnel.UdpTunnelClient(
            "http://127.0.0.1:9", chunked, "135790", stun_servers=[],
            local_candidates=list(LOOPBACK_V4))
        self.assertEqual(client.code, canonical)
        host = udp_tunnel.UdpTunnelHost(
            1, pin="135790", bridge_url="http://127.0.0.1:9", code=chunked,
            host_secret="s" * 32, stun_servers=[], local_candidates=list(LOOPBACK_V4),
            log=lambda _m: None)
        self.assertEqual(host._credentials()["code"], canonical)
        host.configure_bridge(bridge_url="http://127.0.0.1:9", code=chunked,
                              host_secret="s" * 32)
        self.assertEqual(host._credentials()["code"], canonical)

    def test_p2p_host_wiring_exposes_udp_tunnel_and_no_private_key(self):
        old_env = os.environ.get("PHOTO_SORTER_UDP_STUN")
        os.environ["PHOTO_SORTER_UDP_STUN"] = ""   # 测试不探测外网 STUN
        upstream = FakeUpstream()
        bridge = BridgeFixture()
        host = None
        try:
            code, secret = bridge.register("UDP004")
            host = p2p_host.P2PHost(
                upstream.port, bridge.url, pin="135790", launch_browser=False,
                ttl=120, heartbeat_interval=9999, candidates=["http://127.0.0.1:9/"])
            host.register()
            host.start()
            wait_until(lambda: host.status_payload()["udp_tunnel"].get("enabled"),
                       timeout=5.0, desc="P2PHost 已拉起 UdpTunnelHost")
            status = host.status_payload()
            udp_status = status["udp_tunnel"]
            self.assertTrue(udp_status["enabled"])
            self.assertIsInstance(udp_status["port"], int)
            self.assertGreater(udp_status["port"], 0)
            self.assertRegex(udp_status["pubkey_fingerprint"], r"^[0-9a-f]{32}$")
            self.assertEqual(udp_status["protocol"], udp_tunnel.UDP_PROTOCOL_NAME)
            serialized = json.dumps(status, ensure_ascii=False)
            self.assertNotIn("host_secret", serialized)
            self.assertNotIn("private", serialized.lower())
            cfg = host.host_config_payload()
            self.assertTrue(cfg["ok"], cfg)
            self.assertIn("udp_tunnel", cfg)
            self.assertEqual(cfg["udp_tunnel"]["pubkey_fingerprint"],
                             udp_status["pubkey_fingerprint"])
            self.assertEqual(cfg["udp_tunnel"]["port"], udp_status["port"])
            self.assertNotIn("private", json.dumps(cfg["udp_tunnel"]).lower())
            host.stop()
            self.assertFalse(host.status_payload()["udp_tunnel"]["enabled"])
        finally:
            if host is not None:
                try:
                    host.stop()
                except Exception:                               # noqa: BLE001
                    pass
            bridge.close()
            upstream.close()
            if old_env is None:
                os.environ.pop("PHOTO_SORTER_UDP_STUN", None)
            else:
                os.environ["PHOTO_SORTER_UDP_STUN"] = old_env

    def test_server_p2p_status_fallback_has_udp_tunnel_slot(self):
        tmp = Path(tempfile.mkdtemp(prefix="udp-tunnel-server-"))
        httpd = None
        try:
            home = tmp / "home"
            lib = tmp / "lib"
            lib.mkdir()
            paths.ensure_app_dirs(home)
            state = server.AppState(paths.config_file(home), home,
                                    log=lambda _m: None, load_last=False)
            httpd = server.make_server(state, port=0)
            port = int(httpd.server_address[1])
            thread = threading.Thread(target=httpd.serve_forever,
                                      kwargs={"poll_interval": 0.05}, daemon=True)
            thread.start()
            try:
                with urllib.request.urlopen(
                        "http://127.0.0.1:%d/api/p2p/status" % port, timeout=5) as resp:
                    data = json.loads(resp.read().decode("utf-8"))
                self.assertFalse(data["enabled"])
                self.assertIn("udp_tunnel", data)
                self.assertFalse(data["udp_tunnel"]["enabled"])
                self.assertIsNone(data["udp_tunnel"]["port"])
                self.assertEqual(data["udp_tunnel"]["pubkey_fingerprint"], "")
            finally:
                httpd.shutdown()
                httpd.server_close()
                thread.join(timeout=3)
                httpd = None
        finally:
            if httpd is not None:
                try:
                    httpd.server_close()
                except Exception:                               # noqa: BLE001
                    pass
            shutil.rmtree(tmp, ignore_errors=True)


if __name__ == "__main__":
    unittest.main(verbosity=2)
