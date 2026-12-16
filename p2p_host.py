# -*- coding: utf-8 -*-
"""照片筛选器 · WebRTC P2P 只读浏览宿主端（Item 83 Part 1）


职责：
  1. 纯只读策略 ReadOnlyPolicy：只放行 GET/HEAD 白名单接口
     （/api/state、/api/categories、/api/browse、/api/timeline、/api/unclassified、
      /api/favorites、/api/category、/api/targets、/api/thumb、/api/file、/api/health），
     所有 POST/PUT/DELETE/PATCH 与非白名单路径一律 403 readonly_mode；
  2. P2PSessionManager：复用 lan_access.LanAccess 的 6 位 PIN 校验与错误限流，
     DataChannel 建连后未通过 PIN 校验的请求一律 401 auth_required；
  3. 分片协议编解码：控制帧 UTF-8 JSON，二进制帧 = 4 字节大端请求号 + ≤16KB 负载
     （上限 64KB），配合 WebRTC DataChannel 的 bufferedAmount 背压流式回传；
  4. P2PProxy：把手机端只读请求代理到本机 127.0.0.1 服务（含 Range 206 分片），
     响应先发 X-P2P-Meta（base64 JSON：上游 status/headers），再流式写原始字节；
  5. P2PHost：向桥接服务器登记配对码 + host_secret、定时心跳续期、启动本机
     msedge --headless 后台页 /webrtc-host.html 承担 RTCPeerConnection + RTCDataChannel。

只使用 Python 标准库 + 仓库内 lan_access；import 本模块无副作用。
"""
from __future__ import annotations

import base64
import http.client
import http.client
import json
import os
import queue
import re
import secrets
import shutil
import struct
import subprocess
import sys
import tempfile
import threading
import time
import urllib.error
import urllib.parse
import urllib.request
from pathlib import Path

import lan_access
import public_beacon

CHUNK_SIZE = 16 * 1024                 # DataChannel 单帧负载 16 KB
MAX_CHUNK_SIZE = 64 * 1024             # 协议硬上限 64 KB
MAX_CONTROL_BYTES = 64 * 1024
MAX_PATH_LEN = 2048
MAX_TRASH_BODY_BYTES = 256 * 1024      # POST /api/trash 的 JSON 请求体上限
MAX_BACKUP_BODY_BYTES = 32 * 1024 * 1024  # POST /api/backup/upload 的二进制请求体上限（经隧道转发）
PROXY_META_HEADER = "X-P2P-Meta"
READONLY_ERROR = "readonly_mode"
TRASH_DENIED_ERROR = "readonly_mode"

# 严格只读白名单：只读浏览所需的最小接口集合（绝不包含修改/设置/PIN/回收站浏览）。
READONLY_PATHS = frozenset({
    "/api/state",
    "/api/health",
    "/api/healthz",
    "/api/categories",
    "/api/browse",
    "/api/timeline",
    "/api/unclassified",
    "/api/favorites",
    "/api/category",
    "/api/targets",
    "/api/thumb",
    "/api/thumbs",
    "/api/file",
    "/api/meta/facets",
    "/api/meta/photos",
    "/api/p2p/status",
    # Item 116：照片「ⓘ 具体信息」只读接口（双端预览/右键菜单用）
    "/api/photo/info",
})
READONLY_METHODS = frozenset({"GET", "HEAD"})
# 手机端已鉴权后额外放行的写操作白名单（仍需 PIN 解锁；其余高危险操作一律 403 readonly_mode）。
# 同时作为 server.py APK 跨源 Bearer 写闸门的唯一路由清单（单一来源）。
MOBILE_WRITE_PATHS = frozenset({
    "/api/trash",
    "/api/favorite",
    "/api/categories/add",
    "/api/classify",
    "/api/classify/batch",
    "/api/classify-batch",
    "/api/classify/progress",
    "/api/photo/rename",
    "/api/undo",
    "/api/mobile/quick-buttons",
    "/api/backup/check",
    "/api/backup/upload",
    # Item 115：手机云端相册「📥 导入照片」直投指定图库（原始字节 + query 参数）
    "/api/feed/upload",
})
# 允许携带 query 的写接口（其余写接口仍严格要求精确路径，防绕路）
_WRITE_QUERY_ALLOWED = frozenset({"/api/feed/upload"})
ALLOWED_WRITE_ROUTES = frozenset(("POST", path) for path in MOBILE_WRITE_PATHS)
ALLOWED_UPSTREAM_HEADERS = (
    "Content-Type", "Content-Length", "Content-Range", "Accept-Ranges",
    "Cache-Control", "X-PhotoSorter-Thumb", "Content-Disposition",
)
_RANGE_RE = re.compile(r"^bytes=(?:\d*-\d*)(?:,\s*\d*-\d*)*$", re.IGNORECASE)
_CLIENT_ID_RE = re.compile(r"^[\w.-]{1,64}$", re.UNICODE)
_CONTROL_WS_RE = re.compile(r"[\r\n]+")


class ProtocolError(ValueError):
    """分片协议 / 控制帧非法。"""


class ProxyDenied(Exception):
    def __init__(self, status: int, error: str, message: str = ""):
        super().__init__(message or error)
        self.status = int(status)
        self.error = str(error)
        self.message = str(message or error)


# --------------------------------------------------------------------------- 分片协议编解码
def encode_control(obj) -> str:
    """控制帧：紧凑 UTF-8 JSON 文本（DataChannel 文本消息）。"""
    if not isinstance(obj, dict):
        raise ProtocolError("控制帧必须是 JSON 对象")
    text = json.dumps(obj, ensure_ascii=False, separators=(",", ":"))
    if len(text.encode("utf-8")) > MAX_CONTROL_BYTES:
        raise ProtocolError("控制帧超过 %d 字节上限" % MAX_CONTROL_BYTES)
    return text


def decode_control(text) -> dict:
    if isinstance(text, (bytes, bytearray)):
        try:
            text = bytes(text).decode("utf-8")
        except UnicodeDecodeError:
            raise ProtocolError("控制帧不是合法 UTF-8")
    if not isinstance(text, str):
        raise ProtocolError("控制帧必须是文本")
    if len(text.encode("utf-8")) > MAX_CONTROL_BYTES:
        raise ProtocolError("控制帧超过 %d 字节上限" % MAX_CONTROL_BYTES)
    try:
        data = json.loads(text)
    except (TypeError, ValueError):
        raise ProtocolError("控制帧不是合法 JSON")
    if not isinstance(data, dict):
        raise ProtocolError("控制帧必须是 JSON 对象")
    return data


def encode_data_frame(rid, payload: bytes) -> bytes:
    """二进制分片帧：4 字节大端请求号 + 负载（≤ MAX_CHUNK_SIZE）。"""
    if isinstance(rid, bool) or isinstance(rid, float):
        raise ProtocolError("请求号非法")
    if isinstance(rid, str):
        if not rid.isdigit():
            raise ProtocolError("请求号非法")
        rid = int(rid)
    if not isinstance(rid, int):
        raise ProtocolError("请求号非法")
    rid_value = rid
    if rid_value < 0 or rid_value > 0xFFFFFFFF:
        raise ProtocolError("请求号超出 uint32 范围")
    if not isinstance(payload, (bytes, bytearray, memoryview)):
        raise ProtocolError("分片负载必须是二进制")
    raw = bytes(payload)
    if len(raw) > MAX_CHUNK_SIZE:
        raise ProtocolError("单片负载超过 %d 字节上限" % MAX_CHUNK_SIZE)
    return struct.pack(">I", rid_value) + raw


