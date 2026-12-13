"""Fail-closed worker launches. Only the checkout and runtime are writable."""

from __future__ import annotations

import asyncio
import json
import os
import secrets
import shutil
import signal
import socket
import stat
import subprocess
import sys
import tempfile
from dataclasses import dataclass
from pathlib import Path

import h11

from ortus.core.claude import _seatbelt_literal
from ortus.core.git import GitClient
from ortus.core.parallel import transport
from ortus.core.parallel.budget import SuiteLease
from ortus.core.parallel.state import RunStore, StateError
from ortus.core.parallel.transport import RelaySettings, probe_relay
from ortus.core.parallel.workspace import AttemptWorkspace

_SYSTEM = ("/bin", "/usr/bin", "/usr/lib", "/usr/libexec")
_LINUX = _SYSTEM + ("/lib", "/lib64", "/usr/lib64", "/usr/share/git-core")
_MAC = _SYSTEM + (
    "/System/Library",
    "/Library/Developer/CommandLineTools",
    "/Applications/Xcode.app/Contents/Developer",
)
# /usr/bin/git, which workers still resolve through PATH, is an xcrun shim:
# before running the real tool it reads the selected developer directory
# through this link and maps the dyld shared cache, which macOS 13+ keeps
# outside /System/Library. The canary itself runs neither shim (see
# _canary_python and _canary_git), so nothing here exists for xcodebuild.
_XCRUN_SELECTION = ("/private/var/db/xcode_select_link",)
_XCRUN_DIRS = ("/private/var/select",)
# xcode-select reads its developer_dir link under the path as named, and
# seatbelt checks that spelling, so /var and /private/var both need rules.
_XCODE_SELECT_LINKS = (
    "/var/select",
    "/var/select/developer_dir",
    "/private/var/select",
    "/private/var/select/developer_dir",
)
_XCODE_SELECT_METADATA = ("/var", "/private/var")
_MAC_DYLD = (
    "/System/Volumes/Preboot/Cryptexes/OS",
    "/System/Cryptexes/OS",
    "/private/var/db/dyld",
)
_PYTHON = "/usr/bin/python3"
_GIT = "/usr/bin/git"
_CLT = "/Library/Developer/CommandLineTools"
# Install prefixes too broad to expose whole: an interpreter found directly
# under one of these is refused rather than granting the tree.
_BROAD_PREFIXES = (
    "/",
    "/usr",
    "/usr/local",
    "/opt",
    "/opt/homebrew",
    "/Users",
    "/Applications",
    "/Library",
    "/System",
    "/private",
    "/var",
)
_SOCKET = "/run/ortus/model.sock"
_Profile = tuple[list[str], dict[str, str]]


def _seatbelt_escape(path: str) -> str:
    """Escape a path for a Seatbelt literal without resolving its links."""
    return path.replace("\\", "\\\\").replace('"', '\\"')


# This trusted bootstrap runs before confinement. Only the checked sandbox
# prefix can be exec'd, and only after the coordinator commits the receipt.
_GATE = """
import os, sys
if os.read(0, 1) != b"G":
    sys.exit(125)
os.dup2(os.open(os.devnull, os.O_RDONLY), 0)
os.execv(sys.argv[1], sys.argv[1:])
"""

# Load the bridge from the read-only toolchain, never the candidate checkout,
# venv or user site. The capability travels in the private environment only.
_BRIDGE = """
import asyncio, os, sys
from pathlib import Path
sys.path.insert(0, "/run/ortus")
from transport import RelaySettings

async def run():
    settings = RelaySettings(os.environ.pop("ANTHROPIC_AUTH_TOKEN"),
                             Path(sys.argv[1]), coordinator_netns=int(sys.argv[2]))
    async with settings.worker_environment() as env:
        child = await asyncio.create_subprocess_exec(
            *sys.argv[3:], env={**os.environ, **env}, close_fds=True)
        return await child.wait()

sys.exit(asyncio.run(run()))
"""


