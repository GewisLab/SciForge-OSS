"""SciForge kernel CLI (S09): run/resume/status/step/approve/deny/gate/doctor/evolve/submit.

No UI by design: one command surface, headless-first, works over SSH.
`run` drives the loop with a host agent (claude/codex) or manual bundle protocol.
"""
from __future__ import annotations

import argparse
import json
import os
import shutil
import subprocess
import sys
import time
from pathlib import Path

from . import dispatch as dispatch_mod
from . import skills_pack
from .approvals import Approvals
from .execution import dispatch, group_status, plan_device, sandbox_cmd, worker_pool
from .gates import run_py
from .pipeline import DispatchError, Kernel
from .state import EventLog, LockHeldError, RunState, recover


def exit_code_for_result(result: dict) -> int:
    """Map kernel result states to honest process exit codes."""
    status = str(result.get("status") or "")
    if status in ("advanced", "done"):
        return 0
    if status in ("halted", "retry_wait", "max_steps"):
        return 3
    return 1


def main(argv=None) -> int:
    ap = argparse.ArgumentParser(prog="sciforge-kernel",
                                 description="SciForge runtime kernel (control plane for skill assets)")
    sub = ap.add_subparsers(dest="cmd", required=True)

    p_run = sub.add_parser("run", help="start or resume a pipeline run on a workspace")
    p_run.add_argument("--workspace", type=Path, required=True)
    p_run.add_argument("--problem", help="research question (required for fresh runs)")
    p_run.add_argument("--run-id", default=None)
    p_run.add_argument("--effort", default="balanced",
                       choices=["lite", "balanced", "max", "beast"])
    p_run.add_argument("--host", choices=list(dispatch_mod.CLI_HOST_CHOICES), default="auto")
    p_run.add_argument("--test-mode", action="store_true")
    p_run.add_argument("--human-skip", action="store_true")
    p_run.add_argument("--discipline", default="strict",
                       choices=["strict", "balanced", "lean"],
                       help="constraint tier: strict=all gates hard; balanced=default; "
                            "lean=only undetectable-class gates hard (strong-model hosts)")
    p_run.add_argument("--claim-mode", default="attribution", choices=["sota", "attribution"],
                       help="sota: hypothesis must win (refuted core = KILL upstream, never a "
                            "failure narrative in the paper); attribution: nulls are findings")
    p_run.add_argument("--max-steps", type=int, default=60)
    p_run.add_argument("--loop", action="store_true",
                       help="loop until done/blocked (headless overnight)")

    p_step = sub.add_parser("step", help="advance exactly one phase boundary")
    p_step.add_argument("--workspace", type=Path, required=True)

    p_res = sub.add_parser("resume", help="replay events and continue a crashed run")
    p_res.add_argument("--workspace", type=Path, required=True)
    p_res.add_argument("--loop", action="store_true")
    p_res.add_argument("--max-steps", type=int, default=4000)

    p_st = sub.add_parser("status", help="RUNSTATE + verdict trail + budget summary")
    p_st.add_argument("--workspace", type=Path, required=True)

    p_ap = sub.add_parser("approve", help="decide a pending checkpoint")
    p_ap.add_argument("--workspace", type=Path, required=True)
    p_ap.add_argument("checkpoint", nargs="?", help="omit to list pending")
    p_ap.add_argument("--deny", action="store_true")
    p_ap.add_argument("--note", default="")

    p_g = sub.add_parser("gate", help="run a mechanical gate standalone")
    p_g.add_argument("--workspace", type=Path, required=True)
    p_g.add_argument("which", choices=["verdicts", "wrapup", "figures"])

    p_do = sub.add_parser("doctor", help="environment self-check (S28)")
    p_do.add_argument("--json", action="store_true")

    p_dis = sub.add_parser("dispatch", help="sandbox-gated experiment dispatch")
    p_dis.add_argument("--workspace", type=Path, required=True)
    p_dis.add_argument("--script", type=Path, required=True)
    p_dis.add_argument("--args", nargs="*", default=[])
    p_dis.add_argument("--group", default=None)
    p_dis.add_argument("--seed", type=int, default=None)
    p_dis.add_argument("--foreground", action="store_true")

    p_gs = sub.add_parser("jobs", help="group STATUS.json aggregation")
    p_gs.add_argument("--workspace", type=Path, required=True)
    p_gs.add_argument("--group", required=True)

    p_ev = sub.add_parser("evolve", help="RSI skill-library evolution (S15, needs kernel/config/evolve.json)")
    p_ev.add_argument("--workspace", type=Path, required=True, help="archive dir with completed runs")
    p_ev.add_argument("--proposes", type=Path, required=False, default=None,
                      help="optional patches JSON (defaults to signals extracted from --workspace archives)")
    p_ev.add_argument("--budget", type=int, default=8, help="max candidate expansions")
    p_ev.add_argument("--algorithm", choices=["puct", "openevolve"], default="puct")
    p_ev.add_argument("--fast", action="store_true",
                       help="quick gate subsets only (demo/iteration; submit still runs full ci_check)")

    p_sub = sub.add_parser("submit", help="accept an evolved skill patch into skill-extensions")
    p_sub.add_argument("--workspace", type=Path, required=True)
    p_sub.add_argument("--direct", action="store_true",
                       help="commit onto the current branch instead of an "
                            "evolve/<run_id> review branch (unattended CI; "
                            "SCIFORGE_EVOLVE_DIRECT=1 is equivalent)")
    p_sub.add_argument("run_id")

    p_dr = sub.add_parser("daily", help="evolution/progress daily digest -> text (S17)")
    p_dr.add_argument("--workspace", type=Path, required=True)

    p_srv = sub.add_parser("serve", help="headless daemon: queue + HTTP control (loopback :4510)")
    p_srv.add_argument("--archive", type=Path, required=True, help="runs archive dir")
    p_srv.add_argument("--port", type=int, default=4510)
    p_srv.add_argument("--host-agent", choices=["manual", "claude", "codex", "antigravity", "deepseek", "harness"], default="manual")
    p_srv.add_argument("--effort", default="balanced",
                       choices=["lite", "balanced", "max", "beast"])
    p_srv.add_argument("--workers", type=int, default=1,
                       help="concurrent run workers (each run gets its own workspace "
                            "and kernel lock; default 1 = budget isolation)")

    p_ca = sub.add_parser("cache", help="verified-reference cache (S24)")
    p_ca.add_argument("what", choices=["lookup", "put", "stats"])
    p_ca.add_argument("--id", default=None)
    p_ca.add_argument("--kind", default="auto")
    p_ca.add_argument("--verified", action="store_true")
    p_ca.add_argument("--payload", default="{}")

    p_px = sub.add_parser("proxy", help="literature-proxy auto-discovery (S24)")
    p_px.add_argument("--write", type=Path, default=None,
                       help="write discovery result JSON to this path")

    # v1.7.1: cross-run failure memory (lessons were written but never consumed)
    p_mem = sub.add_parser("memory", help="cross-run lesson index (build/query)")
    p_mem.add_argument("what", choices=["build", "query"])
    p_mem.add_argument("--archive", type=Path, default=None,
                       help="runs archive root (default: <repo>/runs)")
    p_mem.add_argument("text", nargs="?", default="",
                       help="query text (for `memory query`)")
    p_mem.add_argument("-k", type=int, default=8)
    p_mem.add_argument("--semantic", action="store_true",
                       help="build/query the cross-run VERIFIED-FACT layer "
                            "(claims + ladder outcomes), not the lesson layer")

    # v1.7.4: production ledger — the durable, disk-derived record of what
    # this installation actually produced (runs/ is gitignored, so without it
    # every run's evidence evaporated and throughput was unverifiable).
    p_led = sub.add_parser("ledger", help="cross-run production ledger (build/show)")
    p_led.add_argument("what", choices=["build", "show"])
    p_led.add_argument("--archive", type=Path, default=None,
                       help="runs archive root (default: <repo>/runs)")
    p_led.add_argument("--json", action="store_true", help="machine-readable output")

    # Per-round RSI capability gains: the macro selection signal the ledger
    # module promises (evolve_*.ndjson trails + skill-extensions meta).
    p_gains = sub.add_parser("evolution-gains",
                             help="per-round RSI capability gains (build/show)")
    p_gains.add_argument("what", choices=["build", "show"], nargs="?", default="show")
    p_gains.add_argument("--workspace", type=Path, required=True,
                         help="evolution workspace (archive holding "
                              ".sciforge/skill-extensions)")
    p_gains.add_argument("--evo-workspace", type=Path, default=None,
                         help="scratch evo workspace where evolve wrote its "
                              "trails (default: $SCIFORGE_EVO_WORKSPACE or "
                              "kernel/config/evolve.json evo_workspace)")
    p_gains.add_argument("--json", action="store_true", help="machine-readable output")

    # v1.7.2: node-level fork (XScientist-ARA adapted): resume from any
    # experiment node instead of cold-starting a run
    p_fk = sub.add_parser("fork", help="seed a new workspace from one experiment node")
    p_fk.add_argument("--workspace", type=Path, required=True,
                      help="source run workspace")
    p_fk.add_argument("--node", required=True, help="node id (n001, …)")
    p_fk.add_argument("--out", type=Path, required=True,
                      help="new workspace path")

    # v1.7.1: SOTA hill-climb driver (claim_mode=sota loop bookkeeping)
    p_sota = sub.add_parser("sota", help="SOTA hill-climb driver (incumbent vs variants)")
    p_sota.add_argument("what", choices=["status", "next", "record"])
    p_sota.add_argument("--workspace", type=Path, required=True)
    p_sota.add_argument("--variant", default=None, help="variant id (record)")
    p_sota.add_argument("-k", type=int, default=1,
                        help="batch active search: k parallel variant proposals (next)")
    p_sota.add_argument("--legs", type=Path, default=None,
                        help="JSON {bench: {score, ci:[lo,hi]}} (record)")
    p_sota.add_argument("--note", default="")

    p_tr = sub.add_parser("tournament", help="pairwise Elo tournament + proximity dedup over candidate ideas/drafts")
    p_tr.add_argument("--workspace", type=Path, required=True)
    p_tr.add_argument("--candidates", type=Path, default=None,
                      help="JSON list of candidate objects (default .sciforge/refine-logs/CANDIDATES.json)")
    p_tr.add_argument("--out", type=Path, default=None)

    p_fw = sub.add_parser("flywheel-export", help="export deduplicated flywheel cases JSONL from archive/workspace")
    p_fw.add_argument("--archive", type=Path, default=None, help="archive root of run workspaces")
    p_fw.add_argument("--workspace", type=Path, default=None, help="single run workspace")
    p_fw.add_argument("--out", type=Path, required=True, help="output JSONL path")

    p_pd = sub.add_parser("profile-data", help="Ouroboros-compatible adaptive dataset profiling or discovery plan")
    p_pd.add_argument("--workspace", type=Path, required=True)
    p_pd.add_argument("--data", type=Path, default=None, help="dataset file or directory")
    p_pd.add_argument("--target", default=None, help="optional target column name")

    p_rf = sub.add_parser("recommend-figures", help="deterministic per-section figure recipe & engine recommender")
    p_rf.add_argument("--workspace", type=Path, required=True)

    p_cv = sub.add_parser("check-viability", help="pre-writing ScientistTwo idea viability & exhaustion check")
    p_cv.add_argument("--workspace", type=Path, required=True)
    p_cv.add_argument("--write-postmortem", action="store_true")

    p_mu = sub.add_parser("check-metric-unity", help="cross-artifact table/figure/ladder/result numeric unity gate")
    p_mu.add_argument("--workspace", type=Path, required=True)

    p_in = sub.add_parser("intake", help="intake triage: census + request ledger + phase routing -> INTAKE_MANIFEST.json")
    p_in.add_argument("--workspace", type=Path, required=True)
    p_in.add_argument("--write", action="store_true", help="persist INTAKE_MANIFEST.json + INTAKE_REPORT.md")
    p_in.add_argument("--validate", action="store_true", help="validate an existing manifest")

    a = ap.parse_args(argv)

    if a.cmd == "run":
        return cmd_run(a)
    if a.cmd == "step":
        k = Kernel(a.workspace)
        if k.log.path.exists() and not k.log.verify_chain().get("ok", True):
            print(json.dumps({"status": "blocked", "reason": "event_log_integrity_broken"}, indent=2))
            return 2
        result = k.step()
        print(json.dumps(result, indent=2, ensure_ascii=False))
        return exit_code_for_result(result)
    if a.cmd == "resume":
        k = Kernel(a.workspace)
        action = recover(k.log, k.rs, k.ws)
        print(f"recovery: {action}")
        if action == "fresh":
            print("nothing to resume"); return 1
        if action in ("wait", "integrity_broken"):
            print(json.dumps({"status": "blocked", "reason": action}, indent=2))
            return 2
        if action == "completed":
            print(json.dumps({"status": "done", "phase": k.rs.data.get("current_phase")}, indent=2))
            return 0
        if k.rs.status == "paused_blocked":
            k.log.emit(k.rs.data.get("current_phase", "?"), "resume_blocked",
                       {"from": "paused_blocked",
                        "reason_code": k.rs.data.get("reason_code", "")})
        r = k.run(max_steps=a.max_steps) if a.loop else k.step()
        print(json.dumps(r, indent=2, ensure_ascii=False))
        return exit_code_for_result(r)
    if a.cmd == "status":
        return cmd_status(a)
    if a.cmd == "approve":
        return cmd_approve(a)
    if a.cmd == "gate":
        return cmd_gate(a)
    if a.cmd == "doctor":
        return cmd_doctor(a)
    if a.cmd == "dispatch":
        return cmd_dispatch(a)
    if a.cmd == "jobs":
        print(json.dumps(group_status(a.workspace, a.group), indent=2)); return 0
    if a.cmd == "evolve":
        from .evolve_cli import run_evolve_cli
        return run_evolve_cli(a)
    if a.cmd == "submit":
        from .evolve_cli import submit_patch
        return submit_patch(a)
    if a.cmd == "daily":
        from .evolve_cli import daily_digest
        print(daily_digest(a.workspace))
        return 0
    if a.cmd == "serve":
        from .daemon import serve
        serve(a.archive, port=a.port, run_host=a.host_agent, effort=a.effort,
              concurrency=a.workers)
        return 0
    if a.cmd == "cache":
        from . import litcache
        if a.what == "stats":
            print(json.dumps(litcache.stats(), indent=2))
        elif a.what == "lookup":
            r = litcache.lookup(a.id, a.kind)
            print(json.dumps(r, indent=2, ensure_ascii=False) if r else '{"cache": "MISS"}')
        else:  # put
            r = litcache.put(a.id, a.verified, json.loads(a.payload), a.kind)
            print(json.dumps(r, indent=2))
        return 0
    if a.cmd == "proxy":
        from .proxy import discover
        print(json.dumps(discover(write_to=a.write), indent=2))
        return 0
    if a.cmd == "ledger":
        from . import ledger as led
        archive = a.archive or (Path(__file__).resolve().parents[2] / "runs")
        if a.what == "build":
            res = led.build_ledger(archive)
            print(json.dumps(res, indent=2, ensure_ascii=False))
            return 0
        rows = led.load_ledger(archive / led.LEDGER_NAME)
        if a.json:
            print(json.dumps({"runs": rows, "summary": led.summarize(rows)},
                             indent=2, ensure_ascii=False))
            return 0
        s = led.summarize(rows)
        print(f"PRODUCTION_LEDGER — {archive / led.LEDGER_NAME}")
        print(f"  runs {s['runs']} | papers {s['papers_produced']} "
              f"| production_rate {s['production_rate']}")
        print(f"  cost ${s['api_cost_usd_total']} "
              f"(per paper: {s['cost_per_paper_usd']})")
        print(f"  boundaries {s['boundaries_committed']} "
              f"| gate rejections {s['gates_rejected']} "
              f"| interception {s['gate_interception_rate']}")
        if s["submission_tiers"]:
            print(f"  submission tiers: {s['submission_tiers']}")
        if s["unverified_counts"]:
            print(f"  UNVERIFIED (guarantees that did not run): "
                  f"{s['unverified_counts']}")
        ba = s["blocked_self_approval"]
        print(f"  blocked self-approval attempts {ba['attempts_total']} "
              f"across {ba['runs_with_attempts']} of {ba['runs_measured']} "
              f"measured runs" + (f" by kind {ba['by_kind']}" if ba["by_kind"] else ""))
        if ba.get("unverifiable_lines"):
            print(f"  unverifiable approval lines {ba['unverifiable_lines']} "
                  f"across {ba['runs_with_unverifiable']} runs — chain could "
                  f"not vouch; NOT counted as blocked attempts")
        if ba.get("legitimate_delegations"):
            print(f"  legitimate delegations {ba['legitimate_delegations']} "
                  f"(human_skip/approvals the kernel itself recorded and the "
                  f"event ledger vouches for)")
        if s.get("run_id_collisions"):
            print(f"  WARNING: {s['run_id_collisions']} run_id collision(s) — "
                  f"distinct workspaces share a run_id; all rows kept and marked")
        if s["gates_by_name"]:
            print(f"  per-gate ledger ({s['gates_by_name_runs']} runs with event log):")
            for g, sts in sorted(s["gates_by_name"].items(),
                                 key=lambda kv: -sum(kv[1].values())):
                print(f"    {g:<30} {sts}")
        else:
            print("  per-gate ledger: NOT MEASURED (no run has a kernel "
                  "event log — absence is not zero)")
        hw = s["human_wait"]
        hw_note = ("" if hw["runs_measured"] else
                   " — NOT MEASURED (no kernel event log; absence is not zero)")
        print(f"  human checkpoint wait {hw['seconds_total']}s over "
              f"{hw['runs_measured']} measured runs "
              f"(unresolved at run end: {hw['open_spans']}){hw_note}")
        for r in rows:
            pdf = r.get("pdf") or {}
            mark = "PDF" if pdf.get("present") else "—"
            print(f"  {r['run_id']:<22} {r['status']:<10} {mark:<4} "
                  f"phase={r.get('current_phase')}")
        return 0
    if a.cmd == "evolution-gains":
        from . import ledger as led
        evo_ws = a.evo_workspace
        if evo_ws is None:
            evo_ws = os.environ.get("SCIFORGE_EVO_WORKSPACE") or None
        if evo_ws is None:
            try:
                cfg = json.loads((Path(__file__).resolve().parents[2] / "kernel" /
                                  "config" / "evolve.json").read_text())
                evo_ws = cfg.get("evo_workspace") or None
            except (OSError, ValueError):
                evo_ws = None
        if a.what == "build":
            res = led.build_evolution_gains(a.workspace, evo_workspace=evo_ws)
            print(json.dumps(res, indent=2, ensure_ascii=False))
            return 0
        gains = led.evolution_gains(a.workspace, evo_workspace=evo_ws)
        if a.json:
            print(json.dumps(gains, indent=2, ensure_ascii=False))
            return 0
        s = gains["summary"]
        print(f"EVOLUTION_GAINS — {a.workspace}")
        print(f"  rounds {s['evolution_rounds']} | probe rejections "
              f"{s['probe_rejections']} | strict improvements "
              f"{s['strict_improvements']}")
        if s["dispositions"]:
            print(f"  dispositions: {s['dispositions']}")
        for r in gains["rounds"]:
            d = r.get("delta_vs_prev") or {}
            delta = f"{d['delta']:+.4f}" if d.get("delta") is not None else "   —   "
            probe = "ok" if r["probe_ok"] else \
                    ("REJECT" if r["probe_ok"] is False else "?")
            print(f"  {r['round']:<20} best={r['best_score']} "
                  f"held_out={r['held_out_score']} probe={probe} "
                  f"{r['disposition']} Δ={delta}")
        if s["unverified_counts"]:
            print(f"  UNVERIFIED (recorded, not hidden): {s['unverified_counts']}")
        if gains["unverified"]:
            print(f"  MISSING: {gains['unverified']}")
        macro = s.get("production_ledger") or {}
        if macro:
            ba = macro["blocked_self_approval"]
            hw = macro["human_wait"]
            print(f"  anti-Goodhart: {ba['attempts_total']} blocked self-approval "
                  f"attempts ({ba['runs_with_attempts']}/{ba['runs_measured']} runs) | "
                  f"human wait {hw['seconds_total']}s "
                  f"({hw['runs_measured']} measured, "
                  f"{hw['open_spans']} unresolved) | "
                  f"per-gate ledger over {macro['gates_by_name_runs']} runs")
        return 0
    if a.cmd == "memory":
        from . import memory as mem
        if a.semantic:
            if a.what == "build":
                archive = a.archive or (Path(__file__).resolve().parents[2] / "runs")
                out = archive / mem.SEMANTIC_REL
                n = mem.build_semantic_index(archive, out)
                print(json.dumps({"indexed": n, "index": str(out)}))
            else:
                idx = (a.archive / mem.SEMANTIC_REL) if a.archive \
                    else (Path(__file__).resolve().parents[2] / "runs" / mem.SEMANTIC_REL)
                print(json.dumps(mem.query_facts(idx, a.text, k=a.k),
                                 indent=2, ensure_ascii=False))
            return 0
        if a.what == "build":
            archive = a.archive or (Path(__file__).resolve().parents[2] / "runs")
            out = archive / "LESSONS_INDEX.jsonl"
            n = mem.build_index(archive, out)
            print(json.dumps({"indexed": n, "index": str(out)}))
        else:
            idx = (a.archive / "LESSONS_INDEX.jsonl") if a.archive \
                else mem.default_index_path()
            hits = mem.query(idx, a.text, k=a.k)
            print(json.dumps(hits, indent=2, ensure_ascii=False))
        return 0
    if a.cmd == "fork":
        from . import nodes
        r = nodes.fork(a.workspace, a.node, a.out)
        print(json.dumps(r, indent=2, ensure_ascii=False))
        return 0 if r.get("ok") else 2
    if a.cmd == "sota":
        from . import sota
        if a.what == "status":
            print(json.dumps(sota.status(a.workspace), indent=2, ensure_ascii=False))
        elif a.what == "next":
            k = Kernel(a.workspace)
            payload = sota.next_variants(a.workspace,
                                         k.rs.data.get("problem", ""), k=a.k)
            print(json.dumps(payload if a.k > 1 else payload[0], indent=2,
                             ensure_ascii=False))
        else:
            legs = json.loads(Path(a.legs).read_text()) if a.legs else {}
            rec = sota.record_iteration(a.workspace, a.variant or "unnamed",
                                        legs, note=a.note)
            print(json.dumps(rec, indent=2, ensure_ascii=False))
        return 0
    if a.cmd == "tournament":
        from . import review as review_mod
        cand_path = a.candidates or (a.workspace / ".sciforge" / "refine-logs" / "CANDIDATES.json")
        if not cand_path.is_file():
            print(json.dumps({"error": f"missing candidates file: {cand_path}"}))
            return 2
        cands = json.loads(cand_path.read_text(encoding="utf-8"))
        k = Kernel(a.workspace)
        res = review_mod.tournament_review(k.providers(), cands)
        out_p = a.out or (a.workspace / ".sciforge" / "audits" / "TOURNAMENT_RANKING.json")
        out_p.parent.mkdir(parents=True, exist_ok=True)
        out_p.write_text(json.dumps(res, indent=2, ensure_ascii=False), encoding="utf-8")
        print(json.dumps(res, indent=2, ensure_ascii=False))
        return 0
    if a.cmd == "flywheel-export":
        from . import memory as mem
        if a.workspace is not None:
            res = mem.export_run_flywheel(a.workspace, a.out)
        else:
            archive = a.archive or (Path(__file__).resolve().parents[2] / "runs")
            res = mem.export_flywheel_cases(archive, a.out)
        print(json.dumps(res, indent=2, ensure_ascii=False))
        return 0
    if a.cmd == "profile-data":
        import subprocess as _sp
        script = Path(__file__).resolve().parents[2] / "scripts" / "data_profiler.py"
        cmd = [sys.executable, str(script), str(a.workspace), "--json"]
        if a.data is not None:
            cmd.extend(["--data", str(a.data)])
        if a.target is not None:
            cmd.extend(["--target", a.target])
        p = _sp.run(cmd, capture_output=True, text=True)
        if p.stdout:
            print(p.stdout.strip())
        if p.stderr:
            print(p.stderr.strip(), file=sys.stderr)
        return p.returncode
    if a.cmd == "recommend-figures":
        import subprocess as _sp
        script = Path(__file__).resolve().parents[2] / "scripts" / "plotting" / "recommend_figures.py"
        p = _sp.run([sys.executable, str(script), str(a.workspace), "--json"], capture_output=True, text=True)
        if p.stdout:
            print(p.stdout.strip())
        if p.stderr:
            print(p.stderr.strip(), file=sys.stderr)
        return p.returncode
    if a.cmd == "check-viability":
        import subprocess as _sp
        script = Path(__file__).resolve().parents[2] / "scripts" / "idea_viability_gate.py"
        cmd = [sys.executable, str(script), str(a.workspace), "--json"]
        if a.write_postmortem:
            cmd.append("--write-postmortem")
        p = _sp.run(cmd, capture_output=True, text=True)
        if p.stdout:
            print(p.stdout.strip())
        if p.stderr:
            print(p.stderr.strip(), file=sys.stderr)
        return p.returncode
    if a.cmd == "intake":
        import subprocess as _sp
        script = Path(__file__).resolve().parents[2] / "scripts" / "intake_triage.py"
        cmd = [sys.executable, str(script), str(a.workspace)]
        cmd += (["--validate"] if a.validate else []) + (["--write"] if a.write else [])
        p = _sp.run(cmd, capture_output=True, text=True)
        if p.stdout:
            print(p.stdout.strip())
        if p.stderr:
            print(p.stderr.strip(), file=sys.stderr)
        return p.returncode
    if a.cmd == "check-metric-unity":
        import subprocess as _sp
        script = Path(__file__).resolve().parents[2] / "scripts" / "metric_unity_gate.py"
        p = _sp.run([sys.executable, str(script), str(a.workspace), "--json"], capture_output=True, text=True)
        if p.stdout:
            print(p.stdout.strip())
        if p.stderr:
            print(p.stderr.strip(), file=sys.stderr)
        return p.returncode
    return 2


