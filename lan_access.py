# -*- coding: utf-8 -*-
"""照片筛选器 · 可选局域网直连访问（--lan）


设计目标：
  - 默认模式（不加 --lan / 不设 PHOTO_SORTER_LAN=1）：服务仍只绑 127.0.0.1，
    本机免密码，旧行为 100% 不变。
  - --lan 模式：绑定双栈（:: + IPV6_V6ONLY=0，失败回退 0.0.0.0），启动生成随机
    6 位数字 PIN 与随机 HMAC 签名秘钥；127.0.0.1 / ::1 本机免登，远端/局域网
    访问 /api/* 需携带 Cookie 或 Bearer Token（/api/health 极简健康状态、
    /api/lan/auth 登录接口、静态页除外）。
  - POST /api/lan/auth 校验 PIN，按来源 IP 限制错误次数防爆破；成功后签发
    HMAC 签名 Token（Cookie: ps_lan_token HttpOnly SameSite=Lax + JSON token）。
  - 探测本机候选直连地址：私有 IPv4（10/8、172.16/12、192.168/16 等）+ 全局
    单播 IPv6，过滤 fe80:: 链路本地；排序优先级：局域网 IPv4 → 全局 IPv6。
  - 提供 Host 白名单（LAN 模式放行探测到的局域网 IPv4、全局 IPv6 与本机 .local
    主机名）与可选的桥接服务登记辅助函数。

只使用 Python 标准库；import 本模块无副作用（不绑端口、不写盘）。
"""
from __future__ import annotations

import base64
import hashlib
import hmac
import http.cookies
import ipaddress
import json
import math
import os
import re
import secrets
import socket
import subprocess
import threading
import time
import urllib.error
import urllib.parse
import urllib.request
from concurrent.futures import ThreadPoolExecutor
from http.server import ThreadingHTTPServer
from pathlib import Path

import public_beacon

LAN_ENV = "PHOTO_SORTER_LAN"
BRIDGE_ENV = "PHOTO_SORTER_BRIDGE_URL"
COOKIE_NAME = "ps_lan_token"
DEFAULT_SESSION_TTL = 12 * 3600
DEFAULT_MAX_ATTEMPTS = 5
DEFAULT_ATTEMPT_WINDOW = 60.0
DEFAULT_BRIDGE_TTL = 900

PIN_RE = re.compile(r"^\d{6}$")
# Item 112：长高熵配对码（二维码密钥）——去掉易混淆字符 0/1/I/L/O/U 的 30 字符表，
# 20 位 ≈ 98 bit 熵；展示时按 5 位一组分块（ABCDE-FGHIJ-KLMNO-PQRST），传输/存储用无连字符规范形式。
PAIR_CODE_ALPHABET = "23456789ABCDEFGHJKMNPQRSTVWXYZ"
PAIR_CODE_LENGTH = 20
PAIR_CODE_GROUP = 5
PAIR_CODE_RE = re.compile(r"^[%s]{%d}$" % (PAIR_CODE_ALPHABET, PAIR_CODE_LENGTH))
_PAIR_CODE_SEP_RE = re.compile(r"[\s\-_]+")
_HOST_V6_RE = re.compile(r"^\[([0-9a-f:.]+)\](?::(\d{1,5}))?$")
_HOST_PORT_RE = re.compile(r"^([a-z0-9](?:[a-z0-9.\-]*[a-z0-9])?)(?::(\d{1,5}))?$")

# 免鉴权的 API 路径（静态页由 server._static 单独放行）
# /api/apk/download：局域网扫码推送手机安装包（Host 白名单仍由 server._host_allowed 把关）
LAN_EXEMPT_API = frozenset({"/api/health", "/api/healthz", "/api/lan/auth", "/api/apk/download"})
# 安卓 APK WebView 本地打包资源域（仅 --lan 模式下允许该 Origin 的跨源直连 CORS）
APK_ORIGIN = "https://appassets.androidplatform.net"
CORS_ALLOWED_ORIGINS = frozenset({APK_ORIGIN})

# 选路优先级：同局域网 IPv4 → IPv6（局域网/公网通用，外网优先）→ 公网 IPv4（兜底，需要公网 IP+端口映射）
CANDIDATE_RANKS = {"lan_ipv4": 0, "global_ipv6": 1, "public_ipv4": 2}
# 虚拟/VPN 网卡（名字或描述）关键字：Wintun(Clash/代理 TUN)、WireGuard、OpenVPN、TAP、vEthernet …
VIRTUAL_ADAPTER_RE = re.compile(
    r"(wintun|wireguard|clash|mihomo|openvpn|tailscale|zerotier|anyconnect|globalprotect|"
    r"easyconnect|sangfor|softether|tap-windows|\btap\b|tunnel|utun\d*|vgate\d*|tun\d+|"
    r"\bvpn\b|vethernet|hyper-v|vmware|virtualbox|virtual|bluetooth|teredo|isatap|"
    r"\bppp\b|\bras\b)",
    re.IGNORECASE)
_ADAPTER_CACHE_TTL = 30.0
_ADAPTER_CACHE = {"at": 0.0, "data": None}
_ADAPTER_CACHE_LOCK = threading.Lock()
_UNSET = object()


def env_lan_enabled(environ=None) -> bool:
    """环境变量 PHOTO_SORTER_LAN 是否为真（1/true/yes/on）。"""
    value = str((environ or os.environ).get(LAN_ENV, "")).strip().lower()
    return value in ("1", "true", "yes", "on")


def generate_pin() -> str:
    """生成随机 6 位数字 PIN（补零）。"""
    return "%06d" % secrets.randbelow(1000000)


def normalize_pair_code(raw) -> str:
    """把用户输入/二维码里的配对码规整成规范形式：去空白/连字符/下划线并转大写。"""
    return _PAIR_CODE_SEP_RE.sub("", str(raw or "").strip().upper())


