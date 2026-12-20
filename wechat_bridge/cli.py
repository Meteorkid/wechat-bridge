"""CLI entrypoint for wechat-bridge."""
from __future__ import annotations

import argparse
import json
import os
from pathlib import Path
import sys
import urllib.error
import urllib.request

from .adapters.registry import build_adapters
from .config import DEFAULT_CONFIG_PATH, load_config, render_sample_config
from .ilink.media import prune_media
from .ilink.protocol import BASE_URL, urlopen_no_redirect
from .ilink.service import ILinkService


def _build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(prog="wechat-bridge", description="Unified WeChat iLink 3.0 bridge")
    parser.add_argument("--config", help="Path to TOML config file")
    parser.add_argument("--data-dir", help="Instance data directory (isolates multiple bots)")
    sub = parser.add_subparsers(dest="command", required=True)

    p_init = sub.add_parser("init-config", help="Write a sample config.toml")
    p_init.add_argument("--out", help=f"Target path (default: {DEFAULT_CONFIG_PATH})")
    p_init.add_argument("--force", action="store_true", help="Overwrite existing config")

    sub.add_parser("preflight", help="Check Python, cryptography, network, dirs, and adapters")
    sub.add_parser("qrcode", help="Fetch a WeChat ClawBot login QR code")

    p_login = sub.add_parser("login", help="Wait for QR scan confirmation and auto-bind owner")
    p_login.add_argument("qrcode", help="QR code ID from `qrcode`")
    p_login.add_argument("--wait", type=int, default=300, help="Wait timeout in seconds")

    p_bind = sub.add_parser("bind", help="Fallback first-sender binding window")
    p_bind.add_argument("seconds", type=int, nargs="?", default=600)
    p_bind.add_argument("--allow-first-sender", action="store_true")

    sub.add_parser("doctor", help="Offline status summary")
    p_health = sub.add_parser("health", help="Health check (exit 0 ok / 1 warn / 2 bad)")
    p_health.add_argument("--offline", action="store_true")

    sub.add_parser("dead-letters", help="List explicitly rejected sends")
    sub.add_parser("uncertain", help="List uncertain sends awaiting manual check")
    sub.add_parser("deferred", help="List deferred sends awaiting context_token refresh")

    p_prune = sub.add_parser("prune-media", help="Delete expired or over-cap media files")
    p_prune.add_argument("--dry-run", action="store_true")

    sub.add_parser("run", help="Run the long-poll bridge daemon")
    return parser


def _cmd_preflight(cfg, service: ILinkService, adapters: dict) -> int:
    checks: list[tuple[str, bool, str]] = []
    checks.append(("python", sys.version_info >= (3, 10), ".".join(map(str, sys.version_info[:3]))))
    try:
        import cryptography  # noqa: F401

        checks.append(("cryptography", True, "importable"))
    except ImportError:
        checks.append(("cryptography", False, "not installed"))
    try:
        urlopen_no_redirect(urllib.request.Request(BASE_URL, method="GET"), timeout=8)
        checks.append(("network", True, "ilinkai reachable"))
    except urllib.error.HTTPError:
        checks.append(("network", True, "ilinkai reachable (HTTP status)"))
    except Exception as exc:
        checks.append(("network", False, f"unreachable: {type(exc).__name__}"))
    for label, path in (
        ("data_dir", service.store.data_dir),
        ("media_dir", service.store.media_dir),
        ("state_dir", service.store.state_dir),
    ):
        ok = path.is_dir() and os.access(path, os.W_OK)
        checks.append((label, ok, str(path)))
    for name, adapter in adapters.items():
        ok, detail = adapter.health()
        checks.append((f"adapter:{name}", ok, detail))
    failed = [name for name, ok, _ in checks if not ok]
    for name, ok, detail in checks:
        print(f"PREFLIGHT {name}: {'PASS' if ok else 'FAIL'} ({detail})")
    if failed:
        print(f"PREFLIGHT_FAILED: {', '.join(failed)}")
        return 1
    print("PREFLIGHT_OK")
    return 0


