"""OpenAI 兼容 chat completions 适配器（内置 driver，SPEC §3.1 / §6 / §7）。

边界：只发 HTTP，不碰 CDP、不碰 store。上下文由调用方（`pb_web._ask_now`）负责。
- 只实现 POST {base_url}/chat/completions（§6.3）；
- `timeout` / `on_progress` / `should_stop` 三个入参都接；
- 用 `stream=True` 做首包探测，但正文攒完整再返回（交接标记要等完整才能解析）；
- 8 秒没首包只把进度改成「等待响应（较慢）」，不掐断请求；
- 200 但 content 与 tool_calls 都为空 → `layer=upstream` / `error_kind=server_error`（§5.2 / S1）；
- `complete()` 是单次请求（不跑循环），带 `tools` 时同时累积 `tool_calls` 增量；
  Agent 工具循环在 `patchbay.tools.runtime.ToolRuntime`，`ask()` 保持纯文本单轮兼容。
"""
from __future__ import annotations

import json
import threading
import time

import requests

from .. import upstream
from .base import Adapter, Turn

SLOW_FIRST_CHUNK_SECONDS = 8.0


def _messages_of(prompt):
    """prompt 可以是单轮字符串，也可以是 build_view() 产出的 messages 列表。"""
    if isinstance(prompt, (list, tuple)):
        msgs = []
        for m in prompt:
            if not isinstance(m, dict):
                continue
            role = str(m.get("role") or "user")
            if role not in ("system", "user", "assistant", "tool"):
                role = "user"
            item = {"role": role, "content": str(m.get("content") or "")}
            if role == "assistant" and isinstance(m.get("tool_calls"), list):
                item["tool_calls"] = m["tool_calls"]
            if role == "tool" and m.get("tool_call_id"):
                item["tool_call_id"] = str(m["tool_call_id"])
            msgs.append(item)
        if msgs:
            return msgs
    return [{"role": "user", "content": str(prompt or "")}]


def _clean_tool_calls(raw) -> list:
    """把累积的 tool_calls（按 index 聚合，或完整 message 的列表）规整成列表。"""
    if isinstance(raw, dict):
        raw = [raw[k] for k in sorted(raw)]
    out = []
    for tc in raw or []:
        if not isinstance(tc, dict):
            continue
        fn = tc.get("function")
        fn = fn if isinstance(fn, dict) else {}
        args = fn.get("arguments")
        if args is None:
            args = tc.get("arguments")
        if isinstance(args, dict):
            args = json.dumps(args, ensure_ascii=False)
        name = str(fn.get("name") or tc.get("name") or "")
        if not name:
            continue
        out.append({"id": str(tc.get("id") or f"call_{len(out)}"),
                    "type": "function",
                    "function": {"name": name, "arguments": str(args or "")}})
    return out


