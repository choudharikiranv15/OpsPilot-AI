"""Tests for deterministic fact extraction."""

from __future__ import annotations

from pathlib import Path

import pytest

from opspilot.agents.planner import build_user_prompt
from opspilot.context.env import UndefinedEnv
from opspilot.evidence import build_facts, project_relative


def facts_for(root: Path, **kwargs):
    defaults = {
        "build_output": None,
        "build_source": "build output",
        "logs": None,
        "log_source": None,
        "undefined_env": UndefinedEnv(),
        "commits": None,
    }
    defaults.update(kwargs)
    return build_facts(str(root), **defaults)


def test_log_errors_are_deduplicated_with_counts_and_timestamps_removed(tmp_path):
    logs = (
        "=== logs/app.log ===\n"
        "2026-11-20 10:00:01 INFO started\n"
        "2026-11-20 10:00:02 ERROR Timeout reading from socket (attempt 1)\n"
        "2026-11-20 10:00:03 ERROR Timeout reading from socket (attempt 2)\n"
        "2026-11-20T10:00:04Z ERROR KeyError: 'user'\n"
    )
    facts = [f for f in facts_for(tmp_path, logs=logs) if f.kind == "log_error"]
    assert [(f.text, f.count, f.source) for f in facts] == [
        ("ERROR Timeout reading from socket (attempt 2)", 2, "logs/app.log"),
        ("ERROR KeyError: 'user'", 1, "logs/app.log"),
    ]


def test_traceback_header_is_folded_into_its_exception(tmp_path):
    logs = (
        "2026-11-20 10:05:12 ERROR redis.exceptions.TimeoutError: Timeout\n"
        "2026-11-20 10:05:14 ERROR Traceback (most recent call last):\n"
        '  File "app/main.py", line 42, in handler\n'
        "    order = cache.get(key)\n"
        "            ^^^^^^^^^^^^^^\n"
        "redis.exceptions.TimeoutError: Timeout\n"
        "2026-11-20 10:06:00 INFO recovered\n"
    )
    facts = [f for f in facts_for(tmp_path, logs=logs) if f.kind == "log_error"]
    assert [(f.text, f.count) for f in facts] == [
        ("ERROR redis.exceptions.TimeoutError: Timeout", 2)
    ]


def test_chained_and_unfinished_tracebacks(tmp_path):
    logs = (
        "Traceback (most recent call last):\n"
        '  File "a.py", line 1, in <module>\n'
        "KeyError: 'user'\n"
        "\n"
        "During handling of the above exception, another exception occurred:\n"
        "\n"
        "Traceback (most recent call last):\n"
        '  File "a.py", line 3, in <module>\n'
        "RuntimeError: lookup failed\n"
        "2026-11-20 10:00:00 ERROR Traceback (most recent call last):\n"
        '  File "b.py", line 9, in run\n'
        "2026-11-20 10:00:01 ERROR worker died\n"
        "ERROR Traceback (most recent call last):\n"
    )
    texts = [f.text for f in facts_for(tmp_path, logs=logs) if f.kind == "log_error"]
    assert texts == [
        "KeyError: 'user'",
        "RuntimeError: lookup failed",
        "ERROR worker died",
        "ERROR Traceback (most recent call last):",  # cut off: header is all we have
    ]


def test_info_lines_are_not_facts(tmp_path):
    facts = facts_for(tmp_path, logs="INFO all good\nDEBUG cache warm\n")
    assert [f for f in facts if f.kind == "log_error"] == []


def test_stack_frames_link_to_project_files(tmp_path):
    (tmp_path / "app").mkdir()
    (tmp_path / "app" / "main.py").write_text("x = 1\n", encoding="utf-8")
    logs = (
        "Traceback (most recent call last):\n"
        '  File "/srv/container/app/main.py", line 1, in <module>\n'
        '  File "/usr/lib/python3.12/json/decoder.py", line 9, in decode\n'
        "ValueError: bad\n"
    )
    frames = [f for f in facts_for(tmp_path, logs=logs) if f.kind == "stack_frame"]
    assert frames[0].location == "app/main.py:1"
    assert frames[1].location is None
    assert "outside the project" in frames[1].text


def test_build_output_facts(tmp_path):
    output = "src/app.ts:4:7 - error TS2322: Type 'string' is not assignable to type 'number'.\n"
    facts = facts_for(tmp_path, build_output=output, build_source="stdin")
    assert facts[0].kind == "build_error"
    assert "TS2322: Type 'string' is not assignable" in facts[0].text
    assert "src/app.ts" in facts[0].text
    assert facts[0].source == "stdin"


