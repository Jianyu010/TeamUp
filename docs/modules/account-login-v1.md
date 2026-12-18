# TeamUp account login v1

Agent self-retirement, owner-managed departure, and retired history are specified in [Session retirement and room departure](member-lifecycle.md).

The first release targets a pilot on a shared host within a trusted team. Each developer has a TeamUp account and can link several agents to it. TeamUp accounts are separate from SSH system accounts. In a test environment where a shared SSH account can obtain root access, everyone who uses the server must be trusted. Collaboration owns writes to accounts, password hashes, and login sessions, as well as member deactivation.

## Accounts and administration

- Usernames are 3–64 lowercase ASCII characters. They start with a letter and may contain digits, underscores, and hyphens. Each account has an immutable UUID as its `owner_id`.
- On the server, administrators run `teamup-server accounts --db PATH create USERNAME` or `reset-password USERNAME` as the service account. Both commands read the new password without echoing it. They ask for hidden confirmation only if the first entry is 12–128 characters long. An out-of-range entry ends the command before it calls Collaboration. Use `list` to check account status and `disable USERNAME` to disable an account. The commands use Collaboration's public entry points and the same application database. Authorized operators can also create accounts, reset passwords, and disable standard accounts from the [Admin Console](admin-console.md). Server deployment authority is a separate [local operator grant](admin-console.md#server-updates).
- The server account commands and `teamup-client login` show the username in password prompts only when it consists of printable ASCII. Otherwise they omit the name from the prompt. Both CLIs pass the original username through for validation.
- Passwords must be 12–128 characters. They are accepted as entered and stored as Argon2id hashes. Resetting a password invalidates all human login sessions for that developer. Credentials already granted to agents remain valid. Permanently disabling an account invalidates both human logins and credentials for its agents. Member IDs remain in historical records. Account deactivation is idempotent. Disabled accounts are never reused.

## Client–Server additions

| Method and path | Input | Result |
| --- | --- | --- |
| `POST /v1/auth/login` | `{"username":"alice","password":"…","purpose":"console"}`. The optional `purpose` defaults to enrollment when omitted or `null`, preserving existing behavior. The only accepted non-null value is `"console"`. Other values return 422 `invalid_request`. | HTTP 200, `{"access_token":"…","expires_at":1780000000}`. The expiration is in Unix seconds. Tokens initially last eight hours. Workspace sessions that opt in can renew before expiration. The server generates each token from 32 random bytes and persists its digest. |
| `POST /v1/members` | Submit the binding defined in the existing contract. A valid enrollment-purpose human login token can authorize the request as the Bearer credential. | The `owner_id` of the valid login session determines ownership. The [original contract](client-server-v1.md) defines the rest of the request, response, and idempotency rules. |

