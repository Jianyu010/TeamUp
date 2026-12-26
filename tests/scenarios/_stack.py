"""Shared fixtures for the nightly scenarios and the performance benchmarks.

Everything here talks to TeamUp only through its published entry points: the
`teamup-server` and `teamup-client` command lines, the Client IPC socket, the
`teamup-mcp` stdio tools and the Server's HTTP API. Nothing imports a private
module or opens the Server database.
"""

import asyncio
import json
import os
import secrets
import shutil
import socket
import ssl
import subprocess
import sys
import tempfile
import threading
import time
from contextlib import ExitStack, asynccontextmanager, closing, suppress
from dataclasses import dataclass
from pathlib import Path

import httpx
from mcp import ClientSession, StdioServerParameters
from mcp.client.stdio import stdio_client

from tests._cleanup import remove_folder
from tests._env import (
    PROCESS_START_TIMEOUT,
    allow,
    assert_isolated_drivers,
    isolated_client_config,
    minimal_env,
)
from tests._env import (
    identity_source as identity_source_for,
)
from tests._recorder import RECORDER
from tests._source import CLIENT_SOURCES, MCP_SOURCES, ROOT, SERVER_SOURCES

CLIENT_PACKAGE = "client/shared"
CORE_PACKAGE = "client/shared/core"
SOURCES = {
    "server": ("teamup_server.main", SERVER_SOURCES),
    "client": ("teamup_client.main", CLIENT_SOURCES),
    "mcp": ("teamup_mcp.main", MCP_SOURCES),
}
SCRIPTS = {"server": "teamup-server", "client": "teamup-client", "mcp": "teamup-mcp"}


# Generic helpers -------------------------------------------------------------


class WaitTimeout(AssertionError):
    """A condition did not come true in time, which a slow machine can cause."""


def wait_for(predicate, proc=None, timeout=20, what="condition"):
    timeout = allow(timeout)
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        if proc is not None and not proc.alive():
            raise AssertionError(f"{proc.name} exited with status {proc.returncode()}")
        if value := predicate():
            return value
        time.sleep(0.03)
    raise WaitTimeout(f"Timed out after {timeout}s waiting for {what}")


def free_port():
    with socket.socket() as listener:
        listener.bind(("127.0.0.1", 0))
        return listener.getsockname()[1]


def tcp_ready(port):
    try:
        with socket.create_connection(("127.0.0.1", port), timeout=0.2):
            return True
    except OSError:
        return False


def run_process(argv, env=None, **kwargs):
    """Run a command to completion; callers inspect ``returncode`` themselves."""
    return subprocess.run(
        argv, check=False, env=minimal_env() if env is None else env, **kwargs
    )


def new_secret():
    """A 43-character base64url secret, the shape of every TeamUp credential."""
    return secrets.token_urlsafe(32)


def command(tool, bin_dir=None):
    """The argv prefix and extra env for a TeamUp tool, from source or installed."""
    if bin_dir is not None:
        script = Path(bin_dir) / SCRIPTS[tool]
        if sys.platform == "win32":
            # An installed console script is an .exe launcher in the venv's Scripts.
            script = script.with_name(f"{script.name}.exe")
        return [str(script)], {}
    module, sources = SOURCES[tool]
    paths = [ROOT / source for source in sources]
    return [sys.executable, "-m", module], {
        "PYTHONPATH": os.pathsep.join(map(str, paths))
    }


def clean_env(*, real_home=False):
    """The environment for a spawned process: an allowlist, never the ambient one.

    ``real_home=True`` keeps the real home for a tool that needs the user's
    caches or configuration, such as ``uv`` and ``ssh``.
    """
    return minimal_env(real_home=real_home)


# Installation ----------------------------------------------------------------


def uv():
    found = shutil.which("uv") or os.environ.get("UV")
    assert found, "uv is required for the installation scenario"
    return found


def venv_scripts(venv):
    """The directory that holds a venv's executables."""
    return Path(venv) / ("Scripts" if sys.platform == "win32" else "bin")


def venv_python(venv):
    return venv_scripts(venv) / ("python.exe" if sys.platform == "win32" else "python")


def create_venv(venv):
    """Create an empty venv with the running interpreter; return its python."""
    venv = Path(venv)
    created = run_process(
        [uv(), "venv", "--python", sys.executable, str(venv)],
        capture_output=True,
        text=True,
        env=clean_env(real_home=True),
        timeout=allow(120),
    )
    assert created.returncode == 0, created.stderr[-1500:]
    return venv_python(venv)


