"""Hermetic tests for the live CodeGraph handshake gate.

Host capability is the probe's status, query, and codegraph_node health check.
Implementation handshake is a live, non-empty tool_result observed on the tee
before grind judges bd status. Codex no longer launches a separate handshake agent to scrape a log.
"""

from __future__ import annotations

import json
from pathlib import Path

import pytest
from typer.testing import CliRunner

from ortus.cli import app
from ortus.commands import grind as grind_mod
from ortus.core.agent import CodexRunner
from ortus.core.agy_backend import AGY_MCP_CONFIG_FILE
from ortus.core.codegraph import (
    CodeGraphAdapter,
    CodeGraphHealth,
    CodeGraphMode,
    CodeGraphProbe,
    CodeGraphSync,
    CodeGraphUnavailable,
    require_handshake,
)
from tests.test_grind import (
    _bd_repo,
    _CloseWithoutClaimsRunner,
    _create_ready_issue,
    _fake_sandbox,
    _grind_log,
    _issue,
)

runner = CliRunner()
_GRIND_PY = Path(__file__).resolve().parents[1] / "src" / "ortus" / "commands" / "grind.py"


def _available_probe(mode: object) -> CodeGraphProbe:
    return CodeGraphProbe(mode, True, True, True)


class _AvailableCodeGraph:
    def __init__(self, sync: CodeGraphSync | None = None) -> None:
        self.sync = sync or CodeGraphSync("fresh", 1, 0)
        self.refreshes = 0

    def probe(self, repo: Path, mode: object, *, backend: str = "claude") -> object:
        return _available_probe(mode)

    def refresh(self, repo: Path, probe: object) -> CodeGraphSync:
        self.refreshes += 1
        return self.sync


def _emit_query(log_path: Path, phase: str) -> None:
    """One successful `codegraph_explore` call in the agent's JSONL stream."""
    log_path.parent.mkdir(parents=True, exist_ok=True)
    with log_path.open("a") as fh:
        fh.write(
            json.dumps(
                {
                    "type": "item.completed",
                    "item": {
                        "id": phase,
                        "type": "mcp_tool_call",
                        "server": "codegraph",
                        "tool": "codegraph_explore",
                        "arguments": {"query": f"{phase} orientation"},
                        "result": {"results": [{"symbol": "ok"}]},
                    },
                }
            )
            + "\n"
        )


class _HandshakeThenCloseRunner(_CloseWithoutClaimsRunner):
    def run(self, prompt: str, **kwargs: object) -> int:
        log_path = kwargs.get("log_path")
        if isinstance(log_path, Path):
            _emit_query(log_path, "implementation")
        return super().run(prompt, **kwargs)


class _SpyCodexRunner(_CloseWithoutClaimsRunner):
    def __init__(self, host: Path) -> None:
        super().__init__(host)
        self.handshake_calls = 0

    def run_codegraph_handshake(self, **kwargs: object) -> int:
        self.handshake_calls += 1
        return 0


@pytest.mark.codegraph_default
@pytest.mark.parametrize("verb", ["grind", "plan"])
def test_default_mode_required_aborts_at_the_probe(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, verb: str
) -> None:
    """AC-8: no `--codegraph` flag and no config key means `required`.

    The repo has a bd workspace but no `.codegraph/`, so both verbs must stop
    at the probe with the remediation text rather than launching an agent.
    """
    repo = tmp_path / "unindexed"
    (repo / ".beads").mkdir(parents=True)
    monkeypatch.setattr(Path, "home", classmethod(lambda cls: tmp_path / "fake-home"))
    args = [verb, str(repo)] + (["--dry-run"] if verb == "grind" else [])
    result = runner.invoke(app, args)
    assert result.exit_code == 1, result.stdout + result.stderr
    combined = result.stdout + result.stderr
    compact = "".join(combined.split())
    assert "CodeGraphrequiredbutunavailable" in compact, combined
    assert "codegraphinit" in compact, combined


def _claimable(tmp_path: Path, name: str, title: str) -> tuple[Path, str]:
    """A bd workspace holding one ready issue.

    Standing this up costs a workspace copy and a `bd create`, and on the
    first test to ask for it the session's one `bd init` as well. None of
    that is the behavior under test, and the per-test budget bounds the
    call, so every caller below is a fixture: the arrangement is paid during
    setup and the call is left holding the grind iteration it exists to
    measure. Each test wants its own workspace name and issue title, which
    is why the parameters live here and the fixtures stay parameterless —
    a factory handed to the test would put this cost back inside the call.
    """
    repo = _bd_repo(tmp_path, name)
    return repo, _create_ready_issue(repo, title)


