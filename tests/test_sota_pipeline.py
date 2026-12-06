"""SOTA 6b/6c integration, evidence validation, and budget reserve regressions."""
from __future__ import annotations

import hashlib
import json
import sys
from pathlib import Path

import pytest

REPO_ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(REPO_ROOT / "kernel"))

from sciforge import approvals, dispatch, sota  # noqa: E402
from sciforge.pipeline import Kernel, Verdict  # noqa: E402


def _target(ws: Path, *, max_iterations: int = 2) -> Path:
    path = ws / sota.TARGET_REL
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps({
        "direction": "maximize",
        "benchmarks": [{"name": "b", "baseline": 10.0, "optimum": 20.0}],
        "budget": {"max_iterations": max_iterations, "plateau_rounds": 3},
    }), encoding="utf-8")
    return path


def _iteration(ws: Path, target: Path, variant: str, score: float) -> None:
    evidence = ws / "experiments" / "sota" / variant / "RESULT.json"
    evidence.parent.mkdir(parents=True, exist_ok=True)
    evidence.write_text(json.dumps({"metrics": {"score": score}}), encoding="utf-8")
    rel = evidence.relative_to(ws).as_posix()
    doc = {
        "variant": variant,
        "target_sha256": hashlib.sha256(target.read_bytes()).hexdigest(),
        "evidence": {rel: hashlib.sha256(evidence.read_bytes()).hexdigest()},
        "legs": {"b": {"evidence": rel, "metric": "metrics.score"}},
        "promoted": True,
        "note": "host cannot self-promote",
    }
    path = ws / sota.ITERATION_REL
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps(doc), encoding="utf-8")


def test_sota_6c_loops_to_6b_then_stops_on_iteration_budget(tmp_path):
    ws = tmp_path / "run"
    k = Kernel(ws)
    k.start("SOTA-1", "test", effort="lite", host="mock",
            human_skip=True, claim_mode="sota")
    target = _target(ws, max_iterations=2)
    _iteration(ws, target, "v1", 15.0)
    first = k.apply_loopbacks("6c", Verdict("PASS"))
    assert first == {"action": "loopback", "id": "SOTA-ITER", "target": "6b"}
    assert sota.load_state(ws)["iterations"][0]["promoted"] is True

    repeated = k.apply_loopbacks("6c", Verdict("PASS"))
    assert repeated["reason_code"] == "sota_iteration_repeated"

    _iteration(ws, target, "v2", 20.0)
    second = k.apply_loopbacks("6c", Verdict("PASS"))
    assert second["action"] == "none"
    state = sota.load_state(ws)
    assert state["status"] == "stopped"
    assert state["best"]["variant"] == "v2"
    assert len(state["iterations"]) == 2
    events = [e for e in k.log.replay() if e["kind"] == "sota_iteration_recorded"]
    assert len(events) == 2
    assert k.log.verify_chain()["ok"] is True


def test_sota_rejects_forged_evidence_and_direct_scores(tmp_path):
    ws = tmp_path / "run"
    k = Kernel(ws)
    k.start("SOTA-2", "test", effort="lite", host="mock",
            human_skip=True, claim_mode="sota")
    target = _target(ws)
    _iteration(ws, target, "v1", 15.0)
    path = ws / sota.ITERATION_REL
    doc = json.loads(path.read_text())
    doc["evidence"] = {}
    doc["legs"] = {"b": {"score": 20.0, "promoted": True}}
    path.write_text(json.dumps(doc), encoding="utf-8")
    decision = k.apply_loopbacks("6c", Verdict("PASS"))
    assert decision["reason_code"] == "sota_iteration_invalid"
    assert not sota.load_state(ws)["iterations"]


def test_sota_hints_are_injected_into_6b_bundle(tmp_path):
    ws = tmp_path / "run"
    k = Kernel(ws)
    k.start("SOTA-3", "test", effort="lite", host="mock",
            human_skip=True, claim_mode="sota")
    _target(ws)
    hostdir = ws / ".sciforge" / "host"
    hostdir.mkdir(parents=True, exist_ok=True)
    (hostdir / "mock_script.json").write_text(
        json.dumps({"6b": {"verdict": "PASS"}}), encoding="utf-8")
    k.rs.update(phase="6b")
    k.rs.write()
    assert k.run_phase("6b").v == "PASS"
    bundle = (ws / ".sciforge" / "refine-logs" / "phase_6b.bundle.md").read_text()
    assert "sota_next_variants" in bundle


def test_attribution_mode_does_not_enter_sota_loop(tmp_path):
    ws = tmp_path / "run"
    k = Kernel(ws)
    k.start("ATTR-1", "test", effort="lite", host="mock",
            human_skip=True, claim_mode="attribution")
    target = _target(ws)
    _iteration(ws, target, "v1", 20.0)
    assert k.apply_loopbacks("6c", Verdict("PASS"))["action"] == "none"
    assert not sota.load_state(ws)["iterations"]


def test_budget_reserve_limits_early_dispatch_but_not_final_phases(monkeypatch):
    budget = {"api_cost_usd": 80.0, "limits": {"api_cost_usd_max": 100.0}}
    assert approvals.reserve_breach(
        {"api_cost_usd": 86.0, "limits": {"api_cost_usd_max": 100.0}}, "12"
    ) == "budget_reserve_exhausted_api_cost"
    assert approvals.reserve_breach(budget, "13") is None
    monkeypatch.setenv("SCIFORGE_ENFORCE_PHASE_GUARDRAILS", "1")
    _turns, early_cap = dispatch.resolve_phase_guardrails(
        {"id": "6b", "model_tier": "balanced"}, budget=budget)
    _turns, final_cap = dispatch.resolve_phase_guardrails(
        {"id": "13", "model_tier": "balanced"}, budget=budget)
    assert early_cap == 5.0
    assert final_cap == 8.0
