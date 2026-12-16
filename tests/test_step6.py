"""步 6 验收：usage 口径 / runs stats+gc+candidates / 折叠入口 / 前端骨架。"""

import json
import os
import sys
import tempfile
import time
import unittest
from unittest import mock

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

from patchbay import config, ctx  # noqa: E402
from patchbay.store import RunStore  # noqa: E402
import pb_web  # noqa: E402


class UsageSummaryTest(unittest.TestCase):
    def test_with_usage_unknown_and_lanes(self):
        turns = [
            {"agent": "host", "status": "ok", "output": "x"},
            {"agent": "workbuddy", "status": "ok",
             "usage": {"prompt_tokens": 10, "completion_tokens": 4,
                       "total_tokens": 14, "prompt_chars": 100}},
            {"agent": "workbuddy", "status": "error",
             "usage": {"prompt_chars": 50}},
            {"agent": "doubao", "status": "ok", "usage": None},
            {"agent": "doubao", "status": "timeout", "usage": None},
            {"agent": "doubao", "status": "ok",
             "usage": {"prompt_tokens": 5, "completion_tokens": 5,
                       "total_tokens": 10, "prompt_chars": 20}},
        ]
        got = pb_web._usage_summary(turns)
        self.assertEqual(got["total"], 5)
        self.assertEqual(got["with_usage"], 2)     # 两条真有 token 数的轮
        self.assertEqual(got["unknown"], 3)        # 空 usage/prompt_chars-only/CDP = unknown
        self.assertEqual(got["total_tokens"], 24)
        self.assertEqual(got["prompt_chars"], 170)
        self.assertEqual(got["lanes"]["workbuddy"]["total"], 2)
        self.assertEqual(got["lanes"]["workbuddy"]["with_usage"], 1)
        self.assertEqual(got["lanes"]["workbuddy"]["unknown"], 1)
        self.assertEqual(got["lanes"]["doubao"]["total"], 3)
        self.assertEqual(got["lanes"]["doubao"]["with_usage"], 1)
        self.assertEqual(got["lanes"]["doubao"]["unknown"], 2)
        self.assertEqual(got["lanes"]["doubao"]["total_tokens"], 10)
        # CDP 的 token 平均分母只有有 usage 的 1 轮，不是 3
        self.assertEqual(got["lanes"]["doubao"]["prompt_tokens"], 5)

    def test_turn_view_marks_unknown_for_cdp(self):
        v = RunStore._turn_view(
            {"id": "0001", "agent": "doubao", "status": "ok", "output": "x",
             "extra": {}}, lane="doubao")
        self.assertEqual(v["usage"], "unknown")
        v2 = RunStore._turn_view(
            {"id": "0002", "agent": "workbuddy", "status": "ok", "output": "y",
             "usage": {"prompt_tokens": 1, "total_tokens": 2}, "extra": {}},
            lane="workbuddy")
        self.assertEqual(v2["usage"]["total_tokens"], 2)


