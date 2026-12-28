"""GitHub Actions output: job summary, annotations, step outputs, PR comment.

Used by ``--github`` / ``--github-comment`` (and the OpsPilot GitHub Action). Text written to the
job summary and to annotations is passed through secret redaction first:
these are new places where log content becomes visible, unlike the job log,
which already contains the raw command output.
"""

from __future__ import annotations

import json
import os
import sys
import uuid
from collections.abc import Callable
from pathlib import Path

import requests

from opspilot.models import OUTPUT_ERROR_KINDS, AnalysisResult, Fact
from opspilot.redact import redact
from opspilot.render import render_markdown

MAX_ANNOTATIONS = 10  # GitHub shows at most 10 error annotations per step
COMMENT_MARKER = "<!-- opspilot-report -->"
MAX_COMMENT_CHARS = 60_000  # GitHub's limit is 65,536
MAX_COMMENT_PAGES = 10


def in_github_actions() -> bool:
    return os.environ.get("GITHUB_ACTIONS") == "true"


def _clean(text: str) -> str:
    return redact(text)[0]


def _escape_data(text: str) -> str:
    return text.replace("%", "%25").replace("\r", "%0D").replace("\n", "%0A")


def _escape_property(text: str) -> str:
    return _escape_data(text).replace(":", "%3A").replace(",", "%2C")


def summary_markdown(result: AnalysisResult) -> str:
    """The Markdown report, redacted, for the job summary or a PR comment."""
    return _clean(render_markdown(result))


def _primary_error(facts: list[Fact]) -> Fact | None:
    for fact in facts:
        if fact.kind in (*OUTPUT_ERROR_KINDS, "log_error"):
            return fact
    return None


def annotations(result: AnalysisResult) -> list[str]:
    """Workflow commands that annotate the files and lines the facts point to.

    Error facts with a location come first. A stack frame is annotated with the
    error it belongs to, so the message appears on the line that failed.
    """
    primary = _primary_error(result.facts)
    located = [f for f in result.facts if f.location]
    located.sort(key=lambda f: f.kind == "stack_frame")
    commands = []
    for fact in located[:MAX_ANNOTATIONS]:
        path, _, line = fact.location.rpartition(":")
        if fact.kind == "stack_frame":
            level = "warning"
            message = (
                f"{primary.text} (stack frame of {primary.id})"
                if primary
                else fact.text
            )
        else:
            level = "error"
            message = fact.text
        title = f"OpsPilot {fact.id} ({fact.kind})"
        commands.append(
            f"::{level} file={_escape_property(path)},line={_escape_property(line)},"
            f"title={_escape_property(title)}::{_escape_data(_clean(message))}"
        )
    top = result.diagnosis.hypotheses[0] if result.diagnosis else None
    if top and top.supported and top.specific:
        title = "OpsPilot diagnosis (AI-generated, verify)"
        message = f"{top.cause} (cites {', '.join(top.evidence)})"
        commands.append(
            f"::notice title={_escape_property(title)}::{_escape_data(_clean(message))}"
        )
    return commands


def step_outputs(result: AnalysisResult | None) -> dict[str, str]:
    """Values for $GITHUB_OUTPUT. ``None`` means nothing was analysed."""
    if result is None:
        return {"facts": "0", "severity": "", "top-cause": ""}
    top = result.diagnosis.hypotheses[0] if result.diagnosis else None
    return {
        "facts": str(len(result.facts)),
        "severity": result.severity or "",
        "top-cause": _clean(top.cause) if top and top.supported else "",
    }


def _append(path: str, text: str) -> None:
    with open(path, "a", encoding="utf-8") as handle:
        handle.write(text)


def write_outputs(values: dict[str, str]) -> None:
    path = os.environ.get("GITHUB_OUTPUT")
    if not path:
        return
    lines = []
    for name, value in values.items():
        delimiter = f"ghadelimiter_{uuid.uuid4().hex}"
        lines.append(f"{name}<<{delimiter}\n{value}\n{delimiter}\n")
    _append(path, "".join(lines))


