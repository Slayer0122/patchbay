"""网页工具（web_fetch / web_search）单测：SSRF 防护、HTML 转文本、截断、搜索 provider 协议。

不连真实外网：requests.get/post 全部 mock；公网主机名校验也 mock（避免测试依赖 DNS/网络）。
"""
import json
import os
import socket
import sys
import unittest
from unittest import mock

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

from patchbay import config  # noqa: E402
from patchbay.tools import web  # noqa: E402
from patchbay.tools.local import call_tool  # noqa: E402
from patchbay.tools.guard import Workspace  # noqa: E402
import tempfile, shutil  # noqa: E402


class _FakeResp:
    def __init__(self, status=200, headers=None, body=b"", text=None, js=None, url=""):
        self.status_code = status
        self.headers = headers or {}
        self._body = body if isinstance(body, bytes) else str(body or "").encode("utf-8")
        self._text = text
        self._js = js
        self.url = url
        self.closed = False

    def iter_content(self, chunk_size=65536):
        step = max(1, chunk_size)
        for i in range(0, len(self._body), step):
            yield self._body[i:i + step]

    @property
    def text(self):
        if self._text is not None:
            return self._text
        return self._body.decode("utf-8", "replace")

    def json(self):
        if self._js is not None:
            return self._js
        return json.loads(self.text)

    def close(self):
        self.closed = True


class FetchTest(unittest.TestCase):
    def _fetch(self, args, resp_fn=None):
        calls = []
        def fake_get(url, **kwargs):
            calls.append((url, kwargs))
            if resp_fn:
                return resp_fn(url, kwargs)
            return _FakeResp(200, {"Content-Type": "text/html; charset=utf-8"},
                             "<html><body><h1>标题</h1><p>正文内容</p><script>alert(1)</script></body></html>")
        with mock.patch.object(web.requests, "get", side_effect=fake_get), \
             mock.patch.object(web, "_is_public_host", return_value=True):
            return web.call_web_tool("web_fetch", args), calls

    def test_basic_html_to_text(self):
        out, calls = self._fetch({"url": "https://example.com/a"})
        r = json.loads(out)
        self.assertTrue(r["ok"])
        self.assertIn("标题", r["content"])
        self.assertIn("正文内容", r["content"])
        self.assertNotIn("<h1>", r["content"])
        self.assertNotIn("alert(1)", r["content"])
        self.assertEqual(r["status"], 200)
        self.assertEqual(calls[0][0], "https://example.com/a")
        self.assertFalse(calls[0][1]["allow_redirects"])

    def test_plain_text_kept(self):
        out, _ = self._fetch({"url": "https://example.com/robots.txt"},
                             lambda u, k: _FakeResp(200, {"Content-Type": "text/plain"},
                                                    b"User-agent: *\nDisallow:\n"))
        r = json.loads(out)
        self.assertTrue(r["ok"])
        self.assertEqual(r["content"], "User-agent: *\nDisallow:")

    def test_max_chars_truncates(self):
        out, _ = self._fetch({"url": "https://example.com", "max_chars": 500},
                             lambda u, k: _FakeResp(200, {"Content-Type": "text/plain"},
                                                    ("甲" * 5000).encode("utf-8")))
        r = json.loads(out)
        self.assertLessEqual(len(r["content"]), 500)
        self.assertTrue(r["truncated"])

    def test_http_error_status(self):
        out, _ = self._fetch({"url": "https://example.com"}, lambda u, k: _FakeResp(404, {}, "not found"))
        r = json.loads(out)
        self.assertFalse(r["ok"]); self.assertIn("404", r["error"])

    def test_unsupported_binary(self):
        out, _ = self._fetch({"url": "https://example.com/x.pdf"},
                             lambda u, k: _FakeResp(200, {"Content-Type": "application/pdf"}, b"%PDF"))
        r = json.loads(out)
        self.assertFalse(r["ok"]); self.assertIn("不支持", r["error"])

    def test_non_http_scheme_rejected(self):
        r = json.loads(web.call_web_tool("web_fetch", {"url": "file:///c:/windows/win.ini"}))
        self.assertFalse(r["ok"]); self.assertIn("http", r["error"].lower())

    def test_loopback_rejected(self):
        r = json.loads(web.call_web_tool("web_fetch", {"url": "http://127.0.0.1:8765/api/state"}))
        self.assertFalse(r["ok"]); self.assertIn("公网", r["error"])

    def test_localhost_name_rejected(self):
        r = json.loads(web.call_web_tool("web_fetch", {"url": "http://localhost:8765/"}))
        self.assertFalse(r["ok"])

    def test_private_ip_rejected(self):
        r = json.loads(web.call_web_tool("web_fetch", {"url": "http://192.168.1.1/"}))
        self.assertFalse(r["ok"])

    def test_redirect_loop_to_private_rejected(self):
        def get(url, **kw):
            if url == "https://example.com/start":
                return _FakeResp(302, {"Location": "http://127.0.0.1:8765/secret"})
            return _FakeResp(200, {"Content-Type": "text/html"}, "<p>leak</p>")
        real_public = web._is_public_host
        def is_pub(host):
            if host == "example.com":
                return True
            return real_public(host)
        with mock.patch.object(web.requests, "get", side_effect=get), \
             mock.patch.object(web, "_is_public_host", side_effect=is_pub):
            r = json.loads(web.call_web_tool("web_fetch", {"url": "https://example.com/start"}))
        self.assertFalse(r["ok"])
        self.assertIn("不允许", r["error"])

    def test_redirect_to_public_allowed(self):
        def get(url, **kw):
            if url == "https://example.com/old":
                return _FakeResp(301, {"Location": "https://example.com/new"})
            return _FakeResp(200, {"Content-Type": "text/html"}, "<p>到了</p>")
        with mock.patch.object(web.requests, "get", side_effect=get), \
             mock.patch.object(web, "_is_public_host", return_value=True):
            r = json.loads(web.call_web_tool("web_fetch", {"url": "https://example.com/old"}))
        self.assertTrue(r["ok"]); self.assertIn("到了", r["content"])

    def test_is_public_host_rules(self):
        for bad in ("localhost", "127.0.0.1", "10.0.0.5", "192.168.1.2", "169.254.1.1",
                    "::1", "fe80::1", "0.0.0.0", "foo.localhost", "intranet.local"):
            self.assertFalse(web._is_public_host(bad), bad)
        # 直接给公网字面 IP（不依赖 DNS）
        self.assertTrue(web._is_public_host("8.8.8.8"))