def is_valid_pair_code(raw) -> bool:
    """是否是当前版本的 20 位高熵长配对码（允许分块连字符输入）。"""
    return bool(PAIR_CODE_RE.fullmatch(normalize_pair_code(raw)))


def generate_pair_code() -> str:
    """生成 20 位高熵长配对码（30 字符表，约 98 bit 熵，规范形式无连字符）。"""
    return "".join(secrets.choice(PAIR_CODE_ALPHABET) for _ in range(PAIR_CODE_LENGTH))


def format_pair_code(raw) -> str:
    """展示用分块格式：20 位 → 5 位一组（ABCDE-FGHIJ-KLMNO-PQRST）；短码/空值原样返回。"""
    code = normalize_pair_code(raw)
    if len(code) == PAIR_CODE_LENGTH:
        return "-".join(code[i:i + PAIR_CODE_GROUP]
                        for i in range(0, PAIR_CODE_LENGTH, PAIR_CODE_GROUP))
    return code


def normalize_ip_text(raw) -> str:
    text = str(raw or "").strip()
    if text.startswith("[") and "]" in text:
        text = text[1:text.index("]")]
    if "%" in text:
        text = text.split("%", 1)[0]
    try:
        ip = ipaddress.ip_address(text)
        if isinstance(ip, ipaddress.IPv6Address) and ip.ipv4_mapped is not None:
            ip = ip.ipv4_mapped
        return str(ip)
    except ValueError:
        return text.lower()


def is_loopback_ip(raw) -> bool:
    """判断来源 IP 是否本机回环（支持 ::ffff:127.0.0.1 与 %zone 后缀）。"""
    text = str(raw or "").strip()
    if not text:
        return False
    if "%" in text:
        text = text.split("%", 1)[0]
    try:
        ip = ipaddress.ip_address(text)
        if isinstance(ip, ipaddress.IPv6Address) and ip.ipv4_mapped is not None:
            ip = ip.ipv4_mapped
        return bool(ip.is_loopback)
    except ValueError:
        return False


def classify_ip(raw):
    """把单个 IP 分成候选类型：lan_ipv4 / global_ipv6 / loopback / None。

    - 私有 IPv4（排除回环、链路本地 169.254、组播、未指定、保留）→ lan_ipv4；
    - 全局单播 IPv6（排除 fe80:: 链路本地、::1、组播、未指定、ULA 等非 global）→ global_ipv6。
    """
    text = str(raw or "").strip().strip("[]")
    if "%" in text:
        text = text.split("%", 1)[0]
    try:
        ip = ipaddress.ip_address(text)
    except ValueError:
        return None
    if isinstance(ip, ipaddress.IPv6Address) and ip.ipv4_mapped is not None:
        ip = ip.ipv4_mapped
    if ip.is_loopback:
        return "loopback"
    if isinstance(ip, ipaddress.IPv4Address):
        if ip.is_link_local or ip.is_multicast or ip.is_unspecified or ip.is_reserved:
            return None
        if ip.is_private:
            return "lan_ipv4"
        return None
    # IPv6：只看全局单播，fe80:: 链路本地与 ULA 都不算候选
    if ip.is_link_local or ip.is_multicast or ip.is_unspecified:
        return None
    if ip.is_global:
        return "global_ipv6"
    return None


def format_direct_url(host: str, port: int, scheme: str = "http") -> str:
    """把主机 + 端口拼成可点击的直连 URL（IPv6 加方括号）。"""
    host = str(host or "").strip()
    if ":" in host and not (host.startswith("[") and host.endswith("]")):
        host = "[%s]" % host
    if int(port or 0) > 0:
        return "%s://%s:%d/" % (scheme, host, int(port))
    return "%s://%s/" % (scheme, host)


def build_address_entries(ips, port: int) -> list[dict]:
    """从一组 IP 候选里筛出可直连地址，按「局域网 IPv4 → 全局 IPv6」排序。"""
    out = []
    seen = set()
    for raw in ips or []:
        kind = classify_ip(raw)
        if kind not in ("lan_ipv4", "global_ipv6"):
            continue
        host = normalize_ip_text(raw)
        if host in seen:
            continue
        seen.add(host)
        out.append({
            "kind": kind,
            "host": host,
            "port": int(port or 0),
            "url": format_direct_url(host, port),
        })
    # 只按「类型优先级」稳定排序，同类型保持探测原始顺序（以前按 host 字典序会把 172.x 排到 192.x 前面）
    out.sort(key=lambda item: CANDIDATE_RANKS.get(item["kind"], 9))
    return out


def _try_socket_ip(family, target):
    sock = None
    try:
        sock = socket.socket(family, socket.SOCK_DGRAM)
        sock.connect(target)
        return sock.getsockname()[0]
    except OSError:
        return None
    finally:
        if sock is not None:
            try:
                sock.close()
            except OSError:
                pass


def _is_172_private(host) -> bool:
    """是否落在 172.16.0.0/12（很多 VPN/TUN 虚拟网卡默认用这段，无网卡信息时按疑似虚拟降级）。"""
    try:
        ip = ipaddress.ip_address(str(host or "").strip())
    except ValueError:
        return False
    return isinstance(ip, ipaddress.IPv4Address) and ip in ipaddress.ip_network("172.16.0.0/12")


def parse_ipconfig_adapters(text: str) -> list[dict]:
    """解析 `ipconfig /all` 文本 → [{'name','description','addresses':[...]}]。

    只认结构：无缩进且以 ':' 结尾的行是网卡标题；缩进的 `Description . . . : x` 是描述；
    含 IPv4/IPv6 字样的行取首个 ':' 之后、'(' 之前的部分当地址。
    """
    adapters: list[dict] = []
    cur = None
    for raw in str(text or "").splitlines():
        line = raw.rstrip()
        if not line.strip():
            continue
        if not line[:1].isspace() and line.endswith(":"):
            cur = {"name": line[:-1].strip(), "description": "", "addresses": []}
            adapters.append(cur)
            continue
        if cur is None:
            continue
        low = line.strip().lower()
        if low.startswith("description") or low.startswith("描述"):
            if ":" in line:
                cur["description"] = line.split(":", 1)[1].strip()
            continue
        if ("ipv4" in low or "ipv6" in low) and ":" in line:
            value = line.split(":", 1)[1].strip().split("(", 1)[0].strip()
            if value:
                cur["addresses"].append(value)
    return adapters


