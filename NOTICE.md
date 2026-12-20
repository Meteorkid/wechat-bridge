# NOTICE / 来源与致谢

本项目为 MIT 许可的社区实现。

- **iLink 协议层来源**：`wechat_bridge/ilink/` 重构自 [`Meteorkid/muse-wechat-bridge`](https://github.com/Meteorkid/muse-wechat-bridge)（MIT），其核心底座源于 `gfydfhcf/wechat-ilink-muse-bridge`（MIT，Copyright (c) 2026 gfydfhcf）。本仓库在 `LICENSE` 中保留了上游版权声明。
- **协议参考**：腾讯 `Tencent/openclaw-weixin` 的 iLink 协议文档（3.0 世代），用于校准二维码登录、请求头、`channel_version` / `bot_agent` 与登录状态机。未复制其代码。
- **部署经验与无自更新思路**：延续自 `muse-wechat-bridge` 的 `NOTICE.md` 所列致谢（`samirlindskog538-web/muse-wechat-ilink-skill` MIT、`Afeng-ovo/muse-vx-ilink` 思路参考）。
- **新增部分**：实例隔离配置、纯 Python 常驻 daemon、会话路由与 `AgentAdapter`（`CodexAdapter`、`AntigravityAdapter`）为本仓库独立实现。

商标与服务归其各自权利人所有。本项目不是腾讯、OpenAI 或 Google 官方客户端。
