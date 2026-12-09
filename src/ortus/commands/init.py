"""ortus init <repo> — bootstrap bd plus Claude or Codex project config."""

from __future__ import annotations

import json
import shutil
import subprocess
import sys
from pathlib import Path
from typing import Any, Optional

import typer

from ortus.core import output
from ortus.core.agent import BACKEND_BINARIES, BACKENDS
from ortus.core.agy_backend import AGY_MCP_CONFIG_FILE, AGY_MCP_SERVER
from ortus.core.agent_files import (
    MANAGED_FILES,
    AgentFileError,
    BlockOutcome,
    apply_block,
    duplicate_headings_message,
    duplicated_headings,
    gitignore_match,
    render_block,
)
from ortus.core.bd import scoped_bd_env
from ortus.core.codegraph import CodeGraphMode
from ortus.core.config import (
    COMMIT_ISSUE_REF_CHOICES,
    DEFAULT_CODEGRAPH_MODE,
    INIT_ONLY_BACKEND_MESSAGE,
    read_recorded_facts,
    read_recorded_local,
)
from ortus.core.init_render import (
    BACKEND_TEMPLATES,
    CLAUDE_SETTINGS_FILE,
    FRAMEWORK_CHOICES,
    FRAMEWORK_DEFAULTS,
    LINTER_CHOICES,
    LINTER_DEFAULTS,
    PACKAGE_MANAGER_CHOICES,
    PACKAGE_MANAGER_DEFAULTS,
    PROJECT_TYPES,
    RenderContext,
    merge_agy_mcp_config,
    merge_claude_settings,
    merge_gitignore,
    merge_opencode_config,
    read_agy_mcp_config,
    read_claude_settings,
    read_opencode_config,
    render_all,
)
from ortus.core.local_backend import (
    DEFAULT_LOCAL_BASE_URL,
    LOCAL_TABLE_BACKENDS,
    OPENCODE_CONFIG_FILE,
    OPENCODE_MCP_SERVER,
    OPENCODE_PROVIDER_ID,
    LocalConfig,
    LocalServerError,
    OpenCodeBinaryError,
    list_served_models,
    parse_local_table,
    probe_models,
    resolve_opencode_binary,
    serving_hint,
)
from ortus.core.git import GitClient
from ortus.core.profiles import ProfileError
from ortus.core.readiness import (
    READINESS_MEMORY_KEY,
    readiness_memory_command,
    readiness_memory_text,
)
from ortus.core.stealth import (
    AGENT_FILE_REDIRECTS,
    CLAUDE_LOCAL_SETTINGS,
    STEALTH_EXCLUDE_PATTERNS,
    STEALTH_GIT_CONFIG_KEY,
    TRACKED_IGNORE_SOURCES,
    TRACKER_REMOTE_NAME,
    bd_hooks_path,
    install_stealth_hooks,
    merge_exclude,
    pattern_matches,
    status_ortus_paths,
    tracked_ortus_paths,
)
from ortus.core.worker_guard import install_commit_msg_hook


def _bd_init(repo: Path, prefix: str | None) -> None:
    """Run `bd init --non-interactive --prefix <prefix>` inside `repo`.

    Streams bd's output straight to the operator's stdout/stderr instead of
    capturing it. Capturing can deadlock on a pipe-buffer boundary if bd writes
    more than ~64 KB before exiting, and bd's non-TTY code path can be much
    slower than its TTY one — both manifested as a multi-minute hang on a
    fresh dir. Streaming sidesteps both, and the operator gets to see bd's
    own progress lines during the init.

    `--non-interactive` is required because bd's prompt-detection only checks
    if stdin is a TTY. When ortus is invoked from a terminal, stdin is inherited
    and IS a TTY even though the operator isn't watching for bd's prompts —
    bd would otherwise block forever on hidden "Contributing to someone else's
    repo? [y/N]" prompts. Ortus verbs default to non-interactive everywhere.
    """
    args = ["bd", "init", "--non-interactive"]
    if prefix:
        args.extend(["--prefix", prefix])
    subprocess.run(args, cwd=str(repo), env=scoped_bd_env(repo), check=True)


def _bd_init_stealth(repo: Path, prefix: str | None) -> None:
    """Run `bd init --stealth` inside `repo`: no commit, hooks or `.gitignore`.

    Streams like `_bd_init` for the same reasons. `--stealth` keeps bd's own
    files in `.git/info/exclude` and turns on `no-git-ops`; `--skip-agents`
    leaves the agent files to Ortus, which knows when upstream tracks them.
    """
    args = ["bd", "init", "--stealth", "--non-interactive", "--skip-agents"]
    if prefix:
        args.extend(["--prefix", prefix])
    subprocess.run(args, cwd=str(repo), env=scoped_bd_env(repo), check=True)


def _bd_no_git_ops(repo: Path) -> None:
    """Turn on bd's `no-git-ops` for a workspace a stealth `--force` keeps."""
    subprocess.run(
        ["bd", "config", "set", "no-git-ops", "true"],
        cwd=str(repo),
        env=scoped_bd_env(repo),
        check=True,
        capture_output=True,
        text=True,
    )


def _bd_add_tracker_remote(repo: Path, url: str) -> None:
    """Register the private Dolt remote a stealth tracker syncs to."""
    subprocess.run(
        ["bd", "dolt", "remote", "add", TRACKER_REMOTE_NAME, url],
        cwd=str(repo),
        env=scoped_bd_env(repo),
        check=True,
        capture_output=True,
        text=True,
    )


def _bd_remember(repo: Path) -> None:
    """Store the readiness-contract pointer as a keyed bd memory in `repo`.

    bd injects memories at prime time, so one write here surfaces the contract
    in every later session of the repo and after every compaction. `--key`
    makes the write idempotent: bd updates a memory carrying that key in place,
    so re-running init (including `--force`) never accumulates duplicates.
    """
    subprocess.run(
        ["bd", "remember", readiness_memory_text(), "--key", READINESS_MEMORY_KEY],
        cwd=str(repo),
        env=scoped_bd_env(repo),
        check=True,
    )


def _bd_hooks_install(repo: Path) -> None:
    """Run `bd hooks install` so the clone carries the tracker's git hooks.

    A fresh `bd init` wires its own hooks and points `core.hooksPath` at the
    tracked `.beads/hooks/`. A clone is the gap: the directory arrives with the
    checkout and the setting does not, so a repository can look fully
    provisioned while git runs none of the hooks and the passive export drifts
    from the database unnoticed. Running the install on both paths is what
    makes `--force` the retrofit for such a clone, where it lands the hooks in
    `.git/hooks/` instead. The install keeps any content outside its own
    section markers, so a repo with its own pre-commit hook keeps it.
    """
    subprocess.run(
        ["bd", "hooks", "install"],
        cwd=str(repo),
        env=scoped_bd_env(repo),
        check=True,
        capture_output=True,
        text=True,
    )


def _install_commit_msg_hook(repo: Path) -> Path | None:
    """Add Ortus's commit-subject check to the `commit-msg` hook git will run.

    The directory is the one git resolves, `core.hooksPath` included, and a
    hook already there keeps its own lines. None when git resolves no hooks
    directory at all.
    """
    hooks = GitClient(repo=repo).hooks_dir()
    if hooks is None:
        return None
    return install_commit_msg_hook(hooks)


def _remove_bd_claude_scaffold(repo: Path) -> None:
    """Remove the Claude *config dir* ``bd init`` creates in a non-Claude repo.

    `CLAUDE.md` is pointedly left alone. It is repo instructions, not backend
    configuration: Ortus writes its pointer block into it for every backend,
    and a repo that has taught Claude something already keeps that prose even
    when it grinds with Codex or Grok.
    """
    settings = repo / ".claude" / "settings.json"
    if settings.is_file():
        settings.unlink()
    claude_dir = repo / ".claude"
    if claude_dir.is_dir() and not any(claude_dir.iterdir()):
        claude_dir.rmdir()


