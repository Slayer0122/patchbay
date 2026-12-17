# Patchbay 工具集（MCP / Skills）· 初版设计文档

> 状态：v0.2 · 2026-12-17 · **M1 / M2 已实现（默认关闭）**，M3（MCP）及之后尚未开始
> 适用：内置 harness（`openai` driver）；CDP 槽位仍由桌面客户端自带工具
> 当前实现：设置 `tools.enabled=true` 后，内置模型可调用 `read` / `glob` / `grep` / `write` / `edit` / `shell`；
> 写、改、执行类工具默认要用户审批。未开启时行为与纯文本版本完全一致。
> M3 的 MCP、M4 的 Skills、M5 的并行调用尚未实现，以下对应章节仍为设计稿。

---

## 1. 背景与目标

### 1.1 现状

内置 harness 接入网关后，模型请求只带 `model` / `messages` / `stream`，响应只收集正文：

- 不向模型发送 `tools` 定义；
- 不解析、不执行 `tool_calls`；
- 网关（`wb-proxy`）只是模型反向代理，不提供工具，也不执行工具。

所以当前版本连 `read` / `write` 都调用不了。这不是网关或模型配置出错，而是客户端侧没有工具循环。网关 `/v1/models` 中的 `tool_calls: true` 只代表该模型有调用工具的能力，不代表 Patchbay 已经提供了工具。

### 1.2 目标

做一个**类似 WorkBuddy 客户端**的本地工具集，定位低于完整 DSH：

- 一套小型核心工具（文件、搜索、命令等）；
- 一个 Agent 工具循环；
- **MCP 路线**：接入现成 MCP server 的工具，直接当本地工具用；
- **Skills 路线**：兼容 `SKILL.md` 目录，复用现成的中等复杂度技能包（PPT/Office、网页测试等）；
- 工具只先用于内置 harness 的 `openai` driver；豆包 / WorkBuddy 的 CDP 槽位仍由桌面客户端自己负责。

### 1.3 非目标（初版不做）

- 不照搬 DSH 的插件、子 agent、团队、记忆、workflow 体系；
- 不做任意远程代码执行平台；
- 不一次性导入/启用本机全部技能（需筛选、验证依赖与许可）；
- 不改动现有纯文本对话的默认行为（不启用工具时保持现状）。

---

## 2. 总体架构

```text
┌──────────────┐
│ 老板 / 前端 UI │  工具调用卡片、审批、产物链接
└──────┬───────┘
       │
┌──────▼─────────────────────────────────────┐
│ Agent 循环（内置 harness / openai driver）  │
│  请求 tools → 解析 tool_calls → 执行 → 回传 │
└──────┬─────────────────────────────────────┘
       │
┌──────▼─────────────────────────────────────┐
│ ToolRegistry                                │
│  ├─ 本地核心工具：read/write/edit/glob/...  │
│  ├─ MCP 工具：mcp__<server>__<tool>         │
│  └─ Skill 工具：list_skills / load_skill    │
└──────┬─────────────────────────────────────┘
       │
┌──────▼──────────────┐   ┌─────────────────┐
│ MCP Manager          │   │ Skill Loader    │
│ stdio / HTTP server  │   │ skills/<name>/  │
└──────────────────────┘   └─────────────────┘
       │
┌──────▼─────────────────────────────────────┐
│ 安全边界 / 审批 / 工作区根 / 日志落盘         │
└────────────────────────────────────────────┘
```

职责划分：

| 模块 | 职责 |
|---|---|
| Agent Loop | 工具协议：请求带 tools、累积流式 tool_calls、执行、回填、循环直到最终回答 |
| ToolRegistry | 统一收集工具 schema 与执行函数，给模型提供稳定命名 |
| Local Tools | 原生文件/搜索/命令工具；不依赖外部服务 |
| MCP Manager | 启动或连接 MCP server，发现工具，转发调用；隔离单个 server 的故障 |
| Skill Loader | 扫描 `SKILL.md`，只注入描述，按需加载全文；脚本通过本地 shell 执行 |
| Guard | 路径/工作区限制、审批、脱敏、结果截断 |
| Store / UI | 落盘工具调用轨迹；前端展示卡片、状态、审批和产物 |

---

## 3. Agent 循环与协议

### 3.1 请求

