"""Print this process's environment as JSON, for the isolation guard."""

import json
import os

print(json.dumps({name: value for name, value in os.environ.items()}))