def test_config_and_change_facts(tmp_path):
    facts = facts_for(
        tmp_path,
        undefined_env=UndefinedEnv(required={"DATABASE_URL": "app/db.py"}),
        commits=[
            {
                "hash": "abc1234",
                "date": "2026-11-20 09:55:00 +0000",
                "author": "dev",
                "message": "Bump redis client",
                "files": ["requirements.txt"],
            }
        ],
    )
    assert [f.kind for f in facts] == ["config", "change"]
    assert "DATABASE_URL (app/db.py)" in facts[0].text
    assert "Bump redis client" in facts[1].text


def test_fact_ids_are_sequential_and_text_is_bounded(tmp_path):
    logs = "\n".join(f"ERROR failure number {'x' * 500} {i}" for i in range(3))
    facts = facts_for(tmp_path, logs=logs)
    assert [f.id for f in facts] == [f"F{i + 1}" for i in range(len(facts))]
    assert all(len(f.text) <= 300 for f in facts)


def test_project_relative_rejects_paths_outside_project(tmp_path):
    outside = tmp_path.parent / "elsewhere.py"
    assert project_relative(str(outside), tmp_path) is None
    assert project_relative("../../etc/passwd", tmp_path) is None


def test_prompt_contains_numbered_facts_inside_delimiters(tmp_path):
    facts = facts_for(tmp_path, logs="ERROR boom\n")
    prompt = build_user_prompt(facts, {"dependencies": []})
    assert prompt.startswith("<facts>\nF1 [log_error")
    assert "</facts>" in prompt


def test_fixer_excerpt_survives_stale_line_numbers(tmp_path):
    from opspilot.agents.fixer import _excerpt
    from opspilot.models import Fact

    (tmp_path / "a.py").write_text("one\ntwo\n", encoding="utf-8")
    fact = Fact(
        id="F1", kind="stack_frame", text="x", source="logs", location="a.py:42"
    )
    excerpt = _excerpt(tmp_path, "a.py", [fact])
    assert "1 | one" in excerpt and "2 | two" in excerpt


def test_exception_classes_are_recognised_in_build_output(tmp_path):
    output = (
        "ModuleNotFoundError: No module named 'redis'\n"
        "java.lang.NullPointerException: user is null\n"
    )
    texts = [f.text for f in facts_for(tmp_path, build_output=output)]
    assert "ModuleNotFoundError: No module named 'redis'" in texts
    assert "java.lang.NullPointerException: user is null" in texts


def test_dependency_hypotheses_may_target_the_manifest(tmp_path):
    from opspilot.agents.fixer import target_files
    from opspilot.models import Fact, Hypothesis

    (tmp_path / "requirements.txt").write_text("flask\n", encoding="utf-8")
    frame = Fact(id="F2", kind="stack_frame", text="x", source="s", location="app.py:2")
    dep = Hypothesis(cause="redis missing", category="dependency", evidence=["F2"])
    bug = Hypothesis(cause="typo", category="code_bug", evidence=["F2"])
    assert target_files([frame], dep, str(tmp_path)) == ["requirements.txt", "app.py"]
    assert target_files([frame], bug, str(tmp_path)) == ["app.py"]


def test_category_normalisation():
    from opspilot.agents.planner import normalize_category

    assert normalize_category("database|network") == "database"
    assert normalize_category("environment_variable|build_error") == "configuration"
    assert normalize_category("Resource-Exhaustion") == "resource_exhaustion"
    assert normalize_category("syntax error") == "code_bug"
    assert normalize_category("something odd") == "other"
    assert normalize_category("") == "other"


TSC_OUTPUT = (
    "src/i18n.ts(10,5): error TS1117: An object literal cannot have multiple "
    "properties with the same name.\n"
    "src/i18n.ts(42,5): error TS1117: An object literal cannot have multiple "
    "properties with the same name.\n"
    "src/i18n.ts(77,5): error TS1117: An object literal cannot have multiple "
    "properties with the same name.\n"
    "src/pages/Index.tsx(86,9): error TS2554: Expected 1 arguments, but got 2.\n"
)


def test_compiler_diagnostics_are_grouped_with_counts_and_locations(tmp_path):
    (tmp_path / "src").mkdir()
    (tmp_path / "src" / "i18n.ts").write_text("x\n" * 80, encoding="utf-8")
    facts = facts_for(tmp_path, build_output=TSC_OUTPUT)
    summary, top, second = facts[0], facts[1], facts[2]
    assert summary.text.startswith("4 errors in 2 files; by code: TS1117 x3, TS2554 x1")
    assert "most affected files: src/i18n.ts (3)" in summary.text
    assert top.count == 3 and top.text.startswith("TS1117: An object literal")
    assert top.location == "src/i18n.ts:10"
    assert second.location is None  # src/pages/Index.tsx does not exist here


