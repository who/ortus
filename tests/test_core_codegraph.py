from __future__ import annotations

import json
from pathlib import Path

import pytest

from ortus.core.agent import make_runner
from ortus.core.codegraph import (
    MAX_LABEL,
    MCP_ORIENT_QUERY,
    CodeGraphAdapter,
    CodeGraphMode,
    CodeGraphPhase,
    CodeGraphProbe,
    CodeGraphRpcError,
    CodeGraphUnavailable,
    append_normalized,
    parse_transcript,
    require_handshake,
)


FIXTURES = Path(__file__).parent / "fixtures"


def _available(mode: CodeGraphMode = CodeGraphMode.AUTO) -> CodeGraphProbe:
    return CodeGraphProbe(mode, True, True, True)


def test_probe_modes_and_required_diagnostic(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    adapter = CodeGraphAdapter()
    off = adapter.probe(tmp_path, CodeGraphMode.OFF)
    assert not off.available and off.reason == "disabled by policy"
    auto = adapter.probe(tmp_path, CodeGraphMode.AUTO)
    assert not auto.available and ".codegraph" in (auto.reason or "")
    with pytest.raises(CodeGraphUnavailable, match="codegraph init"):
        adapter.probe(tmp_path, CodeGraphMode.REQUIRED)


def test_codex_probe_produces_the_child_registration(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    (tmp_path / ".codegraph").mkdir()
    monkeypatch.setattr("ortus.core.codegraph._codegraph_binary", lambda: "/bin/codegraph")
    monkeypatch.setattr(
        CodeGraphAdapter, "mcp_tools_call", lambda self, *a, **k: {"content": []}
    )
    probe = CodeGraphAdapter().probe(tmp_path, CodeGraphMode.AUTO, backend="codex")
    assert probe.available
    assert probe.capability is not None
    assert probe.capability.command == "/bin/codegraph"
    assert probe.capability.args == ("serve", "--mcp")


def test_probe_local_takes_the_opencode_registration_path(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """`local` is opencode under its older name: file-backed registration, nothing injected."""
    (tmp_path / ".codegraph").mkdir()
    monkeypatch.setattr("ortus.core.codegraph._codegraph_binary", lambda: "/bin/codegraph")
    monkeypatch.setattr(
        CodeGraphAdapter, "mcp_tools_call", lambda self, *a, **k: {"content": []}
    )
    adapter = CodeGraphAdapter()
    unregistered = adapter.probe(tmp_path, CodeGraphMode.AUTO, backend="local")
    assert unregistered == adapter.probe(tmp_path, CodeGraphMode.AUTO, backend="opencode")
    assert not unregistered.available and unregistered.capability is None
    assert unregistered.reason == "opencode.json does not register a codegraph MCP server"
    with pytest.raises(CodeGraphUnavailable, match=r"opencode\.json does not register"):
        adapter.probe(tmp_path, CodeGraphMode.REQUIRED, backend="local")
    (tmp_path / "opencode.json").write_text(
        json.dumps(
            {"mcp": {"codegraph": {"type": "local", "command": ["codegraph", "serve", "--mcp"]}}}
        )
    )
    registered = adapter.probe(tmp_path, CodeGraphMode.REQUIRED, backend="local")
    assert registered == adapter.probe(tmp_path, CodeGraphMode.REQUIRED, backend="opencode")
    assert registered.available and registered.capability is None
    # Nothing of codex's: the injected capability is codex's alone.
    assert adapter.probe(tmp_path, CodeGraphMode.AUTO, backend="codex").capability is not None


def test_grok_probe_is_cli_and_index_not_injected_capability(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    (tmp_path / ".codegraph").mkdir()
    monkeypatch.setattr("ortus.core.codegraph._codegraph_binary", lambda: "/bin/codegraph")
    monkeypatch.setattr(
        CodeGraphAdapter, "mcp_tools_call", lambda self, *a, **k: {"content": []}
    )
    probe = CodeGraphAdapter().probe(tmp_path, CodeGraphMode.AUTO, backend="grok")
    assert probe.available
    assert probe.capability is None
    assert probe.cli_present and probe.index_present


def test_codex_probe_reports_missing_server_with_initialized_index(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    (tmp_path / ".codegraph").mkdir()
    monkeypatch.setattr("ortus.core.codegraph._codegraph_binary", lambda: None)
    probe = CodeGraphAdapter().probe(tmp_path, CodeGraphMode.AUTO, backend="codex")
    assert not probe.available and probe.capability is None
    assert probe.reason == "codegraph CLI is not on PATH"


def test_parent_available_child_missing_mismatch_is_not_reported_as_engaged(
    tmp_path: Path,
) -> None:
    transcript = tmp_path / "child.jsonl"
    transcript.write_text('{"type":"turn.completed"}\n')
    summary = parse_transcript(
        transcript, phase=CodeGraphPhase.IMPLEMENTATION, probe=_available()
    )
    assert summary.probe.available and not summary.capability_observed
    assert "availability: unavailable" in summary.report()
    journal = tmp_path / "journal.jsonl"
    append_normalized(journal, summary)
    record = json.loads(journal.read_text().splitlines()[0])
    assert record["available"] is False
    assert record["prerequisites_ready"] is True


def test_claude_normalization_hit_miss_error_truncation_and_redaction(tmp_path: Path) -> None:
    summary = parse_transcript(
        FIXTURES / "codegraph-claude-events.jsonl",
        phase=CodeGraphPhase.VERIFICATION,
        probe=_available(),
    )
    assert [event.hit for event in summary.events] == [True, False, None]
    assert [event.success for event in summary.events] == [True, True, False]
    assert summary.events[-1].truncated
    assert len(summary.events[-1].query) == MAX_LABEL
    journal = tmp_path / "journal.log"
    append_normalized(journal, summary)
    normalized = journal.read_text()
    assert "SECRET" not in normalized and "source" not in normalized
    assert all(json.loads(line)["type"] == "ortus.codegraph" for line in normalized.splitlines())


def test_grok_use_tool_mcp_counts_as_handshake(tmp_path: Path) -> None:
    transcript = tmp_path / "grok.jsonl"
    transcript.write_text(
        json.dumps(
            {
                "type": "tool_call",
                "toolCallId": "call-1",
                "toolName": "use_tool",
                "status": "pending",
                "rawInput": {
                    "tool_name": "codegraph__codegraph_explore",
                    "tool_input": {"query": "orient to this repository"},
                },
            }
        )
        + "\n"
        + json.dumps({"type": "tool_call_update", "toolCallId": "call-1"})
        + "\n"
        + json.dumps(
            {
                "type": "tool_call_update",
                "toolCallId": "call-1",
                "status": "completed",
                "rawOutput": {
                    "type": "MCP",
                    "tool_name": "codegraph_explore",
                    "server_name": "codegraph",
                    "output": {"text": "symbols found"},
                },
            }
        )
        + "\n"
    )
    summary = parse_transcript(
        transcript,
        phase=CodeGraphPhase.IMPLEMENTATION,
        probe=_available(CodeGraphMode.REQUIRED),
    )
    assert summary.capability_observed
    assert summary.events[0].success
    assert summary.events[0].query == "orient to this repository"
    require_handshake(summary)


def test_grok_required_launch_carries_the_trust_that_starts_the_server(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A required grok run reaches the handshake instead of a folder-trust wall.

    The registration grok acts on lives in project `.grok/config.toml`, so the
    probe injects nothing and a fresh checkout is exactly the case that used to
    fail: correct configuration, no prior interactive grant, and a repo-local
    server grok declines to start. The launch therefore has to carry the trust
    grant itself, on the implementation seat and on the readonly verifier that
    orients before it judges -- and a run that still sees no CodeGraph tool
    stays fatal under `required`, which is the failure the grant removes rather
    than hides.
    """
    (tmp_path / ".codegraph").mkdir()
    (tmp_path / ".grok").mkdir()
    (tmp_path / ".grok" / "config.toml").write_text(
        '[mcp_servers.codegraph]\ncommand = "codegraph"\n'
        'args = ["serve", "--mcp"]\nenabled = true\n'
    )
    monkeypatch.setattr("ortus.core.codegraph._codegraph_binary", lambda: "/bin/codegraph")
    monkeypatch.setattr(
        CodeGraphAdapter, "mcp_tools_call", lambda self, *a, **k: {"content": []}
    )
    probe = CodeGraphAdapter().probe(tmp_path, CodeGraphMode.REQUIRED, backend="grok")
    assert probe.available and probe.capability is None

    runner = make_runner("grok")
    runner.configure_codegraph(probe.capability)
    for argv in (
        runner.build_argv("orient"),
        runner.build_argv("verify", readonly=True),
    ):
        assert "--trust" in argv
        assert "mcp_servers" not in " ".join(argv)

    transcript = tmp_path / "grok.jsonl"
    transcript.write_text(
        json.dumps(
            {
                "type": "tool_call",
                "toolCallId": "call-1",
                "toolName": "use_tool",
                "status": "pending",
                "rawInput": {
                    "tool_name": "codegraph__codegraph_explore",
                    "tool_input": {"query": "orient to this repository"},
                },
            }
        )
        + "\n"
        + json.dumps(
            {
                "type": "tool_call_update",
                "toolCallId": "call-1",
                "status": "completed",
                "rawOutput": {
                    "type": "MCP",
                    "tool_name": "codegraph_explore",
                    "server_name": "codegraph",
                    "output": {"text": "symbols found"},
                },
            }
        )
        + "\n"
    )
    summary = parse_transcript(
        transcript, phase=CodeGraphPhase.IMPLEMENTATION, probe=probe
    )
    assert summary.capability_observed
    require_handshake(summary)

    silent = tmp_path / "grok-silent.jsonl"
    silent.write_text(json.dumps({"type": "turn.completed"}) + "\n")
    with pytest.raises(CodeGraphUnavailable, match="no CodeGraph MCP"):
        require_handshake(
            parse_transcript(
                silent, phase=CodeGraphPhase.IMPLEMENTATION, probe=probe
            )
        )


def test_codex_normalization_success_and_empty_result() -> None:
    summary = parse_transcript(
        FIXTURES / "codegraph-codex-events.jsonl",
        phase=CodeGraphPhase.IMPLEMENTATION,
        probe=_available(),
    )
    assert len(summary.events) == 2
    assert summary.events[0].hit is True
    assert summary.events[1].hit is False


def test_query_failure_does_not_count_as_a_handshake(tmp_path: Path) -> None:
    transcript = tmp_path / "failed.jsonl"
    transcript.write_text(
        '{"type":"item.completed","item":{"id":"x","type":"mcp_tool_call",'
        '"server":"codegraph","tool":"codegraph_explore",'
        '"arguments":{"query":"orientation"},"error":"server unavailable"}}\n'
    )
    summary = parse_transcript(
        transcript,
        phase=CodeGraphPhase.IMPLEMENTATION,
        probe=_available(CodeGraphMode.REQUIRED),
    )
    assert not summary.capability_observed
    assert "agent CodeGraph queries all failed" in summary.fallbacks
    with pytest.raises(CodeGraphUnavailable):
        require_handshake(summary)


def test_unavailable_and_negative_required_handshake(tmp_path: Path) -> None:
    absent = CodeGraphProbe(CodeGraphMode.AUTO, False, False, False, "missing")
    summary = parse_transcript(
        tmp_path / "none", phase=CodeGraphPhase.PLANNING, probe=absent
    )
    assert summary.fallbacks == ["missing"]

    empty = tmp_path / "empty.jsonl"
    empty.write_text('{"type":"turn.completed"}\n')
    required = parse_transcript(
        empty,
        phase=CodeGraphPhase.PLANNING,
        probe=_available(CodeGraphMode.REQUIRED),
    )
    with pytest.raises(CodeGraphUnavailable, match="capability"):
        require_handshake(required)


_FAKE_MCP = """#!/usr/bin/env python3
import json
import sys

for raw in sys.stdin:
    message = json.loads(raw)
    method = message.get("method")
    if method == "initialize":
        sys.stdout.write(
            json.dumps(
                {
                    "jsonrpc": "2.0",
                    "id": message["id"],
                    "result": {"protocolVersion": "2024-11-05"},
                }
            )
            + "\\n"
        )
        sys.stdout.flush()
    elif method == "tools/call":
        name = (message.get("params") or {}).get("name")
        if name != "codegraph_explore":
            reply = {
                "jsonrpc": "2.0",
                "id": message["id"],
                "error": {"message": f"unknown tool {name}"},
            }
        else:
            reply = {
                "jsonrpc": "2.0",
                "id": message["id"],
                "result": {"content": [{"type": "text", "text": "ok"}]},
            }
        sys.stdout.write(json.dumps(reply) + "\\n")
        sys.stdout.flush()
        break
"""


_FAKE_MCP_ERROR = """#!/usr/bin/env python3
import json
import sys

for raw in sys.stdin:
    message = json.loads(raw)
    if message.get("method") == "initialize":
        sys.stdout.write(
            json.dumps(
                {
                    "jsonrpc": "2.0",
                    "id": message["id"],
                    "result": {"protocolVersion": "2024-11-05"},
                }
            )
            + "\\n"
        )
        sys.stdout.flush()
    elif message.get("method") == "tools/call":
        sys.stdout.write(
            json.dumps(
                {
                    "jsonrpc": "2.0",
                    "id": message["id"],
                    "error": {"message": "server unavailable"},
                }
            )
            + "\\n"
        )
        sys.stdout.flush()
        break
"""


def _write_exec(path: Path, source: str) -> Path:
    path.write_text(source)
    path.chmod(0o755)
    return path


def test_mcp_tools_call_returns_explore_result(tmp_path: Path) -> None:
    server = _write_exec(tmp_path / "fake-mcp", _FAKE_MCP)
    result = CodeGraphAdapter().mcp_tools_call(
        tmp_path, MCP_ORIENT_QUERY, command=str(server), args=()
    )
    assert result["content"][0]["text"] == "ok"


def test_mcp_tools_call_raises_on_rpc_error(tmp_path: Path) -> None:
    server = _write_exec(tmp_path / "fake-mcp-error", _FAKE_MCP_ERROR)
    with pytest.raises(CodeGraphRpcError, match="tools/call failed"):
        CodeGraphAdapter().mcp_tools_call(
            tmp_path, MCP_ORIENT_QUERY, command=str(server), args=()
        )


def test_required_probe_performs_mcp_tools_call(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    (tmp_path / ".codegraph").mkdir()
    monkeypatch.setattr("ortus.core.codegraph._codegraph_binary", lambda: "/bin/codegraph")
    calls: list[str] = []

    def _fake_mcp(self: CodeGraphAdapter, repo: Path, query: str, **kwargs: object) -> dict:
        calls.append(query)
        return {"content": [{"type": "text", "text": "ok"}]}

    monkeypatch.setattr(CodeGraphAdapter, "mcp_tools_call", _fake_mcp)
    probe = CodeGraphAdapter().probe(tmp_path, CodeGraphMode.REQUIRED)
    assert probe.available
    assert calls == [MCP_ORIENT_QUERY]


def test_required_probe_mcp_tools_call_fails_when_rpc_fails(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    (tmp_path / ".codegraph").mkdir()
    monkeypatch.setattr("ortus.core.codegraph._codegraph_binary", lambda: "/bin/codegraph")

    def _boom(self: CodeGraphAdapter, *args: object, **kwargs: object) -> dict:
        raise CodeGraphRpcError("server unavailable")

    monkeypatch.setattr(CodeGraphAdapter, "mcp_tools_call", _boom)
    with pytest.raises(CodeGraphUnavailable, match="MCP tools/call failed"):
        CodeGraphAdapter().probe(tmp_path, CodeGraphMode.REQUIRED)


def test_auto_probe_mcp_failure_degrades(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    (tmp_path / ".codegraph").mkdir()
    monkeypatch.setattr("ortus.core.codegraph._codegraph_binary", lambda: "/bin/codegraph")

    def _boom(self: CodeGraphAdapter, *args: object, **kwargs: object) -> dict:
        raise CodeGraphRpcError("server unavailable")

    monkeypatch.setattr(CodeGraphAdapter, "mcp_tools_call", _boom)
    probe = CodeGraphAdapter().probe(tmp_path, CodeGraphMode.AUTO)
    assert not probe.available
    assert "MCP tools/call failed" in (probe.reason or "")


def test_opencode_flat_mcp_tool_counts_as_handshake(tmp_path: Path) -> None:
    """opencode names an MCP tool `<server>_<tool>`; the captured call is the handshake."""
    summary = parse_transcript(
        FIXTURES / "opencode-run-events.jsonl",
        phase=CodeGraphPhase.IMPLEMENTATION,
        probe=_available(CodeGraphMode.REQUIRED),
    )
    assert summary.capability_observed
    assert [event.tool for event in summary.events] == [
        "codegraph_codegraph_explore",
        "codegraph_codegraph_explore",
    ]
    assert [event.query for event in summary.events] == ["hello", "README hello"]
    assert all(event.success for event in summary.events)
    require_handshake(summary)
    journal = tmp_path / "journal.jsonl"
    append_normalized(journal, summary)
    normalized = journal.read_text()
    assert "No relevant code found" not in normalized
    assert "hello from the opencode probe" not in normalized


def test_opencode_errored_mcp_call_is_not_a_handshake(tmp_path: Path) -> None:
    transcript = tmp_path / "opencode-failed.jsonl"
    transcript.write_text(
        json.dumps(
            {
                "type": "tool_use",
                "timestamp": 1788474287304,
                "sessionID": "ses_x",
                "part": {
                    "type": "tool",
                    "tool": "codegraph_codegraph_explore",
                    "callID": "call-1",
                    "state": {
                        "status": "error",
                        "input": {"query": "orient to this repository"},
                        "error": "MCP server exited",
                    },
                },
            }
        )
        + "\n"
        + json.dumps({"type": "tool_use", "part": {"type": "tool", "tool": ""}})
        + "\n"
    )
    summary = parse_transcript(
        transcript,
        phase=CodeGraphPhase.IMPLEMENTATION,
        probe=_available(CodeGraphMode.REQUIRED),
    )
    assert not summary.capability_observed
    assert summary.events[0].query == "orient to this repository"
    assert "codegraph_codegraph_explore: tool error" in summary.fallbacks
    with pytest.raises(CodeGraphUnavailable):
        require_handshake(summary)


def test_opencode_probe_requires_the_project_mcp_registration(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """opencode runs the server from `opencode.json`; no entry means unavailable, fatal under required.

    The index and CLI are present throughout, so the registration is the only
    thing that changes the verdict. Nothing is injected per child (no
    capability), and the outer RPC is not attempted for an unregistered
    server: a worker without the entry could only fail its handshake after a
    claim, which is what the probe exists to prevent.
    """
    (tmp_path / ".codegraph").mkdir()
    monkeypatch.setattr("ortus.core.codegraph._codegraph_binary", lambda: "/bin/codegraph")
    rpcs: list[object] = []
    monkeypatch.setattr(
        CodeGraphAdapter,
        "mcp_tools_call",
        lambda self, *a, **k: rpcs.append(a) or {"content": []},
    )
    adapter = CodeGraphAdapter()
    entry = {"type": "local", "command": ["codegraph", "serve", "--mcp"]}
    config = tmp_path / "opencode.json"

    # No file at all.
    probe = adapter.probe(tmp_path, CodeGraphMode.AUTO, backend="opencode")
    assert not probe.available and probe.capability is None
    assert probe.cli_present and probe.index_present
    assert probe.reason == "opencode.json does not register a codegraph MCP server"
    with pytest.raises(CodeGraphUnavailable, match=r"opencode\.json does not register"):
        adapter.probe(tmp_path, CodeGraphMode.REQUIRED, backend="opencode")
    assert rpcs == []

    # A file with no `mcp` table, then one whose entry is switched off.
    config.write_text(json.dumps({"provider": {}}))
    assert not adapter.probe(tmp_path, CodeGraphMode.AUTO, backend="opencode").available
    config.write_text(json.dumps({"mcp": {"codegraph": {**entry, "enabled": False}}}))
    disabled = adapter.probe(tmp_path, CodeGraphMode.AUTO, backend="opencode")
    assert not disabled.available
    assert disabled.reason == (
        "opencode.json registers the codegraph MCP server with enabled: false"
    )

    # An unreadable file is a reason, never a traceback.
    config.write_text("{not json")
    broken = adapter.probe(tmp_path, CodeGraphMode.AUTO, backend="opencode")
    assert not broken.available and "not valid JSON" in (broken.reason or "")
    with pytest.raises(CodeGraphUnavailable, match="not valid JSON"):
        adapter.probe(tmp_path, CodeGraphMode.REQUIRED, backend="opencode")
    assert rpcs == []

    # The registration the init leaf writes: available, no capability, one RPC.
    config.write_text(json.dumps({"mcp": {"codegraph": {**entry, "enabled": True}}}))
    registered = adapter.probe(tmp_path, CodeGraphMode.REQUIRED, backend="opencode")
    assert registered.available and registered.capability is None
    assert registered.reason is None
    assert len(rpcs) == 1

    # A missing index still leads the reasons; the registration gap follows it.
    (tmp_path / ".codegraph").rmdir()
    config.unlink()
    both = adapter.probe(tmp_path, CodeGraphMode.AUTO, backend="opencode")
    assert both.reason == (
        "project index .codegraph/ is missing; "
        "opencode.json does not register a codegraph MCP server"
    )


def test_grok_probe_ignores_opencode_registration(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The opencode registration check is opencode's alone; grok is unchanged."""
    (tmp_path / ".codegraph").mkdir()
    monkeypatch.setattr("ortus.core.codegraph._codegraph_binary", lambda: "/bin/codegraph")
    monkeypatch.setattr(
        CodeGraphAdapter, "mcp_tools_call", lambda self, *a, **k: {"content": []}
    )
    (tmp_path / "opencode.json").write_text("{not json")
    for backend in ("grok", "claude", "codex"):
        probe = CodeGraphAdapter().probe(tmp_path, CodeGraphMode.REQUIRED, backend=backend)
        assert probe.available, backend
        assert probe.reason is None, backend


def test_agy_call_mcp_tool_step_counts_as_handshake(tmp_path: Path) -> None:
    """A real agy stream-json run: one `call_mcp_tool` step on the codegraph server."""
    summary = parse_transcript(
        FIXTURES / "agy-stream-codegraph.jsonl",
        phase=CodeGraphPhase.IMPLEMENTATION,
        probe=_available(CodeGraphMode.REQUIRED),
    )
    # The `read_file` of the tool's schema file mentions codegraph only in its
    # path, and the ACTIVE step is folded into its DONE step: one event.
    assert [event.tool for event in summary.events] == ["codegraph.codegraph_explore"]
    assert summary.events[0].query == "repository architecture entry points main modules"
    assert summary.events[0].success
    assert summary.capability_observed
    require_handshake(summary)
    journal = tmp_path / "journal.jsonl"
    append_normalized(journal, summary)
    assert "No relevant code found" not in journal.read_text()


def test_agy_stream_without_a_codegraph_step_fails_the_handshake() -> None:
    summary = parse_transcript(
        FIXTURES / "agy-stream-tools.jsonl",
        phase=CodeGraphPhase.IMPLEMENTATION,
        probe=_available(CodeGraphMode.REQUIRED),
    )
    assert summary.events == []
    assert "agent MCP capability handshake not observed" in summary.fallbacks
    with pytest.raises(CodeGraphUnavailable):
        require_handshake(summary)


def test_agy_errored_codegraph_step_is_not_a_handshake(tmp_path: Path) -> None:
    def step(state: str, **extra: object) -> str:
        info = {
            "name": "call_mcp_tool",
            "parameters": {
                "Arguments": {"query": "orient"},
                "ServerName": "codegraph",
                "ToolName": "codegraph_explore",
            },
            **extra,
        }
        return json.dumps(
            {
                "event": "step_update",
                "step_update": {
                    "conversation_id": "c",
                    "step_index": 4,
                    "state": state,
                    "step_type": "tool",
                    "tool_name": "call_mcp_tool",
                    "tool_info": info,
                },
            }
        )

    transcript = tmp_path / "agy-failed.jsonl"
    transcript.write_text(step("ACTIVE") + "\n" + step("ERROR", output="server exited") + "\n")
    summary = parse_transcript(
        transcript,
        phase=CodeGraphPhase.IMPLEMENTATION,
        probe=_available(CodeGraphMode.REQUIRED),
    )
    assert [event.success for event in summary.events] == [False]
    assert "codegraph.codegraph_explore: tool error" in summary.fallbacks
    with pytest.raises(CodeGraphUnavailable):
        require_handshake(summary)


# --- refresh(): one bounded `codegraph sync` before a worker launches -------


def _fake_sync_cli(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, body: str
) -> Path:
    """A `codegraph` on the resolver seam whose `sync` runs ``body``."""
    cli = tmp_path / "bin" / "codegraph"
    cli.parent.mkdir(parents=True, exist_ok=True)
    cli.write_text("#!/bin/sh\n" + body + "\n")
    cli.chmod(0o755)
    monkeypatch.setattr("ortus.core.codegraph._codegraph_binary", lambda: str(cli))
    return cli


def _indexed(tmp_path: Path) -> Path:
    repo = tmp_path / "repo"
    (repo / ".codegraph").mkdir(parents=True)
    return repo


def test_refresh_sync_success_is_fresh_with_files_changed(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    from ortus.core.codegraph import SYNC_FRESH

    repo = _indexed(tmp_path)
    _fake_sync_cli(
        tmp_path,
        monkeypatch,
        'pwd > "$(dirname "$0")/cwd"; echo "$1" > "$(dirname "$0")/argv"\n'
        "echo '│ Synced 4 changed files'; echo 'styled progress' >&2",
    )
    result = CodeGraphAdapter().refresh(repo, _available())
    assert result.freshness == SYNC_FRESH
    assert result.files_changed == 4
    assert result.duration_ms is not None
    assert (tmp_path / "bin" / "argv").read_text().strip() == "sync"
    assert Path((tmp_path / "bin" / "cwd").read_text().strip()) == repo.resolve()


def test_refresh_sync_up_to_date_and_unparsed_counts(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    repo = _indexed(tmp_path)
    _fake_sync_cli(tmp_path, monkeypatch, "echo '●  Already up to date'")
    assert CodeGraphAdapter().refresh(repo, _available()).files_changed == 0
    _fake_sync_cli(tmp_path, monkeypatch, "echo 'Done'")
    result = CodeGraphAdapter().refresh(repo, _available())
    assert result.freshness == "fresh"
    assert result.files_changed is None


def test_refresh_sync_nonzero_exit_is_a_failure_naming_the_status(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    from ortus.core.codegraph import SYNC_FAILED

    repo = _indexed(tmp_path)
    _fake_sync_cli(tmp_path, monkeypatch, "echo 'index locked' >&2; exit 3")
    result = CodeGraphAdapter().refresh(repo, _available())
    assert result.freshness == SYNC_FAILED
    assert result.failed
    assert "exited 3" in (result.detail or "")
    assert "index locked" in (result.detail or "")


def test_refresh_sync_timeout_is_a_failure_and_kills_the_hang(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    import time

    from ortus.core.codegraph import SYNC_TIMED_OUT

    repo = _indexed(tmp_path)
    _fake_sync_cli(tmp_path, monkeypatch, "sleep 30 & wait")
    started = time.monotonic()
    result = CodeGraphAdapter().refresh(repo, _available(), timeout=0.5)
    assert time.monotonic() - started < 10
    assert result.freshness == SYNC_TIMED_OUT
    assert result.failed
    assert "timed out" in (result.detail or "")
    assert result.duration_ms is not None


def test_refresh_sync_default_timeout_is_thirty_seconds() -> None:
    import inspect

    from ortus.core.codegraph import SYNC_TIMEOUT

    assert SYNC_TIMEOUT == 30.0
    default = inspect.signature(CodeGraphAdapter.refresh).parameters["timeout"].default
    assert default == SYNC_TIMEOUT


def test_refresh_skips_sync_when_off_or_unindexed(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    cli = _fake_sync_cli(tmp_path, monkeypatch, 'touch "$(dirname "$0")/ran"')
    indexed = _indexed(tmp_path)
    off = CodeGraphProbe(CodeGraphMode.OFF, True, True, True)
    assert CodeGraphAdapter().refresh(indexed, off).skipped
    unindexed = tmp_path / "bare"
    unindexed.mkdir()
    assert CodeGraphAdapter().refresh(unindexed, _available()).skipped
    assert not (cli.parent / "ran").exists()


def test_refresh_syncs_an_indexed_repo_whose_auto_probe_degraded(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    repo = _indexed(tmp_path)
    _fake_sync_cli(tmp_path, monkeypatch, "exit 0")
    degraded = CodeGraphProbe(CodeGraphMode.AUTO, True, True, False, "MCP failed")
    assert CodeGraphAdapter().refresh(repo, degraded).freshness == "fresh"


def test_sync_before_launch_auto_failure_warns_and_required_refuses(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    from ortus.core import output
    from ortus.core.codegraph import sync_before_launch

    repo = _indexed(tmp_path)
    _fake_sync_cli(tmp_path, monkeypatch, "exit 2")
    warnings: list[str] = []
    monkeypatch.setattr(output, "warn", lambda message, *a, **k: warnings.append(message))
    lines: list[str] = []
    result = sync_before_launch(
        CodeGraphAdapter(), repo, _available(CodeGraphMode.AUTO), log=lines.append
    )
    assert result.failed
    assert warnings and "exited 2" in warnings[0]
    assert lines and lines[0].startswith("CodeGraph sync: sync-failed")
    with pytest.raises(CodeGraphUnavailable, match="codegraph sync. exited 2"):
        sync_before_launch(CodeGraphAdapter(), repo, _available(CodeGraphMode.REQUIRED))
