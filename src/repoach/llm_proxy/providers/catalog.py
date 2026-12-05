"""The provider catalog — the single source of provider identity.

This leaf module holds the descriptor table that defines every provider
the proxy knows about. :data:`SUPPORTED_PROVIDER_IDS` is **derived** from
it, so adding a provider is one descriptor here (plus a factory and a
client) — never a second hand-maintained id list or enum.

It lives apart from :mod:`providers.registry` (which wires factories and
needs :class:`Settings`) precisely so ``config`` and ``routing`` can
derive the id set without the registry's import cycle: it imports only
:mod:`providers.defaults`, and the ``providers`` package init pulls only
``base`` + ``exceptions``, none of which import ``config``.
"""

from __future__ import annotations

from dataclasses import dataclass
from typing import Literal

from repoach.llm_proxy.providers.defaults import (
    ANTHROPIC_DEFAULT_BASE,
    CEREBRAS_DEFAULT_BASE,
    DEEPSEEK_DEFAULT_BASE,
    GEMINI_DEFAULT_BASE,
    GROQ_DEFAULT_BASE,
    KIMI_DEFAULT_BASE,
    NVIDIA_NIM_DEFAULT_BASE,
    OPENAI_DEFAULT_BASE,
    OPENROUTER_DEFAULT_BASE,
)

ThinkingClass = Literal["reasoner", "hybrid", "non_thinking", "unknown"]

THINKING_CLASSIFICATION: dict[str, ThinkingClass] = {
    "glm-5.2": "hybrid",
    "minimax-m3": "reasoner",
    "qwen3.7-max": "hybrid",
    "deepseek-v4-pro": "hybrid",
    "kimi-k2.6": "reasoner",
    "mistral-medium-3.5": "non_thinking",
    "claude_code/opus": "hybrid",
    "claude_code/sonnet": "hybrid",
    "claude_code/haiku": "hybrid",
    "gemini/gemini-2.5-pro": "reasoner",
}
"""Substring pattern -> thinking class, first match wins (:func:`classify_thinking`).

``gemini/gemini-2.5-pro`` is ``reasoner``: Google's thinking guide
(ai.google.dev/gemini-api/docs/thinking) states Gemini 2.5 Pro cannot turn
thinking off. The pattern keeps its ``gemini/`` provider prefix so it never
classes ``open_router/google/gemini-*`` or ``antigravity/gemini-*`` refs, whose
thinking controls are unmeasured; every other Gemini id stays ``unknown``
(SP-PROXY-GEMINI-PROVIDER D3)."""

TransportType = Literal["openai_chat", "anthropic_messages"]

ANTHROPIC_FIXED_SAMPLING_MODELS: frozenset[str] = frozenset(
    {"claude-opus-5-5", "claude-sonnet-5-5", "claude-haiku-5-5"}
)
"""Anthropic models that reject ``temperature``, ``top_p`` and ``top_k``.

Measured 2026-11-27 on api.anthropic.com: each of these models answers
HTTP 400 ``invalid_request_error`` "`temperature` is deprecated for
this model." for any ``temperature`` value, and the same for ``top_p`` and
``top_k``; the same request without them answers 200. Every reviewer
sends a temperature, so in CI run 45986316427 the proxy turned each
anthropic call into an SSE error event, the failover peek classified it
``output_tokens_zero`` and the breaker quarantined Anthropic for the whole
job. Only measured ids are listed: an unlisted model keeps its sampling
fields, and a new model that rejects them shows up as that same 400.
"""


@dataclass(frozen=True, slots=True)
class ProviderDescriptor:
    """Metadata for building :class:`ProviderConfig` and factory wiring.

    Attributes:
        provider_id: Stable provider identifier (also the
            ``provider/`` prefix in model strings).
        transport_type: Wire-shape used by the upstream
            (``"openai_chat"`` / ``"anthropic_messages"``).
        capabilities: Tuple of capability tags exposed by the
            adapter (``"chat"``, ``"streaming"``, ``"tools"``, …).
        credential_env: Environment-variable name a CLI helper
            should print when credentials are missing.
        credential_url: Documentation URL printed alongside the env
            name to help the user obtain a key.
        credential_attr: When set, the API key is read from this
            attribute on :class:`Settings` (e.g.
            ``"nvidia_nim_api_key"``).
        static_credential: When set, the adapter uses this fixed
            literal instead of an env-driven key — used by local
            providers (LM Studio, llama.cpp).
        default_base_url: Built-in base URL used when no override is
            configured.
        base_url_attr: When set, the base URL is read from this
            :class:`Settings` attribute instead of the default.
        proxy_attr: When set, the HTTP proxy URL is read from this
            :class:`Settings` attribute.
        sampling_fixed_models: Upstream model ids, exact, that reject the
            sampling fields ``temperature``, ``top_p`` and ``top_k``; the
            transport omits those fields from their requests and sends
            every other model's unchanged. Empty for a provider with no
            such model.
    """

    provider_id: str
    transport_type: TransportType
    capabilities: tuple[str, ...]
    credential_env: str | None = None
    credential_url: str | None = None
    credential_attr: str | None = None
    static_credential: str | None = None
    default_base_url: str | None = None
    base_url_attr: str | None = None
    proxy_attr: str | None = None
    sampling_fixed_models: frozenset[str] = frozenset()


