# 分叉与合并 · 施工规格（FORK-MERGE-SPEC）

> 版本 v1.0 · 2026-11-29
> 面向：工程部。本文件是**可派活的施工规格**，不含设计争论。
> 设计理由与已否决方案见 [FORK-MERGE.md](FORK-MERGE.md)；架构底座见 [ARCHITECTURE.md](ARCHITECTURE.md)。
> 两份文件冲突时，以本文件为准（第 10 节列出了本文件对原设计的修订）。

---

## 1. 范围

**V1 交付**

1. 主线可分叉出两条独立 `direct` run，各绑一台 harness，真并行执行。
2. 分叉期间两条 lane 零交流。
3. 合并时做**一次**互评（喂冻结快照），裁判判定统一 / 分歧。
4. 合并后回到主线**同树续写**，会话绑定不变。
5. 私聊（`@豆包` / `@WB`）升级为独立 run。
6. 双列 UI：裂开、血统提示、输入框定向/双发、合并收拢。

**明确不做（V1）**

| 项 | 理由 |
|---|---|
| 同 harness 多标签 | 客户端可能抢前台，抓取会静默失败。留 V2 实验线 |
| 每轮互评 | 见 FORK-MERGE.md §5.1，四条否决 |
| 分叉期间的任何交流通道 | 独立性会被逐步侵蚀 |
| 子 run 再分叉（深层树） | 深度锁一层是 `load_merged_view` 不需递归的前提 |
| 逐字流式动画（双列） | 两套定时器与 700ms poll 抢重绘 |

---

## 2. 术语

| 术语 | 定义 |
|---|---|
| **harness** | 一个 AI 客户端实例（豆包桌面端 / WorkBuddy） |
| **lane** | 一条 lane = 一台 harness 的独占执行位。V1 共 2 条 |
| **主线 run** | `kind=discuss`，长期存在，可分叉 |
| **子 run** | `kind=direct`，由分叉派生，单 lane，终态只读 |
| **段序列** | 主线 turn 的有序序列，分叉/合并以结构记录插入其中 |
| **快照** | 合并时对某 lane 最终产出的冻结副本，不可变 |
| **blocking** | 互评中四类硬问题之一；出现即判不统一 |

---

## 3. 门禁：T0 实测（先做，不改代码）

**目的**：验证两台 harness 客户端能否被同时驱动而不互相干扰。这是全部并行设计的事实前提。

**方法**：两个客户端各开一个会话，同一时刻各发一条消息。

**判据（原第 3 项拆为 3a / 3b）**

| # | 检查项 | 通过标准 |
|---|---|---|
| 1 | 焦点抢占 | 驱动 A 时，B 的窗口不被抢到前台，B 的输入不被打断 |
| 2 | 串台 | A 的回复不出现在 B 的页面/输入框，反之亦然 |
| 3a | 切会话影响（跨端） | 在 A 客户端内切会话，B 的抓取结果不变 |
| 3b | 切会话影响（自切） | A **正在生成**时切 A 自己的会话，A 的抓取必须仍落在原会话；做不到则必须返回明确错误码且原产出不丢（见 W4.5） |

**3b 的现状**：已交付的 `PROBE-RESULTS-FORK.md` 只覆盖 3a。3b 未实测，属 W4.5 的前置补测，不得以 3a 通过代替（见 §10 R18）。

**结论处理**

- 全部通过 → 按本文档全量开工。
- 任一项不过 → **冻结 W5 及其后所有任务**，重新评估并行形态（退化为"同进程串行、UI 分列"）。
- 输出：`docs/PROBE-RESULTS-FORK.md`，含原始现象与判定。

**时间盒**：半天。期间不要手动操作这两个客户端。

---

## 4. 数据模型

### 4.1 目录布局

```
runs/<run_id>/
  meta.json                          # run 元信息（见 4.2）
  bind.json                          # 会话绑定（见 4.4）
  turns/<seq:04d>-<lane>.json        # 每轮一个文件
  transcript.<lane>.md               # 按 lane 分文件追加
  snapshots/<seq:04d>-<lane>.json    # 每次分叉的一侧冻结产出，seq = fork 点
  merges/<seq:04d>-merge.json        # 每次合并一份，seq = 合并点
```

> ⚠️ **不要用单文件名 `merge.json` / `snapshots/<lane>.json`。** 主线可分叉多次（E4 验收场景），
> 同一 lane 会有多份快照、多个 merge —— 单文件名会静默覆盖，且覆盖后 `load_merged_view`
> 段序错乱但界面不报错。所有"每次分叉一份"的产物都必须带 `seq` 前缀。

`run_id` 格式：`YYYYMMDD-HHMMSS-mmm-N`（毫秒 + 同毫秒递增序号），例 `20261129-143012-337-1`。

### 4.2 `meta.json`

