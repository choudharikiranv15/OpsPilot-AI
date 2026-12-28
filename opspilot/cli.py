"""OpsPilot command-line interface.

stdout carries only the result (human report, or JSON with --json);
progress, warnings and errors go to stderr.
"""

from __future__ import annotations

import contextlib
import logging
import shutil
import sys
import time
from pathlib import Path

import typer
from rich.console import Console
from rich.markup import escape
from rich.progress import Progress, SpinnerColumn, TextColumn, TimeElapsedColumn

if sys.platform == "win32":  # make Unicode output safe on legacy Windows consoles
    for _stream in (sys.stdout, sys.stderr):
        with contextlib.suppress(AttributeError, OSError):
            _stream.reconfigure(encoding="utf-8", errors="replace")

from opspilot import llm
from opspilot.configure import update_config_file
from opspilot.constants import CONFIDENCE_THRESHOLD, VERSION
from opspilot.context.production_logs import LogSourceError
from opspilot.exceptions import LLMError
from opspilot.github import in_github_actions, publish, step_outputs, write_outputs
from opspilot.llm import (
    PROVIDERS,
    LLMRouter,
    ProviderStatus,
    permitted_provider_names,
    providers_with_keys,
    small_model_hint,
)
from opspilot.pipeline import AnalyzeOptions, run_analysis
from opspilot.proc import (
    DEFAULT_MAX_BYTES,
    run_bounded,
    run_streaming,
    split_command,
    tail_bytes,
)
from opspilot.providers import CATALOG, choose_model
from opspilot.render import render_json, render_terminal, save_report
from opspilot.settings import ConfigError, get_settings, user_config_file

app = typer.Typer(
    help="OpsPilot: local-first AI diagnosis of build and runtime errors.",
    no_args_is_help=True,
)
out = Console()
err = Console(stderr=True)


def _version_callback(value: bool) -> None:
    if value:
        out.print(f"OpsPilot version {VERSION}")
        raise typer.Exit()


@app.callback()
def main(
    version: bool = typer.Option(
        None,
        "--version",
        "-V",
        callback=_version_callback,
        is_eager=True,
        help="Show the version and exit.",
    ),
) -> None:
    """OpsPilot command-line interface."""


def _configure_logging(debug: bool) -> None:
    logging.basicConfig(
        level=logging.DEBUG if debug else logging.WARNING,
        stream=sys.stderr,
        format="opspilot %(levelname)s %(name)s: %(message)s",
        force=True,
    )


def _announce_provider(status: ProviderStatus) -> None:
    """Say where data is about to be sent, before sending it."""
    style = "yellow" if status.is_cloud else "dim"
    err.print(f"[{style}]Using LLM: {escape(status.label)}[/{style}]")


def _announce_wait(provider: str, seconds: float) -> None:
    """Explain a pause when the provider asks us to slow down."""
    err.print(
        f"[yellow]{escape(provider)} is rate-limiting requests; "
        f"retrying in {seconds:.0f}s[/yellow]"
    )


def _make_router(settings) -> LLMRouter:
    return LLMRouter(settings, notify=_announce_provider, on_wait=_announce_wait)


def _settings(**overrides):
    """Load settings; report configuration mistakes as a clean error (exit 2)."""
    try:
        return get_settings(**overrides)
    except ConfigError as e:
        raise _fail(str(e), 2) from None


def _fail(message: str, code: int = 1) -> typer.Exit:
    err.print(f"[red]Error:[/red] {escape(message)}")
    return typer.Exit(code=code)


def _read_stdin() -> str:
    if sys.stdin is None or sys.stdin.isatty():
        raise _fail(
            "--stdin expects piped input, e.g.  "
            "npm run build 2>&1 | opspilot analyze --stdin",
            2,
        )
    stream = getattr(sys.stdin, "buffer", None)
    if stream is not None:
        data = tail_bytes(iter(lambda: stream.read(64 * 1024), b""), DEFAULT_MAX_BYTES)
        return data.decode("utf-8", errors="replace")
    return sys.stdin.read()[-DEFAULT_MAX_BYTES:]


