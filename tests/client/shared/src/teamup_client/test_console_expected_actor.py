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
                await asyncio.wait_for(release.wait(), 5)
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
        coordinator.secure_private = True
        coordinator._room_access = True
        coordinator._room_commands = SimpleNamespace(supports=lambda method: True)
        coordinator.bindings = SimpleNamespace(console_session=lambda identity: selected[0])
        async def verify(session):
            started.set()
            await asyncio.wait_for(resume.wait(), 5)
        dispatched = []
        async def dispatch(*args):
            dispatched.append(args)
        coordinator._verify_member = verify
        coordinator._dispatch_room_command = dispatch
        scope = expected_actor.set((ACTOR, OLD, 1, 'old-token'))
        try:
            task = asyncio.create_task(coordinator.room_command(ACTOR, 'publish_board', {}))
            await asyncio.wait_for(started.wait(), 5)
            selected[0] = new
            resume.set()
            with pytest.raises(ClientError) as error:
                await asyncio.wait_for(task, 5)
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
        reader.native_generation_sessions = lambda: (ConsoleSession(ACTOR, 'codex', 'actor', 'token'),)
        reader.native_server_generation = lambda session: observe(session.id, ROOM)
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
            await asyncio.wait_for(release.wait(), 5)
        lifecycle.authorize_legacy_archive = verify
        scope = expected_actor.set((ACTOR, OLD, None, None))
        try:
            pending = asyncio.create_task(lifecycle.console_retired_history(ACTOR))
            await asyncio.wait_for(entered.wait(), 5)
            binding.retired[identity] = {'scope': 'new', 'member_id': NEW, 'owner_id': None}
            release.set()
            with pytest.raises(ClientError) as error:
                await asyncio.wait_for(pending, 5)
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
        coordinator.secure_private = True
        coordinator._room_access = True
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
        reader.native_generation_sessions = lambda: (ConsoleSession(ACTOR, 'codex', 'actor', 'token'),)
        reader.native_server_generation = unsupported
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
                await asyncio.wait_for(task, 5)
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
        coordinator.secure_private = True
        coordinator._room_access = True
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
                await asyncio.wait_for(task, 5)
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
                                  retirement_generation=None, pending_bind=None, owner_id='owner')
        class Bindings:
            def __init__(self):
                self.retired = {}
                self.pending_retirements = {}
            signed_in_console = False
            def console_id(self, identity): return ACTOR
            async def verify_member(self, selected, sync, *, ask=True): pass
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
                                  retirement_generation=None, pending_bind=None)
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
            await asyncio.wait_for(release.wait(), 5)
        lifecycle._prepare_retirement = prepare
        lifecycle._member_request = request
        lifecycle._authorize_retirement_archive = authorize
        token = expected_actor.set((ACTOR, OLD, 1, 'old-token'))
        try:
            task = asyncio.create_task(lifecycle.retire(session))
            await asyncio.wait_for(entered.wait(), 5)
            session.member_id, session.revision = NEW, 2
            session.binding = SimpleNamespace(member_token='new-token')
            release.set()
            with pytest.raises(ClientError) as error:
                await asyncio.wait_for(task, 5)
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
                                  verification=asyncio.Lock(), retirement_generation=None, pending_bind=None)
        entered = asyncio.Event()
        class Bindings:
            def __init__(self):
                self.retired = {}
                self.pending_retirements = {}
            def console_id(self, identity): return ACTOR
            async def verify_member(self, selected, sync, *, ask=True):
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
            await asyncio.wait_for(entered.wait(), 5)
            session.member_id, session.revision = NEW, 2
            session.binding = SimpleNamespace(member_token='new-token')
            session.verification.release()
            with pytest.raises(ClientError) as error:
                await asyncio.wait_for(task, 5)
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
        session = SimpleNamespace(identity=('codex', 'actor'), member_id=OLD, revision=1, pending_bind=None,
                                  binding=SimpleNamespace(member_token='old-token'))
        archived = []
        lifecycle = SessionLifecycle.__new__(SessionLifecycle)
        lifecycle.bindings = SimpleNamespace(retired={}, pending_retirements={}, console_id=lambda identity: ACTOR,
                                             archive_session=lambda *args: archived.append(args))
        entered, release = asyncio.Event(), asyncio.Event()
        async def lookup(selected):
            entered.set()
            await asyncio.wait_for(release.wait(), 5)
            return {'retired': True, 'member_id': OLD}
        lifecycle._lookup_retirement = lookup
        token = expected_actor.set((ACTOR, OLD, 1, 'old-token'))
        try:
            task = asyncio.create_task(lifecycle.sync_retirement(session))
            await asyncio.wait_for(entered.wait(), 5)
            session.member_id, session.revision = NEW, 2
            session.binding = SimpleNamespace(member_token='new-token')
            release.set()
            with pytest.raises(ClientError) as error:
                await asyncio.wait_for(task, 5)
            assert error.value.code == 'member_identity_changed'
            assert archived == []
        finally:
            expected_actor.reset(token)
    asyncio.run(scenario())


