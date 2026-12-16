/**
 *
 * 协议实现与 PC 端 udp_tunnel.py / docs/udp_tunnel_protocol.md 完全对齐：
 *   - 信令：经公共免费信标或自建信标 /bridge/signal 交换 udp_offer / udp_answer / udp_ice，及时 /bridge/signal/ack 清 client 信箱；
 *   - 传输：DatagramChannel IPv4 + IPv6 双栈、RFC 5389 STUN Binding 探测 srflx；
 *   - 打洞：向宿主候选地址并发 PUNCH（IPv4 srflx/public 额外 +1..+12 端口预测），首个合法 PUNCH_ACK 锁路；
 *   - 鉴权：AUTH（k_c2s 加密）验 6 位 PIN，支持宿主 AUTH_FAIL(401/429 remaining/retry_after) 回传；
 *   - 流量：AES-256-GCM（AAD=PSU1），15s KEEPALIVE，SACK 256bit + 滑动窗口 128(64..256 自适应) + 快重传/RTO，
 *     STREAM_OPEN / DATA(≤1187B) / FIN / RST 多路复用流。
 *
 * 本类不依赖任何 Android 类（纯 JDK API），既编译进 APK，也能在 PC 上用 JDK 17 直接与 udp_tunnel.py 回环互通实测。
 */
package com.photosorter.mobile;

import java.io.ByteArrayOutputStream;
import java.io.IOException;
import java.io.InputStream;
import java.io.OutputStream;
import java.net.DatagramSocket;
import java.net.HttpURLConnection;
import java.net.Inet4Address;
import java.net.Inet6Address;
import java.net.InetAddress;
import java.net.InetSocketAddress;
import java.net.NetworkInterface;
import java.net.Proxy;
import java.net.SocketAddress;
import java.net.StandardProtocolFamily;
import java.net.StandardSocketOptions;
import java.net.URL;
import java.net.URLEncoder;
import java.nio.ByteBuffer;
import java.nio.channels.DatagramChannel;
import java.nio.charset.StandardCharsets;
import java.security.SecureRandom;
import java.util.ArrayDeque;
import java.util.ArrayList;
import java.util.Arrays;
import java.util.Collections;
import java.util.Deque;
import java.util.Enumeration;
import java.util.HashMap;
import java.util.HashSet;
import java.util.Iterator;
import java.util.LinkedHashMap;
import java.util.LinkedHashSet;
import java.util.List;
import java.util.Locale;
import java.util.Map;
import java.util.Set;
import java.util.TreeMap;
import java.util.concurrent.ConcurrentHashMap;
import java.util.concurrent.CountDownLatch;
import java.util.concurrent.TimeUnit;

public final class NativeUdpTunnel {
    public static final String STATE_IDLE = "idle";
    public static final String STATE_STARTING = "starting";
    public static final String STATE_STUN = "stun";
    public static final String STATE_SIGNALING = "signaling";
    public static final String STATE_PUNCHING = "punching";
    public static final String STATE_AUTHENTICATING = "authenticating";
    public static final String STATE_CONNECTED = "connected";
    public static final String STATE_FAILED = "failed";
    public static final String STATE_AUTH_FAILED = "auth_failed";
    public static final String STATE_CLOSED = "closed";

    static final String[] DEFAULT_STUN_SERVERS = new String[] {
            "stun:stun.l.google.com:19302",
            "stun:stun.cloudflare.com:3478",
            "stun:stun.miwifi.com:3478",
            "stun:stun.chat.bilibili.com:3478",
            "stun:stun.hitv.com:3478",
    };

    static final int PROTOCOL_VERSION = 1;
    static final int FRAME_PUNCH = 0x01;
    static final int FRAME_PUNCH_ACK = 0x02;
    static final int FRAME_AUTH_FAIL = 0x03;
    static final int FRAME_STREAM_OPEN = 0x10;
    static final int FRAME_STREAM_DATA = 0x11;
    static final int FRAME_STREAM_FIN = 0x12;
    static final int FRAME_STREAM_RST = 0x13;
    static final int FRAME_SACK = 0x14;
    static final int FRAME_KEEPALIVE = 0x15;
    static final int FRAME_AUTH = 0x16;
    static final int FRAME_AUTH_OK = 0x17;
    static final int RST_CANCEL = 1;
    static final int RST_UPSTREAM_ERROR = 2;
    static final int RST_TIMEOUT = 3;
    static final int RST_PROTOCOL = 4;
    static final int RST_TOO_LARGE = 5;
    static final int MAX_STREAM_QUEUE = 48;
    static final int MAX_CANDIDATES = 32;
    static final int MAX_REQUEST_BODY = 32 * 1024 * 1024;
    static final long MAX_RESPONSE_BODY = 64L * 1024 * 1024;
    static final int PORT_PREDICT_COUNT = 12;
    static final int STUN_MAGIC = 0x2112A442;
    static final int STUN_ATTR_MAPPED_ADDRESS = 0x0001;
    static final int STUN_ATTR_XOR_MAPPED_ADDRESS = 0x0020;

    private final String[] stunServers;
    private volatile long connectTimeoutMs = 11000L;
    private volatile int punchTimeoutMs = 4000;
    private volatile int authTimeoutMs = 5000;
    private volatile int keepaliveIntervalMs = 15000;
    private volatile int sendWindowDefault = 128;
    private volatile int replayWindowSize = TunnelCrypto.REPLAY_WINDOW;

    private final Object controlLock = new Object();
    private volatile long generation = 0;
    private volatile String state = STATE_IDLE;
    private volatile String lastError = "";
    private volatile boolean codeInvalid = false;
    private volatile int authStatus = 0;
    private volatile int authRemaining = 0;
    private volatile int authRetryAfter = 0;
    private volatile boolean connected = false;
    private volatile boolean authOk = false;
    private volatile int proxyPort = 0;
    private volatile String proxyToken = "";
    private volatile Listener listener;
    private volatile String bridgeUrl = "";
    private volatile String code = "";
    private volatile String pin = "";
    private volatile String clientId = "";
    private volatile String peerText = "";
    private volatile long connectedAtMs = 0;

    private volatile boolean channelsRunning = false;
    private volatile DatagramChannel channelV4;
    private volatile DatagramChannel channelV6;
    private volatile Session activeSession;
    private final ConcurrentHashMap<String, StunWaiter> pendingStun =
            new ConcurrentHashMap<>();
    private final List<Thread> rxThreads = Collections.synchronizedList(new ArrayList<Thread>());
    private volatile Thread connectThread;

    public NativeUdpTunnel() {
        this(DEFAULT_STUN_SERVERS);
    }

    public NativeUdpTunnel(String... stunServers) {
        if (stunServers == null) {
            this.stunServers = new String[0];
        } else {
            List<String> list = new ArrayList<>();
            for (String s : stunServers) {
                if (s != null && !s.trim().isEmpty()) list.add(s.trim());
            }
            this.stunServers = list.toArray(new String[0]);
        }
    }

    // ------------------------------------------------------------------ 配置 / 状态
    /** 隧道状态变化回调（MainActivity 转成 WebView JS 事件；可选）。 */
    public interface Listener {
        void onState(String state, String statusJson);
    }

    public void setListener(Listener l) {
        this.listener = l;
    }

    public void setProxyPort(int port) {
        this.proxyPort = port;
    }

    public int getProxyPort() {
        return proxyPort;
    }

    public void setProxyToken(String token) {
        this.proxyToken = token == null ? "" : token;
    }

    public String getProxyToken() {
        return proxyToken == null ? "" : proxyToken;
    }

    private void notifyListener() {
        Listener l = listener;
        if (l == null) return;
        String st = state;
        String json;
        try {
            json = statusJson();
        } catch (Exception e) {
            return;
        }
        try {
            l.onState(st, json);
        } catch (Exception ignored) {
        }
    }

    public void setConnectTimeoutMs(long ms) {
        this.connectTimeoutMs = Math.max(2000L, ms);
    }

    public void setPunchTimeoutMs(int ms) {
        this.punchTimeoutMs = Math.max(300, ms);
    }

    public void setAuthTimeoutMs(int ms) {
        this.authTimeoutMs = Math.max(500, ms);
    }

    public void setKeepaliveIntervalMs(int ms) {
        this.keepaliveIntervalMs = Math.max(1000, ms);
    }

    public void setSendWindow(int window) {
        this.sendWindowDefault = Math.max(64, Math.min(256, window));
    }

    public String getState() {
        return state;
    }

    public boolean isConnected() {
        return connected;
    }

    public boolean isAuthOk() {
        return authOk;
    }

    public boolean isReady() {
        Session s = activeSession;
        return connected && authOk && s != null && !s.closed;
    }

    public String getLastError() {
        return lastError == null ? "" : lastError;
    }

    public String getBridgeUrl() {
        return bridgeUrl;
    }

    public String getCode() {
        return code;
    }

    public String getPin() {
        return pin;
    }

    public String getClientId() {
        return clientId;
    }

    private static long now() {
        return System.currentTimeMillis();
    }

    private static void sleepQuiet(long ms) {
        try {
            Thread.sleep(Math.max(1, ms));
        } catch (InterruptedException e) {
            Thread.currentThread().interrupt();
        }
    }

    private boolean genValid(long gen) {
        return generation == gen;
    }

    private static String normalizeBridge(String raw) {
        String text = raw == null ? "" : raw.trim();
        while (text.endsWith("/")) text = text.substring(0, text.length() - 1);
        if (text.isEmpty()) return "";
        if (!text.toLowerCase(Locale.ROOT).startsWith("http://")
                && !text.toLowerCase(Locale.ROOT).startsWith("https://")) {
            text = "http://" + text;
        }
        return text;
    }

    // ------------------------------------------------------------------ 生命周期
    public boolean connectAsync(String bridgeUrlText, String codeText, String pinText,
                                String clientIdText) {
        String b = normalizeBridge(bridgeUrlText);
        // Item 112：长配对码允许分块连字符/空白输入，统一去掉分隔符并转大写
        String c = codeText == null ? "" : codeText.trim().toUpperCase(Locale.ROOT)
                .replace("-", "").replace("_", "").replace(" ", "");
        String p = pinText == null ? "" : pinText.trim();
        String cid = clientIdText == null ? "" : clientIdText.trim();
        if (cid.isEmpty() || !cid.matches("[\\w.-]{1,64}")) {
            cid = "android-" + TunnelCrypto.hex(TunnelCrypto.randomBytes(6));
        }
        if (b.isEmpty() || c.isEmpty()) {
            synchronized (controlLock) {
                generation += 1;
                teardownLocked();
                state = STATE_FAILED;
                lastError = "缺少桥接服务地址或配对码";
                codeInvalid = false;
                authStatus = 0;
                authRemaining = 0;
                authRetryAfter = 0;
                connected = false;
                authOk = false;
            }
            return false;
        }
        final long gen;
        synchronized (controlLock) {
            gen = ++generation;
            teardownLocked();
            this.bridgeUrl = b;
            this.code = c;
            this.pin = p;
            this.clientId = cid;
            this.lastError = "";
            this.codeInvalid = false;
            this.authStatus = 0;
            this.authRemaining = 0;
            this.authRetryAfter = 0;
            this.connected = false;
            this.authOk = false;
            this.peerText = "";
            this.connectedAtMs = 0;
            this.state = STATE_STARTING;
            Thread t = new Thread(new Runnable() {
                @Override
                public void run() {
                    runConnect(gen);
                }
            }, "native-udp-connect-" + gen);
            t.setDaemon(true);
            connectThread = t;
            t.start();
        }
        notifyListener();
        return true;
    }

    public void close() {
        synchronized (controlLock) {
            generation += 1;
            teardownLocked();
            state = STATE_CLOSED;
            connected = false;
            authOk = false;
            peerText = "";
            connectedAtMs = 0;
            lastError = "";
            codeInvalid = false;
            authStatus = 0;
            authRemaining = 0;
            authRetryAfter = 0;
        }
        notifyListener();
    }

    private void teardownLocked() {
        channelsRunning = false;
        Session s = activeSession;
        activeSession = null;
        if (s != null) {
            try {
                s.close();
            } catch (Exception ignored) {
            }
        }
        for (StunWaiter waiter : pendingStun.values()) {
            try {
                waiter.latch.countDown();
            } catch (Exception ignored) {
            }
        }
        pendingStun.clear();
        DatagramChannel v4 = channelV4;
        DatagramChannel v6 = channelV6;
        channelV4 = null;
        channelV6 = null;
        if (v4 != null) {
            try {
                v4.close();
            } catch (Exception ignored) {
            }
        }
        if (v6 != null) {
            try {
                v6.close();
            } catch (Exception ignored) {
            }
        }
        List<Thread> threads;
        synchronized (rxThreads) {
            threads = new ArrayList<>(rxThreads);
            rxThreads.clear();
        }
        long deadline = now() + 600;
        for (Thread t : threads) {
            if (t == null || t == Thread.currentThread()) continue;
            try {
                long left = deadline - now();
                if (left > 0) t.join(left);
            } catch (InterruptedException ignored) {
                Thread.currentThread().interrupt();
            }
        }
    }

