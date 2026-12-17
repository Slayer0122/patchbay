# Patchbay v1.1 迭代立项书

| 项目 | 内容 |
|---|---|
| 项目名称 | Patchbay v1.1：内置 Harness、可选内置反代网关与更新通道整改 |
| 文档版本 | 1.0 |
| 编制日期 | 2026-12-16 |
| 基线版本 | Patchbay v1.0.3（commit `7662521`，2026-12-13） |
| 当前版本 | v1.1.0-beta（Beta 预览，不开放下载） |
| 文档状态 | 已立项（开发完成，进入评审与发布准备） |
| 批准人 | 项目所有者 |
| 编制 | Patchbay 后端 / 集成 |

> 本文是 Patchbay 在 v1.0.3 基线之上启动的 v1.1 迭代的立项说明，说明本轮所有正式改动的范围、架构决策、里程碑、验收依据与风险边界。
> 历史立项书（2026-11-17）见 [PROJECT.md](PROJECT.md)，仅作沿革参考；二者冲突时，v1.1 迭代范围以本文为准。

---

## 1. 背景与立项依据

Patchbay v1.0.3 的能力是「让豆包桌面端与 WorkBuddy 桌面端轮流接力」：两个槽位分别绑定两个 CDP 客户端，上下文由客户端各自管理，Patchbay 只负责编排和落盘。

在 v1.0.3 之上，项目要继续解决的矛盾有三类：

1. **模型来源单一**：只有两个桌面客户端，无法使用 OpenAI 兼容接口上的模型；用户如果想接别的模型，只能手工搭外部网关，再由 Patchbay 去调。
2. **上下文与失败不可控**：上下文不在 Patchbay 手里，长对话无法按需压缩；失败后要么静默、要么只能干等，没有一个可执行的出口；某些失败还会被当成「成功」或把旧内容顶替成本轮输入。
3. **交付与更新通道失准**：版本处于 Beta 预览阶段，不能开放下载；应用内「检查更新」读的是 main 分支的版本号，会把 main 上尚未正式发布的 beta 版本提示给正式版用户，且「立即更新」合并的是 main 分支而不是正式发布物。

基于以上问题，项目所有者批准并推动本次 v1.1 迭代，范围覆盖内置 Harness、可选内置反代网关、检查更新整改，以及配套的前端交接、文档、测试与提交流程治理。

---

## 2. 项目目标与成功标准

### 2.1 总目标

在**不破坏原有两个 CDP 槽位行为**的前提下，把 Patchbay 从「两个桌面客户端的接力器」升级为：

> 两个槽位可各自选择不同 driver（豆包桌面端 / WorkBuddy 桌面端 / 内置模型），上下文由 Patchbay 持久化并可重建；失败可观察、可恢复；用户可选择随 Patchbay 启停的内置反代网关；应用内更新只跟随正式 Release。

### 2.2 可度量的成功标准

| 编号 | 成功标准 | 验证方式 / 现状 |
|---|---|---|
| G1 | 不配置 `builtin` / `gateway` 时，默认行为与 v1.0.3 一致：两槽仍为 `cdp:doubao` / `cdp:workbuddy`，`/api/state` 不带 `drivers`，不拉起任何网关 | 单元测试覆盖；默认启动不监听内置网关端口 |
| G2 | 内置模型可在单槽和双槽使用，多轮对话能记住前文 | 单槽及双槽模型对话已验证（含多轮上下文复述）；核心逻辑有单元测试 |
| G3 | 上下文以 append-only JSONL 为真源，视图由纯函数重建；可逆折叠，原文不删 | `tests/test_ctx.py`、`tests/test_fold.py` 覆盖；未出现截断/预算逻辑 |
| G4 | 失败可观察、可恢复：每种失败都有出口，失败不写入 ctx assistant 行，不把通知当对话；CDP 补抓、补发前 `ready()`、内置模型按计划重试 | `tests/test_decide.py`、`tests/test_failure_state.py`、`tests/test_retry.py`、`tests/test_recover_resend.py`、`tests/test_openai.py` 等覆盖 |
| G5 | 可选内置反代网关默认关闭；开启后随 Patchbay 启动/停止，自带 Web 面板可用，崩溃时子进程随父进程终止 | `tests/test_gateway.py` 覆盖；另经 HTTP 接口与异常终止场景验证 |
| G6 | 「检查更新」只跟随正式 Release，不提示 beta/draft；「立即更新」只合并正式 tag，不合并 main 的预发布代码 | `tests/test_update.py`；已对 GitHub Releases 查询验证，不把 1.1.0-beta 当更新 |
| G7 | 代码、契约、交接文档与测试齐备；可重复构建测试通过 | 单元测试全量通过 |
| G8 | 交付流程合规：Beta 标注、不开放下载、不更新 Release 压缩包；提交信息面向用户 | `version.json`、README、Release 保持 v1.0.3 资产未动；提交信息符合规范 |

