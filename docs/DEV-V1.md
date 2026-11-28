# Patchbay 第一代开发文档（v1.0）

> 状态：定稿，进入实现。日期 2026-11-17。
> 本版只做一件事：**让两个 harness 通过"模拟人工操作"互相传话，并把过程记录下来。**

---

## 1. 目标与非目标

**目标**：给定一个种子问题，A 输出 → 自动作为输入发给 B → 取回 B 的输出 → 发给 A，跑 N 跳，全程落盘可回放。

**非目标（v1 明确不做）**：
- 不做 LLM 裁判调度。v1 的路由写死在命令行参数里（`--a` / `--b`）。
- 不做多 agent 拓扑、不做并发。
- 不做 API / CLI 通道（吃免费额度，只走 GUI）。
- 不做 artifacts 共享、不做 convergence 判定。

裁判与收敛属于 v2，见 `ARCHITECTURE.md`。

---

## 2. 实测约束（决定了实现形态）

| harness | 读 | 写 | 通道 |
|---|---|---|---|
| 豆包（网页版） | DOM 可用，锚定 `<main>` | 点 36×36 无 aria-label 的发送按钮 | CDP + Playwright |
| WorkBuddy（桌面） | DOM 可用（Electron 渲染进程） | `div[contenteditable]` + `button[aria-label='发送']` | CDP + Playwright（端口 9223） |
| Trae | 无 UIA 树 | 纯视觉 | 未接入 |

三条硬结论：
1. **Electron 桌面端优先试 CDP**：`--remote-debugging-port` 一旦被接受，桌面应用就和网页一样能用 DOM 操作，比 UIA/坐标点击稳一个数量级。WorkBuddy 单实例锁会拒绝第二个实例带端口启动，必须先杀进程再带端口起。
2. **豆包回车不发送**，只能点按钮；**豆包不能用 `document.body.innerText` 判完成**，必须锚定 `<main>`。
3. **同一线程只能有一个 Playwright sync 实例**：两个 CDP 适配器共用 `patchbay/_pw.py` 里的单例，各自 `connect_over_cdp` 不同端口。

---

## 3. 目录约定

```
<仓库根目录>\
  pb.py                      命令行入口
  pb_web.py                  本地 Web UI 的服务端（127.0.0.1:8765）
  web\index.html             UI 页面
  patchbay\
    __init__.py
    store.py                 RunStore（已存在）
    relay.py                 接力循环 + 派对方
    _pw.py                   Playwright 单例（两个适配器共用）
    adapters\
      __init__.py
      base.py                Turn + Adapter（已存在）
      doubao.py              豆包网页版（CDP 9222）
      workbuddy.py           WorkBuddy 桌面端（CDP 9223）
  start-workbuddy.cmd        WorkBuddy 带调试端口启动
  tools\                    本地探针与备用脚本（不随仓库发布）
  runs\<run-id>\             每次运行的产物
    state.json               运行元信息
    turns\0001.json          每跳一个 Turn
    transcript.md            人类可读流水
    raw\                     原始截图 / 日志
  docs\
```

---

## 3.5 UI 形态（v1）

不引入 Tkinter（本机的 Python 运行时缺 Tcl 数据，`tk.Tk()` 直接报错）。改用**本地网页**：

```powershell
cd <仓库目录>
python pb_web.py        # 浏览器打开 http://127.0.0.1:8765
```

- 顶部：话题输入框 + `开始`；旁边一行是绑定状态点（豆包 / WorkBuddy）+ 通道提示（桌面版 9224 / 网页版 9222）
- **浏览器/应用由 Patchbay 托管**（2026-11-18 起，豆包部分已被下面的桌面客户端方案取代，保留作回退）：
  - 豆包：Patchbay 自己 spawn Edge（独立 profile `.runtime\edge-profile` + 9222）。
    默认 `--headless=new` 无窗口跑（"内置"），右上角按钮「豆包：内置 / 豆包：窗口」可切回可见。
    登录态靠 `.runtime\doubao-cookies.json` 搬运——豆包登录 cookie 里有会话级的（`expires=-1`），
    浏览器一重启就掉，所以 `ready()` 成功和每轮 `ask()` 成功后都把整份 cookie 存下来，起浏览器时塞回去。
  - WorkBuddy：Electron 桌面端，没有纯后台形态，必须起窗口。Patchbay 自动带 `--remote-debugging-port=9223`
    启动并调 `ShowWindow(SW_MINIMIZE)` 最小化到任务栏；`_wb.ensure()` 负责关掉重开。
  - 两侧 `_connect()` 都有自愈：句柄失效 → 重连；端口没了 → 自己拉起 → 再连。
  - 关浏览器一律先 `taskkill`（温和，让 cookie 落盘），超时才 `/F` 强杀。
