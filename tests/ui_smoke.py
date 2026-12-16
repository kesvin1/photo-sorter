# -*- coding: utf-8 -*-
r"""界面冒烟测试（Playwright + 本机 Edge/Chromium，无头）· Item 105 合流新版 UI。


覆盖 Item 105 双端新版交互 + 核心流程（桌面 1480×920 + 手机 390×844 触控布局）：
  A. 桌面端：
    1. 默认图库自动打开、主画布卡片（0 预设分类）；新版顶栏（投喂图库 / 开始分类 /
       添加分类 / 多选 / 全选 / 分类 / 删除 / 复制到收藏夹 / ⚙ 设置）、图片路径收进设置；
    2. ⚙ 设置新版统一弹窗：外观三态主题（跟随系统/浅色/深色）+ 精简动效开关 +
       连接与信令 + 图库与快捷键（动作卡片置顶 + 分类平铺卡片 + 面包屑进入子图库）；
    3. 投喂图库：粘贴路径 + 浏览器上传，按原名/原 mtime 进「未分类」，坏文件如实跳过；
    4. 分类/子图库：添加分类、进入分类目录添加子图库；动作快捷键（删除/复制到收藏夹，旧「不分类」已移除）与分类
       快捷键绑定、冲突检测、进入子图库组（面包屑）绑定、删除快捷键只解绑不改磁盘；
       保存 `POST /api/categories` 动作绑定后，backend 认可保留并在 `/api/state` 回显
       （动作槽位不计入分类统计，重开设置仍能看到绑定）；
    5. 分类核心流程：未分类网格多选 → 分类（批量移动）/ 撤回；预览弹窗单张分类 / 撤回；
       「开始分类」大图分拣页快捷键分类、动作快捷键（删除进回收站可撤回 / 复制到收藏夹，旧「不分类」已移除
       不动文件不压撤回栈）、子图库组合键分类 / 撤回；
    6. 主题持久化（localStorage + 刷新后 data-theme 保持）、心跳与 0 JS/控制台错误。
  B. 手机端（LAN --lan 6 位 PIN 鉴权，loopback_trusted=False 模拟真机）：
    7. 窄屏自动 mobile-ui、PIN 错误提示/正确解锁并记住 Token、手机端新顶栏
       （连接状态胶囊 / 开始分类 / ⚙ 设置）、悬浮返回胶囊；
    8. 设置 sheet 主题切换（深/浅/跟随系统）与连接状态 sheet（地址/PIN）；
    9. 鉴权后调用 `/api/categories/add` 新建分类（单张预览分类 sheet 内新建 + 分类 +
       `/api/undo` 撤回；多选网格 `#ps-grid-toolbar` 批量 `/api/classify-batch`）；
   10. 「开始分类」5 按钮快捷栏：绑定保存 `POST /api/mobile/quick-buttons`
       `{buttons:[{key:"1".."5", target}]}`（含空 target 未绑定占位回显 key）、点按钮分类
       / 撤回、动作跳过；全程 0 JS 错误。

用法：python tests\ui_smoke.py
退出码：0 = 全过；1 = 断言失败；2 = 浏览器不可用（SKIP）。
临时目录与截图自建自删，不留在 %TEMP%。
"""
from __future__ import annotations

import base64
import hashlib
import json
import os
import re
import json
import shutil
import sys
import tempfile
import threading
import time
import urllib.request
from datetime import datetime
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

import lan_access  # noqa: E402
import paths      # noqa: E402
import p2p_host   # noqa: E402
import server     # noqa: E402


def make_photo(path: Path, color, when: datetime, fmt: str | None = None):
    from PIL import Image
    path.parent.mkdir(parents=True, exist_ok=True)
    fmt = fmt or ("JPEG" if path.suffix.lower() in (".jpg", ".jpeg") else "PNG")
    img = Image.new("RGB", (640, 480), color)
    if fmt == "JPEG":
        img.save(str(path), fmt, quality=82)
    else:
        img.save(str(path), fmt)
    ts = when.timestamp()
    os.utime(path, (ts, ts))


