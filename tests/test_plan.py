"""Tests for ortus plan (xvel.5 acceptance criteria)."""

from __future__ import annotations

import io
import re
import shlex
import shutil
import subprocess
from pathlib import Path

import pytest
from rich.console import Console
from typer.testing import CliRunner

from ortus.cli import app
from ortus.commands import plan as plan_mod
from ortus.core.claude import ClaudeRunner
from ortus.core import output
from ortus.core.profiles import AgentProfile, Phase
from ortus.core.prompts import READINESS_SPEC_PLACEHOLDER, resolve_prompt
from ortus.core.readiness import spec_markdown, validate_issue
from tests._shims import shim_path

pytestmark = [pytest.mark.integration, pytest.mark.slow]
runner = CliRunner()
_ANSI = re.compile(r"\x1b\[[0-9;]*m")


def _plain(text: str) -> str:
    """Console capture without Rich highlight codes."""
    return _ANSI.sub("", text)

FAKE_CLAUDE_PLAN = shim_path("fake-claude-plan")
# Exits 0 without creating a single issue — stands in for a decomposition
# session whose own tool calls all failed (ortus-jke7).
FAKE_CLAUDE_NOOP = shim_path("fake-claude")
TINY_PRD = Path(__file__).parent / "fixtures" / "sample-prds" / "tiny-3-task.md"


@pytest.fixture()
def bd_workspace(tmp_path: Path) -> Path:
    if shutil.which("bd") is None:
        pytest.skip("bd not on PATH")
    subprocess.run(
        ["bd", "init", "--prefix", "fixture"],
        cwd=str(tmp_path),
        check=True,
        capture_output=True,
    )
    return tmp_path


def _swap_runner(monkeypatch: pytest.MonkeyPatch, binary: str) -> None:
    monkeypatch.setattr(
        plan_mod, "_make_runner", lambda: ClaudeRunner(claude_binary=binary)
    )


def _planner_factory(repo: Path) -> tuple[type, list[str]]:
    """Return a fake runner that creates one incomplete leaf and records prompts."""

    calls: list[str] = []

    class Planner:
        def run(self, prompt: str, *, log_path: Path, **kwargs: object) -> int:
            calls.append(prompt)
            log_path.parent.mkdir(parents=True, exist_ok=True)
            log_path.touch()
            if len(calls) == 1:
                subprocess.run(
                    [
                        "bd",
                        "create",
                        "--silent",
                        "--title",
                        "incomplete leaf",
                        "--type",
                        "task",
                    ],
                    cwd=repo,
                    check=True,
                    capture_output=True,
                )
            return 0

    return Planner, calls