def adapter_is_virtual(adapter) -> bool:
    """网卡名或描述命中 VPN/TUN/虚拟关键字即视为虚拟网卡。"""
    if not isinstance(adapter, dict):
        return False
    haystack = "%s %s" % (adapter.get("name") or "", adapter.get("description") or "")
    return bool(VIRTUAL_ADAPTER_RE.search(haystack))


def detect_local_adapters(timeout: float = 1.8) -> list[dict]:
    """调用 `ipconfig /all` 读取本机网卡（名/描述/地址）；失败或超时返回 []，绝不抛异常。"""
    if os.name != "nt":
        return []
    try:
        proc = subprocess.run(
            ["ipconfig", "/all"], stdout=subprocess.PIPE, stderr=subprocess.DEVNULL,
            timeout=timeout, creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0))
    except Exception:                                           # noqa: BLE001
        return []
    raw = proc.stdout or b""
    text = ""
    for encoding in ("mbcs", "utf-8", "gbk"):
        try:
            text = raw.decode(encoding)
            break
        except (LookupError, UnicodeDecodeError):
            continue
    if not text:
        text = raw.decode("utf-8", "replace")
    return parse_ipconfig_adapters(text)


def local_adapters_cached(ttl: float = _ADAPTER_CACHE_TTL) -> list[dict]:
    """带短缓存的网卡清单（避免每次 /api/lan/info 都起一次 ipconfig）。"""
    now = time.monotonic()
    with _ADAPTER_CACHE_LOCK:
        if _ADAPTER_CACHE["data"] is not None and now - float(_ADAPTER_CACHE["at"]) < ttl:
            return list(_ADAPTER_CACHE["data"])
    data = detect_local_adapters()
    with _ADAPTER_CACHE_LOCK:
        _ADAPTER_CACHE["data"] = list(data)
        _ADAPTER_CACHE["at"] = now
    return list(data)


def _adapter_ip_map(adapters) -> dict:
    out = {}
    for adapter in adapters or []:
        if not isinstance(adapter, dict):
            continue
        for value in adapter.get("addresses") or []:
            key = normalize_ip_text(value)
            if key and key not in out:
                out[key] = adapter
    return out


def detect_local_addresses(port: int = 0, adapters=_UNSET) -> list[dict]:
    """探测本机候选直连地址（私有 IPv4 + 全局 IPv6），过滤链路本地/回环。

    虚拟/VPN 网卡（utun/vgate/Wintun/WireGuard/TAP/Clash…）的地址：只要还有物理网卡候选，
    就直接剔除；一个物理候选都没有时才把虚拟地址放到最后兜底。
    拿不到网卡清单时，172.16.0.0/12 的地址按「疑似虚拟」排在全局 IPv6 之后。
    """
    raw = []

    def add(value):
        if value:
            raw.append(str(value))

    try:
        infos = socket.getaddrinfo(socket.gethostname(), None,
                                   socket.AF_UNSPEC, socket.SOCK_STREAM)
        for family, _type, _proto, _canon, sockaddr in infos:
            if family in (socket.AF_INET, socket.AF_INET6):
                add(sockaddr[0])
    except OSError:
        pass
    # 不真的发包：UDP connect 只让系统选出口地址
    add(_try_socket_ip(socket.AF_INET, ("8.8.8.8", 80)))
    if socket.has_ipv6:
        add(_try_socket_ip(socket.AF_INET6, ("2001:4860:4860::8888", 80)))
    if adapters is _UNSET:
        adapters = local_adapters_cached()
    amap = _adapter_ip_map(adapters)
    physical: list[dict] = []
    virtual: list[dict] = []
    for entry in build_address_entries(raw, port):
        item = dict(entry)
        adapter = amap.get(item["host"])
        if adapter is not None:
            item["virtual"] = adapter_is_virtual(adapter)
            item["rank"] = 3 if item["virtual"] else CANDIDATE_RANKS.get(item["kind"], 9)
        elif item["kind"] == "lan_ipv4" and _is_172_private(item["host"]):
            item["virtual"] = False
            item["rank"] = 2          # 无网卡信息：172.16/12 疑似 VPN/TUN，排在物理 IPv6 之后
        else:
            item["virtual"] = False
            item["rank"] = CANDIDATE_RANKS.get(item["kind"], 9)
        (virtual if item["virtual"] else physical).append(item)
    physical.sort(key=lambda it: it.get("rank", 9))
    virtual.sort(key=lambda it: it.get("rank", 9))
    return physical if physical else virtual


def detect_global_ipv6_addresses(adapters=_UNSET) -> list[str]:
    """探测本机公网/全局单播 IPv6 地址（排除 ::1、fe80:: 链路本地、ULA、组播等非全局地址）。"""
    out: list[str] = []
    for item in detect_local_addresses(0, adapters):
        host = str(item.get("host") or "").strip()
        if item.get("kind") != "global_ipv6" or not host:
            continue
        if classify_ip(host) != "global_ipv6":
            continue
        if host not in out:
            out.append(host)
    return out


def has_global_ipv6(adapters=_UNSET) -> bool:
    """本机当前是否有可用的公网/全局单播 IPv6 地址（用于手机连接第 2 步新手引导）。"""
    return bool(detect_global_ipv6_addresses(adapters))


def candidate_url(entry) -> str:
    if isinstance(entry, dict):
        if entry.get("url"):
            return str(entry["url"])
        return format_direct_url(entry.get("host", ""), entry.get("port", 0))
    return str(entry or "")


