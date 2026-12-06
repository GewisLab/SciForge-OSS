"""Host dispatch policy: tiered model routing, allowed-tools scoping, guardrails & stall checks.

Keeps `pipeline.py` focused on the state machine while enforcing:
1. Per-phase model tiering (`fast` | `balanced` | `frontier` from phasegraph.json)
   via optional `SCIFORGE_HOST_MODEL_<TIER>` / `SCIFORGE_HOST_MODEL` env vars.
2. Least-privilege `--allowedTools` derived directly from each phase's declared
   `SKILL.md` frontmatter `allowed-tools` (plus safe workspace Python/LaTeX rules).
3. Optional single-phase cost/turn guardrails (`--max-turns`, `--max-budget-usd`).
4. Silence/stall detection (`check_host_stall`) so wedged hosts don't idle for 2h.
"""
from __future__ import annotations

import os
import re
import shlex
import time
from pathlib import Path
from typing import Mapping

from . import bundle as bundle_mod

MODEL_TIERS = ("fast", "balanced", "frontier")
BG_HOSTS = ("claude", "codex", "antigravity", "deepseek", "harness")
CLI_HOST_CHOICES = ("auto", "claude", "codex", "antigravity", "deepseek", "harness", "manual")
_DEFAULT_TOOLS = ["Read", "Write", "Edit", "Bash(python3:*)", "Bash(python:*)"]
_SIMPLE_TOOL_MAP = {
    "read": "Read",
    "write": "Write",
    "edit": "Edit",
    "grep": "Grep",
    "glob": "Glob",
    "websearch": "WebSearch",
    "webfetch": "WebFetch",
    "agent": "Agent",
}


def resolve_phase_model(ph: dict, env: Mapping[str, str] | None = None) -> str | None:
    """Resolve an explicit host `--model` override for `ph` from env vars.

    Returns None when neither tier-specific (`SCIFORGE_HOST_MODEL_FAST` /
    `_BALANCED` / `_FRONTIER`) nor global (`SCIFORGE_HOST_MODEL`) override is set,
    so the host CLI continues using its own configured model cleanly.
    """
    e = env if env is not None else os.environ
    tier = str(ph.get("model_tier") or "").strip().upper()
    if tier in ("FAST", "BALANCED", "FRONTIER"):
        val = (e.get(f"SCIFORGE_HOST_MODEL_{tier}") or "").strip()
        if val:
            return val
    global_override = (e.get("SCIFORGE_HOST_MODEL") or "").strip()
    return global_override or None


def resolve_allowed_tools(ph: dict) -> str:
    """Build `--allowedTools` CSV from declared SKILL.md `allowed-tools`."""
    skills = bundle_mod.phase_skills(ph)
    declared_tokens: list[str] = []
    for rel in skills:
        meta = bundle_mod._skill_frontmatter(rel)
        raw = str(meta.get("allowed-tools") or "").strip()
        if raw:
            declared_tokens.extend(t for t in re.split(r"[\s,]+", raw) if t)

    if not declared_tokens:
        return ",".join(_DEFAULT_TOOLS)

    tools: list[str] = []

    def _add(tok: str) -> None:
        if tok and tok not in tools:
            tools.append(tok)

    # Host must always be able to read bundles and write .sciforge/host/verdict_out.json.
    _add("Read")
    _add("Write")
    _add("Edit")

    has_bash = False
    for tok in declared_tokens:
        low = tok.lower()
        if low in _SIMPLE_TOOL_MAP:
            _add(_SIMPLE_TOOL_MAP[low])
        elif low == "bash" or low.startswith("bash("):
            has_bash = True
            if low.startswith("bash("):
                _add(tok)

    if has_bash:
        _add("Bash(python3:*)")
        _add("Bash(python:*)")
        if any("paper-compile" in s or "unified-plotting" in s for s in skills):
            for tex_cmd in ("Bash(pdflatex:*)", "Bash(bibtex:*)", "Bash(latexmk:*)"):
                _add(tex_cmd)

    # Always keep workspace python runners accessible when no finer Bash scope exists
    # because phase self-checks run scripts/gate_all.py.
    if not any(t.startswith("Bash(") for t in tools):
        _add("Bash(python3:*)")
        _add("Bash(python:*)")

    return ",".join(tools)


