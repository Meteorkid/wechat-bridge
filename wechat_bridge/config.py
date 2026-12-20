"""Instance-scoped configuration loading (TOML + env + CLI overrides)."""
from __future__ import annotations

from dataclasses import dataclass, field
import os
from pathlib import Path
from typing import Any

try:
    import tomllib
except ImportError:  # Python 3.10 fallback
    import tomli as tomllib  # type: ignore[no-redef]

DEFAULT_DATA_DIR = Path.home() / ".local" / "share" / "wechat-bridge" / "default"
DEFAULT_CONFIG_PATH = Path.home() / ".config" / "wechat-bridge" / "config.toml"

ADAPTER_ALIASES = {
    "codex": "codex",
    "agy": "antigravity",
    "antigravity": "antigravity",
}

MODE_ALIASES = {
    "ro": "ro",
    "read-only": "ro",
    "readonly": "ro",
    "rw": "rw",
    "write": "rw",
    "workspace-write": "rw",
}


def normalize_adapter_name(name: str) -> str | None:
    return ADAPTER_ALIASES.get((name or "").strip().lower())


def normalize_mode(mode: str) -> str | None:
    return MODE_ALIASES.get((mode or "").strip().lower())


@dataclass(frozen=True)
class BridgeConfig:
    """All paths are scoped per instance so multiple accounts can run in parallel."""

    data_dir: Path
    state_dir: Path
    default_adapter: str = "codex"
    enabled_adapters: tuple[str, ...] = ("codex", "antigravity")
    allowed_roots: tuple[Path, ...] = field(default_factory=tuple)
    default_cwd: Path = field(default_factory=Path.cwd)
    default_mode: str = "ro"
    debounce_secs: float = 1.5
    typing_interval_secs: float = 25.0
    agent_timeout_secs: int = 900
    token_stale_window_secs: int = 3600
    context_token_warn_secs: int = int(4.5 * 3600)
    media_max_bytes: int = 100 * 1024 * 1024
    media_ttl_days: int = 30
    media_max_total_bytes: int = 500 * 1024 * 1024
    quote_cache_ttl_days: int = 30
    quote_cache_cap: int = 10000
    send_state_ttl_days: int = 30
    send_state_cap: int = 1000
    send_audit_cap: int = 1000
    send_ledger_ttl_secs: int = 86400
    delivery_echo_timeout_secs: int = 120
    delivery_pending_cap: int = 200
    seen_cap: int = 500
    # Adapter-specific settings
    codex_bin: str = "codex"
    codex_model: str = ""
    agy_bin: str = "agy"
    agy_model: str = ""
    agy_idle_secs: int = 600


def _expand_path(raw: str | Path) -> Path:
    return Path(os.path.expanduser(str(raw))).resolve()


def _clamp_int(val: Any, default: int, lo: int, hi: int) -> int:
    try:
        return max(lo, min(hi, int(val)))
    except (TypeError, ValueError):
        return default


def _clamp_float(val: Any, default: float, lo: float, hi: float) -> float:
    try:
        return max(lo, min(hi, float(val)))
    except (TypeError, ValueError):
        return default


def _load_toml(path: Path) -> dict[str, Any]:
    with path.open("rb") as f:
        data = tomllib.load(f)
    return data if isinstance(data, dict) else {}


