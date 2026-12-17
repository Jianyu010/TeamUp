import asyncio

import httpx
import pytest
from teamup_client._console import serve_console
from teamup_client._console_data import ConsoleReader, ConsoleSession

ACTOR = 'a' * 64
OLD = '93e57f02-b2d7-4145-a968-9f0b60319c71'
NEW = 'a4a4610b-42b2-45d3-9002-c4ee89fe3427'
ROOM = '247629c4-8e54-4d0e-8b25-7a8c43bf85b2'


@pytest.mark.parametrize('write', [False, True])
def test_replacement_after_actor_selection_cannot_dispatch_as_successor(write):
    async def scenario():
        active = [ConsoleSession(ACTOR, 'codex', 'actor', 'old-token', 1, OLD)]
        calls = []
        entered, release = asyncio.Event(), asyncio.Event()

        class Barrier:
            async def __aenter__(self):
                entered.set()
                await release.wait()
            async def __aexit__(self, *args):
                return False

        async def upstream(method, path, token, **kwargs):
            calls.append((method, path, token))
            raise AssertionError('replacement must not be dispatched')

        reader = ConsoleReader(lambda: tuple(active), upstream)
        reader._reads = Barrier()
        async with serve_console(reader) as url:
            origin, credential = url.split('#')
            headers = {'Authorization': f'Bearer {credential}', 'X-TeamUp-Expected-Member': OLD}
            async with httpx.AsyncClient(trust_env=False) as client:
                target = origin + f'api/room-board?session={ACTOR}&room={ROOM}'
                if write:
                    request = asyncio.create_task(client.post(target, headers={**headers, 'Origin': origin.rstrip('/')}, json={'version': 1, 'rules': 'r', 'protocol': 'p'}))
                else:
                    request = asyncio.create_task(client.get(target, headers=headers))
                await asyncio.wait_for(entered.wait(), 5)
                active[0] = ConsoleSession(ACTOR, 'codex', 'actor', 'new-token', 2, NEW)
                release.set()
                result = await request
        assert result.status_code == 409
        assert result.json()['state'] == 'member_identity_changed'
        assert calls == []

    asyncio.run(scenario())


def test_coordinator_rechecks_actor_after_member_verification():
    from types import SimpleNamespace

    from teamup_client._console_data import expected_actor
    from teamup_client._coordinator import Coordinator
    from teamup_client.ipc import ClientError

    async def scenario():
        old = SimpleNamespace(member_id=OLD, revision=1, binding=SimpleNamespace(member_token='old-token'))
        new = SimpleNamespace(member_id=NEW, revision=2, binding=SimpleNamespace(member_token='new-token'))
        selected = [old]
        started, resume = asyncio.Event(), asyncio.Event()
        coordinator = Coordinator.__new__(Coordinator)
        coordinator._room_commands = SimpleNamespace(supports=lambda method: True)
        coordinator.bindings = SimpleNamespace(console_session=lambda identity: selected[0])
        async def verify(session):
            started.set()
            await resume.wait()
        dispatched = []
        async def dispatch(*args):
            dispatched.append(args)
        coordinator._verify_member = verify
        coordinator._dispatch_room_command = dispatch
        scope = expected_actor.set((ACTOR, OLD, 1, 'old-token'))
        try:
            task = asyncio.create_task(coordinator.room_command(ACTOR, 'publish_board', {}))
            await started.wait()
            selected[0] = new
            resume.set()
            with pytest.raises(ClientError) as error:
                await task
            assert error.value.code == 'member_identity_changed'
            assert dispatched == []
        finally:
            expected_actor.reset(scope)
    asyncio.run(scenario())


