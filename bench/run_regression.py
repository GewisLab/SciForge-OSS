#!/usr/bin/env python3
"""Offline mock-regression smoke harness for the production 26-node Kernel.

This is not a scientific benchmark. Tasks, metrics, PDFs, and verdicts are
scripted fixtures used only to detect state-machine, packaging, and gate
regressions. It must never be cited as evidence of research capability.

Usage:
    .venv/bin/python bench/run_regression.py --json
    .venv/bin/python bench/run_regression.py --task REG-STAT-01
"""
from __future__ import annotations

import argparse
import hashlib
import json
import os
import sys
import tempfile
import time
from pathlib import Path

REPO_ROOT = Path(__file__).resolve().parents[1]
if str(REPO_ROOT / "kernel") not in sys.path:
    sys.path.insert(0, str(REPO_ROOT / "kernel"))
if str(REPO_ROOT / "scripts" / "verifiers") not in sys.path:
    sys.path.insert(0, str(REPO_ROOT / "scripts" / "verifiers"))

from sciforge import skills_pack  # noqa: E402
from sciforge.pipeline import Kernel  # noqa: E402
import formal_verifier  # noqa: E402

DEFAULT_SUITE = REPO_ROOT / "bench" / "regression_suite.json"
FIXTURE_VERDICTS = REPO_ROOT / "fixtures" / "e2e_minimal" / ".sciforge" / "verdicts"
TOY_SRC = (REPO_ROOT / "fixtures" / "e2e_minimal" / "toy_experiment" / "run_toy.py").read_text(encoding="utf-8")
PHASE_IDS = [
    p["id"]
    for p in json.loads((REPO_ROOT / "kernel" / "config" / "phasegraph.json").read_text(encoding="utf-8"))["phases"]
]

_OFFLINE_ENV = (
    "ANTHROPIC_API_KEY",
    "ANTHROPIC_AUTH_TOKEN",
    "OPENAI_API_KEY",
    "ANTHROPIC_BASE_URL",
    "OPENAI_BASE_URL",
    "SCIFORGE_MODEL",
)

_PDF_BYTES = (
    "%PDF-1.4\n"
    "1 0 obj\n<< /Type /Catalog /Pages 2 0 R >>\nendobj\n"
    "2 0 obj\n<< /Type /Pages /Kids [3 0 R] /Count 5 >>\nendobj\n"
    "%%EOF\n"
)
_FIG_KINDS = (
    "bar-grouped", "line-comparison", "scatter-fit",
    "bar-grouped", "line-comparison", "scatter-fit", "bar-grouped",
)
_SMOKE_SCRIPT = 'import sys\nprint("regression smoke ok", sys.argv[1:])\n'


class _HostModeProviders:
    host_mode = True


def _sha(text: str) -> str:
    return hashlib.sha256(text.encode("utf-8")).hexdigest()


def _verdict(name: str, **patch) -> dict:
    doc = json.loads((FIXTURE_VERDICTS / name).read_text(encoding="utf-8"))
    doc.update(patch)
    return doc


