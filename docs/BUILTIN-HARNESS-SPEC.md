# 内置 Harness 与上下文存储 · 设计稿 v0.1

> ⚠️ **本稿已被 [HARNESS-V2-SPEC.md](HARNESS-V2-SPEC.md) 取代，只作历史留存，不要照着实现。**
> 差异要点：上下文载体（`turns` 重建 + N=6 截断 → 独立 `ctx/` JSONL 真源）、
> provider 表（多 provider → 单个 `builtin`）、托管范围（拉起网关 → 只做只读探活）、
> CDP 侧补偿（不做）。逐条见 V2 文档 §8。
>
> 状态：**待评审**。第 9 节「待拍板」没有结论前不写 `builtin.py`。
> v0.1：2026-12-13 初稿
>
> **相关**：[ARCHITECTURE.md](ARCHITECTURE.md) 第 2 节适配器层、[FORK-MERGE-SPEC.md](FORK-MERGE-SPEC.md) 的 run/snapshot 结构。
> 本文档定的 ctx 格式**会被后续版本的记忆系统直接读取**，改格式前先读第 8 节。

---

## 1. 定位与边界

### 这一版做

1. 新增第三条 lane `builtin`：自己拼 prompt、自己发 HTTP、自己管上下文。
2. 上下文真源落到 `runs/<run_id>/ctx/<lane>.jsonl`，**append-only**。
3. 网关可配置：用户填 `base_url` / `api_key_env` / `model` 就能接任意 OpenAI 兼容上游。
4. 可选择性经 billion-context 代理（把 `base_url` 指到它的 `/bili/` 前缀）。

### 这一版不做

- **不给 CDP lane（豆包 / WorkBuddy）做上下文管理。** 那两边的上下文归客户端，patchbay 每轮只递一句话是有意为之。见 [ARCHITECTURE.md](ARCHITECTURE.md) 的适配器分工。
- **不做记忆系统**（Provider / 召回 / 推理）。这一版只保证 ctx 结构能被它以后直接读。
- **不做 CDP lane 的提示词对齐、上下文上限、换会话提示。** 已评估后否决：那等于用工程手段去补偿一个设计上就不该由 patchbay 管的东西。

### 不变量（改代码前先确认没破坏）

| # | 不变量 | 为什么 |
|---|---|---|
| I1 | CDP lane 行为零改动 | 朋友在用的路径不能受影响 |
| I2 | 未配置 `builtin` 时内置 lane 不启用、不报错 | 默认安装行为不变 |
| I3 | ctx 是可重放的纯数据，视图 = f(ctx) | 可复现、可 fork、可给记忆系统读 |
| I4 | ctx 只追加，不改写、不删除 | 版本可回溯 |

---

## 2. 目录布局

```
runs/<run_id>/
  ctx/
    builtin.jsonl          上下文真源（append-only，永不重写）
    builtin.lock           单写者锁（进程内已有写线程，落盘仅防多开）
  turns/                   既有：每轮 JSON（不改）
  snapshots/               既有：fork 冻结快照（不改）
```

- **一个 lane 一个文件**。`doubao` / `workbuddy` 不产生 ctx 文件。
- ctx 与既有 `turns/` **冗余但不冲突**：`turns/` 是审计与 UI，`ctx/` 是模型输入真源。两者由同一个 `Turn` 落盘时写入。
- fork：子 run 的 `ctx/builtin.jsonl` 以**复制父 run 到 fork_seq 为止**的内容开头，再追加一条 `fork` 记录。之后父子互不影响。

---

## 3. JSONL 记录类型

每行一个 JSON 对象，必须有 `v`（格式版本，当前 `1`）与 `t`（类型）。未知 `t` 的行**读取时跳过并告警**，不报错——为以后加记录类型留后路。

### 3.1 `run` —— 文件首行，且只有一条

