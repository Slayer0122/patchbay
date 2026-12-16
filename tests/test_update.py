"""检查更新：只认正式 Release、不把 beta/草稿当更新，按版本语义比较。"""

import json
import os
import sys
import threading
import unittest
from unittest import mock

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

import pb_web  # noqa: E402


def _rel(tag, *, draft=False, prerelease=False, body="- 一条改动", url=""):
    return {"tag_name": tag, "draft": draft, "prerelease": prerelease,
            "body": body, "html_url": url or f"https://github.com/x/y/releases/tag/{tag}",
            "published_at": "2026-12-16T00:00:00Z"}


class VersionCompareTest(unittest.TestCase):
    def test_numeric_order(self):
        self.assertTrue(pb_web._needs_update("1.0.9", "1.0.10"))
        self.assertFalse(pb_web._needs_update("1.0.10", "1.0.9"))
        self.assertFalse(pb_web._needs_update("1.1.0", "1.1.0"))

    def test_beta_never_offered_as_update(self):
        # 远端是 beta/rc：普通正式版用户不提示；同数字 beta 也不提示
        self.assertFalse(pb_web._needs_update("1.0.3", "1.1.0-beta"))
        self.assertFalse(pb_web._needs_update("1.1.0-beta", "1.2.0-beta"))
        self.assertFalse(pb_web._needs_update("1.1.0", "1.1.0-beta"))
        self.assertFalse(pb_web._needs_update("1.0.3", "1.1.0-rc.1"))

    def test_beta_user_can_promote_to_same_final(self):
        self.assertTrue(pb_web._needs_update("1.1.0-beta", "1.1.0"))
        self.assertTrue(pb_web._needs_update("1.1.0-beta", "1.2.0"))
        self.assertFalse(pb_web._needs_update("1.1.0-beta", "1.0.3"))


class PickReleaseTest(unittest.TestCase):
    def test_skips_draft_and_prerelease(self):
        rel, why = pb_web._pick_release([
            _rel("v2.0.0-beta", prerelease=True),
            _rel("v1.9.0", draft=True),
            _rel("v1.8.0"),
            _rel("v1.7.0"),
        ])
        self.assertEqual(rel["version"], "1.8.0")
        self.assertEqual(why, "")

    def test_picks_highest_semantic_not_list_order(self):
        rel, _ = pb_web._pick_release([_rel("v1.0.9"), _rel("v1.0.10"), _rel("v1.0.2")])
        self.assertEqual(rel["version"], "1.0.10")

    def test_prerelease_tag_skipped_even_if_flag_false(self):
        rel, _ = pb_web._pick_release([_rel("v2.0.0-beta"), _rel("v1.9.0")])
        self.assertEqual(rel["version"], "1.9.0")

    def test_only_prereleases_means_no_stable(self):
        rel, why = pb_web._pick_release([_rel("v2.0.0-beta", prerelease=True)])
        self.assertIsNone(rel)
        self.assertIn("正式版", why)

    def test_notes_parsed_from_body(self):
        rel, _ = pb_web._pick_release([_rel(
            "v1.2.0", body="## 本次更新：\n\n- 第一条改动\n- 第二条改动\n\n下载：见 Assets。")])
        self.assertEqual(rel["notes"], ["第一条改动", "第二条改动"])
        self.assertIn("releases/tag/v1.2.0", rel["url"])


class _Resp:
    def __init__(self, data):
        self._data = json.dumps(data).encode("utf-8")

    def read(self, n=-1):
        return self._data

    def __enter__(self):
        return self

    def __exit__(self, *a):
        return False


class FetchUpdateTest(unittest.TestCase):
    def test_fetch_uses_releases_not_main_branch(self):
        seen = []
        def fake_urlopen(req, timeout=0):
            seen.append(req.full_url)
            return _Resp([
                _rel("v1.5.0-beta", prerelease=True, body="- beta 内容"),
                _rel("v1.4.0", body="- 正式内容"),
            ])
        with mock.patch.object(pb_web.urllib.request, "urlopen", fake_urlopen):
            got = pb_web._fetch_update(threading.Event(), timeout=1)
        self.assertTrue(seen and all("/releases" in u for u in seen),
                        "检查更新不应再读 main 分支的 version.json/pyproject")
        self.assertTrue(all("version.json" not in u and "pyproject" not in u for u in seen))
        self.assertEqual(got["version"], "1.4.0")
        self.assertEqual(got["notes"], ["正式内容"])
        self.assertNotIn("beta", json.dumps(got, ensure_ascii=False).lower())

    def test_fetch_all_prerelease_reports_error(self):
        with mock.patch.object(pb_web.urllib.request, "urlopen",
                               lambda req, timeout=0: _Resp([_rel("v2.0.0-beta", prerelease=True)])):
            got = pb_web._fetch_update(threading.Event(), timeout=1)
        self.assertIn("error", got)

    def test_fetch_cancel(self):
        ev = threading.Event(); ev.set()
        got = pb_web._fetch_update(ev, timeout=1)
        self.assertTrue(got.get("cancelled"))


if __name__ == "__main__":
    unittest.main()
