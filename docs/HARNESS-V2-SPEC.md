# 内置 Harness · 架构定稿 v2.2

> 2026-12-13 起 · 承接《模型插件 · 架构定稿 v1.6》，并在其基础上改了五处实质内容。
> **改动的部分以本文件为准，没改的部分 v1.6 仍然有效；冲突时以本文件为准。**
>
> **v2.1（2026-12-14）**：并入评审意见并逐条核实后的结论。四处实质改动：
> ① ctx 读取加增量缓存 + 视图侧硬预算（§4.6）；
> ② 「失败即阻断接力」改为「不阻断、也不许顶替」（§5.5，这条修的是存量 bug）；
> ③ 新增 `runs/` 保留策略（§4.7）；
> ④ 新增 driver 能力分层，切 `openai` 后必须补的 7 处调用（§3.4）。
> 另有两条评审意见**明确不做**，理由见 §9；一条只作备案（§6.6）。
>
> **v2.2（2026-12-14）**：老板逐条拍板后的定稿。五处实质改动：
> ① **槽位与 driver 解耦**：左右两列是位置，driver 是每场会话各自选的，两列可任意组合（§3.5）；
> ② **删掉视图硬预算**（v2.1 §4.6 的 R1）——不截断历史，只在真正装不下时报一句人话（§4.6）；
> ③ **删掉「记压缩」设想**——网关是本地反代、自己不压缩，前提不成立（§9）；
> ④ `runs/` 保留策略改为**后端只出数字和标记，界面由前端做**（§4.7）；
> ⑤ 用户点停止的那一轮 `error_kind = "cancelled"`（§5.2 / §5.3）。
> 另有两条小修补：epoch 变更往 `turns/` 留痕（§4.3）、`_wb.ensure()` 不再杀掉正在运行的 WB（§6.6）。
> **v2.1 里「硬预算」「截断占位」「`lane` 即客户端」三种表述均已作废，以本版为准。**

---

## 0. 一句话

**一个协议，每个槽位各自一个 driver，上下文由我们落盘重建，号池和网关都在 patchbay 外面。**

（v1.6 的「号池在 patchbay 外面」保持不变；v2.0 再往前一步：**网关也在外面，patchbay 连托管都不做**。
v2.2 再补一句：**driver 是「槽位怎么说话」，不是「槽位是谁」**——左右两格用什么都行。）

---

## 1. 六条定死

1. **协议只有一种**：OpenAI 兼容 `POST /v1/chat/completions`。所有网关按这个说话。
2. **driver 只有两种**：`openai`（HTTP，我们管上下文）和 `cdp`（驱客户端，客户端管上下文）。
   WB 网关、社区各种网关、内置 harness 都只是 `openai` 的两行配置，不是两个类。
3. **两条 lane 是两个槽位，不是一个客户端**（v2.2 改）。
   一场会话固定有左、右两个位置；**每个位置各自选一个 driver**（豆包桌面端 / WB 桌面端 / 内置 harness），
   两列可任意组合，也可以两边选同一个客户端。
   **v1.6/v2.0/v2.1 里「lane 就是豆包或 WB」的说法作废**——那是在 lane 与客户端绑死的前提下写的。
   - **代码里的 `"doubao"` / `"workbuddy"` 两个字符串继续用，但语义已改为「槽位 id」**（左 / 右），
     不再代表用哪个客户端。改名要动 90 多处后端 + 60 多处前端，收益为零、回归风险极高，**不改**。
   - 新增第三条 lane 仍然不做（理由同上，且会动 fork 拓扑与前端两列布局）。
4. **宿主编排零改动，但不是全零**——改动面是 **1 处编排 + 4 处接入 + 3 个新文件**，见第 3 节。
5. **网关不归 patchbay 管**，并且**不内置、不托管、不抄源码**。
   patchbay 只填一个 `base_url`，最多加只读探活。理由见第 9 节。
6. **历史不截断**（v2.2 改）。上下文视图**不设任何上限**，历史有多长就发多长；
   只有在**上游真的装不下**时才报一句可读的错，见 §4.6。理由：正常 harness 会话也不设上限，
   前缀缓存已经把「重发历史」的成本压到很低。

---

## 2. 术语：五个词不要混

v1.6 里「网关」一词同时指了两样东西，落地时极易写错，v2.0 先钉死。
v2.2 又拆开了「lane」与「driver」，因为原来一个词背了两个意思（位置 + 客户端）。

| 词 | 指什么 | 谁决定 | 示例 |
|---|---|---|---|
| **槽位（slot）**<br>即原 lane | 一场会话里的左 / 右，决定「谁先接话、话交给谁」 | patchbay 硬编码两个 | 左槽 / 右槽（内部 id `doubao` / `workbuddy`） |
| **driver** | 这个槽位怎么跟背后的模型说话 | **每场会话创建时选定，之后不可改** | `cdp:doubao` / `cdp:workbuddy` / `openai` |
| **模型网关** | 把订阅账号转成 OpenAI 兼容接口的本地进程 | **用户自己装、自己跑** | `127.0.0.1:18088/v1` |
| **上游端点** | driver 实际 POST 的那个 URL | 用户配置 | `https://api.deepseek.com/v1` |
| **人格名** | 记录和界面上「这谁说的」 | **跟着槽位走，不跟 driver 走** | 左=小林，右=小陈 |

**为什么人格名跟槽位、不跟 driver**：一场会话中途如果两个槽位都换成内置 harness，
若人格名跟 driver 走就会出现两个「小林」，记录里分不清谁说的。跟槽位走，则**谁说的永远能从位置判断**，
而「这个位置当时用的是哪个客户端」另有字段可查（§4.3 的 `bind.lanes[].driver`）。

链路：

```
槽位(左/右) → 该槽位这场会话选定的 driver
                ├── cdp:doubao / cdp:workbuddy → 本机客户端（客户端管上下文）
                └── openai → [可选的模型网关 :18088 / :18788 bili] → 厂商 upstream
                              ↑ 用户自己装、自己跑、自己负责
```

对 patchbay 来说，后两段**收敛成一个字符串** `base_url`。这是最重要的设计目标：
**把自己对上游的依赖收敛成配置，而不是收敛成代码。**

---

## 3. 改动面：1 处编排 + 4 处接入 + 3 个新文件

行号基于 2026-12-13 的 `main`（= `7662521 release: v1.0.3`）。

### 3.1 新增

| 文件 | 内容 | 关键点 |
|---|---|---|
| `patchbay/adapters/openai.py` | `OpenAIAdapter(Adapter)`，实现 `ask()` | 只发 HTTP，不碰 CDP、不碰 store；`timeout` / `on_progress` / `should_stop` 三个入参都要接 |
| `patchbay/ctx.py` | ctx 的读写 + `build_view()` | `build_view` 必须是**纯函数**（第 4 节） |
| `patchbay/upstream.py` | 上游端点配置读取 + 探活 | 复用 `config._load_local()`，不新增配置文件 |

### 3.2 修改

| 位置 | 改什么 |
|---|---|
| `patchbay/adapters/base.py:9-25` | ✅ **已完成**。`Turn` 加 `usage` / `finish_reason` / `error_kind` 三字段（带默认值）+ `error_kind_of()` |
| `patchbay/relay.py:103` `get_adapter()` | 签名加 `driver` 参数、`_CACHE` key 改 `(name, driver)`、按 driver 造适配器（§3.5）。**`_CACHE` 的 key 不再是 lane 名** |
| `patchbay/store.py` `bind_lanes()` / `bind_sessions()` | 每条 lane 多读一个 `driver` 字段，缺失时按位置补默认值（§3.5）。**老档案不改写** |
| `pb_web.py:1320-1331` | `_create_session` 三条拦截按 driver 分流（§3.5） |
| `pb_web.py:1893`（**编排层，只此一处**） | `send_text = text` 改为「该槽位用内置 driver 时，`send_text = build_view(...) + text`」；否则保持原样 |
| `patchbay/config.py` | 加三个 `BUILTIN_*` 常量，复用 `_load_local()` |

**为什么 `get_adapter` 必须改**：它是 adapter 唯一入口——`pb_web._ad()`（`1131`）、`relay.run()` 自检（`128-129`）、`pb.py:40` 都调它。不改它，配置文件写了没人读。

**注意 `_ad("doubao")` 与解耦的冲突**：`pb_web.py:1131` 的豆包专属分支（端口探测、桌面端拉起）在 `get_adapter` **之前**执行，且写死 `if name == "doubao"`。槽位解耦后这个判断的正确含义是「**左槽且左槽用 `cdp:doubao`**」，
所以它要改成 `if driver_for(name) == "cdp:doubao"`（查这场会话的 bind，没有就按位置默认）。
不改的话：左边选了 WB，仍然会去探测豆包端口、拉起源码——**看着能用，其实在空转**。

**为什么上下文不放 `ask()`**：adapter 不该知道 store，那是分层污染。

**为什么放 `_ask_now`**：lane 线程内执行，`run_store` 已拿到（`1806`），此时本轮 turn 尚未落盘，读出来的正好是「发这条之前的全部历史」。

### 3.3 明确不动

`on_next` 的接力选择（**例外：§5.5 的失败轮出口，那一处要改**）、`relay.role_guard` / `auto_guard` 的注入、
`_auto_after` 判停（**例外：§5.5 的失败出口与连续失败熔断**）、fork / merge / summary 的落盘、
`_authoritative_block` 守卫、`load_merged_view`、`RunStore` 的写线程与 seq 规则、
`relay.other()` 的轮换语义（永远是「另一个槽位」，与 driver 无关）。

**⚠️ 与 v2.1 的一处更正**：v2.1 把 `_ad("doubao")` 的豆包专属分支列为「明确不动」，**v2.2 起不成立**——
槽位解耦后，那段逻辑的成立条件是「左槽且用豆包」，必须跟着 driver 走（见 §3.2 最后一段）。