    private void teardownKeepingState() {
        // 关闭当前会话/套接字但保留 state 字段（用于 fail 后保留 failed/auth_failed 状态）
        channelsRunning = false;
        Session s = activeSession;
        activeSession = null;
        if (s != null) {
            try {
                s.close();
            } catch (Exception ignored) {
            }
        }
        for (StunWaiter waiter : pendingStun.values()) {
            try {
                waiter.latch.countDown();
            } catch (Exception ignored) {
            }
        }
        pendingStun.clear();
        DatagramChannel v4 = channelV4;
        DatagramChannel v6 = channelV6;
        channelV4 = null;
        channelV6 = null;
        if (v4 != null) {
            try {
                v4.close();
            } catch (Exception ignored) {
            }
        }
        if (v6 != null) {
            try {
                v6.close();
            } catch (Exception ignored) {
            }
        }
        List<Thread> threads;
        synchronized (rxThreads) {
            threads = new ArrayList<>(rxThreads);
            rxThreads.clear();
        }
        long deadline = now() + 400;
        for (Thread t : threads) {
            if (t == null || t == Thread.currentThread()) continue;
            try {
                long left = deadline - now();
                if (left > 0) t.join(left);
            } catch (InterruptedException ignored) {
                Thread.currentThread().interrupt();
            }
        }
    }

    private void setStateIf(long gen, String newState) {
        boolean changed = false;
        synchronized (controlLock) {
            if (generation == gen && !newState.equals(state)) {
                state = newState;
                changed = true;
            }
        }
        if (changed) notifyListener();
    }

    private void fail(long gen, String newState, String error, boolean invalidCode,
                      int status, int remaining, int retryAfter) {
        synchronized (controlLock) {
            if (generation != gen) return;
            teardownKeepingState();
            this.state = newState;
            this.lastError = error == null ? "" : error;
            this.codeInvalid = invalidCode;
            this.authStatus = status;
            this.authRemaining = remaining;
            this.authRetryAfter = retryAfter;
            this.connected = false;
            this.authOk = false;
            this.peerText = "";
            this.connectedAtMs = 0;
        }
        notifyListener();
    }

    /** 运行时隧道失活/发送连续失败/重传耗尽：清理会话置 failed 并通知 JS 重连。 */
    private void handleSessionDead(Session s, String reason) {
        synchronized (controlLock) {
            if (generation != s.gen || activeSession != s) return;
            teardownKeepingState();
            state = STATE_FAILED;
            lastError = reason == null ? "原生 UDP 隧道已断开" : reason;
            codeInvalid = false;
            authStatus = 0;
            authRemaining = 0;
            authRetryAfter = 0;
            connected = false;
            authOk = false;
            peerText = "";
            connectedAtMs = 0;
        }
        notifyListener();
    }

    // ------------------------------------------------------------------ 连接主流程
    private void runConnect(final long gen) {
        long deadline = now() + connectTimeoutMs;
        try {
            if (!genValid(gen)) return;
            openChannels(gen);
            if (!genValid(gen)) return;
            setStateIf(gen, STATE_STUN);
            Map<String, Srflx> srflxMap = new LinkedHashMap<>();
            if (stunServers.length > 0) {
                srflxMap = probeStun(gen, deadline);
            }
            if (!genValid(gen)) return;
            List<Candidate> localCandidates = buildLocalCandidates(srflxMap);
            setStateIf(gen, STATE_SIGNALING);
            long cursor = syncClientMailbox(gen);
            if (!genValid(gen)) return;
            if (cursor < 0) {
                fail(gen, STATE_FAILED, "配对码不存在或已过期", true, 404, 0, 0);
                return;
            }
            TunnelCrypto.Identity identity = TunnelCrypto.generateIdentity();
            byte[] clientNonce = TunnelCrypto.randomBytes(16);
            long offerDue = 0;
            Map<String, Object> answer = null;
            List<Candidate> peerCandidates = new ArrayList<>();
            int mediaRegen = 0;
            while (now() < deadline && answer == null) {
                if (!genValid(gen)) return;
                long t = now();
                if (t >= offerDue) {
                    String offerJson = buildOfferJson(identity, clientNonce, localCandidates);
                    if (hasMediaMarker(offerJson) && mediaRegen < 8) {
                        mediaRegen += 1;
                        identity = TunnelCrypto.generateIdentity();
                        clientNonce = TunnelCrypto.randomBytes(16);
                        continue;
                    }
                    HttpResult hr = postSignal(buildOfferPayload(identity, clientNonce,
                            localCandidates), 3000);
                    if (!genValid(gen)) return;
                    if (hr.status == 404) {
                        fail(gen, STATE_FAILED, "配对码不存在或已过期", true, 404, 0, 0);
                        return;
                    }
                    if (hr.status == 400 && (hr.body.contains("媒体")
                            || hr.body.toLowerCase(Locale.ROOT).contains("media"))) {
                        if (mediaRegen < 8) {
                            mediaRegen += 1;
                            identity = TunnelCrypto.generateIdentity();
                            clientNonce = TunnelCrypto.randomBytes(16);
                            offerDue = 0;
                            continue;
                        }
                    }
                    if (hr.status == 429 && hr.body.contains("队列")) {
                        lastError = "桥接信令队列暂时已满，正在重试";
                    }
                    offerDue = t + 900;
                }
                SignalBatch batch = pollSignals(cursor, 2000);
                if (!genValid(gen)) return;
                if (batch == null || batch.codeInvalid) {
                    fail(gen, STATE_FAILED, "配对码不存在或已过期", true, 404, 0, 0);
                    return;
                }
                cursor = batch.cursor;
                for (SignalMessage msg : batch.messages) {
                    if (msg.payload == null) continue;
                    String type = MiniJson.str(msg.payload, "type", "")
                            .toLowerCase(Locale.ROOT);
                    if ("udp_answer".equals(type) && answer == null) {
                        if ("client".equalsIgnoreCase(msg.from)) continue;
                        answer = msg.payload;
                    } else if ("udp_ice".equals(type)) {
                        appendCandidates(peerCandidates,
                                parseCandidates(MiniJson.list(msg.payload, "candidates"),
                                        null, MAX_CANDIDATES),
                                MAX_CANDIDATES);
                    }
                }
                if (answer == null) sleepQuiet(40);
            }
            if (answer == null) {
                fail(gen, STATE_FAILED, "等待 udp_answer 超时", false, 0, 0, 0);
                return;
            }
            if (!genValid(gen)) return;
            byte[] hostPub;
            byte[] hostNonce;
            try {
                hostPub = TunnelCrypto.base64Decode(MiniJson.str(answer, "pub", ""));
                if (hostPub.length != 65) {
                    throw new TunnelCrypto.CryptoFailure("公钥长度非法");
                }
                hostNonce = TunnelCrypto.fromHex(MiniJson.str(answer, "nonce", ""));
                if (hostNonce.length != 16) {
                    throw new TunnelCrypto.CryptoFailure("nonce 长度非法");
                }
            } catch (Exception e) {
                fail(gen, STATE_FAILED, "udp_answer 字段非法：" + e.getMessage(), false, 0, 0, 0);
                return;
            }
            appendCandidates(peerCandidates,
                    parseCandidates(MiniJson.list(answer, "candidates"), null, MAX_CANDIDATES),
                    MAX_CANDIDATES);
            if (peerCandidates.isEmpty()) {
                fail(gen, STATE_FAILED, "udp_answer 没有可用候选地址", false, 0, 0, 0);
                return;
            }
            byte[] shared;
            try {
                shared = TunnelCrypto.sharedSecret(identity, hostPub);
            } catch (Exception e) {
                fail(gen, STATE_FAILED, "udp_answer 公钥非法：" + e.getMessage(), false, 0, 0, 0);
                return;
            }
            TunnelCrypto.SessionKeys keys;
            try {
                keys = TunnelCrypto.deriveSessionKeys(shared, pin, hostNonce, clientNonce);
            } catch (Exception e) {
                fail(gen, STATE_FAILED, "会话密钥派生失败：" + e.getMessage(), false, 0, 0, 0);
                return;
            }
            Session session = new Session(gen, keys);
            synchronized (controlLock) {
                if (generation != gen) {
                    session.close();
                    return;
                }
                activeSession = session;
            }
            session.start();
            setStateIf(gen, STATE_PUNCHING);
            long punchDeadline = Math.min(deadline, now() + punchTimeoutMs);
            long nextPunch = 0;
            long nextPoll = 0;
            while (now() < punchDeadline && !session.pathLocked) {
                if (!genValid(gen)) return;
                long t = now();
                if (t >= nextPunch) {
                    List<InetSocketAddress> targets = expandPunchTargets(peerCandidates);
                    if (!targets.isEmpty()) session.sendPunchRound(targets);
                    nextPunch = t + 120;
                }
                if (t >= nextPoll) {
                    SignalBatch iceBatch = pollSignals(cursor, 2000);
                    if (!genValid(gen)) return;
                    if (iceBatch == null || iceBatch.codeInvalid) {
                        fail(gen, STATE_FAILED, "配对码不存在或已过期", true, 404, 0, 0);
                        return;
                    }
                    cursor = iceBatch.cursor;
                    for (SignalMessage msg : iceBatch.messages) {
                        if (msg.payload == null) continue;
                        if ("udp_ice".equals(MiniJson.str(msg.payload, "type", "")
                                .toLowerCase(Locale.ROOT))) {
                            appendCandidates(peerCandidates,
                                    parseCandidates(MiniJson.list(msg.payload, "candidates"),
                                            null, MAX_CANDIDATES),
                                    MAX_CANDIDATES);
                        }
                    }
                    nextPoll = t + 150;
                }
                sleepQuiet(8);
            }
            if (!session.pathLocked) {
                fail(gen, STATE_FAILED, "UDP 打洞失败：未收到合法 PUNCH_ACK", false, 0, 0, 0);
                return;
            }
            setStateIf(gen, STATE_AUTHENTICATING);
            long authDeadline = Math.min(deadline, now() + authTimeoutMs);
            long nextAuth = 0;
            while (now() < authDeadline) {
                if (!genValid(gen)) return;
                AuthFailInfo failInfo = session.authFail;
                if (failInfo != null) {
                    fail(gen, STATE_AUTH_FAILED, authFailMessage(failInfo), false,
                            failInfo.status, failInfo.remaining, failInfo.retryAfter);
                    return;
                }
                if (session.authOk) break;
                long t = now();
                if (t >= nextAuth) {
                    session.sendAuthDirect(clientId);
                    nextAuth = t + 450;
                }
                sleepQuiet(8);
            }
            AuthFailInfo lateFail = session.authFail;
            if (lateFail != null) {
                fail(gen, STATE_AUTH_FAILED, authFailMessage(lateFail), false,
                        lateFail.status, lateFail.remaining, lateFail.retryAfter);
                return;
            }
            if (!session.authOk) {
                fail(gen, STATE_FAILED, "PIN 鉴权超时", false, 0, 0, 0);
                return;
            }
            if (!genValid(gen)) return;
            synchronized (controlLock) {
                if (generation != gen) return;
                session.markConnected();
                connected = true;
                authOk = true;
                connectedAtMs = now();
                peerText = session.peerText();
                state = STATE_CONNECTED;
            }
            notifyListener();
        } catch (Throwable t) {
            if (genValid(gen)) {
                String msg = t.getMessage();
                if (msg == null || msg.isEmpty()) msg = t.getClass().getSimpleName();
                fail(gen, STATE_FAILED, "原生 UDP 隧道异常：" + msg, false, 0, 0, 0);
            }
        }
    }

    private static String authFailMessage(AuthFailInfo info) {
        if (info.status == 429) {
            return "PIN 尝试过于频繁，请 " + Math.max(1, info.retryAfter) + " 秒后再试";
        }
        return "PIN 不正确，还可以尝试 " + Math.max(0, info.remaining) + " 次";
    }

    // ------------------------------------------------------------------ UDP 套接字 / 收包
    private void openChannels(final long gen) throws IOException {
        DatagramChannel v4 = null;
        DatagramChannel v6 = null;
        try {
            v4 = DatagramChannel.open(StandardProtocolFamily.INET);
            v4.bind(new InetSocketAddress(InetAddress.getByAddress(new byte[4]), 0));
            v4.configureBlocking(true);
            configureBuffers(v4);
        } catch (Exception e) {
            if (v4 != null) {
                try {
                    v4.close();
                } catch (Exception ignored) {
                }
                v4 = null;
            }
        }
        try {
            v6 = DatagramChannel.open(StandardProtocolFamily.INET6);
            v6.bind(new InetSocketAddress(InetAddress.getByAddress(new byte[16]), 0));
            v6.configureBlocking(true);
            configureBuffers(v6);
        } catch (Exception e) {
            if (v6 != null) {
                try {
                    v6.close();
                } catch (Exception ignored) {
                }
                v6 = null;
            }
        }
        if (v4 == null && v6 == null) {
            throw new IOException("无法绑定 IPv4/IPv6 UDP 套接字");
        }
        synchronized (controlLock) {
            if (generation != gen) {
                if (v4 != null) try { v4.close(); } catch (Exception ignored) {}
                if (v6 != null) try { v6.close(); } catch (Exception ignored) {}
                return;
            }
            channelV4 = v4;
            channelV6 = v6;
            channelsRunning = true;
        }
        if (v4 != null) startRxThread(gen, v4, "v4");
        if (v6 != null) startRxThread(gen, v6, "v6");
    }

