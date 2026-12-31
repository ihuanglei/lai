"""Colab GPU inference backend wrapping `PersistentColabPipe`."""

from __future__ import annotations

from collections.abc import Callable, Iterator
import collections
import json
import os
import re
import shlex
import shutil
import subprocess
import sys
from dataclasses import dataclass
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
from core.fs import atomic_write_json, file_lock
from core.i18n import t
from core.pipe import PersistentColabPipe
from core.workspace import PROJECT_ROOT, get_workspace_dir

_ANSI_ESCAPE_RE = re.compile(r"\x1b\[[0-9;?]*[A-Za-z]|\x1b\][^\x07]*\x07|\r")
_OLLAMA_PROGRESS_RE = re.compile(r"^pulling\s+(?:manifest|[0-9a-f]+:\s*\d+%)\b", re.IGNORECASE)
_INIT_EVENT_RE = re.compile(r"^\[init_model:([a-z0-9_]+)([^\]]*)\]\s*(.*)$")
_META_KV_RE = re.compile(r"([a-zA-Z_][a-zA-Z0-9_]*)=([^\s]+)")

_KNOWN_INIT_EVENTS = frozenset(
    {
        "ollama_found",
        "install_zstd",
        "install_ollama",
        "ollama_installed",
        "server_running",
        "server_starting",
        "server_ready",
        "pulling_model",
        "pull_retry",
        "pull_done",
        "warming_up",
        "ready",
    }
)


def _clean_script_line(raw: str) -> str:
    return _ANSI_ESCAPE_RE.sub("", raw).strip()


def _translate_init_event(line: str) -> str | None:
    """Translate structured `[init_model:<event> k=v] ...` lines via `locales/{en,zh}.json`."""
    m = _INIT_EVENT_RE.match(line)
    if not m:
        return None
    key = m.group(1)
    if key not in _KNOWN_INIT_EVENTS:
        return m.group(3) or line
    meta = dict(_META_KV_RE.findall(m.group(2) or ""))
    try:
        return t(f"colab.init.{key}", **meta)
    except Exception:
        return m.group(3) or line


@dataclass(frozen=True)
class ColabModelPreset:
    """Declarative Colab Ollama model preset selectable via `/colab start|sync <gpu> <alias>`."""

    alias: str
    model: str
    label: str
    default_ctx: str
    gpus: tuple[str, ...] = ("L4", "T4", "A100")


COLAB_MODEL_PRESETS: tuple[ColabModelPreset, ...] = (
    ColabModelPreset(
        alias="qwen3.5-35b",
        model="hf.co/unsloth/Qwen3.5-35B-A3B-GGUF:UD-IQ4_XS",
        label="Qwen3.5-35B-A3B (UD-IQ4_XS, L4 default)",
        default_ctx="16384",
        gpus=("L4", "A100"),
    ),
    ColabModelPreset(
        alias="qwen4-35b",
        model="hf.co/SC117/Qwen4-35B-A3B-abliterated-UD-GGUF:UD-Q2_K_XL",
        label="Qwen4-35B-A3B-abliterated (UD-Q2_K_XL)",
        default_ctx="16384",
        gpus=("L4", "T4", "A100"),
    ),
    ColabModelPreset(
        alias="qwen3-8b",
        model="qwen3:8b",
        label="Qwen3-8B (T4 default)",
        default_ctx="8192",
        gpus=("L4", "T4", "A100"),
    ),
)

_HF_URL_RE = re.compile(
    r"^https?://(?:www\.)?huggingface\.co/([^/\s]+/[^/\s]+?)(?:/(?:tree|blob)/[^/\s]+/([^/\s?#]+)(?:/[^?#]*)?)?/?(?:[?#].*)?$"
)
_ALIAS_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._-]{0,47}$")


def get_colab_models_file() -> Path:
    """Return `.lai/colab_models.json` storing user-defined Colab model presets."""
    return get_workspace_dir() / "colab_models.json"


def normalize_hf_or_ollama_model(raw_model: str) -> str:
    """Normalize a HuggingFace tree/blob URL into `hf.co/<repo>:<quant>`, or return the trimmed tag."""
    clean = (raw_model or "").strip()
    if not clean:
        return ""
    m = _HF_URL_RE.match(clean)
    if m:
        repo, quant = m.group(1), m.group(2)
        if quant and not quant.lower().endswith(".gguf"):
            return f"hf.co/{repo}:{quant}"
        return f"hf.co/{repo}"
    return clean


