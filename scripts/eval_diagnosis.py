"""Golden-set evaluation of diagnosis quality.

Runs OpsPilot's diagnosis on a fixed set of realistic failures and reports:

* schema-valid rate   - the model returned usable structured output
* citation validity   - the top hypothesis cites at least one real fact
* category accuracy   - the top hypothesis has an acceptable root-cause category

This needs a real model (it is not part of the unit tests). Examples:

    python scripts/eval_diagnosis.py                       # default local model
    python scripts/eval_diagnosis.py --model qwen2.5:7b
    python scripts/eval_diagnosis.py --provider anthropic  # opt in to a cloud model
    python scripts/eval_diagnosis.py --markdown results.md
"""

from __future__ import annotations

import argparse
import sys
import tempfile
import time
from pathlib import Path

from opspilot.exceptions import LLMError
from opspilot.llm import Deadline, LLMRouter
from opspilot.pipeline import AnalyzeOptions, run_analysis
from opspilot.settings import get_settings

CASES: list[dict] = [
    {
        "name": "python-missing-module",
        "expect": {"dependency"},
        "input": "Traceback (most recent call last):\n"
        '  File "app/main.py", line 2, in <module>\n'
        "    import redis\n"
        "ModuleNotFoundError: No module named 'redis'\n",
    },
    {
        "name": "node-module-not-found",
        "expect": {"dependency", "build"},
        "input": "node:internal/modules/cjs/loader:1080\n"
        "Error: Cannot find module 'express'\n"
        "Require stack:\n- /app/server.js\n",
    },
    {
        "name": "typescript-type-error",
        "expect": {"code_bug", "build"},
        "input": "src/app.ts:4:7 - error TS2322: Type 'string' is not assignable "
        "to type 'number'.\n\nFound 1 error in src/app.ts:4\n",
    },
    {
        "name": "postgres-connection-refused",
        "expect": {"database", "network", "external_service"},
        "input": "psycopg2.OperationalError: could not connect to server: "
        'Connection refused\n\tIs the server running on host "db" and accepting '
        "TCP/IP connections on port 5432?\n",
    },
    {
        "name": "redis-timeout",
        "expect": {"database", "network", "external_service", "resource_exhaustion"},
        "input": "2026-11-20 10:05:12 ERROR redis.exceptions.TimeoutError: Timeout "
        "reading from socket\n2026-11-20 10:05:40 ERROR redis.exceptions.TimeoutError: "
        "Timeout reading from socket\n",
    },
    {
        "name": "java-out-of-memory",
        "expect": {"resource_exhaustion"},
        "input": 'Exception in thread "main" java.lang.OutOfMemoryError: Java heap space\n'
        "\tat com.acme.Cache.load(Cache.java:88)\n",
    },
    {
        "name": "missing-env-var",
        "expect": {"configuration"},
        "input": "Traceback (most recent call last):\n"
        '  File "app/config.py", line 3, in <module>\n'
        '    DB_URL = os.environ["DATABASE_URL"]\n'
        "KeyError: 'DATABASE_URL'\n",
    },
    {
        "name": "permission-denied",
        "expect": {"permissions", "configuration"},
        "input": "PermissionError: [Errno 13] Permission denied: '/var/log/app/app.log'\n",
    },
    {
        "name": "python-syntax-error",
        "expect": {"code_bug", "build"},
        "input": '  File "app/main.py", line 10\n    def handler(:\n'
        "                ^\nSyntaxError: invalid syntax\n",
    },
    {
        "name": "go-nil-pointer",
        "expect": {"code_bug"},
        "input": "panic: runtime error: invalid memory address or nil pointer dereference\n"
        "[signal SIGSEGV: segmentation violation code=0x1 addr=0x0 pc=0x4a2b3c]\n\n"
        "goroutine 1 [running]:\nmain.handler(...)\n\t/app/main.go:27 +0x1c\n",
    },
    {
        "name": "upstream-503",
        "expect": {"external_service", "network"},
        "input": "2026-11-20 10:05:13 ERROR upstream payments-api returned 503 Service "
        "Unavailable (3 retries exhausted)\n",
    },
    {
        "name": "disk-full",
        "expect": {"resource_exhaustion"},
        "input": "OSError: [Errno 28] No space left on device: '/tmp/upload_123'\n",
    },
]


