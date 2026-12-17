"""步 3 验收：upstream 分类 / OpenAIAdapter 单轮 / retry 退避 / too_long。

不连真实网关：HTTP 用本机临时端口桩服务；重试等待用 mock 掉睡眠。
"""

import json
import os
import socket
import sys
import tempfile
import threading
import time
import unittest
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from unittest import mock

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

from patchbay import config, upstream  # noqa: E402
from patchbay.adapters.base import Turn  # noqa: E402
from patchbay.adapters.openai import OpenAIAdapter  # noqa: E402
from patchbay.store import RunStore  # noqa: E402
import patchbay.adapters.openai as openai_mod  # noqa: E402
import pb_web  # noqa: E402


# ---------------------------------------------------------------- 桩 HTTP 服务

def _sse(*events) -> bytes:
    out = []
    for ev in events:
        if ev == "[DONE]":
            out.append("data: [DONE]\n\n")
        else:
            out.append("data: " + json.dumps(ev, ensure_ascii=False) + "\n\n")
    return "".join(out).encode("utf-8")


class _StubServer:
    """本机临时 HTTP 服务：responder(server, method, path, headers, body) 返回
    (status, headers, body)；body 可以是 bytes/str 或 callable(wfile)（流式写）。"""

    def __init__(self, responder):
        outer = self

        class Handler(BaseHTTPRequestHandler):
            protocol_version = "HTTP/1.0"

            def log_message(self, *a):
                pass

            def _handle(self, method):
                n = int(self.headers.get("Content-Length") or 0)
                raw = self.rfile.read(n) if n else b""
                body = None
                if raw:
                    try:
                        body = json.loads(raw.decode("utf-8"))
                    except Exception:
                        body = raw
                outer.requests.append((method, self.path, dict(self.headers), body))
                res = responder(outer, method, self.path, self.headers, body)
                if res is None:
                    return
                status, headers, payload = res
                self.send_response(status)
                for k, v in headers.items():
                    self.send_header(k, v)
                self.send_header("Connection", "close")
                self.end_headers()
                if callable(payload):
                    payload(self.wfile)
                elif payload:
                    self.wfile.write(payload if isinstance(payload, bytes)
                                     else str(payload).encode("utf-8"))

            def do_GET(self):
                self._handle("GET")

            def do_POST(self):
                self._handle("POST")

        self.requests = []
        self.resp = responder
        self.server = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
        self.server.daemon_threads = True
        self.port = self.server.server_address[1]
        self.thread = threading.Thread(target=self.server.serve_forever, daemon=True)
        self.thread.start()

    @property
    def base_url(self):
        return f"http://127.0.0.1:{self.port}/v1"

    def close(self):
        try:
            self.server.shutdown()
            self.server.server_close()
        except Exception:
            pass


class _BaseHTTPTest(unittest.TestCase):
    def setUp(self):
        from patchbay import gateway
        self._patches = [
            mock.patch.object(config, "BUILTIN_BASE_URL", ""),
            mock.patch.object(config, "BUILTIN_MODEL", "test-model"),
            mock.patch.object(config, "BUILTIN_LANE_MODELS", {}),
            mock.patch.object(config, "BUILTIN_KEY_ENV", "PATCHBAY_TEST_KEY"),
            mock.patch.object(config, "BUILTIN_TIMEOUT", 10),
            mock.patch.object(config, "GATEWAY_ENABLED", False),
            mock.patch.object(gateway, "_CONFIGURED", False),
        ]
        for p in self._patches:
            p.start()

    def tearDown(self):
        for p in reversed(self._patches):
            p.stop()

    def use_server(self, responder):
        srv = _StubServer(responder)
        self.addCleanup(srv.close)
        config.BUILTIN_BASE_URL = srv.base_url
        return srv


# ---------------------------------------------------------------- upstream

