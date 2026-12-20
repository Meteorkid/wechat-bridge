# AGENTS.md

## Overview
Unified WeChat iLink/ClawBot 3.0 bridge connecting personal WeChat to multiple coding agents (`codex`, `antigravity`, extensible via `AgentAdapter`). All runtime state is strictly isolated per `data_dir` so one bot can switch backends via `/use`, or multiple WeChat accounts can run parallel instances with separate `--data-dir`.

## Setup & Commands
- Create venv & install: `uv venv --python 3.12 .venv && uv pip install --python .venv/bin/python -e ".[dev]"`
- Run tests: `.venv/bin/python -m unittest discover -s tests -v`
- CLI entry: `.venv/bin/wechat-bridge [--config PATH] [--data-dir PATH] <preflight|qrcode|login|bind|doctor|health|run|init-config>`

## Architecture
- `wechat_bridge/config.py` — `BridgeConfig` loaded from TOML + env + CLI `--data-dir`.
- `wechat_bridge/ilink/` — instance-scoped iLink 3.0 client (`protocol.py`, `store.py`, `media.py`, `ledger.py`, `service.py`). No module-global data paths.
- `wechat_bridge/adapters/` — `AgentAdapter` ABC (`base.py`), `CodexAdapter` (`codex.py`), `AntigravityAdapter` (`antigravity.py`), factory (`registry.py`).
- `wechat_bridge/router.py` — per-user session state (`sessions.json`) and slash commands (`/help`, `/status`, `/use`, `/cd`, `/mode`, `/new`, `/stop`). Other `/` commands pass through to the active agent.
- `wechat_bridge/daemon.py` — pure Python long-poll loop, `fcntl` driver lock, debounce merge, typing keepalive, deferred `ret=-2` replies.
- `wechat_bridge/cli.py` — `argparse` command dispatch.

## Guardrails
- Outbound HTTP in `ilink/` is strictly limited to HTTPS `*.weixin.qq.com` with redirects disabled.
- Never default to `--dangerously-bypass-approvals-and-sandbox` or `--dangerously-skip-permissions`.
- Keep `data_dir` at `0700` and credentials/media/audit files created via `open_private(..., 0o600)`.
- `/cd` must resolve inside `allowed_roots`.
- `codex exec resume` does not accept `-C` or `-s`; pass `cwd=` and `-c sandbox_mode=...`.
- `agy --input-format stream-json` only accepts `text` content blocks; pass media files as paths in prompt text.
- Never commit tokens, `session.json`, `data/`, `.venv/`, or `.DS_Store`.
