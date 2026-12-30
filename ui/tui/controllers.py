"""Lightweight controllers and table-driven specs for LaiTuiApp."""

from __future__ import annotations

import time
from collections.abc import Callable
from dataclasses import dataclass
from enum import StrEnum
from typing import TYPE_CHECKING, Any

from rich.markup import escape as rich_escape
from textual.timer import Timer
from textual.widgets import Collapsible, OptionList, Static
from textual.widgets.option_list import Option

from core.commands import commands
from core.i18n import t
from ui.tui.theme import ACCENT, GREEN, RED, YELLOW
from ui.tui.widgets import ChatComposer, append_input_history, format_tool_payload, load_input_history

if TYPE_CHECKING:
    from ui.tui.app import LaiTuiApp

SPINNER_FRAMES = ("⠋", "⠙", "⠹", "⠸", "⠼", "⠴", "⠦", "⠧", "⠇", "⠏")


class ConnState(StrEnum):
    """Connection lifecycle states rendered in the TUI hero and status bar."""

    CONNECTED = "connected"
    CONNECTING = "connecting"
    UNCONFIGURED = "unconfigured"
    OFFLINE = "offline"


@dataclass(frozen=True)
class ConnBadgeSpec:
    """Visual specification for a single connection state."""

    format_status: Callable[[str], str]
    style: str
    hero_fallback: Callable[[], str]


CONN_BADGE_SPECS: dict[ConnState, ConnBadgeSpec] = {
    ConnState.CONNECTED: ConnBadgeSpec(
        lambda name: t("app.conn_connected", name=name),
        GREEN,
        lambda: t("hero.model_offline"),
    ),
    ConnState.CONNECTING: ConnBadgeSpec(
        lambda name: t("app.conn_connecting", name=name),
        YELLOW,
        lambda: t("hero.model_pending"),
    ),
    ConnState.UNCONFIGURED: ConnBadgeSpec(
        lambda name: f"○ {name}",
        YELLOW,
        lambda: t("hero.no_model_hint"),
    ),
    ConnState.OFFLINE: ConnBadgeSpec(
        lambda name: t("app.conn_offline", name=name),
        RED,
        lambda: t("hero.model_offline"),
    ),
}

CONTEXT_GAUGE_THRESHOLDS: tuple[tuple[int, str], ...] = (
    (80, RED),
    (60, YELLOW),
    (0, ACCENT),
)


def resolve_gauge_style(pct: int) -> str:
    """Return the accent color for a context usage percentage."""
    return next(style for threshold, style in CONTEXT_GAUGE_THRESHOLDS if pct >= threshold)


def format_conn_badge(state: ConnState, backend_name: str) -> tuple[str, str]:
    """Return `(label, style)` for the bottom status bar connection indicator."""
    spec = CONN_BADGE_SPECS[state]
    return spec.format_status(backend_name), spec.style


def resolve_conn_state(
    current: ConnState,
    *,
    has_active_model: bool,
    pipe: Any,
) -> ConnState:
    """Reconcile the displayed connection state against the active backend pipe."""
    if not has_active_model:
        return ConnState.UNCONFIGURED
    if pipe is not None and pipe.is_alive():
        return ConnState.CONNECTED
    if current in (ConnState.CONNECTED, ConnState.UNCONFIGURED) or (
        current == ConnState.CONNECTING and pipe is not None and pipe.is_closed
    ):
        return ConnState.OFFLINE
    return current


