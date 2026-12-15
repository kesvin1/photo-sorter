# 原生加密 UDP 穿透通道协议（`photo-sorter-udp-v1`）

PC 端实现 `udp_tunnel.py` · 供 Android（原生 Java `DatagramChannel` +
`Cipher("AES/GCM/NoPadding")` + `ECDH P-256` / `HKDF-SHA256`）对齐使用。

> 所有多字节整数均为 **大端（Big-Endian / Network Byte Order）**；所有哈希/指纹输出为小写十六进制。
> 授权与只读边界与 WebRTC P2P 完全一致：`ReadOnlyPolicy`（GET/HEAD 只读白名单）+ 唯一放行
> `POST /api/trash`，其余写路由 403 `readonly_mode`；连接密码错误限流复用
> `lan_access.LanAccess.authenticate`（与 WebRTC P2P 共用 `"p2p"` 计数键，5 次/60s）。
> WebRTC `webrtc-host` 保留作为网页/回退通道。

---

## 1. 分层概览

1. **信令（经公网 bridge_server）**：只交换临时 ECDH 公钥、双方 nonce、UDP 候选地址，
   信令类型为 `udp_offer` / `udp_answer` / `udp_ice`（同样受 ≤32KB 与媒体前缀过滤限制）。
2. **原生 UDP 打洞**：双方共享同一棵 P-256 ECDH 密钥 → 派生 `prk_punch`（不含连接密码）→
   `k_punch_c2s` / `k_punch_s2c` 加密轻量 `PUNCH` / `PUNCH_ACK` / `AUTH_FAIL` 帧。
   收到第一个合法 `PUNCH_ACK` 即锁定路径（客户端）；之后每 15s 双向发 `KEEPALIVE`。 
3. **会话流量**：`prk_traffic = HKDF-Extract(salt, Z || 连接密码字节)` 派生 `k_c2s` / `k_s2c`，
   未掌握连接密码的客户端无法解开/构造任何合法流量帧（GCM 认证失败）。
4. **可靠多路复用流协议**：`STREAM_OPEN/DATA/FIN/RST` + `SACK`，MTU 安全分片（明文 ≤1200B），
   滑动窗口默认 128 包（可自适应 64..256，约 150–300KB 在途）+ 快重传/RTO + 防重放 1024 窗口。

---

## 2. UDP 数据报格式

```
+-------------------+-------------------------+------------------+
| nonce (12 bytes)  | ciphertext (N bytes)    | GCM tag (16 B)   |
+-------------------+-------------------------+------------------+
  prefix(4B) || seq(8B BE)     明文帧（≤ MAX_PAYLOAD=1200 字节）
```

- `MAX_PAYLOAD = 1200`（加密前的完整帧字节数；IPv6 最小 MTU 1280 下不触发 IP 分片）
- `MAX_DATAGRAM = 12 + 1200 + 16 = 1228` 字节
- `nonce = prefix(4B) || seq(8B BE)`，`seq` 从 **1** 开始，同一密钥方向每发一包严格 +1（绝不复用 nonce）
- 加密：**AES-256-GCM**，key = 对应方向 `k_punch_*` 或 `k_c2s/k_s2c`（32B），
  nonce = 上述 12B，**AAD = ASCII `"PSU1"`**（4 字节），输出 = 密文 || 16B tag。
- 防重放：每个密钥方向独立维护滑动窗口（PC 端窗口 1024 包 ≥256）：
  - `seq <= 0` 拒绝；`seq > max_seq` 通过并滑动窗口；`max_seq - seq >= 1024` 拒绝（过旧）；
    窗口内已置位 → 重复包丢弃（**先查窗口再解密，解密失败不推进窗口**）。
- 四个独立密钥方向（各有自己的 prefix/seq 空间/防重放窗口）：
  `k_punch_c2s`、`k_punch_s2c`、`k_c2s`、`k_s2c`。
- 加密失败的流量包若属于尚未鉴权的会话 = 客户端连接密码错误：主机调用
  `LanAccess.authenticate("", "p2p")` 记一次失败（401 remaining 递减 → 第 5 次 429 锁定），
  并用 `k_punch_s2c` 加密的 `AUTH_FAIL` 告知客户端；锁定期内即使连接密码正确也拒绝。
- PUNCH 与流量包的 nonce prefix 都由 `prk_punch` 派生（**与连接密码无关**）：prefix 不是秘密，
  只作会话/密钥路由标签；这样才能把连接密码输错的流量包定位到会话并准确限流。

---

## 3. 明文帧格式