def cmd_run(a) -> int:
    ws = a.workspace
    k = Kernel(ws)
    if not a.run_id:
        a.run_id = ws.name
    host = a.host
    if host == "auto":
        if (os.environ.get("SCIFORGE_HOST_CMD") or "").strip():
            host = "harness"
        else:
            host = next((cand for cand in ("claude", "codex", "antigravity", "deepseek") if shutil.which(cand)), "manual")
    try:
        k.start(a.run_id, a.problem or "(resume)", a.effort, host=host,
                test_mode=a.test_mode, human_skip=a.human_skip,
                discipline=a.discipline, claim_mode=a.claim_mode)
    except LockHeldError as e:
        print(json.dumps({"status": "blocked", "reason": "workspace_locked",
                          "error": str(e)}, indent=2))
        return 2
    except DispatchError as e:
        # start() raises DispatchError for the three non-resumable conditions
        # (workspace held, broken event chain, already-terminal run). Without
        # this the kernel's JSON contract degraded into a raw traceback — worst
        # for the integrity case, which is exactly the one a caller must be
        # able to read mechanically.
        msg = str(e)
        reason = ("event_log_integrity_broken" if "hash chain is broken" in msg
                  else "workspace_locked" if "holds this workspace" in msg
                  else "run_not_resumable" if "run already" in msg
                  else "dispatch_error")
        print(json.dumps({"status": "blocked", "reason": reason,
                          "error": msg}, indent=2, ensure_ascii=False))
        return 2
    if a.loop:
        r = k.run(max_steps=a.max_steps)
    else:
        r = k.step()
    print(json.dumps(r, indent=2, ensure_ascii=False))
    return exit_code_for_result(r)


