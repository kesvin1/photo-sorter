/**
 *
 * 通过 DownloadBridge 暴露到 JS window.PhotoSorterAndroid：
 *   listMediaAlbums() -> {"ok":true,"albums":[{"bucketId","name","count","bucketName","source"}]}
 *   scanAlbumItems(bucketIdsJson) -> {"ok":true,"items":[{"uri","name","size","mtime","source","sha256","mime","album","bucketId"}]}
 *   listAlbumMedia(album) -> 同上（按相册显示名/来源名/bucketId 扫描，兼容前端按名字枚举）
 *   pickMediaFiles() -> {"ok":true,"started":true}；选完后异步回调 window.__psMediaPicked(result) 与
 *                       CustomEvent('ps-media-picked')，也可用 getPickedMedia() 取最近一次结果
 *   uploadMediaItem(uri, targetUrl, headersJson) -> POST /api/backup/upload（raw body + X-PS-* 头），
 *                       流式读取 ContentResolver（不整文件进内存，防 OOM），支持 LAN 直连与本地代理
 *
 * 权限：Android 13+ 读相册用 READ_MEDIA_IMAGES / READ_MEDIA_VIDEO，Android 12 及以下用
 * READ_EXTERNAL_STORAGE（清单 maxSdkVersion=32）；无权限时返回 permission_denied 并触发申请。
 */
package com.photosorter.mobile;

import android.Manifest;
import android.app.Activity;
import android.content.ClipData;
import android.content.ContentResolver;
import android.content.ContentUris;
import android.content.Context;
import android.content.Intent;
import android.content.pm.PackageManager;
import android.database.Cursor;
import android.net.Uri;
import android.os.Build;
import android.os.Handler;
import android.os.Looper;
import android.provider.MediaStore;
import android.provider.OpenableColumns;
import android.webkit.WebView;

import org.json.JSONArray;
import org.json.JSONObject;

import java.io.ByteArrayOutputStream;
import java.io.File;
import java.io.FileInputStream;
import java.io.FileOutputStream;
import java.io.IOException;
import java.io.InputStream;
import java.io.OutputStream;
import java.net.HttpURLConnection;
import java.net.URL;
import java.nio.charset.StandardCharsets;
import java.security.MessageDigest;
import java.util.ArrayList;
import java.util.Collections;
import java.util.Comparator;
import java.util.LinkedHashMap;
import java.util.List;
import java.util.Locale;
import java.util.Map;
import java.util.UUID;
import java.util.concurrent.ExecutorService;
import java.util.concurrent.Executors;

public class MediaBackupBridge {
    public static final int REQUEST_PICK_MEDIA = 2002;
    public static final int REQUEST_MEDIA_PERMISSION = 2003;
    private static final int COPY_BUFFER = 64 * 1024;
    private static final int MAX_RESPONSE_BYTES = 1024 * 1024;
    private static final String APP_ORIGIN = "https://appassets.androidplatform.net";

    private final Context context;
    private final ContentResolver resolver;
    private final Activity activity;
    private final Handler mainHandler = new Handler(Looper.getMainLooper());
    private final ExecutorService executor = Executors.newSingleThreadExecutor();
    private volatile WebView webView;
    private volatile String lastPickedResult = "{\"ok\":true,\"items\":[]}";

    public MediaBackupBridge(Context context) {
        Activity act = context instanceof Activity ? (Activity) context : null;
        this.activity = act;
        this.context = context.getApplicationContext();
        this.resolver = this.context.getContentResolver();
    }

    public void setWebView(WebView view) {
        this.webView = view;
    }

    public static String[] requiredMediaPermissions() {
        if (Build.VERSION.SDK_INT >= 33) {
            return new String[]{
                    Manifest.permission.READ_MEDIA_IMAGES,
                    Manifest.permission.READ_MEDIA_VIDEO,
            };
        }
        if (Build.VERSION.SDK_INT >= 23) {
            return new String[]{Manifest.permission.READ_EXTERNAL_STORAGE};
        }
        return new String[0];
    }

    private boolean granted(String permission) {
        if (Build.VERSION.SDK_INT < 23) return true;
        try {
            return context.checkSelfPermission(permission) == PackageManager.PERMISSION_GRANTED;
        } catch (Exception e) {
            return false;
        }
    }

    private boolean canReadImages() {
        if (Build.VERSION.SDK_INT >= 33) {
            return granted(Manifest.permission.READ_MEDIA_IMAGES);
        }
        return granted(Manifest.permission.READ_EXTERNAL_STORAGE);
    }

    private boolean canReadVideos() {
        if (Build.VERSION.SDK_INT >= 33) {
            return granted(Manifest.permission.READ_MEDIA_VIDEO);
        }
        return granted(Manifest.permission.READ_EXTERNAL_STORAGE);
    }

    private boolean hasAnyMediaPermission() {
        return canReadImages() || canReadVideos();
    }

    private void requestMediaPermissionsAsync() {
        final Activity act = activity;
        if (act == null) return;
        mainHandler.post(new Runnable() {
            @Override
            public void run() {
                try {
                    act.requestPermissions(requiredMediaPermissions(), REQUEST_MEDIA_PERMISSION);
                } catch (Exception ignored) {
                }
            }
        });
    }

    private static String errorJson(String error, String message) {
        try {
            JSONObject obj = new JSONObject();
            obj.put("ok", false);
            obj.put("error", error == null ? "error" : error);
            if (message != null && !message.isEmpty()) obj.put("message", message);
            return obj.toString();
        } catch (Exception e) {
            return "{\"ok\":false,\"error\":\"error\"}";
        }
    }

