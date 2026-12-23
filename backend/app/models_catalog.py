"""The models a run may use: one list for validation, routing and the UI.

`provider` is the backend that serves the model (it picks the API key and
endpoint); `group` is how the UI labels it. `tier` "free" models are the only
ones the Free plan may use.

Checked on 2026-12-20 with a tool-calling request (the agents need tools):
the free NVIDIA and listed Gemini models answered. Removed: gemini-2.5-flash
and gemini-2.5-flash-lite (404, retired), gemini-3.1-flash-lite-preview
(replaced by gemini-3.1-flash-lite), nvidia/nemotron-3-ultra-550b-a55b and
nemotron-3 super/nano (retired or no longer served), z-ai/glm-4.5-air (the
paid OpenRouter model, not the free one). OpenAI, Anthropic and xAI models
could not be checked (no keys on this server); they are only offered when
their key is set.
"""

from __future__ import annotations

import os

MODELS: tuple[dict, ...] = (
    # Free plan: NVIDIA's free API.
    {
        "id": "nvidia/nemotron-3.5-super-vl-120b-a12b",
        "label": "NVIDIA Nemotron 3.5 Super 120B (free)",
        "group": "NVIDIA",
        "provider": "nvidia",
        "tier": "free",
    },
    {
        "id": "nvidia/nemotron-3.5-lightning-30b-a3b",
        "label": "NVIDIA Nemotron 3.5 Lightning 30B - Fast (free)",
        "group": "NVIDIA",
        "provider": "nvidia",
        "tier": "free",
    },
    # Google
    {"id": "gemini-3.5-flash", "label": "Gemini 3.5 Flash - Fast, capable", "group": "Google", "provider": "google", "tier": "pro"},
    {"id": "gemini-3.5-flash-lite", "label": "Gemini 3.5 Flash Lite - Fastest, low-cost", "group": "Google", "provider": "google", "tier": "pro"},
    {"id": "gemini-3.1-flash-lite", "label": "Gemini 3.1 Flash Lite - Cost-efficient", "group": "Google", "provider": "google", "tier": "pro"},
    {"id": "gemini-3-flash-preview", "label": "Gemini 3 Flash (preview)", "group": "Google", "provider": "google", "tier": "pro"},
    # OpenAI
    {"id": "gpt-5-mini", "label": "GPT-5 Mini - Balanced speed, cost, and capability", "group": "OpenAI", "provider": "openai", "tier": "pro"},
    {"id": "gpt-5-nano", "label": "GPT-5 Nano - High-throughput, simple tasks", "group": "OpenAI", "provider": "openai", "tier": "pro"},
    {"id": "gpt-5.4", "label": "GPT-5.4 - Latest frontier, 1M context", "group": "OpenAI", "provider": "openai", "tier": "pro"},
    {"id": "gpt-4.1", "label": "GPT-4.1 - Smartest non-reasoning model", "group": "OpenAI", "provider": "openai", "tier": "pro"},
    # Anthropic
    {"id": "claude-sonnet-4-6", "label": "Claude Sonnet 4.6 - Best speed and intelligence balance", "group": "Anthropic", "provider": "anthropic", "tier": "pro"},
    {"id": "claude-haiku-4-5", "label": "Claude Haiku 4.5 - Fast, near-instant responses", "group": "Anthropic", "provider": "anthropic", "tier": "pro"},
    {"id": "claude-sonnet-4-5", "label": "Claude Sonnet 4.5 - Agents and coding", "group": "Anthropic", "provider": "anthropic", "tier": "pro"},
    # xAI
    {"id": "grok-4-1-fast-non-reasoning", "label": "Grok 4.1 Fast (Non-Reasoning) - Speed optimized, 2M ctx", "group": "xAI", "provider": "xai", "tier": "pro"},
    {"id": "grok-4-fast-non-reasoning", "label": "Grok 4 Fast (Non-Reasoning) - Speed optimized", "group": "xAI", "provider": "xai", "tier": "pro"},
    {"id": "grok-4-1-fast-reasoning", "label": "Grok 4.1 Fast (Reasoning) - High-performance, 2M ctx", "group": "xAI", "provider": "xai", "tier": "pro"},
    # Ollama (local server)
    {"id": "qwen3:latest", "label": "Qwen3:latest (8B, local)", "group": "Ollama", "provider": "ollama", "tier": "pro"},
    {"id": "gpt-oss:latest", "label": "GPT-OSS:latest (20B, local)", "group": "Ollama", "provider": "ollama", "tier": "pro"},
    {"id": "glm-4.7-flash:latest", "label": "GLM-4.7-Flash:latest (30B, local)", "group": "Ollama", "provider": "ollama", "tier": "pro"},
)

MODEL_IDS = frozenset(m["id"] for m in MODELS)
PROVIDER_FOR: dict[str, str] = {m["id"]: m["provider"] for m in MODELS}
FREE_MODEL_IDS = frozenset(m["id"] for m in MODELS if m["tier"] == "free")

# Used when a request names no model for a slot. Both are free, so any plan can run them.
DEFAULT_QUICK_MODEL = "nvidia/nemotron-3.5-lightning-30b-a3b"
DEFAULT_DEEP_MODEL = "nvidia/nemotron-3.5-super-vl-120b-a12b"

# Environment variables that hold each provider's API key (any one will do).
PROVIDER_KEY_ENV: dict[str, tuple[str, ...]] = {
    "openai": ("OPENAI_API_KEY",),
    "anthropic": ("ANTHROPIC_API_KEY",),
    "google": ("GOOGLE_API_KEY", "GEMINI_API_KEY"),
    "xai": ("XAI_API_KEY",),
    "nvidia": ("NVIDIA_API_KEY",),
    "openrouter": ("OPENROUTER_API_KEY",),
    "ollama": (),
}


def has_key(provider: str) -> bool:
    envs = PROVIDER_KEY_ENV.get(provider, ())
    return not envs or any(os.environ.get(e) for e in envs)


def available_models() -> list[dict]:
    """Models whose provider has an API key on this server, for the UI."""
    return [
        {"id": m["id"], "label": m["label"], "provider": m["group"], "tier": m["tier"]}
        for m in MODELS
        if has_key(m["provider"])
    ]
