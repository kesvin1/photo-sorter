# -*- coding: utf-8 -*-
"""照片筛选器 · 纯「只搭桥不中转」地址交换信令服务原型（第一阶段）


定位：只搭桥不中转——仅做地址交换与信令，不转发任何照片/视频。
  - 电脑端 POST /bridge/register 登记房间配对码、直连 candidates（局域网 IPv4 /
    全局 IPv6 / 端口）与管理 secret；纯内存保存，TTL 默认 15 分钟自动过期清理。
  - 手机端 GET /bridge/resolve?code=XXXX 用配对码换候选地址；查无此码统一 404。
  - POST /bridge/signal / GET /bridge/signal 轻量 WebRTC ICE/SDP 信令交换；
    单条请求体积严格 ≤ 32 KB（32768 字节），超限 413；绝不提供媒体上传/中继接口，
    也拒绝 data:image/video 等媒体载荷。
  - GET /bridge/health 只返回服务状态与活跃房间数，不泄露房间码与地址。
  - 附带 /connect 轻量手机配对引导页（同 web/connect.html），可独立运行：
        python bridge_server.py --port 8799
    如需让手机/公网访问可显式加 --host 0.0.0.0（默认只绑 127.0.0.1）。

只使用 Python 标准库；import 本模块无副作用（不绑端口、不写盘）。
"""
from __future__ import annotations

import argparse
import base64
import hashlib
import hmac
import json
import os
import re
import secrets
import socket
import threading
import time
import urllib.parse
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path

MAX_SIGNAL_BYTES = 32 * 1024                 # 单条信令严格上限：32 KB
MAX_BODY_BYTES = 64 * 1024                   # register 等其它 JSON 请求体上限
DEFAULT_TTL = 900                            # 15 分钟
DEFAULT_SIGNAL_TTL = 300
MAX_ROOMS = 1000
MAX_SIGNALS_PER_ROOM = 400
# 数据中转（可选加速通道）：蜂窝 IPv6 直连丢包严重时，手机端/宿主页改用 bridge 的 8799 TCP 端口
# 做消息中转（内存排队 + 长轮询；不落盘）。限额防止内存被单个房间吃光。
MAX_RELAY_PAYLOAD = 256 * 1024               # 单条中转消息（文本；bin 为 base64 后文本）字节上限
MAX_RELAY_BODY_BYTES = MAX_RELAY_PAYLOAD + 16 * 1024
MAX_RELAY_QUEUE = 512                        # 每个信箱最多排队消息条数
MAX_RELAY_BYTES = 12 * 1024 * 1024           # 每个信箱最多排队字符总量
RELAY_WAIT_MAX = 20.0
MAX_CANDIDATES = 16
RESOLVE_MISS_LIMIT = 40
RESOLVE_MISS_WINDOW = 60.0
# 国内网络可达的 STUN（NAT 映射/打洞探测用；Google/Cloudflare 在蜂窝上经常超时）：
# 学 Peergine/公开方案：先靠 STUN 发现公网反射地址 + NAT 映射，再做 UDP 打洞直连。
DEFAULT_STUN_URLS = (
    "stun:stun.miwifi.com:3478",
    "stun:stun.chat.bilibili.com:3478",
    "stun:stun.hitv.com:3478",
)

# Item 112：配对码升级为 20 位高熵长密钥（兼容旧 4~12 位测试/历史码），放宽到 4~32 位；
# 输入允许带分块连字符/空白（展示格式 ABCDE-FGHIJ-...），落库/转发前统一去分隔符转大写。
CODE_RE = re.compile(r"^[A-Z0-9]{4,32}$")
_CODE_SEP_RE = re.compile(r"[\s\-_]+")
PEER_RE = re.compile(r"^[\w.*@-]{1,32}$", re.UNICODE)
CLIENT_ID_RE = re.compile(r"^[\w.-]{1,64}$", re.UNICODE)
WEB_DIR = Path(__file__).resolve().parent / "web"

MEDIA_BLOCK_MARKERS = (
    "data:image/",
    "data:video/",
    "data:audio/",
    "data:application/octet-stream",
    "multipart/form-data",
    "/9j/",                      # base64 JPEG 前缀
    "ivborw0kggo",               # base64 PNG 前缀（不区分大小写）
    "r0lgod",                    # base64 GIF 前缀
    "uklgr",                     # base64 WebP 前缀
    "aaaaigz0exb",               # base64 MP4（ftyp）前缀
)
MEDIA_TYPES = frozenset({"image", "video", "audio", "media", "file", "blob", "photo"})
MEDIA_KEYS = frozenset({
    "image", "video", "audio", "media", "file", "blob", "photo", "base64",
    "image_data", "video_data", "audio_data", "media_data", "file_data", "blob_data",
})
# 纯地址交换：信令载荷只允许 WebRTC SDP / ICE / 原生 UDP 穿透握手（公钥+nonce+候选地址）/ 简短握手，绝不做任意数据中继。
SIGNAL_TYPES = frozenset({"offer", "answer", "ice", "candidate", "hello", "bye",
                          "udp_offer", "udp_answer", "udp_ice"})

STATIC_FILES = {
    "/connect": ("connect.html", "text/html; charset=utf-8"),
    "/connect.html": ("connect.html", "text/html; charset=utf-8"),
    "/mobile.css": ("mobile.css", "text/css; charset=utf-8"),
    "/mobile.js": ("mobile.js", "application/javascript; charset=utf-8"),
    "/p2p_client.js": ("p2p_client.js", "application/javascript; charset=utf-8"),
    "/app": ("index.html", "text/html; charset=utf-8"),
    "/app/": ("index.html", "text/html; charset=utf-8"),
    "/app.js": ("app.js", "application/javascript; charset=utf-8"),
    "/style.css": ("style.css", "text/css; charset=utf-8"),
}

