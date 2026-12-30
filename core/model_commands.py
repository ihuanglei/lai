"""Inference model management slash command (`/model`) registered into the command registry."""

from __future__ import annotations

from typing import Any

from core.backends import (
    canonical_model_id,
    create_backend,
    get_api_key,
    get_model_spec,
    get_provider_models,
    is_model_configured,
    list_model_specs,
    list_selectable_models,
    refresh_provider_models,
    remove_api_key,
    resolve_model_target,
    save_api_key,
)
from core.daemon_commands import format_service_badge
from core.events import ErrorEvent, InfoEvent, ModelChangedEvent, PanelEvent, WarningEvent
from core.i18n import t
from core.protocols import UIAdapter
from core.session import ChatSession


def _model_completer(completed: list[str], prefix: str) -> list[tuple[str, str]]:
    if not completed:
        return list_selectable_models()
    action = completed[0].lower()
    if len(completed) == 1:
        if action == "config":
            return [(s.name, s.title) for s in list_model_specs(api_key_only=True)]
        if action in ("use", "test"):
            return list_selectable_models()
        if action == "remove":
            return [
                (s.name, s.title)
                for s in list_model_specs(api_key_only=True)
                if is_model_configured(s.name)
            ]
    return []


def _configure_provider_key(
    session: ChatSession,
    ui: UIAdapter,
    spec: Any,
    inline_key: str = "",
) -> None:
    if inline_key:
        api_key = inline_key
    else:
        form = ui.prompt_form(
            t("cmd.model.form_title", preset=spec.title),
            [
                {
                    "key": "api_key",
                    "label": "API Key",
                    "default": "",
                    "placeholder": "sk-...",
                    "secret": True,
                    "required": True,
                    "focus": True,
                },
            ],
            submit_label=t("tui.btn.submit"),
        )
        if not form:
            ui.on_event(InfoEvent(t("cmd.model.form_cancelled")))
            return
        api_key = form.get("api_key", "").strip()

    prev_key = get_api_key(spec.name)
    try:
        saved = save_api_key(spec.name, api_key, activate=False)
        live_models = ui.run_with_progress(
            t("cmd.model.testing", name=saved.name),
            lambda: refresh_provider_models(saved.name, raise_on_error=True),
        )
        cur_resolved = resolve_model_target(session.active_model_profile)
        target_id = (
            session.active_model_profile
            if (cur_resolved is not None and cur_resolved[0].name == saved.name)
            else canonical_model_id(saved, live_models[0] if live_models else None)
        )
        session.switch_model(
            target_id,
            persist_default=True,
            connect_runner=ui.run_with_progress,
            connect_timeout=15.0,
        )
        ui.on_event(ModelChangedEvent(model_id=session.active_model_profile))
    except Exception as exc:
        if prev_key:
            save_api_key(spec.name, prev_key, activate=False)
        else:
            remove_api_key(spec.name)
        ui.on_event(ErrorEvent(str(exc)))
        return
    models_hint = ", ".join(opt.id for opt in live_models[:5])
    ui.on_event(InfoEvent(t("cmd.model.saved", name=saved.name, model=models_hint or saved.title)))


def _activate_model_target(session: ChatSession, ui: UIAdapter, target_id: str) -> None:
    try:
        backend = session.switch_model(
            target_id,
            persist_default=True,
            connect_runner=ui.run_with_progress,
            connect_timeout=15.0,
        )
        ui.on_event(ModelChangedEvent(model_id=session.active_model_profile))
    except Exception as exc:
        ui.on_event(ErrorEvent(str(exc)))
        return
    label = backend.remote_model or backend.display_label(connected=backend.is_alive())
    ui.on_event(InfoEvent(t("cmd.model.switched", name=target_id, model=label)))


