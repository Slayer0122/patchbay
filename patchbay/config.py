"""Patchbay 集中配置：目录、端口、外部程序位置。

优先级：环境变量 > patchbay.local.json > 自动探测 / 默认值。
源码里不写死用户名和安装盘符；本机路径放在被 .gitignore 忽略的
patchbay.local.json 里。
"""
import json
import os
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
LOCAL_CONFIG = Path(os.environ.get("PB_CONFIG") or (ROOT / "patchbay.local.json"))


def _load_local() -> dict:
    try:
        data = json.loads(LOCAL_CONFIG.read_text(encoding="utf-8"))
        return data if isinstance(data, dict) else {}
    except Exception:
        return {}


_LOCAL = _load_local()


def _value(key: str, env: str, default=None, section: str = ""):
    """优先级：环境变量 > 本地配置 section 子对象 > 本地配置顶层 key > 默认值。"""
    v = os.environ.get(env)
    if v not in (None, ""):
        return v
    if section:
        sec = _LOCAL.get(section)
        if isinstance(sec, dict):
            v = sec.get(key)
            if v not in (None, ""):
                return v
    v = _LOCAL.get(key)
    if v not in (None, ""):
        return v
    return default


def _path(key: str, env: str, default: Path) -> Path:
    p = Path(str(_value(key, env, str(default)))).expanduser()
    # 相对路径统一按仓库根目录解析，避免从别处启动时落到当前工作目录
    return p if p.is_absolute() else (ROOT / p)


def _first_file(candidates) -> str:
    for p in candidates:
        try:
            if p and Path(p).is_file():
                return str(p)
        except Exception:
            continue
    return ""


def _find_edge() -> str:
    pf86 = os.environ.get("ProgramFiles(x86)") or r"C:\Program Files (x86)"
    pf = os.environ.get("ProgramFiles") or r"C:\Program Files"
    return _first_file([
        Path(pf86) / "Microsoft" / "Edge" / "Application" / "msedge.exe",
        Path(pf) / "Microsoft" / "Edge" / "Application" / "msedge.exe",
    ])


def _find_doubao() -> str:
    local = os.environ.get("LOCALAPPDATA") or ""
    pf = os.environ.get("ProgramFiles") or r"C:\Program Files"
    cands = []
    if local:
        cands += [
            Path(local) / "Doubao" / "Application" / "app" / "Doubao.exe",
            Path(local) / "Doubao" / "Application" / "Doubao.exe",
            Path(local) / "Programs" / "Doubao" / "Doubao.exe",
        ]
    cands.append(Path(pf) / "Doubao" / "Doubao.exe")
    return _first_file(cands)


def _find_workbuddy() -> str:
    local = os.environ.get("LOCALAPPDATA") or ""
    pf = os.environ.get("ProgramFiles") or r"C:\Program Files"
    cands = []
    if local:
        cands += [
            Path(local) / "Programs" / "WorkBuddy" / "WorkBuddy.exe",
            Path(local) / "WorkBuddy" / "WorkBuddy.exe",
        ]
    cands.append(Path(pf) / "WorkBuddy" / "WorkBuddy.exe")
    return _first_file(cands)


def _int(key: str, env: str, default: int, section: str = "") -> int:
    try:
        return int(_value(key, env, default, section=section))
    except (TypeError, ValueError):
        return int(default)


# ---------- 目录 ----------
RUNTIME_DIR = _path("runtime_dir", "PB_RUNTIME_DIR", ROOT / ".runtime")
WEB_DIR = ROOT / "web"

# ---------- 本地 UI / 组长凭据 ----------
UI_PORT = _int("ui_port", "PB_PORT", 8765)
LEADER_LABEL = str(_value("leader_label", "PB_LEADER_LABEL", "组长（Codex）"))
LEADER_TOKEN_FILE = _path("leader_token_file", "PB_LEADER_TOKEN_FILE",
                          RUNTIME_DIR / "leader_token")