---

## 3. 范围

### 3.1 范围内（In Scope）

#### A. 内置 Harness：驱动、上下文与失败模型

| 工作包 | 具体改动 | 交付状态 |
|---|---|---|
| A1 驱动与能力分层 | 新增 `openai` driver（`patchbay/adapters/openai.py`）；适配器声明 `kind` / `has_sessions` / `can_recover`；`relay.get_adapter(name, driver)` 按 `(name, driver)` 缓存；缺少会话能力的槽位跳过会话检查、不拉起 CDP 客户端；`_wb.ensure` 默认 `allow_kill=False`，不再杀掉用户正在运行的 WorkBuddy | 已实现 |
| A2 槽位与 driver 解耦 | `bind.json` 每条 lane 记录 `driver`（`cdp:doubao` / `cdp:workbuddy` / `openai`）；新建会话输入缺 driver 时按位置默认（已配 builtin 时右槽默认 `openai`），已落盘的旧档案缺 driver 读回固定按位置默认（`cdp:*`），不随 builtin/网关配置切换；两槽可任意组合，也允许同 driver；同 driver 按全局 driver 锁串行，同 run 两槽不能共用同一 `session_id`；旧档案不迁移、不改写；未配 `builtin` 默认不变 | 已实现 |
| A3 上下文真源 ctx | 新增 `patchbay/ctx.py`：`runs/<run_id>/ctx/left.jsonl` / `right.jsonl`（按位置命名），append-only；记录类型 `run` / `sys` / `msg` / `fold` / `unfold` / `fork`；`build_view()` 纯函数（C1 字节稳定 / C2 压缩可逆 / C3 只追加）；fork 前缀复制；失败轮不写 assistant 行，通知永远不进 ctx | 已实现 |
| A4 失败状态化与决策 | 新增 `Turn.layer`；`error_kind_of` / `layer_of` 兜底；新增 `patchbay/decide.py`：`plan()`（纯函数，`recover/retry/ask_user/stop/ignore` 五动作、固定五键）、`plan_safe()`、`breaker_limit()`、`retry_target()`；`plan()` 异常时降级为 `ask_user`；熔断按层分级，`auto_stop.reason` 带 layer/kind；取消归 `user/cancelled`，不计熔断；空内容/空成功判 `upstream/server_error`；失败轮写 `extra.incomplete` 元数据，成功轮清除 | 已实现 |
| A5 失败出口与重试分叉 | CDP：capture 失败（timeout / extract_failed）先自动补抓，补到改判 `ok` 并清 `incomplete`，期间界面显示「正在重新读取页面…（最多 8 秒）」；`client_unavailable` 先 `ready()` 拉起再重试，失败给 `ask_user`。openai：按 1s/2s/4s 退避重试，429 处理，`too_long` 不自动重试；`retry_turn` 按 driver 分叉（CDP `recover`、openai 真重发 `resend`）；失败接力取原 turn.prompt，不拿旧输出顶替 | 已实现 |
| A6 折叠 / 展开与换模型 | `fold_now`：固定 4 段模板 + 独立 LLM 摘要（取 `builtin.model`，不带 persona/role_guard/auto_guard）；仅折当前 epoch 最早连续一段，不跨 sys/已有 fold、保留最近 4 轮及未回答最新消息；按 `usage.prompt_chars` 折到剩余 ≤50%；写 `fold` 记录（含 `extra.fold_reason="too_long"`），原文不删；成功后自动重发本轮；摘要失败不写 fold、不重发并报 upstream 错误；无段可折时摘掉 `fold_now` 按钮只留换模型；`unfold` 追加记录，视图逐字节还原（`POST /api/unfold`）；`switch_model` 先查 `/models` 列表，带 `model` 时用所选模型重发并记 `extra.model`（仅 openai） | 已实现 |
| A7 用量与运行数据治理 | `usage` 分 lane 汇总：`total / with_usage / unknown`，缺失 usage 的 CDP 轮次记 `unknown`、绝不当 0；`prompt_chars` 记每轮体量；turn 视图、`/api/state`、`/api/run` 带 usage；`GET /api/runs/stats`（只读不落盘）、`GET /api/runs/gc/candidates`、`POST /api/runs/gc`（只接受用户点名 `run_ids`，保护 merged/frozen/disputed 及 7 天内 run，逐条审计写 `runs/_gc.log`）；新增配置 `PB_RUNS_KEEP_DAYS`（90）、`PB_RUNS_KEEP_GB`（2）、`PB_RUNS_PROTECT_DAYS`（7） | 已实现 |
| A8 前端配套的最小后端支撑与交接 | 现有页面调整：失败条渲染 `plan()` 的 `buttons`，折叠条「展开前文」常驻，内置槽位连接指示与模型显示、`syncLinks` 不向 `openai` 槽问会话，只含内置槽位的 run 不再误判只读；其余前端能力（新建时 driver 选择、设置面板、失败 UI 完善、runs 清理页）以 [HANDOFF-FRONTEND.md](HANDOFF-FRONTEND.md) 交接给前端实现 | 后端接口与交接文档已交付；部分前端功能待实现 |