改错一处，之前两周的验收全废。

### 3.4 driver 能力分层（v2.1 新增，切 `openai` 前必须先做）

**问题**：`pb_web.py` 现在假定每个 lane 的 adapter 都是 CDP 适配器，直接调它的方法。
切成 `openai` driver 后，这些调用全部 `AttributeError`，而它们分布在前端一加载就会走到的路径上
（启动自动刷新），所以表现为**一打开页面就报错**，不是用到才报。

CDP 适配器有、`openai` driver 没有的方法（`patchbay/adapters/workbuddy.py` /
`patchbay/adapters/doubao.py` 里的定义位置一并列出）：

| 方法 | CDP 侧 | `openai` 侧 |
|---|---|---|
| `sessions()` | `workbuddy.py:709` / `doubao.py:1246` | 无（没有「客户端会话」这个概念） |
| `current_session()` | `workbuddy.py:725` / `doubao.py:1261` | 无 |
| `current_model()` | `workbuddy.py:581` / `doubao.py:1105` | 无，改由配置里的 `model` 给出 |
| `models()` | `workbuddy.py:615` / `doubao.py:1145` | 无，改由配置里的 `models` 给出（可空） |
| `session_exists()` | `workbuddy.py:732` | 无 |
| `rename_session()` | `workbuddy.py:753` | 无 |
| `fetch()` | `workbuddy.py:384` / `doubao.py:904` | 无（补抓是 CDP 专属能力） |

**7 处必须补防御的调用点**（行号基于 v1.0.3）：

| 位置 | 调用 | 改法 |
|---|---|---|
| `pb_web.py:528` | `getattr(ad, "session_exists", None)` | 已有防御，确认 driver 切换后返回 `None` 不误判 |
| `pb_web.py:1431-1434` | `on_sessions`：`ad.sessions()` / `ad.current_session()` / `ad.current_model()` | 用 `getattr`；该 lane 用内置 driver 时**直接返回 `{"ok": True, "items": [], "current": "", "builtin": True}`**，不询问、不拉起 |
| `pb_web.py:1453-1454` | `ad.current_model()` / `ad.models()` | 用 `getattr`，缺失时回落到配置里的 `model` / `models` |
| `pb_web.py:1490` | 切会话后 `ad.current_session()` 核对 | 内置 driver 没有会话可切，**这段整体跳过** |
| `pb_web.py:1870`、`pb_web.py:1879` | `_ask_now` 内 `ad.current_session()` 核对 | 同上，内置 driver 跳过核对 |
| `pb_web.py:2133-2138` | 补抓 `getattr(ad, "fetch", None)` | 已有防御，确认 `None` 时静默放弃 |

**分层写法（写死，别用 `hasattr` 散落判断）**：在 `patchbay/adapters/base.py` 加一个能力声明，不要靠猜：

```python
class Adapter:
    name = "base"
    kind = "cdp"          # "cdp" | "openai"
    has_sessions = True   # 是否有客户端会话概念
```

- CDP 适配器保持默认值，一行不改。
- `OpenAIAdapter.kind = "openai"`、`has_sessions = False`。
- `pb_web.py` 里所有「问会话 / 切会话 / 列模型」的地方，先判 `ad.has_sessions` 或 `ad.kind`。
- **前端也要跟着改**：`web/index.html:2173` 的 `syncLinks` 对内置 driver 的 lane 不请求 `/api/sessions`，
  也就不会因为「读不到会话」而在侧栏铺红字。判断依据用 `/api/state` 里带的 lane driver 类型（新增字段，见下）。
- **v2.2 补充**：`kind` 只回答「是不是 CDP」，**不回答「具体是哪个客户端」**。
  具体客户端由 bind 里的 `driver` 回答（`cdp:doubao` / `cdp:workbuddy`）。两者别混用：
  代码里要做「是不是豆包」的判断时，查 `driver`，不要查 `kind`。

**`/api/state` 新增只读字段**（A1 要求「改造前一致」，所以**只有该场会话的 driver 与位置默认值不同时才出现**）：

```python
# 该场会话的 bind 里，每条 lane 的 driver
STATE["drivers"] = {"doubao": "cdp:doubao", "workbuddy": "openai"}
# 两个槽位都是位置默认值（cdp:doubao / cdp:workbuddy）时，这个键整个不出现
```

前端判断依据：**读不到 `drivers` 就按位置默认值处理**（左 `cdp:doubao`、右 `cdp:workbuddy`），
也就是走改造前的老路径——这样「没做过任何配置」的表现与 v1.0.3 逐字节一致，A1 才成立。
读到 `drivers` 时，值为 `openai` 的槽位**不请求 `/api/sessions`**（§3.5）。

**这条同时解释了「启动拉起 WB」**：全项目 `_wb.ensure()` 只有一个调用点
（`patchbay/adapters/workbuddy.py:93`，在 `_connect()` 的 except 分支），但前端一加载就调
`syncLinks(true)`（`web/index.html:3710`）→ 对两 lane 各发 `/api/sessions` →
`WorkBuddyAdapter.sessions()` 第一行 `page = self._connect()` → 连不上 → except → `_wb.ensure()` → 拉起 WB。
所以「启动就把 WB 拉起来」是**前端一次自动刷新的副作用**，不是启动逻辑。
按本节改完后，内置 driver 的槽位不再被询问会话，`syncLinks` 也不会为它发 `/api/sessions`，
这条触发链就断了。**但「不主动问」不等于「不会杀」**——WB 正开着却没带调试端口时，
`_wb.ensure()` 仍然会 `kill()` 再 `launch()`。v2.2 要求一并修掉（加 `allow_kill=False`），见 §6.6 第 3 条。

### 3.5 槽位与 driver 解耦（v2.2 新增，本版最大改动）

**老板的原话**：「左右本身是等价的，没必要不平衡化，就是选 harness 而已，
就算是豆包，也可以选择在左或者右，甚至两边都选豆包，wb 和内置 harness 同理。」

**现在代码把三个角色压在两个名字上**（已核实，基于 v1.0.3）：

| 名字 `"doubao"` / `"workbuddy"` 现在同时承担 | 具体证据 |
|---|---|
| ① 位置（左 / 右） | `pb_web.py:121 LANE_NAMES`、`patchbay/store.py:16 LANES`、`pb_web.py:730` 的 `zip(("doubao","workbuddy"))` |
| ② 用哪个客户端 | `patchbay/relay.py:108-118 get_adapter()` 按名字硬编码 `DoubaoAdapter` / `WorkBuddyAdapter` |
| ③ 身份（人格名） | `patchbay/relay.py:10 PERSONA_NAME = {"doubao": "小林", "workbuddy": "小陈"}` |
| ④ 轮换方向 | `patchbay/relay.py:60 other()`：「不是 doubao 就是 workbuddy」 |
| ⑤ 豆包专属逻辑 | `pb_web.py:1131 _ad()` 的 `if name == "doubao"` 分支（端口探测、桌面端拉起、`doubao_channel` 状态） |

**改法：把 ② 从名字里拿出来，放进每场会话自己的档案（`bind.json`）。**
①③④⑤ 全部不动。

```json
{
  "topic": "……",
  "lanes": [
    {"lane": "doubao",     "driver": "cdp:doubao",    "session_id": "…", "title": "…"},
    {"lane": "workbuddy",  "driver": "cdp:workbuddy", "session_id": "…", "title": "…"}
  ]
}
```

- `driver` 取值三种：`cdp:doubao` / `cdp:workbuddy` / `openai`。
- **老档案没有 `driver` 字段 → 按位置推断默认值**（左 `cdp:doubao`、右 `cdp:workbuddy`），
  **不迁移、不改写老文件**。这样现有 `runs/` 全部能打开，行为与改造前完全一致（A1 的判据）。
- `driver` **创建后不可改**。改它等于换记忆，上下文全丢。UI 只读展示，不给编辑入口。

**`get_adapter` 的签名必须变**（这是唯一一个「改了但名字没改」的地方）：

```python
# patchbay/relay.py
def get_adapter(name: str, driver: str = ""):
    """name 是槽位 id（doubao/workbuddy），driver 是这场会话选定的驱动。
    driver 为空时按位置推断默认值——老档案与既有调用方因此不用改。"""
```

`_CACHE` 的 key 变成 `(name, driver)` 二元组：同一个槽位在场与场之间可能换 driver，
缓存必须跟着换；否则第二场换了 driver 还在用第一场的适配器。

**为什么 `_CACHE` key 不能只留 `name`**：`_ThreadLocalCache` 是按线程隔离的，
一个槽位一个常驻线程，如果 key 只留名字，切换 driver 后拿到的是旧实例——
表现为「配置改了没生效」，而且不报错。

#### 三条必须补的拦截（`_create_session`，`pb_web.py:1314`）

| 位置 | 现状 | 改法 |
|---|---|---|
| `pb_web.py:1320-1322` | 两条 lane 都**必须**有 `session_id`，否则 `ValueError("两边都要选会话")` | 按 driver 判：`cdp:*` 必须有 `session_id`；`openai` **必须没有**（有就是脏数据，直接忽略并告警） |
| `pb_web.py:1325-1328` | 同一 `session_id` 全局独占 | 只对 `cdp:*` 执行；`openai` 无 `session_id`，天然跳过 |
| `pb_web.py:1330-1331` | 两条 lane 都做就绪 / 存在性校验 | 只对 `cdp:*` 执行；`openai` 跳过（它没有客户端可校验） |

#### 分两步走（老板拍板）

