# -*- coding: utf-8 -*-
"""照片筛选器 · 免费公共信标通道（ntfy.sh 公共免费信令适配，零配置零私网 IP）。


为什么要有这一层：
  - 默认不绑定任何私人服务器：公共免费 `https://ntfy.sh/<topic>` 作为零配置信令通道，
    自定义桥接服务地址（http/https）仍保留；
  - 配对码是高熵密钥，话题名 = `<prefix>-<sha256(prefix:code)[:20]>`，不知道配对码无法
    猜出话题；消息只交换地址/信令，绝不中转照片/视频；
  - 宿主端（Python + 无窗 Edge 宿主页）继续使用原有 `/bridge/*` HTTP 协议：本模块在
    127.0.0.1 起一个仅本机可见的兼容代理，把 `/bridge/*` 翻译成 ntfy 的发布/轮询；
  - 手机端（浏览器 JS / Android 原生 Java）直接按同一话题与消息信封读写 ntfy。

消息信封（发布到 ntfy 话题的 JSON 文本）：
  房间状态：{"v":1,"kind":"register|refresh|unregister","code":"...","sh":"<secret hash>",
             "candidates":[...],"ttl":900,"ts":<unix>,"mid":"..."}
  信令：    {"v":1,"kind":"signal","code":"...","from_role":"host|client",
             "to_role":"client|host","from":"host|client","to":"client|host",
             "client_id":"...","to_client":"...","payload":{...},"ts":<unix>,"mid":"..."}
"""
from __future__ import annotations

import hashlib
import hmac
import json
import os
import secrets
import threading
import time
import urllib.error
import urllib.parse
import urllib.request
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

DEFAULT_BEACON_URL = "https://ntfy.sh/photosorter-v1"
PUBLIC_STUN_ICE = [
    {"urls": "stun:stun.l.google.com:19302"},
    {"urls": "stun:stun.cloudflare.com:3478"},
    {"urls": "stun:stun.miwifi.com:3478"},
]
PUBLIC_STUN_URLS = [
    "stun:stun.l.google.com:19302",
    "stun:stun.cloudflare.com:3478",
    "stun:stun.miwifi.com:3478",
]
DEFAULT_TTL = 900
MAX_SIGNAL_BYTES = 64 * 1024
POLL_CACHE_SEC = 0.35


class BeaconError(Exception):
    def __init__(self, message, status=502):
        super().__init__(message)
        self.status = int(status)
        self.message = str(message)


# --------------------------------------------------------------------------- 地址 / 话题
def is_beacon_url(url) -> bool:
    """是否走公共免费信标（ntfy）通道：ntfy://… 或 ntfy.sh / *.ntfy.sh。"""
    text = str(url or "").strip()
    if not text:
        return False
    low = text.lower()
    if low.startswith("ntfy://"):
        return True
    try:
        parsed = urllib.parse.urlsplit(text if "://" in text else "https://" + text)
    except ValueError:
        return False
    host = (parsed.hostname or "").lower()
    return host == "ntfy.sh" or host.endswith(".ntfy.sh")


def beacon_http_base(url) -> str:
    """把配置里的信标地址（ntfy://host:port/prefix 或 https://ntfy.sh/prefix）归一成 HTTP 基址（含前缀路径）。"""
    text = str(url or "").strip().rstrip("/")
    if not text:
        return ""
    if text.lower().startswith("ntfy://"):
        rest = text[len("ntfy://"):]
        host = rest.split("/", 1)[0].split(":", 1)[0].lower()
        scheme = "http" if host in ("127.0.0.1", "localhost", "::1") else "https"
        return scheme + "://" + rest
    if "://" not in text:
        return "https://" + text
    return text


def beacon_http_origin(url) -> str:
    """ntfy HTTP API 的源站（不含前缀路径）：请求地址是 <origin>/<topic>。"""
    base = beacon_http_base(url)
    if not base:
        return ""
    parsed = urllib.parse.urlsplit(base)
    return "%s://%s" % (parsed.scheme, parsed.netloc)


