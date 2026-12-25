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
        log("已检测到 ollama")
        return
    if not shutil.which("zstd"):
        log("正在安装前置依赖 zstd...")
        subprocess.run(
            ["bash", "-c", "apt-get update -qq && apt-get install -y -qq zstd >/dev/null"],
            check=False,
        )
    log("正在安装 Ollama（自带 CUDA 运行库，约 15 秒）...")
    subprocess.check_call(["bash", "-c", "curl -fsSL https://ollama.com/install.sh | sh"])
    if not shutil.which("ollama"):
        raise RuntimeError("Ollama 安装失败，未找到 ollama 可执行文件")
    log("Ollama 安装完成")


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
            log(f"已发送停止信号给 ollama serve (PID={pid})")
        except ProcessLookupError:
            pass
        except Exception as exc:
            log(f"停止 ollama 时出错: {exc}")
        finally:
            pid_file.unlink(missing_ok=True)
    subprocess.run(["pkill", "-f", "ollama serve"], check=False, stderr=subprocess.DEVNULL)


def start_server(host: str, port: int, ctx_size: int, timeout: int = 30) -> None:
    base_url = f"http://{host}:{port}"
    if is_server_ready(base_url):
        log(f"Ollama 服务已在 {base_url} 运行中")
        return

    env = ollama_env(host, port, ctx_size)
    log(f"正在后台启动 ollama serve（仅监听 {base_url}）...")
    log_f = open(config.LOG_FILE, "w", encoding="utf-8")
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
            log_f.close()
            tail = config.LOG_FILE.read_text(encoding="utf-8", errors="replace")[-1500:]
            raise RuntimeError(f"ollama serve 启动失败（退出码 {proc.returncode}）:\n{tail}")
        if is_server_ready(base_url):
            log(f"Ollama 服务已就绪 (PID={proc.pid})")
            return
        time.sleep(1)

    raise TimeoutError(f"等待 Ollama 就绪超时，请查看日志: {config.LOG_FILE}")


def pull_and_warmup(model: str, host: str, port: int, ctx_size: int) -> None:
    env = ollama_env(host, port, ctx_size)
    base_url = f"http://{host}:{port}"

    log(f"正在拉取模型: {model}")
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
                log(f"模型拉取第 {attempt} 次失败，3 秒后自动重试...")
                time.sleep(3)
    if last_err is not None:
        raise last_err
    log(f"模型拉取完成（耗时 {time.time() - t0:.1f}s）")

    # Warm up and load model weights into GPU VRAM (empty prompt loads weights without generation)
    log("正在预热加载模型到 GPU 显存...")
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
        log(f"Ollama 运行状态:\n{ps.stdout.strip()}")
    nv = subprocess.run(
        ["nvidia-smi", "--query-gpu=name,memory.used,memory.total", "--format=csv"],
        text=True,
        capture_output=True,
    )
    if nv.stdout.strip():
        log(f"GPU 显存状态:\n{nv.stdout.strip()}")


def parse_args() -> argparse.Namespace:
    p = argparse.ArgumentParser(description="在 Colab 127.0.0.1 初始化并启动 Ollama GPU 服务")
    p.add_argument("--model", default=config.OLLAMA_MODEL, help="模型名（支持 hf.co/... 或官方名）")
    p.add_argument("--port", type=int, default=config.PORT, help="本地监听端口（默认 11434）")
    p.add_argument("--ctx-size", type=int, default=config.CTX_SIZE, help="上下文长度")
    p.add_argument("--stop", action="store_true", help="停止当前运行中的 ollama serve")
    return p.parse_args()


def main() -> None:
    args = parse_args()
    if args.stop:
        stop_server()
        return

    ensure_ollama_installed()
    start_server(config.HOST, args.port, args.ctx_size)
    pull_and_warmup(args.model, config.HOST, args.port, args.ctx_size)
    log(f"全部就绪！当前模型: {args.model}，接口: http://{config.HOST}:{args.port}")


if __name__ == "__main__":
    main()
