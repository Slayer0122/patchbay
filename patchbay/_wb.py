"""WorkBuddy：Patchbay 自己拉起、自己最小化。桌面端 Electron，没法真的无窗口。

Electron 真正在跑的是 WorkBuddy-app.exe，WorkBuddy.exe 只是启动器；
进程匹配不能只看 "WorkBuddy"，否则 kill / minimize 永远找不到进程和窗口，
调试端口也永远起不来（Patchbay 会一直以为要重新拉起）。
"""

import os
import threading
import time
import urllib.request

from . import config, _proc

EXE = config.WORKBUDDY_EXE
DIR = os.path.dirname(EXE)
PORT = config.WORKBUDDY_CDP_PORT
PS = os.path.join(os.environ["SystemRoot"], "System32", "WindowsPowerShell", "v1.0", "powershell.exe")
NAMES = ("WorkBuddy.exe", "WorkBuddy-app.exe")

_LOCK = threading.Lock()
_LAUNCH_AT = 0.0
_LAUNCH_GRACE = 120     # 自己拉起后的冷启动窗口期：只等端口，不重复 kill / 拉起
                        # （WorkBuddy 冷启动可能超过一分钟，期间再 kill 会一直起不来）


def port_alive(port: int = PORT, timeout: float = 2.0) -> bool:
    try:
        with urllib.request.urlopen(f"http://127.0.0.1:{port}/json/version", timeout=timeout) as r:
            return 200 <= r.status < 300
    except Exception:
        return False


def _procs_ps() -> str:
    """PowerShell 片段：把 WorkBuddy 相关进程收进 $ps（按名字 + 安装目录过滤）。"""
    cond = " OR ".join(f"Name='{n}'" for n in NAMES)
    root = (DIR or "").replace("'", "''")
    flt = (f" | Where-Object {{ -not $_.ExecutablePath -or "
           f"$_.ExecutablePath -like '{root}*' }}") if root else ""
    return f'$ps = Get-CimInstance Win32_Process -Filter "{cond}"{flt}; '


def pids() -> list[int]:
    script = _procs_ps() + "if ($ps) { $ps | ForEach-Object { $_.ProcessId } }"
    r = _proc.run([PS, "-NoProfile", "-Command", script],
                  capture_output=True, text=True, timeout=30)
    return [int(x) for x in r.stdout.split() if x.strip().isdigit()]


def kill(grace: int = 10) -> None:
    """关掉所有 WorkBuddy 进程：先温和关闭，超时强杀。

    整段在一个隐藏的 PowerShell 里跑完，避免每轮探测都弹一个命令行窗口。
    """
    script = (
        _procs_ps()
        + "if (-not $ps) { exit 0 }; "
        "$ps | ForEach-Object { try { (Get-Process -Id $_.ProcessId -ErrorAction Stop).CloseMainWindow() | Out-Null } catch {} }; "
        f"$deadline = (Get-Date).AddSeconds({int(grace)}); "
        "while ((Get-Date) -lt $deadline) { "
        + _procs_ps()
        + "  if (-not $ps) { exit 0 }; Start-Sleep -Milliseconds 500 }; "
        + _procs_ps()
        + "if ($ps) { $ps | ForEach-Object { Stop-Process -Id $_.ProcessId -Force -ErrorAction SilentlyContinue } }"
    )
    _proc.run([PS, "-NoProfile", "-ExecutionPolicy", "Bypass", "-Command", script],
              capture_output=True, text=True, timeout=grace + 30)


def minimize(timeout: int = 20) -> bool:
    """等主窗口出现并最小化；等待放在 PowerShell 里，只起一个隐藏子进程。"""
    script = (
        "$sig='[DllImport(\"user32.dll\")] public static extern bool ShowWindow(IntPtr hWnd, int nCmdShow);'; "
        "Add-Type -MemberDefinition $sig -Name U -Namespace W; "
        f"$deadline = (Get-Date).AddSeconds({int(timeout)}); "
        "while ((Get-Date) -lt $deadline) { "
        "$p = Get-Process -Name WorkBuddy,WorkBuddy-app -ErrorAction SilentlyContinue | "
        "Where-Object { $_.MainWindowHandle -ne 0 } | Select-Object -First 1; "
        "if ($p) { [W.U]::ShowWindow($p.MainWindowHandle, 6) | Out-Null; 'ok'; exit 0 }; "
        "Start-Sleep -Milliseconds 500 }; "
        "'no-window'"
    )
    r = _proc.run([PS, "-NoProfile", "-ExecutionPolicy", "Bypass", "-Command", script],
                  capture_output=True, text=True, timeout=timeout + 30)
    return "ok" in (r.stdout or "")


def launch(minimize_window: bool = False) -> None:
    if not EXE:
        raise RuntimeError(
            "未找到 WorkBuddy.exe：请设置环境变量 PB_WORKBUDDY_EXE，"
            "或在 patchbay.local.json 里配置 workbuddy_exe")
    _proc.popen([EXE, f"--remote-debugging-port={PORT}"], cwd=DIR or None, close_fds=True)
    if minimize_window:
        # 最小化放到后台：冷启动时先等调试端口，别让"等窗口出现"拖住 ensure
        threading.Thread(target=minimize, daemon=True, name="wb-minimize").start()


def ensure(port: int = PORT, wait: int = 45, minimize_window: bool = True) -> bool:
    global _LAUNCH_AT
    if port_alive(port):
        return True
    with _LOCK:
        # 并发调用（两侧检测 / lane 线程）只让第一个真正拉起，其余只等结果
        if port_alive(port):
            return True
        now = time.time()
        if _LAUNCH_AT and now - _LAUNCH_AT < _LAUNCH_GRACE:
            # 刚由自己拉起、还在冷启动：继续等，别杀掉重来
            deadline = _LAUNCH_AT + _LAUNCH_GRACE
        else:
            kill()
            time.sleep(2)
            launch(minimize_window)
            _LAUNCH_AT = time.time()
            deadline = _LAUNCH_AT + wait
        while time.time() < deadline:
            if port_alive(port):
                return True
            time.sleep(1)
        return False
