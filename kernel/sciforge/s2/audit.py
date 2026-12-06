"""Completeness audit (ScientistTwo §3.7): reward-hacking scan + method↔code parity.

Their audit bar (what makes 86/107 believable): re-run released code, hunt
spec violations / reward hacking, line-by-line compare the method section
against the implementation, 1814 references with zero hallucination. Our
citation layer already covers the reference half; this module adds the two
mechanical halves we were missing:

1. reward_hacking_scan — pure arithmetic/consistency checks a model cannot
   argue with: stated relative gain must equal the recomputed gain; the
   ladder's GOOD claim must survive re-derivation; the evaluation protocol
   must declare a held-out/split discipline when experiments exist.

2. method_code_parity — a LEXICAL token-coverage check, not AST or
   behavioral parity. The method section names operations; every such token
   must appear in the released code. PASS requires >=80% token coverage. This
   can catch missing names but cannot prove operator, hyperparameter, or
   data-flow equivalence.

Output: `.sciforge/audits/AUDIT_TRAIL.json`; enforced at wrap-up by
`scripts/s2_audit.py` (SKIP when no experiments — the audit is about claims
from experiment runs).
"""
from __future__ import annotations

import json
import re
import time
from pathlib import Path

from . import ladder as ladder_mod

SCHEMA_VERSION = "1.0"
AUDIT_REL = Path(".sciforge") / "audits" / "AUDIT_TRAIL.json"
PARITY_MIN_RATIO = 0.8

_TOKEN_RE = re.compile(r"`([A-Za-z_][A-Za-z0-9_]{3,})`|"
                       r"\b([a-z]+_[a-z0-9_]{3,})\b|"
                       r"\b([a-z]+[A-Z][A-Za-z0-9]+)\b")
# English connectives that trip the snake_case/camelCase patterns
_STOP = {"for_example", "in_order", "and_or", "if_and_only_if", "as_well_as",
         "note_that", "see_also", "for_instance", "such_as", "load_balancing"}


# ---------------------------------------------------------------------------
# 1. reward-hacking scan
# ---------------------------------------------------------------------------

def gain_arithmetic(ws: Path) -> dict:
    """Re-derive every stated gain; any mismatch = reward-hacking class."""
    doc = ladder_mod.load(ws)
    if doc is None:
        return {"status": "SKIP", "note": "no S2_LADDER.json"}
    problems = [p for p in ladder_mod.validate(doc)
                if "arithmetic" in p or "does not strictly beat" in p
                or "promotion without" in p]
    return {"status": "FAIL" if problems else "PASS", "problems": problems}


def protocol_split_declaration(ws: Path) -> dict:
    """Experiments exist => some evaluation protocol must declare the split
    discipline (held-out / test / seed) — silent resubstitution is the
    cheapest reward hack."""
    if not ladder_mod.experiment_markers(ws)["any"]:
        return {"status": "SKIP", "note": "no experiments"}
    candidates = [Path(ws) / ".sciforge" / "verdicts" / "EVALUATION_PROTOCOL.json",
                  Path(ws) / ".sciforge" / "audits" / "EVALUATION_PROTOCOL.md",
                  Path(ws) / "experiments" / "EVALUATION_PROTOCOL.md"]
    for p in candidates:
        if not p.exists():
            continue
        text = p.read_text(errors="replace").lower()
        if any(k in text for k in ("held-out", "held out", "test split", "test set",
                                   "seed", "split")):
            return {"status": "PASS", "source": str(p)}
        return {"status": "FAIL",
                "note": f"{p.name} exists but declares no split/held-out/seed discipline"}
    return {"status": "FAIL",
            "note": "experiments exist but no EVALUATION_PROTOCOL declares the "
                    "held-out/split discipline"}


def reward_hacking_scan(ws: Path) -> dict:
    checks = {"gain_arithmetic": gain_arithmetic(ws),
              "split_discipline": protocol_split_declaration(ws)}
    statuses = [c["status"] for c in checks.values()]
    overall = "FAIL" if "FAIL" in statuses else \
              ("PASS" if "PASS" in statuses else "SKIP")
    return {"overall": overall, "checks": checks}


# ---------------------------------------------------------------------------
# 2. method-section vs implementation parity
# ---------------------------------------------------------------------------

def _method_sources(ws: Path) -> list[Path]:
    """Method-section sources for the parity claim.

    v1.7.1 fix (observed in ARC-Bench S01): `paper/main.tex` was included, so
    LaTeX macro names (\\pdfstringdefDisableCommands, math_commands, …) were
    counted as "method tokens" and dragged parity down after writing started.
    The method section is the registry + the claims audit; the manuscript is
    the *consumer* of the method, not its definition.
    """
    ws = Path(ws)
    out = []
    for rel in ("methods/METHOD_REGISTRY.md",
                ".sciforge/audits/CLAIMS_FROM_RESULTS.md"):
        p = ws / rel
        if p.exists():
            out.append(p)
    return out


