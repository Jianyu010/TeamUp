import base64
import hashlib
import hmac
import ipaddress
import json
import os
import re
import secrets
import ssl
import stat
import sys
import unicodedata
from contextlib import contextmanager
from dataclasses import asdict, dataclass, field
from pathlib import Path
from tempfile import NamedTemporaryFile
from urllib.parse import urlsplit

if sys.platform != "win32":
    import fcntl

from ._connection import SSHSettings
from ._local import (
    LocalError,
    SocketPathError,
    lock_endpoint,
    private_file,
    require_socket_path,
)
from ._private_paths import require_private_file_handle
from ._protocol import decode_json, is_secret, is_string, is_uuid
from ._server_address import WorkspaceScope, frozen_at, rooms_profile, transport_address
from .wake_driver import HARNESS_KINDS


class ConfigError(Exception):
    """Invalid TeamUp Client configuration."""


class ProfilePathTooLong(ConfigError):
    """The ``client`` or ``server`` socket of a new profile would be ``over`` bytes too long."""

    def __init__(self, message, socket, over):
        super().__init__(message)
        self.socket = socket
        self.over = over


class ProfileLocationError(ConfigError):
    """The original profile cannot be created where it belongs."""


class ProfileDestinationChanged(ConfigError):
    """The profile now names another Server than the Workspace this Client holds (#573)."""


def require_workspace_destination(config, held, held_key=None):
    """Refuse a sign-in profile that names another Server than a held Workspace.

    ``held`` is None when the Console holds no Workspace, else a one-item tuple
    with that Workspace's destination. The comparison is of what
    ``ClientConfig.destination`` reports, so a change the panel cannot show (an
    SSH user or key, a CA file) is not a change of destination.

    A destination that is not fit to show is None, and two different Servers
    can both be None. Those are told apart by ``held_key``, the held profile's
    ``destination_key``, which stays inside the Client. Without a key, an
    unshowable held destination matches nothing.
    """
    if held is None:
        return
    same = config.destination == held[0]
    if same and held[0] is None:
        same = held_key is not None and config.destination_key == held_key
    if not same:
        raise ProfileDestinationChanged("Server destination changed under a held Workspace")


@dataclass(frozen=True)
class Binding:
    binding_key: str = field(repr=False)
    member_token: str = field(repr=False)
    harness_instance_id: str
    session_key: str
    codex_install: str | None = None
    harness: str | None = None


@dataclass(frozen=True)
class Install:
    """A harness install whose sessions each receive their own member."""

    binding_key: str = field(repr=False)
    harness_instance_id: str
    auto_approve: bool = False
    explicit_false: bool = field(default=False, compare=False, repr=False)


@dataclass(frozen=True)
class ExpectedServer:
    """The Server and account that a connection change proved (#577)."""

    server_id: str
    owner_id: str
    confirmed: bool


