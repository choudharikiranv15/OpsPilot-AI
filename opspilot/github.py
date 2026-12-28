"""GitHub Actions output: job summary, annotations and step outputs.

Used by ``--github`` (and the OpsPilot GitHub Action). Text written to the
job summary and to annotations is passed through secret redaction first:
these are new places where log content becomes visible, unlike the job log,
which already contains the raw command output.
"""

from __future__ import annotations

import os
import sys
import uuid
from collections.abc import Callable

from opspilot.models import OUTPUT_ERROR_KINDS, AnalysisResult, Fact
from opspilot.redact import redact
from opspilot.render import render_markdown

MAX_ANNOTATIONS = 10  # GitHub shows at most 10 error annotations per step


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


def publish(
    result: AnalysisResult,
    *,
    write: Callable[[str], None] | None = None,
) -> list[str]:
    """Write the job summary, annotations and step outputs.

    Returns notes about anything that could not be written (never raises for
    I/O problems: the analysis itself already succeeded).
    """
    notes: list[str] = []
    emit = write or (lambda text: (sys.stdout.write(text), sys.stdout.flush()))
    summary = os.environ.get("GITHUB_STEP_SUMMARY")
    if summary:
        try:
            _append(summary, summary_markdown(result) + "\n")
        except OSError as e:
            notes.append(f"Could not write the job summary: {e}")
    for command in annotations(result):
        emit(command + "\n")
    try:
        write_outputs(step_outputs(result))
    except OSError as e:
        notes.append(f"Could not write step outputs: {e}")
    return notes
