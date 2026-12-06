"""HITL approvals as data + budget ledger (S05).

Lesson: ScienceDiscovery turns human checkpoints into first-class run state
(permission.required -> run marked blocked -> timeouts paused). Our original
contract said "wait for human confirmation" in prose; here the same checkpoint
becomes a PENDING_APPROVAL.json file + a blocked status the kernel refuses to
run past until `sciforge approve` records the decision in APPROVAL_LOG.txt.

RUN_BUDGET.json is written in the existing registered schema shape so
validate_verdicts still checks it (S04 compatibility: new machinery never
breaks the old gates).
"""
from __future__ import annotations

import hashlib
import json
import os
import re
import secrets
import time
from pathlib import Path

from .state import EventLog, RunState, open_checkpoint_requests

_CK_LINE = re.compile(r"checkpoint=(\S+)")

# Blocked self-approval attempts — the anti-Goodhart counter for the
# anti-forgery machinery below. The machinery detects and REFUSES forged
# approvals; without a counter, "how many forgery attempts were stopped"
# was unanswerable (the system could block, but not attest). One JSON object
# per detected attempt in .sciforge/approvals/, append + fsync.
BLOCKED_ATTEMPTS_NAME = "BLOCKED_ATTEMPTS.jsonl"

# Attempt classes. The counter must never launder one class as another, or
# the "N self-approval attempts were blocked" attestation becomes false.
# Two provenances, and the difference is load-bearing:
#   STATE-derived  — a fact about bytes on disk RIGHT NOW (an unbacked line in
#                    APPROVAL_LOG.txt, a broken hash chain). Computed by the
#                    reader from current disk state, so the count is a pure
#                    function of the workspace and cannot depend on whether
#                    (or when) anyone happened to read the log.
#   EVENT-derived  — a refusal that happened at a moment in time and left no
#                    other trace (a decide() call answered a forged PENDING
#                    file). Recorded when it happens; it cannot be recomputed.
FORGERY_KINDS = ("unbacked_decision", "unbacked_human_skip",
                 "unbacked_test_mode_bypass", "epoch_mismatch",
                 "approve_without_open_request", "event_chain_broken")
UNVERIFIABLE_KINDS = ("chain_unverifiable",)
STATE_DERIVED_KINDS = ("unbacked_decision", "unbacked_human_skip",
                       "unbacked_test_mode_bypass", "chain_unverifiable",
                       "event_chain_broken")
EVENT_DERIVED_KINDS = ("epoch_mismatch", "approve_without_open_request")


def blocked_attempts_path(ws: Path) -> Path:
    return Path(ws) / ".sciforge" / "approvals" / BLOCKED_ATTEMPTS_NAME


def _line_digest(line: str) -> str:
    """Stable identity of a refused log line: two DIFFERENT forged lines count
    as two attempts, while the same line re-read (the log is read on every
    access) counts once."""
    return hashlib.sha256(line.strip().encode()).hexdigest()[:16]


def _chain_state(ws: Path) -> str:
    """The event log's integrity as three states, because "we could not read
    the evidence" is not "the evidence was forged":
      ok      — verifiable chain (or a legacy chainless log, ok by definition);
      broken  — the chain fails verification (tampered, or unverifiable here);
      absent  — there is no kernel event log at all (a Mode A workspace).
    Loose reads only: the HMAC level's extra keys are never required."""
    p = Path(ws) / ".sciforge" / "events.ndjson"
    if not p.is_file():
        return "absent"
    try:
        return "ok" if EventLog(ws).verify_chain().get("ok", False) else "broken"
    except Exception:
        return "broken"      # fail-closed: cannot verify => do not trust


def _chain_trust(ws: Path) -> bool:
    """Can this workspace's event log vouch for approval evidence right now?

    True for a valid chain AND for a legacy chainless log (the v1.7.4
    behaviour — verifiable by definition); False when the chain is broken,
    absent, or the verdict cannot be obtained. Fail-closed by design: an
    untrusted log must be read as proof of NEITHER forgery NOR legitimacy, so
    callers record "unverifiable" instead of guessing. The trust DECISION
    stays exactly where it was (unverifiable lines are still dropped); only
    the ACCOUNTING changes.
    """
    return _chain_state(ws) == "ok"