class UpstreamVocabTest(unittest.TestCase):
    def test_too_long_words_case_insensitive(self):
        for text in ("maximum context length exceeded",
                     "This model's context_length is 128000",
                     "prompt is too long",
                     "reduce the length of the messages",
                     "max_tokens limit"):
            self.assertTrue(upstream.looks_too_long(text), text)
        self.assertFalse(upstream.looks_too_long("model not found"))

    def test_classify_http(self):
        cases = [
            (400, '{"error":{"message":"maximum context length exceeded"}}',
             ("policy", "too_long")),
            (422, "context_length exceeded", ("policy", "too_long")),
            (400, '{"error":{"message":"content_filter triggered"}}',
             ("policy", "content_filter")),
            (401, '{"error":{"message":"invalid api key"}}', ("upstream", "auth")),
            (403, "forbidden", ("upstream", "auth")),
            (429, "rate limit", ("upstream", "rate_limit")),
            (500, "internal error", ("upstream", "server_error")),
            (502, "bad gateway", ("upstream", "server_error")),
            (400, "model not found", ("upstream", "bad_request")),
            (408, "request timeout", ("upstream", "timeout")),
        ]
        for status, body, want in cases:
            self.assertEqual(upstream.classify_http(status, body), want,
                             (status, body))

    def test_error_message_extraction(self):
        self.assertEqual(upstream.error_message(
            '{"error":{"message":"maximum context length is 100"}}'),
            "maximum context length is 100")
        self.assertEqual(upstream.error_message("plain error"), "plain error")
        self.assertEqual(upstream.error_message(""), "")


class UpstreamProbeTest(_BaseHTTPTest):
    def test_probe_ok(self):
        srv = self.use_server(lambda s, m, p, h, b: (
            200, {"Content-Type": "application/json"},
            json.dumps({"data": [{"id": "m1"}, {"id": "m2"}]})))
        with mock.patch.dict(os.environ, {"PATCHBAY_TEST_KEY": "sekrit"}):
            ids = upstream.probe(timeout=2)
        self.assertEqual(ids, ["m1", "m2"])
        method, path, headers, _ = srv.requests[-1]
        self.assertEqual((method, path), ("GET", "/v1/models"))
        self.assertEqual(headers.get("Authorization"), "Bearer sekrit")

    def test_probe_failure_is_silent(self):
        self.use_server(lambda s, m, p, h, b: (500, {}, "nope"))
        self.assertIsNone(upstream.probe(timeout=2))

    def test_probe_not_configured(self):
        self.assertIsNone(upstream.probe(timeout=1))


# ---------------------------------------------------------------- OpenAIAdapter

