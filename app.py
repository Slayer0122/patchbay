"""Patchbay 桌面壳：原生窗口 + 托盘常驻 + 单实例。

python app.py            启动（已有实例就只唤出窗口）
点托盘「退出」才真正停服务。
"""
import ctypes
import os
import sys
import threading
import time
import urllib.request

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))

MUTEX = "PatchbayDesktopSingleInstance"

from patchbay import config  # noqa: E402

ICON_PATH = str(config.RUNTIME_DIR / "pb.ico")
LOGFILE = str(config.RUNTIME_DIR / "app.log")
SHOW_FLAG = str(config.RUNTIME_DIR / "show.flag")
STATE = {"tray": None}


def log(msg):
    try:
        os.makedirs(os.path.dirname(LOGFILE), exist_ok=True)
        with open(LOGFILE, "a", encoding="utf-8") as f:
            f.write(f"{time.strftime('%Y-%m-%d %H:%M:%S')} {msg}\n")
    except Exception:
        pass


def make_icon():
    """画个跳线盘图标：黑底 + 两排插孔，下面一排亮一个。"""
    from PIL import Image, ImageDraw
    os.makedirs(os.path.dirname(ICON_PATH), exist_ok=True)
    img = Image.new("RGB", (64, 64), (22, 24, 28))
    d = ImageDraw.Draw(img)
    d.rounded_rectangle([4, 8, 60, 56], radius=6, fill=(34, 38, 45), outline=(70, 78, 90))
    for row, y in enumerate((22, 42)):
        for i in range(4):
            x = 12 + i * 13
            lit = (row == 1 and i == 2)
            d.ellipse([x - 5, y - 5, x + 5, y + 5],
                      fill=(255, 196, 80) if lit else (14, 16, 20),
                      outline=(120, 130, 145))
    img.save(ICON_PATH, sizes=[(16, 16), (32, 32), (48, 48), (64, 64)])
    return img


def already_running():
    kernel32 = ctypes.windll.kernel32
    handle = kernel32.CreateMutexW(None, False, MUTEX)
    return kernel32.GetLastError() == 183, handle   # ERROR_ALREADY_EXISTS


class ZoomApi:
    """页面里的 Ctrl+滚轮缩放通过这里落到 WebView2 原生缩放上。"""
    def __init__(self):
        self._window = None   # 下划线私有：pywebview 暴露 API 时不会递归展开原生窗口对象

    def set_zoom(self, factor):
        try:
            f = float(factor)
        except Exception:
            return {"ok": False, "error": "bad factor"}
        f = max(0.8, min(1.5, f))
        win = self._window
        if win is None or getattr(win, "native", None) is None:
            return {"ok": False, "error": "window not ready"}

        def apply():
            win.native.webview.ZoomFactor = f

        try:
            from System import Func, Type
            win.native.Invoke(Func[Type](apply))
            return {"ok": True, "factor": f}
        except Exception as e:
            try:
                win.native.webview.ZoomFactor = f
                return {"ok": True, "factor": f}
            except Exception:
                return {"ok": False, "error": str(e)}


