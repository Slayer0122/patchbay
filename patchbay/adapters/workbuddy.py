"""WorkBuddy 桌面端适配器（CDP 版）。

通道：WorkBuddy 是 Electron 应用，启动时带 --remote-debugging-port=9223，
      就能像豆包一样用 Playwright 直接操作渲染进程里的 DOM。
      不移动系统鼠标、不注入系统键盘，也不依赖窗口尺寸。

启动方式：
    WorkBuddy.exe --remote-debugging-port=9223
    （路径用 PB_WORKBUDDY_EXE 或 patchbay.local.json 配置）

实测要点：
- 输入框是唯一的 div[contenteditable='true']（class 形如 _editable_xxx）。
- 发送按钮是 button[aria-label='发送']，空内容时 disabled。
- 发出去以页面上出现这句提问为准（echo）。
- 完成判定：新回答帧内出现 .conversation-finished-footer，且不再带
  processing / streaming 标记。data-status 在生成过程中也会写成 complete，
  不能单独信；文本“稳定 1 秒”也可能只是中间思考段，不能当完成。
"""

import re
import time

from ..adapters.base import Adapter, Turn, error_kind_of, layer_of
from .. import config
from . import extract

CDP = f"http://127.0.0.1:{config.WORKBUDDY_CDP_PORT}"
COMPOSER = "div[contenteditable='true']"
SEND = "button[aria-label='发送']"


# 零宽字符：WorkBuddy 的编辑器会插入 U+FEFF，直接比对会失配
_ZW = dict.fromkeys(map(ord, "\u200b\u200c\u200d\u200e\u200f\ufeff\u00a0"))

# 回显匹配忽略 Markdown 标记：渲染后的正文会丢掉 ## / ** / ` 等
_MD_MARKS = re.compile(r"[#*`>_~\[\]()|!\\+-]")


def _norm(s: str) -> str:
    return re.sub(r"\s+", "", (s or "").translate(_ZW))


def _plain(s: str) -> str:
    return _MD_MARKS.sub("", _norm(s))


