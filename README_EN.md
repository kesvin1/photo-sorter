# GuiTu / PhotoSorter (photo-sorter)

> **View anywhere, sort anywhere.**

A local-first photo/video organizer with direct device-to-device mobile access. The desktop app browses, classifies, favorites and trashes media; the Android app (or mobile web page) can browse, download originals, move items to the desktop recycle bin, and back up phone albums to the PC. **Photos and videos never pass through any relay server.**

> If you find it useful, feel free to make a video, share or repost it, and give my Douyin a like!

> Note: the desktop executable, release assets and repository keep the `PhotoSorter` / `photo-sorter` names for continuity; the product's Chinese name is **归图（GuiTu）**.

- **Desktop**: portable Windows bundle (`PhotoSorter-win-x64.zip`, extract and double-click `PhotoSorter.exe`; the mobile APK is bundled inside), borderless app window, system-tray background mode, optional auto-start, local HTTP service with local/LAN authentication, categories and nested sub-libraries, virtual libraries (source/camera/place), batch classify, favorites, recycle bin, multi-step undo, WebP thumbnails, video playback, resume classification, drag-and-drop direct import, rename and detailed info.
- **Mobile**: `PhotoSorter-mobile.apk` (Android 7+, debug build with automatic debug signing — no private keys needed) or the `/connect` mobile web flow. Two persistent tabs ("Phone album" / "Cloud album"), native camera QR pairing, incremental deduplicated phone-album backup, touch browsing, large preview, single/batch download, move-to-trash, five quick-classify buttons, create category, single/multi-select classify and undo, rename and detailed info.
- **Direct-first connection**: LAN IPv4 → global IPv6 → **native encrypted UDP tunnel** (AES-256-GCM + ECDH P-256 + HKDF-SHA256, custom reliable multiplexed transport) → **WebRTC P2P** fallback (optional TURN relay).
- **Default public free beacon**: zero-config, no account, no server needed. Uses `https://ntfy.sh/photosorter-v1` to exchange address/signaling envelopes; the topic is derived from a hash of the pairing code, and media always flows directly between devices.
- **Bring your own beacon**: bundled `bridge_server.py` (standard library only, in-memory, signaling-only) can be selected at any time.

## Core pain points and interaction philosophy

> **Files live on your computer; viewing stays at your fingertips.**

Two of the biggest pain points in photography: **① phone storage is always running out; ② photos are hard to organize after a shoot.** Backing up to a PC makes photos hard to view when away; cloud drives cost money, raise privacy concerns, and lack album-style multi-select classification; pure AI only mechanically understands time, place and faces — it cannot grasp the real meaning behind a photo and cannot fully replace human classification.

`photo-sorter` keeps **multi-select classification and safe file flow** (move/copy only, never overwrite, deletes go to a recycle bin) and adds **thumbnail-strip assisted selection, full-size preview and manual hotkey sorting** for efficient human–AI collaboration: organize locally on the PC and browse/download/sort securely from your phone anywhere, with photos and videos never passing through any cloud.

## Table of contents

