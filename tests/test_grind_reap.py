"""Harness-side reaping of a worker held by the /goal Stop hook (ortus-wg2w).

A Claude worker that takes the goal prompt's PLAN-GAP exit comments, labels
its issue human, and tries to stop. The /goal condition grind composes reads
"closed and in sync", so the Stop hook re-prompts the worker on every stop,
and nothing on the harness side used to notice: only grok had a reap_when
callback, and it watched the done bar alone. The worker re-answered the hook
until --worker-timeout killed it, and the run recorded a timeout for what was
a correct exit.

The pure reason helper is driven with fakes for each branch: a claim newly
flagged human reaps, a claim already flagged when the window began does not,
a tracker error never reaps, and the done bar still reaps. One integration
test then runs grind with a fake claude that claims its issue, flags it human,
and hangs, and reads the reap out of the grind log: the flagged-claim line is
present and the TIMEOUT line is not.

The hand-back (ortus-nqde): a worker that claims an issue already labelled
human from `bd ready` trips the same reap, but its claim used to stay
in_progress and every later window's worker inherited it as a leftover. The
pure helper is driven with fakes — a claim on an issue that was open and
human-labelled at window start is reverted with the label kept and one
comment, a self-flagged claim and a claim flagged before the window are left
alone, and a tracker error is logged rather than raised — and one integration
test runs grind with a fake claude that mis-claims and hangs, then reads the
hand-back from the log and the reverted status from bd.
"""

from __future__ import annotations

import subprocess
import textwrap
from pathlib import Path

import pytest
from typer.testing import CliRunner

from ortus.cli import app
from ortus.commands import grind as grind_mod
from ortus.core import sandbox as sandbox_mod
from ortus.core.bd import BdClient, BdError
from ortus.core.claude import ClaudeRunner
from ortus.core.sandbox import SandboxInfo
from tests._shims import make_inline_python_shim
from tests.conftest import copy_bd_workspace

runner = CliRunner()


# --- the reason helper, driven with fakes ----------------------------------


class _FakeBd:
    """Tracker double: in_progress ids with their labels, and a closed count.

    ``fail`` selects the failure the real client would surface. ``list`` and
    ``exclude`` answer with an empty set, which is how ``BdClient`` swallows a
    failed query; ``show`` raises, which is how the confirmation read fails;
    ``update`` raises from the status write. Writes are recorded, never
    applied, so a test reads exactly what the hand-back asked the tracker for.
    """

    def __init__(
        self,
        claims: dict[str, list[str]],
        *,
        closed: int = 0,
        fail: str = "",
    ) -> None:
        self.claims = claims
        self.closed = closed
        self.fail = fail
        self.updates: list[tuple[str, str]] = []
        self.notes: list[tuple[str, str]] = []

    def count_by_status(
        self, status: str, *, exclude_labels: tuple[str, ...] = ()
    ) -> int:
        del status, exclude_labels
        return self.closed

    def in_progress_ids(self, *, exclude_labels: tuple[str, ...] = ()) -> set[str]:
        if self.fail == "list":
            return set()
        if exclude_labels and self.fail == "exclude":
            return set()
        return {
            issue_id
            for issue_id, labels in self.claims.items()
            if not any(label in exclude_labels for label in labels)
        }

    def show(self, issue_id: str) -> dict[str, object]:
        if self.fail == "show":
            raise BdError(["bd", "show", issue_id], 1, "tracker down")
        return {"id": issue_id, "labels": list(self.claims[issue_id])}

    def labels_of(self, issue_id: str) -> list[str]:
        """The confirmation read by name, which the real client answers from
        its open reading when it has one and from `show` when it does not.
        Here it is always the `show` route, so a tracker that fails that read
        still fails this one."""
        return [str(label) for label in self.show(issue_id).get("labels") or []]

    def update_status(self, issue_id: str, status: str) -> None:
        if self.fail == "update":
            raise BdError(["bd", "update", issue_id], 1, "tracker down")
        self.updates.append((issue_id, status))

    def add_comment(self, issue_id: str, body: str) -> None:
        self.notes.append((issue_id, body))


