"""WorkBuddy：Patchbay 自己拉起、自己最小化。桌面端 Electron，没法真的无窗口。"""

import os
import subprocess
import time
import urllib.request

from . import config

EXE = config.WORKBUDDY_EXE
DIR = os.path.dirname(EXE)
PORT = config.WORKBUDDY_CDP_PORT
PS = os.path.join(os.environ["SystemRoot"], "System32", "WindowsPowerShell", "v1.0", "powershell.exe")


def port_alive(port: int = PORT, timeout: float = 2.0) -> bool:
    try:
        with urllib.request.urlopen(f"http://127.0.0.1:{port}/json/version", timeout=timeout) as r:
            return 200 <= r.status < 300
    except Exception:
        return False


def pids() -> list[int]:
    r = subprocess.run(
        [PS, "-NoProfile", "-Command",
         "Get-Process -Name WorkBuddy -ErrorAction SilentlyContinue | ForEach-Object { $_.Id }"],
        capture_output=True, text=True, timeout=60,
    )
    return [int(x) for x in r.stdout.split() if x.strip().isdigit()]


def kill(grace: int = 10) -> None:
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


def minimize() -> bool:
    script = (
        "$sig='[DllImport(\"user32.dll\")] public static extern bool ShowWindow(IntPtr hWnd, int nCmdShow);'; "
        "Add-Type -MemberDefinition $sig -Name U -Namespace W; "
        "$p = Get-Process -Name WorkBuddy -ErrorAction SilentlyContinue | "
        "Where-Object { $_.MainWindowHandle -ne 0 } | Select-Object -First 1; "
        "if ($p) { [W.U]::ShowWindow($p.MainWindowHandle, 6) | Out-Null; 'ok' } else { 'no-window' }"
    )
    r = subprocess.run([PS, "-NoProfile", "-ExecutionPolicy", "Bypass", "-Command", script],
                       capture_output=True, text=True, timeout=60)
    return "ok" in (r.stdout or "")


def launch(minimize_window: bool = False) -> None:
    if not EXE:
        raise RuntimeError(
            "未找到 WorkBuddy.exe：请设置环境变量 PB_WORKBUDDY_EXE，"
            "或在 patchbay.local.json 里配置 workbuddy_exe")
    subprocess.Popen([EXE, f"--remote-debugging-port={PORT}"], cwd=DIR or None, close_fds=True)
    if minimize_window:
        for _ in range(20):
            time.sleep(1)
            if minimize():
                return


def ensure(port: int = PORT, wait: int = 30, minimize_window: bool = True) -> bool:
    if port_alive(port):
        return True
    kill()
    time.sleep(2)
    launch(minimize_window)
    deadline = time.time() + wait
    while time.time() < deadline:
        if port_alive(port):
            return True
        time.sleep(1)
    return False
