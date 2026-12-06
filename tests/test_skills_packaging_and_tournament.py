"""Regression & verification suite for the standard-skills & DeepMind upgrades."""
from __future__ import annotations

import json
import re
import sys
from pathlib import Path

import pytest

REPO_ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(REPO_ROOT / "scripts"))
sys.path.insert(0, str(REPO_ROOT / "scripts" / "verifiers"))
sys.path.insert(0, str(REPO_ROOT / "kernel"))
sys.path.insert(0, str(REPO_ROOT / "bench"))

import formal_verifier  # noqa: E402
import run_regression  # noqa: E402
import skills_tool  # noqa: E402
import submission_ready as sr  # noqa: E402
from sciforge import memory as mem_mod  # noqa: E402
from sciforge import review as review_mod  # noqa: E402
from sciforge import skills_pack  # noqa: E402
from sciforge.pipeline import Kernel  # noqa: E402


# ---------------------------------------------------------------------------
# 1. Standard skills <= 500 body lines, allowed-tools, and full agentskills export
# ---------------------------------------------------------------------------


def test_all_skill_md_bodies_within_500_lines():
    all_md = [REPO_ROOT / "SKILL.md", *skills_tool.discover_sub_skills(REPO_ROOT)]
    assert len(all_md) == 29
    over = []
    for p in all_md:
        _, body, errs = skills_tool.parse_frontmatter(p.read_text(encoding="utf-8"))
        assert not errs, (p, errs)
        n = len(body.splitlines())
        if n > skills_tool.BODY_RECOMMENDED_LINES:
            over.append((p.relative_to(REPO_ROOT).as_posix(), n))
    assert over == [], f"Oversized SKILL.md body found: {over}"


def test_skills_tool_treats_over_500_lines_as_hard_error(tmp_path: Path):
    pkg = tmp_path / "package.json"
    pkg.write_text('{"version": "1.0.0"}', encoding="utf-8")
    (tmp_path / "SKILL.md").write_text(
        f"---\nname: {tmp_path.name}\ndescription: \"Root orchestrator skill.\"\n---\n# Root\n",
        encoding="utf-8",
    )
    sub = tmp_path / "skills" / "support" / "demo-long"
    sub.mkdir(parents=True)
    long_body = "\n".join(f"line {i}" for i in range(520))
    (sub / "SKILL.md").write_text(
        "---\nname: demo-long\ndescription: \"Demo skill exceeding line budget.\"\n---\n" + long_body + "\n",
        encoding="utf-8",
    )
    ok, msgs = skills_tool.check_skills(tmp_path)
    assert not ok
    assert any("500 max" in m and "demo-long" in m for m in msgs), msgs


def test_side_effect_skills_declare_allowed_tools():
    expected = [
        REPO_ROOT / "skills" / "support" / "experiment-execution" / "SKILL.md",
        REPO_ROOT / "skills" / "support" / "paper-compile" / "SKILL.md",
        REPO_ROOT / "skills" / "meta-skills" / "dynamic-sandbox" / "SKILL.md",
        REPO_ROOT / "skills" / "meta-skills" / "dynamic-tooling" / "SKILL.md",
    ]
    for p in expected:
        fm, _, errs = skills_tool.parse_frontmatter(p.read_text(encoding="utf-8"))
        assert not errs
        assert fm.get("allowed-tools"), f"missing allowed-tools in {p}"


def test_export_agentskills_all_28_subskills_zero_errors(tmp_path: Path):
    rep = skills_tool.export_skills(
        REPO_ROOT,
        tmp_path / "agentskills-all",
        export_all=True,
        profile="agentskills",
        checksums=True,
    )
    assert rep["ok"], rep["errors"]
    assert len(rep["skills"]) == 28


# ---------------------------------------------------------------------------
# 2. 28-skill trigger evaluation suite (should / should-not trigger)
# ---------------------------------------------------------------------------

