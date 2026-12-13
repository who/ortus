"""Worker profiles, startup refusal, and a real local worker with no provider."""

from __future__ import annotations

import asyncio
import os
import shutil
import socket
import subprocess
import sys
import tempfile
from contextlib import nullcontext
from pathlib import Path
from unittest.mock import Mock, call

import pytest

from ortus.core.codegraph import CodeGraphMode
from ortus.core.git import GitClient
from ortus.core.parallel import isolation, preflight
from ortus.core.parallel.isolation import IsolationError, WorkerSandbox
from ortus.core.parallel.transport import RelaySettings
from ortus.core.parallel.workspace import AttemptWorkspace
from tests.parallel_support import ParallelRig, git

pytestmark = pytest.mark.integration


@pytest.fixture
def rig(tmp_path, monkeypatch):
    with ParallelRig(tmp_path) as rig:
        beads = rig.repo / ".beads"
        beads.mkdir()
        (beads / "issues.jsonl").write_text("inert\n")
        git(rig.repo, "add", ".beads")
        git(rig.repo, "commit", "-qm", "Add export")
        for name in ("bd", "claude"):
            binary = tmp_path / name
            binary.write_text('#!/bin/sh\ntest "$1" = --version\n')
            binary.chmod(0o755)
        monkeypatch.setenv("PATH", f"{tmp_path}{os.pathsep}{os.environ['PATH']}")
        yield rig


def _allocate(rig, key):
    rig.tracker.seed(key)
    ws = AttemptWorkspace(rig.store, rig.claim(key).attempt_id)
    ws.allocate(codegraph=CodeGraphMode.OFF)
    (ws.root / "spec.json").write_text("{}")
    return ws


def test_allowlist(rig, monkeypatch):
    ws = _allocate(rig, "one")
    for key in (
        "GITHUB_TOKEN",
        "ANTHROPIC_API_KEY",
        "SSH_AUTH_SOCK",
        "GIT_DIR",
        "BEADS_DIR",
        "GIT_CONFIG_COUNT",
        "LD_PRELOAD",
        "PYTHONPATH",
    ):
        monkeypatch.setenv(key, "secret")
    monkeypatch.setattr(isolation, "_binary", lambda name: Path("/usr/bin") / name)
    offline = WorkerSandbox(ws)
    with monkeypatch.context() as patch:
        patch.setattr(sys, "platform", "linux")
        args, env = offline._profile()
        assert {
            "--unshare-pid",
            "--unshare-net",
            "--unshare-ipc",
            "--disable-userns",
            "--new-session",
        } <= set(args)
        assert [
            args[i + 1 : i + 3] for i, item in enumerate(args) if item == "--bind"
        ] == [[str(p), str(p)] for p in (ws.checkout, ws.runtime)]
        readonly = {args[i + 1] for i, item in enumerate(args) if item == "--ro-bind"}
        assert {str(offline.spec), str(ws.checkout / ".beads")} <= readonly
        assert not {"/", "/tmp", "/etc", str(Path.home()), str(rig.repo)} & readonly
        assert "secret" not in repr(env) and "ANTHROPIC" not in repr(env)
        assert env["GIT_CONFIG_GLOBAL"] == os.devnull
        assert env["HOME"] == str(ws.runtime / "home")
        assert str(rig.root) not in env["PATH"].split(os.pathsep)
        assert isolation._SOCKET not in args
        with (
            tempfile.TemporaryDirectory(dir="/tmp") as root,
            socket.socket(socket.AF_UNIX) as sock,
        ):
            path = Path(root).resolve() / "model"
            sock.bind(str(path))
            path.chmod(0o600)
            relay = RelaySettings("disposable", socket_path=path, coordinator_netns=1)
            args, env = WorkerSandbox(ws, relay)._profile()
            assert isolation._SOCKET in args and str(path) in args
            assert "disposable" not in repr(args)
            assert env["ANTHROPIC_AUTH_TOKEN"] == "disposable"

    with monkeypatch.context() as patch:
        patch.setattr(sys, "platform", "darwin")
        args, env = offline._profile()
        profile = args[-1]
        assert "(deny default)" in profile and "network-outbound" not in profile
        assert (
            "mach-lookup" not in profile
            and "(allow signal (target same-sandbox))" in profile
        )
        assert "secret" not in repr(env) and "ANTHROPIC" not in repr(env)
        assert [
            line
            for line in profile.splitlines()
            if " file-write* " in line and line.startswith("(allow ")
        ] == [
            f'(allow file-read* file-write* file-map-executable (subpath "{path}"))'
            for path in (ws.checkout, ws.runtime)
        ]
        assert f'(deny file-write* (subpath "{ws.checkout}/.beads"))' in profile
        relay = RelaySettings("disposable", port=34567)
        args, env = WorkerSandbox(ws, relay)._profile()
        assert '(allow network-outbound (remote tcp "localhost:34567"))' in args[-1]
        assert env["ANTHROPIC_BASE_URL"] == "http://127.0.0.1:34567"
        assert "disposable" not in repr(args)

    for path in (ws.runtime, ws.checkout, ws.checkout / ".beads", offline.spec):
        backup = path.with_name(path.name + ".old")
        path.rename(backup)
        path.symlink_to(rig.repo)
        with pytest.raises(IsolationError):
            offline._profile()
        path.unlink()
        backup.rename(path)


