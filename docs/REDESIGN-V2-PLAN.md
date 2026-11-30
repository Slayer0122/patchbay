# Patchbay V2 简化重制 · 实施方案（v1.1，定稿＋补漏，可派工）

> 依据 REDESIGN-V2-SPEC.md v1.0（R-V2-1~7 优先于第 2 节；3.3.1 净删清单）；FORK-MERGE-SPEC.md 只查不改；FORK-MERGE.md 只读。
> 小陈 2026-11-30 晚核过方向稿（翻车三处全认可并各补一点；六件事核证结论、三个重点结论并入下文），小林整合执笔升 v1.0。
> 行号为 2026-11-30 现文件实测；探针数据在 `.runtime/probe_v2_sidebar.json`。
> **v1.1（2026-11-30 深夜，复核后补漏）**：工程部整批落地后复核发现——SPEC D1「侧边栏只列 patchbay 会话」在 v1.0 方案里只写了"parent_id 过滤＋私聊独立项"，漏了"删掉小林/小陈两列 harness 原始会话"，工程部据此实现，侧栏仍是三段列表。已由 `8a51dd6` 补齐（见五章）。本条计入方案漏项，不计工程部跑偏。
> 硬约束：绝不动 Doubao.exe；W4.6 守卫（pb_web.py:307）保留；不引入 SPEC 外字段/状态；每项独立可回滚；PB_FORK=0 满足 E5a。
>
> **派工形态（老板 2026-11-30 拍板，二次更新）：工程部以 1M 上下文＋满思考强度一次性做完，取消一任务一 commit；终末验收委托小林＋小陈执行。** 随之调整：① V4（净删+重写）、V6（注入/解析/剥离/判停）的原子分组仍保留——正确性约束不是流程，拆开分别死锁/从众停；② 三项原始数据抽查为验收必查项（转发 prompt 无"【交接】"、merge 记录含 summary 与 fallback 标记、并发 10 同 sid 只 1 成功），UI 走查看不见这三类静默错；③ 建议 3–4 个粗 commit（基础 V1+V2 / 分支 V3 / 合并 V4 / 清理+自动 V5V6V7）保块级回滚，待老板确认；单 commit 则"每项独立可回滚"视为放弃，验收任一项不过=整批返工。
> **验收分工**：小陈核原始数据（auto.jsonl/votes 推导、merge 记录 schema 与 fallback、发给模型的 prompt grep 无 lane 名、转发文本无标记、并发 409 计数、合并前后 pid/boot_at、E7/E7b、净删 grep、旧 run 兼容）；小林走真实客户端 UI/E2E（V2 清单：选择器创建+占用置灰、侧栏投影/重命名/只读回放、分支 footer+每列输入+双发展开条、合并连续性+总结块、顶栏精简+刷新重绑、帮助、E5a 关开关行为）＋三项静默抽查的 UI 侧复核。验收依据＝本方案 V8 表＋SPEC §5；不过带原始证据退工程部。1.0 推送门槛其余不变（验收通过→档案入库→推 main+tag v1.0.0）。

## 一、改动面总览