def _run_build_command(command: str, cwd: str, timeout: int) -> str:
    try:
        argv = split_command(command)
    except ValueError as e:
        raise _fail(f"Invalid --build-cmd: {e}", 2) from e
    err.print(f"[dim]Running build command: {escape(command)}[/dim]")
    try:
        result = run_bounded(argv, timeout=timeout, cwd=cwd, merge_stderr=True)
    except FileNotFoundError:
        raise _fail(f"Command not found: {argv[0]}") from None
    except OSError as e:
        raise _fail(f"Could not run build command: {e}") from e
    if result.timed_out:
        err.print(
            f"[yellow]Build command did not finish within {timeout}s; analysing the "
            "output captured so far. Long-running commands such as dev servers are "
            "not suitable for --build-cmd (see OPSPILOT_BUILD_TIMEOUT).[/yellow]"
        )
    elif result.returncode == 0:
        err.print("[dim]Build command succeeded.[/dim]")
    else:
        err.print(f"[dim]Build command exited with code {result.returncode}.[/dim]")
    return result.stdout


def _execute(
    *,
    use_llm: bool,
    output_json: bool,
    verbose: bool,
    debug: bool,
    log_sources: list[str],
    error_input: str | None,
    stdin_input: bool,
    build_cmd: str | None,
    since_hours: int | None,
    output_file: str | None,
    min_confidence: float | None,
    provider: str | None,
    model: str | None,
    allow_cloud: bool,
    no_redact: bool,
    no_fix: bool,
    github: bool = False,
    github_comment: bool = False,
) -> None:
    _configure_logging(debug)
    project_root = str(Path.cwd())
    settings = _settings(
        provider=provider,
        model=model,
        allow_cloud=allow_cloud or None,
        redact=False if no_redact else None,
    )

    if sum(bool(x) for x in (error_input, stdin_input, build_cmd)) > 1:
        raise _fail("Use only one of --error, --stdin and --build-cmd.", 2)

    router = None
    if use_llm:
        router = _make_router(settings)
        if not router.ready() and _offer_setup(provider, output_json):
            settings = _settings(
                model=model,
                allow_cloud=allow_cloud or None,
                redact=False if no_redact else None,
            )
            router = _make_router(settings)
        if not router.ready():
            err.print("[red]Error:[/red] no permitted LLM provider is ready.")
            for status in router.statuses():
                err.print(f"  - {status.name}: {escape(status.detail)}")
            err.print(escape(router.unavailable_hint()))
            err.print(
                "[dim]Use --no-llm to see the extracted facts without an LLM.[/dim]"
            )
            raise typer.Exit(code=2)

    build_output, build_source = None, "build output"
    if stdin_input:
        build_output, build_source = _read_stdin(), "stdin"
    elif error_input:
        build_output, build_source = error_input, "--error text"
    elif build_cmd:
        build_output = _run_build_command(
            build_cmd, project_root, settings.build_timeout
        )
        build_source = "build command output"

    options = AnalyzeOptions(
        project_root=project_root,
        use_llm=use_llm,
        build_output=build_output,
        build_source=build_source,
        log_sources=log_sources,
        since_hours=since_hours,
        min_confidence=(
            min_confidence if min_confidence is not None else CONFIDENCE_THRESHOLD
        ),
        suggest_fixes=not no_fix,
    )
    _analyze_and_render(
        options, router, output_json, output_file, verbose, github, github_comment
    )


def _analyze_and_render(
    options: AnalyzeOptions,
    router: LLMRouter | None,
    output_json: bool,
    output_file: str | None,
    verbose: bool,
    github: bool = False,
    github_comment: bool = False,
) -> None:
    progress = Progress(
        SpinnerColumn(),
        TextColumn("{task.description}"),
        TimeElapsedColumn(),
        console=err,
        transient=True,
    )
    try:
        with progress:
            task = progress.add_task("Analysing...", total=None)

            def update(msg: str) -> None:
                if msg.startswith("Diagnosing") or msg.startswith("Proposing"):
                    msg += " (local models can take a minute)"
                progress.update(task, description=f"{msg}...")

            result = run_analysis(options, router, progress=update)
    except LogSourceError as e:
        raise _fail(f"Log source error: {e}") from e
    except LLMError as e:
        raise _fail(f"LLM error: {e}") from e

    if output_file:
        try:
            saved = save_report(output_file, result)
        except OSError as e:
            raise _fail(f"Could not write report: {e}") from e
        err.print(f"[green]Report saved to {escape(saved)}[/green]")
    if output_json:
        sys.stdout.write(render_json(result) + "\n")
        sys.stdout.flush()
    else:
        render_terminal(result, out, verbose=verbose)
    if github or github_comment:
        _publish_github(result, output_json, github_comment)


