import pytest

from scripts.core_accuracy import score


@pytest.mark.parametrize("actual,version,line,detected,correct,false_reports", [
    ("Delayed", "fault-v1", 3, 1, 1, 0),
    ("Delayed", "fault-v1", 2, 1, 0, 0),
    ("Delayed", "another-build", 3, 1, 0, 0),
    ("Offline", "fault-v1", 3, 0, 0, 1),
])
def test_core_accuracy_scores_signature_and_build_location_independently(actual, version, line, detected, correct,
                                                                         false_reports):
    report = {"source_verified": True, "app_version": version,
              "assertions": [{"rule_id": "status", "outcome": "FAIL", "actual": actual}],
              "bug_candidates": [{"rule_id": "status", "reproduction_outcome": "REPRODUCED",
                  "diagnosis": {"source": {"file": "build.json", "line": line, "version": version}}}]}
    result = score(report, {"status": "Delayed"}, "fault-v1", 3)
    assert result["detected_faults"] == detected
    assert result["correct_locations"] == correct and result["incorrect_locations"] == 1 - correct
    assert result["false_reports"] == false_reports
    assert result["verified_workflow"] == bool(detected)


def test_unavailable_evidence_does_not_credit_a_fault_or_verified_workflow():
    report = {"assertions": [{"rule_id": "status", "outcome": "INCONCLUSIVE"}], "bug_candidates": []}
    result = score(report, {"status": "Delayed"}, "fault-v1", 3)
    assert result["conclusive_checks"] == result["detected_faults"] == result["false_reports"] == 0
    assert not result["verified_workflow"]
