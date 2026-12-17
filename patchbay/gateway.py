"""内置反代网关（可选，默认关闭）。

内核：cty1735/wb-proxy（MIT，见 gateway_core/LICENSE 与 THIRD_PARTY_NOTICES）。
本模块只做生命周期与配置适配，不修改内核行为：

- ``enabled()``   配置层面是否启用（默认关；关 = 什么都不做）
- ``start()``     启用时由 Patchbay 启动拉起（子进程，隐藏窗口，只绑 127.0.0.1）
- ``stop()``      Patchbay 退出时停掉自己拉起的那个子进程（不杀外部手动起的实例）
- ``status()``    给 /api/state 与前端面板入口用的运行状态
- ``base_url()``  内置网关的 OpenAI 兼容地址（启用时 builtin driver 自动使用）
- ``set_enabled_persisted()`` 把开关写回 patchbay.local.json（下次启动沿用）
"""

from __future__ import annotations

import json
import os
import subprocess
import sys
import threading
import time
import urllib.request

try:
    import atexit
except Exception:  # pragma: no cover
    atexit = None

from . import config

_ROOT = os.path.dirname(os.path.abspath(__file__))
_CORE = os.path.join(_ROOT, "gateway_core")
_LOCK = threading.RLock()
_PROC = None                 # 由本进程拉起的网关子进程（Popen）
_OWNED = False               # 是否由我们拉起（外部已运行的实例不归我们管）
_STARTED_AT = 0.0
_LAST_ERROR = ""
_CHILD_LOG = ""
_KIND = ""
_CONFIGURED = None           # None = 跟随配置；否则为运行期开关覆盖（仅本进程）
_JOB_HANDLE = None           # Windows Job 对象：父进程退出时连带结束网关子进程

def enabled() -> bool:
    if _CONFIGURED is not None:
        return bool(_CONFIGURED)
    return bool(getattr(config, "GATEWAY_ENABLED", False))


def port() -> int:
    try:
        return int(getattr(config, "GATEWAY_PORT", 8788) or 8788)
    except (TypeError, ValueError):
        return 8788


def data_dir() -> str:
    raw = getattr(config, "GATEWAY_DATA_DIR", "") or os.path.join(
        getattr(config, "RUNTIME_DIR", _ROOT), "gateway")
    return os.path.abspath(str(raw))


def base_url() -> str:
    return f"http://127.0.0.1:{port()}/v1"


def panel_url() -> str:
    return f"http://127.0.0.1:{port()}/"


def _probe_health(timeout: float = 1.0):
    """探 /health；是我们认识的 wb-proxy 就返回 payload，否则 None。"""
    url = f"http://127.0.0.1:{port()}/health"
    try:
        with urllib.request.urlopen(url, timeout=timeout) as r:
            data = json.loads(r.read().decode("utf-8", "replace"))
        if isinstance(data, dict) and data.get("ok") and "accounts" in data:
            return data
    except Exception:
        pass
    return None


def _find_existing():
    """端口上已有健康的网关（用户手动起的 / 上次遗留的）。"""
    return _probe_health(0.8)


