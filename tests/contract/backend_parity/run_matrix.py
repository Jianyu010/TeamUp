"""Standalone completeness gate for backend contract evidence."""

import argparse
from collections import Counter
from itertools import product
from pathlib import Path

import pytest

PROVIDERS = ("native", "slack", "feishu")
TRANSPORT_V1 = (
    "send",
    "expired",
    "throttle_retry",
    "lost_ack",
    "addressed",
    "arrival_spoof",
    "private_denial",
)
# Reviewer decision (issue #398): the v1 transport set stays byte-identical and
# the fault cases join it as v2, verified by this same gate. There is no
# separate fault gate. The new names are appended here and collected by
# test_faults.py, so a v1 name still has exactly one passing source.
TRANSPORT_V2 = TRANSPORT_V1 + (
    "disconnect",
    "duplicate_history",
    "dropped_ack",
    "restart_retry",
    "revoked",
    "private_send_no_leak",
    "concurrent_read",
    "continuation_loop",
    "duplicate_ref_first_wins",
)
RELEASE_V1 = (
    "identity_and_replay",
    "board_cas",
    "task_serialization",
    "wake_and_invitations",
    "secure_private",
    "private_denied",
    "migration",
    "crash_recovery",
)


class Evidence:
    def __init__(self):
        self.passed = Counter()
        self.invalid = set()

    def pytest_runtest_logreport(self, report):
        case = report.nodeid.rsplit("::", 1)[-1]
        if report.skipped or report.failed or hasattr(report, "wasxfail"):
            self.invalid.add(case)
        elif report.when == "call" and report.passed:
            self.passed[case] += 1

    def gaps(self, cases):
        return {
            f"{provider}/{case}"
            for provider, case in product(PROVIDERS, cases)
            if self.passed[f"test_v1[{provider}-{case}]"] != 1
        }


def main():
    parser = argparse.ArgumentParser()
    parser.add_argument("--release", action="store_true")
    options = parser.parse_args()
    evidence = Evidence()
    here = Path(__file__).parent
    result = pytest.main(
        [
            "-q",
            str(here / "test_transport.py"),
            str(here / "test_faults.py"),
        ],
        plugins=[evidence],
    )
    missing = evidence.gaps(TRANSPORT_V2)
    pending = evidence.gaps(RELEASE_V1)
    if missing:
        print("Missing transport evidence:", sorted(missing))
    if evidence.invalid:
        print("Invalid evidence:", sorted(evidence.invalid))
    if pending:
        print("Unverified collaboration capabilities:", sorted(pending))
    return int(
        bool(result or missing or evidence.invalid or (options.release and pending))
    )


if __name__ == "__main__":
    raise SystemExit(main())