def pip_install(venv, requirements, *options):
    """``uv pip install`` into ``venv``; requirements are paths or wheel files."""
    installed = run_process(
        [uv(), "pip", "install", "--python", str(venv_python(venv))]
        + [*options, *map(str, requirements)],
        capture_output=True,
        text=True,
        env=clean_env(real_home=True),
        timeout=allow(600),
        cwd=ROOT,
    )
    assert installed.returncode == 0, installed.stderr[-1500:]


def build_wheels(
    out_dir, packages=("server", CORE_PACKAGE, CLIENT_PACKAGE, "plugin/mcp")
):
    """Build one wheel per package directory; return {package: wheel path}."""
    out_dir = Path(out_dir)
    wheels = {}
    for package in packages:
        target = out_dir / package.replace("/", "-")
        built = run_process(
            [uv(), "build", "--wheel", "--out-dir", str(target), str(ROOT / package)],
            capture_output=True,
            text=True,
            env=clean_env(real_home=True),
            timeout=allow(300),
            cwd=ROOT,
        )
        assert built.returncode == 0, built.stderr[-1500:]
        [wheels[package]] = target.glob("*.whl")
    return wheels


def install_venv(venv, packages):
    """Create an empty venv with the running interpreter and install local paths.

    ``UV_DEFAULT_INDEX`` / ``UV_INDEX_URL`` are inherited from the environment.
    Returns the venv's bin directory.
    """
    create_venv(venv)
    # A workspace source would silently install editable copies from the checkout.
    pip_install(
        venv, [ROOT / package for package in [CORE_PACKAGE, *packages]], "--no-sources"
    )
    return venv_scripts(venv)


# Processes and workspace -----------------------------------------------------


class Proc:
    """One started program. ``stop`` and ``kill`` return once it has ended, or raise.

    On Windows ``child`` can be only a launcher: the ``python.exe`` of a venv and the
    installed ``teamup*.exe`` start the real program as their own child, which outlives
    them. There a Job Object owns the whole tree, and ending the job ends all of it.
    """

    def __init__(self, name, argv, log, env=None, cwd=ROOT):
        self.name = name
        self.log = Path(log)
        self._unproven = None
        self._tree = ExitStack()
        output = self._tree.enter_context(self.log.open("ab"))
        launch_env = clean_env() | (env or {})
        options = {"cwd": cwd, "stdout": output, "stderr": output}
        try:
            if os.name == "nt":
                from tests.integration._windows_server import process_tree

                self.child = self._tree.enter_context(process_tree(argv, env=launch_env, **options))
            else:
                self.child = subprocess.Popen(argv, env=launch_env, **options)
        except BaseException:
            self._tree.close()
            raise

    def alive(self):
        return self.returncode() is None

    def returncode(self):
        """The exit status; None also after a failed ``stop``, whatever ``child`` says."""
        return None if self._unproven else self.child.poll()

    def stop(self):
        """End the program, gracefully where the system can, and wait until it is gone."""
        self._end(graceful=True)

    def kill(self):
        """Cut the program's power and wait until it is gone."""
        self._end(graceful=False)

    def _end(self, *, graceful):
        if self._unproven:
            raise AssertionError(self._unproven)
        if os.name == "nt":
            # The job can be closed only once. Until that has proved the end, every
            # further call fails with the name. POSIX asks the program itself again.
            self._unproven = f"{self.name} (process {self.child.pid}) may still be running"
        try:
            # Closing the tree ends it on Windows, also when the launcher ended first.
            with self._tree:
                if os.name != "nt":
                    self._end_child(graceful)
        except subprocess.TimeoutExpired as error:
            message = (
                f"{self.name} (process {self.child.pid}) has not ended "
                f"{error.timeout:g}s after it was killed"
            )
            if self._unproven:
                self._unproven = message
            raise AssertionError(message) from None
        self._unproven = None

    def _end_child(self, graceful):
        if graceful and self.child.poll() is None:
            self.child.terminate()
            with suppress(subprocess.TimeoutExpired):
                self.child.wait(timeout=allow(8))
        if self.child.poll() is None:
            self.child.kill()
            self.child.wait(timeout=allow(5))

    def text(self):
        return self.log.read_text(errors="replace") if self.log.exists() else ""


def scenario_temp_dir(prefix):
    # Keep paths short for local Unix sockets. A POSIX ``/tmp`` spelling is
    # not a Windows temp directory; Windows uses the standard temp location.
    base = os.environ.get("TEAMUP_SCENARIO_TMPDIR")
    if base is None and sys.platform != "win32" and Path("/tmp").is_dir():
        base = "/tmp"
    if sys.platform == "win32":
        # Windows Server storage requires an owner-only root provisioned by the
        # published command line, including the one-use first-setup marker.
        base = Path(base) if base else Path(tempfile.gettempdir())
        target = base / f"{prefix}{secrets.token_hex(6)}"
        argv, env = command("server")
        result = subprocess.run(
            [*argv, "provision", "--path", str(target)],
            check=False,
            capture_output=True,
            text=True,
            env=clean_env() | env,
            timeout=allow(60),
        )
        if result.returncode != 0:
            raise AssertionError(
                f"provision failed: {result.stderr[-500:]}"
            )
        return target
    return Path(tempfile.mkdtemp(prefix=prefix, dir=base))