```json
{
  "run_id": "20261129-143012-337-1",
  "kind": "discuss",              // discuss | direct
  "parent_id": null,              // direct 必填，指向主线 run_id
  "fork_seq": null,               // direct 必填，指向 parent 的分叉点 seq
  "origin_lane": null,            // direct 必填：doubao | workbuddy
  "state": "running",             // 见第 5 节
  "topic": "……",
  "created_at": "2026-11-29T14:30:12+08:00",
  "updated_at": "2026-11-29T14:31:40+08:00"
}
```

### 4.3 `turn` 文件

```json
{
  "seq": 7,                       // run 内单调递增，从 1 开始
  "lane": "doubao",               // doubao | workbuddy | host
  "kind": "turn",                 // turn | fork | merge | conclude
  "agent": "doubao",
  "prompt": "……",
  "output": "……",
  "status": "ok",                 // ok | timeout | error
  "ms": 12345,
  "broadcast_id": null,           // 双发时挂在 host turn 上
  "fork_ref": null,               // merge 记录必填
  "ts": "2026-11-29T14:31:05+08:00",
  "sha256": "……"                  // 落盘时计算，用于校验快照不可变
}
```

**`sha256` 规则**：快照落盘时计算 `output` 的摘要，写入 `snapshots/<seq>-<lane>.json` 与对应 turn。
快照冻结后，任何对该 turn 的写入都被 `SnapshotFrozen` 拒绝（见 5.3）；校验用于兜底检测绕过断言的写入路径。
补抓属于正常流程，只发生在快照之前。

### 4.4 `bind.json`

```json
{
  "topic": "……",
  "at": "……",
  "lanes": [
    { "lane": "doubao", "session_id": "3845…", "title": "patchbay" },
    { "lane": "workbuddy", "session_id": "4283…", "title": "薇薇成长计划v5" }
  ],
  "broadcast_shared": []          // 预留：双发关联的 broadcast_id 索引
}
```

**兼容**：旧 `bind.json`（单份 `{doubao, workbuddy}`）读取时自动折叠为 `lanes[]`，不迁移、不改写。

---

## 5. 状态机

### 5.1 主线（`kind=discuss`）

```
running ──fork──▶ frozen ──merge 成功──▶ running
                    │
                    └─互评判分歧──▶ disputed ──采A/采B──▶ running
                                            └─回研讨会──▶ running
```

- **主线永不进入 `merged`。** （修订，见第 10 节 R1）
- `frozen` 期间只写 `fork` / `merge` / `conclude` 结构记录，拒普通 turn。
- `disputed` 是 `frozen` 的子状态：两侧理由已摊开、等待老板选择，仍拒普通 turn。
- **`conclude` 之后主线回 `running`，不新增终态。** 它是"这轮工作收口了"的标记，不是会话结束——
  老板随时可以接着谈。在 `frozen` / `disputed` 态收到 `conclude` 时，两个子 run
  **同事务转 `merged` 并释放 lane**，然后主线回 `running`。

### 5.2 子 run（`kind=direct`）

```
running ──合并决议产生──▶ merged（只读终态，不可再写、不可再分叉）
```

**`merged` 的触发点有三个，缺一都会泄漏 lane：**

| 触发 | 时机 |
|---|---|
| 合并判统一 | merge 记录写入主线的同一事务内 |
| 合并判分歧 | 进入 `disputed` 的同一事务内 —— **子 run 此时已完成使命** |
| 老板选「回研讨会」 | `/api/dispute` 处理内 |

> ⚠️ **lane 必须在子 run 转 `merged` 的同一事务内释放**，不能等 GC、不能等下一次操作。
> 主线要回 `running` 就必须重新拿到两条 lane；泄漏两次分叉之后，就会出现
> "明明没人跑却申请不到 lane"。`disputed` 期间两条 lane **也是已释放的**——
> 分歧是在等老板拍板，不是在占用算力。

### 5.3 写入断言

**所有状态约束落在写 turn 的唯一入口**（`RunStore.write_turn()`），调用方无法绕过：

| 当前 state | 允许写入 |
|---|---|
| `running` | 任意 `kind=turn` |
| `frozen` | 仅 `fork` / `merge` / `conclude` |
| `disputed` | 仅 `merge`（带 `chosen: "A"｜"B"`）与 `conclude`，拒普通 turn |
| `merged` | 无 |

`fork_seq` 写入后不可变；attempt 修改直接抛异常。

**补抓（`patch_turn`）与快照的边界** —— 这一块原稿自相矛盾，必须定死：

| 场景 | 允许 |
|---|---|
| `running` / `frozen` 态的 turn 补抓 | ✅ 允许，补抓后重算 `sha256` 并回写 |
| 快照已冻结后的 turn 补抓 | ❌ 拒绝，抛 `SnapshotFrozen` |
| 快照冻结本身 | 只在 `patch_pending == 0` 时执行 |

> 4.3 说"任何后续改写都会导致校验失败"，W3 却说"`patch_turn()` 后重算 `sha256`"——
> 这两句二选一会写出错的实现。正确规则：**补抓只在快照之前合法，快照之后一律拒绝**。
> 补抓是正常流程，不是篡改；被拦截的应该是快照之后的写入。

