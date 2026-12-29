"""M87 slice 1 (#543): recovery-planner semantic corruption.

Present-but-malformed state-deciding fields in the timeline /
policy / prior / work-item inputs used to be coerced by truthiness
or substring membership into real restart/reschedule candidates,
silently defaulted, bypass the cooldown (NaN comparisons), plan
the same fingerprint twice (duplicate subjects/work items), or
crash with a traceback the CLI does not catch. They now raise
ValueError (CLI exit 2, no plan written). Missing optional fields
keep legacy defaults; well-formed inputs plan identically.

Run: python3 -m unittest tests.test_guardian_recovery_corruption
"""

import copy
import importlib.util
import json
import os
import subprocess
import sys
import tempfile
import unittest

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))


def load_module():
    path = os.path.join(ROOT, "bin", "guardian_recovery.py")
    spec = importlib.util.spec_from_file_location(
        "guardian_recovery", path)
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


gr = load_module()
NOW = 2000.0
POLICY = {"max_actions": 5, "cooldown_s": 900, "per_subject_cap": 2,
          "allowed_actions": ["restart_lane", "reschedule_unsent"]}


def timeline(episode_over=None, **subject_over):
    episode = {"started_at": 1000.0, "ended_at": None, "open": True,
               "duration_seconds": None, "blocked": 3, "bypassed": 0,
               "snapshot_states": ["down"]}
    episode.update(episode_over or {})
    subject = {"subject": "lane:lane-1",
               "current_decision": "pause_new",
               "pause_episodes": [episode]}
    subject.update(subject_over)
    return {"schema": "guardian-timeline/1", "subjects": [subject]}


def plan(tl=None, policy=None, prior=None, work=None, now=NOW):
    return gr.plan_recovery(
        tl if tl is not None else timeline(),
        policy=copy.deepcopy(POLICY if policy is None else policy),
        now=now, prior_actions=prior, work_items=work)


class TestControlsPreserved(unittest.TestCase):
    def test_well_formed_plans_restart(self):
        outcome = plan()
        self.assertEqual([a["action"] for a in outcome["actions"]],
                         ["restart_lane"])

    def test_no_policy_empty_plan(self):
        outcome = gr.plan_recovery(timeline(), policy=None, now=NOW)
        self.assertEqual(outcome["actions"], [])

    def test_missing_optional_fields_keep_defaults(self):
        tl = {"subjects": [{"subject": "lane:lane-1",
                            "current_decision": "pause_new",
                            "pause_episodes": [
                                {"open": True,
                                 "snapshot_states": ["down"]}]}]}
        outcome = plan(tl=tl)
        self.assertEqual(outcome["counts"]["planned"], 1)

    def test_executor_hooks_key_tolerated(self):
        merged = gr.merge_policy(
            dict(POLICY, hooks={"restart_lane": {"argv": ["true"]}}))
        self.assertEqual(merged["cooldown_s"], 900)

    def test_cooldown_still_suppresses(self):
        fp = gr._fingerprint("lane:lane-1", "restart_lane", 1000.0)
        outcome = plan(prior=[{"fingerprint": fp,
                               "planned_at": 1900.0}])
        self.assertEqual(outcome["actions"], [])


class TestPolicyCorruption(unittest.TestCase):
    def test_bad_cooldown(self):
        for bad in (float("nan"), float("inf"), -1, "900", True):
            with self.subTest(bad=bad):
                with self.assertRaises(ValueError):
                    plan(policy=dict(POLICY, cooldown_s=bad))

    def test_unknown_policy_key(self):
        with self.assertRaises(ValueError):
            plan(policy=dict(POLICY, cooldown_sec=0))

    def test_duplicate_allowed_actions(self):
        with self.assertRaises(ValueError):
            plan(policy=dict(
                POLICY,
                allowed_actions=["restart_lane", "restart_lane"]))


