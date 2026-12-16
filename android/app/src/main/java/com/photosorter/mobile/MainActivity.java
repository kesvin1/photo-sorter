/**
 *
 * 前端资源打入 APK assets/，通过 WebViewAssetLoader 的
 * https://appassets.androidplatform.net/assets/... 加载；运行时只做 P2P 信令、原生加密 UDP 隧道
 * （LocalTunnelProxy 只绑 127.0.0.1:<ephemeral>）与 WebRTC 数据通道，不经过任何中转服务器保存照片/视频。
 */
package com.photosorter.mobile;

import android.annotation.SuppressLint;
import android.app.Activity;
import android.app.AlertDialog;
import android.app.UiModeManager;
import android.content.Intent;
import android.content.SharedPreferences;
import android.content.pm.PackageManager;
import android.content.res.Configuration;
import android.graphics.Color;
import android.net.Uri;
import android.os.Build;
import android.os.Bundle;
import android.view.View;
import android.view.ViewGroup;
import android.view.Window;
import android.webkit.PermissionRequest;
import android.webkit.ValueCallback;
import android.webkit.WebChromeClient;
import android.webkit.WebResourceRequest;
import android.webkit.WebResourceResponse;
import android.webkit.WebSettings;
import android.webkit.WebView;
import android.webkit.WebViewClient;
import android.widget.FrameLayout;

import androidx.webkit.WebViewAssetLoader;

import java.util.ArrayList;
import java.util.Locale;

public class MainActivity extends Activity {
    private static final String APP_ORIGIN = "https://appassets.androidplatform.net";
    private static final String ENTRY_URL = APP_ORIGIN + "/assets/entry.html";
    private static final String INDEX_ASSET_URL = APP_ORIGIN + "/assets/index.html";
    private static final String PREFS_NAME = "photo_sorter_prefs";
    private static final String PREF_THEME_MODE = "ps_theme_mode";
    private static final String PREF_BRIDGE_URL = "ps_apk_bridge_url";
    private static final String PREF_PAIR_CODE = "ps_apk_code";
    private static final String PREF_PIN_PREFIX = "ps_p2p_pin:";
    private static final String THEME_MODE_AUTO = "auto";
    private static final String THEME_MODE_LIGHT = "light";
    private static final String THEME_MODE_DARK = "dark";
    private static final String COLOR_LIGHT_PAGE = "#F2F3F5";
    private static final String COLOR_DARK_PAGE = "#0A0A0C";
    private static final int REQ_STORAGE = 1001;
    private static final int REQ_MEDIA = 1002;
    private static final int REQ_FILE_CHOOSER = 1004;
    private static final int REQ_SCAN_QR = 1005;

    private FrameLayout root;
    private WebView webView;
    private WebViewAssetLoader assetLoader;
    private DownloadBridge downloadBridge;
    private NativeUdpTunnel nativeTunnel;
    private LocalTunnelProxy localTunnelProxy;
    private View customView;
    private WebChromeClient.CustomViewCallback customViewCallback;
    private ValueCallback<Uri[]> fileChooserCallback;
    private SharedPreferences prefs;
    private String themeMode = THEME_MODE_AUTO;
    private boolean darkTheme = false;

