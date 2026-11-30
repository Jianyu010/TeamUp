# Admin Console Server updates implementation plan

> For agentic workers, use the development protocol and follow the test-first sequence below.

**Goal** — Let a Server Dashboard operator review compatible upgrades and let an explicitly authorized deployment operator confirm and follow a verified job.

**Architecture** — Collaboration owns account grants and sessions. Gateway registers a scoped Admin update module that reads and submits through the host runner's Unix socket. The Server Dashboard renders the module's published HTTP contract.

**Tech stack** — FastAPI, Pydantic, Python standard library Unix sockets, the existing Server Console assets and macOS Admin window.

## 1. Account grant and HTTP boundary

- [ ] Add coverage to `tests/server/src/teamup_server/test_admin_console.py` for persisted explicit grants, credential-purpose isolation, revocation, and protection from web account management. Run `uv run --no-sync pytest -q tests/server/src/teamup_server/test_admin_console.py` and verify the new capability and grant tests fail.
- [ ] Implement the additive owner table and authorization in `server/src/teamup_server/collaboration.py` and wire the grant commands in `server/src/teamup_server/account_cli.py`. Rerun the focused tests.
- [ ] Add tests in `tests/server/src/teamup_server/test_admin_server_updates.py` for version ordering, the restricted body, missing deployment configuration, dedicated credential scope, exact selection, retries, and revocation. Start with a temporary real Unix socket provider implementing the published runner protocol. Run the file and verify failures reference the missing API.
- [ ] Implement the handler and Unix socket connection in `server/src/teamup_server/admin_updates/`, plus wiring in `server/src/teamup_server/gateway.py` and `server/src/teamup_server/main.py`. Rerun the focused tests. Update the HTTP contract snapshots and verify `uv run --no-sync pytest -q tests/contract`.

## 2. Server Dashboard and macOS Admin

- [ ] Add UI behavior tests under `tests/server/src/teamup_server/console/` and asset/route allowlist tests in `tests/client/macos/desktop/admin-window.test.cjs`. Run the corresponding pytest and Node suites and verify that confirmation, reconnect outcomes, and the allowlist are missing.
- [ ] Add the Server update markup and script under `server/src/teamup_server/console/`, preserving existing sign-in and maintenance scopes. Register the exact asset and operations through Gateway, Caddy and the macOS Admin allowlist. Rerun UI and Node tests.
- [ ] Run Server unit tests, system tests, Ruff and mypy. The integrated Linux Nightly rollout suite is tracked in #223.
