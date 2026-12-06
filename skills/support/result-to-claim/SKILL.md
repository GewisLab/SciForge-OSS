---
name: result-to-claim
description: "3-fidelity claim gate (symbolic/numerical/qualitative) mapping results to claims, blocking unsupported 'supported'/'proven' language. Phase 10. Invoke to gate which claims the paper may make."
license: MIT
compatibility: "Any Agent Skills host; Python >= 3.10 stdlib (claim_witness.py, arb_verify.py)."
allowed-tools: "Read Write Edit Grep Glob"
metadata:
  version: "1.8.1"
  type: reference-skill
  role: result-to-claim-gate
---

# Result-to-Claim Gate (SciForge-OSS — Discipline-Agnostic, 3-Fidelity)

## Quick Reference

- **Purpose**: map verified results to permitted claim strength via the universal **3-fidelity ladder** (`symbolic` / `numerical` / `qualitative`), evidence-sufficiency checks, and **TDAL** 4-dimensional joint confidence.
- **Inputs**: `derivations/{problem_id}/`, `experiments/`, `.sciforge/verdicts/LOGIC_VERIFICATION.json`, `refine-logs/FINAL_PROPOSAL.md`, `domain-signature.json`, `ENGINEERING_GROUNDING.md`.
- **Outputs**: `.sciforge/audits/CLAIMS_FROM_RESULTS.md` (with machine-readable `tdal` JSON block, claim polarity, `evidence_sufficiency`, fairness checks) + `ABLATION_LEDGER.json` (via co-skill `/ablation-planner`).
- **Schemas, Sufficiency & Worked Examples**: see [`references/claim-ladder-and-tdal.md`](references/claim-ladder-and-tdal.md) and [`domain-adaptation-contract.md`](../../shared-references/domain-adaptation-contract.md).

## Use When & Job

Mandatory at Phase 10 before `/paper-writing`. Collect symbolic, numerical, experimental, and logic-audit evidence, apply the fidelity + evidence-sufficiency + TDAL gates, and route verdicts (`yes` / `partial` / `no`). Never inflate a claim beyond its evidence.

## Configuration

| Knob | Default | Rule |
|---|---|---|
| `fidelity_threshold` | `numerical` | Primary claims require ≥ `numerical` (`symbolic` strict, `qualitative` lenient) |
| `external_reviewer` | cross-model | Objective evaluator of claim support; host collects evidence & routes |

## The 3-Fidelity Claim Ladder & TDAL Contract

| Fidelity | Meaning | Label | Permitted Phrasing |
|---|---|---|---|
| **Symbolic** | Complete machine-verified SymPy/Z3/Lean proof chain | STRONG | `"proven"` / `"established"` |
| **Numerical** | Sandbox sweeps / multi-seed experiments confirm behavior | MODERATE | `"supported"` / `"confirmed numerically"` |
| **Qualitative** | Intuition or consistency only (no proof or numerical verification) | WEAK | `"suggests"` / `"consistent with"` |

- **Primary vs Secondary**: gate operates on pre-specified PRIMARY outcomes from `FINAL_PROPOSAL.md`; secondary outcomes never reject supported primary claims.
- **Evidence Sufficiency & Fairness** (for computational/hybrid runs): check all 5 sufficiency floors (`power`, `effect_size`, `replication` ≥ 3 seeds [lite ≥ 2], `scale`, `baseline`) and 3 fairness flags (`parity_check`, `all_seeds_reported`, `full_grid_reported`); failed checks cap claim at `qualitative` or trigger KILL-or-PIVOT ([`references/claim-ladder-and-tdal.md`](references/claim-ladder-and-tdal.md)).
- **TDAL 4-Dim Joint Confidence (`joint = T × D × A × L`)**: compute exact product of Theoretical (T), Data Availability (D), Domain Adaptation (A), and Literature Support (L); zero missing-input silent drops (`UNSUPPORTED` → `BLOCKED`). Emit fenced `tdal` JSON and name `weakest_dimension`.

## Workflow

1. **Step 0–1 — Collect Evidence**: set `DISCIPLINE_CONTEXT = general`, then read symbolic logs (`src/derivations/`, `derivation_output.md`), `verification_report.md`, `LOGIC_VERIFICATION.json`, `FINAL_PROPOSAL.md`, and live experiment `STATUS.json`/`RESULT.json` (if background job is running, use completed results + mark `"experiment pending"`).
2. **Step 2–3 — External Evaluation & 3-Fidelity Gate**: assess intended claims against evidence; enforce scope qualifiers (`in the tested regime`) and negative-result discipline (`polarity: positive | boundary | negative` — only `positive` claims feed Abstract/contributions; `boundary` routes to `limitations:`; core failures trigger KILL-or-PIVOT).
3. **Step 3.5 — Logic Audit Attachment**: read `LOGIC_VERIFICATION.json` (`pass | warn | fail | unavailable`); `fail` downgrades confidence to `low`.
4. **Step 4 — Route & Write**:
   - `yes` → finalize `CLAIMS_FROM_RESULTS.md` + Confidence Assessment;
   - `partial` → drop/reframe qualitative primary claims as conjectures and run supplementary checks;
   - `no` → record postmortem in `findings.md`, update `.sciforge/RUNSTATE.json` `next_action` when present, pivot or redesign.

## Output Protocols

Follow [`output-protocol.md`](../../shared-references/output-protocol.md) (versioned writes, MANIFEST logging, language parity).

## Closed-Loop Self-Check

A skill is only done when its output passes the mechanical check — not when the prose looks finished. Before reporting completion, run:

```bash
python3 scripts/gate_all.py <workspace> --only claim_anchor,s2_ablation,arb_verify,tdal_compute
```

- `PASS`/`SKIP` (phase not reached or route N/A) → proceed. `FAIL`/`BLOCKED`/`ERROR` → fix the cause and re-run; consume the printed `reason`, do not edit the verdict by hand or weaken the gate.
- `UNPROTECTED` means the gate cannot assure this workspace (kernel-only artifact); say so in the report rather than claiming a pass.
- Run `python3 scripts/gate_all.py --list` for the full gate catalogue; `sciforge gate verdicts --workspace <ws>` is the kernel-side equivalent.

## Boundaries

- Never round `partial` up to `yes`, let host rationalization bypass external review, extrapolate single-seed checks, or claim `"proven"` without `symbolic` fidelity.
- Always qualify claims with their verified regime and link every claim to exact artifacts.

## See Also

- [`references/claim-ladder-and-tdal.md`](references/claim-ladder-and-tdal.md) — sufficiency/fairness tables, TDAL JSON schema & prompt template
- [`../../shared-references/domain-adaptation-contract.md`](../../shared-references/domain-adaptation-contract.md) — locked TDAL thresholds
- [`../ablation-planner/SKILL.md`](../ablation-planner/SKILL.md) — co-skill for Phase 10 component ablations (`ABLATION_LEDGER.json`)
- [`../../shared-references/reviewer-routing.md`](../../shared-references/reviewer-routing.md) & [`../../shared-references/review-tracing.md`](../../shared-references/review-tracing.md)