def pull_request_number() -> int | None:
    """The pull request this workflow run belongs to, from the event payload."""
    path = os.environ.get("GITHUB_EVENT_PATH")
    if not path:
        return None
    try:
        event = json.loads(Path(path).read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return None
    number = (event.get("pull_request") or {}).get("number")
    return number if isinstance(number, int) else None


def upsert_pr_comment(
    body: str, session: requests.Session | None = None
) -> tuple[bool, str]:
    """Create OpsPilot's comment on the current pull request, or update it.

    Returns (posted, message). Never raises: a missing token, a run that is not
    for a pull request or a read-only token (pull requests from forks) only
    produce a message.
    """
    token = os.environ.get("GITHUB_TOKEN")
    repo = os.environ.get("GITHUB_REPOSITORY")
    if not token or not repo:
        return (
            False,
            "PR comment skipped: GITHUB_TOKEN or GITHUB_REPOSITORY is not set.",
        )
    number = pull_request_number()
    if number is None:
        return False, "PR comment skipped: this workflow run is not for a pull request."
    api = os.environ.get("GITHUB_API_URL", "https://api.github.com").rstrip("/")
    headers = {
        "Authorization": f"Bearer {token}",
        "Accept": "application/vnd.github+json",
        "X-GitHub-Api-Version": "2022-11-28",
    }
    text = f"{COMMENT_MARKER}\n{body}"
    if len(text) > MAX_COMMENT_CHARS:
        text = text[:MAX_COMMENT_CHARS] + "\n\n_Report truncated; see the job summary._"
    session = session or requests.Session()
    comments_url = f"{api}/repos/{repo}/issues/{number}/comments"
    try:
        existing = None
        for page in range(1, MAX_COMMENT_PAGES + 1):
            response = session.get(
                f"{comments_url}?per_page=100&page={page}", headers=headers, timeout=15
            )
            if response.status_code != 200:
                return False, _comment_error(response)
            comments = response.json()
            existing = next(
                (c for c in comments if COMMENT_MARKER in (c.get("body") or "")), None
            )
            if existing or len(comments) < 100:
                break
        if existing:
            response = session.patch(
                f"{api}/repos/{repo}/issues/comments/{existing['id']}",
                headers=headers,
                json={"body": text},
                timeout=15,
            )
            action = "Updated"
        else:
            response = session.post(
                comments_url, headers=headers, json={"body": text}, timeout=15
            )
            action = "Posted"
    except (requests.RequestException, ValueError) as e:
        return False, f"PR comment not posted: {e}"
    if response.status_code not in (200, 201):
        return False, _comment_error(response)
    return True, f"{action} the OpsPilot comment on pull request #{number}."


def _comment_error(response) -> str:
    hint = ""
    if response.status_code in (401, 403, 404):
        hint = (
            " The token cannot write to pull requests: add `permissions: "
            "pull-requests: write` to the job (pull requests from forks only get "
            "a read-only token)."
        )
    return f"PR comment not posted (HTTP {response.status_code}).{hint}"


def publish(
    result: AnalysisResult,
    *,
    write: Callable[[str], None] | None = None,
    comment: bool = False,
) -> list[tuple[bool, str]]:
    """Write the job summary, annotations, step outputs and optional PR comment.

    Returns (problem, message) notes. Never raises for I/O or network
    problems: the analysis itself already succeeded.
    """
    notes: list[tuple[bool, str]] = []
    emit = write or (lambda text: (sys.stdout.write(text), sys.stdout.flush()))
    markdown = summary_markdown(result)
    summary = os.environ.get("GITHUB_STEP_SUMMARY")
    if summary:
        try:
            _append(summary, markdown + "\n")
        except OSError as e:
            notes.append((True, f"Could not write the job summary: {e}"))
    for command in annotations(result):
        emit(command + "\n")
    try:
        write_outputs(step_outputs(result))
    except OSError as e:
        notes.append((True, f"Could not write step outputs: {e}"))
    if comment:
        posted, message = upsert_pr_comment(markdown)
        notes.append((not posted, message))
    return notes
