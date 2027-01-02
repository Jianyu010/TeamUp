import asyncio
import errno
import hmac
import json
import os
import secrets
import socket
import stat
import struct
import sys
import time
from contextlib import asynccontextmanager, contextmanager, suppress
from pathlib import Path
from tempfile import NamedTemporaryFile

from ._private_paths import (
    PrivatePathError,
    require_private_file_handle,
    require_private_path,
    require_unlinked_path,
)
from ._protocol import REQUEST_LIMIT, decode_json, frame

if sys.platform == "win32":
    import msvcrt
else:
    import fcntl


class LocalError(Exception):
    """An unusable or untrusted local endpoint."""


class EndpointInUse(LocalError):
    """Another process holds the Client lock."""


class SocketPathError(LocalError):
    """A socket path ``over`` bytes longer than this system allows."""

    def __init__(self, message, over):
        super().__init__(message)
        self.over = over


def _socket_path_limit():
    """The longest encoded Unix socket path this system binds (without the NUL)."""
    # sockaddr_un.sun_path holds the encoded path and a final NUL.
    return (108 if sys.platform.startswith("linux") else 104) - 1


def require_socket_path(path, advice="Use a shorter Client directory: the socket path"):
    """Refuse a socket path that this system cannot bind or connect to.

    The one rule for the length, for whoever is about to name, serve or call
    the endpoint. Reading a profile does not apply it: a command that needs no
    socket must still work, so that the profile can be inspected and corrected.
    The path is measured as written, because that is what bind and connect get.
    On native Windows the endpoint is an ordinary file, without this limit.
    """
    if sys.platform == "win32":
        return
    limit = _socket_path_limit()
    size = len(os.fsencode(path))
    if size > limit:
        raise SocketPathError(
            f"{advice} takes {size} bytes and this system allows at most {limit}", size - limit
        )


def _private_refusal(subject, error):
    """The refusal a caller sees: it names the fix and never the path."""
    if sys.platform != "win32":
        return f"{subject} must be owned by the current user and private"
    return (
        f"{subject} must be owned by the current user and private "
        f"({error.category}). Remove every other account's access to it, for "
        "example with icacls, or use the default %LOCALAPPDATA% location. "
        "TeamUp never changes permissions for you."
    )


def private_directory(path, *, create=False):
    if create:
        if sys.platform == "win32":
            path.mkdir(exist_ok=True)
        else:
            path.mkdir(mode=0o700, exist_ok=True)
    try:
        require_private_path(path, directory=True)
    except PrivatePathError as error:
        raise LocalError(_private_refusal("Socket directory", error)) from None


def private_file(path, *, create=False):
    if sys.platform == "win32":
        flags = getattr(os, "O_BINARY", 0)
        if create:
            flags |= os.O_CREAT | os.O_RDWR
        else:
            flags |= os.O_RDONLY
        try:
            # Before opening: os.open follows a symbolic link, so create=True
            # would create the link's target before anything is checked.
            require_unlinked_path(path)
        except PrivatePathError as error:
            raise LocalError(_private_refusal("File", error)) from None
        fd = os.open(path, flags, 0o600)
        try:
            entry = os.fstat(fd)
            if not stat.S_ISREG(entry.st_mode):
                raise LocalError(
                    "File must be regular, owned by the current user, and private"
                )
            # The handle that is already open is checked, not the path: by now
            # the path may name a different file from the one this fd reads.
            require_private_file_handle(fd, path)
        except PrivatePathError as error:
            os.close(fd)
            raise LocalError(_private_refusal("File", error)) from None
        except BaseException:
            os.close(fd)
            raise
        return fd
    flags = os.O_NOFOLLOW | os.O_NONBLOCK
    if create:
        flags |= os.O_CREAT | os.O_RDWR
    fd = os.open(path, flags, 0o600)
    try:
        entry = os.fstat(fd)
        if (
            not stat.S_ISREG(entry.st_mode)
            or entry.st_uid != os.geteuid()
            or entry.st_mode & 0o077
        ):
            raise LocalError(
                "File must be regular, owned by the current user, and private"
            )
    except BaseException:
        os.close(fd)
        raise
    return fd


