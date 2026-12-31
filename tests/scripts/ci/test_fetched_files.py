"""Jobs that run our scripts without a checkout (#1020).

These jobs fetch a list of files into an empty folder and start Python there. A script that imports a
file which isn't on the list stops at once, and no other test notices: they all run in a full checkout.
The lists and the modules are read from the workflows, so the test follows when either one changes.
"""

import re
import shutil
import subprocess
import sys
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[3]
KNOWN = {
    "claims.yml": {"claim"},
    "gate-queue.yml": {"revoke", "auto", "pr-labels", "merge", "main-health", "fork-review"},
    "gate-tick.yml": {"tick"},
    "gate.yml": {"guard", "admission"},
    "issues.yml": {"issue", "sync"},
}
RUNS = re.compile(r"\bpython3? (?:-\S+ )*-m (scripts\.\S+)")
# A checkout or an archive of the repository brings every script, also a new one.
WHOLE_FOLDER = re.compile(r"uses: actions/checkout@|/tarball/\$")
LOOP = re.compile(r"^ *for (\w+) in (.+?); do\n(.*?)^ *done$", re.MULTILINE | re.DOTALL)
# Runs in the folder. It imports what the job runs and reads the policy and the label list where that
# script does. Then it imports everything of ours that a fetched script names, because an import inside a
# function would only fail in the middle of the job.
IMPORTS = """
import ast, importlib, pathlib, sys
for name in sys.argv[1:]:
    module = importlib.import_module(name)
    for reads_a_file in {"load_policy", "read_manifest"} & set(vars(module)):
        getattr(module, reads_a_file)()
for path in sorted(pathlib.Path("scripts").rglob("*.py")):
    for node in ast.walk(ast.parse(path.read_text(encoding="utf-8"))):
        if isinstance(node, (ast.Import, ast.ImportFrom)) and "scripts" in ast.unparse(node):
            exec(ast.unparse(node), {})
folder = pathlib.Path.cwd().resolve()
for name, module in list(sys.modules.items()):
    if name.startswith("scripts.") and getattr(module, "__file__", None):
        assert folder in pathlib.Path(module.__file__).resolve().parents, f"{name} is from {module.__file__}"
"""


def jobs(workflow):
    """The text of each job, by its name."""
    text = workflow.read_text(encoding="utf-8").partition("\njobs:\n")[2]
    parts = re.split(r"^  ([\w-]+):.*\n", text, flags=re.MULTILINE)
    return dict(zip(parts[1::2], parts[2::2], strict=True))


def fetched(workflow, job):
    """The files that this job fetches. It fails when the job no longer says so in a way we can read."""
    loops = [loop for loop in LOOP.findall(job) if "/contents/$" in loop[2]]
    assert len(loops) == 1, f"{workflow.name}: expected one list of fetched files, found {len(loops)}"
    (variable, items, body), = loops
    if named := re.fullmatch(r"\$(\w+)", items):
        items, = re.findall(rf"^ +{named[1]}: (.+)$", workflow.read_text(encoding="utf-8"), re.MULTILINE)
    asked, = re.findall(r"/contents/\$(\w+)\?", body)
    pattern = f"${variable}"
    if asked != variable:
        pattern, = re.findall(rf'^ *{asked}="(.+)"$', body, re.MULTILINE)
    assert f"${variable}" in pattern, f"{workflow.name}: every round fetches {pattern}"
    files = [pattern.replace(f"${variable}", item) for item in items.split()]
    assert files and not [name for name in files if "$" in name], f"{workflow.name}: cannot read {files}"
    return files


WITHOUT_CHECKOUT = [
    pytest.param(workflow, job, id=f"{workflow.name} {name}")
    for workflow in sorted((ROOT / ".github" / "workflows").glob("*.yml"))
    for name, job in jobs(workflow).items()
    if "/contents/$" in job or (RUNS.search(job) and not WHOLE_FOLDER.search(job))
]


def test_every_known_job_without_a_checkout_is_covered():
    found = {}
    for case in WITHOUT_CHECKOUT:
        workflow, name = case.id.split()
        found.setdefault(workflow, set()).add(name)
    assert found == KNOWN, "a job came or went: check that this file still reads its list, then change KNOWN"


@pytest.mark.parametrize("workflow, job", WITHOUT_CHECKOUT)
def test_a_job_can_import_its_scripts_from_the_files_it_fetches(workflow, job, tmp_path):
    modules = sorted(set(RUNS.findall(job)))
    assert modules, "the job fetches scripts and runs none that we can read"
    for name in fetched(workflow, job):
        (tmp_path / name).parent.mkdir(parents=True, exist_ok=True)
        shutil.copyfile(ROOT / name, tmp_path / name)
    # -E and -s as in the workflows, and -S because the runner has none of our packages.
    done = subprocess.run([sys.executable, "-E", "-s", "-S", "-c", IMPORTS, *modules], cwd=tmp_path,
                          capture_output=True, text=True, timeout=60, check=False)
    assert done.returncode == 0, done.stderr
