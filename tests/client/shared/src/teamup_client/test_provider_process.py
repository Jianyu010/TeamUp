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
