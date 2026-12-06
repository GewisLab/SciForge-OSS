---
name: method-registry
description: "Build the 8-section method registry + hash-lock Section 3 + human approval gate. Phase 5. Invoke after idea selection to pre-register the methodology before derivation."
license: MIT
compatibility: "Any Agent Skills host; Python >= 3.10 stdlib or sha256sum for REGISTRY_HASH.txt lock."
allowed-tools: "Read Write Edit Grep Glob"
metadata:
  version: "1.8.1"
  type: reference-skill
  role: method-registry-builder
---

# Method Registry (SciForge-OSS — Discipline-Agnostic)

## Quick Reference

- **Purpose**: pre-register methodology before derivations/experiments (`methods/METHOD_REGISTRY.md`), cryptographically hash-lock Section 3 (+ §3.5 matrix & §3.6 evaluation protocol), and enforce forced human approval.
- **Inputs**: `refine-logs/FINAL_PROPOSAL.md`, `IDEA_DAG.json`, `verification-routing.md`.
- **Outputs**: `methods/METHOD_REGISTRY.md`, `methods/REGISTRY_HASH.txt`, `.sciforge/APPROVAL_LOG.txt`, `methods/METHOD_BINDING.md`, `methods/OUTCOME_CLASSIFICATION.md`, `methods/EXPERIMENT_MATRIX.json`, `.sciforge/verdicts/EVALUATION_PROTOCOL.json`.
- **Full 8-Section, Matrix & Protocol Schemas**: see [`references/matrix-and-protocol-spec.md`](references/matrix-and-protocol-spec.md).

## Use When & Job

Mandatory at Phase 5 (before `/theory-derivation` or `/experiment-execution`; never post-hoc). Applies one universal 8-section schema (`DISCIPLINE_CONTEXT: general`) with zero discipline overlays.

## Configuration

- **Target venue**: unified `elsarticle` preprint ([`venue-profiles.md`](../../shared-references/venue-profiles.md)).
- **Fidelity threshold**: `numerical` default (`symbolic` strict, `qualitative` lenient).

## Universal 8-Section Structure Overview

1. **Problem Anchor**: frozen Q-id, problem statement, scope boundary, SHA256 (INV-G1).
2. **Assumptions**: formal + plain statements with reasonability (`0–10`), `impact_if_violated` (`fatal|severe|minor`), literature evidence, and falsification signal.
3. **Method Selection (LOCKED)**: method IDs, derivation/empirical approach, parameters, invalidation signals.
   - **§3.5 Mandatory Experiment Matrix** (locked with §3 under `experiment-first`/`hybrid`; `theory-only` fills N/A): Main + ≥3 Baselines (SOTA + classical + naive) + ≥2 Ablations + Hyperparameter sweep + Robustness (≥3 seeds + perturbation). `lite` reduces seeds/HP points to ≥2 without dropping categories; missing items refuse `REGISTRY_HASH.txt`.
   - **§3.6 Evaluation Protocol Pre-Registration** (locked with §3.5): locked metrics, baseline split/preprocessing/budget/tuning parity, local baseline re-execution (`reproduced_by_us` disclosed), all-seed + full-grid reporting.
4. **Outcomes (PRIMARY vs SECONDARY)**: pre-specified classification and fidelity targets.
5. **Reproducibility**: seed strategy, parameter/code availability, compute resources, software stack (`sympy`/`numpy`/`matplotlib` versions).
6. **Self-Audit (Type I Logic Gap only)**: `SA-G1` implication follows, `SA-G2` hidden assumptions, `SA-G3` no outcome overclaiming (`PASS | WEAK | LEAKY | FAIL`). No Type II discipline checklists.
7. **Approval (Forced Human Checkpoint)**: user explicit approval recorded in `.sciforge/APPROVAL_LOG.txt` (`INITIAL_APPROVAL` matching Section 3 SHA256).
8. **Update Log**: tracks any changes and triggers drift detection + re-approval.

