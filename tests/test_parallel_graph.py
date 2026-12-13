"""Conflict evidence at the integration checkout, without a live index."""

from __future__ import annotations

from pathlib import Path
from typing import Any

import pytest

from ortus.core.codegraph import (
    SYNC_FAILED,
    SYNC_FRESH,
    SYNC_SKIPPED,
    CodeGraphAdapter,
    CodeGraphMode,
    CodeGraphProbe,
    CodeGraphRpcError,
    CodeGraphSync,
    CodeGraphUnavailable,
)
from ortus.core.git import GitClient
from ortus.core.parallel.conflicts import Conflict, conflict_graph
from ortus.core.parallel.scope import WorkScope, parse_scope
from tests.parallel_support import git
from tests.test_parallel_scope import _issue


class Graph(CodeGraphAdapter):
    def __init__(self) -> None:
        self.available = True
        self.freshness = SYNC_FRESH
        self.events: list[str] = []
        self.answers: dict[tuple[str, int], str | Exception] = {}

    def probe(self, repo: Path, mode: CodeGraphMode, **kwargs: Any) -> CodeGraphProbe:
        self.events.append("probe")
        return CodeGraphProbe(mode, True, True, self.available)

    def refresh(
        self, repo: Path, probe: CodeGraphProbe, **kwargs: Any
    ) -> CodeGraphSync:
        self.events.append("refresh")
        return CodeGraphSync(self.freshness)

    def mcp_tools_call(self, repo: Path, query: str, **kwargs: Any) -> dict[str, Any]:
        assert kwargs["tool"] == "codegraph_callers"
        assert len(query) < 120
        args = kwargs["arguments"]
        symbol = args["symbol"]
        change = f"{args['file']}::{symbol}"
        self.events.append(change)
        answer = self.answers.get(
            (change, args["offset"]), f'No callers found for "{symbol}"'
        )
        if isinstance(answer, Exception):
            raise answer
        return {"content": [{"type": "text", "text": answer}]}


def _checkout(repo: Path) -> GitClient:
    git(repo, "init", "-q")
    for name in ("Api.py", "view.py", "reader.py"):
        (repo / name).touch()
    git(repo, "add", ".")
    git(
        repo,
        "-c",
        "user.name=Test",
        "-c",
        "user.email=test@example.org",
        "commit",
        "-qm",
        "base",
    )
    return GitClient(repo)


def test_matrix(tmp_path: Path) -> None:
    adapter = Graph()
    client = GitClient(tmp_path)
    change = "Api.py::Service.read"
    other = "reader.py::load"
    scopes = {
        "a": parse_scope(
            tmp_path,
            _issue(
                writes=["Café.py"], changes=[change], uses=[other], exclusive=["DB:1"]
            ),
        ),
        "b": parse_scope(
            tmp_path,
            _issue(
                writes=["Cafe\u0301.py"],
                changes=[change, other],
                uses=[change],
                exclusive=["db:1"],
            ),
        ),
        "c": parse_scope(tmp_path, _issue(uses=[change])),
        "d": parse_scope(tmp_path, _issue(uses=[change])),
        "e": WorkScope("stale"),
    }
    edges = conflict_graph(
        client, "oid", scopes, adapter=adapter, mode=CodeGraphMode.OFF
    )
    use = Conflict("change-use", "api.py::service.read")
    assert edges == {
        ("a", "b"): (
            Conflict("change", "api.py::service.read"),
            use,
            Conflict("change-use", "reader.py::load"),
            Conflict("exclusive", "db:1"),
            Conflict("write", "café.py"),
        ),
        **{(x, y): (use,) for x in "ab" for y in "cd"},
        **{(x, "e"): (Conflict("solo", "e:stale"),) for x in "abcd"},
    }
    assert list(edges) == sorted(edges)
    assert not adapter.events


