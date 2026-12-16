/**
 *
 * 用法（由 tests/test_android_java.py 调用；桥接/宿主是真实 Python bridge_server.py + udp_tunnel.py）：
 *   TunnelIntegrationSelfTest full <bridgeUrl> <code> <pin> <clientId>
 *   TunnelIntegrationSelfTest status <bridgeUrl> <code> <pin> <clientId> <waitState>
 * 输出一行 `RESULT {json}`，退出码 0=成功完成（无论连接是否成功，状态由 JSON 决定）。
 */
package com.photosorter.mobile;

import java.io.ByteArrayOutputStream;
import java.io.FileDescriptor;
import java.io.FileOutputStream;
import java.io.InputStream;
import java.io.OutputStream;
import java.io.PrintStream;
import java.net.HttpURLConnection;
import java.net.InetSocketAddress;
import java.net.Proxy;
import java.net.Socket;
import java.net.URL;
import java.nio.charset.StandardCharsets;
import java.security.MessageDigest;
import java.util.LinkedHashMap;
import java.util.Map;

public final class TunnelIntegrationSelfTest {
    public static void main(String[] args) throws Exception {
        System.setProperty("sun.net.http.allowRestrictedHeaders", "true");
        System.setOut(new PrintStream(new FileOutputStream(FileDescriptor.out), true, "UTF-8"));
        if (args.length < 5) {
            System.err.println("usage: TunnelIntegrationSelfTest <full|status> <bridgeUrl> <code> <pin> <clientId> [waitState]");
            System.exit(2);
            return;
        }
        String mode = args[0];
        String bridgeUrl = args[1];
        String code = args[2];
        String pin = args[3];
        String clientId = args[4];
        String waitState = args.length > 5 ? args[5] : "connected";
        if ("full".equals(mode)) {
            runFull(bridgeUrl, code, pin, clientId);
        } else if ("deadcheck".equals(mode)) {
            runDeadCheck(bridgeUrl, code, pin, clientId);
        } else {
            runStatus(bridgeUrl, code, pin, clientId, waitState);
        }
    }

    private static Map<String, String> tokenHeaders(String token) {
        Map<String, String> h = new LinkedHashMap<>();
        h.put("X-PS-Proxy-Token", token);
        return h;
    }

    private static Map<String, String> withHeaders(Map<String, String> base,
                                                   String... keyValues) {
        Map<String, String> h = new LinkedHashMap<>(base);
        for (int i = 0; i + 1 < keyValues.length; i += 2) {
            h.put(keyValues[i], keyValues[i + 1]);
        }
        return h;
    }

    private static void runDeadCheck(String bridgeUrl, String code, String pin, String clientId)
            throws Exception {
        NativeUdpTunnel tunnel = new NativeUdpTunnel(new String[0]);
        tunnel.setConnectTimeoutMs(12000);
        tunnel.setKeepaliveIntervalMs(1000);
        Map<String, Object> out = new LinkedHashMap<>();
        try {
            boolean started = tunnel.connectAsync(bridgeUrl, code, pin, clientId);
            out.put("started", started);
            Map<String, Object> st = waitTerminal(tunnel, 16000);
            out.put("initial", st);
            if (!"connected".equals(MiniJson.str(st, "state", ""))) {
                out.put("transitioned", false);
                out.put("final", st);
                System.out.println("RESULT " + MiniJson.stringify(out));
                System.out.flush();
                return;
            }
            System.out.println("CONNECTED " + MiniJson.str(st, "state", "connected"));
            System.out.flush();
            long t0 = System.currentTimeMillis();
            Map<String, Object> finalSt = st;
            boolean transitioned = false;
            while (System.currentTimeMillis() - t0 < 15000) {
                finalSt = MiniJson.parseObject(tunnel.statusJson());
                String state = MiniJson.str(finalSt, "state", "");
                boolean conn = Boolean.TRUE.equals(finalSt.get("connected"));
                if (("failed".equals(state) || "closed".equals(state)) && !conn) {
                    transitioned = true;
                    break;
                }
                Thread.sleep(100);
            }
            out.put("transitioned", transitioned);
            out.put("final", finalSt);
            out.put("delayMs", System.currentTimeMillis() - t0);
        } finally {
            try {
                tunnel.close();
            } catch (Exception ignored) {
            }
        }
        System.out.println("RESULT " + MiniJson.stringify(out));
    }

