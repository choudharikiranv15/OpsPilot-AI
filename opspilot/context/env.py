"""Environment variable file parsing.

Security note: OpsPilot only ever exposes environment variable *names* to the
rest of the pipeline (context, reports, prompts). Values are parsed solely to
determine names and are discarded immediately; see ``read_env_names``.
"""

import os
import re
from dataclasses import dataclass, field
from pathlib import Path

ENV_FILE_CANDIDATES = (".env", ".env.local", ".env.development", ".env.production")


def read_env_names(project_root: str) -> list[str]:
    """
    Return the sorted, de-duplicated variable names defined in the project's
    .env files (.env, .env.local, .env.development, .env.production).

    Values are never returned, stored, or logged.
    """
    names: set[str] = set()
    for name in ENV_FILE_CANDIDATES:
        path = Path(project_root) / name
        if not path.is_file():
            continue
        try:
            content = path.read_text(encoding="utf-8", errors="ignore")
        except (PermissionError, OSError):
            continue
        names.update(parse_env_content(content).keys())
    return sorted(names)


def _read_env_values(project_root: str) -> dict[str, str]:
    """
    Internal helper: parse the first .env file found, including values.

    Never pass the result to context, reports, logs, or LLM prompts.
    """
    for name in ENV_FILE_CANDIDATES:
        path = Path(project_root) / name
        if path.is_file():
            try:
                return parse_env_content(
                    path.read_text(encoding="utf-8", errors="ignore")
                )
            except (PermissionError, OSError):
                return {}
    return {}


def parse_env_content(content: str) -> dict[str, str]:
    """
    Parse .env file content into a dictionary.

    Args:
        content: Raw content of .env file

    Returns:
        Dictionary of environment variables
    """
    env_vars = {}
    lines = content.splitlines()
    i = 0

    while i < len(lines):
        line = lines[i].strip()
        i += 1

        # Skip empty lines and comments
        if not line or line.startswith("#"):
            continue

        # Handle export prefix
        if line.startswith("export "):
            line = line[7:].strip()

        # Skip if no equals sign
        if "=" not in line:
            continue

        # Split on first equals
        key, value = line.split("=", 1)
        key = key.strip()
        value = value.strip()

        # Skip invalid keys
        if not key or not re.match(r"^[a-zA-Z_][a-zA-Z0-9_]*$", key):
            continue

        # Handle quoted values
        if (
            value.startswith('"')
            and value.endswith('"')
            or value.startswith("'")
            and value.endswith("'")
        ):
            value = value[1:-1]
        elif value.startswith('"') and not value.endswith('"'):
            # Multi-line quoted value
            multi_value = [value[1:]]
            while i < len(lines) and not lines[i].rstrip().endswith('"'):
                multi_value.append(lines[i])
                i += 1
            if i < len(lines):
                multi_value.append(lines[i].rstrip()[:-1])
                i += 1
            value = "\n".join(multi_value)

        # Remove inline comments (not in quoted values)
        if "#" in value and not (value.startswith('"') or value.startswith("'")):
            value = value.split("#")[0].strip()

        # Unescape common escape sequences
        value = value.replace("\\n", "\n")
        value = value.replace("\\t", "\t")
        value = value.replace('\\"', '"')
        value = value.replace("\\'", "'")

        env_vars[key] = value

    return env_vars


_NAME = r"([A-Z_][A-Z0-9_]*)"
_Q = r"['\"]"

