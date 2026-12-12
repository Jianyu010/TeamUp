"""Run the shared desktop renderer in Chromium with a loopback bridge."""

import mimetypes
from urllib.parse import urlsplit

from tests.scenarios._stack import ROOT

ASSETS = ROOT / "client/shared/src/teamup_client/console"
DESKTOP_CHECK = b'const desktop = location.protocol === "teamup:";'


def desktop_route(page, origin, bridge):
    def handle(route):
        url = urlsplit(route.request.url)
        if url.path.startswith("/api/"):
            bridge(route, url)
            return
        name = url.path.removeprefix("/") or "index.html"
        path = ASSETS / name
        if "/" in name or not path.is_file():
            route.abort()
            return
        content_type = (
            "text/javascript"
            if name.endswith((".js", ".mjs"))
            else mimetypes.guess_type(name)[0]
        )
        body = path.read_bytes()
        if name == "console.js":
            # Chromium lacks Electron's teamup: scheme. Exercise the same desktop code.
            assert DESKTOP_CHECK in body
            body = body.replace(DESKTOP_CHECK, b"const desktop = true;", 1)
        route.fulfill(status=200, content_type=content_type, body=body)

    page.route(origin + "/**", handle)


def room_card(page, room):
    return page.locator(f'#rooms button[data-room="{room}"]')


def view_on_next_frame(card, *, entering=False):
    """Read the DOM at the first paint opportunity after the room gesture."""
    return card.evaluate(
        """async (card, entering) => {
          const room = card.dataset.room;
          // Workspace polling can replace a card between locator resolution and this callback.
          const current = document.querySelector('#rooms button[data-room="' + CSS.escape(room) + '"]');
          if (!current) throw new Error("Room card disappeared: " + room);
          const started = performance.now();
          if (entering) current.dispatchEvent(new KeyboardEvent("keydown", {key: "Enter", bubbles: true}));
          else current.click();
          return new Promise(resolve => requestAnimationFrame(() => {
            resolve({
              milliseconds: performance.now() - started,
              displayedRoom: document.querySelector("#room-id").value,
              page: document.querySelector("#stage").dataset.page,
              connection: document.querySelector("#connection").textContent,
              messages: Array.from(document.querySelectorAll("#messages .message-content > p"),
                text => text.textContent.split("\\n", 1)[0]).join("\\n"),
              messageCount: document.querySelector("#messages").childElementCount,
              members: Object.fromEntries(Array.from(document.querySelectorAll("#roster .member-row"),
                row => [row.dataset.member, row.querySelector(".presence").dataset.presence])),
            });
          }));
        }""",
        entering,
    )


def message_anchor(page, reference=None, *, next_frame=False):
    return page.locator("#chat-scroll").evaluate(
        """async (scroll, {reference, nextFrame}) => {
          if (nextFrame) {
            await new Promise(resolve => requestAnimationFrame(() => requestAnimationFrame(resolve)));
          }
          const top = scroll.getBoundingClientRect().top;
          const rows = [...scroll.querySelectorAll("#messages > article")]
            .map(row => [row, row.querySelector(".message-title")?.textContent]);
          const entry = rows.find(([row, label]) => label &&
            (reference ? label === reference : row.getBoundingClientRect().bottom > top)
          );
          return entry ? [entry[1], entry[0].getBoundingClientRect().top - top] : null;
        }""",
        {"reference": reference, "nextFrame": next_frame},
    )
