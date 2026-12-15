/**
 * 公共免费信令客户端（Android 原生加密 UDP 隧道用）：
 * 与 public_signal.py / web/public_signal.js 完全互通的线协议。
 *
 *   topic = "photosorter/v1/" + hex(sha256("ps-topic:" + CODE)).substring(0,24)
 *   key   = HKDF-SHA256(ikm = CODE.upper(), salt = "photosorter-signal-v1", info = "e2e-key", len=32)
 *   wire  = {"v":1,"id":hex,"n":base64(nonce12),"c":base64(AES-256-GCM(key,nonce,json,aad=topic))}
 *
 * 传输：公共免费 MQTT Broker（TLS 多节点自动切换），零账号/零私钥。公共节点上人人可订阅，
 * 所以信令明文（udp_offer/udp_answer/udp_ice，含候选 IP/端口）全部在端侧加密封装。
 */
package com.photosorter.mobile;

import java.io.ByteArrayOutputStream;
import java.io.DataInputStream;
import java.io.IOException;
import java.io.InputStream;
import java.io.OutputStream;
import java.net.InetSocketAddress;
import java.net.Socket;
import java.nio.charset.StandardCharsets;
import java.security.MessageDigest;
import java.util.ArrayList;
import java.util.Collections;
import java.util.LinkedHashMap;
import java.util.List;
import java.util.Locale;
import java.util.Map;

import javax.net.ssl.SSLParameters;
import javax.net.ssl.SSLSocket;
import javax.net.ssl.SSLSocketFactory;

public final class PublicSignalClient {
    private static final String TOPIC_PREFIX = "photosorter/v1/";
    private static final byte[] SALT = "photosorter-signal-v1".getBytes(StandardCharsets.UTF_8);
    private static final byte[] INFO = "e2e-key".getBytes(StandardCharsets.UTF_8);

    private static final Object[][] BROKERS = new Object[][] {
            {"broker.emqx.io", 8883, Boolean.TRUE},
            {"broker.hivemq.com", 8883, Boolean.TRUE},
            {"broker.emqx.io", 1883, Boolean.FALSE},
    };

    private static final class Msg {
        long id;
        String toClient;
        Map<String, Object> payload;
        double ts;
    }

    private final String code;
    private final String topic;
    private final byte[] key;
    private final String mqttClientId;
    private final Object lock = new Object();
    private final Object writeLock = new Object();
    private final List<Msg> inbox = new ArrayList<>();
    private final List<String> pendingPubs = new ArrayList<>();
    private long seq = 0;
    private volatile boolean running = false;
    private volatile boolean connected = false;
    private volatile Socket socket;
    private volatile String brokerName = "";
    private volatile String lastError = "";
    private Thread worker;
    private int brokerIndex = 0;

    public PublicSignalClient(String codeText) {
        this.code = codeText == null ? "" : codeText.trim().toUpperCase(Locale.ROOT);
        this.topic = buildTopic(this.code);
        this.key = buildKey(this.code);
        this.mqttClientId = "ps-" + TunnelCrypto.hex(TunnelCrypto.randomBytes(8));
    }

    public String getBrokerName() {
        return brokerName;
    }

    public boolean isConnected() {
        return connected;
    }

    public String getLastError() {
        return lastError;
    }

    // ------------------------------------------------------------------ 加密/线协议
    static String buildTopic(String code) {
        try {
            MessageDigest md = MessageDigest.getInstance("SHA-256");
            byte[] digest = md.digest(("ps-topic:" + code).getBytes(StandardCharsets.UTF_8));
            String hex = TunnelCrypto.hex(digest);
            return TOPIC_PREFIX + hex.substring(0, 24);
        } catch (Exception e) {
            throw new IllegalStateException("SHA-256 unavailable", e);
        }
    }

    static byte[] buildKey(String code) {
        try {
            return TunnelCrypto.hkdfSha256(code.getBytes(StandardCharsets.UTF_8), SALT, INFO, 32);
        } catch (Exception e) {
            throw new IllegalStateException("HKDF unavailable", e);
        }
    }