    private static String permissionDeniedJson() {
        return errorJson("permission_denied", "需要允许读取手机相册（照片和视频）权限后重试");
    }

    private static void closeQuietly(Cursor c) {
        if (c != null) {
            try {
                c.close();
            } catch (Exception ignored) {
            }
        }
    }

    private static String cleanText(String raw) {
        if (raw == null) return "";
        StringBuilder sb = new StringBuilder(raw.length());
        for (int i = 0; i < raw.length(); i += 1) {
            char c = raw.charAt(i);
            if (c >= 0x20 && c != 0x7f) sb.append(c);
            else sb.append(' ');
        }
        return sb.toString().trim();
    }

    /** 相册显示名 → 与后端一致的友好来源标签（相机/微信/截图/QQ…） */
    static String friendlySource(String bucketName) {
        String raw = cleanText(bucketName);
        if (raw.isEmpty()) return "";
        String low = raw.toLowerCase(Locale.ROOT);
        if (low.equals("camera") || low.equals("dcim") || raw.equals("相机")) return "相机";
        if (low.equals("wechat") || low.equals("weixin") || low.equals("micromsg") || raw.equals("微信")) return "微信";
        if (low.equals("screenshots") || low.equals("screenshot") || raw.equals("截屏") || raw.equals("截图")) return "截图";
        if (low.equals("qq") || raw.equals("腾讯qq")) return "QQ";
        if (low.equals("download") || low.equals("downloads") || raw.equals("下载")) return "下载";
        if (low.equals("pictures") || raw.equals("图片")) return "图片";
        return raw;
    }

    private static long normalizeMtime(long value) {
        if (value <= 0) return 0L;
        if (value > 100000000000L) return value / 1000L;   // 毫秒 → 秒
        return value;
    }

    private static String sanitizeName(String raw, String fallback) {
        String name = raw == null ? "" : raw.replace('\\', '/');
        int slash = name.lastIndexOf('/');
        if (slash >= 0) name = name.substring(slash + 1);
        name = name.replaceAll("[<>:\"|?*\\u0000-\\u001F]", "_")
                .replaceAll("^\\.+", "")
                .replaceAll("[. ]+$", "").trim();
        if (name.isEmpty()) name = fallback;
        if (name.length() > 160) {
            String ext = "";
            int dot = name.lastIndexOf('.');
            if (dot > 0) {
                ext = name.substring(dot);
                if (ext.length() > 24) ext = ext.substring(0, 24);
            }
            int keep = Math.max(1, 160 - ext.length());
            String base = dot > 0 ? name.substring(0, dot) : name;
            name = base.substring(0, Math.min(base.length(), keep)) + ext;
        }
        return name;
    }

    private static String safeMime(String mime) {
        String text = cleanText(mime);
        return text.isEmpty() ? "application/octet-stream" : text;
    }

    private static void closeQuietly(InputStream in) {
        if (in != null) {
            try { in.close(); } catch (Exception ignored) {}
        }
    }

    private static void closeQuietly(OutputStream out) {
        if (out != null) {
            try { out.close(); } catch (Exception ignored) {}
        }
    }

    private static String sha256Hex(MessageDigest digest) {
        byte[] bytes = digest.digest();
        char[] chars = new char[bytes.length * 2];
        final char[] hex = "0123456789abcdef".toCharArray();
        for (int i = 0; i < bytes.length; i += 1) {
            int v = bytes[i] & 0xff;
            chars[i * 2] = hex[v >>> 4];
            chars[i * 2 + 1] = hex[v & 0x0f];
        }
        return new String(chars);
    }

    private String sha256OfUri(Uri uri) {
        InputStream in = null;
        try {
            in = resolver.openInputStream(uri);
            if (in == null) return "";
            MessageDigest digest = MessageDigest.getInstance("SHA-256");
            byte[] buf = new byte[COPY_BUFFER];
            int n;
            while ((n = in.read(buf)) > 0) {
                digest.update(buf, 0, n);
            }
            return sha256Hex(digest);
        } catch (Exception e) {
            return "";
        } finally {
            closeQuietly(in);
        }
    }

    private static final class AlbumInfo {
        final String bucketId;
        final String bucketName;
        final String source;
        long count;

        AlbumInfo(String bucketId, String bucketName, String source, long count) {
            this.bucketId = bucketId;
            this.bucketName = bucketName;
            this.source = source;
            this.count = count;
        }
    }

    private static final class MediaInfo {
        String uri = "";
        String name = "";
        long size = -1L;
        long mtime = 0L;
        String mime = "application/octet-stream";
        String bucket = "";
        String source = "";
        String sha256 = "";
        String bucketId = "";
    }

    private static String guessName(Uri uri) {
        try {
            String path = uri.getLastPathSegment();
            if (path != null && !path.trim().isEmpty()) return path.trim();
        } catch (Exception ignored) {
        }
        return "media-" + System.currentTimeMillis();
    }