@pytest.mark.parametrize('kind', ['retired', 'pending'])
def test_guarded_retire_receipt_accepts_only_original_member(kind):
    from types import SimpleNamespace

    from teamup_client._coordinator import Coordinator

    async def scenario():
        identity = ('codex', 'actor')
        session = SimpleNamespace(member_id=OLD, revision=7, binding=SimpleNamespace(member_token='old-token'))
        profile = {'member_id': OLD, 'role_description': 'Actor'}
        bindings = SimpleNamespace(retired={identity: profile} if kind == 'retired' else {},
            pending_retirements={identity: (session, profile)} if kind == 'pending' else {})
        calls = []
        class Lifecycle:
            def console_retired_sessions(self):
                return [{'id': ACTOR, **profile}] if kind == 'retired' else []
            def visible_retired(self, value): return True
            def retirement_receipt(self, value): return {**value, 'retired': True}
            async def retire(self, value):
                calls.append(value)
                return {'retired': True, 'member_id': value.member_id}
        coordinator = Coordinator.__new__(Coordinator)
        coordinator.secure_private = True
        coordinator._room_access = True
        coordinator._sessions = {}
        coordinator.bindings = bindings
        coordinator.lifecycle = Lifecycle()
        coordinator._console_id = lambda value: ACTOR
        reader = ConsoleReader(lambda: (), lambda *args, **kwargs: None, coordinator)
        async with serve_console(reader) as url:
            origin, credential = url.split('#')
            headers = {'Authorization': f'Bearer {credential}', 'Origin': origin.rstrip('/')}
            async with httpx.AsyncClient(trust_env=False) as client:
                target = origin + f'api/sessions/retire?session={ACTOR}'
                good = await client.post(target, headers={**headers, 'X-TeamUp-Expected-Member': OLD})
                wrong = await client.post(target, headers={**headers, 'X-TeamUp-Expected-Member': NEW})
                if kind == 'pending':
                    coordinator._sessions[identity] = SimpleNamespace(member_id=NEW, revision=8,
                        binding=SimpleNamespace(member_token='new-token'))
                    replaced = await client.post(target, headers={**headers, 'X-TeamUp-Expected-Member': OLD})
                    assert replaced.status_code == 409
        assert good.status_code == 200
        assert good.json()['member_id'] == OLD
        assert wrong.status_code == 409
        assert len(calls) == (1 if kind == 'pending' else 0)
    asyncio.run(scenario())


def test_native_workspace_uses_one_inventory_and_skips_unhealthy_binding():
    from teamup_client._console import ConsoleSession as Controller
    from teamup_client.ipc import ClientError

    async def scenario():
        reads, probes = [], []
        class Reader:
            def native_generation_sessions(self): return ('unhealthy', 'healthy')
            async def live_workspace(self, *, directory_deadline):
                reads.append(directory_deadline)
                return {'sessions': [], 'rooms': [{'id': ROOM, 'memberships': [{'session': ACTOR}]}]}
            async def native_server_generation(self, session):
                probes.append(session)
                if session == 'unhealthy': raise ClientError('unavailable', 'offline')
                return 'generation'
        reader = Reader()
        controller = Controller(reader, None, None, None)
        first = await controller.native_workspace(reader, asyncio.get_running_loop().time() + 18)
        second = await controller.native_workspace(reader, asyncio.get_running_loop().time() + 18)
        assert len(reads) == 2
        assert probes == ['unhealthy', 'healthy', 'healthy', 'healthy', 'healthy']
        assert first['room_history_epoch'] == second['room_history_epoch']
        await controller.close()
    asyncio.run(scenario())


def test_rejected_post_drain_has_total_deadline_under_drip(monkeypatch):
    from contextlib import suppress
    from urllib.parse import urlsplit

    from teamup_client import _console

    monkeypatch.setattr(_console, 'REJECT_DRAIN_SECONDS', 0.3)
    async def scenario():
        reader = ConsoleReader(lambda: (), lambda *args, **kwargs: None)
        async with serve_console(reader) as url:
            endpoint = urlsplit(url.split('#')[0])
            incoming, outgoing = await asyncio.open_connection(endpoint.hostname, endpoint.port)
            outgoing.write(f'POST /api/room-board HTTP/1.1\r\nHost: {endpoint.netloc}\r\nContent-Length: 100\r\n\r\n'.encode())
            await outgoing.drain()
            sent = []
            started = asyncio.get_running_loop().time()
            async def drip():
                with suppress(ConnectionError, OSError):
                    for _ in range(60):
                        outgoing.write(b'x')
                        sent.append(1)
                        await outgoing.drain()
                        await asyncio.sleep(0.05)
            sender = asyncio.create_task(drip())
            try:
                response = await asyncio.wait_for(incoming.readuntil(b'\r\n\r\n'), 2)
                elapsed = asyncio.get_running_loop().time() - started
                assert b'403 Forbidden' in response
                assert b'Connection: close' in response
                assert len(sent) >= 2
                assert elapsed < 1.5
            finally:
                sender.cancel()
                await asyncio.gather(sender, return_exceptions=True)
                outgoing.close()
                with suppress(ConnectionError, OSError): await outgoing.wait_closed()
    asyncio.run(scenario())


