"""Worker profiles, startup refusal, and a real local worker with no provider."""

from __future__ import annotations

import asyncio
import json
import os
import shutil
import socket
import subprocess
import sys
import tempfile
from contextlib import nullcontext
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import MagicMock, Mock, call

import pytest

from ortus.core.codegraph import CodeGraphMode
from ortus.core.git import GitClient
from ortus.core.parallel import isolation, preflight
from ortus.core.parallel.isolation import IsolationError, WorkerSandbox
from ortus.core.parallel.transport import RelaySettings
from ortus.core.parallel.workspace import AttemptWorkspace
from tests.parallel_support import (
    REQUIRE_ISOLATION,
    ParallelRig,
    git,
    skip_or_fail_isolation,
    stub_tools,
)

pytestmark = pytest.mark.integration


@pytest.fixture
def rig(tmp_path, monkeypatch):
    with ParallelRig(tmp_path) as rig:
        beads = rig.repo / ".beads"
        beads.mkdir()
        (beads / "issues.jsonl").write_text("inert\n")
        git(rig.repo, "add", ".beads")
        git(rig.repo, "commit", "-qm", "Add export")
        stub_tools(tmp_path, monkeypatch)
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
        patch.setattr(isolation, "_canary_git", lambda: _GIT)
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


_XCODE = "/Applications/Xcode.app/Contents/Developer"
_VERSIONED = "/Applications/Xcode_16.2.app/Contents/Developer"
_CLT = "/Library/Developer/CommandLineTools"
_PREFIX = "/Users/dev/.local/share/uv/python/cpython-3.12.8-macos-aarch64"
_INTERPRETER = _PREFIX + "/bin/python3.12"
_GIT = _CLT + "/usr/bin/git"


def _darwin_profile(
    rig,
    monkeypatch,
    developer=_XCODE,
    links=None,
    dirs=(),
    key="one",
    python=_INTERPRETER,
    base=_PREFIX,
    git=_GIT,
    with_env=False,
):
    """Build the macOS profile on any host with a faked toolchain layout."""
    ws = _allocate(rig, key)
    monkeypatch.setattr(isolation, "_canary_python", lambda: python)
    monkeypatch.setattr(isolation, "_canary_git", lambda: git)
    monkeypatch.setattr(sys, "base_prefix", base)
    links = {_XCODE: _VERSIONED, **(links or {})}
    real_realpath, real_isdir = os.path.realpath, os.path.isdir
    fake_dirs = {"/System/Library", _VERSIONED, *dirs}
    monkeypatch.setattr(isolation, "_binary", lambda name: Path("/usr/bin") / name)
    monkeypatch.setattr(isolation, "_developer_dir", lambda: developer)
    monkeypatch.setattr(
        isolation.os.path,
        "realpath",
        lambda path, **kw: links.get(os.fspath(path)) or real_realpath(path, **kw),
    )
    monkeypatch.setattr(
        isolation.os.path,
        "isdir",
        lambda path: os.fspath(path) in fake_dirs or real_isdir(path),
    )
    monkeypatch.setattr(sys, "platform", "darwin")
    args, env = WorkerSandbox(ws)._profile()
    return (ws, args[-1], env) if with_env else (ws, args[-1])


def _worker_argv(script, *args):
    """A sandboxed test worker run by the real, non-shim interpreter."""
    return [isolation._canary_python(), "-IS", "-c", script, *args]


def test_worker_python_is_real_interpreter_on_darwin(monkeypatch, tmp_path):
    real = tmp_path / "bin/python3.12"
    real.parent.mkdir()
    real.write_text("")
    real.chmod(0o755)
    monkeypatch.setattr(sys, "platform", "darwin")
    monkeypatch.setattr(sys, "executable", str(real))
    argv = _worker_argv("pass", "x")
    assert argv == [str(real), "-IS", "-c", "pass", "x"]
    assert not argv[0].startswith("/usr/bin/")