def _attach_kill_on_close_job(proc):
    """Windows：把子进程放进 Job（KILL_ON_JOB_CLOSE），Patchbay 被强杀/崩溃时子进程一起结束。"""
    global _JOB_HANDLE
    if sys.platform != "win32":
        return
    try:
        import ctypes
        from ctypes import wintypes

        class IO_COUNTERS(ctypes.Structure):
            _fields_ = [("ReadOperationCount", ctypes.c_ulonglong),
                        ("WriteOperationCount", ctypes.c_ulonglong),
                        ("OtherOperationCount", ctypes.c_ulonglong),
                        ("ReadTransferCount", ctypes.c_ulonglong),
                        ("WriteTransferCount", ctypes.c_ulonglong),
                        ("OtherTransferCount", ctypes.c_ulonglong)]

        class JOBOBJECT_BASIC_LIMIT_INFORMATION(ctypes.Structure):
            _fields_ = [("PerProcessUserTimeLimit", ctypes.c_longlong),
                        ("PerJobUserTimeLimit", ctypes.c_longlong),
                        ("LimitFlags", wintypes.DWORD),
                        ("MinimumWorkingSetSize", ctypes.c_size_t),
                        ("MaximumWorkingSetSize", ctypes.c_size_t),
                        ("ActiveProcessLimit", wintypes.DWORD),
                        ("Affinity", ctypes.c_size_t),
                        ("PriorityClass", wintypes.DWORD),
                        ("SchedulingClass", wintypes.DWORD)]

        class JOBOBJECT_EXTENDED_LIMIT_INFORMATION(ctypes.Structure):
            _fields_ = [("BasicLimitInformation", JOBOBJECT_BASIC_LIMIT_INFORMATION),
                        ("IoInfo", IO_COUNTERS),
                        ("ProcessMemoryLimit", ctypes.c_size_t),
                        ("JobMemoryLimit", ctypes.c_size_t),
                        ("PeakProcessMemoryUsed", ctypes.c_size_t),
                        ("PeakJobMemoryUsed", ctypes.c_size_t)]

        k32 = ctypes.windll.kernel32
        if _JOB_HANDLE is None:
            _JOB_HANDLE = k32.CreateJobObjectW(None, None)
        if not _JOB_HANDLE:
            return
        info = JOBOBJECT_EXTENDED_LIMIT_INFORMATION()
        info.BasicLimitInformation.LimitFlags = 0x2000  # JOB_OBJECT_LIMIT_KILL_ON_JOB_CLOSE
        k32.SetInformationJobObject(
            wintypes.HANDLE(_JOB_HANDLE), 9, ctypes.byref(info), ctypes.sizeof(info))
        hproc = k32.OpenProcess(0x0100 | 0x0001, False, proc.pid)  # SET_QUOTA | TERMINATE
        if hproc:
            k32.AssignProcessToJobObject(wintypes.HANDLE(_JOB_HANDLE), hproc)
            k32.CloseHandle(hproc)
    except Exception:
        pass


def _spawn(env_extra=None):
    """以子进程方式拉起内置内核（wb_proxy.py）。返回 Popen。"""
    script = os.path.join(_CORE, "wb_proxy.py")
    if not os.path.isfile(script):
        raise RuntimeError("内置网关内核缺失：patchbay/gateway_core/wb_proxy.py")
    dd = data_dir()
    os.makedirs(dd, exist_ok=True)
    accts = os.path.join(dd, "accounts")
    usage = os.path.join(dd, "usage")
    catalog = os.path.join(dd, "catalog")
    for d in (accts, usage, catalog):
        os.makedirs(d, exist_ok=True)
    env = dict(os.environ)
    env["ACCOUNTS_DIR"] = accts
    env["WB_PROXY_USAGE_DIR"] = usage
    env["WB_PROXY_CATALOG_DIR"] = catalog
    env["PORT"] = str(port())
    env["HOST"] = "127.0.0.1"
    # 默认走国内版出口；外部显式设了 WB_PROXY_DEFAULT_REALM 则以外部为准
    env.setdefault("WB_PROXY_DEFAULT_REALM", "cn")
    # 内置网关在本机只绑回环；不自动生成 LAN key、不跟随 HOST 环境
    env.pop("API_KEY", None)
    env.pop("WB_PROXY_KEY", None)
    if env_extra:
        env.update({k: str(v) for k, v in env_extra.items() if v is not None})
    log_path = os.path.join(dd, "gateway.log")
    logf = open(log_path, "ab")
    kwargs = dict(cwd=_CORE, env=env, stdin=subprocess.DEVNULL,
                  stdout=logf, stderr=subprocess.STDOUT)
    if sys.platform == "win32":
        kwargs["creationflags"] = (getattr(subprocess, "CREATE_NO_WINDOW", 0)
                                   | getattr(subprocess, "CREATE_NEW_PROCESS_GROUP", 0))
    try:
        proc = subprocess.Popen([sys.executable, script,
                                 "--host", "127.0.0.1", "--port", str(port()),
                                 "--accounts-dir", accts, "--usage-dir", usage],
                                **kwargs)
    finally:
        try:
            logf.close()
        except Exception:
            pass
    try:
        _attach_kill_on_close_job(proc)
    except Exception:
        pass
    return proc, log_path


def _wait_ready(timeout: float = 20.0, proc=None):
    """等子进程健康起来；进程提前退出则立刻返回失败。"""
    deadline = time.time() + timeout
    while time.time() < deadline:
        if _probe_health(0.6) is not None:
            return True, "ok"
        if proc is not None and proc.poll() is not None:
            return False, f"内置网关启动失败（退出码 {proc.poll()}）"
        time.sleep(0.25)
    return False, f"内置网关 {int(timeout)} 秒内没有就绪"


