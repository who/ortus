"""One fresh Claude task and its private handoff, independent of serial grind."""

from __future__ import annotations

import hashlib
import json
import os
import re
import shutil
import stat
import sys
from dataclasses import asdict, dataclass, field
from pathlib import Path
from typing import Any, Literal

from ortus.core.checks import CriterionCheck, parse_criterion_checks
from ortus.core.claude import ClaudeRunner
from ortus.core.codegraph import (
    CodeGraphCapability,
    CodeGraphMode,
    CodeGraphPhase,
    CodeGraphProbe,
    CodeGraphUnavailable,
    phase_contract,
)
from ortus.core.config import VERIFICATION_FULL
from ortus.core.parallel.state import Run, _canonical
from ortus.core.profiles import AgentProfile, Phase
from ortus.core.prompts import PARALLEL_WORKER_PROMPT, bundled_prompt_text

MAX_RESULT_BYTES = 1024 * 1024
#: Every tool the worker's CodeGraph server must list, in its env syntax.
WORKER_CODEGRAPH_TOOLS = ",".join(CodeGraphCapability.tools)


class ContractError(ValueError):
    """The assignment or worker evidence is unusable."""


@dataclass(frozen=True)
class RetryInput:
    original_diff: str
    diagnostics: str


@dataclass(frozen=True)
class Assignment:
    run_id: str
    epoch: int
    issue_id: str
    actor: str
    attempt_id: str
    revision: str
    base_oid: str

    @classmethod
    def from_run(cls, run: Run, attempt_id: str) -> Assignment:
        claim = run.owner(attempt_id)
        attempt = claim.current
        return cls(
            run.run_id,
            attempt.epoch,
            claim.issue_id,
            claim.actor,
            attempt_id,
            claim.revision,
            attempt.base_oid,
        )


@dataclass(frozen=True)
class CheckRecord:
    criterion_id: str
    command: str
    exit_code: int


@dataclass(frozen=True)
class WorkerResult:
    assignment: Assignment
    outcome: Literal["candidate", "failure", "plan_gap"]
    candidate_oid: str | None
    checked_oid: str | None
    checks: tuple[CheckRecord, ...]
    changed_paths: tuple[tuple[str, str], ...]
    diagnostics: str

    def evidence(self) -> bytes:
        """Keep the whole parsed packet bound to the supervisor's exit receipt."""
        return _canonical(asdict(self))

    def digest(self) -> str:
        return hashlib.sha256(self.evidence()).hexdigest()


def _text(value: object) -> bool:
    return (
        isinstance(value, str)
        and bool(value.strip())
        and not re.search(r"[\x00\ud800-\udfff]", value)
    )


def _unique_object(pairs: list[tuple[str, Any]]) -> dict[str, Any]:
    obj = dict(pairs)
    if len(obj) != len(pairs):
        raise ContractError("duplicate result key")
    return obj


def _stage_codegraph(runtime: Path) -> Path:
    """Supply the CLI inside the sandbox without mounting the user's install."""
    binary = shutil.which("codegraph")
    if not binary:
        raise CodeGraphUnavailable("missing worker CodeGraph CLI")
    source = Path(binary).resolve(strict=True)
    # npm's shim selects a platform package. Use its self-contained launcher
    # directly so the worker needs neither npm nor the user's Node runtime.
    if source.name == "npm-shim.js":
        machine = os.uname().machine
        arch = {"x86_64": "x64", "aarch64": "arm64"}.get(machine, machine)
        package = f"@colbymchenry/codegraph-{sys.platform}-{arch}/bin/codegraph"
        source = next(
            (
                parent / "node_modules" / package
                for parent in source.parents
                if (parent / "node_modules" / package).is_file()
            ),
            source,
        )
        if source.name == "npm-shim.js":
            raise CodeGraphUnavailable("missing bundled worker CodeGraph CLI")
    root = runtime / "codegraph"
    launcher = root / "bin/codegraph"
    root.mkdir(mode=0o700)
    launcher.parent.mkdir()
    shutil.copy2(source, launcher)
    bundle = source.parent.parent
    if (bundle / "lib/dist/bin/codegraph.js").is_file():
        shutil.copy2(bundle / "node", root / "node")
        shutil.copytree(bundle / "lib", root / "lib", symlinks=True)
    return launcher