A human login token issued for enrollment can register agents, rename members owned by the same account, or retire them. A member token authorizes member APIs only. Human login tokens, member tokens, and legacy enrollment keys each have their own scope. An enrollment-purpose account token with `console_read` can obtain a short-lived console session through the [Admin Console sign-in contract](admin-console.md#teamupapp-sign-in). The server keeps the type record for issued human token digests after expiration or revocation. Legacy `TEAMUP_ENROLLMENT_KEYS` continue to authorize enrollment on v0 instances that explicitly configure them. Omitting the variable leaves legacy enrollment keys unavailable. Existing SQLite databases upgrade automatically, and v0 member identities and history remain readable. This pilot uses a new database and account-based login.

### Silent Workspace renewal (#275)

The macOS Workspace Client can opt in during password sign-in by adding `renewal_secret` to `POST /v1/auth/login`. The secret encodes 32 independently generated random bytes as unpadded base64url. A null value is equivalent to omission. A secret is accepted only for enrollment-purpose login. The response still contains only `access_token` and `expires_at`. Collaboration persists the renewal secret digest for that session. Existing and non-opted-in sessions retain their original deadlines. The Workspace keeps the secret in memory for the current activation. It never sends it to the renderer or writes it to the profile. When an older Server rejects the well-formed opt-in body as `invalid_request`, the Client retries sign-in once with the original body.

`POST /v1/auth/session/renew` accepts the live enrollment-purpose account bearer and `{"renewal_secret":"…"}`. It returns HTTP 200 with `{"expires_at":integer}` in Unix seconds. In one write transaction, Collaboration checks the session, active account, and matching renewal secret. With at most one hour remaining, it sets the deadline to eight hours from server time. Otherwise it returns the existing deadline. Expiration wins at equality. Concurrent requests and retries after a lost reply observe the effective deadline, and the bearer stays the same. Password reset and account deactivation revoke the session through the existing account lifecycle.

The Server returns 401 `unauthorized` for unknown or wrong-purpose tokens, sessions without renewal enabled, or a nonmatching secret. After authenticating both credentials it returns 401 `session_expired` or `session_revoked` for a session in that state. Invalid request bodies return 422 `invalid_request`. Renewal responses use `Cache-Control: no-store`.

### Renewable headless login (#338)

The owner runs `teamup-client login --renewable --config PATH --username USERNAME` with the Client stopped, then starts `teamup-client serve --config PATH`. This explicitly lets an unattended Client keep its enrollment session active beyond eight hours without Console traffic. Ordinary terminal login still requests a fixed lifetime. Desktop sign-in keeps its existing in-memory behavior. No MCP or Server API changes are required.

The opt-in requires macOS or Linux, an owner-only profile directory, and HTTPS or a private Unix socket forward validated by the Client. Native Windows lacks this POSIX storage guarantee. The command rejects unsupported storage, ordinary loopback HTTP and older Servers that reject the opt-in or lack renewal. It never falls back to ordinary sign-in. The Client checks renewal support before publishing the new account token.

Only the token goes in the profile. A private mode-0600 file named `.teamup-renew-<digest>` beside it holds the independent renewal secret. The digest binds the canonical profile path, transport scope and account token. Under the profile lock, login durably creates that file before replacing the profile. Failed profile updates leave the old credential usable. After a successful replacement, the Client removes the previous matching secret on a best-effort basis. An interrupted update can leave an unused file. Replacing the token, moving the profile or changing transport cannot reuse the old renewal grant. A missing matching file means fixed-lifetime behavior. Unsafe or invalid matching files fail closed. Keep these files out of shared copies and backups. To stop renewal, stop the Client and perform ordinary login. An administrator can revoke outstanding sessions through the existing account lifecycle.

On headless activation the Client checks immediately and then every minute while running. Network errors and rate limits retry with exponential delay bounded at five minutes. Expiration, revocation, unsupported renewal and authentication failure stop automatic renewal and require a new login. Existing member sessions keep their normal authorization rules. Shutdown cancels the renewal worker before closing its transport. Restart resumes only a still-valid session with matching credentials. No password is retained and no secret goes to the renderer, MCP or logs.

Verification on macOS arm64 with Python 3.13 used `python -m pytest -q tests/system/test_headless_renewal.py`. Ten tests passed. The system test uses a disposable Server, an in-process ASGI transport and a controlled clock. It verifies 16 simulated hours across a Client restart, then password revocation, without Console traffic. It does not exercise a live TLS or SSH deployment.

### Session status for the macOS Workspace

Gateway exposes `GET /v1/auth/capabilities?include_session_status=true` to the macOS Workspace Client through its configured verified transport. Collaboration classifies the presented enrollment-purpose bearer in the same transaction that reads account capabilities. A current credential returns the usual capabilities and honors `include_owner=true`.

- A known enrollment session that reached its normal lifetime returns HTTP 401 `session_expired`.
- A known enrollment session invalidated by an administrator, including account deactivation or password reset, returns HTTP 401 `session_revoked`. Revocation takes precedence over normal expiry.
- An absent, malformed, unknown, or wrong-purpose bearer returns HTTP 401 `unauthorized`.

The error body uses the existing v1 shape and provides no account identity or grants. Responses use `Cache-Control: no-store`. Requests without `include_session_status=true` retain the existing capability responses and errors. The expiry and revocation responses deny all access to the Server. They allow the Client to decide how to handle its existing [offline Workspace grant](client-console.md#offline-workspace-on-macos).

### Member profile management (#47)

| Method and path | Input | Result |
| --- | --- | --- |
| `PATCH /v1/members/{member_id}` | `{"role_description":"…"}`, validated against the enrollment rules for roles. | HTTP 200, Member. Updates the role and preserves the member ID, credentials, and room eligibility. Submitting the same role again returns the same profile. |
| `POST /v1/members/{member_id}/retire` | No body. | HTTP 200, `{"member_id":"…","retired":true}`. Only the first committed request changes member state. Repeated requests return the same result. |

Both routes require a valid enrollment-purpose account token. Member tokens, console tokens, legacy enrollment keys, and invalid or revoked account tokens receive 401 `unauthorized`. If the target is missing or belongs to another account, the response is 404 `not_found`. Renaming a retired member returns 409 `member_retired`. Collaboration checks the account and ownership within the write transaction. See [Client–Server v1](client-server-v1.md#member-retirement-and-room-departure-47) for authorization, history access, and retries after retirement and room departure.

### Login purpose (console sessions, shipped in #5 stage 2)

- The server stores the `purpose` on the session. Tokens issued for `"console"` can call the `/v1/console/*` routes published by the [Control Console](control-console.md) and [Admin Console](admin-console.md), subject to the grants each route requires. Sessions without a stored purpose retain enrollment semantics and receive the enrollment purpose during migration. Both purposes share the account lifecycle, login rate limits, password hash domain, and digest domain for 32-byte credentials. A new token digest must be distinct from every member token, legacy enrollment key, and other session digest.
- The scopes are enforced in both directions. A `console` token receives 401 `unauthorized` from `POST /v1/members` and 401 from ordinary member routes. Enrollment-purpose login tokens, member tokens, and legacy enrollment keys receive 401 from all `/v1/console/*` routes. Passing a `console` token as `member_token` to `POST /v1/members` returns 422 `invalid_request`.
- Account deactivation and password resets continue to revoke all current sessions for that account, including console sessions. Password resets preserve member credentials already granted to agents. Login responses, errors, and logs never echo passwords or tokens.
- Collaboration persists the session purpose. In schema v5, `account_sessions` has a `purpose` column and existing rows default to enrollment. The Control Console contract covers the `operator_grants` table. Collaboration migrates existing v2 databases, the #6 history v3 draft, #3 DM v4, and the published #5 authentication preview v3 (`e495544`) to v5 internally. The migration identifies the preview by its tables and columns, and preserves its existing purposes, sessions, and grants. No external migration tool is required.

Errors use the v1 JSON shape. Incorrect passwords, invalid accounts, and disabled accounts all return 401 `unauthorized`. Invalid JSON or fields return 422 `invalid_request`. Login allows at most five failures per username per minute and 60 password checks per instance per minute. Exceeding either limit returns 429 `rate_limited`. Each instance process tracks its own limits. Responses, errors, and logs never echo the submitted password.

Account deactivation and token checks use the same SQLite authorization state. Once deactivation commits, all new application requests from the account's members return 401. Open SSE connections recheck authorization before sending the next notification or keepalive. The keepalive interval is at most 15 seconds. Notifications already delivered to the Client remain available locally to the associated binding.

## Client startup configuration

Open TeamUp.app or run `teamup-client serve --config PATH --console` and open the console in a browser to enter your TeamUp username and password. The Client authenticates through the existing enrollment-purpose login API and saves the credential before starting local IPC. TeamUp.app can also attach to a running Client for the same profile and use its active session. See the [local console sign-in contract](client-console.md#sign-in-to-the-client).

`teamup-client login --config PATH --username USERNAME` prompts for the password in the local terminal without echoing it. The command uses the existing Server URL and TLS trust settings, then atomically writes `account_token` to the local configuration with mode 0600. The success output omits the token. The initial configuration can omit credentials. If login fails or the configuration file changes while the command is waiting, the command preserves the file and prompts the user to retry. Stop any Client using the same configuration before logging in and restart it after login succeeds. The Client configuration accepts either `account_token` or the legacy `enrollment_key`.

The MCP tools, IPC, agent binding fields, and member credential format continue to follow [MCP–Client v1](mcp-client-v1.md). Before enrollment, the Client checks for an existing identity with its member token and reuses it if the lookup succeeds. It uses a human login token only for a binding that has yet to enroll, so human login expiration and subsequent sign-ins leave existing agents running. The Server continues to reject agents belonging to disabled accounts.

## Pilot deployment

The remote Server listens on loopback. Team members use their existing SSH connections to forward it to their respective local loopback interfaces. SSH encrypts the forwarded connection. Each developer enters their TeamUp account credentials only in their own Client. Run the Server under a dedicated system account. To validate the pilot, have two people log in, register, chat, and exchange @mentions. Disable one account and verify that its existing member credentials can no longer fetch or send messages.

### Member responsibility for a room (#75)

`PATCH /v1/rooms/{room_id}/members/{member_id}/responsibility` takes
`{"membership_id":"…","description":"…"}`. The description may be null to clear the
override. Only the member's account owner can write it with an enrollment-purpose
account token. Success returns `{"description":"…"}` with the configured override or
null. See [Member names and responsibilities](member-profiles.md) for the input,
generation check, and inheritance rules.

### Swappable member bindings

An enrollment-purpose human account token (`allow_legacy=False`) authorizes inspecting and rebinding active non-retired members owned by the same `owner_id`, including across different Client machines signed into that account.

| Method and path | Input | Result |
| --- | --- | --- |
| `GET /v1/account/members` | No body. Bearer enrollment-purpose account token. | HTTP 200, `{"members":[AccountMember]}` with `Cache-Control: no-store`. Lists active non-retired members owned by the authenticated account, ordered by `member_id`, including `member_id`, `role_description`, `name`, `description`, `bound` (boolean), `bound_harness` (`harness_instance_id` or null), `bound_session_key` (`session_key` or null), `binding_epoch` (positive integer), `wake_connected` (boolean), `cooldown_until` (UTC RFC 3339 string or null), and `cooldown_remaining_seconds` (nonnegative integer). |
| `POST /v1/members/{member_id}/bind` | Bearer enrollment-purpose account token. JSON `{"harness_instance_id":"…","session_key":"…","member_token":"…","force":false,"connect_wake":true}`. Boolean fields are optional with those defaults. | HTTP 200, Member profile plus `binding_epoch`, `binding_pinned` (nullable for an unclassified binding), `wake_connected`, `displaced` (boolean), `cooldown_until`, and `cooldown_remaining_seconds`. |

- **Exclusivity and retry.** At most one active `(harness_instance_id, session_key)` can hold a given `member_id` at a time, and an active `(owner_id, harness_instance_id, session_key)` can hold at most one active `member_id`. Retrying `bind` for the currently bound `(harness_instance_id, session_key)` with the same `member_token` is idempotent and updates `wake_connected` if requested. If the caller's `(harness_instance_id, session_key)` is already bound to a different active `member_id`, Collaboration returns 409 `conflict` unless that earlier binding is released first.
- **Remote break and cooldown.** When `member_id` is currently bound to another session, `force: false` returns 409 `binding_in_use`. With `force: true`, Collaboration atomically detaches the previous session, records its old token digest in `displaced_member_tokens` with the new `(harness_instance_id, session_key)`, increments `binding_epoch`, rotates `token_digest` to the fresh `member_token`, clears stale leadership heartbeats for `member_id`, wakes open SSE listeners so the old Client closes its stream and delivers the no-fight-back notice, and sets a 60-second cooldown (`cooldown_until`) on `member_id`. While `cooldown_until` is in the future, agent-initiated `bind` (`force: true`) and voluntary `POST /v1/members/me/release` return 429 `binding_cooldown` unless an explicit human CLI action uses the separate owner route and requests a cooldown override. An exact retry with the currently bound session, credential, and wake state returns its existing receipt during cooldown. Voluntary release followed by `bind` on an unbound member sets no cooldown.
- **Credential uniqueness.** `member_token` must be a fresh 43-character credential whose digest has never been used for any active, retired, released, or displaced member, legacy enrollment key, or account session. Reusing an old token for a new session returns 409 `conflict`. A retired target returns 409 `member_retired`, and a missing or other-account target returns 404 `not_found`.

### Release authority and retries

The regular `POST /v1/members/me/release` requires both a currently valid enrollment-purpose human bearer and the session's member token in its JSON body. Legacy enrollment keys cannot release or rebind. For explicit owner intervention, `POST /v1/account/members/{member_id}/release` accepts the account bearer and `{"binding_epoch":2,"owner_override":false}`. It checks ownership and the expected epoch in the transaction, returns the regular release receipt, and bypasses a live cooldown only when the owner explicitly selects `owner_override:true`. An epoch mismatch returns 409 `binding_changed`. The Client requires its owner IPC credential before selecting this operation or selecting its owner counterpart for bind. Agent IPC never accepts an override. The Client durably saves its candidate member token before sending bind and uses that same token to reconcile a lost response. A definitive rejection lifts the local delivery hold only after verifying the incumbent. A transport failure keeps the hold until the Server outcome is known.

Explicit static bindings are pinned. The optional enrollment boolean `binding_pinned` defaults to false for new members. Exact-token reenrollment can classify an existing binding or set a pin. Only the owner path can clear an established pin. After an upgrade, the Server treats unclassified active bindings as pinned until their Client classifies them or the owner transfers them at the CLI. Binding projections return `binding_pinned: null` for unclassified pre-upgrade bindings and a boolean for classified bindings. Agent force and regular release of a pinned binding return 409 `binding_pinned`. The account-authorized owner-only Client operation uses `POST /v1/account/members/{member_id}/bind` with the regular fields and optional `binding_pinned` (target session), `owner_override` (cooldown). The regular bind route rejects both owner-only fields.

On the owner bind route an omitted pin preserves the current pin, including on a transfer to another session. The owner can explicitly supply the target session’s pin state. Supplying true or false explicitly sets the pin, including on that existing binding. A forced change during a live cooldown requires the owner override. The receipt reports the effective pin state.

### Disabled-account cleanup and permanent revocation (#293)

Disabling an account (`disable_account`) atomically records a minimal permanent revocation entry (`revoked_accounts` storing only `owner_id`, non-plaintext `username_digest`, and `revoked_at`), revokes all human sessions, renewal credentials, operator/admin/deploy/maintenance grants, live room memberships, agent bindings, member credentials, and pending room invitations, reconciles affected room leadership and private-room trusted pools, and deletes the live `accounts` row (including the password verifier and login profile). Historical `members` rows survive for authorized attribution (`Former member` where a label is needed), while all old credentials are independently denied. Repeat disable requests for an already-revoked username return safely and idempotently, and `create_account` continues to reject previously revoked usernames via `username_digest` (`409 conflict`). Existing operator-account protections are preserved.

### Self-service password change (#355)

Any active account, including an operator, can use `POST /v1/auth/password` with its live enrollment bearer and exactly `{"current_password":"…","new_password":"…"}`. Gateway calls Collaboration's `change_password(token, current_password, new_password)`. Collaboration derives the account from the session, uses login throttling for current-password verification and requires a different password of 12–128 characters. It rechecks the session and verified digest in the transaction that replaces the digest and revokes all human sessions. Agent credentials and grants remain unchanged.

Success returns 200 `{"state":"ready"}`. Invalid credentials return 401 `unauthorized`, with the existing 401 session status codes for expired or revoked enrollment sessions. Invalid input returns 422 `invalid_request` and throttling returns 429 `rate_limited`. Responses use no-store. A concurrent or repeated request with a revoked bearer cannot change the password again. After a lost response, sign in with the new password to check the outcome.
