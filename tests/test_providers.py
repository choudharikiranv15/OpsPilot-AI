"""Tests for cloud providers: catalog, OpenAI-compatible APIs, key lookup."""

from __future__ import annotations

import json

import pytest
from typer.testing import CliRunner

from opspilot.cli import app
from opspilot.exceptions import LLMProviderUnavailableError
from opspilot.llm import PROVIDERS, LLMRouter, providers_with_keys
from opspilot.providers import CATALOG, choose_model
from opspilot.settings import OpsPilotSettings
from tests.test_llm import PROVIDER_KEY_VARS, FakeResponse, FakeSession

ALL_KEY_VARS = PROVIDER_KEY_VARS + tuple(
    var for info in CATALOG.values() for var in info.key_env
)


@pytest.fixture(autouse=True)
def _no_keys(monkeypatch: pytest.MonkeyPatch) -> None:
    for var in ALL_KEY_VARS:
        monkeypatch.delenv(var, raising=False)
        monkeypatch.delenv(f"OPSPILOT_{var}", raising=False)


def settings(**kwargs) -> OpsPilotSettings:
    return OpsPilotSettings(_env_file=None, **kwargs)


def chat_reply(text: str = '{"ok": true}') -> FakeResponse:
    return FakeResponse(200, {"choices": [{"message": {"content": text}}]})


def models(*ids: str) -> FakeResponse:
    return FakeResponse(200, {"data": [{"id": i} for i in ids]})


# --- model choice ------------------------------------------------------------------


def test_choose_model_prefers_newest_stable_chat_model() -> None:
    ids = [
        "gpt-4o-mini",
        "gpt-4.1-mini",
        "gpt-5-mini",
        "gpt-5-mini-2025-08-07",
        "text-embedding-3-small",
        "whisper-1",
    ]
    assert choose_model(ids, CATALOG["openai"].model_prefs) == "gpt-5-mini"


def test_choose_model_none_when_nothing_matches() -> None:
    assert choose_model(["text-embedding-3-small"], (r"gpt",)) is None


def test_every_catalog_entry_has_a_provider_class() -> None:
    assert set(PROVIDERS) == set(CATALOG)
    for name, info in CATALOG.items():
        if info.kind == "openai":
            assert info.base_url or info.endpoint_env, name
            assert info.key_env and (info.key_url or info.key_optional), name


# --- OpenAI-compatible requests -------------------------------------------------------


def test_openai_uses_standard_key_and_auto_model(monkeypatch) -> None:
    monkeypatch.setenv("OPENAI_API_KEY", "sk-real")
    session = FakeSession()
    session.get_routes["api.openai.com/v1/models"] = models("gpt-4o-mini", "gpt-5-mini")
    session.queue.append(chat_reply())
    router = LLMRouter(settings(provider="openai"), session=session)
    assert router.complete("SYS mentions JSON", "USER") == '{"ok": true}'
    sent = session.posts[0]
    assert sent["url"] == "https://api.openai.com/v1/chat/completions"
    assert sent["headers"]["Authorization"] == "Bearer sk-real"
    body = sent["json"]
    assert body["model"] == "gpt-5-mini"
    assert body["messages"][0] == {"role": "system", "content": "SYS mentions JSON"}
    assert body["response_format"] == {"type": "json_object"}
    assert "temperature" not in body and "max_tokens" not in body


def test_groq_sends_sampling_parameters(monkeypatch) -> None:
    monkeypatch.setenv("GROQ_API_KEY", "gsk")
    session = FakeSession()
    session.queue.append(chat_reply())
    router = LLMRouter(
        settings(provider="groq", model="llama-3.3-70b"), session=session
    )
    router.complete("s", "u")
    body = session.posts[0]["json"]
    assert session.posts[0]["url"] == "https://api.groq.com/openai/v1/chat/completions"
    assert body["temperature"] == 0.2 and body["max_tokens"] == 2048


def test_unsupported_optional_parameters_are_dropped_once(monkeypatch) -> None:
    monkeypatch.setenv("DEEPSEEK_API_KEY", "k")
    session = FakeSession()
    session.queue += [
        FakeResponse(400, {"error": {"message": "response_format is not supported"}}),
        chat_reply(),
    ]
    router = LLMRouter(
        settings(provider="deepseek", model="deepseek-chat"), session=session
    )
    assert router.complete("s", "u") == '{"ok": true}'
    assert "response_format" in session.posts[0]["json"]
    assert set(session.posts[1]["json"]) == {"model", "messages"}