```json
{"v":1,"t":"run","run_id":"20261213-193000-a1b2","lane":"builtin",
 "created_at":"2026-12-13T19:30:00","parent_run":"","fork_seq":null,
 "model":"deepseek-v4.1-flash","gateway":"bili","gateway_version":"0.1.219"}
```

`gateway` 取 `direct` / `bili` / `""`（未知），只做审计，**不参与视图构建**。

### 3.2 `sys` —— 系统提示词，一个 epoch 一条

```json
{"v":1,"t":"sys","epoch":1,"at":"2026-12-13T19:30:00",
 "sha256":"9f2c…","text":"你是 patchbay 里的讨论者……"}
```

- `sys` 是**冻结的**：写入后该 epoch 内每轮发送的字节完全相同。
- 需要改系统提示词 = 追加一条 `epoch+1` 的 `sys`。这会打断上游前缀缓存与 bili 的会话亲和，**属于显式操作，必须在 UI 上让用户知道。

### 3.3 `msg` —— 消息

```json
{"v":1,"t":"msg","id":"m00007","epoch":1,"turn_id":"0007",
 "role":"user","origin":"peer","content":"……",
 "at":"2026-12-13T19:31:02"}
```

| 字段 | 说明 |
|---|---|
| `id` | 文件内唯一、单调递增、**永不复用**（`m00001` 起） |
| `epoch` | 属于哪一代系统提示词 |
| `turn_id` | 对应 `turns/` 里的序号，没有则为 `""`（如 fork 复制来的） |
| `role` | `user` / `assistant` / `system` |
| `origin` | `host`（老板）/ `peer`（对端 lane 的话）/ `self`（本 lane 自己的输出）/ `fork`（从父 run 复制来） |
| `content` | 原文，**不做任何截断或改写** |

助手消息额外带（失败时也要有，缺省给空）：

```json
{"role":"assistant","status":"ok","finish_reason":"stop",
 "usage":{"prompt_tokens":1234,"completion_tokens":56,"total_tokens":1290},
 "error_kind":""}
```

### 3.4 `fold` —— 一次压缩

```json
{"v":1,"t":"fold","block":"b1","at":"…","epoch":1,
 "range":["m00003","m00020"],"range_sha256":"…",
 "summary":"……（喂给模型的摘要正文）",
 "originals":"ctx.b1.jsonl","supersedes":null}
```

- `range` 是被折叠消息的闭区间 id。
- `originals` 指向折叠前原文的独立副本文件名（相对 `ctx/`）；**允许为空**——原文本来就还在本文件里，这个副本是给以后做 GC 留的保险。
- 同一段可以再折一次（`supersedes` 指向被替代的 block），形成分层摘要。

### 3.5 `unfold` —— 撤销一次折叠

```json
{"v":1,"t":"unfold","block":"b1","at":"…","reason":"模型要求还原细节"}
```

折叠不改原文，所以 `unfold` 只是让视图重新露出该区间。

### 3.6 `fork` —— 本文件由复制而来

```json
{"v":1,"t":"fork","parent_run":"20261213-180000-9c8d","parent_seq":42,"at":"…"}
```

`parent_seq` 指明复制到父 run 的第几条记录为止。

---

## 4. 视图构建（纯函数）

```python
def build_view(records) -> tuple[list[dict], dict]:
    """返回 (要发给模型的消息列表, 诊断信息)。必须是纯函数。"""
```

规则，按顺序：

1. 取**当前 epoch**（最后一条 `sys` 的 `epoch`）；早于该 epoch 的 `msg` 不参与视图（保留在文件里）。
2. 顺序遍历 `msg`，遇到被活跃 `fold` 覆盖的区间就替换成一条摘要消息（`role` 沿用被折叠区间中**最后一条 assistant** 的 role，没有就用 `user`）。
3. 已被 `unfold` 的 block 不再覆盖。
4. 前缀 `sys` 恒定放在最前。
5. 不做任何截断。视图只由 ctx 决定。

**为什么坚持纯函数**：这是 I3。任何"发送时顺手拼一句时间戳""随机化一下措辞"都会同时打断上游前缀缓存和 bili 的会话亲和。

