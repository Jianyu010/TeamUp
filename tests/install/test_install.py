"""3 · Install: each package builds to a wheel and works from a fresh venv.

Only public surfaces are used: the console scripts and what the venv's own
interpreter imports.
"""

import asyncio
import os
import shutil
import subprocess
import tempfile
from pathlib import Path

import pytest
from _stack import (
    CLIENT_PACKAGE,
    CORE_PACKAGE,
    ROOT,
    agent_tool_names,
    build_wheels,
    clean_env,
    create_venv,
    run_process,
    uv,
)
from mcp import ClientSession, StdioServerParameters
from mcp.client.stdio import stdio_client

from tests._env import PROCESS_START_TIMEOUT


def _venv_bin(venv: Path) -> Path:
    return venv / ("Scripts" if os.name == "nt" else "bin")


def _python_exe(venv: Path) -> Path:
    return _venv_bin(venv) / ("python.exe" if os.name == "nt" else "python")


def _script(bin_dir: Path, name: str) -> Path:
    return bin_dir / (f"{name}.exe" if os.name == "nt" else name)


def _pip_install(venv: Path, requirements) -> None:
    installed = run_process(
        [uv(), "pip", "install", "--python", str(_python_exe(venv)), *map(str, requirements)],
        capture_output=True,
        text=True,
        env=clean_env(real_home=True),
        timeout=600,
        cwd=ROOT,
    )
    assert installed.returncode == 0, installed.stderr[-1500:]


@pytest.fixture(scope="module")
def wheels():
    root = Path(tempfile.mkdtemp(prefix="tu-whl-"))
    try:
        yield build_wheels(root)
    finally:
        shutil.rmtree(root, ignore_errors=True)


@pytest.fixture(scope="module")
def venvs(wheels):
    root = Path(tempfile.mkdtemp(prefix="tu-inst-"))
    try:
        out = {}
        for name, packages in {
            "server": ["server"],
            "client": [CLIENT_PACKAGE],
            "mcp": ["plugin/mcp", CLIENT_PACKAGE],
        }.items():
            create_venv(root / name)
            _pip_install(root / name, [wheels[CORE_PACKAGE], *(wheels[p] for p in packages)])
            out[name] = _venv_bin(root / name)
        yield out
    finally:
        shutil.rmtree(root, ignore_errors=True)


def run(bin_dir, script, *args):
    return run_process(
        [str(_script(bin_dir, script)), *args],
        capture_output=True,
        text=True,
        env=clean_env(),
        cwd="/",
        timeout=60,
        stdin=subprocess.DEVNULL,
    )


def imported_from(bin_dir, module):
    out = subprocess.run(
        [str(_python_exe(bin_dir.parent)), "-c", f"import {module}; print({module}.__file__)"],
        capture_output=True,
        text=True,
        env=clean_env(),
        cwd="/",
        timeout=60,
        check=True,
    )
    return Path(out.stdout.strip())


def test_wheels_are_built(wheels):
    assert {p.suffix for p in wheels.values()} == {".whl"}
    assert {p.name.split("-")[0] for p in wheels.values()} == {
        "teamup_core",
        "teamup_server",
        "teamup_client",
        "teamup_mcp",
    }


@pytest.mark.parametrize(
    ("project", "package_path"), [("client", CLIENT_PACKAGE), ("server", "server"), ("core", CORE_PACKAGE)]
)
def test_stamped_source_build_preserves_version_in_sdist_and_wheel(
    tmp_path, project, package_path
):
    source = tmp_path / "source"
    package = source / package_path
    shutil.copytree(ROOT / package_path / "src", package / "src")
    shutil.copyfile(ROOT / package_path / "pyproject.toml", package / "pyproject.toml")
    shutil.copytree(ROOT / "scripts", source / "scripts")
    (source / "TEAMUP-VERSION").write_text("0.3.5.dev4\n", encoding="utf-8")
    env = clean_env() | {"TEAMUP_VERSION": "0.4.0"}
    dist = tmp_path / "dist"
    archives = [uv(), "build", "--out-dir", str(dist)]
    sdist = dist / f"teamup_{project}-0.3.5.dev4.tar.gz"
    wheel = dist / f"teamup_{project}-0.3.5.dev4-py3-none-any.whl"
    for source_path, kind, artifact in (
        (package, "--sdist", sdist),
        (sdist, "--wheel", wheel),
    ):
        result = run_process(
            [*archives, kind, str(source_path)],
            capture_output=True,
            text=True,
            env=env,
            cwd=tmp_path,
            timeout=120,
        )
        assert result.returncode == 0, result.stderr
        assert artifact.is_file(), result.stderr


@pytest.mark.parametrize(
    ("venv", "module"),
    [("server", "teamup_server"), ("client", "teamup_client"), ("mcp", "teamup_mcp"),
     ("server", "teamup_core"), ("client", "teamup_core"), ("mcp", "teamup_core")],
)
def test_imports_resolve_from_the_venv(venvs, venv, module):
    where = imported_from(venvs[venv], module)
    assert venvs[venv].parent in where.parents
    assert ROOT not in where.parents


def test_server_script(venvs):
    help_ = run(venvs["server"], "teamup-server", "--help")
    assert help_.returncode == 0 and "--db" in help_.stdout
    bare = run(venvs["server"], "teamup-server")
    assert bare.returncode == 2 and "Traceback" not in bare.stderr


def test_client_script(venvs):
    help_ = run(venvs["client"], "teamup-client", "--help")
    assert help_.returncode == 0 and "serve" in help_.stdout
    binding = run(venvs["client"], "teamup-client", "init-binding")
    assert binding.returncode == 0 and "binding_key" in binding.stdout


@pytest.mark.parametrize("extra_args", [(), ("--zcode",)], ids=["default", "zcode"])
def test_mcp_script(venvs, extra_args):
    bare = run(venvs["mcp"], "teamup-mcp", *extra_args)
    assert bare.returncode != 0 and "TEAMUP_SOCKET" in bare.stderr

    async def tools():
        params = StdioServerParameters(
            command=str(_script(venvs["mcp"], "teamup-mcp")),
            args=list(extra_args),
            env=clean_env()
            | {"TEAMUP_SOCKET": "/tmp/tu-no-such.sock", "TEAMUP_BINDING_KEY": "x" * 43},
        )
        async with (
            stdio_client(params) as (reader, writer),
            ClientSession(reader, writer) as session,
        ):
            await session.initialize()
            return await agent_tool_names(session)

    names = asyncio.run(asyncio.wait_for(tools(), 60))
    assert {"teamup_register", "teamup_send_message", "teamup_get_board"} <= names


def test_mcp_source_command_finds_core_without_editable_install(tmp_path):
    import sys

    from _stack import command

    _, env = command("mcp")
    # With site-packages disabled an editable install cannot mask a missing path.
    result = subprocess.run(
        [
            sys.executable, "-S", "-c",
            "from importlib.util import find_spec; print(find_spec('teamup_core').origin)",
        ],
        env=clean_env() | env,
        cwd=tmp_path,
        text=True,
        capture_output=True,
        check=True,
        timeout=PROCESS_START_TIMEOUT,
    )
    assert Path(result.stdout.strip()) == ROOT / CORE_PACKAGE / "src/teamup_core/__init__.py"
