"""M86 slice 1 tests: observation corruption fail-loud (#538).

Present-but-malformed state-deciding fields used to be silently
dropped or coerced by guardian_observe, so corrupt observations read
``ok`` and admission allowed new work: string/NaN/bool/negative
resource metrics, NaN/inf timestamps (fresh forever), string or
fractional provider http_status, NaN quota, string quota_supported,
string reachable, numeric lane status, coerced/padded subject ids,
and thresholds that silently defaulted (string warn pct, typo'd
keys, warn >= crit, negative stale window). Missing fields still
read ``unknown``; placeholders are preserved; a well-formed provider
5xx reads ``down``, never ``ok``.
"""

import json
import math
import os
import subprocess
import sys
import tempfile
import unittest

sys.path.insert(0, os.path.join(os.path.dirname(__file__), "..", "bin"))

import guardian_observe as go  # noqa: E402

NOW = 1_730_000_000.0
BIN = os.path.join(os.path.dirname(__file__), "..", "bin")


def state(obs, thresholds=None):
    snap = go.evaluate([obs], now=NOW, thresholds=thresholds)
    return snap["subjects"][0]["state"] if snap["subjects"] else None


def resource(**kw):
    return dict(kind="resource", id="host-a", ts=NOW, **kw)


def provider(**kw):
    return dict(kind="provider", id="prov-x", ts=NOW, **kw)


class ControlsUnchangedTest(unittest.TestCase):
    def test_valid_states(self):
        self.assertEqual(state(resource(cpu_pct=40)), "ok")
        self.assertEqual(state(resource(cpu_pct=99)), "down")
        self.assertEqual(state(resource(cpu_pct=90)), "degraded")
        self.assertEqual(state(provider(quota_remaining=10)), "ok")
        self.assertEqual(state(provider(http_status=200,
                                        quota_remaining=10)), "ok")
        self.assertEqual(state(provider(http_status=429,
                                        quota_remaining=50)), "degraded")
        self.assertEqual(state({"kind": "lane", "id": "lane-1",
                                "ts": NOW, "status": "running"}), "ok")
        self.assertEqual(state({"kind": "reachability", "id": "host-a",
                                "ts": NOW, "reachable": True}), "ok")

    def test_missing_fields_still_unknown(self):
        self.assertEqual(state({"kind": "lane", "id": "lane-1",
                                "placeholder": True,
                                "source": "guardian-inventory"}),
                         "unknown")
        self.assertEqual(state(resource()), "unknown")
        self.assertEqual(state(provider()), "unknown")
        self.assertEqual(state({"kind": "reachability", "id": "host-a",
                                "ts": NOW}), "unknown")
        self.assertEqual(state({"kind": "lane", "id": "lane-1",
                                "ts": NOW}), "unknown")
        self.assertEqual(state(provider(quota_supported=False)),
                         "unknown")

    def test_iso_and_numeric_string_timestamps(self):
        self.assertEqual(state({"kind": "lane", "id": "lane-1",
                                "ts": "2024-10-27T03:33:20Z",
                                "status": "running"}), "ok")
        self.assertEqual(state({"kind": "lane", "id": "lane-1",
                                "ts": str(NOW), "status": "running"}),
                         "ok")

    def test_provider_5xx_is_down_not_ok(self):
        # A real 503 is a signal, not corruption: down, never ok,
        # and it does not raise.
        self.assertEqual(state(provider(http_status=503,
                                        quota_remaining=50)), "down")
        self.assertEqual(state(provider(http_status=500,
                                        quota_remaining=50)), "down")
        self.assertEqual(state(provider(http_status=401,
                                        quota_remaining=50)), "degraded")

    def test_valid_thresholds_honoured(self):
        self.assertEqual(state(resource(cpu_pct=60),
                               {"resource_warn_pct": 50}), "degraded")
        snap = go.evaluate([resource(cpu_pct=10)], now=NOW,
                           thresholds={"stale_after_seconds": 60})
        self.assertEqual(snap["thresholds"]["stale_after_seconds"], 60)