- **豆包改为"直连桌面客户端"**（2026-11-18 晚，最终形态）：
  - 网页/Edge 那条路降级为回退：豆包登录是会话级 cookie，浏览器一重启就掉，反复重登没意义。
  - 现在走桌面客户端 CDP：`app\Doubao.exe --remote-debugging-port=9224`。
    必须用内层 `Application\app\Doubao.exe` 起（外层 Launcher 会把参数吃掉）。
  - 桌面端和网页端是同一套前端，DOM 规则通用（输入框 `div.tiptap.ProseMirror`、会话链接 `a[href*="/chat/"]`、锚 `<main>`）；
    差别只有：URL 是 `doubao://doubao-chat/chat/<id>`、切会话靠点击列表行、没有登录页概念。
  - `patchbay/_desk.py` 负责探测/拉起；**绝不 kill 豆包**——桌面端同时也是 agent 运行时的宿主，杀掉会连带把会话干掉。
  - 通道选择逻辑在 `relay.get_adapter()`：9224 活着走桌面版，否则回落到网页版。
  - 实测：ready ok、列到 27 条会话（比网页版 16 条多，桌面端是全量）、短答（"收到"）与长答均抓取正常。
- **桌面壳**（2026-11-18 起）：`Patchbay.cmd` → `pythonw app.py`，无控制台窗口。
  - pywebview 原生窗口（走系统 WebView2），里面就是原来那套网页 UI，后端不动；`pb_web.start_server()` 现在把 serve_forever 丢后台线程。
  - 关窗口 = 收进托盘（`window.hide()` + `closing` 返回 False），进程不退；托盘菜单「显示界面 / 退出」。
  - 单实例靠 `CreateMutexW` 命名互斥；已经开着时再点启动器不会起第二个，而是写 `.runtime\show.flag`，主实例每秒轮询把窗口亮出来。
  - **鼠标侧键 = 下一轮**：装的是 `WH_MOUSE_LL` 低级钩子（`app.py` 里 `hook_thread`），认 `XBUTTON1`（靠手掌那颗、也就是"后退"）。
    只有 Patchbay 窗口在前台时才触发并吞掉事件；其它程序里这颗键照旧是后退。
    环境变量 `PB_HOOK_TEST=1` 可干跑（把输入框写成"侧键OK"再读回来，验证 `evaluate_js` 通路）。
  - 托盘图标由 PIL 现画（`.runtime\pb.ico`，跳线盘图案），日志在 `.runtime\app.log`。
- **对话记录**（2026-11-18 晚）：
  - 每个 run 落一份 `runs\<id>\bind.json`：`{topic, at, ts, bind:{doubao:{id,title}, workbuddy:{id,title}}}`，
    由前端在点「开始」时把两边当前选中的会话一起发过来（`/api/start {topic, bind}`）。
  - 新接口 `GET /api/runs`（历史话题：topic/时间/轮数/两边会话标题）、`GET /api/run?id=`（整段 turns + bind）。
  - UI：左侧新增「话题」栏；启动时自动载入最近一段，聊天框中央一条分界线写明
    `已载入 · <runId> · 豆包「X」× WorkBuddy「Y」`；翻旧记录时实时轮询不再抢画面（只有 `CUR_RUN === state.run_id` 才跟播）。
  - 实测：run `20261118-205443` 的 bind.json 与 /api/runs 显示一致（豆包「收到」× WorkBuddy「示例会话」）。
