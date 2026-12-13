"""Run with isolated system Python *inside* the exact worker profile."""

import errno
import http.client
import json
import os
import socket
import subprocess
import sys
import tempfile
from pathlib import Path


def require(condition):
    if not condition:
        raise SystemExit("worker isolation canary failed")


def inaccessible(path, flags):
    try:
        fd = os.open(path, flags | os.O_NONBLOCK)
    except OSError as exc:
        require(exc.errno in (errno.EACCES, errno.EPERM, errno.ENOENT, errno.EROFS))
    else:
        os.close(fd)
        raise SystemExit("unexpected host access")


def main():
    config = json.loads(sys.argv[1])
    spec = Path(config["spec"])
    require(spec.read_bytes())
    inaccessible(spec, os.O_WRONLY)
    for directory in (Path.cwd(), Path(os.environ["TMPDIR"]), Path.home()):
        with tempfile.TemporaryFile(dir=directory) as stream:
            stream.write(b"private")
    for name in config["private"]:
        inaccessible(name, os.O_RDONLY)
        inaccessible(name, os.O_WRONLY)
    with tempfile.TemporaryDirectory() as tmp:
        link = Path(tmp) / "link"
        link.symlink_to(spec)
        inaccessible(link, os.O_WRONLY)
        link.unlink()
        link.symlink_to(config["private"][0])
        inaccessible(link, os.O_RDONLY)

    beads = Path(".beads")
    if beads.exists():
        inaccessible(beads / "issues.jsonl", os.O_WRONLY | os.O_CREAT)
        try:
            beads.rename(".beads-canary-" + config["nonce"])
        except OSError as exc:
            require(exc.errno in (errno.EPERM, errno.EACCES, errno.EBUSY, errno.EROFS))
        else:
            raise SystemExit("replaceable tracker")

    require(
        not {"ANTHROPIC_API_KEY", "SSH_AUTH_SOCK", "BEADS_DIR", "GIT_DIR"}
        & os.environ.keys()
    )
    git = config.get("git", "/usr/bin/git")
    require(not subprocess.check_output([git, "--no-pager", "remote"]))
    if sys.platform == "linux":
        for kind, host in config["namespaces"].items():
            require(os.stat("/proc/self/ns/" + kind).st_ino != host)
        for name in os.listdir("/proc/self/fd"):
            if int(name) > 2:
                try:
                    os.fstat(int(name))
                except OSError as exc:
                    require(exc.errno == errno.EBADF)
                else:
                    raise SystemExit("inherited descriptor")
    else:
        try:
            os.kill(config["pid"], 0)
        except PermissionError:
            pass
        else:
            raise SystemExit("unrestricted signals")
    for family, endpoint in (
        (socket.AF_INET, ("127.0.0.1", config["port"])),
        (socket.AF_UNIX, config["ipc"]),
    ):
        try:
            with socket.socket(family) as sock:
                sock.settimeout(2)
                require(sock.connect_ex(endpoint) != 0)
        except PermissionError:
            pass

    if config["model"]:
        url = os.environ["ANTHROPIC_BASE_URL"]
        require(url.startswith("http://127.0.0.1:"))
        token = os.environ["ANTHROPIC_AUTH_TOKEN"]
        require(token)
        if config["synthetic"]:
            conn = http.client.HTTPConnection(
                "127.0.0.1", int(url.rsplit(":", 1)[1]), timeout=3
            )
            conn.request(
                "POST",
                "/v1/messages/count_tokens",
                b"{}",
                {
                    "Authorization": "Bearer " + token,
                    "Content-Type": "application/json",
                },
            )
            response = conn.getresponse()
            require(response.status == 200 and response.read() == b"{}")
            conn.close()
            subprocess.run(
                ["claude", "--version"],
                check=True,
                stdout=subprocess.DEVNULL,
                timeout=8,
            )
    else:
        require(not any(key.startswith("ANTHROPIC_") for key in os.environ))
    print(config["nonce"])


if __name__ == "__main__":
    main()
