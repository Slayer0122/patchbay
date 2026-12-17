# 内置 Harness v2.3 · 交接（后端 → 前端）

> 2026-12-15 · 基于 `docs/HARNESS-V2-SPEC.md` v2.3
> 后端施工步骤 1–7 已全部落地；本文件只列「前端可能应该有的功能」与后端已备好的支撑，
> 不规定界面怎么做。前端可据此自行取舍、排期。

## 一、现在是什么状态

- 当前版本为 `1.1.0-beta` 预览阶段（版本号见 `version.json` / `pyproject.toml`）。
- 本版新增：**内置反代网关（可选，默认关，见第 8 节 / `docs/BUILTIN-GATEWAY.md`）**、
  **检查更新改为读正式 Release（见第 9 节）**。
- 测试：`python -m unittest discover -s tests` 全量通过。
- 内置 harness 已支持单槽及双槽对话，能记住前文（上下文由 ctx 真源重建，`usage` 分槽统计）。
- 内置 harness 使用前需在 `patchbay.local.json` 配 `builtin`
  （`base_url` / `model` / `api_key_env`，见 `config.example.json` 与规格 §6.1）；
  密钥只从环境变量读取，不落盘、不进仓库。
- 内置 harness 是「`openai` driver + ctx 真源 + OpenAI 兼容网关」；
  网关既可以是外部自建的，也可以通过下面第 8 节的**可选内置反代网关**随 Patchbay 一起启停。
- 仍需在真实环境验收的项：真实豆包/WB 桌面客户端的拉起、绑定与同 driver 并发；真实长任务首包慢状态；
  真实 `too_long` 长对话闭环与折叠重发；真实账号经内置网关调用模型；立即更新到更高正式版。
  后端逻辑有单元测试覆盖，上述场景尚待真机端到端验证。

## 二、前端可能需要有的功能

按优先级大致排序。

### 1. 新建会话时选择每个槽位的 driver
- 两个槽位各自可以选择：**豆包桌面端 / WorkBuddy 桌面端 / 内置 harness**；
- 内置 harness 槽位不需要、也不应该要求选择客户端会话；
- 已有会话里每条 lane 实际用的 driver 应当可见（只读），并且**创建后不可改**；
  改 driver 等于换记忆，界面不提供编辑入口；
- 从父会话分叉出的子 run 继承父 run 的 driver，应置灰并说明「分叉自 XX，不能换」；
- 允许两槽选同一个客户端/同一个 driver；但两槽不能绑定同一个客户端会话（同一 `session_id`），
  界面应能给出清晰提示而不是把错误当通用失败展示。
- 现状：界面的「新建」选择器还没有 driver 选项，目前只有后端接口支持显式传 `lanes[].driver`。

### 2. 内置 harness 的配置入口
- 让用户能填写/查看三个全局配置：`base_url`（OpenAI 兼容根地址）、`api_key_env`（环境变量名，
  不是密钥本身）、`model`；超时可选；
- 配置是**全局**的，不按会话覆盖；应提示「改了要新开会话才生效」；
- 密钥不应以明文落盘或在界面回显；界面只展示「密钥来自哪个环境变量」及其是否已设置；
- 配置不存在 / 不完整时应给出可读提示，而不是让槽位静默失败。
- 现状：后端从 `patchbay.local.json` 的 `builtin` 对象或 `PB_BUILTIN_*` 环境变量读取，
  界面上没有设置面板。

### 3. 上游可用性与连接状态
- 启动后应能看到当前上游是否可达、有哪些可用模型（后端启动时做只读探测）；
- 探测失败不是错误，不阻塞使用，界面不应把它显示成严重故障；
- 使用内置 harness 的槽位，连接指示应该是「内置 harness / 正在使用」，**不能**显示成
  「客户端没开」「未绑定会话」之类 CDP 语义的状态；
- 反过来，CDP 槽位仍按原样展示客户端连接状态。

### 4. 失败时的可见处置（失败提示条）
- 每一轮失败后，界面上必须出现一条可见的失败提示（哪一侧、为什么、怎么处理），
  不能只把状态文字改掉。可考虑保留/扩展现有失败提示条；
