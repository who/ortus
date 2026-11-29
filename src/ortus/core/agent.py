"""Agent backend selection and runner construction.

Claude remains Ortus's default.  The Codex backend deliberately uses a plain
``codex exec`` prompt: slash commands are an interactive Codex surface and a
literal ``/goal`` passed to ``codex exec`` does not activate Goal mode.

Grok Build expands ``/goal`` on ``grok -p`` (memory ``grok-backend-q1`` =
EXPANDS), so that backend uses the same wrap as Claude.  GrokRunner is a
sibling of ClaudeRunner, not a subclass: Grok's sandbox and approval flags
are not Claude's.

The opencode backend is a model the operator serves themselves, driven by the
opencode CLI.  opencode speaks chat completions and runs MCP servers itself,
presenting each tool as a flat function, so neither failure the Codex
Responses path met at llama-server (a rejected ``developer`` role, namespace
tools silently dropped) can arise and nothing sits between the worker and the
server.  OpenCodeRunner is a sibling like GrokRunner because ``opencode run``
shares no flag with ``codex exec``.  The model is data in config: the
``[local]`` table of ``.ortusrc``.

``local`` names that same engine.  It stays a legal backend so a pinned
``backend = "local"`` and its ``[profiles.local.*]`` keep loading, and every
dispatch on the name (runner, prompt, decoder, check rows, CodeGraph
registration) takes opencode's path.  The Codex-driven engine it once named,
with the loopback shim that flattened namespace tools for it, is retired.
"""

from __future__ import annotations

import math
import os
import json
from collections.abc import Callable, Mapping
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Literal, cast

from ortus.core.claude import ClaudeRunner, ReadOnlyExecutionBlocked, _spawn_logged
from ortus.core.config import INIT_ONLY_BACKEND_MESSAGE, load_config
from ortus.core.codegraph import CodeGraphCapability
from ortus.core.local_backend import (
    LOCAL_TABLE_BACKENDS,
    OPENCODE_PROVIDER_ID,
    LocalConfig,
    OpenCodeBinaryError,
    load_local_config,
    resolve_opencode_binary,
)
from ortus.core.profiles import AgentProfile, Phase as Phase, ProfileError

Backend = Literal["claude", "codex", "grok", "local", "opencode", "agy"]
BACKENDS: tuple[Backend, ...] = (
    "claude",
    "codex",
    "grok",
    "local",
    "opencode",
    "agy",
)
#: The executable each backend launches. ``local`` is ``opencode`` under its
#: older name, so readiness probes look for ``opencode``, not for a binary
#: called ``local``.
BACKEND_BINARIES: dict[Backend, str] = {
    "claude": "claude",
    "codex": "codex",
    "grok": "grok",
    "local": "opencode",
    "opencode": "opencode",
    "agy": "agy",
}

# Isolated probe 2026-08-13: grok -p '/goal …' is consumed by the host goal
# driver. wrap_grok_prompt still accepts q1= so a VERBATIM re-probe can flip
# the wrap without inventing a third termination shape.
GROK_GOAL_MODE = "EXPANDS"


class BackendError(ValueError):
    """Raised when an unsupported backend name is configured."""