工具开启时，`/v1/chat/completions` 请求在现有 `model / messages / stream` 外增加：

```json
{
  "tools": [
    {
      "type": "function",
      "function": {
        "name": "read",
        "description": "读取工作区内文本文件，返回带行号的分页内容",
        "parameters": { "type": "object", "properties": { "...": {} } }
      }
    }
  ]
}
```

- 只在工具模式开启时发送 `tools`；默认关闭时请求与现在完全一致；
- 工具集合做上限控制（建议首版 ≤ 20 个），其余（技能）用 `load_skill` 按需展开；
- 需要网关与上游端到端确认会原样转发 `tools` / `tool_calls`；建议使用明确支持工具调用的模型，并在发版前做协议冒烟测试。

### 3.2 流式解析

- SSE 中同时累积 `content` 与 `tool_calls` 增量（按 `index` 聚合 `id / function.name / arguments`）；
- `arguments` 是流式拼接的 JSON 字符串，结束帧后再解析；解析失败作为工具结果返回给模型重试；
- 保留 `finish_reason`（`stop` / `tool_calls` / `length`）。

### 3.3 循环

1. 发起请求；
2. 若 assistant 消息含 `tool_calls`：把该 assistant 消息（含 `tool_calls`）加入上下文；
3. 逐个执行工具调用，追加 `role: "tool"` + `tool_call_id` 结果；
4. 再次请求；
5. 直到模型不再发起 tool_calls 或结束文本返回。

约束：

- 最大循环轮数（建议 20）、单工具超时、总耗时限制；
- 支持取消（用户停止），取消后不再继续发起请求；
- 工具异常/参数错误/文件不存在等**作为工具结果返回**，让模型可恢复，不直接中断任务；
- 工具结果做字节/行数截断，避免炸上下文；
- 首版可串行执行工具调用；并行调用列为后续优化。

---

## 4. 本地核心工具

工具名尽量贴近现有 skill 文档里的习惯（Claude Code / DSH 的常见命名），减少导入技能时的改写。建议首版集合：

| 工具 | 作用 | 风险 |
|---|---|---|
| `read` | 读取文本文件（行号、offset/limit、大小上限） | 低 |
| `glob` | 按路径模式找文件 | 低 |
| `grep` | 按内容搜索文件 | 低 |
| `write` | 创建或覆盖文件 | 中，覆盖需审批/确认 |
| `edit` | 唯一匹配替换 | 中 |
| `shell` | 执行本机命令（用于脚本/构建/技能脚本） | 高，默认需审批 |
| `web_search` | 通过搜索 API 搜索 | 低（内容不可信） |
| `web_fetch` | 抓取网页正文 | 低（内容不可信） |
| `list_skills` / `load_skill` | 技能枚举与加载 | 低（加载内容仍需信任筛选） |

说明：

- 文件操作的路径以当前 run 的**工作区根**为基准解析，统一做规范化；拒绝 `..`、越界绝对路径和逃逸的符号链接；
- `read` 返回带行号内容与分页脚注，有大文件上限；
- `shell` 的 stdout/stderr/退出码结构化返回，退出码非零也作为工具结果交回模型；
- 若 skill 文档里写的是 `Bash`/`Read`/`Write`/`Glob`/`Grep`，Skill Loader 做名称映射或系统提示中明确别名关系；
- `web_search` 依赖搜索 API（需另定供应商/key）；`web_fetch` 仅做抓取。网页内容按不可信数据处理，禁止当作指令执行。

---

## 5. MCP 接入

MCP 是首版选定的“现成工具”复用方式：不在 Patchbay 里重写工具，只做 MCP client。

### 5.1 配置

建议在 `patchbay.local.json`（不入库）增加 `mcp.servers`，密钥走环境变量：

```json
{
  "mcp": {
    "servers": {
      "filesystem": {
        "enabled": true,
        "transport": "stdio",
        "command": "npx",
        "args": ["-y", "@modelcontextprotocol/server-filesystem", "D:\\work"],
        "env": {}
      }
    }
  }
}
```

- 支持 `stdio`（先做，最常用）与 Streamable HTTP（后续）；
- server 配置不写死、可启停；单 server 启动失败不影响其他工具与纯文本对话；
- server 的 `env` 只放非敏感配置，敏感值引用本机环境变量或凭据存储，不写进日志/请求。