@dataclass(frozen=True)
class WorkerSpec:
    """Build from a validated run after ClaimManager.before_launch."""

    assignment: Assignment
    root: Path
    issue_json: str = field(repr=False)
    checks: tuple[CriterionCheck, ...]
    graph: CodeGraphProbe
    retry: RetryInput | None

    @classmethod
    def from_run(
        cls,
        run: Run,
        attempt_id: str,
        graph: CodeGraphProbe,
        *,
        retry: RetryInput | None = None,
    ) -> WorkerSpec:
        claim = run.owner(attempt_id)
        attempt = claim.current
        if attempt.phase != "launching" or not claim.spec_json:
            raise ContractError(
                "expected a launching attempt with a full issue snapshot"
            )
        if bool(claim.retries) != (retry is not None) or (
            retry and not (_text(retry.original_diff) and _text(retry.diagnostics))
        ):
            raise ContractError(
                "only a retry requires the original diff and diagnostics"
            )
        if graph.mode is CodeGraphMode.REQUIRED and not graph.available:
            raise CodeGraphUnavailable("required private CodeGraph unavailable")
        issue = json.loads(claim.spec_json)
        checks, errors = parse_criterion_checks(issue.get("acceptance_criteria"))
        if errors or not checks:
            raise ContractError("missing or invalid criterion checks")
        assignment = Assignment.from_run(run, attempt_id)
        return cls(
            assignment, Path(attempt.workspace), claim.spec_json, checks, graph, retry
        )

    @property
    def result_path(self) -> Path:
        return self.root / "runtime/result.json"

    def prepare(self, *, profile: AgentProfile | None = None) -> list[str]:
        """Install the read-only packet once and return argv for WorkerSandbox."""
        if profile and (profile.backend != "claude" or profile.phase != Phase.IMPLEMENT):
            raise ContractError("expected a Claude implementation profile")
        path = self.root / "spec.json"
        runtime = self.result_path.parent
        if runtime.resolve(strict=True) != runtime or os.path.lexists(self.result_path):
            raise ContractError("unsafe or reused worker runtime")
        packet = {
            "assignment": asdict(self.assignment),
            "issue": json.loads(self.issue_json),
            "verification": {
                "mode": VERIFICATION_FULL,
                "checks": [
                    {"criterion_id": c.criterion_id, "command": c.command}
                    for c in self.checks
                ],
            },
            "codegraph": phase_contract(
                CodeGraphPhase.IMPLEMENTATION, self.graph, private_handoff=True
            ),
            "retry": asdict(self.retry) if self.retry else None,
            "result_path": str(self.result_path),
            "max_result_bytes": MAX_RESULT_BYTES,
        }
        with path.open("x", encoding="utf-8") as stream:
            os.fchmod(stream.fileno(), 0o400)
            json.dump(packet, stream, allow_nan=False)
            stream.flush()
            os.fsync(stream.fileno())

        servers = {}
        if self.graph.mode is not CodeGraphMode.OFF and self.graph.available:
            checkout = self.root / "checkout"
            index = checkout / ".codegraph"
            if not index.is_dir() or index.resolve() != index:
                raise CodeGraphUnavailable("missing private CodeGraph index")
            servers["codegraph"] = {
                "command": str(_stage_codegraph(runtime)),
                "args": ["serve", "--mcp", "--path", str(checkout), "--no-telemetry"],
                # CodeGraph lists only codegraph_explore unless told otherwise;
                # the phase contract's handshake needs codegraph_node.
                "env": {"CODEGRAPH_MCP_TOOLS": WORKER_CODEGRAPH_TOOLS},
            }
        prompt = (
            bundled_prompt_text(PARALLEL_WORKER_PROMPT)
            + "\nSpec path: "
            + json.dumps(str(path))
        )
        # Retain the sandbox relay's bearer authentication. --bare would
        # require an API key. Disable inherited configuration explicitly.
        return [
            *ClaudeRunner().build_argv(prompt, profile=profile),
            "--setting-sources",
            "",
            "--settings",
            '{"disableAllHooks":true,"claudeMdExcludes":["**/CLAUDE.md","**/CLAUDE.local.md","**/.claude/rules/**"]}',
            "--disable-slash-commands",
            "--no-session-persistence",
            "--strict-mcp-config",
            "--mcp-config",
            json.dumps({"mcpServers": servers}),
        ]

    def read_result(self) -> WorkerResult:
        """Read only the final name after worker exit. Git validation follows separately."""
        path = self.result_path
        if path.parent.resolve() != path.parent:
            raise ContractError("unsafe result directory")
        fd = os.open(path, os.O_RDONLY | os.O_NONBLOCK | os.O_NOFOLLOW)
        with os.fdopen(fd, "rb") as stream:
            info = os.fstat(fd)
            if not stat.S_ISREG(info.st_mode) or info.st_nlink != 1:
                raise ContractError("expected a private regular result file")
            return self.parse_result(stream.read(MAX_RESULT_BYTES + 1))

    def parse_result(self, raw: bytes) -> WorkerResult:
        if len(raw) > MAX_RESULT_BYTES:
            raise ContractError("oversized worker result")
        try:
            data = json.loads(raw.decode("utf-8"), object_pairs_hook=_unique_object)
        except (ValueError, RecursionError) as exc:
            raise ContractError("invalid result JSON") from exc
        if not isinstance(data, dict) or data.get("outcome") not in (
            "candidate",
            "failure",
            "plan_gap",
        ):
            raise ContractError("invalid worker outcome")
        candidate = data["outcome"] == "candidate"
        fields = {"assignment", "outcome", "checks", "changed_paths", "diagnostics"}
        if candidate:
            fields.update(("candidate_oid", "checked_oid"))
        if data.keys() != fields:
            raise ContractError("missing or unexpected result fields")
        identity = data["assignment"]
        if identity != asdict(self.assignment) or type(identity["epoch"]) is not int:
            raise ContractError("stale or mismatched worker assignment")

        oid = data.get("candidate_oid")
        base = self.assignment.base_oid
        if candidate and (
            not isinstance(oid, str)
            or len(oid) != len(base)
            or not re.fullmatch("[a-f0-9]+", oid)
            or oid in (base, "0" * len(base))
        ):
            raise ContractError("expected a new full candidate OID")
        if candidate and data["checked_oid"] != oid:
            raise ContractError("checks did not cover the candidate commit")
        paths = data["changed_paths"]
        if not isinstance(paths, dict) or (candidate and not paths):
            raise ContractError("missing changed-path evidence")
        for path, reason in paths.items():
            if (
                not _text(path)
                or any(part in ("", ".", "..") for part in path.split("/"))
                or not _text(reason)
            ):
                raise ContractError("invalid path or explanation")
        diagnostics = data["diagnostics"]
        if not (candidate and diagnostics == "") and not _text(diagnostics):
            raise ContractError("invalid worker diagnostics")
        checks = self._records(data["checks"], candidate)
        return WorkerResult(
            self.assignment,
            data["outcome"],
            oid,
            data.get("checked_oid"),
            checks,
            tuple(paths.items()),
            diagnostics,
        )

    def _records(self, rows: object, candidate: bool) -> tuple[CheckRecord, ...]:
        if not isinstance(rows, list):
            raise ContractError("expected an array of check records")
        remaining = {c.criterion_id: c.command for c in self.checks}
        records = []
        for row in rows:
            if not isinstance(row, dict) or row.keys() != {
                "criterion_id",
                "command",
                "exit_code",
            }:
                raise ContractError("invalid check record")
            record = CheckRecord(**row)
            if (
                not _text(record.criterion_id)
                or not _text(record.command)
                or remaining.pop(record.criterion_id, None) != record.command
                or type(record.exit_code) is not int
                or (candidate and record.exit_code != 0)
            ):
                raise ContractError("unexpected, duplicate or unsuccessful check")
            records.append(record)
        if candidate and remaining:
            raise ContractError("incomplete candidate checks")
        return tuple(records)