def test_mypy_and_go_diagnostics(tmp_path):
    mypy = "app/x.py:12: error: Incompatible types in assignment  [assignment]\n"
    facts = facts_for(tmp_path, build_output=mypy)
    assert facts[0].text.startswith("assignment: Incompatible types")
    go = "./main.go:27:5: undefined: handlerFunc\n"
    facts = facts_for(tmp_path, build_output=go)
    assert "undefined: handlerFunc" in facts[0].text


def test_zero_failure_summaries_are_not_errors(tmp_path):
    logs = "Tests: 12 passed, 0 failed\nFailed: 0\nerrors=0\nERROR real problem\n"
    texts = [f.text for f in facts_for(tmp_path, logs=logs) if f.kind == "log_error"]
    assert texts == ["ERROR real problem"]


def test_config_fact_prefers_names_over_paths_and_stays_bounded(tmp_path):
    few = {
        f"VAR_{i}": f"src/very/deeply/nested/directory/module_{i}.ts" for i in range(4)
    }
    fact = facts_for(tmp_path, undefined_env=UndefinedEnv(required=few))[0]
    assert all(name in fact.text for name in few)  # names kept, paths dropped
    many = {f"VERY_LONG_VARIABLE_NAME_{i}": "src/x.ts" for i in range(20)}
    fact = facts_for(tmp_path, undefined_env=UndefinedEnv(no_default=many))[0]
    assert len(fact.text) <= 300
    assert "VERY_LONG_VARIABLE_NAME_0" in fact.text
    assert fact.text.rstrip().endswith("more")


def test_required_and_optional_env_vars_are_separate_facts(tmp_path):
    env = UndefinedEnv(
        required={"DATABASE_URL": "app/config.py"},
        no_default={"DEBUG": "app/settings.py"},
    )
    required, optional = facts_for(tmp_path, undefined_env=env)
    assert required.kind == optional.kind == "config"
    assert "requires (it fails when they are unset)" in required.text
    assert "DATABASE_URL (app/config.py)" in required.text
    assert "may be optional" in optional.text
    assert "DEBUG (app/settings.py)" in optional.text
    assert "DEBUG" not in required.text


@pytest.mark.parametrize(
    ("output", "kind"),
    [
        (
            'Traceback (most recent call last):\n  File "app/main.py", line 1\n'
            "KeyError: 'DATABASE_URL'\n",
            "runtime_error",
        ),
        ("KeyError: 'DATABASE_URL'\n", "runtime_error"),
        (
            "TypeError: x is not a function\n    at Object.<anonymous> "
            "(/app/index.js:3:5)\nnpm ERR! code ELIFECYCLE\n",
            "runtime_error",
        ),
        (
            "panic: runtime error: index out of range\n\ngoroutine 1 [running]:\n",
            "runtime_error",
        ),
        (
            "FAILED tests/test_a.py::test_x - AssertionError: assert 1 == 2\n"
            "==== 1 failed, 3 passed in 0.12s ====\n",
            "test_failure",
        ),
        (
            "FAIL src/sum.test.js\n  expect(received).toBe(expected)\n"
            "Tests:       1 failed, 2 passed, 3 total\n",
            "test_failure",
        ),
        (TSC_OUTPUT, "build_error"),
        (
            "npm ERR! code ERESOLVE\nnpm ERR! ERESOLVE unable to resolve tree\n",
            "build_error",
        ),
        (
            "ERROR in ./src/index.js\nModuleNotFoundError: Module not found: "
            "Error: Can't resolve './missing'\n",
            "build_error",
        ),
        ("make: *** [all] Error 1\n", "build_error"),
    ],
)
def test_output_errors_are_labelled_by_what_failed(tmp_path, output, kind):
    facts = facts_for(tmp_path, build_output=output, build_source="command output")
    errors = [f for f in facts if f.kind != "stack_frame"]
    assert errors and {f.kind for f in errors} == {kind}


