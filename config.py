"""Local Ollama inference configuration for Colab GPU (bound strictly to 127.0.0.1).

Loads `.env` (setting only unset environment variables) before reading defaults so
all configuration values can be overridden via `.env` or shell environment variables.
"""

from __future__ import annotations

import os
from pathlib import Path


def load_dotenv(env_path: Path) -> None:
    """Lightweight local `.env` loader (sets only unset env vars, zero third-party dependencies)."""
    if not env_path.is_file():
        return
    for raw_line in env_path.read_text(encoding="utf-8").splitlines():
        line = raw_line.strip()
        if not line or line.startswith("#") or "=" not in line:
            continue
        key, val = line.split("=", 1)
        key = key.strip()
        val = val.strip()
        if (val.startswith('"') and val.endswith('"')) or (
            val.startswith("'") and val.endswith("'")
        ):
            val = val[1:-1]
        if key and key not in os.environ:
            os.environ[key] = val


load_dotenv(Path(__file__).resolve().parent / ".env")

# Default model (L4 24GB uses Qwen3.5-35B UD-IQ4_XS; for T4 use hf.co/unsloth/Qwen3-8B-GGUF:Q4_K_M)
OLLAMA_MODEL = os.getenv("OLLAMA_MODEL", "hf.co/unsloth/Qwen3.5-35B-A3B-GGUF:UD-IQ4_XS")

# Server bind address: strictly localhost, never exposed publicly
HOST = "127.0.0.1"
PORT = int(os.getenv("LAI_PORT", "11434"))
BASE_URL = f"http://{HOST}:{PORT}"

# Context window size (16384 for L4 24GB; 8192 for T4 16GB)
CTX_SIZE = int(os.getenv("LAI_CTX_SIZE", "16384"))

# Runtime state files
PID_FILE = Path(os.getenv("LAI_PID_FILE", "/tmp/ollama_server.pid"))
LOG_FILE = Path(os.getenv("LAI_LOG_FILE", "/tmp/ollama_server.log"))
ACTIVE_MODEL_FILE = Path(os.getenv("LAI_ACTIVE_MODEL_FILE", "/tmp/lai_active_model"))

# Optional assistant display name override (defaults to `name:` in `.lai/LAI.md`, then "LAI")
ASSISTANT_NAME = os.getenv("LAI_ASSISTANT_NAME", "").strip()

# Default inference parameters (used by remote/infer.py or when overridden via LAI_SYSTEM_PROMPT)
DEFAULT_SYSTEM_PROMPT = os.getenv("LAI_SYSTEM_PROMPT", "").strip()
DEFAULT_TEMPERATURE = float(os.getenv("LAI_TEMPERATURE", "0.3"))
DEFAULT_MAX_TOKENS = int(os.getenv("LAI_MAX_TOKENS", "4096"))
