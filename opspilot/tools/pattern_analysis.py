"""Production error pattern recognition."""

import re
from collections import Counter


def identify_error_patterns(logs: str) -> dict:
    """
    Identify common production error patterns.

    Args:
        logs: Raw log text

    Returns:
        Dictionary containing identified patterns and severity
    """
    if not logs:
        return {}

    patterns = {
        "http_errors": _extract_http_errors(logs),
        "exceptions": _extract_exceptions(logs),
        "database_errors": _extract_database_errors(logs),
        "timeout_errors": _extract_timeout_errors(logs),
        "memory_errors": _extract_memory_errors(logs),
        "stack_traces": _extract_stack_traces(logs),
    }

    # Add severity assessment
    patterns["severity"] = _assess_severity(patterns)
    patterns["error_count"] = _count_total_errors(patterns)

    return {k: v for k, v in patterns.items() if v}


# A 4xx/5xx number only counts as an HTTP status when the context says so:
# access logs ('"GET / HTTP/1.1" 503'), 'HTTP 500', 'status=502', 'returned 404',
# or a following reason phrase ('503 Service Unavailable'). Bare numbers such as
# ports, line numbers or durations are ignored.
_HTTP_STATUS = re.compile(
    r"(?:HTTP/\d(?:\.\d)?\"?\s+|\b(?:HTTP|status(?:[ _]?code)?|code|returned|"
    r"responded(?: with)?|response)[\s:=]+)([45]\d{2})\b"
    r"|\b([45]\d{2})\s+(?:-\s+)?(?:Bad Request|Unauthorized|Forbidden|Not Found|"
    r"Method Not Allowed|Conflict|Gone|Too Many Requests|Internal Server Error|"
    r"Not Implemented|Bad Gateway|Service Unavailable|Gateway Time-?out)\b",
    re.IGNORECASE,
)


def _extract_http_errors(logs: str) -> dict[str, int]:
    """Count HTTP 4xx/5xx status codes that appear in an HTTP context."""
    codes = [a or b for a, b in _HTTP_STATUS.findall(logs)]
    return dict(Counter(codes)) if codes else {}


def _extract_exceptions(logs: str) -> list[str]:
    """Extract exception types."""
    exception_patterns = [
        r"(\w+Exception):",
        r"(\w+Error):",
        r"Traceback.*?(\w+Error)",
    ]

    exceptions = []
    for pattern in exception_patterns:
        matches = re.findall(pattern, logs, re.MULTILINE)
        exceptions.extend(matches)

    # Return top 10 unique exceptions
    return list(set(exceptions))[:10]


def _extract_database_errors(logs: str) -> list[str]:
    """Extract database-related errors."""
    driver_pattern = (
        r"(psycopg2\.\w+|redis\.exceptions\.\w+|mysql\.connector\.\w+|pymongo\.\w+)"
    )
    generic_patterns = [
        r"(connection refused|connection timeout|connection lost)",
        r"(deadlock|lock timeout)",
        r"(too many connections)",
        r"(database.*?error)",
    ]

    db_errors = []
    for line in logs.splitlines():
        driver_match = re.search(driver_pattern, line, re.IGNORECASE)
        if driver_match:
            db_errors.append(driver_match.group(1))
            continue
        for pattern in generic_patterns:
            match = re.search(pattern, line, re.IGNORECASE)
            if match:
                db_errors.append(match.group(1))
                break

    return list(dict.fromkeys(db_errors))[:10]


def _extract_timeout_errors(logs: str) -> int:
    """Count timeout-related errors."""
    timeout_pattern = r"timeout|timed out|time out"
    return len(re.findall(timeout_pattern, logs, re.IGNORECASE))


def _extract_memory_errors(logs: str) -> list[str]:
    """Extract memory-related errors."""
    memory_patterns = [
        r"OutOfMemoryError",
        r"MemoryError",
        r"out of memory",
        r"OOM",
        r"memory limit exceeded",
    ]

    memory_errors = []
    for pattern in memory_patterns:
        if re.search(pattern, logs, re.IGNORECASE):
            memory_errors.append(pattern)

    return memory_errors


def _extract_stack_traces(logs: str) -> int:
    """Count stack traces."""
    trace_patterns = [
        r"Traceback \(most recent call last\)",
        r"at \w+\.\w+\(",
        r"^\s+at .*\(.*:\d+\)",
    ]

    count = 0
    for pattern in trace_patterns:
        count += len(re.findall(pattern, logs, re.MULTILINE))

    return count


def _assess_severity(patterns: dict) -> str:
    """Severity level only; see ``assess_severity``."""
    return assess_severity(patterns)[0]


def assess_severity(patterns: dict) -> tuple[str, str]:
    """
    Assess overall severity based on error patterns, with the reason.

    P0 = Critical (production down)
    P1 = High (major functionality broken)
    P2 = Medium (degraded performance)
    P3 = Low (minor issues)

    The reason is empty when no pattern raised the level above P3.
    """
    http_5xx = sum(
        count
        for code, count in patterns.get("http_errors", {}).items()
        if code.startswith("5")
    )
    memory_errors = len(patterns.get("memory_errors", []))
    timeout_count = patterns.get("timeout_errors", 0)
    db_errors = len(patterns.get("database_errors", []))

    if memory_errors > 0:
        return "P0", "out-of-memory errors"
    if http_5xx > 10:
        return "P0", f"{http_5xx} HTTP 5xx responses"
    if db_errors > 0:
        return "P1", "database or connection errors"
    if http_5xx > 5:
        return "P1", f"{http_5xx} HTTP 5xx responses"
    if http_5xx > 0:
        return "P2", f"{http_5xx} HTTP 5xx response(s)"
    if timeout_count > 5:
        return "P2", f"{timeout_count} timeouts"
    return "P3", ""


def _count_total_errors(patterns: dict) -> int:
    """Count total errors across all patterns."""
    count = 0

    # HTTP errors
    count += sum(patterns.get("http_errors", {}).values())

    # Exceptions
    count += len(patterns.get("exceptions", []))

    # Database errors
    count += len(patterns.get("database_errors", []))

    # Timeouts
    count += patterns.get("timeout_errors", 0)

    # Memory errors
    count += len(patterns.get("memory_errors", []))

    return count


def build_error_timeline(logs: str) -> dict:
    """
    Build a timeline of when errors occurred.

    Args:
        logs: Raw log text with timestamps

    Returns:
        Timeline information including first/last seen, occurrences
    """
    # Extract timestamps (ISO format or common log formats)
    timestamp_pattern = r"(\d{4}-\d{2}-\d{2}[T\s]\d{2}:\d{2}:\d{2})"
    timestamps = re.findall(timestamp_pattern, logs)

    if not timestamps:
        return {
            "first_seen": "unknown",
            "last_seen": "unknown",
        }

    return {
        "first_seen": timestamps[0] if timestamps else "unknown",
        "last_seen": timestamps[-1] if timestamps else "unknown",
        "total_occurrences": len(timestamps),
        "time_range": f"{timestamps[0]} to {timestamps[-1]}"
        if len(timestamps) > 1
        else "single occurrence",
    }
