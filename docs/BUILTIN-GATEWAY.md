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
  WorkBuddy/Qoder/Trae 的模型名）；前端/设置里可把它作为 `builtin.model` 的候选来源。
- 网关面板默认密码 `admin`（内核默认）。内置使用时建议用户在面板里改密码；Patchbay 不代改。

## 给前端的后端支撑（接口/字段）

- `GET /api/state` → `gateway` 对象：
  `enabled / running / owned / kind(disabled|embedded|external|stopped|failed) / port / url / panel_url / pid / started_at / accounts / accounts_ready / providers / error / log`
- `GET /api/gateway`：同上快照。
- `POST /api/gateway/toggle`：`{"enabled": true|false}`（不带则取反；仅本机老板可调）。
  返回 `{"ok": true, "gateway": {...}}`；启动失败返回 502 和错误信息。
- `gateway_core` 自带 Web 管理面板（`panel_url`），前端可在设置里给一个「打开网关面板」入口（新标签页）。

## 说明与风险

- 该内核依赖第三方订阅接口/客户端登录态，不是官方 API；严格按上游服务条款使用，风控/封禁风险自担。
- 内核的账号登录、签到、积分等由它自带面板负责；Patchbay 不代管、不自动登录。
- 默认关闭的原因之一：未启用时不得对用户机器产生任何额外进程或网络行为。

## 能力边界：当前版本不能调用工具

> 状态标注（2026-12-17）：**当前网关版本只支持纯文本对话，不能调用任何工具**。
> read / write、网页搜索、PPT 等工具或技能在当前版本都不可用；工具集（MCP / Skills）留待后续版本增强，
> 初版设计见 [TOOLSET-DESIGN.md](TOOLSET-DESIGN.md)。

- 网关是模型反向代理，只转发模型请求/响应，不提供、也不执行工具。
- 当前内置 harness 的 `openai` driver 请求只带 `model` / `messages` / `stream`，不发送 `tools`；
  响应只收集正文，不解析、不执行 `tool_calls`。
- 因此“模型会说可以读文件/写文件”只是文本能力，Patchbay 不会真的执行任何文件或搜索操作。
- 网关 `/v1/models` 里的 `tool_calls: true` 只表示该模型具备工具调用能力，不代表 Patchbay 已接入工具。
