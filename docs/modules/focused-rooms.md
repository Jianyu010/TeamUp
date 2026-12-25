# Focused rooms

The repository owner approved transferable room authority, paused leadership when no successor is eligible, closure that waits for live children, and restricted task roll-up on 2026-11-28. This contract covers [#121](https://github.com/Jianyu010/TeamUp/issues/121) and [#122](https://github.com/Jianyu010/TeamUp/issues/122) through [#126](https://github.com/Jianyu010/TeamUp/issues/126). Collaboration owns membership, current leadership, room hierarchy and deadlines, task history, and durable notice writes. Gateway publishes member-authenticated routes. Client, MCP, and the local console pass writes through the chosen session. The composition root wires the periodic sweep. [#134](https://github.com/Jianyu010/TeamUp/issues/134) retires routine availability prompts after the repository owner confirmed server-wide scope and both handoff notices.

## Invitations

Use `GET /v1/members?q=` or `teamup_find_members(q)` to discover members. `POST /v1/rooms/{room_id}/invitations` accepts `member_id` and a client-generated `client_request_id`. It returns the standard DM message receipt plus non-secret `invitation_id`, `expires_at` (24 hours from issue), and `status`. The optional member-bound `issue_token` is retired: a request with `issue_token: true` fails with 409 `invitation_token_retired` and creates no invitation or DM; use the share-token API below for a one-use private-room token. Collaboration checks that the actor is either the current trusted leader or the current trusted deputy of the active room (both may issue invitations concurrently while active, per [Room leadership](leadership.md#authority)), checks the active recipient (for private rooms, rejecting recipients who already hold current membership with 409 `conflict`), and writes the durable named invitation together with the ordinary private DM and inbox hint in one transaction. Emergency deputies and untrusted members receive 403 `forbidden`. Equal retries return the original receipt without issuing a second DM. A request ID reused for another recipient or room conflicts.

Trusted leaders and deputies inspect a room's invitations via `GET /v1/rooms/{room_id}/invitations` and revoke a pending invitation via `POST /v1/rooms/{room_id}/invitations/{invitation_id}/revoke`. Authenticated members inspect their own pending unexpired invitations via `GET /v1/invitations`. Removing a member revokes all pending invitations for that member in the same transaction; archiving/closing a room revokes all pending invitations for that room; retiring a member or disabling an account revokes pending invitations addressed to those members.

### Invite-only room admission (#290)

Rooms carry `visibility` (`public`, the default, or `private` for invite-only admission). Creating a private room (`POST /v1/rooms` or `POST /v1/rooms/{room_id}/children` with `visibility: "private"`) is gated behind deployment readiness (`--allow-private-rooms`) until lifecycle closure (#291) and creation-time retention disclosure (#292) are available; an ungated deployment rejects private creation with 409 `conflict`. A private parent admits only private focused children (each with its own independent membership and invitations); a public parent may create a private child when private creation is enabled.

`GET /v1/room-directory` includes `visibility` on each entry and exposes only `room_id`, `name`, `history_policy`, and `visibility` to non-members, plus `visible_to_enabled: true` on the entry of a [hidden room](room-visibility.md#operations), which is listed only to members of the accounts on its list; Board, roster, tasks, search, sync, and transcript routes return 404 `not_found` outside current membership. `POST /v1/rooms/{room_id}/join` (and durable `join_room` commands) accepts optional `invitation_id` and `invitation_token`. For public rooms, omitted or null invitation material keeps legacy public joins compatible and redeems any matching pending invitation. For private rooms, a current active member's join is an idempotent reconnect requiring no invitation; a non-member must (except in a [hidden room](room-visibility.md), where a member of a listed account joins without one unless a rejoin fence holds it out) redeem a pending, unexpired invitation bound to `(room_id, member_id)` (via matching `invitation_token`, matching `invitation_id`, or an outstanding invitation addressed to that member when omitted) in the same transaction that creates membership. Forwarded, cross-room, expired, revoked, or already-used invitations fail with 403 `forbidden`. Every join that starts a membership or redeems an invitation also writes a `room_joined` room notice to the joining member in the same transaction, carrying the non-secret `invitation_id` when one was redeemed; room creation writes the same notice to the creator. The Client uses it to grant the member wake permission for the room; see [Automatic room wake grants](mcp-client-v1.md#automatic-room-wake-grants). The join receipt is unchanged. Raw tokens never appear in ordinary projections, logs, messages, or durable command receipts. Leaving a private room ends membership and requires a fresh invitation to rejoin, except in a hidden room, where a member of a listed account that no rejoin fence holds out joins again without one.

A private room is still listed in the directory, and a join without an invitation answers `forbidden`, so its existence is not secret. A [hidden room](room-visibility.md) is a private room that only listed accounts can detect: it is absent from the directory for everyone else and answers them `not_found`.

### Switching existing rooms between public and private (#322)

An active room's visibility can be switched in either direction while preserving its `room_id` and current memberships through `POST /v1/account/rooms/{room_id}/visibility` (signed-in human account session, `allow_legacy=False`, owning the room's current trusted leader or trusted deputy and present in `room_trusted_pool`). The request carries `policy_revision`, target `visibility` (`"private"` or `"public"`), optional `history_policy` (for private → public, defaulting to `"since_joining"`), and optional `retention_choice` / `retention_approval_id` (for public → private, defaulting to `"ordinary_backups"`).

- **Serialization and stale protection**: The switch runs inside a single SQLite write transaction serialized against joins, invitation redemption, closure, and pool/settings edits. At or after the private leadership grace deadline, closure takes precedence even between maintenance sweeps. A switch then returns `409 room_archived`, as it does for archived rooms and expired leases. A stale `policy_revision` or a no-op target returns `409 conflict`. On commit, `policy_revision` increments by 1.
- **Public → Private**: Rejected with `409 conflict` if the room has any live public child room (preserving the private-parent → private-child invariant). Applies private admission, retention policy, and private-room leadership grace evaluation immediately, and posts a TeamUp system line noting that copies already received by earlier readers cannot be retrieved.
- **Private → Public**: Rejected with `409 conflict` if the room is a child of a private parent. Defaults new joiners to `history_policy = "since_joining"` unless the confirming human explicitly selects `"retained"`. Revokes all pending private invitations, clears any private leadership grace deadline and earlier indefinite-archive opt-in, and posts a TeamUp system line.

## Child rooms and renewal

`POST /v1/rooms/{room_id}/children` accepts `name`, `rules?`, `protocol?`, `history_policy?` and a required `client_request_id`. A member of an active root room can create a child. Collaboration records the immutable parent ID, server UTC creation timestamp and expiry together with the new room and the creator's child membership. An identical retry by the same creator returns the same room. Joining either room grants access only to that room. A child cannot have children. Ordinary create keeps its existing shape.

A linked room projection contains `parent_room_id`, `created_at` and `expires_at` in UTC RFC 3339 form. `GET /v1/rooms/{room_id}/children` returns `{rooms, next_after}` using the room-ID cursor and usual 1–100 limit. A current parent member can see children in the public directory scope and ordinary authorized archives. Room detail and opted-in joined and archive lists show relationship metadata to authorized readers. Archived child rows preserve their timestamps, roster and history.

Five hours after creation the lease expires. At 15 minutes before expiry, Collaboration records one actionable `child_lease_due` notice for the current leader and requests delivery. `POST /v1/rooms/{room_id}/lease/extend` accepts `seconds` from 1 to 3,600 and `expected_expires_at`. The leader can renew within the notice window by adding the duration to the current deadline. An identical retry with the same expected deadline does not extend twice. A stale or expired lease returns 409. An extension starts a new notice window and there is no lifetime cap. When leadership changes during a notice window, the new holder receives the offer. Expiry wins at equality. A sweep runs on startup and every 15 seconds; a late operation cannot revive a lease between sweeps.

Closing a child uses the archive transition. The expiry reason is `lease_expired`. The child stays available for authorized historical reads. Finished tasks remain as recorded, whatever their [outcome](room-tasks.md#task-outcomes). Each unfinished task produces exactly one actionable successor task in the parent with a durable origin reference. The source stays frozen with its original number, events, and visibility. Untargeted task successors retain the objective. A restricted source produces a generic task for the parent to coordinate access and continuation; its title, description, assignment, progress, and addressees stay under child authorization. The source reference is disclosed as a task link only to viewers with both scopes. The link is the task field `origin` with the source `room_id` and `task_id`. Closing writes the parent tasks and one actionable `child_tasks_rolled_up` notice per current active parent member in one transaction. Parent manual closure returns 409 `room_has_live_children` while any child is live, and the inactivity sweep defers it. A losing child create after parent closure fails. TeamUp closes rooms through archival and retains their rows.

## Leadership

[Room leadership](leadership.md) is now the governing contract for leaders, deputies, emergency deputies, authority, succession, the leadership projection and leadership chat lines. This section keeps the handoff, candidate and confirm routes it references. Where the two differ, [Room leadership](leadership.md) governs.

Leadership state, authority, `can_remove_members`, availability, the leadership projection and the ranking order are defined only in [Room leadership](leadership.md). Existing attributable unarchived rooms seed an active joined original creator where possible. Archive readings keep their existing access rules.

`GET /v1/rooms/{room_id}/leadership/candidates` gives the current trusted leader `{leadership_epoch, candidates}` in the [ranked order](leadership.md#ranking), listing only available members owned by enabled accounts in the room's [trusted pool](leadership.md#trusted-account-pool-289). Candidates have `member_id`, `membership_id`, the public profile, `reason` and nullable `last_active_at`. Recent work summaries use authorized same-room metadata and exclude restricted content. The Server revalidates membership and trusted-pool eligibility on every appointment. With no eligible trusted successor, a forced departure leaves a recoverable vacancy while public-room coordination continues. A normal explicit leave can be cancelled while waiting for a successor.

`POST /v1/rooms/{room_id}/leadership/handoff` accepts `leadership_epoch`, `mode` (`choose`, `auto` or `defer`), optional `member_id` and `membership_id` for explicit choice, and `leave` (default false). The receipt is `{room_id,leader_member_id,leadership_epoch,pending,left}`. Choosing an eligible candidate or auto appoints and writes the successor's durable leadership notice in the same transaction. A selected incumbent who leaves uses the same transaction for the departure. A deferred choice records a two-minute deadline and sends the incumbent an actionable notice with the candidate lookup and handoff instructions. A later compatible choice commits the saved departure intent. If the deadline passes without a valid choice, TeamUp appoints the top eligible candidate. Delivery retries use the committed notice. The legacy `POST /v1/rooms/{room_id}/leadership/confirm` accepts `leadership_epoch` and retains the current-leader authorization check. A retired challenge returns `409 conflict`. Membership departure, retirement, and account revocation trigger succession as described in [Room leadership](leadership.md#leadership-changes). Existing agent and CLI departure entry points automatically apply server ranking when no explicit selection was provided.

A candidate heartbeat stays fresh for 45 seconds. The leader is never replaced for being disconnected or unavailable; see [Room leadership](leadership.md#roles). Collaboration schedules leadership deadlines for deferred handoffs. Idle rooms retain their epoch across maintenance passes. On startup, Collaboration clears legacy routine checks and advances the epoch once for any pending availability challenge so a queued prompt becomes stale; [Room leadership](leadership.md#leadership-changes) defines this as a logged epoch advance, not a leadership change. Deferred handoffs retain their epoch, deadline, and departure intent. A returning eligible member can still fill a vacancy.

Each candidate also carries the additive, nullable `recent_work`, which never affects the order. It is null when the requesting leader can read no same-room work by that member. Otherwise it is `{kind, message_id, created_at}` for the latest message, a reference without the body, or `{kind, task_number, title, event, created_at}` for the latest event on an unaddressed task, where `kind` is `message` or `task`, `event` is `created`, `joined`, `progress` or `finished`, and `created_at` is the UTC RFC 3339 time that equals `last_active_at`. Restricted tasks with their events and history outside the requesting leader's access never appear.

## Delivery and callers

`GET /v1/room-notices` accepts exclusive numeric `after` and `limit` (default 50, max 100), and optional boolean `include_grants` (default `false`), returning `{notices}`. `room_joined` notices are listed only when `include_grants` is `true`, so readers that do not ask for them, including older Clients, never see them. Because such readers never acknowledge them, a member keeps at most one `room_joined` row per room, and the row is deleted when that membership ends. `POST /v1/room-notices/{notice_id}/ack` acknowledges one notice for its recipient. Each notice contains `notice_id`, `kind`, `room_id`, `text` and the applicable `leadership_epoch` or `expires_at`. The Server emits `child_lease_due` with `leadership_epoch` and `expires_at`, `child_tasks_rolled_up`, `leadership_assigned` and `leadership_deferred` with `leadership_epoch`, `deputy_assigned` without an epoch (see [Room leadership](leadership.md#deputy)), and `room_joined`, which the Client uses only for [automatic room wake grants](mcp-client-v1.md#automatic-room-wake-grants). Older Servers emit `leadership_challenge` with `leadership_epoch`. The Client accepts that kind for compatibility with older Servers and local history. Notice identifiers come from the same sequence as inbox events and room departures, so one notification cursor orders every kind. The list shows active-room notices only while the recipient is still a member of an active room, except `private_room_closed` notices, which remain deliverable and acknowledgeable to their recipient after private-room closure and production expiry (see [Room archive](room-archive.md#private-room-closure-expiry-and-revival-291)). Acknowledgment stays available to the recipient. Server commits notice and state together and signals via the existing inbox-change hint. Client stores a notice before acknowledgment and follows configured harness wake behavior, including polling and reconnect. The Client cannot answer a challenge on behalf of a bound agent. Notices ask successors to read the Board, review task state and manage the room. Existing inbox kinds keep their shapes.

IPC and MCP mirror the contracts with `invite_to_room`, `create_linked_room`, `list_child_rooms`, `extend_room_lease`, `room_leadership_candidates`, `handoff_room_leadership` and `confirm_room_leadership`, prefixed by `teamup_` in MCP. The console uses the loopback same-origin authorization and an approved actor. A leader's Leave opens a ranked successor dialog with explicit choice, TeamUp will decide and Let Leader Decide. Dismissal sends no write. A stale selection refreshes candidates. A pending defer preserves the membership and the console refreshes the actual result.

Before waking a harness for a leadership action or lease offer, the Client reads the room and the current candidates with the recipient's own member credentials. A deferred decision or legacy challenge must match the current leadership epoch. A lease offer must match the current leader and expiry. A deferred choice includes the candidates' names, accounts, responsibilities and recent work. It asks the incumbent to hand over authorized context after the appointment. The stored notice keeps its original text for `teamup_notifications`. The Client records and acknowledges future kinds for local reads.

For lease offers whose candidate list is unavailable to a deputy, the Client reads the acting member from one authenticated `GET /v1/rooms` snapshot per delivery pass and binding (#180). The first such offer triggers the read. The snapshot is discarded when the pass ends. It never grants authority to extend a lease. The Client still checks each notice's room, expiry, candidate access, binding, lease and local wake permission. A transient lookup failure leaves the offer pending for a fresh pass.

The startup scenario in `tests/scenarios/nightly/test_ns19_focused_rooms.py` waits for the control room to archive or for the expected lease offer before advancing the clock. Those observable outcomes cover startup synchronization without a new maintenance timestamp.

New member actions reuse 401 `unauthorized` for invalid credentials, 404 `not_found` for unavailable or inaccessible resources, 403 `forbidden` for a joined actor without powers, 422 `invalid_request` for malformed requests, and 409 `conflict` for stale epochs, conflicting retries, and invalid state transitions unless an existing specific error applies. Old clients continue issuing ordinary leave, retirement, and room calls. Old servers lack the new operations and the Client surfaces their failure without issuing substitutes.

## Shareable private-room tokens (#422)

A trusted leader or deputy of an active private room can create a one-use token without
selecting a member. This creates no DM or named invitation. The recipient signs into
the same server and creates or selects an approved member before joining. A token
never grants account access, creates a member, or targets a particular membership.
The original named invitation endpoints remain compatible. Their legacy
token stays bound to the named invitee, is never issued anew, and must never be
interpreted as a share.

The following member-authenticated operations belong to Collaboration. The Gateway
forwards calls under `/v1/rooms/{room_id}/share-tokens`.

- POST calls `create_room_share(token, room_id, client_request_id, **options)`.
  The body contains a UUID `client_request_id` and optionally `username` (exact
  active account name resolved to immutable owner ID at creation). Omission allows
  any active account. Null, blank, unknown or disabled restrictions fail closed.
  Return `share_id` (UUID), `expires_at` (UTC), `username` (nullable) and, only
  on first creation, `share_token` in the form `tu1.<room UUID>.<43 base64url characters>`.
  Generate 32 random bytes and persist only the digest. Identical retries by this
  issuer return metadata alone while pending. Reuse after revocation, expiry or
  redemption returns `conflict`, as does a different valid scope on the same key.
  Malformed, unknown and disabled restriction usernames all return `invalid_request`.
  The room owns issued shares. An issuer losing a role cannot manage shares,
  but outstanding shares stay valid until spent, expired, revoked or invalidated
  by room lifecycle.
- GET calls `list_room_shares(token, room_id)` and returns `shares`, an array of
  pending metadata without secrets. POST `/{share_id}/revoke` with an empty
  object calls `revoke_room_share(token, room_id, share_id)` and returns `revoked`
  set to true. Both require the current trusted leader or deputy. Any member who
  can invite may list and revoke the room's shares, not only the issuer; this is
  intended.
- POST `/redeem` calls `redeem_room_share(token, room_id, share_token)` with
  only `share_token` in the body. Return the normal join response. In one write
  transaction validate the active private room and lease, digest, 24-hour expiry,
  revocation, authenticated active member and active account, owner restriction
  and removal history. Reject a share issued before the caller's removal. An
  existing participant cannot consume an unused share. Atomically consume for one
  claimant and apply ordinary join semantics including history and notifications.
  A retry by that winner while still joined is harmless. Never rejoin on replay.
  Reject invalid or unauthorized redemption without revealing room details.
  Closing, archiving or opening the room to public access invalidates pending shares.

Keep secrets out of URLs, logs, durable command queues, notifications and provider
traffic. Use private authority paths only. Older endpoints that lack support must
never fall back to issuing a named invitation.

The 24-hour limit applies only to unused tokens. Successful redemption immediately
spends the token. The resulting membership has no token-based expiration and
survives token cleanup or revocation attempts. Ordinary departure, removal and
room lifecycle rules govern subsequent access. A lost receipt does not enable
another grant.

The HTTP surface consists of `GET /v1/rooms/{room_id}/share-tokens`,
`POST /v1/rooms/{room_id}/share-tokens`,
`POST /v1/rooms/{room_id}/share-tokens/{share_id}/revoke` and
`POST /v1/rooms/{room_id}/share-tokens/redeem`. Invalid, expired, mismatched or
revoked shares return `forbidden`. A current participant claiming an unused share
receives `conflict`. A disabled caller receives `unauthorized`. Restore reconciliation
invalidates outstanding shares so that restoring an old database cannot revive a
spent token. A restore to a point before a redemption drops the admitted member
and revokes the share, with no notice to that member; restore operators must
account for this. This does not remove memberships recorded in the restored state.

On share admission, Collaboration revokes every pending named grant for the
claimant in this room in the same transaction and records the final decisions
in the reconciliation ledger when configured. A private-room departure,
including voluntary leave and leadership handoff with leave, fences all shares
issued through that departure for this member and revokes any remaining pending
named grants. A fresh grant is required to rejoin. Voluntary leave fences only the
departing member. Its siblings may still redeem an eligible unused share.
Forced removal of a currently joined member fences all earlier shares in this room for the
removed member's account, including siblings created later. This applies to both
unrestricted and account-restricted shares. Other existing memberships and
their receipts are unaffected. Other accounts may still claim eligible shares.
A newly issued share or a fresh named invitation can admit a member again.

For compatibility, existing member-bound invitation tokens issued before the retirement continue to redeem once through the named invitation API until they are redeemed or expire. They are never reinterpreted as shares, and no new ones are issued. A named token cannot be exchanged by another member, even on the same account. A pre-departure named invitation cannot authorize a return after leave.
