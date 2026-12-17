"""Agent 工具循环（M1/M2）：请求带 tools → 解析 tool_calls → 审批/执行 → 回填 → 再请求。

不直接发 HTTP：由适配器注入单次请求函数 `call_model(messages, tools)`
（`OpenAIAdapter.complete`）。循环本身只依赖工具集、审批回调与取消信号。
"""
from __future__ import annotations

import json
import os
import time

from .guard import Workspace, truncate
from .local import READONLY_TOOLS, TOOL_DEFS, call_tool


def _merge_usage(total: dict, u):
    if not isinstance(u, dict):
        return
    for k in ("prompt_tokens", "completion_tokens", "total_tokens"):
        v = u.get(k)
        if isinstance(v, (int, float)) and not isinstance(v, bool):
            total[k] = int(total.get(k, 0) or 0) + int(v)
    pc = u.get("prompt_chars")
    if isinstance(pc, (int, float)) and not isinstance(pc, bool):
        if not total.get("_pc_set"):
            total["prompt_chars"] = int(pc)
            total["_pc_set"] = True


def _strip_private(usage: dict) -> dict:
    return {k: v for k, v in (usage or {}).items() if not k.startswith("_")}


class ToolRuntime:
    """一次回合内的工具循环；`run()` 返回与适配器错误结构兼容的 dict。"""

    def __init__(self, workspace, *, approval: str = "ask", max_rounds: int = 20,
                 shell_timeout: int = 120, approver=None, should_stop=None,
                 on_progress=None, tools=None):
        self.workspace = workspace if isinstance(workspace, Workspace) else Workspace(workspace)
        self.approval = str(approval or "ask").strip().lower()
        self.max_rounds = max(1, int(max_rounds or 20))
        self.shell_timeout = max(1, int(shell_timeout or 120))
        self.approver = approver
        self.should_stop = should_stop
        self.on_progress = on_progress
        self.tool_defs = list(tools or TOOL_DEFS)

    def _emit(self, **kw):
        if not self.on_progress:
            return
        try:
            self.on_progress({"phase": "tool", "source": "tool", **kw})
        except Exception:
            pass

    def _stopped(self) -> bool:
        try:
            return bool(self.should_stop and self.should_stop())
        except Exception:
            return False

    def _decide_approval(self, name: str, args: dict, call_id: str) -> str:
        if name in READONLY_TOOLS:
            return "auto"
        if self.approval == "auto":
            return "auto"
        if self.approval == "deny":
            return "policy"
        if not self.approver:
            return "denied"
        try:
            got = self.approver(name, args, call_id)
        except Exception:
            got = "deny"
        ok = str(got or "").strip().lower() in ("approve", "approved", "allow", "allowed",
                                                "yes", "true", "ok")
        return "approved" if ok else "denied"

    def run(self, messages, call_model, *, model: str = "") -> dict:
        msgs = []
        for m in messages or []:
            if isinstance(m, dict):
                msgs.append(dict(m))
        trace = []
        total_usage: dict = {}
        rounds = 0
        last_request_id = ""
        while True:
            if self._stopped():
                return {"status": "interrupted", "content": "", "trace": trace,
                        "usage": _strip_private(total_usage), "model": model,
                        "layer": "user", "error_kind": "cancelled",
                        "reason": "用户停止"}
            if rounds >= self.max_rounds:
                return {"status": "error", "content": "", "trace": trace,
                        "usage": _strip_private(total_usage), "model": model,
                        "layer": "policy", "error_kind": "tool_limit",
                        "reason": f"工具调用超过上限（{self.max_rounds} 轮）",
                        "request_id": last_request_id}
            rounds += 1
            self._emit(label="模型正在思考…", round=rounds, calls=[])
            res = call_model(msgs, self.tool_defs)
            if not isinstance(res, dict):
                res = {"status": "error", "layer": "upstream",
                       "error_kind": "server_error", "reason": "上游响应格式异常"}
            _merge_usage(total_usage, res.get("usage"))
            if res.get("request_id"):
                last_request_id = str(res["request_id"])
            if res.get("status") != "ok":
                out = dict(res)
                out["trace"] = trace
                out["usage"] = _strip_private(total_usage)
                out["model"] = model
                out.setdefault("content", "")
                return out
            content = str(res.get("content") or "")
            tcs = res.get("tool_calls") or []
            if not tcs:
                if not content.strip():
                    return {"status": "error", "content": "", "trace": trace,
                            "usage": _strip_private(total_usage), "model": model,
                            "layer": "upstream", "error_kind": "server_error",
                            "reason": "上游返回空内容",
                            "request_id": last_request_id}
                return {"status": "ok", "content": content, "trace": trace,
                        "usage": _strip_private(total_usage), "model": model,
                        "finish_reason": str(res.get("finish_reason") or ""),
                        "request_id": last_request_id, "rounds": rounds,
                        "tools_used": any(t.get("status") == "ok" for t in trace)}
            assistant = {"role": "assistant", "content": content}
            calls = []
            for i, tc in enumerate(tcs):
                if not isinstance(tc, dict):
                    continue
                cid = str(tc.get("id") or f"call_{rounds}_{i}")
                fn = tc.get("function") if isinstance(tc.get("function"), dict) else {}
                name = str(fn.get("name") or tc.get("name") or "").strip()
                raw_args = fn.get("arguments")
                if raw_args is None:
                    raw_args = tc.get("arguments")
                if isinstance(raw_args, dict):
                    args_text = json.dumps(raw_args, ensure_ascii=False)
                else:
                    args_text = str(raw_args or "{}")
                calls.append({"id": cid, "name": name, "arguments": args_text})
            assistant["tool_calls"] = [
                {"id": c["id"], "type": "function",
                 "function": {"name": c["name"], "arguments": c["arguments"]}}
                for c in calls
            ]
            msgs.append(assistant)
            labels = []
            for c in calls:
                cid, name, args_text = c["id"], c["name"], c["arguments"]
                t_start = time.time()
                args = {}
                parse_err = ""
                try:
                    parsed = json.loads(args_text) if args_text.strip() else {}
                    if isinstance(parsed, dict):
                        args = parsed
                    else:
                        parse_err = "工具参数必须是 JSON 对象"
                except Exception as exc:
                    parse_err = f"工具参数不是合法 JSON：{exc}"
                approval = "n/a"
                if parse_err:
                    result = json.dumps({"ok": False, "error": parse_err},
                                        ensure_ascii=False)
                    status = "error"
                else:
                    approval = self._decide_approval(name, args, cid)
                    if approval == "denied" or approval == "policy":
                        result = json.dumps(
                            {"ok": False,
                             "error": f"用户未批准工具 {name} 的调用；"
                                      "不要假设操作已执行，可说明情况或改用只读工具"},
                            ensure_ascii=False)
                        status = "denied"
                    else:
                        self._emit(label=f"执行工具 {name}…", round=rounds,
                                   calls=[name], tool=name, tool_call_id=cid)
                        result = call_tool(self.workspace, name, args,
                                           shell_timeout=self.shell_timeout)
                        try:
                            status = "ok" if json.loads(result).get("ok") else "error"
                        except Exception:
                            status = "ok"
                msgs.append({"role": "tool", "tool_call_id": cid, "content": result})
                err_msg = ""
                if status != "ok":
                    try:
                        err_msg = str(json.loads(result).get("error") or "")[:300]
                    except Exception:
                        err_msg = ""
                trace.append({
                    "id": cid, "tool": name, "args": truncate(args_text, 1000),
                    "status": status, "approval": approval,
                    "result_preview": truncate(result, 600),
                    "duration_ms": int((time.time() - t_start) * 1000),
                    "round": rounds, "error": err_msg,
                })
                labels.append(name)
                if self._stopped():
                    return {"status": "interrupted", "content": "", "trace": trace,
                            "usage": _strip_private(total_usage), "model": model,
                            "layer": "user", "error_kind": "cancelled",
                            "reason": "用户停止"}
            self._emit(label="模型正在思考…", round=rounds, calls=labels)