    private static void configureBuffers(DatagramChannel ch) {
        try {
            ch.setOption(StandardSocketOptions.SO_RCVBUF, 1 << 20);
        } catch (Exception ignored) {
        }
        try {
            ch.setOption(StandardSocketOptions.SO_SNDBUF, 1 << 20);
        } catch (Exception ignored) {
        }
    }

    private void startRxThread(final long gen, final DatagramChannel ch, String tag) {
        Thread thread = new Thread(new Runnable() {
            @Override
            public void run() {
                rxLoop(gen, ch);
            }
        }, "native-udp-rx-" + tag + "-" + gen);
        thread.setDaemon(true);
        synchronized (rxThreads) {
            rxThreads.add(thread);
        }
        thread.start();
    }

    private void rxLoop(long gen, DatagramChannel ch) {
        ByteBuffer buf = ByteBuffer.allocate(65536);
        while (generation == gen && ch.isOpen()) {
            buf.clear();
            SocketAddress sa;
            try {
                sa = ch.receive(buf);
            } catch (Exception e) {
                if (generation != gen || !ch.isOpen()) break;
                continue;
            }
            if (sa == null) continue;
            buf.flip();
            byte[] data = new byte[buf.remaining()];
            buf.get(data);
            if (data.length == 0) continue;
            if (!(sa instanceof InetSocketAddress)) continue;
            try {
                handleIncoming(gen, data, (InetSocketAddress) sa);
            } catch (Throwable ignored) {
            }
        }
    }

    private void handleIncoming(long gen, byte[] data, InetSocketAddress src) {
        if (isStunMessage(data)) {
            String txid = TunnelCrypto.hex(Arrays.copyOfRange(data, 8, 20));
            StunWaiter waiter = pendingStun.get(txid);
            if (waiter != null) {
                try {
                    waiter.result = parseStunBindingResponse(data,
                            Arrays.copyOfRange(data, 8, 20));
                } catch (Exception ignored) {
                }
                waiter.latch.countDown();
                return;
            }
        }
        Session s = activeSession;
        if (s == null || s.gen != gen || s.closed) return;
        s.onDatagram(data, src);
    }

    private boolean sendTo(InetSocketAddress addr, byte[] data) {
        if (addr == null || data == null || data.length == 0) return false;
        InetAddress ip = addr.getAddress();
        DatagramChannel ch;
        if (ip instanceof Inet6Address) {
            ch = channelV6 != null ? channelV6 : channelV4;
        } else {
            ch = channelV4 != null ? channelV4 : channelV6;
        }
        if (ch == null || !ch.isOpen()) return false;
        try {
            synchronized (ch) {
                int n = ch.send(ByteBuffer.wrap(data), addr);
                return n == data.length;
            }
        } catch (Exception e) {
            return false;
        }
    }

    // ------------------------------------------------------------------ STUN (RFC 5389)
    private static final class StunWaiter {
        final CountDownLatch latch = new CountDownLatch(1);
        volatile Srflx result;
    }

    private static final class Srflx {
        String family;
        String ip;
        int port;
    }

    private static boolean isStunMessage(byte[] data) {
        return data != null && data.length >= 20 && (data[0] & 0xC0) == 0
                && (data[4] & 0xFF) == 0x21 && (data[5] & 0xFF) == 0x12
                && (data[6] & 0xFF) == 0xA4 && (data[7] & 0xFF) == 0x42;
    }

    private static String[] parseStunServerUrl(String url) {
        String text = url == null ? "" : url.trim();
        if (text.isEmpty()) return null;
        int idx = text.indexOf("://");
        if (idx >= 0) {
            text = text.substring(idx + 3);
        } else if (text.toLowerCase(Locale.ROOT).startsWith("stun:")) {
            text = text.substring(5);
        }
        while (text.endsWith("/")) text = text.substring(0, text.length() - 1);
        String host;
        int port = 3478;
        if (text.startsWith("[")) {
            int end = text.indexOf(']');
            if (end < 0) return null;
            host = text.substring(1, end);
            String rest = text.substring(end + 1);
            if (rest.startsWith(":")) {
                try {
                    port = Integer.parseInt(rest.substring(1));
                } catch (NumberFormatException e) {
                    return null;
                }
            }
        } else if (text.indexOf(':') >= 0 && text.indexOf(':') == text.lastIndexOf(':')) {
            int colon = text.indexOf(':');
            host = text.substring(0, colon);
            String portText = text.substring(colon + 1);
            if (!portText.isEmpty()) {
                try {
                    port = Integer.parseInt(portText);
                } catch (NumberFormatException e) {
                    return null;
                }
            }
        } else {
            host = text;
        }
        if (host.isEmpty() || port < 1 || port > 65535) return null;
        return new String[] {host, String.valueOf(port)};
    }

    private Map<String, Srflx> probeStun(long gen, long deadline) {
        Map<String, Srflx> result = new LinkedHashMap<>();
        long stunEnd = Math.min(deadline, now() + 2500);
        for (String family : new String[] {"ipv4", "ipv6"}) {
            DatagramChannel ch = "ipv4".equals(family) ? channelV4 : channelV6;
            if (ch == null) continue;
            for (String server : stunServers) {
                if (!genValid(gen) || now() >= stunEnd) return result;
                String[] hp = parseStunServerUrl(server);
                if (hp == null) continue;
                try {
                    InetAddress[] resolved = InetAddress.getAllByName(hp[0]);
                    int targetPort = Integer.parseInt(hp[1]);
                    List<InetAddress> matches = new ArrayList<>();
                    for (InetAddress a : resolved) {
                        boolean isV6 = a instanceof Inet6Address;
                        if ("ipv6".equals(family) == isV6) matches.add(a);
                    }
                    int tried = 0;
                    for (InetAddress a : matches) {
                        if (tried >= 2) break;
                        long remain = stunEnd - now();
                        if (remain < 60) break;
                        int timeout = (int) Math.min(600, remain);
                        Srflx mapped = stunProbeOnce(family, new InetSocketAddress(a, targetPort),
                                timeout);
                        tried += 1;
                        if (mapped != null && family.equals(mapped.family)) {
                            result.put(family, mapped);
                            break;
                        }
                    }
                    if (result.containsKey(family)) break;
                } catch (Exception ignored) {
                }
            }
        }
        return result;
    }

    private Srflx stunProbeOnce(String family, InetSocketAddress server, int timeoutMs) {
        byte[] txid = TunnelCrypto.randomBytes(12);
        byte[] req = new byte[20];
        req[0] = 0;
        req[1] = 1;
        TunnelCrypto.putU32(req, 4, STUN_MAGIC);
        System.arraycopy(txid, 0, req, 8, 12);
        String key = TunnelCrypto.hex(txid);
        StunWaiter waiter = new StunWaiter();
        pendingStun.put(key, waiter);
        try {
            sendTo(server, req);
            if (waiter.latch.await(timeoutMs, TimeUnit.MILLISECONDS)) {
                Srflx r = waiter.result;
                if (r != null && family.equals(r.family)) return r;
            }
            return null;
        } catch (InterruptedException e) {
            Thread.currentThread().interrupt();
            return null;
        } finally {
            pendingStun.remove(key);
        }
    }

    private static Srflx parseStunBindingResponse(byte[] data, byte[] expectedTxid)
            throws IOException {
        if (data == null || data.length < 20) throw new IOException("STUN 报文不足 20 字节");
        int msgType = TunnelCrypto.getU16(data, 0);
        int msgLen = TunnelCrypto.getU16(data, 2);
        long cookie = TunnelCrypto.getU32(data, 4);
        if (cookie != STUN_MAGIC) throw new IOException("STUN magic cookie 不匹配");
        if (msgType != 0x0101) throw new IOException("不是 STUN Binding Success 响应");
        byte[] txid = Arrays.copyOfRange(data, 8, 20);
        if (expectedTxid != null && !Arrays.equals(txid, expectedTxid)) {
            throw new IOException("STUN transaction_id 不匹配");
        }
        if (20 + msgLen > data.length) throw new IOException("STUN 长度字段越界");
        int pos = 20;
        int end = 20 + msgLen;
        Srflx xorResult = null;
        Srflx mappedResult = null;
        while (pos + 4 <= end) {
            int attrType = TunnelCrypto.getU16(data, pos);
            int attrLen = TunnelCrypto.getU16(data, pos + 2);
            pos += 4;
            if (pos + attrLen > end) throw new IOException("STUN 属性长度越界");
            if (attrType == STUN_ATTR_XOR_MAPPED_ADDRESS && xorResult == null) {
                xorResult = decodeStunAddr(data, pos, attrLen, true, txid);
            } else if (attrType == STUN_ATTR_MAPPED_ADDRESS && mappedResult == null) {
                mappedResult = decodeStunAddr(data, pos, attrLen, false, txid);
            }
            pos += attrLen + ((4 - (attrLen % 4)) % 4);
        }
        Srflx result = xorResult != null ? xorResult : mappedResult;
        if (result == null) throw new IOException("STUN 响应缺少映射地址");
        return result;
    }

    private static Srflx decodeStunAddr(byte[] data, int pos, int len, boolean xor, byte[] txid)
            throws IOException {
        if (len < 4) throw new IOException("STUN 地址属性过短");
        int familyCode = data[pos + 1] & 0xFF;
        int port = TunnelCrypto.getU16(data, pos + 2);
        byte[] raw = Arrays.copyOfRange(data, pos + 4, pos + len);
        if (xor) {
            port ^= (STUN_MAGIC >>> 16);
            byte[] mask = new byte[16];
            TunnelCrypto.putU32(mask, 0, STUN_MAGIC);
            System.arraycopy(txid, 0, mask, 4, 12);
            for (int i = 0; i < raw.length; i += 1) {
                raw[i] ^= mask[i];
            }
        }
        if (familyCode == 0x01) {
            if (raw.length != 4) throw new IOException("STUN IPv4 地址长度非法");
        } else if (familyCode == 0x02) {
            if (raw.length != 16) throw new IOException("STUN IPv6 地址长度非法");
        } else {
            throw new IOException("未知 STUN 地址族");
        }
        InetAddress addr = InetAddress.getByAddress(raw);
        Srflx out = new Srflx();
        out.family = familyCode == 0x02 ? "ipv6" : "ipv4";
        out.ip = addr.getHostAddress();
        int pct = out.ip.indexOf('%');
        if (pct >= 0) out.ip = out.ip.substring(0, pct);
        out.port = port;
        return out;
    }

    // ------------------------------------------------------------------ 候选地址
    static final class Candidate {
        final String host;
        final int port;
        final String kind;
        final InetAddress inet;

        Candidate(String host, int port, String kind, InetAddress inet) {
            this.host = host;
            this.port = port;
            this.kind = kind;
            this.inet = inet;
        }
    }

    private static InetAddress parseIpLiteral(String raw) {
        if (raw == null) return null;
        String h = raw.trim();
        if (h.startsWith("[") && h.endsWith("]")) h = h.substring(1, h.length() - 1);
        int pct = h.indexOf('%');
        if (pct >= 0) h = h.substring(0, pct);
        if (h.isEmpty()) return null;
        boolean v6 = h.indexOf(':') >= 0;
        if (!v6) {
            String[] parts = h.split("\\.", -1);
            if (parts.length != 4) return null;
            for (String p : parts) {
                if (p.isEmpty() || p.length() > 3) return null;
                int val = 0;
                for (int i = 0; i < p.length(); i += 1) {
                    char c = p.charAt(i);
                    if (c < '0' || c > '9') return null;
                    val = val * 10 + (c - '0');
                }
                if (val > 255) return null;
            }
        } else {
            if (h.indexOf(':') != h.lastIndexOf(':') && !h.contains("::")) {
                // 多个冒号但没有 :: 仍可能是合法（如 1:2:3:4:5:6:7:8），放行
            }
            for (int i = 0; i < h.length(); i += 1) {
                char c = h.charAt(i);
                boolean ok = (c >= '0' && c <= '9') || (c >= 'a' && c <= 'f')
                        || (c >= 'A' && c <= 'F') || c == ':' || c == '.';
                if (!ok) return null;
            }
        }
        try {
            InetAddress addr = InetAddress.getByName(h);
            if (addr instanceof Inet6Address) {
                byte[] b = addr.getAddress();
                boolean mapped = true;
                for (int i = 0; i < 10; i += 1) {
                    if (b[i] != 0) {
                        mapped = false;
                        break;
                    }
                }
                if (mapped && (b[10] & 0xFF) == 0xFF && (b[11] & 0xFF) == 0xFF) {
                    return InetAddress.getByAddress(Arrays.copyOfRange(b, 12, 16));
                }
            }
            return addr;
        } catch (Exception e) {
            return null;
        }
    }

