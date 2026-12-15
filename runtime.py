# -*- coding: utf-8 -*-
"""照片筛选器 · 运行期托管（作业对象 / 单实例 / 健康检查 / 子服务）。

三件套：
  1. Windows 作业对象 `JOB_OBJECT_LIMIT_KILL_ON_JOB_CLOSE`：客户端进程句柄一关
     （正常退出 / 崩溃 / 任务管理器强杀），服务与浏览器进程整棵一起消失，不留孤儿。
  2. 命名互斥体单实例：`Local\\PhotoSorter-Client-<app_home hash>`；
     第二次启动只把已有窗口顶到前台，不重复起服务。
  3. 真健康检查：起服务后真去 `/api/health` 问到 ok 才算起来；进程启动即崩
     立刻报错，不傻等超时。

冻结兼容（PyInstaller onedir）：`getattr(sys, "frozen", False)` 时用
`[sys.executable, "--serve", ...]` 自调用拉起子服务，不依赖外部 pythonw.exe
或源码里的 server.py 文件。

只用标准库；import 本模块无副作用。
"""
from __future__ import annotations

import ctypes
import ctypes.wintypes as wt
import hashlib
import json
import os
import subprocess
import sys
import time
import urllib.request
from pathlib import Path

JOB_OBJECT_LIMIT_KILL_ON_JOB_CLOSE = 0x00002000
JobObjectExtendedLimitInformation = 9
ERROR_ALREADY_EXISTS = 183


class _JOBOBJECT_BASIC_LIMIT_INFORMATION(ctypes.Structure):
    _fields_ = [
        ("PerProcessUserTimeLimit", ctypes.c_int64),
        ("PerJobUserTimeLimit", ctypes.c_int64),
        ("LimitFlags", wt.DWORD),
        ("MinimumWorkingSetSize", ctypes.c_size_t),
        ("MaximumWorkingSetSize", ctypes.c_size_t),
        ("ActiveProcessLimit", wt.DWORD),
        ("Affinity", ctypes.c_size_t),
        ("PriorityClass", wt.DWORD),
        ("SchedulingClass", wt.DWORD),
    ]


class _IO_COUNTERS(ctypes.Structure):
    _fields_ = [
        ("ReadOperationCount", ctypes.c_uint64),
        ("WriteOperationCount", ctypes.c_uint64),
        ("OtherOperationCount", ctypes.c_uint64),
        ("ReadTransferCount", ctypes.c_uint64),
        ("WriteTransferCount", ctypes.c_uint64),
        ("OtherTransferCount", ctypes.c_uint64),
    ]


class _JOBOBJECT_EXTENDED_LIMIT_INFORMATION(ctypes.Structure):
    _fields_ = [
        ("BasicLimitInformation", _JOBOBJECT_BASIC_LIMIT_INFORMATION),
        ("IoInfo", _IO_COUNTERS),
        ("ProcessMemoryLimit", ctypes.c_size_t),
        ("JobMemoryLimit", ctypes.c_size_t),
        ("PeakProcessMemoryUsed", ctypes.c_size_t),
        ("PeakJobMemoryUsed", ctypes.c_size_t),
    ]


def _kernel32():
    k = ctypes.WinDLL("kernel32", use_last_error=True)
    k.CreateJobObjectW.restype = ctypes.c_void_p
    k.CreateJobObjectW.argtypes = [ctypes.c_void_p, ctypes.c_wchar_p]
    k.SetInformationJobObject.argtypes = [ctypes.c_void_p, ctypes.c_int,
                                          ctypes.c_void_p, wt.DWORD]
    k.AssignProcessToJobObject.argtypes = [ctypes.c_void_p, ctypes.c_void_p]
    k.TerminateJobObject.argtypes = [ctypes.c_void_p, wt.UINT]
    k.CloseHandle.argtypes = [ctypes.c_void_p]
    return k