# ---------- 豆包桌面端 ----------
DOUBAO_CDP_PORT = _int("doubao_cdp_port", "PB_DOUBAO_CDP_PORT", 9224)
DOUBAO_EXE = str(_value("doubao_exe", "PB_DOUBAO_EXE", "") or _find_doubao())

# ---------- 豆包网页版（自动化 Edge） ----------
EDGE_CDP_PORT = _int("edge_cdp_port", "PB_EDGE_CDP_PORT", 9222)
EDGE_PROFILE = _path("edge_profile", "PB_EDGE_PROFILE", RUNTIME_DIR / "edge-profile")
EDGE_URL = str(_value("edge_url", "PB_EDGE_URL", "https://www.doubao.com/chat/"))
EDGE_EXE = str(_value("edge_exe", "PB_EDGE_EXE", "") or _find_edge())

# ---------- WorkBuddy 桌面端 ----------
WORKBUDDY_CDP_PORT = _int("workbuddy_cdp_port", "PB_WORKBUDDY_CDP_PORT", 9223)
WORKBUDDY_EXE = str(_value("workbuddy_exe", "PB_WORKBUDDY_EXE", "") or _find_workbuddy())

# ---------- 内置模型（OpenAI 兼容接口，步 2.6 起） ----------
# 本地配置写在 patchbay.local.json 的 "builtin" 子对象里：
#   {"builtin": {"base_url": "...", "api_key_env": "PATCHBAY_LLM_KEY",
#                "model": "...", "timeout": 900}}
# base_url 为空 = 未配置，右槽默认仍是 cdp:workbuddy（见 SPEC §6.6）。
BUILTIN_BASE_URL = str(_value("base_url", "PB_BUILTIN_BASE_URL", "", section="builtin")
                       or _value("builtin_base_url", "PB_BUILTIN_BASE_URL", ""))
BUILTIN_KEY_ENV = str(_value("api_key_env", "PB_BUILTIN_KEY_ENV", "PATCHBAY_LLM_KEY",
                             section="builtin")
                      or _value("builtin_key_env", "PB_BUILTIN_KEY_ENV", "PATCHBAY_LLM_KEY"))
BUILTIN_MODEL = str(_value("model", "PB_BUILTIN_MODEL", "", section="builtin")
                    or _value("builtin_model", "PB_BUILTIN_MODEL", ""))
BUILTIN_TIMEOUT = _int("timeout", "PB_BUILTIN_TIMEOUT", 900, section="builtin")
if not _value("timeout", "PB_BUILTIN_TIMEOUT", "", section="builtin"):
    BUILTIN_TIMEOUT = _int("builtin_timeout", "PB_BUILTIN_TIMEOUT", BUILTIN_TIMEOUT)
# 模型清单：[{"id": "...", "name": "显示名（可空）"}]。精简版只存 id 与显示名；
# 主界面顶部的模型下拉只从这份清单里选。旧配置没有 models（空）时保持旧行为：
# 顶部回退到上游探测的完整列表；在配置弹窗保存一份清单后才只列清单里的模型。
BUILTIN_MODELS = []
for _m in ((_LOCAL.get("builtin") or {}).get("models")
           if isinstance(_LOCAL.get("builtin"), dict) else []) or []:
    if isinstance(_m, str):
        _m = {"id": _m}
    if isinstance(_m, dict) and str(_m.get("id") or "").strip():
        BUILTIN_MODELS.append({"id": str(_m["id"]).strip(),
                               "name": str(_m.get("name") or "").strip()})
if not BUILTIN_MODEL and BUILTIN_MODELS:
    BUILTIN_MODEL = BUILTIN_MODELS[0]["id"]
# 两槽各自的活动模型：{"doubao": "...", "workbuddy": "..."}（只有走内置 harness 的槽位用）。
# 没有配的槽位回落到 builtin.model；旧配置没有这个对象时两槽都回落到 builtin.model。
BUILTIN_LANE_MODELS = {}
_builtin_sec = _LOCAL.get("builtin") if isinstance(_LOCAL.get("builtin"), dict) else {}
_raw_lane_models = _builtin_sec.get("lane_models") if isinstance(
    _builtin_sec.get("lane_models"), dict) else {}