def _require_tracked_agent_files(repo: Path, *, stealth: bool = False) -> None:
    """Refuse to manage an agent file the repo has told git to forget.

    A gitignored `AGENTS.md` is a repo that treats agent instructions as
    scratch. Ortus would then write a block every collaborator's clone lacks,
    so the honest move is to fail while nothing has been written and let the
    operator decide which of the two conventions wins. A stealth repository
    keeps its agent files out of git on purpose, so there only the tracked
    `.gitignore` counts and `.git/info/exclude` is the expected home.
    """
    for managed in MANAGED_FILES:
        pattern = gitignore_match(
            repo, managed.filename, sources=TRACKED_IGNORE_SOURCES if stealth else None
        )
        if pattern is None:
            continue
        output.error(
            f"{managed.filename} is gitignored by the pattern {pattern!r}",
            hint=(
                f"ortus manages {managed.filename} as tracked source; remove the "
                "pattern (or negate it with "
                f"'!{managed.filename}') and re-run"
            ),
        )
        raise typer.Exit(code=1)


def _write_agent_files(
    repo: Path, codegraph: str, redirects: dict[str, str] | None = None
) -> None:
    """Apply the managed block to `AGENTS.md` and `CLAUDE.md`.

    Every backend gets both files: the block is about how work is tracked and
    closed in this repo, which does not change because the agent driving it
    does. `redirects` sends a block to another file, which a stealth init
    uses when upstream already tracks the usual one.
    """
    for managed in MANAGED_FILES:
        filename = (redirects or {}).get(managed.filename, managed.filename)
        path = repo / filename
        try:
            outcome = apply_block(
                path, managed.block, render_block(managed.block, codegraph=codegraph)
            )
        except AgentFileError as exc:
            output.error(
                f"{filename} has a malformed ortus block: {exc}",
                hint="repair the BEGIN/END markers by hand, then re-run ortus init",
            )
            raise typer.Exit(code=1)
        if outcome is BlockOutcome.AHEAD:
            output.warn(
                f"{filename} carries a block from a newer ortus; left untouched"
            )
        elif outcome is BlockOutcome.UNCHANGED:
            output.success(f"{filename} ortus block already current")
        else:
            output.success(f"{outcome.value} {filename} ortus block")
        # apply_block just parsed this file, so the re-read cannot fail; the
        # stale copies live outside the markers and are never cleaned up
        # automatically, so the operator hears about them while present.
        duplicates = duplicated_headings(
            path.read_text(encoding="utf-8"), path=path
        )
        if duplicates:
            output.warn(duplicate_headings_message(filename, duplicates))


def _normalize_initial_branch(repo: Path, branch: str = "main") -> None:
    """Put a newly initialized repo on grind's default integration branch."""
    if not (repo / ".git").exists():
        return
    current = subprocess.run(
        ["git", "symbolic-ref", "--short", "HEAD"],
        cwd=repo,
        capture_output=True,
        text=True,
        check=False,
    )
    if current.returncode == 0 and current.stdout.strip() != branch:
        subprocess.run(
            ["git", "branch", "-m", branch],
            cwd=repo,
            check=True,
            capture_output=True,
        )


CODEGRAPH_MODES: tuple[str, ...] = tuple(m.value for m in CodeGraphMode)
# The policy does not vary by language, but keying it like the stack flags lets
# `--codegraph` reuse `_resolve_choice`'s validation and error shape.
CODEGRAPH_CHOICES: dict[str, tuple[str, ...]] = {pt: CODEGRAPH_MODES for pt in PROJECT_TYPES}
CODEGRAPH_DEFAULTS: dict[str, str] = {pt: DEFAULT_CODEGRAPH_MODE for pt in PROJECT_TYPES}
CODEGRAPH_INIT_TIMEOUT = 900
CODEGRAPH_INSTALL_HINT = (
    "install CodeGraph (https://github.com/colbymchenry/codegraph) and re-run, "
    "or bootstrap without it: ortus init --codegraph off"
)


def _codegraph_cli() -> str | None:
    """Locate the CodeGraph CLI; the seam init tests replace."""
    return shutil.which("codegraph")


#: The backends `ortus init` can provision: those with a project config file.
#: `opencode`'s file (shared by `local`, its older name) needs the served
#: model, so `--backend all` leaves it to a pinned init and adds only the
#: commented `[local]` reference block to `.ortusrc`.
PROVISIONABLE_BACKENDS: tuple[str, ...] = tuple(
    b for b in BACKENDS if b in BACKEND_TEMPLATES
)
#: The backends `ortus init --backend <name>` can pin as the run backend.
#: Every provisionable backend, plus those with no rendered project config:
#: `agy` reads `AGENTS.md` and gets only a merged `.agents/mcp_config.json`
#: entry, so pinning it writes no settings directory.
INIT_BACKENDS: tuple[str, ...] = PROVISIONABLE_BACKENDS + tuple(
    b for b in BACKENDS if b not in BACKEND_TEMPLATES
)
#: Seconds the post-render reachability probe waits for a pinned local server.
#: Short because it runs on every local init and is informational only;
#: `ortus check --backend local` owns the full probe set.
LOCAL_PROBE_TIMEOUT = 3.0
#: `%s` is the operator-served backend named on the command line.
LOCAL_MODEL_REQUIRED_MESSAGE = (
    "--backend %s needs --local-model <id as GET {base_url}/models reports it>"
)
#: Re-prompts an answer that is not a listed number gets at the served-model
#: menu before init gives up, lists the ids, and exits 1 as it would off a
#: terminal. Bounded so a pseudo-terminal fed by automation cannot hold init
#: open on a menu nobody is reading.
LOCAL_MODEL_PROMPT_RETRIES = 3


def _backend_cli(name: str) -> str | None:
    """Locate a backend's executable; the seam init tests replace.

    Resolved through `BACKEND_BINARIES`, so `local` looks for `opencode`: it
    is that backend under its older name, not a binary of its own. For that
    pair the installer's `~/.opencode/bin` counts as well as PATH, the way
    the runner and `ortus check` resolve it, so a standard install pins as
    the run backend instead of being refused as "not on PATH".
    """
    if name in LOCAL_TABLE_BACKENDS:
        try:
            return str(resolve_opencode_binary())
        except OpenCodeBinaryError:
            return None
    return shutil.which(BACKEND_BINARIES[name])


def _codegraph_index(repo: Path, *, timeout: int = CODEGRAPH_INIT_TIMEOUT) -> None:
    """Run `codegraph init` inside `repo`; the seam init tests replace.

    Streams the CLI's own progress to the operator for the same reason
    `_bd_init` does: indexing a large repo is slow, and a silent multi-minute
    wait is indistinguishable from a hang. `check=True` turns a non-zero exit
    into CalledProcessError for the caller to translate.
    """
    subprocess.run(
        ["codegraph", "init", str(repo)], cwd=str(repo), check=True, timeout=timeout
    )


def _require_codegraph_cli(mode: str) -> None:
    """Fail `init` before it writes anything when `required` cannot be honored.

    Finishing init in a state where every subsequent grind aborts at the probe
    is worse than failing now, while the operator is present and can install
    the CLI. `auto` keeps its best-effort posture and only warns.
    """
    if mode == CodeGraphMode.OFF.value or _codegraph_cli() is not None:
        return
    if mode == CodeGraphMode.REQUIRED.value:
        output.error(
            "the codegraph CLI is not on PATH, and --codegraph=required needs it",
            hint=CODEGRAPH_INSTALL_HINT,
        )
        raise typer.Exit(code=1)
    output.warn("codegraph CLI not on PATH; --codegraph=auto will fall back to grep/Read")