def test_cached_workspace_discards_inventory_crossing_generation_change():
    from teamup_client._console import ConsoleSession as Controller

    async def scenario():
        generation = ['old']
        started, release = asyncio.Event(), asyncio.Event()
        reads = 0
        class Reader:
            async def live_workspace(self, *, directory_deadline):
                nonlocal reads
                reads += 1
                if reads == 2:
                    started.set()
                    await asyncio.wait_for(release.wait(), 5)
                return {'sessions': [], 'rooms': [{'id': ROOM, 'memberships': [{'session': ACTOR}]}]}
            def native_generation_sessions(self): return (ACTOR,)
            async def native_server_generation(self, session): return generation[0]
        reader = Reader()
        controller = Controller(reader, None, None, None)
        first = await controller.native_workspace(reader, asyncio.get_running_loop().time() + 18)
        request = asyncio.create_task(controller.native_workspace(reader, asyncio.get_running_loop().time() + 18))
        await asyncio.wait_for(started.wait(), 5)
        generation[0] = 'new'
        release.set()
        assert (await request)['state'] == 'unavailable'
        fresh = await controller.native_workspace(reader, asyncio.get_running_loop().time() + 18)
        assert fresh['room_history_epoch'] != first['room_history_epoch']
        await controller.close()
    asyncio.run(scenario())


def test_cached_workspace_revalidates_replacement_during_inventory():
    from teamup_client._console import ConsoleSession as Controller
    from teamup_client.ipc import ClientError

    async def scenario():
        current = [ACTOR]
        started, release = asyncio.Event(), asyncio.Event()
        calls = 0
        class Reader:
            async def live_workspace(self, *, directory_deadline):
                nonlocal calls
                calls += 1
                if calls == 2:
                    started.set()
                    await asyncio.wait_for(release.wait(), 5)
                return {'sessions': [], 'rooms': [{'id': ROOM, 'memberships': [{'session': current[0]}]}]}
            def native_generation_sessions(self): return (current[0],)
            async def native_server_generation(self, identity):
                if identity != current[0]: raise ClientError('not_found', 'binding replaced')
                return 'generation'
        reader = Reader()
        controller = Controller(reader, None, None, None)
        await controller.native_workspace(reader, asyncio.get_running_loop().time() + 18)
        task = asyncio.create_task(controller.native_workspace(reader, asyncio.get_running_loop().time() + 18))
        await asyncio.wait_for(started.wait(), 5)
        current[0] = 'b' * 64
        release.set()
        result = await asyncio.wait_for(task, 5)
        assert result['state'] == 'unavailable'
        fresh = await controller.native_workspace(reader, asyncio.get_running_loop().time() + 18)
        assert fresh['rooms'][0]['memberships'][0]['session'] == current[0]
        await controller.close()
    asyncio.run(scenario())


def test_new_profile_with_no_binding_is_visible_but_joined_rooms_fail_closed():
    from teamup_client._console import ConsoleSession as Controller

    async def scenario():
        rooms = [[]]
        class Reader:
            def native_generation_sessions(self): return ()
            async def live_workspace(self, *, directory_deadline):
                return {'sessions': [{'id': ACTOR, 'state': 'ready'}], 'rooms': rooms[0]}
        controller = Controller(Reader(), None, None, None)
        empty = await controller.native_workspace(controller.reader, asyncio.get_running_loop().time() + 18)
        assert empty['sessions'][0]['id'] == ACTOR
        rooms[0] = [{'id': ROOM, 'memberships': [{'session': ACTOR}]}]
        assert (await controller.native_workspace(controller.reader, asyncio.get_running_loop().time() + 18))['state'] == 'unavailable'
        await controller.close()
    asyncio.run(scenario())