FALLBACK_CONNECT_HTML = """<!doctype html>
<html lang="zh-CN"><head><meta charset="utf-8">
<meta name="viewport" content="width=device-width, initial-scale=1, viewport-fit=cover">
<title>照片筛选器 · 手机连接</title>
<!--PS_BRIDGE_DEFAULT-->
<style>body{font-family:system-ui,sans-serif;margin:0;padding:24px;background:#f5f7fb;color:#1e293b}
.card{background:#fff;border-radius:18px;padding:20px;max-width:520px;margin:0 auto 16px;box-shadow:0 8px 24px rgba(15,23,42,.08)}
h1{font-size:20px;margin:0 0 8px}code{background:#eef2ff;padding:2px 6px;border-radius:6px}
label{display:block;margin-top:12px;font-size:13px;color:#475569}
input{width:100%;box-sizing:border-box;margin-top:4px;padding:10px 12px;border:1px solid #cbd5e1;border-radius:10px;font-size:15px}
button{margin-top:14px;width:100%;padding:11px;border:0;border-radius:10px;background:#2563eb;color:#fff;font-size:15px}
.muted{color:#64748b;font-size:13px;line-height:1.6}</style></head>
<body class="connect-page">
<div class="card"><h1>手机连接照片筛选器</h1>
<p class="muted">只搭桥不中转：桥接服务器只交换配对码与 WebRTC 信令，照片/视频始终点对点直传，不经过服务器。</p></div>
<div class="card"><label for="connect-bridge">桥接服务地址</label>
<input id="connect-bridge" type="url" placeholder="https://ntfy.sh/photosorter-v1">
<label for="connect-code">配对码</label>
<input id="connect-code" type="text" maxlength="32" placeholder="电脑端「手机连接」显示的长配对码（可带分块连字符）">
<button id="connect-submit" type="button">WebRTC P2P 只读连接</button>
<p id="connect-status" class="muted"></p></div>
<div class="card"><p class="muted">当前桥接服务仅部署了单文件信令程序（未部署网页资源）。<br>
请在电脑端用 <code>--lan</code> / 局域网直连，或使用手机 App（走本地打包资源 + 公共免费信标 / 自建信标换地址后 WebRTC 只读连回电脑）。</p></div>
</body></html>
"""


class BridgeError(Exception):
    def __init__(self, message, status=400):
        super().__init__(str(message))
        self.status = int(status)


def normalize_code(raw) -> str:
    """去空白/分块连字符/下划线并转大写（ABCDE-FGHIJ-… 与 abcdefghij… 视为同一个码）。"""
    return _CODE_SEP_RE.sub("", str(raw or "").strip().upper())


def validate_code(raw) -> str:
    code = normalize_code(raw)
    if not CODE_RE.fullmatch(code):
        raise BridgeError("配对码格式非法（4-32 位字母或数字，可带分块连字符）", 400)
    return code


def sanitize_candidates(raw) -> list[str]:
    """校验并规范化候选直连地址（http/https URL 或 host[:port]）。"""
    if not isinstance(raw, list) or not raw:
        raise BridgeError("candidates 必须是非空数组", 400)
    if len(raw) > MAX_CANDIDATES:
        raise BridgeError("candidates 最多 %d 条" % MAX_CANDIDATES, 400)
    out = []
    seen = set()
    for item in raw:
        if isinstance(item, dict):
            if item.get("url"):
                text = str(item.get("url")).strip()
            else:
                host = str(item.get("host") or "").strip()
                if not host:
                    raise BridgeError("candidate 缺少 host/url", 400)
                if ":" in host and not host.startswith("["):
                    host = "[%s]" % host
                try:
                    port = int(item.get("port") or 0)
                except (TypeError, ValueError):
                    raise BridgeError("candidate port 非法", 400)
                text = "http://%s%s" % (host, (":%d" % port) if port > 0 else "")
        elif isinstance(item, str):
            text = item.strip()
        else:
            raise BridgeError("candidate 必须是 URL 字符串或对象", 400)
        if not text or len(text) > 300 or any(ord(ch) < 32 for ch in text):
            raise BridgeError("candidate 地址非法或过长", 400)
        explicit_url = isinstance(item, str) and "://" in text
        if "://" not in text:
            text = "http://" + text
        try:
            parsed = urllib.parse.urlsplit(text)
            hostname = parsed.hostname
        except ValueError:
            raise BridgeError("candidate 地址无法解析", 400)
        if parsed.scheme not in ("http", "https") or not hostname:
            raise BridgeError("candidate 必须是 http/https 地址", 400)
        if parsed.username or parsed.password:
            raise BridgeError("candidate 不允许携带账号密码", 400)
        if not explicit_url and parsed.path in ("", "/"):
            text = urllib.parse.urlunsplit(
                (parsed.scheme, parsed.netloc, "/", parsed.query, parsed.fragment))
        if text not in seen:
            seen.add(text)
            out.append(text)
    if not out:
        raise BridgeError("candidates 必须是非空数组", 400)
    return out


def _validate_secret(raw) -> str:
    if not isinstance(raw, str) or not raw.strip():
        raise BridgeError("secret 必须是非空字符串", 400)
    secret = raw.strip()
    if len(secret) > 256:
        raise BridgeError("secret 过长", 400)
    return secret


def _secret_digest(secret: str) -> bytes:
    return hashlib.sha256(secret.encode("utf-8")).digest()


def _validate_peer(raw, default: str) -> str:
    if raw is None or str(raw).strip() == "":
        return default
    text = str(raw).strip()
    if not PEER_RE.fullmatch(text):
        raise BridgeError("peer 名称非法（1-32 位字母/数字/_.-*@）", 400)
    return text


def _validate_client_id(raw, default=None) -> str:
    if raw is None or str(raw).strip() == "":
        if default is not None:
            return default
        raise BridgeError("缺少 client_id", 400)
    text = str(raw).strip()
    if not CLIENT_ID_RE.fullmatch(text):
        raise BridgeError("client_id 非法（1-64 位字母/数字/_.-）", 400)
    return text


def _check_signal_payload(payload) -> str:
    """校验信令载荷不是图片/视频等媒体数据，返回紧凑 JSON 文本。"""
    try:
        encoded = json.dumps(payload, ensure_ascii=False, separators=(",", ":"))
    except (TypeError, ValueError):
        raise BridgeError("payload 无法序列化为 JSON", 400)
    if len(encoded.encode("utf-8")) > MAX_SIGNAL_BYTES:
        raise BridgeError("单条信令超过 %d 字节上限" % MAX_SIGNAL_BYTES, 413)
    low = encoded.lower()
    if any(marker in low for marker in MEDIA_BLOCK_MARKERS):
        raise BridgeError("信令服务不转发图片/视频等媒体数据", 400)

    def scan(value):
        if isinstance(value, dict):
            for key, item in value.items():
                if str(key).strip().lower() in MEDIA_KEYS:
                    raise BridgeError("信令服务不转发图片/视频等媒体数据", 400)
                scan(item)
        elif isinstance(value, list):
            for item in value:
                scan(item)

    scan(payload)
    if isinstance(payload, dict):
        for key in ("type", "kind"):
            raw_type = payload.get(key)
            if raw_type is None or str(raw_type).strip() == "":
                continue
            value = str(raw_type).strip().lower()
            if value in MEDIA_TYPES:
                raise BridgeError("信令服务不转发图片/视频等媒体数据", 400)
            if value not in SIGNAL_TYPES:
                raise BridgeError("信令 type 不支持：%s" % value[:32], 400)
    return encoded


