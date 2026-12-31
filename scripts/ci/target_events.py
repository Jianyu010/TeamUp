"""One definition of a changed target branch for every part of the merge gate.

GitHub records a retarget by hand as ``base_ref_changed`` and an automatic one, for example
when the base branch is deleted, as ``automatic_base_ref_changed``. Either changes what a
``ready`` label or a scope decision vouched for, so every place asks the same question here
(#1020, F10).
"""

TARGET_CHANGE_EVENTS = frozenset({"base_ref_changed", "automatic_base_ref_changed"})


def changes_target(event: dict) -> bool:
    """Whether one issue event changes the pull request's target branch."""
    return event.get("event") in TARGET_CHANGE_EVENTS