@dataclass(frozen=True)
class ClientConfig:
    server_url: str
    socket_path: Path
    enrollment_key: str | None = field(repr=False)
    account_token: str | None = field(repr=False)
    bindings: tuple[Binding, ...]
    tls: ssl.SSLContext
    notify_command: tuple[str, ...] | None = None
    installs: tuple[Install, ...] = ()
    codex_command: tuple[str, ...] | None = None
    kimi_state: str | None = None
    server_socket: Path | None = None
    console_port: int = 0
    antigravity_command: tuple[str, ...] | None = None
    dsh_state: str | None = None
    managed_ssh: SSHSettings | None = None
    codex_queue_tracking: bool | None = None
    codex_homes: tuple[str, ...] = ()
    zcode_state: str | None = None
    secure_private: bool = True
    dsh_state_pinned: str | None = None
    dsh_pin_migrated: bool = False
    # The resolved data directory of a personal Server (personal-server.md).
    personal_server: Path | None = None
    workspace_scope: WorkspaceScope | None = None
    expected_server: ExpectedServer | None = None
    # The transport before a connection change. It has no login and no bindings.
    previous: "ClientConfig | None" = None
    profile_path: Path | None = field(default=None, compare=False, repr=False)

    @property
    def remember_scope(self) -> str | None:
        if self.personal_server is not None:
            return None
        if self.server_socket is None and not self.server_url.startswith("https://"):
            return None
        transport = f"{self.server_url}\0{self.server_socket or ''}"
        if not self.secure_private:
            transport += "\0public-only"
        if self.managed_ssh is not None:
            transport += f"\0{self.managed_ssh.host}\0{self.managed_ssh.remote_port}"
            if self.managed_ssh.ssh_port or self.managed_ssh.identity_file:
                transport += f"\0{self.managed_ssh.ssh_port}\0{self.managed_ssh.identity_file}"
        return hashlib.sha256(transport.encode()).hexdigest()

    @property
    def destination(self) -> dict | None:
        """Display-safe transport and destination of this profile (#573).

        The one place that turns a profile into text a person may be shown.
        It reports the origin, or the SSH host and TeamUp port, and never a
        path, an SSH user, a credential or URL userinfo. None means that no
        value is fit to show.
        """
        if self.personal_server is not None:
            return {"transport": "personal"}
        if self.managed_ssh is not None:
            host = self.managed_ssh.host.rpartition("@")[2]
            port = self.managed_ssh.remote_port
            if not _display_text(host) or type(port) is not int or not 1 <= port <= 65535:
                return None
            return {"transport": "ssh", "host": host, "port": port}
        try:
            origin = server_origin(self.server_url)
        except ConfigError:
            return None
        if not _display_text(origin):
            return None
        if origin.startswith("https://"):
            return {"transport": "https", "origin": origin}
        result: dict = {"transport": "http", "origin": origin}
        if self.server_socket is not None:
            result["private_socket"] = True
        return result


    @property
    def destination_key(self) -> tuple:
        """What ``destination`` is derived from, for comparison only (#573).

        It tells apart two profiles whose destination is not fit to show. It
        holds the configured URL as written, so it is private: never send it
        to a Console, a host or a log.
        """
        if self.personal_server is not None:
            return ("personal", str(self.personal_server))
        if self.managed_ssh is not None:
            return ("ssh", self.managed_ssh.host.rpartition("@")[2], self.managed_ssh.remote_port)
        return ("url", self.server_url, self.server_socket is not None)


DESTINATION_TEXT_LIMIT = 300


def _display_text(value):
    return (
        isinstance(value, str)
        and 0 < len(value) <= DESTINATION_TEXT_LIMIT
        and not any(unicodedata.category(char) in {"Cc", "Cf"} for char in value)
    )


def server_origin(value):
    if not is_string(value) or any(char.isspace() or ord(char) < 32 for char in value):
        raise ConfigError("server_url must be a loopback HTTP or HTTPS origin")
    try:
        origin = urlsplit(value)
        host, port = origin.hostname, origin.port
    except ValueError:
        raise ConfigError("Invalid server_url") from None
    if (
        origin.scheme not in {"http", "https"}
        or not host
        or origin.username is not None
        or port == 0
        or origin.path not in {"", "/"}
        or any(char in value for char in "?#\\")
    ):
        raise ConfigError("server_url must be a loopback HTTP or HTTPS origin")
    if origin.scheme == "http" and host != "localhost":
        try:
            loopback = ipaddress.ip_address(host).is_loopback
        except ValueError:
            loopback = False
        if not loopback:
            raise ConfigError("HTTP server_url must use a loopback address")
    authority = f"[{host}]" if ":" in host else host
    if port is not None and port != {"http": 80, "https": 443}[origin.scheme]:
        authority += f":{port}"
    return f"{origin.scheme}://{authority}"


# How a profile reaches its Server. A connection change replaces these and nothing else.
TRANSPORT_FIELDS = ("server_url", "server_socket", "managed_ssh", "ca_file")
# What a connection change adds (client-console.md, #577).
CHANGE_FIELDS = ("workspace_scope", "expected_server", "previous_transport")
_DIGEST = re.compile(r"[0-9a-f]{64}")


def _read_contents(path):
    try:
        with os.fdopen(private_file(path), "rb") as source:
            return source.read()
    except (OSError, LocalError):
        raise ConfigError("Could not read a private JSON configuration file") from None


def _read(path):
    contents = _read_contents(path)
    try:
        data = decode_json(contents)
    except (ValueError, RecursionError):
        raise ConfigError("Could not read a private JSON configuration file") from None

    required = {"socket_path", "bindings"}
    optional = {
        "server_url",
        "personal_server",
        "ca_file",
        "server_socket",
        "managed_ssh",
        "account_token",
        "enrollment_key",
        "notify_command",
        "codex_command",
        "codex_queue_tracking",
        "codex_homes",
        "antigravity_command",
        "kimi_state",
        "console_port",
        "dsh_state",
        "dsh_state_pinned",
        "dsh_pin_migrated",
        "zcode_state",
        "secure_private",
        "installs",
        *CHANGE_FIELDS,
    }
    if not isinstance(data, dict) or not required <= data.keys() <= required | optional:
        raise ConfigError("Invalid Client configuration fields")
    # A profile names a shared Server or a personal one, never both.
    if ("server_url" in data) == ("personal_server" in data) or "personal_server" in data and (
        data.keys() & {"server_socket", "managed_ssh", "ca_file", "enrollment_key", *CHANGE_FIELDS}
    ):
        raise ConfigError("Invalid Client configuration fields")
    return data, contents


