# -*- coding: utf-8 -*-
"""照片筛选器 · 桌面入口（单实例 → 起服务 → 开无地址栏窗口 → 心跳看门 → 托盘后台保活/收摊）。


流程：
  1. 单实例：拿命名互斥体 Local\\PhotoSorter-Client-<app_home hash>；已有实例就
     通知它的托盘隐藏窗口重新打开主窗口（旧实例无托盘时把可见窗口顶到前台），
     自己不重复起服务。
  2. 起 server.py（127.0.0.1，默认 8795，被占换随机端口；绑定失败自动换端口重试）。
  3. 真健康检查 /api/health 通过才算起来。
  4. 开窗：托盘模式统一用 Edge `--app` 独立窗口（专用 profile，带三个「后台不节流」开关）；
     `--no-tray` 且本机装了 pywebview 时仍优先原生窗口。
  5. 页面每 5 秒心跳；Edge 进程退出且无可见窗口、心跳断超过 8 秒判定窗口已关闭：
     默认（托盘模式）不退出，日志「主窗口已关闭，转入托盘后台保活」，server.py /
     P2PHost / 原生 UDP 隧道继续后台运行；左键托盘图标、右键「打开照片筛选器」或
     再次运行 launch.vbs 会重新拉起 Edge 主窗口（并重置窗口心跳计时）；右键
     「退出程序（停止后台服务）」才真正收摊。传 `--no-tray` 时恢复旧行为：窗口关闭即收摊。
     所有子进程在 KILL_ON_JOB_CLOSE 的作业对象里，强杀主干也不留孤儿。

命令行：
    python client_app.py                   正常启动（关闭窗口后隐藏到系统托盘后台保活）
    python client_app.py --no-tray         关闭窗口直接收摊（不启用托盘；自动化/无头脚本用）
    python client_app.py --no-window       只起服务（自测/服务模式）
    python client_app.py --seconds 40      配合 --no-window 跑 N 秒自动干净退出
    python client_app.py --force-edge      有 pywebview 也走 Edge
    python client_app.py --port 8795       指定首选端口
    python client_app.py --library D:\\照片  指定图库（也可启动后界面选）

环境变量：
    PHOTO_SORTER_PAGE_IDLE_SEC   页面心跳超时（默认 90）
    PHOTO_SORTER_APP_HOME        运行期目录（默认 %LOCALAPPDATA%\\PhotoSorter）

退出码：0 正常；2 已有实例；3 服务起不来；4 窗口启动失败。
"""
from __future__ import annotations

import argparse
import atexit
import ctypes
import ctypes.wintypes as wt
import importlib.util
import os
import signal
import subprocess
import sys
import time
import traceback
from pathlib import Path

HERE = Path(__file__).resolve().parent
if str(HERE) not in sys.path:
    sys.path.insert(0, str(HERE))

import lan_access     # noqa: E402
import paths          # noqa: E402
import public_beacon  # noqa: E402
import runtime as rt  # noqa: E402
import tray as tray_mod  # noqa: E402

APP_TITLE = paths.APP_TITLE

# 页面正常 5 秒一跳；断这么久 = 窗口没了。
# 90 秒而不是 26 秒：Edge 最小化时后台定时器会被节流到 60 秒一次（同类项目 实测），
# 再叠加 Edge 三个 disable-*-throttling 开关与页面 visibilitychange 补跳，三保险。
PAGE_IDLE_EXIT_SEC = int(os.environ.get("PHOTO_SORTER_PAGE_IDLE_SEC") or 90)
WINDOW_NEVER_CONNECTED_SEC = 75
# Edge 启动进程已不在（window_alive=False）且没有可见应用窗口时，心跳停超过这么久就
# 立刻收摊释放互斥锁，不再死等 90s：正常开窗每 5 秒 ping 一次，进程交接期 idle ≤ 6s。
WINDOW_GONE_IDLE_SEC = 8

LOG_FILE = None
LOG_PATH = None