---

## 5. 三条硬约束

### C1 字节稳定

同一份 ctx 连续构建两次，`json.dumps(view, ensure_ascii=False, sort_keys=True)` 的 sha256 必须相等。
**断言写在 `build_view` 里**（debug 模式），跑测试时打开。

发送到上游的 system prompt **必须逐字节来自 `sys` 记录**，不允许运行时拼接时间、run_id、lane 名。

### C2 压缩可逆

- `fold` 只加记录，**不动原文**。`unfold` 是纯视图操作。
- 任何时刻都可以从 JSONL 重建出「折叠前」和「折叠后」两种视图。
- 这条是给记忆系统的硬要求：以后要判断「哪句是原始决策」，必须能拿到原文。

### C3 只追加

- 进程内所有写操作走既有的 `_writer_for(store.dir)` 写线程（FIFO），与 `turns/` 同级串行。
- 文件损坏时的处理：**尾部半行丢弃并告警**，不重写文件。
- 不做自动清理。真要清理，出一份独立的 GC 工具 + 审计日志。

---

## 6. 上游端点配置（Endpoint）

> **术语**：这一节讲的是「内置 harness 往哪里发模型请求」，即**上游端点**。
> 它和「模型网关」不是一个东西——网关是指把订阅账号转成 OpenAI 兼容接口的本地服务
> （社区里有多个 MIT 实现，patchbay **不内置、不托管**）。层级关系是：
>
> ```
> builtin 适配器 → [可选的模型网关 :18088 / :18788 bili] → 厂商 upstream
>                        ↑ 用户自己装、自己跑
> ```
>
> 对 patchbay 来说这三段收敛成一个字符串，见下文。

### 6.1 只保留一个可配置入口

思路照 **dsh-mnemon 的 Provider**：patchbay 只提供「一个可配置的接口 + 一个链接」，
用户自己去选、自己装、自己填。**不内置任何网关**。

因此配置面只有三项，全部指向**同一个 URL**：

| 键 | 必填 | 说明 |
|---|---|---|
| `builtin.base_url` | 是 | OpenAI 兼容根地址，**编译进去全部上游信息** |
| `builtin.api_key_env` | 否 | 存密钥的**环境变量名**（不是密钥本身），默认 `PATCHBAY_LLM_KEY` |
| `builtin.model` | 是 | 模型 id，原样透传给上游 |

`patchbay.local.json`（已被 `.gitignore` 保护）：

```json
{
  "builtin": {
    "base_url": "http://127.0.0.1:18088/v1",
    "api_key_env": "PATCHBAY_LLM_KEY",
    "model": "deepseek-v4.1-flash",
    "timeout": 900
  }
}
```

对应 `config.py`（沿用现有 `_value` 风格，env > local > default）：

```python
BUILTIN_BASE_URL = str(_value("builtin_base_url", "PB_BUILTIN_BASE_URL", ""))
BUILTIN_KEY_ENV  = str(_value("builtin_key_env",  "PB_BUILTIN_KEY_ENV", "PATCHBAY_LLM_KEY"))
BUILTIN_MODEL    = str(_value("builtin_model",    "PB_BUILTIN_MODEL", ""))
```

### 6.2 三类填法（同一份代码路径）

| 用户想接 | `base_url` 怎么填 | 需要什么 |
|---|---|---|
| 厂商直连 | `https://api.deepseek.com/v1` | 厂商 key |
| 本地模型网关 | `http://127.0.0.1:18088/v1` | 网关自己起好 + 它发的 key |
| 经 bili 压缩 | `http://127.0.0.1:18788/bili/http://127.0.0.1:18088/v1` | bili 起在 18788 |

**patchbay 不需要知道这三种情况有什么区别。** 这是本节最重要的设计目标：
把对上游的依赖收敛成一个字符串，上游怎么变都与 patchbay 无关。

### 6.3 协议范围：这一版只走 OpenAI chat

