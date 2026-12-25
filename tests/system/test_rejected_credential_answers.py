"""What the real Server answers for a rejected session's credentials (#657).

The unit tests of the release worker run against a fake Server. These run the
same worker, through the Client's real upstream, against a real Server process,
and pin that the fake answers each credential as the real Server does.
"""

import asyncio
from contextlib import closing
from secrets import token_urlsafe
from types import SimpleNamespace
from uuid import uuid4

import httpx
from teamup_client import _bindings
from teamup_client._notices import open_store
from teamup_client._upstream import Upstream
from teamup_client.ipc import ClientError

from tests.client.shared.src.teamup_client import test_rejection_release as unit
from tests.scenarios._scenario_browser import account_cli
from tests.scenarios._stack import Api, Server, new_secret

HARNESS = unit.INSTALL.harness_instance_id
READ = ("GET", "/members/me")


class Deployment:
    def __init__(self, ws, name):
        self.server = Server(ws, {})
        self.name, password = name, new_secret()
        account_cli(self.server, "create", name, password=password)
        self.server.start()
        self.api = Api(self.server.url, trust_env=False)
        self.account = self.api.call(
            "POST", "/v1/auth/login", json={"username": name, "password": password}
        )["access_token"]

    def enroll(self, session):
        """A member bound to a fresh credential, as a session's registration makes it."""
        credential = token_urlsafe(32)
        member = self.api.call(
            "POST", "/v1/members", self.account,
            json={
                "harness_instance_id": HARNESS, "session_key": session, "name": "Role",
                "description": "Holds a binding.", "member_token": credential,
            },
        )
        return credential, member["member_id"]

    def epoch(self, member_id):
        members = self.api.call("GET", "/v1/account/members", self.account)["members"]
        return next(m for m in members if m["member_id"] == member_id)["binding_epoch"]

    def owner_release(self, member_id):
        return self.api.call(
            "POST", f"/v1/account/members/{member_id}/release", self.account,
            json={"binding_epoch": self.epoch(member_id), "owner_override": False},
        )

    def bound(self, member_id):
        members = self.api.call("GET", "/v1/account/members", self.account)["members"]
        return next(m for m in members if m["member_id"] == member_id)["bound"]

    def raw(self, credential):
        response = self.api.raw("GET", "/v1/members/me", credential)
        code = None if response.status_code == 200 else response.json()["error"]["code"]
        return response.status_code, code


async def client_code(request, credential):
    """The code the Client's release worker sees for a credential's read."""
    try:
        await request("GET", "/members/me", credential, query={"include_binding": "true"})
    except ClientError as error:
        return error.code
    return None


def run(scenario, deployment):
    async def body():
        async with httpx.AsyncClient(base_url=deployment.server.url, trust_env=False) as http:
            await scenario(Upstream([http], None))

    with closing(deployment.api):
        asyncio.run(asyncio.wait_for(body(), 120))


def test_the_fake_server_answers_a_credential_as_the_real_server_does(ws):
    deployment = Deployment(ws, "answers657")

    async def scenario(upstream):
        by_owner, member = deployment.enroll("owner-released")
        deployment.owner_release(member)
        by_member, _ = deployment.enroll("member-released")
        deployment.api.call(
            "POST", "/v1/members/me/release", deployment.account, json={"member_token": by_member}
        )
        bound, _ = deployment.enroll("bound")
        cases = {
            "released by the owner route": by_owner,
            "released by the member route": by_member,
            "an enrollment credential that never reached the Server": token_urlsafe(32),
            "a bind candidate that never reached the Server": token_urlsafe(32),
        }
        fake = unit.ReleaseServer()
        fake.bound[bound] = unit.MEMBER
        # The Server refuses each with 401 unauthorized. The Client's upstream
        # reports a refused member credential as not_registered, and so does the fake.
        for case, credential in cases.items():
            assert deployment.raw(credential) == (401, "unauthorized"), case
            assert await client_code(upstream.request, credential) == "not_registered", case
            assert await client_code(fake.request, credential) == "not_registered", case
        assert deployment.raw(bound) == (200, None)
        assert await client_code(upstream.request, bound) is None
        assert await client_code(fake.request, bound) is None

        # A disabled account: its members' credentials are refused in the same way,
        # which is why a refusal alone settles nothing, and its own token is refused.
        account_cli(deployment.server, "disable", deployment.name)
        fake.account_enabled = False
        assert deployment.raw(bound) == (401, "unauthorized")
        assert await client_code(upstream.request, bound) == "not_registered"
        assert await client_code(fake.request, bound) == "not_registered"
        for request, account in (
            (upstream.request, deployment.account), (fake.request, unit.ACCOUNT)
        ):
            try:
                await request(
                    "GET", "/auth/capabilities", account,
                    query={"include_owner": "true"}, member_auth=False,
                )
            except ClientError as refused:
                assert refused.code == "unauthorized"
            else:
                raise AssertionError("a disabled account's token was accepted")

    run(scenario, deployment)


def test_a_credential_the_server_already_released_settles_after_the_quiet_period(
    ws, tmp_path, monkeypatch
):
    deployment = Deployment(ws, "spent657")
    clock = SimpleNamespace(now=100.0)
    monkeypatch.setattr(_bindings, "monotonic", lambda: clock.now)
    quiet = _bindings.REJECTED_RELEASE_QUIET_SECONDS

    async def scenario(upstream):
        with open_store(tmp_path / "client.sock") as store:
            manager, _ = unit.manager_for(store, upstream, account=deployment.account)
            # (a) A saved credential is released while a bind candidate beside it is
            # refused; later passes ask the Server about the spent credential again.
            beside = (HARNESS, "released-beside-a-candidate")
            saved, member = deployment.enroll(beside[1])
            store.add_session(*beside, saved, "approved")
            store.save_session_member_binding(
                unit.SERVER, beside, member_id=member, member_token=saved, scope="scope-a",
                binding_epoch=deployment.epoch(member),
            )
            store.start_bind(unit.SERVER, beside, str(uuid4()), token_urlsafe(32))
            # (b) The Server released the binding, and the Client never recorded it.
            unrecorded = (HARNESS, "released-but-not-recorded")
            credential, other = deployment.enroll(unrecorded[1])
            store.add_session(*unrecorded, credential, "approved")
            for identity in (beside, unrecorded):
                assert manager.decide_session(identity, "rejected")["server_release"] == "pending"
            deployment.owner_release(other)

            assert await manager.release_rejected(beside) == "pending"
            assert not deployment.bound(member)
            assert store.session_member_binding(unit.SERVER, beside)["state"] == "unbound"
            assert await manager.release_rejected(unrecorded) == "pending"
            assert unit.owing(store) == [beside, unrecorded]
            clock.now += quiet - 1
            for identity in (beside, unrecorded):
                assert await manager.release_rejected(identity) == "pending"
            clock.now += 1
            # Every credential refused across the quiet period, the account accepted.
            for identity in (beside, unrecorded):
                assert await manager.release_rejected(identity) == "none"
            assert unit.owing(store) == []
            assert not deployment.bound(member) and not deployment.bound(other)

            # A disabled account's refusals settle nothing, however long they last.
            held = (HARNESS, "held-by-a-disabled-account")
            credential, _ = deployment.enroll(held[1])
            store.add_session(*held, credential, "approved")
            manager.decide_session(held, "rejected")
            account_cli(deployment.server, "disable", deployment.name)
            for _ in range(3):
                assert await manager.release_rejected(held) == "pending"
                clock.now += quiet + 10
            assert unit.owing(store) == [held]

    run(scenario, deployment)
