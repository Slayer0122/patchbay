"""第三方模型配置的模型清单（精简版）：保存/兼容旧配置、活动模型回落、获取上游可用模型。"""
import json
import os
import shutil
import sys
import tempfile
import unittest
from pathlib import Path
from unittest import mock

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

from patchbay import config, upstream  # noqa: E402
import pb_web  # noqa: E402


class _TmpBuiltinCfg(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.mkdtemp()
        self.addCleanup(lambda: shutil.rmtree(self.tmp, True))
        self.old_local = config.LOCAL_CONFIG
        self.addCleanup(lambda: setattr(config, "LOCAL_CONFIG", self.old_local))
        config.LOCAL_CONFIG = Path(self.tmp) / "patchbay.local.json"
        self.old_local_data = dict(getattr(config, "_LOCAL", {}) or {})
        self.addCleanup(lambda: setattr(config, "_LOCAL", self.old_local_data))
        self.attrs = ("BUILTIN_BASE_URL", "BUILTIN_KEY_ENV", "BUILTIN_MODEL",
                      "BUILTIN_TIMEOUT", "BUILTIN_MODELS", "BUILTIN_LANE_MODELS")
        self.old = {a: getattr(config, a) for a in self.attrs}
        self.addCleanup(lambda: [setattr(config, a, v) for a, v in self.old.items()])
        config.LOCAL_CONFIG.write_text(json.dumps({
            "builtin": {"base_url": "http://up.test/v1", "api_key_env": "K",
                        "model": "m1", "timeout": 30},
            "other": {"x": 1},
        }, ensure_ascii=False), encoding="utf-8")
        config.BUILTIN_MODEL = "m1"
        config.BUILTIN_MODELS = [{"id": "m1", "name": ""}]
        config.BUILTIN_LANE_MODELS = {}
        self.p_probe = mock.patch.object(pb_web, "_probe_upstream_once")
        self.p_probe.start()
        self.addCleanup(self.p_probe.stop)

    def _save(self, payload):
        return pb_web._builtin_config_save(payload)

    def _disk(self):
        return json.loads(config.LOCAL_CONFIG.read_text(encoding="utf-8"))

    def test_save_models_list(self):
        code, body = self._save({
            "base_url": "http://up.test/v1", "api_key_env": "K", "timeout": "30",
            "models": [{"id": "m1", "name": "模型一"}, {"id": "m2", "name": ""}],
        })
        self.assertEqual(code, 200)
        self.assertEqual(body["builtin"]["models"],
                         [{"id": "m1", "name": "模型一"}, {"id": "m2", "name": ""}])
        self.assertEqual(body["builtin"]["model"], "m1")       # 活动模型保持不变
        disk = self._disk()
        self.assertEqual(disk["builtin"]["models"], body["builtin"]["models"])
        self.assertEqual(disk["builtin"]["model"], "m1")
        self.assertEqual(disk["other"], {"x": 1})              # 其它配置原样保留
        self.assertEqual(config.BUILTIN_MODELS, body["builtin"]["models"])
        self.assertIn("m1", [m["id"] for m in pb_web._builtin_config_payload()["builtin"]["models"]])

    def test_removing_active_model_falls_back_to_first(self):
        code, body = self._save({"models": [{"id": "m2", "name": ""}, {"id": "m3", "name": ""}]})
        self.assertEqual(code, 200)
        self.assertEqual(body["builtin"]["model"], "m2")
        self.assertEqual(config.BUILTIN_MODEL, "m2")

    def test_empty_list_clears_active_model(self):
        code, body = self._save({"models": []})
        self.assertEqual(code, 200)
        self.assertEqual(body["builtin"]["model"], "")
        self.assertEqual(body["builtin"]["models"], [])
        self.assertEqual(config.BUILTIN_MODEL, "")

    def test_legacy_single_model_payload_keeps_list_and_adds_active(self):
        code, body = self._save({"base_url": "http://up.test/v1", "api_key_env": "K",
                                 "timeout": 30, "model": "m9"})
        self.assertEqual(code, 200)
        self.assertEqual(body["builtin"]["model"], "m9")
        self.assertEqual(body["builtin"]["models"],
                         [{"id": "m9", "name": ""}, {"id": "m1", "name": ""}])

    def test_active_model_must_be_in_list_when_both_given(self):
        before = self._disk()
        code, body = self._save({"models": [{"id": "m2", "name": ""}], "model": "m9"})
        self.assertEqual(code, 400)
        self.assertIn("不在模型清单", body["error"])
        self.assertEqual(self._disk(), before)
        self.assertEqual(config.BUILTIN_MODEL, "m1")

    def test_models_dedupe_trim_and_ignore_empty_ids(self):
        code, body = self._save({"models": [
            {"id": " m1 ", "name": " A "}, {"id": "m1", "name": "B"},
            {"id": "  ", "name": "x"}, "m2",
        ]})
        self.assertEqual(code, 200)
        self.assertEqual(body["builtin"]["models"],
                         [{"id": "m1", "name": "A"}, {"id": "m2", "name": ""}])

    def test_models_must_be_list(self):
        code, body = self._save({"models": "m1"})
        self.assertEqual(code, 400)
        self.assertIn("数组", body["error"])

    def test_models_item_format(self):
        code, body = self._save({"models": [123]})
        self.assertEqual(code, 400)

    def test_payload_shape(self):
        body = pb_web._builtin_config_payload()
        self.assertIn("models", body["builtin"])
        self.assertIn("model", body["builtin"])
        self.assertEqual(body["builtin"]["lane_models"], {})
        self.assertEqual(body["builtin"]["models"], [{"id": "m1", "name": ""}])

    def test_save_lane_models_independent(self):
        self.assertTrue(pb_web._save_builtin_lane_model("doubao", "m2"))
        self.assertEqual(pb_web._builtin_config_payload()["builtin"]["lane_models"],
                         {"doubao": "m2"})
        self.assertEqual(config.BUILTIN_MODEL, "m1")       # 默认值没动
        self.assertEqual(config.BUILTIN_LANE_MODELS, {"doubao": "m2"})
        self.assertTrue(pb_web._save_builtin_lane_model("workbuddy", "m1"))
        self.assertEqual(config.BUILTIN_LANE_MODELS, {"doubao": "m2", "workbuddy": "m1"})
        disk = self._disk()
        self.assertEqual(disk["builtin"]["lane_models"],
                         {"doubao": "m2", "workbuddy": "m1"})

    def test_saving_list_keeps_lane_models_still_in_list(self):
        config.BUILTIN_LANE_MODELS = {"doubao": "m2", "workbuddy": "m1"}
        code, body = self._save({"models": [{"id": "m1", "name": ""},
                                            {"id": "m2", "name": ""}]})
        self.assertEqual(code, 200)
        self.assertEqual(body["builtin"]["lane_models"],
                         {"doubao": "m2", "workbuddy": "m1"})
        self.assertEqual(config.BUILTIN_LANE_MODELS,
                         {"doubao": "m2", "workbuddy": "m1"})

    def test_removed_model_clears_lane_override(self):
        config.BUILTIN_LANE_MODELS = {"doubao": "m2", "workbuddy": "m1"}
        code, body = self._save({"models": [{"id": "m1", "name": ""}]})
        self.assertEqual(code, 200)
        # doubao 选的 m2 被移出清单 → 清掉覆盖，回落到默认 m1；workbuddy 仍保持 m1
        self.assertEqual(body["builtin"]["lane_models"], {"workbuddy": "m1"})
        self.assertEqual(body["builtin"]["model"], "m1")
        self.assertEqual(config.BUILTIN_LANE_MODELS, {"workbuddy": "m1"})
        self.assertEqual(self._disk()["builtin"]["lane_models"], {"workbuddy": "m1"})

    def test_lane_model_resolution_and_adapter(self):
        from patchbay.adapters.openai import OpenAIAdapter
        config.BUILTIN_BASE_URL = "http://up.test/v1"
        config.BUILTIN_MODEL = "m1"
        config.BUILTIN_MODELS = [{"id": "m1", "name": ""}, {"id": "m2", "name": ""}]
        config.BUILTIN_LANE_MODELS = {"doubao": "m2"}
        self.assertEqual(upstream.lane_model("doubao"), "m2")
        self.assertEqual(upstream.lane_model("workbuddy"), "m1")
        self.assertEqual(OpenAIAdapter("doubao").current_model(), "m2")
        self.assertEqual(OpenAIAdapter("workbuddy").current_model(), "m1")
        self.assertEqual(OpenAIAdapter("doubao").models(), ["m2"])
        self.assertEqual(OpenAIAdapter("doubao").ready(), (True, "ok"))

    def test_on_model_switches_only_target_lane(self):
        """两个内置 harness 槽位各选各的模型：切左边不动右边。"""
        import threading
        old_state = dict(pb_web.STATE)
        self.addCleanup(lambda: (pb_web.STATE.clear(), pb_web.STATE.update(old_state)))
        pb_web.STATE.update({"run_id": "", "models": {"doubao": "m1", "workbuddy": "m1"}})
        w = pb_web.Worker()
        fake_ad = mock.Mock()
        with mock.patch.object(w, "_driver_for_lane", return_value="openai"), \
             mock.patch.object(w, "_ad", return_value=fake_ad), \
             mock.patch.object(upstream, "configured_models",
                               return_value=[{"id": "m1", "name": ""}, {"id": "m2", "name": ""}]):
            ev = threading.Event(); box = {}
            w.on_model(("doubao", "m2", ev, box))
            self.assertEqual(box.get("current"), "m2")
            self.assertEqual(pb_web.STATE["models"]["doubao"], "m2")
            self.assertEqual(pb_web.STATE["models"]["workbuddy"], "m1")  # 另一槽不受影响
            self.assertEqual(config.BUILTIN_LANE_MODELS, {"doubao": "m2"})
            self.assertEqual(config.BUILTIN_MODEL, "m1")
            # 再切右边，左边仍是 m2
            w.on_model(("workbuddy", "m2", ev, box))
            self.assertEqual(pb_web.STATE["models"]["doubao"], "m2")
            self.assertEqual(pb_web.STATE["models"]["workbuddy"], "m2")
            self.assertEqual(config.BUILTIN_LANE_MODELS, {"doubao": "m2", "workbuddy": "m2"})
            # 不在清单里的模型被拒绝，两边都不变
            w.on_model(("doubao", "nope", ev, box))
            self.assertIn("不在配置清单", box.get("error", ""))
            self.assertEqual(pb_web.STATE["models"]["doubao"], "m2")


class _FakeResp:
    def __init__(self, status=200, data=None):
        self.status_code = status
        self._data = data

    def json(self):
        return self._data


class ConfiguredModelsTest(unittest.TestCase):
    def test_configured_models_normalizes(self):
        with mock.patch.object(config, "BUILTIN_MODELS",
                               ["a", {"id": " b ", "name": " Bee "}, {"id": "a", "name": "x"},
                                {"name": "no-id"}, 3]), \
             mock.patch.object(config, "BUILTIN_MODEL", "a"):
            self.assertEqual(upstream.configured_models(),
                             [{"id": "a", "name": ""}, {"id": "b", "name": "Bee"}])

    def test_configured_models_empty_means_no_list_configured(self):
        with mock.patch.object(config, "BUILTIN_MODELS", []), \
             mock.patch.object(config, "BUILTIN_MODEL", "only"):
            self.assertEqual(upstream.configured_models(), [])

    def test_current_model_missing_from_list_is_prepended(self):
        with mock.patch.object(config, "BUILTIN_MODELS", [{"id": "a", "name": "A"}]), \
             mock.patch.object(config, "BUILTIN_MODEL", "cur"):
            self.assertEqual(upstream.configured_models(),
                             [{"id": "cur", "name": ""}, {"id": "a", "name": "A"}])

    def test_available_models_parses_items_with_names(self):
        resp = _FakeResp(200, {"data": [
            {"id": "m1", "name": "模型一"}, {"id": "m2"},
            {"id": "m1", "name": "重复"}, "m3",
        ]})
        with mock.patch.object(upstream, "models_url", return_value="http://up.test/v1/models"), \
             mock.patch.object(upstream.requests, "get", return_value=resp) as get, \
             mock.patch.object(upstream, "auth_headers", return_value={"Authorization": "Bearer k"}):
            items = upstream.available_models(timeout=5.0)
        self.assertEqual(items, [{"id": "m1", "name": "模型一"},
                                 {"id": "m2", "name": ""}, {"id": "m3", "name": ""}])
        get.assert_called_once_with("http://up.test/v1/models",
                                    headers={"Authorization": "Bearer k"}, timeout=5.0)

    def test_available_models_failure_returns_none(self):
        with mock.patch.object(upstream, "models_url", return_value="http://up.test/v1/models"), \
             mock.patch.object(upstream, "auth_headers", return_value={}):
            with mock.patch.object(upstream.requests, "get", return_value=_FakeResp(500, {})):
                self.assertIsNone(upstream.available_models())
            with mock.patch.object(upstream.requests, "get", side_effect=RuntimeError("boom")):
                self.assertIsNone(upstream.available_models())
            with mock.patch.object(upstream.requests, "get", return_value=_FakeResp(200, {"data": "x"})):
                self.assertIsNone(upstream.available_models())
        with mock.patch.object(upstream, "models_url", return_value=""):
            self.assertIsNone(upstream.available_models())


class _FakeCDPAdapter:
    """假装的桌面端适配器：模型列表与当前模型都在“客户端”里。"""
    has_sessions = True

    def __init__(self, items=None, cur=""):
        self._items = list(items if items is not None else ["豆包-快速版", "豆包-专业版", "免费车道模型"])
        self._cur = cur or self._items[-1]

    def models(self):
        return list(self._items)

    def current_model(self):
        return self._cur

    def set_model(self, name):
        if name not in self._items:
            raise RuntimeError("客户端没有这个模型：" + name)
        self._cur = name
        return name


class PerDriverModelSourceTest(unittest.TestCase):
    """模型列表/当前模型必须按槽位当前 driver 取：CDP 读客户端，内置 harness 读配置清单。"""
    def setUp(self):
        self._old_state = dict(pb_web.STATE)
        self.addCleanup(lambda: (pb_web.STATE.clear(), pb_web.STATE.update(self._old_state)))
        self._old_cache = dict(pb_web.MODEL_CACHE)
        self.addCleanup(lambda: (pb_web.MODEL_CACHE.clear(), pb_web.MODEL_CACHE.update(self._old_cache)))
        pb_web.MODEL_CACHE.clear()
        self.w = pb_web.Worker()

    def _run(self, target, driver, adapter, configured=None):
        import threading
        ev = threading.Event(); box = {}
        with mock.patch.object(self.w, "_driver_for_lane", return_value=driver), \
             mock.patch.object(self.w, "_ad", return_value=adapter):
            if configured is not None:
                with mock.patch.object(upstream, "configured_models", return_value=configured):
                    self.w.on_models((target, ev, box))
            else:
                self.w.on_models((target, ev, box))
        return box

    def test_cdp_lane_uses_client_models_not_builtin_list(self):
        ad = _FakeCDPAdapter()
        box = self._run("doubao", "cdp:doubao", ad,
                        configured=[{"id": "内置m1", "name": "内置显示名"}])
        self.assertEqual(box["items"], ["豆包-快速版", "豆包-专业版", "免费车道模型"])
        self.assertEqual(box["current"], "免费车道模型")
        self.assertEqual(box["driver"], "cdp:doubao")
        self.assertFalse(box.get("configured"))
        self.assertFalse(box.get("labels"))
        self.assertEqual(pb_web.STATE["models"]["doubao"], "免费车道模型")
        self.assertEqual(pb_web.STATE["model_drivers"]["doubao"], "cdp:doubao")
        self.assertEqual(pb_web.MODEL_CACHE["doubao"]["driver"], "cdp:doubao")

    def test_openai_lane_uses_configured_list(self):
        class Ad:
            has_sessions = False
            def current_model(self): return "m1"
            def models(self): return ["m1"]
        box = self._run("workbuddy", "openai", Ad(),
                        configured=[{"id": "m1", "name": "模型一"}, {"id": "m2", "name": ""}])
        self.assertEqual(box["items"], ["m1", "m2"])
        self.assertEqual(box["labels"], {"m1": "模型一"})
        self.assertTrue(box["configured"])
        self.assertEqual(box["driver"], "openai")
        self.assertEqual(pb_web.STATE["model_drivers"]["workbuddy"], "openai")
        self.assertEqual(pb_web.MODEL_CACHE["workbuddy"]["driver"], "openai")

    def test_cache_only_matches_same_driver(self):
        import time as _time
        pb_web.MODEL_CACHE["doubao"] = {
            "items": ["豆包-专业版"], "at": _time.time(), "driver": "cdp:doubao",
            "current": "豆包-专业版", "labels": {}, "configured": False,
        }
        # 同一槽位换了 driver：旧缓存不能被拿来当新 driver 的模型列表
        self.assertIsNone(pb_web._models_cache_get("doubao", "openai"))
        got = pb_web._models_cache_get("doubao", "cdp:doubao")
        self.assertEqual(got["items"], ["豆包-专业版"])
        self.assertEqual(got["current"], "豆包-专业版")
        self.assertEqual(got["driver"], "cdp:doubao")
        self.assertEqual(got["labels"], {})
        self.assertFalse(got["configured"])
        # 过期缓存不命中
        pb_web.MODEL_CACHE["doubao"]["at"] = _time.time() - pb_web.MODEL_TTL - 1
        self.assertIsNone(pb_web._models_cache_get("doubao", "cdp:doubao"))

    def test_openai_cache_current_comes_from_lane_model(self):
        import time as _time
        pb_web.MODEL_CACHE["workbuddy"] = {
            "items": ["m1"], "at": _time.time(), "driver": "openai",
            "current": "stale", "labels": {"m1": "模型一"}, "configured": True,
        }
        with mock.patch.object(config, "BUILTIN_MODEL", "m1"), \
             mock.patch.object(config, "BUILTIN_LANE_MODELS", {"workbuddy": "m2"}):
            got = pb_web._models_cache_get("workbuddy", "openai")
        self.assertEqual(got["current"], "m2")          # 实时算，不用缓存里的旧值
        self.assertEqual(got["labels"], {"m1": "模型一"})
        self.assertTrue(got["configured"])

    def test_cdp_model_switch_changes_client_only(self):
        import threading
        ad = _FakeCDPAdapter()
        attrs = ("BUILTIN_MODEL", "BUILTIN_LANE_MODELS")
        old = {a: getattr(config, a) for a in attrs}
        self.addCleanup(lambda: [setattr(config, a, v) for a, v in old.items()])
        config.BUILTIN_MODEL = "m1"
        config.BUILTIN_LANE_MODELS = {"workbuddy": "m1"}
        with mock.patch.object(self.w, "_driver_for_lane", return_value="cdp:doubao"), \
             mock.patch.object(self.w, "_ad", return_value=ad), \
             mock.patch.object(pb_web, "_save_builtin_lane_model") as save:
            ev = threading.Event(); box = {}
            self.w.on_model(("doubao", "豆包-快速版", ev, box))
        self.assertEqual(box.get("current"), "豆包-快速版")
        self.assertEqual(ad.current_model(), "豆包-快速版")
        self.assertEqual(pb_web.STATE["models"]["doubao"], "豆包-快速版")
        self.assertEqual(pb_web.STATE["model_drivers"]["doubao"], "cdp:doubao")
        self.assertFalse(save.called)                    # 不写内置 harness 配置
        self.assertEqual(config.BUILTIN_LANE_MODELS, {"workbuddy": "m1"})
        self.assertEqual(config.BUILTIN_MODEL, "m1")
        self.assertEqual(pb_web.STATE["models"]["workbuddy"], self._old_state["models"]["workbuddy"])


if __name__ == "__main__":
    unittest.main()
