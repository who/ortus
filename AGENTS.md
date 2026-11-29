# Agent Instructions

This project uses **bd** (beads) for issue tracking. Run `bd onboard` to get started.

## Session Start

**Run `bd prime` as the first action of every session** (and again after a compaction).
Under the Claude Code backend a `SessionStart`/`PreCompact` hook usually fires it for
you, so the explicit call is a cheap no-op. Under the Codex backend nothing fires it:
Codex 0.144.x does have a hook system with a `SessionStart` event, but hooks must be
explicitly trusted before they run, so Ortus does not depend on one. Running
`bd prime` yourself works on both backends regardless.

## Supported platforms

Linux + macOS only. Windows was dropped 2026-05-17. Do not add Windows-specific code paths without explicit operator direction; Windows users should use WSL2.

## CLI output convention

Every non-interactive `ortus` verb emits per-phase progress lines so the operator can tell "running" from "hung." Convention:

- Progress lines go to **stderr** so they don't pollute machine-readable stdout.
- Format: `[YYYY-MM-DD HH:MM:SS] <phase>` — e.g. `[2026-08-08 13:28:45] reading PRD from <path>`. The operator invoked the verb themselves, so the old `[ortus <verb>]` tag was per-line reading tax and was dropped (ortus-kawu). The timestamp is local time in the same shape the grind log file writes, so console and log lines can be compared without mental reformatting.
- One line per logical phase; close with a `done (<short summary>)` line.
- For phases that legitimately take >5s, include a coarse expectation in the message (`... (this typically takes 1-3 min)`) so silence doesn't get misread as hang.
- Use `ortus.core.output.progress(verb, phase)` — do NOT roll your own `print(...)`.

Exempt verbs:
- `tail` — streaming-by-design, the output IS the work.
- `interview` — interactive; the operator's typing provides the rhythm.

## Acceptance-criteria convention

When writing bd-issue acceptance criteria for code-changing work, prefer **"tests covering the changed surface must pass; CI catches regressions elsewhere"** over **"uv run pytest must pass"**. Follow `docs/testing.md`: implementation workers run directly affected modules or the bounded `uv run pytest -m fast -n auto --test-timeout=30` gate. Fresh verifiers expand by changed paths and risk; shared core or prompt changes use the broader hermetic `-m "fast or integration"` group. Both phases pass `-n auto` and leave `--enforce-duration-budget` to CI, which runs the gate the same way and owns the duration verdict against a budget scaled for that contention. The GitHub Actions matrix owns comprehensive hermetic coverage across Linux/macOS and Python 3.10/3.11/3.12. Network/build and live-provider smoke are tagged-release gates, never local worker defaults.

## Orchestrator

All autonomous loops run through `ortus grind`, the supported Python CLI. It selects and claims one bd issue, launches one fresh backend worker, and trusts observable bd state to decide whether the iteration succeeded, orphaned a claim, or made no change. Claude remains the default and uses a narrow `/goal` worker; Codex is optional and uses a plain `codex exec` task because slash commands are not expanded by that non-interactive surface.

## Quick Reference

```bash
ortus grind .         # Drive the queue to zero
ortus grind . --tasks 1     # One task and out
ortus grind . --backend codex  # Override the configured backend
bd ready              # Find available work
bd show <id>          # View issue details
bd update <id> --status in_progress  # Claim work
bd close <id>         # Complete work
bd dolt push          # Push beads to Dolt remote
```

## Tracker export

The tracker owns issue state; `.beads/issues.jsonl` is a passive export of it and
is the only tracker file a commit carries. Two things keep it honest:

