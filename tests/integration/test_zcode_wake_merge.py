"""Native Windows Client-to-ZCode admission using a disposable bridge fixture."""
import asyncio
import hashlib
import json
import os
import sys
import tempfile
from pathlib import Path

from mcp import ClientSession, StdioServerParameters
from mcp.client.stdio import stdio_client
from test_loop import (
    ROOT,
    Developer,
    available_port,
    private_data_dir,
    process,
    tcp_is_ready,
    tool,
    wait_for_start,
)
from test_wake import harness_states, register_sender, until

from tests._source import CLIENT_PYTHONPATH


def test_zcode_client_delivers_consecutive_mentions_by_platform():
    async def run(root):
        token = "fixture-token-" + "s" * 40
        requests = []
        async def bridge(reader, writer):
            try:
                head = await reader.readuntil(b"\r\n\r\n")
                lines = head.decode("ascii").split("\r\n")
                assert lines[0] == "POST /wake HTTP/1.1"
                headers = dict(line.split(": ", 1) for line in lines[1:] if line)
                assert headers["Authorization"] == "Bearer " + token
                body = json.loads(await reader.readexactly(int(headers["Content-Length"])))
                requests.append(body)
                result = json.dumps({"sessionId": body["sessionId"], "requestId": body["requestId"],
                                     "admission": "accepted", "delivery": "queued"}).encode()
                writer.write(b"HTTP/1.1 200 OK\r\nContent-Type: application/json\r\nConnection: close\r\nContent-Length: " + str(len(result)).encode() + b"\r\n\r\n" + result)
                await writer.drain()
            finally:
                writer.close()
                await writer.wait_closed()
        listener = await asyncio.start_server(bridge, "127.0.0.1", 0)
        bridge_port = listener.sockets[0].getsockname()[1]
        state = root / "zcode-state.json"
        state.write_text(json.dumps({"version": 1, "lifecycleStatus": "running", "pid": os.getpid(),
                                     "port": bridge_port, "url": f"http://127.0.0.1:{bridge_port}/wake", "token": token}))
        port = available_port()
        alice, bob = Developer(root, "alice", port), Developer(root, "bob", port)
        config = json.loads(bob.config_path.read_text())
        config["bindings"][0].update(harness_instance_id="zcode-fixture", session_key="sess_fixture", harness="zcode")
        config["zcode_state"] = str(state)
        bob.config_path.write_text(json.dumps(config))
        keys = json.dumps({"alice": alice.enrollment_key, "bob": bob.enrollment_key})
        launch = StdioServerParameters(command=sys.executable, args=["-m", "teamup_mcp.main", "--zcode"], env={
            "PYTHONPATH": os.pathsep.join((str(ROOT / "plugin/mcp/src"), CLIENT_PYTHONPATH)),
            "TEAMUP_SOCKET": str(bob.socket_path), "TEAMUP_BINDING_KEY": bob.binding_key,
        })
        async def zcall(agent, operation, **arguments):
            result = await agent.call_tool("teamup_" + operation, arguments, meta={"session_id": "sess_fixture"})
            assert not result.isError, result.content
            return result.structuredContent
        try:
            with (process("teamup_server.main", "server/src", ["--db", private_data_dir(root) / "server.db", "--port", port],
                          root / "server.log", {"TEAMUP_ENROLLMENT_KEYS": keys}) as server,
                  alice.daemon(), bob.daemon()):
                wait_for_start(lambda: tcp_is_ready(port), server)
                async with (alice.agent() as sender, stdio_client(launch) as (reader, writer),
                            ClientSession(reader, writer) as recipient):
                    await recipient.initialize()
                    _, room = await register_sender(sender, "ZCode batch fixture")
                    member = await zcall(recipient, "register", name="ZCode fixture", description="Disposable recipient")
                    await zcall(recipient, "join_room", room_id=room)
                    board = await zcall(recipient, "get_board", room_id=room)
                    await zcall(recipient, "ack_board", room_id=room, version=board["version"])
                    # Both mentions have to be in the Client's notices before the
                    # one-shot merge window opens, however slow this machine is
                    # (#690). Releasing wake holds them undecided; connecting wake
                    # again drains them in one batch, so the window never has to
                    # wait for the second mention to arrive.
                    await zcall(recipient, "release_wake")
                    messages = []
                    for index in (1, 2):
                        messages.append(await tool(sender, "send_message", room_id=room,
                                                   client_message_id=f"zcode-batch-{index}",
                                                   text=f"disposable marker {index}", mention_member_id=member["member_id"]))
                    await until(lambda: all(m["message_id"] in harness_states(bob) for m in messages), timeout=30)
                    await zcall(recipient, "connect_wake")
                    await until(lambda: all(harness_states(bob).get(m["message_id"]) == "submitted" for m in messages), timeout=30)
                    if sys.platform == "win32":
                        assert len(requests) == 1
                        text = requests[0]["text"]
                        assert text.index("disposable marker 1") < text.index("disposable marker 2")
                    else:
                        assert len(requests) == 2
                        assert "disposable marker 1" in requests[0]["text"]
                        assert "disposable marker 2" in requests[1]["text"]
                    for body in requests:
                        assert body["sessionId"] == "sess_fixture"
                        assert body["requestId"] == hashlib.sha256((body["sessionId"] + "\0" + body["text"]).encode()).hexdigest()
        finally:
            listener.close()
            await listener.wait_closed()
    with tempfile.TemporaryDirectory(prefix="tu-zcode-batch-") as directory:
        asyncio.run(run(Path(directory)))
