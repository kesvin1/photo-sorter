# -*- coding: utf-8 -*-
"""公共免费信令网络（默认信标）：MQTT(TLS) + 端到端加密信号封装。

设计（与 web/public_signal.js、android PublicSignalClient.java 完全一致的线协议）：

1. 传输：公共免费 MQTT Broker（无需账号、零私钥），多节点自动故障切换：
       broker.emqx.io:8883(TLS) → broker.hivemq.com:8883(TLS) → broker.emqx.io:1883(明文兜底)
2. 主题：只放配对码的哈希，不泄露配对码本身
       topic = "photosorter/v1/" + sha256("ps-topic:" + CODE).hexdigest()[:24]
3. 端到端加密：公共节点上人人可订阅，所有信令载荷都在端侧加密封装后再发布
       key   = HKDF-SHA256(ikm=CODE.encode(), salt="photosorter-signal-v1", info="e2e-key", len=32)
       nonce = 12 字节随机；AAD = topic 字节
       密文  = AES-256-GCM(key, nonce, json(plaintext), aad=topic)
       线上   = {"v":1,"id":<随机hex>,"n":<b64 nonce>,"c":<b64 ciphertext||tag>}
   明文（加密前）是 {"t":"sig"|"resolve"|"resolve_ok", ...}，公共节点无法看到 IP/端口/SDP。
4. 本模块同时实现一个「公共信标适配器」PublicBridge：把现有 bridge_server.py 的 HTTP
   协议（register/refresh/unregister/signal/signal(poll)/ack/health）映射到公共 MQTT 上。
   server.py 把 /bridge/* 路由接进主 HTTP 服务即可让 p2p_host / webrtc_host / udp_tunnel
   在默认「公共免费信令」模式下零改动工作；用户自建 bridge_server.py 时走原 HTTP 直连。
5. 测试可注入内存传输（InMemoryPublicBus），不依赖外网。
"""
from __future__ import annotations

import base64
import hashlib
import json
import os
import queue
import re
import secrets
import socket
import ssl
import struct
import threading
import time

import udp_tunnel as _udp

TOPIC_PREFIX = "photosorter/v1/"
SIGNAL_SALT = b"photosorter-signal-v1"
SIGNAL_INFO = b"e2e-key"
ENVELOPE_VERSION = 1
MAX_SIGNAL_BYTES = 32 * 1024

DEFAULT_BROKERS = (
    ("broker.emqx.io", 8883, True),
    ("broker.hivemq.com", 8883, True),
    ("broker.emqx.io", 1883, False),
)

DEFAULT_STUN_URLS = (
    "stun:stun.miwifi.com:3478",
    "stun:stun.chat.bilibili.com:3478",
    "stun:stun.hitv.com:3478",
    "stun:stun.l.google.com:19302",
)

CODE_RE = re.compile(r"^[A-Z0-9]{6,16}$")
CLIENT_ID_RE = re.compile(r"^[A-Za-z0-9._-]{1,64}$")
SECRET_RE = re.compile(r"^[0-9a-fA-F]{16,128}$")


class PublicSignalError(Exception):
    def __init__(self, status: int, message: str):
        super().__init__(message)
        self.status = int(status)
        self.message = str(message)


# --------------------------------------------------------------------------- 加密封装
def normalize_code(raw) -> str:
    code = str(raw or "").strip().upper()
    if not CODE_RE.match(code):
        raise PublicSignalError(400, "配对码必须是 6-16 位大写字母/数字")
    return code


def signal_topic(code: str) -> str:
    digest = hashlib.sha256(("ps-topic:" + str(code).strip().upper()).encode("utf-8")).hexdigest()
    return TOPIC_PREFIX + digest[:24]


def derive_signal_key(code: str) -> bytes:
    return _udp.hkdf_sha256(str(code).strip().upper().encode("utf-8"), SIGNAL_SALT, SIGNAL_INFO, 32)