class CorruptObservationTest(unittest.TestCase):
    def assertCorrupt(self, obs, thresholds=None):
        with self.assertRaises(go.ObservationError):
            go.evaluate([obs], now=NOW, thresholds=thresholds)

    def test_resource_metrics(self):
        for bad in ("99", math.nan, math.inf, True, -50, None, [99]):
            self.assertCorrupt(resource(cpu_pct=bad, mem_pct=10))
        self.assertCorrupt(resource(mem_pct=None, cpu_pct=10))

    def test_timestamp(self):
        for bad in (math.nan, math.inf, -math.inf, True, None,
                    "not-a-time", "nan", "inf", {}, []):
            self.assertCorrupt({"kind": "resource", "id": "host-a",
                                "ts": bad, "cpu_pct": 10})

    def test_corruption_not_hidden_by_missing_ts(self):
        self.assertCorrupt({"kind": "resource", "id": "host-a",
                            "cpu_pct": "99"})

    def test_provider_fields(self):
        self.assertCorrupt(provider(http_status="429",
                                    quota_remaining=50))
        self.assertCorrupt(provider(http_status=429.5,
                                    quota_remaining=50))
        self.assertCorrupt(provider(http_status=99,
                                    quota_remaining=50))
        self.assertCorrupt(provider(http_status=True,
                                    quota_remaining=50))
        self.assertCorrupt(provider(quota_remaining=math.nan))
        self.assertCorrupt(provider(quota_remaining="50"))
        self.assertCorrupt(provider(quota_supported="false",
                                    quota_remaining=50))
        self.assertCorrupt(provider(quota_supported=0,
                                    quota_remaining=50))

    def test_reachable_and_lane_status(self):
        self.assertCorrupt({"kind": "reachability", "id": "host-a",
                            "ts": NOW, "reachable": "false"})
        self.assertCorrupt({"kind": "reachability", "id": "host-a",
                            "ts": NOW, "reachable": 1})
        self.assertCorrupt({"kind": "lane", "id": "lane-1", "ts": NOW,
                            "status": 123})
        self.assertCorrupt({"kind": "lane", "id": "lane-1", "ts": NOW,
                            "status": " running "})
        self.assertCorrupt({"kind": "lane", "id": "lane-1", "ts": NOW,
                            "status": None})

    def test_subject_id(self):
        for bad in (123, " lane-1 ", "", None, "lane:1", "lane 1",
                    "x" * (go.MAX_ID_LEN + 1)):
            self.assertCorrupt({"kind": "lane", "id": bad, "ts": NOW,
                                "status": "running"})

    def test_placeholder_marker(self):
        self.assertCorrupt({"kind": "lane", "id": "lane-1",
                            "placeholder": "true"})

    def test_thresholds(self):
        obs = resource(cpu_pct=60)
        for bad in ({"resource_warn_pct": "50"},
                    {"resource_warn_pct": math.nan},
                    {"resource_warn_pct": True},
                    {"resource_warn_pct": 97, "resource_crit_pct": 95},
                    {"resource_warn_pct": 95},
                    {"warn_pct": 50},
                    {"stale_after_seconds": -1},
                    {"stale_after_seconds": 0},
                    {"resource_crit_pct": None},
                    "not-a-dict", [("resource_warn_pct", 50)]):
            self.assertCorrupt(obs, bad)

    def test_now_and_container_and_drains(self):
        with self.assertRaises(go.ObservationError):
            go.evaluate([], now=math.nan)
        with self.assertRaises(go.ObservationError):
            go.evaluate("not-a-list", now=NOW)
        with self.assertRaises(go.ObservationError):
            go.evaluate([resource(cpu_pct=10)], now=NOW,
                        drains=["lane-1"])
        with self.assertRaises(go.ObservationError):
            go.evaluate([resource(cpu_pct=10)], now=NOW,
                        drains="resource:host-a")
        snap = go.evaluate([resource(cpu_pct=10)], now=NOW,
                           drains=["resource:host-a"])
        self.assertEqual(snap["subjects"][0]["state"], "drained")


class CliFailLoudTest(unittest.TestCase):
    def run_observe(self, tmp, payload, extra=()):
        input_path = os.path.join(tmp, "obs.json")
        snap_path = os.path.join(tmp, "snapshot.json")
        with open(input_path, "w", encoding="utf-8") as handle:
            json.dump(payload, handle)
        proc = subprocess.run(
            [sys.executable, os.path.join(BIN, "guardian_observe.py"),
             "observe", "--input", input_path, "--snapshot", snap_path,
             "--now", str(NOW)] + list(extra),
            capture_output=True, text=True)
        return proc, snap_path

    def test_corrupt_observation_exit_2_no_snapshot(self):
        with tempfile.TemporaryDirectory() as tmp:
            proc, snap_path = self.run_observe(
                tmp, [resource(cpu_pct="99", mem_pct=10)])
            self.assertEqual(proc.returncode, 2, proc.stderr)
            self.assertFalse(os.path.exists(snap_path))

    def test_corrupt_leaves_existing_snapshot_untouched(self):
        with tempfile.TemporaryDirectory() as tmp:
            proc, snap_path = self.run_observe(
                tmp, [resource(cpu_pct=10)])
            self.assertEqual(proc.returncode, 0, proc.stderr)
            with open(snap_path, "rb") as handle:
                before = handle.read()
            proc, _ = self.run_observe(
                tmp, {"observations": [provider(quota_remaining=None)]})
            self.assertEqual(proc.returncode, 2, proc.stderr)
            with open(snap_path, "rb") as handle:
                self.assertEqual(handle.read(), before)

    def test_typo_payload_key_exit_2(self):
        with tempfile.TemporaryDirectory() as tmp:
            proc, snap_path = self.run_observe(
                tmp, {"observationz": [resource(cpu_pct=10)]})
            self.assertEqual(proc.returncode, 2, proc.stderr)
            self.assertFalse(os.path.exists(snap_path))

    def test_zero_threshold_cli_exit_2(self):
        with tempfile.TemporaryDirectory() as tmp:
            proc, snap_path = self.run_observe(
                tmp, [resource(cpu_pct=10)], extra=("--warn-pct", "0"))
            self.assertEqual(proc.returncode, 2, proc.stderr)
            self.assertFalse(os.path.exists(snap_path))

    def test_valid_cli_still_writes_snapshot(self):
        with tempfile.TemporaryDirectory() as tmp:
            proc, snap_path = self.run_observe(
                tmp, {"observations": [resource(cpu_pct=10)]})
            self.assertEqual(proc.returncode, 0, proc.stderr)
            with open(snap_path, encoding="utf-8") as handle:
                self.assertEqual(json.load(handle)["overall"], "ok")


if __name__ == "__main__":
    unittest.main()
