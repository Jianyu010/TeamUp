from types import SimpleNamespace

import pytest

from .run_matrix import PROVIDERS, Evidence


@pytest.mark.parametrize(
    "defect", ["missing", "duplicate", "skipped", "xfail", "xpass"]
)
def test_incomplete_evidence_is_rejected(defect):
    evidence = Evidence()
    for provider in PROVIDERS:
        report = SimpleNamespace(
            nodeid=f"test_v1[{provider}-send]",
            when="call",
            passed=True,
            skipped=False,
            failed=False,
        )
        if provider == "native":
            if defect == "missing":
                continue
            if defect == "duplicate":
                evidence.pytest_runtest_logreport(report)
            if defect in ("skipped", "xfail"):
                report.skipped, report.passed = True, False
            if defect in ("xfail", "xpass"):
                report.wasxfail = "synthetic"
        evidence.pytest_runtest_logreport(report)
    assert evidence.invalid or evidence.gaps(("send",))
