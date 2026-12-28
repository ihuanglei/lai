"""Colab GPU inference backend wrapping `PersistentColabPipe`."""

from __future__ import annotations

from collections.abc import Callable, Iterator
import collections
import os
import re
import subprocess
from pathlib import Path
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
from core.workspace import PROJECT_ROOT

_ANSI_ESCAPE_RE = re.compile(r"\x1b\[[0-9;?]*[A-Za-z]|\x1b\][^\x07]*\x07|\r")
_OLLAMA_PROGRESS_RE = re.compile(r"^pulling\s+(?:manifest|[0-9a-f]+:\s*\d+%)\b", re.IGNORECASE)


def _clean_script_line(raw: str) -> str:
    return _ANSI_ESCAPE_RE.sub("", raw).strip()


def _colab_session_listed(session_name: str) -> bool | None:
    """Query `colab sessions` to check if `session_name` exists without SSH handshake."""
    try:
        res = subprocess.run(
            ["colab", "sessions"],
            capture_output=True,
            text=True,
            timeout=10,
        )
    except Exception:
        return None
    if res.returncode != 0:
        return None
    out = res.stdout or ""
    pattern = re.compile(rf"(?<![A-Za-z0-9_-]){re.escape(session_name)}(?![A-Za-z0-9_-])")
    return bool(pattern.search(out))


def probe_colab_session(session_name: str, remote_dir: str = "/content/lai") -> str:
    """Probe Colab runtime status: 'ready' | 'exists_unready' | 'timeout' | 'absent'."""
    listed = _colab_session_listed(session_name)
    if listed is False:
        return "absent"
    probe_pipe = PersistentColabPipe(session_name, remote_dir)
    try:
        probe_pipe.connect(timeout=12.0)
        return "ready"
    except Exception:
        pass
    finally:
        probe_pipe.close()
    if listed is True:
        return "exists_unready"
    try:
        res = subprocess.run(
            ["colab", "ssh", "-s", session_name, "--", "true"],
            capture_output=True,
            text=True,
            timeout=12,
        )
        return "exists_unready" if res.returncode == 0 else "absent"
    except subprocess.TimeoutExpired:
        return "timeout"
    except Exception:
        return "absent"


def run_colab_launcher(
    session_name: str,
    remote_dir: str,
    action: str,
    gpu_arg: str = "",
    *,
    on_info: Callable[[str], None] | None = None,
    progress_runner: Callable[[str, Callable[[], Any]], Any] = passthrough_progress,
) -> tuple[bool, str, str]:
    """Run `lai.sh`/`lai.ps1 colab <start|sync>` and stream step progress.

    Returns `(ok, gpu_label, error_message)`.
    """
    raw_gpu = gpu_arg.strip().upper()
    if action == "sync" and not raw_gpu:
        gpu = ""
        gpu_label = "auto"
    else:
        gpu = raw_gpu or "L4"
        gpu_label = gpu
    if gpu and not re.fullmatch(r"[A-Z0-9_-]{1,16}", gpu):
        return False, gpu_label, t("cmd.start.invalid_gpu", gpu=gpu_arg.strip())

    if os.name == "nt":
        launcher = PROJECT_ROOT / "lai.ps1"
        cmd = ["powershell", "-NoProfile", "-ExecutionPolicy", "Bypass", "-File", str(launcher), "colab", action]
    else:
        launcher = PROJECT_ROOT / "lai.sh"
        cmd = ["bash", str(launcher), "colab", action]
    if gpu:
        cmd.append(gpu)

    if not launcher.is_file():
        return False, gpu_label, t("cmd.start.missing_script", path=str(launcher))

    tail: collections.deque[str] = collections.deque(maxlen=25)
    last_progress = ""
    emit = on_info or (lambda _msg: None)

    def _run_script() -> int:
        nonlocal last_progress
        env = dict(os.environ)
        env["LAI_SESSION"] = session_name
        env["LAI_SKIP_PIPE_DAEMON"] = "1"
        proc = subprocess.Popen(
            cmd,
            stdout=subprocess.PIPE,
            stderr=subprocess.STDOUT,
            text=True,
            encoding="utf-8",
            errors="replace",
            bufsize=1,
            env=env,
        )
        assert proc.stdout is not None
        try:
            for raw_line in proc.stdout:
                line = _clean_script_line(raw_line)
                if not line:
                    continue
                if _OLLAMA_PROGRESS_RE.match(line):
                    last_progress = line
                    continue
                tail.append(line)
                if line.startswith("[lai] 1/4"):
                    emit(t("cmd.start.step1", session=session_name, gpu=gpu))
                elif line.startswith("[lai] 2/4"):
                    emit(t("cmd.start.step2", remote_dir=remote_dir))
                elif line.startswith("[lai] 3/4"):
                    emit(t("cmd.start.step3"))
                elif line.startswith("[lai] 4/4"):
                    emit(t("cmd.start.step4"))
                elif line.startswith("[lai] ") or line.startswith("[init_model] "):
                    emit(line)
            return proc.wait()
        finally:
            try:
                proc.stdout.close()
            except Exception:
                pass
            if proc.poll() is None:
                try:
                    proc.terminate()
                    proc.wait(timeout=3)
                except Exception:
                    try:
                        proc.kill()
                        proc.wait(timeout=1)
                    except Exception:
                        pass

    is_sync = action == "sync"
    running_msg = t("cmd.sync.running", gpu=gpu_label) if is_sync else t("cmd.start.running", gpu=gpu_label)

    try:
        rc = progress_runner(running_msg, _run_script)
    except Exception as exc:
        err_text = t("cmd.sync.failed", err=str(exc)) if is_sync else t("cmd.start.failed", err=str(exc))
        return False, gpu_label, err_text

    if rc != 0:
        err_lines = list(tail)
        if last_progress:
            err_lines.append(last_progress)
        err_msg = "\n".join(err_lines) or f"exit code {rc}"
        err_text = t("cmd.sync.failed", err=err_msg) if is_sync else t("cmd.start.failed", err=err_msg)
        return False, gpu_label, err_text

    return True, gpu_label, ""


def stop_colab_session(
    session_name: str,
    *,
    progress_runner: Callable[[str, Callable[[], Any]], Any] = passthrough_progress,
) -> tuple[bool, str]:
    """Release the remote Colab runtime via `colab stop`."""
    def _run_stop() -> subprocess.CompletedProcess[str]:
        return subprocess.run(
            ["colab", "stop", "-s", session_name],
            capture_output=True,
            text=True,
            timeout=30,
        )

    try:
        res = progress_runner(t("cmd.stop.running", session=session_name), _run_stop)
    except Exception as exc:
        return False, t("cmd.stop.failed", err=str(exc))

    if res.returncode != 0:
        err = (res.stderr or res.stdout or f"exit code {res.returncode}").strip()
        return False, t("cmd.stop.failed", err=err)
    return True, ""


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
