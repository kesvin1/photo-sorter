/**
 *
 * 前端资源打入 APK assets/，通过 WebViewAssetLoader 的
 * https://appassets.androidplatform.net/assets/... 加载；运行时只做 P2P 信令、原生加密 UDP 隧道
 * （LocalTunnelProxy 只绑 127.0.0.1:<ephemeral>）与 WebRTC 数据通道，不经过任何中转服务器保存照片/视频。
 */
package com.photosorter.mobile;

import android.Manifest;
import android.annotation.SuppressLint;
import android.app.Activity;
import android.app.AlertDialog;
import android.content.ContentValues;
import android.content.Intent;
import android.content.pm.PackageManager;
import android.graphics.Bitmap;
import android.graphics.BitmapFactory;
import android.graphics.Color;
import android.net.Uri;
import android.os.Build;
import android.os.Bundle;
import android.provider.MediaStore;
import android.view.View;
import android.view.ViewGroup;
import android.view.Window;
import android.webkit.PermissionRequest;
import android.webkit.WebChromeClient;
import android.webkit.WebResourceRequest;
import android.webkit.WebResourceResponse;
import android.webkit.WebSettings;
import android.webkit.WebView;
import android.webkit.WebViewClient;
import android.widget.FrameLayout;

import androidx.webkit.WebViewAssetLoader;

public class MainActivity extends Activity {
    private static final String APP_ORIGIN = "https://appassets.androidplatform.net";
    private static final String ENTRY_URL = APP_ORIGIN + "/assets/entry.html";
    private static final int REQ_STORAGE = 1001;
    private static final int REQ_QR_CAMERA_PERMISSION = 1002;
    private static final int REQ_QR_CAPTURE = 1003;
    private String pendingQrCallback = null;
    private Uri pendingQrUri = null;

    private FrameLayout root;
    private WebView webView;
    private WebViewAssetLoader assetLoader;
    private DownloadBridge downloadBridge;
    private NativeUdpTunnel nativeTunnel;
    private LocalTunnelProxy localTunnelProxy;
    private View customView;
    private WebChromeClient.CustomViewCallback customViewCallback;

