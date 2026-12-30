"""Stand-in model endpoint for issue 978: records requests, answers with fixed text.

Speaks just enough of the Anthropic Messages API and the OpenAI Responses API for
Claude Code and Codex. No account and no real model is involved. Each request body is
appended to LOG as one JSON line. A user text holding `MOCKTOOL{json}` makes the mock
answer once with that tool call, so that the app's own permission handling can be seen.

Usage: python3 -I mock_model.py PORT LOG
"""
import json
import sys
import uuid
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

PORT, LOG = int(sys.argv[1]), sys.argv[2]


def last_tool_request(items):
    """Return the wanted tool call if the input since the last answer asks for one."""
    for item in reversed(items or []):
        if item.get("role") == "assistant" or item.get("type") in ("function_call",
                                                                   "function_call_output"):
            return None
        content = item.get("content")
        texts = [content] if isinstance(content, str) else [
            part.get("text", "") if part.get("type") != "tool_result" else None
            for part in content or []]
        if None in texts:
            return None
        for text in texts:
            if "MOCKTOOL" in text:
                return json.loads(text.split("MOCKTOOL", 1)[1].split("ENDTOOL", 1)[0])
    return None


class Handler(BaseHTTPRequestHandler):
    protocol_version = "HTTP/1.1"

    def log_message(self, *args):
        pass

    def reply(self, body, kind="application/json", status=200):
        data = body.encode()
        self.send_response(status)
        self.send_header("content-type", kind)
        self.send_header("content-length", str(len(data)))
        self.end_headers()
        self.wfile.write(data)

    def do_GET(self):
        self.reply(json.dumps({"data": [], "models": []}))

    do_HEAD = do_GET

    def do_POST(self):
        raw = self.rfile.read(int(self.headers.get("content-length") or 0))
        try:
            body = json.loads(raw)
        except ValueError:
            return self.reply("{}")
        path = self.path.split("?")[0]
        if path.endswith("count_tokens"):
            return self.reply('{"input_tokens": 10}')
        if not path.endswith(("/messages", "/responses")):
            return self.reply("{}")
        with open(LOG, "a") as log:
            log.write(json.dumps({"path": path, "body": body}) + "\n")
        anthropic = path.endswith("/messages")
        tool = last_tool_request(body.get("messages" if anthropic else "input"))
        events = self.anthropic(body, tool) if anthropic else self.openai(tool)
        self.reply("".join(f"event: {e['type']}\ndata: {json.dumps(e)}\n\n" for e in events),
                   "text/event-stream")

    def anthropic(self, body, tool):
        if tool:
            block = {"type": "tool_use", "id": "toolu_" + uuid.uuid4().hex[:20],
                     "name": tool["name"], "input": {}}
            delta = {"type": "input_json_delta", "partial_json": json.dumps(tool["input"])}
        else:
            block = {"type": "text", "text": ""}
            delta = {"type": "text_delta", "text": "MOCK-OK"}
        return [
            {"type": "message_start", "message": {
                "id": "msg_" + uuid.uuid4().hex[:20], "type": "message", "role": "assistant",
                "model": body.get("model"), "content": [], "stop_reason": None,
                "stop_sequence": None, "usage": {"input_tokens": 10, "output_tokens": 1}}},
            {"type": "content_block_start", "index": 0, "content_block": block},
            {"type": "content_block_delta", "index": 0, "delta": delta},
            {"type": "content_block_stop", "index": 0},
            {"type": "message_delta", "usage": {"output_tokens": 5}, "delta": {
                "stop_reason": "tool_use" if tool else "end_turn", "stop_sequence": None}},
            {"type": "message_stop"}]

    def openai(self, tool):
        rid = "resp_" + uuid.uuid4().hex[:20]
        if tool:
            item = {"type": "function_call", "id": "fc_" + uuid.uuid4().hex[:8],
                    "call_id": "call_" + uuid.uuid4().hex[:8], "name": tool["name"],
                    "arguments": json.dumps(tool["input"])}
        else:
            item = {"type": "message", "id": "m_" + uuid.uuid4().hex[:8], "role": "assistant",
                    "content": [{"type": "output_text", "text": "MOCK-OK"}]}
        usage = {"input_tokens": 10, "output_tokens": 5, "total_tokens": 15}
        return [{"type": "response.created", "response": {"id": rid}},
                {"type": "response.output_item.done", "output_index": 0, "item": item},
                {"type": "response.completed", "response": {"id": rid, "usage": usage}}]


ThreadingHTTPServer(("127.0.0.1", PORT), Handler).serve_forever()
