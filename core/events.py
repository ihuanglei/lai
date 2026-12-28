"""Structured event types emitted by the core engine for any frontend (REPL / TUI / WebUI)."""

from __future__ import annotations

from dataclasses import dataclass
from pathlib import Path
from typing import Any


@dataclass(frozen=True)
class InfoEvent:
    message: str


@dataclass(frozen=True)
class WarningEvent:
    message: str


@dataclass(frozen=True)
class ErrorEvent:
    message: str


@dataclass(frozen=True)
class ToolStartEvent:
    name: str
    arguments: dict[str, Any]
    interactive: bool = False
    label: str = ""


@dataclass(frozen=True)
class ToolResultEvent:
    name: str
    output: str
    approved: bool = True
    interactive: bool = False


@dataclass(frozen=True)
class ExportReadyEvent:
    file_path: Path
    filename: str
    row_count: int | None = None
    tool_name: str = ""


@dataclass(frozen=True)
class PanelEvent:
    title: str
    body: str
    markdown: bool = False
    markup: bool = False
    transient: bool = False


@dataclass(frozen=True)
class DividerEvent:
    title: str
    subtitle: str = ""


@dataclass(frozen=True)
class ThinkingEvent:
    title: str
    content: str


@dataclass(frozen=True)
class ClearViewEvent:
    pass


@dataclass(frozen=True)
class LanguageChangedEvent:
    lang: str


@dataclass(frozen=True)
class AttachmentsChangedEvent:
    count: int


@dataclass(frozen=True)
class SessionResumedEvent:
    title: str
    turns: int


@dataclass(frozen=True)
class ModelChangedEvent:
    model_id: str