def _socket_path(value, name="socket_path"):
    if not is_string(value) or "\0" in value:
        raise ConfigError(f"{name} must be an absolute path")
    socket_path = Path(value)
    if not socket_path.is_absolute() or not socket_path.name:
        raise ConfigError(f"{name} must be an absolute path")
    return socket_path


def _personal_server(value):
    if sys.platform == "win32":
        raise ConfigError("A personal Server needs macOS, Linux or WSL")
    try:
        return _socket_path(value, "personal_server").resolve()
    except (OSError, RuntimeError):
        raise ConfigError("The personal_server directory could not be resolved") from None


def _parse_scope(value):
    if not (
        isinstance(value, dict)
        and value.keys() == {"address", "state", "rooms", "server", "spellings"}
        and all(is_string(value[name], 4096) for name in ("address", "state", "rooms", "server"))
        and isinstance(value["spellings"], list)
        and len(value["spellings"]) <= 16
        and all(is_string(item, 4096) for item in value["spellings"])
    ):
        raise ConfigError("Invalid workspace_scope")
    return WorkspaceScope(**{**value, "spellings": tuple(value["spellings"])})


def _parse_change(path, data):
    """The parsed ``CHANGE_FIELDS`` of a profile, None for each that is absent."""
    scope = _parse_scope(data["workspace_scope"]) if "workspace_scope" in data else None
    if ("expected_server" in data) != ("previous_transport" in data):
        raise ConfigError("expected_server and previous_transport belong together")
    if "expected_server" not in data:
        return scope, None, None
    expected, former = data["expected_server"], data["previous_transport"]
    if not (
        isinstance(expected, dict)
        and expected.keys() == {"server_id", "owner_id", "confirmed"}
        and is_string(expected["server_id"]) and _DIGEST.fullmatch(expected["server_id"])
        and is_string(expected["owner_id"], 256)
        and type(expected["confirmed"]) is bool
        and scope is not None
    ):
        raise ConfigError("Invalid expected_server")
    if not (
        isinstance(former, dict) and {"server_url"} <= former.keys() <= set(TRANSPORT_FIELDS)
    ):
        raise ConfigError("Invalid previous_transport")
    kept = {name: data[name] for name in ("socket_path", "secure_private") if name in data}
    previous = _parse(path, {**kept, **former, "bindings": []}, load_trust=False)
    if previous.server_url.startswith("https://"):
        raise ConfigError("Invalid previous_transport")
    return scope, ExpectedServer(**expected), previous


def changed_profile(data, config, origin, ca_file, server_id, owner_id):
    """The profile ``data`` after a change to the proven HTTPS ``origin`` (#577)."""
    origin = server_origin(origin)
    scope = frozen_at(config, origin)
    updated = {
        name: value for name, value in data.items()
        if name not in (*TRANSPORT_FIELDS, *CHANGE_FIELDS)
    }
    updated["server_url"] = origin
    if ca_file:
        updated["ca_file"] = ca_file
    updated["workspace_scope"] = {**asdict(scope), "spellings": list(scope.spellings)}
    updated["expected_server"] = {
        "server_id": server_id, "owner_id": owner_id, "confirmed": False,
    }
    updated["previous_transport"] = {
        name: data[name] for name in TRANSPORT_FIELDS if name in data
    }
    return updated


def confirmed_profile(data):
    return {**data, "expected_server": {**data["expected_server"], "confirmed": True}}


def restored_profile(path, data, *, keep_token=True):
    """The profile ``data`` with its former transport, readable by older Clients."""
    updated = {
        name: value for name, value in data.items()
        if name not in (*TRANSPORT_FIELDS, *CHANGE_FIELDS)
        and (keep_token or name != "account_token")
    }
    updated.update(data["previous_transport"])
    config, scope = _parse(path, updated, load_trust=False), data["workspace_scope"]
    own = transport_address(config)
    if (own.key, rooms_profile(config)) != (scope["state"], scope["rooms"]):
        # Another setting, such as secure_private, was edited and gives other keys.
        updated["workspace_scope"] = {**scope, "address": own.key}
    return updated


