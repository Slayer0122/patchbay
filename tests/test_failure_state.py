"""步 5 验收：失败状态化（§5.5）——A7 / A8 / A20 / A25 / A28。

不连浏览器/网关：用临时 RunStore + 假适配器/假 Turns 验证。
"""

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


def _turn(agent="workbuddy", *, status="error", layer="upstream",
          kind="auth", reason="密钥无效", output="", prompt="p",
          duration_ms=1234):
    return Turn(
        id="", agent=agent, prompt=prompt, output=output, status=status,
        started_at="2026-01-01T00:00:00", ended_at="2026-01-01T00:00:01",
        duration_ms=duration_ms, raw_ref="", extra={"reason": reason},
        usage={"prompt_chars": len(prompt)}, error_kind=kind, layer=layer,
    )


class StoreIncompleteTest(unittest.TestCase):
    def setUp(self):
        self.root = tempfile.mkdtemp()
        self.addCleanup(lambda: __import__("shutil").rmtree(self.root, True))
        self._env = mock.patch.dict(os.environ, {"PB_FORK": "0"})
        self._env.start()
        self.addCleanup(self._env.stop)
        self.store = RunStore(self.root)

    def _read(self, tid):
        with open(self.store.turn_path(tid), encoding="utf-8") as f:
            return json.load(f)

    def test_failed_turn_gets_incomplete(self):
        turn = _turn(prompt="老板这一轮说的原话", duration_ms=37123)
        self.store.save(turn)
        raw = self._read(turn.id)
        self.assertEqual(raw["extra"]["incomplete"], {
            "layer": "upstream", "error_kind": "auth",
            "duration_ms": 37123, "prompt": "老板这一轮说的原话",
        })
        self.assertEqual((raw["layer"], raw["error_kind"]),
                         ("upstream", "auth"))

    def test_missing_layer_kind_filled_on_save(self):
        turn = _turn(status="interrupted", layer="", kind="", reason="用户停止")
        self.store.save(turn)
        raw = self._read(turn.id)
        self.assertEqual((raw["layer"], raw["error_kind"]), ("user", "cancelled"))
        inc = raw["extra"]["incomplete"]
        self.assertEqual((inc["layer"], inc["error_kind"]), ("user", "cancelled"))

    def test_ok_turn_has_no_incomplete(self):
        turn = _turn(status="ok", layer="", kind="", reason="",
                     output="答", prompt="问")
        self.store.save(turn)
        self.assertNotIn("incomplete", self._read(turn.id)["extra"])

    def test_patch_to_ok_removes_incomplete(self):
        turn = _turn(prompt="问", duration_ms=10)
        self.store.save(turn)
        self.assertIn("incomplete", self._read(turn.id)["extra"])
        extra = dict(self._read(turn.id)["extra"])
        extra.update({"reason": "", "recovered": True})
        self.store.patch_turn(turn.id, output="补到了", status="ok", extra=extra)
        raw = self._read(turn.id)
        self.assertEqual(raw["status"], "ok")
        self.assertNotIn("incomplete", raw["extra"])
        self.assertEqual(raw["output"], "补到了")


class _WorkerCase(unittest.TestCase):
    def setUp(self):
        self._env = mock.patch.dict(os.environ, {"PB_FORK": "0"})
        self._env.start()
        self.addCleanup(self._env.stop)
        self._fork = mock.patch.object(pb_web, "FORK", False)
        self._fork.start()
        self.addCleanup(self._fork.stop)
        self._old_state = dict(pb_web.STATE)
        self._old_runs = dict(pb_web.RUNS)
        self.addCleanup(self._restore_globals)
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
            "auto_rounds": 0, "auto_max": 12, "auto_sign": 0,
            "auto_stop": None, "auto_fail": {}, "fail_hint": None,
            "status": "", "speaker": "workbuddy", "last_output": "",
        })
        self.worker = pb_web.Worker()
        self.worker.store = self.store

    def _restore_globals(self):
        pb_web.STATE.clear()
        pb_web.STATE.update(self._old_state)
        pb_web.RUNS.clear()
        pb_web.RUNS.update(self._old_runs)
        pb_web.CANCEL.clear()
        pb_web.STOP.clear()

    def _last_turn_json(self):
        with open(self.store.turn_path(pb_web.STATE["turns"][-1]["id"]),
                  encoding="utf-8") as f:
            return json.load(f)