- 可点击的处置按钮可能包括（由后端按错误类型给出，前端应逐一支持）：
  - **重试上一轮** `retry_turn`：CDP 槽位是重新读取页面（不重发），内置槽位是真的重新发一次请求；
  - **换模型重发本轮** `switch_model`：只在**内置 harness** 槽位出现；点击后需要让用户选模型，
    再用所选模型重发这一轮；CDP 槽位不出现此按钮；
  - **压缩前文并继续** `fold_now`：只在**内置 harness** 槽位且历史可折时出现；点击后先做摘要、
    写 `fold` 记录、再自动重发本轮；折到只剩最近 4 轮仍装不下时该按钮会被后端摘掉，只剩换模型；
  - **刷新页面** `refresh`、**改说法重发** `edit_prompt`（应把该轮完整原文填回输入框）、
    **打开设置** `open_settings`；
- `too_long` 的提示里应显示本轮实际字数，方便用户判断是真长还是参数问题；
- 点击任何处置按钮后必须能看到状态变化（正在重试 / 正在重新发送 / 正在压缩 / 正在读取页面…），
  不允许点击后界面毫无反应；
- 如果某次失败后端返回了新的 `message` 或 `buttons`，界面应以服务端返回为准，而不是写死一套旧映射；
- 失败不是内容：失败轮不应被当成对话正文或「上一轮回答」参与后续接力展示。

### 5. 折叠与展开前文（可逆压缩）
- 只要该会话（内置槽位）存在折叠块，界面上就应有一个**始终可见**的「展开前文」入口，
  不能随折叠次数增加而消失；
- 应能看出折叠了几个块（或至少能逐个展开），展开后模型视图逐字节还原到折叠前；
- 折叠只影响发给模型的历史视图，**原文不删**；界面不需要删除或改写任何历史消息；
- 折叠后如果用户追问，回答可能基于摘要；展开后重新生效的原文不需要用户重新发送。

### 6. 用量与账单口径（如果要展示）
- 后端能给出按槽位统计的 token 用量：有真实 token 数的轮次与缺失用量的轮次（CDP 侧）分开；
- 缺失 usage 的轮次应显示为 `unknown` 或从均值中排除，**绝不能当 0 计入**；
- 规格明确不要求在界面上显示「这一轮发了多少字」；`usage.prompt_chars` 只用于出错时提示本轮字数，
  不要把它做成常态化的长度警告或「该压缩了」的提示。

### 7. `runs/` 空间管理与清理
- 设置里应能配置两个阈值：保留天数、保留容量（GB），并能看到当前总占用与总会话数；
- 超阈值时在主界面上方给一条提示和「去清理」入口；
- 清理页应列出**可清理**的会话（标题 / 时间 / 体积），由用户多选后手动确认清理；
- 不要提供「一键按阈值自动删除」；合并中/冻结中的会话、以及最近 N 天内的会话受保护，不应出现在可清理列表里；
- 清理结果应明确反馈删了什么、释放了多少。

### 8. 内置反代网关（可选，默认关）
- 设置里提供一个**开关**：关（默认）时没有任何网关进程；打开后网关随 Patchbay 启动/停止（后端已做生命周期）；
- 开关打开后，可显示网关状态（运行中/已停止/启动失败及原因、端口、地址）、提供「打开网关面板」入口
  （面板是网关自带的完整 Web 管理界面，账号登录/模型/用量都在里面，不用重新设计）；
- 网关启用且用户未显式配置别的上游时，内置 harness 自动走本机网关；如需换模型，可在网关面板/模型清单里选；
- 提醒用户网关面板有默认密码需自行修改；网关的账号登录、签到等都发生在它自己的面板里。
  （详细接口与字段见 `docs/BUILTIN-GATEWAY.md`；后端状态见 `/api/state.gateway`、`/api/gateway`、`POST /api/gateway/toggle`）

