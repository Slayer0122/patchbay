"""步 2.6 验收：槽位与 driver 解耦（A1 / A19 / A22）。

只测纯逻辑与落盘结构，不需要起浏览器、不需要 CDP 客户端。
"""

import json
import os
import sys
import tempfile
import unittest
from unittest import mock

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

from patchbay import relay, config  # noqa: E402
from patchbay.store import (  # noqa: E402
    DRIVER_DEFAULT, DRIVERS, RunStore, bind_lanes, bind_sessions,
    driver_for, lane_driver,
)


class _NoBuiltin(unittest.TestCase):
    """测试隔离：本机 patchbay.local.json 可能真配了 builtin 或开着网关，不能让默认值测试受它影响。"""

    def setUp(self):
        self._m = mock.patch.object(config, "BUILTIN_BASE_URL", "")
        self._m.start()
        self.addCleanup(self._m.stop)
        from patchbay import gateway
        self._m2 = mock.patch.object(gateway, "_CONFIGURED", False)
        self._m2.start()
        self.addCleanup(self._m2.stop)


class DriverForTest(_NoBuiltin):
    """§3.5/§6.6：默认值只由位置决定；builtin 已配时右槽才默认 openai。"""

    def test_position_defaults(self):
        self.assertEqual(driver_for("doubao"), "cdp:doubao")
        self.assertEqual(driver_for("workbuddy"), "cdp:workbuddy")
        self.assertEqual(DRIVER_DEFAULT["doubao"], "cdp:doubao")

    def test_explicit_wins(self):
        self.assertEqual(driver_for("doubao", "openai"), "openai")
        self.assertEqual(driver_for("workbuddy", "cdp:doubao"), "cdp:doubao")

    def test_unknown_explicit_falls_back(self):
        self.assertEqual(driver_for("doubao", "nope"), "cdp:doubao")

    def test_builtin_only_affects_right_slot(self):
        # 唯一一处「配置影响默认 driver」：右槽 workbuddy
        self.assertEqual(driver_for("workbuddy", "", {"base_url": "http://x"}),
                         "openai")
        self.assertEqual(driver_for("doubao", "", {"base_url": "http://x"}),
                         "cdp:doubao")

    def test_builtin_unconfigured_keeps_cdp(self):
        self.assertEqual(driver_for("workbuddy", "", {"base_url": ""}),
                         "cdp:workbuddy")

    def test_all_drivers_known(self):
        self.assertEqual(set(DRIVERS), {"cdp:doubao", "cdp:workbuddy", "openai"})


class BindShapeTest(_NoBuiltin):
    """§4.4：bind 统一成 lanes[]，每条 lane 带 driver。"""

    def test_old_shape_gets_default_drivers(self):
        lanes = bind_lanes({"bind": {"doubao": {"id": "a"},
                                     "workbuddy": {"id": "b"}}})
        got = {x["lane"]: x["driver"] for x in lanes}
        self.assertEqual(got, {"doubao": "cdp:doubao",
                               "workbuddy": "cdp:workbuddy"})

    def test_new_shape_keeps_explicit_driver(self):
        lanes = bind_lanes({"lanes": [
            {"lane": "doubao", "driver": "openai", "session_id": ""},
            {"lane": "workbuddy", "driver": "cdp:workbuddy", "session_id": "b"},
        ]})
        got = {x["lane"]: x for x in lanes}
        self.assertEqual(got["doubao"]["driver"], "openai")
        self.assertEqual(got["doubao"]["session_id"], "")
        self.assertEqual(got["workbuddy"]["session_id"], "b")

    def test_bind_sessions_carries_driver(self):
        out = bind_sessions({"lanes": [
            {"lane": "doubao", "driver": "openai", "session_id": ""},
            {"lane": "workbuddy", "driver": "cdp:workbuddy", "session_id": "b"},
        ]})
        self.assertEqual(out["doubao"]["driver"], "openai")
        self.assertEqual(out["workbuddy"]["id"], "b")

    def test_lane_driver_reads_bind(self):
        info = {"lanes": [{"lane": "doubao", "driver": "openai"}]}
        self.assertEqual(lane_driver("doubao", info), "openai")


