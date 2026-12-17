"""内置 harness 的本地工具集（M1/M2）。

- 只有 `openai` driver 且 `tools.enabled=true` 时才启用；
- M1：read / glob / grep；M2：write / edit / shell（需审批）；网页：web_fetch / web_search（只读）
- MCP、Skills 不在本包，后续阶段（M3/M4）再做。

入口：
    patchbay.tools.runtime.ToolRuntime(workspace, policy=..., approval=..., ...)
"""
from .runtime import ToolRuntime, tools_status  # noqa: F401
