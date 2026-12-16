/**
 *
 * 与 public_beacon.py / web/p2p_client.js 保持同协议：
 *   话题 = <prefix>-<sha256(prefix + ":" + code).hex()[:20]>
 *   手机端直接读写 https://ntfy.sh/<prefix> 公共话题（不绑定任何私人 IP）；
 *   原生 UDP 隧道 NativeUdpTunnel.httpJson 在 bridgeUrl 为 ntfy 信标时改走本类，
 *   保持 /bridge/signal 的请求/响应 JSON 契约不变（resolve 仍由 JS 端完成）。
 */
package com.photosorter.mobile;

import java.io.ByteArrayOutputStream;
import java.io.InputStream;
import java.io.OutputStream;
import java.net.HttpURLConnection;
import java.net.Proxy;
import java.net.URL;
import java.net.URLDecoder;
import java.net.URLEncoder;
import java.nio.charset.StandardCharsets;
import java.security.MessageDigest;
import java.util.ArrayList;
import java.util.Collections;
import java.util.Comparator;
import java.util.LinkedHashMap;
import java.util.List;
import java.util.Locale;
import java.util.Map;

public final class BeaconBridge {
    private BeaconBridge() {}

    private static final long CACHE_MS = 500L;
    private static final Map<String, CacheEntry> POLL_CACHE = new LinkedHashMap<>();

    private static final class CacheEntry {
        long at;
        List<Map<String, Object>> items;
    }

    static boolean isBeaconUrl(String url) {
        String text = url == null ? "" : url.trim();
        if (text.isEmpty()) return false;
        String low = text.toLowerCase(Locale.ROOT);
        if (low.startsWith("ntfy://")) return true;
        try {
            String withScheme = text.contains("://") ? text : ("https://" + text);
            URL u = new URL(withScheme);
            String host = u.getHost() == null ? "" : u.getHost().toLowerCase(Locale.ROOT);
            return host.equals("ntfy.sh") || host.endsWith(".ntfy.sh");
        } catch (Exception e) {
            return false;
        }
    }

    static String baseHttp(String url) {
        String text = url == null ? "" : url.trim();
        while (text.endsWith("/")) text = text.substring(0, text.length() - 1);
        if (text.toLowerCase(Locale.ROOT).startsWith("ntfy://")) {
            String rest = text.substring(7);
            String hostPart = rest.split("/", 2)[0];
            String hostOnly = hostPart.split(":", 2)[0].toLowerCase(Locale.ROOT);
            String scheme = (hostOnly.equals("127.0.0.1") || hostOnly.equals("localhost")
                    || hostOnly.equals("[::1]")) ? "http://" : "https://";
            return scheme + rest;
        }
        if (!text.contains("://")) return "https://" + text;
        return text;
    }

    static String originOf(String url) {
        String full = baseHttp(url);
        try {
            URL u = new URL(full);
            String port = u.getPort() > 0 ? (":" + u.getPort()) : "";
            return u.getProtocol() + "://" + u.getHost() + port;
        } catch (Exception e) {
            return full;
        }
    }

    static String prefixOf(String baseHttp) {
        try {
            URL u = new URL(baseHttp);
            String path = u.getPath() == null ? "" : u.getPath();
            String[] parts = path.split("/");
            String last = "";
            for (String p : parts) if (p != null && !p.isEmpty()) last = p;
            if (last.isEmpty()) last = "photosorter-v1";
            StringBuilder clean = new StringBuilder();
            for (int i = 0; i < last.length(); i++) {
                char ch = last.charAt(i);
                if ((ch >= 'a' && ch <= 'z') || (ch >= 'A' && ch <= 'Z')
                        || (ch >= '0' && ch <= '9') || ch == '-' || ch == '_') {
                    clean.append(ch);
                }
            }
            String out = clean.length() == 0 ? "photosorter" : clean.toString();
            return out.length() > 32 ? out.substring(0, 32) : out;
        } catch (Exception e) {
            return "photosorter-v1";
        }
    }