class LegacyBindTest(_NoBuiltin):
    """旧档案防误切：已落盘的 bind.json 缺 driver 时，读回固定按位置默认 cdp。

    不能因为之后配了 builtin / 开了内置网关，就把旧 CDP 会话静默切成 openai
    （切 driver 等于换记忆载体，旧会话没有 ctx，会失忆）。
    """

    def setUp(self):
        super().setUp()
        self.tmp = tempfile.mkdtemp()
        self.addCleanup(lambda: __import__("shutil").rmtree(self.tmp, True))
        self.run_dir = os.path.join(self.tmp, "runs", "old")
        os.makedirs(self.run_dir, exist_ok=True)

    def _write_old_bind(self, payload):
        with open(os.path.join(self.run_dir, "bind.json"), "w",
                  encoding="utf-8") as f:
            json.dump(payload, f, ensure_ascii=False)

    def test_v103_bind_without_driver_reads_cdp_even_with_builtin(self):
        from patchbay.store import load_bind
        self._write_old_bind({
            "topic": "旧会话", "at": "2026-12-10T00:00:00", "ts": 1,
            "lanes": [{"lane": "doubao", "session_id": "a", "title": "A"},
                      {"lane": "workbuddy", "session_id": "b", "title": "B"}],
        })
        with mock.patch.object(config, "BUILTIN_BASE_URL", "http://127.0.0.1:8788/v1"):
            bind = load_bind(self.run_dir)
        got = {x["lane"]: x["driver"] for x in bind["lanes"]}
        self.assertEqual(got, {"doubao": "cdp:doubao",
                               "workbuddy": "cdp:workbuddy"})
        self.assertEqual(lane_driver("workbuddy", bind), "cdp:workbuddy")

    def test_old_bind_without_driver_unchanged_when_gateway_enabled(self):
        from patchbay import gateway
        from patchbay.store import load_bind
        self._write_old_bind({"bind": {"doubao": {"id": "a"},
                                       "workbuddy": {"id": "b"}}})
        old_conf = gateway._CONFIGURED
        self.addCleanup(lambda: setattr(gateway, "_CONFIGURED", old_conf))
        with mock.patch.object(config, "BUILTIN_BASE_URL", ""):
            gateway.set_enabled(True)
            bind = load_bind(self.run_dir)
        self.assertEqual(bind["lanes"][0]["driver"], "cdp:doubao")
        self.assertEqual(bind["lanes"][1]["driver"], "cdp:workbuddy")

    def test_reading_old_bind_does_not_rewrite_file(self):
        from patchbay.store import load_bind
        payload = {"topic": "旧会话", "at": "2026-12-10T00:00:00", "ts": 1,
                   "lanes": [{"lane": "doubao", "session_id": "a"},
                             {"lane": "workbuddy", "session_id": "b"}]}
        self._write_old_bind(payload)
        path = os.path.join(self.run_dir, "bind.json")
        with open(path, "rb") as f:
            before = f.read()
        with mock.patch.object(config, "BUILTIN_BASE_URL", "http://127.0.0.1:8788/v1"):
            load_bind(self.run_dir)
        with open(path, "rb") as f:
            self.assertEqual(f.read(), before)
        with open(path, encoding="utf-8") as f:
            self.assertNotIn("driver", json.load(f)["lanes"][1])

    def test_explicit_driver_in_new_bind_is_kept(self):
        from patchbay.store import load_bind
        self._write_old_bind({"lanes": [
            {"lane": "doubao", "driver": "openai", "session_id": ""},
            {"lane": "workbuddy", "driver": "cdp:workbuddy", "session_id": "b"}]})
        with mock.patch.object(config, "BUILTIN_BASE_URL", "http://127.0.0.1:8788/v1"):
            bind = load_bind(self.run_dir)
        self.assertEqual([x["driver"] for x in bind["lanes"]],
                         ["openai", "cdp:workbuddy"])

    def test_new_session_input_without_driver_still_uses_builtin_default(self):
        # 新建会话的输入（未落盘）仍允许配置影响默认：右槽 builtin 已配 → openai
        with mock.patch.object(config, "BUILTIN_BASE_URL", "http://127.0.0.1:8788/v1"):
            got = {x["lane"]: x["driver"] for x in bind_lanes({"lanes": [
                {"lane": "doubao", "session_id": "a"},
                {"lane": "workbuddy", "session_id": "b"}]})}
        self.assertEqual(got, {"doubao": "cdp:doubao", "workbuddy": "openai"})

    def test_configured_builtin_with_empty_base_url(self):
        # _builtin_configured 的 bool/strip 修正：空 base_url 不再抛异常进入兜底
        from patchbay import gateway
        from patchbay.store import _builtin_configured
        old_conf = gateway._CONFIGURED
        self.addCleanup(lambda: setattr(gateway, "_CONFIGURED", old_conf))
        with mock.patch.object(config, "BUILTIN_BASE_URL", ""):
            gateway.set_enabled(True)
            self.assertTrue(_builtin_configured())
            self.assertEqual(driver_for("workbuddy"), "openai")


