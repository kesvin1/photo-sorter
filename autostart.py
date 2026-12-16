# -*- coding: utf-8 -*-
"""照片筛选器 · Windows 开机自启管理（当前用户 HKCU Run 启动项，零管理员权限）。


设计要点：
  - 只写当前用户 `HKCU\\Software\\Microsoft\\Windows\\CurrentVersion\\Run` 下的
    单个值 `PhotoSorterAutoStart`，不建计划任务、不写 HKLM、不需要管理员权限；
  - 启动命令统一经过项目根目录的 `launch.vbs`（无窗启动），后台静默启动时追加
    `--background` 参数，由 launch.vbs 转成 client_app.py `--no-open`（仅托盘驻留不弹窗）；
  - 任何异常（非 Windows、注册表无权限、launch.vbs 缺失）都如实写入 status/error，
    `set_enabled` 抛 StartupError 由调用方兜底回滚，绝不假装成功；
  - 测试可注入 fake registry backend（`backend=` 参数），不触碰真实注册表。
"""
from __future__ import annotations

import os
import sys
from pathlib import Path

VALUE_NAME = "PhotoSorterAutoStart"
RUN_KEY = r"Software\Microsoft\Windows\CurrentVersion\Run"


class StartupError(Exception):
    """开机自启设置失败（消息可直接展示给用户）。"""


def default_launch_vbs() -> Path:
    """源码运行用项目根目录的 launch.vbs；PyInstaller 冻结包直接用 exe 自身。"""
    if getattr(sys, "frozen", False):
        return Path(sys.executable).resolve()
    return Path(__file__).resolve().parent / "launch.vbs"


def build_startup_command(launch_vbs, background: bool = False) -> str:
    """生成写入启动项的命令行。

    - 源码运行：wscript.exe "<launch.vbs>" [--background]；
    - 冻结包：直接启动 PhotoSorter.exe [--background]（无控制台窗口）。
    """
    target = Path(launch_vbs).resolve()
    if target.suffix.lower() == ".exe":
        cmd = '"%s"' % target
    else:
        cmd = '"%s" "%s"' % ("wscript.exe", target)
    if background:
        cmd += " --background"
    return cmd


class _WinRegBackend:
    """默认后端：真实读写 HKCU Run。只在 Windows 上可用。"""

    supported = (os.name == "nt")

    def read(self) -> str | None:
        if not self.supported:
            return None
        import winreg                                           # noqa: PLC0415
        try:
            with winreg.OpenKey(winreg.HKEY_CURRENT_USER, RUN_KEY, 0,
                                winreg.KEY_READ) as key:
                value, _kind = winreg.QueryValueEx(key, VALUE_NAME)
                return str(value)
        except FileNotFoundError:
            return None
        except OSError as exc:
            raise StartupError("读取开机自启启动项失败：%s" % exc) from exc

    def write(self, command: str) -> None:
        if not self.supported:
            raise StartupError("当前系统不是 Windows，不支持开机自启")
        import winreg                                           # noqa: PLC0415
        try:
            with winreg.CreateKeyEx(winreg.HKEY_CURRENT_USER, RUN_KEY, 0,
                                    winreg.KEY_SET_VALUE) as key:
                winreg.SetValueEx(key, VALUE_NAME, 0, winreg.REG_SZ, str(command))
        except OSError as exc:
            raise StartupError("写入开机自启启动项失败：%s" % exc) from exc

    def delete(self) -> None:
        if not self.supported:
            return
        import winreg                                           # noqa: PLC0415
        try:
            with winreg.OpenKey(winreg.HKEY_CURRENT_USER, RUN_KEY, 0,
                                winreg.KEY_SET_VALUE) as key:
                winreg.DeleteValue(key, VALUE_NAME)
        except FileNotFoundError:
            return
        except OSError as exc:
            raise StartupError("移除开机自启启动项失败：%s" % exc) from exc


class _MemoryBackend:
    """进程内假后端（测试/演练用）。"""

    supported = True

    def __init__(self, initial=None):
        self.value = initial
        self.writes = []
        self.deletes = 0
        self.fail = ""

    def read(self):
        if self.fail == "read":
            raise StartupError("模拟读取失败")
        return self.value

    def write(self, command):
        if self.fail == "write":
            raise StartupError("模拟写入失败")
        self.value = str(command)
        self.writes.append(str(command))

    def delete(self):
        if self.fail == "delete":
            raise StartupError("模拟移除失败")
        self.value = None
        self.deletes += 1


class WindowsStartup:
    """开机自启管理器：状态读取 + 开关（保持幂等）。"""

    def __init__(self, launch_vbs=None, *, backend=None):
        self.launch_vbs = Path(launch_vbs) if launch_vbs else default_launch_vbs()
        self._backend = backend if backend is not None else _WinRegBackend()

    @property
    def supported(self) -> bool:
        return bool(getattr(self._backend, "supported", False))

    def status(self, background: bool = False) -> dict:
        info = {
            "supported": self.supported,
            "enabled": False,
            "background": bool(background),
            "value_name": VALUE_NAME,
            "key": "HKCU\\" + RUN_KEY,
            "command": build_startup_command(self.launch_vbs, bool(background)),
            "current_command": "",
            "method": "registry-run",
            "error": "",
        }
        if not self.supported:
            info["error"] = "当前系统不是 Windows，不支持开机自启"
            return info
        try:
            current = self._backend.read()
        except StartupError as exc:
            info["error"] = str(exc)
            return info
        info["current_command"] = str(current or "")
        info["enabled"] = bool(current)
        if current:
            info["background"] = "--background" in str(current)
            info["command"] = str(current)
        return info

    def set_enabled(self, enabled: bool, background: bool = False) -> dict:
        if not self.supported:
            raise StartupError("当前系统不是 Windows，不支持开机自启")
        if enabled:
            try:
                if not self.launch_vbs.is_file():
                    raise StartupError("找不到启动器：%s" % self.launch_vbs)
                command = build_startup_command(self.launch_vbs, bool(background))
                self._backend.write(command)
            except OSError as exc:
                raise StartupError("写开机自启失败：%s" % exc) from exc
        else:
            try:
                self._backend.delete()
            except OSError as exc:
                raise StartupError("关闭开机自启失败：%s" % exc) from exc
        return self.status(background=background)

    def update_background(self, background: bool) -> dict:
        """开机自启已开启时，同步更新启动命令里的 --background 参数。"""
        st = self.status(background=background)
        if not st.get("error") and st.get("enabled"):
            return self.set_enabled(True, background=bool(background))
        return st


def memory_startup(initial_command: str | None = None) -> WindowsStartup:
    """构造一个不触碰真实注册表的内存版管理器（测试注入用）。"""
    return WindowsStartup(backend=_MemoryBackend(initial_command))


def self_test() -> dict:
    """无副作用自检：构造命令 + 内存后端开关幂等。"""
    mgr = memory_startup()
    a = mgr.set_enabled(True, background=False)
    b = mgr.set_enabled(True, background=True)
    c = mgr.set_enabled(False)
    ok = (a["enabled"] and "--background" not in a["command"]
          and b["enabled"] and "--background" in b["command"]
          and not c["enabled"])
    return {"ok": ok, "supported_platform": os.name == "nt",
            "value_name": VALUE_NAME, "key": "HKCU\\" + RUN_KEY}


if __name__ == "__main__":
    import json
    print(json.dumps(self_test(), ensure_ascii=False, indent=2))
    sys.exit(0 if self_test()["ok"] else 1)
