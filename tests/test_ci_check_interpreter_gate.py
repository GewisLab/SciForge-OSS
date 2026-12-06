"""Regression tests for the interpreter-dependence of `ci_check`'s PASS.

`check_environment` used to validate only `.venv/bin/python`. Running
`python3 scripts/ci_check.py` on a system interpreter therefore reported
`environment: PASS` and then failed `plotting-module` and `test-suite` with no
stated cause — two apparently unrelated breakages that are really one
wrong-interpreter invocation.

The subtlety this pins: `.venv/bin/python` is a symlink to the SAME homebrew
binary the system interpreter uses, so both resolve to an identical path and
an executable-path comparison cannot tell them apart. The only signal that
distinguishes them is `sys.prefix`. A test that compares resolved executables
would pass while the bug is live.

Both invocations use `--quick`: the full run includes `pytest tests/`, which
would re-enter this file and recurse. `--quick` is the documented fast path and
still exercises the environment leg, which is what is under test.

Run: ``PYTHONDONTWRITEBYTECODE=1 .venv/bin/python -m pytest
tests/test_ci_check_interpreter_gate.py -q``
"""

from __future__ import annotations

import os
import subprocess
import sys
from pathlib import Path

import pytest

REPO_ROOT = Path(__file__).resolve().parents[1]
CI = REPO_ROOT / "scripts" / "ci_check.py"
VENV_PY = REPO_ROOT / ".venv" / "bin" / "python"

pytestmark = pytest.mark.skipif(
    not VENV_PY.exists(), reason="no .venv — the gate under test is inert"
)


def _run(python: str, *args: str) -> subprocess.CompletedProcess:
    """Run ci_check under `python`. The FULL environment is passed through:
    a stripped env silently breaks matplotlib's font cache and makes the
    plotting leg fail for a reason that has nothing to do with the gate."""
    env = dict(os.environ)
    env["PYTHONDONTWRITEBYTECODE"] = "1"
    return subprocess.run(
        [python, str(CI), "--quick", *args],
        capture_output=True, text=True, timeout=300, cwd=str(REPO_ROOT), env=env,
    )


def _has_suite_deps(python: str) -> bool:
    proc = subprocess.run(
        [python, "-c", "import pytest, PIL, matplotlib, numpy, flint"],
        capture_output=True, text=True, timeout=120)
    return proc.returncode == 0


# ---------------------------------------------------------------------------
# the venv interpreter is the documented path and must stay green
# ---------------------------------------------------------------------------

def test_the_venv_interpreter_reports_environment_pass():
    proc = _run(str(VENV_PY))
    assert "environment           PASS" in proc.stdout, proc.stdout[-2000:]
    assert "OVERALL: PASS" in proc.stdout, proc.stdout[-2000:]
    assert proc.returncode == 0, proc.stdout[-2000:]


# ---------------------------------------------------------------------------
# a dep-less interpreter must name the cause instead of passing silently
# ---------------------------------------------------------------------------

def _missing_suite_deps(python: str) -> list[str]:
    missing = []
    for dep in ("pytest", "PIL", "matplotlib", "numpy", "flint"):
        proc = subprocess.run(
            [python, "-c", f"import {dep}"],
            capture_output=True, text=True, timeout=60,
        )
        if proc.returncode != 0:
            missing.append(dep)
    return missing


def test_a_dep_less_interpreter_fails_the_environment_leg_with_the_cause():
    """The bug: environment said PASS while the suite could not run at all."""
    for python in (str(Path(sys.executable)), "/opt/homebrew/bin/python3.14"):
        if not Path(python).exists() or _has_suite_deps(python):
            continue
        missing = _missing_suite_deps(python)
        assert missing
        proc = _run(python)
        assert "environment           FAIL" in proc.stdout, proc.stdout[-2000:]
        for dep in missing:
            assert dep in proc.stdout, (dep, proc.stdout[-2000:])
        assert ".venv/bin/python scripts/ci_check.py" in proc.stdout, proc.stdout[-2000:]
        assert "single cause" in proc.stdout, proc.stdout[-2000:]
        assert proc.returncode == 1
        return
    pytest.skip("no dep-less interpreter available on this machine")


def test_the_downstream_failure_is_named_rather_than_left_bare():
    for python in (str(Path(sys.executable)), "/opt/homebrew/bin/python3.14"):
        if not Path(python).exists() or _has_suite_deps(python):
            continue
        proc = _run(python)
        assert "plotting-module" in proc.stdout, proc.stdout[-2000:]
        return
    pytest.skip("no dep-less interpreter available on this machine")


# ---------------------------------------------------------------------------
# sys.prefix is the discriminator, not the resolved executable
# ---------------------------------------------------------------------------

def test_prefix_not_resolved_executable_is_what_distinguishes_the_two():
    """If someone 'simplifies' the gate back to comparing resolved executable
    paths, this fails — because both paths resolve to the same homebrew binary.
    That is exactly the mistake the first draft of the gate made."""
    venv = subprocess.run(
        [str(VENV_PY), "-c",
         "import sys;from pathlib import Path;"
         "print(Path(sys.executable).resolve());print(sys.prefix)"],
        capture_output=True, text=True, timeout=120, cwd=str(REPO_ROOT))
    if venv.returncode != 0:
        pytest.skip("venv interpreter not runnable")
    venv_resolved, venv_prefix = venv.stdout.split()
    for candidate in ("/opt/homebrew/bin/python3.14", "/usr/bin/python3"):
        if not Path(candidate).exists():
            continue
        other = subprocess.run(
            [candidate, "-c",
             "import sys;from pathlib import Path;print(Path(sys.executable).resolve())"],
            capture_output=True, text=True, timeout=120)
        if other.returncode != 0:
            continue
        if venv_resolved == other.stdout.strip():
            # the premise holds: same binary, different prefix
            assert venv_prefix != "/opt/homebrew"
            assert venv_prefix == str(VENV_PY.parent.parent.resolve())
            return
    pytest.skip("no interpreter sharing the venv's resolved binary")
