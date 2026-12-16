"""decide.plan / breaker_limit / layer_of 的单测（规格 §5.3、A30）。"""

import unittest

from patchbay.adapters.base import error_kind_of, layer_of
from patchbay.decide import BUTTONS, FALLBACK, plan, plan_safe, breaker_limit

KEYS = {"action", "visible", "message", "buttons", "counts_toward_breaker"}


class TestPlanShape(unittest.TestCase):
    def test_five_keys_always(self):
        for layer in ("capture", "transport", "upstream", "policy", "user", "??"):
            for kind in ("timeout", "network", "auth", "too_long", "cancelled", ""):
                for driver in ("cdp:doubao", "cdp:workbuddy", "openai", ""):
                    for attempt in (0, 1, 3):
                        got = plan(layer, kind, driver, attempt)
                        self.assertEqual(set(got), KEYS, (layer, kind, driver, attempt))

    def test_pure_deterministic(self):
        a = plan("upstream", "rate_limit", "openai", 1)
        for _ in range(100):
            self.assertEqual(plan("upstream", "rate_limit", "openai", 1), a)

    def test_visible_unless_ignore(self):
        for layer in ("capture", "transport", "upstream", "policy", "??"):
            got = plan(layer, "timeout", "cdp:doubao", 0)
            self.assertTrue(got["visible"])

    def test_buttons_non_empty_when_user_must_act(self):
        # §5.3 结果表里 recover/retry 是后端自动动作，按钮列为「—」；
        # 必须有按钮的是需要用户出手的 ask_user / stop。
        for layer in ("capture", "transport", "upstream", "policy", "??"):
            for attempt in (0, 1, 5):
                for kind in ("timeout", "network", "auth", "too_long", "server_error"):
                    got = plan(layer, kind, "openai", attempt)
                    if got["action"] in ("ask_user", "stop"):
                        self.assertTrue(got["buttons"], (layer, kind, attempt))

    def test_button_ids_known(self):
        for layer in ("capture", "transport", "upstream", "policy"):
            for attempt in (0, 1, 5):
                for kind in ("timeout", "network", "auth", "too_long"):
                    for b in plan(layer, kind, "openai", attempt)["buttons"]:
                        self.assertIn(b["id"], BUTTONS)
                        self.assertEqual(set(b), {"id", "label"})


class TestPlanTable(unittest.TestCase):
    def test_capture_cdp_first_recover(self):
        self.assertEqual(plan("capture", "timeout", "cdp:doubao", 0)["action"], "recover")

    def test_capture_cdp_second_ask(self):
        got = plan("capture", "timeout", "cdp:doubao", 1)
        self.assertEqual(got["action"], "ask_user")
        self.assertEqual([b["id"] for b in got["buttons"]], ["retry_turn", "refresh"])

    def test_transport_cdp_retry_then_ask(self):
        self.assertEqual(plan("transport", "client_unavailable", "cdp:doubao", 0)["action"], "retry")
        self.assertEqual(plan("transport", "client_unavailable", "cdp:doubao", 1)["action"], "ask_user")

    def test_transport_openai_retry_then_ask(self):
        self.assertEqual(plan("transport", "network", "openai", 0)["action"], "retry")
        self.assertEqual(plan("transport", "network", "openai", 1)["action"], "ask_user")

    def test_rate_limit_backoff(self):
        for attempt in (0, 1, 2):
            self.assertEqual(plan("upstream", "rate_limit", "openai", attempt)["action"], "retry")
        self.assertEqual(plan("upstream", "rate_limit", "openai", 3)["action"], "ask_user")

    def test_server_error_retry_once(self):
        self.assertEqual(plan("upstream", "server_error", "openai", 0)["action"], "retry")
        self.assertEqual(plan("upstream", "server_error", "openai", 1)["action"], "ask_user")

    def test_auth_and_bad_request_never_retry(self):
        for kind in ("auth", "bad_request"):
            for attempt in (0, 1, 3):
                self.assertEqual(plan("upstream", kind, "openai", attempt)["action"], "ask_user")

    def test_too_long_buttons(self):
        got = plan("policy", "too_long", "openai", 0)
        self.assertEqual(got["action"], "ask_user")
        self.assertEqual([b["id"] for b in got["buttons"]], ["switch_model", "fold_now"])

    def test_content_filter_buttons(self):
        got = plan("policy", "content_filter", "openai", 0)
        self.assertEqual([b["id"] for b in got["buttons"]], ["edit_prompt", "switch_model"])

    def test_cancelled_ignore(self):
        got = plan("user", "cancelled", "cdp:doubao", 0)
        self.assertEqual(got["action"], "ignore")
        self.assertFalse(got["visible"])
        self.assertEqual(got["buttons"], [])
        self.assertFalse(got["counts_toward_breaker"])

    def test_empty_layer_with_cancelled_kind_is_ignore(self):
        self.assertEqual(plan("", "cancelled", "openai", 0)["action"], "ignore")

    def test_unknown_layer_is_visible(self):
        got = plan("weird", "whatever", "openai", 0)
        self.assertTrue(got["visible"])
        self.assertTrue(got["buttons"])