class CodexRunner(ClaudeRunner):
    """Run one plain, non-interactive Codex task and log its JSONL stream."""

    def __init__(
        self,
        codex_binary: str = "codex",
        *,
        extra_env: dict[str, str] | None = None,
        codegraph: CodeGraphCapability | None = None,
        sandbox_mode: str = "workspace-write",
    ) -> None:
        super().__init__(
            claude_binary=codex_binary,
            extra_env={} if extra_env is None else extra_env,
        )
        self.codegraph = codegraph
        self.sandbox_mode = sandbox_mode

    def configure_codegraph(self, capability: CodeGraphCapability | None) -> None:
        """Apply the capability produced by the outer probe to future launches."""
        self.codegraph = capability

    @property
    def codex_binary(self) -> str:
        return self.claude_binary

    def build_argv(
        self,
        prompt: str,
        *,
        fast: bool = False,
        profile: AgentProfile | None = None,
        readonly: bool = False,
        resume: str | None = None,
    ) -> list[str]:
        # `fast` is intentionally ignored. Codex service-tier selection is a
        # Codex configuration concern and is not equivalent to Claude --fast.
        # `resume` is accepted for signature parity and ignored: grind never
        # captures a Codex session id, so corrections on this backend run in
        # a fresh context carrying the pipeline record (logged as degraded).
        # Codex's own sandbox refuses the nested processes an acceptance check
        # spawns -- npm, a shell, a test runner -- with EPERM even under
        # workspace-write, so a write worker cannot run the very commands its
        # issue names. The bypass is deliberate for these trusted local seats,
        # and it replaces --sandbox rather than joining it. A launch that only
        # reads keeps Codex's protection, which costs a verifier nothing;
        # sandbox_mode survives as the way to ask for that posture. Because
        # no launch runs under workspace-write any more, none of them needs
        # the writable-roots carveout that once kept .git committable.
        if readonly or self.sandbox_mode == "read-only":
            posture = ["--sandbox", "read-only"]
        else:
            posture = ["--dangerously-bypass-approvals-and-sandbox"]
        argv = [
            self.codex_binary,
            "exec",
            prompt,
            "--json",
            *posture,
            "--color",
            "never",
        ]
        if self.codegraph is not None:
            # CLI overrides are trusted launch inputs and do not depend on a
            # repository's trust state. Values contain only an executable path,
            # fixed arguments, and an allowlist; no environment or credentials.
            argv.extend(
                [
                    "-c",
                    "mcp_servers.codegraph.command="
                    + json.dumps(self.codegraph.command),
                    "-c",
                    "mcp_servers.codegraph.args=" + json.dumps(self.codegraph.args),
                    "-c",
                    "mcp_servers.codegraph.enabled_tools="
                    + json.dumps(self.codegraph.tools),
                ]
            )
        if profile is not None and profile.model is not None:
            argv.extend(["-m", profile.model])
        if profile is not None and profile.reasoning_effort is not None:
            argv.extend(["-c", f"model_reasoning_effort={profile.reasoning_effort}"])
        return argv

    def _readonly_argv(self, argv: list[str], repo: Path) -> list[str]:
        """Trust Codex's native sandbox while leaving its runtime state writable.

        Wrapping the whole process in the Claude-oriented read-only filesystem
        sandbox also makes Codex's app-server and session directories read-only,
        preventing the verifier from starting at all. ``--sandbox read-only``
        already protects the repository for this backend.
        """

        return argv

    def preflight_readonly(self, repo: Path, *, timeout: float = 60.0) -> None:
        """No read-only posture to probe: nothing wraps the Codex process.

        Mirrors `_readonly_argv`. Codex verifies under its own ``--sandbox
        read-only``, which leaves its runtime directories writable, so the
        blocked-execution failure the Claude preflight guards cannot arise
        here — and probing would only write to the host on its behalf.
        """

        return None


