"""M88 slice 1 (#548): recovery-executor semantic corruption.

Present-but-malformed plan/policy/ledger fields used to be
silently coerced into real hook runs (NaN hook timeout voiding
the bound, typo'd hook key defaulting, duplicate fingerprint in
one plan executing twice, malformed episode/work-item evidence
re-validating), bypass the cooldown (ledger executed_at
NaN/string/bool ignored), or crash with an uncaught traceback
(non-string work_item, list/dict ledger fingerprints). They now
reject per-action or fail closed with ValueError (CLI exit 2).
Well-formed inputs behave identically.

Run: python3 -m unittest tests.test_guardian_recovery_exec_corruption
"""

import importlib.util
import json
import os
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT / "bin"))
spec = importlib.util.spec_from_file_location(
    "guardian_recovery_exec", ROOT / "bin" / "guardian_recovery_exec.py")
executor = importlib.util.module_from_spec(spec)
spec.loader.exec_module(executor)
planner = executor.planner

NOW = 1_800_000_000.0
EPISODE = 1_700_000_000.0


def action(subject="lane-a", act="restart_lane", seed=EPISODE,
           evidence=None):
    if evidence is None:
        evidence = {"episode_started_at": seed}
    return {"subject": subject, "action": act,
            "fingerprint": planner._fingerprint(subject, act, seed),
            "evidence": evidence}


def plan(actions):
    return {"schema": planner.SCHEMA, "generated_at": NOW - 10,
            "actions": actions}


def policy(marker=None, **hook_over):
    if marker:
        argv = [sys.executable, "-c",
                "open(%r, 'a').write('x\\n')" % marker]
    else:
        argv = [sys.executable, "-c", "pass", "{subject}",
                "{work_item}"]
    hook = {"argv": argv}
    hook.update(hook_over)
    return {"hooks": {"restart_lane": dict(hook),
                      "reschedule_unsent": dict(hook)}}