def _publish_github(result, output_json: bool, comment: bool) -> None:
    """Job summary, annotations and step outputs (stdout stays JSON with --json)."""
    if not in_github_actions():
        err.print(
            "[yellow]--github is meant for GitHub Actions (GITHUB_ACTIONS is not "
            "set); printing annotations only.[/yellow]"
        )
    stream = sys.stderr if output_json else sys.stdout

    def write(text: str) -> None:
        stream.write(text)
        stream.flush()

    for problem, note in publish(result, write=write, comment=comment):
        err.print(f"[yellow]{escape(note)}[/yellow]" if problem else escape(note))


@app.command()
def analyze(
    error_input: str = typer.Option(
        None,
        "--error",
        "-e",
        help="Error text to analyse (paste a stack trace or build error).",
    ),
    stdin_input: bool = typer.Option(
        False,
        "--stdin",
        help="Read error output from a pipe:  cmd 2>&1 | opspilot analyze --stdin",
    ),
    build_cmd: str = typer.Option(
        None,
        "--build-cmd",
        help="Run a build/test command (no shell) and analyse its output, "
        "e.g. 'npm run build'.",
    ),
    log_source: list[str] = typer.Option(
        None,
        "--log-source",
        help="Log to analyse instead of auto-discovered *.log files: file path, "
        "https:// URL, s3://bucket/key, k8s://NAMESPACE/POD (optionally /CONTAINER), "
        "cw://GROUP::STREAM. Repeatable.",
    ),
    deployment_analysis: bool = typer.Option(
        False, "--deployment-analysis", help="Include recent git commits as evidence."
    ),
    since_hours: int = typer.Option(
        24, "--since-hours", min=1, help="Look-back window for --deployment-analysis."
    ),
    no_llm: bool = typer.Option(
        False, "--no-llm", help="Only extract facts; do not call any LLM."
    ),
    mode: str = typer.Option(
        "quick",
        "--mode",
        hidden=True,
        help="quick (default) or explain (same as --no-llm).",
    ),
    provider: str = typer.Option(
        None,
        "--provider",
        help="auto (default: local Ollama only), ollama, gemini, openrouter, "
        "anthropic. Naming a cloud provider opts in to sending data to it.",
    ),
    model: str = typer.Option(None, "--model", help="Model for the provider."),
    allow_cloud: bool = typer.Option(
        False,
        "--allow-cloud",
        help="In auto mode, fall back to cloud providers that have keys.",
    ),
    no_redact: bool = typer.Option(
        False,
        "--no-redact",
        help="Do not mask likely secrets/emails in text sent to the LLM.",
    ),
    no_fix: bool = typer.Option(False, "--no-fix", help="Do not propose patches."),
    min_confidence: float = typer.Option(
        None,
        "--min-confidence",
        min=0.0,
        max=1.0,
        help="Model confidence needed before proposing patches "
        f"(default {CONFIDENCE_THRESHOLD}).",
    ),
    output_file: str = typer.Option(
        None, "--output", "-o", help="Also save a report (.md, .json, or text)."
    ),
    output_json: bool = typer.Option(
        False, "--json", help="Print JSON only (to stdout)."
    ),
    verbose: bool = typer.Option(
        False, "--verbose", "-v", help="Show all extracted facts."
    ),
    github: bool = typer.Option(
        False,
        "--github",
        help="Also write GitHub Actions output: job summary, file/line "
        "annotations and step outputs (facts, severity, top-cause).",
    ),
    github_comment: bool = typer.Option(
        False,
        "--github-comment",
        help="With --github, also post the report as a pull-request comment, "
        "updated on later runs (needs GITHUB_TOKEN with pull-requests: write).",
    ),
    debug: bool = typer.Option(False, "--debug", help="Debug logging to stderr."),
) -> None:
    """
    Diagnose why the project in the current directory is failing.

    Examples:

      npm run build 2>&1 | opspilot analyze --stdin

      opspilot analyze --error "ModuleNotFoundError: No module named 'redis'"

      opspilot analyze --build-cmd "pytest -x"

      opspilot analyze --log-source /var/log/myapp/error.log -o report.md

      opspilot analyze --no-llm       # facts only, nothing is sent anywhere
    """
    if mode not in ("quick", "deep", "explain"):
        raise typer.BadParameter("--mode must be quick or explain")
    if mode == "deep":
        err.print("[yellow]--mode deep is deprecated and behaves like quick.[/yellow]")
    _execute(
        use_llm=not (no_llm or mode == "explain"),
        output_json=output_json,
        verbose=verbose,
        debug=debug,
        log_sources=list(log_source or []),
        error_input=error_input,
        stdin_input=stdin_input,
        build_cmd=build_cmd,
        since_hours=since_hours if deployment_analysis else None,
        output_file=output_file,
        min_confidence=min_confidence,
        provider=provider,
        model=model,
        allow_cloud=allow_cloud,
        no_redact=no_redact,
        no_fix=no_fix,
        github=github,
        github_comment=github_comment,
    )