所有帧位于 GCM 密文内，第 1 字节为帧类型（`u8`）；下文字段均为大端；
`text` = `u16 长度 + UTF-8 字节`；`headers` = `u16 数量 + N × (text 名, text 值)`。

| 类型 | 值 | 使用密钥 | 布局 |
|---|---|---|---|
| `PUNCH` | `0x01` | `k_punch_*` | `[0x01][u64 token]` |
| `PUNCH_ACK` | `0x02` | `k_punch_*` | `[0x02][u64 token]`（回显收到的 token） |
| `AUTH_FAIL` | `0x03` | `k_punch_s2c` | `[0x03][u16 status][u8 remaining][u32 retry_after]` |
| `STREAM_OPEN` | `0x10` | `k_*` | 见下（请求/响应两种 flavor） |
| `STREAM_DATA` | `0x11` | `k_*` | `[0x11][u32 stream_id][u64 offset][chunk...]`，chunk 1..1187B |
| `STREAM_FIN` | `0x12` | `k_*` | `[0x12][u32 stream_id][u64 total_len]` |
| `STREAM_RST` | `0x13` | `k_*` | `[0x13][u32 stream_id][u16 code]` |
| `SACK` | `0x14` | `k_*` | `[0x14][u64 ack_seq][32B mask]` |
| `KEEPALIVE` | `0x15` | `k_*` | `[0x15]`（无负载） |
| `AUTH` | `0x16` | `k_c2s` | `[0x16][text client_id]` |
| `AUTH_OK` | `0x17` | `k_s2c` | `[0x17][u16 status=200]` |

### STREAM_OPEN（请求，客户端→宿主）
```
u8  0x10
u32 stream_id            （客户端分配，从 1 递增，0 保留）
u8  0x00                 （flavor = 0 请求）
text method              （如 "GET" / "HEAD" / "POST"）
text path                （如 "/api/file?id=big" 或 "/api/trash"）
headers                  （u16 数量 + (text 名, text 值)×N；客户端只传 Range 等少量头）
```
### STREAM_OPEN（响应，宿主→客户端）
```
u8  0x10
u32 stream_id            （回显请求的 stream_id）
u8  0x01                 （flavor = 1 响应）
u16 status               （HTTP 状态码，如 200/206/403）
headers                  （宿主按 p2p_host.ALLOWED_UPSTREAM_HEADERS 过滤后的响应头）
```
### STREAM_DATA / FIN / RST
- 请求体与响应体都用 `STREAM_DATA`，`offset` 为该方向流内字节偏移（从 0 递增），
  单片最大 `MAX_DATA_CHUNK = 1200 - 13 = 1187` 字节（帧头 1+4+8=13）。
- `STREAM_FIN.total_len` = 该方向总字节数；接收端按 `offset` 重组（可乱序/重复），
  收到 FIN 且连续字节数达到 `total_len` 才完成。
- `STREAM_RST.code`：`1=CANCEL`（客户端取消/用户取消）、`2=UPSTREAM_ERROR`、`3=TIMEOUT`、
  `4=PROTOCOL`、`5=TOO_LARGE`。

### SACK（选择确认）
- `ack_seq` (u64) = 本端在**对端→本端**方向上收到的最大包序号（0 表示尚未收到）。
- `mask` 32 字节（256 bit）：`bit i`（`byte[i//8]` 的 `bit (i%8)`，即小端位序）
  = 序号 `ack_seq - i` 的包是否已收到。`bit 0` 对应 `ack_seq` 本身。
  - 例：`ack_seq=1000` 且只收到 1000 和 997 → `mask[0] = 0b00001001 = 0x09`。
- 发送端收到 SACK：`seq > ack_seq` 未确认；`diff=ack_seq-seq < 256` 且对应 bit=1 已确认；
  否则视为空洞 → 约 25ms 宽限后快重传（解决乱序误判）。超过 RTO（约 0.12–1.0s，按 SRTT 自适应）
  自动重传。**重传使用新 seq / 新 nonce（绝不重用 nonce），原 seq 从发送窗口移除**。
- 发送窗口：默认 128 个未确认可靠帧（约 150KB），按 1s 窗口统计自适应 64..256
  （丢包比例高时 ×0.85 下调、低延迟无丢包时 +16 上调；单流丢包只重传缺失包，不把窗口缩死）。
- 数据流多路复用：`stream_id` 独立，宿主每条流一个处理线程（HTTP 上游连接）；
  任一方向按流 FIFO + 轮询调度；取消/RST 清空该流排队帧并立即 abort 上游连接。
- 解锁：`STREAM_OPEN` 的 `path` 必须能放进单个 1200B 帧（超过者客户端本地报错）。

---

## 4. 密钥协商（ECDH P-256 + HKDF-SHA256）

