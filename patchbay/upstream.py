"""上游端点：配置读取、只读探活、长度错误词表与错误分类（SPEC §4.6 R1 / §5.2 / §6）。

约束：
- 只读探测（GET /models，超时 1s），不托管、不拉起任何网关进程；
- 密钥只从环境变量读（变量名由 builtin.api_key_env 指定），不落盘、不打日志；
- 词表匹配大小写不敏感；分类结果直接是 (layer, error_kind)。
"""
from __future__ import annotations

import os

import requests

from . import config

# §4.6 R1：上游 400/422 且命中这些字样 → policy / too_long
TOO_LONG_WORDS = (
    "context_length",
    "context length",
    "maximum context",
    "too long",
    "max_tokens",
    "token limit",
    "reduce the length",
    "exceeds",
    "too many tokens",
    "prompt is too long",
    "input is too long",
    "context window",
    "maximum number of tokens",
)

# 内容策略类拒绝（HTTP 400/422 时参考）
CONTENT_FILTER_WORDS = (
    "content_filter",
    "content_filtered",
    "content policy",
    "content_policy",
    "policy violation",
    "safety",
)


def _gateway_on() -> bool:
    """内置反代网关是否启用（配置层，不触发任何 IO/拉起）。"""
    try:
        from .gateway import enabled as _gw_enabled
        return bool(_gw_enabled())
    except Exception:
        return False


def settings() -> dict:
    """当前配置快照（每次读取 config 属性，便于测试/热替换）。

    内置反代网关启用时：base_url 若未显式配置（或仍是空的），自动指向
    本机内置网关；显式配了别的上游时仍尊重配置。密钥仍只从环境变量读。
    """
    base = str(getattr(config, "BUILTIN_BASE_URL", "") or "").strip().rstrip("/")
    if _gateway_on():
        # 显式启用了内置反代网关：默认让内置 harness 使用它；如果用户显式配了
        # 另外的 base_url，仍尊重用户配置（内置网关只是可选的一层）
        if not base or base == _gateway_base_url():
            base = _gateway_base_url()
    return {
        "base_url": base,
        "api_key_env": (str(getattr(config, "BUILTIN_KEY_ENV", "") or "PATCHBAY_LLM_KEY").strip()
                        or "PATCHBAY_LLM_KEY"),
        "model": str(getattr(config, "BUILTIN_MODEL", "") or "").strip(),
        "timeout": int(getattr(config, "BUILTIN_TIMEOUT", 0) or 0),
    }


def _gateway_base_url() -> str:
    from . import gateway as _gw
    return f"http://127.0.0.1:{_gw.port()}/v1"


def configured() -> bool:
    """base_url 非空即视为配了上游（与 store._builtin_configured 同口径）。"""
    return bool(settings()["base_url"])


def api_key(env_name: str = "") -> str:
    name = (str(env_name or "").strip() or settings()["api_key_env"])
    return (os.environ.get(name) or "").strip()


def auth_headers(env_name: str = "") -> dict:
    key = api_key(env_name)
    return {"Authorization": f"Bearer {key}"} if key else {}


def chat_url(base_url: str = "") -> str:
    base = (str(base_url or "").strip() or settings()["base_url"]).rstrip("/")
    return base + "/chat/completions" if base else ""


def models_url(base_url: str = "") -> str:
    base = (str(base_url or "").strip() or settings()["base_url"]).rstrip("/")
    return base + "/models" if base else ""


def probe(base_url: str = "", timeout: float = 1.0, env_name: str = ""):
    """只读探活 GET {base_url}/models；200 返回模型 id 列表，其它一律 None。

    失败不是错误：调用方（启动探测）静默忽略。
    """
    url = models_url(base_url)
    if not url:
        return None
    try:
        resp = requests.get(url, headers=auth_headers(env_name), timeout=timeout)
        if getattr(resp, "status_code", 0) != 200:
            return None
        data = resp.json()
    except Exception:
        return None
    items = data.get("data") if isinstance(data, dict) else None
    if not isinstance(items, list):
        return None
    out = []
    for it in items:
        if isinstance(it, dict) and it.get("id"):
            out.append(str(it["id"]))
        elif isinstance(it, str) and it:
            out.append(it)
    return out