def register_model_commands(registry: Any) -> None:
    """Register `/model` into the given CommandRegistry (idempotent)."""
    if registry.has_command("/model"):
        return

    @registry.register(
        "/model",
        "cmd.desc.model",
        takes_arg=True,
        completer=_model_completer,
    )
    def cmd_model(session: ChatSession, ui: UIAdapter, arg: str) -> None:
        parts = arg.strip().split()
        action = parts[0].lower() if parts else "list"
        target = parts[1].strip() if len(parts) > 1 else ""
        api_specs = list_model_specs(api_key_only=True)
        providers_str = " | ".join(s.name for s in api_specs)

        if action == "list":
            active_id = session.active_model_profile
            active_resolved = resolve_model_target(active_id)
            active_provider = active_resolved[0].name if active_resolved else ""
            lines: list[str] = []
            for spec in list_model_specs():
                if not spec.requires_api_key:
                    badge = format_service_badge(spec.name, active_provider == spec.name)
                    detail = t("cmd.model.builtin_line", title=spec.title)
                    lines.append(f"{badge}  {detail}")
                    continue

                badge = format_service_badge(spec.name, active_provider == spec.name)
                if is_model_configured(spec.name):
                    provider_models = ui.run_with_progress(
                        t("cmd.model.testing", name=spec.name),
                        lambda n=spec.name: get_provider_models(n, refresh=True),
                    )
                    lines.append(f"{badge}  {spec.title}")
                    for opt in provider_models:
                        full_id = canonical_model_id(spec, opt)
                        opt_badge = format_service_badge(full_id, active_id == full_id)
                        lines.append(f"    {opt_badge}  ctx={opt.ctx_size:,}")
                else:
                    detail = t("cmd.model.not_configured", title=spec.title, name=spec.name)
                    lines.append(f"{badge}  {detail}")
            ui.on_event(PanelEvent(t("cmd.model.panel_title"), "\n".join(lines), transient=True))
            return

        if action == "config":
            if not target:
                ui.on_event(WarningEvent(t("cmd.model.config_usage", providers=providers_str)))
                return
            spec = get_model_spec(target)
            if spec is None or not spec.requires_api_key:
                ui.on_event(WarningEvent(t("cmd.model.unknown_provider", name=target, providers=providers_str)))
                return
            inline_key = parts[2].strip() if len(parts) > 2 else ""
            _configure_provider_key(session, ui, spec, inline_key=inline_key)
            return

        if action == "test":
            check_target = target or session.active_model_profile
            if not check_target:
                ui.on_event(WarningEvent(t("model.none_selected")))
                return
            resolved = resolve_model_target(check_target)
            if resolved is None:
                avail = " | ".join(mid for mid, _ in list_selectable_models()) or providers_str
                ui.on_event(WarningEvent(t("cmd.model.unknown_provider", name=check_target, providers=avail)))
                return
            spec, opt = resolved
            if not is_model_configured(spec.name):
                ui.on_event(WarningEvent(t("cmd.model.need_config", name=spec.name)))
                return
            canon = canonical_model_id(spec, opt)
            try:
                backend = create_backend(canon, context=session._backend_context())
                try:
                    status_out = ui.run_with_progress(
                        t("cmd.model.testing", name=canon),
                        lambda: backend.request_status(),
                    )
                finally:
                    backend.close()
            except Exception as exc:
                ui.on_event(ErrorEvent(t("cmd.model.test_failed", name=canon, err=str(exc))))
                return
            ui.on_event(PanelEvent(t("cmd.model.test_title", name=canon), status_out, transient=True))
            return

        if action == "remove":
            if not target:
                ui.on_event(WarningEvent(t("cmd.model.usage")))
                return
            spec = get_model_spec(target)
            if spec is not None and not spec.requires_api_key:
                ui.on_event(WarningEvent(t("cmd.model.cannot_remove_builtin", name=spec.name)))
                return
            prev_active = resolve_model_target(session.active_model_profile)
            prev_pipe_profile = (
                getattr(session.remote_pipe, "profile_name", "").lower()
                if session.remote_pipe is not None
                else ""
            )
            if not remove_api_key(target):
                ui.on_event(WarningEvent(t("cmd.model.not_found", name=target)))
                return
            if (
                (prev_active is not None and prev_active[0].name == target.lower())
                or prev_pipe_profile == target.lower()
            ):
                session.clear_model()
                ui.on_event(ModelChangedEvent(model_id=""))
            ui.on_event(InfoEvent(t("cmd.model.removed", name=target)))
            return

        # Direct switch: `/model <model>` or `/model use <model>`
        switch_raw = target if action == "use" else parts[0]
        if not switch_raw:
            ui.on_event(WarningEvent(t("cmd.model.usage")))
            return
        resolved = resolve_model_target(switch_raw)
        if resolved is None:
            avail = " | ".join(mid for mid, _ in list_selectable_models()) or providers_str
            ui.on_event(WarningEvent(t("cmd.model.unknown_provider", name=switch_raw, providers=avail)))
            return
        spec, opt = resolved
        if not is_model_configured(spec.name):
            ui.on_event(WarningEvent(t("cmd.model.need_config", name=spec.name)))
            return
        _activate_model_target(session, ui, canonical_model_id(spec, opt))