### 4.1 曲线与公钥编码
- 曲线：**NIST P-256 / secp256r1**（素数域 `p = 2^256 - 2^224 + 2^192 + 2^96 - 1`，`a = p-3`，
  `b = 0x5AC635D8...`）。
- 公钥编码：**65 字节未压缩点** `0x04 || X(32B BE) || Y(32B BE)`（与 Java
  `ECPublicKey.getW()` / `PublicFormat.UncompressedPoint` 一致）。
  - Java 解析：`new ECPublicKeySpec(new ECPoint(new BigInteger(1, x), new BigInteger(1, y)), p256Params)`。
  - 必须校验点在曲线上（`y² ≡ x³ + ax + b (mod p)`，坐标 < p，拒绝无穷远点/越界）。
- ECDH 共享密钥 `Z`：**标量乘结果点的 x 坐标，32 字节大端（不足左补 0）**，
  与 Java `KeyAgreement.getInstance("ECDH").generateSecret()` 输出完全一致（RFC 5903 字节序）。
  PC 端由 `EcdhP256` 生成 P-256 密钥对（Windows CNG `ECDH_P256`）并导出私钥标量，
  交叉校验公钥后计算 `Z`。
- 每次会话（每次 `udp_offer`）双方各自生成新的临时 P-256 密钥对，用后即弃。

### 4.2 双方 nonce
- `host_nonce`：16 字节随机，信令中为 **32 位小写 hex 字符串**；
- `client_nonce`：16 字节随机，同上；
- 两者原始字节顺序参与 HKDF：`salt = host_nonce(16B) || client_nonce(16B)`（共 32 字节）。

### 4.3 HKDF-SHA256（RFC 5869）
```
salt        = host_nonce(16B) || client_nonce(16B)
prk_punch   = HMAC-SHA256(key=salt, data=Z)                      # 32B
prk_traffic = HMAC-SHA256(key=salt, data=Z || pin_bytes)         # 连接密码 4-64 位可见 ASCII；123456 旧 6 位向量仍是 6B 不变
```
对每个输出执行 `HKDF-Expand(prk, info=label_ascii, L)`：
```
T(1) = HMAC-SHA256(prk, info || 0x01)
T(2) = HMAC-SHA256(prk, T(1) || info || 0x02)   # L=32 时只用 T(1)，L=4 时取 T(1) 前 4 字节
```

| 输出 | PRK | info（ASCII 字符串） | 长度 |
|---|---|---|---|
| `k_punch_c2s` | `prk_punch` | `photo-sorter-udp-v1/punch-c2s` | 32 |
| `k_punch_s2c` | `prk_punch` | `photo-sorter-udp-v1/punch-s2c` | 32 |
| `k_c2s` | `prk_traffic` | `photo-sorter-udp-v1/traffic-c2s` | 32 |
| `k_s2c` | `prk_traffic` | `photo-sorter-udp-v1/traffic-s2c` | 32 |
| `prefix_punch_c2s` | `prk_punch` | `photo-sorter-udp-v1/nonce-punch-c2s` | 4 |
| `prefix_punch_s2c` | `prk_punch` | `photo-sorter-udp-v1/nonce-punch-s2c` | 4 |
| `prefix_c2s` | `prk_punch` | `photo-sorter-udp-v1/nonce-traffic-c2s` | 4 |
| `prefix_s2c` | `prk_punch` | `photo-sorter-udp-v1/nonce-traffic-s2c` | 4 |

方向约定：`c2s` = 客户端 → PC 宿主；`s2c` = PC 宿主 → 客户端。
公钥指纹：`SHA-256(公钥 65 字节)` 的小写 hex 前 32 个字符（16 字节）。

---

## 5. 信令载荷（经 `bridge_server.py` `/bridge/signal`）

`SIGNAL_TYPES` 新增：`udp_offer`、`udp_answer`、`udp_ice`。与现有信令相同：
POST 体 `{code, from:"client"|"host", to, client_id, payload}`；
host 方向需 `Authorization: Bearer <host_secret>`；单条 ≤32KB；拒绝媒体键/前缀。

- `udp_offer`（客户端 → 宿主）：
  ```json
  {"type":"udp_offer","proto":1,"client_id":"phone-1",
   "pub":"<base64(65B 公钥)>","nonce":"<32 hex chars>",
   "candidates":[{"host":"192.168.1.20","port":51820,"kind":"lan_ipv4"},
                 {"host":"2409:8a00::1234","port":51820,"kind":"global_ipv6"},
                 {"host":"203.0.113.7","port":51820,"kind":"srflx_ipv4"}]}
  ```
