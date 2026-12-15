# -*- coding: utf-8 -*-
r"""界面冒烟测试（Playwright + 本机 Edge/Chromium，无头）。

不是 unittest 用例：需要浏览器，缺浏览器时明确 SKIP。

覆盖核心能力（并在同一轮回归原有安全底线）：
  1. 默认图库（测试用 PHOTO_SORTER_DEFAULT_LIBRARY 指向临时目录）：
     首次启动自动打开并安全创建；顶栏只放一个小巧的「投喂图库」统一入口（点开弹窗里
     再选照片/文件夹，不再拆成两个按钮），`图片路径`收进「设置」弹窗并仍可切换图库；
  2. 投喂图库：弹窗里「粘贴本机文件夹路径」与「选择照片文件」两条入口都走通，
     照片按原格式/原名/mtime 复制进 `未分类`，非图片/损坏文件如实跳过，时间分类同步可见；
  3. 子图库：分类内「添加子图库」、右键重命名、非空安全删除（移回未分类），
     批量归类把照片移进 `写真/子图库`，Backspace 撤回与改名后的路径同步；
  4. 解除 10 键上限 + 自定义快捷键：建 >10 个分类；设置弹窗按层级列出图库，
     **点一行选中后直接按键盘绑定** `Ctrl+1`（含子图库 `Ctrl+9`）、拦截裸 `A` 等系统保留键与
     重复快捷键；快捷键条与胶片条只出现在点「开始分类」后的单张分拣页，主画布/分类文件夹/
     时间/未分类/收藏夹浏览界面与归类弹窗都不显示快捷键条/角标，也不监听分类快捷键；
  5. 看原图弹窗：网格单击照片打开，操作栏直接分类/收藏/删除，移走或删除自动切下一张、
     无下一张关闭，Backspace 撤回同步弹窗与网格；
  6. 选择交互：未开多选时左键拉框一次性选中（不自动打开多选）、松手后顶部按钮立即可用、
     点空白替换选中；点亮多选后单击累加/取消勾选；
  7. 单张照片右键级联菜单：分类 ▸ 一级图库 ▸ 多级子图库直接归类，收藏/重命名/删除，
     归类与删除均可用 Backspace 撤回；
  8. 图库/子图库卡片：右键同样有 分类▸/收藏/重命名/删除，顶部拉框或多选后
     可批量分类/收藏/删除（目录移动复制防循环、同名不覆盖）；
  9. 右键作用于选中项：照片与图库卡片选中 2 项后右键 → 批量 分类▸/收藏/删除
     （文案标数量、多选隐藏【重命名】），Backspace 一次撤回整批；右键未选中项
     先替换选中、只操作这一项（保留【重命名】）；
 10. 点「开始分类」才把当前文件夹切成单张快捷分拣页（Esc/返回原路退回）；
     空分类或配置有但磁盘缺失的分类目录 → 直接进空的普通文件夹视图并安全补建目录，
     绝不跳分拣页；空文件夹进分拣页时空态文案引导「← 返回」/未分类/投喂（不自指）；
     已在分拣页里再点顶栏「开始分类」保持当前来源并高亮；主画布标题「我的图库」、
     副标题/添加分类卡片不再提快捷键；
 11. 原有底线回归：时间库只复制、未分类只移动、收藏复制撤回只删副本、
     删除进回收站并可撤回、分类非空删除必须二次选择、零 JS 报错与心跳；
 12. P2 回归：删除后在回收站里手动「还原」→ 撤回栈里那条删除记录同步清掉，
     之后按 Backspace 不再卡在 409「回收站里没有这条记录」；
 13. 右键级联菜单每一级都有【← 返回】：三级→二级→一级逐级回退时上一级仍在、
     焦点停在上一级那一行，根菜单底部【← 返回】关闭整个菜单；
 14. 「删除快捷键」只解绑：设置里点行上的「删除快捷键」或选中后按 Delete，只清空快捷键，
     文件夹、照片计数、主画布卡片、无快捷键卡片的拼贴预览与文件夹浏览全部保留，
     分拣页快捷键栏不再出现已解绑的图库；
 15. 设置里的快捷键列表是分级折叠树：默认只显示一级分类，点 ▸ 只展开直接下一级（不误选中），
     绑定/删除快捷键后展开状态不塌缩，点 ▾ 收起时若选中项在被收起子树里会清掉选中与提示，
     三级逐级展开/收起；
 16. P2/P3 回归：点「← 返回」后 150ms 内鼠标扫过上一级锚点行不重展该级菜单；
     照片全在子图库时分类卡片仍有递归拼贴预览；路径输入框里按 Esc 关设置弹窗；
     历史停用分类标「已停用」并可一键「启用」回到主画布；无图库空状态点「手动输入路径」
     打开设置聚焦路径框且不产生 409 报错。

用法：python tests\ui_smoke.py
退出码：0 = 全过；1 = 断言失败；2 = 浏览器不可用（SKIP）。
临时目录与截图自建自删，不留在 %TEMP%。
"""
from __future__ import annotations

import json
import os
import shutil
import sys
import tempfile
import threading
import time
from datetime import datetime
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

