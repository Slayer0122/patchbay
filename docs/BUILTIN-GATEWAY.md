# 内置反代网关（可选，默认关闭）

> 2026-12-16 · 供前端/使用者了解；实现见 `patchbay/gateway.py` 与 `patchbay/gateway_core/`

## 是什么

Patchbay 内置了一份反代网关内核（开源 [cty1735/wb-proxy](https://github.com/cty1735/wb-proxy)，MIT），
把 WorkBuddy、Qoder、Trae 的账号登录态（及免费源）转成 OpenAI 兼容接口，并自带一个 Web 管理面板。
它**默认关闭**；打开后随 Patchbay 一起启动，关闭/退出 Patchbay 时一起停止。

- 内核源码在 `patchbay/gateway_core/`（**未修改行为**；来源与许可见该目录的 `LICENSE`/`THIRD_PARTY_NOTICES.md`）。
- 生命周期与配置适配在 `patchbay/gateway.py`，以子进程方式运行（`python wb_proxy.py`，只监听 `127.0.0.1`）。
- 开关、默认端口 `8788`、数据目录 `.runtime/gateway/`（账号凭据、用量、日志等运行数据都在这里，**不入仓库**）。

## 开关

`patchbay.local.json` 的 `gateway` 子对象（或 `PB_GATEWAY_*` 环境变量）控制：

```json
{
  "gateway": { "enabled": false, "port": 8788, "data_dir": ".runtime/gateway" }
}
```

- `enabled` 缺省为 **false**：不拉起网关、不发任何请求、行为与未内置时一致。
- 为 **true** 时：Patchbay 启动过程中先拉起网关（等待 `/health` 就绪），再启动上游模型探测。
- 关闭后（或 Patchbay 退出、被强杀、崩溃）：只停掉自己拉起的那个网关子进程；
  **不结束**用户手动启动的外部网关实例。若端口上已有健康的外部网关，直接复用、不重复拉起。
- 运行期可切换（`POST /api/gateway/toggle`），切换会写回本地配置的 `gateway.enabled`（下次启动沿用）。
- 只绑 `127.0.0.1`，不启用 LAN/公网模式；账号授权/登录在网关自带的 Web 面板里操作。

## 与内置 harness 的关系

- `builtin` 的 `openai` driver 在网关启用、且未显式配置其他 `builtin.base_url` 时，
  自动使用内置网关地址 `http://127.0.0.1:<port>/v1`；若用户显式配了外部 `base_url`，仍用外部配置。
- 网关的 `/v1/models` 提供模型清单（本次实测在空账号池下已有 33 个条目，含 `route/*` 路由模型与
  WorkBuddy/Qoder/Trae 的模型名）；在「更多 → 配置 → 第三方模型」里点「获取可用模型」即可从上游读取并勾选
  加入内置 harness 的模型清单，主界面顶部两槽各自从这份清单里选当前模型。
- 网关面板默认密码 `admin`（内核默认）。内置使用时建议用户在面板里改密码；Patchbay 不代改。

## 给前端的后端支撑（接口/字段）

- `GET /api/state` → `gateway` 对象：
  `enabled / running / owned / kind(disabled|embedded|external|stopped|failed) / port / url / panel_url / pid / started_at / accounts / accounts_ready / providers / error / log`
- `GET /api/gateway`：同上快照。
- `POST /api/gateway/toggle`：`{"enabled": true|false}`（不带则取反；仅本机 UI 可调）。
  返回 `{"ok": true, "gateway": {...}}`；启动失败返回 502 和错误信息。
- `gateway_core` 自带 Web 管理面板（`panel_url`），前端可在设置里给一个「打开网关面板」入口（新标签页）。

## 说明与风险

- 该内核依赖第三方订阅接口/客户端登录态，不是官方 API；严格按上游服务条款使用，风控/封禁风险自担。
- 内核的账号登录、签到、积分等由它自带面板负责；Patchbay 不代管、不自动登录。
- 默认关闭的原因之一：未启用时不得对用户机器产生任何额外进程或网络行为。

## 能力边界：工具集（M1 / M2 已实现，默认关闭）

> 更新（2026-12-17）：工具集 **M1 / M2 与网页工具已实现，默认关闭**；在 `patchbay.local.json` 的 `tools` 子对象里设
> `"enabled": true` 后，内置模型（`openai` driver）可以调用本地只读工具 `read` / `glob` / `grep`、
> 网页工具 `web_fetch` / `web_search`，以及需要用户审批的 `write` / `edit` / `shell`。未开启时行为与纯文本版本完全一致。
> MCP（M3）与 Skills（M4）尚未实现。

- 网关仍是模型反向代理，只转发模型请求/响应，不提供也不执行工具；工具的定义、审批与执行都在 Patchbay 本地完成。
- 工具循环只在 `openai` 驱动的槽位生效（CDP 槽位由桌面客户端自带工具负责）；`quiet` 的复盘/互评回合不启用。
- 写、改、执行类工具默认走 `approval: "ask"`：模型发起调用后界面出现审批条，用户点「允许」才执行，拒绝或超时则不执行并把结果回给模型。
  可改成 `"auto"`（自动放行）或 `"deny"`（一律拒绝）。
- 工具只能访问 `tools.workspace` 配置的目录（默认仓库根）；越界路径、符号链接逃逸、UNC 路径都会被拒绝。
- 工具调用轨迹记在最终回答那一轮的 `extra.tool_trace` 里（界面显示为几行小字）；中间的工具消息不写入上下文真源（ctx）。
- `web_fetch` 抓取公开网页正文；`web_search` 联网搜索（在「更多 → 配置 → 网页搜索」里选择搜索服务并设置密钥环境变量，
  未配置时返回可读提示）；两者自动放行，返回内容按不可信外部数据处理。MCP、Skills 同样留待后续。