    private static boolean isPrivateV4(InetAddress a) {
        byte[] b = a.getAddress();
        int b0 = b[0] & 0xFF;
        int b1 = b[1] & 0xFF;
        if (b0 == 10) return true;
        if (b0 == 172 && b1 >= 16 && b1 <= 31) return true;
        if (b0 == 192 && b1 == 168) return true;
        if (b0 == 100 && b1 >= 64 && b1 <= 127) return true;
        return false;
    }

    private static boolean isGlobalIpv6(InetAddress a) {
        byte[] b = a.getAddress();
        if (b.length != 16) return false;
        // IPv4-mapped / loopback / unspecified / link-local
        if (a.isLoopbackAddress() || a.isAnyLocalAddress() || a.isLinkLocalAddress()
                || a.isMulticastAddress()) return false;
        int b0 = b[0] & 0xFF;
        if ((b0 & 0xFE) == 0xFC) return false;           // ULA fc00::/7
        if (b0 == 0xFE && (b[1] & 0xC0) == 0x80) return false; // fe80::/10
        return (b0 & 0xE0) == 0x20;                       // 2000::/3 全局单播
    }

    private static void addCandidate(List<Candidate> out, Set<String> seen, String host,
                                     int port, String kind) {
        if (host == null || host.isEmpty() || port < 1 || port > 65535) return;
        String key = host + "|" + port;
        if (seen.contains(key)) return;
        InetAddress inet = parseIpLiteral(host);
        if (inet == null) return;
        seen.add(key);
        out.add(new Candidate(inet.getHostAddress(), port, kind, inet));
    }

    private List<Candidate> buildLocalCandidates(Map<String, Srflx> srflxMap) {
        List<Candidate> out = new ArrayList<>();
        Set<String> seen = new HashSet<>();
        int port4 = localPort(channelV4);
        int port6 = localPort(channelV6);
        try {
            Enumeration<NetworkInterface> ifs = NetworkInterface.getNetworkInterfaces();
            if (ifs != null) {
                while (ifs.hasMoreElements()) {
                    NetworkInterface ni = ifs.nextElement();
                    if (!ni.isUp() || ni.isLoopback()) continue;
                    String name = ni.getName() == null ? "" : ni.getName().toLowerCase(Locale.ROOT);
                    if (name.matches("^(tun|tap|ppp|docker|veth|vmnet|vboxnet|utun|wg|tailscale).*")) {
                        continue;
                    }
                    Enumeration<InetAddress> addrs = ni.getInetAddresses();
                    while (addrs.hasMoreElements()) {
                        InetAddress a = addrs.nextElement();
                        if (a.isLoopbackAddress() || a.isLinkLocalAddress()
                                || a.isMulticastAddress() || a.isAnyLocalAddress()) continue;
                        String host = a.getHostAddress();
                        int pct = host.indexOf('%');
                        if (pct >= 0) host = host.substring(0, pct);
                        if (a instanceof Inet6Address) {
                            if (port6 == 0 || !isGlobalIpv6(a)) continue;
                            addCandidate(out, seen, host, port6, "global_ipv6");
                        } else {
                            if (port4 == 0) continue;
                            String kind = isPrivateV4(a) ? "lan_ipv4" : "public_ipv4";
                            addCandidate(out, seen, host, port4, kind);
                        }
                    }
                }
            }
        } catch (Exception ignored) {
        }
        for (Srflx s : srflxMap.values()) {
            addCandidate(out, seen, s.ip, s.port,
                    "ipv6".equals(s.family) ? "srflx_ipv6" : "srflx_ipv4");
        }
        if (out.isEmpty()) {
            if (port4 > 0) addCandidate(out, seen, "127.0.0.1", port4, "loopback");
            else if (port6 > 0) addCandidate(out, seen, "::1", port6, "loopback");
        }
        if (out.size() > MAX_CANDIDATES) return new ArrayList<>(out.subList(0, MAX_CANDIDATES));
        return out;
    }

    private static int localPort(DatagramChannel ch) {
        if (ch == null) return 0;
        try {
            SocketAddress sa = ch.getLocalAddress();
            if (sa instanceof InetSocketAddress) return ((InetSocketAddress) sa).getPort();
        } catch (Exception ignored) {
        }
        return 0;
    }

    private static List<Candidate> parseCandidates(List<Object> raw, Map<String, Integer> defaults,
                                                   int maxCount) {
        List<Candidate> out = new ArrayList<>();
        if (raw == null) return out;
        Set<String> seen = new HashSet<>();
        for (Object item : raw) {
            Map<String, Object> m = MiniJson.map(item);
            if (m == null) continue;
            String hostRaw = MiniJson.str(m, "host", "").trim();
            int port = (int) MiniJson.num(m, "port", 0);
            String kind = MiniJson.str(m, "kind", "").trim().toLowerCase(Locale.ROOT);
            InetAddress inet = parseIpLiteral(hostRaw);
            if (inet == null) continue;
            String host = inet.getHostAddress();
            int pct = host.indexOf('%');
            if (pct >= 0) host = host.substring(0, pct);
            String family = inet instanceof Inet6Address ? "ipv6" : "ipv4";
            if (port == 0 && defaults != null && defaults.get(family) != null) {
                port = defaults.get(family);
            }
            if (port < 1 || port > 65535) continue;
            if (kind.isEmpty()) {
                kind = inet.isLoopbackAddress() ? "loopback"
                        : ("ipv4".equals(family) ? "lan_ipv4" : "global_ipv6");
            }
            if (!kind.matches("[a-z0-9_]{1,24}")) kind = "other";
            String key = host + "|" + port;
            if (!seen.add(key)) continue;
            out.add(new Candidate(host, port, kind, inet));
            if (out.size() >= maxCount) break;
        }
        return out;
    }

    private static void appendCandidates(List<Candidate> target, List<Candidate> extra, int max) {
        if (extra == null || extra.isEmpty()) return;
        Set<String> known = new HashSet<>();
        for (Candidate c : target) known.add(c.host + "|" + c.port);
        for (Candidate c : extra) {
            String key = c.host + "|" + c.port;
            if (known.add(key)) target.add(c);
            if (target.size() >= max) break;
        }
        while (target.size() > max) target.remove(target.size() - 1);
    }

    private static List<InetSocketAddress> expandPunchTargets(List<Candidate> candidates) {
        List<InetSocketAddress> targets = new ArrayList<>();
        Set<String> seen = new HashSet<>();
        for (Candidate c : candidates) {
            addTarget(targets, seen, c.inet, c.port);
            boolean v4 = c.inet instanceof Inet4Address;
            if (v4 && ("srflx_ipv4".equals(c.kind) || "public_ipv4".equals(c.kind)
                    || "srflx".equals(c.kind) || "public".equals(c.kind))) {
                for (int d = 1; d <= PORT_PREDICT_COUNT; d += 1) {
                    int p = c.port + d;
                    if (p > 65535) break;
                    addTarget(targets, seen, c.inet, p);
                }
            }
        }
        return targets;
    }

    private static void addTarget(List<InetSocketAddress> targets, Set<String> seen,
                                  InetAddress inet, int port) {
        if (port < 1 || port > 65535) return;
        String key = inet.getHostAddress() + "|" + port;
        if (seen.add(key)) targets.add(new InetSocketAddress(inet, port));
    }

    // ------------------------------------------------------------------ 信令 HTTP
    static final class HttpResult {
        final int status;
        final String body;

        HttpResult(int status, String body) {
            this.status = status;
            this.body = body == null ? "" : body;
        }
    }

    static final class SignalMessage {
        String from = "";
        Map<String, Object> payload;
    }

    static final class SignalBatch {
        long cursor = 0;
        boolean codeInvalid = false;
        final List<SignalMessage> messages = new ArrayList<>();
    }

    static HttpResult httpJson(String method, String urlText, String body, int timeoutMs) {
        // Item 115：免费公共 ntfy 信标（零配置、不绑私人 IP）——保持 /bridge/signal 契约不变
        if (BeaconBridge.isBeaconUrl(urlText)) {
            return BeaconBridge.request(method, urlText, body, timeoutMs);
        }
        HttpURLConnection conn = null;
        try {
            URL url = new URL(urlText);
            conn = (HttpURLConnection) url.openConnection(Proxy.NO_PROXY);
            conn.setConnectTimeout(timeoutMs);
            conn.setReadTimeout(timeoutMs);
            conn.setUseCaches(false);
            conn.setInstanceFollowRedirects(false);
            conn.setRequestMethod(method);
            conn.setRequestProperty("Cache-Control", "no-store");
            conn.setRequestProperty("Accept", "application/json");
            conn.setRequestProperty("Connection", "close");
            if (body != null) {
                byte[] bytes = body.getBytes(StandardCharsets.UTF_8);
                conn.setDoOutput(true);
                conn.setRequestProperty("Content-Type", "application/json; charset=utf-8");
                conn.setFixedLengthStreamingMode(bytes.length);
                OutputStream os = conn.getOutputStream();
                os.write(bytes);
                os.flush();
                os.close();
            }
            int status = conn.getResponseCode();
            InputStream is = status >= 400 ? conn.getErrorStream() : conn.getInputStream();
            return new HttpResult(status, readStream(is, 256 * 1024));
        } catch (Exception e) {
            return new HttpResult(0, e.getClass().getSimpleName() + ": " + e.getMessage());
        } finally {
            if (conn != null) {
                try {
                    conn.disconnect();
                } catch (Exception ignored) {
                }
            }
        }
    }

    private static String readStream(InputStream in, int limit) {
        if (in == null) return "";
        try {
            ByteArrayOutputStream out = new ByteArrayOutputStream();
            byte[] buf = new byte[4096];
            int total = 0;
            int n;
            while ((n = in.read(buf)) > 0) {
                out.write(buf, 0, n);
                total += n;
                if (total >= limit) break;
            }
            return new String(out.toByteArray(), 0, Math.min(out.size(), limit),
                    StandardCharsets.UTF_8);
        } catch (Exception e) {
            return "";
        } finally {
            try {
                in.close();
            } catch (Exception ignored) {
            }
        }
    }

    private Map<String, Object> buildOfferPayload(TunnelCrypto.Identity identity,
                                                  byte[] clientNonce,
                                                  List<Candidate> candidates) {
        Map<String, Object> payload = new LinkedHashMap<>();
        payload.put("type", "udp_offer");
        payload.put("proto", PROTOCOL_VERSION);
        payload.put("client_id", clientId);
        payload.put("pub", TunnelCrypto.base64Encode(identity.publicBytes));
        payload.put("nonce", TunnelCrypto.hex(clientNonce));
        List<Object> list = new ArrayList<>();
        for (Candidate c : candidates) {
            Map<String, Object> m = new LinkedHashMap<>();
            m.put("host", c.host);
            m.put("port", c.port);
            m.put("kind", c.kind);
            list.add(m);
        }
        payload.put("candidates", list);
        return payload;
    }

    private String buildOfferJson(TunnelCrypto.Identity identity, byte[] clientNonce,
                                  List<Candidate> candidates) {
        return MiniJson.stringify(buildOfferPayload(identity, clientNonce, candidates));
    }

    private static boolean hasMediaMarker(String lowerable) {
        String low = lowerable.toLowerCase(Locale.ROOT);
        String[] markers = new String[] {
                "data:image/", "data:video/", "data:audio/", "data:application/octet-stream",
                "multipart/form-data", "/9j/", "ivborw0kggo", "r0lgod", "uklgr",
                "aaaaigz0exb",
        };
        for (String m : markers) {
            if (low.contains(m)) return true;
        }
        return false;
    }

    private HttpResult postSignal(Object payload, int timeoutMs) {
        Map<String, Object> envelope = new LinkedHashMap<>();
        envelope.put("code", code);
        envelope.put("from", "client");
        envelope.put("to", "host");
        envelope.put("client_id", clientId);
        envelope.put("payload", payload);
        return httpJson("POST", bridgeUrl + "/bridge/signal", MiniJson.stringify(envelope),
                timeoutMs);
    }

    private String signalUrl(long after, boolean syncOnly) {
        try {
            return bridgeUrl + "/bridge/signal?code=" + URLEncoder.encode(code, "UTF-8")
                    + "&role=client&client_id=" + URLEncoder.encode(clientId, "UTF-8")
                    + "&after=" + after;
        } catch (Exception e) {
            return bridgeUrl + "/bridge/signal?code=" + code + "&role=client&client_id="
                    + clientId + "&after=" + after;
        }
    }

    private void ackSignals(long upTo) {
        if (upTo <= 0) return;
        Map<String, Object> body = new LinkedHashMap<>();
        body.put("code", code);
        body.put("role", "client");
        body.put("client_id", clientId);
        body.put("up_to", upTo);
        httpJson("POST", bridgeUrl + "/bridge/signal/ack", MiniJson.stringify(body), 1500);
    }

