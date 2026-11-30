"""Tests for cloud providers: catalog, OpenAI-compatible APIs, key lookup."""

from __future__ import annotations

import json

import pytest
from typer.testing import CliRunner

from opspilot.cli import app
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
        if info.kind == "openai" and name != "custom":
            assert info.base_url and info.key_env and info.key_url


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
