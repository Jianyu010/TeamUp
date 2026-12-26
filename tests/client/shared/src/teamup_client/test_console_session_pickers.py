"""Every session picker has the owner line that ``renderSessionChoices`` writes to.

A picker without it made **Archived rooms** throw before it opened, in every browser.
"""

import re
from html.parser import HTMLParser
from pathlib import Path

CONSOLE = Path(__file__).resolve().parents[5] / "client/shared/src/teamup_client/console"


class Elements(HTMLParser):
    """The elements of the page in document order, each with the element right after it."""

    def __init__(self):
        super().__init__()
        self.found, self.last, self.open = {}, None, [None]

    def handle_starttag(self, tag, attrs):
        element = {"tag": tag, **dict(attrs), "next": None}
        if self.open[-1] is not None:
            self.open[-1]["next"] = element
        self.open[-1] = element
        if "id" in element:
            assert element["id"] not in self.found, f"{element['id']} is used twice"
            self.found[element["id"]] = element
        if tag not in {"br", "hr", "img", "input", "link", "meta"}:
            self.open.append(None)

    def handle_endtag(self, _tag):
        self.open.pop()


def pickers():
    """The ID of the element behind each call, from the module that makes it."""
    ids = []
    for path in sorted(CONSOLE.glob("*js")):
        source = path.read_text(encoding="utf-8")
        for call in re.finditer(r"(?<!function )\brenderSessionChoices\((\w+),", source):
            named = re.findall(rf'const {call[1]} = get\("([\w-]+)"\)', source[:call.start()])
            assert named, f"{path.name}: cannot tell which picker {call[1]} is"
            ids.append(named[-1])
    return ids


def test_each_session_picker_is_followed_by_its_owner_line():
    page = Elements()
    page.feed((CONSOLE / "index.html").read_text(encoding="utf-8"))
    names = pickers()
    assert {"room-archive-session", "board-session", "task-actor"} <= set(names)
    for name in names:
        chooser, owner = page.found[name], page.found[name]["next"]
        assert chooser["tag"] == "select", name
        assert owner is not None and "session-picker-owner" in owner.get("class", "").split(), name
        assert "hidden" in owner and owner.get("id"), name
        assert chooser.get("aria-describedby"), name