def start() -> dict:
    """若启用则拉起（幂等）。已启用的外部实例复用、不重复拉起、不结束它。"""
    global _PROC, _OWNED, _STARTED_AT, _LAST_ERROR, _CHILD_LOG, _KIND
    with _LOCK:
        if not enabled():
            _LAST_ERROR = ""
            return status()
        if _PROC is not None and _PROC.poll() is None:
            return status()
        if _PROC is not None and _PROC.poll() is not None:
            _PROC = None
            _OWNED = False
        if _find_existing() is not None:
            _OWNED = False
            _KIND = "external"
            _STARTED_AT = _STARTED_AT or time.time()
            _LAST_ERROR = ""
            return status()
        try:
            proc, log_path = _spawn()
        except Exception as exc:
            _LAST_ERROR = str(exc)
            _KIND = "failed"
            return status()
        ok, why = _wait_ready(25.0, proc)
        if not ok:
            try:
                if proc.poll() is None:
                    proc.terminate()
                    try:
                        proc.wait(4)
                    except Exception:
                        proc.kill()
            except Exception:
                pass
            _LAST_ERROR = why
            _KIND = "failed"
            _PROC = None
            _OWNED = False
            return status()
        _PROC = proc
        _OWNED = True
        _KIND = "embedded"
        _STARTED_AT = time.time()
        _LAST_ERROR = ""
        _CHILD_LOG = log_path
        return status()


def set_enabled(on: bool) -> None:
    """运行期开关（由 /api/gateway/toggle 调）：只影响本进程。"""
    global _CONFIGURED
    _CONFIGURED = bool(on)


def set_enabled_persisted(on: bool) -> None:
    """把开关写回本地配置（patchbay.local.json 的 gateway.enabled），下次启动生效。"""
    config.LOCAL_CONFIG.parent.mkdir(parents=True, exist_ok=True)
    try:
        data = json.loads(config.LOCAL_CONFIG.read_text(encoding="utf-8"))
        if not isinstance(data, dict):
            data = {}
    except Exception:
        data = {}
    gw = data.get("gateway")
    if not isinstance(gw, dict):
        gw = {}
    gw["enabled"] = bool(on)
    gw.setdefault("port", port())
    data["gateway"] = gw
    config.LOCAL_CONFIG.write_text(
        json.dumps(data, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
    config.GATEWAY_ENABLED = bool(on)
    config._LOCAL = data


def stop() -> dict:
    """停掉本进程拉起的网关（不碰外部实例）。退出/关闭开关时调用。"""
    global _PROC, _OWNED, _KIND, _STARTED_AT, _LAST_ERROR
    with _LOCK:
        proc = _PROC
        _PROC = None
        owned = _OWNED
        _OWNED = False
        _KIND = ""
        _STARTED_AT = 0.0
        if proc is None or not owned:
            # 外部实例不归我们管，只清自己的状态
            return status()
        if proc.poll() is None:
            try:
                if sys.platform == "win32":
                    proc.terminate()
                else:
                    proc.terminate()
                try:
                    proc.wait(timeout=5)
                except Exception:
                    proc.kill()
                    try:
                        proc.wait(timeout=3)
                    except Exception:
                        pass
            except Exception:
                pass
        _LAST_ERROR = ""
        return status()


def status() -> dict:
    """给 /api/state / 前端设置面板用的网关状态快照（只读）。"""
    with _LOCK:
        proc = _PROC
        alive = proc is not None and proc.poll() is None
        owned = _OWNED and alive
        health = _probe_health(0.6) if enabled() else None
        running = health is not None or alive
        # 外部常驻实例不是我们拉起的，_PROC 恒为 None；只看 health 判 external，
        # 否则「外部在跑」会一直显示成 stopped（2026-12-17 重整网关时发现）。
        if alive:
            kind = _KIND
        elif health is not None:
            kind = "external"
        else:
            kind = "stopped" if enabled() else "disabled"
        if not enabled():
            kind = "disabled"
        elif not running:
            kind = "failed" if _LAST_ERROR else "stopped"
        return {
            "enabled": enabled(),
            "running": running,
            "owned": owned,
            "kind": kind,                      # disabled/embedded/external/stopped/failed
            "port": port(),
            "url": base_url(),
            "panel_url": f"http://127.0.0.1:{port()}/",
            "pid": int(getattr(proc, "pid", 0) or 0) if owned else 0,
            "started_at": _STARTED_AT,
            "accounts": int((health or {}).get("accounts") or 0),
            "accounts_ready": int((health or {}).get("accounts_ready") or 0),
            "providers": list((health or {}).get("providers") or []),
            "error": _LAST_ERROR,
            "log": _CHILD_LOG,
        }


if atexit is not None:
    atexit.register(lambda: stop())