| 步 | 范围 | 为什么这么切 |
|---|---|---|
| **第一步** | 左右两列**都能**选 driver，但**两列不能选同一个**（同 driver 直接拒绝，提示「两列不能选同一个客户端」） | 现有代码假定两 lane 天然不同（`other()` 是二元判断、全局 `session_id` 独占），同 driver 会撞上没预料的分支。先把「左右等价」跑稳，风险最低 |
| **第二步** | 放开同 driver（两边都豆包 / 都 WB / 都内置） | 需要先确认 `other()` 改成按槽位轮换后，同 driver 下不会出现「双方等同一个页面」的并发打架。到时候用 A21 先验 |

**同 driver 的真正难点不在建会话，在并发**：两个槽位都用 `cdp:doubao` 时，
两个 lane 线程会各自持有一个 `DoubaoDeskAdapter`，但底层是**同一个 CDP 端口、同一个页面**。
现有 `_ThreadLocalCache` 保证「一线程一实例」，但**没有保证两个实例不会同时操作同一页面**。
这是第二步要先验证的事，不是加个 if 能解决的。

#### 界面约定（前端由朋友做，后端只保证信息够用）

- `/api/state` 与 `/api/runs/<id>/bind` 里每条 lane 带 `driver`（见 §3.4 的 `STATE["drivers"]`）。
- 新建会话时，两个槽位各出一个下拉：`豆包桌面端 / WB 桌面端 / 内置 harness`。
  磁盘上已有的客户端会话列表只对 `cdp:*` 拉取（内置选项不需要列表）。
- 分叉（fork）出的子 run **继承父 run 的 driver，界面上置灰**，并提示「分叉自 XX，不能换」。

---

## 4. 上下文：真源、格式、视图

### 4.1 为什么改掉 v1.6 的「N=6 截断」

v1.6 的方案是：从 `turns` 里按 `agent == lane` 取最后 6 轮，拼成一个字符串当 prompt。
三个问题：

1. **滑窗每轮都在动前缀。** v1.6 §6 自己已经点了这个交互：「第 7 轮起 N=6 滑窗每轮挤掉最早一轮、
   『更早 n 轮已省略』的计数也在变，前缀每轮都动，缓存收益基本归零」。
   也就是说截断方案和前缀缓存**天然互斥**。
2. **截断不可逆。** 被丢掉的轮次在 prompt 里没有了，但也没有任何结构能说明「丢了什么」。
   以后要做记忆系统，需要判断「哪句是原始决策」——截断方案给不出原文。
3. **`turns` 是审计日志，不是模型输入。** 拿审计格式当 prompt 真源，
   等于让展示层和运行层耦合；以后改 UI 就可能改坏模型输入。

v2.0 改为：**ctx 自有真源文件（append-only）+ 视图由纯函数从 ctx 算出**。
这样前缀稳定（前 6 轮纯追加）、压缩可逆（折叠只加记录）、以后记忆系统能直接读。

### 4.2 目录与文件

```
runs/<run_id>/
  ctx/
    left.jsonl            ← 左槽的上下文真源（append-only，永不重写）
    right.jsonl           ← 右槽的上下文真源
  turns/                  ← 既有，不改（审计与 UI）
  snapshots/              ← 既有，不改（fork 冻结）
  bind.json               ← 既有，新增每条 lane 的 driver 字段（§3.5）
```

- **只有用内置 driver 的槽位产生 ctx 文件。** 用 CDP 的槽位不产生（上下文在客户端里）。
- **v2.2 改名**：v2.0/v2.1 写的是 `ctx/workbuddy.jsonl`（按 lane 名命名），槽位解耦后那样会误导——
  左槽用内置时文件该叫什么？改成 `left.jsonl` / `right.jsonl`，**按位置命名，与 driver 无关**。
  老 run 里如果是 `workbuddy.jsonl`，读取时按「右槽」处理（只读兼容，不改写老文件）。
- ctx 与 `turns/` 冗余但不冲突：`turns/` 是审计，`ctx/` 是模型输入真源，两者在同一次落盘时写入。
- **fork**：子 run 的 ctx 以「复制父 run 到 fork_seq 为止」开头，再追加一条 `fork` 记录，之后父子互不影响。
  子 run 的 `bind.json` 继承父 run 的 driver（§3.5），**不可改**。

### 4.3 记录类型

每行一个 JSON 对象，必须带 `v`（格式版本，当前 `1`）与 `t`（类型）。
**未知 `t` 读取时跳过并告警，不报错**——为以后加记录类型留后路。

**`run`** — 文件首行，且只有一条：

```json
{"v":1,"t":"run","run_id":"20261213-193000-a1b2","lane":"workbuddy",
 "layers":[{"lane":"doubao","driver":"cdp:doubao"},{"lane":"workbuddy","driver":"openai"}],
 "created_at":"2026-12-13T19:30:00","parent_run":"","fork_seq":null,
 "model":"deepseek-v4.1-flash","key_env":"PATCHBAY_LLM_KEY","upstream":"gateway"}
```

> **v2.2 改动**：`lane` 字段保留（该文件属于哪个槽位），新增 `layers` 数组记录**两个槽位各自的 driver**。
> 只写自己那一个不够——同一个 ctx 文件的视图构建要知道「对端是谁在说什么」，
> 而 `role` 只有 `user`/`assistant` 两个抽象角色，人与人的区别靠 `origin` 表达（§4.3）。
> 老文件没有 `layers` 时按位置默认值推断（§3.5）。

**`sys`** — 系统提示词，一个 epoch 一条：

```json
{"v":1,"t":"sys","epoch":1,"at":"2026-12-13T19:30:00","sha256":"9f2c…","text":"……"}
```

`sys` 写入后，该 epoch 内每轮发送的字节必须完全相同。要改系统提示词 = 追加 `epoch+1` 的 `sys`；
这会打断前缀缓存与 bili 的会话亲和，**属于显式操作，UI 必须让用户知道**。

> **v2.2 拍板：epoch 变更要进 `turns/`。** 只写 ctx 的话，界面上看不出「第 6 轮开始说话风格突变」的原因；
> 半年后翻记录，那段突变无法解释。做法：追加 `sys` 记录的**同时**往 `turns/` 写一条
> `agent="host"`、`status="ok"`、`output="〔人设已切换：<旧 sha256 前 8 位> → <新 sha256 前 8 位>〕"` 的 turn，
> `prompt=""`。这条 turn **不参与接力**（`agent` 不是槽位 id，§5.5 的筛选天然排除它），
> 只作可见留痕。每月最多发生几次，成本可忽略。

**`msg`** — 消息：

```json
{"v":1,"t":"msg","id":"m00007","epoch":1,"turn_id":"0007",
 "role":"user","origin":"peer","content":"……","at":"2026-12-13T19:31:02"}
```

| 字段 | 约束 |
|---|---|
| `id` | 文件内唯一、单调递增、**永不复用**（`m00001` 起） |
| `epoch` | 属于哪一代系统提示词 |
| `turn_id` | 对应 `turns/` 的序号，没有则 `""` |
| `role` | `user` / `assistant` / `system` |
| `origin` | `host`（老板）/ `peer`（对端 lane 的话）/ `self`（本 lane 输出）/ `fork`（复制来的） |
| `content` | 原文，**不做任何截断或改写** |

> **v2.2 补充 `origin`**：`host` 再细分一个**是否开场任务**的只读标记，但不新增取值类型——
> 按老板拍板采用「只在记录里多一个词」的最小方案：`host` 保持不变，
> `run` 首轮那条 `host` 消息额外带 `"opening": true`，其余不带（缺省 `false`）。
> 这样统计时既能回答「这次讨论的目标是开头定的还是中途改的」，又不用把 12 处
> `_host_turn` 调用点全部改成分支判断（只有 `pb_web.py:1404` 与 `:1620` 两处是开场）。
> **为什么不拆成 `opening` / `interject` / `veto` 三种取值**：
> 「这算插话还是否决」没有客观标准（「不对，但第二部分可以」算哪种？），
> 现在拆等于把猜测写进不可逆的落盘记录；将来真要算，用关键词在**分析时**判，
> 判错可以重跑，落盘错要迁移全部历史。

assistant 消息额外带（失败时也要有，缺省给空）：

```json
{"role":"assistant","status":"ok","finish_reason":"stop",
 "usage":{"prompt_tokens":1234,"completion_tokens":56,"total_tokens":1290},
 "error_kind":""}
```

**`fold`** — 一次压缩：

```json
{"v":1,"t":"fold","block":"b1","at":"2026-12-13T20:01:00","epoch":1,
 "range":["m00003","m00020"],"range_sha256":"…",
 "summary":"……（喂给模型的摘要正文）","supersedes":null}
```

`range` 是被折叠消息的闭区间 id。`supersedes` 指向被本次替代的旧 block，形成分层摘要。

**`unfold`** — 撤销一次折叠：

```json
{"v":1,"t":"unfold","block":"b1","at":"2026-12-13T20:05:00","reason":"模型要求还原细节"}
```

折叠不改原文，所以 `unfold` 只是让视图重新露出该区间。

**`fork`** — 本文件由复制而来：

```json
{"v":1,"t":"fork","parent_run":"20261213-180000-9c8d","parent_seq":42,"at":"2026-12-13T20:10:00"}
```

### 4.4 视图构建（纯函数）

```python
def build_view(records) -> tuple[list[dict], dict]:
    """返回 (要发给模型的消息列表, 诊断信息)。必须是纯函数。"""
```

规则，按顺序：

1. 取**当前 epoch**（最后一条 `sys` 的 `epoch`）；早于该 epoch 的 `msg` 不参与视图（保留在文件里）。
2. 顺序遍历 `msg`；遇到被活跃 `fold` 覆盖的区间，替换成一条摘要消息
   （`role` 沿用被折叠区间中**最后一条 assistant** 的 role，没有就用 `user`）。