#### B. 可选内置反代网关

> 说明：v2.3 规格 §1.5 原定「网关不内置、不托管」；2026-12-16 项目所有者与前端评审后，**变更为可选内置、默认关闭**，以本节、[BUILTIN-GATEWAY.md](BUILTIN-GATEWAY.md) 与后续更新为准。

| 工作包 | 具体改动 | 交付状态 |
|---|---|---|
| B1 内核选型与引入 | 选用开源 `cty1735/wb-proxy`（MIT，Python 3.9+、仅标准库），把运行时 `wb_*.py`、`dashboard.html`、`pricing/pricing.json`、`docs/notices.md`、`LICENSE` 纳入 `patchbay/gateway_core/`，不改内核行为；不含其便携 Python 运行时、测试与安装脚本；保留上游 `LICENSE` 并在 `THIRD_PARTY_NOTICES.md` 记录来源、版本（2026-11-25 main，内核标识 `wb-proxy/1.7.16`）与取用范围；同步更新根 `NOTICE` | 已实现 |
| B2 开关与生命周期 | 新增 `patchbay/gateway.py`：默认 `gateway.enabled=false`，关闭时完全不启动、不占端口、不访问网络；开启时在 Patchbay 启动流程中先以子进程拉起内核（仅 `127.0.0.1`，隐藏窗口），等 `/health` 就绪后再做上游模型探测；`/api/state`、`/api/gateway`、`POST /api/gateway/toggle` 提供状态与开关（仅本机管理员），开关写回 `patchbay.local.json`；退出/Ctrl+C/自重启时停自己拉起的子进程；Windows Job Object（KILL_ON_JOB_CLOSE）保证父进程异常终止时子进程一并退出；端口已有健康外部实例则复用、不拉起，也不结束外部实例；数据目录 `.runtime/gateway/{accounts,usage,catalog,gateway.log}` 不入库 | 已实现 |
| B3 面板与模型路由 | 保留内核自带完整 Web 面板（`panel_url = http://127.0.0.1:<port>/`，默认密码 `admin`），账号登录/模型/用量/日志由面板提供；网关空账号池下 `/v1/models` 返回路由模型清单（实测 33 项，含 `route/*`）；实际供应商模型调用需在面板中授权/导入账号 | 已实现；真实账号调用待授权验证 |
| B4 内置 Harness 自动衔接 | `upstream.settings()` 在内置网关启用且未显式配置其他 `builtin.base_url` 时，自动指向 `http://127.0.0.1:<port>/v1`；`builtin.model` 仍需配置；若显式配了外部 `base_url` 则尊重外部配置；`store._builtin_configured` 在内置网关启用时视为已配置，默认右槽可使用 `openai` | 已实现 |
| B5 配置与文档 | `config.example.json` 增加 `gateway` 示例；新增 `docs/BUILTIN-GATEWAY.md`；README 功能表/配置表/文档索引更新；`docs/HANDOFF-FRONTEND.md` 增补前端需提供的开关、状态、面板入口等 | 已实现 |

#### C. 检查更新整改

