"""方案 A 验收：`/api/retry` + `on_recover` 放宽 + 前端 failbar。

纯逻辑/文件级测试，不起浏览器、不连 CDP。
"""

import json
import os
import shutil
import sys
import tempfile
import unittest
from unittest import mock

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

import pb_web  # noqa: E402
from patchbay import decide  # noqa: E402
from patchbay.decide import BUTTONS, retry_target  # noqa: E402


class RetryTargetTest(unittest.TestCase):
    """§5.7：retry_turn 按 driver 分叉，其余按钮原样/未接入。"""

    def test_retry_turn_cdp_recovers(self):
        for drv in ("cdp:doubao", "cdp:workbuddy"):
            self.assertEqual(retry_target("retry_turn", drv), "recover")

    def test_retry_turn_openai_resends(self):
        self.assertEqual(retry_target("retry_turn", "openai"), "resend")

    def test_pass_through_buttons(self):
        for bid in ("recover", "refresh", "edit_prompt"):
            self.assertEqual(retry_target(bid, "cdp:doubao"), bid)
            self.assertEqual(retry_target(bid, "openai"), bid)

    def test_frontend_only_buttons_not_wired(self):
        for bid in ("switch_model", "fold_now", "open_settings"):
            self.assertEqual(retry_target(bid, "openai"), "not_wired")

    def test_unknown_button(self):
        self.assertEqual(retry_target("nope", "openai"), "not_wired")


class RetryValidateTest(unittest.TestCase):
    """`/api/retry` 的参数与路径校验。"""

    def test_missing_params(self):
        code, body = pb_web._retry_action({"run_id": "r", "turn_id": "0001"})
        self.assertEqual(code, 400)
        self.assertFalse(body["ok"])

    def test_unknown_button(self):
        code, body = pb_web._retry_action(
            {"run_id": "r", "turn_id": "0001", "button": "nope"})
        self.assertEqual(code, 400)

    def test_bad_run_id_traversal(self):
        for rid in ("../x", "a/b", "..", ".", ""):
            code, _ = pb_web._retry_action(
                {"run_id": rid, "turn_id": "0001", "button": "refresh"})
            self.assertEqual(code, 400, rid)

    def test_bad_turn_id(self):
        root = tempfile.mkdtemp()
        self.addCleanup(lambda: shutil.rmtree(root, True))
        os.makedirs(os.path.join(root, "runs", "r1", "turns"))
        code, body = pb_web._retry_action(
            {"run_id": "r1", "turn_id": "../0001", "button": "refresh"},
            root=root)
        self.assertEqual(code, 404)
        self.assertFalse(body["ok"])

    def test_missing_run(self):
        root = tempfile.mkdtemp()
        self.addCleanup(lambda: shutil.rmtree(root, True))
        os.makedirs(os.path.join(root, "runs"))
        code, body = pb_web._retry_action(
            {"run_id": "nope", "turn_id": "0001", "button": "refresh"},
            root=root)
        self.assertEqual(code, 404)

    def test_missing_turn(self):
        root = tempfile.mkdtemp()
        self.addCleanup(lambda: shutil.rmtree(root, True))
        os.makedirs(os.path.join(root, "runs", "r1", "turns"))
        code, body = pb_web._retry_action(
            {"run_id": "r1", "turn_id": "0001", "button": "refresh"},
            root=root)
        self.assertEqual(code, 404)