def same_user(peer):
    if peer is None:
        return False
    if sys.platform == "win32":
        try:
            local = peer.getsockname()
            remote = peer.getpeername()
        except OSError:
            return False
        return (
            isinstance(local, tuple)
            and isinstance(remote, tuple)
            and len(local) >= 2
            and len(remote) >= 2
            and local[0] == "127.0.0.1"
            and remote[0] == "127.0.0.1"
        )
    try:
        if sys.platform.startswith("linux"):
            credentials = peer.getsockopt(socket.SOL_SOCKET, socket.SO_PEERCRED, 12)
            _, uid, _ = struct.unpack("=iII", credentials)
        elif sys.platform == "darwin":
            credentials = peer.getsockopt(0, socket.LOCAL_PEERCRED, 256)
            _, uid = struct.unpack_from("=II", credentials)
        else:
            return False
    except (AttributeError, OSError, struct.error):
        return False
    return uid == os.geteuid()


def private_socket(path):
    if sys.platform == "win32":
        try:
            require_private_path(path, directory=False)
        except PrivatePathError as error:
            raise LocalError(_private_refusal("Socket", error)) from None
        return path.lstat()
    entry = path.lstat()
    if (
        not stat.S_ISSOCK(entry.st_mode)
        or entry.st_uid != os.geteuid()
        or entry.st_mode & 0o077
    ):
        raise LocalError("Socket must be owned by the current user and private")
    return entry


def server_socket_refusal(path, *, managed=False) -> str | None:
    """Why no connection through a profile's ``server_socket`` can ever work, or None.

    Measured with links resolved, because that is the path the Client connects
    to. A ``managed`` path already has its folder resolved and is used as it is,
    by the SSH forward too, so a refused one never gets a forward.
    The text is fit for a person or an agent: it holds sizes, never the path.
    """
    if path is None:
        return None
    try:
        require_socket_path(
            path if managed else path.resolve(),
            "Use a shorter server_socket path: with links resolved it",
        )
    except SocketPathError as error:
        return f"{error}. Restart the TeamUp Client after correcting the profile"
    except (OSError, RuntimeError):
        pass  # A path that cannot be resolved is refused where it is used.
    return None


def private_forward_socket(path):
    """Resolve a socket through directories that other users cannot replace."""
    if sys.platform == "win32":
        raise LocalError("Unix server_socket forwarding is not supported on Windows")
    resolved = path.resolve(strict=True)
    for directory in reversed(resolved.parents):
        entry = directory.lstat()
        if (
            not stat.S_ISDIR(entry.st_mode)
            or entry.st_uid not in {0, os.geteuid()}
            or (entry.st_mode & 0o022 and not entry.st_mode & stat.S_ISVTX)
        ):
            raise LocalError("Server socket path includes an untrusted directory")
    private_directory(resolved.parent)
    private_socket(resolved)
    return resolved


def _read_windows_endpoint(path):
    try:
        with os.fdopen(private_file(path), "rb") as source:
            raw = source.read(4096)
    except OSError:
        raise LocalError("Client socket is unavailable") from None
    try:
        data = decode_json(raw)
    except (ValueError, RecursionError):
        raise LocalError("Invalid Windows IPC endpoint descriptor") from None
    if not (
        isinstance(data, dict)
        and set(data) == {"version", "port", "token"}
        and data["version"] == 1
        and type(data["port"]) is int
        and 1 <= data["port"] <= 65535
        and isinstance(data["token"], str)
        and len(data["token"]) >= 32
    ):
        raise LocalError("Invalid Windows IPC endpoint descriptor")
    return data["port"], data["token"]