def _parse_gpus(raw_gpus: Any) -> tuple[str, ...]:
    if isinstance(raw_gpus, str):
        items = [g.strip().upper() for g in re.split(r"[,\s/]+", raw_gpus) if g.strip()]
    elif isinstance(raw_gpus, (list, tuple)):
        items = [str(g).strip().upper() for g in raw_gpus if str(g).strip()]
    else:
        items = []
    valid = tuple(dict.fromkeys(g for g in items if re.fullmatch(r"[A-Z0-9_-]{1,16}", g)))
    return valid or ("L4", "T4", "A100")


def _parse_custom_models_payload(data: Any) -> list[ColabModelPreset]:
    if not isinstance(data, dict) or not isinstance(data.get("models"), list):
        raise ValueError("Invalid colab_models.json format: expected {'models': [...]}.")
    out: list[ColabModelPreset] = []
    seen: set[str] = set()
    for item in data["models"]:
        if not isinstance(item, dict):
            continue
        alias = str(item.get("alias") or "").strip()
        model = normalize_hf_or_ollama_model(str(item.get("model") or ""))
        if not alias or not model or not _ALIAS_RE.fullmatch(alias):
            continue
        low = alias.lower()
        if low in seen:
            continue
        seen.add(low)
        label = str(item.get("label") or "").strip() or model
        ctx = str(item.get("default_ctx") or item.get("ctx") or "16384").strip()
        if not ctx.isdigit():
            ctx = "16384"
        gpus = _parse_gpus(item.get("gpus"))
        out.append(
            ColabModelPreset(
                alias=alias,
                model=model,
                label=label,
                default_ctx=ctx,
                gpus=gpus,
            )
        )
    return out


def _read_custom_colab_models_strict(path: Path) -> list[ColabModelPreset]:
    if not path.is_file():
        return []
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError) as exc:
        raise ValueError(f"Refusing to overwrite corrupt {path.name}: {exc}") from exc
    return _parse_custom_models_payload(data)


def _write_custom_colab_models(path: Path, items: list[ColabModelPreset]) -> None:
    payload = {
        "models": [
            {
                "alias": p.alias,
                "model": p.model,
                "label": p.label,
                "default_ctx": p.default_ctx,
                "gpus": list(p.gpus),
            }
            for p in items
        ]
    }
    atomic_write_json(path, payload)


def load_custom_colab_models() -> list[ColabModelPreset]:
    """Load user-configured Colab model presets from `.lai/colab_models.json`."""
    try:
        return _read_custom_colab_models_strict(get_colab_models_file())
    except Exception:
        return []


def save_custom_colab_model(
    alias: str,
    model: str,
    *,
    gpus: str | tuple[str, ...] | list[str] = ("L4", "T4"),
    default_ctx: str = "16384",
    label: str = "",
) -> ColabModelPreset:
    """Validate and persist a custom Colab model preset into `.lai/colab_models.json`."""
    clean_alias = (alias or "").strip()
    if not _ALIAS_RE.fullmatch(clean_alias):
        raise ValueError(f"Invalid model alias: {clean_alias!r} (use letters, digits, ., _, -).")
    clean_model = normalize_hf_or_ollama_model(model)
    if not clean_model or any(ch in clean_model for ch in ("\n", "\r", " ")):
        raise ValueError("Model tag or HuggingFace URL is required and must not contain spaces.")
    if clean_model.startswith(("http://", "https://")):
        raise ValueError("Unsupported URL; provide a HuggingFace model URL or Ollama tag (e.g. hf.co/<repo>:<quant>).")
    clean_ctx = (default_ctx or "16384").strip()
    if not clean_ctx.isdigit() or int(clean_ctx) < 512:
        raise ValueError(f"Invalid context length: {clean_ctx!r}")
    parsed_gpus = _parse_gpus(gpus)
    clean_label = (label or "").strip() or f"{clean_model} (custom)"

    preset = ColabModelPreset(
        alias=clean_alias,
        model=clean_model,
        label=clean_label,
        default_ctx=clean_ctx,
        gpus=parsed_gpus,
    )
    path = get_colab_models_file()
    path.parent.mkdir(parents=True, exist_ok=True)
    with file_lock(path.with_suffix(".lock")):
        existing = [
            p for p in _read_custom_colab_models_strict(path) if p.alias.lower() != clean_alias.lower()
        ]
        existing.append(preset)
        _write_custom_colab_models(path, existing)
    return preset


