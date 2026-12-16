/**
 *
 * 原生下载保存桥（window.PhotoSorterAndroid）：
 *   beginSave(name, mime) -> appendSaveChunk(token, base64) -> finishSave(token)
 * 流式分片写入 MediaStore/Download/PhotoSorter（Android 10+ 无需存储权限），
 * Android 9 及以下写入公共 Download 目录（WRITE_EXTERNAL_STORAGE maxSdkVersion=28）。
 * 健壮性：最多 8 个并发 session、120s 空闲自动清理、单分片 ≤512KB、累计文件 ≤4GB，
 * 任何异常立即关闭输出流并删除半截文件/清理 IS_PENDING 行，避免残留。
 */
package com.photosorter.mobile;

import android.app.Activity;
import android.app.AlarmManager;
import android.app.PendingIntent;
import android.content.ContentValues;
import android.content.Context;
import android.content.Intent;
import android.content.SharedPreferences;
import android.net.Uri;
import android.os.Build;
import android.os.Environment;
import android.os.Handler;
import android.os.Looper;
import android.provider.MediaStore;
import android.util.Base64;
import android.webkit.JavascriptInterface;
import android.webkit.WebView;
import android.widget.Toast;

import org.json.JSONObject;

import java.io.File;
import java.io.FileOutputStream;
import java.io.OutputStream;
import java.util.ArrayList;
import java.util.Map;
import java.util.UUID;
import java.util.concurrent.ConcurrentHashMap;

public class DownloadBridge {
    private static final int MAX_SESSIONS = 8;
    private static final long IDLE_TIMEOUT_MS = 120_000L;
    private static final long IDLE_SWEEP_INTERVAL_MS = 30_000L;
    private static final int MAX_CHUNK_BYTES = 512 * 1024;
    private static final int MAX_CHUNK_BASE64_CHARS = 700_000;
    private static final long MAX_FILE_BYTES = 4L * 1024 * 1024 * 1024;

    private final Context context;
    private final MainActivity mainActivity;
    private final SharedPreferences prefs;
    private final Handler mainHandler = new Handler(Looper.getMainLooper());
    private final MediaBackupBridge mediaBackupBridge;
    private final Map<String, Session> sessions = new ConcurrentHashMap<>();
    private volatile NativeUdpTunnel nativeTunnel;
    private volatile LocalTunnelProxy tunnelProxy;

    private final Runnable idleSweeper = new Runnable() {
        @Override
        public void run() {
            try {
                cleanupIdleSessions();
            } catch (Exception ignored) {}
            try {
                mainHandler.postDelayed(this, IDLE_SWEEP_INTERVAL_MS);
            } catch (Exception ignored) {}
        }
    };

    private static final class Session {
        final OutputStream out;
        final Uri uri;
        final File file;
        final String name;
        final String mime;
        final boolean pending;
        long lastUsedMs;
        long totalBytes;

        Session(OutputStream out, Uri uri, File file, String name, String mime, boolean pending) {
            this.out = out;
            this.uri = uri;
            this.file = file;
            this.name = name;
            this.mime = mime;
            this.pending = pending;
            this.lastUsedMs = System.currentTimeMillis();
            this.totalBytes = 0L;
        }
    }

    public DownloadBridge(Context context) {
        this.context = context.getApplicationContext();
        this.mainActivity = (context instanceof MainActivity) ? (MainActivity) context : null;
        this.prefs = this.context.getSharedPreferences("photo_sorter_prefs", Context.MODE_PRIVATE);
        this.mediaBackupBridge = new MediaBackupBridge(context);
        mainHandler.postDelayed(idleSweeper, IDLE_SWEEP_INTERVAL_MS);
    }

    /** MainActivity 注入 WebView，供系统多选器回调把结果通知前端 JS。 */
    public void setWebView(WebView webView) {
        mediaBackupBridge.setWebView(webView);
    }

    /** MainActivity.onActivityResult 转发（系统文件/相册多选器）。 */
    public void onActivityResult(int requestCode, int resultCode, Intent data) {
        mediaBackupBridge.onActivityResult(requestCode, resultCode, data);
    }

    /** Item 116：打开原生相机扫码页；结果通过 MainActivity → window.__psQrScanned 异步回调。 */
    @JavascriptInterface
    public String scanQrCode() {
        if (mainActivity == null) {
            return "{\"ok\":false,\"error\":\"当前环境不支持相机扫码\"}";
        }
        try {
            mainActivity.startQrScan();
            return "{\"ok\":true,\"started\":true}";
        } catch (Exception e) {
            return "{\"ok\":false,\"error\":\"打开相机扫码失败："
                    + e.getClass().getSimpleName() + "\"}";
        }
    }

