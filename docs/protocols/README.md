# TeamUp development protocol

This protocol applies to all developers and agents. See [AGENTS.md](../../AGENTS.md) for the repository's invariants.

## Changing contracts

1. Read the current feature's specification, architecture, and module contracts to identify what will be affected and who owns it. Use the directory layout to find code and the contracts to identify public entry points.
2. Document changes to public fields, authorization, errors, events, retries, or data ownership in the relevant contract first. Record the use case, provider, affected callers, and compatibility implications.
3. Change the implementation after the provider and affected caller owners have approved the contract. If the required interface does not yet exist, define it in the contract before using it from the caller.

## Client platforms and test layout

- Put the cross-platform Client runtime and static console assets in `client/shared/`. Put harness adapters in `client/shared/harnesses/`, including OS-specific discovery and helpers for each harness. TeamUp launchers and installers belong to their respective platform directories, including `client/windows-wsl/` for the WSL-dependent Windows client.
- Put tests and test-only assets in the repository's top-level `tests/` directory. For tests of a single component, mirror the source tree. For example, `client/macos/desktop/` maps to `tests/client/macos/desktop/`, and `server/src/teamup_server/` maps to `tests/server/src/teamup_server/`.
- Organize cross-component integration, system, contract, installation, and scenario tests by suite under `tests/`.
- Start every test process with the explicit, minimal environment built by `tests/_env.py`: an allowlist of the ambient environment plus explicit extras, with an isolated `HOME` unless a fixture names the real one. Never pass the ambient environment to a process. Write every test Client configuration through the same module, which disables the discoverable harness drivers and asserts the driver kinds the Client constructs, so that no fixture reaches a live harness destination. `tests/contract/test_fixture_isolation.py` and the source check in `tests/test_boundaries.py` enforce both rules.

## Verification and status

- Record proposals, agreed designs, implemented behavior, and observed results. Include the environment and reproducible steps for observed results.
- When dependency boundaries change, check cross-component imports and public entry points. When authorization or state semantics change, verify normal operation, attempts across permission boundaries, retries, and relevant concurrent operations.
- Update the affected specifications, architecture documents, and module documents in the same change. Record accepted rules in the official document that governs them.