@dataclass
class GrokRunner:
    """Run one non-interactive Grok Build task and log its streaming-json stream.

    Sibling of ClaudeRunner, not a subclass: Grok's ``--sandbox`` /
    ``--always-approve`` surface is not Claude's permission-mode set, and
    stuffing the grok binary into ``claude_binary`` would hide that.
    """

    grok_binary: str = "grok"
    extra_env: dict[str, str] = field(default_factory=dict)
    codegraph: CodeGraphCapability | None = None
    sandbox_mode: str = "workspace"

    def configure_codegraph(self, capability: CodeGraphCapability | None) -> None:
        """Store the outer probe result; the launch grants what starts the server.

        Grok's CodeGraph registration is file-backed in project
        ``.grok/config.toml``, so the probe hands this runner no capability to
        inject -- it passes ``None``. What a headless launch still has to
        supply is folder trust, and ``build_argv`` supplies it unconditionally
        rather than keying off this field.
        """
        self.codegraph = capability

    def build_argv(
        self,
        prompt: str,
        *,
        fast: bool = False,
        profile: AgentProfile | None = None,
        readonly: bool = False,
        resume: str | None = None,
    ) -> list[str]:
        # `fast` is intentionally ignored. Grok has no Claude-equivalent --fast
        # tier flag. This leaf emits no `-c` MCP overrides, and not because it
        # was left for later: `-c` is `--continue` on this CLI, so Codex's
        # trust-independent `-c mcp_servers.codegraph.*` registration has no
        # equivalent here. Project `.grok/config.toml` is the registration.
        #
        # Folder trust is what decides whether that registration ever starts.
        # Grok gates repo-local MCP, hooks, project instructions and skills
        # behind one grant, and a headless start needs `--trust` or a prior
        # interactive grant; without it a fresh checkout refuses the server
        # ("folder untrusted (repo-local (project-scoped) server not started
        # for an untrusted folder)"), so a `codegraph=required` worker burns a
        # claim failing its handshake over configuration that is present and
        # correct. The grant is unconditional here rather than keyed to
        # `self.codegraph`, which the probe leaves None for this backend and
        # which would therefore never emit the flag on a real run; a readonly
        # verifier needs the same grant to orient, and re-granting a folder
        # already listed in `~/.grok/trusted_folders.toml` is a no-op.
        argv = [
            self.grok_binary,
            "-p",
            prompt,
            "--output-format",
            "streaming-json",
            "--sandbox",
            "read-only" if readonly else self.sandbox_mode,
            "--always-approve",
            "--trust",
        ]
        if resume:
            argv.extend(["--resume", resume])
        if profile is not None and profile.model is not None:
            argv.extend(["-m", profile.model])
        if profile is not None and profile.reasoning_effort is not None:
            argv.extend(["--effort", profile.reasoning_effort])
        return argv

    def run(
        self,
        prompt: str,
        *,
        repo: Path,
        log_path: Path,
        fast: bool = False,
        profile: AgentProfile | None = None,
        timeout: float | None = None,
        readonly: bool = False,
        resume: str | None = None,
        reap_when: Callable[[], bool] | None = None,
        reap_poll: float = 2.0,
        on_poll: Callable[[], None] | None = None,
    ) -> int:
        """Spawn grok, tee output to log_path (NOT stdout), return exit code."""
        argv = self.build_argv(
            prompt, fast=fast, profile=profile, readonly=readonly, resume=resume
        )
        if readonly:
            argv = self._readonly_argv(argv, repo)
        return _spawn_logged(
            argv,
            repo=repo,
            log_path=log_path,
            extra_env=self.extra_env,
            timeout=timeout,
            readonly=readonly,
            reap_when=reap_when,
            reap_poll=reap_poll,
            on_poll=on_poll,
        )

    def _readonly_argv(self, argv: list[str], repo: Path) -> list[str]:
        """Trust Grok's native sandbox; do not wrap the process in bwrap.

        ``--sandbox read-only`` already protects the repository and leaves
        ``~/.grok/`` writable for session state. An outer read-only root would
        prevent the verifier from starting, same failure Codex already
        documented.
        """

        return argv

    def preflight_readonly(self, repo: Path, *, timeout: float = 60.0) -> None:
        """No Ortus-owned read-only wrapper to probe."""

        return None


#: The model and effort every agy launch pins when the profile leaves them unset.
AGY_DEFAULT_MODEL = "gemini-4-neon"
AGY_DEFAULT_EFFORT = "high"
#: The per-launch allow list a write worker needs to session-close: headless
#: agy cannot prompt, so a tool outside this list is soft-denied with exit 0.
#: An unconfigured MCP tool defaults to Ask, so the CodeGraph server's tools
#: need their own rule for the handshake to happen at all.
AGY_WRITE_SETTINGS: dict[str, Any] = {
    "permissions": {
        "allow": ["command(git)", "command(bd)", "mcp(codegraph/*)"]
    }
}
#: The line appended to the log when a launch was soft-denied; the failure
#: taxonomy matches its prefix and files the window as ``permission_denied``.
AGY_DENIAL_MARKER = (
    "ortus: agy auto-denied a {action} permission ({display_name}); add an "
    "allow rule under permissions.allow or run it interactively"
)
_AGY_DENIAL_NOTICE = "jetski: no output produced"
#: The per-launch grant of a read-only launch (Dream readers and orchestrator).
#: Deny outranks Ask and Allow in agy's permission engine, so every shell
#: command (`git`, `bd`, a redirect) and every file write is refused outright,
#: inside the terminal sandbox or out. Workspace reads stay at agy's default
#: (allowed), which is where a reader's input file lives, and the CodeGraph
#: server keeps its allow rule. A live headless run on agy 1.5.20 denied a
#: file write, `git commit`, and `bd create` under exactly this object and left
#: the scratch tree unchanged (tests/fixtures/agy-stream-readonly-denied.jsonl).
AGY_READONLY_SETTINGS: dict[str, Any] = {
    "permissions": {
        "allow": ["mcp(codegraph/*)"],
        "deny": ["command(*)", "write_file(*)"],
    }
}
_AGY_READONLY_REQUIRED_DENY = frozenset({"command(*)", "write_file(*)"})