class KillOnCloseJob:
    """句柄一关就带走里面全部进程的作业对象；拿不到时如实报错，不假装成功。"""

    def __init__(self):
        self.handle = None
        self.error = ""
        try:
            k = _kernel32()
            h = k.CreateJobObjectW(None, None)
            if not h:
                self.error = "CreateJobObject 失败 err=%d" % ctypes.get_last_error()
                return
            info = _JOBOBJECT_EXTENDED_LIMIT_INFORMATION()
            info.BasicLimitInformation.LimitFlags = JOB_OBJECT_LIMIT_KILL_ON_JOB_CLOSE
            ok = k.SetInformationJobObject(h, JobObjectExtendedLimitInformation,
                                           ctypes.byref(info), ctypes.sizeof(info))
            if not ok:
                self.error = "SetInformationJobObject 失败 err=%d" % ctypes.get_last_error()
                k.CloseHandle(ctypes.c_void_p(h))
                return
            self.handle = int(h)
        except Exception as e:                                      # noqa: BLE001
            self.error = "%s: %s" % (type(e).__name__, e)

    @property
    def usable(self) -> bool:
        return bool(self.handle)

    def assign(self, proc) -> bool:
        if not self.handle or proc is None or proc.poll() is not None:
            return False
        try:
            return bool(_kernel32().AssignProcessToJobObject(
                ctypes.c_void_p(self.handle), ctypes.c_void_p(int(proc._handle))))
        except Exception as e:                                      # noqa: BLE001
            self.error = "%s: %s" % (type(e).__name__, e)
            return False

    def terminate(self):
        if self.handle:
            try:
                _kernel32().TerminateJobObject(ctypes.c_void_p(self.handle), 1)
            except Exception:                                       # noqa: BLE001
                pass

    def close(self):
        if self.handle:
            try:
                _kernel32().CloseHandle(ctypes.c_void_p(self.handle))
            except Exception:                                       # noqa: BLE001
                pass
            self.handle = None


# ---------------------------------------------------------------- 单实例
def instance_mutex_name(app_home=None) -> str:
    tag = hashlib.sha1(str(app_home or "").lower().encode("utf-8")).hexdigest()[:12]
    return r"Local\PhotoSorter-Client-%s" % tag


class InstanceLock:
    def __init__(self, name=None, app_home=None):
        self.name = name or instance_mutex_name(app_home)
        self.handle = None
        self.mine = False

    def acquire(self) -> bool:
        try:
            k = _kernel32()
            k.CreateMutexW.restype = ctypes.c_void_p
            k.CreateMutexW.argtypes = [ctypes.c_void_p, ctypes.c_int, ctypes.c_wchar_p]
            ctypes.set_last_error(0)
            h = k.CreateMutexW(None, 0, self.name)
            err = ctypes.get_last_error()
            if not h:
                self.mine = True            # 极端环境拿不到互斥体：别把用户挡在门外
                return True
            if err == ERROR_ALREADY_EXISTS:
                k.CloseHandle(ctypes.c_void_p(h))
                self.mine = False
                return False
            self.handle = int(h)
            self.mine = True
            return True
        except Exception:                                           # noqa: BLE001
            self.mine = True
            return True

    def release(self):
        if self.handle:
            try:
                _kernel32().CloseHandle(ctypes.c_void_p(self.handle))
            except Exception:                                       # noqa: BLE001
                pass
            self.handle = None


# ---------------------------------------------------------------- HTTP
def http_json(url, timeout=3.0):
    req = urllib.request.Request(url, headers={"Cache-Control": "no-store"})
    with urllib.request.urlopen(req, timeout=timeout) as r:
        return json.loads((r.read() or b"{}").decode("utf-8", "replace"))