    static String sha256Hex(String text) {
        try {
            MessageDigest md = MessageDigest.getInstance("SHA-256");
            byte[] dig = md.digest(text.getBytes(StandardCharsets.UTF_8));
            StringBuilder sb = new StringBuilder();
            for (byte b : dig) sb.append(String.format("%02x", b & 0xFF));
            return sb.toString();
        } catch (Exception e) {
            return "";
        }
    }

    static String normalizeCode(String raw) {
        String s = raw == null ? "" : raw.toUpperCase(Locale.ROOT);
        StringBuilder sb = new StringBuilder();
        for (int i = 0; i < s.length(); i++) {
            char ch = s.charAt(i);
            if ((ch >= 'A' && ch <= 'Z') || (ch >= '0' && ch <= '9')) sb.append(ch);
        }
        return sb.toString();
    }

    static String topicFor(String baseHttp, String code) {
        String prefix = prefixOf(baseHttp);
        String norm = normalizeCode(code);
        String digest = sha256Hex(prefix + ":" + norm);
        if (digest.length() > 20) digest = digest.substring(0, 20);
        String topic = prefix + "-" + digest;
        return topic.length() > 64 ? topic.substring(0, 64) : topic;
    }

    private static String encode(String s) {
        try {
            return URLEncoder.encode(s == null ? "" : s, "UTF-8");
        } catch (Exception e) {
            return s == null ? "" : s;
        }
    }

    private static String decode(String s) {
        try {
            return URLDecoder.decode(s == null ? "" : s, "UTF-8");
        } catch (Exception e) {
            return s == null ? "" : s;
        }
    }

    private static String newMid() {
        return Long.toHexString(System.nanoTime())
                + Long.toHexString(Double.doubleToLongBits(Math.random()));
    }