def test_worker_python_is_system_interpreter_on_linux(monkeypatch):
    monkeypatch.setattr(sys, "platform", "linux")
    assert _worker_argv("pass")[0] == "/usr/bin/python3"


def test_darwin_worker_path_resolves_real_git_before_usr_bin(rig, monkeypatch):
    git = _VERSIONED + "/usr/bin/git"
    ws, _, env = _darwin_profile(rig, monkeypatch, git=git, with_env=True)
    path = env["PATH"].split(os.pathsep)
    real = _VERSIONED + "/usr/bin"
    assert path.count(real) == 1
    assert path.index(str(ws.runtime / "venv/bin")) < path.index(real)
    assert path.index(real) < path.index("/usr/bin") < path.index("/bin")


def test_linux_worker_path_keeps_usr_bin_git(rig, monkeypatch):
    ws = _allocate(rig, "one")
    monkeypatch.setattr(sys, "platform", "linux")
    monkeypatch.setattr(isolation, "_binary", lambda name: Path("/usr/bin") / name)
    monkeypatch.setattr(isolation, "_canary_git", lambda: _GIT)
    _, env = WorkerSandbox(ws)._profile()
    assert env["PATH"].split(os.pathsep) == [
        "/run/ortus/bin",
        str(ws.runtime / "venv/bin"),
        "/usr/bin",
        "/bin",
    ]


def test_darwin_profile_allows_resolved_developer_dir(rig, monkeypatch):
    _, profile = _darwin_profile(
        rig,
        monkeypatch,
        links={"/private/var/db/xcode_select_link": _VERSIONED},
    )
    allowed = f'(allow file-read* file-map-executable (subpath "{_VERSIONED}"))'
    assert profile.count(allowed) == 1
    assert f'(subpath "{_XCODE}")' not in profile
    for path in ("/System/Volumes/Preboot/Cryptexes/OS", "/private/var/db/dyld"):
        assert f'(allow file-read* file-map-executable (subpath "{path}"))' in profile
    assert '(allow file-read* (literal "/private/var/db/xcode_select_link"))' in profile
    assert f'(allow file-read* (literal "{_VERSIONED}"))' in profile
    assert '(allow file-read* (subpath "/private/var/select"))' in profile


def test_darwin_profile_reads_xcode_select_developer_dir_link(rig, monkeypatch):
    _, profile = _darwin_profile(
        rig,
        monkeypatch,
        links={
            "/var/select/developer_dir": _VERSIONED,
            "/private/var/select/developer_dir": _VERSIONED,
            "/var": "/private/var",
        },
    )
    for root in ("/var", "/private/var"):
        for path in (f"{root}/select", f"{root}/select/developer_dir"):
            assert profile.count(f'(allow file-read* (literal "{path}"))') == 1
        rule = f'(allow file-read-metadata (literal "{root}"))'
        assert profile.count(rule) == 1
        assert f'(allow file-read* (literal "{root}"))' not in profile


def test_darwin_profile_developer_dir_nested_or_missing(rig, monkeypatch):
    nested = _CLT + "/Library/Developer"
    _, profile = _darwin_profile(
        rig, monkeypatch, developer=nested, dirs=(_CLT, nested)
    )
    assert f'(subpath "{_CLT}")' in profile
    assert f'(subpath "{nested}")' not in profile
    _, profile = _darwin_profile(
        rig, monkeypatch, developer="/nonexistent/developer", key="two"
    )
    assert "/nonexistent/developer" not in profile


@pytest.mark.parametrize(
    "failure",
    [None, FileNotFoundError("xcode-select"), subprocess.TimeoutExpired("x", 5)],
)
def test_darwin_profile_developer_dir_tolerates_xcode_select(monkeypatch, failure):
    def run(*args, **kwargs):
        if failure is not None:
            raise failure
        return subprocess.CompletedProcess(args, 0, stdout=f"{_VERSIONED}\n")

    monkeypatch.setattr(isolation.shutil, "which", lambda name: "/usr/bin/" + name)
    monkeypatch.setattr(isolation.subprocess, "run", run)
    assert isolation._developer_dir() == (_VERSIONED if failure is None else None)
    monkeypatch.setattr(isolation.shutil, "which", lambda name: None)
    assert isolation._developer_dir() is None


