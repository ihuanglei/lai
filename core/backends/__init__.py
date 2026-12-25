"""Pluggable inference backends (Colab SSH, OpenAI-compatible APIs, etc.)."""

from __future__ import annotations

from core.backends.base import (
    BackendContext,
    InferenceBackend,
    ModelOption,
    ModelSpec,
    passthrough_progress,
)
from core.backends.colab import ColabBackend
from core.backends.openai_compat import OpenAICompatBackend
from core.backends.registry import (
    BackendFactory,
    ModelDiscoverer,
    ProviderAdapter,
    create_backend,
    get_provider_models,
    refresh_provider_models,
    register_backend,
)
from core.backends.store import (
    DEFAULT_MODEL_NAME,
    MODEL_REGISTRY,
    canonical_model_id,
    get_active_model_name,
    get_api_key,
    get_model_spec,
    is_model_configured,
    list_model_specs,
    list_selectable_models,
    mask_api_key,
    remove_api_key,
    resolve_model_target,
    save_api_key,
    set_active_model_name,
)

__all__ = [
    "BackendContext",
    "BackendFactory",
    "ColabBackend",
    "DEFAULT_MODEL_NAME",
    "InferenceBackend",
    "MODEL_REGISTRY",
    "ModelDiscoverer",
    "ModelOption",
    "ModelSpec",
    "OpenAICompatBackend",
    "ProviderAdapter",
    "canonical_model_id",
    "create_backend",
    "get_active_model_name",
    "get_api_key",
    "get_model_spec",
    "get_provider_models",
    "is_model_configured",
    "list_model_specs",
    "list_selectable_models",
    "mask_api_key",
    "passthrough_progress",
    "refresh_provider_models",
    "register_backend",
    "remove_api_key",
    "resolve_model_target",
    "save_api_key",
    "set_active_model_name",
]