class BridgeStore:
    """纯内存房间 + 信令队列；按 TTL 自动过期，不写任何文件。"""

    def __init__(self, ttl: int = DEFAULT_TTL, *,
                 clock=None,
                 max_signal_bytes: int = MAX_SIGNAL_BYTES,
                 max_rooms: int = MAX_ROOMS,
                 max_signals_per_room: int = MAX_SIGNALS_PER_ROOM,
                 signal_ttl: float = DEFAULT_SIGNAL_TTL,
                 stun_urls=None,
                 turn_urls=None,
                 turn_secret=""):
        self.ttl = max(1, int(ttl))
        self.clock = clock or time.time
        self.max_signal_bytes = int(max_signal_bytes)
        self.max_rooms = max(1, int(max_rooms))
        self.max_signals_per_room = max(1, int(max_signals_per_room))
        self.signal_ttl = max(1.0, float(signal_ttl))
        if stun_urls is None:
            stun_urls = DEFAULT_STUN_URLS
        self.stun_urls = [str(item).strip() for item in stun_urls if str(item).strip()]
        if isinstance(turn_urls, str):
            turn_urls = [item.strip() for item in turn_urls.split(",") if item.strip()]
        self.turn_urls = [str(item).strip() for item in (turn_urls or []) if str(item).strip()]
        self.turn_secret = str(turn_secret or "")
        self.turn_enabled = bool(self.turn_urls and self.turn_secret)
        self._rooms: dict[str, dict] = {}
        self._lock = threading.RLock()

    def turn_credential(self, code: str, ttl=None) -> dict | None:
        """生成 coturn REST/HMAC-SHA1 限时临时凭据（仅在配置了 TURN URL 与 secret 时）。"""
        if not self.turn_enabled:
            return None
        ttl_value = self.ttl if ttl is None else int(ttl)
        expire_ts = int(self.now()) + max(60, min(int(ttl_value), 3600))
        username = "%d:%s" % (expire_ts, code)
        digest = hmac.new(self.turn_secret.encode("utf-8"),
                          username.encode("utf-8"), hashlib.sha1).digest()
        credential = base64.b64encode(digest).decode("ascii")
        return {
            "urls": list(self.turn_urls),
            "username": username,
            "credential": credential,
        }

    def ice_servers_payload(self, code=None, ttl=None) -> list:
        """STUN 条目在前（先直连/打洞），配置 TURN 时把限时凭据条目追加在后。"""
        servers = []
        if self.stun_urls:
            servers.append({"urls": list(self.stun_urls)})
        if code and self.turn_enabled:
            turn = self.turn_credential(str(code), ttl=ttl)
            if turn:
                servers.append(turn)
        return servers

    def _check_host_secret(self, room: dict, secret):
        """校验 host_secret；空/错误一律 403。"""
        if secret is None:
            raise BridgeError("缺少 host_secret 鉴权", 403)
        try:
            digest = _secret_digest(_validate_secret(secret))
        except BridgeError:
            raise BridgeError("host_secret 不匹配", 403)
        if not hmac.compare_digest(room["secret_digest"], digest):
            raise BridgeError("host_secret 不匹配", 403)

    def now(self) -> float:
        return float(self.clock())

    def purge_expired(self, now=None) -> int:
        current = float(now if now is not None else self.now())
        with self._lock:
            expired = [code for code, room in self._rooms.items()
                       if room["expires_at"] <= current]
            for code in expired:
                self._rooms.pop(code, None)
            return len(expired)

    def active_rooms(self) -> int:
        self.purge_expired()
        with self._lock:
            return len(self._rooms)

    def _room_or_404(self, raw_code):
        code = normalize_code(raw_code)
        room = self._rooms.get(code)
        if room is None:
            raise BridgeError("配对码不存在或已过期", 404)
        return code, room

    @staticmethod
    def _summary(code, room, now) -> dict:
        return {
            "code": code,
            "expires_in": round(max(0.0, room["expires_at"] - now), 3),
            "expires_at": room["expires_at"],
        }

    def _ttl_value(self, ttl) -> float:
        if ttl is None:
            return float(self.ttl)
        try:
            ttl_value = float(ttl)
        except (TypeError, ValueError):
            raise BridgeError("ttl 必须是数字", 400)
        if ttl_value <= 0:
            raise BridgeError("ttl 必须大于 0", 400)
        return min(ttl_value, 24 * 3600.0)

    def register(self, raw_code, candidates, secret=None, ttl=None) -> dict:
        code = validate_code(raw_code)
        cands = sanitize_candidates(candidates)
        if secret is None:
            secret_text = secrets.token_hex(16)      # 电脑端没带 secret 时由服务端签发 host_secret
        else:
            secret_text = _validate_secret(secret)
        now = self.now()
        ttl_value = self._ttl_value(ttl)
        digest = _secret_digest(secret_text)
        with self._lock:
            self.purge_expired(now)
            existing = self._rooms.get(code)
            if existing is not None:
                if not hmac.compare_digest(existing["secret_digest"], digest):
                    raise BridgeError("配对码已被占用", 409)
                existing["candidates"] = cands
                existing["expires_at"] = now + ttl_value
                existing["updated_at"] = now
                existing["ttl"] = ttl_value
                return {"ok": True, "updated": True, "host_secret": secret_text,
                        "ice_servers": self.ice_servers_payload(code, ttl=ttl_value),
                        **self._summary(code, existing, now)}
            if len(self._rooms) >= self.max_rooms:
                raise BridgeError("活跃房间数已达上限，请稍后再试", 503)
            room = {
                "code": code,
                "secret_digest": digest,
                "candidates": cands,
                "created_at": now,
                "updated_at": now,
                "expires_at": now + ttl_value,
                "ttl": ttl_value,
                "signals": [],
                "next_signal_id": 1,
                "relay": {"next_id": 1, "host": [], "clients": {}},
            }
            self._rooms[code] = room
            return {"ok": True, "updated": False, "host_secret": secret_text,
                    "ice_servers": self.ice_servers_payload(code, ttl=ttl_value),
                    **self._summary(code, room, now)}

    def refresh(self, raw_code, secret, ttl=None, candidates=None) -> dict:
        """电脑端心跳续期：用 host_secret 续 TTL（可选更新候选地址）。"""
        code = validate_code(raw_code)
        now = self.now()
        with self._lock:
            self.purge_expired(now)
            _code, room = self._room_or_404(code)
            self._check_host_secret(room, secret)
            ttl_value = self._ttl_value(ttl)
            if candidates is not None:
                room["candidates"] = sanitize_candidates(candidates)
            room["expires_at"] = now + ttl_value
            room["updated_at"] = now
            room["ttl"] = ttl_value
            return {"ok": True, "refreshed": True, "code": code,
                    "ttl": ttl_value,
                    "ice_servers": self.ice_servers_payload(code, ttl=ttl_value),
                    **self._summary(code, room, now)}

    def resolve(self, raw_code) -> dict:
        now = self.now()
        with self._lock:
            self.purge_expired(now)
            code = normalize_code(raw_code)
            if not CODE_RE.fullmatch(code):
                raise BridgeError("配对码不存在或已过期", 404)
            _code, room = self._room_or_404(code)
            return {
                "ok": True,
                "code": code,
                "candidates": list(room["candidates"]),
                "ice_servers": self.ice_servers_payload(
                    code, ttl=room.get("ttl", self.ttl)),
                "stun_urls": list(self.stun_urls),
                "expires_in": round(max(0.0, room["expires_at"] - now), 3),
                "relay_policy": "address-exchange-only",
            }

    # ------------------------------------------------------------ 数据中转（加速通道）
    @staticmethod
    def _relay_state(room: dict) -> dict:
        relay = room.get("relay")
        if not isinstance(relay, dict):
            relay = {"next_id": 1, "host": [], "clients": {}}
            room["relay"] = relay
        relay.setdefault("next_id", 1)
        relay.setdefault("host", [])
        relay.setdefault("clients", {})
        return relay

    def _relay_box(self, room: dict, role: str, client_id: str):
        relay = self._relay_state(room)
        if role == "host":
            return relay["host"]
        box = relay["clients"].get(client_id)
        if box is None:
            box = []
            relay["clients"][client_id] = box
        return box

    def relay_send(self, raw_code, role=None, client_id=None, secret=None,
                   kind=None, data=None, seq=None) -> dict:
        """中转发送一条消息（host→client 或 client→host）。纯内存排队，接收方长轮询取走。

        seq 可选：host→client 方向宿主可并发多条 POST，由接收端按 seq 重排保证有序。
        """
        kind_text = str(kind or "").strip().lower()
        if kind_text not in ("txt", "bin"):
            raise BridgeError("kind 只支持 txt / bin", 400)
        seq_value = None
        if seq is not None and str(seq).strip() != "":
            try:
                seq_value = int(seq)
            except (TypeError, ValueError):
                raise BridgeError("seq 必须是整数", 400)
        text = data if isinstance(data, str) else ""
        if len(text.encode("utf-8")) > MAX_RELAY_PAYLOAD:
            raise BridgeError("单条中转消息超过 %d 字节上限" % MAX_RELAY_PAYLOAD, 413)
        role_value = str(role or "").strip().lower()
        if role_value not in ("host", "client"):
            raise BridgeError("role 只支持 host / client", 400)
        now = self.now()
        with self._lock:
            self.purge_expired(now)
            code, room = self._room_or_404(raw_code)
            if role_value == "host":
                self._check_host_secret(room, secret)
                to_client = _validate_client_id(client_id)
                sender = "host"
                box = self._relay_box(room, "client", to_client)
            else:
                sender = _validate_client_id(client_id)
                box = self._relay_box(room, "host", "")
            if len(box) >= MAX_RELAY_QUEUE:
                raise BridgeError("中转队列已满，请稍后再试", 429)
            queued_chars = sum(len(m.get("data") or "") for m in box)
            if queued_chars + len(text) > MAX_RELAY_BYTES:
                raise BridgeError("中转队列已满，请稍后再试", 429)
            relay = self._relay_state(room)
            mid = int(relay.get("next_id") or 1)
            relay["next_id"] = mid + 1
            message = {"id": mid, "from": sender, "kind": kind_text, "data": text, "ts": now}
            if seq_value is not None:
                message["seq"] = seq_value
            box.append(message)
            return {"ok": True, "code": code, "id": mid, "queued": len(box),
                    "expires_in": round(max(0.0, room["expires_at"] - now), 3)}

    def relay_recv(self, raw_code, role=None, client_id=None, secret=None,
                   after=0, wait=0.0) -> dict:
        """取走 after 之后的中转消息；wait>0 时长轮询（有新消息立刻返回）。"""
        role_value = str(role or "").strip().lower()
        if role_value not in ("host", "client"):
            raise BridgeError("role 只支持 host / client", 400)
        try:
            after_id = int(after or 0)
        except (TypeError, ValueError):
            raise BridgeError("after 必须是整数", 400)
        if after_id < 0:
            after_id = 0
        try:
            wait_s = float(wait or 0)
        except (TypeError, ValueError):
            wait_s = 0.0
        wait_s = max(0.0, min(float(wait_s), RELAY_WAIT_MAX))
        deadline = time.monotonic() + wait_s
        mailbox_client = _validate_client_id(client_id) if role_value == "client" else ""
        coalesced = False
        while True:
            now = self.now()
            with self._lock:
                self.purge_expired(now)
                code, room = self._room_or_404(raw_code)
                if role_value == "host":
                    self._check_host_secret(room, secret)
                    box = self._relay_box(room, "host", "")
                else:
                    box = self._relay_box(room, "client", mailbox_client)
                if box:
                    box[:] = [m for m in box if int(m.get("id") or 0) > after_id]
                if box:
                    if wait_s > 0 and not coalesced:
                        # 宿主并发 POST 的突发：等 ~12ms 再取，把同一批消息合并成一次响应
                        coalesced = True
                    else:
                        messages = [dict(m) for m in box]
                        cursor = int(messages[-1]["id"]) if messages else after_id
                        return {"ok": True, "code": code, "messages": messages, "cursor": cursor,
                                "expires_in": round(max(0.0, room["expires_at"] - now), 3)}
                elif time.monotonic() >= deadline:
                    return {"ok": True, "code": code, "messages": [], "cursor": after_id,
                            "expires_in": round(max(0.0, room["expires_at"] - now), 3)}
            time.sleep(0.012 if coalesced else 0.02)

    def unregister(self, raw_code, secret) -> dict:
        code = validate_code(raw_code)
        secret_text = _validate_secret(secret)
        digest = _secret_digest(secret_text)
        with self._lock:
            self.purge_expired()
            _code, room = self._room_or_404(code)
            if not hmac.compare_digest(room["secret_digest"], digest):
                raise BridgeError("secret 不匹配", 403)
            self._rooms.pop(code, None)
            return {"ok": True, "removed": code}

    def post_signal(self, raw_code, from_peer=None, to_peer=None, payload=None,
                    raw_size=None, role=None, client_id=None, secret=None) -> dict:
        if raw_size is not None and int(raw_size) > self.max_signal_bytes:
            raise BridgeError("单条信令超过 %d 字节上限" % self.max_signal_bytes, 413)
        if payload is None:
            payload = {}
        encoded = _check_signal_payload(payload)
        if len(encoded.encode("utf-8")) > self.max_signal_bytes:
            raise BridgeError("单条信令超过 %d 字节上限" % self.max_signal_bytes, 413)
        sender = _validate_peer(from_peer, "anonymous")
        role_value = str(role or "").strip().lower()
        if role_value not in ("", "host", "client"):
            raise BridgeError("role 只支持 host / client", 400)
        if not role_value and sender in ("host", "client"):
            role_value = sender
        from_role = ""
        to_role = ""
        msg_client_id = ""
        msg_to_client = ""
        receiver = _validate_peer(to_peer, "*")
        if role_value == "host":
            from_role, to_role = "host", "client"
            sender = "host"
            receiver = _validate_peer(to_peer, "client")
            if client_id is not None and str(client_id).strip() != "":
                msg_to_client = _validate_client_id(client_id)
        elif role_value == "client":
            from_role, to_role = "client", "host"
            sender = "client"
            receiver = _validate_peer(to_peer, "host")
            msg_client_id = _validate_client_id(client_id, default="default")
        now = self.now()
        with self._lock:
            self.purge_expired(now)
            code, room = self._room_or_404(raw_code)
            if from_role == "host":
                self._check_host_secret(room, secret)
            room["signals"] = [
                msg for msg in room["signals"]
                if now - float(msg.get("ts") or 0) < self.signal_ttl
            ]
            if len(room["signals"]) >= self.max_signals_per_room:
                raise BridgeError("信令队列已满，请稍后再试", 429)
            msg_id = int(room["next_signal_id"])
            room["next_signal_id"] = msg_id + 1
            message = {
                "id": msg_id,
                "from": sender,
                "to": receiver,
                "payload": payload,
                "ts": now,
                "from_role": from_role,
                "to_role": to_role,
                "client_id": msg_client_id,
                "to_client": msg_to_client,
            }
            room["signals"].append(message)
            return {
                "ok": True,
                "code": code,
                "id": msg_id,
                "queued": len(room["signals"]),
                "expires_in": round(max(0.0, room["expires_at"] - now), 3),
            }

    def get_signals(self, raw_code, peer=None, after: int = 0, from_peer=None,
                    role=None, client_id=None, secret=None) -> dict:
        try:
            after_id = int(after or 0)
        except (TypeError, ValueError):
            raise BridgeError("after 必须是整数", 400)
        if after_id < 0:
            after_id = 0
        role_value = str(role or "").strip().lower()
        if role_value not in ("", "host", "client"):
            raise BridgeError("role 只支持 host / client", 400)
        peer_name = None
        if peer is not None and str(peer).strip() != "":
            peer_name = _validate_peer(peer, "*")
        sender_name = None
        if from_peer is not None and str(from_peer).strip() != "":
            sender_name = _validate_peer(from_peer, "anonymous")
        mailbox_client = ""
        if role_value == "client":
            mailbox_client = _validate_client_id(client_id, default="default")
        now = self.now()
        with self._lock:
            self.purge_expired(now)
            code, room = self._room_or_404(raw_code)
            if role_value == "host":
                self._check_host_secret(room, secret)
            room["signals"] = [
                msg for msg in room["signals"]
                if now - float(msg.get("ts") or 0) < self.signal_ttl
            ]
            messages = []
            for msg in room["signals"]:
                if int(msg.get("id") or 0) <= after_id:
                    continue
                if role_value == "host":
                    if msg.get("from_role") == "host":
                        continue
                    if msg.get("to_role") != "host" and msg.get("to") not in ("host", "*"):
                        continue
                elif role_value == "client":
                    # 绝不回送自己发出的 Offer/Answer/ICE，也不串到别的 client_id 信箱
                    if (msg.get("from_role") == "client"
                            and msg.get("client_id") == mailbox_client):
                        continue
                    if msg.get("to_role") != "client" and msg.get("to") not in ("client", "*"):
                        continue
                    target = str(msg.get("to_client") or "")
                    if target and target != mailbox_client:
                        continue
                else:
                    if peer_name is not None and msg.get("to") not in (peer_name, "*"):
                        continue
                    if sender_name is not None and msg.get("from") != sender_name:
                        continue
                messages.append(dict(msg))
            latest_id = max([int(m.get("id") or 0) for m in room["signals"]] or [0])
            next_id = max([int(m.get("id") or 0) for m in messages] or [after_id])
            return {
                "ok": True,
                "code": code,
                "messages": messages,
                "next": next_id,
                "latest_id": latest_id,
                "expires_in": round(max(0.0, room["expires_at"] - now), 3),
            }

    def ack_signals(self, raw_code, role=None, client_id=None, up_to=None,
                    secret=None) -> dict:
        """确认并清掉某角色信箱里 <= up_to 的已处理信令（不碰别的角色/客户端）。"""
        role_value = str(role or "").strip().lower()
        if role_value not in ("host", "client"):
            raise BridgeError("role 只支持 host / client", 400)
        try:
            up_to_id = int(up_to or 0)
        except (TypeError, ValueError):
            raise BridgeError("up_to 必须是整数", 400)
        mailbox_client = _validate_client_id(client_id, default="default") \
            if role_value == "client" else ""
        now = self.now()
        with self._lock:
            self.purge_expired(now)
            code, room = self._room_or_404(raw_code)
            if role_value == "host":
                self._check_host_secret(room, secret)
            kept = []
            removed = 0
            for msg in room["signals"]:
                msg_id = int(msg.get("id") or 0)
                if msg_id <= up_to_id:
                    if role_value == "host":
                        mine = (msg.get("to_role") == "host"
                                or (msg.get("to_role") != "host"
                                    and msg.get("to") in ("host", "*")))
                    else:
                        mine = (msg.get("to_role") == "client"
                                or msg.get("to") in ("client", "*"))
                        target = str(msg.get("to_client") or "")
                        if target and target != mailbox_client:
                            mine = False
                    if mine and not (role_value == "client"
                                     and msg.get("from_role") == "client"
                                     and msg.get("client_id") == mailbox_client):
                        removed += 1
                        continue
                kept.append(msg)
            room["signals"] = kept
            latest_id = max([int(m.get("id") or 0) for m in kept] or [0])
            return {"ok": True, "code": code, "removed": removed,
                    "queued": len(kept), "latest_id": latest_id}

    def health(self) -> dict:
        self.purge_expired()
        with self._lock:
            active = len(self._rooms)
        return {
            "ok": True,
            "service": "photo-sorter-bridge",
            "version": "2.0",
            "active_rooms": active,
            "ttl_seconds": self.ttl,
            "max_signal_bytes": self.max_signal_bytes,
            "media_relay": False,
            "turn_enabled": bool(self.turn_enabled),
            "roles": ["host", "client"],
        }