    // ------------------------------------------------------------------ ntfy HTTP
    private static NativeUdpTunnel.HttpResult httpText(String method, String urlText,
                                                      String body, String contentType, int timeoutMs) {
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
            conn.setRequestProperty("Accept", "text/plain, application/x-ndjson, */*");
            conn.setRequestProperty("Connection", "close");
            if (body != null) {
                byte[] bytes = body.getBytes(StandardCharsets.UTF_8);
                conn.setDoOutput(true);
                conn.setRequestProperty("Content-Type", contentType);
                conn.setFixedLengthStreamingMode(bytes.length);
                OutputStream os = conn.getOutputStream();
                os.write(bytes);
                os.flush();
                os.close();
            }
            int status = conn.getResponseCode();
            InputStream is = status >= 400 ? conn.getErrorStream() : conn.getInputStream();
            String text = readText(is, 1024 * 1024);
            return new NativeUdpTunnel.HttpResult(status, text);
        } catch (Exception e) {
            return new NativeUdpTunnel.HttpResult(0, "{\"ok\":false,\"error\":"
                    + MiniJson.quote(e.getClass().getSimpleName() + ": " + e.getMessage()) + "}");
        } finally {
            if (conn != null) {
                try { conn.disconnect(); } catch (Exception ignored) {}
            }
        }
    }

    private static String readText(InputStream in, int limit) {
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
            return new String(out.toByteArray(), StandardCharsets.UTF_8);
        } catch (Exception e) {
            return "";
        } finally {
            try { in.close(); } catch (Exception ignored) {}
        }
    }

    private static void publish(String origin, String topic, Map<String, Object> envelope) {
        String url = origin + "/" + encode(topic);
        httpText("POST", url, MiniJson.stringify(envelope), "text/plain; charset=utf-8", 3500);
        synchronized (POLL_CACHE) {
            String key = origin + "/" + topic;
            CacheEntry ce = POLL_CACHE.get(key);
            if (ce != null) ce.at = 0;
        }
    }

    private static List<Map<String, Object>> pollTopic(String origin, String topic,
                                                      boolean forceAll, int timeoutMs) {
        String key = origin + "/" + topic;
        synchronized (POLL_CACHE) {
            CacheEntry ce = POLL_CACHE.get(key);
            long now = System.currentTimeMillis();
            if (ce != null && !forceAll && (now - ce.at) < CACHE_MS) {
                return new ArrayList<>(ce.items);
            }
        }
        String url = origin + "/" + encode(topic) + "/json?poll=1&since=all";
        NativeUdpTunnel.HttpResult hr = httpText("GET", url, null, null, timeoutMs);
        if (hr.status < 200 || hr.status >= 300) {
            synchronized (POLL_CACHE) {
                CacheEntry ce = POLL_CACHE.get(key);
                if (ce != null) return new ArrayList<>(ce.items);
            }
            return new ArrayList<>();
        }
        List<Map<String, Object>> items = new ArrayList<>();
        for (String line : hr.body.split("\\r?\\n")) {
            String trimmed = line.trim();
            if (trimmed.isEmpty()) continue;
            try {
                Map<String, Object> item = MiniJson.parseObject(trimmed);
                Object ev = item.get("event");
                if (ev != null && !"message".equals(String.valueOf(ev))) continue;
                Object raw = item.get("message");
                Map<String, Object> payload;
                if (raw instanceof String) payload = MiniJson.parseObject((String) raw);
                else payload = MiniJson.map(raw);
                if (payload == null) continue;
                Map<String, Object> entry = new LinkedHashMap<>();
                entry.put("ntfy_id", MiniJson.str(item, "id", ""));
                entry.put("time", MiniJson.num(item, "time", 0));
                entry.put("payload", payload);
                items.add(entry);
            } catch (Exception ignored) {
            }
        }
        CacheEntry ce = new CacheEntry();
        ce.at = System.currentTimeMillis();
        ce.items = items;
        synchronized (POLL_CACHE) {
            if (POLL_CACHE.size() > 16) POLL_CACHE.clear();
            POLL_CACHE.put(key, ce);
        }
        return new ArrayList<>(items);
    }

    private static Map<String, Object> latestRoom(List<Map<String, Object>> items, String codeNorm) {
        Map<String, Object> latest = null;
        double latestTs = -1;
        for (Map<String, Object> item : items) {
            Map<String, Object> p = MiniJson.map(item.get("payload"));
            if (p == null) continue;
            String kind = MiniJson.str(p, "kind", "");
            if (!kind.equals("register") && !kind.equals("refresh") && !kind.equals("unregister")) {
                continue;
            }
            if (!normalizeCode(MiniJson.str(p, "code", "")).equals(codeNorm)) continue;
            double ts = numDouble(p.get("ts"));
            if (latest == null || ts >= latestTs) {
                latest = p;
                latestTs = ts;
            }
        }
        return latest;
    }

    private static double numDouble(Object value) {
        if (value instanceof Number) return ((Number) value).doubleValue();
        try {
            return Double.parseDouble(String.valueOf(value));
        } catch (Exception e) {
            return 0.0;
        }
    }

    // ------------------------------------------------------------------ /bridge/* 入口
    static NativeUdpTunnel.HttpResult request(String method, String urlText, String body, int timeoutMs) {
        String m = method == null ? "GET" : method.trim().toUpperCase(Locale.ROOT);
        String text = urlText == null ? "" : urlText;
        int idx = text.lastIndexOf("/bridge/");
        if (idx < 0) {
            return new NativeUdpTunnel.HttpResult(404,
                    "{\"ok\":false,\"error\":\"not_found\"}");
        }
        String bridgeBase = text.substring(0, idx);
        String rest = text.substring(idx);
        String baseHttp = baseHttp(bridgeBase);
        String origin = originOf(bridgeBase);
        String path = rest;
        String query = "";
        int qIdx = rest.indexOf('?');
        if (qIdx >= 0) {
            path = rest.substring(0, qIdx);
            String qs = rest.substring(qIdx + 1);
            Map<String, String> params = new LinkedHashMap<>();
            for (String pair : qs.split("&")) {
                if (pair.isEmpty()) continue;
                int eq = pair.indexOf('=');
                if (eq < 0) params.put(decode(pair), "");
                else params.put(decode(pair.substring(0, eq)), decode(pair.substring(eq + 1)));
            }
            query = qs;
            if (path.equals("/bridge/signal") && m.equals("GET")) {
                return handleGetSignal(origin, baseHttp, params, timeoutMs);
            }
        }
        if (path.equals("/bridge/signal") && m.equals("POST")) {
            return handlePostSignal(origin, baseHttp, body, timeoutMs);
        }
        if (path.equals("/bridge/signal/ack")) {
            return new NativeUdpTunnel.HttpResult(200,
                    "{\"ok\":true,\"removed\":0,\"queued\":0,\"latest_id\":0}");
        }
        if (path.startsWith("/bridge/relay/")) {
            return new NativeUdpTunnel.HttpResult(403,
                    "{\"ok\":false,\"error\":\"relay_not_supported_on_public_beacon\"}");
        }
        if (path.equals("/bridge/health")) {
            return new NativeUdpTunnel.HttpResult(200,
                    "{\"ok\":true,\"service\":\"photo-sorter-public-beacon\",\"mode\":\"ntfy-public\"}");
        }
        return new NativeUdpTunnel.HttpResult(404, "{\"ok\":false,\"error\":\"not_found\"}");
    }

    private static NativeUdpTunnel.HttpResult handlePostSignal(String origin, String baseHttp, String body, int timeoutMs) {
        try {
            Map<String, Object> in = MiniJson.parseObject(body == null ? "{}" : body);
            String codeNorm = normalizeCode(MiniJson.str(in, "code", ""));
            String sender = MiniJson.str(in, "from", "client").toLowerCase(Locale.ROOT);
            String fromRole = sender.equals("host") ? "host" : "client";
            String receiver = MiniJson.str(in, "to", fromRole.equals("host") ? "client" : "host");
            String toRole = receiver.equals("host") ? "host" : "client";
            String clientId = MiniJson.str(in, "client_id", "");
            Map<String, Object> payload = MiniJson.map(in.get("payload"));
            if (payload == null) payload = new LinkedHashMap<>();
            String topic = topicFor(baseHttp, codeNorm);
            Map<String, Object> env = new LinkedHashMap<>();
            env.put("v", 1);
            env.put("kind", "signal");
            env.put("code", codeNorm);
            env.put("from_role", fromRole);
            env.put("to_role", toRole);
            env.put("from", fromRole);
            env.put("to", receiver);
            env.put("client_id", clientId);
            env.put("to_client", toRole.equals("client") ? clientId : "");
            env.put("payload", payload);
            env.put("ts", System.currentTimeMillis() / 1000.0);
            env.put("mid", newMid());
            publish(origin, topic, env);
            Map<String, Object> out = new LinkedHashMap<>();
            out.put("ok", true);
            out.put("code", codeNorm);
            out.put("id", 0);
            out.put("queued", 1);
            return new NativeUdpTunnel.HttpResult(200, MiniJson.stringify(out));
        } catch (Exception e) {
            return new NativeUdpTunnel.HttpResult(400,
                    "{\"ok\":false,\"error\":" + MiniJson.quote("信令发布失败：" + e.getMessage()) + "}");
        }
    }

    private static NativeUdpTunnel.HttpResult handleGetSignal(String origin, String baseHttp,
                                                             Map<String, String> params, int timeoutMs) {
        String codeNorm = normalizeCode(params.get("code"));
        String clientId = params.containsKey("client_id") ? params.get("client_id") : "default";
        long after = 0;
        try {
            after = Long.parseLong(params.get("after") == null ? "0" : params.get("after"));
        } catch (Exception ignored) {
            after = 0;
        }
        if (after < 0) after = 0;
        boolean syncOnly = after >= 999999999L;
        String topic = topicFor(baseHttp, codeNorm);
        List<Map<String, Object>> items = pollTopic(origin, topic, true, timeoutMs);
        Map<String, Object> room = latestRoom(items, codeNorm);
        if (room == null || "unregister".equals(MiniJson.str(room, "kind", ""))) {
            return new NativeUdpTunnel.HttpResult(404,
                    "{\"ok\":false,\"error\":\"配对码不存在或已过期\"}");
        }
        double roomTs = numDouble(room.get("ts"));
        double ttl = numDouble(room.get("ttl"));
        if (ttl <= 0) ttl = 900;
        double now = System.currentTimeMillis() / 1000.0;
        if (roomTs > 0 && (now - roomTs) > ttl) {
            return new NativeUdpTunnel.HttpResult(404,
                    "{\"ok\":false,\"error\":\"配对码不存在或已过期\"}");
        }
        List<Map<String, Object>> messages = new ArrayList<>();
        long latestId = 0;
        for (Map<String, Object> item : items) {
            Map<String, Object> p = MiniJson.map(item.get("payload"));
            if (p == null) continue;
            if (!"signal".equals(MiniJson.str(p, "kind", ""))) continue;
            if (!normalizeCode(MiniJson.str(p, "code", "")).equals(codeNorm)) continue;
            double msgTime = numDouble(item.get("time"));
            if (msgTime <= 0) msgTime = numDouble(p.get("ts"));
            if (msgTime > 0 && msgTime < roomTs - 3.0) continue;
            String fromRole = MiniJson.str(p, "from_role",
                    "host".equals(MiniJson.str(p, "from", "")) ? "host" : "client");
            String toRole = MiniJson.str(p, "to_role",
                    "host".equals(MiniJson.str(p, "to", "")) ? "host" : "client");
            if (!fromRole.equals("host")) continue;
            if (!toRole.equals("client") && !"client".equals(MiniJson.str(p, "to", ""))
                    && !"*".equals(MiniJson.str(p, "to", ""))) continue;
            String target = MiniJson.str(p, "to_client", "");
            if (target.isEmpty()) target = MiniJson.str(p, "client_id", "");
            if (!target.isEmpty() && !target.equals(clientId)) continue;
            long sid = MiniJson.num(p, "id", 0);
            if (sid <= 0) continue;
            if (sid > latestId) latestId = sid;
            if (syncOnly || sid <= after) continue;
            Map<String, Object> msg = new LinkedHashMap<>();
            msg.put("id", sid);
            msg.put("from", "host");
            msg.put("to", "client");
            msg.put("payload", p.get("payload") == null
                    ? new LinkedHashMap<String, Object>() : p.get("payload"));
            msg.put("ts", numDouble(p.get("ts")));
            msg.put("from_role", fromRole);
            msg.put("to_role", toRole);
            msg.put("client_id", MiniJson.str(p, "client_id", ""));
            msg.put("to_client", MiniJson.str(p, "to_client", ""));
            messages.add(msg);
        }
        Collections.sort(messages, new Comparator<Map<String, Object>>() {
            @Override
            public int compare(Map<String, Object> a, Map<String, Object> b) {
                return Long.compare(MiniJson.num(a, "id", 0), MiniJson.num(b, "id", 0));
            }
        });
        Map<String, Object> out = new LinkedHashMap<>();
        out.put("ok", true);
        out.put("code", codeNorm);
        out.put("messages", messages);
        out.put("next", messages.isEmpty() ? after : MiniJson.num(messages.get(messages.size() - 1), "id", after));
        out.put("latest_id", latestId);
        out.put("expires_in", Math.max(0.0, ttl - Math.max(0.0, now - roomTs)));
        return new NativeUdpTunnel.HttpResult(200, MiniJson.stringify(out));
    }
}
