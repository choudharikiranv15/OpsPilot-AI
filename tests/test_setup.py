"""Tests for 'opspilot setup' and the config file writer."""

from __future__ import annotations

import json
import os
import sys
from pathlib import Path

import pytest
from typer.testing import CliRunner

from opspilot.cli import app
from opspilot.configure import update_config_file
from opspilot.providers import CATALOG
from tests.test_llm import PROVIDER_KEY_VARS, FakeResponse, FakeSession

ALL_KEY_VARS = PROVIDER_KEY_VARS + tuple(
    var for info in CATALOG.values() for var in info.key_env
)


@pytest.fixture
def env(tmp_path, monkeypatch):
    for var in ALL_KEY_VARS:
        monkeypatch.delenv(var, raising=False)
        monkeypatch.delenv(f"OPSPILOT_{var}", raising=False)
    for var in list(os.environ):
        if var.startswith("OPSPILOT_"):
            monkeypatch.delenv(var, raising=False)
    config = tmp_path / "config.env"
    monkeypatch.setenv("OPSPILOT_CONFIG_FILE", str(config))
    monkeypatch.chdir(tmp_path)
    session = FakeSession(ollama_up=False)
    monkeypatch.setattr("opspilot.llm.make_session", lambda: session)
    return config, session


def chat_ok() -> FakeResponse:
    return FakeResponse(200, {"choices": [{"message": {"content": '{"ok": true}'}}]})


def run(*args, input=None):
    return CliRunner().invoke(app, list(args), input=input)


def test_interactive_setup_saves_provider_key_and_model(env) -> None:
    config, session = env
    session.get_routes["api.openai.com/v1/models"] = FakeResponse(
        200,
        {"data": [{"id": "gpt-4o-mini"}, {"id": "gpt-5-mini"}, {"id": "whisper-1"}]},
    )
    session.queue.append(chat_ok())
    result = run("setup", input="openai\nsk-test-12345\n\n")
    assert result.exit_code == 0, result.output
    assert "sk-test-12345" not in result.output  # never echoed
    assert "gpt-5-mini" in result.output and "Test request succeeded" in result.output
    saved = config.read_text("utf-8")
    assert "OPSPILOT_PROVIDER=openai" in saved
    assert "OPSPILOT_MODEL=gpt-5-mini" in saved
    assert "OPENAI_API_KEY=sk-test-12345" in saved
    assert session.posts[0]["headers"]["Authorization"] == "Bearer sk-test-12345"

    # analyze now uses the saved provider with no flags at all
    (Path.cwd() / "app.log").write_text("ERROR boom\n", encoding="utf-8")
    session.queue.append(
        FakeResponse(
            200,
            {
                "choices": [
                    {
                        "message": {
                            "content": json.dumps({"summary": "s", "hypotheses": []})
                        }
                    }
                ]
            },
        )
    )
    result = run("analyze", "--json")
    assert result.exit_code == 0, result.output
    assert json.loads(result.stdout)["llm"]["provider"] == "openai"


def test_menu_accepts_a_number(env) -> None:
    config, session = env
    number = list(CATALOG).index("groq") + 1
    session.get_routes["api.groq.com/openai/v1/models"] = FakeResponse(
        200, {"data": [{"id": "llama-3.3-70b-versatile"}]}
    )
    result = run("setup", "--no-test", input=f"{number}\ngsk-key\n\n")
    assert result.exit_code == 0, result.output
    assert "OPSPILOT_PROVIDER=groq" in config.read_text("utf-8")
    assert "OPSPILOT_MODEL=llama-3.3-70b-versatile" in config.read_text("utf-8")


def test_noninteractive_setup_uses_key_from_environment(env, monkeypatch) -> None:
    config, session = env
    monkeypatch.setenv("MISTRAL_API_KEY", "env-key")
    session.get_routes["api.mistral.ai/v1/models"] = FakeResponse(
        200, {"data": [{"id": "mistral-small-latest"}, {"id": "mistral-embed"}]}
    )
    session.queue.append(chat_ok())
    result = run("setup", "--provider", "mistral", "--yes")
    assert result.exit_code == 0, result.output
    saved = config.read_text("utf-8")
    assert "OPSPILOT_MODEL=mistral-small-latest" in saved
    assert "MISTRAL_API_KEY" not in saved  # the environment key is not copied


