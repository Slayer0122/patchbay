"""内置 harness 工具集（M1/M2）单测：本地工具、边界、循环、审批、_ask_now 集成。

不连真实网关：模型请求用桩（call_model / FakeAdapter），不启动实际进程除非显式用例。
"""
import json
import os
import sys
import tempfile
import threading
import unittest
import shutil
from unittest import mock

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

from patchbay import config  # noqa: E402
from patchbay.tools.guard import Workspace, truncate  # noqa: E402
from patchbay.tools.local import TOOL_DEFS, call_tool  # noqa: E402
from patchbay.tools.runtime import ToolRuntime, tools_status  # noqa: E402
from patchbay.adapters.openai import OpenAIAdapter  # noqa: E402
from patchbay.adapters.base import Turn  # noqa: E402
from patchbay.store import RunStore  # noqa: E402
import pb_web  # noqa: E402


class _TmpWs(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.mkdtemp()
        self.addCleanup(lambda: shutil.rmtree(self.tmp, True))
        self.ws = Workspace(self.tmp)
        os.makedirs(os.path.join(self.tmp, "sub"), exist_ok=True)
        with open(os.path.join(self.tmp, "a.txt"), "w", encoding="utf-8") as f:
            f.write("第一行\n第二行 needle\n第三行\n")
        with open(os.path.join(self.tmp, "sub", "b.py"), "w", encoding="utf-8") as f:
            f.write("print('hi')\n")


class WorkspaceGuardTest(_TmpWs):
    def test_relative_resolves_inside(self):
        got = self.ws.resolve("a.txt")
        self.assertEqual(os.path.realpath(got),
                         os.path.realpath(os.path.join(self.tmp, "a.txt")))

    def test_escape_dotdot_rejected(self):
        with self.assertRaises(PermissionError):
            self.ws.resolve("../outside.txt")

    def test_absolute_outside_rejected(self):
        with self.assertRaises(PermissionError):
            self.ws.resolve(os.path.abspath(os.path.join(self.tmp, "..", "x.txt")))

    def test_inside_absolute_allowed(self):
        got = self.ws.resolve(os.path.join(self.tmp, "a.txt"))
        self.assertTrue(os.path.realpath(got).startswith(os.path.realpath(self.tmp)))

    def test_unc_rejected(self):
        with self.assertRaises(PermissionError):
            self.ws.resolve("\\\\server\\share\\x")

    def test_symlink_escape_rejected(self):
        outside = tempfile.mkdtemp()
        self.addCleanup(lambda: shutil.rmtree(outside, True))
        link = os.path.join(self.tmp, "link")
        try:
            os.symlink(outside, link, target_is_directory=True)
        except (OSError, NotImplementedError):
            self.skipTest("本机不允许创建符号链接")
        with self.assertRaises(PermissionError):
            self.ws.resolve("link/x.txt")

    def test_truncate_marks(self):
        got = truncate("x" * 1000, 300)
        self.assertLessEqual(len(got), 300)
        self.assertIn("截断", got)


class LocalToolsTest(_TmpWs):
    def _call(self, name, **args):
        return json.loads(call_tool(self.ws, name, args))

    def test_read_with_line_numbers_and_paging(self):
        r = self._call("read", path="a.txt", offset=2, limit=1)
        self.assertTrue(r["ok"])
        self.assertIn("2\t第二行 needle", r["content"])
        self.assertIn("共 3 行", r["content"])

    def test_read_reject_outside(self):
        r = self._call("read", path="../x.txt")
        self.assertFalse(r["ok"])
        self.assertIn("超出工作区", r["error"])

    def test_read_missing_file(self):
        r = self._call("read", path="nope.txt")
        self.assertFalse(r["ok"])

    def test_glob(self):
        r = self._call("glob", pattern="**/*.py")
        self.assertTrue(r["ok"])
        self.assertIn("sub/b.py", r["matches"])

    def test_grep(self):
        r = self._call("grep", pattern="needle")
        self.assertTrue(r["ok"])
        self.assertTrue(any("a.txt:2" in m for m in r["matches"]))

    def test_grep_bad_regex_is_error_result(self):
        r = self._call("grep", pattern="[")
        self.assertFalse(r["ok"])

    def test_write_creates_and_overwrites(self):
        r = self._call("write", path="sub/new.txt", content="hello")
        self.assertTrue(r["ok"])
        self.assertFalse(r["overwritten"])
        self.assertEqual(open(os.path.join(self.tmp, "sub", "new.txt"), encoding="utf-8").read(), "hello")
        r2 = self._call("write", path="sub/new.txt", content="v2")
        self.assertTrue(r2["ok"])
        self.assertTrue(r2["overwritten"])

    def test_write_outside_rejected(self):
        r = self._call("write", path="../evil.txt", content="x")
        self.assertFalse(r["ok"])
        self.assertFalse(os.path.exists(os.path.join(os.path.dirname(self.tmp), "evil.txt")))

    def test_edit_unique_and_reject_ambiguous(self):
        r = self._call("edit", path="a.txt", old="第二行 needle", new="第二行 changed")
        self.assertTrue(r["ok"]); self.assertEqual(r["replacements"], 1)
        txt = open(os.path.join(self.tmp, "a.txt"), encoding="utf-8").read()
        self.assertIn("changed", txt)
        self._call("write", path="dup.txt", content="x\ny\nx\n")
        r2 = self._call("edit", path="dup.txt", old="x", new="z")
        self.assertFalse(r2["ok"]); self.assertIn("不唯一", r2["error"])
        r3 = self._call("edit", path="dup.txt", old="x", new="z", replace_all=True)
        self.assertTrue(r3["ok"]); self.assertEqual(r3["replacements"], 2)

    def test_edit_not_found(self):
        r = self._call("edit", path="a.txt", old="不存在", new="x")
        self.assertFalse(r["ok"])

    def test_shell_runs_in_workspace(self):
        r = self._call("shell", command="echo hi-tool")
        self.assertTrue(r["ok"]); self.assertEqual(r["exit_code"], 0)
        self.assertIn("hi-tool", r["stdout"])

    def test_shell_nonzero_is_result_not_exception(self):
        r = self._call("shell", command="exit 3")
        self.assertTrue(r["ok"]); self.assertEqual(r["exit_code"], 3)

    def test_unknown_tool(self):
        r = self._call("nope")
        self.assertFalse(r["ok"])

    def test_tool_defs_names(self):
        names = [d["function"]["name"] for d in TOOL_DEFS]
        self.assertEqual(names, ["read", "glob", "grep", "write", "edit", "shell",
                                 "web_fetch", "web_search"])


def _call(name, args=None, cid="c1"):
    return {"id": cid, "type": "function",
            "function": {"name": name, "arguments": json.dumps(args or {}, ensure_ascii=False)}}


class ToolLoopTest(_TmpWs):
    def test_read_loop_then_answer(self):
        seen = []
        def model(msgs, tools):
            seen.append([dict(m) for m in msgs])
            if len(seen) == 1:
                return {"status": "ok", "content": "", "tool_calls": [_call("read", {"path": "a.txt"})],
                        "usage": {"prompt_tokens": 5, "completion_tokens": 1}, "finish_reason": "tool_calls"}
            return {"status": "ok", "content": "读到了", "tool_calls": [],
                    "usage": {"prompt_tokens": 8, "completion_tokens": 2}, "finish_reason": "stop"}
        rt = ToolRuntime(self.ws, approval="ask")
        res = rt.run([{"role": "user", "content": "读文件"}], model, model="m")
        self.assertEqual(res["status"], "ok")
        self.assertEqual(res["content"], "读到了")
        self.assertEqual(len(res["trace"]), 1)
        self.assertEqual(res["trace"][0]["tool"], "read")
        self.assertEqual(res["trace"][0]["status"], "ok")
        self.assertEqual(res["trace"][0]["approval"], "auto")
        self.assertEqual(res["usage"]["prompt_tokens"], 13)
        # 第二轮请求里模型能看到 assistant(tool_calls) 与 role=tool 回填
        second = seen[1]
        self.assertEqual([m["role"] for m in second], ["user", "assistant", "tool"])
        self.assertIn("第二行 needle", second[2]["content"])

    def test_no_tool_call_single_round(self):
        cnt = {"n": 0}
        def model(msgs, tools):
            cnt["n"] += 1
            return {"status": "ok", "content": "直接回答", "tool_calls": [], "usage": {"total_tokens": 3}}
        res = ToolRuntime(self.ws).run([{"role": "user", "content": "hi"}], model)
        self.assertEqual(res["status"], "ok"); self.assertEqual(cnt["n"], 1)
        self.assertEqual(res["trace"], [])

    def test_empty_content_and_no_calls_is_error(self):
        res = ToolRuntime(self.ws).run([{"role": "user", "content": "hi"}],
            lambda m, t: {"status": "ok", "content": "", "tool_calls": [], "usage": {}})
        self.assertEqual(res["status"], "error"); self.assertEqual(res["error_kind"], "server_error")

    def test_write_requires_approval_denied(self):
        answers = []
        def approver(name, args, cid):
            answers.append(name); return "deny"
        calls = {"n": 0}
        def model(msgs, tools):
            calls["n"] += 1
            if calls["n"] == 1:
                return {"status": "ok", "content": "", "tool_calls": [_call("write", {"path": "x.txt", "content": "x"})], "usage": {}}
            return {"status": "ok", "content": "好的，未写入", "tool_calls": [], "usage": {}}
        res = ToolRuntime(self.ws, approval="ask", approver=approver).run(
            [{"role": "user", "content": "写文件"}], model)
        self.assertEqual(res["status"], "ok")
        self.assertEqual(res["trace"][0]["status"], "denied")
        self.assertEqual(res["trace"][0]["approval"], "denied")
        self.assertFalse(os.path.exists(os.path.join(self.tmp, "x.txt")))
        self.assertEqual(answers, ["write"])

    def test_write_approved_executes(self):
        def model(msgs, tools):
            if msgs[-1].get("role") == "user":
                return {"status": "ok", "content": "", "tool_calls": [_call("write", {"path": "ok.txt", "content": "yes"})], "usage": {}}
            return {"status": "ok", "content": "写好了", "tool_calls": [], "usage": {}}
        res = ToolRuntime(self.ws, approval="ask", approver=lambda n, a, c: "approve").run(
            [{"role": "user", "content": "写"}], model)
        self.assertEqual(res["trace"][0]["status"], "ok")
        self.assertEqual(res["trace"][0]["approval"], "approved")
        self.assertEqual(open(os.path.join(self.tmp, "ok.txt"), encoding="utf-8").read(), "yes")

    def test_auto_approval_policy(self):
        def model(msgs, tools):
            if msgs[-1].get("role") == "user":
                return {"status": "ok", "content": "", "tool_calls": [_call("shell", {"command": "echo hi"})], "usage": {}}
            return {"status": "ok", "content": "done", "tool_calls": [], "usage": {}}
        res = ToolRuntime(self.ws, approval="auto").run([{"role": "user", "content": "跑"}], model)
        self.assertEqual(res["trace"][0]["status"], "ok")
        self.assertEqual(res["trace"][0]["approval"], "auto")

    def test_deny_policy_never_executes(self):
        def model(msgs, tools):
            if msgs[-1].get("role") == "user":
                return {"status": "ok", "content": "", "tool_calls": [_call("write", {"path": "p.txt", "content": "x"})], "usage": {}}
            return {"status": "ok", "content": "no", "tool_calls": [], "usage": {}}
        res = ToolRuntime(self.ws, approval="deny").run([{"role": "user", "content": "写"}], model)
        self.assertEqual(res["trace"][0]["status"], "denied")
        self.assertFalse(os.path.exists(os.path.join(self.tmp, "p.txt")))

    def test_bad_json_arguments_returned_to_model(self):
        def model(msgs, tools):
            if msgs[-1].get("role") == "user":
                return {"status": "ok", "content": "", "tool_calls": [{"id": "c0", "type": "function",
                        "function": {"name": "read", "arguments": "{bad"}}], "usage": {}}
            return {"status": "ok", "content": "参数错了", "tool_calls": [], "usage": {}}
        res = ToolRuntime(self.ws).run([{"role": "user", "content": "读"}], model)
        self.assertEqual(res["status"], "ok")
        self.assertEqual(res["trace"][0]["status"], "error")
        self.assertIn("JSON", res["trace"][0]["error"])

    def test_max_rounds(self):
        def model(msgs, tools):
            return {"status": "ok", "content": "", "tool_calls": [_call("read", {"path": "a.txt"})], "usage": {}}
        res = ToolRuntime(self.ws, max_rounds=3).run([{"role": "user", "content": "loop"}], model)
        self.assertEqual(res["status"], "error")
        self.assertEqual(res["error_kind"], "tool_limit")
        self.assertEqual(len(res["trace"]), 3)

    def test_cancel_stops_loop(self):
        flag = {"stop": False}
        def model(msgs, tools):
            flag["stop"] = True
            return {"status": "ok", "content": "", "tool_calls": [_call("read", {"path": "a.txt"})], "usage": {}}
        res = ToolRuntime(self.ws, should_stop=lambda: flag["stop"]).run(
            [{"role": "user", "content": "读"}], model)
        self.assertEqual(res["status"], "interrupted")

    def test_model_error_passthrough(self):
        res = ToolRuntime(self.ws).run([{"role": "user", "content": "hi"}],
            lambda m, t: {"status": "error", "layer": "upstream", "error_kind": "rate_limit", "reason": "429", "usage": {}})
        self.assertEqual(res["status"], "error"); self.assertEqual(res["error_kind"], "rate_limit")


class _StubProtocol:
    """直接测适配器 complete() 的协议解析（不经过 ToolRuntime）。"""
    pass


def _sse(*events):
    out = []
    for ev in events:
        out.append("data: [DONE]\n\n" if ev == "[DONE]" else "data: " + json.dumps(ev, ensure_ascii=False) + "\n\n")
    return "".join(out).encode("utf-8")


class AdapterProtocolTest(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.mkdtemp()
        self.addCleanup(lambda: shutil.rmtree(self.tmp, True))
        self.p = mock.patch.object(config, "BUILTIN_BASE_URL", "http://127.0.0.1:1/v1")
        self.p.start(); self.addCleanup(self.p.stop)
        self.pm = mock.patch.object(config, "BUILTIN_MODEL", "m")
        self.pm.start(); self.addCleanup(self.pm.stop)
        self.pl = mock.patch.object(config, "BUILTIN_LANE_MODELS", {})
        self.pl.start(); self.addCleanup(self.pl.stop)

    def test_tool_calls_only_is_not_empty_error(self):
        class Resp:
            status_code = 200
            headers = {"Content-Type": "text/event-stream"}
            def iter_lines(self, **kw):
                yield ("data: " + json.dumps({"choices": [{"delta": {"role": "assistant", "tool_calls": [
                    {"index": 0, "id": "c1", "function": {"name": "read", "arguments": "{\"pa"}}]}, "finish_reason": None}]})).encode()
                yield ("data: " + json.dumps({"choices": [{"delta": {"tool_calls": [
                    {"index": 0, "function": {"arguments": "th\": \"a.txt\"}"}}]}, "finish_reason": "tool_calls"}]})).encode()
                yield b"data: [DONE]"
            def close(self): pass
        captured = {}
        def post(url, headers=None, json=None, stream=None, timeout=None):
            captured["body"] = json; captured["headers"] = headers
            return Resp()
        with mock.patch("requests.post", side_effect=post):
            res = OpenAIAdapter("workbuddy").complete(
                [{"role": "user", "content": "hi"}],
                tools=TOOL_DEFS)
        self.assertEqual(res["status"], "ok")
        self.assertEqual(res["tool_calls"][0]["function"]["name"], "read")
        self.assertEqual(json.loads(res["tool_calls"][0]["function"]["arguments"]), {"path": "a.txt"})
        self.assertEqual(len(captured["body"]["tools"]), 8)
        self.assertIn("tools", captured["body"])

    def test_no_tools_key_when_tools_none(self):
        class Resp:
            status_code = 200; headers = {"Content-Type": "text/event-stream"}
            def iter_lines(self, **kw):
                yield b'data: {"choices":[{"delta":{"content":"ok"},"finish_reason":"stop"}]}'
                yield b"data: [DONE]"
            def close(self): pass
        captured = {}
        def post(url, headers=None, json=None, stream=None, timeout=None):
            captured["body"] = json; return Resp()
        with mock.patch("requests.post", side_effect=post):
            res = OpenAIAdapter("workbuddy").complete([{"role": "user", "content": "hi"}])
        self.assertEqual(res["content"], "ok")
        self.assertNotIn("tools", captured["body"])

    def test_tools_status(self):
        st = tools_status()
        self.assertIn("enabled", st)
        self.assertEqual(st["readonly_tools"], ["read", "glob", "grep", "web_fetch", "web_search"])


class AskNowToolsTest(unittest.TestCase):
    """_ask_now 打开 tools 时走循环、final 文本写 ctx、trace 落盘、关闭时旧行为不变。"""
    def setUp(self):
        self._env = mock.patch.dict(os.environ, {"PB_FORK": "0"})
        self._env.start(); self.addCleanup(self._env.stop)
        self._fork = mock.patch.object(pb_web, "FORK", False)
        self._fork.start(); self.addCleanup(self._fork.stop)
        self._old_state = dict(pb_web.STATE)
        self._old_runs = dict(pb_web.RUNS)
        self.addCleanup(self._restore)
        pb_web.STATE.clear(); pb_web.STATE.update(self._old_state)
        pb_web.RUNS.clear()
        pb_web.CANCEL.clear(); pb_web.STOP.clear()
        self.tmp = tempfile.mkdtemp()
        self.addCleanup(lambda: shutil.rmtree(self.tmp, True))
        self.ws = os.path.join(self.tmp, "ws"); os.makedirs(self.ws)
        with open(os.path.join(self.ws, "a.txt"), "w", encoding="utf-8") as f:
            f.write("hello from workspace\n")
        self.store = RunStore(self.tmp)
        self.store.bind({"topic": "t", "at": "2026-01-01T00:00:00", "ts": 1,
                         "lanes": [{"lane": "doubao", "driver": "cdp:doubao", "session_id": ""},
                                   {"lane": "workbuddy", "driver": "openai", "session_id": ""}]})
        pb_web.STATE.update({"run_id": self.store.run_id, "turns": [], "bound": {},
            "busy": False, "busy_agent": None, "busy_since": None, "progress": None,
            "stopping": False, "auto": False, "auto_fail": {}, "fail_hint": None,
            "status": "", "speaker": "doubao", "last_output": ""})
        self.worker = pb_web.Worker(); self.worker.store = self.store

    def _restore(self):
        pb_web.STATE.clear(); pb_web.STATE.update(self._old_state)
        pb_web.RUNS.clear(); pb_web.RUNS.update(self._old_runs)
        pb_web.CANCEL.clear(); pb_web.STOP.clear()

    class FakeAdapter:
        kind = "openai"; has_sessions = False; can_recover = False; name = "workbuddy"
        def __init__(self, resps): self.resps = list(resps); self.calls = 0; self.prompts = []
        def ask(self, prompt, timeout=0, on_progress=None, should_stop=None):
            self.calls += 1; self.prompts.append(prompt)
            return Turn(id="", agent="workbuddy", prompt="p", output="plain", status="ok",
                        started_at="2026-01-01T00:00:00", ended_at="2026-01-01T00:00:01",
                        duration_ms=100, finish_reason="stop", usage={"prompt_chars": 1})
        def complete(self, messages, tools=None, model=None, timeout=0, on_progress=None, should_stop=None):
            self.calls += 1; self.prompts.append((messages, tools))
            return self.resps[min(self.calls - 1, len(self.resps) - 1)]

    def _tool_sse_resp(self, name="read", args=None):
        return {"status": "ok", "content": "", "tool_calls": [_call(name, args or {"path": "a.txt"})],
                "usage": {"prompt_tokens": 3, "total_tokens": 3}, "finish_reason": "tool_calls"}

    def test_tools_enabled_runs_loop_and_stores_trace_but_ctx_only_final(self):
        adapter = self.FakeAdapter([
            self._tool_sse_resp("read", {"path": "a.txt"}),
            {"status": "ok", "content": "文件里写着 hello from workspace", "tool_calls": [],
             "usage": {"prompt_tokens": 5, "total_tokens": 5}, "finish_reason": "stop"},
        ])
        self.worker._ad = lambda name, driver="": adapter
        with mock.patch.object(config, "TOOLS_ENABLED", True), \
             mock.patch.object(config, "TOOLS_WORKSPACE", self.ws), \
             mock.patch.object(config, "TOOLS_APPROVAL", "ask"):
            turn = self.worker._ask_now("workbuddy", "读一下 a.txt", store=self.store)
        self.assertEqual(turn.status, "ok")
        self.assertEqual(turn.output, "文件里写着 hello from workspace")
        self.assertTrue(turn.extra.get("tool_trace"))
        self.assertEqual(turn.extra["tool_trace"][0]["tool"], "read")
        self.assertEqual(turn.extra["tool_trace"][0]["status"], "ok")
        # 纯文本 ask() 没被调用；complete() 调了两次
        self.assertEqual(adapter.calls, 2)
        # ctx 只留 user + 最终 assistant，不含中间工具消息
        recs, _ = __import__("patchbay.ctx", fromlist=["x"]).load_run(self.store.dir, "right")
        msgs = [r for r in recs if r.get("t") == "msg"]
        self.assertEqual([(m["role"], m["content"]) for m in msgs],
                         [("user", "读一下 a.txt"), ("assistant", "文件里写着 hello from workspace")])
        raw = json.dumps(recs, ensure_ascii=False)
        self.assertNotIn("tool_call_id", raw)

    def test_tools_disabled_keeps_plain_ask(self):
        adapter = self.FakeAdapter([])
        self.worker._ad = lambda name, driver="": adapter
        with mock.patch.object(config, "TOOLS_ENABLED", False):
            turn = self.worker._ask_now("workbuddy", "hi", store=self.store)
        self.assertEqual(adapter.calls, 1)
        self.assertEqual(turn.status, "ok")
        self.assertNotIn("tool_trace", turn.extra)

    def test_tools_do_not_apply_to_quiet_turns(self):
        adapter = self.FakeAdapter([self._tool_sse_resp("read"), {"status": "ok", "content": "x", "tool_calls": [], "usage": {}}])
        self.worker._ad = lambda name, driver="": adapter
        with mock.patch.object(config, "TOOLS_ENABLED", True), \
             mock.patch.object(config, "TOOLS_WORKSPACE", self.ws):
            turn = self.worker._ask_now("workbuddy", "hi", store=self.store, quiet=True)
        self.assertEqual(adapter.calls, 1)
        self.assertEqual(turn.output, "plain")

    def test_approval_roundtrip_m2(self):
        adapter = self.FakeAdapter([
            self._tool_sse_resp("write", {"path": "new.txt", "content": "written"}),
            {"status": "ok", "content": "写完了", "tool_calls": [], "usage": {"prompt_tokens": 2}, "finish_reason": "stop"},
        ])
        self.worker._ad = lambda name, driver="": adapter
        box = {}
        def run():
            with mock.patch.object(config, "TOOLS_ENABLED", True), \
                 mock.patch.object(config, "TOOLS_WORKSPACE", self.ws), \
                 mock.patch.object(config, "TOOLS_APPROVAL", "ask"), \
                 mock.patch.object(config, "TOOLS_APPROVAL_TIMEOUT", 10):
                box["turn"] = self.worker._ask_now("workbuddy", "写个文件", store=self.store)
        th = threading.Thread(target=run); th.start()
        # 等审批进入 pending
        import time; deadline = time.time() + 5
        ap = None
        while time.time() < deadline:
            ap = pb_web._pending_tool_approval()
            if ap: break
            time.sleep(0.05)
        self.assertIsNotNone(ap, "审批请求没有出现")
        self.assertEqual(ap["tool"], "write")
        code, body = pb_web._tool_approval_decision(ap["id"], "approve")
        self.assertEqual(code, 200); self.assertTrue(body["ok"])
        th.join(10)
        turn = box.get("turn")
        self.assertIsNotNone(turn); self.assertEqual(turn.status, "ok")
        self.assertEqual(turn.output, "写完了")
        self.assertEqual(open(os.path.join(self.ws, "new.txt"), encoding="utf-8").read(), "written")
        self.assertEqual(turn.extra["tool_trace"][0]["approval"], "approved")

    def test_approval_deny_and_bad_id(self):
        code, body = pb_web._tool_approval_decision("no-such-id", "approve")
        self.assertEqual(code, 404); self.assertFalse(body["ok"])
        code, body = pb_web._tool_approval_decision("no-such-id", "maybe")
        self.assertEqual(code, 400)


if __name__ == "__main__":
    unittest.main()
