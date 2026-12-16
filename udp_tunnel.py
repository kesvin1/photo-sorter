# -*- coding: utf-8 -*-
"""照片筛选器 · PC 端原生加密 UDP 穿透通道（Item 90 Part 1）


目标：摆脱 `msedge --headless` WebRTC DataChannel 的 8KB/16KB 瓶颈，用原生 UDP
套接字 + Windows 自带 CNG（bcrypt.dll）AES-256-GCM + ECDH P-256 + HKDF-SHA256
搭建高吞吐、加密、可靠的多路复用流协议；后续 Android APK（原生 Java DatagramChannel
+ Cipher("AES/GCM/NoPadding") + ECDH）可直接与本模块互通。

模块分层：
  1. 零新增依赖加密：Aes256Gcm（Windows bcrypt.dll CNG 硬件加速；非 Windows 可选
     cryptography）+ EcdhP256（CNG 生成 P-256 密钥对，ECDH 共享密钥 = 标准 x 坐标
     32 字节大端）+ HKDF-SHA256（标准库 hmac/hashlib）；
  2. STUN（RFC 5389）编解码 + 原生 UDP 套接字（IPv4 0.0.0.0 + IPv6 [::] 尽量同端口）+
     候选地址收集（过滤虚拟网卡后的物理 IPv4 / 公网 IPv6 + STUN srflx）；
  3. 帧编解码：PUNCH / PUNCH_ACK / AUTH / AUTH_OK / AUTH_FAIL / STREAM_OPEN /
     STREAM_DATA / STREAM_FIN / STREAM_RST / SACK / KEEPALIVE；
     包格式 = 12B nonce（4B prefix + 8B 单调递增 seq 大端）+ AES-256-GCM 密文 +
     16B tag，AAD 固定 b"PSU1"；单帧明文 ≤ MAX_PAYLOAD=1200 字节（防 IP 分片）；
  4. 可靠传输：发送窗口 128–256 包（约 150–300 KB 在途，按 RTT/丢包自适应）+
     SACK(ack_seq, 256-bit mask) 选择确认 + 快重传 + RTO 重传 + 防重放 1024 窗口；
     多条 HTTP 流并发复用一条隧道（STREAM_OPEN/DATA/FIN/RST），单流丢包只重传缺失包；
  5. 会话安全：每次会话临时 ECDH P-256 密钥对；信令只经桥接交换公钥/nonce/候选地址；
     PUNCH 密钥不含 PIN（只做路径验证）；流量密钥 = HKDF-SHA256(salt=host_nonce||
     client_nonce, ikm=ECDH_Z||PIN, ...)，未掌握 PIN 连 GCM 都解不开；PIN 错误限流
     复用 lan_access.LanAccess.authenticate（与 WebRTC P2P 共用 "p2p" 计数键）；
  6. 权限边界：转发到本机 127.0.0.1:<port> 前强制走 p2p_host.ReadOnlyPolicy
     （GET/HEAD 只读白名单 + 已鉴权手机整理写白名单），其它写路由一律 403 readonly_mode。

只使用 Python 标准库 + 仓库内 lan_access / p2p_host；import 本模块无副作用
（不绑端口、不连网、不加载 DLL、不写盘）。
"""
from __future__ import annotations

import base64
import collections
import ctypes
import ctypes.wintypes as _wt
import hashlib
import hmac
import http.client
import ipaddress
import json
import os
import re
import secrets
import selectors
import socket
import struct
import threading
import time
import urllib.error
import urllib.parse
import urllib.request

import lan_access
import p2p_host

# --------------------------------------------------------------------------- 协议常量
UDP_PROTOCOL_VERSION = 1
UDP_PROTOCOL_NAME = "photo-sorter-udp-v1"
AAD = b"PSU1"                              # 所有 GCM 包的固定附加认证数据
KEY_BYTES = 32                             # AES-256 密钥
NONCE_BYTES = 12                           # 4B prefix + 8B seq
NONCE_PREFIX_BYTES = 4
TAG_BYTES = 16
MAX_PAYLOAD = 1200                         # 单包明文上限（IPv6 最小 MTU 1280 下不触发 IP 分片）
MAX_DATAGRAM = NONCE_BYTES + MAX_PAYLOAD + TAG_BYTES   # 1228 <= 1232 (IPv6 UDP 载荷上限)
MAX_DATA_CHUNK = MAX_PAYLOAD - 13          # STREAM_DATA 头 1+4+8=13 字节 → 1187
SACK_WINDOW = 256
REPLAY_WINDOW = 1024                       # 防重放滑动窗口（>=256）
DEFAULT_SEND_WINDOW = 128
MIN_SEND_WINDOW = 64
MAX_SEND_WINDOW = 256
DEFAULT_KEEPALIVE_INTERVAL = 15.0
DEFAULT_PUNCH_INTERVAL = 0.12
DEFAULT_PUNCH_TIMEOUT = 5.0
PORT_PREDICT_COUNT = 12                    # IPv4 srflx 端口预测 +1..+12
MAX_STREAMS_PER_SESSION = 64
MAX_CANDIDATES = 32
MAX_REQUEST_BODY_BYTES = 32 * 1024 * 1024    # 宿主接收请求体上限（含手机备份上传；仍远小于响应上限）
MAX_RESPONSE_BODY_BYTES = 64 * 1024 * 1024
STREAM_QUEUE_LIMIT = 48
SACK_EVERY_PACKETS = 4
SACK_INTERVAL = 0.012
REORDER_GRACE = 0.025
RTO_MIN = 0.12
RTO_MAX = 1.0

RST_NONE = 0
RST_CANCEL = 1
RST_UPSTREAM_ERROR = 2
RST_TIMEOUT = 3
RST_PROTOCOL = 4
RST_TOO_LARGE = 5

# 明文帧类型（位于 GCM 密文内部第一字节）
FRAME_PUNCH = 0x01
FRAME_PUNCH_ACK = 0x02
FRAME_AUTH_FAIL = 0x03
FRAME_STREAM_OPEN = 0x10
FRAME_STREAM_DATA = 0x11
FRAME_STREAM_FIN = 0x12
FRAME_STREAM_RST = 0x13
FRAME_SACK = 0x14
FRAME_KEEPALIVE = 0x15
FRAME_AUTH = 0x16
FRAME_AUTH_OK = 0x17

STREAM_OPEN_REQUEST = 0
STREAM_OPEN_RESPONSE = 1

_CLIENT_ID_RE = re.compile(r"^[\w.-]{1,64}$", re.UNICODE)
_KIND_RE = re.compile(r"^[a-z0-9_]{1,24}$")
_PIN_RE = re.compile(r"^\d{6}$")

# 默认 STUN（Google / Cloudflare 为主，国内可达 STUN 兜底；可用 PHOTO_SORTER_UDP_STUN 覆盖）
DEFAULT_STUN_SERVERS = (
    "stun:stun.l.google.com:19302",
    "stun:stun.cloudflare.com:3478",
    "stun:stun.miwifi.com:3478",
    "stun:stun.chat.bilibili.com:3478",
    "stun:stun.hitv.com:3478",
)

# HKDF 标签（协议固定，Android Java 端按同样字符串计算）
_HKDF_LABELS = {
    "k_punch_c2s": "photo-sorter-udp-v1/punch-c2s",
    "k_punch_s2c": "photo-sorter-udp-v1/punch-s2c",
    "k_c2s": "photo-sorter-udp-v1/traffic-c2s",
    "k_s2c": "photo-sorter-udp-v1/traffic-s2c",
    "prefix_punch_c2s": "photo-sorter-udp-v1/nonce-punch-c2s",
    "prefix_punch_s2c": "photo-sorter-udp-v1/nonce-punch-s2c",
    "prefix_c2s": "photo-sorter-udp-v1/nonce-traffic-c2s",
    "prefix_s2c": "photo-sorter-udp-v1/nonce-traffic-s2c",
}


# --------------------------------------------------------------------------- 异常
class TunnelError(Exception):
    """UDP 隧道通用错误。"""


class ProtocolError(TunnelError):
    """帧编解码 / 协议违规。"""


class CryptoError(TunnelError):
    """加解密 / 认证失败。"""


class CryptoUnavailable(CryptoError):
    """当前平台没有可用加密后端。"""


class ReplayError(CryptoError):
    """重复包 / 过旧序号（防重放窗口拒绝）。"""


class PinAuthError(TunnelError):
    """PIN 鉴权失败（携带限流剩余次数 / 重试等待）。"""

    def __init__(self, status=401, remaining=0, retry_after=0, message=""):
        self.status = int(status)
        self.remaining = int(remaining or 0)
        self.retry_after = int(retry_after or 0)
        if not message:
            if self.status == 429:
                message = "PIN 尝试过于频繁，请 %d 秒后再试" % max(1, self.retry_after)
            else:
                message = "PIN 不正确，还可以尝试 %d 次" % self.remaining
        super().__init__(message)


class StreamCancelled(TunnelError):
    """流被任一端取消（STREAM_RST）。"""


class RequestTimeout(TunnelError):
    """请求等待超时。"""


# --------------------------------------------------------------------------- Windows CNG (bcrypt.dll)
class _AUTH_INFO(ctypes.Structure):
    _fields_ = [
        ("cbSize", _wt.ULONG),
        ("dwInfoVersion", _wt.ULONG),
        ("pbNonce", ctypes.c_void_p),
        ("cbNonce", _wt.ULONG),
        ("pbAuthData", ctypes.c_void_p),
        ("cbAuthData", _wt.ULONG),
        ("pbTag", ctypes.c_void_p),
        ("cbTag", _wt.ULONG),
        ("pbMacContext", ctypes.c_void_p),
        ("cbMacContext", _wt.ULONG),
        ("cbAAD", _wt.ULONG),
        ("cbData", ctypes.c_ulonglong),
        ("dwFlags", _wt.ULONG),
    ]


class _Cng:
    """bcrypt.dll 懒加载单例（不产生 import 副作用）。"""

    def __init__(self):
        if os.name != "nt":
            raise CryptoUnavailable("当前不是 Windows 平台，无 bcrypt.dll CNG")
        self.dll = ctypes.WinDLL("bcrypt", use_last_error=True)
        dll = self.dll
        NT = ctypes.c_long
        H = _wt.HANDLE
        P = ctypes.POINTER
        V = ctypes.c_void_p
        U = _wt.ULONG
        W = _wt.LPCWSTR
        dll.BCryptOpenAlgorithmProvider.argtypes = [P(H), W, W, U]
        dll.BCryptOpenAlgorithmProvider.restype = NT
        dll.BCryptCloseAlgorithmProvider.argtypes = [H, U]
        dll.BCryptCloseAlgorithmProvider.restype = NT
        dll.BCryptSetProperty.argtypes = [H, W, V, U, U]
        dll.BCryptSetProperty.restype = NT
        dll.BCryptGenerateSymmetricKey.argtypes = [H, P(H), V, U, V, U, U]
        dll.BCryptGenerateSymmetricKey.restype = NT
        dll.BCryptDestroyKey.argtypes = [H]
        dll.BCryptDestroyKey.restype = NT
        dll.BCryptEncrypt.argtypes = [H, V, U, V, V, U, V, U, P(U), U]
        dll.BCryptEncrypt.restype = NT
        dll.BCryptDecrypt.argtypes = [H, V, U, V, V, U, V, U, P(U), U]
        dll.BCryptDecrypt.restype = NT
        dll.BCryptGenerateKeyPair.argtypes = [H, P(H), U, U]
        dll.BCryptGenerateKeyPair.restype = NT
        dll.BCryptFinalizeKeyPair.argtypes = [H, U]
        dll.BCryptFinalizeKeyPair.restype = NT
        dll.BCryptExportKey.argtypes = [H, H, W, V, U, P(U), U]
        dll.BCryptExportKey.restype = NT
        dll.BCryptImportKeyPair.argtypes = [H, H, W, P(H), V, U, U]
        dll.BCryptImportKeyPair.restype = NT
        self._alg_lock = threading.Lock()
        self._aes_alg = None
        self._ecdh_alg = None

    def ecdh_alg(self):
        if self._ecdh_alg is None:
            with self._alg_lock:
                if self._ecdh_alg is None:
                    h = _wt.HANDLE()
                    st = self.dll.BCryptOpenAlgorithmProvider(
                        ctypes.byref(h), "ECDH_P256", None, 0)
                    if st != 0:
                        raise CryptoError("打开 CNG ECDH_P256 失败：0x%08X" % (st & 0xFFFFFFFF))
                    self._ecdh_alg = h
        return self._ecdh_alg

    def aes_gcm_alg(self):
        if self._aes_alg is None:
            with self._alg_lock:
                if self._aes_alg is None:
                    h = _wt.HANDLE()
                    st = self.dll.BCryptOpenAlgorithmProvider(
                        ctypes.byref(h), "AES", None, 0)
                    if st != 0:
                        raise CryptoError("打开 CNG AES 失败：0x%08X" % (st & 0xFFFFFFFF))
                    mode = ("ChainingModeGCM\0").encode("utf-16-le")
                    mode_buf = ctypes.create_string_buffer(mode, len(mode))
                    st = self.dll.BCryptSetProperty(
                        h, "ChainingMode", ctypes.cast(mode_buf, ctypes.c_void_p),
                        len(mode), 0)
                    if st != 0:
                        try:
                            self.dll.BCryptCloseAlgorithmProvider(h, 0)
                        except Exception:                       # noqa: BLE001
                            pass
                        raise CryptoError("设置 CNG GCM ChainingMode 失败：0x%08X" % (st & 0xFFFFFFFF))
                    self._aes_alg = h
        return self._aes_alg


_CNG = None
_CNG_LOCK = threading.Lock()


def _get_cng() -> _Cng:
    global _CNG
    if _CNG is None:
        with _CNG_LOCK:
            if _CNG is None:
                _CNG = _Cng()
    return _CNG


def crypto_backend_name() -> str:
    """当前可用加密后端名称：bcrypt-cng / cryptography / unavailable。"""
    if os.name == "nt":
        return "bcrypt-cng"
    try:
        from cryptography.hazmat.primitives.ciphers.aead import AESGCM  # noqa: F401
        return "cryptography"
    except Exception:                                           # noqa: BLE001
        return "unavailable"


# --------------------------------------------------------------------------- AES-256-GCM
class _CngAesGcm:
    """Windows CNG AES-256-GCM（BCryptEncrypt/BCryptDecrypt，支持 AAD）。"""

    def __init__(self, key: bytes):
        self._cng = _get_cng()
        self._lock = threading.Lock()
        self._hkey = _wt.HANDLE()
        self._closed = False
        key_buf = ctypes.create_string_buffer(key, len(key))
        st = self._cng.dll.BCryptGenerateSymmetricKey(
            self._cng.aes_gcm_alg(), ctypes.byref(self._hkey), None, 0,
            key_buf, len(key), 0)
        if st != 0:
            raise CryptoError("生成 CNG AES 对称密钥失败：0x%08X" % (st & 0xFFFFFFFF))

    def close(self):
        with self._lock:
            if self._closed:
                return
            self._closed = True
            try:
                self._cng.dll.BCryptDestroyKey(self._hkey)
            except Exception:                                   # noqa: BLE001
                pass

    def _info(self, nonce_buf, aad_buf, aad_len, tag_buf):
        info = _AUTH_INFO()
        info.cbSize = ctypes.sizeof(_AUTH_INFO)
        info.dwInfoVersion = 1
        info.pbNonce = ctypes.cast(nonce_buf, ctypes.c_void_p)
        info.cbNonce = NONCE_BYTES
        if aad_len:
            info.pbAuthData = ctypes.cast(aad_buf, ctypes.c_void_p)
            info.cbAuthData = int(aad_len)
        info.pbTag = ctypes.cast(tag_buf, ctypes.c_void_p)
        info.cbTag = TAG_BYTES
        return info

    def encrypt(self, nonce: bytes, plaintext: bytes, aad: bytes = b"") -> bytes:
        if len(nonce) != NONCE_BYTES:
            raise ValueError("AES-GCM nonce 必须 12 字节")
        with self._lock:
            if self._closed:
                raise CryptoError("Aes256Gcm 已关闭")
            nonce_buf = ctypes.create_string_buffer(bytes(nonce), NONCE_BYTES)
            aad_b = bytes(aad or b"")
            aad_buf = ctypes.create_string_buffer(aad_b, max(1, len(aad_b))) if aad_b else None
            tag_buf = ctypes.create_string_buffer(TAG_BYTES)
            info = self._info(nonce_buf, aad_buf, len(aad_b), tag_buf)
            pt = bytes(plaintext)
            pt_buf = ctypes.create_string_buffer(pt, max(1, len(pt)))
            out_buf = ctypes.create_string_buffer(max(1, len(pt) + TAG_BYTES))
            written = _wt.ULONG()
            st = self._cng.dll.BCryptEncrypt(
                self._hkey, pt_buf, len(pt), ctypes.byref(info), None, 0,
                out_buf, len(pt), ctypes.byref(written), 0)
            if st != 0:
                raise CryptoError("AES-GCM 加密失败：0x%08X" % (st & 0xFFFFFFFF))
            if written.value != len(pt):
                raise CryptoError("AES-GCM 加密输出长度异常")
            return out_buf.raw[:len(pt)] + tag_buf.raw[:TAG_BYTES]

    def decrypt(self, nonce: bytes, data: bytes, aad: bytes = b"") -> bytes:
        if len(nonce) != NONCE_BYTES:
            raise ValueError("AES-GCM nonce 必须 12 字节")
        raw = bytes(data)
        if len(raw) < TAG_BYTES:
            raise CryptoError("AES-GCM 密文过短（缺少 16 字节 tag）")
        ct, tag = raw[:-TAG_BYTES], raw[-TAG_BYTES:]
        with self._lock:
            if self._closed:
                raise CryptoError("Aes256Gcm 已关闭")
            nonce_buf = ctypes.create_string_buffer(bytes(nonce), NONCE_BYTES)
            aad_b = bytes(aad or b"")
            aad_buf = ctypes.create_string_buffer(aad_b, max(1, len(aad_b))) if aad_b else None
            tag_buf = ctypes.create_string_buffer(tag, TAG_BYTES)
            info = self._info(nonce_buf, aad_buf, len(aad_b), tag_buf)
            ct_buf = ctypes.create_string_buffer(ct, max(1, len(ct)))
            out_buf = ctypes.create_string_buffer(max(1, len(ct)))
            written = _wt.ULONG()
            st = self._cng.dll.BCryptDecrypt(
                self._hkey, ct_buf, len(ct), ctypes.byref(info), None, 0,
                out_buf, len(ct), ctypes.byref(written), 0)
            if (st & 0xFFFFFFFF) == 0xC000A002:
                raise CryptoError("AES-GCM 认证失败（密文/附加数据被篡改或密钥不匹配）")
            if st != 0:
                raise CryptoError("AES-GCM 解密失败：0x%08X" % (st & 0xFFFFFFFF))
            if written.value != len(ct):
                raise CryptoError("AES-GCM 解密输出长度异常")
            return out_buf.raw[:written.value]


class _CryptographyAesGcm:
    """非 Windows 平台回退（需要可选安装 cryptography）。"""

    def __init__(self, key: bytes):
        try:
            from cryptography.hazmat.primitives.ciphers.aead import AESGCM
        except Exception as exc:                                # noqa: BLE001
            raise CryptoUnavailable("非 Windows 平台需要 cryptography 库：%s" % exc)
        self._aead = AESGCM(key)

    def close(self):
        self._aead = None

    def encrypt(self, nonce: bytes, plaintext: bytes, aad: bytes = b"") -> bytes:
        if len(nonce) != NONCE_BYTES:
            raise ValueError("AES-GCM nonce 必须 12 字节")
        return self._aead.encrypt(bytes(nonce), bytes(plaintext), bytes(aad or b""))

    def decrypt(self, nonce: bytes, data: bytes, aad: bytes = b"") -> bytes:
        if len(nonce) != NONCE_BYTES:
            raise ValueError("AES-GCM nonce 必须 12 字节")
        try:
            return self._aead.decrypt(bytes(nonce), bytes(data), bytes(aad or b""))
        except Exception as exc:                                # noqa: BLE001
            raise CryptoError("AES-GCM 认证失败：%s" % exc)


