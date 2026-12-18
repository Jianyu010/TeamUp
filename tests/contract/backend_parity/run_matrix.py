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
    result = pytest.main(
        ["-q", str(Path(__file__).with_name("test_transport.py"))],
        plugins=[evidence],
    )
    missing = evidence.gaps(TRANSPORT_V1)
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