def load_config(
    config_path: str | Path | None = None,
    data_dir: str | Path | None = None,
) -> BridgeConfig:
    """Resolve config with precedence: CLI arg > env var > TOML file > defaults."""
    raw: dict[str, Any] = {}
    chosen_cfg: Path | None = None
    if config_path:
        chosen_cfg = _expand_path(config_path)
        if not chosen_cfg.is_file():
            raise FileNotFoundError(f"config file not found: {chosen_cfg}")
    elif os.environ.get("WECHAT_BRIDGE_CONFIG"):
        chosen_cfg = _expand_path(os.environ["WECHAT_BRIDGE_CONFIG"])
        if not chosen_cfg.is_file():
            raise FileNotFoundError(f"config file not found: {chosen_cfg}")
    elif DEFAULT_CONFIG_PATH.is_file():
        chosen_cfg = DEFAULT_CONFIG_PATH
    if chosen_cfg:
        raw = _load_toml(chosen_cfg)

    bridge_sec = raw.get("bridge") if isinstance(raw.get("bridge"), dict) else {}
    media_sec = raw.get("media") if isinstance(raw.get("media"), dict) else {}
    codex_sec = raw.get("codex") if isinstance(raw.get("codex"), dict) else {}
    agy_sec = raw.get("antigravity") if isinstance(raw.get("antigravity"), dict) else {}

    eff_data_dir = _expand_path(
        data_dir
        or os.environ.get("WECHAT_BRIDGE_DATA_DIR")
        or bridge_sec.get("data_dir")
        or DEFAULT_DATA_DIR
    )
    eff_state_dir = _expand_path(
        os.environ.get("WECHAT_BRIDGE_STATE_DIR")
        or bridge_sec.get("state_dir")
        or (eff_data_dir / "state")
    )

    raw_enabled = bridge_sec.get("enabled_adapters") or ["codex", "antigravity"]
    enabled: list[str] = []
    for item in raw_enabled:
        norm = normalize_adapter_name(str(item))
        if norm and norm not in enabled:
            enabled.append(norm)
    if not enabled:
        raise ValueError("enabled_adapters must contain at least one supported adapter")

    default_adapter_raw = (
        os.environ.get("WECHAT_BRIDGE_DEFAULT_ADAPTER")
        or bridge_sec.get("default_adapter")
        or enabled[0]
    )
    default_adapter = normalize_adapter_name(str(default_adapter_raw))
    if not default_adapter or default_adapter not in enabled:
        default_adapter = enabled[0]

    default_mode_raw = (
        os.environ.get("WECHAT_BRIDGE_DEFAULT_MODE")
        or bridge_sec.get("default_mode")
        or "ro"
    )
    default_mode = normalize_mode(str(default_mode_raw)) or "ro"

    raw_roots = bridge_sec.get("allowed_roots")
    if isinstance(raw_roots, list) and raw_roots:
        allowed_roots = tuple(_expand_path(r) for r in raw_roots)
    else:
        allowed_roots = (Path.cwd().resolve(),)

    raw_cwd = bridge_sec.get("default_cwd")
    default_cwd = _expand_path(raw_cwd) if raw_cwd else allowed_roots[0]
    if not any(default_cwd == r or default_cwd.is_relative_to(r) for r in allowed_roots):
        default_cwd = allowed_roots[0]

    return BridgeConfig(
        data_dir=eff_data_dir,
        state_dir=eff_state_dir,
        default_adapter=default_adapter,
        enabled_adapters=tuple(enabled),
        allowed_roots=allowed_roots,
        default_cwd=default_cwd,
        default_mode=default_mode,
        debounce_secs=_clamp_float(bridge_sec.get("debounce_secs"), 1.5, 0.0, 10.0),
        typing_interval_secs=_clamp_float(bridge_sec.get("typing_interval_secs"), 25.0, 5.0, 55.0),
        agent_timeout_secs=_clamp_int(bridge_sec.get("agent_timeout_secs"), 900, 30, 7200),
        media_max_bytes=_clamp_int(media_sec.get("max_mb"), 100, 1, 1024) * 1024 * 1024,
        media_ttl_days=_clamp_int(media_sec.get("ttl_days"), 30, 0, 3650),
        media_max_total_bytes=_clamp_int(media_sec.get("max_total_mb"), 500, 1, 102400) * 1024 * 1024,
        quote_cache_ttl_days=_clamp_int(bridge_sec.get("quote_cache_ttl_days"), 30, 0, 365),
        quote_cache_cap=_clamp_int(bridge_sec.get("quote_cache_cap"), 10000, 0, 100000),
        send_state_ttl_days=_clamp_int(bridge_sec.get("send_state_ttl_days"), 30, 1, 365),
        codex_bin=str(os.environ.get("CODEX_BIN") or codex_sec.get("bin") or "codex"),
        codex_model=str(os.environ.get("CODEX_MODEL") or codex_sec.get("model") or ""),
        agy_bin=str(os.environ.get("AGY_BIN") or agy_sec.get("bin") or "agy"),
        agy_model=str(os.environ.get("AGY_MODEL") or agy_sec.get("model") or ""),
        agy_idle_secs=_clamp_int(agy_sec.get("idle_secs"), 600, 30, 86400),
    )


def render_sample_config(data_dir: Path | None = None, root: Path | None = None) -> str:
    dd = str(data_dir or DEFAULT_DATA_DIR)
    rt = str(root or (Path.home() / "github"))
    return f'''# wechat-bridge 示例配置（支持多个独立实例：为每个微信号指定不同 data_dir）

[bridge]
data_dir = "{dd}"
default_adapter = "codex"
enabled_adapters = ["codex", "antigravity"]
# /cd 仅允许切换到以下目录或其子目录
allowed_roots = ["{rt}"]
default_cwd = "{rt}"
# 默认权限保守：ro（只读沙箱），可用 /mode rw 切换到可写沙箱
default_mode = "ro"
debounce_secs = 1.5
agent_timeout_secs = 900

[codex]
bin = "codex"
model = ""

[antigravity]
bin = "agy"
model = ""
idle_secs = 600

[media]
max_mb = 100
ttl_days = 30
max_total_mb = 500
'''