def _bootstrap_codegraph(repo: Path, mode: str) -> None:
    """Build the project index so a finished `init` can run `grind` at once."""
    if mode == CodeGraphMode.OFF.value:
        output.progress("init", "CodeGraph disabled by policy (--codegraph off)")
        return
    if _codegraph_cli() is None:
        return  # auto-only: _require_codegraph_cli already warned
    if (repo / ".codegraph").is_dir():
        output.progress("init", "CodeGraph index already present; skipping codegraph init")
        return
    output.progress(
        "init", f"indexing with CodeGraph (timeout {CODEGRAPH_INIT_TIMEOUT}s)"
    )
    required = mode == CodeGraphMode.REQUIRED.value
    try:
        _codegraph_index(repo)
    except subprocess.TimeoutExpired:
        problem = f"codegraph init timed out after {CODEGRAPH_INIT_TIMEOUT}s"
    except (subprocess.CalledProcessError, OSError) as exc:
        returncode = getattr(exc, "returncode", None)
        problem = (
            f"codegraph init failed (exit {returncode})"
            if returncode is not None
            else f"codegraph init failed to run: {exc}"
        )
    else:
        if (repo / ".codegraph").is_dir():
            output.success("CodeGraph index built (.codegraph/)")
            return
        problem = "codegraph init exited 0 but left no .codegraph/ index"
    if required:
        output.error(problem, hint=CODEGRAPH_INSTALL_HINT)
        raise typer.Exit(code=1)
    output.warn(f"{problem}; continuing under --codegraph=auto")


def _summarize_backends(run_backend: str) -> None:
    """Per-backend summary for `--backend all`; nonzero if the run backend can't run.

    Static provision (the config files) has already succeeded by the time this
    runs, so all that is left to judge is the CLI-dependent tier. A missing
    sibling CLI is a recorded skip — its config sits on disk waiting for the
    install, and `ortus check` reports it — but the pinned run backend without
    its CLI means every grind would abort at launch, which is a failed init.
    """
    for b in PROVISIONABLE_BACKENDS:
        config_path = BACKEND_TEMPLATES[b]
        if b in LOCAL_TABLE_BACKENDS and b != run_backend:
            # Provisioned but unpinned: `.ortusrc` carries only the commented
            # reference block, so no CLI state can make this a failed init.
            # opencode's own file cannot be written without the model.
            state = f"{config_path} not written (it needs the served model)"
            output.warn(
                f"{b}: {state}; [local] left commented in "
                f".ortusrc — pin it with ortus init --backend {b} "
                f"--local-model <id>, then ortus check --backend {b}"
            )
            continue
        cli = _backend_cli(b)
        if cli is not None:
            output.success(f"{b}: {config_path} written; CLI at {cli}")
        elif b == run_backend:
            output.error(
                f"{b}: {config_path} written, but the {b} CLI is not on PATH "
                f"and {b} is the pinned run backend",
                hint=f"install the {b} CLI, then verify with `ortus check`",
            )
            raise typer.Exit(code=1)
        else:
            output.warn(
                f"{b}: {config_path} written; {b} CLI not on PATH — provisioned "
                "but not runnable; skipped CLI-dependent setup (verify with "
                "`ortus check` after installing)"
            )
    output.success(f'pinned run backend "{run_backend}" in .ortusrc')


def _recorded_facts(target: Path) -> dict[str, Any]:
    """Facts recorded in an existing project `.ortusrc`, or {} on a first init.

    Omitted flags resolve to these instead of first-init detection, so a
    forced re-init cannot silently flip a fact the repo already pinned (the
    bd prefix most damagingly: every existing issue id carries it).
    """
    try:
        facts = read_recorded_facts(target)
    except OSError as exc:
        output.error(f"could not read {target / '.ortusrc'}: {exc}")
        raise typer.Exit(code=1)
    except ValueError as exc:  # tomllib.TOMLDecodeError subclasses ValueError
        output.error(
            f"{target / '.ortusrc'} is not valid TOML: {exc}",
            hint="repair the file (or delete it and pass explicit flags), then re-run ortus init",
        )
        raise typer.Exit(code=1)
    for key, value in facts.items():
        if key == "stealth":
            ok, expected = isinstance(value, bool), "a boolean"
        elif key == "stealth_extra_excludes":
            ok = isinstance(value, list) and all(isinstance(v, str) for v in value)
            expected = "a list of strings"
        else:
            ok, expected = isinstance(value, str), "a string"
        if not ok:
            output.error(
                f"{target / '.ortusrc'} records {key} = {value!r}, which is not {expected}",
                hint=f"fix .ortusrc or pass an explicit --{key.replace('_', '-')}",
            )
            raise typer.Exit(code=1)
    return facts


def _recorded_local(target: Path) -> dict[str, Any]:
    """The `[local]` table an existing project `.ortusrc` records, or {}.

    Read apart from the init facts because the served model is not a top-level
    key: `RECORDED_INIT_KEYS` stays as it is, and a forced re-init preserves
    the table through this read instead.
    """
    try:
        return read_recorded_local(target)
    except OSError as exc:
        output.error(f"could not read {target / '.ortusrc'}: {exc}")
        raise typer.Exit(code=1)
    except ValueError as exc:  # tomllib.TOMLDecodeError subclasses ValueError
        output.error(
            f"{target / '.ortusrc'} is not valid TOML: {exc}",
            hint="repair the file (or delete it and pass explicit flags), then re-run ortus init",
        )
        raise typer.Exit(code=1)


def _resolve_local_table(
    target: Path,
    run_backend: str,
    recorded: dict[str, Any],
    model_flag: Optional[str],
    base_url_flag: Optional[str],
) -> tuple[dict[str, Any], LocalConfig | None]:
    """The `[local]` values to render, plus the validated table when it is pinned.

    Precedence per key: explicit flag, then the recorded table, then (for
    `base_url` only) the default. Under `--backend local` or `--backend
    opencode` a missing model is picked from the served list when an operator
    is at the terminal, and otherwise fails here, before anything is written;
    a table that breaks the config rules
    fails with the config's own message rather than being re-rendered from
    defaults. Under any other backend the flags are noted and ignored, but a
    recorded table is still validated: a re-init must never carry a broken
    table forward in silence.
    """
    table = dict(recorded)
    if model_flag is not None:
        table["model"] = model_flag
    if base_url_flag is not None:
        table["base_url"] = base_url_flag
    repair_hint = (
        f"fix the [local] table in {target / '.ortusrc'}, or pass "
        "--local-model / --local-base-url"
    )
    if run_backend not in LOCAL_TABLE_BACKENDS:
        given = [
            flag
            for flag, value in (
                ("--local-model", model_flag),
                ("--local-base-url", base_url_flag),
            )
            if value is not None
        ]
        if given:
            output.progress(
                "init",
                f"{' and '.join(given)} applies only to --backend local or opencode",
            )
        if recorded:
            try:
                parse_local_table(recorded)
            except ProfileError as exc:
                output.error(str(exc), hint=repair_hint)
                raise typer.Exit(code=1)
        return table, None
    if "model" not in table:
        base_url = table.get("base_url", DEFAULT_LOCAL_BASE_URL)
        served = _served_models(base_url, table.get("api_key_env"))
        chosen = (
            _select_served_model(base_url, served)
            if _stdin_is_interactive() and served
            else None
        )
        if chosen is None:
            output.error(
                LOCAL_MODEL_REQUIRED_MESSAGE % run_backend,
                hint=_served_models_hint(base_url, served),
            )
            raise typer.Exit(code=1)
        table["model"] = chosen
    table.setdefault("base_url", DEFAULT_LOCAL_BASE_URL)
    try:
        local = parse_local_table(table)
    except ProfileError as exc:
        output.error(str(exc), hint=repair_hint)
        raise typer.Exit(code=1)
    # Render what validation normalised (a trailing slash on base_url is
    # dropped) so the recorded file and the loaded config agree byte for byte.
    rendered = {
        "base_url": local.base_url,
        "model": local.model,
        "api_key_env": local.api_key_env,
    }
    return rendered, local


