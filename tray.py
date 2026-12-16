# -*- coding: utf-8 -*-
"""照片筛选器 · Windows 系统托盘（零第三方依赖，纯 ctypes + Win32 API）。


实现要点：
  - 隐藏顶层消息窗口（CreateWindowExW，类名按 app_home 稳定生成）：
    既接收 Shell_NotifyIconW 的鼠标/菜单回调，也让单实例的第二次启动能用
    FindWindowW + PostMessageW 通知后台托盘实例「重新打开主窗口」。
  - Shell_NotifyIconW 添加/更新/移除托盘图标；图标用系统默认应用图标，
    Tooltip = 「照片筛选器（后台运行中，点击打开）」。
  - 左键单击/双击 → 动作 "open"；右键菜单：
      打开照片筛选器
      复制手机配对信息
      退出程序（停止后台服务）
    分别投递动作 "open" / "copy" / "exit" 到线程安全队列，由 client_app 主循环执行。
  - 托盘线程只做消息泵和菜单，不做 HTTP/子进程操作；失败都如实记入 error/icon_ok，
    不假装成功。
"""
from __future__ import annotations

import ctypes
import ctypes.wintypes as wt
import queue
import threading
import time

import runtime as rt

TOOLTIP_TEXT = "照片筛选器（后台运行中，点击打开）"

# ---------------------------------------------------------------- 常量
WM_NULL = 0x0000
WM_CLOSE = 0x0010
WM_LBUTTONUP = 0x0202
WM_LBUTTONDBLCLK = 0x0203
WM_RBUTTONUP = 0x0205
WM_CONTEXTMENU = 0x007B
WM_APP = 0x8000
WM_TRAY_CALLBACK = WM_APP + 1
WM_TRAY_ACTIVATE = WM_APP + 2
WM_TRAY_QUIT = WM_APP + 3

NIM_ADD = 0x00000000
NIM_MODIFY = 0x00000001
NIM_DELETE = 0x00000002
NIF_MESSAGE = 0x00000001
NIF_ICON = 0x00000002
NIF_TIP = 0x00000004
NIF_INFO = 0x00000010
NIIF_INFO = 0x00000001

MF_STRING = 0x00000000
MF_SEPARATOR = 0x00000800
TPM_RIGHTBUTTON = 0x0002
TPM_RETURNCMD = 0x0100

IDM_OPEN = 1
IDM_COPY_PAIRING = 2
IDM_EXIT = 3

MENU_LABELS = {
    IDM_OPEN: "打开照片筛选器",
    IDM_COPY_PAIRING: "复制手机配对信息",
    IDM_EXIT: "退出程序（停止后台服务）",
}

LRESULT = ctypes.c_ssize_t
WNDPROC = ctypes.WINFUNCTYPE(LRESULT, wt.HWND, wt.UINT, wt.WPARAM, wt.LPARAM)


# ---------------------------------------------------------------- 结构体
class WNDCLASSEXW(ctypes.Structure):
    _fields_ = [
        ("cbSize", wt.UINT),
        ("style", wt.UINT),
        ("lpfnWndProc", WNDPROC),
        ("cbClsExtra", ctypes.c_int),
        ("cbWndExtra", ctypes.c_int),
        ("hInstance", wt.HINSTANCE),
        ("hIcon", wt.HANDLE),
        ("hCursor", wt.HANDLE),
        ("hbrBackground", wt.HANDLE),
        ("lpszMenuName", wt.LPCWSTR),
        ("lpszClassName", wt.LPCWSTR),
        ("hIconSm", wt.HANDLE),
    ]


class GUID(ctypes.Structure):
    _fields_ = [
        ("Data1", wt.DWORD),
        ("Data2", wt.WORD),
        ("Data3", wt.WORD),
        ("Data4", ctypes.c_ubyte * 8),
    ]


class NOTIFYICONDATAW(ctypes.Structure):
    _fields_ = [
        ("cbSize", wt.DWORD),
        ("hWnd", wt.HWND),
        ("uID", wt.UINT),
        ("uFlags", wt.UINT),
        ("uCallbackMessage", wt.UINT),
        ("hIcon", wt.HANDLE),
        ("szTip", wt.WCHAR * 128),
        ("dwState", wt.DWORD),
        ("dwStateMask", wt.DWORD),
        ("szInfo", wt.WCHAR * 256),
        ("uVersion", wt.UINT),
        ("szInfoTitle", wt.WCHAR * 64),
        ("dwInfoFlags", wt.DWORD),
        ("guidItem", GUID),
        ("hBalloonIcon", wt.HANDLE),
    ]


