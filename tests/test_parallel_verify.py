"""Verify the exact combined commit, and void the verdict when the head moves."""

import asyncio
import json
import os
import shlex
import sys
from functools import partial

import pytest

from ortus.core.checks import Confinement
from ortus.core.codegraph import (
    CodeGraphAdapter,
    CodeGraphHealth,
    CodeGraphMode,
    CodeGraphProbe,
)
from ortus.core.parallel import run as parallel_run
from ortus.core.parallel import verify
from ortus.core.parallel.budget import SuiteBudget
from ortus.core.parallel.events import EventLog
from ortus.core.parallel.prepare import index_combined, prepare_candidate
from ortus.core.parallel.publish import EXPORT_PATH, Publisher
from ortus.core.parallel.reconcile import classify_preparation
from ortus.core.parallel.sync import confirm_publication
from ortus.core.parallel.workspace import AttemptWorkspace
from ortus.core.parallel.scope import WorkScope
from ortus.core.parallel.verify import affected_commands, verify_combined
from tests.parallel_support import git
from tests import test_parallel_prepare as preparation
from tests.test_parallel_prepare import _candidate, _edit, _forecast, _upstream
from tests.test_parallel_publish import _export, _guarded

pytestmark = pytest.mark.integration
rig = preparation.rig

_OFF = CodeGraphProbe(CodeGraphMode.OFF, False, False, False)
# Proves every command ran through the confinement rather than on the host.
_CONFINED = Confinement(("env", "ORTUS_CONFINED=1"), dict(os.environ))
_PYTEST = f"{shlex.quote(sys.executable)} -m pytest"
_TARGET = "dolt://tracker.example.invalid/ortus"


def _criteria(checks: str, observable: str, targeted: str = "") -> str:
    text = (
        f"## Observable criteria\n{observable}\n\n## Criterion checks\n{checks}\n"
    )
    if targeted:
        text += f"\n## Targeted tests\n`{targeted}`\n"
    return text


def _prepared(rig, files, acceptance):
    _edit(rig, "one", acceptance_criteria=acceptance)
    _forecast(rig, sorted(files))
    claims, _, receipt = _candidate(rig, files)
    return claims, receipt


def _prepare(claims, rig, receipt):
    result = prepare_candidate(claims, rig.run_id, receipt)
    assert result.outcome == "prepared", result.reason
    return result.candidate


def _verify(claims, rig, prepared, **options):
    options.setdefault("confinement", _CONFINED)
    options.setdefault("codegraph", _OFF)
    leases = []

    def suite(lease):
        leases.append(lease)
        return verify_combined(
            claims, rig.run_id, prepared, lease=lease, timeout_seconds=60, **options
        )

    budget = SuiteBudget()
    result = asyncio.run(budget.run(WorkScope(None), suite))
    assert budget.available == budget.capacity
    return result, leases


_SEMANTIC = _criteria(
    '- AC-1 `test "$ORTUS_CONFINED" = 1 && sh check.sh`',
    "- AC-1 The second shared line still reads two.",
)


def test_combined(rig, tmp_path):
    files = {"check.sh": "grep -qx two shared\n"}
    claims, receipt = _prepared(rig, files, _SEMANTIC)
    clean = _prepare(claims, rig, receipt)
    result, _ = _verify(claims, rig, clean)
    assert result.verdict == "passed", result.reason
    assert result.combined_oid == clean.combined_oid
    assert result.head_oid == clean.parent_oid

    # Upstream rewrites a line the candidate never touched: the patch still
    # applies cleanly, but the combined tree breaks the criterion.
    head = _upstream(rig, tmp_path, "shared", "one\nTWO\nthree\n")
    merged = _prepare(claims, rig, receipt)
    assert merged.parent_oid == head
    result, _ = _verify(claims, rig, merged)
    assert result.verdict == "failed" and not result.passed
    assert "AC-1" in result.reason
    (record,) = result.criteria.results
    assert record.verdict == "fail" and record.exit_code == 1
    evidence = json.loads(result.evidence.read_text())
    assert evidence["combined_oid"] == merged.combined_oid
    assert evidence["parent_oid"] == head
    assert evidence["verdict"] == "failed"
    assert evidence["commands"] == ['test "$ORTUS_CONFINED" = 1 && sh check.sh']
    assert not result.evidence.stat().st_mode & 0o222