def beacon_prefix(url) -> str:
    base = beacon_http_base(url)
    try:
        parts = [p for p in urllib.parse.urlsplit(base).path.split("/") if p]
    except ValueError:
        parts = []
    raw = parts[-1] if parts else "photosorter-v1"
    clean = "".join(ch for ch in raw if ch.isalnum() or ch in "-_") or "photosorter"
    return clean[:32]


def beacon_topic(url, code) -> str:
    """按配对码派生不可猜的话题名（与 JS/Java 端保持完全一致）。"""
    prefix = beacon_prefix(url)
    norm = "".join(ch for ch in str(code or "").upper() if ch.isalnum())
    digest = hashlib.sha256(("%s:%s" % (prefix, norm)).encode("utf-8")).hexdigest()[:20]
    return ("%s-%s" % (prefix, digest))[:64]


def _secret_hash(secret) -> str:
    return hashlib.sha256(str(secret or "").encode("utf-8")).hexdigest()[:32]


def _now() -> float:
    return time.time()


def _new_mid() -> str:
    return secrets.token_hex(10)


# --------------------------------------------------------------------------- ntfy HTTP
def _http_json(method, url, payload=None, timeout=5.0):
    data = None
    headers = {"Cache-Control": "no-store", "User-Agent": "photo-sorter-beacon/1.0"}
    if payload is not None:
        data = json.dumps(payload, ensure_ascii=False, separators=(",", ":")).encode("utf-8")
        headers["Content-Type"] = "text/plain; charset=utf-8"
    req = urllib.request.Request(url, data=data, headers=headers, method=method)
    try:
        with urllib.request.urlopen(req, timeout=timeout) as resp:
            raw = resp.read()
            text = raw.decode("utf-8", "replace")
            try:
                return resp.status, json.loads(text) if text.strip() else {}
            except ValueError:
                return resp.status, {"raw": text}
    except urllib.error.HTTPError as exc:
        try:
            body = exc.read().decode("utf-8", "replace")
            try:
                obj = json.loads(body)
            except ValueError:
                obj = {"error": body[:300]}
        except Exception:                                       # noqa: BLE001
            obj = {"error": str(exc)}
        return int(exc.code), obj
    except Exception as exc:                                    # noqa: BLE001
        raise BeaconError("公共信标网络不可达：%s" % exc, 502)


def publish_message(base_url, topic, envelope, timeout=5.0) -> dict:
    url = "%s/%s" % (beacon_http_origin(base_url), urllib.parse.quote(topic, safe=""))
    status, data = _http_json("POST", url, envelope, timeout=timeout)
    if status < 200 or status >= 300:
        raise BeaconError("公共信标发布失败（HTTP %s）：%s"
                          % (status, str(data.get("error") or data)[:160]), status)
    return data if isinstance(data, dict) else {}


def parse_ntfy_lines(text: str) -> list[dict]:
    out = []
    for line in str(text or "").splitlines():
        line = line.strip()
        if not line:
            continue
        try:
            item = json.loads(line)
        except ValueError:
            continue
        if not isinstance(item, dict):
            continue
        if str(item.get("event") or "message") != "message":
            continue
        raw = item.get("message")
        if isinstance(raw, str):
            try:
                inner = json.loads(raw)
            except ValueError:
                continue
        elif isinstance(raw, dict):
            inner = raw
        else:
            continue
        if not isinstance(inner, dict):
            continue
        out.append({
            "ntfy_id": str(item.get("id") or ""),
            "time": item.get("time"),
            "payload": inner,
        })
    return out


def poll_messages(base_url, topic, since="all", timeout=5.0) -> list[dict]:
    origin = beacon_http_origin(base_url)
    url = "%s/%s/json?poll=1&since=%s" % (
        origin, urllib.parse.quote(topic, safe=""),
        urllib.parse.quote(str(since if since is not None else "all"), safe=""))
    status, data = _http_json("GET", url, timeout=timeout)
    if status < 200 or status >= 300:
        raise BeaconError("公共信标轮询失败（HTTP %s）：%s"
                          % (status, str(data.get("error") or data)[:160]), status)
    if isinstance(data, dict) and "raw" in data:
        return parse_ntfy_lines(data["raw"])
    if isinstance(data, dict) and "event" in data and "message" in data:
        return parse_ntfy_lines(json.dumps(data, ensure_ascii=False))
    if isinstance(data, list):
        lines = []
        for item in data:
            if isinstance(item, dict) and item.get("event", "message") == "message":
                raw = item.get("message")
                inner = raw
                if isinstance(raw, str):
                    try:
                        inner = json.loads(raw)
                    except ValueError:
                        continue
                if isinstance(inner, dict):
                    lines.append({"ntfy_id": str(item.get("id") or ""),
                                  "time": item.get("time"), "payload": inner})
        return lines
    return []