    @SuppressLint("SetJavaScriptEnabled")
    @SuppressWarnings("deprecation")
    @Override
    protected void onCreate(Bundle savedInstanceState) {
        super.onCreate(savedInstanceState);
        root = new FrameLayout(this);
        root.setBackgroundColor(Color.parseColor("#EEF3FA"));
        webView = new WebView(this);
        webView.setBackgroundColor(Color.parseColor("#EEF3FA"));
        root.addView(webView, new FrameLayout.LayoutParams(
                ViewGroup.LayoutParams.MATCH_PARENT, ViewGroup.LayoutParams.MATCH_PARENT));
        setContentView(root);
        configureWindow();

        WebSettings settings = webView.getSettings();
        settings.setJavaScriptEnabled(true);
        settings.setDomStorageEnabled(true);
        settings.setDatabaseEnabled(true);
        settings.setMediaPlaybackRequiresUserGesture(false);
        settings.setMixedContentMode(WebSettings.MIXED_CONTENT_ALWAYS_ALLOW);
        settings.setAllowFileAccess(false);
        settings.setAllowContentAccess(true);
        settings.setAllowFileAccessFromFileURLs(false);
        settings.setAllowUniversalAccessFromFileURLs(false);
        settings.setLoadWithOverviewMode(true);
        settings.setUseWideViewPort(true);
        settings.setSupportZoom(false);
        settings.setBuiltInZoomControls(false);
        settings.setDisplayZoomControls(false);
        settings.setJavaScriptCanOpenWindowsAutomatically(false);
        if (Build.VERSION.SDK_INT >= Build.VERSION_CODES.O) {
            settings.setSafeBrowsingEnabled(true);
        }

        assetLoader = new WebViewAssetLoader.Builder()
                .setDomain("appassets.androidplatform.net")
                .addPathHandler("/assets/", new WebViewAssetLoader.AssetsPathHandler(this))
                .build();

        nativeTunnel = new NativeUdpTunnel();
        nativeTunnel.setListener(new NativeUdpTunnel.Listener() {
            @Override
            public void onState(final String state, final String statusJson) {
                if (webView == null) return;
                runOnUiThread(new Runnable() {
                    @Override
                    public void run() {
                        if (webView == null) return;
                        try {
                            webView.evaluateJavascript(
                                    "window.__psNativeTunnelState && window.__psNativeTunnelState("
                                            + statusJson + ");", null);
                        } catch (Exception ignored) {
                        }
                    }
                });
            }
        });
        localTunnelProxy = new LocalTunnelProxy(nativeTunnel);
        try {
            localTunnelProxy.start();
        } catch (Exception e) {
            // 本地回环代理绑定失败：原生 UDP 隧道不可用，前端会自动优雅回落 WebRTC/TURN
            localTunnelProxy = null;
        }
        downloadBridge = new DownloadBridge(this);
        downloadBridge.attachTunnel(nativeTunnel, localTunnelProxy);
        webView.addJavascriptInterface(downloadBridge, "PhotoSorterAndroid");

        webView.setWebViewClient(new WebViewClient() {
            @Override
            public WebResourceResponse shouldInterceptRequest(WebView view, WebResourceRequest request) {
                WebResourceResponse response = assetLoader.shouldInterceptRequest(request.getUrl());
                if (response != null) return response;
                return super.shouldInterceptRequest(view, request);
            }

            @Override
            public boolean shouldOverrideUrlLoading(WebView view, WebResourceRequest request) {
                Uri uri = request.getUrl();
                if (uri == null) return true;
                String scheme = uri.getScheme();
                String host = uri.getHost();
                // 只有本地打包资源源 appassets.androidplatform.net 留在主 WebView（JS Bridge 只对它可见）
                if ("https".equalsIgnoreCase(scheme)
                        && "appassets.androidplatform.net".equalsIgnoreCase(host)) {
                    return false;
                }
                // 允许主 WebView 访问 App 内本地回环代理（原生加密 UDP 隧道，仅 127.0.0.1:<proxyPort>）
                if ("http".equalsIgnoreCase(scheme) && "127.0.0.1".equals(host)
                        && localTunnelProxy != null
                        && uri.getPort() == localTunnelProxy.getPort()) {
                    return false;
                }
                if ("http".equalsIgnoreCase(scheme) || "https".equalsIgnoreCase(scheme)) {
                    // 任意外部链接必须经用户确认后交给系统浏览器打开，绝不在主 WebView 加载
                    new AlertDialog.Builder(MainActivity.this)
                            .setTitle("打开外部链接")
                            .setMessage("即将在系统浏览器中打开：\n" + uri)
                            .setPositiveButton("打开", (dialog, which) -> {
                                try {
                                    startActivity(new Intent(Intent.ACTION_VIEW, uri));
                                } catch (Exception ignored) {}
                            })
                            .setNegativeButton("取消", null)
                            .show();
                    return true;
                }
                return true;
            }
        });

        webView.setWebChromeClient(new WebChromeClient() {
            @Override
            public void onShowCustomView(View view, CustomViewCallback callback) {
                if (customView != null) {
                    callback.onCustomViewHidden();
                    return;
                }
                customView = view;
                customViewCallback = callback;
                root.addView(customView, new FrameLayout.LayoutParams(
                        ViewGroup.LayoutParams.MATCH_PARENT, ViewGroup.LayoutParams.MATCH_PARENT));
                webView.setVisibility(View.GONE);
                setFullscreenUi(true);
            }

            @Override
            public void onHideCustomView() {
                hideCustomView();
            }

            @Override
            public void onPermissionRequest(PermissionRequest request) {
                // 仅使用 RTCDataChannel 传照片/视频，不申请摄像头/麦克风权限
                try { request.deny(); } catch (Exception ignored) {}
            }
        });

        if (Build.VERSION.SDK_INT < Build.VERSION_CODES.Q
                && checkSelfPermission(android.Manifest.permission.WRITE_EXTERNAL_STORAGE)
                != PackageManager.PERMISSION_GRANTED) {
            requestPermissions(new String[]{android.Manifest.permission.WRITE_EXTERNAL_STORAGE}, REQ_STORAGE);
        }

        // 仅调试版（debuggable）打开 WebView 远程调试：adb forward + chrome://inspect 可查 JS 状态/控制台
        if ((getApplicationInfo().flags
                & android.content.pm.ApplicationInfo.FLAG_DEBUGGABLE) != 0) {
            WebView.setWebContentsDebuggingEnabled(true);
        }

        webView.loadUrl(ENTRY_URL);
    }

