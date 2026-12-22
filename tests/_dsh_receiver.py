"""Disposable DSH Desktop receiver for tests that exercise the Client driver."""

import asyncio
import json
import os
import secrets
import threading
from contextlib import nullcontext
from http.server import BaseHTTPRequestHandler, HTTPServer


class DshSession:
    """One session behind a shared DSH Desktop endpoint."""

    kind = "dsh"

    def __init__(self, name):
        self.session_id = f"dsh-{name}-{secrets.token_hex(4)}"
        self.received = []

    def running(self):
        # The receiver outlives individual MCP connections.
        return nullcontext(self)

    def env(self):
        return {"TEAMUP_DSH_SESSION": self.session_id}

    def content(self, text):
        # The receiver checks the bearer and destination before delivery.
        return text


class DshReceiver:
    """Deliver authenticated prompts to the owning event loop, by session."""

    def __init__(self, path, sessions):
        self.path = path
        self.sessions = sessions
        self.server = None
        self.attempts = 0

    def start(self):
        loop = asyncio.get_running_loop()
        token = secrets.token_urlsafe(32)
        sessions = self.sessions
        receiver = self

        class Handler(BaseHTTPRequestHandler):
            timeout = 5

            def log_message(self, *args):
                pass

            def do_POST(self):
                receiver.attempts += 1
                size = int(self.headers.get("Content-Length", "0"))
                if not 0 < size <= 1_000_000:
                    self.send_error(400)
                    return
                raw = self.rfile.read(size)
                if self.path != "/wake":
                    self.send_error(404)
                    return
                if self.headers.get("Authorization") != "Bearer " + token:
                    self.send_error(401)
                    return
                body = json.loads(raw)
                session = body.get("sessionId")
                if session not in sessions or not isinstance(body.get("text"), str):
                    self.send_error(403)
                    return
                loop.call_soon_threadsafe(sessions[session], body["text"])
                self.send_response(200)
                self.end_headers()
                self.wfile.write(json.dumps({"ok": True, "sessionId": session}).encode())

        server = HTTPServer(("127.0.0.1", 0), Handler)
        try:
            state = {
                "version": 1,
                "lifecycleStatus": "running",
                "url": f"http://127.0.0.1:{server.server_port}/wake",
                "port": server.server_port,
                "pid": os.getpid(),
                "token": token,
            }
            self.path.write_text(json.dumps(state), encoding="utf-8")
            self.thread = threading.Thread(target=server.serve_forever, args=(0.05,))
            self.thread.start()
        except BaseException:
            server.server_close()
            self.path.unlink(missing_ok=True)
            raise
        self.server = server

    def stop(self):
        if self.server is None:
            return
        self.server.shutdown()
        self.server.server_close()
        self.thread.join()
        self.server = None
        self.path.unlink(missing_ok=True)