def test_owner_workspace_reports_generation_changes_on_http_endpoint():
    async def scenario():
        generation = ['first']
        reader = ConsoleReader(lambda: (), lambda *args, **kwargs: None)
        async def workspace(**kwargs):
            return {'sessions': [], 'rooms': [{'id': ROOM, 'memberships': [{'session': ACTOR}]}]}
        async def observe(identity, room):
            assert (identity, room) == (ACTOR, ROOM)
            return generation[0]
        reader.live_workspace = workspace
        reader.room_preview_generation = observe
        async with serve_console(reader) as url:
            origin, credential = url.split('#')
            headers = {'Authorization': f'Bearer {credential}', 'X-TeamUp-Native-Workspace': '1'}
            async with httpx.AsyncClient(trust_env=False) as client:
                first = (await client.get(origin + 'api/workspace', headers=headers)).json()
                same = (await client.get(origin + 'api/workspace', headers=headers)).json()
                generation[0] = 'restored'
                changed = (await client.get(origin + 'api/workspace', headers=headers)).json()
        assert first['room_history_epoch'] == same['room_history_epoch']
        assert first['room_history_epoch'] != changed['room_history_epoch']
    asyncio.run(scenario())


def test_matching_actor_dispatches_and_stale_actor_is_rejected():
    async def scenario():
        active = [ConsoleSession(ACTOR, 'codex', 'actor', 'old-token', 1, OLD)]
        calls = []
        async def upstream(method, path, token, **kwargs):
            calls.append(token)
            return {'version': 1, 'rules': 'r', 'protocol': 'p'}
        reader = ConsoleReader(lambda: tuple(active), upstream)
        async with serve_console(reader) as url:
            origin, credential = url.split('#')
            headers = {'Authorization': f'Bearer {credential}', 'X-TeamUp-Expected-Member': OLD}
            async with httpx.AsyncClient(trust_env=False) as client:
                target = origin + f'api/room-board?session={ACTOR}&room={ROOM}'
                valid = await client.get(target, headers=headers)
                written = await client.post(target, headers={**headers, 'Origin': origin.rstrip('/')},
                                            json={'version': 1, 'rules': 'r', 'protocol': 'p'})
                active[0] = ConsoleSession(ACTOR, 'codex', 'actor', 'new-token', 2, NEW)
                stale = await client.get(target, headers=headers)
        assert valid.status_code == 200
        assert valid.json()['state'] == 'ready'
        assert written.status_code == 200
        assert written.json()['state'] == 'ready'
        assert stale.status_code == 409
        assert stale.json()['state'] == 'member_identity_changed'
        assert calls == ['old-token', 'old-token']
    asyncio.run(scenario())


def test_retired_history_rejects_replacement_during_owner_verification():
    from types import SimpleNamespace

    from teamup_client._console_data import expected_actor
    from teamup_client._session_lifecycle import SessionLifecycle
    from teamup_client.ipc import ClientError

    async def scenario():
        identity = ('codex', 'actor')
        record = {'scope': 'old', 'member_id': OLD, 'owner_id': None}
        binding = SimpleNamespace(retired={identity: record}, console_id=lambda key: ACTOR,
                                  signed_in_console=True)
        lifecycle = SessionLifecycle.__new__(SessionLifecycle)
        lifecycle.bindings = binding
        entered, release = asyncio.Event(), asyncio.Event()
        async def verify(*args):
            entered.set()
            await release.wait()
        lifecycle.authorize_legacy_archive = verify
        scope = expected_actor.set((ACTOR, OLD, None, None))
        try:
            pending = asyncio.create_task(lifecycle.console_retired_history(ACTOR))
            await entered.wait()
            binding.retired[identity] = {'scope': 'new', 'member_id': NEW, 'owner_id': None}
            release.set()
            with pytest.raises(ClientError) as error:
                await pending
            assert error.value.code == 'member_identity_changed'
        finally:
            expected_actor.reset(scope)
    asyncio.run(scenario())