def _parse(path, data, *, load_trust=True):
    socket_path = _socket_path(data["socket_path"])
    personal_server = _personal_server(data["personal_server"]) if "personal_server" in data else None
    # The Host of a personal Server's requests. They only ever go to its socket.
    server_url = "http://localhost" if personal_server else server_origin(data["server_url"])
    server_socket = personal_server / "server.sock" if personal_server else None
    # The disk of a Mac takes other cases for the same name.
    if personal_server and socket_path.name.casefold() == "server.sock" and (
        _personal_server(str(socket_path.parent)) == personal_server
    ):
        raise ConfigError("socket_path is the socket of the personal Server. Use another name")
    if "server_socket" in data:
        server_socket = _socket_path(data["server_socket"], "server_socket")
        if not server_url.startswith("http://") or server_socket == socket_path:
            raise ConfigError("server_socket requires a distinct socket and a loopback HTTP origin")
    managed_ssh = None
    if "managed_ssh" in data:
        try:
            managed_ssh = SSHSettings.parse(data["managed_ssh"])
        except ValueError as error:
            raise ConfigError(str(error)) from None
        if server_socket is None:
            raise ConfigError("Managed SSH requires a private Server socket")
        try:
            server_socket = server_socket.parent.resolve() / server_socket.name
            canonical_client_socket = socket_path.parent.resolve() / socket_path.name
        except (OSError, RuntimeError):
            raise ConfigError("Managed SSH socket paths could not be resolved") from None
        if server_socket == canonical_client_socket:
            raise ConfigError("Managed SSH requires a distinct Server socket")
    enrollment_key = data.get("enrollment_key")
    account_token = data.get("account_token")
    if "account_token" in data and "enrollment_key" in data:
        raise ConfigError("Use either account_token or enrollment_key")
    for name in ("account_token", "enrollment_key"):
        if name in data and not is_secret(data[name]):
            raise ConfigError(f"Invalid {name}")
    if not isinstance(data["bindings"], list):
        raise ConfigError("bindings must be a list")
    bindings = []
    secrets = {enrollment_key, account_token} - {None}
    sessions = set()
    codex_threads = set()
    binding_fields = set(Binding.__dataclass_fields__) - {"codex_install", "harness"}
    for item in data["bindings"]:
        if not isinstance(item, dict) or not (
            binding_fields <= item.keys() <= binding_fields | {"codex_install", "harness"}
        ):
            raise ConfigError("Invalid binding fields")
        binding = Binding(**item)
        identity = (binding.harness_instance_id, binding.session_key)
        if not (
            is_secret(binding.binding_key)
            and is_secret(binding.member_token)
            and is_string(binding.harness_instance_id, 128)
            and is_string(binding.session_key, 128)
            and (binding.harness is None or binding.harness in HARNESS_KINDS)
        ):
            raise ConfigError("Invalid binding")
        credentials = {binding.binding_key, binding.member_token}
        if len(credentials) != 2 or secrets & credentials or identity in sessions:
            raise ConfigError("Binding secrets and session identities must be unique")
        if "codex_install" in item:
            if not is_string(binding.codex_install, 128) or not is_uuid(binding.session_key):
                raise ConfigError("A Codex mapping needs an installation ID and a thread UUID")
            thread = (binding.codex_install, binding.session_key.lower())
            if thread in codex_threads:
                raise ConfigError("A Codex installation must map each thread UUID at most once")
            codex_threads.add(thread)
        secrets.update(credentials)
        sessions.add(identity)
        bindings.append(binding)

    installs = []
    if not isinstance(data.get("installs", []), list):
        raise ConfigError("installs must be a list")
    for item in data.get("installs", []):
        if not (
            isinstance(item, dict)
            and {"binding_key", "harness_instance_id"}
            <= item.keys()
            <= {"binding_key", "harness_instance_id", "auto_approve"}
            and is_secret(item["binding_key"])
            and is_string(item["harness_instance_id"], 128)
            and type(item.get("auto_approve", False)) is bool
        ):
            raise ConfigError("Invalid install")
        install = Install(**item, explicit_false=item.get("auto_approve") is False)
        if (
            install.binding_key in secrets
            or any(install.harness_instance_id == harness for harness, _ in sessions)
            or any(
                install.harness_instance_id == other.harness_instance_id
                for other in installs
            )
        ):
            raise ConfigError("Install secrets and harness instances must be unique")
        secrets.add(install.binding_key)
        installs.append(install)

    if {install for install, _ in codex_threads} - {
        install.harness_instance_id for install in installs
    }:
        raise ConfigError("codex_install must name a configured installation")

    ca_file = None
    if "ca_file" in data:
        if not is_string(data["ca_file"]) or "\0" in data["ca_file"]:
            raise ConfigError("Invalid ca_file")
        ca_file = path.parent / data["ca_file"]
    try:
        # An empty client context trusts no certificate, so it can never connect by mistake.
        tls = (
            ssl.create_default_context(cafile=ca_file)
            if load_trust
            else ssl.SSLContext(ssl.PROTOCOL_TLS_CLIENT)
        )
    except (OSError, ValueError):
        raise ConfigError("Could not load the TLS trust configuration") from None
    notify_command, codex_command, antigravity_command = (
        _argv(data, name) for name in ("notify_command", "codex_command", "antigravity_command")
    )
    kimi_state = data.get("kimi_state")
    if kimi_state is not None and (
        not is_string(kimi_state, require_content=False)
        or "\0" in kimi_state
        or kimi_state and not Path(kimi_state).is_absolute()
    ):
        raise ConfigError("kimi_state must be an absolute path or an empty string")
    console_port = data.get("console_port", 0)
    if type(console_port) is not int or (console_port != 0 and not (1024 <= console_port <= 65535)):
        raise ConfigError("console_port must be 0 or an integer between 1024 and 65535")
    dsh_state = data.get("dsh_state")
    if dsh_state is not None and (
        not is_string(dsh_state, require_content=False)
        or "\0" in dsh_state
        or dsh_state and not Path(dsh_state).is_absolute()
    ):
        raise ConfigError("dsh_state must be an absolute path or an empty string")
    dsh_state_pinned = data.get("dsh_state_pinned")
    if dsh_state_pinned is not None and (
        not is_string(dsh_state_pinned, require_content=False)
        or "\0" in dsh_state_pinned
        or dsh_state_pinned and not Path(dsh_state_pinned).is_absolute()
    ):
        raise ConfigError("dsh_state_pinned must be an absolute path or an empty string")
    dsh_pin_migrated = data.get("dsh_pin_migrated", False)
    if type(dsh_pin_migrated) is not bool:
        raise ConfigError("dsh_pin_migrated must be a boolean")
    codex_queue_tracking = data.get("codex_queue_tracking")
    if "codex_queue_tracking" in data and type(codex_queue_tracking) is not bool:
        raise ConfigError("codex_queue_tracking must be a boolean")
    codex_homes = _codex_homes(data)
    zcode_state = data.get("zcode_state")
    if zcode_state is not None and (
        not is_string(zcode_state, require_content=False)
        or "\0" in zcode_state
        or zcode_state and not Path(zcode_state).is_absolute()
    ):
        raise ConfigError("zcode_state must be an absolute path or an empty string")
    secure_private = data.get("secure_private", True)
    if type(secure_private) is not bool:
        raise ConfigError("secure_private must be a boolean")
    workspace_scope, expected_server, previous = _parse_change(path, data)
    return ClientConfig(
        server_url,
        socket_path,
        enrollment_key,
        account_token,
        tuple(bindings),
        tls,
        notify_command,
        tuple(installs),
        codex_command,
        kimi_state,
        server_socket,
        console_port,
        antigravity_command,
        dsh_state,
        managed_ssh,
        codex_queue_tracking,
        codex_homes,
        zcode_state,
        secure_private=secure_private,
        dsh_state_pinned=dsh_state_pinned,
        dsh_pin_migrated=dsh_pin_migrated,
        personal_server=personal_server,
        workspace_scope=workspace_scope,
        expected_server=expected_server,
        previous=previous,
        profile_path=Path(path).absolute(),
    )