| 文件 | 改什么 [任务] |
|---|---|
| **pb_web.py** | 抽 `_create_session(bind, topic="")`；`on_start` 907 / `/api/start` 2295 与新增 `/api/session/new` 共用，**两入口都先过 `_authoritative_block` 307**（忙→409 runs_active）；占用检查→就绪→建 run [V1] |
| | 模块级 `CREATE_LOCK`：串行化 检查→建目录→写 bind→登记 RUNS；失败 rmtree 本次新建目录 [V1] |
| | `/api/sessions` 2123：顺带下发占用映射 `(lane,session_id)→run_id`，由 list_runs 计算、不新增存储；只读不拉起 [V1] |
| | `on_new` 1184：删 1191–1193 自动复盘触发；守卫 307 不动 [V5] |
| | `on_retro` 1641、`/api/retro` 2340、`("retro",…)`、`relay.retro_prompt` 34：**整段删除** [V5] |
| | `/api/bind` 2240：**整段删除**，检测并入刷新（走既有 `/api/open` 2316，W4.5 守卫 2324）[V5] |
| | `/api/memory` GET 2170 / POST 2272、`memory.ensure()` 2689、import 23：**整段删除**；`patchbay/memory.py` 整文件删 [V6] |
| | `_review_prompt` 1789 / `_parse_review` 1800 / `_judge_reviews` 1813 / `on_dispute` 1971 / `("review",…)` 分支 / `on_merge` 1890 内两路 `ev.wait()` / `/api/dispute` 2395：**整段删除**（3.3.1）[V4] |
| | `on_merge` 1890：冻结→匿名甲/乙→一轮总结→produced 双路+exists→`_commit_merge`→回主线 [V4] |
| | `_merge_summary` 1835 保留作 fallback；`_commit_merge` 1866 写 `summary` 子对象，停写 reviews/blocking/minor/state/chosen [V4] |
| | `/api/state`：增 `pid`/`boot_at` 只读（R-V2-1；ThreadingHTTPServer 2713 已证无 reload）[V4] |
| | 注入 1381–1382 / 解析 1387 / 剥离 1390：三处去 `if auto_on`；`turn.extra["auto_prompt"]=True` 恒真；**剥离与解析成败解耦**；剥离后重算 `extra["len"]` [V6] |
| | `_auto_after` 1507 / 兜底 1525：votes 从最近两条 turn `extra.handoff.kind` 推导（store.py:293 已持久化 extra）；无 auto_prompt 禁兜底；`auto.jsonl` 只记决策日志；AUTO_MAX=12 与 agree×2 不变 [V6] |
| | 接力文本 1377–1380：转发前无条件 `strip_marker`（auto.py:58）；**历史回放不再剥** [V6] |
| **patchbay/store.py** | `list_runs` 661 透传 `meta.topic`（**无 label 字段，复用 topic**，见四·1）；新增 `occupation_map(root)` 纯函数 [V1/V2] |
| | 重命名写 `meta.topic`；`_title_for` 636 已 topic 优先无需改；首条主题=首行去换行截 24 字、不调模型（3.7）[V2] |
| | `load_merged_view` 746：**白名单 ("turn","merge","conclude") 不动**；merge 段附 `summary` [V4] |
| | 新增 auto.jsonl 追加助手（只写日志，不恢复状态）[V6] |
| **patchbay/auto.py** | `fallback_stop` 68 受 auto_prompt 门禁；新增 votes 判定助手；`parse_marker` 48 / `strip_marker` 58 不动 [V6] |
| **adapters/workbuddy.py** | `open_session` 634：**创建时** `get(id)` 校验（async，`page.evaluate` 包 `async () => await …`）＋行级 id 属性优先（存在性待大列表探针）＋标题兜底＋滚动辅助；保留 655–660 id 回读 [V1] |
| | `sessions` 592 核 limit；新增 `rename_session`（`wb.conversations.rename`，失败只记日志）[V1/V2] |
| **adapters/doubao.py** | `sessions` 1150 / `SESSIONS_JS` 1138 **不动**（R-V2-6）；新增 `rename_session`（UI 操作，失败回滚显示）[V2] |
| **web/index.html** | 顶栏删 bind×2 424/427、memory-btn 429、retro-btn 430；加帮助 [V5/V6/V7] |
| | 侧栏：**删掉"小林""小陈"两列 harness 原始会话**（`#list-doubao`/`#list-workbuddy` 与其 `.side-wrap`、`renderList`/`markSession` 一并删），只留 `#list-runs` 一份 Patchbay 对话列表；行点击不再调 `/api/open`；`loadSessions` 改 `syncLinks`（只做连接检测与就地重绑）、`refreshSide` = syncLinks + loadRuns；`parent_id` 过滤＋私聊独立项；三点重命名；缺 bind 标"只读回放"输入禁用（R-V2-2）；刷新兼任连接检测+就地重绑+原因 [V2/V5] |
| | 创建流：双列选择器（点选、占用置灰、无手输、无 harness 内新建）[V1] |
| | footer：分支态隐藏主控制台+"分支中"；全宽控制板；每列自带输入；删 sendto 444–448 与 `FORK.sendTo`；双发展开条（`sendFork` 2017 改写）[V3] |
| | 合并视图 1292 / `loadLane` 1677：分支只读保留+合并点分划线+总结块拼接渲染 [V4] |
| | dispute-bar CSS 372–376 / JS 1790–1800 / `updateForkUI` disputed 逻辑：**整段删除** [V4] |
| | 记忆 UI 482–568：**整段删除**；抽出通用 `openModal` 供帮助用 [V6/V7] |
| **新增文件** | tools/probe_v2_sidebar.py（已跑）；tools/probe_v2_open_session.py（V1 前置，gitignored）；docs/ACCEPTANCE-1.0.md（发布时） |

