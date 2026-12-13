# Parallel grind

`ortus grind . --jobs N` with `N` above one runs up to `N` Claude workers at
once on one machine, each in its own isolated clone. A single coordinator,
holding the repository lock, claims issues, admits workers, and integrates
their candidates one at a time onto the integration branch. `--jobs 1` (the
default) is the ordinary serial grind and is unchanged.

**Status: enabled for explicit `--jobs` above one.** The concurrency, crash
and confinement suites pass on Linux and macOS. Parallel grind runs only when
you ask for it: the default stays at one job, and every startup check below
still runs before any claim. A host that fails the isolation probe is refused
rather than run unconfined.

## Supported operation

| Requirement | Why |
|---|---|
| Linux or macOS on one machine | One coordinator and one lock per main checkout; no cross-host coordination. |
| The main checkout, on the integration branch, with a committed `HEAD` and a clean tree | Candidates are combined onto the newest branch head; stray edits would be published with them. |
| An `origin` remote, or no remotes at all (local-only) | Publication pushes to `origin` and proves ancestry before an issue counts. |
| `git`, `bd` and `claude` on `PATH`, and bd's parallel guards installed | Claims and closes go through guarded tracker writes. |
| `ANTHROPIC_API_KEY` set to a valid key | Workers reach the model only through a private relay the coordinator holds open; they never see the key. |
| Worker isolation: `bwrap` with user, PID, network and IPC namespaces on Linux, `sandbox-exec` on macOS | Startup probes confinement in a disposable clone and refuses to start if it fails. |
| CodeGraph per the `codegraph` policy | `required` stops startup when the CLI, index or MCP registration is missing. |
| Full verification | Every combined commit is checked before it is published. |

### Unsupported modes

Parallel grind refuses to start with any of these, before it touches the
tracker: a backend other than `claude`, `--condition`, a nonzero
`--iterations`, `--orphan-policy warn|escalate`, `--docker`, stealth mode, and
prototype verification (`--prototype` or `verification = "prototype"`).

## Invocation

```bash
ortus grind . --jobs 2              # drain the ready queue, two workers at a time
ortus grind . --jobs 4 --tasks 3    # stop after three confirmed issues
ortus grind . --jobs 2 --dry-run    # describe the preflight; never recovers or launches
```

`--tasks` counts issues confirmed by this invocation only; work confirmed by an
earlier, interrupted invocation of the same run is not charged against it.
Owned work past the cap stays queued for the next run.

### Scheduling and scope fallback

Two issues run together only when their declared scopes cannot conflict. A
scope is the `parallel_scope_v1` forecast `ortus plan` writes into an issue's
metadata. An issue with a missing or invalid forecast is not rejected: it is
scheduled alone, so it never runs beside another worker. Paths a live worker
actually touches widen its scope on every poll, and an observed overlap makes
the later issue wait.

## Progress, logs and exit status

Progress lines go to stderr in the usual `[YYYY-MM-DD HH:MM:SS] <phase>` shape,
including the worker isolation probe and combined verification, which can take
minutes. Each run writes `logs/grind-<timestamp>.log`; coordinator events are
the lines carrying `parallel-event` followed by one JSON object with a single
sequence, the run ID, the coordinator epoch, the issue and attempt IDs and a
reason.

The run ends with `done (N confirmed, N parked, N review, N pending, N
deferred)`. The exit status is nonzero whenever anything is parked, awaiting
review, or waiting on a publication sync, and the report names each affected
issue together with the recovery command.

## Privacy

Event reasons, results and excerpts are passed through secret redaction and
excerpts are bounded to 400 characters. Run state lives under the Git common
directory in `parallel-grind/v1/`, with owner-only permissions, and is never
committed. The tracker export is regenerated through `ortus export`, so
protected terms are removed before it is published.

## Retries

A worker gets one retry, and only for a merge conflict with newer work or a
regression in the combined commit. The retry starts from the newest branch
head with the original diff and diagnostics. A second failure, a worker
failure, a timeout or a plan gap parks the issue: the attempt and its
workspace are preserved, the issue keeps its claim, gains the `human` label and
one comment with the evidence. Other issues keep running.

## Interruption and recovery

`Ctrl-C` or `SIGTERM` stops intake, signals every worker group and waits for
them to exit. Unfinished workspaces stay on disk. Recover with:

```bash
ortus grind . --jobs 2
```

A restart under the same lock recovers before any new claim, and before the
clean-checkout probe, because a pending publication can itself account for a
dirty tree. It rotates the coordinator epoch so a late packet from an old
worker is ignored, fences old worker groups whose identity it can prove,
finishes any half-done publication, queues verified candidates ahead of new
work, releases claims whose reply was lost, and parks anything it cannot
prove. While a publication is still pending, nothing else is claimed or
integrated, and the report prints the commit, the workspace and the next step.

A serial `ortus grind .` refuses to start while a parallel run is unfinished
and prints the same recovery command.

## Cleanup

Confirmed attempts' workspaces are removed during recovery. Parked and
interrupted workspaces are kept for review under
`<git-common-dir>/parallel-grind/v1/workspaces/`. After resolving a parked
issue (remove its `human` label and reopen or close it), the next parallel run
accounts for it; never delete run records by hand, since they are the evidence
recovery reads.