class OpenAIAdapterTest(_BaseHTTPTest):
    def test_stream_success(self):
        chunks = _sse(
            {"id": "cmpl-1", "choices": [{"delta": {"role": "assistant"},
                                          "finish_reason": None}]},
            {"id": "cmpl-1", "choices": [{"delta": {"content": "你好"},
                                          "finish_reason": None}]},
            {"id": "cmpl-1", "choices": [{"delta": {"content": "，世界"},
                                          "finish_reason": "stop"}],
             "usage": {"prompt_tokens": 10, "completion_tokens": 4,
                       "total_tokens": 14}},
            "[DONE]",
        )
        srv = self.use_server(lambda s, m, p, h, b: (
            200, {"Content-Type": "text/event-stream; charset=utf-8",
                  "x-request-id": "req-1"}, chunks))
        progress = []
        with mock.patch.dict(os.environ, {"PATCHBAY_TEST_KEY": "sekrit"}):
            turn = OpenAIAdapter("workbuddy").ask(
                "第一句", timeout=5, on_progress=progress.append)
        self.assertEqual(turn.status, "ok")
        self.assertEqual(turn.output, "你好，世界")
        self.assertEqual(turn.agent, "workbuddy")
        self.assertEqual(turn.finish_reason, "stop")
        self.assertEqual(turn.usage["prompt_tokens"], 10)
        self.assertEqual(turn.usage["prompt_chars"], 3)
        self.assertEqual(turn.extra.get("model"), "test-model")
        self.assertEqual(turn.extra.get("request_id"), "req-1")
        self.assertTrue(any(p.get("label") == "正在生成" for p in progress))
        method, path, headers, body = srv.requests[-1]
        self.assertEqual((method, path), ("POST", "/v1/chat/completions"))
        self.assertEqual(headers.get("Authorization"), "Bearer sekrit")
        self.assertEqual(body["model"], "test-model")
        self.assertTrue(body["stream"])
        self.assertEqual(body["messages"],
                         [{"role": "user", "content": "第一句"}])

    def test_messages_list_passthrough(self):
        chunks = _sse({"id": "c1", "choices": [
            {"delta": {"content": "记住"}, "finish_reason": "stop"}]}, "[DONE]")
        srv = self.use_server(lambda s, m, p, h, b: (
            200, {"Content-Type": "text/event-stream"}, chunks))
        msgs = [{"role": "system", "content": "你是小陈"},
                {"role": "user", "content": "上一轮问题"},
                {"role": "assistant", "content": "上一轮回答"},
                {"role": "user", "content": "我刚才说了什么"}]
        turn = OpenAIAdapter("workbuddy").ask(msgs, timeout=5)
        self.assertEqual(turn.status, "ok")
        self.assertEqual(turn.usage["prompt_chars"],
                         sum(len(m["content"]) for m in msgs))
        self.assertEqual(srv.requests[-1][3]["messages"], msgs)

    def test_empty_content_is_failure(self):
        chunks = _sse({"id": "c1", "choices": [
            {"delta": {"role": "assistant"}, "finish_reason": "stop"}]}, "[DONE]")
        self.use_server(lambda s, m, p, h, b: (
            200, {"Content-Type": "text/event-stream"}, chunks))
        turn = OpenAIAdapter("workbuddy").ask("问", timeout=5)
        self.assertEqual(turn.status, "error")
        self.assertEqual(turn.layer, "upstream")
        self.assertEqual(turn.error_kind, "server_error")
        self.assertIn("空内容", turn.extra.get("reason", ""))
        self.assertEqual(turn.usage["prompt_chars"], 1)

    def test_429_is_rate_limit(self):
        self.use_server(lambda s, m, p, h, b: (
            429, {"Content-Type": "application/json"},
            json.dumps({"error": {"message": "too many requests"}})))
        turn = OpenAIAdapter("workbuddy").ask("问", timeout=5)
        self.assertEqual(turn.status, "error")
        self.assertEqual(turn.layer, "upstream")
        self.assertEqual(turn.error_kind, "rate_limit")

    def test_401_is_auth(self):
        self.use_server(lambda s, m, p, h, b: (
            401, {"Content-Type": "application/json"},
            json.dumps({"error": {"message": "invalid api key"}})))
        turn = OpenAIAdapter("workbuddy").ask("问", timeout=5)
        self.assertEqual((turn.layer, turn.error_kind), ("upstream", "auth"))

    def test_too_long(self):
        self.use_server(lambda s, m, p, h, b: (
            400, {"Content-Type": "application/json"},
            json.dumps({"error": {
                "message": "maximum context length is 128000 tokens"}})))
        prompt = "长" * 12345
        turn = OpenAIAdapter("workbuddy").ask(prompt, timeout=5)
        self.assertEqual(turn.status, "error")
        self.assertEqual((turn.layer, turn.error_kind), ("policy", "too_long"))
        self.assertEqual(turn.usage["prompt_chars"], 12345)

    def test_network_error(self):
        s = socket.socket()
        s.bind(("127.0.0.1", 0))
        port = s.getsockname()[1]
        s.close()
        config.BUILTIN_BASE_URL = f"http://127.0.0.1:{port}/v1"
        turn = OpenAIAdapter("workbuddy").ask("问", timeout=2)
        self.assertEqual(turn.status, "error")
        self.assertEqual((turn.layer, turn.error_kind), ("transport", "network"))

    def test_should_stop_before_request(self):
        self.use_server(lambda s, m, p, h, b: (500, {}, "should not call"))
        turn = OpenAIAdapter("workbuddy").ask(
            "问", timeout=5, should_stop=lambda: True)
        self.assertEqual(turn.status, "interrupted")
        self.assertEqual((turn.layer, turn.error_kind), ("user", "cancelled"))

    def test_slow_first_chunk_progress(self):
        chunks = _sse({"id": "c1", "choices": [
            {"delta": {"content": "终于"}, "finish_reason": "stop"}]}, "[DONE]")

        def stream(wfile):
            time.sleep(0.2)
            wfile.write(chunks)
            wfile.flush()

        self.use_server(lambda s, m, p, h, b: (
            200, {"Content-Type": "text/event-stream"}, stream))
        progress = []
        with mock.patch.object(openai_mod, "SLOW_FIRST_CHUNK_SECONDS", 0.05):
            turn = OpenAIAdapter("workbuddy").ask(
                "问", timeout=5, on_progress=progress.append)
        self.assertEqual(turn.status, "ok")
        self.assertTrue(any(p.get("label") == "等待响应（较慢）"
                            for p in progress), progress)

    def test_non_stream_json_response(self):
        self.use_server(lambda s, m, p, h, b: (
            200, {"Content-Type": "application/json"},
            json.dumps({"id": "c9", "choices": [{
                "message": {"role": "assistant", "content": "直接 JSON"},
                "finish_reason": "stop"}],
                "usage": {"prompt_tokens": 3, "completion_tokens": 2,
                          "total_tokens": 5}})))
        turn = OpenAIAdapter("workbuddy").ask("问", timeout=5)
        self.assertEqual(turn.status, "ok")
        self.assertEqual(turn.output, "直接 JSON")
        self.assertEqual(turn.usage["total_tokens"], 5)

    def test_unconfigured_model_is_bad_request(self):
        turn = OpenAIAdapter("workbuddy").ask("问", timeout=5)
        self.assertEqual(turn.status, "error")
        self.assertEqual((turn.layer, turn.error_kind), ("upstream", "bad_request"))


