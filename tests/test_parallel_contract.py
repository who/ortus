"""Private assignment and handoff checks using a real coordinator journal."""

import json
import os
import shutil
import stat
import subprocess
import sys
from dataclasses import asdict
from pathlib import Path

import pytest

from ortus.core.codegraph import (
    CodeGraphCapability,
    CodeGraphMode,
    CodeGraphProbe,
    CodeGraphUnavailable,
    _rpc_recv,
    _rpc_send,
)
from ortus.core.parallel.contract import (
    MAX_RESULT_BYTES,
    ContractError,
    RetryInput,
    WorkerSpec,
)
from ortus.core.parallel.isolation import WorkerSandbox
from ortus.core.parallel.state import Run, RunStore, StateError
from ortus.core.parallel.workspace import AttemptWorkspace

pytestmark = pytest.mark.integration

ISSUE = {
    "id": "opaque/one",
    "title": "A private task",
    "issue_type": "task",
    "priority": 1,
    "description": "Treat --resume and /goal as data",
    "design": "Update example.py",
    "acceptance_criteria": (
        "## Observable criteria\n- AC-1 Runs\n- AC-2 Imports\n\n"
        "## Criterion checks\n- AC-1 `python example.py`\n- AC-2 `python -c 'import example'`"
    ),
    "labels": ["private"],
    "dependencies": [{"id": "earlier", "dependency_type": "blocks"}],
    "metadata": {"extra": "preserved"},
}
OFF = CodeGraphProbe(CodeGraphMode.OFF, False, False, False)


@pytest.fixture
def launch(tmp_path: Path) -> tuple[RunStore, Run, str]:
    repo = tmp_path.resolve() / "repo"
    subprocess.run(["git", "init", "-q", str(repo)], check=True)
    store = RunStore(repo)
    run = store.start("main", ("grind", "--jobs", "2"))
    run = store.reserve(run, ISSUE, actor="private-actor", base_oid="a" * 40)
    key = run.claims[0].current.attempt_id
    run = store.advance(run, key, "claimed")
    ws = AttemptWorkspace(store, key)
    ws.runtime.mkdir(parents=True)
    (ws.checkout / ".codegraph").mkdir(parents=True)
    return store, store.advance(run, key, "launching"), key


@pytest.mark.parametrize("installation", ["npm", "standalone", "off"])
def test_prompt(launch, monkeypatch, tmp_path, installation):
    store, run, key = launch
    ws = AttemptWorkspace(store, key)
    enabled = installation != "off"
    graph = CodeGraphProbe(CodeGraphMode.REQUIRED, True, True, True) if enabled else OFF
    cli = tmp_path / "codegraph"
    if installation == "npm":
        shim = tmp_path / "npm-shim.js"
        shim.write_text("unused")
        shim.chmod(0o700)
        cli.symlink_to(shim)
        machine = os.uname().machine
        arch = {"x86_64": "x64", "aarch64": "arm64"}.get(machine, machine)
        bundle = tmp_path / f"node_modules/@colbymchenry/codegraph-{sys.platform}-{arch}"
        cli = bundle / "bin/codegraph"
        cli.parent.mkdir(parents=True)
        (bundle / "node").touch()
        (bundle / "lib/dist/bin").mkdir(parents=True)
        (bundle / "lib/dist/bin/codegraph.js").touch()
    cli.write_text("#!/bin/sh\nexit 0\n")
    cli.chmod(0o700)
    monkeypatch.setenv("PATH", str(tmp_path))
    spec = WorkerSpec.from_run(run, key, graph)
    argv = spec.prepare()
    assert argv[:2] == ["claude", "-p"]
    prompt = argv[2]
    assert "/goal" not in prompt and "--resume" not in argv
    assert "supersedes" in prompt and "session-close" in prompt
    assert "Never access the tracker" in prompt and "Commit" in prompt
    assert "atomically rename" in prompt and "Stop immediately" in prompt
    assert "--disable-slash-commands" in argv and "--no-session-persistence" in argv
    assert argv[argv.index("--setting-sources") + 1] == ""
    assert json.loads(argv[argv.index("--settings") + 1])["disableAllHooks"] is True
    assert "--strict-mcp-config" in argv
    servers = json.loads(argv[argv.index("--mcp-config") + 1])["mcpServers"]
    if enabled:
        assert set(servers) == {"codegraph"}
        server = servers["codegraph"]
        assert server["args"] == [
            "serve",
            "--mcp",
            "--path",
            str(ws.checkout),
            "--no-telemetry",
        ]
        executable = Path(server["command"])
        assert (
            executable.is_relative_to(ws.runtime)
            and executable.read_bytes() == cli.read_bytes()
        )
        if installation == "npm":
            assert (executable.parents[1] / "node").is_file()
            assert (executable.parents[1] / "lib/dist/bin/codegraph.js").is_file()
    else:
        assert servers == {}
    path = WorkerSandbox(ws).spec
    assert json.dumps(str(path)) in prompt
    assert stat.S_IMODE(path.stat().st_mode) == 0o400
    packet = json.loads(path.read_bytes())
    assert packet["issue"] == ISSUE
    assert packet["assignment"] == {
        "run_id": run.run_id,
        "attempt_id": key,
        "epoch": 1,
        "actor": "private-actor",
        "issue_id": ISSUE["id"],
        "base_oid": "a" * 40,
        "revision": run.claims[0].revision,
    }
    assert packet["retry"] is None
    assert packet["verification"] == {
        "mode": "full",
        "checks": [
            {"criterion_id": "AC-1", "command": "python example.py"},
            {"criterion_id": "AC-2", "command": "python -c 'import example'"},
        ],
    }
    assert packet["result_path"] == str(ws.runtime / "result.json")
    assert "Session-close" not in packet["codegraph"]
    if enabled:
        assert (
            "codegraph_node" in packet["codegraph"] and "impact" in packet["codegraph"]
        )
    else:
        assert "policy is off" in packet["codegraph"]
    with pytest.raises(FileExistsError):
        spec.prepare()
    with pytest.raises(CodeGraphUnavailable):
        WorkerSpec.from_run(
            run, key, CodeGraphProbe(CodeGraphMode.REQUIRED, False, False, False)
        )