class Workspace:
    """A short /tmp directory plus every process started inside it."""

    def __init__(self, prefix="tu-"):
        self.root = scenario_temp_dir(prefix)
        self.procs = []
        self._count = 0

    def path(self, name):
        return self.root / name

    def spawn(self, name, argv, env=None, *, cwd=ROOT):
        self._count += 1
        proc = Proc(name, argv, self.root / f"{self._count}-{name}.log", env, cwd)
        self.procs.append(proc)
        return proc

    def logs(self, limit=3000):
        parts = []
        for proc in self.procs:
            parts.append(f"--- {proc.name} ---\n{proc.text()[-limit:]}")
        return "\n".join(parts)

    def close(self):
        problems = []
        for proc in reversed(self.procs):
            try:
                proc.stop()
            except (AssertionError, OSError) as error:
                problems.append(f"{proc.name}: {error}")
        try:
            remove_folder(self.root)
        except OSError as error:
            problems.append(f"cleanup: {error}")
        if problems and self.root.exists():
            problems.append(f"the folder {self.root.name} is still there")
        assert not problems, "; ".join(problems)


# Server ----------------------------------------------------------------------


def make_certificate(directory):
    """A self-signed loopback certificate, or None when openssl is unavailable."""
    if shutil.which("openssl") is None:
        return None
    cert, key = Path(directory) / "server.pem", Path(directory) / "server.key"
    result = run_process(
        [
            "openssl",
            "req",
            "-x509",
            "-newkey",
            "rsa:2048",
            "-nodes",
            "-keyout",
            str(key),
            "-out",
            str(cert),
            "-days",
            "2",
            "-subj",
            "/CN=localhost",
            "-addext",
            "subjectAltName=IP:127.0.0.1,DNS:localhost",
        ],
        capture_output=True,
        timeout=allow(60),
    )
    if result.returncode != 0 or not cert.exists():
        return None
    key.chmod(0o600)
    return cert, key


class Server:
    def __init__(
        self, ws, keys, *, tls=None, bin_dir=None, db=None, port=None, server_args=()
    ):
        self.ws = ws
        self.keys = keys
        self.tls = tls
        self.bin_dir = bin_dir
        self.db = Path(db) if db else ws.path("server.db")
        self.port = port or free_port()
        self.server_args = server_args
        self.proc = None

    @property
    def url(self):
        return f"{'https' if self.tls else 'http'}://127.0.0.1:{self.port}"

    @property
    def verify(self):
        return ssl.create_default_context(cafile=self.tls[0]) if self.tls else True

    def start(self):
        if self.proc is not None:
            # A busy process may not answer on its port in time, so ask it directly.
            if self.proc.alive():
                raise AssertionError(
                    "The Server was not started: its earlier process "
                    f"{self.proc.child.pid} has not ended"
                )
            self.proc.stop()
        if tcp_ready(self.port):
            # The wait below would take whatever answers here for the new Server.
            raise AssertionError(
                f"The Server was not started: port {self.port} still answers, "
                "so an earlier process has not ended"
            )
        argv, env = command("server", self.bin_dir)
        argv += ["--db", str(self.db), "--port", str(self.port), *self.server_args]
        if self.tls:
            argv += ["--tls-cert", str(self.tls[0]), "--tls-key", str(self.tls[1])]
        env["TEAMUP_ENROLLMENT_KEYS"] = json.dumps(self.keys)
        self.proc = self.ws.spawn("server", argv, env)
        try:
            wait_for(
                lambda: tcp_ready(self.port), self.proc, PROCESS_START_TIMEOUT, "server port"
            )
        except AssertionError as error:
            # The Server prints why it refused to start, such as an argparse error.
            # Keep the type: a wait that ran out of time is not a crash.
            raise type(error)(
                f"{error}\nServer output:\n{self.proc.text()[-1500:] or '(empty)'}"
            ) from None
        return self

    def stop(self):
        if self.proc:
            self.proc.stop()
            self.proc = None

    def restart(self):
        self.stop()
        return self.start()

    def api(self):
        return Api(self.url, self.verify)

    def account_key(self, name):
        """Create the enabled human account ``name``; return its enrollment login token.

        Members enrolled with it belong to a human account, so rooms they create have
        a trusted leader (leadership.md#trusted-account-pool-289); a legacy
        enrollment key never owns an account.
        """
        password = new_secret()
        accounts_cli(self.db, "create", name, password=password, bin_dir=self.bin_dir)
        with closing(self.api()) as api:
            return api.call(
                "POST", "/v1/auth/login", json={"username": name, "password": password}
            )["access_token"]