def wait_health(port, timeout=45.0, interval=0.35, service="service", proc=None) -> tuple[bool, object]:
    """等 http://127.0.0.1:<port>/api/health 返回 ok；进程早退立刻失败。"""
    deadline = time.time() + timeout
    last = ""
    while time.time() < deadline:
        if proc is not None and proc.poll() is not None:
            return False, "%s 进程已退出（exit=%s）" % (service, proc.returncode)
        try:
            d = http_json("http://127.0.0.1:%d/api/health" % int(port), timeout=2.0)
            if d.get("ok"):
                return True, d
            last = str(d)[:200]
        except Exception as e:                                      # noqa: BLE001
            last = "%s: %s" % (type(e).__name__, e)
        time.sleep(interval)
    return False, "%s 健康检查超时（%ss）：%s" % (service, int(timeout), last)


def is_frozen() -> bool:
    """是否运行在 PyInstaller 冻结包（onedir/onefile）里。"""
    return bool(getattr(sys, "frozen", False))


def pythonw_path() -> str:
    exe = Path(sys.executable)
    cand = exe.with_name("pythonw.exe")
    return str(cand if cand.exists() else exe)


def tail(path, n=12) -> str:
    try:
        lines = Path(path).read_text(encoding="utf-8", errors="replace").splitlines()
        return "\n".join(lines[-n:])
    except Exception:                                               # noqa: BLE001
        return "（日志读不到：%s）" % path


# ---------------------------------------------------------------- 子服务
class Service:
    """被托管的服务进程（本项目只有 server.py 一个）。"""

    def __init__(self, name, script, cwd, args, env, log_path, port,
                 preferred_port=None, health_timeout=45.0):
        self.name = name
        self.script = str(script)
        self.cwd = str(cwd)
        self._args = args
        self.env = dict(env or {})
        self.log_path = Path(log_path)
        self.port = int(port)
        self.preferred_port = int(preferred_port or port)
        self.health_timeout = health_timeout
        self.proc = None
        self.log_file = None
        self.job_ok = None
        self.health = None

    @property
    def url(self):
        return "http://127.0.0.1:%d/" % self.port

    def args_for(self):
        raw = self._args() if callable(self._args) else self._args
        return [str(a).format(port=self.port) for a in raw]

    def build_command(self, foreground=False):
        """构造子服务启动命令。

        - 冻结包：`[sys.executable, "--serve", ...]` 自调用（同一可执行文件直接跑
          内置服务，不需要外部 pythonw.exe / server.py 文件）；
        - 源码运行：`[python(w), server.py, ...]`。
        """
        args = self.args_for()
        if is_frozen():
            return [sys.executable, "--serve"] + args
        py = sys.executable if foreground else pythonw_path()
        return [py, self.script] + args

    def start(self, job, foreground=False):
        cmd = self.build_command(foreground=foreground)
        env = dict(os.environ)
        env.update(self.env)
        env["PYTHONIOENCODING"] = "utf-8"
        env["PYTHONUNBUFFERED"] = "1"
        self.log_path.parent.mkdir(parents=True, exist_ok=True)
        self.log_file = open(self.log_path, "ab")
        self.log_file.write(("\n===== %s 启动 %s =====\n" % (
            time.strftime("%Y-%m-%d %H:%M:%S"), " ".join(cmd))).encode("utf-8"))
        self.log_file.flush()
        if foreground:
            self.proc = subprocess.Popen(cmd, cwd=self.cwd, env=env)
        else:
            self.proc = subprocess.Popen(
                cmd, cwd=self.cwd, env=env,
                stdin=subprocess.DEVNULL,
                stdout=self.log_file, stderr=subprocess.STDOUT,
                creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0))
        self.job_ok = job.assign(self.proc) if job is not None else None
        if self.job_ok is False:
            self.log_file.write(("警告：%s (PID %s) 没能收进作业对象（%s）——"
                                 "退出时只能靠显式 terminate。\n"
                                 % (self.name, self.proc.pid,
                                    getattr(job, "error", ""))).encode("utf-8"))
            self.log_file.flush()
        return self.proc

    def stop(self, timeout=8.0):
        p = self.proc
        if p is None:
            return
        if p.poll() is None:
            try:
                p.terminate()
            except Exception:                                       # noqa: BLE001
                pass
            try:
                p.wait(timeout=timeout)
            except subprocess.TimeoutExpired:
                try:
                    p.kill()
                except Exception:                                   # noqa: BLE001
                    pass
                try:
                    p.wait(timeout=5)
                except Exception:                                   # noqa: BLE001
                    pass
        self.proc = None
        if self.log_file:
            try:
                self.log_file.close()
            except Exception:                                       # noqa: BLE001
                pass
            self.log_file = None


