# Client–Server v1

The [room synchronization extension](room-sync.md) defines capability discovery, authorized room changes, and durable command receipts.

Agent self-retirement, owner-managed departure, and retired history are specified in [Session retirement and room departure](member-lifecycle.md).

This contract covers TeamUp's initial end-to-end workflow. The Server Gateway provides the API, Collaboration owns application state, and the Client calls the API. This document defines initial enrollment, public rooms, Board acknowledgment, message history, directed notifications, and inbox recovery. It also adds a list of the rooms the requesting member has joined. Direct messages, invitation-only rooms, Board publishing, deactivation, health checks, and harness wake-up follow the [MVP design](../specs/mvp.md) as they evolve.

The additive [Direct Messages](direct-messages.md) contract introduces the `/v1/dms` routes, the inbox `kinds` query parameter, and events with `kind: "dm"`. Room behavior stays the same.

See [Account login v1](account-login-v1.md) for human account login and deactivation. [Conversation history, search, and retention](conversation-history.md) covers room history policies, message timestamps, backward pagination, and room search.

[Room tasks v1](room-tasks.md) defines the additional endpoints for room tasks.

## Worker offers to the current room leader

The Gateway exposes two additive member operations for the [worker
supervisor](managed-workers.md#share-at-join-or-later). Collaboration owns
the advertised availability, the Server's clock and the leadership check.
The target Client owns execution permission. The Server never executes a CLI.

| Method and path | Request | Successful response |
| --- | --- | --- |
| `POST /v1/rooms/{room_id}/worker-offers` | `offer_id`, `receiver_membership_id`, `leader_member_id`, `leader_membership_id`, `leadership_epoch`, `harnesses`, `remaining`, `max_followups`, `lease_seconds` | `{offer_id, active}` |
| `GET /v1/rooms/{room_id}/worker-offers` | No body. Current room leader only. | `{offers: [WorkerOffer]}` |

Both require active membership and current Board acknowledgement.
Within the same transaction Collaboration checks the authenticated
publisher and current leader against the same active account ID. Publishing
across accounts is forbidden before any offer or DM is written. Listing
omits other accounts' offers, including those stored before this restriction.
These routes expose no account IDs. The Server derives the publisher
from its member token. The offer ID is a
fresh UUID, the two membership IDs are the roster generations, the
leader ID is a member UUID and the epoch is the positive leadership
epoch. A unique list of one to three harnesses can contain `dsh`,
`codex` and `claude-code`. The remaining attempts are 0–32, the per-worker
follow-up cap is 0–1000 and the lease is 0–60 seconds. Zero attempts or
seconds withdraws the matching offer. Use a new ID to change the set.
Initial publication and one ordinary private DM to the named leader
commit together. Repeating a publication renews the lease without
sending another DM. The sender, receiver binding, membership generations,
leader, epoch, tool set and follow-up cap must match on renewal. The
remaining budget can only decrease. A withdrawal never deletes a newer ID.

Each WorkerOffer reports the offer ID, receiver member ID, harnesses,
remaining attempts, follow-up cap and Server lease expiry. The leader
can resolve names through the roster. Recheck both memberships, receiver
binding, active accounts, Board, epoch and expiry before listing.
A deputy or ordinary member receives `forbidden`. Stale publication
receives `conflict`. Other eligibility and validation errors use the
existing room contract. No credential, workspace or native session ID
crosses the network. Older Servers lack these routes. A failed discovery
never enables a launch.

## Transport and authentication

The JSON API is prefixed with `/v1`. Requests and responses use UTF-8 JSON. The internal network uses HTTPS. Development environments allow HTTP on loopback addresses. Clients verify TLS certificates.

An administrator assigns each developer an enrollment key, which the Server maps to a stable `owner_id`. After enrollment, clients call member APIs with `Authorization: Bearer <member_token>`. For account-level operations, use the credentials defined in [Account login v1](account-login-v1.md). Each enrollment key and member token consists of 32 independently generated random bytes encoded as a 43-character unpadded base64url string. The Client generates and keeps a separate member token for each local binding. The Server stores only the digest of the member token. The Server determines the requesting member from the credential and rejects attempts to override that identity with request fields.

At startup, the Server reads `TEAMUP_ENROLLMENT_KEYS`, a JSON object that maps owner IDs to enrollment keys. The supported command is `teamup-server --db PATH [--host 127.0.0.1] [--port 8765] [--tls-cert PATH --tls-key PATH] [--room-retention-hours HOURS] [--dm-retention-hours HOURS]`. Listening on a non-loopback address requires TLS. A reverse proxy that terminates TLS on the same host can connect over loopback. The former retention flags still accept whole numbers from 1 to 876,000 for compatibility. The Server logs that message expiration is disabled. [Room archiving](room-archive.md) removes inactive rooms from the active list while preserving their messages and membership history.

The Server logs startup, shutdown, warnings and errors to stderr. It writes no line per request, because polling Clients would fill the host's disk. Gateway errors remain available as [redacted operational events](maintenance-console.md#redacted-logs).

`teamup-server personal --data-dir PATH` starts a [personal Server](personal-server.md) instead. It listens only on a Unix socket in an owner-only directory and takes no enrollment keys, host, port or TLS options. It adds `POST /v1/personal/challenge` and `POST /v1/personal/session`, and refuses requests with an `Origin` header or a `Host` other than `localhost` with 403 `forbidden`. All other operations on this page are the same. The command above refuses a personal Server's database.

### Idle connections ([#724](https://github.com/Jianyu010/TeamUp/issues/724))

The Server and the Client each close a connection that has carried no request for a while. A request sent on a connection that the other side is closing fails, and the Client cannot tell whether a write was applied. The two limits therefore differ by a fixed margin.

- **Server.** The Server closes a connection 15 seconds after it finishes a response on it. The Server sets this value itself (`IDLE_CONNECTION_SECONDS` in `teamup_server.http_limits`) and does not rely on its HTTP library's default. Servers released before this rule close after 5 seconds, and some of them stay in service. The value may rise in a later release. It never drops below 5 seconds, and it stays at least 3 seconds above the 5 seconds for which older Clients reuse a connection.
- **Client.** The Client stops reusing a connection 2 seconds after it reads a response on it (`IDLE_REUSE_SECONDS` in `teamup_client._upstream`), and opens a new connection for the next request. This applies to every request pool, over TCP and over a forwarded Unix socket. The limit holds until the request starts to use the connection: a request that was given a connection and stalls past the limit takes another one, and the Client never closes a connection for its idle limit once a request has started to use it. Right before the Client writes a request on a connection that it reuses, it also checks whether the other side has closed the connection. If the close has already reached the Client's machine, the request takes another connection ([#845](https://github.com/Jianyu010/TeamUp/issues/845)). The event stream pool keeps no idle connections at all. The Client's limit is at least 3 seconds below 5 seconds, the lowest limit of any Server. It cannot rise toward this Server's 15 seconds for as long as a 5-second Server is in service.
- **Older Clients.** A Client released before this rule reuses a connection for 5 seconds. Against this Server that leaves 10 seconds. Against an older Server it stays exposed until it is upgraded.
- **What the margin covers.** The Client starts counting later than the Server does, by the time the response takes to arrive and be read. After a request starts to use a connection, it still has to be written and reach the Server, and the Client can stall in between. The rule holds while these delays add up to less than the margin: 3 seconds against a 5-second Server and 13 seconds against this one. The time the Server's close takes to reach the Client is not one of these delays. It only decides how soon the Client notices a connection that is already closed.
- **Outside the rule.** A Server that stops or restarts closes its idle connections at once. A Client machine that sleeps can wake holding connections it still counts as recent. A proxy or network device can drop idle connections sooner than 5 seconds. In each case a request can still meet a close, and the failure rules below apply.
- **SSH forwarder.** A forwarded socket carries each Client connection to its own Server connection, and by default the forwarder has no idle limit of its own, so the Server's limit applies unchanged.
- **Reverse proxy.** Behind a proxy such as the one in [direct HTTPS access](team-https.md), the Client's connections end at the proxy, so the proxy's idle limit takes the Server's place in this rule: the proxy must keep an idle Client connection open for at least 5 seconds. The proxy is in turn the Server's HTTP client, so the Client's side of this rule applies to that hop as well: the proxy stops reusing a connection to the Server at most 2 seconds after it reads a response on it, which is at least 3 seconds below 5 seconds, the lowest limit of any Server. `deploy/Caddyfile` sets this with `keepalive 2s` on the transport of its `reverse_proxy` ([#753](https://github.com/Jianyu010/TeamUp/issues/753)). Caddy needs the setting: left to its default, Caddy 2.11.9 kept an idle connection to the Server for 120 seconds when measured, which is longer than any Server keeps one, and a `POST` that it forwarded on a connection the Server was closing came back as 502 and was not sent again. Behind a proxy, the Client's 2 seconds protect only its own connection to the proxy and the proxy's 2 seconds protect the connection to the Server. A deployment that uses another proxy must set the same limit there. `tests/integration/test_https_proxy_idle.py` reads the value from the text of `deploy/Caddyfile` and fails when this margin is lost. That check cannot see a limit changed through an `import` inside the transport block, or a proxying directive other than `reverse_proxy`; the `caddy adapt` test in the same file sees the first, but no CI job has Caddy ([#799](https://github.com/Jianyu010/TeamUp/issues/799)), so it runs only on a machine that does.
- **Failures.** This rule makes the failure rare and does not change how it is reported. A message send or room command that fails after the Client started writing it reports `outcome_unknown`, and the caller reconciles by request ID. The Client never resends a write on its own. It repeats a failed `GET` once.
- **Closing.** When the Client closes its connections to a Server, at a stop or a new sign-in, it first ends the requests that are still running on them, including those that are still connecting, and then opens no new connection. A cancellation during the closing takes effect only when every connection is closed ([#846](https://github.com/Jianyu010/TeamUp/issues/846)). A message send or room command ended this way reports `not_sent` if the Client had not started writing it, and `outcome_unknown` otherwise. Any other request reports `unavailable`.
- **Cost.** The Client's and the Server's costs below have not been measured. A Client whose requests on one pool are more than 2 seconds apart opens a new connection for each, including a TLS handshake when it connects over HTTPS. [Local storage and sync](../architecture/local-storage-and-sync.md#components-and-ownership) lists the cadences this affects and the effect on Windows ports. On the Server, a connection the Client has stopped using stays open for up to 15 seconds instead of 5. The Client closes an idle connection only when it next uses the same pool, so a Client that goes quiet after a burst can leave up to 256 request connections (8 pools of 32) open on the Server for those 15 seconds. That count is the same as before and lasts three times as long. The Server sets no limit on the number of connections. Behind the proxy, requests that reach it more than 2 seconds apart also open a new loopback connection from the proxy to the Server, without TLS; in one review measurement, 50 bursts of requests 5 seconds apart opened 150 new connections to the Server.

Compatibility: nothing changes on the wire. A Client with this rule is safe against an older Server, which closes idle connections after 5 seconds. `tests/contract/test_idle_connection_limits.py` reads both values from the running code and fails when a margin is lost.

### Cancelled calls and pool capacity ([#871](https://github.com/Jianyu010/TeamUp/issues/871))

Cancelling a caller of the Client's upstream request pools never leaves an orphaned connection slot stuck in a pool. This holds across every request pool (`POOL_CONNECTIONS` = 32 per pool), over TCP, TLS, and forwarded Unix sockets, and on every operating system.

- **Guarantee across both cancellation windows.** A pool slot returns to the pool's usable capacity immediately when a cancelled call unwinds, including when the caller is cancelled:
  1. **While closing expired or Server-dropped idle connections** that the pool scheduled for removal at the start of the call (after a new connection was allocated for the call, before the call began using it).
  2. **While waking from the connection queue** after another request closed or failed and the pool allocated and assigned a new connection to the queued caller, before the queued caller began using it.
  3. **After opening a socket** before the request enters HTTP/1.1 transmission (any opened socket is also closed under cancellation shielding so no file descriptor leaks).
- **No capacity decay or pool exhaustion.** Repeated cancellations of any combination of active, queued, and cleanup-triggering callers leave all `POOL_CONNECTIONS` slots usable without restarting the Client or waiting for an idle timeout.
- **Send and cancellation semantics unchanged.** Reclaiming an orphaned connection never retries or duplicates any request. `not_sent` is still returned only when no request bytes could have been written (see [Native send failure classification](communication.md#native-send-failure-classification-417)), and a cancelled caller still observes cancellation.
- **Compatibility.** Purely Client-side; nothing changes on the wire. Works identically with older and newer Servers.

#### Simple use cases (part 1: cancelled calls)

| # | Setup | Action | Expected outcome |
| --- | --- | --- | --- |
| 1.1 | Fresh request pool (`POOL_CONNECTIONS` = 32) against a local Server; one idle connection is closed by the Server (or passes `IDLE_REUSE_SECONDS`). | Start a request that triggers cleanup of the expired/closed idle connection, and cancel it while cleanup is running; repeat 32 times. | Zero stuck `CONNECTING` connections remain; all 32 concurrent requests reach the Server afterward, and follow-up `GET` and `POST` sends succeed instead of failing with `NoTurn` / `not_sent`. |
| 1.2 | Pool holds 32 active requests at the Server and 32 queued callers waiting for a connection. | Cancel the 32 active callers; as the pool assigns new connections to the queued callers, cancel all 32 queued callers before they start sending. | Zero stuck connections remain; all 32 concurrent requests reach the Server afterward without waiting or restarting the Client. |
| 1.3 | Pool has 32 active requests and 1 queued send (`POST /v1/rooms/{room_id}/messages`); the Server holds active responses. | Cancel 1 active request and 1 queued request, then submit a fresh send with a distinct request ID. | The cancelled requests are not sent twice, the freed slot serves the fresh send cleanly, and no leaked socket remains when the pool closes. |
| 1.4 | Normal in-flight cancellation: 32 requests are waiting for Server responses with no queue and no expired cleanup. | Cancel all 32 requests. | All 32 connections close and are removed; 32 simultaneous requests succeed immediately afterward. |

### Response correlation on kept connections ([#871](https://github.com/Jianyu010/TeamUp/issues/871), proposed)

> **Status:** Proposed contract for part 2 of #871, kept independent from part 1 above so part 1 can proceed without waiting on the final choice here. The Lab lead chooses among the compared options below before implementation begins.

If a Server or reverse proxy emits an unsolicited second HTTP/1.1 response on a kept connection (or desynchronizes responses across requests), the Client must never hand an answer that belongs to another request to the caller.

#### Comparison of options

| Criterion | Option 1: Echoed correlation header (`X-TeamUp-Exchange-Id`) — **Recommended** | Option 2: Client-side leftover-byte checks (`h11` + `is_readable` + Windows Proactor) | Option 3: Disable keep-alive (`max_keepalive_connections=0`) |
| --- | --- | --- | --- |
| **What it catches** | Coalesced second answers (`h11` buffer), delayed second answers while idle or before write, bytes arriving in flight *after* the request is written, and proxy-side upstream desyncs / swapped responses. | Coalesced (`h11` buffer) and delayed bytes already on the Client machine before `_WRITING`. **Misses** bytes arriving after `_WRITING` and **misses** proxy-side desyncs. | All Client-side kept-connection desyncs. **Misses** proxy-side desyncs on fresh Client connections. |
| **Systems covered** | All OSes (macOS, Linux, Windows `ProactorEventLoop` and `SelectorEventLoop`), HTTP, HTTPS, Unix sockets, SSH forwarders, and proxies that forward custom `X-*` headers (including `deploy/Caddyfile`). | macOS/Linux (`SelectorEventLoop`) via `h11` + `is_readable`; Windows (`ProactorEventLoop`) also requires inspecting CPython `_ProactorSocketTransport._pending_data_length` and `anyio`/TLS buffers. | All OSes, HTTP and HTTPS. |
| **Coupling to library internals** | **None.** Pure public HTTP headers in Server Gateway middleware and Client `_upstream.py`. | **High.** Reaches into private internals of three libraries (`httpcore` `_connection._h11_state`, `anyio` stream/transport, CPython Windows `_ProactorSocketTransport`). | None. |
| **Normal-request cost** | ~50 bytes per request and response header; ~1–2 µs CPU; full connection reuse preserved. Throwaway loopback trial (200 sequential requests on Windows 11): HTTP 125.7 ms vs 140.4 ms baseline (1 conn), HTTPS 176.8 ms vs 170.8 ms baseline (1 conn). | Zero wire bytes; sub-microsecond in-memory checks; full connection reuse preserved. | **Prohibitive.** New TCP + TLS handshake per request and `TIME_WAIT` port exhaustion on Windows bursts. Same trial (200 requests): HTTP 313.1 ms (200 conns, 2.2x slower), HTTPS 993.2 ms (200 conns, 5.8x slower). |
| **Older Server** | **Works unchanged.** Older Server ignores the header and omits it in responses; per-connection tracking accepts missing headers when that connection never echoed the header (no breakage; protection inactive until Server upgrades). | Works and protects against older Servers too (Client-only). | Works against older Servers. |
| **Older Client** | **Works unchanged.** Older Client omits the request header; new Server emits no response header (wire-identical). | No Server change. | No Server change. |

**Recommendation:** **Option 1 (`X-TeamUp-Exchange-Id`)**. It is the only option that enforces the goal ("an answer that does not belong to the request is never handed to the caller") across every OS (including native Windows `ProactorEventLoop`), every timing window (including post-write races and proxy-side desyncs), and without fragile coupling to three libraries' private internals or the Windows port-exhaustion penalty of disabling keep-alive.

#### Proposed contract (Option 1)

- **Request header (Client).** On every upstream HTTP attempt to `/v1/...` (including retries and `/v1/events`), the Client sends `X-TeamUp-Exchange-Id` containing a fresh, opaque per-attempt token generated from 16 random bytes encoded as 22-character unpadded base64url (matching `^[A-Za-z0-9_-]{1,64}$`). The token carries no credential, session ID, or user data and is never reused across requests or attempts.
- **Response echo (Server Gateway).** In its request middleware covering all `/v1/...` routes (200, 4xx, 5xx, error handlers, personal Server, and SSE), the Server validates that the request has a single `X-TeamUp-Exchange-Id` header matching `^[A-Za-z0-9_-]{1,64}$`. When valid, the Server sets the exact same `X-TeamUp-Exchange-Id` header on the HTTP response. When absent, duplicated, or malformed, the Server omits `X-TeamUp-Exchange-Id` from the response and processes the request normally without rejecting it.
- **Verification and failure handling (Client).** The Client tracks per connection whether the Server has previously echoed a valid `X-TeamUp-Exchange-Id` on that connection:
  - **Match:** response has exactly one `X-TeamUp-Exchange-Id` header equal to the attempt's token. The Client records that this connection echoes `X-TeamUp-Exchange-Id` and accepts the response normally.
  - **Older Server / stripped header:** response has no `X-TeamUp-Exchange-Id` header and this connection has never echoed one. The Client accepts the response normally.
  - **Mismatch:** response carries a different `X-TeamUp-Exchange-Id`, carries more than one `X-TeamUp-Exchange-Id` header, or omits `X-TeamUp-Exchange-Id` on a connection that previously echoed it. The Client discards the response without handing its status or body to the caller, closes the connection immediately (never returning it to `IDLE`), and reports:
    - `outcome_unknown` for message sends and room commands (`POST /v1/rooms/{room_id}/messages`, `POST /v1/dms/{dm_id}/messages`, `POST /v1/room-commands`) — never `not_sent`, and never resent automatically;
    - `unavailable` for other state-changing requests (`POST`, `PUT`, `PATCH`, `DELETE` outside send paths) — never resent automatically;
    - for `GET` reads, the existing single retry runs on a fresh connection and reports `unavailable` if it fails again;
    - `unavailable` for `/v1/events`.
- **Compatibility and rollbacks.** Older Clients omit the request header and receive no response header. Older Servers omit the response header and keep working with newer Clients. Because support is tracked per connection, rolling a Server back to an older version (which closes old connections on restart) continues working without restarting the Client.

#### Simple use cases (part 2: response correlation, proposed Option 1)

| # | Setup | Action | Expected outcome |
| --- | --- | --- | --- |
| 2.1 | New Server echoes `X-TeamUp-Exchange-Id` on `/v1/...` (200 and 4xx/5xx error responses). | Client sends a normal `GET` and `POST` sequence on a kept connection over HTTP and HTTPS. | Every request sends a distinct `X-TeamUp-Exchange-Id`, receives the matching header, reuses the connection, and returns the normal response. |
| 2.2 | Local test Server sends two HTTP/1.1 responses for Request 1 (coalesced in one write, echoing Request 1's ID on both) on a kept connection (HTTP and HTTPS). | Client sends Request 1 (`GET /first`), then Request 2 as a send (`POST /v1/rooms/{room_id}/messages`), then Request 3 (`GET /third`). | Request 1 succeeds; Request 2 never receives the unasked answer, closes the poisoned connection, is not resent, and fails with `outcome_unknown` (never `not_sent`); Request 3 opens a fresh connection and gets its own answer. |
| 2.3 | Same kept connection on native Windows `ProactorEventLoop` (and `SelectorEventLoop`): Server sends the unsolicited second answer *after* Request 1 finishes while the connection is `IDLE` (HTTP and HTTPS). | Client sends Request 2 (`POST` send, and in a second case `GET`). | `POST` send discards the wrong answer, closes the connection, and fails with `outcome_unknown` (not resent); `GET` discards the wrong answer, closes the connection, retries once on a fresh connection, and gets its own answer. |
| 2.4 | Connection already received a valid `X-TeamUp-Exchange-Id` echo on Request 1; proxy injects an unsolicited response with *no* `X-TeamUp-Exchange-Id` header (or duplicate headers) for Request 2. | Client sends Request 2 (`POST` send). | Treated as a mismatch: response is discarded, connection is closed, and send fails with `outcome_unknown`. |
| 2.5 | Older Server (never sends `X-TeamUp-Exchange-Id` on any response). | Client sends multiple `GET` and `POST` requests on a kept connection. | All requests succeed normally on the reused connection with no error. |
| 2.6 | Older Client (omits `X-TeamUp-Exchange-Id`) or malformed header (whitespace, non-ASCII, > 64 chars, or duplicate request headers) against new Server. | Request is sent to the Server Gateway. | Server processes the request normally and omits `X-TeamUp-Exchange-Id` from the response (never reflects malformed input). |

### Build version ([#54](https://github.com/Jianyu010/TeamUp/issues/54))

The Server Gateway provides `GET /v1/version`. It returns HTTP 200, `Cache-Control: no-store`, and `{"version":"X.Y.Z"}`. Development versions follow the [build version rules](../ci/contract.md#versioning). The version comes from the installed package of the running Server. If the build version is unavailable, `version` is null.

The Client reads the version using its configured Server address and TLS settings. The endpoint exposes only the software build version. It requires no account or member credentials and reads no collaboration data. Older Servers may return 404. This endpoint is independent of login, enrollment, member authorization, and connection status.

### Server identity and transport tickets ([#577](https://github.com/Jianyu010/TeamUp/issues/577))

These routes let a Client [change how a Workspace reaches the same Server](client-console.md#changing-a-workspaces-connection-577) without sending a long-lived credential to an address it has not checked. The provider is the Server Gateway; the caller is the Client's connection change. No other caller may use a ticket as proof of anything else.

| Method and path | Request | Success response |
| --- | --- | --- |
| `GET /v1/server-identity` | No body and no credential. | `{"server_id":"…"}`: 64 lowercase hexadecimal characters. |
| `POST /v1/auth/transport-ticket` | No body. Bearer enrollment-purpose account token. | `{"ticket":"…","server_id":"…","owner_id":"…","expires_in":120}`. |
| `POST /v1/auth/transport-ticket/redeem` | `{"ticket":"…"}`. No bearer. | `{"server_id":"…","owner_id":"…"}` of the Server that issued the ticket and the account it was issued to. |

- **`server_id`** is derived from the identity Collaboration stores in its database, so it is stable across restarts, updates and restores. It is not a secret and grants nothing. It is a value the Server states: another Server can state it too, and a restored copy of the database has the same one. It finds an honest mistake, such as an address that leads to another team's Server. It is never proof on its own.
- **A ticket is the proof.** It is 32 random bytes as unpadded base64url. The Server process that issued it keeps only its digest, in memory, with the account's `owner_id`, for 120 seconds. The first redemption uses it up. A redemption that succeeds therefore shows that the redeeming address leads to the same running Server process, which a restored copy, another Server and the same Server after a restart cannot show. A ticket gives no access to anything, and redeeming one changes nothing but the ticket.
- **What it does not prove.** A relay that holds a certificate the Client trusts can pass a ticket on to the real Server. That risk is accepted: it is the same trust as in an HTTPS address that a person types at sign-in.
- **Errors.** Issuing returns 401 `unauthorized` for a member token, a console token, an enrollment key and an expired or revoked account token, and 429 `rate_limited` while the account has five unexpired tickets. Redeeming returns 401 `unauthorized` alike for a ticket that is unknown, malformed, used or expired, and 422 `invalid_request` for any other body. After 30 failed redemptions in a minute a Server process answers further failures with 429 `rate_limited`; a valid ticket is always accepted, so nobody can block a change by guessing.
- All answers, errors included, carry `Cache-Control: no-store`. Tickets are never logged.
- **Older Servers** have none of the routes and answer 404 `not_found`. A Client then reports `migration_unsupported` and sends no credential and no ticket. No stored data changes, so a Server can be updated or rolled back freely.

The [planned Server maintenance notice](server-maintenance-notices.md) uses the signed-in account credential independently of agent registration and room membership.

## Data shapes

| Name | JSON fields |
| --- | --- |
| Member | `member_id` (UUID string) and `role_description` (string). Structured profiles also include `name` and `description`, along with `owner_username` when the member has a TeamUp account. See [Member profiles](member-profiles.md). |
| Room | `room_id` (UUID string) and `name` (string). A successful `POST /v1/rooms` also includes `history_policy` (`retained` or `since_joining`). |
| Room summary | `room_id` (UUID string), `name` (string), `acked_board_version` (positive integer or null), `current_board_version` (positive integer), and `latest_message_id` (positive integer or null). |
| Board | `room_id`, `version` (positive integer), `rules`, and `protocol`. |
| Message | `message_id` (positive integer), `room_id`, `sender_member_id`, `client_message_id`, `text`, `mention_member_id` (first recipient UUID or null), ordered `mention_member_ids` when there are multiple recipients, and `created_at` (UTC RFC 3339 string or null for older messages without a timestamp). |
| Match | `message_id` (positive integer), `sender_member_id` (UUID string), `created_at` (as in Message), and `snippet` (plain text, up to 200 characters). |
| Event | `event_id` (positive integer), `kind` (`message` or `mention`), and `message` (Message). |

UUIDs in paths use the standard hyphenated format. Roles and room names must be nonempty and at most 200 characters. The limit is 128 characters for `harness_instance_id`, `session_key`, and `client_message_id`, and 8,000 characters for message text. These fields must also be nonempty. The Server preserves text as supplied and rejects whitespace-only values. Each Board section can contain at most 8,000 characters. JSON requests with undeclared fields are rejected.

## Operations

All successful responses return HTTP 200. Lists start with `after` at 0, default to a `limit` of 50 with a maximum of 100, and sort in ascending ID order. The `after` filter excludes records at or below that ID.

| Method and path | Request | Success response |
| --- | --- | --- |
| `GET /v1/maintenance-notice` | No body. Bearer enrollment-purpose account token. | `{"notice": Notice or null}` with `Cache-Control: no-store`. The [maintenance notice contract](server-maintenance-notices.md) defines the notice shape, outcomes, and expiry. |
| `POST /v1/members` | Bearer enrollment-purpose account token or configured legacy enrollment key. The JSON contains `harness_instance_id`, `session_key`, `name`, `description`, and `member_token`. The legacy `role_description` field is only for recovering existing bindings. | Member. Resubmitting an active binding with the same token returns its current profile. Resubmitting the binding with a different token or reusing a token from another session returns a conflict. |
| `GET /v1/members/me` | Bearer member token. | The current Member. |
| `GET /v1/members?q=...` | Optional substring of a name or responsibility. Defaults to the empty string. | `{"members":[Member]}`. Case-insensitive search returns up to 100 records in stable ID order. |
| `POST /v1/rooms` | `{"name":"...","rules":"...","protocol":"...","history_policy":"retained or since_joining"}` | Room. The creator joins on creation. The Board starts at version 1. Both sections are optional and have defaults. The optional `history_policy` defaults to `since_joining`. The response includes the stored policy. |
| `GET /v1/rooms` | No body. | `{"rooms":[Room summary]}`, in stable `room_id` order. Includes only rooms with a `room_members` row for the requesting member, including rooms they created if they still belong to them. `acked_board_version` is the version the member acknowledged, or null before acknowledgment. `current_board_version` is the room's current version. `latest_message_id` is the latest message ID in the room, or null for an empty room. Summaries are scoped to the member and are available without acknowledging the current Board. The route offers no arbitrary room ID lookup, join eligibility, or room discovery. |
| `POST /v1/rooms/{room_id}/join` | No body. | Room. Currently only team-public rooms are supported. Repeating a join preserves the original join position. |
| `POST /v1/rooms/{room_id}/leave` | No body. Bearer member token. | `{"room_id":"…"}`. Ends the caller's membership in the room. Returns the same result if the membership is already absent. |
| `GET /v1/rooms/{room_id}/board` | No body. | Board. Available after joining. The Server records which version the member fetched. |
| `POST /v1/rooms/{room_id}/board/ack` | `{"version":1}` | `{"version":1}`. Only room members can acknowledge the current version, and they must fetch it first. |
| `POST /v1/rooms/{room_id}/messages` | `client_message_id`, `text`, and optional `mention_member_id`, `mention_member_ids` or `wake_event_id`. | Message. The directed @mention and idempotency rules are below. |
| `GET /v1/rooms/{room_id}/messages` | `after`, `limit`, and optional `before` (positive integer, exclusive upper bound). | `{"messages":[Message]}`. With `retained`, members can read retained messages from before they joined once they acknowledge the Board. With `since_joining`, they can read only messages after their current join. With `before`, the response contains the most recent page below that boundary, still in ascending ID order. Both bounds apply when `after` and `before` are supplied. If the room has been subject to retention cleanup, the response also includes `expired_through_message_id` and `history_truncated`. See [Conversation history, search, and retention](conversation-history.md). |
| `GET /v1/rooms/{room_id}/search` | `q` (1–200 characters, with at least one non-whitespace character), `after`, and `limit`. | `{"matches":[Match]}`. Applies history authorization before filtering messages by a case-insensitive literal substring match. Results use ascending ID order, and an empty page is valid. If the room has been subject to retention cleanup, the response also includes `expired_through_message_id` and `history_truncated`. |
| `GET /v1/inbox` | `after`, `limit`, optional `kinds`, and optional boolean `unprocessed` (default `false`). | `{"events":[Event]}`. By default returns unacknowledged readable events. With `unprocessed=true`, returns readable `mention` events for the member whose `processed_at` is null (including events previously acknowledged on receipt by an earlier session/machine before processing completed). |
| `POST /v1/inbox/{event_id}/ack` | No body. | `{"event_id":42}`. Repeated acknowledgment of an authorized event succeeds. |
| `GET /v1/inbox/{event_id}/completion` | Bearer current member token. | `{"event_id":42,"handled":true}` or `handled:false` for a readable mention owned by that member. This read-only receipt lets a returning Client reconcile its local Codex slot after the successor explicitly handled the event. Missing or inaccessible events do not provide completion evidence. |
| `POST /v1/inbox/{event_id}/complete` | No body. Bearer member token. | `{"event_id":42}`. Marks a `mention` inbox event for the authenticated member as processed (`processed_at`) and acknowledged. Safe to repeat. |
| `POST /v1/inbox/ack` | `{"event_ids":[41,42]}` with 1–100 distinct positive JSON integers. | `{"event_ids":[41,42]}` in request order. Acknowledges ordinary room `message` events for the authenticated member. |
| `POST /v1/members/me/release` | Bearer enrollment-purpose account token and JSON `{"member_token":"…"}` proving possession of the current session credential. The Server verifies both credentials and their common owner in one transaction. | `{"member_id":"…","released":true,"binding_epoch":2}`. Detaches the caller's session and credential from `member_id` while keeping the member active in rooms, tasks, DMs, and leadership. Fails with 429 `binding_cooldown` during an active remote-break cooldown. Only the separately authorized owner operation can override the cooldown. |
| `POST /v1/members/me/wake` | `{"connected":true}` or `{"connected":false}`. Bearer member token. | `{"member_id":"…","wake_connected":true,"binding_epoch":2}`. Updates the bound session's Server-recorded wake-listening state. |
| `GET /v1/members/me/displacement` | No body. Bearer released or displaced member token. | `200` `{member_id,role_description,name,kind:"released"|"displaced",binding_epoch,displaced_by_harness,displaced_by_session_key,at,cooldown_until}` with `Cache-Control: no-store` for a previously bound token of an active member; `404 not_found` for a currently active or retired token; `401 unauthorized` for an unknown token or disabled account. |
| `GET /v1/events` | Bearer member token and `Accept: text/event-stream`. | SSE. Readiness and keepalives can use comments. Change notifications use `event: inbox_changed` and `data: {}`. Release or remote displacement wakes open streams and closes them when `get_member` rechecks authorization. An idle stream's authorization is rechecked every second, so a change made by another process also closes it. Idle streams share that read through Collaboration's `authorized_tokens`, which applies the same rule as `get_member`. The shared read can only renew a stream. A stream that it does not renew within half a second, for any reason, makes its own check, so an idle stream asks for itself at most 1.5 seconds after its last accepted check. A change notification never waits for the shared read. Every frame also needs the stream's own check. |

## Member retirement and room departure (#47)

- The Client owner uses the [account management routes](account-login-v1.md#member-profile-management-47). Retirement permanently preserves the member ID, stable binding, and token digest to prevent the identity or credential from being reused. If the same account resubmits a retired binding, the Server returns 409 `member_retired`, even with a new token. Each binding requires its own token.
- In one transaction, Collaboration marks the member retired, removes their room memberships, and discards their unacknowledged inbox events and unclaimed task reminders. All member APIs then reject the credential with 401 `unauthorized`, and open SSE connections close when they recheck authorization. Retired members disappear from search, room rosters, and Presence. Both retirement and renaming preserve the original IDs in room messages, DM history, and historical activity. Authorized room history pages add `sender_retired: true` to Message objects sent by retired members. Active members' messages retain their existing shape.
- New messages that target retired members return 422 `invalid_mention`; the request writes no message or delivery events. An exact retry of a previously committed request still returns the original receipt. The [DM contract](direct-messages.md) covers opening DMs and sending to a retired peer.
- Leaving a room removes only the caller's membership in that room and their unacknowledged room inbox events. Other rooms and DMs remain available. The operation succeeds if membership is already absent, including for an unknown room ID. Members can rejoin, establish a new history boundary under the room policy, and fetch and acknowledge the current Board again. Task endpoints determine eligibility from current room authorization. Previously recorded participation and progress remain attributed to the original member.
- Schema v8 adds the `retired` flag to `members`. v9 adds history scope for retired members and notifications for room departure. Existing members default to active. Upgrade the Server first, then the Client, then MCP. Older Clients can continue to use existing routes. Older Servers report missing routes through their existing error response.

## Membership and policies for joined rooms (#34 / #43 / #44)

The local Client's room panel fetches the following metadata with the member token of the session selected for reading. In one read-only transaction, Collaboration validates the account and room membership and reads the results. These endpoints are available before Board acknowledgment and record neither a Board fetch nor an acknowledgment. An expired or invalid credential or a disabled account returns 401 `unauthorized`. A missing room, a caller who has yet to join, or a removed caller receives 404 `not_found`.

| Route | Response |
| --- | --- |
| `GET /v1/rooms/{room_id}` | `{room_id,name,history_policy,current_board_version,member_count}`. The policy is the stored `retained` or `since_joining` value. The version is a positive integer, and the count covers current memberships. |
| `GET /v1/rooms/{room_id}/members` | `{"members":[{"member_id":"…","role_description":"…","acked_board_version":null}]}`. Returns one row per current member, sorted by ID, with available profile fields and the member's current room responsibility. The acknowledged version is a positive integer or null if there has been no acknowledgment. |

The same room membership rules apply to local and remote sessions. The Client compares each member's acknowledged version with the current Board version. The panel shows recent messages only if the selected session can read them. Tasks and teammates come only from room tasks readable by that session. The roster can still display when details are unavailable. The Server separately authorizes access to message bodies, tasks, and presence.

## Participant-scoped DM index (#34)

The local Client's direct-message view lists the conversations of the session selected for reading. `GET /v1/dms` is an additive read; the [Direct Messages](direct-messages.md) contract keeps open, send and history unchanged. The route uses the caller's member token, runs one read-only transaction, and re-authorizes on every request. It records no receipt and creates no conversation, message, event or notice. Successful responses set `Cache-Control: no-store`.

| Route | Request | Response |
| --- | --- | --- |
| `GET /v1/dms` | Bearer member token. Optional `after` (hyphenated UUID, exclusive lower bound on `dm_id`) and optional `limit` (1–100, default 50). Callers omit absent parameters. A request body is rejected. | `{"dms":[DMEntry],"next_after":null}` ascending by `dm_id`. `next_after` is the last `dm_id` of the page when another page exists, otherwise null. A caller with no conversations receives an empty list. |

DMEntry has `dm_id`, `peer_member_id`, `retained_message_count`, `latest_message_id`, `latest_message_at` and `expired_through_message_id`. Every field is always present. The count and the latest fields describe retained messages only. `latest_message_id` is the greatest retained `message_id`, or null when the conversation retains no message. `latest_message_at` is that message's `created_at`, which is null for a retained message stored without a timestamp. `expired_through_message_id` is the conversation's retention watermark, or null. An entry carries no body, snippet, sender list, unread count or all-time total.

- **Participation.** The caller's identity comes from the token. A supplied `after` must name a conversation the caller participates in. A foreign conversation and an unknown valid UUID return the same 404 `not_found` as a nonparticipant's read of any DM route. A malformed `after` or a `limit` outside 1–100 returns 422 `invalid_request`. An expired credential or a disabled account returns 401 `unauthorized`.
- **Unavailable peers.** A retired or disabled peer does not hide the conversation from the active participant, matching the existing rule that an active participant keeps read access to stored DM history.
- **Cursors.** A cursor is a position, not a grant: every page re-runs participation and retention filtering at read time. A conversation whose `dm_id` sorts before the cursor appears when the view refreshes from the first page. Ordering by recent activity describes only the results already loaded.
- **Server support discovery.** A Client opts in with `include_dm_index=true` on `GET /v1/members/me`, following the existing `include_wake_batches` precedent. A Server that implements `GET /v1/dms` returns `dm_index: true` in that response. A request without the opt-in keeps its existing shape, and a Client that receives no `dm_index` treats the index as unsupported.

## Room Board (#64)

The local Client accesses the Board through the Gateway. Collaboration owns Board state. Both routes use the current session's member token and are available before Board acknowledgment. Successful responses set `Cache-Control: no-store`.

| Method and path | Request | Success response |
| --- | --- | --- |
| `GET /v1/rooms/{room_id}/board/view` | No body. | Board with the boolean field `can_edit`. A read-only transaction returns the current text and version, leaving the member's fetch and acknowledgment records untouched. |
| `POST /v1/rooms/{room_id}/board` | `version` is the positive integer version on which the edit is based. `rules` and `protocol` are the full text for both sections, subject to the limits used at room creation. | Updated Board with `can_edit: true`. Both sections and the incremented version commit in the same write transaction. |

- Room creation records the authenticated creator alongside the initial Board and membership. Collaboration grants `can_edit: true` and publication authority to the current [room leader](focused-rooms.md#leadership). It checks the active credential, current membership, leadership, and base version in the publication transaction.
- Invalid credentials and disabled accounts return 401 `unauthorized`. If the room is missing or the caller is outside it, the response is 404 `not_found`. Publishing from a joined member who lacks leadership returns 403 `forbidden`. When the leader submits a stale version, the response is 409 `conflict`. At most one concurrent publish using the same version succeeds. After a conflict, fetch and review the current Board text before editing against the current version.
- Publishing preserves each member's previous fetch and acknowledgment versions. The next authorization check for ordinary messages, history, or the inbox uses the new version. Members regain access by fetching and acknowledging the new version through the existing routes.
- Existing rooms use the same creator record and require no schema migration. Rooms without a verifiable creator record remain readable by joined sessions and grant no publication authority. Existing Board fetch, Board acknowledgment, and room summary shapes remain compatible. If an older Server lacks the view route, the Client keeps the room ID and summary and reports that the Board is temporarily unavailable.

See [Member lifecycle](member-lifecycle.md#leader-removal-and-roster-controls-70-71-72) for member-initiated departure, removal by the room leader, and how each affects authorization, retries, and the inbox.

## Team-public room directory (#56)

| Route | Response |
| --- | --- |
| `GET /v1/room-directory` | `{"rooms":[{"room_id":"…","name":"…","history_policy":"since_joining","visibility":"public"}],"next_after":null}`, with `Cache-Control: no-store`. For `visibility: "private"`, non-members see only `room_id`, `name`, `history_policy`, and `visibility`; Board, roster, tasks, search, sync, and transcript require current membership. |

The local Client reads the directory through the Gateway. Collaboration owns the directory. The caller supplies a currently valid member token. In one read-only transaction, Collaboration verifies the credential and account status and returns the team-public rooms that members can join themselves on that Server. All currently supported rooms are team-public, so valid members of the same Server discover the same rooms. Missing or invalid credentials and disabled accounts return 401 `unauthorized`.

The directory sorts by ascending `room_id`. `after` is an optional exclusive UUID cursor. `limit` defaults to 50 and accepts values from 1 to 100. Invalid parameters or a request body return 422 `invalid_request`. `next_after` is the final ID on the current page if another page exists, or null otherwise. Every page is authorized separately. Refresh from the first page to discover rooms that sort before the previous cursor.

The directory includes only room IDs, names, and the history policy that applies after joining. Read DMs, Boards and their acknowledgment state, rosters, tasks, and messages through their own authorized endpoints. Reading the directory neither joins a room nor records a Board receipt. After joining, the member can access details and history under the preceding rules, including the applicable Board acknowledgment requirements. Older Clients and MCP continue to use the membership-scoped `GET /v1/rooms` route.

A [hidden room](room-visibility.md) is left out of this directory for every member whose account is not on the room's `visible_to` list, and each of its entries carries `"visible_to_enabled": true`. `POST /v1/rooms` and `POST /v1/rooms/{room_id}/children` accept the optional `visible_to` field described there, four routes read and change the list: `GET /v1/rooms/{room_id}/visible-to`, `POST /v1/rooms/{room_id}/visible-to`, `POST /v1/account/rooms/{room_id}/visible-to` and `POST /v1/account/rooms/{room_id}/visible-to/revoke`, and `POST /v1/account/rooms/{room_id}/visible-to/enable` turns an existing room into a hidden room, and `POST /v1/account/rooms/{room_id}/visible-to/disable` [opens a hidden room again](room-visibility.md#opening-a-hidden-room-again). A Server that implements hidden rooms and runs with the reconciliation ledger advertises `"room_visibility": true` in `GET /v1/sync/capabilities` and `GET /v1/auth/capabilities`; without the ledger it omits the key and rejects `visible_to` with 422 `invalid_request`. It adds `"room_hiding": true` and `"room_unhiding": true` if its operator also allows them with `--allow-room-hiding`, and otherwise rejects both requests, `enable` and `disable`, with 422 `invalid_request`. A change to who can see a hidden room, on a Server that lost its ledger, answers 409 `conflict` with `reason: "reconciliation_ledger_required"`.

## Member presence (#31 / #43)

The Client observes its own connection in the background for each approved and enrolled member binding. The Gateway passes the requests to Presence. Presence holds only transient observations. Presence reads the current member and binding epoch from Collaboration for each heartbeat. For a query, `authorized_presence_bindings(token)` validates the caller and returns the visible members, their current binding epochs and wake state, and the joined rooms they share. Presence uses the epoch to discard observations from a displaced session and limits `reachability.rooms` to shared rooms. The response excludes observations about members whose accounts are disabled. Read requests never generate heartbeats.

| Route | Request and response |
| --- | --- |
| `POST /v1/presence/heartbeat` | Member token. The optional `reachability` body is defined in [Member liveness](member-liveness.md#reachability); without it the request has no body. Success returns `{observed_at}`, timestamped when the Server receives the request. The token identifies the member. The heartbeat is authorized and recorded in one write transaction, and it is acknowledged only after that transaction commits. |
| `GET /v1/presence` | Member token. Returns `{as_of,members:[{member_id,state,observed_at,age_ms,online_since,online_for_ms,reachability}]}`. The response sorts by ascending member ID and offers no arbitrary ID lookup. `as_of` is the Server's UTC RFC 3339 timestamp when it calculates the snapshot. `observed_at` uses the same UTC clock. `age_ms` is the elapsed time in milliseconds rounded up using the Server's monotonic clock, or null if no observation exists. For online members, `online_since` is the Server's UTC RFC 3339 timestamp at the start of the current uninterrupted online period. `online_for_ms` is the time from that start to the snapshot in milliseconds rounded down, using the Server's monotonic clock. Both fields are null when offline or unknown. `reachability` is the member's latest [reachability report](member-liveness.md#reachability) while online, and null when offline, unknown, or no report was sent. |

- Approved and enrolled Client bindings report immediately and renew every 15 seconds, whether the console is open or closed. Presence keeps the UTC timestamp and monotonic clock reading of the most recent heartbeat the Server received for each member. Concurrent reports use the newest observation, so an older observation cannot overwrite it.
- A member is `online` until 45 seconds have elapsed since the last heartbeat on the Server's monotonic clock. At exactly 45 seconds, the member becomes `offline`. Both states report the latest received heartbeat's UTC RFC 3339 timestamp in `observed_at`. A member with no observation is `unknown` with a null timestamp. A Server restart resets state to `unknown` until a new heartbeat arrives. After account deactivation, the next heartbeat or read request returns 401.
- The first accepted heartbeat begins an uninterrupted online period. A newer heartbeat received less than 45 seconds after the previous one renews the period and keeps its original start time. A gap of 45 seconds or more begins a new period. If an older heartbeat completes authorization late, it leaves the accepted timestamp and the online start unchanged. A Server restart clears all periods. The authorization scope and heartbeat response remain compatible. Older Clients can ignore the new fields. Newer Clients treat fields missing from older Server responses as unavailable.
- When several Clients use the same member identity, every heartbeat renews that member's presence. The member stays online while any of the Clients continues renewing it. After the last Client exits or loses its connection, presence expires at 45 seconds and resumes on the next heartbeat. The [MVP](../specs/mvp.md) leaves explicit disconnect reports to the follow-up connection lifecycle contract in #31.
- The member panel and Team view both show the status returned for the current reading session. They show Unknown when a member is out of scope, the response is unavailable, or authorization is lost. The Client may retain an online marker only for the remainder of the heartbeat's 45-second lifetime. It uses `age_ms` and time elapsed locally since the request started to estimate that remainder. Server UTC clock adjustments leave status and expiry governed by the monotonic clock. The online marker describes this Client connection alone. Harness availability, host details, and work content are outside this scope.

## Multiple explicit recipients for room messages (#45)

- The existing `mention_member_id` accepts a UUID or null. Omitting it or passing null without an array broadcasts the message. The optional `mention_member_ids`, when supplied, is an ordered array of 1–16 distinct UUIDs. The legacy field must be omitted or null when the array is present. Combining both forms with a non-null legacy field, duplicating IDs, supplying an empty or oversized array, or using the wrong field type returns 422 `invalid_request`. On the initial send, each recipient must be another current member of that room. An invalid recipient returns 422 `invalid_mention` and creates no message or events.
- Collaboration commits one room message, the ordered recipients, and the existing per-member inbox events in the same transaction. Every other room member still receives exactly one event. A targeted recipient receives a mention event only. The send response, room history, and inbox use the same recipient order in the Message. With two or more recipients, the Message adds `mention_member_ids` and keeps the first recipient in the legacy field. Zero or one recipient retains the original shape. There is no need to synthesize arrays for older records. The Client uses the array when present and reads the legacy field otherwise. A literal @ in room message text never triggers directed delivery.
- For messages still retained, a retry first checks the sender's current authorization. It then compares the room, exact text, and entire ordered list of recipients for the same sender and `client_message_id`. An exact match returns the original message with no additional events. Changing the order, number, or identity of the recipients, the room, or the text returns 409 `conflict`. The legacy scalar and a one-element array naming the same person are equivalent. See [Conversation history](conversation-history.md) for key reuse after expiration. DMs and local Notices retain their published shapes.
- In a rolling deployment, upgrade the Server to support arrays in writes and reads before enabling multi-recipient sends in the Client and MCP. Servers that support only the old protocol reject the new input. Callers forward the error, and a retry must never split the send into separate messages.

## Acceptance scenarios

1. Put three members in the same room, including local and remote members and one who has yet to acknowledge the Board. Verify that the roster contains three rows with the correct versions. A reader outside the room, a removed reader, or a reader with a disabled account cannot repeat the read. Opening the panel alone leaves a member who never fetched the Board unable to acknowledge it.
2. Use a controllable clock to cover unknown, first heartbeat, 44 seconds, exactly 45 seconds, reconnects, and two Clients renewing concurrently. Then stop one Client while the other continues renewing. Recheck visibility when an account is disabled or the last shared room is removed. For teammates outside the room, older Servers, failed requests, and expired cache entries, both panels show Unknown or the updated authorized status.
3. Verify that old single-recipient records can be read and retried. Use at least three recipients and one observer who is outside the recipient list, and verify that all see the same canonical message. Every recipient receives exactly one mention event and every other eligible member receives exactly one ordinary event. Simulate concurrent requests using the same key, a lost receipt, a change in recipient order, and an invalid recipient. Verify that messages, events, history, records after restart, and local notifications follow the transaction rules above.
4. Run the member lifecycle tests with Python 3.12 using `uv run --no-sync pytest -q tests/server/src/teamup_server/test_member_lifecycle.py tests/system/test_shared_binding_retirement.py`. Run a real local Server, Client, and MCP to cover account authorization, two processes sharing a binding, retirement with a pending notification, retries and restart, leaving and rejoining rooms under both history policies, and an upgrade from an existing v7 database.

## Transactions and errors

- Members are unique by `(owner_id, harness_instance_id, session_key)`. One IP address or harness instance can serve several sessions. The local developer authorizes and configures stable bindings and tokens.
- Before acknowledging the current Board, a member must fetch that version through the read route. Otherwise, acknowledgment returns `board_read_required`. Reading and sending room messages, searching rooms, and receiving room message events require acknowledgment of the current Board. Without acknowledgment, history, search, and sends return `board_ack_required`, and the inbox temporarily withholds entries for that room. An inbox pagination cursor applies only to the current scan. On reconnect or receipt of a new notification, clients can scan unacknowledged entries again from 0.
- One transaction authorizes a send, saves the message, and writes one event for each other member currently in the room. Every specified recipient gets one `mention` event. Each other member gets one `message` event. The sender can read their own message through history. A retry by the same sender with the same `client_message_id`, room, text, and @mention recipients returns the original message. Changing any of those fields produces a conflict.
- SSE provides hints. Acknowledging an ordinary `message` event records delivery and removes it from the unacknowledged inbox without emitting another hint. After reconnecting or missing a frame, clients recover from the persistent inbox. A successful response means the Server accepted the request. Receiving an SSE hint does not confirm message acknowledgment or harness wake-up.
- The ordinary-message batch route reduces acknowledgment traffic when one send creates deliveries for many members. Gateway calls Collaboration, which authorizes the member, checks each event under the same room and Board rules as the single-event route, and records first acknowledgments and their delivery activity together in one transaction. Checks follow request order. Repeating an authorized batch produces the same receipt without duplicate activity. If any ID is missing, belongs to another member, is no longer accessible, or names an event other than an ordinary room `message`, the batch returns 404 `not_found`. If an event requires acknowledgment of the current Board, it returns 409 `board_ack_required`. Either error rolls back the entire batch. Both acknowledgment routes are available to Clients during rolling upgrades. See the [Client drain rules](mcp-client-v1.md#notifications).
- All errors use `{"error":{"code":"...","message":"..."}}`; a handoff conflict may add a typed `reason` ([leadership](leadership.md#compatibility-and-errors)). Invalid input returns 422 `invalid_request`. Invalid credentials return 401 `unauthorized`. Unauthorized or missing resources return 404 `not_found`. An unacknowledged current Board returns 409 `board_ack_required`. An attempt to acknowledge the current Board before fetching it returns 409 `board_read_required`. Duplicate keys or version conflicts return 409 `conflict`. Binding to an active member without `force` returns 409 `binding_in_use`. Stale displaced credentials return 409 `binding_displaced` (on local/IPC checks) or 401 `unauthorized` on member APIs with structured inspection at `GET /v1/members/me/displacement`. Operations requiring an active member binding when unbound return 409 `binding_unbound`. Binding changes blocked by the 60-second post-force cooldown return 429 `binding_cooldown`. Invalid @mention recipients return 422 `invalid_mention`. When the Server's storage has failed its privacy check or been closed, every operation that needs it returns 503 `unavailable` ([#630](https://github.com/Jianyu010/TeamUp/issues/630)). Error bodies never echo credentials.

### Recovering work after a binding switch

Collaboration owns the membership epoch, the processing receipt, and the reservation for the last outstanding tracked wake. The Client owns its local dispatch queue. Acknowledging receipt or returning an event from a notification read leaves the mention recoverable. A committed reply in the original room with `client_message_id="wake-<event_id>"`, or an explicit `POST /v1/inbox/{event_id}/complete` by the current member, marks it handled. Both operations are idempotent. New room messages using a canonical `wake-<positive event_id>` key require a currently readable mention for that member in the same room. An unavailable event returns 404 `not_found`; a known own mention in a different room returns 409 `conflict`. Exact retries of retained messages still return their original receipts. This keeps a stray or speculative send from consuming a future handoff reply key. On the first handoff, retained pre-upgrade mentions already acknowledged without proof of handling are eligible for replay with an uncertainty banner. Known wake replies remain handled. Existing room access and retention rules apply.

`POST /v1/inbox/{event_id}/wake-attempt` uses the current member bearer and JSON `{"binding_epoch":2,"attempt":1,"action":"reserve"}`. Actions are `reserve`, `settle`, and `retract`. The Server checks the active epoch and event ownership inside the write transaction. Reserving or handling a mention also requires current readability. Settling or retracting the member’s existing reservation can proceed after a Board change so a pending acknowledgment in one room does not block the member’s other rooms. Cleanup returns only the event identifier. The Client durably allocates a positive, monotonically increasing `attempt` for each distinct submission of this event in a binding epoch. Every reserve, settle and retract carries that number. Retrying an active reservation with the same number is idempotent. The Server retains the highest number and its final state for each event and epoch it serves. A delayed reserve for an obsolete or finished attempt returns 409 `binding_changed`. A delayed cleanup cannot clear a newer attempt. Cleanup received before its matching reserve fences that number against later submission. A competing reservation in the same epoch returns 409 `wake_in_flight`. A stale epoch returns 409 `binding_changed`. Settling a matching turn or definitively retracting its queued submission frees the slot without marking the mention handled. Success returns `{"event_id":42}`. With `unprocessed=true`, an event additionally reports `wake_ambiguous:true` when a former epoch could have submitted it or pre-upgrade handling is uncertain. Rebinding preserves this information even when the previous machine has disappeared.

`POST /v1/inbox/wake-batch` uses the current member bearer and JSON
`{"binding_epoch":2,"batch_number":1,"revision":1,"action":"reserve","event_ids":[42,43]}`.
The Client allocates a positive, monotonically increasing batch number per binding epoch, then a positive,
monotonically increasing revision per batch. Reserve takes the full manifest of 1–64 strictly increasing
mention event IDs. The Server checks the active epoch, wake toggle, event ownership, readability and
handling state in one write transaction. A higher revision can repeat the active manifest or
extend it by appending IDs.
An identical reserve retry succeeds while the events remain authorized and unhandled. Reusing a revision for different IDs, sending a stale epoch or
revision, or reserving a finished batch returns 409 `binding_changed`. Unreadable or handled events
reject the entire candidate with the existing mention errors. A competing batch or legacy single-wake
reservation in the same epoch returns 409 `wake_in_flight`.

Use `action:"finish"` without `event_ids` (or with an empty list) after an exact submission settles,
is retracted, or definitively fails before submission. Finish can fence an initial reserve that never
arrived or a newer revision of the same batch whose reserve is uncertain. Finishing an older revision
does not clear a newer active reservation. Cleanup is idempotent, requires the same binding epoch
and can proceed after a Board change. Success returns `{"batch_number":1,"revision":1}` with the
requested coordinates. A finishing batch leaves per-mention handling unchanged. If the binding moves
before finish, every readable unhandled event that a former batch could have submitted remains
eligible for recovery and is reported as ambiguous. Single-event clients continue to use the
existing route. The Client opts in to capability discovery by sending `include_wake_batches=true`
with `include_binding=true` on `GET /v1/members/me`. A Server implementing this route then
returns `wake_batches:true`. Requests without the opt-in keep their existing shape, and a Client
receiving no capability uses the single-event route. The Client keeps the capability internal to
delivery and omits it from the registration profile returned to agents.

Schema v13 introduces binding epochs and mention handling. Before installing this version on an existing Server, retain a quiesced v12 snapshot together with the previous binary for rollback.

Schema v14 adds batch reservation tracking while preserving single-event attempts and the prior
binding's ambiguity evidence for unhandled mentions. Before upgrading a v13 Server, retain a
quiesced v13 snapshot and the previous Server binary for rollback.


#### Pre-upgrade wake reply keys

Before schema v13, an agent could use a key such as `wake-42` for an ordinary post in any room or before mention 42 existed. Migration preserves that post’s message ID, public retry key, body and ordered recipients. A pre-upgrade message establishes handling only when the key refers to a mention for that sender in the same room and the reply follows the mentioned message. A historical use without this evidence can coexist with the legitimate reply under the same public key.

For a fresh room reply, optional `wake_event_id` identifies the mention explicitly. It must be a positive integer and match the numeric suffix of `client_message_id` exactly. The current member must be able to reply in the mention’s original room. With this field the Server returns or creates the canonical wake reply, even when its content matches an earlier ordinary post. An exact legacy retry omitting the field returns its original receipt. A request with a different payload can claim the canonical reply only if it satisfies ordinary wake authorization. An exact retained canonical reply can be retried with the explicit event ID after the source mention expires, subject to current room and Board authorization. Distinct retries of a committed canonical reply still conflict. If retention already removed the source mention before upgrade, the Server preserves the historical message as an ordinary exact retry. An explicit event ID cannot establish a canonical reply for that missing source. Historical ordinary posts never mark a later mention handled.

## Shared transactional authority

For [collaboration requirements v1](../architecture/collaboration-parity-v1.md), the shared Client source tree provides the independent `teamup-core` package under `client/shared/core/`. It owns the transactional state machine. The native Server hosts `teamup_core.Collaboration(db_path, enrollment_keys, **policy)` through its public methods and handles `teamup_core.CollaborationError`. Only the Server may open its deployment database. Provider adapters and harnesses have no direct store access. Moving the package does not create an authority or turn an observed sender into an authenticated member.

Native keeps its current database path, migrations, account authentication, lifecycles, errors, receipts and API. The existing `teamup_server.collaboration`, `liveness`, `ops_metrics` and `reconciliation_ledger` facades preserve their public symbols, including the original liveness wildcard exports and named constants. A host change requires the fencing and migration protocol in the collaboration requirements. Install the core wheel built from the same checkout with the Server. The core has no dependency on the Server, HTTP, provider SDKs or harness drivers.

## Room arrivals (#279)

Collaboration writes one durable arrival per other active member in the transaction creating a membership, including trusted recovery. Joining twice under the same membership has no additional effect. Leaving and rejoining creates a new generation. New rooms with only their creator produce no arrivals. A post-commit inbox signal carries no content. A board acknowledgment that makes pending arrivals readable signals that recipient once after commit, even if there are no pending messages. Repeating the acknowledgment sends no additional signal.

Clients opt into `member_joined` in the existing inbox kinds list. Defaults, message-only bulk acknowledgments and mention processing stay unchanged. Arrivals participate in the same ordered event cursor and limit. Each includes `event_id`, `kind`, `room_id`, the joiner's `member_id` and `role_description` snapshot, and the recipient's `recipient_membership_id` (32 lowercase hex digits, for Client authorization checks only). The role is untrusted display data. No message, task, DM or grant is created by the notice.

Reads and single-event acknowledgments require an active room, the original recipient membership generation and the current board acknowledgment. A missing or unauthorized event returns 404 on acknowledgment. Successful acknowledgments are idempotent. Rows persist for that generation, growing by one row per subsequent arrival, including when an older Client does not fetch them. Ending the recipient membership or archiving the room discards its rows. A later departure by the joiner leaves a still-authorized recipient's historical arrival intact.

To authorize local arrival reads, `GET /v1/rooms?include_membership=true` adds `arrival_readable` per membership. Only a true value with the original room and membership ID permits returning an arrival. This requires the current board acknowledgment and an active room, including child lease and private leadership grace checks. Missing evidence, including on an older server, withholds arrivals. This does not grant any other operation.

### Private room share tokens

See [shareable private-room tokens](focused-rooms.md#shareable-private-room-tokens-422)
for the four member-authenticated share operations and their compatibility rules.
Member-bound invitation tokens (`issue_token`) are retired: new issuance fails with
`invitation_token_retired`; previously issued tokens still redeem once through the
named invitation API.

New Clients submit handoff, confirm, invite and revoke-invitation operations
through the durable room-command queue. The Server must advertise those kinds in
`GET /v1/sync/capabilities`. If a required kind is absent, the Client returns
`unsupported_capability` naming the missing kind and asks the owner to upgrade the
Server; there is no direct-endpoint fallback. Upgrade the Server before using these
operations from a new Client.

An `invite` result is rebuilt from the inviter's own DM through the authorized DM
read. A retry returns the same result. If that message has expired or been purged
on replay, the Client returns the receipt's
`{room_id, invitation_id, message_id, dm_id, expires_at, status}` fields instead;
any other read error surfaces as `command_result_unavailable`. The
`revoke_room_invitation` result no longer includes `has_token`; it was an
output-only legacy flag, and new invitations carry no token.

## Presence and inbox hints

`teamup_core.Presence` supplies process-local, binding-scoped heartbeat observations. The Server preserves its existing Presence entry point. Inbox change subscriptions emit hints and periodic contact only. Each authenticated inbox read and acknowledgment uses the original token. A hint cannot authorize a wake.