@pytest.mark.parametrize('action', ['leave', 'retire'])
def test_action_rejects_replaced_session_object_after_wait(action):
    from types import SimpleNamespace

    from teamup_client._console_data import expected_actor
    from teamup_client._coordinator import Coordinator
    from teamup_client._session_lifecycle import SessionLifecycle
    from teamup_client.ipc import ClientError

    async def scenario():
        identity = ('codex', 'actor')
        old = SimpleNamespace(identity=identity, member_id=OLD, revision=1,
            binding=SimpleNamespace(member_token='old-token'), retirement=asyncio.Lock())
        new = SimpleNamespace(identity=identity, member_id=NEW, revision=2,
            binding=SimpleNamespace(member_token='new-token'))
        sessions = {identity: old}
        bindings = SimpleNamespace(sessions=sessions, pending_retirements={}, signed_in_console=True,
            console_id=lambda value: ACTOR, require_binding=lambda *args: None)
        entered, resume = asyncio.Event(), asyncio.Event()
        lifecycle = SessionLifecycle.__new__(SessionLifecycle)
        lifecycle.bindings = bindings
        calls = []
        async def retire_selected(value): calls.append(value)
        lifecycle._retire_session = retire_selected
        coordinator = Coordinator.__new__(Coordinator)
        coordinator.secure_private = True
        coordinator._room_access = True
        coordinator.bindings, coordinator._sessions, coordinator.lifecycle = bindings, sessions, lifecycle
        coordinator._console_id = lambda value: ACTOR
        coordinator._room_commands = SimpleNamespace(supports=lambda method: True)
        async def verify(value):
            entered.set()
            await asyncio.wait_for(resume.wait(), 5)
        async def dispatch(*args): calls.append(args)
        coordinator._verify_member, coordinator._dispatch_room_command = verify, dispatch
        if action == 'retire': await old.retirement.acquire()
        scope = expected_actor.set((ACTOR, OLD, 1, 'old-token'))
        try:
            pending = asyncio.create_task(coordinator._session_action(identity, ROOM if action == 'leave' else None))
            if action == 'leave': await asyncio.wait_for(entered.wait(), 5)
            else: await asyncio.sleep(0)
            sessions[identity] = new
            if action == 'leave': resume.set()
            else: old.retirement.release()
            with pytest.raises(ClientError) as error: await asyncio.wait_for(pending, 5)
            assert error.value.code == 'member_identity_changed'
            assert calls == []
        finally:
            expected_actor.reset(scope)
    asyncio.run(scenario())


def test_reused_connection_resets_post_drain_state(monkeypatch):
    from urllib.parse import urlsplit

    from teamup_client import _console

    monkeypatch.setattr(_console.Handler, 'protocol_version', 'HTTP/1.1')
    async def scenario():
        reader = ConsoleReader(lambda: (), lambda *args, **kwargs: None)
        async with serve_console(reader) as url:
            endpoint = urlsplit(url.split('#')[0])
            incoming, outgoing = await asyncio.open_connection(endpoint.hostname, endpoint.port)
            async def exchange(body):
                outgoing.write(f'POST /api/room-board HTTP/1.1\r\nHost: {endpoint.netloc}\r\nContent-Length: {len(body)}\r\n\r\n'.encode() + body)
                await outgoing.drain()
                head = await asyncio.wait_for(incoming.readuntil(b'\r\n\r\n'), 3)
                length = int(next(line.split(b':',1)[1] for line in head.split(b'\r\n') if line.lower().startswith(b'content-length:')))
                await incoming.readexactly(length)
                return head
            assert b'403 Forbidden' in await exchange(b'first')
            assert b'403 Forbidden' in await exchange(b'second')
            assert b'403 Forbidden' in await exchange(b'third')
            outgoing.close()
            await outgoing.wait_closed()
    asyncio.run(scenario())


def test_generation_selection_rotates_past_hung_bindings(monkeypatch):
    from teamup_client import _console
    from teamup_client._console import ConsoleSession as Controller

    monkeypatch.setattr(_console, 'NATIVE_GENERATION_PROBE_SECONDS', 0.02)
    monkeypatch.setattr(_console, 'NATIVE_GENERATION_TOTAL_SECONDS', 0.025)
    async def scenario():
        class Reader:
            def native_generation_sessions(self): return ('slow1', 'slow2', 'healthy')
            async def native_server_generation(self, session):
                if session != 'healthy': await asyncio.wait_for(asyncio.Event().wait(), 5)
                return 'generation'
            async def live_workspace(self, *, directory_deadline):
                return {'sessions': [], 'rooms': [{'id': ROOM, 'memberships': [{'session': ACTOR}]}]}
        controller = Controller(Reader(), None, None, None)
        results = []
        for _ in range(3):
            result = await controller.native_workspace(controller.reader, asyncio.get_running_loop().time() + 18)
            results.append(result)
            if result.get('rooms'): break
        assert results[0]['state'] == 'unavailable'
        assert result['rooms'][0]['id'] == ROOM
        await controller.close()
    asyncio.run(scenario())


