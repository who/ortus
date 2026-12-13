"""Planner-attached parallel scope: storage round trip, prompt and legacy work."""

from __future__ import annotations

import json
import subprocess
import sys
from pathlib import Path

import pytest

from ortus.commands import plan as plan_mod
from ortus.core.bd import BdClient
from ortus.core.parallel.scope import (
    ScopeAttachError,
    WorkScope,
    attach_scope,
    main,
    parse_scope,
)
from ortus.core.parallel.state import work_revision
from ortus.core.prompts import resolve_prompt
from ortus.core.readiness import validate_issue
from tests.conftest import copy_bd_workspace, run_bd

pytestmark = pytest.mark.integration

_DECLARED = {
    "writes": ["src/new_module.py"],
    "changes": ["src/app.py::App.run"],
    "uses": ["src/app.py::helper"],
    "exclusive": ["db:migrations"],
}


def _repo(tmp_path: Path, kind: str = "epic") -> tuple[Path, tuple[str, ...]]:
    workspace = copy_bd_workspace(tmp_path / "repo", kind)
    (workspace.path / "src").mkdir()
    (workspace.path / "src/app.py").write_text("class App: ...\n", encoding="utf-8")
    return workspace.path, workspace.issues


def test_roundtrip(tmp_path: Path, capsys: pytest.CaptureFixture[str]) -> None:
    repo, (_epic, ready, blocked) = _repo(tmp_path)
    run_bd(repo, "update", "--metadata", '{"team": "core", "nested": {"a": [1]}}', "--", blocked)
    client = BdClient(repo)

    # The dependency edge to `ready` and the parent edge are part of the revision.
    assert main([str(repo), blocked, json.dumps(_DECLARED)]) == 0
    printed = json.loads(capsys.readouterr().out)
    shown = client.show(blocked)
    metadata = shown["metadata"]
    assert metadata["team"] == "core" and metadata["nested"] == {"a": [1]}
    assert metadata["parallel_scope_v1"] == printed
    assert printed["revision"] == work_revision(shown)
    assert parse_scope(repo, shown) == WorkScope(
        solo_reason=None,
        writes=frozenset({"src/new_module.py"}),
        changes=frozenset({"src/app.py::app.run"}),
        uses=frozenset({"src/app.py::helper"}),
        exclusive=frozenset({"db:migrations"}),
    )

    # Identical reattachment is a no-op; a fresh show reproduces the same bytes.
    assert attach_scope(repo, blocked, _DECLARED) == printed
    assert client.show(blocked)["metadata"] == metadata

    # A later edit makes the stored scope stale until it is attached again.
    run_bd(repo, "update", "--add-label", "later", "--", blocked)
    assert parse_scope(repo, client.show(blocked)).solo_reason == "stale"
    rebound = attach_scope(repo, blocked, _DECLARED)
    assert rebound["revision"] != printed["revision"]
    assert parse_scope(repo, client.show(blocked)).solo_reason is None
    assert client.show(blocked)["metadata"]["team"] == "core"

    # Refusals write nothing.
    before = client.show(ready).get("metadata")
    for declared in (
        dict(_DECLARED, writes=["../escape"]),
        dict(_DECLARED, revision="0" * 64),
        {"writes": ["src/x.py"]},
        {"writes": [], "changes": [], "uses": [], "exclusive": []},
    ):
        with pytest.raises(ScopeAttachError):
            attach_scope(repo, ready, declared)
    assert client.show(ready).get("metadata") == before
    assert main([str(repo), ready, "not json"]) == 1
    assert main([str(repo), ready]) == 2

    # The documented module invocation works as a real subprocess.
    result = subprocess.run(
        [sys.executable, "-m", "ortus.core.parallel.scope", str(repo), ready, json.dumps(_DECLARED)],
        capture_output=True,
        text=True,
        check=False,
    )
    assert result.returncode == 0, result.stderr
    assert "attaching parallel_scope_v1" in result.stderr
    assert parse_scope(repo, client.show(ready)).solo_reason is None


def test_prompt(tmp_path: Path) -> None:
    home = tmp_path / "home"
    prompt = resolve_prompt("plan-prompt", repo=tmp_path, home=home).text
    for name in ("`writes`", "`changes`", "`uses`", "`exclusive`"):
        assert name in prompt
    assert "python -m ortus.core.parallel.scope" in prompt
    assert "**Unknown scope:**" in prompt and "omit the forecast" in prompt
    assert "**Bind after dependencies:**" in prompt
    assert "including any repair pass" in prompt
    assert "**Later attachment:**" in prompt
    # The forecast is taught as optional beside the readiness v1 gate.
    assert "readiness schema v1 never requires it" in prompt
    assert prompt.index("Optional parallel scope") < prompt.index(
        "End the turn after the complete issue graph exists"
    )

    # The example command carries a forecast the validator accepts.
    line = next(
        row for row in prompt.splitlines() if "ortus.core.parallel.scope" in row and "{" in row
    )
    declared = json.loads(line[line.index("'") + 1 : line.rindex("'")])
    repo = tmp_path / "example"
    (repo / "src/example").mkdir(parents=True)
    issue = {"id": "x-1", "title": "t", "issue_type": "task", "priority": 2}
    scoped = dict(issue, metadata={"parallel_scope_v1": {"revision": work_revision(issue), **declared}})
    assert parse_scope(repo, scoped).solo_reason is None

    # Prompt precedence is untouched: a repo override wins verbatim.
    override = tmp_path / ".ortus" / "prompts" / "plan-prompt.md"
    override.parent.mkdir(parents=True)
    override.write_text("custom planner\n$readiness_spec\n", encoding="utf-8")
    replaced = resolve_prompt("plan-prompt", repo=tmp_path, home=home)
    assert replaced.source == "repo"
    assert "parallel_scope_v1" not in replaced.text and "ortus.core.parallel.scope" not in replaced.text


def test_legacy(tmp_path: Path) -> None:
    repo, issues = _repo(tmp_path, "leaf")
    client = BdClient(repo)
    shown = client.show(issues[0])
    assert not shown.get("metadata")
    assert validate_issue(shown).ready
    assert parse_scope(repo, shown) == WorkScope("missing")
    assert all(report.ready for report in plan_mod._issue_reports(client, list(issues)))
    assert [row["id"] for row in client.list_ready()] == list(issues)

    # Attaching scope leaves readiness and selection exactly as they were.
    attach_scope(repo, issues[0], _DECLARED)
    scoped = client.show(issues[0])
    assert validate_issue(scoped) == validate_issue(shown)
    assert [row["id"] for row in client.list_ready()] == list(issues)

    # A legacy override without the scope section still renders the plan prompt.
    override = repo / ".ortus" / "prompts" / "plan-prompt.md"
    override.parent.mkdir(parents=True)
    override.write_text("legacy planner for $prd_path\n$readiness_spec\n", encoding="utf-8")
    rendered = plan_mod._plan_prompt(repo)
    assert rendered.startswith("legacy planner for $prd_path")
    assert "ortus.core.parallel.scope" not in rendered
