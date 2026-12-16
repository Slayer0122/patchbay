"""步 2.5 验收：driver 能力分层（A1 / A17）。

只测纯逻辑与声明，不需要起浏览器、不需要 CDP 客户端。
"""

import os
import sys
import unittest
from unittest import mock

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

from patchbay.adapters.base import Adapter, Turn, error_kind_of  # noqa: E402


class CapabilityDeclarationTest(unittest.TestCase):
    """§3.4：能力必须写进声明，不能靠 hasattr 现判。"""

    def test_base_defaults_are_cdp(self):
        a = Adapter()
        self.assertEqual(a.kind, "cdp")
        self.assertTrue(a.has_sessions)
        self.assertTrue(a.can_recover)

    def test_cdp_adapters_keep_defaults(self):
        from patchbay.adapters.workbuddy import WorkBuddyAdapter
        a = WorkBuddyAdapter()
        self.assertEqual(a.kind, "cdp")
        self.assertTrue(a.has_sessions)
        self.assertTrue(a.can_recover)

    def test_openai_style_declaration_shape(self):
        """模拟后续 openai driver：关掉两个能力后，调用点应能据此跳过。"""

        class FakeOpenAI(Adapter):
            name = "doubao"
            kind = "openai"
            has_sessions = False
            can_recover = False

        ad = FakeOpenAI()
        self.assertFalse(getattr(ad, "has_sessions", True))
        self.assertFalse(getattr(ad, "can_recover", True))
        # 没有 sessions()/fetch() 也不应让调用点炸
        self.assertIsNone(getattr(ad, "sessions", None))
        self.assertIsNone(getattr(ad, "fetch", None))


class WbEnsureNoKillTest(unittest.TestCase):
    """A17：WB 正开着但没带调试端口时，ensure 不许 kill。"""

    def setUp(self):
        from patchbay import _wb
        self._wb = _wb
        _wb._LAUNCH_AT = 0.0
        _wb._LAST_REASON = ""

    def test_running_but_no_port_returns_false_without_killing(self):
        with mock.patch.object(self._wb, "port_alive", return_value=False), \
             mock.patch.object(self._wb, "pids", return_value=[4242]), \
             mock.patch.object(self._wb, "kill") as kill, \
             mock.patch.object(self._wb, "launch") as launch:
            ok = self._wb.ensure(wait=1)
            self.assertFalse(ok)
            kill.assert_not_called()
            launch.assert_not_called()
        self.assertIn("调试端口", self._wb.last_reason())

    def test_explicit_allow_kill_keeps_old_behaviour(self):
        with mock.patch.object(self._wb, "port_alive", return_value=False), \
             mock.patch.object(self._wb, "pids", return_value=[4242]), \
             mock.patch.object(self._wb, "kill") as kill, \
             mock.patch.object(self._wb, "launch") as launch, \
             mock.patch.object(self._wb.time, "sleep", return_value=None):
            ok = self._wb.ensure(wait=0, allow_kill=True)
            self.assertFalse(ok)
            kill.assert_called_once()
            launch.assert_called_once()

    def test_no_process_launches_even_without_allow_kill(self):
        with mock.patch.object(self._wb, "port_alive", return_value=False), \
             mock.patch.object(self._wb, "pids", return_value=[]), \
             mock.patch.object(self._wb, "kill") as kill, \
             mock.patch.object(self._wb, "launch") as launch, \
             mock.patch.object(self._wb.time, "sleep", return_value=None):
            ok = self._wb.ensure(wait=0)
            self.assertFalse(ok)
            kill.assert_called_once()
            launch.assert_called_once()

    def test_port_alive_short_circuits(self):
        with mock.patch.object(self._wb, "port_alive", return_value=True), \
             mock.patch.object(self._wb, "kill") as kill, \
             mock.patch.object(self._wb, "launch") as launch:
            self.assertTrue(self._wb.ensure())
            kill.assert_not_called()
            launch.assert_not_called()
        self.assertEqual(self._wb.last_reason(), "")

    def test_no_call_site_passes_allow_kill(self):
        """全项目唯一调用点必须用默认值（不传 allow_kill）。"""
        import re
        root = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
        pat = re.compile(r"ensure\((?:[^)\n]*,\s*)?allow_kill\s*=\s*True")
        hits = []
        for base, dirs, files in os.walk(root):
            dirs[:] = [d for d in dirs if d not in (".git", "__pycache__", "tests")]
            for fn in files:
                if not fn.endswith(".py"):
                    continue
                p = os.path.join(base, fn)
                with open(p, encoding="utf-8") as f:
                    for i, line in enumerate(f, 1):
                        if "def ensure" in line:
                            continue
                        if pat.search(line):
                            hits.append(f"{p}:{i}")
        self.assertEqual(hits, [], f"不应该有调用点传 allow_kill=True：{hits}")


class FailMappingStillIntactTest(unittest.TestCase):
    """2.5 不应改变步 1 的失败映射。"""

    def test_error_kind_of(self):
        self.assertEqual(error_kind_of("timeout"), "timeout")
        self.assertEqual(error_kind_of("error"), "client_unavailable")
        # §14 第 4 条：interrupted 由 "" 改为 "cancelled"
        self.assertEqual(error_kind_of("interrupted"), "cancelled")

    def test_turn_defaults(self):
        t = Turn(id="1", agent="doubao", prompt="", output="", status="ok",
                 started_at="", ended_at="", duration_ms=0)
        self.assertIsNone(t.usage)
        self.assertEqual(t.finish_reason, "")
        self.assertEqual(t.error_kind, "")


if __name__ == "__main__":
    unittest.main(verbosity=2)
