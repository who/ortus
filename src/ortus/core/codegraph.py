"""Typed CodeGraph policy, probing, transcript normalization, and reporting.

CodeGraph is optional in ``auto`` mode, explicit in ``off`` mode, and a hard
prerequisite in ``required`` mode.  The parent process proves host capability
with a three-step health check (strict status, a wildcard symbol query, and an
MCP ``codegraph_node`` lookup of that symbol) and observes each agent phase's
JSONL for a live, non-empty ``tool_result``.
"""

from __future__ import annotations

import json
import os
import re
import select
import shutil
import signal
import subprocess
import time
from dataclasses import asdict, dataclass, field
from enum import Enum
from pathlib import Path
from typing import Any, Callable, Iterable

from ortus.core import output
from ortus.core.agy_backend import AGY_MCP_CONFIG_FILE, AGY_MCP_SERVER
from ortus.core.init_render import read_agy_mcp_config, read_opencode_config
from ortus.core.local_backend import LOCAL_TABLE_BACKENDS, OPENCODE_CONFIG_FILE

MCP_RPC_TIMEOUT = 20.0
#: The health-check steps, as a failure names them.
HEALTH_SYNC = "sync"
HEALTH_STATUS = "status"
HEALTH_QUERY = "query"
HEALTH_NODE = "node"
#: The warning a healthy index with nothing to look up passes with.
HEALTH_NO_SYMBOLS = "CodeGraph healthy, no symbols to look up"
#: Reply text CodeGraph returns when a lookup found nothing. Matched at the
#: start of a text leaf, so source that merely quotes the phrase is not a miss.
_MISS_TEXT = re.compile(
    r"^\s*(?:no relevant code found\b|symbol \".*\" not found in the codebase)",
    re.IGNORECASE | re.DOTALL,
)
#: Bound on one `codegraph sync` before a worker launches. Incremental syncs
#: finish in well under a second; this is a hang guard, kept far below the
#: grind worker timeout so a wedged sync cannot eat a window.
SYNC_TIMEOUT = 30.0

SCHEMA_VERSION = 1
MAX_EVENTS = 50
MAX_LABEL = 120
MAX_SYMBOLS = 20
#: agy's per-conversation step store; `AGY_BRAIN_ROOT` overrides it for tests.
AGY_DEFAULT_BRAIN_ROOT = "~/.gemini/antigravity-cli/brain"
AGY_BRAIN_ROOT: Path | None = None
#: Bytes read from one saved agy tool result, enough to tell a hit from a miss.
MAX_AGY_SAVED_OUTPUT = 64 * 1024


class _UnknownResult:
    """A tool call that succeeded but whose result Ortus could not see."""

    def __repr__(self) -> str:
        return "UNKNOWN_RESULT"


UNKNOWN_RESULT: Any = _UnknownResult()

#: Retired multi-phase wording. Grind's one-issue worker session-closes; a
#: prompt that still carries this sentence is a contract defect, not a
#: handoff to a later verification phase the loop never schedules.
LEAVE_OPEN_FOR_VERIFICATION = "leave candidate edits for verification"


class CodeGraphMode(str, Enum):
    OFF = "off"
    AUTO = "auto"
    REQUIRED = "required"


class CodeGraphPhase(str, Enum):
    PLANNING = "planning"
    IMPLEMENTATION = "implementation"
    VERIFICATION = "verification"


class CodeGraphUnavailable(RuntimeError):
    """Required-mode prerequisites or capability handshake were absent."""


class CodeGraphRpcError(RuntimeError):
    """stdio JSON-RPC to the CodeGraph MCP server failed."""


@dataclass(frozen=True)
class CodeGraphCapability:
    """Credential-free child registration shared by probe and runner."""

    command: str
    args: tuple[str, ...] = ("serve", "--mcp")
    tools: tuple[str, ...] = (
        "codegraph_explore",
        "codegraph_node",
        "codegraph_search",
        "codegraph_callers",
        "codegraph_callees",
        "codegraph_impact",
    )


@dataclass(frozen=True)
class CodeGraphProbe:
    mode: CodeGraphMode
    index_present: bool
    cli_present: bool
    available: bool
    reason: str | None = None
    capability: CodeGraphCapability | None = None


SYNC_SKIPPED = "skipped"
SYNC_FRESH = "fresh"
SYNC_FAILED = "sync-failed"
SYNC_TIMED_OUT = "sync-timeout"

_ANSI = re.compile(r"\x1b\[[0-9;?]*[A-Za-z]")
_SYNC_DECORATION = "\u2502\u250c\u2514\u25cf\u25c7\u25c6\u25b2\u25a0 \t-"
_FILES_CHANGED = re.compile(
    r"\b(\d+)\s+(?:changed\s+|modified\s+|updated\s+)?files?\b", re.IGNORECASE
)


@dataclass(frozen=True)
class CodeGraphSync:
    """What one `codegraph sync` before a launch did, or why it did not run."""

    freshness: str
    duration_ms: int | None = None
    files_changed: int | None = None
    detail: str | None = None

    @property
    def skipped(self) -> bool:
        return self.freshness == SYNC_SKIPPED

    @property
    def failed(self) -> bool:
        return self.freshness in (SYNC_FAILED, SYNC_TIMED_OUT)

    def log_line(self) -> str:
        files = "unknown" if self.files_changed is None else str(self.files_changed)
        duration = "n/a" if self.duration_ms is None else f"{self.duration_ms}ms"
        line = f"CodeGraph sync: {self.freshness}, files_changed={files}, {duration}"
        return f"{line} ({self.detail})" if self.detail else line