class RetryActionTest(unittest.TestCase):
    def setUp(self):
        self.root = tempfile.mkdtemp()
        self.addCleanup(lambda: shutil.rmtree(self.root, True))
        self.rid = "20260101-000000"
        self.tdir = os.path.join(self.root, "runs", self.rid, "turns")
        os.makedirs(self.tdir)
        self._write_turn("0001-doubao.json", {
            "id": "0001-doubao", "agent": "doubao", "prompt": "完整原文 " * 200,
            "output": "", "status": "timeout", "extra": {"reason": "没抓到"},
            "error_kind": "timeout", "layer": "capture",
        })
        self._write_bind({"lanes": [
            {"lane": "doubao", "driver": "cdp:doubao", "session_id": "s1"},
            {"lane": "workbuddy", "driver": "openai", "session_id": ""},
        ]})

    def _write_turn(self, name, data):
        with open(os.path.join(self.tdir, name), "w", encoding="utf-8") as f:
            json.dump(data, f, ensure_ascii=False)

    def _write_bind(self, data):
        with open(os.path.join(self.root, "runs", self.rid, "bind.json"),
                  "w", encoding="utf-8") as f:
            json.dump(data, f, ensure_ascii=False)

    def test_refresh(self):
        code, body = pb_web._retry_action(
            {"run_id": self.rid, "turn_id": "0001-doubao", "button": "refresh"},
            root=self.root)
        self.assertEqual(code, 200)
        self.assertEqual(body["action"], "refresh")

    def test_edit_prompt_returns_full_raw_prompt(self):
        code, body = pb_web._retry_action(
            {"run_id": self.rid, "turn_id": "0001-doubao", "button": "edit_prompt"},
            root=self.root)
        self.assertEqual(code, 200)
        self.assertEqual(body["action"], "edit_prompt")
        self.assertEqual(body["prompt"], "完整原文 " * 200)
        self.assertEqual(body["lane"], "doubao")

    def test_not_wired(self):
        code, body = pb_web._retry_action(
            {"run_id": self.rid, "turn_id": "0001-doubao",
             "button": "open_settings"}, root=self.root)
        self.assertEqual(code, 400)
        self.assertEqual(body["action"], "not_wired")

    def test_switch_and_fold_cdp_rejected(self):
        for bid in ("switch_model", "fold_now"):
            code, body = pb_web._retry_action(
                {"run_id": self.rid, "turn_id": "0001-doubao", "button": bid},
                root=self.root)
            self.assertEqual(code, 409, bid)
            self.assertFalse(body["ok"])

    def test_retry_turn_cdp_recover_queues(self):
        with mock.patch.object(pb_web, "FORK", False):
            pb_web.CMD = pb_web.queue.Queue()
            code, body = pb_web._retry_action(
                {"run_id": self.rid, "turn_id": "0001-doubao",
                 "button": "retry_turn"}, root=self.root)
            self.assertEqual(code, 200)
            self.assertEqual(body["action"], "recover")
            kind, payload = pb_web.CMD.get_nowait()
            self.assertEqual(kind, "recover")
            self.assertEqual(payload, {"run_id": self.rid, "tid": "0001-doubao"})

    def test_retry_turn_openai_queues_resend(self):
        self._write_turn("0002-workbuddy.json", {
            "id": "0002-workbuddy", "agent": "workbuddy", "prompt": "问",
            "output": "", "status": "error", "extra": {"reason": "网关连不上"},
            "error_kind": "network", "layer": "transport",
        })
        with mock.patch.object(pb_web, "FORK", False):
            pb_web.CMD = pb_web.queue.Queue()
            code, body = pb_web._retry_action(
                {"run_id": self.rid, "turn_id": "0002-workbuddy",
                 "button": "retry_turn"}, root=self.root)
            self.assertEqual(code, 200)
            self.assertEqual(body["action"], "resend")
            self.assertTrue(body.get("queued"))
            kind, payload = pb_web.CMD.get_nowait()
            self.assertEqual(kind, "resend")
            self.assertEqual((payload["run_id"], payload["tid"]),
                             (self.rid, "0002-workbuddy"))

    def test_recover_rejects_non_timeout_or_nonempty(self):
        self._write_turn("0003-doubao.json", {
            "id": "0003-doubao", "agent": "doubao", "prompt": "问",
            "output": "已有", "status": "timeout", "extra": {}})
        code, body = pb_web._retry_action(
            {"run_id": self.rid, "turn_id": "0003-doubao", "button": "recover"},
            root=self.root)
        self.assertEqual(code, 409)

    def test_non_model_turn_rejected(self):
        self._write_turn("0004-host.json", {
            "id": "0004-host", "agent": "host", "prompt": "我", "output": "问",
            "status": "ok", "extra": {}})
        code, body = pb_web._retry_action(
            {"run_id": self.rid, "turn_id": "0004-host", "button": "refresh"},
            root=self.root)
        self.assertEqual(code, 400)

    def test_fork_busy_rejected(self):
        with mock.patch.object(pb_web, "FORK", True), \
                mock.patch.dict(pb_web.RUNS, {
                    self.rid: pb_web._new_run_record(self.rid, "discuss", "running"),
                }, clear=False):
            pb_web.RUNS[self.rid]["busy"] = True
            code, body = pb_web._retry_action(
                {"run_id": self.rid, "turn_id": "0001-doubao",
                 "button": "recover"}, root=self.root)
            self.assertEqual(code, 409)

    def test_fork_recover_queues_to_lane(self):
        with mock.patch.object(pb_web, "FORK", True), \
                mock.patch.object(pb_web, "QUEUES",
                                  {"control": [], "doubao": [], "workbuddy": []}), \
                mock.patch.object(pb_web, "STATE", dict(pb_web.STATE)):
            pb_web.QUEUES["doubao"] = []
            code, body = pb_web._retry_action(
                {"run_id": self.rid, "turn_id": "0001-doubao",
                 "button": "recover"}, root=self.root)
            self.assertEqual(code, 200)
            self.assertEqual(pb_web.QUEUES["doubao"][-1][0], "recover")
            self.assertEqual(pb_web.QUEUES["doubao"][-1][1],
                             {"run_id": self.rid, "tid": "0001-doubao"})


