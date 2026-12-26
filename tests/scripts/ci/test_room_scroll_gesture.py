"""The history scenario scrolls on only where the Console followed new messages."""

from types import SimpleNamespace

import pytest

from tests.scenarios.perf import warm_room_views as views


def view(top, below, *, pending=False):
    return {"top": top, "below": below, "pending": pending}


BOTTOM = view(1125, 0)


def scroll(*positions):
    """Scroll a pane through these positions, one per gesture; return the gesture count."""
    positions = iter(positions)
    state = {"current": next(positions)}
    gestures = []

    def wheel(_x, delta):
        assert delta < 0
        gestures.append(delta)
        state["current"] = next(positions)

    page = SimpleNamespace(
        mouse=SimpleNamespace(wheel=wheel),
        locator=lambda _: SimpleNamespace(hover=lambda: None),
        evaluate=lambda _: state,
        wait_for_function=lambda _: None,
    )
    views._scroll_to_older(page)
    return len(gestures)


@pytest.mark.parametrize("arrived", [view(32, 1172, pending=True), view(0, 1125)])
def test_one_gesture_is_all_when_it_reaches_the_top(arrived):
    # The second case is a Console that does not load: no further gesture may help it.
    assert scroll(BOTTOM, arrived) == 1


def test_a_gesture_that_new_messages_cut_short_is_continued():
    assert scroll(BOTTOM, view(1742, 1125), view(32, 2835, pending=True)) == 2


@pytest.mark.parametrize(
    ("positions", "problem"),
    [
        ((BOTTOM, view(2867, 0)), "pulled the view back"),
        ((BOTTOM, view(79, 1046)), "do not explain"),
        ((BOTTOM, view(500, 704)), "do not explain"),
        ((BOTTOM, view(1742, 1125), view(1742, 1125)), "moved back"),
        ((BOTTOM, view(1742, 1125), view(2867, 0)), "moved back"),
        ((view(600, 525), view(79, 1125)), "away from the bottom"),
    ],
)
def test_a_view_that_does_not_stay_where_the_person_scrolled_fails(positions, problem):
    with pytest.raises(AssertionError, match=problem):
        scroll(*positions)