- `udp_answer`（宿主 → 客户端）：同样字段 `pub/nonce/candidates`，另带
  `"host_fingerprint":"<32 hex>"`；宿主每次收到新 offer 生成新的临时密钥对。
- `udp_ice`（任一方 → 对方）：`{"type":"udp_ice","proto":1,"candidates":[...]}`，
  STUN srflx 晚到或候选变化时补发（客户端收到后加入打洞目标；宿主收到后加入打洞队列）。
- 宿主 Python 端只轮询宿主信箱（`GET /bridge/signal?role=host&after=`）且**不调用 ack**
  （宿主信箱 ack 归 `webrtc_host.js`，避免误删 WebRTC offer/ice）；客户端收到信令后 ack 自己的 client 信箱。

### 打洞流程
1. 客户端发 `udp_offer`（未收到 answer 时每 ~0.9s 重发同一 offer；重复 offer 宿主重发同一 answer）。
2. 宿主收到 offer 生成会话，回 `udp_answer`，并立即向客户端候选展开的目标并发发 `PUNCH`
   （每个目标 `0x01 + u64 token`，同一轮同一密文复发多目标；IPv4 `srflx_ipv4`/`public_ipv4`
   额外做端口预测 `+1..+12`；IPv6 `global_ipv6`/host 直接打）每 120ms 一轮，直至握手完成或 5s 超时。
3. 客户端收到 answer 同理向宿主候选发 `PUNCH`；收到 `PUNCH` 回 `PUNCH_ACK`（回显 token）；
   **收到第一个 token 匹配的合法 `PUNCH_ACK` 即锁定路径**（记录 peer 地址），停止打洞。
   之后收到任意合法加密包时也会更新 peer 地址（兼容 NAT 端口漂移）。
4. 客户端发送 `AUTH`（`k_c2s` 加密，`client_id`）→ 宿主用自己连接密码派生的 `k_c2s` 解密：
   - 成功：`LanAccess.authenticate(pin, "p2p")`（锁定期则拒）通过 → 回 `AUTH_OK`（`k_s2c` 加密）；
   - 失败：计入连接密码限流，回 `AUTH_FAIL(status, remaining, retry_after)`（`k_punch_s2c` 加密）。
   客户端见 `AUTH_OK` 才进入已连接状态；`AUTH_FAIL` 抛 `PinAuthError`（401/429）。
   丢包时客户端每 ~0.45s 重发 `AUTH`（应用层重试，不走可靠窗口）。
5. 握手完成后双方每 15s 发送 `KEEPALIVE`（可靠窗口外直发，递增 seq）。

---

## 6. 固定跨端互通测试向量（Java Part 2 必须复现）

由 `tests/test_udp_tunnel.py::HkdfEcdhTests.test_fixed_cross_platform_interop_vector` 断言：

```
dA (客户端私钥标量, 32B hex) =
  a228ddd36f532418b1066268d78618c721aa3a828727207bd30184483078046c
dB (宿主私钥标量, 32B hex)   =
  371fc65d9b5d5f809ec686394da0b6b674d51abbe2c20e84e0793910b2db72e3

pubA (客户端 65B 未压缩点) =
  0402fc40524b8e8f00de21ae6a8897f7c1ffea9c17d7031466e3fed5ab825df240
  01fac3e243cbc27f24b98bfca84b14945cb454b3cb82ebc7fc036a86f79432f0
pubB (宿主 65B 未压缩点) =
  0473e10165ae3f4923da482dd575ad66a27df860319c5d1cba0014e163a34adb2a
  a152f4a238aacf9d1b9d402154e70de404c4feeb344221c1fe19764f4cb2d4dc

host_nonce   = 000102030405060708090a0b0c0d0e0f
client_nonce = 101112131415161718191a1b1c1d1e1f
连接密码      = "123456"  (旧 6 位数字示例，ASCII 31 32 33 34 35 36；固定向量不变)

ECDH 共享密钥 Z (x 坐标 32B BE) =
  fb0bac40f0ae1f4780a42453b277b89b00aac5f46175426267c10262f790524e

prk_punch   = 584c70a43448188ef6fc6b92be54996210754afda703a2e261921ff0e07bb77c
prk_traffic = c75fcfe885be7f02d5dfea8bcbbb0fb5a81dcf157f737fdc68ee8130475a0f16

k_punch_c2s = 028a90a8bb3d5af9a1af7fe06f3a3441dd5e5fa53ccf62b32add65b5f5919b02
k_punch_s2c = 5122031a7384482fba262ad50be298a18c445cf208e6a42923bbe872cbdff0ab
k_c2s       = 9715f6fc7a4ce751b8817b524d5ba942005fe098db8a3b8108775cb85bdfafec
k_s2c       = 319dc61f01e4146c8a5c2f49850b02b5c6fed95477759c47f4bb4033fc4a3c8e

prefix_punch_c2s = a5ea12e0
prefix_punch_s2c = e7f9a434
prefix_c2s       = debe9306
prefix_s2c       = 9c19b850

公钥指纹 pubA = ed6df4c626e71f26f810982bb8fd46dc
```