def test_generation_probe_rejects_session_replacement_during_upstream_read():
    async def scenario():
        old = ConsoleSession(ACTOR, 'codex', 'actor', 'old-token', 1, OLD)
        new = ConsoleSession(ACTOR, 'codex', 'actor', 'new-token', 2, NEW)
        current = [old]
        started, release = asyncio.Event(), asyncio.Event()
        async def upstream(method, path, token, *, query=None):
            assert (method, path, token) == ('GET', '/sync/capabilities', 'old-token')
            started.set()
            await asyncio.wait_for(release.wait(), 5)
            return {'version': 1, 'server_generation': 'generation'}
        reader = ConsoleReader(lambda: tuple(current), upstream)
        task = asyncio.create_task(reader.native_server_generation(old))
        await asyncio.wait_for(started.wait(), 5)
        current[0] = new
        release.set()
        assert await asyncio.wait_for(task, 5) is None
    asyncio.run(scenario())


def test_retirement_rechecks_binding_after_generation_before_mutation():
    from types import SimpleNamespace

    from teamup_client._console_data import expected_actor
    from teamup_client._session_lifecycle import SessionLifecycle
    from teamup_client.ipc import ClientError

    async def scenario():
        identity = ('codex', 'actor')
        old = SimpleNamespace(identity=identity, member_id=OLD, revision=1, pending_bind=None,
                              binding=SimpleNamespace(member_token='old-token'))
        replacement = SimpleNamespace(identity=identity, member_id=NEW, revision=2,
                                      binding=SimpleNamespace(member_token='new-token'))
        sessions = {identity:old}
        mutations = []
        class Bindings:
            def __init__(self): self.pending_retirements = {}
            def console_id(self, value): return ACTOR
            async def verify_member(self, *args, ask=True): pass
            def require_binding(self, *args): pass
            def begin_retirement(self, *args): mutations.append(args)
        bindings = Bindings()
        bindings.sessions = sessions
        lifecycle = SessionLifecycle.__new__(SessionLifecycle)
        lifecycle.bindings = bindings
        started, release = asyncio.Event(), asyncio.Event()
        async def generation(session):
            started.set()
            await asyncio.wait_for(release.wait(), 5)
            return 'generation'
        lifecycle._read_retirement_generation = generation
        token = expected_actor.set((ACTOR, OLD, 1, 'old-token'))
        task = asyncio.create_task(lifecycle._prepare_retirement(old))
        waiter = asyncio.create_task(started.wait())
        try:
            done, _ = await asyncio.wait((task, waiter), timeout=5, return_when=asyncio.FIRST_COMPLETED)
            if task in done:
                await asyncio.wait_for(task, 5)
                raise AssertionError('retirement completed before generation read')
            assert waiter in done, 'generation read was not reached'
            sessions[identity] = replacement
            release.set()
            with pytest.raises(ClientError) as error: await asyncio.wait_for(task, 5)
            assert error.value.code == 'member_identity_changed'
            assert not mutations
        finally:
            release.set()
            for pending in (task, waiter):
                if not pending.done(): pending.cancel()
            await asyncio.gather(task, waiter, return_exceptions=True)
            expected_actor.reset(token)
    asyncio.run(scenario())


def test_no_room_workspace_survives_generation_change():
    from teamup_client._console import ConsoleSession as Controller

    async def scenario():
        calls = []
        class Reader:
            def native_generation_sessions(self): return (ACTOR,)
            async def native_server_generation(self, session):
                calls.append(session)
                return 'old' if len(calls) == 1 else 'new'
            async def live_workspace(self, *, directory_deadline):
                return {'sessions': [{'id': ACTOR, 'state': 'ready'}], 'rooms': []}
        controller = Controller(Reader(), None, None, None)
        controller._native_generation_seen = True
        controller._native_generation = 'old'
        prior_epoch = controller._history_epoch
        result = await controller.native_workspace(controller.reader, asyncio.get_running_loop().time() + 18)
        assert calls == [ACTOR, ACTOR]
        assert result['sessions'][0]['id'] == ACTOR
        assert result['rooms'] == []
        assert result['room_history_epoch'] != prior_epoch
        await controller.close()
    asyncio.run(scenario())


@pytest.mark.parametrize('framing,body', [
    ('Transfer-Encoding: chunked', b'3\r\nabc\r\n0\r\n\r\n'),
    ('Content-Length: 131073', b'x' * 4096),
])
def test_invalid_or_oversized_rejection_is_sent_before_bounded_discard(framing, body):
    from urllib.parse import urlsplit

    async def scenario():
        reader = ConsoleReader(lambda: (), lambda *args, **kwargs: None)
        async with serve_console(reader) as url:
            endpoint = urlsplit(url.split('#')[0])
            incoming, outgoing = await asyncio.open_connection(endpoint.hostname, endpoint.port)
            try:
                outgoing.write(f'POST /api/room-board HTTP/1.1\r\nHost: {endpoint.netloc}\r\n{framing}\r\n\r\n'.encode() + body)
                await outgoing.drain()
                header = await asyncio.wait_for(incoming.readuntil(b'\r\n\r\n'), 2)
                assert b'403 Forbidden' in header
                assert b'Connection: close' in header
                size = int(next(line.split(b':', 1)[1] for line in header.split(b'\r\n') if line.lower().startswith(b'content-length:')))
                assert b'forbidden' in await asyncio.wait_for(incoming.readexactly(size), 2)
            finally:
                outgoing.close()
                await outgoing.wait_closed()
    asyncio.run(scenario())