def test_head_move(rig, tmp_path):
    files = {"check.sh": "grep -qx two shared\n"}
    claims, receipt = _prepared(rig, files, _SEMANTIC)
    earlier = _prepare(claims, rig, receipt)
    assert _verify(claims, rig, earlier)[0].passed

    # Origin advances after preparation: the earlier pass is void.
    _upstream(rig, tmp_path, "unrelated", "upstream\n")
    stale, _ = _verify(claims, rig, earlier)
    assert stale.verdict == "stale" and not stale.passed
    assert "moved" in stale.reason
    assert json.loads(stale.evidence.read_text())["verdict"] == "stale"

    # The local branch advancing past origin voids it too.
    fresh = _prepare(claims, rig, receipt)
    assert _verify(claims, rig, fresh)[0].passed
    git(rig.repo, "pull", "-q", "--ff-only", "origin", "main")
    git(rig.repo, "commit", "--allow-empty", "-qm", "Local work")
    assert _verify(claims, rig, fresh)[0].verdict == "stale"

    # Preparation and every check, run anew on the newest head, pass.
    again = _prepare(claims, rig, receipt)
    assert again.parent_oid == git(rig.repo, "rev-parse", "HEAD")
    assert _verify(claims, rig, again)[0].passed


_INNER_CONFTEST = (
    "def pytest_addoption(parser):\n"
    "    parser.addoption('--test-timeout', default=None)\n"
)
_INNER_TEST = (
    "import os\n"
    "def test_leased(request):\n"
    "    assert os.environ['ORTUS_CONFINED'] == '1'\n"
    "    assert int(os.environ['ORTUS_SUITE_SLOTS']) >= 1\n"
    "    if request.config.getoption('numprocesses', None):\n"
    "        assert os.environ['PYTEST_XDIST_WORKER_COUNT']\n"
)


def test_policy(rig, tmp_path):
    files = {
        "feature": "new\n",
        "conftest.py": _INNER_CONFTEST,
        "tests/test_feature.py": _INNER_TEST,
    }
    targeted = f"{_PYTEST} tests/test_feature.py -q -p no:cacheprovider"
    acceptance = _criteria(
        '- AC-1 `grep -qx new feature && test -n "$ORTUS_SUITE_SLOTS"`',
        "- AC-1 (proves-new) The feature file exists.",
        targeted,
    )
    claims, receipt = _prepared(rig, files, acceptance)
    prepared = _prepare(claims, rig, receipt)
    result, leases = _verify(claims, rig, prepared, pytest=_PYTEST)
    assert result.verdict == "passed", (result.reason, result.suites)
    assert len(leases) == 1

    # The tagged criterion ran on the parent too: it failed there.
    (record,) = result.criteria.results
    assert record.kind == "proves-new" and record.verdict == "pass"
    assert record.base_exit_code != 0 and record.exit_code == 0
    affected = f"{_PYTEST} tests/test_feature.py -n auto --test-timeout=180"
    assert [(s.label, s.command) for s in result.suites] == [
        ("targeted", targeted),
        ("affected", affected),
    ]
    assert all(s.exit_code == 0 for s in result.suites)
    assert result.commands[1:] == (targeted, affected)

    # Shared core never narrows below the full hermetic group or its flags.
    assert affected_commands(tmp_path, ["src/ortus/core/x.py", "a.md"]) == (
        "uv run pytest -m 'fast or integration' -n auto --test-timeout=180",
    )
    assert affected_commands(tmp_path, ["docs/a.md"]) == ()

    # Prototype verification is incompatible; required CodeGraph is enforced.
    prototype, _ = _verify(claims, rig, prepared, mode="prototype")
    assert prototype.verdict == "incompatible" and prototype.criteria is None
    missing = CodeGraphProbe(CodeGraphMode.REQUIRED, False, False, False, "no index")
    blind, _ = _verify(claims, rig, prepared, codegraph=missing)
    assert blind.verdict == "infrastructure" and "no index" in blind.reason

    # A program the confinement cannot start fails closed, blaming no one.
    bare = Confinement(_CONFINED.prefix, {**os.environ, "PATH": str(tmp_path)})
    unavailable, _ = _verify(claims, rig, prepared, confinement=bare)
    assert unavailable.verdict == "infrastructure"
    assert "unavailable programs" in unavailable.reason


_INDEXING_CLI = """#!/usr/bin/env python3
import json, os, sys
from pathlib import Path
repo = Path.cwd()
assert sys.argv[-1] == str(repo)
index = repo / ".codegraph"
with open(os.environ["INDEX_LOG"], "a") as log:
    log.write(f"{sys.argv[1]} {repo}\\n")
if sys.argv[1] == "init":
    index.mkdir()
    (index / "graph.db").write_text("symbols")
elif sys.argv[1] == "status":
    print(json.dumps(dict(initialized=True, projectPath=str(repo), indexPath=str(index))))
"""