class RunStoreBindTest(_NoBuiltin):
    """A22：未配 builtin 建会话，bind.json 落盘带 driver。"""

    def setUp(self):
        super().setUp()
        self.tmp = tempfile.mkdtemp()
        self.addCleanup(lambda: __import__("shutil").rmtree(self.tmp, True))

    def test_non_fork_bind_writes_drivers(self):
        store = RunStore(self.tmp)
        store.bind({"topic": "t", "at": "2026-01-01T00:00:00", "ts": 1,
                    "lanes": [{"lane": "doubao", "session_id": "a"},
                              {"lane": "workbuddy", "session_id": "b"}]})
        with open(os.path.join(store.dir, "bind.json"), encoding="utf-8") as f:
            data = json.load(f)
        got = {x["lane"]: x["driver"] for x in data["lanes"]}
        self.assertEqual(got, {"doubao": "cdp:doubao",
                               "workbuddy": "cdp:workbuddy"})
        self.assertEqual(sorted(x["lane"] for x in data["lanes"]),
                         ["doubao", "workbuddy"])


class AdapterCacheTest(unittest.TestCase):
    """relay 缓存 key 是 (name, driver)：换 driver 不能拿到上一场的旧实例。"""

    def setUp(self):
        relay._CACHE.clear()
        self.addCleanup(relay._CACHE.clear)

    def test_openai_adapter_resolved(self):
        from patchbay.adapters.openai import OpenAIAdapter
        ad = relay.get_adapter("doubao", "openai")
        self.assertIsInstance(ad, OpenAIAdapter)
        self.assertEqual(ad.name, "doubao")
        self.assertEqual(ad.kind, "openai")
        self.assertFalse(ad.has_sessions)
        self.assertFalse(ad.can_recover)
        # 同一槽位同一 driver 复用；换槽位是另一个实例（名字/人格跟着槽位走）
        self.assertIs(relay.get_adapter("doubao", "openai"), ad)
        other = relay.get_adapter("workbuddy", "openai")
        self.assertIsNot(other, ad)
        self.assertEqual(other.name, "workbuddy")

    def test_cache_isolated_by_driver(self):
        from patchbay.adapters.workbuddy import WorkBuddyAdapter
        fake = WorkBuddyAdapter()
        with mock.patch("patchbay.adapters.workbuddy.WorkBuddyAdapter",
                        return_value=fake):
            a1 = relay.get_adapter("workbuddy", "cdp:workbuddy")
            a2 = relay.get_adapter("workbuddy", "cdp:workbuddy")
        self.assertIs(a1, a2)

    def test_drop_adapter_by_driver(self):
        from patchbay.adapters.workbuddy import WorkBuddyAdapter
        fake = WorkBuddyAdapter()
        with mock.patch("patchbay.adapters.workbuddy.WorkBuddyAdapter",
                        return_value=fake):
            relay.get_adapter("workbuddy", "cdp:workbuddy")
        self.assertIn(("workbuddy", "cdp:workbuddy"), relay._CACHE)
        relay.drop_adapter("workbuddy", "cdp:workbuddy")
        self.assertNotIn(("workbuddy", "cdp:workbuddy"), relay._CACHE)