TRIGGER_CASES = {
    "auto-pipeline": ("autonomous research pipeline end-to-end question paper", "compile single LaTeX tex file only"),
    "domain-learner": ("learn domain signature methodology evidence norm literature", "compile bibtex citations"),
    "domain-signature": ("cold start domain signature hint sparse literature", "run SymPy symbolic theorem proof"),
    "dynamic-sandbox": ("execute script in isolated sandbox numerical sanity check", "verify arXiv DOI metadata"),
    "dynamic-tooling": ("build custom ad-hoc parser converter CLI tool mid-run", "compile LaTeX PDF figure"),
    "idea-discovery": ("generate candidate research ideas via MCTS gap anchoring", "verify CrossRef DOI title match"),
    "novelty-check": ("eliminate ideas novelty feasibility relevance frontier gap map", "execute sandbox python toy script"),
    "unified-plotting": ("render publication vector figures PDF SVG matplotlib chart", "run z3 formal logic solver"),
    "universal-retrieval": ("literature search citation verification arXiv CrossRef Semantic Scholar", "format LaTeX elsarticle bibliography"),
    "ablation-planner": ("plan component ablations evaluate monotone improvement", "search bioRxiv literature papers"),
    "adversarial-falsification": ("stress test hypothesis assumptions counterexample failure modes", "render scatter plot PDF"),
    "auto-review-loop": ("iterative self review role switch blind spot refinement draft", "download dataset asynchronously"),
    "citation-audit": ("final citation verification arXiv CrossRef Semantic Scholar Layer 3", "generate initial MCTS hypotheses"),
    "experiment-execution": ("two stage toy full background experiment execution dispatch", "write elsarticle introduction"),
    "experiment-ladder": ("subset to full-set experiment ladder Critic BAD GOOD ENGINEER", "build custom CLI data parser"),
    "intake-triage": ("flexible user intake triage draft manuscript code data logs plan", "verify Lean 4 proof theorem"),
    "invariant-check": ("verify INV-G1 problem anchor freeze Q-id downstream artifacts", "plot multi-panel grouped bar chart"),
    "kill-argument": ("adversarial attack defense strongest rejection kill argument", "detect GPU device before training"),
    "leakage-audit": ("structural audit Type I logic gap Type IV empirical escape", "assemble final submission checklist"),
    "logic-verification": ("6 dimension logical consistency audit issue taxonomy derivation proof", "run full matrix background tmux"),
    "method-registry": ("build 8 section method registry hash lock human approval gate", "run peer review elo tournament"),
    "paper-compile": ("compile LaTeX elsarticle PDF zero warnings overflow checks", "propose novel research ideas MCTS"),
    "paper-writing": ("compose academic paper artifacts elsarticle pipeline leakage scrub", "run 1-step full code smoke test"),
    "publishability-score": ("final publishability scoring go no-go verdict", "clean temporary sandbox stdout"),
    "quality-gate": ("final pre writing gate upstream audits manuscript sealed", "search Semantic Scholar citations"),
    "rebuttal": ("point by point rebuttal appeal letter reviewer comments", "run baseline on data subset"),
    "result-to-claim": ("3 fidelity claim gate symbolic numerical qualitative claims", "render architecture block diagram SVG"),
    "theory-derivation": ("SymPy symbolic derivation step by step verification theorem", "run LaTeX pdflatex compiler"),
}

_STOP = {
    "a", "an", "and", "or", "the", "to", "for", "of", "in", "on", "with", "via",
    "only", "run", "build", "final", "verify", "check", "use", "when", "before",
    "after", "single", "full", "all", "new", "from", "into", "that", "this",
}


def _tokens(text: str) -> set[str]:
    return {t for t in re.findall(r"[a-z0-9]+", text.lower()) if len(t) > 2 and t not in _STOP}


def _score_trigger(prompt: str, name: str, description: str) -> float:
    pt = _tokens(prompt)
    dt = _tokens(description) | _tokens(name.replace("-", " "))
    if not pt:
        return 0.0
    return len(pt & dt) / len(pt)