class SpinnerController:
    """Manages the bottom progress stack, active tool cards, and shared spinner timer."""

    def __init__(self, app: LaiTuiApp) -> None:
        self._app = app
        self._progress_stack: list[tuple[int, str, float | None]] = []
        self._progress_seq: int = 0
        self._spinner_idx: int = 0
        self._spinner_timer: Timer | None = None
        self.active_tools: list[dict[str, Any]] = []

    @property
    def current_frame(self) -> str:
        return SPINNER_FRAMES[self._spinner_idx]

    def _format_progress_text(self, frame: str) -> str:
        if not self._progress_stack:
            return ""
        _, label, started_at = self._progress_stack[-1]
        if started_at is not None:
            return f"{frame} {label} {time.monotonic() - started_at:.1f}s"
        return f"{frame} {label}"

    def _sync_progress_bar(self) -> None:
        bar = self._app.query_one("#progress-bar", Static)
        if self._progress_stack:
            bar.update(self._format_progress_text(self.current_frame))
            bar.styles.display = "block"
            self.ensure_running()
        else:
            bar.styles.display = "none"
            self.stop_if_idle()

    def _tick(self) -> None:
        self._spinner_idx = (self._spinner_idx + 1) % len(SPINNER_FRAMES)
        frame = self.current_frame
        if self._progress_stack:
            self._app.query_one("#progress-bar", Static).update(self._format_progress_text(frame))
        for active in self.active_tools:
            active["box"].title = f"{frame} {t('tui.tool.running', name=active['label'])}"

    def ensure_running(self) -> None:
        if self._spinner_timer is None:
            self._spinner_timer = self._app.set_interval(0.09, self._tick)

    def stop_if_idle(self) -> None:
        if not self._progress_stack and not self.active_tools and self._spinner_timer is not None:
            self._spinner_timer.stop()
            self._spinner_timer = None

    def push_progress(self, label: str, *, track_elapsed: bool = False) -> int:
        self._progress_seq += 1
        token = self._progress_seq
        started_at = time.monotonic() if track_elapsed else None
        self._progress_stack.append((token, label, started_at))
        self._sync_progress_bar()
        return token

    def pop_progress(self, token: int) -> None:
        self._progress_stack = [item for item in self._progress_stack if item[0] != token]
        self._sync_progress_bar()

    def set_progress(self, label: str | None, *, track_elapsed: bool = False) -> None:
        self._progress_stack.clear()
        if label:
            self.push_progress(label, track_elapsed=track_elapsed)
        else:
            self._sync_progress_bar()

    def register_tool(
        self,
        name: str,
        label: str,
        arguments: dict[str, Any],
        box: Collapsible,
        body: Static,
    ) -> None:
        self.active_tools.append(
            {
                "name": name,
                "label": label,
                "arguments": arguments,
                "box": box,
                "body": body,
            }
        )
        self.ensure_running()

    def pop_tool(self, name: str = "") -> dict[str, Any] | None:
        if not self.active_tools:
            return None
        if name:
            for idx, item in enumerate(self.active_tools):
                if item["name"] == name:
                    return self.active_tools.pop(idx)
        return self.active_tools.pop(0)

    def cancel_all_tools(self) -> bool:
        """Mark all spinning tool cards as denied and stop the spinner if idle."""
        if not self.active_tools:
            self.stop_if_idle()
            return False
        remaining = list(self.active_tools)
        self.active_tools.clear()
        for active in remaining:
            active["box"].add_class("-denied")
            active["box"].title = t("tui.tool.denied_title", name=active["label"])
            active["body"].update(
                format_tool_payload(active["name"], active["arguments"], denied=True)
            )
        self.stop_if_idle()
        return True

    def clear_tools(self) -> None:
        self.active_tools.clear()
        self.stop_if_idle()