def test_darwin_profile_allows_xcode_info_plist_metadata(rig, monkeypatch):
    _, profile = _darwin_profile(rig, monkeypatch)
    for bundle in ("/Applications/Xcode.app", "/Applications/Xcode_16.2.app"):
        plist = f"{bundle}/Contents/Info.plist"
        rule = f'(allow file-read-metadata (literal "{plist}"))'
        assert profile.count(rule) == 1
        assert f'(allow file-read* (literal "{plist}"))' not in profile
        assert f'(subpath "{bundle}")' not in profile
        assert f'(subpath "{bundle}/Contents")' not in profile


@pytest.mark.parametrize("developer", [_CLT, "/opt/Developer", None])
def test_darwin_profile_info_plist_absent_outside_xcode(rig, monkeypatch, developer):
    _, profile = _darwin_profile(
        rig, monkeypatch, developer=developer, dirs=(_CLT, "/opt/Developer")
    )
    assert "Info.plist" not in profile
    monkeypatch.setattr(
        isolation, "_developer_dir", lambda: "/nonexistent/X.app/Contents/Developer"
    )
    assert isolation._xcode_info_plists() == []


_FRAMEWORKS = tuple(
    f"{bundle}/Contents/{name}"
    for bundle in ("/Applications/Xcode.app", "/Applications/Xcode_16.2.app")
    for name in ("SharedFrameworks", "SystemFrameworks")
)


@pytest.mark.parametrize("developer", [_CLT, "/opt/Developer", None, _XCODE])
def test_darwin_profile_shared_frameworks_absent(rig, monkeypatch, developer):
    # Only xcodebuild needed these, and the canary no longer launches it, so
    # they stay out even where the selected Xcode bundle ships them.
    _, profile = _darwin_profile(
        rig,
        monkeypatch,
        developer=developer,
        dirs=(_CLT, "/opt/Developer", *_FRAMEWORKS),
    )
    assert "SharedFrameworks" not in profile
    assert "SystemFrameworks" not in profile


def test_darwin_profile_allows_interpreter_prefix(rig, monkeypatch):
    _, profile = _darwin_profile(rig, monkeypatch)
    rule = '(allow file-read* file-map-executable (subpath "{}"))'
    assert profile.count(rule.format(_PREFIX)) == 1
    literal = f'(allow file-read* file-map-executable (literal "{_INTERPRETER}"))'
    assert profile.count(literal) == 1
    for broad in ("/Users", "/Users/dev", "/Users/dev/.local"):
        assert f'(subpath "{broad}")' not in profile
    assert "/usr/bin/python3" not in profile


def test_darwin_profile_interpreter_outside_base_prefix(rig, monkeypatch):
    # A base prefix that does not hold the interpreter is not trusted; the
    # directory above the interpreter's bin is.
    python = "/opt/homebrew/Cellar/python@3.12/3.12.8/bin/python3.12"
    _, profile = _darwin_profile(rig, monkeypatch, python=python, base="/elsewhere")
    assert '(subpath "/opt/homebrew/Cellar/python@3.12/3.12.8")' in profile
    assert '(subpath "/elsewhere")' not in profile


@pytest.mark.parametrize(
    "python", ["/usr/local/bin/python3", "/opt/bin/python3", "/bin/python3"]
)
def test_darwin_profile_denies_broad_interpreter_prefix(rig, monkeypatch, python):
    with pytest.raises(IsolationError, match="too broad"):
        _darwin_profile(rig, monkeypatch, python=python, base="/elsewhere")
    home = str(Path.home().resolve())
    with pytest.raises(IsolationError, match="too broad"):
        _darwin_profile(
            rig, monkeypatch, python=home + "/bin/python3", base="/x", key="two"
        )