def log(msg):
    line = "[%s] %s" % (time.strftime("%H:%M:%S"), msg)
    try:
        print(line, flush=True)
    except Exception:                                           # noqa: BLE001
        pass
    global LOG_FILE
    try:
        if LOG_FILE is None:
            LOG_PATH.parent.mkdir(parents=True, exist_ok=True)
            LOG_FILE = open(LOG_PATH, "a", encoding="utf-8")
        LOG_FILE.write("[%s] %s\n" % (time.strftime("%Y-%m-%d %H:%M:%S"), msg))
        LOG_FILE.flush()
    except Exception:                                           # noqa: BLE001
        pass


# ---------------------------------------------------------------- 顶已有窗口
_SW_RESTORE = 9


def _find_existing_window_handles(substr=APP_TITLE) -> list[int]:
    """只读枚举当前可见、标题包含 substr 的顶层窗口句柄；不激活窗口。"""
    found: list[int] = []
    try:
        user32 = ctypes.WinDLL("user32", use_last_error=True)

        @ctypes.WINFUNCTYPE(wt.BOOL, wt.HWND, wt.LPARAM)
        def _cb(hwnd, _lparam):
            if not user32.IsWindowVisible(hwnd):
                return True
            n = user32.GetWindowTextLengthW(hwnd)
            if n <= 0:
                return True
            buf = ctypes.create_unicode_buffer(n + 1)
            user32.GetWindowTextW(hwnd, buf, n + 1)
            if substr in buf.value:
                found.append(hwnd)
                return False
            return True

        user32.EnumWindows(_cb, 0)
    except Exception as e:                                      # noqa: BLE001
        log("找已有窗口失败（不影响主流程）：%s: %s" % (type(e).__name__, e))
    return found


def has_existing_window(substr=APP_TITLE) -> bool:
    """当前是否有可见的应用窗口（只读查找，不激活窗口）。"""
    return bool(_find_existing_window_handles(substr))


def focus_existing_window(substr=APP_TITLE) -> bool:
    found = _find_existing_window_handles(substr)
    if not found:
        return False
    try:
        user32 = ctypes.WinDLL("user32", use_last_error=True)
        user32.ShowWindow.argtypes = [wt.HWND, ctypes.c_int]
        user32.ShowWindow.restype = wt.BOOL
        user32.SetForegroundWindow.argtypes = [wt.HWND]
        user32.SetForegroundWindow.restype = wt.BOOL
        hwnd = found[0]
        user32.ShowWindow(hwnd, _SW_RESTORE)
        user32.SetForegroundWindow(hwnd)
        return True
    except Exception as e:                                      # noqa: BLE001
        log("顶已有窗口失败（不影响主流程）：%s: %s" % (type(e).__name__, e))
        return False


def close_existing_windows(substr=APP_TITLE):
    """给可见的应用窗口发 WM_CLOSE（仅托盘菜单选择退出时用于干净关闭 Edge 壳）。"""
    handles = _find_existing_window_handles(substr)
    if not handles:
        return
    try:
        user32 = ctypes.WinDLL("user32", use_last_error=True)
        user32.PostMessageW.argtypes = [wt.HWND, wt.UINT, wt.WPARAM, wt.LPARAM]
        user32.PostMessageW.restype = wt.BOOL
        for hwnd in handles:
            user32.PostMessageW(hwnd, 0x0010, 0, 0)          # WM_CLOSE
    except Exception as e:                                      # noqa: BLE001
        log("关闭已有窗口失败（不影响收摊）：%s: %s" % (type(e).__name__, e))


def activate_existing_instance(app_home, notify_fn=None, focus_fn=None) -> str:
    """单实例第二次启动：通知已在运行的实例打开/顶起主窗口。

    返回 "notified_tray"（托盘后台实例收到 WM_TRAY_ACTIVATE 后重开主窗口）/
    "focused"（旧实例无托盘窗口，直接顶已有可见窗口）/ "none"。
    """
    notify = notify_fn or tray_mod.notify_tray_activate
    focus = focus_fn or focus_existing_window
    try:
        if notify(app_home):
            return "notified_tray"
    except Exception as e:                                      # noqa: BLE001
        log("通知托盘实例失败（回退找已有窗口）：%s: %s" % (type(e).__name__, e))
    try:
        if focus():
            return "focused"
    except Exception:                                           # noqa: BLE001
        pass
    return "none"


