"""LLM providers and routing.

Policy (see the Privacy section of README.md):

* Local first. With ``provider = auto`` (the default) only local Ollama is
  used. Cloud providers are added only when ``allow_cloud`` is set, and only
  those with credentials. Naming a cloud provider explicitly (``--provider
  gemini``) is an explicit opt-in to that provider alone.
* Fallback never silently crosses from local to cloud.
* Only transient errors (timeouts, rate limits, 5xx, connection failures) are
  retried, and every request is bounded by one overall deadline.
* Ollama is called through its HTTP API. A missing model is reported with the
  ``ollama pull`` command; OpsPilot never downloads models implicitly.
"""

from __future__ import annotations

import json
import logging
import re
import time
from collections.abc import Callable
from dataclasses import dataclass
from typing import Any, TypeVar

import requests
from pydantic import BaseModel, ValidationError

from opspilot.exceptions import (
    DeadlineExceededError,
    LLMConfigError,
    LLMError,
    LLMParseError,
    LLMProviderUnavailableError,
    LLMRateLimitError,
    LLMResponseError,
    LLMTimeoutError,
)
from opspilot.providers import CATALOG, ProviderInfo, choose_model
from opspilot.redact import redact
from opspilot.settings import CLOUD_PROVIDERS, OpsPilotSettings

log = logging.getLogger("opspilot.llm")

MAX_OUTPUT_TOKENS = 2048
TEMPERATURE = 0.2


class Deadline:
    """Overall time budget for one command."""

    def __init__(self, seconds: float, clock: Callable[[], float] = time.monotonic):
        self.seconds = seconds
        self._clock = clock
        self._end = clock() + seconds

    def remaining(self) -> float:
        return max(0.0, self._end - self._clock())

    def check(self) -> None:
        if self.remaining() <= 0:
            raise DeadlineExceededError(self.seconds)


@dataclass
class ProviderStatus:
    """Whether a provider can be used right now, and why not."""

    name: str
    model: str | None
    is_cloud: bool
    ready: bool
    detail: str

    @property
    def label(self) -> str:
        where = "cloud" if self.is_cloud else "local"
        return f"{self.name} ({self.model or 'no model'}, {where})"