def _interpreters(monkeypatch, platform, executable, base, path, files, links=None):
    """Fake the interpreter layout _canary_python searches."""
    links = links or {}
    monkeypatch.setattr(sys, "platform", platform)
    monkeypatch.setattr(sys, "executable", executable)
    monkeypatch.setattr(sys, "base_prefix", base)
    monkeypatch.setenv("PATH", os.pathsep.join(path))
    monkeypatch.setattr(
        isolation.os.path,
        "realpath",
        lambda p, **kw: links.get(os.fspath(p), os.fspath(p)),
    )
    monkeypatch.setattr(isolation.os.path, "isfile", lambda p: os.fspath(p) in files)
    monkeypatch.setattr(isolation.os, "access", lambda p, mode: os.fspath(p) in files)


def test_canary_python_resolves_real_interpreter_on_darwin(monkeypatch):
    venv = "/Users/runner/work/ortus/.venv/bin/python"
    _interpreters(
        monkeypatch,
        "darwin",
        venv,
        _PREFIX,
        ["/Users/runner/work/ortus/.venv/bin", "/usr/bin"],
        {_INTERPRETER, "/usr/bin/python3"},
        links={venv: _INTERPRETER},
    )
    assert isolation._canary_python() == _INTERPRETER


def test_canary_python_skips_usr_bin_shim_on_darwin(monkeypatch):
    framework = "/Library/Frameworks/Python.framework/Versions/3.12"
    _interpreters(
        monkeypatch,
        "darwin",
        "/usr/bin/python3",
        framework,
        ["/usr/bin", "/bin"],
        {"/usr/bin/python3", framework + "/bin/python3"},
    )
    assert isolation._canary_python() == framework + "/bin/python3"

    # A PATH entry that resolves into /usr/bin is a shim too.
    _interpreters(
        monkeypatch,
        "darwin",
        "/usr/bin/python3",
        "/usr",
        ["/usr/local/shims", "/opt/homebrew/bin"],
        {"/usr/bin/python3", "/opt/homebrew/bin/python3"},
        links={"/usr/local/shims": "/usr/bin"},
    )
    assert isolation._canary_python() == "/opt/homebrew/bin/python3"


def test_canary_python_refuses_only_shim_on_darwin(monkeypatch):
    _interpreters(
        monkeypatch,
        "darwin",
        "/usr/bin/python3",
        "/usr",
        ["/usr/bin"],
        {"/usr/bin/python3"},
    )
    with pytest.raises(IsolationError, match="non-shim python3"):
        isolation._canary_python()


def test_canary_python_keeps_system_interpreter_on_linux(monkeypatch):
    _interpreters(monkeypatch, "linux", _INTERPRETER, _PREFIX, [], {_INTERPRETER})
    assert isolation._canary_python() == isolation._PYTHON


def test_canary_python_runs_the_canary(rig, monkeypatch, tmp_path):
    ws = _allocate(rig, "one")
    argv = []
    scratch = tempfile.TemporaryDirectory

    def scoped(*args, dir=None, **kwargs):
        # The canary's /tmp scratch directory, kept off the host's /tmp.
        return scratch(*args, dir=tmp_path if dir == "/tmp" else dir, **kwargs)

    monkeypatch.setattr(isolation.tempfile, "TemporaryDirectory", scoped)
    # Only the argv matters here, so the listeners need not be real sockets.
    listener = MagicMock()
    listener.__enter__.return_value.getsockname.return_value = ("127.0.0.1", 1)
    fake = SimpleNamespace(socket=lambda *a: listener, AF_UNIX=socket.AF_UNIX)
    monkeypatch.setattr(isolation, "socket", fake)

    async def fake_spawn(self, profile, command):
        argv.extend(command)
        proc = Mock(returncode=0)

        async def communicate():
            return b"", b""

        proc.communicate = communicate
        return proc

    monkeypatch.setattr(WorkerSandbox, "_spawn", fake_spawn)
    monkeypatch.setattr(isolation, "_canary_python", lambda: _INTERPRETER)
    monkeypatch.setattr(isolation, "_canary_git", lambda: _GIT)
    monkeypatch.setattr(sys, "platform", "darwin")
    with pytest.raises(IsolationError, match="canary"):
        asyncio.run(WorkerSandbox(ws)._check(([], {})))
    assert argv[:3] == [_INTERPRETER, "-IS", "-c"]
    assert "/usr/bin/python3" not in argv
    assert json.loads(argv[-1])["git"] == _GIT