| 工作包 | 具体改动 | 交付状态 |
|---|---|---|
| C1 数据源迁移到正式 Release | `pb_web.py` 不再读 main 分支的 `version.json` / `pyproject.toml`；改为读 GitHub Releases 列表（并回退 `/releases/latest`），过滤 `draft`、`prerelease` 及带 beta/rc/alpha 等后缀的 tag，按数字版本号取最大正式 tag；新增 `REPO_SLUG` 常量 | 已实现 |
| C2 版本语义与提示 | 数字段逐段比较（1.0.10 > 1.0.9）；远端预发布永不提示为更新；正式版更高才提示；本机为 `x.y.z-beta`、远端出现同数字正式版时提示可升级转正；远端只有预发布时报错而不误报更新；更新要点由 Release 正文解析并过滤标题/「下载：」行；接口响应增加 `tag / published_at / source:"release"`（兼容原 `current/latest/update/notes/url`） | 已实现 |
| C3 立即更新安全边界 | `/api/update/apply` 改为：先查最新正式 Release → fetch 其 tag → 校验当前 `HEAD` 是该 tag 祖先 → `git merge --ff-only <tag 的 commit>`；不合并 main 上的 beta 代码；本地有未提交改动或非直系旧版时拒绝并提示，不 reset；成功后自动重启 | 已实现 |
| C4 文档同步 | README / MANUAL / RELEASE 的「检查更新」与发版说明从「读 version.json / UPDATE_URLS」改为「读正式 Release / REPO_SLUG」，发版清单强调必须建非 draft、非 prerelease 的正式 Release | 已实现 |

#### D. 交付治理与文档

| 工作包 | 具体改动 | 交付状态 |
|---|---|---|
| D1 规范与 Beta 策略 | Beta 标注：三处版本号统一 `1.1.0-beta`，`version.json` 五条用户可读 notes，README 顶部声明不开放下载；GitHub Release v1.0.3 与 `patchbay-v1.0.3.zip` 保持不动、不新建 Release/tag；提交信息按《Patchbay 提交规范》（用户视角、无步骤号/用例编号/测试数字），过程性提交在发布前整理为三件事（功能、文档、发版） | 已实现（Release 未动） |
| D2 交接与说明文档 | `docs/HANDOFF-FRONTEND.md`（状态、前端待办、接口字段、已知缺口）；`docs/BUILTIN-GATEWAY.md`；`docs/HARNESS-V2-SPEC.md` v2.3（内置 Harness 权威规格）；本文《v1.1 迭代立项书》；README 文档索引 | 已实现 |
| D3 自动化验证 | 测试目录共 13 个测试文件，覆盖 ctx/能力分层/槽位/决策/失败/重试/恢复/折叠/网关/更新等（单元测试覆盖）；全量通过 | 已通过（2026-12-16） |

### 3.2 范围外（Out of Scope）

- **不自动**换模型、不自动折叠/摘要、不自动截断上下文、不自动按阈值删除 runs；这些只能由用户在界面上的明确操作触发。
- 不设上下文长度上限或预算保护；超限交给上游报错，再由用户选择 `switch_model` 或 `fold_now`。
- 不实现记忆系统（Provider/召回/推理）、不做 RAG/向量库、不做第三条 lane、不做跨机分布式、不做全自动多 agent 蜂群。
- 不将反代网关做成默认开启或 LAN/公网服务；不代用户登录/签到/管账号；不保证第三方上游接口长期可用。
- 不修改旧 run 的历史绑定与 driver；旧档案缺 driver 读回固定按位置默认（`cdp:*`），不因后来配置 builtin 或启用网关而切到 `openai`（不迁移、不改写旧文件；如需用内置模型请新建会话）。
- 不改 v1.0.3 的 Release 与安装包；本版本不开放下载，只以 Beta 预览存在。
- 前端界面（新建时 driver 选择、内置模型/网关设置面板、失败 UI 细化、runs 清理页等）由前端负责人实现；后端只交付接口、字段与交接说明。
- 不承诺替代 CDP 客户端自身的上下文或模型管理能力；CDP 槽位与 `openai` 槽位各自管理各自上下文。

---

## 4. 总体方案与关键架构决策

### 4.1 总体架构

```
                         ┌────────────────────────────────────────────┐
 用户（本机 UI）/ 组长 ──▶│ pb_web.py：STATE / RUNS / 两条 lane / 编排   │
                         │   └─ decide.plan()：失败处置唯一入口          │
                         └──────────┬─────────────────────┬───────────┘
                                    │                     │
                    ┌───────────────▼──────┐   ┌──────────▼───────────┐
                    │ openai driver         │   │ cdp driver           │
                    │ ctx 真源 + build_view │   │ 豆包/WB 客户端管理上下文│
                    │ 失败状态/重试/折叠     │   │ 失败补抓 / ready      │
                    └───────┬───────────────┘   └──────────────────────┘
                            │ HTTP /v1/chat/completions
              ┌─────────────▼─────────────────────────────┐
              │ 可选内置反代网关（默认关，子进程，127.0.0.1） │
              │ wb-proxy 内核 + 自带 Web 面板                │
              │ WorkBuddy / Qoder / Trae / 免费源账号池      │
              └────────────────────────────────────────────┘
```