# ---------------------------------------------------------------- Edge 窗口
EDGE_CANDIDATES = [
    Path(os.environ.get("PROGRAMFILES(X86)", r"C:\Program Files (x86)"))
    / "Microsoft" / "Edge" / "Application" / "msedge.exe",
    Path(os.environ.get("PROGRAMFILES", r"C:\Program Files"))
    / "Microsoft" / "Edge" / "Application" / "msedge.exe",
    Path(os.environ.get("LOCALAPPDATA", "")) / "Microsoft" / "Edge" / "Application" / "msedge.exe",
]


def find_edge():
    for p in EDGE_CANDIDATES:
        try:
            if p and p.exists():
                return p
        except Exception:                                       # noqa: BLE001
            continue
    return None


class EdgeWindow:
    """用 Edge 的 --app 模式当原生窗口壳（没有地址栏/标签页/书签栏）。"""

    def __init__(self, url, edge=None, profile_dir=None, job=None):
        self.url = url
        self.edge = Path(edge) if edge else find_edge()
        self.profile_dir = Path(profile_dir or paths.edge_profile_dir())
        self.job = job
        self.proc = None

    def build_args(self):
        return [
            str(self.edge),
            "--app=" + self.url,
            "--user-data-dir=" + str(self.profile_dir),
            "--profile-directory=Default",
            "--no-first-run",
            "--no-default-browser-check",
            "--disable-sync",
            "--disable-extensions",
            "--disable-default-apps",
            "--disable-features=msEdgeSplitTabMode,msEdgeSidebarV2",
            # 最小化/放后台时别节流定时器，否则页面心跳变慢会被误判成「窗口已关」
            "--disable-background-timer-throttling",
            "--disable-renderer-backgrounding",
            "--disable-backgrounding-occluded-windows",
            "--window-size=1480,920",
            "--window-position=120,60",
        ]

    def launch(self):
        if not self.edge or not Path(self.edge).exists():
            raise FileNotFoundError("找不到 Microsoft Edge（msedge.exe），无法开应用窗口")
        self.profile_dir.mkdir(parents=True, exist_ok=True)
        args = self.build_args()
        log("打开应用窗口：%s" % " ".join(args))
        self.proc = subprocess.Popen(args, close_fds=True)
        if self.job is not None and not self.job.assign(self.proc):
            log("警告：Edge 进程没能收进作业对象（%s），退出时改用显式结束进程"
                % getattr(self.job, "error", ""))
        return self.proc

    def alive(self) -> bool:
        return bool(self.proc and self.proc.poll() is None)

    def stop(self, timeout=5.0):
        if not self.proc:
            return
        if self.proc.poll() is None:
            try:
                self.proc.terminate()
            except Exception:                                   # noqa: BLE001
                pass
        try:
            self.proc.wait(timeout=timeout)
        except Exception:                                       # noqa: BLE001
            try:
                self.proc.kill()
            except Exception:                                   # noqa: BLE001
                pass

    def wait(self, timeout=5.0):
        if not self.proc:
            return
        try:
            self.proc.wait(timeout=timeout)
        except subprocess.TimeoutExpired:
            pass


class PywebviewWindow:
    """本机装了 pywebview 时优先用它：真原生窗口，不依赖 Edge。"""

    def __init__(self, url):
        self.url = url

    @staticmethod
    def available() -> bool:
        return importlib.util.find_spec("webview") is not None

    def run_blocking(self):
        import webview                                       # noqa: PLC0415
        window = webview.create_window(APP_TITLE, self.url, width=1480, height=920,
                                       min_size=(1080, 680))
        webview.start()
        return window


# ---------------------------------------------------------------- 心跳
def page_last_ping(url, timeout=2.0):
    try:
        st = rt.http_json(url.rstrip("/") + "/api/health", timeout=timeout)
        return float(st.get("page_last_ping") or 0.0)
    except Exception:                                           # noqa: BLE001
        return None