_KEY_CACHE: dict[str, object] = {}
_KEY_LOCK = threading.Lock()


def _aes_for(code: str):
    key = derive_signal_key(code)
    cache_key = key.hex()
    with _KEY_LOCK:
        obj = _KEY_CACHE.get(cache_key)
        if obj is None:
            obj = _udp.Aes256Gcm(key)
            if len(_KEY_CACHE) > 16:
                _KEY_CACHE.clear()
            _KEY_CACHE[cache_key] = obj
        return obj


def seal_signal(code: str, plaintext_obj) -> tuple[str, bytes]:
    """把明文信令对象加密封装成可发往公共节点的字节串，返回 (topic, wire_bytes)。"""
    code = normalize_code(code)
    topic = signal_topic(code)
    raw = json.dumps(plaintext_obj, ensure_ascii=False, separators=(",", ":")).encode("utf-8")
    nonce = secrets.token_bytes(12)
    cipher = _aes_for(code).encrypt(nonce, raw, topic.encode("utf-8"))
    wire = {
        "v": ENVELOPE_VERSION,
        "id": secrets.token_hex(8),
        "n": base64.b64encode(nonce).decode("ascii"),
        "c": base64.b64encode(cipher).decode("ascii"),
    }
    return topic, json.dumps(wire, separators=(",", ":")).encode("utf-8")


def open_signal(code: str, topic: str, wire_bytes: bytes):
    """解开公共节点收到的封包；任何格式/密钥/AAD 不对一律返回 None（不抛异常）。"""
    try:
        wire = json.loads(bytes(wire_bytes).decode("utf-8"))
        if not isinstance(wire, dict) or int(wire.get("v") or 0) != ENVELOPE_VERSION:
            return None
        if topic != signal_topic(code):
            return None
        nonce = base64.b64decode(wire.get("n") or "", validate=True)
        cipher = base64.b64decode(wire.get("c") or "", validate=True)
        if len(nonce) != 12 or len(cipher) < 16:
            return None
        raw = _aes_for(code).decrypt(nonce, cipher, topic.encode("utf-8"))
        obj = json.loads(raw.decode("utf-8"))
        return obj if isinstance(obj, dict) else None
    except Exception:                                           # noqa: BLE001
        return None


# --------------------------------------------------------------------------- MQTT 3.1.1 最小客户端
def _mqtt_remaining(n: int) -> bytes:
    out = bytearray()
    while True:
        byte = n % 128
        n //= 128
        if n > 0:
            byte |= 0x80
        out.append(byte)
        if n == 0:
            return bytes(out)


def _mqtt_string(text: str) -> bytes:
    raw = str(text).encode("utf-8")
    return struct.pack("!H", len(raw)) + raw