def test_custom_endpoint_without_key(monkeypatch) -> None:
    session = FakeSession()
    session.queue.append(chat_reply())
    router = LLMRouter(
        settings(
            provider="custom",
            custom_base_url="http://gateway.internal:4000/v1/",
            model="team-model",
        ),
        session=session,
    )
    router.complete("s", "u")
    sent = session.posts[0]
    assert sent["url"] == "http://gateway.internal:4000/v1/chat/completions"
    assert "Authorization" not in sent["headers"]


def test_custom_endpoint_requires_base_url() -> None:
    router = LLMRouter(settings(provider="custom"), session=FakeSession())
    assert not router.ready()
    assert "OPSPILOT_CUSTOM_BASE_URL" in router.statuses()[0].detail


def test_missing_key_detail_names_variable_and_signup_url() -> None:
    router = LLMRouter(settings(provider="mistral"), session=FakeSession())
    detail = router.statuses()[0].detail
    assert "MISTRAL_API_KEY is not set" in detail
    assert "console.mistral.ai" in detail and "opspilot setup" in detail


def test_rejected_key_is_reported_by_verify(monkeypatch) -> None:
    monkeypatch.setenv("XAI_API_KEY", "bad")
    session = FakeSession()
    session.get_routes["api.x.ai/v1/models"] = FakeResponse(
        401, {"error": {"message": "Incorrect API key"}}
    )
    provider = PROVIDERS["xai"](settings(provider="xai", model="grok-4"), session)
    ok, detail = provider.verify()
    assert not ok
    assert "rejected the API key" in detail


def test_verify_flags_model_the_provider_does_not_offer(monkeypatch) -> None:
    monkeypatch.setenv("TOGETHER_API_KEY", "k")
    session = FakeSession()
    session.get_routes["api.together.xyz/v1/models"] = FakeResponse(
        200, [{"id": "meta-llama/Llama-3.3-70B-Instruct-Turbo"}]
    )
    provider = PROVIDERS["together"](
        settings(provider="together", model="old-model"), session
    )
    ok, detail = provider.verify()
    assert not ok and "not offered" in detail


# --- keys and provider selection -------------------------------------------------------


def test_key_from_config_file_values() -> None:
    s = settings(provider="groq")
    s._file_values = {"GROQ_API_KEY": "from-file"}
    assert s.api_key("groq").get_secret_value() == "from-file"


def test_opspilot_prefixed_key_variable(monkeypatch) -> None:
    monkeypatch.setenv("OPSPILOT_FIREWORKS_API_KEY", "fw")
    assert settings().api_key("fireworks").get_secret_value() == "fw"


def test_auto_mode_with_allow_cloud_uses_any_keyed_provider(monkeypatch) -> None:
    monkeypatch.setenv("OPENAI_API_KEY", "k")
    monkeypatch.setenv("GROQ_API_KEY", "k")
    s = settings(allow_cloud=True)
    assert providers_with_keys(s) == ["openai", "groq"]
    assert [p.name for p in LLMRouter(s, session=FakeSession()).providers] == [
        "ollama",
        "openai",
        "groq",
    ]


def test_hint_points_to_detected_key(monkeypatch) -> None:
    monkeypatch.setenv("OPENAI_API_KEY", "k")
    router = LLMRouter(settings(), session=FakeSession(ollama_up=False))
    hint = router.unavailable_hint()
    assert "Found API keys for: openai" in hint and "--provider openai" in hint


def test_unknown_provider_is_a_clean_cli_error(tmp_path, monkeypatch) -> None:
    monkeypatch.setenv("OPSPILOT_CONFIG_FILE", str(tmp_path / "none.env"))
    monkeypatch.chdir(tmp_path)
    result = CliRunner().invoke(app, ["analyze", "--provider", "chatgpt"])
    assert result.exit_code == 2
    assert "unknown provider 'chatgpt'" in result.stderr
    assert "openai" in result.stderr
    assert "Traceback" not in result.output


def test_provider_names_are_case_insensitive() -> None:
    assert settings(provider="OpenAI").provider == "openai"


