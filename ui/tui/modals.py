"""Generic Textual modal dialogs for tool confirmation, interactive choices, dynamic forms, and exit."""

from __future__ import annotations

import json
from typing import Any

from rich.markup import escape as rich_escape
from rich.text import Text
from textual import on
from textual.app import ComposeResult
from textual.binding import Binding
from textual.containers import Horizontal, Vertical, VerticalScroll
from textual.screen import ModalScreen
from textual.widgets import Button, Input, Label, OptionList, Static
from textual.widgets.option_list import Option

from core.i18n import t


class ConfirmToolModal(ModalScreen[str]):
    """Modal asking whether to allow local tool execution: 'allow' | 'always' | 'deny'."""

    BINDINGS = [
        Binding("y", "allow", "Allow", show=False),
        Binding("a", "always", "Always", show=False),
        Binding("n", "deny", "Deny", show=False),
        Binding("escape", "deny", "Cancel", show=False),
    ]

    def __init__(self, tool_name: str, arguments: dict[str, Any], label: str = "") -> None:
        super().__init__()
        self._tool_name = tool_name
        self._arguments = arguments
        self._label = label or tool_name

    def compose(self) -> ComposeResult:
        args_text = json.dumps(self._arguments, ensure_ascii=False, indent=2)
        body = Text()
        body.append(self._label, style="bold cyan")
        if self._label != self._tool_name:
            body.append(f" ({self._tool_name})", style="dim")
        body.append(f"\n\n{args_text}")
        with Vertical(classes="modal-dialog"):
            yield Static(t("tui.modal.confirm_title"), classes="modal-title")
            yield Static(body, classes="modal-body")
            with Horizontal(classes="modal-buttons"):
                yield Button(t("tui.btn.deny"), id="btn-deny", variant="error")
                yield Button(t("tui.btn.always"), id="btn-always", variant="warning")
                yield Button(t("tui.btn.allow"), id="btn-allow", variant="success")

    def on_mount(self) -> None:
        self.query_one("#btn-allow", Button).focus()

    def action_allow(self) -> None:
        self.dismiss("allow")

    def action_always(self) -> None:
        self.dismiss("always")

    def action_deny(self) -> None:
        self.dismiss("deny")

    _BUTTON_DECISIONS = {
        "btn-allow": "allow",
        "btn-always": "always",
        "btn-deny": "deny",
    }

    @on(Button.Pressed)
    def _on_button(self, event: Button.Pressed) -> None:
        self.dismiss(self._BUTTON_DECISIONS.get(event.button.id or "", "deny"))


class AskUserModal(ModalScreen[dict[str, Any]]):
    """Modal presenting preset options and/or a free-text input box."""

    BINDINGS = [
        Binding("escape", "cancel", "Cancel", show=False),
    ]

    def __init__(
        self,
        question: str,
        options: list[str] | None = None,
        allow_custom: bool = True,
    ) -> None:
        super().__init__()
        self._question = (question or t("ask.default_question")).strip()
        self._options = [str(o).strip() for o in (options or []) if str(o).strip()]
        self._allow_custom = allow_custom

    def compose(self) -> ComposeResult:
        with Vertical(classes="modal-dialog"):
            yield Static(f"❓ {rich_escape(self._question)}", classes="modal-title")
            if self._options:
                opt_list = OptionList(
                    *(Option(f"{idx}. {rich_escape(opt)}", id=str(idx)) for idx, opt in enumerate(self._options, 1)),
                    id="ask-options",
                )
                yield opt_list
            if self._allow_custom or not self._options:
                if self._options:
                    yield Label(t("tui.modal.ask_custom_label"), classes="modal-input-label")
                yield Input(
                    placeholder=t("tui.modal.ask_custom_placeholder"),
                    id="ask-custom-input",
                )
            with Horizontal(classes="modal-buttons"):
                yield Button(t("tui.btn.cancel"), id="btn-cancel", variant="default")
                if self._allow_custom or not self._options:
                    yield Button(t("tui.btn.submit"), id="btn-submit", variant="primary")

    def on_mount(self) -> None:
        if self._options:
            self.query_one("#ask-options", OptionList).focus()
        else:
            self.query_one("#ask-custom-input", Input).focus()

    def action_cancel(self) -> None:
        self.dismiss({"cancelled": True})

    @on(OptionList.OptionSelected, "#ask-options")
    def _on_option_selected(self, event: OptionList.OptionSelected) -> None:
        idx = event.option_index
        if 0 <= idx < len(self._options):
            self.dismiss({"mode": "option", "selected": self._options[idx], "index": idx + 1})

    def _submit_custom(self) -> None:
        inp = self.query_one("#ask-custom-input", Input)
        val = inp.value.strip()
        if not val:
            self.dismiss({"cancelled": True})
            return
        self.dismiss(
            {
                "mode": "free_text_instruction",
                "user_input": val,
                "note": "User chose free-text input instead of preset options; treat this as additional context or a new direction.",
            }
        )

    @on(Input.Submitted, "#ask-custom-input")
    def _on_input_submitted(self) -> None:
        self._submit_custom()

    @on(Button.Pressed, "#btn-submit")
    def _on_submit_pressed(self) -> None:
        self._submit_custom()

    @on(Button.Pressed, "#btn-cancel")
    def _on_cancel_pressed(self) -> None:
        self.action_cancel()


