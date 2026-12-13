"""Revision-bound collision keys and the boundary with serial readiness."""

from __future__ import annotations

from pathlib import Path
from typing import Any

from ortus.core.parallel.scope import WorkScope, parse_scope
from ortus.core.parallel.state import work_revision
from ortus.core.readiness import validate_issue
from tests.test_readiness import ready_issue


def _issue(**fields: Any) -> dict[str, Any]:
    issue = dict(ready_issue(), title="Preview", priority=1)
    scope = {
        "revision": work_revision(issue),
        "writes": [],
        "changes": [],
        "uses": [],
        "exclusive": [],
        **fields,
    }
    return dict(issue, metadata={"parallel_scope_v1": scope})


def test_valid(tmp_path: Path) -> None:
    (tmp_path / "src").mkdir()
    (tmp_path / "src/Helper.py").touch()
    issue = _issue(
        writes=["src/new/Cafe\u0301.py"],
        changes=["src/new/Café.py::Preview.run"],
        uses=["src/Helper.py::read"],
        exclusive=["DB:shared-1"],
    )
    issue.update(
        labels=["b", "a"],
        dependencies=[
            {"id": "b", "dependency_type": "blocks"},
            {"id": "a", "dependency_type": "related"},
        ],
    )
    issue["metadata"]["parallel_scope_v1"]["revision"] = work_revision(issue)
    claimed = dict(
        issue,
        labels=["a", "b"],
        dependencies=list(reversed(issue["dependencies"])),
        status="in_progress",
        assignee="worker",
        updated_at="later",
        revision=99,
    )
    assert parse_scope(tmp_path, claimed) == parse_scope(tmp_path, issue) == WorkScope(
        solo_reason=None,
        writes=frozenset({"src/new/café.py"}),
        changes=frozenset({"src/new/café.py::preview.run"}),
        uses=frozenset({"src/helper.py::read"}),
        exclusive=frozenset({"db:shared-1"}),
    )
    assert not (tmp_path / "src/new").exists()

    reader = _issue(uses=["src/Helper.py::read"])
    assert parse_scope(tmp_path, dict(reader, labels=[], dependencies=[])) == WorkScope(
        solo_reason=None, uses=frozenset({"src/helper.py::read"})
    )


def test_unsafe(tmp_path: Path) -> None:
    repo = tmp_path / "repo"
    (repo / "src").mkdir(parents=True)
    (repo / "src/File.py").touch()
    (repo / "src/escape").symlink_to(tmp_path)
    (repo / "link").symlink_to(repo / "src/File.py")
    assert parse_scope(repo, ready_issue()) == WorkScope("missing")
    stale = dict(_issue(writes=["ok"]), title="Changed after claim")
    assert parse_scope(repo, stale) == WorkScope("stale")
    incomplete = _issue(writes=["ok"])
    del incomplete["metadata"]["parallel_scope_v1"]["uses"]
    assert parse_scope(repo, incomplete) == WorkScope("invalid")

    for fields in [
        {},
        {"writes": ["/etc/passwd"]},
        {"writes": ["src/../out"]},
        {"writes": ["src//file"]},
        {"writes": ["./file"]},
        {"writes": ["src/*.py"]},
        {"writes": ["src/\x00"]},
        {"writes": ["src/escape/new/file"]},
        {"uses": ["src/escape/file::read"]},
        {"changes": ["link::run"]},
        {"writes": ["SRC/new"]},
        {"writes": ["src/file.py"]},
        {"writes": ["new/file"], "uses": ["NEW/other::read"]},
        {"writes": ["Straße.py", "STRASSE.py"]},
        {"writes": ["src/File.py/child"]},
        {"writes": "file.py"},
        {"changes": [False]},
        {"uses": None},
        {"exclusive": {"db": 1}},
        {"uses": ["file.py"]},
        {"uses": ["file.py::"]},
        {"changes": ["file.py::A..run"]},
        {"changes": ["file.py::A::run"]},
        {"exclusive": ["db server"]},
        {"exclusive": [""]},
        {"writes": ["ok"], "revision": 42},
        {"writes": ["ok"], "unknown": []},
    ]:
        assert parse_scope(repo, _issue(**fields)) == WorkScope("invalid"), fields


def test_optional(tmp_path: Path) -> None:
    issue = _issue(writes=["src/demo.py"])
    plain = issue.copy()
    del plain["metadata"]
    report = validate_issue(plain)
    assert report.ready
    assert parse_scope(tmp_path, plain) == WorkScope("missing")
    assert parse_scope(tmp_path, issue).solo_reason is None
    assert validate_issue(issue) == report
    for metadata in ([], {"parallel_scope_v1": None}, {"parallel_scope_v1": {}}):
        malformed = dict(plain, metadata=metadata)
        assert validate_issue(malformed) == report
        assert parse_scope(tmp_path, malformed) == WorkScope("invalid")

    assert validate_issue(dict(issue, title="Changed after claim")) == report
    unready = dict(issue, design="")
    assert not validate_issue(unready).ready
    assert validate_issue(unready) == validate_issue(dict(plain, design=""))