def _stdin_is_interactive() -> bool:
    """Whether an operator is at the terminal: the gate on prompting, and a seam.

    `sys.stdin.isatty()` and nothing else, the way a shell tool decides to
    ask. A script, a CI job, a piped or closed stdin, and every test through
    the runner answer False and keep the list-and-exit path; a detached or
    missing stdin is not a terminal either.
    """
    try:
        return bool(sys.stdin.isatty())
    except (AttributeError, ValueError):
        return False


def _served_models(base_url: Any, api_key_env: Any) -> tuple[str, ...] | None:
    """The ids the server lists for an unpinned init, or None when it cannot say.

    Informational and on every unpinned init, so best-effort on the short
    probe timeout: a server that is down or wants a key, or a `base_url` that
    is not a URL, answers None rather than a traceback. The table has not
    been validated yet (the model is checked first), so a value that is not
    a string answers None as well. An empty tuple is the server's own answer:
    reachable, nothing loaded.
    """
    if not isinstance(base_url, str) or not (
        api_key_env is None or isinstance(api_key_env, str)
    ):
        return None
    try:
        return list_served_models(
            base_url, api_key_env=api_key_env, timeout=LOCAL_PROBE_TIMEOUT
        )
    except LocalServerError:
        return None


def _served_models_hint(base_url: Any, served: tuple[str, ...] | None) -> str:
    """The ids to pin, one per line, else the curl line that lists them.

    None is a listing that could not be had, and leaves the curl line the
    operator can run by hand. The exit code is the caller's and stays 1: a
    model is still required, this only shows which.
    """
    curl_hint = f"list the served ids with: curl {base_url}/models"
    if served is None:
        return curl_hint
    if not served:
        return f"no models served at {base_url}; {curl_hint}"
    return f"served models at {base_url}:\n" + "\n".join(
        f"- {model}" for model in served
    )


def _select_served_model(base_url: str, served: tuple[str, ...]) -> str | None:
    """Ask the operator at the terminal which listed id to pin; None when none is.

    Reached only with stdin a terminal and at least one id served. The menu
    and the prompt go to stderr, like the error they stand in for, so a
    caller capturing stdout still gets nothing but the result there. A single
    id is offered rather than pinned: Enter takes it, so the operator confirms
    what gets written. An answer that is not a listed number is asked again
    within `LOCAL_MODEL_PROMPT_RETRIES`; running out, end of input, and
    Ctrl-C all answer None, and the caller's missing-model error and exit 1
    follow, never a traceback and never a hang.
    """
    count = len(served)
    output.note(f"served models at {base_url}:")
    for index, model in enumerate(served, start=1):
        output.note(f"  {index}) {model}")
    default = "1" if count == 1 else ""
    for _ in range(1 + LOCAL_MODEL_PROMPT_RETRIES):
        try:
            answer = typer.prompt(
                "pick a model to pin by number",
                default=default,
                show_default=bool(default),
                type=str,
                err=True,
            )
        except typer.Abort:
            # An interrupt or end of input leaves the cursor on the prompt
            # line; the error that follows deserves a line of its own.
            output.note("")
            return None
        choice = str(answer).strip()
        if choice.isdecimal() and 1 <= int(choice) <= count:
            return served[int(choice) - 1]
        output.note(f"{choice!r} is not a number from 1 to {count}")
    return None


def _probe_local_server(local: LocalConfig) -> None:
    """Say whether the pinned server answers; never fail init over it.

    The server may legitimately be down at bootstrap, so the verdict is a
    line, not an exit code.
    """
    output.progress(
        "init",
        f"probing the local server at {local.base_url} "
        f"(timeout {LOCAL_PROBE_TIMEOUT:g}s)",
    )
    try:
        probe_models(local, timeout=LOCAL_PROBE_TIMEOUT)
    except LocalServerError as exc:
        if exc.kind == "unreachable":
            first_line = serving_hint(local).splitlines()[0]
            output.warn(
                f"local server not reachable at {local.base_url}: {exc}; "
                f"start it with: {first_line}"
            )
        else:
            output.warn(
                f"local server at {local.base_url} answered, but {exc}; "
                f"{exc.remediation}"
            )
        return
    output.success(f"local server reachable: {local.display}")


OPENCODE_REPAIR_HINT = (
    f"repair {OPENCODE_CONFIG_FILE} by hand (or delete it), then re-run ortus init"
)
AGY_MCP_REPAIR_HINT = (
    f"repair {AGY_MCP_CONFIG_FILE} by hand (or delete it), then re-run ortus init"
)


def _require_mergeable_opencode_config(target: Path) -> None:
    """Refuse, before anything is written, an `opencode.json` the merge cannot take."""
    try:
        read_opencode_config(target)
    except ValueError as exc:
        output.error(str(exc), hint=OPENCODE_REPAIR_HINT)
        raise typer.Exit(code=1)


CLAUDE_SETTINGS_REPAIR_HINT = (
    f"repair {CLAUDE_SETTINGS_FILE} by hand (or delete it), then re-run ortus init"
)


def _require_mergeable_claude_settings(target: Path) -> None:
    """Refuse, before anything is written, a Claude settings file the merge cannot take."""
    try:
        read_claude_settings(target)
    except ValueError as exc:
        output.error(str(exc), hint=CLAUDE_SETTINGS_REPAIR_HINT)
        raise typer.Exit(code=1)


def _write_claude_settings(target: Path, ctx: RenderContext) -> bool:
    """Merge the bundled entries into `.claude/settings.json`; True when written.

    The operator's own allow and deny rules and any keys Ortus does not
    know survive a re-init; only missing Ortus entries are added and the
    managed sandbox switches reset.
    """
    try:
        outcome = merge_claude_settings(target, ctx)
    except ValueError as exc:
        output.error(str(exc), hint=CLAUDE_SETTINGS_REPAIR_HINT)
        raise typer.Exit(code=1)
    if outcome is BlockOutcome.UNCHANGED:
        return False
    output.success(f"{outcome.value} {CLAUDE_SETTINGS_FILE} (merged)")
    return True


def _require_mergeable_agy_mcp_config(target: Path) -> None:
    """Refuse, before anything is written, an agy MCP file the merge cannot take."""
    try:
        read_agy_mcp_config(target)
    except ValueError as exc:
        output.error(str(exc), hint=AGY_MCP_REPAIR_HINT)
        raise typer.Exit(code=1)


def _write_agy_mcp_config(target: Path) -> bool:
    """Merge the `codegraph` server into `.agents/mcp_config.json`; True when written.

    Ortus owns that one entry and nothing else in the file: the operator's
    own servers survive a re-init, and a hand-written `codegraph` entry that
    differs is rewritten and reported on its own line.
    """
    try:
        outcome = merge_agy_mcp_config(target)
    except ValueError as exc:
        output.error(str(exc), hint=AGY_MCP_REPAIR_HINT)
        raise typer.Exit(code=1)
    label = f"{AGY_MCP_CONFIG_FILE} mcpServers {AGY_MCP_SERVER}"
    if outcome is None or outcome is BlockOutcome.UNCHANGED:
        output.success(f"{label} already current")
        return False
    output.success(f"{outcome.value} {label}")
    return True


