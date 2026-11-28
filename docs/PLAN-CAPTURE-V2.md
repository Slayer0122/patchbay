# 修改方案：抓取保真 + 表格/Markdown 显示（v1，待批准）

> 状态：**已实施（核心部分）**。定稿 2026-11-20；v1.1 增补第二部分「思考状态与进度显示」。
> 实施：2026-11-20 落地第一部分与第二部分；离线转换器、UI 渲染、只读实机提取、Worker 进度通道均已验证。
> 未做：完成后的“过程 N 步”折叠摘要（方案中标为可选）；尚待一次真实发送做端到端验证。
> 约束：本轮研讨结束前不改代码、不重启正在运行的 Patchbay，避免对话内容丢失。
> 适用范围：WorkBuddy 桌面端（9223）、豆包桌面端（9224）、Web UI、transcript。

---

## 0. 只读审计证据

对 `runs/*/turns/*.json` 全量扫描（178 个 turn）得到：

- 含 TAB 的 turn：5 个，**全部是 workbuddy**。
- 工具栏噪声：`添加到对话` 5 次、`放大` 5 次、`下载` 5 次、`plaintext` 3 次。
- TAB 与工具栏噪声的 turn **完全重合**。

结论：只要回答里有表格，`innerText` 就会把单元格压成 `\t`、行压成 `\n`，同时把表格悬浮工具条和代码块标题当成正文抓进来。UI 再用 `textContent` + `pre-wrap` 显示，`\t` 在视觉上就变成空格，表格线和列边界全部消失。

另外，`runs/20261120-170512/turns/0005.json` 的 doubao 输出包含本地路径与 PowerShell 内容，且 `settle_ms=29867`，不属于正常回答，属于**归属/增量抓取可疑**，需要单独加保护。

复现样例：`runs/20261120-170512/turns/0002.json`、`0004.json`（表格 + 工具条）。

---

## 1. 根因

### 1.1 抓取层

1. **WorkBuddy**：`patchbay/adapters/workbuddy.py:142-156` 的 `FRAME_STATE_JS` 用 `.cr-markdown.innerText`。`innerText` 对 `<table>` 输出的是 `cell\tcell`，不是结构。
2. **WorkBuddy 只取最后一个 `.cr-markdown`**：长回答被拆成多个 markdown 块时，前面的内容直接丢。
3. **Doubao**：`patchbay/adapters/doubao.py:262-292` 的 `_main_text` 读整个 `<main>.innerText`，再按字符串替换挖掉输入区/思考区。表格被拉平；替换是子串级，可能误删正文。
4. **Doubao 最终答案是全页做差**：`ask()` 用 `_after_prompt()` 在整页找提问的最后一次出现，找不到再退回 `_delta(main_before, after)`。虚拟列表、滚动、顶部提示变化都会让公共前缀错位，把旧回答/工具卡片/UI 文案算进答案。
5. **Doubao `_clean()` 丢弃空行**：`splitlines()` 后跳过空行再 join，段落结构被压平；按 prompt 行删除还会误删回答里与提问重复的行。
6. **发送回显靠全文关键字**：短提示词（如“继续”）在页面任何地方出现都会被判成“已发送”。
7. **会话切换失败被吞**：`pb_web.py:375-382` 只对 doubao 切会话，且 `except: pass`；WorkBuddy 完全没有“绑定会话 vs 当前会话”校验。发到错会话时仍会保存为成功。

### 1.2 显示层

`web/index.html:555-567` 的 `el()` / `bubble()` 用 `textContent`，`renderTurns()`（约 L687-721）也是 `b.textContent = text`，CSS 是 `white-space: pre-wrap`。即使抓取层输出标准 GFM，UI 也只会显示竖线和星号。

### 1.3 流水文件

`patchbay/store.py:52-55` 把答案写在 `**答：** {output}` 同一行。GFM 表格前必须有空行，Markdown 阅读器才不会渲染；问题又截断在 500 字。

---

## 2. 目标契约