def _write_windows_endpoint(path, port, token):
    payload = json.dumps({"version": 1, "port": port, "token": token}) + "\n"
    temporary = None
    try:
        with NamedTemporaryFile(
            mode="w",
            encoding="utf-8",
            dir=path.parent,
            prefix=".teamup-ipc-",
            delete=False,
        ) as target:
            temporary = Path(target.name)
            target.write(payload)
            target.flush()
            os.fsync(target.fileno())
        temporary.replace(path)
        temporary = None
    finally:
        if temporary is not None:
            temporary.unlink(missing_ok=True)


# Windows refuses to delete a file that another process has open without delete
# sharing (ERROR_SHARING_VIOLATION). Readers outside TeamUp, such as scripts,
# antivirus or backup tools, can hold the stale endpoint briefly (#626).
_SHARING_VIOLATION = 32
STALE_ENDPOINT_UNLINK_SECONDS = 1.0
_STALE_ENDPOINT_UNLINK_PAUSE = 0.05


def _unlink_stale_endpoint(path):
    """Delete the stale Windows endpoint, waiting briefly for a reader to close it.

    Only a sharing violation is retried, for at most
    STALE_ENDPOINT_UNLINK_SECONDS. Any other error, including access denied,
    and a sharing violation that outlasts the bound, is raised as before.
    """
    deadline = time.monotonic() + STALE_ENDPOINT_UNLINK_SECONDS
    while True:
        try:
            path.unlink(missing_ok=True)
            return
        except PermissionError as exc:
            if (
                getattr(exc, "winerror", None) != _SHARING_VIOLATION
                or time.monotonic() >= deadline
            ):
                raise
        time.sleep(_STALE_ENDPOINT_UNLINK_PAUSE)


def _remove_stale_socket(path):
    if sys.platform == "win32":
        try:
            private_socket(path)
        except FileNotFoundError:
            return
        try:
            port, _ = _read_windows_endpoint(path)
        except LocalError:
            _unlink_stale_endpoint(path)
            return
        with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as probe:
            probe.settimeout(0.5)
            try:
                probe.connect(("127.0.0.1", port))
            except OSError:
                _unlink_stale_endpoint(path)
                return
        raise LocalError("Client socket is already in use")
    try:
        private_socket(path)
    except FileNotFoundError:
        return
    with socket.socket(socket.AF_UNIX, socket.SOCK_STREAM) as probe:
        probe.settimeout(0.5)
        try:
            probe.connect(str(path))
        except ConnectionRefusedError:
            path.unlink()
            return
    raise LocalError("Client socket is already in use")


@contextmanager
def lock_endpoint(path, *, remove_stale_socket):
    """Hold the Client lock of the endpoint at ``path``.

    ``remove_stale_socket`` is for a caller that will listen there. Only that
    caller needs a path a socket can have, and it learns so before anything is
    created. Others lock the endpoint just to change the profile.
    """
    if remove_stale_socket:
        require_socket_path(path)
    private_directory(path.parent, create=True)
    fd = private_file(path.with_name(f"{path.name}.lock"), create=True)
    locked = False
    try:
        if sys.platform == "win32":
            os.lseek(fd, 0, os.SEEK_SET)
            try:
                msvcrt.locking(fd, msvcrt.LK_NBLCK, 1)
                locked = True
            except OSError:
                raise EndpointInUse("Client socket is already in use") from None
        else:
            try:
                fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
            except BlockingIOError:
                raise EndpointInUse("Client socket is already in use") from None
        if remove_stale_socket:
            _remove_stale_socket(path)
        yield
    finally:
        if sys.platform == "win32" and locked:
            with suppress(OSError):
                os.lseek(fd, 0, os.SEEK_SET)
                msvcrt.locking(fd, msvcrt.LK_UNLCK, 1)
        os.close(fd)


STOP_POLL_SECONDS = 0.5


def stop_request(path):
    """The file that asks the Client at the endpoint ``path`` to stop (#577).

    The Client's directory is private, so only its own user can create it.
    """
    return path.with_name(f"{path.name}.stop")


