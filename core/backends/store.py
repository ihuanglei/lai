"""Declarative built-in provider/model registry and `.secrets.json` key store.

This module intentionally has zero imports from concrete provider implementations;
live model discovery is wired through `core.backends.registry`.
"""

from __future__ import annotations

import json
import os
from pathlib import Path
from typing import Any

from core.backends.base import ModelOption, ModelSpec
from core.secrets import read_secrets, update_secrets
from core.workspace import get_workspace_dir

DEFAULT_MODEL_NAME = ""

# Single source of truth for supported providers and their fallback models.
# Live model lists (including versioned IDs) are fetched dynamically via provider adapters.
MODEL_REGISTRY: dict[str, ModelSpec] = {
    "colab": ModelSpec(
        name="colab",
        provider="colab",
        title="Google Colab GPU",
        requires_api_key=False,
        uses_local_daemon=True,
    ),
    "deepseek": ModelSpec(
        name="deepseek",
        provider="openai",
        title="DeepSeek",
        base_url="https://api.deepseek.com/v1",
        models=(
            ModelOption(id="deepseek-flash", ctx_size=131072),
            ModelOption(id="deepseek-v4-pro", ctx_size=131072),
        ),
        default_ctx_size=131072,
        requires_api_key=True,
    ),
}


def list_model_specs(*, api_key_only: bool = False) -> list[ModelSpec]:
    """Return all registered provider specs in display order."""
    specs = list(MODEL_REGISTRY.values())
    if api_key_only:
        return [s for s in specs if s.requires_api_key]
    return specs


def get_model_spec(name: str) -> ModelSpec | None:
    """Look up a registered provider `ModelSpec` by provider name."""
    clean = (name or "").strip().lower()
    return MODEL_REGISTRY.get(clean)


def _model_cache_path() -> Path:
    return get_workspace_dir() / "model_cache.json"


def read_model_cache() -> dict[str, list[str]]:
    """Read cached provider model ID lists from `.lai/model_cache.json`."""
    path = _model_cache_path()
    if not path.is_file():
        return {}
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
        if isinstance(data, dict):
            return {
                str(k).strip().lower(): [str(m).strip() for m in v if str(m).strip()]
                for k, v in data.items()
                if isinstance(v, list)
            }
    except Exception:
        pass
    return {}


