"""Catalog of supported LLM providers (data only, no network code).

Most hosted providers expose the OpenAI-compatible chat completions API, so
adding one is usually a single entry here. ``custom`` covers any other
OpenAI-compatible endpoint (company gateways, LiteLLM, vLLM, LM Studio...).
"""

from __future__ import annotations

import re
from dataclasses import dataclass, field


@dataclass(frozen=True)
class ProviderInfo:
    name: str
    label: str
    kind: str  # "openai" (OpenAI-compatible), "gemini", "anthropic", "ollama"
    is_cloud: bool = True
    base_url: str | None = None
    key_env: tuple[str, ...] = ()
    key_url: str | None = None
    # Regexes tried in order to pick a model from the provider's live list
    # when none is configured. The newest-looking match wins.
    model_prefs: tuple[str, ...] = ()
    default_model: str | None = None
    extra_headers: dict[str, str] = field(default_factory=dict)
    note: str = ""
    # Providers whose URL is per user (custom gateways, Azure resources) read
    # it from this variable; the matching suffix is appended when missing.
    endpoint_env: str | None = None
    endpoint_prompt: str = "API base URL"
    endpoint_suffix: str = ""
    # Header carrying the key; None means "Authorization: Bearer <key>".
    key_header: str | None = None
    key_optional: bool = False
    # Whether the API lists models (GET /models) and accepts JSON mode and
    # temperature/max_tokens. Unsupported ones are simply not sent.
    lists_models: bool = True
    json_mode: bool = True
    sampling: bool = True
    # What OPSPILOT_MODEL means for this provider, when it is not a model ID.
    model_hint: str = ""


_ENTRIES: dict[str, ProviderInfo] = {
    p.name: p
    for p in [
        ProviderInfo(
            "ollama",
            "Ollama (local, private)",
            "ollama",
            is_cloud=False,
            key_url="https://ollama.com/download",
        ),
        ProviderInfo(
            "openai",
            "OpenAI",
            "openai",
            base_url="https://api.openai.com/v1",
            # Newer OpenAI models only accept their default temperature and count
            # reasoning in the token limit, so neither is sent.
            sampling=False,
            key_env=("OPENAI_API_KEY",),
            key_url="https://platform.openai.com/api-keys",
            model_prefs=(r"^gpt-[\d.]+-mini$", r"^gpt-[\d.o]+-mini$", r"^gpt-[\d.o]+$"),
        ),
        ProviderInfo(
            "anthropic",
            "Anthropic (Claude)",
            "anthropic",
            key_env=("ANTHROPIC_API_KEY",),
            key_url="https://console.anthropic.com/settings/keys",
            model_prefs=(r"haiku", r"sonnet"),
            default_model="claude-haiku-5-5",
        ),
        ProviderInfo(
            "gemini",
            "Google Gemini",
            "gemini",
            key_env=("GOOGLE_API_KEY", "GEMINI_API_KEY"),
            key_url="https://aistudio.google.com/apikey",
            model_prefs=(
                r"^gemini-[\d.]+-flash$",
                r"^gemini-[\d.]+-flash",
                r"^gemini-[\d.]+-pro$",
            ),
        ),
        ProviderInfo(
            "groq",
            "Groq",
            "openai",
            base_url="https://api.groq.com/openai/v1",
            key_env=("GROQ_API_KEY",),
            key_url="https://console.groq.com/keys",
            model_prefs=(r"llama.*70b", r"gpt-oss-120b", r"llama", r"qwen"),
        ),
        ProviderInfo(
            "deepseek",
            "DeepSeek",
            "openai",
            base_url="https://api.deepseek.com/v1",
            key_env=("DEEPSEEK_API_KEY",),
            key_url="https://platform.deepseek.com/api_keys",
            model_prefs=(r"^deepseek-chat$", r"deepseek"),
        ),
        ProviderInfo(
            "mistral",
            "Mistral",
            "openai",
            base_url="https://api.mistral.ai/v1",
            key_env=("MISTRAL_API_KEY",),
            key_url="https://console.mistral.ai/api-keys",
            model_prefs=(
                r"^mistral-small-latest$",
                r"^mistral-medium-latest$",
                r"^mistral-large-latest$",
            ),
        ),
        ProviderInfo(
            "xai",
            "xAI (Grok)",
            "openai",
            base_url="https://api.x.ai/v1",
            key_env=("XAI_API_KEY",),
            key_url="https://console.x.ai",
            model_prefs=(r"^grok-[\d.]+-mini", r"^grok-[\d.]+"),
        ),
        ProviderInfo(
            "together",
            "Together AI",
            "openai",
            base_url="https://api.together.xyz/v1",
            key_env=("TOGETHER_API_KEY",),
            key_url="https://api.together.ai/settings/api-keys",
            model_prefs=(r"llama-3\.3-70b-instruct", r"70b.*instruct", r"instruct"),
        ),
        ProviderInfo(
            "fireworks",
            "Fireworks AI",
            "openai",
            base_url="https://api.fireworks.ai/inference/v1",
            key_env=("FIREWORKS_API_KEY",),
            key_url="https://fireworks.ai/account/api-keys",
            model_prefs=(r"llama-v3p3-70b-instruct", r"70b.*instruct", r"instruct"),
        ),
        ProviderInfo(
            "openrouter",
            "OpenRouter (many models, one key)",
            "openai",
            base_url="https://openrouter.ai/api/v1",
            key_env=("OPENROUTER_API_KEY",),
            key_url="https://openrouter.ai/keys",
            model_prefs=(
                r"llama-3\.3-70b-instruct:free$",
                r"deepseek.*:free$",
                r":free$",
            ),
            extra_headers={
                "HTTP-Referer": "https://github.com/choudharikiranv15/OpsPilot-AI",
                "X-Title": "OpsPilot",
            },
            json_mode=False,  # not supported by every routed model
        ),
        ProviderInfo(
            "azure",
            "Azure OpenAI (Azure AI Foundry)",
            "openai",
            key_env=("AZURE_OPENAI_API_KEY",),
            key_url="https://portal.azure.com",
            endpoint_env="AZURE_OPENAI_ENDPOINT",
            endpoint_prompt=(
                "Azure OpenAI endpoint (e.g. https://YOUR-RESOURCE.openai.azure.com)"
            ),
            endpoint_suffix="/openai/v1",
            key_header="api-key",
            lists_models=False,  # the v1 API has no deployment listing
            sampling=False,  # deployments may be reasoning models
            model_hint="your deployment name",
            note="The key and endpoint are on your Azure OpenAI resource, under "
            "'Keys and Endpoint'.",
        ),
        ProviderInfo(
            "huggingface",
            "Hugging Face Inference Providers",
            "openai",
            base_url="https://router.huggingface.co/v1",
            key_env=("HF_TOKEN",),
            key_url="https://huggingface.co/settings/tokens",
            model_prefs=(
                r"^deepseek-ai/DeepSeek-V\d",
                r"Llama-3\.3-70B-Instruct",
                r"Qwen.*-Instruct",
            ),
            json_mode=False,  # not documented for the router
            note="Use a fine-grained token with the 'Make calls to Inference "
            "Providers' permission. Requires Hugging Face credits or PRO.",
        ),
        ProviderInfo(
            "custom",
            "Custom OpenAI-compatible endpoint",
            "openai",
            key_env=("OPSPILOT_CUSTOM_API_KEY",),
            endpoint_env="OPSPILOT_CUSTOM_BASE_URL",
            endpoint_prompt="API base URL (OpenAI-compatible, ending in /v1)",
            key_optional=True,
            json_mode=False,
            note="For example a LiteLLM or vLLM server, LM Studio, or a company "
            "gateway.",
        ),
    ]
}