- **左侧边栏**：把两个 harness 已经存在的会话读出来列出（只有标题和时间，不含正文）。
  点一条，就用 UI 自动化把那个 harness 真的切到该会话：
  - 豆包：直接 `https://www.doubao.com/chat/<id>` 跳转；列表来自左侧栏的会话链接。
  - WorkBuddy：读它自己的 `window.wb.conversations.list()` 拿 id+标题；切换要展开它左边栏，
    点标题那一行（`wb.conversations.setCurrentConversation()` 调了不生效，已验证）。
  - 接口：`GET /api/sessions?target=`、`POST /api/open {target,id}`；两者都排进 worker 线程执行，
    因为 Playwright 同步对象只能待在创建它的线程里。
- 中间：**单个聊天框**（QQ 式）。主持人的话靠右成气泡；豆包与 WorkBuddy 靠左成气泡，
  气泡上方带名字标签（豆包 / WorkBuddy），不同名字用不同颜色区分。
  话题和每次「老板说：…」都作为 `agent=host` 的一条消息进聊天框，同时写进 `transcript.md`。
- 底部：输入框 + `发送` + `下一轮` + `停止`。输入框留空点「下一轮」= 只交换意见；
  填了话点「发送」（或在「下一轮」时一起带走）= 以「老板说：…」挂在对方意见末尾。

交互原则：**主持人是你**。每轮跑完就停，你不点「下一轮」它不动。每一轮发送的正文永远是同一件事——把对方的意见转过去；你自己填的话不改写这段，只在末尾追加一行「老板说：<你的原话>」，两个模型因此始终能看到同一个上下文再加你的指令。不自动判断收敛。

互斥与停止（2026-11-17 定稿）：
- 单轮排队：同一时刻队列里最多只能有一条待跑指令（生成中再点一次会排队，再点返回 `409`），
  前端在排队时把按钮置灰并提示"已排队"。没有这道锁时每点一次塞一轮，用户看到的是"停不下来"。
- `/api/stop`：丢弃队列里所有待跑指令，当前这一轮跑完后不再继续（进行中的请求无法中断）。
- 默认转发语（`relay.TEMPLATE`）改成"继续推进这个话题，不要寒暄、不要复述原文"，否则两个模型会互相重复打招呼。

---

## 4. 适配器契约

沿用 `adapters/base.py`：

```python
@dataclass
class Turn:
    id: int
    agent: str
    prompt: str
    output: str
    status: str          # ok | timeout | rate_limited | auth | captcha | error | blocked
    started_at: float
    ended_at: float
    duration_ms: int
    raw_ref: str | None
    extra: dict
```

每个适配器实现：

```python
class Adapter:
    name: str
    def ready(self) -> tuple[bool, str]      # 启动自检，返回 (可用, 原因)
    def ask(self, prompt: str, timeout: int = 180) -> Turn
```

`status` 非 `ok` 时 `output` 可为空，`extra["reason"]` 说明原因。接力循环遇到非 `ok` 立即停机，不重试。

---

## 5. 两个适配器的实现要点

### 5.1 豆包（doubao）

- 连接：`playwright.chromium.connect_over_cdp("http://127.0.0.1:9222")`，挑 URL 含 `doubao.com/chat` 的页。
- 浏览器必须提前以独立 profile 启动：
  `msedge --remote-debugging-port=9222 --user-data-dir=<仓库>\.runtime\edge-profile --no-first-run --no-default-browser-check --disable-sync`
- 发送三步：
  1. 点 `div.tiptap.ProseMirror` 聚焦；
  2. `keyboard.insert_text(prompt)`（中文安全）；
  3. **用鼠标点发送按钮**：从 composer 向上找 6 层父节点，取其中 30–45px 宽、最靠右的 `button`，点它的中心。**不要用 Enter。**
- 判完成：每 1.5s 读一次 `main.innerText`，长度增加且连续 3 次不变视为说完。
- 取输出：`after[len(before):]` 取增量，再按行过滤 UI 噪声（`免费`、`复制`、`重新生成`、时间戳等）。
- 阻塞识别：页面出现登录按钮 / URL 跳登录 → `status = "auth"`。

### 5.2 WorkBuddy（workbuddy）