def test_guarded_retirement_dispatches_only_selected_actor():
    from types import SimpleNamespace

    from teamup_client._console_data import expected_actor
    from teamup_client._coordinator import Coordinator
    from teamup_client.ipc import ClientError

    async def scenario():
        identity = ('codex', 'actor')
        actor = SimpleNamespace(member_id=OLD, revision=1, binding=SimpleNamespace(member_token='old-token'))
        coordinator = Coordinator.__new__(Coordinator)
        coordinator._sessions = {identity: actor}
        coordinator.bindings = SimpleNamespace(pending_retirements={}, retired={})
        coordinator._console_id = lambda value: ACTOR
        calls = []
        async def action(*args):
            calls.append(args)
            return {'retired': True}
        coordinator._session_action = action
        scope = expected_actor.set((ACTOR, OLD, 1, 'old-token'))
        try:
            assert (await coordinator.console_session_action(ACTOR, None, None))['retired'] is True
            coordinator._sessions[identity] = SimpleNamespace(
                member_id=NEW, revision=2, binding=SimpleNamespace(member_token='new-token'))
            with pytest.raises(ClientError) as error:
                await coordinator.console_session_action(ACTOR, None, None)
            assert error.value.code == 'member_identity_changed'
            assert len(calls) == 1
        finally:
            expected_actor.reset(scope)
    asyncio.run(scenario())


@pytest.mark.parametrize('denial', ['origin', 'credential'])
def test_rejected_post_delivers_response_with_unread_body(denial):
    async def scenario():
        reader = ConsoleReader(lambda: (), lambda *args, **kwargs: None)
        async with serve_console(reader) as url:
            origin, credential = url.split('#')
            headers = {'Authorization': f'Bearer {credential}', 'Origin': origin.rstrip('/')}
            if denial == 'origin':
                headers.pop('Origin')
            else:
                headers['Authorization'] = 'Bearer invalid'
            async with httpx.AsyncClient(trust_env=False) as client:
                for _ in range(5):
                    response = await client.post(origin + 'api/room-board', headers=headers,
                                                 json={'padding': 'x' * 32768})
                    assert response.status_code == (403 if denial == 'origin' else 401)
    asyncio.run(scenario())


def test_native_workspace_requires_generation_without_changing_legacy_workspace():
    async def scenario():
        reader = ConsoleReader(lambda: (), lambda *args, **kwargs: None)
        async def workspace(**kwargs):
            return {'sessions': [], 'rooms': [{'id': ROOM, 'memberships': [{'session': ACTOR}]}]}
        async def unsupported(*args):
            return None
        reader.live_workspace = workspace
        reader.room_preview_generation = unsupported
        async with serve_console(reader) as url:
            origin, credential = url.split('#')
            auth = {'Authorization': f'Bearer {credential}'}
            async with httpx.AsyncClient(trust_env=False) as client:
                legacy = await client.get(origin + 'api/workspace', headers=auth)
                native = await client.get(origin + 'api/workspace', headers={**auth, 'X-TeamUp-Native-Workspace': '1'})
        assert legacy.json()['rooms'][0]['id'] == ROOM
        assert native.json() == {'state': 'unavailable'}
    asyncio.run(scenario())


def test_retirement_rechecks_actor_after_waiting_for_retirement_lock():
    from types import SimpleNamespace

    from teamup_client._console_data import expected_actor
    from teamup_client._session_lifecycle import SessionLifecycle
    from teamup_client.ipc import ClientError

    async def scenario():
        session = SimpleNamespace(identity=('codex', 'actor'), member_id=OLD, revision=1,
                                  binding=SimpleNamespace(member_token='old-token'), retirement=asyncio.Lock())
        lifecycle = SessionLifecycle.__new__(SessionLifecycle)
        lifecycle.bindings = SimpleNamespace(console_id=lambda identity: ACTOR)
        calls = []
        async def retire_selected(selected):
            calls.append(selected.member_id)
            return {'retired': True}
        lifecycle._retire_session = retire_selected
        await session.retirement.acquire()
        scope = expected_actor.set((ACTOR, OLD, 1, 'old-token'))
        try:
            task = asyncio.create_task(lifecycle.retire(session))
            await asyncio.sleep(0)
            session.member_id, session.revision = NEW, 2
            session.binding = SimpleNamespace(member_token='new-token')
            session.retirement.release()
            with pytest.raises(ClientError) as error:
                await task
            assert error.value.code == 'member_identity_changed'
            assert calls == []
        finally:
            expected_actor.reset(scope)
    asyncio.run(scenario())