class MqttClient:
    """极简 MQTT 3.1.1 客户端（QoS0 发布/订阅），TLS TCP 多节点自动切换。"""

    def __init__(self, brokers=None, client_id=None, *, connect_timeout=6.0,
                 keepalive=50, log=None, clock=None):
        self.brokers = list(brokers or DEFAULT_BROKERS)
        self.client_id = client_id or ("ps-" + secrets.token_hex(8))
        self.connect_timeout = float(connect_timeout)
        self.keepalive = int(keepalive)
        self.log = log or (lambda msg: None)
        self.clock = clock or time.monotonic
        self._lock = threading.RLock()
        self._sock = None
        self._connected = False
        self._stop = threading.Event()
        self._thread = None
        self._subs: dict[str, list] = {}
        self._pub_queue: "queue.Queue[tuple[str, bytes]]" = queue.Queue()
        self._packet_id = 0
        self._broker_index = 0
        self.current_broker = ""
        self.last_error = ""
        self.stats = {"connects": 0, "published": 0, "received": 0, "reconnects": 0}

    # ------------------------------------------------------------ 生命周期
    def start(self):
        if self._thread is not None and self._thread.is_alive():
            return self
        self._stop.clear()
        self._thread = threading.Thread(target=self._run, name="public-signal-mqtt", daemon=True)
        self._thread.start()
        return self

    def stop(self):
        self._stop.set()
        with self._lock:
            sock = self._sock
            self._sock = None
            self._connected = False
        try:
            if sock is not None:
                sock.close()
        except Exception:                                       # noqa: BLE001
            pass
        thread = self._thread
        if thread is not None and thread.is_alive() and thread is not threading.current_thread():
            thread.join(timeout=1.5)
        self._thread = None

    @property
    def connected(self) -> bool:
        with self._lock:
            return bool(self._connected)

    # ------------------------------------------------------------ 订阅/发布
    def add_subscription(self, topic: str, callback):
        with self._lock:
            subs = self._subs.setdefault(topic, [])
            if callback not in subs:
                subs.append(callback)
            connected = self._connected
        if connected:
            try:
                with self._lock:
                    self._send_subscribe(topic)
            except Exception:                                   # noqa: BLE001
                self._drop_socket()

    def remove_subscription(self, topic: str, callback=None):
        with self._lock:
            subs = self._subs.get(topic)
            if not subs:
                return
            if callback is None:
                self._subs.pop(topic, None)
            else:
                try:
                    subs.remove(callback)
                except ValueError:
                    pass
                if not subs:
                    self._subs.pop(topic, None)

    def publish(self, topic: str, payload: bytes) -> bool:
        payload = bytes(payload)
        with self._lock:
            if self._connected and self._sock is not None:
                try:
                    self._send_publish(topic, payload)
                    self.stats["published"] += 1
                    return True
                except Exception:                               # noqa: BLE001
                    self._drop_socket_locked()
        self._pub_queue.put((topic, payload))
        return False

    # ------------------------------------------------------------ 底层收发
    def _next_packet_id(self) -> int:
        self._packet_id = (self._packet_id % 65535) + 1
        return self._packet_id

    def _send_raw(self, data: bytes):
        sock = self._sock
        if sock is None:
            raise OSError("mqtt not connected")
        sock.sendall(data)

    def _send_ping(self):
        self._send_raw(b"\xc0\x00")

    def _send_subscribe(self, topic: str):
        pid = self._next_packet_id()
        body = struct.pack("!H", pid) + _mqtt_string(topic) + b"\x00"
        self._send_raw(b"\x82" + _mqtt_remaining(len(body)) + body)

    def _send_publish(self, topic: str, payload: bytes):
        body = _mqtt_string(topic) + payload
        self._send_raw(b"\x30" + _mqtt_remaining(len(body)) + body)

    @staticmethod
    def _read_exact(sock, count: int) -> bytes:
        chunks = []
        got = 0
        while got < count:
            part = sock.recv(count - got)
            if not part:
                raise ConnectionError("mqtt socket closed")
            chunks.append(part)
            got += len(part)
        return b"".join(chunks)

    def _read_packet(self, sock):
        first = self._read_exact(sock, 1)[0]
        multiplier = 1
        length = 0
        while True:
            byte = self._read_exact(sock, 1)[0]
            length += (byte & 0x7F) * multiplier
            if not (byte & 0x80):
                break
            multiplier *= 128
            if multiplier > 128 * 128 * 128:
                raise ConnectionError("mqtt remaining length overflow")
        body = self._read_exact(sock, length) if length else b""
        return first, body

    def _drop_socket_locked(self):
        sock = self._sock
        self._sock = None
        self._connected = False
        self.current_broker = ""
        if sock is not None:
            try:
                sock.close()
            except Exception:                                   # noqa: BLE001
                pass

    def _drop_socket(self):
        with self._lock:
            self._drop_socket_locked()

    def _connect_broker(self, host: str, port: int, use_tls: bool):
        raw = socket.create_connection((host, port), timeout=self.connect_timeout)
        try:
            if use_tls:
                ctx = ssl.create_default_context()
                raw = ctx.wrap_socket(raw, server_hostname=host)
            raw.settimeout(self.connect_timeout)
            flags = 0x02                                     # clean session
            connect = b"\x10" + _mqtt_remaining(
                10 + len(_mqtt_string(self.client_id))) + _mqtt_string("MQTT") \
                + bytes([4, flags]) + struct.pack("!H", self.keepalive) \
                + _mqtt_string(self.client_id)
            raw.sendall(connect)
            first, body = self._read_packet(raw)
            if first >> 4 != 2 or len(body) < 2 or body[1] != 0:
                raise ConnectionError("mqtt CONNACK rejected (%s)" % (list(body[:2]),))
            raw.settimeout(max(5.0, self.keepalive / 2.0))
            return raw
        except Exception:
            try:
                raw.close()
            except Exception:                                   # noqa: BLE001
                pass
            raise

    def _connect_any(self) -> bool:
        n = len(self.brokers)
        for step in range(n):
            idx = (self._broker_index + step) % n
            host, port, use_tls = self.brokers[idx]
            try:
                sock = self._connect_broker(host, port, use_tls)
            except Exception as exc:                            # noqa: BLE001
                self.last_error = "%s:%s %s" % (host, port, type(exc).__name__)
                continue
            with self._lock:
                self._sock = sock
                self._connected = True
                self.current_broker = "%s:%d" % (host, port)
                self._broker_index = idx
                self.stats["connects"] += 1
                if self.stats["connects"] > 1:
                    self.stats["reconnects"] += 1
                for topic in list(self._subs):
                    try:
                        self._send_subscribe(topic)
                    except Exception:                           # noqa: BLE001
                        pass
                while True:
                    try:
                        topic, payload = self._pub_queue.get_nowait()
                    except queue.Empty:
                        break
                    try:
                        self._send_publish(topic, payload)
                        self.stats["published"] += 1
                    except Exception:                           # noqa: BLE001
                        self._pub_queue.put((topic, payload))
                        break
            try:
                self.log("公共信令已连接：%s" % self.current_broker)
            except Exception:                                   # noqa: BLE001
                pass
            self.last_error = ""
            return True
        return False

    def _run(self):
        while not self._stop.is_set():
            if not self.connected:
                if not self._connect_any():
                    self._stop.wait(2.0)
                continue
            sock = self._sock
            if sock is None:
                continue
            try:
                last_ping = self.clock()
                while not self._stop.is_set():
                    if self.clock() - last_ping >= self.keepalive / 2.0:
                        with self._lock:
                            self._send_ping()
                        last_ping = self.clock()
                    try:
                        first, body = self._read_packet(sock)
                    except socket.timeout:
                        continue
                    kind = first >> 4
                    if kind == 3:                            # PUBLISH
                        self._handle_publish(first, body)
                    # PUBACK/SUBACK/PINGRESP 等直接忽略
            except Exception as exc:                            # noqa: BLE001
                if not self._stop.is_set():
                    self.last_error = "mqtt 连接中断：%s" % (type(exc).__name__,)
                self._drop_socket()
                self._stop.wait(0.6)

    def _handle_publish(self, first: int, body: bytes):
        try:
            qos = (first & 0x06) >> 1
            if len(body) < 2:
                return
            tlen = struct.unpack("!H", body[:2])[0]
            topic = body[2:2 + tlen].decode("utf-8", "replace")
            off = 2 + tlen
            if qos > 0:
                off += 2
            payload = body[off:]
        except Exception:                                       # noqa: BLE001
            return
        self.stats["received"] += 1
        with self._lock:
            callbacks = list(self._subs.get(topic, []))
        for cb in callbacks:
            try:
                cb(topic, payload)
            except Exception:                                   # noqa: BLE001
                pass