def _indexing_cli(tmp_path, monkeypatch, source=_INDEXING_CLI):
    bin_dir = tmp_path / "bin"
    bin_dir.mkdir()
    cli = bin_dir / "codegraph"
    cli.write_text(source)
    cli.chmod(0o755)
    log = tmp_path / "index.log"
    log.touch()
    monkeypatch.setenv("INDEX_LOG", str(log))
    monkeypatch.setenv("PATH", str(bin_dir) + os.pathsep + os.environ["PATH"])
    return log


def test_combined_index_prepare(rig, tmp_path, monkeypatch):
    """Preparation indexes the combined checkout and leaves its tree untouched."""
    log = _indexing_cli(tmp_path, monkeypatch)
    files = {"check.sh": "grep -qx two shared\n"}
    claims, receipt = _prepared(rig, files, _SEMANTIC)
    plain = _prepare(claims, rig, receipt)
    assert not (plain.checkout / ".codegraph").exists()
    result = prepare_candidate(
        claims, rig.run_id, receipt, codegraph=CodeGraphMode.REQUIRED
    )
    assert result.outcome == "prepared", result.reason
    indexed = result.candidate
    assert (indexed.checkout / ".codegraph").is_dir()
    assert f"init {indexed.checkout}" in log.read_text()
    assert indexed.tree_oid == plain.tree_oid
    assert not git(indexed.checkout, "status", "--porcelain", "--untracked-files=all")
    listed = git(indexed.checkout, "ls-tree", "-r", "--name-only", indexed.combined_oid)
    assert ".codegraph" not in listed

    # A second pass over the same checkout reuses its valid index.
    index_combined(indexed.checkout, CodeGraphMode.REQUIRED)
    assert f"sync {indexed.checkout}" in log.read_text()


def test_combined_index_failure(rig, tmp_path, monkeypatch):
    """A refused index build stops preparation with the real error text."""
    _indexing_cli(
        tmp_path, monkeypatch, "#!/bin/sh\necho 'index build refused' >&2\nexit 1\n"
    )
    claims, receipt = _prepared(rig, {"check.sh": "true\n"}, _SEMANTIC)
    result = prepare_candidate(
        claims, rig.run_id, receipt, codegraph=CodeGraphMode.REQUIRED
    )
    assert result.outcome == "stop"
    assert "index build refused" in result.reason
    failure = classify_preparation(result)
    assert failure is not None and failure.kind == "infrastructure"
    ws = AttemptWorkspace(rig.store, receipt.assignment.attempt_id)
    assert not list(ws.root.glob("combined-*"))


def test_combined_index_confirms(rig, tmp_path, monkeypatch):
    """Production jobs=2 integration confirms a bead under required CodeGraph."""
    log = _indexing_cli(tmp_path, monkeypatch)
    _guarded(rig, monkeypatch)
    monkeypatch.setattr(
        CodeGraphAdapter, "health_check", lambda self, *a, **k: CodeGraphHealth(True)
    )
    monkeypatch.setattr(verify, "_sandboxed", lambda workspace: _CONFINED)
    monkeypatch.setattr(
        parallel_run, "Publisher", partial(Publisher, export=_export(rig))
    )

    def push(repo):
        rig.tracker.sync("one")
        return ""

    monkeypatch.setattr(
        parallel_run,
        "confirm_publication",
        partial(confirm_publication, push=push, target=lambda repo: _TARGET),
    )
    (rig.repo / ".beads").mkdir()
    (rig.repo / EXPORT_PATH).write_text("{}\n", encoding="utf-8")
    git(rig.repo, "add", "--", EXPORT_PATH)
    git(rig.repo, "commit", "-qm", "Seed the tracker export")
    git(rig.repo, "push", "-q", "origin", "main")
    files = {"check.sh": "grep -qx two shared\n"}
    claims, receipt = _prepared(rig, files, _SEMANTIC)
    settings = parallel_run.Settings(None, CodeGraphMode.REQUIRED, 0.0, jobs=2)
    services = parallel_run.production_services(rig.repo, rig.tracker, settings)
    built = services(claims, rig.run_id, EventLog(tmp_path / "grind.log", run=rig.run_id))
    outcome = asyncio.run(built.integrate(receipt))
    assert outcome == "confirmed", rig.run.claims[0].current
    assert "init " in log.read_text()
    assert rig.tracker.show("one")["status"] == "closed"
    published = git(rig.repo, "ls-tree", "-r", "--name-only", "main")
    assert "check.sh" in published.split()
    assert ".codegraph" not in published