@app.command(context_settings={"ignore_unknown_options": True})
def run(
    command: list[str] = typer.Argument(
        ..., metavar="-- COMMAND [ARGS]...", help="The command to run, after --."
    ),
    no_llm: bool = typer.Option(
        False, "--no-llm", help="On failure, only extract facts; do not call any LLM."
    ),
    provider: str = typer.Option(
        None, "--provider", help="LLM provider (see analyze)."
    ),
    model: str = typer.Option(None, "--model", help="Model for the provider."),
    allow_cloud: bool = typer.Option(
        False, "--allow-cloud", help="Allow fallback to cloud providers with keys."
    ),
    no_redact: bool = typer.Option(
        False, "--no-redact", help="Do not mask likely secrets sent to the LLM."
    ),
    no_fix: bool = typer.Option(False, "--no-fix", help="Do not propose patches."),
    output_file: str = typer.Option(
        None, "--output", "-o", help="Also save a report (.md, .json, or text)."
    ),
    output_json: bool = typer.Option(
        False,
        "--json",
        help="Print the analysis as JSON on stdout (command output goes to stderr).",
    ),
    verbose: bool = typer.Option(
        False, "--verbose", "-v", help="Show all extracted facts."
    ),
    github: bool = typer.Option(
        False,
        "--github",
        help="Also write GitHub Actions output: job summary, file/line "
        "annotations and step outputs (facts, severity, top-cause).",
    ),
    github_comment: bool = typer.Option(
        False,
        "--github-comment",
        help="With --github, also post the report as a pull-request comment, "
        "updated on later runs (needs GITHUB_TOKEN with pull-requests: write).",
    ),
    debug: bool = typer.Option(False, "--debug", help="Debug logging to stderr."),
) -> None:
    """
    Run a command; if it fails, analyse its output.

    The command runs normally (no shell) with its output shown live. On
    success nothing else happens. On failure OpsPilot analyses the output.
    OpsPilot exits with the command's own exit code.

    Examples:

      opspilot run -- npm run build

      opspilot run -- pytest -x

      opspilot run --no-llm -- go build ./...
    """
    _configure_logging(debug)
    project_root = str(Path.cwd())
    argv = list(command)
    argv[0] = shutil.which(argv[0]) or argv[0]
    sink = sys.stderr if output_json else sys.stdout

    def write(text: str) -> None:
        sink.write(text)
        sink.flush()

    try:
        code, captured = run_streaming(argv, write=write, cwd=project_root)
    except FileNotFoundError:
        raise _fail(f"Command not found: {command[0]}", 127) from None
    except KeyboardInterrupt:
        raise typer.Exit(code=130) from None

    if code == 0:
        err.print("[dim]opspilot: the command succeeded; nothing to analyse.[/dim]")
        if github or github_comment:
            write_outputs(step_outputs(None))
        return
    exit_code = code if code > 0 else 128 - code  # negative = killed by signal
    err.print(
        f"[yellow]opspilot: the command exited with code {code}; "
        "analysing its output...[/yellow]"
    )

    settings = _settings(
        provider=provider,
        model=model,
        allow_cloud=allow_cloud or None,
        redact=False if no_redact else None,
    )
    router = None
    if not no_llm:
        router = _make_router(settings)
        if not router.ready() and _offer_setup(provider, output_json):
            settings = _settings(
                model=model,
                allow_cloud=allow_cloud or None,
                redact=False if no_redact else None,
            )
            router = _make_router(settings)
        if not router.ready():
            err.print(
                "[yellow]No LLM provider is ready, so only the extracted facts are "
                "shown. Run 'opspilot doctor' for details.[/yellow]"
            )
            router = None
    options = AnalyzeOptions(
        project_root=project_root,
        use_llm=router is not None,
        build_output=captured,
        build_source="command output",
        suggest_fixes=not no_fix,
    )
    _analyze_and_render(
        options, router, output_json, output_file, verbose, github, github_comment
    )
    raise typer.Exit(code=exit_code)