- `Turn.output` 统一为 **GFM 子集**：段落、表格、围栏代码、标题、有序/无序列表、引用、行内粗体/斜体/代码/删除线/链接。
- 抓取结果不得包含：`添加到对话`、`放大`、`下载`、`复制`、`plaintext`、时间戳行、状态行、推荐问题、思考/工具卡片（除非它就是答案主体）。
- 每个 turn 能回答“这段话来自哪个会话、哪条消息”：`extra.capture` 记录 session、frame/message id、序号。
- **归属不确定时返回 error，不落盘可疑内容**。宁可没有答案，不要错答案。
- 推理/工具过程通过 `STATE["progress"]` 实时上报：阶段、当前步骤、已用时间、最近步骤；只显示步骤标题，不显示完整 CoT。
- 进度缺失时退回“正在思考 + 计时”，不伪造百分比，不影响答案抓取。
- 旧 run 不改写；UI 对旧纯文本保持现有观感。

---

## 3. 修改内容

### 第一部分：抓取保真与表格/Markdown

#### 第 1 步：归属保护（最小改动，先做）

文件：`pb_web.py`、`patchbay/adapters/doubao_desk.py`、`patchbay/adapters/workbuddy.py`、`patchbay/adapters/doubao.py`

1. `Worker._ask()`（`pb_web.py:359-382`）
   - 现在只有 doubao 切会话，且失败被 `except: pass` 吞掉。改为两边一致：
     ```
     sid = self._bound_sid(run_store, name)
     if sid:
         cur = str(ad.current_session() or "").strip()
         if cur != sid:
             ad.open_session(sid)          # 失败直接向上抛
             if str(ad.current_session() or "").strip() != sid:
                 raise RuntimeError("会话没有切过去")
     ```
   - 切换失败时**不发送**，构造 `Turn(status="error", output="", extra={"reason":"session_switch_failed"})` 并保存。
   - 这同时修掉“豆包回答串到别的会话”和“WorkBuddy 手动切走后内容归属错误”。

2. `DoubaoDeskAdapter._connect()`（`doubao_desk.py:52-58`）
   - `_navigate` 失败不再 `pass`；保留现场，让 `ask()` 的 URL 校验报错。

3. `DoubaoAdapter.ask()`
   - 发送前、收尾各校验一次 `page.url` 中的 `/chat/<sid>` 与 `_session_id`；不一致返回 `status="error", reason="wrong_session"`，不返回文本。

4. `WorkBuddyAdapter.ask()`
   - 收尾校验 `current_session()` 与绑定的 sid 一致；不一致返回 `wrong_session`。

5. 发送回显改为“新消息计数”，不再扫全文：
   - WorkBuddy：发送前记录最后一个用户帧 id（探针确认 `.cr-frame--right[data-cr-frame]`；没有该 DOM 时退回 body 扫描）。发送后必须出现**新 id**，且该帧文本含 prompt 前 16 字。
   - Doubao：发送前记录 `[data-testid="send_message"]` 数量与最后一条文本。发送后数量 +1，且新消息含 prompt 前 24 字；退回 main 扫描只作兜底。

#### 第 2 步：结构化抓取（共享转换器）

新增文件：`patchbay/adapters/extract.py`

- 提供 `DOM_TO_GFM_JS`：注入页面的 DOM→GFM 转换器，WorkBuddy / Doubao 共用。
- 转换规则：
  - 复制节点后删除：`script/style/svg/button/[role=button]/input/textarea/select/video/audio/canvas/iframe`、`[aria-hidden=true]`、`[class*=toolbar|action-bar|code-header|copy|download]`。
  - `TABLE` → GFM：
    - 表头取 `thead` 最后一行；没有 `thead` 取第一行。
    - 单元格内 `|` 转义为 `\|`；换行转 `<br>`。
    - `colspan` 补空列；`rowspan` 在后续行补空。
    - 只含工具条文字的行走跳过。
    - 没有有效行则返回空串。
  - `PRE` → 围栏代码：语言取 `code[class*=language-]`、`data-language` 或代码块标题；内容用 `textContent`，保留缩进。
  - `UL/OL` → `-` / `1.`，嵌套按 2 空格缩进。
  - `H1-H6`、`BLOCKQUOTE`、`HR`、`BR`、`A`、`STRONG/B`、`EM/I`、`DEL/S`、`CODE` 按 GFM 输出。
  - 图片输出 `[图片: alt]`，不加载远程图；KaTeX 可选输出 `$tex$`（低优先）。
  - 行内空白折叠；块间空行；去掉零宽字符。