def test_28_skill_trigger_eval_suite():
    sub_skills = skills_tool.discover_sub_skills(REPO_ROOT)
    assert len(sub_skills) == 28
    skill_meta: dict[str, str] = {}
    for p in sub_skills:
        fm, _, _ = skills_tool.parse_frontmatter(p.read_text(encoding="utf-8"))
        name = fm["name"]
        desc = fm["description"]
        assert 10 <= len(desc) <= 1024
        skill_meta[name] = desc
    assert set(TRIGGER_CASES) == set(skill_meta)

    for name, (pos_prompt, neg_prompt) in TRIGGER_CASES.items():
        desc = skill_meta[name]
        pos_score = _score_trigger(pos_prompt, name, desc)
        neg_score = _score_trigger(neg_prompt, name, desc)
        assert pos_score > neg_score, (
            f"{name}: positive prompt score ({pos_score:.3f}) did not beat negative ({neg_score:.3f})"
        )


# ---------------------------------------------------------------------------
# 3. Pairwise Elo tournament + proximity dedup + readiness panel/layer3 caps
# ---------------------------------------------------------------------------


def test_proximity_dedup_and_elo_tournament():
    cands = [
        {"id": "c1", "title": "Sparse Attention Linear Solver", "summary": "Low rank attention reduces quadratic scaling cleanly."},
        {"id": "c2", "title": "Sparse Attention Linear Solver", "summary": "Low rank attention reduces quadratic scaling cleanly"},
        {"id": "c3", "title": "Spectral Huber Estimator", "summary": "Weighted spectral median handles heavy tail noise."},
    ]
    kept, merged = review_mod.proximity_dedup(cands, threshold=0.8)
    assert len(kept) == 2
    assert len(merged) == 1 and merged[0]["merged_id"] == "c2"

    ranked = review_mod.elo_tournament(kept, [(0, 1, "B"), (0, 1, "B")])
    assert ranked[0]["id"] == "c3" and ranked[0]["elo"] > ranked[1]["elo"]
    assert ranked[0]["wins"] == 2 and ranked[1]["losses"] == 2


def test_tournament_review_runs_offline_and_host_mode():
    class _Usage:
        def __init__(self, backend: str, model: str):
            self.backend, self.model = backend, model
        def as_dict(self):
            return {"backend": self.backend, "model": self.model, "cost_usd": 0.0}

    class _HetProviders:
        host_mode = False
        roles = {
            "review": {"backend": "p1", "model": "m1"},
            "reasoning": {"backend": "p2", "model": "m2"},
            "adjudication": {"backend": "p3", "model": "m3"},
        }
        def model_for(self, role):
            r = self.roles.get(role, {"backend": "p1", "model": "m1"})
            return (r["backend"], r["model"], "config")
        def complete(self, role, system, prompt, **kw):
            r = self.roles.get(role, {"backend": "p1", "model": "m1"})
            return json.dumps({"winner": "B", "rationale": "stronger evidence"}), _Usage(r["backend"], r["model"])

    cands = [
        {"id": "ideaA", "title": "Alpha", "summary": "First distinct approach with baseline checks"},
        {"id": "ideaB", "title": "Alpha", "summary": "First distinct approach with baseline checks!"},
        {"id": "ideaC", "title": "Gamma", "summary": "Orthogonal formal proof with tight upper bound"},
    ]
    res = review_mod.tournament_review(_HetProviders(), cands)
    assert res["mode"] == "tournament"
    assert res["panel_independence"]["status"] == "heterogeneous"
    assert len(res["merged_clusters"]) == 1
    assert res["ranked"][0]["id"] == "ideaC"

    host_res = review_mod.tournament_review({"host_mode": True}, cands)
    assert host_res["mode"] == "tournament_host_mode"
    assert host_res["reason_code"] == "host_mode"


