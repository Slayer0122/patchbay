# 版本迭代说明（发版同步清单）

> 适用：每次对外发布新版本。
> 目的：业务代码之外，把**版本号、更新提示、附带脚本、依赖、文档、发布资产**一次同步到位。
> 维护：新增或改名脚本时，把它补进第 4 节的表。

---

## 1. 发版总览

一次完整发版按顺序做五件事：

1. 定版本号，写本版更新要点
2. 同步三处版本号 + `version.json`
3. 检查附带脚本、依赖、端口、配置模板
4. 本地验证（启动、检查更新、分叉、窄窗）
5. 提交推送 → 打标签 → 传 zip → 发布后复查

最小同步集：

| 类别 | 文件 |
|---|---|
| 版本号 | `pyproject.toml`、`version.json`、`pb_web.py` |
| 更新提示 | `version.json`（必须推送到 `main`） |
| 安装 / 启动 | `setup.ps1`、`setup.cmd`、`Patchbay.cmd`、`pb-start.cmd`、`start-workbuddy.cmd` |
| 依赖 | `requirements.txt`、`pyproject.toml`、`setup.ps1` |
| 配置模板 | `config.example.json` |
| 用户文档 | `README.md`、`docs/MANUAL.md`、`web/index.html` 帮助 FAQ |
| 发布资产 | `dist/patchbay-vX.Y.Z.zip`、Git tag、GitHub Release |

---

## 2. 版本号：三处必须完全一致

| 位置 | 字段 | 作用 |
|---|---|---|
| `pyproject.toml` | `[project].version` | 本机版本；「检查更新」用它和远端比对 |
| `version.json` | `version` | 发版信息/更新要点；应用内「检查更新」改读 GitHub **正式 Release**（非 draft、非 prerelease），不直接读本文件 |
| `pb_web.py` | `FALLBACK_VERSION` | 读不到 `pyproject.toml` 时的兜底版本 |

规则：

- 三处写成同一个语义化版本号（如 `0.1.6`），不要带 `v` 前缀。
- **检查更新只认正式 Release**：读 `GET /repos/{owner}/{repo}/releases`，跳过 `draft` 与 `prerelease`，按版本号取最大的正式 tag（`v1.2.3` → 版本 `1.2.3`），要点取 Release 正文；**不再读 main 分支的 `version.json` / `pyproject.toml`**。
  - 只推 main / 只改 `version.json` / 只打 tag 而不建正式 Release：用户「检查更新」不会提示更新。
  - 预发布版请标成 Release 的 prerelease（或 tag 带 `-beta` 等后缀），这样不会被推送；正式版请建非 draft、非 prerelease 的 Release。
  - **beta 用户升级**：本机是 `x.y.z-beta`、远端出现同数字正式版 `x.y.z` 时会提示可升级到正式版。
- 版本比较按数字段进行（`1.0.10 > 1.0.9`）；预发布版本（beta/rc 等）不会作为更新提示给正式用户。
- 「立即更新」会把**最新正式 Release 的 tag** fetch 下来 `merge --ff-only`，不会合并 main 上的 beta 代码；本地不干净或当前代码不是该 tag 的直系旧版时拒绝并提示。
- 版本号不要在 README 正文里写死；现有下载链接指向 `releases/latest`，不需要改。

发版前自检（PowerShell 5）：

```powershell
$v1 = (Select-String -Path pyproject.toml -Pattern '^version\s*=\s*"([^"]+)"').Matches[0].Groups[1].Value
$v2 = (Get-Content version.json -Raw | ConvertFrom-Json).version
$v3 = (Select-String -Path pb_web.py -Pattern 'FALLBACK_VERSION\s*=\s*"([^"]+)"').Matches[0].Groups[1].Value
"pyproject=$v1  version.json=$v2  fallback=$v3"
if ($v1 -ne $v2 -or $v1 -ne $v3) { Write-Error "版本号不一致，禁止发版" }
```

---

## 3. `version.json`：应用内更新提示的唯一数据源

