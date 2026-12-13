"""豆包用的自动化 Edge：拿 Patchbay 自己的 profile 起，内置（无窗口）或显示窗口两种模式。"""

import os
import threading
import time
import urllib.request

from . import config, _proc

EDGE = config.EDGE_EXE
PROFILE = str(config.EDGE_PROFILE)
URL = config.EDGE_URL
PORT = config.EDGE_CDP_PORT
MODE_FILE = str(config.RUNTIME_DIR / "doubao-mode.txt")
PS = os.path.join(os.environ["SystemRoot"], "System32", "WindowsPowerShell", "v1.0", "powershell.exe")

_LOCK = threading.Lock()
_LAUNCH_AT = 0.0
_LAUNCH_GRACE = 60      # 自己拉起后的冷启动窗口期：只等端口，不重复 kill / 拉起


def mode() -> str:
    try:
        with open(MODE_FILE, encoding="utf-8") as f:
            v = f.read().strip()
            return v if v in ("headless", "visible") else "visible"
    except OSError:
        return "visible"


def set_mode(m: str) -> None:
    os.makedirs(os.path.dirname(MODE_FILE), exist_ok=True)
    with open(MODE_FILE, "w", encoding="utf-8") as f:
        f.write(m)


def port_alive(port: int = PORT, timeout: float = 2.0) -> bool:
    try:
        with urllib.request.urlopen(f"http://127.0.0.1:{port}/json/version", timeout=timeout) as r:
            return 200 <= r.status < 300
    except Exception:
        return False


def kill(profile: str = PROFILE, grace: int = 12) -> None:
    """先温和关闭（让它把 cookie 落盘），关不掉再强杀。只动这个 profile 的 msedge。

    整段在一个隐藏的 PowerShell 里跑完，避免反复探测时弹一串命令行窗口。
    """
    pat = str(profile).replace("'", "''")
    procs = ('$ps = Get-CimInstance Win32_Process -Filter "Name=\'msedge.exe\'" | '
             f"Where-Object {{ $_.CommandLine -like '*{pat}*' }}; ")
    script = (
        procs
        + "if (-not $ps) { exit 0 }; "
        "$ps | ForEach-Object { try { (Get-Process -Id $_.ProcessId -ErrorAction Stop).CloseMainWindow() | Out-Null } catch {} }; "
        f"$deadline = (Get-Date).AddSeconds({int(grace)}); "
        "while ((Get-Date) -lt $deadline) { "
        + procs
        + "  if (-not $ps) { exit 0 }; Start-Sleep -Milliseconds 500 }; "
        + procs
        + "if ($ps) { $ps | ForEach-Object { Stop-Process -Id $_.ProcessId -Force -ErrorAction SilentlyContinue } }"
    )
    _proc.run([PS, "-NoProfile", "-ExecutionPolicy", "Bypass", "-Command", script],
              capture_output=True, text=True, timeout=grace + 30)


def launch(port: int = PORT, m: str | None = None) -> None:
    m = m or mode()
    lock = os.path.join(PROFILE, "lockfile")
    if os.path.exists(lock):
        try:
            os.remove(lock)
        except OSError:
            pass
    args = [EDGE, f"--remote-debugging-port={port}", f"--user-data-dir={PROFILE}",
            "--no-first-run", "--no-default-browser-check", "--disable-sync"]
    if m == "headless":
        args.append("--headless=new")
        args.append("--window-size=1280,900")
    args.append(URL)
    _proc.popen(args, close_fds=True)


def ensure(port: int = PORT, wait: int = 30, m: str | None = None) -> bool:
    global _LAUNCH_AT
    if port_alive(port):
        return True
    with _LOCK:
        # 并发调用只让第一个真正拉起，其余只等结果
        if port_alive(port):
            return True
        now = time.time()
        if _LAUNCH_AT and now - _LAUNCH_AT < _LAUNCH_GRACE:
            deadline = _LAUNCH_AT + _LAUNCH_GRACE
        else:
            kill()
            time.sleep(2)
            launch(port, m)
            _LAUNCH_AT = time.time()
            deadline = _LAUNCH_AT + wait
        while time.time() < deadline:
            if port_alive(port):
                return True
            time.sleep(1)
        return False


def restart(m: str) -> bool:
    """换模式：杀掉当前这个，按新模式重开。"""
    global _LAUNCH_AT
    set_mode(m)
    kill()
    time.sleep(2)
    _LAUNCH_AT = 0.0        # 换模式必须重新拉起，跳过冷启动等待
    return ensure(m=m)