    @SuppressLint("SetJavaScriptEnabled")
    @SuppressWarnings("deprecation")
    @Override
    protected void onCreate(Bundle savedInstanceState) {
        super.onCreate(savedInstanceState);
        // Item 114：建 WebView 前先读原生主题偏好（与 localStorage ps_theme_mode 同步），
        // 避免冷启动先白屏再切深色；API 31+ 同步给系统 UiModeManager，让 prefers-color-scheme 生效。
        prefs = getSharedPreferences(PREFS_NAME, MODE_PRIVATE);
        themeMode = normalizeThemeMode(prefs.getString(PREF_THEME_MODE, THEME_MODE_AUTO));
        darkTheme = resolveDarkTheme(themeMode);
        applySystemNightMode(themeMode);
        final int pageColor = Color.parseColor(darkTheme ? COLOR_DARK_PAGE : COLOR_LIGHT_PAGE);
        root = new FrameLayout(this);
        root.setBackgroundColor(pageColor);
        webView = new WebView(this);
        webView.setBackgroundColor(pageColor);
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
        downloadBridge.setWebView(webView);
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

            @Override
            public boolean onShowFileChooser(WebView view, ValueCallback<Uri[]> callback,
                                             FileChooserParams params) {
                // 让网页 <input type=file> 在 APK 内可用（手动选图上传的 WebView 兜底路径）
                if (fileChooserCallback != null) {
                    try { fileChooserCallback.onReceiveValue(null); } catch (Exception ignored) {}
                }
                fileChooserCallback = callback;
                try {
                    Intent intent = params != null ? params.createIntent()
                            : new Intent(Intent.ACTION_GET_CONTENT);
                    intent.addCategory(Intent.CATEGORY_OPENABLE);
                    if (intent.getType() == null) intent.setType("*/*");
                    intent.putExtra(Intent.EXTRA_ALLOW_MULTIPLE, true);
                    startActivityForResult(Intent.createChooser(intent, "选择要上传的照片或视频"),
                            REQ_FILE_CHOOSER);
                    return true;
                } catch (Exception e) {
                    fileChooserCallback = null;
                    try { callback.onReceiveValue(null); } catch (Exception ignored) {}
                    return false;
                }
            }
        });

        // 启动时按系统版本申请相册读取权限（Android 13+ 细分媒体权限；12 及以下旧存储权限）
        requestStartupPermissions();

        // 仅调试版（debuggable）打开 WebView 远程调试：adb forward + chrome://inspect 可查 JS 状态/控制台
        if ((getApplicationInfo().flags
                & android.content.pm.ApplicationInfo.FLAG_DEBUGGABLE) != 0) {
            WebView.setWebContentsDebuggingEnabled(true);
        }

        // Item 114：已配对（记住 bridge + 配对码 + 6 位 PIN）且非 manual 入口时直接载入 index，
        // 跳过 entry.html 表单闪现；pair_code 失效回跳 entry.html?reason=pair_code 仍由前端处理。
        webView.loadUrl(resolveInitialUrl());
    }

    @SuppressLint("ObsoleteSdkInt")
    private void configureWindow() {
        Window window = getWindow();
        final int pageColor = Color.parseColor(darkTheme ? COLOR_DARK_PAGE : COLOR_LIGHT_PAGE);
        if (Build.VERSION.SDK_INT >= Build.VERSION_CODES.LOLLIPOP) {
            window.setStatusBarColor(pageColor);
            window.setNavigationBarColor(pageColor);
        }
        View decor = window.getDecorView();
        int flags = darkTheme ? 0 : View.SYSTEM_UI_FLAG_LIGHT_STATUS_BAR;
        if (Build.VERSION.SDK_INT >= Build.VERSION_CODES.O && !darkTheme) {
            flags |= View.SYSTEM_UI_FLAG_LIGHT_NAVIGATION_BAR;
        }
        decor.setSystemUiVisibility(flags);
    }

    private static String normalizeThemeMode(String raw) {
        String m = raw == null ? "" : raw.trim().toLowerCase(Locale.ROOT);
        if (THEME_MODE_LIGHT.equals(m) || THEME_MODE_DARK.equals(m)) return m;
        return THEME_MODE_AUTO;
    }

    private boolean resolveDarkTheme(String mode) {
        if (THEME_MODE_DARK.equals(mode)) return true;
        if (THEME_MODE_LIGHT.equals(mode)) return false;
        int uiMode = getResources().getConfiguration().uiMode & Configuration.UI_MODE_NIGHT_MASK;
        return uiMode == Configuration.UI_MODE_NIGHT_YES;
    }

    @SuppressWarnings("deprecation")
    private void applySystemNightMode(String mode) {
        if (Build.VERSION.SDK_INT < Build.VERSION_CODES.S) return;
        try {
            UiModeManager manager = (UiModeManager) getSystemService(UI_MODE_SERVICE);
            if (manager == null) return;
            int nightMode;
            if (THEME_MODE_DARK.equals(mode)) nightMode = UiModeManager.MODE_NIGHT_YES;
            else if (THEME_MODE_LIGHT.equals(mode)) nightMode = UiModeManager.MODE_NIGHT_NO;
            else nightMode = UiModeManager.MODE_NIGHT_AUTO;
            manager.setApplicationNightMode(nightMode);
        } catch (Exception ignored) {
        }
    }

    /** 设置里切主题时由 DownloadBridge.setPref 回调：同步原生背景、状态栏/导航栏与系统 night 模式。 */
    public void applyThemeMode(final String mode) {
        runOnUiThread(new Runnable() {
            @Override
            public void run() {
                themeMode = normalizeThemeMode(mode);
                darkTheme = resolveDarkTheme(themeMode);
                applySystemNightMode(themeMode);
                final int pageColor = Color.parseColor(darkTheme ? COLOR_DARK_PAGE : COLOR_LIGHT_PAGE);
                if (root != null) root.setBackgroundColor(pageColor);
                if (webView != null) webView.setBackgroundColor(pageColor);
                configureWindow();
            }
        });
    }

    @Override
    public void onConfigurationChanged(Configuration newConfig) {
        super.onConfigurationChanged(newConfig);
        if (THEME_MODE_AUTO.equals(themeMode) && newConfig != null) {
            boolean dark = (newConfig.uiMode & Configuration.UI_MODE_NIGHT_MASK)
                    == Configuration.UI_MODE_NIGHT_YES;
            if (dark != darkTheme) {
                darkTheme = dark;
                final int pageColor = Color.parseColor(darkTheme ? COLOR_DARK_PAGE : COLOR_LIGHT_PAGE);
                if (root != null) root.setBackgroundColor(pageColor);
                if (webView != null) webView.setBackgroundColor(pageColor);
                configureWindow();
            }
        }
    }

    private static String normalizeBridge(String raw) {
        String text = raw == null ? "" : raw.trim();
        while (text.endsWith("/")) text = text.substring(0, text.length() - 1);
        if (text.isEmpty()) return "";
        String low = text.toLowerCase(Locale.ROOT);
        if (!low.startsWith("http://") && !low.startsWith("https://")) text = "http://" + text;
        return text;
    }

    private static String normalizePairCode(String raw) {
        if (raw == null) return "";
        String text = raw.trim().toUpperCase(Locale.ROOT);
        StringBuilder sb = new StringBuilder();
        for (int i = 0; i < text.length(); i += 1) {
            char c = text.charAt(i);
            if (Character.isWhitespace(c) || c == '-' || c == '_') continue;
            sb.append(c);
        }
        return sb.toString();
    }

    private String buildIndexUrl(String bridge, String code) {
        return INDEX_ASSET_URL + "?mobile=1&readonly=1&bridge=" + Uri.encode(bridge)
                + "&code=" + Uri.encode(code);
    }

    private boolean isManualEntryIntent() {
        try {
            Intent intent = getIntent();
            if (intent == null) return false;
            if (intent.getBooleanExtra("manual", false)) return true;
            if ("manual".equals(intent.getStringExtra("entry"))) return true;
            Uri data = intent.getData();
            if (data != null && "1".equals(data.getQueryParameter("manual"))) return true;
        } catch (Exception ignored) {
        }
        return false;
    }

    private String resolveInitialUrl() {
        if (isManualEntryIntent()) return ENTRY_URL;
        String bridge = normalizeBridge(prefs.getString(PREF_BRIDGE_URL, ""));
        String code = normalizePairCode(prefs.getString(PREF_PAIR_CODE, ""));
        if (bridge.isEmpty() || code.isEmpty()) return ENTRY_URL;
        String pin = prefs.getString(PREF_PIN_PREFIX + code, "");
        if (pin == null || !pin.trim().matches("\\d{6}")) return ENTRY_URL;
        return buildIndexUrl(bridge, code);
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

    @SuppressWarnings("deprecation")
    private void requestStartupPermissions() {
        if (Build.VERSION.SDK_INT >= 33) {
            ArrayList<String> need = new ArrayList<>();
            if (checkSelfPermission(android.Manifest.permission.READ_MEDIA_IMAGES)
                    != PackageManager.PERMISSION_GRANTED) {
                need.add(android.Manifest.permission.READ_MEDIA_IMAGES);
            }
            if (checkSelfPermission(android.Manifest.permission.READ_MEDIA_VIDEO)
                    != PackageManager.PERMISSION_GRANTED) {
                need.add(android.Manifest.permission.READ_MEDIA_VIDEO);
            }
            if (!need.isEmpty()) {
                requestPermissions(need.toArray(new String[0]), REQ_MEDIA);
            }
        } else if (Build.VERSION.SDK_INT >= Build.VERSION_CODES.M) {
            ArrayList<String> need = new ArrayList<>();
            if (checkSelfPermission(android.Manifest.permission.READ_EXTERNAL_STORAGE)
                    != PackageManager.PERMISSION_GRANTED) {
                need.add(android.Manifest.permission.READ_EXTERNAL_STORAGE);
            }
            if (Build.VERSION.SDK_INT < Build.VERSION_CODES.Q
                    && checkSelfPermission(android.Manifest.permission.WRITE_EXTERNAL_STORAGE)
                    != PackageManager.PERMISSION_GRANTED) {
                need.add(android.Manifest.permission.WRITE_EXTERNAL_STORAGE);
            }
            if (!need.isEmpty()) {
                requestPermissions(need.toArray(new String[0]), REQ_STORAGE);
            }
        }
    }

    /** Item 116：JS 调用 PhotoSorterAndroid.scanQrCode() → 打开原生相机扫码页。 */
    public void startQrScan() {
        runOnUiThread(new Runnable() {
            @Override
            public void run() {
                try {
                    Intent intent = new Intent(MainActivity.this, ScanQrActivity.class);
                    startActivityForResult(intent, REQ_SCAN_QR);
                } catch (Exception e) {
                    deliverQrScanResult(false, "", "打开扫码页失败：" + e.getClass().getSimpleName());
                }
            }
        });
    }

    private void deliverQrScanResult(boolean ok, String text, String error) {
        if (webView == null) return;
        try {
            java.util.Map<String, Object> obj = new java.util.LinkedHashMap<>();
            obj.put("ok", ok);
            if (ok) obj.put("text", text == null ? "" : text);
            else obj.put("error", error == null ? "扫码失败" : error);
            String payload = MiniJson.stringify(obj);
            String js = "(function(){try{if(typeof window.__psQrScanned==='function')"
                    + "return !!window.__psQrScanned(" + MiniJson.quote(payload) + ");"
                    + "return false;}catch(e){return false;}})()";
            webView.evaluateJavascript(js, null);
        } catch (Exception ignored) {
        }
    }

    @Override
    protected void onActivityResult(int requestCode, int resultCode, Intent data) {
        super.onActivityResult(requestCode, resultCode, data);
        if (requestCode == REQ_SCAN_QR) {
            if (resultCode == RESULT_OK && data != null) {
                String text = data.getStringExtra(ScanQrActivity.EXTRA_RESULT_TEXT);
                if (text != null && !text.trim().isEmpty()) {
                    deliverQrScanResult(true, text.trim(), "");
                } else {
                    deliverQrScanResult(false, "", "扫码结果为空");
                }
            } else {
                String err = data == null ? "" : data.getStringExtra(ScanQrActivity.EXTRA_RESULT_ERROR);
                deliverQrScanResult(false, "", err == null || err.isEmpty() ? "已取消扫码" : err);
            }
            return;
        }
        if (requestCode == REQ_FILE_CHOOSER) {
            ValueCallback<Uri[]> callback = fileChooserCallback;
            fileChooserCallback = null;
            if (callback == null) return;
            ArrayList<Uri> uris = new ArrayList<>();
            if (resultCode == RESULT_OK && data != null) {
                try {
                    if (data.getClipData() != null) {
                        for (int i = 0; i < data.getClipData().getItemCount(); i += 1) {
                            Uri uri = data.getClipData().getItemAt(i).getUri();
                            if (uri != null) uris.add(uri);
                        }
                    } else if (data.getData() != null) {
                        uris.add(data.getData());
                    }
                } catch (Exception ignored) {
                }
            }
            try {
                callback.onReceiveValue(uris.isEmpty() ? null : uris.toArray(new Uri[0]));
            } catch (Exception ignored) {
            }
            return;
        }
        if (downloadBridge != null) {
            downloadBridge.onActivityResult(requestCode, resultCode, data);
        }
    }

    @Override
    public void onRequestPermissionsResult(int requestCode, String[] permissions, int[] grantResults) {
        super.onRequestPermissionsResult(requestCode, permissions, grantResults);
        // 权限结果会由下一次下载/相册读取调用重新检查；无需额外 UI
    }

    @Override
    protected void onDestroy() {
        if (customView != null) hideCustomView();
        if (downloadBridge != null) {
            try { downloadBridge.setWebView(null); } catch (Exception ignored) {}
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