class BridgeHandler(BaseHTTPRequestHandler):
    server_version = "PhotoSorterBridge/1.0"
    protocol_version = "HTTP/1.1"

    def log_message(self, fmt, *args):
        return

    @property
    def store(self) -> BridgeStore:
        return self.server.store                              # type: ignore[attr-defined]

    # ------------------------------------------------------------ 响应
    def _send_json(self, obj, code=200, extra=None):
        body = json.dumps(obj, ensure_ascii=False).encode("utf-8")
        self.send_response(code)
        self.send_header("Content-Type", "application/json; charset=utf-8")
        self.send_header("Content-Length", str(len(body)))
        self.send_header("Cache-Control", "no-store")
        self.send_header("X-Content-Type-Options", "nosniff")
        self.send_header("Access-Control-Allow-Origin", "*")
        self.send_header("Access-Control-Allow-Methods", "GET, POST, OPTIONS")
        self.send_header("Access-Control-Allow-Headers", "Content-Type, Authorization")
        self.send_header("Access-Control-Allow-Private-Network", "true")
        for key, value in (extra or {}).items():
            self.send_header(key, value)
        self.end_headers()
        if self.command != "HEAD" and body:
            try:
                self.wfile.write(body)
            except (BrokenPipeError, ConnectionResetError, ConnectionAbortedError, OSError):
                self.close_connection = True

    def _send_static(self, filename: str, ctype: str, transform=None):
        path = WEB_DIR / filename
        try:
            data = path.read_bytes()
        except OSError:
            if filename == "connect.html":
                data = FALLBACK_CONNECT_HTML.encode("utf-8")
            else:
                return self._send_json({"ok": False, "error": "静态资源不存在"}, 404)
        if transform is not None:
            data = transform(data)
        self.send_response(200)
        self.send_header("Content-Type", ctype)
        self.send_header("Content-Length", str(len(data)))
        self.send_header("Cache-Control", "no-cache")
        self.send_header("X-Content-Type-Options", "nosniff")
        self.send_header("Access-Control-Allow-Origin", "*")
        self.end_headers()
        if self.command != "HEAD":
            try:
                self.wfile.write(data)
            except (BrokenPipeError, ConnectionResetError, ConnectionAbortedError, OSError):
                self.close_connection = True

    def _bearer_secret(self, body_secret=None):
        if body_secret is not None and str(body_secret).strip() != "":
            return str(body_secret).strip()
        auth = str(self.headers.get("Authorization") or "").strip()
        if auth.lower().startswith("bearer "):
            token = auth.split(None, 1)[1].strip()
            if token:
                return token
        return None

    def _read_json(self, limit: int):
        ctype = (self.headers.get("Content-Type") or "").split(";")[0].strip().lower()
        if ctype != "application/json":
            self.close_connection = True
            raise BridgeError("Content-Type 必须是 application/json", 415)
        try:
            length = int(self.headers.get("Content-Length") or 0)
        except ValueError:
            self.close_connection = True
            raise BridgeError("Content-Length 非法", 400)
        if length <= 0:
            raise BridgeError("请求体为空", 400)
        if length > limit:
            self.close_connection = True
            # 先有上限地读掉客户端已发送的请求体再回 413：否则直接关连接时客户端可能还在写，
            # TCP RST 会把 413 响应吞掉（调用方只看到连接错误 / status=0）。最多排空 256KB。
            remaining = min(length, 256 * 1024)
            try:
                while remaining > 0:
                    chunk = self.rfile.read(min(65536, remaining))
                    if not chunk:
                        break
                    remaining -= len(chunk)
            except OSError:
                pass
            raise BridgeError("请求体过大（上限 %d 字节）" % limit, 413)
        raw = self.rfile.read(length)
        if len(raw) > limit:
            self.close_connection = True
            raise BridgeError("请求体过大（上限 %d 字节）" % limit, 413)
        try:
            data = json.loads(raw.decode("utf-8"))
        except (UnicodeDecodeError, json.JSONDecodeError):
            raise BridgeError("请求体不是合法 JSON", 400)
        if not isinstance(data, dict):
            raise BridgeError("请求体必须是 JSON 对象", 400)
        return data, len(raw)

    def _note_resolve_miss(self, client_ip) -> bool:
        """返回 True 表示该 IP 失败次数过多，应当 429（防暴力遍历配对码）。"""
        now = self.store.now()
        key = str(client_ip or "")
        lock = getattr(self.server, "miss_lock", None)
        misses = getattr(self.server, "misses", None)
        if lock is None or misses is None:
            return False
        with lock:
            stamps = [ts for ts in misses.get(key, []) if now - ts < RESOLVE_MISS_WINDOW]
            stamps.append(now)
            misses[key] = stamps
            if len(misses) > 2048:
                for old in list(misses.keys()):
                    if not misses.get(old):
                        misses.pop(old, None)
            return len(stamps) > RESOLVE_MISS_LIMIT

    def _respond(self, fn):
        try:
            fn()
        except BridgeError as exc:
            self._send_json({"ok": False, "error": str(exc)}, exc.status)
        except BrokenPipeError:
            self.close_connection = True
        except Exception:                                       # noqa: BLE001
            self.close_connection = True
            try:
                self._send_json({"ok": False, "error": "桥接服务内部错误"}, 500)
            except Exception:                                   # noqa: BLE001
                pass

    # ------------------------------------------------------------ 方法
    def do_OPTIONS(self):
        self.send_response(204)
        self.send_header("Content-Length", "0")
        self.send_header("Access-Control-Allow-Origin", "*")
        self.send_header("Access-Control-Allow-Methods", "GET, POST, OPTIONS")
        self.send_header("Access-Control-Allow-Headers", "Content-Type, Authorization")
        self.send_header("Access-Control-Allow-Private-Network", "true")
        self.send_header("Access-Control-Max-Age", "600")
        self.end_headers()

    def do_GET(self):
        return self._respond(self._handle_get)

    do_HEAD = do_GET

    def _handle_get(self):
        parsed = urllib.parse.urlsplit(self.path)
        path = parsed.path
        query = {key: values[-1] for key, values in
                 urllib.parse.parse_qs(parsed.query, keep_blank_values=True).items()}
        if path == "/bridge/health":
            return self._send_json(self.store.health())
        if path == "/bridge/resolve":
            raw_code = str(query.get("code") or "").strip()
            if not raw_code:
                raise BridgeError("缺少 code 参数", 400)
            try:
                data = self.store.resolve(raw_code)
            except BridgeError as exc:
                if exc.status == 404:
                    if self._note_resolve_miss(self.client_address[0]):
                        raise BridgeError("查询过于频繁，请稍后再试", 429)
                    raise BridgeError("配对码不存在或已过期", 404)
                raise
            return self._send_json(data)
        if path == "/bridge/signal":
            raw_code = str(query.get("code") or "").strip()
            if not raw_code:
                raise BridgeError("缺少 code 参数", 400)
            role = query.get("role")
            from_value = str(query.get("from") or "").strip().lower()
            if not role and from_value in ("host", "client"):
                role = from_value
            client_id = query.get("client_id")
            try:
                data = self.store.get_signals(
                    raw_code,
                    peer=query.get("peer") or query.get("to"),
                    after=query.get("after", 0),
                    from_peer=None if role else query.get("from"),
                    role=role,
                    client_id=client_id,
                    secret=self._bearer_secret(query.get("secret")),
                )
            except BridgeError as exc:
                if exc.status == 404:
                    if self._note_resolve_miss(self.client_address[0]):
                        raise BridgeError("查询过于频繁，请稍后再试", 429)
                    raise BridgeError("配对码不存在或已过期", 404)
                raise
            return self._send_json(data)
        if path in STATIC_FILES:
            filename, ctype = STATIC_FILES[path]
            transform = None
            if filename == "connect.html":
                host = str(self.headers.get("Host") or "").strip()
                host = re.sub(r"[^A-Za-z0-9.\-:\[\]]", "", host)
                origin = ("http://" + host) if host else "http://127.0.0.1"
                injection = ('<script>window.PS_BRIDGE_DEFAULT=%s;</script>'
                             % json.dumps(origin).replace("</", "<\\/"))

                def inject(raw: bytes, snippet=injection) -> bytes:
                    text = raw.decode("utf-8")
                    if "<!--PS_BRIDGE_DEFAULT-->" in text:
                        text = text.replace("<!--PS_BRIDGE_DEFAULT-->", snippet)
                    else:
                        text = text.replace("</head>", snippet + "\n</head>", 1)
                    return text.encode("utf-8")

                transform = inject
            return self._send_static(filename, ctype, transform)
        if path in ("/", "/index.html"):
            return self._send_json({
                "ok": True,
                "service": "photo-sorter-bridge",
                "connect": "/connect",
                "health": "/bridge/health",
            })
        return self._send_json({"ok": False, "error": "未知接口"}, 404)

    def do_POST(self):
        return self._respond(self._handle_post)

    def _handle_post(self):
        path = urllib.parse.urlsplit(self.path).path
        if path == "/bridge/register":
            body, _raw_len = self._read_json(MAX_BODY_BYTES)
            data = self.store.register(
                body.get("code"),
                body.get("candidates"),
                body.get("secret"),
                ttl=body.get("ttl"),
            )
            # 告诉电脑端「你在我这里看到的公网源 IP」（外网 IPv4 兜底候选，仅当地址是公网 IPv4 时有用）
            data = dict(data)
            data["observed_ip"] = str(self.client_address[0] or "")
            return self._send_json(data)
        if path in ("/bridge/refresh", "/bridge/heartbeat", "/bridge/keepalive"):
            body, _raw_len = self._read_json(MAX_BODY_BYTES)
            data = self.store.refresh(
                body.get("code"),
                self._bearer_secret(body.get("secret")),
                ttl=body.get("ttl"),
                candidates=body.get("candidates"),
            )
            data = dict(data)
            data["observed_ip"] = str(self.client_address[0] or "")
            return self._send_json(data)
        if path == "/bridge/unregister":
            body, _raw_len = self._read_json(MAX_BODY_BYTES)
            data = self.store.unregister(body.get("code"),
                                         self._bearer_secret(body.get("secret")))
            return self._send_json(data)
        if path == "/bridge/signal/ack":
            body, _raw_len = self._read_json(MAX_BODY_BYTES)
            data = self.store.ack_signals(
                body.get("code"),
                role=body.get("role") or body.get("from"),
                client_id=body.get("client_id"),
                up_to=body.get("up_to", body.get("after", 0)),
                secret=self._bearer_secret(body.get("secret")),
            )
            return self._send_json(data)
        if path == "/bridge/signal":
            body, raw_len = self._read_json(self.store.max_signal_bytes)
            payload = body.get("payload")
            if payload is None:
                payload = {key: value for key, value in body.items()
                           if key not in ("code", "secret", "from", "to",
                                          "from_peer", "to_peer", "role", "client_id")}
            from_value = str(body.get("from", body.get("from_peer")) or "").strip().lower()
            role = body.get("role") or (from_value if from_value in ("host", "client") else None)
            try:
                data = self.store.post_signal(
                    body.get("code"),
                    from_peer=body.get("from", body.get("from_peer")),
                    to_peer=body.get("to", body.get("to_peer")),
                    payload=payload,
                    raw_size=raw_len,
                    role=role,
                    client_id=body.get("client_id"),
                    secret=self._bearer_secret(body.get("secret")),
                )
            except BridgeError as exc:
                if exc.status == 404:
                    if self._note_resolve_miss(self.client_address[0]):
                        raise BridgeError("查询过于频繁，请稍后再试", 429)
                    raise BridgeError("配对码不存在或已过期", 404)
                raise
            return self._send_json(data)
        self.close_connection = True      # 未读请求体，禁止复用连接
        return self._send_json({"ok": False, "error": "未知接口"}, 404)

    def _method_not_allowed(self):
        self.close_connection = True
        return self._send_json({"ok": False, "error": "不支持的方法"}, 405,
                               {"Allow": "GET, POST, OPTIONS"})

    def do_PUT(self):
        return self._method_not_allowed()

    do_DELETE = do_PUT
    do_PATCH = do_PUT