def main(argv: list[str] | None = None) -> int:
    parser = _build_parser()
    args = parser.parse_args(argv)

    if args.command == "init-config":
        target = Path(args.out).expanduser() if args.out else DEFAULT_CONFIG_PATH
        if target.exists() and not args.force:
            print(f"config already exists: {target} (use --force to overwrite)", file=sys.stderr)
            return 2
        target.parent.mkdir(parents=True, exist_ok=True)
        target.write_text(render_sample_config(data_dir=Path(args.data_dir) if args.data_dir else None), encoding="utf-8")
        print(f"WROTE:{target}")
        return 0

    cfg = load_config(config_path=args.config, data_dir=args.data_dir)
    service = ILinkService(cfg)

    if args.command == "preflight":
        return _cmd_preflight(cfg, service, build_adapters(cfg))

    if args.command == "qrcode":
        qr = service.fetch_qrcode()
        if qr.get("image_path"):
            print(f"QR_IMAGE:{qr['image_path']}")
        if qr.get("image_url"):
            print(f"QR_URL:{qr['image_url']}")
        print(f"QR_CODE:{qr['qrcode']}")
        return 0

    if args.command == "login":
        def _pin() -> str:
            print("VERIFY_CODE_REQUIRED: type code shown in WeChat and press Enter", flush=True)
            return sys.stdin.readline().strip()

        def _event(kind: str, data: dict) -> None:
            if kind == "owner_auto_bound":
                print("OWNER_AUTO_BOUND:from ilink_user_id", flush=True)
            elif kind == "qr_refreshed":
                print(f"QR_CODE:{data['qrcode']}", flush=True)
            elif kind == "scan_status":
                print(f"SCAN_STATUS:{data['status']}", flush=True)

        ok, msg = service.login_poll(args.qrcode, wait_secs=args.wait, pin_provider=_pin, on_event=_event)
        print(msg)
        return 0 if ok else 1

    if args.command == "bind":
        if not args.allow_first_sender and not service.store.load_owner_ids():
            print("BIND_REQUIRES_FLAG: pass --allow-first-sender only when owner is present")
            return 2
        ok, msg = service.bind_first_sender(wait_secs=args.seconds)
        print(msg)
        return 0 if ok else 1

    if args.command in ("doctor", "health"):
        code, lines = service.health(offline=(args.command == "doctor" or args.offline))
        print(f"data_dir: {cfg.data_dir}")
        print(f"adapters: {', '.join(cfg.enabled_adapters)} (default: {cfg.default_adapter})")
        for line in lines:
            print(line)
        return 0 if (args.command == "doctor" and code == 0) else code

    if args.command in ("dead-letters", "uncertain", "deferred"):
        status = {"dead-letters": "dead_letter", "uncertain": "uncertain", "deferred": "deferred_context"}[
            args.command
        ]
        rows = service.ledger.list_send_state(status)
        print(f"{status.upper()}_COUNT:{len(rows)}")
        for row in rows:
            print(json.dumps(row, ensure_ascii=False))
        return 0

    if args.command == "prune-media":
        count, nbytes = prune_media(
            service.store.media_dir,
            max_age_days=cfg.media_ttl_days,
            max_total_bytes=cfg.media_max_total_bytes,
            dry_run=args.dry_run,
        )
        print(f"PRUNE_{'DRY_RUN' if args.dry_run else 'OK'}: files={count} bytes={nbytes}")
        return 0

    if args.command == "run":
        from .daemon import BridgeDaemon

        adapters = build_adapters(cfg)
        daemon = BridgeDaemon(cfg, service, adapters)
        return daemon.run_forever()

    parser.print_help()
    return 2


if __name__ == "__main__":
    sys.exit(main())