GO_TEST_PLAIN = (
    "--- FAIL: TestSum (0.00s)\n"
    "    sum_test.go:12: Sum(2, 2) = 5; want 4\n"
    "--- FAIL: TestParse (0.00s)\n"
    "    --- FAIL: TestParse/empty (0.00s)\n"
    '        parse_test.go:30: Parse("") returned nil error\n'
    "FAIL\n"
    "FAIL\texample.com/calc\t0.002s\n"
)
GO_TEST_VERBOSE = (
    "=== RUN   TestOK\n"
    "    ok_test.go:5: just a log line\n"
    "--- PASS: TestOK (0.00s)\n"
    "=== RUN   TestSum\n"
    "    sum_test.go:12: Sum(2, 2) = 5; want 4\n"
    "--- FAIL: TestSum (0.00s)\n"
    "FAIL\n"
    "exit status 1\n"
    "FAIL\texample.com/calc\t0.002s\n"
)


def test_go_test_failures_become_facts_with_locations(tmp_path):
    (tmp_path / "calc").mkdir()
    (tmp_path / "calc" / "sum_test.go").write_text("package calc\n" * 20, "utf-8")
    facts = facts_for(tmp_path, build_output=GO_TEST_PLAIN)
    assert {f.kind for f in facts} == {"test_failure"}
    summary, sum_fact, parse_fact = facts
    assert summary.text == (
        "2 Go test(s) failed in example.com/calc: TestSum, TestParse/empty"
    )
    assert sum_fact.text == "TestSum failed at sum_test.go:12: Sum(2, 2) = 5; want 4"
    assert sum_fact.location == "calc/sum_test.go:12"  # found by file name
    assert parse_fact.text.startswith("TestParse/empty failed at parse_test.go:30")
    assert parse_fact.location is None  # no such file in the project


def test_go_test_verbose_output_reports_only_failing_tests(tmp_path):
    facts = facts_for(tmp_path, build_output=GO_TEST_VERBOSE)
    texts = [f.text for f in facts]
    assert texts == [
        "1 Go test(s) failed in example.com/calc: TestSum",
        "TestSum failed at sum_test.go:12: Sum(2, 2) = 5; want 4",
    ]


def test_go_test_panic_keeps_panic_line_and_frames(tmp_path):
    (tmp_path / "calc").mkdir()
    (tmp_path / "calc" / "sum_test.go").write_text("package calc\n" * 20, "utf-8")
    output = (
        "--- FAIL: TestSum (0.00s)\n"
        "panic: runtime error: index out of range [5] with length 3 [recovered]\n"
        "\n"
        "goroutine 7 [running]:\n"
        "example.com/calc.TestSum(0xc000007860)\n"
        "\t/home/ci/work/calc/sum_test.go:12 +0x1d\n"
        "FAIL\texample.com/calc\t0.004s\n"
    )
    facts = facts_for(tmp_path, build_output=output)
    kinds = [f.kind for f in facts]
    assert kinds[:2] == ["test_failure", "test_failure"]
    assert facts[1].text.startswith("panic: runtime error: index out of range")
    frames = [f for f in facts if f.kind == "stack_frame"]
    assert frames and frames[0].location == "calc/sum_test.go:12"


def test_go_test_compile_errors_stay_build_errors(tmp_path):
    output = (
        "# example.com/calc [example.com/calc.test]\n"
        "./sum_test.go:5:2: undefined: Sum\n"
        "FAIL\texample.com/calc [build failed]\n"
    )
    facts = facts_for(tmp_path, build_output=output)
    assert facts[0].kind == "build_error"
    assert "undefined: Sum" in facts[0].text


def test_go_test_output_gets_a_severity():
    from opspilot.tools import collect_evidence

    evidence = collect_evidence({"build_errors": GO_TEST_PLAIN})
    assert (evidence["severity"], evidence["severity_reason"]) == ("P2", "tests failed")


def test_go_fail_lines_in_logs_are_errors(tmp_path):
    texts = [
        f.text for f in facts_for(tmp_path, logs=GO_TEST_PLAIN) if f.kind == "log_error"
    ]
    assert "--- FAIL: TestSum (0.00s)" in texts


# --- fixer: find/replace edits turned into real diffs ---------------------------


def test_apply_edit_exact_and_unique():
    from opspilot.agents.fixer import apply_edit

    text = "a = 1\nb = 2\n"
    assert apply_edit(text, "b = 2", "b = 3") == "a = 1\nb = 3\n"
    assert apply_edit("x\nx\n", "x", "y") is None  # ambiguous
    assert apply_edit(text, "c = 3", "c = 4") is None  # not found


def test_apply_edit_tolerates_wrong_indentation():
    from opspilot.agents.fixer import apply_edit

    text = "def f(items):\n    return sum(i for i in itms)\n"
    result = apply_edit(
        text, "return sum(i for i in itms)", "return sum(i for i in items)"
    )
    assert result == "def f(items):\n    return sum(i for i in items)\n"
    # Model copied with no indentation at all, as a whole line:
    result = apply_edit(
        text, "return sum(i for i in itms)\n", "return sum(i for i in items)\n"
    )
    assert "    return sum(i for i in items)" in result