class IsolationError(RuntimeError):
    """No worker may start with this configuration."""


def _developer_dir() -> str | None:
    """The active developer directory, or None when it cannot be named."""
    tool = shutil.which("xcode-select")
    if not tool:
        return None
    try:
        found = subprocess.run(
            [tool, "-p"], capture_output=True, text=True, timeout=5, check=True
        ).stdout.strip()
    except (OSError, subprocess.SubprocessError):
        return None
    return found or None


def _mac_toolchain() -> list[str]:
    """Resolved, existing macOS toolchain roots, none nested in another.

    Seatbelt matches resolved paths, so a symlinked Xcode.app or a versioned
    developer directory would never match the unresolved name.
    """
    candidates = [*_MAC, _developer_dir()]
    resolved: list[str] = []
    for entry in candidates:
        if not entry:
            continue
        real = os.path.realpath(entry)
        if os.path.isdir(real) and real not in resolved:
            resolved.append(real)
    return [
        path
        for path in resolved
        if not any(
            other != path and Path(path).is_relative_to(other) for other in resolved
        )
    ]


def _xcode_contents() -> list[Path]:
    """The selected Xcode bundle's Contents directory, as named and resolved.

    Command Line Tools, a missing developer directory, or one outside an .app
    bundle yield nothing.
    """
    developer = _developer_dir()
    if not developer or not os.path.isdir(os.path.realpath(developer)):
        return []
    found: list[Path] = []
    for spelling in (developer, os.path.realpath(developer)):
        path = Path(spelling)
        contents = path.parent
        if (
            path.name == "Developer"
            and contents.name == "Contents"
            and contents.parent.suffix == ".app"
            and contents not in found
        ):
            found.append(contents)
    return found


def _xcode_info_plists() -> list[str]:
    """The selected Xcode bundle's Contents/Info.plist, as named and resolved.

    The xcrun shim stats this file beside the developer directory before it
    runs a tool.
    """
    return [str(contents / "Info.plist") for contents in _xcode_contents()]


def _shim(path: str) -> bool:
    """Whether a resolved macOS interpreter is a /usr/bin xcrun shim."""
    return Path(path).is_relative_to("/usr/bin")


def _canary_python() -> str:
    """The resolved interpreter that runs the canary.

    Linux keeps the system interpreter the bubblewrap toolchain binds. On
    macOS /usr/bin/python3 is an xcrun shim that falls back to xcodebuild, so
    the canary runs the real interpreter: this process's own, else its base
    installation's, else the first python3 on PATH outside /usr/bin.
    """
    if sys.platform == "linux":
        return _PYTHON
    candidates = [sys.executable, os.path.join(sys.base_prefix, "bin", "python3")]
    for directory in os.environ.get("PATH", "").split(os.pathsep):
        if directory and not _shim(os.path.realpath(directory)):
            candidates.append(os.path.join(directory, "python3"))
    for candidate in candidates:
        if not candidate:
            continue
        real = os.path.realpath(candidate)
        if os.path.isfile(real) and os.access(real, os.X_OK) and not _shim(real):
            return real
    raise IsolationError("worker isolation requires a non-shim python3")


def _canary_git() -> str:
    """The resolved git binary the canary runs.

    Linux keeps /usr/bin/git. On macOS /usr/bin/git is an xcrun shim that
    falls back to xcodebuild, so the canary runs the real binary: the Command
    Line Tools' own, else the selected developer directory's. Neither /usr/bin
    nor /bin is ever used there.
    """
    if sys.platform == "linux":
        return _GIT
    developer = _developer_dir()
    candidates = [os.path.join(_CLT, "usr", "bin", "git")]
    if developer:
        candidates.append(os.path.join(developer, "usr", "bin", "git"))
    for candidate in candidates:
        real = os.path.realpath(candidate)
        if (
            os.path.isfile(real)
            and os.access(real, os.X_OK)
            and not _shim(real)
            and not Path(real).is_relative_to("/bin")
        ):
            return real
    raise IsolationError("worker isolation requires a non-shim git")