@app.command(hidden=True, deprecated=True)
def troubleshoot(
    verbose: bool = typer.Option(False, "--verbose", "-v"),
    output_json: bool = typer.Option(False, "--json"),
) -> None:
    """Deprecated: use 'opspilot analyze' (or 'opspilot analyze --no-llm')."""
    err.print(
        "[yellow]'troubleshoot' is deprecated; its checks are now part of "
        "'analyze'. Running 'opspilot analyze --no-llm --deployment-analysis'.[/yellow]"
    )
    _execute(
        use_llm=False,
        output_json=output_json,
        verbose=verbose,
        debug=False,
        log_sources=[],
        error_input=None,
        stdin_input=False,
        build_cmd=None,
        since_hours=48,
        output_file=None,
        min_confidence=None,
        provider=None,
        model=None,
        allow_cloud=False,
        no_redact=False,
        no_fix=True,
    )


@app.command()
def setup(
    provider: str = typer.Option(
        None, "--provider", help="Provider to use (skips the menu), e.g. openai."
    ),
    model: str = typer.Option(
        None, "--model", help="Model to use (skips the question)."
    ),
    base_url: str = typer.Option(
        None,
        "--base-url",
        help="Endpoint for --provider custom (ending in /v1) or azure (resource URL).",
    ),
    no_test: bool = typer.Option(
        False, "--no-test", help="Do not send a test request to the provider."
    ),
    yes: bool = typer.Option(
        False,
        "--yes",
        "-y",
        help="Non-interactive: use keys from the environment and the recommended model.",
    ),
) -> None:
    """
    Connect OpsPilot to a model provider and save it as your default.

    Works with OpenAI, Anthropic, Gemini, Groq, DeepSeek, Mistral, xAI,
    Together, Fireworks, OpenRouter, Azure OpenAI, Hugging Face, any
    OpenAI-compatible endpoint, or a local Ollama. Settings are saved to
    ~/.config/opspilot/config.env.

    Examples:

      opspilot setup

      opspilot setup --provider groq

      opspilot setup --provider openai --yes     # key from OPENAI_API_KEY
    """
    _setup_flow(provider, model, base_url, no_test=no_test, yes=yes)