def write_provider_model_cache(provider_name: str, model_ids: list[str]) -> None:
    """Persist discovered model IDs for `provider_name` into `.lai/model_cache.json`."""
    clean = (provider_name or "").strip().lower()
    if not clean or not model_ids:
        return
    try:
        cache = read_model_cache()
        cache[clean] = list(model_ids)
        path = _model_cache_path()
        path.parent.mkdir(parents=True, exist_ok=True)
        tmp = path.with_suffix(".json.tmp")
        tmp.write_text(json.dumps(cache, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
        os.replace(tmp, path)
    except Exception:
        pass


def get_cached_provider_models(provider_name: str) -> list[ModelOption]:
    """Return cached live models for `provider_name`, falling back to `spec.models`."""
    spec = get_model_spec(provider_name)
    if spec is None:
        return []
    cached_ids = read_model_cache().get(spec.name) or []
    if cached_ids:
        return [
            spec.find_model(mid) or ModelOption(id=mid, ctx_size=spec.default_ctx_size)
            for mid in cached_ids
        ]
    return list(spec.models)


def canonical_model_id(spec: ModelSpec, model_opt: ModelOption | None = None) -> str:
    """Return the canonical target identifier (e.g. `colab` or `deepseek/deepseek-flash`)."""
    opt = model_opt
    if opt is None and spec.requires_api_key:
        avail = get_cached_provider_models(spec.name)
        opt = avail[0] if avail else spec.default_model
    elif opt is None:
        opt = spec.default_model
    return f"{spec.name}/{opt.id}" if opt is not None else spec.name


def resolve_model_target(target: str) -> tuple[ModelSpec, ModelOption | None] | None:
    """Resolve `provider/model`, `provider`, or known `model_id` into `(ModelSpec, ModelOption)`."""
    clean = (target or "").strip()
    if not clean:
        return None
    if "/" in clean:
        prov_raw, model_id = clean.split("/", 1)
        prov_name = prov_raw.strip().lower()
        model_id = model_id.strip()
        spec = MODEL_REGISTRY.get(prov_name)
        if spec is None or not model_id:
            return None
        if not spec.requires_api_key:
            return spec, spec.find_model(model_id)
        for opt in get_cached_provider_models(spec.name):
            if opt.id.lower() == model_id.lower():
                return spec, opt
        # Accept any versioned model ID under a supported provider (e.g. deepseek/deepseek-v4-pro-0813)
        return spec, ModelOption(id=model_id, ctx_size=spec.default_ctx_size)

    low = clean.lower()
    spec = MODEL_REGISTRY.get(low)
    if spec is not None:
        avail = get_cached_provider_models(spec.name) if spec.requires_api_key else list(spec.models)
        return spec, (avail[0] if avail else spec.default_model)

    # Fallback: match by concrete model ID across known/cached provider models
    for candidate in MODEL_REGISTRY.values():
        for opt in get_cached_provider_models(candidate.name):
            if opt.id.lower() == low:
                return candidate, opt
    return None


def list_selectable_models() -> list[tuple[str, str]]:
    """Return `(canonical_id, description)` for every currently usable model."""
    out: list[tuple[str, str]] = []
    for spec in MODEL_REGISTRY.values():
        if not is_model_configured(spec.name):
            continue
        models = get_cached_provider_models(spec.name) if spec.requires_api_key else list(spec.models)
        if models:
            for opt in models:
                out.append((f"{spec.name}/{opt.id}", f"{spec.title} · ctx={opt.ctx_size:,}"))
        else:
            out.append((spec.name, spec.title))
    return out


def get_api_key(provider_name: str) -> str:
    """Return the saved API key for `provider_name` from `.secrets.json`, or empty string."""
    clean = (provider_name or "").strip().lower()
    models_sec = read_secrets().get("models")
    if not isinstance(models_sec, dict):
        return ""
    keys = models_sec.get("keys")
    if isinstance(keys, dict):
        return str(keys.get(clean) or "").strip()
    return ""


def is_model_configured(name: str) -> bool:
    """Return True if the provider/target requires no API key or has a non-empty key saved."""
    resolved = resolve_model_target(name)
    if resolved is None:
        return False
    spec, _ = resolved
    if not spec.requires_api_key:
        return True
    return bool(get_api_key(spec.name))


def get_active_model_name() -> str:
    """Return the canonical active target (`LAI_MODEL_PROFILE` env overrides `.secrets.json`)."""
    env_name = os.getenv("LAI_MODEL_PROFILE", "").strip().lower()
    if env_name:
        resolved = resolve_model_target(env_name)
        if resolved is not None:
            return canonical_model_id(*resolved)
    models_sec = read_secrets().get("models")
    if isinstance(models_sec, dict):
        active = str(models_sec.get("active") or "").strip().lower()
        if active:
            resolved = resolve_model_target(active)
            if resolved is not None:
                return canonical_model_id(*resolved)
    return DEFAULT_MODEL_NAME


def set_active_model_name(target: str) -> str:
    """Persist the default active model target in `.secrets.json`."""
    clean_target = (target or "").strip()
    resolved = resolve_model_target(clean_target)
    if resolved is None:
        raise ValueError(f"Unknown model `{target}`.")
    spec, opt = resolved
    if not is_model_configured(spec.name):
        raise ValueError(f"Model `{spec.name}` requires an API key before activation.")
    canon = canonical_model_id(spec, opt)

    def _mutate(data: dict[str, Any]) -> None:
        models_sec = data.get("models")
        if not isinstance(models_sec, dict):
            models_sec = {}
            data["models"] = models_sec
        models_sec["active"] = canon

    update_secrets(_mutate)
    return canon


def save_api_key(provider_name: str, api_key: str, *, activate: bool = False) -> ModelSpec:
    """Save an API key for a registered provider in `.secrets.json` (`chmod 600`)."""
    clean = (provider_name or "").strip().lower()
    spec = get_model_spec(clean)
    if spec is None:
        raise ValueError(f"Unknown model provider `{clean}`.")
    if not spec.requires_api_key:
        raise ValueError(f"Provider `{clean}` does not use an API key.")
    key = (api_key or "").strip()
    if not key:
        raise ValueError("API key cannot be empty.")

    def _mutate(data: dict[str, Any]) -> None:
        models_sec = data.get("models")
        if not isinstance(models_sec, dict):
            models_sec = {}
            data["models"] = models_sec
        keys = models_sec.get("keys")
        if not isinstance(keys, dict):
            keys = {}
            models_sec["keys"] = keys
        keys[clean] = key
        if activate:
            cur_active = str(models_sec.get("active") or "").strip().lower()
            cur_resolved = resolve_model_target(cur_active)
            if cur_resolved is None or cur_resolved[0].name != clean:
                models_sec["active"] = canonical_model_id(spec)

    update_secrets(_mutate)
    return spec


def remove_api_key(provider_name: str) -> bool:
    """Remove a saved API key; resets active back to default if it belonged to this provider."""
    clean = (provider_name or "").strip().lower()
    spec = get_model_spec(clean)
    if spec is None or not spec.requires_api_key:
        return False

    def _mutate(data: dict[str, Any]) -> bool:
        models_sec = data.get("models")
        if not isinstance(models_sec, dict):
            return False
        keys = models_sec.get("keys")
        if not isinstance(keys, dict) or clean not in keys:
            return False
        keys.pop(clean, None)
        active = str(models_sec.get("active") or "").strip().lower()
        resolved = resolve_model_target(active)
        if resolved is not None and resolved[0].name == clean:
            models_sec.pop("active", None)
        return True

    removed, _ = update_secrets(_mutate)
    return removed


def mask_api_key(key: str) -> str:
    """Mask an API key for safe display (e.g. `sk-ab...89ef`)."""
    raw = (key or "").strip()
    if len(raw) <= 8:
        return "***" if raw else ""
    return f"{raw[:5]}...{raw[-4:]}"
