/**
 *
 * 由 MainActivity.startQrScan() 拉起；运行时申请 CAMERA 权限；预览帧在后台线程解码，
 * 成功后通过 RESULT_OK + EXTRA_RESULT_TEXT 返回二维码文本（由 MainActivity 回调 JS
 * window.__psQrScanned）；相机不可用/无权限/取消都返回明确错误，不假装成功。
 */
package com.photosorter.mobile;

import android.Manifest;
import android.app.Activity;
import android.content.Intent;
import android.content.pm.PackageManager;
import android.graphics.Color;
import android.hardware.Camera;
import android.os.Build;
import android.os.Bundle;
import android.os.Handler;
import android.os.Looper;
import android.view.Gravity;
import android.view.SurfaceHolder;
import android.view.SurfaceView;
import android.view.View;
import android.view.ViewGroup;
import android.view.Window;
import android.widget.Button;
import android.widget.FrameLayout;
import android.widget.LinearLayout;
import android.widget.TextView;

import java.util.ArrayList;
import java.util.Arrays;
import java.util.List;
import java.util.concurrent.ExecutorService;
import java.util.concurrent.Executors;
import java.util.concurrent.atomic.AtomicBoolean;

public class ScanQrActivity extends Activity implements SurfaceHolder.Callback, Camera.PreviewCallback {
    public static final String EXTRA_RESULT_TEXT = "qr_text";
    public static final String EXTRA_RESULT_ERROR = "qr_error";
    private static final int REQ_CAMERA = 2101;

    private SurfaceView surfaceView;
    private SurfaceHolder holder;
    private Camera camera;
    private int previewWidth = 640;
    private int previewHeight = 480;
    private final AtomicBoolean decoding = new AtomicBoolean(false);
    private final ExecutorService decoder = Executors.newSingleThreadExecutor();
    private final Handler mainHandler = new Handler(Looper.getMainLooper());
    private boolean finished = false;
    private boolean surfaceReady = false;
    private TextView statusText;

    @Override
    protected void onCreate(Bundle savedInstanceState) {
        super.onCreate(savedInstanceState);
        requestWindowFeature(Window.FEATURE_NO_TITLE);
        FrameLayout root = new FrameLayout(this);
        root.setBackgroundColor(Color.BLACK);

        surfaceView = new SurfaceView(this);
        FrameLayout.LayoutParams svLp = new FrameLayout.LayoutParams(
                ViewGroup.LayoutParams.MATCH_PARENT, ViewGroup.LayoutParams.MATCH_PARENT);
        root.addView(surfaceView, svLp);
        holder = surfaceView.getHolder();
        holder.addCallback(this);

        LinearLayout overlay = new LinearLayout(this);
        overlay.setOrientation(LinearLayout.VERTICAL);
        overlay.setGravity(Gravity.CENTER_HORIZONTAL);
        overlay.setPadding(28, 56, 28, 28);

        statusText = new TextView(this);
        statusText.setText("对准电脑端「手机连接」里的二维码\n自动识别配对码 / 信标地址 / 局域网地址");
        statusText.setTextColor(Color.WHITE);
        statusText.setTextSize(16f);
        statusText.setGravity(Gravity.CENTER);
        overlay.addView(statusText, new LinearLayout.LayoutParams(
                ViewGroup.LayoutParams.MATCH_PARENT, ViewGroup.LayoutParams.WRAP_CONTENT));

        Button cancel = new Button(this);
        cancel.setText("取消扫码");
        cancel.setOnClickListener(v -> finishCancelled("已取消扫码"));
        LinearLayout.LayoutParams btnLp = new LinearLayout.LayoutParams(
                ViewGroup.LayoutParams.WRAP_CONTENT, ViewGroup.LayoutParams.WRAP_CONTENT);
        btnLp.topMargin = 24;
        overlay.addView(cancel, btnLp);
        FrameLayout.LayoutParams ovLp = new FrameLayout.LayoutParams(
                ViewGroup.LayoutParams.MATCH_PARENT, ViewGroup.LayoutParams.MATCH_PARENT);
        root.addView(overlay, ovLp);
        setContentView(root);

        if (Build.VERSION.SDK_INT >= Build.VERSION_CODES.M
                && checkSelfPermission(Manifest.permission.CAMERA) != PackageManager.PERMISSION_GRANTED) {
            requestPermissions(new String[]{Manifest.permission.CAMERA}, REQ_CAMERA);
        }
    }

    @Override
    public void onRequestPermissionsResult(int requestCode, String[] permissions, int[] grantResults) {
        super.onRequestPermissionsResult(requestCode, permissions, grantResults);
        if (requestCode != REQ_CAMERA) return;
        boolean granted = grantResults != null && grantResults.length > 0
                && grantResults[0] == PackageManager.PERMISSION_GRANTED;
        if (!granted) {
            finishError("需要相机权限才能扫码（请在系统设置里允许相机权限，或手动输入配对码）");
            return;
        }
        if (surfaceReady) startCamera();
    }

    @Override
    public void surfaceCreated(SurfaceHolder h) {
        surfaceReady = true;
        if (Build.VERSION.SDK_INT < Build.VERSION_CODES.M
                || checkSelfPermission(Manifest.permission.CAMERA) == PackageManager.PERMISSION_GRANTED) {
            startCamera();
        }
    }

