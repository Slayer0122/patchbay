# 开工提示词（Kickoff）

> 2026-11-30 · 配套 [FORK-MERGE-SPEC.md](FORK-MERGE-SPEC.md)
> 用途：直接交给工程部。A 段给负责人看，B 段整段复制给执行人（或编码助手）。

---

## A. 派工单（给负责人）

| 项 | 内容 |
|---|---|
| 目标 | 实现 Patchbay 分叉 / 合并 V1 |
| 唯一执行依据 | `docs/FORK-MERGE-SPEC.md` |
| 只读参考 | `docs/FORK-MERGE.md`（设计理由与已否决方案，不照它执行） |
| 第一步 | **T0 实测门禁**（SPEC 第 3 节），半天，不改代码 |
| 门禁不过 | 立即冻结 W5 及之后全部，回传结论重评 |
| 交付 | 每项一个 commit，带 W 编号与判据结果 |
| 周期建议 | T0 半天；W1–W4 约 2 天；W5–W6 约 2 天；W7 约 2 天；W8 约 1.5 天；W9 约 1 天 |
| 当前阶段 | T0 已通过、W1–W9 已提交；W5 回炉 + W4.5 + 202/409 已验收通过；**老板已拍板（2026-11-30）：W4.6 修完再发**，任务 5–6 已派，见 D 段 |

---

## B. 执行提示词（整段复制）

```
你是 Patchbay 分叉/合并 V1 的实现负责人。

【唯一执行依据】
D:\patchbay\docs\FORK-MERGE-SPEC.md
先通读全文，尤其第 10 节 R1–R24：那是对初稿的修订，一律按修订后的写。
D:\patchbay\docs\FORK-MERGE.md 只读，用来理解"为什么"，不要照它执行。

【开工第一步：只做 T0，不改代码】
SPEC 第 3 节。两台客户端同时驱动，验四项：焦点抢占、串台、切会话影响（跨端 3a）、切会话影响（自切 3b）。
时间盒半天，期间不要手动操作这两个客户端。
产出 docs\PROBE-RESULTS-FORK.md，含原始现象与判定。
全部通过才继续；任一项不过立刻停，冻结 W5 及之后全部，报回来。

【顺序与依赖】
W1 → W2 → W3 → W4 → W5 → W6 → W7 → W8 → W9
W5 依赖 T0 通过 + W4；W6 依赖 W3 + W4；W8 依赖 W3 + W5；W9 依赖 W2 + W8。
不许跨项提前改。

【硬约束】
1. 所有新行为放在 PB_FORK=1 之后，默认关闭；关掉必须与现状完全一致（E5）。
2. 每项独立可回滚，回滚方式照该任务的"回滚"栏，不许自己发明。
3. 状态写入断言只落在 RunStore.write_turn() 单点，不许在调用方判断。
4. 快照冻结后，对该 turn 的任何写入抛 SnapshotFrozen；不许"补抓后重算 sha256"。
5. 子 run（direct）的 fork 入口直接断言拒绝，深度锁一层。
6. 主线永不进入 merged；merge 成功后回 running。
7. /api/state 的平铺字段保留一个版本周期，不许直接删。
8. 每项做完对照该项"判据"自验；判据不过不算完成。

【禁止】
- 不要修改 FORK-MERGE.md
- 不要引入 SPEC 之外的状态、接口、字段
- 不要重开"每轮互评"（否决理由见 FORK-MERGE.md §5.1）
- T0 通过前不要动任何 UI

【交付格式】
每项一个 commit，message 写： W<n>: <一句话> | 判据: <通过/未过 + 实测结果>
T0 单独产出 docs\PROBE-RESULTS-FORK.md。
```

---

## C. 交接口径