def _build_script(task: dict) -> dict:
    tid = task["id"]
    problem = task["problem"]
    domain = task.get("domain", "general").replace("_", " ")
    split_hash = _sha(f"{tid}-split-v1")
    smoke_sha = _sha(_SMOKE_SCRIPT)

    method_md = (
        f"# Method registry — {tid}\n\n"
        "## Section 3 — Method Selection (locked)\n\n"
        f"Domain: {domain}. Research question: {problem}\n"
        "Fixed seeds: [42, 43, 44]. Decision rule pre-registered before execution.\n\n"
        "LOCKED — post-approval this section is immutable.\n"
    )
    gap_md = (
        f"# Gap report — {tid}\n\n"
        f"## GAP-1\nSmith 2023 reports that this {domain} regime remains untested; no study measured the bound directly. [@smith2023]\n\n"
        f"## GAP-2\nDoe 2024 finds existing heuristics break down; the discrepancy cannot be explained without a verified formulation. [@doe2024]\n"
    )
    claims_md = (
        f"# Claims from results — {tid}\n\n"
        "## C1 — primary quantitative result (polarity positive)\n"
        "Candidate strictly improves over baseline on all three seeds; "
        "evidence: experiments/toy/main/RESULT.json and experiments/full/RESULT.json.\n"
    )
    paper_tex = (
        r"\documentclass{article}" + "\n"
        + f"\\title{{{tid}: {domain}}}\n"
        + r"\author{Anonymous}" + "\n"
        + r"\begin{document}\maketitle" + "\n"
        + r"\begin{abstract}" + ("benchmark validation study across seeds " * 38)
        + "1 2 3 4 5 6 7 8 empirical mean 0.637 spread 0.006 seeds 3 trials 400."
        + r"\end{abstract}" + "\n"
        + r"\section{Introduction}Study for Claim (C1). Table~\ref{tab:main}." + "\n"
        + r"\section{Related Work}Prior work background and closed-form bounds." + "\n"
        + r"\section{Method}Controlled fixed-seed estimator comparison." + "\n"
        + r"\section{Experimental Setup}3 fixed seeds with 400 independent draws." + "\n"
        + r"\section{Results}Candidate improves across all seeds; see Table~\ref{tab:main}." + "\n"
        + "".join(f"\\begin{{figure}}\\includegraphics{{figures/f{i}/output}}\\caption{{Fig {i}}}\\end{{figure}}\n" for i in range(1, 8))
        + r"\begin{table}\caption{Summary}\label{tab:main}\begin{tabular}{ll}seeds & 3\\\end{tabular}\end{table}" + "\n"
        + r"\section{Conclusion}Completed regression verification." + "\n"
        + r"\section*{References}Smith 2023." + "\n"
        + r"\section*{Data and Code Availability}All scripts and configs accompany this benchmark." + "\n"
        + r"\section*{Funding}This work received no external funding." + "\n"
        + r"\end{document}" + "\n"
    )

    def _result(stage: str) -> dict:
        return {
            "experiment_id": f"{tid}_{stage}",
            "stage": stage,
            "status": "PASS",
            "core_claim_tested": problem,
            "core_claim_validated": True,
            "result_summary": {"primary_metric": {
                "metric_name": "score", "metric_value": 0.637, "threshold": "< 1.0", "passed": True}},
            "metrics": {"score": 0.637},
            "group": "main",
            "seeds": [42, 43, 44],
            "data_split_hash": split_hash,
            "duration_seconds": 0.1,
            "seeds_used": 3,
            "recommendation": "PROCEED_TO_FULL",
        }

    figs = {}
    for i, kind in enumerate(_FIG_KINDS, start=1):
        figs[f"figures/f{i}/output.pdf"] = _PDF_BYTES
        figs[f"figures/f{i}/figure_audit.json"] = {"verdict": "PASS"}
        figs[f"figures/f{i}/latex_include.tex"] = f"\\includegraphics{{figures/f{i}/output}}\n"
        figs[f"figures/f{i}/spec.recipe.json"] = {"recipe": kind}

    script = {
        "1a": {"verdict": "PASS", "files": {
            ".sciforge/refine-logs/domain-signature.json": {
                "domain_profile": {"evidence_type": "empirical"},
                "methodology_profile": {"suggested_verification_type": task.get("verification_type", "theory+experiment")},
            }}},
        "1b": {"verdict": "PASS", "files": {
            "literature/GAP_REPORT.md": gap_md,
            ".sciforge/refine-logs/FINAL_PROPOSAL.json": {
                "verification_type": task.get("verification_type", "theory+experiment"),
                "assumptions": [{"text": "fixed offline seeds", "reasonability": 8}],
            }}},
        "4broad": {"verdict": "PASS"},
        "2": {"verdict": "PASS"},
        "2.5": {"verdict": "PASS", "files": {
            ".sciforge/refine-logs/FALSIFICATION_RECORD.json": {
                "counterexamples": [{"id": "c1", "result": "survived"}],
                "overall_outcome": "SURVIVE",
            }}},
        "2.5b": {"verdict": "PASS", "files": {
            ".sciforge/verdicts/KILL_ARGUMENT.json": _verdict("KILL_ARGUMENT.json"),
            ".sciforge/verdicts/BLINDSPOT_CHECK.json": _verdict("BLINDSPOT_CHECK.json"),
        }},
        "3": {"verdict": "PASS"},
        "4targeted": {"verdict": "PASS"},
        "5": {"verdict": "PASS", "files": {
            "methods/METHOD_REGISTRY.md": method_md,
            ".sciforge/verdicts/REGISTRY_HASH.txt": _sha(method_md) + "\n",
        }},
        "6a": {"verdict": "PASS", "files": {
            "derivations/derivation_output.md": f"# Derivation — {tid}\n\nSymbolic identity holds.\n",
            ".sciforge/verdicts/PROOF_AUDIT.json": _verdict("PROOF_AUDIT.json"),
        }},
        "6b": {"verdict": "PASS", "files": {
            "experiments/toy/main/RESULT.json": _result("toy"),
            "src/run_toy.py": TOY_SRC,
            ".sciforge/verdicts/EXPERIMENT_MATRIX.json": _verdict("EXPERIMENT_MATRIX.json"),
            ".sciforge/verdicts/EVALUATION_PROTOCOL.json": _verdict("EVALUATION_PROTOCOL.json"),
        }},
        "6c": {"verdict": "PASS", "files": {
            "experiments/full/run_full.py": _SMOKE_SCRIPT,
            "experiments/full/RESULT.json": _result("full"),
            "experiments/full/STATUS.json": {
                "state": "done", "budget_floor": {"satisfied": True},
                "group": "baseline_analytic", "seeds": [42, 43, 44],
                "data_split_hash": split_hash, "duration_seconds": 0.1,
            },
            "experiments/full/full.SMOKE.json": {
                "experiment_id": "full", "smoke_scale": "1-step", "smoke_result": "PASS",
                "fail_code": None, "fix_attempts": 0, "status_row_written": True,
                "script": "experiments/full/run_full.py", "script_sha256": smoke_sha,
                "smoke_args": ["--max-steps", "1"], "executed_at": "2026-11-11T00:00:00Z",
                "duration_seconds": 1,
            },
            ".sciforge/audits/S2_LADDER.json": {
                "schema_version": "1.0", "problem_id": tid,
                "metric": {"name": "score", "direction": "minimize"},
                "subset": {"baseline": {"value": 1.0}, "candidate": {"value": 0.70}},
                "fullset": {"baseline": {"value": 1.0}, "candidate": {"value": 0.637}, "verified": True},
                "critic": {"state": "GOOD", "engineer_rounds": 0}, "relative_gain_pct": 36.3,
            },
            ".sciforge/verdicts/BUDGET_FLOOR.json": _verdict("BUDGET_FLOOR.json"),
        }},
        "7": {"verdict": "PASS", "files": {".sciforge/verdicts/LEAKAGE_AUDIT.json": _verdict("LEAKAGE_AUDIT.json")}},
        "8": {"verdict": "PASS", "files": {".sciforge/verdicts/LOGIC_VERIFICATION.json": _verdict("LOGIC_VERIFICATION.json")}},
        "10": {"verdict": "PASS", "files": {
            ".sciforge/audits/CLAIMS_FROM_RESULTS.md": claims_md,
            ".sciforge/audits/ABLATION_LEDGER.json": {
                "schema_version": "1.0", "problem_id": tid,
                "metric": {"name": "error", "direction": "minimize"},
                "plans": [{"id": f"A{i}", "component": f"c{i}", "hypothesis": "h", "metric": "error", "status": "executed"} for i in range(1, 6)],
                "results": [{"plan": f"A{i}", "prev_value": p, "new_value": n, "decision": "GOOD"}
                            for i, (p, n) in enumerate([(0.9, 0.8), (0.8, 0.78), (0.78, 0.76), (0.76, 0.74), (0.74, 0.72)], start=1)],
                "current_best": 0.72,
            },
        }},
        "11": {"verdict": "PASS", "files": {
            "paper/main.tex": paper_tex,
            ".sciforge/verdicts/FIGURE_AUDITS.json": _verdict("FIGURE_AUDITS.json"),
            **figs,
        }},
        "12": {"verdict": "PASS", "files": {
            ".sciforge/verdicts/QUALITY_GATE.json": _verdict("QUALITY_GATE.json"),
            ".sciforge/verdicts/PAPER_CLAIM_AUDIT.json": _verdict("PAPER_CLAIM_AUDIT.json"),
        }},
        "13": {"verdict": "PASS", "files": {
            ".sciforge/verdicts/PAPER_COMPILE.json": _verdict("PAPER_COMPILE.json"),
            "paper/main.pdf": _PDF_BYTES,
            "paper/appendix.pdf": _PDF_BYTES,
        }},
        "14": {"verdict": "PASS", "files": {
            ".sciforge/verdicts/REVIEW_STATE.json": _verdict("REVIEW_STATE.json", last_score=8.2),
            ".sciforge/verdicts/REVIEW_LEDGER.json": _verdict("REVIEW_LEDGER.json"),
            ".sciforge/verdicts/EVALUATION_REVIEW.json": _verdict("EVALUATION_REVIEW.json"),
        }},
        "15": {"verdict": "PASS", "files": {".sciforge/verdicts/CITATION_AUDIT.json": _verdict("CITATION_AUDIT.json")}},
        "15.5": {"verdict": "PASS", "files": {
            ".sciforge/verdicts/PUBLISHABILITY_SCORE.json": _verdict("PUBLISHABILITY_SCORE.json"),
            "methods/FAIRNESS_LEDGER.json": {"comparisons": [{
                "table_id": "main", "methods": ["ours", "baseline"], "seed_count": 3,
                "mean_std_reported": True, "effect_size_reported": True, "ci_reported": True,
                "multiple_comparison_control": "bh", "budget_unit": "s",
                "budget_per_method": {"ours": "1s", "baseline": "1s"},
                "group_per_method": {"ours": "main", "baseline": "baseline_analytic"},
                "split_hash_per_method": {"ours": split_hash, "baseline": split_hash},
                "hparam_budget_per_method": {"ours": 10, "baseline": 10},
                "metric_definitions": {"ours": "score", "baseline": "score"},
            }]},
        }, "remove": [".sciforge/verdicts/DOI_GATE.json"]},
    }

    written: dict[str, str] = {}
    for resp in script.values():
        for rel, content in (resp.get("files") or {}).items():
            if isinstance(content, str):
                written[rel] = content
            elif isinstance(content, dict) and isinstance(content.get("audited_input_hashes"), dict):
                content["audited_input_hashes"] = {r: _sha(c) for r, c in sorted(written.items())}
    return script