    private long syncClientMailbox(long gen) {
        HttpResult hr = httpJson("GET", signalUrl(999999999L, true), null, 2500);
        if (!genValid(gen)) return 0;
        if (hr.status == 404) return -1;
        if (hr.status != 200) return 0;
        try {
            Map<String, Object> data = MiniJson.parseObject(hr.body);
            if (!Boolean.TRUE.equals(data.get("ok"))) return 0;
            long latest = MiniJson.num(data, "latest_id", 0);
            if (latest > 0) ackSignals(latest);
            return latest;
        } catch (Exception e) {
            return 0;
        }
    }

    private SignalBatch pollSignals(long cursor, int timeoutMs) {
        SignalBatch batch = new SignalBatch();
        batch.cursor = cursor;
        HttpResult hr = httpJson("GET", signalUrl(cursor, false), null, timeoutMs);
        if (hr.status == 404) {
            batch.codeInvalid = true;
            return batch;
        }
        if (hr.status != 200) return batch;
        Map<String, Object> data;
        try {
            data = MiniJson.parseObject(hr.body);
        } catch (Exception e) {
            return batch;
        }
        if (!Boolean.TRUE.equals(data.get("ok"))) return batch;
        long latest = MiniJson.num(data, "latest_id", 0);
        if (latest > batch.cursor) batch.cursor = latest;
        List<Object> messages = MiniJson.list(data, "messages");
        if (messages != null) {
            for (Object item : messages) {
                Map<String, Object> m = MiniJson.map(item);
                if (m == null) continue;
                SignalMessage sm = new SignalMessage();
                sm.from = MiniJson.str(m, "from", "");
                sm.payload = MiniJson.map(m.get("payload"));
                batch.messages.add(sm);
            }
        }
        if (!batch.messages.isEmpty() && batch.cursor > 0) ackSignals(batch.cursor);
        return batch;
    }

    // ------------------------------------------------------------------ 帧编码 / 解析
    static final class FrameWriter {
        final ByteArrayOutputStream out = new ByteArrayOutputStream();

        void u8(int v) {
            out.write(v & 0xFF);
        }

        void u16(int v) {
            out.write((v >>> 8) & 0xFF);
            out.write(v & 0xFF);
        }

        void u32(long v) {
            out.write((int) ((v >>> 24) & 0xFF));
            out.write((int) ((v >>> 16) & 0xFF));
            out.write((int) ((v >>> 8) & 0xFF));
            out.write((int) (v & 0xFF));
        }

        void u64(long v) {
            out.write((int) ((v >>> 56) & 0xFF));
            out.write((int) ((v >>> 48) & 0xFF));
            out.write((int) ((v >>> 40) & 0xFF));
            out.write((int) ((v >>> 32) & 0xFF));
            out.write((int) ((v >>> 24) & 0xFF));
            out.write((int) ((v >>> 16) & 0xFF));
            out.write((int) ((v >>> 8) & 0xFF));
            out.write((int) (v & 0xFF));
        }

        void text(String s) {
            byte[] bytes = (s == null ? "" : s).getBytes(StandardCharsets.UTF_8);
            if (bytes.length > 65535) throw new IllegalArgumentException("文本超过 u16 长度");
            u16(bytes.length);
            out.write(bytes, 0, bytes.length);
        }

        void raw(byte[] data, int offset, int len) {
            out.write(data, offset, len);
        }

        byte[] toByteArray() {
            return out.toByteArray();
        }
    }

    static final class FrameReader {
        final byte[] data;
        int pos = 0;

        FrameReader(byte[] data) {
            this.data = data == null ? new byte[0] : data;
        }

        int remaining() {
            return data.length - pos;
        }

        int u8() {
            if (pos + 1 > data.length) throw new IllegalArgumentException("帧长度不足");
            return data[pos++] & 0xFF;
        }

        int u16() {
            if (pos + 2 > data.length) throw new IllegalArgumentException("帧长度不足");
            int v = TunnelCrypto.getU16(data, pos);
            pos += 2;
            return v;
        }

        long u32() {
            if (pos + 4 > data.length) throw new IllegalArgumentException("帧长度不足");
            long v = TunnelCrypto.getU32(data, pos);
            pos += 4;
            return v;
        }

        long u64() {
            if (pos + 8 > data.length) throw new IllegalArgumentException("帧长度不足");
            long v = TunnelCrypto.getU64(data, pos);
            pos += 8;
            return v;
        }

        String text() {
            int n = u16();
            if (pos + n > data.length) throw new IllegalArgumentException("帧长度不足");
            String s = new String(data, pos, n, StandardCharsets.UTF_8);
            pos += n;
            return s;
        }

        byte[] rest() {
            byte[] out = Arrays.copyOfRange(data, pos, data.length);
            pos = data.length;
            return out;
        }
    }

    static byte[] encodePunch(long token) {
        byte[] out = new byte[9];
        out[0] = (byte) FRAME_PUNCH;
        TunnelCrypto.putU64(out, 1, token);
        return out;
    }

    static byte[] encodePunchAck(long token) {
        byte[] out = new byte[9];
        out[0] = (byte) FRAME_PUNCH_ACK;
        TunnelCrypto.putU64(out, 1, token);
        return out;
    }

    static byte[] encodeAuth(String clientIdText) {
        FrameWriter w = new FrameWriter();
        w.u8(FRAME_AUTH);
        w.text(clientIdText);
        return w.toByteArray();
    }

    static byte[] encodeStreamOpenRequest(int sid, String method, String path,
                                          Map<String, String> headers) {
        if (headers != null && headers.size() > 64) {
            throw new IllegalArgumentException("请求头数量过多");
        }
        FrameWriter w = new FrameWriter();
        w.u8(FRAME_STREAM_OPEN);
        w.u32(sid & 0xFFFFFFFFL);
        w.u8(0);
        w.text(method);
        w.text(path);
        Map<String, String> hs = headers == null ? Collections.<String, String>emptyMap() : headers;
        w.u16(hs.size());
        for (Map.Entry<String, String> e : hs.entrySet()) {
            String name = e.getKey() == null ? "" : e.getKey();
            String value = e.getValue() == null ? "" : e.getValue();
            if (containsControl(name) || containsControl(value)) {
                throw new IllegalArgumentException("请求头包含非法控制字符");
            }
            w.text(name);
            w.text(value);
        }
        byte[] frame = w.toByteArray();
        if (frame.length > TunnelCrypto.MAX_PAYLOAD) {
            throw new IllegalArgumentException("STREAM_OPEN 帧超过 MAX_PAYLOAD（路径过长）");
        }
        return frame;
    }

    private static boolean containsControl(String text) {
        for (int i = 0; i < text.length(); i += 1) {
            char c = text.charAt(i);
            if (c == '\r' || c == '\n' || c == '\0') return true;
        }
        return false;
    }

    static byte[] encodeStreamData(int sid, long offset, byte[] chunk) {
        if (chunk == null || chunk.length == 0 || chunk.length > TunnelCrypto.MAX_DATA_CHUNK) {
            throw new IllegalArgumentException("STREAM_DATA 分片长度非法");
        }
        byte[] out = new byte[13 + chunk.length];
        out[0] = (byte) FRAME_STREAM_DATA;
        TunnelCrypto.putU32(out, 1, sid & 0xFFFFFFFFL);
        TunnelCrypto.putU64(out, 5, offset);
        System.arraycopy(chunk, 0, out, 13, chunk.length);
        return out;
    }

    static byte[] encodeStreamFin(int sid, long totalLen) {
        byte[] out = new byte[13];
        out[0] = (byte) FRAME_STREAM_FIN;
        TunnelCrypto.putU32(out, 1, sid & 0xFFFFFFFFL);
        TunnelCrypto.putU64(out, 5, totalLen);
        return out;
    }

    static byte[] encodeStreamRst(int sid, int code) {
        byte[] out = new byte[7];
        out[0] = (byte) FRAME_STREAM_RST;
        TunnelCrypto.putU32(out, 1, sid & 0xFFFFFFFFL);
        TunnelCrypto.putU16(out, 5, code);
        return out;
    }

    static byte[] encodeSack(long ackSeq, byte[] mask) {
        byte[] out = new byte[1 + 8 + 32];
        out[0] = (byte) FRAME_SACK;
        TunnelCrypto.putU64(out, 1, ackSeq);
        System.arraycopy(mask, 0, out, 9, Math.min(32, mask.length));
        return out;
    }

    // ------------------------------------------------------------------ 会话（可靠多路复用）
    private static final class AuthFailInfo {
        int status;
        int remaining;
        int retryAfter;
    }

    private static final class Unacked {
        final byte[] frame;
        final int streamId;
        final long sentAtMs;
        int retransmits;
        long retxDueMs;

        Unacked(byte[] frame, int streamId, long sentAtMs) {
            this.frame = frame;
            this.streamId = streamId;
            this.sentAtMs = sentAtMs;
        }
    }

    private static final class FrameItem {
        final int streamId;
        final byte[] frame;
        final boolean control;

        FrameItem(int streamId, byte[] frame, boolean control) {
            this.streamId = streamId;
            this.frame = frame;
            this.control = control;
        }
    }

    private static final class SendItem {
        final InetSocketAddress addr;
        final byte[] data;

        SendItem(InetSocketAddress addr, byte[] data) {
            this.addr = addr;
            this.data = data;
        }
    }

    private final class InboundStream {
        final int sid;
        int status = -1;
        Map<String, String> headers = new HashMap<>();
        boolean headReceived = false;
        boolean finReceived = false;
        long finTotal = -1;
        boolean complete = false;
        long nextOffset = 0;
        final TreeMap<Long, byte[]> segments = new TreeMap<>();
        final ArrayDeque<byte[]> chunks = new ArrayDeque<>();
        boolean failed = false;
        boolean reset = false;
        int resetCode = 0;
        boolean cancelled = false;
        String error = "";

        InboundStream(int sid) {
            this.sid = sid;
        }

        synchronized void setHead(int st, Map<String, String> hs) {
            if (headReceived) return;
            this.status = st;
            this.headers = hs == null ? new HashMap<String, String>() : new HashMap<>(hs);
            this.headReceived = true;
            notifyAll();
        }

        synchronized boolean feed(long offset, byte[] chunk) {
            if (failed || reset || cancelled || complete) return false;
            if (chunk == null || chunk.length == 0) return false;
            long end = offset + chunk.length;
            if (end <= nextOffset) return false;
            byte[] data = chunk;
            long start = offset;
            if (start < nextOffset) {
                data = Arrays.copyOfRange(chunk, (int) (nextOffset - start), chunk.length);
                start = nextOffset;
            }
            if (segments.containsKey(start)) return false;
            segments.put(start, data);
            while (segments.containsKey(nextOffset)) {
                byte[] part = segments.remove(nextOffset);
                chunks.addLast(part);
                nextOffset += part.length;
            }
            if (nextOffset > MAX_RESPONSE_BODY) {
                failed = true;
                error = "响应体超过上限 " + MAX_RESPONSE_BODY + " 字节";
                notifyAll();
                return true;
            }
            maybeCompleteLocked();
            notifyAll();
            return false;
        }

        synchronized void markFin(long totalLen) {
            if (finReceived) return;
            finReceived = true;
            finTotal = totalLen;
            maybeCompleteLocked();
            notifyAll();
        }

        private void maybeCompleteLocked() {
            if (finReceived && !complete && finTotal >= 0 && nextOffset >= finTotal) {
                complete = true;
            }
        }

        synchronized void markReset(int code) {
            reset = true;
            resetCode = code;
            cancelled = true;
            error = "流已被宿主重置（code=" + code + "）";
            notifyAll();
        }

        synchronized void markCancelled() {
            cancelled = true;
            error = "请求已取消";
            notifyAll();
        }

        synchronized void fail(String message) {
            if (!failed && !reset) {
                failed = true;
                error = message == null ? "流失败" : message;
            }
            notifyAll();
        }

        synchronized boolean isComplete() {
            return complete;
        }

        synchronized int getStatus() {
            return status;
        }

        synchronized Map<String, String> getHeaders() {
            return new HashMap<>(headers);
        }

        synchronized void awaitHead(long timeoutMs) throws IOException,
                java.util.concurrent.TimeoutException {
            long end = timeoutMs <= 0 ? Long.MAX_VALUE : System.currentTimeMillis() + timeoutMs;
            while (!headReceived && !reset && !failed && !cancelled) {
                long remain = end - System.currentTimeMillis();
                if (remain <= 0) throw new java.util.concurrent.TimeoutException("等待响应头超时");
                try {
                    wait(Math.min(remain, 200));
                } catch (InterruptedException e) {
                    Thread.currentThread().interrupt();
                    throw new IOException("等待响应头被中断");
                }
            }
            if (reset || failed || cancelled) throw new IOException(error);
            if (!headReceived) throw new IOException("未收到合法响应头");
        }

