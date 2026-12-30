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
from textual.widgets import Button, Markdown, Static, TextArea

from core.attachments import extract_local_paths_from_paste
from core.i18n import t
from core.workspace import copy_to_downloads, get_workspace_dir, open_local_file, reveal_local_file
from ui.tui.theme import ACCENT, GREEN, RED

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
        style = GREEN if dot == "●" else RED
        out.append(m.group(0), style=style)
        pos = m.end()
    if pos < len(body):
        out.append(body[pos:])
    return out


def build_panel_body(body: str, *, markdown: bool = False, markup: bool = False) -> Markdown | Static:
    """Build the body widget for either a panel card or the transient drawer."""
    if markdown:
        return Markdown(body)
    if markup:
        return Static(body, markup=True)
    return Static(render_panel_body(body))


def build_assistant_turn(
    speaker: str,
    content: str = "",
    *,
    raw_mode: bool = False,
) -> tuple[Vertical, Markdown | Static]:
    """Build a standard assistant response container and its answer widget."""
    header_txt = Text()
    header_txt.append("● ", style="bold green")
    header_txt.append(speaker, style="bold white")
    answer_widget: Markdown | Static = (
        Static(content, classes="assistant-raw", markup=False)
        if raw_mode
        else Markdown(content, classes="assistant-md")
    )
    container = Vertical(
        Static(header_txt, classes="assistant-header"),
        answer_widget,
        classes="assistant-turn",
    )
    return container, answer_widget


def format_tool_payload(
    name: str,
    arguments: dict[str, Any],
    output: str | None = None,
    denied: bool = False,
) -> Text:
    """Format a tool invocation and optional output into a styled Rich Text block."""
    args_str = json.dumps(arguments, ensure_ascii=False, indent=2)
    out = Text()
    out.append(f"{t('tui.tool.name_label')}: ", style=f"bold {ACCENT}")
    out.append(f"{name}\n\n")
    out.append(f"{t('tui.tool.args_label')}:\n", style=f"bold {ACCENT}")
    out.append(args_str)
    if denied:
        out.append(f"\n\n{t('tool.denied')}", style=f"bold {RED}")
    elif output is not None:
        pretty_out = output
        try:
            parsed = json.loads(output)
            pretty_out = json.dumps(parsed, ensure_ascii=False, indent=2)
        except Exception:
            pass
        if len(pretty_out) > _MAX_TOOL_OUTPUT_PREVIEW:
            pretty_out = pretty_out[:_MAX_TOOL_OUTPUT_PREVIEW] + "\n…"
        out.append(f"\n\n{t('tui.tool.output_label')}:\n", style=f"bold {GREEN}")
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
                raw = line.strip()
                if not raw:
                    continue
                if raw.startswith('"'):
                    try:
                        decoded = json.loads(raw)
                        if isinstance(decoded, str) and decoded.strip():
                            items.append(decoded)
                        continue
                    except json.JSONDecodeError:
                        pass
                stripped = line.lstrip("+").strip()
                if stripped and not stripped.startswith("#"):
                    items.append(stripped)
        except OSError:
            pass
    return hist_path, items[-300:]


def append_input_history(hist_path: Path, text: str) -> None:
    """Append a single submitted prompt (including multiline) to `.lai/.input_history`."""
    try:
        with open(hist_path, "a", encoding="utf-8") as f:
            f.write(json.dumps(text, ensure_ascii=False) + "\n")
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

    _ACTION_HANDLERS = {
        "exp-open": lambda path: (open_local_file(path), t("cmd.open.opened", name=path.name)),
        "exp-dl": lambda path: (
            (dest := copy_to_downloads(path)),
            t("cmd.open.saved_dl", name=dest.name),
        ),
        "exp-finder": lambda path: (reveal_local_file(path), t("cmd.open.revealed", name=path.name)),
    }

    @on(Button.Pressed)
    def _on_action(self, event: Button.Pressed) -> None:
        handler = self._ACTION_HANDLERS.get(event.button.id or "")
        if handler is None:
            return
        try:
            _, notice = handler(self._file_path)
            self.app.notify(notice)
        except Exception as exc:
            self.app.notify(str(exc) or exc.__class__.__name__, severity="error")