**净删汇总**：3.3.1 全表＋on_retro/retro_prompt//api/retro＋/api/bind＋memory 模块与 UI＋sendto。旧 run 读取按字段缺失兼容，不迁移。

## 二、V1–V8 逐项方案

### V1 · 会话创建（含"空 run"）

**改哪些函数**

1. 抽 `_create_session(bind, topic="")`（`on_start` 907 之前），`/api/start` 与 `/api/session/new` 共用：
   ```
   0) _authoritative_block(...) → 忙或队列非空 → 409 runs_active（照抄 W4.6，不建 run）
   1) 两条 lane 都要有 session_id，否则 400
   2) with CREATE_LOCK:                      # 检查→建目录→写 bind→登记 RUNS 同一临界区
        hit = _session_busy(sid) → 409 session_busy
        WB: await conversations.get(id) 校验存在（只读不切会话），失败 409
        就绪检查；未就绪 → 拉起轮询 ≤30s，超时 503
        RunStore → meta(kind=discuss, state=running, topic) → bind → 登记 RUNS
        任一步失败 → shutil.rmtree(本次新建目录) → 抛错
   ```
2. 新增 `POST /api/session/new {bind}` → 调 `_create_session`，不 ask，返回 `{ok, run_id}`。**入口第一行过守卫 307**——它会切 active_run，不走守卫等于在 W4.6 修好的门上再开一扇（小陈定的漏洞，必补）。
3. `on_start` 改为 `_create_session(bind, topic)` + 原有 `_host_turn`/`_submit_ask`，行为不变。
4. `_session_busy(sid)`：遍历 RUNS，`state in (running, frozen)` 且 bind 含该 sid → run_id（merged 不算占用，R-V2-7）。
5. `on_next` 空 run 分支：无 turns 时不"接上一条"，直接 `_submit_ask("workbuddy", text)`；同时 `meta.topic = 首行去换行[:24]` 并 save。
6. `workbuddy.open_session` 634：行级 id 属性优先（标题仅兜底）→ 找不到滚一次再找 → 失败抛 `session_not_found`；保留 655–660 currentId 回读。
7. `/api/sessions` 2123：加 `occupied`，`occupation_map()` 算，空 sid 跳过，key 按 lane 分。

**三个问题的答案（小陈指定写在此处）**

- **① 侧栏是否虚拟滚动**：实测（probe_v2_sidebar.py）当前 WB 15 条会话只渲染 11 条；滚动 `conversation-list-content` 到底后仍 11 条、首行不变；**未发现搜索框**。结论：非全量渲染，简单 scrollTop 不补行；是否虚拟滚动须 ≥40 条实例复测（判据：滚动后首行是否变化）。**改法不押注滚动**：get(id) 创建时校验＋行级 id 优先（属性存在性待大列表探针）＋标题兜底＋回读；搜索框路径当前不存在，不采用。
- **② CREATE_LOCK 放哪**：**pb_web.py**。临界区含 RUNS 登记（pb_web:68），store.py 是纯持久层不认识 RUNS；且全局 LOCK 内不做磁盘 IO（R24 先例），故创建用独立锁，登记 RUNS 时短暂取全局 LOCK。
- **③ 空 run 删目录还是标 abandoned**：**删目录**。list_runs 扫目录（store.py:661），留空目录=侧栏幽灵会话；SPEC 无 abandoned 状态，不引入；目录是本次请求刚建、无用户数据，rmtree 严格限定本次路径。