def test_login_body_is_consumed_without_a_second_drain(monkeypatch):
    from teamup_client import _console

    async def scenario():
        calls = []
        async def sign_in(username, password, scope):
            calls.append((username, password))
            return ConsoleReader(lambda: (), lambda *args, **kwargs: None), None
        def unexpected_drain(*args):
            raise AssertionError('a consumed body must not be drained again')
        monkeypatch.setattr(_console.Handler, '_discard_body', unexpected_drain)
        async with serve_console(None, sign_in=sign_in) as url:
            origin, credential = url.split('#')
            headers = {'Authorization': f'Bearer {credential}', 'Origin': origin.rstrip('/')}
            async with httpx.AsyncClient(trust_env=False) as client:
                response = await client.post(origin + 'api/login', headers=headers,
                                             json={'username': 'user', 'password': 'pass'})
        assert response.status_code == 200
        assert response.json()['state'] == 'ready'
        assert calls == [('user', 'pass')]
    asyncio.run(scenario())


def test_authorized_chunked_post_is_not_accepted():
    from urllib.parse import urlsplit

    async def scenario():
        async with serve_console(ConsoleReader(lambda: (), lambda *args, **kwargs: None)) as url:
            origin, credential = url.split('#')
            endpoint = urlsplit(origin)
            incoming, outgoing = await asyncio.open_connection(endpoint.hostname, endpoint.port)
            try:
                outgoing.write((f'POST /api/login HTTP/1.1\r\nHost: {endpoint.netloc}\r\n'
                                f'Origin: {origin.rstrip("/")}\r\nAuthorization: Bearer {credential}\r\n'
                                'Content-Type: application/json\r\nTransfer-Encoding: chunked\r\n\r\n').encode()
                               + b'2\r\n{}\r\n0\r\n\r\n')
                await outgoing.drain()
                response = await asyncio.wait_for(incoming.readuntil(b'\r\n\r\n'), 2)
                assert b'400 Bad Request' in response
                assert b'Connection: close' in response
            finally:
                outgoing.close()
                await outgoing.wait_closed()
    asyncio.run(scenario())


def test_guarded_pending_only_receipt_uses_real_coordinator_and_lifecycle():
    from types import SimpleNamespace

    from teamup_client._coordinator import Coordinator
    from teamup_client._session_lifecycle import SessionLifecycle

    async def scenario():
        identity = ('codex', 'actor')
        original = SimpleNamespace(identity=identity, member_id=OLD, revision=7,
            binding=SimpleNamespace(member_token='old-token'), retirement=asyncio.Lock())
        receipt = {'member_id': OLD, 'role_description': 'Actor', 'retired': True}
        archived = []
        class Bindings:
            def __init__(self):
                self.retired = {}
                self.sessions = {}
                self.pending_retirements = {identity:(original, receipt)}
            def console_id(self, value): return ACTOR
            def archive_session(self, selected, stored):
                archived.append((selected, stored))
                return stored
        bindings = Bindings()
        lifecycle = SessionLifecycle(bindings, None, None)
        coordinator = Coordinator.__new__(Coordinator)
        coordinator.secure_private = True
        coordinator._room_access = True
        coordinator.bindings, coordinator._sessions, coordinator.lifecycle = bindings, bindings.sessions, lifecycle
        coordinator._console_id = lambda value: ACTOR
        reader = ConsoleReader(lambda: (), lambda *args, **kwargs: None, coordinator)
        async with serve_console(reader) as url:
            origin, credential = url.split('#')
            headers = {'Authorization':f'Bearer {credential}', 'Origin':origin.rstrip('/')}
            async with httpx.AsyncClient(trust_env=False) as client:
                target = origin + f'api/sessions/retire?session={ACTOR}'
                result = await client.post(target, headers={**headers, 'X-TeamUp-Expected-Member':OLD})
                assert result.status_code == 200
                assert result.json()['member_id'] == OLD
                denied = await client.post(target, headers={**headers, 'X-TeamUp-Expected-Member':NEW})
                assert denied.status_code == 409
                bindings.sessions[identity] = SimpleNamespace(member_id=NEW, revision=8,
                    binding=SimpleNamespace(member_token='new-token'))
                denied = await client.post(target, headers={**headers, 'X-TeamUp-Expected-Member':OLD})
                assert denied.status_code == 409
        assert archived == [(original, receipt)]
    asyncio.run(scenario())


