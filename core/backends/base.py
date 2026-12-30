"""Abstract inference backend protocol and declarative provider/model specs."""

from __future__ import annotations

from abc import ABC, abstractmethod
from collections.abc import Callable, Iterator
from dataclasses import dataclass
from typing import Any, TypeVar

import config
from core.i18n import t

T = TypeVar("T")


def passthrough_progress(label: str, fn: Callable[[], T]) -> T:
    """Default no-op progress runner for headless backend calls."""
    return fn()


@dataclass(frozen=True)
class BackendContext:
    """Transport-neutral runtime context passed to backend factories."""

    session_name: str = "lai"
    remote_dir: str = "/content/lai"
    use_daemon: bool | None = None


@dataclass(frozen=True)
class ModelOption:
    """A concrete model offered by a provider."""

    id: str
    ctx_size: int = 65536


@dataclass(frozen=True)
class ModelSpec:
    """Single source of truth describing a built-in inference provider and its fallback models."""

    name: str
    provider: str
    title: str
    base_url: str = ""
    models: tuple[ModelOption, ...] = ()
    default_ctx_size: int = 0
    requires_api_key: bool = True
    uses_local_daemon: bool = False

    @property
    def default_model(self) -> ModelOption | None:
        return self.models[0] if self.models else None

    def find_model(self, model_id: str) -> ModelOption | None:
        clean = (model_id or "").strip().lower()
        for opt in self.models:
            if opt.id.lower() == clean:
                return opt
        return None


class InferenceBackend(ABC):
    """Unified interface for all inference transports (Colab SSH, OpenAI-compatible APIs, etc.)."""

    provider: str = ""
    profile_name: str = ""
    remote_model: str = ""
    remote_gpu: str = ""
    ctx_size: int = config.CTX_SIZE
    _closed_intentionally: bool = False

    @property
    def is_closed(self) -> bool:
        """Return True if this backend was closed intentionally."""
        return bool(self._closed_intentionally)

    @property
    def short_name(self) -> str:
        """Compact backend label for status bar badges (e.g. `Colab` or `deepseek-flash`)."""
        return self.remote_model or self.profile_name or self.provider or "Model"

    def display_label(self, *, connected: bool = False) -> str:
        """Short header label rendered by frontends."""
        return f"API ({self.profile_name})"

    def display_model(self, *, connected: bool = False) -> str:
        """Formatted active model name for frontend headers (empty when unavailable)."""
        return self.remote_model if connected else ""

    def offline_hint(self, error: str) -> str:
        """User-facing hint shown when startup connectivity fails."""
        return t("app.backend_offline_hint", name=self.short_name, err=error)

    def usage_summary(
        self,
        progress_runner: Callable[[str, Callable[[], Any]], Any] = passthrough_progress,
    ) -> str | None:
        """Optional provider-specific billing/compute usage summary (None when unsupported)."""
        return None

    def format_status_panel(self, backend_output: str, daemon_lines: list[str]) -> str:
        """Combine backend status output and local daemon service lines into the `/status` body."""
        parts = [p for p in (backend_output.strip(), "\n".join(daemon_lines).strip()) if p]
        return "\n\n".join(parts)

    @abstractmethod
    def is_alive(self) -> bool:
        """Return True if the backend is ready to serve requests."""

    @abstractmethod
    def connect(
        self,
        progress_runner: Callable[[str, Callable[[], Any]], Any] = passthrough_progress,
        timeout: float | None = 15.0,
    ) -> None:
        """Establish or validate connectivity to the backend."""

    @abstractmethod
    def stream_chat(
        self,
        payload: dict[str, Any],
        progress_runner: Callable[[str, Callable[[], Any]], Any] = passthrough_progress,
    ) -> Iterator[dict[str, Any]]:
        """Stream normalized NDJSON events (`thinking`, `content`, `tool_calls`, `done`, `error`)."""

    @abstractmethod
    def request_status(
        self,
        progress_runner: Callable[[str, Callable[[], Any]], Any] = passthrough_progress,
    ) -> str:
        """Return a human-readable backend health/status summary."""

    @abstractmethod
    def close(self) -> None:
        """Release local resources or abort any in-flight stream."""