def agy_readonly_posture_error(settings: Any) -> str | None:
    """Why ``settings`` is not the proven read-only grant, or None when it is.

    The posture holds only while both blanket deny rules are present and the
    allow list grants no command or file write that could reopen a hole.
    """

    permissions = settings.get("permissions") if isinstance(settings, dict) else None
    if not isinstance(permissions, dict):
        return "agy read-only settings carry no permissions object"
    deny = permissions.get("deny")
    deny_rules = set(deny) if isinstance(deny, list) else set()
    missing = sorted(_AGY_READONLY_REQUIRED_DENY - deny_rules)
    if missing:
        return f"agy read-only settings do not deny {', '.join(missing)}"
    allow = permissions.get("allow") or []
    opened = sorted(
        str(rule)
        for rule in (allow if isinstance(allow, list) else [allow])
        if str(rule).startswith(("command(", "write_file("))
    )
    if opened:
        return f"agy read-only settings allow {', '.join(opened)}"
    return None


#: Prefix of agy's own CLI log beside the run log. Never `grind-`, so the
#: run-log finders do not read agy's log as a grind run.
AGY_CLI_LOG_PREFIX = "agy-cli-"


def agy_cli_log_path(log_path: Path) -> Path:
    """Where agy writes its CLI log for a run that tees to ``log_path``.

    agy logs under ``$HOME`` by default, which a sandboxed worker cannot
    write; beside the run log is inside the repository's writable ``logs/``.
    """

    return log_path.parent / f"{AGY_CLI_LOG_PREFIX}{log_path.stem}.log"


def _agy_denied_action(text: str) -> dict[str, str] | None:
    """Return the first soft-denied action this launch's log slice records.

    Two signals count: a ``result`` event carrying a non-empty
    ``denied_actions`` list, and agy's stderr notice. A line that does not
    parse (a truncated final write) is skipped. The notice alone names no
    action, so it reports ``command`` / ``unknown``.
    """

    noticed = False
    for line in text.splitlines():
        if _AGY_DENIAL_NOTICE in line:
            noticed = True
        try:
            event = json.loads(line)
        except ValueError:
            continue
        if not isinstance(event, dict) or event.get("event") != "result":
            continue
        result = event.get("result")
        denied = result.get("denied_actions") if isinstance(result, dict) else None
        if isinstance(denied, list) and denied:
            first = denied[0] if isinstance(denied[0], dict) else {}
            return {
                "action": str(first.get("action") or "command"),
                "display_name": str(first.get("display_name") or "unknown"),
            }
    if noticed:
        return {"action": "command", "display_name": "unknown"}
    return None