    private MediaInfo queryUriInfo(Uri uri) {
        MediaInfo info = new MediaInfo();
        try {
            info.mime = safeMime(resolver.getType(uri));
        } catch (Exception ignored) {
        }
        String[] projection = new String[]{
                OpenableColumns.DISPLAY_NAME, OpenableColumns.SIZE,
                "date_modified", "bucket_display_name", "bucket_id",
        };
        Cursor c = null;
        try {
            c = resolver.query(uri, projection, null, null, null);
            if (c != null && c.moveToFirst()) {
                int iName = c.getColumnIndex(OpenableColumns.DISPLAY_NAME);
                int iSize = c.getColumnIndex(OpenableColumns.SIZE);
                int iDate = c.getColumnIndex("date_modified");
                int iBucket = c.getColumnIndex("bucket_display_name");
                int iBucketId = c.getColumnIndex("bucket_id");
                if (iName >= 0 && !c.isNull(iName)) info.name = c.getString(iName);
                if (iSize >= 0 && !c.isNull(iSize)) info.size = c.getLong(iSize);
                if (iDate >= 0 && !c.isNull(iDate)) info.mtime = normalizeMtime(c.getLong(iDate));
                if (iBucket >= 0 && !c.isNull(iBucket)) info.bucket = c.getString(iBucket);
                if (iBucketId >= 0 && !c.isNull(iBucketId)) info.bucketId = c.getString(iBucketId);
            }
        } catch (Exception ignored) {
        } finally {
            closeQuietly(c);
        }
        if (info.name.isEmpty() || info.size < 0) {
            Cursor c2 = null;
            try {
                c2 = resolver.query(uri,
                        new String[]{OpenableColumns.DISPLAY_NAME, OpenableColumns.SIZE},
                        null, null, null);
                if (c2 != null && c2.moveToFirst()) {
                    int iName = c2.getColumnIndex(OpenableColumns.DISPLAY_NAME);
                    int iSize = c2.getColumnIndex(OpenableColumns.SIZE);
                    if (info.name.isEmpty() && iName >= 0 && !c2.isNull(iName)) {
                        info.name = c2.getString(iName);
                    }
                    if (info.size < 0 && iSize >= 0 && !c2.isNull(iSize)) {
                        info.size = c2.getLong(iSize);
                    }
                }
            } catch (Exception ignored) {
            } finally {
                closeQuietly(c2);
            }
        }
        if (info.name.isEmpty()) info.name = guessName(uri);
        info.name = sanitizeName(info.name, guessName(uri));
        info.uri = uri.toString();
        info.source = friendlySource(info.bucket);
        return info;
    }

    private void collectAlbums(Uri collection, Map<String, AlbumInfo> map) {
        Cursor c = null;
        try {
            c = resolver.query(collection,
                    new String[]{"bucket_id", "bucket_display_name"}, null, null, null);
            if (c == null) return;
            int iId = c.getColumnIndex("bucket_id");
            int iName = c.getColumnIndex("bucket_display_name");
            if (iId < 0) return;
            while (c.moveToNext()) {
                if (c.isNull(iId)) continue;
                String bucketId;
                try {
                    bucketId = String.valueOf(c.getLong(iId));
                } catch (Exception e) {
                    bucketId = c.getString(iId);
                }
                if (bucketId == null || bucketId.isEmpty()) continue;
                String bucketName = (iName >= 0 && !c.isNull(iName)) ? cleanText(c.getString(iName)) : "";
                String source = friendlySource(bucketName);
                if (source.isEmpty()) source = "未命名相册";
                AlbumInfo info = map.get(bucketId);
                if (info == null) {
                    map.put(bucketId, new AlbumInfo(bucketId, bucketName, source, 1L));
                } else {
                    info.count += 1L;
                }
            }
        } catch (Exception ignored) {
        } finally {
            closeQuietly(c);
        }
    }

    private List<AlbumInfo> loadAlbums() {
        Map<String, AlbumInfo> map = new LinkedHashMap<>();
        if (canReadImages()) collectAlbums(MediaStore.Images.Media.EXTERNAL_CONTENT_URI, map);
        if (canReadVideos()) collectAlbums(MediaStore.Video.Media.EXTERNAL_CONTENT_URI, map);
        List<AlbumInfo> list = new ArrayList<>(map.values());
        Collections.sort(list, new Comparator<AlbumInfo>() {
            @Override
            public int compare(AlbumInfo a, AlbumInfo b) {
                if (a.count != b.count) return Long.compare(b.count, a.count);
                return a.source.compareTo(b.source);
            }
        });
        return list;
    }

    /** JS: listMediaAlbums() → 相册列表（bucketId / name / count） */
    public String listMediaAlbums() {
        try {
            if (!hasAnyMediaPermission()) {
                requestMediaPermissionsAsync();
                return permissionDeniedJson();
            }
            List<AlbumInfo> albums = loadAlbums();
            JSONArray arr = new JSONArray();
            for (AlbumInfo album : albums) {
                JSONObject obj = new JSONObject();
                obj.put("bucketId", album.bucketId);
                obj.put("name", album.source);
                obj.put("count", album.count);
                obj.put("bucketName", album.bucketName);
                obj.put("source", album.source);
                arr.put(obj);
            }
            JSONObject out = new JSONObject();
            out.put("ok", true);
            out.put("albums", arr);
            return out.toString();
        } catch (Exception e) {
            return errorJson("list_albums_failed", e.getMessage());
        }
    }

    private static List<String> parseBucketIds(String bucketIdsJson) {
        List<String> ids = new ArrayList<>();
        String raw = bucketIdsJson == null ? "" : bucketIdsJson.trim();
        if (raw.isEmpty()) return ids;
        try {
            if (raw.startsWith("[")) {
                JSONArray arr = new JSONArray(raw);
                for (int i = 0; i < arr.length(); i += 1) {
                    String val = arr.optString(i, "").trim();
                    if (!val.isEmpty() && !ids.contains(val)) ids.add(val);
                }
                return ids;
            }
            if (raw.startsWith("{")) {
                JSONObject obj = new JSONObject(raw);
                JSONArray arr = obj.optJSONArray("bucketIds");
                if (arr == null) arr = obj.optJSONArray("bucket_ids");
                if (arr == null) arr = obj.optJSONArray("albums");
                if (arr != null) {
                    for (int i = 0; i < arr.length(); i += 1) {
                        String val = arr.optString(i, "").trim();
                        if (!val.isEmpty() && !ids.contains(val)) ids.add(val);
                    }
                }
                return ids;
            }
            if (!raw.isEmpty()) ids.add(raw);
        } catch (Exception ignored) {
        }
        return ids;
    }