# --------------------------------------------------------------------------- 房间状态解析
def resolve_beacon(base_url, code, timeout=6.0) -> dict:
    """按配对码解析当前可用的宿主登记；查不到 / 过期抛 BeaconError(404)。"""
    norm = "".join(ch for ch in str(code or "").upper() if ch.isalnum())
    if len(norm) < 4:
        raise BeaconError("配对码不存在或已过期", 404)
    topic = beacon_topic(base_url, code)
    try:
        messages = poll_messages(base_url, topic, since="all", timeout=timeout)
    except BeaconError:
        raise
    now = _now()
    latest = None
    for item in messages:
        p = item.get("payload") or {}
        kind = str(p.get("kind") or "")
        if kind not in ("register", "refresh", "unregister"):
            continue
        if str(p.get("code") or "").upper() != norm:
            continue
        latest = p
    if latest is None or latest.get("kind") == "unregister":
        raise BeaconError("配对码不存在或已过期", 404)
    ts = float(latest.get("ts") or 0.0)
    ttl = float(latest.get("ttl") or DEFAULT_TTL)
    if ts <= 0 or ttl <= 0 or (now - ts) > ttl:
        raise BeaconError("配对码不存在或已过期", 404)
    return {
        "ok": True,
        "code": norm,
        "candidates": list(latest.get("candidates") or []),
        "ice_servers": list(PUBLIC_STUN_ICE),
        "stun_urls": list(PUBLIC_STUN_URLS),
        "expires_in": round(max(0.0, ttl - max(0.0, now - ts)), 3),
        "relay_policy": "address-exchange-only",
    }


