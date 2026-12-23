"""Abstract UI adapter base class (UIAdapter).

Any frontend (Textual TUI, FastAPI WebUI, Headless test runner) subclasses UIAdapter
and implements its generic native primitives to reuse the full core/ engine and skills/ ecosystem.
"""

from __future__ import annotations

from abc import ABC, abstractmethod
from collections.abc import Callable, Iterator
from typing import Any, TypeVar

T = TypeVar("T")


class UIAdapter(ABC):
    """Abstract base class for generic frontend interaction and rendering adapters."""

    @abstractmethod
    def on_event(self, event: Any) -> None:
        """Handle structured events emitted by the engine (Info, Warning, Error, Tool, Export, Panel)."""

    @abstractmethod
    def run_with_progress(self, label: str, fn: Callable[[], T]) -> T:
        """Display a frontend loading indicator while executing a blocking operation."""

    @abstractmethod
    def render_stream(
        self,
        events: Iterator[dict[str, Any]],
        *,
        expand_think: bool = False,
        raw_mode: bool = False,
        assistant_name: str = "LAI",
    ) -> tuple[str, str, list[dict[str, Any]], bool]:
        """Consume a remote NDJSON stream and render incrementally.

        Returns (content_text, thinking_text, tool_calls, success).
        """

    @abstractmethod
    def confirm_tool(self, name: str, arguments: dict[str, Any], label: str = "") -> str:
        """Ask the user whether to allow local tool execution: 'allow' | 'deny' | 'always'."""

    @abstractmethod
    def ask_user(
        self,
        question: str,
        options: list[str] | None = None,
        allow_custom: bool = True,
    ) -> dict[str, Any]:
        """Present an interactive choice menu or free-text prompt to the user."""

    @abstractmethod
    def prompt_form(
        self,
        title: str,
        fields: list[dict[str, Any]],
        submit_label: str = "",
    ) -> dict[str, str] | None:
        """Present a generic structured form modal (supports `secret=True` masked fields).

        Each field dict accepts:
            key (str), label (str), default (str), placeholder (str),
            secret (bool), required (bool), focus (bool).

        Returns a dict of `{key: value}` on submit, or `None` if cancelled/unsupported.
        """


class HeadlessUIAdapter(UIAdapter):
    """No-op UI adapter for unit tests and non-interactive batch runs."""

    def __init__(self, auto_approve: bool = False) -> None:
        self.auto_approve = auto_approve
        self.events: list[Any] = []

    def on_event(self, event: Any) -> None:
        self.events.append(event)

    def run_with_progress(self, label: str, fn: Callable[[], T]) -> T:
        return fn()

    def render_stream(
        self,
        events: Iterator[dict[str, Any]],
        *,
        expand_think: bool = False,
        raw_mode: bool = False,
        assistant_name: str = "LAI",
    ) -> tuple[str, str, list[dict[str, Any]], bool]:
        think_parts: list[str] = []
        content_parts: list[str] = []
        calls: list[dict[str, Any]] = []
        for ev in events:
            t_ev = ev.get("type")
            if t_ev == "thinking":
                think_parts.append(str(ev.get("text", "")))
            elif t_ev == "content":
                content_parts.append(str(ev.get("text", "")))
            elif t_ev == "tool_calls":
                calls.extend(ev.get("calls") or [])
            elif t_ev == "error":
                return "", "", [], False
            elif t_ev == "done":
                break
        return "".join(content_parts), "".join(think_parts).strip(), calls, True

    def confirm_tool(self, name: str, arguments: dict[str, Any], label: str = "") -> str:
        return "allow" if self.auto_approve else "deny"

    def ask_user(
        self,
        question: str,
        options: list[str] | None = None,
        allow_custom: bool = True,
    ) -> dict[str, Any]:
        return {"cancelled": True}

    def prompt_form(
        self,
        title: str,
        fields: list[dict[str, Any]],
        submit_label: str = "",
    ) -> dict[str, str] | None:
        return None