class Provider:
    """Base class for an LLM provider."""

    name = "base"
    is_cloud = True

    def __init__(self, settings: OpsPilotSettings, session: requests.Session):
        self.settings = settings
        self.session = session
        self.model = settings.model_for(self.name)
        self._status: ProviderStatus | None = None

    # -- availability -------------------------------------------------------
    def status(self) -> ProviderStatus:
        if self._status is None:
            ready, detail = self._check()
            self._status = ProviderStatus(
                self.name, self.model, self.is_cloud, ready, detail
            )
        return self._status

    def _check(self) -> tuple[bool, str]:  # pragma: no cover - abstract
        raise NotImplementedError

    # -- completion ---------------------------------------------------------
    def complete(self, system: str, user: str, timeout: float) -> str:
        raise NotImplementedError  # pragma: no cover - abstract

    def _post(
        self, url: str, *, headers: dict[str, str], payload: dict, timeout: float
    ) -> dict[str, Any]:
        try:
            response = self.session.post(
                url, headers=headers, json=payload, timeout=timeout
            )
        except requests.Timeout:
            raise LLMTimeoutError(self.name, timeout) from None
        except requests.ConnectionError as e:
            raise LLMResponseError(
                self.name, f"connection failed: {e.__class__.__name__}", retryable=True
            ) from e
        except requests.RequestException as e:
            raise LLMResponseError(self.name, str(e)) from e

        if response.status_code in (401, 403):
            raise LLMConfigError(
                f"{self.name} rejected the API key (HTTP {response.status_code})",
                _error_message(response) + ". Run 'opspilot setup' to update it.",
            )
        if response.status_code == 402 or _is_quota_exhausted(response):
            raise LLMConfigError(
                self.name,
                f"the account has no credit or quota left "
                f"(HTTP {response.status_code}: {_error_message(response)}). "
                "Add credit with the provider, use a free model, or choose "
                "another provider with 'opspilot setup'.",
            )
        if response.status_code == 429:
            raise LLMRateLimitError(
                self.name, _error_message(response), _retry_after(response)
            )
        if response.status_code >= 400:
            raise LLMResponseError(
                self.name,
                f"HTTP {response.status_code}: {_error_message(response)}",
                retryable=response.status_code >= 500,
            )
        try:
            data = response.json()
        except ValueError:
            raise LLMResponseError(self.name, "response was not JSON") from None
        if not isinstance(data, dict):
            raise LLMResponseError(self.name, "unexpected response shape")
        return data

    def _get(self, url: str, *, headers: dict[str, str], timeout: float = 15) -> Any:
        """GET JSON (used to list models; costs no tokens)."""
        try:
            response = self.session.get(url, headers=headers, timeout=timeout)
        except requests.RequestException as e:
            raise LLMResponseError(
                self.name, f"connection failed: {e.__class__.__name__}", retryable=True
            ) from e
        if response.status_code in (401, 403):
            raise LLMConfigError(
                f"{self.name} rejected the API key (HTTP {response.status_code})",
                _error_message(response),
            )
        if response.status_code >= 400:
            raise LLMResponseError(
                self.name, f"HTTP {response.status_code}: {_error_message(response)}"
            )
        try:
            return response.json()
        except ValueError:
            raise LLMResponseError(self.name, "response was not JSON") from None

    def list_models(self) -> list[str]:
        """Model IDs the provider currently offers (empty if unsupported)."""
        return []

    def verify(self) -> tuple[bool, str]:
        """Check that the provider is usable right now, without spending tokens."""
        status = self.status()
        if not status.ready or not self.is_cloud:
            return status.ready, status.detail
        try:
            models = self.list_models()
        except LLMError as e:
            return False, str(e)
        if models and self.model and self.model not in models:
            return False, (
                f"model '{self.model}' is not offered by {self.name}; "
                f"run 'opspilot setup' or set OPSPILOT_MODEL"
            )
        return True, f"API key works; model {self.model}"

    def _auto_model(self, prefs: tuple[str, ...]) -> tuple[bool, str]:
        """Pick a model from the live list when none is configured."""
        try:
            models = self.list_models()
        except LLMError as e:
            return False, str(e)
        choice = choose_model(models, prefs)
        if not choice:
            return False, (
                f"could not choose a model automatically; set OPSPILOT_MODEL "
                f"(available: {', '.join(models[:8]) or 'none'})"
            )
        self.model = choice
        return True, f"API key configured; model chosen automatically: {choice}"


_MAX_RETRY_AFTER = 60.0


def _error_object(response: requests.Response) -> dict[str, Any]:
    try:
        data = response.json()
    except ValueError:
        return {}
    if isinstance(data, list) and data and isinstance(data[0], dict):
        data = data[0]  # some Google endpoints wrap the error in a list
    err = data.get("error") if isinstance(data, dict) else None
    return err if isinstance(err, dict) else {}


def _is_quota_exhausted(response: requests.Response) -> bool:
    """A 429 that means "no credit or billing", not "slow down" (OpenAI style)."""
    if response.status_code != 429:
        return False
    err = _error_object(response)
    return "insufficient_quota" in (str(err.get("code")), str(err.get("type")))


def _retry_after(response: requests.Response) -> float | None:
    """Seconds to wait from Retry-After, or Gemini's RetryInfo, capped."""
    value: str | None = None
    headers = getattr(response, "headers", None) or {}
    try:
        value = headers.get("Retry-After") or headers.get("retry-after")
    except AttributeError:
        value = None
    if not value:
        for detail in _error_object(response).get("details") or []:
            if isinstance(detail, dict) and detail.get("retryDelay"):
                value = str(detail["retryDelay"]).rstrip("s")
                break
    try:
        seconds = float(value) if value else None
    except ValueError:
        return None  # an HTTP date; fall back to normal backoff
    if seconds is None or seconds < 0:
        return None
    return min(seconds, _MAX_RETRY_AFTER)


def _error_message(response: requests.Response) -> str:
    try:
        data = response.json()
    except ValueError:
        return (response.text or "").strip()[:300] or "no details"
    if isinstance(data, dict):
        err = data.get("error")
        if isinstance(err, dict):
            return str(err.get("message", err))[:300]
        if err:
            return str(err)[:300]
    return str(data)[:300]