## Workflow

1. **Steps 0–6 — Populate & Self-Audit**: load `DISCIPLINE_CONTEXT = general`, draft Sections 1–6 from `FINAL_PROPOSAL.md` + `IDEA_DAG.json`, block any CRITICAL `LEAKY` logic gap on primary outcomes, verify mandatory `software_stack`/`parameter_availability`/`seed_strategy`.
2. **Step 7 — Hash Lock & Forced Human Approval**: compute `SHA256(Section 3 + §3.5/§3.6)` → write `methods/REGISTRY_HASH.txt` (and `.sciforge/verdicts/REGISTRY_HASH.txt`), present registry for explicit human approval, and append `INITIAL_APPROVAL` to `.sciforge/APPROVAL_LOG.txt`. Without approval, status stays `DRAFT` and downstream phases BLOCK.
3. **Steps 8–11 — Derive Bindings & Persist**: emit `METHOD_BINDING.md`, `OUTCOME_CLASSIFICATION.md`, `EXPERIMENT_MATRIX.json`, `.sciforge/verdicts/EVALUATION_PROTOCOL.json`, record the registry hash/approval status in `.sciforge/APPROVAL_LOG.txt` (and `.sciforge/RUNSTATE.json` when present), and notify `/theory-derivation`, `/leakage-audit`, `/result-to-claim`, `/invariant-check`.

## Hash Lock Mechanism

Once `REGISTRY_HASH.txt` is written: any edit to Section 3 alters its SHA256, `/invariant-check` (and L4) detects drift, downstream skills BLOCK, `.sciforge/APPROVAL_LOG.txt` logs `DRIFT_DETECTED`, and explicit human `RE_APPROVAL` is mandatory before continuing.

## 6-State Verdict & Bounded 3-Round Callback

- **Verdicts** ([`assurance-contract.md`](../../shared-references/assurance-contract.md)): `PASS` (locked & approved) | `WARN` (`WEAK` in §6) | `FAIL` (`CRITICAL`/`LEAKY` primary) | `BLOCKED` (missing inputs) | `ERROR`.
- **Callback**: `/leakage-audit` CRITICAL Type I findings invoke `/method-registry --callback .sciforge/verdicts/LEAKAGE_AUDIT.json` up to 3 iterations; exhaustion marks `METHOD_BINDING.md` `DRAFT` with `LOGIC_GAP_FUNDAMENTAL_ISSUE` and halts.

## Output Protocols

Follow [`output-protocol.md`](../../shared-references/output-protocol.md) — machine-readable verdicts live in `.sciforge/verdicts/`.

## Closed-Loop Self-Check

A skill is only done when its output passes the mechanical check — not when the prose looks finished. Before reporting completion, run:

```bash
python3 scripts/gate_all.py <workspace> --only registry_hash
```

- `PASS`/`SKIP` (phase not reached or route N/A) → proceed. `FAIL`/`BLOCKED`/`ERROR` → fix the cause and re-run; consume the printed `reason`, do not edit the verdict by hand or weaken the gate.
- `UNPROTECTED` means the gate cannot assure this workspace (kernel-only artifact); say so in the report rather than claiming a pass.
- Run `python3 scripts/gate_all.py --list` for the full gate catalogue; `sciforge gate verdicts --workspace <ws>` is the kernel-side equivalent.

## Boundaries

- Never self-approve, skip Section 3 hash-locking, exceed 3 callback revisions, or reintroduce discipline overlays (`AIM`/`SOTA`/`PNV`).

## See Also

- [`references/matrix-and-protocol-spec.md`](references/matrix-and-protocol-spec.md) — full schemas for §1–§8, §3.5 matrix, §3.6 protocol & binding files
- [`../leakage-audit/SKILL.md`](../leakage-audit/SKILL.md), [`../invariant-check/SKILL.md`](../invariant-check/SKILL.md), [`../result-to-claim/SKILL.md`](../result-to-claim/SKILL.md)
