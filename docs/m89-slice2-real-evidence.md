# M89 slice 2 — real corrupt fingerprint-registry evidence

Guardian stage 48 (epic #552, slice 2 #554). Run against merged
main `87efb0a` (slice 1 PR #555). Every step is a real separate
process over decisions/registry files written to disk, driving
`bin/guardian_fingerprint.py scan --decisions --registry --now
--diagnosis-hook-json` with a real marker hook (rc 0 = scanned,
rc 2 = corrupt registry fail-loud, registry byte-unchanged,
marker = hook executions).

Pre-M89, on `d5cea58`: `load_registry` semantically trusted most
entry fields. Probe (44 cases, controls correct): 12 uncaught
crashes (episode/seen_count string/list/NaN, non-dict diagnosis,
list/dict subject) plus silent corruption — episode 0/-5/bool/1.5
and seen_count -10/bool/float accepted, diagnosis status typo or
uppercase never firing, a `pending` diagnosis carrying run
evidence re-firing the one-shot hook, subject
mismatch/padded/empty/int never resolving on allow, string/NaN
timestamps accepted, `resolved_at` NaN/string bypassing the flap
cooldown into a new episode plus hook re-fire, missing core
fields silently resetting episode/diagnosis, `attempts=0`
accepted.

Driver result: **15/15 PASS**.

| Check | Result |
| --- | --- |
| valid new pause hook fires once | PASS, rc=0, marker=1 |
| valid repeat done no refire | PASS, marker=1 |
| valid allow resolves | PASS, resolved=1 |
| valid flap restore, hook not refired | PASS, flap=1, marker=0 |
| legacy resolved_at=None retained | PASS, pruned=0 |
| episode string | PASS, rc=2, registry unchanged, marker=0 |
| seen_count NaN | PASS, rc=2, unchanged, marker=0 |
| diagnosis non-dict | PASS, rc=2, unchanged, marker=0 |
| diagnosis status typo | PASS, rc=2, unchanged, marker=0 |
| pending with run evidence, no refire | PASS, rc=2, unchanged, marker=0 |
| subject list | PASS, rc=2, unchanged, marker=0 |
| subject fingerprint mismatch | PASS, rc=2, unchanged, marker=0 |
| flap resolved_at NaN, no refire | PASS, rc=2, unchanged, marker=0 |
| attempts=0 | PASS, rc=2, unchanged, marker=0 |
| missing diagnosis | PASS, rc=2, unchanged, marker=0 |

No CLI name, bin path, `OPENSWARM_*` variable, subcommand
signature, or SKILL contract changed. Legacy shapes preserved:
pre-M56 flap absence, pre-M57 tombstones absence, pre-M71
attempts absence, resolved+`resolved_at=None` retention, int
timestamps.