    @SuppressLint("ObsoleteSdkInt")
    private void configureWindow() {
        Window window = getWindow();
        if (Build.VERSION.SDK_INT >= Build.VERSION_CODES.LOLLIPOP) {
            window.setStatusBarColor(Color.parseColor("#EEF3FA"));
            window.setNavigationBarColor(Color.parseColor("#F4F7FB"));
        }
        View decor = window.getDecorView();
        int flags = View.SYSTEM_UI_FLAG_LIGHT_STATUS_BAR;
        if (Build.VERSION.SDK_INT >= Build.VERSION_CODES.O) {
            flags |= View.SYSTEM_UI_FLAG_LIGHT_NAVIGATION_BAR;
        }
        decor.setSystemUiVisibility(flags);
    }

    private void setFullscreenUi(boolean fullscreen) {
        View decor = getWindow().getDecorView();
        if (fullscreen) {
            decor.setSystemUiVisibility(
                    View.SYSTEM_UI_FLAG_FULLSCREEN
                            | View.SYSTEM_UI_FLAG_HIDE_NAVIGATION
                            | View.SYSTEM_UI_FLAG_IMMERSIVE_STICKY
                            | View.SYSTEM_UI_FLAG_LAYOUT_STABLE
                            | View.SYSTEM_UI_FLAG_LAYOUT_HIDE_NAVIGATION
                            | View.SYSTEM_UI_FLAG_LAYOUT_FULLSCREEN);
        } else {
            configureWindow();
        }
    }

    private void hideCustomView() {
        if (customView == null) return;
        try { root.removeView(customView); } catch (Exception ignored) {}
        customView = null;
        webView.setVisibility(View.VISIBLE);
        setFullscreenUi(false);
        if (customViewCallback != null) {
            try { customViewCallback.onCustomViewHidden(); } catch (Exception ignored) {}
            customViewCallback = null;
        }
    }

    private void finishFromBack() {
        MainActivity.super.onBackPressed();
    }

    @Override
    @SuppressWarnings("deprecation")
    public void onBackPressed() {
        if (customView != null) {
            hideCustomView();
            return;
        }
        if (webView == null) {
            finishFromBack();
            return;
        }
        webView.evaluateJavascript(
                "(function(){try{if(window.__psHandleAndroidBack){return !!window.__psHandleAndroidBack();}return false;}catch(e){return false;}})()",
                value -> {
                    boolean handled = "true".equals(value);
                    if (handled) return;
                    if (webView != null && webView.canGoBack()) {
                        webView.goBack();
                    } else {
                        finishFromBack();
                    }
                });
    }

    @Override
    public void onRequestPermissionsResult(int requestCode, String[] permissions, int[] grantResults) {
        super.onRequestPermissionsResult(requestCode, permissions, grantResults);
        if (requestCode == REQ_QR_CAMERA_PERMISSION) {
            boolean granted = grantResults != null && grantResults.length > 0
                    && grantResults[0] == PackageManager.PERMISSION_GRANTED;
            if (granted) {
                launchQrCamera();
            } else {
                deliverQrResult("", "没有相机权限：请在系统设置里允许相机，或手动输入配对码");
            }
        }
    }