class ExecutorCorruptionTest(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.ledger = os.path.join(self.tmp.name, "ledger.jsonl")
        self.marker = os.path.join(self.tmp.name, "marker")

    def run_plan(self, p, pol=None, dry=True, ledger=False, **kw):
        return executor.execute_plan(
            p, pol if pol is not None else policy(),
            ledger_path=self.ledger if ledger else None,
            dry_run=dry, now=NOW, **kw)

    def write_ledger(self, rows):
        with open(self.ledger, "w", encoding="utf-8") as handle:
            for row in rows:
                handle.write(json.dumps(row) + "\n")

    def marker_lines(self):
        if not os.path.exists(self.marker):
            return 0
        with open(self.marker, encoding="utf-8") as handle:
            return handle.read().count("x")

    # -- controls -------------------------------------------------
    def test_valid_plan_would_execute(self):
        out = self.run_plan(plan([action()]))
        self.assertEqual([r["result"] for r in out["results"]],
                         ["would_execute"])

    def test_valid_work_item_and_int_episode(self):
        out = self.run_plan(plan([
            action(act="reschedule_unsent", seed="work:w1",
                   evidence={"work_item": "w1"}),
            action(subject="lane-b", seed=1700000000,
                   evidence={"episode_started_at": 1700000000}),
        ]))
        self.assertEqual([r["result"] for r in out["results"]],
                         ["would_execute", "would_execute"])

    def test_distinct_fingerprints_same_subject_both_run(self):
        out = self.run_plan(plan([action(),
                                  action(seed=EPISODE + 60)]))
        self.assertEqual([r["result"] for r in out["results"]],
                         ["would_execute", "would_execute"])

    # -- hook policy ----------------------------------------------
    def test_nan_hook_timeout_raises(self):
        with self.assertRaises(ValueError):
            self.run_plan(plan([action()]),
                          policy(timeout_s=float("nan")))

    def test_unknown_hook_key_raises(self):
        with self.assertRaises(ValueError):
            self.run_plan(plan([action()]), policy(timout_s=0.001))

    # -- plan actions ---------------------------------------------
    def test_duplicate_fingerprint_executes_once(self):
        out = self.run_plan(plan([action(), action()]),
                            policy(marker=self.marker),
                            dry=False, ledger=True)
        self.assertEqual([r["result"] for r in out["results"]],
                         ["executed", "rejected"])
        self.assertIn("duplicate fingerprint",
                      out["results"][1]["reason"])
        self.assertEqual(self.marker_lines(), 1)

    def test_malformed_work_item_rejected_not_crash(self):
        for bad in (123, True, ["w1"], {"id": "w1"}, " w1 "):
            with self.subTest(work_item=bad):
                out = self.run_plan(plan([action(
                    act="reschedule_unsent", seed="work:%s" % bad,
                    evidence={"work_item": bad})]))
                self.assertEqual(out["results"][0]["result"],
                                 "rejected")
                self.assertIsNone(out["results"][0]["work_item"]
                                  if not isinstance(bad, str)
                                  else None)

    def test_malformed_episode_start_rejected(self):
        for bad in ("not-a-time", float("nan"), float("inf"), True,
                    [1700000000], -5):
            with self.subTest(episode_started_at=bad):
                out = self.run_plan(plan([action(
                    seed=bad,
                    evidence={"episode_started_at": bad})]))
                self.assertEqual(out["results"][0]["result"],
                                 "rejected")

    def test_malformed_subject_rejected(self):
        for bad in (" lane-a ", "x" * 500, "", 123, None):
            with self.subTest(subject=bad):
                out = self.run_plan(plan([action(subject=bad)]))
                self.assertEqual(out["results"][0]["result"],
                                 "rejected")

    def test_malformed_action_does_not_poison_ledger(self):
        bad = action()
        bad["fingerprint"] = ["x"]
        bad["action"] = ["restart_lane"]
        out = self.run_plan(plan([bad]), policy(marker=self.marker),
                            dry=False, ledger=True)
        self.assertEqual(out["results"][0]["result"], "rejected")
        # Next run over the ledger we just wrote must not fail
        # closed on our own rejected row.
        out = self.run_plan(plan([action()]),
                            policy(marker=self.marker),
                            dry=False, ledger=True)
        self.assertEqual(out["results"][0]["result"], "executed")
        self.assertEqual(self.marker_lines(), 1)

    # -- ledger rows ----------------------------------------------
    def test_corrupt_ledger_executed_at_fails_closed(self):
        fp = action()["fingerprint"]
        for bad in (float("nan"), "just now", True, [NOW]):
            with self.subTest(executed_at=bad):
                self.write_ledger([{"result": "executed",
                                    "fingerprint": fp,
                                    "executed_at": bad}])
                with open(self.ledger, "rb") as handle:
                    before = handle.read()
                with self.assertRaises(ValueError):
                    self.run_plan(plan([action()]),
                                  policy(marker=self.marker),
                                  dry=False, ledger=True)
                with open(self.ledger, "rb") as handle:
                    self.assertEqual(handle.read(), before)
                self.assertEqual(self.marker_lines(), 0)

    def test_corrupt_ledger_fingerprints_fail_closed(self):
        for row in ({"result": "executed", "fingerprint": ["x"],
                     "executed_at": NOW - 10},
                    {"result": "plan_consumed",
                     "plan_fingerprint": ["x"],
                     "executed_at": NOW - 10},
                    {"result": "executed", "fingerprint": "abc",
                     "plan_fingerprint": {"a": 1},
                     "executed_at": NOW - 10}):
            with self.subTest(row=row):
                self.write_ledger([row])
                with self.assertRaises(ValueError):
                    self.run_plan(plan([action()]),
                                  policy(marker=self.marker),
                                  dry=False, ledger=True)
                self.assertEqual(self.marker_lines(), 0)

    def test_corrupt_ledger_fails_closed_under_retention(self):
        # Compaction must not prune a corrupt row past the
        # cooldown decision.
        fp = action()["fingerprint"]
        rows = [{"result": "executed", "fingerprint": "fp%010d" % i,
                 "plan_fingerprint": "plan%010d" % i,
                 "executed_at": NOW - 10000 - i} for i in range(6)]
        rows.append({"result": "executed", "fingerprint": fp,
                     "executed_at": float("nan")})
        self.write_ledger(rows)
        with open(self.ledger, "rb") as handle:
            before = handle.read()
        with self.assertRaises(ValueError):
            self.run_plan(plan([action()]),
                          policy(marker=self.marker),
                          dry=False, ledger=True,
                          ledger_max_entries=5)
        with open(self.ledger, "rb") as handle:
            self.assertEqual(handle.read(), before)
        self.assertEqual(self.marker_lines(), 0)

    def test_legacy_ledger_rows_tolerated(self):
        self.write_ledger([
            {"result": "executed"},  # no identity fields at all
            {"result": "executed", "fingerprint": None,
             "plan_fingerprint": None, "executed_at": None},
            {"result": "executed", "fingerprint": "otherfp0000"},
        ])
        out = self.run_plan(plan([action()]), dry=True, ledger=True)
        self.assertEqual(out["results"][0]["result"],
                         "would_execute")

    def test_cooldown_still_applies_to_valid_row(self):
        fp = action()["fingerprint"]
        self.write_ledger([{"result": "executed", "fingerprint": fp,
                            "executed_at": NOW - 10}])
        out = self.run_plan(plan([action()]), dry=True, ledger=True)
        self.assertEqual(out["results"][0]["result"], "rejected")
        self.assertIn("cooldown", out["results"][0]["reason"])

    # -- CLI --------------------------------------------------------
    def test_cli_nan_timeout_exit_2_no_traceback(self):
        plan_path = os.path.join(self.tmp.name, "plan.json")
        policy_path = os.path.join(self.tmp.name, "policy.json")
        with open(plan_path, "w", encoding="utf-8") as handle:
            json.dump(plan([action()]), handle)
        with open(policy_path, "w", encoding="utf-8") as handle:
            json.dump(policy(timeout_s=float("nan")), handle)
        proc = subprocess.run(
            [sys.executable,
             str(ROOT / "bin" / "guardian_recovery_exec.py"),
             "--plan", plan_path, "--policy", policy_path,
             "--dry-run", "--now", str(NOW)],
            capture_output=True, text=True, timeout=60)
        self.assertEqual(proc.returncode, 2)
        self.assertNotIn("Traceback", proc.stderr)
        self.assertIn("timeout_s", proc.stdout)


if __name__ == "__main__":
    unittest.main()
