"""Exclusive commands share one persistent inode across checkout aliases."""

from __future__ import annotations

import json
import multiprocessing
import os
import subprocess
from contextlib import contextmanager
from datetime import datetime
from pathlib import Path
from unittest.mock import patch

import portalocker
import pytest
from typer.testing import CliRunner

from ortus.cli import app
from ortus.core.grind_logic import FlockBusy, FlockError, grind_flock

pytestmark = pytest.mark.integration


@pytest.fixture
def checkouts(tmp_path: Path) -> tuple[Path, Path, Path]:
    main = tmp_path.resolve() / "main checkout"
    linked = tmp_path.resolve() / "linked"
    alias = tmp_path.resolve() / "alias"
    subprocess.run(["git", "init", "-q", str(main)], check=True)
    subprocess.run(
        ["git", "-c", "user.name=test", "-c", "user.email=test@example.org",
         "commit", "-qm", "initial", "--allow-empty"],
        cwd=main, check=True,
    )
    subprocess.run(
        ["git", "worktree", "add", "-q", "--detach", str(linked)],
        cwd=main, check=True,
    )
    (main / ".beads").mkdir()
    (linked / ".beads").mkdir()
    alias.symlink_to(main, target_is_directory=True)
    return main, linked, alias


def _hold(repo, ready, release):
    with grind_flock(repo, operation="dream"):
        ready.set()
        release.wait(timeout=30)


@contextmanager
def _holder(repo: Path):
    ctx = multiprocessing.get_context("spawn")
    ready, release = ctx.Event(), ctx.Event()
    proc = ctx.Process(target=_hold, args=(repo, ready, release))
    proc.start()
    try:
        assert ready.wait(timeout=10)
        yield proc
    finally:
        if proc.is_alive():
            release.set()
            proc.join(timeout=5)
        if proc.is_alive():
            proc.kill()
        proc.join(timeout=5)
        assert not proc.is_alive()


def test_contended_alias(checkouts):
    main, linked, alias = checkouts
    path = main / ".beads" / "ortus.flock"
    with _holder(main) as proc:
        original = path.read_bytes()
        record = json.loads(original)
        assert record["pid"] == proc.pid
        assert record["operation"] == "dream"
        assert record["root"] == str(main)
        assert datetime.fromisoformat(record["started_at"]).tzinfo is not None
        for target in (alias, linked):
            with pytest.raises(FlockBusy) as busy:
                with grind_flock(target, parallel=True):
                    pytest.fail("entered a second coordinator")
            assert busy.value.path == path
            for value in record.values():
                assert str(value) in str(busy.value)

        with (
            patch("ortus.commands.unlock._flock_holder_pids", return_value=[]),
            patch("ortus.commands.unlock._make_bd") as make_bd,
        ):
            result = CliRunner().invoke(
                app, ["unlock", str(linked), "--force", "--revert-claims"]
            )
            assert result.exit_code == 1
            assert "dream" in result.output and str(proc.pid) in result.output
            make_bd.assert_not_called()
        assert path.read_bytes() == original
        assert not (linked / ".beads" / "ortus.flock").exists()

    with pytest.raises(FlockError, match="main checkout"):
        with grind_flock(linked, parallel=True):
            pytest.fail("started parallel grind in a linked checkout")
    with grind_flock(alias, parallel=True) as acquired:
        assert acquired == path


def test_crash_release(checkouts):
    main, linked, alias = checkouts
    path = main / ".beads" / "ortus.flock"
    with _holder(linked) as proc:
        inode = path.stat().st_ino
        original = path.read_bytes()
        proc.kill()
        proc.join(timeout=5)
        assert proc.exitcode is not None and proc.exitcode < 0
    assert path.read_bytes() == original
    with grind_flock(alias) as acquired:
        assert acquired == path and acquired.stat().st_ino == inode
        record = json.loads(path.read_bytes())
        assert record["pid"] == os.getpid()
        assert record["operation"] == "grind"

    result = CliRunner().invoke(app, ["unlock", str(linked)])
    assert result.exit_code == 0
    assert path.stat().st_ino == inode
    assert json.loads(path.read_bytes())["operation"] == "unlock"


@pytest.mark.parametrize("partial", [b"", b'{"pid": 123', b" " * 9000 + b"junk"])
def test_incomplete_holder_reports_path(tmp_path, partial):
    path = tmp_path / ".beads" / "ortus.flock"
    path.parent.mkdir()
    path.write_bytes(partial)
    with portalocker.Lock(str(path), mode="a+b"):
        with pytest.raises(FlockBusy) as busy:
            with grind_flock(tmp_path):
                pytest.fail("ignored kernel lock")
        assert str(path) in str(busy.value)
        assert "pid" not in str(busy.value)
        assert path.read_bytes() == partial