_u32 = None
_s32 = None
_k32 = None
_dll_lock = threading.Lock()


def _user32():
    global _u32
    if _u32 is None:
        with _dll_lock:
            if _u32 is None:
                u = ctypes.WinDLL("user32", use_last_error=True)
                u.RegisterClassExW.argtypes = [ctypes.POINTER(WNDCLASSEXW)]
                u.RegisterClassExW.restype = wt.ATOM
                u.UnregisterClassW.argtypes = [wt.LPCWSTR, wt.HINSTANCE]
                u.UnregisterClassW.restype = wt.BOOL
                u.CreateWindowExW.argtypes = [
                    wt.DWORD, wt.LPCWSTR, wt.LPCWSTR, wt.DWORD,
                    ctypes.c_int, ctypes.c_int, ctypes.c_int, ctypes.c_int,
                    wt.HWND, wt.HANDLE, wt.HINSTANCE, ctypes.c_void_p,
                ]
                u.CreateWindowExW.restype = wt.HWND
                u.DefWindowProcW.argtypes = [wt.HWND, wt.UINT, wt.WPARAM, wt.LPARAM]
                u.DefWindowProcW.restype = LRESULT
                u.GetMessageW.argtypes = [ctypes.POINTER(wt.MSG), wt.HWND, wt.UINT, wt.UINT]
                u.GetMessageW.restype = ctypes.c_int
                u.TranslateMessage.argtypes = [ctypes.POINTER(wt.MSG)]
                u.TranslateMessage.restype = wt.BOOL
                u.DispatchMessageW.argtypes = [ctypes.POINTER(wt.MSG)]
                u.DispatchMessageW.restype = LRESULT
                u.PostQuitMessage.argtypes = [ctypes.c_int]
                u.PostQuitMessage.restype = None
                u.DestroyWindow.argtypes = [wt.HWND]
                u.DestroyWindow.restype = wt.BOOL
                u.LoadIconW.argtypes = [wt.HINSTANCE, wt.HANDLE]
                u.LoadIconW.restype = wt.HANDLE
                u.FindWindowW.argtypes = [wt.LPCWSTR, wt.LPCWSTR]
                u.FindWindowW.restype = wt.HWND
                u.PostMessageW.argtypes = [wt.HWND, wt.UINT, wt.WPARAM, wt.LPARAM]
                u.PostMessageW.restype = wt.BOOL
                u.GetCursorPos.argtypes = [ctypes.POINTER(wt.POINT)]
                u.GetCursorPos.restype = wt.BOOL
                u.CreatePopupMenu.argtypes = []
                u.CreatePopupMenu.restype = wt.HANDLE
                u.AppendMenuW.argtypes = [wt.HANDLE, wt.UINT, ctypes.c_size_t, wt.LPCWSTR]
                u.AppendMenuW.restype = wt.BOOL
                u.TrackPopupMenu.argtypes = [
                    wt.HANDLE, wt.UINT, ctypes.c_int, ctypes.c_int, ctypes.c_int,
                    wt.HWND, ctypes.c_void_p,
                ]
                u.TrackPopupMenu.restype = wt.UINT
                u.DestroyMenu.argtypes = [wt.HANDLE]
                u.DestroyMenu.restype = wt.BOOL
                u.SetForegroundWindow.argtypes = [wt.HWND]
                u.SetForegroundWindow.restype = wt.BOOL
                u.OpenClipboard.argtypes = [wt.HWND]
                u.OpenClipboard.restype = wt.BOOL
                u.EmptyClipboard.argtypes = []
                u.EmptyClipboard.restype = wt.BOOL
                u.SetClipboardData.argtypes = [wt.UINT, wt.HANDLE]
                u.SetClipboardData.restype = wt.HANDLE
                u.CloseClipboard.argtypes = []
                u.CloseClipboard.restype = wt.BOOL
                _u32 = u
    return _u32


def _shell32():
    global _s32
    if _s32 is None:
        with _dll_lock:
            if _s32 is None:
                s = ctypes.WinDLL("shell32", use_last_error=True)
                s.Shell_NotifyIconW.argtypes = [wt.DWORD, ctypes.POINTER(NOTIFYICONDATAW)]
                s.Shell_NotifyIconW.restype = wt.BOOL
                _s32 = s
    return _s32