结构：

```json
{
  "version": "0.1.6",
  "notes": [
    "一句话说明本版最重要的变化。",
    "第二点，面向用户，不写内部代号。",
    "第三点，修复类问题可以合并成一条。"
  ],
  "url": "https://github.com/Slayer0122/patchbay/releases"
}
```

约束与行为：

- `notes` 建议 3～6 条，每条不超过 200 字；后端最多展示 12 条，超出截断。
- `url` 只接受 `http://` / `https://`，其他协议会被丢弃。
- `notes` 只在「需要更新」时显示；已是最新时不展示。
- 远端没有 `version.json` 或解析失败时，会回退读远端 `pyproject.toml` 的版本号（没有更新要点）。
- 检查顺序：raw.githubusercontent 的 `version.json` → jsDelivr 的 `version.json` → raw 的 `pyproject.toml` → jsDelivr 的 `pyproject.toml`，每个地址超时 4 秒。
- `version.json` **必须推到 `main`**；只放在本地或只打 tag 不会生效。
- 如果仓库名/用户名变了，必须同步改 `pb_web.py` 里的 `REPO_SLUG`（检查更新读 Releases 用），以及 `version.json` 的 `url`、README 的 Release 链接、`.github/FUNDING.yml`。

发版顺序建议：先改好并推送版本号，再打 tag、建 **正式 Release**（填好更新要点正文）、传 zip。只有正式 Release 才会被「检查更新」看到；顺序反过来（先建了 Release 但 zip 未上传完）用户会被提前提示更新。

---

## 4. 附带脚本同步表（重点）

| 文件 | 什么时候必须一起改 | 具体同步点 / 注意 |
|---|---|---|
| `setup.ps1` | Python 目标版本、依赖、默认端口、启动方式变化 | `$version = "3.12.10"`（官方安装包版本）；winget 包名 `Python.Python.3.12`；查找列表里的 `Python312/311/310`；最低版本判断 `3.10`；`Test-Dependencies` 的 import 列表；`$port = 8765`；启动与桌面快捷方式逻辑（**均走 `Patchbay.cmd` 以注入 `PB_FORK=1`**） |
| `setup.cmd` | 一般不动 | 只在 `setup.ps1` 改名或改参数时同步 |
| `requirements.txt` | 增删任何 Python 依赖 | 必须与 `pyproject.toml` 的 `[project].dependencies` 保持一致；`setup.ps1` 用这份文件安装 |
| `Patchbay.cmd` | Python 主版本变化、`PB_FORK` 默认值变化 | 硬编码 `%LOCALAPPDATA%\Programs\Python\Python312\pythonw.exe`；`PB_FORK=1` |
| `pb-start.cmd` | 默认端口、`PB_FORK`、启动入口变化 | `PORT=8765`；`PB_FORK=1`；用浏览器打开而非桌面壳 |
| `start-workbuddy.cmd` | WorkBuddy CDP 端口变化 | `PORT=9223` 必须与 `config.py` 的 `WORKBUDDY_CDP_PORT` 默认值一致 |
| `config.example.json` | `config.py` 新增 / 改名配置键 | 示例覆盖常用可调项：桌面端路径、`runtime_dir`、`ui_port`、三个 CDP 端口、`leader_label`；新增可配置键时补进示例 |
| `app.py` | 窗口标题、单实例名、托盘菜单、启动依赖变化 | 普通版本迭代一般不需要改；单实例互斥名 `PatchbayDesktopSingleInstance` 改动会影响双开判断 |
| `web/index.html` | 帮助 FAQ、顶栏按钮、快捷操作变化 | 帮助 FAQ 与 `docs/MANUAL.md` 保持一致；顶栏新增按钮后，README 功能表与说明书要补上 |
| `docs/sponsors.json` + `docs/SPONSORS.md` | 赞助名单变化（不随版本） | 两处是同一份数据，应用内「赞助」面板读 JSON，文档页读 Markdown，必须同时改 |
| `README.md` | 功能、安装步骤、目录结构、文档索引变化 | 不写死版本号；目录结构里新增根文件（如 `version.json`）时补一行 |
| `docs/MANUAL.md` | 用户操作流程变化 | 安装、启动、检查更新、分叉合并等章节随功能同步 |
| `.github/FUNDING.yml` | 赞助入口变化 | 与赞助页、README 赞助段保持一致 |