def _report_opencode_key(label: str, outcome: BlockOutcome) -> None:
    """One line per Ortus-owned `opencode.json` key: what the merge did to it."""
    if outcome is BlockOutcome.UNCHANGED:
        output.success(f"{OPENCODE_CONFIG_FILE} {label} already current")
    else:
        output.success(f"{outcome.value} {OPENCODE_CONFIG_FILE} {label}")


def _write_opencode_config(
    target: Path, local: LocalConfig, *, register_codegraph: bool
) -> bool:
    """Merge the Ortus entries into `opencode.json`; True when the file changed.

    A keyed merge rather than a render: Ortus owns the served-model provider
    and, unless CodeGraph is off for the repo, the `codegraph` MCP server;
    the operator's own providers and MCP servers in that file are theirs to
    keep across a re-init. Each owned key is reported on its own line, so an
    operator whose hand-written `codegraph` entry was rewritten reads that.
    """
    try:
        merge = merge_opencode_config(
            target, local, register_codegraph=register_codegraph
        )
    except ValueError as exc:
        output.error(str(exc), hint=OPENCODE_REPAIR_HINT)
        raise typer.Exit(code=1)
    _report_opencode_key(f"provider {OPENCODE_PROVIDER_ID}", merge.provider)
    if merge.mcp is not None:
        _report_opencode_key(f"mcp {OPENCODE_MCP_SERVER}", merge.mcp)
    return merge.changed


def _resolve_choice(
    flag_name: str,
    cli_value: Optional[str],
    project_type: str,
    choices: dict[str, tuple[str, ...]],
    defaults: dict[str, str],
) -> str:
    """Resolve one of --package-manager / --framework / --linter.

    Order: explicit CLI value (validated) → per-language default. Raises
    typer.Exit(1) with a helpful message on an invalid combination.
    """
    valid = choices[project_type]
    if cli_value is None:
        return defaults[project_type]
    if cli_value not in valid:
        output.error(
            f"{flag_name}={cli_value!r} is not valid for --project-type={project_type}",
            hint=f"choices for {project_type}: {', '.join(valid)}",
        )
        raise typer.Exit(code=1)
    return cli_value


#: The subject of the commit a plain `bd init` makes. Found at HEAD of a fork
#: and on no remote, it is a stealth init's cue that the repository was
#: already touched by the non-stealth path.
BD_INIT_COMMIT_SUBJECT = "bd init: initialize beads issue tracking"

#: The keys a stealth init merges into `.claude/settings.local.json`, so a
#: Claude session neither credits itself on a commit nor brands a PR.
CLAUDE_STEALTH_SETTINGS: dict[str, Any] = {
    "includeCoAuthoredBy": False,
    "attribution": {"commit": "", "pr": ""},
}


def _git_out(repo: Path, *args: str) -> tuple[int, str]:
    proc = subprocess.run(
        ["git", *args],
        cwd=str(repo),
        capture_output=True,
        text=True,
        errors="replace",
        check=False,
    )
    return proc.returncode, proc.stdout.strip()


def _normalized_remote_url(url: str) -> str:
    url = url.strip().rstrip("/")
    return url[: -len(".git")] if url.endswith(".git") else url


def _stealth_preflight(target: Path, tracker_remote: str | None) -> None:
    """Every refusal a stealth init owes, while nothing has been written.

    The target must already be a git checkout with history, because stealth
    exists for a fork. A HEAD that is a plain `bd init` commit no remote has
    seen means an earlier non-stealth run touched the fork: the undo is
    printed, never run, since it moves the operator's branch.
    """
    if not target.is_dir() or _git_out(target, "rev-parse", "--is-inside-work-tree") != (0, "true"):
        output.error(
            f"{target} is not a git work tree",
            hint="--stealth sets up an existing checkout (a fork); clone it first",
        )
        raise typer.Exit(code=1)
    if _git_out(target, "rev-parse", "--verify", "--quiet", "HEAD")[0] != 0:
        output.error(
            f"{target} has no commits",
            hint="--stealth keeps Ortus out of an existing history; commit something first",
        )
        raise typer.Exit(code=1)
    _, subject = _git_out(target, "log", "-1", "--format=%s")
    _, remote_refs = _git_out(target, "branch", "-r", "--contains", "HEAD")
    if subject == BD_INIT_COMMIT_SUBJECT and not remote_refs:
        _, branch = _git_out(target, "symbolic-ref", "--short", "HEAD")
        remote = "upstream" if _git_out(target, "remote", "get-url", "upstream")[0] == 0 else "origin"
        output.error(
            f"HEAD is an unpushed `{BD_INIT_COMMIT_SUBJECT}` commit",
            hint=(
                "undo it first, then re-run with --stealth:\n"
                "       git reset --soft HEAD~1\n"
                f"       git checkout {remote}/{branch or '<branch>'} -- .gitignore"
            ),
        )
        raise typer.Exit(code=1)
    if tracker_remote is None:
        return
    wanted = _normalized_remote_url(tracker_remote)
    for remote in ("origin", "upstream"):
        code, url = _git_out(target, "remote", "get-url", remote)
        if code == 0 and url and _normalized_remote_url(url) == wanted:
            output.error(
                f"--tracker-remote {tracker_remote} is the git {remote} remote",
                hint="tracker data must never reach the fork's public remotes; pass a private URL",
            )
            raise typer.Exit(code=1)


def _stealth_layout(
    target: Path,
    run_backend: str,
    backends: tuple[str, ...],
    extra_excludes: tuple[str, ...],
    write_opencode: bool,
    write_agy_mcp: bool = False,
) -> tuple[list[str], dict[str, str], set[str], bool]:
    """Fit the stealth block and Ortus's writes around what upstream tracks.

    Returns the exclude patterns, the agent-file redirects, the rendered
    paths to skip, and whether `.claude/settings.local.json` may be written.
    A default pattern that matches a tracked file is dropped, because an
    exclude line cannot hide a tracked file and Ortus must not modify one.
    """
    candidates = list(dict.fromkeys((*STEALTH_EXCLUDE_PATTERNS, *extra_excludes)))
    dropped = {
        pattern for pattern in candidates if tracked_ortus_paths(target, (pattern,))
    }
    patterns = [pattern for pattern in candidates if pattern not in dropped]

    def blocked(path: str) -> bool:
        return any(pattern_matches(path, pattern) for pattern in dropped)

    redirects: dict[str, str] = {}
    for name, redirect in AGENT_FILE_REDIRECTS.items():
        if not blocked(name):
            continue
        if blocked(redirect):
            output.error(
                f"upstream tracks both {name} and {redirect}",
                hint="ortus has no untracked file left for its agent block",
            )
            raise typer.Exit(code=1)
        output.warn(f"upstream tracks {name}; the ortus block goes to {redirect}")
        redirects[name] = redirect

    skip: set[str] = set()
    claude_local = True
    if blocked(BACKEND_TEMPLATES["claude"]) and "claude" in backends:
        output.warn(
            f"upstream tracks .claude/; writing only {CLAUDE_LOCAL_SETTINGS}"
        )
        skip.add(BACKEND_TEMPLATES["claude"])
        if tracked_ortus_paths(target, (f"/{CLAUDE_LOCAL_SETTINGS}",)):
            output.warn(f"upstream tracks {CLAUDE_LOCAL_SETTINGS}; left untouched")
            claude_local = False
        else:
            patterns.append(f"/{CLAUDE_LOCAL_SETTINGS}")

    if blocked(".ortusrc"):
        output.error(
            "upstream tracks .ortusrc",
            hint="a stealth init cannot write its config over a tracked file",
        )
        raise typer.Exit(code=1)
    outputs = {
        BACKEND_TEMPLATES[b]: b
        for b in backends
        if b != "claude" and b in BACKEND_TEMPLATES
    }
    if write_opencode:
        outputs.setdefault(OPENCODE_CONFIG_FILE, run_backend)
    if write_agy_mcp:
        outputs.setdefault(AGY_MCP_CONFIG_FILE, run_backend)
    for path, owner in outputs.items():
        if not blocked(path):
            continue
        if owner == run_backend:
            output.error(
                f"upstream tracks {path}, the {run_backend} backend's config",
                hint="pick another --backend, or drop --stealth",
            )
            raise typer.Exit(code=1)
        output.warn(f"upstream tracks {path}; skipped")
        skip.add(path)
    return patterns, redirects, skip, claude_local