# Menu and fallback order: hosted providers first, local Ollama last.
_ORDER = (
    "openai",
    "anthropic",
    "gemini",
    "groq",
    "openrouter",
    "deepseek",
    "mistral",
    "xai",
    "together",
    "fireworks",
    "azure",
    "huggingface",
    "custom",
    "ollama",
)
CATALOG: dict[str, ProviderInfo] = {name: _ENTRIES[name] for name in _ORDER}
assert set(CATALOG) == set(_ENTRIES)

PROVIDER_NAMES = tuple(CATALOG)
CLOUD_PROVIDER_NAMES = tuple(n for n, p in CATALOG.items() if p.is_cloud)

# Model IDs that are never chat models.
_NON_CHAT = re.compile(
    r"embed|whisper|tts|dall-e|image|audio|realtime|transcribe|moderation|"
    r"guard|rerank|search|vision-preview|-live|computer-use|codex",
    re.I,
)
_DATED = re.compile(r"\d{4}-?\d{2}-?\d{2}|-\d{4}$|preview|exp", re.I)


def normalize_endpoint(info: ProviderInfo, url: str) -> str:
    """Trim a user-supplied endpoint and add the provider's API path if missing."""
    url = url.strip().rstrip("/")
    suffix = info.endpoint_suffix
    if suffix and not url.endswith(suffix):
        head = suffix.rsplit("/", 1)[0]  # "/openai" for "/openai/v1"
        url = url + "/v1" if head and url.endswith(head) else url + suffix
    return url


def choose_model(model_ids: list[str], prefs: tuple[str, ...]) -> str | None:
    """Pick a sensible chat model from a provider's live model list."""
    chat = [m for m in model_ids if m and not _NON_CHAT.search(m)]
    if not chat:
        return None
    for pattern in prefs:
        regex = re.compile(pattern, re.I)
        matches = [m for m in chat if regex.search(m)]
        if matches:
            stable = [m for m in matches if not _DATED.search(m)] or matches
            return max(stable, key=_natural_key)
    return None


def _natural_key(text: str) -> list:
    """Sort key that compares embedded numbers numerically (gpt-5 > gpt-4.1)."""
    return [
        (0, int(part)) if part.isdigit() else (1, part.lower())
        for part in re.split(r"(\d+)", text)
    ]
