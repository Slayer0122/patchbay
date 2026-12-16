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
    layer: str = ""      # 失败层级（规格 §5.2）：capture/transport/upstream/policy/user


class Adapter:
    name = "base"

    # ---------- 能力声明（规格 §3.4）----------
    # 这些是「driver 能不能做某件事」的静态声明，不靠 hasattr 现判：
    # 新 driver 少写一个方法时，必须在下面显式关掉能力，否则会在调用点静默降级。
    kind = "cdp"            # "cdp" | "openai"
    has_sessions = True     # 有没有「客户端会话」这个概念（能问会话 / 切会话 / 列会话）
    can_recover = True      # 失败后能不能从「已发出但没读到」里补抓（CDP 专属）

    def ask(self, prompt: str, timeout: int = 120, on_progress=None, should_stop=None) -> Turn:
        raise NotImplementedError

    @staticmethod
    def now() -> str:
        return time.strftime("%Y-%m-%dT%H:%M:%S")


def error_kind_of(status: str, reason: str = "") -> str:
    """把适配器失败翻译成统一 error_kind，供 UI 提示与重试决策使用。

    CDP 侧只可能产出两类：`timeout`，以及客户端/页面不可用（`client_unavailable`）。
    `rate_limit` / `auth` 只会由网关给出，这里不编；用户主动停止归 `cancelled`（规格 §14 第 4 条）。
    职责已收窄：只做 CDP 兜底，失败层级由 driver 自己上报，缺省时用 `layer_of` 推算。
    """
    s = str(status or "").strip().lower()
    if s == "timeout":
        return "timeout"
    if s == "interrupted":
        return "cancelled"
    return "client_unavailable"


def layer_of(status: str, reason: str = "") -> str:
    """兜底推 failure layer（规格 §5.1）。

    只在调用点没显式给 layer 时使用；driver 内部能判准的地方应直接传 layer。
    规则写死，不做启发式猜测：用户停 = user，读不到 = capture，其余 = upstream。
    """
    s = str(status or "").strip().lower()
    r = str(reason or "")
    if s == "interrupted":
        return "user"
    if s == "timeout":
        return "capture"
    if "client_unavailable" in r:
        return "transport"
    return "upstream"