def tools_status() -> dict:
    """给 `/api/state` / `/api/tools` 的工具集状态快照（不含敏感信息）。"""
    try:
        from .. import config
        return {
            "enabled": bool(getattr(config, "TOOLS_ENABLED", False)),
            "approval": str(getattr(config, "TOOLS_APPROVAL", "ask") or "ask"),
            "workspace": str(getattr(config, "TOOLS_WORKSPACE", "") or ""),
            "max_rounds": int(getattr(config, "TOOLS_MAX_ROUNDS", 20) or 20),
            "shell_timeout": int(getattr(config, "TOOLS_SHELL_TIMEOUT", 120) or 120),
            "approval_timeout": int(getattr(config, "TOOLS_APPROVAL_TIMEOUT", 300) or 300),
            "readonly_tools": list(READONLY_TOOLS),
            "approval_tools": ["write", "edit", "shell"],
            "web": {
                "fetch": True,
                "search": {
                    "provider": str(getattr(config, "TOOLS_SEARCH_PROVIDER", "") or ""),
                    "key_env": str(getattr(config, "TOOLS_SEARCH_KEY_ENV", "")
                                   or "PATCHBAY_SEARCH_KEY"),
                    "key_set": bool(os.environ.get(
                        str(getattr(config, "TOOLS_SEARCH_KEY_ENV", "")
                            or "PATCHBAY_SEARCH_KEY"))),
                    "endpoint": str(getattr(config, "TOOLS_SEARCH_ENDPOINT", "") or ""),
                    "timeout": int(getattr(config, "TOOLS_SEARCH_TIMEOUT", 15) or 15),
                },
            },
        }
    except Exception as exc:
        return {"enabled": False, "error": str(exc)}
