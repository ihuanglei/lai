"""Colab-specific slash command (`/colab`) registered onto the shared command registry."""

from __future__ import annotations

from typing import TYPE_CHECKING

from core.backends import resolve_model_target
from core.backends.colab import probe_colab_session, run_colab_launcher, stop_colab_session
from core.events import ErrorEvent, InfoEvent, ModelChangedEvent, WarningEvent
from core.i18n import t
from core.pipe_daemon import stop_pipe_daemon
from core.protocols import UIAdapter
from core.session import ChatSession

if TYPE_CHECKING:
    from core.commands import CommandRegistry


def _run_colab_action(session: ChatSession, ui: UIAdapter, action: str, arg: str) -> None:
    resolved = resolve_model_target(session.active_model_profile)
    if resolved is not None and resolved[0].uses_local_daemon:
        session.close()
    stop_pipe_daemon(session.session)

    ok, gpu_label, err_msg = run_colab_launcher(
        session.session,
        session.remote_dir,
        action,
        arg,
        on_info=lambda msg: ui.on_event(InfoEvent(msg)),
        progress_runner=ui.run_with_progress,
    )
    if not ok:
        ui.on_event(ErrorEvent(err_msg))
        return

    try:
        session.switch_model(
            "colab",
            persist_default=True,
            connect_runner=ui.run_with_progress,
        )
        ui.on_event(ModelChangedEvent(model_id=session.active_model_profile))
    except Exception as exc:
        ui.on_event(ErrorEvent(str(exc)))
        return
    done_text = (
        t("cmd.sync.done", session=session.session, gpu=gpu_label)
        if action == "sync"
        else t("cmd.start.done", session=session.session, gpu=gpu_label)
    )
    ui.on_event(InfoEvent(done_text))


def _colab_completer(completed: list[str], prefix: str) -> list[tuple[str, str]]:
    if not completed:
        return [
            ("start", "Start Colab GPU runtime and connect"),
            ("sync", "Sync scripts and resume Ollama model init"),
            ("stop", "Release Colab runtime and stop billing"),
        ]
    if len(completed) == 1 and completed[0].lower() in ("start", "sync"):
        return [
            ("L4", "L4 24GB (Qwen3.5-35B)"),
            ("T4", "T4 16GB (Qwen3-8B)"),
        ]
    return []


def _colab_start(registry: CommandRegistry, session: ChatSession, ui: UIAdapter, gpu_arg: str) -> None:
    state = ui.run_with_progress(
        t("cmd.start.checking", session=session.session),
        lambda: probe_colab_session(session.session, session.remote_dir),
    )
    if state == "ready":
        ui.on_event(InfoEvent(t("cmd.start.already_running", session=session.session)))
        try:
            session.switch_model(
                "colab",
                persist_default=True,
                connect_runner=ui.run_with_progress,
            )
            ui.on_event(ModelChangedEvent(model_id=session.active_model_profile))
        except Exception as exc:
            ui.on_event(ErrorEvent(str(exc)))
            return
        registry.dispatch(session, ui, "/status")
        return
    if state == "exists_unready":
        ui.on_event(WarningEvent(t("cmd.start.exists_unready", session=session.session)))
        return
    if state == "timeout":
        ui.on_event(WarningEvent(t("cmd.start.probe_timeout", session=session.session)))
        return
    _run_colab_action(session, ui, "start", gpu_arg)


def _colab_stop(session: ChatSession, ui: UIAdapter) -> None:
    yes_label = t("cmd.stop.confirm_yes")
    no_label = t("cmd.stop.confirm_no")
    ans = ui.ask_user(
        t("cmd.stop.confirm_question", session=session.session),
        [yes_label, no_label],
    )
    if ans.get("selected") != yes_label:
        ui.on_event(InfoEvent(t("cmd.stop.cancelled")))
        return

    resolved = resolve_model_target(session.active_model_profile)
    if resolved is not None and resolved[0].uses_local_daemon:
        session.close()
    stop_pipe_daemon(session.session)

    ok, err_msg = stop_colab_session(session.session, progress_runner=ui.run_with_progress)
    if not ok:
        ui.on_event(ErrorEvent(err_msg))
        return
    ui.on_event(ModelChangedEvent(model_id=session.active_model_profile))
    ui.on_event(InfoEvent(t("cmd.stop.done", session=session.session)))


def register_colab_commands(registry: CommandRegistry) -> None:
    """Explicitly register `/colab` onto `registry`."""

    @registry.register("/colab", "cmd.desc.colab", takes_arg=True, completer=_colab_completer)
    def cmd_colab(session: ChatSession, ui: UIAdapter, arg: str) -> None:
        parts = arg.strip().split(None, 1)
        action = parts[0].lower() if parts else ""
        rest = parts[1].strip() if len(parts) > 1 else ""

        if action == "start":
            _colab_start(registry, session, ui, rest)
            return
        if action == "sync":
            _run_colab_action(session, ui, "sync", rest)
            return
        if action == "stop":
            _colab_stop(session, ui)
            return
        ui.on_event(WarningEvent(t("cmd.colab.usage")))