**`patch_pending`**：run 级计数器，`patch_turn()` 进入时 +1、退出时 -1。W8 的"补抓完成"
就判定它等于 0 —— 不要靠猜、不要靠延时等待，这个数就是判据。

### 5.4 分叉的原子性

`fork` 必须是一次原子操作：**写 `fork` 记录 + 主线转 `frozen` + 创建两个 `direct` run 的 `meta.json`**，三者同时成功或同时回滚。不允许出现"主线已冻结但子 run 没建出来"。

---

## 6. 接口契约

### 6.1 变更表

| 接口 | 变更 | 说明 |
|---|---|---|
| `GET /api/state` | **加** `runs[]`（每项 `{run_id, kind, state, lanes[], busy}`）+ `active_run`；**保留**平铺字段 | 平铺字段映射到 `active_run`，保证老调用方不断 |
| `POST /api/start` | **加** `kind`（默认 discuss）、`bind.lanes[]` | 兼容旧 `bind.{doubao,workbuddy}` |
| `POST /api/fork` | **新增** `{parent_id, tasks:{doubao, workbuddy}}` | 两任务都必填；原子操作见 5.4 |
| `POST /api/fork/cancel` | **新增** `{parent_id}` | 仅两侧均无产出时可用；主线回 `running`，子 run 转 `merged` 并释放 lane |
| `POST /api/merge` | **新增** `{parent_id}` | 触发快照 + 互评；前置见 W8 |
| `POST /api/dispute` | **新增** `{parent_id, choice}`，choice 取值 `"A"` / `"B"` / `"REOPEN"` | 分歧出口，三选一 |
| `POST /api/conclude` | **新增** `{run_id}` | 收口，写 conclude 记录 |
| `POST /api/next` | **加** `run_id`；只允许 **202（已入队）** 或 **409（拒绝）** 两种结果；`PENDING` 递增与入队同一临界区，出队与递减同一临界区 | 原全局判据在并行下会误伤另一条 lane；"先返回 ok 再丢弃"会让老板无法判断指令到底在不在跑（见 §10 R20） |
| `POST /api/stop` | **加** `run_id`；缺省停 `active_run` | 停止必须能停到具体 lane |

### 6.2 `/api/state` 兼容策略

保留原字段一个版本周期：

```
busy        := active_run.busy
busy_agent  := active_run.busy_agent
run_id      := active_run.run_id
```

外部调用方（组长接口）无需立即改造；新功能读 `runs[]`。

---

## 7. 工作分解

编号即执行顺序，**但 T0 门禁先于全部 W 项**（T0 过不了就没有 W1 之后）。每项独立可回滚。**所有新行为置于 `PB_FORK=1` 之后，默认关闭，老路径不动。**

### W1 · run_id 去撞名 + 目录布局

| 项 | 内容 |
|---|---|
| 位置 | `patchbay/store.py:20` |
| 改动 | `run_id` 改 `%Y%m%d-%H%M%S-<ms>-N`（`<ms>` 取 `time.time() % 1` 的千分位，即三位毫秒；`N` 为同毫秒内递增序号），**仅 `PB_FORK=1` 时启用**（关闭时保持旧秒级格式，否则 E5 不成立）；新增 `snapshots/` `merges/` 目录创建 |
| 判据 | 同一秒连开 10 个 run，目录互不覆盖；旧 run 目录仍可正常读取；`PB_FORK=0` 时 run_id 仍是旧格式 |
| 回滚 | 关闭开关即回旧格式，无需删代码 |
| 依赖 | 无 |

### W2 · 数据模型落地

| 项 | 内容 |
|---|---|
| 位置 | `patchbay/store.py`（新建 `RunMeta` 读写）、`turns/*` 文件名带 seq+lane |
| 改动 | 实现 4.2 / 4.3 / 4.4；`bind` 扩 `lanes[]`；旧 bind 自动折叠 |
| 判据 | 手工构造一棵「前缀 → fork → 左 → 右 → merge → 续写」样例树，字段齐全；旧 run 缺 `meta.json` 时按 `kind=discuss, parent=null, state=running` 默认 |
| 回滚 | `PB_FORK` 关闭时走旧格式 |
| 依赖 | W1 |

### W3 · 落盘拆分与快照不可变

| 项 | 内容 |
|---|---|
| 位置 | `store.py:49`（save）、`store.py:72/151`（rebuild/list） |
| 改动 | `transcript.<lane>.md`；快照在**补抓稳定后**才落；`patch_turn()` 后重算 `sha256` 并与快照校验 |
| 判据 | 两条 lane 并发写 100 轮，`transcript.*.md` 无字节交错；同一 turn 补抓前后快照 sha 一致；人为改写快照触发校验失败 |
| 回滚 | `PB_FORK` 关闭时单文件 transcript |
| 依赖 | W2 |

