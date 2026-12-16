"""OpenAI 兼容 chat completions 适配器（内置 driver，SPEC §3.1 / §6 / §7）。

边界：只发 HTTP，不碰 CDP、不碰 store。上下文由调用方（`pb_web._ask_now`）负责。
- 只实现 POST {base_url}/chat/completions（§6.3）；
- `timeout` / `on_progress` / `should_stop` 三个入参都接；
- 用 `stream=True` 做首包探测，但正文攒完整再返回（交接标记要等完整才能解析）；
- 8 秒没首包只把进度改成「等待响应（较慢）」，不掐断请求；
- 200 但 content 为空 → `layer=upstream` / `error_kind=server_error`（§5.2 / S1）。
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
            if role not in ("system", "user", "assistant"):
                role = "user"
            msgs.append({"role": role, "content": str(m.get("content") or "")})
        if msgs:
            return msgs
    return [{"role": "user", "content": str(prompt or "")}]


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
        if not s["model"]:
            return False, "内置模型未配置：缺少 builtin.model"
        return True, "ok"

    def current_model(self):
        return upstream.settings()["model"]

    def models(self):
        model = upstream.settings()["model"]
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
        return "\n\n".join(f"[{m['role']}]\n{m['content']}" for m in messages)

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

    # ---------- 主入口 ----------
    def ask(self, prompt, timeout: int = 0, on_progress=None, should_stop=None,
            model=None) -> Turn:
        t0 = time.strftime("%Y-%m-%dT%H:%M:%S")
        t0_ts = time.time()
        messages = _messages_of(prompt)
        prompt_text = self._prompt_text(messages)
        prompt_chars = sum(len(m.get("content") or "") for m in messages)
        cfg = upstream.settings()
        base_url = cfg["base_url"]
        model = str(model or "").strip() or cfg["model"]
        timeout = int(timeout or self.default_timeout or cfg.get("timeout") or 900)
        usage_base = {"prompt_chars": prompt_chars}
        if not base_url:
            return self._fail(t0, t0_ts, prompt_text,
                              "内置模型未配置：缺少 builtin.base_url",
                              layer="upstream", error_kind="bad_request",
                              model=model, usage=usage_base)
        if not model:
            return self._fail(t0, t0_ts, prompt_text,
                              "内置模型未配置：缺少 builtin.model",
                              layer="upstream", error_kind="bad_request",
                              usage=usage_base)

        url = upstream.chat_url(base_url)
        headers = {"Content-Type": "application/json",
                   "Accept": "text/event-stream"}
        headers.update(upstream.auth_headers(cfg["api_key_env"]))
        payload = {"model": model, "messages": messages, "stream": True}

        first_chunk = threading.Event()
        finished = threading.Event()

        def emit(p):
            if on_progress:
                try:
                    on_progress(p)
                except Exception:
                    pass

        def slow_watch():
            if not first_chunk.wait(SLOW_FIRST_CHUNK_SECONDS):
                if not finished.is_set():
                    emit({"phase": "thinking", "label": "等待响应（较慢）",
                          "step": "", "steps": [], "source": "stream",
                          "elapsed_ms": int((time.time() - t0_ts) * 1000)})

        def stopped():
            return bool(should_stop and should_stop())

        if stopped():
            return self._interrupted(t0, t0_ts, prompt_text, usage=usage_base,
                                     model=model)

        watcher = threading.Thread(target=slow_watch, daemon=True)
        watcher.start()
        resp = None
        try:
            try:
                resp = requests.post(
                    url, headers=headers, json=payload, stream=True,
                    timeout=(min(10.0, float(timeout)), float(timeout)),
                )
            except requests.exceptions.ConnectTimeout as exc:
                return self._fail(t0, t0_ts, prompt_text,
                                  f"网关连不上：{exc}", layer="transport",
                                  error_kind="network", model=model,
                                  usage=usage_base)
            except requests.exceptions.Timeout as exc:
                return self._fail(t0, t0_ts, prompt_text,
                                  f"上游超时：{exc}", layer="upstream",
                                  error_kind="timeout", model=model,
                                  usage=usage_base)
            except requests.exceptions.RequestException as exc:
                return self._fail(t0, t0_ts, prompt_text,
                                  f"网关连不上：{exc}", layer="transport",
                                  error_kind="network", model=model,
                                  usage=usage_base)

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
                return self._fail(t0, t0_ts, prompt_text,
                                  f"HTTP {code}: {msg}", layer=layer,
                                  error_kind=kind, request_id=request_id,
                                  model=model, usage=usage_base)

            ctype = str(resp.headers.get("Content-Type") or "").lower()
            content_parts = []
            finish_reason = ""
            usage = dict(usage_base)
            upstream_usage = None

            if "text/event-stream" in ctype:
                for raw_line in resp.iter_lines(chunk_size=256,
                                               decode_unicode=False):
                    if stopped():
                        return self._interrupted(t0, t0_ts, prompt_text,
                                                 usage=usage, model=model)
                    if not raw_line:
                        continue
                    line = (raw_line.decode("utf-8", "replace")
                            if isinstance(raw_line, (bytes, bytearray))
                            else str(raw_line))
                    line = line.strip()
                    if not line or line.startswith(":"):
                        continue
                    if line.startswith("data:"):
                        data = line[5:].strip()
                    else:
                        data = line
                    if data == "[DONE]":
                        break
                    try:
                        obj = json.loads(data)
                    except Exception:
                        continue
                    if not first_chunk.is_set():
                        first_chunk.set()
                        emit({"phase": "thinking", "label": "正在生成",
                              "step": "", "steps": [], "source": "stream",
                              "elapsed_ms": int((time.time() - t0_ts) * 1000)})
                    if isinstance(obj, dict) and obj.get("error"):
                        err = obj.get("error")
                        msg = upstream.error_message({"error": err}) or str(err)
                        if upstream.looks_too_long(msg):
                            return self._fail(t0, t0_ts, prompt_text, msg,
                                              layer="policy",
                                              error_kind="too_long",
                                              request_id=request_id,
                                              model=model, usage=usage)
                        return self._fail(t0, t0_ts, prompt_text, msg,
                                          layer="upstream",
                                          error_kind="server_error",
                                          request_id=request_id,
                                          model=model, usage=usage)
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
                            piece = delta.get("content") if isinstance(delta, dict) else None
                            if isinstance(piece, str) and piece:
                                content_parts.append(piece)
            else:
                # 有的网关忽略 stream 参数，直接回完整 JSON
                try:
                    obj = resp.json()
                except Exception:
                    raw = ""
                    try:
                        raw = resp.text
                    except Exception:
                        pass
                    return self._fail(t0, t0_ts, prompt_text,
                                      "上游响应不是合法 JSON",
                                      layer="upstream",
                                      error_kind="server_error",
                                      request_id=request_id, model=model,
                                      usage=usage)
                if stopped():
                    return self._interrupted(t0, t0_ts, prompt_text,
                                             usage=usage, model=model)
                if not first_chunk.is_set():
                    first_chunk.set()
                    emit({"phase": "thinking", "label": "正在生成",
                          "step": "", "steps": [], "source": "stream",
                          "elapsed_ms": int((time.time() - t0_ts) * 1000)})
                if isinstance(obj, dict) and obj.get("error"):
                    err = obj.get("error")
                    msg = upstream.error_message({"error": err}) or str(err)
                    if upstream.looks_too_long(msg):
                        return self._fail(t0, t0_ts, prompt_text, msg,
                                          layer="policy", error_kind="too_long",
                                          request_id=request_id, model=model,
                                          usage=usage)
                    return self._fail(t0, t0_ts, prompt_text, msg,
                                      layer="upstream",
                                      error_kind="server_error",
                                      request_id=request_id, model=model,
                                      usage=usage)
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
                        msg = ch.get("message") or {}
                        text = msg.get("content") if isinstance(msg, dict) else ""
                        if isinstance(text, str) and text:
                            content_parts.append(text)
        except requests.exceptions.ConnectTimeout as exc:
            return self._fail(t0, t0_ts, prompt_text, f"网关连不上：{exc}",
                              layer="transport", error_kind="network",
                              model=model, usage=usage_base)
        except requests.exceptions.Timeout as exc:
            return self._fail(t0, t0_ts, prompt_text, f"上游超时：{exc}",
                              layer="upstream", error_kind="timeout",
                              model=model, usage=usage_base)
        except requests.exceptions.RequestException as exc:
            return self._fail(t0, t0_ts, prompt_text, f"网关断流：{exc}",
                              layer="transport", error_kind="network",
                              model=model, usage=usage_base)
        finally:
            finished.set()
            first_chunk.set()
            try:
                if resp is not None:
                    resp.close()
            except Exception:
                pass

        if upstream_usage:
            usage.update(upstream_usage)
        content = "".join(content_parts)
        if not content.strip():
            return self._fail(t0, t0_ts, prompt_text, "上游返回空内容",
                              layer="upstream", error_kind="server_error",
                              request_id=request_id, model=model, usage=usage)
        return self._turn(
            t0, t0_ts, prompt_text, output=content, status="ok",
            finish_reason=finish_reason, usage=usage, model=model,
            request_id=request_id,
        )

    def close(self):
        pass