class AskNowFailureTest(_WorkerCase):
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

    def test_failed_turn_metadata_prompt_and_ctx(self):
        adapter = self.Fake([_turn(status="error", layer="upstream",
                                   kind="auth", reason="密钥无效",
                                   output="", duration_ms=1234)])
        self.worker._ad = lambda name, driver="": adapter
        self.worker._host_turn("老板原话", store=self.store, echo=False)
        turn = self.worker._ask_now("workbuddy", "老板原话", store=self.store)
        self.assertEqual(turn.status, "error")
        raw = self._last_turn_json()
        self.assertEqual(raw["prompt"], "老板原话")
        inc = raw["extra"]["incomplete"]
        self.assertEqual(inc, {"layer": "upstream", "error_kind": "auth",
                               "duration_ms": 1234, "prompt": "老板原话"})
        # ctx：只有真实 user 原文，没有 assistant、没有 incomplete/机器话
        recs, _ = ctx.load_run(self.store.dir, "right")
        msgs = [r for r in recs if r.get("t") == "msg"]
        self.assertEqual([(m["role"], m["origin"], m["content"], m["turn_id"])
                          for m in msgs],
                         [("user", "host", "老板原话", "")])
        with open(os.path.join(self.store.dir, "ctx", "right.jsonl"),
                  encoding="utf-8") as f:
            raw_ctx = f.read()
        self.assertNotIn("incomplete", raw_ctx)
        self.assertNotIn("上一轮没有正常完成", raw_ctx)
        self.assertNotIn(str(raw["id"]), [m.get("turn_id") for m in msgs])

    def test_quiet_call_restores_prompt_too(self):
        adapter = self.Fake([_turn(status="ok", layer="", kind="", reason="",
                                   output="复盘答案", prompt="adapter-side")])
        self.worker._ad = lambda name, driver="": adapter
        turn = self.worker._ask_now("workbuddy", "复盘原文", store=self.store,
                                    quiet=True)
        self.assertEqual(turn.prompt, "复盘原文")
        turns = self.store.load_turns(self.store.root, self.store.run_id)
        with open(self.store.turn_path(turns[-1]["id"]), encoding="utf-8") as f:
            raw = json.load(f)
        self.assertEqual(raw["prompt"], "复盘原文")

    def test_empty_ok_is_converted_and_retried_once(self):
        adapter = self.Fake([
            _turn(status="ok", layer="", kind="", reason="", output="   "),
            _turn(status="ok", layer="", kind="", reason="", output="   "),
        ])
        self.worker._ad = lambda name, driver="": adapter
        with mock.patch.object(pb_web, "_sleep_stoppable",
                               side_effect=lambda s, stop: True):
            turn = self.worker._ask_now("workbuddy", "问", store=self.store)
        self.assertEqual(adapter.calls, 2)
        self.assertEqual(turn.status, "error")
        self.assertEqual((turn.layer, turn.error_kind),
                         ("upstream", "server_error"))
        self.assertIn("上游返回空内容", turn.extra.get("reason", ""))
        hint = pb_web.STATE["fail_hint"]
        self.assertEqual(hint["action"], "ask_user")
        self.assertTrue(hint["buttons"])
        raw = self._last_turn_json()
        self.assertEqual(raw["status"], "error")
        self.assertIn("incomplete", raw["extra"])
        recs, _ = ctx.load_run(self.store.dir, "right")
        msgs = [r for r in recs if r.get("t") == "msg"]
        self.assertEqual([m["role"] for m in msgs], ["user"])

    def test_cancelled_classification(self):
        adapter = self.Fake([_turn(status="interrupted", layer="user",
                                   kind="cancelled", reason="用户停止",
                                   output="", prompt="p")])
        self.worker._ad = lambda name, driver="": adapter
        turn = self.worker._ask_now("workbuddy", "问", store=self.store)
        self.assertEqual(turn.status, "interrupted")
        raw = self._last_turn_json()
        self.assertEqual((raw["error_kind"], raw["layer"]),
                         ("cancelled", "user"))
        self.assertIsNone(pb_web.STATE["fail_hint"])
        self.assertEqual(pb_web.STATE["auto_fail"], {})