def _gits(monkeypatch, platform, developer, files, links=None):
    """Fake the git layout _canary_git searches."""
    links = links or {}
    monkeypatch.setattr(sys, "platform", platform)
    monkeypatch.setattr(isolation, "_developer_dir", lambda: developer)
    monkeypatch.setattr(
        isolation.os.path, "realpath", lambda p, **kw: links.get(p, os.fspath(p))
    )
    monkeypatch.setattr(isolation.os.path, "isfile", lambda p: os.fspath(p) in files)
    monkeypatch.setattr(isolation.os, "access", lambda p, mode: os.fspath(p) in files)


def test_canary_git_prefers_command_line_tools_on_darwin(monkeypatch):
    _gits(monkeypatch, "darwin", _XCODE, {_GIT, _XCODE + "/usr/bin/git"})
    assert isolation._canary_git() == _GIT


def test_canary_git_falls_back_to_selected_developer_dir_on_darwin(monkeypatch):
    real = _VERSIONED + "/usr/bin/git"
    _gits(monkeypatch, "darwin", _XCODE, {real}, {_XCODE + "/usr/bin/git": real})
    assert isolation._canary_git() == real


@pytest.mark.parametrize("shim", ["/usr/bin/git", "/bin/git"])
def test_canary_git_never_shim_on_darwin(monkeypatch, shim):
    _gits(
        monkeypatch,
        "darwin",
        _XCODE,
        {shim},
        {_GIT: shim, _XCODE + "/usr/bin/git": shim},
    )
    with pytest.raises(IsolationError, match="non-shim git"):
        isolation._canary_git()
    _gits(monkeypatch, "darwin", None, set())
    with pytest.raises(IsolationError, match="non-shim git"):
        isolation._canary_git()


def test_canary_git_keeps_system_git_on_linux(monkeypatch):
    _gits(monkeypatch, "linux", None, set())
    assert isolation._canary_git() == "/usr/bin/git"


def test_darwin_profile_allows_real_git_narrowly(rig, monkeypatch):
    git = _VERSIONED + "/usr/bin/git"
    _, profile = _darwin_profile(rig, monkeypatch, git=git)
    core = _VERSIONED + "/usr/libexec/git-core"
    assert f'(allow file-read* file-map-executable (literal "{git}"))' in profile
    assert f'(allow file-read* file-map-executable (subpath "{core}"))' in profile
    for line in profile.splitlines():
        if git in line or core in line:
            assert "file-write" not in line
    assert f'(subpath "{_VERSIONED}/usr/bin")' not in profile


def test_darwin_profile_denies_bundle_subpaths_with_frameworks(rig, monkeypatch):
    _, profile = _darwin_profile(rig, monkeypatch, dirs=_FRAMEWORKS)
    lines = profile.splitlines()
    assert lines[:2] == ["(version 1)", "(deny default)"]
    assert "(allow default)" not in profile
    for path in (
        "/Applications",
        "/Applications/Xcode.app",
        "/Applications/Xcode.app/Contents",
        "/Applications/Xcode_16.2.app",
        "/Applications/Xcode_16.2.app/Contents",
    ):
        assert f'(subpath "{path}")' not in profile
    for line in lines:
        if "Frameworks" in line:
            assert "file-write" not in line


