"""The code-driven 26-node loop (S01).

Kernel is the orchestrator: knowledge lives in skills/ (Markdown), control lives
here (phasegraph.json + this engine). The loop:

  pick phase -> build pointer-load bundle (constraints re-injected verbatim)
    -> dispatch (host adapter / providers / kernel-native)
    -> collect verdict JSON -> run mechanical gates -> on PASS commit boundary
    (events + RUNSTATE + budget accrual) -> apply loopback/BA/KILL rules
    -> next phase (routing-aware).

Advances are impossible without gates passing: `boundary_committed` is only
written after every gate for that transition returns PASS. Crash => recover()
replays events; dangling boundaries redo. Checkpoints become blocked state
(S05 approvals). 3-round cap per failure type is counted from the event log,
never from memory.
"""
from __future__ import annotations

import hashlib
import json
import os
import re
import signal
import subprocess
import sys
import threading
import time
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path

from . import bundle as bundle_mod
from . import dispatch as dispatch_mod
from . import execution as execution_mod
from . import gates as gates_mod
from . import host_retry
from . import verdict_io
from .approvals import Approvals, accrue, breach, init_budget, reserve_breach, underuse
from .dag import GRAPH_PATH, PhaseGraph
from .state import EventLog, RunState, recover, release_lock, take_lock

REPO_ROOT = Path(__file__).resolve().parents[2]

# verdict severity order (worst wins) — assurance-contract.md
SEV = {"ERROR": 6, "BLOCKED": 5, "FAIL": 4, "WARN": 3, "NOT_APPLICABLE": 2, "PASS": 1}

# ---------------------------------------------------------------------------
# Loop-Back Integrity Registry — the five loop-backs that had no mechanical form
# ---------------------------------------------------------------------------
# `skills/orchestrator/auto-pipeline/SKILL.md` defines 13 loop-backs (L1-L13) and
# calls itself "the single authoritative list of all loop-backs". Until this
# change the kernel encoded 8 of them (L1, L3, L5, L7, L8, L9, L10, L12) and
# five were unreachable in Mode B:
#   L2, L4, L6, L13 — declared nowhere in phasegraph, prose only.
#   L11 — subtler: it WAS declared, as L10's nested `ba` sub-block on phase 14,
#           but `_declared_loopbacks` reads only `loopback_alt` and the primary
#           `loopback`, never a nested `ba`, so it had no trigger path at all.
#           (Which is why an earlier count of "9 enforced, including L11" was
#           wrong: the string was in the file, the wiring was not.)
# All five are enforced here now: L2/L4/L6/L11/L13 as `loopback_alt` blocks, and
# L4 additionally as phase 5's primary `loopback` (phase 5 had none before).
#
# L11 deliberately keeps TWO definitions, pinned equal by a test
# (tests/test_loopback_l11_ba_idea_rebirth.py): the top-level `loopback_alt`
# block is the single one this engine fires, while L10's nested `ba` block must
# stay because `rep.compile_rep` reads it to emit REP.json's
# `fallbacks[14].ba` — and `rep.fallback_consumed` matches by PHASE, so an L11
# firing finds a plan instead of being judged OFF-PLAN. Removing the nested
# block to "delete the duplicate" would silently break the REP declaration.
#
# Budget ownership — never double-counted. L5 owns pivot_budget (PIVOT/KILL);
# L7/L9/L11 own the shared ba_shared_budget. The four with no `shared` (L2, L4,
# L6, L13) count their OWN rounds from the event log (see _loopback_rounds), so
# a single failure cannot spend two caps and no cap can be spent by an unrelated
# loop-back.
#
# L13's budget is 1, although the contract's table writes "—" for it. The same
# contract's hard rule 1 forbids a budgetless loop-back and gives L13 the
# exhaustion exit BLOCKED, so "—" cannot mean "unlimited"; one forced KILL per
# run is the reading that satisfies both without borrowing a BA round.

# L2: "1 per idea" — an idea may be eliminated exactly once. A second
# elimination of the same id is a deadloop, not a budget top-up.
L2_PER_IDEA_BUDGET = 1
# L13: "3 consecutive rounds without substantive response" (auto-review-loop
# SKILL.md, Anti-Shrinkage Protocol rule 4) and one forced KILL per run. The
# budget itself is declared on the phase-14 `loopback_alt` block (1).
L13_STREAK = 3
# Anti-Shrinkage Protocol rule 2 + the REVIEW_STATE.schema.json enum: exactly
# three response classes are substantive responses to a reviewer concern.
SUBSTANTIVE_RESPONSE_CLASSES = ("experiment_redesign", "pivot", "kill")
NONSUBSTANTIVE_RESPONSE_CLASSES = ("wording",)

# L2's loop-back target is "—" (none): the elimination is recorded and the run
# continues with the next candidate instead of rewinding. `apply_loopbacks`
# returns this sentinel for that action; it can never collide with a phase id.
LB_CONTINUE = "__continue__"

# Canonical artifact paths these loop-backs read or write.
FALSIFICATION_RECORD_RELS = (".sciforge/refine-logs/FALSIFICATION_RECORD.json",
                             ".sciforge/verdicts/FALSIFICATION_RECORD.json")
FAILED_IDEAS_REL = ".sciforge/refine-logs/failed_ideas.json"
IDEA_DAG_REL = ".sciforge/refine-logs/IDEA_DAG.json"
IDEA_CANDIDATES_REL = ".sciforge/refine-logs/IDEA_CANDIDATES.md"
REGISTRY_LOCK_RELS = (".sciforge/verdicts/REGISTRY_HASH.txt",
                      "methods/REGISTRY_HASH.txt")
REGISTRY_DOC_REL = "methods/METHOD_REGISTRY.md"
KILL_ARGUMENT_REL = ".sciforge/verdicts/KILL_ARGUMENT.json"
REVIEW_STATE_REL = ".sciforge/verdicts/REVIEW_STATE.json"


class Verdict:
    def __init__(self, v: str, artifacts: list | None = None, notes: str = "",
                 cost_usd: float | None = None, reason_code: str = ""):
        self.v = v if v in SEV else "ERROR"
        self.artifacts = artifacts or []
        self.notes = notes
        self.cost_usd = cost_usd
        self.reason_code = reason_code
        self._accrued = False

    @property
    def sev(self):
        return SEV[self.v]

    def as_dict(self):
        return {"verdict": self.v, "artifacts": self.artifacts,
                "notes": self.notes, "cost_usd": self.cost_usd}


class DispatchError(RuntimeError):
    pass