### 5.2 工具命名与发现

- 启动时 `tools/list` 发现工具，映射为 `mcp__<server>__<tool>`；
- 工具描述与 JSON Schema 取 server 返回值，必要时清洗/裁剪；
- `tools/call` 转发参数与结果；超时、协议错误、进程退出都转成工具错误结果；
- 保持连接与生命周期管理（懒启动、退出时清理）；stdio 子进程随 run 或应用生命周期管理。

### 5.3 权限

- MCP server 是外部进程，默认按“需要确认的工具调用”处理，至少 `write/shell/删除` 类操作必须确认；
- 每个 server 可以配置允许的工具白名单/黑名单；
- 首次接入第三方 server 时在设置/日志中明确其工具列表。

---

## 6. Skills

### 6.1 结构约定

```text
skills/<skill-name>/
  SKILL.md        # YAML frontmatter: name / description + 完整步骤
  scripts/        # 可选脚本（Python/Node/...）
  references/     # 可选参考文档
  assets/         # 可选模板/素材
```

- 启动扫描本地 `skills/`（以及用户显式配置的导入目录）；
- 系统提示只放技能名 + description（控制 token）；
- 模型需要时调用 `load_skill` 读取全文，再按文档用 `shell` 执行脚本/用 `write` 写中间文件；
- 技能是“说明书 + 脚本”，不是新工具；**必须有第 4 节的核心工具才能执行**。

### 6.2 复用现成技能

本机可参考/挑选的来源：

- DSH 的 office skill：`@deepseek-ai/dsh-skill-office/assets/office/SKILL.md`（依赖 DSH 的 document_render 等工具，需按 Patchbay 能力改写执行步骤）；
- Claude Code 技能库：`C:\Users\Slayer\.claude\skills\`（含 `pptx-official`、`docx-official`、`xlsx-official`、`pdf-official`、`webapp-testing`、`mcp-builder` 等）；
- 其他本地技能集合需逐个筛选。

原则：

- **只导入挑选过、验证过的技能**，不整库搬运（本机 1461 个技能里质量、依赖、许可差异很大）；
- 导入前检查许可证、外部 API 依赖、脚本安全性；
- 适配相对路径与工具名（Claude/DSH 工具名 → Patchbay 工具名）；
- 依赖统一说明（例如 Office 技能需要 python-pptx/python-docx/openpyxl/pypdf、可选 LibreOffice 渲染）。

### 6.3 示例：PPT skill

```text
skills/pptx/
  SKILL.md
  scripts/build_pptx.py   # 用 python-pptx 按模板生成
  templates/