def make_bridge_server(host: str = "127.0.0.1", port: int = 0,
                       store: BridgeStore | None = None,
                       clock=None) -> ThreadingHTTPServer:
    """建桥接服务（不阻塞）；测试用 port=0 拿随机端口。"""
    store = store or BridgeStore(clock=clock)
    httpd = ThreadingHTTPServer((str(host), int(port)), BridgeHandler)
    httpd.daemon_threads = True
    httpd.store = store                                      # type: ignore[attr-defined]
    httpd.miss_lock = threading.Lock()                       # type: ignore[attr-defined]
    httpd.misses = {}                                        # type: ignore[attr-defined]
    return httpd


def _start_sweeper(store: BridgeStore, stop_event: threading.Event,
                   interval: float = 30.0) -> threading.Thread:
    def loop():
        while not stop_event.wait(max(0.2, float(interval))):
            try:
                store.purge_expired()
            except Exception:                                   # noqa: BLE001
                pass
    thread = threading.Thread(target=loop, name="bridge-sweeper", daemon=True)
    thread.start()
    return thread


def _env_int(name: str, default):
    raw = os.environ.get(name)
    if raw is None or str(raw).strip() == "":
        return default
    try:
        return int(str(raw).strip())
    except (TypeError, ValueError):
        return default


