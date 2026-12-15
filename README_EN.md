# PhotoSorter (Desktop + Android)

A local-first photo/video organizer with direct device-to-device mobile access. The desktop app browses, classifies, favorites and trashes media; the Android app (or mobile web page) can browse, download originals and move items to the desktop recycle bin. **Photos and videos never pass through any relay server.**

- **Desktop**: portable Windows bundle (`PhotoSorter-win-x64.zip`), local HTTP service, category cards, sub-library hotkeys, batch classify, favorites, recycle bin, multi-step undo, WebP thumbnails, 256px grid previews.
- **Mobile**: `PhotoSorter-mobile.apk` (Android 7+, CI debug build with automatic debug signing — no private keys needed) or the `/connect` mobile web flow. Touch browsing, preview, single/batch download, move-to-trash.
- **Direct-first connection**: LAN IPv4 → global IPv6 → **native encrypted UDP tunnel** (AES-256-GCM + ECDH P-256 + HKDF-SHA256, custom reliable multiplexed transport) → WebRTC P2P fallback.
- **Default public free signaling**: zero account, zero server, zero private keys. Signals ride public free MQTT brokers, and **every signal payload is end-to-end encrypted with a key derived from the pairing code (HKDF-SHA256 + AES-256-GCM)**. Brokers never see real IP/ports/SDP and never carry media.
- **Bring your own beacon**: bundled `bridge_server.py` (in-memory, signaling-only) can be selected with one click.

## Core pain points and interaction philosophy

> **Files live on your computer; viewing stays at your fingertips.**

Two of the biggest pain points in photography: **① phone storage is always running out; ② photos are hard to organize after a shoot.** Backing up to a PC makes photos hard to view when away; cloud drives cost money, raise privacy concerns, and lack album-style multi-select classification; pure AI only mechanically understands time, place and faces — it cannot grasp the real meaning behind a photo and cannot fully replace human classification.

`photo-sorter` keeps **multi-select classification and safe file flow** (move/copy only, never overwrite, deletes go to a recycle bin) and adds **thumbnail-strip assisted selection (press-and-hold multi-select), full-size preview for detail, and manual hotkey sorting** for efficient human–AI collaboration: organize locally on the PC and browse/download securely from your phone anywhere, with photos and videos never passing through any cloud.

## Table of contents

