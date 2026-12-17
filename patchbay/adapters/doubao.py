"""豆包网页版适配器。

通道：CDP + Playwright，操作真实浏览器窗口里的网页。
前提：浏览器已以独立 profile 启动，并开着 doubao.com/chat 且已登录。

实测要点：
- 回车不发送，必须点输入框右侧 36x36 的无 aria-label 按钮。
- 完成判定不能读 document.body，必须锚定 <main>。
"""

import json
import re
import time

from ..adapters.base import Adapter, Turn, error_kind_of, layer_of
from .. import config
from . import extract

CDP = f"http://127.0.0.1:{config.EDGE_CDP_PORT}"
COMPOSER = "div.tiptap.ProseMirror"

NOISE_PREFIXES = (
    "免费", "复制", "重新生成", "分享", "编辑", "点赞", "踩",
    "内容由 AI 生成", "生成", "更多技能", "快速",
)

# 侧栏 / 推荐卡片上的固定文案，整行等于这些就丢掉
NOISE_EXACT = {
    "对话", "项目", "PPT 生成", "帮我写作", "图像生成", "音乐生成",
    "视频生成", "深度思考", "联网搜索", "智能体", "更多", "展开全部",
}

_ZW = dict.fromkeys(map(ord, "\u200b\u200c\u200d\u200e\u200f\ufeff\u00a0"))

# 回显匹配要忽略 Markdown 标记：harness 渲染后的正文会把 ## / ** / ` 等丢掉，
# 直接拿原始提问比对会永远匹配不上（长回答尤其明显）。
_MD_MARKS = re.compile(r"[#*`>_~\[\]()|!\\+-]")


def _norm(s: str) -> str:
    return re.sub(r"\s+", "", (s or "").translate(_ZW))


def _plain(s: str) -> str:
    """去空白、去零宽、去 Markdown 标记，用于“这条提问有没有出现在页面上”的比对。"""
    return _MD_MARKS.sub("", _norm(s))


# 生成态标记必须“真的在显示”才算数：豆包桌面端会把图片占位骨架的
# spinner-root 永久留在 DOM 里（visibility:hidden、在视口外），
# 按选择器直接计数会让 _generating 恒为真——回答已经渲染完也永远
# 进不了稳定窗口，只能空转到超时。
_GEN_MARK_JS = r"""
      const genMark = (root, sel) => [...root.querySelectorAll(sel)].some(e => {
        if (e.closest('[class*="image-frame"], [class*="rich-media"]')) return false;
        const r = e.getBoundingClientRect();
        if (r.width <= 0 || r.height <= 0) return false;
        const s = getComputedStyle(e);
        return !(s.visibility === 'hidden' || s.display === 'none' || s.opacity === '0');
      });
"""

# agent 模式下「正在工作中 / 已处理 … / 继续处理任务中」都算仍在干活；
# 完成后顶部会变成「共用时 …」。注意「继续处理任务」是完成后的按钮，不能当忙碌。
# 正文节点还没出现时，状态条文字不能被当成回答。
_BUSY_JS = r"""
      const recvBusy = (recv) => {
        if (!recv) return false;
        const pre = recv.querySelector('[data-testid="preamble-elapsed"]');
        const preText = pre ? (pre.innerText || '') : '';
        if (/共用时/.test(preText)) return false;
        if (/已处理|正在工作|继续处理任务中|正在生成|思考中|处理中/.test(preText)) {
          return true;
        }
        const noText = !recv.querySelector('[data-testid="message_text_content"]');
        return noText && /正在工作中|已处理|继续处理任务中|正在生成|思考中/.test(recv.innerText || '');
      };
"""


