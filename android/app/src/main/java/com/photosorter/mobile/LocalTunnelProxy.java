/**
 *
 * - 只绑定 127.0.0.1:<ephemeral_port>，外部网络不可达；
 * - 支持 GET / HEAD / POST（含 /api/thumbs 批量缩略图、/api/thumb、/api/file 206 Range 视频流、/api/trash）；
 * - CORS 仅放行主 WebView 源 https://appassets.androidplatform.net 与自身回环源，支持 OPTIONS 预检
 *   与 Access-Control-Allow-Private-Network；
 * - 响应头原样透传宿主过滤后的 Content-Type/Content-Length/Content-Range/Accept-Ranges 等，客户端中断即 RST 取消流。
 *
 * 纯 JDK API（ServerSocket + 线程池），既编译进 APK，也能在 PC 上直接做 JVM 回环互通实测。
 */
package com.photosorter.mobile;

import java.io.BufferedInputStream;
import java.io.ByteArrayOutputStream;
import java.io.IOException;
import java.io.InputStream;
import java.io.OutputStream;
import java.net.InetAddress;
import java.net.InetSocketAddress;
import java.net.ServerSocket;
import java.net.Socket;
import java.net.SocketTimeoutException;
import java.nio.charset.StandardCharsets;
import java.util.LinkedHashMap;
import java.util.List;
import java.util.Locale;
import java.util.Map;
import java.util.UUID;
import java.util.concurrent.ExecutorService;
import java.util.concurrent.Executors;
import java.util.concurrent.ThreadFactory;
import java.util.concurrent.TimeUnit;
import java.util.concurrent.atomic.AtomicInteger;

public final class LocalTunnelProxy {
    public static final String APP_ORIGIN = "https://appassets.androidplatform.net";
    private static final int MAX_HEADER_BYTES = 64 * 1024;
    private static final int MAX_REQUEST_BODY = 32 * 1024 * 1024;

    private final NativeUdpTunnel tunnel;
    private volatile ServerSocket serverSocket;
    private volatile Thread acceptThread;
    private volatile ExecutorService pool;
    private volatile boolean closed = false;
    private volatile int port = 0;
    private volatile String proxyToken = "";

    public LocalTunnelProxy(NativeUdpTunnel tunnel) {
        this.tunnel = tunnel;
    }

    /** 绑定 127.0.0.1 的随机空闲端口并开始接收连接，返回端口。 */
    public synchronized int start() throws IOException {
        if (serverSocket != null) return port;
        ServerSocket ss = new ServerSocket();
        ss.setReuseAddress(true);
        ss.bind(new InetSocketAddress(InetAddress.getByName("127.0.0.1"), 0), 64);
        this.serverSocket = ss;
        this.port = ss.getLocalPort();
        this.proxyToken = UUID.randomUUID().toString().replace("-", "");
        this.closed = false;
        final AtomicInteger seq = new AtomicInteger();
        this.pool = Executors.newCachedThreadPool(new ThreadFactory() {
            @Override
            public Thread newThread(Runnable r) {
                Thread t = new Thread(r, "native-proxy-" + seq.incrementAndGet());
                t.setDaemon(true);
                return t;
            }
        });
        Thread t = new Thread(new Runnable() {
            @Override
            public void run() {
                acceptLoop();
            }
        }, "native-proxy-accept");
        t.setDaemon(true);
        this.acceptThread = t;
        t.start();
        if (tunnel != null) {
            tunnel.setProxyPort(port);
            tunnel.setProxyToken(proxyToken);
        }
        return port;
    }

    public int getPort() {
        return port;
    }

    public String getProxyToken() {
        return proxyToken == null ? "" : proxyToken;
    }

    public boolean isRunning() {
        ServerSocket ss = serverSocket;
        return !closed && ss != null && !ss.isClosed();
    }

    public void close() {
        ServerSocket ss;
        synchronized (this) {
            closed = true;
            ss = serverSocket;
            serverSocket = null;
        }
        if (ss != null) {
            try {
                ss.close();
            } catch (Exception ignored) {
            }
        }
        ExecutorService p = pool;
        pool = null;
        if (p != null) {
            try {
                p.shutdownNow();
                p.awaitTermination(500, TimeUnit.MILLISECONDS);
            } catch (Exception ignored) {
            }
        }
        Thread t = acceptThread;
        acceptThread = null;
        if (t != null && t != Thread.currentThread()) {
            try {
                t.join(400);
            } catch (InterruptedException ignored) {
                Thread.currentThread().interrupt();
            }
        }
    }