**数据流**：选择器 → 两次 GET /api/sessions → 各选一条 → POST /api/session/new（守卫→CREATE_LOCK→建 run/bind/切 active）→ openRun → 用户输入 → /api/next → on_next 补 topic。

**风险**

- **会炸**：空 run 进 on_next 取"上一条"会静默返回（"发了没反应"）——全案最易炸处，第 5 条专修。
- **会炸**：创建不走守卫 → 忙时切 active，W4.6 静默丢轮复发（3b 实证 183s/0 字）。
- **会静默出错**：并发创建竞态——检查与登记不同临界区时两个请求都读到"空闲"；CREATE_LOCK 串行化解决。
- **会静默出错**：建完 run 前端空白无占位 → 用户重复点击产生多个空 run。
- **只是麻烦**：/api/start（组长通道）与 /api/session/new（UI 创建）并存，文档写清用途。

**判据**：① 选两条→创建→3s 内空对话带"新会话 · HH:MM"占位；② 占用行置灰、强求 409 session_busy；③ WB 第 40 条能打开（≥40 条实例上验，不靠标题撞运气）；④ 首条消息后侧栏标题变前 24 字；⑤ **并发 10 次创建同一 sid 只成功 1 次，其余 409**；⑥ **任一 lane 忙时 /api/session/new → 409 runs_active，不建 run、不留目录**；⑦ 创建中途失败后 runs/ 无新增空目录。

**revert**：/api/session/new 与 _create_session 纯增量；revert 回"首条消息惰性建 run"，其余项不受影响。open_session 稳修建议拆 V1a 先行独立 commit，选择器 V1b，revert V1b 不连带适配器修复。

---

### V2 · 侧边栏投影与重命名

**改哪些函数**：`loadRuns` 1242 分组改 `kind==='direct' && fork_seq>0` 收进父项；`fork_seq===0` 的 direct（私聊）独立项加"私聊 · "前缀。缺 bind 行尾标"只读"、点进去输入 disabled+说明。`runRow` 加 ⋯ 下拉（复用 .model-pop）→ 重命名 → 标题变 input → Enter 提交/Esc 取消/空白回车还原。新增 `POST /api/rename {run_id, title}`。

**数据流**：/api/runs（已含 kind/parent_id/fork_seq）→ 分组 → 重命名**先写 meta.topic（必成功）**→ 再尝试同步 harness：WB 调 rename **失败只记日志不回滚**，豆包无 API 不改（小陈结论 C：Patchbay 名为主，harness 名为辅）→ 下次 loadRuns 生效。

**风险**：会静默出错——旧 run 无 fork_seq 默认 0 会被当私聊，必须叠加 kind 再判；discuss 旧 run 永远顶层。只是麻烦——_title_for topic ≥2 字才生效，清空到 0 字回落首轮提问，正好实现"空白维持原名"。

**判据**：① 只列顶层 patchbay 会话；② 私聊独立带前缀；③ 缺 bind 输入禁用并说明；④ 重命名 Enter 生效/空白还原/刷新不丢；⑤ WB rename 失败时 Patchbay 名仍改成功且有日志；⑥ **侧栏 DOM 只有一份列表（`#list-runs`），`#list-doubao`/`#list-workbuddy` 与 `.side-title` 零命中**，点任意行不触发 `/api/open`（D1）；⑦ lane 列头、占位、确认文案只出现"小林/小陈"，"豆包/WB"在 UI 零命中（角色口径）。

**revert**：前端单独 revert 回当前分组；/api/rename 留着无害。

---

### V3 · 分支模式 footer

**改哪些函数**：`updateForkUI` 1813 mode 为真给 footer 加 class="branching"，CSS 隐藏 #quick/#sendto/#inter/#send/#auto/#next/#stop，显示 #branch-panel（状态行+大号取消/合并+小号双发）。每列底加 .lane-compose（textarea+发送，Enter 发/Shift+Enter 换行）。`sendFork` 2017 按列调 /api/next {run_id, interject}；双发两次同 broadcast_id（crypto.randomUUID()，降级时间戳）。删 #sendto 与 FORK.sendTo。**双发展开条在控制板下方，展开即聚焦、禁两列输入、发完收起清空**（D2 三条硬规则）。