class Supervisor:
    """拉起本地子服务，绑定失败自动换端口重试（绝不杀占用端口的进程）。

    源码运行启动 `server.py`；冻结包用 `[sys.executable, "--serve", ...]` 自调用。
    """

    def __init__(self, script, cwd, log_dir, app_home, port=None,
                 foreground=False, library="", retries=3, lan=False, bridge_url=""):
        self.script = Path(script)
        self.cwd = Path(cwd)
        self.log_dir = Path(log_dir)
        self.app_home = Path(app_home)
        self.port = int(port or 0)
        self.foreground = foreground
        self.library = library
        self.retries = max(1, int(retries))
        self.lan = bool(lan)
        self.bridge_url = str(bridge_url or "").strip()
        self.job = KillOnCloseJob()
        self.service = None
        self.last_error = ""
        self.attempts: list[str] = []

    def _make_service(self, port):
        env = {"PHOTO_SORTER_APP_HOME": str(self.app_home)}
        if self.lan:
            env["PHOTO_SORTER_LAN"] = "1"
        return Service(
            "photo-sorter-server",
            self.script,
            self.cwd,
            (lambda: ["--port", "{port}",
                      "--app-home", str(self.app_home),
                      "--no-open"] + (["--lan"] if self.lan else [])
             + (["--bridge-url", self.bridge_url] if self.bridge_url else [])
             + (["--library", str(self.library)] if self.library else [])),
            env,
            self.log_dir / "server.log",
            port,
            health_timeout=45.0,
        )

    def start(self):
        self.log_dir.mkdir(parents=True, exist_ok=True)
        import paths as _paths
        port = self.port or _paths.free_port(_paths.default_port())
        for attempt in range(1, self.retries + 1):
            svc = self._make_service(port)
            self.service = svc
            svc.start(self.job, foreground=self.foreground)
            ok, info = wait_health(svc.port, timeout=svc.health_timeout,
                                   service="照片筛选器服务", proc=svc.proc)
            if ok:
                svc.health = info
                return svc
            self.last_error = info if isinstance(info, str) else str(info)
            self.attempts.append("第%d次 端口 %d：%s" % (attempt, port, self.last_error))
            log_tail = tail(svc.log_path, 8)
            svc.stop()
            if attempt >= self.retries:
                self.attempts.append("--- server.log 尾部 ---\n%s" % log_tail)
                break
            port = _paths.free_port(0)
        raise RuntimeError("照片筛选器服务起不来（已重试 %d 次，每次换端口）：\n%s"
                           % (self.retries, "\n".join(self.attempts)))

    def stop(self):
        if self.service is not None:
            try:
                self.service.stop()
            except Exception:                                       # noqa: BLE001
                pass
        self.job.terminate()
        self.job.close()

    def url(self):
        return self.service.url if self.service else ""

    def state(self):
        svc = self.service
        alive = bool(svc and svc.proc and svc.proc.poll() is None)
        return {
            "ok": alive,
            "url": self.url(),
            "port": svc.port if svc else None,
            "pid": svc.proc.pid if svc and svc.proc else None,
            "job_usable": self.job.usable,
            "job_error": self.job.error,
            "job_assigned": svc.job_ok if svc else None,
            "log": str(svc.log_path) if svc else "",
        }
