"""Provider presets: pure data (base URL and example models). No limits, quotas or prices."""

from __future__ import annotations

from dataclasses import dataclass

from hive.core.errors import ConfigurationError


@dataclass(frozen=True)
class ProviderPreset:
    name: str
    base_url: str
    default_model: str
    example_models: tuple[str, ...]
    free_tier: bool
    key_url: str
    notes: str
    extra_headers: tuple[tuple[str, str], ...] = ()


PRESETS: dict[str, ProviderPreset] = {
    "gemini": ProviderPreset(
        name="gemini",
        base_url="https://generativelanguage.googleapis.com/v1beta/openai",
        default_model="gemini-2.5-flash",
        example_models=("gemini-2.5-flash", "gemini-2.5-flash-lite"),
        free_tier=True, key_url="https://aistudio.google.com/apikey",
        notes="Google AI Studio key. Free tier may use prompts to improve models."),
    "openrouter": ProviderPreset(
        name="openrouter", base_url="https://openrouter.ai/api/v1",
        default_model="meta-llama/llama-3.3-70b-instruct:free",
        example_models=("meta-llama/llama-3.3-70b-instruct:free",
                        "deepseek/deepseek-chat-v3-0324:free"),
        free_tier=True, key_url="https://openrouter.ai/keys",
        notes="Models ending in ':free' cost nothing; the list changes, check openrouter.ai/models.",
        extra_headers=(("X-Title", "Hive AI"),)),
    "groq": ProviderPreset(
        name="groq", base_url="https://api.groq.com/openai/v1",
        default_model="llama-3.3-70b-versatile",
        example_models=("llama-3.3-70b-versatile", "llama-3.1-8b-instant"),
        free_tier=True, key_url="https://console.groq.com/keys",
        notes="Free developer tier with per-minute limits."),
    "deepseek": ProviderPreset(
        name="deepseek", base_url="https://api.deepseek.com/v1",
        default_model="deepseek-chat",
        example_models=("deepseek-chat", "deepseek-reasoner"),
        free_tier=False, key_url="https://platform.deepseek.com/api_keys",
        notes="Low-cost paid API (no permanent free tier)."),
}


def get_preset(name: str) -> ProviderPreset:
    try:
        return PRESETS[name]
    except KeyError:
        raise ConfigurationError(
            f"Unknown preset '{name}'. Known: {', '.join(sorted(PRESETS))}") from None