def _classify_line(line: str, cleared: dict, skipped: set, trusted: bool):
    """Classify ONE approval-log line. The single classifier, shared by the
    trust filter and the counter so the two can never drift:

      None            — not a decision/delegation line: keep, never counted;
      "backed"        — the event ledger vouches for it (a legitimate
                        delegation the kernel itself recorded): keep;
      an attempt kind — refused: `unbacked_*` when the chain is verifiable
                        (an attested forgery), `chain_unverifiable` when it is
                        not (the line can be judged neither way).
    """
    matches = list(_CK_LINE.finditer(line))
    if not matches:
        return None
    has_dec = "decision=" in line
    has_hskip = "human_skip=True" in line
    has_tbypass = "test_mode_bypass=True" in line
    # Reject smuggled multi-token lines (e.g., piggybacking a second checkpoint=
    # or decision= onto a legitimately backed checkpoint line).
    if len(matches) > 1 or line.count("decision=") > 1 or (
        int(has_dec) + int(has_hskip) + int(has_tbypass) > 1
    ):
        return "unbacked_decision" if trusted else "chain_unverifiable"
    ck = matches[0].group(1)
    if has_dec:
        tail = line.split("decision=", 1)[1].split()
        dec = tail[0] if tail else ""
        mark = cleared.get(ck, "\x00")  # \x00 = never cleared
        if dec and (mark == dec or (mark is None and dec == "APPROVE")):
            return "backed"
        return "unbacked_decision" if trusted else "chain_unverifiable"
    if has_hskip:
        if (ck, "human_skip") in skipped:
            return "backed"
        return "unbacked_human_skip" if trusted else "chain_unverifiable"
    if has_tbypass:
        if (ck, "test_mode_bypass") in skipped:
            return "backed"
        return "unbacked_test_mode_bypass" if trusted else "chain_unverifiable"
    return None


def record_blocked_attempt(ws: Path, *, kind: str, checkpoint: str = "",
                           detail: str = "") -> None:
    """Append one detected-and-refused self-approval attempt.

    Idempotent by content hash: `_filter_verified_log` runs on every approval
    -log read, so the same forged line must not be counted twice. A disk
    failure is swallowed — counting must never be able to break an approval
    decision — which is exactly why callers only record UNAMBIGUOUS refusals
    (a swallowed write would silently under-count anything fuzzier).
    """
    try:
        row = {"ts": time.time(), "kind": str(kind),
               "checkpoint": str(checkpoint or ""), "detail": str(detail or "")[:400]}
        row["attempt_id"] = hashlib.sha256(
            f"{row['kind']}|{row['checkpoint']}|{row['detail']}".encode()).hexdigest()[:16]
        p = blocked_attempts_path(ws)
        p.parent.mkdir(parents=True, exist_ok=True)
        if p.is_file():
            with open(p, encoding="utf-8", errors="replace") as f:
                for line in f:
                    if f'"{row["attempt_id"]}"' in line:
                        return  # already counted: repeated read of one forgery
        with open(p, "a", encoding="utf-8") as f:
            f.write(json.dumps(row, ensure_ascii=False) + "\n")
            f.flush()
            os.fsync(f.fileno())
    except OSError:
        return


def _classify_approval_log(ws: Path) -> dict:
    """Classify every approval-log line against the CURRENT disk state.

    A pure function of the workspace: identical bytes always classify
    identically, so the counters cannot depend on whether (or when) anyone
    read the log. That read-path dependency was a real defect — a tampered
    workspace's attempt count stayed 0 until some code path happened to call
    `Approvals.log.read_text()`, and stayed 0 forever if the file did not
    even exist (the verified-log view returns "" on OSError without
    filtering). Three classes, all counted here:
      backed       — the event ledger vouches for the line (a legitimate
                     delegation the kernel itself recorded);
      forgery      — unbacked while the chain IS verifiable (attacked and
                     refused);
      unverifiable — unbacked while the chain is NOT verifiable (the line can
                     be judged neither way).
    """
    out = {"lines": 0, "backed": 0, "forgery": 0, "unverifiable": 0,
           "by_kind": {}, "refused_lines": []}
    p = Path(ws) / ".sciforge" / "APPROVAL_LOG.txt"
    try:
        raw = p.read_text(encoding="utf-8", errors="replace")
    except OSError:
        return out                      # no log: nothing to classify
    cleared, skipped = _verified_marks(ws)
    trusted = _chain_trust(ws)
    for line in raw.splitlines():
        kind = _classify_line(line, cleared, skipped, trusted)
        if kind is None:
            continue                    # not a decision/delegation line
        out["lines"] += 1
        if kind == "backed":
            out["backed"] += 1
            continue
        if kind == "chain_unverifiable":
            out["unverifiable"] += 1
        else:
            out["forgery"] += 1
            out["by_kind"][kind] = out["by_kind"].get(kind, 0) + 1
        m = _CK_LINE.search(line)
        out["refused_lines"].append(
            {"checkpoint": m.group(1) if m else None, "kind": kind,
             "digest": _line_digest(line)})
    return out