# How code reads a variable, as (pattern, status, default_after). ``status`` is
# REQUIRED when the read raises if the variable is unset, NO_DEFAULT when it
# yields None/undefined/"" instead. ``default_after`` matches right after the
# reference when the code supplies a fallback (or assigns the variable itself);
# such references are not reported.
REQUIRED = "required"
NO_DEFAULT = "no_default"
DEFAULTED = "defaulted"
_ASSIGNED = r"\s*=(?!=)"
_ENV_REFERENCE_PATTERNS: list[tuple[re.Pattern[str], str, re.Pattern[str] | None]] = [
    # Node.js: process.env.X / process.env["X"], fallback with || or ??
    (
        re.compile(r"process\.env\." + _NAME + r"\b"),
        NO_DEFAULT,
        re.compile(r"\s*(?:\|\||\?\?)|" + _ASSIGNED),
    ),
    (
        re.compile(r"process\.env\[" + _Q + _NAME + _Q + r"\]"),
        NO_DEFAULT,
        re.compile(r"\s*(?:\|\||\?\?)|" + _ASSIGNED),
    ),
    # Python: os.environ["X"] raises KeyError; .get()/getenv() return None
    (
        re.compile(r"os\.environ\[" + _Q + _NAME + _Q + r"\]"),
        REQUIRED,
        re.compile(_ASSIGNED),
    ),
    (re.compile(r"os\.environ\.setdefault\(" + _Q + _NAME + _Q), DEFAULTED, None),
    (
        re.compile(r"os\.(?:environ\.get|getenv)\(" + _Q + _NAME + _Q),
        NO_DEFAULT,
        re.compile(r"\s*,|\s*\)\s*or\b"),
    ),
    # Ruby: ENV.fetch("X") raises KeyError; ENV["X"] returns nil
    (
        re.compile(r"ENV\.fetch\(" + _Q + _NAME + _Q),
        REQUIRED,
        re.compile(r"\s*,|\s*\)\s*(?:\{|do\b)"),
    ),
    (
        re.compile(r"ENV\[" + _Q + _NAME + _Q + r"\]"),
        NO_DEFAULT,
        re.compile(r"\s*(?:\|\||or\b)|" + _ASSIGNED),
    ),
    # Go: os.Getenv returns ""
    (re.compile(r"os\.Getenv\(" + _Q + _NAME + _Q + r"\)"), NO_DEFAULT, None),
    # PHP / C: getenv returns false/NULL; fallback with ?:, ?? or ||
    (
        re.compile(r"(?<![\w.])getenv\(" + _Q + _NAME + _Q + r"\)"),
        NO_DEFAULT,
        re.compile(r"\s*(?:\?:|\?\?|\|\|)"),
    ),
]
_STATUS_RANK = {REQUIRED: 0, NO_DEFAULT: 1, DEFAULTED: 2}
_SOURCE_EXTENSIONS = {
    ".js",
    ".mjs",
    ".cjs",
    ".ts",
    ".jsx",
    ".tsx",
    ".py",
    ".rb",
    ".go",
    ".php",
}
_SKIP_DIRS = {
    ".git",
    "node_modules",
    "venv",
    ".venv",
    "env",
    "vendor",
    "__pycache__",
    "dist",
    "build",
    ".next",
    "target",
    ".tox",
    ".mypy_cache",
    ".pytest_cache",
    "site-packages",
    "coverage",
    "bower_components",
}
MAX_SCAN_DEPTH = 4
MAX_SCAN_FILES = 2000
MAX_SCAN_FILE_BYTES = 512 * 1024


@dataclass(frozen=True)
class EnvReference:
    """How a variable is read: the strongest use found, and the first file with it."""

    file: str
    status: str  # REQUIRED, NO_DEFAULT or DEFAULTED


@dataclass
class UndefinedEnv:
    """Variables referenced in code but not defined in any project .env file.

    ``required`` makes the code fail when unset (``os.environ["X"]``);
    ``no_default`` is read without a fallback and may be optional
    (``os.getenv("X")``, ``process.env.X``). Variables the code always reads
    with a fallback are left out. Names map to the file that references them.
    """

    required: dict[str, str] = field(default_factory=dict)
    no_default: dict[str, str] = field(default_factory=dict)

    def __bool__(self) -> bool:
        return bool(self.required or self.no_default)


def scan_env_references(project_root: str) -> dict[str, EnvReference]:
    """
    Map environment variable names referenced in source code to how they are
    read (required, no default, or always with a fallback) and where.

    The walk prunes dependency/build directories and is bounded by depth,
    file count and file size, so it stays fast on large repositories.
    """
    root = Path(project_root).resolve()
    found: dict[str, EnvReference] = {}
    scanned = 0
    for dirpath, dirnames, filenames in os.walk(root):
        depth = len(Path(dirpath).relative_to(root).parts)
        dirnames[:] = sorted(
            d for d in dirnames if d not in _SKIP_DIRS and not d.startswith(".")
        )
        if depth >= MAX_SCAN_DEPTH:
            dirnames[:] = []
        for name in sorted(filenames):
            if Path(name).suffix not in _SOURCE_EXTENSIONS:
                continue
            path = Path(dirpath) / name
            try:
                if path.stat().st_size > MAX_SCAN_FILE_BYTES:
                    continue
                content = path.read_text(encoding="utf-8", errors="ignore")
            except OSError:
                continue
            scanned += 1
            rel = path.relative_to(root).as_posix()
            for pattern, status, default_after in _ENV_REFERENCE_PATTERNS:
                for match in pattern.finditer(content):
                    if default_after and default_after.match(content, match.end()):
                        use = DEFAULTED
                    else:
                        use = status
                    var = match.group(1)
                    known = found.get(var)
                    if known is None or _STATUS_RANK[use] < _STATUS_RANK[known.status]:
                        found[var] = EnvReference(rel, use)
            if scanned >= MAX_SCAN_FILES:
                return found
    return found


def find_env_references(project_root: str) -> dict[str, str]:
    """Names of environment variables referenced in source code -> file."""
    return {name: ref.file for name, ref in scan_env_references(project_root).items()}


def get_required_env_vars(project_root: str) -> list[str]:
    """Names of environment variables referenced in source code."""
    return sorted(scan_env_references(project_root))


def find_undefined_env_vars(project_root: str) -> UndefinedEnv:
    """
    Variables referenced in code but not defined in any project .env file,
    split into required and read-without-default. Names only, never values.
    """
    defined = set(read_env_names(project_root))
    result = UndefinedEnv()
    for name, ref in sorted(scan_env_references(project_root).items()):
        if name in defined:
            continue
        if ref.status == REQUIRED:
            result.required[name] = ref.file
        elif ref.status == NO_DEFAULT:
            result.no_default[name] = ref.file
    return result