class _RaisingBd(_FakeBd):
    """A tracker whose listing itself blows up, not just answers empty."""

    def in_progress_ids(self, *, exclude_labels: tuple[str, ...] = ()) -> set[str]:
        raise RuntimeError("tracker down")


class _InSyncGit:
    def __init__(self, *, ahead: int = 0) -> None:
        self.ahead = ahead

    def remote_tip(self, branch: str) -> str:
        del branch
        return "abc"

    def local_ahead_of_remote(self, branch: str) -> int:
        del branch
        return self.ahead

    def dirty_paths(self) -> frozenset[str] | None:
        return frozenset()


def _reason(
    bd: object,
    *,
    flagged_at_start: frozenset[str] | None = frozenset(),
    baseline_closed: int | None = 5,
) -> str | None:
    return grind_mod._reap_reason(
        bd,  # type: ignore[arg-type]
        _InSyncGit(),  # type: ignore[arg-type]
        baseline_closed=baseline_closed,
        flagged_at_start=flagged_at_start,
        integration_branch="main",
    )


def test_reap_reason_fires_when_claim_gains_human_label() -> None:
    """The claim was unflagged when the window began and is flagged now."""
    bd = _FakeBd({"ortus-x": ["human"]}, closed=5)
    assert _reason(bd) == "claim flagged human (ortus-x)"


def test_reap_reason_ignores_claim_flagged_before_window() -> None:
    """A leftover flagged claim is not this worker's; it never trips the reap."""
    bd = _FakeBd({"ortus-x": ["human"]}, closed=5)
    assert _reason(bd, flagged_at_start=frozenset({"ortus-x"})) is None


def test_reap_reason_ignores_unflagged_claim() -> None:
    bd = _FakeBd({"ortus-x": ["cli"]}, closed=5)
    assert _reason(bd) is None


@pytest.mark.parametrize("fail", ["list", "show"])
def test_reap_reason_is_none_on_tracker_error(fail: str) -> None:
    """A poll that bd did not answer must never kill a live worker."""
    bd = _FakeBd({"ortus-x": ["human"]}, closed=5, fail=fail)
    assert _reason(bd) is None
    assert _reason(_RaisingBd({"ortus-x": ["human"]}, closed=5)) is None


def test_reap_reason_does_not_trust_a_failed_excluding_query() -> None:
    """When only the excluding listing fails, every claim looks flagged by
    the set difference; the confirmation read by name says otherwise."""
    bd = _FakeBd({"ortus-x": ["cli"]}, closed=5, fail="exclude")
    assert _reason(bd) is None


def test_reap_reason_fires_on_done_bar() -> None:
    """A closed count that grew with HEAD in sync reaps, as it did for grok."""
    bd = _FakeBd({}, closed=6)
    assert _reason(bd) == "done bar met (closed 5->6, in sync)"


def test_reap_reason_prefers_done_bar_over_flag() -> None:
    bd = _FakeBd({"ortus-x": ["human"]}, closed=6)
    assert _reason(bd) == "done bar met (closed 5->6, in sync)"


def test_reap_reason_skips_checks_without_baselines() -> None:
    """A baseline that could not be read disables its check rather than
    guessing; with neither baseline the poll is a no-op."""
    bd = _FakeBd({"ortus-x": ["human"]}, closed=6)
    assert _reason(bd, flagged_at_start=None, baseline_closed=None) is None
    assert _reason(bd, flagged_at_start=None) == "done bar met (closed 5->6, in sync)"
    assert _reason(bd, baseline_closed=None) == "claim flagged human (ortus-x)"


def test_flagged_claims_is_empty_when_nothing_is_in_progress() -> None:
    assert grind_mod._flagged_claims(_FakeBd({})) == set()  # type: ignore[arg-type]


# --- handing back a mis-claim on the operator's issue ----------------------


