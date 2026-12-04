"""Construct the installed Client's harness adapters."""

import json
from functools import partial

from teamup_client.wake_driver import WakeDriver

from .antigravity import sidecar_driver
from .claude_code import submit_claude_code
from .codex import CodexDriver, default_codex_queue_tracking
from .dsh import _dsh_endpoint, submit_dsh
from .kimi import _kimi_endpoint, submit_kimi


def drivers(
    codex_command,
    kimi_state="",
    antigravity_command=(),
    dsh_state="",
    *,
    codex_queue_tracking=None,
    codex_homes=(),
):
    """Driver per endpoint kind: submit(address, token, text) -> True/False/None."""
    available: dict[str, WakeDriver] = {"claude-code": submit_claude_code}
    if codex_command:
        track = default_codex_queue_tracking(codex_command, codex_queue_tracking)
        available["codex"] = CodexDriver(codex_command, queue_tracking=track, homes=codex_homes)
    if kimi_state:
        try:
            _kimi_endpoint(kimi_state)
        except (OSError, ValueError, KeyError, TypeError, json.JSONDecodeError):
            pass
        else:
            available["kimi"] = partial(submit_kimi, kimi_state)
    if antigravity := sidecar_driver(antigravity_command):
        available["antigravity"] = antigravity
    if dsh_state:
        try:
            _dsh_endpoint(dsh_state)
        except (OSError, ValueError, KeyError, TypeError, json.JSONDecodeError):
            pass
        else:
            available["dsh"] = partial(submit_dsh, dsh_state)
    return available