3. 已被 `unfold` 的 block 不再覆盖。
4. 前缀 `sys` 恒定放在最前。
5. **不做滑窗截断。视图只由 ctx 决定。**
6. **不做预算保护**（v2.2 删掉 v2.1 的 R1）。视图**不设上限**，
   历史有多长就发多长；装不下由上游报错，我们在 §4.6 把它翻译成人话。
   理由见 §4.6。

`build_view` 的入参是**记录列表**，不是文件路径——这样单测可以喂内存里的记录。

### 4.5 三条硬约束

**C1 字节稳定。** 同一份 ctx 连续构建两次，`json.dumps(view, ensure_ascii=False, sort_keys=True)`
的 sha256 必须相等。发送到上游的 system prompt 必须**逐字节来自 `sys` 记录**，
不允许运行时拼接时间、run_id、槽位名、driver 名等任何动态内容。

> 这条不是洁癖：bili 靠「每轮重发的历史消息链」识别会话。system prompt 里每轮注入时间戳，
> 等于每轮新建会话、从零折叠，比不接 bili 更慢更贵。

**C2 压缩可逆。** `fold` 只加记录、不动原文；`unfold` 是纯视图操作。
任何时刻都能从 JSONL 重建出「折叠前」和「折叠后」两种视图。

**C3 只追加。** 所有写操作走既有 `_writer_for(store.dir)` 写线程（FIFO），与 `turns/` 同级串行。
文件尾部半行损坏时**丢弃半行并告警，不重写文件**。**不自动删任何 ctx 文件**；
GC 走 §4.7 的独立提示 + 手动确认，不塞进写入路径。

### 4.6 不设上限；只在装不下时说人话（v2.2 重写）

**v2.1 原本在这里设计了「硬预算 + 超限截断」，v2.2 整体删掉。** 老板的判断：

> 「不要给限制，正常的 harness 会话也没有这样限制，说明这个价格是能接受的。
> 并且就算长时间没发，下一次发也只收第一次的全部未缓存，后面继续吃缓存，
> 除非每发一次就隔很长时间，否则没必要，所以不要放限制了。」

**为什么他是对的**：

1. **前缀缓存已经把成本压住了**。我们每轮发出的历史，前面部分一个字节都不变（§4.5 C1 保证了这一点），
   所以重发 5 万字里真正按全价算的只有新增的那几百字。缓存**有保质期**（通常几分钟到几小时），
   隔很久才发一次会从零算一次——但这与「历史长」无关，与「发得稀」有关，设上限治不了。
2. **截断会伤害这版最想要的东西**。这版的核心卖点就是「内置 harness 记得住前面」，
   一旦砍掉最早的部分，长对话就退化回失忆状态，等于把功能砍一半来省一点钱。
3. **上限的主要作用是防报错，不是省钱**。模型有个「一次最多能装多少」的硬顶，
   超过就是 400 错误。但这个错误**必须真撞上才知道我接的这家装多少**——
   与其拍一个数字（拍小了正常对话被砍，拍大了形同虚设），不如**不设，撞上了给一句人话**。

**取而代之的两条（写死）**：

**R1 装不下时给可读的错。** 上游返回 400 / 422 且错误信息里出现上下文长度相关字样时
（`context_length` / `maximum context` / `too long` / `max_tokens` / `token limit` / `reduce the length` 等，
匹配词表放 `patchbay/upstream.py`，大小写不敏感），`error_kind` 判 `too_long`（新增取值，见 §5.2），
UI 文案：

> 这段对话太长了，模型装不下。建议新开一场继续，或换一个能装更多字的模型。

**不自动截断、不自动新开会话、不自动摘要**——三样都别做，让用户自己决定。
报错信息里**必须带上本轮实际发了多少字**（便于用户判断是真长还是别的问题）。

**R2 记录每轮实际发出的体量。** 每轮 turn 落盘时带 `usage.prompt_chars`（本轮实际送出的正文字符数）。
不显示在界面上，只在排查账单异常时能翻出来。**这是诊断数据，不是控制手段**——
它不触发任何行为。

> **为什么不做「显示长度」**：老板明确说不要。且界面上多一个数字，用户会当成一个「该注意了」的信号，
> 而它其实什么信号都不是。

**v2.1 的 R2（读取增量缓存）保留，但降级为可选优化。**
实测 20,000 条 ctx（≈10,000 轮）全量解析 103 ms，占一轮请求（8–30 s）的 0.5%，用户无感。
所以它**不进第一版**，等真有人抱怨再补。补的时候要求不变：
缓存 key 必须含 `mtime` 与 `size`（只按 mtime 会漏同秒两次写）、按 run 数 LRU、进程重启清空、只读路径不改文件。

### 4.7 `runs/` 保留策略（v2.2 定：后端只出数据，界面归前端）

**现状（已核实）**：全项目 grep `cleanup` / `retention` / `prune` **一个都没有**，只有手动删
（`_delete_run_tree`，`pb_web.py:966`；入口 `/api/delete`，`pb_web.py:3138`）。
所以「磁盘会一直涨」是**既有问题，不是 ctx 引入的**。

**量级（实测，单轮 turn 文件 indent=2、中文按 3 字节）**：

| 规模 | 占用 |
|---|---|
| 单个 turn 文件 | ≈ 3.3 KB |
| 一个 run（50 轮） | ≈ 0.16 MB |
| 一个 run（200 轮） | ≈ 0.64 MB |
| 1,000 个 run × 50 轮 | ≈ 0.31 GB（加 ctx 副本约 ×2 → 0.6 GB） |
| 重度用一年（10,000 个 run） | ≈ 6 GB |

**v2.2 决定：分界面与后端两半，后端这一版做完，界面由朋友做。**

后端要做（本版）：

- **只读统计接口** `GET /api/runs/stats`：
  ```json
  {"ok": true, "runs": 1234, "bytes": 402653184,
   "keep_days": 90, "keep_gb": 2, "over": true, "over_reason": "size"}
  ```
  只算不删，**不缓存结果也不落盘**（每次请求现算，run 数量在万级时耗时毫秒级）。
- **阈值可配**：`PB_RUNS_KEEP_DAYS`（默认 `90`）、`PB_RUNS_KEEP_GB`（默认 `2`），
  从 `config.py` 读，界面由前端提供输入框（§设置面板）。
- **清理接口** `POST /api/runs/gc`，入参**必须是用户点名的 run id 列表**，
  后端**不提供「全自动按阈值删」的入口**。逐条 `_delete_run_tree`，写审计到 `runs/_gc.log`
  （who / when / run_id / bytes）。
- **候选保护**：`merged` / `frozen` 状态、以及最近 `PB_RUNS_PROTECT_DAYS`（默认 `7`）内的 run
  不出现在「可清理」列表里。`over` 标记只统计不受保护的。

前端要做（朋友）：

- 设置面板里放两个输入框（天数 / GB）和两行只读数字（当前占用 / 总场次）。
- 主界面上方：`over == true` 时出现一条提示 + 「去清理」按钮。
- 清理页：列出可清理的 run（标题 / 时间 / 体积），多选后调 `POST /api/runs/gc`。

**绝不自动删**：删错一次就是用户两天的工作没了，省几百兆不值得。

---

## 5. 契约

### 5.1 `Turn` 新增字段（✅ 已完成，commit `20af353`）

```python
usage: dict | None = None
finish_reason: str = ""
error_kind: str = ""
```

不给默认值，`doubao.py:1027` 的 `_fail` 会直接 TypeError，而它是**每条失败路径的必经之地**。

已落地内容：`adapters/base.py` 加三字段 + `error_kind_of(status, reason)`；
`doubao.py:1027` 与 `workbuddy.py:872` 的 `_fail` 映射；
`store.py` 三处落盘补字段（`save()` / `_save_turn()` / `_write_turn_local()`）。
验收：`py_compile` 全过、两条落盘路径 json 均带三字段、`/api/state` 与改造前完全一致。

> **v2.2 补充（还没改代码，属步 1 的补丁）**：`error_kind_of()` 现在把 `interrupted` 映射成 `""`，
> 拍板后改为 `"cancelled"`（§5.2 / §14 第 4 条）。改动是一行：
> `if status == "interrupted": return "cancelled"`。
> **注意**：`interrupted` 是既有 status 的写法，不改 status 本身，只改映射出来的 `error_kind`
> （`store.py` 与前端都按 `status` 判重渲染，改 status 会波及展示层）。

### 5.2 `error_kind` 是三个域，不是十类并列

| 域 | 取值 | 处置基调 |
|---|---|---|
| 网关侧 | `rate_limit` `server_error` `auth` `bad_request` `timeout` `network` `content_filter` `too_long` | 别动客户端 |
| 我们侧 | `client_unavailable` | 去开客户端 / 重连 |
| 用户侧 | `cancelled` | 什么都别做，用户自己停的 |

三个域的处置动作相反，混在一张表里会写成同一个 handler。

- `too_long`（v2.2 新增）：上游说装不下（§4.6 R1）。**不重试、不截断、不新开会话**。
- `cancelled`（v2.2 新增）：用户点了停止。**不是故障**，不重试、不告警、不进熔断计数。

### 5.3 UI 映射与重试（写死，实现照抄）

| error_kind | UI 提示 | 自动重试 |
|---|---|---|
| `client_unavailable` | 客户端没开，点刷新重连 | 是，1 次——**先 `ready()` 拉起再重发** |
| `timeout` | 响应超时，可重试 | 否 |
| `network` | 网关连不上 | 否 |
| `auth` | 密钥无效 | 否，提示换 key |
| `rate_limit` | 上游限流，稍后自动重试 | 是，最多 3 次，1s / 2s / 4s，累计 7s 报错 |
| `server_error` | 上游 5xx | 是，1 次 |
| `bad_request` | 模型名 / 参数不对 | 否 |
| `content_filter` | 被内容策略拦截 | 否 |
| `too_long` | 这段对话太长了，模型装不下（附本轮字数） | 否 |
| `cancelled` | （无提示，用户自己停的） | 否，且**不计入连续失败** |

