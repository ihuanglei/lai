"""Reusable Textual widgets and pure formatting helpers for the LAI TUI."""

from __future__ import annotations

import json
import re
from pathlib import Path
from typing import Any

from rich.markup import escape as rich_escape
from rich.text import Text
from textual import on
from textual.app import ComposeResult
from textual.containers import Horizontal, Vertical
from textual.events import Key, Paste
from textual.message import Message
from textual.widgets import Button, Static, TextArea

from core.attachments import extract_local_paths_from_paste
from core.i18n import t
from core.workspace import copy_to_downloads, get_workspace_dir, open_local_file, reveal_local_file

_MAX_TOOL_OUTPUT_PREVIEW = 4000
_STATUS_BADGE_RE = re.compile(r"([●○]) ([^\s]+)")


def render_panel_body(body: str) -> Text:
    """Render plain panel text with automatic green/red coloring for semantic `●`/`○` badges."""
    out = Text()
    pos = 0
    for m in _STATUS_BADGE_RE.finditer(body):
        if m.start() > pos:
            out.append(body[pos : m.start()])
        dot = m.group(1)
        style = "#9ece6a" if dot == "●" else "#f7768e"
        out.append(m.group(0), style=style)
        pos = m.end()
    if pos < len(body):
        out.append(body[pos:])
    return out


def format_tool_payload(
    name: str,
    arguments: dict[str, Any],
    output: str | None = None,
    denied: bool = False,
) -> Text:
    """Format a tool invocation and optional output into a styled Rich Text block."""
    args_str = json.dumps(arguments, ensure_ascii=False, indent=2)
    out = Text()
    out.append(f"{t('tui.tool.name_label')}: ", style="bold #7aa2f7")
    out.append(f"{name}\n\n")
    out.append(f"{t('tui.tool.args_label')}:\n", style="bold #7aa2f7")
    out.append(args_str)
    if denied:
        out.append(f"\n\n{t('tool.denied')}", style="bold #f7768e")
    elif output is not None:
        pretty_out = output
        try:
            parsed = json.loads(output)
            pretty_out = json.dumps(parsed, ensure_ascii=False, indent=2)
        except Exception:
            pass
        if len(pretty_out) > _MAX_TOOL_OUTPUT_PREVIEW:
            pretty_out = pretty_out[:_MAX_TOOL_OUTPUT_PREVIEW] + "\n…"
        out.append(f"\n\n{t('tui.tool.output_label')}:\n", style="bold #9ece6a")
        out.append(pretty_out)
    return out


def load_input_history() -> tuple[Path, list[str]]:
    """Load persisted TUI input history from `.lai/.input_history`."""
    hist_path = get_workspace_dir() / ".input_history"
    hist_path.parent.mkdir(parents=True, exist_ok=True)
    items: list[str] = []
    if hist_path.is_file():
        try:
            for line in hist_path.read_text(encoding="utf-8", errors="replace").splitlines():
                stripped = line.lstrip("+").strip()
                if stripped and not stripped.startswith("#"):
                    items.append(stripped)
        except OSError:
            pass
    return hist_path, items[-300:]


def append_input_history(hist_path: Path, text: str) -> None:
    """Append a single submitted prompt line to `.lai/.input_history`."""
    try:
        with open(hist_path, "a", encoding="utf-8") as f:
            f.write(f"+{text}\n")
    except OSError:
        pass


class ChatComposer(TextArea):
    """Auto-growing multiline input: Enter submits, Shift+Enter / Ctrl+J inserts a newline."""

    class Submitted(Message):
        def __init__(self, composer: ChatComposer, value: str) -> None:
            super().__init__()
            self.composer = composer
            self.value = value

        @property
        def control(self) -> ChatComposer:
            return self.composer

    def __init__(self, placeholder: str = "", id: str | None = None) -> None:
        super().__init__(
            "",
            soft_wrap=True,
            tab_behavior="focus",
            show_line_numbers=False,
            compact=True,
            highlight_cursor_line=False,
            placeholder=placeholder,
            id=id,
        )

    def set_text(self, value: str) -> None:
        self.text = value
        lines = value.split("\n")
        self.move_cursor((len(lines) - 1, len(lines[-1])))
        self.sync_height()

    def sync_height(self) -> None:
        width = max(20, self.size.width or 70)
        total_rows = 0
        for line in self.text.split("\n"):
            total_rows += max(1, (len(line) + width - 1) // width) if line else 1
        self.styles.height = max(1, min(6, total_rows))

    async def _on_key(self, event: Key) -> None:
        if event.key in ("shift+enter", "ctrl+j", "alt+enter"):
            event.prevent_default()
            event.stop()
            self.insert("\n")
            self.sync_height()
            return
        if event.key == "enter":
            event.prevent_default()
            event.stop()
            self.post_message(self.Submitted(self, self.text))
            return
        if event.key in ("up", "down", "tab") and hasattr(self.app, "handle_composer_nav"):
            if self.app.handle_composer_nav(event.key):
                event.prevent_default()
                event.stop()
                return
        await super()._on_key(event)

    def on_paste(self, event: Paste) -> None:
        paths = extract_local_paths_from_paste(event.text)
        if paths and hasattr(self.app, "attach_local_paths"):
            event.prevent_default()
            event.stop()
            self.app.attach_local_paths(paths)

    def on_text_area_changed(self, event: TextArea.Changed) -> None:
        self.sync_height()


class ExportCardWidget(Vertical):
    """Clickable export card with Open / Save to Downloads / Reveal in Finder buttons."""

    def __init__(self, file_path: Path, row_count: int | None = None) -> None:
        super().__init__(classes="export-card")
        self._file_path = file_path
        self._row_count = row_count

    def compose(self) -> ComposeResult:
        meta = t("export.row_meta", rows=self._row_count) if self._row_count is not None else ""
        yield Static(f"[bold cyan]📥 {rich_escape(self._file_path.name)}[/bold cyan][dim]{meta}[/dim]")
        with Horizontal(classes="export-actions"):
            yield Button(t("tui.btn.open"), id="exp-open", variant="primary")
            yield Button(t("tui.btn.downloads"), id="exp-dl", variant="default")
            yield Button(t("tui.btn.finder"), id="exp-finder", variant="default")

    @on(Button.Pressed)
    def _on_action(self, event: Button.Pressed) -> None:
        try:
            if event.button.id == "exp-open":
                open_local_file(self._file_path)
                self.app.notify(t("cmd.open.opened", name=self._file_path.name))
            elif event.button.id == "exp-dl":
                dest = copy_to_downloads(self._file_path)
                self.app.notify(t("cmd.open.saved_dl", name=dest.name))
            elif event.button.id == "exp-finder":
                reveal_local_file(self._file_path)
                self.app.notify(t("cmd.open.revealed", name=self._file_path.name))
        except Exception as exc:
            self.app.notify(str(exc) or exc.__class__.__name__, severity="error")