@pytest.mark.parametrize('outcome', ['changed', 'missing', 'error', 'no-sessions'])
def test_empty_workspace_generation_loss_invalidates_once(outcome):
    from teamup_client._console import ConsoleSession as Controller
    from teamup_client.ipc import ClientError

    async def scenario():
        calls = []
        phase = ['initial']
        class Reader:
            def native_generation_sessions(self):
                return () if phase[0] == 'after' and outcome == 'no-sessions' else (ACTOR,)
            async def native_server_generation(self, session):
                calls.append((phase[0], session))
                if phase[0] == 'initial': return 'old'
                if outcome == 'changed': return 'new'
                if outcome == 'error': raise ClientError('unavailable', 'offline')
                return None
            async def live_workspace(self, *, directory_deadline):
                return {'sessions':[{'id':ACTOR, 'state':'ready'}], 'rooms':[]}
        reader = Reader()
        controller = Controller(reader, None, None, None)
        deadline = lambda: asyncio.get_running_loop().time() + 18
        first = await controller.native_workspace(reader, deadline())
        assert calls == [('initial', ACTOR), ('initial', ACTOR)]
        phase[0] = 'after'
        second = await controller.native_workspace(reader, deadline())
        assert second['rooms'] == []
        assert second['room_history_epoch'] != first['room_history_epoch']
        third = await controller.native_workspace(reader, deadline())
        assert third['room_history_epoch'] == second['room_history_epoch']
        assert len([item for item in calls if item[0] == 'after']) == (0 if outcome == 'no-sessions' else 4 if outcome == 'changed' else 2)
        await controller.close()
    asyncio.run(scenario())


def test_empty_workspace_rotates_epoch_when_post_probe_detects_restore():
    from teamup_client._console import ConsoleSession as Controller

    async def scenario():
        observations = iter(['old', 'old', 'old', 'new', 'new', 'new'])
        calls = []
        class Reader:
            def native_generation_sessions(self): return (ACTOR,)
            async def native_server_generation(self, session):
                value = next(observations)
                calls.append((session, value))
                return value
            async def live_workspace(self, *, directory_deadline):
                return {'sessions': [], 'rooms': []}
        reader = Reader()
        controller = Controller(reader, None, None, None)
        deadline = lambda: asyncio.get_running_loop().time() + 18
        first = await controller.native_workspace(reader, deadline())
        changed = await controller.native_workspace(reader, deadline())
        stable = await controller.native_workspace(reader, deadline())
        assert calls == [(ACTOR, value) for value in ['old', 'old', 'old', 'new', 'new', 'new']]
        assert changed['room_history_epoch'] != first['room_history_epoch']
        assert stable['room_history_epoch'] == changed['room_history_epoch']
        await controller.close()
    asyncio.run(scenario())


@pytest.mark.parametrize('case', ['allowed', 'wrong-member', 'wrong-visible', 'denied', 'hidden-owner'])
def test_guarded_legacy_retired_history_authorizes_without_leaking_or_wrong_member_requests(case):
    from types import SimpleNamespace

    from teamup_client._coordinator import Coordinator
    from teamup_client._session_lifecycle import SessionLifecycle
    from teamup_client.ipc import ClientError

    async def scenario():
        identity = ('codex', 'actor')
        record = {'scope':'legacy', 'member_id':OLD, 'owner_id':('another-owner' if case == 'hidden-owner' else 'this-owner' if case == 'wrong-visible' else None),
                  'role_description':'Actor', 'harness':'codex'}
        calls = []
        bindings = SimpleNamespace(retired={identity:record}, signed_in_console=True,
            account_token='account-token', account_owner='this-owner', console_id=lambda value:ACTOR)
        class Upstream:
            async def request(self, method, path, token, **kwargs):
                calls.append((method, path, token))
                if case == 'denied': raise ClientError('forbidden', 'denied')
                return {'conversations': []}
        lifecycle = SessionLifecycle(bindings, Upstream(), None)
        coordinator = Coordinator.__new__(Coordinator)
        coordinator.secure_private = True
        coordinator._room_access = True
        coordinator.bindings, coordinator.lifecycle = bindings, lifecycle
        reader = ConsoleReader(lambda: (), lambda *args, **kwargs: None, coordinator)
        async with serve_console(reader) as url:
            origin, credential = url.split('#')
            member = NEW if case in ('wrong-member', 'wrong-visible') else OLD
            headers = {'Authorization':f'Bearer {credential}', 'X-TeamUp-Expected-Member':member}
            async with httpx.AsyncClient(trust_env=False) as client:
                response = await client.get(origin + f'api/retired?session={ACTOR}', headers=headers)
        result = response.json()
        if case == 'allowed':
            assert result == {'state':'ready', 'conversations':[]}
            assert calls == [('GET', f'/members/{OLD}/archive', 'account-token')] * 2
        elif case == 'denied':
            assert result['state'] == 'forbidden'
            assert len(calls) == 1
        else:
            assert result['state'] == ('member_identity_changed' if case == 'wrong-visible' else 'not_found')
            assert calls == []
    asyncio.run(scenario())