def _require_new_socket_path(path, socket="client"):
    """Refuse to create a profile whose Client could not open its socket."""
    try:
        require_socket_path(path)
    except SocketPathError as error:
        raise ProfilePathTooLong(str(error), socket, error.over) from None


def require_connection_paths(path, *, ssh):
    """Refuse a named connection whose sockets beside ``path`` would be too long.

    ``_parse`` resolves the socket of an SSH forward, so behind a link its path
    can be longer than that of the Client socket.
    """
    _require_new_socket_path(path.parent / "client.sock")
    if ssh:
        try:
            folder = path.parent.resolve()
        except (OSError, RuntimeError):
            raise ConfigError("The TeamUp profile directory could not be resolved") from None
        _require_new_socket_path(folder / "server.sock", "server")


def new_private_directory(path):
    """Name an unused private directory for an original profile about to be created at ``path``.

    Every call gives another name, so a new profile never adopts what an earlier
    one at the same path left behind (#762). The directory of a profile that
    exists is the one its ``socket_path`` names; it cannot be found from here.

    Nothing is created: the launcher or the Client makes the directory, private
    to the user, on first start. The name has a fixed length, because a socket
    path has little room (#776), so whether a location fits does not vary.
    """
    folder = path.parent.resolve()
    directory = folder / f".teamup-{secrets.token_hex(8)}"
    while os.path.lexists(directory):
        directory = folder / f".teamup-{secrets.token_hex(8)}"
    if ":" in str(directory):
        raise ConfigError("Choose a TeamUp profile path without colons")
    _require_new_socket_path(directory / "client.sock")
    return directory