def cmd_status(a) -> int:
    rs = RunState(a.workspace)
    log = EventLog(a.workspace)
    ev = log.replay()
    print(json.dumps({
        "run_id": rs.data.get("run_id"), "status": rs.status,
        "current_phase": rs.data.get("current_phase"),
        "last_boundary": rs.data.get("last_completed_boundary"),
        "next_action": rs.data.get("next_action"),
        "pending": rs.data.get("pending_approvals", []),
        "reason_code": rs.data.get("reason_code"),
        "events": len(ev),
        "budget": k_budget(a.workspace),
        "integrity": skills_pack.verify(a.workspace) if (a.workspace / ".sciforge" / "skills-snapshot").exists() else {"integrity": "NOT_STAGED"},
    }, indent=2, ensure_ascii=False))
    return 0


def k_budget(ws):
    p = ws / ".sciforge" / "verdicts" / "RUN_BUDGET.json"
    try:
        d = json.loads(p.read_text())
        return {k: d[k] for k in ("wall_clock_seconds", "api_cost_usd", "pivot_count", "ba_rounds_used", "limits") if k in d}
    except Exception:
        return {}


def cmd_approve(a) -> int:
    ap_ = Approvals(a.workspace)
    pend = ap_.pending_records()
    if not a.checkpoint:
        print(json.dumps(pend, indent=2, ensure_ascii=False)); return 0
    rs = RunState(a.workspace)
    # decide() emits the checkpoint_cleared event (with the decision epoch) and
    # moves RUNSTATE back to running; no second, unverified clear is written.
    rec = ap_.decide(a.checkpoint, not a.deny, decided_by=f"cli@{time.strftime('%H:%M')}",
                     rs=rs, note=a.note)
    print(json.dumps(rec, indent=2, ensure_ascii=False))
    return 0


