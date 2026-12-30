# M88 slice 2 — real corrupt recovery-executor input evidence

Guardian stage 47 (epic #547, slice 2 #549). Run against merged
main `956ada6` (slice 1 PR #550). Every step is a real separate
process over plan/policy/ledger files written to disk, driving
`bin/guardian_recovery_exec.py --plan --policy --ledger --now`
with a real marker hook (exit 0 = executed, 1 = rejected,
2 = corrupt config/ledger fail-closed).

Pre-M88, on `56d9a41`: present-but-malformed executor inputs were
silently coerced into real hook runs or crashed — hook
`timeout_s: NaN` voiding the execution bound, typo'd hook keys
defaulting, the same fingerprint twice in one plan executing the
hook twice, non-string `evidence.work_item` crashing argv
substitution, string/NaN/bool/list/negative
`episode_started_at` re-validating, padded/oversized subjects,
ledger `executed_at` NaN/string/bool ignored for cooldown, and
list/dict ledger fingerprints crashing unhashable. Repro: 20/20
corrupt cases would_execute / crashed / double-executed
(controls correct).

Driver result: **13/13 PASS**.

| Check | Result |
| --- | --- |
| valid executes once | PASS, rc=0, marker=1 |
| duplicate fingerprint single execution | PASS, results=[executed, rejected], marker=1 |
| NaN timeout exit 2 | PASS, rc=2, no traceback, marker=0 |
| typo hook key exit 2 | PASS, rc=2, marker=0 |
| work_item int rejected | PASS, rc=1, marker=0 |
| episode string rejected | PASS, rc=1, marker=0 |
| episode NaN rejected | PASS, rc=1, marker=0 |
| subject padded rejected | PASS, rc=1, marker=0 |
| subject oversized rejected | PASS, rc=1, marker=0 |
| corrupt ledger cooldown fail-closed | PASS, rc=2, ledger unchanged (1 line), marker=0 |
| corrupt ledger plan_fingerprint exit 2 | PASS, rc=2, no traceback, marker=0 |
| legacy ledger tolerated | PASS, rc=0, marker=1 |
| cooldown still applies | PASS, rc=1 (dry-run rejected), marker=0 |

No CLI name, bin path, `OPENSWARM_*` variable, subcommand
signature or SKILL contract changes. Legacy ledger rows without
identity fields keep their previous handling; well-formed
plans/policies execute identically.