**通道已换成 CDP（2026-11-17 定稿）**：WorkBuddy 是 Electron 应用，带
`--remote-debugging-port=9223` 启动后，渲染进程就是一个可以从外部连的页面，
和豆包走同一套 Playwright 通道。**不再移动系统鼠标、不再注入系统键盘、不再
依赖窗口尺寸**。UIA/PowerShell 备用方案降级保留在本地（不随仓库发布）。

启动入口：`start-workbuddy.cmd`（先 kill 旧进程，再带端口起；路径优先取 `PB_WORKBUDDY_EXE`）。
检测：`http://127.0.0.1:9223/json` 有返回即通道可用。

- **找页面**：`playwright.chromium.connect_over_cdp("http://127.0.0.1:9223")`，
  取 URL 含 `app.asar/renderer` 的那个 page。
- **输入框**：全页唯一的 `div[contenteditable='true']`（class 形如 `_editable_xxx`）。
- **写**：`composer.click()` → Ctrl+A → Delete → `keyboard.insert_text(prompt)`
  （CDP 层的点击与按键，不碰系统光标）→ 轮询 `button[aria-label='发送']` 的
  `disabled` 变 false → `btn.click()`。空内容时按钮是 disabled，这是天然的回读校验。
- **发送校验**：20 秒内页面上必须出现这句提问（`echoed`），否则 `send_not_registered`。
  比对前要同时剔掉空白和零宽字符（`U+FEFF`/`U+200B`–`U+200F`/`U+00A0`）——WorkBuddy 的编辑器
  会往文本里插 `U+FEFF`，只按空白归一化会把"已经发出去"误判成没发出去。
- **判完成**：`.conversation-finished-footer`（“已完成 xx s”）出现，且最后一条
  `.cr-markdown` 的文本变了并连续 2 轮稳定。**不要用元素数量判断**——消息列表是
  虚拟滚动（`cr-message-list--virtual-anchored`），节点会复用，数量不涨。
- **取输出**：最后一条 `.cr-markdown` 的 `innerText`，即回复正文，天然不含侧栏、
  菜单、时间戳和工具栏文案，无需再过滤。

历史（已废弃的 UIA 路线，仅作记录）：`SendInput` 的 `INPUT` 结构体必须同时声明
`MOUSEINPUT` 与 `KEYBDINPUT`（union 叠在 offset 0），总长 40 字节，缺了会静默返回 0；
发送按钮对 `InvokePattern` 无效，必须真实鼠标点击；Edit 节点十几个且多数矩形为
NaN，按“面积最大”取会点空——这三条正是“窗口一改尺寸就点偏”的根因。

---

## 6. 配置

不引入配置文件。v1 参数全部走命令行：

```
pb run --a doubao --b workbuddy --seed "..." --hops 2 --timeout 180
pb read --run <run-id>          打印 transcript
```

浏览器与窗口相关的可变参数（CDP 端口、窗口点击比例）放常量，写在各自适配器顶部。

---

## 7. 运行与验收

**验收标准（M1）**：

1. `pb run --a doubao --b doubao --hops 2` 能跑完两跳，`turns/0001.json`、`0002.json` 落盘，`transcript.md` 可读，两跳 `status == "ok"`。
2. `pb run --a doubao --b workbuddy --hops 1`：第一跳豆包 ok，第二跳 WorkBuddy 返回明确 `blocked`，**进程不崩、不吞异常、有原因**。
3. 同一 run 目录重跑不会覆盖旧 turn（`input_hash` 相同的 turn 可复用）。

WorkBuddy 写侧的完整闭环（能取回回复）作为 M1.5，单独攻。

---

## 8. 已知风险

| 风险 | 现状 | 处理 |
|---|---|---|
| ~~WorkBuddy 发送后不进对话~~ | 已关闭 | 改走 CDP 通道，不再靠坐标点击 |
| 豆包发送按钮位置随窗口缩放变化 | 已规避 | 用相对查找而非写死坐标 |
| 免费额度限流 | 未遇到 | 预留 `rate_limited` 状态 |
| ~~Chromium 后台节流~~ | 已关闭 | CDP 注入不经过窗口前台状态 |
| WorkBuddy 重启带端口会杀掉用户当前窗口 | 已知 | 会话在服务端，重启不丢历史；由 `start-workbuddy.cmd` 统一入口 |