def test_leave_rechecks_actor_after_waiting_for_verification_lock():
    from types import SimpleNamespace

    from teamup_client._console_data import expected_actor
    from teamup_client._coordinator import Coordinator
    from teamup_client.ipc import ClientError

    async def scenario():
        identity = ('codex', 'actor')
        session = SimpleNamespace(member_id=OLD, revision=1, binding=SimpleNamespace(member_token='old-token'),
                                  verification=asyncio.Lock())
        coordinator = Coordinator.__new__(Coordinator)
        coordinator._sessions = {identity: session}
        coordinator.bindings = SimpleNamespace(pending_retirements={}, signed_in_console=True,
                                               require_binding=lambda *args: None)
        coordinator._console_id = lambda value: ACTOR
        coordinator._room_commands = SimpleNamespace(supports=lambda method: True)
        async def verify(selected):
            async with selected.verification:
                return
        coordinator._verify_member = verify
        calls = []
        async def dispatch(*args):
            calls.append(args)
            return {}
        coordinator._dispatch_room_command = dispatch
        await session.verification.acquire()
        scope = expected_actor.set((ACTOR, OLD, 1, 'old-token'))
        try:
            task = asyncio.create_task(coordinator._session_action(identity, ROOM))
            await asyncio.sleep(0)
            session.member_id, session.revision = NEW, 2
            session.binding = SimpleNamespace(member_token='new-token')
            session.verification.release()
            with pytest.raises(ClientError) as error:
                await task
            assert error.value.code == 'member_identity_changed'
            assert calls == []
        finally:
            expected_actor.reset(scope)
    asyncio.run(scenario())


def test_guarded_retirement_allows_its_own_revision_transition():
    from types import SimpleNamespace

    from teamup_client._console_data import expected_actor
    from teamup_client._session_lifecycle import SessionLifecycle

    async def scenario():
        session = SimpleNamespace(identity=('codex', 'actor'), member_id=OLD, revision=1,
                                  binding=SimpleNamespace(member_token='old-token'), retirement=asyncio.Lock(),
                                  retirement_generation=None, owner_id='owner')
        class Bindings:
            def __init__(self):
                self.retired = {}
                self.pending_retirements = {}
            signed_in_console = False
            def console_id(self, identity): return ACTOR
            async def verify_member(self, selected, sync): pass
            def require_binding(self, selected, revision): assert selected.revision == revision
            def begin_retirement(self, selected, generation):
                selected.retirement_generation = generation
                selected.revision += 1
            def archive_session(self, selected, receipt): return receipt
        class Upstream:
            async def request(self, method, path, token, **kwargs):
                assert token == 'old-token'
                if path == '/sync/capabilities':
                    return {'version': 1, 'server_generation': 'generation'}
                assert path == '/members/me/retire'
                return {'retired': True, 'member_id': OLD}
        lifecycle = SessionLifecycle(Bindings(), Upstream(), None)
        token = expected_actor.set((ACTOR, OLD, 1, 'old-token'))
        try:
            result = await lifecycle.retire(session)
            assert result['member_id'] == OLD
            assert session.revision == 2
        finally:
            expected_actor.reset(token)
    asyncio.run(scenario())


