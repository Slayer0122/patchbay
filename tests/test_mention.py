"""@ 点名：桌面端与内置 harness 共用同一套别名，按左右槽路由（与槽位当前 driver 无关）。"""
import os
import sys
import unittest

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

from patchbay import relay  # noqa: E402


class MentionAliasTest(unittest.TestCase):
    def test_aliases_route_to_slots(self):
        cases = {
            "@小林 你好": ("doubao", "你好"),
            "@豆包 你好": ("doubao", "你好"),
            "@doubao hi": ("doubao", "hi"),
            "＠豆包：hi": ("doubao", "hi"),       # 全角 @ 与冒号也认
            "@小陈 你好": ("workbuddy", "你好"),
            "@WorkBuddy 你好": ("workbuddy", "你好"),
            "@wb 你好": ("workbuddy", "你好"),
            "@WB hi": ("workbuddy", "hi"),
        }
        for raw, want in cases.items():
            self.assertEqual(relay.parse_mention(raw), want, raw)

    def test_mention_must_be_at_start(self):
        for raw in ("你好 @豆包", "hello @wb", "问一下 @WorkBuddy 这个"):
            self.assertEqual(relay.parse_mention(raw), (None, raw), raw)

    def test_no_mention_keeps_raw(self):
        self.assertEqual(relay.parse_mention("给两位模型发消息"), (None, "给两位模型发消息"))


if __name__ == "__main__":
    unittest.main()
