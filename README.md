# wechat-bridge

安全优先的微信 iLink/ClawBot 3.0 统一桥接：单机器人通过 `/use` 在 **Codex** 与 **Antigravity** 间切换，并支持按 `--data-dir` 实例隔离多开（适合多微信号部署），方便后续通过 `AgentAdapter` 扩展 WorkBuddy 等 Agent。

## 快速开始

```bash
uv venv --python 3.12 .venv
uv pip install --python .venv/bin/python -e .

.venv/bin/wechat-bridge init-config
.venv/bin/wechat-bridge preflight
.venv/bin/wechat-bridge qrcode          # 微信扫码
.venv/bin/wechat-bridge login <QR_CODE>
.venv/bin/wechat-bridge doctor
.venv/bin/wechat-bridge run
```

多微信号多开时，只需为每个账号指定独立 `--data-dir` 与配置文件：

```bash
.venv/bin/wechat-bridge --data-dir ~/.local/share/wechat-bridge/bot-codex --config codex.toml run
.venv/bin/wechat-bridge --data-dir ~/.local/share/wechat-bridge/bot-agy   --config agy.toml run
```

## 微信端指令

- `/use codex` / `/use agy` — 切换后端
- `/cd <目录>` — 切换工作目录（受 `allowed_roots` 白名单限制）
- `/mode ro` / `/mode rw` — 切换只读 / 可写沙箱模式（默认 `ro`）
- `/new` — 重置当前后端会话
- `/stop` — 中断当前正在执行的任务
- `/status` — 查看当前后端、目录、模式、运行状态与待补发消息
- `/help` — 查看帮助

其他以 `/` 开头的指令（如 `/compact`、`/plan`）会直接透传给当前 Agent。

## 安全默认

- 主人白名单默认拒绝；仅允许 HTTPS `*.weixin.qq.com` 出站且禁重定向；无自更新与遥测。
- 默认 `ro` 沙箱，不启用 `--dangerously-bypass-approvals-and-sandbox` 或 `--dangerously-skip-permissions`。
- `Antigravity` 依赖官方 `agy` CLI（本机若未安装，执行 `curl -fsSL https://antigravity.google/cli/install.sh | bash` 并先登录一次）。

## 测试

```bash
.venv/bin/python -m unittest discover -s tests -v
```

## 许可与致谢

MIT License，见 [LICENSE](LICENSE) 与 [NOTICE.md](NOTICE.md)。