    private static Map<String, Object> rawOriginControl(int port) {
        Map<String, Object> out = new LinkedHashMap<>();
        try {
            Socket sock = new Socket();
            sock.connect(new InetSocketAddress("127.0.0.1", port), 3000);
            sock.setSoTimeout(5000);
            OutputStream os = sock.getOutputStream();
            String request = "GET /api/state HTTP/1.1\r\nHost: 127.0.0.1:" + port
                    + "\r\nOrigin: https://evil\u0001.example\r\nConnection: close\r\n\r\n";
            os.write(request.getBytes(StandardCharsets.ISO_8859_1));
            os.flush();
            InputStream is = sock.getInputStream();
            ByteArrayOutputStream buf = new ByteArrayOutputStream();
            byte[] tmp = new byte[2048];
            int n;
            while ((n = is.read(tmp)) > 0) {
                buf.write(tmp, 0, n);
                if (buf.size() > 16384) break;
            }
            sock.close();
            String resp = new String(buf.toByteArray(), StandardCharsets.ISO_8859_1);
            int lineEnd = resp.indexOf("\r\n");
            String statusLine = lineEnd > 0 ? resp.substring(0, lineEnd) : resp;
            boolean hasControl = false;
            for (int i = 0; i < resp.length(); i += 1) {
                char c = resp.charAt(i);
                if (c < 0x20 && c != '\r' && c != '\n' && c != '\t') hasControl = true;
            }
            out.put("statusLine", statusLine);
            out.put("status403", statusLine.contains("403"));
            out.put("hasControl", hasControl);
            out.put("snippet", resp.length() > 1200 ? resp.substring(0, 1200) : resp);
        } catch (Exception e) {
            out.put("error", e.getClass().getSimpleName() + ": " + e.getMessage());
        }
        return out;
    }

    private static void runStatus(String bridgeUrl, String code, String pin, String clientId,
                                  String waitState) throws Exception {
        NativeUdpTunnel tunnel = new NativeUdpTunnel(new String[0]);
        tunnel.setConnectTimeoutMs(12000);
        LocalTunnelProxy proxy = new LocalTunnelProxy(tunnel);
        int port = proxy.start();
        Map<String, Object> out = new LinkedHashMap<>();
        try {
            boolean started = tunnel.connectAsync(bridgeUrl, code, pin, clientId);
            out.put("started", started);
            Map<String, Object> st = waitTerminal(tunnel, 16000);
            out.put("status", st);
            out.put("proxyPort", port);
        } finally {
            try {
                tunnel.close();
            } catch (Exception ignored) {
            }
            try {
                proxy.close();
            } catch (Exception ignored) {
            }
        }
        System.out.println("RESULT " + MiniJson.stringify(out));
    }

    private static Map<String, Object> waitTerminal(NativeUdpTunnel tunnel, long timeoutMs)
            throws Exception {
        long end = System.currentTimeMillis() + timeoutMs;
        Map<String, Object> st = null;
        while (System.currentTimeMillis() < end) {
            st = MiniJson.parseObject(tunnel.statusJson());
            String state = MiniJson.str(st, "state", "");
            if ("connected".equals(state) || "failed".equals(state)
                    || "auth_failed".equals(state) || "closed".equals(state)) {
                return st;
            }
            Thread.sleep(40);
        }
        return st == null ? MiniJson.parseObject(tunnel.statusJson()) : st;
    }