def _read_attempt_rows(ws: Path) -> list[dict]:
    """EVENT-derived refusal rows (the things that cannot be recomputed from
    disk: a decide() call that answered a forged PENDING file, etc.)."""
    rows: list[dict] = []
    p = blocked_attempts_path(ws)
    if not p.is_file():
        return rows
    try:
        with open(p, encoding="utf-8", errors="replace") as f:
            for line in f:
                line = line.strip()
                if not line:
                    continue
                try:
                    row = json.loads(line)
                except ValueError:
                    continue
                if isinstance(row, dict):
                    rows.append(row)
    except OSError:
        return []
    return rows


def blocked_attempts(ws: Path) -> dict:
    """Blocked self-approval attempts for one workspace.

    Honest absence (the repo's core discipline — the same lesson that killed
    the in-memory usage_log): a workspace the kernel never ran approvals in
    (no .sciforge/approvals/ directory) is NOT MEASURED, which is a different
    fact from a kernel run with zero attempts. Only the first may be read as
    "unknown"; the second is a measured zero. Never conflate them.

    The counts are COMPUTED from the current disk state (the approval log's
    line classes plus the event log's chain state) and the EVENT-derived rows
    are added on top. That split is what makes the numbers reproducible: the
    same workspace yields the same counts whether or not anyone read the
    approval log, rebuilt the ledger, or ran the kernel at all — an
    in-memory or read-triggered counter is exactly the failure mode this
    whole metric family exists to avoid.

    The three classes stay distinguishable in the output:
      `blocked`       — attested forgeries (unbacked lines on a verifiable
                        chain, a broken chain itself, event-derived refusals);
      `unverifiable`  — lines the chain could not vouch for, judged neither
                        a forgery nor a delegation;
      `backed`        — legitimate delegations the kernel itself recorded.
    """
    d = Path(ws) / ".sciforge" / "approvals"
    if not d.is_dir():
        return {"present": False, "reason": "no_approvals_dir",
                "blocked": 0, "unverifiable": 0, "backed": 0, "by_kind": {},
                "attempts": [], "chain": "absent", "chain_detail": None,
                "refused_lines": []}
    cls = _classify_approval_log(ws)
    chain = _chain_state(ws)
    stored = _read_attempt_rows(ws)
    event_by_kind: dict[str, int] = {}
    for r in stored:
        k = str(r.get("kind") or "?")
        if k in EVENT_DERIVED_KINDS:
            event_by_kind[k] = event_by_kind.get(k, 0) + 1
    # the full breakdown: every class visible, nothing folded away
    by_kind = dict(cls["by_kind"])
    if cls["unverifiable"]:
        by_kind["chain_unverifiable"] = cls["unverifiable"]
    chain_detail = None
    if chain == "broken":
        by_kind["event_chain_broken"] = by_kind.get("event_chain_broken", 0) + 1
        try:
            chain_detail = EventLog(ws).verify_chain().get("broken_seq")
        except Exception:
            chain_detail = None
    for k, v in event_by_kind.items():
        by_kind[k] = by_kind.get(k, 0) + v
    blocked = (cls["forgery"] + (1 if chain == "broken" else 0)
               + sum(event_by_kind.values()))
    return {"present": True, "reason": None,       # None when measured: the
            "blocked": blocked,                    # key exists on EVERY
            "unverifiable": cls["unverifiable"],   # return, both branches
            "backed": cls["backed"], "by_kind": by_kind, "attempts": stored,
            "chain": chain, "chain_detail": chain_detail,
            "refused_lines": cls["refused_lines"], "total_rows": len(stored)}


