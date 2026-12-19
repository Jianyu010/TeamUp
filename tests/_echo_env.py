"""Print or save this process's environment as JSON, for the isolation guard."""

import json
import os
import sys
import time

payload = json.dumps({name: value for name, value in os.environ.items()})
if len(sys.argv) > 1:
    with open(sys.argv[1], "w", encoding="utf-8") as handle:
        handle.write(payload)
    # Stay alive so an MCP stdio client can read the file before it stops us.
    time.sleep(30)
else:
    print(payload)