    private void acceptLoop() {
        while (!closed) {
            ServerSocket ss = serverSocket;
            if (ss == null || ss.isClosed()) break;
            Socket sock;
            try {
                sock = ss.accept();
            } catch (IOException e) {
                if (closed) break;
                continue;
            }
            ExecutorService p = pool;
            if (p == null) {
                try {
                    sock.close();
                } catch (Exception ignored) {
                }
                continue;
            }
            final Socket s = sock;
            try {
                p.execute(new Runnable() {
                    @Override
                    public void run() {
                        handleConnection(s);
                    }
                });
            } catch (Exception e) {
                try {
                    s.close();
                } catch (Exception ignored) {
                }
            }
        }
    }

    private boolean isAllowedOrigin(String origin) {
        if (origin == null) return false;
        String o = origin.trim();
        if (APP_ORIGIN.equals(o)) return true;
        if (o.equals("http://127.0.0.1:" + port) || o.equals("http://localhost:" + port)) return true;
        return false;
    }

    private static String reasonPhrase(int status) {
        switch (status) {
            case 200: return "OK";
            case 201: return "Created";
            case 204: return "No Content";
            case 206: return "Partial Content";
            case 301: return "Moved Permanently";
            case 302: return "Found";
            case 304: return "Not Modified";
            case 400: return "Bad Request";
            case 401: return "Unauthorized";
            case 403: return "Forbidden";
            case 404: return "Not Found";
            case 405: return "Method Not Allowed";
            case 409: return "Conflict";
            case 413: return "Payload Too Large";
            case 416: return "Range Not Satisfiable";
            case 429: return "Too Many Requests";
            case 431: return "Request Header Fields Too Large";
            case 500: return "Internal Server Error";
            case 502: return "Bad Gateway";
            case 503: return "Service Unavailable";
            case 504: return "Gateway Timeout";
            default: return "Status";
        }
    }

    private static String sanitizeHeaderValue(String value) {
        return value.replace("\r", " ").replace("\n", " ").replace("\0", " ");
    }

    /** Origin 回显前严格过滤 CR/LF 与全部控制字符，防响应头注入。 */
    private static String sanitizeOrigin(String origin) {
        if (origin == null) return "";
        StringBuilder sb = new StringBuilder(origin.length());
        for (int i = 0; i < origin.length(); i += 1) {
            char c = origin.charAt(i);
            if (c < 0x20 || c == 0x7F) continue;
            sb.append(c);
        }
        return sb.toString().trim();
    }

    private void appendCors(StringBuilder sb, String origin) {
        String safeOrigin = sanitizeOrigin(origin);
        String allowOrigin = safeOrigin.isEmpty() ? "*" : safeOrigin;
        sb.append("Access-Control-Allow-Origin: ").append(allowOrigin).append("\r\n");
        sb.append("Vary: Origin\r\n");
        sb.append("Access-Control-Expose-Headers: Content-Range, Content-Length, Accept-Ranges, ")
                .append("Content-Type, X-PhotoSorter-Thumb, Content-Disposition\r\n");
    }

    private void writePreflight(OutputStream out, Map<String, String> headers, String origin)
            throws IOException {
        StringBuilder sb = new StringBuilder();
        sb.append("HTTP/1.1 204 No Content\r\n");
        appendCors(sb, origin);
        sb.append("Access-Control-Allow-Methods: GET, HEAD, POST, OPTIONS\r\n");
        sb.append("Access-Control-Allow-Headers: Range, Content-Type, X-PhotoSorter, ")
                .append("Authorization, X-PS-Proxy-Token, X-PS-Sha256, X-PS-Filename, ")
                .append("X-PS-Source, X-PS-Device, X-PS-Mtime\r\n");
        sb.append("Access-Control-Max-Age: 600\r\n");
        String pna = headers.get("access-control-request-private-network");
        if ("true".equalsIgnoreCase(pna)) {
            sb.append("Access-Control-Allow-Private-Network: true\r\n");
        }
        sb.append("Content-Length: 0\r\n");
        sb.append("Connection: close\r\n\r\n");
        out.write(sb.toString().getBytes(StandardCharsets.ISO_8859_1));
        out.flush();
    }

    private void writeError(OutputStream out, int status, String error, String message,
                            String origin) throws IOException {
        Map<String, Object> body = new LinkedHashMap<>();
        body.put("ok", false);
        body.put("error", error == null ? "error" : error);
        if (message != null && !message.isEmpty()) body.put("message", message);
        byte[] payload = MiniJson.stringify(body).getBytes(StandardCharsets.UTF_8);
        StringBuilder sb = new StringBuilder();
        sb.append("HTTP/1.1 ").append(status).append(' ').append(reasonPhrase(status)).append("\r\n");
        sb.append("Content-Type: application/json; charset=utf-8\r\n");
        sb.append("Content-Length: ").append(payload.length).append("\r\n");
        sb.append("Cache-Control: no-store\r\n");
        appendCors(sb, origin);
        sb.append("Connection: close\r\n\r\n");
        out.write(sb.toString().getBytes(StandardCharsets.ISO_8859_1));
        out.write(payload);
        out.flush();
    }