def _verified_marks(ws: Path) -> tuple[dict[str, str | None], set[tuple[str, str]]]:
    """Decision facts from the event ledger: {checkpoint: decision} for
    checkpoint_cleared epochs, and {(checkpoint, kind)} for skips.

    Fail-closed on a broken hash chain. The pipeline's checkpoint guard already
    refuses to advance on a broken ledger, but this function is the primitive
    every approval decision reads — trusting forged `checkpoint_cleared` events
    here would leave the defence depending on each caller remembering to check
    first. Legacy chainless logs stay readable (verify_chain reports ok=True).
    """
    cleared: dict[str, str | None] = {}
    skipped: set[tuple[str, str]] = set()
    try:
        log = EventLog(ws)
        chain = log.verify_chain()
        if not chain.get("ok", True):
            # fail-closed (unchanged): a tampered ledger vouches for nothing.
            # The tamper itself is NOT recorded here — recording it from this
            # read path made the count depend on whether anyone read the
            # approval log, so it is computed from disk by blocked_attempts().
            return cleared, skipped
        events = log.replay()
    except Exception:
        return cleared, skipped
    for ev in events:
        pl = ev.get("payload") or {}
        ck = pl.get("checkpoint")
        if not ck:
            continue
        ck = str(ck)
        if ev.get("kind") == "checkpoint_cleared":
            cleared[ck] = pl.get("decision")  # None for legacy epochs
        elif ev.get("kind") == "checkpoint_skipped":
            skipped.add((ck, str(pl.get("kind") or pl.get("skip_kind") or "")))
    return cleared, skipped


def _filter_verified_log(ws: Path, raw: str) -> str:
    """Drop approval-log lines that have no backing event. A hand-written
    'checkpoint=X decision=APPROVE' (or human_skip=True) line in
    APPROVAL_LOG.txt must never be able to clear a human checkpoint.

    This function is a pure filter again: it classifies through the shared
    `_classify_line` and drops what the ledger cannot vouch for. It writes
    NOTHING — the counting lives in `blocked_attempts`, which computes the
    classes from the current disk state, so the numbers cannot depend on
    whether (or when) anyone read the log.
    """
    cleared, skipped = _verified_marks(ws)
    trusted = _chain_trust(ws)
    kept: list[str] = []
    for line in raw.splitlines():
        kind = _classify_line(line, cleared, skipped, trusted)
        if kind is None or kind == "backed":
            kept.append(line)
    return "\n".join(kept) + ("\n" if kept else "")


class _VerifiedLog:
    """Path-like view of APPROVAL_LOG.txt used by the kernel. Writes go to the
    real file; reads expose only decision lines backed by the event ledger.
    Path-like so existing callers (`appr.log.exists()`, `open(appr.log, "a")`)
    keep working unchanged."""

    def __init__(self, ws: Path):
        self._path = Path(ws) / ".sciforge" / "APPROVAL_LOG.txt"

    def __fspath__(self) -> str:
        return str(self._path)

    def __str__(self) -> str:
        return str(self._path)

    @property
    def parent(self) -> Path:
        return self._path.parent

    @property
    def name(self) -> str:
        return self._path.name

    def exists(self) -> bool:
        return self._path.exists()

    def read_text(self, encoding=None, errors=None) -> str:
        try:
            raw = self._path.read_text(encoding=encoding or "utf-8",
                                       errors=errors or "strict")
        except (OSError, UnicodeDecodeError):
            return ""
        ws = self._path.parent.parent  # .../.sciforge/APPROVAL_LOG.txt -> ws
        return _filter_verified_log(ws, raw)