def _git_core(git: str) -> str:
    """The git-core helper directory installed beside a resolved git binary."""
    return str(Path(git).parent.parent / "libexec" / "git-core")


def _python_prefix(python: str) -> str:
    """The narrowest install prefix holding a resolved interpreter's stdlib.

    That is the resolved base prefix when it contains the interpreter, else
    the directory above the interpreter's bin. A prefix that would expose a
    whole system or home tree is refused.
    """
    base = os.path.realpath(sys.base_prefix)
    if Path(python).is_relative_to(base) and base != "/":
        prefix = base
    else:
        prefix = str(Path(python).parent.parent)
    home = os.path.realpath(Path.home())
    if prefix in _BROAD_PREFIXES or Path(home).is_relative_to(prefix):
        raise IsolationError("python install prefix is too broad to allow")
    return prefix


def _binary(name: str) -> Path:
    found = shutil.which(name)
    if not found or not Path(found).is_file():
        raise IsolationError(f"worker isolation requires {name}")
    return Path(found).resolve(strict=True)


@dataclass(frozen=True)
class WorkerSandbox:
    """Supply ModelRelay settings for Claude only. Checks default to offline."""

    workspace: AttemptWorkspace
    relay: RelaySettings | None = None

    @property
    def spec(self) -> Path:
        return self.workspace.root / "spec.json"

    def _validate(self) -> None:
        ws = self.workspace
        if Path(ws.attempt_id).name != ws.attempt_id or ws.attempt_id in ("", ".."):
            raise IsolationError("unsafe attempt id")
        for path in (ws.root, ws.checkout, ws.runtime, self.spec):
            if path.resolve(strict=True) != path or not str(path).isprintable():
                raise IsolationError("unsafe worker path")
            info = path.stat()
            if path == self.spec:
                if not stat.S_ISREG(info.st_mode) or info.st_nlink != 1:
                    raise IsolationError("unsafe work spec")
            elif not stat.S_ISDIR(info.st_mode) or info.st_uid != os.getuid():
                raise IsolationError("unsafe worker directory")
        toolchain = _LINUX if sys.platform == "linux" else _mac_toolchain()
        for directory in toolchain:
            if ws.root.is_relative_to(Path(directory).resolve()):
                raise IsolationError("worker storage overlaps toolchain")
        beads = ws.checkout / ".beads"
        if beads.is_symlink() or (beads / "issues.jsonl").is_symlink():
            raise IsolationError("unsafe private tracker path")
        if self.relay and not self.relay.token:
            raise IsolationError("missing model capability")

    def _linux(self, tools: dict[str, Path]) -> list[str]:
        ws = self.workspace
        args = [
            str(_binary("/usr/bin/bwrap")),
            "--unshare-user",
            "--disable-userns",
            "--unshare-pid",
            "--unshare-net",
            "--unshare-ipc",
            "--unshare-uts",
            "--new-session",
            "--die-with-parent",
            "--cap-drop",
            "ALL",
            "--proc",
            "/proc",
            "--dev",
            "/dev",
        ]
        for directory in _LINUX:
            if Path(directory).is_dir():
                args.extend(["--ro-bind", directory, directory])
        for name, binary in tools.items():
            args.extend(["--ro-bind", str(binary), f"/run/ortus/bin/{name}"])
        for path in (ws.checkout, ws.runtime):
            args.extend(["--bind", str(path), str(path)])
        args.extend(["--ro-bind", str(self.spec), str(self.spec)])
        beads = ws.checkout / ".beads"
        if beads.exists():
            args.extend(["--ro-bind", str(beads), str(beads)])
        if self.relay:
            sock = self.relay.socket_path
            if (
                not sock
                or self.relay.port is not None
                or not self.relay.coordinator_netns
                or sock.resolve(strict=True) != sock
                or not sock.is_socket()
                or sock.stat().st_uid != os.getuid()
                or sock.stat().st_mode & 0o077
            ):
                raise IsolationError("unsafe model socket")
            args.extend(
                [
                    "--ro-bind",
                    str(sock),
                    _SOCKET,
                    "--ro-bind",
                    transport.__file__,
                    "/run/ortus/transport.py",
                    "--ro-bind",
                    str(Path(h11.__file__).parent),
                    "/run/ortus/h11",
                ]
            )
        return [*args, "--remount-ro", "/", "--chdir", str(ws.checkout), "--"]

    def _darwin(self, tools: dict[str, Path]) -> list[str]:
        ws = self.workspace
        rules = [
            "(version 1)",
            "(deny default)",
            "(allow process-fork process-exec)",
            "(allow signal (target same-sandbox))",
            '(allow sysctl-read (sysctl-name-prefix "hw.") '
            '(sysctl-name-prefix "kern.os") (sysctl-name "kern.argmax") '
            '(sysctl-name "kern.maxfilesperproc") (sysctl-name "kern.usrstack64"))',
            # libsystem_secinit reads these at startup and aborts when denied.
            '(allow sysctl-read (sysctl-name "kern.bootargs") '
            '(sysctl-name "security.mac.lockdown_mode_state"))',
            # The root directory entry only, never its subpaths.
            '(allow file-read-data (literal "/"))',
            '(allow file-read* (literal "/dev/null") (literal "/dev/random") (literal "/dev/urandom"))',
            '(allow file-write-data (literal "/dev/null"))',
            f'(allow file-read* (literal "{_seatbelt_literal(self.spec)}"))',
        ]
        for directory in (*_mac_toolchain(), *_MAC_DYLD):
            literal = _seatbelt_literal(Path(directory))
            rules.append(
                f'(allow file-read* file-map-executable (subpath "{literal}"))'
            )
        selection = {*_XCRUN_SELECTION, *map(os.path.realpath, _XCRUN_SELECTION)}
        for link in sorted(selection):
            # The link itself, not what it resolves to: _seatbelt_literal resolves.
            rules.append(f'(allow file-read* (literal "{_seatbelt_escape(link)}"))')
        for link in _XCODE_SELECT_LINKS:
            rules.append(f'(allow file-read* (literal "{_seatbelt_escape(link)}"))')
        for directory in _XCODE_SELECT_METADATA:
            rules.append(
                f'(allow file-read-metadata (literal "{_seatbelt_escape(directory)}"))'
            )
        for plist in _xcode_info_plists():
            # The bundle's Info.plist metadata only, never the bundle itself.
            rules.append(
                f'(allow file-read-metadata (literal "{_seatbelt_escape(plist)}"))'
            )
        python = _canary_python()
        # The canary's interpreter and its own install prefix, never a parent.
        for kind, path in (("subpath", _python_prefix(python)), ("literal", python)):
            rules.append(
                "(allow file-read* file-map-executable "
                f'({kind} "{_seatbelt_escape(path)}"))'
            )
        git = _canary_git()
        # The canary's real git and its own helper directory, never the bundle.
        for kind, path in (("literal", git), ("subpath", _git_core(git))):
            rules.append(
                "(allow file-read* file-map-executable "
                f'({kind} "{_seatbelt_escape(path)}"))'
            )
        for directory in _XCRUN_DIRS:
            literal = _seatbelt_literal(Path(directory))
            rules.append(f'(allow file-read* (subpath "{literal}"))')
        for binary in tools.values():
            rules.append(
                f'(allow file-read* file-map-executable (literal "{_seatbelt_literal(binary)}"))'
            )
        for path in (ws.checkout, ws.runtime):
            literal = _seatbelt_literal(path)
            rules.append(
                f'(allow file-read* file-write* file-map-executable (subpath "{literal}"))'
            )
            rules.append(f'(deny file-write-unlink (literal "{literal}"))')
        beads = _seatbelt_literal(ws.checkout / ".beads")
        rules.append(f'(deny file-write* (subpath "{beads}"))')
        if self.relay:
            port = self.relay.port
            if type(port) is not int or not 0 < port <= 65535 or self.relay.socket_path:
                raise IsolationError("unsafe model port")
            rules.append(f'(allow network-outbound (remote tcp "localhost:{port}"))')
        return [str(_binary("/usr/bin/sandbox-exec")), "-p", "\n".join(rules)]

    def _profile(self) -> _Profile:
        self._validate()
        env = self.workspace.environment
        tools = {"uv": _binary("uv")} if shutil.which("uv") else {}
        if self.relay:
            tools["claude"] = _binary("claude")
        bins = [str(self.workspace.runtime / "venv/bin"), "/usr/bin", "/bin"]
        if sys.platform == "linux":
            args = self._linux(tools)
            bins.insert(0, "/run/ortus/bin")
            if self.relay:
                env["ANTHROPIC_AUTH_TOKEN"] = self.relay.token
                args.extend(
                    [
                        _PYTHON,
                        "-IS",
                        "-c",
                        _BRIDGE,
                        _SOCKET,
                        str(self.relay.coordinator_netns),
                    ]
                )
        elif sys.platform == "darwin":
            args = self._darwin(tools)
            # A user installation can be a symlink to a versioned binary.
            # Allow the resolved executable only, never its whole directory.
            bins = [str(Path(shutil.which(name)).parent) for name in tools] + bins
            # /usr/bin/git is an xcrun shim: resolve git to the real binary
            # the profile already allows, ahead of /usr/bin.
            bins.insert(bins.index("/usr/bin"), str(Path(_canary_git()).parent))
            if self.relay:
                env.update(self.relay._environment(self.relay.port))
        else:
            raise IsolationError("unsupported worker isolation platform")
        env["PATH"] = os.pathsep.join(bins)
        return args, env

    async def _spawn(
        self, profile: _Profile, argv: list[str]
    ) -> asyncio.subprocess.Process:
        prefix, env = profile
        return await asyncio.create_subprocess_exec(
            *prefix,
            *argv,
            env=env,
            cwd=self.workspace.checkout,
            close_fds=True,
            start_new_session=True,
            stdin=subprocess.DEVNULL,
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
        )

    async def _check(self, profile: _Profile, *, synthetic: bool = False) -> None:
        ws = self.workspace
        common = ws.store.root.parent.parent
        script = Path(__file__).with_name("_canary.py").read_text()
        nonce = secrets.token_hex(16)
        with (
            tempfile.TemporaryDirectory(dir="/tmp") as scratch,
            tempfile.TemporaryDirectory(dir=ws.root.parent, prefix="probe-") as sibling,
            socket.socket() as listener,
            socket.socket(socket.AF_UNIX) as ipc,
        ):
            listener.bind(("127.0.0.1", 0))
            listener.listen()
            endpoint = str(Path(scratch) / "ipc")
            ipc.bind(endpoint)
            ipc.listen()
            private = [
                common / "HEAD",
                common / "config",
                ws.root / "owner",
                ws.logs / "setup.log",
                common.parent / ".beads/issues.jsonl",
                Path.home() / ".gitconfig",
                Path.home() / ".git-credentials",
            ]
            for path in (
                Path(sibling) / "checkout/.git/HEAD",
                Path(scratch) / ".beads/tracker",
                Path(scratch) / ".git-credentials",
                Path(scratch) / "origin.git/HEAD",
            ):
                path.parent.mkdir(exist_ok=True, parents=True)
                path.touch(mode=0o600)
                private.append(path)
            config = {
                "nonce": nonce,
                "spec": str(self.spec),
                "private": list(map(str, private)),
                "pid": os.getpid(),
                "port": listener.getsockname()[1],
                "ipc": endpoint,
                "model": self.relay is not None,
                "synthetic": synthetic,
                "git": _canary_git(),
            }
            if sys.platform == "linux":
                config["namespaces"] = {
                    kind: os.stat("/proc/self/ns/" + kind).st_ino
                    for kind in ("pid", "net", "ipc")
                }
            proc = await self._spawn(
                profile, [_canary_python(), "-IS", "-c", script, json.dumps(config)]
            )
            stage = "relay" if self.relay else "offline"
            try:
                stdout, stderr = await asyncio.wait_for(proc.communicate(), 15)
            except asyncio.TimeoutError as exc:
                raise IsolationError(
                    f"worker isolation canary failed (stage={stage}): "
                    "timed out after 15s"
                ) from exc
            finally:
                if proc.returncode is None:
                    proc.kill()
                    await proc.wait()
            if proc.returncode or stdout.strip() != nonce.encode():
                raise IsolationError(
                    _canary_failure(stage, proc.returncode, stderr or b"")
                )

    async def start(self, argv: list[str]) -> asyncio.subprocess.Process:
        """Run a backend argv or offline check only after proving its profile."""
        if not argv or not argv[0] or argv[0].startswith("-"):
            raise IsolationError("missing worker executable")
        profile = self._profile()
        await self._check(profile)
        return await self._spawn(profile, argv)

    async def start_gated(
        self, argv: list[str], *, lease: SuiteLease
    ) -> subprocess.Popen[bytes]:
        """Leave the session leader blocked on stdin until its owner releases it."""
        if not self.relay or not argv or argv[0] != "claude":
            raise IsolationError("expected a private Claude session")
        prefix, env = self._profile()
        env = lease.environment(env, self.workspace.runtime)
        await self._check((prefix, env))
        logs = self.workspace.logs
        with (
            (logs / "stdout.jsonl").open("xb") as out,
            (logs / "stderr.log").open("xb") as err,
        ):
            return subprocess.Popen(
                [sys.executable, "-IS", "-c", _GATE, *prefix, *argv],
                env=env,
                cwd=self.workspace.checkout,
                close_fds=True,
                start_new_session=True,
                stdin=subprocess.PIPE,
                stdout=out,
                stderr=err,
            )


