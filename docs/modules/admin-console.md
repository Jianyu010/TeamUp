# TeamUp Admin Console

Gateway provides the browser routes. Collaboration owns accounts, operator grants, session checks, and credential updates. The Client Console discovers access through Gateway and opens the configured Server's console. The Server Console uses the existing, separate console-purpose sign-in.

## Access and navigation

- The Client checks `GET /v1/auth/capabilities` with the current enrollment-purpose account token. The response is `{"admin":true}` when an active account has `console_read`, and `{"admin":false}` otherwise. Expired, revoked, member, legacy enrollment, and console credentials return 401.
- The local Client exposes the configured Server's `/console/` URL only after a positive check. It omits the Admin entry if the Server is unreachable, runs an older build, or denies access. The Client keeps the enrollment session separate from the Admin session. On macOS, **View → Admin** and the button beside **Live** open or focus a dedicated Admin window inside TeamUp.app. Both entry points recheck access before opening or focusing it. The browser-based Client opens the same Server Console in a browser tab.
- The standalone Server console displays a TeamUp sign-in first. The user signs in with their TeamUp username and password. `GET /v1/console/capabilities` requires a valid console session and `console_read` and returns `{"maintenance":boolean,"accounts":boolean,"server_updates":boolean}`. Rooms and the public CI dashboard are available to console operators. Server Dashboard appears for operators with `maintenance_read`, `logs_read`, or `server_deploy`. Health and room load require `maintenance_read`. Redacted events require `logs_read`. Room transcripts retain the existing per-room grant. Existing `/console/` and `/dashboard/` links continue to work.
- The macOS Admin window uses a sandboxed renderer and an in-memory session separate from the Client Console. It loads the configured Server's console page, assets, and published console operations. It also permits the existing CI dashboard frame and its resources. Navigation outside those views, pop-ups, downloads, and renderer permission requests are blocked by the desktop app. TeamUp.app starts the Admin session from the current Client sign-in.
- The client-side capability is for presentation. Collaboration checks the correct session class, expiry, account status, and relevant grants on each protected Server request. Successful capability and admin responses use `Cache-Control: no-store`. The CI dashboard is embedded from its fixed GitHub Pages origin and receives no TeamUp credentials.

## TeamUp.app sign-in

`POST /v1/auth/console-session` accepts a live enrollment-purpose account bearer and no request body. Collaboration checks the account and `console_read` and issues a fresh console-purpose credential for that same account in one transaction. The 200 response contains `{"access_token":string,"username":string,"expires_at":integer}` with `Cache-Control: no-store`. The expiration is the earlier of one hour from issuance and the enrollment session's expiry. Password resets and deactivation revoke both sessions. Each protected route continues to check its current grants. Invalid, expired, wrong-purpose, and legacy credentials receive 401. A live account without `console_read` receives 403. A request with a body receives 422.

The local Client requests this credential over HTTPS or its configured private SSH Unix socket. The Admin window uses the same private socket for Server pages and API requests when the Client profile specifies one. For HTTPS, the window verifies the Server certificate through macOS. A bare HTTP profile uses the existing explicit sign-in. TeamUp.app receives it only over the authenticated private Client socket and checks the configured Server destination again. A restricted preload delivers the credential to the Admin window's exact Server main frame. The Client renderer, CI frame, and any other renderer cannot use that bridge. The credential lives in the Admin page's memory. Sign-out clears it. Reopening Admin or signing in again there uses the current Client sign-in.

## Accounts

A persistent account-management grant belongs to an account's immutable owner ID. Server-local operators use `teamup-server accounts --db PATH grant-account-admin USERNAME` and `revoke-account-admin USERNAME`. These commands are idempotent and independent of existing grants. An account needs both `console_read` and the account-management grant for the Accounts tab. Credential resets, restarts, schema upgrades, and deployments preserve the grant. No username is assigned this grant by application code.

| Method and path | Input | Success |
| --- | --- | --- |
| `GET /v1/console/accounts` | None | 200 `{"accounts":[{"username":string,"disabled":boolean,"can_reset_password":boolean,"can_disable":boolean}]}`, sorted by username |
| `POST /v1/console/accounts` | `{"username":string,"password":string}` | 201 `{"username":string}` |
| `POST /v1/console/accounts/{username}/password` | `{"password":string}` | 200 `{"username":string}` |
| `POST /v1/console/accounts/{username}/disable` | None | 200 `{"username":string}` |

These routes require a console-purpose session, `console_read`, and the account-management grant. Create makes a standard account. Web administrators can reset passwords and disable standard accounts. Accounts with any operator grant are protected from credential resets and disablement through the web interface, including the signed-in operator. Local CLI administration retains its existing authority. The same owner transaction checks the session, actor grants, target grants, and account state and applies the write. Local CLI and Gateway use the same owner mutation methods. The account list never includes passwords, token values or digests, or owner IDs.

