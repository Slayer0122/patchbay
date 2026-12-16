"""步 5.5 验收：CDP 自动补抓 / client_unavailable 先 ready 再试 / openai 真重发。

A26 / A27 / A31（不连浏览器、不连真实网关）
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


def _turn(agent, *, status="error", layer="capture", kind="timeout",
          output="", prompt="p", reason="没抓到", duration_ms=100):
    return Turn(id="", agent=agent, prompt=prompt, output=output, status=status,
                started_at="2026-01-01T00:00:00", ended_at="2026-01-01T00:00:01",
                duration_ms=duration_ms, raw_ref="", extra={"reason": reason},
                usage={"prompt_chars": len(prompt)}, error_kind=kind, layer=layer)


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

    def _turn_file(self, tid):
        with open(self.store.turn_path(tid), encoding="utf-8") as f:
            return json.load(f)

    def _last_turn_id(self):
        return self.store.load_turns(self.store.root, self.store.run_id)[-1]["id"]


class CdpAutoRecoverTest(_Case):
    class FakeCdp:
        kind = "cdp"
        has_sessions = True
        can_recover = True
        name = "doubao"

        def __init__(self, out="补抓到的回答"):
            self.out = out
            self.asks = 0
            self.fetches = 0
            self.seen = []
            self.ready_calls = 0
            self.ready_ok = True

        def ask(self, prompt, timeout=0, on_progress=None, should_stop=None):
            self.asks += 1
            return _turn("doubao", status="timeout", layer="capture",
                         kind="timeout", output="", reason="没有抓到新增文本")

        def fetch(self, prompt, prior_prompts=None, wait=8.0):
            self.fetches += 1
            with pb_web.LOCK:
                self.seen.append({
                    "prompt": prompt,
                    "status": pb_web.STATE.get("status"),
                    "label": (pb_web.STATE.get("progress") or {}).get("label"),
                })
            return self.out

        def ready(self):
            self.ready_calls += 1
            return True, "ok"

        def current_session(self):
            return ""

    def test_capture_failure_auto_recovers_then_ok(self):
        ad = self.FakeCdp(out="页面里的回答")
        self.worker._ad = lambda name, driver="": ad
        turn = self.worker._ask_now("doubao", "问题原文", store=self.store)
        self.assertEqual(ad.asks, 1)        # 只发一次，绝不重发
        self.assertEqual(ad.fetches, 1)
        self.assertEqual(turn.status, "ok")
        self.assertEqual(turn.output, "页面里的回答")
        self.assertTrue(turn.extra.get("recovered"))
        self.assertEqual(turn.extra.get("original_status"), "timeout")
        self.assertNotIn("incomplete", turn.extra)
        self.assertEqual(ad.seen[0]["prompt"], "问题原文")
        self.assertTrue("重新读取页面" in (ad.seen[0]["label"] or "")
                        or "重新读取页面" in (ad.seen[0]["status"] or ""))
        raw = self._turn_file(turn.id)
        self.assertEqual(raw["status"], "ok")
        self.assertEqual(raw["output"], "页面里的回答")
        self.assertNotIn("incomplete", raw["extra"])
        self.assertEqual(pb_web.STATE["turns"][-1]["status"], "ok")
        self.assertIsNone(pb_web.STATE["fail_hint"])

    def test_recover_fails_asks_user_with_buttons(self):
        ad = self.FakeCdp(out="")
        self.worker._ad = lambda name, driver="": ad
        turn = self.worker._ask_now("doubao", "问题原文", store=self.store)
        self.assertEqual(ad.fetches, 1)
        self.assertEqual(ad.asks, 1)
        self.assertEqual(turn.status, "timeout")
        self.assertEqual((turn.layer, turn.error_kind), ("capture", "timeout"))
        raw = self._turn_file(turn.id)
        self.assertIn("incomplete", raw["extra"])
        hint = pb_web.STATE["fail_hint"]
        self.assertEqual(hint["action"], "ask_user")
        self.assertEqual([b["id"] for b in hint["buttons"]],
                         ["retry_turn", "refresh"])

    def test_extract_failed_status_error_is_recoverable(self):
        from patchbay import decide  # noqa: F401
        with mock.patch.object(self.worker, "on_recover") as mocked:
            # 手动 on_recover 的校验放宽由 _turn_recoverable 统一承担
            raw = {"status": "error", "layer": "capture",
                   "error_kind": "extract_failed", "output": "",
                   "extra": {"reason": "抽取器挂了"}}
            self.assertTrue(pb_web._turn_recoverable(raw))
            self.assertFalse(pb_web._turn_recoverable(
                {"status": "error", "layer": "transport",
                 "error_kind": "client_unavailable", "output": "",
                 "extra": {"reason": "连不上"}}))
        mocked.assert_not_called()

    def test_client_unavailable_ready_then_retry(self):
        ad = self.FakeCdp()
        seen = []

        def ask(prompt, timeout=0, on_progress=None, should_stop=None):
            ad.asks += 1
            if ad.asks == 1:
                return _turn("doubao", status="error", layer="transport",
                             kind="client_unavailable", output="",
                             reason="client_unavailable")
            return _turn("doubao", status="ok", layer="", kind="",
                         output="拉起后的回答", reason="")

        def ready():
            ad.ready_calls += 1
            with pb_web.LOCK:
                seen.append((pb_web.STATE.get("status"),
                             (pb_web.STATE.get("progress") or {}).get("label")))
            return True, "ok"

        ad.ask = ask
        ad.ready = ready
        self.worker._ad = lambda name, driver="": ad
        with mock.patch.object(pb_web, "_sleep_stoppable",
                               side_effect=lambda s, stop: True):
            turn = self.worker._ask_now("doubao", "问", store=self.store)
        self.assertEqual(turn.status, "ok")
        self.assertEqual(turn.output, "拉起后的回答")
        self.assertEqual(ad.ask_calls if hasattr(ad, "ask_calls") else ad.asks, 2)
        self.assertEqual(ad.ready_calls, 1)
        self.assertTrue(seen and ("拉起" in (seen[0][0] or "")
                                  or "拉起" in (seen[0][1] or "")), seen)

    def test_ready_fails_gives_ask_user_not_silent(self):
        ad = self.FakeCdp()
        ad.ready = lambda: (False, "找不到客户端")
        ad.ask = lambda prompt, timeout=0, on_progress=None, should_stop=None: _turn(
            "doubao", status="error", layer="transport",
            kind="client_unavailable", output="", reason="client_unavailable")
        self.worker._ad = lambda name, driver="": ad
        turn = self.worker._ask_now("doubao", "问", store=self.store)
        self.assertEqual(turn.status, "error")
        self.assertIn("客户端拉不起来", turn.extra.get("reason", ""))
        self.assertEqual(ad.fetches, 0)
        hint = pb_web.STATE["fail_hint"]
        self.assertEqual(hint["action"], "ask_user")
        self.assertTrue(hint["buttons"])


class OnRecoverClearsIncompleteTest(_Case):
    class FakeAdapter:
        can_recover = True
        has_sessions = True

        def fetch(self, prompt, prior_prompts=None, wait=8.0):
            return "补回来的"

        def current_session(self):
            return ""

    def test_manual_recover_patch_removes_incomplete(self):
        failed = _turn("doubao", status="timeout", layer="capture",
                       kind="timeout", reason="没有抓到新增文本")
        self.store.save(failed)
        self.assertIn("incomplete", self._turn_file(failed.id)["extra"])
        self.worker._ad = lambda name, driver="": self.FakeAdapter()
        self.worker.on_recover({"run_id": self.store.run_id, "tid": failed.id})
        raw = self._turn_file(failed.id)
        self.assertEqual(raw["status"], "ok")
        self.assertEqual(raw["output"], "补回来的")
        self.assertNotIn("incomplete", raw["extra"])
        self.assertTrue(raw["extra"].get("recovered"))


class OpenAiResendTest(_Case):
    class FakeOpenAI:
        kind = "openai"
        has_sessions = False
        can_recover = False
        name = "workbuddy"

        def __init__(self, turns, fail=False):
            self.turns = list(turns)
            self.prompts = []
            self.fail = fail

        def ask(self, prompt, timeout=0, on_progress=None, should_stop=None):
            self.prompts.append(prompt)
            if self.fail:
                return _turn("workbuddy", status="error", layer="upstream",
                             kind="auth", reason="密钥无效")
            return self.turns[min(len(self.prompts) - 1, len(self.turns) - 1)]

    def _ok(self, out):
        return _turn("workbuddy", status="ok", layer="", kind="", output=out,
                     reason="", prompt="p")

    def test_on_resend_really_calls_openai_again_without_dup_user(self):
        bad = self.FakeOpenAI([], fail=True)
        self.worker._ad = lambda name, driver="": bad
        self.worker._host_turn("老板原话", store=self.store, echo=False)
        failed = self.worker._ask_now("workbuddy", "老板原话", store=self.store)
        self.assertEqual(failed.status, "error")
        self.assertEqual(len(bad.prompts), 1)
        first_msgs = bad.prompts[0]
        self.assertEqual([m["role"] for m in first_msgs], ["system", "user"])

        good = self.FakeOpenAI([self._ok("重发成功")])
        self.worker._ad = lambda name, driver="": good
        self.worker.on_resend({"run_id": self.store.run_id, "tid": failed.id})
        self.assertEqual(len(good.prompts), 1)
        again = good.prompts[0]
        self.assertEqual([m["role"] for m in again],
                         ["system", "user"])   # 不重复追加 user
        self.assertEqual(again[-1]["content"], "老板原话")
        turns = self.store.load_turns(self.store.root, self.store.run_id)
        self.assertEqual(turns[-1]["status"], "ok")
        self.assertEqual(turns[-1]["output"], "重发成功")
        recs, _ = ctx.load_run(self.store.dir, "right")
        msgs = [r for r in recs if r.get("t") == "msg"]
        self.assertEqual([(m["role"], m["content"]) for m in msgs],
                         [("user", "老板原话"),
                          ("assistant", "重发成功")])
        self.assertTrue(all(m.get("turn_id") != failed.id or m["role"] != "assistant"
                            for m in msgs))


if __name__ == "__main__":
    unittest.main()