def candidate_host(entry) -> str:
    if isinstance(entry, dict):
        if entry.get("host"):
            return str(entry["host"]).strip()
        entry = entry.get("url", "")
    text = str(entry or "").strip()
    if not text:
        return ""
    if "://" in text:
        try:
            return urllib.parse.urlsplit(text).hostname or ""
        except ValueError:
            return ""
    if text.startswith("["):
        end = text.find("]")
        return text[1:end] if end > 0 else text
    if text.count(":") == 1:
        head, tail = text.rsplit(":", 1)
        if tail.isdigit():
            return head
    return text


def classify_public_ipv4(raw):
    """公网可路由 IPv4（排除私有/回环/链路本地/组播/保留/CGNAT 100.64/10）→ 'public_ipv4'。"""
    try:
        ip = ipaddress.ip_address(str(raw or "").strip())
    except ValueError:
        return None
    if not isinstance(ip, ipaddress.IPv4Address):
        return None
    if (ip.is_private or ip.is_loopback or ip.is_link_local or ip.is_multicast
            or ip.is_reserved or ip.is_unspecified):
        return None
    if ip in ipaddress.ip_network("100.64.0.0/10"):
        return None
    return "public_ipv4"


def classify_candidate(entry):
    """候选地址分类；用于选路优先级。"""
    host = candidate_host(entry)
    kind = classify_ip(host)
    if kind:
        return kind
    public_kind = classify_public_ipv4(host)
    if public_kind:
        return public_kind
    if host.lower() == "localhost":
        return "loopback"
    return "other"


def candidate_rank(entry):
    if isinstance(entry, dict):
        if entry.get("virtual"):
            return 3
        rank = entry.get("rank")
        if isinstance(rank, (int, float)) and not isinstance(rank, bool):
            return rank
    kind = classify_candidate(entry)
    if kind == "lan_ipv4":
        return 0
    if kind == "global_ipv6":
        return 1
    if kind == "public_ipv4":
        return 2
    return 2


def rank_candidates(candidates) -> list:
    """稳定排序：局域网 IPv4 优先，其次全局 IPv6，最后其它（域名/回环等）。"""
    items = list(candidates or [])
    return [item for _idx, item in sorted(
        enumerate(items), key=lambda pair: (candidate_rank(pair[1]), pair[0]))]


def _no_proxy_opener():
    return urllib.request.build_opener(urllib.request.ProxyHandler({}))


def probe_direct_url(url: str, timeout: float = 1.5) -> bool:
    """真发 GET <url>/api/health，返回是否可达且 ok。"""
    base = str(url or "").strip()
    if not base:
        return False
    target = base.rstrip("/") + "/api/health"
    try:
        req = urllib.request.Request(target, headers={"Cache-Control": "no-store"})
        with _no_proxy_opener().open(req, timeout=timeout) as resp:
            if resp.status != 200:
                return False
            data = json.loads((resp.read() or b"{}").decode("utf-8", "replace"))
            return bool(isinstance(data, dict) and data.get("ok"))
    except Exception:                                           # noqa: BLE001
        return False


def probe_candidates(candidates, timeout: float = 1.5):
    """按选路优先级并发探测全部候选，返回优先级最高且可达的那一个；全不通返回 None。

    并发（短超时）不会卡在某个假地址/黑洞地址上：整体耗时约等于单个 timeout，
    然后再按「局域网 IPv4 → 全局 IPv6 → 其它」的优先级挑第一个可达结果。
    """
    ranked = rank_candidates(candidates)
    if not ranked:
        return None
    if len(ranked) == 1:
        return ranked[0] if probe_direct_url(candidate_url(ranked[0]), timeout=timeout) else None
    workers = min(8, len(ranked))
    with ThreadPoolExecutor(max_workers=workers, thread_name_prefix="lan-probe") as pool:
        flags = list(pool.map(
            lambda entry: probe_direct_url(candidate_url(entry), timeout=timeout), ranked))
    for ok, entry in zip(flags, ranked):
        if ok:
            return entry
    return None


def api_requires_auth(path: str) -> bool:
    """局域网模式下某条路径是否需要登录 Token。"""
    if not path:
        return False
    if path in LAN_EXEMPT_API:
        return False
    return path == "/api" or path.startswith("/api/")


def _b64url_encode(data: bytes) -> str:
    return base64.urlsafe_b64encode(data).decode("ascii").rstrip("=")


def _b64url_decode(text: str) -> bytes:
    pad = "=" * ((4 - len(text) % 4) % 4)
    return base64.urlsafe_b64decode(text + pad)


def _http_json(method: str, url: str, payload=None, timeout: float = 3.0):
    data = None
    headers = {"Cache-Control": "no-store"}
    if payload is not None:
        data = json.dumps(payload, ensure_ascii=False).encode("utf-8")
        headers["Content-Type"] = "application/json"
    req = urllib.request.Request(url, data=data, headers=headers, method=method)
    try:
        with _no_proxy_opener().open(req, timeout=timeout) as resp:
            raw = resp.read() or b"{}"
            try:
                body = json.loads(raw.decode("utf-8", "replace"))
            except json.JSONDecodeError:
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


