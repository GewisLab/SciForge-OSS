#!/usr/bin/env python3
"""Multi-backend formal verification CLI for Phase 6a / PROOF_AUDIT integration.

Supports:
  - ``sympy``: symbolic algebraic identities & numerical stress checks (built-in)
  - ``z3``: optional SMT-LIB / z3-solver backend (when installed)
  - ``lean``: optional Lean 4 typechecker backend (when `lean` CLI is on PATH)
  - ``auto``: selects the richest backend available for the input specification

This CLI checks declared obligations; it does not search for proofs or tactics.

Outputs JSON conforming to ``skills/shared-references/schemas/PROOF_AUDIT.schema.json``.
"""
from __future__ import annotations

import argparse
import hashlib
import importlib.util
import json
import shutil
import subprocess
import sys
import tempfile
from datetime import datetime, timezone
from pathlib import Path
from typing import Any


def available_backends() -> dict[str, bool]:
    """Probe which formal verification backends are available in the environment."""
    return {
        "sympy": importlib.util.find_spec("sympy") is not None,
        "z3": (importlib.util.find_spec("z3") is not None) or (shutil.which("z3") is not None),
        "lean": shutil.which("lean") is not None,
    }


def _sha256_file(path: Path) -> str:
    h = hashlib.sha256()
    with open(path, "rb") as fh:
        for chunk in iter(lambda: fh.read(65536), b""):
            h.update(chunk)
    return f"sha256:{h.hexdigest()}"


def _utc_now() -> str:
    return datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


def _verify_sympy(obligations: list[dict[str, Any]]) -> tuple[list[dict], bool]:
    import sympy as sp
    from sympy.parsing.sympy_parser import parse_expr

    results: list[dict] = []
    all_ok = True
    for idx, ob in enumerate(obligations):
        oid = str(ob.get("id", f"step_{idx + 1}"))
        symbols_raw = ob.get("symbols") or []
        if isinstance(symbols_raw, str):
            symbols_raw = [s.strip() for s in symbols_raw.replace(",", " ").split() if s.strip()]
        ns = {s: sp.Symbol(s, real=bool(ob.get("real", True))) for s in symbols_raw}
        assumptions = ob.get("assumptions") or []
        try:
            if "lhs" in ob and "rhs" in ob:
                lhs = parse_expr(str(ob["lhs"]), local_dict=ns)
                rhs = parse_expr(str(ob["rhs"]), local_dict=ns)
                diff = sp.simplify(sp.expand(lhs - rhs))
                passed = bool(diff == 0)
                detail = f"simplify(lhs - rhs) = {diff}"
            elif "expr" in ob:
                expr = parse_expr(str(ob["expr"]), local_dict=ns)
                simp = sp.simplify(expr)
                passed = bool(simp == 0 or simp is sp.true or simp == True)  # noqa: E712
                detail = f"simplify(expr) = {simp}"
            else:
                passed = False
                detail = "missing lhs/rhs or expr"
        except Exception as exc:
            passed = False
            detail = f"sympy error: {exc}"
        if not passed:
            all_ok = False
        results.append({
            "id": oid,
            "backend": "sympy",
            "passed": passed,
            "assumptions": assumptions,
            "detail": detail,
        })
    return results, all_ok