Username and password rules and session revocation follow [account login](account-login-v1.md). Reset revokes all of the target's human sessions and preserves Agent credentials. Disable is idempotent and revokes human sessions and Agent access. Duplicate creation or resetting a disabled account returns 409, missing targets return 404, invalid input returns 422, and a valid console credential with insufficient authority returns 403. Absent, wrong-purpose, expired, or revoked credentials return 401.

The deployment owner explicitly grants account management to the already-authorized pilot operator. Verify standard accounts have no Client entry and cannot read or write account data. Verify the administrator can create a standard account, reset its password, and disable it. Check that operator grants and pilot data survive an upgrade.

The supplied [HTTPS proxy](team-https.md) forwards the exact console pages and assets alongside the API. The browser must trust the configured Server certificate.


## Server updates

Collaboration owns the account-level `server_deploy` grant. The local account CLI exposes idempotent `teamup-server accounts --db PATH grant-server-deploy USERNAME` and `revoke-server-deploy USERNAME` commands. The grant is stored by immutable account owner ID and persists across resets, restarts, and upgrades. An account with this grant has the same protection from web credential resets and disablement as other operators. No account receives it implicitly. The grant requires `console_read` to use in Admin. It does not confer health, log, transcript, or account-management permissions.

The Server Dashboard shows the running build and the newest eligible final and development releases above it, with a **NEW** indicator when either is available. Eligibility comes from the host deployment runner's verified catalog for the supported Server package and host. The Admin module orders TeamUp's published `X.Y.Z` and `X.Y.Z.devN` versions numerically, with development releases preceding the final of the same version. It shows the newest in each channel without a channel toggle. The running build is the installed Server package version reported by the same process as `GET /v1/version`. An unknown build cannot be updated from the dashboard.

Gateway registers the console update operations through the Admin update module. The module checks session and scope through Collaboration on each request and rechecks before submitting a new job. The deployment runner owns the eligible release identities, durable acceptance, concurrent execution, and job outcomes. The optional deployment configuration `TEAMUP_SERVER_UPDATE_SOCKET` supplies the host-configured Unix socket. The browser has no direct access to it. Only deployment operators see job details. The host process continues an accepted job across Server restarts or later grant revocation.

| Method and path | Input | Success |
| --- | --- | --- |
| `GET /v1/console/server-updates` | Optional `job_id` query, lowercase UUIDv4 | 200 `{"running_version":string|null,"availability":"available"|"unavailable","can_deploy":boolean,"releases":[Release],"job":Job|null}` |
| `POST /v1/console/server-updates` | `{"version":string,"release_id":string,"expected_version":string,"job_id":string}` | 202 `{"job":Job}` |
| `GET /console/server-updates.js` | None | 200 same-origin dashboard script |

A valid console-purpose session and `console_read` are required for both API routes. `server_deploy` is also required for submission and explicit `job_id` queries. For default reads, `job` is the latest host job for authorized deployment operators, or null if there is no accessible job. With `job_id`, the runner supplies that durable receipt when present. The response omits other job information when the receipt is absent. `can_deploy` reflects the current grant. `availability` is `unavailable` when the host runner or catalog cannot be read, or when the Server build is unknown. A readable job can still be returned when the catalog is unavailable.

`Release` has `version`, `channel` (`final` or `development`), and `release_id`. The selector is the lowercase SHA-256 hex of the UTF-8 string `version + "\n" + commit + "\n" + sha256` from the host catalog. The route resolves the selected identity from the catalog and checks `expected_version` against the running build before submitting a new job. The runner independently rechecks the exact identity and expected version when accepting the job. Request bodies accept exactly the documented fields. No request can provide an artifact URL, path, or command.

`Job` has `job_id`, `state`, `version`, `previous_version`, `observed_version` (nullable), and `failure` (nullable bounded code). States are `queued`, `staging`, `planned`, `restarting`, `completed`, `failed`, `rolled_back`, and `rollback_failed`. The job does not include the release source, actor identity, environment, filesystem paths, or raw diagnostics.

Both routes, including errors, use `Cache-Control: no-store`. Missing, expired, revoked, and wrong-purpose credentials yield 401 `unauthorized`. A live console session without the required grant yields 403 `forbidden`. Invalid input yields 422 `invalid_request`. A changed selection, stale expected version, different request using the same job ID, or active conflicting job yields 409 `conflict`. A missing or unreachable runner on submission yields 503 `update_unavailable`. Retrying the identical body with the same UUID returns the previously accepted job, even if the catalog changed or the Server restarted. Clients can recover a lost acceptance reply by reading status for that UUID.

The dashboard asks for explicit confirmation after showing the current and target versions, recovery snapshot, maintenance notice, restart, brief disconnect, and rollback behavior. The browser never resends a write during reconnect. It polls authorized status reads, displays the running build and the persisted outcome when the service returns, and leaves a failed rollback visible as a distinct outcome. An operator reopening or signing back into the dashboard can read the latest job without browser persistence. The same-origin Admin page and exact API allowlist are shared by the browser, the macOS Admin window, and the private SSH proxy.