def decode_data_frame(frame) -> tuple[int, bytes]:
    if not isinstance(frame, (bytes, bytearray, memoryview)):
        raise ProtocolError("分片帧必须是二进制")
    raw = bytes(frame)
    if len(raw) < 4:
        raise ProtocolError("分片帧缺少 4 字节请求号")
    if len(raw) - 4 > MAX_CHUNK_SIZE:
        raise ProtocolError("单片负载超过 %d 字节上限" % MAX_CHUNK_SIZE)
    rid = struct.unpack(">I", raw[:4])[0]
    return int(rid), raw[4:]


def sanitize_range_header(raw):
    if raw is None:
        return None
    text = str(raw).strip()
    if not text:
        return None
    if len(text) > 128 or any(ord(ch) < 32 for ch in text):
        raise ProxyDenied(400, "bad_range", "Range 请求头非法")
    if not _RANGE_RE.fullmatch(text):
        raise ProxyDenied(400, "bad_range", "Range 请求头格式非法")
    return text


def _validate_client_id(raw) -> str:
    text = str(raw or "").strip()
    if not text or not _CLIENT_ID_RE.fullmatch(text):
        raise ProxyDenied(400, "bad_client_id", "client_id 非法")
    return text


# --------------------------------------------------------------------------- 严格只读策略
class ReadOnlyPolicy:
    """只读白名单 + 唯一放行的 POST /api/trash（移入回收站）。

    非 GET/HEAD 或非白名单 GET 一律 403 readonly_mode；POST /api/trash 必须
    经 PIN 解锁后由代理带合法 JSON 与同源头转发，其它任何写操作仍严格拒绝。
    """

    def __init__(self, allowed_paths=None, allowed_methods=None,
                 allowed_writes=None):
        self.allowed_paths = frozenset(allowed_paths or READONLY_PATHS)
        self.allowed_methods = frozenset(allowed_methods or READONLY_METHODS)
        self.allowed_writes = frozenset(allowed_writes or ALLOWED_WRITE_ROUTES)

    @staticmethod
    def _readonly_denied(method, path):
        return ProxyDenied(
            403, READONLY_ERROR,
            "P2P 受限模式：已拒绝 %s %s（只允许浏览/下载与已授权的手机整理操作）"
            % (str(method or "").upper()[:12], str(path or "")[:120]))

    def normalize_path(self, raw_path, allowed_paths=None, method="GET") -> str:
        allowed = self.allowed_paths if allowed_paths is None else allowed_paths
        if not isinstance(raw_path, str):
            raise self._readonly_denied(method, raw_path)
        text = raw_path.strip()
        if not text or len(text) > MAX_PATH_LEN:
            raise self._readonly_denied(method, text)
        if any(ord(ch) < 32 or ch == "\x7f" for ch in text):
            raise self._readonly_denied(method, text)
        if "\\" in text or "#" in text:
            raise self._readonly_denied(method, text)
        try:
            parsed = urllib.parse.urlsplit(text)
        except ValueError:
            raise self._readonly_denied(method, text)
        if parsed.scheme or parsed.netloc:
            raise self._readonly_denied(method, text)
        path = parsed.path
        if not path.startswith("/") or path.startswith("//"):
            raise self._readonly_denied(method, text)
        # 拒绝任何百分号编码、点段与重复斜杠绕路（例如 /api/%2e%2e/trash）
        if "%" in path or ".." in path.split("/") or "//" in path:
            raise self._readonly_denied(method, text)
        if path not in allowed:
            raise self._readonly_denied(method, text)
        if parsed.query:
            return urllib.parse.urlunsplit(("", "", path, parsed.query, ""))
        return path

    def check(self, method, raw_path, headers=None) -> tuple[str, str | None]:
        method_text = str(method or "GET").strip().upper()
        if method_text in self.allowed_methods:
            target = self.normalize_path(raw_path, method=method_text)
            range_value = None
            if isinstance(headers, dict):
                for key, value in headers.items():
                    if str(key).strip().lower() == "range":
                        range_value = sanitize_range_header(value)
            return target, range_value
        allowed_write_paths = {path for (m, path) in self.allowed_writes if m == method_text}
        wanted = str(raw_path or "").strip()
        base_path = wanted.split("?", 1)[0]
        if base_path in allowed_write_paths and (base_path in _WRITE_QUERY_ALLOWED
                                                 or wanted == base_path):
            target = self.normalize_path(raw_path, allowed_paths=allowed_write_paths,
                                         method=method_text)
            if base_path not in _WRITE_QUERY_ALLOWED and target != base_path:
                raise self._readonly_denied(method_text, raw_path)
            return target, None
        raise self._readonly_denied(method_text, raw_path)


def readonly_check(method, raw_path, headers=None) -> tuple[str, str | None]:
    """模块级路由边界校验（供测试与代理复用）。"""
    return ReadOnlyPolicy().check(method, raw_path, headers)


def validate_trash_body(raw_body) -> bytes:
    """校验 POST /api/trash 请求体：合法 JSON 对象且 ids 为非空字符串数组。"""
    if isinstance(raw_body, str):
        raw = raw_body.encode("utf-8")
    elif isinstance(raw_body, (bytes, bytearray)):
        raw = bytes(raw_body)
    elif raw_body is None:
        raw = b""
    else:
        raise ProxyDenied(400, "bad_request", "POST /api/trash 请求体必须是 JSON")
    if not raw or len(raw) > MAX_TRASH_BODY_BYTES:
        raise ProxyDenied(400, "bad_request", "POST /api/trash 请求体为空或过大")
    try:
        data = json.loads(raw.decode("utf-8"))
    except (UnicodeDecodeError, ValueError):
        raise ProxyDenied(400, "bad_request", "POST /api/trash 请求体不是合法 JSON")
    if not isinstance(data, dict):
        raise ProxyDenied(400, "bad_request", "POST /api/trash 请求体必须是 JSON 对象")
    ids = data.get("ids")
    if (not isinstance(ids, list) or not ids or len(ids) > 200
            or not all(isinstance(item, str) and item.strip() for item in ids)):
        raise ProxyDenied(400, "bad_request", "POST /api/trash 需要非空的 ids 字符串数组")
    return json.dumps({"ids": [item.strip() for item in ids]},
                      ensure_ascii=False, separators=(",", ":")).encode("utf-8")


_UPLOAD_FORWARD_HEADER_NAMES = (
    "X-PS-Sha256", "X-PS-Filename", "X-PS-Source", "X-PS-Device", "X-PS-Mtime",
)


def _upload_forward_headers(headers) -> dict:
    """备份上传经代理转发给本机 server.py 时保留 Content-Type 与 X-PS-* 元数据头。"""
    out = {"Content-Type": "application/octet-stream"}
    if not isinstance(headers, dict):
        return out
    lowered = {}
    for key, value in headers.items():
        if value is None:
            continue
        lowered[str(key).strip().lower()] = str(value).strip()
    ctype = lowered.get("content-type")
    if ctype:
        out["Content-Type"] = ctype.replace("\r", "").replace("\n", "")
    for name in _UPLOAD_FORWARD_HEADER_NAMES:
        val = lowered.get(name.lower())
        if not val:
            continue
        val = val.replace("\r", " ").replace("\n", " ")
        try:
            val.encode("latin-1")
        except UnicodeEncodeError:
            val = urllib.parse.quote(val, safe="")
        out[name] = val
    return out


def _target_base_path(target) -> str:
    """取白名单目标路径的路径部分（忽略 query），用于 upload 二进制判定等精确比较。"""
    return str(target or "").split("?", 1)[0]