def require_profile_location(path):
    """Refuse a place where the original profile could not be created. Creates nothing.

    The profile's directory, or the nearest existing one above it when it is
    missing, must be a directory this user can create entries in. The path must
    also leave room for the profile's sockets.

    ``os.access`` is advice, not a promise: it does not see a full disk or a
    quota, and on Windows it reads only the read-only attribute, not the access
    list. ``create_original_profile`` therefore reports a failed write with the
    same error.
    """
    new_private_directory(path)
    try:
        folder = path.parent
        while not os.path.lexists(folder) and folder != folder.parent:
            folder = folder.parent
        usable = _can_create_in(folder)
    except OSError:
        usable = False
    if not usable:
        raise ProfileLocationError("The TeamUp profile cannot be created at this location")


def _can_create_in(folder):
    # stat follows a link and raises for a dangling one, which mkdir cannot pass.
    return stat.S_ISDIR(os.stat(folder).st_mode) and os.access(folder, os.W_OK | os.X_OK)


def managed_profile(path, host, port):
    try:
        settings = SSHSettings.parse({"host": host, "remote_port": port})
    except ValueError as error:
        raise ConfigError(str(error)) from None
    directory = new_private_directory(path)
    socket_path = directory / "client.sock"
    return {
        "server_url": f"http://127.0.0.1:{settings.remote_port}",
        "socket_path": str(socket_path),
        "server_socket": str(directory / "server.sock"),
        "bindings": [],
        "managed_ssh": {"host": settings.host, "remote_port": settings.remote_port},
    }


def create_managed_profile(path, host, port):
    """Publish a new profile without replacing an existing one."""
    data = managed_profile(path, host, port)
    path.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
    try:
        _write_config(path, data, create=True)
    except FileExistsError:
        raise ConfigError("The selected TeamUp profile already exists") from None


def _destination(origin, personal):
    return {"personal_server": str(personal)} if personal is not None else {"server_url": server_origin(origin)}


def create_connection_profile(
    path: Path, origin: str | None, ssh: dict | None = None, ca_file=None, *, personal: Path | None = None,
):
    """Publish a separate native profile. Never migrate credentials across destinations."""
    require_connection_paths(path, ssh=ssh is not None)
    path.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
    data: dict = {**_destination(origin, personal), "socket_path": str(path.parent / "client.sock"), "bindings": []}
    if ssh:
        data.update(managed_ssh=ssh, server_socket=str(path.parent / "server.sock"))
    if ca_file:
        data["ca_file"] = ca_file
    _parse(path, data)
    _write_config(path, data, create=True)


def create_original_profile(
    path: Path, origin: str | None, ssh: dict | None = None, ca_file=None, *, personal: Path | None = None,
):
    """Publish the original profile on first run (#571). Never replace a file.

    Every transport keeps its sockets in a new private directory, as
    connection-setup does, because the profile's own directory may be shared
    with other files and other users' read access.
    """
    directory = new_private_directory(path)
    data: dict = {**_destination(origin, personal), "socket_path": str(directory / "client.sock"), "bindings": []}
    if ssh:
        data.update(managed_ssh=ssh, server_socket=str(directory / "server.sock"))
    if ca_file:
        data["ca_file"] = ca_file
    _parse(path, data)
    try:
        path.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
    except OSError:
        # FileExistsError included: here it means that a directory's place is
        # taken by something else, not that the profile exists.
        raise ProfileLocationError("The TeamUp profile directory cannot be created") from None
    try:
        _write_config(path, data, create=True)
    except ConfigError as error:
        raise ProfileLocationError(str(error)) from None


