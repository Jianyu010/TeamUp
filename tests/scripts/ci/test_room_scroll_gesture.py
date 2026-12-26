"""The history scenario scrolls on only where the Console followed new messages."""

from types import SimpleNamespace

import pytest

from tests.scenarios.perf import warm_room_views as views


def view(top, below, *, pending=False):
    return {"top": top, "below": below, "pending": pending}


BOTTOM = view(1125, 0)
CUT_SHORT = view(1742, 1125)
LOADING = view(32, 2835, pending=True)


@pytest.fixture
def scroll(monkeypatch):
    """Scroll a pane; each gesture lists the views the page then shows, the last one for good."""

    def run(start, *gestures):
        now = [0]
        monkeypatch.setattr(views, "time", SimpleNamespace(monotonic=lambda: now[0]))
        shown, left, count = [start], list(gestures), [0]

        def wheel(_x, delta):
            assert delta < 0
            count[0] += 1
            shown[:] = left.pop(0)

        def wait(ms):
            now[0] += ms / 1000

        def evaluate(_script):
            return {"current": shown.pop(0) if len(shown) > 1 else shown[0]}

        views._scroll_to_older(
            SimpleNamespace(
                mouse=SimpleNamespace(wheel=wheel),
                locator=lambda _: SimpleNamespace(hover=lambda: None),
                evaluate=evaluate,
                wait_for_timeout=wait,
            )
        )
        return count[0]

    return run


@pytest.mark.parametrize("arrived", [LOADING, view(0, 1125)])
def test_one_gesture_is_all_when_it_reaches_the_top(scroll, arrived):
    # The second case is a Console that does not load: no further gesture may help it.
    assert scroll(BOTTOM, [arrived]) == 1


@pytest.mark.parametrize(
    ("start", "short"),
    [(BOTTOM, CUT_SHORT), (view(1105, 20), view(1762, 1105))],
)
def test_a_gesture_that_new_messages_cut_short_is_continued(scroll, start, short):
    assert scroll(start, [short], [LOADING]) == 2


def test_a_gesture_is_not_judged_before_the_pane_moves(scroll):
    # New messages can also be followed before the movement shows.
    still = [BOTTOM, BOTTOM, view(2867, 0)]
    assert scroll(BOTTOM, [*still, LOADING]) == 1
    assert scroll(BOTTOM, [*still, CUT_SHORT], [CUT_SHORT, LOADING]) == 2


@pytest.mark.parametrize(
    ("start", "gestures", "problem"),
    [
        (BOTTOM, [[view(2867, 0)]], "did not take effect"),
        (BOTTOM, [[view(79, 1046)]], "do not explain"),
        (BOTTOM, [[view(1746, 1121)]], "do not explain"),
        (view(1105, 20), [[view(1766, 1101)]], "do not explain"),
        (BOTTOM, [[CUT_SHORT, view(2867, 0)]], "view moved"),
        (BOTTOM, [[CUT_SHORT], [CUT_SHORT]], "did not take effect"),
        (BOTTOM, [[CUT_SHORT], [view(2867, 0)]], "did not take effect"),
        (view(600, 525), [[view(79, 1125)]], "did not take effect"),
    ],
)
def test_a_view_that_does_not_go_where_the_person_scrolled_fails(
    scroll, start, gestures, problem
):
    with pytest.raises(AssertionError, match=problem) as failure:
        scroll(start, *gestures)
    # A stuck view is never reported as a slow machine.
    assert type(failure.value) is AssertionError