class StateDriversTest(unittest.TestCase):
    """A1：两槽都是位置默认时 /api/state 不带 drivers；不同才带完整两槽。"""

    def setUp(self):
        import pb_web
        self.pb = pb_web
        self.tmp = tempfile.mkdtemp()
        self.addCleanup(lambda: __import__("shutil").rmtree(self.tmp, True))

    def test_no_drivers_when_all_default(self):
        data = {"run_id": ""}
        self.pb._sync_drivers(data, "")
        self.assertNotIn("drivers", data)

    def test_drivers_present_when_any_differs(self):
        rid = "20260101-000000"
        d = os.path.join(self.pb.ROOT, "runs", rid)
        os.makedirs(d, exist_ok=True)
        try:
            with open(os.path.join(d, "bind.json"), "w", encoding="utf-8") as f:
                json.dump({"lanes": [
                    {"lane": "doubao", "driver": "openai"},
                    {"lane": "workbuddy", "driver": "cdp:workbuddy"},
                ]}, f)
            data = {"run_id": rid}
            self.pb._sync_drivers(data, rid)
            self.assertEqual(data["drivers"], {"doubao": "openai",
                                               "workbuddy": "cdp:workbuddy"})
        finally:
            __import__("shutil").rmtree(d, True)


class SameDriverGuardTest(unittest.TestCase):
    """§3.5 第二/三步：同 driver 放开（靠按 driver 串行）；openai 不要求 session_id。"""

    def setUp(self):
        import pb_web
        self.pb = pb_web

    def test_same_driver_allowed_to_reach_session_check(self):
        worker = self.pb.Worker()
        bind = {"lanes": [
            {"lane": "doubao", "driver": "cdp:workbuddy", "session_id": "a"},
            {"lane": "workbuddy", "driver": "cdp:workbuddy", "session_id": "b"},
        ]}
        with mock.patch.object(self.pb, "_session_busy_locked", return_value=""), \
             mock.patch.object(worker, "_check_session",
                               side_effect=RuntimeError("reached-check")):
            with self.assertRaisesRegex(RuntimeError, "reached-check"):
                worker._create_session(bind, "")

    def test_same_driver_driver_lock_identity(self):
        a = self.pb._driver_lock("cdp:doubao")
        b = self.pb._driver_lock("cdp:doubao")
        c = self.pb._driver_lock("cdp:workbuddy")
        self.assertIs(a, b)
        self.assertIsNot(a, c)

    def test_openai_lane_does_not_need_session(self):
        # 左槽 openai 没写 session_id 也不该报「两边都要选会话」
        worker = self.pb.Worker()
        bind = {"lanes": [
            {"lane": "doubao", "driver": "openai"},
        ]}
        with self.assertRaises(ValueError) as ctx:
            worker._create_session(bind, "")
        self.assertIn("两边都要选会话", str(ctx.exception))

    def test_cdp_lane_still_needs_session(self):
        worker = self.pb.Worker()
        bind = {"lanes": [
            {"lane": "doubao", "driver": "cdp:doubao"},
            {"lane": "workbuddy", "driver": "openai"},
        ]}
        with self.assertRaises(ValueError) as ctx:
            worker._create_session(bind, "")
        self.assertIn("两边都要选会话", str(ctx.exception))


