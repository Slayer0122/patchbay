"""豆包桌面版适配器：直接操作客户端窗口（CDP 9224）。

和网页版共用同一套 DOM（都是同一个前端），差别只有三处：
- 页面 URL 是 `doubao://doubao-chat/chat/<id>`，不是 https://www.doubao.com/chat/<id>
- 没有"登录页"概念，登录态存在客户端里，不存在会话级 cookie 被踢的问题
- 切会话靠点左边列表那一行，不靠 goto（自定义 scheme 让 Playwright 跳更稳的路径是点击）

前提：豆包是用带 `--remote-debugging-port=9224` 的方式启动的
（桌面「豆包-带调试」快捷方式，或由 Patchbay 自己拉起）。
"""

import re
import time

from .doubao import DoubaoAdapter, COMPOSER
from .. import config

CDP_DESK = f"http://127.0.0.1:{config.DOUBAO_CDP_PORT}"
PAGE_MARK = "doubao-chat"
CHAT_URL = "doubao://doubao-chat/chat/{sid}"
_SID_RE = re.compile(r"/chat/([0-9A-Za-z_-]+)")


class DoubaoDeskAdapter(DoubaoAdapter):
    name = "doubao"

    def __init__(self, timeout: int = 180):
        super().__init__(cdp=CDP_DESK, timeout=timeout)
        self._session_id = ""

    # ---------- 连接 ----------
    def _connect(self):
        """只连桌面端。网页版的 _connect 会拉起 9222，这里必须覆盖掉。"""
        if self._page is not None:
            try:
                if self._alive(self._page):
                    return self._page
            except Exception:
                pass
            self._page = None
        try:
            page = self._open_page()
        except Exception as first:
            from .. import _desk
            try:
                ok, why = _desk.ensure(wait=60)
            except Exception as exc:
                ok, why = False, str(exc)
            if not ok:
                raise RuntimeError(f"豆包桌面端不可用：{why}（{first}）")
            self._browser = None
            self._pw = None
            self._page = None
            page = self._open_page()
        # 桌面端重启后会停在空白页：回到上次绑定的会话再说话。
        # 只在“页面还没有任何会话”时回绑——用户手动切走的会话必须尊重，
        # 不能因为一次重连就把人拉回旧会话（发送前的绑定校验在 _ask_now 里）。
        sid = str(self._session_id or "").strip()
        if sid and not self._url_sid(page):
            self._navigate(page, sid)
        # 刚重启的客户端可能还在加载，输入框没出来前不要发
        if not self._wait_composer(page):
            raise RuntimeError("豆包页面没有加载出输入框")
        return self._page or page

    def _open_page(self):
        from .._pw import playwright
        self._pw = playwright()
        self._browser = self._pw.chromium.connect_over_cdp(self.cdp)
        page = None
        for ctx in self._browser.contexts:
            for p in ctx.pages:
                u = p.url or ""
                if PAGE_MARK in u:
                    page = p
                    break
            if page:
                break
        if page is None:
            raise RuntimeError(
                "没找到豆包桌面窗口（需要用带调试端口的快捷方式启动豆包）"
            )
        page.set_default_timeout(20000)
        self._page = page
        return page

    # 桌面版不用搬 cookie
    def _save_cookies(self, page):
        return

    def _restore_cookies(self, page):
        return

    # ---------- 切会话 ----------
    @staticmethod
    def _url_sid_from(url: str) -> str:
        m = _SID_RE.search(url or "")
        return m.group(1) if m else ""

    @classmethod
    def _url_sid(cls, page) -> str:
        try:
            return cls._url_sid_from(page.url or "")
        except Exception:
            return ""

    @classmethod
    def _find_link(cls, page, sid: str):
        """按 href 里的会话 id 精确匹配，避免 sid 是另一个 id 的前缀时点错行。"""
        try:
            links = page.query_selector_all('a[href*="/chat/"]')
        except Exception:
            return None
        for a in links:
            try:
                if cls._url_sid_from(a.get_attribute("href") or "") == sid:
                    return a
            except Exception:
                continue
        return None

    @staticmethod
    def _wait_composer(page, tries: int = 40) -> bool:
        """桌面版切会话/重启后输入框是懒加载的，固定等 1.5 秒会误判。"""
        for _ in range(tries):
            if page.query_selector(COMPOSER):
                return True
            page.wait_for_timeout(400)
        return False

    def open_session(self, sid):
        sid = str(sid)
        self._session_id = sid
        page = self._connect()
        return self._navigate(page, sid)

    def _navigate(self, page, sid):
        sid = str(sid)
        if self._url_sid(page) == sid:
            return True
        link = self._find_link(page, sid)
        if link:
            try:
                link.scroll_into_view_if_needed(timeout=4000)
            except Exception:
                pass
            try:
                link.click()
            except Exception:
                # 被浮层挡住/超时也继续走 goto 兜底，不能因此放弃切换
                pass
            for _ in range(20):
                time.sleep(0.5)
                if self._url_sid(page) == sid:
                    break
            if self._url_sid(page) == sid and self._wait_composer(page):
                return True
        # 兜底：直接跳自定义 scheme
        try:
            page.goto(CHAT_URL.format(sid=sid), wait_until="load")
            page.wait_for_timeout(1500)
        except Exception as e:
            raise RuntimeError(f"切换会话失败：{e}")
        # goto 可能被客户端重定向回首页/上次会话：必须核对落点，
        # 否则调用方会以为切成功，消息却发在别的会话里。
        cur = self._url_sid(page)
        if cur != sid:
            raise RuntimeError(
                f"切换会话失败：当前停留在 {cur or '未知'}，不是 {sid}")
        if not self._wait_composer(page):
            raise RuntimeError("切换会话后没有找到输入框")
        return True
