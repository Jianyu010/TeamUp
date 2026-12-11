"""Ensure public workflows cannot target hp-laptop's model runners."""

from pathlib import Path


def test_public_workflows_use_standard_hosted_runners():
    workflows = Path(__file__).resolve().parents[3] / ".github" / "workflows"
    targets = [
        (workflow.name, line.split("#", 1)[0].strip())
        for workflow in workflows.glob("*.yml")
        for line in workflow.read_text().splitlines()
        if line.lstrip().startswith("runs-on:")
    ]
    assert targets
    assert all(target == "runs-on: ubuntu-24.04" for _, target in targets)