class Aes256Gcm:
    """AES-256-GCM 封装：encrypt 返回 ciphertext||tag(16B)，decrypt 校验 tag/AAD。

    nonce 固定 12 字节（标准 GCM）。Windows 走 bcrypt.dll CNG（硬件加速），
    非 Windows 尝试 cryptography。任何篡改（密文/tag/nonce/AAD）都抛 CryptoError。
    """

    def __init__(self, key: bytes):
        if not isinstance(key, (bytes, bytearray, memoryview)):
            raise TypeError("AES-256 密钥必须是 bytes")
        raw = bytes(key)
        if len(raw) != KEY_BYTES:
            raise ValueError("AES-256-GCM 需要 32 字节密钥（收到 %d）" % len(raw))
        if os.name == "nt":
            self._impl = _CngAesGcm(raw)
        else:
            self._impl = _CryptographyAesGcm(raw)

    def encrypt(self, nonce: bytes, plaintext: bytes, aad: bytes = b"") -> bytes:
        return self._impl.encrypt(bytes(nonce), bytes(plaintext), bytes(aad or b""))

    def decrypt(self, nonce: bytes, data: bytes, aad: bytes = b"") -> bytes:
        return self._impl.decrypt(bytes(nonce), bytes(data), bytes(aad or b""))

    def close(self) -> None:
        try:
            self._impl.close()
        except Exception:                                       # noqa: BLE001
            pass

    def __del__(self):                                          # noqa: D401
        try:
            self.close()
        except Exception:                                       # noqa: BLE001
            pass


# --------------------------------------------------------------------------- P-256 ECDH 曲线运算（标准短 Weierstrass）
_P256_P = 0xFFFFFFFF00000001000000000000000000000000FFFFFFFFFFFFFFFFFFFFFFFF
_P256_A = _P256_P - 3
_P256_B = 0x5AC635D8AA3A93E7B3EBBD55769886BC651D06B0CC53B0F63BCE3C3E27D2604B
_P256_GX = 0x6B17D1F2E12C4247F8BCE6E563A440F277037D812DEB33A0F4A13945D898C296
_P256_GY = 0x4FE342E2FE1A7F9B8EE7EB4A7C0F9E162BCE33576B315ECECBB6406837BF51F5
_P256_N = 0xFFFFFFFF00000000FFFFFFFFFFFFFFFFBCE6FAADA7179E84F3B9CAC2FC632551


def _p256_double_jac(x1, y1, z1):
    if y1 == 0 or z1 == 0:
        return (0, 1, 0)
    p = _P256_P
    yy = y1 * y1 % p
    s = 4 * x1 * yy % p
    zz = z1 * z1 % p
    m = (3 * x1 * x1 + _P256_A * zz * zz) % p
    x3 = (m * m - 2 * s) % p
    y3 = (m * (s - x3) - 8 * yy * yy) % p
    z3 = 2 * y1 * z1 % p
    return (x3, y3, z3)


def _p256_add_jac(p1, p2):
    x1, y1, z1 = p1
    x2, y2, z2 = p2
    if z1 == 0:
        return p2
    if z2 == 0:
        return p1
    p = _P256_P
    z1z1 = z1 * z1 % p
    z2z2 = z2 * z2 % p
    u1 = x1 * z2z2 % p
    u2 = x2 * z1z1 % p
    s1 = y1 * z2 % p * z2z2 % p
    s2 = y2 * z1 % p * z1z1 % p
    h = (u2 - u1) % p
    r = (s2 - s1) % p
    if h == 0:
        if r == 0:
            return _p256_double_jac(x1, y1, z1)
        return (0, 1, 0)
    hh = h * h % p
    hhh = h * hh % p
    v = u1 * hh % p
    x3 = (r * r - hhh - 2 * v) % p
    y3 = (r * (v - x3) - s1 * hhh) % p
    z3 = h * z1 % p * z2 % p
    return (x3, y3, z3)


def _p256_scalar_mult(scalar: int, px: int, py: int):
    """P-256 标量乘（Jacobian 坐标，约 1.8ms/次）；返回 (x, y) 或 None（无穷远点）。"""
    if not (1 <= scalar < _P256_N):
        raise ValueError("P-256 私钥标量超出范围")
    if not (0 <= px < _P256_P and 0 <= py < _P256_P):
        raise ValueError("P-256 点坐标越界")
    if (py * py - (px * px * px + _P256_A * px + _P256_B)) % _P256_P != 0:
        raise ValueError("P-256 点不在曲线上")
    result = (0, 1, 0)
    point = (px, py, 1)
    k = scalar
    while k:
        if k & 1:
            result = _p256_add_jac(result, point)
        point = _p256_double_jac(*point)
        k >>= 1
    if result[2] == 0:
        return None
    p = _P256_P
    zinv = pow(result[2], p - 2, p)
    z2 = zinv * zinv % p
    return (result[0] * z2 % p, result[1] * z2 * zinv % p)


def _p256_parse_point(raw: bytes):
    """校验未压缩点 0x04||X(32B)||Y(32B) 在 P-256 曲线上，返回 (x, y)。"""
    if not isinstance(raw, (bytes, bytearray, memoryview)):
        raise ValueError("P-256 公钥必须是 bytes")
    data = bytes(raw)
    if len(data) != 65 or data[0] != 0x04:
        raise ValueError("P-256 公钥必须是 65 字节未压缩点（0x04||X||Y）")
    x = int.from_bytes(data[1:33], "big")
    y = int.from_bytes(data[33:65], "big")
    if not (0 <= x < _P256_P and 0 <= y < _P256_P):
        raise ValueError("P-256 公钥坐标越界")
    if (y * y - (x * x * x + _P256_A * x + _P256_B)) % _P256_P != 0:
        raise ValueError("P-256 公钥不在曲线上")
    return x, y


def _p256_public_from_scalar(d: int) -> tuple[bytes, int, int]:
    if not (1 <= d < _P256_N):
        raise ValueError("P-256 私钥标量超出范围（1..n-1）")
    pt = _p256_scalar_mult(d, _P256_GX, _P256_GY)
    if pt is None:
        raise ValueError("P-256 公钥计算得到无穷远点")
    return b"\x04" + pt[0].to_bytes(32, "big") + pt[1].to_bytes(32, "big"), pt[0], pt[1]


class EcdhP256:
    """ECDH P-256 临时密钥对。

    - 密钥对由 Windows CNG（bcrypt.dll `ECDH_P256`）生成并导出私钥标量；
    - ECDH 共享密钥 = 标准 x 坐标 32 字节大端（与 Java `KeyAgreement("ECDH")`
      `generateSecret()` 输出完全一致，RFC 5903 字节序）；
    - CNG 的 BCryptDeriveKey("RAW_SECRET") 在 Win11 返回 STATUS_NOT_SUPPORTED，
      因此共享密钥用纯 Python 大整数标量乘（约 1.8ms/次，握手一次可忽略），
      并在生成/导入时用 CNG 导出的公钥与标量交叉校验（见单测）。
    """

    def __init__(self, scalar: int, public_bytes: bytes):
        self._d = int(scalar)
        self._pub = bytes(public_bytes)
        self._closed = False
        self._lock = threading.Lock()

    @classmethod
    def generate(cls) -> "EcdhP256":
        if os.name == "nt":
            cng = _get_cng()
            dll = cng.dll
            h = _wt.HANDLE()
            st = dll.BCryptGenerateKeyPair(cng.ecdh_alg(), ctypes.byref(h), 256, 0)
            if st != 0:
                raise CryptoError("CNG ECDH 生成密钥对失败：0x%08X" % (st & 0xFFFFFFFF))
            try:
                st = dll.BCryptFinalizeKeyPair(h, 0)
                if st != 0:
                    raise CryptoError("CNG ECDH 完成密钥对失败：0x%08X" % (st & 0xFFFFFFFF))
                buf = ctypes.create_string_buffer(256)
                written = _wt.ULONG()
                st = dll.BCryptExportKey(
                    h, None, "ECCPRIVATEBLOB", buf, 256, ctypes.byref(written), 0)
                if st != 0:
                    raise CryptoError("CNG 导出 ECDH 私钥失败：0x%08X" % (st & 0xFFFFFFFF))
                raw = buf.raw[:written.value]
                if len(raw) != 104 or raw[:4] != b"ECK2":
                    raise CryptoError("CNG ECDH 私钥 blob 格式异常")
                cb_key = struct.unpack_from("<I", raw, 4)[0]
                if cb_key != 32:
                    raise CryptoError("CNG ECDH 私钥 blob 长度异常")
                x_bytes, y_bytes, d_bytes = raw[8:40], raw[40:72], raw[72:104]
                d = int.from_bytes(d_bytes, "big")
                computed, _cx, _cy = _p256_public_from_scalar(d)
                if computed[1:] != x_bytes + y_bytes:
                    raise CryptoError("CNG 导出的 P-256 公钥与私钥标量不一致")
                return cls(d, computed)
            finally:
                try:
                    dll.BCryptDestroyKey(h)
                except Exception:                               # noqa: BLE001
                    pass
        try:
            from cryptography.hazmat.primitives import serialization
            from cryptography.hazmat.primitives.asymmetric import ec
        except Exception as exc:                                # noqa: BLE001
            raise CryptoUnavailable("非 Windows 平台需要 cryptography 库：%s" % exc)
        priv = ec.generate_private_key(ec.SECP256R1())
        d = priv.private_numbers().private_value
        pub = priv.public_key().public_bytes(
            serialization.Encoding.X962, serialization.PublicFormat.UncompressedPoint)
        return cls(d, pub)

    @classmethod
    def from_private_scalar(cls, scalar) -> "EcdhP256":
        if isinstance(scalar, str):
            scalar = bytes.fromhex(scalar.strip())
        raw = bytes(scalar) if isinstance(scalar, (bytes, bytearray, memoryview)) else b""
        if len(raw) != 32:
            raise ValueError("P-256 私钥标量必须 32 字节大端")
        d = int.from_bytes(raw, "big")
        pub, x, y = _p256_public_from_scalar(d)
        if os.name == "nt":
            cng = _get_cng()
            dll = cng.dll
            blob = b"ECK2" + struct.pack("<I", 32) + x.to_bytes(32, "big") \
                + y.to_bytes(32, "big") + raw
            blob_buf = ctypes.create_string_buffer(blob, len(blob))
            h = _wt.HANDLE()
            st = dll.BCryptImportKeyPair(
                cng.ecdh_alg(), None, "ECCPRIVATEBLOB", ctypes.byref(h),
                blob_buf, len(blob), 0)
            if st != 0:
                raise CryptoError("CNG 导入 P-256 私钥失败：0x%08X" % (st & 0xFFFFFFFF))
            try:
                out = ctypes.create_string_buffer(128)
                written = _wt.ULONG()
                st = dll.BCryptExportKey(
                    h, None, "ECCPUBLICBLOB", out, 128, ctypes.byref(written), 0)
                if st != 0:
                    raise CryptoError("CNG 导出 P-256 公钥失败：0x%08X" % (st & 0xFFFFFFFF))
                exported = out.raw[:written.value]
                if len(exported) != 72 or exported[8:] != pub[1:]:
                    raise CryptoError("CNG 导入的 P-256 公钥与标量不一致")
            finally:
                try:
                    dll.BCryptDestroyKey(h)
                except Exception:                               # noqa: BLE001
                    pass
        return cls(d, pub)

    @property
    def public_key_bytes(self) -> bytes:
        return self._pub

    def export_private_scalar(self) -> bytes:
        with self._lock:
            if self._closed:
                raise CryptoError("EcdhP256 已关闭")
            return self._d.to_bytes(32, "big")

    def shared_secret(self, peer_public) -> bytes:
        """返回 32 字节大端 ECDH 共享密钥（x 坐标）。"""
        with self._lock:
            if self._closed:
                raise CryptoError("EcdhP256 已关闭")
            px, py = _p256_parse_point(peer_public)
            pt = _p256_scalar_mult(self._d, px, py)
            if pt is None:
                raise ValueError("ECDH 共享点为无穷远点（非法对端公钥）")
            return pt[0].to_bytes(32, "big")

    def close(self) -> None:
        with self._lock:
            self._closed = True
            self._d = 0

    def __del__(self):                                          # noqa: D401
        try:
            self.close()
        except Exception:                                       # noqa: BLE001
            pass


def public_key_fingerprint(public_key_bytes: bytes) -> str:
    """公钥指纹：SHA-256(65B 公钥) 十六进制前 32 字符（16 字节）。"""
    return hashlib.sha256(bytes(public_key_bytes)).hexdigest()[:32]


# --------------------------------------------------------------------------- HKDF-SHA256
def hkdf_extract(salt, ikm) -> bytes:
    salt_b = bytes(salt) if salt else b"\x00" * 32
    return hmac.new(salt_b, bytes(ikm), hashlib.sha256).digest()


def hkdf_expand(prk, info: bytes, length: int) -> bytes:
    if length <= 0 or length > 255 * 32:
        raise ValueError("HKDF 输出长度非法")
    out = b""
    block = b""
    counter = 1
    while len(out) < length:
        block = hmac.new(bytes(prk), block + bytes(info) + bytes([counter]),
                         hashlib.sha256).digest()
        out += block
        counter += 1
    return out[:length]


def hkdf_sha256(ikm, salt, info: bytes, length: int) -> bytes:
    return hkdf_expand(hkdf_extract(salt, ikm), info, length)


def _pin_bytes(pin) -> bytes:
    text = str(pin if pin is not None else "").strip()
    if not _PIN_RE.fullmatch(text):
        raise ValueError("PIN 必须是 6 位数字")
    return text.encode("ascii")


def derive_udp_session_keys(shared_secret: bytes, pin, host_nonce: bytes,
                            client_nonce: bytes) -> dict:
    """由 ECDH 共享密钥 + PIN + 双方 nonce 派生双向独立会话密钥。

    字节序/标签固定（供 Part 2 Java 对齐）：
      salt        = host_nonce(16B raw) || client_nonce(16B raw)
      prk_punch   = HKDF-Extract(salt, Z)
      prk_traffic = HKDF-Extract(salt, Z || PIN(6 位 ASCII))
      k_*         = HKDF-Expand(prk_*, label, 32)   # 见 _HKDF_LABELS（k_c2s/k_s2c 由 prk_traffic）
      prefix_*    = HKDF-Expand(prk_punch, label, 4)  # 12B nonce 前 4 字节（全部来自 prk_punch！

    注意：流量包的 nonce prefix 也由 prk_punch 派生（PIN 无关），这样 PIN 输错的客户端
    其流量包仍能按 prefix 定位到会话，主机尝试用正确 PIN 派生密钥做 GCM 解密失败后
    才能准确计入 PIN 错误限流并回 AUTH_FAIL（prefix 不是秘密，仅作会话/密钥路由标签）。
    """
    z = bytes(shared_secret)
    if len(z) != 32:
        raise ValueError("ECDH 共享密钥必须 32 字节")
    host_n = bytes(host_nonce)
    client_n = bytes(client_nonce)
    if len(host_n) != 16 or len(client_n) != 16:
        raise ValueError("host_nonce / client_nonce 必须各 16 字节")
    pin_b = _pin_bytes(pin)
    salt = host_n + client_n
    prk_punch = hkdf_extract(salt, z)
    prk_traffic = hkdf_extract(salt, z + pin_b)
    return {
        "salt": salt,
        "prk_punch": prk_punch,
        "prk_traffic": prk_traffic,
        "k_punch_c2s": hkdf_expand(prk_punch, _HKDF_LABELS["k_punch_c2s"].encode("ascii"), 32),
        "k_punch_s2c": hkdf_expand(prk_punch, _HKDF_LABELS["k_punch_s2c"].encode("ascii"), 32),
        "k_c2s": hkdf_expand(prk_traffic, _HKDF_LABELS["k_c2s"].encode("ascii"), 32),
        "k_s2c": hkdf_expand(prk_traffic, _HKDF_LABELS["k_s2c"].encode("ascii"), 32),
        "prefix_punch_c2s": hkdf_expand(
            prk_punch, _HKDF_LABELS["prefix_punch_c2s"].encode("ascii"), 4),
        "prefix_punch_s2c": hkdf_expand(
            prk_punch, _HKDF_LABELS["prefix_punch_s2c"].encode("ascii"), 4),
        "prefix_c2s": hkdf_expand(
            prk_punch, _HKDF_LABELS["prefix_c2s"].encode("ascii"), 4),
        "prefix_s2c": hkdf_expand(
            prk_punch, _HKDF_LABELS["prefix_s2c"].encode("ascii"), 4),
    }


# --------------------------------------------------------------------------- STUN (RFC 5389)
STUN_MAGIC_COOKIE = 0x2112A442
STUN_MAGIC_BYTES = struct.pack(">I", STUN_MAGIC_COOKIE)
STUN_BINDING_REQUEST = 0x0001
STUN_BINDING_SUCCESS = 0x0101
STUN_BINDING_ERROR = 0x0111
STUN_ATTR_MAPPED_ADDRESS = 0x0001
STUN_ATTR_XOR_MAPPED_ADDRESS = 0x0020


class StunError(ProtocolError):
    """STUN 报文非法。"""


def is_stun_message(data: bytes) -> bool:
    return (isinstance(data, (bytes, bytearray)) and len(data) >= 20
            and (data[0] & 0xC0) == 0 and data[4:8] == STUN_MAGIC_BYTES)


def build_stun_binding_request(transaction_id=None):
    """构造 RFC 5389 Binding Request（20 字节），返回 (报文, 12B transaction_id)。"""
    if transaction_id is None:
        txid = secrets.token_bytes(12)
    else:
        txid = bytes(transaction_id)
        if len(txid) != 12:
            raise ValueError("STUN transaction_id 必须 12 字节")
    header = struct.pack(">HHI", STUN_BINDING_REQUEST, 0, STUN_MAGIC_COOKIE) + txid
    return header, txid


def _decode_stun_addr(attr_value: bytes, xor: bool, txid: bytes) -> dict:
    if len(attr_value) < 4:
        raise StunError("STUN 地址属性过短")
    family = attr_value[1]
    port = struct.unpack(">H", attr_value[2:4])[0]
    raw_addr = attr_value[4:]
    if xor:
        port ^= (STUN_MAGIC_COOKIE >> 16)
        mask = STUN_MAGIC_BYTES + txid
        raw_addr = bytes(a ^ b for a, b in zip(raw_addr, mask[:len(raw_addr)]))
    if family == 0x01:
        if len(raw_addr) != 4:
            raise StunError("IPv4 地址属性长度非法")
        ip = str(ipaddress.IPv4Address(raw_addr))
        fam = "ipv4"
    elif family == 0x02:
        if len(raw_addr) != 16:
            raise StunError("IPv6 地址属性长度非法")
        ip = str(ipaddress.IPv6Address(raw_addr))
        fam = "ipv6"
    else:
        raise StunError("未知 STUN 地址族：%s" % family)
    return {"family": fam, "ip": ip, "port": int(port), "xor": bool(xor)}