def test_retirement_rechecks_actor_after_archive_authorization():
    from types import SimpleNamespace

    from teamup_client._console_data import expected_actor
    from teamup_client._session_lifecycle import SessionLifecycle
    from teamup_client.ipc import ClientError

    async def scenario():
        session = SimpleNamespace(identity=('codex', 'actor'), member_id=OLD, revision=1,
                                  binding=SimpleNamespace(member_token='old-token'), retirement=asyncio.Lock(),
                                  retirement_generation=None)
        archived = []
        bindings = SimpleNamespace(console_id=lambda identity: ACTOR, retired={}, pending_retirements={},
                                   archive_session=lambda *args: archived.append(args))
        lifecycle = SessionLifecycle.__new__(SessionLifecycle)
        lifecycle.bindings = bindings
        async def prepare(selected): pass
        async def request(*args, **kwargs): return {'retired': True, 'member_id': OLD}
        entered, release = asyncio.Event(), asyncio.Event()
        async def authorize(*args):
            entered.set()
            await release.wait()
        lifecycle._prepare_retirement = prepare
        lifecycle._member_request = request
        lifecycle._authorize_retirement_archive = authorize
        token = expected_actor.set((ACTOR, OLD, 1, 'old-token'))
        try:
            task = asyncio.create_task(lifecycle.retire(session))
            await entered.wait()
            session.member_id, session.revision = NEW, 2
            session.binding = SimpleNamespace(member_token='new-token')
            release.set()
            with pytest.raises(ClientError) as error:
                await task
            assert error.value.code == 'member_identity_changed'
            assert archived == []
        finally:
            expected_actor.reset(token)
    asyncio.run(scenario())


def test_retirement_rechecks_actor_after_waiting_for_member_verification():
    from types import SimpleNamespace

    from teamup_client._console_data import expected_actor
    from teamup_client._session_lifecycle import SessionLifecycle
    from teamup_client.ipc import ClientError

    async def scenario():
        session = SimpleNamespace(identity=('codex', 'actor'), member_id=OLD, revision=1,
                                  binding=SimpleNamespace(member_token='old-token'), retirement=asyncio.Lock(),
                                  verification=asyncio.Lock(), retirement_generation=None)
        entered = asyncio.Event()
        class Bindings:
            def __init__(self):
                self.retired = {}
                self.pending_retirements = {}
            def console_id(self, identity): return ACTOR
            async def verify_member(self, selected, sync):
                entered.set()
                async with selected.verification: pass
        lifecycle = SessionLifecycle.__new__(SessionLifecycle)
        lifecycle.bindings = Bindings()
        calls = []
        async def read_generation(selected):
            calls.append(selected.member_id)
            return 'generation'
        lifecycle._read_retirement_generation = read_generation
        await session.verification.acquire()
        token = expected_actor.set((ACTOR, OLD, 1, 'old-token'))
        try:
            task = asyncio.create_task(lifecycle.retire(session))
            await entered.wait()
            session.member_id, session.revision = NEW, 2
            session.binding = SimpleNamespace(member_token='new-token')
            session.verification.release()
            with pytest.raises(ClientError) as error:
                await task
            assert error.value.code == 'member_identity_changed'
            assert calls == []
        finally:
            expected_actor.reset(token)
    asyncio.run(scenario())


def test_retirement_sync_does_not_archive_replacement_after_lookup():
    from types import SimpleNamespace

    from teamup_client._console_data import expected_actor
    from teamup_client._session_lifecycle import SessionLifecycle
    from teamup_client.ipc import ClientError

    async def scenario():
        session = SimpleNamespace(identity=('codex', 'actor'), member_id=OLD, revision=1,
                                  binding=SimpleNamespace(member_token='old-token'))
        archived = []
        lifecycle = SessionLifecycle.__new__(SessionLifecycle)
        lifecycle.bindings = SimpleNamespace(retired={}, pending_retirements={}, console_id=lambda identity: ACTOR,
                                             archive_session=lambda *args: archived.append(args))
        entered, release = asyncio.Event(), asyncio.Event()
        async def lookup(selected):
            entered.set()
            await release.wait()
            return {'retired': True, 'member_id': OLD}
        lifecycle._lookup_retirement = lookup
        token = expected_actor.set((ACTOR, OLD, 1, 'old-token'))
        try:
            task = asyncio.create_task(lifecycle.sync_retirement(session))
            await entered.wait()
            session.member_id, session.revision = NEW, 2
            session.binding = SimpleNamespace(member_token='new-token')
            release.set()
            with pytest.raises(ClientError) as error:
                await task
            assert error.value.code == 'member_identity_changed'
            assert archived == []
        finally:
            expected_actor.reset(token)
    asyncio.run(scenario())