def _stun_urls_from_env():
    if "BRIDGE_STUN_URLS" not in os.environ:
        return None
    raw = os.environ.get("BRIDGE_STUN_URLS", "")
    return [item.strip() for item in raw.split(",") if item.strip()]


def _csv_list(raw):
    if raw is None:
        return []
    if isinstance(raw, (list, tuple)):
        items = raw
    else:
        items = str(raw).split(",")
    return [str(item).strip() for item in items if str(item).strip()]


def main(argv=None) -> int:
    ap = argparse.ArgumentParser(description="照片筛选器 · 纯搭桥地址交换信令服务")
    ap.add_argument("--host", default=None,
                    help="监听地址（默认取 BRIDGE_HOST，否则 127.0.0.1；对外提供写 0.0.0.0）")
    ap.add_argument("--port", type=int, default=None,
                    help="监听端口（默认取 BRIDGE_PORT，否则 8799）")
    ap.add_argument("--ttl", type=int, default=None,
                    help="房间配对码默认有效期（秒，默认取 BRIDGE_TTL_SEC，否则 900）")
    ap.add_argument("--turn-urls", default=None,
                    help="可选：coturn TURN 地址（逗号分隔；默认取 BRIDGE_TURN_URLS）")
    ap.add_argument("--turn-secret", default=None,
                    help="可选：coturn REST 临时凭据共享密钥（默认取 BRIDGE_TURN_SECRET）")
    ap.add_argument("--sweep-interval", type=float, default=30.0,
                    help="后台过期清理间隔（秒）")
    args = ap.parse_args(argv)
    host = args.host if args.host is not None else (os.environ.get("BRIDGE_HOST") or "127.0.0.1")
    port = args.port if args.port is not None else _env_int("BRIDGE_PORT", 8799)
    ttl = args.ttl if args.ttl is not None else _env_int("BRIDGE_TTL_SEC", DEFAULT_TTL)
    turn_urls_raw = (args.turn_urls if args.turn_urls is not None
                     else os.environ.get("BRIDGE_TURN_URLS", ""))
    turn_secret_raw = (args.turn_secret if args.turn_secret is not None
                       else os.environ.get("BRIDGE_TURN_SECRET", ""))
    turn_urls = _csv_list(turn_urls_raw)
    turn_secret = str(turn_secret_raw or "").strip()
    store = BridgeStore(ttl=ttl, stun_urls=_stun_urls_from_env(),
                        turn_urls=turn_urls, turn_secret=turn_secret)
    try:
        httpd = make_bridge_server(host, port, store=store)
    except OSError as exc:
        print("桥接服务启动失败：端口 %s 绑定不上（%s）" % (port, exc), flush=True)
        return 1
    stop_event = threading.Event()
    _start_sweeper(store, stop_event, args.sweep_interval)
    actual_port = int(httpd.server_address[1])
    print("照片筛选器桥接服务已启动：http://%s:%d/ （纯内存、不中转媒体，TTL=%ds，TURN=%s）"
          % (host, actual_port, ttl, "on" if store.turn_enabled else "off"), flush=True)
    print("健康检查：http://%s:%d/bridge/health  手机配对引导：/connect"
          % (host, actual_port), flush=True)
    try:
        httpd.serve_forever(poll_interval=0.4)
    except KeyboardInterrupt:
        pass
    finally:
        stop_event.set()
        httpd.server_close()
        print("桥接服务已退出", flush=True)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