def test_noninteractive_setup_without_key_fails_clearly(env) -> None:
    config, _ = env
    result = run("setup", "--provider", "deepseek", "--yes")
    assert result.exit_code == 2
    assert "DEEPSEEK_API_KEY is not set" in result.stderr
    assert "platform.deepseek.com" in result.stderr
    assert not config.exists()


def test_rejected_key_is_reported_and_nothing_saved(env) -> None:
    config, session = env
    session.get_routes["api.x.ai/v1/models"] = FakeResponse(
        401, {"error": {"message": "Incorrect API key provided"}}
    )
    result = run("setup", "--provider", "xai", input="bad-key\n")
    assert result.exit_code == 1
    assert "rejected the API key" in result.stderr
    assert not config.exists()


def test_failed_test_request_can_be_declined(env, monkeypatch) -> None:
    config, session = env
    monkeypatch.setenv("TOGETHER_API_KEY", "k")
    session.queue.append(
        FakeResponse(400, {"error": {"message": "model not available"}})
    )
    result = run("setup", "--provider", "together", "--model", "x", input="y\nn\n")
    assert result.exit_code == 1
    assert "Test request failed" in result.output
    assert not config.exists()


def test_custom_endpoint_setup(env) -> None:
    config, _ = env
    result = run(
        "setup",
        "--provider",
        "custom",
        "--base-url",
        "http://localhost:4000/v1",
        "--model",
        "team-llm",
        "--no-test",
        "--yes",
    )
    assert result.exit_code == 0, result.output
    saved = config.read_text("utf-8")
    assert "OPSPILOT_CUSTOM_BASE_URL=http://localhost:4000/v1" in saved
    assert "OPSPILOT_MODEL=team-llm" in saved


def test_unknown_provider_in_setup(env) -> None:
    result = run("setup", "--provider", "chatgpt", "--yes")
    assert result.exit_code == 2
    assert "Unknown provider 'chatgpt'" in result.stderr


def test_update_config_file_keeps_other_lines(tmp_path) -> None:
    path = tmp_path / "config.env"
    path.write_text(
        "# my settings\nOPSPILOT_DEADLINE=600\nOPSPILOT_PROVIDER=ollama\n", "utf-8"
    )
    update_config_file(
        path,
        {
            "OPSPILOT_PROVIDER": "openai",
            "OPENAI_API_KEY": 'sk with "quotes"',
            "OPSPILOT_DEADLINE": None,
        },
    )
    text = path.read_text("utf-8")
    assert text.startswith("# my settings\n")
    assert "OPSPILOT_PROVIDER=openai" in text
    assert "OPSPILOT_DEADLINE" not in text
    assert 'OPENAI_API_KEY="sk with \\"quotes\\""' in text
    from dotenv import dotenv_values

    assert dotenv_values(path)["OPENAI_API_KEY"] == 'sk with "quotes"'


@pytest.mark.skipif(os.name == "nt", reason="POSIX permissions")
def test_config_file_is_owner_only(tmp_path) -> None:
    path = tmp_path / "config.env"
    update_config_file(path, {"OPENAI_API_KEY": "k"})
    assert (path.stat().st_mode & 0o777) == 0o600


# --- first-run offer from analyze / run ----------------------------------------------


def analysis_reply() -> FakeResponse:
    content = json.dumps({"summary": "s", "hypotheses": []})
    return FakeResponse(200, {"choices": [{"message": {"content": content}}]})