@dataclass
class AgyRunner:
    """Run one headless Antigravity CLI worker and log its stream-json stream.

    Sibling of GrokRunner, not a subclass. agy exits 0 when headless mode
    auto-denies a tool it cannot prompt for, so ``run`` reads back what this
    launch wrote and turns that soft-deny into a nonzero exit.
    """

    agy_binary: str = "agy"
    extra_env: dict[str, str] = field(default_factory=dict)
    codegraph: CodeGraphCapability | None = None
    settings: dict[str, Any] = field(
        default_factory=lambda: json.loads(json.dumps(AGY_WRITE_SETTINGS))
    )
    readonly_settings: dict[str, Any] = field(
        default_factory=lambda: json.loads(json.dumps(AGY_READONLY_SETTINGS))
    )

    def configure_codegraph(self, capability: CodeGraphCapability | None) -> None:
        """Store the outer probe result; agy needs no per-launch wiring.

        The server is registered in the project's `.agents/mcp_config.json`,
        which agy reads itself, and `AGY_WRITE_SETTINGS` allows its tools.
        """
        self.codegraph = capability

    def build_argv(
        self,
        prompt: str,
        *,
        fast: bool = False,
        profile: AgentProfile | None = None,
        readonly: bool = False,
        resume: str | None = None,
        timeout: float | None = None,
        log_file: Path | None = None,
    ) -> list[str]:
        # `fast` has no agy equivalent and `resume` stays a fresh context.
        # Never `--mode` (unavailable on the account) and never a permission
        # bypass: the allow list in `--settings` is the whole grant. A
        # read-only launch swaps in the deny set instead of the write grant.
        settings = self.readonly_settings if readonly else self.settings
        model =(profile.model if profile is not None else None) or AGY_DEFAULT_MODEL
        effort = (
            profile.reasoning_effort if profile is not None else None
        ) or AGY_DEFAULT_EFFORT
        argv = [
            self.agy_binary,
            "-p",
            prompt,
            "--model",
            model,
            "--effort",
            effort,
            "--output-format",
            "stream-json",
            "--settings",
            json.dumps(settings, separators=(",", ":")),
        ]
        if log_file is not None:
            argv.extend(["--log-file", str(log_file)])
        if timeout is not None and timeout > 0:
            # agy rejects a bare number; grind's watchdog stays the authority.
            argv.extend(["--print-timeout", f"{int(math.ceil(timeout))}s"])
        return argv

    def run(
        self,
        prompt: str,
        *,
        repo: Path,
        log_path: Path,
        fast: bool = False,
        profile: AgentProfile | None = None,
        timeout: float | None = None,
        readonly: bool = False,
        resume: str | None = None,
        reap_when: Callable[[], bool] | None = None,
        reap_poll: float = 2.0,
        on_poll: Callable[[], None] | None = None,
    ) -> int:
        """Spawn agy, tee output to log_path, and fail a soft-denied launch."""
        if readonly:
            self.preflight_readonly(repo)
        agy_log = agy_cli_log_path(log_path)
        agy_log.parent.mkdir(parents=True, exist_ok=True)
        argv = self.build_argv(
            prompt,
            fast=fast,
            profile=profile,
            readonly=readonly,
            resume=resume,
            timeout=timeout,
            log_file=agy_log,
        )
        if readonly:
            argv = self._readonly_argv(argv, repo)
        try:
            start = log_path.stat().st_size
        except OSError:
            start = 0
        rc = _spawn_logged(
            argv,
            repo=repo,
            log_path=log_path,
            extra_env=self.extra_env,
            timeout=timeout,
            reap_when=reap_when,
            reap_poll=reap_poll,
            on_poll=on_poll,
        )
        if rc != 0:
            return rc
        with open(log_path, "rb") as fh:
            fh.seek(start)
            written = fh.read().decode("utf-8", errors="replace")
        denied = _agy_denied_action(written)
        if denied is None:
            return rc
        with open(log_path, "a", encoding="utf-8") as fh:
            if written and not written.endswith("\n"):
                fh.write("\n")
            fh.write(AGY_DENIAL_MARKER.format(**denied) + "\n")
        return 1

    def _readonly_argv(self, argv: list[str], repo: Path) -> list[str]:
        """The deny set already rides in ``--settings``; add no outer wrapper.

        Wrapping agy in the Claude-oriented read-only root would also make its
        ``--log-file`` and session state unwritable, the failure Codex and
        Grok already documented. ``--sandbox`` is not added: the live proof
        showed the deny rules alone refuse every write.
        """

        return argv

    def preflight_readonly(self, repo: Path, *, timeout: float = 60.0) -> None:
        """Check the read-only grant before a read-only phase dispatches.

        Nothing is launched: the posture is the per-launch settings object, so
        the probe is whether that object is still the proven deny set.
        """

        problem = agy_readonly_posture_error(self.readonly_settings)
        if problem is not None:
            raise ReadOnlyExecutionBlocked(problem)


#: The environment variable opencode parses as a JSON object and merges over
#: the ``permission`` table of its configuration at startup.
OPENCODE_PERMISSION_ENV = "OPENCODE_PERMISSION"
#: The read-only verify posture proven against opencode 1.18.27: with these
#: three denied, opencode drops the write, edit, and bash tools from the
#: model's surface entirely, so a verifier has nothing that can touch the
#: tree. ``bash`` is the vector the permission table cannot otherwise contain
#: (an allowed bash tool writes through a redirect), so it is denied too.
OPENCODE_READONLY_PERMISSION: dict[str, str] = {
    "edit": "deny",
    "write": "deny",
    "bash": "deny",
}
#: The environment variable opencode parses as a JSON configuration document
#: and merges over its resolved configuration at startup. Rows it places
#: under ``agent.<name>.permission`` follow the global rows in opencode's
#: permission ruleset, and the last matching row wins.
OPENCODE_CONFIG_CONTENT_ENV = "OPENCODE_CONFIG_CONTENT"
#: The agent ``opencode run`` uses when no ``--agent`` is passed.
#: ``OpenCodeRunner.build_argv`` never passes one, so this is the agent a
#: verify run resolves its permissions for.
OPENCODE_VERIFY_AGENT = "build"


