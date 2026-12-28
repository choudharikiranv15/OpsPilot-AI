# OpsPilot

[![PyPI](https://img.shields.io/pypi/v/opspilot-ai.svg)](https://pypi.org/project/opspilot-ai/)
[![Python 3.11+](https://img.shields.io/badge/python-3.11%2B-blue.svg)](https://www.python.org/downloads/)
[![CI](https://github.com/choudharikiranv15/OpsPilot-AI/actions/workflows/ci.yml/badge.svg)](https://github.com/choudharikiranv15/OpsPilot-AI/actions/workflows/ci.yml)
[![License: MIT](https://img.shields.io/badge/License-MIT-yellow.svg)](LICENSE)

**OpsPilot explains why your build or app is failing, using evidence from your own logs. It works with the model provider you choose: OpenAI, Anthropic, Gemini, Groq, OpenRouter and other hosted APIs, or a local Ollama model.**

You point it at a failure (build output, a stack trace, or log files), and OpsPilot:

1. **Extracts facts deterministically** (no AI): error lines, grouped compiler errors with counts and locations, stack frames in your code, environment variables your code reads without a fallback but your `.env` doesn't define (the ones the code cannot run without are listed separately), and optionally recent commits. Each fact gets an ID (`F1`, `F2`, ...).
2. **Asks your chosen LLM** for up to three root-cause hypotheses. Each one **must cite the facts it relies on**. Citations are checked, and a hypothesis that cites nothing is marked as a guess.
3. **Optionally proposes dry-run patches** for files the evidence points to. The model describes the change; OpsPilot matches it against your real file, builds the diff itself, and checks it with `git apply --check`. **OpsPilot never modifies your files.**

> **Status: alpha.** See [CHANGELOG.md](CHANGELOG.md).

## Install

OpsPilot needs Python 3.11+. Install it with [pipx](https://pipx.pypa.io), which keeps it isolated from your projects:

```bash
pipx install opspilot-ai
```

## Connect a model

Run the setup once (or just start using OpsPilot: the first time it needs a model, it offers to run this for you):

```bash
opspilot setup
```

It asks which provider you want, takes your API key (hidden input), lets you pick a model from the provider's current list, sends one tiny test request, and saves the result to `~/.config/opspilot/config.env`. After that, every command uses that provider automatically. Run `opspilot doctor` at any time to check the connection.

| Provider | `--provider` | API key variable | Get a key |
|---|---|---|---|
| OpenAI | `openai` | `OPENAI_API_KEY` | <https://platform.openai.com/api-keys> |
| Anthropic (Claude) | `anthropic` | `ANTHROPIC_API_KEY` | <https://console.anthropic.com/settings/keys> |
| Google Gemini | `gemini` | `GOOGLE_API_KEY` or `GEMINI_API_KEY` | <https://aistudio.google.com/apikey> |
| Groq | `groq` | `GROQ_API_KEY` | <https://console.groq.com/keys> |
| OpenRouter (many models, one key) | `openrouter` | `OPENROUTER_API_KEY` | <https://openrouter.ai/keys> |
| DeepSeek | `deepseek` | `DEEPSEEK_API_KEY` | <https://platform.deepseek.com/api_keys> |
| Mistral | `mistral` | `MISTRAL_API_KEY` | <https://console.mistral.ai/api-keys> |
| xAI (Grok) | `xai` | `XAI_API_KEY` | <https://console.x.ai> |
| Together AI | `together` | `TOGETHER_API_KEY` | <https://api.together.ai/settings/api-keys> |
| Fireworks AI | `fireworks` | `FIREWORKS_API_KEY` | <https://fireworks.ai/account/api-keys> |
| Azure OpenAI (Azure AI Foundry) | `azure` | `AZURE_OPENAI_API_KEY` plus `AZURE_OPENAI_ENDPOINT`; the model is your deployment name | your resource's *Keys and Endpoint* page in the Azure portal |
| Hugging Face Inference Providers (needs credits or PRO) | `huggingface` | `HF_TOKEN` (fine-grained, "Make calls to Inference Providers") | <https://huggingface.co/settings/tokens> |
| Any OpenAI-compatible API (company gateway, LiteLLM, vLLM, LM Studio...) | `custom` | `OPSPILOT_CUSTOM_API_KEY` (optional) plus `OPSPILOT_CUSTOM_BASE_URL` | your provider |
| Ollama (local, private) | `ollama` | none | <https://ollama.com/download> |

If you already export one of these key variables, `opspilot setup` finds it and you only need to press Enter. For scripts and CI, skip the questions: `opspilot setup --provider groq --yes` (the key comes from the environment and the recommended model is used). You can also skip setup and pass `--provider` (and optionally `--model`) on each command.

When no model is set, OpsPilot picks a current chat model from the provider's live model list, so you are not stuck on a retired model ID.

**Running locally instead.** Install [Ollama](https://ollama.com/download), run `ollama pull llama3` (8B, about 4.7 GB), then `opspilot setup --provider ollama`. Nothing then leaves your machine. Small local models (3B and below) are much weaker: on our 12-case evaluation, `llama3.2` (3B) picked the right root-cause category 9-10 times out of 12 and `llama3` (8B) 10-11 times, depending on the run. `opspilot doctor` warns about small models.

## Use it

The simplest way: put `opspilot run --` in front of any build or test command. The command runs as usual with its output shown live; if it fails, OpsPilot analyses the output. It exits with the command's own exit code, so it works in scripts and CI too.

```bash
opspilot run -- npm run build
opspilot run -- pytest -x
opspilot run --no-llm -- go build ./...     # facts only
```

Or give `opspilot analyze` the failure directly, from your project directory:

```bash
# Pipe a failing build or test run
npm run build 2>&1 | opspilot analyze --stdin
pytest -x 2>&1 | opspilot analyze --stdin

# Or let OpsPilot run the command (no shell; output is captured)
opspilot analyze --build-cmd "npm run build"

# Paste an error
opspilot analyze --error "ModuleNotFoundError: No module named 'redis'"

# Analyse logs (by default: *.log files in ./logs, ./log, ./var/log and the project root)
opspilot analyze
opspilot analyze --log-source /var/log/myapp/error.log

# Include recent git commits as evidence
opspilot analyze --deployment-analysis --since-hours 24

# Facts only: no LLM, nothing leaves your machine
opspilot analyze --no-llm

# Save a report, or get JSON for scripts and CI
opspilot analyze -o report.md
opspilot analyze --json > result.json
```

`--log-source` also accepts `https://` URLs, `s3://bucket/key` (needs the AWS CLI), `k8s://NAMESPACE/POD` or `k8s://NAMESPACE/POD/CONTAINER` (needs `kubectl`), and `cw://LOG_GROUP::LOG_STREAM` (needs the AWS CLI). Every source is capped at the most recent 5 MB.

`--build-cmd` runs the command you give with your own permissions in the current directory, without a shell (no `&&`, pipes or `$VAR` expansion), and stops it after `OPSPILOT_BUILD_TIMEOUT` seconds. Long-running commands such as dev servers are not suitable; pipe a one-shot build into `--stdin` instead.

### Example

A service log with Redis timeouts, an HTTP 503 and a refused Postgres connection, using the default `llama3`. This is real output from [`tests/fixtures/sample_project`](tests/fixtures/sample_project):

```text
Observed facts (extracted directly, no AI)
  F1 [log_error] logs/app.log: ERROR GET /api/orders failed with status 503
  F2 [log_error x2] logs/app.log: ERROR redis.exceptions.TimeoutError: Timeout reading from socket
  F3 [log_error] logs/app.log: ERROR psycopg2.OperationalError: connection refused to db:5432
  F4 [log_summary] logs: Log summary: HTTP status codes 503×1; 4 timeout mentions; database/cache
     errors: redis.exceptions.TimeoutError, psycopg2.OperationalError; 1 stack trace markers
  F5 [stack_frame] logs: Stack frame at app/main.py:42
  F6 [config] source code scan: Environment variables read without a default that are not defined
     in the project's .env files (they may be optional or set at runtime): DATABASE_URL (app/main.py)

Diagnosis (AI-generated)
A Flask-based application is experiencing errors with its database and cache layers, resulting in
HTTP status code 503.
  1. Database connection refused  (resource_exhaustion, model confidence 0.80)
     cites F3
  2. Redis timeout  (dependency, model confidence 0.60)
     cites F2
  3. Missing or incorrect DATABASE_URL environment variable  (configuration, model confidence 0.50)
     cites F1, F4, F6

Suggested next checks (review before running)
  - Check the DATABASE_URL environment variable is set correctly; Verify that the database service
    is running and accepting connections; Inspect the Redis configuration for any issues.

1 proposed patch(es) could not be applied safely to your files and are hidden (see --verbose,
--json or -o report.md).

LLM: ollama (llama3, local) · 2 request(s) · 0 value(s) redacted · 79.1s
```

On a real TypeScript project with 140 compiler errors, the facts lead with `140 errors in 15 files; by code: TS1117 x106, ...; most affected files: src/i18n.ts (106)`, which points straight at the main problem.

### Reading the results

| Section | Produced by | How much to trust it |
|---|---|---|
| **Observed facts** | Deterministic parsing | Exactly what is in your inputs |
| **Diagnosis** | The LLM | A hypothesis. Check the cited facts. "Cites no extracted fact" means it is a guess. "Unspecified ... problem" means the model named only a category, even when asked again; no patch is proposed for it. |
| **Suggested next checks** | The LLM | Read-only checks to confirm the cause. Steps with commands that delete or change data (`rm -rf`, `DROP TABLE`, `kubectl delete`, `git reset --hard`, ...) are removed, with a warning. The filter is pattern-based, so still review before running. |
| **Dry-run patches** | The LLM, then checked | A patch that "applies cleanly" matches your current file, but that doesn't make it correct: across our test runs with `llama3`, 4-5 of 5 patches applied and only 2-4 of 5 actually fixed the problem. Review before applying. If the model's change can't be matched to your file, it is hidden unless you use `--verbose`. |

"Model confidence" is the model's own estimate, not a measured probability. `--verbose` shows every extracted fact.

Exit codes for `analyze`: `0` success, `1` error (bad log source, LLM failure, ...), `2` usage or setup problem (no ready provider, invalid options). `opspilot run` exits with the wrapped command's exit code; if no LLM is ready it still shows the extracted facts.

## In GitHub Actions

Run a step through the OpsPilot action. If the command fails, the job summary shows the facts, the failing lines in your code get annotations, and the step still fails with the command's exit code. By default no AI is used and nothing is sent anywhere.

```yaml
- uses: choudharikiranv15/OpsPilot-AI@v0.3.0
  with:
    run: npm test
```

For output captured by an earlier step:

```yaml
- run: npm run build 2>&1 | tee build-output.txt
- if: failure()
  uses: choudharikiranv15/OpsPilot-AI@v0.3.0
  with:
    log-file: build-output.txt
```

With an AI diagnosis and a pull-request comment (this sends the facts to the provider you name):

```yaml
permissions:
  contents: read
  pull-requests: write   # only needed for comment: true

steps:
  - uses: actions/checkout@v4
  - uses: choudharikiranv15/OpsPilot-AI@v0.3.0
    with:
      run: pytest
      provider: groq
      comment: true
    env:
      GROQ_API_KEY: ${{ secrets.GROQ_API_KEY }}
```

| Input | Default | Meaning |
|---|---|---|
| `run` | | Command to run with bash. Use either `run` or `log-file`. |
| `log-file` | | File of captured output to analyse instead; the step then succeeds. |
| `working-directory` | `.` | The project to analyse. |
| `provider` / `model` | | LLM provider and model for an AI diagnosis. Empty: facts only. |
| `comment` | `false` | Also post the report as a pull-request comment, updated on later runs. |
| `github-token` | `github.token` | Token for the comment. |

Outputs: `facts` (count), `severity` (P0-P3), `top-cause` (the AI's top cause when it cites a fact) and `report` (path of the JSON report, e.g. for `actions/upload-artifact`).

- The action needs Python 3.11+ on the runner (GitHub-hosted runners have it; elsewhere add `actions/setup-python` first). It installs OpsPilot from the action's own version into a private virtual environment, so your job's Python setup is not changed.
- Text in the summary, annotations and comment passes through the same secret redaction as prompts. Job summaries are visible to anyone who can see the workflow runs, which for a public repository is everyone.
- Pull requests from forks get a read-only token, so `comment: true` only prints a note there.
- Without the action, any workflow step can run `opspilot run --github -- npm test` (and `--github-comment`) after `pipx install opspilot-ai`.

## Privacy

OpsPilot sends data only to the provider you chose (with `opspilot setup`, `OPSPILOT_PROVIDER` or `--provider`), and prints the provider and model before the first request.

| Setting | Where your data can go |
|---|---|
| A provider chosen in setup or with `--provider` | Only that provider. |
| Nothing chosen | Only a local Ollama. OpsPilot never switches to a cloud provider on its own, even when API keys are set; it tells you which keys it found instead. |
| `--allow-cloud` | Local Ollama first, then any cloud provider that has a key. |
| `--no-llm` | Nowhere. |

- **Secrets:** `.env` files are read for variable **names only**; values never reach output, reports or prompts. Docker files are reported by name only. Before anything is sent to a model, likely secrets (API keys, tokens, passwords in `key=value` pairs or URLs, private keys, emails) are masked, and the output reports how many. Disable this with `--no-redact`.
- **What is sent:** the numbered facts, a small project summary (top-level file names, dependency list, `.env` variable names) and, when proposing a patch, short excerpts of the files the evidence points to. OpsPilot prints the provider and model before it sends anything.
- **What is stored:** `~/.opspilot_memory.json` keeps up to 100 entries (project path, time, top hypothesis and an error fingerprint) for "seen before" hints. Delete it to clear the history. Reports are written only where you ask (`-o`).
- **Isolation:** OpsPilot never loads the analysed project's `.env` into its own process, so a repository you are debugging cannot change where OpsPilot sends data.

Redaction is a safety net, not a guarantee, which is why a cloud provider is only used after you choose it. The provider's own data-retention policy applies to what you send it.

## Configuration

Settings come from command-line flags, environment variables, or `~/.config/opspilot/config.env` (dotenv syntax; see [config.env.example](config.env.example), or set `OPSPILOT_CONFIG_FILE`).

| Variable | Default | Meaning |
|---|---|---|
| `OPSPILOT_PROVIDER` | `auto` | A `--provider` name from [Connect a model](#connect-a-model), or `auto` (local Ollama only). Set by `opspilot setup`. |
| `OPSPILOT_MODEL` | chosen automatically | Model for the selected provider. Set by `opspilot setup`. |
| Provider API keys | | The variables listed in [Connect a model](#connect-a-model). Also accepted with an `OPSPILOT_` prefix, or in the config file. |
| `OPSPILOT_CUSTOM_BASE_URL` | | Base URL for `--provider custom`, usually ending in `/v1` |
| `AZURE_OPENAI_ENDPOINT` | | Your Azure OpenAI resource URL (`https://NAME.openai.azure.com`); `/openai/v1` is added if missing |
| `OPSPILOT_ALLOW_CLOUD` | `false` | With `auto`, fall back from Ollama to cloud providers that have keys |
| `OPSPILOT_OLLAMA_HOST` | `http://localhost:11434` | Ollama server URL |
| `OPSPILOT_OLLAMA_MODEL` | `llama3` | Must already be pulled |
| `OPSPILOT_REQUEST_TIMEOUT` | `120` | Seconds per LLM request |
| `OPSPILOT_DEADLINE` | `300` | Total seconds for all LLM requests in one run |
| `OPSPILOT_MAX_RETRIES` | `2` | Retries for timeouts, rate limits and 5xx errors only |
| `OPSPILOT_BUILD_TIMEOUT` | `300` | Time limit for `--build-cmd` |
| `OPSPILOT_REDACT` | `true` | Mask likely secrets before sending text to a model |

Cloud model IDs change over time. If your saved model is retired, run `opspilot setup` again, or remove `OPSPILOT_MODEL` so OpsPilot picks a current one.

## Troubleshooting

Start with `opspilot doctor`: it shows the configuration and why each provider is or isn't ready.

- **"No permitted LLM provider is ready"**: run `opspilot setup` to connect a provider. If an API key is already set, the message names the `--provider` to use. For a local model, start Ollama and pull the model it names. `--no-llm` always works.
- **"... rejected the API key"**: the key is wrong, revoked, or belongs to another provider. Run `opspilot setup` again.
- **"... is not offered"**: your saved model was retired or renamed. Run `opspilot setup` again.
- **"No error output was found"**: give OpsPilot the failure directly (`--stdin`, `--error`, `--build-cmd`, `--log-source`). Discovery only reads `*.log` files.
- **"Time budget ... exhausted"**: the model is slow. Raise `OPSPILOT_DEADLINE`, or use a faster model or provider. With Ollama, the first request includes model load time.
- **"Model returned invalid structured output"**: retry, or use a larger model.
- **The diagnosis looks wrong**: check which facts it cites, run with `--verbose`, pass the actual failing output, or try a larger model.
- **`--debug`** writes provider, timing and retry details to stderr (never prompt contents).

## Limitations

- Diagnosis and patch quality depend on the model. Smaller and local models make more mistakes; review every patch before applying it.
- Log parsing is heuristic and tuned for common formats (Python, Node/TypeScript, JVM, Go, Rust, mypy, nginx-style access logs).
- Remote log sources (S3, Kubernetes, CloudWatch) are lightly tested against real services.

## Development

See [docs/DEVELOPMENT.md](docs/DEVELOPMENT.md). Security issues: [SECURITY.md](SECURITY.md).

## License

MIT. See [LICENSE](LICENSE).
