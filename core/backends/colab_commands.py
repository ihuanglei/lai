"""Colab-specific slash command (`/colab`) registered onto the shared command registry."""

from __future__ import annotations

import shlex
from typing import TYPE_CHECKING, Any

from core.backends import resolve_model_target
from core.backends.colab import (
    get_colab_models_file,
    list_colab_model_presets,
    load_custom_colab_models,
    probe_colab_session,
    remove_custom_colab_model,
    run_colab_launcher,
    save_custom_colab_model,
    stop_colab_session,
)
from core.events import ErrorEvent, InfoEvent, ModelChangedEvent, PanelEvent, WarningEvent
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
            ("start ", "Start Colab GPU runtime and connect"),
            ("sync ", "Sync scripts and pull/switch Ollama model"),
            ("stop", "Release Colab runtime and stop billing"),
            ("models", "List built-in and custom Colab models"),
            ("add", "Add a custom Colab model preset"),
            ("rm ", "Remove a custom Colab model preset"),
        ]
    action = completed[0].lower()
    if len(completed) == 1:
        if action in ("start", "sync"):
            return [
                ("L4 ", "L4 24GB (large & small weights)"),
                ("T4 ", "T4 16GB (small weights)"),
            ]
        if action == "rm":
            return [(p.alias, p.label) for p in load_custom_colab_models()]
    if len(completed) == 2 and action in ("start", "sync"):
        return [(p.alias, p.label) for p in list_colab_model_presets(completed[1])]
    return []


def _colab_models(ui: UIAdapter) -> None:
    custom_keys = {p.alias.lower() for p in load_custom_colab_models()}
    presets = list_colab_model_presets()
    lines: list[str] = []
    for p in presets:
        tag = t("cmd.colab.models.tag_custom") if p.alias.lower() in custom_keys else t("cmd.colab.models.tag_builtin")
        gpus_str = "/".join(p.gpus)
        lines.append(f"• {p.alias}  [{gpus_str} · ctx {p.default_ctx}]  {tag}")
        lines.append(f"  {p.model}")
    lines.append("")
    lines.append(t("cmd.colab.models.footer", path=get_colab_models_file()))
    ui.on_event(
        PanelEvent(
            title=t("cmd.colab.models.title", count=len(presets)),
            body="\n".join(lines),
            transient=True,
        )
    )


def _colab_add(ui: UIAdapter, rest: str) -> None:
    raw = rest.strip()
    if raw:
        try:
            parts = shlex.split(raw)
        except ValueError as exc:
            ui.on_event(WarningEvent(str(exc)))
            return
        if len(parts) < 2:
            ui.on_event(WarningEvent(t("cmd.colab.add.usage")))
            return
        alias = parts[0]
        model = parts[1]
        gpus = parts[2] if len(parts) >= 3 else "L4,T4"
        ctx = parts[3] if len(parts) >= 4 else "16384"
        label = " ".join(parts[4:]) if len(parts) >= 5 else ""
        try:
            saved = save_custom_colab_model(alias, model, gpus=gpus, default_ctx=ctx, label=label)
        except ValueError as exc:
            ui.on_event(WarningEvent(str(exc)))
            return
        ui.on_event(
            InfoEvent(
                t(
                    "cmd.colab.add.saved",
                    alias=saved.alias,
                    model=saved.model,
                    gpus="/".join(saved.gpus),
                )
            )
        )
        return

    fields: list[dict[str, Any]] = [
        {"key": "alias", "label": t("cmd.colab.add.field_alias"), "placeholder": "qwen4-35b-q4", "required": True, "focus": True},
        {"key": "model", "label": t("cmd.colab.add.field_model"), "placeholder": "https://huggingface.co/... or hf.co/...", "required": True},
        {"key": "gpus", "label": t("cmd.colab.add.field_gpus"), "default": "L4,T4", "placeholder": "L4,T4", "required": True},
        {"key": "ctx", "label": t("cmd.colab.add.field_ctx"), "default": "16384", "placeholder": "16384"},
        {"key": "label", "label": t("cmd.colab.add.field_label"), "placeholder": t("cmd.colab.add.field_label_ph")},
    ]
    form = ui.prompt_form(
        title=t("cmd.colab.add.form_title"),
        fields=fields,
        submit_label=t("cmd.colab.add.form_submit"),
    )
    if form is None:
        return
    try:
        saved = save_custom_colab_model(
            form.get("alias", ""),
            form.get("model", ""),
            gpus=form.get("gpus", "L4,T4"),
            default_ctx=form.get("ctx", "16384"),
            label=form.get("label", ""),
        )
    except ValueError as exc:
        ui.on_event(WarningEvent(str(exc)))
        return
    ui.on_event(
        InfoEvent(
            t(
                "cmd.colab.add.saved",
                alias=saved.alias,
                model=saved.model,
                gpus="/".join(saved.gpus),
            )
        )
    )


def _colab_rm(ui: UIAdapter, rest: str) -> None:
    alias = rest.strip()
    if not alias:
        ui.on_event(WarningEvent(t("cmd.colab.rm.usage")))
        return
    try:
        removed = remove_custom_colab_model(alias)
    except ValueError as exc:
        ui.on_event(WarningEvent(str(exc)))
        return
    if not removed:
        ui.on_event(WarningEvent(t("cmd.colab.rm.not_found", alias=alias)))
        return
    ui.on_event(InfoEvent(t("cmd.colab.rm.removed", alias=alias)))


def _colab_start(registry: CommandRegistry, session: ChatSession, ui: UIAdapter, gpu_arg: str) -> None:
    state = ui.run_with_progress(
        t("cmd.start.checking", session=session.session),
        lambda: probe_colab_session(session.session, session.remote_dir),
    )
    if state == "ready":
        if len(gpu_arg.strip().split()) >= 2:
            _run_colab_action(session, ui, "sync", gpu_arg)
            return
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

    @registry.register(
        "/colab",
        "cmd.desc.colab",
        takes_arg=True,
        completer=_colab_completer,
        allow_while_busy=lambda arg: arg.strip().lower() == "models",
    )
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
        if action == "models":
            _colab_models(ui)
            return
        if action == "add":
            _colab_add(ui, rest)
            return
        if action == "rm":
            _colab_rm(ui, rest)
            return
        ui.on_event(WarningEvent(t("cmd.colab.usage")))
