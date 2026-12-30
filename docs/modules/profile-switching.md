# Switching connection profiles in the desktop window (#575)

**Status:** contract for [#575](https://github.com/Jianyu010/TeamUp/issues/575), macOS app and Windows (WSL2) app.
It replaces the relaunch that followed every selection since [#359](client-console.md#settings-and-connection-profiles-359).
The native Windows shell shows several Clients at once, publishes no connection types and keeps its relaunch.

**Changed by [One Client on a device](one-client-per-device.md).** A switch now stops the Client of the connection that was shown, and the native Windows shell shows one Client. Where the two pages disagree, the new page wins.

## Use case

A person with two saved connections chooses the other one in Settings. Today the app quits and starts again. With this
contract the same window moves to the other Workspace, and stays where it is when the other one cannot be opened.
Agents notice nothing.

## Design

Every profile already has its own Client process, socket, sign-in and bindings, and that Client already keeps running
when the app quits. So nothing about a Client changes. **Only the window moves, and only between whole pages:**

With [One Client on a device](one-client-per-device.md) the Client of the shown profile is asked to stop before the window moves, so it no longer keeps running, and the Client of the other connection is started. The views, the origins and the fences below are unchanged.

- The desktop host keeps one **view** for each profile it opened in this run. A view owns everything the host knows about
  that profile: the Client endpoint and its launch attempts, the reason of a failed launch, an update stop that was not
  confirmed, the desktop login (Keychain item, grant, retry), the connection state and pending connection action, and the
  Admin window with its own browser partition.
- A view has its own **page origin**, derived from the path of the profile file. The original profile keeps
  `teamup://console`. Another profile has `teamup://console-<16 hex digits of the SHA-256 of its path>`. Renaming a
  connection keeps its path, so it keeps its view.
- Exactly one view is **shown**. Switching loads the page again from the new view's origin, so no renderer state,
  timer, draft, cached room or open dialog survives.

### Owners

| State | Owner | Written by |
| --- | --- | --- |
| Saved connections and which one is selected | The settings bridge (`client/shared/desktop/settings.cjs`), in its catalog | Its serial queue |
| Which view is shown, the origins, routing by origin | `client/shared/desktop/views.cjs` | `show`, called by the settings bridge when it commits |
| Endpoint, startup reason, update stop, login, connection action, Admin window | The view of that profile, made by the platform's `main.cjs` | That view |
| Menu items, startup text, password sheet, the window itself | The host | The shown view only |
| Sign-in, bindings, agent IPC, offline cache | The profile's own Client | Unchanged |

## Selecting a connection

`select`, and `save` once its profile is saved, run in three steps:

1. **Check.** The record must exist and be a native connection. Nothing is written.
2. **Open.** If the window cannot move now, the selection ends here and no Client is started. Otherwise the host runs the profile's launcher, which attaches to its running Client or starts one. The window still
   shows the previous Workspace, which works as before. This step is outside the settings queue. If a
   [change of the profile's connection](client-console.md#changing-a-workspaces-connection-577) is still unsettled, it is
   settled first.
3. **Commit.** In the queue again, one uninterrupted check decides: is this still the latest selection, is the page that
   asked still there, and can the window move now? From that check until the new view is shown the window is **moving**.
   The catalog is written, the view is shown, and the answer is `{"state":"switching"}`. The page that asked is replaced.

The selected profile's own sign-in and connection states (sign-in form, **Connecting**, SSH errors, the
[failure classes](client-console.md#fixed-codes)) appear after the commit, on that profile's page, as after a start of
the app. An unreachable Server or a required sign-in is therefore not a failed selection. A profile without a usable
local Client is. One kind of profile needs its Server for that: a Client with an enrollment key instead of an account
reports no Console before it has connected. While its Server cannot be reached, selecting it fails.

| Outcome | Answer | Window and catalog |
| --- | --- | --- |
| Opened | `{"state":"switching"}` | New view, new selection |
| Already shown | `{"state":"current"}` | Unchanged. A pending selection is withdrawn |
| The Client could not be started or reached | `{"error":"client_startup_failed"}`, or `socket_path_too_long`, `home_unknown`, `runtime_missing`, a code of the [personal Server](personal-server.md#lease) ([#858](client-console.md#why-the-client-could-not-start-858)) | With [One Client on a device](one-client-per-device.md) the previous Client is started again and the window stays; see that page. |
| A change of its connection is unsettled and its outcome is still not known (#577) | `{"error":"change_unconfirmed"}` | Unchanged |
| The file of a named connection is gone | `{"error":"profile_missing"}` | Unchanged |
| A later choice took its place, or it was withdrawn | `{"error":"superseded"}` | Set by the later choice |
| An update is being prepared, a password sheet is open, or the window is already moving | `{"error":"switching"}` | Unchanged |
| The catalog cannot be written | HTTP 503 `unavailable` | Unchanged |

- **The latest choice wins.** A second `select` does not wait for the first and is not refused. The Client that an
  earlier choice started keeps running, like any Client the app started. A profile that is still being opened is not
  launched twice.
- **Withdrawing.** `{"op":"cancel"}` answers `{"state":"cancelled"}`. Every settings operation other than `list`,
  `alternatives` and `connection` also withdraws a pending selection. Both take effect when the request arrives, not when the queue
  reaches it. The host withdraws it too when the window closes or its page is loaded again, which it learns from the
  window's own events. So a window never moves because of a choice that is no longer on screen. While the window is
  moving, `cancel` answers `{"error":"switching"}`: it is too late.
- **`save`** of the shown connection without a changed field stores the name and answers `{"state":"current"}`; its page
  stays. Any other save writes the record first and then opens it. If it cannot be opened, the record stays in the list,
  and the answer has `"saved": true` and its `id` beside the error, so that trying again selects that record instead of
  saving a second one.
- Every write of the catalog leaves `active` naming a record that exists. When a saved record takes the place of the
  selected one, the same write moves `active` to it.
- **No previous Workspace.** Removing the shown connection, or saving it again after its file was gone, leaves nothing
  to stay on. The host then shows the new view at once and its page reports a failed launch
  ([startup recovery](client-console.md#client-startup-recovery)).
- The original connection may be absent. Selecting it shows the first-run screen.
- A restart opens the catalog's selection: the last one that was committed.
- **The same profile again.** After a completed change of its connection the host replaces the view of the shown profile
  by a new one with the same origin and loads its page again (`renew` in `views.cjs`).

## Fences

1. **By origin.** The host routes each request to the view of the page that sent it. The page's origin decides, never
   "the view shown now". Electron does not keep two `teamup:` origins apart by itself, so two checks do: the page's
   content security policy allows connections to its own origin only, and the host refuses every route that is not a page
   asset unless the initiator's origin equals the origin that is asked.
2. **Only the shown view is served.** A request from any other origin, assets included, is refused with HTTP 409
   `profile_not_shown` before a Client is asked, so nothing is sent. If the window itself asks for a page that is not
   shown, for example because **Reload** was chosen during a switch, the host loads the shown view. An interrupted page
   load is not an error. The history of the window is cleared after a switch.
3. **Pending requests finish where they started.** A read or write that a Client already has goes on in that Client. Its
   answer belongs to a page that no longer exists. As at any other reload, a write whose answer was lost may have taken
   effect; its Workspace shows that on return.
4. **Settings.** An operation that waited in the queue while the view changed is refused with `switching`. So
   **Forget Saved Credentials** chosen for one profile cannot act on another.
5. **A view that is not shown is silent.** It changes no menu, startup text or window, opens no dialog, sheet or Admin
   window, and starts no Client on its own.
6. **Login.** A view's login only knows its own Keychain item and endpoint. Automatic sign-in is possible only while the
   view is shown, whatever asks for it: a late Workspace answer or a finished **Disconnect** cannot start it. Showing a
   view allows it, leaving ends a pending one. A choice that never took effect therefore reads no Keychain item and sends
   no password. A revoked or forgotten sign-in blocks automatic sign-in for its own profile only.
7. **Admin.** Leaving a view closes its Admin window. Each view's Admin window has its own in-memory partition. An Admin
   session that arrives late, or an **Open Admin** that was under way, opens nothing.
8. **Change Password.** The window does not move while the sheet is open, and the sheet does not open while it moves.
9. **Connection menu.** It shows and changes the shown view. A pending **Disconnect** finishes in its own Client.

**Coming back.** Showing a profile again runs its launcher again, which starts its Client (it ended when the person
switched away) and attaches to it: the same profile, sign-in, bindings and agent sessions.

**Agents.** No step changes the previous profile's files. With [One Client on a device](one-client-per-device.md) the
switch asks the previous profile's Client to stop once it has finished what it accepted; until then it keeps receiving
events and waking its sessions, and afterwards they are offline until the person switches back. **Prepare for Update** stops the Client
of the shown profile and every listed Client with a [personal Server](personal-server.md#updates), which the app starts again.

## What the person sees

- Settings says **Opening “Work”… This window stays on “Home” until it is ready.** The other connections stay
  selectable, and choosing one replaces the first choice. Closing Settings withdraws it. The warning before the
  switch is [open: repository owner](one-client-per-device.md#open-repository-owner).
- **Save & connect** says **Checking and opening “Work”… This window stays on “Home” until it is ready.** The form waits
  for its answer. Closing Settings, with **×** or Escape, withdraws the opening. The connection may still be saved.
- On success the window shows the other Workspace, its sign-in form or its connection problem.
- On failure Settings names the connection and the reason, and the previous Workspace is still there behind it. A
  connection that was saved but not opened is in the list.
- The [saved SSH connection offer](client-console.md#the-saved-ssh-connection-offer) works the same way, has a **Cancel**
  button while it opens, and reports a failure in its own line. When the notice disappears, its pending choice is
  withdrawn.

## Compatibility

Apart from the note of [Prepare for Update](personal-server.md#updates) (`restart`, which an older app keeps and ignores), no profile file, catalog field, Client route or Server route changes. App, page and launcher ship together. The Client
runtime can be older: it sees the same launcher and requests as after a relaunch. An older app reads the catalog as
before. A bridge without a view host (native Windows) keeps `switching` followed by a relaunch.

## Verification

- `views.test.cjs`, `settings.test.cjs`, `profile-switch-hosts.test.cjs` (both `main.cjs` files against a stand-in
  Electron): rapid selection, failed selection, late answers, waiting settings operations, login, Admin, password and
  connection menu fences, coming back.
- `console-settings.test.mjs`: the texts, replacing and withdrawing a choice.
- Nightly NS-54A (macOS) and NS-54B (WSL): to a [personal Server](personal-server.md) and away from it. The move starts
  its Client and Server, which stay while another profile is shown and end together.
- Nightly NS-55A–G: the window at a personal Server that refuses to start or to prove itself. It names the reason, says
  that the data is still there, shows no empty lists, and recovers on the same page after the repair. G: a slow Server is shown as starting.
- Nightly NS-49A (macOS) and NS-49B (WSL) and weekly NP-30: the real host modules, launcher, two or more real Clients and Servers, and the real page
  in Chromium, with an agent on each profile. See the [scenario catalog](../../tests/scenarios/README.md).
- The macOS app by hand on temporary profiles. The Windows (WSL2) host runs in the stand-in tests; the switch in a real
  Windows window is not covered by CI.