# --------------------------------------------------------------------------- 本地兼容代理
class _BeaconState:
    def __init__(self, base_url, *, clock=None):
        self.base_url = str(base_url or "").strip().rstrip("/")
        self.clock = clock or _now
        self.lock = threading.RLock()
        self.topic_cache: dict[str, list] = {}
        self.topic_cache_at: dict[str, float] = {}
        self.host_started_at = self.clock()
        self.secret = ""
        self.code = ""
        self.registered_at = 0.0
        self.expires_at = 0.0
        self.candidates: list[str] = []
        self.ttl = DEFAULT_TTL
        self.poll_seen: dict[str, set] = {}
        self.assigned_ids: dict[str, int] = {}
        self._id_seq = 0
        self.max_role_id: dict[str, int] = {"host": 0, "client": 0}
        self.retired_before = self.clock() - 5.0

    # ---- ntfy 轮询（带 0.35s 共享缓存 + 增量 since）
    def poll_topic(self, topic, force_all=False):
        now = self.clock()
        with self.lock:
            cached = self.topic_cache.get(topic)
            at = self.topic_cache_at.get(topic, 0.0)
            if cached is not None and (now - at) < POLL_CACHE_SEC:
                return list(cached)
            since = "all" if (force_all or cached is None) else self._since_for(cached)
        try:
            fresh = poll_messages(self.base_url, topic, since=since, timeout=5.0)
        except BeaconError:
            if force_all and cached is None:
                raise
            return list(cached or [])
        with self.lock:
            merged = []
            known = set(self.poll_seen.setdefault(topic, set()))
            if cached and since != "all":
                merged.extend(cached)
            for item in fresh:
                key = item.get("ntfy_id") or (
                    "%s|%s" % (item.get("time"), json.dumps(item.get("payload"),
                                                             sort_keys=True)))
                if key in known:
                    continue
                known.add(key)
                merged.append(item)
            if len(known) > 2000:
                self.poll_seen[topic] = set()
            self.topic_cache[topic] = merged
            self.topic_cache_at[topic] = now
            return list(merged)

    def _since_for(self, cached):
        times = [int(float(i.get("time") or 0)) for i in cached if i.get("time")]
        if not times:
            return "all"
        return str(max(0, max(times) - 2))

    def _next_signal_id(self) -> int:
        with self.lock:
            base = int(self.clock() * 1000) * 1000
            self._id_seq = (self._id_seq + 1) % 1000
            cand = base + self._id_seq
            for role in ("host", "client"):
                if cand <= self.max_role_id.get(role, 0):
                    cand = self.max_role_id[role] + 1
            return cand

    def _stamp_signal(self, payload: dict) -> dict:
        out = dict(payload)
        out["id"] = self._next_signal_id()
        return out

    # ---- /bridge/* 处理
    def _publish(self, topic, envelope):
        publish_message(self.base_url, topic, envelope)
        with self.lock:
            self.topic_cache_at.pop(topic, None)

    def _room_from_topic(self, topic, force_all=False):
        """读取话题里最新的房间登记（register/refresh/unregister）。"""
        items = self.poll_topic(topic, force_all=force_all)
        state = None
        for item in items:
            p = item.get("payload") or {}
            kind = str(p.get("kind") or "")
            if kind not in ("register", "refresh", "unregister"):
                continue
            if state is None or float(p.get("ts") or 0) >= float(state.get("ts") or 0):
                state = p
        return state

    def register(self, body):
        code = "".join(ch for ch in str(body.get("code") or "").upper() if ch.isalnum())
        if len(code) < 4 or len(code) > 32:
            return 400, {"ok": False, "error": "配对码格式非法"}
        candidates = [str(c) for c in (body.get("candidates") or []) if str(c).strip()][:16]
        if not candidates:
            return 400, {"ok": False, "error": "candidates 必须是非空数组"}
        secret = str(body.get("secret") or "").strip() or secrets.token_hex(16)
        try:
            ttl = float(body.get("ttl") or DEFAULT_TTL)
        except (TypeError, ValueError):
            ttl = float(DEFAULT_TTL)
        ttl = max(30.0, min(ttl, 24 * 3600.0))
        topic = beacon_topic(self.base_url, code)
        try:
            existing = self._room_from_topic(topic, force_all=True)
        except BeaconError as exc:
            return exc.status, {"ok": False, "error": exc.message}
        now = self.clock()
        if existing and existing.get("kind") != "unregister":
            old_ts = float(existing.get("ts") or 0.0)
            old_ttl = float(existing.get("ttl") or DEFAULT_TTL)
            if old_ts > 0 and (now - old_ts) <= old_ttl:
                if str(existing.get("sh") or "") != _secret_hash(secret):
                    return 409, {"ok": False, "error": "配对码已被占用"}
        env = {
            "v": 1, "kind": "register", "code": code, "sh": _secret_hash(secret),
            "candidates": candidates, "ttl": ttl, "ts": now, "mid": _new_mid(),
        }
        try:
            self._publish(topic, env)
        except BeaconError as exc:
            return exc.status, {"ok": False, "error": exc.message}
        with self.lock:
            self.secret = secret
            self.code = code
            self.candidates = candidates
            self.ttl = ttl
            self.registered_at = now
            self.expires_at = now + ttl
            self.retired_before = now - 5.0
        return 200, {
            "ok": True, "updated": bool(existing), "code": code,
            "host_secret": secret, "expires_in": round(ttl, 3),
            "expires_at": now + ttl, "ice_servers": list(PUBLIC_STUN_ICE),
        }

    def refresh(self, body, secret_header):
        code = "".join(ch for ch in str(body.get("code") or "").upper() if ch.isalnum())
        secret = str(secret_header or body.get("secret") or "")
        topic = beacon_topic(self.base_url, code)
        try:
            existing = self._room_from_topic(topic, force_all=True)
        except BeaconError as exc:
            return exc.status, {"ok": False, "error": exc.message}
        now = self.clock()
        if not existing or existing.get("kind") == "unregister":
            return 404, {"ok": False, "error": "配对码不存在或已过期"}
        if not hmac.compare_digest(str(existing.get("sh") or ""), _secret_hash(secret)):
            return 403, {"ok": False, "error": "host_secret 不匹配"}
        try:
            ttl = float(body.get("ttl") or existing.get("ttl") or DEFAULT_TTL)
        except (TypeError, ValueError):
            ttl = float(DEFAULT_TTL)
        ttl = max(30.0, min(ttl, 24 * 3600.0))
        candidates = body.get("candidates")
        if candidates is None:
            candidates = existing.get("candidates") or []
        candidates = [str(c) for c in candidates if str(c).strip()][:16]
        env = {
            "v": 1, "kind": "refresh", "code": code, "sh": _secret_hash(secret),
            "candidates": candidates, "ttl": ttl, "ts": now, "mid": _new_mid(),
        }
        try:
            self._publish(topic, env)
        except BeaconError as exc:
            return exc.status, {"ok": False, "error": exc.message}
        with self.lock:
            self.secret = secret
            self.code = code
            self.candidates = candidates
            self.ttl = ttl
            self.expires_at = now + ttl
        return 200, {
            "ok": True, "refreshed": True, "code": code, "ttl": ttl,
            "expires_in": round(ttl, 3), "expires_at": now + ttl,
            "ice_servers": list(PUBLIC_STUN_ICE),
        }

    def unregister(self, body, secret_header):
        code = "".join(ch for ch in str(body.get("code") or "").upper() if ch.isalnum())
        secret = str(secret_header or body.get("secret") or "")
        topic = beacon_topic(self.base_url, code)
        try:
            existing = self._room_from_topic(topic, force_all=True)
        except BeaconError as exc:
            return exc.status, {"ok": False, "error": exc.message}
        if not existing or existing.get("kind") == "unregister":
            return 200, {"ok": True, "code": code, "unregistered": True}
        if secret and not hmac.compare_digest(str(existing.get("sh") or ""),
                                              _secret_hash(secret)):
            return 403, {"ok": False, "error": "secret 不匹配"}
        env = {"v": 1, "kind": "unregister", "code": code,
               "sh": str(existing.get("sh") or ""), "ts": self.clock(), "mid": _new_mid()}
        try:
            self._publish(topic, env)
        except BeaconError as exc:
            return exc.status, {"ok": False, "error": exc.message}
        with self.lock:
            if self.code == code:
                self.secret = ""
                self.code = ""
        return 200, {"ok": True, "code": code, "unregistered": True}

    def resolve(self, code):
        norm = "".join(ch for ch in str(code or "").upper() if ch.isalnum())
        if len(norm) < 4:
            return 404, {"ok": False, "error": "配对码不存在或已过期"}
        topic = beacon_topic(self.base_url, norm)
        try:
            existing = self._room_from_topic(topic, force_all=True)
        except BeaconError as exc:
            return exc.status, {"ok": False, "error": exc.message}
        now = self.clock()
        if not existing or existing.get("kind") == "unregister":
            return 404, {"ok": False, "error": "配对码不存在或已过期"}
        ts = float(existing.get("ts") or 0.0)
        ttl = float(existing.get("ttl") or DEFAULT_TTL)
        if ts <= 0 or (now - ts) > ttl:
            return 404, {"ok": False, "error": "配对码不存在或已过期"}
        return 200, {
            "ok": True, "code": norm,
            "candidates": list(existing.get("candidates") or []),
            "ice_servers": list(PUBLIC_STUN_ICE),
            "stun_urls": list(PUBLIC_STUN_URLS),
            "expires_in": round(max(0.0, ttl - max(0.0, now - ts)), 3),
            "relay_policy": "address-exchange-only",
        }

    def post_signal(self, body, secret_header):
        code = "".join(ch for ch in str(body.get("code") or "").upper() if ch.isalnum())
        sender = str(body.get("from") or "client").strip().lower()
        from_role = "host" if sender == "host" else "client"
        receiver = str(body.get("to") or ("client" if from_role == "host" else "host")).strip()
        to_role = "host" if receiver == "host" else "client"
        payload = body.get("payload")
        if not isinstance(payload, dict):
            return 400, {"ok": False, "error": "payload 必须是 JSON 对象"}
        raw_payload = json.dumps(payload, ensure_ascii=False, separators=(",", ":"))
        if len(raw_payload.encode("utf-8")) > MAX_SIGNAL_BYTES:
            return 413, {"ok": False, "error": "单条信令超过上限"}
        lowered = raw_payload.lower()
        for marker in ("data:image/", "data:video/", "data:audio/", "/9j/",
                       "ivborw0kggo", "uklgr"):
            if marker in lowered:
                return 400, {"ok": False, "error": "信令服务不转发图片/视频等媒体数据"}
        topic = beacon_topic(self.base_url, code)
        try:
            existing = self._room_from_topic(topic)
        except BeaconError as exc:
            return exc.status, {"ok": False, "error": exc.message}
        now = self.clock()
        if not existing or existing.get("kind") == "unregister":
            return 404, {"ok": False, "error": "配对码不存在或已过期"}
        if from_role == "host" and not hmac.compare_digest(
                str(existing.get("sh") or ""), _secret_hash(secret_header)):
            return 403, {"ok": False, "error": "host_secret 不匹配"}
        client_id = str(body.get("client_id") or "").strip()
        env = {
            "v": 1, "kind": "signal", "code": code,
            "from_role": from_role, "to_role": to_role,
            "from": "host" if from_role == "host" else "client",
            "to": receiver,
            "client_id": client_id,
            "to_client": client_id if to_role == "client" else "",
            "payload": payload, "ts": now, "mid": _new_mid(),
        }
        if from_role == "host":
            env["id"] = self._next_signal_id()
        try:
            self._publish(topic, env)
        except BeaconError as exc:
            return exc.status, {"ok": False, "error": exc.message}
        sid = env.get("id") or 0
        return 200, {"ok": True, "code": code, "id": sid, "queued": 1,
                     "expires_in": max(0.0, float(existing.get("ttl") or DEFAULT_TTL))}

    def get_signals(self, query, secret_header):
        code = "".join(ch for ch in str(query.get("code") or "").upper() if ch.isalnum())
        role = str(query.get("role") or "").strip().lower()
        if role not in ("", "host", "client"):
            return 400, {"ok": False, "error": "role 只支持 host / client"}
        try:
            after = int(query.get("after") or 0)
        except (TypeError, ValueError):
            return 400, {"ok": False, "error": "after 必须是整数"}
        if after < 0:
            after = 0
        client_id = str(query.get("client_id") or "default").strip() or "default"
        sync_only = after >= 999999999
        topic = beacon_topic(self.base_url, code)
        try:
            existing = self._room_from_topic(topic, force_all=True)
        except BeaconError as exc:
            return exc.status, {"ok": False, "error": exc.message}
        if not existing or existing.get("kind") == "unregister":
            return 404, {"ok": False, "error": "配对码不存在或已过期"}
        if role == "host" and not hmac.compare_digest(
                str(existing.get("sh") or ""), _secret_hash(secret_header)):
            return 403, {"ok": False, "error": "host_secret 不匹配"}
        try:
            items = self.poll_topic(topic)
        except BeaconError as exc:
            return exc.status, {"ok": False, "error": exc.message}
        now = self.clock()
        ttl = float(existing.get("ttl") or DEFAULT_TTL)
        ts0 = float(existing.get("ts") or now)
        if ts0 > 0 and (now - ts0) > ttl:
            return 404, {"ok": False, "error": "配对码不存在或已过期"}
        room_started = self.registered_at or ts0
        messages = []
        latest_id = 0
        with self.lock:
            for item in items:
                p = item.get("payload") or {}
                if p.get("kind") != "signal":
                    continue
                if str(p.get("code") or "").upper() != code:
                    continue
                # 忽略登记前的陈旧缓存消息
                try:
                    msg_ts = float(item.get("time") or p.get("ts") or 0)
                except (TypeError, ValueError):
                    msg_ts = 0.0
                if msg_ts and msg_ts < min(room_started, ts0) - 3.0:
                    continue
                from_role = str(p.get("from_role") or ("host" if p.get("from") == "host"
                                                       else "client"))
                to_role = str(p.get("to_role") or ("host" if p.get("to") == "host"
                                                   else "client"))
                mid = str(p.get("mid") or "%s-%s" % (item.get("time"), p.get("ts")))
                if role == "host":
                    if from_role == "host":
                        continue
                    if to_role != "host" and p.get("to") not in ("host", "*"):
                        continue
                elif role == "client":
                    if from_role == "client" and str(p.get("client_id") or "") == client_id:
                        continue
                    if to_role != "client" and p.get("to") not in ("client", "*"):
                        continue
                    target = str(p.get("to_client") or p.get("client_id") or "")
                    if from_role == "host" and target and target != client_id:
                        continue
                # 稳定递增数字 id：宿主发布时已带 id；客户端上行由宿主代理按发现顺序分配
                if from_role == "host" and isinstance(p.get("id"), int):
                    sid = int(p["id"])
                else:
                    with self.lock:
                        sid = self.assigned_ids.get(mid)
                        if sid is None:
                            sid = self._next_signal_id()
                            self.assigned_ids[mid] = sid
                if sid > self.max_role_id.get(role or "host", 0):
                    self.max_role_id[role or "host"] = sid
                if sid > latest_id:
                    latest_id = sid
                if sync_only or sid <= after:
                    continue
                messages.append({
                    "id": sid,
                    "from": "host" if from_role == "host" else (p.get("from") or "client"),
                    "to": p.get("to") or role,
                    "payload": p.get("payload") if isinstance(p.get("payload"), dict) else {},
                    "ts": float(p.get("ts") or 0),
                    "from_role": from_role,
                    "to_role": to_role,
                    "client_id": str(p.get("client_id") or ""),
                    "to_client": str(p.get("to_client") or ""),
                })
        if messages:
            messages.sort(key=lambda m: int(m.get("id") or 0))
        next_id = max([int(m.get("id") or 0) for m in messages] or [after])
        return 200, {
            "ok": True, "code": code, "messages": messages,
            "next": next_id, "latest_id": latest_id,
            "expires_in": round(max(0.0, ttl - max(0.0, now - ts0)), 3),
        }

    def ack_signals(self, body, secret_header):
        code = "".join(ch for ch in str(body.get("code") or "").upper() if ch.isalnum())
        role = str(body.get("role") or "").strip().lower()
        client_id = str(body.get("client_id") or "").strip()
        topic = beacon_topic(self.base_url, code)
        try:
            existing = self._room_from_topic(topic)
        except BeaconError as exc:
            return exc.status, {"ok": False, "error": exc.message}
        if not existing or existing.get("kind") == "unregister":
            return 404, {"ok": False, "error": "配对码不存在或已过期"}
        if role == "host" and not hmac.compare_digest(
                str(existing.get("sh") or ""), _secret_hash(secret_header)):
            return 403, {"ok": False, "error": "host_secret 不匹配"}
        return 200, {"ok": True, "code": code, "removed": 0, "queued": 0,
                     "latest_id": max(self.max_role_id.get(role, 0), 0),
                     "client_id": client_id}

    def health(self):
        return {"ok": True, "service": "photo-sorter-public-beacon", "version": "1.0",
                "mode": "ntfy-public", "bridge_url": self.base_url,
                "media_relay": False, "turn_enabled": False}