class SearchTest(unittest.TestCase):
    def _run(self, provider, endpoint, key_env="PATCHBAY_SEARCH_KEY", env=None,
             resp=None, **args):
        resp = resp or _FakeResp(200, {"Content-Type": "application/json"}, js={
            "results": [{"title": "结果一", "url": "https://a.test", "content": "摘要一"}],
            "web": {"results": [{"title": "结果一", "url": "https://a.test", "description": "摘要一"}]},
            "organic_results": [{"title": "结果一", "link": "https://a.test", "snippet": "摘要一"}],
        })
        get_mock = mock.MagicMock(return_value=resp)
        post_mock = mock.MagicMock(return_value=resp)
        args = args or {"query": "python 文件读写", "count": 3}
        env = dict(env or {})
        with mock.patch.dict(os.environ, env, clear=False), \
             mock.patch.object(config, "TOOLS_SEARCH_PROVIDER", provider), \
             mock.patch.object(config, "TOOLS_SEARCH_ENDPOINT", endpoint), \
             mock.patch.object(config, "TOOLS_SEARCH_KEY_ENV", key_env), \
             mock.patch.object(web.requests, "get", get_mock), \
             mock.patch.object(web.requests, "post", post_mock):
            out = json.loads(web.call_web_tool("web_search", args))
        return out, get_mock, post_mock

    def test_unconfigured_provider_gives_helpful_error(self):
        out, _, _ = self._run("", "", env={})
        self.assertFalse(out["ok"])
        self.assertIn("未配置联网搜索", out["error"])

    def test_tavily(self):
        out, get_m, post_m = self._run("tavily", "https://api.tavily.com/search",
                                       env={"PATCHBAY_SEARCH_KEY": "k-123"})
        self.assertTrue(out["ok"], out)
        self.assertEqual(out["provider"], "tavily")
        self.assertEqual(out["results"][0]["title"], "结果一")
        self.assertEqual(out["results"][0]["url"], "https://a.test")
        self.assertIn("结果一", out["content"])
        post_m.assert_called_once()
        kwargs = post_m.call_args.kwargs
        self.assertEqual(kwargs["json"]["query"], "python 文件读写")
        self.assertEqual(kwargs["json"]["max_results"], 3)
        self.assertEqual(kwargs["json"]["api_key"], "k-123")
        get_m.assert_not_called()

    def test_brave(self):
        out, get_m, _ = self._run("brave", "https://api.search.brave.com/res/v1/web/search",
                                  env={"PATCHBAY_SEARCH_KEY": "bk"})
        self.assertTrue(out["ok"], out)
        kwargs = get_m.call_args.kwargs
        self.assertEqual(kwargs["headers"]["X-Subscription-Token"], "bk")
        self.assertEqual(kwargs["params"]["q"], "python 文件读写")
        self.assertEqual(out["results"][0]["snippet"], "摘要一")

    def test_serpapi(self):
        out, get_m, _ = self._run("serpapi", "https://serpapi.com/search.json",
                                  env={"PATCHBAY_SEARCH_KEY": "sk"})
        self.assertTrue(out["ok"], out)
        self.assertEqual(get_m.call_args.kwargs["params"]["api_key"], "sk")
        self.assertEqual(get_m.call_args.kwargs["params"]["engine"], "google")

    def test_searxng_needs_no_key(self):
        out, get_m, _ = self._run("searxng", "http://127.0.0.1:8888/search", env={})
        self.assertTrue(out["ok"], out)
        self.assertEqual(get_m.call_args.kwargs["params"]["format"], "json")
        self.assertEqual(out["provider"], "searxng")

    def test_missing_key_env(self):
        out, _, _ = self._run("tavily", "https://api.tavily.com/search", env={})
        self.assertFalse(out["ok"])
        self.assertIn("PATCHBAY_SEARCH_KEY", out["error"])

    def test_unsupported_provider(self):
        out, _, _ = self._run("nope", "https://x.test")
        self.assertFalse(out["ok"]); self.assertIn("不支持", out["error"])

    def test_http_error(self):
        resp = _FakeResp(429, {"Content-Type": "application/json"}, text="rate limited")
        out, _, _ = self._run("tavily", "https://api.tavily.com/search",
                              env={"PATCHBAY_SEARCH_KEY": "k"}, resp=resp)
        self.assertFalse(out["ok"]); self.assertIn("429", out["error"])

    def test_timeout(self):
        def boom(*a, **k):
            raise web.requests.exceptions.Timeout("slow")
        with mock.patch.dict(os.environ, {"PATCHBAY_SEARCH_KEY": "k"}), \
             mock.patch.object(config, "TOOLS_SEARCH_PROVIDER", "tavily"), \
             mock.patch.object(config, "TOOLS_SEARCH_ENDPOINT", "https://api.tavily.com/search"), \
             mock.patch.object(config, "TOOLS_SEARCH_KEY_ENV", "PATCHBAY_SEARCH_KEY"), \
             mock.patch.object(web.requests, "post", side_effect=boom):
            out = json.loads(web.call_web_tool("web_search", {"query": "x"}))
        self.assertFalse(out["ok"]); self.assertIn("超时", out["error"])

    def test_empty_query(self):
        out, _, _ = self._run("tavily", "https://api.tavily.com/search", env={"PATCHBAY_SEARCH_KEY": "k"},
                              query="  ")
        self.assertFalse(out["ok"])


