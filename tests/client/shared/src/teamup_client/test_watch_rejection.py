"""When the inbox watcher asks again about a credential that the Server rejects (#918)."""

import asyncio
from contextlib import asynccontextmanager
from types import SimpleNamespace
from uuid import uuid4

import pytest
from teamup_client import _coordinator
from teamup_client._config import Install
from teamup_client._notices import open_store
from teamup_client.ipc import ClientError
from teamup_client.main import build_coordinator

MEMBER = str(uuid4())
INSTALL = Install("installer", "codex-mac", auto_approve=True)
SESSION = str(uuid4())
IDENTITY = (INSTALL.harness_instance_id, SESSION)
PROFILE = {"name": "Lead", "description": "Leads."}


class Server:
    """One member. ``active`` is the credential that holds it."""

    def __init__(self):
        self.active, self.epoch, self.displaced = None, 0, {}
        self.reading, self.refuse_inbox = asyncio.Event(), False

    def bind(self, token):
        self.epoch += 1
        self.active = token
        return {
            "member_id": MEMBER, "owner_id": "owner", "binding_epoch": self.epoch,
            "wake_connected": True, "displaced": False,
        }

    def take_over(self, *, receipt=True):
        """Another machine takes the member with force."""
        if receipt:
            self.displaced[self.active] = {
                "kind": "displaced", "member_id": MEMBER, "binding_epoch": self.epoch + 1,
                "displaced_by_harness": "other", "displaced_by_session_key": "successor",
            }
        self.bind("other-credential")

    async def request(self, method, path, token=None, *, query=None, body=None, **kwargs):
        if path == "/auth/capabilities":
            return {"admin": False, "owner_id": "owner"}
        if path == "/account/members":
            return {"members": []}
        if (method, path) in {("POST", "/members"), ("POST", f"/members/{MEMBER}/bind")}:
            return self.bind(body["member_token"])
        if path == "/members/me/displacement" and token in self.displaced:
            return self.displaced[token]
        if token != self.active:
            raise ClientError("not_registered", path)
        if path == "/members/me":
            return {
                "member_id": MEMBER, "owner_id": "owner", "role_description": "Leads.",
                "binding_epoch": self.epoch, "binding_pinned": True, "wake_connected": True,
            }
        if path == "/inbox":
            if self.refuse_inbox:
                raise ClientError("not_registered", path)
            self.reading.set()
            return {"events": []}
        raise ClientError("not_found", path)

    @asynccontextmanager
    async def events(self, token):
        async def silence():
            await asyncio.Future()
            yield

        yield silence()


@pytest.fixture
def watching(tmp_path, monkeypatch):
    """Run a scenario beside the real watcher, whose waits end only when it is told to."""

    def run(scenario):
        async def main():
            real, waits, turns = asyncio.timeout, [], asyncio.Queue()
            # Only what this test tells the watcher ends a wait. No clock takes part.
            monkeypatch.setattr(_coordinator, "uniform", lambda low, high: high)

            @asynccontextmanager
            async def timeout(seconds):
                frame = asyncio.current_task().get_coro()
                if getattr(frame, "__name__", "") != "_watch":
                    async with real(seconds):
                        yield
                    return
                waits.append(seconds)
                async with real(None) as limit:
                    async def elapse():
                        await turns.get()
                        limit.reschedule(0)

                    elapsing = asyncio.create_task(elapse())
                    try:
                        yield
                    finally:
                        elapsing.cancel()

            async def shown(*_args, **_options):
                return True

            server = Server()
            with open_store(tmp_path / "teamup.sock") as store:
                coordinator = build_coordinator(SimpleNamespace(
                    server_url="http://127.0.0.1:8000", server_socket=None,
                    account_token="account", enrollment_key=None, bindings=(), installs=(INSTALL,),
                ), server, store, None, SimpleNamespace(show=shown), {"codex": object()})
                monkeypatch.setattr(asyncio, "timeout", timeout)
                async with coordinator.watching_inboxes():
                    session = await coordinator.bindings.resolve(
                        IDENTITY, INSTALL, {"kind": "codex", "id": SESSION}
                    )
                    await until(lambda: waits == [5])  # It has no member yet.
                    await scenario(SimpleNamespace(
                        server=server, session=session, waits=waits, store=store,
                        bindings=coordinator.bindings, elapse=lambda: turns.put_nowait(None),
                    ))

        async def limited():
            async with asyncio.timeout(60):  # Against a hang. It decides nothing.
                await main()

        asyncio.run(limited())

    return run


async def until(condition, turns=5_000):
    """Counted in turns of the event loop, not in seconds: nothing here waits for a clock."""
    for _ in range(turns):
        if condition():
            return
        await asyncio.sleep(0)
    raise AssertionError("it did not happen")


async def not_retired(_session):
    return False


async def join(at, how):
    if how == "connects":
        await at.bindings.connect_binding(at.session, MEMBER, not_retired)
    else:
        await at.bindings.register(at.session, PROFILE)
    await at.server.reading.wait()
    assert at.waits == [5]


@pytest.mark.parametrize("noticed_by", ["inbox", "heartbeat"])
@pytest.mark.parametrize("how", ["connects", "registers"])
def test_a_displaced_session_learns_it_without_the_delay(watching, how, noticed_by):
    async def scenario(at):
        told = []
        at.bindings.subscribe_transitions(told.append)
        await join(at, how)
        credential = at.session.binding.member_token
        at.server.take_over()
        if noticed_by == "inbox":
            at.session.inbox_changed.set()
        else:  # What a refused heartbeat does.
            at.bindings.suspend_binding(at.session, retryable=False)
        await until(lambda: at.session.displaced_info is not None)
        assert at.waits == [5]
        # The other holder keeps the member, and the store says who took it.
        assert at.server.active == "other-credential"
        saved = at.store.session_member_binding(at.bindings.state_profile, IDENTITY)
        assert (saved["state"], saved["member_token"]) == ("displaced", credential)
        await until(lambda: not at.session.workers)
        # Now that it was told, an explicit connection takes the role back.
        at.server.active = None
        await at.bindings.connect_binding(at.session, MEMBER, not_retired)
        assert at.session.displaced_info is None and at.session.member_id == MEMBER
        assert at.session.binding.member_token != credential
        assert [t.kind for t in told].count("displaced") == 1

    watching(scenario)


@pytest.mark.parametrize("by", ["every_request", "the_inbox"])
def test_a_credential_that_stays_rejected_still_backs_off(watching, by):
    async def scenario(at):
        await join(at, "connects")
        if by == "every_request":
            at.server.take_over(receipt=False)
        else:
            at.server.refuse_inbox = True
        at.session.inbox_changed.set()
        for count in range(2, 7):
            await until(lambda: len(at.waits) == count)  # noqa: B023
            at.elapse()
        await until(lambda: len(at.waits) == 7)
        assert at.waits[1:] == [5, 10, 20, 40, 60, 60]
        assert at.session.displaced_info is None

    watching(scenario)


def test_a_displaced_session_is_told_before_it_can_take_the_role_back(watching):
    async def scenario(at):
        await join(at, "connects")
        at.server.take_over()  # Nothing has reached the watcher yet.
        with pytest.raises(ClientError) as told:
            await at.bindings.connect_binding(at.session, MEMBER, not_retired)
        assert told.value.code == "binding_displaced"
        assert at.server.active == "other-credential"
        assert at.session.displaced_info is not None

    watching(scenario)
