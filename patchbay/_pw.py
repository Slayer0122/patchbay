"""每线程各自的 Playwright 实例。

Playwright 的 sync API 有线程亲和：一个实例只能在创建它的线程里用，
跨线程复用 page 会报 `cannot switch to a different thread`。
因此按线程持有，lane 常驻线程各自起一份，互不共享。
"""

import threading

_local = threading.local()


def playwright():
    pw = getattr(_local, "pw", None)
    if pw is None:
        from playwright.sync_api import sync_playwright
        pw = sync_playwright().start()
        _local.pw = pw
    return pw