### W4 · 状态机 + 停止粒度

| 项 | 内容 |
|---|---|
| 位置 | `pb_web.py:28`（STATE）、`pb_web.py:1093`（409） |
| 改动 | `STATE` → `RUNS[run_id]`，保留 `active_run`；`CANCEL` / `pending` / `busy_agent` 改 per-lane；`/api/stop` 带 `run_id` |
| 判据 | 两条 run 同时在跑，停 A 后 B 继续产出；顶部状态条、侧栏角标按 lane 独立变化 |
| 回滚 | `RUNS` 与旧 `STATE` 双写一个周期 |
| 依赖 | W2 |

### W4.5 · harness 占用锁

| 项 | 内容 |
|---|---|
| 位置 | `pb_web.py:761`（`on_open`）、适配器 `open_session` 的所有调用点 |
| 改动 | lane 占用期间（该 harness 上任一 run `busy=true` 或 `patch_pending>0`），`open_session` 一律拒绝；锁按 **harness 粒度**加，不按 run |
| 判据 | ① A 正在生成时对 A 调 `open_session` → 返回 409 `harness_busy`，**A 的原产出完整不丢、仍落在原会话**；② A 空闲时同一调用成功；③ B 忙不阻塞 A 的切会话；④ **被拒之后 `transcript.<lane>.md` 与快照 `sha256` 均不变**——只凭返回 409 不足以判通过 |
| 回滚 | 关闭开关即回无条件切会话 |
| 依赖 | W4 |

> 这是 T0 判据 3b 的运行时兜底：3b 证明"切了会怎样"，W4.5 保证"切不了"。

### W4.6 · 权威入口的并行守卫（**进 V1**，见 §10 R25 / R26）

| 项 | 内容 |
|---|---|
| 位置 | `pb_web.py:2244` `/api/start`、`pb_web.py:2453` `/api/new`（两处都是 `_drain_queue(None)` + `_reset_pending()` + `CANCEL.clear()`）；下游 `on_start`（`pb_web.py:857`）、`on_new`（`pb_web.py:1131`） |
| 问题 | **两个入口，同一个洞。** `FORK=1` 时任一入口都清空**全部** lane 队列与 `PENDING`，另一条 lane 已被 202 的排队指令静默消失；`on_start` 无条件把 `busy` 置 false 并切 `active_run`；`on_new` 更狠——先跑 `on_retro`（`pb_web.py:1140`，**复盘本身会向 harness 发起一次生成**，等于往正忙的 lane 上叠一次请求），再重置 `STATE["run_id"]=""`、`turns=[]`、`busy=False`、`STOP.clear()`，把两条 lane 的实时视图一起抹掉。两处还都 `CANCEL.clear()`（全局遗留状态），会顺手解除别处的停止信号 |
| 改动 | 抽**一个**共享判定 `_authoritative_block()`（内部持 `LOCK`），`FORK=1` 且（任一 lane `busy` ∨ 任一队列非空）→ 两入口均返回 **409 `runs_active`**，要求先停。判定必须放在 handler **最前面，先于一切副作用**（含 `_drain_queue`、`_reset_pending`、`CANCEL.clear`，以及 `on_new` 里的 `on_retro` 复盘——复盘**本身会向 harness 发起一次生成**），且 drain + put 同临界区，避免"判完再被别处塞进一条"。禁止在两个 handler 里各写一份判断——那正是这个洞的成因 |
| 判据 | ① A 在跑时 `POST /api/start` → 409 `runs_active`；② A 有排队指令（已 202）时 `POST /api/new` → 409，且该指令随后仍被执行；③ 两条 lane 全空闲时两个入口均正常，且 `STATE` 重置只发生一次；④ `PB_FORK=0` 时两入口行为与 v1 完全一致；⑤ **`/api/new` 被拒后，两条 lane 的产出、`transcript.<lane>.md`、`STATE["turns"]` 均不变**；⑥ **`/api/new` 被拒时不得触发复盘**——`turns>=2` 的分支下若出现 `on_retro` 生成（`lane-timing.jsonl` 无新增、harness 无新请求、状态不出现"正在复盘上一场…"）才算过。守卫挪到复盘之后即判不通过 |
| 回滚 | 关闭开关即回旧行为（无 guard） |
| 依赖 | W4.5 |
| 备注 | 若将来要求"分叉进行中仍能开新话题"，正确做法是新增按 run 的"结束本话题"，**不是**放开这两个全局入口。`/api/new` 的 `on_new` 会重置全局 `STATE`，它天然是单 run 语义，不能复用于并行。另：**前端必须把这个 409 显式弹出来**（"有任务在跑，请先停止"）——后端拒绝而前端静默，用户体验与吞指令完全一样，等于白做 |

### W5 · Dispatcher 按 run 路由