def _argv(data, name):
    if name not in data:
        return None
    command = data[name]
    if not isinstance(command, list) or not all(
        is_string(part, 4096) and "\0" not in part for part in command
    ):
        raise ConfigError(f"{name} must be a list of strings")
    return tuple(command)


def _codex_homes(data):
    homes = _argv(data, "codex_homes") or ()
    if any(not Path(home).is_absolute() for home in homes):
        raise ConfigError("codex_homes must contain absolute paths")
    try:
        resolved = tuple(str(Path(home).resolve()) for home in homes)
    except (OSError, RuntimeError):
        raise ConfigError("codex_homes could not be resolved") from None
    if len(set(resolved)) != len(resolved):
        raise ConfigError("codex_homes must contain distinct paths")
    return resolved


def owner_key(config):
    """The owner's IPC credential, derived from the account or enrollment secret.

    Agents hold only binding or install secrets, so they cannot derive it.
    """
    secret = config.account_token or config.enrollment_key
    # An empty secret would make the credential computable by anyone.
    if not secret:
        return None
    digest = hmac.new(secret.encode(), b"teamup-owner-v1", hashlib.sha256).digest()
    return base64.urlsafe_b64encode(digest).decode().rstrip("=")


def ticket_grant(config, harness_instance_id):
    """One installation's Antigravity ticket-issuing credential, or None.

    It shares the owner's secret but not the owner credential: neither can be
    computed from the other, and an installation key cannot produce it.
    """
    secret = config.account_token or config.enrollment_key
    # An empty secret would make the grant computable by anyone.
    if not secret or not any(
        install.harness_instance_id == harness_instance_id for install in config.installs
    ):
        return None
    message = b"teamup-antigravity-ticket-v1\0" + harness_instance_id.encode()
    digest = hmac.new(secret.encode(), message, hashlib.sha256).digest()
    return base64.urlsafe_b64encode(digest).decode().rstrip("=")


def canonical_profile_path(path):
    """Get the private profile's canonical path without following its final entry."""
    if sys.platform != "darwin":
        return path.parent.resolve() / path.name
    try:
        with os.fdopen(private_file(path), "rb") as source:
            # Darwin returns the stored spelling on a case-insensitive volume.
            raw = fcntl.fcntl(source.fileno(), fcntl.F_GETPATH, bytes(1024))
    except (OSError, LocalError):
        raise ConfigError("Could not resolve a private JSON configuration file") from None
    return Path(os.fsdecode(raw.partition(b"\0")[0]))


def read_config(path, *, load_trust=True):
    """Parse the configuration without taking the Client lock (read-only use).

    Loading the trusted certificates is slow, above all on Windows. A caller that
    only reads settings passes ``load_trust=False`` and gets a ``tls`` context that
    trusts nothing. ``ca_file`` is then not opened.
    """
    data, _ = _read(path)
    return _parse(path, data, load_trust=load_trust)


def read_locked_profile(path, socket_path, *, load_trust=True):
    """Read and parse a profile without taking the endpoint lock.

    The caller keeps whatever lock it already holds; this function only reads,
    parses and checks that the configured socket path is unchanged. ``load_trust``
    is the same as for ``read_config``.
    """
    data, contents = _read(path)
    config = _parse(path, data, load_trust=load_trust)
    if config.socket_path != socket_path:
        raise ConfigError("Client socket path changed while opening the configuration")
    return config, data, contents


@contextmanager
def locked_config(path, *, remove_stale_socket=False):
    original, original_contents = _read(path)
    config = _parse(path, original)
    with lock_endpoint(config.socket_path, remove_stale_socket=remove_stale_socket):
        # Login may have replaced the configuration before we acquired the lock.
        data, contents = _read(path)
        if contents != original_contents:
            updated = _parse(path, data)
            if updated.socket_path != config.socket_path:
                raise ConfigError(
                    "Client socket path changed while opening the configuration"
                )
            config = updated
        yield config, data, contents


def verify_config_unchanged(path, contents):
    if _read_contents(path) != contents:
        raise ConfigError("Client configuration changed. Please try again")


