"""M89 slice 1 (#553): fingerprint registry semantic corruption.

load_registry must fail loud (RegistryError, file untouched) on
semantically corrupt entries instead of letting scan crash with an
uncaught TypeError/ValueError or silently reset episode/diagnosis,
never resolve, never fire, or bypass the flap cooldown and re-fire
the one-shot diagnosis hook. Legacy optional-field absence
(pre-M56 flap, pre-M57 tombstones, pre-M71 attempts) and the
resolved+resolved_at=None retention shape stay valid.

Run: python3 -m unittest \
    tests.test_guardian_fingerprint_registry_corruption
"""

import copy
import importlib.util
import json
import math
import os
import tempfile
import unittest

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))


def load_module():
    path = os.path.join(ROOT, "bin", "guardian_fingerprint.py")
    spec = importlib.util.spec_from_file_location(
        "guardian_fingerprint", path)
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


gf = load_module()
NOW = 1800000000.0


def valid_registry():
    registry = gf.empty_registry()
    gf.scan([{"subject": "lane-a", "decision": "pause_new",
              "effective_state": "down", "reason": "disk full"}],
            registry, now=NOW - 100)
    entry = next(iter(registry["entries"].values()))
    entry["episode"] = 2
    entry["seen_count"] = 3
    entry["diagnosis"] = {"status": "done", "ran_at": NOW - 90,
                          "exit_code": 0, "digest": "a" * 64,
                          "output_truncated": False}
    return registry


class RegistryCorruptionCase(unittest.TestCase):
    def setUp(self):
        self.dir = tempfile.mkdtemp()
        self.path = os.path.join(self.dir, "registry.json")

    def write(self, registry):
        with open(self.path, "w", encoding="utf-8") as handle:
            json.dump(registry, handle)
        with open(self.path, "rb") as handle:
            return handle.read()

    def assert_corrupt(self, mutate):
        registry = valid_registry()
        mutate(registry, next(iter(registry["entries"].values())))
        before = self.write(registry)
        with self.assertRaises(gf.RegistryError):
            gf.load_registry(self.path)
        with open(self.path, "rb") as handle:
            self.assertEqual(handle.read(), before)

    def assert_valid(self, mutate=lambda reg, entry: None):
        registry = valid_registry()
        mutate(registry, next(iter(registry["entries"].values())))
        self.write(registry)
        loaded = gf.load_registry(self.path)
        self.assertEqual(len(loaded["entries"]), 1)
        return loaded


class TestValidShapes(RegistryCorruptionCase):
    def test_valid_entry_loads(self):
        self.assert_valid()

    def test_legacy_optional_fields_absent(self):
        def mutate(reg, entry):
            reg.pop("tombstones", None)
            for field in ("flap_count", "last_flap_at"):
                entry.pop(field, None)
        self.assert_valid(mutate)

    def test_resolved_with_none_resolved_at_retained(self):
        def mutate(reg, entry):
            entry["status"] = "resolved"
            entry["resolved_at"] = None
        self.assert_valid(mutate)

    def test_int_timestamps_load(self):
        def mutate(reg, entry):
            entry["first_seen"] = int(NOW) - 100
            entry["last_seen"] = int(NOW) - 50
            entry["diagnosis"]["ran_at"] = int(NOW) - 90
        self.assert_valid(mutate)

    def test_all_diagnosis_status_shapes_load(self):
        shapes = [
            {"status": "pending", "ran_at": None,
             "exit_code": None, "digest": None},
            {"status": "running", "ran_at": NOW - 5,
             "exit_code": None, "digest": None,
             "attempts": 1, "retry_in_scans": 1},
            {"status": "done", "ran_at": NOW - 5,
             "exit_code": 0, "digest": "b" * 64},
            {"status": "failed", "ran_at": NOW - 5,
             "exit_code": 7, "digest": "c" * 64},
            {"status": "failed", "ran_at": NOW - 5,
             "exit_code": None, "digest": None,
             "error": "spawn failed"},
            {"status": "timeout", "ran_at": NOW - 5,
             "exit_code": None, "digest": "d" * 64},
            {"status": "skipped", "ran_at": None,
             "exit_code": None, "digest": None},
            {"status": "exhausted", "ran_at": NOW - 5,
             "exit_code": 7, "digest": "e" * 64,
             "attempts": 3, "retry_in_scans": 0},
        ]
        for shape in shapes:
            with self.subTest(status=shape["status"]):
                self.assert_valid(
                    lambda reg, entry, s=shape:
                    entry.__setitem__("diagnosis", copy.deepcopy(s)))


class TestCorruptIdentity(RegistryCorruptionCase):
    def test_subject_corruption(self):
        for value in (["lane-a"], {"a": 1}, 7, "", " lane-a ",
                      "lane-b", "x" * 201, None):
            with self.subTest(subject=value):
                self.assert_corrupt(
                    lambda reg, entry, v=value:
                    entry.__setitem__("subject", v))

    def test_state_and_reason_corruption(self):
        for field, value in (("state", ["down"]), ("state", ""),
                             ("state", "Down"), ("state", " down "),
                             ("reason", {"x": 1}), ("reason", None),
                             ("reason", "Disk Full 123"),
                             ("reason", "x" * 501)):
            with self.subTest(field=field, value=value):
                self.assert_corrupt(
                    lambda reg, entry, f=field, v=value:
                    entry.__setitem__(f, v))

    def test_fingerprint_key_not_16_hex(self):
        def mutate(reg, entry):
            reg["entries"] = {"zzz": dict(entry, fingerprint="zzz")}
        self.assert_corrupt(mutate)

    def test_missing_core_fields(self):
        for field in ("subject", "state", "reason", "first_seen",
                      "last_seen", "seen_count", "episode",
                      "resolved_at", "diagnosis"):
            with self.subTest(field=field):
                self.assert_corrupt(
                    lambda reg, entry, f=field: entry.pop(f))

    def test_entry_and_tombstone_duplicate_identity(self):
        def mutate(reg, entry):
            fp = entry["fingerprint"]
            reg["tombstones"] = {fp: {
                "fingerprint": fp, "episode": 1, "flap_count": 0,
                "last_flap_at": None, "resolved_at": NOW - 10,
                "pruned_at": NOW - 5}}
        self.assert_corrupt(mutate)


