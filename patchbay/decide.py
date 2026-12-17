"""失败决策（规格 §5.3）。

`plan()` 是**零 IO 纯函数**：同样入参必须返回完全相同的 dict，便于单测与
「前端渲染什么」和「后端做什么」共用同一份判断。

五层 layer：capture / transport / upstream / policy / user。
action 互斥穷尽：recover / retry / ask_user / stop / ignore。

注意：§5.3 的「硬约束②(action≠ignore 时 buttons 不得为空)」与同节结果表
（recover / retry 行按钮列为「—」）互相冲突。实现按结果表走：recover / retry
是后端自动动作，此刻不需要用户点；只有 ask_user / stop 必须有按钮兜底。
"""

# 五层定义（规格 §5.2）
LAYERS = ("capture", "transport", "upstream", "policy", "user")

# button id 全集（规格 §5.3）；`switch_model` 是按钮，不是 action
BUTTONS = {
    "retry_turn": "重试上一轮",
    "recover": "重新读取",
    "switch_model": "换个模型",
    "fold_now": "压缩前文并继续",
    "refresh": "刷新页面",
    "open_settings": "打开设置",
    "edit_prompt": "改说法重发",
    "switch_desktop": "切到 WorkBuddy 桌面端",
}

_RECOVER = "recover"
_RETRY = "retry"
_ASK = "ask_user"
_STOP = "stop"
_IGNORE = "ignore"

# 必须带按钮的 action（硬约束②的最小满足集，见模块 docstring）
_NEEDS_BUTTONS = (_ASK, _STOP)


def _out(action: str, message: str = "", buttons=None) -> dict:
    """统一出口：五键齐全，且约束①visible / ②buttons 不被绕过。"""
    if action == _IGNORE:
        return {"action": action, "visible": False, "message": "",
                "buttons": [], "counts_toward_breaker": False}
    btns = [{"id": bid, "label": BUTTONS.get(bid, bid)} for bid in (buttons or [])]
    if action in _NEEDS_BUTTONS:
        assert btns, f"action={action} 必须带按钮"
    return {"action": action, "visible": True, "message": message,
            "buttons": btns, "counts_toward_breaker": True}


def plan(layer: str, kind: str, driver: str, attempt: int) -> dict:
    """给一次失败决定下一步。

    layer   : capture / transport / upstream / policy / user
    kind    : error_kind 取值（timeout/extract_failed/client_unavailable/network/
              rate_limit/server_error/auth/bad_request/content_filter/too_long/cancelled）
    driver  : cdp:doubao / cdp:workbuddy / openai
    attempt : 本层已尝试次数，0 = 第一次失败
    """
    layer = str(layer or "").strip()
    kind = str(kind or "").strip()
    driver = str(driver or "").strip()
    try:
        attempt = int(attempt)
    except (TypeError, ValueError):
        attempt = 0
    if attempt < 0:
        attempt = 0
    cdp = driver.startswith("cdp")

    if layer == "user" or kind == "cancelled":
        return _out(_IGNORE)

    if layer == "capture":
        if cdp and attempt == 0:
            return _out(_RECOVER, "没抓到回答，正在重新读取页面…（最多 8 秒）")
        return _out(_ASK, "还是没读到回答，页面可能已异常",
                    ["retry_turn", "refresh"])

    if layer == "transport":
        if cdp:
            if attempt == 0:
                return _out(_RETRY, "客户端没开，正在拉起…")
            return _out(_ASK, "客户端拉不起来", ["refresh", "switch_model"])
        if attempt == 0:
            return _out(_RETRY, "网关连不上，重试一次…")
        return _out(_ASK, "网关连不上", ["open_settings", "retry_turn"])

    if layer == "upstream":
        if kind == "auth":
            return _out(_ASK, "密钥无效", ["open_settings"])
        if kind == "bad_request":
            return _out(_ASK, "请求被拒（模型名或参数不对）",
                        ["open_settings", "switch_model"])
        if kind == "rate_limit":
            if attempt < 3:
                return _out(_RETRY, "上游限流，1s/2s/4s 退避中…")
            return _out(_ASK, "上游一直在限流（>7s）",
                        ["retry_turn", "switch_model"])
        # server_error 及未知上游错误
        if attempt == 0:
            return _out(_RETRY, "上游 5xx，重试一次…")
        return _out(_ASK, "上游持续 5xx", ["retry_turn", "switch_model"])

    if layer == "policy":
        if kind == "too_long":
            # 具体字数由渲染层追加，保证 plan 本身仍是纯函数
            return _out(_ASK, "这段对话太长了，模型装不下",
                        ["switch_model", "fold_now"])
        if kind == "tool_limit":
            # 工具循环超过轮数上限：不再自动重试，交给人决定继续还是改说法
            return _out(_ASK, "工具调用次数已达上限", ["retry_turn", "edit_prompt"])
        return _out(_ASK, "被内容策略拦截", ["edit_prompt", "switch_model"])

    # 未知层：宁可让用户看到，也不要静默
    return _out(_ASK, "出现未识别的失败", ["retry_turn", "refresh"])