# ---------------------------------------------------------------- _ask_now 重试与 too_long 提示

class AskNowRetryTest(unittest.TestCase):
    def setUp(self):
        self._env = mock.patch.dict(os.environ, {"PB_FORK": "0"})
        self._env.start()
        self.addCleanup(self._env.stop)
        self._fork = mock.patch.object(pb_web, "FORK", False)
        self._fork.start()
        self.addCleanup(self._fork.stop)
        self._old_state = dict(pb_web.STATE)
        self._old_runs = dict(pb_web.RUNS)
        self.addCleanup(self._restore)
        pb_web.STATE.clear()
        pb_web.STATE.update(self._old_state)
        pb_web.RUNS.clear()
        pb_web.CANCEL.clear()
        pb_web.STOP.clear()
        self.tmp = tempfile.mkdtemp()
        self.addCleanup(lambda: __import__("shutil").rmtree(self.tmp, True))
        self.store = RunStore(self.tmp)
        self.store.bind({"topic": "t", "at": "2026-01-01T00:00:00", "ts": 1,
                         "lanes": [
                             {"lane": "doubao", "driver": "cdp:doubao",
                              "session_id": "s1"},
                             {"lane": "workbuddy", "driver": "openai",
                              "session_id": ""},
                         ]})
        pb_web.STATE.update({
            "run_id": self.store.run_id, "turns": [], "bound": {},
            "busy": False, "busy_agent": None, "busy_since": None,
            "progress": None, "stopping": False, "auto": False,
            "auto_fail": {}, "fail_hint": None, "status": "",
            "speaker": "doubao", "last_output": "",
        })
        self.worker = pb_web.Worker()
        self.worker.store = self.store

    def _restore(self):
        pb_web.STATE.clear()
        pb_web.STATE.update(self._old_state)
        pb_web.RUNS.clear()
        pb_web.RUNS.update(self._old_runs)
        pb_web.CANCEL.clear()
        pb_web.STOP.clear()

    def _turn(self, status="error", layer="upstream", kind="rate_limit",
              reason="HTTP 429", output="", chars=2):
        return Turn(
            id="", agent="workbuddy", prompt="hi", output=output,
            status=status, started_at="2026-01-01T00:00:00",
            ended_at="2026-01-01T00:00:01", duration_ms=1000, raw_ref="",
            extra={"reason": reason}, usage={"prompt_chars": chars},
            error_kind=kind, layer=layer,
        )

    class Fake:
        kind = "openai"
        has_sessions = False
        can_recover = False
        name = "workbuddy"

        def __init__(self, turns):
            self.turns = list(turns)
            self.calls = 0

        def ask(self, prompt, timeout=0, on_progress=None, should_stop=None):
            t = self.turns[min(self.calls, len(self.turns) - 1)]
            self.calls += 1
            return t

    def _run(self, adapter):
        self.worker._ad = lambda name, driver="": adapter
        return self.worker._ask_now("workbuddy", "hi", store=self.store)

    def test_rate_limit_retries_then_succeeds(self):
        ok = self._turn(status="ok", output="恢复了", layer="", kind="")
        adapter = self.Fake([self._turn(), ok])
        waits = []
        with mock.patch.object(pb_web, "_sleep_stoppable",
                               side_effect=lambda s, stop: waits.append(s) or True):
            turn = self._run(adapter)
        self.assertEqual(turn.status, "ok")
        self.assertEqual(turn.output, "恢复了")
        self.assertEqual(adapter.calls, 2)
        self.assertEqual(waits, [1.0])

    def test_rate_limit_exhausted_backoff_then_ask_user(self):
        adapter = self.Fake([self._turn() for _ in range(4)])
        waits = []
        with mock.patch.object(pb_web, "_sleep_stoppable",
                               side_effect=lambda s, stop: waits.append(s) or True):
            turn = self._run(adapter)
        self.assertEqual(turn.status, "error")
        self.assertEqual((turn.layer, turn.error_kind),
                         ("upstream", "rate_limit"))
        self.assertEqual(adapter.calls, 4)
        self.assertEqual(waits, [1.0, 2.0, 4.0])
        hint = pb_web.STATE["fail_hint"]
        self.assertEqual(hint["action"], "ask_user")
        self.assertIn("一直", hint["message"])
        self.assertEqual([b["id"] for b in hint["buttons"]],
                         ["retry_turn", "switch_model"])

    def test_server_error_retries_once(self):
        adapter = self.Fake([
            self._turn(layer="upstream", kind="server_error",
                       reason="HTTP 500"),
            self._turn(layer="upstream", kind="server_error",
                       reason="HTTP 500"),
        ])
        waits = []
        with mock.patch.object(pb_web, "_sleep_stoppable",
                               side_effect=lambda s, stop: waits.append(s) or True):
            turn = self._run(adapter)
        self.assertEqual(turn.error_kind, "server_error")
        self.assertEqual(adapter.calls, 2)
        self.assertEqual(waits, [1.0])
        hint = pb_web.STATE["fail_hint"]
        self.assertEqual(hint["action"], "ask_user")

    def test_too_long_no_retry_and_message_has_chars(self):
        adapter = self.Fake([
            self._turn(layer="policy", kind="too_long",
                       reason="maximum context length", chars=12345),
        ])
        with mock.patch.object(pb_web, "_sleep_stoppable") as sl:
            turn = self._run(adapter)
        self.assertEqual(turn.error_kind, "too_long")
        sl.assert_not_called()
        self.assertEqual(adapter.calls, 1)
        hint = pb_web.STATE["fail_hint"]
        self.assertEqual(hint["action"], "ask_user")
        self.assertIn("本轮 12,345 字", hint["message"])
        # 这个用例没有历史可折（不足 5 轮），按 §4.6 R3 只留换模型出口
        self.assertEqual([b["id"] for b in hint["buttons"]],
                         ["switch_model"])


