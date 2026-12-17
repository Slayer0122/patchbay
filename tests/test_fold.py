"""步 5.6 验收：fold/unfold 用户点名压缩（§4.6 R3，A12/A29）。"""

import json
import os
import sys
import tempfile
import unittest
from unittest import mock

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

from patchbay import ctx  # noqa: E402
from patchbay.adapters.base import Turn  # noqa: E402
from patchbay.store import RunStore  # noqa: E402
import pb_web  # noqa: E402


def _make_ctx(store, rounds=10, tail_user="当前问题：请接着上文继续"):
    """run/sys + N 轮 user/assistant + 一条当前未回答的 user（失败轮的原文）。"""
    run = ctx.make_run(
        run_id=store.run_id, lane="workbuddy",
        layers=[{"lane": "doubao", "driver": "cdp:doubao"},
                {"lane": "workbuddy", "driver": "openai"}],
        created_at="2026-01-01T00:00:00", model="test-model",
        key_env="PATCHBAY_LLM_KEY", upstream="http://x/v1")
    recs = [run, ctx.make_sys(epoch=1, text="SYS-PROMPT", at="2026-01-01T00:00:00")]
    mid = 1
    for i in range(1, rounds + 1):
        recs.append(ctx.make_msg(
            id=f"m{mid:05d}", epoch=1, role="user", origin="host",
            content=f"第{i}轮问题 " + "问" * 80, turn_id="",
            at="2026-01-01T00:00:01"))
        mid += 1
        recs.append(ctx.make_msg(
            id=f"m{mid:05d}", epoch=1, role="assistant", origin="self",
            content=f"第{i}轮回答 " + "答" * 140,
            turn_id=f"{i:04d}", status="ok", at="2026-01-01T00:00:02"))
        mid += 1
    recs.append(ctx.make_msg(
        id=f"m{mid:05d}", epoch=1, role="user", origin="host",
        content=tail_user, turn_id="", at="2026-01-01T00:00:03"))
    ctx.append_ctx(store.dir, "right", recs)
    return recs


def _too_long_turn(prompt, chars, agent="workbuddy"):
    return Turn(id="", agent=agent, prompt=prompt, output="", status="error",
                started_at="2026-01-01T00:00:10", ended_at="2026-01-01T00:00:11",
                duration_ms=1000, raw_ref="", extra={"reason": "maximum context length"},
                usage={"prompt_chars": chars}, error_kind="too_long", layer="policy")


