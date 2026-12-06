"""T08 step-④ retest runner: offline unit tests for the section-16 gates."""
from __future__ import annotations

import importlib.util
import sys
import unittest
from pathlib import Path

IMPLEMENTATION = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(IMPLEMENTATION))
sys.path.insert(0, str(IMPLEMENTATION / "evaluation"))

_spec = importlib.util.spec_from_file_location(
    "retrieval_v2_retest", IMPLEMENTATION / "evaluation/retrieval_v2_retest.py"
)
retest = importlib.util.module_from_spec(_spec)
_spec.loader.exec_module(retest)


def _row(direction_id, direct, abstracts, tier, saturation=("corpus_insufficient",), lanes=True, gate=True):
    row = {
        "direction_id": direction_id,
        "direct_count": direct,
        "abstract_count": abstracts,
        "readiness_tier": tier,
        "saturation_reason": list(saturation),
        "provider_failure": False,
    }
    if lanes:
        row["coverage_by_lane"] = {"precision": {"direct_papers": direct}}
    if gate:
        row["source_gate_audit"] = {"policy": "soft"}
    return row


class CoverageGateTests(unittest.TestCase):
    def test_all_gates_pass_on_strong_corpora(self):
        rows = [
            _row(f"d{i:02d}", 40, 32, "formal", saturation=()) for i in range(49)
        ] + [_row(f"d{i:02d}", 12, 10, "exploratory") for i in range(49, 61)]
        v0 = {f"d{i:02d}": {"direct_count": 5} for i in range(61)}
        gates = retest.evaluate_coverage_gates(rows, v0)
        self.assertTrue(gates["gates"]["g1_readiness_or_reason_all"])
        self.assertTrue(gates["gates"]["g2_direct_median_ge_30"])
        self.assertTrue(gates["gates"]["g3_degraded_plus_ge_80pct_or_saturated"])
        self.assertTrue(gates["gates"]["g5_source_free_increment_for_under20"])
        self.assertTrue(gates["gates"]["g6_lane_and_gate_audit_all"])
        self.assertTrue(gates["all_coverage_gates_passed"])

    def test_evidence_coverage_gate_fails_when_abstracts_thin(self):
        rows = [_row(f"d{i:02d}", 40, 20, "formal", saturation=()) for i in range(61)]
        gates = retest.evaluate_coverage_gates(rows, {})
        self.assertFalse(gates["gates"]["g4_evidence_coverage_median_ge_70pct"])
        self.assertFalse(gates["all_coverage_gates_passed"])

    def test_true_saturation_counts_toward_gate3(self):
        rows = [
            _row(f"d{i:02d}", 40, 32, "formal", saturation=()) for i in range(44)
        ] + [_row(f"d{i:02d}", 4, 2, "insufficient") for i in range(44, 61)]
        gates = retest.evaluate_coverage_gates(rows, {})
        self.assertEqual(44, gates["degraded_plus"])
        self.assertEqual(17, len(gates["true_saturated_directions"]))
        # 44 + 17 honest-saturated = 61 >= 80%.
        self.assertTrue(gates["gates"]["g3_degraded_plus_ge_80pct_or_saturated"])

    def test_provider_failure_does_not_count_as_saturation(self):
        rows = [
            _row(f"d{i:02d}", 40, 32, "formal", saturation=()) for i in range(44)
        ] + [_row(f"d{i:02d}", 4, 2, "insufficient", saturation=("provider_degraded",)) for i in range(44, 61)]
        for row in rows[44:]:
            row["provider_failure"] = True
        gates = retest.evaluate_coverage_gates(rows, {})
        self.assertEqual([], gates["true_saturated_directions"])
        self.assertFalse(gates["gates"]["g3_degraded_plus_ge_80pct_or_saturated"])

    def test_under20_increment_logic(self):
        rows = [_row("kept", 40, 32, "formal", saturation=()), _row("still_low", 3, 2, "insufficient")]
        v0 = {"kept": {"direct_count": 5}, "still_low": {"direct_count": 3}, "not_rerun": {"direct_count": 1}}
        gates = retest.evaluate_coverage_gates(rows, v0)
        # kept: 5->40 increment; still_low: 3->3 flat (no measurable gain);
        # not_rerun never produced a retest row.
        self.assertEqual(["not_rerun", "still_low"], gates["v0_under20_without_increment"])
        self.assertFalse(gates["gates"]["g5_source_free_increment_for_under20"])


class PayloadShapeTests(unittest.TestCase):
    def test_request_payload_has_no_policy_version(self):
        """The retest must exercise the FLAG DEFAULT, not an explicit variant."""
        captured: dict = {}

        def fake_request_json(url, payload=None, timeout=240):
            captured.update(payload or {})
            return {"status_code": "INTERNAL_ERROR"}

        original = retest.request_json
        retest.request_json = fake_request_json
        try:
            result = retest.run_direction(
                "http://127.0.0.1:1", {"direction_id": "d1", "labels": {"en": "x", "zh": "y"}}, timeout=5
            )
        finally:
            retest.request_json = original
        self.assertNotIn("retrieval_policy_version", captured)
        self.assertIn("selected_direction_id", captured)
        self.assertIs(False, captured.get("run_synthesis"))
        # The request went out and came back; the trace records the outcome.
        self.assertIn(result["status"], {"ok", "api_failed", "runner_failed"})


if __name__ == "__main__":
    unittest.main()