    private static String readLine(InputStream in, int limit) throws IOException {
        ByteArrayOutputStream buf = new ByteArrayOutputStream();
        int count = 0;
        while (true) {
            int b = in.read();
            if (b < 0) {
                if (count == 0) return null;
                break;
            }
            if (b == '\n') break;
            count += 1;
            if (count > limit) throw new IOException("line_too_long");
            buf.write(b);
        }
        byte[] raw = buf.toByteArray();
        int len = raw.length;
        if (len > 0 && raw[len - 1] == '\r') len -= 1;
        return new String(raw, 0, len, StandardCharsets.UTF_8);
    }

    private static boolean containsControl(String text) {
        for (int i = 0; i < text.length(); i += 1) {
            char c = text.charAt(i);
            if (c < 0x20 || c == 0x7F) return true;
        }
        return false;
    }

    private static void putForwardHeader(Map<String, String> headers, Map<String, String> fwd,
                                         String lowerKey, String outKey) {
        String value = headers.get(lowerKey);
        if (value == null || value.isEmpty()) return;
        fwd.put(outKey, value.replace("\r", " ").replace("\n", " ").replace("\0", " "));
    }

    private static byte[] readFully(InputStream in, int len) {
        if (len == 0) return new byte[0];
        byte[] out = new byte[len];
        int pos = 0;
        while (pos < len) {
            int n;
            try {
                n = in.read(out, pos, len - pos);
            } catch (IOException e) {
                return null;
            }
            if (n <= 0) return null;
            pos += n;
        }
        return out;
    }