def main():
    dup, _h = already_running()

    import pb_web

    srv = None
    if not dup:
        srv = pb_web.start_server()
        time.sleep(0.5)
    else:
        # 已有实例：留个手势文件，让它把窗口亮出来
        try:
            with open(SHOW_FLAG, "w", encoding="utf-8") as f:
                f.write(str(time.time()))
            log("已有实例，已发送唤出信号")
        except Exception as e:
            log(f"唤出失败: {e}")
        return

    import webview

    zoom_api = ZoomApi()
    window = webview.create_window(
        "Patchbay 跳线盘", f"http://127.0.0.1:{pb_web.PORT}",
        width=1200, height=900, min_size=(900, 560),
        text_select=True,
        js_api=zoom_api,
    )
    zoom_api._window = window

    icon_img = make_icon()

    def do_show(_=None):
        try:
            window.show()
        except Exception:
            pass

    def do_quit(_=None):
        if STATE["tray"]:
            try:
                STATE["tray"].stop()
            except Exception:
                pass
        if srv:
            try:
                srv.shutdown()
            except Exception:
                pass
        try:
            pb_web.gateway.stop()
        except Exception:
            pass
        os._exit(0)

    def tray_thread():
        try:
            import pystray
            STATE["tray"] = pystray.Icon(
                "patchbay", icon_img, "Patchbay",
                menu=pystray.Menu(
                    pystray.MenuItem("显示界面", do_show, default=True),
                    pystray.MenuItem("退出", do_quit),
                ),
            )
            log("tray: 启动")
            STATE["tray"].run()
            log("tray: 结束")
        except Exception as e:
            log(f"tray 失败: {e}")

    def on_closing():
        # 关窗口 = 收进托盘，进程不退
        try:
            window.hide()
        except Exception:
            pass
        return False

    window.events.closing += on_closing

    # ---------- 鼠标侧键：默认走页面内监听（web/index.html），不装系统钩子 ----------
    # 全局 WH_MOUSE_LL 钩子会让全系统鼠标输入排队等回调，回调里一阻塞鼠标就整机卡死，
    # 这个坑踩过一次，永久默认关闭；只在调试时用 PB_ALLOW_HOOK=1 打开。
    def hook_thread():
        import ctypes
        import queue
        from ctypes import wintypes

        user32 = ctypes.windll.user32
        WH_MOUSE_LL = 14
        WM_XBUTTONUP = 0x020C
        XBUTTON1 = 0x0001
        q = queue.Queue(maxsize=4)

        class MSLLHOOKSTRUCT(ctypes.Structure):
            _fields_ = [("pt", wintypes.POINT), ("mouseData", wintypes.DWORD),
                        ("flags", wintypes.DWORD), ("time", wintypes.DWORD),
                        ("dwExtraInfo", ctypes.c_ulong)]

        HOOKPROC = ctypes.WINFUNCTYPE(ctypes.c_int, ctypes.c_int, wintypes.WPARAM, wintypes.LPARAM)
        test_mode = os.environ.get("PB_HOOK_TEST") == "1"

        def on_mouse(nCode, wParam, lParam):
            if nCode == 0 and wParam == WM_XBUTTONUP:
                try:
                    info = ctypes.cast(lParam, ctypes.POINTER(MSLLHOOKSTRUCT)).contents
                    if ((info.mouseData >> 16) & 0xFFFF) == XBUTTON1:
                        fg = user32.GetForegroundWindow()
                        pid = wintypes.DWORD(0)
                        user32.GetWindowThreadProcessId(fg, ctypes.byref(pid))
                        if pid.value == os.getpid() or test_mode:
                            try:
                                q.put_nowait(True)      # 只入队，立刻返回
                            except Exception:
                                pass
                            return 1                 # 吞掉，别触发"后退"
                except Exception:
                    pass
            return user32.CallNextHookExW(None, nCode, wParam, lParam)

        def hook_worker():
            while True:
                q.get()
                try:
                    if test_mode:
                        window.evaluate_js("document.getElementById('inter').value='侧键OK'")
                        val = window.evaluate_js("document.getElementById('inter').value")
                        log(f"干跑回读输入框: {val!r}")
                    else:
                        window.evaluate_js("document.getElementById('next').click()")
                        log("侧键 → 下一轮")
                except Exception as e:
                    log(f"侧键动作失败: {e}")

        proc = HOOKPROC(on_mouse)
        STATE["hook_proc"] = proc          # 保持引用，否则回调被回收
        hook = user32.SetWindowsHookExW(WH_MOUSE_LL, proc, None, 0)
        STATE["hook"] = hook
        log(f"鼠标侧键监听: {'ok' if hook else '失败'}")
        threading.Thread(target=hook_worker, daemon=True).start()
        msg = wintypes.MSG()               # 低级钩子要靠消息泵才回调
        while user32.GetMessageW(ctypes.byref(msg), None, 0, 0):
            user32.TranslateMessage(ctypes.byref(msg))
            user32.DispatchMessageW(ctypes.byref(msg))

    if os.environ.get("PB_ALLOW_HOOK") != "1":
        log("鼠标侧键：走页面内监听（已跳过系统钩子）")
    else:
        threading.Thread(target=hook_thread, daemon=True).start()

    def flag_watcher():
        last = 0.0
        try:
            last = os.path.getmtime(SHOW_FLAG)
        except OSError:
            pass
        while True:
            time.sleep(1.5)
            try:
                m = os.path.getmtime(SHOW_FLAG)
            except OSError:
                continue
            if m > last:
                last = m
                do_show()

    threading.Thread(target=flag_watcher, daemon=True).start()

    threading.Thread(target=tray_thread, daemon=True).start()
    webview.start()      # 阻塞，UI 线程

    do_quit()            # 真被关掉了就走这里


if __name__ == "__main__":
    main()