- 侧边栏文案：子 run 显示 **「已归并」**，不写"已合并"——主线根本没有那个状态。
- 合并后默认仍是**同树续写**，不是新树、不是另起会话。
- 互评只做一次、喂冻结快照；每轮互评已否决，不要自行恢复。
- **权威入口只有 202 / 409 两种回答。** `/api/next`、`/api/start`、`/api/new` 都不许"返回 ok 然后悄悄丢"。任何入口吞掉一条已接受指令，都算未完成（W4.6）。
- **E5 的"与 v1 完全一致"有一个已记录例外**：`adapters/doubao.py` 的采集修复（R26），它是默认路径修复，不锁进开关。

---

## D. 返工单（T0 验收后追加，2026-11-30）

> W1–W9 已按旧口径提交，验收发现两处返工。整段复制给执行人。
> **状态（2026-11-30 验收）：任务 1–4 已交付并复核通过**（E7 墙钟 15.73s ≤ 19.84s、E7b overlap 12.22s ≥ 3.67s、双向 token 隔离干净）。任务 5–6 为第二批。

```
【背景】
T0 三项判据已通过（证据见 docs\PROBE-RESULTS-FORK.md）。但验收复核发现：
现有实现是"两条队列 + 一条执行线"，V1 的并行没有落地；
且非活跃 run 的指令被出队后直接丢弃，前端不报错。

【任务 1：W5 回炉，见 SPEC W5 与 R16】
- patchbay/_pw.py 的全局单例改线程局部（threading.local），每线程各自 sync_playwright().start()
- relay._CACHE 按 lane 持有，适配器不跨线程共享（跨线程复用 page 会报 cannot switch to a different thread）
- 每条 lane 一个常驻线程，各自阻塞在自己队列上 take()
- 同一 run 目录的写入按 run 串行化：单写线程 + 内存计数器（启动扫一次目录定初值，此后只在写线程内递增）
  write_turn / patch_turn / 结构记录三类消息走同一队列；调用方同步等 ack 取 seq，不在锁里做 IO
  fork_seq 必须由同一计数器 reserve() 产出，不许调用线程读 n（pb_web.py:1347 的 parent.n + 1 会错开）
  补抓不能绕过队列，否则会排在 merge 记录之后落盘，触发快照校验失败
- 删掉 Worker.run() 里 "run != active 就 continue" 的分支；任何 take() 出去的指令，要么执行，要么可证明地重新入队
- 判据：SPEC §8 E7 + E7b。
  E7：两条 lane 各发一句真实 prompt，基准取 max(tA, tB)（不许挑短的），并行墙钟 <= 1.3 × max；零丢失零串台。
  E7b：每 lane 记 [take_ts, done_ts] 落 runs/<id>/lane-timing.jsonl，两区间重叠 >= 0.3 × 较短区间。
  两者缺一不算通过；不得用忙等或纯 DOM 语句代测。
- 冷启动：每 lane 约 850ms（并发起 ≈0.85s，串行起 ≈1.7s），不计入 1.3 倍判定；
  UI 不得提前显示"正在生成"，W7 的"接入中…"兜底超时按 3s 设。

【任务 2：新增 W4.5，见 SPEC W4.5 与 R17】
- lane 占用期间（该 harness 上任一 run busy 或 patch_pending>0），open_session 一律拒绝，返回 409 harness_busy
- 判据：A 生成中对 A 调 open_session 必须被拒，A 的原产出完整且仍在原会话；A 空闲时同一调用成功；B 忙不阻塞 A；
  被拒之后 transcript.<lane>.md 与快照 sha256 均不变（只凭 409 不算过）

【任务 3：T0 判据 3b 补测，见 SPEC §3 与 R18】
- A 正在生成时切 A 自己的会话，看抓取是否仍落在原会话
- 结论写回 docs\PROBE-RESULTS-FORK.md 的验收附注之后，不要改原有实验数据

【任务 4：/api/next 协议，见 SPEC §6.1 与 R20】
- 只允许 202（已入队）/ 409（拒绝）；PENDING 增减与入队/出队同一临界区
- 禁止任何"返回 ok 之后丢弃"的路径
- 判据：向非活跃 run 连发 3 条，全部 202 且最终全部被执行；或明确 409。不允许"接受然后消失"。

【任务 5：W4.6 权威入口守卫（进 V1），见 SPEC W4.6 与 R25】
- 范围是**两个入口**，不是一处：pb_web.py:2244 /api/start 与 pb_web.py:2453 /api/new，
  两处都是 _drain_queue(None) + _reset_pending() + CANCEL.clear()
- 抽一个共享判定 _authoritative_block()（内部持 LOCK），FORK=1 且（任一 lane busy 或任一队列非空）
  → 两入口均返回 409 runs_active；判定必须先于 _drain_queue，drain + put 同临界区
- 禁止在两个 handler 里各写一份判断 —— 那正是这个洞的成因
- on_new 会重置全局 STATE（run_id/turns/busy/STOP），天然是单 run 语义，不许复用于并行
- 守卫放 handler 最前面，先于一切副作用：_drain_queue / _reset_pending / CANCEL.clear，
  以及 on_new 里的 on_retro 复盘（pb_web.py:1140 —— 复盘本身会向 harness 发起一次生成，等于往正忙的 lane 上叠一次请求）
- 判据：① A 在跑时 /api/start → 409 runs_active；② A 有已 202 的排队指令时 /api/new → 409，且该指令随后仍被执行；
  ③ 两 lane 全空闲时两入口正常；④ PB_FORK=0 时与 v1 完全一致；
  ⑤ /api/new 被拒后两 lane 的产出、transcript.<lane>.md、STATE["turns"] 均不变；
  ⑥ /api/new 被拒时不得触发复盘（turns>=2 分支下不得出现 on_retro 生成、不得出现"正在复盘上一场…"）
     守卫挪到复盘之后即判不通过
- 为什么不能推到 V1.1：T0 判据 3b 已实测——生成中自切是 timeout 183s、0 字，答案还在原会话 DOM 但没进记录，
  事后翻历史查不出来。静默丢一轮比报错严重一个量级，漏一个入口用户拿到的就是这个

【任务 6：adapters/doubao.py 单独提交，见 SPEC R26】
- 该文件当前未提交（模型按钮改 data-testid、兼容 MiMo 名），**不要锁进 PB_FORK**
- 它修的是豆包客户端升级导致选择器失效，属默认路径修复；锁进开关等于开关关着时默认路径继续坏
- 单独一个 commit，不与分叉 WIP 混；验收记录里 E5 措辞改为"除已记录的采集修复外与 v1 一致"
- setup.ps1（BOM 修复）同样单独提交，不与采集修复合成一个 commit；构建脚本不算产品行为，不进 E5 例外清单

【任务 7：自动接力"顺序依赖"——已搁置（2026-11-30 老板拍板：记入 KNOWN-ISSUES.md KI-001，暂不修不派）】
现象：先开自动再开始 → 只跑一轮；跑到一半才开 → 能连跑。
机制（已核代码）：
  - pb_web.py:1305 每次生成开始时读一次 auto_on，它决定"给不给模型加交接标记指令"以及"解不解析标记"
  - pb_web.py:1473 判停时只看当时最新的 STATE["auto"]，不看本轮生成时有没有要求它写标记
  - 于是两种顺序拿到的是两套判定：先开 → 首轮带标记 → 模型常写【交接】等老板 → 一轮即停；
    途中开 → 本轮 handoff=None → 走 fallback_stop（关键词严得多）→ 继续
修法：
  1. 落盘（诊断优先）：_auto_stop 与 _auto_after 的每次决策写 runs/<id>/auto.jsonl
     {at, reason, detail, rounds, turn_id}；现在只写 STATE["status"]，事后一条都查不到
  2. 去顺序依赖：回合记 turn.extra["auto_prompt"]=auto_on；
     _auto_after 在本轮没带标记指令时不得用 fallback_stop 判停（兜底是给"忘写标记"用的，不是给"我们没要求它写"用的），直接继续
  3. 【需老板拍板】"等老板"是否一次即停：现在"一致"要连续两次才停（auto_sign>=2），"等老板"一次就停。
     建议改为：两边都判"等老板"才停；单边一次只当"把球扔给老板"，继续让对方接一轮
判据：先开自动后开始，连续跑 >= 3 轮（中途无人插话）不因单边"等老板"中断；两种开关顺序在同一组输入下走出同一条回合序列；
      auto.jsonl 能还原每次 continue/stop 的依据

【硬约束不变】
PB_FORK=1 后面；每项独立可回滚；不许改 FORK-MERGE.md；不许引入 SPEC 之外的字段。
每项一个 commit，message 写： W<n>: <一句话> | 判据: <通过/未过 + 实测结果>
```