class FormModal(ModalScreen[dict[str, str] | None]):
    """Generic dynamic form modal reusable by any Skill (supports masked `secret=True` fields)."""

    BINDINGS = [
        Binding("escape", "cancel", "Cancel", show=False),
    ]

    def __init__(
        self,
        title: str,
        fields: list[dict[str, Any]],
        submit_label: str = "",
    ) -> None:
        super().__init__()
        self._title = title
        self._fields = fields
        self._submit_label = submit_label or t("tui.btn.submit")

    def compose(self) -> ComposeResult:
        with Vertical(classes="modal-dialog"):
            yield Static(rich_escape(self._title), classes="modal-title")
            with VerticalScroll(classes="form-scroll"):
                for idx, fld in enumerate(self._fields):
                    label = str(fld.get("label") or fld.get("key") or f"Field {idx + 1}")
                    yield Label(rich_escape(label), classes="form-label")
                    yield Input(
                        value=str(fld.get("default") or ""),
                        placeholder=str(fld.get("placeholder") or ""),
                        password=bool(fld.get("secret", False)),
                        id=f"form-field-{idx}",
                    )
            yield Static("", id="form-error", classes="event-err")
            with Horizontal(classes="modal-buttons"):
                yield Button(t("tui.btn.cancel"), id="btn-cancel", variant="default")
                yield Button(self._submit_label, id="btn-submit", variant="success")

    def on_mount(self) -> None:
        if not self._fields:
            return
        focus_idx = 0
        for idx, fld in enumerate(self._fields):
            if fld.get("focus"):
                focus_idx = idx
                break
        self.query_one(f"#form-field-{focus_idx}", Input).focus()

    def action_cancel(self) -> None:
        self.dismiss(None)

    def _submit(self) -> None:
        values: dict[str, str] = {}
        for idx, fld in enumerate(self._fields):
            key = str(fld.get("key") or f"field_{idx}")
            raw_val = self.query_one(f"#form-field-{idx}", Input).value
            val = raw_val if fld.get("secret") else raw_val.strip()
            if fld.get("required") and not val.strip():
                label = str(fld.get("label") or key)
                self.query_one("#form-error", Static).update(
                    rich_escape(t("tui.form.required", label=label))
                )
                self.query_one(f"#form-field-{idx}", Input).focus()
                return
            values[key] = val
        self.dismiss(values)

    @on(Input.Submitted)
    def _on_input_submitted(self, event: Input.Submitted) -> None:
        fid = event.input.id or ""
        if fid.startswith("form-field-"):
            try:
                idx = int(fid.rsplit("-", 1)[1])
            except ValueError:
                idx = len(self._fields) - 1
            if idx + 1 < len(self._fields):
                self.query_one(f"#form-field-{idx + 1}", Input).focus()
                return
        self._submit()

    @on(Button.Pressed, "#btn-submit")
    def _on_submit_pressed(self) -> None:
        self._submit()

    @on(Button.Pressed, "#btn-cancel")
    def _on_cancel_pressed(self) -> None:
        self.action_cancel()


class ConfirmExitModal(ModalScreen[bool]):
    """Confirmation dialog before exiting the TUI session."""

    BINDINGS = [
        Binding("y", "confirm", "Exit", show=False),
        Binding("enter", "confirm", "Exit", show=False),
        Binding("ctrl+d", "confirm", "Exit", show=False),
        Binding("n", "cancel", "Cancel", show=False),
        Binding("escape", "cancel", "Cancel", show=False),
    ]

    def compose(self) -> ComposeResult:
        with Vertical(classes="modal-dialog"):
            yield Static(t("exit.confirm_title"), classes="modal-title")
            yield Static(t("exit.confirm_body"), classes="modal-body")
            with Horizontal(classes="modal-buttons"):
                yield Button(t("tui.btn.cancel"), id="btn-cancel", variant="default")
                yield Button(t("exit.btn_confirm"), id="btn-exit", variant="error")

    def on_mount(self) -> None:
        self.query_one("#btn-exit", Button).focus()

    def action_confirm(self) -> None:
        self.dismiss(True)

    def action_cancel(self) -> None:
        self.dismiss(False)

    @on(Button.Pressed)
    def _on_button(self, event: Button.Pressed) -> None:
        self.dismiss(event.button.id == "btn-exit")