### 4.2 关键决策

| 决策 | 结论 | 理由 |
|---|---|---|
| 槽位与 driver 的关系 | 槽位（左/右）固定两个；driver 每场会话创建时选定、之后不可改；两槽可任意组合、允许同 driver，按 driver 全局串行 | 左右等价；避免两个槽操作同一 CDP 页面或同一上游并发打架 |
| 上下文真源 | 独立 append-only `ctx/*.jsonl`，`build_view()` 纯函数；`turns/` 仅审计日志 | 前缀稳定、可回放、可折叠可撤销；不把展示层当模型输入 |
| 失败模型 | 失败不是内容：不写 ctx assistant 行、不把 `incomplete` 当消息；`layer` 决定处置，统一经纯函数 `plan()`；失败接力取原 prompt | 避免失败通知污染上下文、旧输出顶替本轮、UI 与后端各自一套映射 |
| 折叠/展开 | 仅用户点名触发；只折最早一段、保留最近 4 轮与最新未回答消息；写 `fold` 不删原文；`unfold` 追加记录恢复视图 | 解决 `too_long` 的真实出口，同时不引入自动摘要与不可逆截断 |
| 网关是否内置 | **可选内置、默认关闭**：采用 cty1735/wb-proxy 内核（MIT），以子进程随 Patchbay 启停；保留自带 Web 面板；只绑 127.0.0.1；不结束外部实例 | 用户不必另装网关；关闭即零额外进程、行为与旧版一致；降低上游风险影响面 |
| 更新通道 | 应用内检查更新与自动更新只认 **GitHub 正式 Release**，不读 main 分支版本；按正式 tag 快进合并 | 避免 main 上的 beta/预览版本被推送给正式用户；更新内容与发布物一致 |
| 交付节奏 | Beta 预览（1.1.0-beta）不开放下载、不动既有 Release；前端与后端分工，按交接文档对接；提交按规范、发布前一并整理 | 控制发布风险，符合项目所有者与前端评审意见 |

---

## 5. 里程碑

| 阶段 | 时间 | 交付内容 | 状态 |
|---|---|---|---|
| M0 基线 | 2026-12-13 | 上游 Patchbay v1.0.3，作为本次迭代起点 | 完成 |
| M1 规格与数据模型 | 2026-12-13 ~ 12-14 | Turn 用量/失败字段；内置 Harness 架构规格 v2.1 / v2.2 / v2.3 定稿 | 完成 |
| M2 内置 Harness 实现 | 2026-12-13 ~ 12-16 | ctx、能力分层、槽位解耦、错误模型、OpenAI 驱动、失败状态化、补抓与重试分叉、fold/unfold、runs 治理、同 driver 串行、前端基础适配与测试 | 完成 |
| M3 v1.1 文档与 Beta 版本 | 2026-12-16 | 前端交接文档、README Beta 提示、版本号 `1.1.0-beta`、更新说明 | 完成 |
| M4 可选内置反代网关 | 2026-12-16 | 选型 wb-proxy；引入内核与许可声明；生命周期/开关/面板/API/文档/测试 | 完成 |
| M5 检查更新整改 | 2026-12-16 | 改读正式 Release、版本语义、按正式 tag 更新、文档与测试 | 完成 |
| M6 发布前联合评审 | 待定 | 前端功能完成、真实环境验证、正式发布评审 | 未开始 |

> 本次迭代按用户可见功能拆分提交，提交信息遵循项目《提交规范》；Beta 期间不新建 tag / Release、不更新既有安装包。

## 6. 验收标准与当前验证状态

### 6.1 验收标准（功能性）

