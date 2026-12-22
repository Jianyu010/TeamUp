"""A roster can cross a Server heartbeat expiry while the page settles."""

from types import SimpleNamespace

import pytest

from tests.scenarios.perf import warm_room_views as views


@pytest.fixture
def verify(monkeypatch):
    def run(*, stuck=False, **kwargs):
        now = [0]
        monkeypatch.setattr(views, "time", SimpleNamespace(monotonic=lambda: now[0]))

        def call(method, path, token):
            if path == "/v1/rooms/r/members":
                return {"members": [{"member_id": "peer"}]}
            assert path == "/v1/presence"
            state = "online" if not now[0] else "offline"
            return {"members": [{"member_id": "peer", "state": state}]}

        def advance(ms):
            now[0] += ms / 1000

        stack = SimpleNamespace(
            api=SimpleNamespace(call=call), reader=SimpleNamespace(token="reader")
        )
        titles = SimpleNamespace(
            text_content=lambda: "msg-1", all_text_contents=lambda: ["msg-1"]
        )
        titles.last = titles
        page = SimpleNamespace(locator=lambda _: titles, wait_for_timeout=advance)
        monkeypatch.setattr(
            views, "_authorized_messages", lambda *_: [{"message_id": 1}]
        )
        monkeypatch.setattr(views, "_deaf_members", lambda _: set())

        def badges(_):
            if not now[0]:
                return {"peer": "unknown"}
            return {"peer": "online" if stuck else "offline"}

        monkeypatch.setattr(views, "_badge_states", badges)
        views._verify_room(page, stack, "r", **kwargs)

    return run


def test_page_can_converge_after_server_expiry(verify):
    verify()


def test_page_stuck_on_old_badge_still_fails(verify):
    with pytest.raises(AssertionError, match="did not converge"):
        verify(stuck=True)


def test_expiry_cannot_hide_a_missing_active_writer(verify):
    with pytest.raises(AssertionError, match="missing online .*peer") as exc:
        verify(required_online={"peer"})
    assert "initial Server Counter({'online': 1})" in str(exc.value)
    assert "latest Server Counter({'offline': 1})" in str(exc.value)
