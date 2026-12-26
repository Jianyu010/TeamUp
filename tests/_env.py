"""Explicit environments, driver configuration and start budget for test processes.

A fixture starts every process with :func:`minimal_env` and writes every test
Client configuration through :func:`isolated_client_config`, so that no test
inherits a harness identity or reaches a live wake destination. The rules live
in ``docs/modules/harness-delivery.md`` under "Test isolation".
"""

import os
import shutil
import sys
import tempfile
from contextlib import contextmanager
from pathlib import Path

# Ambient variables that carry a harness identity, a wake destination or a
# TeamUp Client connection. tests/conftest.py removes them from the test
# process before any fixture runs, and tests/contract/test_fixture_isolation.py
# asserts that no spawned process inherits them.
AMBIENT_DENY = (
    "DSH_SESSION_ID",
    "TEAMUP_DSH_SESSION",
    "DSH_HOME",
    "CLAUDE_CODE_SESSION_ID",
    "CLAUDE_CODE_MESSAGING_SOCKET",
    "CLAUDE_CODE_MESSAGING_TOKEN",
    "CLAUDECODE",
    "CODEX_HOME",
    "CODEX_THREAD_ID",
    "ANTIGRAVITY_CONVERSATION_ID",
    "TEAMUP_ANTIGRAVITY_CONVERSATION",
    "ANTIGRAVITY_LS_ADDRESS",
    "ANTIGRAVITY_CSRF_TOKEN",
    "ANTIGRAVITY_AGENTAPI_EXE",
    "TEAMUP_KIMI_CONVERSATION",
    "TEAMUP_SOCKET",
    "TEAMUP_BINDING_KEY",
    "TEAMUP_PROFILE",
)

# The only ambient variables a spawned process keeps.
BASE_KEYS = (
    "PATH",
    "LANG",
    "LC_ALL",
    "TZ",
    "TMPDIR",
    "TEMP",
    "TMP",
    "SYSTEMROOT",
    "WINDIR",
    "COMSPEC",
    "PATHEXT",
)

# How long a test waits for a process to start, or for a one-shot CLI run to
# finish. No product contract sets a budget for either: interpreter start and
# imports alone have taken several seconds on a loaded Windows runner, so this
# is generous and bounded, and a process that hangs still fails the test. It is
# not for a single request or for an assertion about a running process.
PROCESS_START_TIMEOUT = 30.0

# Windows runners are slower than Linux ones, so every time limit is this much longer there.
WINDOWS_TIME = 2


def allow(seconds):
    """A time limit for this platform: ``seconds`` on Linux and macOS, longer on Windows."""
    return seconds * WINDOWS_TIME if os.name == "nt" else seconds


# The home directory and the profile directories that follow it on Windows.
HOME_KEYS = ("HOME", "USERPROFILE", "APPDATA", "LOCALAPPDATA")

_REAL_HOME: dict[str, str] | None = None
_CREATED_HOMES: list[str] = []

# Identity variables of the harnesses that have no dedicated --identity-source.
IDENTITY_VARIABLES = (
    "TEAMUP_DSH_SESSION",
    "TEAMUP_KIMI_CONVERSATION",
    "ANTIGRAVITY_CONVERSATION_ID",
    "TEAMUP_ANTIGRAVITY_CONVERSATION",
)

# Client configuration keys that disable each discoverable driver.
ISOLATED_DRIVERS = {
    "codex_command": [],
    "kimi_state": "",
    "antigravity_command": [],
    "dsh_state": "",
    "zcode_state": "",
}


def isolated_home(prefix="tu-home-"):
    """Create an empty directory to stand in for the user's home."""
    path = tempfile.mkdtemp(prefix=prefix)
    _CREATED_HOMES.append(path)
    return path


def cleanup_homes():
    """Remove the home directories this process created.

    Call it once the process's children have exited; a session finish or an
    interpreter exit is late enough for fixture-managed children.
    """
    while _CREATED_HOMES:
        shutil.rmtree(_CREATED_HOMES.pop(), ignore_errors=True)



# A Unix socket address holds 104 bytes on macOS and the BSDs and 108 on Linux,
# including the terminating NUL. Fixtures keep to the smaller one everywhere, so
# a path that would fail on a Mac also fails on a Linux runner.
SOCKET_PATH_LIMIT = 104
# The longest directory short_socket_dir() yields. The rest is for what a
# fixture puts below it, such as ``state/<24 hex digits>/client.sock``.
SOCKET_DIR_LIMIT = 48


def assert_socket_path_fits(path):
    """Fail unless a Unix socket can be bound at ``path``.

    Windows has no such limit for a fixture: the Client endpoint there is a
    file that names a loopback port.
    """
    if sys.platform == "win32":
        return
    size = len(os.fsencode(str(path)))
    assert size < SOCKET_PATH_LIMIT, (
        f"Unix socket path is {size} bytes, the limit is {SOCKET_PATH_LIMIT - 1}: {path}\n"
        "Put fixture sockets in tests._env.short_socket_dir() or the socket_dir fixture, "
        "not in tmp_path or a TMPDIR-derived directory."
    )