| 编号 | 验收项 | 判据 |
|---|---|---|
| AC-01 | 默认不回归 | 不配 `builtin`/`gateway` 时两槽仍 `cdp:doubao` / `cdp:workbuddy`，`/api/state` 无 `drivers`，不拉起网关；老 run 行为不变 |
| AC-02 | 内置模型可用 | 两槽均可选 `openai`；只靠内置驱动能多轮记忆上下文（两轮后能回答上一轮信息）；`usage` 可统计；空成功判失败并可重试 |
| AC-03 | 上下文约束 | `build_view` 两次 sha256 相等（C1）；`fold` 后 `unfold` 逐字节还原（C2）；JSONL 半行可加载且不改写（C3）；fork 前缀一致（C4） |
| AC-04 | 失败可观察可恢复 | 每种失败有可见出口或自动动作；失败轮 ctx 无 assistant 行、无通知文本；`retry_turn` 按 driver 分叉（CDP 不重复发送、openai 真重发）；`too_long` 给「换模型重发 / 压缩前文并继续」两真按钮；无段可折时只留换模型 |
| AC-05 | 槽位与并发 | 两槽可任意组合；同 driver 并发串行、各自会话不串话；同 run 两槽不能同一 `session_id`；跨 driver 不互相阻塞 |
| AC-06 | 运行数据治理 | `usage` 中缺 usage 记 `unknown` 不计 0；`runs` 统计只读、调用两次不改文件；GC 只删用户点名且不受保护的 run，写审计，不自动删除 |
| AC-07 | 可选内置网关 | 默认关且不启动、不占端口；开启随 Patchbay 启动（等待健康）、可查状态/切换开关、开关持久化；`/health`、Web 面板、`/v1/models` 可用；退出与强杀父进程时子进程一并结束；不结束外部实例、不重复拉起；MIT 来源与许可声明齐备 |
| AC-08 | 更新通道 | 只读正式 Release，跳过 draft/prerelease/beta tag；按语义取最大正式版本；beta 不作为更新提示；beta 用户可获同数字正式版转正提示；`/api/update/apply` 只合并正式 tag 且不破坏本地改动（脏工作区/非直系拒绝） |
| AC-09 | 文档与交付 | README、MANUAL、RELEASE、HANDOFF、BUILTIN-GATEWAY、立项书与本变更台账齐全；版本为 `1.1.0-beta`；Release 资产未动；提交信息符合规范 |

### 6.2 验证范围与当前状态

| 验证项 | 验证方式 | 状态 |
|---|---|---|
| 单元测试全量 | `python -m unittest discover -s tests` | 通过 |
| 内置模型对话与上下文记忆 | 单槽及双槽模型对话；多轮上下文复述 | 已具备（核心逻辑有单元测试） |
| 内置反代网关开关与生命周期 | 默认关闭不占端口；启用后随 Patchbay 启动、健康检查、状态/开关、退出清理 | 已具备（含子进程与异常终止场景） |
| 内置反代网关 Web 面板与模型清单 | 面板可访问；`/v1/models` 返回路由模型清单 | 已具备（空账号池） |
| 检查更新数据源与版本语义 | 只认正式 Release；跳过 draft/prerelease/beta；版本比较 | 已具备（单元测试与 GitHub Releases 查询） |
| 真实 CDP 客户端全链路 | 真实豆包 / WorkBuddy 客户端的拉起、绑定、同 driver 并发 | 待真实环境验收 |
| 真实账号经内置网关调用模型 | 在网关面板登录/导入 WorkBuddy/Qoder/Trae 账号后调用 `/v1/chat/completions` | 待真实账号验收 |
| 真实 `too_long` 全闭环 | 长对话触发 `too_long` → `fold_now` → 重发成功 → `unfold` | 待真实网关验收 |
| 立即更新到更高正式版 | 远端出现高于本机的正式 Release 后执行检查更新 → 立即更新 | 待正式发布会话验证 |

## 7. 角色与职责

| 角色 | 主要负责人 | 职责 |
|---|---|---|
| 项目所有者 / 产品决策 | 项目所有者 | 需求拍板、范围与优先级、版本发布与风险接受、最终验收；本立项批准 |
| 后端与集成 | Patchbay 后端维护 | 内核选型、后端实现、测试、接口与数据契约、文档、合规声明；不代前端做界面 |
| 前端与交互体验 | Patchbay 前端维护 | 新建会话 driver 选择、内置模型/网关设置面板、失败提示 UI 完善、runs 清理页、网关面板入口；按 HANDOFF 对接 |
| 发布执行 | 项目所有者 / 发布负责人 | 正式 Release 建立（非 draft、非 prerelease）、正式版本号与 notes、安装包上传；Beta 期间不执行 |
| 第三方内核 | cty1735/wb-proxy（MIT） | 提供 wb-proxy 反代内核与 Web 面板；Patchbay 未修改其行为，按 MIT 署名使用 |

---

## 8. 依赖、配置与数据边界

### 8.1 运行依赖

- Python ≥ 3.10（目标 3.12；最低 3.10）。
- `requests>=2.28`（`openai` driver 的 HTTP 客户端）。
- 可选：真实 CDP 客户端（豆包桌面端 / WorkBuddy 桌面端及其调试端口 9224/9223）、Playwright 等原有依赖。
- 可选内置反代网关内核：Python 标准库即可（在 `patchbay/gateway_core/` 内随 Patchbay 分发，不要求单独安装第三方包）。