---

## 9. 下一步

1. ~~补 WorkBuddy 写侧闭环~~（已完成，见 §10）。
2. 接入 LLM 裁判（`ARCHITECTURE.md` §6），把 `--a/--b` 换成 `next_agent`。
3. `decisions.jsonl` 积累后编译规则表。

---

## 10. 首轮实测记录（2026-11-17 19:14）

| 命令 | 结果 |
|---|---|
| `pb check` | doubao 可用 / workbuddy 可用 |
| `pb run --a doubao --b doubao --seed "用一句话解释什么是 NTSC 制式" --hops 2` | 两跳均 `ok`，14.8s / 12.4s，产物 `runs/20261117-191339` |
| `pb run --a doubao --b workbuddy --seed "用一句话说明跳线盘的作用" --hops 2` | **两跳均 `ok`**：豆包 14.7s，WorkBuddy 98.5s，产物 `runs/20261117-192313` |

豆包侧的两个坑已在实现里解决：
- 发送按钮按"输入框向上 8 层、宽高 28–48px、最靠右"动态定位，不写死坐标；
- 发送后先等页面出现这句提问（最多 20s）才认为发出去，避免"页面没动但返回 ok"。

WorkBuddy 侧最后卡住的点：`SendInput` 的 `INPUT` 结构体缺 `MOUSEINPUT`，尺寸不对导致 API 静默返回 0。补上后立刻成功。另一处是发送必须用真实鼠标点击，`InvokePattern` 对 CEF 控件无效。

WorkBuddy 单跳约 100 秒（模型推理 + 界面轮询），比豆包慢一个量级，接力时超时要给到 120s 以上。

---

## 11. 通道切换记录（2026-11-17 20:37，CDP 落地）

UIA + 坐标点击路线在 UI 侧连续失败（`send_disabled_after_typing` / `no_stdout`），
根因是 WorkBuddy 有十几个 Edit 节点、多数矩形为空或 NaN，按“面积最大”取会点空，
窗口一被拖动或缩放必然复现。窗口锁死（方案 A）被否决，改走 CDP。

实测：

| 命令 | 结果 |
|---|---|
| `WorkBuddy.exe --remote-debugging-port=9223` | 单实例锁拒绝第二个实例；先杀进程再带端口起，`/json` 立即可用 |
| `python pb.py check` | doubao 可用 / workbuddy 可用 |
| `pb run --a doubao --b workbuddy --hops 2` | 两跳均 `ok`：豆包 11.6s，WorkBuddy 26.5s，产物 `runs/20261117-203722` |
| UI 通道两跳（`/api/start` + `/api/next`） | 两跳均 `ok`，WorkBuddy 回复里明确提到“现场有真人主持人” |

写侧的确定性提升来自三点：CDP 的点击与按键走渲染进程，不依赖系统焦点，也不受
窗口尺寸影响；发送按钮 `disabled` 是天然回读；完成判定改为“最后一条回复文本变了
并连续 2 轮稳定”，因为消息列表是虚拟滚动、节点会复用，数数量不可靠。

### 11.1 提案-质疑-修订循环实测（2026-11-17 21:45）

三段式模板（`relay.TEMPLATE_BY`：doubao=质疑者只问不改、workbuddy=提案者最小修订）
上线后跑通完整三轮：WorkBuddy 提案 → 豆包质疑（同意/质疑/置信度 7 分）→ WorkBuddy
修订（置信度 8.5 分，只改被质疑部分）。「老板说」插入经豆包页面核实已送达并生效
（豆包回复全程围绕插入的预算约束展开）。期间修的三个小问题：豆包增量切割在多行
模板下失败（改归一化 rfind 定位提问位置）、页面混入“展开全部/搜索 N 个关键词/
参考 N 篇资料”UI 文案（加入噪声过滤）、UI 记录 prompt 截断 200 字看不到“老板说”
（扩到 600 字）。


