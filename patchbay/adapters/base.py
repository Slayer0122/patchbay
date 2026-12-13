"""回合对象与适配器基类。"""

import time
from dataclasses import dataclass, field


@dataclass
class Turn:
    id: str
    agent: str
    prompt: str
    output: str
    status: str          # ok / timeout / error / interrupted
    started_at: str
    ended_at: str
    duration_ms: int
    raw_ref: str = ""
    extra: dict = field(default_factory=dict)
    # 契约字段：必须带默认值，否则每条失败路径都要改（_fail 是必经之地）
    usage: dict | None = None
    finish_reason: str = ""
    error_kind: str = ""


class Adapter:
    name = "base"

    def ask(self, prompt: str, timeout: int = 120, on_progress=None, should_stop=None) -> Turn:
        raise NotImplementedError

    @staticmethod
    def now() -> str:
        return time.strftime("%Y-%m-%dT%H:%M:%S")


def error_kind_of(status: str, reason: str = "") -> str:
    """把适配器失败翻译成统一 error_kind，供 UI 提示与重试决策使用。

    CDP 侧只可能产出两类：`timeout`，以及客户端/页面不可用（`client_unavailable`）。
    `rate_limit` / `auth` 只会由网关给出，这里不编；用户主动停止不算失败，留空。
    """
    s = str(status or "").strip().lower()
    if s == "timeout":
        return "timeout"
    if s == "interrupted":
        return ""
    return "client_unavailable"