    private void scanCollection(Uri collection, List<String> bucketIds, List<MediaInfo> out) {
        if (bucketIds.isEmpty()) return;
        for (int start = 0; start < bucketIds.size(); start += 200) {
            int end = Math.min(bucketIds.size(), start + 200);
            List<String> chunk = bucketIds.subList(start, end);
            StringBuilder sel = new StringBuilder("bucket_id IN (");
            String[] args = new String[chunk.size()];
            for (int i = 0; i < chunk.size(); i += 1) {
                if (i > 0) sel.append(',');
                sel.append('?');
                args[i] = chunk.get(i);
            }
            sel.append(')');
            Cursor c = null;
            try {
                c = resolver.query(collection, new String[]{
                        "_id", "_display_name", "_size", "date_modified",
                        "bucket_display_name", "mime_type",
                }, sel.toString(), args, "date_modified DESC");
                if (c == null) continue;
                int iId = c.getColumnIndex("_id");
                int iName = c.getColumnIndex("_display_name");
                int iSize = c.getColumnIndex("_size");
                int iDate = c.getColumnIndex("date_modified");
                int iBucket = c.getColumnIndex("bucket_display_name");
                int iMime = c.getColumnIndex("mime_type");
                while (c.moveToNext()) {
                    if (iId < 0 || c.isNull(iId)) continue;
                    long id = c.getLong(iId);
                    Uri uri = ContentUris.withAppendedId(collection, id);
                    MediaInfo info = new MediaInfo();
                    info.uri = uri.toString();
                    String name = (iName >= 0 && !c.isNull(iName)) ? c.getString(iName) : "";
                    info.name = sanitizeName(name, guessName(uri));
                    info.size = (iSize >= 0 && !c.isNull(iSize)) ? c.getLong(iSize) : -1L;
                    info.mtime = (iDate >= 0 && !c.isNull(iDate)) ? normalizeMtime(c.getLong(iDate)) : 0L;
                    String bucketName = (iBucket >= 0 && !c.isNull(iBucket)) ? c.getString(iBucket) : "";
                    info.bucket = cleanText(bucketName);
                    info.source = friendlySource(info.bucket);
                    if (info.source.isEmpty()) info.source = "未知来源";
                    info.mime = safeMime((iMime >= 0 && !c.isNull(iMime)) ? c.getString(iMime) : "");
                    info.sha256 = sha256OfUri(uri);
                    if (info.sha256.isEmpty()) continue;   // 读不到内容的不上报，绝不伪造哈希
                    out.add(info);
                }
            } catch (Exception ignored) {
            } finally {
                closeQuietly(c);
            }
        }
    }

    private List<MediaInfo> scanByBucketIds(List<String> bucketIds) {
        List<MediaInfo> out = new ArrayList<>();
        if (bucketIds == null || bucketIds.isEmpty()) return out;
        if (canReadImages()) scanCollection(MediaStore.Images.Media.EXTERNAL_CONTENT_URI, bucketIds, out);
        if (canReadVideos()) scanCollection(MediaStore.Video.Media.EXTERNAL_CONTENT_URI, bucketIds, out);
        Collections.sort(out, new Comparator<MediaInfo>() {
            @Override
            public int compare(MediaInfo a, MediaInfo b) {
                if (a.mtime != b.mtime) return Long.compare(b.mtime, a.mtime);
                return a.name.compareTo(b.name);
            }
        });
        return out;
    }

    private JSONArray itemsToJson(List<MediaInfo> items) throws Exception {
        JSONArray arr = new JSONArray();
        for (MediaInfo info : items) {
            JSONObject obj = new JSONObject();
            obj.put("uri", info.uri);
            obj.put("name", info.name);
            obj.put("size", Math.max(0L, info.size));
            obj.put("mtime", info.mtime);
            obj.put("source", info.source);
            obj.put("sha256", info.sha256);
            obj.put("mime", info.mime);
            obj.put("album", info.source);
            obj.put("bucketName", info.bucket);
            arr.put(obj);
        }
        return arr;
    }

    private String scanResultJson(List<MediaInfo> items) {
        try {
            JSONObject out = new JSONObject();
            out.put("ok", true);
            out.put("items", itemsToJson(items));
            return out.toString();
        } catch (Exception e) {
            return errorJson("scan_failed", e.getMessage());
        }
    }

    /** JS: scanAlbumItems(bucketIdsJson) → 指定相册媒体（uri/name/size/mtime/source/sha256） */
    public String scanAlbumItems(String bucketIdsJson) {
        try {
            if (!hasAnyMediaPermission()) {
                requestMediaPermissionsAsync();
                return permissionDeniedJson();
            }
            List<String> tokens = parseBucketIds(bucketIdsJson);
            List<String> bucketIds = new ArrayList<>();
            List<AlbumInfo> albums = null;
            for (String token : tokens) {
                if (token.matches("-?\\d+")) {
                    if (!bucketIds.contains(token)) bucketIds.add(token);
                    continue;
                }
                // 兼容直接传相册显示名/来源名
                if (albums == null) albums = loadAlbums();
                for (AlbumInfo info : albums) {
                    if (info.bucketId.equals(token) || info.source.equals(token)
                            || info.bucketName.equalsIgnoreCase(token)) {
                        if (!bucketIds.contains(info.bucketId)) bucketIds.add(info.bucketId);
                    }
                }
            }
            return scanResultJson(scanByBucketIds(bucketIds));
        } catch (Exception e) {
            return errorJson("scan_failed", e.getMessage());
        }
    }