    // ------------------------------------------------------------------ 扫码（系统相机拍照 + ZXing 本地解码）
    public void startQrScan(final String callbackId) {
        runOnUiThread(new Runnable() {
            @Override
            public void run() {
                pendingQrCallback = callbackId == null ? "" : callbackId;
                if (Build.VERSION.SDK_INT >= Build.VERSION_CODES.M
                        && checkSelfPermission(Manifest.permission.CAMERA) != PackageManager.PERMISSION_GRANTED) {
                    requestPermissions(new String[] { Manifest.permission.CAMERA }, REQ_QR_CAMERA_PERMISSION);
                    return;
                }
                launchQrCamera();
            }
        });
    }

    private void launchQrCamera() {
        try {
            ContentValues values = new ContentValues();
            values.put(MediaStore.Images.Media.DISPLAY_NAME, "ps_qr_" + System.currentTimeMillis() + ".jpg");
            values.put(MediaStore.Images.Media.MIME_TYPE, "image/jpeg");
            pendingQrUri = getContentResolver().insert(
                    MediaStore.Images.Media.EXTERNAL_CONTENT_URI, values);
            Intent intent = new Intent(MediaStore.ACTION_IMAGE_CAPTURE);
            if (pendingQrUri != null) {
                intent.putExtra(MediaStore.EXTRA_OUTPUT, pendingQrUri);
                intent.addFlags(Intent.FLAG_GRANT_WRITE_URI_PERMISSION
                        | Intent.FLAG_GRANT_READ_URI_PERMISSION);
            }
            startActivityForResult(intent, REQ_QR_CAPTURE);
        } catch (Exception e) {
            deliverQrResult("", "无法打开相机：" + e.getClass().getSimpleName() + "，请手动输入配对码");
        }
    }

    @Override
    protected void onActivityResult(int requestCode, int resultCode, Intent data) {
        super.onActivityResult(requestCode, resultCode, data);
        if (requestCode != REQ_QR_CAPTURE) return;
        if (resultCode != RESULT_OK) {
            deletePendingQrUri();
            deliverQrResult("", "已取消扫码，可重新扫码或手动输入配对码");
            return;
        }
        Bitmap bitmap = null;
        try {
            if (pendingQrUri != null) {
                bitmap = decodeQrBitmapBounded(pendingQrUri);
            }
            if (bitmap == null && data != null && data.getExtras() != null) {
                Object thumb = data.getExtras().get("data");
                if (thumb instanceof Bitmap) bitmap = (Bitmap) thumb;
            }
            if (bitmap == null) {
                deliverQrResult("", "没有拿到相机照片，请重试或手动输入配对码");
                return;
            }
            String text = decodeQrBitmap(bitmap);
            if (text == null || text.trim().isEmpty()) {
                deliverQrResult("", "未识别到二维码：请对准电脑屏幕上的二维码再拍一次");
            } else {
                deliverQrResult(text.trim(), "");
            }
        } catch (OutOfMemoryError oom) {
            deliverQrResult("", "照片过大导致内存不足：请靠近二维码重拍或手动输入配对码");
        } catch (Throwable t) {
            deliverQrResult("", "扫码解码失败：" + t.getClass().getSimpleName()
                    + "，请重试或手动输入配对码");
        } finally {
            try { if (bitmap != null && !bitmap.isRecycled()) bitmap.recycle(); } catch (Exception ignored) {}
            deletePendingQrUri();
        }
    }

    private void deletePendingQrUri() {
        Uri uri = pendingQrUri;
        pendingQrUri = null;
        if (uri != null) {
            try { getContentResolver().delete(uri, null, null); } catch (Exception ignored) {}
        }
    }

