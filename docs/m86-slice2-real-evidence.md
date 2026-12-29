# M86 slice 2 — real corrupt-observation evidence

Guardian stage 45 (epic #537, slice 2 #539). Run against merged
main `77d2265` (slice 1 PR #540). Every step is a real separate
process over observation JSON files written to disk:
`bin/guardian_observe.py observe --input --snapshot --now`
(exit 0 = snapshot written, exit 2 = corrupt observation/thresholds,
no snapshot written) and `bin/guardian_cycle.py --once --warn-pct 0`
(exit 2 at startup).

Pre-M86, on `381af31`: present-but-malformed state-deciding fields
were silently dropped or coerced, so corrupt observations read `ok`
and admission allowed new work — string/NaN/bool/negative resource
metrics, NaN/inf timestamps (fresh forever), string/fractional
provider `http_status`, NaN `quota_remaining`, string
`quota_supported`, string `reachable`, numeric lane `status`,
coerced/padded subject ids, and thresholds that silently defaulted
(string warn pct, typo'd keys, warn >= crit, negative stale
window). Repro: 20/24 RED cases read `ok`/`unknown`/`stale` instead
of failing loud (controls correct).

Driver result: **29/29 PASS**.

| Check | Result |
| --- | --- |
| control resource cpu 40 | PASS, exit=0, state ok |
| control resource cpu 99 | PASS, exit=0, state down |
| control provider quota 10 | PASS, exit=0, state ok |
| control placeholder (no ts/metrics) | PASS, exit=0, state unknown |
| control missing metrics | PASS, exit=0, state unknown |
| provider 503 (real signal) | PASS, exit=0, state down |
| provider 429 | PASS, exit=0, state degraded |
| corrupt cpu_pct string `'99'` | PASS, exit=2, no snapshot |
| corrupt cpu_pct NaN | PASS, exit=2, no snapshot |
| corrupt cpu_pct bool true | PASS, exit=2, no snapshot |
| corrupt cpu_pct negative | PASS, exit=2, no snapshot |
| corrupt mem_pct null | PASS, exit=2, no snapshot |
| corrupt ts NaN | PASS, exit=2, no snapshot |
| corrupt ts inf | PASS, exit=2, no snapshot |
| corrupt http_status string `'429'` | PASS, exit=2, no snapshot |
| corrupt http_status 429.5 | PASS, exit=2, no snapshot |
| corrupt quota_remaining NaN | PASS, exit=2, no snapshot |
| corrupt quota_supported string | PASS, exit=2, no snapshot |
| corrupt reachable string `'false'` | PASS, exit=2, no snapshot |
| corrupt lane status 123 | PASS, exit=2, no snapshot |
| corrupt id numeric 123 | PASS, exit=2, no snapshot |
| corrupt id whitespace padded | PASS, exit=2, no snapshot |
| corrupt typo payload key `observationz` | PASS, exit=2, no snapshot |
| corrupt threshold `--warn-pct 0` | PASS, exit=2, no snapshot |
| corrupt threshold warn>=crit | PASS, exit=2, no snapshot |
| corrupt threshold `--stale-after -1` | PASS, exit=2, no snapshot |
| corrupt threshold `--warn-pct nan` | PASS, exit=2, no snapshot |
| corrupt run vs existing snapshot | PASS, exit=2, byte-identical |
| guardian_cycle `--warn-pct 0` | PASS, exit=2 at startup |

Preserved semantics, covered by slice 1 tests: missing fields still
read `unknown`, placeholder semantics unchanged, well-formed
observations unchanged, and a well-formed provider 5xx reads `down`
(other 4xx `degraded`) rather than raising — it is a real signal,
not corruption.
