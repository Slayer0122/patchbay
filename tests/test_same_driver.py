"""步 7（第二步）验收：两槽同 driver 放开，按 driver 串行（A21）。"""

import os
import shutil
import sys
import tempfile
import threading
import time
import unittest
from unittest import mock

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

from patchbay.adapters.base import Turn  # noqa: E402
from patchbay.store import RunStore  # noqa: E402
import pb_web  # noqa: E402


class Tracker:
    def __init__(self):
        self.lock = threading.Lock()
        self.cur = ""
        self.active = 0
        self.max_active = 0
        self.events = []


class FakeCdp:
    kind = "cdp"
    has_sessions = True
    can_recover = False

    def __init__(self, name, tracker, sid):
        self.name = name
        self.tracker = tracker
        self.sid = sid

    def current_session(self):
        return self.tracker.cur

    def open_session(self, sid):
        self.tracker.cur = str(sid)
        return True

    def ask(self, prompt, timeout=0, on_progress=None, should_stop=None):
        tr = self.tracker
        with tr.lock:
            tr.active += 1
            tr.max_active = max(tr.max_active, tr.active)
            tr.events.append((self.name, tr.cur))
        time.sleep(0.08)
        with tr.lock:
            tr.active -= 1
        return Turn(id="", agent=self.name, prompt="p", output=f"答:{self.name}",
                    status="ok", started_at="x", ended_at="y", duration_ms=80,
                    finish_reason="stop")


class SameDriverSerialTest(unittest.TestCase):
    def setUp(self):
        self._env = mock.patch.dict(os.environ, {"PB_FORK": "0"})
        self._env.start()
        self.addCleanup(self._env.stop)
        self._fork = mock.patch.object(pb_web, "FORK", False)
        self._fork.start()
        self.addCleanup(self._fork.stop)
        self._old_state = dict(pb_web.STATE)
        self._old_runs = dict(pb_web.RUNS)
        self._old_root = pb_web.ROOT
        self.addCleanup(self._restore)
        pb_web.STATE.clear()
        pb_web.STATE.update(self._old_state)
        pb_web.RUNS.clear()
        pb_web.CANCEL.clear()
        pb_web.STOP.clear()
        self.tmp = tempfile.mkdtemp()
        self.addCleanup(lambda: shutil.rmtree(self.tmp, True))
        pb_web.ROOT = self.tmp
        self.store = RunStore(self.tmp)
        self.store.bind({"topic": "同 driver", "at": "2026-01-01T00:00:00", "ts": 1,
                         "lanes": [
                             {"lane": "doubao", "driver": "cdp:doubao", "session_id": "s1"},
                             {"lane": "workbuddy", "driver": "cdp:doubao", "session_id": "s2"},
                         ]})
        pb_web.STATE.update({
            "run_id": self.store.run_id, "turns": [], "bound": {},
            "busy": False, "busy_agent": None, "busy_since": None,
            "progress": None, "stopping": False, "auto": False,
            "auto_rounds": 0, "auto_max": 12, "auto_sign": 0, "auto_stop": None,
            "auto_fail": {}, "fail_hint": None, "status": "",
            "speaker": "workbuddy", "last_output": "",
        })

    def _restore(self):
        pb_web.STATE.clear()
        pb_web.STATE.update(self._old_state)
        pb_web.RUNS.clear()
        pb_web.RUNS.update(self._old_runs)
        pb_web.CANCEL.clear()
        pb_web.STOP.clear()
        pb_web.ROOT = self._old_root

    def test_two_lanes_same_cdp_driver_serialize_and_keep_sessions(self):
        tracker = Tracker()
        adapters = {"doubao": FakeCdp("doubao", tracker, "s1"),
                    "workbuddy": FakeCdp("workbuddy", tracker, "s2")}
        worker = pb_web.Worker()
        worker.store = self.store
        worker._ad = lambda name, driver="": adapters[name]
        barrier = threading.Barrier(2)
        results = {}

        def run(name):
            barrier.wait()
            results[name] = worker._ask_now(name, "问题-" + name, store=self.store)

        ts = [threading.Thread(target=run, args=(n,)) for n in ("doubao", "workbuddy")]
        for t in ts:
            t.start()
        for t in ts:
            t.join(10)
        for t in ts:
            self.assertFalse(t.is_alive(), "ask 线程未结束（可能死锁）")
        self.assertEqual(set(results), {"doubao", "workbuddy"})
        for n, trn in results.items():
            self.assertIsNotNone(trn, n)
            self.assertEqual(trn.status, "ok", n)
            self.assertEqual(trn.output, f"答:{n}")
        # ① 两个 lane 的 ask 绝不重叠（同一客户端页面串行）
        self.assertEqual(tracker.max_active, 1)
        # ② 每个槽位发出去时页面确实在它自己的 session_id 上，没有串话
        self.assertEqual(set(tracker.events),
                         {("doubao", "s1"), ("workbuddy", "s2")})
        # ③ 两轮都落在同一个 run 且 id 不冲突
        turns = self.store.load_turns(self.store.root, self.store.run_id)
        self.assertEqual(sorted(t["agent"] for t in turns), ["doubao", "workbuddy"])
        self.assertEqual(len({t["id"] for t in turns}), 2)
        self.assertTrue(all(t["status"] == "ok" for t in turns))


if __name__ == "__main__":
    unittest.main()
