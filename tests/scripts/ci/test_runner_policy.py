"""Ensure hosted jobs cannot drift back onto the model runners."""

import re
from pathlib import Path

WORKFLOWS = Path(".github/workflows")


def test_only_model_jobs_use_self_hosted_runners():
    self_hosted = set()
    for workflow in WORKFLOWS.glob("*.yml"):
        job = ""
        for line in workflow.read_text().splitlines():
            match = re.fullmatch(r"  ([\w-]+):", line)
            if match:
                job = match[1]
            if line.startswith("    runs-on:") and "self-hosted" in line:
                self_hosted.add((workflow.name, job))
    assert self_hosted == {
        ("issues.yml", "issue"),
        ("opencode-review.yml", "review"),
        ("weekly.yml", "suites"),
    }
