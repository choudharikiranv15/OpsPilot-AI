"""Tool functions for evidence collection."""

import re

from opspilot.tools.pattern_analysis import (
    assess_severity,
    build_error_timeline,
    identify_error_patterns,
)


def parse_build_errors(build_output: str) -> dict:
    """
    Parse build/compilation errors from various build tools.

    Supports: Angular/TypeScript, npm/Node, Python, Go, Rust, Java/Maven/Gradle
    """
    if not build_output:
        return {}

    errors = []
    error_types = set()

    # TypeScript/Angular errors (TS-XXXXXX or TSxxxx)
    ts_pattern = r"(?:TS-?\d+|error TS\d+)[:\s]+(.+?)(?:\n|$)"
    ts_matches = re.findall(ts_pattern, build_output, re.IGNORECASE)
    if ts_matches:
        errors.extend(
            [{"type": "typescript", "message": m.strip()} for m in ts_matches[:10]]
        )
        error_types.add("typescript")

    # Angular specific errors (X [ERROR])
    angular_pattern = r"X \[ERROR\]\s*([^\n]+(?:\n\s+[^\n]+)*)"
    angular_matches = re.findall(angular_pattern, build_output)
    if angular_matches:
        errors.extend(
            [{"type": "angular", "message": m.strip()} for m in angular_matches[:10]]
        )
        error_types.add("angular")

    # Exceptions named like Python/JVM/JS classes: ModuleNotFoundError: ...,
    # java.lang.NullPointerException: ..., TypeError: ...
    py_pattern = r"\b((?:[a-z_]\w*\.)*[A-Z]\w*(?:Error|Exception)):\s*(.+?)(?:\n|$)"
    py_matches = re.findall(py_pattern, build_output)
    if py_matches:
        errors.extend(
            [
                {"type": "python", "error_class": m[0], "message": m[1].strip()}
                for m in py_matches[:10]
            ]
        )
        error_types.add("python")

    # Failing `go test` tests: --- FAIL: TestName (0.00s)
    go_matches = re.findall(r"^\s*--- FAIL: (\S+)", build_output, re.M)
    if go_matches:
        errors.extend(
            [{"type": "go_test", "message": f"{m} failed"} for m in go_matches[:10]]
        )
        error_types.add("go_test")

    # npm/Node errors
    npm_pattern = r"npm (?:ERR!|error)\s+(.+?)(?:\n|$)"
    npm_matches = re.findall(npm_pattern, build_output, re.IGNORECASE)
    if npm_matches:
        errors.extend([{"type": "npm", "message": m.strip()} for m in npm_matches[:10]])
        error_types.add("npm")

    # Generic error/failed patterns
    generic_pattern = r"(?:error|failed|fatal)[\s:]+(.+?)(?:\n|$)"
    generic_matches = re.findall(generic_pattern, build_output, re.IGNORECASE)
    if generic_matches and not errors:  # Only use if no specific errors found
        errors.extend(
            [{"type": "generic", "message": m.strip()} for m in generic_matches[:10]]
        )
        error_types.add("generic")

    # File references (path:line:col patterns)
    file_refs = re.findall(r"([^\s:]+\.\w+):(\d+)(?::(\d+))?", build_output)
    files_affected = list({f[0] for f in file_refs})[:10]

    return {
        "errors": errors,
        "error_types": list(error_types),
        "files_affected": files_affected,
        "error_count": len(errors),
        "raw_snippet": build_output[:1500]
        if len(build_output) > 1500
        else build_output,
    }