- [Core pain points and interaction philosophy](#core-pain-points-and-interaction-philosophy)
- [Quick start (desktop)](#quick-start-desktop)
- [Android app](#android-app)
- [Public free signaling & privacy](#public-free-signaling--privacy)
- [Custom signal server (optional)](#custom-signal-server-optional)
- [QR pairing](#qr-pairing)
- [Custom password & pairing code](#custom-password--pairing-code)
- [Multiple computers / auto login](#multiple-computers--auto-login)
- [Desktop 5-step mobile remote-connection setup wizard (every step skippable)](#desktop-5-step-mobile-remote-connection-setup-wizard-every-step-skippable)
- [Native encrypted UDP direct tunnel](#native-encrypted-udp-direct-tunnel)
- [Build / test from source](#build--test-from-source)
- [License & disclaimer](#license--disclaimer)

## Quick start (desktop)

1. Download `PhotoSorter-win-x64.zip` from Releases and extract it anywhere.
2. Run `PhotoSorter.exe` (or `run.bat` from source).
3. On first launch you land on the onboarding page: pick a photo/video folder (no directory is created automatically).
4. The main canvas shows cards for Timeline / Unclassified / Favorites / Categories. Left-click opens a category, right-click renames or shows more actions; the top bar has Add category, Start classifying, Multi-select and Settings.
5. Click **Mobile connection** in the top bar to see the **pairing code, connection password and QR code**, plus the **Public free signaling / Custom signal server** switch.

> The open-source desktop build enables mobile access by default (`--lan` + public free signaling with password auth). Set `PHOTO_SORTER_DISABLE_MOBILE=1` to disable mobile access and stay on `127.0.0.1` only.

## Android app

- Download `PhotoSorter-mobile.apk` from Releases (Android 7+; CI produces a debug build signed with the standard Android debug key — build and sign your own release if you need a production signature).
- First launch:
  1. On the desktop open **Mobile connection**: you get pairing code + connection password + QR code;
  2. On the phone tap **📷 Scan QR / Re-scan**, scan the QR on the desktop screen (it contains only signal mode + pairing code, never the password), then type the connection password;
  3. Or choose **Public free signaling (default)** / **Custom signal server** manually, enter pairing code + password and tap **Connect**.
- After connecting: browse, view large previews/videos, download originals to `Download/PhotoSorter`, move photos to the desktop recycle bin (mobile is read-only for classification/settings).
- A floating **📷 Scan / Switch computer** button stays available in mobile pages for re-scanning or switching devices.

## Public free signaling & privacy

- Default transport: public free MQTT brokers (e.g. `broker.emqx.io`, `broker.hivemq.com`), no account/private key, automatic multi-broker failover.
- Wire protocol & encryption (identical across `public_signal.py`, `web/public_signal.js` and `PublicSignalClient.java`):
  - Topic: `photosorter/v1/<first 24 hex of sha256("ps-topic:" + pairing code)>` — the code itself is never published;
  - Key: `HKDF-SHA256(ikm=CODE.upper(), salt="photosorter-signal-v1", info="e2e-key", len=32)`;
  - Envelope: 12-byte random nonce + AES-256-GCM (AAD = topic), wire format `{"v":1,"id":...,"n":...,"c":...}`.
- Brokers only see anonymous ciphertext. Candidate IPs/ports, SDP/ICE and `udp_offer`/`udp_answer` are all encrypted. Media only flows directly between devices — signal servers never relay photos/videos.
- Pairing code defaults to a random 12-character value (~60-bit entropy) and can be refreshed on the desktop; legacy 6-digit codes remain accepted.
- Public free brokers are third-party best-effort services; for maximum reliability run your own signal server (below).

## Custom signal server (optional)

Desktop **Mobile connection** → **Custom signal server** → enter `http://your-server:8799` → **Save & use**. Phone entry page → **Custom signal server** with the same address. Switch back to **Public free signaling** at any time.

Self-host `bridge_server.py` (Python standard library only, in-memory, signaling only):

```bash
python bridge_server.py --host 0.0.0.0 --port 8799
# optional: BRIDGE_STUN_URLS="stun:stun.miwifi.com:3478,stun:stun.chat.bilibili.com:3478"
# optional TURN: BRIDGE_TURN_URLS / BRIDGE_TURN_SECRET
```

You can also start the desktop with `--bridge-url http://your-server:8799` or `PHOTO_SORTER_BRIDGE_URL`. The beacon only exchanges addresses/signals; media stays peer-to-peer.

## QR pairing

- QR codes are rendered locally on the desktop (`web/qr.js`, no external API/CDN). Payload: `photosorter://pair?mode=public&code=XXXX` (custom mode adds `mode=custom&bridge=...`), **never containing the password**.
- The Android app's **📷 Scan / Re-scan** uses the system camera + local ZXing decoding (asks for camera permission on first use; manual entry remains available if denied). Legacy `http(s)://host/connect?code=...` links are also accepted.
- **Refresh pairing code** refreshes both code and QR; each saved computer profile also has its own **Re-scan** action.

## Custom password & pairing code

- In desktop **Mobile connection** you can view/copy the pairing code and connection password, and:
  - **Custom connection password**: 4–64 printable ASCII characters (letters/digits/symbols, no spaces), or one-click **Random generate**; saved immediately and persisted in `%LOCALAPPDATA%\PhotoSorter\mobile_identity.json`, while keeping brute-force rate limiting.
  - **Refresh pairing code**: generates a new 12-character random code and re-registers; re-scan/enter it on the phone.
- Legacy 6-digit PINs remain valid.

## Multiple computers / auto login

The phone entry page keeps a local **My computers** list (multiple desktops):

- Each profile stores: custom name, signal mode & address, pairing code, remembered password (optional), auto-login flag;
- Actions: **Switch / Rename / Change password / Re-scan / Delete**;
- **Remember password** enables password-less reconnect; uncheck it to type the password each time;
- **Auto login**: a global "Auto login on launch" switch plus a per-computer toggle. When on, launching the app automatically connects the last/default computer; when off, the app stays on the profile list waiting for your choice;
- The connected mobile page keeps a **📷 Scan / Switch computer** button to return to the profile manager.
- **Disconnect (`退出连接`)**: a persistent **⏏ Exit connection** button at the top of the mobile page (and inside the connection-status popup opened from the top status/badge) closes the native encrypted tunnel / WebRTC / direct channel, stops heartbeat and auto-reconnect timers, clears temporary session state and connection token, then returns to the profile list (APK) or connect page (browser) with a one-shot manual-exit marker that suppresses auto-login for this visit. Saved computer profiles, names and remembered passwords are kept intact; the next fresh app launch still follows the auto-login switch.

## Desktop 5-step mobile remote-connection setup wizard (every step skippable)

The desktop **Mobile connection** dialog includes a guided wizard at the top, with a persistent hint: **"Every extra layer adds one more fallback path for remote access; skip anything you do not need right now."** Progress dots jump between steps; every step has **Skip / Back / Next** (the last step finishes), and the final page summarizes all 5 layers (**Ready / Not configured / Skipped**). Re-open the wizard anytime via **Setup wizard** to add or change layers later:

1. **Signal server**: defaults to **Public free signaling (E2E encrypted, zero config)**; next to it, **Custom signal server** accepts a self-hosted `bridge_server.py` URL and has a **Test connectivity** button (queries `/bridge/health` and shows service/version/active rooms); saving switches immediately.
2. **Connection password & pairing-code QR**: set a custom password (4–64 letters/digits/symbols or one-click random), view/refresh the pairing code (used as the signaling encryption key), and show a high-resolution local QR code for the phone — with a reminder to enable "Remember password / Auto login" on the phone.
3. **Cone NAT IPv4 (native encrypted UDP hole punching)**: shows the native UDP tunnel port, the STUN-discovered public IPv4 mapping (ip:port + STUN server) and public-key fingerprint, explains cone-NAT port prediction in plain words, and gives Windows Firewall self-check tips plus a one-click copyable admin PowerShell rule (`New-NetFirewallRule ... -Protocol UDP -LocalPort <port>`).
4. **Symmetric NAT IPv4 fallback (optional TURN relay)**: explains that when both sides are behind symmetric NAT, IPv4 hole punching fails and a TURN relay is needed; provides optional TURN server URLs and credentials (`user:pass` static credential, or a shared secret that generates time-limited REST credentials). **Left empty by default and clearly skippable — no private servers are ever hard-coded.** Saving merges the TURN servers into WebRTC `ice_servers` immediately (`POST /api/p2p/turn`, with one-click clear).
5. **Public IPv6 direct connection (strongest fallback)**: detects local `global_ipv6` addresses; lists them when found, or shows router/ONT IPv6 and firewall guidance plus a copyable `ipconfig /all` command when absent (phone 5G networks usually have public IPv6, which bypasses all IPv4 NAT limits).

The summary page lists each of the 5 layers as **Ready / Not configured / Skipped** and reminds users that extra layers add extra fallbacks and can be configured later via **Setup wizard**.

## Native encrypted UDP direct tunnel

- Connection order: LAN IPv4 / global IPv6 direct → native encrypted UDP tunnel → WebRTC P2P.
- The tunnel (Python `udp_tunnel.py` / Android `NativeUdpTunnel.java`) uses ECDH P-256 + HKDF-SHA256 + AES-256-GCM (Windows CNG / Android native), STUN discovery, dual-stack IPv4/IPv6, port prediction, SACK-multiplexed reliable streams, replay protection and a read-only allowlisted local proxy; the **connection password participates in authentication and key derivation**.
- If your router blocks inbound traffic, hole punching falls back to IPv6 host-to-host or WebRTC automatically. Windows Firewall may ask to allow Python networking on first launch — allow Private/Public as appropriate. UDP ports are chosen automatically (visible with fingerprint in `/api/p2p/status`).

## Build / test from source

```bash
pip install -r requirements.txt
python server.py --port 8795 --lan --no-open   # standalone service (public free signaling + mobile by default)
python client_app.py                            # desktop client (mobile enabled by default)
run.bat                                         # Windows one-click launcher
```

Tests (offline/local loopback only):

```bash
python -m unittest discover -s tests           # full Python suite (public signal, UDP tunnel, Android Java self-tests, …)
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
- `.github/workflows/release.yml` builds `PhotoSorter-win-x64.zip` + `PhotoSorter-mobile.apk` + `SHA256SUMS.txt` on tag pushes.

## License & disclaimer

- **Ownership & attribution**: PhotoSorter (photo-sorter) is created and maintained by **caixiaokun** (GitHub: [kesvin1](https://github.com/kesvin1)) and is licensed under the [PolyForm Noncommercial License 1.0.0](LICENSE); redistributions must keep this attribution together with the LICENSE and NOTICE files.
- **Name & marks**: This license does not grant trademark or branding rights to use the project name, logo or author identity; redistributed, modified or derivative versions must be renamed and must not continue using the PhotoSorter / 照片筛选器 name or marks, to avoid confusion with the original.
- Licensed under [PolyForm Noncommercial License 1.0.0](LICENSE): free for personal and noncommercial use. Commercial use, resale, paid distribution or any profit-making use requires written permission from the author (contact via GitHub Issues).
- Third-party components and licenses: see [NOTICE.md](NOTICE.md) (qrcode-generator MIT, ZXing core Apache-2.0, Pillow HPND, PyInstaller bootloader, …).
- The software is provided "as is", without warranty of any kind. Classification/deletion/recycle operations only move or copy files; always back up important data and follow your local laws and regulations.