---

## E. 发版门槛（2026-11-30 老板二次拍板：**V1 不推送，今日验收只当内部基线；大重制（V2 简化）做完并测试通过后，作为大版本 1.0 发布**）

> 原 V1 门槛（W4.6→老板 UI 验收→摘要入库→推 main）降级为内部基线流程，不再触发推送。
> 1.0 门槛：V2 规格（docs/REDESIGN-V2-SPEC.md）全部判据过 → E2E 串联走查 → 老板 UI 验收 → 档案一次性入库（含 ACCEPTANCE-1.0.md）→ 推 main 并打 v1.0.0 标签。
> V2 施工期间 V2 代码一个 commit 都不推；远端 `origin/main` 现为 `7723f03`（只含赞助名单 7Pear 的文档提交，2026-11-30 深夜）。
> **V1 期验收清单一节已过时**：V2 已废互评/发往分段/绑定按钮，V2 验收以 PLAN §5 与 KICKOFF B4 为准。

### 老板 UI 验收清单（PB_FORK=1）

- [ ] 开话题 → 讨论两轮 → 点分叉：两栏任务卡方向对（左豆包/右 WB）、两卡必填、裂开不清空历史
- [ ] 分叉后两边各发一句：两列同时"正在生成…"，产出各归各列，互不串
- [ ] 点左列输入框自动切"发往：豆包"，点右列切 WB；双发要显式选
- [ ] 一边在跑时：合并按钮灰、"新对话/开新话题"被拒且**弹出提示**（W4.6 前端）
- [ ] 两边都停 → 合并：弹轮数确认 → 互评一轮 → 回主线单列，能接着谈
- [ ] 制造一次分歧（给两边矛盾约束）：停 disputed，采A/采B/回研讨会三个出口都在
- [ ] 侧边栏：子 run 显示"已归并"，主线可继续；翻旧 run 记录完整
- [ ] 窗口拉窄到 520 以下：转上下排列
- [ ] **关掉 PB_FORK 重启**：旧路径完整走一遍（开话题→下一轮→停止→新对话），除 doubao.py 采集修复外与 v1 一致（E5）
- [ ] 鼠标侧键"下一轮"仍只在窗口内生效