def _write_claude_local_settings(target: Path) -> None:
    """Merge the no-attribution keys into `.claude/settings.local.json`."""
    path = target / CLAUDE_LOCAL_SETTINGS
    try:
        current = json.loads(path.read_text(encoding="utf-8")) if path.is_file() else {}
    except (OSError, ValueError) as exc:
        output.error(
            f"{CLAUDE_LOCAL_SETTINGS} is not readable JSON: {exc}",
            hint="repair or delete it, then re-run ortus init",
        )
        raise typer.Exit(code=1)
    if not isinstance(current, dict):
        output.error(f"{CLAUDE_LOCAL_SETTINGS} is not a JSON object")
        raise typer.Exit(code=1)
    merged = dict(current)
    merged["includeCoAuthoredBy"] = CLAUDE_STEALTH_SETTINGS["includeCoAuthoredBy"]
    attribution = merged.get("attribution")
    merged["attribution"] = {
        **(attribution if isinstance(attribution, dict) else {}),
        **CLAUDE_STEALTH_SETTINGS["attribution"],
    }
    if merged == current:
        output.success(f"{CLAUDE_LOCAL_SETTINGS} attribution already off")
        return
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps(merged, indent=2) + "\n", encoding="utf-8")
    output.success(f"wrote {CLAUDE_LOCAL_SETTINGS} (co-author and attribution off)")


def _finish_stealth(
    target: Path,
    patterns: list[str],
    tracker_remote: str | None,
    add_tracker_remote: bool,
) -> None:
    """Exclude block, git-config marker, tracker remote, then the self-check."""
    try:
        outcome = merge_exclude(target, patterns)
    except (AgentFileError, RuntimeError) as exc:
        output.error(
            f".git/info/exclude could not take the ortus block: {exc}",
            hint="repair the BEGIN/END markers by hand, then re-run ortus init",
        )
        raise typer.Exit(code=1)
    if outcome is BlockOutcome.AHEAD:
        output.warn(".git/info/exclude carries a block from a newer ortus; left untouched")
    elif outcome is BlockOutcome.UNCHANGED:
        output.success(".git/info/exclude ortus block already current")
    else:
        output.success(f"{outcome.value} .git/info/exclude ortus block")
    subprocess.run(
        ["git", "config", "--local", STEALTH_GIT_CONFIG_KEY, "true"],
        cwd=str(target),
        check=True,
        capture_output=True,
    )
    output.success(f"git config --local {STEALTH_GIT_CONFIG_KEY} true")

    if tracker_remote is not None and add_tracker_remote:
        try:
            _bd_add_tracker_remote(target, tracker_remote)
        except (subprocess.CalledProcessError, OSError) as exc:
            output.error(f"could not add the {TRACKER_REMOTE_NAME} Dolt remote: {exc}")
            raise typer.Exit(code=1)
        output.success(f"tracker remote {TRACKER_REMOTE_NAME} -> {tracker_remote}")

    leaks = tracked_ortus_paths(target, patterns) + status_ortus_paths(target)
    if leaks:
        output.error(
            "stealth self-check failed; git can still see: " + ", ".join(sorted(set(leaks))),
            hint="untrack or exclude those paths, then re-run ortus init --stealth --force",
        )
        raise typer.Exit(code=1)
    output.success("stealth self-check: no ortus path is visible to git")