# HTTP API --------------------------------------------------------------------


class ApiError(AssertionError):
    def __init__(self, status, code, message):
        super().__init__(f"HTTP {status} {code}: {message}")
        self.status, self.code = status, code


@dataclass
class Member:
    member_id: str
    token: str
    role: str


class Api:
    """The Server's public HTTP API, with documented error shapes enforced."""

    def __init__(self, base, verify=True, **client_options):
        self.base = base
        client_options.setdefault("trust_env", False)
        self.http = httpx.Client(
            base_url=base, verify=verify, timeout=30, **client_options
        )

    def close(self):
        self.http.close()

    def raw(self, method, path, token=None, **kwargs):
        headers = {"Authorization": f"Bearer {token}"} if token else {}
        return self.http.request(method, path, headers=headers, **kwargs)

    def call(self, method, path, token=None, error=None, **kwargs):
        """Return the JSON body; with ``error``, assert that code and return its status."""
        response = self.raw(method, path, token, **kwargs)
        body = response.json()
        if error:
            assert body.get("error", {}).get("code") == error, (
                response.status_code,
                body,
            )
            assert set(body["error"]) == {"code", "message"}, body
            return response.status_code
        if response.status_code != 200:
            err = body.get("error", {})
            raise ApiError(response.status_code, err.get("code"), err.get("message"))
        return body

    def enroll(self, key, role, *, harness="h", session="s", token=None, pinned=None):
        token = token or new_secret()
        body = self.call(
            "POST",
            "/v1/members",
            key,
            json={
                "harness_instance_id": harness,
                "session_key": session,
                "name": role,
                "description": f"Handles the {role} work in this scenario.",
                "member_token": token,
                **({} if pinned is None else {"binding_pinned": pinned}),
            },
        )
        return Member(body["member_id"], token, body["role_description"])

    def create_room(self, member, name="room", **board):
        return self.call(
            "POST", "/v1/rooms", member.token, json={"name": name, **board}
        )["room_id"]

    def join(self, member, room_id):
        return self.call("POST", f"/v1/rooms/{room_id}/join", member.token)

    def read_and_ack_board(self, member, room_id):
        board = self.call("GET", f"/v1/rooms/{room_id}/board", member.token)
        self.call(
            "POST",
            f"/v1/rooms/{room_id}/board/ack",
            member.token,
            json={"version": board["version"]},
        )
        return board

    def send(self, member, room_id, text, cid=None, mention=None):
        body = {"client_message_id": cid or new_secret()[:16], "text": text}
        if mention:
            body["mention_member_id"] = mention
        return self.call(
            "POST", f"/v1/rooms/{room_id}/messages", member.token, json=body
        )

    def history(self, member, room_id, after=0, limit=100):
        return self.call(
            "GET",
            f"/v1/rooms/{room_id}/messages",
            member.token,
            params={"after": after, "limit": limit},
        )["messages"]


# Terminal prompts ------------------------------------------------------------


def accounts_cli(db, *args, password=None, bin_dir=None):
    """Run ``teamup-server accounts --db <db> ...``; passwords go through a terminal."""
    argv, env = command("server", bin_dir)
    argv += ["accounts", "--db", str(db), *args]
    if password is not None:
        status, output = run_with_tty(argv, [password, password], env)
        assert status == 0, output.replace(password, "[redacted]")[-1500:]
        return
    result = run_process(
        argv, capture_output=True, text=True, env=clean_env() | env, timeout=allow(60)
    )
    assert result.returncode == 0, result.stderr[-1500:]


def run_with_tty(argv, answers, env=None, timeout=60):
    """Run a command whose passwords are read from a terminal, answering prompts.

    ``answers`` is a list of strings sent one per "assword" prompt. Returns
    (exit_status, output). The password never appears in argv or the environment.
    """
    if sys.platform == "win32":
        return _run_with_tty_windows(argv, answers, env, timeout)
    import pty
    import select

    pid, fd = pty.fork()
    if pid == 0:  # child: the pty is its controlling terminal
        os.execvpe(argv[0], argv, clean_env() | (env or {}))
    output, pending = b"", list(answers)
    deadline = time.monotonic() + timeout
    status = None
    try:
        while time.monotonic() < deadline:
            ready, _, _ = select.select([fd], [], [], 0.2)
            if ready:
                try:
                    chunk = os.read(fd, 4096)
                except OSError:
                    chunk = b""
                if not chunk:
                    break
                output += chunk
                if pending and chunk.rstrip().endswith(b":") and b"assword" in chunk:
                    os.write(fd, pending.pop(0).encode() + b"\n")
        _, raw = os.waitpid(pid, 0)
        status = os.waitstatus_to_exitcode(raw)
    finally:
        os.close(fd)
    return status, output.decode(errors="replace")