def _sync_lines(text: str) -> list[str]:
    """The CLI's styled progress UI reduced to its plain message lines."""
    lines = []
    for raw in _ANSI.sub("", text or "").splitlines():
        line = raw.strip().strip(_SYNC_DECORATION).strip()
        if line:
            lines.append(line)
    return lines


def _files_changed(stdout: str) -> int | None:
    """The changed-file count `codegraph sync` reported, or None when unstated."""
    for line in _sync_lines(stdout):
        if "up to date" in line.lower():
            return 0
        match = _FILES_CHANGED.search(line)
        if match:
            return int(match.group(1))
    return None


def _kill_group(proc: subprocess.Popen[str]) -> None:
    try:
        os.killpg(proc.pid, signal.SIGKILL)
    except (ProcessLookupError, PermissionError):
        proc.kill()


@dataclass(frozen=True)
class CodeGraphHealth:
    """Outcome of the status, query, and node health check.

    ``failed_step`` names the step that failed (sync, status, query, or
    node); a pass may still carry a ``warning``, as for an index with no
    symbols to look up.
    """

    ok: bool
    failed_step: str | None = None
    detail: str | None = None
    warning: str | None = None
    symbol: str | None = None
    file: str | None = None

    def describe(self) -> str:
        if not self.ok:
            return f"health check failed at step {self.failed_step}: {self.detail}"
        if self.warning:
            return f"health check passed with a warning: {self.warning}"
        return f"health check passed ({self.symbol} found in {self.file})"


@dataclass(frozen=True)
class CodeGraphEvent:
    phase: str
    tool: str
    query: str
    success: bool
    hit: bool | None
    duration_ms: int | None = None
    fallback_reason: str | None = None
    truncated: bool = False


@dataclass
class CodeGraphSummary:
    phase: str
    probe: CodeGraphProbe
    events: list[CodeGraphEvent] = field(default_factory=list)
    freshness: str = "not-refreshed"
    sync_duration_ms: int | None = None
    fallbacks: list[str] = field(default_factory=list)
    symbols: list[str] = field(default_factory=list)
    impacted_callers: list[str] = field(default_factory=list)
    out_of_scope_callers: list[str] = field(default_factory=list)
    unresolved_references: list[str] = field(default_factory=list)
    #: The window's Claude init event listed a connected codegraph MCP server.
    init_connected: bool = False

    @property
    def capability_observed(self) -> bool:
        return self.init_connected or any(event.success for event in self.events)

    @property
    def handshake_observed(self) -> bool:
        """A CodeGraph call succeeded and returned something: the handshake.

        A successful call whose result could not be seen (`hit` is None, as
        when agy saved the result outside its stream) is not a known miss, so
        it satisfies the handshake; only known misses leave it unmet. A Claude
        init event reporting the codegraph server connected also satisfies it,
        but only when the window made no CodeGraph call at all: once calls
        exist, their results decide.
        """
        if not self.events:
            return self.init_connected
        return any(event.success and event.hit is not False for event in self.events)

    def report(self) -> str:
        tools = sorted({event.tool for event in self.events})
        misses = sum(event.hit is False for event in self.events)
        failures = sum(not event.success for event in self.events)
        engaged = self.probe.available and self.capability_observed
        return (
            f"**CodeGraph engagement v{SCHEMA_VERSION}**\n"
            f"- phase: {self.phase}\n"
            f"- mode: {self.probe.mode.value}\n"
            f"- availability: {'engaged' if engaged else 'unavailable'}"
            f" (index={str(self.probe.index_present).lower()}, "
            f"cli={str(self.probe.cli_present).lower()}, "
            f"child_handshake={str(self.capability_observed).lower()})\n"
            f"- freshness: {self.freshness}; sync_duration_ms: "
            f"{self.sync_duration_ms if self.sync_duration_ms is not None else 'n/a'}\n"
            f"- tools: {', '.join(tools) if tools else 'none'}; "
            f"queries: {len(self.events)}; failures: {failures}; misses: {misses}\n"
            f"- symbols_reviewed: {_bounded_join(self.symbols)}\n"
            f"- impacted_callers: {_bounded_join(self.impacted_callers)}\n"
            f"- out_of_scope_callers: {_bounded_join(self.out_of_scope_callers)}\n"
            f"- unresolved_references: {_bounded_join(self.unresolved_references)}\n"
            f"- fallbacks: {_bounded_join(self.fallbacks)}\n"
            f"- caps: events={MAX_EVENTS}, symbols={MAX_SYMBOLS}, label_chars={MAX_LABEL}"
        )


def _codegraph_binary() -> str | None:
    """Resolve the codegraph CLI; the seam tests patch instead of shutil."""
    return shutil.which("codegraph")


def _bounded_join(values: Iterable[str]) -> str:
    bounded = [str(value)[:MAX_LABEL] for value in list(values)[:MAX_SYMBOLS]]
    return ", ".join(bounded) if bounded else "none"


def opencode_mcp_registration_gap(repo: Path) -> str | None:
    """Why project ``opencode.json`` gives a worker no CodeGraph server, or None.

    opencode runs MCP servers itself from the ``mcp`` table of its project
    configuration and presents each tool as a flat function, so that table
    is the whole registration: nothing is injected per child as for codex,
    and no user scope stands in for it. A missing file, an unreadable one,
    a missing entry, and ``enabled: false`` each read as unregistered with
    their own reason, never as an exception — the probe reports them.
    """
    try:
        data = read_opencode_config(repo)
    except ValueError as exc:
        return str(exc)
    servers = (data or {}).get("mcp")
    entry = servers.get("codegraph") if isinstance(servers, dict) else None
    if not isinstance(entry, dict):
        return f"{OPENCODE_CONFIG_FILE} does not register a codegraph MCP server"
    if entry.get("enabled", True) is False:
        return (
            f"{OPENCODE_CONFIG_FILE} registers the codegraph MCP server "
            "with enabled: false"
        )
    return None