- 失败策略：转换结果为空 → `status="error", reason="extract_empty"`，**不退回 innerText**。

文件：`patchbay/adapters/workbuddy.py`

- `FRAME_STATE_JS` 改为返回：
  - `id`、`processing`、`finished`（沿用现有完成判定）；
  - `md`：帧内所有**最外层** `.cr-markdown`（过滤祖先仍是 `.cr-markdown` 的节点），逐个 `__pbDomToGfm` 后按 `\n\n` 拼接；
  - 排除思考/工具容器（类名用探针锁定，未确认前只排除 `[class*=thinking]`、`.cr-collapse--streaming`）。
- `_last_reply()`（L104-117）同样改成“最后一个左帧 + 最外层 markdown 拼接”，不再全页取最后一个。
- 发送前注入 `DOM_TO_GFM_JS`；轮询只读该帧，不读整页。

文件：`patchbay/adapters/doubao.py`

- 新增 `LOCATE_REPLY_JS`：
  ```
  输入：promptKey（归一化后的前 24 字）
  1. 取 main 内 [data-testid=send_message] / [data-testid=receive_message]，按文档顺序排列；
  2. 找最后一条文本含 promptKey 的 send；
  3. 收集它之后、下一条 send 之前的所有 receive，作为本轮回答；
  4. 每条 receive 内优先取最外层 [class*=markdown]；
     没有则取整条，但删掉 thinking / tool / reference / suggest / button；
  5. 返回 {found, reply_ids, md, has_table, has_code, gen, send_count}
  ```
- `ask()` 流程改为：
  1. 记录 `send_count`；
  2. 发送；
  3. 等 `send_count + 1` 且新 send 含 promptKey（20s）；
  4. 轮询 `LOCATE_REPLY_JS`，`gen=false` 且文本稳定 2.5s，再等 1s 复核；
  5. 直接取该 receive 的 GFM 作为 output；
  6. 删除 `_after_prompt()`、`_delta()`、整页 `_main_text()` 取答案的路径。
- `_clean()` → `_clean_gfm()`：
  - 不再丢空行；
  - 只清首行时间戳、尾部“内容由 AI 生成”、独立状态行；
  - 围栏代码内、表格行内不做行级过滤；
  - 不再按 prompt 行删除。
- `extra.capture` 记录：
  ```
  {v:2, src:"doubao", session_id, page_url, reply_ids, send_count_before/after,
   msg_ids, md_len, has_table, has_code}
  ```

#### 第 3 步：UI Markdown 渲染

文件：`web/index.html`（服务端只发 index.html，不新增静态文件）