    private String seal(Object plainObj) throws Exception {
        byte[] raw = MiniJson.stringify(plainObj).getBytes(StandardCharsets.UTF_8);
        byte[] nonce = TunnelCrypto.randomBytes(12);
        byte[] ct = TunnelCrypto.aesGcmEncrypt(key, nonce, raw, topic.getBytes(StandardCharsets.UTF_8));
        Map<String, Object> wire = new LinkedHashMap<>();
        wire.put("v", 1);
        wire.put("id", TunnelCrypto.hex(TunnelCrypto.randomBytes(8)));
        wire.put("n", TunnelCrypto.base64Encode(nonce));
        wire.put("c", TunnelCrypto.base64Encode(ct));
        return MiniJson.stringify(wire);
    }

    Map<String, Object> openForTest(String wireText) {
        return open(wireText);
    }

    private Map<String, Object> open(String wireText) {
        try {
            Map<String, Object> wire = MiniJson.parseObject(wireText);
            if (wire == null || MiniJson.num(wire, "v", 0) != 1) return null;
            byte[] nonce = TunnelCrypto.base64Decode(MiniJson.str(wire, "n", ""));
            byte[] ct = TunnelCrypto.base64Decode(MiniJson.str(wire, "c", ""));
            if (nonce.length != 12 || ct.length < 16) return null;
            byte[] pt = TunnelCrypto.aesGcmDecrypt(key, nonce, ct, topic.getBytes(StandardCharsets.UTF_8));
            if (pt == null) return null;
            return MiniJson.parseObject(new String(pt, StandardCharsets.UTF_8));
        } catch (Exception e) {
            return null;
        }
    }

    // ------------------------------------------------------------------ 生命周期
    public synchronized void start() {
        if (running) return;
        running = true;
        worker = new Thread(new Runnable() {
            @Override
            public void run() {
                workerLoop();
            }
        }, "public-signal-mqtt");
        worker.setDaemon(true);
        worker.start();
    }

    public synchronized void stop() {
        running = false;
        connected = false;
        Socket s = socket;
        socket = null;
        if (s != null) {
            try { s.close(); } catch (Exception ignored) {}
        }
        Thread t = worker;
        worker = null;
        if (t != null && t != Thread.currentThread()) {
            try { t.join(1200); } catch (InterruptedException ignored) { Thread.currentThread().interrupt(); }
        }
    }

    private void workerLoop() {
        while (running) {
            try {
                Socket s = connectBroker();
                if (s == null) {
                    Thread.sleep(1600);
                    continue;
                }
                socket = s;
                connected = true;
                lastError = "";
                writeSubscribe(s);
                synchronized (lock) {
                    for (String pub : pendingPubs) sendPublish(s, pub);
                    pendingPubs.clear();
                }
                long lastPing = System.currentTimeMillis();
                DataInputStream in = new DataInputStream(s.getInputStream());
                while (running && socket == s) {
                    s.setSoTimeout(1200);
                    int first;
                    try {
                        first = in.readUnsignedByte();
                    } catch (java.net.SocketTimeoutException te) {
                        long t = System.currentTimeMillis();
                        if (t - lastPing > 25000) {
                            sendRaw(s, new byte[] {(byte) 0xC0, 0x00});
                            lastPing = t;
                        }
                        continue;
                    }
                    int mult = 1;
                    int length = 0;
                    int b;
                    do {
                        b = in.readUnsignedByte();
                        length += (b & 0x7F) * mult;
                        mult *= 128;
                        if (mult > 128 * 128 * 128) throw new IOException("remaining length overflow");
                    } while ((b & 0x80) != 0);
                    byte[] body = new byte[length];
                    in.readFully(body);
                    int kind = first >> 4;
                    if (kind == 3) handlePublish(first, body);
                }
            } catch (Exception e) {
                if (running) {
                    lastError = "公共信令连接中断：" + e.getClass().getSimpleName();
                }
            } finally {
                connected = false;
                brokerIndex = (brokerIndex + 1) % BROKERS.length;
                Socket s = socket;
                socket = null;
                if (s != null) {
                    try { s.close(); } catch (Exception ignored) {}
                }
            }
            if (running) {
                try { Thread.sleep(700); } catch (InterruptedException ignored) { Thread.currentThread().interrupt(); }
            }
        }
    }