def agy_mcp_registration_gap(repo: Path) -> str | None:
    """Why project ``.agents/mcp_config.json`` gives agy no CodeGraph server, or None.

    agy launches the stdio servers of its workspace ``mcpServers`` map itself
    and exposes them through one ``call_mcp_tool`` step, so that entry is the
    whole project registration. The operator's global agy file is neither
    read nor counted: availability must not depend on one machine's home
    directory. A missing file, an unreadable one, a missing entry, and
    ``disabled: true`` each read as unregistered with their own reason.
    """
    try:
        data = read_agy_mcp_config(repo)
    except ValueError as exc:
        return str(exc)
    servers = (data or {}).get("mcpServers")
    entry = servers.get(AGY_MCP_SERVER) if isinstance(servers, dict) else None
    if not isinstance(entry, dict):
        return f"{AGY_MCP_CONFIG_FILE} does not register a codegraph MCP server"
    if entry.get("disabled") is True:
        return (
            f"{AGY_MCP_CONFIG_FILE} registers the codegraph MCP server "
            "with disabled: true"
        )
    return None


class CodeGraphAdapter:
    """Outer-process adapter; replaceable with a fake in command tests."""

    def probe(
        self, repo: Path, mode: CodeGraphMode, *, backend: str = "claude"
    ) -> CodeGraphProbe:
        if mode is CodeGraphMode.OFF:
            return CodeGraphProbe(mode, False, False, False, "disabled by policy")
        index = (repo / ".codegraph").is_dir()
        cli_path = _codegraph_binary()
        cli = cli_path is not None
        registration: str | None = None
        if backend == "codex":
            # Codex receives the exact registration represented by
            # ``capability`` on every fresh process, avoiding reliance on
            # project trust or mutable user configuration.
            capability = (
                CodeGraphCapability(cli_path)
                if index and cli_path is not None
                else None
            )
            available = index and cli and capability is not None
        elif backend in LOCAL_TABLE_BACKENDS:
            # File-backed project registration that only opencode acts on
            # (``local`` is opencode under its older name): it runs the
            # server from the `mcp` table of `opencode.json` and
            # presents each tool as a flat function. A worker launched
            # without that entry holds no CodeGraph tool and could only fail
            # its handshake after a claim was burned, so the entry is part
            # of availability here, before any claim. No `-c` overrides.
            capability = None
            registration = opencode_mcp_registration_gap(repo)
            available = index and cli and registration is None
        elif backend == "agy":
            # File-backed project registration in `.agents/mcp_config.json`,
            # checked before any claim as for opencode: a worker launched
            # without the entry holds no CodeGraph tool and could only fail
            # its handshake after the claim was spent.
            capability = None
            registration = agy_mcp_registration_gap(repo)
            available = index and cli and registration is None
        elif backend == "grok":
            # File-backed project registration in `.grok/config.toml`; the
            # runner grows no `-c` overrides.
            capability = None
            available = index and cli
        else:
            # Claude owns its MCP registration in `.mcp.json` / `~/.claude.json`.
            capability = None
            available = index and cli
        missing = []
        if not index:
            missing.append("project index .codegraph/ is missing")
        if not cli:
            missing.append("codegraph CLI is not on PATH")
        if registration is not None:
            missing.append(registration)
        probe = CodeGraphProbe(
            mode, index, cli, available, "; ".join(missing) or None, capability
        )
        if not available:
            if mode is CodeGraphMode.REQUIRED:
                raise CodeGraphUnavailable(
                    f"CodeGraph required but unavailable: {probe.reason}. "
                    "Run `codegraph init`/`codegraph sync`, install the CLI, and configure "
                    "the agent's CodeGraph MCP server."
                )
            return probe
        health = self.health_check(repo, mode, command=cli_path)
        if not health.ok:
            reason = f"CodeGraph {health.describe()}"
            if mode is CodeGraphMode.REQUIRED:
                raise CodeGraphUnavailable(
                    f"CodeGraph required but its {health.describe()}. "
                    "Run `codegraph init`/`codegraph sync`, install the CLI, and configure "
                    "the agent's CodeGraph MCP server."
                )
            return CodeGraphProbe(mode, index, cli, False, reason, None)
        if health.warning:
            output.warn(health.warning)
        return probe

    def health_check(
        self,
        repo: Path,
        mode: CodeGraphMode,
        *,
        command: str | None = None,
        timeout: float = MCP_RPC_TIMEOUT,
    ) -> CodeGraphHealth:
        """Prove the index and the MCP server work, with no per-language knowledge.

        Refreshes the index first so a stale one is updated rather than failed,
        then: `codegraph status --strict --json` must exit 0; `codegraph query
        "" --limit 1 --json` picks any symbol; and the `codegraph_node` MCP tool
        must find that symbol in its file. An index with no symbols passes
        after the status step with a warning. A failed sync fails the check
        under `required`; under `auto` the check goes on against the index on
        disk and the pass carries the sync failure as a warning.
        """
        if mode is CodeGraphMode.OFF:
            return CodeGraphHealth(False, HEALTH_STATUS, "disabled by policy")
        if not (repo / ".codegraph").is_dir():
            return CodeGraphHealth(
                False, HEALTH_STATUS, "project index .codegraph/ is missing"
            )
        cli = command or _codegraph_binary() or "codegraph"
        warnings: list[str] = []
        sync = self.refresh(repo, CodeGraphProbe(mode, True, True, True))
        if sync.failed:
            if mode is CodeGraphMode.REQUIRED:
                return CodeGraphHealth(False, HEALTH_SYNC, sync.detail)
            warnings.append(f"CodeGraph {sync.detail}; checked the index on disk")

        status = _run_cli([cli, "status", "--strict", "--json"], repo, timeout)
        if isinstance(status, str):
            return CodeGraphHealth(False, HEALTH_STATUS, status)
        if status.returncode != 0:
            return CodeGraphHealth(
                False,
                HEALTH_STATUS,
                _exit_detail("codegraph status --strict", status)
                + " (the index is unfinished, stale, or missing a language)",
            )

        query = _run_cli([cli, "query", "", "--limit", "1", "--json"], repo, timeout)
        if isinstance(query, str):
            return CodeGraphHealth(False, HEALTH_QUERY, query)
        if query.returncode != 0:
            return CodeGraphHealth(
                False, HEALTH_QUERY, _exit_detail('codegraph query ""', query)
            )
        try:
            results = _leading_json_array(query.stdout)
        except ValueError as exc:
            return CodeGraphHealth(False, HEALTH_QUERY, str(exc))
        if not results:
            warnings.insert(0, HEALTH_NO_SYMBOLS)
            return CodeGraphHealth(True, warning="; ".join(warnings))
        name, path = _symbol_location(results[0])
        if name is None or path is None:
            return CodeGraphHealth(
                False,
                HEALTH_QUERY,
                '`codegraph query ""` returned a result with no node name and file',
            )

        try:
            reply = self.mcp_tools_call(
                repo,
                name,
                command=cli,
                tool="codegraph_node",
                arguments={"symbol": name, "file": path},
                timeout=timeout,
            )
        except CodeGraphRpcError as exc:
            return CodeGraphHealth(False, HEALTH_NODE, f"MCP tools/call failed: {exc}")
        if reply.get("isError") or not _hit(reply) or not _mentions(reply, name):
            return CodeGraphHealth(
                False,
                HEALTH_NODE,
                f"`codegraph_node` did not return {name[:MAX_LABEL]!r} from {path}",
                symbol=name,
                file=path,
            )
        return CodeGraphHealth(
            True, warning="; ".join(warnings) or None, symbol=name, file=path
        )

    def mcp_tools_call(
        self,
        repo: Path,
        query: str,
        *,
        command: str = "codegraph",
        args: tuple[str, ...] = ("serve", "--mcp"),
        timeout: float = MCP_RPC_TIMEOUT,
        tool: str = "codegraph_explore",
        arguments: dict[str, Any] | None = None,
    ) -> dict[str, Any]:
        """One bounded CodeGraph tool call over CodeGraph's stdio MCP.

        A ``codegraph_explore`` of ``query`` by default; ``tool`` and
        ``arguments`` name any other tool, such as ``codegraph_node`` with a
        symbol and its file. Drives the existing JSON-RPC 2.0 newline-delimited
        dialect. A third-party MCP client is not required and is not used.
        """

        if arguments is None:
            arguments = {"query": query[:MAX_LABEL], "maxFiles": 1}

        argv = [command, *args]
        if "serve" in args:
            if "--path" not in argv and "-p" not in argv:
                argv.extend(["--path", str(repo)])
            if "--no-watch" not in argv:
                argv.append("--no-watch")
        try:
            proc = subprocess.Popen(
                argv,
                stdin=subprocess.PIPE,
                stdout=subprocess.PIPE,
                stderr=subprocess.PIPE,
                cwd=str(repo) if repo.is_dir() else None,
                bufsize=0,
            )
        except OSError as exc:
            raise CodeGraphRpcError(f"could not launch CodeGraph MCP: {exc}") from exc
        try:
            _rpc_send(
                proc,
                {
                    "jsonrpc": "2.0",
                    "id": 1,
                    "method": "initialize",
                    "params": {
                        "protocolVersion": "2024-11-05",
                        "capabilities": {},
                        "clientInfo": {"name": "ortus", "version": "0"},
                    },
                },
            )
            init = _rpc_recv(proc, expected_id=1, timeout=timeout)
            if init.get("error"):
                raise CodeGraphRpcError(f"initialize failed: {init['error']}")
            _rpc_send(proc, {"jsonrpc": "2.0", "method": "notifications/initialized"})
            _rpc_send(
                proc,
                {
                    "jsonrpc": "2.0",
                    "id": 2,
                    "method": "tools/call",
                    "params": {"name": tool, "arguments": arguments},
                },
            )
            reply = _rpc_recv(proc, expected_id=2, timeout=timeout)
            if reply.get("error"):
                raise CodeGraphRpcError(f"tools/call failed: {reply['error']}")
            result = reply.get("result")
            if not isinstance(result, dict):
                raise CodeGraphRpcError("tools/call returned no result object")
            return result
        finally:
            if proc.stdin is not None:
                try:
                    proc.stdin.close()
                except OSError:
                    pass
            proc.kill()
            try:
                proc.wait(timeout=2)
            except subprocess.TimeoutExpired:
                proc.wait(timeout=1)

    def refresh(
        self, repo: Path, probe: CodeGraphProbe, *, timeout: float = SYNC_TIMEOUT
    ) -> CodeGraphSync:
        """Run one bounded `codegraph sync` so the next worker reads a current index.

        Skipped under `off` and when `.codegraph/` is absent: creating an index
        is `ortus init`'s job. A probe that degraded on MCP still syncs when the
        index exists, since its CLI search can read the refreshed index. Success
        is the exit status alone; the CLI writes styled progress either way.
        """
        if probe.mode is CodeGraphMode.OFF:
            return CodeGraphSync(SYNC_SKIPPED, detail="disabled by policy")
        if not (repo / ".codegraph").is_dir():
            return CodeGraphSync(
                SYNC_SKIPPED, detail="project index .codegraph/ is missing"
            )
        started = time.monotonic()

        def elapsed() -> int:
            return int((time.monotonic() - started) * 1000)

        try:
            proc = subprocess.Popen(
                [_codegraph_binary() or "codegraph", "sync"],
                cwd=repo,
                stdin=subprocess.DEVNULL,
                stdout=subprocess.PIPE,
                stderr=subprocess.PIPE,
                text=True,
                start_new_session=True,
            )
        except OSError as exc:
            return CodeGraphSync(
                SYNC_FAILED, elapsed(), detail=f"`codegraph sync` could not start: {exc}"
            )
        try:
            stdout, stderr = proc.communicate(timeout=timeout)
        except subprocess.TimeoutExpired:
            _kill_group(proc)
            try:
                proc.communicate(timeout=2)
            except subprocess.TimeoutExpired:
                pass
            return CodeGraphSync(
                SYNC_TIMED_OUT,
                elapsed(),
                detail=f"`codegraph sync` timed out after {timeout:g}s",
            )
        duration = elapsed()
        if proc.returncode != 0:
            said = (_sync_lines(stderr) or _sync_lines(stdout) or [""])[-1][:MAX_LABEL]
            detail = f"`codegraph sync` exited {proc.returncode}"
            return CodeGraphSync(
                SYNC_FAILED, duration, detail=f"{detail}: {said}" if said else detail
            )
        return CodeGraphSync(SYNC_FRESH, duration, _files_changed(stdout))