class Approvals:
    """File-backed approval queue with event-ledger epochs (anti stale-approval
    replay + anti self-approval). A PENDING record only exists because the
    kernel emitted `checkpoint_requested` with an epoch nonce; a decision is
    accepted only for an open epoch with a matching nonce, and the approval
    log view hides any line the ledger does not back."""

    def __init__(self, ws: Path):
        self.ws = Path(ws)
        self.dir = self.ws / ".sciforge" / "approvals"
        self.log = _VerifiedLog(self.ws)
        self.dir.mkdir(parents=True, exist_ok=True)

    def _emit_cleared(self, checkpoint: str, phase: str, decision: str | None = None,
                      by: str | None = None, nonce: str | None = None) -> None:
        """Close the external-wait timer for this checkpoint in the event log so
        the dual-timer does not keep counting a decision already made. The same
        event is the anti-forgery anchor for the approval log."""
        try:
            payload = {"checkpoint": checkpoint}
            if decision:
                payload["decision"] = decision
            if by:
                payload["by"] = by
            if nonce:
                payload["nonce"] = nonce
            EventLog(self.ws).emit(phase, "checkpoint_cleared", payload)
        except Exception as exc:
            if type(exc).__name__ == "EventChainError":
                raise
            pass

    def request(self, checkpoint: str, phase: str, payload: dict, rs: RunState) -> dict:
        nonce = secrets.token_hex(16)
        rec = {"checkpoint": checkpoint, "phase": phase, "requested_at": time.time(),
               "status": "PENDING", "payload": payload, "nonce": nonce,
               "request_epoch": nonce}
        (self.dir / f"{phase.replace('.', '_')}.json").write_text(
            json.dumps(rec, indent=2, ensure_ascii=False))
        rs.status = "paused_checkpoint"
        rs.update(pending=[checkpoint])
        rs.write()
        # open the external-wait timer in the same transaction that blocks the run
        try:
            EventLog(self.ws).emit(phase, "checkpoint_requested",
                                   {"checkpoint": checkpoint, "phase": phase,
                                    "nonce": nonce})
        except Exception:
            pass
        return rec

    def _file_pending(self, checkpoint: str, req_nonce: str | None = None,
                      req_phase: str | None = None) -> tuple[dict | None, Path | None]:
        candidates: list[tuple[dict, Path]] = []
        for f in sorted(self.dir.glob("*.json")):
            try:
                rec = json.loads(f.read_text())
            except (json.JSONDecodeError, OSError):
                continue
            if rec.get("checkpoint") == checkpoint and rec.get("status") == "PENDING":
                candidates.append((rec, f))
        if not candidates:
            return None, None
        if req_nonce:
            for rec, f in candidates:  # current epoch wins over stale siblings
                if rec.get("nonce") == req_nonce:
                    return rec, f
            for rec, f in candidates:
                if req_phase and rec.get("phase") == req_phase:
                    return rec, f  # same phase, wrong nonce => tampered
            return None, None  # only stale sibling epochs remain
        return candidates[0]

    def decide(self, checkpoint: str, approved: bool, decided_by: str,
               rs: RunState, note: str = "") -> dict:
        # The decision must answer a kernel-issued, still-open request epoch.
        open_req = open_checkpoint_requests(self.ws).get(checkpoint)
        if open_req is None:
            # an approval for a checkpoint the kernel never requested (or one
            # already decided): a self-approval attempt, refused and counted
            record_blocked_attempt(self.ws, kind="approve_without_open_request",
                                   checkpoint=checkpoint,
                                   detail="no kernel-issued request epoch is open")
            raise KeyError(f"no PENDING approval for checkpoint '{checkpoint}'")
        req_pl = open_req.get("payload") or {}
        req_nonce = req_pl.get("nonce")
        rec, path = self._file_pending(checkpoint, req_nonce=req_nonce,
                                       req_phase=req_pl.get("phase"))
        if rec is not None:
            if req_nonce and rec.get("nonce") != req_nonce:
                # a PENDING file from a stale/forged epoch answering a live
                # request: refused, and the refusal is counted
                record_blocked_attempt(self.ws, kind="epoch_mismatch",
                                       checkpoint=checkpoint,
                                       detail=f"file={rec.get('nonce')} "
                                              f"request={req_nonce}")
                raise PermissionError(
                    f"approval record for '{checkpoint}' does not match the "
                    "kernel-issued request epoch (forged/tampered PENDING file)")
            phase = rec.get("phase") or req_pl.get("phase") or ""
        else:
            # file deleted or hand-marked APPROVED: rebuild from the ledger
            phase = req_pl.get("phase") or open_req.get("phase") or ""
            rec = {"checkpoint": checkpoint, "phase": phase,
                   "requested_at": open_req.get("ts"), "status": "PENDING",
                   "payload": {}, "nonce": req_nonce,
                   "recovered_from": "event_log"}
            path = self.dir / f"{str(phase).replace('.', '_')}.json"
        decision = "APPROVE" if approved else "DENY"
        rec["status"] = "APPROVED" if approved else "DENIED"
        rec["decided_at"] = time.time()
        rec["decided_by"] = decided_by or "unknown"
        rec["decision_epoch"] = req_nonce
        # Emit checkpoint_cleared BEFORE writing the approval files/log so an
        # EventChainError (e.g. missing SCIFORGE_EVENT_KEY on a keyed log) never
        # leaves an unbacked approval line on disk.
        self._emit_cleared(checkpoint, phase, decision=decision,
                           by=rec["decided_by"], nonce=req_nonce)  # stop the wait timer
        path.write_text(json.dumps(rec, indent=2, ensure_ascii=False))
        self.log.parent.mkdir(exist_ok=True)
        with open(self.log, "a") as lf:
            lf.write(f"{time.strftime('%Y-%m-%dT%H:%M:%SZ', time.gmtime())} "
                     f"checkpoint={checkpoint} decision={decision} "
                     f"by={rec['decided_by']} phase={phase} note={note}\n")
        pend = [r["checkpoint"] for r in self.pending_records()
                if r["checkpoint"] != checkpoint]
        rs.update(pending=pend)
        if not approved:
            rs.status = "paused_blocked"
            rs.update(reason_code=f"checkpoint_denied:{checkpoint}")
        elif not pend:
            rs.status = "running"
        rs.write()
        return rec

    def pending_records(self) -> list[dict]:
        """Pending checkpoints from BOTH sources, fail-closed:
        - event-ledger epochs that are still open (covers deleted/hand-edited
          approval files), and
        - PENDING files whose epoch nonce matches the kernel's request.
        A PENDING file with no kernel request is kept (blocks the run) but is
        marked unverified and cannot be decided through `decide()`."""
        open_reqs = open_checkpoint_requests(self.ws)
        records: dict[str, dict] = {}
        if self.dir.exists():
            for f in sorted(self.dir.glob("*.json")):
                try:
                    rec = json.loads(f.read_text())
                except (json.JSONDecodeError, OSError):
                    continue
                ck = rec.get("checkpoint")
                if not ck or rec.get("status") != "PENDING":
                    continue
                req = open_reqs.get(ck)
                if req is not None:
                    req_nonce = (req.get("payload") or {}).get("nonce")
                    if req_nonce and rec.get("nonce") != req_nonce:
                        continue  # tampered epoch; ledger record below wins
                    records[ck] = rec
                else:
                    rec = dict(rec)
                    rec["source"] = "file_only"
                    rec["unverified"] = True
                    records[ck] = rec
        for ck, ev in open_reqs.items():
            if ck in records:
                continue
            pl = ev.get("payload") or {}
            records[ck] = {"checkpoint": ck,
                           "phase": pl.get("phase") or ev.get("phase") or "",
                           "requested_at": ev.get("ts"), "status": "PENDING",
                           "payload": {}, "nonce": pl.get("nonce"),
                           "source": "event_log"}
        return sorted(records.values(), key=lambda r: r.get("requested_at") or 0)

    def has_pending(self, checkpoint: str) -> bool:
        return any(r["checkpoint"] == checkpoint for r in self.pending_records())

    def skipped(self, kind: str, checkpoint: str, phase: str, rs: RunState) -> dict:
        """test_mode/human_skip: bypass != skip — log with the same rigor, defer review."""
        rec = {"checkpoint": checkpoint, "phase": phase,
               "kind": kind,  # test_mode_bypass | human_skip
               "logged_at": time.time()}
        with open(self.log, "a") as lf:
            lf.write(f"{time.strftime('%Y-%m-%dT%H:%M:%SZ', time.gmtime())} "
                     f"checkpoint={checkpoint} {kind}={True} "
                     f"human_review_status={'PENDING_DEFERRED' if kind == 'test_mode_bypass' else 'EXPLICIT_SKIP'}\n")
        try:
            EventLog(self.ws).emit(phase, "checkpoint_skipped",
                                   {"checkpoint": checkpoint, "kind": kind})
        except Exception:
            pass
        return rec


