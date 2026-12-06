"""Durable, bounded retry policy for host-contract and rate-limit failures.

Scientific FAILs, quota exhaustion, budget breaches, and integrity failures are
never retried here. Retry counters live in the hash-chained event log so a
process restart cannot reset the cap.
"""
from __future__ import annotations

import hashlib
import os
import random
import re
import time
from pathlib import Path

from .limiter import limiter

MAX_RUN_RETRIES = 6
MAX_RETRIES = {
    "host_output_protocol": 1,
    "host_api_429": 2,
    "host_timeout": 1,
    "host_stall": 1,
    "host_no_output": 1,
}

_RETRY_AFTER_RE = re.compile(
    r"(?:retry[-_ ]after|retry_after)\s*[:=]?\s*(\d+(?:\.\d+)?)",
    re.IGNORECASE,
)


def enabled() -> bool:
    return os.environ.get("SCIFORGE_HOST_RETRY", "1").strip().lower() not in (
        "0", "false", "no", "off",
    )


def failure_class(reason_code: str, raw: str = "") -> str | None:
    rc = str(reason_code or "")
    if rc in MAX_RETRIES:
        return rc
    if rc.startswith("host_timeout"):
        return "host_timeout"
    if rc.startswith("host_stall"):
        return "host_stall"
    if rc == "host_api_402":
        return None
    if not rc and raw:
        from .verdict_io import classify_host_error
        return classify_host_error(raw)
    return None


def _bundle_sha(bundle: Path | None) -> str:
    if bundle is None:
        return ""
    try:
        return hashlib.sha256(Path(bundle).read_bytes()).hexdigest()
    except OSError:
        return ""


def _retry_after(raw: str) -> float | None:
    m = _RETRY_AFTER_RE.search(raw or "")
    if not m:
        return None
    try:
        return max(0.0, float(m.group(1)))
    except ValueError:
        return None


def _delay(failure_class: str, retry_index: int, raw: str) -> float:
    if failure_class == "host_api_429":
        retry_after = _retry_after(raw)
        base = max(2.0, retry_after if retry_after is not None else 2.0 ** retry_index)
        limiter().report_upstream_429("sciforge_host", retry_after_s=retry_after)
    else:
        base = float(2 ** max(0, retry_index - 1))
    return min(300.0, base + random.uniform(0.0, 0.5))


def schedule(log, pid: str, bundle: Path | None, reason_code: str,
             raw: str = "") -> dict | None:
    """Record one retry and return its schedule payload, or ``None``.

    ``host_api_429`` allows three total attempts (initial + two retries);
    protocol repair allows one retry. The run-wide cap is independent.
    """
    if not enabled():
        return None
    klass = failure_class(reason_code, raw)
    if klass is None:
        return None
    events = log.replay()
    scheduled = [
        e for e in events
        if e.get("kind") == "host_retry_scheduled"
        and e.get("phase") == pid
        and (e.get("payload") or {}).get("failure_class") == klass
        and (e.get("payload") or {}).get("bundle_sha") == _bundle_sha(bundle)
    ]
    if len(scheduled) >= MAX_RETRIES[klass]:
        return None
    total = sum(1 for e in events if e.get("kind") == "host_retry_scheduled")
    if total >= MAX_RUN_RETRIES:
        return None
    retry_index = len(scheduled) + 1
    delay = _delay(klass, retry_index, raw)
    payload = {
        "failure_class": klass,
        "bundle_sha": _bundle_sha(bundle),
        "retry_index": retry_index,
        "delay_s": round(delay, 3),
        "not_before": time.time() + delay,
        "reason_code": str(reason_code or klass),
    }
    event = log.emit(pid, "host_retry_scheduled", payload)
    payload["retry_seq"] = event["seq"]
    return payload


def pending_retry(log, pid: str) -> dict | None:
    """Latest scheduled retry that has not yet started."""
    started = {
        (e.get("payload") or {}).get("retry_seq")
        for e in log.replay()
        if e.get("kind") == "host_retry_started" and e.get("phase") == pid
    }
    for event in reversed(log.replay()):
        if event.get("kind") != "host_retry_scheduled" or event.get("phase") != pid:
            continue
        if event["seq"] in started:
            continue
        payload = dict(event.get("payload") or {})
        payload["retry_seq"] = event["seq"]
        return payload
    return None


def mark_started(log, pid: str, retry_seq: int) -> None:
    log.emit(pid, "host_retry_started", {"retry_seq": retry_seq})


def repair_instruction(payload: dict) -> str:
    return (
        "\n\nREPAIR-ONLY MODE: the previous host attempt failed with "
        f"{payload.get('failure_class')}. Do not redo the science or launch "
        "background tasks. Inspect the existing workspace artifacts, repair only "
        "the output contract, write the verdict_out JSON file, and finish."
    )