    private Socket connectBroker() {
        int n = BROKERS.length;
        for (int step = 0; step < n; step += 1) {
            int idx = (brokerIndex + step) % n;
            String host = String.valueOf(BROKERS[idx][0]);
            int port = ((Number) BROKERS[idx][1]).intValue();
            boolean tls = Boolean.TRUE.equals(BROKERS[idx][2]);
            Socket raw = null;
            try {
                raw = new Socket();
                raw.connect(new InetSocketAddress(host, port), 6000);
                raw.setSoTimeout(6000);
                Socket s = raw;
                if (tls) {
                    SSLSocket ssl = (SSLSocket) ((SSLSocketFactory) SSLSocketFactory.getDefault())
                            .createSocket(raw, host, port, true);
                    SSLParameters sslParams = ssl.getSSLParameters();
                    sslParams.setEndpointIdentificationAlgorithm("HTTPS");
                    ssl.setSSLParameters(sslParams);
                    ssl.startHandshake();
                    s = ssl;
                }
                sendConnect(s);
                DataInputStream in = new DataInputStream(s.getInputStream());
                int first = in.readUnsignedByte();
                int mult = 1;
                int length = 0;
                int b;
                do {
                    b = in.readUnsignedByte();
                    length += (b & 0x7F) * mult;
                    mult *= 128;
                } while ((b & 0x80) != 0);
                byte[] body = new byte[length];
                in.readFully(body);
                if ((first >> 4) != 2 || body.length < 2 || body[1] != 0) {
                    throw new IOException("CONNACK rejected");
                }
                brokerIndex = idx;
                brokerName = host + ":" + port;
                return s;
            } catch (Exception e) {
                lastError = host + ":" + port + " " + e.getClass().getSimpleName();
                try { if (raw != null) raw.close(); } catch (Exception ignored) {}
            }
        }
        return null;
    }

    // ------------------------------------------------------------------ MQTT 编解码
    private static byte[] utf8Field(String text) {
        byte[] raw = text.getBytes(StandardCharsets.UTF_8);
        byte[] out = new byte[2 + raw.length];
        out[0] = (byte) ((raw.length >> 8) & 0xff);
        out[1] = (byte) (raw.length & 0xff);
        System.arraycopy(raw, 0, out, 2, raw.length);
        return out;
    }

    private static byte[] packet(int typeFlags, byte[] body) {
        ByteArrayOutputStream out = new ByteArrayOutputStream();
        out.write(typeFlags);
        int x = body.length;
        do {
            int digit = x % 128;
            x /= 128;
            if (x > 0) digit |= 0x80;
            out.write(digit);
        } while (x > 0);
        out.write(body, 0, body.length);
        return out.toByteArray();
    }

    private void sendRaw(Socket s, byte[] data) throws IOException {
        synchronized (writeLock) {
            OutputStream os = s.getOutputStream();
            os.write(data);
            os.flush();
        }
    }

    private void sendConnect(Socket s) throws IOException {
        ByteArrayOutputStream body = new ByteArrayOutputStream();
        body.write(utf8Field("MQTT"), 0, utf8Field("MQTT").length);
        body.write(4);
        body.write(0x02);
        body.write(0);
        body.write(50);
        byte[] cid = utf8Field(mqttClientId);
        body.write(cid, 0, cid.length);
        sendRaw(s, packet(0x10, body.toByteArray()));
    }

    private void writeSubscribe(Socket s) throws IOException {
        ByteArrayOutputStream body = new ByteArrayOutputStream();
        body.write(0);
        body.write(1);
        byte[] t = utf8Field(topic);
        body.write(t, 0, t.length);
        body.write(0);
        sendRaw(s, packet(0x82, body.toByteArray()));
    }

    private void sendPublish(Socket s, String wireText) throws IOException {
        ByteArrayOutputStream body = new ByteArrayOutputStream();
        byte[] t = utf8Field(topic);
        body.write(t, 0, t.length);
        byte[] payload = wireText.getBytes(StandardCharsets.UTF_8);
        body.write(payload, 0, payload.length);
        sendRaw(s, packet(0x30, body.toByteArray()));
    }