两条重试硬约束：

- `client_unavailable` 重试前必须先 `ready()`（现成的，会拉起客户端）。原地再发一次，1 次重试必然再失败。
- `rate_limit` 的 7 秒是判定线：超过 7 秒还在限流，不是瞬时抖动，继续等只让用户干等。

`extra.model`（实际打到的模型）、`extra.request_id`（对账）随 turn 落盘。

### 5.4 `usage` 统计口径

- 分母 = **有 usage 的轮数**。
- 缺失的轮标 `unknown`，**不能当 0 计入**。
- 否则 CDP 那半边的 token 统计会把平均值拉低一半，看起来像「网关很省」。

### 5.5 静默失败的三条断言（可判定，验收照跑）

1. `status == ok` → `output.strip()` 必须非空。`finish_reason == length` 且有内容，算过。
2. `status != ok` → `error_kind` 必须非空。
3. **接力入口**：`STATE["turns"]` 中最后一条 `agent in LANE_NAMES` 的 turn，
   决定这一次接力「发什么」，而不是「发不发」。

**第 3 条 v2.1 已重写**（v2.0 写的「非 ok 即阻断」过于严格，评审意见成立，已推翻）。

先看现状（已核实，行号基于 v1.0.3）：

- **现在代码根本不阻断。** `pb_web.py` 里 grep `blocked` / `suspected_repeat` **一个都没有**；
  `on_next`（`pb_web.py:1512`）通读下来没有任何「上一轮状态」检查。
- 后果：一轮失败后用户点继续，`send_text` 取自 `STATE["last_output"]`，
  而它**停在更早一次成功的内容上**——等于**拿旧内容冒充本轮产出**再发一遍。
  这不是「卡住」，这比卡住严重：对方收到了一句话，以为你在回答刚才的问题。
- 自动模式更糟：`_auto_after`（`pb_web.py:2058`）遇到 `turn.status != "ok"` 直接
  `_auto_stop`（`pb_web.py:2066-2070`），整条自动对话停摆。

**v2.1 规则**：失败轮**不阻断接力**，但**不许拿任何旧内容顶替本轮**。两种出口，二选一：

| 情形 | 判定 | 处置 |
|---|---|---|
| 相邻两轮都 `ok`、`output` 完全相同 | `suspected_repeat` | 只标记，不阻断（维持原样） |
| 上一轮非 `ok`（`timeout` / `error` / 空输出 / `too_long`） | `incomplete` | **不阻断**；接力内容改成一条明确的未完成通知，见下 |
| 上一轮 `cancelled`（用户自己停的） | `incomplete` | 同上，但通知里写明「是你自己停的」 |

**`cancelled` 也要走 `incomplete`，不能当成正常轮。** 用户点停止说明这一轮没有产出，
拿更早一次的 `last_output` 去接力，同样是「拿旧内容冒充本轮」。
区别只在文案：`<error_kind>` 位置写「被手动停止」而不是错误码。

`incomplete` 时发给对方的内容**必须由该轮记录生成**，不允许回落到 `last_output`：

```text
〔上一轮没有正常完成：<error_kind>，<duration>s 后结束。以下问题请基于更早的对话回答。〕
<老板本次输入>
```

- 这条通知里的 `<error_kind>` / `<duration>` 来自失败那一轮的 turn 记录，
  **是本轮事实的一部分，不是凭空拼接的动态内容**（不违反 §4.5 C1 的字节稳定要求——
  C1 约束的是发出去的 system prompt，此处是 user 消息）。
- 自动模式：`_auto_after` **不再直接 `_auto_stop`**，改为按 §5.3 重试表判断——
  可重试的 `error_kind` 走重试；不可重试的才停，且 `auto_stop.reason` 带上 `error_kind`
  （现在是 `f"回合 {turn.status}"`，太笼统，用户看不出是超时还是密钥错）。
- **连续失败上限**：同一槽位连续 `PB_MAX_CONSEC_FAIL`（默认 `2`）轮非 `ok` 即停止自动接力并给可见提示，
  防止在网关挂掉时无限空转烧钱。**`cancelled` 不计入**（用户自己停的，不是故障）。

三个实现细节：

- **必须按 `agent in LANE_NAMES` 筛。** 老板/组长插话也写进 `turns` 且 `status="ok"`
  （`_host_turn`，`pb_web.py:1247`），只取最后一条会被插话绕过。
- **`incomplete` 必须给可见原因和出口**：UI 提示「上一轮没有正常完成（超时），这一轮发出的是补问」，
  并给「重试上一轮」动作（重跑失败那轮，而不是重发老板这句）。
  只不发，用户看到的是点了没反应——那又是静默失败。
- 这条修的是**存量 bug**，不依赖网关，可以先单独落地（放在步 5，见 §13）。

---

## 6. 上游端点配置

### 6.1 只做三个字段

照 **dsh-mnemon 的 Provider** 思路：patchbay 只提供「一个可配置的接口 + 一个链接」，
用户自己去选、自己装、自己填。**不内置任何网关。**

| 键 | 必填 | 说明 |
|---|---|---|
| `builtin.base_url` | 是 | OpenAI 兼容根地址，**上游信息全在这个串里** |
| `builtin.api_key_env` | 否 | 存密钥的**环境变量名**（不是密钥本身），默认 `PATCHBAY_LLM_KEY` |
| `builtin.model` | 是 | 模型 id，原样透传 |

> **v2.2 说明**：模型是**全局**的，不按场覆盖。一场会话能选的只有「用哪个 driver」，
> 选了内置 harness 就用这里的 `model`。想换模型 = 改配置 + 新开会话（已开的会话换模型会
> 让同一场对话前后不在一个模型上，讨论质量会出现无法解释的突变）。
> 这条和「不预留字段」的原则一致：**没有开关就不会有人配，没人配就不用维护语义。**

`patchbay.local.json`（已 gitignore、未跟踪）：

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

```python
# patchbay/config.py，沿用现有 _value 风格（env > local > default）
BUILTIN_BASE_URL = str(_value("builtin_base_url", "PB_BUILTIN_BASE_URL", ""))
BUILTIN_KEY_ENV  = str(_value("builtin_key_env",  "PB_BUILTIN_KEY_ENV", "PATCHBAY_LLM_KEY"))
BUILTIN_MODEL    = str(_value("builtin_model",    "PB_BUILTIN_MODEL", ""))
```

### 6.2 三类填法，同一份代码路径

| 用户想接 | `base_url` | 需要什么 |
|---|---|---|
| 厂商直连 | `https://api.deepseek.com/v1` | 厂商 key |
| 本地模型网关 | `http://127.0.0.1:18088/v1` | 网关自己起好 + 它发的 key |
| 经 bili 压缩 | `http://127.0.0.1:18788/bili/http://127.0.0.1:18088/v1` | bili 起在 18788 |

**patchbay 不需要知道这三种有什么区别。**

### 6.3 协议范围：这一版只走 OpenAI chat

WB 系网关实测只实现 `GET /v1/models` 与 `POST /v1/chat/completions`（含 stream），
**没有** `/v1/messages`（Anthropic）、**没有** `/v1/responses`。
所以 `openai` driver 只实现 chat completions 一条线，不设 `api` 切换字段。
多协议是独立一版，且必须先确认目标网关支持。

### 6.4 启动探测（只提示，不启用）

服务启动时做一次**非阻塞**探测：

```
GET {base_url}/models  超时 1s
  → 200：模型 id 列表记进 STATE，UI 显示「上游可用：…」
  → 其它：静默忽略，不报错、不阻塞启动、不影响 CDP lane
```

约束：**只探测不托管**（不启动/停止/配置任何网关进程）；探测失败**不是错误**；
结果不落盘，每次启动重探。

### 6.5 同一槽位粘同一把 key

run 首条 ctx 记录落 `key_env`，后续轮次读它。
理由见 v1.6 §6：前缀缓存命中率是成本主杠杆，多 key 轮询每换一次 key 就是一次全价重算。

### 6.6 WB 客户端拉起与「默认走网关」（v2.2 重写）

老板提的两句：**「patchbay 启动时对 WB 的拉起应该砍掉」**、**「默认先启动网关」**。
核实后的结论与处理：

**事实（已核实，行号基于 v1.0.3）**：

- 启动时**没有**专门拉起 WB 的代码。`_desk_watchdog`（`pb_web.py:3482`）只管豆包。
- 但**效果上确实会拉起，而且会杀掉正在运行的 WB**：
  `web/index.html:3710` 页面一加载就 `syncLinks(true)` → 对两条 lane 各发 `/api/sessions`
  → `WorkBuddyAdapter.sessions()` 第一行 `page = self._connect()`
  → `workbuddy.py:93` except 分支 `from .._wb import ensure`
  → `_wb.py:100 ensure()` 里 `port_alive` 为假就**先 `kill()` 再 `launch()`**（`_wb.py:113`）。
  用户的 WB 若正开着但没带调试端口，会被直接杀掉重开。
- 触发链的源头是**前端一次自动刷新**，不是启动逻辑（与 §3.4 同一处问题）。

**v2.2 的处理（与 v2.1 不同，因为槽位解耦了）**：

1. **前端不再无条件问会话。** `syncLinks` 只对本场会话中 driver 为 `cdp:*` 的槽位发 `/api/sessions`；
   读不到 `driver`（老档案）时按位置默认值判断。这是**必须由前端配合**的一条——
   §3.5 已经把信息给足（`/api/state.drivers`），界面那块归朋友，我只保证字段在。
2. **CDP 槽位保留自愈**：§5.3 要求的「`client_unavailable` 先 `ready()` 拉起再重试一次」依赖它。
   砍掉等于砍掉 CDP 的一半可用性——**不做**。