    /** 防大图 OOM：先只读边界计算 inSampleSize（长边 ≤1600px），再用 try-with-resources 二次解码。 */
    private Bitmap decodeQrBitmapBounded(Uri uri) throws java.io.IOException {
        if (uri == null) return null;
        BitmapFactory.Options bounds = new BitmapFactory.Options();
        bounds.inJustDecodeBounds = true;
        try (java.io.InputStream in = getContentResolver().openInputStream(uri)) {
            if (in == null) return null;
            BitmapFactory.decodeStream(in, null, bounds);
        }
        int w = bounds.outWidth;
        int h = bounds.outHeight;
        if (w <= 0 || h <= 0) return null;
        int sample = 1;
        int maxSide = Math.max(w, h);
        while (maxSide / sample > 1600) sample *= 2;
        BitmapFactory.Options opts = new BitmapFactory.Options();
        opts.inSampleSize = sample;
        opts.inPreferredConfig = Bitmap.Config.ARGB_8888;
        try (java.io.InputStream in = getContentResolver().openInputStream(uri)) {
            if (in == null) return null;
            return BitmapFactory.decodeStream(in, null, opts);
        }
    }

    private static String decodeQrBitmap(Bitmap bitmap) {
        try {
            int w = bitmap.getWidth();
            int h = bitmap.getHeight();
            int[] pixels = new int[w * h];
            bitmap.getPixels(pixels, 0, w, 0, 0, w, h);
            com.google.zxing.RGBLuminanceSource source =
                    new com.google.zxing.RGBLuminanceSource(w, h, pixels);
            com.google.zxing.BinaryBitmap binary = new com.google.zxing.BinaryBitmap(
                    new com.google.zxing.common.HybridBinarizer(source));
            java.util.Map<com.google.zxing.DecodeHintType, Object> hints = new java.util.EnumMap<>(com.google.zxing.DecodeHintType.class);
            hints.put(com.google.zxing.DecodeHintType.TRY_HARDER, Boolean.TRUE);
            hints.put(com.google.zxing.DecodeHintType.POSSIBLE_FORMATS,
                    java.util.Collections.singletonList(com.google.zxing.BarcodeFormat.QR_CODE));
            com.google.zxing.MultiFormatReader reader = new com.google.zxing.MultiFormatReader();
            reader.setHints(hints);
            try {
                com.google.zxing.Result result = reader.decode(binary, hints);
                return result == null ? null : result.getText();
            } catch (Exception first) {
                // 再试一次反色（浅色二维码/屏幕反光）
                com.google.zxing.BinaryBitmap inverted = new com.google.zxing.BinaryBitmap(
                        new com.google.zxing.common.HybridBinarizer(source.invert()));
                try {
                    com.google.zxing.Result result = reader.decode(inverted, hints);
                    return result == null ? null : result.getText();
                } catch (Exception ignored) {
                    return null;
                }
            }
        } catch (Throwable t) {
            return null;
        }
    }

    private void deliverQrResult(final String text, final String error) {
        final String callbackId = pendingQrCallback == null ? "" : pendingQrCallback;
        pendingQrCallback = null;
        runOnUiThread(new Runnable() {
            @Override
            public void run() {
                if (webView == null) return;
                try {
                    String js = "(function(){try{if(window.__psQrResult){window.__psQrResult("
                            + org.json.JSONObject.quote(callbackId) + ","
                            + org.json.JSONObject.quote(text == null ? "" : text) + ","
                            + org.json.JSONObject.quote(error == null ? "" : error)
                            + ");}}catch(e){}})()";
                    webView.evaluateJavascript(js, null);
                } catch (Exception ignored) {}
            }
        });
    }

    @Override
    protected void onDestroy() {
        if (customView != null) hideCustomView();
        if (downloadBridge != null) {
            try { downloadBridge.cancelAll(); } catch (Exception ignored) {}
            downloadBridge = null;
        }
        if (localTunnelProxy != null) {
            try { localTunnelProxy.close(); } catch (Exception ignored) {}
            localTunnelProxy = null;
        }
        if (nativeTunnel != null) {
            try { nativeTunnel.close(); } catch (Exception ignored) {}
            nativeTunnel = null;
        }
        if (webView != null) {
            try {
                root.removeView(webView);
                webView.removeJavascriptInterface("PhotoSorterAndroid");
                webView.destroy();
            } catch (Exception ignored) {}
            webView = null;
        }
        super.onDestroy();
    }
}
