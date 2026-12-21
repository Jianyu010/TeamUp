import shutil
import subprocess
from pathlib import Path

import pytest

TEST = Path(__file__).resolve().parents[2] / "dashboards/site/assets/app.test.cjs"


@pytest.mark.skipif(shutil.which("node") is None, reason="node is not installed")
def test_dashboard_keeps_both_platforms():
    done = subprocess.run(
        ["node", "--test", str(TEST)], check=False, capture_output=True, text=True
    )
    assert done.returncode == 0, done.stdout + done.stderr
