"""Real session leaders and process groups, with a local stand-in for the sandbox."""

import asyncio
import os
import signal
import sys
import time
from contextlib import nullcontext
from dataclasses import replace

import psutil
import pytest

from ortus.core.codegraph import (
    CodeGraphAdapter,
    CodeGraphMode,
    CodeGraphProbe,
    CodeGraphSync,
)
from ortus.core.parallel.budget import worker_ceiling
from ortus.core.parallel.claims import ClaimManager
from ortus.core.parallel.isolation import WorkerSandbox
from ortus.core.parallel.run import Settings, _SupervisedWorkers
from ortus.core.parallel.scope import WorkScope
from ortus.core.parallel.transport import RelaySettings
from ortus.core.parallel.worker import AttemptSupervisor, matches_process
from ortus.core.parallel.workspace import AttemptWorkspace
from ortus.core.profiles import AgentProfile, Phase
from tests.parallel_support import ParallelRig

pytestmark = pytest.mark.integration

_WORKER = """
import json, os, signal, sys, time
from pathlib import Path

root = Path.cwd().parent
spec = json.loads((root / "spec.json").read_text())
assignment = spec["assignment"]
runtime = root / "runtime"
issue = assignment["issue_id"]
assert sys.argv[1:3] == ["claude", "-p"]
assert sys.argv[sys.argv.index("--model")+1] == "private-model"
assert os.environ["PYTEST_XDIST_AUTO_NUM_WORKERS"] == "2"
print(issue, file=sys.stderr, flush=True)
(runtime / "started").write_text(str(os.getpid()))
if issue == "hang":
    if os.fork() == 0:
        signal.signal(signal.SIGTERM, signal.SIG_IGN)
        (runtime / "descendant").write_text(str(os.getpid()))
        time.sleep(30)
        os._exit(1)
    sys.exit(0)
if issue == "sibling":
    while not (runtime / "finish").exists():
        time.sleep(0.01)
if issue in ("handshake", "wrong_tool"):
    config = json.loads(sys.argv[sys.argv.index("--mcp-config")+1])
    server = config["mcpServers"]["codegraph"]
    assert server["args"][3] == str(Path.cwd())
    assert Path(server["command"]).is_relative_to(runtime)
    use = dict(type="tool_use", name="mcp__codegraph__codegraph_node",
               id="node", input={"symbol": "Executor"})
    if issue == "wrong_tool":
        use["name"] = "mcp__codegraph__codegraph_explore"
    hit = dict(type="tool_result", tool_use_id="node", content="class Executor")
    for role, part in (("assistant", use), ("user", hit)):
        print(json.dumps(dict(type=role, message=dict(content=[part]))))
if issue == "stale":
    assignment["epoch"] += 1
result = dict(assignment=assignment, outcome="candidate", candidate_oid="b"*40,
              checked_oid="b"*40,
              checks=[dict(row, exit_code=0) for row in spec["verification"]["checks"]],
              changed_paths={"src/demo.py": "implement preview"}, diagnostics="")
tmp = runtime / "tmp.json"
tmp.write_text(json.dumps(result))
tmp.rename(runtime / "result.json")
"""


def _until(probe):
    end = time.monotonic() + 5
    while time.monotonic() < end:
        if value := probe():
            return value
        time.sleep(0.01)
    pytest.fail("worker did not reach the expected boundary")