    private static void runFull(String bridgeUrl, String code, String pin, String clientId)
            throws Exception {
        NativeUdpTunnel tunnel = new NativeUdpTunnel(new String[0]);
        tunnel.setConnectTimeoutMs(12000);
        LocalTunnelProxy proxy = new LocalTunnelProxy(tunnel);
        int port = proxy.start();
        Map<String, Object> out = new LinkedHashMap<>();
        try {
            boolean started = tunnel.connectAsync(bridgeUrl, code, pin, clientId);
            out.put("started", started);
            out.put("proxyPort", port);
            Map<String, Object> st = waitTerminal(tunnel, 16000);
            out.put("status", st);
            String state = MiniJson.str(st, "state", "");
            if (!"connected".equals(state)) {
                System.out.println("RESULT " + MiniJson.stringify(out));
                return;
            }
            String base = "http://127.0.0.1:" + port;
            String token = proxy.getProxyToken();
            Map<String, String> h = tokenHeaders(token);
            out.put("tokenLength", token.length());
            out.put("state", request("GET", base + "/api/state", null, h));
            Map<String, String> origin = new LinkedHashMap<>();
            origin.put("Origin", "https://appassets.androidplatform.net");
            out.put("state_cors", request("GET", base + "/api/state", null,
                    withHeaders(origin, "X-PS-Proxy-Token", token)));
            out.put("state_origin_only", request("GET", base + "/api/state", null, origin));
            out.put("no_auth", request("GET", base + "/api/state", null, null));
            out.put("token_only", request("GET", base + "/api/state", null, h));
            out.put("thumbs", request("GET", base + "/api/thumbs?w=256&ids=a,b,c", null, h));
            out.put("thumb", request("GET", base + "/api/thumb?id=x&w=256", null, h));
            out.put("file_range", request("GET", base + "/api/file?id=big", null,
                    withHeaders(h, "Range", "bytes=100-1123")));
            out.put("file_full", request("GET", base + "/api/file?id=big", null, h));
            out.put("head", request("HEAD", base + "/api/state", null, h));
            Map<String, String> post = withHeaders(h, "Content-Type", "application/json");
            out.put("trash", request("POST", base + "/api/trash", "{\"ids\":[\"a\"]}", post));
            out.put("readonly_denied", request("POST", base + "/api/category/add",
                    "{\"name\":\"x\"}", post));
            Map<String, String> pre = new LinkedHashMap<>();
            pre.put("Origin", "https://appassets.androidplatform.net");
            pre.put("Access-Control-Request-Method", "GET");
            pre.put("Access-Control-Request-Headers", "range, x-ps-proxy-token");
            pre.put("Access-Control-Request-Private-Network", "true");
            out.put("preflight", request("OPTIONS", base + "/api/file?id=big", null, pre));
            Map<String, String> badOrigin = new LinkedHashMap<>();
            badOrigin.put("Origin", "https://evil.example");
            out.put("bad_origin", request("GET", base + "/api/state", null, badOrigin));
            out.put("origin_control", rawOriginControl(port));
            out.put("file_range2", request("GET", base + "/api/file?id=big", null,
                    withHeaders(h, "Range", "bytes=200000-204095")));
        } finally {
            try {
                tunnel.close();
            } catch (Exception ignored) {
            }
            try {
                proxy.close();
            } catch (Exception ignored) {
            }
        }
        System.out.println("RESULT " + MiniJson.stringify(out));
    }

    private static Map<String, Object> request(String method, String url, String body,
                                               Map<String, String> headers) {
        Map<String, Object> out = new LinkedHashMap<>();
        HttpURLConnection conn = null;
        try {
            conn = (HttpURLConnection) new URL(url).openConnection(Proxy.NO_PROXY);
            conn.setConnectTimeout(10000);
            conn.setReadTimeout(30000);
            conn.setUseCaches(false);
            conn.setInstanceFollowRedirects(false);
            conn.setRequestMethod(method);
            if (headers != null) {
                for (Map.Entry<String, String> e : headers.entrySet()) {
                    conn.setRequestProperty(e.getKey(), e.getValue());
                }
            }
            if (body != null) {
                byte[] raw = body.getBytes(StandardCharsets.UTF_8);
                conn.setDoOutput(true);
                if (headers == null || !headers.containsKey("Content-Type")) {
                    conn.setRequestProperty("Content-Type", "application/json");
                }
                conn.setFixedLengthStreamingMode(raw.length);
                OutputStream os = conn.getOutputStream();
                os.write(raw);
                os.close();
            }
            int status = conn.getResponseCode();
            InputStream is = status >= 400 ? conn.getErrorStream() : conn.getInputStream();
            byte[] data = readAll(is);
            out.put("status", status);
            out.put("len", data.length);
            out.put("sha256", sha256(data));
            if (data.length > 0 && data.length <= 4096) {
                out.put("text", new String(data, StandardCharsets.UTF_8));
            }
            Map<String, Object> hs = new LinkedHashMap<>();
            String[] names = new String[] {"Content-Type", "Content-Length", "Content-Range",
                    "Accept-Ranges", "X-PhotoSorter-Thumb", "Access-Control-Allow-Origin",
                    "Access-Control-Allow-Private-Network", "Access-Control-Allow-Methods",
                    "Access-Control-Allow-Headers"};
            for (String n : names) {
                String v = conn.getHeaderField(n);
                if (v != null) hs.put(n.toLowerCase(), v);
            }
            out.put("headers", hs);
        } catch (Exception e) {
            out.put("error", e.getClass().getSimpleName() + ": " + e.getMessage());
        } finally {
            if (conn != null) conn.disconnect();
        }
        return out;
    }

    private static byte[] readAll(InputStream in) throws Exception {
        if (in == null) return new byte[0];
        ByteArrayOutputStream out = new ByteArrayOutputStream();
        byte[] buf = new byte[8192];
        int n;
        while ((n = in.read(buf)) > 0) out.write(buf, 0, n);
        in.close();
        return out.toByteArray();
    }

    private static String sha256(byte[] data) throws Exception {
        byte[] d = MessageDigest.getInstance("SHA-256").digest(data);
        return TunnelCrypto.hex(d);
    }
}