def validate_write_body(target, raw_body) -> bytes:
    """校验手机端白名单 POST 写接口的请求体（统一 JSON 对象 + 体积上限）。

    - `/api/trash` 继续走更严格的 validate_trash_body（ids 非空字符串数组）；
    - `/api/undo` 允许空请求体（服务端按 {} 处理）；
    - 其余白名单写接口必须是合法 JSON 对象（语义校验仍由本机 server.py 负责）。
    - `/api/feed/upload?name=…&target=…` 允许白名单 query，按 base path 识别为二进制上传。
    """
    target = str(target or "")
    base_path = _target_base_path(target)
    if base_path == "/api/trash":
        return validate_trash_body(raw_body)
    if base_path in ("/api/backup/upload", "/api/feed/upload"):
        # 备份上传 / 导入照片都是原始字节（或 multipart）：原样透传（边界/字段/哈希由 server.py 严格校验）
        if isinstance(raw_body, str):
            raw = raw_body.encode("utf-8")
        elif isinstance(raw_body, (bytes, bytearray)):
            raw = bytes(raw_body)
        elif raw_body is None:
            raw = b""
        else:
            raise ProxyDenied(400, "bad_request", "POST %s 请求体必须是二进制" % target)
        if not raw:
            raise ProxyDenied(400, "bad_request", "POST %s 请求体为空" % target)
        if len(raw) > MAX_BACKUP_BODY_BYTES:
            raise ProxyDenied(413, "bad_request", "POST %s 请求体过大" % target)
        return raw
    if isinstance(raw_body, str):
        raw = raw_body.encode("utf-8")
    elif isinstance(raw_body, (bytes, bytearray)):
        raw = bytes(raw_body)
    elif raw_body is None:
        raw = b""
    else:
        raise ProxyDenied(400, "bad_request", "POST %s 请求体必须是 JSON" % target)
    if len(raw) > MAX_TRASH_BODY_BYTES:
        raise ProxyDenied(413, "bad_request", "POST %s 请求体过大" % target)
    if not raw:
        if target == "/api/undo":
            return b""
        raise ProxyDenied(400, "bad_request", "POST %s 缺少 JSON 请求体" % target)
    try:
        data = json.loads(raw.decode("utf-8"))
    except (UnicodeDecodeError, ValueError):
        raise ProxyDenied(400, "bad_request", "POST %s 请求体不是合法 JSON" % target)
    if not isinstance(data, dict):
        raise ProxyDenied(400, "bad_request", "POST %s 请求体必须是 JSON 对象" % target)
    return json.dumps(data, ensure_ascii=False, separators=(",", ":")).encode("utf-8")


# --------------------------------------------------------------------------- PIN 会话管理
class P2PSessionManager:
    """DataChannel 会话 PIN 鉴权：复用 lan_access 的 6 位 PIN 校验与错误限流。

    限流 key 固定为 "p2p"（不按手机端自报 client_id 分开），避免攻击者每次换
    client_id 就绕过错误次数限制；校验失败的统一提示与 lan_access 保持一致。
    """

    def __init__(self, lan=None, pin=None, *, clock=None):
        if lan is None:
            pin_value = str(pin) if pin is not None else lan_access.generate_pin()
            lan = lan_access.LanAccess(enabled=False, pin=pin_value,
                                       loopback_trusted=False, clock=clock)
        self.lan = lan
        self.pin = lan.pin
        self.clock = clock or getattr(lan, "clock", time.time)
        self._lock = threading.RLock()
        self._authed: dict[str, dict] = {}

    def set_pin(self, pin) -> str:
        """修改 P2P 通道 PIN 并立即生效：同步底层 LanAccess、清空已鉴权 DataChannel 会话。"""
        text = str(pin if pin is not None else "").strip()
        if self.lan is not None:
            # 与主 LAN 共用同一 LanAccess 时重复设置同值不会再次轮换 secret
            self.lan.set_pin(text)
        elif not lan_access.PIN_RE.match(text):
            raise ValueError("PIN 必须是 6 位数字")
        self.pin = text
        with self._lock:
            self._authed.clear()
        return self.pin

    def authenticate(self, client_id, pin) -> dict:
        try:
            cid = _validate_client_id(client_id)
        except ProxyDenied as exc:
            return {"ok": False, "status": exc.status, "error": exc.error,
                    "remaining": 0}
        ok, info = self.lan.authenticate(pin, "p2p")
        if ok:
            with self._lock:
                self._authed[cid] = {
                    "token": info.get("token", ""),
                    "authed_at": float(self.clock()),
                }
                if len(self._authed) > 128:
                    oldest = sorted(self._authed.items(),
                                    key=lambda pair: pair[1].get("authed_at", 0))
                    for key, _info in oldest[:len(self._authed) - 128]:
                        self._authed.pop(key, None)
            return {
                "ok": True,
                "status": 200,
                "client_id": cid,
                "expires_in": info.get("expires_in"),
                "token": info.get("token", ""),
            }
        result = {
            "ok": False,
            "status": int(info.get("status", 401)),
            "error": info.get("error", "PIN 不正确"),
            "remaining": int(info.get("remaining", 0)),
        }
        if info.get("retry_after"):
            result["retry_after"] = int(info["retry_after"])
        return result

    def is_authed(self, client_id) -> bool:
        cid = str(client_id or "").strip()
        if not cid:
            return False
        with self._lock:
            return cid in self._authed

    def revoke(self, client_id) -> None:
        with self._lock:
            self._authed.pop(str(client_id or ""), None)

    def authed_ids(self) -> list[str]:
        with self._lock:
            return sorted(self._authed.keys())

    def count_authed(self) -> int:
        with self._lock:
            return len(self._authed)