任何一条不过：记进 KNOWN-ISSUES 或退回工程部，**不推送**。

---

## B2. V2 方案定稿提示词（2026-11-30 晚，交小陈；小林整合执笔）

你是小陈（WorkBuddy 侧）。今晚任务：与小林把 Patchbay V2 简化重制的实施方案定稿，产出可派工的 docs/REDESIGN-V2-PLAN.md v1.0。你负责评审与数据模型核证，小林负责整合执笔。

【依据，按序读】
1. docs/REDESIGN-V2-SPEC.md（v1.0；第 3 节 R-V2-1~7 与第 2 节冲突时以第 3 节为准；3.3.1 净删清单）
2. docs/REDESIGN-V2-PLAN.md（方向稿 v0.1：一、改动面总览；三、翻车三处；二、四待写）
3. docs/FORK-MERGE-SPEC.md（broadcast_id/快照冻结等既有规则，只查不改）
4. docs/FORK-MERGE.md（只读，看"为什么"）

【已定稿，不许重开】
新建会话=从两边已有会话各选一条组合，不在 harness 内建会话；会话独占硬拒 409 session_busy（merged 不算占用，占用映射随 /api/sessions 下发）；合并=快照→一轮匿名总结→写 merge 记录→回主线，无互评/blocking/disputed/裁决；总结不新增 kind，复用 merge turn（正文 turn.output，结构 merges/<seq>-merge.json 的 summary），不动 load_merged_view 白名单；判停=两边都判等老板才停，不许转告对方 boss 投票，votes 落 auto.jsonl；双发=控制板下展开输入条，展开禁两列，发完收起；删绑定按钮，检测并入左侧刷新；E5 拆 E5a 行为等价/E5b 视觉基线，PB_FORK=0 不再等于 v1；选择器只做最近会话+刷新，不滚动加载不手输 id。

