# Test suite audit (ortus-h5s5)

Before: 2589 tests collected across 128 test files (`uv run pytest --collect-only -q`)
After: 2560 tests collected across 128 test files

The audit asked whether each test still guards a live surface. Tests whose
subject is gone were deleted. Tests that are old but still guard shipped
code stayed. No test file was removed outright. 29 collected tests are gone:
26 in `tests/test_grind.py`, 2 in `tests/test_codex_tail_decoder.py`, 1 in
`tests/test_grind_prompt_content.py`.

## Deleted or trimmed

| File | Test or artifact | Reason |
| --- | --- | --- |
| `tests/test_codex_tail_decoder.py` | `test_bash_decoder_matches_the_same_golden` | Compared output with `ortus/tail.sh`, which was removed in the bash toolkit sunset. It always skipped. |
| `tests/test_codex_tail_decoder.py` | `test_bash_decoder_fails_loudly_and_nonzero_on_truncated_event` | Same: ran `ortus/tail.sh --decode`, which no longer exists. It always skipped. |
| `tests/test_codex_tail_decoder.py` | `TAIL_SH`, `_render_sh`, `requires_bash_tail`, `requires_jq` | Helpers used only by the two bash tests above. |
| `tests/test_grind_prompt_content.py` | `test_ralph_prompt_marked_superseded`, `RALPH_PROMPT` | `ralph-prompt.md` was removed in the Phase 5 sunset, so the test always skipped. |
| `tests/test_rm_rf_guidance.py` | skip branch in `test_goal_prompt_carries_rm_rf_guidance_while_denied` | Trimmed, not deleted. The skip fired only if the settings template stopped denying `rm -rf`, which `test_settings_template_still_denies_rm_rf` already forbids. It is now a hard assertion. |
| `tests/test_grind.py` | 19 tests marked `_F2HE2_NO_VERIFY` (26 collected, counting parametrize cases) | Skipped unconditionally since f2he.2 ("grind judges bd status only; no Claims, verifier, or Ortus close"). They also called `JournalStore`, which ortus-0uy1.3 deleted from `src/`, so they could not run even with the skip removed. The 19 are: `test_verifier_report_and_mutation_isolation`, `test_blocked_verification_spends_no_budget`, `test_codex_rejects_implementation_worker_that_closes_issue`, `test_claim_disagreement_fails_per_criterion`, `test_exit_line_accounts_for_retry`, `test_flag_off_spawns_no_verifier_agent`, `test_grind_blockers_print_verbatim_on_console`, `test_grind_console_prints_claim_with_title`, `test_grind_console_prints_tally_and_finalization`, `test_grind_console_prints_verdict_line`, `test_grind_healthy_codegraph_lines_are_log_only`, `test_grind_routes_phase_profiles_and_fast_only_to_implementation`, `test_missing_claims_block_fails_with_name`, `test_primary_checkout_never_leaves_integration`, `test_primary_side_commit_stays_out_of_candidate`, `test_reviewer_flag_runs_after_green_only`, `test_verdictless_failure_names_issue_and_action`, `test_verification_comment_is_the_runner_record`, `test_verification_preflight_aborts_the_run_naming_the_probe`. |
| `tests/test_grind.py` | `_emit_verdict`, `_post_claims`, `_narrated_grind`, `_RecordingWorker`, `_machine_grind`, `_blocked_verifier_grind`, `_verdictless_grind`, `_enable_reviewer`, `_comments_text`, `_F2HE2_NO_VERIFY` | Helpers and the skip marker used only by those 19 tests. |
| `tests/smoke-ralph-zfc.log` | tracked artifact | Deleted. Bash-era smoke log. No test or source file references it. `prd/PRD-ortus-global-cli.md` already marked it DELETE. |
| `tests/smoke-target.txt` | tracked artifact | Deleted for the same reason as `smoke-ralph-zfc.log`. |

AC-9 needed `uv run ruff check tests` to pass. That meant lint-only fixes
that do not change what any test asserts: unused imports removed from
`tests/test_check.py`, `tests/test_cli_verbs.py`, `tests/test_grind_logic.py`
and `tests/test_human.py`; the ambiguous `l` renamed in
`tests/test_core_checks.py` and `tests/test_parallel_planner.py`; and a
`noqa: F811` on the imported `workers` fixture in
`tests/test_parallel_budget.py`.

## Kept on purpose

- The removed-feature guard test: keep. It is a cheap guard that keeps the
  removed judge from coming back, and it pins the one allowed shim in
  `src/ortus/core/config.py`.
- `tests/test_legacy_judge_config.py`: keep. The legacy-config shim it
  covers (`LEGACY_JUDGE_TABLE` through `_warn_legacy_judge` in
  `src/ortus/core/config.py`) still ships. It strips old `[judge]` table
  and legacy judge keys from other repositories' `.ortusrc` files.
- `tests/test_core_agent.py` "Do not invoke goal.sh or ralph.sh" strings:
  keep. `src/ortus/prompts/conditions/work-issue.txt` still ships that
  sentence, so the strings guard a live prompt contract.
- `tests/test_install_sh.py`: keep. `scripts/install.sh` still exists.
- `tests/test_tail.py`, `tests/test_core_hooks.py`,
  `tests/test_codex_event_fixture.py`, `tests/test_smoke_local.py`,
  `tests/regression/test_grind_no_stream_leak.py`: keep. They mention
  bash-era names only in comments, legacy log-name globs, or fixtures that
  `ortus tail` still has to read. Every test in them exercises the Python CLI.
- `tests/test_parallel_verify.py` `check.sh`: untouched. It is a fixture
  command inside a temp workspace, not an Ortus bash script.

## Search method

CodeGraph answered the symbol questions: the source of
`tests/test_codex_tail_decoder.py` and the callers of `TAIL_SH`. `rg` was the
fallback for things CodeGraph does not index: skip reasons, bash file names
in strings and comments, references to the smoke artifacts, and the
`JournalStore` name, which has no definition left in `src/`. Helper
reachability inside `tests/test_grind.py` came from an AST walk over that
file.

## Full suite

The worker ran bounded subsets. The full run belongs to the operator or a
release run: `uv run pytest -q`.