- [What's new in v1.4.0 (Items 108–116)](#whats-new-in-v140-items-108116)
- [Quick start (desktop)](#quick-start-desktop)
- [Android app](#android-app)
- [Public free beacon & privacy](#public-free-beacon--privacy)
- [Custom signal server (optional)](#custom-signal-server-optional)
- [QR pairing](#qr-pairing)
- [Custom password & pairing code](#custom-password--pairing-code)
- [Multiple computers / auto login / disconnect](#multiple-computers--auto-login--disconnect)
- [Phone album backup & virtual libraries](#phone-album-backup--virtual-libraries)
- [Native encrypted UDP direct tunnel](#native-encrypted-udp-direct-tunnel)
- [Build / test from source](#build--test-from-source)
- [License & disclaimer](#license--disclaimer)

## What's new in v1.4.0 (Items 108–116)

- **Native QR scanning on Android**: built-in camera scanner (`ScanQrActivity` + pure Java `QrDecoder`, QR versions 1–10 / ECC M / UTF-8, zero third-party scanning libraries). Scan results are parsed into pairing code, beacon address, LAN address and `#pin`, then connect automatically.
- **Public free beacon**: default `https://ntfy.sh/photosorter-v1` (`public_beacon.py` runs a local proxy translating `/bridge/*` to an ntfy topic). The topic name is derived from the pairing code hash; only pairing/address/signaling envelopes are exchanged — never photos or videos. Custom `--bridge-url` remains supported.
- **Two mobile tabs**: persistent "📱 Phone album | ☁️ Cloud album" tabs. Phone album supports incremental backup (server-side SHA-256 deduplication ledger `backup_ledger.db`, duplicates never hit disk, no overwrites). Cloud album browses the desktop library; "📥 Import photos" is available on the main canvas (to Unclassified) and inside every library level (to that library).
- **Real entity libraries**: `Unclassified` / `Favorites` / `Recycle bin` are real libraries that can be moved/copied/classified between, while server and frontend refuse to delete their directories; they are listed first in classification menus and hotkey binding.
- **Resume & skip**: restored the "Skip" action (advance one item without moving files or pushing to undo); per-library classification progress is saved automatically and resumed with a "⏮ Start over" option.
- **Direct import**: drag files/folders onto a library card or into a library's blank area on desktop to import directly (deduplicated, rescanned automatically); mobile offers import at every library level.
- **Rename & detailed info**: desktop and mobile preview/context menus add Rename (keeps extension, never overwrites, updates index/ledger) and "ⓘ Details" (name/path/size/resolution/shot time/camera/place/source/media type/modified time/SHA-256 with safe fallbacks).
- **Auto-start & silent background start**: two settings (off by default) writing the per-user `HKCU\...\Run` value `PhotoSorterAutoStart` (rolls back and reports errors on failure); background start stays in the tray without popping a window (falls back to opening the window if the tray is unavailable).
- **APK local cache / LAN transfer**: desktop "Download mobile app" downloads the latest APK to the local cache first, then serves it over LAN so phones do not need direct GitHub access; the portable zip also bundles `PhotoSorter-mobile.apk`.
- **Desktop polish**: Select-all only slides out in multi-select mode; toolbar actions consolidated; "+ Create library" stays accessible; Settings offers three-state theme (system/light/dark), reduced motion, library path, scan and startup switches.

## Quick start (desktop)

1. Download `PhotoSorter-win-x64.zip` from Releases and extract it anywhere (no installation needed).
2. Run `PhotoSorter.exe` (or `run.bat` from source).
3. On first launch you land on the onboarding page: pick a photo/video folder (no directory is created automatically).
4. The main canvas shows cards for Virtual libraries / Unclassified / Favorites / Recycle bin / your libraries. Left-click opens a level, right-click renames or shows more actions; the top bar offers Feed library, Start classifying, + Create library, Multi-select, Select all and Settings.
5. Click **Mobile connection** in the top bar to see the **pairing code, connection password and QR code**, plus the **Public free beacon / Custom signal server** switch.

> The desktop build enables mobile access by default (`--lan` + public free beacon with password auth). Set `PHOTO_SORTER_DISABLE_MOBILE=1` to disable mobile access and stay on `127.0.0.1` only.

## Android app

- Download `PhotoSorter-mobile.apk` from Releases (Android 7+; release asset is a debug build signed with the standard Android debug key — build and sign your own release if you need a production signature).
- First launch:
  1. On the desktop open **Mobile connection**: you get pairing code + connection password + QR code;
  2. On the phone tap **📷 Scan QR / Re-scan**, scan the QR on the desktop screen (it contains only beacon mode + pairing code, never the password), then type the connection password;
  3. Or choose **Public free beacon (default)** / **Custom signal server** manually, enter pairing code + password and tap **Connect**.
- After connecting: browse the desktop library, view large previews/videos, download originals to `Download/PhotoSorter`, move photos to the desktop recycle bin, create categories, classify single/multiple items with undo, rename and view details. High-risk writes (settings, library path, etc.) stay read-only from the phone.
- A persistent **📷 Scan / Switch computer** button is available for re-scanning or switching devices.

## Public free beacon & privacy

- Default beacon: public `ntfy.sh` topic `https://ntfy.sh/photosorter-v1` — no account, no private key, no self-hosted server.
- Topic name = prefix + first 20 hex chars of `sha256("prefix:" + pairing code)`; the pairing code cannot be guessed from the topic. Envelopes published to the topic contain only room registration (candidate addresses, secret hash) and signaling payloads needed to establish encrypted peer-to-peer channels (offer/answer/ICE/UDP envelopes) — **never photos or videos**.
- Media only flows directly between devices (LAN / IPv6 / native encrypted UDP / WebRTC); no beacon relays media.
- The connection password (6-digit PIN or custom 4–64 character password) participates in device authentication and key derivation, with brute-force rate limiting; the pairing code is random and high-entropy by default and can be refreshed on the desktop.
- The public beacon is a third-party best-effort service (`ntfy.sh`); for maximum reliability run your own signal server (below).

## Custom signal server (optional)

Desktop **Mobile connection** → **Custom signal server** → enter `https://your-bridge.example.com:8799` → **Save & use**. Phone entry page → **Custom signal server** with the same address. Switch back to **Public free beacon** at any time.

Self-host `bridge_server.py` (Python standard library only, in-memory, signaling only):

```bash
python bridge_server.py --host 0.0.0.0 --port 8799
# optional: BRIDGE_STUN_URLS="stun:stun.l.google.com:19302,stun:stun.cloudflare.com:3478"
# optional TURN: BRIDGE_TURN_URLS / BRIDGE_TURN_SECRET
```

You can also start the desktop with `--bridge-url https://your-bridge.example.com:8799` or `PHOTO_SORTER_BRIDGE_URL`. The beacon only exchanges addresses/signals; media stays peer-to-peer.

## QR pairing

- QR codes are rendered locally on the desktop (pure local `PSQr` renderer in `web/app.js`, no external API/CDN). Payload: `photosorter://pair?mode=public&code=XXXX` (custom mode adds `mode=custom&bridge=...`), **never containing the password**.
- The Android app's **📷 Scan / Re-scan** uses the system camera + local pure-Java `QrDecoder` (QR versions 1–10 / ECC M / UTF-8; asks for camera permission on first use; manual entry remains available if denied). Legacy `http(s)://host/connect?code=...` links are also accepted.
- **Refresh pairing code** refreshes both code and QR; each saved computer profile also has its own **Re-scan** action.

## Custom password & pairing code

- In desktop **Mobile connection** you can view/copy the pairing code and connection password, and:
  - **Custom connection password**: 4–64 printable ASCII characters (letters/digits/symbols, no spaces), or one-click **Random generate**; saved immediately and persisted in `%LOCALAPPDATA%\PhotoSorter\mobile_identity.json`, while keeping brute-force rate limiting.
  - **Refresh pairing code**: generates a new random high-entropy code and re-registers; re-scan/enter it on the phone.
- Legacy 6-digit PINs remain valid.

## Multiple computers / auto login / disconnect

The phone entry page keeps a local **My computers** list (multiple desktops):

- Each profile stores: custom name, beacon mode & address, pairing code, remembered password (optional), auto-login flag;
- Actions: **Switch / Rename / Change password / Re-scan / Delete**;
- **Remember password** enables password-less reconnect; uncheck it to type the password each time;
- **Auto login**: a global "Auto login on launch" switch plus a per-computer toggle;
- **Disconnect**: persistent **⏏ Exit connection** button closes the native encrypted tunnel / WebRTC / direct channel, stops heartbeat and auto-reconnect timers, clears temporary session state and connection token; saved profiles, names and remembered passwords are kept intact.

## Phone album backup & virtual libraries

- The "📱 Phone album" tab backs up system albums incrementally to `<PC library>/手机备份/<source>/`: batch dedup check first, then streaming upload; the server recomputes the real SHA-256 and deduplicates via a SQLite ledger — duplicates never hit disk and same-name files never overwrite.
- The desktop parses EXIF (camera/shot time/GPS) or falls back to mtime and exposes virtual libraries by **source / camera / place**; original photos are never modified or deleted.
- Upload temp files are cleaned before every response, and any residue from a previous crash is cleaned at startup.

## Native encrypted UDP direct tunnel

- Connection order: LAN IPv4 / global IPv6 direct → native encrypted UDP tunnel → WebRTC P2P.
- The tunnel (Python `udp_tunnel.py` / Android `NativeUdpTunnel.java`) uses ECDH P-256 + HKDF-SHA256 + AES-256-GCM (Windows CNG / Android native), STUN discovery, dual-stack IPv4/IPv6, port prediction, SACK-multiplexed reliable streams, replay protection and a read-only allowlisted local proxy; the **connection password participates in authentication and key derivation**.
- If your router blocks inbound traffic, hole punching falls back to IPv6 host-to-host or WebRTC automatically. Windows Firewall may ask to allow networking on first launch — allow Private/Public as appropriate.
- Phone and desktop on the same Wi-Fi use LAN direct (fastest); over the internet IPv6 is preferred, then IPv4 hole punching.

## Build / test from source

```bash
pip install -r requirements.txt
python server.py --port 8795 --lan --no-open   # standalone service (public free beacon + mobile by default)
python client_app.py                            # desktop client (mobile enabled by default)
run.bat                                         # Windows one-click launcher
```

Tests (offline/local loopback only):

```bash
python -m unittest discover -s tests           # 542 Python tests (frozen packaging, UDP tunnel, Android Java self-tests, public beacon, …)
python tests\ui_smoke.py                       # Playwright + Edge UI smoke (desktop & mobile flows)
python tests\verify_clean_export.py            # clean git-archive export + zero private-info hits + standalone run
```

Android:

```powershell
# JDK 17, Android SDK (ANDROID_HOME), Gradle 8.7
powershell -ExecutionPolicy Bypass -File android\build_apk.ps1
# or: gradle -p android assembleDebug
```

- APK assets are synced from `web/` and `android/app/src/main/mobile-entry.html` by Gradle `syncWebAssets`; build outputs (`android/app/build`, `android/dist`, APKs…) are git-ignored.
- `.github/workflows/release.yml` builds `PhotoSorter-win-x64.zip` (with the APK bundled inside) + `PhotoSorter-mobile.apk` + `SHA256SUMS.txt` on tag pushes.

## License & disclaimer

- **Ownership & attribution**: GuiTu / PhotoSorter (photo-sorter) is created and maintained by **caixiaokun** (GitHub: [kesvin1](https://github.com/kesvin1)) and is licensed under the [PolyForm Noncommercial License 1.0.0](LICENSE); redistributions must keep this attribution together with the LICENSE and NOTICE files.
- **Name & marks**: This license does not grant trademark or branding rights to use the project name, logo or author identity; redistributed, modified or derivative versions must be renamed and must not continue using the GuiTu / PhotoSorter / 照片筛选器 names or marks, to avoid confusion with the original.
- Licensed under [PolyForm Noncommercial License 1.0.0](LICENSE): free for personal and noncommercial use (see LICENSE for details). **Unauthorized commercial use is prohibited**: commercial use, resale, paid distribution or any profit-making use requires written permission from the author (contact via [GitHub Issues](https://github.com/kesvin1/photo-sorter/issues)).
- Third-party components and licenses: see [NOTICE.md](NOTICE.md) (Python runtime, Pillow, Tcl/Tk, PyInstaller bootloader, AndroidX WebKit, …).
- The software is provided "as is", without warranty of any kind. Classification/deletion/recycle operations only move or copy files; always back up important data and follow your local laws and regulations.