def parse_stun_binding_response(data: bytes, expected_txid=None) -> dict:
    """解析 STUN Binding Success Response，返回 {family, ip, port, xor, txid}。"""
    raw = bytes(data or b"")
    if len(raw) < 20:
        raise StunError("STUN 报文不足 20 字节")
    msg_type, msg_len, cookie = struct.unpack(">HHI", raw[:8])
    if cookie != STUN_MAGIC_COOKIE:
        raise StunError("STUN magic cookie 不匹配")
    if msg_type != STUN_BINDING_SUCCESS:
        raise StunError("不是 STUN Binding Success 响应（0x%04X）" % msg_type)
    txid = raw[8:20]
    if expected_txid is not None and txid != bytes(expected_txid):
        raise StunError("STUN transaction_id 不匹配")
    if 20 + msg_len > len(raw):
        raise StunError("STUN 报文长度字段越界")
    pos = 20
    end = 20 + msg_len
    xor_result = None
    mapped_result = None
    while pos + 4 <= end:
        attr_type, attr_len = struct.unpack(">HH", raw[pos:pos + 4])
        pos += 4
        if pos + attr_len > end:
            raise StunError("STUN 属性长度越界")
        value = raw[pos:pos + attr_len]
        pos += attr_len + ((-attr_len) % 4)
        if attr_type == STUN_ATTR_XOR_MAPPED_ADDRESS and xor_result is None:
            xor_result = _decode_stun_addr(value, True, txid)
        elif attr_type == STUN_ATTR_MAPPED_ADDRESS and mapped_result is None:
            mapped_result = _decode_stun_addr(value, False, txid)
    result = xor_result or mapped_result
    if result is None:
        raise StunError("STUN 响应缺少 XOR-MAPPED-ADDRESS / MAPPED-ADDRESS")
    result["txid"] = txid
    return result


def parse_stun_server_url(url: str) -> tuple[str, int]:
    text = str(url or "").strip()
    if not text:
        raise ValueError("STUN 地址为空")
    if "://" in text:
        text = text.split("://", 1)[1]
    elif text.lower().startswith("stun:"):
        text = text[5:]
    text = text.strip("/")
    if text.startswith("["):
        end = text.find("]")
        if end < 0:
            raise ValueError("STUN IPv6 地址缺少 ]")
        host = text[1:end]
        rest = text[end + 1:]
        port = int(rest[1:]) if rest.startswith(":") and rest[1:] else 3478
    elif text.count(":") == 1:
        host, port_text = text.rsplit(":", 1)
        port = int(port_text) if port_text.isdigit() else 3478
    else:
        host, port = text, 3478
    if not host or not (1 <= port <= 65535):
        raise ValueError("STUN 地址非法：%r" % url)
    return host, port


def default_stun_servers() -> list[str]:
    """默认 STUN 列表；环境变量 PHOTO_SORTER_UDP_STUN 可覆盖（空字符串=禁用）。"""
    raw = os.environ.get("PHOTO_SORTER_UDP_STUN")
    if raw is None:
        return list(DEFAULT_STUN_SERVERS)
    return [item.strip() for item in raw.split(",") if item.strip()]


# --------------------------------------------------------------------------- 协议帧编解码
class _Writer:
    def __init__(self):
        self.parts = []

    def u8(self, v):
        self.parts.append(struct.pack(">B", int(v) & 0xFF))

    def u16(self, v):
        self.parts.append(struct.pack(">H", int(v) & 0xFFFF))

    def u32(self, v):
        self.parts.append(struct.pack(">I", int(v) & 0xFFFFFFFF))

    def u64(self, v):
        self.parts.append(struct.pack(">Q", int(v) & 0xFFFFFFFFFFFFFFFF))

    def text(self, s):
        b = str(s).encode("utf-8")
        self.u16(len(b))
        self.parts.append(b)

    def getvalue(self) -> bytes:
        return b"".join(self.parts)


class _Reader:
    def __init__(self, data: bytes):
        self.data = bytes(data)
        self.pos = 0

    def remaining(self) -> int:
        return len(self.data) - self.pos

    def take(self, n: int) -> bytes:
        if n < 0 or self.pos + n > len(self.data):
            raise ProtocolError("帧长度不足")
        out = self.data[self.pos:self.pos + n]
        self.pos += n
        return out

    def u8(self) -> int:
        return self.take(1)[0]

    def u16(self) -> int:
        return struct.unpack(">H", self.take(2))[0]

    def u32(self) -> int:
        return struct.unpack(">I", self.take(4))[0]

    def u64(self) -> int:
        return struct.unpack(">Q", self.take(8))[0]

    def text(self) -> str:
        n = self.u16()
        raw = self.take(n)
        try:
            return raw.decode("utf-8")
        except UnicodeDecodeError:
            raise ProtocolError("帧内文本不是合法 UTF-8")


def _check_frame_size(frame: bytes) -> bytes:
    if len(frame) > MAX_PAYLOAD:
        raise ProtocolError("帧超过 MAX_PAYLOAD=%d 字节（实际 %d）" % (MAX_PAYLOAD, len(frame)))
    return frame


def _pack_headers(w: _Writer, headers) -> None:
    items = list((headers or {}).items())
    if len(items) > 64:
        raise ProtocolError("请求头数量过多")
    w.u16(len(items))
    for key, value in items:
        name = str(key)
        val = str(value)
        if any(ch in name or ch in val for ch in ("\r", "\n", "\x00")):
            raise ProtocolError("请求头包含非法控制字符")
        w.text(name)
        w.text(val)


def _unpack_headers(r: _Reader) -> dict:
    count = r.u16()
    if count > 64:
        raise ProtocolError("请求头数量过多")
    headers = {}
    for _ in range(count):
        name = r.text()
        value = r.text()
        headers[name] = value
    return headers


# PUNCH / PUNCH_ACK
def encode_punch(token: int) -> bytes:
    return _check_frame_size(struct.pack(">BQ", FRAME_PUNCH, int(token) & 0xFFFFFFFFFFFFFFFF))


def encode_punch_ack(token: int) -> bytes:
    return _check_frame_size(struct.pack(">BQ", FRAME_PUNCH_ACK, int(token) & 0xFFFFFFFFFFFFFFFF))


# AUTH / AUTH_OK / AUTH_FAIL
def encode_auth(client_id: str) -> bytes:
    w = _Writer()
    w.u8(FRAME_AUTH)
    w.text(client_id)
    return _check_frame_size(w.getvalue())


def encode_auth_ok(status: int = 200) -> bytes:
    return _check_frame_size(struct.pack(">BH", FRAME_AUTH_OK, int(status)))


def encode_auth_fail(status: int, remaining: int = 0, retry_after: int = 0) -> bytes:
    return _check_frame_size(struct.pack(
        ">BHBI", FRAME_AUTH_FAIL, int(status) & 0xFFFF,
        max(0, min(255, int(remaining))), int(retry_after) & 0xFFFFFFFF))


# STREAM_OPEN
def encode_stream_open(stream_id: int, method: str, path: str, headers=None) -> bytes:
    """STREAM_OPEN 请求帧：u32 stream_id + u8 flavor=0 + method + path + headers。"""
    w = _Writer()
    w.u8(FRAME_STREAM_OPEN)
    w.u32(stream_id)
    w.u8(STREAM_OPEN_REQUEST)
    w.text(str(method or "").upper())
    w.text(str(path or ""))
    _pack_headers(w, headers)
    return _check_frame_size(w.getvalue())


def encode_stream_open_response(stream_id: int, status: int, headers=None) -> bytes:
    """STREAM_OPEN 响应帧：u32 stream_id + u8 flavor=1 + u16 status + headers。"""
    w = _Writer()
    w.u8(FRAME_STREAM_OPEN)
    w.u32(stream_id)
    w.u8(STREAM_OPEN_RESPONSE)
    w.u16(int(status) & 0xFFFF)
    _pack_headers(w, headers)
    return _check_frame_size(w.getvalue())


# STREAM_DATA / FIN / RST
def encode_stream_data(stream_id: int, offset: int, chunk: bytes) -> bytes:
    raw = bytes(chunk)
    if len(raw) > MAX_DATA_CHUNK:
        raise ProtocolError("STREAM_DATA 单片超过 %d 字节" % MAX_DATA_CHUNK)
    if not raw:
        raise ProtocolError("STREAM_DATA 不允许空负载")
    return struct.pack(">BIQ", FRAME_STREAM_DATA, int(stream_id) & 0xFFFFFFFF,
                       int(offset) & 0xFFFFFFFFFFFFFFFF) + raw


def encode_stream_fin(stream_id: int, total_len: int) -> bytes:
    return _check_frame_size(struct.pack(
        ">BIQ", FRAME_STREAM_FIN, int(stream_id) & 0xFFFFFFFF,
        int(total_len) & 0xFFFFFFFFFFFFFFFF))


def encode_stream_rst(stream_id: int, code: int = RST_CANCEL) -> bytes:
    return _check_frame_size(struct.pack(
        ">BIH", FRAME_STREAM_RST, int(stream_id) & 0xFFFFFFFF, int(code) & 0xFFFF))


