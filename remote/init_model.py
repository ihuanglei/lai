#!/usr/bin/env python3
"""Initialize and start Ollama GPU inference service on Colab 127.0.0.1.

Workflow:
1. Install Ollama via the official script if missing (bundles CUDA libs for T4 / L4).
2. Start `ollama serve` in the background on 127.0.0.1:11434 with FlashAttention and q8_0 KV cache.
3. Pull the target model via `ollama pull <model>` (supports `hf.co/<repo>:<quant>` or official tags).
4. Warm up the model into GPU VRAM and report GPU memory usage.
"""

from __future__ import annotations

import argparse
import json
import os
import shutil
import signal
import subprocess
import sys
import time
import urllib.request
from pathlib import Path

try:
    import config
except ImportError:
    sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
    import config


def log(msg: str) -> None:
    print(f"[init_model] {msg}", flush=True)


def emit_event(key: str, msg: str, **meta: object) -> None:
    meta_str = "".join(f" {k}={v}" for k, v in meta.items())
    print(f"[init_model:{key}{meta_str}] {msg}", flush=True)


def ollama_env(host: str, port: int, ctx_size: int) -> dict[str, str]:
    env = os.environ.copy()
    env["OLLAMA_HOST"] = f"{host}:{port}"
    env["OLLAMA_FLASH_ATTENTION"] = "1"
    env["OLLAMA_KV_CACHE_TYPE"] = "q8_0"
    env["OLLAMA_NUM_PARALLEL"] = "1"
    env["OLLAMA_CONTEXT_LENGTH"] = str(ctx_size)
    env["OLLAMA_KEEP_ALIVE"] = "30m"

    ld_paths = ["/usr/lib64-nvidia", "/usr/local/cuda/lib64"]
    existing_ld = env.get("LD_LIBRARY_PATH", "")
    if existing_ld:
        ld_paths.append(existing_ld)
    env["LD_LIBRARY_PATH"] = ":".join(ld_paths)
    return env


def ensure_ollama_installed() -> None:
    if shutil.which("ollama"):
        emit_event("ollama_found", "Detected ollama")
        return
    if not shutil.which("zstd"):
        emit_event("install_zstd", "Installing prerequisite zstd...")
        subprocess.run(
            ["bash", "-c", "apt-get update -qq && apt-get install -y -qq zstd >/dev/null"],
            check=False,
        )
    emit_event("install_ollama", "Installing Ollama (includes CUDA runtime, ~15s)...")
    subprocess.check_call(["bash", "-c", "curl -fsSL https://ollama.com/install.sh | sh"])
    if not shutil.which("ollama"):
        raise RuntimeError("Ollama installation failed: `ollama` binary not found")
    emit_event("ollama_installed", "Ollama installed")


def is_server_ready(base_url: str) -> bool:
    try:
        with urllib.request.urlopen(f"{base_url}/api/tags", timeout=2) as resp:
            return resp.status == 200
    except Exception:
        return False


def stop_server(pid_file: Path = config.PID_FILE) -> None:
    if pid_file.exists():
        try:
            pid = int(pid_file.read_text().strip())
            os.kill(pid, signal.SIGTERM)
            log(f"Sent SIGTERM to ollama serve (PID={pid})")
        except ProcessLookupError:
            pass
        except Exception as exc:
            log(f"Error stopping ollama: {exc}")
        finally:
            pid_file.unlink(missing_ok=True)
    subprocess.run(["pkill", "-f", "ollama serve"], check=False, stderr=subprocess.DEVNULL)


