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
_LAST_REASON = ""      # 上一次 ensure 失败的人话原因，供调用方拼错误信息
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


def ensure(port: int = PORT, wait: int = 45, minimize_window: bool = True,
           allow_kill: bool = False) -> bool:
    """保证调试端口可用。返回 False 时用 last_reason() 取人话原因。

    `allow_kill=False`（默认，也是全项目唯一用法）时：进程在跑、只是没带调试端口，
    **不杀进程**，直接返回失败。杀正在用的客户端会让用户觉得「装了个补丁我的 WB 被关了」，
    而且 WB 里没保存的会话会一起没掉。
    只有显式传 `allow_kill=True` 才保留「先杀再拉」的旧行为。
    """
    global _LAUNCH_AT, _LAST_REASON
    if port_alive(port):
        _LAST_REASON = ""
        return True
    with _LOCK:
        # 并发调用（两侧检测 / lane 线程）只让第一个真正拉起，其余只等结果
        if port_alive(port):
            _LAST_REASON = ""
            return True
        now = time.time()
        if _LAUNCH_AT and now - _LAUNCH_AT < _LAUNCH_GRACE:
            # 刚由自己拉起、还在冷启动：继续等，别杀掉重来
            deadline = _LAUNCH_AT + _LAUNCH_GRACE
        else:
            if not allow_kill:
                try:
                    alive = bool(pids())
                except Exception:
                    alive = False
                if alive:
                    _LAST_REASON = (
                        "WB 正开着但没有调试端口，请先用带 --remote-debugging-port "
                        f"的方式启动（端口 {port}）"
                    )
                    return False
            kill()
            time.sleep(2)
            launch(minimize_window)
            _LAUNCH_AT = time.time()
            deadline = _LAUNCH_AT + wait
        while time.time() < deadline:
            if port_alive(port):
                _LAST_REASON = ""
                return True
            time.sleep(1)
        _LAST_REASON = f"{int(wait)} 秒内调试端口 {port} 没起来"
        return False


def last_reason() -> str:
    """上一次 ensure 失败的人话原因；成功时为空串。"""
    return _LAST_REASON