@pytest.fixture
def workers(tmp_path, monkeypatch):
    with ParallelRig(tmp_path, origin=False) as rig:
        monkeypatch.setattr(rig.tracker, "no_snapshot", nullcontext, raising=False)
        manager = ClaimManager(rig.store, rig.tracker)
        # These process-lifetime tests deliberately overlap two independent workers.
        monkeypatch.setattr(os, "sched_getaffinity", lambda _: set(range(4)), raising=False)
        monkeypatch.setattr(
            "ortus.core.parallel.worker.parse_scope", lambda *_: WorkScope(None)
        )
        supervisor = AttemptSupervisor(manager, rig.run_id, clock=rig.clock)
        processes = []
        real_start = WorkerSandbox.start_gated

        async def start(self, *args, **kwargs):
            proc = await real_start(self, *args, **kwargs)
            processes.append(proc)
            return proc

        async def check(self, profile):
            assert profile[1]["PYTEST_XDIST_AUTO_NUM_WORKERS"] == "2"
            assert rig.run.owner(self.workspace.attempt_id).current.phase == "launching"

        monkeypatch.setattr(WorkerSandbox, "start_gated", start)
        monkeypatch.setattr(WorkerSandbox, "_check", check)
        monkeypatch.setattr(
            WorkerSandbox,
            "_profile",
            lambda self: (
                [sys.executable, "-IS", "-c", _WORKER],
                self.workspace.environment,
            ),
        )

        def launch(issue, timeout=0, mode=CodeGraphMode.OFF, *, refused=False):
            rig.tracker.seed(issue)
            claim = manager.claim(rig.run, rig.tracker.show(issue), base_oid="a" * 40)
            ws = AttemptWorkspace(rig.store, claim.attempt_id)
            ws.runtime.mkdir(parents=True)
            ws.checkout.mkdir()
            ws.logs.mkdir()
            if mode is not CodeGraphMode.OFF:
                (ws.checkout / ".codegraph").mkdir()
            event = asyncio.run(
                supervisor.launch(
                    ws.attempt_id,
                    RelaySettings("private"),
                    profile=AgentProfile(
                        "claude", Phase.IMPLEMENT, model="private-model"
                    ),
                    slots=2,
                    codegraph=mode,
                    timeout=timeout,
                )
            )
            if refused:
                assert event and event.outcome == "failure"
            else:
                assert event is None
            return ws

        try:
            yield rig, supervisor, launch
        finally:
            for proc in processes:
                if proc.returncode is None:
                    try:
                        os.killpg(proc.pid, signal.SIGKILL)
                    except ProcessLookupError:
                        pass
                    proc.wait(timeout=3)


@pytest.mark.parametrize("interrupt", [False, True])
def test_timeout(workers, interrupt):
    rig, supervisor, launch = workers
    hung = launch("hang", timeout=3)
    sibling = launch("sibling")
    other = sibling.attempt_id
    key = hung.attempt_id
    child = hung.runtime / "descendant"
    _until(lambda: child.exists() and child.stat().st_size)
    pid = int(child.read_text())
    leader = rig.run.owner(key).current.pid
    _until(lambda: psutil.Process(leader).status() == psutil.STATUS_ZOMBIE)
    assert os.getpgid(pid) == leader
    rig.tracker.seed("elsewhere")
    rig.tracker.external("elsewhere", "closed", "other")
    assert supervisor.poll(key) is None
    rig.clock.advance(3)
    assert supervisor.poll(key) is None
    assert rig.run.owner(key).current.stop_reason == "timeout"
    rig.clock.advance(1.9)
    assert supervisor.poll(key) is None
    assert psutil.Process(pid).status() != psutil.STATUS_ZOMBIE
    assert supervisor.poll(other) is None
    if interrupt:
        supervisor.stop_all()
        assert rig.run.owner(other).current.stop_reason == "interrupted"
    else:
        (sibling.runtime / "finish").touch()
    event = _until(lambda: supervisor.poll(other))
    if interrupt:
        assert event.outcome == "interrupted" and event.result is None
        assert rig.run.owner(other).current.phase == "running"
        assert sibling.checkout.exists()
    else:
        assert event.outcome == "candidate"
        assert event.result.assignment.attempt_id == other
        assert rig.run.owner(other).current.phase == "handed_off"
    rig.clock.advance(0.2)
    failed = _until(lambda: supervisor.poll(key))
    assert failed.reason == "timeout" and failed.result is None
    assert rig.run.owner(key).current.phase == "parked"
    assert (
        not psutil.pid_exists(pid)
        or psutil.Process(pid).status() == psutil.STATUS_ZOMBIE
    )
    assert (hung.logs / "stderr.log").read_text().strip() == "hang"