| 项 | 内容 |
|---|---|
| 位置 | `pb_web.py:203` |
| 改动 | `CMD` 仍单队列；payload 带 `run_id`，按 run_id 投进该 lane 私有队列；`/api/next` 的 409 按 run 判。**执行端：每条 lane 一个常驻线程，各自阻塞在自己队列上 `take()`；不存在"全局 Worker 消费所有队列"**。线程间不共享 `_pw` 与 `relay._CACHE`（各线程自持）。**同一 run 目录的写入按 run 串行化，写入模型见本表末行** |
| 判据 | ① 两个 run 交错提交各 10 条，分别按序执行，零丢失零串台；② 同一 run 连续两条必有一条 409；③ **并行判据必须用真实 prompt、看墙钟 + 区间重叠**（见 §8 E7 / E7b），不得用忙等或纯 DOM 语句代测；④ **任何 `take()` 出去的指令，要么执行，要么可证明地重新入队**——只证明"没有那个 `continue`"不算；⑤ 同一 run 两 lane 并发写 200 轮，`seq` 无重复、无文件覆盖、段序与写入次序一致 |
| 回滚 | 关闭开关退化为单 run 直通 |
| 依赖 | **T0 通过** + W4 |
| 反模式 | 线程数少于 lane 数（含"一个 Worker 轮询所有队列"）即使队列分得再干净也不算通过。`Dispatcher` 的注释不得再写"只有一台执行 Worker" |
| 写入模型 | **单写线程 + 内存计数器**：启动扫一次目录定 `n` 初值，此后只在写线程内递增，**不在锁里做 IO**。`write_turn()` / `patch_turn()` / 结构记录三类消息走同一队列，同 run 严格 FIFO；调用方同步等 ack 取 `seq`，恢复同步返回契约。`fork_seq` 必须由同一计数器 `reserve()` 产出——**禁止调用线程读 `n`**（`pb_web.py:1347` 现为 `parent.n + 1`，异步化后该值不可信，会与真正写入的 seq 错开）。补抓若绕过队列，会排在 merge 记录之后落盘，直接触发快照校验失败。**该计数器以"run 目录单进程所有权"为前提**：若将来出现第二个进程写同一目录（多开、恢复工具），必须退回文件锁或目录派生，否则会静默重号 |

### W6 · 私聊独立成 run

| 项 | 内容 |
|---|---|
| 位置 | `pb_web.py:438/452`（`parse_mention` / `_ask(direct=True)`） |
| 改动 | 私聊不再是"当前 run 的直连"，改为创建 `kind=direct` 独立 run，带自己的 `run_id` / `transcript` / `bind` |
| 判据 | 某会话里 `@豆包` 发一句，产生独立 run 目录；主线 `turns/` 中查不到该轮 |
| 回滚 | 关闭开关后回退直连 |
| 依赖 | W3、W4 |

### W7 · 双列 UI

| 项 | 内容 |
|---|---|
| 位置 | `web/index.html` |
| 内容 | 分叉按钮（双 idle 才亮）；两栏分工弹窗（左豆包/右 WB，均必填）；裂开用 transform 或淡入，**不做宽度动画**；分叉点横线；血统带；输入框 + 分段控件（豆包/WB/双发，跟焦点列联动）；窗口 < 520px 转上下；双列不逐字，显示"正在生成…"。**第二列的"正在生成…"必须等该 lane 就绪后再显示，冷启动期间显示"接入中…"**（见 §9「第二 lane 冷启动」） |
| 判据 | 点左列后"发往"自动切豆包；一边在跑时合并按钮置灰；520px 以下自动转上下；`scrollTop` 在裂开动画后仍停在分叉点；**分叉瞬间第二列先显示"接入中…"，就绪后才转"正在生成…"**；"接入中…"**超过 3s 未就绪**必须转"启动失败，可重试"，不许无限转圈 |
| 回滚 | `PB_FORK` 关闭时保持现有单列 |
| 依赖 | W4 |

### W8 · 合并与互评

| 项 | 内容 |
|---|---|
| 内容 | 快照冻结 → 两侧互评（结构化 `{blocking, minor, verdict}`）→ 裁判判定 → 统一则写 merge 回主线 `running`；分歧则进 `disputed` |
| `blocking` 白名单 | 事实错误 / 与主线前提矛盾 / 违反老板约束 / 不可执行。其余归 `minor` |
| 合并前置 | **两侧 `state=idle` 且补抓完成**（两个条件，缺一不可） |
| 合并确认 | 弹窗展示两侧轮数（"豆包 12 轮 / WB 3 轮，确认双方都完成？"） |
| 判据 | 样例 1：一方含 blocking → 判分歧、进 `disputed`、主线不解冻。样例 2：仅 minor → 判统一、写 merge、主线回 `running` |
| 回滚 | 关闭开关不产生 merge 记录 |
| 依赖 | W3、W5 |

### W9 · 侧边栏树与合并视图