@pytest.mark.parametrize('case', ['different-session', 'different-receipt'])
def test_guarded_sync_retirement_rejects_stale_pending_before_archive(case):
    from types import SimpleNamespace

    from teamup_client._console_data import expected_actor
    from teamup_client._session_lifecycle import SessionLifecycle
    from teamup_client.ipc import ClientError

    async def scenario():
        identity = ('codex', 'actor')
        current = SimpleNamespace(identity=identity, member_id=NEW, revision=2,
                                  binding=SimpleNamespace(member_token='new-token'))
        old = SimpleNamespace(identity=identity, member_id=OLD, revision=1,
                              binding=SimpleNamespace(member_token='old-token'))
        pending_session = old if case == 'different-session' else current
        receipt = {'member_id': NEW if case == 'different-session' else OLD}
        archived = []
        bindings = SimpleNamespace(retired={}, sessions={identity:current},
            pending_retirements={identity:(pending_session, receipt)}, console_id=lambda value:ACTOR,
            archive_session=lambda *args:archived.append(args))
        lifecycle = SessionLifecycle.__new__(SessionLifecycle)
        lifecycle.bindings = bindings
        token = expected_actor.set((ACTOR, NEW, 2, 'new-token'))
        try:
            with pytest.raises(ClientError) as error:
                await lifecycle.sync_retirement(current)
            assert error.value.code == 'member_identity_changed'
            assert archived == []
        finally:
            expected_actor.reset(token)
    asyncio.run(scenario())


def test_guarded_retirement_sync_propagates_actor_change_from_lookup():
    from types import SimpleNamespace

    from teamup_client._console_data import expected_actor
    from teamup_client._session_lifecycle import SessionLifecycle
    from teamup_client.ipc import ClientError

    async def scenario():
        session = SimpleNamespace(identity=('codex', 'actor'), member_id=OLD, revision=1,
                                  binding=SimpleNamespace(member_token='old-token'))
        lifecycle = SessionLifecycle.__new__(SessionLifecycle)
        lifecycle.bindings = SimpleNamespace(retired={}, pending_retirements={})
        async def lookup(selected):
            raise ClientError('member_identity_changed', 'Local actor changed')
        lifecycle._lookup_retirement = lookup
        token = expected_actor.set((ACTOR, OLD, 1, 'old-token'))
        try:
            with pytest.raises(ClientError) as error:
                await lifecycle.sync_retirement(session)
            assert error.value.code == 'member_identity_changed'
        finally:
            expected_actor.reset(token)
    asyncio.run(scenario())


def test_dm_reads_keep_the_expected_member_header_guard():
    async def scenario():
        active = [ConsoleSession(ACTOR, 'codex', 'actor', 'old-token', 1, OLD)]
        calls = []
        entered, release = asyncio.Event(), asyncio.Event()

        class Barrier:
            async def __aenter__(self):
                entered.set()
                await asyncio.wait_for(release.wait(), 5)
            async def __aexit__(self, *args):
                return False

        async def upstream(method, path, token, **kwargs):
            calls.append((method, path, token))
            return {'dms': [], 'next_after': None}

        reader = ConsoleReader(
            lambda: tuple(active), upstream, secure_private=lambda identity: True,
        )
        reader._reads = Barrier()
        async with serve_console(reader) as url:
            origin, credential = url.split('#')
            headers = {'Authorization': f'Bearer {credential}'}
            async with httpx.AsyncClient(trust_env=False) as client:
                target = origin + f'api/dms?session={ACTOR}&expected_member={OLD}'
                # The existing header guard still applies to the DM routes.
                wrong = await client.get(target, headers={**headers, 'X-TeamUp-Expected-Member': NEW})
                assert wrong.status_code == 409
                assert wrong.json()['state'] == 'member_identity_changed'
                assert calls == []
                request = asyncio.create_task(
                    client.get(target, headers={**headers, 'X-TeamUp-Expected-Member': OLD})
                )
                await asyncio.wait_for(entered.wait(), 5)
                active[0] = ConsoleSession(ACTOR, 'codex', 'actor', 'new-token', 2, NEW)
                release.set()
                result = await request
        assert result.status_code == 409
        assert result.json()['state'] == 'member_identity_changed'
        assert calls == []

    asyncio.run(scenario())