def run_task(task: dict, ws: Path) -> dict:
    """Execute one suite task end-to-end against the real Kernel and return metrics."""
    saved_env = {k: os.environ.pop(k) for k in _OFFLINE_ENV if k in os.environ}
    t0 = time.time()
    try:
        k = Kernel(ws)
        k.start(task["id"], task["problem"], "lite", host="mock", human_skip=True)
        k._providers = _HostModeProviders()
        hostdir = ws / ".sciforge" / "host"
        hostdir.mkdir(parents=True, exist_ok=True)
        (hostdir / "mock_script.json").write_text(json.dumps(_build_script(task), indent=1), encoding="utf-8")

        res = k.run(max_steps=200)
        events = k.log.replay()
        committed = [e["payload"]["phase"] for e in events if e["kind"] == "boundary_committed"]
        sp = skills_pack.verify(ws)
        formal = formal_verifier.verify_spec(
            {"obligations": task.get("formal_obligations") or []},
            backend="auto",
        )
        ok = (
            res.get("status") == "done"
            and k.rs.status == "completed"
            and sorted(committed) == sorted(PHASE_IDS)
            and sp.get("integrity") == "PASS"
            and formal.get("verdict") == "PASS"
        )
        return {
            "id": task["id"],
            "domain": task.get("domain", "general"),
            "ok": ok,
            "kernel_status": res.get("status"),
            "phases_committed": len(set(committed)),
            "skills_integrity": sp.get("integrity"),
            "formal_verdict": formal.get("verdict"),
            "elapsed_s": round(time.time() - t0, 3),
        }
    finally:
        os.environ.update(saved_env)