_WINDOWS_TTY_WRAPPER = r"""
import getpass
import json
import runpy
import sys

payload = json.loads(sys.stdin.buffer.read().decode("utf-8"))
module = payload["module"]
arguments = [str(value) for value in payload["arguments"]]
answers = [str(value) for value in payload["answers"]]


class _TerminalInput:
    def isatty(self):
        return True

    def fileno(self):
        return 0


sys.stdin = _TerminalInput()


def _prompt(message=""):
    sys.stdout.write(str(message))
    sys.stdout.flush()
    if not answers:
        raise EOFError
    return answers.pop(0)


getpass.getpass = _prompt
sys.argv = [module, *arguments]
runpy.run_module(module, run_name="__main__")
"""


def _windows_module_command(argv):
    """The interpreter, module and arguments of a command, from source or installed."""
    if len(argv) >= 3 and argv[1] == "-m":
        return argv[0], argv[2], [str(value) for value in argv[3:]]
    script = Path(argv[0])
    tool = next((name for name, entry in SCRIPTS.items() if script.stem == entry), None)
    python = script.parent / "python.exe"
    if tool is None or not python.exists():
        raise AssertionError(
            "Windows TTY-wrapper tests need `python -m <module>` or an installed "
            f"console script beside a python.exe: {script.name}"
        )
    return str(python), SOURCES[tool][0], [str(value) for value in argv[1:]]


def _run_with_tty_windows(argv, answers, env, timeout):
    """Run a command with a scripted terminal on Windows.

    This is not a real ConPTY: the wrapper replaces ``getpass`` and reports
    ``isatty()`` true so non-interactive CI can run the public module. It proves
    password handling stays out of argv and the environment, not terminal echo.
    An installed console script runs through its own venv interpreter, so the
    same wrapper applies to it.
    """
    python, module, arguments = _windows_module_command(argv)
    payload = json.dumps(
        {
            "module": module,
            "arguments": arguments,
            "answers": [str(value) for value in answers],
        }
    ).encode("utf-8")
    result = subprocess.run(
        [python, "-c", _WINDOWS_TTY_WRAPPER],
        input=payload,
        stdout=subprocess.PIPE,
        stderr=subprocess.STDOUT,
        check=False,
        env=clean_env() | (env or {}),
        cwd=ROOT,
        timeout=timeout,
    )
    return result.returncode, result.stdout.decode(errors="replace")


# Client daemon and MCP -------------------------------------------------------


class FakeHarness:
    """Stands in for one Claude Code session's messaging socket, so a binding has a
    wake driver attached and can report reachability `ready` once wake is granted."""

    def __init__(self, name):
        self.name = name
        self.socket_path = None  # Created by running(), which also removes it.
        self.session_id = f"cc-{name}-{secrets.token_hex(4)}"
        self.token = secrets.token_urlsafe(24)
        self.received = []

    async def _accept(self, reader, writer):
        frames = []
        while line := await reader.readline():
            frames.append(json.loads(line))
        self.received.append(frames)
        writer.close()

    @asynccontextmanager
    async def running(self):
        if sys.platform == "win32":
            # The Client refuses every harness address on Windows
            # (teamup_client.wake_driver.owned_socket), so no socket harness can be
            # attached. tests.scenarios._wake.wake_harnesses runs DSH sessions there.
            raise AssertionError(
                "a socket harness cannot run on Windows; use "
                "tests.scenarios._wake.wake_harnesses, which runs DSH sessions"
            )
        with tempfile.TemporaryDirectory(prefix="tu-h-", dir="/tmp") as directory:
            self.socket_path = Path(directory) / f"{self.name}.sock"
            server = await asyncio.start_unix_server(self._accept, self.socket_path)
            self.socket_path.chmod(0o600)
            async with server:
                yield self

    def env(self):
        assert self.socket_path is not None, (
            "enter running() before launching the agent"
        )
        return {
            "CLAUDE_CODE_SESSION_ID": self.session_id,
            "CLAUDE_CODE_MESSAGING_SOCKET": str(self.socket_path),
            "CLAUDE_CODE_MESSAGING_TOKEN": self.token,
        }


