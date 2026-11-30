"""OpsPilot configuration (single source of truth).

Settings are read, in order of precedence, from:

1. Command-line flags (applied by the CLI as overrides)
2. Environment variables (``OPSPILOT_*``; provider API keys also accept their
   conventional names such as ``GOOGLE_API_KEY``)
3. The user config file: ``$OPSPILOT_CONFIG_FILE`` or
   ``~/.config/opspilot/config.env`` (dotenv syntax)

OpsPilot deliberately does NOT read the analyzed project's ``.env`` file into
its own configuration or process environment: a repository you are debugging
must not be able to change where OpsPilot sends data or which proxy/CA it
trusts.
"""

from __future__ import annotations

import os
from pathlib import Path

from dotenv import dotenv_values
from pydantic import (
    AliasChoices,
    Field,
    PrivateAttr,
    SecretStr,
    ValidationError,
    field_validator,
)
from pydantic_settings import BaseSettings, SettingsConfigDict

from opspilot.exceptions import OpsPilotError
from opspilot.providers import (
    CATALOG,
    CLOUD_PROVIDER_NAMES,
    PROVIDER_NAMES,
    normalize_endpoint,
)

CLOUD_PROVIDERS = CLOUD_PROVIDER_NAMES


class ConfigError(OpsPilotError):
    """Invalid OpsPilot configuration (flags, environment or config file)."""


def user_config_file() -> Path:
    """Location of the user-level config file."""
    override = os.environ.get("OPSPILOT_CONFIG_FILE")
    if override:
        return Path(override).expanduser()
    return Path.home() / ".config" / "opspilot" / "config.env"


class OpsPilotSettings(BaseSettings):
    """All user-configurable settings."""

    model_config = SettingsConfigDict(
        env_prefix="OPSPILOT_",
        env_file_encoding="utf-8",
        case_sensitive=False,
        extra="ignore",
        # Allow OpsPilotSettings(google_api_key=...) as well as the env aliases;
        # older pydantic-settings releases only accept the alias otherwise.
        populate_by_name=True,
    )

    # Provider selection
    provider: str = Field(
        default="auto",
        description=(
            "LLM provider (see opspilot.providers.CATALOG). 'auto' uses local "
            "Ollama only, plus cloud providers with configured keys when "
            "allow_cloud is true. Naming a cloud provider explicitly counts as "
            "opting in to it."
        ),
    )
    model: str | None = Field(
        default=None, description="Model override for the selected provider"
    )
    allow_cloud: bool = Field(
        default=False,
        description="Allow 'auto' mode to fall back to cloud providers",
    )

    # Provider details
    ollama_host: str = Field(default="http://localhost:11434")
    ollama_model: str = Field(default="llama3")
    gemini_model: str | None = Field(
        default=None, description="Gemini model (default: chosen from the live list)"
    )
    anthropic_model: str = Field(default="claude-haiku-5-5")
    openrouter_model: str | None = Field(
        default=None,
        description="OpenRouter model (default: a free model from the live list)",
    )
    custom_base_url: str | None = Field(
        default=None,
        description="Base URL of a custom OpenAI-compatible endpoint (.../v1)",
    )

    google_api_key: SecretStr | None = Field(
        default=None,
        validation_alias=AliasChoices(
            "OPSPILOT_GOOGLE_API_KEY", "GOOGLE_API_KEY", "GEMINI_API_KEY"
        ),
    )
    openrouter_api_key: SecretStr | None = Field(
        default=None,
        validation_alias=AliasChoices(
            "OPSPILOT_OPENROUTER_API_KEY", "OPENROUTER_API_KEY"
        ),
    )
    anthropic_api_key: SecretStr | None = Field(
        default=None,
        validation_alias=AliasChoices(
            "OPSPILOT_ANTHROPIC_API_KEY", "ANTHROPIC_API_KEY"
        ),
    )

    # Limits
    request_timeout: int = Field(
        default=120, ge=1, description="Timeout for a single LLM request (seconds)"
    )
    deadline: int = Field(
        default=300, ge=1, description="Total time budget for one command (seconds)"
    )
    max_retries: int = Field(
        default=2, ge=0, le=5, description="Retries for transient LLM errors"
    )
    build_timeout: int = Field(
        default=300, ge=1, description="Time limit for --build-cmd (seconds)"
    )

    # Privacy
    redact: bool = Field(
        default=True, description="Redact likely secrets before sending to an LLM"
    )

    # Values from the user config file, for keys that are not declared fields
    # (e.g. GROQ_API_KEY). Filled in by get_settings().
    _file_values: dict[str, str] = PrivateAttr(default_factory=dict)

    @field_validator("provider", mode="before")
    @classmethod
    def _known_provider(cls, value):
        name = str(value or "auto").strip().lower()
        if name != "auto" and name not in PROVIDER_NAMES:
            raise ValueError(
                f"unknown provider '{value}'. Choose one of: auto, "
                + ", ".join(PROVIDER_NAMES)
            )
        return name

    def api_key(self, provider: str) -> SecretStr | None:
        """API key for a provider: its standard env var(s), then the config file."""
        declared = {
            "gemini": self.google_api_key,
            "openrouter": self.openrouter_api_key,
            "anthropic": self.anthropic_api_key,
        }.get(provider)
        if declared:
            return declared
        info = CATALOG.get(provider)
        if info is None:
            return None
        names = list(info.key_env) + [f"OPSPILOT_{n}" for n in info.key_env]
        for name in names:
            value = os.environ.get(name) or self._file_values.get(name)
            if value and value.strip():
                return SecretStr(value.strip())
        return None

    def endpoint(self, provider: str) -> str | None:
        """Per-user API URL (custom gateway, Azure resource), normalised."""
        info = CATALOG.get(provider)
        if info is None or not info.endpoint_env:
            return None
        value = self.custom_base_url if provider == "custom" else None
        names = [info.endpoint_env]
        if not info.endpoint_env.startswith("OPSPILOT_"):
            names.append(f"OPSPILOT_{info.endpoint_env}")
        for name in names:
            if value and value.strip():
                break
            value = os.environ.get(name) or self._file_values.get(name)
        if not value or not value.strip():
            return None
        return normalize_endpoint(info, value)

    @property
    def primary_provider(self) -> str:
        """The provider tried first: the explicit one, or Ollama in auto mode."""
        return "ollama" if self.provider == "auto" else self.provider

    def model_for(self, provider: str) -> str | None:
        """Model to use for a provider. ``model`` overrides only the primary one."""
        if self.model and provider == self.primary_provider:
            return self.model
        configured = {
            "ollama": self.ollama_model,
            "gemini": self.gemini_model,
            "anthropic": self.anthropic_model,
            "openrouter": self.openrouter_model,
        }.get(provider)
        if configured:
            return configured
        info = CATALOG.get(provider)
        return info.default_model if info else None


def get_settings(**overrides) -> OpsPilotSettings:
    """Load settings from env and the user config file, applying overrides.

    Raises ConfigError with a readable message for invalid values.
    """
    clean = {k: v for k, v in overrides.items() if v is not None}
    config_file = user_config_file()
    env_file = config_file if config_file.is_file() else None
    try:
        settings = OpsPilotSettings(_env_file=env_file, **clean)
    except ValidationError as e:
        first = e.errors()[0]
        field_name = ".".join(str(p) for p in first.get("loc", ())) or "setting"
        message = str(first.get("msg", "invalid value")).removeprefix("Value error, ")
        raise ConfigError(f"Invalid {field_name}: {message}") from None
    if env_file:
        settings._file_values = {
            k: v for k, v in dotenv_values(env_file).items() if v is not None
        }
    return settings
