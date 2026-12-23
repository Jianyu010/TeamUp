"""Reopen a signed-out desktop listener while the original Client still owns IPC."""

import json
import os
import signal
from contextlib import suppress
from urllib.parse import urlsplit

import httpx
import pytest

from tests.scenarios._desktop_offline import WORKSPACE, grant_header, live, sign_in
from tests.scenarios._room_sync import room_sync_stack
from tests.scenarios._scenario_browser import account_cli
from tests.scenarios._stack import ROOT, allow, clean_env, run_process, wait_for

pytestmark = pytest.mark.macos


@pytest.mark.scenario("NS-28", "Desktop can reopen the sign-in form after account revocation")
def test_revoked_desktop_reopens_existing_pending_listener(ws, workspace_venv):
    with room_sync_stack(ws, workspace_venv, desktop=True) as stack:
        developer = stack.first_reader
        state = ws.path("launcher")

        def launch():
            return run_process(
                [
                    str(workspace_venv / "python"), "-I", str(ROOT / "client/macos/desktop/launch.py"),
                    "--client", str(workspace_venv / "teamup-client"),
                    "--config", str(developer.config_path), "--state-dir", str(state),
                ],
                env=clean_env(), capture_output=True, text=True, timeout=allow(30),
            )

        try:
            first = launch()
            assert first.returncode == 0, first.stderr
            url, socket = first.stdout.splitlines()
            base = urlsplit(url)
            with httpx.Client(
                base_url=f"http://{base.netloc}",
                transport=httpx.HTTPTransport(uds=socket),
                headers={"Authorization": f"Bearer {base.fragment}"},
                timeout=20,
                trust_env=False,
            ) as desktop:
                grant = sign_in(desktop, stack)["offline_grant"]
                live(desktop, grant)
                active = launch()
                assert active.returncode == 0 and active.stdout == first.stdout
                metadata = next(state.glob("*/endpoint.json"))
                before = json.loads(metadata.read_text())
                assert before["socket"] is not None
                account_cli(stack.relay.upstream, "disable", stack.account)
                assert desktop.get(WORKSPACE, headers=grant_header(grant)).status_code == 409
                assert desktop.get("/api/login").json()["state"] == "sign_in_required"

                reopened = launch()
                assert reopened.returncode == 0, reopened.stderr
                assert reopened.stdout == first.stdout
                assert json.loads(metadata.read_text()) == before
                assert developer.socket_path.is_socket()
        finally:
            for pid_file in state.glob("*/client.pid"):
                with suppress(ProcessLookupError):
                    os.kill(int(pid_file.read_text()), signal.SIGTERM)
            wait_for(lambda: not developer.socket_path.exists(), what="desktop Client shutdown")