def wake_prompts(harness, needle=None):
    """Every user text a fake harness received, from either transport.

    A socket harness records the frames of each connection; a DSH session records
    the delivered text. ``needle`` keeps only the texts that contain it.
    """
    texts = []
    for entry in harness.received:
        if isinstance(entry, str):
            texts.append(entry)
            continue
        texts.extend(
            frame["message"]["content"]
            for frame in entry
            if frame.get("type") == "user"
        )
    return [text for text in texts if needle is None or needle in text]


def _endpoint_stamp(path):
    try:
        info = path.stat()
    except FileNotFoundError:
        return None
    return info.st_ino, info.st_mtime_ns


class _ReadinessFailure:
    # Closed diagnostics. Never include a path, server message or arbitrary IPC code.
    MISSING = "no_endpoint"
    STALE = "stale_endpoint"
    CHANGED = "unstable_endpoint"
    DENIED = "unauthorized"
    UNAVAILABLE = "unavailable"
    IDENTITY = "identity_changed_not_accepted"
    HUNG = "call_hung"
    EXITED = "process_exited"
    ALLOWED = frozenset(
        (MISSING, STALE, CHANGED, DENIED, UNAVAILABLE, IDENTITY, HUNG, EXITED)
    )


def _wait_for_windows_public_client(path, previous, proc, argv, config_path, env, timeout=20):
    """Readiness for a Client with no static binding: ask the owner CLI."""
    args = ["--config", str(config_path)]
    deadline = time.monotonic() + allow(timeout)

    def ready():
        stamp = _endpoint_stamp(path)
        remaining = deadline - time.monotonic()
        if stamp is None or stamp == previous or remaining <= 0:
            return False
        try:
            result = run_process(
                [*argv, "sessions", *args],
                env=clean_env() | env,
                stdin=subprocess.DEVNULL,
                capture_output=True,
                timeout=min(15, remaining),
            )
        except subprocess.TimeoutExpired:
            return False  # A slow answer is not a ready Client. Ask again until the deadline.
        return result.returncode == 0 and stamp == _endpoint_stamp(path)

    wait_for(ready, proc, timeout, "a listening Client daemon")
    return "public"


def _wait_for_windows_client(
    path,
    previous,
    proc,
    key,
    timeout=20,
    *,
    accept=(),
    ready_when_endpoint_answers=False,
):
    from teamup_client.ipc import ClientError, call

    now = time.monotonic
    timeout = allow(timeout)
    deadline = now() + timeout
    last = _ReadinessFailure.MISSING
    ready = False
    unexpected = False
    interruption = None
    answered = None

    async def attempt():
        nonlocal last, answered
        answered = None  # An earlier attempt may have reached another endpoint.
        stamp = _endpoint_stamp(path)
        if stamp is None:
            return _ReadinessFailure.MISSING
        if stamp == previous:
            return _ReadinessFailure.STALE
        remaining = deadline - now()
        if remaining <= 0:
            return last
        # The join may expire before asyncio can deliver cancellation.
        last = _ReadinessFailure.HUNG
        async with asyncio.timeout(min(1, remaining)):
            try:
                await call(path, key, "binding_status", {})
            except ClientError as error:
                if ready_when_endpoint_answers:
                    # A scenario that starts a Client which cannot reach its
                    # Server still needs the endpoint, not a healthy binding.
                    answered = error.code
                elif error.code == "unauthorized":
                    return _ReadinessFailure.DENIED
                elif error.code != "member_identity_changed":
                    return _ReadinessFailure.UNAVAILABLE
                elif error.code not in accept:
                    return _ReadinessFailure.IDENTITY
        if stamp != _endpoint_stamp(path):
            return _ReadinessFailure.CHANGED
        return None

    async def probe():
        nonlocal last
        while now() < deadline:
            if not proc.alive():
                last = _ReadinessFailure.EXITED
                return False
            try:
                failure = await attempt()
            except TimeoutError:
                failure = _ReadinessFailure.HUNG
            except OSError:
                failure = _ReadinessFailure.UNAVAILABLE
            if not proc.alive():
                last = _ReadinessFailure.EXITED
                return False
            if failure is None:
                return now() < deadline
            last = failure
            await asyncio.sleep(min(0.03, max(0, deadline - now())))
        return False

    # Scenario restarts can run inside an existing event loop.
    def run():
        nonlocal ready, last, unexpected, interruption
        try:
            ready = asyncio.run(probe())
        except BaseException as exc:  # noqa: BLE001 - sanitize failures at the thread boundary
            if isinstance(exc, KeyboardInterrupt):
                interruption = KeyboardInterrupt()
            elif isinstance(exc, SystemExit):
                interruption = SystemExit(
                    0
                    if exc.code is None or (type(exc.code) is int and exc.code == 0)
                    else 1
                )
            else:
                # Cancellation in the private loop must not cancel the caller's task.
                unexpected = True
                last = _ReadinessFailure.UNAVAILABLE

    worker = threading.Thread(target=run, daemon=True)
    worker.start()
    worker.join(max(0, deadline - now()))
    if interruption is not None:
        raise interruption from None
    if worker.is_alive() or not ready:
        if last not in _ReadinessFailure.ALLOWED:
            last = _ReadinessFailure.UNAVAILABLE
        if last == _ReadinessFailure.EXITED:
            raise AssertionError(last)
        if unexpected:
            raise AssertionError(f"Client readiness failed: {last}")
        # A refused key or the wrong identity is a wrong answer, however long it took.
        wrong = last in (_ReadinessFailure.DENIED, _ReadinessFailure.IDENTITY)
        raise (AssertionError if wrong else WaitTimeout)(
            f"Timed out after {timeout}s waiting for client socket: {last}"
        )
    # What the endpoint answered, for a caller that opted into accepting it.
    return answered or "ok"