for _ln in ("doubao", "workbuddy"):
    _mv = str(_raw_lane_models.get(_ln) or "").strip()
    if _mv:
        BUILTIN_LANE_MODELS[_ln] = _mv

# ---------- 内置反代网关（可选，默认关闭；SPEC §6.7） ----------
# patchbay.local.json 的 "gateway" 子对象，或 PB_GATEWAY_* 环境变量：
#   {"gateway": {"enabled": false, "port": 8788, "data_dir": ".runtime/gateway"}}
# enabled=false（默认）：启动时不拉起网关，行为与未内置时一致。
GATEWAY_ENABLED = str(_value("enabled", "PB_GATEWAY_ENABLED", "0", section="gateway")
                      or "0").strip().lower() in ("1", "true", "yes", "on")
GATEWAY_PORT = _int("port", "PB_GATEWAY_PORT", 8788, section="gateway")
GATEWAY_DATA_DIR = _path("data_dir", "PB_GATEWAY_DATA_DIR",
                         RUNTIME_DIR / "gateway")

# ---------- 内置 harness 工具集（M1/M2，默认关闭） ----------
# patchbay.local.json 的 "tools" 子对象，或 PB_TOOLS_* 环境变量：
#   {"tools": {"enabled": false, "approval": "ask", "workspace": ".",
#              "max_rounds": 20, "shell_timeout": 120, "approval_timeout": 300}}
# enabled=false（默认）：不向模型发送 tools，行为与纯文本版本一致。
TOOLS_ENABLED = str(_value("enabled", "PB_TOOLS_ENABLED", "0", section="tools")
                    or "0").strip().lower() in ("1", "true", "yes", "on")
TOOLS_WORKSPACE = _path("workspace", "PB_TOOLS_WORKSPACE", ROOT)
TOOLS_APPROVAL = str(_value("approval", "PB_TOOLS_APPROVAL", "ask", section="tools")
                     or "ask").strip().lower()
if TOOLS_APPROVAL not in ("ask", "auto", "deny"):
    TOOLS_APPROVAL = "ask"
TOOLS_MAX_ROUNDS = _int("max_rounds", "PB_TOOLS_MAX_ROUNDS", 20, section="tools")
TOOLS_SHELL_TIMEOUT = _int("shell_timeout", "PB_TOOLS_SHELL_TIMEOUT", 120, section="tools")
TOOLS_APPROVAL_TIMEOUT = _int("approval_timeout", "PB_TOOLS_APPROVAL_TIMEOUT", 300,
                              section="tools")
# 联网搜索（web_search）：provider / 搜索服务地址 / 存放 API key 的环境变量名
#   {"tools": {"search_provider": "tavily", "search_key_env": "PATCHBAY_SEARCH_KEY",
#              "search_endpoint": "", "search_timeout": 15}}
TOOLS_SEARCH_PROVIDER = str(_value("search_provider", "PB_TOOLS_SEARCH_PROVIDER", "",
                                   section="tools") or "").strip().lower()
TOOLS_SEARCH_ENDPOINT = str(_value("search_endpoint", "PB_TOOLS_SEARCH_ENDPOINT", "",
                                   section="tools") or "").strip()
TOOLS_SEARCH_KEY_ENV = str(_value("search_key_env", "PB_TOOLS_SEARCH_KEY_ENV",
                                  "PATCHBAY_SEARCH_KEY", section="tools")
                           or "PATCHBAY_SEARCH_KEY").strip()
TOOLS_SEARCH_TIMEOUT = _int("search_timeout", "PB_TOOLS_SEARCH_TIMEOUT", 15,
                            section="tools")

# ---------- runs/ 保留策略（SPEC §4.7；只提示与手动清理，不自动删） ----------
RUNS_KEEP_DAYS = _int("runs_keep_days", "PB_RUNS_KEEP_DAYS", 90)
RUNS_KEEP_GB = _int("runs_keep_gb", "PB_RUNS_KEEP_GB", 2)
RUNS_PROTECT_DAYS = _int("runs_protect_days", "PB_RUNS_PROTECT_DAYS", 7)