def remove_custom_colab_model(alias: str) -> bool:
    """Remove a custom Colab model preset by alias from `.lai/colab_models.json`."""
    clean_alias = (alias or "").strip().lower()
    if not clean_alias:
        return False
    path = get_colab_models_file()
    if not path.is_file():
        return False
    with file_lock(path.with_suffix(".lock")):
        existing = _read_custom_colab_models_strict(path)
        kept = [p for p in existing if p.alias.lower() != clean_alias]
        if len(kept) == len(existing):
            return False
        _write_custom_colab_models(path, kept)
    return True


def list_colab_model_presets(gpu: str = "") -> list[ColabModelPreset]:
    """Return merged built-in and custom Colab model presets filtered by GPU."""
    custom = load_custom_colab_models()
    custom_by_key = {p.alias.lower(): p for p in custom}
    merged: list[ColabModelPreset] = []
    seen: set[str] = set()
    for p in COLAB_MODEL_PRESETS:
        key = p.alias.lower()
        merged.append(custom_by_key.get(key, p))
        seen.add(key)
    for p in custom:
        if p.alias.lower() not in seen:
            merged.append(p)

    gpu_upper = gpu.strip().upper()
    if not gpu_upper:
        return merged
    matched = [p for p in merged if gpu_upper in p.gpus]
    if gpu_upper == "T4":
        matched.sort(key=lambda p: 0 if p.alias == "qwen3-8b" else 1)
    return matched


def _colab_preset_lookup() -> dict[str, ColabModelPreset]:
    return {p.alias.lower(): p for p in list_colab_model_presets()}


def _normalize_colab_model_arg(raw_model: str) -> tuple[str, str]:
    """Resolve an alias, HuggingFace URL, or raw Ollama tag into `(model_tag, default_ctx)`."""
    clean = (raw_model or "").strip()
    if not clean:
        return "", ""
    preset = _colab_preset_lookup().get(clean.lower())
    if preset is not None:
        return preset.model, preset.default_ctx
    normalized = normalize_hf_or_ollama_model(clean)
    if normalized != clean:
        return normalized, "16384"
    return clean, ""


def resolve_colab_preset(gpu: str, model_arg: str = "") -> tuple[str, str, str]:
    """Resolve `(gpu_upper, model, ctx_size)` from GPU name, explicit model arg, and env overrides."""
    gpu_upper = (gpu or "L4").strip().upper() or "L4"
    ctx = os.getenv("LAI_CTX_SIZE", "").strip()

    explicit_model, preset_ctx = _normalize_colab_model_arg(model_arg)
    if explicit_model:
        return gpu_upper, explicit_model, ctx or preset_ctx or "16384"

    model = os.getenv("OLLAMA_MODEL", "").strip()
    if not model:
        if gpu_upper == "L4":
            model = "hf.co/unsloth/Qwen3.5-35B-A3B-GGUF:UD-IQ4_XS"
            ctx = ctx or "16384"
        else:
            model = "qwen3:8b"
            ctx = ctx or "8192"
    else:
        ctx = ctx or "8192"
    return gpu_upper, model, ctx


def detect_remote_gpu(session_name: str) -> str:
    """Detect the remote Colab GPU variant (L4/T4/A100) via nvidia-smi."""
    try:
        res = subprocess.run(
            [
                "colab",
                "ssh",
                "-s",
                session_name,
                "--",
                "nvidia-smi --query-gpu=name --format=csv,noheader",
            ],
            capture_output=True,
            text=True,
            timeout=15,
        )
    except Exception:
        return ""
    raw = (res.stdout or "").upper()
    for variant in ("T4", "A100", "L4"):
        if variant in raw:
            return variant
    return ""