class OllamaProvider(Provider):
    name = "ollama"
    is_cloud = False

    @property
    def host(self) -> str:
        return self.settings.ollama_host.rstrip("/")

    def _check(self) -> tuple[bool, str]:
        try:
            response = self.session.get(f"{self.host}/api/tags", timeout=3)
            response.raise_for_status()
            installed = [m.get("name", "") for m in response.json().get("models", [])]
        except (requests.RequestException, ValueError, AttributeError):
            return False, (
                f"Ollama is not reachable at {self.host}. Install it from "
                "https://ollama.com and make sure it is running."
            )
        if not self.model:
            return False, "No Ollama model configured (set OPSPILOT_OLLAMA_MODEL)."
        if not _ollama_has_model(installed, self.model):
            shown = ", ".join(installed) or "none"
            return False, (
                f"Model '{self.model}' is not installed (installed: {shown}). "
                f"Run: ollama pull {self.model}  (or set OPSPILOT_OLLAMA_MODEL)"
            )
        return True, f"running at {self.host}"

    def list_models(self) -> list[str]:
        data = self._get(f"{self.host}/api/tags", headers={}, timeout=3)
        return [m.get("name", "") for m in (data.get("models") or []) if m.get("name")]

    def complete(self, system: str, user: str, timeout: float) -> str:
        data = self._post(
            f"{self.host}/api/generate",
            headers={"Content-Type": "application/json"},
            payload={
                "model": self.model,
                "system": system,
                "prompt": user,
                "stream": False,
                "format": "json",
                "options": {"temperature": TEMPERATURE},
            },
            timeout=timeout,
        )
        text = data.get("response")
        if not isinstance(text, str) or not text.strip():
            raise LLMResponseError(self.name, "empty response")
        return text


_SMALL_MODEL_TAG = re.compile(r":(?:0\.5|1|1\.5|2|3|3\.8)b(?![\w.])")
_SMALL_MODEL_NAMES = {
    "llama3.2",
    "phi3",
    "phi3:mini",
    "phi4-mini",
    "gemma2:2b",
    "gemma3:1b",
}


def small_model_hint(model: str | None) -> str | None:
    """Advice when a local model is likely too small for good diagnoses."""
    if not model:
        return None
    name = model.lower()
    if name.removesuffix(":latest") in _SMALL_MODEL_NAMES or _SMALL_MODEL_TAG.search(
        name
    ):
        return (
            f"'{model}' is a small model; its diagnoses are often vague or wrong on "
            "real projects. For better results use an 8B model, e.g. "
            "'ollama pull llama3' and then --model llama3 "
            "(or set OPSPILOT_OLLAMA_MODEL)."
        )
    return None


def _ollama_has_model(installed: list[str], wanted: str) -> bool:
    for name in installed:
        if name == wanted:
            return True
        if ":" not in wanted and name.split(":", 1)[0] == wanted:
            return True
    return False


class GeminiProvider(Provider):
    name = "gemini"
    info = CATALOG["gemini"]
    api = "https://generativelanguage.googleapis.com/v1beta"

    def _headers(self) -> dict[str, str]:
        key = self.settings.api_key(self.name)
        return {
            "x-goog-api-key": key.get_secret_value() if key else "",
            "Content-Type": "application/json",
        }

    def _check(self) -> tuple[bool, str]:
        if not self.settings.api_key(self.name):
            return False, _missing_key_detail(self.info)
        if not self.model:
            return self._auto_model(self.info.model_prefs)
        return True, "API key configured"

    def list_models(self) -> list[str]:
        data = self._get(f"{self.api}/models?pageSize=200", headers=self._headers())
        return [
            str(m.get("name", "")).removeprefix("models/")
            for m in (data.get("models") or [])
            if "generateContent" in (m.get("supportedGenerationMethods") or [])
        ]

    def complete(self, system: str, user: str, timeout: float) -> str:
        if not self.settings.api_key(self.name):
            raise LLMConfigError(_missing_key_detail(self.info))
        data = self._post(
            f"{self.api}/models/{self.model}:generateContent",
            headers=self._headers(),
            payload={
                "systemInstruction": {"parts": [{"text": system}]},
                "contents": [{"role": "user", "parts": [{"text": user}]}],
                "generationConfig": {
                    "temperature": TEMPERATURE,
                    "maxOutputTokens": MAX_OUTPUT_TOKENS,
                    "responseMimeType": "application/json",
                },
            },
            timeout=timeout,
        )
        try:
            parts = data["candidates"][0]["content"]["parts"]
            text = "".join(p.get("text", "") for p in parts)
        except (KeyError, IndexError, TypeError):
            raise LLMResponseError(self.name, "no candidates in response") from None
        if not text.strip():
            raise LLMResponseError(self.name, "empty response")
        return text


