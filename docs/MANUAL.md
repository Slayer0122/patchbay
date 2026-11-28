# Patchbay 说明书

本文是 [README](../README.md) 的展开版：从安装到排障，按实际使用顺序写。
所有路径均相对仓库根目录。

---

## 1. 它解决什么问题

豆包和 WorkBuddy 都是「只能坐在窗口里用」的 AI：没有稳定 API，会话也不能被外部程序编排。
Patchbay 用 Playwright 通过 CDP 接管这两个客户端的渲染进程，把它们的输入输出接进同一条回合流：

- 你出一句话题，小陈（WorkBuddy）先答；
- 下一轮小林（豆包）接小陈的原话，再下一轮小陈接小林的原话；
- 你随时可以插话、@ 某一个人、或打开自动让它们自己往下跑；
- 每一轮的提问、回答、耗时、状态都写进 `runs/`。

它不修改两个客户端的安装，不使用系统级鼠标/键盘钩子，也不把内容发往第三方服务。

---

## 2. 环境准备

| 项 | 要求 |
|---|---|
| 系统 | Windows 10 / 11 |
| Python | 3.10 及以上，建议 3.12 |
| 豆包 | 桌面客户端，已登录 |
| WorkBuddy | 桌面客户端，已登录（只 @ 豆包时可暂不装） |
| 网络 | 两个客户端能正常对话即可；Patchbay 自身不联网 |

确认 Python 可用：

```powershell
python --version
```

> 如果 `python` 不在 PATH，用完整路径调用，例如
> `C:\Users\<你>\AppData\Local\Programs\Python\Python312\python.exe`。

---

## 3. 安装

### 3.1 一键配置（推荐）

1. 安装 Python 3.12，安装时勾选 **Add Python to PATH**；没有 Python 时脚本会自动下载并安装。
2. 安装并登录豆包桌面端、WorkBuddy。
3. 解压后双击 `setup.cmd`。

脚本会自动：

- 检测不到 Python 3.10+ 时，优先用 winget，失败则下载 python.org 官方安装包（约 27MB）按用户静默安装；
- 查找豆包内层 `Application\app\Doubao.exe` 与 WorkBuddy `WorkBuddy.exe`，
  查找顺序是运行中的进程 → 常见安装目录 → 注册表卸载项 → 开始菜单快捷方式；
- 写入或补全 `patchbay.local.json`；
- 安装缺失的 Python 依赖；
- 启动 Patchbay，调用本地 API 自动绑定并拉起两个客户端；
- 在桌面创建 **Patchbay** 快捷方式，以后直接双击它启动。

绑定 WorkBuddy 会重启它，运行前先保存手头内容。若脚本找不到某个客户端，
会弹出文件选择框；取消后也可以在 `patchbay.local.json` 里手动填路径，
或者继续用下面的手动安装。

### 3.2 手动安装

```powershell
git clone <仓库地址> patchbay
cd patchbay
python -m pip install -r requirements.txt
```

依赖包含 Playwright、pywebview、pystray、Pillow 与 pythonnet。
**不需要** `playwright install`：Patchbay 连接本机已运行的应用，不下载浏览器内核。

### 3.3 生成本机配置

```powershell
copy config.example.json patchbay.local.json
notepad patchbay.local.json
```

`patchbay.local.json` 已被 `.gitignore` 忽略，可以放心写本机路径。最小配置示例：

```json
{
  "doubao_exe": "C:\\Users\\<你>\\AppData\\Local\\Doubao\\Application\\app\\Doubao.exe",
  "workbuddy_exe": "D:\\WorkBuddy\\WorkBuddy.exe"
}
```

找不到路径时先不填也可以：`patchbay/config.py` 会按常见安装位置自动探测。
探测不到时，界面会明确提示「请设置 PB_DOUBAO_EXE / workbuddy_exe」。

### 3.4 两个 exe 的注意点

- **豆包**：必须指向内层 `Application\app\Doubao.exe`。
  外层 Launcher 会把 `--remote-debugging-port` 参数吃掉，导致端口起不来。
- **WorkBuddy**：指向 `WorkBuddy.exe` 本体即可。

---

## 4. 启动

三种方式等价，选一种：

```powershell
python app.py        # 桌面壳：原生窗口 + 托盘常驻，推荐
python pb_web.py     # 只起本地服务，手动开浏览器
Patchbay.cmd         # 双击启动桌面壳（无控制台窗口）
```

然后访问 <http://127.0.0.1:8765>（`app.py` 会自动打开窗口）。

- 关窗口 = 收进托盘，服务继续跑；托盘菜单「退出」才真正结束。
- 重复启动不会起第二个实例，只会把已有窗口唤出来。
- 日志：`.runtime/app.log`；组长凭据：`.runtime/leader_token`。

### 4.1 首次绑定