        synchronized byte[] readChunk(long timeoutMs) throws IOException,
                java.util.concurrent.TimeoutException {
            long end = timeoutMs <= 0 ? Long.MAX_VALUE : System.currentTimeMillis() + timeoutMs;
            for (;;) {
                if (!chunks.isEmpty()) return chunks.removeFirst();
                if (reset || failed || cancelled) throw new IOException(error);
                if (complete) return null;
                if (finReceived && finTotal >= 0 && nextOffset >= finTotal) {
                    complete = true;
                    return null;
                }
                long remain = end - System.currentTimeMillis();
                if (remain <= 0) throw new java.util.concurrent.TimeoutException("读取响应超时");
                try {
                    wait(Math.min(remain, 200));
                } catch (InterruptedException e) {
                    Thread.currentThread().interrupt();
                    throw new IOException("读取响应被中断");
                }
            }
        }
    }

    public final class TunnelStream {
        private final Session session;
        private final InboundStream stream;
        private final int sid;

        TunnelStream(Session session, InboundStream stream, int sid) {
            this.session = session;
            this.stream = stream;
            this.sid = sid;
        }

        public int getStreamId() {
            return sid;
        }

        public int awaitHead(long timeoutMs) throws IOException,
                java.util.concurrent.TimeoutException {
            stream.awaitHead(timeoutMs);
            return stream.getStatus();
        }

        public Map<String, String> getResponseHeaders() {
            return stream.getHeaders();
        }

        public byte[] readChunk(long timeoutMs) throws IOException,
                java.util.concurrent.TimeoutException {
            return stream.readChunk(timeoutMs);
        }

        public void cancel() {
            session.cancelStream(sid, RST_CANCEL);
        }
    }

    /** 打开一条经加密 UDP 隧道的 HTTP 流（LocalTunnelProxy 调用）。 */
    public TunnelStream openStream(String method, String path, Map<String, String> headers,
                                   byte[] body) throws IOException {
        Session s = activeSession;
        if (!connected || !authOk || s == null || s.closed) {
            throw new IOException("native_tunnel_not_connected");
        }
        return s.openRequest(method, path, headers, body);
    }

    /** 流式打开请求流：边读 InputStream 边发 STREAM_DATA 帧，避免整文件进内存（防 OOM）。 */
    public TunnelStream openStreamFrom(String method, String path, Map<String, String> headers,
                                       InputStream bodyIn, long contentLength) throws IOException {
        Session s = activeSession;
        if (!connected || !authOk || s == null || s.closed) {
            throw new IOException("native_tunnel_not_connected");
        }
        return s.openRequestFrom(method, path, headers, bodyIn, contentLength);
    }

    private final class Session {
        final long gen;
        final TunnelCrypto.PacketCipher sendCipher;
        final TunnelCrypto.PacketCipher recvCipher;
        final TunnelCrypto.PacketCipher punchSend;
        final TunnelCrypto.PacketCipher punchRecv;
        final byte[] recvPrefix;
        final byte[] punchRecvPrefix;
        final Object lock = new Object();
        volatile boolean pathLocked = false;
        volatile boolean authOk = false;
        volatile boolean authed = false;
        volatile boolean closed = false;
        volatile String deadReason = null;
        volatile InetSocketAddress peerAddr = null;
        volatile AuthFailInfo authFail = null;
        int consecutiveSendFailures = 0;
        final LinkedHashMap<Long, Unacked> unacked = new LinkedHashMap<>();
        final ArrayDeque<Long> sentTokens = new ArrayDeque<>();
        final HashSet<Long> sentTokenSet = new HashSet<>();
        final ArrayDeque<FrameItem> ctrlQueue = new ArrayDeque<>();
        final Map<Integer, Deque<byte[]>> streamQueues = new HashMap<>();
        final ArrayDeque<Integer> rrStreams = new ArrayDeque<>();
        final HashSet<Integer> queuedIds = new HashSet<>();
        final HashSet<Integer> cancelledStreams = new HashSet<>();
        final HashSet<Integer> finishedInbound = new HashSet<>();
        final ArrayDeque<Integer> finishedInboundOrder = new ArrayDeque<>();
        final HashSet<Integer> closedIds = new HashSet<>();
        final ArrayDeque<Integer> closedIdsOrder = new ArrayDeque<>();
        final Map<Integer, InboundStream> inbound = new HashMap<>();
        final SecureRandom random = new SecureRandom();
        int nextStreamId = 0;
        int windowCur;
        int maxWindow;
        double srttMs = 50.0;
        double rtoMs = 180.0;
        long adaptStartMs;
        int adaptAcked = 0;
        int adaptHoles = 0;
        long lastKeepaliveMs = 0;
        long lastRxMs = 0;
        long expectedRxSeq = 1;
        int rxSinceSack = 0;
        long lastSackAtMs = 0;
        volatile Thread senderThread;
        volatile Thread keepaliveThread;
        long packetsSent = 0;
        long packetsReceived = 0;
        long bytesSent = 0;
        long bytesReceived = 0;
        long reliableSent = 0;
        long retransmits = 0;
        long replayDropped = 0;
        long cryptoErrors = 0;
        long sacksSent = 0;
        long sacksReceived = 0;
        long punchSent = 0;
        long punchAcked = 0;
        long keepalivesSent = 0;
        long streamsOpened = 0;
        long streamsFinished = 0;
        long streamsCancelled = 0;
        long windowReductions = 0;
        long rtoRetransmits = 0;

        Session(long gen, TunnelCrypto.SessionKeys keys) throws TunnelCrypto.CryptoFailure {
            this.gen = gen;
            this.sendCipher = new TunnelCrypto.PacketCipher(keys.kC2s, keys.prefixC2s,
                    replayWindowSize);
            this.recvCipher = new TunnelCrypto.PacketCipher(keys.kS2c, keys.prefixS2c,
                    replayWindowSize);
            this.punchSend = new TunnelCrypto.PacketCipher(keys.kPunchC2s, keys.prefixPunchC2s,
                    replayWindowSize);
            this.punchRecv = new TunnelCrypto.PacketCipher(keys.kPunchS2c, keys.prefixPunchS2c,
                    replayWindowSize);
            this.recvPrefix = Arrays.copyOf(keys.prefixS2c, 4);
            this.punchRecvPrefix = Arrays.copyOf(keys.prefixPunchS2c, 4);
            int initial = Math.max(64, Math.min(256, sendWindowDefault));
            this.windowCur = initial;
            this.maxWindow = initial;
            this.adaptStartMs = now();
        }

        void start() {
            Thread sender = new Thread(new Runnable() {
                @Override
                public void run() {
                    senderLoop();
                }
            }, "native-udp-sender-" + gen);
            sender.setDaemon(true);
            senderThread = sender;
            sender.start();
            Thread ka = new Thread(new Runnable() {
                @Override
                public void run() {
                    keepaliveLoop();
                }
            }, "native-udp-keepalive-" + gen);
            ka.setDaemon(true);
            keepaliveThread = ka;
            ka.start();
        }

        void markConnected() {
            synchronized (lock) {
                authed = true;
                long t = now();
                lastKeepaliveMs = t;
                lastRxMs = t;
                consecutiveSendFailures = 0;
                lock.notifyAll();
            }
        }

        private void markDeadLocked(String reason) {
            if (deadReason == null) deadReason = reason;
            lock.notifyAll();
        }

        String peerText() {
            InetSocketAddress addr = peerAddr;
            if (addr == null) return "";
            return addr.getAddress().getHostAddress() + ":" + addr.getPort();
        }

        void close() {
            synchronized (lock) {
                if (closed) return;
                closed = true;
                lock.notifyAll();
            }
            List<InboundStream> streams;
            synchronized (lock) {
                streams = new ArrayList<>(inbound.values());
                inbound.clear();
            }
            for (InboundStream st : streams) {
                st.fail("原生 UDP 隧道已关闭");
            }
            Thread s = senderThread;
            if (s != null && s != Thread.currentThread() && s.isAlive()) {
                try {
                    s.join(300);
                } catch (InterruptedException ignored) {
                    Thread.currentThread().interrupt();
                }
            }
            Thread k = keepaliveThread;
            if (k != null && k != Thread.currentThread() && k.isAlive()) {
                try {
                    k.join(200);
                } catch (InterruptedException ignored) {
                    Thread.currentThread().interrupt();
                }
            }
        }

        // ------------------------------------------------------------- 收包
        void onDatagram(byte[] data, InetSocketAddress src) {
            if (data == null || data.length < TunnelCrypto.NONCE_BYTES + TunnelCrypto.TAG_BYTES) {
                return;
            }
            if (prefixMatches(data, recvPrefix)) {
                try {
                    TunnelCrypto.OpenedPacket opened = recvCipher.open(data);
                    handleTrafficPacket(opened.plaintext, opened.seq, src);
                } catch (TunnelCrypto.ReplayFailure e) {
                    synchronized (lock) {
                        replayDropped += 1;
                    }
                } catch (TunnelCrypto.CryptoFailure e) {
                    synchronized (lock) {
                        cryptoErrors += 1;
                    }
                }
                return;
            }
            if (prefixMatches(data, punchRecvPrefix)) {
                try {
                    TunnelCrypto.OpenedPacket opened = punchRecv.open(data);
                    handlePunchFrame(opened.plaintext, src);
                } catch (TunnelCrypto.ReplayFailure e) {
                    synchronized (lock) {
                        replayDropped += 1;
                    }
                } catch (TunnelCrypto.CryptoFailure e) {
                    synchronized (lock) {
                        cryptoErrors += 1;
                    }
                }
            }
        }

        private boolean prefixMatches(byte[] data, byte[] prefix) {
            if (prefix == null || prefix.length != 4) return false;
            for (int i = 0; i < 4; i += 1) {
                if (data[i] != prefix[i]) return false;
            }
            return true;
        }

        void handlePunchFrame(byte[] plaintext, InetSocketAddress src) {
            if (plaintext.length < 1) return;
            int type = plaintext[0] & 0xFF;
            if (type == FRAME_PUNCH) {
                if (plaintext.length != 9) return;
                long token = TunnelCrypto.getU64(plaintext, 1);
                byte[] ack = encodePunchAck(token);
                try {
                    TunnelCrypto.SealedPacket sealed;
                    synchronized (lock) {
                        if (closed) return;
                        sealed = punchSend.seal(ack);
                    }
                    sendTo(src, sealed.datagram);
                } catch (TunnelCrypto.CryptoFailure ignored) {
                }
            } else if (type == FRAME_PUNCH_ACK) {
                if (plaintext.length != 9) return;
                long token = TunnelCrypto.getU64(plaintext, 1);
                boolean known = false;
                synchronized (lock) {
                    if (sentTokenSet.contains(token)) {
                        known = true;
                        punchAcked += 1;
                    }
                }
                if (known) {
                    synchronized (lock) {
                        peerAddr = src;
                        if (!pathLocked) pathLocked = true;
                        lastRxMs = now();
                        lock.notifyAll();
                    }
                }
            } else if (type == FRAME_AUTH_FAIL) {
                if (plaintext.length != 8) return;
                AuthFailInfo info = new AuthFailInfo();
                info.status = TunnelCrypto.getU16(plaintext, 1);
                info.remaining = plaintext[3] & 0xFF;
                info.retryAfter = (int) TunnelCrypto.getU32(plaintext, 4);
                synchronized (lock) {
                    authFail = info;
                    lock.notifyAll();
                }
            }
        }

        void handleTrafficPacket(byte[] plaintext, long seq, InetSocketAddress src) {
            if (plaintext.length < 1) return;
            long t = now();
            boolean sendNow = false;
            synchronized (lock) {
                if (closed) return;
                peerAddr = src;
                if (!pathLocked) pathLocked = true;
                lastRxMs = t;
                consecutiveSendFailures = 0;
                packetsReceived += 1;
                bytesReceived += plaintext.length + TunnelCrypto.NONCE_BYTES
                        + TunnelCrypto.TAG_BYTES;
                boolean gap = seq > expectedRxSeq;
                if (seq >= expectedRxSeq) expectedRxSeq = seq + 1;
                rxSinceSack += 1;
                if (gap || rxSinceSack >= 4 || (t - lastSackAtMs) >= 12) {
                    rxSinceSack = 0;
                    lastSackAtMs = t;
                    sendNow = true;
                }
            }
            if (sendNow) sendSack(src);
            dispatchTrafficFrame(plaintext, src);
        }