class TestCorruptCountersAndTimes(RegistryCorruptionCase):
    def test_episode_corruption(self):
        for value in ("x", [2], {"a": 1}, 0, -5, True, 1.5,
                      float("nan"), None):
            with self.subTest(episode=value):
                self.assert_corrupt(
                    lambda reg, entry, v=value:
                    entry.__setitem__("episode", v))

    def test_seen_count_corruption(self):
        for value in ("x", [3], float("nan"), 0, -10, True, 2.9,
                      None):
            with self.subTest(seen_count=value):
                self.assert_corrupt(
                    lambda reg, entry, v=value:
                    entry.__setitem__("seen_count", v))

    def test_timestamp_corruption(self):
        for field in ("first_seen", "last_seen"):
            for value in ("x", float("nan"), float("inf"), -1,
                          True, None, [NOW]):
                with self.subTest(field=field, value=value):
                    self.assert_corrupt(
                        lambda reg, entry, f=field, v=value:
                        entry.__setitem__(f, v))

    def test_resolved_at_corruption(self):
        for value in ("yesterday", float("nan"), float("inf"),
                      -999999999, True, [NOW]):
            with self.subTest(resolved_at=value):
                def mutate(reg, entry, v=value):
                    entry["status"] = "resolved"
                    entry["resolved_at"] = v
                self.assert_corrupt(mutate)

    def test_unresolved_with_resolved_at_set(self):
        self.assert_corrupt(
            lambda reg, entry:
            entry.__setitem__("resolved_at", NOW - 5))

    def test_last_flap_at_negative(self):
        def mutate(reg, entry):
            entry["flap_count"] = 1
            entry["last_flap_at"] = -1
        self.assert_corrupt(mutate)


class TestCorruptDiagnosis(RegistryCorruptionCase):
    def test_diagnosis_not_dict(self):
        for value in ("done", ["done"], 42, None):
            with self.subTest(diagnosis=value):
                self.assert_corrupt(
                    lambda reg, entry, v=value:
                    entry.__setitem__("diagnosis", v))

    def test_diagnosis_status_unknown(self):
        for value in ("pendng", "DONE", "", None, 7):
            with self.subTest(status=value):
                self.assert_corrupt(
                    lambda reg, entry, v=value:
                    entry["diagnosis"].__setitem__("status", v))

    def test_pending_or_skipped_with_run_evidence(self):
        for status in ("pending", "skipped"):
            for field, value in (("ran_at", NOW - 5),
                                 ("exit_code", 0),
                                 ("digest", "a" * 64)):
                with self.subTest(status=status, field=field):
                    def mutate(reg, entry, s=status, f=field,
                               v=value):
                        entry["diagnosis"] = {
                            "status": s, "ran_at": None,
                            "exit_code": None, "digest": None}
                        entry["diagnosis"][f] = v
                    self.assert_corrupt(mutate)

    def test_done_without_zero_exit(self):
        for value in (1, None, "0", True):
            with self.subTest(exit_code=value):
                self.assert_corrupt(
                    lambda reg, entry, v=value:
                    entry["diagnosis"].__setitem__("exit_code", v))

    def test_running_with_exit_or_digest(self):
        for field, value in (("exit_code", 0),
                             ("digest", "a" * 64)):
            with self.subTest(field=field):
                def mutate(reg, entry, f=field, v=value):
                    entry["diagnosis"] = {
                        "status": "running", "ran_at": NOW - 5,
                        "exit_code": None, "digest": None}
                    entry["diagnosis"][f] = v
                self.assert_corrupt(mutate)

    def test_diagnosis_field_types(self):
        for field, value in (("ran_at", "x"),
                             ("ran_at", float("nan")),
                             ("ran_at", -1), ("ran_at", True),
                             ("exit_code", 0.0),
                             ("digest", ["a"]), ("digest", 7),
                             ("output_truncated", "yes"),
                             ("error", ["boom"]),
                             ("attempts", 0), ("attempts", -1)):
            with self.subTest(field=field, value=value):
                self.assert_corrupt(
                    lambda reg, entry, f=field, v=value:
                    entry["diagnosis"].__setitem__(f, v))


class TestCorruptTombstoneTimes(RegistryCorruptionCase):
    def test_tombstone_negative_times(self):
        for field in ("pruned_at", "resolved_at", "last_flap_at"):
            with self.subTest(field=field):
                def mutate(reg, entry, f=field):
                    fp = "0" * 16
                    tomb = {"fingerprint": fp, "episode": 1,
                            "flap_count": 0, "last_flap_at": None,
                            "resolved_at": NOW - 10,
                            "pruned_at": NOW - 5}
                    tomb[f] = -1
                    reg["tombstones"] = {fp: tomb}
                self.assert_corrupt(mutate)


if __name__ == "__main__":
    unittest.main()