class _BeaconHandler(BaseHTTPRequestHandler):
    server_version = "PhotoSorterBeacon/1.0"

    def log_message(self, fmt, *args):
        return

    @property
    def state(self) -> _BeaconState:
        return self.server.beacon_state

    def _send(self, status, data):
        raw = json.dumps(data, ensure_ascii=False).encode("utf-8")
        self.send_response(int(status))
        self.send_header("Content-Type", "application/json; charset=utf-8")
        self.send_header("Content-Length", str(len(raw)))
        self.send_header("Cache-Control", "no-store")
        self.end_headers()
        try:
            self.wfile.write(raw)
        except (BrokenPipeError, ConnectionResetError):
            pass

    def _body(self):
        try:
            n = int(self.headers.get("Content-Length") or 0)
        except ValueError:
            return {}
        if n <= 0 or n > 256 * 1024:
            return {}
        try:
            data = json.loads(self.rfile.read(n).decode("utf-8"))
        except Exception:                                       # noqa: BLE001
            return {}
        return data if isinstance(data, dict) else {}

    def _bearer(self):
        raw = str(self.headers.get("Authorization") or "").strip()
        if raw.lower().startswith("bearer "):
            return raw[7:].strip()
        return ""

    def do_GET(self):
        parsed = urllib.parse.urlsplit(self.path)
        path = parsed.path
        query = {k: v[-1] for k, v in urllib.parse.parse_qs(parsed.query).items()}
        try:
            if path == "/bridge/health":
                return self._send(200, self.state.health())
            if path == "/bridge/resolve":
                status, data = self.state.resolve(query.get("code", ""))
                return self._send(status, data)
            if path == "/bridge/signal":
                status, data = self.state.get_signals(query, self._bearer())
                return self._send(status, data)
            if path.startswith("/bridge/relay/"):
                return self._send(403, {"ok": False,
                                        "error": "relay_not_supported_on_public_beacon"})
            return self._send(404, {"ok": False, "error": "not_found"})
        except BeaconError as exc:
            return self._send(exc.status, {"ok": False, "error": exc.message})
        except Exception as exc:                                # noqa: BLE001
            return self._send(500, {"ok": False, "error": str(exc)})

    def do_POST(self):
        parsed = urllib.parse.urlsplit(self.path)
        path = parsed.path
        body = self._body()
        try:
            if path == "/bridge/register":
                status, data = self.state.register(body)
                return self._send(status, data)
            if path == "/bridge/refresh":
                status, data = self.state.refresh(body, self._bearer())
                return self._send(status, data)
            if path == "/bridge/unregister":
                status, data = self.state.unregister(body, self._bearer())
                return self._send(status, data)
            if path == "/bridge/signal":
                status, data = self.state.post_signal(body, self._bearer())
                return self._send(status, data)
            if path == "/bridge/signal/ack":
                status, data = self.state.ack_signals(body, self._bearer())
                return self._send(status, data)
            if path.startswith("/bridge/relay/"):
                return self._send(403, {"ok": False,
                                        "error": "relay_not_supported_on_public_beacon"})
            return self._send(404, {"ok": False, "error": "not_found"})
        except BeaconError as exc:
            return self._send(exc.status, {"ok": False, "error": exc.message})
        except Exception as exc:                                # noqa: BLE001
            return self._send(500, {"ok": False, "error": str(exc)})