def _verify_z3(obligations: list[dict[str, Any]]) -> tuple[list[dict], bool]:
    if shutil.which("z3") is not None:
        results: list[dict] = []
        all_ok = True
        for idx, ob in enumerate(obligations):
            oid = str(ob.get("id", f"z3_{idx + 1}"))
            smt = str(ob.get("smt2") or "")
            if not smt:
                all_ok = False
                results.append({"id": oid, "backend": "z3", "passed": False,
                                "detail": "missing smt2 payload"})
                continue
            with tempfile.NamedTemporaryFile("w", suffix=".smt2", delete=False) as tf:
                tf.write(smt)
                tpath = Path(tf.name)
            try:
                proc = subprocess.run(["z3", str(tpath)], capture_output=True, text=True, timeout=30)
                out = (proc.stdout + "\n" + proc.stderr).strip()
                expected = str(ob.get("expect", "unsat")).lower()
                passed = proc.returncode == 0 and expected in out.lower().splitlines()
                if not passed:
                    all_ok = False
                results.append({"id": oid, "backend": "z3", "passed": passed, "detail": out[:300]})
            finally:
                tpath.unlink(missing_ok=True)
        return results, all_ok
    if importlib.util.find_spec("z3") is not None:
        import z3 as _z3
        results = []
        all_ok = True
        for idx, ob in enumerate(obligations):
            oid = str(ob.get("id", f"z3_{idx + 1}"))
            smt = str(ob.get("smt2") or "")
            s = _z3.Solver()
            s.from_string(smt)
            res = str(s.check())
            expected = str(ob.get("expect", "unsat"))
            passed = res == expected
            if not passed:
                all_ok = False
            results.append({"id": oid, "backend": "z3", "passed": passed, "detail": res})
        return results, all_ok
    raise RuntimeError("z3 backend unavailable")


def _verify_lean(lean_files: list[Path]) -> tuple[list[dict], bool]:
    if shutil.which("lean") is None:
        raise RuntimeError("lean CLI unavailable")
    results: list[dict] = []
    all_ok = True
    for lf in lean_files:
        proc = subprocess.run(["lean", str(lf)], capture_output=True, text=True, timeout=60)
        passed = proc.returncode == 0
        if not passed:
            all_ok = False
        results.append({
            "id": lf.name,
            "backend": "lean",
            "passed": passed,
            "detail": (proc.stdout + proc.stderr).strip()[:400] or "ok",
        })
    return results, all_ok


def verify_spec(spec: dict[str, Any], *, backend: str = "auto",
                source_files: list[Path] | None = None) -> dict[str, Any]:
    """Run formal verification and return a PROOF_AUDIT.schema.json-compatible record."""
    avail = available_backends()
    obligations = list(spec.get("obligations") or [])
    lean_files = [Path(p) for p in (spec.get("lean_files") or [])]

    chosen = backend
    if backend == "auto":
        if lean_files and avail["lean"]:
            chosen = "lean"
        elif any("smt2" in o for o in obligations) and avail["z3"]:
            chosen = "z3"
        elif avail["sympy"]:
            chosen = "sympy"
        else:
            chosen = "unavailable"

    audited_hashes = {
        str(p): _sha256_file(p) for p in (source_files or []) if p.is_file()
    }
    base = {
        "audit_skill": "theory-derivation",
        "audited_input_hashes": audited_hashes,
        "trace_path": ".sciforge/verdicts/PROOF_AUDIT.trace.json",
        "reviewer_model": f"formal-verifier:{chosen}",
        "reviewer_reasoning": "deterministic_symbolic_or_smt_check",
        "proof_search": False,
        "verification_scope": "declared_obligations_only",
        "generated_at": _utc_now(),
    }

    if chosen == "unavailable" or (chosen != "auto" and not avail.get(chosen, False)):
        return {
            **base,
            "verdict": "NOT_APPLICABLE",
            "reason_code": f"formal_backend_unavailable:{chosen}",
            "summary": f"Requested formal backend '{chosen}' is unavailable in this environment.",
            "details": {"backend_requested": backend, "backend_used": chosen,
                        "available_backends": avail, "results": []},
        }

    if chosen == "sympy":
        results, all_ok = _verify_sympy(obligations)
    elif chosen == "z3":
        results, all_ok = _verify_z3(obligations)
    elif chosen == "lean":
        results, all_ok = _verify_lean(lean_files)
    else:
        raise ValueError(f"Unsupported backend: {chosen}")

    if not results:
        return {
            **base,
            "verdict": "WARN",
            "reason_code": "no_formal_obligations",
            "summary": "No formal proof obligations provided.",
            "details": {"backend_requested": backend, "backend_used": chosen,
                        "available_backends": avail, "results": []},
        }

    n_pass = sum(1 for r in results if r["passed"])
    n_fail = len(results) - n_pass
    return {
        **base,
        "verdict": "PASS" if all_ok else "FAIL",
        "reason_code": "formal_obligations_verified" if all_ok else "formal_obligation_failed",
        "summary": f"{chosen}: {n_pass}/{len(results)} proof obligations verified.",
        "details": {
            "backend_requested": backend,
            "backend_used": chosen,
            "available_backends": avail,
            "passed_steps": n_pass,
            "failed_steps": n_fail,
            "results": results,
        },
    }