class TestTimelineCorruption(unittest.TestCase):
    def test_episode_fields(self):
        cases = [
            {"open": "false"}, {"open": 1},
            {"snapshot_states": "down"},
            {"snapshot_states": ["downx"]},
            {"snapshot_states": ["down", "down"]},
            {"snapshot_states": [123]},
            {"blocked": "3"}, {"blocked": True}, {"blocked": -1},
            {"blocked": 1.5}, {"bypassed": -1},
            {"started_at": "1000"}, {"started_at": float("nan")},
            {"started_at": float("inf")}, {"started_at": -1},
            {"started_at": True},
            {"ended_at": 1500.0},  # open episode with ended_at
            {"open": False, "ended_at": 500.0,
             "duration_seconds": None},  # ends before start
            {"open": False, "ended_at": 1500.0,
             "duration_seconds": 999.0},  # inconsistent duration
            {"duration_seconds": float("nan")},
        ]
        for over in cases:
            with self.subTest(over=over):
                with self.assertRaises(ValueError):
                    plan(tl=timeline(episode_over=over))

    def test_subject_fields(self):
        for over in ({"subject": 123}, {"subject": " lane:lane-1 "},
                     {"subject": ""},
                     {"current_decision": "pause"},
                     {"current_decision": 123},
                     {"pause_episodes": "junk"},
                     {"pause_episodes": ["junk"]}):
            with self.subTest(over=over):
                with self.assertRaises(ValueError):
                    plan(tl=timeline(**over))

    def test_duplicate_subjects(self):
        tl = timeline()
        tl["subjects"].append(copy.deepcopy(tl["subjects"][0]))
        with self.assertRaises(ValueError):
            plan(tl=tl)

    def test_wrong_schema(self):
        tl = timeline()
        tl["schema"] = "guardian-admission-state/1"
        with self.assertRaises(ValueError):
            plan(tl=tl)


class TestPriorWorkNowCorruption(unittest.TestCase):
    def test_prior(self):
        fp = gr._fingerprint("lane:lane-1", "restart_lane", 1000.0)
        for prior in ([{"fingerprint": fp,
                        "planned_at": float("nan")}],
                      [{"fingerprint": fp, "planned_at": "1900"}],
                      [{"fingerprint": fp, "executed_at": -1,
                        "planned_at": 1900.0}],
                      [{"fingerprint": 123, "planned_at": 1900.0}],
                      [{"fingerprint": " padded ",
                        "planned_at": 1900.0}]):
            with self.subTest(prior=prior):
                with self.assertRaises(ValueError):
                    plan(prior=prior)

    def test_work_items(self):
        item = {"subject": "lane:lane-1", "id": "w1",
                "submission_state": "unsent"}
        for work in ([dict(item, id=7)],
                     [dict(item, subject=" lane:lane-1 ")],
                     [item, dict(item)]):
            with self.subTest(work=work):
                with self.assertRaises(ValueError):
                    plan(work=work)

    def test_now(self):
        for bad in (float("nan"), float("inf"), -5, "2000", True):
            with self.subTest(now=bad):
                with self.assertRaises(ValueError):
                    plan(now=bad)


class TestCliFailLoud(unittest.TestCase):
    def run_cli(self, tmp, tl, extra=()):
        tl_path = os.path.join(tmp, "timeline.json")
        policy_path = os.path.join(tmp, "policy.json")
        out_path = os.path.join(tmp, "plan.json")
        with open(tl_path, "w", encoding="utf-8") as handle:
            json.dump(tl, handle)
        with open(policy_path, "w", encoding="utf-8") as handle:
            json.dump(POLICY, handle)
        proc = subprocess.run(
            [sys.executable,
             os.path.join(ROOT, "bin", "guardian_recovery.py"),
             "--timeline", tl_path, "--policy", policy_path,
             "--now", "2000", "--out", out_path, *extra],
            capture_output=True, text=True)
        return proc, out_path

    def test_corrupt_timeline_exit2_no_out(self):
        with tempfile.TemporaryDirectory() as tmp:
            proc, out_path = self.run_cli(
                tmp, timeline(episode_over={"open": "false"}))
            self.assertEqual(proc.returncode, 2, proc.stderr)
            self.assertFalse(os.path.exists(out_path))

    def test_corrupt_run_preserves_existing_out(self):
        with tempfile.TemporaryDirectory() as tmp:
            proc, out_path = self.run_cli(tmp, timeline())
            self.assertEqual(proc.returncode, 0, proc.stderr)
            with open(out_path, "rb") as handle:
                before = handle.read()
            proc, _ = self.run_cli(
                tmp, timeline(episode_over={"blocked": "3"}))
            self.assertEqual(proc.returncode, 2, proc.stderr)
            with open(out_path, "rb") as handle:
                self.assertEqual(handle.read(), before)

    def test_now_nan_exit2(self):
        with tempfile.TemporaryDirectory() as tmp:
            tl_path = os.path.join(tmp, "timeline.json")
            with open(tl_path, "w", encoding="utf-8") as handle:
                json.dump(timeline(), handle)
            proc = subprocess.run(
                [sys.executable,
                 os.path.join(ROOT, "bin", "guardian_recovery.py"),
                 "--timeline", tl_path, "--now", "nan"],
                capture_output=True, text=True)
            self.assertEqual(proc.returncode, 2, proc.stderr)


if __name__ == "__main__":
    unittest.main()