# --------------------------------------------------------------------------- 本机只读代理
class P2PProxy:
    """把已鉴权请求代理到本机 127.0.0.1 服务；只放行只读浏览 + 手机整理写白名单。"""

    def __init__(self, sessions: P2PSessionManager, upstream_port: int,
                 *, upstream_host: str = "127.0.0.1", timeout: float = 30.0,
                 policy: ReadOnlyPolicy | None = None):
        self.sessions = sessions
        self.upstream_host = str(upstream_host)
        self.upstream_port = int(upstream_port)
        self.timeout = float(timeout)
        self.policy = policy or ReadOnlyPolicy()

    def check_access(self, client_id, method, raw_path, headers=None):
        """返回 (target, range_header)；未鉴权 401 auth_required，违规 403 readonly_mode。"""
        cid = str(client_id or "").strip()
        if not self.sessions.is_authed(cid):
            raise ProxyDenied(401, "auth_required", "需要先通过 6 位 PIN 校验")
        return self.policy.check(method, raw_path, headers)

    @staticmethod
    def _denied_body(status: int, error: str, message: str = "") -> bytes:
        payload = {"ok": False, "error": error}
        if error == READONLY_ERROR:
            payload["message"] = message or "P2P 受限模式：已拒绝该操作（仅允许浏览/下载与已授权的手机整理操作）"
        elif message:
            payload["message"] = message
        return json.dumps(payload, ensure_ascii=False).encode("utf-8")

    @staticmethod
    def _meta_b64(meta: dict) -> str:
        raw = json.dumps(meta, ensure_ascii=False, separators=(",", ":")).encode("utf-8")
        return base64.b64encode(raw).decode("ascii")

    def _write_denied(self, handler, status: int, error: str, message: str = ""):
        body = self._denied_body(status, error, message)
        meta = {
            "status": int(status),
            "headers": {
                "Content-Type": "application/json; charset=utf-8",
                "Content-Length": str(len(body)),
            },
            "denied": True,
            "error": error,
        }
        handler.send_response(200)
        handler.send_header("Content-Type", "application/octet-stream")
        handler.send_header(PROXY_META_HEADER, self._meta_b64(meta))
        handler.send_header("Cache-Control", "no-store")
        handler.send_header("Content-Length", str(len(body)))
        handler.send_header("X-Content-Type-Options", "nosniff")
        handler.end_headers()
        try:
            handler.wfile.write(body)
        except (BrokenPipeError, ConnectionResetError, ConnectionAbortedError, OSError):
            handler.close_connection = True

    def _decode_proxy_body(self, request: dict, method: str, target: str) -> bytes | None:
        """从 webrtc-host 请求里解出 body_b64；仅白名单 POST 写接口允许携带请求体。"""
        raw_b64 = request.get("body_b64")
        if method != "POST":
            if raw_b64:
                raise ProxyDenied(400, "bad_request", "GET/HEAD 请求不允许携带请求体")
            return None
        if raw_b64 is None or raw_b64 == "":
            raw = b""
        elif not isinstance(raw_b64, str):
            raise ProxyDenied(400, "bad_request", "POST %s 请求体编码非法" % target)
        else:
            try:
                raw = base64.b64decode(raw_b64, validate=True)
            except (ValueError, TypeError, base64.binascii.Error):
                raise ProxyDenied(400, "bad_request", "POST %s 请求体编码非法" % target)
        limit = (MAX_BACKUP_BODY_BYTES
                 if _target_base_path(target) in ("/api/backup/upload", "/api/feed/upload")
                 else MAX_TRASH_BODY_BYTES)
        if len(raw) > limit:
            raise ProxyDenied(413, "bad_request", "POST %s 请求体过大" % target)
        return validate_write_body(target, raw)

    def fetch_bytes(self, client_id, method, raw_path, headers=None,
                    body=None) -> tuple[int, dict, bytes]:
        """非流式代理（测试/小响应使用），返回 (上游 status, headers, body)。"""
        method_text = str(method or "GET").strip().upper()
        target, range_value = self.check_access(client_id, method_text, raw_path, headers)
        req_headers = {"Cache-Control": "no-store"}
        body_bytes = None
        if range_value:
            req_headers["Range"] = range_value
        if method_text == "POST":
            body_bytes = validate_write_body(target, body)
            req_headers.update({
                "Content-Type": "application/json; charset=utf-8",
                "X-PhotoSorter": "1",
                "Origin": "http://%s:%d" % (self.upstream_host, self.upstream_port),
            })
            if _target_base_path(target) in ("/api/backup/upload", "/api/feed/upload"):
                extra = _upload_forward_headers(headers)
                req_headers.update(extra)
        conn = http.client.HTTPConnection(self.upstream_host, self.upstream_port,
                                          timeout=self.timeout)
        try:
            conn.request(method_text, target, body=body_bytes, headers=req_headers)
            resp = conn.getresponse()
            out_headers = {}
            for key in ALLOWED_UPSTREAM_HEADERS:
                value = resp.getheader(key)
                if value is not None:
                    out_headers[key] = value
            return int(resp.status), out_headers, resp.read()
        finally:
            conn.close()

    def serve_proxy(self, handler, body) -> None:
        """处理本机 webrtc-host 页 POST /api/p2p/proxy：始终回 HTTP 200 + X-P2P-Meta。"""
        request = body if isinstance(body, dict) else {}
        client_id = str(request.get("client_id") or "").strip()
        method = str(request.get("method") or "GET").strip().upper()
        raw_path = request.get("path")
        headers = request.get("headers") if isinstance(request.get("headers"), dict) else {}
        try:
            target, range_value = self.check_access(client_id, method, raw_path, headers)
            body_bytes = self._decode_proxy_body(request, method, target)
        except ProxyDenied as exc:
            return self._write_denied(handler, exc.status, exc.error, exc.message)

        conn = None
        started = False
        try:
            conn = http.client.HTTPConnection(self.upstream_host, self.upstream_port,
                                              timeout=self.timeout)
            req_headers = {"Cache-Control": "no-store"}
            if range_value:
                req_headers["Range"] = range_value
            if method == "POST":
                req_headers.update({
                    "Content-Type": "application/json; charset=utf-8",
                    "Content-Length": str(len(body_bytes or b"")),
                    "X-PhotoSorter": "1",
                    "Origin": "http://%s:%d" % (self.upstream_host, self.upstream_port),
                })
                if _target_base_path(target) in ("/api/backup/upload", "/api/feed/upload"):
                    req_headers.update(_upload_forward_headers(headers))
            conn.request(method, target, body=body_bytes, headers=req_headers)
            resp = conn.getresponse()
            upstream_headers = {}
            for key in ALLOWED_UPSTREAM_HEADERS:
                value = resp.getheader(key)
                if value is not None:
                    upstream_headers[key] = value
            meta = {
                "status": int(resp.status),
                "headers": upstream_headers,
                "denied": False,
            }
            local_len = upstream_headers.get("Content-Length")
            handler.send_response(200)
            handler.send_header("Content-Type", "application/octet-stream")
            handler.send_header(PROXY_META_HEADER, self._meta_b64(meta))
            handler.send_header("Cache-Control", "no-store")
            handler.send_header("X-Content-Type-Options", "nosniff")
            if method == "HEAD":
                handler.send_header("Content-Length", "0")
            elif local_len is not None:
                try:
                    handler.send_header("Content-Length", str(int(local_len)))
                except (TypeError, ValueError):
                    handler.close_connection = True
            else:
                handler.close_connection = True
            handler.end_headers()
            started = True
            if method == "HEAD":
                return
            while True:
                chunk = resp.read(64 * 1024)
                if not chunk:
                    break
                try:
                    handler.wfile.write(chunk)
                except (BrokenPipeError, ConnectionResetError, ConnectionAbortedError, OSError):
                    handler.close_connection = True
                    break
            try:
                if not resp.isclosed():
                    resp.close()
            except Exception:                                   # noqa: BLE001
                pass
        except ProxyDenied as exc:
            if not started:
                self._write_denied(handler, exc.status, exc.error, exc.message)
        except (OSError, http.client.HTTPException, ValueError) as exc:
            if not started:
                self._write_denied(handler, 502, "upstream_unreachable",
                                   "本机服务不可达：%s" % exc)
            else:
                handler.close_connection = True
        finally:
            if conn is not None:
                try:
                    conn.close()
                except Exception:                               # noqa: BLE001
                    pass


# --------------------------------------------------------------------------- 浏览器宿主页
def find_edge(explicit=None) -> str:
    candidates = []
    if explicit:
        candidates.append(str(explicit))
    env_path = str(os.environ.get("P2P_EDGE_PATH") or "").strip()
    if env_path:
        candidates.append(env_path)
    found = shutil.which("msedge")
    if found:
        candidates.append(found)
    if os.name == "nt":
        for base in (os.environ.get("ProgramFiles(x86)"),
                     os.environ.get("ProgramFiles"),
                     os.environ.get("LOCALAPPDATA")):
            if not base:
                continue
            candidates.append(str(Path(base) / "Microsoft" / "Edge" / "Application" / "msedge.exe"))
    for item in candidates:
        if item and Path(item).is_file():
            return str(item)
    return ""