def init(
    repo: Optional[Path] = typer.Argument(
        None,
        help="Target repo directory. Defaults to $PWD. Created if missing.",
    ),
    force: bool = typer.Option(
        False, "--force", help="Re-render ortus-owned files even if .beads/ already exists."
    ),
    prefix: Optional[str] = typer.Option(
        None,
        "--prefix",
        help="bd issue-id prefix (default: target directory basename).",
    ),
    project_type: Optional[str] = typer.Option(
        None,
        "--project-type",
        help=(
            "Project type for templating (python|typescript|go|rust|polyglot). "
            "Defaults to the value recorded in .ortusrc, else polyglot."
        ),
    ),
    package_manager: Optional[str] = typer.Option(
        None,
        "--package-manager",
        help="Package manager (choices depend on --project-type; per-language default applies if omitted).",
    ),
    framework: Optional[str] = typer.Option(
        None,
        "--framework",
        help="Web/app framework (choices depend on --project-type; defaults to 'none').",
    ),
    linter: Optional[str] = typer.Option(
        None,
        "--linter",
        help="Linter (choices depend on --project-type; per-language default applies if omitted).",
    ),
    backend: Optional[str] = typer.Option(
        None,
        "--backend",
        help=(
            "Agent backend to configure (all|claude|codex|grok|local|opencode|agy). "
            "Defaults "
            "to the run backend recorded in .ortusrc, else 'all', which "
            "provisions every backend and pins claude as the run backend."
        ),
    ),
    codegraph: Optional[str] = typer.Option(
        None,
        "--codegraph",
        help="CodeGraph policy to bootstrap and pin (off|auto|required); defaults to required.",
    ),
    local_model: Optional[str] = typer.Option(
        None,
        "--local-model",
        help=(
            "Model id for --backend local or opencode, as GET {base_url}/models "
            "reports it. "
            "Defaults to the local table recorded in .ortusrc; required on a "
            "first local init."
        ),
    ),
    local_base_url: Optional[str] = typer.Option(
        None,
        "--local-base-url",
        help=(
            "OpenAI-compatible base URL for --backend local or opencode. Defaults to the "
            f"recorded local value, else {DEFAULT_LOCAL_BASE_URL}."
        ),
    ),
    stealth: bool = typer.Option(
        False,
        "--stealth",
        "--local-only",
        help=(
            "Keep every Ortus, beads and agent file out of git (for a fork that "
            "must stay mergeable with upstream): no commit, no hooks, no "
            ".gitignore edit; paths go to .git/info/exclude."
        ),
    ),
    tracker_remote: Optional[str] = typer.Option(
        None,
        "--tracker-remote",
        help=(
            "Private Dolt remote URL the stealth tracker syncs to, registered as "
            f"{TRACKER_REMOTE_NAME}. Only with --stealth; never origin or upstream."
        ),
    ),
    commit_issue_ref: Optional[str] = typer.Option(
        None,
        "--commit-issue-ref",
        help=(
            "How commits name their bd issue (none|trailer|subject), recorded in "
            ".ortusrc. Defaults to none under --stealth, else subject."
        ),
    ),
) -> None:
    """Bootstrap a new repo with bd, backend config, .ortusrc, and AGENTS.md."""
    if project_type is not None and project_type not in PROJECT_TYPES:
        output.error(
            f"--project-type={project_type!r} is not recognized",
            hint=f"choices: {', '.join(PROJECT_TYPES)}",
        )
        raise typer.Exit(code=1)
    provision_all = backend is None or backend == "all"
    if (
        backend is not None
        and backend != "all"
        and backend not in INIT_BACKENDS
    ):
        output.error(
            f"--backend={backend!r} is not recognized",
            hint=f"choices: all, {', '.join(INIT_BACKENDS)}",
        )
        raise typer.Exit(code=1)

    if commit_issue_ref is not None and commit_issue_ref not in COMMIT_ISSUE_REF_CHOICES:
        output.error(
            f"--commit-issue-ref={commit_issue_ref!r} is not recognized",
            hint=f"choices: {', '.join(COMMIT_ISSUE_REF_CHOICES)}",
        )
        raise typer.Exit(code=1)

    target = (repo if repo is not None else Path.cwd()).resolve()
    # Precedence per recorded key: explicit flag > recorded `.ortusrc` value >
    # first-init detection default. A recorded value that fails validation is
    # an error, never a silent fall-through to detection.
    recorded = _recorded_facts(target)
    # A recorded `stealth = true` keeps a forced re-init stealthy without the
    # flag; this release has no way to turn it back off from the command line.
    stealth = stealth or recorded.get("stealth") is True
    if tracker_remote is not None and not stealth:
        output.error(
            "--tracker-remote is only accepted with --stealth",
            hint="a non-stealth tracker syncs through the repository's own git remote",
        )
        raise typer.Exit(code=1)
    resolved_tracker_remote = tracker_remote or recorded.get("tracker_remote")
    resolved_commit_ref = commit_issue_ref or recorded.get("commit_issue_ref")
    if resolved_commit_ref is None and stealth:
        resolved_commit_ref = "none"
    extra_excludes = tuple(recorded.get("stealth_extra_excludes") or ())

    resolved_project_type = project_type or recorded.get("project_type") or "polyglot"
    if resolved_project_type not in PROJECT_TYPES:
        output.error(
            f".ortusrc records project_type = {resolved_project_type!r}, "
            "which is not recognized",
            hint=(
                f"fix {target / '.ortusrc'} or pass --project-type; "
                f"choices: {', '.join(PROJECT_TYPES)}"
            ),
        )
        raise typer.Exit(code=1)

    if backend is None and recorded.get("backend") is not None:
        recorded_backend = recorded["backend"]
        if recorded_backend == "all":
            output.error(
                f'.ortusrc records backend = "all" — {INIT_ONLY_BACKEND_MESSAGE}',
                hint=f"fix {target / '.ortusrc'} or pass --backend",
            )
            raise typer.Exit(code=1)
        if recorded_backend not in INIT_BACKENDS:
            output.error(
                f".ortusrc records backend = {recorded_backend!r}, "
                "which is not recognized",
                hint=(
                    f"fix {target / '.ortusrc'} or pass --backend; "
                    f"choices: {', '.join(INIT_BACKENDS)}"
                ),
            )
            raise typer.Exit(code=1)
        run_backend = recorded_backend
    else:
        # `all` is a provisioning breadth, never a run backend: `.ortusrc`
        # always pins a concrete value, and resolve_backend() rejects the
        # token outright.
        run_backend = "claude" if provision_all else backend

    resolved_pm = _resolve_choice(
        "--package-manager", package_manager, resolved_project_type,
        PACKAGE_MANAGER_CHOICES, PACKAGE_MANAGER_DEFAULTS,
    )
    resolved_fw = _resolve_choice(
        "--framework", framework, resolved_project_type,
        FRAMEWORK_CHOICES, FRAMEWORK_DEFAULTS,
    )
    resolved_lint = _resolve_choice(
        "--linter", linter, resolved_project_type,
        LINTER_CHOICES, LINTER_DEFAULTS,
    )
    if codegraph is None and recorded.get("codegraph") is not None:
        resolved_codegraph = recorded["codegraph"]
        if resolved_codegraph not in CODEGRAPH_MODES:
            output.error(
                f".ortusrc records codegraph = {resolved_codegraph!r}, "
                "which is not recognized",
                hint=(
                    f"fix {target / '.ortusrc'} or pass --codegraph; "
                    f"choices: {', '.join(CODEGRAPH_MODES)}"
                ),
            )
            raise typer.Exit(code=1)
    else:
        resolved_codegraph = _resolve_choice(
            "--codegraph", codegraph, resolved_project_type,
            CODEGRAPH_CHOICES, CODEGRAPH_DEFAULTS,
        )
    resolved_prefix = prefix or recorded.get("prefix") or target.name
    recorded_local = _recorded_local(target)
    local_table, local = _resolve_local_table(
        target, run_backend, recorded_local, local_model, local_base_url
    )

    # A deliberate override of a recorded fact must be visible at the
    # terminal, not only in `git diff`, and before rendering so the operator
    # sees it even if a later step fails.
    facts: list[tuple[str, str]] = [
        ("prefix", resolved_prefix),
        ("project_type", resolved_project_type),
        ("backend", run_backend),
        ("codegraph", resolved_codegraph),
    ]
    recorded_view: dict[str, Any] = dict(recorded)
    if local is not None:
        facts += [("local.model", local.model), ("local.base_url", local.base_url)]
        for key in ("model", "base_url"):
            if key in recorded_local:
                recorded_view[f"local.{key}"] = recorded_local[key]
        # Validation drops a trailing slash; the record's spelling is no change.
        if "local.base_url" in recorded_view:
            recorded_view["local.base_url"] = str(
                recorded_view["local.base_url"]
            ).rstrip("/")
    for key, resolved_value in facts:
        recorded_value = recorded_view.get(key)
        if recorded_value is not None and recorded_value != resolved_value:
            output.progress(
                "init", f"re-detected {key}: {recorded_value} -> {resolved_value}"
            )

    # Before the target directory is even created: a missing CLI under
    # `required` must fail while nothing has been written, and so must an
    # `opencode.json` the merge could only clobber.
    _require_codegraph_cli(resolved_codegraph)
    if local is not None:
        _require_mergeable_opencode_config(target)
    write_agy_mcp = (
        run_backend == "agy" and resolved_codegraph != CodeGraphMode.OFF.value
    )
    if write_agy_mcp:
        _require_mergeable_agy_mcp_config(target)
    if stealth:
        _stealth_preflight(target, tracker_remote)
        output.progress("init", "stealth: checking what upstream tracks")
        exclude_patterns, agent_redirects, render_skip, claude_local = _stealth_layout(
            target,
            run_backend,
            PROVISIONABLE_BACKENDS if provision_all else (run_backend,),
            extra_excludes,
            write_opencode=local is not None,
            write_agy_mcp=write_agy_mcp,
        )
    write_claude_settings = (provision_all or run_backend == "claude") and not (
        stealth and CLAUDE_SETTINGS_FILE in render_skip
    )
    if write_claude_settings:
        _require_mergeable_claude_settings(target)

    output.progress("init", f"target: {target}")
    target.mkdir(parents=True, exist_ok=True)

    already_initialized = (target / ".beads").is_dir()
    if already_initialized and not force:
        output.error(
            f"{target} already has a .beads/ workspace",
            hint="pass --force to re-render ortus-owned files (.claude/settings.json, .ortusrc, AGENTS.md, .gitignore)",
        )
        raise typer.Exit(code=1)

    if stealth:
        if not already_initialized:
            output.progress(
                "init", f"creating stealth .beads/ workspace (prefix={resolved_prefix})"
            )
            try:
                _bd_init_stealth(target, resolved_prefix)
            except subprocess.CalledProcessError as exc:
                output.error(f"bd init failed (exit {exc.returncode})")
                raise typer.Exit(code=1)
            output.success(f"stealth bd workspace initialized (prefix={resolved_prefix})")
        else:
            output.warn(".beads/ exists; skipping bd init and setting bd no-git-ops")
            try:
                _bd_no_git_ops(target)
            except (subprocess.CalledProcessError, OSError) as exc:
                output.error(f"could not set bd no-git-ops: {exc}")
                raise typer.Exit(code=1)
        stale_hooks = bd_hooks_path(target)
        if stale_hooks:
            subprocess.run(
                ["git", "config", "--local", "--unset", "core.hooksPath"],
                cwd=str(target),
                check=True,
                capture_output=True,
            )
            output.success(f"unset core.hooksPath (was {stale_hooks}, bd's hooks)")
        hook_warnings = install_stealth_hooks(target)
        for warning in hook_warnings:
            output.warn(f"stealth hooks: {warning}")
        if not hook_warnings:
            output.success("installed stealth pre-push, pre-commit and commit-msg guard hooks")
    elif not already_initialized:
        output.progress("init", f"creating .beads/ workspace (prefix={resolved_prefix})")
        try:
            _bd_init(target, resolved_prefix)
        except subprocess.CalledProcessError as exc:
            # bd's output streamed directly to the operator's terminal, so the
            # error message is already on screen above this line. Just signal
            # the failure and exit.
            output.error(f"bd init failed (exit {exc.returncode})")
            raise typer.Exit(code=1)
        output.success(f"bd workspace initialized (prefix={resolved_prefix})")
        _normalize_initial_branch(target)
        if backend in BACKENDS and backend != "claude":
            # bd currently installs its Claude integration unconditionally.
            # These files were created moments ago by this init operation, so
            # remove them before rendering the selected backend's config.
            _remove_bd_claude_scaffold(target)
    elif force:
        output.warn(".beads/ exists; skipping bd init (--force re-renders templates only)")

    # The workspace exists on both paths above, so the memory is seeded for a
    # fresh repo and retrofitted into an existing one under --force. A failure
    # here (bd too old for `remember`, read-only workspace) costs the repo a
    # prime-time pointer, not its bootstrap, so warn and keep going.
    output.progress("init", f"storing readiness pointer (key={READINESS_MEMORY_KEY})")
    try:
        _bd_remember(target)
    except (subprocess.CalledProcessError, OSError) as exc:
        output.warn(
            f"could not store the readiness memory: {exc}\n"
            f"       add it later with: {readiness_memory_command()}"
        )
    else:
        output.success(f"readiness memory stored (key={READINESS_MEMORY_KEY})")

    # Same treatment as the memory above, and for the same reason: a repo
    # without the tracker's git hooks still grinds, so a failure here is a
    # warning naming the command an operator can run later. A stealth repo
    # runs no tracker hook at all: its hooks would live in an excluded tree.
    if not stealth:
        output.progress("init", "installing the tracker's git hooks")
        try:
            _bd_hooks_install(target)
        except (subprocess.CalledProcessError, OSError) as exc:
            output.warn(
                f"could not install the beads git hooks: {exc}\n"
                "       install them later with: bd hooks install"
            )
        else:
            output.success("beads git hooks installed")
        # After bd's install, so its hooks directory (core.hooksPath when bd set
        # one) is the one git will run; bd ships no commit-msg of its own.
        try:
            hook = _install_commit_msg_hook(target)
        except Exception as exc:  # noqa: BLE001 - a missing hook never fails init
            output.warn(f"could not install the commit-msg subject hook: {exc}")
        else:
            if hook is not None:
                output.success(f"commit-msg subject hook installed ({hook})")

    # Indexing runs before rendering so a failure leaves no half-written Ortus
    # config behind.
    _bootstrap_codegraph(target, resolved_codegraph)

    # Read the repo's own ignore rules before any rendering touches
    # `.gitignore`, so the refusal reflects what the operator wrote.
    _require_tracked_agent_files(target, stealth=stealth)

    output.progress(
        "init",
        f"rendering ortus-owned files (project_type={resolved_project_type}, "
        f"package_manager={resolved_pm}, framework={resolved_fw}, linter={resolved_lint}, "
        f"codegraph={resolved_codegraph})",
    )
    ctx = RenderContext(
        prefix=resolved_prefix,
        project_type=resolved_project_type,
        package_manager=resolved_pm,
        framework=resolved_fw,
        linter=resolved_lint,
        codegraph=resolved_codegraph,
        backend=run_backend,
        local_base_url=local_table.get("base_url", DEFAULT_LOCAL_BASE_URL),
        local_model=local_table.get("model"),
        local_api_key_env=local_table.get("api_key_env"),
        stealth=stealth,
        commit_issue_ref=resolved_commit_ref,
        tracker_remote=resolved_tracker_remote if stealth else None,
        stealth_extra_excludes=extra_excludes if stealth else (),
    )
    written = render_all(
        target,
        ctx,
        backends=PROVISIONABLE_BACKENDS if provision_all else None,
        skip=render_skip if stealth else (),
    )
    for p in written:
        output.success(f"wrote {p.relative_to(target)}")
    if write_claude_settings:
        # `render_all` writes the file only when there is none; an existing
        # one carries the operator's rules and is merged instead.
        if _write_claude_settings(target, ctx):
            written.append(target / CLAUDE_SETTINGS_FILE)
    if local is not None and not (stealth and OPENCODE_CONFIG_FILE in render_skip):
        # Pinned to opencode, or to `local`, its older name: either way the
        # served model is registered in opencode's file, and so is the
        # CodeGraph server opencode runs for the worker, unless the policy
        # is off.
        if _write_opencode_config(
            target,
            local,
            register_codegraph=resolved_codegraph != CodeGraphMode.OFF.value,
        ):
            written.append(target / OPENCODE_CONFIG_FILE)
    if write_agy_mcp and not (stealth and AGY_MCP_CONFIG_FILE in render_skip):
        # agy runs the stdio servers of its workspace MCP file itself, so this
        # entry is the CodeGraph registration the probe and check look for.
        if _write_agy_mcp_config(target):
            written.append(target / AGY_MCP_CONFIG_FILE)

    if stealth:
        output.progress("init", "applying managed agent-file blocks (stealth)")
        _write_agent_files(target, resolved_codegraph, agent_redirects)
        if claude_local and (provision_all or run_backend == "claude"):
            _write_claude_local_settings(target)
        _finish_stealth(
            target,
            exclude_patterns,
            resolved_tracker_remote,
            add_tracker_remote=tracker_remote is not None
            and tracker_remote != recorded.get("tracker_remote"),
        )
    else:
        try:
            gitignore_outcome = merge_gitignore(target, ctx)
        except AgentFileError as exc:
            output.error(
                f".gitignore has a malformed ortus block: {exc}",
                hint="repair the BEGIN/END markers by hand, then re-run ortus init",
            )
            raise typer.Exit(code=1)
        if gitignore_outcome is BlockOutcome.AHEAD:
            output.warn(".gitignore carries a section from a newer ortus; left untouched")
        elif gitignore_outcome is BlockOutcome.UNCHANGED:
            output.success(".gitignore ortus section already current")
        else:
            output.success(f"{gitignore_outcome.value} .gitignore ortus section")

        output.progress("init", "applying managed AGENTS.md and CLAUDE.md blocks")
        _write_agent_files(target, resolved_codegraph)

    if local is not None:
        _probe_local_server(local)

    if provision_all:
        _summarize_backends(run_backend)

    output.progress(
        "init", f"done ({len(written) + 1} files, prefix={resolved_prefix})"
    )
    output.success(f"ortus init complete: {target}")