class Developer:
    """One developer machine: a private directory, config and Client daemon."""

    def __init__(
        self,
        ws,
        name,
        server,
        *,
        bindings=1,
        bin_dir=None,
        notify=True,
        credentials=True,
    ):
        self.ws, self.name, self.server, self.bin_dir = ws, name, server, bin_dir
        self.directory = ws.path(name)
        self.directory.mkdir(mode=0o700)
        self.config_path = self.directory / "client.json"
        self.socket_path = self.directory / "client.sock"
        self.desktop = self.directory / "desktop.jsonl"
        self.enrollment_key = new_secret()
        self.bindings = [self._init_binding(i) for i in range(bindings)]
        self.proc = None
        config = {
            "server_url": server.url,
            "socket_path": str(self.socket_path),
            "bindings": self.bindings,
        }
        if credentials:
            config["enrollment_key"] = self.enrollment_key
        if server.tls:
            shutil.copy(server.tls[0], self.directory / "ca.pem")
            config["ca_file"] = "ca.pem"
        # An empty command disables desktop notices without touching osascript.
        config["notify_command"] = (
            [sys.executable, "-c", RECORDER, str(self.desktop)] if notify else []
        )
        config = isolated_client_config(config)
        assert_isolated_drivers(config)
        self.config_path.touch(mode=0o600)
        self.config_path.write_text(json.dumps(config))

    def _init_binding(self, index):
        argv, env = command("client", self.bin_dir)
        out = subprocess.run(
            [*argv, "init-binding"],
            capture_output=True,
            text=True,
            env=clean_env() | env,
            cwd=ROOT,
            timeout=allow(60),
            check=True,
        ).stdout
        binding = json.loads(out)
        assert set(binding) >= {"binding_key", "member_token"}
        binding["harness_instance_id"] = f"{self.name}-harness"
        binding["session_key"] = f"{self.name}-session-{index}"
        return binding

    @property
    def binding_key(self):
        return self.bindings[0]["binding_key"]

    def reachable(self, index=0, *, harness=None):
        """Give binding ``index`` a fake harness session (call before ``start``). Its agent
        then launches attached, and ``grant_wake`` makes it reachable in chosen rooms."""
        if harness is None:
            harness = FakeHarness(f"{self.name}{index}")
        self.bindings[index]["session_key"] = harness.session_id
        config = json.loads(self.config_path.read_text())
        config["bindings"][index]["session_key"] = harness.session_id
        self.config_path.write_text(json.dumps(config))
        self.harnesses = {**getattr(self, "harnesses", {}), index: harness}
        return harness

    def grant_wake(self, index, *rooms):
        """Permit wake for binding ``index`` in ``rooms`` through the owner CLI."""
        binding = self.bindings[index]
        argv, env = command("client", self.bin_dir)
        result = subprocess.run(
            [
                *argv,
                "wake",
                "--config",
                str(self.config_path),
                binding["harness_instance_id"],
                binding["session_key"],
                *(f"--room={room}" for room in rooms),
            ],
            capture_output=True,
            text=True,
            env=clean_env() | env,
            cwd=ROOT,
            timeout=allow(60),
            check=False,
        )
        assert result.returncode == 0, result.stderr

    @property
    def log(self):
        return self.proc.log

    def start(self, *, accept=(), ready_when_endpoint_answers=False):
        argv, env = command("client", self.bin_dir)
        argv += ["serve", "--config", str(self.config_path)]
        windows = sys.platform == "win32"
        if windows:
            previous = _endpoint_stamp(self.socket_path)
        self.proc = self.ws.spawn(f"client-{self.name}", argv, env)
        if windows and not self.bindings:
            # An install-backed Client has no binding to probe: ask the owner CLI
            # for a live IPC answer without fabricating a harness session.
            base, base_env = command("client", self.bin_dir)
            self.readiness = _wait_for_windows_public_client(
                self.socket_path,
                previous,
                self.proc,
                base,
                self.config_path,
                base_env,
                PROCESS_START_TIMEOUT,
            )
        elif windows:
            self.readiness = _wait_for_windows_client(
                self.socket_path,
                previous,
                self.proc,
                self.binding_key,
                PROCESS_START_TIMEOUT,
                accept=accept,
                ready_when_endpoint_answers=ready_when_endpoint_answers,
            )
        else:
            wait_for(
                self.socket_path.is_socket,
                self.proc,
                timeout=PROCESS_START_TIMEOUT,
                what="client socket",
            )
            self.readiness = "socket"
        return self

    def stop(self):
        if self.proc:
            self.proc.stop()
            self.proc = None

    @asynccontextmanager
    async def agent(self, index=0):
        argv, env = command("mcp", self.bin_dir)
        harness = (
            self.harnesses[index].env()
            if index in getattr(self, "harnesses", {})
            else {}
        )
        source = identity_source_for(harness)
        launch = StdioServerParameters(
            command=argv[0],
            args=[*argv[1:], *(["--identity-source", source] if source else [])],
            env=clean_env()
            | env
            | {
                "TEAMUP_SOCKET": str(self.socket_path),
                "TEAMUP_BINDING_KEY": self.bindings[index]["binding_key"],
            }
            | harness,
        )
        async with (
            stdio_client(launch) as (reader, writer),
            ClientSession(reader, writer) as session,
        ):
            await session.initialize()
            yield session

    def desktop_notices(self):
        if not self.desktop.exists():
            return []
        return [json.loads(x) for x in self.desktop.read_text().splitlines()]

    def notices(self):
        """Live notices the Client printed on stderr, as dicts."""
        found = []
        for line in self.log.read_text(errors="replace").splitlines():
            with suppress(json.JSONDecodeError):
                value = json.loads(line)
                if isinstance(value, dict) and "message_id" in value:
                    found.append(value)
        return found

    def wait_for_notice(self, message_id, timeout=20):
        def find():
            return next(
                (n for n in self.notices() if n["message_id"] == message_id), None
            )

        return wait_for(find, self.proc, timeout, f"notice for message {message_id}")