class AnthropicProvider(Provider):
    name = "anthropic"
    info = CATALOG["anthropic"]

    def _headers(self) -> dict[str, str]:
        key = self.settings.api_key(self.name)
        return {
            "x-api-key": key.get_secret_value() if key else "",
            "anthropic-version": "2023-06-01",
            "Content-Type": "application/json",
        }

    def _check(self) -> tuple[bool, str]:
        if not self.settings.api_key(self.name):
            return False, _missing_key_detail(self.info)
        if not self.model:
            return self._auto_model(self.info.model_prefs)
        return True, "API key configured"

    def list_models(self) -> list[str]:
        data = self._get(
            "https://api.anthropic.com/v1/models?limit=100", headers=self._headers()
        )
        return [m["id"] for m in (data.get("data") or []) if m.get("id")]

    def complete(self, system: str, user: str, timeout: float) -> str:
        if not self.settings.api_key(self.name):
            raise LLMConfigError(_missing_key_detail(self.info))
        data = self._post(
            "https://api.anthropic.com/v1/messages",
            headers=self._headers(),
            payload={
                "model": self.model,
                "max_tokens": MAX_OUTPUT_TOKENS,
                "system": system,
                "messages": [{"role": "user", "content": user}],
            },
            timeout=timeout,
        )
        blocks = data.get("content") or []
        text = "".join(
            b.get("text", "")
            for b in blocks
            if isinstance(b, dict) and b.get("type") == "text"
        )
        if not text.strip():
            raise LLMResponseError(self.name, "empty response")
        return text


# Errors that mean "this model/endpoint does not accept an optional parameter";
# the request is then retried once with only the required fields.
_UNSUPPORTED_PARAM = re.compile(
    r"temperature|max_tokens|max_completion_tokens|response_format|json_object|"
    r"unsupported|not support",
    re.I,
)


class OpenAICompatProvider(Provider):
    """Any provider speaking the OpenAI chat completions API (see providers.py)."""

    info: ProviderInfo

    @property
    def base_url(self) -> str:
        if self.info.endpoint_env:
            return self.settings.endpoint(self.name) or ""
        return (self.info.base_url or "").rstrip("/")

    def _headers(self) -> dict[str, str]:
        headers = {"Content-Type": "application/json", **self.info.extra_headers}
        key = self.settings.api_key(self.name)
        if key:
            if self.info.key_header:
                headers[self.info.key_header] = key.get_secret_value()
            else:
                headers["Authorization"] = f"Bearer {key.get_secret_value()}"
        return headers

    def _check(self) -> tuple[bool, str]:
        info = self.info
        if info.endpoint_env and not self.base_url:
            return False, (
                f"{info.endpoint_env} is not set ({info.endpoint_prompt}). "
                "Or run 'opspilot setup'."
            )
        if not info.key_optional and not self.settings.api_key(self.name):
            return False, _missing_key_detail(info)
        if not self.model:
            if not info.lists_models:
                return False, (
                    f"set OPSPILOT_MODEL to {info.model_hint or 'a model ID'}, "
                    "or run 'opspilot setup'"
                )
            return self._auto_model(info.model_prefs)
        return True, self.base_url if info.key_optional else "API key configured"

    def verify(self) -> tuple[bool, str]:
        if self.info.lists_models:
            return super().verify()
        status = self.status()
        if not status.ready:
            return False, status.detail
        return True, (
            f"endpoint and key configured; {self.model} is checked on the first "
            "request ('opspilot setup' sends a test request)"
        )

    def list_models(self) -> list[str]:
        if not self.info.lists_models:
            return []
        data = self._get(f"{self.base_url}/models", headers=self._headers())
        items = data.get("data", []) if isinstance(data, dict) else data
        return [
            str(m["id"]) for m in (items or []) if isinstance(m, dict) and m.get("id")
        ]

    def _payload(self, system: str, user: str, minimal: bool) -> dict:
        payload: dict[str, Any] = {
            "model": self.model,
            "messages": [
                {"role": "system", "content": system},
                {"role": "user", "content": user},
            ],
        }
        if minimal:
            return payload
        if self.info.sampling:
            payload["temperature"] = TEMPERATURE
            payload["max_tokens"] = MAX_OUTPUT_TOKENS
        if self.info.json_mode:
            payload["response_format"] = {"type": "json_object"}
        return payload

    def complete(self, system: str, user: str, timeout: float) -> str:
        status = self.status()  # cached; also resolves an automatic model
        if not status.ready:
            raise LLMConfigError(status.detail)
        url = f"{self.base_url}/chat/completions"
        try:
            data = self._post(
                url,
                headers=self._headers(),
                payload=self._payload(system, user, minimal=False),
                timeout=timeout,
            )
        except LLMResponseError as e:
            if e.retryable or not _UNSUPPORTED_PARAM.search(e.reason):
                raise
            log.debug("%s rejected optional parameters (%s); retrying", self.name, e)
            data = self._post(
                url,
                headers=self._headers(),
                payload=self._payload(system, user, minimal=True),
                timeout=timeout,
            )
        try:
            text = data["choices"][0]["message"]["content"]
        except (KeyError, IndexError, TypeError):
            raise LLMResponseError(self.name, "no choices in response") from None
        if not isinstance(text, str) or not text.strip():
            raise LLMResponseError(self.name, "empty response")
        return text