# --------------------------------------------------------------------------- 公共信标适配器
def normalize_bearer(auth_header: str) -> str:
    text = str(auth_header or "").strip()
    if text.lower().startswith("bearer "):
        return text[7:].strip()
    return ""


class PublicBridge:
    """把 bridge_server.py 的 HTTP 协议映射到公共 MQTT（端到端加密）的适配器。

    server.py 把 `/bridge/*` 路由交给本对象处理。一个实例可承载多个房间（默认一个）。
    """

    def __init__(self, transport=None, *, clock=None, log=None, ttl=900,
                 public_ipv4="", max_mailbox=400, ice_servers=None):
        self.transport = transport or MqttClient(log=log)
        self.clock = clock or time.time
        self.log = log or (lambda msg: None)
        self.default_ttl = int(ttl)
        self.public_ipv4 = str(public_ipv4 or "").strip()
        self.max_mailbox = int(max_mailbox)
        self.ice_servers = list(ice_servers) if ice_servers is not None else [
            {"urls": list(DEFAULT_STUN_URLS)}]
        self._lock = threading.RLock()
        self._rooms: dict[str, dict] = {}
        self._topic_codes: dict[str, str] = {}
        self._stopped = False
        self._own_mqtt = not isinstance(transport, object) or transport is None

    # ------------------------------------------------------------ 生命周期
    def start(self):
        try:
            self.transport.start()
        except Exception as exc:                                # noqa: BLE001
            self.log("公共信令传输启动失败：%s" % exc)
        return self

    def stop(self):
        self._stopped = True
        with self._lock:
            rooms = list(self._rooms.values())
        for room in rooms:
            try:
                self.transport.remove_subscription(room["topic"], self._on_message)
            except Exception:                                   # noqa: BLE001
                pass
        try:
            self.transport.stop()
        except Exception:                                       # noqa: BLE001
            pass

    # ------------------------------------------------------------ 房间管理
    def _purge_locked(self):
        now = float(self.clock())
        expired = [code for code, room in self._rooms.items() if now >= room["expires_at"]]
        for code in expired:
            room = self._rooms.pop(code)
            self._topic_codes.pop(room["topic"], None)
            try:
                self.transport.remove_subscription(room["topic"], self._on_message)
            except Exception:                                   # noqa: BLE001
                pass

    def _room_for(self, code: str, *, auth_header: str = "", need_secret: bool = False):
        with self._lock:
            self._purge_locked()
            room = self._rooms.get(code)
            if room is None:
                raise PublicSignalError(404, "配对码不存在或已过期")
            if need_secret:
                secret = normalize_bearer(auth_header)
                if not secret or not secrets_compare(secret, room["host_secret"]):
                    raise PublicSignalError(403, "host_secret 不匹配")
            return room

    # ------------------------------------------------------------ HTTP 协议方法
    def register(self, body, headers=None) -> dict:
        body = body if isinstance(body, dict) else {}
        code = normalize_code(body.get("code"))
        secret = str(body.get("secret") or "").strip()
        if not SECRET_RE.match(secret):
            secret = secrets.token_hex(16)
        ttl = int(body.get("ttl") or self.default_ttl)
        ttl = max(30, min(ttl, 3600))
        candidates = [str(x) for x in (body.get("candidates") or []) if str(x).strip()][:16]
        now = float(self.clock())
        topic = signal_topic(code)
        with self._lock:
            self._purge_locked()
            room = self._rooms.get(code)
            if room is not None and not secrets_compare(secret, room["host_secret"]):
                raise PublicSignalError(409, "该配对码已被其他主机占用，请更换配对码")
            if room is None:
                room = {
                    "code": code, "topic": topic, "host_secret": secret,
                    "created_at": now, "next_id": 1, "mailbox": [],
                }
                self._rooms[code] = room
                self._topic_codes[topic] = code
                try:
                    self.transport.add_subscription(topic, self._on_message)
                except Exception:                               # noqa: BLE001
                    pass
            room["candidates"] = candidates
            room["expires_at"] = now + ttl
            room["ttl"] = ttl
        payload = {"ok": True, "code": code, "host_secret": secret,
                   "expires_in": ttl, "ice_servers": self.ice_servers,
                   "observed_ip": ""}
        if self.public_ipv4:
            payload["observed_ip"] = self.public_ipv4
        return payload

    def refresh(self, body, headers=None) -> dict:
        body = body if isinstance(body, dict) else {}
        code = normalize_code(body.get("code"))
        room = self._room_for(code, auth_header=(headers or {}).get("Authorization", ""),
                              need_secret=True)
        ttl = int(body.get("ttl") or room.get("ttl") or self.default_ttl)
        ttl = max(30, min(ttl, 3600))
        candidates = [str(x) for x in (body.get("candidates") or []) if str(x).strip()][:16]
        with self._lock:
            room["expires_at"] = float(self.clock()) + ttl
            room["ttl"] = ttl
            if candidates:
                room["candidates"] = candidates
        return {"ok": True, "code": code, "expires_in": ttl, "ice_servers": self.ice_servers}

    def unregister(self, body, headers=None) -> dict:
        body = body if isinstance(body, dict) else {}
        code = normalize_code(body.get("code"))
        room = self._room_for(code, auth_header=(headers or {}).get("Authorization", ""),
                              need_secret=True)
        with self._lock:
            self._rooms.pop(code, None)
            self._topic_codes.pop(room["topic"], None)
        try:
            self.transport.remove_subscription(room["topic"], self._on_message)
        except Exception:                                       # noqa: BLE001
            pass
        return {"ok": True}

    def resolve(self, code) -> dict:
        code = normalize_code(code)
        with self._lock:
            self._purge_locked()
            room = self._rooms.get(code)
            if room is None:
                raise PublicSignalError(404, "配对码不存在或已过期")
            now = float(self.clock())
            return {"ok": True, "code": code, "candidates": list(room["candidates"]),
                    "ice_servers": self.ice_servers,
                    "expires_in": round(max(0.0, room["expires_at"] - now), 3),
                    "active_rooms": len(self._rooms)}

    def signal_post(self, body, headers=None) -> dict:
        body = body if isinstance(body, dict) else {}
        code = normalize_code(body.get("code"))
        headers = headers or {}
        from_role = str(body.get("from") or body.get("role") or "").strip().lower()
        payload = body.get("payload")
        if not isinstance(payload, dict):
            raise PublicSignalError(400, "payload 必须是对象")
        raw = json.dumps(payload, ensure_ascii=False, separators=(",", ":"))
        if len(raw.encode("utf-8")) > MAX_SIGNAL_BYTES:
            raise PublicSignalError(413, "单条信令超过 %d 字节上限" % MAX_SIGNAL_BYTES)
        if from_role == "host":
            room = self._room_for(code, auth_header=headers.get("Authorization", ""),
                                  need_secret=True)
            client_id = str(body.get("client_id") or "").strip()
            if client_id and not CLIENT_ID_RE.match(client_id):
                raise PublicSignalError(400, "client_id 非法")
            envelope = {"t": "sig", "from": "host", "client_id": "host",
                        "to_client": client_id, "payload": payload}
        elif from_role == "client":
            client_id = str(body.get("client_id") or "").strip()
            if not CLIENT_ID_RE.match(client_id):
                raise PublicSignalError(400, "client_id 非法")
            self._room_for(code)
            envelope = {"t": "sig", "from": "client", "client_id": client_id,
                        "to_client": "host", "payload": payload}
        else:
            raise PublicSignalError(400, "from 只支持 host / client")
        topic, wire = seal_signal(code, envelope)
        ok = self.transport.publish(topic, wire)
        return {"ok": True, "id": 0, "queued": 1, "via": "public-mqtt", "published": bool(ok)}

    def signal_poll(self, query, headers=None) -> dict:
        query = query or {}
        headers = headers or {}
        code = normalize_code(query.get("code"))
        role = str(query.get("role") or "").strip().lower()
        try:
            after = max(0, int(query.get("after") or 0))
        except (TypeError, ValueError):
            raise PublicSignalError(400, "after 必须是整数")
        if role == "host":
            room = self._room_for(code, auth_header=headers.get("Authorization", ""),
                                  need_secret=True)
            now = float(self.clock())
            with self._lock:
                msgs = [dict(m) for m in room["mailbox"] if int(m.get("id") or 0) > after]
                latest = int(room["next_id"]) - 1
                return {"ok": True, "code": code, "messages": msgs,
                        "next": max([int(m["id"]) for m in msgs] or [after]),
                        "latest_id": latest,
                        "expires_in": round(max(0.0, room["expires_at"] - now), 3)}
        if role == "client":
            # 公共模式下客户端信令由手机端 JS/Java 直接订阅 MQTT 解密，不走 HTTP 轮询；
            # 这里保留兼容空响应（不暴露任何服务端存储）。
            return {"ok": True, "code": code, "messages": [], "next": after,
                    "latest_id": after, "expires_in": 0}
        raise PublicSignalError(400, "role 只支持 host / client")

    def signal_ack(self, body, headers=None) -> dict:
        body = body if isinstance(body, dict) else {}
        headers = headers or {}
        code = normalize_code(body.get("code"))
        role = str(body.get("role") or body.get("from") or "").strip().lower()
        try:
            up_to = int(body.get("up_to", body.get("after", 0)) or 0)
        except (TypeError, ValueError):
            raise PublicSignalError(400, "up_to 必须是整数")
        if role != "host":
            return {"ok": True, "code": code, "removed": 0, "queued": 0}
        room = self._room_for(code, auth_header=headers.get("Authorization", ""),
                              need_secret=True)
        with self._lock:
            kept = []
            removed = 0
            for msg in room["mailbox"]:
                if int(msg.get("id") or 0) <= up_to:
                    removed += 1
                else:
                    kept.append(msg)
            room["mailbox"] = kept
            queued = len(kept)
        return {"ok": True, "code": code, "removed": removed, "queued": queued}

    def health(self) -> dict:
        with self._lock:
            self._purge_locked()
            rooms = len(self._rooms)
            connected = bool(getattr(self.transport, "connected", False))
            broker = getattr(self.transport, "current_broker", "")
            brokers = getattr(self.transport, "brokers", None) or DEFAULT_BROKERS
        return {
            "ok": True, "service": "photo-sorter-public-signal", "version": "1.0",
            "mode": "public", "transport": "mqtt", "connected": connected,
            "broker": broker,
            "brokers": ["%s:%d" % (h, p) for h, p, _tls in brokers],
            "active_rooms": rooms, "ttl_seconds": self.default_ttl,
            "media_relay": False, "e2e": "hkdf-sha256+aes-256-gcm",
        }

    # ------------------------------------------------------------ 统一 HTTP 路由
    def http_get(self, path: str, query: dict, headers=None):
        headers = headers or {}
        try:
            if path == "/bridge/health":
                return 200, self.health()
            if path == "/bridge/resolve":
                return 200, self.resolve((query or {}).get("code"))
            if path == "/bridge/signal":
                return 200, self.signal_poll(query, headers)
            raise PublicSignalError(404, "未知接口：%s" % path)
        except PublicSignalError as exc:
            return exc.status, {"ok": False, "error": exc.message}
        except Exception as exc:                                # noqa: BLE001
            return 500, {"ok": False, "error": "公共信标内部错误：%s" % exc}

    def http_post(self, path: str, body: dict, headers=None):
        headers = headers or {}
        try:
            if path == "/bridge/register":
                return 200, self.register(body, headers)
            if path == "/bridge/refresh":
                return 200, self.refresh(body, headers)
            if path == "/bridge/unregister":
                return 200, self.unregister(body, headers)
            if path == "/bridge/signal":
                return 200, self.signal_post(body, headers)
            if path == "/bridge/signal/ack":
                return 200, self.signal_ack(body, headers)
            raise PublicSignalError(404, "未知接口：%s" % path)
        except PublicSignalError as exc:
            return exc.status, {"ok": False, "error": exc.message}
        except Exception as exc:                                # noqa: BLE001
            return 500, {"ok": False, "error": "公共信标内部错误：%s" % exc}

    # ------------------------------------------------------------ MQTT 入站
    def _on_message(self, topic: str, data: bytes):
        with self._lock:
            code = self._topic_codes.get(topic)
            room = self._rooms.get(code) if code else None
        if not code or room is None:
            return
        obj = open_signal(code, topic, data)
        if not isinstance(obj, dict):
            return
        kind = str(obj.get("t") or "").strip().lower()
        now = float(self.clock())
        if kind == "resolve":
            rid = str(obj.get("rid") or "")
            with self._lock:
                self._purge_locked()
                room = self._rooms.get(code)
                if room is None:
                    reply = {"t": "resolve_ok", "rid": rid, "ok": False,
                             "error": "配对码不存在或已过期"}
                else:
                    reply = {"t": "resolve_ok", "rid": rid, "ok": True, "code": code,
                             "candidates": list(room["candidates"]),
                             "ice_servers": self.ice_servers,
                             "expires_in": round(max(0.0, room["expires_at"] - now), 3)}
            try:
                rtopic, wire = seal_signal(code, reply)
                self.transport.publish(rtopic, wire)
            except Exception:                                   # noqa: BLE001
                pass
            return
        if kind != "sig":
            return
        if str(obj.get("from") or "") != "client":
            return
        payload = obj.get("payload")
        client_id = str(obj.get("client_id") or "").strip()
        if not isinstance(payload, dict) or not CLIENT_ID_RE.match(client_id):
            return
        with self._lock:
            room = self._rooms.get(code)
            if room is None:
                return
            if now >= room["expires_at"]:
                return
            msg_id = int(room["next_id"])
            room["next_id"] = msg_id + 1
            room["mailbox"].append({
                "id": msg_id, "from": "client", "from_role": "client",
                "to": "host", "to_role": "host",
                "client_id": client_id, "payload": payload, "ts": now,
            })
            if len(room["mailbox"]) > self.max_mailbox:
                del room["mailbox"][: len(room["mailbox"]) - self.max_mailbox]