def opencode_agent_scope_denial() -> dict[str, Any]:
    """The verify denial as an agent-scoped configuration document.

    ``OPENCODE_PERMISSION`` lands in the global permission table. An
    ``agent.build.permission`` allow in the project ``opencode.json``, in the
    user-level config, in ``OPENCODE_CONFIG_CONTENT``, or in an agent file
    appends its rows after the global ones, so that allow is the last match
    and hands the verifier the write tools back: proven live against
    opencode 1.18.27, where a project allow had the model rewrite a guard
    file under the global denial. The same denial placed at agent scope was
    the last match under every scope tested, so it is the guard.
    """
    return {
        "agent": {
            OPENCODE_VERIFY_AGENT: {"permission": dict(OPENCODE_READONLY_PERMISSION)}
        }
    }


def read_opencode_config_content(env: Mapping[str, str]) -> dict[str, Any]:
    """The operator's ``OPENCODE_CONFIG_CONTENT`` under ``env`` as an object.

    Absent or empty means no operator document: ``{}``. A value that is
    present but not a JSON object raises ``ReadOnlyExecutionBlocked``: the
    verify denial is merged over the operator's document so their other keys
    survive, and there is nothing to merge into a string or a list. Replacing
    the value would silently drop configuration the operator meant to apply,
    and passing it through would launch a verifier whose agent-scope posture
    is whatever that value resolves to, so neither is a verify posture.
    """
    raw = env.get(OPENCODE_CONFIG_CONTENT_ENV)
    if not raw:
        return {}
    try:
        parsed = json.loads(raw)
    except json.JSONDecodeError as exc:
        raise ReadOnlyExecutionBlocked(
            f"${OPENCODE_CONFIG_CONTENT_ENV} is not JSON ({exc}); the verify "
            "denial cannot be merged into it — fix or unset the variable"
        ) from exc
    if not isinstance(parsed, dict):
        raise ReadOnlyExecutionBlocked(
            f"${OPENCODE_CONFIG_CONTENT_ENV} is not a JSON object; the verify "
            "denial cannot be merged into it — fix or unset the variable"
        )
    return parsed


def _deep_merge(base: dict[str, Any], overlay: dict[str, Any]) -> dict[str, Any]:
    """``base`` with ``overlay`` merged in, nested objects key by key.

    A key both sides hold as objects merges recursively; otherwise the
    overlay's value replaces the base's, so a pattern table the operator put
    under a denied tool gives way to the plain ``deny``.
    """
    merged = dict(base)
    for key, value in overlay.items():
        current = merged.get(key)
        if isinstance(current, dict) and isinstance(value, dict):
            merged[key] = _deep_merge(current, value)
        else:
            merged[key] = value
    return merged