def test_identity(workers, monkeypatch):
    rig, supervisor, launch = workers
    stale = launch("stale")
    event = _until(lambda: supervisor.poll(stale.attempt_id))
    assert event.result is None and "stale" in event.reason

    advance = rig.store.advance
    receipts = []

    def observe(run, key, phase, **kwargs):
        if phase == "running":
            ws = AttemptWorkspace(rig.store, key)
            time.sleep(0.1)  # Give an ungated exec time to expose itself.
            assert not (ws.runtime / "started").exists()
            assert rig.run.owner(key).current.phase == "launching"
            if receipts:
                raise OSError("receipt write refused")
        updated = advance(run, key, phase, **kwargs)
        if phase == "running":
            saved = rig.run.owner(key).current
            assert saved.epoch == 1 and saved.timeout_seconds == 4
            assert matches_process(saved)
            assert not matches_process(replace(saved, start_token="reused"))
            assert not (ws.runtime / "started").exists()
            receipts.append(saved)
        return updated

    monkeypatch.setattr(rig.store, "advance", observe)
    ws = launch("normal", timeout=4)
    event = _until(lambda: supervisor.poll(ws.attempt_id))
    assert event.outcome == "candidate"
    assert receipts[0].pid == int((ws.runtime / "started").read_text())
    aborted = launch("abort", refused=True)
    assert not (aborted.runtime / "started").exists()
    assert (
        "receipt write refused" in rig.run.owner(aborted.attempt_id).current.stop_reason
    )

    async def reassign(self, profile):
        rig.tracker.external("lost", "in_progress", "different-actor")

    monkeypatch.setattr(WorkerSandbox, "_check", reassign)
    lost = launch("lost", refused=True)
    assert not (lost.runtime / "started").exists()
    assert "no longer owned" in rig.run.owner(lost.attempt_id).current.stop_reason


@pytest.mark.parametrize("missing", ["missing", "wrong_tool"])
def test_handshake(workers, tmp_path, monkeypatch, missing):
    rig, supervisor, launch = workers
    cli = tmp_path / "codegraph"
    cli.write_text("#!/bin/sh\nexit 0\n")
    cli.chmod(0o700)
    monkeypatch.setenv("PATH", str(tmp_path))
    synced = []

    def refresh(self, repo, probe):
        synced.append(repo)
        return CodeGraphSync("fresh")

    monkeypatch.setattr(CodeGraphAdapter, "refresh", refresh)
    monkeypatch.setattr(
        CodeGraphAdapter,
        "probe",
        lambda self, repo, mode: CodeGraphProbe(mode, True, True, True),
    )
    good = launch("handshake", mode=CodeGraphMode.REQUIRED)
    bad = launch(missing, mode=CodeGraphMode.REQUIRED)
    assert synced == [good.checkout, bad.checkout]
    assert _until(lambda: supervisor.poll(good.attempt_id)).outcome == "candidate"
    event = _until(lambda: supervisor.poll(bad.attempt_id))
    assert event.outcome == "failure" and event.result is None
    assert "CodeGraph required" in event.reason
    assert (bad.runtime / "result.json").is_file()
    assert rig.run.owner(bad.attempt_id).current.phase == "parked"


def test_shared_launch(workers):
    rig, supervisor, _ = workers
    budget = supervisor.budget
    assert budget.capacity == 4
    settings = Settings(
        AgentProfile("claude", Phase.IMPLEMENT, model="private-model"),
        CodeGraphMode.OFF,
        0.0,
        jobs=2,
    )
    slots = _SupervisedWorkers(supervisor, settings).slots
    assert slots == worker_ceiling(budget.capacity, 2) == 2

    spaces = []
    for issue in ("left", "right"):
        rig.tracker.seed(issue)
        claim = supervisor.claims.claim(
            rig.run, rig.tracker.show(issue), base_oid="a" * 40
        )
        ws = AttemptWorkspace(rig.store, claim.attempt_id)
        ws.runtime.mkdir(parents=True)
        ws.checkout.mkdir()
        ws.logs.mkdir()
        spaces.append(ws)

    async def both():
        return await asyncio.wait_for(
            asyncio.gather(
                *(
                    supervisor.launch(
                        ws.attempt_id,
                        RelaySettings("private"),
                        profile=settings.profile,
                        codegraph=CodeGraphMode.OFF,
                        slots=slots,
                        timeout=0,
                    )
                    for ws in spaces
                )
            ),
            10,
        )

    assert asyncio.run(both()) == [None, None]
    assert budget.available == 0
    for ws in spaces:
        assert _until(lambda: supervisor.poll(ws.attempt_id)).outcome == "candidate"
    assert budget.available == 4
