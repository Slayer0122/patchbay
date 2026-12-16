# Third-Party Notices — 内置反代网关内核

`patchbay/gateway_core/` 内的 `wb_*.py`、`dashboard.html`、`pricing/pricing.json`、
`docs/notices.md` 与 `LICENSE` 来自开源项目 **cty1735/wb-proxy**：

- 项目地址：https://github.com/cty1735/wb-proxy （镜像 https://gitee.com/cty1735/wb-proxy）
- 许可：MIT License（完整文本见同目录 `LICENSE`）
- 取用版本：main 分支 2026-11-25（内核 `wb_proxy.py` 的 `server_version = "wb-proxy/1.7.16"`；
  其上游基座为 workbuddy2api-hub v1.7.16）
- 取用范围：反代内核运行时所需的 `wb_*.py`、Web 面板 `dashboard.html`、定价数据 `pricing/pricing.json`、
  更新通知正文 `docs/notices.md` 与 `LICENSE`；**未**包含其 `python/` 便携运行时、`tests/`、
  安装脚本与 README（仅作为许可证与来源留存）。

Patchbay 对内核**未做行为修改**，只新增 `patchbay/gateway.py` 负责可选的启停生命周期与配置适配。
第三方项目与 Patchbay 无隶属或背书关系；其通过第三方订阅接口实现反代的方式可能受相应服务条款约束，
使用风险由使用者自行承担。上游接口变化可能导致功能失效。

## MIT License（原文）

```
MIT License

Copyright (c) 2026

Permission is hereby granted, free of charge, to any person obtaining a copy
of this software and associated documentation files (the "Software"), to deal
in the Software without restriction, including without limitation the rights
to use, copy, modify, merge, publish, distribute, sublicense, and/or sell
copies of the Software, and to permit persons to whom the Software is
furnished to do so, subject to the following conditions:

The above copyright notice and this permission notice shall be included in all
copies or substantial portions of the Software.

THE SOFTWARE IS PROVIDED "AS IS", WITHOUT WARRANTY OF ANY KIND, EXPRESS OR
IMPLIED, INCLUDING BUT NOT LIMITED TO THE WARRANTIES OF MERCHANTABILITY, FITNESS
FOR A PARTICULAR PURPOSE AND NONINFRINGEMENT. IN NO EVENT SHALL THE AUTHORS OR
COPYRIGHT HOLDERS BE LIABLE FOR ANY CLAIM, DAMAGES OR OTHER LIABILITY, WHETHER
IN AN ACTION OF CONTRACT, TORT OR OTHERWISE, ARISING FROM, OUT OF OR IN
CONNECTION WITH THE SOFTWARE OR THE USE OR OTHER DEALINGS IN THE SOFTWARE.
```
