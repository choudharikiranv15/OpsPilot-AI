"""GitHub Actions output (--github): job summary, annotations, step outputs."""

from __future__ import annotations

import json
import sys
from pathlib import Path

import pytest
import requests

from opspilot.github import (
    COMMENT_MARKER,
    _escape_data,
    _escape_property,
    upsert_pr_comment,
)
from tests.test_cli_e2e import diagnosis_reply, run
from tests.test_llm import FakeResponse, ollama_reply

CRASH = (
    "Traceback (most recent call last):\n"
    '  File "app/main.py", line 5, in <module>\n'
    "KeyError: 'DATABASE_URL'\n"
)


@pytest.fixture
def actions_env(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> dict[str, Path]:
    files = {"summary": tmp_path / "summary.md", "output": tmp_path / "output.txt"}
    monkeypatch.setenv("GITHUB_ACTIONS", "true")
    monkeypatch.setenv("GITHUB_STEP_SUMMARY", str(files["summary"]))
    monkeypatch.setenv("GITHUB_OUTPUT", str(files["output"]))
    return files


def read_outputs(path: Path) -> dict[str, str]:
    """Parse the name<<DELIMITER format of $GITHUB_OUTPUT."""
    values, lines = {}, path.read_text("utf-8").splitlines()
    i = 0
    while i < len(lines):
        name, delimiter = lines[i].split("<<", 1)
        end = lines.index(delimiter, i + 1)
        values[name] = "\n".join(lines[i + 1 : end])
        i = end + 1
    return values


def test_summary_annotations_and_outputs(project, fake_llm, actions_env) -> None:
    result = run("analyze", "--stdin", "--no-llm", "--github", input=CRASH)
    assert result.exit_code == 0, result.output
    summary = actions_env["summary"].read_text("utf-8")
    assert summary.startswith("# OpsPilot Analysis Report")
    assert "KeyError: 'DATABASE_URL'" in summary
    outputs = read_outputs(actions_env["output"])
    assert outputs["severity"] == "P1"
    assert int(outputs["facts"]) > 0
    assert outputs["top-cause"] == ""  # no LLM, no diagnosis
    # The stack frame in the project carries the error message.
    assert (
        "::warning file=app/main.py,line=5,title=OpsPilot F2 (stack_frame)::"
        "KeyError: 'DATABASE_URL' (stack frame of F1)"
    ) in result.stdout


def test_secrets_are_masked_in_summary_and_annotations(
    project, fake_llm, actions_env
) -> None:
    token = "ghp_" + "a1B2" * 9
    output = CRASH.replace("KeyError: 'DATABASE_URL'", f"ValueError: bad token {token}")
    result = run("analyze", "--stdin", "--no-llm", "--github", input=output)
    assert result.exit_code == 0, result.output
    assert token not in actions_env["summary"].read_text("utf-8")
    annotations = [line for line in result.stdout.splitlines() if line.startswith("::")]
    assert annotations and all(token not in line for line in annotations)


def test_json_stdout_stays_pure_with_github(project, fake_llm, actions_env) -> None:
    result = run("analyze", "--stdin", "--no-llm", "--json", "--github", input=CRASH)
    assert result.exit_code == 0, result.output
    json.loads(result.stdout)  # nothing else on stdout
    assert "::warning file=app/main.py" in result.stderr


def test_diagnosis_notice_only_for_a_cited_specific_cause(
    project, fake_llm, actions_env
) -> None:
    fake_llm.queue += [
        ollama_reply(diagnosis_reply()),
        ollama_reply({"suggestions": []}),
    ]
    result = run("analyze", "--github")
    assert result.exit_code == 0, result.output
    assert (
        "::notice title=OpsPilot diagnosis (AI-generated%2C verify)::" in result.stdout
    )
    assert "Redis is unreachable" in result.stdout
    outputs = read_outputs(actions_env["output"])
    assert outputs["top-cause"].startswith("Redis is unreachable")


def test_passing_run_sets_empty_outputs(project, fake_llm, actions_env) -> None:
    result = run("run", "--no-llm", "--github", "--", sys.executable, "-c", "print(1)")
    assert result.exit_code == 0, result.output
    assert read_outputs(actions_env["output"]) == {
        "facts": "0",
        "severity": "",
        "top-cause": "",
    }
    assert not actions_env["summary"].exists()


def test_failing_run_keeps_exit_code_and_publishes(
    project, fake_llm, actions_env
) -> None:
    code = "import os; os.environ['DATABASE_URL']"
    result = run("run", "--no-llm", "--github", "--", sys.executable, "-c", code)
    assert result.exit_code == 1
    assert "KeyError" in actions_env["summary"].read_text("utf-8")
    assert read_outputs(actions_env["output"])["severity"] == "P1"


def test_github_outside_actions_warns(project, fake_llm, monkeypatch) -> None:
    for var in ("GITHUB_ACTIONS", "GITHUB_STEP_SUMMARY", "GITHUB_OUTPUT"):
        monkeypatch.delenv(var, raising=False)
    result = run("analyze", "--stdin", "--no-llm", "--github", input=CRASH)
    assert result.exit_code == 0, result.output
    assert "meant for GitHub Actions" in result.stderr


def test_workflow_command_escaping() -> None:
    assert _escape_data("50%\nnext\r") == "50%25%0Anext%0D"
    assert _escape_property("a:b,c") == "a%3Ab%2Cc"


# --- pull-request comment (--github-comment) ---------------------------------------


class FakeGitHub:
    """Minimal GitHub REST API for issue comments."""

    def __init__(self, comments=None, status: int = 200, error=None):
        self.comments = comments or []
        self.status = status
        self.error = error
        self.calls: list[tuple[str, str, dict | None]] = []

    def get(self, url, headers=None, timeout=0):
        self.calls.append(("GET", url, None))
        if self.error:
            raise self.error
        return FakeResponse(self.status, self.comments)

    def post(self, url, headers=None, json=None, timeout=0):
        self.calls.append(("POST", url, json))
        return FakeResponse(201, {"id": 9})

    def patch(self, url, headers=None, json=None, timeout=0):
        self.calls.append(("PATCH", url, json))
        return FakeResponse(200, {"id": 55})


@pytest.fixture
def pr_env(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
    event = tmp_path / "event.json"
    event.write_text(json.dumps({"pull_request": {"number": 7}}), "utf-8")
    monkeypatch.setenv("GITHUB_EVENT_PATH", str(event))
    monkeypatch.setenv("GITHUB_TOKEN", "test-token")
    monkeypatch.setenv("GITHUB_REPOSITORY", "owner/repo")
    monkeypatch.setenv("GITHUB_API_URL", "https://api.github.test")
    return event


def test_comment_is_created_with_marker(pr_env) -> None:
    api = FakeGitHub()
    assert upsert_pr_comment("report", api) == (
        True,
        "Posted the OpsPilot comment on pull request #7.",
    )
    method, url, body = api.calls[-1]
    assert method == "POST"
    assert url == "https://api.github.test/repos/owner/repo/issues/7/comments"
    assert body == {"body": f"{COMMENT_MARKER}\nreport"}


def test_existing_comment_is_updated(pr_env) -> None:
    api = FakeGitHub(
        comments=[{"id": 1, "body": "LGTM"}, {"id": 55, "body": COMMENT_MARKER}]
    )
    posted, message = upsert_pr_comment("new report", api)
    assert posted and message.startswith("Updated")
    assert api.calls[-1][:2] == (
        "PATCH",
        "https://api.github.test/repos/owner/repo/issues/comments/55",
    )


def test_comment_skipped_outside_pull_requests(pr_env) -> None:
    pr_env.write_text(json.dumps({"push": {}}), "utf-8")
    api = FakeGitHub()
    posted, message = upsert_pr_comment("report", api)
    assert not posted and "not for a pull request" in message
    assert api.calls == []


def test_read_only_token_gives_a_hint(pr_env) -> None:
    posted, message = upsert_pr_comment("report", FakeGitHub(status=403))
    assert not posted
    assert "HTTP 403" in message and "pull-requests: write" in message


def test_network_errors_do_not_raise(pr_env) -> None:
    api = FakeGitHub(error=requests.ConnectionError("offline"))
    posted, message = upsert_pr_comment("report", api)
    assert not posted and "offline" in message


def test_long_reports_are_truncated(pr_env) -> None:
    api = FakeGitHub()
    upsert_pr_comment("x" * 70_000, api)
    body = api.calls[-1][2]["body"]
    assert len(body) < 61_000 and body.endswith("see the job summary._")


def test_github_comment_from_the_cli(
    project, fake_llm, actions_env, pr_env, monkeypatch
) -> None:
    api = FakeGitHub()
    monkeypatch.setattr("opspilot.github.requests.Session", lambda: api)
    result = run("analyze", "--stdin", "--no-llm", "--github-comment", input=CRASH)
    assert result.exit_code == 0, result.output
    assert "Posted the OpsPilot comment on pull request #7." in result.stderr
    assert "KeyError: 'DATABASE_URL'" in api.calls[-1][2]["body"]