# SACK / KEEPALIVE
def encode_sack(ack_seq: int, bits: int) -> bytes:
    """SACK：u64 ack_seq + 32B mask；bit i（byte i//8 的 bit i%8）= 序号 (ack_seq - i) 已收到。"""
    mask = int(bits) & ((1 << SACK_WINDOW) - 1)
    return _check_frame_size(
        struct.pack(">BQ", FRAME_SACK, int(ack_seq) & 0xFFFFFFFFFFFFFFFF)
        + mask.to_bytes(SACK_WINDOW // 8, "little"))


def encode_keepalive() -> bytes:
    return bytes([FRAME_KEEPALIVE])


def parse_frame(frame: bytes) -> dict:
    """解析明文帧，返回带 type 字段的 dict；非法帧抛 ProtocolError。"""
    raw = bytes(frame or b"")
    if not raw:
        raise ProtocolError("空帧")
    ftype = raw[0]
    r = _Reader(raw[1:])
    if ftype == FRAME_PUNCH:
        if r.remaining() != 8:
            raise ProtocolError("PUNCH 帧长度非法")
        return {"type": ftype, "token": r.u64()}
    if ftype == FRAME_PUNCH_ACK:
        if r.remaining() != 8:
            raise ProtocolError("PUNCH_ACK 帧长度非法")
        return {"type": ftype, "token": r.u64()}
    if ftype == FRAME_AUTH_FAIL:
        if r.remaining() != 7:
            raise ProtocolError("AUTH_FAIL 帧长度非法")
        return {"type": ftype, "status": r.u16(), "remaining": r.u8(),
                "retry_after": r.u32()}
    if ftype == FRAME_STREAM_OPEN:
        stream_id = r.u32()
        flavor = r.u8()
        if flavor == STREAM_OPEN_REQUEST:
            method = r.text()
            path = r.text()
            headers = _unpack_headers(r)
            if r.remaining() != 0:
                raise ProtocolError("STREAM_OPEN 请求帧有多余字节")
            return {"type": ftype, "stream_id": stream_id, "flavor": flavor,
                    "method": method, "path": path, "headers": headers}
        if flavor == STREAM_OPEN_RESPONSE:
            status = r.u16()
            headers = _unpack_headers(r)
            if r.remaining() != 0:
                raise ProtocolError("STREAM_OPEN 响应帧有多余字节")
            return {"type": ftype, "stream_id": stream_id, "flavor": flavor,
                    "status": status, "headers": headers}
        raise ProtocolError("STREAM_OPEN flavor 非法：%s" % flavor)
    if ftype == FRAME_STREAM_DATA:
        if r.remaining() < 12:
            raise ProtocolError("STREAM_DATA 帧头不足")
        stream_id = r.u32()
        offset = r.u64()
        chunk = r.take(r.remaining())
        if not chunk:
            raise ProtocolError("STREAM_DATA 负载为空")
        return {"type": ftype, "stream_id": stream_id, "offset": offset,
                "chunk": chunk}
    if ftype == FRAME_STREAM_FIN:
        if r.remaining() != 12:
            raise ProtocolError("STREAM_FIN 帧长度非法")
        return {"type": ftype, "stream_id": r.u32(), "total_len": r.u64()}
    if ftype == FRAME_STREAM_RST:
        if r.remaining() != 6:
            raise ProtocolError("STREAM_RST 帧长度非法")
        return {"type": ftype, "stream_id": r.u32(), "code": r.u16()}
    if ftype == FRAME_SACK:
        if r.remaining() != 8 + SACK_WINDOW // 8:
            raise ProtocolError("SACK 帧长度非法")
        ack_seq = r.u64()
        mask_raw = r.take(SACK_WINDOW // 8)
        bits = int.from_bytes(mask_raw, "little")
        return {"type": ftype, "ack_seq": ack_seq, "bits": bits, "mask": mask_raw}
    if ftype == FRAME_KEEPALIVE:
        if r.remaining() != 0:
            raise ProtocolError("KEEPALIVE 帧长度非法")
        return {"type": ftype}
    if ftype == FRAME_AUTH:
        client_id = r.text()
        if r.remaining() != 0:
            raise ProtocolError("AUTH 帧有多余字节")
        return {"type": ftype, "client_id": client_id}
    if ftype == FRAME_AUTH_OK:
        if r.remaining() != 2:
            raise ProtocolError("AUTH_OK 帧长度非法")
        return {"type": ftype, "status": r.u16()}
    raise ProtocolError("未知帧类型：0x%02X" % ftype)


# --------------------------------------------------------------------------- 防重放窗口 / 加密包
class ReplayWindow:
    """防重放滑动窗口：拒绝重复序号与过旧序号（窗口 size 包，默认 1024）。"""

    def __init__(self, size: int = REPLAY_WINDOW):
        if int(size) < 64:
            raise ValueError("防重放窗口至少 64 包")
        self.size = int(size)
        self.max_seq = 0
        self.bits = 0
        self._mask = (1 << self.size) - 1

    def is_fresh(self, seq: int) -> bool:
        seq = int(seq)
        if seq <= 0:
            return False
        if seq > self.max_seq:
            return True
        return (self.max_seq - seq) < self.size and not (self.bits >> (self.max_seq - seq)) & 1

    def mark(self, seq: int) -> bool:
        seq = int(seq)
        if seq <= 0:
            return False
        if seq > self.max_seq:
            shift = seq - self.max_seq
            if shift >= self.size:
                # 超大 seq 直接跨过整个窗口：不左移大整数，避免超大 seq 造成大内存分配（DoS 防护）
                self.bits = 1
            else:
                self.bits = ((self.bits << shift) | 1) & self._mask
            self.max_seq = seq
            return True
        if (self.max_seq - seq) >= self.size:
            return False
        bit = 1 << (self.max_seq - seq)
        if self.bits & bit:
            return False
        self.bits |= bit
        return True

    def sack_bits(self, window_bits: int = SACK_WINDOW) -> int:
        return self.bits & ((1 << window_bits) - 1)


class PacketCipher:
    """单方向加密上下文：nonce = prefix(4B) || seq(8B BE)，AAD=PSU1，密文后附 16B tag。"""

    def __init__(self, key: bytes, prefix: bytes, *, replay_window: int = REPLAY_WINDOW,
                 aead: Aes256Gcm | None = None):
        if len(key) != KEY_BYTES:
            raise ValueError("PacketCipher 需要 32 字节密钥")
        if len(prefix) != NONCE_PREFIX_BYTES:
            raise ValueError("PacketCipher 需要 4 字节 nonce prefix")
        self.prefix = bytes(prefix)
        self._aead = aead if aead is not None else Aes256Gcm(key)
        self._send_lock = threading.Lock()
        self._send_seq = 0
        self._recv_lock = threading.Lock()
        self._replay = ReplayWindow(replay_window)
        self.packets_sealed = 0
        self.packets_opened = 0

    def seal(self, plaintext: bytes, seq: int | None = None):
        """加密一帧，返回 (datagram, seq)；seq 严格单调递增（不复用 nonce）。"""
        pt = bytes(plaintext)
        if len(pt) > MAX_PAYLOAD:
            raise ProtocolError("明文超过 MAX_PAYLOAD=%d" % MAX_PAYLOAD)
        with self._send_lock:
            if seq is None:
                nxt = self._send_seq + 1
                if nxt >= (1 << 64):
                    raise CryptoError("nonce 序号耗尽")
                use_seq = nxt
            else:
                use_seq = int(seq)
                if use_seq <= self._send_seq:
                    raise CryptoError("nonce 序号必须单调递增")
            nonce = self.prefix + struct.pack(">Q", use_seq)
            ct = self._aead.encrypt(nonce, pt, AAD)
            self._send_seq = use_seq
            self.packets_sealed += 1
            return nonce + ct, use_seq

    def open(self, datagram: bytes):
        """校验前缀/防重放/GCM，返回 (plaintext, seq)；失败抛 ReplayError/CryptoError。"""
        raw = bytes(datagram or b"")
        if len(raw) < NONCE_BYTES + TAG_BYTES:
            raise CryptoError("UDP 包过短（%d 字节）" % len(raw))
        nonce = raw[:NONCE_BYTES]
        if nonce[:NONCE_PREFIX_BYTES] != self.prefix:
            raise CryptoError("nonce prefix 不匹配")
        seq = struct.unpack(">Q", nonce[NONCE_PREFIX_BYTES:])[0]
        if len(raw) > MAX_DATAGRAM:
            raise CryptoError("UDP 包超过最大长度")
        with self._recv_lock:
            if not self._replay.is_fresh(seq):
                raise ReplayError("重复包或过旧序号（seq=%d）" % seq)
            plaintext = self._aead.decrypt(nonce, raw[NONCE_BYTES:], AAD)
            if not self._replay.mark(seq):
                raise ReplayError("重复包（seq=%d）" % seq)
            self.packets_opened += 1
            return plaintext, seq

    def sack_snapshot(self):
        with self._recv_lock:
            return self._replay.max_seq, self._replay.sack_bits()

    @property
    def last_send_seq(self) -> int:
        with self._send_lock:
            return self._send_seq

    def close(self) -> None:
        try:
            self._aead.close()
        except Exception:                                       # noqa: BLE001
            pass


# --------------------------------------------------------------------------- UDP 套接字层
class UdpEndpoint:
    """绑定 IPv4(0.0.0.0) + IPv6([::], V6ONLY=1) 的持久 UDP 套接字 + 单线程收包循环。"""

    def __init__(self, bind_port: int = 0, *, log=None):
        self._log = log or (lambda _m: None)
        self._lock = threading.RLock()
        self._sockets = {}
        self._ports = {}
        self._selector = None
        self._thread = None
        self._stop_event = threading.Event()
        self._started = False
        self._pending_stun = {}
        self._on_datagram = None
        self.stats = {"tx_packets": 0, "tx_bytes": 0, "rx_packets": 0, "rx_bytes": 0,
                      "tx_errors": 0, "unknown_prefix": 0}
        self._bind(bind_port)

    def _bind(self, bind_port: int) -> None:
        wanted = int(bind_port or 0)
        v6 = None
        if socket.has_ipv6:
            try:
                s6 = socket.socket(socket.AF_INET6, socket.SOCK_DGRAM)
                s6.setsockopt(socket.IPPROTO_IPV6, socket.IPV6_V6ONLY, 1)
                for opt in (socket.SO_RCVBUF, socket.SO_SNDBUF):
                    try:
                        s6.setsockopt(socket.SOL_SOCKET, opt, 4 * 1024 * 1024)
                    except OSError:
                        pass
                s6.bind(("::", wanted))
                s6.setblocking(False)
                v6 = s6
                self._sockets["ipv6"] = s6
                self._ports["ipv6"] = int(s6.getsockname()[1])
            except OSError:
                if v6 is not None:
                    try:
                        v6.close()
                    except OSError:
                        pass
                v6 = None
        v4_port = 0
        if wanted:
            v4_port = wanted
        elif "ipv6" in self._ports:
            v4_port = self._ports["ipv6"]
        try:
            s4 = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
            for opt in (socket.SO_RCVBUF, socket.SO_SNDBUF):
                try:
                    s4.setsockopt(socket.SOL_SOCKET, opt, 4 * 1024 * 1024)
                except OSError:
                    pass
            try:
                s4.bind(("0.0.0.0", v4_port))
            except OSError:
                if wanted:
                    raise
                s4.bind(("0.0.0.0", 0))
            s4.setblocking(False)
            self._sockets["ipv4"] = s4
            self._ports["ipv4"] = int(s4.getsockname()[1])
        except OSError:
            if "ipv6" not in self._sockets:
                raise
        if not self._sockets:
            raise OSError("无法绑定任何 UDP 套接字（IPv4/IPv6 均失败）")

    @property
    def ports(self) -> dict:
        return dict(self._ports)

    @property
    def families(self) -> list:
        return [fam for fam in ("ipv4", "ipv6") if fam in self._sockets]

    def on_datagram(self, callback) -> None:
        self._on_datagram = callback

    def start(self) -> None:
        with self._lock:
            if self._started:
                return
            self._started = True
            self._stop_event.clear()
            self._selector = selectors.DefaultSelector()
            for fam, sock in self._sockets.items():
                self._selector.register(sock, selectors.EVENT_READ, fam)
            thread = threading.Thread(target=self._recv_loop, name="udp-endpoint-rx",
                                      daemon=True)
            self._thread = thread
            thread.start()

    def stop(self) -> None:
        self._stop_event.set()
        thread = self._thread
        if thread is not None and thread.is_alive() and thread is not threading.current_thread():
            thread.join(timeout=1.0)
        with self._lock:
            selector = self._selector
            self._selector = None
            if selector is not None:
                try:
                    selector.close()
                except Exception:                           # noqa: BLE001
                    pass
            for sock in list(self._sockets.values()):
                try:
                    sock.close()
                except Exception:                           # noqa: BLE001
                    pass
            self._sockets.clear()
            self._ports = {}
            self._started = False
            self._thread = None

    def _recv_loop(self) -> None:
        while not self._stop_event.is_set():
            selector = self._selector
            if selector is None:
                break
            try:
                events = selector.select(0.05)
            except Exception:                                  # noqa: BLE001
                break
            for key, _mask in events:
                sock = key.fileobj
                while True:
                    try:
                        data, addr = sock.recvfrom(65535)
                    except (BlockingIOError, InterruptedError):
                        break
                    except OSError:
                        break
                    if not data:
                        continue
                    with self._lock:
                        self.stats["rx_packets"] += 1
                        self.stats["rx_bytes"] += len(data)
                    host, port = addr[0], int(addr[1])
                    if self._handle_stun_response(data):
                        continue
                    callback = self._on_datagram
                    if callback is not None:
                        try:
                            callback(data, (host, port), key.data)
                        except Exception as exc:            # noqa: BLE001
                            self._log("UDP 收包回调异常：%s" % exc)

    def _handle_stun_response(self, data: bytes) -> bool:
        if not is_stun_message(data):
            return False
        txid = bytes(data[8:20])
        with self._lock:
            entry = self._pending_stun.pop(txid, None)
        if entry is None:
            return False
        try:
            result = parse_stun_binding_response(data, expected_txid=txid)
        except StunError:
            return True
        entry["result"] = result
        entry["event"].set()
        return True

    def send_to(self, host: str, port: int, data: bytes) -> bool:
        host_text = str(host or "").strip().strip("[]")
        if "%" in host_text:
            host_text = host_text.split("%", 1)[0]
        fam = "ipv6" if ":" in host_text else "ipv4"
        sock = self._sockets.get(fam)
        if sock is None or not data:
            self.stats["tx_errors"] += 1
            return False
        try:
            addr = (host_text, int(port)) if fam == "ipv4" else (host_text, int(port), 0, 0)
            sock.sendto(data, addr)
        except OSError:
            self.stats["tx_errors"] += 1
            return False
        with self._lock:
            self.stats["tx_packets"] += 1
            self.stats["tx_bytes"] += len(data)
        return True

    def stun_probe_once(self, host: str, port: int, family: str, timeout: float = 0.7):
        sock = self._sockets.get(family)
        if sock is None:
            return None
        request, txid = build_stun_binding_request()
        entry = {"event": threading.Event(), "result": None}
        with self._lock:
            self._pending_stun[txid] = entry
        try:
            try:
                addr = (host, int(port)) if family == "ipv4" else (host, int(port), 0, 0)
                sock.sendto(request, addr)
            except OSError:
                return None
            started = time.time()
            while True:
                remain = timeout - (time.time() - started)
                if remain <= 0 or self._stop_event.is_set():
                    return entry["result"]
                if entry["event"].wait(min(remain, 0.05)):
                    return entry["result"]
        finally:
            with self._lock:
                self._pending_stun.pop(txid, None)


def probe_stun_endpoint(endpoint: UdpEndpoint, servers, *, timeout: float = 0.7,
                        stop_event: threading.Event | None = None) -> dict:
    """从已绑定套接字向多个 STUN 服务器发 Binding Request，返回各地址族的 srflx 结果。"""
    result = {}
    for family in endpoint.families:
        gai_family = socket.AF_INET if family == "ipv4" else socket.AF_INET6
        for server in servers or []:
            if stop_event is not None and stop_event.is_set():
                return result
            try:
                host, port = parse_stun_server_url(server)
            except ValueError:
                continue
            addrs = []
            try:
                for info in socket.getaddrinfo(host, port, gai_family, socket.SOCK_DGRAM):
                    sockaddr = info[4]
                    if (sockaddr[0], int(sockaddr[1])) not in addrs:
                        addrs.append((sockaddr[0], int(sockaddr[1])))
            except OSError:
                continue
            got = None
            for addr_host, addr_port in addrs[:2]:
                if stop_event is not None and stop_event.is_set():
                    return result
                mapped = endpoint.stun_probe_once(addr_host, addr_port, family, timeout)
                if mapped is not None:
                    got = mapped
                    break
            if got is not None and got.get("family") == family:
                result[family] = {"ip": got["ip"], "port": int(got["port"]),
                                  "server": str(server)}
                break
    return result


# --------------------------------------------------------------------------- 候选地址
def _normalize_candidate_list(raw, default_ports=None, *, include_loopback=True,
                              max_count: int = MAX_CANDIDATES) -> list[dict]:
    """规范化候选地址列表 [{host, port, kind}]；只接受 IP 字面量，过滤非法项。"""
    default_ports = default_ports or {}
    out = []
    seen = set()
    items = raw if isinstance(raw, (list, tuple)) else []
    for item in items:
        host = ""
        port = 0
        kind = ""
        if isinstance(item, str):
            text = item.strip()
            if not text:
                continue
            if text.startswith("["):
                end = text.find("]")
                if end < 0:
                    continue
                host = text[1:end]
                rest = text[end + 1:]
                port = int(rest[1:]) if rest.startswith(":") and rest[1:].isdigit() else 0
            elif text.count(":") == 1:
                host, port_text = text.rsplit(":", 1)
                port = int(port_text) if port_text.isdigit() else 0
            else:
                host = text
        elif isinstance(item, dict):
            host = str(item.get("host") or "").strip()
            try:
                port = int(item.get("port") or 0)
            except (TypeError, ValueError):
                continue
            kind = str(item.get("kind") or "").strip().lower()
        else:
            continue
        host = host.strip().strip("[]")
        if "%" in host:
            host = host.split("%", 1)[0]
        try:
            ip = ipaddress.ip_address(host)
        except ValueError:
            continue
        if isinstance(ip, ipaddress.IPv6Address) and ip.ipv4_mapped is not None:
            ip = ip.ipv4_mapped
        host = str(ip)
        fam = "ipv6" if ":" in host else "ipv4"
        if ip.is_loopback and not include_loopback:
            continue
        if ip.is_unspecified or ip.is_multicast:
            continue
        if not port:
            port = int(default_ports.get(fam) or 0)
        if not (1 <= port <= 65535):
            continue
        if not kind:
            if ip.is_loopback:
                kind = "loopback"
            elif fam == "ipv4":
                kind = "lan_ipv4"
            else:
                kind = "global_ipv6"
        if not _KIND_RE.fullmatch(kind):
            kind = "other"
        key = (host, port)
        if key in seen:
            continue
        seen.add(key)
        out.append({"host": host, "port": port, "kind": kind})
        if len(out) >= max_count:
            break
    return out


def build_local_candidates(endpoint: UdpEndpoint, local_candidates=None,
                           extra_public_ipv4: str = "", srflx=None) -> list[dict]:
    """收集本机 UDP 候选：物理 IPv4 / 公网 IPv6（lan_access 已过滤虚拟网卡）+ srflx。"""
    ports = endpoint.ports
    out = []
    if local_candidates is not None:
        out.extend(_normalize_candidate_list(local_candidates, ports))
    else:
        try:
            entries = lan_access.detect_local_addresses(0)
        except Exception:                                       # noqa: BLE001
            entries = []
        for entry in entries:
            host = str(entry.get("host") or "").strip()
            fam = "ipv6" if ":" in host else "ipv4"
            port = int(ports.get(fam) or 0)
            if not port:
                continue
            out.append({"host": host, "port": port,
                        "kind": str(entry.get("kind") or ("global_ipv6" if fam == "ipv6" else "lan_ipv4"))})
        if extra_public_ipv4 and ports.get("ipv4"):
            try:
                if lan_access.classify_public_ipv4(extra_public_ipv4) == "public_ipv4":
                    out.append({"host": lan_access.normalize_ip_text(extra_public_ipv4),
                                "port": int(ports["ipv4"]), "kind": "public_ipv4"})
            except Exception:                                   # noqa: BLE001
                pass
    for fam, item in (srflx or {}).items():
        if isinstance(item, dict) and item.get("ip") and item.get("port"):
            out.append({
                "host": str(item["ip"]),
                "port": int(item["port"]),
                "kind": "srflx_ipv6" if fam == "ipv6" else "srflx_ipv4",
            })
    deduped = []
    seen = set()
    for item in out:
        key = (item["host"], item["port"])
        if key in seen:
            continue
        seen.add(key)
        deduped.append(item)
    return deduped[:MAX_CANDIDATES]


def expand_punch_targets(candidates) -> list[tuple[str, int]]:
    """把候选转成打洞目标：IPv4 srflx/public 额外做 +1..+12 端口预测小突发。"""
    targets = []
    seen = set()

    def add(host, port):
        key = (host, int(port))
        if key not in seen and 1 <= int(port) <= 65535:
            seen.add(key)
            targets.append(key)

    for item in _normalize_candidate_list(candidates):
        host, port, kind = item["host"], item["port"], item["kind"]
        add(host, port)
        if ":" not in host and kind in ("srflx_ipv4", "public_ipv4", "srflx", "public"):
            for delta in range(1, PORT_PREDICT_COUNT + 1):
                if port + delta <= 65535:
                    add(host, port + delta)
    return targets


# --------------------------------------------------------------------------- UdpPunchHost（套接字 + STUN + 打洞辅助）
class UdpPunchHost:
    """PC 宿主端原生 UDP 打洞层：持久套接字 + STUN 探测 + 候选地址 + 端口预测。"""

    def __init__(self, listen_port: int = 0, *, stun_servers=None,
                 local_candidates=None, extra_public_ipv4: str = "", log=None,
                 on_candidates_changed=None):
        self.log = log or (lambda _m: None)
        self.endpoint = UdpEndpoint(listen_port, log=self.log)
        if stun_servers is None:
            stun_servers = default_stun_servers()
        self.stun_servers = [str(item).strip() for item in stun_servers if str(item).strip()]
        self._local_config = list(local_candidates) if local_candidates is not None else None
        self._extra_public_ipv4 = str(extra_public_ipv4 or "")
        self._on_candidates_changed = on_candidates_changed
        self.srflx = {}
        self._base_cache = None
        self._lock = threading.RLock()
        self._stop_event = threading.Event()
        self._stun_thread = None
        self._started = False

    @property
    def ports(self) -> dict:
        return self.endpoint.ports

    @property
    def port_v4(self):
        return self.endpoint.ports.get("ipv4")

    @property
    def port_v6(self):
        return self.endpoint.ports.get("ipv6")

    def set_local_candidates(self, local_candidates) -> None:
        with self._lock:
            self._local_config = list(local_candidates) if local_candidates is not None else None
            self._base_cache = None

    def set_extra_public_ipv4(self, ip_text: str) -> None:
        value = str(ip_text or "").strip()
        with self._lock:
            if value != self._extra_public_ipv4:
                self._extra_public_ipv4 = value
                self._base_cache = None

    def candidates(self) -> list[dict]:
        with self._lock:
            base = self._base_cache
        if base is None:
            with self._lock:
                local_cfg = None if self._local_config is None else list(self._local_config)
                extra_ip = self._extra_public_ipv4
            base = build_local_candidates(self.endpoint, local_cfg, extra_ip, None)
            with self._lock:
                if self._base_cache is None and bool(self.endpoint.ports):
                    self._base_cache = list(base)
        with self._lock:
            srflx = dict(self.srflx) if self.srflx else {}
        if not srflx:
            return list(base)
        out = list(base)
        seen = {(item["host"], item["port"]) for item in out}
        for fam, item in srflx.items():
            if not isinstance(item, dict) or not item.get("ip") or not item.get("port"):
                continue
            key = (str(item["ip"]), int(item["port"]))
            if key in seen:
                continue
            seen.add(key)
            out.append({"host": key[0], "port": key[1],
                        "kind": "srflx_ipv6" if fam == "ipv6" else "srflx_ipv4"})
        return out[:MAX_CANDIDATES]

    def srflx_summary(self) -> dict:
        with self._lock:
            return {fam: dict(val) for fam, val in self.srflx.items()}

    def start(self) -> None:
        with self._lock:
            if self._started:
                return
            self._started = True
            self._stop_event.clear()
        self.endpoint.start()
        if self.stun_servers:
            thread = threading.Thread(target=self._stun_worker, name="udp-punch-stun",
                                      daemon=True)
            self._stun_thread = thread
            thread.start()

    def stop(self) -> None:
        self._stop_event.set()
        self.endpoint.stop()
        thread = self._stun_thread
        if thread is not None and thread.is_alive() and thread is not threading.current_thread():
            thread.join(timeout=0.2)
        self._stun_thread = None
        with self._lock:
            self._started = False
            self._base_cache = None

    def probe_stun(self, timeout: float = 0.7) -> dict:
        result = probe_stun_endpoint(self.endpoint, self.stun_servers,
                                     timeout=timeout, stop_event=self._stop_event)
        if result:
            with self._lock:
                self.srflx.update(result)
        return result

    def _stun_worker(self) -> None:
        try:
            result = self.probe_stun(timeout=0.7)
        except Exception as exc:                                # noqa: BLE001
            self.log("STUN 探测异常：%s" % exc)
            return
        if self._stop_event.is_set():
            return
        if result:
            self.log("STUN 探测完成：%s" % json.dumps(result, ensure_ascii=False))
            callback = self._on_candidates_changed
            if callback is not None:
                try:
                    callback(self.candidates())
                except Exception:                               # noqa: BLE001
                    pass


# --------------------------------------------------------------------------- 流状态 / 可靠会话
class _SentPacket:
    __slots__ = ("frame", "stream_id", "sent_at", "retransmits", "retx_due")

    def __init__(self, frame, stream_id, sent_at):
        self.frame = frame
        self.stream_id = int(stream_id or 0)
        self.sent_at = float(sent_at)
        self.retransmits = 0
        self.retx_due = 0.0


class _StreamState:
    """单条 HTTP 流（双向同 stream_id；每端只接收一个方向的数据）。"""

    def __init__(self, stream_id: int, body_limit: int):
        self.stream_id = int(stream_id)
        self.body_limit = int(body_limit)
        self.head = None
        self.segments = {}
        self.next_offset = 0
        self.fin_received = False
        self.fin_total = None
        self.fin_complete = False
        self.body = bytearray()
        self.overflow = False
        self.error = None
        self.cancelled = False
        self.reset_code = 0
        self.fin_event = threading.Event()
        self.done_event = threading.Event()
        self.cancel_event = threading.Event()
        self.conn = None
        self.created_at = time.time()
        self.last_activity = time.time()

    def feed(self, offset: int, chunk: bytes) -> bytes:
        """按 offset 重组；返回本次连续可交付的新字节。"""
        chunk = bytes(chunk)
        if not chunk:
            return b""
        end = offset + len(chunk)
        if end <= self.next_offset:
            return b""
        if offset < self.next_offset:
            chunk = chunk[self.next_offset - offset:]
            offset = self.next_offset
        if offset in self.segments:
            return b""
        self.segments[offset] = chunk
        out = bytearray()
        while self.next_offset in self.segments:
            part = self.segments.pop(self.next_offset)
            out += part
            self.next_offset += len(part)
        self.last_activity = time.time()
        return bytes(out)

    def check_complete(self) -> bool:
        if not self.fin_received or self.fin_complete:
            return False
        if self.fin_total is None:
            return False
        if self.next_offset >= self.fin_total:
            self.fin_complete = True
            return True
        return False


class TunnelSession:
    """一条加密 UDP 隧道的可靠多路复用端点（PC 宿主与客户端共用，role 决定方向密钥）。"""

    def __init__(self, role: str, keys: dict, endpoint: UdpEndpoint, *,
                 clock=None, log=None, send_window: int = DEFAULT_SEND_WINDOW,
                 keepalive_interval: float = DEFAULT_KEEPALIVE_INTERVAL,
                 replay_window: int = REPLAY_WINDOW, sockname: str = ""):
        if role not in ("host", "client"):
            raise ValueError("role 只能是 host / client")
        self.role = role
        self.keys = keys
        self.endpoint = endpoint
        self.clock = clock or time.time
        self.log = log or (lambda _m: None)
        self.keepalive_interval = max(0.05, float(keepalive_interval))
        self._lock = threading.RLock()
        self._cond = threading.Condition(self._lock)
        self._closed = False
        self._stopped = threading.Event()
        if role == "host":
            t_send, t_recv = ("k_s2c", "prefix_s2c"), ("k_c2s", "prefix_c2s")
            p_send, p_recv = ("k_punch_s2c", "prefix_punch_s2c"), ("k_punch_c2s", "prefix_punch_c2s")
            self.body_limit = MAX_REQUEST_BODY_BYTES
        else:
            t_send, t_recv = ("k_c2s", "prefix_c2s"), ("k_s2c", "prefix_s2c")
            p_send, p_recv = ("k_punch_c2s", "prefix_punch_c2s"), ("k_punch_s2c", "prefix_punch_s2c")
            self.body_limit = MAX_RESPONSE_BODY_BYTES
        self.send_cipher = PacketCipher(keys[t_send[0]], keys[t_send[1]],
                                        replay_window=replay_window)
        self.recv_cipher = PacketCipher(keys[t_recv[0]], keys[t_recv[1]],
                                        replay_window=replay_window)
        self.punch_send = PacketCipher(keys[p_send[0]], keys[p_send[1]],
                                       replay_window=replay_window)
        self.punch_recv = PacketCipher(keys[p_recv[0]], keys[p_recv[1]],
                                       replay_window=replay_window)
        self.client_id = sockname or ""
        self.peer_addr = None
        self.peer_candidates = []
        self.path_locked = threading.Event()
        self.locked_addr = None
        self.authed = False
        self.authed_at = 0.0
        self.auth_ok_event = threading.Event()
        self.auth_event = threading.Event()
        self.auth_fail = None
        self.keepalive_enabled = False
        self.last_rx = 0.0
        self.last_keepalive = 0.0
        self.created_at = self.clock()
        self._window_cur = max(MIN_SEND_WINDOW, min(MAX_SEND_WINDOW, int(send_window or DEFAULT_SEND_WINDOW)))
        self._max_window = self._window_cur
        self._srtt = 0.05
        self._rto = max(RTO_MIN, min(RTO_MAX, self._srtt * 2 + 0.08))
        self._unacked = {}
        self._ctrl_queue = collections.deque()
        self._stream_queues = {}
        self._rr_streams = collections.deque()
        self._queued_ids = set()
        self._streams = {}
        self._active_stream_ids = set()
        self._finished_inbound = collections.deque()
        self._finished_inbound_set = set()
        self._closed_ids = collections.deque()
        self._closed_id_set = set()
        self._cancelled_streams = set()
        self._expected_rx_seq = 1
        self._rx_since_sack = 0
        self._last_sack_at = 0.0
        self._sent_punch_tokens = collections.deque(maxlen=128)
        self._sent_punch_token_set = set()
        self._adapt_window_start = self.clock()
        self._adapt_acked = 0
        self._adapt_holes = 0
        self._stats = {
            "packets_sent": 0, "packets_received": 0, "bytes_sent": 0, "bytes_received": 0,
            "reliable_sent": 0, "retransmits": 0, "replay_dropped": 0,
            "crypto_errors": 0, "sacks_sent": 0, "sacks_received": 0,
            "punch_sent": 0, "punch_acked": 0, "keepalives_sent": 0,
            "streams_opened": 0, "streams_finished": 0, "streams_cancelled": 0,
            "window_reductions": 0, "rto_retransmits": 0,
        }
        self.on_stream_open = None
        self.on_stream_data = None
        self.on_stream_fin = None
        self.on_stream_reset = None
        self._sender_thread = None
        self._keepalive_thread = None
        self.answer_payload = None
        self.offer_pub = None
        self.client_nonce = None
        self.host_nonce = None
        self.host_pub = None

    def incoming_ciphers(self):
        return [
            (self.recv_cipher.prefix, "traffic", self.recv_cipher),
            (self.punch_recv.prefix, "punch", self.punch_recv),
        ]

    # ------------------------------------------------------------ 生命周期
    def start(self) -> None:
        with self._lock:
            if self._closed:
                raise TunnelError("会话已关闭")
            if self._sender_thread is not None and self._sender_thread.is_alive():
                return
            self._stopped.clear()
            sender = threading.Thread(
                target=self._sender_loop, name="udp-session-tx-%s" % self.role, daemon=True)
            self._sender_thread = sender
            sender.start()
        keepalive = threading.Thread(
            target=self._keepalive_loop, name="udp-session-keepalive-%s" % self.role, daemon=True)
        with self._lock:
            self._keepalive_thread = keepalive
        keepalive.start()

    def stop(self) -> None:
        with self._cond:
            if self._closed:
                return
            self._closed = True
            self._stopped.set()
            streams = list(self._streams.values())
            self._streams.clear()
            self._cond.notify_all()
        for stream in streams:
            stream.cancel_event.set()
            stream.done_event.set()
        for thread in (self._sender_thread, self._keepalive_thread):
            if thread is not None and thread.is_alive() and thread is not threading.current_thread():
                thread.join(timeout=1.0)
        self._sender_thread = None
        self._keepalive_thread = None
        for cipher in (self.send_cipher, self.recv_cipher, self.punch_send, self.punch_recv):
            try:
                cipher.close()
            except Exception:                                   # noqa: BLE001
                pass
        self.auth_ok_event.set()
        self.auth_event.set()
        self.path_locked.set()

    @property
    def closed(self) -> bool:
        return self._closed

    # ------------------------------------------------------------ 基础发送
    def _record_sent(self, size: int) -> None:
        with self._lock:
            self._stats["packets_sent"] += 1
            self._stats["bytes_sent"] += int(size)

    def send_to_addr(self, addr, datagram: bytes) -> bool:
        if addr is None:
            return False
        ok = self.endpoint.send_to(addr[0], addr[1], datagram)
        if ok:
            self._record_sent(len(datagram))
        return ok

    def _send_direct_frame(self, cipher: PacketCipher, frame: bytes, addr=None) -> bool:
        target = addr or self.peer_addr
        if target is None:
            return False
        try:
            datagram, _seq = cipher.seal(frame)
        except (CryptoError, ProtocolError):
            return False
        return self.send_to_addr(target, datagram)

    def send_punch_round(self, targets) -> int:
        """向一批目标发送一次轻量加密 PUNCH（同一密文复发多目标，NAT 打洞小突发）。"""
        if not targets or self._closed:
            return 0
        token = secrets.randbits(63) | 1
        frame = encode_punch(token)
        try:
            datagram, _seq = self.punch_send.seal(frame)
        except (CryptoError, ProtocolError):
            return 0
        with self._lock:
            self._sent_punch_tokens.append(token)
            self._sent_punch_token_set.add(token)
            if len(self._sent_punch_token_set) > 128:
                self._sent_punch_token_set = set(self._sent_punch_tokens)
        sent = 0
        for host, port in targets:
            if self.endpoint.send_to(host, port, datagram):
                sent += 1
        with self._lock:
            self._stats["punch_sent"] += sent
            if sent:
                self._stats["packets_sent"] += sent
                self._stats["bytes_sent"] += sent * len(datagram)
        return token

    def send_auth_direct(self, client_id: str) -> bool:
        return self._send_direct_frame(self.send_cipher, encode_auth(client_id))

    def send_auth_ok(self, addr=None) -> bool:
        return self._send_direct_frame(self.send_cipher, encode_auth_ok(200), addr)

    def send_auth_fail(self, status: int, remaining: int, retry_after: int, addr=None) -> bool:
        return self._send_direct_frame(
            self.punch_send, encode_auth_fail(status, remaining, retry_after), addr)

    def send_sack(self, addr=None) -> bool:
        ack_seq, bits = self.recv_cipher.sack_snapshot()
        if ack_seq <= 0:
            return False
        target = addr or self.peer_addr
        if target is None:
            return False
        frame = encode_sack(ack_seq, bits)
        try:
            datagram, _seq = self.send_cipher.seal(frame)
        except (CryptoError, ProtocolError):
            return False
        ok = self.send_to_addr(target, datagram)
        with self._lock:
            if ok:
                self._stats["sacks_sent"] += 1
        return ok

    def _send_keepalive(self) -> None:
        addr = self.peer_addr
        if addr is None:
            return
        if self._send_direct_frame(self.send_cipher, encode_keepalive(), addr):
            with self._lock:
                self._stats["keepalives_sent"] += 1
                self.last_keepalive = self.clock()

    def _keepalive_loop(self) -> None:
        while not self._stopped.is_set():
            try:
                interval = self.keepalive_interval
                with self._lock:
                    enabled = self.keepalive_enabled and self.peer_addr is not None
                    last = self.last_keepalive
                now = self.clock()
                wait = 0.2
                if enabled:
                    due = last + interval
                    if now >= due:
                        self._send_keepalive()
                        wait = interval
                    else:
                        wait = min(0.2, max(0.01, due - now))
                if self._stopped.wait(wait):
                    break
            except Exception as exc:                            # noqa: BLE001
                self.log("UDP 隧道保活异常：%s" % exc)
                if self._stopped.wait(0.2):
                    break

    # ------------------------------------------------------------ PUNCH 处理
    def note_peer_address(self, addr, *, lock_path: bool = False) -> None:
        if addr is None:
            return
        with self._lock:
            self.peer_addr = (str(addr[0]), int(addr[1]))
            if lock_path and not self.path_locked.is_set():
                self.locked_addr = self.peer_addr
                self.path_locked.set()
            self.last_rx = self.clock()

    def handle_punch_frame(self, plaintext: bytes, src_addr, *, on_auth_fail=None) -> None:
        try:
            frame = parse_frame(plaintext)
        except ProtocolError:
            return
        ftype = frame["type"]
        if ftype == FRAME_PUNCH:
            # 收到 PUNCH 只回 PUNCH_ACK（不改变锁定路径）：路径锁定由 PUNCH_ACK / 首个合法流量包决定
            self._send_direct_frame(self.punch_send, encode_punch_ack(frame["token"]), src_addr)
        elif ftype == FRAME_PUNCH_ACK:
            token = int(frame["token"])
            with self._lock:
                known = token in self._sent_punch_token_set
                if known:
                    self._stats["punch_acked"] += 1
            if known:
                self.note_peer_address(src_addr, lock_path=True)
                with self._lock:
                    if self.authed:
                        self.keepalive_enabled = True
        elif ftype == FRAME_AUTH_FAIL:
            info = {"status": int(frame["status"]),
                    "remaining": int(frame["remaining"]),
                    "retry_after": int(frame["retry_after"])}
            with self._lock:
                self.auth_fail = info
            self.auth_event.set()
            if on_auth_fail is not None:
                try:
                    on_auth_fail(info)
                except Exception:                               # noqa: BLE001
                    pass

    # ------------------------------------------------------------ 收包记账 / SACK
    def accept_traffic_packet(self, plaintext: bytes, seq: int, src_addr) -> None:
        """处理已通过 GCM 校验的流量包：记账、按需回 SACK、分发帧。"""
        now = self.clock()
        try:
            frame = parse_frame(plaintext)
        except ProtocolError:
            return
        with self._lock:
            self.peer_addr = (str(src_addr[0]), int(src_addr[1]))
            if not self.path_locked.is_set():
                self.locked_addr = self.peer_addr
                self.path_locked.set()
            self.last_rx = now
            self._stats["packets_received"] += 1
            self._stats["bytes_received"] += len(plaintext) + NONCE_BYTES + TAG_BYTES
            gap = seq > self._expected_rx_seq
            if seq >= self._expected_rx_seq:
                self._expected_rx_seq = seq + 1
            self._rx_since_sack += 1
            send_now = (gap or self._rx_since_sack >= SACK_EVERY_PACKETS
                        or (now - self._last_sack_at) >= SACK_INTERVAL)
            if send_now:
                self._rx_since_sack = 0
                self._last_sack_at = now
        if send_now:
            self.send_sack(src_addr)
        self.handle_frame(frame, src_addr)

    def _maybe_periodic_sack(self) -> None:
        now = self.clock()
        send_now = False
        with self._lock:
            if self._rx_since_sack > 0 and (now - self._last_sack_at) >= SACK_INTERVAL:
                self._rx_since_sack = 0
                self._last_sack_at = now
                send_now = True
        if send_now:
            self.send_sack()

    def handle_frame(self, frame: dict, src_addr=None) -> None:
        ftype = frame["type"]
        if ftype == FRAME_SACK:
            self.handle_sack(int(frame["ack_seq"]), int(frame["bits"]))
            return
        if ftype == FRAME_KEEPALIVE:
            return
        if ftype == FRAME_AUTH:
            self.auth_ok_event.set()
            return
        if ftype == FRAME_AUTH_OK:
            with self._lock:
                self.authed = True
                self.authed_at = self.clock()
                self.keepalive_enabled = True
            self.auth_ok_event.set()
            self.auth_event.set()
            return
        if ftype == FRAME_STREAM_OPEN:
            self._on_stream_open_frame(frame)
            return
        if ftype == FRAME_STREAM_DATA:
            self._on_stream_data_frame(frame)
            return
        if ftype == FRAME_STREAM_FIN:
            self._on_stream_fin_frame(frame)
            return
        if ftype == FRAME_STREAM_RST:
            self._on_stream_rst_frame(frame)
            return

    # ------------------------------------------------------------ 收流（入站方向）
    def _finished_inbound_mark_locked(self, sid: int) -> None:
        if sid not in self._finished_inbound_set:
            self._finished_inbound_set.add(sid)
            self._finished_inbound.append(sid)
            while len(self._finished_inbound) > 512:
                old = self._finished_inbound.popleft()
                self._finished_inbound_set.discard(old)

    def _closed_mark_locked(self, sid: int) -> None:
        if sid not in self._closed_id_set:
            self._closed_id_set.add(sid)
            self._closed_ids.append(sid)
            while len(self._closed_ids) > 512:
                old = self._closed_ids.popleft()
                self._closed_id_set.discard(old)

    def _inbound_ignored(self, sid: int) -> bool:
        return sid in self._finished_inbound_set or sid in self._closed_id_set

    def _get_or_create_stream_locked(self, sid: int):
        if sid in self._finished_inbound_set or sid in self._closed_id_set \
                or sid in self._cancelled_streams:
            return None
        stream = self._streams.get(sid)
        if stream is None:
            if len(self._streams) + len(self._active_stream_ids) >= MAX_STREAMS_PER_SESSION * 2:
                return None
            stream = _StreamState(sid, self.body_limit)
            self._streams[sid] = stream
            self._active_stream_ids.add(sid)
            self._stats["streams_opened"] += 1
        return stream

    def _maybe_finish_inbound_locked(self, stream: _StreamState) -> bool:
        """锁内调用：FIN 数据收齐则设 fin_event；head 已到则出表并返回 True（需触发 on_stream_fin）。"""
        if stream.fin_complete:
            stream.fin_event.set()
        if not stream.fin_complete or stream.head is None:
            return False
        sid = stream.stream_id
        self._finished_inbound_mark_locked(sid)
        self._streams.pop(sid, None)
        if self.role == "client":
            self._active_stream_ids.discard(sid)
            self._stats["streams_finished"] += 1
        return True

    def _on_stream_open_frame(self, frame: dict) -> None:
        sid = int(frame["stream_id"])
        if sid == 0:
            return
        open_cb = None
        fin_cb = None
        stream = None
        with self._lock:
            if self._closed:
                return
            stream = self._get_or_create_stream_locked(sid)
            if stream is None or stream.head is not None:
                return
            stream.head = frame
            stream.last_activity = self.clock()
            open_cb = self.on_stream_open
            if stream.fin_received and not stream.overflow:
                if stream.fin_complete or stream.check_complete():
                    if self._maybe_finish_inbound_locked(stream):
                        fin_cb = self.on_stream_fin
            if stream.fin_complete:
                stream.fin_event.set()
        if open_cb is not None and stream is not None:
            try:
                open_cb(self, stream)
            except Exception as exc:                            # noqa: BLE001
                self.log("流打开回调异常：%s" % exc)
        if fin_cb is not None and stream is not None:
            try:
                fin_cb(self, stream)
            except Exception as exc:                            # noqa: BLE001
                self.log("流结束回调异常：%s" % exc)

    def _on_stream_data_frame(self, frame: dict) -> None:
        sid = int(frame["stream_id"])
        stream = None
        new_bytes = b""
        overflow = False
        fin_cb = None
        with self._lock:
            if self._closed:
                return
            stream = self._get_or_create_stream_locked(sid)
            if stream is None:
                return
            new_bytes = stream.feed(int(frame["offset"]), frame["chunk"])
            if len(stream.body) + len(new_bytes) > stream.body_limit:
                stream.overflow = True
                overflow = True
                if self.role == "host":
                    stream.fin_event.set()
                else:
                    stream.error = TunnelError("响应体超过上限 %d 字节" % stream.body_limit)
                    stream.cancelled = True
                    stream.done_event.set()
                    self._finished_inbound_mark_locked(sid)
                    self._streams.pop(sid, None)
                    self._active_stream_ids.discard(sid)
                    self._stats["streams_cancelled"] += 1
            else:
                if new_bytes:
                    stream.body += new_bytes
                if stream.fin_received and not stream.fin_complete and not stream.overflow:
                    if stream.check_complete():
                        if self._maybe_finish_inbound_locked(stream):
                            fin_cb = self.on_stream_fin
                elif stream.fin_complete and stream.head is not None:
                    if self._maybe_finish_inbound_locked(stream):
                        fin_cb = self.on_stream_fin
        if overflow:
            if self.role == "client":
                self.cancel_stream(sid, RST_TOO_LARGE)
            return
        if new_bytes and self.on_stream_data is not None and stream is not None:
            try:
                self.on_stream_data(self, stream, new_bytes)
            except Exception as exc:                            # noqa: BLE001
                self.log("流数据回调异常：%s" % exc)
        if fin_cb is not None and stream is not None:
            try:
                fin_cb(self, stream)
            except Exception as exc:                            # noqa: BLE001
                self.log("流结束回调异常：%s" % exc)

    def _on_stream_fin_frame(self, frame: dict) -> None:
        sid = int(frame["stream_id"])
        stream = None
        fin_cb = None
        with self._lock:
            if self._closed:
                return
            stream = self._get_or_create_stream_locked(sid)
            if stream is None:
                return
            if not stream.fin_received:
                stream.fin_received = True
                stream.fin_total = int(frame["total_len"])
            if stream.overflow:
                stream.fin_event.set()
            else:
                if stream.fin_complete or stream.check_complete():
                    if self._maybe_finish_inbound_locked(stream):
                        fin_cb = self.on_stream_fin
                if stream.fin_complete:
                    stream.fin_event.set()
        if fin_cb is not None and stream is not None:
            try:
                fin_cb(self, stream)
            except Exception as exc:                            # noqa: BLE001
                self.log("流结束回调异常：%s" % exc)

    def _on_stream_rst_frame(self, frame: dict) -> None:
        sid = int(frame["stream_id"])
        code = int(frame["code"])
        stream = None
        callback = None
        with self._lock:
            if sid in self._closed_id_set:
                return
            self._finished_inbound_mark_locked(sid)
            self._cancelled_streams.add(sid)
            stream = self._streams.pop(sid, None)
            if stream is None:
                stream = _StreamState(sid, self.body_limit)
            stream.cancelled = True
            stream.reset_code = code
            stream.error = StreamCancelled("流已被对端重置（code=%d）" % code)
            stream.cancel_event.set()
            stream.fin_event.set()
            stream.done_event.set()
            self._active_stream_ids.discard(sid)
            self._queued_ids.discard(sid)
            self._stream_queues.pop(sid, None)
            self._stats["streams_cancelled"] += 1
            self._cond.notify_all()
            callback = self.on_stream_reset
        if callback is not None:
            try:
                callback(self, stream)
            except Exception as exc:                            # noqa: BLE001
                self.log("流重置回调异常：%s" % exc)

    # ------------------------------------------------------------ 对外流操作
    def open_stream_state(self, stream_id: int) -> _StreamState:
        sid = int(stream_id)
        with self._lock:
            if self._closed:
                raise TunnelError("会话已关闭")
            if sid in self._closed_id_set or sid in self._finished_inbound_set:
                raise ProtocolError("stream_id 已被使用：%d" % sid)
            existing = self._streams.get(sid)
            if existing is not None:
                return existing
            stream = _StreamState(sid, self.body_limit)
            self._streams[sid] = stream
            self._active_stream_ids.add(sid)
            self._stats["streams_opened"] += 1
            return stream

    def finish_stream(self, stream_id: int) -> None:
        sid = int(stream_id)
        with self._lock:
            self._active_stream_ids.discard(sid)
            self._finished_inbound_mark_locked(sid)
            self._closed_mark_locked(sid)
            self._cond.notify_all()

    def active_streams(self) -> int:
        with self._lock:
            return len(self._active_stream_ids)

    def enqueue_stream_frame(self, stream_id: int, frame: bytes) -> None:
        sid = int(stream_id)
        frame = bytes(frame)
        if len(frame) > MAX_PAYLOAD:
            raise ProtocolError("帧超过 MAX_PAYLOAD")
        with self._cond:
            while not self._closed and sid not in self._cancelled_streams:
                q = self._stream_queues.get(sid)
                if q is None or len(q) < STREAM_QUEUE_LIMIT:
                    break
                self._cond.wait(0.2)
            if self._closed:
                raise TunnelError("会话已关闭")
            if sid in self._cancelled_streams:
                raise StreamCancelled("流已取消：%d" % sid)
            q = self._stream_queues.get(sid)
            if q is None:
                q = collections.deque()
                self._stream_queues[sid] = q
            q.append(frame)
            if sid not in self._queued_ids:
                self._queued_ids.add(sid)
                self._rr_streams.append(sid)
            self._cond.notify_all()

    def enqueue_control(self, frame: bytes, stream_id: int = 0) -> None:
        frame = bytes(frame)
        if len(frame) > MAX_PAYLOAD:
            raise ProtocolError("控制帧超过 MAX_PAYLOAD")
        with self._cond:
            if self._closed:
                raise TunnelError("会话已关闭")
            self._ctrl_queue.append((int(stream_id or 0), frame))
            self._cond.notify_all()

    def cancel_stream(self, stream_id: int, code: int = RST_CANCEL) -> bool:
        sid = int(stream_id)
        stream = None
        with self._cond:
            if sid in self._closed_id_set:
                return False
            self._cancelled_streams.add(sid)
            self._finished_inbound_mark_locked(sid)
            stream = self._streams.pop(sid, None)
            if stream is not None:
                stream.cancelled = True
                stream.reset_code = code
                if stream.error is None:
                    stream.error = StreamCancelled("请求已取消")
                stream.cancel_event.set()
                stream.fin_event.set()
                stream.done_event.set()
            self._active_stream_ids.discard(sid)
            self._queued_ids.discard(sid)
            self._stream_queues.pop(sid, None)
            self._stats["streams_cancelled"] += 1
            if not self._closed:
                self._ctrl_queue.append((sid, encode_stream_rst(sid, code)))
            self._cond.notify_all()
            callback = self.on_stream_reset
        if callback is not None:
            target = stream if stream is not None else _StreamState(sid, self.body_limit)
            target.cancelled = True
            try:
                callback(self, target)
            except Exception:                                   # noqa: BLE001
                pass
        return True

    # ------------------------------------------------------------ SACK / 发送窗口
    def handle_sack(self, ack_seq: int, mask_bits: int) -> None:
        now = self.clock()
        acked = 0
        holes = 0
        rtt_sample = None
        with self._cond:
            self._stats["sacks_received"] += 1
            for seq in list(self._unacked.keys()):
                entry = self._unacked.get(seq)
                if entry is None:
                    continue
                if seq > ack_seq:
                    continue
                diff = ack_seq - seq
                received = diff < SACK_WINDOW and ((mask_bits >> diff) & 1)
                if received:
                    if entry.retransmits == 0:
                        sample = now - entry.sent_at
                        if 0.0 <= sample < 5.0:
                            rtt_sample = sample if rtt_sample is None else min(rtt_sample, sample)
                    del self._unacked[seq]
                    acked += 1
                else:
                    holes += 1
                    if entry.retx_due <= 0.0:
                        grace = max(0.008, min(REORDER_GRACE, self._srtt * 0.5))
                        entry.retx_due = now + grace
                    else:
                        entry.retx_due = min(entry.retx_due, now + 0.02)
            if rtt_sample is not None:
                self._srtt = self._srtt * 0.8 + rtt_sample * 0.2 if self._srtt else rtt_sample
                self._rto = max(RTO_MIN, min(RTO_MAX, self._srtt * 2 + 0.08))
            self._adapt_acked += acked
            self._adapt_holes += holes
            if now - self._adapt_window_start >= 1.0:
                if self._adapt_holes > max(4, self._adapt_acked // 8):
                    new_win = max(MIN_SEND_WINDOW, int(self._window_cur * 0.85))
                    if new_win < self._window_cur:
                        self._stats["window_reductions"] += 1
                    self._window_cur = new_win
                elif self._adapt_acked > 0 and self._srtt < 0.25:
                    self._window_cur = min(MAX_SEND_WINDOW, self._window_cur + 16)
                    self._max_window = max(self._max_window, self._window_cur)
                self._adapt_window_start = now
                self._adapt_acked = 0
                self._adapt_holes = 0
            self._cond.notify_all()

    def _has_queued_locked(self) -> bool:
        return bool(self._ctrl_queue) or bool(self._rr_streams)

    def _pop_frame_locked(self):
        if self._ctrl_queue:
            return self._ctrl_queue.popleft()
        while self._rr_streams:
            sid = self._rr_streams[0]
            q = self._stream_queues.get(sid)
            if not q:
                self._rr_streams.popleft()
                self._queued_ids.discard(sid)
                self._stream_queues.pop(sid, None)
                continue
            if sid in self._cancelled_streams:
                self._rr_streams.popleft()
                self._queued_ids.discard(sid)
                self._stream_queues.pop(sid, None)
                continue
            frame = q.popleft()
            if q:
                self._rr_streams.rotate(-1)
            else:
                self._rr_streams.popleft()
                self._queued_ids.discard(sid)
                self._stream_queues.pop(sid, None)
            return (sid, frame)
        return None

    def _send_reliable_locked(self, frame: bytes, stream_id: int, now: float, sends: list):
        try:
            datagram, seq = self.send_cipher.seal(frame)
        except (CryptoError, ProtocolError) as exc:
            self.log("UDP 隧道加密发送失败：%s" % exc)
            return
        self._unacked[seq] = _SentPacket(frame, stream_id, now)
        self._stats["reliable_sent"] += 1
        sends.append((datagram, self.peer_addr))

    def _retransmit_locked(self, seq: int, entry: _SentPacket, now: float, sends: list):
        self._unacked.pop(seq, None)
        if entry.stream_id and entry.stream_id in self._cancelled_streams:
            return
        if entry.retransmits >= 24:
            if entry.stream_id:
                self.cancel_stream(entry.stream_id, RST_TIMEOUT)
            return
        try:
            datagram, new_seq = self.send_cipher.seal(entry.frame)
        except (CryptoError, ProtocolError):
            return
        new_entry = _SentPacket(entry.frame, entry.stream_id, now)
        new_entry.retransmits = entry.retransmits + 1
        self._unacked[new_seq] = new_entry
        self._stats["retransmits"] += 1
        sends.append((datagram, self.peer_addr))

    def _next_timeout_locked(self, now: float) -> float:
        if self.peer_addr is not None and len(self._unacked) < self._window_cur \
                and self._has_queued_locked():
            return 0.0
        timeout = 0.05
        for entry in self._unacked.values():
            due = entry.retx_due if entry.retx_due > 0.0 else entry.sent_at + self._rto
            timeout = min(timeout, max(0.0, due - now))
        return max(0.0, timeout)

    def _sender_loop(self) -> None:
        while not self._stopped.is_set():
            sends = []
            try:
                with self._cond:
                    if self._closed:
                        break
                    now = self.clock()
                    timeout = self._next_timeout_locked(now)
                    if timeout > 0:
                        self._cond.wait(min(timeout, 0.02))
                        if self._stopped.is_set() or self._closed:
                            break
                        now = self.clock()
                    retx_budget = 64
                    for seq, entry in list(self._unacked.items()):
                        if retx_budget <= 0:
                            break
                        due = entry.retx_due if entry.retx_due > 0.0 else entry.sent_at + self._rto
                        if now >= due:
                            if entry.retx_due <= 0.0:
                                self._stats["rto_retransmits"] += 1
                            self._retransmit_locked(seq, entry, now, sends)
                            retx_budget -= 1
                    while self.peer_addr is not None and len(self._unacked) < self._window_cur:
                        item = self._pop_frame_locked()
                        if item is None:
                            break
                        stream_id, frame = item
                        if stream_id and stream_id in self._cancelled_streams:
                            continue
                        self._send_reliable_locked(frame, stream_id, now, sends)
                    self._cond.notify_all()
                for datagram, addr in sends:
                    self.send_to_addr(addr, datagram)
                self._maybe_periodic_sack()
            except Exception as exc:                            # noqa: BLE001
                self.log("UDP 隧道发送循环异常：%s" % exc)
                if self._stopped.wait(0.05):
                    break

    # ------------------------------------------------------------ 统计
    def stats_snapshot(self) -> dict:
        with self._lock:
            snap = dict(self._stats)
            snap["window"] = self._window_cur
            snap["max_window"] = self._max_window
            snap["srtt_ms"] = round(self._srtt * 1000.0, 2)
            snap["rto_ms"] = round(self._rto * 1000.0, 2)
            snap["unacked"] = len(self._unacked)
            snap["active_streams"] = len(self._active_stream_ids)
            snap["authed"] = bool(self.authed)
            snap["path_locked"] = bool(self.path_locked.is_set())
            return snap


# --------------------------------------------------------------------------- 小工具：HTTP / 桥接信令
def _http_json(method: str, url: str, payload=None, headers=None, timeout: float = 3.0):
    req_headers = {"Cache-Control": "no-store"}
    req_headers.update(headers or {})
    data = None
    if payload is not None:
        data = json.dumps(payload, ensure_ascii=False).encode("utf-8")
        req_headers.setdefault("Content-Type", "application/json")
    req = urllib.request.Request(url, data=data, headers=req_headers, method=method)
    try:
        with urllib.request.build_opener(urllib.request.ProxyHandler({})).open(req, timeout=timeout) as resp:
            raw = resp.read() or b"{}"
            try:
                body = json.loads(raw.decode("utf-8", "replace"))
            except ValueError:
                body = {"ok": False, "error": "桥接服务返回的不是 JSON"}
            return int(resp.status), body if isinstance(body, dict) else {}
    except urllib.error.HTTPError as exc:
        raw = b""
        try:
            raw = exc.read() or b""
        except Exception:                                       # noqa: BLE001
            pass
        try:
            body = json.loads(raw.decode("utf-8", "replace"))
        except Exception:                                       # noqa: BLE001
            body = {"ok": False, "error": "HTTP %s" % exc.code}
        return int(exc.code), body if isinstance(body, dict) else {}
    except Exception as exc:                                    # noqa: BLE001
        return 0, {"ok": False, "error": "%s: %s" % (type(exc).__name__, exc)}


def _b64e(data: bytes) -> str:
    return base64.b64encode(bytes(data)).decode("ascii")


def _b64d(text: str) -> bytes:
    if not isinstance(text, str) or not text.strip():
        raise ValueError("缺少 base64 字段")
    try:
        return base64.b64decode(text.strip(), validate=True)
    except Exception as exc:                                    # noqa: BLE001
        raise ValueError("base64 字段非法：%s" % exc)


def _signal_payload_has_media_marker(payload) -> bool:
    """与 bridge_server._check_signal_payload 相同的媒体前缀检测（偶发 base64 撞串时重试）。"""
    try:
        low = json.dumps(payload, ensure_ascii=False, separators=(",", ":")).lower()
    except (TypeError, ValueError):
        return True
    return any(marker in low for marker in (
        "data:image/", "data:video/", "data:audio/", "data:application/octet-stream",
        "multipart/form-data", "/9j/", "ivborw0kggo", "r0lgod", "uklgr", "aaaaigz0exb"))


# --------------------------------------------------------------------------- 客户端请求句柄
class TunnelResponse:
    __slots__ = ("stream_id", "status", "headers", "body", "elapsed")

    def __init__(self, stream_id: int, status: int, headers: dict, body: bytes,
                 elapsed: float = 0.0):
        self.stream_id = int(stream_id)
        self.status = int(status)
        self.headers = dict(headers or {})
        self.body = bytes(body)
        self.elapsed = float(elapsed)

    @property
    def ok(self) -> bool:
        return 200 <= self.status < 300

    def json(self):
        return json.loads(self.body.decode("utf-8"))


class TunnelRequest:
    """一条异步流请求；result() 等待响应，cancel() 发 STREAM_RST 取消。"""

    def __init__(self, client: "UdpTunnelClient", stream_id: int, stream: _StreamState):
        self.client = client
        self.stream_id = int(stream_id)
        self.stream = stream
        self._response = None
        self._error = None

    @property
    def received_bytes(self) -> int:
        return len(self.stream.body)

    def done(self) -> bool:
        return self.stream.done_event.is_set()

    def cancel(self) -> bool:
        return self.client._cancel_request(self)

    def result(self, timeout: float | None = None) -> TunnelResponse:
        if not self.stream.done_event.wait(timeout):
            raise RequestTimeout("请求超时（%.1fs）" % float(timeout or 0))
        if self._response is not None:
            return self._response
        if self._error is not None:
            raise self._error
        stream = self.stream
        if stream.error is not None:
            raise stream.error
        if stream.cancelled:
            raise StreamCancelled("请求已取消")
        head = stream.head
        if not isinstance(head, dict) or head.get("flavor") != STREAM_OPEN_RESPONSE:
            raise TunnelError("未收到合法的响应头")
        resp = TunnelResponse(self.stream_id, head.get("status", 0),
                              head.get("headers") or {}, bytes(stream.body))
        self._response = resp
        with self.client._requests_lock:
            self.client._requests.pop(self.stream_id, None)
        return resp


# --------------------------------------------------------------------------- UdpTunnelClient
class UdpTunnelClient:
    """手机/测试端原生 UDP 隧道客户端：信令 → 打洞 → PIN 鉴权 → 多路 HTTP 请求。"""

    def __init__(self, bridge_url: str = "", code: str = "", pin: str = "", *,
                 client_id: str | None = None, stun_servers=None, local_candidates=None,
                 listen_port: int = 0, connect_timeout: float = 10.0,
                 keepalive_interval: float = DEFAULT_KEEPALIVE_INTERVAL,
                 send_window: int = DEFAULT_SEND_WINDOW, clock=None, log=None,
                 signal_poll_interval: float = 0.04, offer_retry_interval: float = 0.9,
                 auth_retry_interval: float = 0.45, punch_interval: float = DEFAULT_PUNCH_INTERVAL,
                 punch_timeout: float = 4.0, replay_window: int = REPLAY_WINDOW):
        self.bridge_url = str(bridge_url or "").strip().rstrip("/")
        self.code = lan_access.normalize_pair_code(code)
        self.pin = str(pin or "").strip()
        self.client_id = str(client_id or ("udp-" + secrets.token_hex(6))).strip()
        if not _CLIENT_ID_RE.fullmatch(self.client_id):
            raise ValueError("client_id 非法（1-64 位字母/数字/_.-）")
        self.clock = clock or time.time
        self.log = log or (lambda _m: None)
        self.connect_timeout = float(connect_timeout)
        self.keepalive_interval = float(keepalive_interval)
        self.send_window = int(send_window)
        self.signal_poll_interval = max(0.01, float(signal_poll_interval))
        self.offer_retry_interval = max(0.1, float(offer_retry_interval))
        self.auth_retry_interval = max(0.05, float(auth_retry_interval))
        self.punch_interval = max(0.03, float(punch_interval))
        self.punch_timeout = max(0.3, float(punch_timeout))
        self.replay_window = int(replay_window)
        if stun_servers is None:
            stun_servers = default_stun_servers()
        self.stun_servers = [str(s).strip() for s in stun_servers if str(s).strip()]
        self._local_config = list(local_candidates) if local_candidates is not None else None
        self.endpoint = UdpEndpoint(listen_port, log=self.log)
        self.endpoint.on_datagram(self._on_datagram)
        self._lock = threading.RLock()
        self._prefix_map = {}
        self._session = None
        self._keypair = None
        self._client_nonce = None
        self._offer_candidates = []
        self._host_pub = None
        self._host_nonce = None
        self._peer_candidates = []
        self._cursor = 0
        self._connected = False
        self._started = False
        self._closed = False
        self._next_stream_id = 0
        self._requests = {}
        self._requests_lock = threading.RLock()
        self.last_error = ""

    # ------------------------------------------------------------ 信令
    def _post_signal(self, payload) -> tuple[int, dict]:
        if not (self.bridge_url and self.code):
            return 0, {"ok": False, "error": "未配置桥接服务或配对码"}
        return _http_json(
            "POST", self.bridge_url + "/bridge/signal",
            {"code": self.code, "from": "client", "to": "host",
             "client_id": self.client_id, "payload": payload},
            timeout=3.0)

    def _get_signals(self) -> list:
        if not (self.bridge_url and self.code):
            return []
        url = "%s/bridge/signal?code=%s&role=client&client_id=%s&after=%d" % (
            self.bridge_url, urllib.parse.quote(self.code),
            urllib.parse.quote(self.client_id), self._cursor)
        status, data = _http_json("GET", url, timeout=2.5)
        if status != 200 or not data.get("ok"):
            if status == 404:
                self.last_error = "配对码不存在或已过期"
            return []
        messages = data.get("messages") if isinstance(data.get("messages"), list) else []
        latest = int(data.get("latest_id") or 0)
        if latest > self._cursor:
            self._cursor = latest
        if messages:
            try:
                _http_json("POST", self.bridge_url + "/bridge/signal/ack",
                           {"code": self.code, "role": "client", "client_id": self.client_id,
                            "up_to": self._cursor}, timeout=2.0)
            except Exception:                                   # noqa: BLE001
                pass
        return messages

    # ------------------------------------------------------------ 生命周期
    def connect(self, timeout: float | None = None) -> dict:
        if self._connected:
            return self.status_payload()
        timeout = self.connect_timeout if timeout is None else float(timeout)
        deadline = time.time() + timeout
        self._closed = False
        if not self._started:
            self.endpoint.start()
            self._started = True
        srflx = {}
        if self.stun_servers:
            try:
                srflx = probe_stun_endpoint(self.endpoint, self.stun_servers, timeout=0.6)
            except Exception:                                   # noqa: BLE001
                srflx = {}
        local_candidates = build_local_candidates(
            self.endpoint, None if self._local_config is None else list(self._local_config),
            "", srflx)
        answer = None
        offer_sent_at = 0.0
        while time.time() < deadline and answer is None:
            if self._keypair is None:
                self._new_handshake(local_candidates)
            now = time.time()
            if now >= offer_sent_at:
                offer_payload = self._build_offer(local_candidates)
                if _signal_payload_has_media_marker(offer_payload):
                    self._new_handshake(local_candidates)
                    offer_payload = self._build_offer(local_candidates)
                status, data = self._post_signal(offer_payload)
                offer_sent_at = now + self.offer_retry_interval
                if status == 400 and "媒体" in str(data.get("error") or ""):
                    self._new_handshake(local_candidates)
                    continue
                if status == 0 and not self.bridge_url:
                    raise TunnelError("未配置桥接服务地址")
            for msg in self._get_signals():
                payload = msg.get("payload") if isinstance(msg, dict) else None
                if not isinstance(payload, dict):
                    continue
                ptype = str(payload.get("type") or "").lower()
                if ptype == "udp_answer" and answer is None:
                    if str(msg.get("from") or "").lower() == "client":
                        continue
                    answer = payload
                elif ptype == "udp_ice":
                    self._append_peer_candidates(payload.get("candidates"))
            if answer is None:
                remain = deadline - time.time()
                if remain <= 0:
                    break
                time.sleep(min(self.signal_poll_interval, remain))
        if answer is None:
            self.last_error = "等待 udp_answer 超时"
            raise TunnelError(self.last_error)
        try:
            host_pub = _b64d(str(answer.get("pub") or ""))
            host_nonce = bytes.fromhex(str(answer.get("nonce") or "").strip())
        except ValueError as exc:
            raise TunnelError("udp_answer 字段非法：%s" % exc)
        if len(host_nonce) != 16:
            raise TunnelError("udp_answer nonce 非法")
        peer_candidates = _normalize_candidate_list(answer.get("candidates"), self.endpoint.ports)
        self._append_peer_candidates(peer_candidates)
        with self._lock:
            all_peer = list(self._peer_candidates)
        if not all_peer:
            raise TunnelError("udp_answer 没有可用候选地址")
        try:
            shared = self._keypair.shared_secret(host_pub)
        except ValueError as exc:
            raise TunnelError("udp_answer 公钥非法：%s" % exc)
        keys = derive_udp_session_keys(shared, self.pin, host_nonce, self._client_nonce)
        session = TunnelSession(
            "client", keys, self.endpoint, clock=self.clock, log=self.log,
            send_window=self.send_window, keepalive_interval=self.keepalive_interval,
            replay_window=self.replay_window)
        session.client_id = self.client_id
        session.on_stream_open = self._on_stream_open
        session.on_stream_data = self._on_stream_data
        session.on_stream_fin = self._on_stream_fin
        session.on_stream_reset = self._on_stream_reset
        with self._lock:
            if self._session is not None:
                self._unregister_prefixes_locked(self._session)
            self._session = session
            self._host_pub = host_pub
            self._host_nonce = host_nonce
            self._register_prefixes_locked(session)
        session.start()
        punch_deadline = min(deadline, time.time() + self.punch_timeout)
        next_punch = 0.0
        next_poll = 0.0
        while time.time() < punch_deadline and not session.path_locked.is_set():
            now = time.time()
            if now >= next_punch:
                with self._lock:
                    target_list = list(self._peer_candidates)
                targets = expand_punch_targets(target_list)
                if targets:
                    session.send_punch_round(targets)
                next_punch = now + self.punch_interval
            if now >= next_poll:
                for msg in self._get_signals():
                    payload = msg.get("payload") if isinstance(msg, dict) else None
                    if isinstance(payload, dict) and str(payload.get("type") or "").lower() == "udp_ice":
                        self._append_peer_candidates(payload.get("candidates"))
                next_poll = now + 0.15
            session.path_locked.wait(0.015)
        if not session.path_locked.is_set():
            self._cleanup_session(session)
            self.last_error = "UDP 打洞失败：未收到合法 PUNCH_ACK"
            raise TunnelError(self.last_error)
        next_auth = 0.0
        auth_deadline = min(deadline, time.time() + 5.0)
        while time.time() < auth_deadline:
            with session._lock:
                fail_info = dict(session.auth_fail) if session.auth_fail else None
            if fail_info is not None:
                self._cleanup_session(session)
                self.last_error = "PIN 鉴权失败"
                raise PinAuthError(fail_info.get("status", 401),
                                   fail_info.get("remaining", 0),
                                   fail_info.get("retry_after", 0))
            if session.auth_ok_event.is_set():
                break
            now = time.time()
            if now >= next_auth:
                session.send_auth_direct(self.client_id)
                next_auth = now + self.auth_retry_interval
            session.auth_event.wait(0.02)
        with session._lock:
            fail_info = dict(session.auth_fail) if session.auth_fail else None
        if fail_info is not None:
            self._cleanup_session(session)
            self.last_error = "PIN 鉴权失败"
            raise PinAuthError(fail_info.get("status", 401),
                               fail_info.get("remaining", 0), fail_info.get("retry_after", 0))
        if not session.auth_ok_event.is_set():
            self._cleanup_session(session)
            self.last_error = "PIN 鉴权超时"
            raise TunnelError(self.last_error)
        with session._lock:
            session.authed = True
            session.authed_at = self.clock()
            session.keepalive_enabled = True
        self._connected = True
        self.last_error = ""
        return self.status_payload()

    def _new_handshake(self, local_candidates) -> None:
        if self._keypair is not None:
            self._keypair.close()
        self._keypair = EcdhP256.generate()
        self._client_nonce = secrets.token_bytes(16)
        self._offer_candidates = list(local_candidates or [])

    def _build_offer(self, local_candidates) -> dict:
        if local_candidates is not None:
            self._offer_candidates = list(local_candidates)
        return {
            "type": "udp_offer",
            "proto": UDP_PROTOCOL_VERSION,
            "client_id": self.client_id,
            "pub": _b64e(self._keypair.public_key_bytes),
            "nonce": self._client_nonce.hex(),
            "candidates": list(self._offer_candidates),
        }

    def _register_prefixes_locked(self, session: TunnelSession) -> None:
        for prefix, kind, _cipher in session.incoming_ciphers():
            self._prefix_map.setdefault(prefix, []).append((session, kind))

    def _unregister_prefixes_locked(self, session: TunnelSession) -> None:
        for prefix in list(self._prefix_map.keys()):
            entries = [item for item in self._prefix_map.get(prefix, []) if item[0] is not session]
            if entries:
                self._prefix_map[prefix] = entries
            else:
                self._prefix_map.pop(prefix, None)

    def _cleanup_session(self, session: TunnelSession) -> None:
        with self._lock:
            if self._session is session:
                self._unregister_prefixes_locked(session)
                self._session = None
            self._connected = False
        try:
            session.stop()
        except Exception:                                       # noqa: BLE001
            pass
        self._fail_pending(TunnelError("连接已关闭"))

    def _append_peer_candidates(self, raw) -> None:
        extra = _normalize_candidate_list(raw, self.endpoint.ports)
        if not extra:
            return
        with self._lock:
            known = {(c["host"], c["port"]) for c in self._peer_candidates}
            for item in extra:
                key = (item["host"], item["port"])
                if key not in known:
                    self._peer_candidates.append(item)
                    known.add(key)
            self._peer_candidates = self._peer_candidates[:MAX_CANDIDATES]

    # ------------------------------------------------------------ 收包
    def _on_datagram(self, data: bytes, addr, family: str) -> None:
        if len(data) < NONCE_BYTES + TAG_BYTES:
            return
        prefix = data[:NONCE_PREFIX_BYTES]
        with self._lock:
            entries = list(self._prefix_map.get(prefix, ()))
        if not entries:
            self.endpoint.stats["unknown_prefix"] += 1
            return
        for entry_session, kind in entries:
            if kind == "traffic":
                try:
                    plaintext, seq = entry_session.recv_cipher.open(data)
                except ReplayError:
                    with entry_session._lock:
                        entry_session._stats["replay_dropped"] += 1
                    return
                except CryptoError:
                    with entry_session._lock:
                        entry_session._stats["crypto_errors"] += 1
                    return
                entry_session.accept_traffic_packet(plaintext, seq, addr)
                return
            elif kind == "punch":
                try:
                    plaintext, _seq = entry_session.punch_recv.open(data)
                except ReplayError:
                    with entry_session._lock:
                        entry_session._stats["replay_dropped"] += 1
                    return
                except CryptoError:
                    with entry_session._lock:
                        entry_session._stats["crypto_errors"] += 1
                    return
                entry_session.handle_punch_frame(plaintext, addr)
                return

    # ------------------------------------------------------------ 流回调（客户端收响应）
    def _on_stream_open(self, session: TunnelSession, stream: _StreamState) -> None:
        return

    def _on_stream_data(self, session: TunnelSession, stream: _StreamState, new_bytes: bytes) -> None:
        return

    def _on_stream_fin(self, session: TunnelSession, stream: _StreamState) -> None:
        stream.done_event.set()
        with self._requests_lock:
            self._requests.pop(stream.stream_id, None)

    def _on_stream_reset(self, session: TunnelSession, stream: _StreamState) -> None:
        if stream.error is None:
            stream.error = StreamCancelled("流已被宿主重置（code=%d）" % stream.reset_code)
        stream.done_event.set()
        with self._requests_lock:
            self._requests.pop(stream.stream_id, None)

    def pending_requests(self) -> int:
        with self._requests_lock:
            return len(self._requests)

    # ------------------------------------------------------------ 请求 API
    def _alloc_stream_id(self) -> int:
        with self._lock:
            for _ in range(0xFFFFFFFE):
                self._next_stream_id = (self._next_stream_id + 1) & 0xFFFFFFFF
                if self._next_stream_id == 0:
                    continue
                if self._next_stream_id not in self._requests:
                    return self._next_stream_id
            raise TunnelError("stream_id 耗尽")

    def request_async(self, method: str, path: str, headers=None, body=None) -> TunnelRequest:
        session = self._session
        if not self._connected or session is None:
            raise TunnelError("UDP 隧道尚未连接")
        method_text = str(method or "GET").strip().upper()
        path_text = str(path or "")
        body_bytes = b""
        if body is not None:
            if isinstance(body, str):
                body_bytes = body.encode("utf-8")
            elif isinstance(body, (bytes, bytearray, memoryview)):
                body_bytes = bytes(body)
            else:
                raise TypeError("请求体必须是 bytes 或 str")
        if body_bytes and method_text in ("GET", "HEAD"):
            raise ValueError("%s 请求不允许携带请求体" % method_text)
        if headers is None:
            header_dict = {}
        elif isinstance(headers, dict):
            header_dict = {str(k): str(v) for k, v in headers.items()}
        else:
            raise TypeError("headers 必须是 dict")
        sid = self._alloc_stream_id()
        stream = session.open_stream_state(sid)
        req = TunnelRequest(self, sid, stream)
        with self._requests_lock:
            self._requests[sid] = req
        try:
            open_frame = encode_stream_open(sid, method_text, path_text, header_dict)
            session.enqueue_stream_frame(sid, open_frame)
            offset = 0
            while offset < len(body_bytes):
                part = body_bytes[offset:offset + MAX_DATA_CHUNK]
                session.enqueue_stream_frame(sid, encode_stream_data(sid, offset, part))
                offset += len(part)
            session.enqueue_stream_frame(sid, encode_stream_fin(sid, len(body_bytes)))
        except Exception:
            self._cancel_request(req, code=RST_PROTOCOL)
            raise
        return req

    def request(self, method: str, path: str, headers=None, body=None,
                timeout: float = 30.0) -> TunnelResponse:
        req = self.request_async(method, path, headers=headers, body=body)
        try:
            return req.result(timeout)
        except RequestTimeout:
            req.cancel()
            raise

    def _cancel_request(self, req: TunnelRequest, code: int = RST_CANCEL) -> bool:
        sid = req.stream_id
        session = self._session
        already = req.stream.cancelled
        with self._requests_lock:
            self._requests.pop(sid, None)
        if not already:
            req.stream.cancelled = True
            if req.stream.error is None:
                req.stream.error = StreamCancelled("请求已取消")
            req.stream.done_event.set()
        if session is not None and not session.closed:
            session.cancel_stream(sid, code)
        return True

    def _fail_pending(self, exc: Exception) -> None:
        with self._requests_lock:
            requests = list(self._requests.values())
            self._requests.clear()
        for req in requests:
            if not req.stream.done_event.is_set():
                if req.stream.error is None:
                    req.stream.error = exc
                req.stream.done_event.set()

    def cancel_all(self) -> None:
        with self._requests_lock:
            requests = list(self._requests.values())
        for req in requests:
            req.cancel()

    def close(self) -> None:
        if self._closed:
            return
        self._closed = True
        session = self._session
        self._session = None
        self._connected = False
        if session is not None:
            with self._lock:
                self._unregister_prefixes_locked(session)
            try:
                session.stop()
            except Exception:                                   # noqa: BLE001
                pass
        self._fail_pending(TunnelError("UDP 隧道已关闭"))
        try:
            self.endpoint.stop()
        except Exception:                                       # noqa: BLE001
            pass
        if self._keypair is not None:
            try:
                self._keypair.close()
            except Exception:                                   # noqa: BLE001
                pass
            self._keypair = None
        self._started = False

    def __enter__(self):
        return self

    def __exit__(self, exc_type, exc, tb):
        self.close()
        return False

    def status_payload(self) -> dict:
        session = self._session
        with self._lock:
            candidates = [dict(c) for c in self._peer_candidates]
        payload = {
            "ok": True,
            "connected": bool(self._connected),
            "client_id": self.client_id,
            "bridge_url": self.bridge_url,
            "code": self.code,
            "protocol": UDP_PROTOCOL_NAME,
            "version": UDP_PROTOCOL_VERSION,
            "local_ports": self.endpoint.ports,
            "peer_candidates": candidates,
            "path_locked": bool(session.path_locked.is_set()) if session else False,
            "authed": bool(session.authed) if session else False,
            "last_error": self.last_error,
        }
        if session is not None:
            payload["peer"] = list(session.peer_addr) if session.peer_addr else None
            payload["window"] = session.stats_snapshot().get("window")
            payload["stats"] = session.stats_snapshot()
        return payload


# --------------------------------------------------------------------------- 宿主端 UdpTunnelHost
class UdpTunnelHost:
    """PC 端原生加密 UDP 穿透宿主：信令轮询 + 打洞 + PIN 限流 + 只读代理转发。"""

    def __init__(self, upstream_port: int, *, pin=None, lan=None, bridge_url: str = "",
                 code: str = "", host_secret: str = "", provider=None,
                 stun_servers=None, local_candidates=None, listen_port: int = 0,
                 clock=None, log=None, keepalive_interval: float = DEFAULT_KEEPALIVE_INTERVAL,
                 send_window: int = DEFAULT_SEND_WINDOW, signal_poll_interval: float = 0.08,
                 proxy_timeout: float = 30.0, policy=None, max_sessions: int = 8,
                 extra_public_ipv4: str = "", punch_interval: float = DEFAULT_PUNCH_INTERVAL,
                 punch_timeout: float = DEFAULT_PUNCH_TIMEOUT,
                 replay_window: int = REPLAY_WINDOW):
        self.upstream_port = int(upstream_port)
        if self.upstream_port <= 0:
            raise ValueError("upstream_port 必须是有效端口")
        if lan is None:
            pin_value = str(pin) if pin is not None else lan_access.generate_pin()
            lan = lan_access.LanAccess(enabled=False, pin=pin_value,
                                       loopback_trusted=False, clock=clock)
        self.lan = lan
        self.pin = lan.pin
        self.clock = clock or time.time
        self.log = log or (lambda _m: None)
        self._bridge_url = str(bridge_url or "").strip().rstrip("/")
        self._code = lan_access.normalize_pair_code(code)
        self._host_secret = str(host_secret or "").strip().lower()
        self._provider = provider
        self._extra_public_ipv4 = str(extra_public_ipv4 or "")
        self.keepalive_interval = float(keepalive_interval)
        self.send_window = int(send_window)
        self.signal_poll_interval = max(0.02, float(signal_poll_interval))
        self.proxy_timeout = float(proxy_timeout)
        self.policy = policy or p2p_host.ReadOnlyPolicy()
        self.max_sessions = max(1, int(max_sessions))
        self.punch_interval = max(0.03, float(punch_interval))
        self.punch_timeout = max(0.3, float(punch_timeout))
        self.replay_window = int(replay_window)
        self._lock = threading.RLock()
        self._stop_event = threading.Event()
        self.enabled = False
        self._started = False
        self._sessions = {}
        self._prefix_map = {}
        self._poll_thread = None
        self._sweep_thread = None
        self._cursor = 0
        self.last_error = ""
        self._identity = EcdhP256.generate()
        self.pubkey_fingerprint = public_key_fingerprint(self._identity.public_key_bytes)
        self._stats = {
            "pin_failures": 0, "auth_ok": 0, "sessions_opened": 0, "signals_received": 0,
            "signals_sent": 0, "signal_errors": 0, "requests": 0, "policy_denied": 0,
            "upstream_errors": 0, "punch_rounds": 0, "errors": 0,
        }
        # UdpPunchHost 构造时绑定 UDP 套接字（端口立即可查）；不监听网络直到 start()
        self.punch = UdpPunchHost(
            listen_port, stun_servers=stun_servers, local_candidates=local_candidates,
            extra_public_ipv4=extra_public_ipv4, log=self.log,
            on_candidates_changed=self._on_candidates_changed)
        self.punch.endpoint.on_datagram(self._on_datagram)

    # ------------------------------------------------------------ 凭据 / 生命周期
    def configure_bridge(self, bridge_url=None, code=None, host_secret=None) -> None:
        with self._lock:
            if bridge_url is not None:
                self._bridge_url = str(bridge_url).strip().rstrip("/")
            if code is not None:
                self._code = lan_access.normalize_pair_code(code)
            if host_secret is not None:
                self._host_secret = str(host_secret).strip().lower()

    def set_pin(self, pin) -> str:
        """运行时修改原生 UDP 隧道 PIN：同步底层 LanAccess 并立即用于后续握手密钥派生。"""
        text = str(pin if pin is not None else "").strip()
        if not lan_access.PIN_RE.match(text):
            raise ValueError("PIN 必须是 6 位数字")
        if self.lan is not None and str(getattr(self.lan, "pin", "")) != text:
            self.lan.set_pin(text)
        self.pin = text
        return self.pin

    def _credentials(self) -> dict:
        if self._provider is not None:
            try:
                value = self._provider()
            except Exception:                                   # noqa: BLE001
                value = None
            if isinstance(value, dict):
                return {
                    "bridge_url": str(value.get("bridge_url") or "").strip().rstrip("/"),
                    "code": lan_access.normalize_pair_code(value.get("code")),
                    "host_secret": str(value.get("host_secret") or "").strip().lower(),
                    "public_ipv4": str(value.get("public_ipv4") or "").strip(),
                }
            if isinstance(value, (tuple, list)) and len(value) >= 3:
                return {"bridge_url": str(value[0] or "").strip().rstrip("/"),
                        "code": lan_access.normalize_pair_code(value[1]),
                        "host_secret": str(value[2] or "").strip().lower(),
                        "public_ipv4": str(value[3] if len(value) > 3 else "").strip()}
        with self._lock:
            return {"bridge_url": self._bridge_url, "code": self._code,
                    "host_secret": self._host_secret,
                    "public_ipv4": self._extra_public_ipv4}

    def start(self) -> dict:
        with self._lock:
            if self.enabled:
                return self.status_payload()
            self.enabled = True
            self._stop_event = threading.Event()
            self._started = True
        self.punch.start()
        poller = threading.Thread(target=self._signal_loop, name="udp-tunnel-signal",
                                  daemon=True)
        self._poll_thread = poller
        poller.start()
        sweeper = threading.Thread(target=self._sweep_loop, name="udp-tunnel-sweep",
                                   daemon=True)
        self._sweep_thread = sweeper
        sweeper.start()
        return self.status_payload()

    def stop(self) -> None:
        with self._lock:
            if not self.enabled and not self._started:
                return
            self.enabled = False
            self._started = False
            self._stop_event.set()
            sessions = list(self._sessions.values())
            self._sessions.clear()
            self._prefix_map.clear()
        for thread in (self._poll_thread, self._sweep_thread):
            if thread is not None and thread.is_alive() and thread is not threading.current_thread():
                thread.join(timeout=1.2)
        self._poll_thread = None
        self._sweep_thread = None
        for session in sessions:
            try:
                session.stop()
            except Exception:                                   # noqa: BLE001
                pass
        try:
            self.punch.stop()
        except Exception:                                       # noqa: BLE001
            pass
        try:
            self._identity.close()
        except Exception:                                       # noqa: BLE001
            pass

    # ------------------------------------------------------------ 信令
    def _send_bridge_signal(self, client_id: str, payload: dict) -> bool:
        creds = self._credentials()
        if not (creds["bridge_url"] and creds["code"] and creds["host_secret"]):
            return False
        status, data = _http_json(
            "POST", creds["bridge_url"] + "/bridge/signal",
            {"code": creds["code"], "from": "host", "to": "client",
             "client_id": client_id, "payload": payload},
            headers={"Authorization": "Bearer " + creds["host_secret"]},
            timeout=3.0)
        if status == 200 and data.get("ok"):
            with self._lock:
                self._stats["signals_sent"] += 1
            return True
        with self._lock:
            self._stats["signal_errors"] += 1
            self.last_error = "发送信令失败：%s" % (
                data.get("error") or ("HTTP %s" % status))
        return False

    def _signal_loop(self) -> None:
        while not self._stop_event.is_set():
            creds = self._credentials()
            if creds.get("public_ipv4"):
                try:
                    self.punch.set_extra_public_ipv4(creds["public_ipv4"])
                except Exception:                               # noqa: BLE001
                    pass
            if not (creds["bridge_url"] and creds["code"] and creds["host_secret"]):
                self._stop_event.wait(0.12)
                continue
            url = "%s/bridge/signal?code=%s&role=host&after=%d" % (
                creds["bridge_url"], urllib.parse.quote(creds["code"]), self._cursor)
            status, data = _http_json(
                "GET", url, headers={"Authorization": "Bearer " + creds["host_secret"]},
                timeout=2.5)
            if status == 200 and data.get("ok"):
                messages = data.get("messages") if isinstance(data.get("messages"), list) else []
                for msg in messages:
                    if not isinstance(msg, dict):
                        continue
                    payload = msg.get("payload")
                    if not isinstance(payload, dict):
                        continue
                    ptype = str(payload.get("type") or "").lower()
                    if ptype not in ("udp_offer", "udp_ice"):
                        continue
                    client_id = str(msg.get("client_id") or payload.get("client_id") or "").strip()
                    if not client_id or not _CLIENT_ID_RE.fullmatch(client_id):
                        continue
                    with self._lock:
                        self._stats["signals_received"] += 1
                    if ptype == "udp_offer":
                        self._handle_udp_offer(client_id, payload)
                    else:
                        self._handle_udp_ice(client_id, payload)
                latest = int(data.get("latest_id") or 0)
                if latest > self._cursor:
                    self._cursor = latest
                # 注意：这里绝不调用 /bridge/signal/ack —— 宿主信箱的 ack 归
                # webrtc_host.js 管，Python 端抢着 ack 会误删 WebRTC offer/ice。
                self._stop_event.wait(self.signal_poll_interval)
            else:
                if status not in (404, 0) and status:
                    with self._lock:
                        self.last_error = "轮询信令失败：%s" % (
                            data.get("error") or ("HTTP %s" % status))
                self._stop_event.wait(0.4)

    def _handle_udp_ice(self, client_id: str, payload: dict) -> None:
        with self._lock:
            session = self._sessions.get(client_id)
        if session is None:
            return
        extra = _normalize_candidate_list(payload.get("candidates"))
        if not extra:
            return
        with session._lock:
            known = {(c["host"], c["port"]) for c in session.peer_candidates}
            for item in extra:
                key = (item["host"], item["port"])
                if key not in known:
                    session.peer_candidates.append(item)
                    known.add(key)
            session.peer_candidates = session.peer_candidates[:MAX_CANDIDATES]

    def _handle_udp_offer(self, client_id: str, payload: dict) -> None:
        try:
            if int(payload.get("proto", UDP_PROTOCOL_VERSION)) != UDP_PROTOCOL_VERSION:
                raise ValueError("协议版本不支持")
            client_pub = _b64d(str(payload.get("pub") or ""))
            if len(client_pub) != 65:
                raise ValueError("客户端公钥长度非法")
            client_nonce = bytes.fromhex(str(payload.get("nonce") or "").strip())
            if len(client_nonce) != 16:
                raise ValueError("客户端 nonce 长度非法")
            candidates = _normalize_candidate_list(payload.get("candidates"), self.punch.ports)
            if not candidates:
                raise ValueError("客户端没有可用 UDP 候选地址")
        except (ValueError, TypeError) as exc:
            with self._lock:
                self._stats["errors"] += 1
                self.last_error = "udp_offer 非法：%s" % exc
            return
        now = self.clock()
        resend_answer = None
        new_session = None
        existing = None
        with self._lock:
            existing = self._sessions.get(client_id)
            if existing is not None and not existing.closed:
                same_offer = (getattr(existing, "offer_pub", None) == client_pub
                              and getattr(existing, "client_nonce", None) == client_nonce)
                if same_offer:
                    resend_answer = getattr(existing, "answer_payload", None)
            if resend_answer is None:
                if existing is not None:
                    self._unregister_prefixes_locked(existing)
                    self._sessions.pop(client_id, None)
                    try:
                        existing.stop()
                    except Exception:                           # noqa: BLE001
                        pass
                while len(self._sessions) >= self.max_sessions:
                    victim_id = min(
                        self._sessions.items(),
                        key=lambda pair: (1 if pair[1].authed else 0,
                                          getattr(pair[1], "last_rx", 0.0)))[0]
                    victim = self._sessions.pop(victim_id)
                    self._unregister_prefixes_locked(victim)
                    try:
                        victim.stop()
                    except Exception:                           # noqa: BLE001
                        pass
                try:
                    host_pub = b""
                    host_nonce = b""
                    answer_payload = None
                    # 极小概率：公钥 base64 撞上桥接的媒体前缀黑名单时换一把临时密钥重试
                    for _attempt in range(4):
                        host_key = EcdhP256.generate()
                        host_pub = host_key.public_key_bytes
                        host_nonce = secrets.token_bytes(16)
                        shared = host_key.shared_secret(client_pub)
                        host_key.close()
                        candidate_answer = {
                            "type": "udp_answer",
                            "proto": UDP_PROTOCOL_VERSION,
                            "pub": _b64e(host_pub),
                            "nonce": host_nonce.hex(),
                            "candidates": self.punch.candidates(),
                            "host_fingerprint": self.pubkey_fingerprint,
                        }
                        if not _signal_payload_has_media_marker(candidate_answer):
                            answer_payload = candidate_answer
                            break
                    if answer_payload is None:
                        raise ValueError("udp_answer 信令载荷无法通过媒体前缀过滤")
                    keys = derive_udp_session_keys(shared, self.pin, host_nonce, client_nonce)
                    session = TunnelSession(
                        "host", keys, self.punch.endpoint, clock=self.clock, log=self.log,
                        send_window=self.send_window,
                        keepalive_interval=self.keepalive_interval,
                        replay_window=self.replay_window, sockname=client_id)
                    session.client_id = client_id
                    session.offer_pub = client_pub
                    session.client_nonce = client_nonce
                    session.host_nonce = host_nonce
                    session.host_pub = host_pub
                    session.peer_candidates = list(candidates)
                    session.on_stream_open = self._on_stream_open
                    session.on_stream_data = self._on_stream_data
                    session.on_stream_fin = self._on_stream_fin
                    session.on_stream_reset = self._on_stream_reset
                    session.answer_payload = answer_payload
                    session.created_at = now
                    session.start()
                    self._sessions[client_id] = session
                    self._register_prefixes_locked(session)
                    self._stats["sessions_opened"] += 1
                    new_session = session
                except (ValueError, CryptoError) as exc:
                    self._stats["errors"] += 1
                    self.last_error = "创建 UDP 会话失败：%s" % exc
                    return
        if new_session is not None:
            resend_answer = new_session.answer_payload
            if self._send_bridge_signal(client_id, resend_answer):
                self.log("UDP 会话已建立（%s）：已发送 udp_answer，候选 %d 个" % (
                    client_id, len(resend_answer.get("candidates") or [])))
            thread = threading.Thread(
                target=self._host_punch_loop, args=(new_session,),
                name="udp-host-punch", daemon=True)
            thread.start()
        elif resend_answer is not None and existing is not None:
            self._send_bridge_signal(client_id, resend_answer)
            self._kick_punch(existing)

    def _kick_punch(self, session: TunnelSession) -> None:
        if session.path_locked.is_set() or session.closed:
            return
        thread = threading.Thread(
            target=self._host_punch_loop, args=(session,),
            name="udp-host-punch", daemon=True)
        thread.start()

    def _host_punch_loop(self, session: TunnelSession) -> None:
        deadline = time.time() + self.punch_timeout
        while not self._stop_event.is_set() and time.time() < deadline:
            if session.closed or session.path_locked.is_set() or session.authed:
                break
            with session._lock:
                candidates = list(session.peer_candidates)
            targets = expand_punch_targets(candidates)
            if not targets:
                break
            session.send_punch_round(targets)
            with self._lock:
                self._stats["punch_rounds"] += 1
            self._stop_event.wait(self.punch_interval)

    def _on_candidates_changed(self, candidates) -> None:
        with self._lock:
            sessions = [s for s in self._sessions.values()
                        if not s.closed and getattr(s, "answer_payload", None)]
        for session in sessions:
            payload = {"type": "udp_ice", "proto": UDP_PROTOCOL_VERSION,
                       "candidates": list(candidates or self.punch.candidates()),
                       "host_fingerprint": self.pubkey_fingerprint}
            self._send_bridge_signal(session.client_id, payload)

    # ------------------------------------------------------------ 前缀表
    def _register_prefixes_locked(self, session: TunnelSession) -> None:
        for prefix, kind, _cipher in session.incoming_ciphers():
            self._prefix_map.setdefault(prefix, []).append((session, kind))

    def _unregister_prefixes_locked(self, session: TunnelSession) -> None:
        for prefix in list(self._prefix_map.keys()):
            entries = [item for item in self._prefix_map.get(prefix, []) if item[0] is not session]
            if entries:
                self._prefix_map[prefix] = entries
            else:
                self._prefix_map.pop(prefix, None)

    # ------------------------------------------------------------ 收包分发
    def _on_datagram(self, data: bytes, addr, family: str) -> None:
        if len(data) < NONCE_BYTES + TAG_BYTES:
            return
        prefix = data[:NONCE_PREFIX_BYTES]
        with self._lock:
            entries = list(self._prefix_map.get(prefix, ()))
        if not entries:
            self.punch.endpoint.stats["unknown_prefix"] += 1
            return
        traffic_failed = False
        for session, kind in entries:
            if kind == "traffic":
                try:
                    plaintext, seq = session.recv_cipher.open(data)
                except ReplayError:
                    with session._lock:
                        session._stats["replay_dropped"] += 1
                    return
                except CryptoError:
                    traffic_failed = True
                    continue
                if not self._authorize_session(session, addr):
                    return
                try:
                    frame = parse_frame(plaintext)
                except ProtocolError:
                    return
                if frame["type"] == FRAME_AUTH:
                    session.send_auth_ok(addr)
                session.accept_traffic_packet(plaintext, seq, addr)
                return
            elif kind == "punch":
                try:
                    plaintext, _seq = session.punch_recv.open(data)
                except ReplayError:
                    with session._lock:
                        session._stats["replay_dropped"] += 1
                    return
                except CryptoError:
                    continue
                session.handle_punch_frame(plaintext, addr)
                return
        if traffic_failed and len(entries) == 1 and entries[0][1] == "traffic":
            self._on_traffic_crypto_failure(entries[0][0], addr)

    def _authorize_session(self, session: TunnelSession, addr) -> bool:
        """流量包已用 PIN 派生密钥解开：首次需过 LanAccess 限流校验（锁定期拒放行）。"""
        if session.authed:
            return True
        ok, info = self.lan.authenticate(self.pin, "p2p")
        if not ok:
            status = int(info.get("status", 429))
            remaining = int(info.get("remaining", 0))
            retry_after = int(info.get("retry_after", 0) or 0)
            with self._lock:
                self._stats["pin_failures"] += 1
            session.send_auth_fail(status, remaining, retry_after, addr)
            return False
        now = self.clock()
        with self._lock:
            session.authed = True
            session.authed_at = now
            session.keepalive_enabled = True
            session.last_rx = now
            self._stats["auth_ok"] += 1
        self.log("UDP 隧道 PIN 鉴权通过：%s" % session.client_id)
        return True

    def _on_traffic_crypto_failure(self, session: TunnelSession, addr) -> None:
        if session.authed:
            with session._lock:
                session._stats["crypto_errors"] += 1
            return
        # 未鉴权会话用 PIN 派生密钥解不开 = 客户端 PIN 错：复用 LanAccess 限流
        _ok, info = self.lan.authenticate("", "p2p")
        status = int(info.get("status", 401))
        remaining = int(info.get("remaining", 0))
        retry_after = int(info.get("retry_after", 0) or 0)
        with self._lock:
            self._stats["pin_failures"] += 1
        session.send_auth_fail(status, remaining, retry_after, addr)

    # ------------------------------------------------------------ 流回调（宿主处理请求）
    def _on_stream_open(self, session: TunnelSession, stream: _StreamState) -> None:
        thread = threading.Thread(
            target=self._stream_worker, args=(session, stream),
            name="udp-host-stream-%d" % stream.stream_id, daemon=True)
        thread.start()

    def _on_stream_data(self, session: TunnelSession, stream: _StreamState, new_bytes: bytes) -> None:
        return

    def _on_stream_fin(self, session: TunnelSession, stream: _StreamState) -> None:
        return

    def _on_stream_reset(self, session: TunnelSession, stream: _StreamState) -> None:
        conn = stream.conn
        if conn is not None:
            try:
                conn.close()
            except Exception:                                   # noqa: BLE001
                pass

    def _send_synth_response(self, session: TunnelSession, stream: _StreamState,
                             status: int, error: str, message: str = "") -> None:
        payload = {"ok": False, "error": error}
        if error == p2p_host.READONLY_ERROR:
            payload["message"] = message or (
                "P2P 受限模式：已拒绝该操作（仅允许浏览/下载与已授权的手机整理操作）")
        elif message:
            payload["message"] = message
        body = json.dumps(payload, ensure_ascii=False).encode("utf-8")
        headers = {
            "Content-Type": "application/json; charset=utf-8",
            "Content-Length": str(len(body)),
        }
        sid = stream.stream_id
        try:
            session.enqueue_stream_frame(sid, encode_stream_open_response(sid, status, headers))
            offset = 0
            while offset < len(body):
                part = body[offset:offset + MAX_DATA_CHUNK]
                session.enqueue_stream_frame(sid, encode_stream_data(sid, offset, part))
                offset += len(part)
            session.enqueue_stream_frame(sid, encode_stream_fin(sid, len(body)))
        except (StreamCancelled, TunnelError):
            return

    def _stream_worker(self, session: TunnelSession, stream: _StreamState) -> None:
        sid = stream.stream_id
        conn = None
        try:
            wait_deadline = time.time() + self.proxy_timeout
            upload_request = False
            while not stream.fin_event.is_set() and not stream.cancel_event.is_set():
                head_now = stream.head or {}
                if (not upload_request
                        and str(head_now.get("path") or "").split("?", 1)[0]
                        in ("/api/backup/upload", "/api/feed/upload")):
                    upload_request = True
                    wait_deadline = max(wait_deadline, time.time() + 180.0)
                if session.closed or time.time() >= wait_deadline:
                    break
                stream.fin_event.wait(0.05)
            if stream.cancel_event.is_set() or session.closed:
                return
            head = stream.head or {}
            if head.get("flavor") != STREAM_OPEN_REQUEST:
                return
            method = str(head.get("method") or "").strip().upper()
            raw_path = head.get("path")
            headers = head.get("headers") if isinstance(head.get("headers"), dict) else {}
            if stream.overflow:
                self._send_synth_response(session, stream, 413, "bad_request", "请求体过大")
                return
            try:
                target, range_value = self.policy.check(method, raw_path, headers)
            except p2p_host.ProxyDenied as exc:
                with self._lock:
                    self._stats["policy_denied"] += 1
                self._send_synth_response(session, stream, exc.status, exc.error, exc.message)
                return
            body_bytes = None
            if method == "POST":
                raw_body = bytes(stream.body) if stream.body else b""
                try:
                    body_bytes = p2p_host.validate_write_body(target, raw_body)
                except p2p_host.ProxyDenied as exc:
                    self._send_synth_response(session, stream, exc.status,
                                              exc.error, exc.message)
                    return
            elif stream.body:
                self._send_synth_response(session, stream, 400, "bad_request",
                                          "GET/HEAD 请求不允许携带请求体")
                return
            with self._lock:
                self._stats["requests"] += 1
            conn = http.client.HTTPConnection(
                "127.0.0.1", self.upstream_port, timeout=self.proxy_timeout)
            stream.conn = conn
            req_headers = {"Cache-Control": "no-store"}
            if range_value:
                req_headers["Range"] = range_value
            if method == "POST":
                req_headers.update({
                    "Content-Type": "application/json; charset=utf-8",
                    "Content-Length": str(len(body_bytes or b"")),
                    "X-PhotoSorter": "1",
                    "Origin": "http://127.0.0.1:%d" % self.upstream_port,
                })
                if p2p_host._target_base_path(target) in ("/api/backup/upload", "/api/feed/upload"):
                    req_headers.update(p2p_host._upload_forward_headers(headers))
                    req_headers["Content-Length"] = str(len(body_bytes or b""))
            conn.request(method, target, body=body_bytes, headers=req_headers)
            resp = conn.getresponse()
            upstream_headers = {}
            for key in p2p_host.ALLOWED_UPSTREAM_HEADERS:
                value = resp.getheader(key)
                if value is not None:
                    upstream_headers[key] = value
            if stream.cancel_event.is_set() or session.closed:
                return
            session.enqueue_stream_frame(
                sid, encode_stream_open_response(sid, int(resp.status), upstream_headers))
            offset = 0
            while True:
                if stream.cancel_event.is_set() or session.closed:
                    return
                try:
                    chunk = resp.read1(16384)
                except Exception:
                    chunk = resp.read(16384)
                if not chunk:
                    break
                for pos in range(0, len(chunk), MAX_DATA_CHUNK):
                    part = chunk[pos:pos + MAX_DATA_CHUNK]
                    if stream.cancel_event.is_set() or session.closed:
                        return
                    session.enqueue_stream_frame(
                        sid, encode_stream_data(sid, offset, part))
                    offset += len(part)
            if stream.cancel_event.is_set() or session.closed:
                return
            session.enqueue_stream_frame(sid, encode_stream_fin(sid, offset))
        except StreamCancelled:
            return
        except (OSError, http.client.HTTPException, ValueError) as exc:
            if not stream.cancel_event.is_set() and not session.closed:
                with self._lock:
                    self._stats["upstream_errors"] += 1
                self._send_synth_response(session, stream, 502, "upstream_unreachable",
                                          "本机服务不可达：%s" % exc)
        except TunnelError:
            return
        except Exception as exc:                                # noqa: BLE001
            with self._lock:
                self._stats["errors"] += 1
                self.last_error = "流处理异常：%s" % exc
            if not stream.cancel_event.is_set() and not session.closed:
                self._send_synth_response(session, stream, 500, "internal_error", str(exc))
        finally:
            stream.conn = None
            if conn is not None:
                try:
                    conn.close()
                except Exception:                               # noqa: BLE001
                    pass
            try:
                session.finish_stream(sid)
            except Exception:                                   # noqa: BLE001
                pass

    # ------------------------------------------------------------ 清理 / 状态
    def _sweep_loop(self) -> None:
        while not self._stop_event.wait(0.5):
            now = self.clock()
            stale = []
            with self._lock:
                for client_id, session in list(self._sessions.items()):
                    idle = now - (session.last_rx or session.created_at)
                    if session.closed:
                        stale.append((client_id, session))
                    elif not session.authed and now - session.created_at > 120.0:
                        stale.append((client_id, session))
                    elif session.authed and idle > 600.0:
                        stale.append((client_id, session))
                for client_id, session in stale:
                    self._sessions.pop(client_id, None)
                    self._unregister_prefixes_locked(session)
            for _client_id, session in stale:
                try:
                    session.stop()
                except Exception:                               # noqa: BLE001
                    pass

    def status_payload(self) -> dict:
        with self._lock:
            sessions = list(self._sessions.values())
            stats = dict(self._stats)
            enabled = bool(self.enabled)
            last_error = self.last_error
        authed = sum(1 for s in sessions if s.authed)
        active_streams = sum(s.active_streams() for s in sessions)
        session_rows = []
        for session in sessions:
            snap = session.stats_snapshot()
            session_rows.append({
                "client_id": session.client_id,
                "authed": bool(session.authed),
                "path_locked": bool(session.path_locked.is_set()),
                "peer": list(session.peer_addr) if session.peer_addr else None,
                "active_streams": snap.get("active_streams", 0),
                "window": snap.get("window"),
                "srtt_ms": snap.get("srtt_ms"),
                "retransmits": snap.get("retransmits", 0),
                "replay_dropped": snap.get("replay_dropped", 0),
            })
            for key in ("packets_sent", "packets_received", "bytes_sent", "bytes_received",
                        "retransmits", "replay_dropped", "reliable_sent", "sacks_sent",
                        "sacks_received", "keepalives_sent", "punch_acked"):
                stats["session_" + key] = stats.get("session_" + key, 0) + int(snap.get(key, 0))
        ports = self.punch.endpoint.ports if enabled or self.punch.endpoint.ports else {}
        port = ports.get("ipv4") or ports.get("ipv6") or None
        return {
            "ok": True,
            "enabled": enabled,
            "protocol": UDP_PROTOCOL_NAME,
            "version": UDP_PROTOCOL_VERSION,
            "port": port,
            "ports": {"ipv4": ports.get("ipv4"), "ipv6": ports.get("ipv6")},
            "pubkey_alg": "ECDH-P256",
            "pubkey_fingerprint": self.pubkey_fingerprint,
            "aead": "AES-256-GCM",
            "kdf": "HKDF-SHA256",
            "candidates": self.punch.candidates() if ports else [],
            "srflx": self.punch.srflx_summary(),
            "sessions": len(sessions),
            "authed_sessions": authed,
            "active_streams": active_streams,
            "session_list": session_rows,
            "max_payload": MAX_PAYLOAD,
            "max_datagram": MAX_DATAGRAM,
            "replay_window": self.replay_window,
            "send_window": self.send_window,
            "keepalive_interval": self.keepalive_interval,
            "stats": stats,
            "last_error": last_error,
        }

    def host_config_payload(self) -> dict:
        status = self.status_payload()
        return {key: status.get(key) for key in (
            "ok", "enabled", "protocol", "version", "port", "ports",
            "pubkey_alg", "pubkey_fingerprint", "aead", "kdf",
            "max_payload", "replay_window", "send_window", "last_error")}