| 项 | 内容 |
|---|---|
| 内容 | 主线项下挂缩进子项、右上角角标；默认折叠；`load_merged_view` 按段序列拼接（前缀 → fork → 左 → 右 → merge → 续写），**不排序**；每条 turn 带 lane 角标 |
| 判据 | 二次分叉后，合并视图段序为 A1L/A1R/M1/续写/A2L/A2R/M2；与 `merges/` 下文件数一致 |
| 依赖 | W2、W8 |

---

## 8. 端到端验收

| # | 场景 | 通过标准 |
|---|---|---|
| E1 | 主线讨论 → 分叉 → 两边各产出 → 合并 → 互评统一 → 继续讨论 | 全程一条主线，段序列正确，会话未切换 |
| E2 | 同上，但互评判分歧 | 停在 `disputed`，老板点"采 A"后主线回 `running` |
| E3 | 分叉后只一边有产出 | 「取消分支」置灰（已产生结果不可撤销）；「合并」可用（两侧 idle 且 `patch_pending==0`） |
| E4 | 同一对会话连续分叉两次 | 深度恒为 1，段数 2，`load_merged_view` 无需递归 |
| E5 | 关闭 `PB_FORK` | 除已记录的采集修复（`adapters/doubao.py`，见 R26）外，全部行为等同 v1（单列、单 run、无 merge） |
| E6 | 并发停止 | 停 A，B 不受影响；再停 B，两列都进入 idle |
| E7 | 两条私聊并行（**真实 prompt**） | 两侧各发一句真实任务，从发出到两侧都拿到输出，**并行墙钟 ≤ 1.3 × max(tA, tB)**，其中 tA / tB 是两条**各自单独跑**同一句的实测时长，**基准必须取较大者，不许挑短的**；期间零指令丢失、零跨 lane 串台。**不得用忙等或纯 DOM 语句代测**——那只证明线程调度，不证明产品行为 |
| E7b | E7 的**白盒证据**（与 E7 同时验，缺一不算通过） | 每条 lane 记录 `[take_ts, done_ts]`，落 `runs/<run_id>/lane-timing.jsonl`；要求两区间**真实重叠**，且 `overlap ≥ 0.3 × min(len_A, len_B)`。`overlap = max(0, min(done_A, done_B) − max(take_A, take_B))`。**只认同一对**（同一 `parent_id` 下分属两条 lane 的两个 run，或同一时刻发起的两条 direct run）；**区间长度 < 5s 的记录不参与判定**——`lane-timing.jsonl` 里混有 `queue-check` 这类 0.03s 的探测条目，其阈值只有 0.01s，拿它凑重叠等于没验 |
| E8 | 占用期间切会话 | 对正忙的 harness 调 `open_session` 返回 409 `harness_busy`，原产出仍在原会话且完整 |

---

## 9. 风险与冻结条件

| 风险 | 触发 | 处置 |
|---|---|---|
| 客户端抢前台（T0） | T0 任一项不过 | 冻结 W5 及其后全部任务，重评并行形态 |
| 半成品进互评 | 补抓未完成即合并 | 合并前置两条件强制校验，缺一即拒 |
| 静默串台 | lane 占用期间被 `open_session` | **W4.5 占用锁**：lane 占用期间该 harness 拒绝一切切会话调用，返回 409 `harness_busy` |
| 静默吞指令 | 全局入口（`/api/start`、`/api/new`）在另一条 lane 忙时清空全部队列 | **W4.6 权威入口守卫**：`FORK=1` 且任一 lane 忙或任一队列非空 → 409 `runs_active`。判据看"被拒后原产出、transcript、`STATE["turns"]` 是否不变"，不看返回码<br>**为什么不能缓**：T0 判据 3b 已实测——生成中自切是 `timeout 183s`、0 字、答案仍在原会话 DOM 但没进记录，事后翻历史查不出来。**静默丢一轮比报错严重一个量级**，漏一个入口，用户拿到的就是这个 |
| 伪并行 | 队列分了、执行没分（一个 Worker 轮询所有队列） | 判据只能是 E7 的墙钟比值；队列长度、状态字段、`busy` 角标都不足以证明并行。W5「反模式」栏为此设 |
| 第二 lane 冷启动 | 首次起第二个 driver | **每 lane 约 850ms**（driver 启动 + CDP 建连，两条线程各付一份）。并发启动 → 首轮就绪约 0.85s；串行启动 → 约 1.7s。W7 的"接入中…"兜底超时按 **3s** 设（约 2 倍余量），按 850ms 设必误判。并行是**稳态**性质，冷启动不是 |
| 快照被改写 | 落盘路径漏校验 | `sha256` 校验，失败即报错并阻断合并 |
| 老调用方断链 | `/api/state` 改协议 | 平铺字段兼容一个版本周期 |
| 树变深 | 子 run 被允许 fork | `direct` 的 fork 入口直接断言拒绝 |

---

## 10. 修订记录

