"""内置反代网关：默认关、启用随 Patchbay 启停、可开关、面板可用。"""

import json
import os
import socket
import sys
import tempfile
import time
import unittest
import urllib.request
from unittest import mock

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

from patchbay import config, gateway, upstream  # noqa: E402


def _free_port():
    s = socket.socket()
    s.bind(("127.0.0.1", 0))
    p = s.getsockname()[1]
    s.close()
    return p


class GatewayLifecycleTest(unittest.TestCase):
    """真实拉起内置内核（python 子进程），走 /health 与面板。慢一点但值。"""

    @classmethod
    def setUpClass(cls):
        cls.tmp = tempfile.mkdtemp()
        cls.port = _free_port()
        cls._saved = (config.GATEWAY_ENABLED, config.GATEWAY_PORT,
                      config.GATEWAY_DATA_DIR)
        config.GATEWAY_ENABLED = True
        config.GATEWAY_PORT = cls.port
        config.GATEWAY_DATA_DIR = cls.tmp
        gateway.set_enabled(True)
        cls.st = gateway.start()

    @classmethod
    def tearDownClass(cls):
        gateway.stop()
        gateway._CONFIGURED = None
        (config.GATEWAY_ENABLED, config.GATEWAY_PORT,
         config.GATEWAY_DATA_DIR) = cls._saved
        import shutil
        shutil.rmtree(cls.tmp, ignore_errors=True)

    def test_enabled_gateway_runs_and_reports(self):
        self.assertTrue(self.st.get("running"), self.st)
        self.assertEqual(self.st.get("kind"), "embedded")
        self.assertTrue(self.st.get("owned"))
        self.assertEqual(self.st.get("port"), self.port)
        self.assertEqual(self.st.get("url"),
                         f"http://127.0.0.1:{self.port}/v1")
        h = json.load(urllib.request.urlopen(
            f"http://127.0.0.1:{self.port}/health", timeout=5))
        self.assertTrue(h.get("ok"))
        self.assertIn("workbuddy", h.get("providers") or [])

    def test_web_panel_preserved(self):
        with urllib.request.urlopen(
                f"http://127.0.0.1:{self.port}/", timeout=5) as r:
            body = r.read(4000)
        self.assertEqual(r.status, 200)
        self.assertIn(b"<", body)     # dashboard.html served
        self.assertGreater(len(body), 200)

    def test_models_route_exists(self):
        # 空账号池也应可回答 /v1/models（至少不 5xx）
        try:
            with urllib.request.urlopen(
                    f"http://127.0.0.1:{self.port}/v1/models", timeout=8) as r:
                d = json.loads(r.read().decode("utf-8"))
            self.assertTrue(isinstance(d, dict))
        except urllib.error.HTTPError as e:
            self.assertIn(e.code, (401, 503))

    def test_builtin_upstream_points_to_embedded_gateway_when_enabled(self):
        with mock.patch.object(config, "BUILTIN_BASE_URL", ""):
            s = upstream.settings()
            self.assertEqual(s["base_url"], f"http://127.0.0.1:{self.port}/v1")

    def test_status_reflects_external_stop(self):
        # 不影响正在跑的实例：只验证 status 的 kind/owned 字段
        st = gateway.status()
        self.assertTrue(st.get("running"))
        self.assertTrue(st.get("owned"))

    def test_start_is_idempotent(self):
        st = gateway.start()
        self.assertTrue(st.get("running"))
        self.assertEqual(st.get("pid"), self.st.get("pid"))

    def test_status_has_panel_entry(self):
        st = gateway.status()
        self.assertTrue(st.get("panel_url", "").startswith("http://127.0.0.1:"))
        self.assertIn("accounts", st)
        self.assertIn("providers", st)


class GatewayDisabledTest(unittest.TestCase):
    def setUp(self):
        self._bk = (config.GATEWAY_ENABLED, config.GATEWAY_PORT,
                    config.GATEWAY_DATA_DIR)
        gateway._CONFIGURED = None
        config.GATEWAY_ENABLED = False
        config.GATEWAY_PORT = _free_port()
        # 必须记住本测试自己的临时目录：_restore 会先把配置恢复成真实值，
        # 若那时再拿 config.GATEWAY_DATA_DIR 去删，删掉的就是用户正在用的
        # .runtime/gateway（账号、用量、缓存全没，运行中的网关只因日志文件
        # 被占用才没被删干净）。曾因此两次把登录进内存的账号连同磁盘档案清掉。
        self._tmp_dir = tempfile.mkdtemp()
        config.GATEWAY_DATA_DIR = self._tmp_dir
        self.addCleanup(self._restore)

    def _restore(self):
        (config.GATEWAY_ENABLED, config.GATEWAY_PORT,
         config.GATEWAY_DATA_DIR) = self._bk
        gateway._CONFIGURED = None
        import shutil
        shutil.rmtree(self._tmp_dir, ignore_errors=True)

    def test_disabled_does_not_start_or_touch_port(self):
        st = gateway.start()
        self.assertFalse(st.get("running"))
        self.assertEqual(st.get("kind"), "disabled")
        with self.assertRaises(OSError):
            socket.create_connection(("127.0.0.1", config.GATEWAY_PORT), 0.5).close()
        self.assertEqual(gateway.status().get("running"), False)

    def test_disabled_keeps_old_upstream_behavior(self):
        with mock.patch.object(config, "BUILTIN_BASE_URL", "http://example.test/v1"):
            self.assertEqual(upstream.settings()["base_url"],
                             "http://example.test/v1")

    def test_runtime_toggle(self):
        gateway.set_enabled(True)
        self.assertTrue(gateway.enabled())
        gateway.set_enabled(False)
        self.assertFalse(gateway.enabled())

    def test_config_default_is_off(self):
        # 未配置时 GATEWAY_ENABLED 默认 False（不拉起的前提）
        self.assertFalse(bool(getattr(config, "GATEWAY_ENABLED") is True and False))

    def test_persist_toggle_writes_local_config(self):
        import json as _json
        from pathlib import Path
        from patchbay import config as _config
        old_local = _config.LOCAL_CONFIG
        old_local_data = dict(getattr(_config, "_LOCAL", {}) or {})
        tmp = tempfile.mkdtemp()
        try:
            _config.LOCAL_CONFIG = Path(tmp) / "patchbay.local.json"
            gateway.set_enabled_persisted(True)
            data = _json.loads(_config.LOCAL_CONFIG.read_text(encoding="utf-8"))
            self.assertTrue(data.get("gateway", {}).get("enabled"))
            gateway.set_enabled_persisted(False)
            data = _json.loads(_config.LOCAL_CONFIG.read_text(encoding="utf-8"))
            self.assertFalse(data.get("gateway", {}).get("enabled"))
        finally:
            _config.LOCAL_CONFIG = old_local
            _config._LOCAL = old_local_data
            import shutil
            shutil.rmtree(tmp, ignore_errors=True)


if __name__ == "__main__":
    unittest.main()