3. **`_wb.ensure` 的字面行为要收一格**（v2.2 新增，与 v2.1 的「一个字不改」冲突，后者作废）：
   现在 `port_alive` 为假就 `kill()` 再 `launch()`。但在「WB 正开着、只是没带调试端口」这种情形下，
   `kill()` 会**直接杀掉用户正在用的客户端**——用户的感觉是「装了个补丁，我的 WB 突然被关了」。
   改法：`_wb.ensure()` 增加参数 `allow_kill: bool = False`，
   默认改为「进程在但端口不通 → 返回失败原因，不杀进程」，失败原因写成
   「WB 正开着但没有调试端口，请先用带 `--remote-debugging-port` 的方式启动」。
   **只有显式传 `allow_kill=True` 才保留旧行为**，而全项目**没有任何调用点传它**。
   这条修的是存量 bug（A17 就是验它），不依赖网关，可单独落地。
4. **「默认先启动网关」**：不存在「启动网关」这个动作——patchbay 不托管网关（§1 第 5 条、§9）。
   老板原话的字面意思应理解为「**配了内置 harness 就默认用它，不用每场再点一次**」。
   处理：`bind.json` 里 driver 缺失时，**如果 `builtin.base_url` 已配且原位置是右槽**，
   右槽默认给 `openai`（左槽仍默认 `cdp:doubao`）。这条是唯一一处「配置影响默认 driver」的地方，
   写在这里备查。

**备案（只记录，不实现）**：网关不可用时**二次拉起 WB 客户端**回落到 CDP。
这是老板说的「六号」备选方案。**第一版不做**，理由：回落意味着两套 driver 之间的上下文不连续
（CDP 侧记在客户端、`openai` 侧记在 `ctx/`），自动回落会让模型看到半截历史，
比直接报错更难排查。真要做得单独设计「回落时的上下文交接」，不是加个 if。

---

## 7. 流式与慢请求

- **正文不走流式**：交接标记要等完整才能解析。
- **首包探测要上**：`stream=True` 只看第一个 chunk，收到就 `on_progress("正在生成")`。
  **是同一次请求，不是两次**——发两次会双倍计费，且两次的回答可能不一样。
- **8 秒没首包不是放弃请求**，是把状态从「正在生成」改成「等待响应（较慢）」，请求继续，直到 900s 超时才失败。
  措辞写死：不是「不无限等请求」，是「不无限显示正在生成」。
- **`should_stop` 决定了 HTTP 客户端选型**：非流式 `requests.post` 等响应时没法检查停止信号，
  用户点「停止」要等 900s。必须用 `httpx.stream` 或 `requests` + `stream=True`，每个 chunk 前检一次。
- **读超时必须跟着 `ask(timeout=...)` 走**（`_ask_now` 默认 `900`，`pb_web.py:1805`）。
  客户端 read timeout 若用默认 30s，长任务会被自己的客户端掐断，且报出来是 `network`，误导排查方向。
- 增量落盘与标记缓冲放第二刀。

---

## 8. 与 v1.6 的差异对照

| # | v1.6 | v2.0 | 为什么改 |
|---|---|---|---|
| 1 | 上下文 = 从 `turns` 重建 + N=6 截断 | 上下文 = 独立 append-only JSONL 真源 + 纯函数视图 | v1.6 §6 自己已指出滑窗破坏前缀缓存；截断不可逆，给不了记忆系统原文；`turns` 是审计格式，不该当 prompt 真源 |
| 2 | `providers` 表（id/label/kind/base_url/key/models/caps/lane，可多 provider） | 单个 `builtin` 对象，三个字段 | 多 provider 让「lane 决定顶替哪侧」复杂化（v1.6 §2.1 自己也说同 lane 只允许一个）；`caps` 五个键这一版全用不上；key 明文进 json 不如环境变量名 |
| 3 | 蓝色③「托管」：拉起网关进程、分配端口、探活 | **不做托管**，只做只读探活 | 网关依赖订阅端内部接口会失效；需特定账号；风险从用户转移到 patchbay 项目；社区已有多个 MIT 实现（见第 9 节） |
| 4 | §3「上下文不对等」写进设计但未表态 | **明确不做** CDP 侧任何补偿 | 见第 9 节 |
| 5 | 无 | ctx 结构为下一版记忆系统留接口（第 4 节 C1/C2/C3 + `fold.range`/`origin`/`turn_id`） | 记忆系统是下一版明确要做的事，格式现在定错就要迁移 |
| 6 | 步 1 未开始 | 步 1 已完成（`20af353`） | — |

### 8.1 v2.1 相对 v2.0 的改动

| # | v2.0 | v2.1 | 为什么改 |
|---|---|---|---|
| 1 | 视图无上限（§4.4 规则 5「不做任何截断」） | 加 `budget` 预算保护（§4.6 R1），超限丢最早部分 + 占位 | 无上限 = 一次请求可能几十块，或直接触顶 `bad_request`。这是费用与可用性问题，不是性能问题 |
| 2 | 生成接力遇上一轮失败即 `blocked`（§5.5 第 3 条） | 改为 `incomplete`：不阻断，但**不许用 `last_output` 顶替**（§5.5 v2.1） | 评审意见成立：阻断会让整条对话卡死，用户只能手动重试。而 v2.0 也没解决「发旧内容」这个真问题——v2.1 两头都解决 |
| 3 | 无 `runs/` 保留策略 | 双阈值 + **只提示不自动删** + 手动确认清理（§4.7） | 磁盘会一直涨是既有问题（已核实全项目无 cleanup）。但静默删用户数据比占几百兆更糟，所以只提示 |
| 4 | 假定所有 adapter 都有 `sessions()` 等方法（未说明） | 明确 7 处必须补防御 + `Adapter.kind` / `has_sessions`（§3.4） | 不补就是一打开页面就 `AttributeError`。这是「切 driver」的前置条件，不是优化 |
| 5 | 未说明 WB 启动拉起的来源 | 定位到前端 `syncLinks` 自动刷新链，并说明按 §3.4 改完后自然消失（§6.6） | 老板明确要求「砍掉启动时对 WB 的拉起」，得先知道它到底在哪 |

### 8.2 三份评审意见的处置

| 评审说的 | 核实结果 | 处置 |
|---|---|---|
| ① 长对话每轮全量扫描，慢 | **部分成立**。实测 20,000 条 = 106 ms，占一轮请求 0.5%，用户无感；真正的坑是**没有上限** | 先做 §4.6 R1 预算（省钱省失败），R2 增量缓存放后面（省 100 ms） |
| ② 单次失败阻断接力，整条对话卡住 | **成立，而且比说的更糟**：现在代码根本不阻断，是在**拿更早的成功内容冒充本轮**再发一遍 | §5.5 重写为 `incomplete`：不阻断、不顶替、给可见出口 |
| ③ 无自动清理，磁盘持续涨 | **成立**，全项目 grep 无 cleanup | §4.7：只提示不自动删；删必须用户确认 |
| ④ 长上下文全量上送，token 涨 | 成立，但 v2.0 §11 已列为待老板确认事项 | 本版只做上限保护（同 ①），**不做自动摘要**（见 §9 新增行） |
| ⑤ 两套 lane 能力不一样 | 老板说「不需要管」 | 明确不做（见 §9 新增行） |
| ⑥ 网关挂掉没有备选 | 老板说「作为备案写进文档」 | §6.6 末尾记录为备案，第一版不实现 |

### 8.3 v2.2 相对 v2.1 的改动

| # | v2.1 | v2.2 | 为什么改 |
|---|---|---|---|
| 1 | lane 就是「豆包 / WB」，内置 harness 挂在 `workbuddy` 上 | 槽位与 driver 解耦，两列各自选 driver（§3.5） | 老板：「左右本身是等价的……就算是豆包，也可以选择在左或者右」 |
| 2 | 视图侧硬预算 `builtin.ctx_budget`（默认 120000），超限丢最早部分 + 占位 | **删掉**。不设上限，只在装不下时报可读的错（§4.6） | 老板：正常 harness 也不设上限，前缀缓存已把成本压住；截断反而砍掉本版最大的卖点 |
| 3 | `runs/` 保留策略只出 `STATE["runs_gc"]` 一个字段 | `GET /api/runs/stats` 完整数字 + `POST /api/runs/gc` 手动清理，**界面归前端**（§4.7） | 老板：「设置是前端问题，我朋友负责……后端写好就行」 |
| 4 | `origin` 只有四种取值，待拍板 | 只给开场那条 `host` 加 `opening: true`（§4.3） | 老板：「1 是我记错了，就是按你说的先 C 后面再考虑 B」 |
| 5 | epoch 变更只进 ctx | 同时往 `turns/` 写一条留痕 turn（§4.3） | 老板：「2 合理」 |
| 6 | 「被动档下 ctx 是否也记折叠」列为待拍板 | **删掉这个问题**，前提不成立（§9） | 老板：网关是本地反代，不压缩 |
| 7 | `interrupted` 的 `error_kind` 留空 | 改 `cancelled`（§5.2 / §5.3） | 老板：「4 合理」 |
| 8 | `_wb.ensure()` 一个字不改 | 加 `allow_kill=False` 默认值，不再杀正在运行的 WB（§6.6） | 「砍掉启动拉起 WB」的字面要求，v2.1 只解决了「不主动拉」，没解决「会杀」 |
| 9 | ctx 文件叫 `ctx/workbuddy.jsonl` | 改 `ctx/left.jsonl` / `ctx/right.jsonl`（§4.2） | 槽位解耦后按客户端名命名会误导 |
| 10 | `get_adapter(name)` | `get_adapter(name, driver="")`，`_CACHE` key 变二元组（§3.5） | 同上 |
| 11 | `_ad("doubao")` 的豆包分支「明确不动」 | 必须改成按 driver 判断（§3.2 / §3.3） | 同上 |