def test_api_keys_never_appear_in_json_output(tmp_path, monkeypatch) -> None:
    monkeypatch.setenv("OPENAI_API_KEY", "sk-very-secret-value")
    monkeypatch.setenv("OPSPILOT_CONFIG_FILE", str(tmp_path / "none.env"))
    monkeypatch.chdir(tmp_path)
    session = FakeSession()
    session.queue += [chat_reply(json.dumps({"summary": "", "hypotheses": []}))]
    monkeypatch.setattr("opspilot.llm.make_session", lambda: session)
    (tmp_path / "app.log").write_text("ERROR boom\n", encoding="utf-8")
    result = CliRunner().invoke(
        app, ["analyze", "--provider", "openai", "--model", "gpt-x", "--json"]
    )
    assert result.exit_code == 0, result.output
    assert "sk-very-secret-value" not in result.output


# --- rate limits, quota and revoked keys ----------------------------------------------


def _router(
    provider: str, session: FakeSession, sleeps: list, waits: list | None = None
):
    return LLMRouter(
        settings(provider=provider, model="m", max_retries=2, deadline=300),
        session=session,
        sleep=sleeps.append,
        on_wait=(lambda name, s: waits.append((name, s)))
        if waits is not None
        else None,
    )


def test_rate_limit_honours_retry_after(monkeypatch) -> None:
    monkeypatch.setenv("GROQ_API_KEY", "k")
    session = FakeSession()
    session.queue += [
        FakeResponse(
            429,
            {"error": {"message": "Rate limit reached for model m"}},
            headers={"Retry-After": "12"},
        ),
        chat_reply(),
    ]
    sleeps: list = []
    waits: list = []
    assert _router("groq", session, sleeps, waits).complete("s", "u") == '{"ok": true}'
    assert sleeps == [12.0]
    assert waits == [("groq", 12.0)]


def test_gemini_retry_delay_is_read_from_the_error_body(monkeypatch) -> None:
    monkeypatch.setenv("GOOGLE_API_KEY", "k")
    session = FakeSession()
    body = {
        "error": {
            "code": 429,
            "message": "You exceeded your current quota",
            "details": [
                {
                    "@type": "type.googleapis.com/google.rpc.RetryInfo",
                    "retryDelay": "7s",
                }
            ],
        }
    }
    session.queue += [
        FakeResponse(429, body),
        FakeResponse(200, {"candidates": [{"content": {"parts": [{"text": "{}"}]}}]}),
    ]
    sleeps: list = []
    assert _router("gemini", session, sleeps).complete("s", "u") == "{}"
    assert sleeps == [7.0]


def test_retry_after_is_capped(monkeypatch) -> None:
    monkeypatch.setenv("GROQ_API_KEY", "k")
    session = FakeSession()
    session.queue += [
        FakeResponse(
            429, {"error": {"message": "slow down"}}, headers={"Retry-After": "3600"}
        ),
        chat_reply(),
    ]
    sleeps: list = []
    _router("groq", session, sleeps).complete("s", "u")
    assert sleeps == [60.0]


def test_persistent_rate_limit_message_includes_provider_reason(monkeypatch) -> None:
    monkeypatch.setenv("OPENROUTER_API_KEY", "k")
    session = FakeSession()
    session.queue += [
        FakeResponse(429, {"error": {"message": "free-models-per-min exceeded"}})
    ] * 3
    with pytest.raises(LLMProviderUnavailableError) as info:
        _router("openrouter", session, []).complete("s", "u")
    text = str(info.value)
    assert "Rate limited by openrouter: free-models-per-min exceeded" in text
    assert "opspilot setup" in text


def test_openai_insufficient_quota_fails_fast(monkeypatch) -> None:
    monkeypatch.setenv("OPENAI_API_KEY", "k")
    session = FakeSession()
    session.queue.append(
        FakeResponse(
            429,
            {
                "error": {
                    "message": "You exceeded your current quota, please check your plan.",
                    "type": "insufficient_quota",
                    "code": "insufficient_quota",
                }
            },
        )
    )
    sleeps: list = []
    with pytest.raises(LLMProviderUnavailableError) as info:
        _router("openai", session, sleeps).complete("s", "u")
    assert sleeps == [] and len(session.posts) == 1
    assert "no credit or quota left" in str(info.value)