def _code_corpus(ws: Path) -> str:
    ws = Path(ws)
    chunks = []
    for root in (ws / "src", ws / "experiments", ws / "toy_experiment"):
        if root.is_dir():
            for f in sorted(root.rglob("*.py")):
                try:
                    chunks.append(f.read_text(errors="replace"))
                except OSError:
                    continue
    return "\n".join(chunks)


# Experiment-matrix row identifiers and budget/configuration keys are labels,
# not claims that a piece of machinery exists. The S01 real run had
# `group_baseline_t`, `group_ablation_bca`, `budget_scale` counted as method
# tokens, dragging parity to 0.70 and failing the audit for a registry whose
# every actual operation was implemented. Same class as the v1.7.1 fix that
# stopped LaTeX macro names being read as method tokens.
_NON_OPERATION_PREFIXES = ("group_", "baseline_", "ablation_", "hyperparam_",
                           "robustness_", "tab_", "fig_", "eq_", "sec_")
_NON_OPERATION_TOKENS = {
    "budget_scale", "problem_id", "run_id", "schema_version", "generated_at",
    "estimated_minutes", "metric_key", "metric_direction", "primary_metric",
    "seed_count", "table_id", "current_best", "relative_gain_pct",
    "engineer_rounds", "num_hypotheses", "gpu_required", "wall_clock_seconds",
}


def claimed_tokens(text: str) -> list[str]:
    """Machine-checkable operation names the method section asserts exist."""
    seen: list[str] = []
    for m in _TOKEN_RE.finditer(text):
        tok = next((g for g in m.groups() if g), "")
        if not tok or tok in _STOP or tok in seen:
            continue
        if tok in _NON_OPERATION_TOKENS:
            continue
        if tok.startswith(_NON_OPERATION_PREFIXES):
            continue
        seen.append(tok)
    return seen


def method_code_parity(ws: Path) -> dict:
    ws = Path(ws)
    sources = _method_sources(ws)
    if not sources:
        return {"status": "SKIP", "note": "no method/claims/paper source to audit"}
    code = _code_corpus(ws)
    if not code.strip():
        return {"status": "SKIP", "note": "no released code under src/experiments "
                                          "(nothing to compare against)"}
    text = "\n".join(s.read_text(errors="replace") for s in sources)
    tokens = claimed_tokens(text)
    if not tokens:
        return {"status": "SKIP", "note": "method section names no machine tokens",
                "sources": [str(s.relative_to(ws)) for s in sources]}
    matched, unmatched = [], []
    for t in tokens:
        if re.search(rf"\b{re.escape(t)}\b", code):
            matched.append(t)
        else:
            unmatched.append(t)
    ratio = len(matched) / len(tokens)
    # reverse direction: informational only
    code_funcs = sorted(set(re.findall(r"^def ([A-Za-z_][A-Za-z0-9_]+)",
                                       code, re.MULTILINE)))
    unmentioned = [f for f in code_funcs
                   if not re.search(rf"\b{re.escape(f)}\b", text)][:40]
    status = "PASS" if ratio >= PARITY_MIN_RATIO else "FAIL"
    return {"status": status, "ratio": round(ratio, 3),
            "parity_kind": "lexical_token_coverage",
            "behavioral_parity": False,
            "claimed": len(tokens), "matched": len(matched),
            "unmatched": unmatched[:40],
            "unmentioned_functions": unmentioned,
            "sources": [str(s.relative_to(ws)) for s in sources]}


# ---------------------------------------------------------------------------
# full audit trail
# ---------------------------------------------------------------------------

def run_full_audit(ws: Path) -> dict:
    ws = Path(ws)
    hacking = reward_hacking_scan(ws)
    parity = method_code_parity(ws)
    statuses = [hacking["overall"], parity["status"]]
    overall = "FAIL" if "FAIL" in statuses else \
              ("PASS" if "PASS" in statuses else "SKIP")
    doc = {"schema_version": SCHEMA_VERSION, "overall": overall,
           "reward_hacking": hacking, "method_code_parity": parity,
           "parity_kind": "lexical_token_coverage",
           "behavioral_parity": False,
           "ts": time.time(),
           "rule": "FAIL blocks wrap-up; SKIP only when no experiment claims exist"}
    p = ws / AUDIT_REL
    p.parent.mkdir(parents=True, exist_ok=True)
    p.write_text(json.dumps(doc, indent=2, ensure_ascii=False))
    return doc
