# 实测记录

> 2026-11-17，在本机（Windows / Edge）实跑，不是推测。

## 环境

| 项 | 实际值 |
|---|---|
| 浏览器 | 无 Chrome；日常用 Edge；自动化用独立 profile `<仓库>\.runtime\edge-profile` |
| 启动命令 | `msedge --remote-debugging-port=9222 --user-data-dir=<仓库>\.runtime\edge-profile --no-first-run --disable-sync` |
| 连接方式 | `playwright connect_over_cdp("http://127.0.0.1:9222")` |
| Python / playwright | 3.13.18 / 1.65.2 |
| 关键限制 | Edge 当前正在运行时，不能复用同一个 user-data-dir，必须另起一个 profile |

## 豆包 web（已跑通）

| 项 | 实测 |
|---|---|
| 登录 | 手机号 / 抖音 / 飞书扫码；登录后 URL 带 `?from_login=1`，页面上无「登录」按钮 |
| 登录态持久 | 存在 profile 里，重启浏览器后仍在 |
| 输入框 | `div.tiptap.ProseMirror`（contenteditable），placeholder「发消息或按住空格说话...」 |
| 发送 | **回车无效**。必须点击输入框右侧约 36×36、无 aria-label 的按钮 |
| 回复 | 可拿到，实测两轮「只回复两个字：收到」均返回「收到」 |
| 免费额度 | 页面上有「免费」标记 |

### 两个坑

1. **回车不发送。** 回车后输入框文字仍在，页面不进入生成态。必须点按钮。这意味着每个 harness 的提交方式都得单独摸，不存在通用操作。
2. **整页 `document.body.innerText` 取不到会话内容。** 轮询 70 秒全程 717 字，但 `main` 容器里明明有完整对话。检测必须锚定会话容器，不能整页取。
   → 这不是模型慢，是检测口径错了。之前观察到的「stable 33 轮」是假静止。

## DeepSeek web

跳转 `/sign_in`，手机验证码或微信扫码。未登录。

## WorkBuddy

腾讯桌面智能体工作台，未发现 headless / CLI 入口。只能窗口级：截图 + 焦点 + 剪贴板。

## Trae

有 `traecli exec` 非交互模式（官方文档），可走 CLI，不是 GUI 路线。

## ChatGPT

网页版有 Cloudflare 人机校验，DOM 自动化大概率会被拦。未实测。

## 落到架构上的结论

- 适配器不能抽象成一套通用的「点输入框、按回车」。提交动作必须由每个适配器自己实现。
- 「已完成」的判定必须绑定具体容器 + 具体标志，不能靠整页文本长度。
- 登录是一次性人工介入，之后靠 profile 持久化解决。