def sync_before_launch(
    adapter: CodeGraphAdapter,
    repo: Path,
    probe: CodeGraphProbe,
    *,
    log: Callable[[str], None] | None = None,
) -> CodeGraphSync:
    """Refresh the index right before a CodeGraph-using worker starts.

    One policy for every verb that launches such a worker: a skip is silent,
    a sync is logged, a failure warns under `auto`, and under `required` it
    raises `CodeGraphUnavailable` so the caller launches nothing.
    """
    result = adapter.refresh(repo, probe)
    if result.skipped:
        return result
    if log is not None:
        log(result.log_line())
    if result.failed:
        if probe.mode is CodeGraphMode.REQUIRED:
            raise CodeGraphUnavailable(
                f"CodeGraph required but {result.detail}, so the worker was not "
                "launched. Run `codegraph sync` in the repository to see the error."
            )
        output.warn(f"CodeGraph {result.detail}; the worker reads the index on disk")
    return result


def phase_contract(
    phase: CodeGraphPhase, probe: CodeGraphProbe, *, private_handoff: bool = False
) -> str:
    """Schema-backed instructions injected into every active agent phase."""
    if probe.mode is CodeGraphMode.OFF:
        return (
            "\n\n## CodeGraph phase contract\nCodeGraph policy is off. Do not call any "
            "CodeGraph tool; use repository Read/grep facilities."
        )
    policy = "required" if probe.mode is CodeGraphMode.REQUIRED else "auto"
    fallback = (
        "Failure or missing MCP capability is fatal; stop before repository work."
        if probe.mode is CodeGraphMode.REQUIRED
        else "If MCP is unavailable or a query fails, use grep/Read and state the fallback reason."
    )
    duties = {
        CodeGraphPhase.PLANNING: (
            "Orient to the repository; validate every file and symbol reference; trace "
            "dependencies and callers. Put concrete files, symbols, dependencies, callers, "
            "and unresolved references in each implementation-ready task issue."
        ),
        CodeGraphPhase.IMPLEMENTATION: (
            "Confirm the work spec against repository reality and run an impact query "
            "before editing."
            + ("" if private_handoff else " Session-close is still this worker's job.")
        ),
        CodeGraphPhase.VERIFICATION: (
            "Independently query changed symbols, callers, callees, and impact radius. Compare "
            "the actual blast radius with the work spec and diff, report out-of-scope callers, "
            "then add the verification comment and close only if all criteria pass."
        ),
    }[phase]
    return (
        f"\n\n## CodeGraph phase contract v{SCHEMA_VERSION}\n"
        f"Phase: {phase.value}; policy: {policy}; outer index+CLI probe: "
        f"{'available' if probe.available else 'unavailable'}. "
        "After reading the work spec, the handshake is one codegraph_node lookup of a "
        "symbol or file it names, not prose; only a non-empty result counts. "
        f"{fallback} {duties} Keep each query label under {MAX_LABEL} characters and never "
        "copy full source payloads into progress or bd comments."
    )