---

**v2.2 保持不变的部分**：第 5 节契约（`Turn` 字段、`error_kind` 的三个域、UI 映射与重试表、
`usage` 口径、静默失败三条断言的**前两条**）、第 7 节流式与慢请求、1 处编排 + 4 处接入的改动面、
`灰色一行不改` 的边界。

> 注：§5.5 第 3 条被 v2.1 重写、v2.2 补了 `cancelled` 分支，已在 §5.5 就地说明；此处同步。

---

## 9. 明确不做（决策记录）

写在这里，防止以后重新论证。

| 不做的事 | 否决理由 |
|---|---|
| 给用 CDP 的槽位做上下文压缩 | 上下文归客户端，patchbay 每轮只递一句话正是**不接管**它。能做的只有 MITM 或强开新会话，两条都不该在第一版碰 |
| 在 CDP 槽位的提示词里加「对方可能忘了」 | 本质是用工程补偿镜像的记忆劣势。决策外化到文件后该问题自然消失，属补偿而非修复 |
| 给内置槽位设软上限去对齐 CDP 的记忆深度 | 强行拉平。两边的「有效记忆深度」本就由各自 harness 决定，不该一样 |
| 在 CDP 槽位加「该开新会话了」的轮数/字节提示 | 同上，补偿类改动 |
| 内置模型网关（转协议 / 账号池） | ① 依赖订阅端内部接口会失效；② 需特定账号额度；③ 风险从用户转移到 patchbay 项目；④ 社区已有多个 MIT 实现 |
| 抄一份网关源码「自己搭」 | 对抗性代码（设备指纹 / 风控头对齐），官方一改全部失效；追更负担自担且没有社区分摊 |
| 内置 dsh-mnemon 或引入 DSH 运行时 | 它是 DSH 宿主侧插件（进程内 JS、非独立服务、无 HTTP 端口），patchbay 引入 DSH 太重 |
| 新增第三条 lane | 会动 `LANE_NAMES`、fork 双 lane 拓扑（`pb_web.py:730` zip 硬编码）、前端两列布局，违反「灰色一行不改」。**注意 v2.2 的槽位解耦没有新增 lane**，只是让两个既有槽位能选不同 driver |
| 给 ctx 做「超长自动摘要」（每轮调一次 LLM 压缩历史） | 那解法是**再花一次钱**，且摘要一旦写进真源就不可逆（违反 C2）。v2.2 起连「上限保护」也不做（§4.6），只在上游报错时翻译成人话 |
| 视图侧预算 / 自动截断历史 | **v2.2 新增**。老板拍板：正常 harness 不设上限，前缀缓存已把成本压住，截断会砍掉本版最大卖点。见 §4.6 |
| 在 ctx 里记「压缩记录」（`fold` 之外的被动压缩留痕） | **v2.2 新增**。老板指出：网关是**本地反代**，自己不压缩，压缩（若有）发生在反代目标那边，patchbay 看不到也控制不了。前提不成立，`fold` 只服务我们自己主动折叠那一版（记忆系统），第一版不实现 |
| 统一两条 lane 的能力差异（内置侧做折叠、CDP 侧不做） | 评审明确说「不需要管」。两边的有效记忆深度本就由各自 harness 决定，强行拉平是已否决的补偿类改动。CDP 侧折叠第一版不做，内置侧折叠也**不在第一版**（`fold` 记录格式先留好，实现留到记忆系统那一版） |
| 网关挂掉时自动回落拉起 WB（老板说的「六号备案」） | 见 §6.6：两套 driver 的上下文载体不同，自动回落会让模型看到半截历史。只作备案，第一版不做 |
| 在界面上显示「这一轮发了多少字」 | **v2.2 新增**。老板明确不要。界面上多一个数字，用户会当成「该注意了」的信号，而它什么信号都不是。改记进 turn 的 `usage.prompt_chars`，只作诊断 |
| 同一场会话中途换 driver | **v2.2 新增**。换 driver 等于换记忆载体，上下文全丢。`bind.json` 里的 `driver` 创建后不可改，UI 不给编辑入口 |

统一做法：**边界定在协议上，把自己对上游的依赖收敛成一个字符串。**

---

## 10. 三个风险与处置

1. **key 存哪**：`patchbay.local.json` 里只存**环境变量名**，密钥本身在环境变量里。
   禁止进 `config.py`、禁止进日志（打印前脱敏）。
2. **隐私边界变了**：CDP 是发到本机客户端；`openai` driver 是**把全文直接发给第三方**。
   对在意「数据不出本地」的使用者，这是实质变化，不是实现细节。
3. **失败模式变了**：CDP 失败是「窗口没开」，可自愈；HTTP 失败是网络 / 限流 / 欠费，patchbay 修不了。
   提示按 5.3 的表走，**不许合并成「连接失败」**。

---

## 11. 第一版范围

- **两个槽位地位相同**（v2.2 改，取代 v2.1 的「左列豆包、右列 WB」）：
  每场会话的左右两格各选一个 driver：豆包桌面端 / WB 桌面端 / 内置 harness。
- **第一步只放开「两边选不同的 driver」**（4 种组合：豆包+WB、豆包+内置、WB+内置、以及反过来的顺序）。
  **两边选同一个客户端放第二步**，理由见 §3.5（真正的难点是并发操作同一页面）。
- **`_ad("doubao")` 的豆包专属分支要按 driver 判**（`pb_web.py:1131`：端口探测、桌面端拉起、
  `doubao_channel` 状态）——它在 `get_adapter` 之前执行且写死 `if name == "doubao"`。
  槽位解耦后含义变成「左槽且左槽用 `cdp:doubao`」，不改就会在左槽选了 WB 时仍空转探豆包端口（§3.2）。
- **默认行为**：
  - 未配 `builtin` → 左 `cdp:doubao`、右 `cdp:workbuddy`（= 改造前，A1 判据）。
  - 已配 `builtin` → 右槽默认 `openai`，左槽仍 `cdp:doubao`（§6.6 第 4 条）。
  - 无论哪种，用户建会话时都能改；**建完不可改**（§3.5）。
- **验收底线**：5.5 的三条断言全过，不允许出现「看起来成功、内容为空或还是上一轮」的静默失败。
  第 3 条按 §5.5 v2.2 的写法（`incomplete` 不阻断、但不许顶替，`cancelled` 也走这条路）。
- **待老板确认（三件事一起点头）**：① 对话全文出本机；② 按 token 计费（CDP 时代是包月/免费）；
  ③ 每轮发全文——每轮 500 token 的 10 轮对话，只发一句累计约 5,000，重建后约 24,500–27,500，五倍上下。
  自己用知道这三点即可；给客户或团队用，三条必须写进说明。

---

## 12. 验收

按顺序跑，全过才算完成。A1–A10 沿用 v1.6（其中 A1 已在步 1 验过），
A11–A14 为 v2.0 新增，A17/A18 为 v2.1 新增，A19 / A22–A25 为 v2.2 新增，A21 属第二步（步 7）。

| # | 动作 | 判据 |
|---|---|---|
| A1 | 未配 `builtin` 起服务，走一轮讨论 | 与改造前完全一致：两槽位仍是 `cdp:doubao` / `cdp:workbuddy`、`/api/state` 无 `drivers` 字段 |
| A2 | 配 `builtin`，右槽选内置，走一轮 | 第一轮就能接上上下文：问「我刚才说了什么」，能答出上一轮内容 |
| A3 | 断网或 `base_url` 指错 | `error_kind == network`，UI 提示「网关连不上」，**不提示「客户端没开」** |
| A4 | 网关返回 429 | 自动退避 3 次（1s/2s/4s），7 秒内恢复不报错；7 秒后报 `rate_limit` |
| A5 | 关掉 CDP 客户端再发 | `error_kind=client_unavailable`，**先 `ready()` 拉起再重试一次**，失败才提示 |
| A6 | 长任务（>8s 才出首包） | 状态从「正在生成」变「等待响应（较慢）」，请求不中断，最终正常返回 |
| A7 | 网关返回空内容（200 但 `choices[0].message.content` 为空） | **判非 ok**（`error_kind=bad_request`），不许落 `status=ok`；接力时发 `incomplete` 通知，**不发明文、不发明文占位** |
| A8 | 上一轮超时后点继续 | 取 `turns` 里最后一条 `agent in LANE_NAMES` 的 turn；非 `ok` 时**照常发**，但内容是 §5.5 的 `incomplete` 通知（含 `error_kind` 与 `duration`），**且 `!= STATE["last_output"]`**；不阻断、不卡死 |
| A9 | 两个槽位各跑 3 轮 | `usage` 有值的轮数 / 总轮数分开统计，CDP 侧标 `unknown`，不计 0 |
| A10 | 合并一次 | 快照、总结、段序与改造前一致（换 driver 不改变合并语义） |
| A11 | ctx 连续两次 `build_view` | sha256 相等（C1 字节稳定） |
| A12 | `fold` 后 `unfold` | 还原出与折叠前逐字节相同的视图（C2 可逆） |
| A13 | JSONL 尾部写入半行 | 能正常加载（丢弃半行 + 告警），不重写文件（C3） |
| A14 | fork 出的子 run | 前 N 条 ctx 与父 run 逐字节一致，且 `driver` 继承父 run |
| A15 | 上游不通时启动 | 服务正常起来，CDP 槽位行为不变（探活失败不阻塞） |
| A16 | 起服务后看进程树 | patchbay 进程不 spawn / 不 kill 任何网关进程 |
| **A17** | WB 正开着（不带调试端口）时起 patchbay | **WB 进程 PID 不变**，`desk.log` 无「拉起」记录；根因见 §6.6 / §3.4 |
| **A18** | 配 `builtin` 且网关不通，发第一轮 | 右槽报 `network`，**不回落 CDP、不拉起 WB**；左槽豆包不受影响 |
| **A19** | 一场会话左槽选 `openai`、右槽选 `cdp:workbuddy` | 建会话成功（**不是**「两边都要选会话」）；`/api/state.drivers` 为 `{"doubao":"openai","workbuddy":"cdp:workbuddy"}`；左槽**不**去探豆包端口 |
| **A20** | 同一槽位连续 2 轮非 ok | 自动接力停止，`auto_stop.reason` 含 `error_kind`；停止后仍可手动继续（手动走 `incomplete` 通知路径） |
| **A21**（第二步） | 两个槽位都选 `cdp:doubao`，两边交替各跑 3 轮 | **不出现**「两边操作同一个页面导致串话/丢消息」；串行执行、各自 `session_id` 正确 |
| **A22** | 未配 `builtin` 时建会话 | `driver` 落盘为 `cdp:doubao` / `cdp:workbuddy`；重开该 run 行为与 v1.0.3 逐字节一致 |
| **A23** | 长对话触顶上游上下文上限 | `error_kind == too_long`，报错带本轮实际字数；**不自动截断、不自动新开会话**；下一轮照常可发 |
| **A24** | `GET /api/runs/stats` | 返回 `runs` / `bytes` / `over` / `over_reason`；**调用两次不改任何文件** |
| **A25** | 用户点停止 | 该轮 `error_kind == "cancelled"`；接力时走 `incomplete` 路径（不顶替 `last_output`）；**不计入连续失败** |