# ---------------------------------------------------------------- 退出判定（纯函数）
def window_closed_reason(now, launch_at, page_last_ping, ever_pinged, window_alive,
                         idle_limit=None, never_connected_limit=None, window_visible=None):
    """纯函数：判断主窗口是否已关闭/失联；返回原因字符串，None = 窗口仍正常。

    窗口已结束保护：page_last_ping 已有值且 Edge 启动进程已不在（window_alive=False）、
    没有可见应用窗口（window_visible is not True），心跳又停了超过 WINDOW_GONE_IDLE_SEC
    秒时立刻判定关闭；进程交接期（idle ≤ 8s）或 window_alive=True 时仍走 90s 兜底。
    """
    idle_limit = PAGE_IDLE_EXIT_SEC if idle_limit is None else idle_limit
    never_connected_limit = (WINDOW_NEVER_CONNECTED_SEC if never_connected_limit is None
                             else never_connected_limit)

    if window_alive is None:
        return None                                   # --no-window：不看心跳
    if page_last_ping:
        idle = now - float(page_last_ping)
        if (window_alive is False and window_visible is not True
                and idle > WINDOW_GONE_IDLE_SEC):
            return "窗口进程已退出且页面心跳断了 %.0fs（窗口已关闭）" % idle
        if idle > idle_limit:
            return "页面心跳断了 %.0fs（窗口已关闭）" % idle
        return None
    if window_alive is False and not ever_pinged and (now - launch_at) > 20:
        return "窗口进程已退出且页面从未连上"
    if not ever_pinged and (now - launch_at) > never_connected_limit:
        return "开了窗口但 %.0fs 内没收到页面心跳" % never_connected_limit
    return None


def decide_exit(now, launch_at, page_last_ping, ever_pinged, window_alive,
                idle_limit=None, never_connected_limit=None,
                service_alive=True, service_exit=None, window_visible=None,
                tray_mode=False):
    """返回退出原因；None = 继续跑。

    抽成纯函数是为了能直接喂「心跳 60 秒前打过」「服务已退出」这种状态，
    不用真的等一分钟或真去弄死服务。服务退了必须立刻收摊，否则客户端会
    死占着单实例互斥体，用户双击也打不开（僵尸进程）。

    tray_mode=True（默认托盘保活模式）时窗口关闭/失联不再导致退出，由主循环
    调用 window_closed_reason 转入托盘后台保活；但本地服务退出仍立刻收摊。
    默认 tray_mode=False 保持旧行为（窗口关闭即退出），旧测试向后兼容。
    """
    if not service_alive:
        return "本地服务已退出（exit=%s），客户端收摊" % service_exit
    why = window_closed_reason(now, launch_at, page_last_ping, ever_pinged, window_alive,
                               idle_limit=idle_limit,
                               never_connected_limit=never_connected_limit,
                               window_visible=window_visible)
    if why and not tray_mode:
        return why
    return None


def exit_code_for(reason, ever_pinged, window):
    """把退出原因翻译成 README/.bat 里的退出码。

    0 正常 · 3 服务退出/起不来 · 4 窗口从未连上（窗口进程早退或心跳超时）。
    `--seconds` 自动退出、用户关窗都不是 4。
    """
    if not reason:
        return 0
    if reason.startswith("本地服务已退出"):
        return 3
    if window is not None and not ever_pinged and ("窗口" in reason or "心跳" in reason):
        return 4
    return 0


def tray_exit_reason(action):
    """托盘动作里只有 "exit" 触发整程序退出；返回退出原因或空串。"""
    if action == "exit":
        return "托盘菜单：退出程序（停止后台服务）"
    return ""


def _as_int(value):
    try:
        return int(value or 0)
    except (TypeError, ValueError):
        return 0