def _kill_process_tree(proc) -> None:
    if proc is None:
        return
    if os.name == "nt":
        try:
            subprocess.run(
                ["taskkill", "/PID", str(proc.pid), "/T", "/F"],
                stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
                timeout=10, creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0))
        except Exception:                                       # noqa: BLE001
            pass
    if proc.poll() is None:
        try:
            proc.terminate()
            proc.wait(timeout=3)
        except Exception:                                       # noqa: BLE001
            try:
                proc.kill()
                proc.wait(timeout=3)
            except Exception:                                   # noqa: BLE001
                pass


def _no_proxy_opener():
    return urllib.request.build_opener(urllib.request.ProxyHandler({}))


def _http_json(method: str, url: str, payload=None, headers=None, timeout: float = 3.0):
    req_headers = {"Cache-Control": "no-store"}
    req_headers.update(headers or {})
    data = None
    if payload is not None:
        data = json.dumps(payload, ensure_ascii=False).encode("utf-8")
        req_headers.setdefault("Content-Type", "application/json")
    req = urllib.request.Request(url, data=data, headers=req_headers, method=method)
    try:
        with _no_proxy_opener().open(req, timeout=timeout) as resp:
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


class P2PHost:
    """PC 端 WebRTC 只读浏览宿主：注册搭桥 + 心跳 + 无窗 Edge 宿主页 + 只读代理。"""

    def __init__(self, upstream_port: int, bridge_url: str = "", *, pin=None,
                 lan=None, app_home=None, edge_path: str = "", ttl: int = 900,
                 heartbeat_interval: float | None = None, candidates=None,
                 clock=None, log=None, launch_browser: bool = True,
                 host_page_url: str | None = None, proxy_timeout: float = 30.0,
                 default_ttl: int = 900, pair_code=None, host_secret=None,
                 identity=None):
        self.upstream_port = int(upstream_port)
        if self.upstream_port <= 0:
            raise ValueError("upstream_port 必须是有效端口")
        self.bridge_url = str(bridge_url or "").strip().rstrip("/")
        # Item 115：默认免费公共信标（ntfy.sh）——配置的是公开信标地址，宿主内部走
        # 127.0.0.1 兼容代理（/bridge/* ⇄ ntfy 话题），宿主页与 UDP 隧道无感复用。
        self.is_public_beacon = public_beacon.is_beacon_url(self.bridge_url)
        self.public_bridge_url = self.bridge_url if self.is_public_beacon else ""
        self._beacon_proxy = None
        self._beacon_http_url = ""
        self.app_home = Path(app_home) if app_home else None
        self.edge_path = str(edge_path or "")
        self.ttl = max(1, int(ttl or default_ttl))
        self.heartbeat_interval = float(heartbeat_interval) if heartbeat_interval and float(heartbeat_interval) > 0 else None
        self.candidates = list(candidates) if candidates is not None else None
        self.public_ipv4 = ""              # bridge 看到的公网源 IPv4（外网直连兜底候选，排在 IPv6 之后）
        self.clock = clock or time.time
        self.log = log or (lambda _m: None)
        self.launch_browser = bool(launch_browser)
        self.host_page_url = host_page_url
        self.sessions = P2PSessionManager(lan=lan, pin=pin, clock=self.clock)
        self.policy = ReadOnlyPolicy()
        self.proxy = P2PProxy(self.sessions, self.upstream_port,
                              timeout=proxy_timeout, policy=self.policy)
        self._lock = threading.RLock()
        self._stop_event = threading.Event()
        self._heartbeat_thread: threading.Thread | None = None
        self._browser_lock = threading.RLock()
        self._edge_proc = None
        self._edge_profile: str | None = None
        self._edge_url = ""
        self._channels: set[str] = set()
        self._host_page_ready = False
        self._host_page_ready_at = 0.0
        self.enabled = False
        self.registered = False
        # 持久身份（可选）：配对码 / host_secret 跨重启保持不变；不传则退回每次随机（旧行为）
        self.identity = identity
        initial_code = pair_code
        initial_secret = host_secret
        if identity is not None:
            if not initial_code:
                initial_code = getattr(identity, "pair_code", "")
            if not initial_secret:
                initial_secret = getattr(identity, "host_secret", "")
        self.code = lan_access.normalize_pair_code(initial_code)
        self.host_secret = str(initial_secret or "").strip().lower()
        self.ice_servers: list = []
        self.registered_at = 0.0
        self.expires_at = 0.0
        self.bridge_reachable = False
        self.last_error = ""
        self.udp_tunnel = None            # Item 90：原生加密 UDP 穿透宿主（懒加载 udp_tunnel 模块）

    # ------------------------------------------------------------ 桥接地址 / 公共信标代理
    def _ensure_bridge_http_url(self) -> str:
        """宿主内部使用的 /bridge HTTP 基址：公共信标时为本机只读兼容代理地址。"""
        if not self.is_public_beacon:
            return self.bridge_url
        with self._lock:
            if self._beacon_proxy is None:
                proxy = public_beacon.BeaconBridgeProxy(self.bridge_url)
                url = proxy.start()
                self._beacon_proxy = proxy
                self._beacon_http_url = url
                self.log("公共免费信标通道已就绪：%s（本机代理 %s）"
                         % (self.bridge_url, url))
            return self._beacon_http_url

    def stop_public_beacon_proxy(self) -> None:
        proxy = self._beacon_proxy
        self._beacon_proxy = None
        self._beacon_http_url = ""
        if proxy is not None:
            try:
                proxy.stop()
            except Exception:                                   # noqa: BLE001
                pass

    # ------------------------------------------------------------ 桥接登记 / 心跳
    def _resolve_candidates(self) -> list[str]:
        if self.candidates is not None:
            return list(self.candidates)
        urls = []
        if getattr(self.sessions.lan, "enabled", False):
            urls = [item.get("url") for item in getattr(self.sessions.lan, "addresses", [])
                    if item.get("url")]
        if not urls:
            try:
                urls = [item["url"] for item in
                        lan_access.detect_local_addresses(self.upstream_port)
                        if item.get("url")]
            except Exception:                                   # noqa: BLE001
                urls = []
        # 外网 IPv4 兜底候选（仅当 bridge 观察到本机是公网 IPv4 时；顺序排在 IPv6 之后）
        with self._lock:
            public_ip = self.public_ipv4
        if public_ip:
            public_url = lan_access.format_direct_url(public_ip, self.upstream_port)
            if not public_url.endswith("/"):
                public_url += "/"
            if public_url not in urls:
                urls.append(public_url)
        if not urls:
            urls = ["http://127.0.0.1:%d/" % self.upstream_port]
        return urls

    def _random_code(self, exclude="") -> str:
        """生成 20 位高熵长配对码（Item 112；旧版为 6 位数字码）。"""
        exclude = lan_access.normalize_pair_code(exclude)
        for _ in range(100):
            candidate = lan_access.generate_pair_code()
            if candidate != exclude:
                return candidate
        return lan_access.generate_pair_code()

    def _persist_identity(self) -> None:
        """把当前配对码 + host_secret 写回持久身份（没有 identity 时是空操作）。"""
        if self.identity is None:
            return
        try:
            self.identity.update(pair_code=self.code, host_secret=self.host_secret)
        except Exception as exc:                                # noqa: BLE001
            with self._lock:
                self.last_error = "持久化配对码失败：%s" % exc

    def register(self, code=None) -> dict:
        """登记到桥接服务：优先用当前（持久化的）配对码 + host_secret（同码同 secret 会续期）。

        只有 409（该码被别的 secret 占着）才换一个随机新码重试，成功后再落盘持久化。
        """
        if not self.bridge_url:
            raise RuntimeError("未配置桥接服务地址（--bridge-url 或 PHOTO_SORTER_BRIDGE_URL）")
        candidates = self._resolve_candidates()
        with self._lock:
            secret = self.host_secret or secrets.token_hex(16)
            preferred = lan_access.normalize_pair_code(code) if code \
                else lan_access.normalize_pair_code(self.code)
        last_error = "登记失败"
        for attempt in range(6):
            current_code = preferred if (attempt == 0 and preferred) \
                else self._random_code(exclude=preferred)
            payload = {
                "code": current_code,
                "candidates": candidates,
                "secret": secret,
                "ttl": self.ttl,
            }
            try:
                base_http = self._ensure_bridge_http_url()
                status, data = _http_json("POST", base_http + "/bridge/register",
                                          payload, timeout=3.0)
            except Exception as exc:                            # noqa: BLE001
                self.bridge_reachable = False
                last_error = "%s: %s" % (type(exc).__name__, exc)
                break
            if status == 200 and data.get("ok"):
                now = float(self.clock())
                with self._lock:
                    self.code = lan_access.normalize_pair_code(data.get("code") or current_code)
                    self.host_secret = str(data.get("host_secret") or secret).lower()
                    self.registered = True
                    self.registered_at = now
                    self.expires_at = now + float(data.get("expires_in") or self.ttl)
                    if "ice_servers" in data:
                        self.ice_servers = list(data.get("ice_servers") or [])
                    observed = str(data.get("observed_ip") or "").strip()
                    self.public_ipv4 = (observed if lan_access.classify_public_ipv4(observed) == "public_ipv4" else "")
                    self.bridge_reachable = True
                    self.last_error = ""
                self._persist_identity()
                self.log("P2P 桥接已登记：配对码 %s（%s）" % (self.code, self.bridge_url))
                return {"ok": True, "code": self.code,
                        "expires_in": data.get("expires_in"),
                        "host_secret": self.host_secret,
                        "ice_servers": list(self.ice_servers or [])}
            last_error = str(data.get("error") or ("HTTP %s" % status))
            if status != 409:
                break
        with self._lock:
            self.registered = False
            self.bridge_reachable = False
            self.last_error = "登记桥接失败：%s" % last_error
        raise RuntimeError(self.last_error)

    def reset_code(self) -> dict:
        """手动重置配对码：注销旧房间、换一个新码并落盘，随后用同一个 host_secret 立即重新登记。"""
        with self._lock:
            old = self.code
            old_secret = self.host_secret
            new_code = self._random_code(exclude=old)
            self.code = new_code
            self.registered = False
        if self.bridge_url and old and old_secret:
            try:
                base_http = self._ensure_bridge_http_url()
                _http_json("POST", base_http + "/bridge/unregister",
                           {"code": old}, headers={"Authorization": "Bearer " + old_secret},
                           timeout=3.0)
            except Exception:                                   # noqa: BLE001
                pass
        self._persist_identity()
        if self.bridge_url:
            try:
                self.register(code=new_code)
            except Exception as exc:                            # noqa: BLE001
                with self._lock:
                    self.last_error = "重置配对码后重新登记失败：%s" % exc
        return self.status_payload()

    def refresh(self) -> dict:
        if not self.code or not self.host_secret:
            return self.register()
        try:
            base_http = self._ensure_bridge_http_url()
            status, data = _http_json(
                "POST", base_http + "/bridge/refresh",
                {"code": self.code, "ttl": self.ttl, "candidates": self._resolve_candidates()},
                headers={"Authorization": "Bearer " + self.host_secret},
                timeout=3.0)
        except Exception as exc:                                # noqa: BLE001
            with self._lock:
                self.bridge_reachable = False
                self.last_error = "桥接心跳失败：%s: %s" % (type(exc).__name__, exc)
            return {"ok": False, "error": self.last_error}
        if status == 200 and data.get("ok"):
            now = float(self.clock())
            with self._lock:
                self.registered = True
                self.bridge_reachable = True
                self.expires_at = now + float(data.get("expires_in") or self.ttl)
                if "ice_servers" in data:
                    self.ice_servers = list(data.get("ice_servers") or [])
                observed = str(data.get("observed_ip") or "").strip()
                self.public_ipv4 = (observed if lan_access.classify_public_ipv4(observed) == "public_ipv4" else "")
                self.last_error = ""
            return {"ok": True, "expires_in": data.get("expires_in"),
                    "ice_servers": list(self.ice_servers or [])}
        with self._lock:
            self.bridge_reachable = False
            self.registered = False
            self.last_error = "桥接续期失败：%s" % (data.get("error") or ("HTTP %s" % status))
        # 房间过期/被清：用同一配对码 + 同一 host_secret 重新登记（同码续期，不再换码）
        if status in (403, 404):
            try:
                return self.register()
            except Exception as exc:                            # noqa: BLE001
                return {"ok": False, "error": str(exc)}
        return {"ok": False, "error": self.last_error}

    # ------------------------------------------------------------ 中转 keep-alive 连接池
    # 之前每条 relay 消息都新建 TCP 连接（RTT ~160ms 握手白等）；保持长连接后 128KB 分片只花上传时间。
    def _relay_http_json(self, method: str, path: str, payload=None, timeout: float = 15.0):
        if not hasattr(self, "_relay_pool"):
            self._relay_pool = queue.LifoQueue(maxsize=8)
            self._bridge_host = ""
            self._bridge_port = 0
            try:
                parsed = urllib.parse.urlsplit(self.bridge_url)
                if parsed.scheme == "http" and parsed.hostname:
                    self._bridge_host = parsed.hostname
                    self._bridge_port = int(parsed.port or 80)
            except ValueError:
                pass
        with self._lock:
            code = self.code
            secret = self.host_secret
            host = self._bridge_host
            port = self._bridge_port
        if not (code and secret and host and port):
            return 0, {"ok": False, "error": "bridge_not_ready"}
        headers = {"Cache-Control": "no-store", "Authorization": "Bearer " + secret}
        body = None
        if payload is not None:
            body = json.dumps(payload, ensure_ascii=False).encode("utf-8")
            headers["Content-Type"] = "application/json"
        last_err = None
        for attempt in (0, 1):
            conn = None
            fresh = False
            try:
                conn = self._relay_pool.get_nowait()
            except queue.Empty:
                conn = http.client.HTTPConnection(host, port, timeout=timeout)
                fresh = True
            try:
                conn.request(method, path, body=body, headers=headers)
                resp = conn.getresponse()
                raw = resp.read() or b"{}"
                status = int(resp.status)
                if resp.will_close:
                    try:
                        conn.close()
                    except Exception:                           # noqa: BLE001
                        pass
                    conn = None
                if conn is not None:
                    try:
                        self._relay_pool.put_nowait(conn)
                    except queue.Full:
                        try:
                            conn.close()
                        except Exception:                       # noqa: BLE001
                            pass
                try:
                    data = json.loads(raw.decode("utf-8", "replace"))
                except ValueError:
                    data = {"ok": False, "error": "桥接服务返回的不是 JSON"}
                return status, data if isinstance(data, dict) else {}
            except Exception as exc:                            # noqa: BLE001
                last_err = exc
                try:
                    if conn is not None:
                        conn.close()
                except Exception:                               # noqa: BLE001
                    pass
                # 复用的旧连接可能已被对端关闭：重试一次新建连接
                if fresh or attempt == 1:
                    break
        return 0, {"ok": False, "error": "relay 网络错误：%s" % last_err}

    def relay_send(self, client_id, kind, data, seq=None) -> dict:
        """宿主页 → bridge 的数据中转发送（Python 直连信标服务器，绕开系统代理）。"""
        with self._lock:
            code = self.code
            secret = self.host_secret
            bridge = self.bridge_url
        if not (code and secret and bridge):
            return {"ok": False, "error": "not_registered"}
        text = data if isinstance(data, str) else ""
        if len(text.encode("utf-8")) > 300 * 1024:
            return {"ok": False, "status": 413, "error": "单条中转消息过大"}
        payload = {"code": code, "role": "host", "client_id": str(client_id or ""),
                   "kind": str(kind or "txt"), "data": text}
        if seq is not None:
            payload["seq"] = seq
        status, body = self._relay_http_json(
            "POST", "/bridge/relay/send", payload=payload, timeout=15.0)
        if status != 200 or not body.get("ok"):
            return {"ok": False, "status": status,
                    "error": body.get("error") or ("HTTP %s" % status)}
        return body

    def relay_recv(self, after=0, wait=0.0) -> dict:
        """宿主页长轮询 bridge 的中转收件箱（手机→宿主 的 auth/req/cancel 控制帧）。"""
        with self._lock:
            code = self.code
            secret = self.host_secret
            bridge = self.bridge_url
        if not (code and secret and bridge):
            return {"ok": False, "error": "not_registered"}
        try:
            after_id = int(after or 0)
        except (TypeError, ValueError):
            after_id = 0
        try:
            wait_s = max(0.0, min(float(wait or 0), 20.0))
        except (TypeError, ValueError):
            wait_s = 0.0
        path = "/bridge/relay/recv?code=%s&role=host&after=%d&wait=%s" % (
            urllib.parse.quote(code), after_id, ("%g" % wait_s))
        status, body = self._relay_http_json("GET", path, timeout=wait_s + 15.0)
        if status != 200 or not body.get("ok"):
            return {"ok": False, "status": status,
                    "error": body.get("error") or ("HTTP %s" % status)}
        return body

    def _heartbeat_interval(self) -> float:
        if self.heartbeat_interval is not None:
            return max(0.2, self.heartbeat_interval)
        return float(max(5, min(60, self.ttl // 3 or 5)))

    def _heartbeat_loop(self):
        interval = self._heartbeat_interval()
        while not self._stop_event.wait(interval):
            try:
                self.refresh()
            except Exception as exc:                            # noqa: BLE001
                with self._lock:
                    self.last_error = "桥接心跳异常：%s" % exc
            try:
                self._ensure_browser_alive()
            except Exception:                                   # noqa: BLE001
                pass

    # ------------------------------------------------------------ 无窗 Edge 宿主页
    def _page_url(self) -> str:
        if self.host_page_url:
            return str(self.host_page_url)
        return "http://127.0.0.1:%d/webrtc-host.html" % self.upstream_port

    @staticmethod
    def _kill_stale_host_pages() -> None:
        """清掉上一条服务进程被强杀后残留的旧宿主页（同一配对码会抢信令，导致 P2P 建连超时）。

        只认本项目的无窗 Edge profile 前缀 `ps-p2p-edge-`（命令行里），不碰用户自己的 Edge。
        """
        if os.name != "nt":
            return
        script = (
            "Get-CimInstance Win32_Process -Filter \"Name='msedge.exe'\" | "
            "Where-Object { $_.CommandLine -match 'ps-p2p-edge-' } | "
            "ForEach-Object { try { Stop-Process -Id $_.ProcessId -Force "
            "-ErrorAction SilentlyContinue } catch {} }"
        )
        try:
            subprocess.run(["powershell", "-NoProfile", "-Command", script], timeout=6,
                           stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
                           creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0))
        except Exception:                                       # noqa: BLE001
            pass

    def start_host_page(self) -> bool:
        edge = find_edge(self.edge_path)
        if not edge:
            with self._lock:
                self.last_error = "找不到 Microsoft Edge（msedge.exe），无法启动 WebRTC 宿主页"
            return False
        with self._browser_lock:
            if self._edge_proc is not None and self._edge_proc.poll() is None:
                return True
            self._kill_stale_host_pages()
            profile = tempfile.mkdtemp(prefix="ps-p2p-edge-")
            url = self._page_url()
            args = [
                edge,
                "--headless=new",
                "--disable-gpu",
                "--no-first-run",
                "--no-default-browser-check",
                "--disable-extensions",
                "--disable-background-networking",
                "--disable-component-update",
                "--autoplay-policy=no-user-gesture-required",
                "--remote-debugging-port=0",
                "--user-data-dir=" + profile,
                "--window-size=360,240",
                url,
            ]
            creationflags = getattr(subprocess, "CREATE_NO_WINDOW", 0) if os.name == "nt" else 0
            try:
                proc = subprocess.Popen(
                    args, stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL,
                    stderr=subprocess.DEVNULL, creationflags=creationflags)
            except Exception as exc:                            # noqa: BLE001
                shutil.rmtree(profile, ignore_errors=True)
                with self._lock:
                    self.last_error = "启动 Edge 宿主页失败：%s" % exc
                return False
            self._edge_proc = proc
            self._edge_profile = profile
            self._edge_url = url
            with self._lock:
                self._host_page_ready = False
                self._host_page_ready_at = 0.0
            self.log("WebRTC 宿主页已启动（msedge --headless pid=%s）：%s" % (proc.pid, url))
            return True

    def _ensure_browser_alive(self):
        if not self.launch_browser or self._stop_event.is_set():
            return
        with self._browser_lock:
            proc = self._edge_proc
            if proc is not None and proc.poll() is not None:
                old_profile = self._edge_profile
                self._edge_proc = None
                if old_profile:
                    shutil.rmtree(old_profile, ignore_errors=True)
                self._edge_profile = None
                self.start_host_page()

    def stop_host_page(self):
        with self._browser_lock:
            proc = self._edge_proc
            profile = self._edge_profile
            self._edge_proc = None
            self._edge_profile = None
            self._edge_url = ""
            self._kill_edge(proc, profile)

    @staticmethod
    def _kill_edge(proc, profile):
        _kill_process_tree(proc)
        if profile:
            for _ in range(12):
                try:
                    shutil.rmtree(profile, ignore_errors=False)
                    break
                except OSError:
                    time.sleep(0.15)
            shutil.rmtree(profile, ignore_errors=True)

    # ------------------------------------------------------------ 原生 UDP 隧道接线（Item 90）
    def _udp_bridge_credentials(self) -> dict:
        # 公共信标时给 UDP 隧道本地兼容代理地址（/bridge/* 路由一致）；状态展示仍用公开地址
        try:
            bridge = self._ensure_bridge_http_url() if self.bridge_url else self.bridge_url
        except Exception:                                       # noqa: BLE001
            bridge = self.bridge_url
        with self._lock:
            return {
                "bridge_url": bridge,
                "public_bridge_url": self.bridge_url,
                "code": self.code,
                "host_secret": self.host_secret,
                "public_ipv4": self.public_ipv4,
            }

    def start_udp_tunnel(self):
        """随 --bridge-url / P2P 宿主启动原生加密 UDP 穿透通道（失败不影响 WebRTC 回退）。"""
        with self._lock:
            tunnel = self.udp_tunnel
            if tunnel is not None and getattr(tunnel, "enabled", False):
                return tunnel
        try:
            import udp_tunnel as _udp_tunnel
        except Exception as exc:                                # noqa: BLE001
            with self._lock:
                self.last_error = "加载 UDP 穿透模块失败：%s" % exc
            return None
        try:
            tunnel = _udp_tunnel.UdpTunnelHost(
                self.upstream_port, pin=self.sessions.pin, lan=self.sessions.lan,
                provider=self._udp_bridge_credentials, log=self.log)
            tunnel.start()
        except Exception as exc:                                # noqa: BLE001
            with self._lock:
                self.last_error = "UDP 穿透通道启动失败：%s" % exc
            try:
                self.log("UDP 穿透通道启动失败：%s" % exc)
            except Exception:                                   # noqa: BLE001
                pass
            return None
        with self._lock:
            self.udp_tunnel = tunnel
        try:
            status = tunnel.status_payload()
            self.log("UDP 穿透通道已启动：端口 %s 公钥指纹 %s" % (
                status.get("port") or "-", status.get("pubkey_fingerprint") or "-"))
        except Exception:                                       # noqa: BLE001
            pass
        return tunnel

    def _udp_tunnel_payload(self) -> dict:
        tunnel = self.udp_tunnel
        if tunnel is None:
            return {"enabled": False, "port": None, "ports": {},
                    "pubkey_fingerprint": "", "protocol": "photo-sorter-udp-v1"}
        try:
            return tunnel.status_payload()
        except Exception as exc:                                # noqa: BLE001
            return {"enabled": False, "port": None, "ports": {},
                    "pubkey_fingerprint": "", "error": str(exc)}

    # ------------------------------------------------------------ 生命周期
    def start(self) -> dict:
        with self._lock:
            self.enabled = True
            self._stop_event = threading.Event()
        if self.bridge_url:
            try:
                self.register()
            except Exception:                                   # noqa: BLE001
                pass
            self.start_udp_tunnel()
        if self.launch_browser:
            self.start_host_page()
        if self._heartbeat_thread is None or not self._heartbeat_thread.is_alive():
            thread = threading.Thread(target=self._heartbeat_loop,
                                      name="p2p-heartbeat", daemon=True)
            self._heartbeat_thread = thread
            thread.start()
        return self.status_payload()

    def stop(self) -> None:
        self.enabled = False
        self._stop_event.set()
        thread = self._heartbeat_thread
        if thread is not None and thread.is_alive() and thread is not threading.current_thread():
            thread.join(timeout=2.0)
        self._heartbeat_thread = None
        self.stop_host_page()
        self.stop_public_beacon_proxy()
        tunnel = self.udp_tunnel
        if tunnel is not None:
            try:
                tunnel.stop()
            except Exception:                                   # noqa: BLE001
                pass
        with self._lock:
            self._channels.clear()
            self._host_page_ready = False
            self.registered = False

    # ------------------------------------------------------------ 页面事件 / 载荷
    def host_event(self, event: str, client_id=None, client_ids=None,
                   message=None) -> dict:
        name = str(event or "").strip().lower()
        cid = str(client_id or "").strip()
        with self._lock:
            if name == "ready":
                self._host_page_ready = True
                self._host_page_ready_at = float(self.clock())
            elif name == "sync":
                ids = []
                if isinstance(client_ids, list):
                    for item in client_ids[:64]:
                        text = str(item or "").strip()
                        if text and _CLIENT_ID_RE.fullmatch(text):
                            ids.append(text)
                self._channels = set(ids)
                self._host_page_ready = True
                self._host_page_ready_at = float(self.clock())
            elif name == "open":
                if cid and _CLIENT_ID_RE.fullmatch(cid):
                    self._channels.add(cid)
            elif name == "close":
                self._channels.discard(cid)
                self.sessions.revoke(cid)
            elif name == "error":
                self.last_error = str(message or "宿主页错误")[:300]
        return {"ok": True}

    def authenticate(self, client_id, pin) -> dict:
        return self.sessions.authenticate(client_id, pin)

    def set_pin(self, pin) -> str:
        """运行时修改 PIN：WebRTC P2P 会话与原生 UDP 隧道同时切换新 PIN 并立即生效。"""
        value = self.sessions.set_pin(pin)
        with self._lock:
            tunnel = self.udp_tunnel
        if tunnel is not None:
            setter = getattr(tunnel, "set_pin", None)
            if callable(setter):
                try:
                    setter(value)
                except Exception as exc:                        # noqa: BLE001
                    try:
                        self.log("原生 UDP 隧道同步新 PIN 失败：%s" % exc)
                    except Exception:                           # noqa: BLE001
                        pass
        return value

    def proxy_to_handler(self, handler, body) -> None:
        self.proxy.serve_proxy(handler, body)

    def status_payload(self) -> dict:
        now = float(self.clock())
        udp_payload = self._udp_tunnel_payload()
        with self._lock:
            expires_in = 0.0
            if self.expires_at:
                expires_in = round(max(0.0, self.expires_at - now), 1)
            proc = self._edge_proc
            alive = bool(proc is not None and proc.poll() is None)
            return {
                "ok": True,
                "enabled": bool(self.enabled),
                "readonly": True,
                "bridge_url": self.bridge_url,
                "bridge_mode": "ntfy-public" if self.is_public_beacon else "bridge-http",
                "code": self.code,
                "code_display": lan_access.format_pair_code(self.code),
                "code_persisted": bool(self.identity),
                "registered": bool(self.registered),
                "reachable": bool(self.bridge_reachable),
                "expires_in": expires_in,
                "expires_at": self.expires_at or None,
                "pin": self.sessions.pin,
                "has_global_ipv6": bool(self.sessions.lan.has_global_ipv6()),
                "sessions": len(self._channels),
                "authed_sessions": self.sessions.count_authed(),
                "session_ids": sorted(self._channels),
                "host_page_alive": alive,
                "host_page_ready": bool(self._host_page_ready),
                "host_page_url": self._edge_url or self._page_url(),
                "last_error": self.last_error,
                "chunk_size": CHUNK_SIZE,
                "max_chunk_size": MAX_CHUNK_SIZE,
                "allowed_paths": sorted(self.policy.allowed_paths),
                "allowed_writes": ["POST %s" % path for path in sorted(MOBILE_WRITE_PATHS)],
                "mobile_actions": ["browse", "download", "delete_to_trash",
                                   "favorite", "classify", "classify_batch", "undo",
                                   "add_category", "quick_buttons",
                                   "backup_check", "backup_upload",
                                   "meta_facets", "meta_photos"],
                "udp_tunnel": udp_payload,
            }

    def host_config_payload(self) -> dict:
        udp_payload = self._udp_tunnel_payload()
        with self._lock:
            if not (self.registered and self.code and self.host_secret):
                return {"ok": False, "error": "not_registered", "retry": True,
                        "last_error": self.last_error}
            internal_bridge = (self._beacon_http_url if self.is_public_beacon
                               else self.bridge_url) or self.bridge_url
            return {
                "ok": True,
                "bridge_url": internal_bridge,
                "public_bridge_url": self.public_bridge_url or self.bridge_url,
                "bridge_mode": "ntfy-public" if self.is_public_beacon else "bridge-http",
                "code": self.code,
                "code_display": lan_access.format_pair_code(self.code),
                "host_secret": self.host_secret,
                "ice_servers": list(self.ice_servers or []),
                "pin_required": True,
                "chunk_size": CHUNK_SIZE,
                "max_chunk_size": MAX_CHUNK_SIZE,
                "proxy_url": "/api/p2p/proxy",
                "auth_url": "/api/p2p/auth",
                "event_url": "/api/p2p/host-event",
                "readonly": True,
                "udp_tunnel": udp_payload,
            }

    def get_host_config(self) -> dict:
        """别名：与 webrtc-host.html 读取的 host-config 载荷保持一致。"""
        return self.host_config_payload()


# 兼容旧称：P2PHost 同时承担桥接客户端（register/refresh 同步 ice_servers）
BridgeClient = P2PHost