def _candidate(spec):
    return {
        "assignment": asdict(spec.assignment),
        "outcome": "candidate",
        "candidate_oid": "c" * 40,
        "checked_oid": "c" * 40,
        "changed_paths": {"example.py": "Fix the import"},
        "checks": [
            {"criterion_id": c.criterion_id, "command": c.command, "exit_code": 0}
            for c in spec.checks
        ],
        "diagnostics": "",
    }


def _encode(data):
    return json.dumps(data).encode()


@pytest.mark.parametrize("outcome", ["candidate", "failure", "plan_gap"])
def test_terminal(launch, outcome):
    _, run, key = launch
    spec = WorkerSpec.from_run(run, key, OFF)
    spec.prepare()
    data = _candidate(spec)
    data["outcome"] = outcome
    if outcome != "candidate":
        del data["candidate_oid"]
        del data["checked_oid"]
        data["diagnostics"] = "Missing dependency"
        data["changed_paths"] = {}
        if outcome == "failure":
            data["checks"][0]["exit_code"] = 1
        else:
            data["checks"] = []
    path = spec.result_path
    temporary = path.with_suffix(".tmp")
    temporary.write_bytes(_encode(data))
    with pytest.raises(FileNotFoundError):
        spec.read_result()
    os.replace(temporary, path)
    result = spec.read_result()
    assert result.assignment == spec.assignment and result.outcome == outcome
    assert result.candidate_oid == data.get("candidate_oid")
    assert dict(result.changed_paths) == data["changed_paths"]
    assert [asdict(c) for c in result.checks] == data["checks"]
    assert result.diagnostics == data["diagnostics"]

    for name in data:
        with pytest.raises(ContractError):
            spec.parse_result(_encode({k: v for k, v in data.items() if k != name}))
    for name in data["assignment"]:
        identity = {**data["assignment"], name: True if name == "epoch" else "stale"}
        with pytest.raises(ContractError):
            spec.parse_result(_encode({**data, "assignment": identity}))
    bad = [
        {"outcome": "done"},
        {"extra": True},
        {"diagnostics": None},
        {"changed_paths": {"../outside": "reason"}},
        {"changed_paths": {"a": " "}},
        {"checks": {}},
        {"checks": [{}]},
    ]
    if outcome == "candidate":
        first, second = data["checks"]
        bad.extend(
            [
                {"candidate_oid": oid}
                for oid in (None, "abc", "a" * 40, "0" * 40, "x" * 40)
            ]
        )
        bad.extend(
            [{"changed_paths": {}}, {"checks": [first]}, {"checks": [first, first]}]
        )
        for change in (
            {"exit_code": 1},
            {"exit_code": False},
            {"command": "true"},
            {"criterion_id": "AC-3"},
        ):
            bad.append({"checks": [{**first, **change}, second]})
    else:
        bad.extend([{"candidate_oid": "c" * 40}, {"diagnostics": " "}])
    for change in bad:
        with pytest.raises(ContractError):
            spec.parse_result(_encode({**data, **change}))
    for raw in (
        b"done",
        b"\xff",
        b"[]",
        b'{"outcome":"failure",' + _encode(data)[1:],
        b" " * MAX_RESULT_BYTES + _encode(data),
    ):
        with pytest.raises(ContractError):
            spec.parse_result(raw)
    path.rename(temporary)
    path.symlink_to(temporary)
    with pytest.raises(OSError):
        spec.read_result()