【你要做的三件事】
一、对方向稿"三、翻车三处"逐条表态：认可/修正，每条给依据（代码位置/实测/SPEC 条款号）。三处修法定向：
  ① V1 open_session（workbuddy.py:634）先修：get(id) 校验+侧栏滚动定位+行级 id 优先匹配，保留 655–660 id 回读；探针选第 40 条（含同名/超长标题）先行。
  ② V6 剥离与解析解耦：auto_prompt 为真即无条件 strip_marker（auto.py:58；现挂 pb_web 1387–1391 的 if handoff 内），停因展示取 votes.details。
  ③ V4 总结渲染拼接+匿名化+fallback 当判据测：三态干跑（正常 JSON/坏输出/超时），prompt grep 无 lane 名，旧 reviews 字段读取兼容。
二、按 SPEC 第 3 节核证六件事并给结论，重点补：auto.jsonl 恢复语义、occupation_map 并发创建竞态边界、WB rename 与豆包 UI 重命名失败回滚的实现路径。
三、对 V1–V8 每项给出你那侧的"数据怎么流/落盘/失败回滚"要点与风险分级输入，小林据此写二、四。

【硬约束】绝不动 Doubao.exe；W4.6 双入口守卫（pb_web.py:307）保留；不引入 SPEC 外字段/状态/接口；每项独立 commit 可回滚；PB_FORK=0 满足 E5a；FORK-MERGE.md 只读。

【形式】任何判断必须给依据，不许"我觉得/应该可以"；不写完整代码，关键函数给签名或 ≤10 行伪代码；评审结论按"一/二/三"分节回给小林，今晚定稿。发现 SPEC 实现不了的硬伤单列，不许自行改设计。

---

## B3. V2 工程部开工提示词（2026-11-30，老板拍板：1M＋满思考整批执行，小林＋小陈终末验收）

你是 Patchbay 工程部执行者。任务：按定稿方案一次性完成 V2 简化重制（V1–V8），不做任何设计决策。配置：1M 上下文＋满思考强度。

【按序读全，再动手】
1. docs/REDESIGN-V2-PLAN.md（v1.0，执行依据：一改动面／二 V1–V8 逐项／三翻车三处／四实现规则）
2. docs/REDESIGN-V2-SPEC.md（v1.0；第 3 节 R-V2-1~7 优先于第 2 节；3.3.1 净删清单）
3. docs/FORK-MERGE-SPEC.md（broadcast_id／快照冻结规则，只查不改）
4. docs/FORK-MERGE.md（只读，看为什么）
5. docs/KICKOFF.md（W4.6 六判据）

【第一步必须是探针，不许跳】
跑 tools/probe_v2_open_session.py（参照 probe_v2_sidebar.py 补全），在 ≥40 条会话的 WB 实例上记录：侧栏是否虚拟滚动（滚动后首行变不变）、行级有无 id 属性、搜索框有无。据结果定 open_session 匹配策略，不许凭猜。当前 15 条实例已证"非全量渲染、简单滚动不补行、无搜索框"。