def request_stop(path):
    """Ask the Client at ``path`` to stop; repeat it until its lock is free."""
    os.close(private_file(stop_request(path), create=True))


async def stop_requested(path):
    """Return once somebody asked the Client at ``path`` to stop."""
    request = stop_request(path)
    while not os.path.lexists(request):
        await asyncio.sleep(STOP_POLL_SECONDS)
    with suppress(OSError):
        request.unlink()


def endpoint_in_use(path):
    """Whether a live process holds the lock of the Client endpoint at ``path``.

    A Client reads and parses its profile, then takes this lock and holds it
    until it exits, signed in or not, so the lock answers for a Client that has
    no socket yet.
    Nothing is created or changed: a socket directory or lock file that does not
    exist is not in use, and one that is not private raises ``LocalError``. A
    lock file left by a process that has exited is not in use.

    The operating system does not report the holder of this kind of lock, so
    the function asks for the lock shared and without waiting, and gives it
    back at once. A Client that asked for the lock in that instant would be
    refused, so call this only where none is expected to start, as when its
    profile does not exist. The answer is about this moment only: a Client that
    read its profile just before the file was deleted, and has not asked for
    the lock yet, is reported as not in use and can still start.
    """
    try:
        private_directory(path.parent)
        fd = private_file(path.with_name(f"{path.name}.lock"))
    except FileNotFoundError:
        return False
    try:
        if sys.platform == "win32":
            os.lseek(fd, 0, os.SEEK_SET)
            try:
                msvcrt.locking(fd, msvcrt.LK_NBRLCK, 1)
            except OSError:
                return True
            os.lseek(fd, 0, os.SEEK_SET)
            msvcrt.locking(fd, msvcrt.LK_UNLCK, 1)
            return False
        try:
            fcntl.flock(fd, fcntl.LOCK_SH | fcntl.LOCK_NB)
        except BlockingIOError:
            return True
        fcntl.flock(fd, fcntl.LOCK_UN)
        return False
    finally:
        os.close(fd)


async def open_endpoint(path, *, limit):
    """Connect to the local Client IPC endpoint and authenticate the transport."""
    private_directory(path.parent)
    private_socket(path)
    if sys.platform == "win32":
        port, token = _read_windows_endpoint(path)
        reader, writer = await asyncio.open_connection(
            "127.0.0.1", port, limit=limit
        )
        try:
            if not same_user(writer.get_extra_info("socket")):
                raise LocalError("Unexpected socket peer")
            writer.write(frame({"ipc_token": token}))
            await writer.drain()
        except BaseException:
            writer.close()
            raise
        return reader, writer
    reader, writer = await asyncio.open_unix_connection(path, limit=limit)
    try:
        if not same_user(writer.get_extra_info("socket")):
            raise LocalError("Unexpected socket peer")
    except BaseException:
        writer.close()
        raise
    return reader, writer


def _unix_socket_temp_path(path):
    """A short temporary sibling path to bind the Unix socket under (#1173).

    The socket is made private and starts listening before the final path
    appears, so a caller never sees it too early. The temporary name stays in
    the same folder (the rename is atomic) and within the same ``sun_path``
    limit as ``path``, including a path exactly at the limit. Returns ``None``
    when the final path exists or no sibling name fits; the caller then binds
    the final path directly.
    """
    if os.path.lexists(path):
        return None
    room = _socket_path_limit() - len(os.fsencode(path.parent)) - 1
    if room < 1:
        return None
    final = os.fsencode(path.name)
    for _ in range(16):
        token = secrets.token_hex(8).encode()
        name = b"." + token[: room - 1] if room >= 2 else token[:room]
        if name == final:
            continue
        candidate = path.with_name(os.fsdecode(name))
        if not os.path.lexists(candidate):
            return candidate
    return None


def _unlink_owned_socket(path, entry):
    """Remove ``path`` only if it is still the socket file described by ``entry``."""
    try:
        current = path.lstat()
    except FileNotFoundError:
        return
    if (entry.st_dev, entry.st_ino) == (current.st_dev, current.st_ino):
        path.unlink()