def test_decompose_routes_only_the_supplied_plan_profile(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    captured: dict[str, object] = {}

    class SpyRunner:
        def run(self, prompt: str, **kwargs: object) -> int:
            captured.update(kwargs)
            return 0

    monkeypatch.setattr(plan_mod, "_make_runner", lambda: SpyRunner())
    prd = tmp_path / "prd.md"
    prd.write_text("# Plan\n")
    profile = AgentProfile("claude", Phase.PLAN, "opus", "high")
    assert (
        plan_mod._decompose_prd(
            tmp_path, prd, log_path=tmp_path / "plan.log", profile=profile
        )
        == 0
    )
    assert captured["profile"] is profile


_BASH_FENCE = re.compile(r"```bash\n(.*?)```", re.DOTALL)
_EXAMPLE_FIELDS = {
    "--type=": "issue_type",
    "--description=": "description",
    "--design=": "design",
    "--acceptance=": "acceptance_criteria",
}


def _worked_example_issue(prompt: str) -> dict[str, str]:
    """Reconstruct the prompt's worked `bd create` as an issue dict.

    The example is hand-maintained prose inside a fenced bash block, so parse
    the flag values the way a shell would rather than reading the raw fence.
    """
    block = next(b for b in _BASH_FENCE.findall(prompt) if "## Objective" in b)
    issue = {"id": "worked-example"}
    for token in shlex.split(block):
        for flag, field in _EXAMPLE_FIELDS.items():
            if token.startswith(flag):
                issue[field] = token[len(flag) :]
    return issue


def test_readiness_spec_substituted_into_the_assembled_prompt(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """AC-1: the planner is handed the generated contract, not a placeholder."""
    captured: list[str] = []

    class SpyRunner:
        def run(self, prompt: str, **kwargs: object) -> int:
            captured.append(prompt)
            return 0

    monkeypatch.setattr(Path, "home", classmethod(lambda cls: tmp_path / "home"))
    monkeypatch.setattr(plan_mod, "_make_runner", lambda: SpyRunner())
    prd = tmp_path / "prd.md"
    prd.write_text("# Plan\n")
    assert (
        plan_mod._decompose_prd(tmp_path, prd, log_path=tmp_path / "plan.log") == 0
    )
    assert READINESS_SPEC_PLACEHOLDER not in captured[0]
    assert spec_markdown() in captured[0]
    # The pre-existing PRD placeholder keeps its behavior and spelling.
    assert "$prd_path" not in captured[0]
    assert str(prd.resolve()) in captured[0]


def test_worked_example_is_ready(tmp_path: Path) -> None:
    """AC-2: the example the prompt teaches passes the validator it teaches."""
    prompt = resolve_prompt("plan-prompt", repo=tmp_path, home=tmp_path / "home").text
    report = validate_issue(_worked_example_issue(prompt))
    assert report.ready, report.diagnostic()


def test_plan_with_prd_creates_issues_in_repo(
    bd_workspace: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Acceptance #1 + #2: PRD decomposition creates N issues in <repo>/.beads/."""
    _swap_runner(monkeypatch, str(FAKE_CLAUDE_PLAN))

    # Place the PRD outside the workspace to verify FR-014 (no cd-to-PRD bug).
    prd_elsewhere = bd_workspace.parent / "elsewhere" / "prd.md"
    prd_elsewhere.parent.mkdir(parents=True)
    prd_elsewhere.write_text(TINY_PRD.read_text())

    result = runner.invoke(app, ["plan", str(bd_workspace), str(prd_elsewhere)])
    assert result.exit_code == 0, result.stdout + result.stderr

    # 3 issues land in the workspace's .beads/, NOT in the PRD's directory.
    assert not (prd_elsewhere.parent / ".beads").exists(), (
        "FR-014 bug regression: issues created in PRD's directory"
    )

    bd_list = subprocess.run(
        ["bd", "ready", "--json"],
        cwd=str(bd_workspace),
        capture_output=True,
        text=True,
        check=True,
    )
    import json

    ready = json.loads(bd_list.stdout)
    assert len(ready) == 3, f"expected 3 ready issues, got {len(ready)}"


def test_plan_summary_lists_each_new_id(
    bd_workspace: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Acceptance #3: printed summary lists each created id."""
    _swap_runner(monkeypatch, str(FAKE_CLAUDE_PLAN))
    result = runner.invoke(app, ["plan", str(bd_workspace), str(TINY_PRD)])
    assert result.exit_code == 0
    # Summary includes 3 ids; each should match the prefix-id pattern.
    assert "plan created 3 issue(s)" in _plain(result.stdout)
    assert result.stdout.count("fixture-") >= 3


def test_plan_no_prd_runs_idea_expansion(
    bd_workspace: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Acceptance #4: no-args plan runs interactive idea flow."""
    # Use the same fake-claude-plan which creates 3 dummy issues — proves the
    # no-args path also reaches the claude runner.
    _swap_runner(monkeypatch, str(FAKE_CLAUDE_PLAN))
    result = runner.invoke(app, ["plan", str(bd_workspace)])
    assert result.exit_code == 0
    assert "plan created" in result.stdout


def test_plan_zero_issues_exits_one(
    bd_workspace: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """ortus-jke7: a claude exit-0 that created nothing must not read as success.

    The failure that motivated this: every Bash call inside the decomposition
    session died on a sandbox EPERM, so no `bd create` ran, yet claude exited 0
    and `ortus plan` reported done — the zero-issue outcome was invisible.
    """
    _swap_runner(monkeypatch, str(FAKE_CLAUDE_NOOP))
    result = runner.invoke(app, ["plan", str(bd_workspace), str(TINY_PRD)])
    assert result.exit_code == 1, result.stdout + result.stderr
    combined = result.stdout + result.stderr
    assert "no issues" in combined
    # The message must point at the log so the real cause is one `cat` away.
    assert "plan-" in combined and ".log" in combined


def test_zero_issue_message_survives_a_wrapped_log_path(
    capsys: pytest.CaptureFixture[str],
) -> None:
    """ortus-v8qt: the pointer above stays matchable however long the path is.

    The parallel runner puts a `popen-gwN` segment in every temporary path,
    which on a narrow console moves Rich's line break inside
    `plan-<stamp>.log` and leaves the test above asserting on a token that is
    no longer there. The control render at 80 columns pins that this path is
    long enough to be split, so this guard cannot pass vacuously if the
    session-wide console width is ever taken away.
    """
    log_path = (
        "/tmp/pytest-of-user/pytest-0/popen-gw3/"
        "test_plan_zero_issues_exits_one0/logs/plan-20260925-101038.log"
    )
    # The shape plan() emits when the decomposition session created nothing.
    message = (
        "plan produced no issues; the decomposition session exited 0 but "
        f"created nothing. Inspect {log_path} for failed tool calls."
    )

    output.error(message)
    rendered = _plain(capsys.readouterr().err)
    assert "plan-" in rendered and ".log" in rendered
    assert log_path in rendered

    narrow = io.StringIO()
    Console(file=narrow, width=80).print(message)
    assert "plan-" not in narrow.getvalue()


def test_plan_unready_leaf_fails_immediately(
    bd_workspace: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Unready new issues fail plan after validate; no second planning spawn."""
    planner, calls = _planner_factory(bd_workspace)
    monkeypatch.setattr(plan_mod, "_make_runner", lambda: planner())
    result = runner.invoke(app, ["plan", str(bd_workspace), str(TINY_PRD)])
    assert result.exit_code == 1, result.stdout + result.stderr
    assert len(calls) == 1
    assert "READINESS REPAIR PASS" not in calls[0]
    combined = result.stdout + result.stderr
    assert "readiness:" in combined
    assert "plan left executable issues incomplete" in combined
    # The pointer names the exact preview command, so the repair can be
    # checked without another plan or a grind claim. Squashed, because Rich
    # wraps a long path across lines on a narrow console.
    squashed = re.sub(r"\s+", "", _plain(combined))
    assert re.sub(r"\s+", "", f"ortus validate {bd_workspace}") in squashed
    assert "single repair pass" not in combined
    assert "repairing incomplete" not in combined


def test_plan_unready_leaf_does_not_spawn_repair(
    bd_workspace: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    planner, calls = _planner_factory(bd_workspace)
    monkeypatch.setattr(plan_mod, "_make_runner", lambda: planner())
    result = runner.invoke(app, ["plan", str(bd_workspace), str(TINY_PRD)])
    assert result.exit_code == 1
    assert len(calls) == 1
    listed = subprocess.run(
        ["bd", "list", "--status", "open", "--json"],
        cwd=bd_workspace,
        check=True,
        capture_output=True,
        text=True,
    ).stdout
    import json

    issues = json.loads(listed)
    assert len(issues) == 1
    assert issues[0]["title"] == "incomplete leaf"


def test_plan_unready_does_not_create_replacements(
    bd_workspace: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    planner, calls = _planner_factory(bd_workspace)
    monkeypatch.setattr(plan_mod, "_make_runner", lambda: planner())
    result = runner.invoke(app, ["plan", str(bd_workspace), str(TINY_PRD)])
    assert result.exit_code == 1
    assert len(calls) == 1
    listed = subprocess.run(
        ["bd", "list", "--json"],
        cwd=bd_workspace,
        check=True,
        capture_output=True,
        text=True,
    ).stdout
    import json

    titles = [issue["title"] for issue in json.loads(listed)]
    assert titles == ["incomplete leaf"]


def test_plan_epic_only_decomposition_needs_no_repair(
    bd_workspace: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    calls = 0

    class EpicPlanner:
        def run(self, prompt: str, *, log_path: Path, **kwargs: object) -> int:
            nonlocal calls
            calls += 1
            log_path.parent.mkdir(parents=True, exist_ok=True)
            log_path.touch()
            subprocess.run(
                [
                    "bd",
                    "create",
                    "--silent",
                    "--title",
                    "broad container",
                    "--type",
                    "epic",
                ],
                cwd=bd_workspace,
                check=True,
                capture_output=True,
            )
            return 0

    monkeypatch.setattr(plan_mod, "_make_runner", lambda: EpicPlanner())
    result = runner.invoke(app, ["plan", str(bd_workspace), str(TINY_PRD)])
    assert result.exit_code == 0, result.stdout + result.stderr
    assert calls == 1


def test_plan_missing_prd_exits_one(bd_workspace: Path) -> None:
    result = runner.invoke(app, ["plan", str(bd_workspace), "/nonexistent/path.md"])
    assert result.exit_code == 1
    assert "PRD not found" in result.stderr or "PRD not found" in result.stdout


def test_plan_fr003_no_beads(tmp_path: Path) -> None:
    """FR-003 still enforced by plan."""
    bogus = tmp_path / "no-beads"
    bogus.mkdir()
    result = runner.invoke(app, ["plan", str(bogus)])
    assert result.exit_code == 1


def test_plan_single_prd_arg_from_workspace_pwd(
    bd_workspace: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """ortus-v1w2: `ortus plan <prd>` from inside a workspace defaults repo to PWD."""
    _swap_runner(monkeypatch, str(FAKE_CLAUDE_PLAN))
    monkeypatch.chdir(bd_workspace)
    result = runner.invoke(app, ["plan", str(TINY_PRD)])
    assert result.exit_code == 0, result.stdout + result.stderr
    assert "no .beads/" not in result.stderr
    assert "plan created" in result.stdout


def test_plan_missing_repo_error_names_path(tmp_path: Path) -> None:
    """ortus-v1w2 Part B: error message surfaces the actual path that was checked."""
    bogus = tmp_path / "no-such-dir"
    # Don't create it — we want the lookup to fail. The repo positional comes
    # first, then the PRD; the error should still name `bogus`.
    fake_prd = tmp_path / "prd.md"
    fake_prd.write_text("# tiny prd\n")
    result = runner.invoke(app, ["plan", str(bogus), str(fake_prd)])
    assert result.exit_code == 1
    # Error names the resolved path AND echoes what the operator passed.
    assert str(bogus.resolve()) in result.stderr
    assert str(bogus) in result.stderr  # the "(resolved from: ...)" annotation


def test_plan_emits_progress_lines(
    bd_workspace: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Acceptance for ortus-s60a: plan emits timestamped `<phase>` lines to
    stderr (the `[ortus plan]` tag was dropped in ortus-kawu)."""
    _swap_runner(monkeypatch, str(FAKE_CLAUDE_PLAN))
    result = runner.invoke(app, ["plan", str(bd_workspace), str(TINY_PRD)])
    assert result.exit_code == 0, result.stdout + result.stderr
    assert "[ortus plan]" not in result.stderr
    assert "reading PRD" in result.stderr
    assert re.search(
        r"^\[[\d\-: ]+\] done \(", _plain(result.stderr), re.M
    ), result.stderr


def test_plan_writes_timestamped_log(
    bd_workspace: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """ortus-emxo: plan writes plan-<ts>.log so tail picks it up and history is preserved."""
    _swap_runner(monkeypatch, str(FAKE_CLAUDE_PLAN))
    result = runner.invoke(app, ["plan", str(bd_workspace), str(TINY_PRD)])
    assert result.exit_code == 0, result.stdout + result.stderr

    matches = sorted((bd_workspace / "logs").glob("plan-*.log"))
    assert len(matches) == 1, f"expected one plan-*.log, got {matches}"
    # Filename shape: plan-YYYYMMDD-HHMMSS.log (8 digits, dash, 6 digits).
    import re

    assert re.fullmatch(r"plan-\d{8}-\d{6}\.log", matches[0].name), matches[0].name
    # Old fixed-name file must not be created.
    assert not (bd_workspace / "logs" / "plan.log").exists()


# --- one `codegraph sync` before plan's CodeGraph-using worker --------------


class _SyncingCodeGraph:
    def __init__(self, sync: object) -> None:
        self.sync = sync
        self.refreshes = 0

    def probe(self, repo: Path, mode: object, *, backend: str = "claude") -> object:
        from ortus.core.codegraph import CodeGraphProbe

        return CodeGraphProbe(mode, True, True, True)

    def refresh(self, repo: Path, probe: object) -> object:
        self.refreshes += 1
        return self.sync


def test_plan_codegraph_sync_runs_once_before_the_worker(
    bd_workspace: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """AC-4: plan syncs the index once, and before its worker starts."""
    from ortus.core.codegraph import CodeGraphSync

    adapter = _SyncingCodeGraph(CodeGraphSync("fresh", 9, 1))
    seen_at_launch: list[int] = []

    class _Recording(ClaudeRunner):
        def run(self, prompt: str, **kwargs: object) -> int:
            seen_at_launch.append(adapter.refreshes)
            return super().run(prompt, **kwargs)

    monkeypatch.setattr(
        plan_mod, "_make_runner", lambda: _Recording(claude_binary=str(FAKE_CLAUDE_PLAN))
    )
    monkeypatch.setattr(plan_mod, "_make_codegraph", lambda: adapter)
    result = runner.invoke(
        app, ["plan", str(bd_workspace), str(TINY_PRD), "--codegraph", "auto"]
    )
    assert result.exit_code == 0, result.stdout + result.stderr
    assert adapter.refreshes == 1
    assert seen_at_launch == [1]
    assert "CodeGraph sync: fresh, files_changed=1, 9ms" in _plain(result.stderr)


def test_plan_codegraph_sync_failure_under_required_launches_nothing(
    bd_workspace: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """AC-4: a required-mode sync failure refuses before the worker starts."""
    from ortus.core.codegraph import CodeGraphSync

    adapter = _SyncingCodeGraph(
        CodeGraphSync("sync-timeout", 30000, detail="`codegraph sync` timed out after 30s")
    )
    launches: list[str] = []

    class _Never:
        def run(self, prompt: str, **kwargs: object) -> int:
            launches.append(prompt)
            return 0

    monkeypatch.setattr(plan_mod, "_make_runner", lambda: _Never())
    monkeypatch.setattr(plan_mod, "_make_codegraph", lambda: adapter)
    result = runner.invoke(
        app, ["plan", str(bd_workspace), str(TINY_PRD), "--codegraph", "required"]
    )
    combined = "".join(_plain(result.stdout + result.stderr).split())
    assert result.exit_code == 1, result.stdout + result.stderr
    assert launches == []
    assert "timedoutafter30s" in combined
    assert "workerwasnotlaunched" in combined


def test_plan_codegraph_sync_skipped_when_policy_is_off(
    bd_workspace: Path, monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    """AC-4: under `off` plan runs no `codegraph sync`, index or not."""
    from ortus.core import codegraph as codegraph_mod

    (bd_workspace / ".codegraph").mkdir(exist_ok=True)
    marker = tmp_path / "sync-ran"
    cli = tmp_path / "bin" / "codegraph"
    cli.parent.mkdir(parents=True)
    cli.write_text(f"#!/bin/sh\ntouch {marker}\n")
    cli.chmod(0o755)
    monkeypatch.setattr(codegraph_mod, "_codegraph_binary", lambda: str(cli))
    _swap_runner(monkeypatch, str(FAKE_CLAUDE_PLAN))
    result = runner.invoke(
        app, ["plan", str(bd_workspace), str(TINY_PRD), "--codegraph", "off"]
    )
    assert result.exit_code == 0, result.stdout + result.stderr
    assert not marker.exists()
    assert "CodeGraph sync:" not in _plain(result.stderr)