def self_test() -> dict[str, Any]:
    """Built-in verification self-test: valid PASS + >= 2 distinct FAIL probes."""
    avail = available_backends()
    pass_case = verify_spec({
        "obligations": [
            {"id": "binomial_sq", "symbols": ["x", "y"],
             "lhs": "(x + y)**2", "rhs": "x**2 + 2*x*y + y**2"},
            {"id": "euler_var", "symbols": ["a", "b"],
             "lhs": "(a - b)*(a + b)", "rhs": "a**2 - b**2"},
        ]
    }, backend="sympy")
    fail_identity = verify_spec({
        "obligations": [
            {"id": "bad_identity", "symbols": ["x", "y"],
             "lhs": "(x + y)**2", "rhs": "x**2 + y**2"},
        ]
    }, backend="sympy")
    fail_malformed = verify_spec({
        "obligations": [
            {"id": "malformed_expr", "symbols": ["x"], "expr": "1 / ("},
        ]
    }, backend="sympy")
    missing_z3 = verify_spec({"obligations": [{"id": "s", "smt2": "(check-sat)"}]}, backend="z3")
    ok = (
        pass_case["verdict"] == "PASS"
        and fail_identity["verdict"] == "FAIL"
        and fail_malformed["verdict"] == "FAIL"
        and (avail["z3"] or missing_z3["verdict"] == "NOT_APPLICABLE")
    )
    return {
        "ok": ok,
        "available_backends": avail,
        "pass_case_verdict": pass_case["verdict"],
        "fail_case_verdict": fail_identity["verdict"],
        "fail_identity_verdict": fail_identity["verdict"],
        "fail_malformed_verdict": fail_malformed["verdict"],
        "z3_probe_verdict": missing_z3["verdict"],
    }


def main(argv: list[str] | None = None) -> int:
    ap = argparse.ArgumentParser(description="SciForge-OSS multi-backend formal proof verifier")
    ap.add_argument("spec", nargs="?", type=Path, help="JSON proof obligation spec file")
    ap.add_argument("--backend", choices=("auto", "sympy", "z3", "lean"), default="auto")
    ap.add_argument("--out", type=Path, default=None, help="Optional PROOF_AUDIT.json output path")
    ap.add_argument("--self-test", action="store_true", help="Run built-in verifier self-test")
    args = ap.parse_args(argv)

    if args.self_test:
        res = self_test()
        print(json.dumps(res, indent=2))
        return 0 if res["ok"] else 1

    if not args.spec or not args.spec.is_file():
        ap.error("provide an existing spec JSON path or pass --self-test")

    spec = json.loads(args.spec.read_text(encoding="utf-8"))
    report = verify_spec(spec, backend=args.backend, source_files=[args.spec])
    if args.out is not None:
        args.out.parent.mkdir(parents=True, exist_ok=True)
        args.out.write_text(json.dumps(report, indent=2) + "\n", encoding="utf-8")
    print(json.dumps(report, indent=2))
    return 0 if report["verdict"] in ("PASS", "NOT_APPLICABLE") else 1


if __name__ == "__main__":
    raise SystemExit(main())