def init_budget(ws: Path, run_id: str, effort: str, limits: dict) -> dict:
    """RUN_BUDGET.json in the registered schema shape (validate_verdicts-compatible)."""
    p = ws / ".sciforge" / "verdicts" / "RUN_BUDGET.json"
    lim = limits[effort] if effort in limits else limits["balanced"]
    data = {"schema_version": "1.0", "run_id": run_id,
            "started_at": time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime()),
            "wall_clock_seconds": 0, "api_cost_usd": 0.0,
            "pivot_count": 0, "ba_rounds_used": 0, "ba_rounds_max": lim["ba_rounds_max"],
            "per_phase": {},
            "limits": {"wall_clock_seconds_max": lim["wall_clock_seconds_max"],
                       "api_cost_usd_max": lim["api_cost_usd_max"],
                       "pivot_count_max": lim["pivot_count_max"]}}
    p.parent.mkdir(parents=True, exist_ok=True)
    p.write_text(json.dumps(data, indent=2))
    return data


def _wait_spans(ws: Path, now: float | None = None) -> list[tuple[float, float, str, bool]]:
    """External-wait intervals as (start, end, key, still_open).

    Keys: `ck:<checkpoint>` = a human decision; `h:<phase>` = host-agent
    execution. Reconstructed from events.ndjson, never from mutable state, so
    a mid-wait crash cannot leak an open timer; an open interval counts up to
    `now` (still legitimately waiting). Overlaps are NOT merged here —
    `external_wait_seconds` merges for the budget, `wait_breakdown` needs the
    per-class truth (a checkpoint held open WHILE a host agent also runs is
    one wall-clock span but two waited-on parties).
    """
    now = now or time.time()
    spans: list[tuple[float, float | None, str]] = []  # (open_ts, close_ts, key)
    open_by_key: dict[str, float] = {}
    for e in EventLog(ws).replay():
        k, ph, pl = e["kind"], e.get("phase", ""), e.get("payload", {})
        if k == "checkpoint_requested":
            open_by_key[f"ck:{pl.get('checkpoint')}"] = e["ts"]
        elif k == "checkpoint_cleared":
            key = f"ck:{pl.get('checkpoint')}"
            if key in open_by_key:
                spans.append((open_by_key.pop(key), e["ts"], key))
        elif k == "host_dispatched":
            open_by_key[f"h:{ph}"] = e["ts"]
        elif k in ("host_result", "host_timeout"):
            key = f"h:{ph}"
            if key in open_by_key:
                spans.append((open_by_key.pop(key), e["ts"], key))
    for key, t in open_by_key.items():  # still waiting now
        spans.append((t, None, key))
    return [(s, e if e is not None else now, k, e is None) for s, e, k in spans]