def test_analyze_offers_setup_when_nothing_is_connected(env, monkeypatch) -> None:
    config, session = env
    monkeypatch.setattr("opspilot.cli._interactive", lambda: True)
    session.get_routes["api.groq.com/openai/v1/models"] = FakeResponse(
        200, {"data": [{"id": "llama-3.3-70b-versatile"}]}
    )
    session.queue += [chat_ok(), analysis_reply()]
    result = run(
        "analyze", "--error", "ERROR boom", "--no-fix", input="y\ngroq\ngsk-key\n\n"
    )
    assert result.exit_code == 0, result.output
    assert "No model is connected" in result.stderr
    assert "OPSPILOT_PROVIDER=groq" in config.read_text("utf-8")
    assert "Using LLM: groq" in result.stderr
    assert len(session.posts) == 2  # setup test request + the analysis


def test_declining_the_offer_keeps_the_old_behaviour(env, monkeypatch) -> None:
    config, _ = env
    monkeypatch.setattr("opspilot.cli._interactive", lambda: True)
    result = run("analyze", "--error", "ERROR boom", input="n\n")
    assert result.exit_code == 2
    assert "no permitted LLM provider is ready" in result.stderr
    assert not config.exists()


def test_no_offer_in_scripts_json_or_with_explicit_provider(env, monkeypatch) -> None:
    config, _ = env
    # not a terminal (CliRunner default)
    result = run("analyze", "--error", "ERROR boom")
    assert result.exit_code == 2 and "No model is connected" not in result.stderr
    monkeypatch.setattr("opspilot.cli._interactive", lambda: True)
    for args in (("--json",), ("--provider", "ollama")):
        result = run("analyze", "--error", "ERROR boom", *args)
        assert result.exit_code == 2, args
        assert "No model is connected" not in result.stderr, args
    assert not config.exists()


def test_run_offers_setup_after_the_command_fails(env, monkeypatch) -> None:
    config, session = env
    monkeypatch.setattr("opspilot.cli._interactive", lambda: True)
    monkeypatch.setenv("OPENAI_API_KEY", "sk-env")
    session.get_routes["api.openai.com/v1/models"] = FakeResponse(
        200, {"data": [{"id": "gpt-5-mini"}]}
    )
    session.queue += [chat_ok(), analysis_reply()]
    cmd = [sys.executable, "-c", "import sys; print('ERROR boom'); sys.exit(3)"]
    # accept the offer, take the default (provider with a key), reuse the key,
    # accept the recommended model
    result = run("run", "--no-fix", "--", *cmd, input="y\n\ny\n\n")
    assert result.exit_code == 3, result.output
    assert "OPSPILOT_PROVIDER=openai" in config.read_text("utf-8")
    assert "Using LLM: openai" in result.stderr


def test_azure_setup_asks_for_endpoint_key_and_deployment(env) -> None:
    config, session = env
    session.queue.append(chat_ok())
    result = run(
        "setup",
        "--provider",
        "azure",
        input="https://myres.openai.azure.com\naz-key\nprod-gpt\n",
    )
    assert result.exit_code == 0, result.output
    shown = " ".join(result.output.split())  # Rich wraps long lines
    assert "Keys and Endpoint" in shown
    assert "Your deployment name" in shown
    saved = config.read_text("utf-8")
    assert "AZURE_OPENAI_ENDPOINT=https://myres.openai.azure.com\n" in saved
    assert "AZURE_OPENAI_API_KEY=az-key" in saved
    assert "OPSPILOT_MODEL=prod-gpt" in saved
    sent = session.posts[0]
    assert sent["url"].startswith("https://myres.openai.azure.com/openai/v1/")
    assert sent["headers"]["api-key"] == "az-key"


def test_azure_noninteractive_setup_requires_a_deployment(env, monkeypatch) -> None:
    config, _ = env
    monkeypatch.setenv("AZURE_OPENAI_API_KEY", "k")
    monkeypatch.setenv("AZURE_OPENAI_ENDPOINT", "https://myres.openai.azure.com")
    result = run("setup", "--provider", "azure", "--yes")
    assert result.exit_code == 2 and "--model" in result.stderr
    assert not config.exists()