A1 和 A9 是防退化的，A7/A8 是静默失败防线，A11–A13 是 ctx 三条硬约束，
A17/A18 是「不拉起 WB」的防线，A19/A22 是槽位解耦的防线，A23/A24 是 v2.2 的「不设限、不自动删」，
A21 是第二步（同 driver）的前置门槛。**不能只跑 A2 就算完。**

> **v2.2 删除的验收**：v2.1 的 A19（`build_view` 超预算返回 `dropped > 0`）— 预算已删；
> v2.2 的 A19 改为槽位解耦。A20 保留（熔断），编号未变。

---

## 13. 实施顺序

每步独立可验收，不要并成一批。

| 步 | 内容 | 依赖 | 验收 | 回滚 |
|---|---|---|---|---|
| 1 | ✅ `Turn` 三字段 + `_fail` 映射 + store 落盘 | 无 | A1 | revert 单 commit |
| 2 | `ctx.py`（JSONL 读写 + `build_view` + 三条约束的单测；**无预算**） | 无（不依赖 driver） | A11 / A12 / A13 / A14 | revert，无调用方 |
| 2.5 | **driver 能力分层**（§3.4）：`Adapter.kind` / `has_sessions` + 调用点防御 + `_wb.ensure(allow_kill=False)` | 无 | A1 / A17 | revert，无调用方；未配 `builtin` 时行为不变 |
| 2.6 | **槽位解耦**（§3.5）：`bind.json.driver` + `get_adapter(name, driver)` + `_ad` 按 driver 判 + `_create_session` 三条拦截 + `/api/state.drivers` | 步 2.5 | A1 / A19 / A22 | revert；老档案按位置默认，行为不变 |
| 3 | `upstream.py` + `config` 三常量 + `openai.py` 单轮 + `relay.get_adapter` 分派 | 步 1、2.6 | A2 / A3 / A4 / A23 | 关 `builtin` 配置即回原分支 |
| 4 | `_ask_now` 里 `send_text = text` 那一行接 `build_view` | 步 2、3 | 二轮记得一轮；A10 合并不变 | 配置置空即回 `send_text = text` |
| 5 | **失败出口与熔断**（§5.5 v2.2）：空内容判非 ok、`incomplete` 通知、`cancelled` 归类、连续失败上限、`auto_stop.reason` | 步 1 | A7 / A8 / A20 / A25 | 逐项 revert（不依赖网关，可不带 `builtin` 验） |
| 6 | 失败 UI + 重试表（§5.3）+ `usage` 口径 + 字面探活 + `runs/` 三接口 | 步 3–5 | A5 / A6 / A9 / A15 / A16 / A18 / A24 | 逐项 revert |
| 7 | **（第二步）同 driver 并发**：两槽都选同一客户端时串行排队 | 步 2.6、6 | A21 | 两槽同 driver 仍拒绝即为回滚 |

**步号是执行顺序，不是编号顺序的外表**：2.5 / 2.6 夹在 2 与 3 之间，因为它们必须在 `openai` driver 接班前落地。

**v2.2 对顺序的三处修改**：

1. **2.5 拆成 2.5 + 2.6**。v2.1 把「能力分层」和「槽位」混在一步，但它们改的调用点不同：
   2.5 只加属性和防御（`kind` / `has_sessions` / `_wb.ensure`，**没有任何配置参与**，配不配 `builtin` 都一样跑）；
   2.6 才读 `bind.json` 的 `driver` 并改 `get_adapter` 签名。
   分开的理由：2.5 是纯防御，能独立验 A1/A17 且零风险；2.6 一旦改 `get_adapter` 签名，
   全项目 4 个调用点必须同时改，失败面大。**先落零风险的，再落有签名的。**
2. **步 2 删掉预算与 A19**。`ctx.py` 只做「读写 + 视图 + 三条约束」，不估 token、不丢历史（§4.6）。
   验收从 A19 换成 A14（fork 一致性）。
3. **新增步 7（第二步）**。v2.1 把「两槽同 driver」当第一版就做，v2.2 拆出去：
   串行化要动的是 `_ask_now` 的整条执行路径（不只是取实例），且两个槽位操作同一个 CDP 页面时
   `session_id` 会互相顶掉。**先把「不同 driver」跑通，再碰并发那一步。**

**为什么步 2 先于步 3**（与 v1.6 的「先 driver 再重建」相反）：

v1.6 的理由是「没 driver 验不了重建」。但重建是**纯函数 + 文件格式**，
它的验收（A11–A14）是单测级的，不需要 driver 也能验——喂内存记录进去就行。
反过来，`ctx.py` 的形状定错，步 3 写的 `openai.py` 就得跟着改。
**先把不带 IO 的纯逻辑和数据格式定死，再接网络。**

步 3 和步 4 之间**可以内部交付但不对用户放开**：步 3 完成时 ctx 已能落盘但 `_ask_now` 还没接，
右槽第二轮仍然失忆。所以步 3 完成 → 立即做步 4，中间不切片给用户。

**v2.1 遗留的两条顺序理由（v2.2 继续有效）**：

- **步 5 与步 3/4 解耦**：它修的是存量 bug（失败后发旧内容、自动接力遇错停摆），
  不碰网关也能验（把 CDP 客户端关掉就能造 `timeout` / `client_unavailable`）。
  所以它**不必等网关就绪**，可以先做、先回本。**想先拿确定性收益，就 1 → 2.5 → 5 先跑。**
- **步 6 才碰 UI**：前面每步都是后端行为，UI 只跟着 `error_kind` 已有的映射表渲染。
  把 UI 放最后，是因为它是唯一改 `web/index.html` 的步骤（2,000+ 行单文件，冲突代价最高）。
  **v2.2 起 `runs/` 清理界面整块归朋友**（§4.7），我只出接口——步 6 的 UI 部分因此比 v2.1 更小。

---

## 14. 待拍板

**v2.2 起清零**：v2.1 列的 8 条已全部拍板，处置见下表。没拍的一律按「不做 / 不预留」处理，
不留悬空字段——预留字段就会有人配，配了就要维护语义。

| # | v2.1 的问题 | v2.2 处置 |
|---|---|---|
| 1 | `origin` 四种取值够不够 | 够。只给开场那条 `host` 加 `opening: true`，不拆「插话/否决」三种取值；将来要算用关键词在分析时判（§4.3） |
| 2 | epoch 变更要不要进 `turns/` | 要。追加 `sys` 的同时写一条 `agent="host"` 的留痕 turn（§4.3） |
| 3 | 被动档下 ctx 要不要记折叠 | 不记。**前提不成立**：网关是本地反代，自己不压缩，压缩发生在反代目标那边，patchbay 看不到（§9） |
| 4 | 用户点停止时 `error_kind` 留空还是 `cancelled` | `cancelled`。同时改 `error_kind_of` 的映射，从 `interrupted → ""` 改为 `interrupted → "cancelled"`（§5.2） |
| 5 | `builtin.base_url` 为空时右槽是否回落到 CDP | 是，等同未配置（§11 默认行为） |
| 6 | `ctx_budget` 默认 120000 合不合适 | **这条问题作废**：预算整个删了（§4.6） |
| 7 | `PB_RUNS_KEEP_DAYS` / `KEEP_GB` 默认值合不合适 | 先按 90 天 / 2 GB 跑，**只提示不自动删**，所以默认值偏大也不伤人；观察一个月再调（§4.7） |
| 8 | 「二次拉起 WB」备案要不要预留开关 | 不预留。见 §9 / §6.6 |

**留给下一版的两件事**（不是待拍板，是明确推到记忆系统那一版）：

1. `fold` / `unfold` 的实际实现（记录格式第一版就落，行为不实现）。
2. 长对话的**主动**压缩策略——不是滑窗截断（那是本版明确否掉的），是「人决定折哪段、系统按 `fold` 记录折叠」。

---

> 与 v1.6 的关系：改动面（1+4）、`_ad` 边界（**v2.2 起改为按 driver 判**）、契约表、验收底线、
> 静默失败三条断言均继承；上下文载体、provider 表形态、托管范围、CDP 侧补偿、
> **槽位与 driver 解耦**五处改动见第 8 节。
