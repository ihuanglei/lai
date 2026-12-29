"""Uniform provider adapter registry (factory + optional live model discovery)."""

from __future__ import annotations

from collections.abc import Callable
from dataclasses import dataclass
from typing import Protocol

from core.backends.base import BackendContext, InferenceBackend, ModelOption, ModelSpec
from core.backends.colab import ColabBackend
from core.backends.openai_compat import OpenAICompatBackend, fetch_openai_models
from core.backends.store import (
    DEFAULT_MODEL_NAME,
    get_active_model_name,
    get_api_key,
    get_cached_provider_models,
    get_model_spec,
    resolve_model_target,
    write_provider_model_cache,
)
from core.i18n import t


class BackendFactory(Protocol):
    def __call__(
        self,
        spec: ModelSpec,
        model_opt: ModelOption | None = None,
        api_key: str = "",
        *,
        context: BackendContext | None = None,
    ) -> InferenceBackend: ...


ModelDiscoverer = Callable[[ModelSpec, str, float], list[str]]


@dataclass(frozen=True)
class ProviderAdapter:
    """Binds a provider key to its backend factory and optional live model discoverer."""

    factory: BackendFactory
    discover_models: ModelDiscoverer | None = None


def _discover_openai_models(spec: ModelSpec, api_key: str, timeout: float) -> list[str]:
    if not spec.base_url or not api_key:
        return []
    return fetch_openai_models(spec.base_url, api_key, timeout=timeout)


_PROVIDER_ADAPTERS: dict[str, ProviderAdapter] = {
    "colab": ProviderAdapter(factory=ColabBackend),
    "openai": ProviderAdapter(factory=OpenAICompatBackend, discover_models=_discover_openai_models),
}


def register_backend(
    provider: str,
    factory: BackendFactory,
    *,
    discover_models: ModelDiscoverer | None = None,
) -> None:
    """Register a custom inference backend provider adapter."""
    _PROVIDER_ADAPTERS[provider.strip().lower()] = ProviderAdapter(
        factory=factory,
        discover_models=discover_models,
    )


def refresh_provider_models(
    provider_name: str,
    *,
    timeout: float = 8.0,
    raise_on_error: bool = False,
) -> list[ModelOption]:
    """Fetch live model IDs via the provider's registered discoverer and cache them locally."""
    spec = get_model_spec(provider_name)
    if spec is None:
        return []
    adapter = _PROVIDER_ADAPTERS.get(spec.provider)
    if adapter is None or adapter.discover_models is None:
        return list(spec.models)
    api_key = get_api_key(spec.name) if spec.requires_api_key else ""
    if spec.requires_api_key and not api_key:
        return list(spec.models)
    try:
        ids = adapter.discover_models(spec, api_key, timeout)
    except Exception:
        if raise_on_error:
            raise
        return get_cached_provider_models(spec.name)

    if ids:
        write_provider_model_cache(spec.name, ids)
        return [
            spec.find_model(mid) or ModelOption(id=mid, ctx_size=spec.default_ctx_size)
            for mid in ids
        ]
    return get_cached_provider_models(spec.name)


def get_provider_models(provider_name: str, *, refresh: bool = False) -> list[ModelOption]:
    """Return live (when `refresh=True`) or cached models for `provider_name`."""
    spec = get_model_spec(provider_name)
    if spec is None:
        return []
    if refresh and (not spec.requires_api_key or get_api_key(spec.name)):
        return refresh_provider_models(spec.name)
    return get_cached_provider_models(spec.name)


def create_backend(
    model_target: str | None = None,
    *,
    context: BackendContext | None = None,
    session_name: str = "lai",
    remote_dir: str = "/content/lai",
    use_daemon: bool | None = None,
) -> InferenceBackend:
    """Instantiate the requested inference backend uniformly via `MODEL_REGISTRY`."""
    raw = (model_target or get_active_model_name() or DEFAULT_MODEL_NAME).strip()
    if not raw:
        raise ValueError(t("model.none_selected"))
    resolved = resolve_model_target(raw)
    if resolved is None:
        raise ValueError(f"Unknown model `{raw}`.")

    spec, model_opt = resolved
    api_key = ""
    if spec.requires_api_key:
        api_key = get_api_key(spec.name)
        if not api_key:
            raise ValueError(f"Model provider `{spec.name}` requires an API key.")

    adapter = _PROVIDER_ADAPTERS.get(spec.provider)
    if adapter is None:
        raise ValueError(f"Unsupported backend provider `{spec.provider}`.")

    ctx = context or BackendContext(
        session_name=session_name,
        remote_dir=remote_dir,
        use_daemon=use_daemon,
    )
    return adapter.factory(spec, model_opt, api_key, context=ctx)