    // ------------------------------------------------------------ 手机相册备份桥（Item 107）
    @JavascriptInterface
    public String listMediaAlbums() {
        return mediaBackupBridge.listMediaAlbums();
    }

    /** Item 116：轻量相册浏览（不预计算 SHA-256，limit<=0 表示全部）。 */
    @JavascriptInterface
    public String listMediaForGallery(String bucketIdsJson, int limit) {
        return mediaBackupBridge.listMediaForGallery(bucketIdsJson, limit);
    }

    /** Item 116：本地相册缩略图（返回 data:image/jpeg;base64,...，失败返回空串）。 */
    @JavascriptInterface
    public String getThumbnailDataUrl(String uriText, int maxPx) {
        return mediaBackupBridge.getThumbnailDataUrl(uriText, maxPx);
    }

    @JavascriptInterface
    public String scanAlbumItems(String bucketIdsJson) {
        return mediaBackupBridge.scanAlbumItems(bucketIdsJson);
    }

    @JavascriptInterface
    public String listAlbumMedia(String album) {
        return mediaBackupBridge.listAlbumMedia(album);
    }

    @JavascriptInterface
    public String pickMediaFiles() {
        return mediaBackupBridge.pickMediaFiles();
    }

    @JavascriptInterface
    public String getPickedMedia() {
        return mediaBackupBridge.getPickedMedia();
    }

    @JavascriptInterface
    public String uploadMediaItem(String uri, String targetUrl, String headersJson) {
        return mediaBackupBridge.uploadMediaItem(uri, targetUrl, headersJson);
    }

    /** MainActivity 创建原生 UDP 隧道与本地回环代理后注入，供 WebView JS 桥调用。 */
    public void attachTunnel(NativeUdpTunnel tunnel, LocalTunnelProxy proxy) {
        this.nativeTunnel = tunnel;
        this.tunnelProxy = proxy;
    }

    @JavascriptInterface
    public boolean nativeTunnelSupported() {
        return nativeTunnel != null;
    }

    @JavascriptInterface
    public String nativeTunnelConnect(String bridgeUrl, String code, String pin, String clientId) {
        NativeUdpTunnel tunnel = this.nativeTunnel;
        if (tunnel == null) return errorJson("原生 UDP 隧道未初始化");
        try {
            boolean started = tunnel.connectAsync(bridgeUrl, code, pin, clientId);
            if (!started) {
                return new JSONObject().put("ok", false)
                        .put("error", tunnel.getLastError()).toString();
            }
            return "{\"ok\":true}";
        } catch (Exception e) {
            return errorJson("启动原生 UDP 隧道失败：" + e.getMessage());
        }
    }

    @JavascriptInterface
    public String nativeTunnelStatus() {
        NativeUdpTunnel tunnel = this.nativeTunnel;
        if (tunnel == null) {
            LocalTunnelProxy proxy = this.tunnelProxy;
            int port = proxy != null ? proxy.getPort() : 0;
            try {
                return new JSONObject().put("ok", true).put("supported", false)
                        .put("state", "idle").put("connected", false).put("authOk", false)
                        .put("proxyPort", port).toString();
            } catch (Exception e) {
                return "{\"ok\":false,\"supported\":false,\"state\":\"idle\","
                        + "\"connected\":false,\"authOk\":false}";
            }
        }
        return tunnel.statusJson();
    }

    @JavascriptInterface
    public void nativeTunnelClose() {
        NativeUdpTunnel tunnel = this.nativeTunnel;
        if (tunnel != null) {
            try {
                tunnel.close();
            } catch (Exception ignored) {
            }
        }
    }

    private static String errorJson(String message) {
        try {
            return new JSONObject().put("ok", false)
                    .put("error", message == null ? "save_failed" : message).toString();
        } catch (Exception e) {
            return "{\"ok\":false,\"error\":\"save_failed\"}";
        }
    }