        void dispatchTrafficFrame(byte[] plaintext, InetSocketAddress src) {
            int type = plaintext[0] & 0xFF;
            if (type == FRAME_SACK) {
                if (plaintext.length != 41) return;
                long ackSeq = TunnelCrypto.getU64(plaintext, 1);
                byte[] mask = Arrays.copyOfRange(plaintext, 9, 41);
                handleSack(ackSeq, mask);
                return;
            }
            if (type == FRAME_KEEPALIVE) return;
            if (type == FRAME_AUTH_OK) {
                if (plaintext.length != 3) return;
                synchronized (lock) {
                    authOk = true;
                    lock.notifyAll();
                }
                return;
            }
            if (type == FRAME_AUTH) return;
            if (type == FRAME_STREAM_OPEN) {
                handleStreamOpenFrame(plaintext);
                return;
            }
            if (type == FRAME_STREAM_DATA) {
                handleStreamDataFrame(plaintext);
                return;
            }
            if (type == FRAME_STREAM_FIN) {
                handleStreamFinFrame(plaintext);
                return;
            }
            if (type == FRAME_STREAM_RST) {
                handleStreamRstFrame(plaintext);
            }
        }

        private void handleStreamOpenFrame(byte[] plaintext) {
            try {
                FrameReader r = new FrameReader(plaintext);
                r.u8();
                int sid = (int) r.u32();
                int flavor = r.u8();
                if (flavor != 1) {
                    // 客户端只收响应；宿主发来的请求帧忽略
                    return;
                }
                int status = r.u16();
                int count = r.u16();
                if (count > 64) return;
                Map<String, String> headers = new HashMap<>();
                for (int i = 0; i < count; i += 1) {
                    String k = r.text();
                    String v = r.text();
                    headers.put(k, v);
                }
                if (r.remaining() != 0) return;
                if (sid == 0) return;
                synchronized (lock) {
                    if (closed) return;
                    if (closedIds.contains(sid) || finishedInbound.contains(sid)
                            || cancelledStreams.contains(sid)) {
                        return;
                    }
                    InboundStream st = inbound.get(sid);
                    if (st == null) {
                        st = new InboundStream(sid);
                        inbound.put(sid, st);
                        streamsOpened += 1;
                    }
                    st.setHead(status, headers);
                    if (st.isComplete()) {
                        finishInboundLocked(sid);
                    }
                }
            } catch (Exception ignored) {
            }
        }

        private void handleStreamDataFrame(byte[] plaintext) {
            try {
                FrameReader r = new FrameReader(plaintext);
                r.u8();
                int sid = (int) r.u32();
                long offset = r.u64();
                byte[] chunk = r.rest();
                if (chunk.length == 0 || sid == 0) return;
                boolean overflow = false;
                boolean completed = false;
                synchronized (lock) {
                    if (closed) return;
                    if (closedIds.contains(sid) || finishedInbound.contains(sid)
                            || cancelledStreams.contains(sid)) {
                        return;
                    }
                    InboundStream st = inbound.get(sid);
                    if (st == null) {
                        if (inbound.size() + closedIds.size() + finishedInbound.size()
                                >= 128) {
                            return;
                        }
                        st = new InboundStream(sid);
                        inbound.put(sid, st);
                        streamsOpened += 1;
                    }
                    overflow = st.feed(offset, chunk);
                    if (!overflow && st.isComplete() && st.headReceived && !completed) {
                        finishInboundLocked(sid);
                    }
                }
                if (overflow) cancelStream(sid, RST_TOO_LARGE);
            } catch (Exception ignored) {
            }
        }

        private void handleStreamFinFrame(byte[] plaintext) {
            try {
                FrameReader r = new FrameReader(plaintext);
                r.u8();
                int sid = (int) r.u32();
                long total = r.u64();
                if (r.remaining() != 0 || sid == 0) return;
                synchronized (lock) {
                    if (closed) return;
                    if (closedIds.contains(sid) || finishedInbound.contains(sid)
                            || cancelledStreams.contains(sid)) {
                        return;
                    }
                    InboundStream st = inbound.get(sid);
                    if (st == null) {
                        st = new InboundStream(sid);
                        inbound.put(sid, st);
                        streamsOpened += 1;
                    }
                    st.markFin(total);
                    if (st.isComplete() && st.headReceived) {
                        finishInboundLocked(sid);
                    }
                }
            } catch (Exception ignored) {
            }
        }

        private void handleStreamRstFrame(byte[] plaintext) {
            try {
                FrameReader r = new FrameReader(plaintext);
                r.u8();
                int sid = (int) r.u32();
                int code = r.u16();
                if (r.remaining() != 0 || sid == 0) return;
                synchronized (lock) {
                    if (closed) return;
                    if (closedIds.contains(sid)) return;
                    markFinishedInboundLocked(sid);
                    cancelledStreams.add(sid);
                    InboundStream st = inbound.remove(sid);
                    if (st == null) st = new InboundStream(sid);
                    st.markReset(code);
                    queuedIds.remove(sid);
                    streamQueues.remove(sid);
                    streamsCancelled += 1;
                    lock.notifyAll();
                }
            } catch (Exception ignored) {
            }
        }

        private void finishInboundLocked(int sid) {
            InboundStream st = inbound.remove(sid);
            markFinishedInboundLocked(sid);
            streamsFinished += 1;
            if (st != null) {
                // 已完成后保留对象引用给代理线程继续读剩余 chunk；只是从路由表移除
            }
            lock.notifyAll();
        }

        private void markFinishedInboundLocked(int sid) {
            if (finishedInbound.add(sid)) {
                finishedInboundOrder.addLast(sid);
                while (finishedInboundOrder.size() > 1024) {
                    Integer old = finishedInboundOrder.pollFirst();
                    if (old != null) finishedInbound.remove(old);
                }
            }
        }

        private void markClosedIdLocked(int sid) {
            if (closedIds.add(sid)) {
                closedIdsOrder.addLast(sid);
                while (closedIdsOrder.size() > 1024) {
                    Integer old = closedIdsOrder.pollFirst();
                    if (old != null) closedIds.remove(old);
                }
            }
        }

        // ------------------------------------------------------------- 发包
        void sendPunchRound(List<InetSocketAddress> targets) {
            if (targets == null || targets.isEmpty()) return;
            long token = random.nextLong() & 0x7FFFFFFFFFFFFFFFL;
            token |= 1L;
            if (token == 0) token = 1;
            byte[] frame = encodePunch(token);
            TunnelCrypto.SealedPacket sealed;
            synchronized (lock) {
                if (closed) return;
                try {
                    sealed = punchSend.seal(frame);
                } catch (TunnelCrypto.CryptoFailure e) {
                    return;
                }
                sentTokens.addLast(token);
                sentTokenSet.add(token);
                if (sentTokenSet.size() > 128) {
                    sentTokenSet.clear();
                    for (Long t : sentTokens) sentTokenSet.add(t);
                }
            }
            int sent = 0;
            for (InetSocketAddress addr : targets) {
                if (sendTo(addr, sealed.datagram)) sent += 1;
            }
            synchronized (lock) {
                punchSent += sent;
                packetsSent += sent;
                bytesSent += (long) sent * sealed.datagram.length;
            }
        }

        void sendAuthDirect(String cid) {
            InetSocketAddress addr = peerAddr;
            if (addr == null) return;
            byte[] frame = encodeAuth(cid);
            try {
                TunnelCrypto.SealedPacket sealed;
                synchronized (lock) {
                    if (closed) return;
                    sealed = sendCipher.seal(frame);
                }
                sendTo(addr, sealed.datagram);
            } catch (TunnelCrypto.CryptoFailure ignored) {
            }
        }

        void sendSack(InetSocketAddress addr) {
            if (addr == null) return;
            TunnelCrypto.SackSnapshot snap = recvCipher.sackSnapshot();
            if (snap.maxSeq <= 0) return;
            byte[] frame = encodeSack(snap.maxSeq, snap.mask);
            try {
                TunnelCrypto.SealedPacket sealed;
                synchronized (lock) {
                    if (closed) return;
                    sealed = sendCipher.seal(frame);
                    sacksSent += 1;
                }
                sendTo(addr, sealed.datagram);
            } catch (TunnelCrypto.CryptoFailure ignored) {
            }
        }

        void maybePeriodicSack() {
            boolean sendNow = false;
            InetSocketAddress target = null;
            synchronized (lock) {
                if (closed || rxSinceSack <= 0) return;
                long t = now();
                if (t - lastSackAtMs >= 12) {
                    rxSinceSack = 0;
                    lastSackAtMs = t;
                    sendNow = true;
                    target = peerAddr;
                }
            }
            if (sendNow) sendSack(target);
        }

        // ------------------------------------------------------------- 发送窗口 / SACK
        void handleSack(long ackSeq, byte[] mask) {
            long t = now();
            int acked = 0;
            int holes = 0;
            Double rttSample = null;
            synchronized (lock) {
                sacksReceived += 1;
                Iterator<Map.Entry<Long, Unacked>> it = unacked.entrySet().iterator();
                while (it.hasNext()) {
                    Map.Entry<Long, Unacked> e = it.next();
                    long seq = e.getKey();
                    Unacked u = e.getValue();
                    if (seq > ackSeq) continue;
                    long diff = ackSeq - seq;
                    boolean received = false;
                    if (diff < 256) {
                        int idx = (int) diff;
                        received = ((mask[idx / 8] & 0xFF) >> (idx % 8) & 1) == 1;
                    }
                    if (received) {
                        if (u.retransmits == 0) {
                            double sample = (double) (t - u.sentAtMs);
                            if (sample >= 0.0 && sample < 5000.0) {
                                rttSample = rttSample == null ? sample : Math.min(rttSample, sample);
                            }
                        }
                        it.remove();
                        acked += 1;
                    } else {
                        holes += 1;
                        if (u.retxDueMs <= 0) {
                            double grace = Math.max(8.0, Math.min(25.0, srttMs * 0.5));
                            u.retxDueMs = t + (long) Math.ceil(grace);
                        } else {
                            u.retxDueMs = Math.min(u.retxDueMs, t + 20);
                        }
                    }
                }
                if (rttSample != null) {
                    srttMs = srttMs > 0 ? (srttMs * 0.8 + rttSample * 0.2) : rttSample;
                    rtoMs = Math.max(120.0, Math.min(1000.0, srttMs * 2 + 80.0));
                }
                adaptAcked += acked;
                adaptHoles += holes;
                if (t - adaptStartMs >= 1000) {
                    if (adaptHoles > Math.max(4, adaptAcked / 8)) {
                        int newWin = Math.max(64, (int) (windowCur * 0.85));
                        if (newWin < windowCur) windowReductions += 1;
                        windowCur = newWin;
                    } else if (adaptAcked > 0 && srttMs < 250.0) {
                        windowCur = Math.min(256, windowCur + 16);
                        maxWindow = Math.max(maxWindow, windowCur);
                    }
                    adaptStartMs = t;
                    adaptAcked = 0;
                    adaptHoles = 0;
                }
                lock.notifyAll();
            }
        }

        private boolean hasQueuedLocked() {
            return !ctrlQueue.isEmpty() || !rrStreams.isEmpty();
        }

        private FrameItem popFrameLocked() {
            if (!ctrlQueue.isEmpty()) return ctrlQueue.pollFirst();
            while (!rrStreams.isEmpty()) {
                Integer sidObj = rrStreams.peekFirst();
                if (sidObj == null) {
                    rrStreams.pollFirst();
                    continue;
                }
                int sid = sidObj;
                Deque<byte[]> q = streamQueues.get(sid);
                if (q == null || q.isEmpty() || cancelledStreams.contains(sid)) {
                    rrStreams.pollFirst();
                    queuedIds.remove(sid);
                    streamQueues.remove(sid);
                    continue;
                }
                byte[] frame = q.pollFirst();
                if (q.isEmpty()) {
                    rrStreams.pollFirst();
                    queuedIds.remove(sid);
                    streamQueues.remove(sid);
                } else {
                    rrStreams.pollFirst();
                    rrStreams.addLast(sid);
                }
                return new FrameItem(sid, frame, false);
            }
            return null;
        }

        private double nextTimeoutLocked(long t) {
            if (peerAddr != null && unacked.size() < windowCur && hasQueuedLocked()) return 0.0;
            double timeout = 50.0;
            for (Unacked u : unacked.values()) {
                long due = u.retxDueMs > 0 ? u.retxDueMs : (long) (u.sentAtMs + rtoMs);
                timeout = Math.min(timeout, Math.max(0.0, due - t));
            }
            return timeout;
        }

        private void retransmitLocked(long seq, Unacked entry, long t, List<SendItem> sends) {
            unacked.remove(seq);
            if (entry.streamId != 0 && cancelledStreams.contains(entry.streamId)) return;
            if (entry.retransmits >= 24) {
                if (entry.streamId != 0) cancelStreamLocked(entry.streamId, RST_TIMEOUT);
                markDeadLocked("发送队列连续重传超时（RST_TIMEOUT）");
                return;
            }
            try {
                TunnelCrypto.SealedPacket sealed = sendCipher.seal(entry.frame);
                Unacked nu = new Unacked(entry.frame, entry.streamId, t);
                nu.retransmits = entry.retransmits + 1;
                unacked.put(sealed.seq, nu);
                retransmits += 1;
                if (peerAddr != null) sends.add(new SendItem(peerAddr, sealed.datagram));
            } catch (TunnelCrypto.CryptoFailure ignored) {
            }
        }