class _Case(unittest.TestCase):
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
        self._old_root = pb_web.ROOT
        pb_web.ROOT = self.tmp
        self.store = RunStore(self.tmp)
        self.store.bind({"topic": "t", "at": "2026-01-01T00:00:00", "ts": 1,
                         "lanes": [
                             {"lane": "doubao", "driver": "cdp:doubao", "session_id": ""},
                             {"lane": "workbuddy", "driver": "openai", "session_id": ""},
                         ]})
        pb_web.STATE.update({
            "run_id": self.store.run_id, "turns": [], "bound": {},
            "busy": False, "busy_agent": None, "busy_since": None,
            "progress": None, "stopping": False, "auto": False,
            "auto_rounds": 0, "auto_max": 12, "auto_sign": 0, "auto_stop": None,
            "auto_fail": {}, "fail_hint": None, "status": "",
            "speaker": "workbuddy", "last_output": "",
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
        pb_web.ROOT = self._old_root

    def _records(self):
        recs, _ = ctx.load_run(self.store.dir, "right")
        return recs

    def _folds(self):
        return [r for r in self._records() if r.get("t") == "fold"]


class FoldTest(_Case):
    class Fake:
        kind = "openai"
        has_sessions = False
        can_recover = False
        name = "workbuddy"

        def __init__(self, summary="摘要正文：决定都保留", summary_fail=False):
            self.summary = summary
            self.summary_fail = summary_fail
            self.prompts = []

        def ask(self, prompt, timeout=0, on_progress=None, should_stop=None):
            self.prompts.append(prompt)
            if isinstance(prompt, str):
                if self.summary_fail:
                    return Turn(id="", agent="workbuddy", prompt=prompt, output="",
                                status="error", started_at="x", ended_at="y",
                                duration_ms=1, extra={"reason": "摘要调用挂了"},
                                error_kind="server_error", layer="upstream")
                return Turn(id="", agent="workbuddy", prompt=prompt,
                            output=self.summary, status="ok",
                            started_at="x", ended_at="y", duration_ms=1,
                            finish_reason="stop")
            return Turn(id="", agent="workbuddy", prompt="p", output="重发后的回答",
                        status="ok", started_at="x", ended_at="y", duration_ms=1,
                        finish_reason="stop")

    def _setup_failed_turn(self):
        recs = _make_ctx(self.store, rounds=10)
        view, _ = ctx.build_view(recs)
        chars = sum(len(m.get("content") or "") for m in view)
        raw = _too_long_turn("当前问题：请接着上文继续", chars)
        self.store.save(raw)
        return raw, view, chars

    def test_fold_now_compresses_resends_and_writes_record(self):
        raw, view0, chars = self._setup_failed_turn()
        msg_ids_before = [r.get("id") for r in self._records() if r.get("t") == "msg"]
        ad = self.Fake("摘要正文：决定都保留")
        self.worker._ad = lambda name, driver="": ad
        self.worker.on_fold({"run_id": self.store.run_id, "tid": raw.id})
        # 两次 ask：一次摘要（str，固定模板，不带 persona），一次重发（messages 列表）
        self.assertEqual(len(ad.prompts), 2)
        summary_prompt, resent = ad.prompts[0], ad.prompts[1]
        self.assertIsInstance(summary_prompt, str)
        self.assertTrue(summary_prompt.startswith(pb_web.FOLD_PROMPT_TEMPLATE))
        self.assertNotIn("身份约束", summary_prompt)
        self.assertNotIn("自动接力", summary_prompt)
        self.assertIsInstance(resent, list)
        self.assertEqual(resent[-1]["role"], "user")
        self.assertEqual(resent[-1]["content"], "当前问题：请接着上文继续")
        # 只折一段，范围是最早活跃原文、保护最近 4 轮
        folds = self._folds()
        self.assertEqual(len(folds), 1)
        f = folds[0]
        self.assertEqual(f["block"], "b1")
        self.assertEqual(f["epoch"], 1)
        self.assertEqual(f["summary"], "摘要正文：决定都保留")
        self.assertEqual(f["extra"], {"fold_reason": "too_long"})
        self.assertEqual(f["range"], [f["range"][0], f["range"][1]])
        # 原文一条不删（折叠记录是纯追加；重发成功只追加新 assistant 一条）
        after_ids = [r.get("id") for r in self._records()
                     if r.get("t") == "msg"]
        self.assertEqual(after_ids[:len(msg_ids_before)], msg_ids_before)
        self.assertEqual(len(after_ids), len(msg_ids_before) + 1)
        # 视图变短
        new_view, diag = ctx.build_view(self._records())
        short_chars = sum(len(m.get("content") or "") for m in new_view)
        self.assertLess(short_chars, chars)
        # 重发用的就是折后视图 + 当前问题；本轮成功落盘
        self.assertLess(sum(len(m.get("content") or "") for m in resent), chars)
        turns = self.store.load_turns(self.store.root, self.store.run_id)
        self.assertEqual(turns[-1]["status"], "ok")
        self.assertEqual(turns[-1]["output"], "重发后的回答")
        self.assertTrue(any(r.get("t") == "msg" and r.get("role") == "assistant"
                            and r.get("content") == "重发后的回答"
                            for r in self._records()))

    def test_fold_range_respects_last_four_rounds(self):
        recs = _make_ctx(self.store, rounds=10)
        plan = pb_web._fold_plan(recs, trigger_chars=10 ** 9)
        self.assertIsNotNone(plan)
        all_msgs = [r for r in recs if r.get("t") == "msg"]
        selected_ids = [r.get("id") for r in plan["records"]]
        # 最近 4 轮 assistant（0007-0010）及其前面的 user 不能折；尾部当前问题也不能折
        last4_assist = [m.get("id") for m in all_msgs
                        if m.get("role") == "assistant"][-4:]
        for mid in last4_assist:
            self.assertNotIn(mid, selected_ids)
        self.assertNotIn(all_msgs[-1].get("id"), selected_ids)
        # 选的是最早连续的原文
        self.assertEqual(selected_ids[0], all_msgs[0].get("id"))
        self.assertEqual(selected_ids[-1], all_msgs[len(selected_ids) - 1].get("id"))
        self.assertLessEqual(len(selected_ids), len(all_msgs) - 9)

    def test_unfold_restores_view_byte_identical(self):
        recs = _make_ctx(self.store, rounds=10)
        view0, _ = ctx.build_view(recs)
        plan = pb_web._fold_plan(recs, trigger_chars=10 ** 9)
        fold = ctx.make_fold(block="b1", start=plan["start"], end=plan["end"],
                             summary="摘要", epoch=1)
        ctx.append_ctx(self.store.dir, "right", [fold])
        view1, _ = ctx.build_view(self._records())
        self.assertNotEqual(ctx.view_sha256(view1), ctx.view_sha256(view0))
        code, body = pb_web._unfold_action(
            {"run_id": self.store.run_id, "block": "b1"}, root=self.tmp)
        self.assertEqual(code, 200)
        self.assertEqual(body["action"], "unfold")
        view2, _ = ctx.build_view(self._records())
        self.assertEqual(ctx.view_sha256(view2), ctx.view_sha256(view0))

    def test_summary_failure_writes_no_fold_and_does_not_resend(self):
        raw, _, _ = self._setup_failed_turn()
        ad = self.Fake(summary_fail=True)
        self.worker._ad = lambda name, driver="": ad
        self.worker.on_fold({"run_id": self.store.run_id, "tid": raw.id})
        self.assertEqual(len(ad.prompts), 1)       # 只有摘要调用，没有重发
        self.assertEqual(self._folds(), [])
        turns = self.store.load_turns(self.store.root, self.store.run_id)
        self.assertEqual(len(turns), 1)            # 没有新回合
        hint = pb_web.STATE["fail_hint"]
        self.assertEqual(hint["layer"], "upstream")
        self.assertTrue(hint.get("visible"))
        self.assertTrue(hint.get("buttons"))

    def test_no_foldable_range_prunes_fold_button(self):
        # 只有 4 轮（全部属于「最近 4 轮」）→ 不能再折
        _make_ctx(self.store, rounds=4)
        view, _ = ctx.build_view(self._records())
        chars = sum(len(m.get("content") or "") for m in view)
        raw = _too_long_turn("当前问题：请接着上文继续", chars)
        self.store.save(raw)
        pb_web.STATE["fail_hint"] = {
            "action": "ask_user", "visible": True,
            "message": "这段对话太长了，模型装不下", "layer": "policy",
            "kind": "too_long", "turn_id": raw.id, "agent": "workbuddy",
            "buttons": [{"id": "switch_model", "label": "换个模型"},
                        {"id": "fold_now", "label": "压缩前文并继续"}],
            "counts_toward_breaker": True,
        }
        ad = self.Fake("不该被调用")
        self.worker._ad = lambda name, driver="": ad
        self.worker.on_fold({"run_id": self.store.run_id, "tid": raw.id})
        self.assertEqual(ad.prompts, [])           # 没得折就不调摘要
        self.assertEqual(self._folds(), [])
        hint = pb_web.STATE["fail_hint"]
        ids = [b.get("id") for b in hint.get("buttons") or []]
        self.assertNotIn("fold_now", ids)
        self.assertEqual(ids, ["switch_model"])

    def test_too_long_hint_keeps_fold_when_history_foldable(self):
        _make_ctx(self.store, rounds=10)
        view, _ = ctx.build_view(self._records())
        chars = sum(len(m.get("content") or "") for m in view)
        class Bad:
            kind = "openai"
            has_sessions = False
            can_recover = False
            name = "workbuddy"
            def ask(self, prompt, timeout=0, on_progress=None, should_stop=None):
                return _too_long_turn("当前问题：请接着上文继续", chars)
        self.worker._ad = lambda name, driver="": Bad()
        self.worker._ask_now("workbuddy", "当前问题：请接着上文继续",
                             store=self.store)
        hint = pb_web.STATE["fail_hint"]
        self.assertEqual([b["id"] for b in hint["buttons"]],
                         ["switch_model", "fold_now"])

    def test_switch_model_lists_and_queues_with_override(self):
        raw, _, _ = self._setup_failed_turn()
        with mock.patch.object(pb_web.upstream, "configured_models", return_value=[]), \
             mock.patch.object(pb_web.upstream, "probe",
                               return_value=["m-a", "m-b"]) as probe:
            code, body = pb_web._retry_action(
                {"run_id": self.store.run_id, "turn_id": raw.id,
                 "button": "switch_model"}, root=self.tmp)
        self.assertEqual(code, 200)
        self.assertEqual(body["action"], "switch_model")
        self.assertEqual(body["models"], ["m-a", "m-b"])
        probe.assert_called_once()
        with mock.patch.object(pb_web, "CMD") as cmd:
            code, body = pb_web._retry_action(
                {"run_id": self.store.run_id, "turn_id": raw.id,
                 "button": "switch_model", "model": "m-b"}, root=self.tmp)
        self.assertEqual(code, 200)
        self.assertEqual(body["action"], "switch_model")
        self.assertTrue(body["queued"])
        kind, payload = cmd.put.call_args.args[0]
        self.assertEqual(kind, "resend")
        self.assertEqual(payload["model"], "m-b")

    def test_openai_adapter_receives_model_override(self):
        # OpenAIAdapter.ask 的 model 形参原样进请求 payload 与 extra.model
        from patchbay.adapters.openai import OpenAIAdapter
        from tests.test_openai import OpenAIAdapterTest
        # 轻量走桩服务：复用 test_openai 的 Fake 不现实，直接 mock requests.post
        class Resp:
            status_code = 200
            headers = {"Content-Type": "application/json", "x-request-id": "r1"}
            def json(self):
                return {"id": "c1", "choices": [{
                    "message": {"role": "assistant", "content": "好"},
                    "finish_reason": "stop"}]}
            text = ""
            def close(self):
                pass
        with mock.patch.object(pb_web.upstream, "settings", return_value={
                "base_url": "http://x/v1", "api_key_env": "K",
                "model": "base-model", "timeout": 10}), \
             mock.patch("patchbay.adapters.openai.requests.post",
                        return_value=Resp()) as post:
            t = OpenAIAdapter("workbuddy").ask("问", timeout=5, model="m-b")
        self.assertEqual(t.status, "ok")
        self.assertEqual(post.call_args.kwargs["json"]["model"], "m-b")
        self.assertEqual(t.extra.get("model"), "m-b")

    def test_retry_fold_now_queues_fold_command(self):
        raw, _, _ = self._setup_failed_turn()
        with mock.patch.object(pb_web, "CMD") as cmd:
            code, body = pb_web._retry_action(
                {"run_id": self.store.run_id, "turn_id": raw.id,
                 "button": "fold_now"}, root=self.tmp)
        self.assertEqual(code, 200)
        self.assertEqual(body["action"], "fold_now")
        self.assertTrue(body.get("queued"))
        kind, payload = cmd.put.call_args.args[0]
        self.assertEqual(kind, "fold")
        self.assertEqual((payload["run_id"], payload["tid"]),
                         (self.store.run_id, raw.id))



if __name__ == "__main__":
    unittest.main()