def _hand_back(
    bd: object,
    *,
    flagged_at_start: frozenset[str] = frozenset(),
    human_open_at_start: frozenset[str] = frozenset(),
    window: int = 2,
) -> tuple[set[str], list[str]]:
    logged: list[str] = []
    handed_back = grind_mod._hand_back_misclaims(
        bd,  # type: ignore[arg-type]
        flagged_at_start=flagged_at_start,
        human_open_at_start=human_open_at_start,
        window=window,
        write_log=logged.append,
    )
    return handed_back, logged


def test_misclaim_on_operator_issue_is_handed_back() -> None:
    """The worker claimed an issue that was open and labelled human when the
    window began: the claim goes back to open, the label stays, and one
    comment names the window. Nothing else on the issue is written."""
    bd = _FakeBd({"ortus-h": ["human", "phase3"]})
    handed_back, logged = _hand_back(bd, human_open_at_start=frozenset({"ortus-h"}))
    assert handed_back == {"ortus-h"}
    assert bd.updates == [("ortus-h", "open")]
    assert [issue for issue, _ in bd.notes] == ["ortus-h"]
    assert "window 2" in bd.notes[0][1]
    assert any("handed back ortus-h" in line for line in logged)


def test_misclaim_hand_back_leaves_self_flag_in_progress() -> None:
    """A worker that flagged its own claim on the PLAN-GAP exit keeps that
    claim for the operator: the issue was not the operator's when the window
    began, so the reap fires as before and nothing is reverted."""
    bd = _FakeBd({"ortus-x": ["human"]})
    handed_back, _ = _hand_back(bd)
    assert handed_back == set()
    assert bd.updates == []
    assert bd.notes == []


def test_misclaim_hand_back_reverts_each_qualifying_claim() -> None:
    """Two mis-claims in one window both go back; the self-flag beside them
    and a claim flagged before the window began are both left alone."""
    bd = _FakeBd(
        {
            "ortus-a": ["human"],
            "ortus-b": ["human"],
            "ortus-x": ["human"],
            "ortus-old": ["human"],
        }
    )
    handed_back, _ = _hand_back(
        bd,
        flagged_at_start=frozenset({"ortus-old"}),
        human_open_at_start=frozenset({"ortus-a", "ortus-b", "ortus-old"}),
    )
    assert handed_back == {"ortus-a", "ortus-b"}
    assert bd.updates == [("ortus-a", "open"), ("ortus-b", "open")]
    assert [issue for issue, _ in bd.notes] == ["ortus-a", "ortus-b"]


def test_misclaim_hand_back_survives_a_tracker_error() -> None:
    """A revert the tracker refuses is logged and left as is, and a listing
    the tracker cannot answer hands nothing back; neither raises."""
    bd = _FakeBd({"ortus-h": ["human"]}, fail="update")
    handed_back, logged = _hand_back(bd, human_open_at_start=frozenset({"ortus-h"}))
    assert handed_back == set()
    assert bd.notes == []
    assert any("could not hand back ortus-h" in line for line in logged)
    handed_back, logged = _hand_back(
        _RaisingBd({"ortus-h": ["human"]}),
        human_open_at_start=frozenset({"ortus-h"}),
    )
    assert handed_back == set()
    assert any("could not read the flagged claims" in line for line in logged)


def test_misclaim_hand_back_is_a_no_op_without_operator_issues() -> None:
    """No open human-labelled issue at window start means no tracker read at
    all: the snapshot that could not be taken (None) is the same answer."""
    bd = _RaisingBd({"ortus-h": ["human"]})
    assert _hand_back(bd)[0] == set()
    handed_back = grind_mod._hand_back_misclaims(
        bd,  # type: ignore[arg-type]
        flagged_at_start=frozenset(),
        human_open_at_start=None,
        window=1,
        write_log=lambda _line: None,
    )
    assert handed_back == set()


# --- a head left flagged at the end of its window (ortus-kehw) -------------


def _release(bd: object, *, blocked: list[str] | None = None, window: int = 2):
    logged: list[str] = []
    released = grind_mod._release_parked_head(
        bd,  # type: ignore[arg-type]
        "ortus-h",
        blocked if blocked is not None else ["human"],
        window=window,
        write_log=logged.append,
    )
    return released, logged