class TestBreaker(unittest.TestCase):
    def test_limits(self):
        self.assertEqual(breaker_limit("policy"), 1)
        self.assertEqual(breaker_limit("upstream", "auth"), 1)
        self.assertEqual(breaker_limit("upstream", "bad_request"), 1)
        self.assertEqual(breaker_limit("upstream", "rate_limit"), 3)
        self.assertEqual(breaker_limit("upstream", "server_error"), 3)
        self.assertEqual(breaker_limit("transport"), 3)
        self.assertEqual(breaker_limit("capture"), 2)
        self.assertEqual(breaker_limit("user"), 0)

    def test_single_arg_upstream(self):
        self.assertEqual(breaker_limit("upstream"), 3)

    def test_unknown(self):
        self.assertEqual(breaker_limit(""), 3)


class TestPlanSafe(unittest.TestCase):
    """A30：计划器出错不得冒到主循环，且必须给用户留出口。"""

    def test_normal_passthrough(self):
        self.assertEqual(plan_safe("capture", "timeout", "cdp:doubao", 0),
                         plan("capture", "timeout", "cdp:doubao", 0))

    def test_garbage_input_does_not_raise(self):
        for bad in (None, "", "x", 3, [], {}):
            got = plan_safe(bad, bad, bad, bad)
            self.assertEqual(set(got), KEYS)
            self.assertTrue(got["visible"])

    def test_broken_plan_is_caught(self):
        # 模拟将来有人往 plan() 里塞了会抛的东西
        import patchbay.decide as d
        orig = d.plan
        d.plan = lambda *a, **k: (_ for _ in ()).throw(RuntimeError("boom"))
        try:
            got = d.plan_safe("capture", "timeout", "cdp:doubao", 0)
        finally:
            d.plan = orig
        self.assertEqual(got["action"], "ask_user")
        self.assertTrue(got["message"])
        self.assertTrue(got["buttons"])
        self.assertEqual(got["buttons"][0]["id"], "retry_turn")

    def test_broken_shape_is_caught(self):
        import patchbay.decide as d
        orig = d.plan
        d.plan = lambda *a, **k: {"action": "retry"}
        try:
            got = d.plan_safe("capture", "timeout", "cdp:doubao", 0)
        finally:
            d.plan = orig
        self.assertEqual(got["action"], "ask_user")

    def test_fallback_buttons_are_copies(self):
        a = plan_safe(None, None, None, None)
        b = plan_safe(None, None, None, None)
        a["buttons"][0]["label"] = "改了"
        self.assertNotEqual(b["buttons"][0]["label"], "改了")
        self.assertEqual(FALLBACK["buttons"][0]["label"], BUTTONS["retry_turn"])


class TestLayerOf(unittest.TestCase):
    def test_rules(self):
        self.assertEqual(layer_of("interrupted"), "user")
        self.assertEqual(layer_of("timeout"), "capture")
        self.assertEqual(layer_of("error", "client_unavailable"), "transport")
        self.assertEqual(layer_of("error", "抽风"), "upstream")

    def test_error_kind_of_cancelled(self):
        self.assertEqual(error_kind_of("interrupted"), "cancelled")
        self.assertEqual(error_kind_of("timeout"), "timeout")
        self.assertEqual(error_kind_of("error"), "client_unavailable")


if __name__ == "__main__":
    unittest.main()