WB 系网关实测只实现 `GET /v1/models` 与 `POST /v1/chat/completions`（含 stream），
**没有** `/v1/messages`（Anthropic）、**没有** `/v1/responses`。
bili 虽然多协议，但下游网关不支持就无从发挥。

所以 `builtin` 这一版**只实现 OpenAI chat completions 一条线**，不设 `api` 切换字段。
以后要加多协议，那是独立一版，且必须先确认目标网关支持。

### 6.4 启动探测（只提示，不启用）

服务启动时做一次**非阻塞**探测：

```
GET {base_url}/models  超时 1s
  → 200：把模型 id 列表记进 STATE，UI 显示「上游可用：deepseek-v4.1-flash, hy3…」
  → 其它：静默忽略，不报错、不阻塞启动、不影响 CDP lane
```

约束：

- **只探测，不托管**。patchbay 不启动、不停止、不配置任何网关进程。
- 探测失败**不是错误**。用户可能本来就没配 `builtin`。
- 探测结果**不缓存到磁盘**，每次启动重探。

### 6.5 文档里给什么

`builtin.base_url` 的说明旁边放一段「可选网关」列表，只列名称、许可证、仓库链接，
**不含安装脚本、不含账号说明**：

| 网关 | 许可证 | 形态 | 链接 |
|---|---|---|---|
| （社区实现，用户自选） | MIT | Go / Docker / Python | 用户自己查 |

具体仓库名在实现后的 `docs/` 里列，且**只写到「这是一个可选的上游实现」这一层**，
不提账号池、不提订阅、不提风控。

### 6.6 设计取舍

- **只做三个字段**：上游 / 协议 / 路径全部编码进 `base_url`。patchbay 不发明自己的
  provider / account / pool 概念——那会同时和社区网关、bili、以及以后的记忆系统撞车。
- **key 走环境变量名**，不写明文，与 `config.py` 现有风格一致。
- **`base_url` 为空 = builtin lane 不启用**（I2）。`get_adapter("builtin")` 抛 `ValueError`，
  与现在未知 lane 的行为一致，不需要新的错误路径。
- **同 `(run_id, lane)` 粘同一把 key**：run 首条 ctx 记录里落 `key_ref`（变量名），
  后续轮次读它，避免号池轮询打碎前缀缓存。

---

## 7. 与 billion-context 的接法

这一节**不需要 patchbay 写任何代码**——bili 是「用户自己装的另一个可选网关」，
接法就是 §6.2 表里的第三种填法。

| 档 | 配置 | 谁在压缩 |
|---|---|---|
| 被动（默认） | `base_url` 指 `…/bili/<上游>/v1`，bili 侧开 `autoFold` | bili 在转发前自己折 |
| 主动（可选） | 同上，另由 builtin 处理 bili 注入的 `compress`/`decompress`/`acp_status` tool_call | builtin 自己折，写回 ctx |

被动档零改造，第 3 节的 `fold` / `unfold` 记录先只用于**主动档**和未来记忆系统。
被动档下 ctx 里始终是完整历史，bili 的折叠发生在它自己的账本里。

**降级**：`base_url` 走 bili 时，若上游返回 `400 no stable conversation identity`
或连接失败，**本轮改直连上游**并在 `Turn.extra` 记 `{"gateway_degraded": "bili"}`。
不能因为一层可选优化把主链路打死。

**前缀亲和的前提（硬约束）**：bili 靠「每轮重发的历史消息链」识别会话，
所以 `build_view()` 的输出必须逐字节稳定（见 §5 C1）。这条不是建议，是接 bili 的
前置条件——system prompt 里每轮注入时间戳，等于每轮新建会话、从零折叠。

---

## 8. 给记忆系统留下的接口

下一版接记忆系统（Source / Strategy 那套）时，只认这几样：