def run_suite(suite_path: Path = DEFAULT_SUITE, *, task_id: str = "all", out_dir: Path | None = None) -> dict:
    """Load the regression suite JSON and run all matching tasks."""
    suite = json.loads(suite_path.read_text(encoding="utf-8"))
    tasks = suite.get("tasks") or []
    if task_id != "all":
        tasks = [t for t in tasks if t["id"] == task_id]
        if not tasks:
            raise ValueError(f"Unknown regression task: {task_id}")

    results: list[dict] = []
    if out_dir is None:
        with tempfile.TemporaryDirectory(prefix="sciforge-reg-") as tmp:
            base = Path(tmp)
            for t in tasks:
                results.append(run_task(t, base / t["id"]))
    else:
        out_dir.mkdir(parents=True, exist_ok=True)
        for t in tasks:
            results.append(run_task(t, out_dir / t["id"]))

    passed = sum(1 for r in results if r["ok"])
    return {
        "suite_kind": suite.get("suite_kind", "mock_regression"),
        "scientific_evidence": False,
        "ok": passed == len(results) and bool(results),
        "total": len(results),
        "passed": passed,
        "tasks": results,
    }


def main(argv: list[str] | None = None) -> int:
    ap = argparse.ArgumentParser(description="SciForge-OSS offline mock-regression smoke suite")
    ap.add_argument("--suite", type=Path, default=DEFAULT_SUITE)
    ap.add_argument("--task", default="all", help="Task id or 'all'")
    ap.add_argument("--out-dir", type=Path, default=None, help="Optional workspace output dir")
    ap.add_argument("--json", action="store_true", help="Emit machine-readable JSON")
    args = ap.parse_args(argv)

    summary = run_suite(args.suite, task_id=args.task, out_dir=args.out_dir)
    if args.json:
        print(json.dumps(summary, indent=2))
    else:
        for r in summary["tasks"]:
            tag = "PASS" if r["ok"] else "FAIL"
            print(f"[{tag}] {r['id']} ({r['domain']}): phases={r['phases_committed']}/26 "
                  f"skills={r['skills_integrity']} formal={r['formal_verdict']} ({r['elapsed_s']}s)")
        print(f"Summary: {summary['passed']}/{summary['total']} passed")
    return 0 if summary["ok"] else 1


if __name__ == "__main__":
    raise SystemExit(main())
