"""统一封装子进程启动：Windows 下不弹命令行窗口。

Patchbay 由 pythonw 启动，本身没有控制台；此时再去 spawn powershell /
tasklist / taskkill / git 这类控制台程序，Windows 会给每个子进程新建一个
可见的黑色命令行窗口。启动探测、拉起客户端、最小化窗口都会频繁调用它们，
所以统一走这里加 CREATE_NO_WINDOW + 隐藏窗口的 STARTUPINFO。
"""

import subprocess
import sys

_WIN = sys.platform == "win32"
NO_WINDOW = getattr(subprocess, "CREATE_NO_WINDOW", 0) if _WIN else 0


def _hidden(kwargs):
    if not _WIN:
        return kwargs
    kwargs["creationflags"] = int(kwargs.get("creationflags") or 0) | NO_WINDOW
    si = kwargs.get("startupinfo") or subprocess.STARTUPINFO()
    si.dwFlags |= subprocess.STARTF_USESHOWWINDOW
    si.wShowWindow = subprocess.SW_HIDE
    kwargs["startupinfo"] = si
    return kwargs


def run(args, **kwargs):
    """subprocess.run 的替身：子进程不带可见控制台窗口。"""
    return subprocess.run(args, **_hidden(dict(kwargs)))


def popen(args, **kwargs):
    """subprocess.Popen 的替身：子进程不带可见控制台窗口。"""
    return subprocess.Popen(args, **_hidden(dict(kwargs)))