class MobileIdentity:
    """手机连接用的持久身份：长高熵配对码 + host_secret + 6 位 PIN。

    落在用户数据目录（`<app_home>/mobile_identity.json`，默认
    `%LOCALAPPDATA%\\PhotoSorter`，绝不进仓库），服务重启后配对码 / PIN 都保持不变：
      - 中转房间过期后，用同一个配对码 + 同一个 host_secret 重新登记 / 续期即可复用原码
        （桥接服务按 code 建房间、按 secret 摘要认主，同码同 secret 会走「更新续期」分支）；
      - 只有手动重置（或该码在公共桥接服务上被别的 secret 占用）才会换新码并重新落盘；
      - Item 112：配对码从 6 位数字升级为 20 位高熵长密钥（约 98 bit 熵）；旧版 6 位数字码
        读盘时自动升级为新长码并落盘（保留 host_secret 与 PIN）。
    只使用标准库；构造时不读写磁盘，load_or_create()/save() 才碰文件。
    """

    FILE_NAME = "mobile_identity.json"
    VERSION = 2

    def __init__(self, home=None, *, clock=None):
        if home is None or str(home).strip() == "":
            raw = str(os.environ.get("PHOTO_SORTER_APP_HOME") or "").strip()
            if raw:
                home = Path(raw).expanduser()
            else:
                base = os.environ.get("LOCALAPPDATA") or str(Path.home() / "AppData" / "Local")
                home = Path(base) / "PhotoSorter"
        self.home = Path(home)
        self.path = self.home / self.FILE_NAME
        self.clock = clock or time.time
        self._lock = threading.RLock()
        self.pair_code = ""
        self.host_secret = ""
        self.pin = ""
        self.loaded = False
        self.last_error = ""

    # ------------------------------------------------------------ 读写
    def _defaults(self):
        return {
            "version": self.VERSION,
            "pair_code": generate_pair_code(),
            "host_secret": secrets.token_hex(16),
            "pin": generate_pin(),
        }

    def load_or_create(self) -> "MobileIdentity":
        """读盘；缺文件/字段损坏则补默认值并落盘。旧版 6 位数字配对码自动升级为长码并落盘。"""
        with self._lock:
            data = {}
            try:
                if self.path.is_file():
                    parsed = json.loads(self.path.read_text(encoding="utf-8"))
                    if isinstance(parsed, dict):
                        data = parsed
            except (OSError, ValueError):
                data = {}
            defaults = self._defaults()
            raw_code = str(data.get("pair_code") or "").strip()
            code = normalize_pair_code(raw_code)
            if not PAIR_CODE_RE.fullmatch(code):
                # 旧 6 位数字码 / 损坏码：直接升级成新的 20 位高熵长配对码
                code = defaults["pair_code"]
            secret = str(data.get("host_secret") or "").strip().lower()
            if not re.fullmatch(r"[0-9a-f]{32,}", secret):
                secret = defaults["host_secret"]
            pin = str(data.get("pin") or "").strip()
            if not PIN_RE.match(pin):
                pin = defaults["pin"]
            try:
                raw_version = int(data.get("version") or 0)
            except (TypeError, ValueError):
                raw_version = 0
            changed = (code != raw_code
                       or secret != str(data.get("host_secret") or "").strip().lower()
                       or pin != str(data.get("pin") or "").strip()
                       or raw_version != self.VERSION)
            self.pair_code, self.host_secret, self.pin = code, secret, pin
            self.loaded = True
            if changed:
                try:
                    self.save()
                except OSError as exc:
                    self.last_error = "写持久身份失败：%s" % exc
            return self

    def save(self) -> None:
        """原子写（先写同目录临时文件再 os.replace），保证不会写出一半损坏的 JSON。"""
        with self._lock:
            payload = {
                "version": self.VERSION,
                "pair_code": self.pair_code,
                "host_secret": self.host_secret,
                "pin": self.pin,
                "updated_at": int(float(self.clock())),
            }
            text = json.dumps(payload, ensure_ascii=False, indent=2) + "\n"
            self.home.mkdir(parents=True, exist_ok=True)
            tmp = self.path.with_name("%s.tmp-%s" % (self.path.name, secrets.token_hex(4)))
            try:
                tmp.write_text(text, encoding="utf-8")
                os.replace(str(tmp), str(self.path))
            finally:
                try:
                    if tmp.exists():
                        tmp.unlink()
                except OSError:
                    pass
            self.last_error = ""

    def update(self, **fields) -> "MobileIdentity":
        """改字段并落盘（只认 pair_code / host_secret / pin）。"""
        with self._lock:
            if "pair_code" in fields:
                code = normalize_pair_code(fields["pair_code"])
                if not PAIR_CODE_RE.fullmatch(code):
                    raise ValueError("配对码必须是 20 位高熵配对密钥（字母/数字，可带分块连字符）")
                self.pair_code = code
            if "host_secret" in fields:
                secret = str(fields["host_secret"] or "").strip().lower()
                if not re.fullmatch(r"[0-9a-f]{32,}", secret):
                    raise ValueError("host_secret 必须是 32 位以上十六进制")
                self.host_secret = secret
            if "pin" in fields:
                pin = str(fields["pin"] or "").strip()
                if not PIN_RE.match(pin):
                    raise ValueError("PIN 必须是 6 位数字")
                self.pin = pin
            self.loaded = True
            self.save()
            return self

    def set_pin(self, pin) -> str:
        """设置自定义 6 位数字 PIN 并原子落盘到 mobile_identity.json。"""
        with self._lock:
            text = str(pin if pin is not None else "").strip()
            if not PIN_RE.match(text):
                raise ValueError("PIN 必须是 6 位数字")
            self.update(pin=text)
            return self.pin

    def reset_pair_code(self) -> str:
        """手动重置配对码：一定换一个与当前不同的 20 位高熵长配对码并落盘。"""
        with self._lock:
            old = self.pair_code
            code = generate_pair_code()
            for _ in range(50):
                if code != old:
                    break
                code = generate_pair_code()
            self.update(pair_code=code)
            return code

    def reset_pin(self) -> str:
        with self._lock:
            old = self.pin
            for _ in range(50):
                pin = generate_pin()
                if pin != old:
                    break
            self.update(pin=pin)
            return pin

    def as_dict(self) -> dict:
        return {"pair_code": self.pair_code, "pair_code_display": format_pair_code(self.pair_code),
                "pin": self.pin, "path": str(self.path),
                "loaded": self.loaded, "last_error": self.last_error}


