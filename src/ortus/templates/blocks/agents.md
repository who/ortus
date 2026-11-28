## Ortus session rules

Managed by Ortus {CLI_VERSION}. Edit outside the markers freely — `ortus init`
rewrites only what sits between them, and `ortus check` reports drift.

### Issue tracking with bd

All work goes through bd. Find ready work, claim it, do it, close it:

```bash
bd ready                              # see what has no blockers
{BD_CLAIM_COMMAND}   # claim
# ... do the work ...
bd close <id> --reason "..."          # close
```

One context window, one issue. Do not carry leftover work on a closed id; file
it as a new bead instead.

### Issue authoring contract (readiness v1)

Every non-epic issue must satisfy Ortus readiness schema v1 to be workable:
`ortus grind` skips an unready issue rather than running it. Epics are
containers and are exempt. Three bd fields carry the contract, each under the
exact Markdown headings readiness v1 requires:

- `description` — the objective, and the behavior before and after.
- `design` — the schema version, scope and non-goals, concrete file and symbol
  locations, resolved decisions, compatibility constraints, ordered steps,
  dependencies, edge cases, and plan-gap guidance.
- `acceptance_criteria` — observable criteria with stable identifiers, one
  exact check per identifier, and the targeted test commands.

Every section needs concrete content: `TODO`, `TBD`, `N/A`, and empty or
template text are rejected. When something is genuinely absent, write
`None — <why that is safe>`.

Run `ortus spec` for the authoritative heading list and shape rules. It prints
the contract generated from the installed Ortus, so it cannot drift from what
grind enforces; this block only points at it.

After authoring or repairing a non-epic issue, run `ortus validate <repo> <id>`
to confirm it is grind-eligible. The verdict is READY or the exact sections
grind would reject, so a hand-authored bead is caught at authoring time
instead of at claim. `ortus plan` already validates every issue it writes;
this step covers the manual-authoring path and is guidance, not a gate: grind
still enforces readiness at claim.

### Orchestrator (ortus grind)

Drive the queue to zero via Ortus's subprocess-per-task loop. Each iteration
spawns a fresh agent with a narrow per-task condition ("close one issue"); the
outer loop trusts only observable bd state to decide success, orphan-claim, or
no-change retry.

Claude and Grok workers run `/goal` (`claude -p "/goal ..."`, `grok -p`; the
Grok surface expands it the same way Claude's does). Codex and opencode
workers run a plain prompt (`codex exec`, `opencode run`; `local` is
opencode's older name), because `codex exec` does not expand slash commands
and opencode has none. Never invoke `ortus grind` from inside a worker.

```bash
ortus grind .                            # drain bd ready
ortus grind . --tasks 1                  # exactly one task closed
ortus grind . --orphan-policy revert     # revert claimed-but-unclosed
ortus grind . -c "<custom condition>"    # custom per-iteration task text
```

{CODEGRAPH_SECTION}

### No pagers

Never let git or any other command open a pager: a pager waits for a key
nobody will press and freezes the session. Run `git --no-pager log`, or set
`GIT_PAGER=cat` and `PAGER=cat`, for any command that might page its output.

### Session-close protocol

Before saying "done", verify:

1. `git status` — what changed
2. `git add` the relevant files
3. `bd close <id> --reason "..."` — the issue, not just the code
4. `git commit` with a clear message
5. `git push` to the remote, when one is configured

Work is not done until it is pushed.
