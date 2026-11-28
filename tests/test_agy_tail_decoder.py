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


REAPED = FIXTURES / "agy-stream-reaped.jsonl"


def _render_window(path: Path, *, palette=None) -> list[str]:
    """Render a whole log through one window, the way `_follow` does."""
    from ortus.commands.tail import _NO_COLOR_PALETTE, _AgyWindow

    window = _AgyWindow()
    out: list[str] = []
    for line in path.read_text(encoding="utf-8").splitlines():
        rendered = _format_agy_line(
            line,
            show_tools=False,
            palette=palette or _NO_COLOR_PALETTE,
            window=window,
        )
        if rendered is not None:
            out.append(rendered)
    return out


def test_reaped_after_done_window_is_not_rendered_as_error() -> None:
    """AC-1: no `result ERROR`, and the interrupt notice is not failure-red."""
    from ortus.commands.tail import _ANSI_PALETTE

    plain = _render_window(REAPED)
    assert not any("result ERROR" in line for line in plain)
    coloured = _render_window(REAPED, palette=_ANSI_PALETTE)
    (notice,) = [line for line in coloured if "error: interrupted" in line]
    assert _ANSI_PALETTE.red not in notice
    assert notice.startswith(_ANSI_PALETTE.dim)


def test_reaped_after_done_window_uses_plain_success_wording() -> None:
    """AC-2: the closing result names the reap after work landed, in green."""
    from ortus.commands.tail import _ANSI_PALETTE

    (result,) = [line for line in _render_window(REAPED) if line.startswith("result")]
    assert result == (
        "result reaped after work landed 288.40s turns=14 in=52110 out=3120 "
        "cache_read=40960"
    )
    assert "ERROR" not in result and "interrupted" not in result
    (coloured,) = [
        line
        for line in _render_window(REAPED, palette=_ANSI_PALETTE)
        if "result reaped" in line
    ]
    assert _ANSI_PALETTE.green in coloured and _ANSI_PALETTE.red not in coloured


def test_agy_error_result_without_done_bar_still_renders_error(tmp_path: Path) -> None:
    """AC-6: a window with no done-bar marker keeps its ERROR result and notice."""
    from ortus.commands.tail import _ANSI_PALETTE

    log = tmp_path / "no-done-bar.log"
    log.write_text(
        "\n".join(
            line
            for line in REAPED.read_text(encoding="utf-8").splitlines()
            if "done bar met" not in line
        )
        + "\n"
    )
    coloured = _render_window(log, palette=_ANSI_PALETTE)
    (result,) = [line for line in coloured if "result ERROR" in line]
    assert _ANSI_PALETTE.red in result
    (notice,) = [line for line in coloured if "error: interrupted" in line]
    assert _ANSI_PALETTE.red in notice


def test_done_bar_state_resets_on_the_next_spawn(tmp_path: Path) -> None:
    """A later window's genuine ERROR is not excused by the last window's reap."""
    lines = REAPED.read_text(encoding="utf-8").splitlines()
    tail = [
        "[2026-11-28 12:06:00] iter 2: spawning agy (single-issue worker)",
        '{"event":"result","result":{"status":"ERROR","num_turns":1}}',
    ]
    log = tmp_path / "two-windows.log"
    log.write_text("\n".join(lines + tail) + "\n")
    results = [line for line in _render_window(log) if line.startswith("result")]
    assert results[0].startswith("result reaped after work landed")
    assert results[1].startswith("result ERROR")


def test_follow_honors_an_earlier_done_bar_line(tmp_path: Path) -> None:
    logs = tmp_path / "logs"
    logs.mkdir()
    (logs / "grind-agy.log").write_text(REAPED.read_text(encoding="utf-8"))
    out = io.StringIO()
    _follow(
        logs,
        raw=False,
        show_tools=False,
        show_system=False,
        iterations=1,
        out=out,
        agy=True,
        lines=0,
    )
    text = out.getvalue()
    assert "result reaped after work landed" in text
    assert "result ERROR" not in text
