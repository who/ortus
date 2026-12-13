"""Exercise the coordinator with real session leaders and nested xdist."""

import asyncio
import os
import shlex
import subprocess
import sys
from pathlib import Path

import pytest

from ortus.core.checks import run_checks
from ortus.core.parallel.budget import CpuGate, SuiteBudget, worker_ceiling
from ortus.core.parallel.scope import WorkScope
from tests.test_core_checks import _packet, _repo
from tests.test_parallel_supervise import _until, workers  # noqa: F401

pytestmark = pytest.mark.integration
_SHARED = WorkScope(None)


def test_capacity(workers, monkeypatch):  # noqa: F811 - pytest fixture
    _, supervisor, launch = workers
    budget = supervisor.budget
    assert budget.capacity == 4
    held = launch("sibling")
    other = launch("normal")
    assert budget.available == 0

    async def verify():
        integration = asyncio.create_task(budget.acquire(_SHARED))
        await asyncio.sleep(0)
        assert not integration.done()
        assert _until(lambda: supervisor.poll(other.attempt_id)).outcome == "candidate"
        grant = await asyncio.wait_for(integration, 2)
        assert grant.slots == 2 and budget.available == 0
        (held.runtime / "finish").touch()
        assert _until(lambda: supervisor.poll(held.attempt_id)).outcome == "candidate"
        assert grant.slots == 2 and budget.available == 2
        grant.release()
        first, second, third = await asyncio.gather(
            *(budget.acquire(_SHARED) for _ in range(3))
        )
        assert (first.slots, second.slots, third.slots) == (2, 1, 1)
        for lease in (first, second, third):
            lease.release()
        assert budget.available == 4

    asyncio.run(verify())
    monkeypatch.delattr(os, "sched_getaffinity")
    monkeypatch.setattr(os, "cpu_count", lambda: None)
    single = SuiteBudget()
    assert single.capacity == 1

    async def queue():
        worker = await single.acquire(_SHARED)
        with pytest.raises(asyncio.TimeoutError):
            await asyncio.wait_for(single.acquire(_SHARED), 0.05)
        integration = asyncio.create_task(single.acquire(_SHARED))
        later = asyncio.create_task(single.acquire(_SHARED))
        await asyncio.sleep(0)
        worker.release()
        grant = await asyncio.wait_for(integration, 2)
        assert not later.done()
        grant.release()
        later.cancel()  # Granted, but the task has not resumed yet.
        with pytest.raises(asyncio.CancelledError):
            await later
        assert single.available == 1

    asyncio.run(queue())


def test_nested(tmp_path, monkeypatch):
    monkeypatch.setattr(os, "sched_getaffinity", lambda _: {1, 3}, raising=False)
    budget = SuiteBudget()
    repo = _repo(tmp_path)
    (repo / "conftest.py").write_text(
        "def pytest_xdist_auto_num_workers(config):\n    return 7\n"
    )
    (repo / "test_inner.py").write_text(
        "import os, tempfile\n"
        "def test_count():\n"
        "    assert os.environ['PYTEST_XDIST_WORKER_COUNT'] == '2'\n"
        "    assert os.environ['PYTEST_XDIST_AUTO_NUM_WORKERS'] == '2'\n"
        "    assert os.environ['CARGO_BUILD_JOBS'] == '2'\n"
        "    assert os.environ['OMP_NUM_THREADS'] == '1'\n"
        "    assert tempfile.gettempdir() == os.environ['PYTEST_DEBUG_TEMPROOT']\n"
    )
    subprocess.run(["git", "add", "."], cwd=repo, check=True)
    subprocess.run(["git", "commit", "-qm", "inner suite"], cwd=repo, check=True)
    python = shlex.quote(sys.executable)
    pytest_cli = shlex.quote(str(Path(sys.executable).with_name("pytest")))
    packet = _packet(
        f"- AC-1: `{python} -m pytest -n auto -q`\n"
        f"- AC-2: `{pytest_cli} -n8 -q`\n"
        f"- AC-3: `{python} -m pytest --numprocesses=8 --maxprocesses=0`"
    )

    def verify(lease):
        return run_checks(
            repo,
            packet,
            "HEAD",
            lease=lease,
            timeout_seconds=12,
            sync_command='test "$CMAKE_BUILD_PARALLEL_LEVEL" = 2',
        )

    result = asyncio.run(budget.run(_SHARED, verify))
    assert result.environment is None
    auto, explicit, invalid = result.results
    assert auto.exit_code == 0, auto.output
    assert explicit.exit_code == 0, explicit.output
    assert invalid.exit_code == 4 and "invalid suite worker limit" in invalid.output
    assert budget.available == 2