def test_submission_ready_caps_homogeneous_panel_and_layer3_degraded(tmp_path: Path, monkeypatch):
    # Prepare clean minimal workspace passing all hard/soft checks EXCEPT panel/citation
    (tmp_path / "paper").mkdir()
    (tmp_path / "paper" / "main.pdf").write_bytes(b"%PDF-1.4\n/Count 5\n%%EOF\n")
    (tmp_path / "paper" / "main.tex").write_text(
        r"\begin{abstract}" + ("word " * 190) + "1 2 3 4 5 6 7 8"
        r"\end{abstract}" + "\n"
        r"\section{Introduction}" + "\n"
        r"\section{Related Work}" + "\n"
        r"\section{Method}" + "\n"
        r"\section{Experimental Setup}" + "\n"
        r"\section{Results}" + "\n"
        r"\section{Conclusion}" + "\n"
        r"\section*{Data and Code Availability}Code available." + "\n"
        r"\section*{Funding}No external funding." + "\n",
        encoding="utf-8",
    )
    (tmp_path / "literature").mkdir()
    (tmp_path / "literature" / "references.bib").write_text("@article{a, title={Widgets}}\n", encoding="utf-8")
    figs = tmp_path / "figures"
    for idx, rec in enumerate(("bar", "line", "scatter", "bar", "line", "scatter", "bar"), 1):
        fd = figs / f"f{idx}"
        fd.mkdir(parents=True)
        (fd / "output.pdf").write_bytes(b"%PDF-1.4\n")
        (fd / "spec.recipe.json").write_text(json.dumps({"recipe": rec}), encoding="utf-8")

    vd = tmp_path / ".sciforge" / "verdicts"
    vd.mkdir(parents=True)
    (vd / "REVIEW_STATE.json").write_text(json.dumps({
        "last_score": 8.6,
        "panel_independence": {"status": "homogeneous_degraded", "distinct_models": 1, "adjudicator_distinct": False},
    }), encoding="utf-8")

    monkeypatch.setattr(sr, "_run", lambda *a, **k: 0)
    monkeypatch.setattr(sr, "_online_doi_audit", lambda *a, **k: {
        "mode": "online", "hard": [], "disclosures": [], "stats": {}, "problems": []
    })
    import subprocess as _sp
    monkeypatch.setattr(_sp, "run", lambda *a, **k: _sp.CompletedProcess(a, 0, "Pages: 5\n", ""))

    doc = sr.check(tmp_path, offline=False)
    assert doc["hard"] == [], doc
    # Homogeneous panel caps READY -> MINOR_REV without inserting panel items into `soft`
    assert doc["tier"] == "MINOR_REV"
    assert doc["panel_tier_capped"] is True
    assert not [s for s in doc["soft"] if "panel" in s or "independen" in s]

    # Now heterogeneous panel reaches READY...
    (vd / "REVIEW_STATE.json").write_text(json.dumps({
        "last_score": 8.6,
        "panel_independence": {"status": "heterogeneous", "distinct_models": 3, "adjudicator_distinct": True},
    }), encoding="utf-8")
    doc_ready = sr.check(tmp_path, offline=False)
    assert doc_ready["tier"] == "READY"
    assert doc_ready["panel_tier_capped"] is False

    # ...unless CITATION_AUDIT.json reports 2-layer-degraded!
    (vd / "CITATION_AUDIT.json").write_text(json.dumps({"verification_depth": "2-layer-degraded"}), encoding="utf-8")
    doc_cit = sr.check(tmp_path, offline=False)
    assert "citation_layer3_degraded" in doc_cit["disclosures"]
    assert any("2-layer-degraded" in s for s in doc_cit["soft"])
    assert doc_cit["tier"] == "MINOR_REV"


# ---------------------------------------------------------------------------
# 4. Production skills_pack staging in Kernel.start() & tampering block in step()
# ---------------------------------------------------------------------------