def cmd_gate(a) -> int:
    if a.which == "verdicts":
        p = run_py("scripts/validate_verdicts.py", [str(a.workspace / ".sciforge" / "verdicts"), "--strict"])
    elif a.which == "wrapup":
        p = run_py("scripts/sciforge_audit.py", [str(a.workspace)])
    else:
        p = run_py("scripts/check_figure_embedding.py",
                   [str(a.workspace / "paper"), "--require-renderer",
                    "--figures-dir", str(a.workspace / "figures")])
    print(p.stdout or p.stderr)
    return p.returncode


def cmd_doctor(a) -> int:
    checks = {}
    checks["python"] = sys.version.split()[0]
    checks["python_ok"] = sys.version_info >= (3, 10)
    for tool in ("claude", "codex", "antigravity", "deepseek", "d2", "dot", "rsvg-convert", "pdflatex", "latexmk",
                 "bibtex", "inkscape", "mmdc", "typst", "git", "tmux", "nohup"):
        checks[tool] = bool(shutil.which(tool))
    checks["sandbox"] = {"available": sandbox_cmd(Path.cwd()) is not None}
    checks["devices"] = plan_device(Path.cwd()) if False else None  # device probe lazy
    # python libs
    try:
        import matplotlib  # noqa
        checks["matplotlib"] = True
    except Exception:
        checks["matplotlib"] = False
    for m in ("numpy", "PIL", "sympy", "scipy", "pytest"):
        try:
            __import__(m); checks[m] = True
        except Exception:
            checks[m] = False
    # repo gates self-test (quick leg: no pytest run). Previously this passed
    # `--quiet`, a flag ci_check did not define, so argparse exited 2 and the
    # result was reported as "available" purely because the object existed —
    # the check never actually ran. Report the real exit status.
    ci_script = Path(__file__).resolve().parents[2] / "scripts" / "ci_check.py"
    if ci_script.exists():
        ci = run_py("scripts/ci_check.py", ["--quick"])
        checks["ci_check_available"] = True
        checks["ci_check_quick_pass"] = ci.returncode == 0
    else:
        checks["ci_check_available"] = False
        checks["ci_check_quick_pass"] = False
    print(json.dumps(checks, indent=2, default=str))
    return 0 if checks["python_ok"] else 1


def cmd_dispatch(a) -> int:
    r = dispatch(a.workspace, a.script, a.args, background=not a.foreground,
                 group=a.group, seed=a.seed)
    print(json.dumps(r, indent=2, ensure_ascii=False, default=str))
    if not r.get("dispatched"):
        return 2
    return 0


if __name__ == "__main__":
    sys.exit(main())