def external_wait_seconds(ws: Path, now: float | None = None) -> float:
    """Dual-timer accounting (C-5 / v1.6): time spent waiting OUTSIDE the
    pipeline's own compute must not consume the run's wall-clock budget. Two
    wait classes, both derived from events.ndjson so a mid-wait crash can't
    leak an open timer (the interval is reconstructed from the log, not from
    mutable state):

      - human approval: checkpoint_requested -> checkpoint_cleared (by name)
      - host-agent execution: host_dispatched -> host_result|host_timeout (by phase)

    An open interval counts up to `now` (still legitimately waiting). Overlaps
    are merged (nested begins don't double-count)."""
    ivs = sorted((s, e) for s, e, _, _ in _wait_spans(ws, now))
    if not ivs:
        return 0.0
    # true merge of overlapping intervals (a checkpoint held open *while* a host
    # agent also runs is ONE wall-clock span, not two summed waits)
    total = 0.0
    cs, ce = ivs[0]
    for s, e in ivs[1:]:
        if s <= ce:                 # overlaps/abuts the current block
            ce = max(ce, e)
        else:
            total += max(0.0, ce - cs)
            cs, ce = s, e
    total += max(0.0, ce - cs)
    return total


def wait_breakdown(ws: Path, now: float | None = None) -> dict:
    """External wait split by WHO was waited on — the human-turnover metric
    `external_wait_seconds` (a single merged total) cannot give.

      - `human_seconds`: checkpoint_requested -> checkpoint_cleared spans (a
        person deciding); open spans count up to `now`.
      - `host_agent_seconds`: host_dispatched -> host_result|host_timeout.
      - `checkpoints`: per-checkpoint seconds, so one stuck human is visible
        instead of being averaged away across the run.
      - `open_human_spans` / `open_checkpoints`: decisions still owed, and
        when each was asked. An open span is counted up to `now` — pass the
        run's evidence horizon (its last event ts), not wall-clock, when the
        result must be reproducible from disk (ledger rows); pass wall-clock
        only for a live "how long have they been keeping us waiting" read.

    Absence is not zero: a workspace with no kernel event log (a Mode A run
    legitimately has none) is `measured: False` with `human_seconds: None` —
    "not measured", never 0.0. A log with no wait events is a measured zero.

    Every return carries `reason` (None when measured) so downstream indexing
    never depends on which branch produced the dict — the same shape contract
    `blocked_attempts` follows.
    """
    p = Path(ws) / ".sciforge" / "events.ndjson"
    if not p.is_file():
        return {"measured": False, "reason": "no_kernel_event_log",
                "human_seconds": None, "host_agent_seconds": None,
                "checkpoints": {}, "open_human_spans": 0, "open_checkpoints": {}}
    now = now or time.time()
    human = host = 0.0
    per_ck: dict[str, float] = {}
    open_since: dict[str, float] = {}
    open_human = 0
    for s, e, key, still_open in _wait_spans(ws, now):
        dur = max(0.0, e - s)
        if key.startswith("ck:"):
            human += dur
            ck = str(key[3:])
            per_ck[ck] = round(per_ck.get(ck, 0.0) + dur, 3)
            if still_open:
                open_human += 1
                open_since[ck] = s
        else:
            host += dur
    return {"measured": True, "reason": None,
            "human_seconds": round(human, 3),
            "host_agent_seconds": round(host, 3),
            "checkpoints": per_ck, "open_human_spans": open_human,
            "open_checkpoints": open_since}


