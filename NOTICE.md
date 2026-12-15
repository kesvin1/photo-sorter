# NOTICE / 第三方组件说明

PhotoSorter (photo-sorter) itself is Copyright (c) 2026 caixiaokun (https://github.com/kesvin1),
licensed under the PolyForm Noncommercial License 1.0.0 (see [LICENSE](LICENSE)).

本文件列出发布包 `PhotoSorter-win-x64.zip` 中随附的第三方运行组件及其许可证摘要，仅供参考；各组件完整许可文本以其官方发布为准。

| Component | Purpose | License | Project |
| --- | --- | --- | --- |
| Python runtime (3.12) | Application runtime | Python Software Foundation License Version 2 | https://docs.python.org/3/license.html |
| Python bundled libraries (e.g. OpenSSL, zlib, SQLite, Tcl/Tk, bzip2, libffi, xz) | Runtime libraries | Their respective licenses (PSF / BSD-style / OpenSSL / zlib / public domain) | https://docs.python.org/3/license.html |
| Pillow | Image validation, decoding and thumbnails | HPND (Historical Permission Notice and Disclaimer) | https://python-pillow.org/ |
| tkinter / Tcl / Tk | Native folder picker | Tcl/Tk License (BSD-style) | https://www.tcl.tk/software/tcltk/license.html |
| PyInstaller bootloader | Executable bootstrap | GPLv2 with PyInstaller Bootloader Exception | https://pyinstaller.org/en/stable/license.html |
| AndroidX WebKit (`androidx.webkit:webkit:1.11.0`) | WebView asset loading in the Android app (`android/app/build.gradle`) | Apache License 2.0 | https://developer.android.com/jetpack/androidx/releases/webkit |
| qrcode-generator (Kazuhiko Arase) | Local QR code rendering in the desktop web UI (`web/qr.js`) | MIT License | https://github.com/kazuhikoarase/qrcode-generator |
| ZXing ("Zebra Crossing") core 3.5.3 | QR code decoding for Android camera scans (`android/app/libs/core-3.5.3.jar`) | Apache License 2.0 | https://github.com/zxing/zxing |

Notes:

- The frontend (`web/index.html`, `web/app.js`, `web/style.css`, `web/mobile.js`, `web/p2p_client.js`, `web/public_signal.js`) is original code; the only bundled third-party frontend library is the MIT-licensed QR generator above. No CDN calls are made for QR generation or any core feature.
- Public free signaling uses public MQTT brokers (e.g. broker.emqx.io / broker.hivemq.com) as message transport only; every signal payload is end-to-end encrypted (HKDF-SHA256 + AES-256-GCM) with a key derived from the pairing code, so the broker never sees real IP addresses, ports or SDP.
- Microsoft Edge is used only as an optional system browser window at runtime and is not bundled in the release archive.
- The test fixture `tests/fixtures/sample.webm` is a synthetic sample generated with the browser MediaRecorder API and is not included in the release archive.