class ComposerController:
    """Coordinates slash-command auto-completion and persisted prompt history."""

    def __init__(self, app: LaiTuiApp) -> None:
        self._app = app
        self._hist_path, self._history = load_input_history()
        self._hist_idx: int | None = None
        self._suggest_cmds: list[str] = []
        self._suppress_next_suggest = False

    def _suggest_widget(self) -> OptionList:
        return self._app.query_one("#cmd-suggest", OptionList)

    def _composer_widget(self) -> ChatComposer:
        return self._app.query_one("#chat-input", ChatComposer)

    @property
    def is_suggest_visible(self) -> bool:
        return self._suggest_widget().styles.display != "none" and bool(self._suggest_cmds)

    def hide_suggestions(self) -> bool:
        suggest = self._suggest_widget()
        if suggest.styles.display != "none":
            suggest.styles.display = "none"
            return True
        return False

    def record_history(self, text: str) -> None:
        if not text:
            return
        self._history.append(text)
        self._hist_idx = None
        append_input_history(self._hist_path, text)

    def update_suggestions(self, value: str) -> None:
        if self._suppress_next_suggest:
            self._suppress_next_suggest = False
            return
        self._refresh_suggestions(value)

    def _refresh_suggestions(self, value: str) -> None:
        suggest = self._suggest_widget()
        stripped = value.lstrip()
        matches = (
            commands.complete(stripped, self._app.session.registry)
            if stripped.startswith("/") and "\n" not in stripped
            else []
        )
        if not matches:
            self._suggest_cmds = []
            suggest.styles.display = "none"
            return
        suggest.clear_options()
        self._suggest_cmds = [cmd for cmd, _ in matches]
        col_w = min(28, max(10, max(len(cmd.strip()) for cmd, _ in matches)))
        for cmd, desc in matches:
            suggest.add_option(
                Option(
                    f"[bold {ACCENT}]{cmd.strip():<{col_w}}[/bold {ACCENT}]  [dim]{rich_escape(desc)}[/dim]"
                )
            )
        suggest.highlighted = 0
        suggest.styles.display = "block"

    def select_suggestion(self, index: int) -> str | None:
        """Apply a clicked/selected suggestion; return command text to submit immediately, or None."""
        if not (0 <= index < len(self._suggest_cmds)):
            return None
        cmd = self._suggest_cmds[index]
        inp = self._composer_widget()
        self.hide_suggestions()
        inp.set_text(cmd)
        inp.focus()
        if cmd.endswith(" "):
            return None
        return cmd.strip()

    def resolve_submission(self, raw_text: str, composer: ChatComposer) -> str | None:
        """Resolve an Enter submission against any highlighted slash suggestion.

        Returns the final text to submit, or `None` if Enter only expanded a prefix.
        """
        text = raw_text.strip()
        if self.is_suggest_visible and text.startswith("/") and "\n" not in text:
            idx = self._suggest_widget().highlighted or 0
            if 0 <= idx < len(self._suggest_cmds):
                chosen = self._suggest_cmds[idx]
                self.hide_suggestions()
                if chosen.endswith(" "):
                    composer.set_text(chosen)
                    self._refresh_suggestions(chosen)
                    return None
                return chosen.strip()
        self.hide_suggestions()
        return text

    def handle_nav(self, key: str) -> bool:
        """Handle Up/Down/Tab navigation in the composer for suggestions and history."""
        if self.is_suggest_visible:
            return self._handle_suggest_nav(key)
        return self._handle_history_nav(key)

    def _handle_suggest_nav(self, key: str) -> bool:
        suggest = self._suggest_widget()
        nav_actions = {
            "down": suggest.action_cursor_down,
            "up": suggest.action_cursor_up,
        }
        action = nav_actions.get(key)
        if action is not None:
            action()
            return True
        if key != "tab":
            return False
        idx = suggest.highlighted or 0
        if 0 <= idx < len(self._suggest_cmds):
            cmd = self._suggest_cmds[idx]
            inp = self._composer_widget()
            if cmd.endswith(" "):
                inp.set_text(cmd)
                self._refresh_suggestions(cmd)
            else:
                self._suppress_next_suggest = True
                inp.set_text(cmd)
                self.hide_suggestions()
        return True

    def _handle_history_nav(self, key: str) -> bool:
        inp = self._composer_widget()
        row = inp.cursor_location[0]
        last_row = max(0, inp.document.line_count - 1)
        if key == "up" and row == 0 and self._history:
            self._hist_idx = (len(self._history) - 1) if self._hist_idx is None else max(0, self._hist_idx - 1)
            inp.set_text(self._history[self._hist_idx])
            return True
        if key == "down" and row == last_row and self._hist_idx is not None:
            if self._hist_idx < len(self._history) - 1:
                self._hist_idx += 1
                inp.set_text(self._history[self._hist_idx])
            else:
                self._hist_idx = None
                inp.set_text("")
            return True
        return False