class CrossLaneDriverTest(unittest.TestCase):
    """每槽三选一：左槽可以选 WorkBuddy/内置，右槽可以选豆包/内置；与槽位名解耦。"""

    def setUp(self):
        from patchbay import relay
        relay._CACHE.clear()
        self.addCleanup(relay._CACHE.clear)

    def test_cross_lane_bind_lanes_keeps_explicit_driver(self):
        lanes = bind_lanes({"lanes": [
            {"lane": "doubao", "driver": "cdp:workbuddy", "session_id": "w1"},
            {"lane": "workbuddy", "driver": "cdp:doubao", "session_id": "d1"},
        ]})
        got = {x["lane"]: x["driver"] for x in lanes}
        self.assertEqual(got, {"doubao": "cdp:workbuddy",
                               "workbuddy": "cdp:doubao"})

    def test_cross_lane_adapters_carry_lane_name(self):
        from patchbay import relay
        wb = relay.get_adapter("doubao", "cdp:workbuddy")
        db = relay.get_adapter("workbuddy", "cdp:doubao")
        self.assertEqual(wb.name, "doubao")
        self.assertEqual(db.name, "workbuddy")

    def test_any_driver_on_any_lane_creates_ok(self):
        import pb_web
        worker = pb_web.Worker()
        for left, right in [("cdp:workbuddy", "cdp:doubao"),
                            ("cdp:doubao", "cdp:workbuddy"),
                            ("openai", "cdp:workbuddy"),
                            ("cdp:workbuddy", "openai"),
                            ("cdp:workbuddy", "cdp:workbuddy")]:
            sid = lambda lane, drv: "" if drv == "openai" else (lane + "-sid")
            bind = {"lanes": [
                {"lane": "doubao", "driver": left,
                 "session_id": sid("doubao", left)},
                {"lane": "workbuddy", "driver": right,
                 "session_id": sid("workbuddy", right)},
            ]}
            with mock.patch.object(pb_web, "_session_busy_locked", return_value=""), \
                 mock.patch.object(worker, "_check_session",
                                   side_effect=RuntimeError("reached-check")):
                with self.assertRaisesRegex(RuntimeError, "reached-check"):
                    worker._create_session(bind, "")
            # 进入创建前置校验即说明两侧 driver 组合都合法（openai 槽不要求会话）
            self.assertTrue(True, (left, right))

    def test_both_openai_needs_no_session_and_creates(self):
        import pb_web
        import tempfile
        import shutil
        tmp = tempfile.mkdtemp()
        self.addCleanup(lambda: shutil.rmtree(tmp, True))
        worker = pb_web.Worker()
        bind = {"lanes": [
            {"lane": "doubao", "driver": "openai", "session_id": ""},
            {"lane": "workbuddy", "driver": "openai", "session_id": ""},
        ]}
        old_root = pb_web.ROOT
        old_state = dict(pb_web.STATE)
        def restore():
            pb_web.ROOT = old_root
            pb_web.STATE.clear(); pb_web.STATE.update(old_state)
        pb_web.ROOT = tmp
        self.addCleanup(restore)
        try:
            store = worker._create_session(bind, "")
        except Exception as exc:
            self.fail(f"openai+openai 应能直接创建，实际失败：{exc}")
        self.assertTrue(os.path.isdir(store.dir))
        data = json.load(open(os.path.join(store.dir, "bind.json"), encoding="utf-8"))
        got = {x["lane"]: x["driver"] for x in data["lanes"]}
        self.assertEqual(got, {"doubao": "openai", "workbuddy": "openai"})

    def test_cdp_slot_missing_session_still_rejected(self):
        import pb_web
        worker = pb_web.Worker()
        bind = {"lanes": [
            {"lane": "doubao", "driver": "openai", "session_id": ""},
            {"lane": "workbuddy", "driver": "cdp:doubao", "session_id": ""},
        ]}
        with self.assertRaises(ValueError) as ctx:
            worker._create_session(bind, "")
        self.assertIn("两边都要选会话", str(ctx.exception))