class BreakerTest(_WorkerCase):
    def _auto_after_fail(self, turn):
        with mock.patch.object(self.worker, "_auto_log"):
            self.worker._auto_after_fail(turn, turn.agent, 0)

    def test_breaker_limit_and_reason(self):
        pb_web.STATE["auto"] = True
        pb_web.STATE["auto_fail"] = {}
        pb_web.STATE["auto_stop"] = None
        t = _turn(status="error", layer="upstream", kind="server_error")
        with mock.patch.object(pb_web, "auto_beep"):
            self._auto_after_fail(t)
            self._auto_after_fail(t)
            self.assertTrue(pb_web.STATE["auto"])
            self.assertIsNone(pb_web.STATE["auto_stop"])
            self._auto_after_fail(t)
        self.assertFalse(pb_web.STATE["auto"])
        self.assertEqual(pb_web.STATE["auto_stop"]["reason"],
                         "upstream/server_error 连续 3 轮（上限 3）")

    def test_cancelled_not_counted(self):
        pb_web.STATE["auto"] = True
        pb_web.STATE["auto_fail"] = {}
        pb_web.STATE["auto_stop"] = None
        t = _turn(status="interrupted", layer="user", kind="cancelled",
                  reason="用户停止")
        self._auto_after_fail(t)
        self.assertTrue(pb_web.STATE["auto"])
        self.assertEqual(pb_web.STATE["auto_fail"], {})
        self.assertIsNone(pb_web.STATE["auto_stop"])


class RelaySourceTest(_WorkerCase):
    def _capture_next(self):
        box = {}
        self.worker._submit_ask = (
            lambda name, text, **kw: box.update({"name": name, "text": text})
            or True)
        ok = self.worker.on_next("", {}, "boss")
        return ok, box

    def test_failed_turn_uses_full_prompt_from_turn_file(self):
        long = "老板原话-" + "长" * 700
        failed = _turn(status="timeout", layer="capture", kind="timeout",
                       reason="没有抓到新增文本", output="", prompt=long)
        self.store.save(failed)
        pb_web.STATE["turns"] = [{
            "id": failed.id, "agent": "workbuddy", "status": "timeout",
            "output": "", "reason": "没有抓到新增文本", "prompt": long[:600],
        }]
        pb_web.STATE["speaker"] = "workbuddy"
        pb_web.STATE["last_output"] = "旧的成功回答"
        ok, box = self._capture_next()
        self.assertTrue(ok)
        self.assertEqual(box["text"], long.strip())
        self.assertEqual(len(box["text"]), len(long))
        self.assertNotEqual(box["text"], "旧的成功回答")

    def test_interrupted_turn_uses_prompt_not_last_output(self):
        long = "暂停前原话-" + "字" * 700
        stopped = _turn(status="interrupted", layer="user", kind="cancelled",
                        reason="用户停止", output="部分产出", prompt=long)
        self.store.save(stopped)
        pb_web.STATE["turns"] = [{
            "id": stopped.id, "agent": "workbuddy", "status": "interrupted",
            "output": "部分产出", "reason": "用户停止", "prompt": long[:600],
        }]
        pb_web.STATE["speaker"] = "workbuddy"
        pb_web.STATE["last_output"] = "旧的成功回答"
        ok, box = self._capture_next()
        self.assertTrue(ok)
        self.assertEqual(box["text"], long.strip())
        self.assertNotEqual(box["text"], "旧的成功回答")
        self.assertNotEqual(box["text"], "部分产出")

    def test_ok_turn_still_relays_output(self):
        ok_turn = _turn(status="ok", layer="", kind="", reason="",
                        output="这一轮的成功回答", prompt="原问题")
        self.store.save(ok_turn)
        pb_web.STATE["turns"] = [{
            "id": ok_turn.id, "agent": "workbuddy", "status": "ok",
            "output": "这一轮的成功回答", "reason": "", "prompt": "原问题",
        }]
        pb_web.STATE["speaker"] = "workbuddy"
        pb_web.STATE["last_output"] = "这一轮的成功回答"
        ok, box = self._capture_next()
        self.assertTrue(ok)
        self.assertEqual(box["text"], "这一轮的成功回答")


if __name__ == "__main__":
    unittest.main()