import bridge_server  # noqa: E402
import lan_access     # noqa: E402
import library        # noqa: E402
import paths          # noqa: E402
import server         # noqa: E402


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
    tmp = Path(tempfile.mkdtemp(prefix="photo-sorter-ui-"))
    home = tmp / "home"
    lib = tmp / "图库"
    lib.mkdir()
    paths.ensure_app_dirs(home)
    os.environ["PHOTO_SORTER_DEFAULT_LIBRARY"] = str(lib)

    # 图库根 3 张 + 人物/ 2 张（人物目录一开始还不是分类，后面由界面认领）。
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

    # 默认图库：AppState 用 load_last=True + PHOTO_SORTER_DEFAULT_LIBRARY，验证首次启动自动打开（临时路径）。
    state = server.AppState(paths.config_file(home), home, log=lambda m: None, load_last=True)
    httpd = server.make_server(state, port=0)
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
        except Exception:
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
    allow_http_error = {"on": False}

    def on_console(m):
        if m.type != "error":
            return
        if allow_http_error["on"] and ("400 (Bad Request)" in m.text
                                       or "409 (Conflict)" in m.text
                                       or "403 (Forbidden)" in m.text):
            return
        loc = getattr(m, "location", None) or {}
        u = loc.get("url", "") if isinstance(loc, dict) else ""
        if "/api/thumb" in u and any(code in m.text for code in
                                     ("403 (Forbidden)", "404 (Not Found)")):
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

    try:
        page = browser.new_page(viewport={"width": 1480, "height": 920})
        page.on("console", on_console)
        page.on("pageerror", lambda e: errors.append("pageerror: %s" % e))
        page.goto(url, wait_until="load")
        page.wait_for_function("window.photoSorter && window.photoSorter.state", timeout=20000)
        page.wait_for_timeout(700)

        print("[1] 默认图库（测试隔离到临时目录）")
        page.wait_for_selector("#view-cards:not(.hidden)", timeout=10000)
        check(page.evaluate("window.photoSorter.state.root") == str(lib.resolve()),
              "首次启动自动打开默认图库目录")
        check(lib.is_dir(), "默认目录存在（安全创建）")
        check(page.locator('#card-grid .cat-card[data-kind="category"]').count() == 0,
              "0 个预设分类")
        check(page.locator('#card-grid .cat-card[data-kind="add"]').count() == 1,
              "「添加分类」卡片常驻（数量不限）")
        check(page.locator("#btn-feed").count() == 1, "顶部有「投喂图库」入口")
        check(page.locator(".topbar #btn-feed").count() == 1
              and page.locator(".actions-pill #btn-feed").count() == 0,
              "顶栏只有一个「投喂图库」入口，操作胶囊组没有重复按钮")
        feed_box = page.locator("#btn-feed").bounding_box()
        check(bool(feed_box) and feed_box["width"] < 200,
              "顶栏投喂入口保持小巧（宽度 %.0fpx，不占原路径栏那一整条）"
              % (feed_box["width"] if feed_box else -1))
        check(page.locator("#btn-feed-quick-files, #btn-feed-quick-folder").count() == 0,
              "投喂不再拆成「投喂照片 / 投喂文件夹」两个按钮")
        check(page.locator(".topbar #library-path").count() == 0,
              "「图片路径」输入框已从顶栏移走")
        check(page.inner_text('#card-grid .cat-card[data-kind="unclassified"] .cat-count b') == "5",
              "默认图库 5 张全部未分类")

        # 顶部「图片路径」已搬进「设置」弹窗：手输路径 + 打开 + 选择… 三件套仍可用
        page.click("#btn-settings")
        page.wait_for_selector("#hotkey-modal:not(.hidden)", timeout=8000)
        check(page.locator("#hotkey-modal #library-path").count() == 1,
              "图片路径输入框在「设置」弹窗里")
        check(page.input_value("#library-path") == str(lib.resolve()),
              "设置里回显当前图库路径")
        lib2 = tmp / "另一个图库"
        lib2.mkdir()
        make_photo(lib2 / "另一张.jpg", (90, 90, 90), datetime(2026, 1, 1, 9, 0))
        page.fill("#library-path", str(lib2))
        page.click("#btn-open-library")
        wait_state(page, "window.photoSorter.state.root === '%s'" % str(lib2.resolve()).replace("\\", "\\\\"))
        check(page.evaluate("window.photoSorter.state.counts.total") == 1,
              "设置里手输路径可切换其他图库")
        page.fill("#library-path", str(lib))
        page.click("#btn-open-library")
        wait_state(page, "window.photoSorter.state.root === '%s'" % str(lib.resolve()).replace("\\", "\\\\"))
        check(page.evaluate("window.photoSorter.state.counts.total") == 5,
              "切回默认图库")
        check(page.inner_text("#hotkey-lib-path") == str(lib.resolve()),
              "设置弹窗里的「当前图库」随切换同步（槽位不会留在旧库）")
        # P3-2：焦点落在「图片路径」输入框里时按 Esc 也要能关掉设置弹窗（以前 INPUT 直接 return 没反应）
        page.focus("#library-path")
        page.keyboard.press("Escape")
        page.wait_for_function(
            "document.getElementById('hotkey-modal').classList.contains('hidden')", timeout=8000)
        check(True, "焦点在路径输入框里按 Esc 也能关掉设置弹窗")

        page.locator('#card-grid .cat-card[data-kind="favorites"]').click()
        page.wait_for_selector("#view-favorites:not(.hidden)", timeout=8000)
        check(not page.locator("#hotkey-slots").is_visible(), "收藏夹网格不显示快捷键条")
        check(not page.locator("#filmstrip").is_visible(), "收藏夹网格不显示底部胶片条")
        check("快捷键" not in page.inner_text("#favorites-sub"), "收藏夹标题不显示快捷键")
        page.click("#favorites-back")
        page.wait_for_selector("#view-cards:not(.hidden)", timeout=5000)

        print("[2] 投喂图库：路径投喂 + 文件上传")
        # 统一入口：点顶栏「投喂图库」打开弹窗，照片/文件夹两种选择都在弹窗里
        page.click("#btn-feed")
        page.wait_for_selector("#feed-modal:not(.hidden)", timeout=5000)
        check(page.locator("#feed-modal #btn-feed-files").count() == 1
              and page.locator("#feed-modal #btn-feed-folder").count() == 1,
              "统一点开的投喂弹窗里同时有「选择照片文件…」和「选择整个文件夹…」")
        page.fill("#feed-path-input", str(feed_src))
        page.click("#btn-feed-path")
        page.wait_for_selector("#feed-result:not(.hidden)", timeout=20000)
        wait_state(page, "window.photoSorter.state.counts.total === 7")
        result_text = page.inner_text("#feed-result")
        check("成功存档 2 张" in result_text, "路径投喂成功存档 2 张（实际：%s）" % result_text)
        check("跳过 2 个" in result_text, "非图片/损坏文件如实跳过 2 个")
        check((lib / "未分类" / "投喂1.jpg").exists(), "投喂按原文件名进 未分类/")
        check((lib / "未分类" / "投喂2.png").exists()
              or (lib / "未分类" / "sub" / "投喂2.png").exists(),
              "文件夹内照片也进 未分类/（可保留子目录结构）")
        check(abs((lib / "未分类" / "投喂1.jpg").stat().st_mtime
                  - datetime(2026, 4, 1, 10, 0).timestamp()) < 3,
              "投喂保留原 mtime")
        check(page.evaluate("window.photoSorter.state.counts.unclassified") == 7,
              "投喂后未分类计数同步")

        page.set_input_files("#feed-file-input", str(upload_src))
        wait_state(page, "window.photoSorter.state.counts.total === 8")
        check((lib / "未分类" / "上传照片.jpg").exists(),
              "浏览器上传也按原文件名进 未分类/")
        page.click("#feed-close")
        page.wait_for_function("document.getElementById('feed-modal').classList.contains('hidden')")

        print("[3] 分类 + 子图库（写真套图）")
        for name in ("人物", "写真"):
            page.click("#btn-add-category")
            page.wait_for_selector("#prompt-modal:not(.hidden)", timeout=5000)
            page.fill("#prompt-input", name)
            page.click("#prompt-ok")
            page.wait_for_function(
                "() => window.photoSorter.state.counts.categories.some(c => c.name === '%s')" % name,
                timeout=8000)
        check((lib / "人物").is_dir() and (lib / "写真").is_dir(),
              "添加分类时安全创建目录")
        check(page.evaluate("window.photoSorter.state.counts.unclassified") == 6,
              "人物目录被认领后未分类剩 6 张")

        page.locator('#card-grid .cat-card[data-kind="category"][data-hotkey="2"]').click()
        page.wait_for_selector("#view-browse:not(.hidden)", timeout=8000)
        check("快捷键" not in page.inner_text("#browse-sub"),
              "分类文件夹标题不显示快捷键")
        check(not page.locator("#hotkey-slots").is_visible(), "分类文件夹不显示快捷键条")
        check(not page.locator("#filmstrip").is_visible(), "分类文件夹不显示底部胶片条")
        check(page.inner_text('#card-grid .cat-card[data-hotkey="2"] .cat-badge') == "分类",
              "主画布分类卡片不显示快捷键角标")
        check(page.locator("#btn-add-subalbum:not(.hidden)").count() == 1,
              "分类视图有「添加子图库」")
        page.click("#btn-add-subalbum")
        page.wait_for_selector("#prompt-modal:not(.hidden)", timeout=5000)
        page.fill("#prompt-input", "2026-12 套图A")
        page.click("#prompt-ok")
        page.wait_for_function(
            "() => document.querySelectorAll('#browse-dirs .cat-card').length === 1", timeout=10000)
        check((lib / "写真" / "2026-12 套图A").is_dir(), "子图库目录已创建")
        # 子图库卡片右键菜单（与照片同样的 分类▸/收藏/重命名/删除）
        page.locator("#browse-dirs .cat-card").first.click(button="right")
        page.wait_for_selector("#photo-ctx-menu:not(.hidden)", timeout=5000)
        check(page.locator('#photo-ctx-menu button[data-action]:not([data-action="back"])').count() == 4,
              "子图库右键菜单有分类/收藏/重命名/删除")
        page.locator('#photo-ctx-menu button[data-action="classify"]').hover()
        page.wait_for_selector(".ctx-submenu", timeout=8000)
        check(page.locator('.ctx-submenu .ctx-target[data-target="写真/2026-12 套图A"]').count() == 0,
              "子图库右键分类菜单排除自身")
        page.keyboard.press("Escape")
        # 子图库卡片多选后顶部 分类/收藏/删除可用
        page.click("#btn-multiselect")
        page.locator("#browse-dirs .cat-card").first.click()
        check(not page.locator("#btn-classify-selected").is_disabled(),
              "子图库卡片多选后顶部【分类】可用")
        check(not page.locator("#btn-favorite-selected").is_disabled(),
              "子图库卡片多选后顶部【收藏】可用")
        check(not page.locator("#btn-delete-selected").is_disabled(),
              "子图库卡片多选后顶部【删除】可用")
        page.click("#btn-classify-selected")
        page.wait_for_selector("#classify-modal:not(.hidden)", timeout=8000)
        check(page.locator("#classify-mode-switch .mode-btn").count() == 2,
              "子图库目录批量分类可移动/复制")
        check("个图库/子图库" in page.inner_text("#classify-text"),
              "目录分类弹窗使用图库计数")
        page.click("#classify-cancel")
        page.click("#btn-multiselect")
        page.wait_for_timeout(300)
        page.click("#browse-back")
        page.wait_for_selector("#view-cards:not(.hidden)", timeout=5000)

        print("[4] >10 个分类 + 自定义组合快捷键录制/冲突检测")
        # 再建 11 个分类，总数 13（人物、写真 + 类1..类11），证明 10 键上限已解除。
        for i in range(1, 12):
            page.click("#btn-add-category")
            page.wait_for_selector("#prompt-modal:not(.hidden)", timeout=5000)
            page.fill("#prompt-input", "类%d" % i)
            page.click("#prompt-ok")
            page.wait_for_function(
                "() => window.photoSorter.state.counts.categories.length === %d" % (2 + i),
                timeout=8000)
        check(page.evaluate("window.photoSorter.state.counts.categories.length") == 13,
              "13 个分类（解除 10 个上限）")
        check(page.locator('#card-grid .cat-card[data-kind="category"]').count() == 13,
              "13 张分类卡片全部显示")

        # 图库/子图库也支持 分类▸ 一级图库▸子图库 级联
        page.locator('#card-grid .cat-card[data-dir="人物"]').click(button="right")
        page.wait_for_selector("#photo-ctx-menu:not(.hidden)", timeout=5000)
        check("分类" in page.inner_text("#photo-ctx-menu"), "图库右键菜单也有分类菜单")
        page.locator('#photo-ctx-menu button[data-action="classify"]').hover()
        page.wait_for_selector('.ctx-submenu .ctx-target[data-target="写真"]', timeout=8000)
        page.locator('.ctx-submenu .ctx-target[data-target="写真"]').hover()
        page.wait_for_selector('.ctx-submenu .ctx-target[data-target="写真/2026-12 套图A"]',
                               timeout=8000)
        check(True, "图库右键分类菜单可级联到子图库")
        page.keyboard.press("Escape")

        page.click("#btn-settings")
        page.wait_for_selector("#hotkey-modal:not(.hidden)", timeout=8000)
        page.wait_for_function("() => document.querySelectorAll('#hotkey-rows .hk-row').length === 13",
                               timeout=8000)
        check(page.locator("#hotkey-rows .hk-row").count() == 13,
              "设置弹窗默认只显示一级分类（13 个，子图库折叠）")
        check(page.locator('#hotkey-rows .hk-row[data-folder="写真/2026-12 套图A"]').count() == 0,
              "子图库默认折叠、不可见")
        check(page.locator('#hotkey-rows input').count() == 0,
              "绑定区没有任何填表输入框（不再有名字/目录/启用四列）")
        check(page.locator('#hotkey-rows .hk-row[data-folder="写真"] .hk-toggle[aria-expanded="false"]').count() == 1,
              "有子图库的分类行首带 ▸ 展开按钮")
        check("个子图库" in page.locator('#hotkey-rows .hk-row[data-folder="写真"] .hk-path').inner_text(),
              "行内小字标出子图库概况")

        # 点 写真 的 ▸：只展开直接下一级，不误选中
        page.locator('#hotkey-rows .hk-row[data-folder="写真"] .hk-toggle').click()
        page.wait_for_selector('#hotkey-rows .hk-row[data-folder="写真/2026-12 套图A"]', timeout=5000)
        check(page.locator('#hotkey-rows .hk-row').count() == 14,
              "点 ▸ 只展开直接下一级子图库（13 + 1）")
        check(page.locator('#hotkey-rows .hk-row[data-folder="写真"] .hk-toggle[aria-expanded="true"]').count() == 1,
              "展开后行首箭头变成 ▾")
        check(page.locator("#hotkey-rows .hk-row.is-selected").count() == 0,
              "点折叠按钮不会误选中图库")
        sub_row = page.locator('#hotkey-rows .hk-row[data-folder="写真/2026-12 套图A"]')
        check(sub_row.locator(".hk-badge").inner_text() == "未绑定",
              "未绑定的子图库显示「未绑定」")
        check(sub_row.locator(".hk-unbind").count() == 0, "未绑定时没有「删除快捷键」按钮")

        # 选中「人物」行后直接按键盘：裸 A 被保留键拦住，Ctrl+1 绑定成功
        row1 = page.locator('#hotkey-rows .hk-row[data-folder="人物"]')
        row1.click()
        check("is-selected" in (row1.get_attribute("class") or ""), "点击图库行后高亮选中")
        check("已选中" in page.inner_text("#hotkey-hint"), "选中后提示直接按键盘绑定")
        page.keyboard.press("A")
        page.wait_for_function("() => document.getElementById('hotkey-error').textContent.length > 0",
                               timeout=4000)
        check("保留" in page.inner_text("#hotkey-error"), "裸 A 被系统保留键冲突检测拦住")
        page.keyboard.press("Control+1")
        page.wait_for_function(
            "() => document.querySelector('#hotkey-rows .hk-row[data-folder=\"人物\"]').dataset.hotkey === 'Ctrl+1'",
            timeout=4000)
        check(row1.locator(".hk-badge").inner_text() == "Ctrl+1", "选中行直接按键绑定成 Ctrl+1")
        check(row1.locator(".hk-unbind").count() == 1, "绑定后出现「删除快捷键」按钮")

        # 冲突：另一行再按 Ctrl+1，当场报占用且不覆盖原绑定
        row2 = page.locator('#hotkey-rows .hk-row[data-folder="写真"]')
        row2.click()
        page.keyboard.press("Control+1")
        page.wait_for_function("() => document.getElementById('hotkey-error').textContent.length > 0",
                               timeout=4000)
        check("占用" in page.inner_text("#hotkey-error"), "重复快捷键当场报冲突")
        check(row2.locator(".hk-badge").inner_text() != "Ctrl+1", "冲突时不覆盖原绑定")

        # 子图库也能选中后直接按键绑定
        sub_row.click()
        page.keyboard.press("Control+9")
        page.wait_for_function(
            "() => document.querySelector('#hotkey-rows .hk-row[data-folder=\"写真/2026-12 套图A\"]')"
            ".dataset.hotkey === 'Ctrl+9'",
            timeout=4000)
        check(True, "子图库选中后直接按键绑定成 Ctrl+9")
        check(page.locator('#hotkey-rows .hk-row[data-folder="写真/2026-12 套图A"]').count() == 1,
              "绑定快捷键后已展开的树节点保持展开不收起")
        check(page.locator('#hotkey-rows .hk-row.is-selected[data-folder="写真/2026-12 套图A"]').count() == 1,
              "绑定后选中行仍保持选中")

        page.click("#hotkey-save")
        page.wait_for_function("document.getElementById('hotkey-modal').classList.contains('hidden')",
                               timeout=8000)
        wait_state(page, "window.photoSorter.state.counts.categories.find(c => c.name === '人物').hotkey === 'Ctrl+1'")
        wait_state(page, "window.photoSorter.state.counts.categories.some("
                   "c => c.folder === '写真/2026-12 套图A' && c.hotkey === 'Ctrl+9')")
        check(True, "自定义组合快捷键保存成功（含子图库）")

        print("[5] 分拣页动态槽位 + 组合键归类 + 子图库目标")
        page.click("#btn-start-classify")
        page.wait_for_selector("#view-sort:not(.hidden)", timeout=8000)
        page.wait_for_timeout(400)
        check(page.locator("#hotkey-slots .slot").count() == 14,
              "分拣页动态展示 13 个分类 + 1 个已绑定的子图库槽位")
        check(page.locator('#hotkey-slots .slot[data-hotkey="Ctrl+9"]').count() == 1,
              "子图库的自定义快捷键也出现在分拣页")
        check(page.locator("#hotkey-slots").is_visible(), "快捷键条只在分类器分拣页出现")
        check(page.locator("#filmstrip").is_visible(), "底部胶片条只在分类器分拣页出现")
        check("Ctrl+1" in page.inner_text("#sort-hint-keys"), "排序页提示包含自定义快捷键")

        print("[5b] 分级折叠 + 「删除快捷键」只解绑：文件夹/照片/卡片/预览一个不少")
        page.keyboard.press("Escape")
        page.wait_for_selector("#view-cards:not(.hidden)", timeout=5000)
        before_total = page.evaluate("window.photoSorter.state.counts.total")
        page.click("#btn-settings")
        page.wait_for_selector("#hotkey-modal:not(.hidden)", timeout=8000)
        wait_state(page, "document.querySelectorAll('#hotkey-rows .hk-row').length === 13")
        check(page.locator('#hotkey-rows .hk-row[data-folder="写真/2026-12 套图A"]').count() == 0,
              "再次打开设置，子图库又回到默认折叠")
        page.locator('#hotkey-rows .hk-row[data-folder="写真"] .hk-toggle').click()
        page.wait_for_selector('#hotkey-rows .hk-row[data-folder="写真/2026-12 套图A"]', timeout=5000)
        check(page.locator('#hotkey-rows .hk-row').count() == 14, "点 ▸ 展开二级子图库（13 + 1）")
        sub_row = page.locator('#hotkey-rows .hk-row[data-folder="写真/2026-12 套图A"]')
        check(sub_row.locator(".hk-badge").inner_text() == "Ctrl+9",
              "设置里子图库显示已绑定的 Ctrl+9")
        sub_row.click()
        check("已选中" in page.inner_text("#hotkey-hint"), "选中子图库后有「已选中」提示")

        # 点 ▾ 收起：二级子图库隐藏，且选中项正好在子树里 → 选中提示一并清掉
        page.locator('#hotkey-rows .hk-row[data-folder="写真"] .hk-toggle').click()
        page.wait_for_timeout(200)
        check(page.locator('#hotkey-rows .hk-row[data-folder="写真/2026-12 套图A"]').count() == 0,
              "点 ▾ 收起后二级子图库重新隐藏")
        check(page.locator('#hotkey-rows .hk-row.is-selected').count() == 0
              and "已选中" not in page.inner_text("#hotkey-hint"),
              "收起时若选中项在被收起的子树里，选中态与提示一起清掉")

        # 再展开回来：绑定还在，接着走「删除快捷键」
        page.locator('#hotkey-rows .hk-row[data-folder="写真"] .hk-toggle').click()
        page.wait_for_selector('#hotkey-rows .hk-row[data-folder="写真/2026-12 套图A"]', timeout=5000)
        sub_row = page.locator('#hotkey-rows .hk-row[data-folder="写真/2026-12 套图A"]')
        check(sub_row.locator(".hk-badge").inner_text() == "Ctrl+9", "再展开后绑定还在（Ctrl+9）")
        sub_row.click()
        sub_row.locator(".hk-unbind").click()
        page.wait_for_function(
            "() => document.querySelector('#hotkey-rows .hk-row[data-folder=\"写真/2026-12 套图A\"]')"
            ".dataset.hotkey === ''",
            timeout=4000)
        check(sub_row.locator(".hk-badge").inner_text() == "未绑定",
              "点「删除快捷键」后回到未绑定")
        check(page.locator('#hotkey-rows .hk-row[data-folder="写真/2026-12 套图A"]').count() == 1,
              "删除快捷键后展开的树也不收起")

        # 再选中「人物」行按 Delete：同样只清快捷键，不删文件夹（有照片的分类）
        people_row = page.locator('#hotkey-rows .hk-row[data-folder="人物"]')
        people_row.click()
        page.keyboard.press("Delete")
        page.wait_for_function(
            "() => document.querySelector('#hotkey-rows .hk-row[data-folder=\"人物\"]').dataset.hotkey === ''",
            timeout=4000)
        check(people_row.locator(".hk-badge").inner_text() == "未绑定",
              "选中后按 Delete 也只清快捷键")

        page.click("#hotkey-save")
        page.wait_for_function("document.getElementById('hotkey-modal').classList.contains('hidden')",
                               timeout=8000)
        wait_state(page, "window.photoSorter.state.counts.categories.every("
                   "c => !['人物', '写真/2026-12 套图A'].includes(c.folder) || c.hotkey === '')")
        check((lib / "写真" / "2026-12 套图A").is_dir(), "解绑后子图库文件夹还在")
        check((lib / "写真").is_dir() and (lib / "人物").is_dir(), "解绑后分类文件夹都还在")
        check(page.evaluate("window.photoSorter.state.counts.total") == before_total,
              "解绑不移动/不删除任何照片")
        check(page.locator('#card-grid .cat-card[data-dir="人物"]').count() == 1
              and page.locator('#card-grid .cat-card[data-dir="写真"]').count() == 1,
              "没绑快捷键的分类卡片照常显示在主画布")
        page.wait_for_selector('#card-grid .cat-card[data-dir="人物"] .preview-collage', timeout=8000)
        check(page.locator('#card-grid .cat-card[data-dir="人物"] .preview-collage img').count() >= 1,
              "没绑快捷键的分类卡片照样有照片拼贴预览")
        page.locator('#card-grid .cat-card[data-dir="人物"]').click()
        page.wait_for_selector("#view-browse:not(.hidden)", timeout=8000)
        wait_state(page, "window.photoSorter.browse && window.photoSorter.browse.total >= 1")
        check(page.locator("#browse-photos .photo-card").count() >= 1,
              "没绑快捷键的分类点开照常进文件夹看照片")
        check(page.evaluate("(window.photoSorter.browse.dirs || []).some(d => d.rel === '人物/2026')"),
              "没绑快捷键的分类里子文件夹也照常列出")
        page.click("#browse-back")
        page.wait_for_selector("#view-cards:not(.hidden)", timeout=5000)
        page.click("#btn-start-classify")
        page.wait_for_selector("#view-sort:not(.hidden)", timeout=8000)
        page.wait_for_timeout(400)
        check(page.locator("#hotkey-slots .slot").count() == 12,
              "分拣页不再显示被解绑的两个图库快捷键")
        check(page.locator('#hotkey-slots .slot[data-hotkey="Ctrl+9"]').count() == 0
              and page.locator('#hotkey-slots .slot[data-hotkey="Ctrl+1"]').count() == 0,
              "Ctrl+9 与人物 Ctrl+1 都已从分拣页快捷键栏消失")
        page.keyboard.press("Escape")
        page.wait_for_selector("#view-cards:not(.hidden)", timeout=5000)

        # 给「人物」绑回 Ctrl+1，后续步骤照旧
        page.click("#btn-settings")
        page.wait_for_selector("#hotkey-modal:not(.hidden)", timeout=8000)
        wait_state(page, "document.querySelectorAll('#hotkey-rows .hk-row').length >= 13")
        people_row = page.locator('#hotkey-rows .hk-row[data-folder="人物"]')
        people_row.click()
        page.keyboard.press("Control+1")
        page.wait_for_function(
            "() => document.querySelector('#hotkey-rows .hk-row[data-folder=\"人物\"]').dataset.hotkey === 'Ctrl+1'",
            timeout=4000)
        page.click("#hotkey-save")
        page.wait_for_function("document.getElementById('hotkey-modal').classList.contains('hidden')",
                               timeout=8000)
        wait_state(page, "window.photoSorter.state.counts.categories.find(c => c.name === '人物').hotkey === 'Ctrl+1'")

        page.locator('#card-grid .cat-card[data-kind="unclassified"]').click()
        page.wait_for_selector("#view-unclassified:not(.hidden)", timeout=8000)
        page.wait_for_timeout(400)
        page.locator('#unclassified-grid .photo-card[data-name="投喂1.jpg"]').click(modifiers=["Control"])
        page.click("#btn-classify-selected")
        page.wait_for_selector("#classify-modal:not(.hidden)", timeout=8000)
        check(page.locator('#classify-grid .classify-choice[data-target="写真/2026-12 套图A"]').count() == 1,
              "归类弹窗能选到多级子图库")
        page.click('#classify-grid .classify-choice[data-target="写真/2026-12 套图A"]')
        wait_state(page, "window.photoSorter.state.counts.unclassified === 5",
                   timeout=12000)
        check((lib / "写真" / "2026-12 套图A" / "投喂1.jpg").exists(),
              "未分类照片移动到子图库")
        # P3-1 回归：此时「写真」直属照片为 0（照片全在子图库 写真/2026-12 套图A 里），
        # 主画布分类卡片仍要能拿到递归拼贴预览
        page.click("#unclassified-back")
        page.wait_for_selector("#view-cards:not(.hidden)", timeout=5000)
        page.wait_for_selector('#card-grid .cat-card[data-dir="写真"] .preview-collage', timeout=8000)
        check(page.locator('#card-grid .cat-card[data-dir="写真"] .preview-collage img').count() >= 1,
              "照片全在子图库里的分类卡片也有拼贴预览（/api/browse recursive=1）")
        page.locator('#card-grid .cat-card[data-kind="unclassified"]').click()
        page.wait_for_selector("#view-unclassified:not(.hidden)", timeout=8000)
        page.wait_for_timeout(400)
        page.wait_for_timeout(600)
        page.keyboard.press("Backspace")
        wait_state(page, "window.photoSorter.state.counts.unclassified === 6",
                   timeout=12000)
        check((lib / "未分类" / "投喂1.jpg").exists(), "撤回后回到未分类")

        # 单张照片右键级联菜单：分类 ▸ 写真 ▸ 2026-12 套图A
        page.locator('#unclassified-grid .photo-card[data-name="投喂2.png"]').click(button="right")
        page.wait_for_selector("#photo-ctx-menu:not(.hidden)", timeout=5000)
        check(page.locator('#photo-ctx-menu button[data-action]:not([data-action="back"])').count() == 4,
              "右键菜单有分类/收藏/重命名/删除")
        check("分类" in page.inner_text("#photo-ctx-menu")
              and "收藏" in page.inner_text("#photo-ctx-menu")
              and "重命名" in page.inner_text("#photo-ctx-menu")
              and "删除" in page.inner_text("#photo-ctx-menu"),
              "右键菜单文案齐全")
        page.locator('#photo-ctx-menu button[data-action="classify"]').hover()
        page.wait_for_selector('.ctx-submenu .ctx-target[data-target="写真"]', timeout=8000)
        check("移动到" in page.inner_text(".ctx-submenu"), "未分类右键菜单标注移动到")
        page.locator('.ctx-submenu .ctx-target[data-target="写真"]').hover()
        page.wait_for_selector('.ctx-submenu .ctx-target[data-target="写真/2026-12 套图A"]',
                               timeout=8000)
        page.locator('.ctx-submenu .ctx-target[data-target="写真/2026-12 套图A"]').click()
        wait_state(page, "window.photoSorter.state.counts.unclassified === 5",
                   timeout=12000)
        check((lib / "写真" / "2026-12 套图A" / "投喂2.png").exists(),
              "右键级联菜单直接归类到二级子图库")
        page.keyboard.press("Backspace")
        wait_state(page, "window.photoSorter.state.counts.unclassified === 6",
                   timeout=12000)
        check((lib / "未分类" / "投喂2.png").exists()
              or (lib / "未分类" / "sub" / "投喂2.png").exists(),
              "右键级联归类可 Backspace 撤回")

        # 右键菜单第一级：收藏 / 重命名 / 删除
        page.locator('#unclassified-grid .photo-card[data-name="投喂2.png"]').click(button="right")
        page.wait_for_selector("#photo-ctx-menu:not(.hidden)", timeout=5000)
        page.click('#photo-ctx-menu button[data-action="favorite"]')
        wait_state(page, "window.photoSorter.state.counts.favorites === 1", timeout=10000)
        check((lib / "收藏夹").exists(), "右键菜单收藏为复制移入")
        page.keyboard.press("Backspace")
        wait_state(page, "window.photoSorter.state.counts.favorites === 0", timeout=10000)

        page.locator('#unclassified-grid .photo-card[data-name="投喂2.png"]').click(button="right")
        page.wait_for_selector("#photo-ctx-menu:not(.hidden)", timeout=5000)
        page.click('#photo-ctx-menu button[data-action="rename"]')
        page.wait_for_selector("#prompt-modal:not(.hidden)", timeout=5000)
        page.fill("#prompt-input", "投喂2-改名")
        page.click("#prompt-ok")
        page.wait_for_selector('#unclassified-grid .photo-card[data-name="投喂2-改名.png"]',
                               timeout=10000)
        check(any(lib.rglob("投喂2-改名.png")), "右键菜单重命名生效")
        page.locator('#unclassified-grid .photo-card[data-name="投喂2-改名.png"]').click(button="right")
        page.wait_for_selector("#photo-ctx-menu:not(.hidden)", timeout=5000)
        page.click('#photo-ctx-menu button[data-action="rename"]')
        page.wait_for_selector("#prompt-modal:not(.hidden)", timeout=5000)
        page.fill("#prompt-input", "投喂2")
        page.click("#prompt-ok")
        page.wait_for_selector('#unclassified-grid .photo-card[data-name="投喂2.png"]',
                               timeout=10000)

        page.locator('#unclassified-grid .photo-card[data-name="投喂2.png"]').click(button="right")
        page.wait_for_selector("#photo-ctx-menu:not(.hidden)", timeout=5000)
        page.click('#photo-ctx-menu button[data-action="delete"]')
        page.wait_for_selector("#modal:not(.hidden)", timeout=5000)
        check("回收站" in page.inner_text("#modal-text"), "右键菜单删除前有回收站确认")
        page.click("#modal-ok")
        wait_state(page, "window.photoSorter.state.counts.trash === 1", timeout=10000)
        page.keyboard.press("Backspace")
        wait_state(page, "window.photoSorter.state.counts.trash === 0", timeout=10000)

        # 再归一次，用于子图库重命名/安全删除
        page.locator('#unclassified-grid .photo-card[data-name="投喂1.jpg"]').click(modifiers=["Control"])
        page.click("#btn-classify-selected")
        page.wait_for_selector("#classify-modal:not(.hidden)", timeout=8000)
        page.click('#classify-grid .classify-choice[data-target="写真/2026-12 套图A"]')
        wait_state(page, "window.photoSorter.state.counts.unclassified === 5",
                   timeout=12000)
        page.click("#unclassified-back")
        page.wait_for_selector("#view-cards:not(.hidden)", timeout=5000)
        page.locator('#card-grid .cat-card[data-kind="category"][data-hotkey="2"]').click()
        page.wait_for_selector("#view-browse:not(.hidden)", timeout=8000)
        page.wait_for_timeout(300)
        page.locator("#browse-dirs .cat-card").first.click(button="right")
        page.wait_for_selector("#photo-ctx-menu:not(.hidden)", timeout=5000)
        page.click('#photo-ctx-menu button[data-action="rename"]')
        page.wait_for_selector("#prompt-modal:not(.hidden)", timeout=5000)
        page.fill("#prompt-input", "套图B")
        page.click("#prompt-ok")
        page.wait_for_function(
            "() => document.querySelector('#browse-dirs .cat-card h3') && "
            "document.querySelector('#browse-dirs .cat-card h3').textContent === '套图B'",
            timeout=10000)
        check((lib / "写真" / "套图B" / "投喂1.jpg").exists(),
              "子图库重命名后照片跟着走")

        page.locator("#browse-dirs .cat-card").first.click(button="right")
        page.wait_for_selector("#photo-ctx-menu:not(.hidden)", timeout=5000)
        allow_http_error["on"] = True
        try:
            page.click('#photo-ctx-menu button[data-action="delete"]')
            page.wait_for_selector("#choice-modal:not(.hidden)", timeout=8000)
        finally:
            allow_http_error["on"] = False
        check("1 张照片" in page.inner_text("#choice-text"), "非空子图库删除先问处理方式")
        page.click("#choice-a")
        page.wait_for_function("() => !document.querySelector('#browse-dirs .cat-card')",
                               timeout=10000)
        check((lib / "未分类" / "投喂1.jpg").exists(), "删除子图库把照片移回未分类")
        check(not (lib / "写真" / "套图B").exists(), "移空后的子图库目录已删除")
        page.click("#browse-back")
        page.wait_for_selector("#view-cards:not(.hidden)", timeout=5000)

        print("[6] 组合键在分拣页真实归类 + 撤回")
        page.locator('#card-grid .cat-card[data-kind="unclassified"]').click()
        page.wait_for_selector("#view-unclassified:not(.hidden)", timeout=8000)
        page.wait_for_timeout(400)
        page.locator("#btn-unclassified-sort").click()
        page.wait_for_selector("#view-sort:not(.hidden)", timeout=8000)
        page.wait_for_timeout(300)
        photo = page.evaluate("window.photoSorter.sort.items[window.photoSorter.sort.cursor].name")
        people_before = page.evaluate(
            "window.photoSorter.state.counts.categories.find(c => c.name === '人物').count")
        page.keyboard.press("Control+1")
        wait_state(page, "window.photoSorter.state.counts.categories.find(c => c.name === '人物').count === %d"
                   % (people_before + 1), timeout=12000)
        check((lib / "人物" / photo).exists(), "按 Ctrl+1 把当前照片移动到「人物」")
        page.wait_for_timeout(600)
        page.keyboard.press("Backspace")
        wait_state(page, "window.photoSorter.state.counts.categories.find(c => c.name === '人物').count === %d"
                   % people_before, timeout=12000)
        check((lib / photo).exists() or (lib / "未分类" / photo).exists(),
              "Backspace 撤回组合键归类")

        print("[6b] 看原图弹窗：分类/收藏/删除 + 自动切下一张 + 撤回")
        page.keyboard.press("Escape")
        page.wait_for_selector("#view-unclassified:not(.hidden)", timeout=8000)
        check(not page.locator("#hotkey-slots").is_visible(), "未分类网格不显示快捷键条")
        check(not page.locator("#filmstrip").is_visible(), "未分类网格不显示底部胶片条")
        page.wait_for_timeout(300)

        def drag_cards(n=2):
            boxes = [page.locator("#unclassified-grid .photo-card").nth(i).bounding_box()
                     for i in range(n)]
            x1 = min(b["x"] for b in boxes) + 4
            y1 = min(b["y"] for b in boxes) + 4
            x2 = max(b["x"] + b["width"] for b in boxes) - 4
            y2 = max(b["y"] + b["height"] for b in boxes) - 4
            page.mouse.move(x1, y1)
            page.mouse.down()
            page.mouse.move(x2, y2, steps=10)
            page.mouse.up()

        if page.locator("#btn-multiselect").get_attribute("aria-pressed") == "true":
            page.click("#btn-multiselect")
            page.wait_for_timeout(200)
        drag_cards(2)
        wait_state(page, "window.photoSorter.selection.filter(k => k.startsWith('photo:')).length === 2",
                   timeout=8000)
        check(page.evaluate("window.photoSorter.multi") is False,
              "未点亮多选时，拉框直接一次性选中且不自动打开多选")
        check(not page.locator("#btn-classify-selected").is_disabled(),
              "拉框松手后顶部【分类】直接可用")
        check(not page.locator("#btn-delete-selected").is_disabled(),
              "拉框松手后顶部【删除】直接可用")
        check(not page.locator("#btn-favorite-selected").is_disabled(),
              "拉框松手后顶部【复制到收藏夹】直接可用")
        page.click("#unclassified-sub")          # 浏览区空白处
        wait_state(page, "window.photoSorter.selection.length === 0", timeout=5000)
        check(page.locator("#btn-classify-selected").is_disabled(),
              "点击空白处替换（清空）本次拉框选中")

        drag_cards(2)
        wait_state(page, "window.photoSorter.selection.filter(k => k.startsWith('photo:')).length === 2",
                   timeout=8000)
        page.click("#btn-classify-selected")
        page.wait_for_selector("#classify-modal:not(.hidden)", timeout=8000)
        check(page.locator("#classify-mode-switch .mode-btn").count() == 1,
              "未分类拉框批量分类仍只有移动")
        page.click("#classify-cancel")
        page.click("#unclassified-sub")
        wait_state(page, "window.photoSorter.selection.length === 0", timeout=5000)

        page.click("#btn-multiselect")
        page.wait_for_timeout(200)
        page.locator("#unclassified-grid .photo-card").nth(0).click()
        page.locator("#unclassified-grid .photo-card").nth(1).click()
        check(page.evaluate("window.photoSorter.selection.filter(k => k.startsWith('photo:')).length") == 2,
              "点亮多选后单击每张照片累加勾选")
        page.locator("#unclassified-grid .photo-card").nth(0).click()
        check(page.evaluate("window.photoSorter.selection.filter(k => k.startsWith('photo:')).length") == 1,
              "再次单击同一张取消勾选")
        page.click("#btn-multiselect")
        page.wait_for_timeout(300)

        page.locator("#unclassified-grid .photo-card").first.click()
        page.wait_for_selector("#preview-modal:not(.hidden)", timeout=8000)
        check(page.locator("#preview-img").get_attribute("src") is not None,
              "点击网格照片打开「看原图」大图弹窗")
        check(page.locator("#preview-classify").count() == 1
              and page.locator("#preview-favorite").count() == 1
              and page.locator("#preview-delete").count() == 1,
              "弹窗操作栏直接有【分类】【收藏】【删除】")
        check("移动" in page.inner_text("#preview-mode"), "未分类来源标注只移动")
        current_rel = page.evaluate("window.photoSorter.preview.items[window.photoSorter.preview.cursor].rel")
        current_name = page.evaluate("window.photoSorter.preview.items[window.photoSorter.preview.cursor].name")
        fav_before = page.evaluate("window.photoSorter.state.counts.favorites")
        page.click("#preview-favorite")
        wait_state(page, "window.photoSorter.state.counts.favorites === %d" % (fav_before + 1),
                   timeout=10000)
        check(page.locator("#preview-modal:not(.hidden)").count() == 1, "收藏后弹窗不关闭")
        check((lib / "收藏夹").exists(), "收藏按钮复制进收藏夹")
        page.keyboard.press("Backspace")
        wait_state(page, "window.photoSorter.state.counts.favorites === %d" % fav_before,
                   timeout=10000)
        check(page.locator("#preview-modal:not(.hidden)").count() == 1,
              "Backspace 撤回收藏后弹窗仍同步打开")

        # 记录下一张，分类移走后应自动切到它
        page.click("#preview-next")
        page.wait_for_timeout(200)
        next_name = page.inner_text("#preview-title")
        page.click("#preview-prev")
        page.wait_for_timeout(200)
        page.click("#preview-classify")
        page.wait_for_selector("#classify-modal:not(.hidden)", timeout=8000)
        check(page.locator("#classify-mode-switch .mode-btn").count() == 1,
              "未分类来源的弹窗分类只有移动")
        check("移动" in page.inner_text("#classify-mode-switch"), "弹窗分类遵循未分类只移动")
        page.click('#classify-grid .classify-choice[data-target="类1"]')
        page.wait_for_function(
            "() => document.getElementById('preview-title').textContent === %s" % repr(next_name),
            timeout=15000)
        check(True, "移走当前照片后弹窗自动切到下一张")
        check((lib / "类1" / current_name).exists(), "弹窗分类把照片移动到目标")
        page.keyboard.press("Backspace")
        page.wait_for_function(
            "() => document.getElementById('preview-title').textContent === %s" % repr(current_name),
            timeout=15000)
        check((lib / Path(current_rel)).exists(), "Backspace 撤回后弹窗回到原照片")

        # 删除当前照片：自动切下一张，Backspace 撤回后弹窗回到原照片
        page.click("#preview-next")
        page.wait_for_timeout(200)
        next_name2 = page.inner_text("#preview-title")
        page.click("#preview-prev")
        page.wait_for_timeout(200)
        trash_before = page.evaluate("window.photoSorter.state.counts.trash")
        page.click("#preview-delete")
        page.wait_for_selector("#modal:not(.hidden)", timeout=5000)
        check("回收站" in page.inner_text("#modal-text"), "删除前有明确回收站确认（非静默）")
        page.click("#modal-ok")
        page.wait_for_function(
            "() => document.getElementById('preview-title').textContent === %s" % repr(next_name2),
            timeout=15000)
        wait_state(page, "window.photoSorter.state.counts.trash === %d" % (trash_before + 1),
                   timeout=10000)
        check(page.locator("#preview-modal:not(.hidden)").count() == 1,
              "删除当前照片后弹窗自动切到下一张")
        page.keyboard.press("Backspace")
        page.wait_for_function(
            "() => document.getElementById('preview-title').textContent === %s" % repr(current_name),
            timeout=15000)
        wait_state(page, "window.photoSorter.state.counts.trash === %d" % trash_before,
                   timeout=10000)
        check((lib / Path(current_rel)).exists(), "撤回删除后弹窗与原网格同步")
        page.keyboard.press("Escape")
        page.wait_for_selector("#view-unclassified:not(.hidden)", timeout=5000)

        # 时间库来源的弹窗分类必须只有「复制」
        page.click("#unclassified-back")
        page.wait_for_selector("#view-cards:not(.hidden)", timeout=5000)
        page.locator('#card-grid .cat-card[data-kind="timeline"]').click()
        page.wait_for_selector("#view-timeline:not(.hidden)", timeout=8000)
        check(not page.locator("#hotkey-slots").is_visible(), "时间分类网格不显示快捷键条")
        check(not page.locator("#filmstrip").is_visible(), "时间分类网格不显示底部胶片条")
        page.wait_for_timeout(300)
        page.locator("#timeline .photo-card").first.click()
        page.wait_for_selector("#preview-modal:not(.hidden)", timeout=8000)
        check("只复制" in page.inner_text("#preview-mode"), "时间库来源标注只复制")
        page.click("#preview-classify")
        page.wait_for_selector("#classify-modal:not(.hidden)", timeout=8000)
        check(page.locator("#classify-mode-switch .mode-btn").count() == 1,
              "时间库弹窗分类只有复制")
        check("复制" in page.inner_text("#classify-mode-switch"), "时间库绝不提供移动")
        page.click("#classify-cancel")
        page.keyboard.press("Escape")
        page.wait_for_selector("#view-timeline:not(.hidden)", timeout=5000)
        page.click("#timeline-back")
        page.wait_for_selector("#view-cards:not(.hidden)", timeout=5000)

        page.locator('#card-grid .cat-card[data-kind="unclassified"]').click()
        page.wait_for_selector("#view-unclassified:not(.hidden)", timeout=8000)
        page.wait_for_timeout(300)
        page.locator("#btn-unclassified-sort").click()
        page.wait_for_selector("#view-sort:not(.hidden)", timeout=8000)
        page.wait_for_timeout(300)

        print("[7] 收藏/回收站/分类安全删除回归")
        page.keyboard.press("f")
        wait_state(page, "window.photoSorter.state.counts.favorites === 1", timeout=10000)
        page.keyboard.press("Backspace")
        wait_state(page, "window.photoSorter.state.counts.favorites === 0", timeout=10000)
        check(not (lib / "收藏夹" / photo).exists(), "撤回复制只删收藏副本")
        # 撤回收尾（loadSort/renderSort）完成前按 Delete 会被 busy 挡掉：先等它彻底结束
        page.wait_for_function("() => window.photoSorter.sort && !window.photoSorter.sort.busy",
                               timeout=10000)
        page.keyboard.press("Delete")
        wait_state(page, "window.photoSorter.state.counts.trash === 1", timeout=10000)
        page.wait_for_timeout(500)
        page.keyboard.press("Backspace")
        wait_state(page, "window.photoSorter.state.counts.trash === 0", timeout=10000)
        check((lib / photo).exists() or (lib / "未分类" / photo).exists(),
              "回收站 Backspace 无损还原")

        # P2 回归：删除后改在回收站里手动「还原」→ 撤回栈里那条删除记录必须同步清掉，
        # 之后按 Backspace 不能卡在 409「回收站里没有这条记录」。
        page.wait_for_function("() => window.photoSorter.sort && !window.photoSorter.sort.busy",
                               timeout=10000)
        page.keyboard.press("Delete")
        wait_state(page, "window.photoSorter.state.counts.trash === 1", timeout=10000)
        page.wait_for_timeout(400)
        depth_before_manual = page.evaluate("window.photoSorter.state.undo_depth")
        page.keyboard.press("Escape")
        page.wait_for_selector("#view-unclassified:not(.hidden)", timeout=8000)
        page.click("#unclassified-back")
        page.wait_for_selector("#view-cards:not(.hidden)", timeout=5000)
        page.locator('#card-grid .cat-card[data-kind="trash"]').click()
        page.wait_for_selector("#view-trash:not(.hidden)", timeout=8000)
        page.wait_for_timeout(400)
        page.locator("#trash-list .trash-row button", has_text="还原").first.click()
        wait_state(page, "window.photoSorter.state.counts.trash === 0", timeout=10000)
        check(page.evaluate("window.photoSorter.state.undo_depth") < depth_before_manual,
              "回收站手动还原后撤回栈里的删除记录同步清掉（不再卡 409）")
        page.click("#trash-back")
        page.wait_for_selector("#view-cards:not(.hidden)", timeout=10000)
        page.wait_for_timeout(300)
        allow_http_error["on"] = True          # 这一按可能顺延撤到一条历史残留并返回 409
        try:
            page.keyboard.press("Backspace")    # 不许卡死：顺延撤回上一条或明确提示
            page.wait_for_timeout(900)
            toast_text = page.inner_text("#toast-wrap")
        finally:
            allow_http_error["on"] = False
        check("回收站里没有这条记录" not in toast_text,
              "手动还原后按 Backspace 不再撞「回收站里没有这条记录」（实际：%s）" % toast_text)

        page.locator('#card-grid .cat-card[data-kind="unclassified"]').click()
        page.wait_for_selector("#view-unclassified:not(.hidden)", timeout=8000)
        page.wait_for_timeout(300)
        page.locator("#unclassified-grid .photo-card").first.click(modifiers=["Control"])
        page.click("#btn-classify-selected")
        page.wait_for_selector("#classify-modal:not(.hidden)", timeout=8000)
        page.click('#classify-grid .classify-choice[data-target="类1"]')
        wait_state(page, "window.photoSorter.state.counts.categories.find(c => c.name === '类1').count === 1",
                   timeout=12000)
        page.click("#unclassified-back")
        page.wait_for_selector("#view-cards:not(.hidden)", timeout=5000)
        page.locator('#card-grid .cat-card[data-kind="category"][data-hotkey="3"]').click()
        page.wait_for_selector("#view-browse:not(.hidden)", timeout=8000)
        wait_state(page, "window.photoSorter.view === 'browse'")
        page.wait_for_timeout(800)
        wait_state(page, "document.querySelectorAll('#browse-photos .photo-card').length === 1")
        page.locator("#browse-photos .photo-card").first.click(button="right")
        page.wait_for_selector("#photo-ctx-menu:not(.hidden)", timeout=5000)
        page.locator('#photo-ctx-menu button[data-action="classify"]').hover()
        page.wait_for_selector(".ctx-submenu .ctx-mode", timeout=8000)
        check(page.locator(".ctx-submenu .ctx-mode button").count() == 2,
              "分类文件夹右键菜单可切换移动/复制")
        page.keyboard.press("Escape")
        page.wait_for_function("document.getElementById('photo-ctx-menu').classList.contains('hidden')")
        check(not page.locator("#btn-classify-selected").is_disabled(),
              "右键单张照片后它已选中，顶部【分类】直接可用")
        # 用「多选」按钮切换（不用连续 Ctrl 点选：Playwright 连续修饰点击会卡输入）
        page.click("#btn-multiselect")
        page.wait_for_timeout(300)
        page.locator("#browse-photos .photo-card").first.click()
        check(not page.locator("#btn-classify-selected").is_disabled(),
              "分类文件夹网格多选后顶部【分类】可用")
        page.click("#btn-classify-selected")
        page.wait_for_selector("#classify-modal:not(.hidden)", timeout=8000)
        check(page.locator("#classify-mode-switch .mode-btn").count() == 2,
              "分类文件夹批量分类同样提供移动/复制")
        page.click("#classify-cancel")
        page.click("#btn-multiselect")           # 退出多选并清空勾选
        page.wait_for_timeout(300)
        page.locator("#browse-photos .photo-card").first.click()
        page.wait_for_selector("#preview-modal:not(.hidden)", timeout=8000)
        check("1 / 1" in page.inner_text("#preview-meta"), "单张分类弹窗只有 1 / 1")
        page.click("#preview-classify")
        page.wait_for_selector("#classify-modal:not(.hidden)", timeout=8000)
        check(page.locator("#classify-mode-switch .mode-btn").count() == 2,
              "分类/子图库来源同时提供移动/复制")
        single_name = page.evaluate(
            "window.photoSorter.preview.items[window.photoSorter.preview.cursor].name")
        xian_before = page.evaluate(
            "window.photoSorter.state.counts.categories.find(c => c.name === '写真').count")
        page.locator('#classify-mode-switch .mode-btn[data-mode="copy"]').click()
        page.click('#classify-grid .classify-choice[data-target="写真"]')
        wait_state(page, "window.photoSorter.state.counts.categories.find(c => c.name === '写真').count === %d"
                   % (xian_before + 1), timeout=15000)
        check((lib / "写真" / single_name).exists(), "弹窗复制到分类会生成副本")
        check("1 / 1" in page.inner_text("#preview-meta"), "复制不移动原照片，弹窗停在当前张")
        page.keyboard.press("Backspace")
        wait_state(page, "window.photoSorter.state.counts.categories.find(c => c.name === '写真').count === %d"
                   % xian_before, timeout=15000)
        check((lib / "类1" / single_name).exists(), "撤回复制只删副本，原照片还在")
        check(page.locator("#preview-modal:not(.hidden)").count() == 1, "撤回复制后弹窗仍打开")
        trash_before_single = page.evaluate("window.photoSorter.state.counts.trash")
        page.click("#preview-delete")
        page.wait_for_selector("#modal:not(.hidden)", timeout=5000)
        page.click("#modal-ok")
        page.wait_for_function(
            "() => document.getElementById('preview-modal').classList.contains('hidden')",
            timeout=15000)
        wait_state(page, "window.photoSorter.state.counts.trash === %d" % (trash_before_single + 1),
                   timeout=10000)
        check(page.locator("#preview-modal:not(.hidden)").count() == 0,
              "删除最后一张后自动关闭弹窗")
        page.keyboard.press("Backspace")
        wait_state(page, "window.photoSorter.state.counts.trash === %d" % trash_before_single,
                   timeout=10000)
        page.wait_for_function(
            "() => document.querySelectorAll('#browse-photos .photo-card').length === 1",
            timeout=10000)
        check(any((lib / "类1").iterdir()), "弹窗关闭后 Backspace 也能撤回并刷新网格")
        page.click("#browse-back")
        page.wait_for_selector("#view-cards:not(.hidden)", timeout=5000)
        page.locator('#card-grid .cat-card[data-kind="category"][data-hotkey="3"]').click(button="right")
        page.wait_for_selector("#photo-ctx-menu:not(.hidden)", timeout=5000)
        allow_http_error["on"] = True
        try:
            page.click('#photo-ctx-menu button[data-action="delete"]')
            page.wait_for_selector("#choice-modal:not(.hidden)", timeout=8000)
        finally:
            allow_http_error["on"] = False
        check("未分类" in page.inner_text("#choice-a"), "非空分类删除提供「移回未分类」")
        page.click("#choice-a")
        page.wait_for_function(
            "() => !window.photoSorter.state.counts.categories.some(c => c.name === '类1')",
            timeout=10000)
        check(any((lib / "未分类").iterdir()), "分类里的照片安全移进 未分类/")
        check(not (lib / "类1").exists(), "移空后的分类目录已删除")

        print("[7b] 图库/子图库卡片：右键菜单与顶部批量操作")
        page.locator('#card-grid .cat-card[data-dir="写真"]').click(button="right")
        page.wait_for_selector("#photo-ctx-menu:not(.hidden)", timeout=5000)
        check(page.locator('#photo-ctx-menu button[data-action]:not([data-action="back"])').count() == 4,
              "图库右键菜单有分类/收藏/重命名/删除")
        page.click('#photo-ctx-menu button[data-action="favorite"]')
        page.wait_for_timeout(1500)
        check((lib / "收藏夹" / "写真").is_dir(), "图库收藏复制整个目录到收藏夹")
        check((lib / "写真").is_dir(), "图库收藏后原目录仍在")

        page.locator('#card-grid .cat-card[data-dir="写真"]').click(button="right")
        page.wait_for_selector("#photo-ctx-menu:not(.hidden)", timeout=5000)
        page.click('#photo-ctx-menu button[data-action="rename"]')
        page.wait_for_selector("#prompt-modal:not(.hidden)", timeout=5000)
        page.fill("#prompt-input", "写真-改")
        page.click("#prompt-ok")
        page.wait_for_selector('#card-grid .cat-card[data-dir="写真-改"]', timeout=10000)
        page.locator('#card-grid .cat-card[data-dir="写真-改"]').click(button="right")
        page.wait_for_selector("#photo-ctx-menu:not(.hidden)", timeout=5000)
        page.click('#photo-ctx-menu button[data-action="rename"]')
        page.wait_for_selector("#prompt-modal:not(.hidden)", timeout=5000)
        page.fill("#prompt-input", "写真")
        page.click("#prompt-ok")
        page.wait_for_selector('#card-grid .cat-card[data-dir="写真"]', timeout=10000)
        check(True, "图库右键重命名生效并已还原")

        # 图库右键 分类▸：排除自身，级联到已有子图库/目标图库
        page.locator('#card-grid .cat-card[data-dir="写真"]').click(button="right")
        page.wait_for_selector("#photo-ctx-menu:not(.hidden)", timeout=5000)
        page.locator('#photo-ctx-menu button[data-action="classify"]').hover()
        page.wait_for_selector('.ctx-submenu .ctx-target[data-target="人物"]', timeout=8000)
        check(page.locator('.ctx-submenu .ctx-target[data-target="写真"]').count() == 0,
              "图库右键分类菜单排除自身")
        page.locator('.ctx-submenu .ctx-target[data-target="人物"]').click()
        wait_state(page, "window.photoSorter.state.counts.categories.some(c => c.folder === '人物/写真')",
                   timeout=12000)
        check((lib / "人物" / "写真").is_dir(), "图库右键分类移动整个目录到目标图库")

        # 级联到二级子图库目标：类9 → 人物 → 写真（现已是一级图库下的子图库）
        page.locator('#card-grid .cat-card[data-dir="类9"]').scroll_into_view_if_needed()
        page.wait_for_timeout(300)
        page.locator('#card-grid .cat-card[data-dir="类9"]').click(button="right")
        page.wait_for_selector("#photo-ctx-menu:not(.hidden)", timeout=5000)
        page.wait_for_timeout(200)
        page.locator('#photo-ctx-menu button[data-action="classify"]').hover()
        page.wait_for_selector('.ctx-submenu .ctx-target[data-target="人物"]', timeout=8000)
        page.locator('.ctx-submenu .ctx-target[data-target="人物"]').hover()
        page.wait_for_selector('.ctx-submenu .ctx-target[data-target="人物/写真"]', timeout=8000)
        page.locator('.ctx-submenu .ctx-target[data-target="人物/写真"]').click()
        wait_state(page, "window.photoSorter.state.counts.categories.some(c => c.folder === '人物/写真/类9')",
                   timeout=12000)
        check((lib / "人物" / "写真" / "类9").is_dir(),
              "图库右键级联到二级子图库目标完成移动")

        # 顶部批量：选中图库卡片后 分类 / 收藏 / 删除
        # 先验证未开多选时卡片的左键拉框一次性选中
        card_boxes = [
            page.locator('#card-grid .cat-card[data-dir="类10"]').bounding_box(),
            page.locator('#card-grid .cat-card[data-dir="类11"]').bounding_box(),
        ]
        x1 = min(b["x"] for b in card_boxes) + 4
        y1 = min(b["y"] for b in card_boxes) + 4
        x2 = max(b["x"] + b["width"] for b in card_boxes) - 4
        y2 = max(b["y"] + b["height"] for b in card_boxes) - 4
        page.mouse.move(x1, y1)
        page.mouse.down()
        page.mouse.move(x2, y2, steps=10)
        page.mouse.up()
        wait_state(page, "window.photoSorter.selection.filter(k => k.startsWith('dir:')).length === 2",
                   timeout=8000)
        check(page.evaluate("window.photoSorter.multi") is False,
              "图库卡片未开多选也能拉框一次性选中")
        check(not page.locator("#btn-classify-selected").is_disabled(),
              "图库卡片拉框后顶部【分类】直接可用")
        page.wait_for_timeout(500)
        page.click("#cards-sub")
        wait_state(page, "window.photoSorter.selection.length === 0", timeout=5000)

        page.click("#btn-multiselect")
        page.locator('#card-grid .cat-card[data-dir="类10"]').click()
        check(not page.locator("#btn-classify-selected").is_disabled(),
              "图库卡片多选后顶部【分类】可用")
        check(not page.locator("#btn-favorite-selected").is_disabled(),
              "图库卡片多选后顶部【收藏】可用")
        check(not page.locator("#btn-delete-selected").is_disabled(),
              "图库卡片多选后顶部【删除】可用")
        page.click("#btn-classify-selected")
        page.wait_for_selector("#classify-modal:not(.hidden)", timeout=8000)
        check("个图库/子图库" in page.inner_text("#classify-text"),
              "图库批量分类弹窗使用图库计数")
        page.click('#classify-grid .classify-choice[data-target="人物"]')
        wait_state(page, "window.photoSorter.state.counts.categories.some(c => c.folder === '人物/类10')",
                   timeout=12000)
        check((lib / "人物" / "类10").is_dir(), "顶部【分类】移动整个图库")
        page.locator('#card-grid .cat-card[data-dir="类11"]').click()
        page.click("#btn-favorite-selected")
        page.wait_for_timeout(1500)
        check((lib / "收藏夹" / "类11").is_dir(), "顶部【收藏】复制整个图库")
        page.locator('#card-grid .cat-card[data-dir="类11"]').click()
        page.click("#btn-delete-selected")
        page.wait_for_selector("#modal:not(.hidden)", timeout=5000)
        page.click("#modal-ok")
        page.wait_for_function(
            "() => !window.photoSorter.state.counts.categories.some(c => c.folder === '类11')",
            timeout=12000)
        check(not (lib / "类11").exists(), "顶部【删除】安全移除空图库")
        # deleteSelected 收尾已静默关掉多选；这里只在确实还开着时才关，别手滑又打开
        if page.locator("#btn-multiselect").get_attribute("aria-pressed") == "true":
            page.click("#btn-multiselect")
        page.wait_for_timeout(300)

        print("[7c] 浏览界面/主画布/归类弹窗彻底无快捷键")
        page.wait_for_selector("#view-cards:not(.hidden)", timeout=5000)
        if page.locator("#btn-multiselect").get_attribute("aria-pressed") == "true":
            page.click("#btn-multiselect")
            page.wait_for_timeout(200)
        check(page.inner_text("#view-cards h2") == "我的图库", "主画布标题改为「我的图库」")
        check("快捷槽" not in page.inner_text("#cards-sub"), "主画布副标题不再提「子图库快捷槽」")
        add_text = page.inner_text('#card-grid .cat-card[data-kind="add"]')
        check("快捷键" not in add_text, "添加分类卡片不再提示快捷键（实际：%s）" % add_text)
        check(not page.locator("#hotkey-slots").is_visible(), "主画布不显示快捷键条")

        for name in ("待建分类", "空分类"):
            page.click("#btn-add-category")
            page.wait_for_selector("#prompt-modal:not(.hidden)", timeout=5000)
            page.fill("#prompt-input", name)
            page.click("#prompt-ok")
            page.wait_for_function(
                "() => window.photoSorter.state.counts.categories.some(c => c.name === '%s')" % name,
                timeout=8000)
        shutil.rmtree(lib / "待建分类")
        check(not (lib / "待建分类").exists(), "手动删掉分类目录，模拟「配置有、磁盘没有」")
        allow_http_error["on"] = True
        try:
            page.locator('#card-grid .cat-card[data-dir="待建分类"]').click()
            page.wait_for_selector("#view-browse:not(.hidden)", timeout=8000)
        finally:
            allow_http_error["on"] = False
        check(page.locator("#view-sort").is_hidden(),
              "点缺失目录的分类卡片直接进文件夹视图，不跳 #view-sort")
        check((lib / "待建分类").is_dir(), "缺失分类目录已安全补建为空目录")
        check(page.locator("#browse-empty").is_visible(), "空分类显示「这个文件夹还是空的」")
        check(page.inner_text("#browse-title") == "待建分类", "文件夹视图标题就是分类名")
        check(not page.locator("#hotkey-slots").is_visible(), "空文件夹视图不显示快捷键条")
        check(not page.locator("#filmstrip").is_visible(), "空文件夹视图不显示胶片条")
        page.click("#browse-back")
        page.wait_for_selector("#view-cards:not(.hidden)", timeout=5000)

        page.locator('#card-grid .cat-card[data-dir="空分类"]').click()
        page.wait_for_selector("#view-browse:not(.hidden)", timeout=8000)
        check(page.locator("#view-sort").is_hidden(), "已有空目录分类也直接进文件夹视图")
        check(page.locator("#browse-empty").is_visible(), "空目录显示「这个文件夹还是空的」")
        # 空文件夹点「开始分类」进分拣页空态：文案不再自指「点开始分类 / 返回上一级」
        page.click("#btn-browse-sort")
        page.wait_for_selector("#view-sort:not(.hidden)", timeout=8000)
        wait_state(page, "window.photoSorter.sort && window.photoSorter.sort.items.length === 0",
                   timeout=8000)
        empty_text = page.inner_text("#sort-empty")
        check("点「开始分类」" not in empty_text and "返回上一级" not in empty_text,
              "分拣页空态不再自指「点开始分类 / 返回上一级」（实际：%s）" % empty_text)
        check("← 返回" in empty_text, "分拣页空态引导点左上角「← 返回」回文件夹")
        page.keyboard.press("Escape")
        page.wait_for_selector("#view-browse:not(.hidden)", timeout=8000)
        page.click("#browse-back")
        page.wait_for_selector("#view-cards:not(.hidden)", timeout=5000)

        # 归类弹窗：没有快捷键角标，也不再监听快捷键
        page.locator('#card-grid .cat-card[data-kind="unclassified"]').click()
        page.wait_for_selector("#view-unclassified:not(.hidden)", timeout=8000)
        page.wait_for_timeout(400)
        page.click("#btn-multiselect")
        page.wait_for_timeout(200)
        page.locator("#unclassified-grid .photo-card").first.click()
        page.click("#btn-classify-selected")
        page.wait_for_selector("#classify-modal:not(.hidden)", timeout=8000)
        check(page.locator("#classify-grid .slot-key").count() == 0,
              "归类弹窗没有快捷键角标")
        un_before_key = page.evaluate("window.photoSorter.state.counts.unclassified")
        xian_before_key = page.evaluate(
            "window.photoSorter.state.counts.categories.find(c => c.name === '写真').count")
        page.keyboard.press("2")              # 写真 的真实快捷键
        page.wait_for_timeout(500)
        check(page.locator("#classify-modal").is_visible(),
              "归类弹窗里按分类快捷键不再截胡（弹窗保持打开）")
        check(page.evaluate("window.photoSorter.state.counts.unclassified") == un_before_key,
              "归类弹窗里按键不会静默归类")
        check(page.evaluate(
            "window.photoSorter.state.counts.categories.find(c => c.name === '写真').count")
            == xian_before_key, "归类弹窗里按键没有把照片补进分类")
        page.click("#classify-cancel")
        page.click("#btn-multiselect")
        page.wait_for_timeout(300)
        page.click("#unclassified-back")
        page.wait_for_selector("#view-cards:not(.hidden)", timeout=5000)

        # 分类文件夹视图：按分类快捷键（人物=Ctrl+1）不再归类
        page.locator('#card-grid .cat-card[data-dir="人物"]').click()
        page.wait_for_selector("#view-browse:not(.hidden)", timeout=8000)
        wait_state(page, "window.photoSorter.view === 'browse'")
        page.wait_for_timeout(600)
        people_before_key = page.evaluate(
            "window.photoSorter.state.counts.categories.find(c => c.name === '人物').count")
        page.click("#btn-multiselect")
        page.wait_for_timeout(200)
        page.locator("#browse-photos .photo-card").first.click()
        page.keyboard.press("Control+1")
        page.wait_for_timeout(500)
        check(page.evaluate(
            "window.photoSorter.state.counts.categories.find(c => c.name === '人物').count")
            == people_before_key,
            "分类文件夹里按分类快捷键不再截胡归类")
        page.click("#btn-multiselect")
        page.wait_for_timeout(300)

        print("[7d] 点「开始分类」才把当前文件夹变成单张快捷分拣页")
        check(page.inner_text("#btn-browse-sort") == "开始分类", "文件夹页入口按钮叫「开始分类」")
        page.click("#btn-browse-sort")
        page.wait_for_selector("#view-sort:not(.hidden)", timeout=8000)
        wait_state(page, "window.photoSorter.sort && window.photoSorter.sort.source.kind === 'dir'")
        check(page.evaluate("window.photoSorter.sort.source.rel") == "人物",
              "文件夹内点开始分类 → 分拣页来源是当前文件夹")
        check(page.locator("#hotkey-slots").is_visible(), "开始分类后才出现快捷键条")
        check(page.locator("#filmstrip").is_visible(), "开始分类后才出现底部胶片条")
        sort_names = page.evaluate("window.photoSorter.sort.items.map(p => p.name)")
        check("合影.jpg" in sort_names, "分拣页载入当前文件夹的照片")
        page.keyboard.press("Escape")
        page.wait_for_selector("#view-browse:not(.hidden)", timeout=8000)
        wait_state(page, "window.photoSorter.browse && window.photoSorter.browse.rel === '人物'")
        check(True, "Esc 退回原文件夹视图")

        page.click("#btn-start-classify")
        page.wait_for_selector("#view-sort:not(.hidden)", timeout=8000)
        check(page.evaluate("window.photoSorter.sort.source.kind") == "dir"
              and page.evaluate("window.photoSorter.sort.source.rel") == "人物",
              "顶栏「开始分类」在文件夹里也针对当前文件夹")
        # 已经在分拣页里再点顶栏「开始分类」：保持当前来源，绝不静默切成「未分类」
        page.click("#btn-start-classify")
        page.wait_for_timeout(300)
        check(page.evaluate("window.photoSorter.sort.source.kind") == "dir"
              and page.evaluate("window.photoSorter.sort.source.rel") == "人物",
              "分拣页里再点顶栏「开始分类」保持当前文件夹来源")
        check(page.locator("#btn-start-classify.is-active").count() == 1,
              "分拣页里「开始分类」按钮高亮提示正在分类当前视图")
        page.click("#sort-back")
        page.wait_for_selector("#view-browse:not(.hidden)", timeout=8000)
        wait_state(page, "window.photoSorter.browse && window.photoSorter.browse.rel === '人物'")

        page.click("#browse-back")
        page.wait_for_selector("#view-cards:not(.hidden)", timeout=5000)
        page.locator('#card-grid .cat-card[data-kind="unclassified"]').click()
        page.wait_for_selector("#view-unclassified:not(.hidden)", timeout=8000)
        page.click("#btn-unclassified-sort")
        page.wait_for_selector("#view-sort:not(.hidden)", timeout=8000)
        check(page.evaluate("window.photoSorter.sort.source.kind") == "unclassified",
              "未分类页「开始分类」进入未分类分拣")
        page.keyboard.press("Escape")
        page.wait_for_selector("#view-unclassified:not(.hidden)", timeout=8000)
        page.click("#unclassified-back")
        page.wait_for_selector("#view-cards:not(.hidden)", timeout=5000)
        page.click("#btn-start-classify")
        page.wait_for_selector("#view-sort:not(.hidden)", timeout=8000)
        check(page.evaluate("window.photoSorter.sort.source.kind") == "unclassified",
              "主画布顶栏开始分类默认从「未分类」开始")
        page.keyboard.press("Escape")
        page.wait_for_selector("#view-cards:not(.hidden)", timeout=10000)

        print("[7e] 右键作用于选中的照片集合（批量分类▸/收藏/删除）")

        def drag_pair(loc_a, loc_b):
            loc_a.scroll_into_view_if_needed()
            page.wait_for_timeout(250)
            boxes = [loc_a.bounding_box(), loc_b.bounding_box()]
            gx1 = min(b["x"] for b in boxes) + 4
            gy1 = min(b["y"] for b in boxes) + 4
            gx2 = max(b["x"] + b["width"] for b in boxes) - 4
            gy2 = max(b["y"] + b["height"] for b in boxes) - 4
            page.mouse.move(gx1, gy1)
            page.mouse.down()
            page.mouse.move(gx2, gy2, steps=10)
            page.mouse.up()
            # 拉框收尾/自动滚动还会再发一次 scroll 事件，它会关掉右键菜单；
            # 等它落定再做下一步，避免「右键菜单没打开」的偶发失败。
            page.wait_for_timeout(400)

        page.locator('#card-grid .cat-card[data-kind="unclassified"]').click()
        page.wait_for_selector("#view-unclassified:not(.hidden)", timeout=8000)
        page.wait_for_timeout(400)
        un_before = page.evaluate("window.photoSorter.state.counts.unclassified")
        drag_pair(page.locator("#unclassified-grid .photo-card").nth(0),
                  page.locator("#unclassified-grid .photo-card").nth(1))
        wait_state(page, "window.photoSorter.selection.filter(k => k.startsWith('photo:')).length === 2",
                   timeout=8000)
        names = page.evaluate(
            "window.photoSorter.unclassified.items.filter(p => "
            "window.photoSorter.selection.includes('photo:' + p.id)).map(p => p.name)")
        page.locator("#unclassified-grid .photo-card.is-selected").first.click(button="right")
        page.wait_for_selector("#photo-ctx-menu:not(.hidden)", timeout=5000)
        check(page.locator('#photo-ctx-menu button[data-action]:not([data-action="back"])').count() == 4,
              "批量右键菜单保留 4 个动作位")
        check(not page.locator('#photo-ctx-menu button[data-action="rename"]').is_visible(),
              "多选右键隐藏【重命名】")
        photo_menu_text = page.inner_text("#photo-ctx-menu")
        check("已选 2 项" in photo_menu_text, "批量右键【分类】标出已选数量")
        check("2 项，移入回收站" in photo_menu_text, "批量右键【删除】标出数量")
        page.locator('#photo-ctx-menu button[data-action="classify"]').hover()
        page.wait_for_selector('.ctx-submenu .ctx-target[data-target="空分类"]', timeout=8000)
        page.locator('.ctx-submenu .ctx-target[data-target="空分类"]').click()
        wait_state(page, "window.photoSorter.state.counts.unclassified === %d" % (un_before - 2),
                   timeout=15000)
        check(len(names) == 2 and all((lib / "空分类" / n).exists() for n in names),
              "批量右键【分类▸】把 2 张照片一起归类")
        page.wait_for_timeout(400)
        page.keyboard.press("Backspace")
        wait_state(page, "window.photoSorter.state.counts.unclassified === %d" % un_before,
                   timeout=15000)
        check(all(any(lib.rglob(n)) and not (lib / "空分类" / n).exists() for n in names),
              "Backspace 一次撤回整批照片归类")

        drag_pair(page.locator("#unclassified-grid .photo-card").nth(0),
                  page.locator("#unclassified-grid .photo-card").nth(1))
        wait_state(page, "window.photoSorter.selection.filter(k => k.startsWith('photo:')).length === 2",
                   timeout=8000)
        fav_names = page.evaluate(
            "window.photoSorter.unclassified.items.filter(p => "
            "window.photoSorter.selection.includes('photo:' + p.id)).map(p => p.name)")
        fav_before = page.evaluate("window.photoSorter.state.counts.favorites")
        page.locator("#unclassified-grid .photo-card.is-selected").first.click(button="right")
        page.wait_for_selector("#photo-ctx-menu:not(.hidden)", timeout=5000)
        page.click('#photo-ctx-menu button[data-action="favorite"]')
        wait_state(page, "window.photoSorter.state.counts.favorites === %d" % (fav_before + 2),
                   timeout=15000)
        check(all((lib / "收藏夹" / n).exists() for n in fav_names),
              "批量右键【收藏】把 2 张一起复制进收藏夹")
        page.wait_for_timeout(400)
        page.keyboard.press("Backspace")
        wait_state(page, "window.photoSorter.state.counts.favorites === %d" % fav_before,
                   timeout=15000)
        check(not any((lib / "收藏夹" / n).exists() for n in fav_names),
              "Backspace 一次撤回整批收藏副本")

        drag_pair(page.locator("#unclassified-grid .photo-card").nth(0),
                  page.locator("#unclassified-grid .photo-card").nth(1))
        wait_state(page, "window.photoSorter.selection.filter(k => k.startsWith('photo:')).length === 2",
                   timeout=8000)
        del_names = page.evaluate(
            "window.photoSorter.unclassified.items.filter(p => "
            "window.photoSorter.selection.includes('photo:' + p.id)).map(p => p.name)")
        trash_before = page.evaluate("window.photoSorter.state.counts.trash")
        page.locator("#unclassified-grid .photo-card.is-selected").first.click(button="right")
        page.wait_for_selector("#photo-ctx-menu:not(.hidden)", timeout=5000)
        page.click('#photo-ctx-menu button[data-action="delete"]')
        page.wait_for_selector("#modal:not(.hidden)", timeout=5000)
        check("2 张照片" in page.inner_text("#modal-text"), "批量删除确认写明 2 张照片")
        page.click("#modal-ok")
        wait_state(page, "window.photoSorter.state.counts.trash === %d" % (trash_before + 2),
                   timeout=15000)
        page.wait_for_timeout(400)
        page.keyboard.press("Backspace")
        wait_state(page, "window.photoSorter.state.counts.trash === %d" % trash_before,
                   timeout=15000)
        check(all(any(lib.rglob(n)) for n in del_names), "Backspace 一次撤回整批删除")

        page.click("#unclassified-sub")
        wait_state(page, "window.photoSorter.selection.length === 0", timeout=5000)
        page.locator("#unclassified-grid .photo-card").first.click(button="right")
        page.wait_for_selector("#photo-ctx-menu:not(.hidden)", timeout=5000)
        check(page.locator('#photo-ctx-menu button[data-action="rename"]').is_visible(),
              "右键未选中照片：只选中这一项并保留【重命名】")
        check("已选" not in page.inner_text("#photo-ctx-menu"), "单项右键菜单不标已选数量")
        check(page.evaluate("window.photoSorter.selection.filter(k => k.startsWith('photo:')).length") == 1,
              "右键未选中照片只选中当前这一项（替换旧选中）")
        page.keyboard.press("Escape")
        page.click("#unclassified-back")
        page.wait_for_selector("#view-cards:not(.hidden)", timeout=5000)

        print("[7e2] 右键级联菜单每一级都有「← 返回」")
        page.locator('#card-grid .cat-card[data-kind="unclassified"]').click()
        page.wait_for_selector("#view-unclassified:not(.hidden)", timeout=8000)
        page.wait_for_timeout(400)
        page.locator("#unclassified-grid .photo-card").first.click(button="right")
        page.wait_for_selector("#photo-ctx-menu:not(.hidden)", timeout=5000)
        check(page.locator('#photo-ctx-menu button[data-action="back"]').is_visible(),
              "右键根菜单底部有「← 返回」")
        check(page.locator(".ctx-submenu").count() == 0, "刚打开右键菜单时没有子菜单")
        # 右键后光标可能正落在菜单里：先移开再移入，触发真正的 mouseenter
        page.mouse.move(4, 4)
        page.wait_for_timeout(120)
        page.locator('#photo-ctx-menu button[data-action="classify"]').hover()
        page.wait_for_selector('.ctx-submenu:has(.ctx-target[data-target="人物"])', timeout=8000)
        lvl1 = page.locator('.ctx-submenu:has(.ctx-target[data-target="人物"])')
        check(lvl1.locator('button[data-action="back"]').count() == 1,
              "一级图库子菜单顶部有「← 返回」")
        lvl1.locator('.ctx-target[data-target="人物"]').hover()
        page.wait_for_selector('.ctx-submenu:has(.ctx-target[data-target="人物/写真"])', timeout=8000)
        lvl2 = page.locator('.ctx-submenu:has(.ctx-target[data-target="人物/写真"])')
        check(lvl2.locator('button[data-action="back"]').count() == 1,
              "二级子图库菜单顶部也有「← 返回」")
        lvl2.locator('.ctx-target[data-target="人物/写真"]').hover()
        page.wait_for_selector('.ctx-submenu:has(.ctx-target[data-target="人物/写真/类9"])',
                               timeout=8000)
        lvl3 = page.locator('.ctx-submenu:has(.ctx-target[data-target="人物/写真/类9"])')
        check(lvl3.locator('button[data-action="back"]').count() == 1,
              "三级子图库菜单顶部同样有「← 返回」")
        check(page.locator(".ctx-submenu").count() == 3, "三级级联共 3 层子菜单")

        anchor_box = lvl2.locator('.ctx-target[data-target="人物/写真"]').bounding_box()
        lvl3.locator('button[data-action="back"]').click()
        # P2-1 回归：150ms 内把鼠标扫过二级锚点行——静默期内绝不能把三级菜单又悬停展开
        page.mouse.move(anchor_box["x"] + anchor_box["width"] / 2,
                        anchor_box["y"] + anchor_box["height"] / 2)
        page.wait_for_timeout(150)
        check(page.locator(".ctx-submenu").count() == 2
              and page.locator('.ctx-submenu:has(.ctx-target[data-target="人物/写真"])').count() == 1,
              "点三级「← 返回」只收起三级，二级菜单还在（鼠标扫过锚点行也不重展）")
        check(page.locator('.ctx-submenu:has(.ctx-target[data-target="人物/写真/类9"])').count() == 0,
              "点「← 返回」后 150ms 内鼠标扫过上一级锚点行，三级菜单不会立刻重展")
        check(page.evaluate(
            "document.activeElement && document.activeElement.dataset "
            "? document.activeElement.dataset.target : ''") == "人物/写真",
            "三级返回后焦点稳在二级的「人物/写真」那一行")

        page.locator('.ctx-submenu:has(.ctx-target[data-target="人物/写真"]) '
                     'button[data-action="back"]').click()
        page.wait_for_timeout(250)
        check(page.locator(".ctx-submenu").count() == 1
              and page.locator('.ctx-submenu:has(.ctx-target[data-target="人物"])').count() == 1,
              "点二级「← 返回」只收起二级，一级图库菜单还在")
        check(page.locator("#photo-ctx-menu").is_visible(),
              "退到一级时右键根菜单仍然打开")
        check(page.evaluate(
            "document.activeElement && document.activeElement.dataset "
            "? document.activeElement.dataset.target : ''") == "人物",
            "二级返回后焦点稳在一级的「人物」那一行")

        page.locator('.ctx-submenu:has(.ctx-target[data-target="人物"]) '
                     'button[data-action="back"]').click()
        page.wait_for_timeout(250)
        check(page.locator(".ctx-submenu").count() == 0
              and page.locator("#photo-ctx-menu").is_visible(),
              "点一级「← 返回」收起全部子菜单，右键根菜单还在")
        check(page.evaluate(
            "document.activeElement && document.activeElement.dataset "
            "? document.activeElement.dataset.action : ''") == "classify",
            "退到根菜单后焦点停在根菜单的【分类】那一行")

        page.locator('#photo-ctx-menu button[data-action="back"]').click()
        page.wait_for_timeout(250)
        check(page.locator("#photo-ctx-menu").is_hidden() and page.locator(".ctx-submenu").count() == 0,
              "根菜单「← 返回」关闭整个右键菜单")
        page.click("#unclassified-back")
        page.wait_for_selector("#view-cards:not(.hidden)", timeout=5000)

        print("[7e2b] 设置里的快捷键树：三级逐级展开 / 收起")
        page.click("#btn-settings")
        page.wait_for_selector("#hotkey-modal:not(.hidden)", timeout=8000)
        wait_state(page, "document.querySelectorAll('#hotkey-rows .hk-row').length >= 10")
        page.locator('#hotkey-rows .hk-row[data-folder="人物"] .hk-toggle').click()
        page.wait_for_selector('#hotkey-rows .hk-row[data-folder="人物/写真"]', timeout=5000)
        check(page.locator('#hotkey-rows .hk-row[data-folder="人物/写真/类9"]').count() == 0,
              "展开一级只出直接下一级，三级孙图库仍隐藏")
        check(page.locator('#hotkey-rows .hk-row[data-folder="人物/写真"] .hk-toggle[aria-expanded="false"]').count() == 1,
              "二级子图库自己也带 ▸ 逐级展开")
        page.locator('#hotkey-rows .hk-row[data-folder="人物/写真"] .hk-toggle').click()
        page.wait_for_selector('#hotkey-rows .hk-row[data-folder="人物/写真/类9"]', timeout=5000)
        check(page.locator('#hotkey-rows .hk-row[data-folder="人物/写真/类9"]').count() == 1,
              "再点二级的 ▸ 才展开三级孙图库")
        check(page.locator('#hotkey-rows .hk-row[data-folder="人物/写真/类9"] .hk-toggle.is-empty').count() == 1,
              "叶子节点没有折叠按钮（留空位对齐）")
        page.locator('#hotkey-rows .hk-row[data-folder="人物/写真"] .hk-toggle').click()
        page.wait_for_timeout(200)
        check(page.locator('#hotkey-rows .hk-row[data-folder="人物/写真/类9"]').count() == 0
              and page.locator('#hotkey-rows .hk-row[data-folder="人物/写真"]').count() == 1,
              "收起二级后三级一起收起，二级本身还在")
        page.click("#hotkey-cancel")
        page.wait_for_function(
            "document.getElementById('hotkey-modal').classList.contains('hidden')", timeout=8000)

        print("[7f] 右键作用于选中的图库/子图库卡片（批量分类▸/收藏/删除）")
        drag_pair(page.locator('#card-grid .cat-card[data-dir="类2"]'),
                  page.locator('#card-grid .cat-card[data-dir="类3"]'))
        wait_state(page, "window.photoSorter.selection.filter(k => k.startsWith('dir:')).length === 2",
                   timeout=8000)
        page.locator('#card-grid .cat-card[data-dir="类2"]').click(button="right")
        page.wait_for_selector("#photo-ctx-menu:not(.hidden)", timeout=5000)
        check(not page.locator('#photo-ctx-menu button[data-action="rename"]').is_visible(),
              "多选图库右键隐藏【重命名】")
        check("已选 2 项" in page.inner_text("#photo-ctx-menu"), "多选图库右键标出已选数量")
        page.locator('#photo-ctx-menu button[data-action="classify"]').hover()
        page.wait_for_selector('.ctx-submenu .ctx-target[data-target="空分类"]', timeout=8000)
        check(page.locator('.ctx-submenu .ctx-target[data-target="类2"]').count() == 0,
              "批量图库分类菜单排除已选目录自身")
        page.locator('.ctx-submenu .ctx-target[data-target="空分类"]').click()
        wait_state(page, "window.photoSorter.state.counts.categories.some(c => c.folder === '空分类/类2')"
                   " && window.photoSorter.state.counts.categories.some(c => c.folder === '空分类/类3')",
                   timeout=15000)
        check((lib / "空分类" / "类2").is_dir() and (lib / "空分类" / "类3").is_dir(),
              "批量右键【分类▸】把 2 个图库一起移动")
        page.wait_for_timeout(400)
        page.keyboard.press("Backspace")
        wait_state(page, "window.photoSorter.state.counts.categories.some(c => c.folder === '类2')"
                   " && window.photoSorter.state.counts.categories.some(c => c.folder === '类3')",
                   timeout=15000)
        check((lib / "类2").is_dir() and (lib / "类3").is_dir(),
              "Backspace 一次撤回整批图库移动")

        drag_pair(page.locator('#card-grid .cat-card[data-dir="类2"]'),
                  page.locator('#card-grid .cat-card[data-dir="类3"]'))
        wait_state(page, "window.photoSorter.selection.filter(k => k.startsWith('dir:')).length === 2",
                   timeout=8000)
        page.locator('#card-grid .cat-card[data-dir="类2"]').click(button="right")
        page.wait_for_selector("#photo-ctx-menu:not(.hidden)", timeout=5000)
        page.click('#photo-ctx-menu button[data-action="favorite"]')
        page.wait_for_timeout(1200)
        check((lib / "收藏夹" / "类2").is_dir() and (lib / "收藏夹" / "类3").is_dir(),
              "批量右键【收藏】把 2 个图库一起复制进收藏夹")
        page.keyboard.press("Backspace")
        page.wait_for_timeout(1200)
        check(not (lib / "收藏夹" / "类2").exists() and not (lib / "收藏夹" / "类3").exists(),
              "Backspace 一次撤回整批图库收藏副本")

        drag_pair(page.locator('#card-grid .cat-card[data-dir="类4"]'),
                  page.locator('#card-grid .cat-card[data-dir="类5"]'))
        wait_state(page, "window.photoSorter.selection.filter(k => k.startsWith('dir:')).length === 2",
                   timeout=8000)
        page.locator('#card-grid .cat-card[data-dir="类4"]').click(button="right")
        page.wait_for_selector("#photo-ctx-menu:not(.hidden)", timeout=5000)
        page.click('#photo-ctx-menu button[data-action="delete"]')
        page.wait_for_selector("#modal:not(.hidden)", timeout=5000)
        check("2 个图库/子图库" in page.inner_text("#modal-text"), "批量删除图库有二次确认")
        page.click("#modal-ok")
        page.wait_for_function(
            "() => !window.photoSorter.state.counts.categories.some(c => c.folder === '类4')"
            " && !window.photoSorter.state.counts.categories.some(c => c.folder === '类5')",
            timeout=15000)
        check(not (lib / "类4").exists() and not (lib / "类5").exists(),
              "批量右键【删除】安全移除 2 个空图库")

        page.locator('#card-grid .cat-card[data-dir="类6"]').click(button="right")
        page.wait_for_selector("#photo-ctx-menu:not(.hidden)", timeout=5000)
        check(page.locator('#photo-ctx-menu button[data-action="rename"]').is_visible(),
              "右键未选中图库：只选中它并保留【重命名】")
        page.keyboard.press("Escape")
        page.wait_for_timeout(300)

        page.screenshot(path=str(tmp / "ui-final.png"))

        print("[7g] 历史停用（enabled:false）分类可在设置里一键「启用」（P3-3）")
        st_disabled = page.evaluate(
            """async () => {
              const cats = (window.photoSorter.state.counts.categories || []).map(c => ({
                id: c.id, hotkey: c.hotkey, name: c.name, folder: c.folder, enabled: c.enabled,
              }));
              for (const c of cats) if (c.folder === '类6') c.enabled = false;
              const res = await fetch('/api/categories', { method: 'POST',
                headers: { 'Content-Type': 'application/json', 'X-PhotoSorter': '1' },
                body: JSON.stringify({ categories: cats }) });
              await window.photoSorter.refresh();
              return res.ok;
            }""")
        check(st_disabled, "（准备）把「类6」设成旧版停用状态")
        check(page.locator('#card-grid .cat-card[data-dir="类6"]').count() == 0,
              "停用的分类不在主画布显示（保留原隐藏语义）")
        page.click("#btn-settings")
        page.wait_for_selector("#hotkey-modal:not(.hidden)", timeout=8000)
        page.wait_for_selector('#hotkey-rows .hk-row[data-folder="类6"].is-off', timeout=8000)
        check("已停用" in page.locator('#hotkey-rows .hk-row[data-folder="类6"] .hk-path').inner_text(),
              "停用的分类在设置里标出「已停用」")
        page.locator('#hotkey-rows .hk-row[data-folder="类6"] .hk-enable-btn').click()
        page.wait_for_function(
            "() => { const r = document.querySelector('#hotkey-rows .hk-row[data-folder=\"类6\"]');"
            " return !!r && !r.classList.contains('is-off'); }", timeout=4000)
        check(page.locator('#hotkey-rows .hk-row[data-folder="类6"] .hk-enable-btn').count() == 0,
              "点「启用」后停用标记与按钮消失")
        page.click("#hotkey-save")
        page.wait_for_function("document.getElementById('hotkey-modal').classList.contains('hidden')",
                               timeout=8000)
        wait_state(page, "window.photoSorter.state.counts.categories.some("
                   "c => c.folder === '类6' && c.enabled)")
        check(page.locator('#card-grid .cat-card[data-dir="类6"]').count() == 1,
              "点「启用」并保存后分类卡片回到主画布")

        print("[7h] 无图库空状态点「手动输入路径」：设置能开、聚焦路径框、无 409 红字（P3-4）")
        home_empty = tmp / "home-empty"
        paths.ensure_app_dirs(home_empty)
        state_empty = server.AppState(paths.config_file(home_empty), home_empty,
                                      log=lambda m: None, load_last=False)
        httpd_empty = server.make_server(state_empty, port=0)
        port_empty = httpd_empty.server_address[1]
        threading.Thread(target=httpd_empty.serve_forever, kwargs={"poll_interval": 0.1},
                         daemon=True).start()
        empty_errors = []
        page2 = browser.new_page(viewport={"width": 1280, "height": 860})
        page2.on("console", lambda m: empty_errors.append("console.%s: %s" % (m.type, m.text))
                 if m.type == "error" else None)
        page2.on("pageerror", lambda e: empty_errors.append("pageerror: %s" % e))
        try:
            page2.goto("http://127.0.0.1:%d/" % port_empty, wait_until="load")
            page2.wait_for_function("window.photoSorter && window.photoSorter.state", timeout=20000)
            page2.wait_for_selector("#view-empty:not(.hidden)", timeout=10000)
            page2.click("#hero-manual")
            page2.wait_for_selector("#hotkey-modal:not(.hidden)", timeout=8000)
            page2.wait_for_timeout(600)
            check(page2.evaluate("document.activeElement && document.activeElement.id") == "library-path",
                  "无图库空状态点「手动输入路径」：打开设置并聚焦路径输入框")
            check("还没有打开图库" in page2.inner_text("#hotkey-rows"),
                  "无图库时设置里的快捷键列表显示空状态引导")
            check(not empty_errors,
                  "无图库打开设置不再发 /api/targets（无 409 报错）"
                  + ("：%s" % empty_errors[:2] if empty_errors else ""))
        finally:
            page2.close()
            httpd_empty.shutdown()
            httpd_empty.server_close()

        print("[7h2] 新图库不隐式继承分类 + 设置弹窗显式「导入上次分类配置」")
        home_imp = tmp / "home-import"
        paths.ensure_app_dirs(home_imp)
        lib_new = tmp / "new-lib"
        lib_new.mkdir()
        make_photo(lib_new / "新图.jpg", (60, 60, 60), datetime(2026, 2, 1, 9, 0))
        paths.config_file(home_imp).write_text(json.dumps({
            "version": 2,
            "last_library": str(lib_new.resolve()),
            "categories": [
                {"name": "旧分类A", "folder": "旧分类A", "hotkey": "1", "enabled": True},
                {"name": "旧分类B", "folder": "旧分类B", "hotkey": "2", "enabled": True},
            ],
            "library_categories": {},
        }, ensure_ascii=False), encoding="utf-8")
        state_imp = server.AppState(paths.config_file(home_imp), home_imp,
                                    log=lambda m: None, load_last=True)
        check(state_imp.root == lib_new.resolve(), "上次图库存在时正常打开")
        check(state_imp.categories == [], "打开从未配置过的新图库默认空分类（不隐式继承）")
        httpd_imp = server.make_server(state_imp, port=0)
        port_imp = httpd_imp.server_address[1]
        threading.Thread(target=httpd_imp.serve_forever, kwargs={"poll_interval": 0.1},
                         daemon=True).start()
        imp_errors = []
        page3 = browser.new_page(viewport={"width": 1280, "height": 860})
        page3.on("console", lambda m: imp_errors.append("console.%s: %s" % (m.type, m.text))
                 if m.type == "error" else None)
        page3.on("pageerror", lambda e: imp_errors.append("pageerror: %s" % e))
        try:
            page3.goto("http://127.0.0.1:%d/" % port_imp, wait_until="load")
            page3.wait_for_function("window.photoSorter && window.photoSorter.state", timeout=20000)
            page3.wait_for_selector("#view-cards:not(.hidden)", timeout=10000)
            check(page3.evaluate("window.photoSorter.state.counts.categories.length") == 0,
                  "新图库主画布 0 个分类")
            page3.click("#btn-settings")
            page3.wait_for_selector("#hotkey-modal:not(.hidden)", timeout=8000)
            page3.wait_for_function(
                "() => !document.getElementById('btn-import-last-categories').disabled",
                timeout=8000)
            check("2" in page3.inner_text("#hotkey-import-tip"),
                  "设置弹窗提示可导入上一次保存的 2 个分类")
            page3.click("#btn-import-last-categories")
            wait_state(page3, "window.photoSorter.state.counts.categories.length === 2",
                       timeout=10000)
            check(page3.evaluate(
                "window.photoSorter.state.counts.categories.map(c => c.name).join(',')")
                == "旧分类A,旧分类B", "点「导入上次分类配置」后显式复制上次分类")
            page3.wait_for_function(
                "() => document.querySelectorAll('#hotkey-rows .hk-row').length === 2",
                timeout=8000)
            check(page3.locator('#btn-import-last-categories').is_disabled(),
                  "当前图库已有分类后导入按钮禁用（不覆盖）")
            check(not imp_errors, "导入流程无 JS 报错"
                  + ("：%s" % imp_errors[:2] if imp_errors else ""))
        finally:
            page3.close()
            httpd_imp.shutdown()
            httpd_imp.server_close()

        print("[7i] 视频支持：投喂 / 仅视频筛选 / 播放预览 / 释放句柄后立即移动删除")
        video_fixture = ROOT / "tests" / "fixtures" / "sample.webm"
        check(video_fixture.is_file(), "测试用真实可播放视频 fixture 存在")
        # 1) 浏览器上传投喂真实 webm：按原文件名/mtime 进 未分类
        video_feed_src = tmp / "投喂视频.webm"
        shutil.copy2(video_fixture, video_feed_src)
        vfeed_ts = datetime(2026, 4, 5, 10, 0).timestamp()
        os.utime(video_feed_src, (vfeed_ts, vfeed_ts))
        page.wait_for_selector("#view-cards:not(.hidden)", timeout=5000)
        total_before_vfeed = page.evaluate("window.photoSorter.state.counts.total")
        page.click("#btn-feed")
        page.wait_for_selector("#feed-modal:not(.hidden)", timeout=5000)
        page.set_input_files("#feed-file-input", str(video_feed_src))
        wait_state(page, "window.photoSorter.state.counts.total === %d" % (total_before_vfeed + 1),
                   timeout=20000)
        fed_video = lib / "未分类" / "投喂视频.webm"
        check(fed_video.is_file() and fed_video.read_bytes() == video_fixture.read_bytes(),
              "投喂视频按原格式/原文件名复制进 未分类/")
        check(abs(fed_video.stat().st_mtime - vfeed_ts) < 3, "投喂视频保留原 mtime")
        check("成功存档 1 张" in page.inner_text("#feed-result"), "投喂弹窗反馈成功存档 1 张")
        page.click("#feed-close")
        page.wait_for_function("document.getElementById('feed-modal').classList.contains('hidden')")

        # 2) 建两个新分类：混排目录放 2 图 + 2 视频；归档目录作为批量/单张移动目标
        for cat_name in ("视频混排", "视频归档"):
            page.click("#btn-add-category")
            page.wait_for_selector("#prompt-modal:not(.hidden)", timeout=5000)
            page.fill("#prompt-input", cat_name)
            page.click("#prompt-ok")
            page.wait_for_function(
                "() => window.photoSorter.state.counts.categories.some(c => c.name === '%s')"
                % cat_name, timeout=8000)
        mix_dir = lib / "视频混排"
        mix_dir.mkdir(exist_ok=True)
        make_photo(mix_dir / "山景.jpg", (80, 140, 90), datetime(2026, 3, 1, 9, 0))
        make_photo(mix_dir / "湖面.png", (40, 90, 200), datetime(2026, 3, 2, 9, 0))
        video_times = {}
        for vname, when in (("海边.webm", datetime(2026, 3, 3, 9, 0)),
                            ("城市.webm", datetime(2026, 3, 4, 9, 0))):
            dst = mix_dir / vname
            shutil.copy2(video_fixture, dst)
            os.utime(dst, (when.timestamp(), when.timestamp()))
            video_times[vname] = when
        page.click("#btn-refresh")
        wait_state(page, "window.photoSorter.state.counts.categories.some("
                   "c => c.name === '视频混排' && c.count === 4)", timeout=15000)
        page.locator('#card-grid .cat-card[data-dir="视频混排"]').click()
        page.wait_for_selector("#view-browse:not(.hidden)", timeout=8000)
        wait_state(page, "window.photoSorter.browse && window.photoSorter.browse.rel === '视频混排' "
                   "&& window.photoSorter.browse.items.length === 4", timeout=10000)
        check(page.locator("#view-browse .media-filter-btn").count() == 3,
              "目录浏览工具栏有 全部 / 仅图片 / 仅视频 三个过滤按钮")
        check(page.locator('#view-browse .media-filter-btn[data-media="all"].is-active').count() == 1,
              "默认媒体过滤为「全部」")
        check(page.locator("#browse-photos .photo-card").count() == 4,
              "全部模式混排显示 2 图 + 2 视频")
        check(page.locator("#browse-photos .photo-card[data-media='video']").count() == 2
              and page.locator("#browse-photos .photo-card .video-badge").count() == 2,
              "视频卡片叠有清晰 ▶ 视频角标（只有视频卡有）")
        thumb_ok = page.evaluate("""async () => {
          const img = document.querySelector("#browse-photos .photo-card[data-media='video'] img");
          if (!img) return false;
          if (!img.complete) {
            await new Promise((r) => { img.onload = r; img.onerror = r; setTimeout(r, 3000); });
          }
          return img.naturalWidth > 0;
        }""")
        check(thumb_ok, "视频卡片缩略图在 Edge 里实际加载成功（系统首帧或 SVG 占位）")

        # 3) 仅视频过滤：网格/全选/框选/右键都只作用于筛选出的 2 个视频
        page.click('#view-browse .media-filter-btn[data-media="video"]')
        wait_state(page, "window.photoSorter.mediaFilter === 'video' "
                   "&& window.photoSorter.browse.items.length === 2 "
                   "&& document.querySelectorAll('#browse-photos .photo-card').length === 2",
                   timeout=10000)
        check(page.locator('#view-browse .media-filter-btn[data-media="video"].is-active').count() == 1,
              "切到「仅视频」按钮高亮")
        check(page.locator("#browse-photos .photo-card[data-media='video']").count() == 2
              and page.locator("#browse-photos .photo-card .video-badge").count() == 2,
              "仅视频模式当前网格只显示 2 个视频")
        check("仅视频" in page.inner_text("#browse-sub") and "全部 4" in page.inner_text("#browse-sub"),
              "目录标题同步显示筛选计数（仅视频 2 个 / 全部 4 个）")

        page.click("#btn-select-all")
        wait_state(page, "window.photoSorter.selection.filter(k => k.startsWith('photo:')).length === 2",
                   timeout=5000)
        check("已加载" in (page.get_attribute("#btn-select-all", "title") or ""),
              "全选按钮 title 明确说明只选当前已加载的筛选结果")
        check(any("当前已加载" in t for t in page.locator(".toast").all_inner_texts()),
              "全选 toast 文案与实际（当前已加载）对齐")
        sel_types = page.evaluate(
            "window.photoSorter.selection.map(k => k.slice(6)).map(id => "
            "window.photoSorter.browse.items.find(p => p.id === id)).map(p => p && p.media_type)")
        check(sel_types == ["video", "video"], "全选只选中当前筛选出的 2 个视频")
        page.locator("#browse-photos .photo-card.is-selected").first.click(button="right")
        page.wait_for_selector("#photo-ctx-menu:not(.hidden)", timeout=5000)
        check("已选 2 项" in page.inner_text("#photo-ctx-menu"),
              "仅视频筛选下右键批量菜单只针对 2 个筛选出的视频")
        page.keyboard.press("Escape")
        page.wait_for_function("document.getElementById('photo-ctx-menu').classList.contains('hidden')")
        if page.locator("#btn-multiselect").get_attribute("aria-pressed") == "true":
            page.click("#btn-multiselect")
            page.wait_for_timeout(200)

        # 拉框：只可能选中筛选后的 2 个视频
        boxes2 = [page.locator("#browse-photos .photo-card").nth(i).bounding_box() for i in range(2)]
        page.mouse.move(min(b["x"] for b in boxes2) + 4, min(b["y"] for b in boxes2) + 4)
        page.mouse.down()
        page.mouse.move(max(b["x"] + b["width"] for b in boxes2) - 4,
                        max(b["y"] + b["height"] for b in boxes2) - 4, steps=10)
        page.mouse.up()
        wait_state(page, "window.photoSorter.selection.filter(k => k.startsWith('photo:')).length === 2",
                   timeout=5000)
        boxed_types = page.evaluate(
            "window.photoSorter.selection.map(k => k.slice(6)).map(id => "
            "window.photoSorter.browse.items.find(p => p.id === id)).map(p => p && p.media_type)")
        check(boxed_types == ["video", "video"], "拉框框选只选中筛选出的 2 个视频")
        page.click("#browse-sub")
        wait_state(page, "window.photoSorter.selection.length === 0", timeout=5000)

        # 4) 仅视频状态下批量归类 → 移走 2 视频后出现清晰空态提示 → Backspace 撤回
        page.click("#btn-select-all")
        wait_state(page, "window.photoSorter.selection.filter(k => k.startsWith('photo:')).length === 2",
                   timeout=5000)
        page.click("#btn-classify-selected")
        page.wait_for_selector("#classify-modal:not(.hidden)", timeout=8000)
        check("已勾选 2 张照片" in page.inner_text("#classify-text"),
              "仅视频筛选下批量分类只统计 2 个筛选出的视频")
        page.click('#classify-grid .classify-choice[data-target="视频归档"]')
        wait_state(page, "window.photoSorter.browse && window.photoSorter.browse.items.length === 0 "
                   "&& window.photoSorter.browse.allTotal === 2", timeout=15000)
        check((lib / "视频归档" / "海边.webm").is_file()
              and (lib / "视频归档" / "城市.webm").is_file(),
              "批量归类把 2 个筛选出的视频移进「视频归档」")
        check((lib / "视频混排" / "山景.jpg").is_file() and (lib / "视频混排" / "湖面.png").is_file(),
              "仅视频批量操作没有误动筛选外的 2 张图片")
        empty_visible = page.locator("#browse-empty").is_visible()
        empty_text = page.inner_text("#browse-empty")
        check(empty_visible and "仅视频" in empty_text and "全部" in empty_text,
              "全是图片的文件夹筛「仅视频」时给出清晰空态提示（实际：%s）" % empty_text.replace("\n", " / "))
        page.wait_for_timeout(300)
        page.keyboard.press("Backspace")
        wait_state(page, "window.photoSorter.browse && window.photoSorter.browse.items.length === 2",
                   timeout=15000)
        check((mix_dir / "海边.webm").is_file() and (mix_dir / "城市.webm").is_file(),
              "Backspace 一次撤回整批视频归类")
        if page.locator("#btn-multiselect").get_attribute("aria-pressed") == "true":
            page.click("#btn-multiselect")
            page.wait_for_timeout(200)

        # 5) 仅视频状态下点「开始分类」= 纯视频分拣页；播放中立刻 Delete 不报错
        page.click("#btn-browse-sort")
        page.wait_for_selector("#view-sort:not(.hidden)", timeout=8000)
        wait_state(page, "window.photoSorter.sort && window.photoSorter.sort.items.length === 2",
                   timeout=10000)
        sort_media = page.evaluate("window.photoSorter.sort.items.map(p => p.media_type)")
        check(sort_media == ["video", "video"], "仅视频筛选下开始分类只遍历 2 个视频（纯视频分拣）")
        check(page.locator("#sort-media-chip:not(.hidden)").count() == 1
              and "仅视频" in page.inner_text("#sort-media-chip"), "分拣页显示「仅视频分拣」模式标")
        check(page.locator("#sort-video:not(.hidden)").count() == 1
              and page.locator("#sort-img").is_hidden(), "分拣页遇到视频切换为 <video> 播放器")
        # P3-4：<video> 聚焦时方向键交还播放器（不翻页），A/D 仍翻页
        sort_focus_tag = page.evaluate("""() => {
          const v = document.getElementById('sort-video');
          v.focus();
          return document.activeElement && document.activeElement.tagName;
        }""")
        check(sort_focus_tag == "VIDEO", "分拣页 <video> 可获得焦点")
        sort_cur0 = page.evaluate("window.photoSorter.sort.cursor")
        page.keyboard.press("ArrowRight")
        page.wait_for_timeout(250)
        check(page.evaluate("window.photoSorter.sort.cursor") == sort_cur0,
              "P3-4 分拣页 <video> 聚焦时 ArrowRight 不切页（交还系统播放器拖进度条）")
        page.keyboard.press("d")
        wait_state(page, "window.photoSorter.sort.cursor === %d" % (sort_cur0 + 1), timeout=5000)
        check(page.evaluate("window.photoSorter.sort.cursor") == sort_cur0 + 1,
              "P3-4 分拣页 <video> 聚焦时 D 仍切下一条")
        page.keyboard.press("a")
        wait_state(page, "window.photoSorter.sort.cursor === %d" % sort_cur0, timeout=5000)
        play_sort = page.evaluate("""async () => {
          const v = document.getElementById('sort-video');
          v.muted = true;
          await v.play();
          await new Promise((r) => setTimeout(r, 400));
          return { ready: v.readyState, t: v.currentTime, paused: v.paused, dur: v.duration,
                   err: v.error && v.error.code };
        }""")
        check(play_sort["ready"] >= 2 and play_sort["t"] > 0.05 and not play_sort["paused"],
              "分拣页视频真实播放（currentTime 推进：%s）" % play_sort)
        sort_deleted_name = page.evaluate(
            "window.photoSorter.sort.items[window.photoSorter.sort.cursor].name")
        trash_before_v = page.evaluate("window.photoSorter.state.counts.trash")
        page.keyboard.press("Delete")              # 播放中立刻删除：前端先释放句柄再 POST
        wait_state(page, "window.photoSorter.state.counts.trash === %d" % (trash_before_v + 1),
                   timeout=15000)
        wait_state(page, "window.photoSorter.sort.items.length === 1", timeout=8000)
        check(not (mix_dir / sort_deleted_name).exists(),
              "播放中立刻 Delete 成功移入回收站（无 WinError 32 占用）")
        page.wait_for_timeout(300)
        page.keyboard.press("Backspace")
        wait_state(page, "window.photoSorter.state.counts.trash === %d" % trash_before_v,
                   timeout=15000)
        wait_state(page, "window.photoSorter.sort.items.length === 2", timeout=8000)
        check((mix_dir / sort_deleted_name).is_file(), "Backspace 撤回后视频回到原文件夹")
        page.keyboard.press("Escape")
        page.wait_for_selector("#view-browse:not(.hidden)", timeout=8000)
        wait_state(page, "window.photoSorter.browse && window.photoSorter.browse.items.length === 2",
                   timeout=8000)

        # 6) 看原图/看视频弹窗：播放 → 切下一条 → 播放中立即删除/移动都不报错
        page.locator('#browse-photos .photo-card[data-media="video"]').first.click()
        page.wait_for_selector("#preview-modal:not(.hidden)", timeout=8000)
        wait_state(page, "window.photoSorter.preview && window.photoSorter.preview.items.length === 2",
                   timeout=5000)
        check(page.locator("#preview-video:not(.hidden)").count() == 1
              and page.locator("#preview-img").is_hidden(),
              "看原图弹窗遇到视频切换为 <video> 播放器")
        check("看视频" in page.inner_text("#preview-meta"), "预览标题标明「看视频」")
        first_video_title = page.inner_text("#preview-title")
        # P3-4：预览弹窗 <video> 聚焦时方向键交还播放器（不翻页），A/D 仍翻页
        prev_focus_tag = page.evaluate("""() => {
          const v = document.getElementById('preview-video');
          v.focus();
          return document.activeElement && document.activeElement.tagName;
        }""")
        check(prev_focus_tag == "VIDEO", "预览弹窗 <video> 可获得焦点")
        prev_cur0 = page.evaluate("window.photoSorter.preview.cursor")
        page.keyboard.press("ArrowRight")
        page.wait_for_timeout(250)
        check(page.evaluate("window.photoSorter.preview.cursor") == prev_cur0
              and page.inner_text("#preview-title") == first_video_title,
              "P3-4 预览 <video> 聚焦时 ArrowRight 不切页（交还系统播放器拖进度条）")
        page.keyboard.press("d")
        page.wait_for_function(
            "document.getElementById('preview-title').textContent !== %r" % first_video_title,
            timeout=8000)
        check(page.evaluate("window.photoSorter.preview.cursor") == prev_cur0 + 1,
              "P3-4 预览 <video> 聚焦时 D 仍切下一条")
        page.keyboard.press("a")
        page.wait_for_function(
            "document.getElementById('preview-title').textContent === %r" % first_video_title,
            timeout=8000)
        wait_state(page, "window.photoSorter.preview.cursor === %d" % prev_cur0, timeout=5000)
        play_prev = page.evaluate("""async () => {
          const v = document.getElementById('preview-video');
          v.muted = true;
          await v.play();
          await new Promise((r) => setTimeout(r, 400));
          return { ready: v.readyState, t: v.currentTime, paused: v.paused,
                   err: v.error && v.error.code };
        }""")
        check(play_prev["ready"] >= 2 and play_prev["t"] > 0.05 and not play_prev["paused"],
              "预览弹窗视频真实播放（currentTime 推进：%s）" % play_prev)
        page.click("#preview-next")
        page.wait_for_function(
            "document.getElementById('preview-title').textContent !== %r" % first_video_title,
            timeout=8000)
        page.wait_for_timeout(300)
        check(page.evaluate("window.photoSorter.preview.videoId === "
                            "window.photoSorter.preview.items[window.photoSorter.preview.cursor].id"),
              "播放中切换下一条视频：旧播放器释放并载入下一条")
        page.click("#preview-prev")
        page.wait_for_function(
            "document.getElementById('preview-title').textContent === %r" % first_video_title,
            timeout=8000)
        page.wait_for_timeout(250)
        # P2-1：2 条视频列表，首条播放中 40ms 连点两次 #preview-next 不能卡死
        page.evaluate("""async () => {
          const v = document.getElementById('preview-video');
          v.muted = true; await v.play(); await new Promise((r) => setTimeout(r, 120));
        }""")
        page.evaluate("""async () => {
          const b = document.getElementById('preview-next');
          b.click();
          await new Promise((r) => setTimeout(r, 40));
          b.click();
        }""")
        page.wait_for_function("""() => {
          const P = window.photoSorter.preview;
          const v = document.getElementById('preview-video');
          return P && P.cursor === 1 && P.items[1] && P.items[1].media_type === 'video'
            && document.getElementById('preview-title').textContent === P.items[1].name
            && P.videoId === P.items[1].id && !v.classList.contains('hidden')
            && v.readyState >= 1;
        }""", timeout=8000)
        check(True, "P2-1 2 条视频列表：播放中 40ms 连点两次 #preview-next 正确切到第 2 条（不卡死）")
        page.click("#preview-prev")
        page.wait_for_function(
            "document.getElementById('preview-title').textContent === %r" % first_video_title,
            timeout=8000)
        page.wait_for_timeout(250)
        # P2-1：同样场景改用 40ms 连按两次 D
        page.evaluate("""async () => {
          const v = document.getElementById('preview-video');
          v.muted = true; await v.play(); await new Promise((r) => setTimeout(r, 120));
        }""")
        page.keyboard.press("d")
        page.wait_for_timeout(40)
        page.keyboard.press("d")
        page.wait_for_function("""() => {
          const P = window.photoSorter.preview;
          const v = document.getElementById('preview-video');
          return P && P.cursor === 1 && P.items[1]
            && document.getElementById('preview-title').textContent === P.items[1].name
            && P.videoId === P.items[1].id && !v.classList.contains('hidden')
            && v.readyState >= 1;
        }""", timeout=8000)
        check(True, "P2-1 2 条视频列表：播放中 40ms 连按两次 D 正确切到第 2 条（不卡死）")
        page.click("#preview-prev")
        page.wait_for_function(
            "document.getElementById('preview-title').textContent === %r" % first_video_title,
            timeout=8000)
        page.wait_for_timeout(250)
        # 播放中立刻删除
        page.evaluate("""async () => {
          const v = document.getElementById('preview-video');
          v.muted = true; await v.play(); await new Promise((r) => setTimeout(r, 350));
        }""")
        trash_before_p = page.evaluate("window.photoSorter.state.counts.trash")
        page.click("#preview-delete")
        page.wait_for_selector("#modal:not(.hidden)", timeout=5000)
        page.click("#modal-ok")
        wait_state(page, "window.photoSorter.state.counts.trash === %d" % (trash_before_p + 1),
                   timeout=15000)
        check(not (mix_dir / first_video_title).exists(),
              "预览播放中立刻删除成功移入回收站（无文件占用报错）")
        page.wait_for_timeout(300)
        page.keyboard.press("Backspace")
        wait_state(page, "window.photoSorter.state.counts.trash === %d" % trash_before_p,
                   timeout=15000)
        wait_state(page, "window.photoSorter.preview && "
                   "window.photoSorter.preview.items[window.photoSorter.preview.cursor].name === %r"
                   % first_video_title, timeout=10000)
        check((mix_dir / first_video_title).is_file(), "预览里 Backspace 撤回后视频回到原处")
        # 播放中立刻分类移动
        page.evaluate("""async () => {
          const v = document.getElementById('preview-video');
          v.muted = true; await v.play(); await new Promise((r) => setTimeout(r, 350));
        }""")
        page.click("#preview-classify")
        page.wait_for_selector("#classify-modal:not(.hidden)", timeout=8000)
        page.click('#classify-grid .classify-choice[data-target="视频归档"]')
        wait_state(page, "window.photoSorter.state.counts.categories.some("
                   "c => c.name === '视频归档' && c.count === 1)", timeout=15000)
        check((lib / "视频归档" / first_video_title).is_file(),
              "预览播放中立刻分类移动视频成功（无 WinError 32）")
        page.wait_for_timeout(300)
        page.keyboard.press("Backspace")
        wait_state(page, "window.photoSorter.state.counts.categories.some("
                   "c => c.name === '视频归档' && c.count === 0)", timeout=15000)
        check((mix_dir / first_video_title).is_file(), "预览里 Backspace 撤回移动后视频回到原处")
        page.click("#preview-close")
        page.wait_for_function(
            "document.getElementById('preview-modal').classList.contains('hidden')", timeout=5000)
        check(page.evaluate("""() => {
          const v = document.getElementById('preview-video');
          return !v.getAttribute('src') && v.paused;
        }"""), "关闭预览后播放器已 pause、移除 src 并 load 释放句柄")

        # 7) 仅图片过滤 + 切回全部
        page.click('#view-browse .media-filter-btn[data-media="image"]')
        wait_state(page, "window.photoSorter.mediaFilter === 'image' "
                   "&& window.photoSorter.browse.items.length === 2", timeout=10000)
        check(page.locator("#browse-photos .photo-card[data-media='image']").count() == 2
              and page.locator("#browse-photos .photo-card .video-badge").count() == 0,
              "仅图片模式只显示 2 张图片且没有视频角标")
        page.click('#view-browse .media-filter-btn[data-media="all"]')
        wait_state(page, "window.photoSorter.mediaFilter === 'all' "
                   "&& window.photoSorter.browse.items.length === 4", timeout=10000)
        check(page.locator("#browse-photos .photo-card").count() == 4, "切回全部恢复混排 4 个文件")

        # P3-1：预览首条是视频时连点两次 #preview-next，必须从 0 直接到 2 不丢步
        page.locator('#browse-photos .photo-card[data-media="video"]').first.click()
        page.wait_for_selector("#preview-modal:not(.hidden)", timeout=8000)
        wait_state(page, "window.photoSorter.preview && window.photoSorter.preview.items.length === 4 "
                   "&& window.photoSorter.preview.cursor === 0", timeout=5000)
        check(page.evaluate("window.photoSorter.preview.items[0].media_type") == "video",
              "P3-1 准备：全部视图预览首条是视频（旧实现会等 100ms 释放才推进）")
        page.evaluate("""() => {
          const b = document.getElementById('preview-next');
          b.click();
          b.click();
        }""")
        wait_state(page, "window.photoSorter.preview && window.photoSorter.preview.cursor === 2",
                   timeout=5000)
        page.wait_for_function(
            "document.getElementById('preview-title').textContent === "
            "window.photoSorter.preview.items[2].name", timeout=8000)
        check(page.evaluate("window.photoSorter.preview.cursor") == 2,
              "P3-1 连点两次 #preview-next 从 0 到 2 不丢步")
        check(page.evaluate("""() => {
          const v = document.getElementById('preview-video');
          return v.classList.contains('hidden') && !v.getAttribute('src') && v.paused;
        }"""), "P3-1 连点离开旧视频后播放器句柄完整释放")
        page.click("#preview-close")
        page.wait_for_function(
            "document.getElementById('preview-modal').classList.contains('hidden')", timeout=5000)
        wait_state(page, "window.photoSorter.preview === null", timeout=5000)

        # P2-2：预览弹窗 video 聚焦 → 按 D 切到图片 → ArrowLeft 必须能翻回上一张
        page.locator('#browse-photos .photo-card[data-media="video"]').nth(1).click()
        page.wait_for_selector("#preview-modal:not(.hidden)", timeout=8000)
        wait_state(page, "window.photoSorter.preview && window.photoSorter.preview.items.length === 4 "
                   "&& window.photoSorter.preview.cursor === 1", timeout=5000)
        check(page.evaluate("window.photoSorter.preview.items[1].media_type") == "video"
              and page.evaluate("window.photoSorter.preview.items[2].media_type") == "image",
              "P2-2 准备：预览第 2 条是视频、第 3 条是图片")
        check(page.evaluate("""() => {
          const v = document.getElementById('preview-video');
          v.focus();
          return document.activeElement === v;
        }"""), "P2-2 预览 video 获得焦点")
        page.keyboard.press("d")
        page.wait_for_function(
            "document.getElementById('preview-title').textContent === "
            "window.photoSorter.preview.items[2].name", timeout=8000)
        page.wait_for_timeout(150)
        check(page.evaluate("window.photoSorter.preview.cursor") == 2
              and page.locator("#preview-video").is_hidden()
              and page.evaluate("!document.activeElement || document.activeElement.tagName !== 'VIDEO'"),
              "P2-2 预览 video 聚焦按 D 切到图片后 video 隐藏且失焦")
        page.keyboard.press("ArrowLeft")
        page.wait_for_function(
            "document.getElementById('preview-title').textContent === "
            "window.photoSorter.preview.items[1].name", timeout=8000)
        check(page.evaluate("window.photoSorter.preview.cursor") == 1,
              "P2-2 预览切到图片后 ArrowLeft 成功翻回上一张视频（不被隐藏 video 占焦点拦截）")
        page.click("#preview-close")
        page.wait_for_function(
            "document.getElementById('preview-modal').classList.contains('hidden')", timeout=5000)

        # P2-2：分拣页视频聚焦 → 按 D 切到图片 → ArrowLeft 同样必须能翻回上一张
        page.click("#btn-browse-sort")
        page.wait_for_selector("#view-sort:not(.hidden)", timeout=8000)
        wait_state(page, "window.photoSorter.sort && window.photoSorter.sort.items.length === 4",
                   timeout=10000)
        check(page.evaluate("window.photoSorter.sort.items[0].media_type") == "video"
              and page.evaluate("window.photoSorter.sort.items[2].media_type") == "image",
              "P2-2 准备：全部视图分拣前两条是视频、第 3 条是图片")
        page.evaluate("() => document.getElementById('sort-video').focus()")
        page.keyboard.press("d")              # 第 1 条视频 → 第 2 条视频
        wait_state(page, "window.photoSorter.sort.cursor === 1", timeout=5000)
        page.wait_for_timeout(250)
        check(page.evaluate("""() => {
          const v = document.getElementById('sort-video');
          v.focus();
          return document.activeElement === v && !v.classList.contains('hidden');
        }"""), "P2-2 分拣页第 2 条视频获得焦点")
        page.keyboard.press("d")              # 第 2 条视频 → 第 3 条图片
        wait_state(page, "window.photoSorter.sort.cursor === 2", timeout=5000)
        page.wait_for_function(
            "document.getElementById('sort-name').textContent === "
            "window.photoSorter.sort.items[2].name", timeout=8000)
        check(page.locator("#sort-video").is_hidden()
              and page.evaluate("!document.activeElement || document.activeElement.tagName !== 'VIDEO'"),
              "P2-2 分拣页 video 聚焦按 D 切到图片后 video 隐藏且失焦")
        page.keyboard.press("ArrowLeft")
        wait_state(page, "window.photoSorter.sort.cursor === 1", timeout=5000)
        check(page.evaluate("window.photoSorter.sort.cursor") == 1,
              "P2-2 分拣页切到图片后 ArrowLeft 成功翻回上一张视频（不被隐藏 video 占焦点拦截）")
        page.wait_for_timeout(100)
        page.keyboard.press("Escape")
        page.wait_for_selector("#view-browse:not(.hidden)", timeout=8000)
        wait_state(page, "window.photoSorter.browse && window.photoSorter.browse.items.length === 4",
                   timeout=8000)

        bad_toasts = page.locator(".toast.error").all_inner_texts()
        check(not any(("WinError" in t or "拒绝访问" in t or "占用" in t or "失败" in t)
                      for t in bad_toasts),
              "视频投喂/筛选/播放/移动/删除全程没有红色失败提示"
              + ("：%s" % bad_toasts[:2] if bad_toasts else ""))
        page.click("#browse-back")
        page.wait_for_selector("#view-cards:not(.hidden)", timeout=5000)

        # P3-3：目录里有子目录、直属文件被筛选掉时，不误显「没有图片/视频」空态
        page.click("#btn-add-category")
        page.wait_for_selector("#prompt-modal:not(.hidden)", timeout=5000)
        page.fill("#prompt-input", "子目录筛测")
        page.click("#prompt-ok")
        page.wait_for_function(
            "() => window.photoSorter.state.counts.categories.some(c => c.name === '子目录筛测')",
            timeout=8000)
        sub_root = lib / "子目录筛测"
        make_photo(sub_root / "顶图.jpg", (100, 140, 180), datetime(2026, 3, 6, 9, 0))
        make_photo(sub_root / "子目录" / "子图.jpg", (160, 120, 90), datetime(2026, 3, 7, 9, 0))
        page.click("#btn-refresh")
        wait_state(page, "window.photoSorter.state.counts.categories.some("
                   "c => c.name === '子目录筛测' && c.count === 2)", timeout=15000)
        page.locator('#card-grid .cat-card[data-dir="子目录筛测"]').click()
        page.wait_for_selector("#view-browse:not(.hidden)", timeout=8000)
        wait_state(page, "window.photoSorter.browse && window.photoSorter.browse.rel === '子目录筛测' "
                   "&& window.photoSorter.browse.dirs.length === 1", timeout=10000)
        page.click('#view-browse .media-filter-btn[data-media="video"]')
        wait_state(page, "window.photoSorter.mediaFilter === 'video' "
                   "&& window.photoSorter.browse.items.length === 0 "
                   "&& window.photoSorter.browse.dirs.length === 1", timeout=10000)
        check(page.locator("#browse-dirs .cat-card").count() == 1,
              "P3-3 筛选掉直属文件后子目录卡片仍然显示")
        check(page.locator("#browse-empty").is_hidden(),
              "P3-3 目录里还有子目录时不误显「没有图片/视频」空态")
        page.click('#view-browse .media-filter-btn[data-media="all"]')
        wait_state(page, "window.photoSorter.mediaFilter === 'all' "
                   "&& window.photoSorter.browse.items.length === 1 "
                   "&& window.photoSorter.browse.dirs.length === 1", timeout=10000)
        check(page.locator("#browse-photos .photo-card").count() == 1,
              "P3-3 切回全部后直属图片恢复显示（子目录仍在）")
        page.click("#browse-back")
        page.wait_for_selector("#view-cards:not(.hidden)", timeout=5000)

        print("[7j] 复制撤回身份校验 + 撤回栈/设置/预览回归")

        # P2-9：回收站自定义保留天数留空/非法值不提交，避免 Number('')===0 误存「永不清理」
        page.wait_for_selector("#view-cards:not(.hidden)", timeout=5000)
        page.click('#card-grid .cat-card[data-kind="trash"]')
        page.wait_for_selector("#view-trash:not(.hidden)", timeout=8000)
        ret_before = page.evaluate("window.photoSorter.state.settings.retention_days")
        page.select_option("#trash-retention", "custom")
        page.wait_for_selector("#retention-custom-wrap:not(.hidden)", timeout=5000)
        page.fill("#retention-custom", "   ")
        page.click("#retention-apply")
        page.wait_for_timeout(300)
        check(page.evaluate("window.photoSorter.state.settings.retention_days") == ret_before,
              "P2-9 自定义保留天数留空(空格)被拒绝，不会误存为 0=永不清理")
        check(any("保留天数" in t for t in page.locator(".toast").all_inner_texts()),
              "P2-9 留空保留天数给出明确错误提示")
        page.fill("#retention-custom", "1.5")
        page.click("#retention-apply")
        page.wait_for_timeout(300)
        check(page.evaluate("window.photoSorter.state.settings.retention_days") == ret_before,
              "P2-9 非整数保留天数被拒绝不提交")
        page.click("#trash-back")
        page.wait_for_selector("#view-cards:not(.hidden)", timeout=5000)

        # P2-9：弹窗遮罩关闭必须 mousedown 与 click 都发生在遮罩自身
        page.click("#btn-add-category")
        page.wait_for_selector("#prompt-modal:not(.hidden)", timeout=5000)
        page.dispatch_event("#prompt-modal .modal-backdrop", "click")
        check(page.locator("#prompt-modal:not(.hidden)").count() == 1,
              "P2-9 只有遮罩 click、没有遮罩 mousedown 时不关弹窗")
        page.dispatch_event("#prompt-input", "mousedown")
        page.dispatch_event("#prompt-modal .modal-backdrop", "click")
        check(page.locator("#prompt-modal:not(.hidden)").count() == 1,
              "P2-9 mousedown 在弹窗内、click 划到遮罩也不误关")
        page.click("#prompt-modal .modal-backdrop", position={"x": 6, "y": 6})
        page.wait_for_function(
            "document.getElementById('prompt-modal').classList.contains('hidden')", timeout=5000)
        check(True, "P2-9 真实点击遮罩（mousedown+click 都在遮罩上）正常关闭")

        # P2-6：设置弹窗未加载完成前保存按钮禁用，强行触发也被拒绝；加载完成后恢复可用
        page.evaluate("""() => {
          window.__origFetch = window.fetch;
          window.__heldTargets = [];
          window.fetch = function(url, opts) {
            if (String(url).includes('/api/targets')) {
              return new Promise((resolve, reject) => {
                window.__heldTargets.push(() => window.__origFetch(url, opts).then(resolve, reject));
              });
            }
            return window.__origFetch(url, opts);
          };
        }""")
        page.click("#btn-settings")
        page.wait_for_selector("#hotkey-modal:not(.hidden)", timeout=5000)
        page.wait_for_timeout(200)
        check(page.locator("#hotkey-save").is_disabled(),
              "P2-6 设置弹窗未加载完成前保存按钮禁用")
        page.evaluate("""() => {
          document.getElementById('hotkey-save').dispatchEvent(
            new MouseEvent('click', { bubbles: true, cancelable: true }));
        }""")
        page.wait_for_timeout(150)
        check("加载" in page.inner_text("#hotkey-error"),
              "P2-6 hkTree 未就绪时保存被拒绝并提示")
        check(page.locator("#hotkey-modal:not(.hidden)").count() == 1,
              "P2-6 加载完成前保存不会关闭弹窗/覆盖配置")
        page.evaluate("""() => {
          const held = window.__heldTargets.splice(0);
          window.fetch = window.__origFetch;
          held.forEach(fn => fn());
        }""")
        page.wait_for_selector("#hotkey-rows .hk-row", timeout=8000)
        wait_state(page, "!document.getElementById('hotkey-save').disabled", timeout=5000)
        check(not page.locator("#hotkey-save").is_disabled(),
              "P2-6 设置加载完成后保存按钮恢复可用")
        page.click("#hotkey-cancel")
        page.wait_for_function(
            "document.getElementById('hotkey-modal').classList.contains('hidden')", timeout=5000)

        # P1-1：单张收藏副本被外部修改 → Backspace 撤回拒绝删除并明确提示
        page.wait_for_selector("#view-cards:not(.hidden)", timeout=5000)
        page.click('#card-grid .cat-card[data-kind="unclassified"]')
        page.wait_for_selector("#view-unclassified:not(.hidden)", timeout=8000)
        page.wait_for_timeout(400)
        page.locator("#unclassified-grid .photo-card").first.click()
        page.wait_for_selector("#preview-modal:not(.hidden)", timeout=8000)

        def fav_files():
            d = lib / "收藏夹"
            if not d.exists():
                return set()
            return set(p.relative_to(lib).as_posix() for p in d.rglob("*") if p.is_file())

        fav_before = fav_files()
        fav_count_before = page.evaluate("window.photoSorter.state.counts.favorites")
        page.click("#preview-favorite")
        wait_state(page, "window.photoSorter.state.counts.favorites === %d" % (fav_count_before + 1),
                   timeout=10000)
        fav_new = fav_files() - fav_before
        check(len(fav_new) == 1, "P1-1 准备：收藏生成 1 个新副本")
        single_copy_rel = sorted(fav_new)[0]
        single_copy = lib / Path(single_copy_rel)
        single_copy.write_bytes(single_copy.read_bytes() + b"UI-EDIT")
        page.keyboard.press("Backspace")
        page.wait_for_timeout(600)
        toast_texts = page.locator(".toast").all_inner_texts()
        check(any("副本已被外部修改/替换，为防误删跳过" in t for t in toast_texts),
              "P1-1 单张副本被外部修改后撤回拒绝删除并明确提示"
              + ("：%s" % toast_texts[-2:] if toast_texts else ""))
        check(single_copy.exists(), "P1-1 单张被修改副本完整保留")
        check(page.locator("#preview-modal:not(.hidden)").count() == 1,
              "P1-1 拒绝误删后预览弹窗仍打开")
        page.click("#preview-close")
        page.wait_for_function(
            "document.getElementById('preview-modal').classList.contains('hidden')", timeout=5000)

        # P1-1：批量收藏撤回部分成功 —— 被修改的副本保留并提示，未改动副本正常删除
        if page.locator("#btn-multiselect").get_attribute("aria-pressed") != "true":
            page.click("#btn-multiselect")
            page.wait_for_timeout(150)
        page.locator("#unclassified-grid .photo-card").nth(0).click()
        page.locator("#unclassified-grid .photo-card").nth(1).click()
        wait_state(page, "window.photoSorter.selection.filter(k => k.startsWith('photo:')).length === 2",
                   timeout=5000)
        fav_before = fav_files()
        fav_count_before = page.evaluate("window.photoSorter.state.counts.favorites")
        page.click("#btn-favorite-selected")
        wait_state(page, "window.photoSorter.state.counts.favorites === %d" % (fav_count_before + 2),
                   timeout=10000)
        fav_new = sorted(fav_files() - fav_before)
        check(len(fav_new) == 2, "P1-1 准备：批量收藏生成 2 个新副本")
        mod_copy = lib / Path(fav_new[0])
        keep_copy = lib / Path(fav_new[1])
        mod_copy.write_bytes(mod_copy.read_bytes() + b"BATCH-EDIT")
        page.keyboard.press("Backspace")
        page.wait_for_timeout(800)
        toast_texts = page.locator(".toast").all_inner_texts()
        check(any("副本已被外部修改/替换，为防误删跳过" in t for t in toast_texts),
              "P1-1 批量撤回部分成功时对被修改副本明确提示拒绝误删")
        check(mod_copy.exists() and not keep_copy.exists(),
              "P1-1 批量撤回保留被修改副本、删除未改动副本")
        if page.locator("#btn-multiselect").get_attribute("aria-pressed") == "true":
            page.click("#btn-multiselect")
            page.wait_for_timeout(150)
        page.click("#unclassified-back")
        page.wait_for_selector("#view-cards:not(.hidden)", timeout=5000)

        # P1-1：目录复制撤回 —— 只删未改动副本文件，被修改文件与新增文件完整保留并提示
        def add_cat_ui(name):
            page.click("#btn-add-category")
            page.wait_for_selector("#prompt-modal:not(.hidden)", timeout=5000)
            page.fill("#prompt-input", name)
            page.click("#prompt-ok")
            page.wait_for_function(
                "() => window.photoSorter.state.counts.categories.some(c => c.name === %r)" % name,
                timeout=10000)

        add_cat_ui("复制撤回源")
        add_cat_ui("复制撤回目标")
        src_dir = lib / "复制撤回源"
        make_photo(src_dir / "a.jpg", (90, 120, 150), datetime(2026, 6, 1, 10, 0))
        make_photo(src_dir / "子" / "b.jpg", (150, 90, 120), datetime(2026, 6, 2, 10, 0))
        page.click("#btn-refresh")
        wait_state(page, "window.photoSorter.state.counts.categories.some("
                   "c => c.folder === '复制撤回源' && c.count === 2)", timeout=15000)
        total_before_dir_copy = page.evaluate("window.photoSorter.state.counts.total")
        page.locator('#card-grid .cat-card[data-dir="复制撤回源"]').click(button="right")
        page.wait_for_selector("#photo-ctx-menu:not(.hidden)", timeout=5000)
        page.locator('#photo-ctx-menu button[data-action="classify"]').hover()
        page.wait_for_selector(".ctx-submenu .ctx-target[data-target=\"复制撤回目标\"]", timeout=8000)
        page.click('.ctx-submenu .ctx-mode button[data-mode="copy"]')
        page.wait_for_selector(".ctx-submenu .ctx-target[data-target=\"复制撤回目标\"]", timeout=8000)
        page.click('.ctx-submenu .ctx-target[data-target="复制撤回目标"]')
        wait_state(page, "window.photoSorter.state.counts.total === %d"
                   % (total_before_dir_copy + 2), timeout=15000)
        dest_dir = lib / "复制撤回目标" / "复制撤回源"
        check((dest_dir / "a.jpg").exists() and (dest_dir / "子" / "b.jpg").exists(),
              "P1-1 准备：目录复制生成嵌套副本")
        (dest_dir / "a.jpg").write_bytes((dest_dir / "a.jpg").read_bytes() + b"DIR-EDIT")
        (dest_dir / "新增.txt").write_text("new", encoding="utf-8")
        (dest_dir / "子" / "新加2.txt").write_text("new2", encoding="utf-8")
        page.wait_for_timeout(300)
        page.keyboard.press("Backspace")
        page.wait_for_timeout(800)
        toast_texts = page.locator(".toast").all_inner_texts()
        check(any("副本已被外部修改/替换，为防误删跳过" in t for t in toast_texts),
              "P1-1 目录副本里的文件被外部修改后撤回拒绝误删并提示")
        check(any("新增文件" in t and "完整保留" in t for t in toast_texts),
              "P1-1 目录副本里新放的文件完整保留并明确提示原因")
        check(not (dest_dir / "子" / "b.jpg").exists(),
              "P1-1 目录复制撤回只删未改动的副本文件")
        check((dest_dir / "a.jpg").exists(), "P1-1 被修改的目录副本文件完整保留")
        check((dest_dir / "新增.txt").exists() and (dest_dir / "子" / "新加2.txt").exists(),
              "P1-1 目录副本里新增文件完整保留")
        check((lib / "复制撤回源" / "a.jpg").exists() and (lib / "复制撤回源" / "子" / "b.jpg").exists(),
              "P1-1 目录复制撤回绝不删除原图库")

        # P2-5：分页视图超过第一页（201 张）在预览里收藏/撤回刷新后不重置关窗
        add_cat_ui("P2分页")
        page_dir = lib / "P2分页"
        import io as _io
        from PIL import Image as _Image
        buf = _io.BytesIO()
        _Image.new("RGB", (16, 16), (70, 130, 190)).save(buf, "PNG")
        tiny_png = buf.getvalue()
        for i in range(201):
            p = page_dir / ("p%03d.png" % i)
            p.write_bytes(tiny_png)
            ts = datetime(2026, 7, 1).timestamp() + i
            os.utime(p, (ts, ts))
        page.click("#btn-refresh")
        wait_state(page, "window.photoSorter.state.counts.categories.some("
                   "c => c.folder === 'P2分页' && c.count === 201)", timeout=20000)
        page.locator('#card-grid .cat-card[data-dir="P2分页"]').click()
        page.wait_for_selector("#view-browse:not(.hidden)", timeout=8000)
        wait_state(page, "window.photoSorter.browse && window.photoSorter.browse.rel === 'P2分页' "
                   "&& window.photoSorter.browse.items.length === 200 "
                   "&& window.photoSorter.browse.hasMore", timeout=15000)
        page.click("#browse-more button")
        wait_state(page, "window.photoSorter.browse.items.length === 201 "
                   "&& !window.photoSorter.browse.hasMore", timeout=15000)
        page.locator("#browse-photos .photo-card").last.click()
        page.wait_for_selector("#preview-modal:not(.hidden)", timeout=8000)
        wait_state(page, "window.photoSorter.preview && window.photoSorter.preview.items.length === 201 "
                   "&& window.photoSorter.preview.cursor === 200", timeout=5000)
        fav_before_n = page.evaluate("window.photoSorter.state.counts.favorites")
        page.click("#preview-favorite")
        wait_state(page, "window.photoSorter.state.counts.favorites === %d" % (fav_before_n + 1),
                   timeout=15000)
        page.wait_for_timeout(1500)
        check(page.locator("#preview-modal:not(.hidden)").count() == 1,
              "P2-5 浏览视图第 201 张收藏刷新后预览仍打开（不重置关窗）")
        check(page.evaluate("window.photoSorter.preview && window.photoSorter.preview.cursor") == 200,
              "P2-5 刷新后预览仍定位在第 201 张")
        check(page.evaluate("window.photoSorter.browse.items.length") == 201,
              "P2-5 浏览视图保留已加载的 201 条分页窗口")
        page.keyboard.press("Backspace")
        page.wait_for_timeout(1500)
        check(page.locator("#preview-modal:not(.hidden)").count() == 1
              and page.evaluate("window.photoSorter.browse.items.length") == 201,
              "P2-5 预览内 Backspace 撤回收藏后再刷新仍保留分页窗口与预览")
        page.click("#preview-close")
        page.wait_for_function(
            "document.getElementById('preview-modal').classList.contains('hidden')", timeout=5000)
        page.click("#browse-back")
        page.wait_for_selector("#view-cards:not(.hidden)", timeout=5000)

        # P2-5：时间分类同样保留已加载分页窗口
        page.click('#card-grid .cat-card[data-kind="timeline"]')
        page.wait_for_selector("#view-timeline:not(.hidden)", timeout=8000)
        wait_state(page, "window.photoSorter.timeline && window.photoSorter.timeline.items.length === 200 "
                   "&& window.photoSorter.timeline.hasMore", timeout=15000)
        page.click("#timeline-more button")
        wait_state(page, "window.photoSorter.timeline && window.photoSorter.timeline.items.length > 200 "
                   "&& !window.photoSorter.timeline.hasMore", timeout=15000)
        tl_len = page.evaluate("window.photoSorter.timeline.items.length")
        page.locator("#timeline .photo-card").nth(200).click()
        page.wait_for_selector("#preview-modal:not(.hidden)", timeout=8000)
        wait_state(page, "window.photoSorter.preview && window.photoSorter.preview.cursor === 200",
                   timeout=5000)
        fav_before_n = page.evaluate("window.photoSorter.state.counts.favorites")
        page.click("#preview-favorite")
        wait_state(page, "window.photoSorter.state.counts.favorites === %d" % (fav_before_n + 1),
                   timeout=15000)
        page.wait_for_timeout(1500)
        check(page.locator("#preview-modal:not(.hidden)").count() == 1,
              "P2-5 时间分类第 201 张收藏刷新后预览仍打开")
        check(page.evaluate("window.photoSorter.preview && window.photoSorter.preview.cursor") == 200,
              "P2-5 时间分类刷新后预览焦点仍在第 201 张")
        check(page.evaluate("window.photoSorter.timeline.items.length") >= tl_len,
              "P2-5 时间分类保留已加载的分页窗口长度（>= %d 条）" % tl_len)
        page.click("#preview-close")
        page.wait_for_function(
            "document.getElementById('preview-modal').classList.contains('hidden')", timeout=5000)
        page.click("#timeline-back")
        page.wait_for_selector("#view-cards:not(.hidden)", timeout=5000)
        # 本段故意验证“拒绝误删”会返回 409 /api/undo；浏览器把 4xx 请求记成控制台错误，
        # 这里只剔除这类已断言的预期 409，其它 JS/控制台错误仍会在 [8] 暴露。
        errors[:] = [e for e in errors if not ("409" in e and "/api/undo" in e)]

        print("[8] 心跳与 JS 错误")
        page.wait_for_timeout(1200)
        check("ok" in (page.locator("#heartbeat").get_attribute("class") or ""), "心跳绿灯")
        real_errors = [e for e in errors if "favicon" not in e.lower()]
        check(not real_errors, "无 JS/控制台错误" + ("：%s" % real_errors[:3] if real_errors else ""))

        # ------------------------------------------------------------------
        # [9] 手机端：窄屏触控布局 + LAN 6 位 PIN 解锁 + 预览/分拣全流程 + /connect 引导
        # ------------------------------------------------------------------
        print("[9] 手机端触控布局 / PIN 解锁 / 预览分拣 / 配对引导")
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
        mobile_state.add_category("风景")
        mobile_lan = lan_access.LanAccess(
            enabled=True, pin="135790", secret="ui-smoke-secret-" + "x" * 24,
            loopback_trusted=False,
            candidate_ips=["192.168.50.10", "2408:8207:abcd::20"],
            hostname="smoke-pc", max_attempts=5, attempt_window=60.0)
        mobile_httpd = server.make_server(mobile_state, port=0, lan=mobile_lan)
        mobile_port = int(mobile_httpd.server_address[1])
        mobile_url = "http://127.0.0.1:%d/" % mobile_port
        threading.Thread(target=mobile_httpd.serve_forever,
                         kwargs={"poll_interval": 0.05}, daemon=True).start()
        bridge_httpd = None
        mobile_errors = []
        mpage = None
        cpage = None
        try:
            def on_mobile_console(m):
                if m.type != "error":
                    return
                text = m.text or ""
                loc = getattr(m, "location", None) or {}
                u = loc.get("url", "") if isinstance(loc, dict) else ""
                # 首次未解锁时 /api/state 的 401 是预期流程（不是 JS 异常）
                if "401 (Unauthorized)" in text and "/api/" in u:
                    return
                # /connect 探测不可达候选地址时浏览器记录 ERR_CONNECTION_REFUSED（预期）
                if "/api/health" in u and ("ERR_CONNECTION_REFUSED" in text
                                           or "ERR_ADDRESS_UNREACHABLE" in text
                                           or "ERR_TIMED_OUT" in text):
                    return
                if "/api/thumb" in u and any(code in text for code in
                                             ("403 (Forbidden)", "404 (Not Found)")):
                    return
                mobile_errors.append("console.%s: %s [%s]" % (m.type, text, u))

            def wait_mobile(expr, timeout_ms=15000):
                deadline = time.time() + timeout_ms / 1000.0
                last = None
                while time.time() < deadline:
                    try:
                        if mpage.evaluate("() => " + expr):
                            return
                    except Exception as exc:                      # noqa: BLE001
                        last = exc
                    mpage.wait_for_timeout(120)
                raise RuntimeError("手机端等待超时：%s (%s)" % (expr, last))

            mpage = browser.new_page(viewport={"width": 390, "height": 844}, has_touch=True)
            mpage.on("console", on_mobile_console)
            mpage.on("pageerror", lambda e: mobile_errors.append("pageerror: %s" % e))
            mpage.goto(mobile_url, wait_until="load")
            mpage.wait_for_selector("#mobile-pin-overlay:not(.hidden)", timeout=20000)
            check(mpage.evaluate("document.body.classList.contains('mobile-ui')"),
                  "390×844 窄屏自动进入手机触控布局（mobile-ui）")
            check(not page.evaluate("document.body.classList.contains('mobile-ui')"),
                  "桌面 1480px 宽屏保持原布局（不启用 mobile-ui）")
            check(mpage.evaluate("window.PSMobile && window.PSMobile.isMobile()"),
                  "mobile.js 手机模式标记生效")
            check(mpage.locator("#mobile-pin-overlay #mobile-pin-input").count() == 1,
                  "未认证访问自动弹出 6 位 PIN 解锁弹层")

            # 错误 PIN 有提示；正确 PIN 换 Token 后自动重新载入图库
            mpage.fill("#mobile-pin-input", "000000")
            mpage.click("#mobile-pin-submit")
            mpage.wait_for_function(
                "() => (document.getElementById('mobile-pin-error').textContent || '').includes('连接密码')",
                timeout=8000)
            check("连接密码" in mpage.inner_text("#mobile-pin-error"),
                  "错误 PIN 弹出限流/剩余次数提示")
            mpage.fill("#mobile-pin-input", "135790")
            mpage.click("#mobile-pin-submit")
            wait_mobile("window.photoSorter && window.photoSorter.state "
                        "&& window.photoSorter.state.root", 15000)
            wait_mobile("window.photoSorter.state.counts.total === 3", 8000)
            check(bool(mpage.evaluate("localStorage.getItem('ps_lan_token') || ''")),
                  "PIN 解锁成功后记住 Token")
            check(mpage.locator("#mobile-pin-overlay").is_hidden(),
                  "解锁后 PIN 弹层关闭并载入图库")
            mpage.wait_for_selector("#view-cards:not(.hidden)", timeout=8000)
            check(mpage.evaluate("window.photoSorter.state.root") == str(mobile_lib.resolve()),
                  "PIN 解锁后自动载入图库")

            # 2~3 列自适应卡片 + 顶部「手机连接」入口
            card_cols = mpage.evaluate(
                "getComputedStyle(document.querySelector('#card-grid')).gridTemplateColumns"
                ".split(' ').filter(Boolean).length")
            check(card_cols == 2, "手机端主画布卡片 2 列自适应（实际 %d 列）" % card_cols)
            mpage.click("#btn-mobile-connect")
            mpage.wait_for_selector("#mobile-connect-modal:not(.hidden)", timeout=8000)
            mpage.wait_for_function(
                "() => (document.getElementById('mc-pin') || {}).textContent === '135790'",
                timeout=8000)
            connect_text = mpage.inner_text("#mobile-connect-body")
            check("135790" in connect_text and "192.168.50.10" in connect_text,
                  "「手机连接」弹窗展示 PIN 与局域网直连地址")
            check("纯搭桥配对状态" in connect_text, "「手机连接」弹窗展示桥接配对状态")
            mpage.click("#mobile-connect-close")
            mpage.wait_for_function(
                "document.getElementById('mobile-connect-modal').classList.contains('hidden')",
                timeout=5000)

            # 进入未分类网格：保留 全部/仅图片/仅视频 切换，2~3 列
            mpage.click('#card-grid .cat-card[data-kind="unclassified"]')
            mpage.wait_for_selector("#view-unclassified:not(.hidden)", timeout=8000)
            mpage.wait_for_function(
                "() => window.photoSorter.unclassified && "
                "window.photoSorter.unclassified.items.length === 3", timeout=10000)
            check(mpage.locator("#view-unclassified .media-filter-btn").count() == 3,
                  "手机网格保留 全部/仅图片/仅视频 切换")
            check(mpage.locator("#view-unclassified .media-filter-btn").first.is_visible(),
                  "手机端媒体筛选按钮可见")
            photo_cols = mpage.evaluate(
                "getComputedStyle(document.getElementById('unclassified-grid'))"
                ".gridTemplateColumns.split(' ').filter(Boolean).length")
            check(2 <= photo_cols <= 3,
                  "手机端照片网格 2~3 列自适应（实际 %d 列）" % photo_cols)
            mpage.click('#view-unclassified .media-filter-btn[data-media="image"]')
            mpage.wait_for_function("() => window.photoSorter.mediaFilter === 'image'",
                                    timeout=5000)
            check(mpage.locator("#unclassified-grid .photo-card").count() == 3,
                  "手机端 仅图片 筛选生效")
            mpage.click('#view-unclassified .media-filter-btn[data-media="all"]')
            mpage.wait_for_function("() => window.photoSorter.mediaFilter === 'all'",
                                    timeout=5000)

            # 打开预览：底部固定 6 键拇指栏
            mpage.locator("#unclassified-grid .photo-card").first.click()
            mpage.wait_for_selector("#preview-modal:not(.hidden)", timeout=8000)
            mpage.wait_for_selector("#mobile-action-bar:not(.hidden)", timeout=5000)
            bar_labels = mpage.locator("#mobile-action-bar button .mab-label").all_inner_texts()
            check(bar_labels == ["上一张", "下一张", "分类", "收藏", "删除", "撤回"],
                  "预览页底部固定 6 键拇指栏（上一张/下一张/分类/收藏/删除/撤回）")
            check(mpage.evaluate(
                "getComputedStyle(document.getElementById('mobile-action-bar')).position")
                == "fixed", "底部操作栏固定定位")
            box = mpage.locator('#mobile-action-bar button[data-action="classify"]').bounding_box()
            check(bool(box) and box["height"] >= 48, "底部按钮拇指大尺寸（高度 >= 48px）")

            # 左右滑动手势切图（CDP 真触摸事件）
            try:
                cdp = mpage.context.new_cdp_session(mpage)
            except Exception:
                cdp = None
            if cdp is not None:
                def swipe(x1, x2, y=420):
                    cdp.send("Input.dispatchTouchEvent", {
                        "type": "touchStart", "touchPoints": [{"x": x1, "y": y}]})
                    cdp.send("Input.dispatchTouchEvent", {
                        "type": "touchMove", "touchPoints": [{"x": (x1 + x2) // 2, "y": y}]})
                    cdp.send("Input.dispatchTouchEvent", {
                        "type": "touchMove", "touchPoints": [{"x": x2, "y": y}]})
                    cdp.send("Input.dispatchTouchEvent", {
                        "type": "touchEnd", "touchPoints": []})
                cursor0 = mpage.evaluate("window.photoSorter.preview.cursor")
                swipe(340, 50)
                wait_mobile("window.photoSorter.preview && window.photoSorter.preview.cursor === %d"
                            % (cursor0 + 1), 5000)
                check(True, "预览页左滑切到下一张")
                swipe(50, 340)
                wait_mobile("window.photoSorter.preview && window.photoSorter.preview.cursor === %d"
                            % cursor0, 5000)
                check(True, "预览页右滑切回上一张")

            # 分类（打开现有分类选择弹窗）
            mpage.click('#mobile-action-bar button[data-action="classify"]')
            mpage.wait_for_selector("#classify-modal:not(.hidden)", timeout=8000)
            check(mpage.locator("#classify-grid .classify-choice").count() >= 2,
                  "手机底栏「分类」复用分类目标弹窗")
            mpage.locator("#classify-grid .classify-choice").first.click()
            wait_mobile("window.photoSorter.state.counts.unclassified === 2", 10000)
            check(mpage.locator("#preview-modal:not(.hidden)").count() == 1,
                  "手机预览分类后自动切到下一张")

            # 收藏（复制）
            fav_before = mpage.evaluate("window.photoSorter.state.counts.favorites")
            mpage.click('#mobile-action-bar button[data-action="favorite"]')
            wait_mobile("window.photoSorter.state.counts.favorites === %d" % (fav_before + 1),
                        10000)
            check(True, "手机底栏「收藏」复制到收藏夹")

            # 删除（确认框 → 回收站）
            mpage.click('#mobile-action-bar button[data-action="delete"]')
            mpage.wait_for_selector("#modal:not(.hidden)", timeout=8000)
            mpage.click("#modal-ok")
            wait_mobile("window.photoSorter.state.counts.trash === 1", 10000)
            check(mpage.evaluate("window.photoSorter.state.counts.unclassified") == 1,
                  "手机底栏「删除」移入回收站并自动切下一张")

            # 撤回（恢复删除）
            mpage.click('#mobile-action-bar button[data-action="undo"]')
            wait_mobile("window.photoSorter.state.counts.trash === 0 && "
                        "window.photoSorter.state.counts.unclassified === 2", 10000)
            check(True, "手机底栏「撤回」恢复上一步删除")

            mpage.click("#preview-close")
            mpage.wait_for_function(
                "document.getElementById('preview-modal').classList.contains('hidden')",
                timeout=5000)

            # 分拣页：底部栏 + 滑动手势 + 选择分类目标 + 撤回
            mpage.click("#btn-unclassified-sort")
            mpage.wait_for_selector("#view-sort:not(.hidden)", timeout=8000)
            wait_mobile("window.photoSorter.view === 'sort' && window.photoSorter.sort "
                        "&& window.photoSorter.sort.items.length === 2", 10000)
            mpage.wait_for_function(
                "() => { const b = document.getElementById('mobile-action-bar'); "
                "return b && !b.classList.contains('hidden') && b.dataset.context === 'sort'; }",
                timeout=5000)
            check(mpage.get_attribute("#mobile-action-bar", "data-context") == "sort",
                  "分拣页显示底部固定 6 键栏")
            counter_before = mpage.inner_text("#sort-counter")
            mpage.click('#mobile-action-bar button[data-action="next"]')
            wait_mobile("window.photoSorter.sort.cursor === 1", 5000)
            check(mpage.inner_text("#sort-counter") != counter_before,
                  "手机分拣页「下一张」切图（%s → %s）"
                  % (counter_before, mpage.inner_text("#sort-counter")))
            mpage.click('#mobile-action-bar button[data-action="classify"]')
            mpage.wait_for_selector("#mobile-classify-sheet .ms-target", timeout=8000)
            check(mpage.locator("#mobile-classify-sheet .ms-target").count() >= 2,
                  "手机分拣页「分类」弹出目标图库底部面板")
            mpage.locator("#mobile-classify-sheet .ms-target").first.click()
            wait_mobile("window.photoSorter.state.counts.unclassified === 1", 10000)
            check(True, "手机分拣页选择目标后归类成功")
            mpage.click('#mobile-action-bar button[data-action="undo"]')
            wait_mobile("window.photoSorter.state.counts.unclassified === 2", 10000)
            check(True, "手机分拣页「撤回」恢复归类")
            mpage.click("#sort-back")
            mpage.wait_for_selector("#view-unclassified:not(.hidden)", timeout=8000)
            mpage.wait_for_function(
                "document.getElementById('mobile-action-bar').classList.contains('hidden')",
                timeout=5000)
            check(mpage.locator("#mobile-action-bar").is_hidden(),
                  "离开预览/分拣页后底部操作栏隐藏")

            # /connect 配对引导页：选路优先级 + 通过桥接换地址并跳转直连
            bstore = bridge_server.BridgeStore(ttl=900)
            bridge_httpd = bridge_server.make_bridge_server("127.0.0.1", 0, store=bstore)
            bridge_port = int(bridge_httpd.server_address[1])
            bridge_url = "http://127.0.0.1:%d" % bridge_port
            threading.Thread(target=bridge_httpd.serve_forever,
                             kwargs={"poll_interval": 0.05}, daemon=True).start()
            bstore.register("MOB123", [mobile_url], "smoke-secret")
            dead_port = None
            try:
                s = __import__("socket").socket()
                s.bind(("127.0.0.1", 0))
                dead_port = s.getsockname()[1]
                s.close()
            except OSError:
                dead_port = 9
            bstore.register("DEAD01", ["http://127.0.0.1:%d/" % dead_port], "smoke-secret")

            cpage = browser.new_page(viewport={"width": 390, "height": 844}, has_touch=True)
            cpage.on("console", on_mobile_console)
            cpage.on("pageerror", lambda e: mobile_errors.append("pageerror(connect): %s" % e))
            cpage.goto(bridge_url + "/connect", wait_until="load")
            ranked = cpage.evaluate(
                "() => window.PSConnect.rankCandidates(["
                "'http://[2408:8207::9]:8795/', 'http://example.com:8795/', "
                "'http://192.168.1.8:8795/', 'http://10.0.0.3:8795/']).map("
                "x => String(x))")
            check(ranked[:2] == ["http://192.168.1.8:8795/", "http://10.0.0.3:8795/"]
                  and ranked[2] == "http://[2408:8207::9]:8795/",
                  "配对页选路优先级：局域网 IPv4 优先 → 全局 IPv6")
            # 配对码从桥接换到候选地址 → 探测可达 → 自动跳转直连 ?mobile=1
            cpage.goto(bridge_url + "/connect?code=MOB123", wait_until="load")
            deadline = time.time() + 15
            while time.time() < deadline and "mobile=1" not in cpage.url:
                cpage.wait_for_timeout(150)
            check("mobile=1" in cpage.url and str(mobile_port) in cpage.url,
                  "/connect 通过桥接配对码解析候选地址并跳转直连（%s）" % cpage.url)
            cpage.wait_for_selector("#mobile-pin-overlay:not(.hidden)", timeout=15000)
            check(cpage.locator("#mobile-pin-overlay:not(.hidden)").count() == 1,
                  "跳转直连后同样进入 PIN 解锁流程")
            # 全部候选不可达时给出明确引导文案
            cpage.goto(bridge_url + "/connect", wait_until="load")
            cpage.fill("#connect-code", "DEAD01")
            cpage.click("#connect-submit")
            cpage.wait_for_function(
                "() => (document.getElementById('connect-status').textContent || '')"
                ".includes('对称 NAT')", timeout=15000)
            fail_text = cpage.inner_text("#connect-status")
            check("当前网络可能无公网 IPv6 或处于对称 NAT，待后续 WebRTC P2P 阶段支持，"
                  "或请切回同一局域网 Wi-Fi" in fail_text,
                  "候选地址全不通时给出对称 NAT / 切回局域网提示")

            real_mobile_errors = [e for e in mobile_errors if "favicon" not in e.lower()]
            check(not real_mobile_errors,
                  "手机端全流程无 JS 报错" +
                  ("：%s" % real_mobile_errors[:4] if real_mobile_errors else ""))
        finally:
            for p in (mpage, cpage):
                try:
                    if p is not None:
                        p.close()
                except Exception:                                # noqa: BLE001
                    pass
            if bridge_httpd is not None:
                try:
                    bridge_httpd.shutdown()
                    bridge_httpd.server_close()
                except Exception:                                # noqa: BLE001
                    pass
            try:
                mobile_httpd.shutdown()
                mobile_httpd.server_close()
            except Exception:                                    # noqa: BLE001
                pass

        browser.close()
    except Exception:                                        # noqa: BLE001
        failures.append("异常中断")
        import traceback
        traceback.print_exc()
        print("控制台/页面错误（%d）：%s" % (len(errors), errors[:8]))
    finally:
        try:
            browser.close()
        except Exception:                                    # noqa: BLE001
            pass
        try:
            pw.stop()
        except Exception:                                    # noqa: BLE001
            pass
        httpd.shutdown()
        httpd.server_close()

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
    raise SystemExit(main())