def test_canaries(rig, monkeypatch):
    tracker = Mock(binary="bd")
    before = rig.store.runs()

    def refused():
        tracker.reset_mock()
        with pytest.raises(preflight.StartupError, match="requires worker isolation"):
            preflight.check_start(
                GitClient(rig.repo), tracker, "main", Mock(), CodeGraphMode.OFF
            )
        assert tracker.method_calls == [call.require_parallel_guards()]
        assert rig.store.runs() == before
        assert not list((rig.store.root / "workspaces").iterdir())

    calls = []

    async def fake_spawn(self, profile, argv):
        calls.append(argv)
        proc = Mock(returncode=0)

        async def communicate():
            return b"", b""

        proc.communicate = communicate
        return proc

    with monkeypatch.context() as patch:

        def unavailable(name):
            raise IsolationError("missing binary")

        patch.setattr(isolation, "_binary", unavailable)
        refused()
    with monkeypatch.context() as patch:
        patch.setattr(isolation, "_binary", lambda name: Path("/usr/bin") / name)
        patch.setattr(WorkerSandbox, "_spawn", fake_spawn)
        refused()
        ws = _allocate(rig, "one")
        with pytest.raises(IsolationError, match="canary"):
            asyncio.run(WorkerSandbox(ws).start(["forbidden"]))
        assert len(calls) == 2 and all("forbidden" not in argv for argv in calls)


_WORKER = """
import os, subprocess, sys
from pathlib import Path

for name in sys.argv[3:]:
    p = Path(name)
    for mode in ("r", "a"):
        try:
            with p.open(mode):
                raise SystemExit("host path accessible: " + name)
        except OSError:
            pass
try:
    os.fstat(int(sys.argv[1]))
except OSError:
    pass
else:
    raise SystemExit("inherited descriptor")
assert ("ANTHROPIC_AUTH_TOKEN" in os.environ) == (sys.argv[2] == "True")
assert "ANTHROPIC_API_KEY" not in os.environ
assert "SSH_AUTH_SOCK" not in os.environ
assert not subprocess.check_output(["git", "remote"])
Path("private").write_text("changed")
subprocess.run(["git", "add", "private"], check=True)
subprocess.run(["git", "commit", "-qm", "Private"], check=True)
assert subprocess.run(["git", "push", sys.argv[-1], "HEAD:main"]).returncode != 0
print("contained")
"""


@pytest.mark.parametrize("online", [False, True])
def test_host_denials(rig, monkeypatch, online):
    if sys.platform == "linux":
        wrapper = shutil.which("/usr/bin/bwrap")
        if (
            not wrapper
            or subprocess.run(
                [
                    wrapper,
                    "--unshare-user",
                    "--disable-userns",
                    "--unshare-net",
                    "--unshare-pid",
                    "--unshare-ipc",
                    "--ro-bind",
                    "/",
                    "/",
                    "--",
                    "/usr/bin/true",
                ]
            ).returncode
        ):
            assert not isolation.probe_isolation(rig.repo)
            pytest.skip("unsupported host: bubblewrap namespaces unavailable")
    elif sys.platform != "darwin" or not Path("/usr/bin/sandbox-exec").exists():
        assert not isolation.probe_isolation(rig.repo)
        pytest.skip("unsupported host: no worker isolation primitive")

    assert isolation.probe_isolation(rig.repo)
    ws, sibling = _allocate(rig, "one"), _allocate(rig, "two")
    base = git(rig.repo, "rev-parse", "HEAD")
    remote = git(rig.origin, "rev-parse", "HEAD")
    secret = rig.root / "credential"
    secret.write_text("private")
    monkeypatch.setenv("SSH_AUTH_SOCK", str(secret))
    monkeypatch.setenv("ANTHROPIC_API_KEY", "provider-secret")
    link = ws.checkout / "escape"
    link.symlink_to(secret)
    protected = [
        rig.repo / ".git/HEAD",
        rig.repo / ".beads/issues.jsonl",
        rig.root / "tracker.sqlite",
        sibling.checkout / ".git/config",
        ws.root / "owner",
        rig.origin / "HEAD",
        secret,
        link,
    ]
    snapshot = [path.read_bytes() for path in protected]

    async def run(fd):
        async with isolation.probe_relay() if online else nullcontext() as relay:
            worker = await WorkerSandbox(ws, relay).start(
                [
                    "/usr/bin/python3",
                    "-IS",
                    "-c",
                    _WORKER,
                    str(fd),
                    str(online),
                    *map(str, protected),
                    str(rig.origin),
                ]
            )
            stdout, stderr = await worker.communicate()
        assert worker.returncode == 0, stderr
        assert stdout.strip() == b"contained"

    with socket.socket() as sock:
        sock.set_inheritable(True)
        asyncio.run(run(sock.fileno()))
    assert [path.read_bytes() for path in protected] == snapshot
    assert git(ws.checkout, "rev-parse", "HEAD") != base
    assert git(sibling.checkout, "rev-parse", "HEAD") == base
    assert git(rig.repo, "rev-parse", "HEAD") == base
    assert git(rig.origin, "rev-parse", "HEAD") == remote
    assert (ws.checkout / ".beads/issues.jsonl").read_text() == "inert\n"