def parse_transcript(
    path: Path,
    *,
    phase: CodeGraphPhase,
    probe: CodeGraphProbe,
    start_offset: int = 0,
    agy_brain_root: Path | None = None,
) -> CodeGraphSummary:
    """Normalize Claude/Codex/Grok/opencode/agy JSONL CodeGraph calls without retaining payloads.

    `agy_brain_root` is where agy saves MCP results its stream omits; it
    defaults to `agy_brain_root()` and is injected by tests.
    """
    summary = CodeGraphSummary(phase.value, probe)
    if probe.mode is CodeGraphMode.OFF:
        summary.fallbacks.append("disabled by policy")
        return summary
    if not probe.available:
        summary.fallbacks.append(probe.reason or "outer prerequisites unavailable")
        return summary
    if not path.exists():
        summary.fallbacks.append("agent transcript missing")
        return summary
    pending: dict[str, tuple[str, str, bool]] = {}
    with path.open("rb") as fh:
        fh.seek(start_offset)
        for raw in fh:
            try:
                obj = json.loads(raw)
            except (UnicodeDecodeError, json.JSONDecodeError):
                continue
            if _claude_init_connected(obj):
                summary.init_connected = True
            for tool_id, name, arguments, result, error in _tool_records(
                obj, agy_brain_root
            ):
                if tool_id in pending and not name:
                    name, prior_query, prior_truncated = pending[tool_id]
                    if arguments is None:
                        query, truncated = prior_query, prior_truncated
                    else:
                        query, truncated = _query_label(arguments)
                else:
                    query, truncated = _query_label(arguments)
                if "codegraph" not in name.lower():
                    continue
                if result is None and error is None:
                    pending[tool_id] = (name, query, truncated)
                    continue
                if tool_id in pending:
                    name, query, truncated = pending.pop(tool_id)
                success = not bool(error)
                if not success or result is UNKNOWN_RESULT:
                    hit = None
                else:
                    hit = _hit(result)
                summary.events.append(
                    CodeGraphEvent(
                        phase.value,
                        name[:MAX_LABEL],
                        query,
                        success,
                        hit,
                        fallback_reason="tool error" if error else None,
                        truncated=truncated,
                    )
                )
                if query != "query" and query not in summary.symbols:
                    summary.symbols.append(query)
                if ("caller" in name.lower() or "impact" in name.lower()) and success:
                    summary.impacted_callers.append(query)
                if not success:
                    summary.fallbacks.append(f"{name[:MAX_LABEL]}: tool error")
                if len(summary.events) >= MAX_EVENTS:
                    break
            if len(summary.events) >= MAX_EVENTS:
                break
    if not summary.events:
        if not summary.init_connected:
            summary.fallbacks.append("agent MCP capability handshake not observed")
    elif not any(event.success for event in summary.events):
        summary.fallbacks.append("agent CodeGraph queries all failed")
    return summary