def save_account_token(path, config, data, contents, token):
    if any(
        token in (binding.binding_key, binding.member_token)
        for binding in config.bindings
    ) or any(token == install.binding_key for install in config.installs):
        raise ConfigError("Account token conflicts with an existing binding secret")
    updated = {key: value for key, value in data.items() if key != "enrollment_key"}
    updated["account_token"] = token
    _write_config(path, updated, previous=contents)


def write_dsh_pin(path, data, contents, *, pinned: str | None, migrated: bool):
    """Record the DSH pin and its one-time migration marker in one atomic write."""
    updated = {key: value for key, value in data.items() if key not in ("dsh_state_pinned", "dsh_pin_migrated")}
    if pinned is not None:
        updated["dsh_state_pinned"] = pinned
    updated["dsh_pin_migrated"] = migrated
    _write_config(path, updated, previous=contents)


def append_install(path, snippet):
    _append_entry(path, "installs", snippet)


def append_receiver(path, instance):
    """Provision a unique static receiver without printing either credential."""
    session = "receiver-" + secrets.token_hex(16)
    _append_entry(path, "bindings", {
        "binding_key": secrets.token_urlsafe(32), "member_token": secrets.token_urlsafe(32),
        "harness_instance_id": instance, "session_key": session,
    })
    return {"harness_instance_id": instance, "session_key": session}


def _append_entry(path, section, snippet):
    """Insert into an already validated profile without reserializing existing entries."""
    if sys.platform == "win32":
        raise ConfigError(
            "Cannot guarantee private replacement permissions on Windows. "
            "Run init-install without --config and add the snippet privately."
        )
    with locked_config(path) as (_, data, contents):
        if section == "bindings" and any(
            row["harness_instance_id"] == snippet["harness_instance_id"] for row in data["bindings"]
        ):
            raise ConfigError("This profile already has a receiver binding")
        result = _with_entry(path, data, contents, section, snippet)
        _write_contents(path, result, previous=contents)


def _with_entry(path, data, contents, section, snippet):
    updated = {**data, section: [*data.get(section, []), snippet]}
    _parse(path, updated)
    text = contents.decode("utf-8")
    entry = json.dumps(snippet)
    if section in data:
        # Walk the validated top-level object, skipping complete JSON values.
        # This also handles escaped field names and brackets inside strings.
        decoder = json.JSONDecoder()
        cursor = text.index("{") + 1
        for _key in data:
            key, end = decoder.raw_decode(text, text.index('"', cursor))
            start = text.index(":", end) + 1
            while text[start].isspace():
                start += 1
            _, cursor = decoder.raw_decode(text, start)
            if key == section:
                break
        index = cursor - 1
        addition = (", " if data[section] else "") + entry
    else:
        index = text.rindex("}")
        addition = f', "{section}": [' + entry + ']'
    result = (text[:index] + addition + text[index:]).encode("utf-8")
    if len(result) > 128 * 1024:
        raise ConfigError("Updated profile exceeds the desktop launcher limit of 128 KiB")
    if decode_json(result) != updated:
        raise ConfigError("Could not preserve existing Client configuration")
    return result


@contextmanager
def setup_install(path, data, contents, snippet):
    """While holding locked_config, undo just our addition if a later step fails."""
    if snippet is None:
        yield
        return
    result = _with_entry(path, data, contents, "installs", snippet)
    _write_contents(path, result, previous=contents, check_private=True)
    try:
        yield
    except BaseException:
        _write_contents(path, contents, previous=result, check_private=True)
        raise


def _write_config(path, data, *, previous=None, create=False):
    contents = (json.dumps(data, indent=2) + "\n").encode("utf-8")
    _write_contents(path, contents, previous=previous, create=create)


def _write_contents(path, contents, *, previous=None, create=False, check_private=False):
    temporary = None
    try:
        with NamedTemporaryFile(
            mode="wb",
            dir=path.parent,
            prefix=".teamup-config-",
            delete=False,
        ) as target:
            temporary = Path(target.name)
            if hasattr(os, "fchmod"):
                os.fchmod(target.fileno(), 0o600)
            if check_private and sys.platform == "win32":
                require_private_file_handle(target.fileno(), temporary)
            target.write(contents)
            target.flush()
            os.fsync(target.fileno())
        if create:
            os.link(temporary, path)
        else:
            verify_config_unchanged(path, previous)
            temporary.replace(path)
    except FileExistsError:
        raise
    except OSError:
        raise ConfigError("Could not save the private Client configuration") from None
    finally:
        if temporary is not None:
            temporary.unlink(missing_ok=True)