def format_pairing_info(status):
    """把 /api/p2p/status 载荷整理成可复制给手机端的配对信息文本。"""
    if not isinstance(status, dict):
        return ""
    code = str(status.get("code_display") or status.get("code") or "").strip() or "-"
    pin = str(status.get("pin") or "").strip() or "-"
    enabled = bool(status.get("enabled"))
    registered = bool(status.get("registered"))
    if registered:
        state = "已连上搭桥服务"
    elif enabled:
        state = "已启用，暂未连上搭桥服务"
    else:
        state = "未启用"
    lines = [
        "照片筛选器 · 手机配对信息",
        "配对码：%s" % code,
        "密码(PIN)：%s" % pin,
        "连接状态：%s" % state,
        "桥接地址：%s" % (str(status.get("bridge_url") or "").strip() or "-"),
        "手机会话：%d（已认证 %d）" % (_as_int(status.get("sessions")),
                                    _as_int(status.get("authed_sessions"))),
    ]
    udp = status.get("udp_tunnel") or {}
    if udp.get("enabled"):
        lines.append("UDP 隧道端口：%s" % (udp.get("port") or "-"))
    return "\n".join(lines)


# ---------------------------------------------------------------- 主流程
def run(args) -> int:
    global LOG_PATH
    home = Path(args.app_home).expanduser().resolve() if args.app_home else paths.app_home()
    paths.ensure_app_dirs(home)
    LOG_PATH = paths.log_dir(home) / "client.log"

    lock = rt.InstanceLock(app_home=home)
    if not args.no_single_instance and not lock.acquire():
        log("照片筛选器已经在运行（单实例互斥体被占用），本实例直接退出")
        how = activate_existing_instance(home)
        if how == "notified_tray":
            log("已通知托盘后台实例重新打开主窗口")
        elif how == "focused":
            log("已把已有窗口顶到前台")
        else:
            print("照片筛选器已经在运行。若看不到窗口，请单击系统托盘图标打开，"
                  "或右键托盘图标选择「退出程序（停止后台服务）」后重试。")
        return 2

    # 默认开启手机连接（--lan + 公共免费信标，密码鉴权，零配置可用）。
    # 不想开手机连接可设环境变量 PHOTO_SORTER_DISABLE_MOBILE=1（回到仅 127.0.0.1）。
    lan_enabled = bool(getattr(args, "lan", False) or lan_access.env_lan_enabled()
                       or not str(os.environ.get("PHOTO_SORTER_DISABLE_MOBILE") or "").strip())
    sup = rt.Supervisor(script=HERE / "server.py", cwd=HERE,
                        log_dir=paths.log_dir(home), app_home=home,
                        port=args.port or 0, foreground=args.foreground,
                        library=args.library, lan=lan_enabled,
                        bridge_url=getattr(args, "bridge_url", ""))
    stopping = {"flag": False}

    def on_signal(signum, _frame):
        log("收到信号 %s，准备退出" % signum)
        stopping["flag"] = True

    for sig in (signal.SIGINT, signal.SIGTERM):
        try:
            signal.signal(sig, on_signal)
        except Exception:                                       # noqa: BLE001
            pass

    def cleanup():
        try:
            sup.stop()
        except Exception:                                       # noqa: BLE001
            pass

    atexit.register(cleanup)

    try:
        log("启动本地服务（home=%s）…" % home)
        svc = sup.start()
        st = sup.state()
        log("服务就绪：127.0.0.1:%s（pid=%s，作业对象=%s）"
            % (svc.port, st.get("pid"), "已收编" if st.get("job_assigned") else "未收编"))
        if not sup.job.usable:
            log("警告：作业对象不可用（%s），孤儿防护降级为显式结束子进程" % sup.job.error)
    except Exception as e:                                      # noqa: BLE001
        log("服务没起来：%s" % e)
        traceback.print_exc()
        cleanup()
        return 3

    url = sup.url()
    log("服务地址：%s" % url)

    tray_mode = (not getattr(args, "no_tray", False)) and (not args.no_window)
    profile_dir = args.profile_dir or paths.edge_profile_dir(home)
    window = None
    no_open = bool(getattr(args, "no_open", False)) and tray_mode
    if args.no_window:
        log("--no-window：只跑服务，不开窗")
    elif no_open:
        log("--no-open：后台静默启动，仅托盘驻留不弹主窗口（点击托盘图标可重新打开）")
    elif PywebviewWindow.available() and not args.force_edge and not tray_mode:
        log("检测到 pywebview，使用原生窗口")
        try:
            PywebviewWindow(url).run_blocking()
            log("原生窗口已关闭，开始收摊")
            cleanup()
            return 0
        except Exception as e:                                  # noqa: BLE001
            log("pywebview 起不来（%s: %s），回退到 Edge 应用窗口" % (type(e).__name__, e))
            window = EdgeWindow(url, args.edge, profile_dir, job=sup.job)
            try:
                window.launch()
            except Exception as e2:                             # noqa: BLE001
                log("窗口启动失败：%s" % e2)
                cleanup()
                return 4
    else:
        if PywebviewWindow.available() and not args.force_edge and tray_mode:
            log("托盘模式统一使用 Edge 应用窗口（关闭后可从托盘重新打开）")
        log("使用 Edge 应用窗口（隐藏地址栏/标签页）")
        window = EdgeWindow(url, args.edge, profile_dir, job=sup.job)
        try:
            window.launch()
        except Exception as e:                                  # noqa: BLE001
            log("窗口启动失败：%s" % e)
            cleanup()
            return 4

    tray = None
    if tray_mode:
        try:
            tray = tray_mod.TrayIcon(home)
            if tray.start(timeout=5.0):
                log("托盘线程已就绪（左键打开主窗口，右键菜单可退出；%s）"
                    % ("图标已显示" if tray.icon_ok
                       else "图标未显示：%s" % (tray.error or "原因未知")))
            else:
                log("托盘启动失败（%s），已降级为关闭窗口即退出"
                    % (tray.error or "原因未知"))
                try:
                    tray.stop(timeout=1.0)
                except Exception:                               # noqa: BLE001
                    pass
                tray = None
                tray_mode = False
        except Exception as e:                                  # noqa: BLE001
            log("托盘初始化异常（%s: %s），已降级为关闭窗口即退出"
                % (type(e).__name__, e))
            tray = None
            tray_mode = False
    elif args.no_tray and not args.no_window:
        log("--no-tray：未启用托盘，关闭窗口后仍按旧逻辑退出")

    if no_open and tray_mode and tray is None and window is None:
        # 异常兜底：托盘没起来时不能把程序变成无窗口也无可操作入口，退回开主窗口
        log("后台静默启动兜底：托盘不可用，改为正常打开主窗口")
        window = EdgeWindow(url, args.edge, profile_dir, job=sup.job)
        try:
            window.launch()
        except Exception as e:                                  # noqa: BLE001
            log("窗口启动失败：%s" % e)
            cleanup()
            lock.release()
            return 4

    open_at = time.time()
    started_at = open_at
    launch_at = open_at
    ever_pinged = False
    last_ping = 0.0
    ping_floor = 0.0
    reason = ""
    exit_code = 0
    exit_via_tray = False

    def open_main_window():
        """左键托盘 / 单实例通知：已有可见窗口就顶到前台，否则重新拉起 Edge 主窗口。"""
        nonlocal window, launch_at, ever_pinged, last_ping, ping_floor
        if window is not None:
            if focus_existing_window() or window.alive():
                log("主窗口已在运行，已顶到前台")
                return
        if has_existing_window():
            focus_existing_window()
            window = EdgeWindow(url, args.edge, profile_dir, job=sup.job)
            now = time.time()
            cur = page_last_ping(url) or 0.0
            live_cur = bool(cur and (now - cur) <= PAGE_IDLE_EXIT_SEC)
            launch_at = now
            ever_pinged = live_cur
            last_ping = cur if live_cur else 0.0
            ping_floor = 0.0 if live_cur else (now - 0.5)
            log("已把已有主窗口顶到前台并重新接管心跳")
            return
        win = EdgeWindow(url, args.edge, profile_dir, job=sup.job)
        try:
            win.launch()
        except Exception as e:                                  # noqa: BLE001
            log("从托盘重新打开主窗口失败：%s" % e)
            return
        window = win
        now = time.time()
        launch_at = now
        ever_pinged = False
        last_ping = 0.0
        # 忽略旧窗口留在服务端的过期 page_last_ping，只认新窗口打开后的心跳
        ping_floor = now - 0.5
        log("已从托盘/单实例通知重新打开主窗口并重置心跳计时")

    def copy_pairing_info():
        try:
            status = rt.http_json(url.rstrip("/") + "/api/p2p/status", timeout=2.0)
        except Exception as e:                                  # noqa: BLE001
            log("读取手机连接状态失败：%s: %s" % (type(e).__name__, e))
            if tray is not None:
                try:
                    tray.notify_info("照片筛选器", "读取手机连接状态失败")
                except Exception:                               # noqa: BLE001
                    pass
            return
        text = format_pairing_info(status)
        if tray_mod.set_clipboard_text(text):
            log("已复制手机配对信息到剪贴板（配对码=%s）" % (status.get("code") or "-"))
            if tray is not None:
                try:
                    tray.notify_info(
                        "已复制手机配对信息",
                        "配对码 %s，密码(PIN) %s"
                        % (status.get("code") or "-", status.get("pin") or "-"))
                except Exception:                               # noqa: BLE001
                    pass
        else:
            log("复制手机配对信息失败：写入剪贴板失败")
            if tray is not None:
                try:
                    tray.notify_info("照片筛选器", "复制失败：系统剪贴板不可用")
                except Exception:                               # noqa: BLE001
                    pass

    last_check = 0.0
    try:
        while not stopping["flag"]:
            now = time.time()
            if tray is not None:
                for act in tray.drain_actions():
                    if act == "open":
                        open_main_window()
                    elif act == "copy":
                        copy_pairing_info()
                    else:
                        why_exit = tray_exit_reason(act)
                        if why_exit:
                            reason = why_exit
                            stopping["flag"] = True
                            exit_via_tray = True
                            log("收到托盘菜单退出指令，准备停止后台服务")
                            break
                if stopping["flag"]:
                    break
            if args.seconds and (now - started_at) > float(args.seconds):
                reason = "到达 --seconds 限定时间，自动退出"
                break
            if now - last_check < 2.0:
                time.sleep(0.2)
                continue
            last_check = now
            ping = page_last_ping(url) if window is not None else None
            if ping and ping >= ping_floor:
                # 只更新成功读到的心跳；单次健康探测失败/超时不能把已知心跳清成
                # None（那会让 90s/8s 空闲超时保护彻底失效）。ping_floor 过滤旧窗口
                # 留在服务端的过期 page_last_ping，避免重开窗口后立刻误判关闭。
                last_ping = ping
                ever_pinged = True
            svc_proc = svc.proc
            service_alive = bool(svc_proc and svc_proc.poll() is None)
            if tray_mode:
                why = decide_exit(now, launch_at, last_ping, ever_pinged, None,
                                  service_alive=service_alive,
                                  service_exit=(svc_proc.returncode if svc_proc else None),
                                  tray_mode=True)
                if why:
                    reason = why
                    exit_code = exit_code_for(reason, ever_pinged, window)
                    break
                if window is not None:
                    window_alive = window.alive()
                    window_visible = has_existing_window()
                    gone = window_closed_reason(now, launch_at, last_ping, ever_pinged,
                                                window_alive, window_visible=window_visible)
                    if gone:
                        log("主窗口已关闭，转入托盘后台保活")
                        log("窗口关闭判定：%s" % gone)
                        try:
                            window.stop(timeout=1.0)
                        except Exception:                       # noqa: BLE001
                            pass
                        window = None
                        ever_pinged = False
                        last_ping = 0.0
                        ping_floor = 0.0
                        launch_at = time.time()
                        if tray is not None:
                            try:
                                tray.notify_hidden()
                            except Exception:                   # noqa: BLE001
                                pass
            else:
                window_alive = window.alive() if window is not None else None
                window_visible = has_existing_window() if window is not None else None
                why = decide_exit(now, launch_at, last_ping, ever_pinged, window_alive,
                                  window_visible=window_visible,
                                  service_alive=service_alive,
                                  service_exit=(svc_proc.returncode if svc_proc else None))
                if why:
                    reason = why
                    exit_code = exit_code_for(reason, ever_pinged, window)
                    break
    except KeyboardInterrupt:
        reason = "Ctrl+C"
    finally:
        log("退出原因：%s" % (reason or "正常"))
        if tray is not None:
            try:
                tray.stop(timeout=3.0)
            except Exception:                                   # noqa: BLE001
                pass
            tray = None
        if exit_via_tray and has_existing_window():
            close_existing_windows()
            time.sleep(0.2)
        if window is not None:
            try:
                window.stop(timeout=3.0)
            except Exception:                                   # noqa: BLE001
                pass
        cleanup()
        lock.release()
    return exit_code