    private void handlePublish(int first, byte[] body) {
        try {
            int tlen = ((body[0] & 0xff) << 8) | (body[1] & 0xff);
            String msgTopic = new String(body, 2, tlen, StandardCharsets.UTF_8);
            if (!topic.equals(msgTopic)) return;
            int qos = (first & 0x06) >> 1;
            int off = 2 + tlen + (qos > 0 ? 2 : 0);
            String text = new String(body, off, body.length - off, StandardCharsets.UTF_8);
            Map<String, Object> plain = open(text);
            if (plain == null) return;
            String kind = MiniJson.str(plain, "t", "").toLowerCase(Locale.ROOT);
            if (!"sig".equals(kind)) return;
            if (!"host".equalsIgnoreCase(MiniJson.str(plain, "from", ""))) return;
            Map<String, Object> payload = MiniJson.map(plain.get("payload"));
            if (payload == null) return;
            String toClient = MiniJson.str(plain, "to_client", "");
            if (!toClient.isEmpty() && !toClient.equals(mqttTargetClientId)) return;
            Msg m = new Msg();
            m.toClient = toClient;
            m.payload = payload;
            m.ts = System.currentTimeMillis() / 1000.0;
            synchronized (lock) {
                seq += 1;
                m.id = seq;
                inbox.add(m);
                if (inbox.size() > 400) {
                    inbox.subList(0, inbox.size() - 400).clear();
                }
            }
        } catch (Exception ignored) {
        }
    }

    private volatile String mqttTargetClientId = "";

    /** 设置本隧道实例的 client_id（用于过滤只发给自己的宿主信令）。 */
    public void setClientId(String clientId) {
        this.mqttTargetClientId = clientId == null ? "" : clientId.trim();
    }

    // ------------------------------------------------------------------ 对外信令 API
    public boolean publishClientSignal(String clientId, String payloadJson) {
        try {
            Map<String, Object> payloadObj = MiniJson.parseObject(payloadJson);
            if (payloadObj == null) payloadObj = new LinkedHashMap<>();
            Map<String, Object> plain = new LinkedHashMap<>();
            plain.put("t", "sig");
            plain.put("from", "client");
            plain.put("client_id", clientId);
            plain.put("to_client", "host");
            plain.put("payload", payloadObj);
            String wire = seal(plain);
            Socket s = socket;
            if (s != null && connected) {
                try {
                    sendPublish(s, wire);
                    return true;
                } catch (Exception e) {
                    lastError = "发送公共信令失败：" + e.getClass().getSimpleName();
                }
            }
            synchronized (lock) {
                if (pendingPubs.size() < 100) pendingPubs.add(wire);
            }
            return true;
        } catch (Exception e) {
            lastError = "封装公共信令失败：" + e.getClass().getSimpleName();
            return false;
        }
    }

    /** 返回与 bridge GET /bridge/signal?role=client 相同结构的 JSON（供 NativeUdpTunnel 复用解析）。 */
    public String pollJson(long after) {
        synchronized (lock) {
            List<Object> messages = new ArrayList<>();
            long next = after;
            for (Msg m : inbox) {
                if (m.id <= after) continue;
                Map<String, Object> item = new LinkedHashMap<>();
                item.put("id", m.id);
                item.put("from", "host");
                item.put("from_role", "host");
                item.put("client_id", "host");
                item.put("to_client", m.toClient);
                item.put("payload", m.payload);
                item.put("ts", m.ts);
                messages.add(item);
                next = Math.max(next, m.id);
            }
            Map<String, Object> out = new LinkedHashMap<>();
            out.put("ok", Boolean.TRUE);
            out.put("code", code);
            out.put("messages", messages);
            out.put("next", next);
            out.put("latest_id", seq);
            out.put("expires_in", 0);
            return MiniJson.stringify(out);
        }
    }

    public void ack(long upTo) {
        synchronized (lock) {
            List<Msg> kept = new ArrayList<>();
            for (Msg m : inbox) {
                if (m.id > upTo) kept.add(m);
            }
            inbox.clear();
            inbox.addAll(kept);
        }
    }

    public long latestSeq() {
        synchronized (lock) {
            return seq;
        }
    }
}