def start_server(host: str, port: int, ctx_size: int, timeout: int = 30) -> None:
    base_url = f"http://{host}:{port}"
    if is_server_ready(base_url):
        emit_event("server_running", f"Ollama is already running at {base_url}", url=base_url)
        return

    env = ollama_env(host, port, ctx_size)
    emit_event("server_starting", f"Starting ollama serve in background ({base_url})...", url=base_url)
    with open(config.LOG_FILE, "w", encoding="utf-8") as log_f:
        proc = subprocess.Popen(
            ["ollama", "serve"],
            stdout=log_f,
            stderr=subprocess.STDOUT,
            env=env,
            start_new_session=True,
        )
    config.PID_FILE.write_text(str(proc.pid))

    t0 = time.time()
    while time.time() - t0 < timeout:
        if proc.poll() is not None:
            tail = config.LOG_FILE.read_text(encoding="utf-8", errors="replace")[-1500:]
            raise RuntimeError(f"ollama serve failed to start (exit code {proc.returncode}):\n{tail}")
        if is_server_ready(base_url):
            emit_event("server_ready", f"Ollama is ready (PID={proc.pid})", pid=proc.pid)
            return
        time.sleep(1)

    raise TimeoutError(f"Timed out waiting for Ollama to become ready; see log: {config.LOG_FILE}")


def pull_and_warmup(model: str, host: str, port: int, ctx_size: int) -> None:
    env = ollama_env(host, port, ctx_size)
    base_url = f"http://{host}:{port}"

    emit_event("pulling_model", f"Pulling model: {model}", model=model)
    t0 = time.time()
    last_err: Exception | None = None
    for attempt in range(1, 4):
        try:
            subprocess.check_call(["ollama", "pull", model], env=env)
            last_err = None
            break
        except subprocess.CalledProcessError as exc:
            last_err = exc
            if attempt < 3:
                emit_event(
                    "pull_retry",
                    f"Model pull attempt {attempt} failed; retrying in 3s...",
                    attempt=attempt,
                )
                time.sleep(3)
    if last_err is not None:
        raise last_err
    elapsed_str = f"{time.time() - t0:.1f}"
    emit_event("pull_done", f"Model pull complete ({elapsed_str}s)", elapsed=elapsed_str)

    # Warm up and load model weights into GPU VRAM (empty prompt loads weights without generation)
    emit_event("warming_up", "Warming up model into GPU VRAM...")
    payload = {
        "model": model,
        "prompt": "",
        "stream": False,
        "keep_alive": "30m",
        "options": {"num_ctx": ctx_size},
    }
    req = urllib.request.Request(
        url=f"{base_url}/api/generate",
        data=json.dumps(payload).encode("utf-8"),
        headers={"Content-Type": "application/json"},
        method="POST",
    )
    with urllib.request.urlopen(req, timeout=300) as resp:
        resp.read()

    config.ACTIVE_MODEL_FILE.write_text(model, encoding="utf-8")

    # Report GPU offload status and VRAM usage
    ps = subprocess.run(["ollama", "ps"], env=env, text=True, capture_output=True)
    if ps.stdout.strip():
        log(f"Ollama status:\n{ps.stdout.strip()}")
    nv = subprocess.run(
        ["nvidia-smi", "--query-gpu=name,memory.used,memory.total", "--format=csv"],
        text=True,
        capture_output=True,
    )
    if nv.stdout.strip():
        log(f"GPU memory:\n{nv.stdout.strip()}")


def parse_args() -> argparse.Namespace:
    p = argparse.ArgumentParser(description="Initialize and start Ollama GPU service on Colab 127.0.0.1")
    p.add_argument("--model", default=config.OLLAMA_MODEL, help="Model name (hf.co/... or official tag)")
    p.add_argument("--port", type=int, default=config.PORT, help="Local listen port (default 11434)")
    p.add_argument("--ctx-size", type=int, default=config.CTX_SIZE, help="Context window size")
    p.add_argument("--stop", action="store_true", help="Stop running ollama serve")
    return p.parse_args()


def main() -> None:
    args = parse_args()
    if args.stop:
        stop_server()
        return

    ensure_ollama_installed()
    start_server(config.HOST, args.port, args.ctx_size)
    pull_and_warmup(args.model, config.HOST, args.port, args.ctx_size)
    url = f"http://{config.HOST}:{args.port}"
    emit_event("ready", f"All ready! Model: {args.model}, endpoint: {url}", model=args.model, url=url)


if __name__ == "__main__":
    main()