    private static String sanitizeName(String raw) {
        String name = raw == null ? "" : raw.replace('\\', '/');
        int slash = name.lastIndexOf('/');
        if (slash >= 0) name = name.substring(slash + 1);
        name = name.replaceAll("[<>:\"|?*\\u0000-\\u001F]", "_")
                .replaceAll("^\\.+", "")
                .replaceAll("[. ]+$", "").trim();
        if (name.isEmpty()) name = "photo-sorter-" + System.currentTimeMillis();
        if (name.length() > 120) {
            int dot = name.lastIndexOf('.');
            String base = dot > 0 ? name.substring(0, dot) : name;
            String ext = dot > 0 ? name.substring(dot) : "";
            if (ext.length() > 40) ext = ext.substring(0, 40);
            int keep = Math.max(1, 120 - ext.length());
            name = base.substring(0, Math.min(base.length(), keep)) + ext;
            if (name.length() > 120) name = name.substring(0, 120);
        }
        return name;
    }

    private static String normalizeMime(String mime) {
        if (mime == null || mime.trim().isEmpty()) return "application/octet-stream";
        return mime.trim();
    }

    private static File uniqueFile(File dir, String name) {
        File file = new File(dir, name);
        if (!file.exists()) return file;
        String base = name;
        String ext = "";
        int dot = name.lastIndexOf('.');
        if (dot > 0) {
            base = name.substring(0, dot);
            ext = name.substring(dot);
        }
        for (int i = 2; i < 10000; i++) {
            File candidate = new File(dir, base + " (" + i + ")" + ext);
            if (!candidate.exists()) return candidate;
        }
        return new File(dir, base + "-" + System.currentTimeMillis() + ext);
    }

    private void cleanupIdleSessions() {
        long now = System.currentTimeMillis();
        ArrayList<String> expired = new ArrayList<>();
        for (Map.Entry<String, Session> entry : sessions.entrySet()) {
            Session session = entry.getValue();
            if (session != null && now - session.lastUsedMs > IDLE_TIMEOUT_MS) {
                expired.add(entry.getKey());
            }
        }
        for (String token : expired) abortSession(token);
    }

    /** 立即中止某会话：关闭流、删除半截文件/清理 MediaStore pending 行并移除 token。 */
    private void abortSession(String token) {
        if (token == null) return;
        Session session = sessions.remove(token);
        if (session == null) return;
        try { session.out.close(); } catch (Exception ignored) {}
        if (session.uri != null) {
            try { context.getContentResolver().delete(session.uri, null, null); } catch (Exception ignored) {}
        }
        if (session.file != null) {
            try {
                if (session.file.exists()) {
                    //noinspection ResultOfMethodCallIgnored
                    session.file.delete();
                }
            } catch (Exception ignored) {}
        }
    }

    /** MainActivity.onDestroy 调用：取消全部未完成下载并清理 pending 行/半截文件。 */
    public void cancelAll() {
        try { mainHandler.removeCallbacks(idleSweeper); } catch (Exception ignored) {}
        ArrayList<String> tokens = new ArrayList<>(sessions.keySet());
        for (String token : tokens) abortSession(token);
    }