def test_darwin_profile_allows_root_literal_and_startup_sysctls(rig, monkeypatch):
    _, profile = _darwin_profile(rig, monkeypatch)
    assert profile.count('(allow file-read-data (literal "/"))') == 1
    for name in ("kern.bootargs", "security.mac.lockdown_mode_state"):
        assert f'(sysctl-name "{name}")' in profile
    assert '(subpath "/")' not in profile


def test_darwin_profile_denies_broad_and_new_writes(rig, monkeypatch):
    ws, profile = _darwin_profile(rig, monkeypatch)
    lines = profile.splitlines()
    assert lines[:2] == ["(version 1)", "(deny default)"]
    assert "(allow default)" not in profile
    broad = {
        "/",
        "/Users",
        "/private",
        "/var",
        "/var/select",
        "/private/var",
        "/private/var/db",
        "/Applications",
        "/System",
        "/System/Volumes",
        "/Library",
    }
    broad |= {
        "/Applications/Xcode.app",
        "/Applications/Xcode.app/Contents",
        "/Applications/Xcode_16.2.app",
        "/Applications/Xcode_16.2.app/Contents",
    }
    for path in broad:
        assert f'(subpath "{path}")' not in profile
    assert "Info.plist" in profile
    writes = [
        line for line in lines if line.startswith("(allow ") and "file-write" in line
    ]
    assert writes == [
        '(allow file-write-data (literal "/dev/null"))',
        *(
            f'(allow file-read* file-write* file-map-executable (subpath "{path}"))'
            for path in (ws.checkout, ws.runtime)
        ),
    ]
    for path in (ws.checkout, ws.runtime):
        assert f'(deny file-write-unlink (literal "{path}"))' in profile
    assert f'(deny file-write* (subpath "{ws.checkout}/.beads"))' in profile
    assert "network-outbound" not in profile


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
            skip_or_fail_isolation("bubblewrap namespaces unavailable")
    elif sys.platform != "darwin" or not Path("/usr/bin/sandbox-exec").exists():
        assert not isolation.probe_isolation(rig.repo)
        skip_or_fail_isolation("no worker isolation primitive")

    reason = isolation.isolation_unavailable_reason(rig.repo)
    assert reason is None, reason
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
                _worker_argv(
                    _WORKER,
                    str(fd),
                    str(online),
                    *map(str, protected),
                    str(rig.origin),
                )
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


@pytest.mark.parametrize("value", ["1", "0", "true", None])
def test_require_isolation_guard(monkeypatch, value):
    if value is None:
        monkeypatch.delenv(REQUIRE_ISOLATION, raising=False)
    else:
        monkeypatch.setenv(REQUIRE_ISOLATION, value)
    outcome = pytest.fail.Exception if value == "1" else pytest.skip.Exception
    with pytest.raises(outcome, match="canary failed \\(stage=relay"):
        skip_or_fail_isolation("canary failed (stage=relay, returncode=1): boom")


@pytest.mark.parametrize("stage", ["offline", "relay"])
def test_canary_reason_names_stage_returncode_and_stderr(rig, monkeypatch, stage):
    ws = _allocate(rig, "one")
    noise = b"x" * 5000 + "\xff tail: claude exited 99".encode("latin-1")

    async def failing(self, profile, argv):
        proc = Mock(returncode=7)

        async def communicate():
            return b"", noise

        proc.communicate = communicate
        return proc

    monkeypatch.setattr(WorkerSandbox, "_spawn", failing)
    scratch = tempfile.TemporaryDirectory

    def writable(*args, dir=None, **kwargs):
        # The canary stages under /tmp; a read-only /tmp must not hide the reason.
        return scratch(*args, dir=None if dir == "/tmp" else dir, **kwargs)

    monkeypatch.setattr(isolation.tempfile, "TemporaryDirectory", writable)

    def unused_socket(*args):
        # The spawn is faked, so the canary's listeners are never connected.
        fake = MagicMock()
        fake.__enter__.return_value = fake
        fake.getsockname.return_value = ("127.0.0.1", 1)
        return fake

    monkeypatch.setattr(
        isolation, "socket", Mock(socket=unused_socket, AF_UNIX=socket.AF_UNIX)
    )
    relay = RelaySettings(port=1, token="t") if stage == "relay" else None
    sandbox = WorkerSandbox(ws, relay)
    with pytest.raises(IsolationError) as caught:
        asyncio.run(sandbox._check(([], {})))
    message = str(caught.value)
    assert f"stage={stage}" in message
    assert "returncode=7" in message
    assert message.endswith("tail: claude exited 99")
    assert "\ufffd" in message
    assert len(message) < 2200


