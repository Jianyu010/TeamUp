# HTTPS ingress configuration and readiness

This contract belongs to the [optional direct HTTPS deployment](team-https.md) and answers [issue #570](https://github.com/Jianyu010/TeamUp/issues/570). It follows the reverse proxy from [#7](https://github.com/Jianyu010/TeamUp/issues/7) and the loopback health probe of the [Server update worker](server-update-worker.md) from [#221](https://github.com/Jianyu010/TeamUp/issues/221).

Status: implemented by `scripts/ops/https_ingress/` and `deploy/Caddyfile`. A sign-in from a second device over a real network has not been observed yet.

## Use case

An operator runs TeamUp Server on loopback and Caddy in front of it. Today the operator sets six environment variables for Caddy and then has to work out which address to give teammates. A successful request to `127.0.0.1` says nothing about whether a teammate on another device can sign in, so a blocked port, a wrong certificate, or a proxy pointing at the wrong port is found by the first teammate who tries.

The operator needs three things from one supported command:

1. The exact origin to share and what teammates need in order to trust it.
2. A separate verdict for the backend, the certificate, the TLS listener, and the route through the proxy, with a loud failure for each.
3. An honest statement of whether a sign-in from outside this host has been seen through that origin yet.

## Ownership

| State | Owner | Write path | Readers |
| --- | --- | --- | --- |
| Ingress configuration (the env file) | Host operator | The operator edits the file | Caddy, the ingress command |
| Sign-in evidence log | Caddy (the ingress) | Caddy's access log for the sign-in route | The ingress command |
| Ingress state file | The ingress command's `check` | `check`, under a lock, by atomic replace | `status` |

- Provider of this contract: the host deployment tooling under `scripts/ops/` and `deploy/`. Release bundles carry wheels only, so the command and the Caddyfile exist on hosts that install them from a reviewed checkout, like the update worker.
- Affected callers: operators who run Caddy from `deploy/Caddyfile`, the deployment guide in both languages, and `tests/integration/test_https_proxy.py`.
- TeamUp Server and the Client are not callers. No HTTP route, request field, response field, stored row, or Client configuration key changes. The Server does not learn that a proxy exists.
- The state file is an operator report. Nothing may use it to authorize a request, admit a member, or choose a transport.
- Supported hosts: Linux and macOS. The command refuses to run on Windows. Caddy and the command run as the same OS account.

## Configuration

One env file holds every ingress value. Caddy receives it through `caddy run --envfile` or a process manager's environment file, and the ingress command reads the same file through `--env-file`.

| Variable | Used by | Required | Meaning |
| --- | --- | --- | --- |
| `TEAMUP_HTTPS_HOST` | Caddy, command | yes | DNS name teammates connect to. A DNS name only: an IP literal is rejected by the command. |
| `TEAMUP_HTTPS_PORT` | Caddy, command | no, default `443` | Port Caddy listens on. |
| `TEAMUP_HTTPS_PUBLIC_PORT` | command | no, default `TEAMUP_HTTPS_PORT` | Port teammates connect to, when a port forward in front of the host differs from the listening port. |
| `TEAMUP_HTTPS_BIND` | Caddy, command | no, default `127.0.0.1` | The one address Caddy binds. |
| `TEAMUP_TLS_CERT`, `TEAMUP_TLS_KEY` | Caddy, command | yes | Absolute paths to the certificate chain and its unencrypted private key. |
| `TEAMUP_UPSTREAM_PORT` | Caddy, command | yes | Loopback port of TeamUp Server. |
| `TEAMUP_HTTPS_TRUST` | command | yes | `private-ca` or `public-ca`. The operator's declaration of how teammates' devices trust the certificate. |
| `TEAMUP_TLS_CA` | command | with `private-ca` | Absolute path to the root CA certificate file that teammates receive as `ca_file`. An intermediate certificate is refused (`ca_not_root`). Forbidden with `public-ca`. |
| `TEAMUP_HTTPS_STATE_DIR` | Caddy, command | no | Absolute path to an existing directory for the sign-in evidence log and the state file. Without it Caddy writes no log, the command stores nothing, and `external` stays `pending` with reason `state_dir_unset`. |
| `TEAMUP_HTTPS_LOCAL_PEERS` | command | no | Comma-separated CIDR ranges whose sign-ins never count as external: a NAT gateway, a container bridge, a WSL or VM network on this host. |

Rules:

- File format: one `NAME=value` per line, LF line endings, no byte-order mark, no spaces around `=`, no `export`, blank lines and lines starting with `#` ignored. A value may contain only ASCII letters, digits, and `. _ - : / , @ + %`. Whitespace, quotes, `#`, `$`, backslashes, and braces are rejected, because Caddy substitutes the value into the Caddyfile as text and the readers disagree about quoting. A path that needs one of these characters cannot be used.
- The command rejects any other line, a duplicate name, and an unknown `TEAMUP_HTTPS_*` or `TEAMUP_TLS_*` name, and names the line number without echoing the value. An older command therefore rejects a variable added by a later contract version.
- A variable that is present but empty is an error for Caddy and for the command. Defaults apply only when the variable is absent. This keeps the existing rule that an empty `TEAMUP_HTTPS_BIND` can never bind all interfaces.
- `TEAMUP_HTTPS_BIND` is exactly one IPv4 or IPv6 literal. The unspecified addresses, host names, several addresses, and network prefixes such as `unix/` are rejected.
- Ports are decimal integers from 1 to 65535.
- With `--env-file`, a name from the table that is also set to a different value in the command's own process environment is an error: the process manager would give Caddy that other value. Without `--env-file` the command reads the names from its process environment.
- The state directory, when set, must be a real directory (not a symbolic link), owned by the account running the command, readable, writable and searchable by that owner, and writable by nobody else. Otherwise the configuration is invalid (`state_dir_unsafe`).
- The Server's loopback port also appears in the Server's own start arguments and, where the update worker is installed, in its `health_url`. This contract does not merge those; `backend` fails loudly when they disagree with `TEAMUP_UPSTREAM_PORT`.

### Change to the existing Caddy contract

The change that implements this contract updates `deploy/Caddyfile`, both editions of the deployment guide, and the fail-closed cases in `tests/integration/test_https_proxy.py` together.

- `TEAMUP_HTTPS_PORT` was required. It is now optional and defaults to 443. A present but empty value is still rejected. A Caddy that may not open a privileged port fails to start, as it does today when 443 is set explicitly.
- `TEAMUP_HTTPS_STATE_DIR` is new and optional. With the variable set that deployments use today (`TEAMUP_HTTPS_HOST`, `TEAMUP_HTTPS_PORT`, `TEAMUP_TLS_CERT`, `TEAMUP_TLS_KEY`, `TEAMUP_UPSTREAM_PORT`, and optionally `TEAMUP_HTTPS_BIND`), the new Caddyfile adapts to the same configuration as the previous one: no log, no new option, the same listener and routes. The sign-in log is configured only when the operator sets the variable. A present but empty value is rejected.
- The protocols the site serves do not change. An earlier draft of this contract turned HTTP/3 off; that is withdrawn, because an upgrade must not change what an existing proxy serves. A sign-in over HTTP/3 is logged with the peer address of its QUIC connection and is judged by the same rules.
- Caddy versions. The Caddyfile chooses between an empty snippet and the logging snippet by the variable alone, through an environment default, and uses no snippet arguments, whose syntax changed in Caddy v2.7. Without `TEAMUP_HTTPS_STATE_DIR` it therefore adds nothing that the Caddyfile before this contract did not need except a snippet definition and an import. Read from Caddy's parser source at v2.4.0 and v2.6.2, those versions substitute environment defaults before tokenizing, accept this snippet name, look an import up among the snippets first, and do not parse a snippet that is not imported; no version older than v2.11.9 has been run. With the variable set it uses `log_skip` (v2.8.0; named `skip_log` before) and the `mode` option of the file log writer (v2.9.0), so the sign-in log needs Caddy v2.9.0 or later; an older Caddy rejects the configuration at `caddy adapt`. The tests run against v2.11.9 only.
- Routes, headers, the bind rule, `admin off`, and `auto_https off` do not change.

## Sign-in evidence

Only the proxy sees the address a connection really came from, so the proxy is the witness.

- `deploy/Caddyfile` writes one JSON line per request to `POST /v1/auth/login` into `sign-ins.log` in the state directory and logs no other route. The line carries the time, the peer address of the connection, the request host, the method, the URI with any query string removed, and the response status. The Caddyfile deletes request headers, response headers, TLS session details, and the user identifier from the line. Bodies are never logged. Caddy offers only a delete list, so a test asserts the exact set of keys in a real line for the Caddy version the suite runs against, and the guide names that version.
- The log rolls at 1 MiB and Caddy keeps two rolled files, uncompressed. The command reads the current file and the two newest rolled files (Caddy v2.11.9 names them `sign-ins-<UTC time>-size.log`; the command takes any name `sign-ins-*.log` that is a regular file or a symbolic link to one), and nothing else in the directory. A symbolic link is followed under the current name and under a rolled name, and its target must be a regular file: a pipe, a device, a directory or a missing target counts as no log, and the command does not wait on it. Whether a name is read is decided on the file the command opened, not on the name. Following a link gives the command nothing new: only the account that owns the state directory can create a link in it, because the directory is refused when anybody else can write to it, the command opens the target as that account, and it prints nothing from the target beyond what a log in the directory would yield. Keep a link's target as private as the state directory: whoever can write the target can write sign-in lines, and the command reads them as evidence. A link does not keep the log somewhere else for long. Caddy rolls the log by renaming it, which renames the link itself to a rolled name, and then creates a new regular `sign-ins.log` in the state directory (observed on Caddy v2.11.9). When Caddy later removes an old rolled name that is a link, it removes the link and leaves the target file behind, so a linked log leaves sign-in data on the other volume that Caddy never trims. To keep the log on another volume, put the state directory there. The log holds teammates' addresses and sign-in times and stays in the operator-only state directory.
- The peer address is the address the connection came from (`remote_ip`): the TCP peer for HTTP/1.1 and HTTP/2, the QUIC peer for HTTP/3. The contract never uses a forwarded-for header or Caddy's `client_ip`, and the Caddyfile configures no trusted proxies, so a request cannot claim another address.
- A line is external evidence when all of these hold: status 200; method `POST`; URI exactly `/v1/auth/login`; a request host that names the advertised origin, that is `TEAMUP_HTTPS_HOST` (case-insensitive) with the public port, where a host without a port means 443; a finite time later than the baseline below and not more than five minutes after the check; and a peer address that is not local.
- An address is local when, after an IPv4-mapped IPv6 address is unmapped, it is loopback, link-local, unspecified, the bind address, inside `TEAMUP_HTTPS_LOCAL_PEERS`, or an address this host can bind a socket to at the time of the check. Declaring `TEAMUP_HTTPS_LOCAL_PEERS` adds to the bind test and never replaces it. The proxy logs the Host the client sent, not the port the client dialled. A line that does not parse, including a half-written last line, is ignored.
- If the host can bind an address it does not own (the command tries a documentation address), locality cannot be judged. `external` stays `pending` with reason `locality_unknown` until the operator lists the host's networks in `TEAMUP_HTTPS_LOCAL_PEERS`. On such a host the bind test says nothing, so only the declared networks and the fixed rules decide.
- Baseline: the first `check` that sees the current configuration fingerprint with `listener` ok stores that time. Only later lines count. When the fingerprint changes or the state file is lost, the baseline becomes the time of the next such check, so an old line can never verify a new configuration.

`verified` means: after the baseline, a client at a source address that is not local to this host completed TLS with this listener, sent the advertised name in its request, reached TeamUp Server through the proxy, and passed account login.

When `TEAMUP_HTTPS_PUBLIC_PORT` differs from the listening port, `verified` means only that a sign-in naming the advertised origin arrived from an address that is not local. The forward from the public port to the listening port is not probed, and a caller with valid credentials who can reach the listening port directly can send the advertised Host there and be counted. A Client configured with the listening port sends that port in its Host and is not counted. The command output states this whenever the two ports differ.

It does not prove that this was a second device, that the client verified the certificate, that the name resolves correctly in DNS (Caddy serves its one certificate whatever name the client asked for), or that every teammate's network reaches the host. A sign-in from the Server host itself counts as local when it arrives from one of the host's own addresses. It arrives from a different address, and would count, when it passes through a NAT hairpin, a container or VM network, WSL, or Caddy running in a container. The operator declares those ranges in `TEAMUP_HTTPS_LOCAL_PEERS`. A TCP forwarder on the Server host in front of Caddy makes every peer local, so `external` stays `pending`.

Further limits, stated in the guide:

- Only a fresh account login counts. A Client that already holds a session renews it on other routes and leaves no evidence. To verify, a teammate runs `login` once from another device.
- Failed logins are logged too, so someone who can reach the port can roll the log. Evidence is lost once it has left the current file and both kept rolled files before a `check` read it, which takes about 2 MiB of later login attempts. Run `check` soon after the teammate signs in.
- Anyone who can write the state directory can forge the evidence. The directory rule above limits that to the operator account, and the state grants nothing.

## Command

```sh
python -m scripts.ops.https_ingress check  --env-file /absolute/https.env [--json] [--require-external]
python -m scripts.ops.https_ingress status --env-file /absolute/https.env [--json] [--require-external]
python -m scripts.ops.https_ingress reset  --env-file /absolute/https.env
```

The command uses the Python standard library only and Python 3.11 or later. It does not import the update worker's internals.

`check` probes now, updates the state file, and prints the report. `status` makes no network connection, does not read the evidence log, and does not write: it validates the configuration and prints the report stored by the last `check`, or says that no check has run for this configuration. Its first line says that this is a stored result and how old it is, and that nothing was probed now. The report is shown whatever its age.

`reset` removes the state file under the lock and prints what it did as one line of text. It takes only `--env-file`; `--json` and `--require-external` belong to `check` and `status` and are a command-line error (exit 2) on `reset`. It is the supported way to clear a `verified` that the operator knows to be wrong, for example after learning that the address that signed in belongs to this host. The next `check` starts a new baseline, so sign-ins already in the log do not count again. Without a state directory `check` runs every local stage and stores nothing, `status` exits 4, and `reset` has nothing to remove.

### Checks

Each stage is reported separately.

| Stage | Runs when | What it does | Failure codes |
| --- | --- | --- | --- |
| `config` | always | Parses and validates the env file and the state directory. | `config_invalid`, `state_dir_unsafe` |
| `certificate` | `config` ok | Checks the files on disk with a handshake in memory between a server loaded with `TEAMUP_TLS_CERT` and `TEAMUP_TLS_KEY` and a client that verifies as described below. | `certificate_unreadable`, `key_unusable`, `key_world_readable`, plus the certificate codes of `listener` |
| `backend` | `config` ok | `GET http://127.0.0.1:<TEAMUP_UPSTREAM_PORT>/v1/version` directly, without proxy settings or redirects. | `backend_unreachable`, `backend_not_teamup` |
| `listener` | `config` ok | Connects to the bind address and listening port and completes TLS with server name `TEAMUP_HTTPS_HOST`. | `listener_unreachable`, `port_conflict`, `listener_certificate_differs`, `certificate_expired`, `certificate_not_yet_valid`, `certificate_name_mismatch`, `certificate_untrusted`, `ca_not_root`, `certificate_invalid`, `certificate_unreadable` (the certificate file or the CA file) |
| `route` | `backend` and `listener` ok | `GET /v1/version` through the proxy with `Host: TEAMUP_HTTPS_HOST` and compares the answer with the backend's. | `upstream_unreachable`, `wrong_upstream` |
| `external` | `config` ok | Reads the sign-in evidence. | never fails: `pending` or `verified` |

A stage whose condition is not met reports `skipped`.

Verification. The client side trusts only `TEAMUP_TLS_CA` for `private-ca` and this host's system trust store for `public-ca`, checks the host name, and applies the stricter rule of each supported Client Python on every Python version: strict X.509 checking, which the Client's Python applies from 3.13 on, and no partial-chain trust, which is the rule of Python 3.12. The chain must therefore end at a self-signed root in the trust file. When verification fails only because `TEAMUP_TLS_CA` holds an intermediate certificate, the code is `ca_not_root` and the report tells the operator to give teammates the root: a 3.13 Client would accept the intermediate and a 3.12 Client would refuse it. This is how this host's Python and OpenSSL verify. A teammate's device may differ, most of all for `public-ca`, where the trust stores are different machines' stores. The report prints the Python and OpenSSL versions used.

- `key_unusable`: the key file is missing, cannot be parsed, is encrypted, or does not belong to the certificate. The command never prompts for a passphrase. `key_world_readable`: the key file is readable by accounts outside its owner and group.
- `listener` first completes a handshake without verification to read the served leaf certificate, then one with verification. Order of verdicts: nothing accepts the connection within 5 seconds: `listener_unreachable`. Something accepts but does not complete TLS (not TLS, a TLS alert, or silence): `port_conflict`. `TEAMUP_TLS_CERT` cannot be read, so there is nothing to compare the served leaf with: `certificate_unreadable` with that path, as in the `certificate` stage. The served leaf differs from the first certificate in `TEAMUP_TLS_CERT`: `listener_certificate_differs`, which is the normal state after replacing the files until Caddy restarts. Otherwise the verification result decides. `certificate_expired` covers any expired certificate in the chain.
- When nothing accepts the connection the report tells the operator to read Caddy's own log: Caddy exits with its own error when the port is taken or the configuration is rejected.
- `backend` accepts a 200 response whose body is a JSON object with a `version` that is a string or null. A Server run from a checkout reports null.
- `upstream_unreachable`: the proxy answered 502, 503, or 504. `wrong_upstream`: any other answer that is not equal to the backend's.
- Limit: `/v1/version` carries only the build version. `route` cannot tell a second TeamUp Server of the same build from the right one, and with a null version it proves only that a TeamUp-shaped answer came back. The report says which applies. Closing this needs a Server instance identifier and is out of scope.
- Every network step has a 5 second timeout and ignores proxy environment variables. Probing finishes before the state lock is taken.

### External state

- `pending`: no external evidence since the baseline. The report gives the reason (`no_sign_in`, `local_only`, `locality_unknown`, `loopback_bind`, or `state_dir_unset`) and, for `local_only`, how many successful sign-ins in the current log came from this host, so the operator sees that their own test did not count.
- `verified`: external evidence exists. The report gives the time of the latest one and its age, and never prints the peer address. It never expires by age.
- When Caddy binds a loopback address the report says that only this host can connect, and `external` is `pending` with `loopback_bind` whatever the log holds.

`check` merges new evidence into the state file, so `verified` survives log rolling. The state file keeps the time and the peer address of the latest external sign-in. The address is never printed.

A stored `verified` is re-evaluated by every `check`:

- The state is bound to a fingerprint of the advertised origin, the bind address, the listening port, the upstream port, the trust mode, and the SHA-256 of the CA file. A change to any of them returns it to `pending`.
- The stored peer address is tested again against the current locality rules. If it is local now, for example because the operator added its range to `TEAMUP_HTTPS_LOCAL_PEERS` or the host gained that address, the state returns to `pending`. Removing the range later does not bring `verified` back.
- `reset` clears it on request.

The certificate is tracked separately: after the served leaf changes, the state stays `verified` but is reported as `verified before the current certificate` until a new sign-in arrives. The command learns of a new certificate only when a `check` sees it, so a sign-in that arrives after Caddy reloads but before the next `check` is still reported as older than the certificate. Run `check` right after reloading Caddy.

### Output

Text output, in this order: the origin to share; the listening address and port, with the loopback-only warning when it applies; the declared trust mode; for `private-ca` the SHA-256 of the CA file and a reminder that teammates set that file as `ca_file`; one line per stage with `ok`, `FAILED <code>` or `skipped` and a plain sentence saying what to do; the external state; the time of the check.

The origin is `https://<host>` when the public port is 443 and `https://<host>:<port>` otherwise, which is the form the Client stores for `server_url`.

`--json` prints one object:

```json
{
  "schema_version": 1,
  "checked_at": "2026-12-25T10:00:00Z",
  "origin": "https://teamup.corp.example",
  "public_port": 443,
  "listen": {"address": "10.8.0.5", "port": 443, "loopback_only": false},
  "trust": {"mode": "private-ca", "ca_file_sha256": "<hex>"},
  "verifier": {"python": "3.12.8", "openssl": "OpenSSL 3.0.15 3 Sep 2024"},
  "stages": {
    "config": {"result": "ok", "code": null},
    "certificate": {"result": "ok", "code": null, "not_after": "2027-03-01T00:00:00Z"},
    "backend": {"result": "ok", "code": null, "version": "0.3.2"},
    "listener": {"result": "ok", "code": null},
    "route": {"result": "ok", "code": null, "strength": "version"},
    "external": {
      "result": "pending", "reason": "local_only", "local_sign_ins": 1,
      "verified_at": null, "certificate_current": null
    }
  },
  "ready": {"local": true, "external": false}
}
```

`result` is `ok`, `failed`, or `skipped` for the first five stages and `pending` or `verified` for `external`. `route.strength` is `version` or `shape`. `trust.ca_file_sha256` is absent for `public-ca`. `verifier` holds the Python version and the OpenSSL version string of the host that ran the check; the text output prints them on the `Verified with:` line after the trust lines. When `config` fails, the object holds only `schema_version`, `stages.config`, and `ready` with both values false. For `status`, the object is the stored report. When none exists, `checked_at` is null, every local stage after `config` is `skipped`, `external` is `pending`, and both `ready` values are false. Consumers must ignore unknown keys.

The output never contains a private key or any byte of the key file, a password, a token, a request header, a peer address, or the content of the env file. A file path appears only for a file the command could not use, and only as the operator configured it.

### Exit status

| Code | Meaning |
| --- | --- |
| 0 | Every local stage is `ok` (`check`: now; `status`: in the stored report, whatever its age). External may be pending. |
| 1 | A local stage failed. Also `state_busy` and `state_unusable` (see State file): these print one line on standard error and no report, in text or JSON. |
| 2 | The configuration is invalid, the command line is wrong, or the host is unsupported. |
| 3 | Only with `--require-external`: every local stage is `ok` and external is `pending`. |
| 4 | `status` only: no check is stored for this configuration. |

`--require-external` suits a rollout step. It is not a monitoring signal, because only fresh sign-ins produce evidence.

### State file

`ingress-state.json` in the state directory, mode 0600, holding `schema_version`, the fingerprint, the baseline time, the time the current leaf certificate was first seen, the last report, and the time and peer address of the latest external evidence. It is the only place outside the sign-in log where a peer address is kept. `check` takes an exclusive advisory lock on a lock file in the state directory, which the operating system releases when the process exits, and waits at most 10 seconds for it (exit 1 with `state_busy`). When the state directory passes the configuration check and still cannot be read or written, for example because the file system is full or read-only or the directory changed after the check, the command prints `state_unusable` with the system's reason on standard error and exits 1 without a report; nothing is stored. Under the lock it reads the state, merges, writes and syncs a temporary file, and renames it over the old one. A leftover temporary file from a crash is removed by the next `check`. Two checks at once produce two complete reports in some order, and evidence found by either is kept.

A state file that is unreadable, has another `schema_version` or a different fingerprint, or holds a value of the wrong shape (a report without its stages, a time that is not a finite number, a verification without its peer) counts as no prior state; the command never fails on its content. The state file's `schema_version` is 2. It is separate from the `schema_version` of the report above, which is 1: the first numbers the file's own layout, the second the `--json` object. A state file written by the first version of this contract (state `schema_version` 1) counts as another version and is treated the same way. `status` then exits 4, and the next `check` replaces the file and starts a new baseline. Losing the state file therefore loses `verified` until a new sign-in arrives.

## Compatibility

- Older Client with a newer deployment, newer Client with an older deployment: unaffected. The Client's requests, `server_url`, and `ca_file` are unchanged, and the proxy forwards the same routes.
- Older Server behind the new Caddyfile: unaffected. The checks use `/v1/version`, which every released Server serves.
- New Caddyfile with an old env file: starts and serves as before, with no sign-in log. `TEAMUP_HTTPS_PORT` may stay or be removed. The command additionally needs `TEAMUP_HTTPS_TRUST` (and `TEAMUP_TLS_CA` for `private-ca`); Caddy ignores both.
- Old Caddyfile with a new env file: Caddy ignores the new names and writes no evidence log, so `external` stays `pending`. `check` cannot tell which Caddyfile is running. The guide tells operators to deploy both together.
- Stored data: no database change. The state file is new.
- The deployment keeps its scope: trusted members on a private network or VPN. This contract does not make the Server or the proxy suitable for the public internet.

## Verification limits

Automated tests run on loopback. They prove each failure code against real listeners, that a real Client sign-in made on the Server host through the real proxy leaves a real log line that is classified as local and keeps `external` pending, and that a line with a non-local peer address after the baseline moves it to `verified`. On one machine the non-local line is written by the test, because every real connection on loopback has a local peer. The own-address rule is tested by making one address bindable inside the test. The tests that need Caddy run only where a Caddy binary is supplied: no CI job supplies one, so they have run on a developer machine only. On Windows the command refuses to run, and CI checks that refusal on a real Windows host, in-process and as a separate process. The tests of the rules below the refusal (configuration, the backend, listener and route probes against loopback listeners, locality, evidence lines, the judgement of the outside sign-in, the shape of a stored report, rendering, and exit codes) run on Windows as well as Linux. Three kinds of test run on POSIX only: those that run the command with a state directory, which need the advisory lock and POSIX owner and mode bits; the test of key file modes; and those that expect the certificate stage to pass, because that stage refuses a world-readable key by POSIX mode bits and every Windows file fails that test. A test that needs no Caddy substitutes today's variable set into `deploy/Caddyfile` as text and asserts that no log is configured. A sign-in from a second device over a real network is not covered by automation and stays unverified until an operator observes it.