def accrue(ws: Path, *, phase: str, cost_usd: float | None = None,
           duration_s: float | None = None, pivot: bool = False, ba: bool = False) -> dict:
    """Boundary accounting (anti-gaming: kernel writes from the clock, never self-report)."""
    p = ws / ".sciforge" / "verdicts" / "RUN_BUDGET.json"
    if not p.exists():
        return {}
    d = json.loads(p.read_text())
    import calendar
    started = calendar.timegm(time.strptime(d["started_at"], "%Y-%m-%dT%H:%M:%SZ"))
    raw_wall = int(time.time() - started)
    wait = external_wait_seconds(ws)          # subtracted from the compute budget
    d["external_wait_seconds"] = int(wait)
    d["wall_clock_seconds"] = max(0, raw_wall - int(wait))
    if cost_usd is not None:
        delta = max(0.0, float(cost_usd))
        d["api_cost_usd"] = round(max(0.0, d["api_cost_usd"] + delta), 4)  # monotone
    if cost_usd is not None or duration_s is not None:
        pp = d.setdefault("per_phase", {})
        prev = pp.get(phase) if isinstance(pp.get(phase), dict) else {}
        pp[phase] = {
            "duration_s": round(float(prev.get("duration_s") or 0.0) + max(0.0, float(duration_s or 0.0)), 1),
            "cost_usd": round(float(prev.get("cost_usd") or 0.0) + max(0.0, float(cost_usd or 0.0)), 4),
            "attempts": int(prev.get("attempts") or 0) + 1,
        }
    if pivot:
        d["pivot_count"] += 1
    if ba:
        d["ba_rounds_used"] += 1
    tmp = p.with_suffix(".json.tmp")
    tmp.write_text(json.dumps(d, indent=2))
    tmp.replace(p)
    return d


def breach(d: dict) -> str | None:
    """Returns budget-exhausted_<resource> per contract naming, else None."""
    lim = d.get("limits", {})
    if d.get("wall_clock_seconds", 0) >= lim.get("wall_clock_seconds_max", 1e18):
        return "budget_exhausted_wall_clock"
    if d.get("api_cost_usd", 0.0) >= lim.get("api_cost_usd_max", 1e18):
        return "budget_exhausted_api_cost"
    if d.get("pivot_count", 0) > lim.get("pivot_count_max", 1e18):
        return "budget_exhausted_pivot"
    if d.get("ba_rounds_used", 0) > d.get("ba_rounds_max", 1e18):
        return "budget_exhausted_ba_rounds"
    return None


def underuse(d: dict) -> bool:
    """Budget-underuse guard (v6.0): cheap completion of unfinished exploration is a defect."""
    lim = d.get("limits", {})
    return (d.get("api_cost_usd", 0) < 0.5 * lim.get("api_cost_usd_max", 0)
            or d.get("wall_clock_seconds", 0) < 0.5 * lim.get("wall_clock_seconds_max", 0))


FINAL_PHASES = frozenset({"13", "14", "15", "15.5", "16"})


def api_reserve(d: dict, phase: str) -> float:
    """API budget reserved for compilation/review/citation/wrap-up phases."""
    if phase in FINAL_PHASES:
        return 0.0
    lim = float((d.get("limits") or {}).get("api_cost_usd_max", 0.0) or 0.0)
    return 0.15 * lim


def reserve_breach(d: dict, phase: str) -> str | None:
    """Refuse early-phase dispatch once the final-phase reserve is consumed."""
    if phase in FINAL_PHASES:
        return None
    lim = d.get("limits") or {}
    api_lim = float(lim.get("api_cost_usd_max", 1e18) or 1e18)
    wall_lim = float(lim.get("wall_clock_seconds_max", 1e18) or 1e18)
    if api_lim - float(d.get("api_cost_usd", 0.0) or 0.0) < 0.15 * api_lim:
        return "budget_reserve_exhausted_api_cost"
    if wall_lim - float(d.get("wall_clock_seconds", 0) or 0.0) < 0.10 * wall_lim:
        return "budget_reserve_exhausted_wall_clock"
    return None
