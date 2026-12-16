"""D4 shell entrypoint checks: no dependency downloads or actual models."""
import os
from pathlib import Path
import shutil
import subprocess

SCRIPT = Path(__file__).resolve().parents[2] / "scripts/mac-d4.sh"


def _fixture(tmp_path, machine="arm64", system="Darwin"):
    root = tmp_path / "checkout"
    (root / "scripts").mkdir(parents=True)
    (root / "ui").mkdir()
    shutil.copyfile(SCRIPT, root / "scripts/mac-d4.sh")
    tools = tmp_path / "bin"
    tools.mkdir()
    uname = tools / "uname"
    uname.write_text(f'#!/bin/sh\ncase "$1" in -s) echo {system};; -m) echo {machine};; *) exit 2;; esac\n')
    uname.chmod(0o700)
    env = {**os.environ, "PATH": str(tools) + os.pathsep + os.environ["PATH"]}
    for key in ("PYTHONPATH", "PYTHONHOME"):
        env.pop(key, None)
    return root, env


def _call(root, env, *args):
    return subprocess.run(["bash", str(root / "scripts/mac-d4.sh"), *args],
                          cwd=root.parent, env=env, capture_output=True,
                          text=True, timeout=10)


def test_shell_syntax():
    subprocess.run(["bash", "-n", str(SCRIPT)], check=True)


def test_non_native_architecture_stops_before_writes(tmp_path):
    root, env = _fixture(tmp_path, machine="x86_64")
    result = _call(root, env, "--prepare")
    assert result.returncode == 1
    assert "native Apple Silicon" in result.stdout
    assert not (root / ".venv").exists()


def test_non_mac_stops_before_writes(tmp_path):
    root, env = _fixture(tmp_path, system="Linux")
    assert _call(root, env, "--prepare").returncode == 1
    assert not (root / ".venv").exists()


def test_existing_environment_is_preserved(tmp_path):
    root, env = _fixture(tmp_path)
    marker = root / ".venv" / "keep"
    marker.parent.mkdir()
    marker.write_text("unchanged")
    result = _call(root, env, "--prepare")
    assert result.returncode == 1
    assert "nothing is deleted" in result.stdout
    assert marker.read_text() == "unchanged"


def test_invalid_mode_and_extra_arguments(tmp_path):
    root, env = _fixture(tmp_path)
    assert _call(root, env, "--unknown").returncode == 2
    assert _call(root, env, "--check", "--run").returncode == 2


def test_ambient_python_override_is_rejected(tmp_path):
    root, env = _fixture(tmp_path)
    env["PYTHONPATH"] = ""
    result = _call(root, env, "--prepare")
    assert result.returncode == 1
    assert "ambient Python" in result.stdout
    assert not (root / ".venv").exists()


def test_check_without_environment_does_not_install(tmp_path):
    root, env = _fixture(tmp_path)
    result = _call(root, env, "--check")
    assert result.returncode == 1
    assert "environment missing" in result.stdout
    assert not (root / ".venv").exists()


def test_check_and_run_dispatch(tmp_path):
    root, env = _fixture(tmp_path)
    python = root / ".venv/bin/python"
    python.parent.mkdir(parents=True)
    python.write_text('#!/bin/sh\nprintf "%s\\n" "$@"\nprintf "offline=%s/%s\\n" "${HF_HUB_OFFLINE:-}" "${TRANSFORMERS_OFFLINE:-}"\n')
    python.chmod(0o700)
    check = _call(root, env, "--check")
    assert check.returncode == 0
    assert check.stdout.splitlines()[0] == "tests/ui/mac_model_preflight.py"
    assert "--run" not in check.stdout.splitlines()
    run = _call(root, env, "--run")
    assert run.returncode == 0
    assert "--run" in run.stdout.splitlines()
    assert "offline=1/1" in run.stdout