def _run_streamed_cmd(
    cmd: list[str],
    *,
    emit: Callable[[str], None],
    tail: collections.deque[str],
    translate_init: bool = False,
) -> tuple[int, str]:
    """Run a subprocess, streaming cleaned lines and capturing tail + last pull progress."""
    last_progress = ""
    proc = subprocess.Popen(
        cmd,
        stdout=subprocess.PIPE,
        stderr=subprocess.STDOUT,
        text=True,
        encoding="utf-8",
        errors="replace",
        bufsize=1,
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
            if translate_init:
                translated = _translate_init_event(line)
                if translated is not None:
                    emit(translated)
                    continue
                if line.startswith("[init_model] "):
                    emit(line)
        return proc.wait(), last_progress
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
    model_arg: str = "",
    on_info: Callable[[str], None] | None = None,
    progress_runner: Callable[[str, Callable[[], Any]], Any] = passthrough_progress,
    start_daemon: bool = False,
) -> tuple[bool, str, str]:
    """Run Colab `start` or `sync` directly via `colab` CLI with unified i18n progress.

    Returns `(ok, gpu_label, error_message)`.
    """
    if not shutil.which("colab"):
        return False, (gpu_arg.strip().upper() or "L4"), t("colab.cli.missing_colab")

    is_sync = action == "sync"
    tokens = gpu_arg.strip().split(None, 1)
    first_tok = tokens[0] if tokens else ""
    extra_model = model_arg.strip() or (tokens[1].strip() if len(tokens) > 1 else "")

    # Allow `/colab sync <model_alias>` without specifying GPU
    if is_sync and first_tok and not extra_model and (
        first_tok.lower() in _colab_preset_lookup()
        or first_tok.startswith(("hf.co/", "http://", "https://"))
        or ":" in first_tok
    ):
        extra_model = first_tok
        first_tok = ""

    raw_gpu = first_tok.upper()
    if is_sync and not raw_gpu:
        gpu = ""
        gpu_label = "auto"
    else:
        gpu = raw_gpu or "L4"
        gpu_label = gpu
    if gpu and not re.fullmatch(r"[A-Z0-9_-]{1,16}", gpu):
        return False, gpu_label, t("cmd.start.invalid_gpu", gpu=first_tok)

    tail: collections.deque[str] = collections.deque(maxlen=25)
    last_progress = ""
    emit = on_info or (lambda _msg: None)
    resolved_gpu_box = [gpu_label]

    def _upload_scripts() -> int:
        nonlocal last_progress
        steps = [
            ["colab", "ssh", "-s", session_name, "--", f"mkdir -p {remote_dir}"],
            ["colab", "upload", "-s", session_name, str(PROJECT_ROOT / "config.py"), f"{remote_dir}/config.py"],
            [
                "colab",
                "upload",
                "-s",
                session_name,
                str(PROJECT_ROOT / "remote" / "init_model.py"),
                f"{remote_dir}/init_model.py",
            ],
            [
                "colab",
                "upload",
                "-s",
                session_name,
                str(PROJECT_ROOT / "remote" / "infer.py"),
                f"{remote_dir}/infer.py",
            ],
        ]
        for step_cmd in steps:
            rc, lp = _run_streamed_cmd(step_cmd, emit=emit, tail=tail)
            if lp:
                last_progress = lp
            if rc != 0:
                return rc
        return 0

    def _run_remote_init(model: str, ctx_size: str) -> int:
        nonlocal last_progress
        remote_cmd = (
            f"OLLAMA_MODEL={shlex.quote(model)} "
            f"LAI_CTX_SIZE={shlex.quote(ctx_size)} "
            f"python3 {shlex.quote(remote_dir)}/init_model.py"
        )
        rc, lp = _run_streamed_cmd(
            ["colab", "ssh", "-s", session_name, "--", remote_cmd],
            emit=emit,
            tail=tail,
            translate_init=True,
        )
        if lp:
            last_progress = lp
        return rc

    def _execute() -> int:
        nonlocal last_progress
        if is_sync:
            eff_gpu = gpu
            if not eff_gpu:
                detected = detect_remote_gpu(session_name)
                if detected:
                    eff_gpu = detected
                    emit(t("colab.cli.detected_gpu", gpu=eff_gpu))
                else:
                    eff_gpu = "L4"
                    emit(t("colab.cli.default_gpu", gpu=eff_gpu))
            eff_gpu, model, ctx_size = resolve_colab_preset(eff_gpu, model_arg=extra_model)
            resolved_gpu_box[0] = eff_gpu
            emit(t("cmd.start.step2", remote_dir=remote_dir))
            rc = _upload_scripts()
            if rc != 0:
                return rc
            emit(t("cmd.start.step4"))
            rc = _run_remote_init(model, ctx_size)
            if rc != 0:
                return rc
        else:
            eff_gpu, model, ctx_size = resolve_colab_preset(gpu, model_arg=extra_model)
            resolved_gpu_box[0] = eff_gpu
            emit(t("cmd.start.step1", session=session_name, gpu=eff_gpu))
            rc, lp = _run_streamed_cmd(
                ["colab", "new", "-s", session_name, "--gpu", eff_gpu],
                emit=emit,
                tail=tail,
            )
            if lp:
                last_progress = lp
            if rc != 0:
                return rc

            emit(t("cmd.start.step2", remote_dir=remote_dir))
            rc = _upload_scripts()
            if rc != 0:
                return rc

            emit(t("cmd.start.step3"))
            rc, lp = _run_streamed_cmd(
                [
                    "colab",
                    "ssh",
                    "-s",
                    session_name,
                    "--",
                    "nvidia-smi --query-gpu=name,memory.total --format=csv",
                ],
                emit=emit,
                tail=tail,
            )
            if lp:
                last_progress = lp
            if rc != 0:
                return rc

            emit(t("cmd.start.step4"))
            rc = _run_remote_init(model, ctx_size)
            if rc != 0:
                return rc

        if start_daemon and os.getenv("LAI_SKIP_PIPE_DAEMON", "0") != "1":
            from core.pipe_daemon import ensure_pipe_daemon

            ensure_pipe_daemon(session_name, remote_dir, connect_remote=True)
        return 0

    running_msg = t("cmd.sync.running", gpu=gpu_label) if is_sync else t("cmd.start.running", gpu=gpu_label)

    try:
        rc = progress_runner(running_msg, _execute)
    except Exception as exc:
        err_text = t("cmd.sync.failed", err=str(exc)) if is_sync else t("cmd.start.failed", err=str(exc))
        return False, resolved_gpu_box[0], err_text

    if rc != 0:
        err_lines = list(tail)
        if last_progress:
            err_lines.append(last_progress)
        err_msg = "\n".join(err_lines) or f"exit code {rc}"
        err_text = t("cmd.sync.failed", err=err_msg) if is_sync else t("cmd.start.failed", err=err_msg)
        return False, resolved_gpu_box[0], err_text

    return True, resolved_gpu_box[0], ""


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

    def format_status_panel(self, backend_output: str, daemon_lines: list[str]) -> str:
        """Show local shared pipe & daemon services above remote Colab GPU output."""
        parts = [p for p in ("\n".join(daemon_lines).strip(), backend_output.strip()) if p]
        return "\n\n".join(parts)

    def close(self) -> None:
        self._pipe.close()


