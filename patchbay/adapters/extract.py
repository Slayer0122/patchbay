"""页面 DOM → GFM 的共享提取器。

在目标页面里注入一个小型转换器，把已经渲染好的回答转回 Markdown：
表格保留行列、代码保留缩进、列表/标题/引用保留结构，同时剔除
“添加到对话 / 放大 / 下载 / 复制 / plaintext”这类工具条。

不依赖任何第三方库，WorkBuddy 和豆包共用。
"""

import re

# 在页面上下文里定义 window.__pbDomToGfm(root)。
# 注意：这是“已渲染 DOM → GFM”，不是 Markdown 解析器；文本节点会被转义，
# 避免回答里的 * _ [ ] 等字符被误当成 Markdown 语法。
DOM_TO_GFM_JS = r"""
(() => {
  const ZW = /[\u200b\u200c\u200d\u200e\u200f\ufeff\u00a0]/g;
  const SKIP = new Set([
    'SCRIPT', 'STYLE', 'SVG', 'BUTTON', 'INPUT', 'TEXTAREA', 'SELECT',
    'VIDEO', 'AUDIO', 'CANVAS', 'IFRAME', 'NOSCRIPT', 'TEMPLATE'
  ]);
  const BLOCK = new Set([
    'DIV', 'SECTION', 'ARTICLE', 'MAIN', 'HEADER', 'FOOTER', 'ASIDE', 'NAV',
    'P', 'TABLE', 'PRE', 'UL', 'OL', 'BLOCKQUOTE', 'H1', 'H2', 'H3', 'H4',
    'H5', 'H6', 'HR', 'FIGURE', 'FIGCAPTION', 'DL', 'DT', 'DD',
    'TR', 'TD', 'TH', 'THEAD', 'TBODY', 'TFOOT', 'LI'
  ]);
  const CHROME_TEXT = new Set([
    '添加到对话', '放大', '下载', '复制', '复制代码', 'plaintext', 'Plain text',
    'Copy', 'Download', '查看更多', '查看所有产物'
  ]);
  const CHROME_CLASS = /(toolbar|action-bar|code-header|code-block__header|artifact-slot-panel|conversation-finished-footer|message_action_bar|cr-process-row|cr-collapse|cr-agent__header|cr-agent__processing-status|cr-agent__name-suffix|thinking-box-root|message-node-cot-summary)/i;

  function norm(s) {
    return (s || '').replace(ZW, '').replace(/\s+/g, ' ').trim();
  }

  function esc(s) {
    return (s || '').replace(ZW, '')
      .replace(/\\/g, '\\\\')
      .replace(/([`*\[\]])/g, '\\$1');
  }

  // 行首的 # > - + 1. 如果原样输出，会被 Markdown 当成块语法；转义成字面量。
  function escLineStarts(s) {
    return (s || '')
      .replace(/(^|\n)([#>+-])(?=\s)/g, '$1\\$2')
      .replace(/(^|\n)(\d+\.)(?=\s)/g, '$1\\$2');
  }

  function isHidden(el) {
    if (!el || el.nodeType !== 1) return false;
    if (el.hidden) return true;
    if (el.getAttribute('aria-hidden') === 'true') return true;
    const st = el.getAttribute('style') || '';
    return /display\s*:\s*none|visibility\s*:\s*hidden/i.test(st);
  }

  function isChrome(el) {
    if (!el || el.nodeType !== 1) return false;
    if (SKIP.has(el.tagName)) return true;
    if (isHidden(el)) return true;
    const cls = typeof el.className === 'string' ? el.className : '';
    if (CHROME_CLASS.test(cls)) return true;
    if (/(^|[-_ ])(copy|download|zoom)([-_ ]|$)/i.test(cls)) return true;
    const t = norm(el.textContent || '');
    if (t && t.length <= 16 && CHROME_TEXT.has(t)) {
      if (!el.querySelector('p,div,table,pre,ul,ol,li,section,article')) return true;
    }
    return false;
  }

  function codeSpan(text) {
    let t = (text || '').replace(ZW, '').replace(/\n/g, ' ');
    const ticks = t.includes('`') ? '``' : '`';
    const pad = ticks.length > 1 ? ' ' : '';
    return ticks + pad + t + pad + ticks;
  }

  function inlineChildren(el) {
    let out = '';
    for (const c of el.childNodes) out += inline(c);
    out = out.replace(/[ \t]+/g, ' ').replace(/\s*\n\s*/g, '\n').trim();
    return escLineStarts(out);
  }

  function inline(node) {
    if (!node) return '';
    if (node.nodeType === 3) return esc(node.nodeValue || '');
    if (node.nodeType !== 1) return '';
    const el = node;
    if (isChrome(el)) return '';
    const tag = el.tagName;
    if (tag === 'BR') return '\n';
    if (tag === 'IMG') {
      const alt = el.getAttribute('alt') || '';
      return alt ? '[图片: ' + esc(alt) + ']' : '[图片]';
    }
    if (tag === 'CODE') return codeSpan(el.textContent || '');
    if (tag === 'A') {
      const txt = inlineChildren(el);
      const href = el.getAttribute('href') || '';
      if (/^(https?:|mailto:)/i.test(href)) {
        const safe = href.replace(/\)/g, '%29').replace(/\s/g, '%20');
        return '[' + (txt || esc(href)) + '](' + safe + ')';
      }
      return txt;
    }
    if (tag === 'STRONG' || tag === 'B') {
      const x = inlineChildren(el);
      return x ? '**' + x + '**' : '';
    }
    if (tag === 'EM' || tag === 'I') {
      const x = inlineChildren(el);
      return x ? '*' + x + '*' : '';
    }
    if (tag === 'DEL' || tag === 'S' || tag === 'STRIKE') {
      const x = inlineChildren(el);
      return x ? '~~' + x + '~~' : '';
    }
    if (tag === 'SUP' || tag === 'SUB') return inlineChildren(el);
    if (BLOCK.has(tag)) {
      // 行内上下文里遇到块（例如单元格里的 <p>），压成一行
      const b = blocks(el).trim();
      return escLineStarts(b.replace(/\n{2,}/g, '\n').replace(/\n/g, ' '));
    }
    return inlineChildren(el);
  }

  function flush(out, buf) {
    const t = escLineStarts(buf.replace(/[ \t]+/g, ' ').replace(/\n{3,}/g, '\n\n').trim());
    if (t) out.push(t);
    return '';
  }

  function blocks(el) {
    const out = [];
    let buf = '';
    for (const c of el.childNodes) {
      if (c.nodeType === 3) {
        buf += esc(c.nodeValue || '');
        continue;
      }
      if (c.nodeType !== 1) continue;
      if (isChrome(c)) continue;
      const tag = c.tagName;
      if (tag === 'BR') { buf += '\n'; continue; }
      if (tag === 'TABLE') {
        buf = flush(out, buf);
        const t = tableToGfm(c);
        if (t) out.push(t);
        continue;
      }
      if (tag === 'PRE') {
        buf = flush(out, buf);
        const t = preToGfm(c);
        if (t) out.push(t);
        continue;
      }
      if (tag === 'UL' || tag === 'OL') {
        buf = flush(out, buf);
        const t = listToGfm(c, 0);
        if (t) out.push(t);
        continue;
      }
      if (tag === 'BLOCKQUOTE') {
        buf = flush(out, buf);
        const t = blocks(c).trim();
        if (t) out.push(t.split('\n').map(x => '> ' + x).join('\n'));
        continue;
      }
      if (/^H[1-6]$/.test(tag)) {
        buf = flush(out, buf);
        const t = inlineChildren(c);
        if (t) out.push('#'.repeat(Number(tag[1])) + ' ' + t);
        continue;
      }
      if (tag === 'HR') {
        buf = flush(out, buf);
        out.push('---');
        continue;
      }
      if (BLOCK.has(tag)) {
        buf = flush(out, buf);
        const t = blocks(c).trim();
        if (t) out.push(t);
        continue;
      }
      buf += inline(c);
    }
    flush(out, buf);
    return out.join('\n\n');
  }

  function cellText(cell) {
    let s = blocks(cell).trim();
    s = s.replace(/\n{2,}/g, '<br>').replace(/\n/g, '<br>');
    // GFM 表格里单元格内的 | 必须转义，否则列会被切开
    return s.replace(/(^|[^\\])\|/g, '$1\\|');
  }

  function tableToGfm(table) {
    const rows = [...table.querySelectorAll('tr')].filter(
      r => r.closest('table') === table
    );
    if (!rows.length) return '';
    const grid = [];
    const carry = [];
    for (const row of rows) {
      const cells = [...row.children].filter(
        e => e.tagName === 'TH' || e.tagName === 'TD'
      );
      if (!cells.length) continue;
      const out = [];
      let col = 0;
      for (const cell of cells) {
        while (carry[col] > 0) {
          out[col] = '';
          carry[col] -= 1;
          col += 1;
        }
        const txt = cellText(cell);
        const cs = Math.max(1, parseInt(cell.getAttribute('colspan') || '1', 10) || 1);
        const rs = Math.max(1, parseInt(cell.getAttribute('rowspan') || '1', 10) || 1);
        for (let k = 0; k < cs; k++) {
          out[col + k] = k === 0 ? txt : '';
          if (rs > 1) carry[col + k] = rs - 1;
        }
        col += cs;
      }
      while (carry[col] > 0) {
        out[col] = '';
        carry[col] -= 1;
        col += 1;
      }
      grid.push(out);
    }
    if (!grid.length) return '';
    const cols = Math.max(1, ...grid.map(r => r.length));
    const pad = r => {
      const x = r.slice();
      while (x.length < cols) x.push('');
      return x;
    };
    const lines = [];
    lines.push('| ' + pad(grid[0]).join(' | ') + ' |');
    lines.push('| ' + Array(cols).fill('---').join(' | ') + ' |');
    for (let i = 1; i < grid.length; i++) {
      lines.push('| ' + pad(grid[i]).join(' | ') + ' |');
    }
    return lines.join('\n');
  }

  function preToGfm(pre) {
    const code = pre.querySelector('code') || pre;
    const clone = code.cloneNode(true);
    for (const e of [...clone.querySelectorAll('button, [role="button"], svg')]) e.remove();
    let text = (clone.textContent || '').replace(ZW, '').replace(/\r\n?/g, '\n');
    text = text.replace(/^\n+|\n+$/g, '');
    let lang = '';
    const cls = ((typeof code.className === 'string' ? code.className : '') + ' ' +
                 (typeof pre.className === 'string' ? pre.className : ''));
    const m = /language-([\w+#.-]+)/i.exec(cls);
    if (m) lang = m[1];
    const dl = code.getAttribute('data-language') || pre.getAttribute('data-language');
    if (dl) lang = dl;
    if (!lang) {
      const h = pre.querySelector('[class*="header"], [class*="title"]');
      const t = h ? norm(h.textContent || '') : '';
      if (t && /^[a-z0-9+#._-]{1,20}$/i.test(t) && !/复制|copy|plaintext/i.test(t)) lang = t;
    }
    const fence = text.includes('```') ? '~~~' : '```';
    return fence + lang + '\n' + text + '\n' + fence;
  }

  function listToGfm(list, depth) {
    const ordered = list.tagName === 'OL';
    const items = [...list.children].filter(e => e.tagName === 'LI');
    const lines = [];
    items.forEach((li, idx) => {
      const nested = [];
      const clone = li.cloneNode(true);
      for (const c of [...clone.children]) {
        if (c.tagName === 'UL' || c.tagName === 'OL') {
          nested.push(c);
          c.remove();
        }
      }
      let text = blocks(clone).trim().replace(/\n{2,}/g, '\n').replace(/\n/g, ' ');
      const marker = ordered ? (idx + 1) + '. ' : '- ';
      const indent = '  '.repeat(depth);
      lines.push(indent + marker + text);
      for (const n of nested) lines.push(listToGfm(n, depth + 1));
    });
    return lines.join('\n');
  }

  function cleanup(md) {
    return (md || '')
      .replace(ZW, '')
      .replace(/[ \t]+\n/g, '\n')
      .replace(/\n{3,}/g, '\n\n')
      .trim();
  }

  window.__pbDomToGfm = function (root) {
    if (!root) return '';
    try {
      return cleanup(blocks(root));
    } catch (e) {
      return cleanup(root.innerText || '');
    }
  };

  window.__pbCollectMarkdown = function (root, sel) {
    if (!root) return '';
    const all = [...root.querySelectorAll(sel)];
    const outer = all.filter(e => !(e.parentElement && e.parentElement.closest(sel)));
    return outer.map(e => window.__pbDomToGfm(e)).filter(Boolean).join('\n\n');
  };

  return true;
})()
"""


def ensure(page) -> None:
    """确保当前页面已注入转换器；页面导航后需要重新注入。"""
    try:
        ok = page.evaluate("() => typeof window.__pbDomToGfm === 'function'")
    except Exception:
        ok = False
    if not ok:
        page.evaluate(DOM_TO_GFM_JS)


def collect(page, root_selector: str, item_selector: str) -> str:
    """把 root 内所有最外层 item 转成 GFM。"""
    ensure(page)
    return page.evaluate(
        """(args) => {
          const root = document.querySelector(args.root) || document;
          if (!window.__pbCollectMarkdown) return '';
          return window.__pbCollectMarkdown(root, args.item);
        }""",
        {"root": root_selector, "item": item_selector},
    ) or ""


def has_table(md: str) -> bool:
    return bool(re.search(r"(?m)^\s*\|.*\|\s*$", md or ""))


def has_code(md: str) -> bool:
    return "```" in (md or "") or "~~~" in (md or "")