def configured_models():
    """已配置的模型清单 [{"id", "name"}]（规范化、去重）。

    优先读 config.BUILTIN_MODELS（patchbay.local.json 的 builtin.models）。
    清单为空（旧配置没配过清单）时返回 []，调用方回退到上游探测的完整列表。
    清单非空时当前活动模型必须出现在里面：若没有它（外部改写），把它补到最前面，
    免得下拉里看不到当前值。
    """
    raw = getattr(config, "BUILTIN_MODELS", None) or []
    out = []
    seen = set()
    if isinstance(raw, list):
        for it in raw:
            if isinstance(it, str):
                it = {"id": it}
            if not isinstance(it, dict):
                continue
            mid = str(it.get("id") or "").strip()
            if not mid or mid in seen:
                continue
            seen.add(mid)
            out.append({"id": mid, "name": str(it.get("name") or "").strip()})
    cur = str(getattr(config, "BUILTIN_MODEL", "") or "").strip()
    if out and cur and cur not in seen:
        out.insert(0, {"id": cur, "name": ""})
    return out


def lane_model(lane: str) -> str:
    """某个槽位当前生效的模型：builtin.lane_models[lane] 优先，没有则回落 builtin.model。"""
    lm = getattr(config, "BUILTIN_LANE_MODELS", None)
    if isinstance(lm, dict):
        m = str(lm.get(str(lane or "")) or "").strip()
        if m:
            return m
    return settings()["model"]


def available_models(timeout: float = 8.0):
    """「获取可用模型」：GET {base_url}/models，返回 [{"id", "name"}]；失败 None。

    与启动探测 probe() 的区别：超时更长、带回上游给的显示名（没有则空串），
    供配置弹窗勾选加入模型清单。只读，不改任何配置。
    """
    url = models_url()
    if not url:
        return None
    try:
        resp = requests.get(url, headers=auth_headers(), timeout=timeout)
        if getattr(resp, "status_code", 0) != 200:
            return None
        data = resp.json()
    except Exception:
        return None
    items = data.get("data") if isinstance(data, dict) else None
    if not isinstance(items, list):
        return None
    out = []
    seen = set()
    for it in items:
        if isinstance(it, dict) and it.get("id"):
            mid = str(it["id"])
            if mid in seen:
                continue
            seen.add(mid)
            name = it.get("name")
            name = name.strip() if isinstance(name, str) else ""
            out.append({"id": mid, "name": "" if name == mid else name})
        elif isinstance(it, str) and it and it not in seen:
            seen.add(it)
            out.append({"id": it, "name": ""})
    return out


def looks_too_long(text: str) -> bool:
    low = str(text or "").lower()
    return any(w in low for w in TOO_LONG_WORDS)


def looks_content_filter(text: str) -> bool:
    low = str(text or "").lower()
    return any(w in low for w in CONTENT_FILTER_WORDS)


def error_message(body) -> str:
    """从上游错误体里尽量提取一句可读的错误信息。"""
    if isinstance(body, dict):
        err = body.get("error")
        if isinstance(err, dict):
            for key in ("message", "msg", "code"):
                if err.get(key):
                    return str(err[key])[:500]
        elif err:
            return str(err)[:500]
        for key in ("message", "msg", "detail"):
            if body.get(key):
                return str(body[key])[:500]
        return ""
    text = str(body or "").strip()
    if not text:
        return ""
    try:
        import json
        obj = json.loads(text)
    except Exception:
        return text[:500]
    return error_message(obj) or text[:500]


def classify_http(status, body_text="") -> tuple[str, str]:
    """把上游 HTTP 状态 + 错误体映射成 (layer, error_kind)（SPEC §5.2）。"""
    try:
        code = int(status)
    except (TypeError, ValueError):
        code = 0
    text = error_message(body_text)
    low = text.lower()
    if code in (400, 422) and looks_too_long(low):
        return "policy", "too_long"
    if code in (400, 422) and looks_content_filter(low):
        return "policy", "content_filter"
    if code in (401, 403):
        return "upstream", "auth"
    if code == 429:
        return "upstream", "rate_limit"
    if code in (408, 504):
        return "upstream", "timeout"
    if code >= 500:
        return "upstream", "server_error"
    if 400 <= code < 500:
        return "upstream", "bad_request"
    return "upstream", "server_error"