@contextmanager
def short_socket_dir(prefix="tu-"):
    """A private directory for one fixture's Unix sockets, removed on exit.

    pytest's ``tmp_path`` and the default temporary directory follow ``TMPDIR``
    and ``--basetemp``, which alone can use up the socket path limit. On Linux
    and macOS this directory is created directly in ``/tmp`` instead, so its
    length does not depend on either. It has mode 0700 and a random name, so it
    is private and unique to the caller, and it is never inside the real home.
    On Windows it is an ordinary temporary directory in the standard location.
    """
    if sys.platform == "win32":
        with tempfile.TemporaryDirectory(prefix=prefix) as directory:
            yield Path(directory)
        return
    base = "/tmp" if Path("/tmp").is_dir() else None
    with tempfile.TemporaryDirectory(prefix=prefix, dir=base) as directory:
        path = Path(directory)
        size = len(os.fsencode(directory))
        assert size <= SOCKET_DIR_LIMIT, (
            f"socket directory is {size} bytes, more than {SOCKET_DIR_LIMIT}: {directory}"
        )
        resolved = path.resolve()
        for home in real_home_values().values():
            real = Path(home).resolve()
            assert real == Path(real.anchor) or not resolved.is_relative_to(real), (
                f"socket directory {directory} is inside the real home {home}"
            )
        yield path


def minimal_env(extra=None, *, home=None, real_home=False, no_home=False):
    """The environment for one test process.

    Only ``BASE_KEYS`` are inherited, plus ``extra``. The home directory is an
    isolated directory (``home``, or a fresh one) so that no home-derived
    discovery reaches the developer's machine. ``real_home=True`` keeps the
    real home for a fixture that needs it, such as a wheel build.
    ``no_home=True`` leaves the home variables out, as for a service account
    (#813). POSIX then asks the password database, so the process still has a
    home when the account has a passwd entry; a child that must have none
    imports ``tests._no_home`` before anything else. ``no_home`` cannot be
    given together with ``home`` or ``real_home``.
    """
    if real_home and no_home:
        raise ValueError("minimal_env(): give either real_home or no_home, not both")
    if home is not None and no_home:
        raise ValueError("minimal_env(): give either home or no_home, not both")
    env = {key: os.environ[key] for key in BASE_KEYS if key in os.environ}
    if real_home:
        env.update(real_home_values())
    elif not no_home:
        home = str(home or isolated_home())
        Path(home).mkdir(parents=True, exist_ok=True)
        env.update({key: home for key in HOME_KEYS})
    env.update(extra or {})
    return env


def redirect_process_home():
    """Point the test process's home at a session directory.

    Module constants such as ``teamup_harnesses.dsh.DSH_STATE`` bind to
    ``Path.home()`` at import time, and a spawn that passes no ``env`` inherits
    this process's home. The real values stay available for ``real_home=True``.
    """
    global _REAL_HOME
    if _REAL_HOME is None:
        _REAL_HOME = {key: os.environ[key] for key in HOME_KEYS if key in os.environ}
    home = isolated_home("tu-session-home-")
    for key in HOME_KEYS:
        os.environ[key] = home
    return home


def real_home_values():
    """The home variables the process had before :func:`redirect_process_home`."""
    if _REAL_HOME is None:
        return {key: os.environ[key] for key in HOME_KEYS if key in os.environ}
    return dict(_REAL_HOME)


def isolated_client_config(config):
    """Return ``config`` with every discoverable harness driver disabled."""
    return {**config, **ISOLATED_DRIVERS}


def identity_source(env):
    """The ``--identity-source`` for an MCP process started with ``env``.

    A scripted peer is standalone. A Claude fixture names its own session and
    uses the dedicated source. DSH, Kimi and Antigravity have no dedicated
    source: their identity variable is the only identity variable in the
    explicit environment, so autodetection resolves nothing else.
    """
    explicit = env or {}
    if "CLAUDE_CODE_SESSION_ID" in explicit:
        return "claude-code"
    if any(name in explicit for name in IDENTITY_VARIABLES):
        return None
    return "standalone"


def client_driver_kinds(config):
    """The driver kinds a Client constructs from ``config``, as production does."""
    from teamup_harnesses import drivers
    from teamup_harnesses.antigravity import default_antigravity_command
    from teamup_harnesses.codex import default_codex_command
    from teamup_harnesses.dsh import default_dsh_state
    from teamup_harnesses.kimi import default_kimi_state
    from teamup_harnesses.zcode import default_zcode_state

    def pick(name, default):
        value = config.get(name)
        return default() if value is None else value

    return set(
        drivers(
            pick("codex_command", default_codex_command),
            pick("kimi_state", default_kimi_state),
            pick("antigravity_command", default_antigravity_command),
            pick("dsh_state", default_dsh_state),
            zcode_state=pick("zcode_state", default_zcode_state),
        )
    )


def assert_isolated_drivers(config, expected=("claude-code",)):
    """Fail unless ``config`` sets every driver key and constructs ``expected``."""
    unset = [key for key in ISOLATED_DRIVERS if config.get(key) is None]
    assert not unset, f"test Client config leaves driver discovery on: {unset}"
    kinds = client_driver_kinds(config)
    assert kinds == set(expected), (
        f"test Client constructs {sorted(kinds)}, expected {sorted(expected)}"
    )