**数据流**：forkInfo(s) 判分支态 → footer 切类 → 每列输入打对应子 run → 双发打两条。

**风险**：会静默出错——#inter 隐藏后全局 Enter 监听仍在，左列 Enter 可能触发主线发送（"发出去了没人回"），必须按焦点路由。会炸——autoGrow 只认 #inter，新 textarea 不初始化长文截 1 行。只是麻烦——broadcast_id 生成器要加。

**判据**：① 分支态底部只剩"分支中+控制板"；② 左列只进小林、右列只进小陈，各 3 条零串台；③ 双发展开时两列禁用、发后收起、两条标"（同时对两边说）"；④ 退出分支主控制台恢复、#inter 内容未丢；⑤ 单 lane 存活时双发置灰；⑥ 控制板上「取消分支」「合并」同为 10px/18px 大按钮（不靠 primary 撑宽）。

**revert**：CSS 与 #branch-panel 增量；sendFork 保留旧签名删新分支即回。

---

### V4 · 合并连续性与总结

**改哪些函数**：`on_merge` 1890 删 jobs/reviews 整段：
```
1) _freeze_snapshots(...)                      # 不变
2) anon = [("甲", snap_doubao), ("乙", snap_wb)]   # 映射仅存后端内存
3) text = _ask_sync("workbuddy", _summary_prompt(anon))   # 一轮 180s
4) parsed = _parse_summary(text)               # fenced JSON + 正则兜底
5) 映射回真 lane → _commit_merge(parent, data, text, "running", children)
```
`_summary_prompt`：先列分歧（甲说 X/乙说 Y）→ 结论 → 末尾 ```json {produced,next}```；注明"两份产出分属两个作者，你不知道哪份是你写的"。**grep 无 lane 名要 grep 发给模型的 prompt，不是落盘文件**（小陈补）。`_parse_summary`：fenced JSON 优先；**坏输出拆两态**——JSON 坏但正文在→正则兜底、fallback=false；完全没正文/超时→_merge_summary() 回退、fallback=true，**merge 记录照写**。正则按行抽 `[A-Za-z]:[\\/][^"\n]+`、允许空格、去尾部标点；exists=os.path.isfile；name 缺省 basename、type 取扩展名、source 标 model/regex。`_commit_merge` 1866 加 summary 停写五字段。`load_merged_view` 746 白名单不动、merge 段附 summary。前端 merge-ok 文案改"已提交合并，生成总结中…"。

**数据流**：快照→匿名（仅内存）→一轮生成→解析→映射回 lane→写 turn.output+记录 summary→poll 渲染 #merge-block。**单一来源**：正文只在 turn.output、结构只在记录，渲染拼接。

**风险**：会炸——匿名映射落盘则历史回放永显甲/乙，**写入前必须映射回真 lane**。会静默出错——漏附 summary 子对象总结块静默消失；正则半截路径。会炸——fallback 丢 try/except 则整次合并失败丢记录。

**判据**：① 合并后两列只读+合并点分划线+总结块；② 含分歧与下一步（或"本次任务已完成…"）；③ 路径存在/未找到标注无死链；④ 三态干跑（正常 JSON/坏 JSON 有正文/超时无正文）各验一次，后两态 merge 记录均在且 fallback 标记正确；⑤ 发给模型的 prompt grep 无 lane 名；⑥ 全仓 grep dispute|review|blocking 只剩文档、旧数据兼容、produced.source；⑦ 合并前后 run_id/pid/boot_at 不变。

**revert**：on_merge 重写+净删**必须同一 commit**（互评删了而 merge 还等 ev.wait 会死锁）；整组回滚。

---

### V5 · 顶栏精简 + 刷新兼任连接检测

