"""Private attempt storage for the coordinator holding grind_flock.

RunStore reserves the UUID directory in Git metadata before any allocation.
Only checkout and runtime are worker write mounts. Keep the owner marker,
logs, work spec and publication receipts under coordinator control.
"""

from __future__ import annotations

import json
import os
import shlex
import shutil
import socket
import stat
import subprocess
import tempfile
import venv
from contextlib import contextmanager
from dataclasses import dataclass
from pathlib import Path
from typing import Iterator

from ortus.core.codegraph import CodeGraphMode
from ortus.core.parallel.state import Attempt, RunStore, StateError, _private_dir


@dataclass(frozen=True)
class AttemptWorkspace:
    store: RunStore
    attempt_id: str

    def _record(self) -> Attempt:
        """Always use durable evidence, including after coordinator restart."""
        matches = [
            claim.current
            for run in self.store.runs()
            for claim in run.claims
            if claim.current.attempt_id == self.attempt_id
        ]
        if len(matches) != 1:
            raise StateError("expected one current attempt")
        return matches[0]

    @property
    def root(self) -> Path:
        return self.store.root / "workspaces" / self.attempt_id

    @property
    def checkout(self) -> Path:
        return self.root / "checkout"

    @property
    def runtime(self) -> Path:
        return self.root / "runtime"

    @property
    def logs(self) -> Path:
        return self.root.with_suffix(".logs")

    @property
    def branch(self) -> str:
        return f"ortus/{self.attempt_id}"

    @property
    def environment(self) -> dict[str, str]:
        """A complete environment, never an overlay on the coordinator's."""
        runtime = self.runtime
        cache = runtime / "cache"
        return {
            "PATH": str(runtime / "venv/bin")
            + os.pathsep
            + os.environ.get("PATH", os.defpath),
            "HOME": str(runtime / "home"),
            "TMPDIR": str(runtime / "tmp"),
            "XDG_CACHE_HOME": str(cache),
            "UV_CACHE_DIR": str(cache / "uv"),
            "UV_PROJECT_ENVIRONMENT": str(runtime / "venv"),
            "VIRTUAL_ENV": str(runtime / "venv"),
            "PYTHONPYCACHEPREFIX": str(cache / "pycache"),
            "PYTEST_ADDOPTS": shlex.join(["-o", f"cache_dir={cache / 'pytest'}"]),
            "ORTUS_TEST_SOCKET_DIR": str(runtime / "sockets"),
            "GIT_CONFIG_NOSYSTEM": "1",
            "GIT_CONFIG_GLOBAL": os.devnull,
            "GIT_TERMINAL_PROMPT": "0",
            "GIT_CEILING_DIRECTORIES": str(self.root),
        }

    @contextmanager
    def test_listener(self) -> Iterator[tuple[socket.socket, dict[str, str]]]:
        """Hold the assigned port until a test inherits the listening socket."""
        with socket.socket() as listener:
            listener.bind(("127.0.0.1", 0))
            listener.listen()
            yield (
                listener,
                {
                    **self.environment,
                    "ORTUS_TEST_PORT": str(listener.getsockname()[1]),
                    "ORTUS_TEST_FD": str(listener.fileno()),
                },
            )

    def _run(self, *args: str, cwd: Path | None = None) -> str:
        with (self.logs / "setup.log").open("ab") as log:
            return subprocess.run(
                args,
                cwd=cwd or self.checkout,
                env=self.environment,
                stdin=subprocess.DEVNULL,
                stdout=subprocess.PIPE,
                stderr=log,
                text=True,
                check=True,
                timeout=900,
            ).stdout.rstrip("\n")

    def _clone(self, base: str) -> None:
        # Clone directly from the common Git directory, even for a linked
        # integration checkout. No templates, hard links or object alternates.
        self._run(
            "git",
            "-c",
            "core.hooksPath=/dev/null",
            "clone",
            "--no-local",
            "--no-checkout",
            "--no-tags",
            "--template=",
            "--",
            str(self.store.root.parent.parent),
            str(self.checkout),
            cwd=self.root,
        )
        self._run("git", "config", "core.hooksPath", os.devnull)
        self._run("git", "remote", "remove", "origin")
        self._run("git", "config", "user.name", "Ortus worker")
        self._run("git", "config", "user.email", "worker@ortus.invalid")
        self._run("git", "checkout", "-b", self.branch, base)

        git_dir = self.checkout / ".git"
        common = self._run(
            "git", "rev-parse", "--path-format=absolute", "--git-common-dir"
        )
        keys = self._run("git", "config", "--name-only", "--list").splitlines()
        if (
            common != str(git_dir)
            or git_dir.resolve(strict=True) != git_dir
            or os.path.lexists(git_dir / "objects/info/alternates")
            or self._run("git", "remote")
            or any(
                k.startswith(("credential.", "http.", "url.", "remote.")) for k in keys
            )
            or self._run("git", "config", "core.hooksPath") != os.devnull
            or self._run("git", "rev-parse", "HEAD") != base
            or self._run("git", "symbolic-ref", "HEAD") != f"refs/heads/{self.branch}"
            or self._run("git", "rev-parse", "--show-toplevel") != str(self.checkout)
        ):
            raise StateError("unexpected private checkout identity")

        # Tracked tracker files are inert. The sandbox must also protect
        # .beads against replacement by a process with write access to its parent.
        beads = self.checkout / ".beads"
        export = beads / "issues.jsonl"
        if beads.is_symlink() or export.is_symlink():
            raise StateError("unsafe tracker export")
        if export.is_file():
            export.chmod(0o444)

    def _index(self) -> None:
        index = self.checkout / ".codegraph"
        if os.path.lexists(index):
            raise StateError("refusing preexisting CodeGraph index")
        self._run("codegraph", "init", "--yes", "--local-only", str(self.checkout))
        if not index.is_dir() or index.resolve() != index:
            raise StateError("missing or unsafe private CodeGraph index")
        for path in index.rglob("*"):
            info = path.lstat()
            if stat.S_ISLNK(info.st_mode) or (
                stat.S_ISREG(info.st_mode) and info.st_nlink != 1
            ):
                raise StateError("linked CodeGraph index content")
        status = json.loads(
            self._run("codegraph", "status", "--json", str(self.checkout))
        )
        if (
            status.get("initialized") is not True
            or status.get("projectPath") != str(self.checkout)
            or status.get("indexPath") != str(index)
            or status.get("worktreeMismatch")
        ):
            raise StateError("wrong CodeGraph checkout or index")

    def _marker(self, attempt: Attempt) -> bytes:
        info = self.root.lstat()
        return f"{self.attempt_id} {attempt.base_oid} {info.st_dev} {info.st_ino}\n".encode()

    def allocate(self, *, codegraph: CodeGraphMode) -> None:
        """Leave partial allocations in inventory for operator inspection."""
        attempt = self._record()
        if attempt.phase != "claimed":
            raise StateError("workspace requires a persisted claim")
        self.root.mkdir(mode=0o700)
        self.logs.mkdir(mode=0o700)
        self._prepare(attempt.base_oid, codegraph)
        with (self.root / "owner").open("xb") as stream:
            stream.write(self._marker(attempt))

    @classmethod
    @contextmanager
    def disposable(cls, store: RunStore, base: str) -> Iterator[AttemptWorkspace]:
        """Exercise the real allocation layout before any claim exists."""
        store._directory(create=True)
        with tempfile.TemporaryDirectory(
            dir=store.root / "workspaces", prefix="probe-"
        ) as root:
            workspace = cls(store, Path(root).name)
            workspace.logs.mkdir(mode=0o700)
            try:
                workspace._prepare(base, CodeGraphMode.OFF)
                yield workspace
            finally:
                shutil.rmtree(workspace.logs)

    def _prepare(self, base: str, codegraph: CodeGraphMode) -> None:
        self.runtime.mkdir(mode=0o700)
        for name in ("home", "tmp", "cache", "sockets"):
            (self.runtime / name).mkdir(mode=0o700)
        venv.EnvBuilder(symlinks=True).create(self.runtime / "venv")
        self._clone(base)
        if codegraph is not CodeGraphMode.OFF:
            self._index()

    def cleanup(self) -> None:
        """Only a full confirmation receipt permits discarding candidate data."""
        attempt = self._record()
        # RunStore validates every receipt, including final confirmation.
        if attempt.phase != "confirmed":
            raise StateError("attempt has no confirmation receipt")
        if not _private_dir(self.root, create=False):
            return
        marker = self.root / "owner"
        try:
            info = marker.lstat()
        except FileNotFoundError as exc:
            raise StateError("missing workspace ownership marker") from exc
        if (
            not stat.S_ISREG(info.st_mode)
            or info.st_nlink != 1
            or info.st_uid != os.getuid()
            or marker.read_bytes() != self._marker(attempt)
        ):
            raise StateError("workspace ownership mismatch")
        if not shutil.rmtree.avoids_symlink_attacks:
            raise StateError("safe directory removal unavailable")
        shutil.rmtree(self.root)