1. 顶部「小林」一行点 **绑定**。
   - 没开豆包：Patchbay 会带调试端口（默认 9224）拉起它。
   - 豆包已经开着但没带端口：界面会提示「请完全退出豆包后再试」。
     Patchbay **不会**杀豆包（它同时是会话宿主，杀它会丢会话）。
2. 「小陈」一行点 **绑定**。
   - WorkBuddy 有单实例锁，Patchbay 会先结束旧进程再带端口（默认 9223）重启，
     然后最小化到任务栏。**绑定前先保存 WorkBuddy 里未保存的内容。**
3. 两个指示灯变绿、通道信息出现「桌面版 9224 / 9223」即就绪。

### 4.2 选择会话

左侧三栏：

- **话题**：历史 run 列表，点一条可翻旧记录；
- **小林**：豆包当前账号下的会话列表；
- **小陈**：WorkBuddy 的会话列表。

在「小林」「小陈」里各点一条，即为本次 run 绑定的会话。
绑定关系写进 `runs/<run-id>/bind.json`；之后每一轮发送前都会先切回该会话，
切不过去会报 `session_switch_failed`，而不是把话发到当前碰巧打开的会话。

---

## 5. 界面与操作

### 5.1 顶栏

| 控件 | 作用 |
|---|---|
| 小林 · 模型 ▾ · 绑定 | 切换豆包模型 / 绑定豆包 |
| 小陈 · 模型 ▾ · 绑定 | 切换 WorkBuddy 模型 / 绑定 WorkBuddy |
| 记忆 | 查看、编辑角色复盘与项目笔记 |
| 复盘 | 让两位各写 3 条复盘，追加到成长记录 |
| 通道信息 | 当前走桌面版还是回退通道 |
| 回到当前 | 翻旧记录时跳回正在进行的对话 |
| 新对话 | 结束当前界面会话，下一条消息开新 run（上一场会在后台复盘） |

### 5.2 底栏

| 控件 | 作用 |
|---|---|
| 私聊小陈 / 私聊小林 | 点亮后，发送时自动补 `@小陈` / `@小林` |
| 输入框 + ↑ | 发送并推进一轮；Enter 发送，Shift+Enter 换行 |
| 自动 | 开/关自动接力 |
| 下一轮 | 不输入内容，只让下一位接话；输入框有字会一起带走 |
| 停止 | 丢弃排队指令，并尽力中断当前生成（适配器支持时） |

另外：窗口内按**鼠标侧键（靠手掌那颗，后退）** = 下一轮；其它程序里这颗键仍是后退。

### 5.3 第一条消息

没有正在进行的 run 时，发送的第一句话就是话题，run 自动创建。
不需要先点「开始」。

---

## 6. 三种对话模式

### 6.1 接力（默认）

- 话题先发给小陈（WorkBuddy）；
- 下一轮发给另一个人，正文是对方的原话；
- 你在输入框写的话，以「老板说：<原话>」追加在正文末尾，不改写原文；
- 每轮跑完就停，等你点「下一轮」。

发送时 Patchbay 会在正文后追加一段**身份约束**（只以本人第一人称发言，不代写对方），
这段只发给模型，不写进记录。

### 6.2 @ 直连

句首写 `@小林` / `@豆包` / `@doubao` / `@小陈` / `@WorkBuddy` / `@wb`，
这一条只发给被点名的人，另一个人不动。适合单独追问、改稿、排查。

### 6.3 自动接力

点「自动」后：

- 每轮要求模型在最后一行写交接标记：
  - `【交接】继续` → 继续下一轮；
  - `【交接】一致` → 双方已认可，停；
  - `【交接】等老板：<说明>` → 需要你拍板，停。
- 标记缺失时，只看回复结尾 400 字兜底：
  - 出现「待你拍板 / 等你签字 / 你定方向 / 你去扫码」等 → 停；
  - 出现「这版我签 / 可以交 / 全部闭环」且没有未决词 → 停；
  - 否则继续。
- 连续最多 12 轮（`patchbay/auto.py` 的 `AUTO_MAX`），到顶自动停。
- 停止原因会显示在状态栏，并写进该轮 Turn 的 `extra.handoff`。

自动模式不会替你确认风险操作；涉及删除、发布、付款等动作时请自己看一眼。

---

## 7. 复盘与记忆

点「复盘」后，Patchbay 让两位各写 3 条（确认了什么 / 哪里改变立场 / 下次怎么做），
追加到：

```
memory/agents/doubao.md      小林
memory/agents/workbuddy.md   小陈
memory/projects/default.md   项目共享记忆
```

- 单个文件上限 30000 字符；
- 「记忆」弹窗可直接编辑并保存；
- 记忆是**给人看的记录，不会自动注入模型上下文**；需要时由你在话题里引用；
- `memory/` 已 gitignore，不会被提交。

---