def resolve_phase_guardrails(
    ph: dict,
    budget: dict | None = None,
    env: Mapping[str, str] | None = None,
) -> tuple[int | None, float | None]:
    """Return optional ``(max_turns, max_budget_usd)`` for a single host phase."""
    e = env if env is not None else os.environ
    enforce = str(e.get("SCIFORGE_ENFORCE_PHASE_GUARDRAILS", "")).strip() in ("1", "true", "yes")

    max_turns: int | None = None
    raw_turns = (e.get("SCIFORGE_HOST_MAX_TURNS") or "").strip()
    if raw_turns:
        try:
            v = int(raw_turns)
            if v > 0:
                max_turns = v
        except ValueError:
            pass
    elif enforce and ph.get("max_turns"):
        try:
            v = int(ph["max_turns"])
            if v > 0:
                max_turns = v
        except (TypeError, ValueError):
            pass

    max_budget: float | None = None
    raw_cap = (e.get("SCIFORGE_HOST_PHASE_MAX_USD") or "").strip()
    rem: float | None = None
    if isinstance(budget, dict):
        lim = (budget.get("limits") or {}).get("api_cost_usd_max")
        used = budget.get("api_cost_usd", 0.0)
        try:
            if lim is not None:
                from .approvals import api_reserve
                reserve = api_reserve(budget, str(ph.get("id") or ""))
                rem = max(0.25, float(lim) - float(used or 0.0) - reserve)
        except (TypeError, ValueError):
            rem = None

    if ph.get("_repair_only"):
        repair_budget = min(2.0, rem) if rem is not None else 2.0
        if raw_cap:
            try:
                repair_budget = min(repair_budget, float(raw_cap))
            except ValueError:
                pass
        return 20, round(max(0.25, repair_budget), 2)

    if raw_cap:
        try:
            c = float(raw_cap)
            if c > 0:
                max_budget = round(min(c, rem) if rem is not None else c, 2)
        except ValueError:
            pass
    elif enforce and rem is not None:
        tier = str(ph.get("model_tier") or "balanced")
        tier_cap = {"fast": 4.0, "balanced": 8.0, "frontier": 15.0}.get(tier, 8.0)
        max_budget = round(min(tier_cap, rem), 2)

    return max_turns, max_budget


def render_custom_host_cmd(
    template: str,
    *,
    prompt: str,
    ws: Path,
    bundle: Path | None = None,
    vout: Path | None = None,
    model: str | None = None,
    pid: str = "",
) -> list[str]:
    """Render a shell-tokenized host command template with safe token substitution."""
    tokens = shlex.split(template)
    subs = {
        "{prompt}": prompt,
        "{bundle}": str(bundle) if bundle is not None else "",
        "{ws}": str(ws),
        "{workspace}": str(ws),
        "{model}": model or "",
        "{verdict_out}": str(vout) if vout is not None else "",
        "{phase}": pid,
    }
    out: list[str] = []
    for tok in tokens:
        replaced = tok
        for key, val in subs.items():
            if key in replaced:
                replaced = replaced.replace(key, val)
        out.append(replaced)
    return out