@dataclass
class OpenCodeRunner:
    """Run one headless ``opencode run`` task at an operator-served model.

    Sibling of ClaudeRunner and GrokRunner, not a subclass of either: the
    ``run --format json -m provider/model`` surface shares nothing with
    ``codex exec``. ``-m`` is always ``OPENCODE_PROVIDER_ID`` followed by a
    slash and the model, so a served id that itself carries slashes or colons
    still parses (opencode splits on the first slash). ``local`` supplies the
    model; its ``api_key_env`` is only ever the *name* of a variable that the
    provider entry in ``opencode.json`` resolves, so no key material enters
    argv, the launch environment, or a log.
    """

    local: LocalConfig
    #: What ``argv[0]`` is. ``make_runner`` supplies the absolute path
    #: ``resolve_opencode_binary`` found (PATH, then ``~/.opencode/bin``); the
    #: bare default is for callers that construct the runner themselves and
    #: launches by PATH like any other name.
    opencode_binary: str = "opencode"
    extra_env: dict[str, str] = field(default_factory=dict)
    codegraph: CodeGraphCapability | None = None

    def configure_codegraph(self, capability: CodeGraphCapability | None) -> None:
        """Store the outer probe result.

        opencode registers MCP servers in ``opencode.json`` and runs them
        itself, so there is no launch-time override to emit; that file is
        the init and check leaves' to write and to verify.
        """
        self.codegraph = capability

    def build_argv(
        self,
        prompt: str,
        *,
        fast: bool = False,
        profile: AgentProfile | None = None,
        readonly: bool = False,
        resume: str | None = None,
    ) -> list[str]:
        # `fast` is intentionally ignored: opencode has no tier flag. The
        # read-only posture rides in the environment (`launch_env`), not in
        # argv, so `readonly` leaves the argv unchanged.
        model = self.local.model
        if profile is not None and profile.model is not None:
            model = profile.model
        argv = [
            self.opencode_binary,
            "run",
            "--format",
            "json",
            "-m",
            f"{OPENCODE_PROVIDER_ID}/{model}",
        ]
        if profile is not None and profile.reasoning_effort is not None:
            # A named variant of the model. opencode 1.18.27 applies nothing
            # for a name the model does not define, so the profile validation
            # in `profiles` is the only typo check.
            argv.extend(["--variant", profile.reasoning_effort])
        if resume:
            argv.extend(["--session", resume])
        argv.append(prompt)
        return argv

    def launch_env(self, *, readonly: bool = False) -> dict[str, str]:
        """``extra_env``, plus the verify posture when ``readonly``.

        The denial travels twice, as JSON in the environment, so the posture
        is per launch and no project file changes for a verify run.
        ``OPENCODE_PERMISSION_ENV`` carries it as the global table opencode
        merges over its configured ``permission`` at startup.
        ``OPENCODE_CONFIG_CONTENT_ENV`` carries it again at agent scope for
        ``OPENCODE_VERIFY_AGENT``, merged over the document the operator
        already exports there (``extra_env`` first, the process environment
        second, the order the launch applies) so their unrelated keys
        survive. Without that second copy an agent-scoped allow in any
        configuration scope is the last match and re-advertises the write
        tools. Raises ``ReadOnlyExecutionBlocked`` when the operator's value
        is not a JSON object, the same refusal ``preflight_readonly`` gives.
        """
        env = dict(self.extra_env)
        if readonly:
            env[OPENCODE_PERMISSION_ENV] = json.dumps(
                OPENCODE_READONLY_PERMISSION, sort_keys=True
            )
            operator = read_opencode_config_content(self._operator_env())
            env[OPENCODE_CONFIG_CONTENT_ENV] = json.dumps(
                _deep_merge(operator, opencode_agent_scope_denial()), sort_keys=True
            )
        return env

    def _operator_env(self) -> dict[str, str]:
        """The environment a launch resolves: ``extra_env`` over the process's."""
        return {**os.environ, **self.extra_env}

    def run(
        self,
        prompt: str,
        *,
        repo: Path,
        log_path: Path,
        fast: bool = False,
        profile: AgentProfile | None = None,
        timeout: float | None = None,
        readonly: bool = False,
        resume: str | None = None,
        reap_when: Callable[[], bool] | None = None,
        reap_poll: float = 2.0,
        on_poll: Callable[[], None] | None = None,
    ) -> int:
        """Spawn opencode, tee output to log_path (NOT stdout), return exit code."""
        argv = self.build_argv(
            prompt, fast=fast, profile=profile, readonly=readonly, resume=resume
        )
        if readonly:
            argv = self._readonly_argv(argv, repo)
        return _spawn_logged(
            argv,
            repo=repo,
            log_path=log_path,
            extra_env=self.launch_env(readonly=readonly),
            timeout=timeout,
            readonly=readonly,
            reap_when=reap_when,
            reap_poll=reap_poll,
            on_poll=on_poll,
        )

    def _readonly_argv(self, argv: list[str], repo: Path) -> list[str]:
        """The posture is opencode's own permission table; nothing wraps the process.

        Settled, not deferred: the denial ``launch_env`` exports is the whole
        verify posture. opencode's permission is tool-level, and with write,
        edit, and bash denied it drops those tools from the model's surface,
        so the verifier holds nothing that can touch the tree — bash
        included, the one tool a permission table cannot otherwise contain.
        An outer read-only root would add nothing the denial does not
        already guarantee, and would make opencode's own state directories
        read-only, the failure Codex documented; grind adds none on top.
        """

        return argv

    def preflight_readonly(self, repo: Path, *, timeout: float = 60.0) -> None:
        """Refuse a verify launch whose agent-scope denial has nowhere to land.

        No command is probed. The Claude preflight exists because its
        verifier runs commands through a wrapper that can turn out unable to
        execute anything; an opencode verifier runs no commands at all — bash
        is among the denied tools — and no Ortus-owned wrapper sits in its
        path, so that failure cannot arise here. What can is an operator
        ``OPENCODE_CONFIG_CONTENT_ENV`` that is not a JSON object: the denial
        ``launch_env`` exports is merged over that document rather than
        replacing it, so the ``ReadOnlyExecutionBlocked`` the launch would
        raise is raised here instead, naming the variable, before a worker
        is dispatched.
        """

        read_opencode_config_content(self._operator_env())