def test_caller(tmp_path: Path) -> None:
    client = _checkout(tmp_path)
    adapter = Graph()
    change = "Api.py::Service.read"
    adapter.answers[change, 0] = (
        "**Callers of Service.read (1 found)**\n\n"
        "- load (method) - view.py:15, 22\n\n"
        "> Showing 1 of 2 callers; pass `offset: 1` for the next page."
    )
    adapter.answers[change, 1] = (
        "**Callers of Service.read (1 found)**\n\n"
        "- main (function) - reader.py:4 — via callback registration\n\n"
        "> Showing callers 2-2 of 2."
    )
    scopes = {
        "a": parse_scope(tmp_path, _issue(changes=[change])),
        "b": parse_scope(tmp_path, _issue(changes=["view.py::View.load"])),
        "c": parse_scope(tmp_path, _issue(writes=["reader.py"])),
        "d": parse_scope(tmp_path, _issue(uses=["view.py::View.load"])),
    }
    oid = client.head_oid()
    expected = {
        ("a", "b"): (Conflict("caller", "api.py::service.read", "view.py::view.load"),),
        ("a", "c"): (Conflict("caller", "api.py::service.read", "reader.py::main"),),
        ("b", "d"): (Conflict("change-use", "view.py::view.load"),),
    }
    for order in (scopes, dict(reversed(scopes.items()))):
        adapter.events.clear()
        assert (
            conflict_graph(
                client, oid, order, adapter=adapter, mode=CodeGraphMode.REQUIRED
            )
            == expected
        )
        assert adapter.events == [
            "probe",
            "refresh",
            change,
            change,
            "view.py::View.load",
        ]

    scopes["c"] = parse_scope(tmp_path, _issue(writes=["new.py"]))
    edges = conflict_graph(
        client, oid, scopes, adapter=adapter, mode=CodeGraphMode.REQUIRED
    )
    assert ("a", "c") not in edges
    git(
        tmp_path,
        "-c",
        "user.name=Test",
        "-c",
        "user.email=test@example.org",
        "commit",
        "--allow-empty",
        "-qm",
        "advance",
    )
    with pytest.raises(CodeGraphUnavailable, match="HEAD"):
        conflict_graph(
            client, oid, scopes, adapter=adapter, mode=CodeGraphMode.REQUIRED
        )
    adapter.answers.clear()
    edges = conflict_graph(
        client, client.head_oid(), scopes, adapter=adapter, mode=CodeGraphMode.REQUIRED
    )
    assert list(edges) == [("b", "d")]


def test_policy(tmp_path: Path) -> None:
    client = _checkout(tmp_path)
    oid = client.head_oid()
    change = "Api.py::Service.read"
    scopes = {
        "a": parse_scope(tmp_path, _issue(changes=[change], writes=["Api.py"])),
        "b": parse_scope(tmp_path, _issue(writes=["Api.py"])),
        "c": parse_scope(tmp_path, _issue(writes=["view.py"])),
    }
    logs: list[str] = []

    def check(adapter: Graph, mode: CodeGraphMode = CodeGraphMode.AUTO) -> None:
        logs.clear()
        edges = conflict_graph(
            client, oid, scopes, adapter=adapter, mode=mode, log=logs.append
        )
        unresolved = Conflict("unresolved", "api.py::service.read")
        assert edges == {
            ("a", "b"): (unresolved, Conflict("write", "api.py")),
            ("a", "c"): (unresolved,),
        }
        assert any("reduced coverage" in line for line in logs)

    for fault in ("missing", SYNC_FAILED, SYNC_SKIPPED, "rpc", "stale", "partial"):
        adapter = Graph()
        if fault == "missing":
            adapter.available = False
        elif fault in (SYNC_FAILED, SYNC_SKIPPED):
            adapter.freshness = fault
        elif fault == "rpc":
            adapter.answers[change, 0] = CodeGraphRpcError("unreachable")
        elif fault == "stale":
            adapter.answers[change, 0] = (
                '⚠ stale index\nNo callers found for "Service.read"'
            )
        else:
            adapter.answers[change, 0] = (
                "**Callers of Service.read (2 found)**\n- f (function) - view.py:4"
            )
        with pytest.raises(CodeGraphUnavailable):
            conflict_graph(
                client, oid, scopes, adapter=adapter, mode=CodeGraphMode.REQUIRED
            )
        check(adapter)

    adapter = Graph()
    for answer in (
        'Symbol "Service.read" not found in the codebase',
        "**Callers of Service.read — 2 distinct definitions (narrow with `file`)**",
        'No callers found for "Service.read"\n\n> **Note:** no definition matches file',
    ):
        adapter.answers[change, 0] = answer
        check(adapter)
    adapter.answers.clear()
    scopes["a"] = parse_scope(
        tmp_path, _issue(changes=["new.py::new"], writes=["Api.py"])
    )
    check_new = conflict_graph(
        client, oid, scopes, adapter=adapter, mode=CodeGraphMode.AUTO
    )
    assert check_new["a", "c"] == (Conflict("unresolved", "new.py::new"),)