    @JavascriptInterface
    public String beginSave(String name, String mime) {
        cleanupIdleSessions();
        if (sessions.size() >= MAX_SESSIONS) {
            return errorJson("同时下载任务过多（最多 " + MAX_SESSIONS + " 个），请稍后重试");
        }
        String safeName = sanitizeName(name);
        String safeMime = normalizeMime(mime);
        String token = UUID.randomUUID().toString();
        Uri createdUri = null;
        File createdFile = null;
        OutputStream out = null;
        try {
            if (Build.VERSION.SDK_INT >= Build.VERSION_CODES.Q) {
                ContentValues values = new ContentValues();
                values.put(MediaStore.MediaColumns.DISPLAY_NAME, safeName);
                values.put(MediaStore.MediaColumns.MIME_TYPE, safeMime);
                values.put(MediaStore.MediaColumns.RELATIVE_PATH,
                        Environment.DIRECTORY_DOWNLOADS + "/PhotoSorter");
                values.put(MediaStore.MediaColumns.IS_PENDING, 1);
                createdUri = context.getContentResolver().insert(
                        MediaStore.Downloads.EXTERNAL_CONTENT_URI, values);
                if (createdUri == null) return errorJson("无法在 Download/PhotoSorter 创建文件");
                out = context.getContentResolver().openOutputStream(createdUri);
                if (out == null) {
                    try { context.getContentResolver().delete(createdUri, null, null); } catch (Exception ignored) {}
                    return errorJson("无法打开下载文件输出流");
                }
                synchronized (sessions) {
                    if (sessions.size() >= MAX_SESSIONS) {
                        try { out.close(); } catch (Exception ignored) {}
                        try { context.getContentResolver().delete(createdUri, null, null); } catch (Exception ignored) {}
                        return errorJson("同时下载任务过多（最多 " + MAX_SESSIONS + " 个），请稍后重试");
                    }
                    sessions.put(token, new Session(out, createdUri, null, safeName, safeMime, true));
                }
                return new JSONObject().put("ok", true)
                        .put("token", token).put("name", safeName).toString();
            }
            if (context.checkSelfPermission(android.Manifest.permission.WRITE_EXTERNAL_STORAGE)
                    != android.content.pm.PackageManager.PERMISSION_GRANTED) {
                return errorJson("需要存储权限，请允许后重试");
            }
            File dir = new File(Environment.getExternalStoragePublicDirectory(
                    Environment.DIRECTORY_DOWNLOADS), "PhotoSorter");
            if (!dir.exists() && !dir.mkdirs()) return errorJson("无法创建 Download/PhotoSorter 目录");
            createdFile = uniqueFile(dir, safeName);
            out = new FileOutputStream(createdFile);
            synchronized (sessions) {
                if (sessions.size() >= MAX_SESSIONS) {
                    try { out.close(); } catch (Exception ignored) {}
                    try {
                        if (createdFile.exists()) {
                            //noinspection ResultOfMethodCallIgnored
                            createdFile.delete();
                        }
                    } catch (Exception ignored) {}
                    return errorJson("同时下载任务过多（最多 " + MAX_SESSIONS + " 个），请稍后重试");
                }
                sessions.put(token, new Session(out, null, createdFile, createdFile.getName(),
                        safeMime, false));
            }
            return new JSONObject().put("ok", true)
                    .put("token", token).put("name", createdFile.getName()).toString();
        } catch (Exception e) {
            try { if (out != null) out.close(); } catch (Exception ignored) {}
            if (createdUri != null) {
                try { context.getContentResolver().delete(createdUri, null, null); } catch (Exception ignored) {}
            }
            if (createdFile != null) {
                try {
                    if (createdFile.exists()) {
                        //noinspection ResultOfMethodCallIgnored
                        createdFile.delete();
                    }
                } catch (Exception ignored) {}
            }
            return errorJson("创建下载失败：" + e.getMessage());
        }
    }

    @JavascriptInterface
    public String appendSaveChunk(String token, String base64Chunk) {
        cleanupIdleSessions();
        if (token == null || base64Chunk == null) return errorJson("缺少下载分片参数");
        if (base64Chunk.length() > MAX_CHUNK_BASE64_CHARS) {
            abortSession(token);
            return errorJson("单个下载分片超过 " + MAX_CHUNK_BYTES + " 字节上限");
        }
        Session session = sessions.get(token);
        if (session == null) return errorJson("下载会话不存在或已结束");
        try {
            byte[] bytes = Base64.decode(base64Chunk, Base64.DEFAULT);
            if (bytes.length > MAX_CHUNK_BYTES) {
                abortSession(token);
                return errorJson("单个下载分片超过 " + MAX_CHUNK_BYTES + " 字节上限");
            }
            synchronized (session) {
                if (session.totalBytes + bytes.length > MAX_FILE_BYTES) {
                    abortSession(token);
                    return errorJson("下载文件超过大小上限");
                }
                session.out.write(bytes);
                session.totalBytes += bytes.length;
                session.lastUsedMs = System.currentTimeMillis();
            }
            return "{\"ok\":true}";
        } catch (Exception e) {
            abortSession(token);
            return errorJson("写入下载分片失败：" + e.getMessage());
        }
    }