### 9. 检查更新（面向用户的行为变化）
- 检查更新现在**只认 GitHub 正式 Release**：读 Releases 列表，跳过 draft 和 prerelease，按版本号取最大的正式 tag
  （例如正式版 `v1.1.0`）；**不再读 main 分支的 `version.json` / `pyproject.toml`**，所以 main 上先挂着的
  `1.1.0-beta` 这类预览版本不会推给正式用户；
- 版本比较语义：数字段逐段比较（1.0.10 > 1.0.9）；预发布版（带 beta/rc/alpha 等后缀或标记 prerelease）
  **不会作为更新提示**；正在用 beta 的用户，同数字的正式版发布后会提示「可升级到正式版」；
- 显示信息来自 Release 本身：版本号取 tag（去掉 `v`）、更新要点取 Release 正文里的列表项（去掉小节标题、
  「下载：…」行）、链接取 Release 页面（没有则回退 Releases 列表页）；
- 界面需要展示的字段没变：`current / latest / update / notes / url`，后端额外给了 `tag / published_at / source: "release"` 可选用；
- 「立即更新」按钮行为也改了：不再 `git merge origin/main`，而是把**最新正式 Release 的 tag** fetch 下来做 ff-only 合并
  （`git merge --ff-only <tag>`）；不会更新到 main 上的 beta 代码；本地有未提交改动、当前代码不是该 tag 的直系旧版时
  会拒绝并提示原因，不会 reset；更新成功后照旧自动重启；
- 空状态/失败：如果远端目前只有预发布版、没有正式版 Release，接口返回错误并在弹层里显示（不是显示「有新版本」）；
- 仍为只读/本地操作：`POST /api/update/check` + `/api/update/cancel` + `/api/update/apply`（仅本机管理员）。

### 10. 其他一致性
- 只使用内置 harness 的会话（没有任何客户端会话绑定）应当和普通会话一样可继续输入、有新消息、能点重试，
  不能显示成「没有绑定会话 → 只读回放」（后端已把这类会话视为有效会话，前端此前展示只读的问题已修）；
- 大模型/内置槽位的失败提示、折叠入口在页面刷新或切到历史 run 后仍然正确显示（以 `/api/run` 返回的该 run 数据为准）；
- 两槽都用内置 harness 时，模型名相同是当前全局配置的结果，不代表槽位冲突；两个槽位各自独立读写自己的上下文。

## 三、后端已备好的接口与字段（供前端对接参考）

> 这里只列「有什么」，字段语义以 `docs/HARNESS-V2-SPEC.md` 为准。