class LogTail:
    """Follows a Client log on a thread and stamps each notice when first seen."""

    def __init__(self, path):
        self.path = Path(path)
        self.seen = {}
        self._offset = 0
        self._partial = b""
        self._stop = threading.Event()
        self._thread = threading.Thread(target=self._run, daemon=True)

    def start(self):
        self._thread.start()
        return self

    def stop(self):
        self._stop.set()
        self._thread.join(timeout=2)

    def _run(self):
        while not self._stop.is_set():
            self.poll()
            time.sleep(0.0002)

    def poll(self):
        with self.path.open("rb") as handle:
            handle.seek(self._offset)
            chunk = handle.read()
        if not chunk:
            return
        stamp = time.perf_counter()
        self._offset += len(chunk)
        *lines, self._partial = (self._partial + chunk).split(b"\n")
        for line in lines:
            with suppress(ValueError):
                value = json.loads(line)
                if isinstance(value, dict) and "message_id" in value:
                    self.seen.setdefault(value["message_id"], stamp)

    async def wait(self, message_id, timeout=20):
        deadline = time.monotonic() + allow(timeout)
        while message_id not in self.seen:
            if time.monotonic() > deadline:
                raise WaitTimeout(f"no notice for message {message_id}")
            await asyncio.sleep(0.0005)
        return self.seen[message_id]


def deploy(
    ws, names=("alice", "bob"), *, bin_dir=None, tls=None, start=True, **options
):
    """Start a Server and one Client daemon per developer, like the quickstart."""
    server = Server(ws, {}, tls=tls, bin_dir=bin_dir)
    devs = [Developer(ws, n, server, bin_dir=bin_dir, **options) for n in names]
    server.keys = {dev.name: dev.enrollment_key for dev in devs}
    if start:
        server.start()
        for dev in devs:
            dev.start()
    return server, devs


async def tool(agent, operation, error=None, **arguments):
    """Call ``teamup_<operation>``; with ``error`` assert the failure code."""
    response = await agent.call_tool(f"teamup_{operation}", arguments)
    if error:
        assert response.isError, response.content
        assert error in response.content[0].text, response.content[0].text
        return None
    assert not response.isError, response.content
    return response.structuredContent


async def agent_tool_names(agent):
    return {item.name for item in (await agent.list_tools()).tools}