**改哪些函数**：前端删 #bind-doubao/#bind-workbuddy/#retro-btn 及 JS。后端删 /api/retro、on_retro、("retro",…)、on_new 1191–1193、relay.retro_prompt、/api/bind 2240。`loadSessions` 1508：拉完比对 data.current 与 STATE.bound[target].id，失配或 bound.ok===false → **POST /api/open {target, id}**（2316，W4.5 守卫 2324，同步返回）重绑；返回 harness_busy 显示"有任务在跑，稍后刷新"，**不当连接失败**（小陈核证 6）。

**数据流**：点刷新→两次 /api/sessions→比对 current→需要时 /api/open→更新 STATE.bound→renderList。

**风险**：会炸——on_new 删复盘漏一行则 on_retro 已不存在抛 AttributeError，"新对话"整体失效。会静默出错——把 409 harness_busy 当未连接触发无意义重试。

**判据**：① 顶栏只剩模型/连接点/赞助/帮助；② 手动切走客户端后点刷新自动绑回；③ lane 忙时刷新提示"有任务在跑"；④ on_new 正常清空；⑤ W4.6 判据⑥仍过（复盘触发已拔）。

**revert**：单 commit 回带按钮版本；/api/open 本来就有。revert 后须重跑 W4.6⑥（复盘副作用回来）。

---

### V6 · 记忆删除 + 默认注入 + 判停

**改哪些函数**：删 #memory-btn、openMemory 482–568、/api/memory GET/POST、memory.append_growth 1668、memory.ensure 2689、import memory 23；memory.py 整文件删。注入 1381–1382 去 if auto_on 恒拼 role_guard+auto_guard。解析 1387 去 if auto_on；turn.extra["auto_prompt"]=True。**剥离解耦**：auto_prompt 为真即无条件 strip_marker（auto.py:58，现挂 1390 if handoff 内），与 parse 成败无关；**剥离后重算 extra["len"]**（小陈补②a）；**落盘存剥离后 output，历史 run 带标记旧文本回放时不再剥**（小陈补②b）。`_auto_after` 1507：
```
decision = handoff or (fallback_stop(out) if extra.get("auto_prompt") else None)
votes 从最近两条 turn extra.handoff.kind 推导（非 ok 轮不覆盖上次表态）
两侧最近都 boss → 停（并列两条 detail）；否则继续
每次决策写 auto.jsonl {at,lane,vote,detail,round,turn_id}
```
**votes 不单独持久化、auto.jsonl 不恢复状态**（小陈结论 A：extra 已由 store.py:293 落盘，重启后从 turn 推导；STATE["auto"] 重启丢失、自动不续上是既有行为，V2 不改，写进 V7 Q&A）。不许把对方 boss 投票写进下一轮 prompt（3.4.1 规则 1，靠剥离+不转告保证）。

**数据流**：turn 结束→读最近两条 handoff→判都 boss→停/继续→写 auto.jsonl。

**风险**：会静默出错——fallback 在无 auto_prompt 时生效则 KI-001 换形复发；剥离不彻底则标记原文转给对方触发从众停。会炸——status!=ok 轮无 handoff 被误当"没说 boss"导致该停不停。只是麻烦——每轮 prompt 变长 token 成本升。

**判据**：① 两种开关顺序同一回合序列；② 一方等老板不停；③ 两侧都等才停、UI 并列两条理由；④ auto.jsonl 每决策一条可还原；⑤ 转发文本永不含"【交接】"（含坏标记轮）；⑥ 全仓无 memory 调用；⑦ 旧 run 回放标记文本原样显示。

**revert**：注入+解析+剥离+判停必须同一 commit（拆开会出现注入了不解析/解析了不剥离）；记忆删除同 commit，revert 一并恢复。

---

### V7 · 帮助

**改哪些函数**：顶栏加 #help-btn；`openHelp()` 用 V6 抽出的通用 openModal；Q&A 七条：灰按钮、分支流程、新对话被拒、文件暂不支持、"想选很旧的会话：先在客户端点开它再回选择器刷新"、**"重启后自动接力不会自己续上，需重新打开关"**、合并总结怎么看；外链 GitHub issues + mailto:507658606@qq.com。

**风险**：纯静态；与 #session-picker 的 z-index 统一层级变量。

