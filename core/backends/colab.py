"""Colab GPU inference backend wrapping `PersistentColabPipe`."""

from __future__ import annotations

from collections.abc import Callable, Iterator
import subprocess
from typing import Any

import config
from core.backends.base import (
    BackendContext,
    InferenceBackend,
    ModelOption,
    ModelSpec,
    passthrough_progress,
)
from core.i18n import t
from core.pipe import PersistentColabPipe


def _format_ollama_model_name(raw_model: str) -> str:
    """Format a HuggingFace or Ollama model identifier into a compact display label."""
    name = (raw_model or "").strip()
    if "/" in name:
        name = name.rsplit("/", 1)[-1]
    name = name.replace("-GGUF", "").replace("-gguf", "")
    if ":" in name:
        base, quant = name.split(":", 1)
        return f"{base} ({quant})"
    return name


class ColabBackend(InferenceBackend):
    """InferenceBackend adapter over `PersistentColabPipe`."""

    provider = "colab"

    def __init__(
        self,
        spec: ModelSpec,
        model_opt: ModelOption | None = None,
        api_key: str = "",
        *,
        context: BackendContext | None = None,
    ) -> None:
        ctx = context or BackendContext()
        self.spec = spec
        self.profile_name = spec.name
        self._pipe = PersistentColabPipe(ctx.session_name, ctx.remote_dir, use_daemon=ctx.use_daemon)
        self.session = ctx.session_name
        self.remote_dir = ctx.remote_dir
        self.ctx_size = (model_opt.ctx_size if model_opt else 0) or config.CTX_SIZE

    @property
    def short_name(self) -> str:
        return "Colab"

    @property
    def remote_model(self) -> str:
        return self._pipe.remote_model

    @remote_model.setter
    def remote_model(self, value: str) -> None:
        self._pipe.remote_model = value

    @property
    def remote_gpu(self) -> str:
        return self._pipe.remote_gpu

    @remote_gpu.setter
    def remote_gpu(self, value: str) -> None:
        self._pipe.remote_gpu = value

    @property
    def _closed_intentionally(self) -> bool:
        return self._pipe._closed_intentionally

    @_closed_intentionally.setter
    def _closed_intentionally(self, value: bool) -> None:
        self._pipe._closed_intentionally = value

    def display_label(self, *, connected: bool = False) -> str:
        gpu = self.remote_gpu if connected else ""
        if gpu:
            return f"Colab ({self.session} · {gpu})"
        return f"Colab ({self.session})"

    def display_model(self, *, connected: bool = False) -> str:
        if not connected or not self.remote_model:
            return ""
        return _format_ollama_model_name(self.remote_model)

    def offline_hint(self, error: str) -> str:
        return t("app.colab_offline_hint", err=error)

    def usage_summary(
        self,
        progress_runner: Callable[[str, Callable[[], Any]], Any] = passthrough_progress,
    ) -> str | None:
        def _query_colab() -> str:
            res = subprocess.run(["colab", "usage"], capture_output=True, text=True, timeout=15)
            return (res.stdout or res.stderr or "").strip()

        try:
            return progress_runner(t("cmd.usage.querying"), _query_colab)
        except Exception as exc:
            return t("cmd.usage.failed", exc=exc)

    def is_alive(self) -> bool:
        return self._pipe.is_alive()

    def connect(
        self,
        progress_runner: Callable[[str, Callable[[], Any]], Any] = passthrough_progress,
        timeout: float | None = 15.0,
    ) -> None:
        self._pipe.connect(progress_runner=progress_runner, timeout=timeout)

    def stream_chat(
        self,
        payload: dict[str, Any],
        progress_runner: Callable[[str, Callable[[], Any]], Any] = passthrough_progress,
    ) -> Iterator[dict[str, Any]]:
        yield from self._pipe.stream_chat(payload, progress_runner=progress_runner)

    def request_status(
        self,
        progress_runner: Callable[[str, Callable[[], Any]], Any] = passthrough_progress,
    ) -> str:
        return self._pipe.request_status(progress_runner=progress_runner)

    def close(self) -> None:
        self._pipe.close()
