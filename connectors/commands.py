"""Slash command registration for `/connect` (kept outside `core/` to preserve one-way layering)."""

from __future__ import annotations

from connectors import manager as conn_mgr
from core.commands import CommandRegistry, commands
from core.events import ErrorEvent, InfoEvent, PanelEvent, WarningEvent
from core.i18n import get_lang, t
from core.protocols import UIAdapter
from core.session import ChatSession

_REGISTERED_REGISTRIES: set[int] = set()


def _complete_connect(tokens: list[str], prefix: str) -> list[tuple[str, str]]:
    if not tokens:
        items: list[tuple[str, str]] = [("status", "Show all connector statuses")]
        for spec in conn_mgr.list_connectors():
            items.append((f"{spec.name} ", f"{spec.title} — {spec.description}"))
        return items
    if len(tokens) == 1 and conn_mgr.get_connector_spec(tokens[0]) is not None:
        return [
            ("start", "Start background connector daemon"),
            ("config", "Configure credentials (.secrets.json)"),
            ("status", "Show connector status and PID"),
            ("logs", "Show recent connector logs"),
            ("send ", "Send a test message via this connector"),
            ("stop", "Stop background connector daemon"),
        ]
    return []


def _connect_allow_while_busy(arg: str) -> bool:
    tokens = arg.strip().lower().split()
    if not tokens or tokens[0] == "status":
        return True
    return len(tokens) >= 2 and tokens[1] in ("status", "logs")


def register_connector_commands(registry: CommandRegistry = commands) -> None:
    """Explicitly and idempotently register `/connect` onto `registry`."""
    reg_id = id(registry)
    if reg_id in _REGISTERED_REGISTRIES:
        return
    _REGISTERED_REGISTRIES.add(reg_id)
    registry.register(
        "/connect",
        "cmd.desc.connect",
        completer=_complete_connect,
        allow_while_busy=_connect_allow_while_busy,
    )(cmd_connect)


def cmd_connect(session: ChatSession, ui: UIAdapter, arg: str) -> None:
    tokens = arg.strip().split()
    all_specs = conn_mgr.list_connectors()
    avail = ", ".join(s.name for s in all_specs)

    if not tokens or tokens[0].lower() == "status":
        lines: list[str] = []
        for spec in all_specs:
            st = conn_mgr.get_connector_status(spec.name, session_name=session.session)
            run_label = (
                t("cmd.connect.state_running", pid=st["pid"])
                if st["running"]
                else t("cmd.connect.state_stopped")
            )
            cred_label = (
                t("cmd.connect.cred_ready")
                if st["configured"]
                else t("cmd.connect.cred_missing")
            )
            lines.append(f"• {spec.title} (`{spec.name}`) — {run_label} · {cred_label}")
        lines.append("")
        lines.append(t("cmd.connect.usage", platforms=avail))
        ui.on_event(PanelEvent(title=t("cmd.connect.panel_title"), body="\n".join(lines), transient=True))
        return

    platform = tokens[0].lower()
    action = tokens[1].lower() if len(tokens) > 1 else "start"
    rest_text = arg.strip().split(None, 2)[2].strip() if len(tokens) > 2 else ""
    spec = conn_mgr.get_connector_spec(platform)
    if spec is None:
        ui.on_event(WarningEvent(t("cmd.connect.unknown", platform=platform, platforms=avail)))
        return

    if action == "status":
        st = conn_mgr.get_connector_status(spec.name, session_name=session.session)
        run_label = (
            t("cmd.connect.state_running", pid=st["pid"])
            if st["running"]
            else t("cmd.connect.state_stopped")
        )
        cred_label = (
            t("cmd.connect.cred_ready")
            if st["configured"]
            else t("cmd.connect.cred_missing")
        )
        ui.on_event(
            InfoEvent(
                t(
                    "cmd.connect.single_status",
                    title=spec.title,
                    state=run_label,
                    cred=cred_label,
                    log=st["log_file"],
                )
            )
        )
        return

    if action == "stop":
        res = conn_mgr.stop_connector_daemon(spec.name, session_name=session.session)
        if res.get("status") in ("stopped", "stopping"):
            ui.on_event(InfoEvent(t("cmd.connect.stopped", title=spec.title, pid=res.get("pid"))))
        else:
            ui.on_event(InfoEvent(t("cmd.connect.not_running", title=spec.title)))
        return

    if action == "logs":
        body = conn_mgr.tail_connector_logs(spec.name, lines=30, session_name=session.session)
        if not body:
            ui.on_event(InfoEvent(t("cmd.connect.no_logs", title=spec.title)))
            return
        ui.on_event(
            PanelEvent(
                title=t("cmd.connect.logs_title", title=spec.title),
                body=body,
                markdown=False,
                transient=True,
            )
        )
        return

    if action == "config":
        values = ui.prompt_form(
            title=t("cmd.connect.form_title", title=spec.title),
            fields=conn_mgr.build_form_fields(spec.name),
        )
        if not values:
            ui.on_event(InfoEvent(t("cmd.connect.config_cancelled")))
            return
        conn_mgr.save_connector_config(spec.name, values)
        ui.on_event(InfoEvent(t("cmd.connect.config_saved", title=spec.title)))
        return

    if action == "send":
        if not rest_text:
            ui.on_event(WarningEvent(t("cmd.connect.send_usage", platform=spec.name)))
            return
        try:
            res = ui.run_with_progress(
                t("cmd.connect.sending", title=spec.title),
                lambda: conn_mgr.send_message(spec.name, rest_text),
            )
            ui.on_event(
                InfoEvent(
                    t("cmd.connect.sent", title=spec.title, target=res.get("target", ""))
                )
            )
        except Exception as exc:
            ui.on_event(ErrorEvent(t("cmd.connect.send_failed", title=spec.title, err=str(exc))))
        return

    if action != "start":
        ui.on_event(WarningEvent(t("cmd.connect.usage", platforms=avail)))
        return

    if not conn_mgr.is_connector_configured(spec.name):
        values = ui.prompt_form(
            title=t("cmd.connect.form_title", title=spec.title),
            fields=conn_mgr.build_form_fields(spec.name),
        )
        if not values:
            ui.on_event(InfoEvent(t("cmd.connect.config_cancelled")))
            return
        conn_mgr.save_connector_config(spec.name, values)
        ui.on_event(InfoEvent(t("cmd.connect.config_saved", title=spec.title)))

    res = ui.run_with_progress(
        t("cmd.connect.starting", title=spec.title),
        lambda: conn_mgr.start_connector_daemon(
            spec.name,
            session_name=session.session,
            remote_dir=session.remote_dir,
            lang=get_lang(),
            think=session.think,
        ),
    )
    st = res.get("status")
    if st == "started":
        ui.on_event(
            InfoEvent(
                t(
                    "cmd.connect.started",
                    title=spec.title,
                    pid=res.get("pid"),
                    log=res.get("log_file"),
                )
            )
        )
    elif st == "already_running":
        ui.on_event(
            InfoEvent(
                t(
                    "cmd.connect.already_running",
                    title=spec.title,
                    pid=res.get("pid"),
                )
            )
        )
    else:
        ui.on_event(ErrorEvent(t("cmd.connect.failed", title=spec.title, err=res.get("error", st))))