**判据**：七条 Q&A 可展开；两外链可点可复制；Esc 关闭。

**revert**：纯增量删块即回。

---

### V8 · 回归

| 项 | 动作 |
|---|---|
| E5a | PB_FORK=0 起服务：选会话→发消息→接力→新对话，回合序列与基线一致，不产生 fork/merge/总结记录 |
| E7/E7b | 两条私聊并行墙钟/overlap 不回退（基准 15.73s/12.22s） |
| W4.6 | 六条重跑；复盘已删判据⑥自动成立 |
| 创建守卫 | 忙时 /api/session/new 与 /api/start 均 409 runs_active；并发 10 同 sid 只 1 成功 |
| 合并链路 | 讨论→分叉→各跑→合并→总结→接着谈，全程 pid/boot_at 不变 |
| 旧 run | 缺 bind 旧 run 点进去只读回放、输入禁用、不报错 |

## 三、最可能翻车的三处

### 1. V1「第 40 条也能打开」首测即红（会炸，阻塞 V1 验收）

**为什么**：open_session（workbuddy.py:634）三道坎——sid 不在 sessions() limit 内抛"找不到 id"（641）；标题截断使 inner_text()==title 落空（646）；侧栏未渲染该行无 target（648）。同名切错有 id 回读兜底（655–660、发送路径 1360–1372），所以不是静默串台，而是创建后第一句才响亮失败——正落在 R-V2-5 要消灭的"最贵失败点"。
**提前验证**：探针已跑（.runtime/probe_v2_sidebar.json）：15 条只渲染 11 条、滚到底不补行、无搜索框——**简单滚动定位不可靠**。V1 动手前先跑 probe_v2_open_session.py：≥40 条实例上记录侧栏是否虚拟滚动（滚动后首行变不变）、行级有无 id 属性，再定匹配策略；判据③在该实例上验。get(id) 校验提前到创建时（async 包装），失败 409 不等第一句。

### 2. V6 标记剥离不彻底 → 从众停（会静默出错，KI-001 换形复发）

**为什么**：剥离现挂 if auto_on: if handoff: 内（1387–1391）。默认注入后模型写坏标记、parse 返回 None 而剥离跟着不执行，原始"【交接】等老板…"随接力文本（1377–1380）送对方→礼貌附和→两边 votes 都 boss→一轮即停，auto.jsonl 看着还"合法"。
**提前验证**：三轮仿真——双正常/一方坏标记/重启恢复；断言转发 prompt 永不包含"【交接】"、votes 按最近表态独立、auto.jsonl 每决策一条。修法：auto_prompt 为真即无条件 strip_marker，与 parse 解耦；len 重算；停因取 votes.details。

### 3. V4 总结单来源渲染＋匿名化映射（会静默出错／会炸）

**为什么**：正文 turn.output、结构 merges/<seq>.summary，渲染须拼接（load_merged_view 746 白名单不动但需附 summary）——漏附总结块静默消失；匿名化残留 lane 名/"你的方案"则 WB 偏自己那份静默失真；fallback 丢 try/except 则整次 merge 失败丢记录。
**提前验证**：三态干跑（正常 JSON/坏 JSON 有正文/超时无正文），断言记录 schema、渲染拼接、**发给模型的 prompt** grep 无 lane 名、fallback 标记正确、后两态记录照写；含 reviews 字段旧 run 读取不报错。

## 四、需要重新拍板的

**本轮没有发现 SPEC 实现不了的硬伤。** 以下四条是写方案时直接定的实现规则，不属于决策，列出来是为了可被推翻：

1. **不新增 meta.label，重命名写 meta.topic。** RunMeta（store.py:58）只有 topic，_title_for 636 本就 topic ≥2 字优先；加 label 违反"不引入 SPEC 外字段"。D1 措辞"label"按此落地。
2. **私聊 run 保留独立项**加"私聊 · "前缀，判定 kind==='direct' && fork_seq===0；真分叉子 run fork_seq>0 收进父项。不这么分会把私聊一起藏掉，而私聊内容不在合并视图里。
3. **votes 不单独持久化**，从最近两条 turn extra.handoff.kind 推导；auto.jsonl 只做决策日志。少一个状态源少一处不一致。
4. **创建拆 /api/session/new（UI）与 /api/start（组长通道）两入口**，共用 _create_session、同过守卫 307，不新增字段/状态，行为与 R-V2-5 一致。若评审认为新路由仍属 SPEC 外接口，回退方案：/api/start 允许 topic 为空即只建不发，单入口。**无论哪种，守卫不可省**（小陈定的漏洞）。

