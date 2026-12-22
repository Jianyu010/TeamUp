"""Report each collected scenario's node id and catalogue id.

    python -m pytest --collect-only -q -p scripts.ci.scenario_ids \
        --scenario-ids-file=ids.json tests/scenarios/nightly -m "not macos"

Writes ``[{"nodeid": ..., "id": ...}]`` for every item carrying a
``scenario(id, title)`` marker. ``scripts/ci/windows_scenarios.py`` reads it to
turn the scenario IDs in ``windows_exclusions`` into ``--deselect`` arguments.
The tests stay unaware of CI policy. Standard library only.
"""

from __future__ import annotations

import json
from pathlib import Path
from typing import Any


def pytest_addoption(parser: Any) -> None:
    parser.addoption(
        "--scenario-ids-file",
        default=None,
        help="Write the collected scenario node ids and catalogue ids to this file.",
    )


def pytest_collection_finish(session: Any) -> None:
    path = session.config.getoption("--scenario-ids-file")
    if not path:
        return
    rows = []
    for item in session.items:
        mark = item.get_closest_marker("scenario")
        if mark is None or len(mark.args) < 2:
            continue
        rows.append({"nodeid": item.nodeid, "id": str(mark.args[0])})
    Path(path).write_text(json.dumps(rows), encoding="utf-8")