def breaker_limit(layer: str, kind: str = "") -> int:
    """同一槽位连续多少个非 ok 轮就停自动接力（规格 §5.3），0 = 不计入。

    §5.3 原文签名只有 layer，但 upstream 内部上限要按 kind 分叉（auth/bad_request=1，
    rate_limit/server_error=3），故 kind 为可选第二参；单参调用时 upstream 取 3。
    """
    layer = str(layer or "").strip()
    kind = str(kind or "").strip()
    if layer == "user":
        return 0
    if layer == "policy":
        return 1
    if layer == "upstream":
        if kind in ("auth", "bad_request"):
            return 1
        return 3
    if layer == "transport":
        return 3
    if layer == "capture":
        return 2
    return 3


def retry_target(button: str, driver: str) -> str:
    """「重试」按钮在当前 driver 下应该变成什么动作（规格 §5.7）。

    纯函数：前端拿到的按钮 id 不变，真正执行什么由这里按 driver 决定。

    - `retry_turn`：cdp（消息已经发进客户端）→ `recover` 只补抓，绝不重发；
      openai（幂等）→ `resend` 重新 POST。
    - `recover` / `refresh` / `edit_prompt` 与 driver 无关，原样返回。
    - 其余按钮（`switch_model` / `fold_now` / `open_settings`）是前端入口，
      后端不代劳，返回 `not_wired`。
    """
    bid = str(button or "").strip()
    drv = str(driver or "").strip()
    if bid == "retry_turn":
        return "resend" if drv == "openai" else "recover"
    if bid in ("recover", "refresh", "edit_prompt"):
        return bid
    return "not_wired"


FALLBACK = {
    "action": "ask_user",
    "visible": True,
    "message": "失败处置出错，请手动决定下一步",
    "buttons": [{"id": "retry_turn", "label": BUTTONS["retry_turn"]},
                {"id": "refresh", "label": BUTTONS["refresh"]}],
    "counts_toward_breaker": True,
}


def plan_safe(layer: str, kind: str, driver: str, attempt: int) -> dict:
    """`plan()` 的降级包装（规格 A30）。

    纯函数就应当不会抛；这里防的是调用方传进来的畸形值，以及将来有人往
    `plan()` 里塞了 IO 或断言。**任何异常都不许冒到主循环**。
    """
    try:
        got = plan(layer, kind, driver, attempt)
    except Exception:
        return dict(FALLBACK, buttons=[dict(b) for b in FALLBACK["buttons"]])
    if not isinstance(got, dict) or set(got) != {"action", "visible", "message",
                                                 "buttons", "counts_toward_breaker"}:
        return dict(FALLBACK, buttons=[dict(b) for b in FALLBACK["buttons"]])
    if not got.get("visible") and got.get("action") != "ignore":
        return dict(FALLBACK, buttons=[dict(b) for b in FALLBACK["buttons"]])
    return got