    /** Item 116：本地相册网格浏览（不预计算 SHA-256，limit<=0 不限制）。 */
    public String listMediaForGallery(String bucketIdsJson, int limit) {
        try {
            if (!hasAnyMediaPermission()) {
                requestMediaPermissionsAsync();
                return permissionDeniedJson();
            }
            List<String> tokens = parseBucketIds(bucketIdsJson);
            List<String> bucketIds = new ArrayList<>();
            List<AlbumInfo> albums = null;
            for (String token : tokens) {
                if (token.matches("-?\\d+")) {
                    if (!bucketIds.contains(token)) bucketIds.add(token);
                    continue;
                }
                if (albums == null) albums = loadAlbums();
                for (AlbumInfo info : albums) {
                    if (info.bucketId.equals(token) || info.source.equals(token)
                            || info.bucketName.equalsIgnoreCase(token)) {
                        if (!bucketIds.contains(info.bucketId)) bucketIds.add(info.bucketId);
                    }
                }
            }
            List<MediaInfo> out = new ArrayList<>();
            if (canReadImages()) scanCollectionLight(MediaStore.Images.Media.EXTERNAL_CONTENT_URI, bucketIds, out);
            if (canReadVideos()) scanCollectionLight(MediaStore.Video.Media.EXTERNAL_CONTENT_URI, bucketIds, out);
            Collections.sort(out, new Comparator<MediaInfo>() {
                @Override
                public int compare(MediaInfo a, MediaInfo b) {
                    if (a.mtime != b.mtime) return Long.compare(b.mtime, a.mtime);
                    return a.name.compareTo(b.name);
                }
            });
            if (limit > 0 && out.size() > limit) out = new ArrayList<>(out.subList(0, limit));
            return scanResultJson(out);
        } catch (Exception e) {
            return errorJson("gallery_failed", e.getMessage());
        }
    }

    private void scanCollectionLight(Uri collection, List<String> bucketIds, List<MediaInfo> out) {
        if (bucketIds.isEmpty()) return;
        for (int start = 0; start < bucketIds.size(); start += 200) {
            int end = Math.min(bucketIds.size(), start + 200);
            List<String> chunk = bucketIds.subList(start, end);
            StringBuilder sel = new StringBuilder("bucket_id IN (");
            String[] args = new String[chunk.size()];
            for (int i = 0; i < chunk.size(); i += 1) {
                if (i > 0) sel.append(',');
                sel.append('?');
                args[i] = chunk.get(i);
            }
            sel.append(')');
            Cursor c = null;
            try {
                c = resolver.query(collection, new String[]{
                        "_id", "_display_name", "_size", "date_modified",
                        "bucket_display_name", "mime_type",
                }, sel.toString(), args, "date_modified DESC");
                if (c == null) continue;
                int iId = c.getColumnIndex("_id");
                int iName = c.getColumnIndex("_display_name");
                int iSize = c.getColumnIndex("_size");
                int iDate = c.getColumnIndex("date_modified");
                int iBucket = c.getColumnIndex("bucket_display_name");
                int iMime = c.getColumnIndex("mime_type");
                while (c.moveToNext()) {
                    if (iId < 0 || c.isNull(iId)) continue;
                    long id = c.getLong(iId);
                    Uri uri = ContentUris.withAppendedId(collection, id);
                    MediaInfo info = new MediaInfo();
                    info.uri = uri.toString();
                    String name = (iName >= 0 && !c.isNull(iName)) ? c.getString(iName) : "";
                    info.name = sanitizeName(name, guessName(uri));
                    info.size = (iSize >= 0 && !c.isNull(iSize)) ? c.getLong(iSize) : -1L;
                    info.mtime = (iDate >= 0 && !c.isNull(iDate)) ? normalizeMtime(c.getLong(iDate)) : 0L;
                    String bucketName = (iBucket >= 0 && !c.isNull(iBucket)) ? c.getString(iBucket) : "";
                    info.bucket = cleanText(bucketName);
                    info.source = friendlySource(info.bucket);
                    if (info.source.isEmpty()) info.source = "未知来源";
                    info.mime = safeMime((iMime >= 0 && !c.isNull(iMime)) ? c.getString(iMime) : "");
                    info.sha256 = "";
                    out.add(info);
                }
            } catch (Exception ignored) {
            } finally {
                closeQuietly(c);
            }
        }
    }

