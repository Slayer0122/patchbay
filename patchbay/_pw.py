"""全进程共享的 Playwright 实例。

Playwright 的 sync API 在同一个线程里只能启动一次，两个适配器各自
sync_playwright().start() 会互斥报错，因此统一从这里取。
"""

_pw = None


def playwright():
    global _pw
    if _pw is None:
        from playwright.sync_api import sync_playwright
        _pw = sync_playwright().start()
    return _pw
