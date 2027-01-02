"""Set up the connection for DSH Desktop while the Client is stopped."""

import json
import os
import secrets
import shutil
import sqlite3
import subprocess
import sys
from contextlib import contextmanager
from pathlib import Path
from tempfile import NamedTemporaryFile

from ._config import (
    ConfigError,
    canonical_profile_path,
    locked_config,
    read_config,
    setup_install,
)
from ._local import (
    EndpointInUse,
    LocalError,
    endpoint_in_use,
    private_directory,
    private_file,
)
from ._notices import open_store
from ._private_paths import PrivatePathError, require_private_file_handle
from ._server_address import server_address


def desktop_cli() -> Path | None:
    if sys.platform == "darwin":
        return Path("/Applications/DeepSeek Harness.app/Contents/Resources/runtime/cli/bin/dsh")
    if sys.platform == "win32" and (local := os.getenv("LOCALAPPDATA")):
        return Path(local) / "Programs/DeepSeek Harness/resources/runtime/cli/bin/dsh.cmd"
    return None


def _desktop(bundled: Path | None) -> tuple[Path, Path]:
    directory = os.getenv("DSH_HOME")
    home = Path(directory).expanduser() if directory else Path.home() / ".dsh"
    if not home.is_absolute() or not (home / "profiles/desktop").is_dir():
        raise ConfigError("Step 1: DSH Desktop profile not found. Open DeepSeek Harness Desktop once.")
    if bundled and bundled.is_file() and os.access(bundled, os.X_OK):
        return home, bundled
    if found := shutil.which("dsh"):
        return home, Path(found).absolute()
    raise ConfigError("Step 1: DSH Desktop command not found. Install DeepSeek Harness Desktop first.")


def _confirm_static(config, patch: str) -> None:
    # Older untyped bindings may be named by either the pin or its key.
    # Treat a possible match as requiring consent, never as proof of identity.
    if not any(
        binding.harness == "dsh" or (
            "TEAMUP_DSH_SESSION" in patch and
            (binding.binding_key in patch or binding.session_key in patch)
        )
        for binding in config.bindings
    ):
        return
    warning = "The pinned chat uses a fixed binding and will get a new TeamUp identity."
    if sys.stdin and sys.stdin.isatty():
        print(f"{warning} Continue? [y/N] ", end="", file=sys.stderr, flush=True)
        if sys.stdin.readline().strip().lower() in {"y", "yes"}:
            return
    raise ConfigError(f"Step 2: {warning} Setup cancelled. Nothing was changed.")


def _installation(config, patch: str):
    with open_store(config.socket_path) as store:
        ordinary = {
            item.harness_instance_id: item.binding_key for item in config.installs
            if not store.worker_installation(item.harness_instance_id)
        }
        # A retirement must still be visible to the same chat after migration.
        rows = store.sessions() + list(store.retired_sessions(server_address(config).key).values())
        chats = [
            row for row in rows
            if row["harness"] == "dsh" and row["harness_instance_id"] in ordinary
        ]
        for row in chats:
            if row["session_key"] in patch:
                return ordinary[row["harness_instance_id"]], None
        if chats:
            return ordinary[chats[0]["harness_instance_id"]], None
        if "dsh-local" in ordinary:
            return ordinary["dsh-local"], None
        if store.worker_installation("dsh-local"):
            raise ConfigError("Step 2: dsh-local is reserved for background workers.")
        key = secrets.token_urlsafe(32)
        return key, {"harness_instance_id": "dsh-local", "binding_key": key}


@contextmanager
def _connection(path: Path, payload: bytes):
    """Stage a complete private file. Keep the previous bytes for a failed plugin add."""
    try:
        with os.fdopen(private_file(path), "rb") as source:
            previous = source.read()
    except FileNotFoundError:
        previous = None
    if previous == payload:
        yield
        return
    _replace(path, payload)
    try:
        yield
    except BaseException:
        if previous is None:
            path.unlink()
        else:
            _replace(path, previous)
        raise


def _replace(path: Path, payload: bytes) -> None:
    with NamedTemporaryFile(dir=path.parent, prefix=".teamup-", delete_on_close=False) as stream:
        if sys.platform == "win32":
            require_private_file_handle(stream.fileno(), Path(stream.name))
        else:
            os.fchmod(stream.fileno(), 0o600)
        stream.write(payload)
        stream.flush()
        os.fsync(stream.fileno())
        stream.close()
        os.replace(stream.name, path)


def setup(path: Path, archive: Path, *, bundled: Path | None) -> None:
    step = "1: find DSH Desktop"
    try:
        home, cli = _desktop(bundled)
        if not archive.is_file():
            raise ConfigError("Step 4: the DSH plugin archive is missing. Reinstall the TeamUp Client.")
        step = "2: choose the installation"
        path = canonical_profile_path(path)
        connection = home / "teamup-connection.json"
        if connection.resolve() == path:
            raise ConfigError("Step 2: use a separate Client profile.")
        before = read_config(path, load_trust=False)
        if endpoint_in_use(before.socket_path):
            raise EndpointInUse()
        patch_path = home / "profiles/desktop/cordis.patch.yml"
        patch = patch_path.read_text(encoding="utf-8") if patch_path.exists() else ""
        _confirm_static(before, patch)
        # The earlier probe avoids prompting for a running Client. Only the lock
        # authorizes a write, and consent covers just the bindings we checked.
        with locked_config(path) as (config, data, contents):
            if before.socket_path != config.socket_path or before.bindings != config.bindings:
                raise ConfigError("Step 2: the Client profile changed. Run the command again.")
            key, addition = _installation(config, patch)
            payload = json.dumps({"socket_path": str(config.socket_path), "binding_key": key}).encode()
            with setup_install(path, data, contents, addition):
                step = "3: write the private teamup-connection.json"
                if sys.platform == "win32":
                    private_directory(home)
                else:
                    info = home.stat()
                    if info.st_uid != os.geteuid() or info.st_mode & 0o022:
                        raise ConfigError("Step 3: only the owner may write to the DSH home.")
                with _connection(connection, payload):
                    step = "4: install the DSH plugin"
                    env = {k: v for k, v in os.environ.items() if not k.startswith("TEAMUP_")}
                    subprocess.run(
                        [str(cli), "plugin", "--profile", "desktop", "add", str(archive.absolute())],
                        env={**env, "DSH_HOME": str(home)}, check=True, timeout=180,
                        stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
                    )
        step = "5: show the restart instructions"
        if addition:
            print("The new dsh-local installation takes effect when the Client starts again.")
        if "TEAMUP_DSH_SESSION" in patch:
            print("You can delete the old shared MCP entry that sets TEAMUP_DSH_SESSION.")
        print("Start TeamUp again, then quit DeepSeek Harness completely and open it again.")
    except EndpointInUse:
        action = (
            "In the TeamUp app choose Settings → Prepare for Update and wait for it to quit. "
            "If you started the Client yourself, stop it there. Then run the same command again."
            if sys.platform == "darwin" else "Stop the Client and run the same command again."
        )
        raise ConfigError(f"Step 2: TeamUp is still running. Nothing was changed. {action}") from None
    except ConfigError as error:
        if str(error).startswith("Step "):
            raise
        raise ConfigError(f"Could not complete step {step}.") from None
    except (OSError, ValueError, LocalError, PrivatePathError, sqlite3.Error, subprocess.SubprocessError):
        raise ConfigError(f"Could not complete step {step}.") from None
