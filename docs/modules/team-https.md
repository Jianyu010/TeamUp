# Optional direct HTTPS access for TeamUp

[简体中文](team-https.zh-CN.md)

This is an optional deployment for the [trusted team pilot](team-pilot.md). Caddy terminates TLS on the server, and members on a private network or VPN connect to TeamUp using a stable DNS name. Members can connect without an SSH tunnel. The [Client–Server v1](client-server-v1.md) and [Account login v1](account-login-v1.md) contracts still apply, and TeamUp Server still listens only on loopback. The live pilot continues to use SSH tunnels. Automated acceptance tests (`tests/integration/test_https_proxy.py`, `test_https_ingress.py`, and `test_https_ingress_caddy.py`) cover this setup on loopback. The [ingress readiness contract](https-ingress-readiness.md) defines the configuration file and the operator command described below. A live deployment and access from a second device are still unverified.

## Prerequisites and scope

- This deployment is for trusted members on a private network or VPN. Bind to the server's private or VPN interface and keep the service off the public internet and production networks.
- The private network or VPN must resolve a stable DNS name to a fixed server address. Temporary hostnames or rotating addresses invalidate the certificate and Client configuration. Treat a DNS name change as a redeployment.
- TeamUp Server still listens only on `127.0.0.1` and receives requests from the reverse proxy on the same host. The Server retains responsibility for login, member tokens, authorization, and suspension.

## Server configuration

### DNS and certificates

The administrator supplies a matching certificate and private key.