class WorkBuddyAdapter(Adapter):
    name = "workbuddy"

    def __init__(self, cdp: str = CDP, timeout: int = 240):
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
        for ctx in self._browser.contexts:
            for p in ctx.pages:
                if "app.asar/renderer" in (p.url or "") or "WorkBuddy" in (p.title() or ""):
                    page = p
                    break
            if page:
                break
        if page is None:
            raise RuntimeError("没有找到 WorkBuddy 页面")
        page.set_default_timeout(20000)
        self._page = page
        return page

    def _connect(self):
        if self._page is not None:
            if self._alive(self._page):
                return self._page
            self._page = None
        try:
            return self._open_page()
        except Exception as first:
            # 端口没了 —— Patchbay 自己把 WorkBuddy 拉起来（带调试端口，并最小化到任务栏）。
            # 但默认不杀正在运行的 WB：用户开着客户端却没带调试端口时，杀掉等于关他的窗口。
            try:
                from .._wb import ensure, last_reason
            except Exception:
                raise
            if not ensure():
                why = last_reason() or "9223 没起来"
                raise RuntimeError(f"连不上 WorkBuddy：{why}（{first}）")
            self._page = None
            return self._open_page()

    def ready(self) -> tuple[bool, str]:
        try:
            page = self._connect()
        except Exception as e:
            return False, str(e)
        try:
            page.wait_for_selector(COMPOSER, timeout=15000)
        except Exception:
            return False, "没有找到输入框（窗口可能还在加载）"
        return True, "ok"

    # ---------- 读 ----------
    @staticmethod
    def _last_reply(page) -> str:
        try:
            extract.ensure(page)
            return page.evaluate(
                """
                () => {
                  const frames = [...document.querySelectorAll('.cr-frame--left[data-cr-frame]')];
                  const last = frames[frames.length - 1];
                  if (!last || !window.__pbDomToGfm) return '';
                  return [...last.querySelectorAll('.cr-markdown')]
                    .filter(e => !(e.parentElement && e.parentElement.closest('.cr-markdown')))
                    .filter(e => !e.closest('.cr-collapse, .cr-process-row, [class*="thinking"]'))
                    .map(e => window.__pbDomToGfm(e))
                    .filter(Boolean)
                    .join('\\n\\n');
                }
                """
            ) or ""
        except Exception:
            return ""

    # 用户帧：发送回显只认“发送后新长出来的这一帧”，不再扫全页
    USER_FRAME_JS = """() => {
      const rows = [...document.querySelectorAll('.cr-frame--right[data-cr-frame]')];
      const last = rows[rows.length - 1];
      if (!last) return {id: '', text: ''};
      return {
        id: last.getAttribute('data-cr-frame-id') || '',
        text: (last.innerText || '').slice(0, 4000),
      };
    }"""

    # ---------- 发送 ----------
    def _send(self, page, prompt: str):
        composer = page.query_selector(COMPOSER)
        if not composer:
            raise RuntimeError("输入框消失")
        composer.click()
        time.sleep(0.3)
        page.keyboard.press("Control+A")
        page.keyboard.press("Delete")
        time.sleep(0.2)
        page.keyboard.insert_text(prompt)
        if not page.query_selector(SEND):
            raise RuntimeError("没找到发送按钮")
        try:
            page.wait_for_function("""() => {
              const b = document.querySelector("button[aria-label='发送']");
              return b && !b.disabled;
            }""", timeout=2500, polling=50)
        except Exception:
            raise RuntimeError("send_disabled_after_typing")
        page.click(SEND)

    # 只看最后一条回答帧：必须读完这一帧自己的 markdown，不能拿页面里上一条回答顶包
    FRAME_STATE_JS = """() => {
      const frames = [...document.querySelectorAll('.cr-frame--left[data-cr-frame]')];
      const last = frames[frames.length - 1];
      if (!last) return {id: '', md: '', processing: true, finished: false, progress: null};
      const md = window.__pbCollectMarkdown
        ? [...last.querySelectorAll('.cr-markdown')]
            .filter(e => !(e.parentElement && e.parentElement.closest('.cr-markdown')))
            .filter(e => !e.closest('.cr-collapse, .cr-process-row, [class*="thinking"]'))
            .map(e => window.__pbDomToGfm(e))
            .filter(Boolean)
            .join('\\n\\n')
        : '';
      const steps = [...last.querySelectorAll('.cr-process-row')].map(r => {
        const h = r.querySelector('.cr-collapse__header') || r.querySelector('.cr-collapse__title');
        return {
          title: h ? (h.innerText || h.textContent || '').trim().replace(/\\s+/g, ' ') : '',
          active: r.classList.contains('cr-collapse--streaming') || !!r.querySelector('.animate-spin'),
        };
      }).filter(x => x.title);
      const statusEl = last.querySelector('.cr-agent__processing-status');
      const estimateEl = last.querySelector('.cr-agent__name-suffix');
      const tipEl = last.querySelector('[class*="_tipText_"]');
      return {
        id: last.getAttribute('data-cr-frame-id') || '',
        md,
        processing: !!last.querySelector(
          '.cr-agent--processing, .cr-collapse--streaming, .conversation-streaming-footer'),
        finished: last.querySelectorAll("[class*='conversation-finished-footer']").length > 0,
        extract_missing: !window.__pbDomToGfm,
        progress: {
          steps,
          statusText: statusEl ? (statusEl.innerText || '').trim() : '',
          estimate: estimateEl ? (estimateEl.innerText || '').trim() : '',
          tip: tipEl ? (tipEl.innerText || '').trim() : '',
        },
      };
    }"""

    @staticmethod
    def _progress(st: dict, elapsed_ms: int) -> dict:
        p = st.get("progress") or {}
        merged = []
        for row in p.get("steps") or []:
            text = (row.get("title") or "").strip()[:120]
            if not text:
                continue
            if re.fullmatch(r"已(完成|处理)\s*\d+.*", text):
                continue
            if text == "继续处理任务过程":
                continue
            active = bool(row.get("active"))
            if merged and merged[-1]["text"] == text:
                merged[-1]["count"] += 1
                merged[-1]["active"] = merged[-1]["active"] or active
            else:
                merged.append({"text": text, "count": 1, "active": active})
        steps = merged[-5:]
        active = next((x for x in reversed(steps) if x["active"]), None)
        if active:
            phase, label, step = "tool", "执行中", active["text"]
        elif steps:
            phase, label, step = "thinking", "思考中", steps[-1]["text"]
        else:
            phase, label = "thinking", "思考中"
            step = (p.get("tip") or p.get("statusText") or "").strip()
        source = "dom" if (steps or p.get("statusText") or p.get("tip")) else "fallback"
        return {
            "phase": phase,
            "label": label,
            "step": step[:200],
            "steps": steps,
            "elapsed_ms": elapsed_ms,
            "estimate": (p.get("estimate") or "").strip(),
            "tip": (p.get("tip") or "").strip(),
            "source": source,
            "frame_id": st.get("id") or "",
        }

    STOP_JS = """() => {
      const frames = [...document.querySelectorAll('.cr-frame--left[data-cr-frame]')];
      const f = frames[frames.length - 1];
      const processing = !!(f && f.querySelector(
        '.cr-agent--processing, .cr-collapse--streaming, .conversation-streaming-footer'));
      if (!processing) return {ok: true, already: true};
      const visible = el => {
        const r = el.getBoundingClientRect();
        return r.width > 0 && r.height > 0;
      };
      const btn = document.querySelector('.cr-send-button--stop') ||
        [...document.querySelectorAll('button')].find(b =>
          /停止|中断/.test(
            (b.getAttribute('aria-label') || '') + ' ' + (b.title || '') + ' ' + (b.innerText || '')
          ) && visible(b));
      if (!btn) return {ok: false, why: 'no_stop_button'};
      btn.click();
      return {ok: true, clicked: true};
    }"""

    @staticmethod
    def _processing(page) -> bool:
        try:
            return bool(page.evaluate("""() => {
              const frames = [...document.querySelectorAll('.cr-frame--left[data-cr-frame]')];
              const f = frames[frames.length - 1];
              return !!(f && f.querySelector(
                '.cr-agent--processing, .cr-collapse--streaming, .conversation-streaming-footer'));
            }"""))
        except Exception:
            return False

    def stop(self, page) -> bool:
        """点 harness 自己的停止键；WorkBuddy 的停止键可能要点两次确认。"""
        if not self._processing(page):
            # 可能刚发出、新帧还没长出来，稍等再看一次
            time.sleep(0.6)
            if not self._processing(page):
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
            if not self._processing(page):
                return True
        deadline = time.time() + 4
        while time.time() < deadline:
            time.sleep(0.3)
            if not self._processing(page):
                return True
        try:
            page.keyboard.press("Escape")
        except Exception:
            pass
        deadline = time.time() + 2
        while time.time() < deadline:
            time.sleep(0.3)
            if not self._processing(page):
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

    # WorkBuddy 自己保存的会话数据：虚拟列表卸载、折叠块、渲染改动都不影响。
    # 每条 request 含完整提问、回答文本块、state（completed/cancelled/…）和时间戳。
    API_REQUESTS_JS = """async () => {
      try {
        const c = window.wb && window.wb.conversations;
        if (!c || typeof c.get !== 'function') return {error: 'no_wb'};
        const h = await c.get(c.currentId);
        if (!h || typeof h.requests !== 'function') return {error: 'no_requests'};
        const r = await h.requests();
        const items = ((r && r.items) || []).map(it => {
          const u = ((it.userMessage && it.userMessage.content) || [])
            .map(b => (b && b.text) || '').join('\\n');
          const blocks = (it.assistantMessage && it.assistantMessage.content) || [];
          const texts = blocks.filter(b => (b && b.type) === 'text');
          return {
            id: it.id || '',
            ts: it.timestamp || 0,
            finish: it.finishTimestamp || it.completedAt || 0,
            state: it.state || '',
            user: u,
            answer: texts.map(b => b.text || '').filter(Boolean).join('\\n\\n'),
            message_ids: texts.map(b => b.messageId || '').filter(Boolean),
          };
        });
        return {items};
      } catch (e) { return {error: String(e)}; }
    }"""

    @classmethod
    def _api_items(cls, page):
        try:
            data = page.evaluate(cls.API_REQUESTS_JS)
        except Exception:
            return []
        if not isinstance(data, dict) or data.get("error"):
            return []
        return data.get("items") or []

    @classmethod
    def _api_match(cls, page, prompt, after_ts=0.0, occurrence=0):
        """按提问文本找已完成回答；同一句话问过多次时取第 occurrence 条（按时间升序）。"""
        key = _plain(prompt)[:16]
        if not key:
            return None
        hits = []
        for it in cls._api_items(page):
            if it.get("state") != "completed":
                continue
            ts = float(it.get("ts") or 0) / 1000.0
            if after_ts and ts and ts < after_ts - 2:
                continue
            if key not in _plain(it.get("user") or ""):
                continue
            if not (it.get("answer") or "").strip():
                continue
            hits.append(it)
        if not hits:
            return None
        hits.sort(key=lambda x: float(x.get("ts") or 0))
        return hits[min(max(0, occurrence), len(hits) - 1)]

    def fetch(self, prompt: str, prior_prompts=None, wait: float = 8.0) -> str:
        """只读补抓：从 WorkBuddy 会话数据取回答，不发消息、不切会话、不读 DOM。"""
        try:
            page = self._connect()
        except Exception:
            return ""
        key = _plain(prompt)[:16]
        occurrence = sum(
            1 for p in (prior_prompts or [])
            if key and _plain(p)[:16] == key
        )
        deadline = time.time() + max(0.0, wait)
        while True:
            try:
                hit = self._api_match(page, prompt, occurrence=occurrence)
            except Exception:
                hit = None
            if hit:
                return (hit.get("answer") or "").strip()
            if time.time() >= deadline:
                return ""
            time.sleep(0.6)

    # ---------- 回答 ----------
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

        try:
            extract.ensure(page)
        except Exception as e:
            # 抽取器注入失败：我们没读到，属 capture（规格 §5.2）
            return self._fail(t0, t0_ts, prompt, "error", f"extract_unavailable: {e}",
                              error_kind="extract_failed", layer="capture")

        try:
            frame_before = page.evaluate(self.FRAME_STATE_JS)
        except Exception:
            frame_before = {}
        try:
            user_before = page.evaluate(self.USER_FRAME_JS)
        except Exception:
            user_before = {"id": "", "text": ""}

        try:
            self._send(page, prompt)
        except Exception as e:
            return self._fail(t0, t0_ts, prompt, "error", str(e),
                              error_kind="client_unavailable", layer="transport")
        sent_ts = time.time()

        # 只认发送后新长出来的用户帧；没有用户帧结构时才退回整页文本
        key = _plain(prompt)[:16]
        echoed = False
        for _ in range(40):
            if should_stop and should_stop():
                ok = self.stop(page)
                return self._interrupted(
                    t0, t0_ts, prompt,
                    "用户停止" if ok else "用户停止（harness 未确认停止）",
                )
            time.sleep(0.4)
            try:
                u = page.evaluate(self.USER_FRAME_JS)
            except Exception:
                u = {"id": "", "text": ""}
            if u.get("id"):
                if u.get("id") != (user_before.get("id") or "") and key and key in _plain(u.get("text", "")):
                    echoed = True
                    break
                continue
            txt = page.evaluate("() => document.body.innerText") or ""
            if key and key in _plain(txt):
                echoed = True
                break
        if not echoed:
            # 消息没进会话：我们没把话送出去，归 capture
            return self._fail(t0, t0_ts, prompt, "error", "send_not_registered",
                              error_kind="extract_failed", layer="capture")
        echoed_ts = time.time()

        deadline = time.time() + timeout
        reply = ""
        frame_id = ""
        finish_ts = 0.0
        done_ts = 0.0
        api_src = ""
        api_req = ""
        api_tick = 0
        while time.time() < deadline:
            if should_stop and should_stop():
                ok = self.stop(page)
                return self._interrupted(
                    t0, t0_ts, prompt,
                    "用户停止" if ok else "用户停止（harness 未确认停止）",
                )
            time.sleep(0.5)
            st = page.evaluate(self.FRAME_STATE_JS)
            if st.get("extract_missing"):
                try:
                    extract.ensure(page)
                except Exception:
                    pass
            if on_progress:
                try:
                    on_progress(self._progress(st, int((time.time() - t0_ts) * 1000)))
                except Exception:
                    pass
            # DOM 迟迟给不出完成信号时（虚拟列表卸载、折叠块被过滤、类名变动），
            # 直接读 WorkBuddy 自己的会话数据，别等到 15 分钟超时才报抓不到。
            api_tick += 1
            if api_tick % 20 == 0 and (time.time() - echoed_ts) > 10:
                try:
                    hit = self._api_match(page, prompt, after_ts=sent_ts)
                except Exception:
                    hit = None
                if hit:
                    reply = (hit.get("answer") or "").strip()
                    if reply:
                        frame_id = (hit.get("message_ids") or [""])[-1]
                        api_src = "workbuddy_api"
                        api_req = hit.get("id") or ""
                        finish_ts = done_ts = time.time()
                        break
            # 必须是发送之后新长出来的回答帧，旧帧里的内容一律不要
            if not st.get("id") or st.get("id") == (frame_before.get("id") or ""):
                continue
            # 还在思考/执行工具时不能收：中间状态也会渲染出 markdown
            if st.get("processing") or not st.get("finished"):
                continue
            if not (st.get("md") or "").strip():
                continue
            # 完成后复核一次，避免最终文本还在往 markdown 里落
            if should_stop and should_stop():
                ok = self.stop(page)
                return self._interrupted(
                    t0, t0_ts, prompt,
                    "用户停止" if ok else "用户停止（harness 未确认停止）",
                )
            time.sleep(0.3)
            st2 = page.evaluate(self.FRAME_STATE_JS)
            if st2.get("id") != st.get("id") or st2.get("processing"):
                continue
            reply = (st2.get("md") or "").strip()
            if reply:
                frame_id = st2.get("id") or ""
                finish_ts = time.time()
                done_ts = finish_ts
                break
        done_ts = done_ts or time.time()

        if not reply:
            # 超时兜底：DOM 没等到完成帧，但会话数据里可能已经写完了
            try:
                hit = self._api_match(page, prompt, after_ts=sent_ts)
            except Exception:
                hit = None
            if hit:
                reply = (hit.get("answer") or "").strip()
                if reply:
                    frame_id = (hit.get("message_ids") or [""])[-1]
                    api_src = "workbuddy_api"
                    api_req = hit.get("id") or ""
                    finish_ts = done_ts = time.time()
        if not reply:
            return self._fail(t0, t0_ts, prompt, "timeout", "没有抓到新增回复",
                              error_kind="timeout", layer="capture")
        base = finish_ts or done_ts
        return Turn(
            id="", agent=self.name, prompt=prompt, output=reply, status="ok",
            started_at=t0, ended_at=time.strftime("%Y-%m-%dT%H:%M:%S"),
            duration_ms=int((time.time() - t0_ts) * 1000),
            raw_ref="", extra={
                "len": len(reply),
                "send_ms": int((sent_ts - t0_ts) * 1000),
                "echo_ms": int((echoed_ts - sent_ts) * 1000),
                "model_ms": int((base - echoed_ts) * 1000),
                "settle_ms": int((done_ts - base) * 1000),
                "capture": {
                    "v": 2,
                    "src": api_src or "workbuddy",
                    "frame_id": frame_id,
                    "request_id": api_req,
                    "md_len": len(reply),
                    "has_table": extract.has_table(reply),
                    "has_code": extract.has_code(reply),
                },
            },
        )

    def now(self) -> str:
        page = self._connect()
        return self._last_reply(page)

    # ---------- 模型 ----------
    def current_model(self) -> str:
        page = self._connect()
        el = page.query_selector(".cr-model-selector__trigger-label")
        if el:
            return (el.inner_text() or "").strip()
        el = page.query_selector(".cr-model-selector__trigger")
        return (el.inner_text() or "").strip() if el else ""

    @staticmethod
    def _model_names(page):
        out = []
        for e in page.query_selector_all(
                ".cr-model-selector__item-name, .cr-model-selector__item-text"):
            t = (e.inner_text() or "").strip()
            if not t:
                continue
            name = t.splitlines()[0].strip()
            # 快速/均衡/极致是速度档位，不是模型
            if not name or name in ("快速", "均衡", "极致"):
                continue
            if name not in out:
                out.append(name)
        return out

    @staticmethod
    def _scroll_model_list(page) -> bool:
        return bool(page.evaluate("""() => {
          const e = document.querySelector('.cr-model-selector__list');
          if (!e) return false;
          if (e.scrollTop + e.clientHeight >= e.scrollHeight - 2) return false;
          e.scrollTop = Math.min(e.scrollHeight, e.scrollTop + e.clientHeight * 0.8);
          return true;
        }"""))

    def models(self):
        page = self._connect()
        trigger = page.query_selector(".cr-model-selector__trigger")
        if not trigger:
            raise RuntimeError("没有找到 WorkBuddy 模型选择器")
        trigger.click()
        page.wait_for_timeout(500)
        out = []
        try:
            for _ in range(15):
                for n in self._model_names(page):
                    if n not in out:
                        out.append(n)
                page.wait_for_timeout(250)
                if not self._scroll_model_list(page):
                    break
            return out
        finally:
            # 无论读取是否成功，都把 harness 的菜单收起来，避免残留
            try:
                page.keyboard.press("Escape")
                page.wait_for_timeout(150)
                visible = page.evaluate("""() => {
                  const e = document.querySelector('.cr-model-selector__list');
                  if (!e) return false;
                  const r = e.getBoundingClientRect();
                  return r.width > 0 && r.height > 0;
                }""")
                if visible:
                    page.click(".cr-model-selector__trigger")
            except Exception:
                pass

    def set_model(self, name: str) -> str:
        page = self._connect()
        trigger = page.query_selector(".cr-model-selector__trigger")
        if not trigger:
            raise RuntimeError("没有找到 WorkBuddy 模型选择器")
        if self.current_model() == name:
            return name
        trigger.click()
        page.wait_for_timeout(500)
        page.evaluate(
            "() => { const e = document.querySelector('.cr-model-selector__list'); if (e) e.scrollTop = 0; }"
        )
        target = None
        for _ in range(15):
            for e in page.query_selector_all(
                    ".cr-model-selector__item-name, .cr-model-selector__item-text"):
                t = (e.inner_text() or "").strip()
                if not t or t.splitlines()[0].strip() != name:
                    continue
                try:
                    e.scroll_into_view_if_needed(timeout=2000)
                except Exception:
                    pass
                target = e
                break
            if target is not None:
                break
            page.wait_for_timeout(250)
            if not self._scroll_model_list(page):
                break
        if target is None:
            try:
                page.keyboard.press("Escape")
            except Exception:
                pass
            raise RuntimeError(f"菜单里没有模型：{name}")
        target.click()
        page.wait_for_timeout(900)
        cur = self.current_model()
        if cur != name:
            # 个别行要点击父容器才生效
            try:
                parent = target.evaluate_handle(
                    "el => el.closest('[class*=item-content]') || el.parentElement"
                )
                el = parent.as_element()
                if el:
                    el.click()
                    page.wait_for_timeout(900)
                    cur = self.current_model()
            except Exception:
                pass
        if cur != name:
            try:
                page.keyboard.press("Escape")
            except Exception:
                pass
            raise RuntimeError(f"切换后显示的是：{cur or '空'}")
        return cur

    # ---------- 会话列表 / 切换 ----------
    def sessions(self):
        page = self._connect()
        data = page.evaluate("""async (limit) => {
            try {
                const r = await window.wb.conversations.list({limit});
                const items = (r && r.items) || [];
                return items.map(c => ({
                    id: c.id, title: c.title || '（无标题）',
                    at: c.updatedAt || 0, space: c.spaceId || ''
                }));
            } catch (e) { return {error: String(e)}; }
        }""", 60)
        if isinstance(data, dict) and data.get("error"):
            raise RuntimeError(data["error"])
        return data

    def current_session(self):
        page = self._connect()
        try:
            return page.evaluate("() => window.wb.conversations.currentId || ''")
        except Exception:
            return ""

    def session_exists(self, sid) -> bool:
        """只读校验：conversations.get(id) 不切会话，用于创建 run 之前。

        新版 WB 返回的是会话句柄，id/title 在 c.info 里，不再平铺在顶层；
        只认 id 匹配，避免把别的会话句柄误判成存在。
        """
        page = self._connect()
        try:
            return bool(page.evaluate("""async (sid) => {
                try {
                    const c = await window.wb.conversations.get(String(sid));
                    if (!c) return false;
                    const meta = c.info || c;
                    if (!meta) return false;
                    if (meta.id) return String(meta.id) === String(sid);
                    return !!meta.title;
                } catch (e) { return false; }
            }""", str(sid)))
        except Exception:
            return False

    def rename_session(self, sid, title) -> bool:
        """同步 harness 名（辅助）；失败只返回 False，由调用方只记日志。"""
        page = self._connect()
        try:
            return bool(page.evaluate("""async (args) => {
                try {
                    await window.wb.conversations.rename(
                        String(args.sid), String(args.title));
                    return true;
                } catch (e) { return false; }
            }""", {"sid": str(sid), "title": str(title)}))
        except Exception:
            return False

    def _cur_id(self, page):
        try:
            return str(page.evaluate("() => window.wb.conversations.currentId || ''"))
        except Exception:
            return ""

    def _ensure_sidebar(self, page):
        sb = page.query_selector(".conversation-sidebar")
        if sb:
            try:
                if int(sb.evaluate("e => e.offsetWidth || 0")) > 60:
                    return
            except Exception:
                pass
        btn = page.query_selector("[aria-label='展开侧边栏']")
        if btn:
            btn.click()
            page.wait_for_timeout(1200)

    def open_session(self, sid):
        page = self._connect()
        sid = str(sid)
        self._ensure_sidebar(page)

        def find():
            try:
                return page.query_selector(f'[data-conversation-id="{sid}"]')
            except Exception:
                return None

        # 探针结论：侧栏行级 data-conversation-id 存在，优先按 id 定位；
        # 没有虚拟滚动，未渲染的行在「查看更多」折叠分组里，展开 + 滚动后重找。
        row = find()
        if row is None:
            try:
                more = page.query_selector("text=查看更多")
                if more:
                    more.click()
                    page.wait_for_timeout(800)
            except Exception:
                pass
            sc = page.query_selector(".conversation-list-content")
            for _ in range(10):
                row = find()
                if row:
                    break
                if sc:
                    try:
                        page.evaluate("e => { e.scrollTop = e.scrollHeight; }", sc)
                    except Exception:
                        pass
                page.wait_for_timeout(300)
        if row is None:
            # 标题兜底（旧 DOM 无 id 属性时），同名再靠切后 currentId 回读兜底
            title = ""
            for c in self.sessions():
                if str(c["id"]) == sid:
                    title = c["title"]
                    break
            if title:
                for h in page.query_selector_all("[class*='titleStatic']"):
                    if (h.inner_text() or "").strip() == title:
                        anc = h.evaluate_handle(
                            "e => { let p = e; for (let i = 0; i < 4 && p.parentElement; i++) p = p.parentElement; return p; }"
                        ).as_element()
                        row = anc or h
                        break
        if row is None:
            raise RuntimeError(f"session_not_found: {sid}")
        try:
            row.scroll_into_view_if_needed(timeout=4000)
        except Exception:
            pass

        def wait_switch(tries: int) -> bool:
            for _ in range(tries):
                page.wait_for_timeout(300)
                if self._cur_id(page) == sid:
                    if not page.query_selector(COMPOSER):
                        raise RuntimeError("切换会话后没有找到输入框")
                    return True
            return False

        # 侧栏左下角的头像/签到浮层会盖住行中心，真实点击会被浮层吃掉。
        # 先对行内标题做 DOM click（React 的 onClick 就在这一层），
        # 没生效再退回整行的真实点击。
        target = row.query_selector("[class*='title']") or row
        target.evaluate("e => e.click()")
        if wait_switch(8):
            return True
        try:
            row.click(timeout=5000)
        except Exception:
            pass
        if wait_switch(16):
            return True
        raise RuntimeError(f"点了会话 {sid} 但没切过去")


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

    def close(self):
        try:
            if self._pw:
                self._pw.stop()
        except Exception:
            pass