**小陈留的确认点已结**：行级 id 属性存在性＋虚拟滚动判定，由 probe_v2_open_session.py 在 ≥40 条实例上回答（当前 15 条实例探针已证"非全量渲染、简单滚动不补行、无搜索框"）；探针结论决定匹配策略，不改变"get(id) 创建时校验＋回读兜底"的骨架。

## 五、首轮落地复核（v1.1，2026-11-30 深夜）

工程部按 v1.0 交了一批（`a93f147` 基础 V1+V2 / `30602d9` 分支 V3 / `a0b625d` 合并 V4 / `7ec6723` 清理+自动 V5V6V7）。复核结论：**结构与后端主干成立，侧栏 IA 与口径未落地**，不回退整批，按下列分两路处理。

### 5.1 已由小林补上（`8a51dd6`，已实页验证）

| 问题 | 依据 | 处理 |
|---|---|---|
| 侧栏仍是三段（话题/小林/小陈），两列 harness 原始会话平铺，点行 `onclick` 直调 `/api/open` 切客户端会话 | SPEC D1（第 13 行）；v1.0 方案改动面漏写"删两列" | 删两列 DOM 与 `renderList`/`markSession`/`LAST_SIG`；`loadSessions` 改写 `syncLinks`（只检测+重绑）；`refreshSide` = syncLinks + loadRuns；行点击不再切 harness |
| lane 列头/占位/确认文案仍写"豆包/WB"，与顶栏"小林/小陈"同屏冲突 | 角色口径；PLAN V2 判据①精神 | 全部走 `NAMES[lane]`；"发往XX"改"只发给小林/小陈" |
| 「取消分支」只有小按钮、仅「合并」因 `primary` 撑到 120px | SPEC D2「大号取消/合并」 | `#fork-cancel { min-width:120px }` |

证据：8765 实页侧栏 DOM 仅 `#list-runs`（`side-title` 0、`list-doubao|list-workbuddy` 0），刷新出"刷新中→已刷新"且控制台无报错，双列选择器可选中创建；`node --check` 通过。

### 5.2 退回工程部重新核验（不改设计，只补证）

1. **真实链路 E2E**：首轮交付画面跑在 `localhost:8880` 的 mock 页（顶栏 `fake-model`、`/api/state` 全程 `ERR_CONNECTION_REFUSED`），不能当验收证据。必须在 8765 上、真 9223/9224 上重跑，并附 `/api/state` 的 `pid`/`boot_at`。
2. **E5b 视觉基线**：首轮只做 E5a，E5b 未做。拍基线图并给出与基线逐像素 diff 的通过/差异清单。
3. **≥40 条实例探针**：首轮探针仅 15 条，但 `open_session` 已按"无虚拟滚动"写死（workbuddy.py:672–673）。必须在 ≥40 条实例上回答"滚动后首行是否变化、行级有无 id 属性"，否则判据③无实测支撑。
4. **豆包侧创建时存在性校验**：现只有 WB 调 `conversations.get`（pb_web.py:478–481），豆包 `exists` 恒真，选到已失效会话要到第一句才炸。豆包无只读 get(id)，若坚持用侧栏列表反查须说明误判率；否则记 KI，不硬修。
5. **七项原始数据自检**（B3 段原样）：转发 prompt 无"【交接】"、三态干跑 merge 记录、并发 10 同 sid、忙时 409 无空目录、pid/boot_at 不变、净删 grep、PB_FORK=0 序列一致。

复核单已写成可直接下发的提示词：`docs/KICKOFF.md` **B4 段**。验收通过前不推 main、不打 tag。