class LanAccess:
    """一次服务进程内的局域网鉴权/地址探测配置（PIN、签名秘钥只驻内存）。"""

    def __init__(self, enabled=True, port=0, pin=None, secret=None, *,
                 session_ttl=DEFAULT_SESSION_TTL,
                 max_attempts=DEFAULT_MAX_ATTEMPTS,
                 attempt_window=DEFAULT_ATTEMPT_WINDOW,
                 clock=None,
                 candidate_ips=None,
                 extra_ips=None,
                 loopback_trusted=True,
                 hostname=None,
                 bridge_url=None):
        self.enabled = bool(enabled)
        self.pin = str(pin) if pin is not None else generate_pin()
        if not PIN_RE.match(self.pin):
            raise ValueError("局域网 PIN 必须是 6 位数字")
        self.secret = str(secret) if secret else secrets.token_hex(32)
        self.session_ttl = int(session_ttl)
        self.max_attempts = max(1, int(max_attempts))
        self.attempt_window = max(1.0, float(attempt_window))
        self.clock = clock or time.time
        self.loopback_trusted = bool(loopback_trusted)
        self.port = int(port or 0)
        self.candidate_ips = list(candidate_ips) if candidate_ips is not None else None
        self.extra_ips = [str(x) for x in (extra_ips or [])]
        self.hostname = (hostname or socket.gethostname() or "localhost").strip().lower()
        self._bridge_url_override = bridge_url
        self.last_bridge = None
        self.bind_mode = ""
        self._lock = threading.RLock()
        self._failures: dict[str, list[float]] = {}
        self.addresses: list[dict] = []
        self._allowed_ips: set[str] = set()
        self._local_names: set[str] = set()
        self.refresh_addresses(port=self.port)

    # ------------------------------------------------------------ 地址 / Host
    @property
    def bridge_url(self) -> str:
        if self._bridge_url_override is not None:
            return str(self._bridge_url_override or "").strip()
        env = str(os.environ.get(BRIDGE_ENV, "") or "").strip()
        # Item 115：零配置默认使用免费公共信标（ntfy.sh），不绑定任何私人 IP
        return env or public_beacon.DEFAULT_BEACON_URL

    def refresh_addresses(self, port=None) -> list[dict]:
        if port is not None:
            self.port = int(port or 0)
        if not self.enabled:
            self.addresses = []
            self._allowed_ips = set()
            self._local_names = self._base_local_names()
            return self.addresses
        if self.candidate_ips is not None:
            entries = build_address_entries(self.candidate_ips, self.port)
        else:
            entries = detect_local_addresses(self.port)
        if self.extra_ips:
            known = {item["host"] for item in entries}
            for item in build_address_entries(self.extra_ips, self.port):
                if item["host"] not in known:
                    entries.append(item)
                    known.add(item["host"])
        # 稳定排序：探测阶段已把物理地址排在前面、虚拟网卡降到最低（rank），这里只按 rank 稳定排
        entries.sort(key=lambda item: item.get("rank", CANDIDATE_RANKS.get(item["kind"], 9)))
        self.addresses = entries
        self._allowed_ips = {item["host"] for item in entries}
        self._local_names = self._base_local_names()
        return self.addresses

    def _base_local_names(self) -> set[str]:
        names = {"localhost"}
        host = self.hostname
        if host:
            names.add(host)
            short = host.split(".")[0]
            if short:
                names.add(short)
            names.add(host + ".local")
            names.add(short + ".local")
        try:
            fqdn = socket.getfqdn().strip().lower()
            if fqdn:
                names.add(fqdn)
        except OSError:
            pass
        return names

    def host_allowed(self, host_header: str) -> bool:
        """LAN 模式 Host 白名单：本机回环、探测到的局域网 IP、.local 主机名。"""
        host = str(host_header or "").strip().lower()
        if not host:
            return False
        if not self.enabled:
            return bool(re.fullmatch(r"(127\.0\.0\.1|localhost)(:\d{1,5})?", host))
        match = _HOST_V6_RE.fullmatch(host)
        if match:
            raw_ip = match.group(1)
            try:
                ip = ipaddress.ip_address(raw_ip)
            except ValueError:
                return False
            if isinstance(ip, ipaddress.IPv6Address) and ip.ipv4_mapped is not None:
                ip = ip.ipv4_mapped
            if ip.is_loopback:
                return True
            return str(ip) in self._allowed_ips
        # 容忍不带方括号的 ::1（个别手工请求）
        if host in ("::1", "[::1]"):
            return True
        # IPv4 / 主机名（可带端口）
        match = _HOST_PORT_RE.fullmatch(host.rstrip("."))
        if not match:
            return False
        name = match.group(1)
        if name in ("127.0.0.1", "localhost", "::1"):
            return True
        if name in self._allowed_ips:
            return True
        if name in self._local_names:
            return True
        # 只放行本机 .local 主机名（来自主机名/FQDN 推导），不接受任意 .local 别名
        return False

    # ------------------------------------------------------------ 本机免登 / Token
    def is_local_client(self, client_ip) -> bool:
        if not self.loopback_trusted:
            return False
        return is_loopback_ip(client_ip)

    def token_from_headers(self, headers) -> str:
        auth = ""
        cookie_raw = ""
        try:
            auth = str(headers.get("Authorization") or "")
            cookie_raw = str(headers.get("Cookie") or "")
        except Exception:                                       # noqa: BLE001
            pass
        if auth.strip().lower().startswith("bearer "):
            token = auth.split(None, 1)[1].strip()
            if token:
                return token
        if cookie_raw:
            jar = http.cookies.SimpleCookie()
            try:
                jar.load(cookie_raw)
            except http.cookies.CookieError:
                jar = None
            if jar is not None and COOKIE_NAME in jar:
                return jar[COOKIE_NAME].value
            for piece in cookie_raw.split(";"):
                key, _sep, value = piece.strip().partition("=")
                if key == COOKIE_NAME and value:
                    return urllib.parse.unquote(value.strip())
        return ""

    def bearer_token(self, headers) -> str:
        """只取 Authorization: Bearer <token>（不接受 Cookie）。"""
        auth = ""
        try:
            auth = str(headers.get("Authorization") or headers.get("authorization") or "")
        except Exception:                                       # noqa: BLE001
            pass
        if auth.strip().lower().startswith("bearer "):
            token = auth.split(None, 1)[1].strip()
            if token:
                return token
        return ""

    def verify_bearer(self, headers):
        token = self.bearer_token(headers)
        if not token:
            return None
        return self.verify_token(token)

    def cors_origin_allowed(self, origin) -> bool:
        """仅在 --lan 启用且 Origin 是 APK 本地资源域时返回 True（默认模式绝不放开）。"""
        if not self.enabled:
            return False
        return str(origin or "").strip() in CORS_ALLOWED_ORIGINS

    def issue_token(self, now=None) -> str:
        current = float(self.clock() if now is None else now)
        payload = {
            "v": 1,
            "iat": int(current),
            "exp": int(current) + int(self.session_ttl),
            "jti": secrets.token_hex(8),
        }
        raw = json.dumps(payload, separators=(",", ":"), sort_keys=True).encode("utf-8")
        body = _b64url_encode(raw)
        sig = hmac.new(self.secret.encode("utf-8"), body.encode("ascii"),
                       hashlib.sha256).digest()
        return "%s.%s" % (body, _b64url_encode(sig))

    def verify_token(self, token: str):
        if not token or "." not in str(token):
            return None
        try:
            body, sig = str(token).split(".", 1)
            expected = _b64url_encode(hmac.new(
                self.secret.encode("utf-8"), body.encode("ascii"), hashlib.sha256).digest())
            if not hmac.compare_digest(sig, expected):
                return None
            data = json.loads(_b64url_decode(body).decode("utf-8"))
            if not isinstance(data, dict):
                return None
            if float(data.get("exp") or 0) <= float(self.clock()):
                return None
            return data
        except Exception:                                       # noqa: BLE001
            return None

    def is_authorized(self, client_ip, headers) -> bool:
        if self.is_local_client(client_ip):
            return True
        return self.verify_token(self.token_from_headers(headers)) is not None

    def set_pin(self, pin) -> str:
        """运行时修改 6 位 PIN：立即生效，清空错误计数并轮换 Token 签名密钥（旧 Token 立即失效）。"""
        text = str(pin if pin is not None else "").strip()
        if not PIN_RE.match(text):
            raise ValueError("PIN 必须是 6 位数字")
        with self._lock:
            changed = text != self.pin
            self.pin = text
            self._failures.clear()
            if changed:
                # 轮换 Token 签名密钥：改 PIN 后旧 LAN / APK Bearer Token 立即失效
                self.secret = secrets.token_hex(32)
        return text

    # ------------------------------------------------------------ PIN 登录 / 限流
    def _purge_failures(self, now: float) -> None:
        stale = []
        for key, stamps in self._failures.items():
            fresh = [ts for ts in stamps if now - ts < self.attempt_window]
            if fresh:
                self._failures[key] = fresh
            else:
                stale.append(key)
        for key in stale:
            self._failures.pop(key, None)

    def authenticate(self, pin, client_ip):
        """校验 PIN；返回 (ok, info)。失败带 HTTP 状态码（401/429）与剩余次数。"""
        key = normalize_ip_text(client_ip)
        now = float(self.clock())
        candidate = str(pin if pin is not None else "").strip()
        with self._lock:
            self._purge_failures(now)
            failures = self._failures.get(key, [])
            if len(failures) >= self.max_attempts:
                wait = max(1, int(math.ceil(self.attempt_window - (now - failures[0]))))
                return False, {
                    "status": 429,
                    "error": "PIN 尝试过于频繁，请 %d 秒后再试" % wait,
                    "retry_after": wait,
                    "remaining": 0,
                }
            if PIN_RE.match(candidate) and hmac.compare_digest(candidate, self.pin):
                self._failures.pop(key, None)
                token = self.issue_token(now)
                ttl = int(self.session_ttl)
                return True, {
                    "token": token,
                    "expires_in": ttl,
                    "expires_at": int(now) + ttl,
                    "cookie": "%s=%s; Path=/; Max-Age=%d; HttpOnly; SameSite=Lax" % (
                        COOKIE_NAME, token, ttl),
                }
            failures.append(now)
            self._failures[key] = failures
            if len(failures) >= self.max_attempts:
                wait = max(1, int(math.ceil(self.attempt_window)))
                return False, {
                    "status": 429,
                    "error": "PIN 连续输错 %d 次，已锁定，请 %d 秒后再试" % (
                        len(failures), wait),
                    "retry_after": wait,
                    "remaining": 0,
                }
            remaining = self.max_attempts - len(failures)
            return False, {
                "status": 401,
                "error": "PIN 不正确，还可以尝试 %d 次" % remaining,
                "remaining": remaining,
            }

    # ------------------------------------------------------------ 信息 / 桥接
    def bridge_status_payload(self) -> dict:
        url = self.bridge_url
        info = {
            "configured": bool(url),
            "url": url,
            "mode": "ntfy-public" if public_beacon.is_beacon_url(url) else "bridge-http",
            "reachable": None,
            "active_rooms": None,
            "last": None,
        }
        if self.last_bridge:
            last = dict(self.last_bridge)
            last["expired"] = bool(float(last.get("expires_at") or 0)
                                   <= float(self.clock()))
            info["last"] = last
        if public_beacon.is_beacon_url(url):
            # 公共免费信标不走本地 /bridge/health 探活：有未过期登记视为可用
            last = info.get("last") or {}
            info["reachable"] = bool(last and not last.get("expired"))
            return info
        if url:
            try:
                status, data = _http_json("GET", url.rstrip("/") + "/bridge/health",
                                          timeout=0.6)
                if status == 200 and data.get("ok"):
                    info["reachable"] = True
                    info["active_rooms"] = data.get("active_rooms")
                else:
                    info["reachable"] = False
            except Exception:                                   # noqa: BLE001
                info["reachable"] = False
        return info

    def has_global_ipv6(self) -> bool:
        """检测本机是否拥有公网/全局单播 IPv6（排除 ::1 / fe80::；显式 candidate_ips 时按配置判断）。"""
        if self.enabled and self.candidate_ips is not None:
            return any(str(item.get("kind") or "") == "global_ipv6"
                       for item in (self.addresses or []))
        if self.enabled and self.extra_ips:
            if any(str(item.get("kind") or "") == "global_ipv6"
                   for item in (self.addresses or [])):
                return True
        return has_global_ipv6()

    def info_payload(self) -> dict:
        bridge = self.bridge_status_payload()
        return {
            "ok": True,
            "lan": bool(self.enabled),
            "enabled": bool(self.enabled),
            "port": self.port or None,
            "pin": self.pin if self.enabled else "",
            "addresses": [dict(item) for item in self.addresses] if self.enabled else [],
            "address_urls": [item["url"] for item in self.addresses] if self.enabled else [],
            "allowed_ips": sorted(self._allowed_ips) if self.enabled else [],
            "local_hostnames": sorted(self._local_names),
            "session_ttl": self.session_ttl,
            "auth_required": True,
            "bridge": bridge,
            "bind_mode": self.bind_mode,
            "has_global_ipv6": bool(self.has_global_ipv6()),
        }

    def register_bridge(self, bridge_url=None, ttl=None, code=None,
                        timeout: float = 3.0, secret=None) -> dict:
        """把本机候选地址登记到纯搭桥信令服务，返回配对码与连接引导地址。

        `code` / `secret` 传入持久身份的值时，桥接服务上同码同 secret 会走「更新续期」分支，
        服务重启后配对码不变；不传则沿用旧行为随机生成。
        """
        base = str(bridge_url if bridge_url is not None else self.bridge_url or "").strip()
        base = base.rstrip("/")
        if not base:
            raise ValueError("未配置桥接服务地址（设置 PHOTO_SORTER_BRIDGE_URL）")
        if bridge_url is not None:
            self._bridge_url_override = base
        beacon_mode = public_beacon.is_beacon_url(base)
        candidates = [item["url"] for item in self.addresses]
        if not candidates:
            raise ValueError("没有探测到可用的局域网 IPv4 或全局 IPv6 地址")
        try:
            ttl_value = int(ttl) if ttl is not None else DEFAULT_BRIDGE_TTL
        except (TypeError, ValueError):
            raise ValueError("配对码有效期必须是整数秒")
        if ttl_value <= 0:
            ttl_value = DEFAULT_BRIDGE_TTL
        secret = str(secret).strip().lower() if secret else secrets.token_hex(16)
        last_error = "未知错误"
        normalized_code = normalize_pair_code(code)
        for attempt in range(4):
            current_code = normalized_code if (normalized_code and attempt == 0) \
                else generate_pair_code()
            payload = {
                "code": current_code,
                "candidates": candidates,
                "secret": secret,
                "ttl": ttl_value,
            }
            proxy = None
            req_base = base
            if beacon_mode:
                proxy = public_beacon.BeaconBridgeProxy(base)
                try:
                    req_base = proxy.start()
                except Exception as exc:                        # noqa: BLE001
                    last_error = "公共信标本机代理启动失败：%s" % exc
                    break
            try:
                status, data = _http_json("POST", req_base + "/bridge/register", payload,
                                          timeout=timeout)
            except Exception as exc:                            # noqa: BLE001
                last_error = "%s: %s" % (type(exc).__name__, exc)
                break
            finally:
                if proxy is not None:
                    proxy.stop()
            if status == 200 and data.get("ok"):
                now = float(self.clock())
                self.last_bridge = {
                    "url": base,
                    "code": current_code,
                    "candidates": candidates,
                    "registered_at": now,
                    "expires_at": now + ttl_value,
                    "ttl": ttl_value,
                }
                if beacon_mode:
                    connect_url = "photosorter://pair?bridge=%s&code=%s" % (
                        urllib.parse.quote(base, safe=""),
                        urllib.parse.quote(current_code))
                else:
                    connect_url = "%s/connect?bridge=%s&code=%s" % (
                        base,
                        urllib.parse.quote(base, safe=""),
                        urllib.parse.quote(current_code),
                    )
                return {
                    "ok": True,
                    "bridge_url": base,
                    "code": current_code,
                    "candidates": candidates,
                    "expires_in": ttl_value,
                    "expires_at": now + ttl_value,
                    "resolve_url": "%s/bridge/resolve?code=%s" % (
                        base, urllib.parse.quote(current_code)),
                    "connect_url": connect_url,
                }
            last_error = str(data.get("error") or ("HTTP %s" % status))
            if status != 409:
                break
        raise RuntimeError("登记到桥接服务失败：%s" % last_error)


