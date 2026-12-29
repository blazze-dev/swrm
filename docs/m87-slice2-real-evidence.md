# M87 slice 2 — real corrupt recovery-planner input evidence

Guardian stage 46 (epic #542, slice 2 #544). Run against merged
main `44b093f` (slice 1 PR #545). Every step is a real separate
process over timeline/policy/prior/work-item JSON files written to
disk in an isolated home:
`bin/guardian_recovery.py --timeline --policy --prior --work-items
--now 2000 --out plan.json` (exit 0 = plan written, exit 2 =
corrupt input, no plan written).

Pre-M87, on `49db594`: present-but-malformed state-deciding fields
were coerced by truthiness/substring membership into real
restart/reschedule candidates, silently defaulted, bypassed the
cooldown via NaN comparisons, planned one fingerprint twice
(duplicate subjects), or crashed with an uncaught traceback —
policy `cooldown_s: NaN`, typo'd policy keys, episode
`open: "false"`, `snapshot_states: "down"`, `blocked: true/-1/"3"`,
`started_at: "1000"/NaN`, numeric/padded subjects, bogus
`current_decision`, wrong timeline schema, prior `planned_at: NaN`,
numeric work-item ids, and `now: NaN/inf/negative`. Repro: 21/23
corrupt cases still produced a plan or crashed (controls correct).

Driver result: **22/22 PASS**.

| Check | Result |
| --- | --- |
| control well-formed restart | PASS, exit=0, actions=['restart_lane'] |
| control no policy empty plan | PASS, exit=0, actions=[] |
| control cooldown suppresses | PASS, exit=0, actions=[] |
| control reschedule after recovery | PASS, exit=0, actions=['reschedule_unsent'] |
| corrupt cooldown NaN | PASS, exit=2, no out written |
| corrupt policy typo key | PASS, exit=2, no out written |
| corrupt duplicate allowed_actions | PASS, exit=2, no out written |
| corrupt episode open string | PASS, exit=2, no out written |
| corrupt snapshot_states string | PASS, exit=2, no out written |
| corrupt snapshot_states unknown | PASS, exit=2, no out written |
| corrupt blocked string | PASS, exit=2, no out written |
| corrupt blocked bool | PASS, exit=2, no out written |
| corrupt started_at NaN | PASS, exit=2, no out written |
| corrupt subject numeric | PASS, exit=2, no out written |
| corrupt current_decision bogus | PASS, exit=2, no out written |
| corrupt prior planned_at NaN | PASS, exit=2, no out written |
| corrupt work item id numeric | PASS, exit=2, no out written |
| corrupt now nan | PASS, exit=2, no out written |
| corrupt now inf | PASS, exit=2, no out written |
| corrupt duplicate subjects | PASS, exit=2, no out written |
| corrupt timeline schema | PASS, exit=2, no out written |
| corrupt run vs existing out | PASS, exit=2, byte-identical |

Preserved semantics, covered by slice 1 tests: no-policy empty
plan, defaults and missing optional fields unchanged, executor
`hooks` policy key tolerated, cooldown/caps unchanged, manual
drain never restarted, uncertain/in_flight work never
rescheduled.