def test_canary_reason_names_signal():
    message = isolation._canary_failure("offline", -6, b"")
    assert "returncode=-6, signal=SIGABRT" in message
    assert message.endswith("<no stderr>")
    assert "signal=" not in isolation._canary_failure("offline", 1, b"")
    assert "signal=" not in isolation._canary_failure("offline", -999, b"")


def test_canary_reason_reported_by_probe(rig, monkeypatch):
    def unavailable(name):
        raise IsolationError(f"worker isolation requires {name}")

    monkeypatch.setattr(isolation, "_binary", unavailable)
    reason = isolation.isolation_unavailable_reason(rig.repo)
    assert reason is not None and "worker isolation requires" in reason
    assert not isolation.probe_isolation(rig.repo)


def _workflow_step(text: str, name: str) -> str:
    start = text.index(f"- name: {name}\n")
    end = text.find("\n      - name:", start)
    return text[start:] if end < 0 else text[start:end]


def test_workflow_requires_worker_isolation():
    text = (Path(__file__).parents[1] / ".github/workflows/test.yml").read_text()
    gate = _workflow_step(text, "Run comprehensive hermetic pytest gate")
    env = gate[gate.index("env:") : gate.index("run:")]
    assert f'{REQUIRE_ISOLATION}: "1"' in env
    prereq = _workflow_step(text, "Install sandbox prereq (Linux only)")
    assert "if: runner.os == 'Linux'" in prereq
    assert "apt-get install -y bubblewrap" in prereq
    assert "/proc/sys/kernel/apparmor_restrict_unprivileged_userns" in prereq
    assert "sysctl -w kernel.apparmor_restrict_unprivileged_userns=0" in prereq


def test_workflow_prints_worker_isolation_denials_on_macos():
    text = (Path(__file__).parents[1] / ".github/workflows/test.yml").read_text()
    gate = _workflow_step(text, "Run comprehensive hermetic pytest gate")
    assert f'{REQUIRE_ISOLATION}: "1"' in gate
    step = _workflow_step(text, "Print macOS sandbox denials")
    assert "if: failure() && runner.os == 'macOS'" in step
    assert "log show --last 20m --style compact" in step
    assert 'sender == "Sandbox"' in step
    assert text.index("Print macOS sandbox denials") > text.index(
        "Run comprehensive hermetic pytest gate"
    )


@pytest.mark.parametrize("reason", [None, "worker isolation canary failed"])
def test_preflight_keeps_bool_probe(rig, monkeypatch, reason):
    monkeypatch.setattr(isolation, "isolation_unavailable_reason", lambda repo: reason)
    assert preflight.probe_isolation(rig.repo) is (reason is None)
    tracker = Mock(binary="bd")
    if reason is None:
        monkeypatch.setattr(preflight, "probe_transport", lambda: None)
        preflight.check_start(
            GitClient(rig.repo), tracker, "main", Mock(), CodeGraphMode.OFF
        )
    else:
        with pytest.raises(preflight.StartupError, match="requires worker isolation"):
            preflight.check_start(
                GitClient(rig.repo), tracker, "main", Mock(), CodeGraphMode.OFF
            )
    assert tracker.method_calls == [call.require_parallel_guards()]