class DualStackThreadingHTTPServer(ThreadingHTTPServer):
    """IPv6 双栈监听（:: 且 IPV6_V6ONLY=0），同时接受 IPv4 连接。"""

    address_family = socket.AF_INET6

    def server_bind(self):
        try:
            self.socket.setsockopt(socket.IPPROTO_IPV6, socket.IPV6_V6ONLY, 0)
        except OSError:
            pass
        super().server_bind()


def make_lan_server(handler_cls, state, port: int = 0, lan=None):
    """建 --lan 模式 HTTP 服务：优先双栈，失败回退 0.0.0.0。"""
    lan = lan or LanAccess(enabled=True, port=port)
    httpd = None
    bind_mode = "dual-stack"
    if socket.has_ipv6:
        try:
            httpd = DualStackThreadingHTTPServer(("::", int(port)), handler_cls)
        except OSError:
            httpd = None
    if httpd is None:
        bind_mode = "ipv4"
        httpd = ThreadingHTTPServer(("0.0.0.0", int(port)), handler_cls)
    httpd.daemon_threads = True
    httpd.app = state                                         # type: ignore[attr-defined]
    httpd.lan = lan                                           # type: ignore[attr-defined]
    lan.bind_mode = bind_mode
    actual_port = int(httpd.server_address[1])
    lan.refresh_addresses(port=actual_port)
    return httpd