    @Override
    public void surfaceChanged(SurfaceHolder h, int format, int width, int height) {
    }

    @Override
    public void surfaceDestroyed(SurfaceHolder h) {
        surfaceReady = false;
        stopCamera();
    }

    @SuppressWarnings("deprecation")
    private void startCamera() {
        if (camera != null || finished) return;
        try {
            camera = Camera.open();
            if (camera == null) {
                finishError("打不开相机（设备无可用后置相机）");
                return;
            }
            Camera.Parameters params = camera.getParameters();
            List<Camera.Size> sizes = params.getSupportedPreviewSizes();
            Camera.Size chosen = null;
            if (sizes != null && !sizes.isEmpty()) {
                // 取 640x480 附近（过大解码慢、过小二维码模块不到 2px）
                long bestScore = Long.MAX_VALUE;
                for (Camera.Size s : sizes) {
                    if (s.width > 1280 || s.height > 960) continue;
                    long score = Math.abs(s.width - 960L) + Math.abs(s.height - 720L) * 2L;
                    if (s.width >= 480 && s.height >= 360 && score < bestScore) {
                        bestScore = score;
                        chosen = s;
                    }
                }
                if (chosen == null) chosen = sizes.get(0);
            }
            if (chosen != null) {
                previewWidth = chosen.width;
                previewHeight = chosen.height;
                params.setPreviewSize(previewWidth, previewHeight);
            }
            params.setPreviewFormat(android.graphics.ImageFormat.NV21);
            try {
                List<String> focusModes = params.getSupportedFocusModes();
                if (focusModes != null && focusModes.contains(Camera.Parameters.FOCUS_MODE_CONTINUOUS_VIDEO)) {
                    params.setFocusMode(Camera.Parameters.FOCUS_MODE_CONTINUOUS_VIDEO);
                }
            } catch (Exception ignored) {
            }
            camera.setParameters(params);
            try {
                camera.setDisplayOrientation(90);
            } catch (Exception ignored) {
            }
            camera.setPreviewDisplay(holder);
            int bufSize = previewWidth * previewHeight * 3 / 2;
            camera.addCallbackBuffer(new byte[bufSize]);
            camera.setPreviewCallbackWithBuffer(this);
            camera.startPreview();
        } catch (Exception e) {
            stopCamera();
            finishError("打开相机失败：" + e.getClass().getSimpleName()
                    + (e.getMessage() == null ? "" : " " + e.getMessage()));
        }
    }

    @SuppressWarnings("deprecation")
    private void stopCamera() {
        Camera cam = camera;
        camera = null;
        if (cam != null) {
            try {
                cam.setPreviewCallbackWithBuffer(null);
            } catch (Exception ignored) {
            }
            try {
                cam.stopPreview();
            } catch (Exception ignored) {
            }
            try {
                cam.release();
            } catch (Exception ignored) {
            }
        }
        decoding.set(false);
    }

    @Override
    public void onPreviewFrame(final byte[] data, Camera cam) {
        if (finished || data == null) return;
        final int w = previewWidth;
        final int h = previewHeight;
        if (data.length < w * h) {
            if (camera != null) camera.addCallbackBuffer(data);
            return;
        }
        if (!decoding.compareAndSet(false, true)) {
            // 上一帧还在解码：丢弃这一帧（缓冲要还回相机）
            if (cam != null) cam.addCallbackBuffer(data);
            return;
        }
        final byte[] yCopy = Arrays.copyOf(data, w * h);
        final byte[] original = data;
        try {
            decoder.execute(new Runnable() {
                @Override
                public void run() {
                    String text = null;
                    try {
                        text = QrDecoder.decodeYPlane(yCopy, w, h);
                    } catch (Exception ignored) {
                    }
                    final String found = text;
                    mainHandler.post(new Runnable() {
                        @Override
                        public void run() {
                            if (finished) return;
                            if (found != null && !found.trim().isEmpty()) {
                                finishWithText(found.trim());
                                return;
                            }
                            decoding.set(false);
                            if (camera != null) {
                                try {
                                    camera.addCallbackBuffer(original);
                                } catch (Exception ignored) {
                                }
                            }
                        }
                    });
                }
            });
        } catch (Exception e) {
            decoding.set(false);
            if (cam != null) cam.addCallbackBuffer(original);
        }
    }

    private void finishWithText(String text) {
        if (finished) return;
        finished = true;
        stopCamera();
        Intent out = new Intent();
        out.putExtra(EXTRA_RESULT_TEXT, text);
        setResult(RESULT_OK, out);
        finish();
    }

    private void finishCancelled(String reason) {
        if (finished) return;
        finished = true;
        stopCamera();
        Intent out = new Intent();
        out.putExtra(EXTRA_RESULT_ERROR, reason);
        setResult(RESULT_CANCELED, out);
        finish();
    }

    private void finishError(String error) {
        if (finished) return;
        finished = true;
        stopCamera();
        Intent out = new Intent();
        out.putExtra(EXTRA_RESULT_ERROR, error);
        setResult(RESULT_CANCELED, out);
        finish();
    }

    @Override
    protected void onPause() {
        stopCamera();
        super.onPause();
    }

    @Override
    protected void onDestroy() {
        stopCamera();
        try {
            decoder.shutdownNow();
        } catch (Exception ignored) {
        }
        super.onDestroy();
    }
}