class RunsGcTest(unittest.TestCase):
    def setUp(self):
        self.root = tempfile.mkdtemp()
        self.addCleanup(lambda: __import__("shutil").rmtree(self.root, True))
        self._old_root = pb_web.ROOT
        pb_web.ROOT = self.root
        self.addCleanup(lambda: setattr(pb_web, "ROOT", self._old_root))
        os.makedirs(os.path.join(self.root, "runs"))
        self._mk("20260101-000000", state="running", old=True,
                 content=b"a" * 1000)
        self._mk("20990101-000000", state="running", old=False,
                 content=b"b" * 2000)
        self._mk("20250101-000001", state="merged", old=True,
                 content=b"c" * 3000)
        self._mk("20250101-000002", state="frozen", old=True,
                 content=b"d" * 4000)

    def _mk(self, rid, *, state, old, content):
        d = os.path.join(self.root, "runs", rid)
        os.makedirs(d, exist_ok=True)
        ts = time.time() - (60 * 86400 if old else 0)
        at = time.strftime("%Y-%m-%dT%H:%M:%S", time.localtime(ts))
        with open(os.path.join(d, "meta.json"), "w", encoding="utf-8") as f:
            json.dump({"run_id": rid, "kind": "discuss", "state": state,
                       "created_at": at, "updated_at": at,
                       "topic": "测试 " + rid}, f, ensure_ascii=False)
        with open(os.path.join(d, "bind.json"), "w", encoding="utf-8") as f:
            json.dump({"topic": "测试 " + rid, "at": at,
                       "ts": ts, "lanes": [
                           {"lane": "doubao", "driver": "cdp:doubao", "session_id": "a"},
                           {"lane": "workbuddy", "driver": "cdp:workbuddy", "session_id": "b"},
                       ]}, f, ensure_ascii=False)
        with open(os.path.join(d, "blob.bin"), "wb") as f:
            f.write(content)

    def test_stats_shape_and_readonly(self):
        before = sorted(os.listdir(os.path.join(self.root, "runs")))
        s1 = pb_web._runs_stats(self.root)
        s2 = pb_web._runs_stats(self.root)
        after = sorted(os.listdir(os.path.join(self.root, "runs")))
        self.assertEqual(before, after)
        self.assertEqual(s1, s2)
        self.assertTrue(s1["ok"])
        self.assertEqual(s1["runs"], 4)
        self.assertGreaterEqual(s1["bytes"], 10000)
        for k in ("keep_days", "keep_gb", "over", "over_reason"):
            self.assertIn(k, s1)
        self.assertFalse(s1["over"])
        self.assertEqual(s1["over_reason"], "")

    def test_stat_over_reason_size_and_age(self):
        with mock.patch.object(config, "RUNS_KEEP_GB", 0), \
                mock.patch.object(config, "RUNS_KEEP_DAYS", 90), \
                mock.patch.object(config, "RUNS_PROTECT_DAYS", 7):
            s = pb_web._runs_stats(self.root)
        self.assertTrue(s["over"])
        self.assertEqual(s["over_reason"], "size")
        with mock.patch.object(config, "RUNS_KEEP_GB", 9999), \
                mock.patch.object(config, "RUNS_KEEP_DAYS", 30), \
                mock.patch.object(config, "RUNS_PROTECT_DAYS", 7):
            s = pb_web._runs_stats(self.root)
        self.assertTrue(s["over"])
        self.assertEqual(s["over_reason"], "age")

    def test_candidates_exclude_protected(self):
        with mock.patch.object(config, "RUNS_PROTECT_DAYS", 7):
            got = pb_web._runs_candidates(self.root)
        ids = [r["run_id"] for r in got["runs"]]
        self.assertEqual(ids, ["20260101-000000"])

    def test_gc_requires_named_ids_and_protects(self):
        code, body = pb_web._runs_gc({}, root=self.root)
        self.assertEqual(code, 400)
        code, body = pb_web._runs_gc(
            {"run_ids": ["20990101-000000"]}, root=self.root)
        self.assertEqual(code, 409)
        self.assertTrue(os.path.isdir(
            os.path.join(self.root, "runs", "20990101-000000")))
        code, body = pb_web._runs_gc(
            {"run_ids": ["20250101-000001"]}, root=self.root)   # merged
        self.assertEqual(code, 409)
        self.assertTrue(os.path.isdir(
            os.path.join(self.root, "runs", "20250101-000001")))
        code, body = pb_web._runs_gc(
            {"run_ids": ["20250101-000002"]}, root=self.root)   # frozen
        self.assertEqual(code, 409)

    def test_gc_deletes_named_old_run_and_audits(self):
        rid = "20260101-000000"
        before = pb_web._dir_bytes(os.path.join(self.root, "runs", rid))
        with mock.patch.object(config, "RUNS_PROTECT_DAYS", 7):
            code, body = pb_web._runs_gc(
                {"run_ids": [rid]}, role="boss", root=self.root)
        self.assertEqual(code, 200, body)
        self.assertTrue(body["ok"])
        self.assertEqual(body["freed_bytes"], before)
        self.assertFalse(os.path.isdir(os.path.join(self.root, "runs", rid)))
        # 其他受保护/最近的 run 不受影响
        self.assertTrue(os.path.isdir(
            os.path.join(self.root, "runs", "20990101-000000")))
        log = os.path.join(self.root, "runs", "_gc.log")
        self.assertTrue(os.path.isfile(log))
        with open(log, encoding="utf-8") as f:
            entry = json.loads(f.readline())
        self.assertEqual(entry["who"], "boss")
        self.assertEqual(entry["run_id"], rid)
        self.assertGreater(entry["bytes"], 0)
        self.assertIn("when", entry)


class FoldInfoTest(unittest.TestCase):
    def setUp(self):
        self.root = tempfile.mkdtemp()
        self.addCleanup(lambda: __import__("shutil").rmtree(self.root, True))
        self._old_root = pb_web.ROOT
        pb_web.ROOT = self.root
        self.addCleanup(lambda: setattr(pb_web, "ROOT", self._old_root))
        rid = "20260101-000000"
        rd = os.path.join(self.root, "runs", rid)
        os.makedirs(rd)
        with open(os.path.join(rd, "bind.json"), "w", encoding="utf-8") as f:
            json.dump({"lanes": [
                {"lane": "doubao", "driver": "cdp:doubao", "session_id": "a"},
                {"lane": "workbuddy", "driver": "openai", "session_id": ""},
            ]}, f)
        recs = [
            ctx.make_run(run_id=rid, lane="workbuddy",
                         layers=[{"lane": "workbuddy", "driver": "openai"}]),
            ctx.make_sys(epoch=1, text="s"),
            ctx.make_fold(block="b1", start="m00001", end="m00003",
                          summary="摘要一", epoch=1),
        ]
        ctx.append_ctx(rd, "right", recs)
        self.rid = rid

    def test_info_lists_active_folds_and_unfold_updates(self):
        has, folds = pb_web._run_fold_info(self.rid)
        self.assertTrue(has)
        self.assertEqual([f["block"] for f in folds], ["b1"])
        code, body = pb_web._unfold_action(
            {"run_id": self.rid, "block": "b1"}, root=self.root)
        self.assertEqual(code, 200)
        has, folds = pb_web._run_fold_info(self.rid)
        self.assertEqual(folds, [])
        code, body = pb_web._unfold_action(
            {"run_id": self.rid}, root=self.root)
        self.assertEqual(code, 404)   # 已没有可展开的 fold


class FrontendStep6Test(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        p = os.path.join(os.path.dirname(os.path.dirname(
            os.path.abspath(__file__))), "web", "index.html")
        with open(p, encoding="utf-8") as f:
            cls.html = f.read()

    def test_foldbar_and_unfold_ui(self):
        self.assertIn('id="foldbar"', self.html)
        self.assertIn("function renderFolds(", self.html)
        self.assertIn("/api/unfold", self.html)
        self.assertIn("展开前文", self.html)

    def test_too_long_actions_ui(self):
        self.assertIn("r.action === 'fold_now'", self.html)
        self.assertIn("r.action === 'switch_model'", self.html)
        self.assertIn("function showModelChooser(", self.html)

    def test_openai_slots_skip_sessions_probe(self):
        self.assertIn("if (laneDriverNow(t) === 'openai') continue;", self.html)


if __name__ == "__main__":
    unittest.main()
