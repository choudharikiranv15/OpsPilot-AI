"""Reading and updating the user config file (~/.config/opspilot/config.env)."""

from __future__ import annotations

import os
import re
import tempfile
from pathlib import Path

_LINE = re.compile(r"^\s*(?:export\s+)?([A-Za-z_][A-Za-z0-9_]*)\s*=")


def update_config_file(path: Path, updates: dict[str, str | None]) -> None:
    """
    Set (or, with None, remove) variables in a dotenv-style file, keeping other
    lines and comments. Written atomically; owner-only permissions on POSIX.
    """
    lines = path.read_text(encoding="utf-8").splitlines() if path.is_file() else []
    remaining = dict(updates)
    output: list[str] = []
    for line in lines:
        match = _LINE.match(line)
        if match and match.group(1) in remaining:
            value = remaining.pop(match.group(1))
            if value is not None:
                output.append(f"{match.group(1)}={_quote(value)}")
            continue
        output.append(line)
    for name, value in remaining.items():
        if value is not None:
            output.append(f"{name}={_quote(value)}")

    path.parent.mkdir(parents=True, exist_ok=True)
    fd, tmp = tempfile.mkstemp(prefix=".config.", dir=path.parent)
    try:
        with os.fdopen(fd, "w", encoding="utf-8", newline="\n") as handle:
            handle.write("\n".join(output).rstrip("\n") + "\n")
        if os.name != "nt":
            os.chmod(tmp, 0o600)
        os.replace(tmp, path)
    except BaseException:
        Path(tmp).unlink(missing_ok=True)
        raise


def _quote(value: str) -> str:
    if re.fullmatch(r"[A-Za-z0-9_./:@+-]*", value):
        return value
    escaped = value.replace("\\", "\\\\").replace('"', '\\"')
    return f'"{escaped}"'
