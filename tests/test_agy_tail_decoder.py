"""agy `--output-format stream-json` decoder tests for `ortus tail`.

Renders the captured agy fixtures: agent text as plain text, tool steps only
under `-t`, `user_input` hidden under `-a`, and one closing result line that
names status, duration, turns, tokens, and any denied actions. A line that is
not an agy event falls back to the plain renderer instead of being dropped.
"""

from __future__ import annotations

import io
from pathlib import Path

from ortus.commands.tail import _follow, _format_agy_line, _format_line

FIXTURES = Path(__file__).resolve().parents[1] / "tests" / "fixtures"
EVENTS = FIXTURES / "agy-stream-events.jsonl"
TOOLS = FIXTURES / "agy-stream-tools.jsonl"
DENIED = FIXTURES / "agy-stream-denied.jsonl"


def _render(path: Path, *, show_tools: bool = False, assistant_only: bool = False) -> list[str]:
    out: list[str] = []
    for line in path.read_text(encoding="utf-8").splitlines():
        rendered = _format_agy_line(
            line, show_tools=show_tools, assistant_only=assistant_only
        )
        if rendered is not None:
            out.append(rendered)
    return out


def test_pong_fixture_renders_init_text_and_result() -> None:
    assert _render(EVENTS) == [
        "agy init model=gemini-4-neon cwd=/tmp/agy-probe",
        "user input DONE",
        "PONG",
        "result SUCCESS 3.49s turns=1 in=11333 out=26 cache_read=0",
    ]


def test_assistant_only_suppresses_user_input() -> None:
    rendered = _render(EVENTS, assistant_only=True)
    assert not any(line.startswith("user input") for line in rendered)
    assert "PONG" in rendered


def test_tool_steps_hidden_without_tools_flag() -> None:
    rendered = _render(TOOLS)
    assert not any("tool" in line and "write_file" in line for line in rendered)
    assert rendered[-1] == (
        "result SUCCESS 8.56s turns=1 in=13176 out=294 cache_read=8740 denied=1"
    )


def test_tool_steps_shown_with_tools_flag() -> None:
    tools = [line for line in _render(TOOLS, show_tools=True) if line.startswith("  tool")]
    assert tools == [
        '  tool   tool ACTIVE write_file {"Path": "/tmp/agy-fixture/done.txt"}',
        '  tool   tool DONE write_file {"Path": "/tmp/agy-fixture/done.txt"}',
        '  tool   tool ACTIVE run_command {"CommandLine": "cat done.txt"}',
        '  tool   tool DONE run_command {"CommandLine": "cat done.txt"}',
    ]


def test_denied_fixture_result_line_and_error_step() -> None:
    rendered = _render(DENIED, show_tools=True)
    assert rendered[-1] == (
        "result SUCCESS 3.26s turns=1 in=10636 out=76 cache_read=0 denied=1"
    )
    error = [line for line in rendered if "ERROR" in line]
    assert len(error) == 1
    assert "run_command" in error[0]
    assert "error=permission check failed" in error[0]


def test_non_agy_lines_fall_back_to_plain() -> None:
    notice = "jetski: no output produced; tool call auto-denied"
    assert _format_agy_line(notice, show_tools=False) == notice
    half = '{"event":"step_update","step_upd'
    assert _format_agy_line(half, show_tools=False) == half
    unknown = '{"event":"heartbeat","heartbeat":{}}'
    assert _format_agy_line(unknown, show_tools=False) == unknown
    assert _format_agy_line("", show_tools=False) is None


def test_done_step_without_delta_prints_nothing() -> None:
    line = (
        '{"event":"step_update","step_update":{"step_index":1,"state":"DONE",'
        '"step_type":"agent_response"}}'
    )
    assert _format_agy_line(line, show_tools=True) is None


def test_long_agent_text_is_not_truncated() -> None:
    text = "x" * 1000
    line = (
        '{"event":"step_update","step_update":{"state":"ACTIVE",'
        f'"step_type":"agent_response","text_delta":"{text}"}}}}'
    )
    assert _format_agy_line(line, show_tools=False) == text


def test_format_line_dispatches_agy() -> None:
    line = EVENTS.read_text(encoding="utf-8").splitlines()[-1]
    assert _format_line(line, show_tools=False, show_system=False, agy=True) == (
        "result SUCCESS 3.49s turns=1 in=11333 out=26 cache_read=0"
    )


def test_follow_renders_agy_log(tmp_path: Path) -> None:
    logs = tmp_path / "logs"
    logs.mkdir()
    (logs / "grind-agy.log").write_text(EVENTS.read_text(encoding="utf-8"))
    out = io.StringIO()
    _follow(
        logs,
        raw=False,
        show_tools=False,
        show_system=False,
        iterations=1,
        out=out,
        agy=True,
    )
    text = out.getvalue()
    assert "PONG\n" in text
    assert "result SUCCESS 3.49s turns=1 in=11333 out=26 cache_read=0" in text
    assert '{"event"' not in text