- `bd hooks install` — once per clone. `bd init` points `core.hooksPath` at the
  tracked `.beads/hooks/`, but that setting is local to the machine that ran it:
  a clone gets the directory and none of the wiring, so git runs no tracker hook
  at all (which is how this repo's export drifted by 139 records). The install
  lands them in `.git/hooks/` for such a clone; `git config core.hooksPath
  .beads/hooks` is the equivalent one-liner. `ortus init --force` does it for
  you, and a fresh `ortus init` has it from the start. A clone that skipped the
  install is told rather than left to find out: `ortus check` resolves the hooks
  directory git will actually use and warns, with this command, when the
  tracker's `pre-commit` is not installed there.
- `ortus export` — regenerates the export from the tracker, atomically, with
  every term in `.beads/protected-terms.txt` removed first. That file is
  resolved per machine and gitignored: it lists this clone's host identity
  (home directory, login name) plus anything the operator adds, and a tracked
  copy would publish the strings it exists to suppress. Refresh through this
  verb, never with a bare `bd export` over the tracked path, and the export
  can be committed without leaking them.

## Session Completion

**When ending a work session**, you MUST complete ALL steps below. When a remote is configured, work is NOT complete until `git push` succeeds.

**MANDATORY WORKFLOW:**

1. **File issues for remaining work** - Create issues for anything that needs follow-up
2. **Run quality gates** (if code changed) - Tests, linters, builds
3. **Update issue status** - Close finished work, update in-progress items
4. **Refresh the tracked export** - after `bd close`, run `ortus export` and stage `.beads/issues.jsonl` in the same commit as the work; never export before the close
5. **PUSH TO REMOTE** - This is MANDATORY when a remote is configured:
   ```bash
   if [ -n "$(git remote)" ]; then
     git pull --rebase --autostash
     bd dolt push
     git push
     git status  # MUST show "up to date with origin"
   else
     echo "No git remote configured; skipping push (local-only project)."
   fi
   ```
6. **Clean up** - Clear stashes, prune remote branches
7. **Verify** - All changes committed AND pushed (when a remote is configured)
8. **Hand off** - Provide context for next session

**CRITICAL RULES:**
- When a remote is configured, work is NOT complete until `git push` succeeds
- NEVER stop before pushing when a remote exists - that leaves work stranded locally
- NEVER say "ready to push when you are" - YOU must push
- If push fails, resolve and retry until it succeeds


<!-- BEGIN BEADS INTEGRATION v:1 profile:minimal hash:ca08a54f -->
## Beads Issue Tracker

This project uses **bd (beads)** for issue tracking. Run `bd prime` to see full workflow context and commands.

### Quick Reference

```bash
bd ready              # Find available work
bd show <id>          # View issue details
bd update <id> --claim  # Claim work
bd close <id>         # Complete work
```

### Rules

- Use `bd` for ALL task tracking — do NOT use TodoWrite, TaskCreate, or markdown TODO lists
- Run `bd prime` for detailed command reference and session close protocol
- Use `bd remember` for persistent knowledge — do NOT use MEMORY.md files

See the canonical session-close checklist at the top of this file.
<!-- END BEADS INTEGRATION -->

<!-- BEGIN ortus block=agents schema=6 generated-by=ortus@0.6.1.dev27+g67855ee -->
## Ortus session rules

Managed by Ortus 0.6.1.dev27+g67855ee. Edit outside the markers freely — `ortus init`
rewrites only what sits between them, and `ortus check` reports drift.

### Issue tracking with bd

All work goes through bd. Find ready work, claim it, do it, close it:

```bash
bd ready                              # see what has no blockers
bd update <id> --status=in_progress   # claim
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

### CodeGraph

CodeGraph is a prerequisite of this repo, not an enhancement. Search
with it first, before grep, `rg`, find, or opening files: the
registered CodeGraph MCP tools (such as `codegraph_explore`) when they
are available, otherwise `codegraph explore "<symbols or question>"`,
`codegraph query`, or `codegraph node`. Fall back to grep or `rg` only
when CodeGraph cannot answer a search, and say so in the work you
report. A missing CLI, index, or MCP capability is fatal under
`codegraph = "required"` — stop and report the missing prerequisite
instead of falling back to a slower search.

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
<!-- END ortus block=agents -->