## 8. 组长（外部程序）接入

组长可以是 Codex、脚本或任何能发 HTTP 请求的程序。

### 8.1 取凭据

```powershell
Get-Content .runtime\leader_token -Raw
```

也可以用环境变量 `PB_LEADER_TOKEN` 指定（优先于文件）。
删除 `.runtime/leader_token` 即刻撤销旧凭据；重启后会重新生成。

### 8.2 调用示例（PowerShell 5.1）

```powershell
$token = (Get-Content .runtime\leader_token -Raw).Trim()
$h = @{ Authorization = "Bearer $token" }

# 看状态
Invoke-RestMethod -Uri http://127.0.0.1:8765/api/state -Headers $h

# 推进一轮，并带一句话
$body = [Text.Encoding]::UTF8.GetBytes('{"interject":"请继续，把风险点列全"}')
Invoke-RestMethod -Uri http://127.0.0.1:8765/api/next -Method Post -Headers $h -Body $body
```

> Windows PowerShell 5.1 直接用字符串 `-Body` 发中文会乱码，务必先转成 UTF-8 字节。

### 8.3 权限边界

组长可以读状态、读记录、绑定、开新话题、推进、切换会话；
以下操作只允许本机 UI（老板）：

`/api/new`、`/api/stop`、`/api/auto`、`/api/retro`、`/api/memory`（写）、
`/api/model`、`/api/doubao_mode`、`/api/approve`。

组长调用这些会得到 `403 该操作仅老板可用`。

### 8.4 接口一览

| 方法 | 路径 | 参数 | 说明 |
|---|---|---|---|
| GET | `/api/state` | — | 状态、轮次、绑定、进度、队列长度 |
| GET | `/api/runs` | — | 历史 run 列表 |
| GET | `/api/run` | `id` | 某 run 的 bind + turns |
| GET | `/api/sessions` | `target` | `doubao` / `workbuddy` 的会话列表 |
| GET | `/api/models` | `target`、`refresh=1` | 模型列表（缓存 10 分钟） |
| GET | `/api/memory` | `kind=agent\|project`、`target` | 读记忆 |
| POST | `/api/bind` | `target` | 绑定某侧 |
| POST | `/api/start` | `topic`、`bind` | 开始新话题 |
| POST | `/api/next` | `interject`、`bind` | 推进一轮；无 run 时自动开新局 |
| POST | `/api/open` | `target`、`id` | 切换某侧会话 |
| POST | `/api/stop` | — | 老板：停止 |
| POST | `/api/new` | — | 老板：开新局 |
| POST | `/api/auto` | `on` | 老板：自动开关 |
| POST | `/api/retro` | — | 老板：复盘 |
| POST | `/api/memory` | `kind`、`target`、`text` | 老板：写记忆 |
| POST | `/api/model` | `target`、`name` | 老板：切模型 |
| POST | `/api/approve` | `note` | 老板：把「批准开工」记进会议 |

无 `Authorization` 的请求按本机老板处理；错误凭据返回 401。
服务只监听 `127.0.0.1`，并校验 `Host` / `Origin` 同源。

---

## 9. 数据与备份

| 目录 | 内容 | 是否入库 |
|---|---|---|
| `runs/<run-id>/turns/*.json` | 每轮提问、回答、状态、耗时、extra | 否 |
| `runs/<run-id>/transcript.md` | 人读流水 | 否 |
| `runs/<run-id>/bind.json` | 话题与两侧会话绑定 | 否 |
| `runs/<run-id>/raw/` | 原始输出文本 | 否 |
| `memory/` | 角色成长记录、项目笔记 | 否 |
| `.runtime/` | 日志、cookie、token、Edge profile | 否 |

备份：直接复制 `runs/`、`memory/` 与 `patchbay.local.json` 即可。
`.runtime/` 含登录态与凭据，按需备份，不要外发。

清理：`runs/` 不会自动删除，长期使用请按日期归档。
删除某个 run 目录不影响其他 run；但正在进行的 run 正在写它。

---

## 10. 安全须知

1. **不要**把 8765 端口映射到局域网/公网。当前设计假定只有本机能访问。
2. `.runtime/leader_token` 等同组长密码；泄露后删除文件并重启即可换新。
3. `.runtime/doubao-cookies.json` 是豆包登录态；`runs/` 与 `memory/` 是真实对话。
   分享仓库或日志前先确认这些目录没被打包。
4. 适配器通过 CDP 操作客户端，等同于「你本人在操作」；自动化行为是否符合
   两个客户端的使用条款，请自行判断并承担相应责任。
5. 本项目与豆包、WorkBuddy 的开发商无任何关联，未获其背书。

---

## 11. 故障排查

