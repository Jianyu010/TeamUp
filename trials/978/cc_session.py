"""Start one temporary Claude Code session in a throwaway profile and drive it.

`Session` starts `claude -p` with streaming input, an own CLAUDE_CONFIG_DIR and an own
working folder, learns its message socket from a SessionStart hook, and can write to that
socket exactly as TeamUp's claude_code.py does. Only a minimal environment is passed on.
"""
import json
import os
import shutil
import socket
import subprocess
import threading
import time
from pathlib import Path


class Session:
    def __init__(self, root, *, env=None, model="claude-haiku-5-5", mode="default",
                 claude_md=None, hook_context=None, extra=(), settings=None,
                 profile=None):
        self.root = Path(root)
        self.profile = Path(profile) if profile else self.root / "profile"
        self.work = self.root / "work"
        self.profile.mkdir(parents=True, exist_ok=True)
        self.work.mkdir(parents=True, exist_ok=True)
        where = self.root / "socket.txt"
        hooks = {"SessionStart": [{"hooks": [{"type": "command", "command":
            f'printf "%s\\n%s" "$CLAUDE_CODE_MESSAGING_SOCKET" "$CLAUDE_CODE_MESSAGING_TOKEN" > "{where}"'}]}]}
        if hook_context is not None:
            script = self.root / "hook.sh"
            out = {"hookSpecificOutput": {"hookEventName": "UserPromptSubmit",
                                          "additionalContext": hook_context}}
            (self.root / "hook.json").write_text(json.dumps(out))
            script.write_text(f'#!/bin/sh\ncat >> "{self.root}/hook-input.jsonl"\n'
                              f'echo >> "{self.root}/hook-input.jsonl"\ncat "{self.root}/hook.json"\n')
            script.chmod(0o700)
            hooks["UserPromptSubmit"] = [{"hooks": [{"type": "command", "command": f'"{script}"'}]}]
        (self.root / "settings.json").write_text(json.dumps({"hooks": hooks, **(settings or {})}))
        if claude_md is not None:
            (self.profile / "CLAUDE.md").write_text(claude_md)
        clean = {"HOME": str(self.root), "PATH": os.environ["PATH"], "LANG": "en_US.UTF-8",
                 "TMPDIR": os.environ.get("TMPDIR", "/tmp"),
                 "CLAUDE_CONFIG_DIR": str(self.profile),
                 "CLAUDE_CODE_DISABLE_NONESSENTIAL_TRAFFIC": "1", **(env or {})}
        self.events = []
        self.proc = subprocess.Popen(
            [shutil.which("claude"), "-p", "--input-format", "stream-json", "--output-format",
             "stream-json", "--verbose", "--strict-mcp-config", "--model", model,
             "--permission-mode", mode, "--permission-prompt-tool", "stdio",
             "--settings", str(self.root / "settings.json"), *extra],
            cwd=self.work, env=clean, stdin=subprocess.PIPE, stdout=subprocess.PIPE,
            stderr=open(self.root / "stderr.txt", "w"), text=True)
        threading.Thread(target=self._read, daemon=True).start()
        self.where = where

    def _read(self):
        for line in self.proc.stdout:
            try:
                self.events.append(json.loads(line))
            except ValueError:
                self.events.append({"type": "raw", "text": line})

    def type_as_sdk(self, text):
        """A message by the program that started the session."""
        self.proc.stdin.write(json.dumps(
            {"type": "user", "message": {"role": "user", "content": text}}) + "\n")
        self.proc.stdin.flush()

    def send_socket(self, text, *, auth=True):
        address, token = self.where.read_text().split("\n")
        with socket.socket(socket.AF_UNIX) as link:
            link.connect(address)
            for frame in (*([{"type": "auth", "token": token}] if auth else []),
                          {"type": "user", "message": {"role": "user", "content": text}}):
                link.sendall((json.dumps(frame) + "\n").encode())

    def results(self):
        return [e for e in self.events if e.get("type") == "result"]

    def prompts(self):
        return [e for e in self.events if e.get("type") == "control_request"]

    def wait(self, count, seconds=120):
        end = time.time() + seconds
        while time.time() < end and self.proc.poll() is None:
            if len(self.results()) >= count or self.prompts():
                return True
            time.sleep(0.2)
        return False

    def close(self):
        self.proc.terminate()
        self.proc.wait(10)