def build_host_cmd(
    pid: str,
    ph: dict,
    prompt: str,
    ws: Path,
    *,
    budget: dict | None = None,
    env: Mapping[str, str] | None = None,
    bundle: Path | None = None,
    verdict_out: Path | None = None,
) -> tuple[list[str], str]:
    """Construct the host CLI command for phase `pid`.

    Supports `claude`, `codex`, `antigravity`, `deepseek`, and generic `harness`
    (driven by `SCIFORGE_HOST_CMD` / `SCIFORGE_HOST_CMD_<HOST>`).
    """
    e = env if env is not None else os.environ
    host = str(ph.get("_host") or "claude").strip().lower()
    host_model = resolve_phase_model(ph, env=e)

    # Allow per-host or generic harness command templates for any host adapter.
    tmpl = (e.get(f"SCIFORGE_HOST_CMD_{host.upper()}") or "").strip()
    if not tmpl and host in ("harness", "antigravity", "deepseek"):
        tmpl = (e.get("SCIFORGE_HOST_CMD") or "").strip()
    if tmpl:
        cmd = render_custom_host_cmd(
            tmpl,
            prompt=prompt,
            ws=ws,
            bundle=bundle,
            vout=verdict_out,
            model=host_model,
            pid=pid,
        )
        if cmd:
            return cmd, Path(cmd[0]).name

    if host == "codex":
        cmd = ["codex", "exec", "-C", str(ws), "--full-auto"]
        if host_model:
            cmd += ["-m", host_model]
        if verdict_out is not None:
            cmd += ["-o", str(verdict_out)]
        extra = (e.get("SCIFORGE_CODEX_FLAGS") or "").strip()
        if extra:
            cmd += shlex.split(extra)
        cmd.append(prompt)
        return cmd, "codex"

    if host == "antigravity":
        cmd = ["antigravity", "run", "--workspace", str(ws)]
        if host_model:
            cmd += ["--model", host_model]
        if verdict_out is not None:
            cmd += ["--output", str(verdict_out)]
        cmd += ["--prompt", prompt]
        return cmd, "antigravity"

    if host == "deepseek":
        cmd = ["deepseek", "run", "--workspace", str(ws)]
        if host_model:
            cmd += ["--model", host_model]
        if verdict_out is not None:
            cmd += ["--output", str(verdict_out)]
        cmd += ["--prompt", prompt]
        return cmd, "deepseek"

    if host == "harness":
        return ["sciforge-harness"], "harness"

    allowed_tools = resolve_allowed_tools(ph)
    cmd = [
        "claude", "-p", prompt,
        "--output-format", "json",
        "--allowedTools", allowed_tools,
        "--add-dir", str(ws),
    ]
    if host_model:
        cmd += ["--model", host_model]
    max_turns, max_budget = resolve_phase_guardrails(ph, budget=budget, env=e)
    if max_turns is not None:
        cmd += ["--max-turns", str(max_turns)]
    if max_budget is not None:
        cmd += ["--max-budget-usd", f"{max_budget:.2f}"]
    return cmd, "claude"


def check_host_stall(
    meta: dict,
    outfile: Path,
    vout: Path,
    *,
    now: float | None = None,
    stall_s: int | None = None,
) -> tuple[bool, str]:
    """Detect whether a running host process has produced no output past stall_s.

    Checks `vout` presence first (if verdict file already exists, never stalled).
    Disabled when `SCIFORGE_HOST_STALL_TIMEOUT <= 0`. Note: buffered `--output-format json`
    writes only at exit on some CLIs, so default stall threshold is generous
    (1800s unless overridden, matching long MCTS/experiment phases) and checks
    `max(started_at, outfile.mtime)` against `now`.
    """
    if vout.is_file():
        return False, ""
    if stall_s is None:
        raw = (os.environ.get("SCIFORGE_HOST_STALL_TIMEOUT") or "0").strip()
        try:
            stall_s = int(raw)
        except ValueError:
            stall_s = 0
    if stall_s <= 0:
        return False, ""

    cur = time.time() if now is None else now
    anchor = float(meta.get("started_at") or cur)
    try:
        if outfile.exists() and outfile.stat().st_size > 0:
            anchor = max(anchor, outfile.stat().st_mtime)
    except OSError:
        pass
    idle_s = cur - anchor
    if idle_s > stall_s:
        return True, f"no output activity for {int(idle_s)}s (stall cap {stall_s}s)"
    return False, ""