def _missing_key_detail(info: ProviderInfo) -> str:
    where = f" Get one at {info.key_url}." if info.key_url else ""
    return f"{info.key_env[0]} is not set.{where} Or run 'opspilot setup'."


def _provider_class(info: ProviderInfo) -> type[Provider]:
    if info.kind == "ollama":
        return OllamaProvider
    if info.kind == "gemini":
        return GeminiProvider
    if info.kind == "anthropic":
        return AnthropicProvider
    return type(
        f"{info.name.title()}Provider",
        (OpenAICompatProvider,),
        {"name": info.name, "info": info},
    )


PROVIDERS: dict[str, type[Provider]] = {
    name: _provider_class(info) for name, info in CATALOG.items()
}


def providers_with_keys(settings: OpsPilotSettings) -> list[str]:
    """Cloud providers that have their key (and endpoint, if needed) configured."""
    found = []
    for name in CLOUD_PROVIDERS:
        info = CATALOG[name]
        if info.endpoint_env and not settings.endpoint(name):
            continue
        if info.key_optional or settings.api_key(name):
            found.append(name)
    return found


def permitted_provider_names(settings: OpsPilotSettings) -> list[str]:
    """Providers OpsPilot may send data to under the current settings."""
    if settings.provider != "auto":
        return [settings.provider]
    names = ["ollama"]
    if settings.allow_cloud:
        names += providers_with_keys(settings)
    return names


def make_session() -> requests.Session:
    """HTTP session factory (patched in tests)."""
    return requests.Session()