def test_exclusive(monkeypatch, tmp_path):
    monkeypatch.setattr(os, "sched_getaffinity", lambda _: {0, 1, 2}, raising=False)
    budget = SuiteBudget()
    database = WorkScope(None, exclusive=frozenset({"database"}))
    unknown = WorkScope("missing")

    async def exercise():
        owner = await budget.acquire(database, slots=1)
        other = await budget.acquire(_SHARED, slots=1)
        env = owner.environment(os.environ, tmp_path)
        assert env["TMPDIR"] != other.environment(os.environ, tmp_path)["TMPDIR"]
        proc = await asyncio.create_subprocess_exec(
            sys.executable,
            "-c",
            "import os, sys; print('ready', flush=True); "
            "sys.stdin.read(); os._exit(17)",
            env=env,
            stdin=subprocess.PIPE,
            stdout=subprocess.PIPE,
        )
        try:
            assert await proc.stdout.readline() == b"ready\n"
            waiting = asyncio.create_task(budget.acquire(database, slots=1))
            solo = asyncio.create_task(budget.acquire(unknown, slots=1))
            later = asyncio.create_task(budget.acquire(_SHARED))
            await asyncio.sleep(0)
            assert budget.available == 1 and not waiting.done() and not later.done()
        finally:
            proc.stdin.close()
            await proc.wait()
            owner.release()
        assert proc.returncode == 17
        successor = await asyncio.wait_for(waiting, 2)
        other.release()
        assert not solo.done() and not later.done()
        successor.release()
        isolated = await asyncio.wait_for(solo, 2)
        assert budget.available == 2 and not later.done()
        isolated.release()
        (await asyncio.wait_for(later, 2)).release()

        def crash(lease):
            subprocess.run(
                [sys.executable, "-c", "import os; os._exit(23)"],
                env=lease.environment(os.environ, tmp_path),
                check=True,
            )

        with pytest.raises(subprocess.CalledProcessError):
            await budget.run(database, crash)
        assert budget.available == budget.capacity

    asyncio.run(exercise())


def test_ceiling():
    assert [worker_ceiling(4, jobs) for jobs in (1, 2, 3, 4, 8)] == [4, 2, 1, 1, 1]
    assert worker_ceiling(1, 2) == 1
    with pytest.raises(ValueError):
        worker_ceiling(4, 0)


def test_admissible(monkeypatch):
    monkeypatch.setattr(os, "sched_getaffinity", lambda _: set(range(4)), raising=False)
    budget = SuiteBudget()
    solo = WorkScope("missing")
    named = WorkScope(None, exclusive=frozenset({"db"}))

    async def verify():
        with pytest.raises(ValueError):
            budget.admissible(_SHARED, 0)
        assert budget.admissible(_SHARED, 2) and budget.admissible(solo, 4)
        assert not budget.admissible(_SHARED, 5)
        gate = budget.gate({"a": _SHARED, "s": solo}, 2)
        assert gate == CpuGate(2, frozenset())

        first = await asyncio.wait_for(budget.acquire(named, slots=2), 2)
        assert budget.admissible(_SHARED, 2)
        assert not budget.admissible(solo, 1)
        assert not budget.admissible(named, 1)
        assert budget.gate({"a": _SHARED, "s": solo, "n": named}, 2) == CpuGate(
            1, frozenset({"s", "n"})
        )
        # Whatever admissible accepts, acquire grants without a poll.
        second = await asyncio.wait_for(budget.acquire(_SHARED, slots=2), 2)
        assert second.slots == 2
        assert not budget.admissible(_SHARED, 1)
        assert budget.gate({"a": _SHARED}, 2) == CpuGate(0, frozenset({"a"}))

        # A queued integration request at the FIFO head refuses every worker.
        queued = asyncio.create_task(budget.acquire(_SHARED))
        await asyncio.sleep(0)
        second.release()
        await asyncio.sleep(0)
        assert queued.done()
        integration = queued.result()
        blocked = asyncio.create_task(budget.acquire(_SHARED))
        await asyncio.sleep(0)
        assert not budget.admissible(_SHARED, 1)
        assert budget.gate({"a": _SHARED}, 1).room == 0
        integration.release()
        (await asyncio.wait_for(blocked, 2)).release()
        first.release()
        assert budget.available == 4 and budget.admissible(solo, 4)

        alone = await budget.acquire(solo, slots=1)
        assert not budget.admissible(_SHARED, 1)
        alone.release()

    asyncio.run(verify())


def test_budget_docs():
    text = (Path(__file__).parents[1] / "docs" / "testing.md").read_text()
    section = text.split("**Parallel grind budgets.**", 1)[1].split("\n\n", 1)[0]
    assert "per-worker ceiling" in section
    assert "`max(1, capacity // jobs)`" in section
    assert "reason `cpu`" in section
    assert "until its process group exits" in section
