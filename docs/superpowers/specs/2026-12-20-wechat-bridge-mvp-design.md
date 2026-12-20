# wechat-bridge MVP 设计规范

> 日期：2026-12-20
> 状态：已确认（MVP 单机器人 `/use` 切换 + 实例隔离 `data_dir` 多开）

## 1. 目标与边界

- 用单个个人微信 ClawBot 会话（腾讯 iLink 3.0 协议）同时控制 **Codex** 和 **Antigravity**，并通过 `/use` 在同一会话内切换后端。
- 所有状态、凭证、锁文件、会话映射、待补发队列、下载媒体均按实例收敛到独立 `data_dir`，因此多个微信号可分别指定不同 `--data-dir` 并行多开，互不干扰。
- 核心层仅依赖薄接口 `AgentAdapter`，为后续接入 WorkBuddy、Claude Code 或通用 ACP Agent 预留扩展点。
- **不在 MVP 范围**：Web 管理后台、群聊、语音发送（iLink 通道会静默丢弃）、跨终端审批按钮 UI、自更新与遥测。

## 2. 架构与模块边界

```text
wechat_bridge/
├── config.py              # BridgeConfig（TOML + 环境变量 + CLI --data-dir）
├── ilink/
│   ├── protocol.py        # 域名白名单、禁重定向、协议 3.0 头、返回码与分段校验
│   ├── store.py           # _open_private / _file_lock / 实例级 JSON 存储
│   ├── media.py           # AES-ECB 加解密、扩展名清洗、上下行限额与清理
│   ├── ledger.py          # fail-closed 幂等账本、send_state、审计与 echo 追踪
│   └── service.py         # ILinkService：扫码登录、两段式 poll/commit、发送、健康检查
├── adapters/
│   ├── base.py            # AgentRequest / AgentEvent / AgentResult / AgentAdapter
│   ├── codex.py           # codex exec --json & exec resume（支持 -i / -s / cwd）
│   ├── antigravity.py     # agy --input-format/--output-format stream-json 常驻进程
│   └── registry.py        # 按名称构建已启用适配器
├── router.py              # /help /status /use /cd /mode /new /stop 与 sessions.json
├── daemon.py              # 纯 Python 长轮询主循环、防抖合并、typing 心跳、ret=-2 补推
└── cli.py                 # argparse CLI（preflight/qrcode/login/bind/doctor/health/run）
```

## 3. 核心数据流与错误处理

1. **单实例互斥**：`daemon.py` 对 `<state_dir>/ilink-driver.lock` 持有排他 `fcntl.flock`（非阻塞失败即退出码 2）。
2. **两段式入站**：`poll()` 拉取消息并落盘到 `ilink-pending.json` 后，先将 `commit` 块写入 `ilink-commit-pending.json`，再调用 `commit()`（先写 `seen_ids`，后推进 `cursor`）；失败时下轮开头先补交再轮询。
3. **连发合并与命令分流**：
   - `/stop` 与 `/status` 立即响应，不被正在执行的 Agent 任务阻塞。
   - 普通消息在 `debounce_secs`（默认 1.5s）窗口内按用户合并文本与媒体路径，以首条 `message_id` 作为幂等键前缀。
   - 仅拦截本桥定义的 7 个指令（`/help` `/status` `/use` `/cd` `/mode` `/new` `/stop`），其他 `/` 开头消息透传给当前 Agent（如 `/compact`、`/plan`）。
4. **双后端适配器差异**：
   - `CodexAdapter`：新会话走 `codex exec --json --skip-git-repo-check -C <cwd> -s <mode>`；续聊走 `codex exec resume --json --skip-git-repo-check`（**不传 `-C`/`-s`**，通过子进程 `cwd` 与 `-c sandbox_mode=...` 传参）；图片通过 `-i` 原生传入；忽略非致命的 `item.completed(type="error")` 配置告警，以 `phase="final_answer"` 或 `-o` 文件作为最终回复兜底。
   - `AntigravityAdapter`：按 `(user_id, cwd, mode)` 维护常驻 `agy --input-format stream-json --output-format stream-json` 子进程（支持空闲回收、崩溃后凭 `conversation_id` 自动重拉、取消时终止进程组）；因输入仅支持 `text` block，媒体以本地 `media_path` 写入 prompt。
5. **发送与补发**：
   - 回复按 1800 字边界分段，使用 `<batch_key>-1`、`<batch_key>-2` 幂等键，统一走 `from_stdin=True`（不误拒 `---`、`--` 开头正文）。
   - `ret=-2`（`context_token` 失效）时写入 `<state_dir>/deferred_replies.json`，等待主人下次发消息刷新 `context_token` 后自动补发。
   - `uncertain` 暂停自动重试；`dead_letter` 记录待排查；媒体上传失败仅报 `MEDIA_UPLOAD_ERROR`，不误标 `uncertain`。

## 4. 安全边界

- 主人白名单默认拒绝；扫码登录返回 `ilink_user_id` 自动绑定，仅显式 `--allow-first-sender` 允许首次发信人兜底。
- 运行时出站请求仅限 HTTPS `*.weixin.qq.com`，禁自动跟随 30x 重定向；无自更新与遥测。
- `/cd` 必须经 `Path.resolve()` 校验位于 `allowed_roots` 内。
- 权限默认保守：`codex` 默认 `read-only`（`/mode rw` 切 `workspace-write` + `--approve-for-me`）；`agy` 默认 `--sandbox` 且不传 `--dangerously-skip-permissions`（`/mode rw` 切 `accept-edits`）。
- 数据目录 `0700`，凭证、媒体、二维码、审计日志均通过 `open(..., 0o600)` + `fchmod` 原子创建。

## 5. 验证策略

- 单元测试覆盖：`ilink/`（白名单、扩展名清洗、账本/状态机 fail-closed、分段、锁）、`router`（命令与 `allowed_roots`）、`CodexAdapter` / `AntigravityAdapter`（mock 子进程 JSONL/NDJSON、续聊、取消、崩溃恢复）、`daemon`（防抖、`/stop`、`ret=-2` 补推、退出清理）。
- 实测验证：本机直接对已安装的 `codex-cli 0.177.3` 跑一次只读冒烟；`agy` CLI 安装与真实微信扫码联调留待用户配合。
