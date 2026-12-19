"""Scope of the DSH driver blockers reported in binding status (#432)."""

from teamup_client._reachability import DSH_BLOCKER_ACTIONS, dsh_driver_blocker


def test_dsh_binding_without_a_usable_path_reports_driver_unavailable():
    assert dsh_driver_blocker("dsh", False, None) == "driver_unavailable"
    assert dsh_driver_blocker("dsh", False, "/tmp/teamup-wake.state.json") == "driver_unavailable"
    assert DSH_BLOCKER_ACTIONS["driver_unavailable"] == (
        "Reconnect the binding, then restart the Client."
    )


def test_a_pinned_path_alone_does_not_clear_the_blocker_until_the_driver_attaches():
    # A reconnect writes the pin, but the Driver is still built at start.
    assert dsh_driver_blocker("dsh", False, "/tmp/pinned.json") == "driver_unavailable"
    assert dsh_driver_blocker("dsh", True, "/tmp/pinned.json") is None


def test_empty_dsh_state_reports_driver_disabled():
    assert dsh_driver_blocker("dsh", False, "") == "driver_disabled"
    assert DSH_BLOCKER_ACTIONS["driver_disabled"] == (
        "Set a state path in dsh_state, then restart the Client."
    )


def test_other_harnesses_and_attached_drivers_report_nothing():
    assert dsh_driver_blocker("codex", False, None) is None
    assert dsh_driver_blocker("claude-code", False, "") is None
    assert dsh_driver_blocker("dsh", True, None) is None
    assert dsh_driver_blocker("dsh", True, "") is None