【已定稿，不许重开】
新建会话=两边已有会话各选一条组合，不在 harness 内建；独占硬拒 409 session_busy（merged 不算占用，映射随 /api/sessions）；合并=快照→一轮匿名总结→写 merge 记录→回主线，无互评/blocking/disputed/裁决；总结复用 merge turn（正文 turn.output、结构 merges/<seq>.summary），不新增 kind、不动 load_merged_view 白名单；判停=两边都判等老板才停，不转告对方 boss 投票；双发=控制板下展开输入条，展开禁两列、发完收起；删绑定按钮，检测并入刷新（走 /api/open）；E5a 行为等价/E5b 视觉基线，PB_FORK=0 不再等于 v1；选择器最近会话+刷新，不滚动加载不手输 id；重命名写 meta.topic（不加 label）；私聊 run 独立项加"私聊 · "前缀；votes 从最近两条 turn extra.handoff 推导，auto.jsonl 只记日志。

【硬约束】
绝不动 Doubao.exe；/api/start、/api/session/new、/api/new 三入口都先过 _authoritative_block（pb_web:307），忙→409 runs_active 不建 run；CREATE_LOCK 放 pb_web.py 串行化创建，失败 rmtree 仅本次新建目录；不引入 SPEC 外字段/状态（无 abandoned、无 label、votes 不单独持久化）；FORK-MERGE.md/SPEC/PLAN 只读不改；发现 SPEC 实现不了→停下报告，不许自行改设计。

【提交形态】
批处理，不一任务一 commit。按 3–4 个粗 commit：基础 V1+V2／分支 V3／合并 V4／清理+自动 V5V6V7（老板若指定单 commit 从其指定）。两个原子分组内部必须完整：V4 净删互评＋on_merge 重写同 commit（拆开死锁）；V6 注入/解析/剥离/判停同 commit（拆开从众停）。commit message 带判据＋实测数字。

【实现要点（易错处，照 PLAN 二节逐条做）】
V1：get(id) 是 async，page.evaluate 包 async()=>await；校验提前到创建时，失败 409 不等第一句；空 run 的 on_next 直接 ask 不"接上一条"，topic=首行去换行[:24] 不调模型。
V4：匿名甲/乙映射仅存后端内存，写入前映射回真 lane；坏输出两态——JSON 坏但正文在→正则兜底 fallback=false，超时无正文→_merge_summary fallback=true 记录照写；正则按行抽允许空格去尾标点；exists 校验；grep 无 lane 名要 grep 发给模型的 prompt 不是落盘文件。
V6：剥离与 parse 成败解耦（auto_prompt 真即无条件 strip_marker），剥离后重算 extra["len"]；历史回放不再剥；非 ok 轮不覆盖 votes；AUTO_MAX=12、agree×2 不变。
V5：on_new 复盘触发整段拔净（漏一行=AttributeError 新对话失效）；harness_busy 不当连接失败。

【交付前自检（原始数据，不是"看起来对"）】
① 转发 prompt 永不含"【交接】"（含坏标记轮）；② 三态干跑 merge 记录均在、summary 与 fallback 标记正确；③ 并发 10 次同 sid 只 1 成功其余 409；④ 忙时 /api/session/new→409 runs_active 且 runs/ 无空目录；⑤ 合并前后 pid/boot_at 不变；⑥ 净删 grep dispute|review|blocking 只剩文档/旧数据兼容/produced.source；⑦ PB_FORK=0 回合序列与基线一致。
自检结果以数字/路径/grep 计数随交付报告提交。终末验收由小林（UI/E2E）＋小陈（原始数据）执行，依据 PLAN V8 表＋SPEC §5；不过带证据返工。

---