def _bind_unix_socket(path):
    """Bind, make private and listen on a Unix socket before publishing ``path``.

    Binds under a short temporary sibling, chmod(0o600), listener.listen(),
    then atomically renames it onto ``path`` (#1173). Returns
    ``(listener, owned_path, entry)``: the listening socket, the path holding
    it (``path`` once published), and the socket file's ``lstat`` entry so a
    later stop removes only this listener's file. On failure nothing of this
    listener is left behind.
    """
    listener = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
    owned_path = None
    owned_entry = None
    try:
        staging = None
        for _ in range(8):
            candidate = _unix_socket_temp_path(path)
            if candidate is None:
                break
            try:
                listener.bind(os.fspath(candidate))
            except OSError as error:
                if error.errno == errno.EADDRINUSE:
                    continue
                raise
            staging = candidate
            break
        if staging is None:
            listener.bind(os.fspath(path))
            owned_path = path
        else:
            owned_path = staging
        owned_entry = owned_path.lstat()
        owned_path.chmod(0o600)
        listener.listen(socket.SOMAXCONN)
        if staging is not None:
            if os.path.lexists(path):
                raise LocalError("Client socket is already in use")
            os.replace(staging, path)
            owned_path = path
        return listener, owned_path, owned_entry
    except BaseException:
        listener.close()
        if owned_entry is not None:
            with suppress(OSError):
                _unlink_owned_socket(owned_path, owned_entry)
        raise


@asynccontextmanager
async def listen(path, handle):
    require_socket_path(path)
    clients = set()

    if sys.platform == "win32":
        token = secrets.token_urlsafe(32)

        async def authenticated_handle(reader, writer):
            try:
                if not same_user(writer.get_extra_info("socket")):
                    raise LocalError("Unexpected socket peer")
                async with asyncio.timeout(5):
                    line = await reader.readline()
                if not line or len(line) > 512 or not line.endswith(b"\n"):
                    raise LocalError("Invalid Windows IPC handshake")
                handshake = decode_json(line)
                if not (
                    isinstance(handshake, dict)
                    and set(handshake) == {"ipc_token"}
                    and isinstance(handshake["ipc_token"], str)
                    and hmac.compare_digest(handshake["ipc_token"], token)
                ):
                    raise LocalError("Unauthorized Windows IPC peer")
            except (OSError, LocalError, ValueError, TimeoutError, RecursionError):
                writer.close()
                with suppress(OSError):
                    await writer.wait_closed()
                return
            await handle(reader, writer)

        def connected(reader, writer):
            task = asyncio.create_task(authenticated_handle(reader, writer))
            clients.add(task)
            task.add_done_callback(clients.discard)

        server = await asyncio.start_server(
            connected, host="127.0.0.1", port=0, limit=REQUEST_LIMIT
        )
        port = server.sockets[0].getsockname()[1]
        entry = None
        try:
            _write_windows_endpoint(path, port, token)
            entry = path.lstat()
            yield
        finally:
            server.close()
            for task in clients:
                task.cancel()
            await asyncio.gather(*clients, return_exceptions=True)
            await server.wait_closed()
            if entry is not None:
                try:
                    current = path.lstat()
                    if (entry.st_dev, entry.st_ino) == (current.st_dev, current.st_ino):
                        path.unlink()
                except FileNotFoundError:
                    pass
        return

    def connected(reader, writer):
        task = asyncio.create_task(handle(reader, writer))
        clients.add(task)
        task.add_done_callback(clients.discard)

    listener, owned_path, entry = _bind_unix_socket(path)
    try:
        server = await asyncio.start_unix_server(
            connected, sock=listener, limit=REQUEST_LIMIT
        )
        try:
            yield
        finally:
            server.close()
            for task in clients:
                task.cancel()
            await asyncio.gather(*clients, return_exceptions=True)
            await server.wait_closed()
    finally:
        listener.close()
        _unlink_owned_socket(owned_path, entry)