**R1–R6** 是相对 `FORK-MERGE.md` 的语义级修订。
**R7–R15** 是 SPEC 自检时发现的施工性问题。
**R16–R20** 是 T0 验收后按实测结论下的修订，其中 R16、R20 属**返工项**——T0 交付时 W1–W9 已按旧口径全部提交，这两条不是新功能，是把已交的东西改对。

| # | 原稿 | 修订 | 原因 |
|---|---|---|---|
| **R1** | §3.1：主线 `frozen` 收到 merge 后转 `merged`，`merged` 拒一切写入 | **主线不进 `merged`**，merge 成功后直接回 `running`；`merged` 只用于子 run | 原稿 §2 说"主线解冻继续"，与 §3.1 表格自相矛盾。老板最终要求"接上上次工作后面"，主线必须可写 |
| **R2** | §11 待决：合并后"上下文新开、新起一棵树" | 改为**同树续写**：段序列在同一主线增长，会话绑定不动，不 rebind、不切标签 | 老板明确"接上上次的工作后面，不要另起会话"。原稿与拍板冲突 |
| **R3** | §7.6：合并按钮"两边都 idle 才亮" | 加第二个条件：**两侧补抓完成** | `patch_turn()` 会改写落盘 turn；快照必须后于补抓稳定，否则拍到半成品 |
| **R4** | §8：`/api/next` 409 依据"队列非空" | 改为**按 run 的 pending** | 全局判据在并行下会误伤另一条 lane |
| **R5** | §8：`frozen` 进入条件未写时序 | 明确 `fork` 为原子操作（记录 + 主线冻结 + 两侧 run 创建） | 否则会出现"主线已冻结但子 run 不存在"的中间态 |
| **R6** | §5.1 表格"①②③④照旧" | 改为引用条目标题 | 原文编号在节内指代不清 |
| **R7** | §4.1：`merge.json` / `snapshots/<lane>.json` 单文件名 | 改 `merges/<seq>-merge.json` / `snapshots/<seq>-<lane>.json` | 主线可分叉多次，单文件名静默覆盖，覆盖后段序错乱且不报错 |
| **R8** | §5.2：子 run 只写终态，未写 lane 何时释放 | 三个触发点（统一/分歧/回研讨会）同事务释放 | 不写会泄漏 lane，两次分叉后"没人跑却申请不到" |
| **R9** | §4.3 与 W3：sha256 规则二选一 | 补抓只在快照前合法，快照后拒绝 | 两处表述矛盾，照任一实现都会错 |
| **R10** | §7 W1 与 §8 E5 冲突 | W1 的 run_id 格式受 `PB_FORK` 控制 | 否则关掉开关 run_id 仍变，E5"等同 v1"不成立 |
| **R11** | §3 叫 T0，W5 依赖写 "W0" | 统一为 T0 | 文档里没有 W0，工程部无法解析依赖 |
| **R12** | §8 E3 引用"7.6" | 改直接写判据 | SPEC 第 7 节是工作分解，没有 7.6 小节，是死链接 |
| **R13** | §5.1：`conclude` 后主线状态未定义 | 回 `running`，不新增终态 | 状态机留空会让人自己发明一个状态 |
| **R14** | §6.1：有「取消分支」按钮却无对应接口 | 补 `POST /api/fork/cancel` | E3 验收直接引用这个按钮，没接口就验不了 |
| **R15** | §5.3：`disputed` 只允许 `conclude`，但采A/采B 必须写 merge 记录 | 改为允许 `merge`（带 `chosen`）与 `conclude` | 只写 conclude 会丢掉段序列里的合并标记，`load_merged_view` 漏段 |
| **R16** | §7 W5 只写"按 run_id 投进该 lane 私有队列"，未写执行端拓扑 | 补强约束：**lane 数 = 常驻执行线程数，各自阻塞在自己队列上 `take`；没有全局 Worker** | 原文只说"投进私有队列"，把它读成"一个 Worker 消费所有队列"不算违规——这是我留的口子。实测该口径下第二条私聊指令被 `continue` 丢弃，V1 没有并行 |
| **R17** | §9 把 harness 占用锁只写成风险处置，未列任务 | 新增 **W4.5**，判据：A 生成中对 A 调 `open_session` → 409 `harness_busy`，原产出不丢不串 | 只在风险表里写"处置"等于没人负责，`on_open` 至今没有任何断言 |
| **R18** | §3 判据 3 只覆盖"切 A 不影响 B" | 拆为 **3a（跨端）** 与 **3b（自切）**；3b 未实测，由 W4.5 前置补测 | 3a 测的是"切 B 不影响 A"，而真正的风险是"切正在跑的 A 自己"；两者不是一件事 |
| **R19** | 多处把并行收益表述为"便宜一个量级" | 补一句：**并行是稳态性质，冷启动不是**——每 lane 冷启动约 **850ms**（driver 启动 + `connect_over_cdp` 建连，两条线程各付一份）。并发起两条 → 首轮就绪约 0.85s；串行起 → 约 1.7s | 冷启动这段直接决定 W7：第二列不能在分叉瞬间就显示"正在生成"，否则界面声称在跑而 lane 还没起来 |
| **R20** | §6.1 `/api/next` 只写"409 按 run 判"，未约束成功路径 | 只允许 **202 已入队 / 409 拒绝**；`PENDING` 增减与入队/出队同一临界区；禁止"返回 ok 后丢弃"。W5 判据同步收紧为：**任何 `take()` 出去的指令，要么执行，要么可证明地重新入队** | 现实现 `DISPATCH.take()` 已出队，随后 `continue`，指令蒸发且前端不报错；`PENDING` 提前递减还让同一指令可无限重复提交。另："没有那个 `continue`"只能证明写法改了，不能证明数据不丢 |
| **R21** | R19 用"2362 − 1515 = 847ms"表述冷启动 | 改为：**每 lane 约 850ms**；并发起 ≈ 0.85s，串行起 ≈ 1.7s；W7 兜底超时 **3s** | 1515ms 是忙等窗口内耗时，不是该 lane 的完成时刻，两者相减得不到"第二条慢多少"。算式语义不成立，且按 850ms 设兜底必误判 |
| **R22** | §8 E7 基准写"单边单独跑的 1.3 倍"，"单边"指哪条未定 | 基准固定为 **max(tA, tB)**，并写明"不许挑短的" | 两条跑的是不同句子，工程部挑短的那条当基准，判据就形同虚设。不采用"≤ 串行 × 0.7"：长短悬殊时（如 28s / 12s）理想并行已是串行的 0.70，卡线即误杀 |
| **R23** | E7 只有墙钟这一种黑盒证据 | 补 **E7b**：每 lane 记 `[take_ts, done_ts]` 落 `runs/<run_id>/lane-timing.jsonl`，要求区间真实重叠且 `overlap ≥ 0.3 × min(len_A, len_B)` | 两台 harness 生成时长本就差得大，串行也可能碰巧落进 1.3 倍。**墙钟证明结果，区间重叠证明结构**，缺一即可被近似数据绕过 |
| **R24** | W5 只写"lane 线程各自持有 RunStore"，未约束同 run 并发写 | 改为**按 run 目录串行化**：单写线程 + 内存计数器（启动扫一次目录定初值，此后仅在写线程内递增），`seq` 不入调用方、不在锁内做 IO；`fork_seq` 由同一计数器 `reserve()` 产出 | 实例隔离只在"一 run 一 lane"时成立。`fork` 写 parent、`merge` 由两条子 run 线程写同一个 parent 目录时都会撞；根因是 `store.py:213` 构造时 `self.n = self._last_seq()` 各数各的，实例锁只挡住了同实例。另：锁内扫目录做 IO，200 轮验收会又慢又难查 |
| **R25** | 未涉及 `/api/start`；初稿只堵一个入口 | 新增 **W4.6**（状态：**进 V1**），范围扩为 `/api/start` + `/api/new` 两入口共用一个 `_authoritative_block()`：`FORK=1` 且任一 lane 忙或任一队列非空 → 409 `runs_active` | 验收发现的后门，且**不止一处**：`pb_web.py:2244` 与 `pb_web.py:2453` 是同一段 `_drain_queue(None)` + `_reset_pending()` + `CANCEL.clear()`，只堵前者等于修一扇门留一扇。`on_new` 还会重置全局 `STATE`（`run_id`/`turns`/`busy`/`STOP`），并行时把两条 lane 的实时视图一起抹掉。与 R20 的"要么 202 要么 409"直接冲突。进 V1 的判断依据：R20 卖的是"我点了它就在跑"，只要还有一个入口能无声吞指令，这句话就是假的 |
| **R26** | E5 写"全部行为等同 v1"，但 `patchbay/adapters/doubao.py` 有未提交的采集修复（模型按钮改 `data-testid`、兼容 MiMo 名） | 该修复**不锁进 `PB_FORK`**，单独 commit；E5 措辞改为"**除已记录的采集修复外**与 v1 一致"，例外写入验收记录 | 它修的是豆包客户端升级导致按钮选择器失效，属**默认路径修复**，不是分叉功能的一部分。把它藏进开关，等于开关关着时默认路径继续坏——例外要显式可追溯，不能为了措辞好看而牺牲可用性 |

---

## 11. 参考

- 设计理由与否决清单：[FORK-MERGE.md](FORK-MERGE.md)
- 回合流水线与裁判：[ARCHITECTURE.md](ARCHITECTURE.md)
- 第一代实现记录：[DEV-V1.md](DEV-V1.md)
- 已发现的关键代码位置：`store.py:20`（run_id）、`store.py:49`（save 追加）、`store.py:58`（bind 覆盖）、`store.py:72/151`（按文件名排序）、`pb_web.py:28`（STATE）、`pb_web.py:203`（Dispatcher）、`pb_web.py:438/452`（私聊直连）、`pb_web.py:1093`（409）、`relay.py:23`（交接标记）
