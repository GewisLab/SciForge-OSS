"""Shared JSON extraction and host verdict parsing utilities.

Fixes the A15 brace-scanning defect across all callers (pipeline, evolve,
evolve_cli, review): braces inside JSON string literals (such as LaTeX prose,
escaped quotes, or serialized host messages) never desync the top-level object
depth counter.
"""
from __future__ import annotations

import json
import re

_CONTROL_BLOCK_RE = re.compile(
    r"<(task-notification|system-reminder)\b[^>]*>.*?</\1\s*>"
    r"|<(?:task-notification|system-reminder)\b[^>]*/>",
    re.IGNORECASE | re.DOTALL,
)


def strip_host_control_blocks(raw: str) -> str:
    """Remove host runtime notifications that are not scientific output."""
    return _CONTROL_BLOCK_RE.sub("", raw or "")


def balanced_json_objects(raw: str) -> list[str]:
    """Return every complete top-level ``{...}`` object slice in ``raw``.

    Scans ``raw`` while tracking double-quoted string literals and backslash
    escapes so ``{`` / ``}`` inside string values are ignored. Falls back to
    legacy naive brace scanning only if string-aware parsing finds zero objects
    (e.g., unbalanced quotes outside valid JSON).
    """
    if not raw:
        return []
    objs: list[str] = []
    raw = strip_host_control_blocks(raw)
    depth = 0
    start = -1
    in_str = False
    esc = False
    for i, ch in enumerate(raw):
        if esc:
            esc = False
            continue
        if in_str:
            if ch == "\\":
                esc = True
            elif ch == '"':
                in_str = False
            continue
        if ch == '"':
            in_str = True
        elif ch == "{":
            if depth == 0:
                start = i
            depth += 1
        elif ch == "}" and depth > 0:
            depth -= 1
            if depth == 0:
                objs.append(raw[start:i + 1])
                start = -1

    if not objs:
        # Pathological fallback: unbalanced quotes outside JSON objects.
        i = 0
        n = len(raw)
        while i < n:
            if raw[i] == "{":
                d = 0
                for j in range(i, n):
                    if raw[j] == "{":
                        d += 1
                    elif raw[j] == "}":
                        d -= 1
                        if d == 0:
                            objs.append(raw[i:j + 1])
                            i = j
                            break
            i += 1
    return objs


def first_json(raw: str, preferred_keys: tuple[str, ...] = ()) -> str:
    """Return the first preferred complete JSON object in ``raw``.

    Defaults to preferring host/verdict envelopes carrying ``type:result``,
    ``result``, or ``verdict``, falling back to the first object or ``raw``.
    """
    objs = balanced_json_objects(raw)
    if not objs:
        return raw
    if preferred_keys:
        for o in objs:
            if any(f'"{k}"' in o for k in preferred_keys):
                return o
        return objs[0]
    for o in objs:
        if ('"type":"result"' in o or '"type": "result"' in o
                or '"result"' in o or '"verdict"' in o):
            return o
    return objs[0]


def classify_host_error(raw: str) -> str:
    """Classify non-verdict host failures from raw output or error prose."""
    low = strip_host_control_blocks(raw).lower()
    if "402" in low and any(tok in low for tok in ("credit", "quota", "billing", "payment")):
        return "host_api_402"
    if "429" in low or "rate limit" in low or "too many requests" in low:
        return "host_api_429"
    return "host_output_protocol"


def parse_verdict_dict(raw: str) -> dict | None:
    """Extract the authoritative dict containing ``verdict`` from ``raw``.

    Tries direct ``json.loads`` first (treating JSON string values as opaque),
    then fenced ``json`` blocks, then balanced objects in reverse order so a
    trailing verdict object wins over echoed prompt fragments.
    """
    text = strip_host_control_blocks(raw).strip()
    if not text:
        return None
    try:
        d = json.loads(text)
        if isinstance(d, dict) and "verdict" in d:
            return d
    except Exception:
        pass

    for block in reversed(re.findall(r"```(?:json|JSON)?\s*\n?(.*?)```", text, re.S)):
        try:
            d = json.loads(block.strip())
            if isinstance(d, dict) and "verdict" in d:
                return d
        except Exception:
            continue

    for candidate in reversed(balanced_json_objects(text)):
        try:
            d = json.loads(candidate)
            if isinstance(d, dict) and "verdict" in d:
                return d
        except Exception:
            continue
    return None
