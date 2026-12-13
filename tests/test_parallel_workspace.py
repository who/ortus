"""Real local Git clones and an offline CodeGraph CLI fixture."""

from __future__ import annotations

import os
import subprocess
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path

import pytest

from ortus.core.codegraph import CodeGraphMode
from ortus.core.parallel.state import StateError
from ortus.core.parallel.workspace import AttemptWorkspace
from tests.parallel_support import ParallelRig, Tracker, git

pytestmark = pytest.mark.integration


def _claim(rig: ParallelRig, key: str) -> AttemptWorkspace:
    assert isinstance(rig.tracker, Tracker)
    rig.tracker.seed(key)
    attempt = rig.claim(key)
    return AttemptWorkspace(rig.store, attempt.attempt_id)


def test_private_refs(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    with ParallelRig(tmp_path) as rig:
        beads = rig.repo / ".beads"
        beads.mkdir()
        (beads / "issues.jsonl").write_text("tracked\n")
        git(rig.repo, "add", ".beads")
        git(rig.repo, "commit", "-qm", "Export")
        git(rig.repo, "config", "credential.helper", "secret")
        git(rig.repo, "config", "core.hooksPath", ".beads/hooks")
        base = git(rig.repo, "rev-parse", "HEAD")
        first, second = _claim(rig, "one"), _claim(rig, "two")
        git(rig.repo, "commit", "--allow-empty", "-qm", "Later")
        tip = git(rig.repo, "rev-parse", "main")
        with monkeypatch.context() as env:
            env.setenv("GIT_DIR", str(rig.repo / ".git"))
            env.setenv(
                "GIT_ALTERNATE_OBJECT_DIRECTORIES", str(rig.repo / ".git/objects")
            )
            env.setenv("GITHUB_TOKEN", "secret")
            env.setenv("BEADS_DIR", str(beads))
            for workspace in (first, second):
                workspace.allocate(codegraph=CodeGraphMode.OFF)
                assert not workspace.environment.keys() & {
                    "GIT_DIR",
                    "GIT_ALTERNATE_OBJECT_DIRECTORIES",
                    "GITHUB_TOKEN",
                    "BEADS_DIR",
                }
        for workspace in (first, second):
            repo = workspace.checkout
            assert git(repo, "branch", "--show-current") == workspace.branch
            assert git(repo, "rev-parse", "HEAD") == base
            assert not git(repo, "remote")
            assert not (repo / ".git/objects/info/alternates").exists()
            assert not (repo / ".codegraph").exists()
            assert "secret" not in (repo / ".git/config").read_text()
            assert not (repo / ".beads/issues.jsonl").stat().st_mode & 0o222
            assert all(
                p.stat().st_nlink == 1
                for p in (repo / ".git/objects").rglob("*")
                if p.is_file()
            )
            assert (
                subprocess.check_output(
                    ["git", "config", "core.hooksPath"],
                    cwd=repo,
                    env=workspace.environment,
                ).strip()
                == b"/dev/null"
            )

        git(first.checkout, "commit", "--allow-empty", "-qm", "Private")
        oid = git(first.checkout, "rev-parse", "HEAD")
        git(first.checkout, "branch", "-f", "main", oid)
        for other in (second.checkout, rig.repo):
            assert git(other, "rev-parse", "main") == tip
            assert not git(other, "branch", "--list", first.branch)
            with pytest.raises(subprocess.CalledProcessError):
                git(other, "cat-file", "-e", oid)
        assert git(second.checkout, "rev-parse", "HEAD") == base
        assert (beads / "issues.jsonl").read_text() == "tracked\n"


def test_resources(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    cli = tmp_path / "codegraph"
    cli.write_text(
        """#!/usr/bin/env python3
import json, os, sys
from pathlib import Path
repo = Path.cwd()
assert sys.argv[-1] == str(repo)
index = repo / ".codegraph"
if sys.argv[1] == "init":
    index.mkdir()
    (index / "home").write_text(os.environ["HOME"])
else:
    assert sys.argv[1:3] == ["status", "--json"]
    print(json.dumps(dict(initialized=True, projectPath=str(repo), indexPath=str(index))))
"""
    )
    cli.chmod(0o755)
    monkeypatch.setenv("PATH", str(tmp_path) + os.pathsep + os.environ["PATH"])
    with ParallelRig(tmp_path) as rig:
        first, second = _claim(rig, "one"), _claim(rig, "two")
        with ThreadPoolExecutor(max_workers=2) as pool:
            jobs = [
                pool.submit(w.allocate, codegraph=CodeGraphMode.REQUIRED)
                for w in (first, second)
            ]
            for job in jobs:
                job.result()
        with first.test_listener() as (_, a), second.test_listener() as (_, b):
            assert a["ORTUS_TEST_PORT"] != b["ORTUS_TEST_PORT"]
            assert a["ORTUS_TEST_FD"] != b["ORTUS_TEST_FD"]
        for key in (
            "HOME",
            "TMPDIR",
            "XDG_CACHE_HOME",
            "VIRTUAL_ENV",
            "ORTUS_TEST_SOCKET_DIR",
        ):
            assert a[key] != b[key]
            for w in (first, second):
                path = Path(w.environment[key])
                assert path.is_dir() and path.is_relative_to(w.runtime)
                assert not path.is_relative_to(w.checkout)
        for w in (first, second):
            assert (w.checkout / ".codegraph/home").read_text() == w.environment["HOME"]
            assert (w.runtime / "venv/pyvenv.cfg").exists()
            assert w.logs.is_dir() and not w.logs.is_relative_to(w.root)
            assert Path(rig.run.owner(w.attempt_id).current.workspace) == w.root
        assert first.logs != second.logs
        assert not (rig.repo / ".codegraph").exists()

        cli.write_text(
            cli.read_text().replace(
                "indexPath=str(index)", "indexPath=str(repo.parent)"
            )
        )
        broken = _claim(rig, "broken")
        with pytest.raises(StateError, match="wrong CodeGraph"):
            broken.allocate(codegraph=CodeGraphMode.REQUIRED)
        assert broken.checkout.exists() and not (broken.root / "owner").exists()
        assert rig.run.owner(broken.attempt_id).current.phase == "claimed"
        with pytest.raises(FileExistsError):
            broken.allocate(codegraph=CodeGraphMode.OFF)


def _confirm(rig: ParallelRig, key: str) -> None:
    store = rig.store
    oid = rig.run.owner(key).current.base_oid
    run = store.advance(rig.run, key, "launching")
    run = store.advance(run, key, "running", pid=2, pgid=2, start_token="test")
    run = store.advance(run, key, "handed_off", arrival=1, candidate_oid=oid)
    run = store.advance(run, key, "preparing")
    run = store.advance(run, key, "prepared", tested_oid=oid, checks=("passed",))
    for action in ("close", "export", "commit", "tracker", "git", "confirmation"):
        run = store.intent(run, key, action, "intent")
        run = store.receipt(
            run, key, action, "receipt", final_oid=oid if action == "commit" else None
        )


def test_cleanup(tmp_path: Path) -> None:
    with ParallelRig(tmp_path) as rig:
        with pytest.raises(StateError, match="current attempt"):
            AttemptWorkspace(rig.store, "../unknown").allocate(
                codegraph=CodeGraphMode.OFF
            )
        w = _claim(rig, "one")
        w.allocate(codegraph=CodeGraphMode.OFF)
        log = w.logs / "run.log"
        log.write_text("diagnostic")
        with pytest.raises(StateError, match="confirmation"):
            w.cleanup()
        _confirm(rig, w.attempt_id)
        marker = w.root / "owner"
        original = marker.read_bytes()
        marker.unlink()
        with pytest.raises(StateError, match="missing workspace"):
            w.cleanup()
        marker.symlink_to(log)
        with pytest.raises(StateError, match="ownership"):
            w.cleanup()
        marker.unlink()
        marker.write_bytes(b"wrong")
        with pytest.raises(StateError, match="ownership"):
            w.cleanup()
        marker.write_bytes(original)
        saved = w.root.rename(tmp_path / "saved")
        w.root.symlink_to(saved, target_is_directory=True)
        with pytest.raises(StateError, match="unsafe workspace"):
            w.cleanup()
        w.root.unlink()
        saved.rename(w.root)
        (w.runtime / "external").symlink_to(w.logs, target_is_directory=True)
        w.cleanup()
        assert not w.root.exists()
        assert log.read_text() == "diagnostic"
        w.cleanup()
