import asyncio
import sys

from teamup_client._provider_process import run_json_command


def test_process_preserves_stdin_and_picks_error_stream():
    assert asyncio.run(
        run_json_command(
            sys.executable,
            ["-c", "import sys; sys.stdout.write(sys.stdin.read())"],
            b"hello",
        )
    ) == (0, b"hello")
    assert asyncio.run(
        run_json_command(
            sys.executable,
            ["-c", "import sys; sys.stderr.write('denied'); sys.exit(2)"],
            None,
        )
    ) == (2, b"denied")


def test_project_binding_is_scoped_to_room_and_workspace(tmp_path, monkeypatch):
    import json
    from pathlib import Path

    import pytest
    from teamup_client._provider_process import approved_project

    monkeypatch.setattr(Path, "home", lambda: tmp_path)
    root = tmp_path / ".teamup" / "cli"
    root.mkdir(mode=0o700, parents=True)
    project = tmp_path.resolve() / "authorized"
    (project / ".slack").mkdir(parents=True)
    (project / ".slack/hooks.json").write_text("{}")
    link = root / "slack-A123456.json"
    link.write_text(
        json.dumps({"workspace": "T1", "room": "C1", "directory": str(project)})
    )
    link.chmod(0o600)
    assert approved_project("A123456", "T1", "C1") == project
    for args in (
        ("A123456", "T1", "C2"),
        ("A123456", "T2", "C1"),
        ("../A123456", "T1", "C1"),
    ):
        with pytest.raises(ValueError):
            approved_project(*args)