### 启动器一致性（v1.0.0 已统一）

分叉 / 合并由环境变量 `PB_FORK=1` 控制，默认开启（`PB_FORK=0` 显式关闭）：

- `Patchbay.cmd`、`pb-start.cmd` 都显式注入 `PB_FORK=1`。
- `setup.ps1` 的启动与桌面快捷方式**统一走 `Patchbay.cmd`**（v1.0.0 修正）：快捷方式 TargetPath 指向 `Patchbay.cmd`，安装后启动也经它注入环境变量；只有 `Patchbay.cmd` 缺失时才回退直启 `pythonw app.py`（此时分叉不可用，属兜底路径）。
- 因此双击桌面快捷方式、`Patchbay.cmd`、`setup.cmd` 三条入口行为一致，不再需要 Release 说明里写"请用 Patchbay.cmd 启动"。

---

## 5. 端口与 Python 版本对照

| 配置 | 默认值 | 必须同步的位置 |
|---|---|---|
| UI 端口 | `8765` | `patchbay/config.py` 的 `UI_PORT`、`setup.ps1` 的 `$port`、`pb-start.cmd` 的 `PORT`、README / MANUAL |
| 豆包桌面端 CDP | `9224` | `config.py` 的 `DOUBAO_CDP_PORT`、README 工作原理图 |
| WorkBuddy CDP | `9223` | `config.py` 的 `WORKBUDDY_CDP_PORT`、`start-workbuddy.cmd` 的 `PORT`、README |
| Edge CDP | `9222` | `config.py` 的 `EDGE_CDP_PORT` |
| Python 目标版本 | `3.12`（最低 3.10） | `setup.ps1`（安装包 / winget / 探测列表 / 最低版本）、`Patchbay.cmd` 的 `Python312` 路径、README、`pyproject.toml` 的 `requires-python` 与 classifiers |

只改 `config.py` 的默认端口，而没改启动脚本，用户会出现「服务起了但脚本连不上 / 打开了错误端口」。

---

## 6. 依赖同步三处

新增或删除依赖时，三个地方一起改：

1. `pyproject.toml` → `[project].dependencies`
2. `requirements.txt` → `setup.ps1` 实际安装的就是这份
3. `setup.ps1` → `Test-Dependencies` 里的 import 列表

注意包名和导入名不同：

| 包名 | import 名 |
|---|---|
| `Pillow` | `PIL` |
| `pywebview` | `webview` |
| `pythonnet` | `clr` |
| `playwright` | `playwright` |

如果新增了 `patchbay/` 下的子包，还要同步 `pyproject.toml` 的 `[tool.setuptools] packages`。依赖没同步的典型症状：`setup.cmd` 显示「依赖已就绪」，启动却报 `ModuleNotFoundError`。

---

## 7. 发版前验证清单

- [ ] 三处版本号一致（第 2 节脚本通过）
- [ ] `version.json` 的 `notes` 是本版真实变化，面向用户，没有内部代号
- [ ] 依赖三处同步；新配置键已进 `config.example.json`
- [ ] `python -m py_compile pb_web.py app.py` 通过
- [ ] 启动后「检查更新」可用：已最新 → 显示版本；需更新 → 当前版本 / 箭头 / 最新版本 / 灰字要点（须有一个正式 Release；beta/草稿不应被提示）
- [ ] 检查中点「关闭」：请求立即中断，服务端收到 `/api/update/cancel`
- [ ] 分叉 / 合并、双发、删除会话、帮助、赞助、窄窗布局回归一遍
- [ ] `python pb.py check`（两个客户端在线时）均可用
- [ ] 用 `Patchbay.cmd`、`pb-start.cmd`、桌面快捷方式各启动一次，确认三条入口都带 `PB_FORK=1`（`/api/state` 有 `runs` 字段）
- [ ] 解压 zip 到全新目录，双击 `setup.cmd` 能跑通