class DoubaoAdapter(Adapter):
    name = "doubao"

    def __init__(self, cdp: str = CDP, timeout: int = 180):
        self.cdp = cdp
        self.default_timeout = timeout
        self._pw = None
        self._browser = None
        self._page = None

    # ---------- 连接 ----------
    def _alive(self, page) -> bool:
        try:
            page.evaluate("() => 1")
            return True
        except Exception:
            return False

    def _open_page(self):
        from .._pw import playwright
        self._pw = playwright()
        self._browser = self._pw.chromium.connect_over_cdp(self.cdp)
        page = None
        cands = []
        for ctx in self._browser.contexts:
            for p in ctx.pages:
                u = p.url or ""
                # 跳过 sharedworker.js 之类的非页面目标
                if ".js" in u or "worker" in u.lower():
                    continue
                if "doubao.com" in u:
                    cands.append(p)
        for p in cands:
            if "/chat" in (p.url or ""):
                page = p
                break
        if page is None and cands:
            page = cands[0]
        if page is None:
            ctx = self._browser.contexts[0]
            page = ctx.new_page()
            page.goto("https://www.doubao.com/chat/", wait_until="load")
        page.set_default_timeout(20000)
        self._page = page
        self._restore_cookies(page)
        return page

    # ---------- 登录态搬运 ----------
    # 豆包的登录 cookie 里有会话级的那种，浏览器一重启就没了；
    # 所以登录成功后把整份 cookie 存下来，下次起浏览器再塞回去。
    # 注意：只在页面确实处于"未登录"时才塞，绝不能往已经登录的页面里灌旧 cookie，会把它踢下线。
    COOKIE_FILE = str(config.RUNTIME_DIR / "doubao-cookies.json")

    def _save_cookies(self, page):
        # 只在"可见窗口"里存：豆包的会话 cookie 会跟具体浏览器实例绑定，
        # 无窗口实例跑一轮后会把文件刷成只对那个实例有效的版本，反而害下次进不去。
        try:
            from .. import _edge
            if _edge.mode() != "visible":
                return
        except Exception:
            pass
        try:
            import json as _json
            data = page.context.cookies(["https://www.doubao.com"])
            with open(self.COOKIE_FILE, "w", encoding="utf-8") as f:
                _json.dump(data, f, ensure_ascii=False)
        except Exception:
            pass

    def _restore_cookies(self, page):
        try:
            import json as _json
            import os as _os
            if not _os.path.exists(self.COOKIE_FILE):
                return
            # 已经登录就别碰，灌旧 cookie 会把当前会话踢掉
            try:
                if not page.evaluate(self.LOGGED_OUT_JS):
                    return
            except Exception:
                return
            with open(self.COOKIE_FILE, encoding="utf-8") as f:
                data = _json.load(f)
            if not data:
                return
            page.context.add_cookies(data)
            page.reload(wait_until="load")
            page.wait_for_timeout(1500)
        except Exception:
            pass

    def _connect(self):
        # 窗口被关过一次的话 _page 就是死的，先验活
        if self._page is not None:
            if self._alive(self._page):
                return self._page
            self._page = None
        try:
            return self._open_page()
        except Exception as first:
            # 端口没了 —— 自动把带调试端口的 Edge 拉起来再连
            try:
                from .._edge import ensure
            except Exception:
                raise
            if not ensure():
                raise RuntimeError(f"连不上豆包（9222 没起来）：{first}")
            self._page = None
            return self._open_page()

    LOGGED_OUT_JS = """() => {
      const els = [...document.querySelectorAll('div,span,a,button')].filter(e => {
        if ((e.innerText || '').trim() !== '登录') return false;
        const r = e.getBoundingClientRect();
        return r.width > 0 && r.height > 0 && r.y < 140 && r.right > innerWidth - 420;
      });
      return els.length;
    }"""

    def ready(self) -> tuple[bool, str]:
        try:
            page = self._connect()
        except Exception as e:
            return False, str(e)
        # 只认路径里的 /login，别把 ?from_login=1 当成登录页
        try:
            import urllib.parse as _up
            if "login" in _up.urlparse(page.url or "").path:
                return False, "未登录"
        except Exception:
            pass
        try:
            page.wait_for_selector(COMPOSER, timeout=20000)
        except Exception:
            return False, "没有找到输入框（页面可能未加载完）"
        try:
            if page.evaluate(self.LOGGED_OUT_JS):
                return False, "未登录（右上角还挂着登录按钮）"
        except Exception:
            pass
        self._save_cookies(page)
        return True, "ok"

    def needs_login(self) -> bool:
        try:
            page = self._connect()
            return bool(page.evaluate(self.LOGGED_OUT_JS))
        except Exception:
            return False

    # ---------- 读 ----------
    # 完成轮询只读“这句提问之后、下一条提问之前”的回答，不再对整页做字符串差。
    LOCATE_REPLY_JS = """(args) => {
      const key = args.key || '';
      const norm = s => (s || '')
        .replace(/[\\u200b\\u200c\\u200d\\u200e\\u200f\\ufeff\\u00a0]/g, '')
        .replace(/\\s+/g, '');
      const plain = s => norm(s).replace(/[#*`>_~\\[\\]()|!\\\\+-]/g, '');
      const main = document.querySelector('main');
      if (!main) return {found: false, gen: false, md: '', replyIds: [], sendCount: 0,
                         streaming: false, thinkText: '', userId: '', anchored: '',
                         done: false, sendIdle: false};""" + _GEN_MARK_JS + _BUSY_JS + """
      const all = [...main.querySelectorAll(
        '[data-testid="send_message"], [data-testid="receive_message"]'
      )];
      all.sort((a, b) => {
        if (a === b) return 0;
        return (a.compareDocumentPosition(b) & Node.DOCUMENT_POSITION_FOLLOWING) ? -1 : 1;
      });
      const sends = all.filter(e => e.getAttribute('data-testid') === 'send_message');
      const sendCount = sends.length;
      // 同一句提问可能发过多次：默认取最后一处（发送时用），
      // 补抓旧回合时用 occurrence 指定第几次，避免把后一条回答当成本轮的。
      const hits = [];
      for (let i = 0; i < all.length; i++) {
        if (all[i].getAttribute('data-testid') !== 'send_message') continue;
        if (plain(all[i].innerText || '').includes(key)) hits.push(i);
      }
      let userIdx = -1;
      if (hits.length) {
        const occ = (args.occurrence === undefined || args.occurrence === null)
          ? hits.length - 1 : args.occurrence;
        if (occ >= 0 && occ < hits.length) userIdx = hits[occ];
      }
      const gen = genMark(main, '[class*="loading-container"], .animate-spin');
      const boxes = [...main.querySelectorAll('[class*="thinking-box-root"]')].filter(e => {
        const r = e.getBoundingClientRect();
        return r.width > 0 && r.height > 0;
      });
      const think = boxes.length ? boxes[boxes.length - 1] : null;
      let thinkText = think ? (think.innerText || '').trim() : '';
      // 发送键回到箭头 = 生成已结束；比任何文案都可靠
      const sendBtn = document.querySelector('[data-testid="chat_input_send_button"]');
      const sendIdle = !!(sendBtn && (sendBtn.innerHTML || '').includes('M4.93934'));
      let anchored = 'send';
      let recvs = [];
      if (userIdx >= 0) {
        for (let i = userIdx + 1; i < all.length; i++) {
          if (all[i].getAttribute('data-testid') === 'send_message') break;
          if (all[i].getAttribute('data-testid') === 'receive_message') recvs.push(all[i]);
        }
      } else {
        // 提问气泡匹配不上（渲染差异 / 虚拟列表）时，用发送前快照之外的新回答兜底
        const before = new Set(args.beforeIds || []);
        recvs = before.size ? all.filter(e => {
          if (e.getAttribute('data-testid') !== 'receive_message') return false;
          const c = e.querySelector('[data-testid="message_content"]') || e;
          const id = c.getAttribute('data-message-id') || e.getAttribute('data-message-id') || '';
          return !!id && !before.has(id);
        }) : [];
        anchored = recvs.length ? 'fresh' : '';
      }
      if (!recvs.length) {
        if (thinkText.length > 1200) thinkText = thinkText.slice(-1200);
        return {found: false, gen, md: '', replyIds: [], sendCount, streaming: false,
                thinkText, userId: '', anchored: '', done: false, sendIdle};
      }
      const replyIds = [];
      const mdParts = [];
      for (const r of recvs) {
        const content = r.querySelector('[data-testid="message_content"]') || r;
        const mid = content.getAttribute('data-message-id') || r.getAttribute('data-message-id') || '';
        if (mid) replyIds.push(mid);
        const texts = [...content.querySelectorAll('[data-testid="message_text_content"]')];
        const targets = texts.length
          ? texts
          : [...content.querySelectorAll('[class*="md-box-root"]')];
        for (const t of targets) {
          if (t.parentElement &&
              t.parentElement.closest('[data-testid="message_text_content"]')) continue;
          const md = window.__pbDomToGfm ? window.__pbDomToGfm(t) : (t.innerText || '');
          if (md && md.trim()) mdParts.push(md.trim());
        }
        if (!targets.length) {
          // 没有正文节点时兜底：先去掉状态条和按钮，避免把「正在工作中」当成回答
          const clone = content.cloneNode(true);
          clone.querySelectorAll(
            '[data-testid="preamble-elapsed"], button, [class*="loading-container"], .animate-spin'
          ).forEach(n => n.remove());
          const md = window.__pbDomToGfm ? window.__pbDomToGfm(clone) : (clone.innerText || '');
          if (md && md.trim()) mdParts.push(md.trim());
        }
        if (!thinkText) {
          const cot = [...r.querySelectorAll(
            '[data-plugin-identifier*="thinking_block"], [class*="cot"]'
          )];
          const b = cot.length ? cot[cot.length - 1] : null;
          if (b) thinkText = (b.innerText || '').trim();
        }
      }
      const lastRecv = recvs[recvs.length - 1];
      const preEl = lastRecv.querySelector('[data-testid="preamble-elapsed"]');
      const preText = preEl ? (preEl.innerText || '') : '';
      const done = /共用时/.test(preText);
      const streaming = !!lastRecv.querySelector(
        '[data-testid="message_text_content"][data-streaming="true"]'
      );
      // agent 模式下思考/执行阶段也会有一小段正文，且主 loading 可能暂时消失；
      // 顶部的「已处理 / 正在工作中」是“仍在干活”的结构化信号（完成后会变「共用时」）。
      // spinner 必须“真的在显示”才算忙：完成后的节点里常留隐藏的骨架屏。
      const working = recvBusy(lastRecv) || genMark(
        lastRecv, '.animate-spin, [class*="loading-container"]'
      ) || streaming;
      if (thinkText.length > 1200) thinkText = thinkText.slice(-1200);
      return {
        found: true,
        gen,
        streaming,
        working,
        done,
        sendIdle,
        anchored,
        md: mdParts.join('\\n\\n'),
        replyIds,
        sendCount,
        thinkText,
        userId: userIdx >= 0 ? (all[userIdx].getAttribute('data-message-id') ||
          (all[userIdx].querySelector('[data-message-id]')
            ? all[userIdx].querySelector('[data-message-id]').getAttribute('data-message-id')
            : '') || '') : '',
      };
    }"""

    ECHO_JS = """(args) => {
      const key = args.key || '';
      const norm = s => (s || '')
        .replace(/[\\u200b\\u200c\\u200d\\u200e\\u200f\\ufeff\\u00a0]/g, '')
        .replace(/\\s+/g, '');
      const plain = s => norm(s).replace(/[#*`>_~\\[\\]()|!\\\\+-]/g, '');
      const sends = [...document.querySelectorAll('[data-testid="send_message"]')];
      const last = sends[sends.length - 1];
      const fresh = sends.length > args.before && last &&
        plain(last.innerText || '').includes(key);
      const main = document.querySelector('main');
      const page = !!(key && main && plain(main.innerText || '').includes(key));
      return {ok: !!fresh, count: sends.length, page};
    }"""

    GENERATING_JS = """() => {
      const m = document.querySelector('main');
      if (!m) return false;""" + _GEN_MARK_JS + _BUSY_JS + """
      // 只看结构化信号：生成期间会挂 loading 容器 / 旋转指示器。
      // 不要在正文里找“正在思考/正在生成”这类词——回复内容本身就可能写到它们，
      // 一旦命中会让适配器永远以为还在生成。
      const recvs = [...m.querySelectorAll('[data-testid="receive_message"]')];
      const last = recvs[recvs.length - 1];
      // agent 模式执行工具时主 loading 会暂时消失，顶部仍显示「已处理 / 正在工作中」
      const busy = recvBusy(last);
      return busy || genMark(m, '[class*="loading-container"], .animate-spin');
    }"""

    # 完成轮询只读“这句提问之后、下一条提问之前”的回答，不再对整页做字符串差。

    def _generating(self, page) -> bool:
        try:
            return bool(page.evaluate(self.GENERATING_JS))
        except Exception:
            return False

    STOP_JS = """() => {
      const main = document.querySelector('main');""" + _GEN_MARK_JS + _BUSY_JS + """
      const recvs = [...document.querySelectorAll('[data-testid="receive_message"]')];
      const last = recvs[recvs.length - 1];
      const working = recvBusy(last);
      const gen = !!(main && (genMark(main, '[class*="loading-container"], .animate-spin') || working));
      if (!gen) return {ok: true, already: true};
      const btn = document.querySelector('[data-testid="chat_input_send_button"]') ||
                  document.querySelector('[class*="send-btn-wrapper"] button');
      if (!btn) return {ok: false, why: 'no_stop_button'};
      const html = btn.innerHTML || '';
      if (html.includes('M4.93934')) {
        // 还是发送箭头：生成已结束或状态没切过来。输入框有草稿时绝不能点。
        const composer = document.querySelector('div.tiptap.ProseMirror');
        const draft = composer ? (composer.innerText || '').trim() : '';
        if (draft) return {ok: false, why: 'still_send_icon'};
      }
      btn.click();
      return {ok: true, clicked: true};
    }"""

    def stop(self, page) -> bool:
        """生成中发送位会变成停止键；点它中断本轮。"""
        if not self._generating(page):
            # 可能刚发出、生成态还没挂上，稍等再看一次
            time.sleep(0.6)
            if not self._generating(page):
                return True
        for _ in range(2):
            try:
                res = page.evaluate(self.STOP_JS)
            except Exception:
                res = {}
            if res.get("already"):
                return True
            if not res.get("ok"):
                break
            # 第一次点击后短等；如果弹出二次确认，紧接着再点一次
            time.sleep(0.8)
            if not self._generating(page):
                return True
        deadline = time.time() + 4
        while time.time() < deadline:
            time.sleep(0.3)
            if not self._generating(page):
                return True
        try:
            page.keyboard.press("Escape")
        except Exception:
            pass
        deadline = time.time() + 2
        while time.time() < deadline:
            time.sleep(0.3)
            if not self._generating(page):
                return True
        return False

    def _interrupted(self, t0, t0_ts, prompt, reason="用户停止") -> Turn:
        # 用户主动停：layer=user、kind=cancelled，不计入熔断（规格 §5.2）
        return Turn(
            id="", agent=self.name, prompt=prompt, output="", status="interrupted",
            started_at=t0, ended_at=time.strftime("%Y-%m-%dT%H:%M:%S"),
            duration_ms=int((time.time() - t0_ts) * 1000),
            raw_ref="", extra={"reason": reason},
            error_kind="cancelled", layer="user",
        )

    # ---------- 发送 ----------
    def _send(self, page, prompt: str):
        try:
            page.bring_to_front()
        except Exception:
            pass
        # 上一轮还在生成时，发送位会变成“停止”，点它只会中断生成。
        for _ in range(60):
            if not self._generating(page):
                break
            time.sleep(0.5)
        if self._generating(page):
            # 不能在生成中硬发：豆包会弹“清空会话”确认，点错会真的清空对话。
            raise RuntimeError("harness_busy: 豆包上一轮还在生成，本次没有发送")
        try:
            page.keyboard.press("Escape")   # 关掉可能残留的模型/技能弹层
        except Exception:
            pass

        # 桌面端刚被拉起时页面还在加载，输入框会晚几秒出现，先等一会儿再判定
        try:
            page.wait_for_selector(COMPOSER, timeout=15000)
        except Exception:
            pass
        composer = page.query_selector(COMPOSER)
        if not composer:
            body = ""
            try:
                body = page.inner_text("body")[:800]
            except Exception:
                pass
            if "电脑版" in body or "前往" in body or "下载" in body:
                raise RuntimeError("该会话仅支持豆包桌面端，请切换到桌面版后重试")
            raise RuntimeError("输入框消失")
        want = _norm(prompt)

        # 右侧 aside（bu-webview）偶尔会盖住输入区，Playwright 的 click 会被
        # 命中检测挡下并等满 20 秒。输入框是 contenteditable，直接 DOM focus
        # 就能接管键盘，不必依赖鼠标命中；click 只作为兜底。
        def focus_composer() -> bool:
            try:
                if composer.evaluate(
                    "e => { e.focus(); return document.activeElement === e"
                    " || e.contains(document.activeElement); }"
                ):
                    return True
            except Exception:
                pass
            try:
                composer.click(timeout=3000)
                return True
            except Exception:
                return False

        # 豆包发完后编辑器偶尔会留草稿；不清掉会把新旧提问粘在一起
        for attempt in range(2):
            focus_composer()
            time.sleep(0.2)
            page.keyboard.press("Control+A")
            page.keyboard.press("Delete")
            time.sleep(0.2)
            page.keyboard.insert_text(prompt)
            got = ""
            for _ in range(6):
                time.sleep(0.1)
                try:
                    got = _norm(composer.inner_text())
                except Exception:
                    got = ""
                if want and want in got:
                    break
            if want and want in got:
                break
        else:
            raise RuntimeError("composer_content_mismatch")

        # 发送后输入框会清空，这是最可靠的“已提交”信号。
        def sent(timeout: float) -> bool:
            end = time.time() + timeout
            while time.time() < end:
                try:
                    cur = _norm(composer.inner_text())
                except Exception:
                    cur = ""
                if not cur or want not in cur:
                    return True
                time.sleep(0.2)
            return False

        # 1) 点发送按钮。每次重新取坐标，避免 React 重渲染后旧句柄失效。
        for _ in range(2):
            try:
                page.wait_for_function("""() => {
                  const b = document.querySelector('[data-testid="chat_input_send_button"]') ||
                            document.querySelector('[class*="send-btn-wrapper"] button');
                  if (!b || b.disabled) return false;
                  const r = b.getBoundingClientRect();
                  return r.width > 0 && r.height > 0;
                }""", timeout=2500, polling=50)
            except Exception:
                pass
            box = page.evaluate("""() => {
              const b = document.querySelector('[data-testid="chat_input_send_button"]') ||
                        document.querySelector('[class*="send-btn-wrapper"] button');
              if (!b || b.disabled) return null;
              const r = b.getBoundingClientRect();
              if (!r.width || !r.height) return null;
              return {x: r.x, y: r.y, w: r.width, h: r.height};
            }""")
            if box and box.get("w"):
                page.mouse.click(box["x"] + box["w"] / 2, box["y"] + box["h"] / 2)
                if sent(1.5):
                    return "button"
            # 2) 回车兜底（豆包桌面端 Enter 发送）
            try:
                focus_composer()
                page.keyboard.press("Control+End")
                page.keyboard.press("Enter")
            except Exception:
                pass
            if sent(1.5):
                return "enter"

        # 3) 最后只认已知的发送按钮，不再按“右上方 28~48px”盲点：
        #    那一带可能是「更多」菜单，点开后会点出清空会话之类的确认弹窗。
        box = page.evaluate("""() => {
          const b = document.querySelector('[data-testid="chat_input_send_button"]') ||
                    document.querySelector('[class*="send-btn-wrapper"] button');
          if (!b || b.disabled) return null;
          const r = b.getBoundingClientRect();
          if (!r.width || !r.height) return null;
          return {x: r.x, y: r.y, w: r.width, h: r.height};
        }""")
        if box:
            page.mouse.click(box["x"] + box["w"] / 2, box["y"] + box["h"] / 2)
            if sent(1.5):
                return "send-btn"
        raise RuntimeError("send_not_registered")

    # ---------- 回答 ----------
    @staticmethod
    def _url_sid(page) -> str:
        m = re.search(r"/chat/(\d+)", page.url or "")
        return m.group(1) if m else ""

    @staticmethod
    def _progress(st: dict, elapsed_ms: int) -> dict:
        think = (st.get("thinkText") or "").strip()
        lines = []
        for line in think.splitlines():
            s = line.strip()
            if not s:
                continue
            if s in ("深度思考", "收起", "展开", "复制", "重新生成"):
                continue
            if len(s) > 80:
                s = s[:80] + "…"
            lines.append(s)
        activity = [x for x in lines if re.search(r"正在|搜索|浏览|阅读|分析|调用|执行|读取|整理", x)]
        if not activity:
            activity = lines[-2:]
        activity = activity[-2:]
        if st.get("streaming"):
            phase, label = "writing", "正在输出"
        elif st.get("gen") and think:
            if re.search(r"搜索|浏览|阅读|检索", think):
                phase, label = "searching", "检索中"
            else:
                phase, label = "thinking", "深度思考中"
        elif st.get("gen"):
            phase, label = "waiting", "准备中"
        else:
            phase, label = "done", "已完成"
        steps = [
            {"text": x, "count": 1, "active": i == len(activity) - 1}
            for i, x in enumerate(activity)
        ]
        return {
            "phase": phase,
            "label": label,
            "step": (activity[-1] if activity else ""),
            "steps": steps,
            "elapsed_ms": elapsed_ms,
            "source": "dom" if (think or st.get("gen") or st.get("streaming")) else "fallback",
            "reply_id": (st.get("replyIds") or [""])[-1] if st.get("replyIds") else "",
        }

    def ask(self, prompt: str, timeout: int = 0, on_progress=None, should_stop=None) -> Turn:
        timeout = timeout or self.default_timeout
        t0 = time.strftime("%Y-%m-%dT%H:%M:%S")
        t0_ts = time.time()
        try:
            page = self._connect()
        except Exception as e:
            # 连不上客户端/页面：transport（规格 §5.2）
            return self._fail(t0, t0_ts, prompt, "error", str(e),
                              error_kind="client_unavailable", layer="transport")

        if should_stop and should_stop():
            return self._interrupted(t0, t0_ts, prompt)

        if self._session_id:
            cur = self._url_sid(page)
            if cur != self._session_id:
                return self._fail(
                    t0, t0_ts, prompt, "error",
                    f"wrong_session: 页面会话 {cur or '未知'} != 绑定 {self._session_id}",
                    error_kind="client_unavailable", layer="transport",
                )

        try:
            extract.ensure(page)
        except Exception as e:
            # 抽取器注入失败：我们没读到，属 capture（规格 §5.2）
            return self._fail(t0, t0_ts, prompt, "error", f"extract_unavailable: {e}",
                              error_kind="extract_failed", layer="capture")

        key = _plain(prompt)[:16]
        try:
            send_before = int(page.evaluate(
                "() => document.querySelectorAll('[data-testid=\"send_message\"]').length"
            ) or 0)
        except Exception:
            send_before = 0
        try:
            before_match_id = str(page.evaluate(
                """(key) => {
                  const norm = s => (s || '')
                    .replace(/[\\u200b\\u200c\\u200d\\u200e\\u200f\\ufeff\\u00a0]/g, '')
                    .replace(/\\s+/g, '');
                  const s = [...document.querySelectorAll('[data-testid="send_message"]')];
                  for (let i = s.length - 1; i >= 0; i--) {
                    if (!norm(s[i].innerText || '').includes(key)) continue;
                    const inner = s[i].querySelector('[data-message-id]');
                    return s[i].getAttribute('data-message-id') ||
                      (inner ? inner.getAttribute('data-message-id') : '') || '';
                  }
                  return '';
                }""",
                key,
            ) or "")
        except Exception:
            before_match_id = ""
        # 发送前记录最近几条回答的 id：提问气泡匹配不上时，靠“新出现的回答”定位
        try:
            before_ids = page.evaluate(
                """() => {
                  const m = document.querySelector('main');
                  if (!m) return [];
                  return [...m.querySelectorAll('[data-testid="receive_message"]')]
                    .slice(-6)
                    .map(r => {
                      const c = r.querySelector('[data-testid="message_content"]') || r;
                      return c.getAttribute('data-message-id') ||
                        r.getAttribute('data-message-id') || '';
                    })
                    .filter(Boolean);
                }"""
            ) or []
        except Exception:
            before_ids = []

        try:
            send_via = self._send(page, prompt)
        except Exception as e:
            # 发送没登记成功时输入框还留着原文，清掉重发一次不会造成重复消息
            if "send_not_registered" not in str(e):
                return self._fail(t0, t0_ts, prompt, "error", str(e),
                                  error_kind="client_unavailable", layer="transport")
            time.sleep(0.8)
            try:
                send_via = self._send(page, prompt)
            except Exception as e2:
                return self._fail(t0, t0_ts, prompt, "error", str(e2),
                                  error_kind="client_unavailable", layer="transport")
        sent_ts = time.time()

        # 发送回显：优先看新出现的 send_message；虚拟列表导致计数不增时，
        # 只在输入框已清空后兜底认整页文本。
        echoed = False
        echo_start = time.time()
        for _ in range(60):
            if should_stop and should_stop():
                ok = self.stop(page)
                return self._interrupted(
                    t0, t0_ts, prompt,
                    "用户停止" if ok else "用户停止（harness 未确认停止）",
                )
            time.sleep(0.5)
            try:
                es = page.evaluate(self.ECHO_JS, {"key": key, "before": send_before})
            except Exception:
                es = {}
            if es.get("ok"):
                echoed = True
                break
            if time.time() - echo_start > 8:
                try:
                    leftover = _norm(page.inner_text(COMPOSER))
                except Exception:
                    leftover = ""
                # 输入框已清空，且页面出现这条提问或已经开始生成：都算发出去了。
                # 桌面端刚重启时列表渲染可能慢于 20 秒，不能据此误报失败。
                if not leftover and (es.get("page") or self._generating(page)):
                    echoed = True
                    break
        if not echoed:
            if page.query_selector("button:has-text('登录')"):
                return self._fail(t0, t0_ts, prompt, "auth", "登录态失效",
                                  error_kind="auth", layer="upstream")
            try:
                leftover = _norm(page.inner_text(COMPOSER))
            except Exception:
                leftover = ""
            # 消息没进会话列表：我们没把话送出去，归 capture（§5.2 判据表未单列此项）
            if leftover and key and key in _plain(leftover):
                return self._fail(t0, t0_ts, prompt, "error", "send_not_registered",
                                  error_kind="extract_failed", layer="capture")
            return self._fail(t0, t0_ts, prompt, "error", "send_not_registered",
                              error_kind="extract_failed", layer="capture")
        echoed_ts = time.time()

        output = ""
        reply_ids = []
        last_cand = ""
        last_change = 0.0
        gen_done_ts = 0.0
        last_st = {}
        st2 = {}
        deadline = time.time() + timeout
        stable_window = 2.5
        while time.time() < deadline:
            if should_stop and should_stop():
                ok = self.stop(page)
                return self._interrupted(
                    t0, t0_ts, prompt,
                    "用户停止" if ok else "用户停止（harness 未确认停止）",
                )
            time.sleep(0.5)
            try:
                st = page.evaluate(self.LOCATE_REPLY_JS,
                                   {"key": key, "beforeIds": before_ids})
            except Exception as e:
                return self._fail(t0, t0_ts, prompt, "error", f"locate_failed: {e}",
                                  error_kind="extract_failed", layer="capture")
            last_st = st
            if on_progress:
                try:
                    on_progress(self._progress(st, int((time.time() - t0_ts) * 1000)))
                except Exception:
                    pass
            now = time.time()
            # 新提问必须已经进入 DOM，否则可能抓到上一条回答。
            # 有 message-id 时按身份判断；没有 id 时才退回计数。
            # anchored=fresh 表示提问气泡没匹配上，但出现了发送前不存在的回答。
            anchored = st.get("anchored") or ""
            uid = str(st.get("userId") or "")
            if anchored != "fresh":
                if uid and before_match_id and uid == before_match_id:
                    last_cand = ""
                    last_change = now
                    continue
                if not uid and (st.get("sendCount") or 0) <= send_before:
                    last_cand = ""
                    last_change = now
                    continue
            # 完成信号优先：出现「共用时」就不该再当“还在生成”
            busy = bool(st.get("gen") or st.get("streaming")
                        or (st.get("working") and not st.get("done")))
            if busy or not st.get("found"):
                last_cand = ""
                last_change = now
                continue
            if not gen_done_ts:
                gen_done_ts = now
            cand = self._clean_gfm(st.get("md") or "")
            if not cand:
                last_cand = ""
                last_change = now
                continue
            if cand != last_cand:
                last_cand = cand
                last_change = now
                continue
            if now - last_change < stable_window:
                continue
            # 稳定窗口到了，再等 1 秒确认没有迟到的续写
            if should_stop and should_stop():
                ok = self.stop(page)
                return self._interrupted(
                    t0, t0_ts, prompt,
                    "用户停止" if ok else "用户停止（harness 未确认停止）",
                )
            time.sleep(1.0)
            st2 = page.evaluate(self.LOCATE_REPLY_JS,
                                {"key": key, "beforeIds": before_ids})
            busy2 = bool(st2.get("gen") or st2.get("streaming")
                         or (st2.get("working") and not st2.get("done")))
            if busy2:
                last_cand = ""
                last_change = time.time()
                continue
            cand2 = self._clean_gfm(st2.get("md") or "")
            if cand2 == cand:
                output = cand2
                reply_ids = st2.get("replyIds") or []
                break
            last_cand = cand2
            last_change = time.time()
        done_ts = time.time()

        if not output:
            # 兜底：循环里没匹配上，但页面上可能已经答完了
            try:
                out2 = self.fetch(prompt, wait=2.0)
            except Exception:
                out2 = ""
            if out2:
                output = out2
                reply_ids = []
        if not output:
            turn = self._fail(t0, t0_ts, prompt, "timeout", "没有抓到新增文本",
                              error_kind="timeout", layer="capture")
            turn.extra["capture_diag"] = {
                "found": bool(last_st.get("found")),
                "anchored": last_st.get("anchored") or "",
                "gen": bool(last_st.get("gen")),
                "streaming": bool(last_st.get("streaming")),
                "working": bool(last_st.get("working")),
                "done": bool(last_st.get("done")),
                "send_idle": bool(last_st.get("sendIdle")),
                "md_len": len(last_st.get("md") or ""),
                "send_count": last_st.get("sendCount") or 0,
            }
            return turn
        if self._session_id:
            cur = self._url_sid(page)
            if cur != self._session_id:
                return self._fail(
                    t0, t0_ts, prompt, "error",
                    f"wrong_session: 回答期间会话变成 {cur or '未知'}",
                    error_kind="client_unavailable", layer="transport",
                )
        self._save_cookies(page)   # 会话 cookie 会轮换，每轮成功就刷一次
        base = gen_done_ts or done_ts
        return Turn(
            id="", agent=self.name, prompt=prompt, output=output, status="ok",
            started_at=t0, ended_at=time.strftime("%Y-%m-%dT%H:%M:%S"),
            duration_ms=int((time.time() - t0_ts) * 1000),
            raw_ref="", extra={
                "len": len(output),
                "send_via": send_via or "",
                "send_ms": int((sent_ts - t0_ts) * 1000),
                "echo_ms": int((echoed_ts - sent_ts) * 1000),
                "model_ms": int((base - echoed_ts) * 1000),
                "settle_ms": int((done_ts - base) * 1000),
                "capture": {
                    "v": 2,
                    "src": "doubao",
                    "session_id": self._session_id,
                    "page_url": page.url,
                    "reply_ids": reply_ids,
                    "send_before": send_before,
                    "send_after": st2.get("sendCount", 0),
                    "md_len": len(output),
                    "has_table": extract.has_table(output),
                    "has_code": extract.has_code(output),
                },
            },
        )

    def fetch(self, prompt: str, prior_prompts=None, wait: float = 8.0) -> str:
        """只读补抓：按提问从页面上找回已有的回答，不发消息、不切会话。

        用于回合已经落盘成 timeout、但回答其实还留在页面上的情况。
        同一句提问发过多次时，用 prior_prompts 里同前缀的条数定位第几次。
        找不到、仍在生成、或页面已不在绑定会话时返回空串。
        """
        try:
            page = self._connect()
        except Exception:
            return ""
        sid = getattr(self, "_session_id", "")
        if sid:
            try:
                if self._url_sid(page) != sid:
                    return ""
            except Exception:
                return ""
        try:
            extract.ensure(page)
        except Exception:
            return ""
        prior = list(prior_prompts or [])
        deadline = time.time() + max(0.0, wait)
        last = ""
        last_change = 0.0
        while True:
            got = ""
            # 长提问开头若带代码块，页面渲染会插入额外文字；16 字匹配不上就退短前缀。
            for n in (16, 12, 8):
                key = _plain(prompt)[:n]
                if not key:
                    continue
                occ = sum(1 for p in prior if _plain(p)[:n] == key)
                try:
                    st = page.evaluate(self.LOCATE_REPLY_JS,
                                       {"key": key, "occurrence": occ})
                except Exception:
                    return ""
                if not st.get("found"):
                    continue
                if (st.get("gen") or st.get("streaming")
                        or (st.get("working") and not st.get("done"))):
                    break       # 还在生成，等下一轮
                md = self._clean_gfm(st.get("md") or "")
                if md:
                    got = md
                    break
            if got:
                # 稳定 1 秒再收，防止生成尾段漏字
                if got != last:
                    last = got
                    last_change = time.time()
                elif time.time() - last_change >= 1.0:
                    return got
            else:
                last = ""
            if time.time() >= deadline:
                return ""
            time.sleep(0.5)

    @staticmethod
    def _clean_gfm(text: str) -> str:
        """只清 UI 壳文字，保留 GFM 结构与空行。"""
        if not text:
            return ""
        s = text.replace("\r\n", "\n").replace("\r", "\n").strip("\n")
        lines = s.split("\n")
        while lines and not lines[0].strip():
            lines.pop(0)
        if lines and re.fullmatch(r"(今天|昨天)?\s*\d{1,2}:\d{2}", lines[0].strip()):
            lines.pop(0)
        out = []
        in_fence = False
        for line in lines:
            t = line.strip()
            if t.startswith("```") or t.startswith("~~~"):
                in_fence = not in_fence
                out.append(line)
                continue
            if in_fence:
                out.append(line)
                continue
            if not t:
                out.append("")
                continue
            if t.startswith("|"):
                out.append(line)
                continue
            if t.startswith("AI 生成可能有误") or t.startswith("内容由 AI 生成"):
                continue
            if re.fullmatch(r"(已处理|共用时|用时)\s*\d+\s*(?:m|分|分钟)?\s*\d*\s*(?:s|秒)?", t):
                continue
            if re.fullmatch(r"消耗\s*[\d.]+", t):
                continue
            if re.fullmatch(r"正在思考.*|正在生成.*|停止生成.*|思考中.*"
                            r"|正在工作中|继续处理任务中|处理中|生成中", t):
                continue
            if re.fullmatch(r"(豆包\s*)?[0-9.]+ ?(Pro|Lite|Max|Ultra|高|中|低)+", t):
                continue
            if t.startswith("搜索 ") and "关键词" in t:
                continue
            if re.fullmatch(r"参考 \d+ 篇资料", t):
                continue
            if t in NOISE_EXACT:
                continue
            if len(t) <= 24 and re.fullmatch(r"(用一句话|你能|你是如何|为什么|如何|怎么)[^。！]{0,20}[？?]", t):
                continue
            if any(t.startswith(p) for p in NOISE_PREFIXES) and len(t) <= 12:
                continue
            out.append(line)
        while out and not out[0].strip():
            out.pop(0)
        while out and not out[-1].strip():
            out.pop()
        return re.sub(r"\n{3,}", "\n\n", "\n".join(out)).strip()

    def _fail(self, t0, t0_ts, prompt, status, reason,
              error_kind: str = "", layer: str = "") -> Turn:
        return Turn(
            id="", agent=self.name, prompt=prompt, output="", status=status,
            started_at=t0, ended_at=time.strftime("%Y-%m-%dT%H:%M:%S"),
            duration_ms=int((time.time() - t0_ts) * 1000),
            raw_ref="", extra={"reason": reason},
            error_kind=error_kind or error_kind_of(status, reason),
            layer=layer or layer_of(status, reason),
        )

    # ---------- 模型 ----------
    # 豆包页面有近 200 个 button，逐个 inner_text/bounding_box 要几秒一次；
    # 一次 evaluate 里把文本和位置全量筛完，只把命中的那个句柄取回来。
    # 新版权豆包给模型按钮挂了稳定 testid；模型名文本不再固定前缀（MiMo 等新模型），
    # 旧正则只作兜底，不能再作为唯一判据。
    MODEL_BUTTON_SELECTOR = '[data-testid="chat_input_action_model"]'

    MODEL_BUTTON_JS = """() => {
      const h = innerHeight || 800;
      const re = /^(自动|豆包\\s|DeepSeek|Qwen|Kimi|GLM|MiMo)/;
      const out = [];
      const bs = document.querySelectorAll('button');
      for (let i = 0; i < bs.length; i++) {
        const b = bs[i];
        const t = (b.innerText || '').trim();
        if (!t) continue;
        const r = b.getBoundingClientRect();
        if (!r.width || !r.height) continue;
        if (r.width < 40 || r.width > 280 || r.height < 20 || r.height > 52) continue;
        if (r.y < h * 0.45) continue;
        if (!re.test(t)) continue;
        if (t.includes('发送') || t.includes('停止')) continue;
        out.push(i);
      }
      return out;
    }"""

    @classmethod
    def _model_button(cls, page):
        # 优先 testid：豆包升级后模型名可能是 MiMo 等任意前缀，文本正则不可靠
        try:
            el = page.query_selector(cls.MODEL_BUTTON_SELECTOR)
        except Exception:
            el = None
        if el:
            try:
                box = el.bounding_box()
            except Exception:
                box = None
            if box and box.get("width") and box.get("height"):
                return el
        try:
            idxs = page.evaluate(cls.MODEL_BUTTON_JS) or []
        except Exception:
            return None
        for i in reversed(idxs):
            try:
                h = page.evaluate_handle(
                    "(i) => document.querySelectorAll('button')[i] || null", i)
                el = h.as_element() if h else None
            except Exception:
                continue
            if el:
                return el
        return None

    @staticmethod
    def _menu_model_name(item) -> str:
        # 新版菜单：模型名在 div.min-w-0.overflow-hidden，span.shrink-0 已改成价格角标
        try:
            return item.evaluate(
                """el => {
                  const box = el.querySelector('div.min-w-0.overflow-hidden');
                  if (box) {
                    const t = (box.innerText || '').trim().split('\\n')[0].trim();
                    if (t) return t;
                  }
                  const lines = (el.innerText || '').split('\\n')
                    .map(s => s.trim()).filter(Boolean);
                  return lines[0] || '';
                }"""
            ) or ""
        except Exception:
            return ""

    def current_model(self) -> str:
        page = self._connect()
        btn = self._model_button(page)
        if not btn:
            return ""
        text = (btn.inner_text() or "").strip()
        return text.splitlines()[0].strip() if text else ""

    def _ensure_model_page(self) -> bool:
        """首页没有模型选择器：先回到已绑定的会话，再退到最近一个对话。"""
        page = self._connect()
        if self._model_button(page):
            return True
        # 绑定过的会话优先：侧栏第一个链接可能正好是另一条对话，
        # 拿它来“随便进一个会话”会把客户端带离目标会话。
        sid = str(getattr(self, "_session_id", "") or "").strip()
        if not sid:
            try:
                sid = page.evaluate("""() => {
                  for (const a of document.querySelectorAll('a[href*="/chat/"]')) {
                    const m = (a.getAttribute('href') || '').match(/\\/chat\\/(\\d+)/);
                    if (m) return m[1];
                  }
                  return '';
                }""")
            except Exception:
                sid = ""
        if not sid:
            return False
        try:
            self.open_session(sid)
        except Exception:
            return False
        page = self._connect()
        for _ in range(16):
            if self._model_button(page):
                return True
            time.sleep(0.5)
        return False

    def models(self):
        page = self._connect()
        btn = self._model_button(page)
        if not btn and self._ensure_model_page():
            page = self._connect()
            btn = self._model_button(page)
            if btn:
                page.wait_for_timeout(700)
        if not btn:
            raise RuntimeError("豆包当前不在对话里，请先在左侧选一个会话")
        out = []
        try:
            for _ in range(2):
                btn.click()
                page.wait_for_timeout(700)
                out = []
                for item in page.query_selector_all('[role="menuitem"]'):
                    text = (item.inner_text() or "").strip()
                    if not text or text == "更多模型" or text.startswith("推理强度"):
                        continue
                    name = self._menu_model_name(item)
                    if name and name not in out:
                        out.append(name)
                if out:
                    break
                try:
                    page.keyboard.press("Escape")
                except Exception:
                    pass
                page.wait_for_timeout(200)
                btn = self._model_button(page)
                if not btn:
                    break
            if not out:
                raise RuntimeError("模型菜单没有打开，请重试")
            return out
        finally:
            # 无论读取是否成功，都把 harness 的菜单收起来，避免残留
            try:
                page.keyboard.press("Escape")
                page.wait_for_timeout(150)
                visible = page.evaluate("""() => {
                  const m = document.querySelector('[role="menuitem"]');
                  if (!m) return false;
                  const r = m.getBoundingClientRect();
                  return r.width > 0 && r.height > 0;
                }""")
                if visible:
                    btn2 = self._model_button(page)
                    if btn2:
                        btn2.click()
            except Exception:
                pass

    def set_model(self, name: str) -> str:
        page = self._connect()
        btn = self._model_button(page)
        if not btn and self._ensure_model_page():
            page = self._connect()
            btn = self._model_button(page)
        if not btn:
            raise RuntimeError("豆包当前不在对话里，请先在左侧选一个会话")
        if self.current_model() == name:
            return name
        btn.click()
        page.wait_for_timeout(600)
        target = None
        for item in page.query_selector_all('[role="menuitem"]'):
            if self._menu_model_name(item) == name:
                target = item
                break
        if target is None:
            try:
                page.keyboard.press("Escape")
            except Exception:
                pass
            raise RuntimeError(f"菜单里没有模型：{name}")
        target.click()
        page.wait_for_timeout(1000)
        cur = self.current_model()
        if name not in cur:
            try:
                page.keyboard.press("Escape")
            except Exception:
                pass
            raise RuntimeError(f"切换后显示的是：{cur or '空'}")
        return cur

    # ---------- 会话列表 / 切换 ----------
    SESSIONS_JS = """() => {
      const out = [];
      for (const a of document.querySelectorAll('a[href*="/chat/"]')) {
        const href = a.getAttribute('href') || '';
        const m = href.match(/\\/chat\\/(\\d+)\\/?$/);
        if (!m) continue;
        const t = (a.innerText || '').trim().replace(/\\n+/g, ' ').slice(0, 60);
        out.push({id: m[1], title: t || '（无标题）'});
      }
      return out;
    }"""

    def sessions(self):
        page = self._connect()
        try:
            page.wait_for_selector('a[href*="/chat/"]', timeout=15000)
        except Exception:
            pass
        rows = page.evaluate(self.SESSIONS_JS) or []
        seen, out = set(), []
        for r in rows:
            if r["id"] in seen:
                continue
            seen.add(r["id"])
            out.append(r)
        return out

    def current_session(self):
        page = self._connect()
        # 只认路径里的 /chat/<id>：url 末尾可能带 query/斜杠，按整段取会把
        # 正确的会话 id 判成空，进而触发误报“切换失败”。
        m = re.search(r"/chat/(\d+)", page.url or "")
        return m.group(1) if m else ""

    def open_session(self, sid):
        page = self._connect()
        page.goto(f"https://www.doubao.com/chat/{sid}", wait_until="load")
        page.wait_for_timeout(1500)
        if not page.query_selector(COMPOSER):
            raise RuntimeError("切换会话后没有找到输入框")
        return True

    def close(self):
        try:
            if self._pw:
                self._pw.stop()
        except Exception:
            pass
