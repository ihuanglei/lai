"""Local daemon slash command (`/daemon`) and status summary helpers."""

from __future__ import annotations

from typing import TYPE_CHECKING

from core.backends import resolve_model_target
from core.events import ErrorEvent, InfoEvent, PanelEvent, WarningEvent
from core.i18n import get_lang, t
from core.pipe_daemon import (
    daemon_rpc,
    ensure_pipe_daemon,
    ping_daemon,
    read_daemon_info,
    read_desired_services,
    stop_pipe_daemon,
)
from core.protocols import UIAdapter
from core.session import ChatSession

if TYPE_CHECKING:
    from core.commands import CommandRegistry


def format_service_badge(name: str, running: bool) -> str:
    return f"● {name}" if running else f"○ {name}"


def format_daemon_status_lines(session_name: str, *, uses_daemon: bool) -> list[str]:
    """Return localized status lines for `lai-daemon` and its managed services."""
    info = read_daemon_info(session_name)
    pong = ping_daemon(info, connect_remote=False, timeout=1.5) if info else None
    header_lines: list[str] = []
    if info and pong and pong.get("type") == "pong":
        if uses_daemon:
            ssh_state = t("cmd.status.ssh_on") if pong.get("alive") else t("cmd.status.ssh_off")
            header_lines.append(
                t(
                    "cmd.status.pipe_running",
                    pid=info["pid"],
                    port=info["port"],
                    ssh=ssh_state,
                )
            )
        svc_resp = daemon_rpc(session_name, {"cmd": "svc_list"}, auto_start=False, timeout=1.5)
        if svc_resp and svc_resp.get("type") == "services":
            svc_parts: list[str] = []
            for svc in svc_resp.get("services") or []:
                sname = str(svc.get("name", ""))
                if sname == "pipe":
                    continue
                svc_parts.append(format_service_badge(sname, bool(svc.get("running"))))
            if svc_parts:
                header_lines.append(t("cmd.status.services_line", services="  ".join(svc_parts)))
    elif uses_daemon:
        header_lines.append(t("cmd.status.pipe_stopped"))
    return header_lines


def register_daemon_commands(registry: CommandRegistry) -> None:
    """Explicitly register `/daemon` onto `registry`."""
    from core.commands import _readonly_subcommands, _static_subcommands

    @registry.register(
        "/daemon",
        "cmd.desc.daemon",
        completer=_static_subcommands(
            [
                ("restart", "Restart local lai-daemon (keeps Colab GPU running)"),
                ("status", "Show lai-daemon PID and managed services"),
                ("stop", "Stop local lai-daemon without releasing Colab GPU"),
            ]
        ),
        allow_while_busy=_readonly_subcommands("", "status"),
    )
    def cmd_daemon(session: ChatSession, ui: UIAdapter, arg: str) -> None:
        action = (arg.strip().split()[0].lower()) if arg.strip() else "status"

        if action == "status":
            info = read_daemon_info(session.session)
            pong = ping_daemon(info, connect_remote=False, timeout=1.5) if info else None
            if not info or not pong or pong.get("type") != "pong":
                ui.on_event(InfoEvent(t("cmd.status.pipe_stopped")))
                return
            ssh_state = t("cmd.status.ssh_on") if pong.get("alive") else t("cmd.status.ssh_off")
            lines = [
                t("cmd.status.pipe_running", pid=info["pid"], port=info["port"], ssh=ssh_state)
            ]
            svc_resp = daemon_rpc(session.session, {"cmd": "svc_list"}, auto_start=False, timeout=1.5)
            if svc_resp and svc_resp.get("type") == "services":
                for svc in svc_resp.get("services") or []:
                    sname = str(svc.get("name", ""))
                    if sname == "pipe":
                        continue
                    lines.append(f"  {format_service_badge(sname, bool(svc.get('running')))}")
            ui.on_event(
                PanelEvent(title=t("cmd.daemon.panel_title"), body="\n".join(lines), transient=True)
            )
            return

        if action == "stop":
            session.close()
            stopped = stop_pipe_daemon(session.session)
            if stopped:
                ui.on_event(InfoEvent(t("cmd.daemon.stopped")))
            else:
                ui.on_event(InfoEvent(t("cmd.daemon.not_running")))
            return

        if action == "restart":
            resolved = resolve_model_target(session.active_model_profile)
            uses_daemon = bool(resolved and resolved[0].uses_local_daemon)

            running_connectors: list[str] = list(read_desired_services(session.session).keys())
            svc_resp = daemon_rpc(session.session, {"cmd": "svc_list"}, auto_start=False, timeout=1.5)
            if svc_resp and svc_resp.get("type") == "services":
                for svc in svc_resp.get("services") or []:
                    sname = str(svc.get("name", ""))
                    if (
                        sname.startswith("connector:")
                        and svc.get("running")
                        and sname not in running_connectors
                    ):
                        running_connectors.append(sname)

            def _do_restart() -> tuple[list[str], list[tuple[str, str]]]:
                if uses_daemon:
                    session.close()
                stop_pipe_daemon(session.session)
                ensure_pipe_daemon(
                    session.session,
                    session.remote_dir,
                    connect_remote=uses_daemon,
                    timeout=25.0,
                )
                if uses_daemon:
                    session.get_pipe().connect(timeout=25.0)
                restored: list[str] = []
                failed: list[tuple[str, str]] = []
                for cname in running_connectors:
                    resp = daemon_rpc(
                        session.session,
                        {
                            "cmd": "svc_start",
                            "name": cname,
                            "options": {
                                "session_name": session.session,
                                "remote_dir": session.remote_dir,
                                "lang": get_lang(),
                                "think": session.think,
                            },
                        },
                        remote_dir=session.remote_dir,
                        auto_start=False,
                        timeout=8.0,
                    )
                    if resp and resp.get("status") in ("started", "already_running"):
                        restored.append(cname)
                    else:
                        err = str(resp.get("error") if resp else "no response")
                        failed.append((cname, err))
                return restored, failed

            try:
                restored, failed = ui.run_with_progress(t("cmd.daemon.restarting"), _do_restart)
            except Exception as exc:
                ui.on_event(ErrorEvent(t("cmd.daemon.restart_failed", err=str(exc))))
                return

            info = read_daemon_info(session.session)
            pid = info.get("pid", "-") if info else "-"
            extra = f" ({', '.join(restored)})" if restored else ""
            ui.on_event(InfoEvent(t("cmd.daemon.restarted", pid=pid, extra=extra)))
            for cname, err in failed:
                ui.on_event(WarningEvent(t("cmd.daemon.restore_failed", name=cname, err=err)))
            return

        ui.on_event(WarningEvent(t("cmd.daemon.usage")))