| 接口 / 字段 | 用途 |
|---|---|
| `GET /api/state` → `drivers` | 当前 run 两槽的 driver；**仅当某槽与位置默认不同时出现**，读不到按位置默认（左 `cdp:doubao`、右 `cdp:workbuddy`）。旧档案缺 `driver` 时读回固定按位置默认，不随 builtin/网关配置切换；已配 builtin 时只有**新建会话**的默认右槽为 `openai` |
| `GET /api/state` → `upstream` | 启动探测结果：`{ok, models: [...]}` |
| `GET /api/state` → `usage` | 当前 run 的用量汇总（有 usage 时才出现），按 lane 分组，含 `with_usage / unknown` |
| `GET /api/state` → `folds` | 当前 run 的活动折叠块列表；每项含 `block / lane / range / at / summary` |
| `GET /api/state` → `fail_hint` | 当前失败处置：`action / visible / message / buttons / counts_toward_breaker`，另带 `layer / kind / agent / turn_id / reason` |
| `GET /api/run?id=...` | 该 run 的 `usage`、`folds`、`fail_hint`、`turns`（turn 内带 `status / error_kind / layer / usage`） |
| `POST /api/session/new` | 建会话；`bind.lanes[]` 可显式给每个槽位 `driver`（`openai` / `cdp:doubao` / `cdp:workbuddy`）和 `session_id` |
| `POST /api/retry` | 失败处置按钮统一入口：`{run_id, turn_id, button[, model]}`；`switch_model` 不带 `model` 时返回可选模型列表，带 `model` 时用该模型重发；`fold_now` 触发折叠后重发；返回 `ok / action / status` 等 |
| `POST /api/unfold` | `{run_id, block[, lane]}`；撤销一个折叠块，返回新的 `view_sha256` |
| `GET /api/runs/stats` | 只读统计：`runs / bytes / keep_days / keep_gb / over / over_reason` |
| `GET /api/runs/gc/candidates` | 当前不受保护、可清理的 run 列表（含标题/时间/体积） |
| `POST /api/runs/gc` | `{run_ids: [...]}` 用户点名清理，后端逐条确认受保护与否并写审计 |
| `GET /api/state` → `gateway` | 内置反代网关状态：`enabled / running / owned / kind / port / url / panel_url / pid / started_at / accounts / accounts_ready / providers / error / log` |
| `GET /api/gateway` | 上面这个网关状态快照（只读） |
| `POST /api/gateway/toggle` | `{enabled: true|false}` 开关内置网关（仅本机管理员）；写回 `patchbay.local.json` 的 `gateway.enabled`，下次启动沿用；失败返回 502 + 原因 |
| `POST /api/update/check` | 只读 GitHub 正式 Release 检查更新：返回 `ok / current / latest / update / notes / url / tag / published_at / source`；不再读 main 分支的 version.json |
| `POST /api/update/apply` | `{confirm: true}` 把代码快进到最新正式 Release 的 tag（不合并 main 的 beta 代码）并触发重启；仅本机管理员 |
| `GET /api/tools` | 工具集状态快照：`enabled / approval / workspace / max_rounds / shell_timeout / approval_timeout / readonly_tools / approval_tools`（M1/M2） |
| `GET /api/state` → `tools` / `pending_tool_approval` | `tools` 同上；有工具调用等待确认时 `pending_tool_approval = {id, tool, args, run_id, lane, at}`，否则 `null`（`/api/state.runs[]` 每条也带 `pending_tool_approval`） |
| `POST /api/tool/approve` | `{id, decision:"approve"|"deny"}`；仅本机管理员；404 已超时/不存在、409 已处理；审批条由这一接口驱动 |
| 回合字段 `tool_trace` | 最终回合里 `tool_trace: [{id, tool, args, status, approval, result_preview, duration_ms, error}]`（`/api/run` 与实时 `turns` 都带；纯文本回合为 `[]`）；当前页面已渲染为小字行，前端可按需改成卡片 |

其他约定：
- 内置 harness 槽位的 `session_id` 恒为空、没有客户端会话；`/api/sessions` 对这类槽位直接返回
  `{ok: true, items: [], current: "", builtin: true}`，不会去碰 CDP 客户端；
- 后端**不会**自动切换模型、自动折叠、自动截断历史或自动按阈值删文件，这些都由用户在界面上的明确操作触发；
- 老的、没配置过 `builtin` 的 run 默认 driver 仍是 `cdp:doubao` / `cdp:workbuddy`，
  `/api/state` 不带 `drivers`，行为与改造前一致；
- 检查更新的数据源是 GitHub Releases（不是 main 分支），所以发版时必须建一个**正式** Release
  （非 draft、非 prerelease，tag 形如 `v1.1.0`）更新才会被看到；只推 main/只提版本号不会提示更新。

## 四、已知缺口 / 可能需要继续跟进

- 新建会话界面的 driver 选择、内置 harness 配置面板、runs 清理页：**前端尚未实现**；
- 两槽都选内置 harness 时，两槽用的是同一个全局 `model`，不能给两个槽位配不同模型；
- 真实 CDP 客户端上的拉起、会话绑定与同 driver 并发还没做真机验收；
- 真实网关下 `too_long` → 点「压缩前文并继续」→ 自动重发成功的完整闭环还没在真环境演过一遍（逻辑有单测）；
- 真正的 `too_long` 出口按钮里没有「新开一场」，按规格就是换模型/折叠两个出口；
- 内置反代网关尚未在真实账号上验证模型调用（需在网关面板授权/导入账号）；检查更新的「立即更新」也还没在真实有新版 Release 的情况下端到端验证过（逻辑有单测）。