def evaluate(provider: str | None, model: str | None) -> tuple[list[dict], str]:
    settings = get_settings(provider=provider, model=model, deadline=600)
    rows = []
    label = ""
    for case in CASES:
        router = LLMRouter(settings, deadline=Deadline(settings.deadline))
        if not router.ready():
            sys.exit("No permitted provider is ready; run 'opspilot doctor'.")
        with tempfile.TemporaryDirectory() as project:
            started = time.monotonic()
            row = {"name": case["name"], "expect": sorted(case["expect"])}
            try:
                result = run_analysis(
                    AnalyzeOptions(
                        project_root=project,
                        build_output=case["input"],
                        build_source="eval",
                        suggest_fixes=False,
                    ),
                    router,
                )
                top = (
                    (result.diagnosis.hypotheses or [None])[0]
                    if result.diagnosis
                    else None
                )
                row.update(
                    valid=result.diagnosis is not None,
                    cited=bool(top and top.supported),
                    category=top.category if top else "-",
                    correct=bool(top and top.category in case["expect"]),
                    cause=top.cause if top else "",
                )
                if result.llm:
                    label = f"{result.llm.provider} / {result.llm.model}"
            except LLMError as e:
                row.update(
                    valid=False,
                    cited=False,
                    category="error",
                    correct=False,
                    cause=str(e)[:80],
                )
            row["seconds"] = round(time.monotonic() - started, 1)
        rows.append(row)
        mark = "ok " if row["correct"] else "MISS"
        print(
            f"[{mark}] {row['name']:<28} {row['category']:<20} {row['seconds']:>5}s",
            flush=True,
        )
    return rows, label


def summary(rows: list[dict]) -> dict[str, str]:
    n = len(rows)

    def pct(key: str) -> str:
        hits = sum(1 for r in rows if r[key])
        return f"{hits}/{n} ({100 * hits / n:.0f}%)"

    return {
        "schema-valid": pct("valid"),
        "top hypothesis cites a real fact": pct("cited"),
        "category accuracy": pct("correct"),
    }


