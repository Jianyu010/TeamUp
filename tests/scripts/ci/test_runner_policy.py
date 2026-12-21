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
    assert all(
        target in ("runs-on: ubuntu-24.04", "runs-on: windows-2025")
        for _, target in targets
    )


def test_queue_routes_custom_run_names_by_workflow_path():
    workflow = Path(__file__).resolve().parents[3] / ".github/workflows/gate-queue.yml"
    text = workflow.read_text()
    for name in ("fork-review", "main-health", "merge"):
        job = text.split(f"\n  {name}:\n")[1].split("    runs-on:")[0]
        assert "github.event.workflow_run.path == '.github/workflows/pr.yml'" in job
        assert "github.event.workflow_run.name == 'CI'" not in job
