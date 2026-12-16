# NOTICE / 第三方组件说明

PhotoSorter / 归图 GuiTu (photo-sorter) itself is Copyright (c) 2026 caixiaokun (https://github.com/kesvin1),
licensed under the PolyForm Noncommercial License 1.0.0 (see [LICENSE](LICENSE)).

本文件列出发行包 `PhotoSorter-win-x64.zip` 中随附的第三方运行组件及其许可证据摘要，仅供参考；各组件完整许可文本以其官方发布为准。

| Component | Purpose | License | Project |
| --- | --- | --- | --- |
| Python runtime (3.12) | Application runtime | Python Software Foundation License Version 2 | https://docs.python.org/3/license.html |
| Python bundled libraries (e.g. OpenSSL, zlib, SQLite, Tcl/Tk, bzip2, libffi, xz) | Runtime libraries | Their respective licenses (PSF / BSD-style / OpenSSL / zlib / public domain) | https://docs.python.org/3/license.html |
| Pillow | Image validation, decoding and thumbnails | HPND (Historical Permission Notice and Disclaimer) | https://python-pillow.org/ |
| tkinter / Tcl / Tk | Native folder picker | Tcl/Tk License (BSD-style) | https://www.tcl.tk/software/tcltk/license.html |
| PyInstaller bootloader | Executable bootstrap | GPLv2 with PyInstaller Bootloader Exception | https://pyinstaller.org/en/stable/license.html |
| AndroidX WebKit (`androidx.webkit:webkit:1.11.0`) | WebView asset loading in the Android app (`android/app/build.gradle`) | Apache License 2.0 | https://developer.android.com/jetpack/androidx/releases/webkit |

Notes:

- The frontend (`web/index.html`, `web/app.js`, `web/style.css`, `web/mobile.js`, `web/p2p_client.js`, `web/webrtc_host.html`, `web/webrtc_host.js`) is original code, including the local QR-code renderer (`PSQr` in `web/app.js`). No third-party frontend library and no CDN calls are used.
- The Android app (`android/`) is original Java code, including the local QR-code decoder (`QrDecoder.java`, `ScanQrActivity.java`) and the native encrypted UDP tunnel. It uses only AndroidX WebKit and the Android platform APIs.
- Public free signaling uses the third-party public `ntfy.sh` service as a message transport only (default `https://ntfy.sh/photosorter-v1`). The topic name is derived from a hash of the pairing code; the beacon exchanges address/signaling envelopes only and never carries photos or videos. You can switch to a self-hosted `bridge_server.py` at any time.
- The Android APK in Releases is a debug build signed with the standard Android debug keystore for open-source distribution/testing. Build and sign your own release key if you need a production-signed APK.
- Microsoft Edge is used only as an optional system browser window at runtime and is not bundled in the release archive.
- The test fixture `tests/fixtures/sample.webm` is a synthetic sample generated with the browser MediaRecorder API and is not included in the release archive.
