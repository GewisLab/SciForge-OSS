# Result-to-Claim — Evidence Sufficiency, Fairness, TDAL & Templates

> Progressive-disclosure reference for [`../SKILL.md`](../SKILL.md).

## 1. Evidence Sufficiency & Evaluation Fairness Gates (Phase 10)

Under `experiment-first` / `hybrid` routing, every PRIMARY claim must pass all 5 `evidence_sufficiency` checks (written into `CLAIMS_FROM_RESULTS.md`):

| Check | Floor | Fail verdict |
|---|---|---|
| `power` | Report sample/scale + MDE / power analysis | `underpowered` |
| `effect_size` | Explicit effect magnitude > 1× between-seed std or CI | `effect_within_noise` |
| `replication` | Mean±std across ≥ 3 seeds (lite ≥ 2); never single-point | `single_seed` |
| `scale` | Primary claims backed by full experiments (toy = tested regime only) | `toy_overreach` |
| `baseline` | Same-conditions comparison vs ≥ 1 baseline group | `no_baseline` |

- Any failed check downgrades the claim to at most `qualitative` (excluded from Contributions/Abstract); core-hypothesis failure triggers KILL-or-PIVOT.
- **Evaluation Fairness** (`EVALUATION_PROTOCOL.json`): record `parity_check`, `all_seeds_reported`, `full_grid_reported`. Groups marked `protocol_violation` cannot support comparison claims; `reproduced_by_us` baselines must disclose reproduction details.

## 2. TDAL Producer Schema & Worked Example

Full formulas and thresholds live in [`domain-adaptation-contract.md`](../../../shared-references/domain-adaptation-contract.md). Always emit a fenced ```json `tdal` block (`joint = T × D × A × L`, no clamping/averaging) plus per-dimension breakdown in `CLAIMS_FROM_RESULTS.md`:

```json
{
  "tdal": {
    "schema_version": "1.0",
    "theoretical": {"value": 0.0, "components": {"sympy_derivation": {}, "logic_verification": {}, "falsification_resistance": {}}},
    "data_availability": {"value": 0.0, "components": {"ouroboros_report": {}, "oss_data_check": {}, "theory_only_flag": {}}},
    "domain_adaptation": {"value": 0.0, "components": {"domain_learner": {}, "seed_paper_match": {}}},
    "literature_support": {"value": 0.0, "components": {"supporting_ratio": {}, "non_contradicting_ratio": {}, "non_gap_ratio": {}}},
    "joint": 0.0,
    "verdict": "STRONG | MODERATE | WEAK | UNSUPPORTED",
    "weakest_dimension": "theoretical | data_availability | domain_adaptation | literature_support",
    "missing_inputs": []
  }
}
```
- **Weights**: T = `0.4×sympy + 0.3×logic + 0.3×falsification`; D = `0.5×ouroboros + 0.3×oss_data + 0.2×theory_only`; A = `0.8×domain_learner + 0.2×seed_match`; L = `0.5×supporting + 0.3×non_contradicting + 0.2×non_gap`.
- Missing inputs set component = 0.0 and cap verdict (`≤ WEAK` if any dimension = 0; `≤ MODERATE` if `missing_inputs` non-empty). `UNSUPPORTED` → `BLOCKED`.

## 3. Negative Results Discipline & External Reviewer Template

- Every claim carries `polarity: positive | boundary | negative`. Only `polarity: positive` claims feed Abstract/contributions/Conclusion; `boundary` claims route to `limitations:`. Main-experiment failures route to KILL-or-PIVOT.
- External Reviewer Prompt: supply intended claim, assumptions/SymPy method, symbolic steps, numerical sweeps, and caveats; request `{claim_supported: yes|partial|no, fidelity_level: symbolic|numerical|qualitative, what_results_support, what_results_dont_support, missing_evidence, suggested_claim_revision, next_analyses_needed, confidence}`.
- Fidelity Gate Verdict Routing:
  - `no` → record postmortem in `findings.md`, update `.sciforge/RUNSTATE.json` `next_action` when present, pivot or redesign.
  - `partial` → drop/reframe qualitative primary outcomes as conjectures, run supplementary checks, re-evaluate.
  - `yes` → confirm claim and proceed to `/unified-plotting` / `/paper-writing`.

## 4. Confidence Assessment Output Block

```markdown
## Confidence Assessment
### Theoretical Confidence: [0-10]
### OSS Sandbox Grounding: [0-10]
### Engineering Grounding (inherited from refine-logs/ENGINEERING_GROUNDING.md): [0-10]
### Combined Assessment: 0.6 × OSS_sandbox + 0.4 × EG
```
See [`reviewer-routing.md`](../../../shared-references/reviewer-routing.md) and [`review-tracing.md`](../../../shared-references/review-tracing.md) for reviewer dispatch and forensic traces.