| 记忆系统要的 | ctx 从哪给 |
|---|---|
| 哪些是原始决策 | 未折叠的 `msg` 原文（C2 保证拿得到） |
| 这段属于哪一轮、谁说的 | `msg.turn_id` / `msg.origin` |
| 哪些是摘要、覆盖了哪些原文 | `fold.range` + `fold.summary` + `fold.supersedes` |
| 历史怎么演变的 | 按文件行序读（append-only，天然有序） |
| 本次上下文中实际送了什么 | `build_view(ctx)` 的输出 |

**只外接接口，不照搬实现**。dsh-mnemon 的 Source / Strategy 是受信任的进程内 JS，patchbay 不引入 DSH 运行时，只借用它「View = 本轮唯一不可变上下文视图」这个约定。

---

## 9. 验收断言

| # | 断言 | 怎么验 |
|---|---|---|
| A1 | 未配置 `builtin` 时，`/api/state` 与改造前字段完全一致 | 起服务对拍 |
| A2 | ctx 连续两次 `build_view` 的 sha256 相等 | 单测 |
| A3 | `fold` 后 `unfold` 能还原出与折叠前逐字节相同的视图 | 单测 |
| A4 | JSONL 尾部写入半行时能正常加载（丢弃半行 + 告警） | 单测 |
| A5 | fork 出的子 run 前 N 条 ctx 与父 run 逐字节一致 | 单测 |
| A6 | 接 bili 时同一 run 只出现一个 session id | 看 bili.log |
| A7 | bili 不可达时本轮自动降级直连，`Turn.extra.gateway_degraded == "bili"` | 单测 + 手动断网 |
| A8 | 启动探测失败（上游不通）时服务正常起来，CDP lane 行为不变 | 手动断开上游后起服务 |
| A9 | patchbay 进程不 spawn / 不 kill 任何网关进程 | `grep` 代码 + 起服务看进程树 |

---

## 10. 待拍板

1. **`origin` 的取值够不够？** 现在 `host` / `peer` / `self` / `fork` 四种。要不要区分「老板插话」和「老板给的开场任务」？记忆系统可能想区分。
2. **epoch 变更要不要进 `turns/`？** 现在只进 ctx。改了系统提示词在 UI 上是不是该留痕？
3. **被动档下 ctx 要不要也记 bili 的折叠？** 现在不记（bili 折叠在它自己账本）。好处是 ctx 保持完整，坏处是「实际送了什么」查不到。倾向不记，因为 bili 的 `/acp` 面板本身能查。
4. **`timeout` 默认 900 是否沿用 `_ask_now` 的 900**？现在写 900，与 CDP lane 一致。

---

## 11. 明确不做（决策记录）

写在这里，防止以后有人重新提。

| 不做的事 | 否决理由 | 记录于 |
|---|---|---|
| 给 CDP lane（豆包/WB）做上下文压缩 | 上下文归客户端，patchbay 每轮只递一句正是**不接管**它；做了反而是误导 | 2026-12-13 |
| CDP lane 提示词对齐「对方可能忘了」 | 本质是用工程补偿镜像的记忆劣势；记忆外化到文件后该问题消失 | 2026-12-13 |
| 内置 lane 设上下文上限去对齐 CDP | 同上，属强行拉平，两边本就不该一样 | 2026-12-13 |
| CDP lane「该开新会话了」提示 | 同属补偿类改动，用户明确否决 | 2026-12-13 |
| 内置模型网关（转协议 / 账号池） | ① 依赖订阅端内部接口，会失效；② 需特定账号；③ 风险从用户转移到 patchbay 项目；④ 社区已有多个 MIT 实现 | 2026-12-13 |
| 抄一份网关源码「自己搭」 | 对抗性代码，官方改指纹即全部失效；追更负担自担，且没有社区分摊 | 2026-12-13 |
| 内置 dsh-mnemon 或引入 DSH 运行时 | 它是 DSH 宿主侧插件（进程内 JS，非独立服务，无 HTTP 端口），patchbay 引入 DSH 太重 | 2026-12-13 |

正确做法统一为：**边界定在协议上，把自己对上游的依赖收敛成一个字符串。**
