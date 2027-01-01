"""Durable room command outcomes, step 1: the Supervisor's notice across an outage (#1001).

Contract: docs/modules/room-sync.md, "Durable room command outcomes", row "Service returns
after more than five failed reads": the Supervisor rechecks and retries the same notice
without waiting for a reconnect; one delivery; the next answer is accepted. This replaces the
rule of #970 that gave up after five blocked notices, for an outage.

The harness is that of test_worker_notice_recovery: a real isolated Client and Server with a
relay between them, and its ``unsent`` setup, which leaves a notice in the queue with the
Server away.
"""

from __future__ import annotations

import os

import pytest
from test_worker_client_loss import lab as _lab_fixture
from test_worker_client_loss import wait_until
from test_worker_notice_recovery import assert_next_answer, given_up, notices, unsent
from test_worker_notice_recovery import relay as _relay_fixture

lab = _lab_fixture
relay = _relay_fixture
pytestmark = pytest.mark.skipif(os.name != "posix", reason="POSIX worker supervisor")


def test_the_supervisor_retries_the_same_notice_once_the_server_returns(lab, relay):
    with unsent(lab, relay) as (task, key):
        log = lab.root / "after.log"
        wait_until(lambda: log.read_text().count("interrupted_retry") >= 5, 90)  # more than five failed reads
        assert given_up(lab, task) == [], "an outage was counted as a reason to give up"
        relay.up()  # the service returns; nothing drives a reconnect
        wait_until(lambda: notices(lab, task) == [key] or given_up(lab, task), 90)
        assert given_up(lab, task) == [], "the notice was given up after the outage"
        assert notices(lab, task) == [key]
        assert_next_answer(lab, task)
        assert notices(lab, task) == [key]