### 本地模拟「需要更新」弹窗

1. 确认远端已有一个正式（非 draft、非 prerelease）Release，例如 `v1.0.3`。
2. 临时把本机 `pyproject.toml` 的 `version` 改成低于它的值，例如 `0.0.1`；`FALLBACK_VERSION` 不用改。
3. 直接点「检查更新」（本机版本是请求时读取的，不需要重启），应显示需更新、箭头、最新版本与灰字要点（来自该 Release 正文）。
4. 再验证：把本机版本改成 `1.0.4-beta`，不应提示可升级到 `1.0.3`；远端若只有 prerelease Release 应提示无正式版/检查失败，而不是「有新版本」。
5. 验证完把 `pyproject.toml` 改回真实版本，再点一次应显示「已是最新版本」。
6. 确认没有把临时版本号提交。

---

## 8. 打包与 Release

推荐用 `git archive` 打包，只包含已跟踪文件，天然排除本地数据和密钥：

```powershell
# 先提交并推送，确保 version.json 已入库
git archive --format=zip --prefix=patchbay-v0.1.6/ -o dist/patchbay-v0.1.6.zip HEAD
```

zip 必须包含：

- `app.py`、`pb_web.py`、`pb.py`、`patchbay/`、`web/`
- `setup.cmd`、`setup.ps1`、`Patchbay.cmd`、`pb-start.cmd`、`start-workbuddy.cmd`
- `requirements.txt`、`config.example.json`、`pyproject.toml`、`version.json`
- `README.md`、`LICENSE`、`NOTICE`（文档按需）

zip 绝不能包含：

- `.runtime/`（含登录 Cookie、组长 token、浏览器 profile）
- `runs/`、`memory/`（真实对话与记忆）
- `.screenshots/`、`tools/`、`dist/`、`patchbay.local.json`、`*.log`、`__pycache__/`、`.git/`

发布步骤：

1. 提交并推送 `main`（确认 `version.json` 已推送）
2. 打标签：`git tag -a v0.1.6 -m "v0.1.6"`，推送标签
3. 创建 GitHub Release，上传 `patchbay-v0.1.6.zip`
4. Release 正文直接复用 `version.json` 的 `notes`，保证应用内和网页一致

注意：`dist/` 已被 `.gitignore` 忽略，zip 只作为本地发布资产，不要提交。

---

## 9. 常见漏项

| 漏项 | 后果 |
|---|---|
| 只改 `pyproject.toml`，没改 `version.json` | 检查更新仍读旧远端版本，不提示更新 |
| 只改 `version.json`，没改 `pyproject.toml` | 用户装完新版仍提示更新 |
| `FALLBACK_VERSION` 没跟上 | 读不到 `pyproject.toml` 的发行方式会误判版本 |
| `version.json` 没推到 `main` | 回退读远端 `pyproject.toml`，没有更新要点 |
| `notes` 单条超 200 字或超过 12 条 | 被截断，用户看到的要点不完整 |
| 仓库 / 用户改名 | `REPO_SLUG` 仍指向旧地址，检查更新全部失败 |
| 只推 main 或只打 tag，没建正式 Release | 检查更新看不到新版本 |
| 新增依赖只改 `pyproject.toml` | `setup.cmd` 装不上，或显示依赖就绪但启动报错 |
| 改了 `config.py` 默认端口，没改启动脚本 | 服务与脚本端口不一致 |
| `setup.ps1` 启动路径没同步 `PB_FORK` | 通过快捷方式启动时分叉 / 合并不可用 |
| zip 打进了本地数据或 `patchbay.local.json` | 泄露 Cookie、token、本机路径 |
| 先发 Release 后推 `version.json` | 已发布版本在应用内检查不到 |