@pytest.fixture
def claimable_repo(tmp_path: Path) -> tuple[Path, str]:
    """The workspace the live-handshake iteration claims from."""
    return _claimable(tmp_path, "live-handshake", "close after handshake")


@pytest.fixture
def silent_repo(tmp_path: Path) -> tuple[Path, str]:
    """The workspace whose worker closes without ever querying CodeGraph."""
    return _claimable(tmp_path, "silent-required", "close silently")


@pytest.fixture
def codex_repo(tmp_path: Path) -> tuple[Path, str]:
    """The workspace the Codex-backend iteration claims from."""
    return _claimable(tmp_path, "no-codex-handshake", "close without extra agent")


@pytest.mark.slow
@pytest.mark.codegraph_default
def test_implementation_tool_result_is_handshake_success_before_bd_status(
    claimable_repo: tuple[Path, str],
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """AC-2: a live CodeGraph tool_result is handshake-success before bd status."""
    repo, issue_id = claimable_repo
    _fake_sandbox(monkeypatch)
    monkeypatch.setattr(Path, "home", classmethod(lambda cls: tmp_path / "fake-home"))
    monkeypatch.setattr(
        grind_mod, "_make_runner", lambda *a, **k: _HandshakeThenCloseRunner(repo)
    )
    monkeypatch.setattr(grind_mod, "_make_codegraph", lambda: _AvailableCodeGraph())
    result = runner.invoke(
        app, ["grind", str(repo), "--tasks", "1", "--idle-sleep", "0"]
    )
    assert result.exit_code == 0, result.stdout + result.stderr
    assert _issue(repo, issue_id)["status"] == "closed"
    log = _grind_log(repo)
    succeeded = log.find("implementation CodeGraph handshake succeeded")
    judged = log.find(f"worker closed {issue_id}")
    assert succeeded != -1, log
    assert judged != -1, log
    assert succeeded < judged


@pytest.mark.slow
@pytest.mark.codegraph_default
def test_silent_required_worker_fails_handshake_even_if_closed(
    silent_repo: tuple[Path, str], tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """AC-3: no CodeGraph tool_result fails required handshake even if closed."""
    repo, issue_id = silent_repo
    _fake_sandbox(monkeypatch)
    monkeypatch.setattr(Path, "home", classmethod(lambda cls: tmp_path / "fake-home"))
    monkeypatch.setattr(
        grind_mod, "_make_runner", lambda *a, **k: _CloseWithoutClaimsRunner(repo)
    )
    monkeypatch.setattr(grind_mod, "_make_codegraph", lambda: _AvailableCodeGraph())
    result = runner.invoke(
        app, ["grind", str(repo), "--tasks", "1", "--idle-sleep", "0"]
    )
    combined = result.stdout + result.stderr
    assert result.exit_code == 1, combined
    assert "no CodeGraph MCP" in combined
    assert _issue(repo, issue_id)["status"] == "closed"
    log = _grind_log(repo)
    assert f"worker closed {issue_id}" not in log


class _CreditsExhaustedRunner:
    """A worker that fails before running any tool, as an out-of-credits Codex turn."""

    extra_env: dict[str, str] = {}

    def run(self, prompt: str, **kwargs: object) -> int:
        log_path = kwargs.get("log_path")
        if isinstance(log_path, Path):
            log_path.parent.mkdir(parents=True, exist_ok=True)
            with log_path.open("a", encoding="utf-8") as fh:
                fh.write(
                    json.dumps(
                        {
                            "type": "turn.failed",
                            "error": {
                                "message": "Your workspace is out of credits "
                                "(insufficient_quota)"
                            },
                        }
                    )
                    + "\n"
                )
        return 1


@pytest.fixture
def credits_repo(tmp_path: Path) -> tuple[Path, str]:
    """The workspace whose worker fails before any tool runs."""
    return _claimable(tmp_path, "credits-exhausted", "fail before any tool")


@pytest.mark.slow
@pytest.mark.codegraph_default
def test_failed_window_is_not_masked_by_codegraph_error(
    credits_repo: tuple[Path, str], tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A failed window reports its own failure, not CodeGraphUnavailable."""
    repo, _ = credits_repo
    _fake_sandbox(monkeypatch)
    monkeypatch.setattr(Path, "home", classmethod(lambda cls: tmp_path / "fake-home"))
    monkeypatch.setattr(
        grind_mod, "_make_runner", lambda *a, **k: _CreditsExhaustedRunner()
    )
    monkeypatch.setattr(grind_mod, "_make_codegraph", lambda: _AvailableCodeGraph())
    result = runner.invoke(
        app, ["grind", str(repo), "--tasks", "1", "--idle-sleep", "0"]
    )
    combined = result.stdout + result.stderr
    assert "no CodeGraph MCP" not in combined
    log = _grind_log(repo)
    assert "handshake check skipped" in log
    assert "worker failure class=provider_api" in log


def test_codex_no_longer_launches_handshake_agent(
    codex_repo: tuple[Path, str], tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """AC-4: Codex does not spawn a separate handshake agent to scrape a log."""
    repo, _ = codex_repo
    spy = _SpyCodexRunner(repo)
    _fake_sandbox(monkeypatch)
    monkeypatch.setattr(Path, "home", classmethod(lambda cls: tmp_path / "fake-home"))
    monkeypatch.setattr(grind_mod, "_make_runner", lambda *a, **k: spy)
    result = runner.invoke(
        app,
        [
            "grind",
            str(repo),
            "--backend",
            "codex",
            "--tasks",
            "1",
            "--idle-sleep",
            "0",
        ],
    )
    assert result.exit_code == 0, result.stdout + result.stderr
    assert spy.handshake_calls == 0
    assert not hasattr(CodexRunner, "run_codegraph_handshake")
    source = _GRIND_PY.read_text(encoding="utf-8")
    assert "_codex_codegraph_handshake" not in source
    assert "run_codegraph_handshake" not in source


def test_require_handshake_runs_before_judged_status() -> None:
    """The live gate sits before f2he.2 reads bd status, not after continue."""
    source = _GRIND_PY.read_text(encoding="utf-8")
    handshake = source.find("require_handshake(implementation_summary)")
    judged = source.find('judged_status = str(judged.get("status") or "open")')
    assert handshake != -1
    assert judged != -1
    assert handshake < judged
    continue_at = source.find("\n                continue\n", judged)
    assert continue_at != -1
    assert "_verification_pass(" not in source[continue_at:]


def test_silent_transcript_still_fails_required_handshake(tmp_path: Path) -> None:
    from ortus.core.codegraph import CodeGraphPhase, parse_transcript

    empty = tmp_path / "silent.jsonl"
    empty.write_text('{"type":"turn.completed"}\n')
    summary = parse_transcript(
        empty,
        phase=CodeGraphPhase.IMPLEMENTATION,
        probe=_available_probe(CodeGraphMode.REQUIRED),
    )
    with pytest.raises(CodeGraphUnavailable, match="capability"):
        require_handshake(summary)


def _indexed_repo_with_cli(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
    """Index and CLI both present, so only the agy registration can refuse."""
    from ortus.core import codegraph as codegraph_mod

    repo = tmp_path / "agy-indexed"
    (repo / ".codegraph").mkdir(parents=True)
    monkeypatch.setattr(codegraph_mod, "_codegraph_binary", lambda: "/usr/bin/codegraph")
    return repo


def _register_agy(repo: Path, entry: dict | None = None) -> None:
    path = repo / AGY_MCP_CONFIG_FILE
    path.parent.mkdir(parents=True, exist_ok=True)
    server = entry if entry is not None else {"command": "codegraph", "args": ["serve", "--mcp"]}
    path.write_text(json.dumps({"mcpServers": {"codegraph": server}}))


class _NoMcpAdapter(CodeGraphAdapter):
    def health_check(self, *args: object, **kwargs: object) -> CodeGraphHealth:
        raise AssertionError("a missing agy registration must refuse before the health check")

    def mcp_tools_call(self, *args: object, **kwargs: object) -> object:
        raise AssertionError("a missing agy registration must refuse before any MCP call")


class _RecordingMcpAdapter(CodeGraphAdapter):
    def __init__(self) -> None:
        self.calls: list[CodeGraphMode] = []

    def health_check(
        self, repo: Path, mode: CodeGraphMode, **kwargs: object
    ) -> CodeGraphHealth:
        self.calls.append(mode)
        return CodeGraphHealth(True, symbol="sym", file="pkg/mod.py")


def test_agy_required_codegraph_passes_with_index_cli_and_registration(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    repo = _indexed_repo_with_cli(tmp_path, monkeypatch)
    _register_agy(repo)
    adapter = _RecordingMcpAdapter()
    probe = adapter.probe(repo, CodeGraphMode.REQUIRED, backend="agy")
    assert probe.available is True
    assert probe.reason is None
    assert probe.capability is None
    # The outer health check still runs for agy.
    assert adapter.calls == [CodeGraphMode.REQUIRED]


def test_agy_required_codegraph_refuses_naming_the_file_when_missing(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    repo = _indexed_repo_with_cli(tmp_path, monkeypatch)
    with pytest.raises(CodeGraphUnavailable) as caught:
        _NoMcpAdapter().probe(repo, CodeGraphMode.REQUIRED, backend="agy")
    assert f"{AGY_MCP_CONFIG_FILE} does not register a codegraph MCP server" in str(
        caught.value
    )


def test_agy_required_codegraph_refuses_a_disabled_entry(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    repo = _indexed_repo_with_cli(tmp_path, monkeypatch)
    _register_agy(repo, {"command": "codegraph", "args": ["serve", "--mcp"], "disabled": True})
    with pytest.raises(CodeGraphUnavailable) as caught:
        _NoMcpAdapter().probe(repo, CodeGraphMode.REQUIRED, backend="agy")
    assert AGY_MCP_CONFIG_FILE in str(caught.value)
    assert "disabled: true" in str(caught.value)


def test_agy_required_codegraph_refuses_a_malformed_file(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    repo = _indexed_repo_with_cli(tmp_path, monkeypatch)
    (repo / ".agents").mkdir()
    (repo / AGY_MCP_CONFIG_FILE).write_text("{not json")
    with pytest.raises(CodeGraphUnavailable) as caught:
        _NoMcpAdapter().probe(repo, CodeGraphMode.REQUIRED, backend="agy")
    assert "mcp_config.json is not valid JSON" in str(caught.value)


def test_agy_auto_codegraph_proceeds_without_codegraph(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    repo = _indexed_repo_with_cli(tmp_path, monkeypatch)
    probe = _NoMcpAdapter().probe(repo, CodeGraphMode.AUTO, backend="agy")
    assert probe.available is False
    assert probe.reason == f"{AGY_MCP_CONFIG_FILE} does not register a codegraph MCP server"
    assert probe.capability is None


def test_agy_off_codegraph_short_circuits_before_the_agy_branch(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    repo = _indexed_repo_with_cli(tmp_path, monkeypatch)
    probe = _NoMcpAdapter().probe(repo, CodeGraphMode.OFF, backend="agy")
    assert probe.reason == "disabled by policy"


def test_agy_required_grind_without_registration_stops_before_any_claim(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    repo = _indexed_repo_with_cli(tmp_path, monkeypatch)
    (repo / ".beads").mkdir()
    monkeypatch.setattr(Path, "home", classmethod(lambda cls: tmp_path / "fake-home"))
    monkeypatch.setattr(grind_mod, "_make_codegraph", lambda: _NoMcpAdapter())
    result = runner.invoke(
        app, ["grind", str(repo), "--backend", "agy", "--codegraph", "required", "--dry-run"]
    )
    assert result.exit_code == 1, result.stdout + result.stderr
    compact = "".join((result.stdout + result.stderr).split())
    assert ".agents/mcp_config.jsondoesnotregisteracodegraphMCPserver" in compact


# --- one `codegraph sync` at the start of each window that launches ---------


class _CountingRunner(_HandshakeThenCloseRunner):
    def __init__(self, host: Path) -> None:
        super().__init__(host)
        self.launches = 0

    def run(self, prompt: str, **kwargs: object) -> int:
        self.launches += 1
        return super().run(prompt, **kwargs)


@pytest.fixture
def two_window_repo(tmp_path: Path) -> tuple[Path, list[str]]:
    repo, first = _claimable(tmp_path, "sync-per-window", "first window")
    return repo, [first, _create_ready_issue(repo, "second window")]


@pytest.mark.slow
def test_grind_refresh_sync_runs_once_per_launching_window(
    two_window_repo: tuple[Path, list[str]],
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """AC-2: each window that launches a worker syncs the index once first."""
    repo, ids = two_window_repo
    adapter = _AvailableCodeGraph(CodeGraphSync("fresh", 7, 2))
    worker = _CountingRunner(repo)
    _fake_sandbox(monkeypatch)
    monkeypatch.setattr(Path, "home", classmethod(lambda cls: tmp_path / "fake-home"))
    monkeypatch.setattr(grind_mod, "_make_runner", lambda *a, **k: worker)
    monkeypatch.setattr(grind_mod, "_make_codegraph", lambda: adapter)
    result = runner.invoke(
        app,
        ["grind", str(repo), "--codegraph", "auto", "--tasks", "2", "--idle-sleep", "0"],
    )
    assert result.exit_code == 0, result.stdout + result.stderr
    assert worker.launches == 2
    assert adapter.refreshes == 2
    log = _grind_log(repo)
    assert log.count("CodeGraph sync: fresh, files_changed=2, 7ms") == 2, log
    assert log.count('"kind":"phase_summary","phase":"implementation"') == 2, log
    assert '"freshness":"not-refreshed"' not in log, log


@pytest.mark.slow
def test_grind_refresh_sync_skipped_when_policy_is_off(
    claimable_repo: tuple[Path, str],
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """AC-2: under `off` no `codegraph sync` runs, even with an index on disk."""
    from ortus.core import codegraph as codegraph_mod

    repo, issue_id = claimable_repo
    (repo / ".codegraph").mkdir(exist_ok=True)
    marker = tmp_path / "sync-ran"
    cli = tmp_path / "bin" / "codegraph"
    cli.parent.mkdir(parents=True)
    cli.write_text(f"#!/bin/sh\ntouch {marker}\n")
    cli.chmod(0o755)
    monkeypatch.setattr(codegraph_mod, "_codegraph_binary", lambda: str(cli))
    _fake_sandbox(monkeypatch)
    monkeypatch.setattr(Path, "home", classmethod(lambda cls: tmp_path / "fake-home"))
    monkeypatch.setattr(
        grind_mod, "_make_runner", lambda *a, **k: _CloseWithoutClaimsRunner(repo)
    )
    result = runner.invoke(
        app,
        ["grind", str(repo), "--codegraph", "off", "--tasks", "1", "--idle-sleep", "0"],
    )
    assert result.exit_code == 0, result.stdout + result.stderr
    assert _issue(repo, issue_id)["status"] == "closed"
    assert not marker.exists()
    assert "CodeGraph sync:" not in _grind_log(repo)


@pytest.mark.slow
@pytest.mark.parametrize(
    "sync",
    [
        CodeGraphSync("sync-failed", 4, detail="`codegraph sync` exited 2: locked"),
        CodeGraphSync("sync-timeout", 30000, detail="`codegraph sync` timed out after 30s"),
    ],
    ids=["failed", "timeout"],
)
def test_grind_auto_refresh_sync_failure_warns_and_still_launches(
    claimable_repo: tuple[Path, str],
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    sync: CodeGraphSync,
) -> None:
    """AC-3: under `auto` a failed or timed-out sync warns; the window runs."""
    repo, issue_id = claimable_repo
    worker = _CountingRunner(repo)
    _fake_sandbox(monkeypatch)
    monkeypatch.setattr(Path, "home", classmethod(lambda cls: tmp_path / "fake-home"))
    monkeypatch.setattr(grind_mod, "_make_runner", lambda *a, **k: worker)
    monkeypatch.setattr(grind_mod, "_make_codegraph", lambda: _AvailableCodeGraph(sync))
    result = runner.invoke(
        app,
        ["grind", str(repo), "--codegraph", "auto", "--tasks", "1", "--idle-sleep", "0"],
    )
    combined = "".join((result.stdout + result.stderr).split())
    assert result.exit_code == 0, result.stdout + result.stderr
    assert worker.launches == 1
    assert _issue(repo, issue_id)["status"] == "closed"
    assert "".join(str(sync.detail).split()) in combined
    assert f"CodeGraph sync: {sync.freshness}" in _grind_log(repo)


@pytest.mark.slow
@pytest.mark.parametrize(
    "sync",
    [
        CodeGraphSync("sync-failed", 4, detail="`codegraph sync` exited 2: locked"),
        CodeGraphSync("sync-timeout", 30000, detail="`codegraph sync` timed out after 30s"),
    ],
    ids=["failed", "timeout"],
)
def test_grind_required_refresh_sync_failure_refuses_the_window(
    claimable_repo: tuple[Path, str],
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    sync: CodeGraphSync,
) -> None:
    """AC-3: under `required` a failed sync launches no worker and exits 1."""
    repo, issue_id = claimable_repo
    worker = _CountingRunner(repo)
    _fake_sandbox(monkeypatch)
    monkeypatch.setattr(Path, "home", classmethod(lambda cls: tmp_path / "fake-home"))
    monkeypatch.setattr(grind_mod, "_make_runner", lambda *a, **k: worker)
    monkeypatch.setattr(grind_mod, "_make_codegraph", lambda: _AvailableCodeGraph(sync))
    result = runner.invoke(
        app,
        ["grind", str(repo), "--codegraph", "required", "--tasks", "1", "--idle-sleep", "0"],
    )
    combined = "".join((result.stdout + result.stderr).split())
    assert result.exit_code == 1, result.stdout + result.stderr
    assert worker.launches == 0
    assert _issue(repo, issue_id)["status"] == "open"
    assert "CodeGraphrequiredbut" in combined
    assert "".join(str(sync.detail).split()) in combined
    assert "workerwasnotlaunched" in combined


def _claude_codegraph_call(path: Path, tool: str, arguments: dict, content: str) -> None:
    """One Claude stream-json CodeGraph tool_use and its tool_result."""
    with path.open("a") as fh:
        fh.write(
            json.dumps(
                {
                    "type": "assistant",
                    "message": {
                        "content": [
                            {
                                "type": "tool_use",
                                "id": tool,
                                "name": f"mcp__codegraph__{tool}",
                                "input": arguments,
                            }
                        ]
                    },
                }
            )
            + "\n"
            + json.dumps(
                {
                    "type": "user",
                    "message": {
                        "content": [
                            {
                                "type": "tool_result",
                                "tool_use_id": tool,
                                "content": [{"type": "text", "text": content}],
                            }
                        ]
                    },
                }
            )
            + "\n"
        )


def test_claude_required_handshake_rejects_only_empty_results(tmp_path: Path) -> None:
    """AC-4: a Claude worker whose CodeGraph replies were all empty fails the handshake."""
    from ortus.core.codegraph import CodeGraphPhase, parse_transcript

    probe = _available_probe(CodeGraphMode.REQUIRED)
    empty = tmp_path / "claude-empty.jsonl"
    _claude_codegraph_call(
        empty,
        "codegraph_explore",
        {"query": "orient to this repository"},
        'No relevant code found for "orient to this repository"',
    )
    summary = parse_transcript(empty, phase=CodeGraphPhase.IMPLEMENTATION, probe=probe)
    assert summary.capability_observed and not summary.handshake_observed
    with pytest.raises(CodeGraphUnavailable, match="was empty"):
        require_handshake(summary)


def test_claude_required_handshake_accepts_a_non_empty_node_result(
    tmp_path: Path,
) -> None:
    from ortus.core.codegraph import CodeGraphPhase, parse_transcript

    probe = _available_probe(CodeGraphMode.REQUIRED)
    transcript = tmp_path / "claude-node.jsonl"
    _claude_codegraph_call(
        transcript,
        "codegraph_explore",
        {"query": "orient"},
        'No relevant code found for "orient"',
    )
    _claude_codegraph_call(
        transcript,
        "codegraph_node",
        {"symbol": "make_widget", "file": "pkg/widgets.py"},
        "**make_widget** (function)\n**Location:** pkg/widgets.py:3",
    )
    summary = parse_transcript(
        transcript, phase=CodeGraphPhase.IMPLEMENTATION, probe=probe
    )
    assert [event.hit for event in summary.events] == [False, True]
    assert summary.handshake_observed
    require_handshake(summary)


def test_auto_handshake_tolerates_empty_results(tmp_path: Path) -> None:
    from ortus.core.codegraph import CodeGraphPhase, parse_transcript

    transcript = tmp_path / "claude-auto.jsonl"
    _claude_codegraph_call(
        transcript, "codegraph_explore", {"query": "x"}, "No relevant code found"
    )
    summary = parse_transcript(
        transcript,
        phase=CodeGraphPhase.IMPLEMENTATION,
        probe=_available_probe(CodeGraphMode.AUTO),
    )
    require_handshake(summary)