## B4. V2 重新核验提示词（2026-11-30 深夜，复核退回；直接下发工程部）

你是 Patchbay 工程部执行者。上一批（`a93f147` / `30602d9` / `a0b625d` / `7ec6723`）复核未过，本轮只做**重新核验与定点补齐**，不许重开设计、不许扩范围。

【先读】
1. docs/REDESIGN-V2-PLAN.md **v1.1**：§5「首轮落地复核」是本次依据，5.2 是你要交的五件事
2. docs/REDESIGN-V2-SPEC.md **v1.1**：3.3.2 侧栏净删清单（已由小林 `8a51dd6` 落地，你只核不改）
3. docs/FORK-MERGE-SPEC.md（只查）、FORK-MERGE.md（只读）

【本轮不做的事】
不改 Sidebar 已落地结构（`#list-runs` 单一列表、`syncLinks`）；不重写 V1–V8 设计；不动 Doubao.exe；不新增 SPEC 外字段/状态。

【必须交的五件证据，缺一件算未过】
1. **真实链路 E2E（最高优先）**：起 8765（PB_FORK=1，真 9223/9224），走完 新建→讨论两轮→分叉→两列各发→合并→总结→回主线→再发一条。交付：操作时间线 + 每步 `/api/state` 的 `pid`/`boot_at`（合并前后必须不变）+ 截图。**禁止用 8880/mock/`fake-model` 页充当证据**；首轮那套 `localhost:8880` + `/api/state` 全程 `ERR_CONNECTION_REFUSED`，不算验收。
2. **E5b 视觉基线**：固定窗口尺寸（记录像素），拍 5 张基线：主控制台 / 分支态 / 双发展开 / 合并总结块 / 帮助弹层；再跑同一组操作拍对照图，给 `pixelmatch` 或等价 diff 的差异像素数与差异清单（阈值自定并写明）。
3. **≥40 条会话实例探针**：`tools/probe_v2_open_session.py` 补齐后在 ≥40 条的 WB 实例上跑，回答：滚动后首行是否变化（是否虚拟滚动）、行级有无 `data-conversation-id`、第 40 条能否 `open_session` 打开。现 `workbuddy.py:672–673` 是按"无虚拟滚动"写死的，探针结论与之不符必须回报，不许自行改匹配策略前不问。
4. **豆包侧创建校验的处置**：现只有 WB 调 `conversations.get`（pb_web.py:478–481），豆包 `exists` 恒真。二选一并说明依据：(a) 找到只读校验路径（不许切会话），(b) 明确写成已知缺陷（误杀风险 vs 第一句才炸），交小林记 KNOWN-ISSUES。
5. **七项原始数据自检**（B3 段原样，带数字）：① 转发 prompt 无"【交接】"；② 三态干跑 merge 记录在、summary/fallback 正确；③ 并发 10 同 sid 只 1 成功；④ 忙时 `/api/session/new`→409 runs_active 且 runs/ 无空目录；⑤ 合并前后 pid/boot_at 不变；⑥ 净删 grep `dispute|review|blocking` 只剩文档/旧数据/produced.source；⑦ PB_FORK=0 回合序列与基线一致。

【顺带复核（只报结果，不改）】
- 侧栏 DOM：仅 `#list-runs` 一份；`list-doubao|list-workbuddy|side-title` 零命中；点行不产生 `/api/open`。
- 文案：UI 里"豆包/WB"零命中，lane 列头与占位只出现小林/小陈。
- 控制板：「取消分支」「合并」同为 120px 宽同级按钮。
- 帮助里含"侧栏里列的是什么"一条。

【交付形态】
一个 commit（`verify: V2 复核证据 + 定点补齐 | 判据: …`），只含为过判据所需的修改；证据以数字/路径/截图文件随报告给。任一项不过，写清哪条不过、缺什么证据，不要用"已通过"含糊过去。终验仍由小林＋小陈执行。