class Kernel:
    def __init__(self, ws: Path, graph: PhaseGraph | None = None):
        self.ws = Path(ws)
        self.graph = graph or PhaseGraph()
        self.log = EventLog(self.ws)
        self.rs = RunState(self.ws)
        self.appr = Approvals(self.ws)
        self._providers = None  # lazily: gateway present => real cross-model review

    def providers(self):
        if self._providers is None:
            from .providers import Providers
            # workspace-bound: per-call usage persists to
            # <ws>/.sciforge/USAGE_LOG.jsonl instead of dying with the process
            self._providers = Providers(workspace=self.ws)
        return self._providers

    # ---------------- state helpers ----------------
    @property
    def budget(self) -> dict:
        p = self.ws / ".sciforge" / "verdicts" / "RUN_BUDGET.json"
        try:
            d = json.loads(p.read_text())
            d["_problem_hash"] = self.rs.data.get("problem_hash", "")
            return d
        except Exception:
            return {}

    def routing(self) -> dict | None:
        try:
            return json.loads((self.ws / ".sciforge" / "verdicts" /
                               "VERIFICATION_ROUTING.json").read_text())
        except Exception:
            return None

    # Gate scripts invoked by the kernel write these auxiliary verdict files
    # into verdicts/; they are not registered artifacts (validate_verdicts
    # --strict WARNs on unknown JSON).
    GATE_SIDE_VERDICTS = ("DOI_GATE.json", "SUBMISSION_READY.json")

    def _quarantine_gate_side_verdicts(self) -> None:
        vd = self.ws / ".sciforge" / "verdicts"
        ad = self.ws / ".sciforge" / "audits"
        for name in self.GATE_SIDE_VERDICTS:
            p = vd / name
            if p.exists():
                ad.mkdir(parents=True, exist_ok=True)
                os.replace(p, ad / name)

    def _declare_na(self, filename: str) -> None:
        """Append a legitimately-skipped verdict file to VERIFICATION_ROUTING.na_verdicts."""
        rp = self.ws / ".sciforge" / "verdicts" / "VERIFICATION_ROUTING.json"
        try:
            d = json.loads(rp.read_text())
            na = d.get("na_verdicts", [])
            if filename not in na:
                na.append(filename)
                d["na_verdicts"] = na
                rp.write_text(json.dumps(d, indent=2))
        except Exception:
            pass

    def check_deepen_freeze(self) -> dict:
        """mode=deepen: core claim / contributions / method identity are FROZEN.
        A deepen run that proposes a different method/claim is drift -> BLOCKED
        (reason_code: deepen_frozen_violation). The thesis hash is locked at start
        the same way INV-G1 locks the Q-id."""
        frozen = self.ws / ".sciforge" / "verdicts" / "DEEPEN_FREEZE.json"
        if not frozen.exists():
            return {"ok": True, "note": "no deepen freeze declared"}
        try:
            d = json.loads(frozen.read_text())
        except json.JSONDecodeError:
            return {"ok": False, "reason_code": "deepen_freeze_unreadable"}
        from .state import sha256_file
        for rel in d.get("frozen_files", []):
            f = self.ws / rel
            if not f.exists():
                return {"ok": False, "reason_code": "deepen_frozen_violation",
                        "detail": f"frozen file deleted: {rel}"}
            if sha256_file(f) != d["hashes"].get(rel):
                return {"ok": False, "reason_code": "deepen_frozen_violation",
                        "detail": f"frozen file mutated: {rel}"}
        return {"ok": True, "frozen": d.get("frozen_files", [])}

    def _round_count(self, loopback_id: str) -> int:
        return sum(1 for e in self.log.replay()
                   if e["kind"] == "loopback" and e["payload"].get("id") == loopback_id)

    def _gate_retry_count(self, pid: str) -> int:
        """Retry rounds for a REJECTED boundary gate, counted from the event
        log (never from memory, same crash-safe rule as loopback budgets).

        v1.7.3 fix (found by the mock-host e2e harness): the retry cap used
        `_round_count(f"gate_{pid}")`, but `_round_count` only counts
        `loopback` events, while gate retries emit `gate_retry` — so the cap
        never incremented and a persistently failing boundary gate looped
        forever instead of blocking at 3 rounds.
        """
        return sum(1 for e in self.log.replay()
                   if e["kind"] == "gate_retry" and e["phase"] == pid)

    def _ba_used(self) -> int:
        return self.budget.get("ba_rounds_used", 0)

    # ---------------- start / resume ----------------
    def start(self, run_id: str, problem: str, effort: str = "balanced",
              host: str | None = None, test_mode: bool = False,
              human_skip: bool = False, mode: str = "full",
              discipline: str = "strict", claim_mode: str = "attribution") -> None:
        recov = recover(self.log, self.rs, self.ws)
        if recov == "wait":
            raise DispatchError("another kernel process holds this workspace")
        if recov == "integrity_broken":
            raise DispatchError(
                "event log hash chain is broken (forged or edited events); "
                "run is paused_blocked with reason_code=event_log_integrity_broken")
        if recov == "completed":
            raise DispatchError(f"run already {self.rs.status}; use a fresh workspace")
        if recov in ("fresh", "stale"):
            rs = self.rs  # reuse bound instance (EventLog/Approvals share self.ws)
            rs.data = {}
            RunState.open_workspace(self.ws, run_id, problem)  # dirs + guard
            # RUN-level flags. The authoritative copy is the run_started event
            # payload emitted below (append-only); the RUNSTATE copy is display
            # only and is NEVER the trust source for checkpoint bypass
            # (v1.7.4: RUNSTATE.json is a plain writable snapshot).
            flags_doc = {"test_mode": test_mode, "human_skip": human_skip,
                         "mode": mode,
                         # v1.7.1: constraint tier + narrative mode,
                         # kernel-owned and re-injected at every
                         # boundary (see gates.discipline / bundle)
                         "discipline": discipline if discipline in
                         ("strict", "balanced", "lean") else "strict",
                         "claim_mode": claim_mode if claim_mode in
                         ("sota", "attribution") else "attribution"}
            rs.data.update({"schema_version": "2.0", "run_id": run_id,
                            "problem_id": run_id, "problem": problem, "effort": effort,
                            "host": host or "manual",
                            "flags": dict(flags_doc),
                            "created_at": time.time()})
            rs.status = "running"
            rs.update(phase="0", next_action="freeze problem anchor")
            rs.write()
            from .state import sha256_file
            anchor = self.ws / ".sciforge" / "verdicts" / "PROBLEM_HASH.txt"
            pf = self.ws / "PROBLEM.md"
            pf.parent.mkdir(exist_ok=True)
            pf.write_text(f"# {run_id}\n\n{problem}\n")
            digest = sha256_file(pf)
            anchor.write_text(digest + "\n")
            rs.data["problem_hash"] = digest
            rs.write()
            init_budget(self.ws, run_id, effort, self.graph.limits)
            from . import skills_pack
            skill_paths: list[str] = ["skills/orchestrator/auto-pipeline/SKILL.md"]
            for gph in self.graph.phases.values():
                for candidate in ([gph.get("skill")] + (
                    gph.get("skills") if isinstance(gph.get("skills"), list)
                    else ([gph.get("skills")] if gph.get("skills") else []))):
                    if isinstance(candidate, str) and candidate not in skill_paths:
                        skill_paths.append(candidate)
            staged_skills = skills_pack.stage(self.ws, skill_paths)
            manifest_path = self.ws / ".sciforge" / "skills-snapshot" / "MANIFEST.json"
            skills_manifest_hash = sha256_file(manifest_path) if manifest_path.exists() else ""
            rs.data["skills_manifest_hash"] = skills_manifest_hash
            rs.write()
            # The run-level flags live HERE as an immutable, append-only fact.
            # _checkpoint_satisfied() reads only the FIRST run_started event;
            # a later forged duplicate cannot override it, and rewriting
            # RUNSTATE's flags cannot bypass a human checkpoint.
            #
            # `host` travels the same road for the same reason: the ledger row
            # has to be able to tell a mock-host smoke run from a real
            # research run, and it must not have to trust the writable snapshot
            # to do it. A ledger row whose host came from RUNSTATE is a row
            # whose host could have been edited.
            self.log.emit("0", "run_started",
                          {"run_id": run_id, "problem": problem, "effort": effort,
                           "host": host or "manual",
                           "problem_hash": digest,
                           "skills_manifest_hash": skills_manifest_hash,
                           "skills_staged_count": len(staged_skills),
                           "discipline": str(flags_doc.get("discipline", "strict")),
                           "flags": dict(flags_doc)})
            take_lock(self.ws)
        else:
            if self.rs.status == "paused_blocked":
                self.log.emit(self.rs.data.get("current_phase", "?"), "resume_blocked",
                              {"from": "paused_blocked",
                               "reason_code": self.rs.data.get("reason_code", "")})
            else:
                self.log.emit(self.rs.data.get("current_phase", "?"), "resumed",
                              {"from": self.rs.status})

    # ---------------- boundary: gates then commit (S04) ----------------
    def commit_boundary(self, pid: str, v: Verdict) -> dict:
        """Gate check then, only on PASS, commit boundary atomically."""
        ph = self.graph.phases[pid]
        results = []
        # v1.7.2 (SCION REP adapted): from phase 2 onward the run must carry a
        # compiled plan; a planless run improvises recovery — the exact
        # failure class the REP exists to kill.
        if _ord(ph) >= 2:
            from . import rep as rep_mod
            results.append({"gate": "rep_plan_present", **rep_mod.check_plan(self.ws)})
        # NOT_APPLICABLE (routing skip) legitimately never produces the phase's
        # artifacts — its file gates are vacuous; extend na_verdicts instead
        # (output-protocol: declared skips, never silent absences).
        # na_verdicts uses registered artifact names (output-protocol.md §5;
        # validate_verdicts WARNs on unregistered names — RESULT.json/STATUS.json
        # are live experiment records in experiments/, not verdicts).
        if v.v == "NOT_APPLICABLE":
            for art in ph.get("na_on_skip", []):
                self._declare_na(art)
        else:
            for g in ph.get("gates", [ph["gate"]] if ph.get("gate") else []):
                # phase 16 declares wrap_up_gates as its phase gate AND
                # commit_boundary appends it below (once, after the final
                # status transition). Run it only once, there.
                if (pid == "16" and g.get("check") == "command"
                        and g.get("cmd") == "wrap_up_gates"):
                    continue
                results.append(gates_mod.check(self.ws, g, pid))
        # Kernel-invoked gate scripts write two auxiliary verdict files
        # (DOI_GATE.json, SUBMISSION_READY.json) into verdicts/ that are NOT
        # part of the registered artifact set. validate_verdicts --strict (from
        # phase 5) treats them as WARN => the boundary that just ran the gate
        # would reject itself. They are gate telemetry, not registered
        # verdicts: move them to audits/ (preserved, auditable) before the
        # strict validation below.
        self._quarantine_gate_side_verdicts()
        # L13's forced KILL path must arrive with its kill argument
        # (Loop-Back discipline rule 3: "any 'switch idea' decision must first
        # produce KILL_ARGUMENT.json — switching ideas without a kill argument
        # is drift, not stop-loss"). Scoped to L13: the pre-existing L5-KILL /
        # L7 / L11 paths to phase 2 keep their own (weaker) behaviour, which is
        # out of this change's remit.
        if pid == "2" and self._kill_argument_missing():
            results.append({"gate": "kill_argument_present", "status": "FAIL",
                            "note": "a KILL-class loop-back re-entered phase 2 "
                                    "without .sciforge/verdicts/KILL_ARGUMENT.json "
                                    "(loop-back discipline rule 3)"})
        # every boundary: registered verdicts validation (strict from phase 5)
        strict = _ord(ph) >= 5
        results.append(gates_mod.validate_verdicts(self.ws, strict=strict))
        # wrap-up gates at 16
        if pid == "16":
            # completion_gate (inside wrap_up_gates) asserts RUNSTATE.status ==
            # "completed" — but that transition IS this boundary. Evaluate the
            # final gates against the post-boundary status, and roll back to
            # the in-progress status if any gate rejects (the boundary is then
            # NOT committed, so the run is rightly still running).
            if self.rs.status != "completed":
                self._pre_final_status = self.rs.status
                self.rs.status = "completed"
                self.rs.write()
            results.append(gates_mod.wrap_up_gates(self.ws))
        # anything that is not a clean pass/skip blocks the boundary
        # (PENDING = host has not produced the machine verdict yet — v1.4.0's
        #  "audit never ran" failure mode must NOT be able to advance)
        failed = [r for r in results if r.get("status") not in ("PASS", "SKIP", "NOT_APPLICABLE")]
        self.log.emit(pid, "gates", {"results": results})
        if failed:
            if getattr(self, "_pre_final_status", None) is not None:
                self.rs.status = self._pre_final_status
                self.rs.write()
                del self._pre_final_status
            # boundary NOT committed: phase stays in progress; record gate failure
            self.log.emit(pid, "gate_rejected", {"failed": failed})
            return {"committed": False, "failed": failed}
        if getattr(self, "_pre_final_status", None) is not None:
            del self._pre_final_status
        dur = time.time() - self.rs.data.get("phase_started_at", time.time())
        if not getattr(v, "_accrued", False):
            b = accrue(self.ws, phase=pid, cost_usd=v.cost_usd, duration_s=dur)
            v._accrued = True
        else:
            b = self.budget
        br = breach(b)
        pend = self.appr.pending_records()
        self.log.emit(pid, "phase_done", {"phase": pid, "verdict": v.v, "artifacts": v.artifacts})
        self.log.emit(pid, "boundary_committed", {"phase": pid, "verdict": v.v})
        # v1.7.2 (adversarial-review fix): the node registry is a KERNEL
        # production artifact — experiment boundaries register nodes, the
        # result-to-claim boundary anchors claims to them. Without this the
        # registry stayed empty and claim_anchor_gate was structurally dead.
        if pid in ("6b", "6c", "10"):
            try:
                from . import nodes as nodes_mod
                new_nodes = nodes_mod.auto_register(self.ws, phase=pid)
                anchored = nodes_mod.auto_anchor_claims(self.ws) if pid == "10" else []
                self.log.emit(pid, "nodes_registered",
                              {"n": len(new_nodes), "anchored": len(anchored)})
            except Exception:
                pass
        if pid in ("6b", "6c"):
            self._sync_candidate_archive(pid)
        if pid in ("3", "14"):
            cand_file = self.ws / ".sciforge" / "refine-logs" / "CANDIDATES.json"
            if cand_file.is_file():
                try:
                    from . import review as review_mod
                    cands = json.loads(cand_file.read_text(encoding="utf-8"))
                    if isinstance(cands, list) and cands:
                        t_res = review_mod.tournament_review(self.providers(), cands)
                        out_p = self.ws / ".sciforge" / "audits" / "TOURNAMENT_RANKING.json"
                        out_p.parent.mkdir(parents=True, exist_ok=True)
                        out_p.write_text(json.dumps(t_res, indent=2, ensure_ascii=False), encoding="utf-8")
                        self.log.emit(pid, "tournament_ranked", {
                            "mode": t_res.get("mode"),
                            "kept": len(t_res.get("ranked") or []),
                            "merged": len(t_res.get("merged_clusters") or []),
                        })
                except Exception as exc:
                    self.log.emit(pid, "warn", {"code": "tournament_error", "detail": str(exc)[:200]})
        if pid == "16":
            try:
                from . import memory as mem_mod
                fw = mem_mod.export_run_flywheel(self.ws, self.ws / "output" / "FLYWHEEL_CASES.jsonl")
                self.log.emit("16", "flywheel_exported", {"records": fw.get("records", 0)})
            except Exception:
                pass
        nxt = self.graph.nxt(pid, self.routing())
        self.rs.update(phase=nxt or pid, last_boundary=pid,
                       next_action=(f"enter phase {nxt}" if nxt else "done"),
                       budget_snapshot={"wall": b.get("wall_clock_seconds"), "cost": b.get("api_cost_usd")},
                       verdict=v.v)
        if br:
            self.rs.status = "paused_blocked"
            self.rs.update(reason_code=br)
            self.log.emit(pid, "blocked", {"reason_code": br})
        elif pend:
            self.rs.status = "paused_checkpoint"
        elif nxt is None:
            self.rs.status = "completed"
            release_lock(self.ws)
            self._write_preprint()
        self.rs.write()
        if pid == "16" and underuse(self.budget) and any(
                e["kind"] == "phase_done" and e["payload"]["verdict"] in ("WARN", "FAIL")
                for e in self.log.replay()[-30:]):
            self.log.emit("16", "warn", {"code": "budget_underuse"})
        return {"committed": True, "next": nxt, "budget": b, "breach": br}

    # ---------------- dispatch ----------------
    def run_phase(self, pid: str) -> Verdict:
        ph = self.graph.phases[pid]
        self.rs.update(phase=pid)
        self.rs.data["phase_started_at"] = time.time()
        self.rs.write()
        self.log.emit(pid, "phase_entered", {"skill": ph.get("skill"), "mode": ph.get("mode")})

        # kernel-native phases handled internally
        if ph.get("kernel_native"):
            return self._native(pid, ph)

        retry = None
        if self.rs.data.get("host") in dispatch_mod.BG_HOSTS:
            retry = host_retry.pending_retry(self.log, pid)
        if retry is not None:
            if float(retry.get("not_before") or 0.0) > time.time():
                return Verdict(
                    "BLOCKED",
                    reason_code=f"host_retry_wait:{pid}",
                    notes=(f"retry {retry.get('retry_index')} for "
                           f"{retry.get('failure_class')} is waiting until "
                           f"{retry.get('not_before')}"),
                )
            ph = dict(ph)
            ph["_retry"] = retry
            ph["_repair_only"] = retry.get("failure_class") == "host_output_protocol"
            if ph["_repair_only"]:
                ph["model_tier"] = "FAST"
                ph["max_turns"] = 20

        # Routing-aware skip (orchestrator phase-mode table, v5.0): phases that
        # declare skip_on_route SKIP under that route — no dispatch, no gate
        # demand (theory-only legitimately never produces RESULT.json/STATUS.json).
        # 6a is MUST on theory-only (primary verification) and declares no skip.
        route = (self.routing() or {}).get("route")
        if route and route in ph.get("skip_on_route", []):
            self.log.emit(pid, "routed_skip", {"route": route})
            return Verdict("NOT_APPLICABLE", notes=f"phase {pid} N/A on {route} route")

        # Phase 14 (BUG-7 fix): native review runs ONLY when the kernel can
        # actually reach a model provider. A manual/codex host writes
        # REVIEW_STATE.json itself via the bundle protocol; forcing the native
        # panel under a key-less config produced REVIEW_FAILED + L10 loopbacks
        # that rewound the whole chain for no scientific reason.
        if pid == "14" and self.rs.data.get("host") != "manual":
            try:
                if not self.providers().host_mode:
                    return self._native_review()
            except Exception:
                pass  # unusable provider config => fall through to host dispatch

        b = self.budget
        reserved = reserve_breach(b, pid)
        if reserved:
            return Verdict("ERROR", reason_code=reserved,
                           notes=f"phase {pid} refused: final-phase budget reserve reached")
        # v1.7.1: ideation/toy phases receive the cross-run failure memory as
        # pointer hints (lessons were written since v1.4.0 but never consumed;
        # the sota driver and phase 2/6b now both read the same index).
        hints = None
        if pid in ("2", "6b"):
            try:
                from . import memory as mem_mod
                idx = mem_mod.default_index_path()
                if idx.exists():
                    hits = mem_mod.query(idx, self.rs.data.get("problem", ""),
                                         k=5, min_sim=0.12)
                    if hits:
                        hints = {"cross_run_priors": "; ".join(
                            f"[{h.get('run_id')}] {h['text'][:160]}" for h in hits)}
            except Exception:
                hints = None
        if pid == "2":
            mc_path = self.ws / ".sciforge" / "audits" / "META_CRITIQUE.json"
            if mc_path.is_file():
                hints = hints or {}
                hints["meta_critique"] = str(mc_path.relative_to(self.ws))
        if pid in ("6b", "6c") and self._claim_mode() == "sota":
            from . import sota
            if sota.load_target(self.ws) is None:
                return Verdict("ERROR", reason_code="sota_target_missing",
                               notes="claim_mode=sota requires .sciforge/verdicts/SOTA_TARGET.json")
            hints = hints or {}
            hints["sota_next_variants"] = json.dumps(sota.next_variants(
                self.ws, self.rs.data.get("problem", ""), k=3), ensure_ascii=False)
        if pid in ("6b", "6c"):
            arch_path = self.ws / ".sciforge" / "audits" / "CANDIDATE_ARCHIVE.json"
            if arch_path.is_file():
                try:
                    from .s2.archive import CandidateArchive
                    arch = CandidateArchive.load(self.ws)
                    pareto = [e["id"] for e in arch.pareto_frontier()[:3]]
                    _parent, insp = arch.sample_parent_and_inspiration()
                    if pareto or insp:
                        hints = hints or {}
                        if pareto:
                            hints["archive_pareto"] = ", ".join(pareto)
                        if insp:
                            hints["archive_inspiration"] = (
                                f"{insp['id']} (score={insp['score']}, bin={insp['behavior_bin']})"
                            )
                except Exception:
                    pass
        # Loop-backs must change state (Loop-Back discipline rule 2): a phase
        # re-entered by L2/L4/L6/L13 is told, in its own bundle, what the
        # previous attempt left behind — so "re-run the same input unchanged"
        # is visible to the host rather than silently possible.
        hints = self._loopback_reentry_hints(pid, hints)
        bundle = bundle_mod.build(self.ws, ph, b, inputs_hint=hints)
        host = self.rs.data.get("host", "manual")
        try:
            if host in dispatch_mod.BG_HOSTS:
                ph["_host"] = host
                return self._dispatch_host_bg(pid, ph, bundle)
            if host == "mock":
                return self._dispatch_mock(pid, ph, bundle)
            return self._dispatch_host_file(pid, bundle)  # manual: wait for done.json
        except DispatchError as e:
            self.log.emit(pid, "dispatch_error", {"error": str(e)})
            return Verdict("ERROR", notes=str(e))

    # --- host adapters (S08) ---
    # Agent-host phases are dispatched BACKGROUND (same discipline as full
    # experiments): a heavy phase (MCTS ideation) legitimately runs 1-2h; the
    # kernel must not block a foreground subprocess on it. Launch once, poll per
    # step; a dead kernel orphan-harms nothing (the host child survives and
    # a re-launched kernel adopts its result from the outfile).
    def _host_cmd(self, pid: str, ph: dict, bundle: Path | None = None) -> tuple[list[str], str, dict[str, str]]:
        prompt = self._phase_prompt(pid, ph, bundle=bundle)
        env = execution_mod.host_process_env(self.ws)
        env["PYTHONPATH"] = str(REPO_ROOT / "kernel")
        cmd, binname = dispatch_mod.build_host_cmd(
            pid,
            ph,
            prompt,
            self.ws,
            budget=self.budget,
            bundle=bundle,
            verdict_out=self._verdict_out_path(pid),
            env=env,
        )
        return cmd, binname, env

    def _verdict_out_path(self, pid: str) -> Path:
        return self.ws / ".sciforge" / "host" / f"phase_{pid.replace('.', '_')}.verdict_out.json"

    @staticmethod
    def _classify_host_error(raw: str) -> str:
        return verdict_io.classify_host_error(raw)

    def _dispatch_host_bg(self, pid, ph, bundle: Path) -> Verdict:
        hostdir = self.ws / ".sciforge" / "host"
        hostdir.mkdir(parents=True, exist_ok=True)
        job = hostdir / f"{pid}.job.json"
        outfile = hostdir / f"{pid}.out.json"
        vout = self._verdict_out_path(pid)
        if job.exists():
            try:
                meta = json.loads(job.read_text())
            except json.JSONDecodeError:
                job.unlink()
                return Verdict("ERROR", notes=f"corrupt job file for {pid}")
            alive = _child_alive(int(meta["pid"]))
            cap = int(os.environ.get("SCIFORGE_HOST_PHASE_TIMEOUT", "7200"))
            if alive and time.time() - meta.get("started_at", 0) > cap:
                try:
                    _kill_host_child(int(meta["pid"]))
                except ProcessLookupError:       # wrote an error line then hung)
                    pass
                job.unlink()
                self.log.emit(pid, "host_timeout", {"pid": meta["pid"], "cap_s": cap})
                return Verdict("ERROR", reason_code=f"host_timeout:{pid}",
                               notes=f"{meta.get('bin')} exceeded {cap}s on phase {pid}; killed")
            stalled, stall_reason = dispatch_mod.check_host_stall(meta, outfile, vout)
            if alive and stalled:
                try:
                    _kill_host_child(int(meta["pid"]))
                except ProcessLookupError:
                    pass
                job.unlink()
                self.log.emit(pid, "host_stall", {"pid": meta["pid"], "reason": stall_reason})
                return Verdict("ERROR", reason_code=f"host_stall:{pid}",
                               notes=f"{meta.get('bin')} stalled on phase {pid}: {stall_reason}")
            if alive:
                self.log.emit(pid, "host_running", {"pid": meta["pid"], "since": meta["started_at"]})
                return Verdict("BLOCKED", reason_code=f"await_host:{pid}",
                               notes=f"{meta.get('bin')} running (pid {meta['pid']})")
            # exited (or died) — collect the result
            job.unlink()
            raw = ""
            cost = 0.0
            missing_out = False
            try:
                raw = outfile.read_text()
                data = json.loads(_first_json(raw))
                if isinstance(data, dict):
                    if "result" in data:
                        result = data["result"] if data["result"] is not None else raw
                    elif "output" in data:
                        result = data["output"] if data["output"] is not None else raw
                    elif "message" in data:
                        result = data["message"] if data["message"] is not None else raw
                    else:
                        result = raw
                    cost = float(data.get("total_cost_usd") or data.get("cost_usd") or 0.0)
                else:
                    result = raw
            except FileNotFoundError:
                missing_out = True
                result = ""
            except json.JSONDecodeError:
                result, cost = verdict_io.strip_host_control_blocks(raw)[:4000], 0.0
            if isinstance(result, str):
                result = verdict_io.strip_host_control_blocks(result)
            if vout.is_file():
                try:
                    v_file = self._parse_verdict_json(vout.read_text(errors="replace"))
                finally:
                    vout.unlink(missing_ok=True)
                if v_file.v != "ERROR":
                    v_file.cost_usd = v_file.cost_usd or cost or None
                    self.log.emit(pid, "host_result", {
                        "source": "verdict_out_file",
                        "cost_usd": cost,
                        "verdict": v_file.v,
                    })
                    return v_file
            if missing_out:
                v = Verdict("ERROR", reason_code="host_no_output",
                            notes=f"{meta.get('bin')} died leaving no output")
                v._host_raw = raw
                return v
            v = self._parse_verdict_json(result)
            if v.v == "ERROR" and not v.reason_code:
                v.reason_code = self._classify_host_error(
                    f"{verdict_io.strip_host_control_blocks(raw)}\n{result}")
            v.cost_usd = v.cost_usd or cost or None
            v._host_raw = raw
            self.log.emit(pid, "host_result", {
                "raw": str(result)[:2000],
                "cost_usd": cost,
                "reason_code": v.reason_code,
            })
            return v
        cmd, binname, host_env = self._host_cmd(pid, ph, bundle=bundle)
        # claude absent -> fall back to manual bundle protocol (host answers done.json)
        import shutil as _sh
        if _sh.which(cmd[0]) is None:
            return self._dispatch_host_file(pid, bundle)
        if ph.get("_retry"):
            host_retry.mark_started(self.log, pid, int(ph["_retry"]["retry_seq"]))
        sandbox = execution_mod.host_sandbox_cmd(self.ws, env=host_env, host=binname)
        if sandbox:
            cmd = sandbox + cmd
        else:
            self.log.emit(pid, "host_isolation_degraded", {
                "host": binname,
                "reason": "no supported OS sandbox; global memory write isolation not enforced",
            })
        vout.unlink(missing_ok=True)
        try:
            if outfile.exists() and outfile.stat().st_size > 0:
                arch = hostdir / "archive"
                arch.mkdir(parents=True, exist_ok=True)
                os.replace(outfile, arch / f"{pid}.out.{int(time.time() * 1000)}.json")
        except OSError:
            pass
        with open(outfile, "wb") as of:
            proc = subprocess.Popen(cmd, stdout=of, stderr=subprocess.STDOUT,
                                    stdin=subprocess.DEVNULL, cwd=str(self.ws),
                                    env=host_env,
                                    start_new_session=True)
        job.write_text(json.dumps({"pid": proc.pid, "bin": binname,
                                   "started_at": time.time(), "phase": pid}))
        self.log.emit(pid, "host_dispatched", {"pid": proc.pid, "bin": binname})
        return Verdict("BLOCKED", reason_code=f"await_host:{pid}",
                       notes=f"{binname} dispatched for phase {pid}")

    def _dispatch_mock(self, pid, ph, bundle: Path) -> Verdict:
        """Scripted fake host (v1.7.3): no LLM, no subprocess, real state machine.

        The script file (``SCIFORGE_MOCK_SCRIPT`` or
        ``<ws>/.sciforge/host/mock_script.json``) maps a phase id to a response:

            {"verdict": "PASS", "artifacts": [...], "notes": "...",
             "cost_usd": 0.0, "reason_code": "",
             "files": {"relative/path": <str | dict | list>, ...},
             "remove": ["relative/path", ...]}

        A response may also be a LIST, consumed in order on repeated visits to
        the same phase (loopback re-entry). ``"*"`` is the fallback entry.
        Declared files are written BEFORE the boundary gates run, so the real
        gates validate real artifact shapes; nothing here bypasses a gate.
        """
        script_path = Path(os.environ.get(
            "SCIFORGE_MOCK_SCRIPT",
            self.ws / ".sciforge" / "host" / "mock_script.json"))
        try:
            script = json.loads(script_path.read_text())
        except FileNotFoundError:
            return Verdict("ERROR", notes=f"mock host script missing: {script_path}")
        except json.JSONDecodeError as e:
            return Verdict("ERROR", notes=f"mock host script invalid: {e}")
        entry = script.get(pid, script.get("*", {"verdict": "PASS"}))
        if isinstance(entry, list):
            visits = sum(1 for e in self.log.replay()
                         if e["kind"] == "mock_host_dispatched" and e["phase"] == pid)
            entry = entry[min(visits, len(entry) - 1)] if entry else {"verdict": "PASS"}
        if not isinstance(entry, dict):
            return Verdict("ERROR", notes=f"mock entry for phase {pid} is not an object")
        ws_root = self.ws.resolve()
        written, removed = [], []
        try:
            for rel, content in (entry.get("files") or {}).items():
                target = (self.ws / rel).resolve()
                target.relative_to(ws_root)  # path-escape guard
                target.parent.mkdir(parents=True, exist_ok=True)
                if isinstance(content, (dict, list)):
                    target.write_text(json.dumps(content, indent=2,
                                                  ensure_ascii=False))
                else:
                    target.write_text(str(content))
                written.append(rel)
            for rel in (entry.get("remove") or []):
                target = (self.ws / rel).resolve()
                target.relative_to(ws_root)
                if target.exists():
                    target.unlink()
                    removed.append(rel)
        except (ValueError, OSError) as e:
            return Verdict("ERROR", notes=f"mock host file error on phase {pid}: {e}")
        self.log.emit(pid, "mock_host_dispatched",
                      {"script": str(script_path), "files": written,
                       "removed": removed, "bundle": str(bundle)})
        v = Verdict(entry.get("verdict", "PASS"),
                    entry.get("artifacts", written),
                    entry.get("notes", ""), entry.get("cost_usd"),
                    entry.get("reason_code", ""))
        self.log.emit(pid, "mock_host_result", {"verdict": v.v})
        return v

    def _dispatch_host_file(self, pid, bundle: Path) -> Verdict:
        """manual/bundle protocol: kernel writes a request; the driving agent answers.

        Used when sciforge itself has no LLM (host agent drives via `sciforge step`).
        """
        req = self.ws / ".sciforge" / "host" / f"phase_{pid}.request.json"
        req.parent.mkdir(parents=True, exist_ok=True)
        req.write_text(json.dumps({"phase": pid, "bundle": str(bundle),
                                   "respond_by": f".sciforge/host/phase_{pid}.done.json",
                                   "contract": "write the verdict JSON object there, then `sciforge step`"},
                                  indent=2))
        done = self.ws / ".sciforge" / "host" / f"phase_{pid}.done.json"
        if done.exists():
            try:
                v = self._parse_verdict_json(done.read_text())
                done.unlink()
                self.log.emit(pid, "host_result", {"from": "done.json", "verdict": v.v})
                return v
            except Exception as e:
                return Verdict("ERROR", notes=f"done.json unparseable: {e}")
        return Verdict("BLOCKED", reason_code=f"await_host:{pid}",
                       notes=f"host must answer {done.relative_to(self.ws)} per bundle {bundle.relative_to(self.ws)}")

    def _claim_mode(self) -> str:
        return str(self._run_flags().get("claim_mode") or "attribution")

    def _sota_iteration_decision(self, pid: str) -> dict | None:
        """Record one evidence-backed SOTA iteration and decide 6c flow."""
        if pid != "6c" or self._claim_mode() != "sota":
            return None
        from . import sota
        path = self.ws / sota.ITERATION_REL
        if not path.is_file():
            return {"action": "exhausted", "id": "SOTA-ITER",
                    "reason_code": "sota_iteration_missing"}
        artifact_sha = hashlib.sha256(path.read_bytes()).hexdigest()
        previous = [
            e for e in self.log.replay()
            if e.get("kind") == "sota_iteration_recorded"
            and (e.get("payload") or {}).get("artifact_sha256") == artifact_sha
        ]
        state = sota.load_state(self.ws)
        if previous and state.get("status") == "open":
            return {"action": "exhausted", "id": "SOTA-ITER",
                    "reason_code": "sota_iteration_repeated"}
        if not previous:
            try:
                rec = sota.record_validated_iteration(self.ws)
            except Exception as exc:
                return {"action": "exhausted", "id": "SOTA-ITER",
                        "reason_code": "sota_iteration_invalid",
                        "notes": str(exc)[:400]}
            self.log.emit(pid, "sota_iteration_recorded", {
                "artifact_sha256": artifact_sha,
                "variant": rec.get("variant"),
                "headline": rec.get("headline"),
                "promoted": rec.get("promoted"),
                "state_status": sota.load_state(self.ws).get("status"),
            })
            state = sota.load_state(self.ws)
        if state.get("status") == "open":
            self.log.emit(pid, "loopback", {
                "id": "SOTA-ITER", "target": "6b", "class": "SOTA",
            })
            return {"action": "loopback", "id": "SOTA-ITER", "target": "6b"}
        if not state.get("best"):
            return {"action": "exhausted", "id": "SOTA-ITER",
                    "reason_code": "sota_no_promotion"}
        return {"action": "none"}

    def _phase_prompt(self, pid, ph, bundle: Path | None = None) -> str:
        b = bundle if bundle is not None else bundle_mod.build(self.ws, ph, self.budget)
        vout_rel = f".sciforge/host/phase_{pid.replace('.', '_')}.verdict_out.json"
        prompt = (f"You are executing SciForge-OSS pipeline phase {pid} ({ph['name']}) "
                  f"as the host agent. Follow the pointer-load bundle EXACTLY; read "
                  f"{b} first. Repo root: {REPO_ROOT}. Workspace: {self.ws}. "
                  f"Write all scratch/temp/output files strictly inside {self.ws} "
                  f"(never create files inside {REPO_ROOT}). "
                  f"Before finishing, write the single JSON verdict object to {vout_rel} "
                  f"AND emit ONLY that JSON verdict object as your FINAL message.")
        if ph.get("_retry"):
            prompt += host_retry.repair_instruction(ph["_retry"])
        return prompt

    @staticmethod
    def _parse_verdict_json(raw: str) -> Verdict:
        d = verdict_io.parse_verdict_dict(raw)
        if d is not None:
            return Verdict(d.get("verdict", "PASS"), d.get("artifacts", []),
                           d.get("notes", ""), d.get("cost_usd"))
        return Verdict("ERROR", notes=f"no verdict JSON in host output: {raw[:200]}")

    # ---------------- checkpoints & kill ----------------
    def _run_flags(self) -> dict:
        """Run-level flags from the authoritative run_started event.

        v1.7.4 (defect: self-approval): these flags used to be read from
        RUNSTATE.json, a plain writable snapshot — flipping
        `flags.human_skip=true` there silently cleared both non-negotiable
        human checkpoints. The trust source is now the FIRST `run_started`
        event in the append-only log (emitted by start()), which a later
        forged duplicate cannot override.

        Backward compatibility is deliberately conservative: a legacy run
        whose run_started predates the flags field (or has no flags object)
        yields {} — i.e. human_skip/test_mode are FALSE and a human must
        approve. An old run may wait once more; it can never be auto-cleared.
        """
        for ev in self.log.replay():
            if ev.get("kind") == "run_started":
                payload = ev.get("payload") or {}
                flags = payload.get("flags")
                return flags if isinstance(flags, dict) else {}
        return {}

    def _checkpoint_satisfied(self, ck: str, pid: str) -> bool:
        # Defense in depth: a broken hash chain means the approval evidence
        # itself cannot be trusted, so no checkpoint is satisfied.
        if not self.log.verify_chain().get("ok", True):
            return False
        flags = self._run_flags()
        log = self.appr.log
        # approved or logged-skip for THIS checkpoint?
        text = log.read_text() if log.exists() else ""
        if (f"checkpoint={ck} decision=APPROVE" in text or
                f"checkpoint={ck} human_skip=True" in text or
                f"checkpoint={ck} test_mode_bypass=True" in text):
            return True
        # v1.7.3 fix (found by the mock-host e2e harness): these are RUN-level
        # flags. The old code consulted them only while no approval log existed,
        # so the SECOND checkpoint (method-approval) blocked a human_skip run
        # after the first checkpoint (idea-pick) had written its skip line.
        # v1.7.4: the flags come from the run_started event, not RUNSTATE.
        if flags.get("human_skip") is True:
            self.appr.skipped("human_skip", ck, pid, self.rs)
            return True
        if flags.get("test_mode") is True:
            # bypass, not skip: agent does the guarded work, approval deferred
            self.appr.skipped("test_mode_bypass", ck, pid, self.rs)
            self.rs.data["production_ready"] = False
            return True
        return False

    def _checkpoint_payload(self, ck, pid) -> dict:
        """Summarize what the human is deciding (idea pick / method approval)."""
        out = {"checkpoint": ck, "phase": pid}
        rl = self.ws / ".sciforge" / "refine-logs"
        if ck == "idea-pick":
            fp = rl / "FINAL_PROPOSAL.md"
            cand = rl / "IDEA_CANDIDATES.md"
            out["digest"] = _tail(fp if fp.exists() else cand, 2000)
        elif ck == "method-approval":
            mr = self.ws / "methods" / "METHOD_REGISTRY.md"
            out["digest"] = _tail(mr, 2000) if mr.exists() else "(registry not yet written)"
        return out

    def kill_checkpoint(self, pid: str, kill_payload: dict) -> Verdict:
        """v5.3 KILL human checkpoint, default ON (unless flags delegate).

        v1.7.4: `human_skip` is read from the run_started event, same trust
        source as _checkpoint_satisfied, so editing RUNSTATE cannot delegate
        this checkpoint either.
        """
        if self.log.path.exists() and not self.log.verify_chain().get("ok", True):
            return Verdict("BLOCKED", reason_code="event_chain_broken",
                           notes="cannot honor kill checkpoint on broken event chain")
        flags = self._run_flags()
        ck = "kill-confirmation"
        if flags.get("human_skip") is True or os.environ.get("SCIFORGE_KILL_CHECKPOINT") == "0":
            self.appr.skipped("human_skip", ck, pid, self.rs)
            return Verdict("PASS", notes="kill checkpoint delegated")
        # Read ONLY the verified approval log (unbacked lines are dropped)
        # and ensure there is no still-open request epoch for `ck`.
        text = self.appr.log.read_text() if self.appr.log.exists() else ""
        if f"checkpoint={ck} decision=APPROVE" in text and not self.appr.has_pending(ck):
            return Verdict("PASS", notes="kill confirmed")
        if not self.appr.has_pending(ck):
            self.appr.request(ck, pid, {"kill_argument": kill_payload}, self.rs)
        return Verdict("BLOCKED", reason_code="kill_checkpoint", notes="awaiting KILL confirmation")

    # ---------------- loopbacks (mechanical enforcement of the phasegraph's
    # declared `loopback` / `loopback_alt` blocks) ----------------
    #
    # The orchestrator contract's L1-L13 registry is the definition; this engine
    # is the enforcement. A block WITHOUT `condition` fires on any FAIL/WARN
    # verdict — that is L1, L3, L5, L7, L8, L10 and L12. A block WITH `condition`
    # is gated on a mechanical predicate over workspace artifacts or the event
    # log, so its trigger is the contract's own wording rather than "any
    # failure": L2 (FALSIFIED), L4 (hash-lock mismatch), L6 (TIMEOUT/ERROR),
    # L11 (kill-argument holds) and L13 (3 non-substantive review rounds).
    #
    # Two budget regimes (see the phasegraph's loopback_budget_ownership
    # invariant): PRIVATE counters for every loop-back except those declaring
    # `shared: "ba"` (L7, L11), which draw on the ONE globally shared BA pool in
    # RUN_BUDGET.json — contract hard rule 4 forbids 2 rounds each.
    def _declared_loopbacks(self, pid: str) -> list[dict]:
        """Every loop-back block declared on a phase. Condition-gated blocks
        first (their predicate is authoritative), then the primary block.
        `loopback` (singular) stays the primary key because rep.compile_rep
        reads it to declare the phase's REP fallback.

        Deliberately NOT read here: the `ba` sub-block nested inside L10's
        `loopback`. It is REP declaration only (rep.compile_rep consumes it to
        emit REP.json fallbacks[14].ba); L11 is enforced through its own
        top-level `loopback_alt` block, so the nested one is never a second
        definition the engine could fire. The two are pinned equal by
        tests/test_loopback_l11_ba_idea_rebirth.py."""
        ph = self.graph.phases[pid]
        out: list[dict] = []
        for extra in ph.get("loopback_alt") or []:
            if isinstance(extra, dict) and extra.get("id"):
                out.append(extra)
        primary = ph.get("loopback")
        if isinstance(primary, dict) and primary.get("id"):
            out.append(primary)
        return out

    def _loopback_rounds(self, lid: str, klass: str = "") -> int:
        """Rounds already spent by one loop-back, counted from the event log —
        never from process memory, so a crash cannot reset a cap (same rule as
        _round_count / _gate_retry_count). L6 keeps one counter per failure
        class ("1 each" for TIMEOUT and ERROR), so a timeout retry does not
        consume the error retry's budget or vice versa."""
        n = 0
        for e in self.log.replay():
            if e["kind"] != "loopback" or e["payload"].get("id") != lid:
                continue
            if klass and e["payload"].get("class") != klass:
                continue
            n += 1
        return n

    @staticmethod
    def _budget_cap(lb: dict, klass: str = "") -> int:
        """A loop-back's remaining budget for one failure class. -1 = unbounded
        (L12: "until the page limit is met"). A dict budget is per class."""
        budget = lb.get("budget", -1)
        if isinstance(budget, dict):
            try:
                return int(budget.get(klass, -1))
            except (TypeError, ValueError):
                return -1
        try:
            return int(budget)
        except (TypeError, ValueError):
            return -1

    # ---- the globally shared BA pool (contract hard rule 4) ----
    # "BA budget is globally shared: the three BA trigger points L7/L9/L11 share
    #  a total budget of <=2 rounds (accounted in ba_rounds_used/ba_rounds_max of
    #  .sciforge/verdicts/RUN_BUDGET.json) — not 2 rounds each — preventing three
    #  BAs from stacking into 6 idle rounds."  So a BA loop-back's budget is not
    #  its own event-log counter: it is the ledger, which every BA trigger point
    #  reads and writes. That is what makes one BA's consumption visible to the
    #  others (and why L2/L4/L6/L13's private counters must never touch it).
    def _ba_budget(self) -> dict:
        """The shared BA ledger. `readable: False` means the run carries no
        usable ba_rounds_used/ba_rounds_max, so the budget CANNOT be evaluated —
        callers must then refuse to fire rather than assume a free round."""
        p = self.ws / ".sciforge" / "verdicts" / "RUN_BUDGET.json"
        try:
            d = json.loads(p.read_text())
        except (json.JSONDecodeError, OSError):
            return {"readable": False, "used": 0, "max": 0}
        if not isinstance(d, dict) or "ba_rounds_used" not in d:
            return {"readable": False, "used": 0, "max": 0}
        try:
            used = int(d.get("ba_rounds_used", 0))
            mx = int(d.get("ba_rounds_max", 0))
        except (TypeError, ValueError):
            return {"readable": False, "used": 0, "max": 0}
        return {"readable": True, "used": max(0, used), "max": max(0, mx)}

    def _spend_ba_round(self, pid: str, lid: str) -> bool:
        """Charge one round to the shared BA ledger through the ledger's own
        writer (approvals.accrue), so the number every BA trigger point reads is
        the number this one spent. Called BEFORE the `loopback` event is emitted,
        so the ledger and the event log can never disagree.

        False when the round could not be recorded: the loop-back then does not
        fire, because an unrecorded round is an uncapped one."""
        try:
            after = accrue(self.ws, phase=pid, ba=True)
        except Exception:
            after = {}
        if not isinstance(after, dict) or "ba_rounds_used" not in after:
            self.log.emit(pid, "ba_round_not_recorded",
                          {"id": lid, "shared": "ba",
                           "note": "RUN_BUDGET.json could not be updated; the "
                                   "shared BA round is NOT spent and the "
                                   "loop-back does not fire"})
            return False
        return True

    def _fire_ba_loopback(self, pid: str, lb: dict, v: Verdict, probe: dict) -> dict:
        """Fire a `shared: "ba"` loop-back (L7, L11): budget-gate on the shared
        pool, spend a round, then record the firing."""
        lid = lb["id"]
        ba = self._ba_budget()
        if not ba["readable"]:
            self.log.emit(pid, "loopback_budget_unreadable",
                          {"id": lid, "shared": "ba",
                           "note": "RUN_BUDGET.json carries no readable "
                                   "ba_rounds_used/ba_rounds_max, so the shared "
                                   "BA budget cannot be evaluated; the loop-back "
                                   "does not fire and the run is not blocked"})
            return {"action": "none"}
        if ba["used"] >= ba["max"]:
            # Contract exhaustion exit for every BA trigger point: BLOCKED +
            # BA_EXHAUSTED. It names the POOL, not the trigger that spent it.
            self.log.emit(pid, "loopback_exhausted",
                          {"id": lid, "used": ba["used"], "budget": ba["max"],
                           "shared": "ba"})
            return {"action": "exhausted", "id": lid,
                    "reason_code": "ba_exhausted", "target": None}
        if not self._spend_ba_round(pid, lid):
            return {"action": "none"}
        probe = dict(probe)
        probe["shared"] = "ba"
        probe["ba_rounds_used"] = ba["used"] + 1
        probe["ba_rounds_max"] = ba["max"]
        res = self._fire_loopback(pid, lb, v, probe, ba["used"], ba["max"])
        if res.get("action") == "loopback":
            res["kill_path"] = bool(lb.get("kill_path", True))
        return res

    # ---- L9 BA fallback (Phase 8 -> Phase 2 when L9 retries exhausted) ----
    def _l9_ba_decision(self, pid: str, v: Verdict) -> dict | None:
        if v.v not in ("FAIL", "BLOCKED", "WARN"):
            return None
        if self._loopback_rounds("L9") < 3:
            return None
        return {
            "fire": True,
            "class": "",
            "trigger": "l9_exhausted_ba",
            "note": "L9 derivation retries (3 rounds) exhausted; routing to BA idea rebirth at phase 2",
        }

    # ---- L2: idea elimination at Phase 2.5 (trigger FALSIFIED) ----
    def _falsification_record(self) -> tuple[str, dict]:
        """The machine-readable falsification verdict and its record.

        adversarial-falsification SKILL.md emits SURVIVE / WEAKENED / FALSIFIED
        per idea; the kernel-visible form is FALSIFICATION_RECORD.json
        (`overall_outcome`, with the per-idea `overall_verdict` as the alias the
        skill's Output section uses). ("", {}) when no such record exists — an
        absent record is NOT evidence of FALSIFIED, so L1 (WEAKENED) keeps
        owning the phase's undifferentiated failures exactly as before.
        """
        for rel in FALSIFICATION_RECORD_RELS:
            p = self.ws / rel
            if not p.exists():
                continue
            try:
                d = json.loads(p.read_text())
            except (json.JSONDecodeError, OSError):
                return "", {}
            if isinstance(d, dict):
                out = str(d.get("overall_outcome")
                          or d.get("overall_verdict") or "").strip().upper()
                return out, d
        return "", {}

    def _l2_idea_id(self, rec: dict) -> str:
        """Which idea was eliminated. The falsification record carries it per
        idea (`idea_id`); fall back to the selected proposal, then to a digest
        of the record itself so two different eliminations never collapse onto
        one id (a collision would look like a spent per-idea budget)."""
        for key in ("idea_id", "id", "idea"):
            val = str(rec.get(key) or "").strip()
            if val:
                return val
        try:
            prop = json.loads((self.ws / ".sciforge" / "refine-logs" /
                               "FINAL_PROPOSAL.json").read_text())
            if isinstance(prop, dict):
                val = str(prop.get("idea_id") or prop.get("id") or "").strip()
                if val:
                    return val
        except (json.JSONDecodeError, OSError):
            pass
        blob = json.dumps(rec, sort_keys=True, ensure_ascii=False)
        return "idea_" + hashlib.sha256(blob.encode("utf-8")).hexdigest()[:12]

    def _load_failed_ideas(self) -> tuple[list[dict], bool]:
        """refine-logs/failed_ideas.json as a list of records, plus whether the
        file on disk was unreadable.

        idea-discovery SKILL.md §Anti-Repetition Memory specifies a bare list of
        {id, description, reason}; an {"failed_ideas": [...]} envelope is
        accepted too rather than silently dropping the corpus. An unreadable
        file is reported, never silently replaced: the corpus is the
        anti-repetition memory and losing it would let a killed idea be
        regenerated."""
        p = self.ws / FAILED_IDEAS_REL
        try:
            d = json.loads(p.read_text())
        except FileNotFoundError:
            return [], False
        except (json.JSONDecodeError, OSError):
            return [], True
        if isinstance(d, list):
            return [x for x in d if isinstance(x, dict)], False
        if isinstance(d, dict):
            for key in ("failed_ideas", "ideas"):
                arr = d.get(key)
                if isinstance(arr, list):
                    return [x for x in arr if isinstance(x, dict)], False
        return [], True

    def _record_failed_idea(self, idea_id: str, reason: str,
                            description: str = "") -> dict:
        """L2's action: append the elimination to failed_ideas.json —
        idempotent, deduplicated by id (idea-discovery SKILL.md v3.1)."""
        ideas, unreadable = self._load_failed_ideas()
        if any(str(x.get("id")) == idea_id for x in ideas):
            return {"recorded": False, "duplicate": True, "n": len(ideas)}
        ideas.append({"id": idea_id, "description": str(description)[:400],
                      "reason": str(reason)[:400], "phase": "2.5",
                      "loopback": "L2", "ts": time.time()})
        p = self.ws / FAILED_IDEAS_REL
        p.parent.mkdir(parents=True, exist_ok=True)
        if unreadable:
            # Never silently drop the anti-repetition corpus: preserve the
            # unreadable bytes beside it and start a fresh, valid list.
            keep = p.with_suffix(f".json.corrupt-{int(time.time())}")
            try:
                os.replace(p, keep)
            except OSError:
                pass
        tmp = p.with_suffix(".json.tmp")
        tmp.write_text(json.dumps(ideas, indent=2, ensure_ascii=False))
        tmp.replace(p)
        return {"recorded": True, "duplicate": False, "n": len(ideas),
                "preserved_corrupt": unreadable}

    def _l2_same_attempt(self, idea_id: str, pid: str) -> bool:
        """True when the recorded elimination of `idea_id` is still the CURRENT
        boundary attempt — no boundary for `pid` has committed since it was
        written. Read from the event log, so the answer survives a crash.

        Without this, a boundary gate that rejects phase 2.5 would re-dispatch
        the phase with the same FALSIFIED record, and the second visit would
        look like a second elimination of the same idea — spending its single
        per-idea budget on a technicality and blocking the run."""
        record_seq = None
        for e in self.log.replay():
            if e["kind"] == "loopback" and (e["payload"] or {}).get("idea_id") == idea_id:
                record_seq = e["seq"]
        if record_seq is None:
            return False
        for e in self.log.replay():
            if (e["kind"] == "boundary_committed"
                    and (e["payload"] or {}).get("phase") == pid
                    and e["seq"] > record_seq):
                return False
        return True

    def _idea_pool(self) -> dict:
        """The candidate pool, so "all candidates eliminated" is a count and not
        a feeling. idea-dag-schema.md §2 makes IDEA_DAG.json the machine-readable
        pool (nodes = ideas); IDEA_CANDIDATES.md is the human-readable fallback
        (ids are parsed out of it). A node counts as eliminated when its id is in
        failed_ideas.json or the DAG already pruned it."""
        ids: list[str] = []
        pruned: set[str] = set()
        dag_p = self.ws / IDEA_DAG_REL
        if dag_p.exists():
            try:
                dag = json.loads(dag_p.read_text())
                dag = dag.get("idea_dag") if isinstance(dag, dict) else dag
                if isinstance(dag, dict):
                    for node in dag.get("nodes") or []:
                        if isinstance(node, dict) and str(node.get("id") or "").strip():
                            nid = str(node["id"]).strip()
                            ids.append(nid)
                            if str(node.get("state") or "").lower() == "pruned":
                                pruned.add(nid)
                    for nid in dag.get("pruned_ids") or []:
                        pruned.add(str(nid))
            except (json.JSONDecodeError, OSError, AttributeError):
                ids, pruned = [], set()
        if not ids:
            cand_p = self.ws / IDEA_CANDIDATES_REL
            if cand_p.exists():
                try:
                    ids = re.findall(r"\b(?:IDEA-|idea_)\d+\b",
                                     cand_p.read_text(errors="replace"))
                except OSError:
                    ids = []
        failed = {str(x.get("id")) for x in self._load_failed_ideas()[0]}
        eliminated = [i for i in ids if i in failed or i in pruned]
        return {"readable": bool(ids), "total": len(ids),
                "eliminated": len(eliminated), "remaining": len(ids) - len(eliminated)}

    def _l2_decision(self, pid: str, v: Verdict) -> dict | None:
        """L2's predicate + action. None = the trigger does not hold.

        Fires when the phase failed AND the machine record says FALSIFIED. A
        PASS at 2.5 means this candidate survived the round; a stale FALSIFIED
        record from an earlier candidate must not be replayed as a new
        elimination (that would spend a per-idea budget twice)."""
        if v.v not in ("FAIL", "WARN"):
            return None
        outcome, rec = self._falsification_record()
        if outcome != "FALSIFIED":
            return None
        idea_id = self._l2_idea_id(rec)
        res = self._record_failed_idea(
            idea_id, reason=str(v.notes or v.reason_code or "FALSIFIED at phase 2.5")[:400],
            description=str(rec.get("idea_title") or rec.get("description")
                            or rec.get("remaining_risk") or "")[:400])
        # The pool is counted AFTER the record lands, so the snapshot is the
        # state the next candidate's evaluation will actually see.
        pool = self._idea_pool()
        if res["duplicate"]:
            # "1 per idea": a SECOND elimination of this idea is the deadloop
            # L2 exists to stop — unless the phase is merely being retried. A
            # rejected boundary gate re-dispatches 2.5 with the same artifacts,
            # and that is one elimination attempt, not two.
            if self._l2_same_attempt(idea_id, pid):
                pool = self._idea_pool()
                return {"fire": False, "action": "continue", "idea_id": idea_id,
                        "pool": pool, "recorded": False,
                        "note": ("elimination already recorded and the 2.5 "
                                 "boundary has not committed since — this is a "
                                 "retry of the same attempt, not a new one")}
            return {"fire": False, "action": "exhausted", "class": idea_id,
                    "reason_code": "l2_idea_budget_exhausted",
                    "idea_id": idea_id, "pool": pool, "recorded": False,
                    "note": f"idea {idea_id} was already eliminated in "
                            f"{FAILED_IDEAS_REL} (budget is 1 per idea)"}
        if pool["readable"] and pool["remaining"] <= 0:
            # Exhaustion exit: every candidate is now eliminated.
            return {"fire": False, "action": "exhausted",
                    "reason_code": "l2_all_candidates_eliminated",
                    "idea_id": idea_id, "pool": pool, "recorded": True,
                    "note": "all candidates eliminated; no idea left to evaluate"}
        note = "elimination recorded; the next candidate is evaluated (L2 has no re-entry target)"
        if not pool["readable"]:
            note += (f"; the candidate pool is not machine-readable (no "
                     f"{IDEA_DAG_REL} / {IDEA_CANDIDATES_REL}), so 'all candidates "
                     f"eliminated' could not be counted for this elimination")
        return {"fire": False, "action": "continue", "idea_id": idea_id,
                "pool": pool, "recorded": True, "note": note}

    # ---- L4: method-registry hash lock at Phase 5 ----
    def _registry_lock_state(self) -> dict:
        """L4's trigger: does REGISTRY_HASH.txt still match what it locks?

        method-registry SKILL.md §"Hash Lock Mechanism": the lock is the SHA256
        of the locked Section 3 of methods/METHOD_REGISTRY.md; any edit changes
        it and downstream must BLOCK until re-approval. Neither the phase-5
        `hash` gate (file shape only) nor gate_all.py's registry_hash gate (file
        shape only) compares the two, so post-lock drift was structurally
        undetectable — this is that comparison.

        Both writer conventions are accepted, because both exist in the wild:
        the whole registry file (what the mock-host e2e harness and the
        METHOD_REGISTRY.md-as-locked form produce) and the Section-3 slice alone
        (what the skill's Step 7 text describes). A match on either means no
        drift; anything else is a mismatch.

        state: match | mismatch | no_lock | no_registry | lock_malformed
        """
        lp = None
        for rel in REGISTRY_LOCK_RELS:
            p = self.ws / rel
            if p.exists():
                lp = p
                break
        if lp is None:
            return {"state": "no_lock", "locked": "", "actual": ""}
        try:
            locked = lp.read_text().strip()
        except OSError:
            return {"state": "lock_unreadable", "locked": "", "actual": ""}
        if not re.fullmatch(r"[0-9a-f]{64}", locked):
            # BLOCKED: <reason> refusal form or garbage — the phase-5 `hash`
            # gate owns that verdict, L4 must not fire on it.
            return {"state": "lock_malformed", "locked": locked[:64], "actual": ""}
        doc = self.ws / REGISTRY_DOC_REL
        if not doc.exists():
            return {"state": "no_registry", "locked": locked, "actual": ""}
        try:
            text = doc.read_text(errors="replace")
        except OSError:
            return {"state": "no_registry", "locked": locked, "actual": ""}
        whole = hashlib.sha256(text.encode("utf-8")).hexdigest()
        section3 = self._section3_sha(text)
        if locked == whole or (section3 and locked == section3):
            return {"state": "match", "locked": locked, "actual": whole,
                    "lock_path": str(lp.relative_to(self.ws))}
        return {"state": "mismatch", "locked": locked, "actual": whole,
                "section3_sha": section3,
                "lock_path": str(lp.relative_to(self.ws))}

    @staticmethod
    def _section3_sha(text: str) -> str:
        """SHA256 of the registry's locked section: "## 3." up to the next "## ".
        Both spellings in the wild are accepted — the skill's own template writes
        "## 3. Method Selection (LOCKED — hash target)" while runs (and the
        mock-host e2e harness) write "## Section 3 — ...". Empty string when the
        section cannot be located: it then never matches, so an unparseable
        registry can only produce a mismatch via the whole-file digest, never a
        false match."""
        head = re.compile(r"^##\s+(?:3[.\s]|Section\s+3\b)", re.M)
        m = head.search(text)
        if not m:
            return ""
        rest = text[m.start():]
        after = m.end() - m.start()
        nxt = re.search(r"^##\s+(?!(?:3[.\s]|Section\s+3\b))\S", rest[after:], re.M)
        body = rest[:after + nxt.start()] if nxt else rest
        return hashlib.sha256(body.encode("utf-8")).hexdigest()

    def _l4_decision(self, pid: str, v: Verdict) -> dict | None:
        """L4's predicate. Fires on any committable verdict: a drifted hash lock
        is a structural fact about the artifact, not a verdict class, and the
        phase-5 boundary cannot legitimately commit a registry that no longer
        matches its own pre-registration."""
        if v.v in ("BLOCKED", "ERROR", "NOT_APPLICABLE"):
            return None
        st = self._registry_lock_state()
        if st["state"] != "mismatch":
            return None
        return {"fire": True, "class": "", "trigger": "hash_lock_mismatch",
                "lock": st, "note": (f"{st['lock_path']} no longer matches "
                                     f"{REGISTRY_DOC_REL}; rebuild the registry "
                                     f"and re-lock")}

    # ---- L6: toy experiment TIMEOUT/ERROR at Phase 6b ----
    def _experiment_status(self, pid: str) -> str:
        """The experiment record's own status word (RESULT.json `status`). The
        host's verdict alone cannot separate a crashed run from a genuinely
        negative one; the record can."""
        root = self.ws / "experiments"
        if not root.exists():
            return ""
        try:
            cands = sorted(root.glob("**/RESULT.json"))
        except OSError:
            return ""
        toy = [p for p in cands if "toy" in str(p).lower()]
        for p in toy + [c for c in cands if c not in toy]:
            try:
                st = str(json.loads(p.read_text()).get("status") or "").strip().upper()
            except (json.JSONDecodeError, OSError):
                continue
            if st:
                return st
        return ""

    def _l6_decision(self, pid: str, v: Verdict) -> dict | None:
        """L6's predicate + failure class.

        TIMEOUT: the host adapter's own `host_timeout:<pid>` reason_code, or a
        record whose status word is TIMEOUT.
        ERROR:  a record whose status word is ERROR, or an ERROR verdict with
                 neither of the above.
        A FAIL/WARN whose record says TIMEOUT/ERROR belongs to L6, not L5: L5 is
        scoped to "significantly negative and reproducible on >= 2 seeds", which
        a crashed or errored run is not. A PASS is never a failure — the host
        asserting success outranks a stale record left by an earlier attempt.
        """
        if v.v in ("PASS", "NOT_APPLICABLE", "BLOCKED"):
            return None
        rc = str(v.reason_code or "")
        if rc.startswith("host_timeout"):
            return {"fire": True, "class": "TIMEOUT", "trigger": "TIMEOUT",
                    "note": f"host adapter reported {rc}"}
        st = self._experiment_status(pid)
        if st in ("TIMEOUT", "ERROR"):
            return {"fire": True, "class": st, "trigger": st,
                    "note": f"experiment record status = {st}"}
        if v.v == "ERROR":
            return {"fire": True, "class": "ERROR", "trigger": "ERROR",
                    "note": str(v.notes or v.reason_code or "phase error")[:200]}
        return None

    # ---- L11: kill-argument holds at Phase 14 (BA idea rebirth) ----
    def _kill_argument_state(self) -> dict:
        """The machine-readable kill-argument verdict, and whether it HOLDS.

        MECHANICAL CRITERION (kill-argument SKILL.md's Verdict Mapping table):
        the argument holds iff
          (a) the registered `.sciforge/verdicts/KILL_ARGUMENT.json` verdict is
              FAIL or WARN — the mapping's two "the defense did not survive"
              rows (FAIL = >=1 still_unresolved at critical; WARN = >=1
              still_unresolved at major/minor, or >=1 partially_answered at
              critical, or >=2 partially_answered at major; PASS requires
              still_unresolved == 0); AND
          (b) at least one UNRESOLVED point is evidenced, in either machine form
              the schema carries: details.counts.still_unresolved >= 1, or any
              details.decomposed_points[].verdict == "still_unresolved".
        (b) is not redundant: a FAIL/WARN verdict with no unresolved point
        anywhere contradicts the mapping table that produced it, so the artifact
        is internally inconsistent and the criterion is UNDECIDABLE rather than
        satisfied — an unprovable kill is not a kill.

        States: holds | refuted | undecidable. Absent or unreadable file =>
        undecidable, reported as such in the event log: an absent artifact is
        not evidence that the kill argument holds, which is the same honesty
        rule L2 applies to an unreadable candidate pool. verdict PASS /
        NOT_APPLICABLE / BLOCKED / ERROR => refuted/not applicable (no fire):
        BLOCKED is "paper did not compile" and ERROR is "the reviewer call
        failed", neither of which is a finding against the idea.
        """
        p = self.ws / KILL_ARGUMENT_REL
        if not p.exists():
            return {"state": "undecidable", "why": f"{KILL_ARGUMENT_REL} absent",
                    "verdict": "", "unresolved": 0}
        try:
            d = json.loads(p.read_text())
        except (json.JSONDecodeError, OSError):
            return {"state": "undecidable",
                    "why": f"{KILL_ARGUMENT_REL} unreadable",
                    "verdict": "", "unresolved": 0}
        if not isinstance(d, dict):
            return {"state": "undecidable",
                    "why": f"{KILL_ARGUMENT_REL} is not an object",
                    "verdict": "", "unresolved": 0}
        verdict = str(d.get("verdict") or "").strip().upper()
        details = d.get("details") if isinstance(d.get("details"), dict) else {}
        counts = details.get("counts") if isinstance(details.get("counts"), dict) else {}
        unresolved = 0
        try:
            unresolved = int(counts.get("still_unresolved", 0) or 0)
        except (TypeError, ValueError):
            unresolved = 0
        points = [x for x in (details.get("decomposed_points") or [])
                  if isinstance(x, dict)]
        unresolved_points = [str(x.get("id") or "?") for x in points
                             if str(x.get("verdict") or "").strip().lower()
                             == "still_unresolved"]
        if unresolved <= 0:
            unresolved = len(unresolved_points)
        if not verdict:
            return {"state": "undecidable",
                    "why": f"{KILL_ARGUMENT_REL} carries no verdict field",
                    "verdict": "", "unresolved": unresolved}
        if verdict not in ("FAIL", "WARN"):
            return {"state": "refuted", "why": f"kill-argument verdict {verdict}",
                    "verdict": verdict, "unresolved": unresolved}
        if unresolved < 1:
            return {"state": "undecidable",
                    "why": (f"verdict {verdict} but no still_unresolved point in "
                            f"counts or decomposed_points — the artifact "
                            f"contradicts the verdict mapping that produced it"),
                    "verdict": verdict, "unresolved": 0}
        return {"state": "holds",
                "why": (f"kill-argument verdict {verdict} with {unresolved} "
                        f"still_unresolved point(s)"),
                "verdict": verdict, "unresolved": unresolved,
                "reason_code": str(d.get("reason_code") or "")}

    def _l11_decision(self, pid: str, v: Verdict) -> dict | None:
        """L11's predicate: the kill-argument review says the argument holds, so
        the idea is reborn at phase 2 (BA) instead of being reworded again.

        Evaluated on every committable phase-14 verdict, like L13: the kill
        argument is a property of the artifact, not of the review round's score.
        """
        if v.v in ("BLOCKED", "ERROR", "NOT_APPLICABLE"):
            return None
        st = self._kill_argument_state()
        if st["state"] == "undecidable":
            # Honest non-decision: recorded, never guessed, and it does not
            # block the run (an absent artifact is not a spent BA round).
            self.log.emit(pid, "l11_kill_argument_undecidable", {
                "why": st["why"], "source": KILL_ARGUMENT_REL,
                "note": "L11's trigger cannot be evaluated; the loop-back does "
                        "not fire and the run is not blocked"})
            return None
        if st["state"] != "holds":
            return None
        return {"fire": True, "class": "", "trigger": "kill_holds",
                "kill_argument": st,
                "note": (f"kill-argument holds ({st['why']}); BA idea rebirth at "
                         f"phase 2, charged to the shared BA pool")}

    # ---- L13: anti-shrinkage at Phase 14 ----
    def _review_round_fact(self) -> dict | None:
        """L13's per-round fact, from .sciforge/verdicts/REVIEW_STATE.json.

        MECHANICAL CRITERION (no semantics, no model judgement). A round is
        NON-SUBSTANTIVE iff either
          (a) round_invalid is true — REVIEW_STATE.schema.json defines exactly
              this as "the round's fix list was wording-only"; or
          (b) response_class is non-empty and every entry's response_class is
              `wording` — auto-review-loop SKILL.md's Anti-Shrinkage Protocol
              rule 2 allows only experiment_redesign / pivot / kill as
              substantive responses, and rule 3 calls an all-wording fix list an
              invalid round.
        An EMPTY response_class with round_invalid false is INDETERMINATE and
        does not extend the streak: the schema explicitly permits an empty array
        for a round with no reviewer concerns yet, and an absent response cannot
        be counted as a non-response. Anything unreadable yields None (no fact,
        no streak contribution) rather than a guess.
        """
        p = self.ws / REVIEW_STATE_REL
        if not p.exists():
            return None
        try:
            d = json.loads(p.read_text())
        except (json.JSONDecodeError, OSError):
            return None
        if not isinstance(d, dict):
            return None
        entries = [e for e in (d.get("response_class") or []) if isinstance(e, dict)]
        classes = [str(e.get("response_class") or "").strip().lower() for e in entries]
        classes = [c for c in classes if c]
        invalid = d.get("round_invalid") is True
        if invalid:
            substantive, why = False, "round_invalid=true (wording-only fix list)"
        elif classes and all(c in NONSUBSTANTIVE_RESPONSE_CLASSES for c in classes):
            substantive, why = False, "every response_class is wording"
        elif any(c in SUBSTANTIVE_RESPONSE_CLASSES for c in classes):
            substantive, why = True, "substantive response present"
        else:
            substantive, why = None, "no response_class entries to classify"
        return {"round": d.get("round"), "classes": classes,
                "round_invalid": invalid, "substantive": substantive, "why": why,
                "last_score": d.get("last_score"),
                "last_verdict": d.get("last_verdict"), "raw": d}

    def _l13_streak(self) -> int:
        """Trailing run of non-substantive phase-14 rounds, counted from the
        EVENT LOG: the per-round fact above is written there as
        `anti_shrinkage_probe`, so the streak survives a crash and a fresh
        Kernel reconstructs the same number (nothing is counted from memory)."""
        streak = 0
        for e in reversed(self.log.replay()):
            if e["kind"] != "anti_shrinkage_probe":
                continue
            pl = e["payload"]
            if pl.get("indeterminate"):
                # An unclassifiable round is neither a substantive response nor
                # a non-response: it does not extend the streak, and it does not
                # break it either (the round still carried no response).
                continue
            if pl.get("substantive"):
                break
            streak += 1
        return streak

    def _review_state_digest(self, d: dict) -> str:
        """Identity of one review ROUND — the REVIEW_STATE fields a new round
        rewrites (round, score, verdict, per-concern classes, timestamp).

        The anti-shrinkage streak must count ROUNDS, not boundary attempts: a
        rejected boundary gate re-dispatches phase 14 with the same
        REVIEW_STATE.json, and probing it again would turn one bad gate into
        three "non-substantive rounds" and fire a forced KILL on a technicality.
        A genuinely new round rewrites at least one of these fields."""
        core = {k: d.get(k) for k in ("round", "round_invalid", "last_score",
                                      "last_verdict", "response_class",
                                      "timestamp")}
        return hashlib.sha256(json.dumps(core, sort_keys=True,
                                         ensure_ascii=False).encode()).hexdigest()[:16]

    def _last_probe(self) -> dict | None:
        for e in reversed(self.log.replay()):
            if e["kind"] == "anti_shrinkage_probe":
                return e["payload"]
        return None

    def _l13_decision(self, pid: str, v: Verdict) -> dict | None:
        """L13's predicate: 3 consecutive phase-14 rounds without a substantive
        response. Probe-driven, so it is evaluated on every committable phase-14
        verdict — a PASS bought with three wording-only rounds is still
        shrinkage, and stopping it is the whole point of the loop-back."""
        if v.v in ("BLOCKED", "ERROR"):
            return None
        fact = self._review_round_fact()
        if fact is None:
            return None
        digest = self._review_state_digest(fact["raw"])
        last = self._last_probe()
        if last is not None and last.get("state_digest") == digest:
            return None  # the same round, already probed (a gate retry)
        streak = self._l13_streak()
        if fact["substantive"] is not None:
            streak = streak + 1 if fact["substantive"] is False else 0
        self.log.emit(pid, "anti_shrinkage_probe", {
            "round": fact["round"], "classes": fact["classes"],
            "round_invalid": fact["round_invalid"],
            "substantive": bool(fact["substantive"]),
            "indeterminate": fact["substantive"] is None,
            "why": fact["why"], "streak": streak, "threshold": L13_STREAK,
            "state_digest": digest, "source": REVIEW_STATE_REL})
        if fact["substantive"] is False and streak >= L13_STREAK:
            return {"fire": True, "class": "", "trigger": "anti_shrinkage",
                    "streak": streak, "classes": fact["classes"],
                    "note": (f"{streak} consecutive rounds without a substantive "
                             f"response ({fact['why']})")}
        return None

    # ---- dispatcher ----
    def apply_loopbacks(self, pid: str, v: Verdict) -> dict:
        """Evaluate every loop-back declared on `pid` for verdict `v`.

        Returns a decision dict:
          {"action": "loopback", "target": <phase id>, "id": Lx}   re-enter target
          {"action": "continue", "id": "L2"}                       elimination
                                                                   recorded; advance
          {"action": "exhausted", "id": Lx, "reason_code": ...}    BLOCKED
          {"action": "none"}                                       nothing fired
        Budget accounting, the `loopback` event and the KILL_DECISIONS.jsonl
        record happen exactly once per firing, here.
        """
        if v.v == "PASS":
            sota_decision = self._sota_iteration_decision(pid)
            if sota_decision is not None:
                return sota_decision
        blocks = self._declared_loopbacks(pid)
        if not blocks:
            return {"action": "none"}
        # 1. condition-gated blocks: the predicate decides, and it may hold on a
        #    verdict class the primary block would never fire for (L4 on PASS,
        #    L6 on ERROR, L11/L13 on PASS).
        for lb in blocks:
            cond = lb.get("condition")
            if not cond:
                continue
            probe = self._condition_decision(cond, pid, v)
            if probe is None:
                continue
            if not probe.get("fire"):
                return self._record_loopback_decision(pid, lb, v, probe)
            return self._gated_fire(pid, lb, v, probe)
        # 2. primary block: unchanged legacy behaviour (except F2: a SURVIVE
        #    outcome at phase 2.5 with a caveat WARN must not burn an L1 redo).
        for lb in blocks:
            if lb.get("condition"):
                continue
            if v.v not in ("FAIL", "WARN"):
                continue
            if pid == "2.5" and v.v == "WARN":
                outcome, _rec = self._falsification_record()
                if outcome == "SURVIVE":
                    self.log.emit(pid, "l1_skipped_survive_caveat",
                                  {"outcome": outcome, "verdict": v.v})
                    continue
            return self._gated_fire(pid, lb, v, {})
        return {"action": "none"}

    def _gated_fire(self, pid: str, lb: dict, v: Verdict, probe: dict) -> dict:
        """Budget-gate one firing, then fire. The regime is the block's own
        declaration: `shared: "ba"` draws on the globally shared BA pool (L5-KILL,
        L7, L9_BA, L11); everything else counts its own rounds from the event log."""
        klass = probe.get("class", "")
        if lb.get("shared") == "ba":
            return self._fire_ba_loopback(pid, lb, v, probe)
        # Composite PIVOT-or-KILL (L5 at 6b): evaluate explicit kill or PIVOT
        # exhaustion BEFORE private L5 cap exhaustion so the 3rd failure can
        # actually transition to shared BA KILL (Phase 2) instead of dead-ending.
        if str(lb.get("target")) in ("5-or-2", "2-or-5"):
            bdoc = self.budget or {}
            pivots_used = int(bdoc.get("pivot_count", 0) or 0)
            pivots_max = int((bdoc.get("limits") or {}).get("pivot_count_max", 2) or 0)
            explicit_kill = "kill" in str(v.reason_code or "").lower()
            if explicit_kill or pivots_used >= pivots_max:
                kill_lb = {**lb, "target": "2", "shared": "ba", "kill_path": True}
                return self._fire_ba_loopback(
                    pid, kill_lb, v, {**probe, "trigger": "l5_kill", "reason_code": v.reason_code}
                )
        cap = self._budget_cap(lb, klass)
        used = self._loopback_rounds(lb["id"], klass)
        if cap >= 0 and used >= cap:
            self.log.emit(pid, "loopback_exhausted",
                          {"id": lb["id"], "used": used, "budget": cap,
                           "class": klass, "trigger": probe.get("trigger", "")})
            return {"action": "exhausted", "id": lb["id"],
                    "reason_code": (f"unresolved_{pid}_fail"
                                    if not lb.get("condition")
                                    else f"{lb['id'].lower()}_exhausted"),
                    "target": None}
        return self._fire_loopback(pid, lb, v, probe, used, cap)

    def _condition_decision(self, cond: str, pid: str, v: Verdict) -> dict | None:
        """Dispatch a `condition` name to its mechanical predicate."""
        if cond == "falsified":
            return self._l2_decision(pid, v)
        if cond == "registry_hash_mismatch":
            return self._l4_decision(pid, v)
        if cond == "experiment_error":
            return self._l6_decision(pid, v)
        if cond == "anti_shrinkage":
            return self._l13_decision(pid, v)
        if cond == "kill_argument_holds":
            return self._l11_decision(pid, v)
        if cond == "l9_ba_fallback":
            return self._l9_ba_decision(pid, v)
        # Unknown condition: refuse to fire rather than guess (a typo in the
        # graph must not silently widen a loop-back's trigger).
        self.log.emit(pid, "loopback_condition_unknown", {"condition": cond})
        return None

    def _fire_loopback(self, pid: str, lb: dict, v: Verdict, probe: dict,
                       used: int, cap: int) -> dict:
        """Record one loop-back firing: the `loopback` event (what every budget
        count and the RSI signal extraction read), the S2 exploration seed for
        idea-regeneration targets, the REP fallback check, and the decision-level
        KILL_DECISIONS.jsonl record."""
        lid = lb["id"]
        declared_target = lb.get("target")
        target = declared_target
        # Resolve composite PIVOT-or-KILL targets mechanically so current_phase
        # never lands on a non-existent phase id like "5-or-2".
        if str(target) in ("5-or-2", "2-or-5"):
            bdoc = self.budget or {}
            pivots_used = int(bdoc.get("pivot_count", 0) or 0)
            pivots_max = int((bdoc.get("limits") or {}).get("pivot_count_max", 2) or 0)
            explicit_kill = "kill" in str(v.reason_code or "").lower()
            if not explicit_kill and pivots_used < pivots_max:
                target = "5"
                try:
                    accrue(self.ws, phase=pid, pivot=True)
                except Exception:
                    pass
            else:
                target = "2"
        # anti-deadloop #2: re-entry must consume failure evidence
        ev = self.ws / FAILED_IDEAS_REL
        if ev.exists():
            self.log.emit(pid, "failure_evidence_present", {"file": str(ev)})
        # v1.7 S2 exploration guarantee: idea-regeneration loopbacks carry the
        # highest-ranked NEVER-EXPLORED seed id (ScientistTwo §3.3 — each
        # evolution round force-mixes an unexplored seed so the loop cannot
        # collapse onto whatever worked once). Recorded, so the re-entered
        # phase consumes it as evidence rather than re-deriving old ideas.
        exploration_seed = None
        if str(target) in ("2", "3", "5", "5-or-2", "2-or-5"):
            try:
                from .s2 import ideas as ideas_mod
                exploration_seed = ideas_mod.next_exploration_seed(self.ws)
            except Exception:
                exploration_seed = None
        # v1.7.2: the fired loopback must match a REP-declared fallback
        # condition (off-plan recovery = contract violation, logged).
        from . import rep as rep_mod
        fb_check = rep_mod.fallback_consumed(self.ws, pid, lid)
        payload = {"id": lid, "target": target, "round": used + 1,
                   "exploration_seed": exploration_seed,
                   "rep_fallback": fb_check.get("status"),
                   "trigger_verdict": v.v, "trigger": probe.get("trigger", ""),
                   "budget_left": (cap - (used + 1)) if cap >= 0 else None}
        if declared_target != target:
            payload["declared_target"] = declared_target
        if probe.get("class"):
            payload["class"] = probe["class"]
        for key in ("streak", "classes", "idea_id", "pool", "note", "lock",
                    "shared", "ba_rounds_used", "ba_rounds_max",
                    "kill_argument"):
            if key in probe:
                payload[key] = probe[key]
        if lb.get("kill_path"):
            payload["kill_path"] = True
        self.log.emit(pid, "loopback", payload)
        # A0: the KILL/PIVOT/BA ROUTING FACTS are the kernel's own decisions —
        # recorded append-only so "which kill fired when, budget left" survives
        # session death and is auditable (the full-argument KILL_ARGUMENT.json
        # stays the kill-argument skill's registered artifact; this ledger is
        # decision-level provenance, results/ marker pattern).
        self._append_kill_decision(pid, lb, v, probe, used, cap, target,
                                   exploration_seed)
        if target in (None, "", "-", "\u2014"):
            # L2: no re-entry target — the elimination record IS the state
            # change; the caller commits the boundary and advances.
            return {"action": "continue", "id": lid, "target": None}
        out = {"action": "loopback", "id": lid, "target": str(target)}
        if lb.get("kill_path"):
            out["kill_path"] = True
            out["kill_payload"] = {"id": lid, "from": pid, "target": str(target),
                                   "reason_code": v.reason_code, "notes": str(v.notes)[:400]}
        return out

    def _record_loopback_decision(self, pid: str, lb: dict, v: Verdict,
                                  probe: dict) -> dict:
        """Record a condition-gated loop-back that does not re-enter a phase:
        L2's elimination (continue) or its budget being spent (exhausted)."""
        lid = lb["id"]
        payload = {"id": lid, "target": lb.get("target"), "round": 1,
                   "rep_fallback": None, "trigger_verdict": v.v,
                   "trigger": probe.get("trigger", "FALSIFIED"),
                   "budget_left": 0, "action": probe.get("action")}
        for key in ("idea_id", "pool", "note", "reason_code"):
            if key in probe:
                payload[key] = probe[key]
        try:
            from . import rep as rep_mod
            payload["rep_fallback"] = rep_mod.fallback_consumed(self.ws, pid, lid).get("status")
        except Exception:
            pass
        self.log.emit(pid, "loopback", payload)
        self._append_kill_decision(pid, lb, v, probe, 0,
                                   L2_PER_IDEA_BUDGET, lb.get("target"))
        if probe.get("action") == "exhausted":
            self.log.emit(pid, "loopback_exhausted",
                          {"id": lid, "used": L2_PER_IDEA_BUDGET,
                           "budget": L2_PER_IDEA_BUDGET,
                           "class": probe.get("class", ""),
                           "reason_code": probe.get("reason_code", ""),
                           "note": probe.get("note", "")})
            return {"action": "exhausted", "id": lid,
                    "reason_code": probe.get("reason_code",
                                             f"{lid.lower()}_exhausted"),
                    "target": None}
        return {"action": "continue", "id": lid, "target": None}

    def _loopback_reentry_hints(self, pid: str, hints: dict | None) -> dict | None:
        """Loop-Back discipline rule 2, made visible to the re-entered phase: a
        phase reached through L2/L4/L6/L13 is told what the previous attempt left
        behind, so re-running the same input unchanged is not a silent option."""
        out = dict(hints or {})
        if pid == "2":
            kills = [e["payload"] for e in self.log.replay()
                     if e["kind"] == "loopback"
                     and (e["payload"] or {}).get("kill_path")]
            if kills and self._kill_argument_missing():
                out["kill_argument_required"] = (
                    "a forced KILL (L13 anti-shrinkage) sent this run back to "
                    "phase 2; write .sciforge/verdicts/KILL_ARGUMENT.json first "
                    "(loop-back discipline rule 3) — the phase-2 boundary refuses "
                    "to commit without it")
        if pid == "6b":
            prior = [e["payload"] for e in self.log.replay()
                     if e["kind"] == "loopback"
                     and (e["payload"] or {}).get("id") == "L6"]
            if prior:
                classes = [str(p.get("class") or "ERROR") for p in prior]
                out["prior_toy_failures"] = (
                    "L6 retries already spent on this run: "
                    + ", ".join(f"{c} x{classes.count(c)}" for c in sorted(set(classes)))
                    + " — rescale (fewer trials / smaller sweep) or fix the cause "
                      "before re-running; the same crash again exhausts the budget")
        return out or None

    def _kill_argument_missing(self) -> bool:
        """True when a KILL-class loop-back has sent this run back to phase 2 and
        no KILL_ARGUMENT.json has been produced. Read from the event log, so
        deleting the artifact file cannot clear the requirement (the same
        fail-closed rule the approval log uses)."""
        if (self.ws / KILL_ARGUMENT_REL).exists():
            return False
        for e in self.log.replay():
            if e["kind"] != "loopback":
                continue
            pl = e["payload"] or {}
            if pl.get("kill_path") and str(pl.get("target")) == "2":
                return True
        return False

    def _append_kill_decision(self, pid: str, lb: dict, v: Verdict, probe: dict,
                              used: int, cap: int, target,
                              exploration_seed=None) -> None:
        """Append one routing fact to results/KILL_DECISIONS.jsonl.

        The full-argument KILL_ARGUMENT.json stays the kill-argument skill's
        registered artifact; this ledger is the kernel's own decision-level
        provenance ("which loop-back fired when, where to, budget left"), so it
        survives session death and is auditable after the fact. Best-effort by
        design: a read-only workspace must not break the state machine."""
        try:
            (self.ws / "results").mkdir(exist_ok=True)
            with open(self.ws / "results" / "KILL_DECISIONS.jsonl", "a") as lf:
                lf.write(json.dumps({
                    "ts": time.time(), "loopback": lb["id"], "from_phase": pid,
                    "to": target, "round": used + 1, "trigger_verdict": v.v,
                    "trigger": probe.get("trigger", ""),
                    "class": probe.get("class", ""),
                    "reason_code": v.reason_code, "notes": str(v.notes)[:400],
                    "exploration_seed": exploration_seed,
                    "budget_left": (cap - (used + 1)) if cap >= 0 else None,
                    "kill_path": bool(lb.get("kill_path")),
                    "action": probe.get("action", "loopback"),
                    "idea_id": probe.get("idea_id"),
                }, ensure_ascii=False) + "\n")
        except OSError:
            pass

    def apply_loopback(self, pid: str, v: Verdict) -> str | None:
        """Verdict-driven entry point (kept for the L1/L3/L5-style callers and
        their tests): the re-entry target, LB_CONTINUE when a loop-back recorded
        its elimination and asked the run to advance, or None when nothing fired
        — which the caller turns into BLOCKED."""
        d = self.apply_loopbacks(pid, v)
        if d["action"] == "loopback":
            return d["target"]
        if d["action"] == "continue":
            return LB_CONTINUE
        return None

    # ---------------- native phases ----------------
    def _native_review(self) -> Verdict:
        """S20/S21 in-process: 3 independent-model blind review + adjudication.

        Writes: .sciforge/audits/REVIEW_PANEL.json (full panel narrative) and
        registered REVIEW_STATE.json (mapped verdict) so the boundary gate +
        validate_verdicts see the same machine truth the host agent would write.
        """
        import time as _t
        from . import review as review_mod
        paper = self.ws / "paper" / "main.tex"
        text = paper.read_text(errors="replace") if paper.exists() else "(paper not yet assembled)"
        claims = self.ws / ".sciforge" / "audits" / "CLAIMS_FROM_RESULTS.md"
        ctext = claims.read_text(errors="replace") if claims.exists() else ""
        panel = review_mod.review_paper(self.providers(), text)
        if panel.get("adjudication_needed"):
            adj = review_mod.adjudicate_cross(self.providers(), panel, text, ctext)
            panel["adjudication"] = adj
        # v1.7 S2 review loop: anchor-calibrated score + ScientistTwo's
        # score<8 rebuttal trigger + Meta-Review {ACCEPT|REFINE}. The kernel
        # owns thresholds/caps so "score below bar => real supplementary
        # experiments, <=2 rounds" cannot be talked past in prose.
        from .s2 import calibration as cal_mod
        from .s2 import reviewloop
        raw_score = panel.get("overall")
        cal_score, cal_doc = cal_mod.calibrate(self.ws, raw_score)
        panel["overall_raw"] = raw_score
        if cal_doc:
            panel["overall_calibrated"] = cal_score
            panel["calibration"] = {"usable": cal_doc.get("usable"),
                                    "n": cal_doc.get("n"), "a": cal_doc.get("a"),
                                    "b": cal_doc.get("b")}
        score = cal_score if cal_score is not None else raw_score
        thr = reviewloop.threshold()
        panel["rebuttal_threshold"] = thr
        panel["rebuttal_required"] = reviewloop.needs_rebuttal(score, thr)
        prior_plan = reviewloop.load_plan(self.ws)
        rounds_done = int(prior_plan.get("round", 0)) if prior_plan else 0
        if panel["rebuttal_required"] and rounds_done < reviewloop.MAX_REBUTTAL_ROUNDS:
            plan = reviewloop.seed_rebuttal_plan(panel, score,
                                                 round_no=rounds_done + 1, thr=thr)
            reviewloop.write_plan(self.ws, plan)
            panel["rebuttal_plan"] = {"round": plan["round"],
                                      "tasks": len(plan["tasks"]),
                                      "path": str(reviewloop.PLAN_REL)}
        panel["meta_review"] = reviewloop.meta_review(
            score, panel, rebuttal_rounds=rounds_done, thr=thr)
        (self.ws / ".sciforge" / "audits").mkdir(parents=True, exist_ok=True)
        (self.ws / ".sciforge" / "audits" / "REVIEW_PANEL.json").write_text(
            json.dumps(panel, indent=2, ensure_ascii=False))
        rs_verdict = ("ready" if panel["verdict"] == "ACCEPT" else
                      "almost" if panel["verdict"] == "ADJUDICATE_REQUIRED" else "not_ready")
        # BUG-8 (DEMO-RK4): response_class MUST be an array of objects
        # ({concern, response_class, resolution}) per REVIEW_STATE.schema.json —
        # a bare string array poisons the verdict dir and fails every later
        # validate_verdicts --strict boundary.
        resp = []
        for fb in (panel.get("fatal") or [])[:6]:
            resp.append({"concern": str(fb)[:200],
                         "response_class": "experiment_redesign",
                         "resolution": "panel fatal flagged; routed to revise loop"})
        # A round with no fatal flag raised NO reviewer concern, and
        # REVIEW_STATE.schema.json says response_class "may be an empty array
        # when the round has no reviewer concerns yet". Encoding that as a
        # `wording` entry instead would make a clean panel round look like a
        # wording-only response — which is exactly the L13 anti-shrinkage
        # trigger, so three clean rounds would force a KILL.
        if not resp:
            resp = []
        rs = {"round": 1, "threadId": self.rs.data.get("run_id", ""),
              "status": "completed", "difficulty": "medium",
              "last_score": score if score is not None else (panel.get("overall") or 0),
              "last_verdict": rs_verdict,
              "pending_derivations": [],
              "timestamp": _t.strftime("%Y-%m-%dT%H:%M:%SZ", _t.gmtime()),
              "response_class": resp,
              "round_invalid": False,
              "rebuttal_required": panel.get("rebuttal_required", False),
              "rebuttal_threshold": panel.get("rebuttal_threshold"),
              "meta_review": panel.get("meta_review"),
              # v1.7.4: forward the panel-independence disclosure into the
              # registered verdict. REVIEW_PANEL.json is unregistered telemetry;
              # downstream gates (submission_ready) read REVIEW_STATE, so a
              # homogeneous panel — "cross-model" review that is really one
              # model sampled N times — must be visible there too.
              "panel_independence": panel.get("panel_independence"),
              "independence_warning": panel.get("independence_warning"),
              "panel_source": "kernel/sciforge/review.py (S20 cross-model)"}
        (self.ws / ".sciforge" / "verdicts" / "REVIEW_STATE.json").write_text(
            json.dumps(rs, indent=2, ensure_ascii=False))
        v = "PASS" if panel["verdict"] == "ACCEPT" else \
            "WARN" if panel["verdict"] == "ADJUDICATE_REQUIRED" else "FAIL"
        cost = sum(
            float(r.get("cost_usd") or (r.get("usage") or {}).get("cost_usd") or 0.0)
            for r in (panel.get("per_reviewer") or {}).values()
            if isinstance(r, dict)
        )
        return Verdict(v, artifacts=[".sciforge/audits/REVIEW_PANEL.json",
                                     ".sciforge/verdicts/REVIEW_STATE.json"],
                       notes=panel["verdict"], cost_usd=cost or None,
                       reason_code=f"panel_{panel['verdict']}")

    def _native(self, pid: str, ph: dict) -> Verdict:
        if pid == "0":
            b = self.budget
            if breach(b):
                return Verdict("BLOCKED", reason_code=breach(b))
            return Verdict("PASS", artifacts=[".sciforge/verdicts/PROBLEM_HASH.txt"])
        if pid == "1":
            # v1.7.2 (SCION REP adapted): phase 1 COMPILES the run plan —
            # staged objectives + verification checkpoints + fallback
            # conditions. Boundaries from phase 2 check it exists; loopbacks
            # check they consumed a declared fallback (off-plan recovery =
            # contract violation, same spirit as the loopback registry).
            from . import rep as rep_mod
            rep_mod.compile_rep(self.ws, self.graph)
            return Verdict("PASS", artifacts=[".sciforge/audits/REP.json"])
        if pid == "6":  # verification-routing (S04 deterministic-first)
            return self._route()
        if pid == "16":
            self._write_preprint()
            return Verdict("PASS", artifacts=["output/RUN_PREPRINT.md", "output/LESSONS.json"])
        if pid == "9":  # INVARIANT_CHECK: kernel-native — a structural invariant is
            return self._invariant_check()  # the kernel's own evidence, not the host's
        return Verdict("PASS")

    def _invariant_check(self) -> Verdict:
        """A0 fix: INV-G1 verification is pure structure (hash compare + Q-id
        reference scan), so the KERNEL writes the registered INVARIANT_CHECK.json
        rather than trusting the host to self-report it. Schema-shaped to
        schemas/INVARIANT_CHECK.schema.json (5 required check fields)."""
        import datetime
        from .state import sha256_file
        v = self.ws / ".sciforge" / "verdicts"
        v.mkdir(parents=True, exist_ok=True)
        lock = None
        for ev in self.log.replay():
            if ev.get("kind") == "run_started":
                lock = (ev.get("payload") or {}).get("problem_hash")
                break
        if not lock:
            lock = self.rs.data.get("problem_hash")
        checks = []
        # check 1: both PROBLEM_HASH.txt and PROBLEM.md (when present) match the Phase-0 lock
        hp = v / "PROBLEM_HASH.txt"
        actual = hp.read_text().strip() if hp.exists() else ""
        pf = self.ws / "PROBLEM.md"
        file_digest = sha256_file(pf) if pf.is_file() else actual
        anchor_ok = bool(lock) and actual == lock and file_digest == lock
        checks.append({"id": "INV-G1", "name": "PROBLEM_ANCHOR_FREEZE",
                       "verdict": "PASS" if anchor_ok else "FAIL",
                       "detail": "verdicts/PROBLEM_HASH.txt and PROBLEM.md match the Phase-0 lock",
                       "evidence": f"lock={(lock or '')[:12]} vs hash={actual[:12]} vs file={file_digest[:12]}"})
        # check 2: the Q-id appears in downstream artifacts (not drifted away)
        qid = self.rs.data.get("problem_id", "")
        touched = 0
        for f in (self.ws / "PROBLEM.md", v / "VERIFICATION_ROUTING.json", v / "RUN_BUDGET.json"):
            if f.exists() and qid and qid in f.read_text(errors="replace"):
                touched += 1
        checks.append({"id": "INV-G1-ref", "name": "Q-id referenced downstream",
                       "verdict": "PASS" if touched else "WARN",
                       "detail": "problem id token present in checked artifacts",
                       "evidence": f"{touched} artifact(s) reference '{qid}'"})
        overall = "FAIL" if any(c["verdict"] == "FAIL" for c in checks) else \
                  ("WARN" if any(c["verdict"] == "WARN" for c in checks) else "PASS")
        doc = {"timestamp": datetime.datetime.now(datetime.timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ"),
               "phase_boundary": "phase-9", "discipline_context": "general",
               "overall_verdict": overall, "checks": checks}
        (v / "INVARIANT_CHECK.json").write_text(json.dumps(doc, indent=2, ensure_ascii=False))
        self.log.emit("9", "invariant_check_native", {"overall": overall})
        return Verdict("PASS" if overall != "FAIL" else "FAIL",
                       artifacts=[".sciforge/verdicts/INVARIANT_CHECK.json"],
                       notes=f"INVARIANT_CHECK {overall}")

    def _route(self) -> Verdict:
        """Deterministic routing from prior verdict artifacts (rule-based first, LLM fallback)."""
        sig = None
        idea = None
        for p in (self.ws / ".sciforge" / "refine-logs" / "domain-signature.json",):
            try:
                sig = json.loads(p.read_text())
            except Exception:
                pass
        # verification_type should be produced by idea-discovery
        try:
            idea = json.loads((self.ws / ".sciforge" / "refine-logs" /
                               "FINAL_PROPOSAL.json").read_text())
        except Exception:
            pass
        # BUG-3 (DEMO-RK4): domain-signature.json nests evidence_type under
        # domain_profile and the verification hint under methodology_profile —
        # reading the top level silently produced "unknown" and could mis-route.
        def _dig(d, *keys, default=""):
            cur = d or {}
            for k in keys:
                if not isinstance(cur, dict) or k not in cur:
                    return default
                cur = cur[k]
            return cur if isinstance(cur, str) else default
        ev = ((sig or {}).get("evidence_type")
              or _dig(sig, "domain_profile", "evidence_type")
              or _dig(sig, "domain_profile", "evidence_norm"))
        vt = ((idea or {}).get("verification_type")
              or _dig(sig, "methodology_profile", "suggested_verification_type")
              or (sig or {}).get("suggested_verification_type"))
        if not vt:
            vt = {"computational": "computational", "empirical": "theory+experiment",
                  "formal": "theory-only", "observational": "qualitative",
                  "qualitative": "qualitative"}.get(ev, "theory-only")
        route = {"theory-only": "theory-only", "qualitative": "theory-only",
                 "computational": "experiment-first",
                 "theory+experiment": "hybrid"}.get(vt, "experiment-first")
        # verification-routing.md §5: theory-only declares the experiment-gated
        # registered artifacts N/A up-front (the route legitimately never produces
        # them) — matches the e2e fixture's 5-N/A set.
        na = []
        if route == "theory-only":
            na = ["BUDGET_FLOOR.json", "EXPERIMENT_MATRIX.json",
                  "EVALUATION_PROTOCOL.json", "REGISTRY_HASH.txt", "FAIRNESS.json"]
            if vt == "qualitative":
                na.append("FIGURE_AUDITS.json")
        vp = self.ws / ".sciforge" / "verdicts"
        vp.mkdir(parents=True, exist_ok=True)
        (vp / "VERIFICATION_ROUTING.json").write_text(json.dumps({
            "schema_version": "1.0", "route": route, "evidence_type": ev or "unknown",
            "verification_type": vt, "reason": f"kernel deterministic routing from {vt} (ev={ev})",
            "na_verdicts": na}, indent=2))
        self.log.emit("6", "routed", {"route": route, "na_verdicts": na})
        return Verdict("PASS", artifacts=[".sciforge/verdicts/VERIFICATION_ROUTING.json"])

    # ---------------- preprint + lessons (cross-run memory, S15 input) ----------------
    def _write_preprint(self):
        out = self.ws / "output"
        out.mkdir(exist_ok=True)
        rs = self.rs.data
        events = self.log.replay()
        kills = [e for e in events if e["kind"] in ("loopback", "checkpoint_requested")
                 and "kill" in json.dumps(e).lower()]
        verdicts = rs.get("phase_verdicts", {})
        lines = [f"# RUN_PREPRINT — {rs.get('run_id')}",
                 f"generated: {time.strftime('%Y-%m-%dT%H:%M:%SZ', time.gmtime())}",
                 "", f"## Problem\n{rs.get('problem', '')}",
                 "", "## Verdict trail",
                 *[f"- {p}: {v}" for p, v in sorted(verdicts.items())],
                 "", "## Kills/loopbacks fired",
                 *([f"- {e['phase']}: {e['kind']}" for e in kills[:20]] or ["(none)"]),
                 "", "## Budget", json.dumps(self.budget.get("per_phase", {}), indent=1),
                 "", "## Failure notes (for next runs' ideation prior)",
                 *[f"- {e['phase']} {e['kind']}: {json.dumps(e['payload'])[:200]}"
                   for e in events if e["kind"] in ("gate_rejected", "blocked", "loopback_exhausted")][:20]]
        (out / "RUN_PREPRINT.md").write_text("\n".join(lines))
        # AlphaProof generate-verify-reinforce: verified results are reinforced
        # evidence for the next run's idea prior (not just "what worked" prose).
        verified = []
        for pth in (self.ws / "experiments").glob("**/RESULT.json") if (self.ws / "experiments").exists() else []:
            try:
                r = json.loads(pth.read_text())
                if r.get("status") == "PASS":
                    verified.append({"artifact": str(pth.relative_to(self.ws)),
                                     "metric": r.get("result_summary") or r.get("metrics"),
                                     "reinforce": True})
            except Exception:
                continue
        lessons = {"schema_version": "1.0", "run_id": rs.get("run_id"),
                   "failed_experiments": [], "idea_rollbacks": kills,
                   "what_worked": [p for p, v in verdicts.items() if v == "PASS"],
                   "verified_proofs": verified,
                   "lessons": []}
        (out / "LESSONS.json").write_text(json.dumps(lessons, indent=2, ensure_ascii=False))
        # v1.7.1: the run must read like a GitHub repo — a human-facing index
        # at the root, listing what to open first (workspace_hygiene gate
        # verifies its existence at wrap-up).
        flags = rs.get("flags", {})
        has_appendix = (self.ws / "paper" / "appendix.pdf").exists()
        manuscript_line = (
            "- `paper/main.pdf` — the manuscript (appendix: `paper/appendix.pdf`)"
            if has_appendix else "- `paper/main.pdf` — the manuscript"
        )
        idx = [f"# {rs.get('run_id')} — run index",
               "", f"**Problem:** {rs.get('problem', '')}",
               f"**Mode / discipline / claim:** {flags.get('mode', 'full')} / "
               f"{flags.get('discipline', 'strict')} / {flags.get('claim_mode', 'attribution')}",
               "", "## Open these first",
               manuscript_line,
               "- `output/RUN_PREPRINT.md` — machine digest of the run",
               "- `results.json` / `results/` — headline numbers and per-cell data",
               "- `.sciforge/verdicts/` — every mechanical gate verdict",
               "- `.sciforge/audits/` — ladder / ablation / review / integrity artifacts",
               "- `LESSONS.json` — failures as process evidence (never as claims)",
               "", "## Layout",
               "| dir | content |", "|---|---|",
               "| `src/` | all code (experiments, derivations, utils) |",
               "| `experiments/` | toy/subset/full runs + RESULT/STATUS/SMOKE |",
               "| `figures/` | renderer-produced figures (vector) |",
               "| `methods/` | registry, protocol, fairness ledger |",
               "| `literature/` | verified references + gap report |",
               "| `tables/` | machine-generated paper tables |",
               "", "Generated by the kernel at phase 16 (final assembly)."]
        readme = self.ws / "README.md"
        if not readme.exists():  # never clobber a host-authored run README
            readme.write_text("\n".join(idx) + "\n")

    # ---------------- outer loop ----------------
    def step(self) -> dict:
        """Advance one phase boundary. Returns status dict."""
        if self.rs.status == "completed":
            release_lock(self.ws)
            return {"status": "done", "phase": self.rs.data.get("current_phase")}
        pid = self.rs.data.get("current_phase")
        ph = self.graph.phases.get(pid)
        if ph is None:
            self.rs.status = "paused_blocked"
            self.rs.update(reason_code=f"unknown_phase:{pid}")
            self.rs.write()
            self.log.emit(str(pid or "?"), "blocked", {"reason_code": f"unknown_phase:{pid}"})
            return {"status": "blocked", "phase": pid,
                    "reason": "unknown_phase", "reason_code": f"unknown_phase:{pid}"}
        if self.rs.status == "paused_checkpoint" and self.appr.pending_records():
            pend = self.appr.pending_records()
            return {"status": "blocked_checkpoint", "pending": [p["checkpoint"] for p in pend],
                    "hint": "run `sciforge approve <checkpoint>` or set human_skip"}
        if self.rs.status == "paused_blocked":
            return {"status": "blocked", "reason": self.rs.data.get("reason_code", "")}
        if self.log.path.exists():
            integrity = self.log.verify_chain()
            if not integrity.get("ok", True):
                self.rs.status = "paused_blocked"
                self.rs.update(reason_code="event_log_integrity_broken")
                self.rs.write()
                return {"status": "blocked", "phase": pid,
                        "reason": integrity.get("reason", "event log integrity broken"),
                        "reason_code": "event_log_integrity_broken"}
        from . import skills_pack
        expected_manifest_hash = None
        for ev in self.log.replay():
            if ev.get("kind") == "run_started":
                expected_manifest_hash = (ev.get("payload") or {}).get("skills_manifest_hash") or None
                break
        if not expected_manifest_hash:
            expected_manifest_hash = self.rs.data.get("skills_manifest_hash") or None
        sp_check = skills_pack.verify(self.ws, expected_manifest_hash=expected_manifest_hash)
        if sp_check.get("integrity") == "FAIL":
            self.rs.status = "paused_blocked"
            self.rs.update(reason_code="skills_snapshot_tampered")
            self.rs.write()
            self.log.emit(str(pid or "?"), "blocked", {
                "reason_code": "skills_snapshot_tampered",
                "violations": sp_check.get("violations", []),
            })
            return {"status": "blocked", "phase": pid,
                    "reason": "skills snapshot integrity check failed",
                    "reason_code": "skills_snapshot_tampered",
                    "violations": sp_check.get("violations", [])}
        pending_kill_f = self.ws / ".sciforge" / "host" / f"pending_kill_{pid}.json"
        if pending_kill_f.exists():
            try:
                pk = json.loads(pending_kill_f.read_text())
            except Exception:
                pk = None
            if isinstance(pk, dict) and pk.get("target"):
                kc = self.kill_checkpoint(pid, pk.get("kill_payload") or {
                    "id": pk.get("id"), "from": pid, "target": pk["target"]})
                if kc.v != "PASS":
                    self.rs.write()
                    return {"status": "blocked_checkpoint", "pending": ["kill-confirmation"],
                            "reason_code": kc.reason_code or "kill_checkpoint",
                            "from": pid, "to": pk["target"], "id": pk.get("id"),
                            "hint": "run `sciforge approve kill-confirmation` or set human_skip"}
                pending_kill_f.unlink()
                self.rs.update(phase=pk["target"], next_action=f"loopback to {pk['target']}")
                self.rs.write()
                return {"status": "loopback", "from": pid, "to": pk["target"], "id": pk.get("id")}
            pending_kill_f.unlink(missing_ok=True)
        # BUG-1 (found by the DEMO-RK4 closed loop): a phase whose checkpoint_after
        # fires must NOT be re-dispatched — the host answer was already consumed.
        # Cache the parsed verdict on disk; resume from cache after the checkpoint.
        cache_f = self.ws / ".sciforge" / "host" / f"phase_{pid}.verdict.json"
        from_cache = False
        if not cache_f.exists() and self._should_run_parallel_group(pid):
            return self._step_parallel_group(pid)
        if cache_f.exists():
            try:
                d = json.loads(cache_f.read_text())
                v = Verdict(d["verdict"], d.get("artifacts"), d.get("notes"),
                            d.get("cost_usd"), d.get("reason_code"))
                v._accrued = True
                from_cache = True
                self.log.emit(pid, "verdict_cache_hit", {"from": str(cache_f.name)})
            except Exception:
                cache_f.unlink()
                v = self.run_phase(pid)
        else:
            v = self.run_phase(pid)
        if v.v in ("BLOCKED",):
            # await_host or checkpoint: not a failure — boundary not attempted
            self.log.emit(pid, "halted", {"reason": v.reason_code or v.notes})
            self.rs.write()
            if str(v.reason_code).startswith(("await_host", "host_retry_wait")):
                time.sleep(5)  # background host job / retry backoff: no busy-wait
            return {"status": "halted", "phase": pid, "reason": v.reason_code or v.notes}
        return self._finalize_step_verdict(pid, ph, v, cache_f, pending_kill_f, from_cache)

    def _finalize_step_verdict(self, pid: str, ph: dict, v: Verdict, cache_f: Path,
                               pending_kill_f: Path, from_cache: bool) -> dict:
        br_early = None
        if not from_cache:
            dur = max(0.0, time.time() - self.rs.data.get("phase_started_at", time.time()))
            b_early = accrue(self.ws, phase=pid, cost_usd=v.cost_usd, duration_s=dur)
            v._accrued = True
            br_early = breach(b_early)
            if br_early and v.v == "ERROR":
                self.rs.status = "paused_blocked"
                self.rs.update(reason_code=br_early)
                self.rs.write()
                self.log.emit(pid, "blocked", {"reason_code": br_early,
                                               "api_cost_usd": b_early.get("api_cost_usd")})
                return {"status": "blocked", "phase": pid,
                        "reason": br_early, "reason_code": br_early}
        if (v.v == "ERROR" and not from_cache and not br_early
                and self.rs.data.get("host") in dispatch_mod.BG_HOSTS):
            bundle_path = (self.ws / ".sciforge" / "refine-logs" /
                           f"phase_{pid.replace('.', '_')}.bundle.md")
            retry = host_retry.schedule(
                self.log, pid, bundle_path, v.reason_code,
                getattr(v, "_host_raw", "") or v.notes,
            )
            if retry is not None:
                self.rs.update(next_action=(
                    f"retry phase {pid} after {retry['delay_s']}s "
                    f"({retry['failure_class']})"))
                self.rs.write()
                return {
                    "status": "retry_wait",
                    "phase": pid,
                    "reason_code": retry["failure_class"],
                    "retry_index": retry["retry_index"],
                    "retry_after_s": retry["delay_s"],
                }
        d = self.apply_loopbacks(pid, v)
        if pid in ("2.5", "3", "14") and (v.v in ("WARN", "FAIL") or d.get("action") == "loopback"):
            try:
                from .s2 import ideas as s2_ideas
                s2_ideas.append_meta_critique(self.ws, {
                    "idea_id": pid,
                    "failure_mode": v.reason_code or v.v,
                    "recommendation": (v.notes or "")[:240],
                })
            except Exception:
                pass
        if br_early and d["action"] in ("loopback", "exhausted"):
            self.rs.status = "paused_blocked"
            self.rs.update(reason_code=br_early)
            self.rs.write()
            self.log.emit(pid, "blocked", {"reason_code": br_early})
            return {"status": "blocked", "phase": pid,
                    "reason": br_early, "reason_code": br_early}
        if d["action"] == "loopback":
            if d.get("kill_path"):
                kc = self.kill_checkpoint(pid, d.get("kill_payload") or {
                    "id": d["id"], "from": pid, "target": d["target"]})
                if kc.v != "PASS":
                    pending_kill_f.parent.mkdir(parents=True, exist_ok=True)
                    pending_kill_f.write_text(json.dumps({
                        "id": d["id"], "from": pid, "target": d["target"],
                        "kill_payload": d.get("kill_payload") or {
                            "id": d["id"], "from": pid, "target": d["target"]},
                    }, indent=2))
                    self.rs.write()
                    return {"status": "blocked_checkpoint", "pending": ["kill-confirmation"],
                            "reason_code": kc.reason_code or "kill_checkpoint",
                            "from": pid, "to": d["target"], "id": d["id"],
                            "hint": "run `sciforge approve kill-confirmation` or set human_skip"}
            self.rs.update(phase=d["target"], next_action=f"loopback to {d['target']}")
            self.rs.write()
            return {"status": "loopback", "from": pid, "to": d["target"],
                    "id": d["id"]}
        if d["action"] == "continue":
            # L2: the elimination is recorded in failed_ideas.json; that record
            # is the phase's work product, so the boundary commits and the run
            # moves on to the next candidate (L2 has no re-entry target).
            b = self.commit_boundary(pid, v)
            if not b["committed"]:
                return self._gate_retry_result(pid, b)
            if b.get("breach"):
                return {"status": "blocked", "phase": pid, "reason": b["breach"]}
            return {"status": "advanced", "from": pid, "to": b["next"],
                    "id": d["id"]}
        if d["action"] == "exhausted":
            # Real exit: BLOCKED + reason_code, surfaced to the human. Never a
            # silent retry.
            self.rs.status = "paused_blocked"
            self.rs.update(reason_code=d["reason_code"])
            self.rs.write()
            self.log.emit(pid, "blocked", {"reason_code": d["reason_code"],
                                           "loopback": d["id"]})
            return {"status": "blocked", "phase": pid,
                    "reason": "loopback exhausted",
                    "reason_code": d["reason_code"], "id": d["id"]}
        if v.v == "ERROR":
            rc = (v.reason_code
                  if v.reason_code in ("host_api_402", "host_api_429",
                                       "host_output_protocol", "host_no_output")
                  else f"phase_{pid}_error")
            self.rs.status = "paused_blocked"
            self.rs.update(reason_code=rc)
            self.rs.write()
            return {"status": "error", "phase": pid, "reason_code": rc, "notes": v.notes}
        if v.v == "FAIL":
            # A failing phase with no loop-back left to fire is an unresolved
            # failure: BLOCKED + surface to the human, never a silent retry and
            # never a committed boundary.
            rc = br_early or f"unresolved_{pid}_fail"
            self.rs.status = "paused_blocked"
            self.rs.update(reason_code=rc)
            self.rs.write()
            return {"status": "blocked", "phase": pid,
                    "reason": br_early or "loopback exhausted",
                    "reason_code": rc}
        # post-phase checkpoints (S05): advance is gated on human approval
        ck = ph.get("checkpoint_after")
        if ck and not self._checkpoint_satisfied(ck, pid):
            # persist the verdict so the phase is not re-dispatched after approval
            cache_f.parent.mkdir(parents=True, exist_ok=True)
            cache_f.write_text(json.dumps({
                "verdict": v.v, "artifacts": v.artifacts, "notes": v.notes,
                "cost_usd": v.cost_usd, "reason_code": v.reason_code}, indent=2))
            payload = self._checkpoint_payload(ck, pid)
            self.appr.request(ck, pid, payload, self.rs)  # emits checkpoint_requested
            self.rs.write()
            return {"status": "blocked_checkpoint", "pending": [ck],
                    "hint": "run `sciforge approve` or rerun with human_skip=true"}
        if cache_f.exists():
            cache_f.unlink()  # boundary will commit; cache no longer needed
        # PASS/WARN/NA -> try boundary
        b = self.commit_boundary(pid, v)
        if not b["committed"]:
            return self._gate_retry_result(pid, b)
        if b.get("breach"):
            return {"status": "blocked", "phase": pid, "reason": b["breach"]}
        return {"status": "advanced", "from": pid, "to": b["next"]}

    def _gate_retry_result(self, pid: str, b: dict) -> dict:
        """A rejected boundary gate: bounded retry like prose fallback,
        kernel-enforced. Counted from the event log so a crash never resets the
        cap."""
        used = self._gate_retry_count(pid)
        if used >= 3:
            self.rs.status = "paused_blocked"
            self.rs.update(reason_code=f"unresolved_{pid}_gate")
            self.rs.write()
            return {"status": "blocked", "phase": pid, "reason": "gate 3-round cap"}
        self.log.emit(pid, "gate_retry", {"round": used + 1})
        return {"status": "gate_fail", "phase": pid,
                "failed_gates": b.get("failed", [])}

    def _sync_candidate_archive(self, pid: str) -> None:
        """Populate/update .sciforge/audits/CANDIDATE_ARCHIVE.json from experiment outputs."""
        try:
            from .s2.archive import CandidateArchive
        except Exception:
            return
        exp_dir = self.ws / "experiments"
        if not exp_dir.is_dir():
            return
        arch = CandidateArchive.load(self.ws)
        updated = False
        metric_keys = ("score", "primary_metric", "metric", "accuracy", "auc", "f1", "r2")
        for rf in sorted(exp_dir.rglob("RESULT.json")):
            try:
                doc = json.loads(rf.read_text(encoding="utf-8"))
            except Exception:
                continue
            if not isinstance(doc, dict):
                continue
            score_val = None
            for k in metric_keys:
                v = doc.get(k)
                if isinstance(v, (int, float)) and not isinstance(v, bool):
                    score_val = float(v)
                    break
            if score_val is None and isinstance(doc.get("metrics"), dict):
                for k in metric_keys:
                    v = doc["metrics"].get(k)
                    if isinstance(v, (int, float)) and not isinstance(v, bool):
                        score_val = float(v)
                        break
            if score_val is None:
                continue
            cand_id = str(doc.get("id") or rf.relative_to(self.ws).as_posix())
            b_bin = str(doc.get("mechanism") or doc.get("regime") or doc.get("group") or rf.parent.name)
            comp = doc.get("complexity") or doc.get("param_count") or doc.get("num_params") or 1.0
            try:
                comp_f = float(comp)
            except (TypeError, ValueError):
                comp_f = 1.0
            res = arch.add(cand_id, score_val, behavior_bin=b_bin, complexity=comp_f,
                           summary=str(doc.get("summary") or doc.get("notes") or "")[:160])
            updated = updated or bool(res.get("stored"))
        if updated or arch.cells:
            arch.save(self.ws)
            self.log.emit(pid, "archive_updated", {
                "cells": len(arch.cells),
                "pareto": arch.as_dict().get("pareto_ids", []),
            })

    def _parallel_group_for(self, pid: str) -> list[str] | None:
        for grp in self.graph.parallel_groups():
            if grp and grp[0] == pid:
                return list(grp)
        return None

    def _should_run_parallel_group(self, pid: str) -> bool:
        if os.environ.get("SCIFORGE_ENABLE_PARALLEL", "").strip().lower() not in ("1", "true", "yes"):
            return False
        grp = self._parallel_group_for(pid)
        if not grp or len(grp) < 2:
            return False
        host = self.rs.data.get("host", "manual")
        if host not in ("mock", *dispatch_mod.BG_HOSTS):
            return False
        route = (self.routing() or {}).get("route")
        for gpid in grp:
            gph = self.graph.phases.get(gpid)
            if not gph or gph.get("checkpoint_after"):
                return False
            if route and route in gph.get("skip_on_route", []):
                return False
        return True

    def _step_parallel_group(self, pid: str) -> dict:
        grp = self._parallel_group_for(pid) or [pid]
        res_map = self.run_parallel_group(grp)
        if any(v.v == "BLOCKED" for v in res_map.values()):
            self.log.emit(pid, "halted", {"reason": "parallel_await_host", "group": grp})
            self.rs.write()
            return {"status": "halted", "phase": pid, "reason": "parallel_await_host", "group": grp}
        last_res: dict = {"status": "advanced", "from": grp[0], "to": grp[-1]}
        for gpid in grp:
            if self.rs.data.get("current_phase") != gpid:
                break
            gph = self.graph.phases[gpid]
            cache_f = self.ws / ".sciforge" / "host" / f"phase_{gpid}.verdict.json"
            pending_kill_f = self.ws / ".sciforge" / "host" / f"pending_kill_{gpid}.json"
            last_res = self._finalize_step_verdict(gpid, gph, res_map[gpid], cache_f, pending_kill_f, False)
            if last_res.get("status") != "advanced":
                return last_res
        return {
            "status": "advanced",
            "from": grp[0],
            "to": last_res.get("to"),
            "parallel_group": grp,
        }

    def run_parallel_group(self, pids: list[str], *, max_workers: int = 3) -> dict[str, Verdict]:
        """Execute independent phases concurrently under a thread-safe lock.

        Each phase still validates and writes its own artifacts/verdicts; state
        file updates (`RunState`, `EventLog`) are serialized via a re-entrant lock
        while actual phase execution / I/O runs concurrently.
        """
        if not pids:
            return {}
        state_lock = threading.RLock()
        results: dict[str, Verdict] = {}

        def _exec_one(pid: str) -> tuple[str, Verdict]:
            ph = self.graph.phases[pid]
            with state_lock:
                self.log.emit(pid, "parallel_phase_started", {"group": list(pids)})
            if ph.get("kernel_native"):
                with state_lock:
                    return pid, self._native(pid, ph)
            host = self.rs.data.get("host", "manual")
            with state_lock:
                b = self.budget
                bundle = bundle_mod.build(self.ws, ph, b)
            if host == "mock":
                v = self._dispatch_mock(pid, ph, bundle)
            elif host in dispatch_mod.BG_HOSTS:
                ph_copy = dict(ph, _host=host)
                v = self._dispatch_host_bg(pid, ph_copy, bundle)
            else:
                v = self._dispatch_host_file(pid, bundle)
            with state_lock:
                self.log.emit(pid, "parallel_phase_finished", {"verdict": v.v})
            return pid, v

        with ThreadPoolExecutor(max_workers=min(max_workers, len(pids))) as ex:
            for pid, v in ex.map(_exec_one, pids):
                results[pid] = v
        return results

    def run(self, max_steps: int = 400, max_polls: int = 4320) -> dict:
        """Loop boundaries until terminal. Polls (await_host) don't consume the
        step budget — max_polls caps a stuck child at ~6h (5s throttle)."""
        polls = 0
        steps = 0
        while steps < max_steps:
            r = self.step()
            if r["status"] in ("halted", "retry_wait"):
                polls += 1
                if polls > max_polls:
                    self.rs.status = "paused_blocked"
                    self.rs.update(reason_code=f"host_poll_cap_{r.get('phase')}")
                    self.rs.write()
                    return {"status": "error", "phase": r.get("phase"),
                            "notes": "host job stuck past poll cap"}
                if r["status"] == "retry_wait":
                    time.sleep(min(5.0, max(0.0, float(r.get("retry_after_s") or 0.0))))
                continue
            polls = 0
            steps += 1
            if r["status"] in ("done", "blocked", "error", "blocked_checkpoint"):
                return r
        return {"status": "max_steps"}


def _kill_host_child(pid: int) -> None:
    """Kill a host process group started with ``start_new_session=True``."""
    try:
        os.killpg(pid, signal.SIGKILL)
    except (AttributeError, ProcessLookupError):
        try:
            os.kill(pid, signal.SIGKILL)
        except ProcessLookupError:
            pass


def _child_alive(pid: int) -> bool:
    """Liveness for host-adapter children. os.kill(pid, 0) LIES for zombies —
    an exited child the kernel loop hasn't reaped still "exists". So: try
    waitpid(WNOHANG) for our own children (reaps+detects exit); signal-0 probe
    for external pids."""
    try:
        r, _ = os.waitpid(pid, os.WNOHANG)
        if r == pid:
            return False  # our child exited (and was just reaped)
        if r == 0:
            return True   # our child still running
    except ChildProcessError:
        pass  # not our child — probe instead
    try:
        os.kill(pid, 0)
        return True
    except (ProcessLookupError, ValueError):
        return False
    except PermissionError:
        return True  # exists, not ours to signal


def _ord(ph) -> int:
    m = re.match(r"^(\d+)", str(ph.get("id", "")))
    return int(m.group(1)) if m else 0


def _tail(p: Path, n: int) -> str:
    try:
        return p.read_text()[-n:]
    except Exception:
        return ""


def _json_candidates(raw: str):
    """Extract balanced JSON objects from noisy text (string-literal-aware)."""
    return reversed(verdict_io.balanced_json_objects(raw))


def _first_json(raw: str) -> str:
    """Result-bearing JSON object from host stdout (delegated to verdict_io)."""
    return verdict_io.first_json(raw)