### 8.2 配置

| 配置 | 默认值 | 说明 |
|---|---|---|
| `builtin.base_url` | 空 | OpenAI 兼容上游地址；内置网关启用且未显式配置时自动取 `http://127.0.0.1:<gateway.port>/v1`（显式外部地址优先） |
| `builtin.api_key_env` | `PATCHBAY_LLM_KEY` | 存放密钥的环境变量名（不是密钥本身）；密钥不落盘、不进日志 |
| `builtin.model` | 空（必填） | 模型 id，原样透传；可来自网关 `/v1/models` 的清单 |
| `builtin.timeout` | 900 | 上游超时秒数 |
| `gateway.enabled` | `false` | 是否启用内置反代网关；关闭时不拉起 |
| `gateway.port` | `8788` | 内置网关本地端口（只绑 127.0.0.1） |
| `gateway.data_dir` | `.runtime/gateway` | 网关运行数据（accounts / usage / catalog / gateway.log） |
| `PB_RUNS_KEEP_DAYS` / `PB_RUNS_KEEP_GB` / `PB_RUNS_PROTECT_DAYS` | 90 / 2 / 7 | runs 保留提示阈值与保护期；不参与自动删除 |

> 环境变量均以 `PB_` 前缀覆盖本地配置：`PB_GATEWAY_ENABLED`、`PB_GATEWAY_PORT`、`PB_GATEWAY_DATA_DIR`、`PB_BUILTIN_*` 等。

### 8.3 数据与隐私边界

- 对话上下文真源：`runs/<run_id>/ctx/left.jsonl`、`right.jsonl`（仅内置 driver 槽位产生；CDP 槽位不产生）。`turns/`、`bind.json` 为审计与绑定信息。
- 内置网关运行数据：`.runtime/gateway/`（账号凭据、用量、目录缓存、日志等），全部留在本机且被 `.gitignore` 忽略。
- 密钥仅在环境变量，不进配置明文、日志、仓库或网关文档。
- 所有运行数据、`.runtime/`、`runs/`、`patchbay.local.json`、缓存等永不提交。

---

## 9. 风险登记与合规

| 风险 | 表现 / 影响 | 缓解与责任 |
|---|---|---|
| 第三方反代上游政策与稳定性 | wb-proxy 依赖 WorkBuddy/Qoder/Trae 的订阅或客户端接口，非官方 API；上游可能收紧识别、限流、封号，接口变更可致失效 | 默认关闭；启用前用户知情；只在本机回环运行；不代登录/不收集凭据到本仓库；风险由使用者承担并在 `BUILTIN-GATEWAY.md`/`NOTICE` 声明；上游失效时可按 B1 许可边界替换/降级 |
| MIT 许可合规 | 分发未保留版权许可或未声明来源 | `gateway_core/LICENSE` 保留原文，`THIRD_PARTY_NOTICES.md` 记录来源/版本/范围，根 `NOTICE` 同步声明 |
| 长上下文与隐私/成本 | 每轮全量发送历史；将对话全文发给所选上游；长对话 token 费用上升；数据可能出本机 | 不设自动截断（用户决定）；启动前告知 `builtin` 上游配置；`usage` 记录每轮体量；由用户选择模型与网关；不强制开启 |
| 上下文超限（too_long） | 上游拒绝；对话看似「卡死」 | 不自动折叠/不自动换模型；给两个真按钮 `switch_model` / `fold_now`；摘要失败不写 fold、不重发；折到不能再折只留换模型；原文可展开 |
| 摘要语义漂移 | 折叠后摘要可能丢失细节，回答质量下降 | 只折最早段、保留最近 4 轮及最新问题；原文不删；「展开前文」始终可见并逐字节还原视图；不自动折叠 |
| CDP 选择器 / 客户端更新 | 桌面客户端改版导致抓取失败、超时、空内容 | 失败归类为 `capture` 并自动补抓；补不到给出口；默认不杀运行中客户端；真实 CDP 端到端待验证，发布前按验收表实跑 |
| 更新通道依赖 Release 纪律 | 只推 main / 只打 tag 而没建正式 Release，用户看不到更新；或误建预发布导致筛选异常 | 文档强制发版清单；过滤 draft/prerelease/tag 后缀；Beta 提示不开放下载；错误提示明确 |
| 并发与串话 | 两槽同 driver 同时操作同一 CDP 页面 | 按 driver 全局串行锁；同 run 禁止两槽同一 `session_id`；单元测试覆盖并发串行；真实 CDP 并发仍待真机验证 |
| 版本/文档不一致 | 旧文档仍写「不内置网关」「读 version.json」「UPDATE_URLS」 | 本立项书明确旧 SPEC 该条已变更；README/MANUAL/RELEASE/HANDOFF 已同步；后续变更按文档优先级更新 |
| 版本历史分歧 | 协作方可能基于不同历史基线开展工作，导致合并冲突 | 以正式发布分支为基线统一检视与合并，变更前同步对齐 |
| 前端尚未完成导致体验缺口 | 新建 driver 选择、配置面板、清理页等尚待实现 | 后端先交付接口与 `HANDOFF-FRONTEND.md`；前端按计划排期；Beta 期间不开放下载，不形成对外承诺 |