    /** Item 116：读取本地媒体缩略图并编码为 data URL（失败返回空串，不抛异常）。 */
    public String getThumbnailDataUrl(String uriText, int maxPx) {
        android.graphics.Bitmap bmp = null;
        try {
            Uri uri = Uri.parse(String.valueOf(uriText == null ? "" : uriText));
            int size = Math.max(64, Math.min(maxPx <= 0 ? 200 : maxPx, 512));
            if (Build.VERSION.SDK_INT >= 29) {
                try {
                    bmp = resolver.loadThumbnail(uri, new android.util.Size(size, size), null);
                } catch (Exception ignored) {
                }
            }
            if (bmp == null) {
                try {
                    android.graphics.BitmapFactory.Options opt = new android.graphics.BitmapFactory.Options();
                    opt.inJustDecodeBounds = true;
                    InputStream in1 = resolver.openInputStream(uri);
                    try {
                        android.graphics.BitmapFactory.decodeStream(in1, null, opt);
                    } finally {
                        if (in1 != null) try { in1.close(); } catch (Exception ignored) {}
                    }
                    int sample = 1;
                    while (opt.outWidth > 0 && opt.outHeight > 0
                            && (opt.outWidth / sample > size * 2 || opt.outHeight / sample > size * 2)) {
                        sample *= 2;
                    }
                    opt.inJustDecodeBounds = false;
                    opt.inSampleSize = sample;
                    InputStream in2 = resolver.openInputStream(uri);
                    try {
                        bmp = android.graphics.BitmapFactory.decodeStream(in2, null, opt);
                    } finally {
                        if (in2 != null) try { in2.close(); } catch (Exception ignored) {}
                    }
                } catch (Exception ignored) {
                }
            }
            if (bmp == null) return "";
            int w = bmp.getWidth();
            int h = bmp.getHeight();
            if (w > size || h > size) {
                float scale = Math.min((float) size / w, (float) size / h);
                android.graphics.Bitmap scaled = android.graphics.Bitmap.createScaledBitmap(
                        bmp, Math.max(1, Math.round(w * scale)), Math.max(1, Math.round(h * scale)), true);
                if (scaled != bmp) bmp = scaled;
            }
            ByteArrayOutputStream bos = new ByteArrayOutputStream();
            bmp.compress(android.graphics.Bitmap.CompressFormat.JPEG, 72, bos);
            try { bmp.recycle(); } catch (Exception ignored) {}
            return "data:image/jpeg;base64,"
                    + android.util.Base64.encodeToString(bos.toByteArray(), android.util.Base64.NO_WRAP);
        } catch (Exception e) {
            return "";
        }
    }

    /** 兼容别名：按相册显示名/来源名/bucketId 扫描（前端按相册名枚举时可直接调用）。 */
    public String listAlbumMedia(String album) {
        try {
            if (!hasAnyMediaPermission()) {
                requestMediaPermissionsAsync();
                return permissionDeniedJson();
            }
            String wanted = album == null ? "" : album.trim();
            if (wanted.isEmpty()) return scanResultJson(new ArrayList<MediaInfo>());
            List<AlbumInfo> albums = loadAlbums();
            List<String> ids = new ArrayList<>();
            for (AlbumInfo info : albums) {
                if (info.bucketId.equals(wanted)
                        || info.source.equals(wanted)
                        || info.bucketName.equalsIgnoreCase(wanted)) {
                    if (!ids.contains(info.bucketId)) ids.add(info.bucketId);
                }
            }
            if (ids.isEmpty() && wanted.matches("\\d+")) ids.add(wanted);
            return scanResultJson(scanByBucketIds(ids));
        } catch (Exception e) {
            return errorJson("scan_failed", e.getMessage());
        }
    }

    /** JS: pickMediaFiles() → 打开系统文件/相册多选器；选完异步回调 window.__psMediaPicked(result) */
    public String pickMediaFiles() {
        try {
            if (activity == null) return errorJson("no_activity", "当前环境无法打开系统选择器");
            Intent intent = new Intent(Intent.ACTION_GET_CONTENT);
            intent.addCategory(Intent.CATEGORY_OPENABLE);
            intent.setType("*/*");
            intent.putExtra(Intent.EXTRA_MIME_TYPES, new String[]{"image/*", "video/*"});
            intent.putExtra(Intent.EXTRA_ALLOW_MULTIPLE, true);
            mainHandler.post(new Runnable() {
                @Override
                public void run() {
                    try {
                        Intent chooser = Intent.createChooser(intent, "选择要上传的照片或视频");
                        activity.startActivityForResult(chooser, REQUEST_PICK_MEDIA);
                    } catch (Exception e) {
                        notifyPicked("{\"ok\":false,\"error\":\"picker_failed\"}");
                    }
                }
            });
            JSONObject out = new JSONObject();
            out.put("ok", true);
            out.put("started", true);
            return out.toString();
        } catch (Exception e) {
            return errorJson("picker_failed", e.getMessage());
        }
    }

    /** 同步取最近一次系统多选器结果（供不处理回调的调用方轮询）。 */
    public String getPickedMedia() {
        return lastPickedResult;
    }

    public void onActivityResult(int requestCode, int resultCode, Intent data) {
        if (requestCode != REQUEST_PICK_MEDIA) return;
        if (resultCode != Activity.RESULT_OK || data == null) {
            notifyPicked("{\"ok\":true,\"items\":[]}");
            return;
        }
        final List<Uri> uris = new ArrayList<>();
        try {
            ClipData clip = data.getClipData();
            if (clip != null) {
                for (int i = 0; i < clip.getItemCount(); i += 1) {
                    Uri uri = clip.getItemAt(i).getUri();
                    if (uri != null) uris.add(uri);
                }
            }
            if (uris.isEmpty() && data.getData() != null) uris.add(data.getData());
        } catch (Exception ignored) {
        }
        if (uris.isEmpty()) {
            notifyPicked("{\"ok\":true,\"items\":[]}");
            return;
        }
        executor.execute(new Runnable() {
            @Override
            public void run() {
                try {
                    JSONArray items = new JSONArray();
                    for (Uri uri : uris) {
                        MediaInfo info = queryUriInfo(uri);
                        info.sha256 = sha256OfUri(uri);
                        String source = friendlySource(info.bucket);
                        info.source = source.isEmpty() ? "手动选择" : source;
                        JSONObject obj = new JSONObject();
                        obj.put("uri", info.uri);
                        obj.put("name", info.name);
                        obj.put("size", Math.max(0L, info.size));
                        obj.put("mtime", info.mtime);
                        obj.put("source", info.source);
                        obj.put("sha256", info.sha256);
                        obj.put("mime", info.mime);
                        obj.put("album", info.source);
                        items.put(obj);
                    }
                    JSONObject out = new JSONObject();
                    out.put("ok", true);
                    out.put("items", items);
                    notifyPicked(out.toString());
                } catch (Exception e) {
                    notifyPicked(errorJson("pick_failed", e.getMessage()));
                }
            }
        });
    }