def test_payment_required_fails_fast(monkeypatch) -> None:
    monkeypatch.setenv("DEEPSEEK_API_KEY", "k")
    session = FakeSession()
    session.queue.append(
        FakeResponse(402, {"error": {"message": "Insufficient Balance"}})
    )
    sleeps: list = []
    with pytest.raises(LLMProviderUnavailableError) as info:
        _router("deepseek", session, sleeps).complete("s", "u")
    assert sleeps == []
    assert "Insufficient Balance" in str(info.value)


def test_revoked_key_during_a_run_is_explained(monkeypatch) -> None:
    monkeypatch.setenv("MISTRAL_API_KEY", "k")
    session = FakeSession()
    session.queue.append(FakeResponse(401, {"message": "Unauthorized"}))
    with pytest.raises(LLMProviderUnavailableError) as info:
        _router("mistral", session, []).complete("s", "u")
    assert "mistral rejected the API key (HTTP 401)" in str(info.value)
    assert len(session.posts) == 1


# --- Azure OpenAI and Hugging Face ------------------------------------------------------


def test_azure_uses_api_key_header_and_v1_endpoint(monkeypatch) -> None:
    monkeypatch.setenv("AZURE_OPENAI_API_KEY", "az-key")
    monkeypatch.setenv("AZURE_OPENAI_ENDPOINT", "https://myres.openai.azure.com/")
    session = FakeSession()
    session.queue.append(chat_reply())
    router = LLMRouter(settings(provider="azure", model="my-gpt"), session=session)
    assert router.complete("Reply in JSON", "u") == '{"ok": true}'
    sent = session.posts[0]
    assert sent["url"] == "https://myres.openai.azure.com/openai/v1/chat/completions"
    assert sent["headers"]["api-key"] == "az-key"
    assert "Authorization" not in sent["headers"]
    body = sent["json"]
    assert body["model"] == "my-gpt"
    assert body["response_format"] == {"type": "json_object"}
    assert "temperature" not in body and "max_tokens" not in body
    assert session.gets == []  # no model listing on Azure


def test_azure_needs_endpoint_and_deployment(monkeypatch) -> None:
    monkeypatch.setenv("AZURE_OPENAI_API_KEY", "az-key")
    detail = LLMRouter(settings(provider="azure"), session=FakeSession()).statuses()[0]
    assert not detail.ready and "AZURE_OPENAI_ENDPOINT" in detail.detail
    monkeypatch.setenv("AZURE_OPENAI_ENDPOINT", "https://myres.openai.azure.com")
    detail = LLMRouter(settings(provider="azure"), session=FakeSession()).statuses()[0]
    assert not detail.ready and "deployment name" in detail.detail


def test_azure_verify_does_not_claim_the_key_was_checked(monkeypatch) -> None:
    monkeypatch.setenv("AZURE_OPENAI_API_KEY", "az-key")
    monkeypatch.setenv("AZURE_OPENAI_ENDPOINT", "https://myres.openai.azure.com")
    provider = PROVIDERS["azure"](settings(provider="azure", model="d"), FakeSession())
    ok, detail = provider.verify()
    assert ok and "checked on the first request" in detail


def test_azure_counts_as_configured_only_with_endpoint(monkeypatch) -> None:
    monkeypatch.setenv("AZURE_OPENAI_API_KEY", "az-key")
    assert "azure" not in providers_with_keys(settings())
    monkeypatch.setenv("AZURE_OPENAI_ENDPOINT", "https://myres.openai.azure.com")
    assert "azure" in providers_with_keys(settings())


def test_huggingface_router_with_auto_model(monkeypatch) -> None:
    monkeypatch.setenv("HF_TOKEN", "hf_x")
    session = FakeSession()
    session.get_routes["router.huggingface.co/v1/models"] = models(
        "deepseek-ai/DeepSeek-V3-0324",
        "deepseek-ai/DeepSeek-V4.1-Flash",
        "some-org/embedder",
    )
    session.queue.append(chat_reply())
    router = LLMRouter(settings(provider="huggingface"), session=session)
    router.complete("s", "u")
    sent = session.posts[0]
    assert sent["url"] == "https://router.huggingface.co/v1/chat/completions"
    assert sent["headers"]["Authorization"] == "Bearer hf_x"
    assert sent["json"]["model"] == "deepseek-ai/DeepSeek-V4.1-Flash"
    assert "response_format" not in sent["json"]
