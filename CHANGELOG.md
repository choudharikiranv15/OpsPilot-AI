# Changelog

All notable changes to this project are documented here. The format follows [Keep a Changelog](https://keepachangelog.com/en/1.1.0/) and the project uses [Semantic Versioning](https://semver.org/). While the version is 0.x, minor releases may contain breaking changes.

## [Unreleased]

### Added

- **GitHub Action** (`uses: choudharikiranv15/OpsPilot-AI@v0.3.0`): runs a command (`run:`) or analyses captured output (`log-file:`) and, on failure, writes the job summary and annotations, keeping the command's exit code. Facts only by default; `provider:` opts in to an AI diagnosis and `comment: true` to a pull-request comment. Installs OpsPilot from the action's own version into a private virtual environment. Outputs `facts`, `severity`, `top-cause` and `report`.
- `--github` for `analyze` and `run`: in GitHub Actions, writes the report to the job summary, annotates the files and lines the facts point to (a stack frame gets the error it belongs to), and sets the step outputs `facts`, `severity` and `top-cause`. Text written to the summary and annotations is passed through secret redaction.
- `--github-comment`: also posts the report as a pull-request comment and updates that same comment on later runs instead of adding new ones. A missing token, a run that is not for a pull request, or the read-only token of a pull request from a fork only produce a note; the step's result is not affected. Needs `permissions: pull-requests: write`.

## [0.2.1] - 2026-12-28

More accurate facts and safer suggestions.

### Changed

- **Severity is estimated from the content.** It used to be P1 for any failing build or command output. Now out-of-memory errors or more than 10 HTTP 5xx responses give P0; database or connection errors, more than 5 HTTP 5xx responses or a crashed program give P1; a failed build or test run, any HTTP 5xx or many timeouts give P2; anything else P3. The most severe signal from command output and logs wins, and its reason is shown next to the label (`severity_reason` in `--json`).
- **Errors from command output are labelled by what failed.** Facts from `run`, `--stdin`, `--error` and `--build-cmd` output have the kind `runtime_error` (exception, panic, crash), `test_failure` (failing test run) or `build_error` (compiler, bundler, package manager) instead of always `build_error`. The `--json` fields are unchanged (`schema_version` stays `"1"`), but `kind` has the two new values.

### Fixed

- Suggested next steps are now checked, not only asked for, to be read-only: steps containing commands that delete or change data or systems (`rm -rf`, `DROP`/`TRUNCATE`/`DELETE FROM`, `FLUSHALL`, `kubectl delete`, `docker ... prune`, `git reset --hard`, force pushes, `terraform destroy`, `kill -9`, ...) are removed and a warning says how many. `--json` diagnoses have a new `removed_next_steps` count.
- A hypothesis whose cause is only a category word (for example "configuration" or "database issue") is no longer accepted as is. OpsPilot asks the model once more for the specific cause; if it is still vague, the hypothesis is shown as "Unspecified ... problem", ranked below specific ones, and gets no patch. `--json` hypotheses have a new `specific` field.
- A Python traceback in a log no longer produces an empty "ERROR Traceback (most recent call last):" fact. The header is folded into the exception line that ends the traceback, so a repeated error is counted once instead of appearing as two unrelated facts.
- `go test` failures produced no facts (Go prints `--- FAIL:` and `FAIL`, which the error-line matcher missed). Failing tests are now reported with a summary fact and one fact per `t.Error`/`t.Fatal` message, linked to the test file; subtests, `-v` output and panics inside tests are handled, and compile errors in tests stay `build_error`.
- Environment variables that the code reads with a fallback (`os.getenv("X", "default")`, `os.environ.get("X") or ...`, `process.env.X || ...`, `ENV.fetch("X", ...)`, `getenv('X') ?: ...`) or sets itself are no longer reported as undefined. The others are reported as two facts: variables the code cannot run without (`os.environ["X"]`, `ENV.fetch("X")`) and variables read without a default, which may be optional.

## [0.2.0] - 2026-12-28

A substantial rework based on an end-to-end audit. Focus: correctness, privacy, and honest output.

### Breaking changes

- **No silent cloud fallback.** OpsPilot only sends data to a provider you chose (with `opspilot setup`, `OPSPILOT_PROVIDER` or `--provider`). With nothing chosen it uses a local Ollama only, unless `--allow-cloud` is given.
- **Configuration moved.** OpsPilot no longer loads the analysed project's `.env` (or any `.env` found by searching upwards) into its own environment. Put API keys in your shell environment or in `~/.config/opspilot/config.env`. See `config.env.example`.
- Default Ollama model is now `llama3` (8B), called through Ollama's HTTP API. Missing models are reported with the `ollama pull` command instead of being downloaded implicitly.
- The HuggingFace provider was removed (its endpoint was retired).
- Output format changed: facts, hypotheses with citations, and dry-run patches. `--json` output has a new schema (`schema_version: "1"`).
- Automatic log discovery reads only `*.log` files; root-level `*.txt`/`*.jsonl` files are no longer treated as logs.
- `cw://` sources use `cw://GROUP::STREAM` (the old `cw://group/stream` still works when the group has no `/`).
- `opspilot troubleshoot` is deprecated (hidden). Its checks are part of `analyze`, and it now runs `analyze --no-llm`.
- `--mode deep` is deprecated (it was always identical to `quick`); `--mode explain` is replaced by `--no-llm`.
- The incident history file now stores only minimal fields. Older entries are slimmed automatically.
- Python 3.11+ is required.
- Minimum dependency versions raised: `rich>=15`, `typer>=0.29.2`.

### Added

- Deterministic, numbered facts (`F1`, `F2`, ...) from logs, build output, stack frames, undefined environment variables, and optional git history.
- Diagnosis hypotheses must cite facts; citations are validated, and unsupported hypotheses are labelled as guesses.
- Dry-run patches only for files the evidence points to. The model returns find/replace edits; OpsPilot matches them against the real file (tolerating indentation and copied line numbers), builds the unified diff itself, and checks it with `git apply --check`. In our tests this raised the share of patches that apply from 0/5 to 5/5 (3/5 actually fix the problem).
- `opspilot setup` connects a model provider in one step: pick a provider, paste the key (hidden), pick a model from the provider's live list, and a test request confirms it works. Also non-interactive (`--provider X --yes`) for CI. When `analyze` or `run` finds no model connected and a person is at the terminal, they offer to run setup on the spot (never in scripts, pipes, CI or with `--json`).
- Hosted providers: OpenAI, Anthropic, Google Gemini, Groq, OpenRouter, DeepSeek, Mistral, xAI, Together AI, Fireworks AI, Azure OpenAI (v1 API, deployment names), Hugging Face Inference Providers, and any OpenAI-compatible endpoint (`--provider custom` with `OPSPILOT_CUSTOM_BASE_URL`), plus local Ollama. Standard key variables (`OPENAI_API_KEY`, `GROQ_API_KEY`, ...) are recognised.
- When no model is set, a current chat model is chosen from the provider's model list instead of a hard-coded ID that may be retired.
- Clear errors for an unknown provider, a missing key (with the URL to get one), a rejected key, and a model the provider does not offer. When keys are set but no provider is chosen, the message names the `--provider` to use.
- `opspilot doctor` shows configuration and provider readiness, and checks the API key and model without spending tokens.
- Rate limits: OpsPilot waits as long as the provider asks (`Retry-After`, Gemini's `retryDelay`; at most 60 s) and says so. An account with no credit (HTTP 402, or OpenAI's `insufficient_quota`) or a revoked key fails at once with a clear message instead of being retried.
- `opspilot run -- <command>` runs a build or test command with live output and, only if it fails, analyses that output; it exits with the command's exit code.
- `--provider`, `--model`, `--allow-cloud`, `--no-llm`, `--no-fix`, `--no-redact`; `--log-source` is repeatable.
- Redaction of likely secrets and emails before any text is sent to a model.
- Patches that fail `git apply --check`, or that would leave a Python, JSON or TOML file unparseable, are hidden in terminal output unless `--verbose` is given (they remain in `--json` and reports).
- `python -m opspilot`.
- Documentation consolidated into one user guide (README: usage, privacy, configuration, troubleshooting), `SECURITY.md`, and `docs/DEVELOPMENT.md` for contributors.

### Fixed

- A clean install of the development branch failed with `ModuleNotFoundError: requests`.
- `opspilot troubleshoot` crashed (`TypeError`) and, when patched, stopped early whenever history existed.
- `.env` values were printed and saved in `--mode explain` output and reports.
- `--json` output was not valid JSON (status text was printed to stdout).
- Reports always had an empty `suggestions` list and showed an unverified confidence value.
- Log lines or model output containing `[...]` could crash the CLI or inject terminal hyperlinks.
- `--build-cmd` failed on Windows for `npm`/`ng` (`.cmd` shims) and with backslash paths, and discarded all output on timeout.
- `--stdin` ignored input that arrived after 0.1 s on Linux/macOS.
- A corrupt history file made every run fail.
- Canned Redis diffs were suggested for projects that don't contain the files they patch.
- Retries no longer apply to permanent errors (e.g. invalid API key), and every run has an overall time budget.
- Remote log sources are size-capped and their identifiers validated before being passed to `kubectl`/`aws`.
- Cargo inline-table versions, Gradle Kotlin-DSL dependencies, and files in a repository's first commit are now parsed correctly.
- Compiler diagnostics (tsc, mypy, go/gcc/clang/rustc-style) are grouped by error code with counts, file and line, plus a summary of totals and the most affected files. Previously only the first 10 errors were kept, without locations. Found by testing on a real TypeScript project with 140 errors, 106 of them in one file.
- Summary lines that report zero problems (`Failed: 0`, `0 failed`) are no longer treated as errors.
- The "undefined environment variables" fact no longer cuts names off mid-word.
- HTTP status codes are counted only in an HTTP context (not ports, line numbers or durations).

### Removed

- Unused modules: async provider stack, graph engine, Redis memory backend, mitigation playbooks, duplicate logging, runbook matcher, `.opspilot.json` loader.
- Unused optional extras (`redis`, `aws`, `k8s`) and the `httpx`/`structlog` dependencies.

### Project

- One CI workflow: lint, test matrix (Linux/macOS/Windows × Python 3.11-3.13), clean-wheel install smoke tests, security scans (gitleaks, pip-audit, bandit), and tag-triggered publishing via PyPI Trusted Publishing.
- Test suite grew from 58 to 250 tests; line coverage from 21% to about 91%.

## [0.1.0] - [0.1.6] - 2026-02-03 to 2026-02-05

Initial PyPI releases of `opspilot-ai`: the `analyze` command with planner, verifier and fixer LLM agents, multi-provider fallback (Ollama, Gemini, OpenRouter, HuggingFace), production log fetching, deployment correlation, and severity classification.

[Unreleased]: https://github.com/choudharikiranv15/OpsPilot-AI/compare/v0.2.1...main
[0.2.1]: https://github.com/choudharikiranv15/OpsPilot-AI/compare/v0.2.0...v0.2.1
[0.2.0]: https://github.com/choudharikiranv15/OpsPilot-AI/releases/tag/v0.2.0