def _claude_init_connected(obj: object) -> bool:
    """Whether a Claude stream-json init event reports codegraph connected.

    Only a server entry whose name contains "codegraph" and whose status is
    "connected" counts; a listed tool alone, or a server that failed, needs
    auth or is still pending, does not.
    """
    if not isinstance(obj, dict):
        return False
    if obj.get("type") != "system" or obj.get("subtype") != "init":
        return False
    servers = obj.get("mcp_servers")
    if not isinstance(servers, list):
        return False
    for server in servers:
        if not isinstance(server, dict):
            continue
        name = str(server.get("name") or "").lower()
        status = str(server.get("status") or "").lower()
        if "codegraph" in name and status == "connected":
            return True
    return False


def append_normalized(log_path: Path, summary: CodeGraphSummary) -> None:
    """Append bounded lifecycle records to the command transaction journal."""
    records: list[dict[str, Any]] = [
        {
            "type": "ortus.codegraph",
            "schema": SCHEMA_VERSION,
            "kind": "phase_summary",
            "phase": summary.phase,
            "available": summary.probe.available and summary.capability_observed,
            "prerequisites_ready": summary.probe.available,
            "freshness": summary.freshness,
            "query_count": len(summary.events),
            "fallbacks": summary.fallbacks[:5],
        }
    ]
    records.extend(
        {"type": "ortus.codegraph", "schema": SCHEMA_VERSION, "kind": "query", **asdict(e)}
        for e in summary.events
    )
    with log_path.open("a", encoding="utf-8") as fh:
        for record in records:
            fh.write(json.dumps(record, ensure_ascii=False, separators=(",", ":")) + "\n")


def require_handshake(summary: CodeGraphSummary) -> None:
    """Under `required`, demand one successful CodeGraph call with a non-empty result."""
    if summary.probe.mode is not CodeGraphMode.REQUIRED:
        return
    if not summary.capability_observed:
        raise CodeGraphUnavailable(
            f"CodeGraph required but the {summary.phase} agent reported no CodeGraph MCP "
            "tool capability. Configure the MCP server for this backend and retry."
        )
    if not summary.handshake_observed:
        raise CodeGraphUnavailable(
            f"CodeGraph required but every CodeGraph result the {summary.phase} agent "
            "received was empty (for example 'No relevant code found'). The handshake "
            "needs a non-empty lookup of a real file or symbol from the work spec."
        )


def _query_label(arguments: object) -> tuple[str, bool]:
    if isinstance(arguments, dict):
        for key in ("query", "symbol", "name", "path"):
            if key in arguments:
                value = str(arguments[key])
                return value[:MAX_LABEL], len(value) > MAX_LABEL
        value = ",".join(sorted(str(key) for key in arguments)) or "query"
    elif arguments is None:
        value = "query"
    else:
        value = str(arguments)
    return value[:MAX_LABEL], len(value) > MAX_LABEL


def _hit(result: object) -> bool:
    if result is None or result == "" or result == [] or result == {}:
        return False
    if isinstance(result, str):
        try:
            return _hit(json.loads(result))
        except (json.JSONDecodeError, ValueError):
            pass
    if any(_MISS_TEXT.match(text) for text in _text_leaves(result)):
        return False
    text = json.dumps(result, ensure_ascii=False).lower()
    return text not in ("[]", "{}", '""') and '"results":[]' not in text.replace(" ", "")