def test_human_flagged_head_hand_back_reverts_the_parked_claim() -> None:
    """ortus-kehw AC-1: the head ends its window labelled human, so the queue
    continues past it — and the claim comes off with it. The status goes back
    to open, the label stays, and one comment names the window and the label
    that parked it. The issue is the operator's now, not a stuck claim."""
    bd = _FakeBd({"ortus-h": ["human", "phase3"]})
    released, logged = _release(bd)
    assert released is True
    assert bd.updates == [("ortus-h", "open")]
    assert [issue for issue, _ in bd.notes] == ["ortus-h"]
    assert "window 2" in bd.notes[0][1]
    assert "human" in bd.notes[0][1]
    assert any("released ortus-h" in line for line in logged)


def test_human_flagged_head_hand_back_survives_a_tracker_error() -> None:
    """A revert the tracker refuses is logged and left as it is: the claim
    stays where the worker left it and the loop keeps going, because a bd
    hiccup at the end of a window is not a reason to end the run."""
    bd = _FakeBd({"ortus-h": ["human"]}, fail="update")
    released, logged = _release(bd)
    assert released is False
    assert bd.updates == []
    assert bd.notes == []
    assert any("could not release ortus-h" in line for line in logged)


# --- grind wires the reap for claude ---------------------------------------