def test_kernel_start_stages_skills_and_step_blocks_on_tampering(tmp_path: Path):
    ws = tmp_path / "run"
    k = Kernel(ws)
    k.start("SK-TEST-01", "Does mean beat median?", effort="lite", host="mock", human_skip=True)
    mf = ws / ".sciforge" / "skills-snapshot" / "MANIFEST.json"
    assert mf.is_file()
    man = json.loads(mf.read_text(encoding="utf-8"))
    assert "auto-pipeline" in man["skills"]
    assert skills_pack.verify(ws)["integrity"] == "PASS"

    started = [e for e in k.log.replay() if e["kind"] == "run_started"]
    assert started and started[0]["payload"]["skills_manifest_hash"]
    assert started[0]["payload"]["skills_staged_count"] >= 20

    # Tamper a frozen file and verify Kernel.step() fails closed!
    victim = ws / ".sciforge" / "skills-snapshot" / "auto-pipeline" / "SKILL.md"
    victim.chmod(0o644)
    victim.write_text(victim.read_text(encoding="utf-8") + "\n# tampered\n", encoding="utf-8")
    res = k.step()
    assert res["status"] == "blocked"
    assert res["reason_code"] == "skills_snapshot_tampered"


# ---------------------------------------------------------------------------
# 5. Formal verifier, flywheel export, and multi-domain regression harness
# ---------------------------------------------------------------------------


def test_formal_verifier_self_test_and_schema_shape(tmp_path: Path):
    st = formal_verifier.self_test()
    assert st["ok"] is True
    assert st["pass_case_verdict"] == "PASS"
    assert st["fail_case_verdict"] == "FAIL"

    spec_file = tmp_path / "obligations.json"
    spec_file.write_text(json.dumps({
        "obligations": [{"id": "sq", "symbols": ["x", "y"], "lhs": "(x+y)**2", "rhs": "x**2 + 2*x*y + y**2"}]
    }), encoding="utf-8")
    rep = formal_verifier.verify_spec(json.loads(spec_file.read_text(encoding="utf-8")), backend="auto", source_files=[spec_file])
    for req in ("audit_skill", "verdict", "reason_code", "summary", "audited_input_hashes", "trace_path", "reviewer_model", "reviewer_reasoning", "generated_at", "details"):
        assert req in rep
    assert rep["verdict"] == "PASS"
    assert rep["proof_search"] is False
    assert rep["verification_scope"] == "declared_obligations_only"


def test_export_flywheel_cases_collects_and_deduplicates(tmp_path: Path):
    arch = tmp_path / "archive"
    r1 = arch / "RUN-01"
    (r1 / "output").mkdir(parents=True)
    (r1 / ".sciforge" / "audits").mkdir(parents=True)
    (r1 / "output" / "LESSONS.json").write_text(json.dumps({
        "run_id": "RUN-01",
        "what_worked": [{"lesson": "stratified split stabilizes variance", "fix": "use 5 folds"}],
        "failed_experiments": [{"avoid": "unregularized inverse at d>n", "reason": "singular matrix"}],
    }), encoding="utf-8")
    (r1 / ".sciforge" / "audits" / "CLAIMS_FROM_RESULTS.md").write_text(
        "## C1 — fidelity numerical — polarity positive — to: abstract\n"
        "Huber loss lowers outlier MSE by 18%.\n",
        encoding="utf-8",
    )
    out = tmp_path / "flywheel.jsonl"
    summary = mem_mod.export_flywheel_cases(arch, out)
    assert summary["runs_scanned"] == 1
    assert summary["records"] == 3
    assert summary["positive"] == 2
    assert summary["negative"] == 1
    rows = [json.loads(ln) for ln in out.read_text(encoding="utf-8").splitlines()]
    assert len(rows) == 3


def test_regression_harness_runs_single_task():
    res = run_regression.run_suite(task_id="REG-STAT-01")
    assert res["ok"] is True and res["passed"] == 1
    assert res["suite_kind"] == "mock_regression"
    assert res["scientific_evidence"] is False
    t = res["tasks"][0]
    assert t["phases_committed"] == 26
    assert t["skills_integrity"] == "PASS"
    assert t["formal_verdict"] == "PASS"
