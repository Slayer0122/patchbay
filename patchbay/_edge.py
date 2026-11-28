"""豆包用的自动化 Edge：拿 Patchbay 自己的 profile 起，内置（无窗口）或显示窗口两种模式。"""

import os
import subprocess
import time
import urllib.request

from . import config

EDGE = config.EDGE_EXE
PROFILE = str(config.EDGE_PROFILE)
URL = config.EDGE_URL
PORT = config.EDGE_CDP_PORT
MODE_FILE = str(config.RUNTIME_DIR / "doubao-mode.txt")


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
    """先温和关闭（让它把 cookie 落盘），关不掉再强杀。只动这个 profile 的 msedge。"""
    def pids(extra=None):
        cmd = (
            "Get-CimInstance Win32_Process -Filter \"Name='msedge.exe'\" | "
            f"Where-Object {{ $_.CommandLine -like '*{profile}*' }} | "
            "ForEach-Object { $_.ProcessId }"
        )
        r = subprocess.run(
            [os.path.join(os.environ["SystemRoot"], "System32", "WindowsPowerShell", "v1.0", "powershell.exe"),
             "-NoProfile", "-ExecutionPolicy", "Bypass", "-Command", cmd],
            capture_output=True, text=True, timeout=60,
        )
        return [int(x) for x in r.stdout.split() if x.strip().isdigit()]

    live = pids()
    if not live:
        return
    for pid in live:
        subprocess.run(["taskkill", "/PID", str(pid)], capture_output=True, text=True)
    deadline = time.time() + grace
    while time.time() < deadline:
        if not pids():
            return
        time.sleep(1)
    for pid in pids():
        subprocess.run(["taskkill", "/F", "/PID", str(pid)], capture_output=True, text=True)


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
    subprocess.Popen(args, close_fds=True,
                     creationflags=subprocess.CREATE_NO_WINDOW if m == "headless" else 0)


def ensure(port: int = PORT, wait: int = 30, m: str | None = None) -> bool:
    if port_alive(port):
        return True
    kill()
    time.sleep(2)
    launch(port, m)
    deadline = time.time() + wait
    while time.time() < deadline:
        if port_alive(port):
            return True
        time.sleep(1)
    return False


def restart(m: str) -> bool:
    """换模式：杀掉当前这个，按新模式重开。"""
    set_mode(m)
    kill()
    time.sleep(2)
    return ensure(m=m)