def _kernel32():
    global _k32
    if _k32 is None:
        with _dll_lock:
            if _k32 is None:
                k = ctypes.WinDLL("kernel32", use_last_error=True)
                k.GetModuleHandleW.argtypes = [wt.LPCWSTR]
                k.GetModuleHandleW.restype = wt.HINSTANCE
                k.GetCurrentThreadId.argtypes = []
                k.GetCurrentThreadId.restype = wt.DWORD
                k.GlobalAlloc.argtypes = [wt.UINT, ctypes.c_size_t]
                k.GlobalAlloc.restype = wt.HANDLE
                k.GlobalLock.argtypes = [wt.HANDLE]
                k.GlobalLock.restype = ctypes.c_void_p
                k.GlobalUnlock.argtypes = [wt.HANDLE]
                k.GlobalUnlock.restype = wt.BOOL
                k.GlobalFree.argtypes = [wt.HANDLE]
                k.GlobalFree.restype = wt.HANDLE
                _k32 = k
    return _k32


# ---------------------------------------------------------------- 纯函数（可单测）
def tray_window_class(app_home) -> str:
    """按 app_home 稳定生成托盘消息窗口类名（与单实例互斥体同一 tag）。"""
    return "PhotoSorterTrayHost_%s" % rt.instance_tag(app_home)


def menu_action(command_id) -> str | None:
    """把托盘右键菜单命令 ID 映射成主循环动作。"""
    return {
        IDM_OPEN: "open",
        IDM_COPY_PAIRING: "copy",
        IDM_EXIT: "exit",
    }.get(int(command_id or 0))


# ---------------------------------------------------------------- 跨进程/剪贴板
def find_tray_window(app_home) -> int:
    """只读查找正在运行的托盘隐藏窗口；没有返回 0。"""
    try:
        u = _user32()
        hwnd = u.FindWindowW(tray_window_class(app_home), None)
        return int(hwnd) if hwnd else 0
    except Exception:                                           # noqa: BLE001
        return 0


def notify_tray_activate(app_home) -> bool:
    """通知已运行的托盘实例重新打开主窗口；成功 PostMessage 返回 True。"""
    hwnd = find_tray_window(app_home)
    if not hwnd:
        return False
    try:
        return bool(_user32().PostMessageW(hwnd, WM_TRAY_ACTIVATE, 0, 0))
    except Exception:                                           # noqa: BLE001
        return False


def set_clipboard_text(text) -> bool:
    """把文本写入 Windows 剪贴板（CF_UNICODETEXT）；失败如实返回 False。"""
    try:
        u = _user32()
        k = _kernel32()
        opened = False
        for _ in range(8):
            if u.OpenClipboard(None):
                opened = True
                break
            time.sleep(0.05)
        if not opened:
            return False
        try:
            if not u.EmptyClipboard():
                return False
            data = (str(text) + "\0").encode("utf-16-le")
            h = k.GlobalAlloc(0x0002, len(data))          # GMEM_MOVEABLE
            if not h:
                return False
            p = k.GlobalLock(h)
            if not p:
                k.GlobalFree(h)
                return False
            try:
                ctypes.memmove(p, data, len(data))
            finally:
                k.GlobalUnlock(h)
            if not u.SetClipboardData(13, h):             # CF_UNICODETEXT
                k.GlobalFree(h)
                return False
            return True
        finally:
            u.CloseClipboard()
    except Exception:                                           # noqa: BLE001
        return False