class BeaconBridgeProxy:
    """只监听 127.0.0.1 的本地桥接兼容代理：把 /bridge/* 请求翻译到公共 ntfy 话题。"""

    def __init__(self, base_url, *, state=None):
        self.base_url = str(base_url or "").strip().rstrip("/")
        self.state = state or _BeaconState(self.base_url)
        self.httpd = None
        self.thread = None
        self.port = 0

    @property
    def url(self) -> str:
        return "http://127.0.0.1:%d" % self.port if self.port else ""

    def start(self) -> str:
        if self.httpd is not None:
            return self.url
        httpd = ThreadingHTTPServer(("127.0.0.1", 0), _BeaconHandler)
        httpd.daemon_threads = True
        httpd.beacon_state = self.state
        self.httpd = httpd
        self.port = int(httpd.server_address[1])
        self.thread = threading.Thread(target=httpd.serve_forever,
                                       kwargs={"poll_interval": 0.2},
                                       name="ps-beacon-proxy", daemon=True)
        self.thread.start()
        return self.url

    def stop(self) -> None:
        httpd = self.httpd
        self.httpd = None
        if httpd is not None:
            try:
                httpd.shutdown()
            except Exception:                                   # noqa: BLE001
                pass
            try:
                httpd.server_close()
            except Exception:                                   # noqa: BLE001
                pass
        self.port = 0
        self.thread = None