| 现象 | 可能原因 | 处理 |
|---|---|---|
| 「豆包桌面端未就绪」 | 豆包没开，或开着但没带调试端口 | 完全退出豆包，再点绑定；Patchbay 会带 9224 拉起 |
| 提示找不到豆包 exe | 路径不对 / 指向了外层 Launcher | 配置 `doubao_exe` 为 `Application\app\Doubao.exe` |
| 「豆包启动后调试端口没开出来」 | 版本不支持 CDP，或被安全软件拦截 | 手动运行一次带参数启动，检查 9224；看 `.runtime/desk.log` |
| WorkBuddy 绑定后窗口消失 | Patchbay 把它最小化到任务栏了 | 从任务栏恢复；绑定前先保存未保存内容 |
| WorkBuddy 连不上 9223 | 进程被单实例锁接管 | 关闭 WorkBuddy 后让 Patchbay 重新拉起，或运行 `start-workbuddy.cmd` |
| 「没有找到输入框」 | 客户端还在加载，或版本改版 | 等页面加载完再绑定；改版则需更新选择器 |
| `send_disabled_after_typing` | 输入后发送按钮仍禁用 | 重试；检查是否触发了客户端自己的内容审查 |
| `send_not_registered` | 提问没出现在页面（未登录/断网） | 手动在客户端发一条确认；重新登录 |
| 生成超时 | 单轮最长 900 秒 | 拆小任务，或稍后重试 |
| `session_switch_failed` | 绑定的会话被删/改名 | 重新在左侧选会话，开新 run |
| 401 凭据无效 | 组长 token 错或已撤销 | 重新读 `.runtime/leader_token` |
| 403 forbidden origin | 用了非 `127.0.0.1` / `localhost` 访问 | 换回本机地址 |
| 403 该操作仅老板可用 | 组长调了老板专属接口 | 改由本机 UI 操作 |
| 409 已有一条指令在排队 | 生成中又点了一次 | 等当前轮结束 |
| 页面空白 / 打不开 | 服务没起或端口被占 | 看 `.runtime/app.log`；改 `PB_PORT` 后重启 |
| 托盘图标不见了 | Explorer 重启 | 重新运行 `python app.py`（单实例会唤出已有窗口） |
| 自动模式不停 / 过早停 | 模型没写交接标记，走了兜底 | 看状态栏的停止原因；必要时手动停止并调整提示 |

### 11.1 收集排障信息

```powershell
Get-Content .runtime\app.log -Tail 100
Get-Content .runtime\desk.log -Tail 100
Invoke-WebRequest http://127.0.0.1:9224/json/version   # 豆包
Invoke-WebRequest http://127.0.0.1:9223/json/version   # WorkBuddy
```

端口有 JSON 返回 = 通道可用；连接被拒绝 = 客户端没带调试端口启动。

---

## 12. FAQ

**Q：会把我的对话上传到别的服务器吗？**
不会。Patchbay 只在本机通过 CDP 操作两个客户端；没有遥测、没有中转服务。
对话内容仍会按两个客户端原本的方式发往它们各自的模型服务。

**Q：为什么豆包默认走桌面版，不直接自动化网页？**
网页登录 cookie 有会话级的，浏览器一重启就掉；桌面版更稳定。
网页版保留为回退通道，设 `PB_DOUBAO_WEB=1` 可启用。

**Q：能同时跑两个话题吗？**
不能。Playwright 同步对象和两个客户端都只允许单 Worker 串行。

**Q：能换成别的 AI 吗？**
可以。实现 `patchbay/adapters/base.py` 的 `Adapter`（`ready()` / `ask()`），
在 `relay.get_adapter()` 注册即可；但 UI 的会话/模型读取需要相应实现。

**Q：模型列表是写死的吗？**
不是。打开模型菜单时实时从客户端读取，缓存 10 分钟。

**Q：怎么改端口？**
在 `patchbay.local.json` 里改 `ui_port` / `doubao_cdp_port` / `workbuddy_cdp_port`，
或用对应的 `PB_*` 环境变量。改调试端口后要确保客户端以该端口重新启动。
批处理脚本只读环境变量，不读 JSON。

**Q：怎么完全退出？**
托盘菜单「退出」。只关窗口只是收进托盘。

**Q：怎么卸载？**
结束进程后删除整个仓库目录即可；两个客户端不受影响
（Patchbay 只给它们加过启动参数，没有改安装）。

---

## 13. 已知限制

- 仅 Windows；
- 适配器依赖客户端当前 DOM，客户端改版可能失效；
- 无自动化测试与 CI，升级 Python/依赖后建议先 `python pb.py check`；
- `runs/` 不自动清理；
- 自动接力的停止判定是启发式，重要决策仍需人看一眼。

---

## 14. 许可与作者

Copyright 2026 **Slayer0122** · <507658606@qq.com>

Apache License 2.0，全文见 [LICENSE](../LICENSE)，版权与免责声明见 [NOTICE](../NOTICE)。
