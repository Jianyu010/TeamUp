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
# The ordering and replay cases of the history checkpoint contract (issue #415,
# task #30). They are collected by test_ordering.py and by the preserved strict
# regression test_reordered_history.py, which joins the gate with this fix.
#
# The ordering evidence exists for the external adapters only: this contract adds
# no native ordering evidence kind, so the native variant stays with the native
# owners (#417). The cases that need declared evidence run on Slack alone,
# because Feishu declares `order none` and the late-row, head-regression and
# window rules do not apply to it.
ORDERING_PROVIDERS = ("slack", "feishu")
ORDERING_SLACK_ONLY = (
    "history_gap_behind_boundary",
    "head_regression",
    "slack_ts_last_digit",
    "tie_tiebreak",
    "window_edge",
    "slack_inclusive_boundary",
)
ORDERING_V1 = (
    "late_row",
    "history_gap_behind_boundary",
    "head_regression",
    "burst_finds_head",
    "missing_timestamp",
    "slack_ts_last_digit",
    "tie_tiebreak",
    "duplicate_reference",
    "edited_row",
    "window_edge",
    "rebaseline",
    "rebaseline_skip",
    "refusal_restart",
    "concurrent_read_retry",
    "slack_inclusive_boundary",
    "reordered_history",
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

    def gaps(self, cases, providers=PROVIDERS):
        return {
            f"{provider}/{case}"
            for provider, case in product(providers, cases)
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
            # The ordering gate: the new ordering cases and the preserved strict
            # regression that joins the gate with this fix.
            str(here / "test_ordering.py"),
            str(here / "test_reordered_history.py"),
        ],
        plugins=[evidence],
    )
    missing = evidence.gaps(TRANSPORT_V2)
    ordering = evidence.gaps(
        tuple(case for case in ORDERING_V1 if case not in ORDERING_SLACK_ONLY),
        ORDERING_PROVIDERS,
    ) | evidence.gaps(ORDERING_SLACK_ONLY, ("slack",))
    pending = evidence.gaps(RELEASE_V1)
    if missing:
        print("Missing transport evidence:", sorted(missing))
    if ordering:
        print("Missing ordering evidence:", sorted(ordering))
    if evidence.invalid:
        print("Invalid evidence:", sorted(evidence.invalid))
    if pending:
        print("Unverified collaboration capabilities:", sorted(pending))
    return int(
        bool(
            result
            or missing
            or ordering
            or evidence.invalid
            or (options.release and pending)
        )
    )


if __name__ == "__main__":
    raise SystemExit(main())