def to_markdown(rows: list[dict], label: str) -> str:
    lines = [f"### {label}", ""]
    lines += [f"- **{k}:** {v}" for k, v in summary(rows).items()]
    median = sorted(r["seconds"] for r in rows)[len(rows) // 2]
    lines += [f"- **median time per case:** {median}s", ""]
    lines += [
        "| Case | Expected | Got | Cites a fact | Top hypothesis |",
        "|---|---|---|---|---|",
    ]
    for r in rows:
        cause = r["cause"].replace("|", "/")[:90]
        lines.append(
            f"| {r['name']} | {', '.join(r['expect'])} | {r['category']}"
            f"{'' if r['correct'] else ' ✗'} | {'yes' if r['cited'] else 'no'} | {cause} |"
        )
    return "\n".join(lines) + "\n"


# Patch evaluation: small broken projects where the right fix is known.
# The fixed file must contain at least one of the "expect" strings.
FIX_CASES: list[dict] = [
    {
        "name": "python-missing-dependency",
        "files": {
            "requirements.txt": "flask==3.0.0\n",
            "app/main.py": "from flask import Flask\nimport redis\n\napp = Flask(__name__)\n",
        },
        "input": "Traceback (most recent call last):\n"
        '  File "app/main.py", line 2, in <module>\n    import redis\n'
        "ModuleNotFoundError: No module named 'redis'\n",
        "check_file": "requirements.txt",
        "expect": ["redis"],
    },
    {
        "name": "python-name-typo",
        "files": {
            "app/util.py": "def total(items):\n"
            "    return sum(item.price for item in itms)\n",
        },
        "input": "Traceback (most recent call last):\n"
        '  File "app/util.py", line 2, in total\n'
        "    return sum(item.price for item in itms)\n"
        "NameError: name 'itms' is not defined\n",
        "check_file": "app/util.py",
        "expect": ["for item in items"],
    },
    {
        "name": "python-missing-env-key",
        "files": {
            "app/config.py": 'import os\n\nDB_URL = os.environ["DATABASE_URL"]\n',
        },
        "input": "Traceback (most recent call last):\n"
        '  File "app/config.py", line 3, in <module>\n'
        '    DB_URL = os.environ["DATABASE_URL"]\n'
        "KeyError: 'DATABASE_URL'\n",
        "check_file": "app/config.py",
        "expect": ["getenv(", ".get("],
    },
    {
        "name": "js-undefined-property",
        "files": {
            "src/user.js": "function displayName(user) {\n"
            "  return user.profile.name.toUpperCase();\n"
            "}\n\nmodule.exports = { displayName };\n",
        },
        "input": "TypeError: Cannot read properties of undefined (reading 'name')\n"
        "    at displayName (/app/src/user.js:2:23)\n",
        "check_file": "src/user.js",
        "expect": [
            "?.",
            "user.profile &&",
            "if (!user.profile) return",
            "if (!user || !user.profile) return",
        ],
    },
    {
        "name": "ts-type-mismatch",
        "files": {
            "src/app.ts": 'let count: number = 0;\ncount = "5";\nconsole.log(count);\n',
        },
        "input": "src/app.ts(2,1): error TS2322: Type 'string' is not assignable to "
        "type 'number'.\n",
        "check_file": "src/app.ts",
        "expect": ["count = 5", "Number(", "parseInt("],
    },
]


def evaluate_fixes(provider: str | None, model: str | None) -> list[dict]:
    """Apply rate and fix rate of proposed patches (patches are applied to temp copies)."""
    import shutil
    import subprocess

    settings = get_settings(provider=provider, model=model, deadline=900)
    rows = []
    for case in FIX_CASES:
        with tempfile.TemporaryDirectory() as project:
            root = Path(project)
            for rel, content in case["files"].items():
                (root / rel).parent.mkdir(parents=True, exist_ok=True)
                (root / rel).write_bytes(content.encode())
            started = time.monotonic()
            row = {
                "name": case["name"],
                "proposed": 0,
                "applies": False,
                "fixed": False,
            }
            try:
                result = run_analysis(
                    AnalyzeOptions(
                        project_root=project,
                        build_output=case["input"],
                        build_source="eval",
                        min_confidence=0.0,
                    ),
                    LLMRouter(settings, deadline=Deadline(settings.deadline)),
                )
                row["proposed"] = len(result.suggestions)
                good = [s for s in result.suggestions if s.check == "applies"]
                row["applies"] = bool(good)
                git = shutil.which("git")
                for s in good:
                    patch = root / ".eval.patch"
                    patch.write_bytes(s.diff.encode())
                    for strip in ("-p1", "-p0"):
                        done = subprocess.run(
                            [
                                git,
                                "apply",
                                "--recount",
                                "--unidiff-zero",
                                strip,
                                str(patch),
                            ],
                            cwd=project,
                            capture_output=True,
                        )
                        if done.returncode == 0:
                            break
                    text = (root / case["check_file"]).read_text(encoding="utf-8")
                    if any(e in text for e in case["expect"]):
                        row["fixed"] = True
                        break
            except LLMError as e:
                row["error"] = str(e)[:80]
            row["seconds"] = round(time.monotonic() - started, 1)
        rows.append(row)
        print(
            f"[{'fix' if row['fixed'] else 'app' if row['applies'] else '---'}] "
            f"{row['name']:<28} proposed={row['proposed']} {row['seconds']:>5}s",
            flush=True,
        )
    n = len(rows)
    print()
    print(f"a patch was proposed: {sum(r['proposed'] > 0 for r in rows)}/{n}")
    print(f"a patch applies:      {sum(r['applies'] for r in rows)}/{n}")
    print(f"the patch fixes it:   {sum(r['fixed'] for r in rows)}/{n}")
    return rows


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    parser.add_argument("--provider")
    parser.add_argument("--model")
    parser.add_argument("--markdown", help="write results as Markdown to this file")
    parser.add_argument(
        "--fixes", action="store_true", help="evaluate proposed patches instead"
    )
    args = parser.parse_args()
    if args.fixes:
        evaluate_fixes(args.provider, args.model)
        return
    rows, label = evaluate(args.provider, args.model)
    print()
    for key, value in summary(rows).items():
        print(f"{key}: {value}")
    if args.markdown:
        Path(args.markdown).write_text(to_markdown(rows, label), encoding="utf-8")


if __name__ == "__main__":
    main()