    private void notifyPicked(final String payload) {
        lastPickedResult = payload == null ? "{\"ok\":true,\"items\":[]}" : payload;
        final WebView view = webView;
        if (view == null) return;
        final String safe = lastPickedResult
                .replace("\u2028", "\\u2028").replace("\u2029", "\\u2029");
        mainHandler.post(new Runnable() {
            @Override
            public void run() {
                try {
                    String js = "(function(){try{var r=" + safe + ";"
                            + "if(typeof window.__psMediaPicked==='function')window.__psMediaPicked(r);"
                            + "if(typeof window.__psOnMediaPicked==='function')window.__psOnMediaPicked(r);"
                            + "if(window.dispatchEvent){try{window.dispatchEvent(new CustomEvent('ps-media-picked',{detail:r}));}catch(_){}}"
                            + "}catch(_){}})();";
                    view.evaluateJavascript(js, null);
                } catch (Exception ignored) {
                }
            }
        });
    }

    private static boolean isHeaderSafe(String text) {
        if (text == null) return false;
        for (int i = 0; i < text.length(); i += 1) {
            char c = text.charAt(i);
            if (c == '\r' || c == '\n' || c == 0) return false;
        }
        return true;
    }

    private static String encodeHeaderValue(String text) {
        String raw = text == null ? "" : text;
        try {
            return Uri.encode(raw, "utf-8");
        } catch (Exception e) {
            return raw;
        }
    }

    private static Map<String, String> parseHeaders(String headersJson) {
        Map<String, String> headers = new LinkedHashMap<>();
        String raw = headersJson == null ? "" : headersJson.trim();
        if (raw.isEmpty()) return headers;
        try {
            JSONObject obj = new JSONObject(raw);
            JSONArray names = obj.names();
            if (names == null) return headers;
            for (int i = 0; i < names.length(); i += 1) {
                String key = names.optString(i, "").trim();
                if (key.isEmpty()) continue;
                if (!key.matches("[A-Za-z0-9!#$%&'*+.^_`|~-]+")) {
                    throw new IllegalArgumentException("请求头名称非法：" + key);
                }
                String low = key.toLowerCase(Locale.ROOT);
                if (low.equals("content-length") || low.equals("host")
                        || low.equals("connection") || low.equals("transfer-encoding")
                        || low.equals("expect") || low.equals("upgrade")) {
                    continue;   // 传输层头由 HttpURLConnection 自己生成，调用方传入一律忽略
                }
                String value = obj.optString(key, "");
                if (!isHeaderSafe(value)) {
                    throw new IllegalArgumentException("请求头值非法：" + key);
                }
                headers.put(key, value);
            }
        } catch (IllegalArgumentException e) {
            throw e;
        } catch (Exception e) {
            throw new IllegalArgumentException("headersJson 不是合法 JSON 对象");
        }
        return headers;
    }

    private static boolean hasHeader(Map<String, String> headers, String name) {
        for (String key : headers.keySet()) {
            if (key.equalsIgnoreCase(name)) return true;
        }
        return false;
    }

    private static String getHeader(Map<String, String> headers, String name) {
        for (Map.Entry<String, String> entry : headers.entrySet()) {
            if (entry.getKey().equalsIgnoreCase(name)) return entry.getValue();
        }
        return null;
    }

    private File spoolUriToCache(Uri uri) throws IOException {
        File tmp = new File(context.getCacheDir(), "ps-upload-" + UUID.randomUUID() + ".tmp");
        InputStream in = null;
        OutputStream out = null;
        try {
            in = resolver.openInputStream(uri);
            if (in == null) throw new IOException("无法打开媒体文件");
            out = new FileOutputStream(tmp);
            byte[] buf = new byte[COPY_BUFFER];
            int n;
            while ((n = in.read(buf)) > 0) out.write(buf, 0, n);
            out.flush();
            return tmp;
        } catch (IOException e) {
            try { if (tmp.exists()) tmp.delete(); } catch (Exception ignored) {}
            throw e;
        } finally {
            closeQuietly(out);
            closeQuietly(in);
        }
    }

    private long resolveContentLength(Uri uri, long queried) {
        if (queried > 0) return queried;
        try {
            android.content.res.AssetFileDescriptor afd = resolver.openAssetFileDescriptor(uri, "r");
            if (afd != null) {
                try {
                    long len = afd.getLength();
                    if (len > 0) return len;
                } finally {
                    try { afd.close(); } catch (Exception ignored) {}
                }
            }
        } catch (Exception ignored) {
        }
        return -1L;
    }

    private static String readResponseText(InputStream in) throws IOException {
        if (in == null) return "";
        ByteArrayOutputStream bos = new ByteArrayOutputStream();
        byte[] buf = new byte[8192];
        int total = 0;
        int n;
        while ((n = in.read(buf)) > 0) {
            if (total + n > MAX_RESPONSE_BYTES) {
                bos.write(buf, 0, Math.max(0, MAX_RESPONSE_BYTES - total));
                break;
            }
            bos.write(buf, 0, n);
            total += n;
        }
        return new String(bos.toByteArray(), StandardCharsets.UTF_8);
    }

