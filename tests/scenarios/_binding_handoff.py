"""Account-backed installation fixtures that exercise the published MCP and CLI."""

import asyncio
import json
import socket
import sys
from contextlib import asynccontextmanager
from pathlib import Path

from mcp import ClientSession, StdioServerParameters
from mcp.client.stdio import stdio_client

from tests.scenarios._stack import (
    Developer,
    _endpoint_stamp,
    allow,
    clean_env,
    command,
    new_secret,
    run_process,
    wait_for,
)


class Installation(Developer):
    def __init__(self, ws, name, server, account_token, *, codex_mode=None):
        super().__init__(
            ws,
            name,
            server,
            bindings=0,
            bin_dir=server.bin_dir,
            notify=False,
            credentials=False,
        )
        self.install_key = new_secret()
        config = json.loads(self.config_path.read_text())
        config["account_token"] = account_token
        config["installs"] = [
            {
                "harness_instance_id": name,
                "binding_key": self.install_key,
                "auto_approve": True,
            }
        ]
        if codex_mode:
            config["codex_command"] = [
                sys.executable,
                str(Path(__file__).with_name("_binding_codex.py")),
                str(self.directory),
                codex_mode,
            ]
            config["codex_queue_tracking"] = True
        self.config_path.write_text(json.dumps(config))

    def start(self):
        if sys.platform == "win32":
            # An installation has no static binding to probe. Ask the owner CLI
            # for a live IPC response without fabricating a harness session.
            argv, env = command("client", self.bin_dir)
            args = ["--config", str(self.config_path)]
            previous = _endpoint_stamp(self.socket_path)
            self.proc = self.ws.spawn(
                f"client-{self.name}", [*argv, "serve", *args], env
            )

            def ready():
                stamp = _endpoint_stamp(self.socket_path)
                if stamp is None or stamp == previous:
                    return False
                result = run_process(
                    [*argv, "sessions", *args],
                    env=clean_env() | env,
                    capture_output=True,
                    timeout=allow(15),
                )
                return result.returncode == 0 and stamp == _endpoint_stamp(self.socket_path)

            wait_for(ready, self.proc, what="a listening Client daemon")
            return self

        super().start()

        def accepting():
            # A killed daemon leaves its Unix socket on disk until its successor
            # acquires the lock and replaces it.
            with socket.socket(socket.AF_UNIX) as probe:
                try:
                    probe.connect(str(self.socket_path))
                except (FileNotFoundError, ConnectionRefusedError):
                    return False
            return True

        wait_for(accepting, self.proc, what="a listening Client daemon")
        return self

    def power_off(self):
        self.proc.child.kill()
        self.proc.child.wait(timeout=allow(5))
        self.stop()

    @asynccontextmanager
    async def session(self, *, thread=None, claude=None):
        argv, env = command("mcp", self.bin_dir)
        launch = StdioServerParameters(
            command=argv[0],
            args=argv[1:],
            env=clean_env()
            | env
            | {
                "TEAMUP_SOCKET": str(self.socket_path),
                "TEAMUP_BINDING_KEY": self.install_key,
            }
            | (claude.env() if claude else {}),
        )
        async with (
            stdio_client(launch) as (reader, writer),
            ClientSession(reader, writer) as session,
        ):
            await session.initialize()

            async def call(operation, *, error=None, **params):
                response = await session.call_tool(
                    f"teamup_{operation}",
                    params,
                    meta={"threadId": thread} if thread else None,
                )
                if error:
                    assert response.isError, (operation, response.content)
                    message = response.content[0].text
                    assert message.startswith(f"{error}:"), message
                    return message
                assert not response.isError, (operation, response.content)
                return response.structuredContent

            yield call

    async def owner(self, group, *args, stdin=None):
        argv, env = command("client", self.bin_dir)
        result = await asyncio.to_thread(
            run_process,
            [*argv, group, "--config", str(self.config_path), *args],
            env=clean_env() | env,
            capture_output=True,
            text=True,
            timeout=15,
            input=stdin,
        )
        assert result.returncode == 0, result.stderr
        return result.stdout

    async def hook(self, thread, name):
        await self.owner(
            "codex-hook",
            "--install",
            self.name,
            "--workspace",
            str(self.directory),
            stdin=json.dumps(
                {
                    "hook_event_name": name,
                    "session_id": thread,
                    "cwd": str(self.directory),
                }
            ),
        )

    def codex_log(self):
        path = self.directory / "harness.jsonl"
        if not path.exists():
            return []
        # A reader can race the child writing its last line.
        return [json.loads(line) for line in path.read_text().split("\n")[:-1]]