另验证 RFC 5869 Test Case 1 的 HKDF-SHA256（见同测试文件 `test_hkdf_rfc5869_case1`）：
IKM=`0b`×22，salt=`000102030405060708090a0b0c`，info=`f0f1f2f3f4f5f6f7f8f9`，L=42 →
OKM=`3cb25f25faacd57a90434f64d0362f2a2d2d0a90cf1a5a4c5db02d56ecc4c5bf34007208d5b887185865`。

### Java 对齐要点
```java
// 1) 解析 65B 未压缩公钥（去掉 0x04）
BigInteger x = new BigInteger(1, Arrays.copyOfRange(pub, 1, 33));
BigInteger y = new BigInteger(1, Arrays.copyOfRange(pub, 33, 65));
ECPublicKey peer = (ECPublicKey) KeyFactory.getInstance("EC")
    .generatePublic(new ECPublicKeySpec(new ECPoint(x, y), p256Params)); // 先校验在曲线上
// 2) ECDH：输出 32B 大端 x 坐标
KeyAgreement ka = KeyAgreement.getInstance("ECDH");
ka.init(privateKey);
ka.doPhase(peer, true);
byte[] z = ka.generateSecret();                 // 32 字节大端，与向量 Z 完全一致
// 3) HKDF-SHA256（Mac.getInstance("HmacSHA256")，见 §4.3）
// 4) AES-256-GCM：Cipher.getInstance("AES/GCM/NoPadding")
Cipher c = Cipher.getInstance("AES/GCM/NoPadding");
c.init(Cipher.ENCRYPT_MODE, new SecretKeySpec(key, "AES"),
       new GCMParameterSpec(128, nonce12));     // nonce = prefix(4B) || seq(8B BE)
c.updateAAD("PSU1".getBytes(StandardCharsets.US_ASCII));
byte[] cipherAndTag = c.doFinal(frameBytes);    // 输出 = 密文 || 16B tag（同 PC 端）
// 数据报 = nonce12 || cipherAndTag
```
- `BigInteger` 用 `new BigInteger(1, bytes)`（正数）；转回 32 字节固定长度大端时左侧补零。
- 公钥指纹：`MessageDigest.getInstance("SHA-256").digest(pub65)` 转小写 hex 取前 32 字符。
- 防重放与 SACK 掩码位序见 §2 / §3。

---

## 7. PC 端接口与接线

- `udp_tunnel.UdpTunnelHost(upstream_port, pin=..., lan=..., bridge_url=..., code=..., host_secret=...)`：
  `start()/stop()/status_payload()/host_config_payload()`；`UdpPunchHost` 负责绑定
  `0.0.0.0` + `[::]`（尽量同端口）UDP 套接字、STUN（默认 Google / Cloudflare + 国内兜底，
  `PHOTO_SORTER_UDP_STUN` 可覆盖，空串禁用）、候选收集（`lan_access.detect_local_addresses`
  已过滤虚拟网卡）与 `+1..+12` 端口预测。
- `UdpTunnelClient(bridge_url, code, pin, client_id=...)`：
  `connect()`、`request(method, path, headers=None, body=None, timeout=30)`、
  `request_async(...)`（`TunnelRequest.result()/cancel()/received_bytes`）、`cancel_all()`、`close()`、
  `status_payload()`。客户端可并发多线程调用 `request()`。
- `p2p_host.P2PHost`：`start()` 在 `--bridge-url` 时同步拉起 `UdpTunnelHost`（失败不影响 WebRTC 回退），
  `stop()` 同步停止；`status_payload()` 与 `host_config_payload()` 均含 `udp_tunnel` 字段
  （`enabled/port/ports/pubkey_fingerprint/protocol/version/aead/kdf/...`，**不含私钥/host_secret**）。
- `server.py`：`/api/p2p/status` 在未启用 P2P 时也返回 `udp_tunnel` 占位（enabled=false）。
- 协议常量：`MAX_PAYLOAD=1200`、`MAX_DATAGRAM=1228`、`MAX_DATA_CHUNK=1187`、
  `REPLAY_WINDOW=1024`、`SACK_WINDOW=256`、`DEFAULT_SEND_WINDOW=128`。