class LLMRouter:
    """Routes completions to permitted providers with bounded retries."""

    def __init__(
        self,
        settings: OpsPilotSettings,
        *,
        deadline: Deadline | None = None,
        session: requests.Session | None = None,
        notify: Callable[[ProviderStatus], None] | None = None,
        on_wait: Callable[[str, float], None] | None = None,
        sleep: Callable[[float], None] = time.sleep,
    ):
        self.settings = settings
        self._on_wait = on_wait
        self.deadline = deadline or Deadline(settings.deadline)
        self._session = session or make_session()
        self.providers = [
            PROVIDERS[name](settings, self._session)
            for name in permitted_provider_names(settings)
        ]
        self._notify = notify
        self._sleep = sleep
        self.active: ProviderStatus | None = None
        self.request_count = 0
        self.redaction_count = 0

    def statuses(self) -> list[ProviderStatus]:
        return [p.status() for p in self.providers]

    def ready(self) -> bool:
        return any(s.ready for s in self.statuses())

    def unavailable_hint(self) -> str:
        if self.settings.provider == "auto" and not self.settings.allow_cloud:
            keyed = providers_with_keys(self.settings)
            if keyed:
                return (
                    f"Found API keys for: {', '.join(keyed)}. Use one with "
                    f"--provider {keyed[0]}, or run 'opspilot setup' to make it "
                    "your default."
                )
            return (
                "No model is configured. Run 'opspilot setup' to connect a cloud "
                "provider (OpenAI, Anthropic, Gemini, Groq, OpenRouter, ...) or "
                "start Ollama for a local model."
            )
        return "Run 'opspilot doctor' or 'opspilot setup' for details."

    def complete(self, system: str, user: str) -> str:
        """Return raw model text from the first permitted provider that answers.

        The prompt is redacted (see opspilot.redact) before any provider sees it.
        """
        if self.settings.redact:
            user, count = redact(user)
            self.redaction_count += count
        attempts: list[str] = []
        for provider in self.providers:
            status = provider.status()
            if not status.ready:
                attempts.append(f"{status.name}: {status.detail}")
                continue
            if self.active is None or self.active.name != status.name:
                self.active = status
                if self._notify:
                    self._notify(status)
            try:
                return self._complete_with_retries(provider, system, user)
            except DeadlineExceededError:
                raise
            except LLMError as e:
                attempts.append(f"{status.name}: {e}")
                log.debug("provider %s failed: %s", status.name, e)
        raise LLMProviderUnavailableError(attempts, self.unavailable_hint())

    def _complete_with_retries(self, provider: Provider, system: str, user: str) -> str:
        delay = 1.0
        for attempt in range(self.settings.max_retries + 1):
            self.deadline.check()
            timeout = min(
                float(self.settings.request_timeout), self.deadline.remaining()
            )
            started = time.monotonic()
            try:
                self.request_count += 1
                text = provider.complete(system, user, timeout)
                log.debug(
                    "%s answered in %.1fs (prompt %d chars)",
                    provider.name,
                    time.monotonic() - started,
                    len(system) + len(user),
                )
                return text
            except LLMError as e:
                wait = delay
                if isinstance(e, LLMRateLimitError) and e.retry_after is not None:
                    wait = max(delay, e.retry_after)
                can_retry = (
                    e.retryable
                    and attempt < self.settings.max_retries
                    and self.deadline.remaining() > wait
                )
                if not can_retry:
                    raise
                log.debug(
                    "transient error from %s (%s); retrying in %.0fs",
                    provider.name,
                    e,
                    wait,
                )
                if self._on_wait and wait >= 5:
                    self._on_wait(provider.name, wait)
                self._sleep(wait)
                delay *= 2
        raise AssertionError("unreachable")  # pragma: no cover


def parse_json_object(raw: str) -> dict[str, Any]:
    """Extract a JSON object from model output (tolerates code fences/prose)."""
    text = (raw or "").strip()
    candidates = [text]
    if "```" in text:
        for chunk in text.split("```")[1::2]:
            candidates.append(chunk.removeprefix("json").strip())
    start, end = text.find("{"), text.rfind("}")
    if 0 <= start < end:
        candidates.append(text[start : end + 1])
    for candidate in candidates:
        try:
            value = json.loads(candidate)
        except (json.JSONDecodeError, ValueError):
            continue
        if isinstance(value, dict):
            return value
    raise LLMParseError(raw, "no JSON object found")


ModelT = TypeVar("ModelT", bound=BaseModel)


def complete_structured(
    router: LLMRouter, system: str, user: str, schema: type[ModelT]
) -> ModelT:
    """Ask for JSON matching ``schema``; one repair attempt on invalid output."""
    raw = router.complete(system, user)
    try:
        return schema.model_validate(parse_json_object(raw))
    except (LLMParseError, ValidationError) as first_error:
        reason = _short_reason(first_error)
        log.debug("invalid structured output (%s); asking once more", reason)
    repair = (
        f"{user}\n\nYour previous reply could not be used ({reason}). "
        "Reply again with ONLY one JSON object that follows the required format."
    )
    raw = router.complete(system, repair)
    try:
        return schema.model_validate(parse_json_object(raw))
    except (LLMParseError, ValidationError) as e:
        raise LLMParseError(raw, _short_reason(e)) from None


def _short_reason(error: Exception) -> str:
    if isinstance(error, ValidationError):
        first = error.errors()[0]
        loc = ".".join(str(p) for p in first.get("loc", ()))
        return f"field '{loc}': {first.get('msg')}"
    return str(error)[:200]