# ---------------------------------------------------------------- 托盘图标/线程
class TrayIcon:
    """隐藏消息窗口 + Shell_NotifyIconW；动作放线程安全队列给主循环消费。"""

    def __init__(self, app_home, enable_icon=True, tooltip=TOOLTIP_TEXT):
        self.app_home = app_home
        self.class_name = tray_window_class(app_home)
        self.enable_icon = bool(enable_icon)
        self.tooltip = str(tooltip or TOOLTIP_TEXT)
        self.actions: queue.Queue = queue.Queue()
        self.hwnd = 0
        self.window_ok = False
        self.icon_ok = False
        self.error = ""
        self._thread = None
        self._tid = 0
        self._ready = threading.Event()
        self._wndproc_ref = None
        self._hinstance = None
        self._hicon = None
        self._last_open_ts = 0.0

    # ---- 生命周期
    def start(self, timeout=5.0) -> bool:
        if self._thread is not None and self._thread.is_alive():
            return self.window_ok
        self._ready.clear()
        self.window_ok = False
        self.icon_ok = False
        self.error = ""
        self._thread = threading.Thread(target=self._run, name="photo-sorter-tray",
                                        daemon=True)
        self._thread.start()
        self._ready.wait(timeout)
        return self.window_ok

    def stop(self, timeout=3.0):
        th = self._thread
        if th is None:
            return
        if th.is_alive() and self.hwnd:
            try:
                _user32().PostMessageW(self.hwnd, WM_TRAY_QUIT, 0, 0)
            except Exception:                                   # noqa: BLE001
                pass
        th.join(timeout)
        if th.is_alive() and self._tid:
            try:
                wtp = ctypes.WinDLL("user32", use_last_error=True)
                wtp.PostThreadMessageW.argtypes = [wt.DWORD, wt.UINT, wt.WPARAM, wt.LPARAM]
                wtp.PostThreadMessageW.restype = wt.BOOL
                wtp.PostThreadMessageW(int(self._tid), 0x0012, 0, 0)   # WM_QUIT
            except Exception:                                   # noqa: BLE001
                pass
            th.join(1.0)
        self._thread = None
        self.hwnd = 0
        self.window_ok = False
        self.icon_ok = False

    # ---- 主循环接口
    def drain_actions(self) -> list[str]:
        out = []
        while True:
            try:
                out.append(self.actions.get_nowait())
            except queue.Empty:
                break
        return out

    def dispatch_menu_command(self, command_id):
        act = menu_action(command_id)
        if act:
            self.actions.put(act)
        return act

    def notify_hidden(self) -> bool:
        return self.notify_info(
            "照片筛选器已转入后台",
            "主窗口已关闭，服务与手机连接保持运行；点击托盘图标可重新打开。")

    def notify_info(self, title, text, flags=NIIF_INFO) -> bool:
        if not self.hwnd or not self.icon_ok:
            return False
        try:
            data = self._nid(NIF_INFO)
            data.szInfoTitle = str(title or "")[:63]
            data.szInfo = str(text or "")[:255]
            data.dwInfoFlags = int(flags)
            return bool(_shell32().Shell_NotifyIconW(NIM_MODIFY, ctypes.byref(data)))
        except Exception:                                       # noqa: BLE001
            return False

    # ---- 内部
    def _nid(self, flags) -> NOTIFYICONDATAW:
        data = NOTIFYICONDATAW()
        data.cbSize = ctypes.sizeof(NOTIFYICONDATAW)
        data.hWnd = self.hwnd
        data.uID = 1
        data.uFlags = int(flags)
        data.uCallbackMessage = WM_TRAY_CALLBACK
        return data

    def _load_icon(self):
        try:
            u = _user32()
            h = u.LoadIconW(None, ctypes.c_void_p(32512))       # IDI_APPLICATION
            if not h:
                h = u.LoadIconW(None, ctypes.c_void_p(32516))   # IDI_INFORMATION
            self._hicon = int(h) if h else 0
            return self._hicon
        except Exception:                                       # noqa: BLE001
            return 0

    def _add_icon(self) -> bool:
        try:
            icon = self._load_icon()
            flags = NIF_MESSAGE | NIF_TIP | (NIF_ICON if icon else 0)
            data = self._nid(flags)
            if icon:
                data.hIcon = icon
            data.szTip = self.tooltip[:127]
            ok = bool(_shell32().Shell_NotifyIconW(NIM_ADD, ctypes.byref(data)))
            if ok:
                self.icon_ok = True
            else:
                self.error = "Shell_NotifyIconW(NIM_ADD) 失败 err=%d" % ctypes.get_last_error()
                self.icon_ok = False
            return ok
        except Exception as e:                                  # noqa: BLE001
            self.error = "添加托盘图标异常：%s: %s" % (type(e).__name__, e)
            return False

    def _delete_icon(self):
        if not self.icon_ok or not self.hwnd:
            self.icon_ok = False
            return
        try:
            data = self._nid(0)
            _shell32().Shell_NotifyIconW(NIM_DELETE, ctypes.byref(data))
        except Exception:                                       # noqa: BLE001
            pass
        self.icon_ok = False

    def _show_menu(self, hwnd):
        u = _user32()
        menu = u.CreatePopupMenu()
        if not menu:
            return
        try:
            u.AppendMenuW(menu, MF_STRING, IDM_OPEN, MENU_LABELS[IDM_OPEN])
            u.AppendMenuW(menu, MF_STRING, IDM_COPY_PAIRING, MENU_LABELS[IDM_COPY_PAIRING])
            u.AppendMenuW(menu, MF_SEPARATOR, 0, None)
            u.AppendMenuW(menu, MF_STRING, IDM_EXIT, MENU_LABELS[IDM_EXIT])
            pt = wt.POINT()
            u.GetCursorPos(ctypes.byref(pt))
            u.SetForegroundWindow(hwnd)
            cmd = u.TrackPopupMenu(
                menu, TPM_RETURNCMD | TPM_RIGHTBUTTON, pt.x, pt.y, 0, hwnd, None)
            u.PostMessageW(hwnd, WM_NULL, 0, 0)
            if cmd:
                self.dispatch_menu_command(int(cmd))
        finally:
            u.DestroyMenu(menu)

    def _wndproc(self, hwnd, msg, wparam, lparam):
        try:
            if msg == WM_TRAY_CALLBACK:
                raw = int(lparam or 0)
                event = raw if raw <= 0xFFFF else (raw & 0xFFFF)
                if event in (WM_LBUTTONUP, WM_LBUTTONDBLCLK):
                    now = time.time()
                    # 双击会先来一次 WM_LBUTTONUP，短时间去抖避免重复 open
                    if now - self._last_open_ts >= 0.4:
                        self._last_open_ts = now
                        self.actions.put("open")
                    return 0
                if event in (WM_RBUTTONUP, WM_CONTEXTMENU):
                    self._show_menu(hwnd)
                    return 0
                return 0
            if msg == WM_TRAY_ACTIVATE:
                self.actions.put("open")
                return 0
            if msg == WM_TRAY_QUIT:
                self._delete_icon()
                _user32().PostQuitMessage(0)
                return 0
        except Exception:                                       # noqa: BLE001
            pass
        try:
            return _user32().DefWindowProcW(hwnd, msg, wparam, lparam)
        except Exception:                                       # noqa: BLE001
            return 0

    def _run(self):
        u = None
        try:
            u = _user32()
            k = _kernel32()
            self._tid = int(k.GetCurrentThreadId())
            hinst = k.GetModuleHandleW(None)
            self._hinstance = hinst
            self._wndproc_ref = WNDPROC(self._wndproc)
            wc = WNDCLASSEXW()
            wc.cbSize = ctypes.sizeof(WNDCLASSEXW)
            wc.lpfnWndProc = self._wndproc_ref
            wc.hInstance = hinst
            wc.lpszClassName = self.class_name
            ctypes.set_last_error(0)
            atom = u.RegisterClassExW(ctypes.byref(wc))
            if not atom and ctypes.get_last_error() != 1410:    # ERROR_CLASS_ALREADY_EXISTS
                self.error = "RegisterClassExW 失败 err=%d" % ctypes.get_last_error()
                self._ready.set()
                return
            ctypes.set_last_error(0)
            hwnd = u.CreateWindowExW(
                0, self.class_name, "PhotoSorterTrayHost", 0,
                0, 0, 0, 0, None, None, hinst, None)
            if not hwnd:
                self.error = "CreateWindowExW 失败 err=%d" % ctypes.get_last_error()
                self._ready.set()
                return
            self.hwnd = int(hwnd)
            self.window_ok = True
            if self.enable_icon:
                self._add_icon()
            self._ready.set()
            msg = wt.MSG()
            while u.GetMessageW(ctypes.byref(msg), None, 0, 0) > 0:
                u.TranslateMessage(ctypes.byref(msg))
                u.DispatchMessageW(ctypes.byref(msg))
        except Exception as e:                                  # noqa: BLE001
            self.error = "%s: %s" % (type(e).__name__, e)
        finally:
            try:
                if self.hwnd:
                    self._delete_icon()
                    if u is not None:
                        u.DestroyWindow(self.hwnd)
            except Exception:                                   # noqa: BLE001
                pass
            try:
                if self._hinstance and u is not None:
                    u.UnregisterClassW(self.class_name, self._hinstance)
            except Exception:                                   # noqa: BLE001
                pass
            self.hwnd = 0
            self.window_ok = False
            self._ready.set()