PROVIDER_DESCRIPTORS: dict[str, ProviderDescriptor] = {
    "nvidia_nim": ProviderDescriptor(
        provider_id="nvidia_nim",
        transport_type="openai_chat",
        credential_env="NVIDIA_NIM_API_KEY",
        credential_url="https://build.nvidia.com/settings/api-keys",
        credential_attr="nvidia_nim_api_key",
        default_base_url=NVIDIA_NIM_DEFAULT_BASE,
        proxy_attr="nvidia_nim_proxy",
        capabilities=("chat", "streaming", "tools", "thinking", "rate_limit"),
    ),
    "open_router": ProviderDescriptor(
        provider_id="open_router",
        transport_type="anthropic_messages",
        credential_env="OPENROUTER_API_KEY",
        credential_url="https://openrouter.ai/keys",
        credential_attr="open_router_api_key",
        default_base_url=OPENROUTER_DEFAULT_BASE,
        proxy_attr="open_router_proxy",
        capabilities=("chat", "streaming", "tools", "thinking", "native_anthropic"),
    ),
    "claude_code": ProviderDescriptor(
        provider_id="claude_code",
        transport_type="anthropic_messages",
        static_credential="claude-code-oauth",
        capabilities=("chat", "tools", "native_anthropic", "subscription"),
    ),
    "kimi": ProviderDescriptor(
        provider_id="kimi",
        transport_type="openai_chat",
        credential_env="KIMI_API_KEY",
        credential_url="https://platform.moonshot.ai/console/api-keys",
        credential_attr="kimi_api_key",
        default_base_url=KIMI_DEFAULT_BASE,
        capabilities=("chat", "streaming", "tools"),
    ),
    "groq": ProviderDescriptor(
        provider_id="groq",
        transport_type="openai_chat",
        credential_env="GROQ_API_KEY",
        credential_url="https://console.groq.com/keys",
        credential_attr="groq_api_key",
        default_base_url=GROQ_DEFAULT_BASE,
        capabilities=("chat", "streaming", "tools"),
    ),
    "cerebras": ProviderDescriptor(
        provider_id="cerebras",
        transport_type="openai_chat",
        credential_env="CEREBRAS_API_KEY",
        credential_url="https://cloud.cerebras.ai",
        credential_attr="cerebras_api_key",
        default_base_url=CEREBRAS_DEFAULT_BASE,
        capabilities=("chat", "streaming", "tools"),
    ),
    "deepseek": ProviderDescriptor(
        provider_id="deepseek",
        transport_type="openai_chat",
        credential_env="DEEPSEEK_API_KEY",
        credential_url="https://platform.deepseek.com/api_keys",
        credential_attr="deepseek_api_key",
        default_base_url=DEEPSEEK_DEFAULT_BASE,
        capabilities=("chat", "streaming", "tools"),
    ),
    "openai": ProviderDescriptor(
        provider_id="openai",
        transport_type="openai_chat",
        credential_env="OPENAI_API_KEY",
        credential_url="https://platform.openai.com/api-keys",
        credential_attr="openai_api_key",
        default_base_url=OPENAI_DEFAULT_BASE,
        capabilities=("chat", "streaming", "tools"),
    ),
    "anthropic": ProviderDescriptor(
        provider_id="anthropic",
        transport_type="anthropic_messages",
        credential_env="ANTHROPIC_API_KEY",
        credential_url="https://console.anthropic.com/settings/keys",
        credential_attr="anthropic_api_key",
        default_base_url=ANTHROPIC_DEFAULT_BASE,
        capabilities=("chat", "streaming", "tools", "native_anthropic"),
        sampling_fixed_models=ANTHROPIC_FIXED_SAMPLING_MODELS,
    ),
    "openai_compatible": ProviderDescriptor(
        provider_id="openai_compatible",
        transport_type="openai_chat",
        credential_env="OPENAI_COMPATIBLE_API_KEY",
        credential_attr="openai_compatible_api_key",
        base_url_attr="openai_compatible_base_url",
        capabilities=("chat", "streaming", "tools"),
    ),
    "gemini": ProviderDescriptor(
        provider_id="gemini",
        transport_type="openai_chat",
        credential_env="GEMINI_API_KEY",
        credential_url="https://aistudio.google.com/app/api-keys",
        credential_attr="gemini_api_key",
        default_base_url=GEMINI_DEFAULT_BASE,
        base_url_attr="gemini_base_url",
        capabilities=("chat", "streaming", "tools"),
    ),
    "antigravity": ProviderDescriptor(
        provider_id="antigravity",
        transport_type="anthropic_messages",
        static_credential="antigravity-cli",
        capabilities=("chat", "tools", "native_anthropic", "subscription"),
    ),
}


SUPPORTED_PROVIDER_IDS: tuple[str, ...] = tuple(PROVIDER_DESCRIPTORS)


def classify_thinking(model_id: str) -> ThinkingClass:
    """Return the thinking class for ``model_id`` by substring family matching.

    Iterates :data:`THINKING_CLASSIFICATION` in insertion order; the first
    pattern that is a substring of ``model_id`` wins. Returns ``"unknown"``
    when no pattern matches.

    Args:
        model_id: A provider-prefixed or bare model identifier (e.g.
            ``"nvidia_nim/z-ai/glm-5.2"`` or ``"minimaxai/minimax-m3"``).

    Returns:
        The resolved :data:`ThinkingClass`.
    """
    for pattern, thinking_class in THINKING_CLASSIFICATION.items():
        if pattern in model_id:
            return thinking_class
    return "unknown"