    /**
     * JS: uploadMediaItem(uri, targetUrl, headersJson)
     * 流式读取 content URI 并 POST 到 /api/backup/upload；支持 LAN 直连或本地回环代理 URL。
     * 返回服务端 JSON（附加 http_status）；任何异常都返回 {"ok":false,...}。
     */
    public String uploadMediaItem(String uriText, String targetUrl, String headersJson) {
        Uri uri;
        URL url;
        Map<String, String> headers;
        try {
            if (uriText == null || uriText.trim().isEmpty()) return errorJson("bad_uri", "缺少媒体 uri");
            uri = Uri.parse(uriText.trim());
            if (targetUrl == null || targetUrl.trim().isEmpty()) return errorJson("bad_url", "缺少上传地址");
            String target = targetUrl.trim();
            if (!target.startsWith("http://") && !target.startsWith("https://")) {
                return errorJson("bad_url", "上传地址必须以 http:// 或 https:// 开头");
            }
            url = new URL(target);
            headers = parseHeaders(headersJson);
        } catch (IllegalArgumentException e) {
            return errorJson("bad_request", e.getMessage());
        } catch (Exception e) {
            return errorJson("bad_request", e.getMessage());
        }

        MediaInfo info = queryUriInfo(uri);
        try {
            if (!hasHeader(headers, "Origin")) headers.put("Origin", APP_ORIGIN);
            if (!hasHeader(headers, "X-PhotoSorter")) headers.put("X-PhotoSorter", "1");
            if (!hasHeader(headers, "X-PS-Filename")) {
                headers.put("X-PS-Filename", encodeHeaderValue(info.name));
            }
            if (!hasHeader(headers, "X-PS-Source")) {
                String source = friendlySource(info.bucket);
                if (source.isEmpty()) source = "手动选择";
                headers.put("X-PS-Source", encodeHeaderValue(source));
            }
            if (!hasHeader(headers, "X-PS-Device")) {
                String device = cleanText(Build.MANUFACTURER + " " + Build.MODEL);
                if (!device.isEmpty()) headers.put("X-PS-Device", encodeHeaderValue(device));
            }
            if (!hasHeader(headers, "X-PS-Mtime") && info.mtime > 0) {
                headers.put("X-PS-Mtime", String.valueOf(info.mtime));
            }
            if (!hasHeader(headers, "Content-Type")) {
                headers.put("Content-Type", info.mime);
            }
        } catch (Exception ignored) {
        }

        File spooled = null;
        InputStream in = null;
        OutputStream out = null;
        HttpURLConnection conn = null;
        try {
            long length = resolveContentLength(uri, info.size);
            if (length <= 0) {
                // 无法得知长度：落盘到缓存文件获得精确 Content-Length（磁盘缓冲，不进内存，防 OOM）
                spooled = spoolUriToCache(uri);
                length = spooled.length();
                in = new FileInputStream(spooled);
            } else {
                in = resolver.openInputStream(uri);
                if (in == null) {
                    spooled = spoolUriToCache(uri);
                    length = spooled.length();
                    in = new FileInputStream(spooled);
                }
            }
            if (length <= 0) return errorJson("empty_file", "文件为空或读不到内容");

            conn = (HttpURLConnection) url.openConnection();
            conn.setRequestMethod("POST");
            conn.setConnectTimeout(15000);
            conn.setReadTimeout(180000);
            conn.setDoInput(true);
            conn.setDoOutput(true);
            conn.setUseCaches(false);
            conn.setInstanceFollowRedirects(false);
            for (Map.Entry<String, String> entry : headers.entrySet()) {
                conn.setRequestProperty(entry.getKey(), entry.getValue());
            }
            conn.setFixedLengthStreamingMode(length);
            conn.connect();

            MessageDigest digest = MessageDigest.getInstance("SHA-256");
            out = conn.getOutputStream();
            byte[] buf = new byte[COPY_BUFFER];
            long written = 0L;
            int n;
            while ((n = in.read(buf)) > 0) {
                out.write(buf, 0, n);
                digest.update(buf, 0, n);
                written += n;
            }
            out.flush();
            closeQuietly(out);
            out = null;
            if (written != length) {
                return errorJson("upload_interrupted", "读取到的字节数与文件大小不一致");
            }
            String localSha = sha256Hex(digest);
            int status = conn.getResponseCode();
            InputStream respStream;
            try {
                respStream = status >= 400 ? conn.getErrorStream() : conn.getInputStream();
            } catch (Exception e) {
                respStream = conn.getErrorStream();
            }
            String text = "";
            try {
                text = readResponseText(respStream);
            } finally {
                closeQuietly(respStream);
            }
            JSONObject resp = null;
            if (text != null && !text.trim().isEmpty()) {
                try {
                    resp = new JSONObject(text);
                } catch (Exception ignored) {
                    resp = null;
                }
            }
            if (resp == null) {
                resp = new JSONObject();
                resp.put("ok", status >= 200 && status < 300);
                if (status < 200 || status >= 300) resp.put("error", "HTTP " + status);
                if (!text.isEmpty()) resp.put("response", text.length() > 400 ? text.substring(0, 400) : text);
            }
            if (!resp.has("http_status")) resp.put("http_status", status);
            String claimed = getHeader(headers, "X-PS-Sha256");
            if (claimed != null && !claimed.trim().isEmpty()
                    && !claimed.trim().equalsIgnoreCase(localSha)) {
                resp.put("local_sha256", localSha);
            }
            return resp.toString();
        } catch (Exception e) {
            return errorJson("upload_failed", e.getClass().getSimpleName() + ": " + e.getMessage());
        } finally {
            closeQuietly(in);
            closeQuietly(out);
            if (conn != null) {
                try { conn.disconnect(); } catch (Exception ignored) {}
            }
            if (spooled != null) {
                try { if (spooled.exists()) spooled.delete(); } catch (Exception ignored) {}
            }
        }
    }
}
