"""Source search paths for launching TeamUp without an editable install."""

import os
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
CLIENT_SOURCES = ("client/shared/src", "client/shared/harnesses")
CLIENT_PYTHONPATH = os.pathsep.join(str(ROOT / source) for source in CLIENT_SOURCES)