def _stub_sandbox(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(
        sandbox_mod, "smoke_test", lambda: SandboxInfo(platform="Linux", binary="bwrap")
    )


def _seed_repo(tmp_path: Path) -> tuple[Path, str]:
    """Returns (repo, issue_id): a committed tree with one ready leaf."""
    workspace = copy_bd_workspace(tmp_path / "reap", "leaf")
    repo = workspace.path
    (repo / ".gitignore").write_text(
        "logs/\n.cache/\n.beads/ortus.flock\n", encoding="utf-8"
    )
    subprocess.run(["git", "add", "-A"], cwd=repo, check=True)
    subprocess.run(
        ["git", "commit", "-m", "fixture baseline"],
        cwd=repo,
        check=True,
        capture_output=True,
    )
    return repo, workspace.issues[0]


def _force_fake_home(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    monkeypatch.setattr(Path, "home", classmethod(lambda cls: tmp_path / "fake-home"))


def _grind_log(repo: Path) -> str:
    return sorted((repo / "logs").glob("grind-*.log"))[-1].read_text(encoding="utf-8")


def _bd_show(repo: Path, issue_id: str) -> dict:
    import json

    proc = subprocess.run(
        ["bd", "show", issue_id, "--json"],
        cwd=str(repo),
        check=True,
        capture_output=True,
        text=True,
    )
    data = json.loads(proc.stdout)
    return data[0] if isinstance(data, list) else data


def _seed_repo_with_operator_issue(tmp_path: Path) -> tuple[Path, str, str]:
    """Returns (repo, head_id, operator_id): the ready leaf grind predicts,
    plus an open issue already labelled human, both committed."""
    workspace = copy_bd_workspace(tmp_path / "reap", "leaf")
    repo = workspace.path
    client = BdClient(repo)
    operator_id = client.create(
        title="operator-run audition", issue_type="task", priority=1
    )
    client.add_label(operator_id, "human")
    (repo / ".gitignore").write_text(
        "logs/\n.cache/\n.beads/ortus.flock\n", encoding="utf-8"
    )
    subprocess.run(["git", "add", "-A"], cwd=repo, check=True)
    subprocess.run(
        ["git", "commit", "-m", "fixture baseline"],
        cwd=repo,
        check=True,
        capture_output=True,
    )
    return repo, workspace.issues[0], operator_id


class _RecordingRunner:
    extra_env: dict[str, str] = {}

    def __init__(self) -> None:
        self.calls: list[dict[str, object]] = []

    def run(self, prompt: str, **kwargs: object) -> int:
        self.calls.append({"prompt": prompt, **kwargs})
        return 0


@pytest.mark.integration
def test_claude_implement_spawn_gets_reap_when(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The claude spawn carries a reap callback, as only the grok spawn did."""
    repo, _issue_id = _seed_repo(tmp_path)
    recorded = _RecordingRunner()
    _stub_sandbox(monkeypatch)
    _force_fake_home(monkeypatch, tmp_path)
    monkeypatch.setattr(grind_mod, "_make_runner", lambda *a, **k: recorded)

    result = runner.invoke(
        app,
        ["grind", str(repo), "--iterations", "1", "--idle-sleep", "0"],
    )
    assert result.exit_code == 0, result.stdout + result.stderr
    assert recorded.calls
    reap_when = recorded.calls[0].get("reap_when")
    assert callable(reap_when)
    # Nothing changed under the recorded (no-op) worker, so the poll stays quiet.
    assert reap_when() is False


# A worker that claims the first ready issue, takes the PLAN-GAP exit
# (labels it human), and then behaves like a worker held by the Stop hook:
# it never exits on its own.
_FLAG_THEN_HANG = textwrap.dedent(
    """\
    import json, subprocess, time
    ready = json.loads(subprocess.run(
        ["bd", "ready", "--json"], check=True, capture_output=True, text=True
    ).stdout)
    first = next((i["id"] for i in ready if i.get("issue_type") != "epic"), None)
    if first:
        subprocess.run(
            ["bd", "update", first, "--status", "in_progress"],
            check=True, stdout=subprocess.DEVNULL,
        )
        subprocess.run(
            ["bd", "label", "add", first, "human"],
            check=True, stdout=subprocess.DEVNULL,
        )
        print(f"flagged {first} human, now held by the hook", flush=True)
    time.sleep(120)
    """
)


@pytest.mark.integration
@pytest.mark.slow
def test_flagged_claim_is_reaped_within_a_poll_not_timed_out(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """AC-1: a claude worker whose claim gains the human label is reaped by
    the harness and logged as a flagged-claim reap; the watchdog never fires.

    The window then ends on a head carrying an excluded label, so the claim
    comes off with it: the status is back to open, the label is still there,
    and the issue waits in the operator's queue instead of sitting in_progress
    behind a worker no later window is allowed to spawn for it."""
    repo, issue_id = _seed_repo(tmp_path)
    _stub_sandbox(monkeypatch)
    _force_fake_home(monkeypatch, tmp_path)
    shim = make_inline_python_shim(tmp_path, "claude-flag-hang", _FLAG_THEN_HANG)
    monkeypatch.setattr(
        grind_mod, "_make_runner", lambda *a, **k: ClaudeRunner(claude_binary=str(shim))
    )

    # The watchdog is left far above the poll cadence so the only way this
    # worker dies inside the test's budget is the flagged-claim reap.
    result = runner.invoke(
        app,
        [
            "grind",
            str(repo),
            "--iterations",
            "1",
            "--idle-sleep",
            "0",
            "--worker-timeout",
            "90",
        ],
    )
    assert result.exit_code == 0, result.stdout + result.stderr

    log = _grind_log(repo)
    assert f"claim flagged human ({issue_id}); reaping worker" in log, log
    assert "TIMEOUT" not in log, log
    assert f"released {issue_id} (claim reverted to open, label kept)" in log, log
    shown = _bd_show(repo, issue_id)
    assert shown["status"] == "open"
    assert "human" in (shown.get("labels") or [])


# A worker that claims the issue already labelled human from bd ready — the
# mis-claim observed on a real run — and then hangs like a worker held by the
# Stop hook.
_MISCLAIM_THEN_HANG = textwrap.dedent(
    """\
    import json, subprocess, time
    ready = json.loads(subprocess.run(
        ["bd", "ready", "--json"], check=True, capture_output=True, text=True
    ).stdout)
    taken = next(
        (i["id"] for i in ready if "human" in (i.get("labels") or [])), None
    )
    if taken:
        subprocess.run(
            ["bd", "update", taken, "--status", "in_progress"],
            check=True, stdout=subprocess.DEVNULL,
        )
        print(f"claimed the operator's {taken}, now held by the hook", flush=True)
    time.sleep(120)
    """
)


@pytest.mark.integration
@pytest.mark.slow
def test_misclaim_is_handed_back_after_the_reap(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """AC-2: a claude worker that claims an issue already labelled human is
    reaped, and grind hands the claim back — status open, label kept, one
    comment — so the next window never inherits the operator's issue."""
    repo, head_id, operator_id = _seed_repo_with_operator_issue(tmp_path)
    _stub_sandbox(monkeypatch)
    _force_fake_home(monkeypatch, tmp_path)
    shim = make_inline_python_shim(tmp_path, "claude-misclaim-hang", _MISCLAIM_THEN_HANG)
    monkeypatch.setattr(
        grind_mod, "_make_runner", lambda *a, **k: ClaudeRunner(claude_binary=str(shim))
    )

    result = runner.invoke(
        app,
        [
            "grind",
            str(repo),
            "--iterations",
            "1",
            "--idle-sleep",
            "0",
            "--worker-timeout",
            "90",
        ],
    )
    assert result.exit_code == 0, result.stdout + result.stderr

    log = _grind_log(repo)
    assert f"claim flagged human ({operator_id}); reaping worker" in log, log
    assert f"handed back {operator_id}" in log, log
    assert "TIMEOUT" not in log, log
    shown = _bd_show(repo, operator_id)
    assert shown["status"] == "open"
    assert "human" in (shown.get("labels") or [])
    notes = BdClient(repo).comments(operator_id)
    bodies = [str(note.get("text") or note.get("body") or "") for note in notes]
    assert any("handed back after window 1" in body for body in bodies), bodies
    # The head grind predicted was never touched.
    assert _bd_show(repo, head_id)["status"] == "open"


# --- agy joins the reap group ----------------------------------------------


def test_agy_joins_the_reap_group_beside_claude_and_grok() -> None:
    """agy's `/goal` loop holds its worker open like Claude's and Grok's;
    Codex and opencode end their own turn loops and stay outside."""
    assert set(grind_mod._REAPED_BACKENDS) == {"claude", "grok", "agy"}
    assert "codex" not in grind_mod._REAPED_BACKENDS
    assert "opencode" not in grind_mod._REAPED_BACKENDS


def test_agy_window_reaps_once_the_done_bar_is_met() -> None:
    """The reason the agy spawn's reap_when polls is the shared done bar."""
    assert "agy" in grind_mod._REAPED_BACKENDS
    bd = _FakeBd({}, closed=6)
    assert _reason(bd) == "done bar met (closed 5->6, in sync)"


@pytest.mark.integration
def test_agy_implement_spawn_gets_reap_when(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The agy spawn carries the same reap callback as the claude spawn."""
    repo, _issue_id = _seed_repo(tmp_path)
    recorded = _RecordingRunner()
    _stub_sandbox(monkeypatch)
    _force_fake_home(monkeypatch, tmp_path)
    monkeypatch.setattr(grind_mod, "_make_runner", lambda *a, **k: recorded)

    result = runner.invoke(
        app,
        [
            "grind", str(repo), "--backend", "agy", "--codegraph", "off",
            "--iterations", "1", "--idle-sleep", "0",
        ],
    )
    assert result.exit_code == 0, result.stdout + result.stderr
    assert recorded.calls
    reap_when = recorded.calls[0].get("reap_when")
    assert callable(reap_when)
    assert reap_when() is False


def test_agy_result_line_ends_the_result_wait(tmp_path: Path) -> None:
    """agy tags its stream-ending event `event`, not `type`; the wait sees it."""
    log = tmp_path / "worker.log"
    log.write_text('{"event":"message","text":"closing"}\n', "utf-8")
    clock = iter([0.0, 0.1, 0.2, 0.3])

    def _sleep(seconds: float) -> None:
        del seconds
        with open(log, "a", encoding="utf-8") as handle:
            handle.write('{"event":"result","status":"SUCCESS","usage":{}}\n')

    assert grind_mod._await_result_line(
        log, start_offset=0, grace=5.0, poll=0.5,
        clock=lambda: next(clock), sleep=_sleep,
    )


def test_agy_failed_result_still_ends_the_wait_and_half_lines_do_not(
    tmp_path: Path,
) -> None:
    """A non-SUCCESS agy result ends the wait; a half-written one is not read."""
    log = tmp_path / "worker.log"
    log.write_text('{"event":"result","status":"ERR', "utf-8")
    offset, found = grind_mod._scan_for_result(log, 0)
    assert (offset, found) == (0, False)
    with open(log, "a", encoding="utf-8") as handle:
        handle.write('OR"}\n')
    _offset, found = grind_mod._scan_for_result(log, 0)
    assert found


def test_done_bar_reap_with_late_result_line_is_not_a_harness_bug(
    tmp_path: Path,
) -> None:
    """A window reaped on the done bar succeeded even when its result line
    never arrived and the reaped group exited 1 or 137."""
    log = tmp_path / "worker.log"
    log.write_text('{"event":"message","text":"closed and pushed"}\n', "utf-8")
    assert not grind_mod._await_result_line(
        log, start_offset=0, grace=0.0, poll=0.0,
        clock=lambda: 0.0, sleep=lambda _s: None,
    )
    for rc in (1, 137):
        assert grind_mod._classify_reaped_window(
            exit_code=rc,
            timed_out=False,
            reap_reasons=["done bar met (closed 5->6, in sync)"],
            log_path=log,
            start_offset=0,
        ) is None


def test_reap_without_done_bar_still_classifies_as_harness_bug(
    tmp_path: Path,
) -> None:
    """A window grind never reaped still names the unexplained exit an Ortus
    harness bug."""
    from ortus.core.worker_failure import WorkerFailure

    log = tmp_path / "worker.log"
    log.write_text('{"event":"message","text":"working"}\n', "utf-8")
    for reasons in ([], ["some other reason"]):
        failure = grind_mod._classify_reaped_window(
            exit_code=1,
            timed_out=False,
            reap_reasons=reasons,
            log_path=log,
            start_offset=0,
        )
        assert failure is not None
        assert failure.failure is WorkerFailure.ORTUS_HARNESS_BUG


def test_watchdog_timeout_still_classifies_after_done_bar_reason(
    tmp_path: Path,
) -> None:
    """A real timeout is never excused by a stale done-bar reason."""
    from ortus.core.worker_failure import WorkerFailure

    log = tmp_path / "worker.log"
    log.write_text("", "utf-8")
    failure = grind_mod._classify_reaped_window(
        exit_code=143,
        timed_out=True,
        reap_reasons=["done bar met (closed 5->6, in sync)"],
        log_path=log,
        start_offset=0,
    )
    assert failure is not None
    assert failure.failure is WorkerFailure.TIMEOUT


def test_flagged_reap_is_not_a_failure(tmp_path: Path) -> None:
    """A worker grind reaped because its claim was flagged human did not hang:
    whatever exit the kill left, the window is not classified at all."""
    log = tmp_path / "worker.log"
    log.write_text('{"event":"message","text":"PLAN-GAP recorded"}\n', "utf-8")
    for rc in (1, 137, 143, None):
        assert grind_mod._classify_reaped_window(
            exit_code=rc,
            timed_out=False,
            reap_reasons=["claim flagged human (ortus-x)"],
            log_path=log,
            start_offset=0,
        ) is None


def test_flagged_reap_with_watchdog_timeout_still_classifies(
    tmp_path: Path,
) -> None:
    """The watchdog firing is a real timeout even after a flagged reason."""
    from ortus.core.worker_failure import WorkerFailure

    log = tmp_path / "worker.log"
    log.write_text("", "utf-8")
    failure = grind_mod._classify_reaped_window(
        exit_code=143,
        timed_out=True,
        reap_reasons=["claim flagged human (ortus-x)"],
        log_path=log,
        start_offset=0,
    )
    assert failure is not None
    assert failure.failure is WorkerFailure.TIMEOUT