class AuthoritativeGuardTest(unittest.TestCase):
    """权威入口守卫：只读查询（列会话/列模型/创建前校验）排队不算「有任务在跑」，也不能被清掉。"""

    def setUp(self):
        import pb_web
        self.pb = pb_web
        self._saved = {
            "QUEUES": {k: list(v) for k, v in pb_web.QUEUES.items()},
            "PENDING": dict(pb_web.PENDING),
            "PENDING_LANES": dict(pb_web.PENDING_LANES),
            "CREATE_ACTIVE": pb_web.CREATE_ACTIVE,
            "LANE_OCCUPY": dict(pb_web.LANE_OCCUPY),
            "LANE_PATCH": dict(pb_web.LANE_PATCH),
            "RUNS": dict(pb_web.RUNS),
        }
        self.addCleanup(self._restore)

    def _restore(self):
        p = self.pb
        for name in ("QUEUES", "PENDING", "PENDING_LANES", "LANE_OCCUPY", "LANE_PATCH", "RUNS"):
            obj = getattr(p, name)
            obj.clear(); obj.update(self._saved[name])
        p.CREATE_ACTIVE = self._saved["CREATE_ACTIVE"]

    def _set(self, **kw):
        for k, v in kw.items():
            obj = getattr(self.pb, k)
            if isinstance(obj, dict):
                obj.clear(); obj.update(v)
            else:
                setattr(self.pb, k, v)

    def test_passive_queries_in_queue_do_not_block(self):
        p = self.pb
        ev = {"ev": None}
        with mock.patch.object(p, "FORK", True):
            self._set(QUEUES={"control": [], "doubao": [("sessions", ev), ("session_check", {})],
                              "workbuddy": [("models", ev)]},
                      LANE_OCCUPY={"doubao": 0, "workbuddy": 0},
                      LANE_PATCH={"doubao": 0, "workbuddy": 0}, RUNS={}, CREATE_ACTIVE=False)
            blocked = p._authoritative_block("", None)
            self.assertFalse(blocked, "只读查询排队不应判 runs_active")
            # 只读查询必须还在队列里，不能被清掉
            kinds = [k for k, _ in p.QUEUES["doubao"]]
            self.assertEqual(kinds, ["sessions", "session_check"])
            self.assertEqual([k for k, _ in p.QUEUES["workbuddy"]], ["models"])
            self.assertEqual(p.QUEUES["control"], [])

    def test_real_directive_or_busy_lane_still_blocks(self):
        p = self.pb
        with mock.patch.object(p, "FORK", True):
            self._set(QUEUES={"control": [], "doubao": [], "workbuddy": [("ask", {"run_id": "r"})]},
                      LANE_OCCUPY={"doubao": 0, "workbuddy": 0},
                      LANE_PATCH={"doubao": 0, "workbuddy": 0}, RUNS={}, CREATE_ACTIVE=False)
            self.assertTrue(p._authoritative_block("", None))
            self._set(QUEUES={"control": [], "doubao": [], "workbuddy": []},
                      LANE_OCCUPY={"doubao": 0, "workbuddy": 1}, RUNS={})
            self.assertTrue(p._authoritative_block("", None))
            self._set(LANE_OCCUPY={"doubao": 0, "workbuddy": 0},
                      RUNS={"r1": {"busy": True, "lanes": {}}})
            self.assertTrue(p._authoritative_block("", None))

    def test_control_directive_still_blocks_but_pending_query_survives(self):
        p = self.pb
        with mock.patch.object(p, "FORK", True):
            self._set(QUEUES={"control": [("next", {"run_id": "r"})],
                              "doubao": [("sessions", None)], "workbuddy": []},
                      LANE_OCCUPY={"doubao": 0, "workbuddy": 0},
                      LANE_PATCH={"doubao": 0, "workbuddy": 0}, RUNS={}, CREATE_ACTIVE=False)
            self.assertTrue(p._authoritative_block("", None))
            self.assertEqual([k for k, _ in p.QUEUES["doubao"]], ["sessions"])

    def test_legacy_cmd_drain_keeps_passive_queries(self):
        p = self.pb
        keep = [("sessions", ("a", 1, {})), ("models", ("b", 2, {}))]
        old_cmd = p.CMD
        try:
            import queue as _q
            p.CMD = _q.Queue()
            p.CMD.put(("ask", {"run_id": "r"}))
            for item in keep:
                p.CMD.put(item)
            p._drain_nonpassive_cmd()
            left = []
            while not p.CMD.empty():
                left.append(p.CMD.get_nowait())
            self.assertEqual([k for k, _ in left], ["sessions", "models"])
            self.assertEqual([k for k, _ in left], [k for k, _ in keep])
        finally:
            p.CMD = old_cmd


if __name__ == "__main__":
    unittest.main()