- 内联 `renderMarkdown(container, text)`（零依赖，约 200 行）：
  - 块级：围栏代码、表格、标题、列表、引用、分隔线、段落；
  - 行内：`**` / `*` / `` ` `` / `~~` / `[text](url)`；
  - 表格必须有分隔行（`| --- | --- |`）才识别，避免把普通 `|` 文本误判；
  - 单元格支持行内格式，`<br>` 还原换行；
  - 所有文本用 `document.createTextNode`，不拼接 innerHTML；
  - 链接只允许 `http/https/mailto`，加 `target="_blank" rel="noopener noreferrer"`；
  - 未闭合/不合法语法降级为纯文本，不吞内容。
- `bubble()` 增加 `.md` 类；`renderTurns()` 的 `b.textContent = text` 改为 `renderMarkdown(b, text)`。
- `streamInto()`：
  - 动画期间仍用纯文本 + `pre-wrap`；
  - 动画结束且 `seq` 未变时，清空气泡并 `renderMarkdown(bubbleEl, text)`，移除光标；
  - 文本含表格/围栏代码时**跳过逐字动画**，直接渲染（避免几秒钟里显示一堆竖线和星号）；
  - 渲染后仅在用户原本贴底时调整滚动，不打断向上翻阅。
- CSS：
  ```css
  .bubble.md { white-space: normal; }
  .md p { margin: 0 0 8px; white-space: pre-wrap; }
  .md p:last-child { margin-bottom: 0; }
  .md h1, .md h2, .md h3, .md h4 { margin: 10px 0 6px; line-height: 1.4; }
  .md ul, .md ol { margin: 4px 0 8px; padding-left: 20px; }
  .md li { margin: 2px 0; }
  .md code { background:#0f1012; padding:1px 5px; border-radius:4px;
             font-family:Consolas,"Cascadia Mono",monospace; font-size:12px; }
  .md pre { background:#0f1012; border:1px solid #26272a; border-radius:8px;
            padding:10px 12px; overflow-x:auto; margin:8px 0; }
  .md pre code { background:none; padding:0; line-height:1.6; white-space:pre; }
  .md-table { overflow-x:auto; margin:8px 0; border:1px solid #2a2d31; border-radius:8px; }
  .md table { border-collapse:collapse; width:max-content; min-width:100%; font-size:12.5px; }
  .md th, .md td { border:1px solid #2a2d31; padding:6px 10px; text-align:left;
                   vertical-align:top; white-space:pre-wrap; }
  .md th { background:#1f2226; color:#dfe2e6; font-weight:600; }
  .md tr:nth-child(even) td { background:#171a1d; }
  .md blockquote { border-left:3px solid #3a3f46; margin:6px 0;
                   padding:2px 0 2px 10px; color:#b9bdc3; }
  ```
- 旧纯文本兼容：段落用 `white-space: pre-wrap`，换行和缩进保持原样，观感不变。

#### 第 4 步：transcript 与诊断

文件：`patchbay/store.py`

- `save()` 的 transcript 改为块格式：
  ```
  **问：**

  {prompt，最多 2000 字，截断加“（已截断）”}

  **答：**

  {output}
  ```
- `turns/NNNN.json` 结构不变；`raw/NNNN.txt` 继续存 GFM。
- 可选诊断：`PB_KEEP_HTML=1` 时把被抓节点的 `outerHTML` 存 `raw/NNNN.html`，用于排查选择器漂移；默认关闭。
- `extra.capture` 随 turn JSON 落盘，UI 不展示。

---

### 第二部分：思考状态与进度显示

#### 2.1 现状与实测证据

现在 UI 只有一行 `spinner + 正在思考 + 秒数`（`web/index.html:723-745`）。WorkBuddy 一轮常见 2-5 分钟，期间除了秒数没有任何变化，用户会怀疑卡死。

2026-11-20 对 WorkBuddy **生成中的帧**做只读探针（没有发送任何消息），拿到：

- 当前帧 `data-cr-frame-id = 01a1f85a-8fa8-738f-a50a-a0a6a3ebc243`
- `data-status = complete`，但 `processing = true`、`finished = false`：再次证明 `data-status` 不可信
- `.cr-agent__processing-status` = `已处理 5m16s`
- `.cr-agent__name-suffix` = `预计消耗 0.91 ~ 16.89`
- 11 个 `.cr-process-row`，标题包括：
  - `继续处理任务过程`
  - `运行校验、查看文件：main.py`
  - `修改、运行校验：main.py`
  - `修改、运行校验：check_activity.py`
  - `部署 B 版措辞并回归验收`（该行带 `.cr-collapse--streaming`，是当前步骤）
- 另有提示文案 `咖啡因已就位，开始深度思考`

这些正是 harness 自己的进度表达，可以直接抓成“步骤时间线”。

豆包：

- 已完成消息里的 thinking block 是空占位：`[data-plugin-identifier="block_type:10040 | thinking_block.scene:undefined"]`，class `message-node-cot-summary`，`display:none`，`innerHTML` 长度 0。
- 稳定锚点：`[data-testid="message_content"][data-message-id]`、`[data-testid="message_text_content"][data-streaming]`、`[data-testid="receive_message"]`。
- 生成时的思考容器是 `[class*="thinking-box-root"]`（现有抓取已在排除它），历史里不保留。
- 结论：豆包进度只能实时抓；需要在一次真实生成时用只读探针锁定 live 选择器。拿不到时降级为“思考中/输出中 + 计时”，不阻塞 WorkBuddy 的完整进度。

#### 2.2 目标

- 至少 6 种状态：`等待`、`思考`、`检索`、`执行工具`、`输出`、`整理`。
- 长任务必须持续有变化：计时器 + 当前步骤 + 步骤历史；不能只有“正在思考”。
- 优先显示 harness 自己的措辞（`已处理 5m16s`、`运行校验、查看文件：main.py`），不伪造百分比。
- 进度只用于 UI：不进 `Turn.output`，不进 `transcript.md`。
- 不展示完整 CoT/推理原文，只展示步骤标题或摘要（每条 ≤ 80 字）。
- 没有进度数据时优雅降级：仍然显示计时和“仍在生成”，不能空白。

#### 2.3 统一进度模型

前后端只传一个扁平对象，字段固定：

```json
{
  "agent": "workbuddy",
  "token": "a1b2c3",
  "started_at": 1795163961.1,
  "phase": "tool",
  "label": "执行中",
  "step": "部署 B 版措辞并回归验收",
  "steps": [
    {"text": "修改、运行校验：sim_activity2.py", "count": 2, "active": false},
    {"text": "部署 B 版措辞并回归验收", "count": 1, "active": true}
  ],
  "elapsed_ms": 316000,
  "estimate": "预计消耗 0.91 ~ 16.89",
  "tip": "咖啡因已就位，开始深度思考",
  "source": "dom",
  "updated_at": 1795164277.2
}
```

- `phase` 枚举：`waiting | thinking | searching | tool | writing | finalizing | done | error`。
- `steps` 最多 5 条，旧的截掉；相同标题相邻合并为 `count`。
- `source`：`dom`（harness 真实进度）/ `fallback`（只有计时）。
- `token`：每轮唯一，用来丢弃取消/上一轮迟到的回调。

#### 2.4 抓取接口

`Adapter.ask()` 增加可选 `on_progress`：

```python
def ask(self, prompt, timeout=0, on_progress=None) -> Turn:
```

不新增线程；在原轮询循环里顺手读进度，避免 Playwright 跨线程。

**WorkBuddy**：扩展 `FRAME_STATE_JS`，在同一帧里返回：

```js
{
  id, processing, finished,
  statusText,   // .cr-agent__processing-status → "已处理 5m16s"
  estimate,     // .cr-agent__name-suffix → "预计消耗 ..."
  tip,          // [class*="_tipText_"]
  steps: [...]  // .cr-process-row → {title, active}
}
```

- 只读最后一个左帧的 `.cr-process-row`，不点开折叠面板；标题在 `header/title` 里已经够用。
- `active = row.classList.contains('cr-collapse--streaming') || row.querySelector('.animate-spin')`。
- 阶段推断：
  - 没有步骤 → `thinking`，label `思考中`
  - 有 active 步骤 → `tool`，label `执行中`，step 用该行标题
  - 有步骤但都不 active → `thinking`，label `思考中`，step 用最后一条标题
  - `finished` → `done`
- 步骤标题重复时合并计数，避免 `修改、运行校验：check_activity.py` 刷屏。
- `estimate`、`tip` 只做辅助信息，不参与阶段判断。

**Doubao**：扩展 `RECEIVE_STATE_JS` / `LOCATE_REPLY_JS`，返回：

```js
{
  replyId,        // message_content[data-message-id]
  streaming,      // message_text_content[data-streaming="true"]
  thinkText,      // [class*="thinking-box-root"] 的 innerText
  gen             // loading-container / .animate-spin
}
```

- 思考文本按行取，丢掉 `深度思考`、`收起`、`展开`、`复制` 这类壳文字；只保留活动行（`正在|搜索|浏览|阅读|分析|调用|执行|读取|整理`），最多 2 行。
- 阶段推断：
  - `gen && streaming` → `writing`，label `正在输出`
  - `gen && thinkText` 且活动行含 `搜索|浏览|阅读|检索` → `searching`，label `检索中`
  - `gen && thinkText` → `thinking`，label `深度思考中`
  - `gen` 但没有文本 → `waiting`，label `准备中`
  - `!gen` → `done`
- 豆包历史消息不保留 CoT，所以不要在完成后试图补抓；完成后的 turn 只保留步骤摘要（可选）。

**只读探针（实施前做一次）**：

- 在一次真实豆包生成时，每 1 秒抓一次 `[class*="thinking-box-root"]` 的 `innerText` + outerHTML 片段，以及 `message_text_content[data-streaming]`，连续 5-10 个快照。
- 结果写 `%TEMP%\pb_doubao_progress.txt`，确认“思考 → 检索/工具 → 输出”的真实类名和文案。
- 如果锁不到稳定结构，豆包只上 `waiting/thinking/writing` 三态 + 计时；WorkBuddy 的完整步骤时间线不受影响。

#### 2.5 后端状态通道

- `STATE` 增加 `"progress": None`（`pb_web.py:29-41`）。
- `Worker._ask()`：
  - 生成 `token = uuid.uuid4().hex`；
  - 开始时写 `{agent, phase:"waiting", label:"准备中", started_at: time.time(), token}`；
  - 传给 `ad.ask(..., on_progress=cb)`；
  - `cb` 只在 `STATE["busy_agent"] == name` 且 token 匹配时写入，合并 `updated_at`，把 `steps` 截到 5 条；
  - `finally` 清除，保证完成/异常/取消后不会残留旧进度。
- `/api/state` 已经返回整个 `STATE`（`pb_web.py:548-552`），不需要新路由；payload 控制在 2KB 内。
- 排队中的回合不写 progress；只有真正开始 `_ask` 才显示。
- `STATE["status"]` 保持现有文案，不把进度混进去，避免两套状态打架。

#### 2.6 UI 呈现

`poll()` 把 `s.progress` 一起传给 `renderPending`（`index.html:938-995`）。

`renderPending(agent, sinceTs, progress)` 改成“同一 agent 原地更新”，不要每 300ms 重建节点：

```
[spinner] 小陈 · 执行中                          5m16s
部署 B 版措辞并回归验收
✓ 修改、运行校验：sim_activity2.py
✓ 修改、运行校验：check_activity.py        ×2
预计消耗 0.91 ~ 16.89
```

- 第一行：spinner + `persona · label` + 计时（`m:ss`，不足 1 分钟显示 `Ns`）。
- 第二行：当前步骤，最多 2 行，超出省略；`thinking` 阶段没有步骤时优先显示 `tip`，再退到 harness 的 `statusText`。
- 第三部分：最近 3 条步骤；完成步骤 `✓` 灰色，当前步骤 `●` + 轻微 shimmer；重复步骤显示 `×2`。
- 底部小字：`estimate`；没有就不显示。
- 计时优先用 `started_at` 计算，其次 `elapsed_ms`，最后 `sinceTs`；这样即使某次轮询没有新进度，计时也在走。
- `phase` 颜色：`tool` 用 WorkBuddy 蓝、`thinking/searching` 用豆包绿、`writing` 用正文色；沿用现有 `--wb` / `--doubao`。
- 失败/超时：清除 live 块，走现有错误气泡；不要留下“正在思考”。
- 降级：没有 `progress` 或 `source=="fallback"` 时，保留现有“正在思考 + 秒数”；超过 60 秒追加一行 `长任务仍在处理，可点停止`（静止但可见的兜底，不伪造百分比）。
- 尊重 `prefers-reduced-motion`：关闭 shimmer/spin 动画，只保留文字变化。

CSS 新增（沿用现有深色风格）：

```css
.think.live { flex-direction:column; align-items:flex-start; gap:4px; max-width:76%; }
.think.live .tline { display:flex; align-items:center; gap:6px; }
.think.live .phase { color:#c8c9cc; }
.think.live .sec { color:#565a5f; }
.think.live .tstep { color:#dfe2e6; font-size:12px; line-height:1.55;
                     max-width:520px; overflow:hidden; }
.think.live .tstep.active { animation:pbShimmer 1.8s ease-in-out infinite; }
.think.live .thist { display:flex; flex-direction:column; gap:1px; color:#6f7276;
                     font-size:11px; line-height:1.5; }
.think.live .thist .n { color:#55585c; margin-left:4px; }
.think.live .tmeta { color:#55585c; font-size:10.5px; }
@keyframes pbShimmer { 50% { opacity:.55; } }
@media (prefers-reduced-motion: reduce) {
  .think.live .tstep.active { animation:none; }
}
```

- 完成后是否展示“过程 N 步”：可选。若做，`Turn.extra.progress` 只存步骤标题（≤20 条，不含 CoT），`load_turns` 透出后，在已完成的 `.think.done` 行加一个 `过程 11 步` 的 `<details>`；默认折叠，不打扰正文。

#### 2.7 生命周期与防串台

- 每轮 `token` 唯一；取消后旧回调晚到会被丢弃。
- 进度绑定 `frame_id` / `reply_id`；id 变化时清空 `steps`，避免把上一轮步骤带过来。
- 完成时先清 progress，再保存 turn；UI 下一帧渲染已完成回合。
- 切换会话、绑定变化、新 run 开始时清空 progress。
- 队列里等待的回合不显示进度。

#### 2.8 性能与隐私

- WorkBuddy 每 0.5s 只读最后帧的 `.cr-process-row` 标题和 3 个状态节点，约几十个元素；不做整页扫描。
- Doubao 只读最后一条 receive 和最后一个可见 thinking 容器；不遍历全部消息。
- 进度 payload < 2KB；steps 最多 5 条，每条 ≤ 80 字。
- 不保存完整 CoT，不把 `thinkText` 写进 `Turn.output` / `transcript.md`；`extra.progress` 只留步骤标题。
- 进度文本可能包含文件名/命令名，属于用户本机信息；只写本地 turn JSON，不外发。

#### 2.9 验证

7. **WorkBuddy 实时进度**：
   - 发起一个 2 分钟以上的任务；
   - 观察 `思考中 → 执行中（步骤标题） → 完成`，计时与 `已处理 m s` 对齐；
   - 中途取消，live 块立即消失，无残留。
8. **豆包实时进度**：
   - 在一次真实生成时跑只读探针，锁定 `thinking-box-root` / thinking block 选择器；
   - 验证 `深度思考中 → 检索中/正在输出 → 完成`；拿不到时验证降级形态。
9. **长等待不误判卡死**：
   - 构造 100-200 秒任务，确认计时、步骤、心跳持续变化；
   - 同时确认答案抓取不受进度读取影响（`extract` 结果一致）。
10. **不泄漏**：
    - 检查 turn JSON / transcript，`output` 中不含 `预计消耗`、`继续处理任务过程`、`已处理`；
    - `extra.progress` 只含步骤标题，不含 CoT 正文。
11. **串台/取消**：
    - 取消一轮后立刻开新一轮，旧 token 的进度不能出现；
    - 会话切换后进度清空。
12. **性能**：
    - `/api/state` payload < 3KB；
    - 进度开启时 UI 无卡顿，输入框/滚动正常。

#### 2.10 风险与边界

- WorkBuddy 的 `.cr-process-row` 是折叠的，只能拿标题，拿不到展开后的详细工具输出；这是有意的，避免把工具日志当正文。
- 豆包 live 思考结构可能随版本变化；锁不到就只上三态 + 计时，不阻塞主功能。
- 不伪造百分比/进度条；只展示 harness 真实步骤和计时。
- 不展示完整 CoT：又长又吵，还可能包含敏感内容；只展示步骤标题/摘要。
- 进度读取失败不影响回答抓取：所有进度代码都是“读不到就跳过”，不能让 `ask()` 抛错。
- 进度阶段是推断值，UI 用“思考中/执行中”这类宽泛标签，不宣称精确状态。

#### 2.11 实施顺序

- A. `STATE["progress"]` + `Worker._ask` 回调 + `Adapter.ask(on_progress)` 签名；
- B. WorkBuddy 进度提取（已有实测结构）；
- C. UI `renderPending` live 块 + CSS；
- D. 豆包进度：先只读探针锁定结构，再接入；拿不到就保留降级；
- E. 可选：完成后“过程 N 步”折叠摘要 + `extra.progress` 落盘。

Part 2 可以在 Part 1 第 1/2 步之后做（需要 frame/message 身份），与 Markdown 渲染互不依赖。进度是纯增量：`progress` 为空时 UI 完全退回现在的“正在思考”，回滚成本低。

---

## 4. 兼容与迁移

- 旧 `turn.output` 不迁移、不回填；UI 渲染器按纯文本降级，旧 run 观感不变。
- `Turn` 字段、`/api/state`、`/api/run` 结构不变；只是 `output` 内容升级为 GFM。
- transcript 新旧混排可接受；旧段落不重写。
- 不新增依赖、不改端口、不改启动流程。

---

## 5. 验证

1. **转换器离线用例**（临时 HTML 放 `%TEMP%`，不进仓库）：
   - 标准表格（表头 + 3 行）、合并单元格、单元格内 `|` 和换行；
   - 代码块（缩进、语言标记）、嵌套列表、引用、标题；
   - 带工具条的表格 → 输出无“添加到对话/放大/下载”，无 `\t`。
2. **只读实机探针**（不发送消息）：
   - 9223 / 9224 各取最后一条含表格的回答，跑新转换器；
   - 输出候选选择器/类名到 `%TEMP%\pb_dom_probe.txt`，锁定 `.cr-markdown`、Doubao 消息体、工具卡片类名。
3. **UI**：
   - 打开旧 run `20261120-170512`，0002/0004/0005 观感与现在一致（不崩、不误渲染）；
   - 用样例 GFM 验证表格、代码、列表；用 `<img onerror>`、`javascript:` 链接验证不执行。
4. **受控实发**（每个 harness 一次）：
   - 提示词要求同时输出表格 + 代码 + 三级列表；
   - 检查 turn JSON、raw、transcript、UI 四处一致；无工具栏文本、无 TAB。
5. **归属测试**：
   - 绑定会话 A，手动把客户端切到会话 B 再发；
   - 应报 `wrong_session` 且不落盘内容；或自动切回 A 后正常回答。
6. **回归**：
   - 连续 3 轮双方接力，检查无旧回答顶包、无截断、`settle_ms` 合理；
   - 表格在 UI 横向滚动，代码不换行。
7. **思考进度**：见 2.9 的第 7-12 条（WorkBuddy 实时步骤、豆包探针、长等待、不泄漏、取消串台、性能）。

---

## 6. 风险与边界

- DOM 类名会随客户端升级变化：先探针、后写选择器；失败即报错并带诊断，不静默降级。
- GFM 表达不了合并单元格/嵌套表格：合并单元格补空列，嵌套表格降级为单元格内文本；保证不丢字。
- Markdown 渲染只覆盖常用子集；不常见语法按纯文本显示。
- XSS：只用 DOM 构造 + 链接协议白名单，不拼接 innerHTML。
- 旧 run 里的表格仍是文本（当时没抓到结构），不可逆；只保证新 turn。
- 会话校验变严格后错误会更多暴露（有意为之），不再“发到错的地方也算成功”。
- 进度 DOM 会随客户端版本变化：读取失败只降级为计时，不影响回答抓取。
- 不展示完整 CoT，不伪造百分比；进度阶段是推断值，用宽泛标签。
- 合规边界不变：仍是 CDP 驱动桌面客户端，本次只改抓取与显示，不改变通道性质。

---

## 7. 实施顺序与回滚

1. 归属保护（`pb_web` + 两个 adapter 的 session 校验、回显计数）
2. `extract.py` + WorkBuddy 结构化抓取
3. Doubao 结构化抓取 + 删除整页 delta
4. UI Markdown 渲染
5. transcript 块格式 + 诊断字段
6. 思考进度：`STATE["progress"]` 通道 + WorkBuddy 进度提取
7. UI live 思考块（阶段/当前步骤/步骤历史/计时）
8. 豆包进度：先只读探针，再接入；拿不到则保留降级

每步单独提交；回滚按提交回退。第 1、2 步不依赖 UI，可先验证抓取正确；第 4 步可独立先上，旧 run 立即变好看。第 6-8 步是纯增量，`progress` 为空时 UI 完全退回现有“正在思考”。

---

## 8. 明确不做

- 不改 CDP、启动方式、端口。
- 不引入云端渲染或 CDN。
- 不自动改写旧 run / 旧 transcript。
- 不展示完整 CoT/推理原文，不伪造百分比进度条。
- 本轮研讨期间不动代码、不重启 Patchbay。