class DispatchTest(unittest.TestCase):
    def test_web_tools_through_call_tool(self):
        tmp = tempfile.mkdtemp(); self.addCleanup(lambda: shutil.rmtree(tmp, True))
        ws = Workspace(tmp)
        with mock.patch.object(web.requests, "get", return_value=_FakeResp(
                200, {"Content-Type": "text/html"}, "<p>通过 call_tool</p>")), \
             mock.patch.object(web, "_is_public_host", return_value=True):
            out = json.loads(call_tool(ws, "web_fetch", {"url": "https://example.com"}))
        self.assertTrue(out["ok"]); self.assertIn("通过 call_tool", out["content"])


class ToolsConfigSaveTest(unittest.TestCase):
    """POST /api/tools/config 的保存实现：只写变量名/地址，不落盘密钥。"""
    def setUp(self):
        import pathlib
        import pb_web
        self.pb_web = pb_web
        self.tmp = tempfile.mkdtemp()
        self.addCleanup(lambda: shutil.rmtree(self.tmp, True))
        self.old_local = config.LOCAL_CONFIG
        self.addCleanup(lambda: setattr(config, "LOCAL_CONFIG", self.old_local))
        self.old_local_data = dict(getattr(config, "_LOCAL", {}) or {})
        self.addCleanup(lambda: setattr(config, "_LOCAL", self.old_local_data))
        config.LOCAL_CONFIG = pathlib.Path(self.tmp) / "patchbay.local.json"
        config.LOCAL_CONFIG.write_text(json.dumps(
            {"tools": {"enabled": True, "approval": "ask"}, "builtin": {"model": "m"}},
            ensure_ascii=False), encoding="utf-8")
        self.attrs = ("TOOLS_SEARCH_PROVIDER", "TOOLS_SEARCH_KEY_ENV",
                      "TOOLS_SEARCH_ENDPOINT", "TOOLS_SEARCH_TIMEOUT")
        self.old = {a: getattr(config, a) for a in self.attrs}
        self.addCleanup(lambda: [setattr(config, a, v) for a, v in self.old.items()])

    def test_save_tavily(self):
        code, body = self.pb_web._tools_config_save({
            "search_provider": "Tavily", "search_key_env": "MY_SEARCH_KEY",
            "search_endpoint": "", "search_timeout": "20"})
        self.assertEqual(code, 200)
        self.assertTrue(body["ok"])
        data = json.loads(config.LOCAL_CONFIG.read_text(encoding="utf-8"))
        self.assertEqual(data["tools"]["search_provider"], "tavily")
        self.assertEqual(data["tools"]["search_key_env"], "MY_SEARCH_KEY")
        self.assertEqual(data["tools"]["search_timeout"], 20)
        self.assertTrue(data["tools"]["enabled"])          # 既有开关/其它字段保留
        self.assertEqual(data["tools"]["approval"], "ask")
        self.assertEqual(data["builtin"]["model"], "m")
        self.assertEqual(config.TOOLS_SEARCH_PROVIDER, "tavily")
        self.assertEqual(config.TOOLS_SEARCH_TIMEOUT, 20)
        # 返回快照格式与 GET /api/tools 一致
        self.assertIn("web", body)
        self.assertEqual(body["web"]["search"]["provider"], "tavily")
        self.assertEqual(body["web"]["search"]["key_env"], "MY_SEARCH_KEY")
        self.assertTrue(body["web"]["fetch"])

    def test_secret_value_not_written(self):
        code, _ = self.pb_web._tools_config_save({
            "search_provider": "brave", "search_key_env": "PATCHBAY_SEARCH_KEY",
            "search_key": "sk-should-not-be-stored", "search_timeout": 15})
        self.assertEqual(code, 200)
        raw = config.LOCAL_CONFIG.read_text(encoding="utf-8")
        self.assertNotIn("sk-should-not-be-stored", raw)

    def test_clear_provider(self):
        code, body = self.pb_web._tools_config_save({"search_provider": ""})
        self.assertEqual(code, 200)
        self.assertEqual(body["web"]["search"]["provider"], "")
        self.assertEqual(config.TOOLS_SEARCH_PROVIDER, "")

    def test_rejects_bad_provider(self):
        code, body = self.pb_web._tools_config_save({"search_provider": "google"})
        self.assertEqual(code, 400)
        self.assertIn("不支持", body["error"])
        data = json.loads(config.LOCAL_CONFIG.read_text(encoding="utf-8"))
        self.assertNotIn("search_provider", data["tools"])

    def test_rejects_bad_key_env(self):
        for bad in ("1ABC", "A-B", "A B"):
            code, body = self.pb_web._tools_config_save(
                {"search_provider": "tavily", "search_key_env": bad})
            self.assertEqual(code, 400)
            self.assertIn("环境变量", body["error"])

    def test_rejects_bad_endpoint(self):
        for bad in ("ftp://x", "https://a b", "not-a-url"):
            code, _ = self.pb_web._tools_config_save(
                {"search_provider": "tavily", "search_endpoint": bad})
            self.assertEqual(code, 400)

    def test_searxng_requires_endpoint(self):
        code, body = self.pb_web._tools_config_save(
            {"search_provider": "searxng", "search_endpoint": ""})
        self.assertEqual(code, 400)
        self.assertIn("searxng", body["error"])
        code, _ = self.pb_web._tools_config_save(
            {"search_provider": "searxng",
             "search_endpoint": "http://127.0.0.1:8888/search"})
        self.assertEqual(code, 200)
        self.assertEqual(config.TOOLS_SEARCH_ENDPOINT, "http://127.0.0.1:8888/search")

    def test_timeout_bounds(self):
        code, body = self.pb_web._tools_config_save(
            {"search_provider": "tavily", "search_timeout": "abc"})
        self.assertEqual(code, 400)
        self.assertIn("超时", body["error"])
        code, _ = self.pb_web._tools_config_save(
            {"search_provider": "tavily", "search_timeout": 0})
        self.assertEqual(code, 200)
        self.assertEqual(config.TOOLS_SEARCH_TIMEOUT, 15)
        code, _ = self.pb_web._tools_config_save(
            {"search_provider": "tavily", "search_timeout": 99999})
        self.assertEqual(code, 200)
        self.assertEqual(config.TOOLS_SEARCH_TIMEOUT, 300)


if __name__ == "__main__":
    unittest.main()