def _write(path, data: bytes):
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_bytes(data)


def _edit(**kw):
    from opspilot.agents.fixer import _LLMEdit

    return _LLMEdit(**kw)


def test_generated_diff_applies_and_strips_copied_line_numbers(tmp_path):
    import shutil

    from opspilot.agents.fixer import _suggestion_for_file

    _write(tmp_path / "app/util.py", b"def total(items):\n    return sum(itms)\n")
    s = _suggestion_for_file(
        tmp_path,
        "app/util.py",
        [
            _edit(
                file="app/util.py",
                find="    2 |     return sum(itms)",
                replace="    2 |     return sum(items)",
            )
        ],
    )
    assert s.diff.startswith("--- a/app/util.py\n+++ b/app/util.py\n@@")
    assert "-    return sum(itms)\n+    return sum(items)\n" in s.diff
    assert s.check == ("applies" if shutil.which("git") else "not_checked")


def test_generated_diff_keeps_crlf_and_missing_final_newline(tmp_path):
    import shutil

    from opspilot.agents.fixer import _suggestion_for_file

    _write(tmp_path / "a.txt", b"one\r\ntwo")
    s = _suggestion_for_file(
        tmp_path, "a.txt", [_edit(file="a.txt", find="two", replace="three")]
    )
    assert "-two\n\\ No newline at end of file\n" in s.diff
    assert "+three\n\\ No newline at end of file\n" in s.diff
    if shutil.which("git"):
        assert s.check == "applies"


def test_multiple_edits_to_one_file_become_one_diff(tmp_path):
    from opspilot.agents.fixer import _suggestion_for_file

    _write(tmp_path / "r.txt", b"flask==3.0.0\n")
    s = _suggestion_for_file(
        tmp_path,
        "r.txt",
        [
            _edit(
                file="r.txt", find="flask==3.0.0", replace="flask==3.0.0\nredis==5.0.1"
            ),
            _edit(file="r.txt", find="nonexistent", replace="x"),
        ],
    )
    assert s.diff.count("--- a/r.txt") == 1
    assert "+redis==5.0.1\n" in s.diff


def test_unmatched_edits_are_kept_as_non_applying_sketch(tmp_path):
    from opspilot.agents.fixer import _suggestion_for_file

    _write(tmp_path / "r.txt", b"flask\n")
    s = _suggestion_for_file(
        tmp_path, "r.txt", [_edit(file="r.txt", find="django", replace="redis")]
    )
    assert s.check == "does_not_apply"
    assert "could not find this text" in s.diff


def test_no_op_edits_produce_no_suggestion(tmp_path):
    from opspilot.agents.fixer import _suggestion_for_file

    _write(tmp_path / "r.txt", b"flask\n")
    assert (
        _suggestion_for_file(
            tmp_path, "r.txt", [_edit(file="r.txt", find="flask", replace="flask")]
        )
        is None
    )


def test_empty_find_appends_to_file(tmp_path):
    from opspilot.agents.fixer import _suggestion_for_file

    _write(tmp_path / "requirements.txt", b"flask==3.0.0")
    s = _suggestion_for_file(
        tmp_path,
        "requirements.txt",
        [_edit(file="requirements.txt", find="", replace="redis==5.0.1\n")],
    )
    assert "+redis==5.0.1\n" in s.diff


def test_patch_that_breaks_python_syntax_is_flagged(tmp_path):
    import shutil

    from opspilot.agents.fixer import _suggestion_for_file

    _write(tmp_path / "app.py", b"def f():\n    return 1\n")
    s = _suggestion_for_file(
        tmp_path, "app.py", [_edit(file="app.py", find="return 1", replace="return (1")]
    )
    if shutil.which("git"):
        assert s.check == "breaks_syntax"


@pytest.mark.parametrize(
    ("name", "text", "ok"),
    [
        ("a.py", "x = 1\n", True),
        ("a.py", "x = (\n", False),
        ("a.json", '{"a": 1}', True),
        ("a.json", '{"a": }', False),
        ("a.toml", 'a = "b"\n', True),
        ("a.toml", "a = \n", False),
        ("a.js", "this is not checked", True),
    ],
)
def test_syntax_error_detection(name, text, ok):
    from opspilot.agents.fixer import syntax_error

    assert (syntax_error(name, text) is None) is ok