    private void handleConnection(Socket sock) {
        InputStream in = null;
        OutputStream out = null;
        try {
            sock.setSoTimeout(60000);
            sock.setTcpNoDelay(true);
            in = new BufferedInputStream(sock.getInputStream(), 8192);
            out = sock.getOutputStream();
            String requestLine = readLine(in, 8192);
            if (requestLine == null || requestLine.isEmpty()) return;
            String[] parts = requestLine.split(" ");
            if (parts.length < 3) {
                writeError(out, 400, "bad_request", "请求行非法", null);
                return;
            }
            String method = parts[0].toUpperCase(Locale.ROOT);
            String target = parts[1];
            Map<String, String> headers = new LinkedHashMap<>();
            int headerBytes = requestLine.length() + 2;
            for (;;) {
                String line = readLine(in, MAX_HEADER_BYTES);
                if (line == null) return;
                if (line.isEmpty()) break;
                headerBytes += line.length() + 2;
                if (headerBytes > MAX_HEADER_BYTES) {
                    writeError(out, 431, "headers_too_large", "请求头过大", null);
                    return;
                }
                int colon = line.indexOf(':');
                if (colon <= 0) continue;
                String key = line.substring(0, colon).trim().toLowerCase(Locale.ROOT);
                String value = line.substring(colon + 1).trim();
                String prev = headers.get(key);
                headers.put(key, prev == null ? value : (prev + ", " + value));
            }
            String safeOrigin = sanitizeOrigin(headers.get("origin"));
            boolean originOk = !safeOrigin.isEmpty() && isAllowedOrigin(safeOrigin);
            String tokenHeader = headers.get("x-ps-proxy-token");
            boolean tokenOk = proxyToken != null && !proxyToken.isEmpty()
                    && tokenHeader != null && proxyToken.equals(tokenHeader.trim());
            if ("OPTIONS".equals(method)) {
                if (!originOk) {
                    writeError(out, 403, "forbidden_origin",
                            "缺少合法 Origin（仅允许 appassets 或本机回环源）", safeOrigin);
                    return;
                }
                writePreflight(out, headers, safeOrigin);
                return;
            }
            if (!originOk && !tokenOk) {
                writeError(out, 403, "forbidden_origin",
                        "缺少合法 Origin 或每会话代理令牌 X-PS-Proxy-Token", safeOrigin);
                return;
            }
            String origin = safeOrigin;
            if (!"GET".equals(method) && !"HEAD".equals(method) && !"POST".equals(method)) {
                writeError(out, 405, "method_not_allowed", "只支持 GET/HEAD/POST/OPTIONS", origin);
                return;
            }
            if (!target.startsWith("/") || containsControl(target)) {
                writeError(out, 400, "bad_request", "路径非法", origin);
                return;
            }
            long contentLength = 0L;
            String cl = headers.get("content-length");
            if (cl != null && !cl.isEmpty()) {
                try {
                    contentLength = Long.parseLong(cl.trim());
                } catch (NumberFormatException e) {
                    writeError(out, 400, "bad_request", "Content-Length 非法", origin);
                    return;
                }
                if (contentLength < 0 || contentLength > MAX_REQUEST_BODY) {
                    writeError(out, 413, "too_large", "请求体超过上限", origin);
                    return;
                }
            }
            String transferEnc = headers.get("transfer-encoding");
            if (transferEnc != null && !transferEnc.trim().isEmpty()) {
                writeError(out, 411, "length_required", "需要 Content-Length（不支持分块传输）", origin);
                return;
            }
            if (tunnel == null || !tunnel.isReady()) {
                writeError(out, 503, "native_tunnel_not_connected", "原生加密直连尚未连接", origin);
                return;
            }
            Map<String, String> fwd = new LinkedHashMap<>();
            String range = headers.get("range");
            if (range != null && !range.isEmpty()) fwd.put("Range", range);
            if ("POST".equals(method)) {
                String ct = headers.get("content-type");
                fwd.put("Content-Type", (ct != null && !ct.isEmpty()) ? ct : "application/json");
                String xs = headers.get("x-photosorter");
                if (xs != null && !xs.isEmpty()) fwd.put("X-PhotoSorter", xs);
                putForwardHeader(headers, fwd, "x-ps-sha256", "X-PS-Sha256");
                putForwardHeader(headers, fwd, "x-ps-filename", "X-PS-Filename");
                putForwardHeader(headers, fwd, "x-ps-source", "X-PS-Source");
                putForwardHeader(headers, fwd, "x-ps-device", "X-PS-Device");
                putForwardHeader(headers, fwd, "x-ps-mtime", "X-PS-Mtime");
            }
            NativeUdpTunnel.TunnelStream stream;
            try {
                // 流式转发：直接读 socket 输入流，不把整个请求体读进 byte[]（防 OOM）
                stream = tunnel.openStreamFrom(method, target, fwd, in, contentLength);
            } catch (IOException e) {
                writeError(out, 503, "native_tunnel_not_connected", e.getMessage(), origin);
                return;
            }
            boolean headSent = false;
            long headTimeoutMs = target.startsWith("/api/backup/upload") ? 180000L : 30000L;
            try {
                int status = stream.awaitHead(headTimeoutMs);
                Map<String, String> rh = stream.getResponseHeaders();
                StringBuilder sb = new StringBuilder();
                sb.append("HTTP/1.1 ").append(status).append(' ').append(reasonPhrase(status))
                        .append("\r\n");
                boolean hasContentLength = false;
                if (rh != null) {
                    for (Map.Entry<String, String> e : rh.entrySet()) {
                        String k = e.getKey();
                        String v = e.getValue();
                        if (k == null || v == null) continue;
                        String low = k.toLowerCase(Locale.ROOT);
                        if (low.equals("connection") || low.equals("transfer-encoding")
                                || low.startsWith("access-control-")) {
                            continue;
                        }
                        if (low.equals("content-length")) hasContentLength = true;
                        sb.append(k).append(": ").append(sanitizeHeaderValue(v)).append("\r\n");
                    }
                }
                appendCors(sb, origin);
                sb.append("Cache-Control: no-store\r\n");
                if (!hasContentLength && "HEAD".equals(method)) {
                    sb.append("Content-Length: 0\r\n");
                }
                sb.append("Connection: close\r\n\r\n");
                out.write(sb.toString().getBytes(StandardCharsets.ISO_8859_1));
                out.flush();
                headSent = true;
                byte[] chunk;
                while ((chunk = stream.readChunk(60000)) != null) {
                    if (chunk.length == 0) continue;
                    out.write(chunk);
                    out.flush();
                }
            } catch (SocketTimeoutException te) {
                if (!headSent) {
                    try {
                        stream.cancel();
                    } catch (Exception ignored) {
                    }
                    writeError(out, 504, "tunnel_timeout", "隧道请求超时", origin);
                } else {
                    try {
                        stream.cancel();
                    } catch (Exception ignored) {
                    }
                }
            } catch (Exception e) {
                try {
                    stream.cancel();
                } catch (Exception ignored) {
                }
                if (!headSent) {
                    String msg = e.getMessage();
                    writeError(out, 502, "tunnel_error",
                            msg == null ? "隧道请求失败" : msg, origin);
                }
            }
        } catch (Exception ignored) {
        } finally {
            try {
                if (out != null) out.flush();
            } catch (Exception ignored) {
            }
            try {
                sock.close();
            } catch (Exception ignored) {
            }
        }
    }
}
