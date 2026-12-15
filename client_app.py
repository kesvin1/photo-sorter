# -*- coding: utf-8 -*-
"""照片筛选器 · 桌面入口（单实例 → 起服务 → 开无地址栏窗口 → 心跳看门 → 收摊）。

流程：
  1. 单实例：拿命名互斥体 Local\\PhotoSorter-Client-<app_home hash>；已有实例就
     把那个窗口顶到前台，自己不重复起服务。
  2. 起本地服务（127.0.0.1，默认 8795，被占换随机端口；绑定失败自动换端口重试）。
     源码运行拉起 server.py；PyInstaller 冻结包用 `--serve` 自调用同一可执行文件。
  3. 真健康检查 /api/health 通过才算起来。
  4. 开窗：装了 pywebview 用原生窗口；否则 Edge `--app` 独立窗口，
     专用 profile，带三个「后台不节流」开关。
  5. 页面每 5 秒心跳；断 90 秒判定窗口已关 → 收摊。所有子进程在
     KILL_ON_JOB_CLOSE 的作业对象里，强杀主干也不留孤儿。

命令行：
    python client_app.py                   正常启动
    python client_app.py --no-window       只起服务（自测/服务模式）
    python client_app.py --seconds 40      配合 --no-window 跑 N 秒自动干净退出
    python client_app.py --force-edge      有 pywebview 也走 Edge
    python client_app.py --port 8795       指定首选端口
    python client_app.py --library D:\\照片  指定图库（也可启动后界面选）
    client_app.py --serve --port 8795 ...  直接作为本地 HTTP 服务运行（内部/冻结包自调用）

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
import runtime as rt  # noqa: E402

APP_TITLE = paths.APP_TITLE

# 页面正常 5 秒一跳；断这么久 = 窗口没了。
# 90 秒而不是 26 秒：Edge 最小化时后台定时器会被节流到 60 秒一次（实测），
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
        hwnd = found[0]
        user32.ShowWindow(hwnd, _SW_RESTORE)
        user32.SetForegroundWindow(hwnd)
        return True
    except Exception as e:                                      # noqa: BLE001
        log("顶已有窗口失败（不影响主流程）：%s: %s" % (type(e).__name__, e))
        return False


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
def decide_exit(now, launch_at, page_last_ping, ever_pinged, window_alive,
                idle_limit=None, never_connected_limit=None,
                service_alive=True, service_exit=None, window_visible=None):
    """返回退出原因；None = 继续跑。

    抽成纯函数是为了能直接喂「心跳 60 秒前打过」「服务已退出」这种状态，
    不用真的等一分钟或真去弄死服务。服务退了必须立刻收摊，否则客户端会
    死占着单实例互斥体，用户双击也打不开（僵尸进程）。

    窗口已结束保护：page_last_ping 已有值且 Edge 启动进程已不在（window_alive=False）、
    没有可见应用窗口（window_visible is not True），心跳又停了超过 WINDOW_GONE_IDLE_SEC
    秒时立刻收摊；进程交接期（idle ≤ 8s）或 window_alive=True 时仍走原来的 90s 兜底。
    """
    idle_limit = PAGE_IDLE_EXIT_SEC if idle_limit is None else idle_limit
    never_connected_limit = (WINDOW_NEVER_CONNECTED_SEC if never_connected_limit is None
                             else never_connected_limit)

    if not service_alive:
        return "本地服务已退出（exit=%s），客户端收摊" % service_exit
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


# ---------------------------------------------------------------- 主流程
def run(args) -> int:
    global LOG_PATH
    home = Path(args.app_home).expanduser().resolve() if args.app_home else paths.app_home()
    paths.ensure_app_dirs(home)
    LOG_PATH = paths.log_dir(home) / "client.log"

    lock = rt.InstanceLock(app_home=home)
    if not args.no_single_instance and not lock.acquire():
        log("照片筛选器已经在运行（单实例互斥体被占用），本实例直接退出")
        if focus_existing_window():
            log("已把已有窗口顶到前台")
        else:
            print("照片筛选器已经在运行。若看不到窗口，请查任务栏，或先结束旧的 msedge/pythonw 进程。")
        return 2

    # 开源版默认开启手机连接（= --lan + 公共免费信令，端到端加密；零配置扫码/配对码即可用）。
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

    window = None
    if args.no_window:
        log("--no-window：只跑服务，不开窗")
    elif PywebviewWindow.available() and not args.force_edge:
        log("检测到 pywebview，使用原生窗口")
        try:
            PywebviewWindow(url).run_blocking()
            log("原生窗口已关闭，开始收摊")
            cleanup()
            return 0
        except Exception as e:                                  # noqa: BLE001
            log("pywebview 起不来（%s: %s），回退到 Edge 应用窗口" % (type(e).__name__, e))
            window = EdgeWindow(url, args.edge, args.profile_dir or paths.edge_profile_dir(home),
                                job=sup.job)
            try:
                window.launch()
            except Exception as e2:                             # noqa: BLE001
                log("窗口启动失败：%s" % e2)
                cleanup()
                return 4
    else:
        log("使用 Edge 应用窗口（隐藏地址栏/标签页）")
        window = EdgeWindow(url, args.edge, args.profile_dir or paths.edge_profile_dir(home),
                            job=sup.job)
        try:
            window.launch()
        except Exception as e:                                  # noqa: BLE001
            log("窗口启动失败：%s" % e)
            cleanup()
            return 4

    launch_at = time.time()
    ever_pinged = False
    last_ping = 0.0
    reason = ""
    exit_code = 0
    try:
        while not stopping["flag"]:
            time.sleep(2.0)
            now = time.time()
            if args.seconds and (now - launch_at) > float(args.seconds):
                reason = "到达 --seconds 限定时间，自动退出"
                break
            ping = page_last_ping(url) if window is not None else None
            if ping:
                # 只更新成功读到的心跳；单次健康探测失败/超时不能把已知心跳清成
                # None（那会让 90s/8s 空闲超时保护彻底失效）。
                last_ping = ping
                ever_pinged = True
            svc_proc = svc.proc
            service_alive = bool(svc_proc and svc_proc.poll() is None)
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
    ap.add_argument("--seconds", type=float, default=0, help="N 秒后自动退出（自测用）")
    ap.add_argument("--foreground", action="store_true", help="子进程输出打到当前控制台")
    ap.add_argument("--force-edge", action="store_true", help="即使有 pywebview 也用 Edge")
    ap.add_argument("--no-single-instance", action="store_true", help="跳过单实例检查（测试用）")
    ap.add_argument("--port", type=int, default=0, help="服务端口（默认 8795，被占自动换）")
    ap.add_argument("--lan", action="store_true",
                    help="开启手机访问（0.0.0.0/双栈 + 连接密码鉴权；开源版默认已开启，设 PHOTO_SORTER_DISABLE_MOBILE=1 可关闭）")
    ap.add_argument("--bridge-url", default="",
                    help="可选：改用自建信标服务器（bridge_server.py，如 http://your-server:8799）；默认用公共免费信令")
    ap.add_argument("--library", default="", help="图库路径（可选，也可界面里选）")
    ap.add_argument("--app-home", default="", help="运行期目录（默认 %%LOCALAPPDATA%%\\PhotoSorter）")
    ap.add_argument("--edge", default="", help="指定 msedge.exe 路径")
    ap.add_argument("--profile-dir", default="", help="指定 Edge 应用窗口 user-data-dir")
    args = ap.parse_args(raw)
    return run(args)


if __name__ == "__main__":
    sys.exit(main())
