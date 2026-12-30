"""CLI entrypoint for launching or managing LAI chat platform connectors (`./lai.sh connect feishu`)."""

from __future__ import annotations

import argparse
import os
import sys

import config  # noqa: F401 - triggers `.env` loading
from connectors.manager import (
    create_connector,
    get_connector_status,
    list_connectors,
    start_connector_daemon,
    stop_connector_daemon,
    tail_connector_logs,
)
from core.i18n import set_lang


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        prog="lai connect",
        description="Connect LAI to an external chat platform (e.g. Feishu WebSocket).",
    )
    available = [spec.name for spec in list_connectors()]
    parser.add_argument(
        "platform",
        choices=available,
        help="Target chat platform to connect",
    )
    parser.add_argument(
        "action",
        nargs="?",
        default="serve",
        choices=["serve", "start", "stop", "status", "logs"],
        help="Action: serve (foreground, default), start (background daemon), stop, status, logs",
    )
    parser.add_argument("-s", "--session", default=os.getenv("LAI_SESSION", "lai"), help="Shared runtime/daemon session name")
    parser.add_argument("--remote-dir", default="/content/lai", help="Remote runtime scripts directory (for SSH backends)")
    parser.add_argument("--no-think", action="store_true", help="Disable thinking mode for chat replies")
    parser.add_argument("--lang", default=os.getenv("LAI_LANG", "zh"), help="UI language (en or zh)")
    return parser


def main(argv: list[str] | None = None) -> int:
    parser = build_parser()
    args = parser.parse_args(argv)
    try:
        set_lang(args.lang)
    except ValueError:
        set_lang("zh")

    if args.action == "start":
        res = start_connector_daemon(
            args.platform,
            session_name=args.session,
            remote_dir=args.remote_dir,
            lang=args.lang,
            think=not args.no_think,
        )
        st = res.get("status")
        if st in ("started", "already_running"):
            print(f"[{args.platform}] {st} (pid={res.get('pid')}, log={res.get('log_file')})")
            return 0
        print(f"[lai connect] {res.get('error', st)}", file=sys.stderr)
        return 1

    if args.action == "stop":
        res = stop_connector_daemon(args.platform, session_name=args.session)
        print(f"[{args.platform}] {res.get('status')}")
        return 0

    if args.action == "status":
        st = get_connector_status(args.platform, session_name=args.session)
        state = f"running (pid={st['pid']})" if st["running"] else "stopped"
        cred = "configured" if st["configured"] else "not configured"
        print(f"[{args.platform}] {state} · credentials: {cred} · log: {st['log_file']}")
        return 0

    if args.action == "logs":
        text = tail_connector_logs(args.platform, lines=40, session_name=args.session)
        print(text or f"[{args.platform}] No logs yet.")
        return 0

    try:
        conn = create_connector(
            args.platform,
            session_name=args.session,
            remote_dir=args.remote_dir,
            think=not args.no_think,
        )
        conn.run_forever()
    except KeyboardInterrupt:
        print(f"\n[{args.platform}] Stopped.", flush=True)
        return 0
    except Exception as exc:
        print(f"[lai connect] Error: {exc}", file=sys.stderr)
        return 1
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