# What kind of failure some command/build output shows. Checked in this order:
# test-runner summaries, then crash markers (stack traces, panics), then
# build-tool markers; a bare exception line without any of these is a runtime
# error, anything else a build error.
_TEST_MARKERS = re.compile(
    r"^FAILED \S+::|short test summary info|^=+ .*\b\d+ failed\b"  # pytest
    r"|^FAILED \((?:failures|errors)=\d+"  # unittest
    r"|^Tests?:\s.*\b\d+ failed|^Test Suites:\s.*\b\d+ failed"  # jest/vitest
    r"|^\s*\d+ failing\b"  # mocha
    r"|^--- FAIL: |^FAIL\s+\S+\s+[\d.]+s$"  # go test (not "[build failed]")
    r"|test result: FAILED"  # cargo test
    r"|Tests run: \d+, Failures: \d+, Errors: \d+.*(?:Failures: [1-9]|Errors: [1-9])",
    re.M,
)
_CRASH_MARKERS = re.compile(
    r"Traceback \(most recent call last\)"
    r"|^\s+at \S.*\((?:[^()\s]+:\d+(?::\d+)?|native|Native Method|Unknown Source)\)"
    r"|^\s+at (?:async )?[^\s(]+:\d+:\d+$"  # JS frame without a function name
    r"|\bpanic: |^goroutine \d+ \[|panicked at"  # Go / Rust
    r"|Segmentation fault|core dumped|Fatal Python error"
    r"|Exception in thread |Unhandled(?:PromiseRejection| exception)",
    re.M,
)
_BUILD_MARKERS = re.compile(
    r"error TS\d+|\bTS-?\d{4,}\b|X \[ERROR\]|^npm (?:ERR!|error)|error\[E\d{4}\]"
    r"|BUILD FAIL(?:ED|URE)|Build failed|Compilation failed|COMPILATION ERROR"
    r"|Failed to compile|Module not found|Module build failed|^ERROR in "
    r"|make(?:\[\d+\])?: \*\*\*|could not compile|Failed to execute goal"
    r"|Could not find a version that satisfies|No matching distribution"
    r"|ResolutionImpossible|ERESOLVE",
    re.M,
)
_EXCEPTION_LINE = re.compile(r"\b(?:[a-z_]\w*\.)*[A-Z]\w*(?:Error|Exception):")


def classify_output(output: str, has_diagnostics: bool = False) -> str:
    """Classify failing command output as ``test``, ``runtime`` or ``build``.

    ``has_diagnostics`` is True when located compiler diagnostics were found.
    """
    if _TEST_MARKERS.search(output):
        return "test"
    if has_diagnostics:
        return "build"
    if _CRASH_MARKERS.search(output):
        return "runtime"
    if _BUILD_MARKERS.search(output):
        return "build"
    if _EXCEPTION_LINE.search(output):
        return "runtime"
    return "build"


# Severity levels: P0 critical (service down), P1 high (major functionality
# broken), P2 medium (degraded, or work blocked), P3 low.
def _output_severity(output: str, parsed: dict) -> tuple[str, str]:
    """Severity estimate and reason for failing command/build output."""
    content = identify_error_patterns(output)
    level, reason = assess_severity(content)
    kind = classify_output(output)
    if kind == "runtime":
        classes = [e["error_class"] for e in parsed["errors"] if e.get("error_class")]
        what = f" with an unhandled {classes[-1]}" if classes else ""
        floor = ("P1", f"the program crashed{what}")
    elif kind == "test":
        floor = ("P2", "tests failed")
    else:
        floor = ("P2", "the build failed")
    return (level, reason) if reason and level < floor[0] else floor


def collect_evidence(context: dict) -> dict:
    """
    Heuristic error statistics for the build output and logs in ``context``.

    Used for the severity estimate and the "seen before" fingerprint. The
    diagnosis itself is based on numbered facts (see opspilot.evidence).
    """
    evidence: dict = {}
    logs = context.get("logs")
    build_output = context.get("build_errors")
    estimates: list[tuple[str, str]] = []

    if build_output:
        parsed_build = parse_build_errors(build_output)
        if parsed_build.get("errors"):
            evidence["build_errors"] = parsed_build
            estimates.append(_output_severity(build_output, parsed_build))

    if logs:
        error_patterns = identify_error_patterns(logs)
        if error_patterns:
            evidence["error_patterns"] = error_patterns
            level, reason = assess_severity(error_patterns)
            estimates.append((level, f"{reason} in the logs" if reason else ""))
            evidence["error_count"] = error_patterns.get("error_count", 0)
        timeline = build_error_timeline(logs)
        if timeline:
            evidence["timeline"] = timeline

    if estimates:
        # "P0" sorts before "P1": most severe first, preferring one with a reason
        level, reason = min(estimates, key=lambda e: (e[0], not e[1]))
        evidence["severity"] = level
        evidence["severity_reason"] = reason or "no high-impact error patterns found"

    return evidence