        private void senderLoop() {
            while (true) {
                List<SendItem> sends = null;
                synchronized (lock) {
                    if (closed || deadReason != null) break;
                    try {
                        long t = now();
                        double timeout = nextTimeoutLocked(t);
                        if (timeout > 0.0) {
                            long waitMs = (long) Math.min(20.0, timeout);
                            if (waitMs < 1) waitMs = 1;
                            try {
                                lock.wait(waitMs);
                            } catch (InterruptedException ignored) {
                            }
                            if (closed) break;
                            t = now();
                        }
                        sends = new ArrayList<>();
                        long retxBudget = 64;
                        List<Long> due = new ArrayList<>();
                        for (Map.Entry<Long, Unacked> e : unacked.entrySet()) {
                            Unacked u = e.getValue();
                            long dueAt = u.retxDueMs > 0 ? u.retxDueMs
                                    : (long) (u.sentAtMs + rtoMs);
                            if (t >= dueAt) due.add(e.getKey());
                        }
                        for (Long seqObj : due) {
                            if (retxBudget <= 0) break;
                            Unacked u = unacked.get(seqObj);
                            if (u == null) continue;
                            if (u.retxDueMs <= 0) rtoRetransmits += 1;
                            retransmitLocked(seqObj, u, t, sends);
                            retxBudget -= 1;
                        }
                        while (peerAddr != null && unacked.size() < windowCur) {
                            FrameItem item = popFrameLocked();
                            if (item == null) break;
                            if (item.streamId != 0 && !item.control
                                    && cancelledStreams.contains(item.streamId)) {
                                continue;
                            }
                            try {
                                TunnelCrypto.SealedPacket sealed = sendCipher.seal(item.frame);
                                Unacked u = new Unacked(item.frame, item.streamId, t);
                                unacked.put(sealed.seq, u);
                                reliableSent += 1;
                                sends.add(new SendItem(peerAddr, sealed.datagram));
                            } catch (TunnelCrypto.CryptoFailure ignored) {
                            }
                        }
                        lock.notifyAll();
                    } catch (Throwable ignored) {
                    }
                }
                for (SendItem s : sends) {
                    boolean ok = sendTo(s.addr, s.data);
                    synchronized (lock) {
                        if (ok) {
                            consecutiveSendFailures = 0;
                            packetsSent += 1;
                            bytesSent += s.data.length;
                        } else if (authed && ++consecutiveSendFailures >= 20) {
                            markDeadLocked("原生 UDP 隧道连续发送失败");
                        }
                    }
                }
                maybePeriodicSack();
            }
        }

        private void keepaliveLoop() {
            while (true) {
                InetSocketAddress addr = null;
                byte[] datagram = null;
                synchronized (lock) {
                    if (closed || deadReason != null) break;
                    long t = now();
                    long staleMs = Math.max(3000L, (long) keepaliveIntervalMs * 3L);
                    if (authed && lastRxMs > 0 && (t - lastRxMs) > staleMs) {
                        markDeadLocked("原生 UDP 隧道失活：超过 "
                                + Math.max(1, staleMs / 1000L) + " 秒未收到合法回包");
                        break;
                    }
                    if (authed && peerAddr != null) {
                        long due = lastKeepaliveMs + keepaliveIntervalMs;
                        if (t >= due) {
                            try {
                                TunnelCrypto.SealedPacket sealed = sendCipher.seal(
                                        new byte[] {(byte) FRAME_KEEPALIVE});
                                datagram = sealed.datagram;
                                addr = peerAddr;
                                lastKeepaliveMs = t;
                                keepalivesSent += 1;
                            } catch (TunnelCrypto.CryptoFailure ignored) {
                            }
                        } else {
                            try {
                                lock.wait(Math.max(1, Math.min(200, due - t)));
                            } catch (InterruptedException ignored) {
                            }
                            continue;
                        }
                    } else {
                        try {
                            lock.wait(200);
                        } catch (InterruptedException ignored) {
                        }
                        continue;
                    }
                }
                if (datagram != null && addr != null) {
                    boolean ok = sendTo(addr, datagram);
                    synchronized (lock) {
                        if (ok) {
                            consecutiveSendFailures = 0;
                            packetsSent += 1;
                            bytesSent += datagram.length;
                        } else if (authed && ++consecutiveSendFailures >= 20) {
                            markDeadLocked("原生 UDP 隧道连续发送失败");
                        }
                    }
                }
            }
            String reason = deadReason;
            boolean wasClosed;
            synchronized (lock) {
                wasClosed = closed;
            }
            if (reason != null && !wasClosed) {
                handleSessionDead(this, reason);
            }
        }

        // ------------------------------------------------------------- 流操作
        private int allocStreamIdLocked() {
            for (int i = 0; i < 1000000; i += 1) {
                nextStreamId += 1;
                if (nextStreamId == 0xFFFFFFFF || nextStreamId <= 0) nextStreamId = 1;
                int sid = nextStreamId;
                if (!inbound.containsKey(sid) && !cancelledStreams.contains(sid)
                        && !closedIds.contains(sid) && !finishedInbound.contains(sid)) {
                    return sid;
                }
            }
            return ++nextStreamId;
        }

        TunnelStream openRequest(String method, String path, Map<String, String> headers,
                                 byte[] body) throws IOException {
            byte[] payload = body == null ? new byte[0] : body;
            if (payload.length > MAX_REQUEST_BODY) {
                throw new IOException("请求体超过上限 " + MAX_REQUEST_BODY + " 字节");
            }
            return openRequestFrom(method, path, headers,
                    new java.io.ByteArrayInputStream(payload), payload.length);
        }

        TunnelStream openRequestFrom(String method, String path, Map<String, String> headers,
                                     InputStream bodyIn, long contentLength) throws IOException {
            String m = method == null ? "GET" : method.trim().toUpperCase(Locale.ROOT);
            if (m.isEmpty()) m = "GET";
            if (path == null) path = "";
            if (contentLength < 0 || contentLength > MAX_REQUEST_BODY) {
                throw new IOException("请求体超过上限 " + MAX_REQUEST_BODY + " 字节");
            }
            int sid;
            InboundStream st;
            synchronized (lock) {
                if (closed) throw new IOException("会话已关闭");
                sid = allocStreamIdLocked();
                st = new InboundStream(sid);
                inbound.put(sid, st);
                streamsOpened += 1;
            }
            byte[] openFrame;
            try {
                openFrame = encodeStreamOpenRequest(sid, m, path, headers);
            } catch (IllegalArgumentException e) {
                synchronized (lock) {
                    inbound.remove(sid);
                    markClosedIdLocked(sid);
                }
                st.fail(e.getMessage());
                throw new IOException(e.getMessage());
            }
            try {
                enqueueStreamFrame(sid, openFrame);
                int offset = 0;
                long remaining = contentLength;
                byte[] buf = new byte[4096];
                while (remaining > 0) {
                    int want = (int) Math.min(buf.length, remaining);
                    int n = bodyIn.read(buf, 0, want);
                    if (n < 0) throw new IOException("请求体提前结束");
                    if (n == 0) continue;
                    int pos = 0;
                    while (pos < n) {
                        int len = Math.min(TunnelCrypto.MAX_DATA_CHUNK, n - pos);
                        byte[] part = Arrays.copyOfRange(buf, pos, pos + len);
                        enqueueStreamFrame(sid, encodeStreamData(sid, offset, part));
                        offset += len;
                        pos += len;
                        remaining -= len;
                    }
                }
                enqueueStreamFrame(sid, encodeStreamFin(sid, offset));
            } catch (IOException e) {
                cancelStream(sid, RST_PROTOCOL);
                throw e;
            }
            return new TunnelStream(this, st, sid);
        }

        void enqueueStreamFrame(int sid, byte[] frame) throws IOException {
            synchronized (lock) {
                while (!closed && !cancelledStreams.contains(sid)) {
                    Deque<byte[]> q = streamQueues.get(sid);
                    if (q == null || q.size() < MAX_STREAM_QUEUE) break;
                    try {
                        lock.wait(200);
                    } catch (InterruptedException e) {
                        Thread.currentThread().interrupt();
                        throw new IOException("入队被中断");
                    }
                }
                if (closed) throw new IOException("会话已关闭");
                if (cancelledStreams.contains(sid)) throw new IOException("流已取消");
                Deque<byte[]> q = streamQueues.get(sid);
                if (q == null) {
                    q = new ArrayDeque<>();
                    streamQueues.put(sid, q);
                }
                q.addLast(frame);
                if (queuedIds.add(sid)) rrStreams.addLast(sid);
                lock.notifyAll();
            }
        }

        boolean cancelStream(int sid, int code) {
            synchronized (lock) {
                return cancelStreamLocked(sid, code);
            }
        }

        private boolean cancelStreamLocked(int sid, int code) {
            if (closedIds.contains(sid)) return false;
            cancelledStreams.add(sid);
            markFinishedInboundLocked(sid);
            InboundStream st = inbound.remove(sid);
            if (st != null) st.markReset(code);
            queuedIds.remove(sid);
            streamQueues.remove(sid);
            streamsCancelled += 1;
            if (!closed) {
                try {
                    ctrlQueue.addLast(new FrameItem(sid, encodeStreamRst(sid, code), true));
                } catch (Exception ignored) {
                }
            }
            lock.notifyAll();
            return true;
        }

        Map<String, Object> statsSnapshot() {
            synchronized (lock) {
                Map<String, Object> snap = new LinkedHashMap<>();
                snap.put("packets_sent", packetsSent);
                snap.put("packets_received", packetsReceived);
                snap.put("bytes_sent", bytesSent);
                snap.put("bytes_received", bytesReceived);
                snap.put("reliable_sent", reliableSent);
                snap.put("retransmits", retransmits);
                snap.put("replay_dropped", replayDropped);
                snap.put("crypto_errors", cryptoErrors);
                snap.put("sacks_sent", sacksSent);
                snap.put("sacks_received", sacksReceived);
                snap.put("punch_sent", punchSent);
                snap.put("punch_acked", punchAcked);
                snap.put("keepalives_sent", keepalivesSent);
                snap.put("streams_opened", streamsOpened);
                snap.put("streams_finished", streamsFinished);
                snap.put("streams_cancelled", streamsCancelled);
                snap.put("window_reductions", windowReductions);
                snap.put("rto_retransmits", rtoRetransmits);
                snap.put("window", windowCur);
                snap.put("max_window", maxWindow);
                snap.put("srtt_ms", srttMs);
                snap.put("rto_ms", rtoMs);
                snap.put("unacked", unacked.size());
                snap.put("active_streams", inbound.size());
                snap.put("authed", authed);
                snap.put("path_locked", pathLocked);
                return snap;
            }
        }
    }

    // ------------------------------------------------------------------ 状态 JSON
    public String statusJson() {
        Session s = activeSession;
        Map<String, Object> stats;
        if (s != null) {
            stats = s.statsSnapshot();
        } else {
            stats = new LinkedHashMap<>();
            stats.put("packets_sent", 0);
            stats.put("packets_received", 0);
            stats.put("bytes_sent", 0);
            stats.put("bytes_received", 0);
            stats.put("reliable_sent", 0);
            stats.put("retransmits", 0);
            stats.put("replay_dropped", 0);
            stats.put("crypto_errors", 0);
            stats.put("sacks_sent", 0);
            stats.put("sacks_received", 0);
            stats.put("punch_sent", 0);
            stats.put("punch_acked", 0);
            stats.put("keepalives_sent", 0);
            stats.put("streams_opened", 0);
            stats.put("streams_finished", 0);
            stats.put("streams_cancelled", 0);
            stats.put("window_reductions", 0);
            stats.put("rto_retransmits", 0);
            stats.put("window", 0);
            stats.put("max_window", 0);
            stats.put("srtt_ms", 0);
            stats.put("rto_ms", 0);
            stats.put("unacked", 0);
            stats.put("active_streams", 0);
            stats.put("authed", false);
            stats.put("path_locked", false);
        }
        Map<String, Object> out = new LinkedHashMap<>();
        out.put("ok", true);
        out.put("supported", true);
        out.put("protocol", TunnelCrypto.PROTOCOL_NAME);
        out.put("version", PROTOCOL_VERSION);
        out.put("state", state);
        out.put("connected", connected);
        out.put("authOk", authOk);
        out.put("proxyPort", proxyPort);
        out.put("proxyUrl", proxyPort > 0 ? ("http://127.0.0.1:" + proxyPort) : "");
        out.put("proxyToken", proxyToken == null ? "" : proxyToken);
        out.put("error", lastError == null ? "" : lastError);
        out.put("codeInvalid", codeInvalid);
        out.put("status", authStatus);
        out.put("remaining", authRemaining);
        out.put("retryAfter", authRetryAfter);
        out.put("retry_after", authRetryAfter);
        out.put("peer", peerText == null ? "" : peerText);
        out.put("client_id", clientId);
        out.put("connectedAtMs", connectedAtMs);
        out.put("stats", stats);
        return MiniJson.stringify(out);
    }
}