def main(argv: list[str] | None = None) -> int:
    """Unified CLI entry point for `lai colab <start|sync|stop|status|usage|logs>`."""
    args = list(sys.argv[1:] if argv is None else argv)
    session = os.getenv("LAI_SESSION", "lai").strip() or "lai"
    remote_dir = os.getenv("LAI_REMOTE_DIR", "/content/lai").strip() or "/content/lai"

    if not args or args[0].lower() in ("help", "-h", "--help"):
        print(t("colab.cli.usage"))
        return 0

    action = args[0].lower()
    rest = args[1:]

    if not shutil.which("colab"):
        print(t("colab.cli.missing_colab"), file=sys.stderr)
        return 1

    if action in ("start", "sync"):
        gpu_arg = rest[0] if rest else ""
        ok, gpu_label, err_msg = run_colab_launcher(
            session,
            remote_dir,
            action,
            gpu_arg,
            on_info=lambda msg: print(f"[lai] {msg}", flush=True),
            start_daemon=True,
        )
        if not ok:
            print(err_msg, file=sys.stderr)
            return 1
        done_msg = (
            t("cmd.sync.done", session=session, gpu=gpu_label)
            if action == "sync"
            else t("cmd.start.done", session=session, gpu=gpu_label)
        )
        print(done_msg)
        return 0

    if action == "stop":
        from core.pipe_daemon import stop_pipe_daemon

        stop_pipe_daemon(session)
        ok, err_msg = stop_colab_session(session)
        if not ok:
            print(err_msg, file=sys.stderr)
            return 1
        print(t("cmd.stop.done", session=session))
        return 0

    if action == "status":
        cmd = [
            "colab",
            "ssh",
            "-s",
            session,
            "--",
            "nvidia-smi --query-gpu=name,memory.used,memory.total,utilization.gpu --format=csv "
            "&& echo '--- ollama ps ---' && OLLAMA_HOST=127.0.0.1:11434 ollama ps",
        ]
        return subprocess.run(cmd, check=False).returncode

    if action == "usage":
        return subprocess.run(["colab", "usage"], check=False).returncode

    if action == "logs":
        return subprocess.run(
            ["colab", "ssh", "-s", session, "--", "tail -n 60 /tmp/ollama_server.log"],
            check=False,
        ).returncode

    print(t("colab.cli.unknown_action", action=action), file=sys.stderr)
    return 1


if __name__ == "__main__":
    raise SystemExit(main())