def wrap_grok_prompt(task: str, *, q1: str = GROK_GOAL_MODE) -> str:
    """Wrap a logical worker task for ``grok -p`` given the Q1 finding.

    EXPANDS (the recorded finding) uses the same ``/goal`` wrap as Claude.
    VERBATIM must never be handed a literal ``/goal`` string: the host would
    forward it to the model instead of driving Goal mode.
    """
    if q1 == "EXPANDS":
        return f"/goal {task}"
    if q1 == "VERBATIM":
        return (
            task
            + "\n\nGrok lifecycle note: session-close per AGENTS.md. If this "
            "surface cannot `git commit` or `bd close` non-interactively, "
            "that is PLAN-GAP — do not invent a substitute."
        )
    raise BackendError(
        f"PLAN-GAP: grok-backend-q1 must be EXPANDS or VERBATIM, got {q1!r}"
    )


def resolve_backend(
    requested: str | None = None,
    *,
    repo: Path | None = None,
    home: Path | None = None,
) -> Backend:
    """Resolve flag > environment > project/user config > Claude default."""
    configured = load_config(repo=repo, home=home).get("backend", "claude")
    name = requested or os.environ.get("ORTUS_BACKEND") or configured
    if name == "all":
        raise BackendError(INIT_ONLY_BACKEND_MESSAGE)
    if name not in BACKENDS:
        raise BackendError(
            f"unknown backend {name!r}; expected one of: {', '.join(BACKENDS)}"
        )
    return cast(Backend, name)


def make_runner(
    backend: Backend, *, repo: Path | None = None
) -> ClaudeRunner | GrokRunner | OpenCodeRunner | AgyRunner:
    """Construct the runner for ``backend``.

    ``repo`` matters only to ``local`` and ``opencode``, whose served model
    comes from the ``[local]`` table of that repository's layered config; the
    other backends ignore it. A missing or malformed table surfaces as
    ``BackendError`` with the config error's own text, so every existing
    ``except BackendError`` site reports it unchanged. Those two backends
    also resolve the opencode executable here, once: the runner is handed
    an absolute path, so the worker runs whatever PATH it inherits, and a
    binary that is nowhere is the same ``BackendError`` naming the fix
    rather than a ``FileNotFoundError`` at spawn time.
    """
    if backend == "codex":
        return CodexRunner()
    if backend == "grok":
        return GrokRunner()
    if backend == "agy":
        return AgyRunner()
    if backend in LOCAL_TABLE_BACKENDS:
        try:
            local = load_local_config(load_config(repo=repo))
        except ProfileError as exc:
            raise BackendError(str(exc)) from exc
        try:
            binary = resolve_opencode_binary()
        except OpenCodeBinaryError as exc:
            raise BackendError(f"{exc}; {exc.remediation}") from exc
        return OpenCodeRunner(local, opencode_binary=str(binary))
    return ClaudeRunner()


def compose_worker_prompt(backend: Backend, task: str) -> str:
    """Wrap a logical worker task for the selected execution surface.

    ``opencode``, and ``local`` as its older name, has no slash commands at
    all and needs none: the objective is the prompt, and its own turn loop
    runs to completion. Codex takes the plain prompt because a literal
    ``/goal`` would reach the model verbatim.
    """
    if backend in ("claude", "agy"):
        return f"/goal {task}"
    if backend == "grok":
        return wrap_grok_prompt(task)
    if backend in LOCAL_TABLE_BACKENDS:
        return (
            task
            + "\n\nopencode lifecycle note: session-close per AGENTS.md. If "
            "`git commit` or `bd close` cannot run non-interactively, that is "
            "PLAN-GAP — do not invent a substitute."
        )
    return (
        task
        + "\n\nCodex sandbox note: a write session runs with Codex's sandbox "
        "bypassed, so session-close commits and pushes, and the nested "
        "processes an acceptance check spawns, all run normally. "
        "Session-close per AGENTS.md. If `git commit` or "
        "`bd close` cannot run non-interactively, that is PLAN-GAP — do not "
        "invent a substitute."
    )
