"""豆包桌面客户端的托管：端口默认 9224。

桌面版只能"启动时就带 --remote-debugging-port"，运行中没法补；
所以 Patchbay 拉起它时必须自己带参数（用内层 app\\Doubao.exe，绕过 Launcher，
Launcher 会把参数吃掉）。

注意：豆包桌面端同时是 agent 运行时的宿主，杀它会连带把会话杀掉，
所以这里只"启动"和"探测"，绝不 kill。
"""

import os
import subprocess
import threading
import time
import urllib.request

from . import config

PORT = config.DOUBAO_CDP_PORT
EXE = config.DOUBAO_EXE
WORKDIR = os.path.dirname(EXE)
_LOCK = threading.Lock()


def port_alive(timeout: float = 2.0) -> bool:
    try:
        urllib.request.urlopen(f"http://127.0.0.1:{PORT}/json/version", timeout=timeout).read()
        return True
    except Exception:
        return False


def running() -> bool:
    """豆包桌面端在不在跑（不管有没有调试端口）。"""
    try:    
        out = subprocess.run(
            ["tasklist", "/FI", "IMAGENAME eq Doubao.exe", "/NH"],
            capture_output=True, text=True, timeout=10,
        ).stdout
        return "Doubao.exe" in out
    except Exception:
        return False


def launch() -> bool:
    if not os.path.exists(EXE):
        return False
    # 通过 WMI 启动：进程挂在 WmiPrvSE 下，不属于 Patchbay 的进程树，
    # 不会随 Patchbay 重启 / 工具会话回收而被带走。
    args = f'"{EXE}" --remote-debugging-port={PORT}'
    ps = (
        "$r = Invoke-CimMethod -ClassName Win32_Process -MethodName Create "
        "-Arguments @{CommandLine='" + args.replace("'", "''") +
        "';CurrentDirectory='" + WORKDIR.replace("'", "''") + "'}; "
        "if ($r.ReturnValue -ne 0) { Write-Output ('ERR:' + $r.ReturnValue) } else { Write-Output 'OK' }"
    )
    try:
        out = subprocess.run(
            ["powershell", "-NoProfile", "-ExecutionPolicy", "Bypass", "-Command", ps],
            capture_output=True, text=True, timeout=40,
            creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0),
        ).stdout
        if "OK" in out:
            return True
    except Exception:
        pass
    # 兜底：直接拉起，至少脱离控制台
    try:
        subprocess.Popen(
            [EXE, f"--remote-debugging-port={PORT}"],
            cwd=WORKDIR,
            creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0) | 0x00000008,
        )
        return True
    except Exception:
        return False


def ensure(wait: int = 45) -> tuple[bool, str]:
    with _LOCK:
        return _ensure(wait)


def _ensure(wait: int = 45) -> tuple[bool, str]:
    """要端口活着。没活着就尝试拉起；已经有一个没带端口的实例就明确报错。"""
    if port_alive():
        return True, "ok"
    if running():
        # 也可能是刚启动、调试端口还没开出来：先等它一会儿，别急着判死刑
        for _ in range(20):
            time.sleep(1)
            if port_alive():
                return True, "ok"
        # 单实例锁会把第二次启动转交给已存在的实例，拿不到调试端口；
        # 不重复拉起，交给调用方提示用户先完全退出豆包。
        return False, "豆包已经开着但没带调试端口：请完全退出豆包后再试，Patchbay 会自动拉起"
    if not EXE:
        return False, ("找不到豆包客户端：请设置环境变量 PB_DOUBAO_EXE，"
                       "或在 patchbay.local.json 里配置 doubao_exe")
    if not launch():
        return False, f"找不到豆包客户端：{EXE}"
    for _ in range(wait):
        time.sleep(1)
        if port_alive():
            return True, "ok"
    return False, "豆包启动后调试端口没开出来"

