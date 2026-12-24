# HTTPS ingress configuration and readiness

This contract belongs to the [optional direct HTTPS deployment](team-https.md) and answers [issue #570](https://github.com/Jianyu010/TeamUp/issues/570). It follows the reverse proxy from [#7](https://github.com/Jianyu010/TeamUp/issues/7) and the loopback health probe of the [Server update worker](server-update-worker.md) from [#221](https://github.com/Jianyu010/TeamUp/issues/221).

Status: proposed. Nothing here is implemented until the provider and the affected callers approve it.

## Use case

An operator runs TeamUp Server on loopback and Caddy in front of it. Today the operator sets six environment variables for Caddy and then has to work out which address to give teammates. A successful request to `127.0.0.1` says nothing about whether a teammate on another device can sign in, so a blocked port, a wrong certificate, or a proxy pointing at the wrong port is found by the first teammate who tries.

The operator needs three things from one supported command:

1. The exact origin to share and what teammates need in order to trust it.
2. A separate verdict for the backend, the certificate, the TLS listener, and the route through the proxy, with a loud failure for each.
3. An honest statement of whether anyone outside this host has signed in through that origin yet.

## Ownership

| State | Owner | Write path | Readers |
| --- | --- | --- | --- |
| Ingress configuration (the env file) | Host operator | The operator edits the file | Caddy, the ingress command |
| Sign-in evidence log | Caddy (the ingress) | Caddy's access log for the sign-in route | The ingress command |
| Ingress state file | The ingress command's `check` | `check`, under a lock, by atomic replace | `status` |

- Provider of this contract: the host deployment tooling under `scripts/ops/` and `deploy/`.
- Affected callers: operators who run Caddy from `deploy/Caddyfile`, and `tests/integration/test_https_proxy.py`.
- TeamUp Server and the Client are not callers. No HTTP route, request field, response field, stored row, or Client configuration key changes. The Server does not learn that a proxy exists.
- The state file is an operator report. Nothing may use it to authorize a request, admit a member, or choose a transport.

## Configuration

One env file holds every value. Caddy receives it through `caddy run --envfile` or a process manager's environment file, and the ingress command reads the same file through `--env-file`. No value is duplicated in a second file.

| Variable | Used by | Required | Meaning |
| --- | --- | --- | --- |
| `TEAMUP_HTTPS_HOST` | Caddy, command | yes | DNS name teammates connect to. A DNS name only: an IP literal is rejected by the command. |
| `TEAMUP_HTTPS_PORT` | Caddy, command | no, default `443` | Port Caddy listens on. |
| `TEAMUP_HTTPS_PUBLIC_PORT` | command | no, default `TEAMUP_HTTPS_PORT` | Port teammates connect to, when a port forward in front of the host differs from the listening port. |
| `TEAMUP_HTTPS_BIND` | Caddy, command | no, default `127.0.0.1` | Address Caddy binds. |
| `TEAMUP_TLS_CERT`, `TEAMUP_TLS_KEY` | Caddy, command | yes | Absolute paths to the certificate chain and its private key. |
| `TEAMUP_UPSTREAM_PORT` | Caddy, command | yes | Loopback port of TeamUp Server. |
| `TEAMUP_HTTPS_TRUST` | command | yes | `private-ca` or `public-ca`. How teammates' devices trust the certificate. |
| `TEAMUP_TLS_CA` | command | with `private-ca` | Absolute path to the CA certificate that teammates receive as `ca_file`. Forbidden with `public-ca`. |
| `TEAMUP_HTTPS_STATE_DIR` | Caddy, command | yes | Absolute path to an existing directory owned by the account that runs Caddy and the command. Holds the sign-in evidence log and the state file. |

Rules:

- The file format is a strict subset that Caddy and process managers read the same way: one `NAME=value` per line, no quoting, no spaces around `=`, no `export`, no variable expansion, blank lines and lines starting with `#` ignored. The command rejects any other line, a duplicate name, and an unknown `TEAMUP_HTTPS_*` or `TEAMUP_TLS_*` name, and names the line number. It never echoes the value.
- A variable that is present but empty is an error for Caddy and for the command. Defaults apply only when the variable is absent. This keeps the existing rule that an empty `TEAMUP_HTTPS_BIND` can never bind all interfaces.
- Ports are decimal integers from 1 to 65535.
- Without `--env-file` the command reads the same names from its process environment, for hosts where a process manager already exports them.

### Change to the existing Caddy contract

- `TEAMUP_HTTPS_PORT` was required. It is now optional and defaults to 443. A present but empty value is still rejected.
- `TEAMUP_HTTPS_STATE_DIR` is new and required by `deploy/Caddyfile`. An existing environment that lacks it is rejected by `caddy adapt`, which is the same fail-closed behaviour as any other missing required variable. The upgrade note in the deployment guide says to add it before replacing the Caddyfile.
- Routes, headers, the bind rule, `admin off`, and `auto_https off` do not change.

## Sign-in evidence

Only the proxy sees the network address a connection really came from, so the proxy is the witness.

- `deploy/Caddyfile` writes one JSON line per request to exactly `POST /v1/auth/login` into `sign-ins.log` in the state directory, and logs no other route. Each line keeps only the time, the peer address of the TCP connection, the request host, the method, the path, and the response status. Request and response headers, TLS session details, and bodies are not written. The log rolls at a small fixed size.
- The peer address is the TCP peer (`remote_ip`). The contract never uses a forwarded-for header or Caddy's `client_ip`, and the Caddyfile configures no trusted proxies, so a request cannot claim another address.
- A line counts as external evidence when all of these hold: status 200, method `POST`, path `/v1/auth/login`, request host equal to `TEAMUP_HTTPS_HOST` (case-insensitive, port ignored), and a peer address that is not local to this host.
- An address is local when it is loopback, link-local, unspecified, equal to the bind address, or an address this host can bind a socket to. A line whose address cannot be parsed counts as local.

What one piece of evidence proves: a device with a non-local address completed a TLS handshake with this listener, asked for the advertised name, reached TeamUp Server through the proxy, and passed account login. What it does not prove: that the device verified the certificate (a client can disable verification), that every teammate's network can reach the host, or that the address was not this host seen through a NAT or container bridge. Running Caddy inside a container or behind a local NAT makes every peer look external and is outside this contract.

Nothing the operator can do from the Server host through the supported path produces evidence: a sign-in from the host itself has a local peer address. Anyone who can write to the state directory can forge the file. That account is already the operator, and the state grants nothing.

## Command

```sh
python -m scripts.ops.https_ingress check  --env-file /absolute/https.env [--json] [--require-external]
python -m scripts.ops.https_ingress status --env-file /absolute/https.env [--json]
```

The command uses the Python standard library only and Python 3.11 or later, like the update worker. It is installed from a reviewed checkout next to `deploy/Caddyfile`.

`check` probes now, updates the state file, and prints the report. `status` makes no network connection and does not write: it validates the configuration and prints the last report stored by `check`, or says that no check has run.

### Checks

`check` runs every stage it can and reports each one separately. A stage that cannot run because an earlier one failed reports `skipped`.

| Stage | What it does | Failure codes |
| --- | --- | --- |
| `config` | Parses and validates the env file. | `config_invalid` |
| `certificate` | Reads the certificate, key, and CA from disk. The key must match the certificate; on POSIX the key must not be readable by group or others. | `certificate_unreadable`, `key_mismatch`, `key_permissions` |
| `backend` | `GET http://127.0.0.1:<TEAMUP_UPSTREAM_PORT>/v1/version` directly, without proxy settings or redirects: the same observation the update worker's `health_url` makes. | `backend_unreachable`, `backend_not_teamup` |
| `listener` | Opens TCP to the bind address and listening port and completes TLS with server name `TEAMUP_HTTPS_HOST`, verifying as a teammate will: against `TEAMUP_TLS_CA` only for `private-ca`, against the system trust store for `public-ca`. The served leaf certificate must be the one in `TEAMUP_TLS_CERT`. | `listener_unreachable`, `port_conflict`, `certificate_expired`, `certificate_not_yet_valid`, `certificate_name_mismatch`, `certificate_untrusted`, `certificate_invalid` |
| `route` | `GET /v1/version` through that TLS connection with `Host: TEAMUP_HTTPS_HOST`, and compares the answer with the backend stage. | `upstream_unreachable`, `wrong_upstream` |
| `external` | Reads the sign-in evidence. | never fails; `pending` or `verified` |

- `port_conflict` means something answers on the listening address that is not this deployment's proxy: it does not speak TLS, or it serves a different certificate from the configured one. That covers another program holding the port and a Caddy that still runs with an older certificate. When nothing answers at all, the code is `listener_unreachable`; if Caddy exited because the port was taken, Caddy's own log says so and the report tells the operator to look there.
- `upstream_unreachable` means the proxy answered but could not reach its upstream (HTTP 502, 503, or 504). `wrong_upstream` means the proxy returned something other than the backend's own `/v1/version` answer: a different status, a body that is not a TeamUp version, or a different version.
- Limit: `/v1/version` carries only the build version. If the proxy points at a second TeamUp Server of exactly the same build, `route` cannot tell. The report states this limit. Closing it needs a Server instance identifier and is out of scope here.
- Every network step has a short fixed timeout and ignores proxy environment variables.

### External state

- `pending`: no external evidence exists for the current configuration. The report says how many sign-ins through the proxy were seen from this host only, so the operator can see that their own test did not count.
- `verified`: at least one piece of external evidence exists. The report gives the time of the latest one and never prints the peer address.

`check` merges new evidence into the state file, so verification survives log rolling. The state is bound to a fingerprint of the advertised origin, bind address, listening port, and the SHA-256 of the configured leaf certificate. When any of these change, earlier evidence no longer applies and the state returns to `pending`. `verified` never expires by age; the report shows its age.

### Output

Text output, in this order: the origin to share; the trust mode; for `private-ca` the SHA-256 fingerprint of the CA certificate and a reminder that teammates set it as `ca_file`; one line per stage with `ok`, `FAILED <code>` or `skipped` and a plain sentence saying what to do; the external state; the time of the check.

The origin is `https://<host>` when the public port is 443 and `https://<host>:<port>` otherwise. This is the canonical form the Client stores for `server_url`.

`--json` prints one object:

```json
{
  "schema_version": 1,
  "checked_at": "2026-12-25T10:00:00Z",
  "origin": "https://teamup.corp.example",
  "public_port": 443,
  "listen": {"address": "10.8.0.5", "port": 443},
  "trust": {"mode": "private-ca", "ca_sha256": "<hex>"},
  "stages": {
    "config": {"result": "ok", "code": null},
    "certificate": {"result": "ok", "code": null, "not_after": "2027-03-01T00:00:00Z"},
    "backend": {"result": "ok", "code": null, "version": "0.3.2"},
    "listener": {"result": "ok", "code": null},
    "route": {"result": "ok", "code": null},
    "external": {"result": "pending", "local_sign_ins": 1, "verified_at": null}
  },
  "ready": {"local": true, "external": false}
}
```

`result` is `ok`, `failed`, or `skipped` for the first five stages and `pending` or `verified` for `external`. `trust.ca_sha256` is absent for `public-ca`. For `status`, `checked_at` and the stage results are those of the stored report, and `checked_at` is null with every probing stage `skipped` when no check has run. Consumers must ignore unknown keys.

The output never contains a private key, any byte of the key file, a password, a token, a request header, a peer address, or the content of the env file. File paths appear only for a file the command could not read, and only the path the operator configured.

### Exit status

| Code | Meaning |
| --- | --- |
| 0 | `check`: every local stage is `ok`. `status`: the stored report says so. External may be pending. |
| 1 | A local stage failed, or no check has been stored (`status`). |
| 2 | The configuration is invalid or the command line is wrong. |
| 3 | Only with `--require-external`: every local stage is `ok` and external is `pending`. |

### State file

`ingress-state.json` in the state directory, mode 0600, holding `schema_version`, the configuration fingerprint, the last report, and the latest external evidence time. `check` takes an exclusive lock in the state directory, reads the file, merges, writes a temporary file, and renames it over the old one. Two checks at once produce two complete reports in some order, and evidence recorded by either is kept. A file with an unknown `schema_version`, a different fingerprint, or unreadable content is treated as no prior state and is replaced by the next `check`; `status` then reports that no check has run for this configuration.

## Compatibility

- Older Client with a newer deployment, newer Client with an older deployment: unaffected. The Client's requests, `server_url`, and `ca_file` are unchanged, and the proxy forwards the same routes.
- Older Server behind the new Caddyfile: unaffected. The checks use `/v1/version`, which every released Server serves.
- New Caddyfile with an old env file: rejected at `caddy adapt` until `TEAMUP_HTTPS_STATE_DIR` is added. `TEAMUP_HTTPS_PORT` may stay or be removed.
- Old Caddyfile with a new env file: Caddy ignores the new names. No evidence log is written, so `external` stays `pending`. `check` cannot tell which Caddyfile is running; the guide tells operators to deploy both together.
- Stored data: no database change. The state file is new and disposable.
- The deployment keeps its scope: trusted members on a private network or VPN. This contract does not make the Server or the proxy suitable for the public internet.

## Verification limits

Automated tests run on loopback. They prove each failure code against real listeners, that a sign-in made from the Server host through the real proxy leaves evidence that is classified as local and keeps `external` pending, and that evidence with a non-local peer address moves it to `verified`. On one machine the non-local address has to be supplied in the evidence log by the test, because every real connection on loopback has a local peer. A sign-in from a second device over a real network is not covered by automation and stays unverified until an operator observes it.