def _text_leaves(value: object) -> Iterable[str]:
    """Every string inside a tool result, decoding JSON-encoded strings once."""
    if isinstance(value, str):
        try:
            decoded = json.loads(value)
        except (json.JSONDecodeError, ValueError):
            yield value
            return
        if isinstance(decoded, (dict, list)):
            yield from _text_leaves(decoded)
        else:
            yield value
    elif isinstance(value, dict):
        for item in value.values():
            yield from _text_leaves(item)
    elif isinstance(value, list):
        for item in value:
            yield from _text_leaves(item)


def _mentions(result: object, name: str) -> bool:
    return any(name in text for text in _text_leaves(result))


def _run_cli(
    argv: list[str], repo: Path, timeout: float
) -> subprocess.CompletedProcess[str] | str:
    """One bounded CodeGraph CLI call, or why it could not finish."""
    shown = " ".join(argv[1:3])
    try:
        return subprocess.run(
            argv,
            cwd=repo,
            stdin=subprocess.DEVNULL,
            capture_output=True,
            text=True,
            timeout=timeout,
        )
    except subprocess.TimeoutExpired:
        return f"`codegraph {shown}` timed out after {timeout:g}s"
    except OSError as exc:
        return f"`codegraph {shown}` could not start: {exc}"


def _exit_detail(label: str, proc: subprocess.CompletedProcess[str]) -> str:
    said = (_sync_lines(proc.stderr) or _sync_lines(proc.stdout) or [""])[-1]
    detail = f"`{label}` exited {proc.returncode}"
    return f"{detail}: {said[:MAX_LABEL]}" if said else detail


def _leading_json_array(stdout: str) -> list[Any]:
    """The JSON array `codegraph query --json` prints, ignoring any trailing note.

    The CLI follows the array with a plain line such as "Results truncated at
    1; pass --limit to widen.", so only the leading value is decoded.
    """
    text = _ANSI.sub("", stdout or "").lstrip()
    start = text.find("[")
    if start == -1:
        raise ValueError('`codegraph query ""` printed no JSON array')
    try:
        value, _ = json.JSONDecoder().raw_decode(text[start:])
    except json.JSONDecodeError as exc:
        raise ValueError(f'`codegraph query ""` printed unparseable JSON: {exc}') from exc
    if not isinstance(value, list):
        raise ValueError('`codegraph query ""` did not print a JSON array')
    return value


def _symbol_location(result: object) -> tuple[str | None, str | None]:
    """The `node.name` and `node.filePath` of one `codegraph query --json` result."""
    if not isinstance(result, dict):
        return None, None
    node = result.get("node")
    node = node if isinstance(node, dict) else result
    name = node.get("name")
    path = node.get("filePath")
    return (
        name if isinstance(name, str) and name else None,
        path if isinstance(path, str) and path else None,
    )


def _tool_records(
    obj: object, agy_brain_root: Path | None = None
) -> Iterable[tuple[str, str, object, object, object]]:
    """Yield id/name/arguments/result/error across the Claude, Codex, Grok, opencode, and agy schemas."""
    if not isinstance(obj, dict):
        return
    if obj.get("event") == "step_update":
        yield from _agy_tool_records(obj.get("step_update"), agy_brain_root)
        return
    kind = obj.get("type")
    if kind == "assistant":
        content = (obj.get("message") or {}).get("content", [])
        for part in content if isinstance(content, list) else []:
            if isinstance(part, dict) and part.get("type") == "tool_use":
                yield str(part.get("id", "")), str(part.get("name", "")), part.get("input"), None, None
    elif kind == "user":
        content = (obj.get("message") or {}).get("content", [])
        for part in content if isinstance(content, list) else []:
            if isinstance(part, dict) and part.get("type") == "tool_result":
                yield str(part.get("tool_use_id", "")), "", None, part.get("content"), part.get("is_error")
    elif kind in ("item.started", "item.completed"):
        item = obj.get("item") or {}
        if isinstance(item, dict) and item.get("type") in ("mcp_tool_call", "tool_call"):
            name = str(item.get("tool", item.get("name", "")))
            server = str(item.get("server", ""))
            full_name = f"{server}.{name}" if server else name
            completed = kind == "item.completed"
            yield (
                str(item.get("id", "")),
                full_name,
                item.get("arguments", item.get("input")),
                item.get("result") if completed else None,
                item.get("error") if completed else None,
            )
    elif kind == "tool_use" and isinstance(obj.get("part"), dict):
        # opencode `run --format json`: one event per tool part. opencode runs
        # its MCP servers itself and names each tool `<server>_<tool>`, so the
        # CodeGraph call arrives flat as `codegraph_codegraph_explore`, and a
        # completed or errored part is the call's result as well as the call.
        part = obj["part"]
        state = part.get("state")
        state = state if isinstance(state, dict) else {}
        status = str(state.get("status") or "")
        result = state.get("output") if status == "completed" else None
        if status == "completed" and result is None:
            result = ""
        error = (state.get("error") or "error") if status == "error" else None
        yield (
            str(part.get("callID", "")),
            str(part.get("tool", "")),
            state.get("input"),
            result,
            error,
        )
    elif kind == "tool_call":
        name, arguments = _grok_tool_name_and_input(obj)
        yield str(obj.get("toolCallId", "")), name, arguments, None, None
    elif kind == "tool_call_update":
        name, _ = _grok_tool_name_and_input(obj)
        raw_out = obj.get("rawOutput")
        if isinstance(raw_out, dict):
            tname = raw_out.get("tool_name")
            server = raw_out.get("server_name")
            if tname:
                name = f"{server}.{tname}" if server else str(tname)
        status = obj.get("status")
        yield (
            str(obj.get("toolCallId", "")),
            name,
            None,
            raw_out if status == "completed" else None,
            raw_out if status in ("failed", "error") else None,
        )