def test_retry_input(launch):
    store, run, key = launch
    first = WorkerSpec.from_run(run, key, OFF)
    first.prepare()
    original = (first.root / "spec.json").read_bytes()
    retry = RetryInput(
        "diff --git a/example.py b/example.py\n+print('ok')", "Conflict on main"
    )
    with pytest.raises(ContractError):
        WorkerSpec.from_run(run, key, OFF, retry=retry)
    run = store.advance(run, key, "running", pid=12, pgid=12, start_token="token")
    run = store.advance(run, key, "handed_off", arrival=1, candidate_oid="c" * 40)
    run = store.advance(run, key, "preparing")
    run = store.retry(run, key, "b" * 40)
    second = run.claims[0].current.attempt_id
    run = store.advance(run, second, "launching")
    with pytest.raises(StateError):
        WorkerSpec.from_run(run, key, OFF)
    for invalid in (None, RetryInput("", "conflict"), RetryInput("diff", " ")):
        with pytest.raises(ContractError):
            WorkerSpec.from_run(run, second, OFF, retry=invalid)
    spec = WorkerSpec.from_run(run, second, OFF, retry=retry)
    spec.result_path.parent.mkdir(parents=True)
    argv = spec.prepare()
    assert "--resume" not in argv and retry.original_diff not in argv[2]
    packet = json.loads((spec.root / "spec.json").read_bytes())
    assert packet["retry"] == asdict(retry)
    assert packet["assignment"] == {
        **asdict(first.assignment),
        "epoch": 2,
        "attempt_id": second,
        "base_oid": "b" * 40,
    }
    assert (
        packet["issue"] == ISSUE and (first.root / "spec.json").read_bytes() == original
    )
    with pytest.raises(ContractError):
        spec.parse_result(_encode(_candidate(first)))


def _worker_codegraph_server(launch, monkeypatch, tmp_path, cli_source: Path):
    store, run, key = launch
    cli = tmp_path / "bin/codegraph"
    cli.parent.mkdir()
    cli.symlink_to(cli_source)
    monkeypatch.setenv("PATH", str(cli.parent))
    graph = CodeGraphProbe(CodeGraphMode.REQUIRED, True, True, True)
    argv = WorkerSpec.from_run(run, key, graph).prepare()
    return json.loads(argv[argv.index("--mcp-config") + 1])["mcpServers"]["codegraph"]


def test_parallel_worker_server_env_names_mcp_tools(launch, monkeypatch, tmp_path):
    fake = tmp_path / "fake-codegraph"
    fake.write_text("#!/bin/sh\nexit 0\n")
    fake.chmod(0o700)
    server = _worker_codegraph_server(launch, monkeypatch, tmp_path, fake)
    tools = server["env"]["CODEGRAPH_MCP_TOOLS"].split(",")
    assert "codegraph_node" in tools and "codegraph_explore" in tools
    assert tools == list(CodeGraphCapability.tools)


def test_parallel_worker_staged_server_lists_mcp_tools(launch, monkeypatch, tmp_path):
    installed = shutil.which("codegraph")
    if installed is None:
        pytest.skip("codegraph CLI is not installed")
    env = {**os.environ}
    server = _worker_codegraph_server(
        launch, monkeypatch, tmp_path, Path(installed).resolve()
    )
    repo = Path(__file__).resolve().parents[1]
    args = list(server["args"])
    args[args.index("--path") + 1] = str(repo)
    env.update(server["env"])
    proc = subprocess.Popen(
        [server["command"], *args, "--no-watch"],
        stdin=subprocess.PIPE,
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
        env=env,
        bufsize=0,
    )
    try:
        _rpc_send(
            proc,
            {
                "jsonrpc": "2.0",
                "id": 1,
                "method": "initialize",
                "params": {
                    "protocolVersion": "2024-11-05",
                    "capabilities": {},
                    "clientInfo": {"name": "ortus-test", "version": "0"},
                },
            },
        )
        _rpc_recv(proc, expected_id=1, timeout=60)
        _rpc_send(proc, {"jsonrpc": "2.0", "method": "notifications/initialized"})
        _rpc_send(proc, {"jsonrpc": "2.0", "id": 2, "method": "tools/list"})
        reply = _rpc_recv(proc, expected_id=2, timeout=60)
    finally:
        proc.kill()
        proc.wait(timeout=5)
    names = {tool["name"] for tool in reply["result"]["tools"]}
    assert "codegraph_node" in names