def _setup_flow(
    provider: str | None,
    model: str | None,
    base_url: str | None,
    *,
    no_test: bool = False,
    yes: bool = False,
    inline: bool = False,
) -> None:
    """The 'opspilot setup' dialogue; ``inline`` when offered from another command."""
    config_file = user_config_file()
    base = _settings()

    # 1. Provider
    if provider is None:
        if yes:
            raise _fail("--provider is required with --yes.", 2)
        names = list(CATALOG)
        out.print("Which model provider do you want to use?")
        for i, name in enumerate(names, 1):
            info = CATALOG[name]
            found = (
                " [green](key found)[/green]"
                if info.is_cloud and not info.key_optional and base.api_key(name)
                else ""
            )
            out.print(f"  {i:>2}) {escape(info.label)}{found}")
        keyed = [
            i
            for i, n in enumerate(names, 1)
            if CATALOG[n].is_cloud and not CATALOG[n].key_optional and base.api_key(n)
        ]
        default = str(keyed[0]) if keyed else "1"
        answer = typer.prompt("Number or name", default=default).strip().lower()
        if answer.isdigit() and 1 <= int(answer) <= len(names):
            provider = names[int(answer) - 1]
        else:
            provider = answer
    provider = provider.strip().lower()
    if provider not in CATALOG:
        raise _fail(
            f"Unknown provider '{provider}'. Choose one of: {', '.join(CATALOG)}", 2
        )
    info = CATALOG[provider]
    updates: dict[str, str | None] = {"OPSPILOT_PROVIDER": provider}
    pending_values: dict[str, str] = {}
    if info.is_cloud:
        out.print(
            f"[yellow]Note:[/yellow] the error output and log lines you analyse will be "
            f"sent to {escape(info.label)}. Likely secrets are masked first."
        )

    if info.note:
        out.print(escape(info.note))

    # 2. Endpoint and key
    endpoint = None
    if info.endpoint_env:
        endpoint = base_url or base.endpoint(provider)
        if not endpoint and not yes:
            endpoint = typer.prompt(info.endpoint_prompt)
        if not endpoint or not endpoint.strip():
            raise _fail(
                f"--base-url (or {info.endpoint_env}) is required for {provider}.", 2
            )
        endpoint = endpoint.strip()
        updates[info.endpoint_env] = pending_values[info.endpoint_env] = endpoint
    if info.key_optional:
        if not base.api_key(provider) and not yes:
            key = typer.prompt(
                "API key (leave empty if none)",
                default="",
                hide_input=True,
                show_default=False,
            ).strip()
            if key:
                updates[info.key_env[0]] = pending_values[info.key_env[0]] = key
    elif info.is_cloud:
        existing = base.api_key(provider)
        use_existing = bool(existing) and (
            yes
            or typer.confirm(
                "Use the API key that is already configured?", default=True
            )
        )
        if not use_existing:
            if yes:
                raise _fail(
                    f"{info.key_env[0]} is not set. Get a key at {info.key_url}.", 2
                )
            out.print(f"Get an API key at {info.key_url}")
            key = typer.prompt(
                f"Paste your {info.label} API key (input hidden)", hide_input=True
            ).strip()
            if not key:
                raise _fail("No API key entered.", 2)
            updates[info.key_env[0]] = pending_values[info.key_env[0]] = key

    trial_update = {"provider": provider, "model": model}
    if provider == "custom" and endpoint:
        trial_update["custom_base_url"] = endpoint  # the field outranks file values
    trial = base.model_copy(update=trial_update)
    trial._file_values = {**base._file_values, **pending_values}
    session = llm.make_session()

    # 3. Model
    if not model:
        try:
            available = PROVIDERS[provider](trial, session).list_models()
        except LLMError as e:
            raise _fail(f"Could not connect to {info.label}: {e}") from e
        recommended = (
            (
                base.ollama_model
                if provider == "ollama" and _ollama_has(available, base.ollama_model)
                else None
            )
            or choose_model(available, info.model_prefs)
            or info.default_model
            or (available[0] if available else None)
        )
        if yes:
            model = recommended
        else:
            shown = [m for m in available if m != recommended][:11]
            if recommended or shown:
                out.print("Available models (recommended first):")
                for name in ([recommended] if recommended else []) + shown:
                    out.print(f"  - {escape(name)}")
            label = info.model_hint.capitalize() if info.model_hint else "Model"
            model = typer.prompt(label, default=recommended or "").strip()
        if not model:
            raise _fail("No model selected; pass --model.", 2)
    updates["OPSPILOT_MODEL"] = model
    trial = trial.model_copy(update={"model": model})
    trial._file_values = {**base._file_values, **pending_values}

    # 4. Test request
    if not no_test:
        router = LLMRouter(trial, session=session)
        started = time.monotonic()
        try:
            router.complete(
                "You are a connectivity check. Reply with JSON only.",
                'Reply with exactly {"ok": true}',
            )
        except LLMError as e:
            out.print(f"[red]Test request failed:[/red] {escape(str(e))}")
            if yes or not typer.confirm("Save these settings anyway?", default=False):
                raise typer.Exit(code=1) from e
        else:
            out.print(
                f"[green]Test request succeeded[/green] "
                f"({info.name}, {escape(model)}, {time.monotonic() - started:.1f}s)."
            )

    # 5. Save
    try:
        update_config_file(config_file, updates)
    except OSError as e:
        raise _fail(f"Could not write {config_file}: {e}") from e
    out.print(f"Saved to {escape(str(config_file))}")
    if not inline:
        out.print(
            "Try it: [bold]opspilot run -- <your build or test command>[/bold] "
            "(or 'opspilot doctor' to re-check the connection)."
        )