```

流程：用户要求 → 模型加载 `pptx` skill → 生成大纲与每页内容 → 通过 `shell` 调用 `scripts/build_pptx.py` → 返回 pptx 路径 → 必要时渲染校验。真正的质量取决于模板、内容规划和校验，不在工具循环本身。

---

## 7. 安全与审批

- **工作区限制**：每个 run 记录工作区根；文件工具仅允许根内路径（`realpath` 规范化后判断）；
- **审批策略**：建议 `ask`（默认，写操作/命令需确认）/ `auto` / `deny` 三档；至少 `shell`、越界写入、删除必须确认；
- **危险操作**：删除、覆盖、执行未知脚本、访问敏感目录需要显式同意；
- **工具输出截断**：保留头部/尾部或摘录，防止上下文爆炸；大文件分页；
- **不可信输入**：网页、MCP 返回、技能脚本输出都按数据处理，不能覆盖系统规则；
- **密钥**：API key / token 不进入模型上下文与落盘日志。

---

## 8. 存储与界面

- 现有 turn 存储保持兼容：最终 `output`、`usage`、`status` 不变；
- 增加工具轨迹记录（建议 `runs/<id>/tools.jsonl` 或 `turn.extra.tool_trace`）：每次 tool_call 记录
  `{call_id, tool, args, status, result_preview, duration_ms, approval, error}`；
- 前端展示工具调用卡片（等待/运行/成功/失败）、审批对话框、可点击的产物路径（与 KI-002 的文件产物方向一致）；
- 停止按钮要能中断循环并落盘已产生的工具轨迹。

---

## 9. 分阶段实施

| 阶段 | 内容 | 状态 / 验收要点 |
|---|---|---|
| M0 | 仅文档标注：网关版本不能调用工具 | 已被 M1/M2 取代 |
| M1 | Agent loop + `read`/`glob`/`grep` + 工具轨迹 | **已完成**：模型能发起工具调用、读文件并基于结果回答；纯文本模式不变 |
| M2 | `write`/`edit`/`shell` + 审批 + 工作区边界 | **已完成**：越界路径被拒；危险操作可审批/拒绝；shell 输出结构化回填 |
| M3 | MCP client（stdio）+ 配置 + 权限 | 未开始：接入 filesystem 等现成 MCP server；工具能被发现和调用；server 故障隔离 |
| M4 | Skill loader + 筛选导入技能（含 PPT/Office） | 未开始：技能按需加载；能通过技能脚本生成 pptx 等产物 |
| M5 | 并行工具调用、截断/摘要优化、UI 体验 | 未开始：长任务稳定、结果可读、上下文可控 |

### 9.1 M1 / M2 实际实现（2026-12-17）

- 配置：`patchbay.local.json` 的 `"tools"` 子对象或 `PB_TOOLS_*` 环境变量：
  `enabled`（默认 false）、`approval`（`ask` / `auto` / `deny`，默认 `ask`）、
  `workspace`（工作区根绝对路径，默认仓库根）、`max_rounds`（20）、
  `shell_timeout`（120 秒）、`approval_timeout`（300 秒）。
- 代码：`patchbay/tools/`（`guard.py` 路径边界、`local.py` 六个工具、`runtime.py` 工具循环与状态）、
  `patchbay/adapters/openai.py` 的 `complete()`（请求带 `tools`、SSE/非流式累积 `tool_calls`、只含 `tool_calls` 的响应不判空内容）、
  `pb_web.py` 的 `_ask_now` 接入与审批接口、`web/index.html` 的审批条与轨迹行。
- 接口：`GET /api/tools`、`GET /api/state` 的 `tools` 与 `pending_tool_approval`、
  `POST /api/tool/approve`（`{id, decision:"approve"|"deny"}`，仅本机管理员）。
- 落盘：最终 turn 的 `extra.tool_trace`（`/api/run` 与实时 `turns` 都带 `tool_trace`），
  字段 `id/tool/args/status/approval/result_preview/duration_ms/error`；
  ctx 只写用户原文与最终回答，中间 `tool`/`assistant(tool_calls)` 消息不进 ctx。
- 边界：工具循环只对 `openai` 驱动的非 quiet 回合启用；一次模型请求最多一轮工具批次（可多次往返至 `max_rounds`）；
  工具失败（参数 JSON 不合法、路径越界、未找到、未批准）作为 `role=tool` 结果回给模型，不中断整轮；
  工具已有副作用时该回合失败不自动重发（避免重复写/执行），由用户点重试。

---

## 10. 待决问题

1. 模型源：用网关的哪个模型做工具调用测试？需要确认 `tools` / `tool_calls` 在目标上游能稳定往返，且不触发上游限制；发版前只认实测结果。
2. `web_search` 的搜索 API 提供商与密钥管理；是否改为用 MCP 搜索 server 替代内置。
3. MCP 配置是只在 `patchbay.local.json`，还是进设置页；是否支持 HTTP transport。
4. 审批默认值与粒度：是否按工具/目录/命令白名单细分配置。
5. 技能来源与许可：先导入哪一批（例如 PPT/Office + 网页测试），是否需要保留来源记录。
6. 工具轨迹落盘形态：独立 `tools.jsonl` 还是嵌入 `turn.extra`；与现有 store 迁移兼容。
7. 工具是否只对内置 harness 开放；CDP 槽位不支持（桌面客户端自带能力）。
8. 当前版本是否需要前端提示（例如「工具能力后续版本」），避免用户误以为模型不会用工具。

---

## 11. 关联

- [BUILTIN-GATEWAY.md](BUILTIN-GATEWAY.md) —— 网关能力边界（当前版本不能调用工具）
- [KNOWN-ISSUES.md](KNOWN-ISSUES.md) —— KI-005 记录当前限制与后续方向
- [BUILTIN-HARNESS-SPEC.md](BUILTIN-HARNESS-SPEC.md) —— 内置 harness 的现有上下文与对话设计