class OpenAIAdapter(Adapter):
    name = "openai"          # 实例会被换成槽位名（doubao / workbuddy）
    kind = "openai"
    has_sessions = False
    can_recover = False

    def __init__(self, name: str = "workbuddy"):
        if name in ("doubao", "workbuddy"):
            self.name = name
        self.default_timeout = 900

    # ---------- 状态 ----------
    def ready(self):
        s = upstream.settings()
        if not s["base_url"]:
            return False, "内置模型未配置：缺少 builtin.base_url"
        if not upstream.lane_model(self.name):
            return False, "内置模型未配置：缺少模型（builtin.model / builtin.lane_models）"
        return True, "ok"

    def current_model(self):
        return upstream.lane_model(self.name)

    def models(self):
        model = upstream.lane_model(self.name)
        return [model] if model else []

    # ---------- 工具 ----------
    def _turn(self, t0, t0_ts, prompt_text, *, output="", status="ok",
              finish_reason="", usage=None, error_kind="", layer="",
              reason="", request_id="", model="", extra=None):
        ext = {"reason": reason} if reason else {}
        if model:
            ext["model"] = model
        if request_id:
            ext["request_id"] = request_id
        if extra:
            ext.update(extra)
        return Turn(
            id="", agent=self.name, prompt=prompt_text, output=output,
            status=status,
            started_at=t0, ended_at=time.strftime("%Y-%m-%dT%H:%M:%S"),
            duration_ms=int((time.time() - t0_ts) * 1000),
            raw_ref="", extra=ext, usage=usage, finish_reason=finish_reason,
            error_kind=error_kind, layer=layer,
        )

    @staticmethod
    def _prompt_text(messages) -> str:
        if len(messages) == 1 and messages[0].get("role") == "user":
            return str(messages[0].get("content") or "")
        return "\n\n".join(f"[{m['role']}]\n{m.get('content', '')}"
                           for m in messages)

    def _fail(self, t0, t0_ts, prompt_text, reason, *, layer="upstream",
              error_kind="server_error", request_id="", model="", usage=None):
        return self._turn(
            t0, t0_ts, prompt_text, status="error", output="", usage=usage,
            layer=layer, error_kind=error_kind, reason=reason,
            request_id=request_id, model=model,
        )

    def _interrupted(self, t0, t0_ts, prompt_text, usage=None, model=""):
        return self._turn(
            t0, t0_ts, prompt_text, status="interrupted", output="",
            usage=usage, layer="user", error_kind="cancelled",
            reason="用户停止", model=model,
        )

    # ---------- 单次请求（含 tool_calls 累积） ----------
    def complete(self, messages, *, tools=None, model=None, timeout: int = 0,
                 on_progress=None, should_stop=None) -> dict:
        """发一次 POST /chat/completions，返回协议无关的 dict。

        - 成功：{"status": "ok", "content", "tool_calls", "finish_reason",
                 "usage", "model", "request_id"}
        - 失败：{"status": "error", "layer", "error_kind", "reason", "usage", ...}
        - 中断：{"status": "interrupted", ...}
        `tools` 为空时请求体与纯文本版本完全一致（不多带字段）。
        """
        t0_ts = time.time()
        messages = _messages_of(messages)
        prompt_chars = sum(len(str(m.get("content") or "")) for m in messages)
        cfg = upstream.settings()
        base_url = cfg["base_url"]
        model = str(model or "").strip() or upstream.lane_model(self.name)
        timeout = int(timeout or self.default_timeout or cfg.get("timeout") or 900)
        usage = {"prompt_chars": prompt_chars}

        def emit(p):
            if on_progress:
                try:
                    on_progress(p)
                except Exception:
                    pass

        def stopped():
            return bool(should_stop and should_stop())

        def fail(reason, *, layer="upstream", error_kind="server_error",
                 request_id=""):
            return {"status": "error", "content": "", "tool_calls": [],
                    "finish_reason": "", "usage": usage, "model": model,
                    "request_id": request_id, "layer": layer,
                    "error_kind": error_kind, "reason": reason}

        if not base_url:
            return fail("内置模型未配置：缺少 builtin.base_url",
                        error_kind="bad_request")
        if not model:
            return fail("内置模型未配置：缺少 builtin.model",
                        error_kind="bad_request")
        if stopped():
            return {"status": "interrupted", "content": "", "tool_calls": [],
                    "finish_reason": "", "usage": usage, "model": model,
                    "request_id": "", "layer": "user", "error_kind": "cancelled",
                    "reason": "用户停止"}

        url = upstream.chat_url(base_url)
        headers = {"Content-Type": "application/json",
                   "Accept": "text/event-stream"}
        headers.update(upstream.auth_headers(cfg["api_key_env"]))
        payload = {"model": model, "messages": messages, "stream": True}
        if tools:
            payload["tools"] = list(tools)

        first_chunk = threading.Event()
        finished = threading.Event()

        def slow_watch():
            if not first_chunk.wait(SLOW_FIRST_CHUNK_SECONDS):
                if not finished.is_set():
                    emit({"phase": "thinking", "label": "等待响应（较慢）",
                          "step": "", "steps": [], "source": "stream",
                          "elapsed_ms": int((time.time() - t0_ts) * 1000)})

        watcher = threading.Thread(target=slow_watch, daemon=True)
        watcher.start()
        resp = None
        content_parts = []
        tool_calls_acc = {}
        finish_reason = ""
        request_id = ""
        upstream_usage = None

        def first_packet():
            if not first_chunk.is_set():
                first_chunk.set()
                emit({"phase": "thinking", "label": "正在生成",
                      "step": "", "steps": [], "source": "stream",
                      "elapsed_ms": int((time.time() - t0_ts) * 1000)})

        def take_tool_delta(delta):
            for tc in (delta.get("tool_calls") or []):
                if not isinstance(tc, dict):
                    continue
                idx = tc.get("index")
                if not isinstance(idx, int):
                    if tc.get("id"):
                        for k, v in tool_calls_acc.items():
                            if v.get("id") == tc.get("id"):
                                idx = k
                                break
                    if not isinstance(idx, int):
                        idx = len(tool_calls_acc)
                slot = tool_calls_acc.setdefault(idx, {
                    "id": "", "type": "function",
                    "function": {"name": "", "arguments": ""}})
                if tc.get("id"):
                    slot["id"] = str(tc["id"])
                fn = tc.get("function") if isinstance(tc.get("function"), dict) else {}
                if fn.get("name"):
                    slot["function"]["name"] += str(fn["name"])
                if fn.get("arguments") is not None:
                    a = fn["arguments"]
                    slot["function"]["arguments"] += (
                        a if isinstance(a, str) else json.dumps(a, ensure_ascii=False))
            return

        def take_message(msg):
            nonlocal finish_reason
            if not isinstance(msg, dict):
                return
            text = msg.get("content")
            if isinstance(text, str) and text:
                content_parts.append(text)
            for tc in (msg.get("tool_calls") or []):
                if not isinstance(tc, dict):
                    continue
                fn = tc.get("function") if isinstance(tc.get("function"), dict) else {}
                a = fn.get("arguments")
                if isinstance(a, dict):
                    a = json.dumps(a, ensure_ascii=False)
                slot = tool_calls_acc.setdefault(len(tool_calls_acc), {
                    "id": "", "type": "function",
                    "function": {"name": "", "arguments": ""}})
                if tc.get("id"):
                    slot["id"] = str(tc["id"])
                slot["function"]["name"] = str(fn.get("name") or slot["function"]["name"])
                slot["function"]["arguments"] = str(a or slot["function"]["arguments"])

        try:
            try:
                resp = requests.post(
                    url, headers=headers, json=payload, stream=True,
                    timeout=(min(10.0, float(timeout)), float(timeout)),
                )
            except requests.exceptions.ConnectTimeout as exc:
                return fail(f"网关连不上：{exc}", layer="transport",
                            error_kind="network")
            except requests.exceptions.Timeout as exc:
                return fail(f"上游超时：{exc}", layer="upstream",
                            error_kind="timeout")
            except requests.exceptions.RequestException as exc:
                return fail(f"网关连不上：{exc}", layer="transport",
                            error_kind="network")

            code = int(getattr(resp, "status_code", 0) or 0)
            request_id = str(resp.headers.get("x-request-id")
                             or resp.headers.get("request-id") or "")
            if code != 200:
                try:
                    raw = resp.text
                except Exception:
                    raw = ""
                layer, kind = upstream.classify_http(code, raw)
                msg = upstream.error_message(raw) or f"HTTP {code}"
                return fail(f"HTTP {code}: {msg}", layer=layer,
                            error_kind=kind, request_id=request_id)

            ctype = str(resp.headers.get("Content-Type") or "").lower()
            if "text/event-stream" in ctype:
                for raw_line in resp.iter_lines(chunk_size=256,
                                               decode_unicode=False):
                    if stopped():
                        return {"status": "interrupted", "content": "",
                                "tool_calls": [], "finish_reason": finish_reason,
                                "usage": usage, "model": model,
                                "request_id": request_id, "layer": "user",
                                "error_kind": "cancelled", "reason": "用户停止"}
                    if not raw_line:
                        continue
                    line = (raw_line.decode("utf-8", "replace")
                            if isinstance(raw_line, (bytes, bytearray))
                            else str(raw_line))
                    line = line.strip()
                    if not line or line.startswith(":"):
                        continue
                    data = line[5:].strip() if line.startswith("data:") else line
                    if data == "[DONE]":
                        break
                    try:
                        obj = json.loads(data)
                    except Exception:
                        continue
                    first_packet()
                    if isinstance(obj, dict) and obj.get("error"):
                        err = obj.get("error")
                        msg = upstream.error_message({"error": err}) or str(err)
                        if upstream.looks_too_long(msg):
                            return fail(msg, layer="policy", error_kind="too_long",
                                        request_id=request_id)
                        return fail(msg, request_id=request_id)
                    if isinstance(obj, dict):
                        if not request_id and obj.get("id"):
                            request_id = str(obj["id"])
                        if isinstance(obj.get("usage"), dict) and obj["usage"]:
                            upstream_usage = obj["usage"]
                        choices = obj.get("choices") or []
                        if choices:
                            ch = choices[0] or {}
                            fr = ch.get("finish_reason")
                            if fr:
                                finish_reason = str(fr)
                            delta = ch.get("delta") or ch.get("message") or {}
                            if isinstance(delta, dict):
                                take_tool_delta(delta)
                                piece = delta.get("content")
                                if isinstance(piece, str) and piece:
                                    content_parts.append(piece)
            else:
                # 有的网关忽略 stream 参数，直接回完整 JSON
                try:
                    obj = resp.json()
                except Exception:
                    return fail("上游响应不是合法 JSON", request_id=request_id)
                if stopped():
                    return {"status": "interrupted", "content": "",
                            "tool_calls": [], "finish_reason": finish_reason,
                            "usage": usage, "model": model,
                            "request_id": request_id, "layer": "user",
                            "error_kind": "cancelled", "reason": "用户停止"}
                first_packet()
                if isinstance(obj, dict) and obj.get("error"):
                    err = obj.get("error")
                    msg = upstream.error_message({"error": err}) or str(err)
                    if upstream.looks_too_long(msg):
                        return fail(msg, layer="policy", error_kind="too_long",
                                    request_id=request_id)
                    return fail(msg, request_id=request_id)
                if isinstance(obj, dict):
                    if not request_id and obj.get("id"):
                        request_id = str(obj["id"])
                    if isinstance(obj.get("usage"), dict):
                        upstream_usage = obj["usage"]
                    choices = obj.get("choices") or []
                    if choices:
                        ch = choices[0] or {}
                        if ch.get("finish_reason"):
                            finish_reason = str(ch["finish_reason"])
                        take_message(ch.get("message") or {})
        except requests.exceptions.ConnectTimeout as exc:
            return fail(f"网关连不上：{exc}", layer="transport",
                        error_kind="network")
        except requests.exceptions.Timeout as exc:
            return fail(f"上游超时：{exc}", layer="upstream",
                        error_kind="timeout")
        except requests.exceptions.RequestException as exc:
            return fail(f"网关断流：{exc}", layer="transport",
                        error_kind="network")
        finally:
            finished.set()
            first_chunk.set()
            try:
                if resp is not None:
                    resp.close()
            except Exception:
                pass

        if isinstance(upstream_usage, dict):
            usage.update(upstream_usage)
        content = "".join(content_parts)
        tool_calls = _clean_tool_calls(tool_calls_acc)
        if tool_calls:
            return {"status": "ok", "content": content, "tool_calls": tool_calls,
                    "finish_reason": finish_reason, "usage": usage,
                    "model": model, "request_id": request_id}
        if not content.strip():
            return fail("上游返回空内容", request_id=request_id)
        return {"status": "ok", "content": content, "tool_calls": [],
                "finish_reason": finish_reason, "usage": usage,
                "model": model, "request_id": request_id}

    # ---------- 主入口 ----------
    def ask(self, prompt, timeout: int = 0, on_progress=None, should_stop=None,
            model=None) -> Turn:
        t0 = time.strftime("%Y-%m-%dT%H:%M:%S")
        t0_ts = time.time()
        messages = _messages_of(prompt)
        prompt_text = self._prompt_text(messages)
        res = self.complete(messages, tools=None, model=model, timeout=timeout,
                            on_progress=on_progress, should_stop=should_stop)
        status = res.get("status")
        usage = res.get("usage") or {"prompt_chars": 0}
        model_used = str(res.get("model") or "")
        if status == "ok":
            return self._turn(
                t0, t0_ts, prompt_text, output=str(res.get("content") or ""),
                status="ok", finish_reason=str(res.get("finish_reason") or ""),
                usage=usage, model=model_used,
                request_id=str(res.get("request_id") or ""),
            )
        if status == "interrupted":
            return self._interrupted(t0, t0_ts, prompt_text, usage=usage,
                                     model=model_used)
        return self._fail(
            t0, t0_ts, prompt_text, str(res.get("reason") or "上游失败"),
            layer=str(res.get("layer") or "upstream"),
            error_kind=str(res.get("error_kind") or "server_error"),
            request_id=str(res.get("request_id") or ""), model=model_used,
            usage=usage,
        )

    def close(self):
        pass
