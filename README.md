# Patchbay · 跳线盘

> **Beta 预览（1.1.0-beta）**：当前 `main` 分支包含内置 harness 等新功能，不开放下载、不更新安装压缩包；
> 可下载版本仍以 [Releases](https://github.com/Slayer0122/patchbay/releases/latest) 页的 v1.0.3 为准。

**让 Codex 等外部程序当组长，指挥豆包与 WorkBuddy 接力。**

Patchbay 把两个只能坐在 GUI 里的 AI 接进同一条回合流：组长通过本地 API 主持讨论，
豆包（小林）与 WorkBuddy（小陈）轮流接对方原话；你 @谁，谁单独答；你开自动，
它们自己判断该继续还是该等你拍板。新建、停止、自动开关、分叉这些拍板动作始终只归老板。
每一句话都落盘，随时能翻旧账。

> 不是自动编排器，是一张跳线盘：每个 harness 是一个带输入孔 / 输出孔的设备，
> 插哪根线由人决定，但「谁有信号、信号是什么、卡在哪」由面板负责看清。

### 两种主持方式

- **组长接入**：外部程序用 Bearer token 调本地 API，读状态、选会话、开话题、
  推进轮次；权限边界写死，组长不能替老板拍板。适合让 Codex 之类的自动化跑完整流程，
  人只保留最终决定权。完整接口见 [组长（外部接入）](#组长外部接入)。
- **自己主持（默认）**：不开组长时，本机 UI 就是老板，每轮手动点「下一轮」。

- **作者**：Slayer0122 · <507658606@qq.com>
- **许可**：Apache License 2.0
- **下载**：[最新 Release](https://github.com/Slayer0122/patchbay/releases/latest)
- **赞助**：[微信赞赏码（网页版）](https://slayer0122.github.io/patchbay/)
- **平台**：Windows 10 / 11（依赖桌面客户端与 CDP，暂不支持其他系统）

---

## 它能做什么

| 能力 | 说明 |
|---|---|
| **组长接入** | 外部程序（如 Codex）用 Bearer token 调本地 API，可主持但不能替老板拍板 |
| 双向接力 | 豆包与 WorkBuddy 轮流接对方原话，正文不改写，只追加你的话 |
| @ 直连 | 句首 `@小林` / `@豆包` / `@小陈` / `@WorkBuddy` / `@wb`，跳过接力单聊 |
| 自动接力 | 每轮都要求模型写 `【交接】继续 / 一致 / 等老板`；开自动后据此停或续，默认最多 12 轮 |
| 分叉合并 | 主线一键分叉成左右两列并行，每列独立输入、可双发；两侧完成后合并并生成匿名总结，分支记录只读保留 |
| 会话组合 | 新建对话时从两边已有会话各选一条组合成一条 Patchbay 对话；分支子对话收进父对话，不在客户端里新建会话 |
| 全程落盘 | 每个 run 的 `turns/*.json`、`transcript.md`、`bind.json` 都存在 `runs/` |
| 应用内更新 | 顶栏「检查更新」读 GitHub **正式 Release**（跳过 beta/草稿），提示最新版本与更新要点；「立即更新」拉取该正式 tag |
| 内置反代网关（可选，默认关） | 开启后随 Patchbay 启停：把 WorkBuddy / Qoder / Trae 等账号接成 OpenAI 兼容接口并自带 Web 面板；关闭时不拉起 |
| 桌面壳 | PyWebView 原生窗口 + 托盘 + 单实例；关窗只收托盘，不中断服务 |
| 自愈 | 端口掉了自动带调试参数拉起豆包 / WorkBuddy，句柄失效自动重连 |

---

## 工作原理

```
┌──────────────────┐      ┌──────────────────────────┐
│ 老板（本机 UI）   │      │ 组长（Codex 等外部程序）  │
│ 无凭据            │      │ Authorization: Bearer    │
└────────┬─────────┘      └────────────┬─────────────┘
         │                             │
         └──────────────┬──────────────┘
                        │ 本地 HTTP（Host / Origin 同源校验）
┌───────────────────────▼─────────────────────┐
│  pb_web.py                                  │  单 Worker 线程串行调度
│  ┌────────────┬───────────┐                 │
│  │ relay 接力  │ auto 判定 │                 │
│  └────────────┴───────────┘                 │
└───────┬─────────────────────────────┬───────┘
        │ Playwright                  │ Playwright
        │ CDP :9224                   │ CDP :9223
┌───────▼────────┐            ┌───────▼──────────┐
│ 豆包桌面客户端  │            │ WorkBuddy 桌面   │
│ （小林）        │            │ （小陈）          │
└────────────────┘            └──────────────────┘
        runs/ · .runtime/（均不入库）
```

Playwright 通过 CDP 直接操作两个客户端的渲染进程：不移动系统鼠标、不注入系统键盘。
两个适配器共用 `patchbay/_pw.py` 里的单例（Playwright sync API 同进程只能启动一次）。

---

## 环境要求

- Windows 10 / 11
- Python 3.10+（建议 3.12）
- [豆包桌面客户端](https://www.doubao.com/)（接力必需）
- WorkBuddy 桌面客户端（接力必需；只 @ 豆包时可暂不装）
- 两个客户端都已登录

Python 依赖见 [requirements.txt](requirements.txt)。**不需要**执行 `playwright install`——
Patchbay 连接的是本机正在运行的应用，不下载浏览器。

---

## 一键配置（推荐）

1. 安装 Python 3.12，安装时勾选 **Add Python to PATH**；没装也没关系，`setup.cmd` 会自动下载安装
2. 安装并登录豆包桌面端、WorkBuddy
3. 解压后双击 `setup.cmd`

脚本会自动完成：

- 检测不到 Python 3.12 时，自动用 winget 或 python.org 官方安装包安装
- 查找豆包内层 `Application\app\Doubao.exe` 与 WorkBuddy 的 `WorkBuddy.exe`
- 写入 `patchbay.local.json`
- 安装缺失的 Python 依赖
- 启动 Patchbay，并自动连接、拉起两个客户端
- 在桌面创建 **Patchbay** 快捷方式；以后直接双击它启动

> 连接 WorkBuddy 会重启它，先保存手头内容。若脚本找不到某个客户端，
> 会弹出文件选择框；取消后也可以在 `patchbay.local.json` 里手动填路径。

---

## 手动安装

```powershell
git clone <仓库地址> patchbay
cd patchbay

python -m pip install -r requirements.txt

# 生成本机配置（此文件已被 .gitignore 忽略）
copy config.example.json patchbay.local.json
notepad patchbay.local.json      # 填 doubao_exe / workbuddy_exe
```

启动方式二选一：

```powershell
python app.py        # 桌面壳：原生窗口 + 托盘常驻（推荐）
python pb_web.py     # 只起本地 Web 服务，用浏览器打开 http://127.0.0.1:8765
```

也可以在资源管理器双击 `Patchbay.cmd`。

打开界面后：

1. 两个客户端会被自动连接（豆包默认走桌面版 9224）；连不上时点左侧「刷新」，它会就地重绑并给出失败原因。
2. 点左侧「新建」，在弹出的双列选择器里从两边**已有**会话各选一条，点「创建」——这会在 Patchbay 里组合出一条新对话，不会在客户端里新建会话。
3. 在底部输入第一句话，回车发送——这一句就是话题。
4. 每轮跑完会停下；点「下一轮」才继续。输入框里写字再发送，会以「老板说：…」追加在对方意见末尾。
5. 想让它自己跑，点「自动」；想单聊，先点输入框左侧的「私聊小陈 / 私聊小林」，或在开头写 `@小陈 …`。
6. 想并行两条思路，点「分叉」两列各写一条任务；两侧完成后点「合并」，会冻结产出并生成一段匿名总结。

命令行也能跑：

```powershell
python pb.py check
python pb.py run --seed "用三句话说明跳线盘的隐喻" --hops 4
```

---

## 配置

优先级：**环境变量 > `patchbay.local.json` > 自动探测 / 默认值**。

配置文件路径默认是仓库根目录的 `patchbay.local.json`，可用 `PB_CONFIG` 指向别处。
示例见 [config.example.json](config.example.json)。

| JSON 键 | 环境变量 | 默认值 | 说明 |
|---|---|---|---|
| `runtime_dir` | `PB_RUNTIME_DIR` | `.runtime` | 运行数据目录（日志、token、浏览器 profile） |
| `ui_port` | `PB_PORT` | `8765` | 本地 Web UI 端口 |
| `leader_label` | `PB_LEADER_LABEL` | `组长（Codex）` | 外部接入方的显示名 |
| `leader_token_file` | `PB_LEADER_TOKEN_FILE` | `.runtime/leader_token` | 组长凭据文件；删除即撤销 |
| `doubao_cdp_port` | `PB_DOUBAO_CDP_PORT` | `9224` | 豆包桌面端调试端口 |
| `doubao_exe` | `PB_DOUBAO_EXE` | 自动探测 | 豆包内层 `app\Doubao.exe` 路径 |
| `edge_cdp_port` | `PB_EDGE_CDP_PORT` | `9222` | 豆包网页版调试端口（回退通道） |
| `edge_profile` | `PB_EDGE_PROFILE` | `.runtime/edge-profile` | 网页版专用浏览器 profile |
| `edge_url` | `PB_EDGE_URL` | `https://www.doubao.com/chat/` | 网页版起始地址 |
| `edge_exe` | `PB_EDGE_EXE` | 自动探测 | Edge 可执行文件 |
| `workbuddy_cdp_port` | `PB_WORKBUDDY_CDP_PORT` | `9223` | WorkBuddy 调试端口 |
| `workbuddy_exe` | `PB_WORKBUDDY_EXE` | 自动探测 | WorkBuddy 可执行文件 |
| `gateway.enabled` | `PB_GATEWAY_ENABLED` | `false` | 是否启用内置反代网关（默认关，不拉起） |
| `gateway.port` | `PB_GATEWAY_PORT` | `8788` | 内置网关本地端口（只绑 127.0.0.1） |
| `gateway.data_dir` | `PB_GATEWAY_DATA_DIR` | `.runtime/gateway` | 网关账号/用量/日志数据目录 |

额外开关：

- `PB_LEADER_TOKEN`：直接指定组长凭据，优先于凭据文件。
- `PB_DOUBAO_WEB=1`：豆包改走网页版适配器（调试用，默认桌面版）。
- `PB_HOOK_TEST=1`：鼠标侧键触发下一轮的干跑自检。

修改端口后，启动脚本 `pb-start.cmd` / `start-workbuddy.cmd` 会读取对应环境变量；
`patchbay.local.json` 里的端口不会被批处理脚本读取。

---

## 自动接力的停止规则

每一轮（自动开或不开）都会在提示词末尾要求模型在**最后一行**单独写：

```
【交接】继续 —— 还有需要对方回答或处理的事
【交接】一致 —— 这一版已认可，没有未决项
【交接】等老板：<一句话说明要老板定什么>
```

开「自动」后按两边最近一次表态判定：

- 两边都不喊停 → 继续下一轮；
- `一致` 需要**连续两次**才停；
- `等老板` 要**两边都表态**才算停（单边喊停只当把球扔给老板，继续让对方接一轮）；
- 停止原因写进该轮 Turn 的 `extra.handoff`，并追加到 `runs/<id>/auto.jsonl`；
- 模型没写标记时，仍按回复结尾 400 字兜底判断（拍板 / 收口 / 仍有未决项）；
- 连续轮数上限 `AUTO_MAX = 12`，到顶自动停。

这套规则是为了避免「我签 / 你定」这类词被误当开关，细节见 [patchbay/auto.py](patchbay/auto.py)。

---

## 组长（外部接入）

外部程序（例如 Codex）可以主持讨论，但老板专属操作会被拒绝
（新建、停止、自动开关、改模型、切换豆包通道、批准、删除会话）。

```powershell
$token = Get-Content .runtime\leader_token -Raw
curl.exe -s http://127.0.0.1:8765/api/state -H "Authorization: Bearer $token"
```

组长可用的主要接口：

| 方法 | 路径 | 作用 |
|---|---|---|
| GET | `/api/state` | 当前状态、轮次、绑定、进度 |
| GET | `/api/runs` | 历史对话列表 |
| GET | `/api/run?id=` | 某次 run 的全部回合（含合并视图） |
| GET | `/api/sessions?target=` | 某侧会话列表（含占用映射） |
| GET | `/api/models?target=` | 某侧模型列表 |
| POST | `/api/session/new` | 组合一条 Patchbay 会话（`bind` 两边各一条） |
| POST | `/api/start` | 开始新话题（组长会记作 leader 发言） |
| POST | `/api/next` | 推进一轮，可带 `interject` |
| POST | `/api/open` | 切换某侧会话 |
| POST | `/api/rename` | 重命名某条 Patchbay 对话 |
| POST | `/api/fork` / `/api/merge` | 分叉 / 合并 |

老板额外可用：`/api/new`、`/api/stop`、`/api/auto`、`/api/model`、`/api/doubao_mode`、
`/api/approve`、`/api/delete`。

---

## 目录结构

```
patchbay/
├─ app.py                 桌面壳（窗口 / 托盘 / 单实例）
├─ setup.cmd              一键配置入口（双击）
├─ setup.ps1              路径探测 / 配置 / 依赖 / 启动
├─ pb_web.py              本地 HTTP 服务与调度 Worker
├─ pb.py                  命令行入口
├─ patchbay/
│  ├─ config.py           集中配置（本文件不含个人路径）
│  ├─ relay.py            接力 / @点名 / 适配器缓存
│  ├─ auto.py             自动接力停止判定
│  ├─ store.py            run 落盘 / 合并视图
│  ├─ _pw.py              Playwright 单例
│  ├─ _desk.py            豆包桌面端拉起
│  ├─ _wb.py              WorkBuddy 拉起
│  ├─ _edge.py            豆包网页版回退通道
│  └─ adapters/           doubao / doubao_desk / workbuddy / base / extract
├─ web/index.html         单页 UI
├─ version.json           版本与更新要点（发版信息，应用内检查更新改读 GitHub Release）
├─ docs/                  设计稿、实测记录、说明书、发版清单
├─ config.example.json    配置模板
├─ patchbay.local.json    本机配置（gitignore）
├─ runs/                  对话产物（gitignore）
└─ .runtime/               Cookies / token / profile / 日志（gitignore）
```

---

## 数据、隐私与安全

- 本地 HTTP 服务只绑定 `127.0.0.1`，并校验 `Host` / `Origin` 同源，降低 DNS rebinding
  与恶意网页跨站 POST 的风险。
- 无 `Authorization` 的请求视为本机老板；带正确 Bearer token 视为组长；其余一律 401。
- `.runtime/` 可能包含**登录 Cookie、组长 token、浏览器 profile**；`runs/`
  是**真实对话**。这些目录已全部 gitignore，不要提交、不要打包分享。
- 组长 token 存在 `.runtime/leader_token`，删除文件即刻失效；也可用 `PB_LEADER_TOKEN` 指定。
- 自动化操作第三方客户端可能违反其服务条款，使用前请自行确认；本项目与豆包、WorkBuddy
  的开发商无任何关联。

---

## 已知限制

- **仅 Windows**：依赖 Win32 窗口、任务栏最小化、WMI 拉起客户端。
- **选择器脆弱**：适配器依赖客户端当前版本的 DOM 结构；客户端改版后可能需要更新选择器。
- **单 Worker 串行**：同一时刻只跑一轮，Playwright 同步对象不允许跨线程。
- **无自动化测试 / CI**：目前靠 `python pb.py check` 与实跑验证。
- **`runs/` 不会自动清理**：长期使用请自行归档或删除。
- 端口冲突时请改 `PB_*_CDP_PORT` / `PB_PORT`，并确保客户端以对应端口启动。
- **工具集仅 M1/M2（默认关闭）**：在 `patchbay.local.json` 的 `tools.enabled=true` 后，内置模型可调用
  `read` / `glob` / `grep`（只读）以及需审批的 `write` / `edit` / `shell`；未开启时只支持纯文本对话。
  MCP（M3）、Skills（M4）与网页搜索、PPT 等技能尚未实现，设计见
  [docs/TOOLSET-DESIGN.md](docs/TOOLSET-DESIGN.md)。

---

## 文档

- [docs/MANUAL.md](docs/MANUAL.md) —— 完整说明书：安装、新建对话、分支合并、组长、排障、备份
- [docs/BUILTIN-GATEWAY.md](docs/BUILTIN-GATEWAY.md) —— 内置反代网关（可选、默认关）的开关、接口与风险说明
- [docs/TOOLSET-DESIGN.md](docs/TOOLSET-DESIGN.md) —— 工具集（M1/M2 本地工具已实现，M3 MCP / M4 Skills 未开始）
- [docs/RELEASE.md](docs/RELEASE.md) —— 发版清单：版本号、更新提示与附带脚本同步
- [docs/PROJECT.md](docs/PROJECT.md) —— 初版立项书（2026-11-17，历史沿革）
- [docs/CHARTER-V1.1.md](docs/CHARTER-V1.1.md) —— v1.1 迭代立项书：自 v1.0.3 基线以来全部改动、范围、里程碑、验收与风险
- [docs/ARCHITECTURE.md](docs/ARCHITECTURE.md) —— 架构与待决问题
- [docs/DEV-V1.md](docs/DEV-V1.md) —— v1 开发记录与实现要点
- [docs/DIALOGUE-PATTERNS.md](docs/DIALOGUE-PATTERNS.md) —— 对话协议与接力规则
- [docs/PROBE-RESULTS.md](docs/PROBE-RESULTS.md) —— 两个客户端的实测记录

---

## 赞助

Patchbay 免费、无广告、不锁功能。如果它替你省下了来回粘贴的时间，可以请我喝杯咖啡：
打开[赞助页](https://slayer0122.github.io/patchbay/)扫码，付完把昵称（可选主页链接、留言）发邮件到 `507658606@qq.com`，标题写「[赞助] 昵称」，
名单会出现在应用顶部栏的「赞助」面板和 [docs/SPONSORS.md](docs/SPONSORS.md)。
不想露名字就在邮件里写「匿名老板」，档位和规则都写在赞助页里。

---

## 许可

Copyright 2026 Slayer0122

以 Apache License 2.0 授权，全文见 [LICENSE](LICENSE)；版权与免责声明见 [NOTICE](NOTICE)。