def agy_brain_root() -> Path:
    """Where agy saves each step's full tool result, honoring a test override."""
    if AGY_BRAIN_ROOT is not None:
        return AGY_BRAIN_ROOT
    return Path(os.path.expanduser(AGY_DEFAULT_BRAIN_ROOT))


def _agy_saved_output(step: dict[str, Any], brain_root: Path | None) -> object:
    """The result agy saved for one step, or `UNKNOWN_RESULT` when unreadable.

    agy 1.5.x drops `tool_info.output` from `call_mcp_tool` DONE steps and
    writes the result to
    `<brain>/<conversation_id>/.system_generated/steps/<step_index>/output.txt`.
    The read is bounded so a huge saved result cannot stall parsing.
    """
    conversation = step.get("conversation_id")
    index = step.get("step_index")
    if not conversation or index is None or index == "":
        return UNKNOWN_RESULT
    conversation, index = str(conversation), str(index)
    for part in (conversation, index):
        if part in (".", "..") or "/" in part or "\\" in part:
            return UNKNOWN_RESULT
    root = brain_root if brain_root is not None else agy_brain_root()
    path = root / conversation / ".system_generated" / "steps" / index / "output.txt"
    try:
        with path.open("rb") as fh:
            data = fh.read(MAX_AGY_SAVED_OUTPUT)
    except OSError:
        return UNKNOWN_RESULT
    return data.decode("utf-8", errors="replace")


def _agy_tool_records(
    step: object, brain_root: Path | None = None
) -> Iterable[tuple[str, str, object, object, object]]:
    """One agy `--output-format stream-json` tool step as a tool record.

    agy reports every MCP call as a `call_mcp_tool` step whose parameters
    name the server and tool (`ServerName`, `ToolName`, `Arguments`), first
    `ACTIVE` and then `DONE` with the tool's `output` (or, when the DONE step
    omits it, the result agy saved in its brain directory, `UNKNOWN_RESULT`
    if that is unreadable); an `ERROR` step is the
    failed call. The server and tool are joined as `<server>.<tool>`, so a
    built-in step whose parameters merely mention codegraph (a `read_file`
    of the tool's schema) is never counted as a call.
    """
    if not isinstance(step, dict) or step.get("step_type") != "tool":
        return
    info = step.get("tool_info")
    info = info if isinstance(info, dict) else {}
    params = info.get("parameters")
    params = params if isinstance(params, dict) else {}
    name = str(step.get("tool_name") or info.get("name") or "")
    arguments: object = params
    is_mcp = name == "call_mcp_tool"
    if is_mcp:
        server = str(params.get("ServerName") or "")
        tool = str(params.get("ToolName") or "")
        name = f"{server}.{tool}" if server else tool
        arguments = params.get("Arguments")
    state = step.get("state")
    output = info.get("output")
    if state == "DONE":
        if output is not None:
            result: object = output
        elif is_mcp:
            result = _agy_saved_output(step, brain_root)
        else:
            result = ""
    else:
        result = None
    error = (output or "error") if state == "ERROR" else None
    tool_id = f"{step.get('conversation_id', '')}:{step.get('step_index', '')}"
    yield tool_id, name, arguments, result, error


def _grok_tool_name_and_input(obj: dict[str, Any]) -> tuple[str, object]:
    """Grok headless `tool_call` name, unwrapping the `use_tool` MCP meta-tool."""
    name = str(obj.get("toolName") or obj.get("title") or "")
    arguments = obj.get("rawInput")
    if isinstance(arguments, dict):
        nested = arguments.get("tool_name")
        if isinstance(nested, str) and nested:
            name = nested
            arguments = arguments.get("tool_input", arguments)
    return name, arguments


def _rpc_send(proc: subprocess.Popen[bytes], payload: dict[str, Any]) -> None:
    if proc.stdin is None:
        raise CodeGraphRpcError("CodeGraph MCP stdin is closed")
    proc.stdin.write((json.dumps(payload) + "\n").encode())
    proc.stdin.flush()


def _rpc_recv(
    proc: subprocess.Popen[bytes], *, expected_id: int, timeout: float
) -> dict[str, Any]:
    if proc.stdout is None:
        raise CodeGraphRpcError("CodeGraph MCP stdout is closed")
    deadline = time.monotonic() + timeout
    while True:
        remaining = deadline - time.monotonic()
        if remaining <= 0:
            raise CodeGraphRpcError("CodeGraph MCP RPC timed out")
        readable, _, _ = select.select([proc.stdout], [], [], remaining)
        if not readable:
            raise CodeGraphRpcError("CodeGraph MCP RPC timed out")
        line = proc.stdout.readline()
        if not line:
            err = b""
            if proc.stderr is not None:
                err = proc.stderr.read() or b""
            raise CodeGraphRpcError(
                f"CodeGraph MCP closed stdout: {err[:200]!r}"
            )
        try:
            message = json.loads(line)
        except json.JSONDecodeError:
            continue
        if not isinstance(message, dict):
            continue
        if message.get("id") == expected_id:
            return message