def _interactive() -> bool:
    """True when a person is at the terminal (prompts are safe to show)."""
    return all(stream.isatty() for stream in (sys.stdin, sys.stdout, sys.stderr))


def _offer_setup(explicit_provider: str | None, output_json: bool) -> bool:
    """
    When no model is ready, offer to connect one now. Only for a person at a
    terminal who did not name a provider; never in scripts, pipes, CI or --json.
    Returns True when a provider was set up and saved.
    """
    if explicit_provider or output_json or not _interactive():
        return False
    if not typer.confirm(
        "No model is connected. Set one up now (takes about a minute)?",
        default=True,
        err=True,
    ):
        return False
    try:
        _setup_flow(None, None, None, inline=True)
    except typer.Exit as e:
        return e.exit_code == 0
    return True


def _ollama_has(installed: list[str], wanted: str | None) -> bool:
    return bool(wanted) and any(
        m == wanted or m.split(":", 1)[0] == wanted for m in installed
    )


@app.command()
def doctor(
    provider: str = typer.Option(None, "--provider", help="Provider to check."),
    model: str = typer.Option(None, "--model", help="Model to check."),
    allow_cloud: bool = typer.Option(
        False, "--allow-cloud", help="Include cloud providers in auto mode."
    ),
) -> None:
    """Check LLM provider configuration and connectivity."""
    settings = _settings(
        provider=provider, model=model, allow_cloud=allow_cloud or None
    )
    config_file = user_config_file()
    found = "found" if config_file.is_file() else "not found, using defaults"
    out.print(f"OpsPilot {VERSION}")
    out.print(f"Config file: {escape(str(config_file))} ({found})")
    out.print(f"Provider setting: {settings.provider}")
    out.print(f"Cloud fallback allowed: {settings.allow_cloud}")
    out.print(f"Redaction before sending: {settings.redact}")
    permitted = permitted_provider_names(settings)
    session = llm.make_session()
    any_ready = False
    out.print()
    out.print("Providers OpsPilot will use, in order:")
    for name in permitted:
        provider_obj = PROVIDERS[name](settings, session)
        ok, detail = provider_obj.verify()
        status = provider_obj.status()
        any_ready = any_ready or ok
        mark = "[green]ready[/green]" if ok else "[red]not ready[/red]"
        out.print(f"  {escape(status.label)}: {mark}")
        out.print(f"      {escape(detail)}")
    keyed = [n for n in providers_with_keys(settings) if n not in permitted]
    if keyed:
        out.print(
            f"Also configured but not in use: {', '.join(keyed)} "
            "(use --provider NAME, or 'opspilot setup')."
        )
    out.print()
    if not any_ready:
        out.print("[red]No permitted provider is ready.[/red]")
        out.print("Run 'opspilot setup' to connect a provider.")
        raise typer.Exit(code=2)
    out.print("[green]OK[/green]: at least one permitted provider is ready.")
    hint = small_model_hint(settings.model_for("ollama"))
    if "ollama" in permitted and hint:
        out.print(f"[yellow]Tip:[/yellow] {escape(hint)}")