    @JavascriptInterface
    public String finishSave(String token) {
        cleanupIdleSessions();
        if (token == null) return errorJson("缺少下载会话 token");
        Session session = sessions.get(token);
        if (session == null) return errorJson("下载会话不存在或已结束");
        synchronized (session) {
            try {
                // 必须先 flush、close 并成功清除 IS_PENDING=0，再移除 session；
                // 任一步抛异常都走 abortSession 删除半截文件/清理 pending 行。
                session.out.flush();
                session.out.close();
                if (Build.VERSION.SDK_INT >= Build.VERSION_CODES.Q && session.uri != null) {
                    ContentValues values = new ContentValues();
                    values.put(MediaStore.MediaColumns.IS_PENDING, 0);
                    int updated = context.getContentResolver().update(session.uri, values, null, null);
                    if (updated <= 0) {
                        abortSession(token);
                        return errorJson("完成下载失败：无法正式发布 MediaStore 文件");
                    }
                }
                sessions.remove(token, session);
                String savedPath = Environment.DIRECTORY_DOWNLOADS + "/PhotoSorter/" + session.name;
                String uriText = session.uri != null ? session.uri.toString() : "";
                return new JSONObject().put("ok", true)
                        .put("path", savedPath)
                        .put("uri", uriText)
                        .put("name", session.name)
                        .put("mime", session.mime)
                        .put("size", session.totalBytes).toString();
            } catch (Exception e) {
                abortSession(token);
                return errorJson("完成下载失败：" + e.getMessage());
            }
        }
    }

    @JavascriptInterface
    public String cancelSave(String token) {
        abortSession(token);
        return "{\"ok\":true}";
    }

    @JavascriptInterface
    public String saveMediaBase64(String name, String mime, String base64Data) {
        String begin = beginSave(name, mime);
        try {
            JSONObject obj = new JSONObject(begin);
            if (!obj.optBoolean("ok", false)) return begin;
            String token = obj.optString("token");
            String appended = appendSaveChunk(token, base64Data == null ? "" : base64Data);
            if (!new JSONObject(appended).optBoolean("ok", false)) {
                cancelSave(token);
                return appended;
            }
            return finishSave(token);
        } catch (Exception e) {
            return errorJson("保存失败：" + e.getMessage());
        }
    }

    /** WebView 网络栈在蜂窝网络切换后偶发挂死（新 fetch 全部挂起，重启进程才恢复）：JS 连续超时后调它重启自身。
     *  用 AlarmManager 预约 ~0.8s 后拉起自己（进程被杀后 Alarm 仍会触发），避免「先 startActivity 再杀自己」把任务一起干掉。 */
    @JavascriptInterface
    public void restartApp() {
        try {
            mainHandler.postDelayed(new Runnable() {
                @Override
                public void run() {
                    try {
                        Intent launch = context.getPackageManager()
                                .getLaunchIntentForPackage(context.getPackageName());
                        if (launch != null) {
                            launch.addFlags(Intent.FLAG_ACTIVITY_NEW_TASK | Intent.FLAG_ACTIVITY_CLEAR_TOP);
                            int flags = PendingIntent.FLAG_ONE_SHOT;
                            if (Build.VERSION.SDK_INT >= 23) flags |= PendingIntent.FLAG_IMMUTABLE;
                            PendingIntent pi = PendingIntent.getActivity(context, 0, launch, flags);
                            AlarmManager am = (AlarmManager) context.getSystemService(Context.ALARM_SERVICE);
                            if (am != null) am.set(AlarmManager.RTC, System.currentTimeMillis() + 800, pi);
                        }
                    } catch (Exception ignored) {}
                    try {
                        if (context instanceof Activity) ((Activity) context).finishAffinity();
                    } catch (Exception ignored) {}
                    mainHandler.postDelayed(new Runnable() {
                        @Override
                        public void run() {
                            try {
                                android.os.Process.killProcess(android.os.Process.myPid());
                            } catch (Exception ignored) {}
                        }
                    }, 200);
                }
            }, 150);
        } catch (Exception ignored) {}
    }

    @JavascriptInterface
    public String getPref(String key) {
        if (key == null) return "";
        try {
            return prefs.getString(key, "");
        } catch (Exception e) {
            return "";
        }
    }

    @JavascriptInterface
    public void setPref(String key, String value) {
        if (key == null) return;
        final String text = value == null ? "" : value;
        try {
            prefs.edit().putString(key, text).apply();
        } catch (Exception ignored) {}
        // Item 114：主题切到浅/深/跟随系统时同步原生背景、状态栏/导航栏与系统 night 模式
        if ("ps_theme_mode".equals(key) && mainActivity != null) {
            try {
                mainActivity.applyThemeMode(text);
            } catch (Exception ignored) {}
        }
    }

    @JavascriptInterface
    public void showToast(String text) {
        final String message = text == null ? "" : text;
        mainHandler.post(new Runnable() {
            @Override
            public void run() {
                try {
                    Toast.makeText(context, message, Toast.LENGTH_LONG).show();
                } catch (Exception ignored) {}
            }
        });
    }
}
