"""Scope of the DSH driver blockers reported in binding status (#432)."""

from teamup_client._reachability import DSH_BLOCKER_ACTIONS, dsh_driver_blocker


def test_dsh_binding_without_a_usable_path_reports_driver_unavailable():
    assert dsh_driver_blocker("dsh", False, None) == "driver_unavailable"
    assert dsh_driver_blocker("dsh", False, "/tmp/teamup-wake.state.json") == "driver_unavailable"
    assert DSH_BLOCKER_ACTIONS["driver_unavailable"].startswith("Reconnect the binding")


def test_empty_dsh_state_reports_driver_disabled():
    assert dsh_driver_blocker("dsh", False, "") == "driver_disabled"
    assert "disabled" in DSH_BLOCKER_ACTIONS["driver_disabled"]


def test_other_harnesses_and_attached_drivers_report_nothing():
    assert dsh_driver_blocker("codex", False, None) is None
    assert dsh_driver_blocker("claude-code", False, "") is None
    assert dsh_driver_blocker("dsh", True, None) is None
    assert dsh_driver_blocker("dsh", True, "") is None