def secrets_compare(a: str, b: str) -> bool:
    import hmac
    return hmac.compare_digest(str(a or "").encode("utf-8"), str(b or "").encode("utf-8"))


class InMemoryPublicBus:
    """测试用内存公共总线：多实例共享同一总线对象，模拟公共 MQTT 广播。"""

    def __init__(self):
        self._lock = threading.RLock()
        self.subscribers: dict[str, list] = {}
        self.history: list[tuple[str, bytes]] = []
        self.brokers = list(DEFAULT_BROKERS)
        self.current_broker = "memory"
        self.connected = True

    def start(self):
        return self

    def stop(self):
        return None

    def add_subscription(self, topic: str, callback):
        with self._lock:
            subs = self.subscribers.setdefault(topic, [])
            if callback not in subs:
                subs.append(callback)

    def remove_subscription(self, topic: str, callback=None):
        with self._lock:
            subs = self.subscribers.get(topic)
            if not subs:
                return
            if callback is None:
                self.subscribers.pop(topic, None)
            elif callback in subs:
                subs.remove(callback)

    def publish(self, topic: str, payload: bytes) -> bool:
        payload = bytes(payload)
        with self._lock:
            self.history.append((topic, payload))
            callbacks = list(self.subscribers.get(topic, []))
        for cb in callbacks:
            try:
                cb(topic, payload)
            except Exception:                                   # noqa: BLE001
                pass
        return True