---

## 10. 文档关系与变更控制

| 文档 | 定位 | 权威范围 |
|---|---|---|
| [HARNESS-V2-SPEC.md](HARNESS-V2-SPEC.md) v2.3 | 内置 Harness 架构规格 | driver、ctx、失败模型、出口、验收；**网关不内置的旧表述已由本立项与 BUILTIN-GATEWAY 变更覆盖** |
| [BUILTIN-GATEWAY.md](BUILTIN-GATEWAY.md) | 可选内置反代网关说明 | 开关、生命周期、接口、合规、风险 |
| [HANDOFF-FRONTEND.md](HANDOFF-FRONTEND.md) | 后端→前端交接 | 前端功能清单、接口字段、已知缺口 |
| [RELEASE.md](RELEASE.md) / [DEV-WORKFLOW.md](DEV-WORKFLOW.md) / 提交规范 | 发版与提交流程 | 版本号三处一致、正式 Release、提交粒度与信息规范 |
| [MANUAL.md](MANUAL.md) / README | 用户使用与配置说明 | 命令、配置项、排障、限制 |
| 本文（CHARTER-V1.1.md） | 立项范围与验收基线 | 迭代目标、范围、里程碑、角色、风险；与旧 PROJECT.md 冲突时以本文为准 |

- 变更控制：任何范围/架构/验收标准变化应更新本文并注明版本与日期；提交按《Patchbay 提交规范》一条一件事，功能、文档、发版分离；发版提交只含三处版本号（`pyproject.toml`、`version.json`、`pb_web.py` 的 `FALLBACK_VERSION`）。
- Beta 策略：`1.1.0-beta` 仅预览；不开放下载、不新建/更新 Release 压缩包；仅发正式 Release 才对外；发版前清单见 `RELEASE.md`。
- 发布控点：网关、检查更新与文档已完成开发并提交；对外推送与正式发版前按 `RELEASE.md` 评审确认。

---

## 11. 遗留事项与后续计划（截至 2026-12-16）

1. **整合验收**：前端完成后进行联合评审与正式发布评审。
2. **前端实现**：前端按 `HANDOFF-FRONTEND.md` 完成新建会话 driver 选择、内置模型/网关设置入口、失败 UI 细化、runs 清理页与网关面板入口；后端字段已备。
3. **真实环境验收**：真实豆包/WorkBuddy 客户端的拉起、绑定与同 driver 并发；长时间首包慢状态；真实 `too_long` → `fold_now` 全闭环。
4. **网关账号验证**：在内置网关自带 Web 面板登录/导入真实账号后，验证 WorkBuddy/Qoder/Trae 模型调用、改默认密码（`admin`）、关闭/重启后的账号与数据保留。
5. **更新通道验证**：在出现更高的正式 Release 时执行一次「检查更新 → 立即更新」，验证只取正式 tag、重启后版本正确；预发布 Release 不被误选。
6. **正式发布准备**：完成前端与实跑后，按 `RELEASE.md` 评估是否将版本升为正式号、建正式 Release、上传 zip；Beta 阶段不开放下载。

---

## 12. 参考文档

- [PROJECT.md](PROJECT.md)（2026-11-17 初版立项书，历史沿革）
- [HARNESS-V2-SPEC.md](HARNESS-V2-SPEC.md)（内置 Harness v2.3 架构定稿）
- [BUILTIN-GATEWAY.md](BUILTIN-GATEWAY.md)（可选内置反代网关）
- [HANDOFF-FRONTEND.md](HANDOFF-FRONTEND.md)（后端→前端交接）
- [DEV-WORKFLOW.md](DEV-WORKFLOW.md)（开发与提交规范）
- [RELEASE.md](RELEASE.md)（发版清单）
- 项目《提交规范》（提交环节单独成文）
