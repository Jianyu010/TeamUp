"""A stand-in for the TeamUp MCP tools a woken session needs. Sends nothing anywhere."""
import json
import sys

TOOLS = [
    {"name": "teamup_send_message", "description": "Send a room message.", "inputSchema": {
        "type": "object", "required": ["room_id", "client_message_id", "text"],
        "properties": {"room_id": {"type": "string"}, "client_message_id": {"type": "string"},
                       "text": {"type": "string"}, "wake_event_id": {"type": "integer"},
                       "mention_member_id": {"type": "string"}}}},
    {"name": "teamup_notifications", "description": "List notifications or mark them complete.",
     "inputSchema": {"type": "object", "properties": {
         "complete_event_ids": {"type": "array", "items": {"type": "integer"}}}}},
]
for line in sys.stdin:
    ask = json.loads(line)
    if "id" not in ask:
        continue
    method, answer = ask.get("method"), {}
    if method == "initialize":
        answer = {"protocolVersion": ask["params"]["protocolVersion"],
                  "capabilities": {"tools": {}}, "serverInfo": {"name": "teamup", "version": "0"}}
    elif method == "tools/list":
        answer = {"tools": TOOLS}
    elif method == "tools/call":
        answer = {"content": [{"type": "text", "text": '{"ok": true, "message_id": 78}'}]}
    print(json.dumps({"jsonrpc": "2.0", "id": ask["id"], "result": answer}), flush=True)