_STDERR_TAIL = 2000


def _canary_failure(stage: str, returncode: int | None, stderr: bytes) -> str:
    """Name the failed stage, its exit status and a bounded stderr tail."""
    tail = stderr[-_STDERR_TAIL:].decode("utf-8", errors="replace").strip()
    status = f"returncode={returncode}"
    if returncode is not None and returncode < 0:
        try:
            status += f", signal={signal.Signals(-returncode).name}"
        except ValueError:
            pass
    return (
        f"worker isolation canary failed (stage={stage}, "
        f"{status}): {tail or '<no stderr>'}"
    )


async def _probe(workspace: AttemptWorkspace) -> None:
    offline = WorkerSandbox(workspace)
    offline.spec.write_text("{}")
    await offline._check(offline._profile())
    async with probe_relay() as relay:
        worker = WorkerSandbox(workspace, relay)
        await worker._check(worker._profile(), synthetic=True)


def isolation_unavailable_reason(repo: Path) -> str | None:
    """Run the isolation probe and return why it failed, or None on success."""
    try:
        with AttemptWorkspace.disposable(
            RunStore(repo), GitClient(repo).head_oid()
        ) as ws:
            asyncio.run(_probe(ws))
        return None
    except (
        OSError,
        RuntimeError,
        ValueError,
        asyncio.TimeoutError,
        subprocess.SubprocessError,
        StateError,
    ) as exc:
        return f"{type(exc).__name__}: {exc}" if str(exc) else type(exc).__name__


def probe_isolation(repo: Path) -> bool:
    """No claims, external connections or provider credentials during the probe."""
    return isolation_unavailable_reason(repo) is None