def main() -> int:
    tmp = Path(tempfile.mkdtemp(prefix="photo-sorter-ui105-"))
    home = tmp / "home"
    lib = tmp / "图库"
    lib.mkdir()
    paths.ensure_app_dirs(home)
    os.environ["PHOTO_SORTER_DEFAULT_LIBRARY"] = str(lib)

    # 图库根 3 张 + 人物/ 2 张（Item 109：open_library 自动把一级子文件夹「人物」登记为分类）
    make_photo(lib / "日落.jpg", (220, 120, 60), datetime(2026, 5, 1, 18, 30))
    make_photo(lib / "海边.jpg", (40, 120, 200), datetime(2026, 5, 2, 9, 15))
    make_photo(lib / "猫.jpg", (180, 180, 180), datetime(2026, 5, 3, 20, 40))
    make_photo(lib / "人物" / "合影.jpg", (120, 200, 120), datetime(2026, 5, 4, 11, 0))
    make_photo(lib / "人物" / "2026" / "聚会.jpg", (200, 120, 180), datetime(2026, 5, 5, 11, 0))

    feed_src = tmp / "feed-src"
    make_photo(feed_src / "投喂1.jpg", (10, 200, 160), datetime(2026, 4, 1, 10, 0))
    make_photo(feed_src / "sub" / "投喂2.png", (30, 90, 220), datetime(2026, 4, 2, 10, 0))
    (feed_src / "说明.txt").write_text("不是图片", encoding="utf-8")
    (feed_src / "坏图.jpg").write_bytes(b"definitely not a jpeg")
    upload_src = tmp / "上传照片.jpg"
    make_photo(upload_src, (200, 60, 200), datetime(2026, 4, 3, 10, 0))

    # Item 108/112 联调：桌面服务开启局域网模式（本机回环免 PIN）并挂最小 P2P 状态宿主，
    # 用于验证顶栏「手机连接」与连接弹层的默认掩码/小眼睛/长配对码/二维码（HTTP 路由均走真实实现）。
    FAKE_PAIR_CODE = "K7M2PQRSTVWXYZ234567"
    FAKE_PAIR_DISPLAY = "K7M2P-QRSTV-WXYZ2-34567"
    FAKE_PAIR_MASK = "•••••-•••••-•••••-•••••"

    class _FakeP2PStatus:
        def __init__(self, pin="246810"):
            self.pin = pin

        def set_pin(self, pin):
            self.pin = str(pin)
            return self.pin

        def status_payload(self):
            return {
                "ok": True, "enabled": True, "readonly": True,
                "bridge_url": "", "reachable": True,
                "code": FAKE_PAIR_CODE, "code_display": FAKE_PAIR_DISPLAY,
                "code_persisted": True, "expires_in": 600,
                "pin": self.pin, "sessions": 1, "authed_sessions": 1,
                "registered": True, "host_page_alive": True, "host_page_ready": True,
                "last_error": "",
                "udp_tunnel": {"enabled": False, "port": None, "ports": {},
                               "pubkey_fingerprint": ""},
            }

    FAKE_APK_BYTES = b"PK\x03\x04" + b"PhotoSorter-mobile-ui-smoke-apk-" * 128
    fake_apk_fetches = []

    def _home_only_find_apk(app_home=None, **_kw):
        # 只认临时 app_home 缓存，避免仓库里已构建的 android/dist APK 干扰「未缓存」初始态
        apk_home = Path(app_home) if app_home is not None else paths.app_home()
        cand = apk_home / server.APK_FILENAME
        try:
            if cand.is_file() and cand.stat().st_size > 0:
                return cand
        except OSError:
            pass
        return None

    def _fake_fetch_mobile_apk(app_home, **_kw):
        # 只替换外网 GitHub 下载部分（测试不依赖外网）；POST /api/apk/fetch 路由真实走通
        fake_apk_fetches.append(str(app_home))
        dest_home = Path(app_home)
        dest_home.mkdir(parents=True, exist_ok=True)
        (dest_home / server.APK_FILENAME).write_bytes(FAKE_APK_BYTES)
        return {"ok": True, "size": len(FAKE_APK_BYTES),
                "sha256": hashlib.sha256(FAKE_APK_BYTES).hexdigest(),
                "url": server.APK_DOWNLOAD_PATH}

    state = server.AppState(paths.config_file(home), home, log=lambda _m: None, load_last=True)
    # Item 116：设置里的开机自启开关走内存启动项管理器，绝不修改测试机真实 HKCU Run
    import autostart as _autostart_mod
    state.startup_manager = _autostart_mod.memory_startup()
    desktop_identity = lan_access.MobileIdentity(home)
    desktop_identity.load_or_create()
    if desktop_identity.pin != "246810":
        desktop_identity.set_pin("246810")
    state.mobile_identity = desktop_identity
    desktop_lan = lan_access.LanAccess(
        enabled=True, pin="246810", secret="ui-smoke-desktop-secret-" + "x" * 24,
        loopback_trusted=True, candidate_ips=["192.168.50.10"], hostname="smoke-pc")
    httpd = server.make_server(state, port=0, lan=desktop_lan)
    httpd.p2p_host = _FakeP2PStatus()
    port = httpd.server_address[1]
    threading.Thread(target=httpd.serve_forever, kwargs={"poll_interval": 0.1}, daemon=True).start()
    url = "http://127.0.0.1:%d/" % port

    from playwright.sync_api import sync_playwright

    pw = sync_playwright().start()
    browser = None
    engine = ""
    try:
        try:
            browser = pw.chromium.launch(channel="msedge", headless=True)
            engine = "msedge(headless)"
        except Exception:                                   # noqa: BLE001
            browser = pw.chromium.launch(headless=True)
            engine = "chromium(headless)"
    except Exception as e:                                   # noqa: BLE001
        print("SKIP: 没有可用的浏览器（%s: %s）" % (type(e).__name__, e))
        print("     安装：python -m playwright install msedge（或 chromium）")
        pw.stop()
        httpd.shutdown()
        httpd.server_close()
        shutil.rmtree(tmp, ignore_errors=True)
        return 2

    errors = []
    failures = []

    def on_console(m):
        if m.type != "error":
            return
        loc = getattr(m, "location", None) or {}
        u = loc.get("url", "") if isinstance(loc, dict) else ""
        if "/api/thumb" in u and any(code in m.text for code in
                                     ("403 (Forbidden)", "404 (Not Found)")):
            return
        # /api/apk/info 是可选能力探测（后端未提供时前端静默隐藏「下载安卓 App」按钮）
        if "/api/apk/info" in u and "404" in m.text:
            return
        errors.append("console.%s: %s [%s]" % (m.type, m.text, u))

    def check(cond, msg):
        if cond:
            print("  ok  %s" % msg)
        else:
            failures.append(msg)
            print("  FAIL %s" % msg)

    def wait_state(page, expr, timeout=20000):
        page.wait_for_function("() => " + expr, timeout=timeout)

    def wait_until(fn, timeout=10.0, desc=""):
        deadline = time.time() + timeout
        while time.time() < deadline:
            try:
                if fn():
                    return True
            except Exception:                               # noqa: BLE001
                pass
            time.sleep(0.12)
        check(False, "等待超时：%s" % desc)
        return False

    mobile_errors = []
    mpage = None
    mobile_httpd = None

    def on_mobile_console(m):
        if m.type != "error":
            return
        text = m.text or ""
        loc = getattr(m, "location", None) or {}
        u = loc.get("url", "") if isinstance(loc, dict) else ""
        # 未解锁时 /api/state 与错误 PIN 的 401 是预期流程
        if "401 (Unauthorized)" in text and "/api/" in u:
            return
        if "/api/thumb" in u and any(code in text for code in
                                     ("403 (Forbidden)", "404 (Not Found)")):
            return
        mobile_errors.append("console.%s: %s [%s]" % (m.type, text, u))

    try:
        # ==================================================================
        # A. 桌面端
        # ==================================================================
        page = browser.new_page(viewport={"width": 1480, "height": 920})
        page.on("console", on_console)
        page.on("pageerror", lambda e: errors.append("pageerror: %s%s" % (e, ("\n" + str(getattr(e, "stack", ""))) if getattr(e, "stack", "") else "")))
        page.goto(url, wait_until="load")
        page.wait_for_function("window.photoSorter && window.photoSorter.state", timeout=20000)
        page.wait_for_timeout(500)

        print("[1] 默认图库 + 新版顶栏/主画布")
        page.wait_for_selector("#view-cards:not(.hidden)", timeout=10000)
        check(page.evaluate("window.photoSorter.state.root") == str(lib.resolve()),
              "首次启动自动打开默认图库目录")
        check(lib.is_dir(), "默认目录存在（安全创建）")
        check(page.locator('#card-grid .cat-card[data-kind="category"]').count() == 1
              and page.locator('#card-grid .cat-card[data-kind="category"][data-dir="人物"]').count() == 1,
              "Item 109：open_library 自动发现一级子文件夹「人物」并登记为分类（0 预设，仅 1 个自动分类）")
        check(page.locator('#card-grid .cat-card[data-kind="add"]').count() == 1
              and "创建图库" in page.inner_text('#card-grid .cat-card[data-kind="add"]'),
              "「＋ 创建图库」卡片常驻（原「添加分类」已统一改名）")
        check(page.locator('#card-grid .cat-card[data-kind="vlibrary"]').count() == 1
              and page.locator('#card-grid .cat-card[data-kind="timeline"]').count() == 0,
              "Item 110：主画布只有虚拟图库卡，不再有独立「时间分类」卡")
        check(page.locator('#card-grid .cat-card[data-kind="vlibrary"] .cat-sub').inner_text()
              .find("时间 / 来源 / 相机 / 地点") >= 0,
              "虚拟图库卡副标题标明 时间 / 来源 / 相机 / 地点 四维")
        for sel, label in (
                ("#btn-feed", "投喂进未分类"), ("#btn-import-library", "导入文件夹成图库"),
                ("#btn-multiselect", "多选"),
                ("#btn-delete-selected", "删除"),
                ("#btn-classify-selected", "分类"),
                ("#btn-settings", "设置")):
            check(page.locator(".topbar " + sel).count() == 1, "新版顶栏有「%s」按钮" % label)
        check("⚙ 设置" in page.inner_text("#btn-settings"), "设置按钮文案为「⚙ 设置」")
        check("📥 投喂进未分类" == page.inner_text("#btn-feed").strip()
              and "🗂️ 导入文件夹成图库" == page.inner_text("#btn-import-library").strip(),
              "Item 115+116：顶栏两个清晰投喂入口（📥 投喂进未分类 / 🗂️ 导入文件夹成图库）")
        # Item 116 桌面动作区统一：▶ 开始分类 与 ＋ 创建图库 并排放在原「重新扫描」位置（view-actions）
        cards_pair = page.locator("#view-cards .view-actions .view-action-pair")
        check(cards_pair.count() == 1
              and cards_pair.locator("#btn-start-classify").count() == 1
              and cards_pair.locator("#btn-add-category").count() == 1
              and "▶ 开始分类" in cards_pair.locator("#btn-start-classify").inner_text()
              and "＋ 创建图库" in cards_pair.locator("#btn-add-category").inner_text(),
              "主画布头部操作位并排「▶ 开始分类」与「＋ 创建图库」（原重新扫描位置）")
        cbox1 = cards_pair.locator("#btn-start-classify").bounding_box()
        cbox2 = cards_pair.locator("#btn-add-category").bounding_box()
        check(bool(cbox1 and cbox2) and abs(cbox1["y"] - cbox2["y"]) < 4
              and 0 < cbox2["x"] - (cbox1["x"] + cbox1["width"]) < 24,
              "主画布「▶ 开始分类」「＋ 创建图库」同一行紧邻并排（%s / %s）" % (cbox1, cbox2))
        check(page.locator(".topbar #btn-start-classify").count() == 0
              and page.locator("#btn-refresh").count() == 0
              and page.locator("#btn-favorite-selected").count() == 0,
              "顶栏不再重复放「开始分类 / 重新扫描 / 复制到收藏夹」按钮")
        topbar_btn_texts = page.evaluate(
            "Array.from(document.querySelectorAll('.topbar button'))"
            ".filter(b => b.offsetParent !== null && getComputedStyle(b).display !== 'none'"
            " && (!b.closest('#mobile-top-actions') || getComputedStyle(b.closest('#mobile-top-actions')).display !== 'none'))"
            ".map(b => b.innerText.trim())")
        check(all("开始分类" not in t and "重新扫描" not in t and "复制到收藏夹" not in t
                  for t in topbar_btn_texts),
              "顶栏按钮文案无冗余「开始分类 / 重新扫描 / 复制到收藏夹」（%s）" % topbar_btn_texts)
        check(page.locator("#btn-select-all").is_hidden(), "「全选」按钮平时隐藏")
        page.click("#btn-multiselect")
        wait_state(page, "!document.getElementById('btn-select-all').classList.contains('hidden')")
        check(page.locator("#btn-select-all").is_visible(), "按下「多选」进入多选模式后「全选」从左侧滑出显示")
        page.click("#btn-multiselect")
        wait_state(page, "document.getElementById('btn-select-all').classList.contains('hidden')")
        check(page.locator("#btn-select-all").is_hidden(), "退出多选后「全选」再次隐藏")
        check(page.locator(".topbar #library-path").count() == 0,
              "「图片路径」输入框已收进设置弹窗")
        check(page.inner_text('#card-grid .cat-card[data-kind="unclassified"] .cat-count b') == "3",
              "默认图库 5 张：人物目录 2 张归入自动分类，未分类 3 张")
        check(not page.evaluate("document.body.classList.contains('mobile-ui')"),
              "桌面 1480px 保持桌面布局（不启用 mobile-ui）")

        print("[2] ⚙ 设置（Item 112）：仅 3 块 / 无连接分组 / 极简图库路径 / 社媒直达 / 主题动效")
        page.click("#btn-settings")
        page.wait_for_selector("#hotkey-modal:not(.hidden)", timeout=8000)
        titles = page.locator("#hotkey-modal .settings-group-title").all_inner_texts()
        check(titles == ["外观与动效", "图库与扫描", "支持与联系作者"],
              "Item 112：设置弹窗统一 3 块：外观与动效/图库与扫描/支持与联系作者（实际：%s）" % titles)
        modal_text = page.inner_text("#hotkey-modal")
        check("连接与信令" not in modal_text and "扫码切换电脑" not in modal_text
              and "退出连接" not in modal_text and "下载手机版" not in modal_text,
              "设置弹窗彻底移除「连接与信令」分组与全部连接项")
        check(page.locator("#hotkey-modal [data-open-conn]").count() == 0
              and page.locator("#hotkey-modal [data-conn-scan]").count() == 0
              and page.locator("#hotkey-modal [data-open-connect-modal]").count() == 0
              and page.locator("#hotkey-modal [data-open-qr]").count() == 0
              and page.locator("#hotkey-modal [data-conn-disconnect]").count() == 0,
              "设置弹窗无任何连接/信令/扫码/下载/退出连接控件")
        check(page.locator("#hotkey-modal #hotkey-actions").count() == 0
              and page.locator("#hotkey-modal #hotkey-rows").count() == 0
              and page.locator("#hotkey-bind-modal #hotkey-actions").count() == 1
              and page.locator("#hotkey-bind-modal #hotkey-rows").count() == 1,
              "Item 111：快捷键绑定已彻底移出设置弹窗，独立在 #hotkey-bind-modal")
        check(page.inner_text("#hotkey-save").strip() == "完成",
              "设置弹窗主按钮文案为「完成」")
        # Item 116：开机自启 / 后台静默启动两个开关（注入内存启动项管理器，绝不碰真实注册表）
        check(page.locator("#autostart-toggle").count() == 1
              and page.locator("#background-start-toggle").count() == 1,
              "设置弹窗新增「开机自启」「后台静默启动」两个开关")
        page.evaluate("document.getElementById('autostart-toggle').click()")
        wait_state(page, "!!(window.photoSorter.state.startup && window.photoSorter.state.startup.enabled)")
        check("--background" not in (page.evaluate("window.photoSorter.state.startup.current_command") or ""),
              "开启开机自启：写入启动项命令（默认弹主窗口，无 --background）")
        page.evaluate("document.getElementById('background-start-toggle').click()")
        wait_state(page, "String((window.photoSorter.state.startup||{}).current_command||'').includes('--background')")
        check("后台静默启动" in page.inner_text("#startup-status-note"),
              "开启后台静默启动：启动项命令追加 --background 并提示当前状态")
        page.evaluate("document.getElementById('autostart-toggle').click()")
        wait_state(page, "!(window.photoSorter.state.startup && window.photoSorter.state.startup.enabled)")
        check(page.evaluate("window.photoSorter.state.settings.background_startup") is True,
              "关闭开机自启后保留后台静默偏好，启动项已移除")
        page.evaluate("document.getElementById('background-start-toggle').click()")
        wait_state(page, "window.photoSorter.state.settings.background_startup === false")
        # 极简图库路径：紧凑一行当前路径文字 + 选择 + 扫描；无输入框/打开按钮/冗长说明
        check(page.locator("#hotkey-modal #library-path").count() == 0
              and page.locator("#hotkey-modal #btn-open-library").count() == 0
              and page.locator("#hotkey-modal #hotkey-pick-library").count() == 0
              and page.locator("#hotkey-modal .lib-path-tip").count() == 0,
              "Item 112：图库与扫描移除路径输入框/打开按钮/冗长说明")
        check(page.inner_text("#hotkey-lib-path") == str(lib.resolve())
              and page.inner_text("#btn-pick-library").strip() == "选择"
              and page.inner_text("#btn-settings-refresh").strip() == "扫描",
              "图库与扫描只保留当前路径文字 +「选择」+「扫描」")
        page.evaluate("""() => {
          window.__nativePrefCalls = [];
          window.PhotoSorterAndroid = {
            setPref: (k, v) => { window.__nativePrefCalls.push([String(k), String(v)]); },
          };
        }""")
        page.click('#hotkey-modal [data-theme-mode="dark"]')
        wait_state(page, "document.documentElement.getAttribute('data-theme') === 'dark'")
        check(page.evaluate("localStorage.getItem('ps_theme_mode')") == "dark",
              "深色主题立即生效并写入 localStorage")
        dark_bg = page.evaluate("getComputedStyle(document.body).backgroundColor")
        page.click('#hotkey-modal [data-theme-mode="light"]')
        wait_state(page, "document.documentElement.getAttribute('data-theme') === 'light'")
        check(page.evaluate("localStorage.getItem('ps_theme_mode')") == "light",
              "浅色主题立即生效")
        light_bg = page.evaluate("getComputedStyle(document.body).backgroundColor")
        check(dark_bg != light_bg, "深/浅主题实际背景色不同（%s vs %s）" % (dark_bg, light_bg))
        check(dark_bg == "rgb(10, 10, 12)" and light_bg == "rgb(242, 243, 245)",
              "深/浅主题页面底色与原生冷启动主题一致 #0A0A0C / #F2F3F5（%s / %s）" % (dark_bg, light_bg))
        page.click('#hotkey-modal [data-theme-mode="auto"]')
        wait_state(page, "localStorage.getItem('ps_theme_mode') === 'auto'")
        check(page.evaluate("document.documentElement.getAttribute('data-theme')")
              in ("light", "dark"), "跟随系统主题生效")
        native_theme_prefs = page.evaluate(
            "window.__nativePrefCalls.filter((x) => x[0] === 'ps_theme_mode').map((x) => x[1])")
        check(native_theme_prefs == ["dark", "light", "auto"],
              "三态主题切换同步写入原生 PhotoSorterAndroid.setPref('ps_theme_mode')（实际：%s）"
              % native_theme_prefs)
        page.evaluate("document.getElementById('motion-reduce-toggle').click()")
        wait_state(page, "document.documentElement.classList.contains('ps-reduce-motion')")
        check(page.evaluate("localStorage.getItem('ps_reduce_motion')") == "1",
              "精简动效开关开启并写入 localStorage")
        page.evaluate("document.getElementById('motion-reduce-toggle').click()")
        wait_state(page, "!document.documentElement.classList.contains('ps-reduce-motion')")
        check(True, "精简动效开关可关闭")
        # 换图库 + 扫描 + 切回：/api/library/pick 由测试路由返回临时目录（不弹系统选择框）
        lib2 = tmp / "另一个图库"
        lib2.mkdir()
        make_photo(lib2 / "另一张.jpg", (90, 90, 90), datetime(2026, 1, 1, 9, 0))

        def _pick_route(path_str):
            return lambda route: route.fulfill(
                status=200, content_type="application/json",
                body=json.dumps({"ok": True, "path": path_str}))

        page.route("**/api/library/pick", _pick_route(str(lib2)))
        page.click("#btn-pick-library")
        wait_state(page, "window.photoSorter.state.root === '%s'"
                   % str(lib2.resolve()).replace("\\", "\\\\"))
        check(page.evaluate("window.photoSorter.state.counts.total") == 1,
              "设置「选择」按钮经 /api/library/pick → /api/library 切换图库")
        check(page.inner_text("#hotkey-lib-path") == str(lib2.resolve()),
              "切换图库后设置里的路径文字同步刷新")
        # 扫描：新增外部文件后点「扫描」→ POST /api/refresh 并失效目标缓存
        make_photo(lib2 / "扫描新增.jpg", (30, 30, 30), datetime(2026, 1, 2, 9, 0))
        page.click("#btn-settings-refresh")
        wait_state(page, "window.photoSorter.state.counts.total === 2")
        check(page.locator("#toast-wrap .toast").count() >= 1
              and "已重新扫描" in page.inner_text("#toast-wrap"),
              "设置「扫描」按钮真实重新扫描并刷新当前图库")
        page.unroute("**/api/library/pick")
        page.route("**/api/library/pick", _pick_route(str(lib)))
        page.click("#btn-pick-library")
        wait_state(page, "window.photoSorter.state.root === '%s'"
                   % str(lib.resolve()).replace("\\", "\\\\"))
        page.unroute("**/api/library/pick")
        check(page.evaluate("window.photoSorter.state.counts.total") == 5,
              "切回默认图库")
        check(page.inner_text("#hotkey-lib-path") == str(lib.resolve()),
              "设置里的当前图库路径同步刷新")
        # 社媒直达按钮 + 复制按钮并排（Star / 抖音直达，QQ 仅复制）
        check(page.locator("#hotkey-modal .support-row [data-support-direct]").count() == 2
              and page.locator('#hotkey-modal .support-row [data-support-direct="https://github.com/kesvin1/photo-sorter"]').inner_text().strip() == "直达"
              and page.locator('#hotkey-modal .support-row [data-support-direct="https://v.douyin.com/k4eGY_6oqoM/"]').inner_text().strip() == "直达",
              "Item 112：GitHub Star / 抖音行旁都有显眼的「直达」按钮")
        check(page.locator('#hotkey-modal .support-row [data-support-copy="https://github.com/kesvin1/photo-sorter"]').count() == 1
              and page.locator('#hotkey-modal .support-row [data-support-copy="https://v.douyin.com/k4eGY_6oqoM/"]').count() == 1
              and page.locator('#hotkey-modal .support-row [data-support-copy="3900956047"]').count() == 1
              and page.locator('#hotkey-modal .support-row [data-support-direct="3900956047"]').count() == 0,
              "Star / 抖音保留复制按钮，QQ 交流保留一键复制且无直达按钮")
        page.evaluate("""() => {
          window.__openedLinks = [];
          window.__origOpen = window.open;
          window.open = (u) => { window.__openedLinks.push(String(u)); return { closed: false }; };
        }""")
        page.click('#hotkey-modal .support-row [data-support-direct="https://github.com/kesvin1/photo-sorter"]')
        page.click('#hotkey-modal .support-row [data-support-direct="https://v.douyin.com/k4eGY_6oqoM/"]')
        opened_links = page.evaluate("window.__openedLinks")
        page.evaluate("window.open = window.__origOpen")
        check(opened_links == ["https://github.com/kesvin1/photo-sorter",
                               "https://v.douyin.com/k4eGY_6oqoM/"],
              "点击「直达」新窗口打开 GitHub / 抖音链接（实际：%s）" % opened_links)
        page.keyboard.press("Escape")
        wait_state(page, "document.getElementById('hotkey-modal').classList.contains('hidden')")
        check(True, "设置弹窗按 Esc 可关闭")

        print("[3] 投喂图库：路径投喂 + 浏览器上传")
        page.click("#btn-feed")
        page.wait_for_selector("#feed-modal:not(.hidden)", timeout=5000)
        check("📥 投喂进未分类" in page.inner_text("#feed-title")
              and page.locator("#feed-mode-unclassified").get_attribute("aria-selected") == "true"
              and page.locator("#feed-mode-gallery").count() == 1
              and "🗂️ 导入文件夹成图库" in page.inner_text("#feed-mode-gallery"),
              "投喂弹窗默认「📥 投喂进未分类」，并提供「🗂️ 导入文件夹成图库」切换入口")
        check(page.locator("#feed-modal #btn-feed-files").count() == 1
              and page.locator("#feed-modal #btn-feed-folder").count() == 1,
              "投喂弹窗有「选择照片/视频文件…」和「选择整个文件夹…」")
        page.fill("#feed-path-input", str(feed_src))
        page.click("#btn-feed-path")
        page.wait_for_selector("#feed-result:not(.hidden)", timeout=20000)
        wait_state(page, "window.photoSorter.state.counts.total === 7")
        result_text = page.inner_text("#feed-result")
        check("成功存档 2 张" in result_text,
              "路径投喂成功存档 2 张（实际：%s）" % result_text.replace("\n", " ")[:80])
        check("跳过 2 个" in result_text, "非图片/损坏文件如实跳过 2 个")
        check((lib / "未分类" / "投喂1.jpg").exists(), "投喂按原文件名进 未分类/")
        check((lib / "未分类" / "投喂2.png").exists()
              or (lib / "未分类" / "sub" / "投喂2.png").exists(),
              "文件夹内照片也进 未分类/（保留子目录结构）")
        check(abs((lib / "未分类" / "投喂1.jpg").stat().st_mtime
                  - datetime(2026, 4, 1, 10, 0).timestamp()) < 3,
              "投喂保留原 mtime")
        check(page.evaluate("window.photoSorter.state.counts.unclassified") == 5,
              "投喂后未分类计数同步（3 + 2）")
        page.set_input_files("#feed-file-input", str(upload_src))
        wait_state(page, "window.photoSorter.state.counts.total === 8")
        check((lib / "未分类" / "上传照片.jpg").exists(),
              "浏览器上传也按原文件名进 未分类/")
        # 相同内容再次投喂未分类 → SHA-256 去重跳过
        page.set_input_files("#feed-file-input", str(upload_src))
        wait_until(lambda: "重复跳过 1 张" in page.inner_text("#feed-result"), 10,
                   "未分类投喂重复内容按 SHA-256 去重")
        wait_state(page, "window.photoSorter.state.counts.total === 8")
        check(not list((lib / "未分类").glob("上传照片 (*).jpg")),
              "📥 投喂进未分类：重复 SHA-256 内容跳过不生成副本")
        page.click("#feed-close")
        wait_state(page, "document.getElementById('feed-modal').classList.contains('hidden')")

        print("[4] 分类 + 子图库")
        check(page.evaluate(
            "(window.photoSorter.state.counts.categories.find(c => c.folder === '人物') || {}).count") == 2,
            "Item 109：自动发现的「人物」分类已统计目录内 2 张照片")
        page.click("#btn-add-category")
        page.wait_for_selector("#prompt-modal:not(.hidden)", timeout=5000)
        page.fill("#prompt-input", "写真")
        page.click("#prompt-ok")
        wait_state(page,
                   "window.photoSorter.state.counts.categories.some(c => c.name === '写真')")
        check((lib / "人物").is_dir() and (lib / "写真").is_dir(),
              "添加分类时安全创建目录")
        check(page.evaluate("window.photoSorter.state.counts.unclassified") == 6,
              "人物目录已自动归类，新增写真后未分类仍 6 张")
        page.locator('#card-grid .cat-card[data-kind="category"][data-dir="写真"]').click()
        page.wait_for_selector("#view-browse:not(.hidden)", timeout=8000)
        check(not page.locator("#hotkey-slots").is_visible(), "分类文件夹不显示快捷键条")
        browse_pair = page.locator("#view-browse .view-actions .view-action-pair")
        check(browse_pair.count() == 1
              and browse_pair.locator("#btn-browse-sort").count() == 1
              and browse_pair.locator("#btn-add-subalbum:not(.hidden)").count() == 1
              and "▶ 开始分类" in browse_pair.locator("#btn-browse-sort").inner_text()
              and "＋ 添加子图库" in browse_pair.locator("#btn-add-subalbum").inner_text()
              and page.locator("#btn-mobile-create-subalbum").count() == 0,
              "次级图库页头部同位置并排「▶ 开始分类」与「＋ 添加子图库」（无重复创建按钮）")
        bbox1 = browse_pair.locator("#btn-browse-sort").bounding_box()
        bbox2 = browse_pair.locator("#btn-add-subalbum").bounding_box()
        check(bool(bbox1 and bbox2) and abs(bbox1["y"] - bbox2["y"]) < 4
              and 0 < bbox2["x"] - (bbox1["x"] + bbox1["width"]) < 24,
              "次级图库「▶ 开始分类」「＋ 添加子图库」同一行紧邻并排（%s / %s）" % (bbox1, bbox2))
        page.click("#btn-add-subalbum")
        page.wait_for_selector("#prompt-modal:not(.hidden)", timeout=5000)
        page.fill("#prompt-input", "2026-12 套图A")
        page.click("#prompt-ok")
        page.wait_for_function(
            "() => document.querySelectorAll('#browse-dirs .cat-card').length === 1", timeout=10000)
        check((lib / "写真" / "2026-12 套图A").is_dir(), "子图库目录已创建")
        page.click("#browse-back")
        page.wait_for_selector("#view-cards:not(.hidden)", timeout=5000)

        # Item 116：图库卡片封面默认取（含子图库）最新一张 + 不可拖拽 + 右键设为封面持久化
        page.wait_for_selector(
            '#card-grid .cat-card[data-kind="category"][data-dir="人物"] .preview-tile img',
            timeout=10000)
        cover_state = page.evaluate(
            "() => { const c = (window.photoSorter.state.counts.categories || [])"
            ".find(x => x.folder === '人物');"
            " return c && c.cover ? {rel: c.cover.rel, manual: !!c.cover.manual,"
            " source: c.cover.source, id: c.cover.id} : null; }")
        check(bool(cover_state) and cover_state["rel"] == "人物/2026/聚会.jpg"
              and cover_state["source"] == "latest" and cover_state["manual"] is False,
              "图库默认封面取含子图库内最新一张：人物 → 人物/2026/聚会.jpg（实际：%s）" % cover_state)
        cover_dom = page.evaluate(
            "() => { const card = document.querySelector("
            "'#card-grid .cat-card[data-kind=\"category\"][data-dir=\"人物\"]');"
            " const img = card && card.querySelector('.preview-tile img'); if (!img) return null;"
            " const cs = getComputedStyle(img);"
            " return {attr: img.getAttribute('draggable'), prop: img.draggable,"
            " pe: cs.pointerEvents, drag: cs.webkitUserDrag || cs.getPropertyValue('-webkit-user-drag'),"
            " src: img.getAttribute('src') || ''}; }")
        check(bool(cover_dom) and cover_dom["attr"] == "false" and cover_dom["prop"] is False
              and cover_dom["pe"] == "none" and str(cover_dom["drag"]).lower() == "none"
              and str(cover_state["id"]) in cover_dom["src"],
              "图库封面图 draggable=false / pointer-events:none / -webkit-user-drag:none，首图为最新封面（%s）"
              % cover_dom)
        # 进入人物图库，右键单张照片「🖼️ 设为封面」
        page.click('#card-grid .cat-card[data-kind="category"][data-dir="人物"]')
        page.wait_for_selector("#view-browse:not(.hidden)", timeout=8000)
        page.wait_for_selector("#browse-photos .photo-card", timeout=8000)
        photo_cards = page.locator("#browse-photos .photo-card")
        pick_card = None
        for idx in range(photo_cards.count()):
            pcard = photo_cards.nth(idx)
            if "合影" in (pcard.inner_text() or ""):
                pick_card = pcard
                break
        if pick_card is None:
            pick_card = photo_cards.first
        pick_card.click(button="right")
        page.wait_for_selector("#photo-ctx-menu:not(.hidden)", timeout=5000)
        cover_menu_btn = page.locator('#photo-ctx-menu button[data-action="cover"]')
        check(cover_menu_btn.is_visible() and "设为封面" in cover_menu_btn.inner_text(),
              "图库内右键单张照片出现「🖼️ 设为封面」")
        cover_menu_btn.click()
        wait_state(
            page,
            "(() => { const c = (window.photoSorter.state.counts.categories || [])"
            ".find(x => x.folder === '人物');"
            " return !!(c && c.cover && c.cover.manual && c.cover.rel === '人物/合影.jpg'); })()")
        cover_after = page.evaluate(
            "() => { const c = (window.photoSorter.state.counts.categories || [])"
            ".find(x => x.folder === '人物');"
            " return c && c.cover ? {rel: c.cover.rel, manual: !!c.cover.manual, id: c.cover.id} : null; }")
        disk_covers = json.loads(
            paths.config_file(home).read_text(encoding="utf-8")).get("category_covers", {})
        check(bool(cover_after) and cover_after["manual"] is True
              and cover_after["rel"] == "人物/合影.jpg"
              and any((book or {}).get("人物") == "人物/合影.jpg"
                      for book in disk_covers.values()),
              "右键设为封面持久化到 config.json 并立即更新 state（%s）" % cover_after)
        page.click("#browse-back")
        page.wait_for_selector("#view-cards:not(.hidden)", timeout=8000)
        page.wait_for_function(
            "() => { const card = document.querySelector("
            "'#card-grid .cat-card[data-kind=\"category\"][data-dir=\"人物\"]');"
            " const img = card && card.querySelector('.preview-tile img');"
            " return !!(img && (img.getAttribute('src') || '').includes('%s')); }"
            % cover_after["id"], timeout=10000)
        check(True, "设为封面后主画布人物卡片封面立即切换为所选照片")
        # 刷新页面后仍保留人工指定封面
        page.reload(wait_until="load")
        page.wait_for_function(
            "window.photoSorter && window.photoSorter.state"
            " && window.photoSorter.view === 'cards'", timeout=20000)
        page.wait_for_selector(
            '#card-grid .cat-card[data-kind="category"][data-dir="人物"] .preview-tile img',
            timeout=10000)
        persisted_cover = page.evaluate(
            "() => { const card = document.querySelector("
            "'#card-grid .cat-card[data-kind=\"category\"][data-dir=\"人物\"]');"
            " const img = card && card.querySelector('.preview-tile img');"
            " const c = (window.photoSorter.state.counts.categories || [])"
            ".find(x => x.folder === '人物');"
            " return {src: img ? (img.getAttribute('src') || '') : '',"
            " rel: c && c.cover ? c.cover.rel : '',"
            " manual: !!(c && c.cover && c.cover.manual)}; }")
        check(persisted_cover["rel"] == "人物/合影.jpg" and persisted_cover["manual"] is True
              and str(cover_after["id"]) in persisted_cover["src"],
              "刷新页面后右键设定的封面仍保留并生效（%s）" % persisted_cover)

        print("[5] 开始分类「⌨️ 绑定快捷键」独立弹窗：平铺/面包屑/动作/子图库/__action:favorite 持久化")
        page.click("#btn-start-classify")
        page.wait_for_selector("#view-sort:not(.hidden)", timeout=8000)
        wait_state(page, "window.photoSorter.view === 'sort' && window.photoSorter.sort")
        check(page.locator("#btn-sort-bind-hotkeys").is_visible()
              and "⌨️ 绑定快捷键" in page.inner_text("#btn-sort-bind-hotkeys"),
              "开始分类顶栏常显「⌨️ 绑定快捷键」按钮")
        page.click("#btn-sort-bind-hotkeys")
        page.wait_for_selector("#hotkey-bind-modal:not(.hidden)", timeout=8000)
        check(page.locator("#hotkey-modal").is_hidden(),
              "绑定快捷键打开独立弹窗 #hotkey-bind-modal，不混入 ⚙ 设置")
        page.wait_for_function(
            "() => document.querySelectorAll('#hotkey-rows .hk-row').length === 2", timeout=8000)
        check(page.locator("#hotkey-rows input").count() == 0,
              "绑定区没有填表输入框（平铺卡片点选+按键）")
        check(page.locator('#hotkey-rows .hk-row[data-folder="写真/2026-12 套图A"]').count() == 0,
              "子图库不在一级平铺里，需点「子图库 N」进入")
        toggle = page.locator('#hotkey-rows .hk-row[data-folder="写真"] .hk-toggle')
        check(toggle.count() == 1 and "子图库 1" in toggle.inner_text(),
              "有子图库的分类卡片带「子图库 1」入口")
        # Item 115：系统库/跳过动作卡片置顶 4 张（未分类 / 收藏夹 / 回收站 / 跳过）
        act_text = page.inner_text("#hotkey-actions")
        check(page.locator('#hotkey-actions .hk-row[data-kind="action"]').count() == 4
              and page.locator('#hotkey-actions .hk-row[data-folder="__action:unclassified"]').count() == 1
              and page.locator('#hotkey-actions .hk-row[data-folder="__action:favorite"]').count() == 1
              and page.locator('#hotkey-actions .hk-row[data-folder="__action:trash"]').count() == 1
              and page.locator('#hotkey-actions .hk-row[data-folder="__action:skip"]').count() == 1
              and all(k in act_text for k in ("未分类", "收藏夹", "回收站", "跳过")),
              "动作卡片置顶 4 张（未分类 / 收藏夹 / 回收站 / 跳过）")
        act_trash = page.locator('#hotkey-actions .hk-row[data-folder="__action:trash"]')
        act_trash.click()
        page.keyboard.press("8")
        wait_state(page,
                   "document.querySelector('#hotkey-actions .hk-row[data-folder=\"__action:trash\"]')"
                   ".dataset.hotkey === '8'")
        check(act_trash.locator(".hk-badge").inner_text() == "8",
              "动作卡片「删除」可点选后直接按 8 绑定")
        act_fav = page.locator('#hotkey-actions .hk-row[data-folder="__action:favorite"]')
        act_fav.click()
        page.keyboard.press("0")
        wait_state(page,
                   "document.querySelector('#hotkey-actions .hk-row[data-folder=\"__action:favorite\"]')"
                   ".dataset.hotkey === '0'")
        check(act_fav.locator(".hk-badge").inner_text() == "0",
              "动作卡片「⭐ 复制到收藏夹」(__action:favorite) 绑定 0")
        # Item 115：跳过动作卡片也绑定一个键（9），用于后续分拣页跳过/断点续分验证
        act_skip = page.locator('#hotkey-actions .hk-row[data-folder="__action:skip"]')
        act_skip.click()
        page.keyboard.press("9")
        wait_state(page,
                   "document.querySelector('#hotkey-actions .hk-row[data-folder=\"__action:skip\"]')"
                   ".dataset.hotkey === '9'")
        check(act_skip.locator(".hk-badge").inner_text() == "9",
              "动作卡片「跳过」(__action:skip) 绑定 9")
        # 分类快捷键 1 / 2 + 冲突
        # Item 109：自动发现的「人物」不抢绑快捷键（空），手动新增的「写真」自动拿到下一个空闲键 1
        row1 = page.locator('#hotkey-rows .hk-row[data-folder="人物"]')
        row2 = page.locator('#hotkey-rows .hk-row[data-folder="写真"]')
        check((row1.get_attribute("data-hotkey") or "") == ""
              and (row2.get_attribute("data-hotkey") or "") == "1",
              "自动发现的「人物」默认未绑定快捷键，新增「写真」自动分配空闲键 1")
        row2.click()
        check("已选中" in page.inner_text("#hk-brief"), "点选卡片后提示直接按键盘绑定")
        page.keyboard.press("2")
        wait_state(page,
                   "document.querySelector('#hotkey-rows .hk-row[data-folder=\"写真\"]')"
                   ".dataset.hotkey === '2'")
        check(row2.locator(".hk-badge").inner_text() == "2"
              and row2.locator(".hk-unbind").count() == 1,
              "写真改绑 2，并出现「删除快捷键」")
        row1 = page.locator('#hotkey-rows .hk-row[data-folder="人物"]')
        row1.click()
        page.keyboard.press("1")
        wait_state(page,
                   "document.querySelector('#hotkey-rows .hk-row[data-folder=\"人物\"]')"
                   ".dataset.hotkey === '1'")
        check(row1.locator(".hk-badge").inner_text() == "1",
              "人物绑定 1")
        page.keyboard.press("2")
        page.wait_for_function(
            "() => document.getElementById('hotkey-error').textContent.includes('占用')",
            timeout=4000)
        check(row2.locator(".hk-badge").inner_text() == "2",
              "重复快捷键被拦截且不覆盖原绑定")
        # 进入子图库分组（面包屑），绑定子图库 Ctrl+9
        page.locator('#hotkey-rows .hk-row[data-folder="写真"] .hk-toggle').click()
        page.wait_for_selector('#hotkey-rows .hk-row[data-folder="写真/2026-12 套图A"]',
                               timeout=5000)
        check(page.locator("#hk-breadcrumb .hk-crumb").count() == 2
              and "写真" in page.inner_text("#hk-breadcrumb"),
              "进入子图库分组后顶部变成面包屑")
        check(page.locator("#hotkey-rows .hk-row").count() == 1,
              "分组内平铺显示该分类下的子图库卡片")
        sub_row = page.locator('#hotkey-rows .hk-row[data-folder="写真/2026-12 套图A"]')
        check(sub_row.locator(".hk-badge").inner_text() == "未绑定",
              "未绑定的子图库显示「未绑定」")
        sub_row.click()
        page.keyboard.press("Control+9")
        wait_state(page,
                   "document.querySelector('#hotkey-rows .hk-row"
                   "[data-folder=\"写真/2026-12 套图A\"]').dataset.hotkey === 'Ctrl+9'")
        check(sub_row.locator(".hk-badge").inner_text() == "Ctrl+9",
              "子图库选中后直接按组合键 Control+9 绑定")
        # 删除快捷键只解绑：文件夹/卡片/绑定都按预期，重新绑回
        sub_row.locator(".hk-unbind").click()
        wait_state(page,
                   "document.querySelector('#hotkey-rows .hk-row"
                   "[data-folder=\"写真/2026-12 套图A\"]').dataset.hotkey === ''")
        check((lib / "写真" / "2026-12 套图A").is_dir(),
              "「删除快捷键」只解绑，子图库文件夹仍在")
        sub_row = page.locator('#hotkey-rows .hk-row[data-folder="写真/2026-12 套图A"]')
        sub_row.click()
        page.keyboard.press("Control+9")
        wait_state(page,
                   "document.querySelector('#hotkey-rows .hk-row"
                   "[data-folder=\"写真/2026-12 套图A\"]').dataset.hotkey === 'Ctrl+9'")
        page.locator('#hk-breadcrumb .hk-crumb[data-path=""]').click()
        page.wait_for_function(
            "() => document.querySelectorAll('#hotkey-rows .hk-row').length === 2", timeout=5000)
        check(page.locator('#hotkey-rows .hk-row[data-folder="写真"] .hk-toggle')
              .inner_text().strip() != "", "面包屑「全部分类」可回到顶层")
        # 保存
        page.click("#hotkey-save")
        wait_state(page, "document.getElementById('hotkey-bind-modal').classList.contains('hidden')")
        wait_state(page, "Array.isArray(window.photoSorter.state.categories) && "
                         "window.photoSorter.state.categories.some(c => c.folder === '__action:trash')")
        st_cats = page.evaluate("window.photoSorter.state.categories")
        by_folder = {c["folder"]: c for c in st_cats}
        check(by_folder["__action:trash"]["hotkey"] == "8"
              and by_folder["__action:favorite"]["hotkey"] == "0"
              and by_folder["__action:skip"]["hotkey"] == "9"
              and "__action:unclassified" not in by_folder,
              "POST /api/categories 保存动作绑定后 /api/state 回显已绑定的删除/收藏/跳过槽位（未绑定的未分类不写入）")
        check(by_folder["人物"]["hotkey"] == "1" and by_folder["写真"]["hotkey"] == "2"
              and by_folder["写真/2026-12 套图A"]["hotkey"] == "Ctrl+9",
              "分类/子图库快捷键一并保存并回显")
        check(len(page.evaluate("window.photoSorter.state.counts.categories")) == 3,
              "动作槽位不计入分类统计（真实分类/子图库 3 个）")
        cfg_on_disk = json.loads(paths.config_file(home).read_text(encoding="utf-8"))
        disk_actions = {c["folder"]: c for c in cfg_on_disk.get("categories", [])
                        if str(c.get("folder") or "").startswith("__action:")}
        check(disk_actions.get("__action:trash", {}).get("hotkey") == "8"
              and disk_actions.get("__action:favorite", {}).get("hotkey") == "0"
              and disk_actions.get("__action:skip", {}).get("hotkey") == "9"
              and all(c.get("enabled") for c in disk_actions.values()),
              "动作槽位持久化 __action:trash / __action:favorite / __action:skip（未绑定的不写入）")
        targets_resp = page.evaluate(
            "async () => (await (await fetch('/api/targets')).json()).targets")
        target_paths = [t.get("path") for t in targets_resp]
        check(target_paths[:4] == ["未分类", "收藏夹", "__action:trash", "__action:skip"]
              and "人物" in target_paths and "写真" in target_paths
              and all(p not in ("虚拟图库", "时间", "来源", "相机", "地点")
                      for p in target_paths),
              "/api/targets 顶部置顶未分类/收藏夹/回收站/跳过，后接自建多级图库（无虚拟条件分类）：%s"
              % target_paths)
        check(page.evaluate("localStorage.getItem('ps_fav_hotkey')") is None,
              "收藏夹动作不再依赖 localStorage ps_fav_hotkey 兜底")
        # 重开绑定弹窗：动作卡片与分类卡片都读回绑定
        page.click("#btn-sort-bind-hotkeys")
        page.wait_for_selector("#hotkey-bind-modal:not(.hidden)", timeout=8000)
        page.wait_for_function(
            "() => document.querySelector('#hotkey-actions .hk-row"
            "[data-folder=\"__action:favorite\"]').dataset.hotkey === '0'", timeout=8000)
        check(page.locator('#hotkey-actions .hk-row[data-folder="__action:trash"] .hk-badge')
              .inner_text() == "8"
              and page.locator('#hotkey-actions .hk-row[data-folder="__action:favorite"] .hk-badge')
              .inner_text() == "0"
              and page.locator('#hotkey-actions .hk-row[data-folder="__action:skip"] .hk-badge')
              .inner_text() == "9"
              and page.locator('#hotkey-actions .hk-row[data-folder="__action:unclassified"]').count() == 1,
              "重开绑定弹窗动作卡片仍显示删除 8 / 收藏 0 / 跳过 9，并保留未分类置顶卡片")
        check(page.locator('#hotkey-rows .hk-row[data-folder="人物"] .hk-badge')
              .inner_text() == "1", "重开绑定弹窗分类卡片仍显示已绑定 1")
        page.click("#hotkey-bind-cancel")
        wait_state(page, "document.getElementById('hotkey-bind-modal').classList.contains('hidden')")
        page.click("#sort-back")
        page.wait_for_selector("#view-cards:not(.hidden)", timeout=8000)

        print("[6] 未分类网格：多选批量分类 + 单张预览分类 + 撤回")
        page.click('#card-grid .cat-card[data-kind="unclassified"]')
        page.wait_for_selector("#view-unclassified:not(.hidden)", timeout=8000)
        wait_state(page, "window.photoSorter.unclassified && "
                         "window.photoSorter.unclassified.items.length === 6")
        page.click("#btn-multiselect")
        wait_state(page, "window.photoSorter.multi === true")
        cards = page.locator("#unclassified-grid .photo-card")
        cards.nth(0).click()
        cards.nth(1).click()
        check(page.evaluate("window.photoSorter.selection.length") == 2,
              "未分类网格开启多选后可勾选 2 张照片")
        # Item 116：多选模式下左键框选与点击统一累加 toggle（保留其他工具并行实现）
        card_a_id = cards.nth(0).get_attribute("data-id")
        card_b_id = cards.nth(1).get_attribute("data-id")

        def marquee_over(locator):
            box = locator.bounding_box()
            if not box:
                raise AssertionError("marquee target card has no bounding box")
            x1 = box["x"] + 3
            y1 = box["y"] + 3
            x2 = box["x"] + box["width"] - 3
            y2 = box["y"] + box["height"] - 3
            page.mouse.move(x1, y1)
            page.mouse.down()
            page.mouse.move(x2, y2, steps=4)
            page.mouse.up()

        page.click("#btn-multiselect")
        wait_state(page, "window.photoSorter.multi === false")
        page.click("#btn-multiselect")
        wait_state(page, "window.photoSorter.multi === true")
        cards = page.locator("#unclassified-grid .photo-card")
        cards.nth(0).click()
        wait_state(page, "window.photoSorter.selection.length === 1")
        marquee_over(cards.nth(1))
        wait_state(page, "window.photoSorter.selection.length === 2")
        sel_ab = page.evaluate("Array.from(window.photoSorter.selection)")
        check(("photo:" + card_a_id) in sel_ab and ("photo:" + card_b_id) in sel_ab
              and cards.nth(0).evaluate("el => el.classList.contains('is-selected')")
              and cards.nth(1).evaluate("el => el.classList.contains('is-selected')"),
              "多选模式：先选中 A 再框选 B（不含 A）→ A+B 都保留")
        marquee_over(cards.nth(0))
        wait_state(page, "window.photoSorter.selection.length === 1")
        sel_b = page.evaluate("Array.from(window.photoSorter.selection)")
        check(("photo:" + card_b_id) in sel_b and ("photo:" + card_a_id) not in sel_b
              and not cards.nth(0).evaluate("el => el.classList.contains('is-selected')")
              and cards.nth(1).evaluate("el => el.classList.contains('is-selected')"),
              "多选模式：再框选 A → A 被取消选中、B 仍保留（toggle 叠加）")
        # 复位多选态与选中，继续原流程的双选断言
        page.click("#btn-multiselect")
        wait_state(page, "window.photoSorter.multi === false")
        page.click("#btn-multiselect")
        wait_state(page, "window.photoSorter.multi === true")
        cards = page.locator("#unclassified-grid .photo-card")
        cards.nth(0).click()
        cards.nth(1).click()
        check(page.evaluate("window.photoSorter.selection.length") == 2,
              "未分类网格开启多选后可勾选 2 张照片")
        page.click("#btn-classify-selected")
        page.wait_for_selector("#classify-modal:not(.hidden)", timeout=8000)
        multi_modal_text = page.inner_text("#classify-modal")
        check(page.inner_text("#classify-modal h3") == "批量归类（共 2 张）"
              and "批量归类（共 2 张）" in multi_modal_text,
              "桌面多选 2 张打开归类弹层标题为「批量归类（共 2 张）」（实际：%s）"
              % page.inner_text("#classify-modal h3"))
        check(page.locator('#classify-grid .classify-choice[data-target="人物"]').count() == 1,
              "批量分类弹窗列出真实分类目标")
        choice_targets = page.evaluate(
            "Array.from(document.querySelectorAll('#classify-grid .classify-choice'))"
            ".map(b => b.dataset.target || '')")
        check(choice_targets[:4] == ["未分类", "收藏夹", "__action:trash", "__action:skip"]
              and "人物" in choice_targets
              and all(p not in ("虚拟图库", "时间", "来源", "相机", "地点")
                      for p in choice_targets)
              and page.locator('#classify-grid .classify-choice.is-system').count() == 4,
              "分类选择弹窗置顶展示未分类/收藏夹/回收站/跳过（系统库样式），下面接自建图库：%s"
              % choice_targets)
        # Item 116：桌面分类弹层单层左右拆分下钻（左直接归类，右 › 原地换下一级）
        check(page.locator('#classify-grid .classify-drill[data-drill="写真"]').count() == 1
              and page.locator('#classify-grid .classify-choice[data-target="写真/2026-12 套图A"]').count() == 0,
              "桌面分类弹层：单层展示一级图库，有子图库的写真右侧显示 › 展开按钮")
        page.click('#classify-grid .classify-drill[data-drill="写真"]')
        page.wait_for_selector('#classify-grid .classify-choice[data-target="写真/2026-12 套图A"]', timeout=5000)
        check("返回上一级" in page.inner_text("#classify-up")
              and page.locator('#classify-grid .classify-choice[data-target="人物"]').count() == 0,
              "桌面分类弹层：点 › 原地替换为写真下一级子图库列表，顶部带「← 返回上一级」")
        page.click("#classify-up")
        page.wait_for_selector('#classify-grid .classify-choice[data-target="人物"]', timeout=5000)
        check(page.locator('#classify-grid .classify-choice[data-target="写真/2026-12 套图A"]').count() == 0,
              "桌面分类弹层：「← 返回上一级」回到一级图库列表")
        page.click('#classify-grid .classify-choice[data-target="人物"]')
        wait_state(page, "window.photoSorter.state.counts.unclassified === 4")
        check(page.evaluate(
            "(window.photoSorter.state.counts.categories.find(c => c.folder === '人物') || {}).count") == 4,
              "多选批量分类把 2 张移入「人物」（该分类共 4 张）")
        if page.evaluate("window.photoSorter.multi"):
            page.click("#btn-multiselect")
            wait_state(page, "window.photoSorter.multi === false")
        page.keyboard.press("Backspace")
        wait_state(page, "window.photoSorter.state.counts.unclassified === 6")
        check(True, "Backspace 一次撤回整批分类")
        # 单张预览分类 + 撤回
        page.locator("#unclassified-grid .photo-card").first.click()
        page.wait_for_selector("#preview-modal:not(.hidden)", timeout=8000)
        # Item 116：桌面大图预览滚轮放大 / 左键拖动平移 / 右键取消放大
        page.wait_for_selector("#preview-img:not(.hidden)", timeout=8000)
        page.wait_for_function(
            "() => { const img = document.getElementById('preview-img');"
            " return !!(img && img.getAttribute('src') && img.offsetWidth > 0); }",
            timeout=8000)
        zoom_stage_box = page.locator("#preview-modal .preview-stage").bounding_box()
        zx = zoom_stage_box["x"] + zoom_stage_box["width"] / 2.0
        zy = zoom_stage_box["y"] + zoom_stage_box["height"] / 2.0
        page.mouse.move(zx, zy)
        page.mouse.wheel(0, -420)
        wait_state(page,
                   "Number(document.getElementById('preview-img').dataset.zoomScale || '1') > 1")
        pv_scale = page.evaluate(
            "Number(document.getElementById('preview-img').dataset.zoomScale || '1')")
        check(pv_scale > 1,
              "桌面大图预览：滚轮向上放大后 scale > 1（实际 %.2f）" % pv_scale)
        pv_before = page.evaluate(
            "({x: Number(document.getElementById('preview-img').dataset.zoomX || '0'),"
            " y: Number(document.getElementById('preview-img').dataset.zoomY || '0')})")
        page.mouse.move(zx, zy)
        page.mouse.down()
        page.mouse.move(zx + 70, zy + 45, steps=5)
        page.mouse.up()
        wait_state(
            page,
            "(() => { const img = document.getElementById('preview-img');"
            " return Math.abs(Number(img.dataset.zoomX || '0') - %s) > 1"
            " || Math.abs(Number(img.dataset.zoomY || '0') - %s) > 1; })()"
            % (pv_before["x"], pv_before["y"]))
        pv_after = page.evaluate(
            "({x: Number(document.getElementById('preview-img').dataset.zoomX || '0'),"
            " y: Number(document.getElementById('preview-img').dataset.zoomY || '0'),"
            " scale: Number(document.getElementById('preview-img').dataset.zoomScale || '1')})")
        check(pv_after["scale"] > 1
              and (abs(pv_after["x"] - pv_before["x"]) > 1
                   or abs(pv_after["y"] - pv_before["y"]) > 1),
              "桌面大图预览：放大后左键拖动平移偏移量变化（%s -> %s）"
              % (pv_before, pv_after))
        page.mouse.click(zx, zy, button="right")
        wait_state(page,
                   "document.getElementById('preview-img').dataset.zoomScale === '1'")
        pv_reset = page.evaluate(
            "({scale: Number(document.getElementById('preview-img').dataset.zoomScale),"
            " x: Number(document.getElementById('preview-img').dataset.zoomX),"
            " y: Number(document.getElementById('preview-img').dataset.zoomY),"
            " transform: getComputedStyle(document.getElementById('preview-img')).transform})")
        check(pv_reset["scale"] == 1 and abs(pv_reset["x"]) < 0.01
              and abs(pv_reset["y"]) < 0.01,
              "桌面大图预览：右键一次直接取消放大恢复 1x 原位（%s）" % pv_reset)
        pv_cm_1x = page.evaluate(
            "() => { const ev = new MouseEvent('contextmenu', {bubbles: true, cancelable: true});"
            " return document.getElementById('preview-img').dispatchEvent(ev); }")
        check(pv_cm_1x is True, "桌面大图预览：未放大 1x 时右键保持原上下文菜单（不拦截）")
        # Item 116：桌面大图底栏「💾 另存为」与「📂 打开所在位置」
        preview_photo = page.evaluate(
            "window.photoSorter.preview.items[window.photoSorter.preview.cursor]")
        reveal_bodies = []

        def on_reveal_route(route):
            try:
                reveal_bodies.append(json.loads(route.request.post_data or "{}"))
            except Exception:                               # noqa: BLE001
                reveal_bodies.append({})
            route.fulfill(status=200, content_type="application/json",
                          body=json.dumps({"ok": True, "name": preview_photo["name"],
                                           "rel": preview_photo["rel"]}))

        page.route("**/api/photo/reveal", on_reveal_route)
        check(page.locator("#preview-save-as").is_visible()
              and "另存为" in page.inner_text("#preview-save-as")
              and page.locator("#preview-reveal").is_visible()
              and "打开所在位置" in page.inner_text("#preview-reveal"),
              "桌面大图预览底栏显示「💾 另存为」与「📂 打开所在位置」")
        page.click("#preview-reveal")
        wait_until(lambda: len(reveal_bodies) >= 1, 6, "点击打开所在位置调用 /api/photo/reveal")
        check(bool(reveal_bodies) and reveal_bodies[-1].get("id") == preview_photo["id"],
              "「打开所在位置」携带当前原图 id 调用本机 reveal 接口（%s）" % reveal_bodies[-1:])
        with page.expect_download(timeout=8000) as save_dl_info:
            page.click("#preview-save-as")
        save_dl = save_dl_info.value
        check("download=1" in save_dl.url
              and ("id=" + preview_photo["id"]) in save_dl.url
              and save_dl.suggested_filename == preview_photo["name"],
              "「另存为」点击触发标准附件下载另存（%s / %s）"
              % (save_dl.url.split("/api/")[-1], save_dl.suggested_filename))
        page.evaluate("() => document.documentElement.classList.add('ps-readonly')")
        check(page.locator("#preview-save-as").is_hidden()
              and page.locator("#preview-reveal").is_hidden(),
              "只读远程端（html.ps-readonly）隐藏另存为/打开所在位置")
        page.evaluate("() => document.documentElement.classList.remove('ps-readonly')")
        page.unroute("**/api/photo/reveal", on_reveal_route)
        page.click("#preview-classify")
        page.wait_for_selector("#classify-modal:not(.hidden)", timeout=8000)
        single_modal_text = page.inner_text("#classify-modal")
        check(page.inner_text("#classify-modal h3") == "归类到"
              and "分类当前照片" in single_modal_text
              and "批量" not in single_modal_text,
              "桌面单张打开归类弹层标题为「归类到」/「分类当前照片」，不含「批量」（实际：%s）"
              % page.inner_text("#classify-modal h3"))
        page.click('#classify-grid .classify-choice[data-target="人物"]')
        wait_state(page, "window.photoSorter.state.counts.unclassified === 5")
        check(True, "预览弹窗单张分类成功")
        page.keyboard.press("Backspace")
        wait_state(page, "window.photoSorter.state.counts.unclassified === 6")
        check(True, "预览弹窗 Backspace 撤回单张分类")
        if page.locator("#preview-modal:not(.hidden)").count():
            page.click("#preview-close")
            wait_state(page,
                       "document.getElementById('preview-modal').classList.contains('hidden')")

        # 桌面分类弹层：点左侧有子图库的「写真」直接归类到该级，不被迫下钻
        page.locator("#unclassified-grid .photo-card").first.click()
        page.wait_for_selector("#preview-modal:not(.hidden)", timeout=8000)
        page.click("#preview-classify")
        page.wait_for_selector("#classify-modal:not(.hidden)", timeout=8000)
        page.click('#classify-grid .classify-choice[data-target="写真"]')
        wait_state(page, "window.photoSorter.state.counts.unclassified === 5")
        wait_state(page, "(window.photoSorter.state.counts.categories.find(c => c.folder === '写真') || {}).count === 1")
        check(True, "桌面分类弹层：点左侧有子图库的写真直接归类到写真（无需进子级）")
        page.keyboard.press("Backspace")
        wait_state(page, "window.photoSorter.state.counts.unclassified === 6")
        if page.locator("#preview-modal:not(.hidden)").count():
            page.click("#preview-close")
            wait_state(page, "document.getElementById('preview-modal').classList.contains('hidden')")

        # 桌面右键照片分类目标菜单：单层左右拆分下钻
        page.locator("#unclassified-grid .photo-card").first.click(button="right")
        page.wait_for_selector("#photo-ctx-menu:not(.hidden)", timeout=5000)
        page.click('#photo-ctx-menu button[data-action="classify"]')
        page.wait_for_selector(".ctx-submenu .ctx-target", timeout=8000)
        check(page.locator(".ctx-submenu").count() == 1
              and page.locator('.ctx-submenu .ctx-drill[data-drill="写真"]').count() == 1
              and page.locator('.ctx-submenu .ctx-target[data-target="写真/2026-12 套图A"]').count() == 0
              and page.locator('.ctx-submenu .ctx-target[data-target="人物"]').count() == 1,
              "桌面右键分类菜单：单层拆分（一级行左区主按钮 + 有子图库的写真右侧 ›），不缩进套娃")
        page.click('.ctx-submenu .ctx-drill[data-drill="写真"]')
        page.wait_for_selector('.ctx-submenu .ctx-target[data-target="写真/2026-12 套图A"]', timeout=5000)
        check(page.locator(".ctx-submenu").count() == 1
              and "返回上一级" in page.inner_text(".ctx-submenu .ctx-back")
              and page.locator('.ctx-submenu .ctx-target[data-target="人物"]').count() == 0,
              "桌面右键分类菜单：点 › 原地替换为写真下一级列表，顶部带「← 返回上一级」，无叠层")
        page.click(".ctx-submenu .ctx-back")
        page.wait_for_selector('.ctx-submenu .ctx-target[data-target="人物"]', timeout=5000)
        check(page.locator('.ctx-submenu .ctx-target[data-target="写真/2026-12 套图A"]').count() == 0
              and page.locator(".ctx-submenu").count() == 1,
              "桌面右键分类菜单：「← 返回上一级」回到一级列表且仍为单层")
        page.mouse.click(4, 4)
        wait_state(page, "document.getElementById('photo-ctx-menu').classList.contains('hidden')")

        # Item 116：电脑端子视图返回按钮为固定悬浮液态玻璃胶囊，滚动后仍在视口内
        wait_state(page, "getComputedStyle(document.getElementById('unclassified-back')).position === 'fixed'")
        back_rect0 = page.evaluate(
            "() => { const el = document.getElementById('unclassified-back');"
            " const r = el.getBoundingClientRect();"
            " return {top: r.top, left: r.left, bottom: r.bottom, right: r.right,"
            " vh: window.innerHeight, vw: window.innerWidth, text: el.textContent.trim(),"
            " pos: getComputedStyle(el).position}; }")
        check(back_rect0["pos"] == "fixed"
              and back_rect0["top"] >= 0 and back_rect0["bottom"] <= back_rect0["vh"]
              and back_rect0["left"] >= 0 and back_rect0["right"] <= back_rect0["vw"]
              and "返回" in back_rect0["text"],
              "电脑端子视图返回按钮为悬浮玻璃胶囊且在可视视口内（%s）" % back_rect0)
        scroll_info = page.evaluate(
            "() => new Promise((resolve) => {"
            " const sec = document.getElementById('view-unclassified');"
            " const sp = document.createElement('div');"
            " sp.id = 'ps-smoke-back-spacer'; sp.style.height = '1600px';"
            " sp.style.flex = '0 0 auto'; sec.appendChild(sp);"
            " sec.scrollTop = 500;"
            " requestAnimationFrame(() => {"
            "   const el = document.getElementById('unclassified-back');"
            "   const r = el.getBoundingClientRect();"
            "   resolve({scrollTop: sec.scrollTop, top: r.top, left: r.left,"
            "            bottom: r.bottom, vh: window.innerHeight, vw: window.innerWidth,"
            "            pos: getComputedStyle(el).position});"
            " });"
            "})")
        check(scroll_info["scrollTop"] > 100 and scroll_info["pos"] == "fixed"
              and scroll_info["top"] >= 0 and scroll_info["bottom"] <= scroll_info["vh"]
              and abs(scroll_info["top"] - back_rect0["top"]) < 2
              and abs(scroll_info["left"] - back_rect0["left"]) < 2,
              "电脑端子视图滚动后悬浮返回胶囊仍固定在视口内（%s）" % scroll_info)
        page.evaluate(
            "() => { const sp = document.getElementById('ps-smoke-back-spacer');"
            " if (sp) sp.remove();"
            " const sec = document.getElementById('view-unclassified'); sec.scrollTop = 0; }")

        print("[7] 开始分类：桌面分拣页动作/分类快捷键 + 撤回")
        page.click("#unclassified-back")
        page.wait_for_selector("#view-cards:not(.hidden)", timeout=5000)
        check(page.locator("#unclassified-back").is_hidden(),
              "点击悬浮返回胶囊成功回到主画布，子视图胶囊随视图隐藏")
        wait_state(page, "!document.getElementById('support-float').classList.contains('hidden')")
        check(page.locator("#support-float").is_visible(),
              "返回主画布后右下角「联系与支持作者」浮窗显示")
        page.click("#view-cards .view-actions #btn-start-classify")
        page.wait_for_selector("#view-sort:not(.hidden)", timeout=8000)
        wait_state(page, "window.photoSorter.view === 'sort' && window.photoSorter.sort"
                         " && window.photoSorter.sort.source"
                         " && window.photoSorter.sort.source.kind === 'unclassified'")
        check(page.evaluate("window.photoSorter.sort.source.kind") == "unclassified",
              "主画布头部「▶ 开始分类」分拣「未分类」照片")
        wait_state(page, "document.getElementById('support-float').classList.contains('hidden')")
        check(page.locator("#support-float").is_hidden(),
              "进入开始分类分拣页时联系与支持浮窗自动隐藏")
        wait_state(page, "window.photoSorter.view === 'sort' && window.photoSorter.sort && "
                         "window.photoSorter.sort.items.length === 6")
        check(page.locator("#hotkey-slots").is_visible(), "分拣页显示快捷键条")
        check(page.locator("#filmstrip").is_visible(), "分拣页显示底部胶片条")
        # Item 116：桌面开始分类看图舞台同样支持滚轮缩放 + 左键拖动 + 右键取消放大
        wait_state(page,
                   "document.getElementById('sort-img')"
                   " && !document.getElementById('sort-img').classList.contains('hidden')")
        sort_stage_box = page.locator("#sort-stage").bounding_box()
        sx = sort_stage_box["x"] + sort_stage_box["width"] / 2.0
        sy = sort_stage_box["y"] + sort_stage_box["height"] / 2.0
        page.mouse.move(sx, sy)
        page.mouse.wheel(0, -360)
        wait_state(page,
                   "Number(document.getElementById('sort-img').dataset.zoomScale || '1') > 1")
        sort_scale = page.evaluate(
            "Number(document.getElementById('sort-img').dataset.zoomScale || '1')")
        sort_before = page.evaluate(
            "({x: Number(document.getElementById('sort-img').dataset.zoomX || '0'),"
            " y: Number(document.getElementById('sort-img').dataset.zoomY || '0')})")
        page.mouse.move(sx, sy)
        page.mouse.down()
        page.mouse.move(sx + 65, sy + 40, steps=5)
        page.mouse.up()
        wait_state(
            page,
            "(() => { const img = document.getElementById('sort-img');"
            " return Math.abs(Number(img.dataset.zoomX || '0') - %s) > 1"
            " || Math.abs(Number(img.dataset.zoomY || '0') - %s) > 1; })()"
            % (sort_before["x"], sort_before["y"]))
        sort_after = page.evaluate(
            "({x: Number(document.getElementById('sort-img').dataset.zoomX || '0'),"
            " y: Number(document.getElementById('sort-img').dataset.zoomY || '0')})")
        check(sort_scale > 1
              and (abs(sort_after["x"] - sort_before["x"]) > 1
                   or abs(sort_after["y"] - sort_before["y"]) > 1),
              "桌面开始分类舞台：滚轮放大 + 左键拖动平移生效（scale=%.2f，%s -> %s）"
              % (sort_scale, sort_before, sort_after))
        page.mouse.click(sx, sy, button="right")
        wait_state(page, "document.getElementById('sort-img').dataset.zoomScale === '1'")
        check(page.locator("#prompt-modal:not(.hidden)").count() == 0,
              "桌面开始分类舞台：放大后右键一次取消放大且不弹重命名/右键菜单")
        check(page.locator("#hotkey-slots .slot").count() == 6,
              "快捷键条包含 3 个分类/子图库 + 3 个已绑定动作（删除/⭐收藏/跳过，实际 %d）"
              % page.locator("#hotkey-slots .slot").count())
        check(page.locator('#hotkey-slots .slot-action[data-target="__action:trash"]').count() == 1
              and page.locator('#hotkey-slots .slot-action[data-target="__action:favorite"]').count() == 1
              and page.locator('#hotkey-slots .slot-action[data-target="__action:skip"]').count() == 1,
              "分拣页动作快捷键显示删除/⭐收藏/跳过（Item 115 恢复跳过）")
        # 普通分类键 1
        cur_rel = page.evaluate("window.photoSorter.sort.items[window.photoSorter.sort.cursor].rel")
        cur_name = Path(cur_rel).name
        page.keyboard.press("1")
        wait_until(lambda: (lib / "人物" / cur_name).is_file(), 10,
                   "按 1 把当前照片移入人物")
        check((lib / "人物" / cur_name).is_file() and not (lib / cur_rel).exists(),
              "分拣页按快捷键 1 归类当前照片")
        page.keyboard.press("Backspace")
        wait_state(page, "window.photoSorter.sort && window.photoSorter.sort.items.length === 6")
        wait_until(lambda: (lib / cur_rel).is_file(), 10, "撤回后照片回原处")
        check((lib / cur_rel).is_file(), "Backspace 撤回归类")
        # 动作键 8 = 删除进回收站（可撤回）
        cur_rel = page.evaluate("window.photoSorter.sort.items[window.photoSorter.sort.cursor].rel")
        cur_name = Path(cur_rel).name
        page.keyboard.press("8")
        wait_state(page, "window.photoSorter.state.counts.trash === 1")
        check(not (lib / cur_rel).exists()
              and (lib / ".photo-sorter-trash" / "index.json").is_file(),
              "动作快捷键 8 把当前照片移入内置回收站")
        page.keyboard.press("Backspace")
        wait_state(page, "window.photoSorter.state.counts.trash === 0")
        wait_until(lambda: (lib / cur_rel).is_file(), 10, "撤回删除后照片恢复")
        check((lib / cur_rel).is_file(), "Backspace 撤回动作删除")
        # 已移除的「不分类/跳过」不再有动作槽位；快捷键条也不应出现跳过动作
        for _ in range(6):
            page.keyboard.press("ArrowLeft")
        wait_state(page, "window.photoSorter.sort.cursor === 0", timeout=5000)
        # 动作键 0 = ⭐ 复制到收藏夹（__action:favorite）：触发 /api/favorite 复制副本并前进，原文件保留
        cur_rel = page.evaluate("window.photoSorter.sort.items[window.photoSorter.sort.cursor].rel")
        cur_name = Path(cur_rel).name
        page.keyboard.press("0")
        wait_until(lambda: (lib / "收藏夹" / cur_name).is_file(), 10,
                   "动作快捷键 0 把当前照片复制进收藏夹")
        wait_state(page, "window.photoSorter.state.counts.favorites === 1")
        check((lib / "收藏夹" / cur_name).is_file() and (lib / cur_rel).is_file(),
              "动作快捷键 0（__action:favorite）复制副本进收藏夹，原图保留")
        check(page.evaluate("window.photoSorter.sort.cursor") == 1,
              "收藏动作完成后光标前进到下一张（实际 %s）"
              % page.evaluate("window.photoSorter.sort.cursor"))
        page.keyboard.press("Backspace")
        wait_until(lambda: not (lib / "收藏夹" / cur_name).exists(), 10, "撤回收藏副本")
        wait_state(page, "window.photoSorter.state.counts.favorites === 0")
        check((lib / cur_rel).is_file(), "撤回收藏副本后原图仍在原地")
        # Item 115：动作键 9 = 跳过（只跳下一张，不移动文件、不压撤回栈），并记住断点支持续分/从头开始
        wait_state(page, "window.photoSorter.state.undo_depth === 0")
        cur_rel = page.evaluate("window.photoSorter.sort.items[window.photoSorter.sort.cursor].rel")
        cursor_before = page.evaluate("window.photoSorter.sort.cursor")
        page.keyboard.press("9")
        wait_state(page, "window.photoSorter.sort.cursor > %d" % cursor_before)
        check((lib / cur_rel).is_file()
              and page.evaluate("window.photoSorter.state.undo_depth") == 0,
              "动作键 9（跳过）不移动原文件、不产生撤回记录，仅前进到下一张")
        wait_state(page, "window.photoSorter.state.classify_resume && "
                         "window.photoSorter.state.classify_resume.rel && "
                         "window.photoSorter.state.classify_resume.rel === "
                         "window.photoSorter.sort.items[window.photoSorter.sort.cursor].rel",
                    timeout=8000)
        saved_resume = page.evaluate("window.photoSorter.state.classify_resume.rel")
        cursor_after_skip = page.evaluate("window.photoSorter.sort.cursor")
        page.keyboard.press("Escape")
        page.wait_for_selector("#view-cards:not(.hidden)", timeout=8000)
        page.click("#btn-start-classify")
        page.wait_for_selector("#view-sort:not(.hidden)", timeout=8000)
        wait_state(page, "window.photoSorter.view === 'sort' && window.photoSorter.sort && "
                         "window.photoSorter.sort.resumed === true", timeout=8000)
        resumed_rel = page.evaluate(
            "window.photoSorter.sort.items[window.photoSorter.sort.cursor].rel")
        check(resumed_rel == saved_resume and page.locator("#btn-sort-restart").is_visible(),
              "再次点「开始分类」自动从上次分类断点继续（%s，断点 %s，游标 %s，按钮可见 %s）"
              % (resumed_rel, saved_resume, cursor_after_skip,
                 page.locator("#btn-sort-restart").is_visible()))
        page.click("#btn-sort-restart")
        wait_state(page, "window.photoSorter.sort.cursor === 0 && window.photoSorter.sort.resumed === false")
        wait_state(page, "!(window.photoSorter.state.classify_resume || {}).rel")
        check(page.locator("#btn-sort-restart").is_hidden(),
              "点「⏮ 从头开始」清除断点、回到第一张并隐藏重置入口")
        # 子图库组合键 Control+9
        cur_rel = page.evaluate("window.photoSorter.sort.items[window.photoSorter.sort.cursor].rel")
        cur_name = Path(cur_rel).name
        page.keyboard.press("Control+9")
        wait_until(lambda: (lib / "写真" / "2026-12 套图A" / cur_name).is_file(), 10,
                   "Control+9 归入子图库")
        check((lib / "写真" / "2026-12 套图A" / cur_name).is_file(),
              "分拣页按 Control+9 归入子图库")
        page.keyboard.press("Backspace")
        wait_until(lambda: (lib / cur_rel).is_file(), 10, "撤回子图库归类")
        check((lib / cur_rel).is_file(), "Backspace 撤回子图库归类")
        page.keyboard.press("Escape")
        page.wait_for_selector("#view-cards:not(.hidden)", timeout=8000)

        print("[8] 主题持久化 / 心跳 / 0 JS 错误")
        page.click("#btn-settings")
        page.wait_for_selector("#hotkey-modal:not(.hidden)", timeout=8000)
        page.click('#hotkey-modal [data-theme-mode="dark"]')
        wait_state(page, "document.documentElement.getAttribute('data-theme') === 'dark'")
        page.reload(wait_until="load")
        page.wait_for_function("window.photoSorter && window.photoSorter.state", timeout=20000)
        page.wait_for_selector("#view-cards:not(.hidden)", timeout=10000)
        check(page.evaluate("document.documentElement.getAttribute('data-theme')") == "dark"
              and page.evaluate("localStorage.getItem('ps_theme_mode')") == "dark",
              "刷新页面后深色主题保持（localStorage + 首帧 data-theme）")
        check(page.evaluate("window.photoSorter.state.counts.total") == 8,
              "刷新后图库/分类/照片重新载入正常")
        page.click("#btn-settings")
        page.wait_for_selector("#hotkey-modal:not(.hidden)", timeout=8000)
        page.click('#hotkey-modal [data-theme-mode="auto"]')
        page.click("#hotkey-cancel")
        page.wait_for_timeout(1200)
        check("ok" in (page.locator("#heartbeat").get_attribute("class") or ""),
              "桌面端心跳绿灯")

        print("[8b] 虚拟图库 + 支持与联系作者 + 离线二维码")
        # sponsor_qr.png 静态服务：必须 200 + image/png 且字节与 web/sponsor_qr.png 一致
        with urllib.request.urlopen(url + "sponsor_qr.png", timeout=8) as sp_resp:
            sp_ctype = sp_resp.headers.get("Content-Type", "").split(";")[0].strip().lower()
            sp_body = sp_resp.read()
        check(sp_ctype == "image/png"
              and sp_body == (ROOT / "web" / "sponsor_qr.png").read_bytes(),
              "静态服务返回 sponsor_qr.png 为 image/png 且字节一致")
        # 虚拟图库（Item 110）：四维度 时间/来源/相机/地点，默认进入「时间」（复用原时间线）
        page.click('#card-grid .cat-card[data-kind="vlibrary"]')
        page.wait_for_selector("#view-vlibrary:not(.hidden)", timeout=8000)
        vlib_segs = [t.strip() for t in page.locator(
            '#vlib-segments [data-vlib-facet]').all_inner_texts()]
        check(vlib_segs == ["时间", "来源", "相机", "地点"],
              "虚拟图库四维分段为 时间 / 来源 / 相机 / 地点（实际：%s）" % vlib_segs)
        check(page.locator('#vlib-segments [data-vlib-facet="time"].is-active').count() == 1
              and page.evaluate(
                  "window.photoSorter.vlib && window.photoSorter.vlib.facet === 'time'"),
              "虚拟图库默认进入「时间」维度")
        page.wait_for_selector("#view-timeline:not(.hidden)", timeout=10000)
        page.wait_for_selector("#timeline .photo-card", timeout=10000)
        total_now = page.evaluate("window.photoSorter.state.counts.total")
        check(page.locator("#vlib-facets").is_hidden()
              and page.locator("#vlib-photos").is_hidden()
              and page.locator("#timeline .photo-card").count() == total_now
              and page.locator("#btn-timeline-sort").is_visible(),
              "时间维度显示时间线面板全部 %d 张照片 + 「开始分类」，来源分面网格隐藏" % total_now)
        # 来源 / 相机 / 地点维度仍走真实 /api/meta/facets + /api/meta/photos
        page.click('#vlib-segments [data-vlib-facet="source"]')
        wait_state(page, "window.photoSorter.vlib && window.photoSorter.vlib.facet === 'source'")
        page.wait_for_selector("#vlib-facets .vlib-facet-card", timeout=15000)
        vlib_facets = page.evaluate(
            "Array.from(document.querySelectorAll('#vlib-facets .vlib-facet-card'))"
            ".map(b => ({facet: b.dataset.facet, value: b.dataset.value, "
            "count: b.querySelector('.vlib-facet-count').textContent}))")
        check(bool(vlib_facets)
              and sum(int(x["count"]) for x in vlib_facets) == total_now,
              "虚拟图库来源分面由 /api/meta/facets 返回（%s）"
              % [x["value"] for x in vlib_facets[:3]])
        first_vlib = vlib_facets[0]
        page.locator("#vlib-facets .vlib-facet-card").first.click()
        page.wait_for_selector("#vlib-photos .photo-card", timeout=10000)
        vphotos = page.locator("#vlib-photos .photo-card").count()
        check(vphotos == int(first_vlib["count"]),
              "点选分面调用 /api/meta/photos 返回 %s 张卡片（实际 %d）"
              % (first_vlib["count"], vphotos))
        page.click("#vlib-back")
        wait_state(page, "window.photoSorter.vlib && !window.photoSorter.vlib.value")
        page.click('#vlib-segments [data-vlib-facet="camera"]')
        wait_state(page,
                   "document.querySelector('#vlib-segments [data-vlib-facet=\"camera\"]')"
                   ".classList.contains('is-active')")
        check(page.locator("#vlib-facets .vlib-facet-card").count() >= 1,
              "虚拟图库可切换到相机维度查看分面")
        page.click('#vlib-segments [data-vlib-facet="location"]')
        wait_state(page, "window.photoSorter.vlib && window.photoSorter.vlib.facet === 'location'")
        check(page.locator('#vlib-segments [data-vlib-facet="location"].is-active').count() == 1,
              "虚拟图库可切换到地点维度")
        page.click('#vlib-segments [data-vlib-facet="time"]')
        wait_state(page, "window.photoSorter.vlib && window.photoSorter.vlib.facet === 'time'")
        page.wait_for_selector("#view-timeline:not(.hidden)", timeout=10000)
        page.wait_for_selector("#timeline .photo-card", timeout=10000)
        check(page.locator("#timeline .photo-card").count() == total_now,
              "从来源/相机/地点切回「时间」仍展示全部 %d 张照片" % total_now)
        page.click("#vlib-back")
        wait_state(page, "window.photoSorter.view === 'cards'")
        # Item 112：桌面主页右下角「联系与支持作者」轻量浮窗
        page.wait_for_selector("#support-float:not(.hidden)", timeout=8000)
        float_box = page.evaluate(
            "() => { const el = document.getElementById('support-float');"
            " if (!el) return null; const r = el.getBoundingClientRect();"
            " return {x: r.x, y: r.y, w: r.width, h: r.height,"
            " vw: window.innerWidth, vh: window.innerHeight,"
            " visible: !el.classList.contains('hidden')}; }")
        check(bool(float_box) and float_box["visible"]
              and float_box["w"] > 160 and float_box["h"] > 120
              and float_box["x"] + float_box["w"] > float_box["vw"] * 0.72
              and float_box["y"] + float_box["h"] > float_box["vh"] * 0.62,
              "桌面主页右下角显示玻璃小浮窗（%s）" % float_box)
        float_links = page.evaluate(
            "() => { const gh = document.getElementById('support-float-github');"
            " const dy = document.getElementById('support-float-douyin');"
            " const qq = document.getElementById('support-float-qq');"
            " return { ghHref: gh ? gh.href : '', ghText: gh ? gh.textContent.trim() : '',"
            " ghTarget: gh ? gh.target : '', dyHref: dy ? dy.href : '',"
            " dyText: dy ? dy.textContent.trim() : '', dyTarget: dy ? dy.target : '',"
            " qqText: qq ? qq.textContent.trim() : '' }; }")
        check("github.com/kesvin1/photo-sorter" in float_links["ghHref"]
              and "GitHub" in float_links["ghText"] and float_links["ghTarget"] == "_blank",
              "浮窗有 GitHub Star 直达链接（%s）" % float_links["ghHref"])
        check("v.douyin.com/k4eGY_6oqoM" in float_links["dyHref"]
              and "抖音" in float_links["dyText"] and float_links["dyTarget"] == "_blank",
              "浮窗有抖音主页直达链接（%s）" % float_links["dyHref"])
        check("3900956047" in float_links["qqText"]
              and page.locator('#support-float-copy-qq[data-support-copy="3900956047"]').count() == 1,
              "浮窗展示 QQ 交流 3900956047 与复制按钮")
        check(page.locator('#support-float-copy-github[data-support-copy="https://github.com/kesvin1/photo-sorter"]').count() == 1
              and page.locator('#support-float-copy-douyin[data-support-copy="https://v.douyin.com/k4eGY_6oqoM/"]').count() == 1,
              "浮窗 GitHub Star / 抖音主页均带复制按钮")
        page.click("#support-float-copy-qq")
        page.wait_for_selector("#toast-wrap .toast", timeout=3000)
        float_copy_toast = page.inner_text("#toast-wrap .toast")
        check("3900956047" in float_copy_toast or "已复制" in float_copy_toast,
              "浮窗 QQ 复制按钮出 toast（实际：%s）" % float_copy_toast[:40])
        sponsor_btn_geo = page.evaluate(
            "() => { const box = document.getElementById('support-float').getBoundingClientRect();"
            " const btn = document.getElementById('support-float-sponsor').getBoundingClientRect();"
            " return {inside: btn.left >= box.left && btn.right <= box.right"
            " && btn.top >= box.top && btn.bottom <= box.bottom,"
            " bottomRight: box.right - btn.right < 28 && box.bottom - btn.bottom < 28,"
            " text: document.getElementById('support-float-sponsor').textContent.trim()}; }")
        check(sponsor_btn_geo["inside"] and sponsor_btn_geo["bottomRight"]
              and "支持作者" in sponsor_btn_geo["text"],
              "小浮窗右下角有「☕ 支持作者」按钮（%s）" % sponsor_btn_geo)
        page.click("#support-float-sponsor")
        page.wait_for_selector("#sponsor-modal:not(.hidden)", timeout=6000)
        page.wait_for_function(
            "() => { const img = document.querySelector('#sponsor-modal .sponsor-qr-img');"
            " return !!(img && img.complete && img.naturalWidth > 0); }", timeout=12000)
        float_sponsor = page.evaluate(
            "() => { const img = document.querySelector('#sponsor-modal .sponsor-qr-img');"
            " return {src: img ? img.getAttribute('src') : '', alt: img ? img.alt : '',"
            " nw: img ? img.naturalWidth : 0}; }")
        check(float_sponsor["src"].endswith("sponsor_qr.png")
              and float_sponsor["nw"] == 1216 and float_sponsor["alt"] == "微信赞赏码",
              "小浮窗「支持作者」打开赞赏码弹窗（%s）" % float_sponsor)
        page.click("#sponsor-close")
        wait_state(page, "document.getElementById('sponsor-modal').classList.contains('hidden')")
        page.click("#support-float-close")
        wait_state(page, "document.getElementById('support-float').classList.contains('hidden')"
                         " && Number(localStorage.getItem('ps_author_card_dismissed_at')) > 0")
        ts_after_close = page.evaluate("Number(localStorage.getItem('ps_author_card_dismissed_at'))")
        check(page.locator("#support-float").is_hidden()
              and abs(ts_after_close - page.evaluate("Date.now()")) < 60000,
              "点 × 关闭联系与支持浮窗并写入 localStorage 关闭时间戳")
        # 3 天内刷新：保持隐藏
        page.reload(wait_until="load")
        page.wait_for_function("window.photoSorter && window.photoSorter.state", timeout=20000)
        page.wait_for_selector("#view-cards:not(.hidden)", timeout=10000)
        page.wait_for_timeout(350)
        check(page.locator("#support-float").is_hidden()
              and abs(page.evaluate("Number(localStorage.getItem('ps_author_card_dismissed_at'))")
                      - ts_after_close) < 1000,
              "关闭后 3 天内刷新：作者浮窗不再弹出")
        # 把时间戳调回 3 天前，刷新后重新弹出一次
        page.evaluate(
            "localStorage.setItem('ps_author_card_dismissed_at',"
            " String(Date.now() - 3 * 24 * 60 * 60 * 1000 - 60000))")
        page.reload(wait_until="load")
        page.wait_for_function("window.photoSorter && window.photoSorter.state", timeout=20000)
        page.wait_for_selector("#view-cards:not(.hidden)", timeout=10000)
        page.wait_for_selector("#support-float:not(.hidden)", timeout=8000)
        check(page.locator("#support-float").is_visible(),
              "关闭满 3 天后刷新：作者浮窗重新弹出一次")
        # 设置里的支持与联系作者 + 离线二维码
        page.click("#btn-settings")
        page.wait_for_selector("#hotkey-modal:not(.hidden)", timeout=8000)
        st_titles = page.locator("#hotkey-modal .settings-group-title").all_inner_texts()
        check("支持与联系作者" in st_titles and st_titles[-1] == "支持与联系作者",
              "桌面设置弹窗底部有「支持与联系作者」分组")
        check(page.locator("#hotkey-modal .support-row").count() == 4
              and page.locator('#hotkey-modal .support-row[data-support-sponsor]').count() == 1,
              "支持与联系作者含 Star / 抖音 / QQ / 支持作者四行")
        check(page.locator('#hotkey-modal .support-row [data-support-copy="https://github.com/kesvin1/photo-sorter"]').count() == 1
              and page.locator('#hotkey-modal .support-row [data-support-copy="https://v.douyin.com/k4eGY_6oqoM/"]').count() == 1
              and page.locator('#hotkey-modal .support-row [data-support-copy="3900956047"]').count() == 1,
              "Star / 抖音 / QQ 链接与 QQ 号正确")
        page.locator('#hotkey-modal .support-row [data-support-copy="3900956047"]').click()
        page.wait_for_selector("#toast-wrap .toast", timeout=3000)
        copy_toast = page.inner_text("#toast-wrap .toast")
        check("3900956047" in copy_toast or "已复制" in copy_toast,
              "支持作者复制按钮出 toast（实际：%s）" % copy_toast[:40])
        # 支持作者弹层：真实显示 web/sponsor_qr.png（无姓名赞赏码），占位卡在加载成功后移除
        page.locator('#hotkey-modal .support-row[data-support-sponsor]').click()
        page.wait_for_selector("#sponsor-modal:not(.hidden)", timeout=6000)
        page.wait_for_function(
            "() => { const img = document.querySelector('#sponsor-modal .sponsor-qr-img');"
            " return !!(img && img.complete && img.naturalWidth > 0); }", timeout=12000)
        sponsor_state = page.evaluate(
            "() => { const img = document.querySelector('#sponsor-modal .sponsor-qr-img');"
            " return {src: img ? img.getAttribute('src') : '', nw: img ? img.naturalWidth : 0,"
            " alt: img ? img.alt : '', rw: img ? Math.round(img.getBoundingClientRect().width) : 0,"
            " ph: !!document.querySelector('#sponsor-modal .sponsor-placeholder')}; }")
        check(sponsor_state["src"].endswith("sponsor_qr.png")
              and sponsor_state["nw"] == 1216 and sponsor_state["alt"] == "微信赞赏码"
              and 0 < sponsor_state["rw"] <= 240 and not sponsor_state["ph"],
              "桌面支持作者弹层显示 sponsor_qr.png（alt=微信赞赏码，自然宽 %s，渲染宽 %s）"
              % (sponsor_state["nw"], sponsor_state["rw"]))
        page.click("#sponsor-close")
        wait_state(page, "document.getElementById('sponsor-modal').classList.contains('hidden')")
        check(page.locator('#hotkey-modal [data-open-qr]').count() == 0,
              "Item 112：⚙ 设置里不再有下载手机版/扫码安装入口（已收口进手机连接）")
        page.click("#hotkey-cancel")
        wait_state(page, "document.getElementById('hotkey-modal').classList.contains('hidden')")

        print("[8b] Item 115/116 桌面端：拖拽直投目标图库/当前文件夹 + 重命名 + 具体信息")
        drop1 = tmp / "拖拽导入.png"
        make_photo(drop1, (33, 150, 210), datetime(2026, 6, 1, 8, 30), fmt="PNG")
        drop1_b64 = base64.b64encode(drop1.read_bytes()).decode("ascii")

        def _dispatch_drop(selector, name, b64):
            return page.evaluate("""(args) => {
              const bin = atob(args.b64);
              const bytes = new Uint8Array(bin.length);
              for (let i = 0; i < bin.length; i += 1) bytes[i] = bin.charCodeAt(i);
              const dt = new DataTransfer();
              dt.items.add(new File([bytes], args.name, { type: 'image/png' }));
              const el = document.querySelector(args.selector);
              if (!el) return 'no-element';
              const mk = (type) => new DragEvent(type, {
                bubbles: true, cancelable: true, dataTransfer: dt,
              });
              el.dispatchEvent(mk('dragenter'));
              el.dispatchEvent(mk('dragover'));
              el.dispatchEvent(mk('drop'));
              return 'ok';
            }""", {"selector": selector, "name": name, "b64": b64})

        check(_dispatch_drop('#card-grid .cat-card[data-kind="category"][data-dir="人物"]',
                             "拖拽导入.png", drop1_b64) == "ok",
              "向主画布「人物」图库卡派发拖拽事件")
        wait_until(lambda: (lib / "人物" / "拖拽导入.png").is_file(), 12,
                   "拖拽文件直投到目标图库卡片")
        wait_state(page, "window.photoSorter.state.categories && "
                         "window.photoSorter.state.counts.total >= 6", timeout=8000)
        check((lib / "人物" / "拖拽导入.png").is_file(),
              "拖拽到「人物」卡片：文件落盘到该图库目录（不再只能投喂到未分类）")
        # 相同内容再次拖入 → SHA-256 严格去重，不生成副本
        _dispatch_drop('#card-grid .cat-card[data-kind="category"][data-dir="人物"]',
                       "另一个名字.png", drop1_b64)
        wait_state(page, "(document.getElementById('toast-wrap').innerText || '')"
                         ".includes('重复跳过 1 张')", timeout=10000)
        check(not (lib / "人物" / "另一个名字.png").exists()
              and not list((lib / "人物").glob("拖拽导入 (*).png")),
              "重复拖入同内容文件按 SHA-256 去重跳过，不生成副本")
        # 打开「人物」图库后拖到当前文件夹空白处（#view-browse）→ 落盘当前目录
        page.click('#card-grid .cat-card[data-kind="category"][data-dir="人物"]')
        page.wait_for_selector("#view-browse:not(.hidden)", timeout=8000)
        wait_state(page, "window.photoSorter.browse && window.photoSorter.browse.rel === '人物'")
        drop2 = tmp / "文件夹拖拽.png"
        make_photo(drop2, (210, 60, 140), datetime(2026, 6, 2, 9, 0), fmt="PNG")
        _dispatch_drop("#view-browse", "文件夹拖拽.png",
                       base64.b64encode(drop2.read_bytes()).decode("ascii"))
        wait_until(lambda: (lib / "人物" / "文件夹拖拽.png").is_file(), 12,
                   "拖拽文件到当前打开的文件夹")
        check((lib / "人物" / "文件夹拖拽.png").is_file(),
              "拖拽到当前打开的图库空白处：文件直投当前目录")
        page.click("#browse-back")
        page.wait_for_selector("#view-cards:not(.hidden)", timeout=8000)

        # 手机端大图同款：桌面预览「重命名」「ⓘ 具体信息」
        page.click('#card-grid .cat-card[data-kind="unclassified"]')
        page.wait_for_selector("#view-unclassified:not(.hidden)", timeout=8000)
        page.wait_for_selector("#unclassified-grid .photo-card", timeout=8000)
        page.locator("#unclassified-grid .photo-card").first.click()
        page.wait_for_selector("#preview-modal:not(.hidden)", timeout=8000)
        check(page.locator("#preview-rename").is_visible()
              and page.locator("#preview-info").is_visible(),
              "电脑大图预览有「重命名」和「ⓘ 具体信息」按钮")
        page.click("#preview-info")
        page.wait_for_selector("#photo-info-modal:not(.hidden)", timeout=8000)
        wait_state(page, "(document.getElementById('photo-info-body').innerText || '')"
                         ".includes('分辨率')", timeout=8000)
        info_text = page.inner_text("#photo-info-body")
        check(all(k in info_text for k in ("文件名", "路径", "大小", "分辨率",
                                           "拍摄时间", "相机", "地点", "来源")),
              "具体信息弹层展示文件名/路径/大小/分辨率/时间/相机/地点/来源：%s"
              % info_text.replace("\n", " ")[:120])
        page.click("#photo-info-close")
        wait_state(page, "document.getElementById('photo-info-modal').classList.contains('hidden')")
        pre_photo = page.evaluate(
            "() => window.photoSorter.preview.items[window.photoSorter.preview.cursor]")
        old_name = pre_photo["name"]
        old_rel = pre_photo["rel"]
        new_name = Path(old_name).stem + "已改名" + Path(old_name).suffix
        page.click("#preview-rename")
        page.wait_for_selector("#prompt-modal:not(.hidden)", timeout=8000)
        check(page.input_value("#prompt-input") == old_name,
              "重命名弹窗预填当前文件名（含扩展名）")
        page.fill("#prompt-input", new_name)
        page.click("#prompt-ok")
        new_rel = str(Path(old_rel).with_name(new_name)).replace("\\", "/")
        wait_until(lambda: (lib / Path(*new_rel.split("/"))).is_file(), 10,
                   "桌面预览重命名落盘")
        wait_state(page, "window.photoSorter.preview && "
                         "window.photoSorter.preview.items[window.photoSorter.preview.cursor].name === '%s'"
                         % new_name, timeout=8000)
        check((lib / Path(*new_rel.split("/"))).is_file()
              and not (lib / Path(*old_rel.split("/"))).exists(),
              "桌面重命名保留扩展名、更新磁盘/索引/预览（%s → %s）" % (old_name, new_name))
        page.click("#preview-close")
        wait_state(page, "document.getElementById('preview-modal').classList.contains('hidden')")
        page.click("#unclassified-back")
        page.wait_for_selector("#view-cards:not(.hidden)", timeout=8000)

        print("[8c] Item 112 联调：手机连接统一收口 + 长配对码/PIN/大二维码 + 5 步向导 + 下载卡片")
        # 复制桩：记录剪贴板文本，避免无头环境剪贴板权限差异
        page.evaluate("""() => {
          try {
            Object.defineProperty(navigator, 'clipboard', {
              configurable: true,
              value: { writeText: (t) => { window.__copiedText = String(t); return Promise.resolve(); } },
            });
          } catch (_) { window.__copiedText = ''; }
        }""")
        # 1) 顶栏「手机连接」信息行：长配对码分块掩码 + PIN 掩码 + 小眼睛 + 复制（明文只在内存）
        page.wait_for_selector("#mobile-pair:not(.hidden)", timeout=8000)
        check(page.text_content("#mp-code").strip() == FAKE_PAIR_MASK
              and page.text_content("#mp-pin").strip() == "••••••",
              "顶栏手机连接长配对码分块掩码 / PIN •••••• 默认隐藏")
        pair_dom = page.inner_text("#mobile-pair")
        check(FAKE_PAIR_CODE not in pair_dom and "K7M2P" not in pair_dom
              and "246810" not in pair_dom,
              "顶栏掩码状态下 DOM 不含明文配对码/密码")
        page.click("#mp-toggle-code")
        wait_state(page, "document.getElementById('mp-code').textContent === '%s'" % FAKE_PAIR_DISPLAY)
        check(page.get_attribute("#mp-toggle-code", "aria-label") == "隐藏配对码"
              and page.inner_text("#mp-toggle-code .secret-toggle-text").strip() == "隐藏",
              "长配对码小眼睛点击后按 5 位分块显示明文并切换为「隐藏配对码」")
        page.click("#mp-toggle-code")
        wait_state(page, "document.getElementById('mp-code').textContent === '%s'" % FAKE_PAIR_MASK)
        page.click("#mp-toggle-pin")
        wait_state(page, "document.getElementById('mp-pin').textContent === '246810'")
        check(page.get_attribute("#mp-toggle-pin", "aria-label") == "隐藏密码",
              "密码小眼睛点击后显示明文并切换为「隐藏密码」")
        page.click("#mp-toggle-pin")
        wait_state(page, "document.getElementById('mp-pin').textContent === '••••••'")
        page.evaluate("window.__copiedText = ''")
        page.click("#mp-copy-code")
        wait_state(page, "(window.__copiedText || '') === '%s'" % FAKE_PAIR_DISPLAY)
        check(page.evaluate("window.__copiedText") == FAKE_PAIR_DISPLAY,
              "顶栏一键复制长配对码（分块格式）")
        storage_dump = page.evaluate(
            "() => JSON.stringify([Object.entries(localStorage), Object.entries(sessionStorage)])")
        check(FAKE_PAIR_CODE not in storage_dump and FAKE_PAIR_DISPLAY not in storage_dump
              and "246810" not in storage_dump,
              "长配对码/密码明文与分块明文都不落 localStorage/sessionStorage")
        # 2) 手机连接弹层：顶部下载卡片 + 全部连接项 + 长配对码/PIN/大二维码 + 5 步向导 + 操作/细节
        orig_find_apk = server.find_mobile_apk
        orig_fetch_apk = server.fetch_mobile_apk
        server.find_mobile_apk = _home_only_find_apk
        server.fetch_mobile_apk = _fake_fetch_mobile_apk
        try:
            page.click("#btn-mobile-connect")
            page.wait_for_selector("#mobile-connect-modal:not(.hidden)", timeout=8000)
            check(page.inner_text("#mobile-connect-title").strip() == "📱 手机连接",
                  "桌面端入口打开「📱 手机连接」统一弹窗")
            order_ok = page.evaluate(
                "() => { const card = document.getElementById('mobile-connect-apk-card');"
                " const body = document.getElementById('mobile-connect-body');"
                " if (!card || !body) return false;"
                " return !!(card.compareDocumentPosition(body) & Node.DOCUMENT_POSITION_FOLLOWING)"
                " && card.getBoundingClientRect().top < body.getBoundingClientRect().top; }")
            check(order_ok, "「手机连接」弹层顶部是下载手机版卡片（位于当前状态/配对码/向导之前）")
            page.wait_for_selector("#mobile-connect-apk-card [data-apk-card]", timeout=8000)
            wait_state(page,
                       "document.getElementById('mobile-connect-apk-card')"
                       ".dataset.apkState === 'unavailable'", timeout=8000)
            check(page.inner_text("#mobile-connect-apk-card .apk-card-title").startswith("下载手机版")
                  and page.locator("#mobile-connect-apk-card [data-apk-fetch]").count() == 1,
                  "本机未缓存 APK 时卡片处于 unavailable 并提供「电脑端先下载手机安装包」")
            page.click("#mobile-connect-apk-card [data-apk-fetch]")
            wait_state(page,
                       "document.getElementById('mobile-connect-apk-card')"
                       ".dataset.apkState === 'ready'", timeout=15000)
            check(len(fake_apk_fetches) == 1 and fake_apk_fetches[0] == str(home),
                  "点击下载按钮真实调用 POST /api/apk/fetch（fetch_mobile_apk 收到 app_home）")
            lan_apk_url = "http://192.168.50.10:%d/api/apk/download" % port
            apk_card = page.evaluate(
                "() => { const host = document.getElementById('mobile-connect-apk-card');"
                " const canvas = host.querySelector('.apk-qr-canvas');"
                " let dark = 0;"
                " if (canvas) { const d = canvas.getContext('2d')"
                "   .getImageData(0, 0, canvas.width, canvas.height).data;"
                "   for (let i = 0; i < d.length; i += 4) if (d[i] < 64 && d[i+1] < 64"
                "   && d[i+2] < 64 && d[i+3] > 128) dark += 1; }"
                " const meta = host.querySelector('.apk-card-meta');"
                " const urlEl = host.querySelector('.apk-url-text');"
                " const local = host.querySelector('.apk-local-download');"
                " return { state: host.dataset.apkState || '',"
                "   url: host.dataset.apkUrl || '',"
                "   canvasUrl: canvas ? (canvas.dataset.apkUrl || '') : '', dark,"
                "   meta: meta ? meta.textContent : '',"
                "   urlText: urlEl ? urlEl.textContent : '',"
                "   localHref: local ? local.getAttribute('href') : '',"
                "   refetch: !!host.querySelector('[data-apk-refetch]'),"
                "   card: !!host.querySelector('[data-apk-card]') }; }")
            check(apk_card["card"] and apk_card["state"] == "ready" and apk_card["url"] == lan_apk_url
                  and apk_card["canvasUrl"] == lan_apk_url and apk_card["dark"] > 500
                  and apk_card["urlText"] == lan_apk_url and apk_card["refetch"],
                  "下载卡片就绪态：局域网直传二维码/URL/重新拉取（%s）" % apk_card)
            check(bool(apk_card["meta"]) and apk_card["localHref"] == "/api/apk/download",
                  "下载卡片显示安装包大小并保留电脑本机下载入口（%s）" % apk_card["meta"])
            with urllib.request.urlopen(url + "api/apk/info", timeout=8) as ir:
                info_now = json.loads(ir.read().decode("utf-8"))
            check(info_now.get("available") is True
                  and info_now.get("size") == len(FAKE_APK_BYTES)
                  and info_now.get("sha256") == hashlib.sha256(FAKE_APK_BYTES).hexdigest()
                  and info_now.get("lan_download_urls") == [lan_apk_url],
                  "GET /api/apk/info 返回 available/size/sha256 与局域网下载地址")
            with urllib.request.urlopen(url + "api/apk/download", timeout=8) as dr:
                dl_headers = {k.lower(): v for k, v in dr.headers.items()}
                dl_body = dr.read()
            check(dl_headers.get("content-type") == "application/vnd.android.package-archive"
                  and 'filename="PhotoSorter-mobile.apk"'
                      in (dl_headers.get("content-disposition") or "")
                  and dl_body == FAKE_APK_BYTES,
                  "GET /api/apk/download 返回 APK 字节与下载响应头一致（%d B）" % len(dl_body))
            # 当前连接状态与长配对码 / PIN / 二维码
            wait_state(page,
                       "document.getElementById('mc-pair-code')"
                       " && document.getElementById('mc-pair-code').textContent === '%s'" % FAKE_PAIR_MASK,
                       timeout=8000)
            body_text = page.inner_text("#mobile-connect-body")
            check("当前连接状态与配对码" in body_text and "局域网模式已开启" in body_text
                  and "246810" not in body_text and FAKE_PAIR_CODE not in body_text
                  and "K7M2P" not in body_text,
                  "顶部「当前连接状态与配对码」显示状态，长配对码/PIN 默认掩码且明文不在 DOM")
            check(page.locator("#mc-toggle-pair-code").count() == 1
                  and page.get_attribute("#mc-toggle-pair-code", "aria-label") == "显示配对码"
                  and page.locator("#mc-toggle-pin").count() == 1
                  and page.get_attribute("#mc-toggle-pin", "aria-label") == "显示密码",
                  "长配对码与 PIN 各有默认掩码的小眼睛切换按钮")
            page.click("#mc-toggle-pair-code")
            wait_state(page, "document.getElementById('mc-pair-code').textContent === '%s'" % FAKE_PAIR_DISPLAY)
            check(page.inner_text("#mc-toggle-pair-code .secret-toggle-text").strip() == "隐藏"
                  and FAKE_PAIR_DISPLAY in page.inner_text("#mobile-connect-body"),
                  "长配对码点击小眼睛后按 5 位分块明文显示")
            qr_url_revealed = page.inner_text("#mc-pair-qr-url")
            check(("code=" + FAKE_PAIR_CODE) in qr_url_revealed,
                  "长配对码显示时二维码链接同步显示完整 code（%s）" % qr_url_revealed[:70])
            page.click("#mc-toggle-pair-code")
            wait_state(page, "document.getElementById('mc-pair-code').textContent === '%s'" % FAKE_PAIR_MASK)
            qr_url_masked = page.inner_text("#mc-pair-qr-url")
            check("code=" in qr_url_masked and FAKE_PAIR_CODE not in qr_url_masked
                  and qr_url_masked != qr_url_revealed,
                  "重新掩码后二维码链接里的 code 也被遮蔽（%s）" % qr_url_masked[:80])
            page.evaluate("window.__copiedText = ''")
            page.click("#mc-copy-code")
            wait_state(page, "(window.__copiedText || '') === '%s'" % FAKE_PAIR_DISPLAY)
            check(True, "手机连接弹层可一键复制长配对码")
            page.evaluate("window.__copiedText = ''")
            page.click("#mc-copy-qr-link")
            wait_state(page, "String(window.__copiedText || '').includes('code=%s')" % FAKE_PAIR_CODE)
            check("/connect?" in page.evaluate("window.__copiedText || ''"),
                  "手机连接弹层可一键复制配对二维码链接")
            pair_qr = page.evaluate(
                "() => { const c = document.getElementById('mc-pair-qr');"
                " if (!c) return null;"
                " const d = c.getContext('2d').getImageData(0, 0, c.width, c.height).data;"
                " let dark = 0; for (let i = 0; i < d.length; i += 4) "
                " if (d[i] < 64 && d[i+1] < 64 && d[i+2] < 64 && d[i+3] > 128) dark += 1;"
                " return {w: c.width, h: c.height, dark, payload: c.__psPayload || ''}; }")
            expected_qr_prefix = "http://192.168.50.10:%d/connect?" % port
            check(bool(pair_qr) and pair_qr["w"] >= 300 and pair_qr["h"] >= 300
                  and pair_qr["dark"] > 500
                  and pair_qr["payload"].startswith(expected_qr_prefix)
                  and ("code=" + FAKE_PAIR_CODE) in pair_qr["payload"],
                  "手机连接内嵌更大更清晰的配对二维码（%dx%d，深色像素 %s，内容含长配对码）"
                  % (pair_qr["w"] if pair_qr else 0, pair_qr["h"] if pair_qr else 0,
                     pair_qr["dark"] if pair_qr else 0))
            step_titles = page.locator("#mobile-connect-body .mc-step .mc-step-h").all_inner_texts()
            expected_steps = [
                "第 1 步 · 局域网直连",
                "第 2 步 · 全局 IPv6 + 默认公开免费信标服务器（可自填）",
                "第 3 步 · 全局 IPv4",
                "第 4 步 · 锥形端口固定",
                "第 5 步 · 对称型端口保底",
            ]
            check(step_titles == expected_steps,
                  "5 步配对向导顺序与标题正确（实际：%s）" % step_titles)
            wizard_text = page.inner_text("#mc-wizard")
            check(page.locator("#mobile-connect-body .mc-step-skip").count() == 5
                  and "每多配置一层，就多一层外网直连保险" in page.inner_text("#mobile-connect-body"),
                  "5 步向导每步都可跳过并标明「每多一层多一层保险」")
            # Item 116：第 2 步实时检测公网 IPv6；无 IPv6 时提示去路由器开启
            ipv6_status = page.locator("#mobile-connect-body #mc-ipv6-status")
            ipv6_warn_text = ipv6_status.inner_text()
            check(ipv6_status.count() == 1
                  and ipv6_status.get_attribute("data-has-ipv6") == "0"
                  and "未检测到公网 IPv6" in ipv6_warn_text
                  and "建议登录路由器后台开启 IPv6" in ipv6_warn_text
                  and "路由设置 → IPv6" in ipv6_warn_text
                  and "自动获取/Native" in ipv6_warn_text
                  and "暂不开启也可点跳过走后续通道" in ipv6_warn_text,
                  "第 2 步未检测到公网 IPv6 时提示去路由器开启 IPv6（实际：%s）"
                  % ipv6_warn_text.replace("\n", " ")[:100])
            # 模拟检测到公网 IPv6：刷新候选地址后重开弹层，第 2 步切换为已检测到提示
            page.click("#mobile-connect-close")
            wait_state(page,
                       "document.getElementById('mobile-connect-modal')"
                       ".classList.contains('hidden')")
            desktop_lan.candidate_ips = ["192.168.50.10", "2408:8207:abcd::20"]
            desktop_lan.refresh_addresses()
            page.click("#btn-mobile-connect")
            page.wait_for_selector("#mobile-connect-modal:not(.hidden)", timeout=8000)
            wait_state(page,
                       "document.getElementById('mc-ipv6-status')"
                       " && document.getElementById('mc-ipv6-status')"
                       ".getAttribute('data-has-ipv6') === '1'", timeout=8000)
            ipv6_ok_text = page.inner_text("#mc-ipv6-status")
            check("已检测到公网 IPv6，外网可优先走 IPv6 直连" in ipv6_ok_text,
                  "第 2 步检测到公网 IPv6 时显示 ✅ 可优先走 IPv6 直连（实际：%s）"
                  % ipv6_ok_text.replace("\n", " ")[:80])
            first_step = page.locator('#mobile-connect-body .mc-step[data-mc-step="1"]')
            first_step.locator(".mc-step-skip").click()
            wait_state(page,
                       "document.querySelector('#mobile-connect-body .mc-step[data-mc-step=\"1\"]')"
                       ".classList.contains('is-skipped')")
            check("已跳过" in first_step.inner_text(), "点击跳过此步后该步标为已跳过")
            first_step.locator(".mc-step-skip").click()
            wait_state(page,
                       "!document.querySelector('#mobile-connect-body .mc-step[data-mc-step=\"1\"]')"
                       ".classList.contains('is-skipped')")
            check(page.locator("#mc-scan-btn").count() == 1
                  and "扫码切换电脑" in page.inner_text("#mc-scan-btn")
                  and page.locator("#mc-disconnect-btn").count() == 1
                  and "退出连接" in page.inner_text("#mc-disconnect-btn")
                  and page.locator('#mc-open-qr-btn[data-open-qr="release"]').count() == 1
                  and page.locator("#mobile-qr-download").count() == 1
                  and page.locator("#mobile-bridge-register").count() == 1,
                  "手机连接含全部连接项：扫码切换电脑 / 下载手机版·扫码安装 / 退出连接 / 登记桥接")
            details_summary = page.inner_text("#mc-details summary")
            page.click("#mc-details summary")
            details_text = page.inner_text("#mc-details")
            check("细节" in details_summary and "连接状态与信令" in details_text
                  and "信标 / 信令服务器" in details_text and "后台宿主页" in details_text
                  and "只读会话数" in details_text,
                  "手机连接底部「细节」折叠区包含连接状态与信令/宿主页/会话")
            # 从手机连接打开离线二维码弹层（Release / LAN 切换）
            page.click("#mc-open-qr-btn")
            page.wait_for_selector("#qr-modal:not(.hidden)", timeout=5000)
            check(page.inner_text("#qr-title") == "📱 扫码下载手机版"
                  and page.inner_text("#qr-url") == "https://github.com/kesvin1/photo-sorter/releases/latest",
                  "手机连接内的「下载手机版 / 扫码安装」打开离线二维码弹层（Release 链接正确）")
            qr_dark = page.evaluate(
                "() => { const c = document.getElementById('qr-canvas');"
                "const d = c.getContext('2d').getImageData(0, 0, c.width, c.height).data;"
                "let dark = 0; for (let i = 0; i < d.length; i += 4) "
                "if (d[i] < 64 && d[i + 1] < 64 && d[i + 2] < 64 && d[i + 3] > 128) dark += 1;"
                "return dark; }")
            check(qr_dark > 500,
                  "扫码下载手机版二维码 canvas 本地绘制非空（深色像素 %d）" % qr_dark)
            page.click('#qr-mode [data-qr-mode="lan"]')
            wait_state(page,
                       "document.getElementById('qr-url').textContent.startsWith('http')"
                       " && document.getElementById('qr-url').textContent"
                       " !== 'https://github.com/kesvin1/photo-sorter/releases/latest'")
            lan_qr_url = page.inner_text("#qr-url")
            check("192.168.50.10" in lan_qr_url or "127.0.0.1" in lan_qr_url
                  or "/connect" in lan_qr_url,
                  "二维码可切换为局域网打开链接（%s）" % lan_qr_url)
            page.click("#qr-close-btn")
            wait_state(page, "document.getElementById('qr-modal').classList.contains('hidden')")
            # 3) 连接弹层 PIN / 长配对码默认掩码 + 小眼睛 + 关闭重开恢复隐藏
            wait_state(page,
                       "document.getElementById('mc-pin')"
                       "&& document.getElementById('mc-pin').textContent === '••••••'",
                       timeout=8000)
            check(page.locator("#mc-toggle-pin").count() == 1
                  and page.get_attribute("#mc-toggle-pin", "aria-label") == "显示密码"
                  and "246810" not in page.inner_text("#mobile-connect-body"),
                  "手机连接弹层 PIN 默认掩码 ••••••，明文不在 DOM")
            page.click("#mc-toggle-pin")
            wait_state(page, "document.getElementById('mc-pin').textContent === '246810'")
            check(page.get_attribute("#mc-toggle-pin", "aria-label") == "隐藏密码"
                  and page.inner_text("#mc-toggle-pin .secret-toggle-text").strip() == "隐藏",
                  "连接弹层小眼睛点击显示真实 PIN 并切换为「隐藏密码」")
            page.click("#mc-toggle-pin")
            wait_state(page, "document.getElementById('mc-pin').textContent === '••••••'")
            check("246810" not in page.inner_text("#mobile-connect-body"),
                  "再次点击小眼睛恢复掩码并清掉 DOM 明文")
            page.click("#mc-toggle-pin")
            wait_state(page, "document.getElementById('mc-pin').textContent === '246810'")
            page.click("#mobile-connect-close")
            wait_state(page,
                       "document.getElementById('mobile-connect-modal')"
                       ".classList.contains('hidden')")
            page.click("#btn-mobile-connect")
            page.wait_for_selector("#mobile-connect-modal:not(.hidden)", timeout=8000)
            wait_state(page,
                       "document.getElementById('mc-pin')"
                       "&& document.getElementById('mc-pin').textContent === '••••••'",
                       timeout=8000)
            wait_state(page,
                       "document.getElementById('mc-pair-code')"
                       "&& document.getElementById('mc-pair-code').textContent === '%s'" % FAKE_PAIR_MASK,
                       timeout=8000)
            check(page.get_attribute("#mc-toggle-pin", "aria-label") == "显示密码"
                  and page.get_attribute("#mc-toggle-pair-code", "aria-label") == "显示配对码"
                  and "246810" not in page.inner_text("#mobile-connect-body")
                  and "K7M2P" not in page.inner_text("#mobile-connect-body"),
                  "关闭并重开手机连接弹层后长配对码/PIN 恢复默认掩码（不残留明文）")
            page.click("#mobile-connect-close")
            wait_state(page,
                       "document.getElementById('mobile-connect-modal')"
                       ".classList.contains('hidden')")
            # 3b) Item 116：桌面「📱 手机连接」PIN 区支持「修改 / 设置 PIN」+「随机换一个」
            page.click("#btn-mobile-connect")
            page.wait_for_selector("#mobile-connect-modal:not(.hidden)", timeout=8000)
            wait_state(page,
                       "document.getElementById('mc-pin')"
                       "&& document.getElementById('mc-pin').textContent === '••••••'",
                       timeout=8000)
            check(page.locator("#mc-set-pin").is_visible()
                  and "修改 / 设置 PIN" in page.inner_text("#mc-set-pin")
                  and page.locator("#mc-random-pin").is_visible()
                  and "随机换一个" in page.inner_text("#mc-random-pin"),
                  "PIN 区有显眼的「修改 / 设置 PIN」与「随机换一个」入口")
            page.click("#mc-set-pin")
            page.wait_for_selector("#mc-pin-editor:not(.hidden)", timeout=5000)
            page.fill("#mc-pin-input", "12345")
            page.click("#mc-pin-save")
            wait_state(page, "(document.getElementById('mc-pin-error').textContent || '')"
                             ".includes('6 位数字')")
            check(desktop_lan.pin == "246810" and desktop_identity.pin == "246810",
                  "PIN 输入非 6 位数字被拦截（不落盘、不改当前 PIN）")
            page.fill("#mc-pin-input", "654321")
            page.click("#mc-pin-save")
            wait_state(page,
                       "document.getElementById('mc-pin')"
                       "&& document.getElementById('mc-pin').textContent === '••••••'",
                       timeout=8000)
            wait_state(page, "document.getElementById('mc-pin-editor')"
                             ".classList.contains('hidden')", timeout=5000)
            check(desktop_lan.pin == "654321" and desktop_identity.pin == "654321"
                  and json.loads((home / "mobile_identity.json").read_text(encoding="utf-8"))["pin"] == "654321",
                  "自定义 6 位 PIN 保存成功、落盘 mobile_identity.json 并同步 LAN 鉴权")
            check("654321" not in page.inner_text("#mobile-connect-body")
                  and page.get_attribute("#mc-toggle-pin", "aria-label") == "显示密码",
                  "保存新 PIN 后界面仍默认掩码 ••••••，明文不在 DOM")
            page.click("#mc-toggle-pin")
            wait_state(page, "document.getElementById('mc-pin').textContent === '654321'")
            check(page.get_attribute("#mc-toggle-pin", "aria-label") == "隐藏密码",
                  "保存后点小眼睛显示新 PIN 654321")
            page.click("#mc-toggle-pin")
            wait_state(page, "document.getElementById('mc-pin').textContent === '••••••'")
            check("654321" not in page.inner_text("#mobile-connect-body"),
                  "再次点击小眼睛恢复掩码并清掉明文")
            page.click("#mobile-connect-close")
            wait_state(page,
                       "document.getElementById('mobile-connect-modal')"
                       ".classList.contains('hidden')")
            # 刷新页面：新 PIN 仍保留、默认掩码、点小眼睛显示新 PIN
            page.reload(wait_until="load")
            page.wait_for_function("window.photoSorter && window.photoSorter.state", timeout=20000)
            page.wait_for_selector("#view-cards:not(.hidden)", timeout=10000)
            wait_state(page, "document.getElementById('mp-pin')"
                             "&& document.getElementById('mp-pin').textContent === '••••••'",
                       timeout=8000)
            check("654321" not in page.inner_text("#mobile-pair"),
                  "刷新后顶栏 PIN 仍默认掩码，明文不在 DOM")
            page.click("#btn-mobile-connect")
            page.wait_for_selector("#mobile-connect-modal:not(.hidden)", timeout=8000)
            wait_state(page,
                       "document.getElementById('mc-pin')"
                       "&& document.getElementById('mc-pin').textContent === '••••••'",
                       timeout=8000)
            check("654321" not in page.inner_text("#mobile-connect-body")
                  and page.get_attribute("#mc-toggle-pin", "aria-label") == "显示密码",
                  "刷新后手机连接弹层新 PIN 仍默认掩码 ••••••")
            page.click("#mc-toggle-pin")
            wait_state(page, "document.getElementById('mc-pin').textContent === '654321'")
            check(page.get_attribute("#mc-toggle-pin", "aria-label") == "隐藏密码",
                  "刷新后点小眼睛仍显示保存的新 PIN 654321")
            page.click("#mc-toggle-pin")
            wait_state(page, "document.getElementById('mc-pin').textContent === '••••••'")
            page.click("#mobile-connect-close")
            wait_state(page,
                       "document.getElementById('mobile-connect-modal')"
                       ".classList.contains('hidden')")
            # 顶栏「修改 PIN」快捷入口直接打开弹层并展开编辑表单
            wait_state(page, "document.getElementById('mp-edit-pin')"
                             "&& !document.getElementById('mobile-pair').classList.contains('hidden')",
                       timeout=8000)
            page.click("#mp-edit-pin")
            page.wait_for_selector("#mobile-connect-modal:not(.hidden)", timeout=8000)
            page.wait_for_selector("#mc-pin-editor:not(.hidden)", timeout=8000)
            check(page.locator("#mc-pin-input").is_visible(),
                  "顶栏「修改 PIN」入口可直接打开手机连接弹层并展开 PIN 编辑区")
            page.click("#mobile-connect-close")
            wait_state(page,
                       "document.getElementById('mobile-connect-modal')"
                       ".classList.contains('hidden')")
            # 「随机换一个」：生成不同的 6 位 PIN、落盘并保持默认掩码
            page.click("#btn-mobile-connect")
            page.wait_for_selector("#mobile-connect-modal:not(.hidden)", timeout=8000)
            wait_state(page,
                       "document.getElementById('mc-pin')"
                       "&& document.getElementById('mc-pin').textContent === '••••••'",
                       timeout=8000)
            page.click("#mc-random-pin")
            wait_until(lambda: desktop_identity.pin != "654321"
                       and desktop_lan.pin == desktop_identity.pin, 10, "随机换 PIN 落盘")
            check(re.fullmatch(r"\d{6}", desktop_identity.pin)
                  and desktop_lan.pin == desktop_identity.pin
                  and json.loads((home / "mobile_identity.json").read_text(encoding="utf-8"))["pin"] == desktop_identity.pin,
                  "「随机换一个」生成并保存新的 6 位 PIN（%s）" % desktop_identity.pin)
            wait_state(page,
                       "document.getElementById('mc-pin')"
                       "&& document.getElementById('mc-pin').textContent === '••••••'",
                       timeout=8000)
            check(desktop_identity.pin not in page.inner_text("#mobile-connect-body")
                  and "654321" not in page.inner_text("#mobile-connect-body"),
                  "随机更换后界面默认掩码 ••••••，明文不在 DOM")
            page.click("#mobile-connect-close")
            wait_state(page,
                       "document.getElementById('mobile-connect-modal')"
                       ".classList.contains('hidden')")
        finally:
            server.find_mobile_apk = orig_find_apk
            server.fetch_mobile_apk = orig_fetch_apk
        # 4) 客户端 DIRECT_ALLOWED_WRITES 13 条与后端 MOBILE_WRITE_PATHS 13=13 一致
        p2p_src = (ROOT / "web" / "p2p_client.js").read_text(encoding="utf-8")
        m_write = re.search(
            r"const DIRECT_ALLOWED_WRITES = new Set\(\[(.*?)\]\);", p2p_src, re.S)
        js_writes = re.findall(r"'([^']+)'", m_write.group(1)) if m_write else []
        check(len(js_writes) == 13
              and sorted(js_writes) == sorted(p2p_host.MOBILE_WRITE_PATHS)
              and all(p in js_writes for p in (
                  "/api/backup/upload", "/api/classify/progress",
                  "/api/photo/rename", "/api/feed/upload")),
              "DIRECT_ALLOWED_WRITES 13 条与后端 MOBILE_WRITE_PATHS 13=13 一致（含导入/重命名/断点续分）")

        # Item 115+116：🗂️ 导入文件夹成图库（保留旅行/京都层级、立即形成图库、SHA-256 去重）
        print("[8d] Item 115+116 投喂拆分：📥 投喂进未分类 / 🗂️ 导入文件夹成图库 / 拖拽直投")
        gallery_src = tmp / "gallery-import-src"
        make_photo(gallery_src / "旅行" / "京都" / "古寺.jpg", (200, 100, 50),
                   datetime(2026, 8, 1, 10, 0))
        make_photo(gallery_src / "旅行" / "大阪" / "街景.jpg", (50, 100, 200),
                   datetime(2026, 8, 2, 10, 0))
        (gallery_src / "旅行" / "说明.txt").write_text("not media", encoding="utf-8")
        page.click("#btn-import-library")
        page.wait_for_selector("#feed-modal:not(.hidden)", timeout=5000)
        check("🗂️ 导入文件夹成图库" in page.inner_text("#feed-title")
              and page.locator("#feed-mode-gallery").get_attribute("aria-selected") == "true"
              and page.locator("#btn-feed-files").is_hidden()
              and "导入文件夹成图库" in page.inner_text("#btn-feed-path"),
              "「🗂️ 导入文件夹成图库」弹窗切到图库导入模式，与未分类入口清晰区分")
        page.fill("#feed-path-input", str(gallery_src / "旅行"))
        page.click("#btn-feed-path")
        wait_until(lambda: (lib / "旅行" / "京都" / "古寺.jpg").is_file()
                   and (lib / "旅行" / "大阪" / "街景.jpg").is_file(), 15,
                   "文件夹导入成图库保留 旅行/京都、旅行/大阪 层级落盘")
        wait_state(page, "window.photoSorter.state.counts.categories.some(c => c.folder === '旅行')",
                   timeout=8000)
        targets_ok = page.evaluate(
            "window.photoSorter.targets(true).then(ts => ({a: ts.some(t => t.path === '旅行/京都'),"
            " b: ts.some(t => t.path === '旅行/大阪'), c: ts.some(t => t.path === '旅行')}))")
        check(bool(targets_ok and targets_ok.get("c") and targets_ok.get("a") and targets_ok.get("b")),
              "导入文件夹成图库后立即形成 旅行 一级图库 + 旅行/京都、旅行/大阪 多级子图库（%s）"
              % targets_ok)
        check(not (lib / "未分类" / "旅行").exists()
              and not list((lib / "未分类").rglob("古寺.jpg")),
              "导入成图库的照片绝不打散进「未分类」")
        wait_state(page, "(document.getElementById('feed-result').innerText || '').includes('已导入图库')",
                   timeout=8000)
        total_after_gallery = page.evaluate("window.photoSorter.state.counts.total")
        page.fill("#feed-path-input", str(gallery_src / "旅行"))
        page.click("#btn-feed-path")
        wait_state(page, "(document.getElementById('feed-result').innerText || '').includes('重复跳过 2 张')",
                   timeout=12000)
        wait_state(page, "window.photoSorter.state.counts.total === %d" % total_after_gallery)
        check(not list((lib / "旅行").rglob("古寺 (*).jpg"))
              and not list((lib / "旅行").rglob("街景 (*).jpg")),
              "重复导入同内容文件夹按 SHA-256 去重，不生成副本")
        page.click("#feed-close")
        wait_state(page, "document.getElementById('feed-modal').classList.contains('hidden')")
        # 次级图库页头部「▶ 开始分类」只分拣当前图库（旅行）
        page.click('#card-grid .cat-card[data-kind="category"][data-dir="旅行"]')
        page.wait_for_selector("#view-browse:not(.hidden)", timeout=8000)
        wait_state(page, "window.photoSorter.browse && window.photoSorter.browse.rel === '旅行'")
        page.click("#view-browse .view-actions .view-action-pair #btn-browse-sort")
        page.wait_for_selector("#view-sort:not(.hidden)", timeout=8000)
        wait_state(page, "window.photoSorter.view === 'sort' && window.photoSorter.sort"
                         " && window.photoSorter.sort.source"
                         " && window.photoSorter.sort.source.kind === 'dir'"
                         " && window.photoSorter.sort.source.rel === '旅行'"
                         " && window.photoSorter.sort.items.length >= 2")
        sort_trip_ok = page.evaluate(
            "window.photoSorter.sort.source.kind === 'dir'"
            " && window.photoSorter.sort.source.rel === '旅行'"
            " && window.photoSorter.sort.items.length >= 2"
            " && window.photoSorter.sort.items.every(p => String(p.rel || '').startsWith('旅行/'))")
        check(bool(sort_trip_ok),
              "次级图库页头部「▶ 开始分类」只分拣当前图库「旅行」（含子图库照片，不跳去未分类）")
        page.click("#sort-back")
        page.wait_for_selector("#view-browse:not(.hidden)", timeout=8000)
        page.click("#browse-back")
        page.wait_for_selector("#view-cards:not(.hidden)", timeout=8000)

        # Item 116：长列表多选框选——边缘 rAF 自动滚动 + 文档/滚动容器绝对坐标锚定起点
        long_cat = "长列表"
        if not any(str(c.get("folder") or "") == long_cat for c in state.categories):
            state.add_category(long_cat)
        long_dir = lib / long_cat
        long_dir.mkdir(parents=True, exist_ok=True)
        from PIL import Image as _PILImage
        for idx in range(64):
            p_long = long_dir / ("row-%02d.jpg" % idx)
            _PILImage.new("RGB", (64, 48),
                          ((idx * 37) % 256, (idx * 53) % 256, (idx * 71) % 256)
                          ).save(str(p_long), "JPEG", quality=60)
            ts_long = datetime(2026, 7, 1, 10, 0).timestamp() + idx * 60
            os.utime(p_long, (ts_long, ts_long))
        state.refresh()
        page.reload(wait_until="load")
        page.wait_for_function("window.photoSorter && window.photoSorter.state", timeout=20000)
        page.wait_for_selector("#view-cards:not(.hidden)", timeout=10000)
        page.wait_for_selector('#card-grid .cat-card[data-kind="category"][data-dir="长列表"]', timeout=10000)
        page.click('#card-grid .cat-card[data-kind="category"][data-dir="长列表"]')
        page.wait_for_selector("#view-browse:not(.hidden)", timeout=8000)
        wait_state(page, "document.querySelectorAll('#browse-photos .photo-card').length === 64",
                   timeout=12000)
        page.evaluate("() => { const sec = document.getElementById('view-browse'); sec.scrollTop = 0; }")
        page.evaluate("() => document.getElementById('btn-multiselect').click()")
        wait_state(page, "window.photoSorter.multi === true")
        layout = page.evaluate("""() => {
          const sec = document.getElementById('view-browse');
          const cards = Array.from(document.querySelectorAll('#browse-photos .photo-card'));
          const rowsMap = new Map();
          let maxRight = 0;
          cards.forEach((c, i) => {
            const r = c.getBoundingClientRect();
            maxRight = Math.max(maxRight, r.right);
            const topKey = Math.round(r.top);
            if (!rowsMap.has(topKey)) rowsMap.set(topKey, { top: r.top, bottom: r.bottom, idx: [] });
            const entry = rowsMap.get(topKey);
            entry.bottom = Math.max(entry.bottom, r.bottom);
            entry.idx.push(i);
          });
          const rows = Array.from(rowsMap.values()).sort((a, b) => a.top - b.top);
          const secRect = sec.getBoundingClientRect();
          return {secTop: secRect.top, secBottom: secRect.bottom, maxRight: maxRight,
                  clientHeight: sec.clientHeight, scrollHeight: sec.scrollHeight,
                  scrollTop: sec.scrollTop, vh: window.innerHeight,
                  rows: rows.map(r => ({top: r.top, bottom: r.bottom, idx: r.idx}))};
        }""")
        check(layout["scrollHeight"] > layout["clientHeight"] + 120
              and len(layout["rows"]) >= 4,
              "长列表测试图库可滚动（64 张 / %d 排 / scrollHeight=%d clientHeight=%d）"
              % (len(layout["rows"]), layout["scrollHeight"], layout["clientHeight"]))
        first_card = page.locator("#browse-photos .photo-card").nth(0)
        first_box = first_card.bounding_box()
        target_row = layout["rows"][-1]
        target_idx = target_row["idx"][-1]
        target_card = page.locator("#browse-photos .photo-card").nth(target_idx)
        vh = layout["vh"]
        start_x = first_box["x"] + 6
        start_y = first_box["y"] + 6
        page.mouse.move(start_x, start_y)
        page.mouse.down()
        page.mouse.move(first_box["x"] + 120, vh - 12, steps=8)
        wait_state(page,
                   "(() => { const sec = document.getElementById('view-browse');"
                   " return sec.scrollTop > 80; })()", timeout=10000)
        scrolled_now = page.evaluate("document.getElementById('view-browse').scrollTop")
        wait_state(page,
                   "(() => { const sec = document.getElementById('view-browse');"
                   " return sec.scrollTop + sec.clientHeight >= sec.scrollHeight - 6; })()",
                   timeout=12000)
        target_box = target_card.bounding_box()
        check(bool(target_box) and target_box["y"] < vh
              and target_box["y"] + target_box["height"] > layout["secTop"],
              "边缘自动滚动把末尾目标排滚入视口（scrollTop=%s）" % scrolled_now)
        page.mouse.move(layout["maxRight"] - 6,
                        target_box["y"] + target_box["height"] - 6, steps=5)
        page.wait_for_timeout(60)
        page.mouse.up()
        wait_state(page, "window.photoSorter.selection.length === 64", timeout=8000)
        selected_flags = page.evaluate(
            "() => { const cards = Array.from(document.querySelectorAll('#browse-photos .photo-card'));"
            " return {first: cards[0].classList.contains('is-selected'),"
            " last: cards[cards.length - 1].classList.contains('is-selected'),"
            " mid: cards[32].classList.contains('is-selected'),"
            " total: window.photoSorter.selection.length}; }")
        check(selected_flags["total"] == 64 and selected_flags["first"]
              and selected_flags["mid"] and selected_flags["last"],
              "边缘自动滚动跨屏框选：从第 1 排锚点拖到末排松手，首/中/末排 64 张全部被框中（%s）"
              % selected_flags)

        real_errors = [e for e in errors if "favicon" not in e.lower()]
        check(not real_errors,
              "桌面端全流程无 JS/控制台错误" + ("：%s" % real_errors[:3] if real_errors else ""))

        # Item 116 P3-3：未分类 6000+ 张时用 resume.index 直接跳页加载（不再只翻前 5 页）
        page.click("#browse-back")
        page.wait_for_selector("#view-cards:not(.hidden)", timeout=8000)
        p33_resume_rel = "未分类/fake-2001.jpg"

        def _p33_photo(n):
            return {"id": "fake-%04d" % n, "rel": "未分类/fake-%04d.jpg" % n,
                    "name": "fake-%04d.jpg" % n, "media_type": "image",
                    "size": 12345, "width": 640, "height": 480,
                    "mtime": 1777600000}

        def _p33_unclassified(route):
            url = route.request.url
            m_off = re.search(r"[?&]offset=(\d+)", url)
            m_lim = re.search(r"[?&]limit=(\d+)", url)
            off = int(m_off.group(1)) if m_off else 0
            lim = int(m_lim.group(1)) if m_lim else 300
            lim = max(0, min(lim, 300))
            total = 6258
            photos = [_p33_photo(n) for n in range(off + 1, min(total, off + lim) + 1)]
            payload = {"ok": True, "photos": photos, "total": total,
                       "has_more": off + len(photos) < total,
                       "resume": {"rel": p33_resume_rel, "id": "fake-2001", "index": 2000}}
            route.fulfill(status=200, content_type="application/json",
                          body=json.dumps(payload, ensure_ascii=False))

        page.route("**/api/unclassified*", _p33_unclassified)
        try:
            page.evaluate("""() => {
              window.photoSorter.state.classify_resume = {
                rel: '未分类/fake-2001.jpg', id: 'fake-2001'
              };
            }""")
            page.evaluate("() => window.photoSorter.startClassify()")
            wait_state(page, "window.photoSorter.view === 'sort' && window.photoSorter.sort"
                             " && window.photoSorter.sort.resumed === true", timeout=10000)
            p33 = page.evaluate("""() => {
              const R = window.photoSorter.sort;
              const cur = R.items[R.cursor] || {};
              return {rel: cur.rel, cursor: R.cursor, offset: R.offset, total: R.total,
                      resumed: R.resumed, counter: document.getElementById('sort-counter').textContent};
            }""")
            check(p33["rel"] == p33_resume_rel and p33["cursor"] == 0
                  and p33["offset"] == 2000 and p33["total"] == 6258
                  and p33["resumed"] is True and p33["counter"].strip() == "2001 / 6258",
                  "P3-3：6000+ 未分类续分按 resume.index=2000 直接跳页到 2001/6258 张（%s）" % p33)
            page.click("#btn-sort-restart")
            wait_state(page, "window.photoSorter.sort.offset === 0"
                             " && window.photoSorter.sort.cursor === 0"
                             " && window.photoSorter.sort.resumed === false"
                             " && !window.photoSorter.sort.loading"
                             " && window.photoSorter.sort.items.length > 0"
                             " && window.photoSorter.sort.items[0].rel === '未分类/fake-0001.jpg'",
                       timeout=10000)
            p33_reset = page.evaluate("""() => {
              const R = window.photoSorter.sort;
              return {rel: (R.items[R.cursor] || {}).rel,
                      counter: document.getElementById('sort-counter').textContent};
            }""")
            check(p33_reset["rel"] == "未分类/fake-0001.jpg"
                  and p33_reset["counter"].strip() == "1 / 6258",
                  "P3-3：点「从头开始」清除断点并回到第 1 张（%s）" % p33_reset)
        finally:
            page.unroute("**/api/unclassified*", _p33_unclassified)
        page.click("#sort-back")
        page.wait_for_selector("#view-cards:not(.hidden)", timeout=8000)

        # ==================================================================
        # B. 手机端（LAN --lan + PIN 鉴权）
        # ==================================================================
        print("[9] 手机端：LAN 6 位 PIN 鉴权 + 新版顶栏/设置/连接 sheet")
        mobile_home = tmp / "mobile-home"
        mobile_lib = tmp / "mobile-lib"
        mobile_lib.mkdir()
        paths.ensure_app_dirs(mobile_home)
        make_photo(mobile_lib / "手机1.jpg", (210, 90, 70), datetime(2026, 6, 1, 10, 0))
        make_photo(mobile_lib / "手机2.jpg", (70, 150, 210), datetime(2026, 6, 2, 10, 0))
        make_photo(mobile_lib / "手机3.png", (120, 200, 120), datetime(2026, 6, 3, 10, 0))
        mobile_state = server.AppState(paths.config_file(mobile_home), mobile_home,
                                       log=lambda _m: None, load_last=False)
        mobile_state.open_library(str(mobile_lib))
        mobile_state.add_category("人物")
        mobile_lan = lan_access.LanAccess(
            enabled=True, pin="135790", secret="ui-smoke-secret-" + "x" * 24,
            loopback_trusted=False,
            candidate_ips=["192.168.50.10", "2408:8207:abcd::20"],
            hostname="smoke-pc", max_attempts=5, attempt_window=60.0)
        mobile_httpd = server.make_server(mobile_state, port=0, lan=mobile_lan)
        mobile_port = int(mobile_httpd.server_address[1])
        mobile_url = "http://127.0.0.1:%d/?code=%s" % (mobile_port, FAKE_PAIR_CODE)
        threading.Thread(target=mobile_httpd.serve_forever,
                         kwargs={"poll_interval": 0.05}, daemon=True).start()

        mpage = browser.new_page(viewport={"width": 390, "height": 844}, has_touch=True)
        mobile_requests = []
        mpage.on("request", lambda r: mobile_requests.append(r.url))
        mpage.on("console", on_mobile_console)
        mpage.on("pageerror", lambda e: mobile_errors.append("pageerror: %s%s" % (e, ("\n" + str(getattr(e, "stack", ""))) if getattr(e, "stack", "") else "")))
        mpage.goto(mobile_url, wait_until="load")
        mpage.wait_for_selector("#mobile-pin-overlay:not(.hidden)", timeout=20000)
        check(mpage.evaluate("document.body.classList.contains('mobile-ui')"),
              "390×844 窄屏自动进入手机触控布局（mobile-ui）")
        check(mpage.evaluate("window.PSMobile && window.PSMobile.isMobile()"),
              "mobile.js 手机模式标记生效")
        check(mpage.locator("#mobile-pin-overlay #mobile-pin-input").count() == 1,
              "未认证访问自动弹出 6 位 PIN 解锁弹层")
        mpage.fill("#mobile-pin-input", "000000")
        mpage.click("#mobile-pin-submit")
        mpage.wait_for_function(
            "() => (document.getElementById('mobile-pin-error').textContent || '').includes('PIN')",
            timeout=8000)
        check("PIN" in mpage.inner_text("#mobile-pin-error"),
              "错误 PIN 给出 PIN/剩余次数提示")
        mpage.fill("#mobile-pin-input", "135790")
        mpage.click("#mobile-pin-submit")
        mpage.wait_for_function(
            "() => window.photoSorter && window.photoSorter.state && window.photoSorter.state.root",
            timeout=20000)
        # Item 116：手机端持久顶部双页签，默认「📱 手机相册」，不显示电脑式空图库/开始分类
        mpage.wait_for_selector("#mobile-main-tabs:not(.hidden)", timeout=10000)
        check(mpage.locator("#mobile-tab-phone").get_attribute("aria-selected") == "true"
              and mpage.locator("#mobile-phone-panel").is_visible()
              and mpage.locator("#mobile-phone-panel").evaluate(
                  "(el) => el.getBoundingClientRect().height > 100"),
              "手机端默认停在「📱 手机相册」页签并展示本地相册面板")
        check(not mpage.locator("#btn-mobile-start").is_visible()
              and mpage.locator("#phone-backup-all").is_visible()
              and mpage.locator("#phone-pick-btn").is_visible(),
              "手机相册页签不显示云端「开始分类」，而是显示本地相册选择/一键备份入口")
        # 本地相册页签：模拟 Android 原生桥，验证相册列表/照片网格/多选/一键备份入口
        mpage.evaluate("""() => {
          window.PhotoSorterAndroid = {
            listMediaAlbums() {
              return JSON.stringify({ ok: true, albums: [
                { bucketId: '1', name: '相机', source: '相机', count: 2 },
                { bucketId: '2', name: '截图', source: '截图', count: 1 },
              ]});
            },
            listAlbumMedia(album) {
              return JSON.stringify({ ok: true, items: [
                { uri: 'content://phone/1', name: '本地照片1.jpg', size: 111,
                  album: '相机', source: '相机', mime: 'image/jpeg', mtime: 1780000000000 },
              ]});
            },
            listMediaForGallery(idsJson, limit) {
              return JSON.stringify({ ok: true, items: [
                { uri: 'content://phone/1', name: '本地照片1.jpg', size: 111,
                  album: '相机', source: '相机', mime: 'image/jpeg', mtime: 1780000000000 },
                { uri: 'content://phone/2', name: '本地照片2.png', size: 222,
                  album: '相机', source: '相机', mime: 'image/png', mtime: 1780000001000 },
              ]});
            },
            scanAlbumItems() { return JSON.stringify({ ok: true, items: [] }); },
            getThumbnailDataUrl() { return ''; },
            pickMediaFiles() { return JSON.stringify({ ok: true, started: true }); },
          };
        }""")
        mpage.evaluate("window.PSMobile.phoneRefreshView(true)")
        wait_state(mpage,
                   "document.querySelectorAll('#phone-albums .phone-album-chip').length === 3"
                   " && document.querySelectorAll('#phone-grid .phone-photo-card').length === 2",
                   timeout=8000)
        check(mpage.locator("#phone-albums .phone-album-chip").count() == 3
              and "相机" in mpage.inner_text("#phone-albums")
              and mpage.locator("#phone-grid .phone-photo-card").count() == 2,
              "📱 手机相册页签展示本地相册筛选与照片网格（原生桥数据）")
        check("未分类" in mpage.inner_text("#phone-conn-text"),
              "手机相册连接横幅说明备份目标为云端「未分类」")
        mpage.locator("#phone-grid .phone-photo-card").first.click()
        wait_state(mpage, "!document.getElementById('phone-selection-bar').classList.contains('hidden')"
                         " && (document.getElementById('phone-sel-count').textContent || '').includes('1')")
        check("已选 1 张" in mpage.inner_text("#phone-sel-count")
              and "未分类" in mpage.inner_text("#phone-sel-backup"),
              "点选本地照片出现多选栏，备份按钮写明目标「未分类」")
        mpage.click("#phone-sel-all")
        wait_state(mpage, "(document.getElementById('phone-sel-count').textContent || '').includes('2')")
        mpage.click("#phone-sel-clear")
        wait_state(mpage, "document.getElementById('phone-selection-bar').classList.contains('hidden')")
        check(True, "手机相册全选/清空多选交互正常")
        mpage.evaluate("() => { delete window.PhotoSorterAndroid; }")
        mpage.click("#mobile-tab-cloud")
        mpage.wait_for_selector("#view-cards:not(.hidden)", timeout=10000)
        check(mpage.locator("#mobile-tab-cloud").get_attribute("aria-selected") == "true",
              "点「☁️ 云端相册」切到电脑图库页签")
        check(bool(mpage.evaluate("localStorage.getItem('ps_lan_token') || ''")),
              "PIN 解锁成功后记住 Token")
        check(mpage.locator("#mobile-pin-overlay").is_hidden(),
              "解锁后 PIN 弹层关闭并载入图库")
        check(mpage.locator("#mobile-top-actions #mobile-conn-pill").count() == 1
              and mpage.locator("#mobile-top-actions #btn-mobile-start").count() == 1
              and mpage.locator("#mobile-top-actions #btn-mobile-settings").count() == 1,
              "手机新顶栏有连接状态胶囊 / 开始分类 / ⚙ 设置")
        card_cols = mpage.evaluate(
            "getComputedStyle(document.querySelector('#card-grid')).gridTemplateColumns"
            ".split(' ').filter(Boolean).length")
        check(card_cols == 2, "手机端主画布卡片 2 列自适应（实际 %d 列）" % card_cols)
        # 手机端连接状态面板：全部连接能力（连接状态与信令 / 扫码切换 / 信令服务器 / 下载手机版 / 退出连接）
        mpage.click("#mobile-conn-pill")
        mpage.wait_for_selector("#mobile-conn-sheet .conn-info-card", timeout=8000)
        conn_text = mpage.inner_text("#mobile-conn-sheet")
        check("连接状态" in conn_text and "直连" in conn_text
              and str(mobile_port) in conn_text,
              "手机连接状态面板展示直连模式与直连地址")
        check(mpage.text_content("#conn-sheet-code").strip() == FAKE_PAIR_MASK
              and FAKE_PAIR_CODE not in conn_text and "K7M2P" not in conn_text,
              "手机连接面板配对码默认分块掩码 •••••-•••••-•••••-•••••")
        mpage.click("#conn-sheet-code-toggle")
        wait_state(mpage, "document.getElementById('conn-sheet-code').textContent === '%s'" % FAKE_PAIR_DISPLAY)
        check(mpage.get_attribute("#conn-sheet-code-toggle", "aria-label") == "隐藏配对码",
              "手机连接面板小眼睛可显示分块长配对码")
        mpage.click("#conn-sheet-code-toggle")
        wait_state(mpage, "document.getElementById('conn-sheet-code').textContent === '%s'" % FAKE_PAIR_MASK)
        check(mpage.locator('#mobile-conn-sheet #conn-scan-btn[data-conn-scan="1"]').count() == 1
              and "扫码切换电脑" in mpage.inner_text("#conn-scan-btn")
              and mpage.locator('#mobile-conn-sheet #conn-config-btn[data-open-connect-modal="1"]').count() == 1
              and "手机连接 / 信令服务器" in mpage.inner_text("#conn-config-btn")
              and mpage.locator('#mobile-conn-sheet #conn-download-btn[data-open-qr="release"]').count() == 1
              and "下载手机版 / 扫码安装" in mpage.inner_text("#conn-download-btn")
              and mpage.locator('#mobile-conn-sheet #conn-disconnect-btn[data-conn-disconnect="1"]').count() == 1
              and "退出连接" in mpage.inner_text("#conn-disconnect-btn"),
              "手机连接面板收口全部连接项：扫码切换电脑/手机连接·信令服务器/下载手机版·扫码安装/退出连接")
        mpage.click("#conn-close")
        wait_state(mpage, "!document.getElementById('mobile-conn-sheet')")

        # Item 116 P3-1：手机端隐藏只允许本机桌面回环的「修改/设置 PIN」「随机换一个」入口
        mpage.click("#mobile-conn-pill")
        mpage.wait_for_selector("#mobile-conn-sheet #conn-config-btn", timeout=8000)
        mpage.click("#conn-config-btn")
        mpage.wait_for_selector("#mobile-connect-modal:not(.hidden)", timeout=8000)
        mpage.wait_for_selector("#mc-set-pin", state="attached", timeout=8000)
        check(mpage.locator("#mc-set-pin").is_hidden()
              and mpage.locator("#mc-random-pin").is_hidden()
              and mpage.locator("#mc-pin-editor").is_hidden(),
              "手机端连接弹层隐藏本机桌面回环专属的「修改/设置 PIN」「随机换一个」按钮")
        mpage.click("#mobile-connect-close")
        wait_state(mpage, "document.getElementById('mobile-connect-modal')"
                          ".classList.contains('hidden')")

        print("[10] 手机端设置（Item 112 三块）/ 极简图库路径 / 社媒直达 / 主题切换")
        mpage.click("#btn-mobile-settings")
        mpage.wait_for_selector("#mobile-settings-sheet", timeout=8000)
        msheet_titles = mpage.locator("#mobile-settings-sheet .settings-group-title").all_inner_texts()
        check(msheet_titles == ["外观与动效", "图库与扫描", "支持与联系作者"],
              "Item 112：手机设置 sheet 仅 3 块：外观与动效/图库与扫描/支持与联系作者（实际：%s）" % msheet_titles)
        msheet_text = mpage.inner_text("#mobile-settings-sheet")
        check("连接与信令" not in msheet_text and "扫码切换电脑" not in msheet_text
              and "退出连接" not in msheet_text and "下载手机版" not in msheet_text
              and mpage.locator("#mobile-settings-sheet [data-open-conn]").count() == 0
              and mpage.locator("#mobile-settings-sheet [data-conn-scan]").count() == 0
              and mpage.locator("#mobile-settings-sheet [data-open-connect-modal]").count() == 0
              and mpage.locator("#mobile-settings-sheet [data-open-qr]").count() == 0
              and mpage.locator("#mobile-settings-sheet [data-conn-disconnect]").count() == 0,
              "手机设置彻底移除连接与信令分组与全部连接项（统一收口在手机连接面板）")
        check(mpage.locator("#mobile-settings-sheet #mobile-library-path").count() == 0
              and mpage.locator("#mobile-settings-sheet #mobile-btn-open-library").count() == 0
              and mpage.locator("#mobile-settings-sheet .lib-path-tip").count() == 0
              and mpage.locator("#mobile-btn-pick-library").count() == 0
              and mpage.inner_text("#mobile-settings-lib-path") == str(mobile_lib.resolve())
              and mpage.inner_text("#mobile-btn-refresh").strip() == "扫描"
              and "手机端" in msheet_text,
              "手机设置移除「选择图库/取消图库/手动路径」，只保留当前路径文字 +「扫描」")
        mpage.evaluate("""() => {
          const ps = window.photoSorter;
          window.__mbStub = {};
          window.__origRefreshLib = ps.refreshLibrary;
          ps.refreshLibrary = async () => { window.__mbStub.scanned = true; };
        }""")
        mpage.click("#mobile-btn-refresh")
        wait_until(lambda: mpage.evaluate("!!window.__mbStub.scanned"),
                   5, "手机设置「扫描」按钮接线")
        check(mpage.evaluate("!!window.__mbStub.scanned"),
              "手机设置「扫描」调用 refreshLibrary")
        mpage.evaluate("""() => {
          window.photoSorter.refreshLibrary = window.__origRefreshLib;
        }""")
        check(mpage.locator("#mobile-settings-sheet .support-row").count() == 4
              and mpage.locator('#mobile-settings-sheet .support-row[data-support-sponsor]').count() == 1
              and mpage.locator('#mobile-settings-sheet .support-row [data-support-copy="https://github.com/kesvin1/photo-sorter"]').count() == 1
              and mpage.locator('#mobile-settings-sheet .support-row [data-support-copy="https://v.douyin.com/k4eGY_6oqoM/"]').count() == 1
              and mpage.locator('#mobile-settings-sheet .support-row [data-support-copy="3900956047"]').count() == 1
              and mpage.locator('#mobile-settings-sheet .support-row [data-support-direct]').count() == 2,
              "手机设置支持与联系作者：Star / 抖音 / QQ / 支持作者四行齐全，Star/抖音带「直达」按钮")
        mpage.click('#mobile-settings-sheet [data-theme-mode="dark"]')
        wait_state(mpage, "document.documentElement.getAttribute('data-theme') === 'dark'")
        check(mpage.evaluate("localStorage.getItem('ps_theme_mode')") == "dark",
              "手机设置 sheet 深色主题立即生效")
        mpage.click('#mobile-settings-sheet [data-theme-mode="light"]')
        wait_state(mpage, "document.documentElement.getAttribute('data-theme') === 'light'")
        check(mpage.evaluate("localStorage.getItem('ps_theme_mode')") == "light",
              "手机设置 sheet 浅色主题立即生效")
        mpage.click('#mobile-settings-sheet [data-theme-mode="auto"]')
        # 支持作者底部 sheet：显示 sponsor_qr.png（加载成功后移除占位卡）
        mpage.click('#mobile-settings-sheet .support-row[data-support-sponsor]')
        mpage.wait_for_selector("#mobile-sponsor-sheet", timeout=8000)
        mpage.wait_for_function(
            "() => { const img = document.querySelector('#mobile-sponsor-sheet .sponsor-qr-img');"
            " return !!(img && img.complete && img.naturalWidth > 0); }", timeout=12000)
        msponsor_state = mpage.evaluate(
            "() => { const img = document.querySelector('#mobile-sponsor-sheet .sponsor-qr-img');"
            " return {src: img ? img.getAttribute('src') : '', nw: img ? img.naturalWidth : 0,"
            " alt: img ? img.alt : '', rw: img ? Math.round(img.getBoundingClientRect().width) : 0,"
            " ph: !!document.querySelector('#mobile-sponsor-sheet .sponsor-placeholder')}; }")
        check(msponsor_state["src"].endswith("sponsor_qr.png")
              and msponsor_state["nw"] == 1216 and msponsor_state["alt"] == "微信赞赏码"
              and 0 < msponsor_state["rw"] <= 240 and not msponsor_state["ph"],
              "手机支持作者 sheet 显示 sponsor_qr.png（alt=微信赞赏码，自然宽 %s，渲染宽 %s）"
              % (msponsor_state["nw"], msponsor_state["rw"]))
        mpage.click("#sponsor-close-mobile")
        wait_state(mpage, "!document.getElementById('mobile-sponsor-sheet')")
        wait_state(mpage, "!document.getElementById('mobile-settings-sheet')")

        print("[11] 手机端鉴权后：新建分类 + 单张分类/撤回 + 多选批量分类/撤回")
        mpage.click('#card-grid .cat-card[data-kind="unclassified"]')
        mpage.wait_for_selector("#view-unclassified:not(.hidden)", timeout=8000)
        wait_state(mpage, "window.photoSorter.unclassified && "
                          "window.photoSorter.unclassified.items.length === 3")
        wait_state(mpage, "!document.getElementById('ps-grid-toolbar').classList.contains('hidden')")
        # 悬浮返回胶囊
        mpage.wait_for_selector("#mobile-back-pill:not(.hidden)", timeout=8000)
        check("返回" in mpage.inner_text("#mobile-back-pill"),
              "手机子视图显示悬浮返回胶囊")
        # 单张预览：分类 sheet 内新建分类 → POST /api/categories/add → 分类 → 撤回
        mpage.locator("#unclassified-grid .photo-card").first.click()
        mpage.wait_for_selector("#preview-modal:not(.hidden)", timeout=8000)
        mpage.wait_for_selector("#mobile-action-bar:not(.hidden)", timeout=6000)
        check(mpage.locator("#preview-save-as").is_hidden()
              and mpage.locator("#preview-reveal").is_hidden(),
              "手机端大图预览不显示桌面专属「另存为 / 打开所在位置」按钮")
        single_rel = mpage.evaluate(
            "window.photoSorter.preview.items[window.photoSorter.preview.cursor].rel")
        single_name = Path(single_rel).name
        mpage.click('#mobile-action-bar button[data-action="classify"]')
        mpage.wait_for_selector("#mobile-classify-sheet .ms-target", timeout=8000)
        ms_single_text = mpage.inner_text("#mobile-classify-sheet")
        check("归类到" in ms_single_text and "分类当前照片" in ms_single_text
              and "批量" not in ms_single_text,
              "手机单张打开归类弹层显示「归类到」/「分类当前照片」，不含「批量」")
        mpage.click("#mobile-classify-sheet #ms-add-category")
        mpage.wait_for_selector("#mobile-add-category-sheet", timeout=8000)
        mpage.fill("#mac-name", "风景")
        mpage.click("#mac-submit")
        wait_state(mpage,
                   "window.photoSorter.state.counts.categories.some(c => c.name === '风景')")
        check((mobile_lib / "风景").is_dir(), "手机端鉴权后新建分类成功（目录已创建）")
        mpage.wait_for_selector('#mobile-classify-sheet .ms-target[data-target="风景"]',
                                timeout=8000)
        mpage.click('#mobile-classify-sheet .ms-target[data-target="风景"]')
        wait_state(mpage, "window.photoSorter.state.counts.unclassified === 2")
        check((mobile_lib / "风景" / single_name).is_file(),
              "手机端单张预览分类 POST /api/classify 成功")
        mpage.click('#mobile-action-bar button[data-action="undo"]')
        wait_state(mpage, "window.photoSorter.state.counts.unclassified === 3")
        check(True, "手机端单张分类后 /api/undo 撤回成功")
        if mpage.locator("#preview-modal:not(.hidden)").count():
            mpage.click("#preview-close")
            wait_state(mpage,
                       "document.getElementById('preview-modal').classList.contains('hidden')")
        # 多选批量分类 → 人物（/api/classify-batch），再在预览里撤回整批
        mpage.wait_for_selector("#ps-grid-toolbar:not(.hidden)", timeout=6000)
        mpage.click("#ps-grid-select")
        wait_state(mpage, "window.photoSorter.multi === true")
        mcards = mpage.locator("#unclassified-grid .photo-card")
        mcards.nth(0).click()
        mcards.nth(1).click()
        check(mpage.evaluate("window.photoSorter.selection.length") == 2,
              "手机端网格多选可勾选 2 张照片")
        mpage.click("#ps-grid-classify")
        mpage.wait_for_selector('#mobile-classify-sheet .ms-target[data-target="人物"]',
                                timeout=8000)
        ms_multi_text = mpage.inner_text("#mobile-classify-sheet")
        check("批量归类（共 2 张）" in ms_multi_text,
              "手机多选 2 张打开归类弹层显示「批量归类（共 2 张）」")
        mpage.click('#mobile-classify-sheet .ms-target[data-target="人物"]')
        wait_state(mpage, "window.photoSorter.state.counts.unclassified === 1")
        check(len([p for p in (mobile_lib / "人物").iterdir() if p.is_file()]) == 2,
              "手机端多选批量分类 POST /api/classify-batch 移入 2 张")
        if mpage.evaluate("window.photoSorter.multi"):
            mpage.click("#ps-grid-select")
            wait_state(mpage, "window.photoSorter.multi === false")
        # 打开剩余照片预览 → 撤回刚才整批分类（/api/undo）
        mpage.locator("#unclassified-grid .photo-card").first.click()
        mpage.wait_for_selector("#preview-modal:not(.hidden)", timeout=8000)
        mpage.wait_for_selector('#mobile-action-bar button[data-action="undo"]', timeout=6000)
        mpage.click('#mobile-action-bar button[data-action="undo"]')
        wait_state(mpage, "window.photoSorter.state.counts.unclassified === 3")
        check(len([p for p in (mobile_lib / "人物").iterdir() if p.is_file()]) == 0,
              "手机端 /api/undo 撤回整批分类")
        if mpage.locator("#preview-modal:not(.hidden)").count():
            mpage.click("#preview-close")
            wait_state(mpage,
                       "document.getElementById('preview-modal').classList.contains('hidden')")

        print("[12] 手机端「开始分类」5 按钮快捷栏 + quick-buttons 契约")
        # 先在子视图用悬浮返回胶囊回到主画布，再点手机顶栏主操作「开始分类」进入分拣页
        if mpage.evaluate("window.photoSorter.view !== 'cards'"):
            mpage.click("#mobile-back-pill")
            mpage.wait_for_selector("#view-cards:not(.hidden)", timeout=8000)
        mpage.click("#btn-mobile-start")
        mpage.wait_for_selector("#view-sort:not(.hidden)", timeout=8000)
        wait_state(mpage, "window.photoSorter.view === 'sort' && window.photoSorter.sort && "
                          "window.photoSorter.sort.items.length === 3")
        mpage.wait_for_selector("#mobile-quick-buttons:not(.hidden)", timeout=8000)
        check(mpage.locator("#mobile-quick-buttons .quick-btn").count() == 5,
              "手机分拣页显示 5 个快捷分类按钮")
        # 绑定按钮 1 → 风景（点击未绑定按钮直接打开绑定 sheet），保存走 {buttons:[{key,target}]}
        mpage.locator('#mobile-quick-buttons .quick-btn[data-index="0"]').click()
        mpage.wait_for_selector("#mobile-quick-sheet .ms-target", timeout=8000)
        mpage.click('#mobile-quick-sheet #mqs-targets .ms-target[data-target="风景"]')
        mpage.click("#mqs-save")
        wait_state(mpage, "!document.getElementById('mobile-quick-sheet')")
        wait_until(lambda: len(mobile_state.config.mobile_quick_buttons) == 5, 8,
                   "quick-buttons 保存 5 个槽位")
        saved = mobile_state.config.mobile_quick_buttons
        check([b.get("key") for b in saved] == ["1", "2", "3", "4", "5"],
              "POST /api/mobile/quick-buttons 接受 {buttons:[{key:'1'..'5',target}]} 并回显 key")
        check(saved[0].get("target") == "风景"
              and all(saved[i].get("target") == "" for i in (1, 2, 3, 4)),
              "未绑定按钮以 key+空 target 占位保留（不回退/错位）")
        # Item 115：绑定动作区置顶 4 个系统动作（未分类/收藏夹/回收站/跳过）；绑定按钮 2 → 删除
        mpage.locator('#mobile-quick-buttons .quick-btn[data-index="1"]').click()
        mpage.wait_for_selector("#mobile-quick-sheet .ms-target", timeout=8000)
        action_opts = mpage.evaluate(
            "Array.from(document.querySelectorAll('#mobile-quick-sheet #mqs-actions .ms-target'))"
            ".map(b => b.dataset.target || '')")
        action_text = mpage.inner_text("#mobile-quick-sheet #mqs-actions")
        check(action_opts == ["__action:unclassified", "__action:favorite",
                              "__action:trash", "__action:skip"]
              and all(k in action_text for k in ("未分类", "收藏夹", "回收站", "跳过")),
              "手机 5 按钮绑定动作区置顶 4 项（未分类/收藏夹/回收站/跳过）：%s" % action_opts)
        mpage.click('#mobile-quick-sheet #mqs-actions .ms-target[data-target="__action:trash"]')
        mpage.click("#mqs-save")
        wait_state(mpage, "!document.getElementById('mobile-quick-sheet')")
        wait_until(lambda: mobile_state.config.mobile_quick_buttons[1].get("target")
                   == "__action:trash", 8, "quick-buttons 绑定删除动作")
        check(mobile_state.config.mobile_quick_buttons[1].get("target") == "__action:trash"
              and mobile_state.config.mobile_quick_buttons[1].get("label") == "删除",
              "5 按钮可绑定动作（__action:trash 删除）")
        # Item 112：绑定按钮 3 → __action:favorite，后端正式持久化回显（不再用 localStorage 兜底）
        mpage.locator('#mobile-quick-buttons .quick-btn[data-index="2"]').click()
        mpage.wait_for_selector("#mobile-quick-sheet .ms-target", timeout=8000)
        mpage.click('#mobile-quick-sheet #mqs-actions .ms-target[data-target="__action:favorite"]')
        mpage.click("#mqs-save")
        wait_state(mpage, "!document.getElementById('mobile-quick-sheet')")
        wait_until(lambda: mobile_state.config.mobile_quick_buttons[2].get("target")
                   == "__action:favorite", 8, "quick-buttons 绑定 __action:favorite 后端持久化")
        check(mobile_state.config.mobile_quick_buttons[2].get("target") == "__action:favorite"
              and mobile_state.config.mobile_quick_buttons[2].get("label") == "复制到收藏夹",
              "5 按钮可绑定 __action:favorite 并持久化到后端配置（label=复制到收藏夹）")
        check(mpage.evaluate("localStorage.getItem('ps_fav_binding_mobile')") is None,
              "手机快捷按钮收藏动作不再依赖 localStorage ps_fav_binding_mobile")
        # 点击按钮 1 分类当前照片 → /api/classify，再点底栏撤回
        rel_before = mpage.evaluate(
            "window.photoSorter.sort.items[window.photoSorter.sort.cursor].rel")
        name_before = Path(rel_before).name
        mpage.locator('#mobile-quick-buttons .quick-btn[data-index="0"]').click()
        wait_state(mpage, "window.photoSorter.state.counts.unclassified === 2")
        wait_until(lambda: (mobile_lib / "风景" / name_before).is_file(), 10,
                   "5 按钮分类落盘")
        check((mobile_lib / "风景" / name_before).is_file(),
              "点击快捷按钮 1 通过 POST /api/classify 分类当前照片")
        mpage.wait_for_selector('#mobile-action-bar button[data-action="undo"]', timeout=6000)
        mpage.click('#mobile-action-bar button[data-action="undo"]')
        wait_state(mpage, "window.photoSorter.state.counts.unclassified === 3")
        check((mobile_lib / rel_before).is_file(), "手机分拣页撤回快捷按钮分类")
        wait_state(mpage, "window.photoSorter.sort && !window.photoSorter.sort.busy", timeout=5000)
        # 点击按钮 2（__action:trash 删除）：当前照片移入内置回收站，可撤回
        mpage.evaluate(
            "async () => { const ps = window.photoSorter;"
            " for (let i = 0; i < 6 && ps.sort && ps.sort.cursor > 0; i += 1) await ps.moveSort(-1); }")
        wait_state(mpage, "window.photoSorter.sort.cursor === 0", timeout=5000)
        rel_del = mpage.evaluate(
            "window.photoSorter.sort.items[window.photoSorter.sort.cursor].rel")
        mpage.locator('#mobile-quick-buttons .quick-btn[data-index="1"]').click()
        wait_state(mpage, "window.photoSorter.state.counts.trash === 1")
        check(not (mobile_lib / rel_del).exists()
              and (mobile_lib / ".photo-sorter-trash" / "index.json").is_file(),
              "快捷按钮 2（__action:trash）把当前照片移入内置回收站")
        mpage.wait_for_selector('#mobile-action-bar button[data-action="undo"]', timeout=6000)
        mpage.click('#mobile-action-bar button[data-action="undo"]')
        wait_state(mpage, "window.photoSorter.state.counts.trash === 0")
        wait_until(lambda: (mobile_lib / rel_del).is_file(), 10,
                   "撤回快捷按钮删除")
        check((mobile_lib / rel_del).is_file(), "撤回手机快捷按钮删除后照片恢复")
        wait_state(mpage, "window.photoSorter.sort && !window.photoSorter.sort.busy", timeout=5000)
        # 点击按钮 3（__action:favorite）：触发 /api/favorite 复制进收藏夹并前进，原图保留，可撤回
        mpage.evaluate(
            "async () => { const ps = window.photoSorter;"
            " for (let i = 0; i < 6 && ps.sort && ps.sort.cursor > 0; i += 1) await ps.moveSort(-1); }")
        wait_state(mpage, "window.photoSorter.sort.cursor === 0", timeout=5000)
        rel_fav = mpage.evaluate(
            "window.photoSorter.sort.items[window.photoSorter.sort.cursor].rel")
        name_fav = Path(rel_fav).name
        mpage.locator('#mobile-quick-buttons .quick-btn[data-index="2"]').click()
        wait_until(lambda: (mobile_lib / "收藏夹" / name_fav).is_file(), 10,
                   "快捷按钮 3 复制收藏进收藏夹")
        wait_state(mpage, "window.photoSorter.state.counts.favorites === 1")
        check((mobile_lib / "收藏夹" / name_fav).is_file()
              and (mobile_lib / rel_fav).is_file()
              and mpage.evaluate("window.photoSorter.sort.cursor") == 1,
              "手机快捷按钮 __action:favorite 触发 /api/favorite 收藏并前进下一张（原图保留）")
        mpage.wait_for_selector('#mobile-action-bar button[data-action="undo"]', timeout=6000)
        mpage.click('#mobile-action-bar button[data-action="undo"]')
        wait_until(lambda: not (mobile_lib / "收藏夹" / name_fav).exists(), 10,
                   "撤回手机快捷按钮收藏副本")
        wait_state(mpage, "window.photoSorter.state.counts.favorites === 0")
        check((mobile_lib / rel_fav).is_file(), "撤回手机快捷按钮收藏后原图仍在")
        # 确认 /api/state 也回显 keyed mobile_quick_buttons（含删除/收藏，无旧 skip）
        state_qb = mpage.evaluate(
            "async () => (await (await fetch('/api/state')).json()).mobile_quick_buttons")
        check([b.get("key") for b in state_qb] == ["1", "2", "3", "4", "5"]
              and state_qb[0].get("target") == "风景"
              and state_qb[1].get("target") == "__action:trash"
              and state_qb[2].get("target") == "__action:favorite"
              and [b.get("target") for b in state_qb[3:]] == ["", ""],
              "/api/state 回显带 key 的 mobile_quick_buttons（已绑 3 个 + 2 个空占位）")

        print("[12b] 手机端真机反馈回归：创建图库/多级菜单/移动复制/底栏夹层/上滑收藏/时间线3列")
        # 分拣页底栏「关闭」返回主画布
        mpage.click('#mobile-action-bar button[data-action="close"]')
        mpage.wait_for_selector("#view-cards:not(.hidden)", timeout=8000)
        check(mpage.evaluate("window.photoSorter.view === 'cards'"),
              "手机分拣页底栏「关闭」返回主画布")

        # 1) 首页「＋ 创建图库」：父级锁定为一级图库（无），空名 inline 校验、重复名 inline 校验、创建成功
        check("＋ 创建图库" in mpage.inner_text("#btn-mobile-create-lib"),
              "主画布根视图入口叫「＋ 创建图库」")
        mpage.click("#btn-mobile-create-lib")
        mpage.wait_for_selector("#mobile-add-category-sheet", timeout=8000)
        check(mpage.inner_text("#mac-title") == "创建图库"
              and mpage.input_value("#mac-parent") == ""
              and mpage.locator("#mac-parent").is_disabled(),
              "首页点击「＋ 创建图库」打开表单，父级锁定为一级图库（无）")
        mpage.click("#mac-submit")
        wait_state(mpage, "(document.getElementById('mac-error').textContent || '')"
                          ".includes('请填写图库名称')")
        check("is-invalid" in (mpage.get_attribute("#mac-name", "class") or ""),
              "添加图库空名校验：inline 红字 + 输入框错误态")
        mpage.fill("#mac-name", "旅行")
        mpage.click("#mac-submit")
        wait_until(lambda: (mobile_lib / "旅行").is_dir(), 10, "添加一级图库落盘")
        wait_state(mpage, "!document.getElementById('mobile-add-category-sheet')")
        check("旅行" in [c["name"] for c in mpage.evaluate("window.photoSorter.state.categories")],
              "添加图库后 POST /api/categories/add 成功并刷新状态")
        mpage.click("#btn-mobile-create-lib")
        mpage.wait_for_selector("#mobile-add-category-sheet", timeout=8000)
        mpage.fill("#mac-name", "旅行")
        mpage.click("#mac-submit")
        wait_state(mpage, "(document.getElementById('mac-error').textContent || '')"
                          ".includes('已存在同名图库')")
        check("is-invalid" in (mpage.get_attribute("#mac-name", "class") or ""),
              "重复图库名 inline 报错并标红")
        mpage.click("#mac-cancel")
        wait_state(mpage, "!document.getElementById('mobile-add-category-sheet')")

        # 2) 图库内唯一「＋ 添加子图库」：父级锁定=当前打开图库（含多级），不会建到别处
        mpage.click('#card-grid .cat-card[data-kind="category"][data-dir="人物"]')
        mpage.wait_for_selector("#view-browse:not(.hidden)", timeout=8000)
        wait_state(mpage, "window.photoSorter.browse && window.photoSorter.browse.rel === '人物'")
        check(mpage.locator("#btn-add-subalbum:not(.hidden)").count() == 1
              and mpage.locator("#btn-mobile-create-subalbum").count() == 0
              and "＋ 添加子图库" in mpage.inner_text("#btn-add-subalbum"),
              "图库内只保留一个「＋ 添加子图库」，不再出现「创建子图库」重复按钮")
        mpage.click("#btn-add-subalbum")
        mpage.wait_for_selector("#mobile-add-category-sheet", timeout=8000)
        check(mpage.inner_text("#mac-title") == "添加子图库"
              and mpage.input_value("#mac-parent") == "人物"
              and mpage.locator("#mac-parent").is_disabled(),
              "图库内点「＋ 添加子图库」自动锁定当前父级 人物")
        mpage.fill("#mac-name", "家人")
        mpage.click("#mac-submit")
        wait_until(lambda: (mobile_lib / "人物" / "家人").is_dir(), 10, "添加二级子图库落盘")
        wait_state(mpage, "!document.getElementById('mobile-add-category-sheet')")
        mpage.wait_for_selector('#browse-dirs .cat-card[data-dir="人物/家人"]', timeout=8000)
        mpage.click('#browse-dirs .cat-card[data-dir="人物/家人"]')
        wait_state(mpage, "window.photoSorter.browse && window.photoSorter.browse.rel === '人物/家人'")
        mpage.click("#btn-add-subalbum")
        mpage.wait_for_selector("#mobile-add-category-sheet", timeout=8000)
        check(mpage.inner_text("#mac-title") == "添加子图库"
              and mpage.input_value("#mac-parent") == "人物/家人"
              and mpage.locator("#mac-parent").is_disabled(),
              "多级图库 人物/家人 内点「＋ 添加子图库」锁定完整父路径（不回退到一级）")
        mpage.fill("#mac-name", "小孩")
        mpage.click("#mac-submit")
        wait_until(lambda: (mobile_lib / "人物" / "家人" / "小孩").is_dir(), 10,
                   "多级 parent 添加三级子图库落盘")
        wait_state(mpage, "!document.getElementById('mobile-add-category-sheet')")
        check(not (mobile_lib / "人物" / "小孩").exists()
              and not (mobile_lib / "小孩").exists(),
              "子图库只建在当前图库 人物/家人 下，不乱建到别处")
        targets_now = mpage.evaluate(
            "async () => (await (await fetch('/api/targets')).json()).targets.map(t => t.path)")
        check(all(p in targets_now for p in ("人物/家人", "人物/家人/小孩", "风景", "旅行")),
              "多级子图库均出现在 /api/targets 中")

        # 3) 未分类预览：多级菜单单张 move + 底栏（无上下张，撤回/关闭）+ 夹层
        for _ in range(5):
            if mpage.evaluate("window.photoSorter.view === 'cards'"):
                break
            mpage.click("#mobile-back-pill")
            mpage.wait_for_timeout(320)
        mpage.wait_for_selector("#view-cards:not(.hidden)", timeout=8000)
        mpage.click('#card-grid .cat-card[data-kind="unclassified"]')
        mpage.wait_for_selector("#view-unclassified:not(.hidden)", timeout=8000)
        wait_state(mpage, "window.photoSorter.unclassified && "
                          "window.photoSorter.unclassified.items.length === 3")
        mpage.locator("#unclassified-grid .photo-card").first.click()
        mpage.wait_for_selector("#preview-modal:not(.hidden)", timeout=8000)
        mpage.wait_for_selector("#mobile-action-bar:not(.hidden)", timeout=6000)
        photo1_rel = mpage.evaluate(
            "window.photoSorter.preview.items[window.photoSorter.preview.cursor].rel")
        photo1_name = Path(photo1_rel).name
        bar_actions = mpage.evaluate(
            "Array.from(document.querySelectorAll('#mobile-action-bar button[data-action]'))"
            ".map(b => b.dataset.action)")
        check(bar_actions == ["classify", "download", "favorite", "rename",
                              "info", "delete", "undo", "close"],
              "手机大图底栏为分类/下载/收藏/重命名/信息/删除/撤回/关闭（无上下张）：%s" % bar_actions)
        check(mpage.locator('#mobile-action-bar button[data-action="prev"]').count() == 0
              and mpage.locator('#mobile-action-bar button[data-action="next"]').count() == 0,
              "手机大图底栏不再有上一张/下一张按钮")
        check(mpage.locator("#mobile-action-bar button#preview-close").count() == 1
              and mpage.locator("#mobile-action-bar button#preview-close").get_attribute("data-action") == "close",
              "手机大图 #preview-close 指向底栏关闭按钮")
        check(mpage.locator("#preview-modal .preview-head-actions").evaluate("e => e.children.length") == 0,
              "手机大图顶部操作区收起（仅保留文件名/张数/来源）")
        check(mpage.locator("#preview-switch-bar").is_visible()
              and mpage.locator("#preview-switch-sort").is_visible()
              and mpage.locator("#preview-switch-quickbind").is_visible(),
              "手机大图显示「开始分类 + 自定义图库」夹层栏")

        mpage.click('#mobile-action-bar button[data-action="classify"]')
        mpage.wait_for_selector("#mobile-classify-sheet .ms-target", timeout=8000)
        check(mpage.locator("#ms-modes button[data-mode='move']").is_enabled()
              and mpage.locator("#ms-modes button[data-mode='copy']").is_disabled(),
              "未分类来源分类弹层只允许 move（copy 按钮禁用）")
        # Item 115：根级置顶未分类/收藏夹/回收站/跳过；Item 116 补充：左右拆分单层下钻（左直接归类，右 › 换下一级）
        check(mpage.locator("#ms-pinned").is_visible()
              and mpage.locator("#ms-pinned-targets .ms-pinned-row.is-system").count() == 4
              and mpage.locator("#ms-crumbs").is_hidden(),
              "手机分类菜单根级置顶四大系统库，隐藏旧多级面包屑")
        check(mpage.locator('#mobile-classify-sheet .ms-target[data-target="人物"]').count() == 1
              and mpage.locator('#mobile-classify-sheet .ms-drill[data-drill="人物"]').count() == 1
              and mpage.locator('#mobile-classify-sheet .ms-target[data-target="人物/家人"]').count() == 0,
              "手机分类弹层：一级行左区可点击直接归类，有子图库的右侧显示 ›，不展开缩进套娃树")
        mpage.click('#mobile-classify-sheet .ms-drill[data-drill="人物"]')
        mpage.wait_for_selector('#mobile-classify-sheet .ms-target[data-target="人物/家人"]',
                                timeout=8000)
        check(mpage.locator("#ms-pinned").is_hidden()
              and mpage.locator('#mobile-classify-sheet .ms-target[data-target="人物/家人/小孩"]').count() == 0
              and mpage.locator('#mobile-classify-sheet .ms-target[data-target="风景"]').count() == 0
              and mpage.locator("#ms-up").is_visible()
              and "返回上一级" in mpage.inner_text("#ms-up")
              and mpage.locator('#mobile-classify-sheet .ms-drill[data-drill="人物/家人"]').count() == 1,
              "手机分类弹层：点 › 原地替换为人物下一级列表，顶部出现「← 返回上一级」")
        mpage.click('#mobile-classify-sheet .ms-drill[data-drill="人物/家人"]')
        mpage.wait_for_selector('#mobile-classify-sheet .ms-target[data-target="人物/家人/小孩"]',
                                timeout=8000)
        check(mpage.locator("#ms-up").is_visible()
              and mpage.locator('#mobile-classify-sheet .ms-target[data-target="人物/家人"]').count() == 0,
              "手机分类弹层：继续点 › 原地进入人物/家人下一级（单层列表）")
        mpage.click("#ms-up")
        mpage.wait_for_selector('#mobile-classify-sheet .ms-target[data-target="人物/家人"]',
                                timeout=5000)
        check(mpage.locator('#mobile-classify-sheet .ms-target[data-target="人物/家人/小孩"]').count() == 0,
              "手机分类弹层：「← 返回上一级」回到人物级列表")
        mpage.click('#mobile-classify-sheet .ms-drill[data-drill="人物/家人"]')
        mpage.wait_for_selector('#mobile-classify-sheet .ms-target[data-target="人物/家人/小孩"]',
                                timeout=8000)
        # 点左侧主区（不是右侧 ›）：直接归类到该级图库
        mpage.click('#mobile-classify-sheet .ms-target[data-target="人物/家人/小孩"]')
        wait_until(lambda: (mobile_lib / "人物" / "家人" / "小孩" / photo1_name).is_file(), 12,
                   "多级菜单单张 move 落盘")
        wait_state(mpage, "window.photoSorter.state.counts.unclassified === 2")
        check((mobile_lib / "人物" / "家人" / "小孩" / photo1_name).is_file(),
              "多级菜单单张 move 归类到 人物/家人/小孩 成功")
        mpage.click('#mobile-action-bar button[data-action="close"]')
        wait_state(mpage, "document.getElementById('preview-modal').classList.contains('hidden')")

        # 4) 文件夹来源：真实点击顶栏「开始分类」进入当前文件夹流（不拦截）
        for _ in range(4):
            if mpage.evaluate("window.photoSorter.view === 'cards'"):
                break
            mpage.click("#mobile-back-pill")
            mpage.wait_for_timeout(320)
        mpage.wait_for_selector("#view-cards:not(.hidden)", timeout=8000)
        mpage.click('#card-grid .cat-card[data-kind="category"][data-dir="人物"]')
        mpage.wait_for_selector("#view-browse:not(.hidden)", timeout=8000)
        wait_state(mpage, "window.photoSorter.browse && window.photoSorter.browse.rel === '人物'")
        mpage.click('#browse-dirs .cat-card[data-dir="人物/家人"]')
        wait_state(mpage, "window.photoSorter.browse && window.photoSorter.browse.rel === '人物/家人'")
        mpage.click('#browse-dirs .cat-card[data-dir="人物/家人/小孩"]')
        wait_state(mpage, "window.photoSorter.browse && window.photoSorter.browse.rel === '人物/家人/小孩'")
        mpage.wait_for_selector("#browse-photos .photo-card", timeout=8000)
        mpage.wait_for_function(
            "() => { const img = document.querySelector('#browse-photos .photo-card img');"
            " return !!(img && img.complete && img.naturalWidth > 0); }", timeout=10000)
        # 子视图顶栏隐藏，文件夹页真实可见的「开始分类」是分类视图头部的 #btn-browse-sort
        mpage.click("#btn-browse-sort")
        mpage.wait_for_selector("#view-sort:not(.hidden)", timeout=8000)
        wait_state(mpage, "window.photoSorter.view === 'sort' && window.photoSorter.sort && "
                          "window.photoSorter.sort.source && "
                          "window.photoSorter.sort.source.kind === 'dir'")
        wait_state(mpage, "document.getElementById('sort-stage').classList.contains('has-track')")
        sort_track = mpage.evaluate("""() => {
          const stage = document.getElementById('sort-stage');
          const img = document.getElementById('sort-img');
          const sl = Array.from(stage.querySelectorAll('.prerender-slide'))
            .find((e) => e.dataset.offset === '0');
          return { hasTrack: stage.classList.contains('has-track'),
            hiddenImgHasSrc: img.hasAttribute('src'),
            slide: !!sl,
            placeholder: sl ? sl.style.getPropertyValue('--ps-slide-placeholder') : '' };
        }""")
        check(sort_track["hasTrack"] and not sort_track["hiddenImgHasSrc"] and sort_track["slide"],
              "手机开始分类 has-track 时被隐藏的 #sort-img 不重复赋 /api/file src，预渲染 slide 已就位")
        check("/api/thumb" in sort_track["placeholder"],
              "开始分类预渲染 slide 首帧复用网格缩略图占位（%s）" % sort_track["placeholder"][:80])
        check(mpage.evaluate("window.photoSorter.sort.source.rel") == "人物/家人/小孩"
              and mpage.evaluate("window.photoSorter.sort.items.length") == 1,
              "文件夹内真实点击「开始分类」进入当前文件夹流（不拦截）")
        check(mpage.locator("#mobile-sort-mode-btn").is_visible()
              and "移动" in mpage.inner_text("#mobile-sort-mode-btn"),
              "文件夹分拣顶栏显示移动/复制模式切换按钮")
        mpage.click("#mobile-sort-mode-btn")
        wait_state(mpage, "window.photoSorter.sort.mode === 'copy'")
        check("复制" in mpage.inner_text("#mobile-sort-mode-btn"),
              "分拣顶栏模式按钮可切换为复制到")
        mpage.click('#mobile-action-bar button[data-action="close"]')
        mpage.wait_for_selector("#view-browse:not(.hidden)", timeout=8000)
        wait_state(mpage, "window.photoSorter.browse && window.photoSorter.browse.rel === '人物/家人/小孩'")

        # 5) 文件夹大图：夹层自定义图库 5 槽位 / 单张 copy / 夹层切 5 按钮 / 上滑收藏
        mpage.wait_for_function(
            "() => { const img = document.querySelector('#browse-photos .photo-card img');"
            " return !!(img && img.complete && img.naturalWidth > 0); }", timeout=10000)
        mpage.click("#browse-photos .photo-card")
        mpage.wait_for_selector("#preview-modal:not(.hidden)", timeout=8000)
        mpage.wait_for_selector("#mobile-action-bar:not(.hidden)", timeout=6000)
        wait_state(mpage, "document.querySelector('#preview-modal .preview-stage').classList.contains('has-track')")
        preview_track = mpage.evaluate("""() => {
          const stage = document.querySelector('#preview-modal .preview-stage');
          const sl = Array.from(stage.querySelectorAll('.prerender-slide'))
            .find((e) => e.dataset.offset === '0');
          const hiddenImg = document.getElementById('preview-img');
          return { hasTrack: stage.classList.contains('has-track'),
            hiddenImgHasSrc: hiddenImg.hasAttribute('src'),
            slide: !!sl,
            placeholder: sl ? sl.style.getPropertyValue('--ps-slide-placeholder') : '' };
        }""")
        check(preview_track["hasTrack"] and not preview_track["hiddenImgHasSrc"] and preview_track["slide"],
              "手机预览 has-track 时被隐藏的 #preview-img 不重复赋 /api/file src，预渲染 slide 已就位")
        check("/api/thumb" in preview_track["placeholder"],
              "预览预渲染 slide 首帧复用网格缩略图占位（%s）" % preview_track["placeholder"][:80])
        check(mpage.locator("#preview-switch-bar").is_visible(),
              "文件夹大图显示夹层栏")
        mpage.click("#preview-switch-quickbind")
        mpage.wait_for_selector("#mobile-quick-sheet .mqs-slot-tab", timeout=8000)
        check(mpage.locator("#mobile-quick-sheet .mqs-slot-tab").count() == 5,
              "大图夹层「自定义图库」打开 5 槽位快捷绑定 sheet")
        mpage.click("#mqs-cancel")
        wait_state(mpage, "!document.getElementById('mobile-quick-sheet')")
        check(mpage.locator("#preview-modal").is_visible(),
              "取消自定义图库绑定后仍在大图")

        mpage.click('#mobile-action-bar button[data-action="classify"]')
        mpage.wait_for_selector("#mobile-classify-sheet .ms-target", timeout=8000)
        check(mpage.locator("#ms-modes button[data-mode='move']").is_enabled()
              and mpage.locator("#ms-modes button[data-mode='copy']").is_enabled(),
              "分类文件夹来源支持 move/copy 两种模式")
        mpage.click("#ms-modes button[data-mode='copy']")
        wait_state(mpage, "document.querySelector('#ms-modes button[data-mode=\"copy\"]')"
                          ".classList.contains('is-active')")
        mpage.click('#mobile-classify-sheet .ms-target[data-target="风景"]')
        wait_until(lambda: (mobile_lib / "风景" / photo1_name).is_file(), 12,
                   "单张 copy 到 风景 落盘")
        check((mobile_lib / "人物" / "家人" / "小孩" / photo1_name).is_file()
              and (mobile_lib / "风景" / photo1_name).is_file(),
              "单张 copy 保留原图并在 风景 生成副本")
        wait_state(mpage, "window.photoSorter.state.counts.total === 4")

        # 夹层「开始分类」→ 分拣页 5 按钮 → 底栏关闭回大图并恢复夹层
        check(mpage.locator("#preview-switch-bar").is_visible(), "复制后仍在大图夹层")
        mpage.click("#preview-switch-sort")
        mpage.wait_for_selector("#view-sort:not(.hidden)", timeout=8000)
        wait_state(mpage, "window.photoSorter.view === 'sort' && window.photoSorter.sort && "
                          "window.photoSorter.sort.source && "
                          "window.photoSorter.sort.source.kind === 'dir'")
        mpage.wait_for_selector("#mobile-quick-buttons:not(.hidden)", timeout=8000)
        check(mpage.locator("#mobile-quick-buttons .quick-btn").count() == 5,
              "大图夹层「开始分类」进入分拣页并显示 5 个快捷按钮")
        mpage.click('#mobile-action-bar button[data-action="close"]')
        mpage.wait_for_selector("#preview-modal:not(.hidden)", timeout=8000)
        mpage.wait_for_selector("#preview-switch-bar", timeout=5000)
        check(mpage.locator("#preview-switch-bar").is_visible(),
              "分拣页关闭后回到大图并恢复夹层")

        # 大图舞台上滑 50px+ 触发 POST /api/favorite（收藏副本进收藏夹）
        stage_box = mpage.locator("#preview-modal .preview-stage").bounding_box()
        check(bool(stage_box), "大图舞台可见可定位")
        if stage_box:
            cx = stage_box["x"] + stage_box["width"] / 2.0
            cy = stage_box["y"] + stage_box["height"] * 0.62
            mpage.mouse.move(cx, cy)
            mpage.mouse.down()
            mpage.mouse.move(cx, cy - 90, steps=6)
            mpage.mouse.up()
        wait_until(lambda: mobile_state.counts()["favorites"] == 1, 12,
                   "大图上滑触发 /api/favorite 收藏")
        check((mobile_lib / "收藏夹" / photo1_name).is_file()
              and (mobile_lib / "人物" / "家人" / "小孩" / photo1_name).is_file(),
              "上滑收藏副本进 收藏夹/ 且原图保留")
        fav_toast = (mpage.inner_text("#toast-wrap .toast")
                     if mpage.locator("#toast-wrap .toast").count() else "")
        check("已收藏" in fav_toast, "上滑收藏提示已收藏（%s）" % fav_toast[:30])
        # Item 113：已收藏后再上滑 → 提示「已在收藏夹中」，不重复复制 (2).jpg、不打 /api/unfavorite
        mpage.wait_for_timeout(420)
        if stage_box:
            mpage.mouse.move(cx, cy)
            mpage.mouse.down()
            mpage.mouse.move(cx, cy - 90, steps=6)
            mpage.mouse.up()
        wait_until(lambda: mpage.locator("#toast-wrap .toast").count() > 0
                   and "已在收藏夹中" in mpage.inner_text("#toast-wrap .toast"), 8,
                   "再次上滑提示已在收藏夹中")
        check(mobile_state.counts()["favorites"] == 1,
              "再次上滑不重复增加收藏数量")
        fav_files = sorted(p.name for p in (mobile_lib / "收藏夹").iterdir())
        check(fav_files == [photo1_name],
              "再次上滑不生成 xxx (2).jpg 副本（实际：%s）" % fav_files)
        check(not any("/api/unfavorite" in u for u in mobile_requests),
              "取消收藏路径不再请求不存在的 /api/unfavorite")
        # 撤回上滑收藏，再撤回之前的单张复制副本
        mpage.click('#mobile-action-bar button[data-action="undo"]')
        wait_until(lambda: mobile_state.counts()["favorites"] == 0, 10, "撤回上滑收藏副本")
        check(not (mobile_lib / "收藏夹" / photo1_name).exists()
              and (mobile_lib / "风景" / photo1_name).is_file(),
              "撤回上滑收藏只删 收藏夹/ 副本")
        mpage.click('#mobile-action-bar button[data-action="undo"]')
        wait_until(lambda: not (mobile_lib / "风景" / photo1_name).exists(), 10,
                   "撤回单张复制副本")
        wait_state(mpage, "window.photoSorter.state.counts.total === 3")
        check((mobile_lib / "人物" / "家人" / "小孩" / photo1_name).is_file(),
              "撤回单张 copy 后原图仍在多级子图库")

        # 6) 文件夹网格多选 copy → 旅行 → 预览撤回，再撤回最初的 move 恢复未分类
        mpage.click('#mobile-action-bar button[data-action="close"]')
        wait_state(mpage, "document.getElementById('preview-modal').classList.contains('hidden')")
        mpage.wait_for_selector("#ps-grid-toolbar:not(.hidden)", timeout=6000)
        mpage.click("#ps-grid-select")
        wait_state(mpage, "window.photoSorter.multi === true")
        mpage.locator("#browse-photos .photo-card").first.click()
        check(mpage.evaluate("window.photoSorter.selection.length") == 1,
              "文件夹网格多选可勾选 1 张")
        mpage.click("#ps-grid-classify")
        mpage.wait_for_selector("#mobile-classify-sheet .ms-target", timeout=8000)
        mpage.click("#ms-modes button[data-mode='copy']")
        wait_state(mpage, "document.querySelector('#ms-modes button[data-mode=\"copy\"]')"
                          ".classList.contains('is-active')")
        mpage.click('#mobile-classify-sheet .ms-target[data-target="旅行"]')
        wait_until(lambda: (mobile_lib / "旅行" / photo1_name).is_file(), 12,
                   "多选 copy 到 旅行 落盘")
        check((mobile_lib / "人物" / "家人" / "小孩" / photo1_name).is_file()
              and (mobile_lib / "旅行" / photo1_name).is_file(),
              "多选 copy 保留原图并在 旅行 生成副本")
        if mpage.evaluate("window.photoSorter.multi"):
            mpage.click("#ps-grid-select")
            wait_state(mpage, "window.photoSorter.multi === false")
        mpage.locator("#browse-photos .photo-card").first.click()
        mpage.wait_for_selector("#preview-modal:not(.hidden)", timeout=8000)
        mpage.click('#mobile-action-bar button[data-action="undo"]')
        wait_until(lambda: not (mobile_lib / "旅行" / photo1_name).exists(), 10,
                   "撤回多选复制到 旅行")
        wait_state(mpage, "window.photoSorter.state.counts.total === 3")
        mpage.click('#mobile-action-bar button[data-action="undo"]')
        wait_until(lambda: (mobile_lib / photo1_name).is_file(), 12,
                   "撤回多级移动恢复原图")
        wait_state(mpage, "window.photoSorter.state.counts.unclassified === 3")
        check((mobile_lib / photo1_name).is_file()
              and not (mobile_lib / "人物" / "家人" / "小孩" / photo1_name).exists(),
              "撤回多级 move 后原图回到未分类")
        if mpage.locator("#preview-modal:not(.hidden)").count():
            mpage.click('#mobile-action-bar button[data-action="close"]')
            wait_state(mpage, "document.getElementById('preview-modal').classList.contains('hidden')")

        # 7) 虚拟图库「时间」维度：手机 3 列紧凑网格（无横向溢出）+ 开始分类仅复制 mode=copy
        for _ in range(5):
            if mpage.evaluate("window.photoSorter.view === 'cards'"):
                break
            mpage.click("#mobile-back-pill")
            mpage.wait_for_timeout(320)
        mpage.wait_for_selector("#view-cards:not(.hidden)", timeout=8000)
        check(mpage.locator('#card-grid .cat-card[data-kind="timeline"]').count() == 0
              and mpage.locator('#card-grid .cat-card[data-kind="vlibrary"]').count() == 1,
              "手机主画布不再有独立时间分类卡，改为虚拟图库卡（Item 110）")
        mpage.click('#card-grid .cat-card[data-kind="vlibrary"]')
        mpage.wait_for_selector("#view-vlibrary:not(.hidden)", timeout=8000)
        wait_state(mpage, "window.photoSorter.vlib && window.photoSorter.vlib.facet === 'time'")
        mpage.wait_for_selector("#view-timeline:not(.hidden)", timeout=8000)
        mpage.wait_for_selector("#view-timeline .photo-grid .photo-card", timeout=10000)
        tl_cols = mpage.evaluate(
            "getComputedStyle(document.querySelector('#view-timeline .photo-grid'))"
            ".gridTemplateColumns.split(' ').filter(Boolean).length")
        check(tl_cols == 3, "手机虚拟图库时间维度照片网格为 3 列（实际 %d）" % tl_cols)
        check(mpage.evaluate("document.documentElement.scrollWidth <= window.innerWidth + 1"),
              "手机虚拟图库时间维度 3 列无横向溢出")
        mpage.click("#btn-timeline-sort")
        mpage.wait_for_selector("#view-sort:not(.hidden)", timeout=8000)
        wait_state(mpage, "window.photoSorter.view === 'sort' && window.photoSorter.sort && "
                          "window.photoSorter.sort.source && "
                          "window.photoSorter.sort.source.kind === 'timeline'")
        check(mpage.evaluate("window.photoSorter.sort.mode") == "copy",
              "从虚拟图库时间维度开始分类默认为 mode=copy（仅复制）")
        check(mpage.locator("#mobile-sort-mode-btn").is_visible()
              and "仅复制" in mpage.inner_text("#mobile-sort-mode-btn"),
              "手机分拣顶栏显示「仅复制」（实际：%s）"
              % mpage.inner_text("#mobile-sort-mode-btn").strip())
        mpage.click('#mobile-action-bar button[data-action="close"]')
        mpage.wait_for_selector("#view-vlibrary:not(.hidden)", timeout=8000)
        mpage.wait_for_selector("#view-timeline:not(.hidden)", timeout=8000)
        mpage.click("#mobile-back-pill")
        mpage.wait_for_selector("#view-cards:not(.hidden)", timeout=8000)

        # 8) 首页真实点击「开始分类」→ 自动进入未分类流（3 张，不拦截）
        mpage.click("#btn-mobile-start")
        mpage.wait_for_selector("#view-sort:not(.hidden)", timeout=8000)
        wait_state(mpage, "window.photoSorter.view === 'sort' && window.photoSorter.sort && "
                          "window.photoSorter.sort.source && "
                          "window.photoSorter.sort.source.kind === 'unclassified'")
        check(mpage.evaluate("window.photoSorter.sort.items.length") == 3,
              "首页真实点击「开始分类」自动进入未分类流（3 张，不拦截）")
        mpage.click('#mobile-action-bar button[data-action="close"]')
        mpage.wait_for_selector("#view-cards:not(.hidden)", timeout=8000)

        print("[13] 手机相册备份：uri 保留 + 原生流式上传 + 单选择器 + crypto.subtle 兜底")
        backup_src = tmp / "backup-src"
        backup_src.mkdir()
        make_photo(backup_src / "cam1.png", (11, 120, 220), datetime(2026, 7, 1, 9, 0), fmt="PNG")
        make_photo(backup_src / "cam2.png", (220, 90, 30), datetime(2026, 7, 2, 9, 0), fmt="PNG")
        make_photo(backup_src / "pick1.png", (30, 200, 120), datetime(2026, 7, 3, 9, 0), fmt="PNG")
        make_photo(backup_src / "proxy1.png", (90, 40, 180), datetime(2026, 7, 4, 9, 0), fmt="PNG")
        make_photo(backup_src / "fallback1.jpg", (180, 180, 20), datetime(2026, 7, 5, 9, 0), fmt="JPEG")
        shutil.copyfile(backup_src / "fallback1.jpg", backup_src / "fallback2.jpg")

        def _backup_cfg(path, uri, album):
            raw = path.read_bytes()
            return {
                "uri": uri, "name": path.name, "size": len(raw), "album": album,
                "mime": "image/png" if path.suffix.lower() == ".png" else "image/jpeg",
                "sha256": hashlib.sha256(raw).hexdigest(),
                "b64": base64.b64encode(raw).decode("ascii"),
            }

        cam1_cfg = _backup_cfg(backup_src / "cam1.png",
                               "content://media/external/images/media/1", "相机")
        cam2_cfg = _backup_cfg(backup_src / "cam2.png",
                               "content://media/external/images/media/2", "相机")
        pick1_cfg = _backup_cfg(backup_src / "pick1.png",
                                "content://media/external/images/media/3", "手动选择")
        proxy1_cfg = _backup_cfg(backup_src / "proxy1.png",
                                 "content://media/external/images/media/4", "相机")
        sha1, sha2, sha3, sha4 = (cam1_cfg["sha256"], cam2_cfg["sha256"],
                                  pick1_cfg["sha256"], proxy1_cfg["sha256"])
        sha_fb = hashlib.sha256((backup_src / "fallback1.jpg").read_bytes()).hexdigest()

        lan_token = mpage.evaluate("localStorage.getItem('ps_lan_token') || ''")
        mpage.evaluate(r"""(cfg) => {
          const itemFor = (o) => ({
            uri: o.uri, name: o.name, size: o.size, album: o.album, source: o.album,
            mime: o.mime, sha256: o.sha256, mtime: 1780000000000,
          });
          const cam1 = itemFor(cfg.cam1), cam2 = itemFor(cfg.cam2);
          const pick1 = itemFor(cfg.pick1), proxy1 = itemFor(cfg.proxy1);
          const byUri = {};
          byUri[cam1.uri] = cfg.cam1; byUri[cam2.uri] = cfg.cam2;
          byUri[pick1.uri] = cfg.pick1; byUri[proxy1.uri] = cfg.proxy1;
          window.__backupMock = {
            uploadCalls: [], pickCalls: 0, albumCalls: 0,
            camItems: [cam1, cam2], pickItem: pick1, proxyItem: proxy1, byUri,
          };
          window.PhotoSorterAndroid = {
            listMediaAlbums() {
              window.__backupMock.albumCalls += 1;
              return JSON.stringify({ ok: true, albums: [
                { bucketId: '100', name: '相机', source: '相机', bucketName: 'Camera', count: 2 },
                { bucketId: '200', name: '截图', source: '截图', bucketName: 'Screenshots', count: 0 },
              ]});
            },
            listAlbumMedia(album) {
              if (String(album) === '相机') {
                return JSON.stringify({ ok: true, items: window.__backupMock.camItems });
              }
              return JSON.stringify({ ok: true, items: [] });
            },
            scanAlbumItems() {
              return JSON.stringify({ ok: true, items: window.__backupMock.camItems });
            },
            pickMediaFiles() {
              window.__backupMock.pickCalls += 1;
              return JSON.stringify({ ok: true, started: true });
            },
            uploadMediaItem(uri, targetUrl, headersJson) {
              const rec = {
                uri, targetUrl, headers: JSON.parse(headersJson || '{}'),
                mode: (window.P2PClient && window.P2PClient.current
                  && window.P2PClient.current.mode) || '',
              };
              window.__backupMock.uploadCalls.push(rec);
              const it = window.__backupMock.byUri[uri];
              if (!it) return Promise.resolve(JSON.stringify({ ok: false, error: 'not_found_uri' }));
              const bin = atob(it.b64);
              const bytes = new Uint8Array(bin.length);
              for (let i = 0; i < bin.length; i += 1) bytes[i] = bin.charCodeAt(i);
              const headers = Object.assign({}, rec.headers);
              headers['X-PhotoSorter'] = headers['X-PhotoSorter'] || '1';
              if (!headers['Content-Type']) headers['Content-Type'] = it.mime;
              if (!headers['X-PS-Filename']) headers['X-PS-Filename'] = it.name;
              if (!headers['X-PS-Source']) headers['X-PS-Source'] = encodeURIComponent(it.album || '手动选择');
              return window.fetch(targetUrl, {
                method: 'POST', headers, body: bytes, cache: 'no-store',
              }).then(async (res) => {
                let data = null;
                try { data = await res.json(); } catch (_) { data = null; }
                if (!data || typeof data !== 'object') {
                  data = { ok: res.ok, error: 'HTTP ' + res.status };
                }
                if (!res.ok && data.ok !== false) data.ok = false;
                if (!('http_status' in data)) data.http_status = res.status;
                return JSON.stringify(data);
              }).catch((e) => JSON.stringify({
                ok: false, error: 'upload_failed', message: String(e && e.message ? e.message : e),
              }));
            },
          };
          const P = window.P2PClient;
          P.current = {
            mode: 'direct', directBase: location.origin, directUrl: location.origin,
            directToken: localStorage.getItem('ps_lan_token') || '',
            connected: true, authOk: true,
          };
          P.connectionInfo = () => ({ state: 'direct', kind: 'lan', mode: 'ok', text: '局域网直连' });
          P.getState = () => ({ mode: 'direct' });
          P.isReadonly = () => false;
          return true;
        }""", {"cam1": cam1_cfg, "cam2": cam2_cfg, "pick1": pick1_cfg, "proxy1": proxy1_cfg})
        check(bool(lan_token), "手机端已持有 LAN Bearer token")

        check(mpage.evaluate(
            "window.PSMobile.normalizeBackupEntries(JSON.stringify({ok:true,items:[{"
            "uri:'content://media/external/images/media/1',name:'cam1.png',size:123,"
            "sha256:'%s',album:'相机',mime:'image/png'}]}))[0].uri" % sha1)
              == "content://media/external/images/media/1",
              "normalizeBackupEntries 保留 Android 返回的 item.uri")

        # Item 113+114：手机端首页无需打开设置即可直接看到并点击「📷 相册备份」
        check(mpage.locator("#mobile-home-backup-entry").is_visible(),
              "手机端主画布首页直接展示「📷 相册备份」入口卡片")
        home_card_text = mpage.inner_text("#mobile-home-backup-entry")
        home_status_text = mpage.inner_text("#home-backup-status")
        check("相册备份" in home_card_text and "📷" in home_card_text
              and "未开启自动备份" in home_status_text
              and ("点击一键备份" in home_status_text or "选相册" in home_status_text),
              "首页备份卡片展示「📷 相册备份」与当前状态（实际：%s）" % home_status_text)
        mpage.click("#mobile-home-backup-entry")
        mpage.wait_for_selector("#mobile-backup-sheet", timeout=8000)
        check(mpage.locator("#mobile-settings-sheet").count() == 0,
              "点首页「相册备份」入口直接打开备份面板（无需先进设置）")
        mpage.click("#backup-close")
        wait_state(mpage, "!document.getElementById('mobile-backup-sheet')")

        if mpage.evaluate("window.photoSorter.view !== 'cards'"):
            mpage.click("#mobile-back-pill")
            mpage.wait_for_selector("#view-cards:not(.hidden)", timeout=8000)
        mpage.click("#btn-mobile-settings")
        mpage.wait_for_selector("#mobile-settings-sheet", timeout=8000)
        mpage.click("#mobile-backup-entry")
        mpage.wait_for_selector("#mobile-backup-sheet", timeout=8000)
        wait_state(mpage, "document.getElementById('backup-status-text').textContent"
                          ".includes('局域网直连')", timeout=5000)
        check("局域网直连" in mpage.inner_text("#backup-status-text"),
              "相册备份面板状态条显示局域网直连可用")
        mpage.evaluate("document.getElementById('backup-auto-toggle').click()")
        mpage.wait_for_selector("#backup-album-list .backup-album-row", timeout=8000)
        check("相机" in mpage.inner_text("#backup-album-list")
              and "2" in mpage.inner_text("#backup-album-list"),
              "listMediaAlbums 渲染相册列表与数量")
        mpage.evaluate(
            "document.querySelector('#backup-album-list .backup-album-check').click()")
        wait_until(lambda: mobile_state.ledger().get(sha1) is not None
                   and mobile_state.ledger().get(sha2) is not None, 25,
                   "局域网自动备份经原生桥入库 2 张")
        check(mobile_state.ledger().get(sha1) is not None
              and mobile_state.ledger().get(sha2) is not None,
              "自动备份 2 张照片写入服务端账本")
        row1 = mobile_state.ledger().get(sha1)
        check(row1 and row1.get("rel_path", "").startswith("未分类/")
              and (mobile_lib / row1["rel_path"]).is_file(),
              "Item 115：自动备份文件默认入库到 未分类/<source>/（%s）"
              % (row1.get("rel_path") if row1 else "?"))
        wait_until(lambda: "新上传 2 张" in mpage.inner_text("#backup-result"), 8,
                   "自动备份摘要显示新上传 2 张")
        check("新上传 2 张" in mpage.inner_text("#backup-result"),
              "备份摘要显示「新上传 2 张」")
        check("已备份 2 张" in mpage.inner_text("#home-backup-status"),
              "首页备份卡片状态更新为已备份（实际：%s）"
              % mpage.inner_text("#home-backup-status"))
        auto_calls = mpage.evaluate("window.__backupMock.uploadCalls")
        check(len(auto_calls) == 2,
              "自动备份经原生 uploadMediaItem 上传 2 张（实际 %d）" % len(auto_calls))
        check(all(str(c["uri"]).startswith("content://media/external/images/media/")
                  for c in auto_calls),
              "自动备份原生上传携带保留的 content:// uri")
        check(all(c["targetUrl"].endswith("/api/backup/upload")
                  and c["headers"].get("Authorization") == "Bearer " + lan_token
                  and c["headers"].get("X-PhotoSorter") == "1"
                  for c in auto_calls),
              "LAN 跨源原生上传带 Authorization: Bearer <token> 与 X-PhotoSorter")
        check((mobile_home / "backup_ledger.db").is_file()
              and not (mobile_lib / "backup_ledger.db").exists(),
              "backup_ledger.db 建在 app_home，不写入用户图库")

        dup_run = mpage.evaluate(
            "async (items) => window.PSMobile.backupRunUpload(items)",
            [{"uri": cam1_cfg["uri"], "name": "cam1.png", "size": cam1_cfg["size"],
              "album": "相机", "mime": "image/png", "sha256": sha1},
             {"uri": cam2_cfg["uri"], "name": "cam2.png", "size": cam2_cfg["size"],
              "album": "相机", "mime": "image/png", "sha256": sha2}])
        check(dup_run.get("skipped") == 2 and dup_run.get("uploaded") == 0
              and dup_run.get("failed") == 0,
              "相同 sha256 再次备份由 /api/backup/check 预检全部跳过（%s）" % dup_run)
        check(mpage.evaluate("window.__backupMock.uploadCalls.length") == 2,
              "预检命中去重后不再调用原生上传")

        dup_entry = mpage.evaluate(
            "async (item) => { const r = await window.PSMobile.backupUploadEntry("
            "Object.assign({}, item)); return {ok:r.ok, duplicate:r.duplicate, "
            "skipped:r.skipped, sha256:r.sha256}; }", cam1_cfg)
        check(dup_entry.get("ok") and dup_entry.get("duplicate") is True
              and dup_entry.get("skipped") is True
              and dup_entry.get("sha256") == sha1,
              "原生 uploadMediaItem 返回 JSON 的 duplicate/skipped/sha256 正确解析（%s）"
              % dup_entry)

        # 手动选图：有 pickMediaFiles 时只调原生选择器，不再触发 <input type=file>
        mpage.evaluate(r"""() => {
          window.__backupMock.uploadCalls.length = 0;
          window.__backupMock.pickCalls = 0;
          window.__fileInputClicks = 0;
          const fi = document.getElementById('backup-file-input');
          if (fi && !fi.__clickHooked) {
            fi.__clickHooked = true;
            fi.addEventListener('click', () => { window.__fileInputClicks += 1; }, true);
          }
          const res = document.getElementById('backup-result');
          if (res) { res.innerHTML = ''; res.classList.add('hidden'); }
        }""")
        mpage.click("#backup-pick-btn")
        wait_until(lambda: mpage.evaluate("window.__backupMock.pickCalls") == 1, 8,
                   "点击手动选择只调用原生 pickMediaFiles")
        mpage.wait_for_timeout(250)
        check(mpage.evaluate("window.__backupMock.pickCalls") == 1
              and mpage.evaluate("window.__fileInputClicks") == 0,
              "APK 有 pickMediaFiles 时不再触发 <input type=file>（不弹两次选择器）")
        mpage.evaluate(r"""(item) => {
          const payload = { ok: true, items: [item] };
          if (typeof window.__psMediaPicked === 'function') window.__psMediaPicked(payload);
          window.dispatchEvent(new CustomEvent('ps-media-picked', { detail: payload }));
        }""", {"uri": pick1_cfg["uri"], "name": pick1_cfg["name"],
               "size": pick1_cfg["size"], "album": pick1_cfg["album"],
               "source": pick1_cfg["album"], "mime": pick1_cfg["mime"],
               "sha256": sha3, "mtime": 1780000000000})
        wait_until(lambda: mobile_state.ledger().get(sha3) is not None, 20,
                   "原生选图回调上传入库")
        mpage.wait_for_timeout(400)
        pick_calls = mpage.evaluate("window.__backupMock.uploadCalls")
        check(mobile_state.ledger().get(sha3) is not None,
              "手动选图回调结果经原生 uploadMediaItem 入库")
        check(len(pick_calls) == 1
              and pick_calls[0].get("uri") == pick1_cfg["uri"]
              and pick_calls[0]["headers"].get("Authorization") == "Bearer " + lan_token,
              "__psMediaPicked 与 ps-media-picked 双回调去重只上传 1 次（实际 %d）"
              % len(pick_calls))

        # 原生 UDP 本地回环代理：上传头带 X-PS-Proxy-Token，不混 LAN Bearer
        mpage.evaluate(r"""() => {
          window.__backupMock.uploadCalls.length = 0;
          const P = window.P2PClient;
          P.current = {
            mode: 'native', nativeProxyBase: location.origin,
            nativeProxyToken: 'proxy-token-abc123', connected: true, authOk: true,
          };
          P.connectionInfo = () => ({ state: 'native', kind: 'native', mode: 'ok',
                                      text: '原生加密直连' });
        }""")
        proxy_res = mpage.evaluate(
            "async (item) => { const r = await window.PSMobile.backupUploadEntry("
            "Object.assign({}, item)); return {ok:r.ok, duplicate:r.duplicate, "
            "skipped:r.skipped, sha256:r.sha256}; }",
            {"uri": proxy1_cfg["uri"], "name": proxy1_cfg["name"],
             "size": proxy1_cfg["size"], "album": proxy1_cfg["album"],
             "mime": proxy1_cfg["mime"], "sha256": sha4})
        proxy_calls = mpage.evaluate("window.__backupMock.uploadCalls")
        check(len(proxy_calls) == 1
              and proxy_calls[0]["headers"].get("X-PS-Proxy-Token") == "proxy-token-abc123"
              and "Authorization" not in proxy_calls[0]["headers"],
              "原生代理上传带 X-PS-Proxy-Token 且不混入 LAN Bearer")
        check(proxy_res.get("ok") and proxy_res.get("duplicate") is False
              and proxy_res.get("skipped") is False
              and proxy_res.get("sha256") == sha4,
              "原生上传新文件返回 duplicate:false / skipped:false / sha256 正确（%s）"
              % proxy_res)
        check(mobile_state.ledger().get(sha4) is not None,
              "原生代理上传的 proxy1.png 已写入账本")

        # 非安全上下文：crypto.subtle 不可用 → 不传空 sha256 预检，改由服务端计算真实哈希去重
        mpage.evaluate(r"""() => {
          const P = window.P2PClient;
          P.current = {
            mode: 'direct', directBase: location.origin, directUrl: location.origin,
            directToken: localStorage.getItem('ps_lan_token') || '',
            connected: true, authOk: true,
          };
          P.connectionInfo = () => ({ state: 'direct', kind: 'lan', mode: 'ok', text: '局域网直连' });
        }""")
        crypto_off = mpage.evaluate(r"""() => {
          try {
            Object.defineProperty(window.crypto, 'subtle', { value: undefined, configurable: true });
          } catch (_) {
            try {
              const real = window.crypto;
              Object.defineProperty(window, 'crypto', {
                value: { getRandomValues: real.getRandomValues.bind(real) },
                configurable: true,
              });
            } catch (_) { return false; }
          }
          return !(window.crypto && window.crypto.subtle);
        }""")
        check(bool(crypto_off), "已模拟非安全上下文（crypto.subtle 不可用）")
        mpage.evaluate(r"""() => {
          window.__checkCalls = 0;
          if (!window.__origFetchForBackup) window.__origFetchForBackup = window.fetch;
          const orig = window.__origFetchForBackup;
          window.fetch = function (input, init) {
            const u = typeof input === 'string' ? input : ((input && input.url) || '');
            if (String(u).includes('/api/backup/check')) window.__checkCalls += 1;
            return orig.apply(this, arguments);
          };
        }""")
        mpage.evaluate("() => { const el = document.getElementById('backup-result');"
                       " if (el) { el.innerHTML = ''; el.classList.add('hidden'); } }")
        mpage.set_input_files("#backup-file-input", str(backup_src / "fallback1.jpg"))
        wait_until(lambda: mobile_state.ledger().get(sha_fb) is not None, 20,
                   "无 crypto.subtle 时表单上传入库")
        wait_until(lambda: "新上传 1 张" in mpage.inner_text("#backup-result"), 8,
                   "无 crypto.subtle 上传摘要显示新上传 1 张")
        fb_text = mpage.inner_text("#backup-result")
        check(mobile_state.ledger().get(sha_fb) is not None
              and "新上传 1 张" in fb_text and "服务端计算真实 SHA-256 去重" in fb_text,
              "crypto.subtle 不可用时不传空 sha256，由服务端算真实哈希入库（%s）"
              % fb_text.replace("\n", " ")[:80])
        check(mpage.evaluate("window.__checkCalls") == 0,
              "非安全上下文跳过 /api/backup/check 预检（不触发 400）")
        mpage.evaluate("() => { const el = document.getElementById('backup-result');"
                       " if (el) { el.innerHTML = ''; el.classList.add('hidden'); } }")
        mpage.set_input_files("#backup-file-input", str(backup_src / "fallback2.jpg"))
        wait_until(lambda: "已跳过 1 张重复" in mpage.inner_text("#backup-result"), 20,
                   "同内容不同文件名第二次由服务端去重跳过")
        fb_text2 = mpage.inner_text("#backup-result")
        check("已跳过 1 张重复" in fb_text2 and "新上传 0 张" in fb_text2
              and mpage.evaluate("window.__checkCalls") == 0,
              "第二次同内容上传由服务端 duplicate/skipped 去重跳过（%s）"
              % fb_text2.replace("\n", " ")[:80])
        print("[14] Item 115/116 手机端：手机相册页签一键备份/云端导入/重命名+具体信息/扫码+公共信标")
        # 关闭遗留弹层，回到「📱 手机相册」页签：用原生桥模拟一键备份落盘到「未分类」
        mpage.evaluate("window.PSMobile.closeAllSheets && window.PSMobile.closeAllSheets()")
        mpage.wait_for_timeout(250)
        mpage.click("#mobile-tab-phone")
        mpage.evaluate("window.PSMobile.phoneRefreshView(true)")
        wait_state(mpage, "document.querySelectorAll('#phone-grid .phone-photo-card').length >= 2",
                   timeout=8000)
        phone_src = tmp / "手机直备.png"
        make_photo(phone_src, (44, 88, 220), datetime(2026, 8, 1, 10, 0), fmt="PNG")
        phone_b64 = base64.b64encode(phone_src.read_bytes()).decode("ascii")
        phone_sha = hashlib.sha256(phone_src.read_bytes()).hexdigest()
        phone_backup_res = mpage.evaluate("""async (args) => {
          const bin = atob(args.b64);
          const bytes = new Uint8Array(bin.length);
          for (let i = 0; i < bin.length; i += 1) bytes[i] = bin.charCodeAt(i);
          const file = new File([bytes], args.name, { type: 'image/png' });
          return await window.PSMobile.phoneRunBackup(
            [{ name: args.name, size: bytes.length, file }], '手机相册一键备份');
        }""", {"name": "手机直备.png", "b64": phone_b64})
        wait_until(lambda: mobile_state.ledger().get(phone_sha) is not None, 20,
                   "手机相册页签备份上传入库")
        phone_row = mobile_state.ledger().get(phone_sha)
        check(phone_row and phone_row.get("rel_path", "").startswith("未分类/")
              and (mobile_lib / phone_row["rel_path"]).is_file(),
              "手机相册页签一键备份默认落盘到 未分类/（%s）"
              % (phone_row.get("rel_path") if phone_row else "?"))
        check("未分类" in mpage.inner_text("#phone-result")
              and phone_backup_res and phone_backup_res.get("uploaded") == 1,
              "手机相册页签备份结果提示已落盘云端「未分类」（%s）" % phone_backup_res)

        # 切云端相册主画布：每层都有「📥 导入照片」→ 浏览器兜底选择文件直投对应图库
        mpage.evaluate("() => { try { delete window.PhotoSorterAndroid; } catch (_) {} }")
        mpage.click("#mobile-tab-cloud")
        for _ in range(6):
            if mpage.evaluate("window.photoSorter.view === 'cards'"):
                break
            mpage.click("#mobile-back-pill")
            mpage.wait_for_timeout(300)
        mpage.wait_for_selector("#view-cards:not(.hidden)", timeout=8000)
        check(mpage.locator("#btn-mobile-import").is_visible()
              and mpage.locator("#btn-mobile-create-lib").is_visible()
              and "导入照片" in mpage.inner_text("#btn-mobile-import"),
              "☁️ 云端相册主画布「＋ 创建图库」旁有「📥 导入照片」")
        imp1 = tmp / "云导入.png"
        make_photo(imp1, (180, 140, 20), datetime(2026, 8, 2, 11, 0), fmt="PNG")
        imp1_sha = hashlib.sha256(imp1.read_bytes()).hexdigest()
        with mpage.expect_file_chooser() as fc:
            mpage.click("#btn-mobile-import")
        fc.value.set_files(str(imp1))
        wait_until(lambda: (mobile_lib / "未分类" / "云导入.png").is_file(), 15,
                   "云端主画布导入照片直投未分类")
        wait_until(lambda: mobile_state.ledger().get(imp1_sha) is not None, 10,
                   "导入照片写入账本")
        check((mobile_lib / "未分类" / "云导入.png").is_file(),
              "☁️ 主画布「📥 导入照片」把照片直投到「未分类」并写入账本")
        # 同内容再导入 → SHA-256 去重跳过
        with mpage.expect_file_chooser() as fc2:
            mpage.click("#btn-mobile-import")
        fc2.value.set_files(str(imp1))
        wait_state(mpage, "(document.getElementById('phone-result').innerText || '')"
                         ".includes('重复跳过 1 张')", timeout=12000)
        check(not list((mobile_lib / "未分类").glob("云导入 (*).png")),
              "重复导入相同照片按 SHA-256 去重跳过，不生成副本")
        # 进入「人物」图库：层级内同样有「📥 导入照片」，直投当前图库 人物/
        mpage.click('#card-grid .cat-card[data-kind="category"][data-dir="人物"]')
        mpage.wait_for_selector("#view-browse:not(.hidden)", timeout=8000)
        wait_state(mpage, "window.photoSorter.browse && window.photoSorter.browse.rel === '人物'")
        check(mpage.locator("#btn-browse-import").is_visible()
              and mpage.locator("#btn-add-subalbum:not(.hidden)").count() == 1
              and "导入照片" in mpage.inner_text("#btn-browse-import"),
              "云端图库层级内「＋ 添加子图库」旁有「📥 导入照片」")
        imp2 = tmp / "图库导入.png"
        make_photo(imp2, (30, 170, 160), datetime(2026, 8, 3, 12, 0), fmt="PNG")
        with mpage.expect_file_chooser() as fc3:
            mpage.click("#btn-browse-import")
        fc3.value.set_files(str(imp2))
        wait_until(lambda: (mobile_lib / "人物" / "图库导入.png").is_file(), 15,
                   "图库层级导入照片直投当前图库")
        check((mobile_lib / "人物" / "图库导入.png").is_file()
              and not (mobile_lib / "未分类" / "图库导入.png").exists(),
              "☁️ 图库层级「📥 导入照片」直投当前图库 人物/")
        # 手机大图：ⓘ 具体信息 + 重命名
        # 导入完成后强制刷新当前浏览视图，确认列表包含刚导入的图库照片
        wait_state(mpage, "window.photoSorter.browse && "
                         "window.photoSorter.browse.items.some(p => p.name === '图库导入.png')",
                   timeout=10000)
        wait_state(mpage, "Array.from(document.querySelectorAll('#browse-photos .photo-card'))"
                         ".some(el => (el.dataset.name || '') === '图库导入.png')", timeout=10000)
        mpage.locator('#browse-photos .photo-card[data-name="图库导入.png"]').first.click()
        mpage.wait_for_selector("#preview-modal:not(.hidden)", timeout=8000)
        mpage.wait_for_selector("#mobile-action-bar:not(.hidden)", timeout=6000)
        mpage.click('#mobile-action-bar button[data-action="info"]')
        mpage.wait_for_selector("#photo-info-modal:not(.hidden)", timeout=8000)
        wait_state(mpage, "(document.getElementById('photo-info-body').innerText || '')"
                         ".includes('分辨率')", timeout=8000)
        m_info = mpage.inner_text("#photo-info-body")
        check(all(k in m_info for k in ("文件名", "路径", "大小", "分辨率", "拍摄时间",
                                        "相机", "地点", "来源"))
              and "图库导入.png" in m_info,
              "手机大图「ⓘ 具体信息」展示完整字段（文件名/路径/大小/分辨率/时间/相机/地点/来源）")
        mpage.click("#photo-info-close")
        wait_state(mpage, "document.getElementById('photo-info-modal').classList.contains('hidden')")
        mpage.click('#mobile-action-bar button[data-action="rename"]')
        mpage.wait_for_selector("#prompt-modal:not(.hidden)", timeout=8000)
        mpage.fill("#prompt-input", "图库导入改名.png")
        mpage.click("#prompt-ok")
        wait_until(lambda: (mobile_lib / "人物" / "图库导入改名.png").is_file(), 12,
                   "手机大图重命名落盘")
        wait_state(mpage, "window.photoSorter.preview && "
                         "window.photoSorter.preview.items[window.photoSorter.preview.cursor].name"
                         ".includes('图库导入改名')", timeout=8000)
        check((mobile_lib / "人物" / "图库导入改名.png").is_file()
              and not (mobile_lib / "人物" / "图库导入.png").exists()
              and "图库导入改名.png" in mpage.inner_text("#preview-title"),
              "手机大图重命名保留扩展名并同步磁盘/索引/预览标题")
        mpage.click('#mobile-action-bar button[data-action="close"]')
        wait_state(mpage, "document.getElementById('preview-modal').classList.contains('hidden')")

        # 公共免费信标（JS 纯哈希与 Python 服务端一致）+ 二维码配对解析
        beacon_js = mpage.evaluate("""() => {
          const B = window.PSBeaconBridge;
          if (!B) return null;
          return {
            def: B.DEFAULT_URL,
            isPub: B.isBeaconUrl('https://ntfy.sh/photosorter-v1'),
            isPriv: B.isBeaconUrl('https://your-bridge.example.com:8799'),
            ntfyBase: B.baseHttp('ntfy://127.0.0.1:9001/photosorter-v1'),
            topicLower: B.topicFor('https://ntfy.sh/photosorter-v1', 'abcd-1234'),
            topicUpper: B.topicFor('https://ntfy.sh/photosorter-v1', 'ABCD1234'),
            sha: B.sha256Hex('photosorter-v1:ABCD1234'),
            link: B.parsePairingPayload(
              'http://192.168.1.10:8795/connect?bridge=https%3A%2F%2Fntfy.sh%2Fphotosorter-v1'
              + '&code=K7M2PQRSTVWXYZ234567#pin=246810'),
            scheme: B.parsePairingPayload(
              'photosorter://pair?code=abcd1234&bridge=ntfy%3A%2F%2Fntfy.sh%2Fphotosorter-v1#pin=654321'),
            json: B.parsePairingPayload(JSON.stringify({
              code: 'ABCD1234', bridge: 'https://ntfy.sh/photosorter-v1',
              lan: 'http://192.168.1.10:8795', pin: '111222'})),
          };
        }""")
        expected_topic = "photosorter-v1-" + hashlib.sha256(b"photosorter-v1:ABCD1234").hexdigest()[:20]
        check(bool(beacon_js) and beacon_js["def"] == "https://ntfy.sh/photosorter-v1"
              and beacon_js["isPub"] and not beacon_js["isPriv"]
              and beacon_js["ntfyBase"] == "http://127.0.0.1:9001/photosorter-v1"
              and beacon_js["topicLower"] == beacon_js["topicUpper"] == expected_topic
              and beacon_js["sha"] == hashlib.sha256(b"photosorter-v1:ABCD1234").hexdigest(),
              "内置免费公共信标默认地址/ntfy 解析/纯 JS SHA-256 话题名与 Python 一致：%s"
              % (beacon_js or {}).get("topicLower"))
        check(beacon_js and beacon_js["link"]["code"] == "K7M2PQRSTVWXYZ234567"
              and beacon_js["link"]["pin"] == "246810"
              and beacon_js["link"]["bridge"] == "https://ntfy.sh/photosorter-v1"
              and beacon_js["link"]["lan"] == "http://192.168.1.10:8795"
              and beacon_js["scheme"]["code"] == "ABCD1234"
              and beacon_js["scheme"]["pin"] == "654321"
              and beacon_js["scheme"]["bridge"] == "ntfy://ntfy.sh/photosorter-v1"
              and beacon_js["json"]["pin"] == "111222"
              and beacon_js["json"]["lan"] == "http://192.168.1.10:8795",
              "二维码解析兼容链接/自定义 photosorter:// 协议/JSON，自动提取 code+bridge+lan+#pin")
        # 原生扫码回调：取消不报错、无 code 明确提示、扫码文本能进入配对解析
        qr_cb = mpage.evaluate("""() => {
          const cancel = window.__psQrScanned(JSON.stringify({ ok: false, error: '用户取消' }));
          const bad = window.__psQrScanned(JSON.stringify({ ok: true, text: '随便一段文字' }));
          return { hasFn: typeof window.__psQrScanned === 'function', cancel, bad };
        }""")
        check(qr_cb["hasFn"] and qr_cb["cancel"] is False and qr_cb["bad"] is False,
              "APK 原生扫码回调 window.__psQrScanned 已接线（取消/无配对码安全返回 false）")

        real_mobile_errors = [e for e in mobile_errors if "favicon" not in e.lower()]
        check(not real_mobile_errors,
              "手机端全流程无 JS/控制台错误"
              + ("：%s" % real_mobile_errors[:4] if real_mobile_errors else ""))

    except Exception:                                       # noqa: BLE001
        failures.append("异常中断")
        import traceback
        traceback.print_exc()
        print("桌面端控制台/页面错误（%d）：%s" % (len(errors), errors[:8]))
        print("手机端控制台/页面错误（%d）：%s" % (len(mobile_errors), mobile_errors[:8]))
    finally:
        for p in (mpage,):
            try:
                if p is not None:
                    p.close()
            except Exception:                               # noqa: BLE001
                pass
        try:
            browser.close()
        except Exception:                                   # noqa: BLE001
            pass
        try:
            pw.stop()
        except Exception:                                   # noqa: BLE001
            pass
        try:
            if mobile_httpd is not None:
                mobile_httpd.shutdown()
                mobile_httpd.server_close()
        except Exception:                                   # noqa: BLE001
            pass
        try:
            httpd.shutdown()
            httpd.server_close()
        except Exception:                                   # noqa: BLE001
            pass

    print("\n引擎：%s" % engine)
    print("截图目录：%s（随临时目录一起删除）" % tmp)
    if failures:
        print("结果：FAILED（%d 项）" % len(failures))
        for f in failures:
            print("  - %s" % f)
        shutil.rmtree(tmp, ignore_errors=True)
        return 1
    print("结果：全部通过")
    shutil.rmtree(tmp, ignore_errors=True)
    return 0


if __name__ == "__main__":
    try:
        raise SystemExit(main())
    except Exception:                                       # noqa: BLE001
        import traceback
        traceback.print_exc()
        raise SystemExit(1)