if __name__ == "__main__":
    unittest.main()


# ---------------------------------------------------------------- 步 4：ctx 真源与二轮记得一轮

class CtxWiringTest(unittest.TestCase):
    def setUp(self):
        self._env = mock.patch.dict(os.environ, {"PB_FORK": "0"})
        self._env.start()
        self.addCleanup(self._env.stop)
        self._fork = mock.patch.object(pb_web, "FORK", False)
        self._fork.start()
        self.addCleanup(self._fork.stop)
        self._old_state = dict(pb_web.STATE)
        self._old_runs = dict(pb_web.RUNS)
        self.addCleanup(self._restore)
        pb_web.STATE.clear()
        pb_web.STATE.update(self._old_state)
        pb_web.RUNS.clear()
        pb_web.CANCEL.clear()
        pb_web.STOP.clear()
        self.tmp = tempfile.mkdtemp()
        self.addCleanup(lambda: __import__("shutil").rmtree(self.tmp, True))
        self.store = RunStore(self.tmp)
        self.store.bind({"topic": "t", "at": "2026-01-01T00:00:00", "ts": 1,
                         "lanes": [
                             {"lane": "doubao", "driver": "cdp:doubao",
                              "session_id": ""},
                             {"lane": "workbuddy", "driver": "openai",
                              "session_id": ""},
                         ]})
        pb_web.STATE.update({
            "run_id": self.store.run_id, "turns": [], "bound": {},
            "busy": False, "busy_agent": None, "busy_since": None,
            "progress": None, "stopping": False, "auto": False,
            "auto_fail": {}, "fail_hint": None, "status": "",
            "speaker": "doubao", "last_output": "",
        })
        self.worker = pb_web.Worker()
        self.worker.store = self.store

    def _restore(self):
        pb_web.STATE.clear()
        pb_web.STATE.update(self._old_state)
        pb_web.RUNS.clear()
        pb_web.RUNS.update(self._old_runs)
        pb_web.CANCEL.clear()
        pb_web.STOP.clear()

    class Fake:
        kind = "openai"
        has_sessions = False
        can_recover = False
        name = "workbuddy"

        def __init__(self, turns):
            self.turns = list(turns)
            self.prompts = []

        def ask(self, prompt, timeout=0, on_progress=None, should_stop=None):
            self.prompts.append(prompt)
            return self.turns[min(len(self.prompts) - 1, len(self.turns) - 1)]

    def _ctx_path(self):
        return os.path.join(self.store.dir, "ctx", "right.jsonl")

    def _ctx_records(self):
        from patchbay import ctx
        recs, _ = ctx.load(self._ctx_path())
        return recs

    def _ok_turn(self, output):
        return Turn(id="", agent="workbuddy", prompt="p", output=output,
                    status="ok", started_at="2026-01-01T00:00:00",
                    ended_at="2026-01-01T00:00:01", duration_ms=1000,
                    finish_reason="stop", usage={"prompt_chars": 3})

    def _fail_turn(self, layer="upstream", kind="auth"):
        return Turn(id="", agent="workbuddy", prompt="p", output="",
                    status="error", started_at="2026-01-01T00:00:00",
                    ended_at="2026-01-01T00:00:01", duration_ms=1000,
                    error_kind=kind, layer=layer)

    def test_two_rounds_remember_first_and_store_ctx(self):
        adapter = self.Fake([self._ok_turn("第一轮回答"),
                             self._ok_turn("第二轮回答")])
        self.worker._ad = lambda name, driver="": adapter
        self.worker._host_turn("第一句问", store=self.store, echo=False)
        self.worker._ask_now("workbuddy", "第一句问", store=self.store)
        # 第二轮：对端 doubao 先说了一句，再叫 workbuddy 接
        self.store.save(Turn(
            id="", agent="doubao", prompt="", output="对端回答", status="ok",
            started_at="2026-01-01T00:00:02", ended_at="2026-01-01T00:00:03",
            duration_ms=1000))
        self.worker._ask_now("workbuddy", "对端回答", store=self.store)

        # 第一次调用：system + 当前 user
        first = adapter.prompts[0]
        self.assertIsInstance(first, list)
        self.assertEqual([m["role"] for m in first], ["system", "user"])
        self.assertEqual(first[-1]["content"], "第一句问")
        # 第二次调用：记得第一轮（真正的上下文重建，不是单轮字符串）
        second = adapter.prompts[1]
        self.assertEqual([m["role"] for m in second],
                         ["system", "user", "assistant", "user"])
        self.assertEqual(second[1]["content"], "第一句问")
        self.assertEqual(second[2]["content"], "第一轮回答")
        self.assertEqual(second[3]["content"], "对端回答")
        # 身份约束在 system，不在 user 原文里
        self.assertIn("身份约束", second[0]["content"])
        self.assertNotIn("身份约束", second[1]["content"])

        recs = self._ctx_records()
        types = [r.get("t") for r in recs]
        self.assertEqual(types[0], "run")
        self.assertEqual(types[1], "sys")
        msgs = [r for r in recs if r.get("t") == "msg"]
        self.assertEqual([(m["role"], m["origin"], m["content"]) for m in msgs],
                         [("user", "host", "第一句问"),
                          ("assistant", "self", "第一轮回答"),
                          ("user", "peer", "对端回答"),
                          ("assistant", "self", "第二轮回答")])
        # 用户行不挂 turn_id（§4.3 样例/A28）；assistant 行才挂本轮 turn_id
        self.assertEqual([bool(m.get("turn_id")) for m in msgs],
                         [False, True, False, True])

    def test_failed_turn_writes_user_only_not_assistant(self):
        adapter = self.Fake([self._ok_turn("好"), self._fail_turn()])
        self.worker._ad = lambda name, driver="": adapter
        self.worker._host_turn("第一句", store=self.store, echo=False)
        self.worker._ask_now("workbuddy", "第一句", store=self.store)
        self.worker._host_turn("第二句", store=self.store, echo=False)
        self.worker._ask_now("workbuddy", "第二句", store=self.store)
        recs = self._ctx_records()
        msgs = [r for r in recs if r.get("t") == "msg"]
        self.assertEqual([(m["role"], m["content"]) for m in msgs],
                         [("user", "第一句"), ("assistant", "好"),
                          ("user", "第二句")])
        failed_id = self.store.load_turns(self.store.root, self.store.run_id)[-1]["id"]
        self.assertTrue(failed_id)
        self.assertEqual(sum(1 for m in msgs if m.get("role") == "assistant"), 1)
        for m in msgs:
            self.assertNotIn("incomplete", json.dumps(m, ensure_ascii=False))
            self.assertNotEqual(str(m.get("turn_id") or ""), str(failed_id))
        raw_ctx = open(self._ctx_path(), encoding="utf-8").read()
        self.assertNotIn("incomplete", raw_ctx)
        self.assertNotIn("上一轮没有正常完成", raw_ctx)

    def test_quiet_does_not_touch_ctx(self):
        adapter = self.Fake([self._ok_turn("正常"), self._ok_turn("quiet")])
        self.worker._ad = lambda name, driver="": adapter
        self.worker._host_turn("问", store=self.store, echo=False)
        self.worker._ask_now("workbuddy", "问", store=self.store)
        before = self._ctx_records()
        self.worker._ask_now("workbuddy", "复盘", store=self.store, quiet=True)
        after = self._ctx_records()
        self.assertEqual(before, after)
        # quiet 不带 persona/auto_guard，且不进 ctx
        self.assertEqual(adapter.prompts[1], "复盘")

    def test_cdp_lane_does_not_create_ctx(self):
        class FakeCdp(self.Fake):
            kind = "cdp"
            has_sessions = True
            can_recover = True
            name = "doubao"

        adapter = FakeCdp([self._ok_turn("答").__class__(
            id="", agent="doubao", prompt="p", output="答", status="ok",
            started_at="2026-01-01T00:00:00", ended_at="2026-01-01T00:00:01",
            duration_ms=1000)])
        self.worker._ad = lambda name, driver="": adapter
        self.worker._ask_now("doubao", "问", store=self.store)
        self.assertFalse(os.path.exists(
            os.path.join(self.store.dir, "ctx", "left.jsonl")))

    def test_direct_mention_turn_works_on_builtin_lane(self):
        """@ 直连在内置 harness（openai）槽位同样生效：直连轮次照常写 ctx。"""
        adapter = self.Fake([self._ok_turn("直连回复")])
        self.worker._ad = lambda name, driver="": adapter
        turn = self.worker._ask_now("workbuddy", "只问小陈", store=self.store, direct=True)
        self.assertEqual(turn.status, "ok")
        self.assertEqual(turn.output, "直连回复")
        self.assertTrue((turn.extra or {}).get("direct"))
        recs = self._ctx_records()
        self.assertTrue(any(r.get("t") == "msg" and r.get("role") == "user"
                            and "只问小陈" in str(r.get("content") or "")
                            for r in recs if isinstance(r, dict)))
        self.assertTrue(any(r.get("t") == "msg" and r.get("role") == "assistant"
                            and "直连回复" in str(r.get("content") or "")
                            for r in recs if isinstance(r, dict)))