class FakeAdapter:
    can_recover = True
    has_sessions = True

    def __init__(self, out="补抓到的新回答", session="s1"):
        self.out = out
        self.session = session
        self.calls = []

    def current_session(self):
        return self.session

    def fetch(self, prompt, prior_prompts=None):
        self.calls.append((prompt, prior_prompts))
        return self.out


class OnRecoverTest(unittest.TestCase):
    """§5.6：非当前 run 也能补抓；成功清 hint；失败 attempt+1 给 ask_user 按钮。"""

    def setUp(self):
        self.root = tempfile.mkdtemp()
        self.addCleanup(lambda: shutil.rmtree(self.root, True))
        self._old_root = pb_web.ROOT
        self._old_state = dict(pb_web.STATE)
        self._old_runs = dict(pb_web.RUNS)
        self._old_forks = pb_web.FORK
        pb_web.ROOT = self.root
        pb_web.FORK = False
        pb_web.RUNS.clear()
        self._save_env = os.environ.get("PB_FORK")
        os.environ["PB_FORK"] = "0"
        self.rid = "20260101-000001"
        d = os.path.join(self.root, "runs", self.rid)
        os.makedirs(os.path.join(d, "turns"))
        os.makedirs(os.path.join(d, "raw"))
        with open(os.path.join(d, "bind.json"), "w", encoding="utf-8") as f:
            json.dump({"lanes": [
                {"lane": "doubao", "driver": "cdp:doubao", "session_id": "s1"},
            ]}, f)
        with open(os.path.join(d, "turns", "0001-doubao.json"), "w",
                  encoding="utf-8") as f:
            json.dump({
                "id": "0001-doubao", "agent": "doubao", "prompt": "原来的问题",
                "output": "", "status": "timeout", "layer": "capture",
                "error_kind": "timeout",
                "extra": {"reason": "没有抓到新增文本"},
            }, f, ensure_ascii=False)

    def tearDown(self):
        pb_web.ROOT = self._old_root
        pb_web.STATE.clear()
        pb_web.STATE.update(self._old_state)
        pb_web.RUNS.clear()
        pb_web.RUNS.update(self._old_runs)
        pb_web.FORK = self._old_forks
        if self._save_env is None:
            os.environ.pop("PB_FORK", None)
        else:
            os.environ["PB_FORK"] = self._save_env

    def _worker(self, adapter):
        w = pb_web.Worker()
        w._ad = lambda name, driver="": adapter
        return w

    def test_non_current_run_recover_patches_and_clears_hint(self):
        pb_web.STATE.clear()
        pb_web.STATE.update({"run_id": "other-run", "turns": [],
                             "status": "别的会话", "fail_hint": None})
        rec = pb_web._new_run_record(self.rid, "direct", "running")
        rec["fail_hint"] = {"turn_id": "0001-doubao", "message": "还是没读到回答",
                            "buttons": [{"id": "retry_turn", "label": "重试上一轮"}]}
        pb_web.RUNS[self.rid] = rec
        ad = FakeAdapter()
        self._worker(ad).on_recover({"run_id": self.rid, "tid": "0001-doubao"})
        with open(os.path.join(self.root, "runs", self.rid, "turns",
                               "0001-doubao.json"), encoding="utf-8") as f:
            raw = json.load(f)
        self.assertEqual(raw["status"], "ok")
        self.assertEqual(raw["output"], "补抓到的新回答")
        self.assertTrue(raw["extra"]["recovered"])
        self.assertIsNone(rec["fail_hint"])
        self.assertEqual(rec["turns"][0]["status"], "ok")
        # 非当前 run 不能改动主线 STATE
        self.assertEqual(pb_web.STATE["run_id"], "other-run")
        self.assertIsNone(pb_web.STATE["fail_hint"])
        # 补抓不重发：fetch 收到的是 turn 文件里的原文
        self.assertEqual(ad.calls[0][0], "原来的问题")

    def test_current_run_recover_updates_state_and_clears_hint(self):
        pb_web.STATE.clear()
        pb_web.STATE.update({
            "run_id": self.rid, "turns": [
                {"id": "0001-doubao", "agent": "doubao", "status": "timeout",
                 "output": "", "reason": "没有抓到新增文本", "prompt": "原来的问题"},
            ],
            "status": "doubao 失败：还是没读到回答", "fail_hint": {"x": 1},
        })
        pb_web.RUNS[self.rid] = pb_web._new_run_record(self.rid, "discuss")
        self._worker(FakeAdapter()).on_recover(
            {"run_id": self.rid, "tid": "0001-doubao"})
        self.assertEqual(pb_web.STATE["turns"][0]["status"], "ok")
        self.assertEqual(pb_web.STATE["turns"][0]["output"], "补抓到的新回答")
        self.assertIsNone(pb_web.STATE["fail_hint"])
        self.assertIn("已自动补抓", pb_web.STATE["status"])

    def test_failed_recover_asks_user_with_buttons(self):
        pb_web.STATE.clear()
        pb_web.STATE.update({"run_id": self.rid, "turns": [
            {"id": "0001-doubao", "agent": "doubao", "status": "timeout",
             "output": "", "reason": "没有抓到新增文本", "prompt": "原来的问题"},
        ], "status": "doubao 失败", "fail_hint": None})
        pb_web.RUNS[self.rid] = pb_web._new_run_record(self.rid, "discuss")
        self._worker(FakeAdapter(out="")).on_recover(
            {"run_id": self.rid, "tid": "0001-doubao"})
        hint = pb_web.STATE["fail_hint"]
        self.assertIsNotNone(hint)
        self.assertEqual(hint["action"], "ask_user")
        self.assertTrue(hint["visible"])
        self.assertEqual([b["id"] for b in hint["buttons"]],
                         ["retry_turn", "refresh"])
        # 原 turn 仍保持 timeout，方便用户再点重试
        self.assertEqual(pb_web.STATE["turns"][0]["status"], "timeout")

    def test_failed_recover_retry_hint_uses_turn_file_kind(self):
        with open(os.path.join(self.root, "runs", self.rid, "turns",
                               "0001-doubao.json"), "w", encoding="utf-8") as f:
            json.dump({
                "id": "0001-doubao", "agent": "doubao", "prompt": "问题",
                "output": "", "status": "error", "layer": "capture",
                "error_kind": "extract_failed",
                "extra": {"reason": "抽取器报错"},
            }, f, ensure_ascii=False)
        pb_web.STATE.clear()
        pb_web.STATE.update({"run_id": "other", "turns": [], "fail_hint": None})
        rec = pb_web._new_run_record(self.rid, "discuss")
        pb_web.RUNS[self.rid] = rec
        self._worker(FakeAdapter(out="")).on_recover(
            {"run_id": self.rid, "tid": "0001-doubao"})
        hint = rec["fail_hint"]
        self.assertEqual(hint["action"], "ask_user")
        self.assertEqual(hint["layer"], "capture")
        self.assertEqual(hint["kind"], "extract_failed")
        self.assertEqual([b["id"] for b in hint["buttons"]],
                         ["retry_turn", "refresh"])


class FrontendFailbarTest(unittest.TestCase):
    """前端 failbar 的最小骨架断言（防止被后续改动误删）。"""

    @classmethod
    def setUpClass(cls):
        path = os.path.join(os.path.dirname(os.path.dirname(
            os.path.abspath(__file__))), "web", "index.html")
        with open(path, encoding="utf-8") as f:
            cls.html = f.read()

    def test_failbar_markup(self):
        self.assertIn('id="failbar"', self.html)
        self.assertIn('id="failbar-msg"', self.html)
        self.assertIn('id="failbar-btns"', self.html)

    def test_failbar_render_and_retry_call(self):
        self.assertIn("function renderFailHint(", self.html)
        self.assertIn("function onFailButton(", self.html)
        self.assertIn("api('/api/retry'", self.html)
        self.assertIn("renderFailHint(d.fail_hint, runId)", self.html)

    def test_poll_renders_hint(self):
        self.assertIn("renderFailHint(fh, CUR_RUN)", self.html)


if __name__ == "__main__":
    unittest.main()
