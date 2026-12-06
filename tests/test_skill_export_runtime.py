"""Exported skills must run their real gate scripts outside the repository."""
from __future__ import annotations

import json
import shutil
import subprocess
import sys
from pathlib import Path

import pytest

REPO_ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(REPO_ROOT / "scripts"))

import skills_tool  # noqa: E402


def test_exported_experiment_skill_runs_validator_and_gate_battery(tmp_path):
    out = tmp_path / "exported"
    rep = skills_tool.export_skills(
        REPO_ROOT, out, skill_names=["experiment-execution"],
        profile="agentskills", checksums=True,
    )
    assert rep["ok"], rep["errors"]
    pkg = out / "experiment-execution"
    assert (pkg / "schemas" / "RUN_BUDGET.schema.json").is_file()
    assert (pkg / "kernel" / "sciforge" / "pipeline.py").is_file()
    assert (pkg / "EXPORT_MANIFEST.json").is_file()
    assert rep["skills"][0]["size_bytes"] <= skills_tool.EXPORT_MAX_BYTES

    ws = tmp_path / "workspace"
    shutil.copytree(REPO_ROOT / "fixtures" / "e2e_minimal", ws)
    validator = pkg / "scripts" / "validate_verdicts.py"
    proc = subprocess.run(
        [sys.executable, "-I", str(validator),
         str(ws / ".sciforge" / "verdicts"), "--strict"],
        capture_output=True, text=True, timeout=60,
    )
    assert proc.returncode == 0, proc.stdout + proc.stderr
    assert "24 pass, 0 fail" in proc.stdout

    gate = pkg / "scripts" / "gate_all.py"
    proc = subprocess.run(
        [sys.executable, "-I", str(gate), str(ws), "--offline",
         "--only", "validate_verdicts,doi_gate,fairness_gate,leakage_scan"],
        capture_output=True, text=True, timeout=120,
    )
    assert proc.returncode == 0, proc.stdout + proc.stderr
    assert "No such file or directory" not in proc.stdout + proc.stderr
    assert "schema file not found" not in proc.stdout + proc.stderr


def test_export_manifest_detects_runtime_tampering(tmp_path):
    out = tmp_path / "exported"
    rep = skills_tool.export_skills(
        REPO_ROOT, out, skill_names=["experiment-execution"],
        profile="agentskills",
    )
    assert rep["ok"], rep["errors"]
    pkg = out / "experiment-execution"
    script = pkg / "scripts" / "validate_verdicts.py"
    script.write_text(script.read_text(encoding="utf-8") + "\n# tampered\n", encoding="utf-8")
    errors = skills_tool.verify_exported_skill(pkg, profile="agentskills")
    assert any("mismatch" in error for error in errors), errors


def test_runtime_manifest_covers_gate_all_dynamic_scripts():
    manifest = json.loads(
        (REPO_ROOT / "scripts" / "gate_runtime_manifest.json").read_text(encoding="utf-8"))
    entry = manifest["scripts"]["scripts/gate_all.py"]
    required = {
        "scripts/validate_verdicts.py", "scripts/doi_gate.py",
        "scripts/fairness_gate.py", "scripts/leakage_scan.py",
        "scripts/s2_audit.py", "scripts/claim_anchor_gate.py",
    }
    assert required <= set(entry["scripts"])
    assert "kernel/sciforge" in entry["kernel_packages"]
    assert entry["schemas"]["destination"] == "schemas"