def split_serve_argv(argv) -> tuple[bool, list[str]]:
    """解析 `--serve` 子命令：返回 (是否服务模式, 透传给 server.main 的参数)。"""
    raw = [str(a) for a in argv]
    if "--serve" in raw:
        raw.remove("--serve")
        return True, raw
    return False, raw


def main(argv=None) -> int:
    raw = list(sys.argv[1:] if argv is None else argv)
    serve_mode, serve_args = split_serve_argv(raw)
    try:
        sys.stdout.reconfigure(encoding="utf-8", errors="replace")
    except Exception:                                           # noqa: BLE001
        pass
    if serve_mode:
        # 冻结包（PhotoSorter.exe --serve ...）与源码调试共用：直接跑本地 HTTP 服务。
        import server                                           # noqa: PLC0415
        return server.main(serve_args)

    ap = argparse.ArgumentParser(description="照片筛选器 · 桌面入口")
    ap.add_argument("--serve", action="store_true",
                    help="作为本地 HTTP 服务运行（直接调用 server.main，供冻结包自调用）")
    ap.add_argument("--no-window", action="store_true", help="只起服务，不开窗口")
    ap.add_argument("--no-open", action="store_true",
                    help="后台静默启动：仅托盘驻留不弹主窗口（开机自启/后台启动用）")
    ap.add_argument("--background", action="store_true",
                    help="兼容参数：等同 --no-open（冻结包开机自启用）")
    ap.add_argument("--no-tray", action="store_true",
                    help="不启用系统托盘：关闭窗口后直接退出（自动化测试/无头脚本用）")
    ap.add_argument("--seconds", type=float, default=0, help="N 秒后自动退出（自测用）")
    ap.add_argument("--foreground", action="store_true", help="子进程输出打到当前控制台")
    ap.add_argument("--force-edge", action="store_true", help="即使有 pywebview 也用 Edge")
    ap.add_argument("--no-single-instance", action="store_true", help="跳过单实例检查（测试用）")
    ap.add_argument("--port", type=int, default=0, help="服务端口（默认 8795，被占自动换）")
    ap.add_argument("--lan", action="store_true",
                    help="开启局域网访问（0.0.0.0/双栈 + 6 位 PIN 鉴权）；默认仍只监听 127.0.0.1")
    ap.add_argument("--bridge-url", default=public_beacon.DEFAULT_BEACON_URL,
                    help="桥接/信令服务器地址（默认内置免费公共信标 %s，零配置可用；"
                         "也可填自建地址 http://...）" % public_beacon.DEFAULT_BEACON_URL)
    ap.add_argument("--library", default="", help="图库路径（可选，也可界面里选）")
    ap.add_argument("--app-home", default="", help="运行期目录（默认 %%LOCALAPPDATA%%\\PhotoSorter）")
    ap.add_argument("--edge", default="", help="指定 msedge.exe 路径")
    ap.add_argument("--profile-dir", default="", help="指定 Edge 应用窗口 user-data-dir")
    args = ap.parse_args(raw)
    if getattr(args, "background", False):
        args.no_open = True
    return run(args)


if __name__ == "__main__":
    sys.exit(main())