- Everyone uses the same DNS name. It must match `TEAMUP_HTTPS_HOST` (the site's Host matcher) and appear in full in the certificate's subject alternative name (SAN), for example `teamup.corp.example`. A request to a bare IP address will fail the Host match. This setup supports DNS names only and requires no IP entry in the SAN.
- When changing the DNS name or certificate, replace the certificate and matching private key together, then restart Caddy. Replacing either one on its own can cause startup or TLS handshake failures.
- Set the private key's file permissions to `0600` so only the user running Caddy can read it. Keep the key on the server.

### Caddy

`deploy/Caddyfile` reads deployment settings from environment variables. Keep them in one env file that only the operator can edit, and give the same file to Caddy and to the readiness command. Start from [`deploy/https.env.example`](../../deploy/https.env.example). Write one `NAME=value` per line with no quotes and no spaces. A value may contain only letters, digits, and `. _ - : / , @ + %`.

| Variable | Meaning |
| --- | --- |
| `TEAMUP_HTTPS_HOST` | DNS name members connect to. It must match the certificate and is used for Host validation. |
| `TEAMUP_HTTPS_PORT` | HTTPS listening port. Optional, default 443. |
| `TEAMUP_HTTPS_PUBLIC_PORT` | Port teammates connect to, only when a port forward in front of the server differs from the listening port. Optional, defaults to the listening port. Read by the readiness command only. |
| `TEAMUP_HTTPS_BIND` | Explicit bind address on the server, such as the IP of a private or VPN interface. If unset, Caddy binds to loopback at `127.0.0.1`. If set to an empty string, Caddy rejects the configuration. Neither case binds to all interfaces. Caddy uses an explicit address as supplied. |
| `TEAMUP_TLS_CERT`, `TEAMUP_TLS_KEY` | Absolute paths to the certificate and private key files. |
| `TEAMUP_UPSTREAM_PORT` | TeamUp Server's loopback port (8765 in the default deployment). |
| `TEAMUP_HTTPS_STATE_DIR` | Optional. Absolute path to an existing directory that only the operator account can write. When it is set, Caddy writes the sign-in log there and the readiness command keeps its last result there. When it is not set, Caddy keeps no sign-in log and the outside sign-in can never be verified. |
| `TEAMUP_HTTPS_TRUST` | `private-ca` or `public-ca`: how teammates' devices trust the certificate. Read by the readiness command only. |
| `TEAMUP_TLS_CA` | With `private-ca`, the absolute path to the root CA certificate file you give teammates as `ca_file`. Use the root, not an intermediate certificate. Leave it out with `public-ca`. |
| `TEAMUP_HTTPS_LOCAL_PEERS` | Optional comma-separated networks that belong to this server, such as a container bridge, a WSL or VM network, or a NAT gateway. Sign-ins from them never count as coming from outside. |

- `admin off` disables the Caddy admin endpoint. `auto_https off` disables automatic certificate management and HTTP redirects. TLS uses the certificate and key you supply.
- The required variables fail closed. Site-level `vars` directives mirror `TEAMUP_HTTPS_HOST`, `TEAMUP_TLS_CERT`, `TEAMUP_TLS_KEY`, and `TEAMUP_UPSTREAM_PORT`. If any is unset or empty, the corresponding directive has too few arguments and `caddy adapt` exits with an error, rejecting the entire configuration. See the verification details below for the tests on Caddy v2.11.9.
- `TEAMUP_HTTPS_PORT` defaults to 443 only when it is unset. An explicit empty value is rejected in the same way. So is an empty `TEAMUP_HTTPS_STATE_DIR`.
- `TEAMUP_HTTPS_BIND` also fails closed. The Caddyfile expression `{$TEAMUP_HTTPS_BIND:127.0.0.1}` uses the default only when the variable is unset. An explicit empty string expands to an empty argument, leaving the site-level `vars teamup_https_bind` directive short of arguments. Caddy rejects the configuration instead of listening on all interfaces.
- Caddy proxies `/v1/*`, `/console/`, `/dashboard/`, and the exact console asset paths to the loopback Server at `127.0.0.1:$TEAMUP_UPSTREAM_PORT`. Other paths return 404. Caddy stops reusing an idle connection to the Server after 2 seconds (`keepalive 2s`, where Caddy's default is 2 minutes), which is well before the Server closes it in normal running, as the [idle connection rule](client-server-v1.md#idle-connections-724) requires, and a Server stop or restart is outside that rule; `tests/integration/test_https_proxy_idle.py` checks the value without Caddy and the behavior with it.
- Caddy forwards the `Authorization` header unchanged. The backend handles authentication and authorization according to the contract.
- When `TEAMUP_HTTPS_STATE_DIR` is set, Caddy writes one line to `sign-ins.log` in the state directory for each `POST /v1/auth/login` and logs no other request. The log records teammates' addresses and sign-in times, so keep the directory private to the operator account. This needs Caddy v2.9.0 or later: `log_skip` exists since v2.8.0 (it was `skip_log` before) and the log file `mode` option since v2.9.0. Without the variable the Caddyfile uses nothing newer than snippets and environment defaults. Only v2.11.9 has been tested. The line holds the time, the connection's source address, the host name, the path, and the status. It holds no headers and no request body. The file rolls at 1 MiB and Caddy keeps two older files, which the readiness command reads as well.
- Caddy streams SSE (`/v1/events`) immediately by default. No buffering or redirects are configured. SSE provides hints, and the durable inbox recovers events after a dropped frame. Reconnect behavior stays the same.

Run Caddy under a process manager such as systemd, as the same account that runs the readiness command, and give it the env file. A variable that the process manager also sets takes precedence over the file, so set these variables in the file only.

```sh
caddy run --config /opt/teamup-pilot/Caddyfile --adapter caddyfile --envfile /etc/teamup/https.env
```

Upgrading an existing setup: the new Caddyfile starts with the variables you already set and serves exactly what it served before, with no sign-in log. This was checked on Caddy v2.11.9; run `caddy adapt` with your env file before you restart an older Caddy. To use the readiness command, add `TEAMUP_HTTPS_TRUST` and, for a private CA, `TEAMUP_TLS_CA`. To let it verify an outside sign-in, create the state directory, add `TEAMUP_HTTPS_STATE_DIR`, and restart Caddy.

### Check readiness and get the address to share

Run the readiness command on the server from a reviewed checkout, with Python 3.11 or later, on Linux or macOS.

```sh
python -m scripts.ops.https_ingress check --env-file /etc/teamup/https.env
```

It prints the address to give teammates, the trust mode, the SHA-256 of the CA file for a private CA, and one line for each check:

| Check | What it tells you |
| --- | --- |
| `config` | The env file and, when set, the state directory are valid. |
| `certificate` | The certificate and key files on disk match, are in date, name the host, and chain to the declared trust. |
| `backend` | TeamUp Server answers on its loopback port. |
| `listener` | Caddy answers on the bind address with the configured certificate. |
| `route` | A request through Caddy reaches that TeamUp Server. |

A failed check prints a code and what to do. `port_conflict` means another program holds the port. `listener_unreachable` means nothing is listening, so read Caddy's own log. `listener_certificate_differs` means Caddy still serves an older certificate and needs a restart. `upstream_unreachable` and `wrong_upstream` mean Caddy forwards to the wrong place. `ca_not_root` means `TEAMUP_TLS_CA` is an intermediate certificate: Clients on Python 3.12 refuse it, so give teammates the root CA certificate instead. The check verifies certificates the way the strictest supported Client does. `route` cannot tell a second TeamUp Server of the same build from the right one. The command exits with 0 when every check passes, 1 when one fails, and 2 when the configuration is invalid. It never prints key material, tokens, or teammates' addresses.

The last line reports the outside sign-in:

- `PENDING` means no teammate has signed in from outside the server since the first successful check. Your own sign-in from the server does not count. Ask a teammate to run `login` from another device, then run `check` again soon afterwards.
- `VERIFIED` means a sign-in to the address you share arrived through Caddy from an address that does not belong to the server. Only a fresh `login` counts. A Client that is already signed in leaves no record. When `TEAMUP_HTTPS_PUBLIC_PORT` differs from the listening port, `VERIFIED` means only that a sign-in naming the shared address arrived from outside the server: the forward from the public port is not checked, and the command output says so. A server that Caddy binds to loopback is never `VERIFIED`.
- `PENDING` with a note about `TEAMUP_HTTPS_STATE_DIR` means the variable is not set, so there is no sign-in log to read.

Every check tests the stored `VERIFIED` again. It returns to `PENDING` when you change the address, the ports, the trust mode, or the CA file, and when the address that signed in now counts as the server's own, for example after you add its network to `TEAMUP_HTTPS_LOCAL_PEERS`. To clear a `VERIFIED` you know to be wrong, run `reset`. Sign-ins already in the log do not count again; ask a teammate to sign in once more.

```sh
python -m scripts.ops.https_ingress reset --env-file /etc/teamup/https.env
```

After you replace the certificate and restart Caddy, run `check` straight away. A sign-in that arrives before that check is reported as older than the certificate.

A passing local check does not show that other devices can reach the server. A firewall can still block the port, and only an outside sign-in shows otherwise. Add `--require-external` to make the command exit with 3 while the outside sign-in is pending. `status` prints the stored result of the last check without connecting to anything. Its first line says how old that result is; it shows the result whatever its age, so run `check` for the current state. `--json` prints either result for scripts.

## Distributing the source

Use the same Client source as the SSH-based deployment. From the repository root, run `git archive` for a pinned revision, record the SHA-256 digest, and distribute the archive through a separate private channel approved by the team. Distribute source archives through the approved separate channel. Members verify the digest before extracting and installing the archive and accept archives only from a known source.

```sh
revision='<pinned-revision>'
stage=$(mktemp -d)
python3 -m scripts.ci.version --local --sha "$revision" > "$stage/TEAMUP-VERSION" &&
  git archive --format=tar.gz --prefix=teamup-account-pilot/ \
    --add-file="$stage/TEAMUP-VERSION" -o teamup-client-src.tar.gz "$revision" &&
  sha256sum teamup-client-src.tar.gz
```

## Connecting as a member

TeamUp account login is the only entry point for members using direct HTTPS. Members need neither a server SSH account nor a tunnel. Server SSH accounts remain within the server administrators' trust boundary. The Client configuration differs from the [trusted team pilot](team-pilot.md) in two settings.

- Set `server_url` to the address the readiness command prints: `https://<DNS>`, or `https://<DNS>:<port>` when the port is not 443. If the profile already holds agents of the same Server under an earlier address, [move them](mcp-client-v1.md#owner-commands) with `teamup-client server-moved` while the Client is stopped. Otherwise the Client withholds their credentials from the new address.
- With a private CA, add `ca_file` and point it to the CA certificate distributed by the administrator. The Client uses it to verify the server certificate. Compare the file's SHA-256 with the one the administrator's readiness command printed.

Follow the same `login`, `serve`, and local MCP setup steps afterward.

## When the connection fails

The desktop app says which check failed and keeps showing the HTTPS address it tried. The full message appears under the Live status; Settings and the sign-in form show a shorter line for the same check.

| What the app says | What it means | What to do |
| --- | --- | --- |
| TeamUp could not reach the address | TeamUp could not complete the connection: the name did not resolve, the connection was refused, timed out or broke off, or the port does not speak TLS. | Check your network or VPN and try again. If it keeps failing, ask the administrator whether the address and port are still right. |
| TeamUp could not confirm that the address is your team's Server | The Server's certificate could not be verified, so TeamUp sent nothing. This happens when your team uses a private CA and the connection has no CA file or the wrong one, when the certificate has expired or was issued for another name, and also on a guest network, behind a network sign-in page, or behind a security proxy that intercepts TLS. | Try another network. If it still fails, ask the administrator. Use only the CA certificate file the administrator gave you, in the connection's **Custom CA certificate path**. Do not install or trust a certificate that a network or a web page offers you. |
| The address did not give a usable TeamUp answer | The connection worked and the certificate was verified, but the answer was not one TeamUp can use: the Server is down, restarting or has a problem, or the address belongs to another service. | Try again later, or ask the administrator. |
| Wrong username or password | The TeamUp Server was reached and refused the sign-in. | Check your TeamUp username and password. This is not a network problem. |

### Switching to a saved SSH connection

If this computer already has an SSH connection saved in TeamUp, for example from before your team moved to HTTPS, the app offers **Switch this window to "{name}" (SSH)** next to the failure message. Nothing switches on its own.

- Only the window switches. Agents that are connected through the HTTPS connection stay on it and reconnect when it works again.
- The SSH connection checks the Server's host key as usual and uses its own TeamUp sign-in. It asks for your username and password unless you saved a sign-in for that connection. A password saved for the HTTPS connection is never used for it.
- TeamUp cannot check whether the SSH connection leads to the same TeamUp Server. If you have connections for more than one team, check the name before you switch.
- The HTTPS connection, its sign-in and its saved data stay as they are. To go back, open **Settings**, choose the HTTPS connection and select **Connect**.

Without a saved SSH connection the app shows the failure message and **Open Settings**. The [Local Client Console contract](client-console.md#direct-connection-failures-and-the-saved-ssh-connection-572) defines the codes behind these messages.

## Verification and remaining work

Automated acceptance testing runs Caddy on loopback with a temporary private CA and a `localhost` certificate. Supply the Caddy binary through `TEAMUP_CADDY_BIN` or `PATH`, then run `uv run --no-sync pytest tests/integration/test_https_proxy.py`. The suite covers the following behavior.

- Account login and Agent registration through the proxy.
- Real-time SSE delivery in a separate check. An independently authenticated SSE stream through the proxy waits for a real `: ready` frame. Another handle sends an @mention, and the same stream receives the complete `inbox_changed` frame within the time limit.
- Desktop notifications for an online member and inbox catch-up when an offline member reconnects. These assertions are separate from the SSE check.
- TLS verification with the wrong CA, rejection of an incorrect password, and 404 responses on paths outside the API and console routes.

The same suite runs `caddy adapt` to check all three bind settings. An unset `TEAMUP_HTTPS_BIND` binds only to loopback, an explicit empty string causes the configuration to be rejected, and an explicit address is preserved as supplied. The suite also verifies that an unset or empty value for any required variable causes the entire configuration to be rejected. These checks ran against Caddy v2.11.9. No CI job supplies a Caddy binary, so the tests that need one run only on a machine that has it. The readiness command refuses to run on Windows; CI checks that refusal on Windows and runs the tests of the command's rules there too, except the ones that need the state directory or POSIX file modes.

`tests/integration/test_https_ingress.py` runs the readiness command against loopback listeners without Caddy. It covers a healthy backend behind an ingress that does not answer, a port held by another program, expired, misnamed, untrusted, and replaced certificates, unusable keys, a proxy with a dead or wrong upstream, and the outside sign-in state. `tests/integration/test_https_ingress_caddy.py` needs the Caddy binary. It runs the command against the real Caddyfile, signs in with a real Client through Caddy, checks the exact content of the sign-in log line, and checks that the variables of an existing deployment still produce a configuration without a log.

These tests run on one machine, where every connection comes from a local address. A real Client sign-in through Caddy is therefore shown to stay `PENDING`. The move to `VERIFIED` is tested with a log line that the test writes with an outside address. No automated test covers a sign-in from a second device.

A live private-network or VPN deployment, a connection across network segments, access from a second device, and production networks are still unverified. The live pilot keeps SSH tunnels as its default until those checks are complete and the owners approve the change.
