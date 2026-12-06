#!/usr/bin/env python3
"""Standard Agent Skills (agentskills.io) validator, discovery sync, and portable exporter.

Stdlib-only (Python >= 3.10). Keeps SciForge-OSS's single-source-of-truth layout
under ``skills/{orchestrator,meta-skills,support}/*`` + ``skills/shared-references/``
while giving hosts three standard capabilities:

  check   Validate every SKILL.md against the agentskills.io v1 frontmatter
          specification, verify flat multi-skill discovery roots
          (``.agents/skills/``, ``.claude/skills/``, and ``.atomcode/skills/``)
          stay 1-to-1 synced with ``skills/``, and verify ``bin/sciforge.js``
          forwards every subcommand registered in ``kernel/sciforge/cli.py``.
  sync    Regenerate flat relative symlinks in ``.agents/skills/``,
          ``.claude/skills/``, and ``.atomcode/skills/`` for every sub-skill
          in ``skills/``.
  export  Materialize one, several, or all skills into standalone, zero-``../``
          self-contained skill directories (``<out>/<skill-name>/``) by
          transitively vendoring referenced shared contracts into each skill's
          own ``references/`` (and ``assets/`` under ``--profile agentskills``).
          ``--profile portable-md`` emits strict Markdown-only bundles
          (``SKILL.md`` + ``references/**/*.md`` only, runtime script fences
          neutralized to ``text``) for zero-script sandboxed skill hosts.
"""
from __future__ import annotations

import argparse
import hashlib
import json
import os
import posixpath
import re
import shutil
import sys
from pathlib import Path
from urllib.parse import unquote

DEFAULT_ROOT = Path(__file__).resolve().parent.parent

SPEC_ALLOWED_TOP_KEYS = frozenset({
    "name",
    "description",
    "license",
    "compatibility",
    "metadata",
    "allowed-tools",
})
SKILL_NAME_RE = re.compile(r"^[a-z0-9]+(?:-[a-z0-9]+)*$")
NAME_MIN_CHARS = 2
NAME_MAX_CHARS = 64
DESC_MAX_CHARS = 1024
COMPAT_MAX_CHARS = 500
BODY_RECOMMENDED_LINES = 500
BODY_MAX_BYTES = 24576
EXPORT_MAX_BYTES = 8 * 1024 * 1024
RUNTIME_MANIFEST_REL = Path("scripts/gate_runtime_manifest.json")

# `v1.2`, `v3.10`, `v1.7.0` … anywhere in a description or a "Status (vX.Y)"
# line. A skill description is an index, not a changelog; the package version
# in package.json is the only version this repo pins.
VERSION_TAG_RE = re.compile(r"\bv\d+\.\d+(?:\.\d+)?\b")
STATUS_VERSION_RE = re.compile(r"^>\s*\*\*Status \(v[\d.]+\)\*\*")

SKILL_BUCKETS = ("orchestrator", "meta-skills", "support")
DISCOVERY_DIRS = (
    Path(".agents/skills"),
    Path(".claude/skills"),
    Path(".atomcode/skills"),
)

SKIP_SCHEMES = ("http://", "https://", "mailto:", "ftp://", "tel:", "data:")
RUNTIME_FENCE_RE = re.compile(
    r"^(\s*(?:`{3,}|~{3,}))\s*(?:bash|sh|shell|zsh|python|py|python3|javascript|js|node|typescript|ts)\b(.*)$",
    re.IGNORECASE,
)


def _unquote(value: str) -> str:
    value = value.strip()
    if len(value) >= 2 and value[0] == '"' and value[-1] == '"':
        return value[1:-1].replace('\\"', '"').replace("\\\\", "\\")
    if len(value) >= 2 and value[0] == "'" and value[-1] == "'":
        return value[1:-1].replace("''", "'")
    return value


def _quote_yaml(value: str) -> str:
    escaped = value.replace("\\", "\\\\").replace('"', '\\"').replace("\n", " ")
    return f'"{escaped}"'


def parse_frontmatter(text: str) -> tuple[dict | None, str, list[str]]:
    """Parse agentskills.io YAML frontmatter (stdlib-only).

    Returns ``(data_dict_or_None, body_text, errors)``. Supports top-level
    scalar keys, multi-line block scalars (``|`` / ``>``), and one level of
    indented ``metadata:`` string-to-string pairs.
    """
    m = re.match(r"^---\r?\n(.*?)\r?\n---(?:\r?\n|$)", text, re.S)
    if not m:
        return None, text, ["missing or malformed YAML frontmatter block (--- ... ---)"]
    raw = m.group(1)
    body = text[m.end():]
    data: dict = {}
    errors: list[str] = []
    in_metadata = False
    block_key: str | None = None
    block_style: str = ""
    block_lines: list[str] = []

    def _flush_block() -> None:
        nonlocal block_key, block_style, block_lines
        if block_key is not None:
            joined = (
                "\n".join(ln for ln in block_lines).strip()
                if block_style.startswith("|")
                else " ".join(ln.strip() for ln in block_lines if ln.strip()).strip()
            )
            data[block_key] = joined
            block_key = None
            block_style = ""
            block_lines = []

    for idx, line in enumerate(raw.splitlines(), start=2):
        indent = len(line) - len(line.lstrip(" "))
        if block_key is not None:
            if not line.strip():
                block_lines.append("")
                continue
            if indent > 0:
                if "\t" in line[:indent]:
                    errors.append(f"line {idx}: tab indentation is not allowed in YAML frontmatter")
                    continue
                block_lines.append(line.strip() if not block_style.startswith("|") else line.lstrip(" "))
                continue
            _flush_block()

        if not line.strip() or line.lstrip().startswith("#"):
            continue
        if "\t" in line[:indent]:
            errors.append(f"line {idx}: tab indentation is not allowed in YAML frontmatter")
            continue
        if indent == 0:
            in_metadata = False
            if ":" not in line:
                errors.append(f"line {idx}: expected 'key: value' mapping")
                continue
            key, val = line.split(":", 1)
            key = key.strip()
            val = val.strip()
            if key in data:
                errors.append(f"line {idx}: duplicate top-level key {key!r}")
                continue
            if key == "metadata" and not val:
                data["metadata"] = {}
                in_metadata = True
                continue
            if val in ("|", "|-", ">", ">-"):
                block_key = key
                block_style = val
                block_lines = []
                continue
            data[key] = _unquote(val)
        else:
            if not in_metadata:
                errors.append(f"line {idx}: unexpected indented line outside 'metadata:' block")
                continue
            if ":" not in line:
                errors.append(f"line {idx}: expected 'key: value' inside metadata")
                continue
            mkey, mval = line.split(":", 1)
            mkey = mkey.strip()
            mval = mval.strip()
            if mkey in data["metadata"]:
                errors.append(f"line {idx}: duplicate metadata key {mkey!r}")
                continue
            data["metadata"][mkey] = _unquote(mval)

    _flush_block()
    return data, body, errors


def discover_sub_skills(root: Path) -> list[Path]:
    """Return sorted list of ``skills/{orchestrator,meta-skills,support}/*/SKILL.md``."""
    found: list[Path] = []
    skills_root = root / "skills"
    if not skills_root.is_dir():
        return found
    for bucket in SKILL_BUCKETS:
        bdir = skills_root / bucket
        if not bdir.is_dir():
            continue
        for child in sorted(bdir.iterdir()):
            skill_md = child / "SKILL.md"
            if child.is_dir() and skill_md.is_file():
                found.append(skill_md)
    return found


def _repo_version(root: Path) -> str | None:
    pkg = root / "package.json"
    if not pkg.is_file():
        return None
    try:
        return str(json.loads(pkg.read_text(encoding="utf-8"))["version"])
    except (OSError, ValueError, KeyError):
        return None


def check_cli_parity(root: Path) -> list[str]:
    """Verify every kernel CLI subcommand is forwarded by ``bin/sciforge.js``."""
    cli_py = root / "kernel" / "sciforge" / "cli.py"
    cli_js = root / "bin" / "sciforge.js"
    if not cli_py.is_file() or not cli_js.is_file():
        return []
    py_cmds = sorted(set(re.findall(r'add_parser\(\s*["\']([a-z0-9_-]+)["\']',
                                    cli_py.read_text(encoding="utf-8"))))
    js_cmds = sorted(set(re.findall(r'case\s+["\']([a-z0-9_-]+)["\']',
                                    cli_js.read_text(encoding="utf-8"))))
    missing = sorted(set(py_cmds) - set(js_cmds))
    if not missing:
        return []
    return [f"bin/sciforge.js missing kernel CLI subcommand(s): {', '.join(missing)}"]


def check_skills(root: Path) -> tuple[bool, list[str]]:
    """Validate all SKILL.md files, flat discovery sync, and CLI parity.

    Returns ``(ok, messages)`` matching ``scripts/ci_check.py``'s convention.
    """
    root = root.resolve()
    errors: list[str] = []
    warnings: list[str] = []
    expected_ver = _repo_version(root)

    root_skill = root / "SKILL.md"
    sub_skills = discover_sub_skills(root)
    all_skills: list[tuple[Path, bool]] = []
    if root_skill.is_file():
        all_skills.append((root_skill, True))
    else:
        errors.append("root SKILL.md is missing")
    for p in sub_skills:
        all_skills.append((p, False))

    seen_names: dict[str, str] = {}
    for skill_md, is_root in all_skills:
        rel = skill_md.relative_to(root).as_posix()
        text = skill_md.read_text(encoding="utf-8", errors="replace")
        fm, body, parse_errs = parse_frontmatter(text)
        for err in parse_errs:
            errors.append(f"{rel}: {err}")
        if fm is None:
            continue

        extra_keys = sorted(set(fm.keys()) - SPEC_ALLOWED_TOP_KEYS)
        if extra_keys:
            errors.append(
                f"{rel}: non-standard top-level frontmatter key(s) {extra_keys} "
                f"(allowed by agentskills.io: {sorted(SPEC_ALLOWED_TOP_KEYS)}; move custom fields under metadata:)"
            )

        name = fm.get("name", "")
        if not isinstance(name, str) or not name:
            errors.append(f"{rel}: missing required frontmatter key 'name'")
        else:
            if not (NAME_MIN_CHARS <= len(name) <= NAME_MAX_CHARS) or not SKILL_NAME_RE.match(name):
                errors.append(
                    f"{rel}: invalid skill name {name!r} "
                    "(must be 2-64 lowercase alphanumeric/hyphen chars)"
                )
            if not is_root and name != skill_md.parent.name:
                errors.append(
                    f"{rel}: name {name!r} does not match parent directory {skill_md.parent.name!r}"
                )
            if name in seen_names:
                errors.append(f"{rel}: duplicate skill name {name!r} (already in {seen_names[name]})")
            seen_names[name] = rel

        desc = fm.get("description", "")
        if not isinstance(desc, str) or not desc.strip():
            errors.append(f"{rel}: missing required frontmatter key 'description'")
        elif len(desc) > DESC_MAX_CHARS:
            errors.append(
                f"{rel}: description length {len(desc)} exceeds agentskills.io limit of {DESC_MAX_CHARS}"
            )

        compat = fm.get("compatibility")
        if compat is not None and (not isinstance(compat, str) or len(compat) > COMPAT_MAX_CHARS):
            errors.append(f"{rel}: compatibility must be a string <= {COMPAT_MAX_CHARS} chars")

        allowed = fm.get("allowed-tools")
        if allowed is not None and (not isinstance(allowed, str) or not allowed.strip()):
            errors.append(f"{rel}: allowed-tools must be a non-empty string when declared")

        meta = fm.get("metadata")
        if meta is not None:
            if not isinstance(meta, dict) or not all(
                isinstance(k, str) and isinstance(v, str) for k, v in meta.items()
            ):
                errors.append(f"{rel}: metadata must be a string-to-string map")
            elif expected_ver and meta.get("version") and meta["version"] != expected_ver:
                errors.append(
                    f"{rel}: metadata.version={meta['version']!r} != package.json version {expected_ver!r}"
                )

        body_lines = len(body.splitlines())
        if body_lines > BODY_RECOMMENDED_LINES:
            errors.append(
                f"{rel}: body is {body_lines} lines (> {BODY_RECOMMENDED_LINES} max); split details into references/*.md"
            )
        body_bytes = len(body.encode("utf-8"))
        if body_bytes > BODY_MAX_BYTES:
            errors.append(
                f"{rel}: body is {body_bytes} bytes (> {BODY_MAX_BYTES} byte progressive-disclosure cap); move details into references/*.md"
            )

        # Version drift: a `description` is an INDEX of what the skill does and
        # when it fires, not a changelog. Per-sub-skill version tags use a
        # different numbering scheme from the package version, so they can only
        # ever go stale — and once stale they misinform the reader about what is
        # current. This repo drifted to six coexisting schemes (v1.4.0, v1.7,
        # v1.7.0, v1.7.1, v2.0, v3.x, v5.3, v6.0) before this check existed.
        drift = VERSION_TAG_RE.findall(str(fm.get("description", "")))
        if drift:
            errors.append(
                f"{rel}: description carries version tag(s) {drift} — describe what the "
                "skill does and when it fires, not what changed in which release"
            )
        status_drift = [ln for ln in body.splitlines()
                        if STATUS_VERSION_RE.match(ln.strip())]
        if status_drift:
            errors.append(
                f"{rel}: body has a versioned 'Status (vX.Y)' line ({len(status_drift)} "
                "occurrence) — state the current behaviour without a release tag"
            )

    # Runtime export manifest is part of the shipped contract for full repos.
    if (root / "kernel" / "sciforge").is_dir():
        manifest_path = root / RUNTIME_MANIFEST_REL
        if not manifest_path.is_file():
            errors.append(f"{RUNTIME_MANIFEST_REL.as_posix()}: missing runtime dependency manifest")
        else:
            try:
                runtime = json.loads(manifest_path.read_text(encoding="utf-8"))
                entries = runtime.get("scripts", {})
                for script_rel, entry in entries.items():
                    if not (root / script_rel).is_file():
                        errors.append(f"{RUNTIME_MANIFEST_REL.as_posix()}: missing script {script_rel}")
                    for dep in entry.get("scripts", []):
                        if not (root / dep).is_file():
                            errors.append(f"{RUNTIME_MANIFEST_REL.as_posix()}: missing dependency {dep}")
                    for pkg_rel in entry.get("kernel_packages", []):
                        if not (root / pkg_rel).is_dir():
                            errors.append(f"{RUNTIME_MANIFEST_REL.as_posix()}: missing package {pkg_rel}")
                    for cfg_rel in entry.get("kernel_config", []):
                        if not (root / cfg_rel).is_file():
                            errors.append(f"{RUNTIME_MANIFEST_REL.as_posix()}: missing config {cfg_rel}")
                    schemas = entry.get("schemas") or {}
                    if schemas and not (root / schemas.get("source", "")).is_dir():
                        errors.append(f"{RUNTIME_MANIFEST_REL.as_posix()}: missing schema directory")
            except (OSError, ValueError, AttributeError) as exc:
                errors.append(f"{RUNTIME_MANIFEST_REL.as_posix()}: invalid ({exc})")

    # Multi-skill flat discovery directories
    expected_map = {p.parent.name: p.parent for p in sub_skills}
    for rel_dir in DISCOVERY_DIRS:
        ddir = root / rel_dir
        if not ddir.is_dir():
            errors.append(
                f"{rel_dir.as_posix()}: missing flat multi-skill discovery directory "
                "(run `python3 scripts/skills_tool.py sync`)"
            )
            continue
        actual_entries = {e.name: e for e in ddir.iterdir() if not e.name.startswith(".")}
        missing = sorted(set(expected_map) - set(actual_entries))
        extra = sorted(set(actual_entries) - set(expected_map))
        if missing:
            errors.append(
                f"{rel_dir.as_posix()}: missing {len(missing)} skill(s): {', '.join(missing)} "
                "(run `python3 scripts/skills_tool.py sync`)"
            )
        if extra:
            errors.append(
                f"{rel_dir.as_posix()}: unexpected extra entry/entries: {', '.join(extra)}"
            )
        for sname, expected_target in sorted(expected_map.items()):
            entry = actual_entries.get(sname)
            if entry is None:
                continue
            if not entry.exists():
                errors.append(
                    f"{rel_dir.as_posix()}/{sname}: broken discovery entry -> "
                    f"{expected_target.relative_to(root).as_posix()}"
                )
            elif entry.is_symlink():
                if entry.resolve() != expected_target.resolve():
                    errors.append(
                        f"{rel_dir.as_posix()}/{sname}: does not resolve to "
                        f"{expected_target.relative_to(root).as_posix()}"
                    )
            elif not (entry / "SKILL.md").is_file():
                errors.append(f"{rel_dir.as_posix()}/{sname}: target lacks SKILL.md")
            elif (entry / "SKILL.md").read_text(encoding="utf-8", errors="replace") != (
                expected_target / "SKILL.md"
            ).read_text(encoding="utf-8", errors="replace"):
                errors.append(
                    f"{rel_dir.as_posix()}/{sname}: copied SKILL.md out of sync with "
                    f"{expected_target.relative_to(root).as_posix()}"
                )

    errors.extend(check_cli_parity(root))

    if errors:
        return False, errors + warnings
    summary = [
        f"agentskills.io frontmatter OK: {len(all_skills)} SKILL.md file(s) "
        f"(1 root + {len(sub_skills)} sub-skills)",
        f"multi-skill discovery sync OK: {', '.join(d.as_posix() for d in DISCOVERY_DIRS)} "
        f"({len(sub_skills)}/{len(sub_skills)} skills)",
        "CLI parity OK: bin/sciforge.js forwards all kernel/sciforge/cli.py subcommands",
    ]
    return True, summary + warnings


def _sync_entry(link_path: Path, target_dir: Path, rel_target: str, *, allow_copy: bool = True) -> str:
    """Place discovery entry via relative symlink, falling back to directory copy on OSError."""
    try:
        os.symlink(rel_target, link_path)
        return "symlink"
    except OSError:
        if not allow_copy:
            raise
        shutil.copytree(target_dir, link_path)
        return "copy"


def sync_discovery(root: Path, *, mode: str = "auto") -> dict:
    """Create/update flat relative symlinks (or copies on Windows/non-symlink FS)
    in ``.agents/skills``, ``.claude/skills``, and ``.atomcode/skills``."""
    root = root.resolve()
    sub_skills = discover_sub_skills(root)
    expected = {p.parent.name: p.parent for p in sub_skills}
    report: dict[str, dict] = {}
    allow_copy = mode in ("auto", "copy")

    for rel_dir in DISCOVERY_DIRS:
        ddir = root / rel_dir
        ddir.mkdir(parents=True, exist_ok=True)
        created, updated, removed = [], [], []
        used_mode = "copy" if mode == "copy" else "symlink"

        for entry in sorted(ddir.iterdir()):
            if entry.name.startswith("."):
                continue
            if entry.name not in expected:
                if entry.is_symlink() or entry.is_file():
                    entry.unlink()
                else:
                    shutil.rmtree(entry)
                removed.append(entry.name)

        for name, target_dir in sorted(expected.items()):
            link_path = ddir / name
            rel_target = Path(os.path.relpath(target_dir, ddir)).as_posix()
            if mode == "copy":
                if link_path.is_symlink() or link_path.is_file():
                    link_path.unlink()
                    updated.append(name)
                elif link_path.is_dir():
                    shutil.rmtree(link_path)
                    updated.append(name)
                else:
                    created.append(name)
                shutil.copytree(target_dir, link_path)
                continue
            if link_path.is_symlink():
                if os.readlink(link_path) == rel_target:
                    continue
                link_path.unlink()
                used_mode = _sync_entry(link_path, target_dir, rel_target, allow_copy=allow_copy)
                updated.append(name)
            elif link_path.exists():
                if link_path.is_dir() and (link_path / "SKILL.md").is_file() and os.name == "nt":
                    shutil.rmtree(link_path)
                    used_mode = _sync_entry(link_path, target_dir, rel_target, allow_copy=allow_copy)
                    updated.append(name)
                    continue
                if link_path.is_dir():
                    shutil.rmtree(link_path)
                else:
                    link_path.unlink()
                used_mode = _sync_entry(link_path, target_dir, rel_target, allow_copy=allow_copy)
                updated.append(name)
            else:
                used_mode = _sync_entry(link_path, target_dir, rel_target, allow_copy=allow_copy)
                created.append(name)

        report[rel_dir.as_posix()] = {
            "total": len(expected),
            "mode": used_mode,
            "created": created,
            "updated": updated,
            "removed": removed,
        }
    return report


# ---------------- self-contained portable exporter ----------------

def _rewrite_markdown_links(text: str, transform) -> str:
    """Rewrite inline ``[label](target)`` links outside fenced code blocks.

    ``transform(label, raw_target)`` returns either a replacement markdown
    string for the whole ``[label](raw_target)`` span, or ``None`` to keep it
    unchanged.
    """
    lines = text.splitlines(keepends=True)
    out: list[str] = []
    fence: str | None = None

    for line in lines:
        stripped = line.lstrip()
        if fence is None and (stripped.startswith("```") or stripped.startswith("~~~")):
            fence = stripped[:3]
            out.append(line)
            continue
        if fence is not None:
            if stripped.startswith(fence):
                fence = None
            out.append(line)
            continue
        out.append(_rewrite_links_on_line(line, transform))
    return "".join(out)


def _rewrite_links_on_line(line: str, transform) -> str:
    result: list[str] = []
    i = 0
    n = len(line)
    while i < n:
        if line[i] == "[" and (i == 0 or line[i - 1] != "!"):
            close_br = line.find("]", i + 1)
            if close_br != -1 and close_br + 1 < n and line[close_br + 1] == "(":
                j = close_br + 2
                depth = 0
                k = j
                while k < n:
                    ch = line[k]
                    if ch == "(":
                        depth += 1
                    elif ch == ")":
                        if depth == 0:
                            break
                        depth -= 1
                    k += 1
                if k < n and line[k] == ")":
                    label = line[i + 1:close_br]
                    raw_target = line[j:k]
                    replaced = transform(label, raw_target)
                    if replaced is not None:
                        result.append(replaced)
                    else:
                        result.append(line[i:k + 1])
                    i = k + 1
                    continue
        result.append(line[i])
        i += 1
    return "".join(result)


def _neutralize_runtime_fences(text: str) -> str:
    """Replace every executable script code fence line with a plain ``text`` fence.

    Applied per-line (including inside nested 4-backtick examples) so strict
    line-oriented static validators never see an executable language fence.
    """
    out: list[str] = []
    for line in text.splitlines(keepends=True):
        m = RUNTIME_FENCE_RE.match(line.rstrip("\r\n"))
        if m:
            eol = "\r\n" if line.endswith("\r\n") else ("\n" if line.endswith("\n") else "")
            out.append(f"{m.group(1)}text{eol}")
        else:
            out.append(line)
    return "".join(out)


def _format_minimal_frontmatter(text: str) -> str:
    fm, body, errs = parse_frontmatter(text)
    if fm is None or errs:
        return text
    name = fm.get("name", "")
    desc = fm.get("description", "")
    header = f"---\nname: {name}\ndescription: {_quote_yaml(desc)}\n---\n"
    return header + body


def _is_sibling_skill_md(root: Path, skill_md: Path, cand: Path) -> bool:
    """True when `cand` is a DIFFERENT skill's SKILL.md (never inline/recurse into it)."""
    if cand.name != "SKILL.md" or cand.resolve() == skill_md.resolve():
        return False
    try:
        rel = cand.resolve().relative_to(root).as_posix()
    except ValueError:
        return False
    return rel == "SKILL.md" or any(rel.startswith(f"skills/{b}/") for b in SKILL_BUCKETS)


_SCRIPT_BACKTICK_RE = re.compile(r"(?<![A-Za-z0-9_./-])(scripts/[A-Za-z0-9_./-]+\.py)\b")


def _destination_rel_for(root: Path, skill_dir: Path, target_file: Path, profile: str) -> str | None:
    """Choose deterministic in-package relative path for a linked file."""
    is_md = target_file.suffix.lower() == ".md"
    if not is_md and profile == "portable-md":
        return None
    try:
        inside = target_file.relative_to(skill_dir).as_posix()
        if is_md:
            return inside if inside == "SKILL.md" or inside.startswith("references/") else f"references/{inside}"
        return inside
    except ValueError:
        pass

    try:
        repo_rel = target_file.relative_to(root).as_posix()
    except ValueError:
        return None

    if is_md:
        if repo_rel.startswith("skills/shared-references/"):
            sub = repo_rel[len("skills/shared-references/"):]
            return f"references/shared/{sub}"
        if repo_rel.startswith("skills/"):
            sub = repo_rel[len("skills/"):]
            return f"references/{sub}"
        return f"references/repo/{repo_rel}"
    if repo_rel.startswith("scripts/"):
        return repo_rel
    return f"assets/{repo_rel}"


def _vendor_repo_script(root: Path, dst_root: Path, rel_script: str, vendored_assets: list[str]) -> None:
    src = (root / rel_script).resolve()
    if not src.is_file():
        return
    try:
        src.relative_to(root)
    except ValueError:
        return
    dst = dst_root / rel_script
    dst.parent.mkdir(parents=True, exist_ok=True)
    if not dst.exists():
        shutil.copy2(src, dst)
    if rel_script not in vendored_assets:
        vendored_assets.append(rel_script)
    # If script lives inside a package subdir under scripts/ (e.g. scripts/plotting/render_figure.py),
    # copy sibling helper files in that subdir so relative imports work.
    if src.parent != (root / "scripts"):
        for sib in sorted(src.parent.iterdir()):
            if sib.is_file() and sib.suffix.lower() in (".py", ".json", ".yaml", ".yml", ".txt") and not sib.name.startswith("."):
                sib_rel = sib.relative_to(root).as_posix()
                sib_dst = dst_root / sib_rel
                sib_dst.parent.mkdir(parents=True, exist_ok=True)
                if not sib_dst.exists():
                    shutil.copy2(sib, sib_dst)
                if sib_rel not in vendored_assets:
                    vendored_assets.append(sib_rel)
    if rel_script == "scripts/metric_unity_gate.py":
        _vendor_repo_script(root, dst_root, "scripts/numeric_consistency_gate.py", vendored_assets)
    if rel_script == "scripts/dep_gate.py":
        dep_cfg = root / "kernel" / "config" / "dependencies.json"
        if dep_cfg.is_file():
            dep_rel = "kernel/config/dependencies.json"
            dep_dst = dst_root / dep_rel
            dep_dst.parent.mkdir(parents=True, exist_ok=True)
            if not dep_dst.exists():
                shutil.copy2(dep_cfg, dep_dst)
            if dep_rel not in vendored_assets:
                vendored_assets.append(dep_rel)


def _load_runtime_manifest(root: Path) -> dict:
    path = root / RUNTIME_MANIFEST_REL
    if not path.is_file():
        return {}
    try:
        doc = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return {}
    return doc.get("scripts", {}) if isinstance(doc, dict) else {}


def _copy_runtime_file(root: Path, dst_root: Path, src_rel: str,
                       dst_rel: str, vendored_assets: list[str]) -> None:
    src = (root / src_rel).resolve()
    if not src.is_file():
        raise FileNotFoundError(f"runtime dependency missing: {src_rel}")
    try:
        src.relative_to(root)
    except ValueError as exc:
        raise ValueError(f"runtime dependency escapes repository: {src_rel}") from exc
    dst = dst_root / dst_rel
    dst.parent.mkdir(parents=True, exist_ok=True)
    shutil.copy2(src, dst)
    if dst_rel not in vendored_assets:
        vendored_assets.append(dst_rel)


def _vendor_runtime_closure(root: Path, dst_root: Path, rel_script: str,
                            vendored_assets: list[str], manifest: dict,
                            seen: set[str] | None = None) -> None:
    seen = seen if seen is not None else set()
    if rel_script in seen:
        return
    seen.add(rel_script)
    _vendor_repo_script(root, dst_root, rel_script, vendored_assets)
    entry = manifest.get(rel_script) or {}
    for dep in entry.get("scripts", []):
        _vendor_runtime_closure(root, dst_root, dep, vendored_assets, manifest, seen)
    for pkg_rel in entry.get("kernel_packages", []):
        pkg = root / pkg_rel
        if not pkg.is_dir():
            raise FileNotFoundError(f"runtime package missing: {pkg_rel}")
        for src in sorted(pkg.rglob("*.py")):
            src_rel = src.relative_to(root).as_posix()
            _copy_runtime_file(root, dst_root, src_rel, src_rel, vendored_assets)
    for cfg_rel in entry.get("kernel_config", []):
        _copy_runtime_file(root, dst_root, cfg_rel, cfg_rel, vendored_assets)
    schemas = entry.get("schemas")
    if schemas:
        src_dir = root / schemas["source"]
        if not src_dir.is_dir():
            raise FileNotFoundError(f"schema directory missing: {schemas['source']}")
        for src in sorted(src_dir.glob(schemas.get("glob", "*.json"))):
            dst_rel = (Path(schemas.get("destination", "schemas")) / src.name).as_posix()
            _copy_runtime_file(root, dst_root, src.relative_to(root).as_posix(),
                               dst_rel, vendored_assets)


def _write_export_manifest(dst_root: Path, info: dict) -> dict:
    files = []
    total = 0
    for path in sorted(p for p in dst_root.rglob("*") if p.is_file()):
        if path.name == "EXPORT_MANIFEST.json":
            continue
        size = path.stat().st_size
        total += size
        files.append({
            "path": path.relative_to(dst_root).as_posix(),
            "bytes": size,
            "sha256": hashlib.sha256(path.read_bytes()).hexdigest(),
        })
    doc = {
        "schema_version": 1,
        "skill": info["skill"],
        "profile": info["profile"],
        "files": files,
        "total_bytes": total,
        "max_bytes": EXPORT_MAX_BYTES,
        "references": info.get("references", []),
        "assets": info.get("assets", []),
    }
    (dst_root / "EXPORT_MANIFEST.json").write_text(
        json.dumps(doc, indent=2, ensure_ascii=False) + "\n", encoding="utf-8")
    return doc


def export_one_skill(
    root: Path,
    skill_md: Path,
    out_root: Path,
    *,
    profile: str = "agentskills",
    minimal_frontmatter: bool = False,
) -> dict:
    """Export one skill into ``<out_root>/<skill-name>/`` with all links self-contained."""
    root = root.resolve()
    runtime_manifest = _load_runtime_manifest(root)
    skill_dir = skill_md.parent.resolve()
    skill_name = skill_dir.name
    dst_root = (out_root / skill_name).resolve()
    if dst_root.exists():
        shutil.rmtree(dst_root)
    dst_root.mkdir(parents=True, exist_ok=True)

    # Queue of (source_path, depth) to process (depth 0 = files inside skill_dir)
    mapped: dict[Path, str] = {skill_md.resolve(): "SKILL.md"}
    queue: list[tuple[Path, int]] = [(skill_md.resolve(), 0)]
    processed: set[Path] = set()
    vendored_refs: list[str] = []
    vendored_assets: list[str] = []
    stripped_non_md: list[str] = []
    referenced_scripts: set[str] = set()

    # Copy all non-markdown local skill assets directly (e.g. templates/default/main.tex)
    if profile == "agentskills":
        for lf in sorted(skill_dir.rglob("*")):
            if not lf.is_file() or lf.suffix.lower() == ".md":
                continue
            if any(part == "__pycache__" or part.startswith(".") for part in lf.relative_to(skill_dir).parts):
                continue
            rel_in_skill = lf.relative_to(skill_dir).as_posix()
            out_lf = dst_root / rel_in_skill
            out_lf.parent.mkdir(parents=True, exist_ok=True)
            shutil.copy2(lf, out_lf)
            if rel_in_skill not in vendored_assets:
                vendored_assets.append(rel_in_skill)

    while queue:
        src, depth = queue.pop(0)
        if src in processed:
            continue
        processed.add(src)
        dst_rel = mapped[src]
        dst_path = dst_root / dst_rel
        dst_path.parent.mkdir(parents=True, exist_ok=True)

        if src.suffix.lower() != ".md":
            shutil.copy2(src, dst_path)
            if dst_rel not in vendored_assets:
                vendored_assets.append(dst_rel)
            continue

        raw_text = src.read_text(encoding="utf-8", errors="replace")

        def _transform(label: str, raw_target: str) -> str | None:
            tgt = raw_target.strip()
            title_part = ""
            if " " in tgt and not tgt.startswith("<"):
                parts = tgt.split(None, 1)
                tgt, title_part = parts[0], " " + parts[1]
            tgt_clean = tgt.strip("<>")
            if not tgt_clean or tgt_clean.startswith("#") or tgt_clean.startswith("//"):
                return None
            if tgt_clean.lower().startswith(SKIP_SCHEMES):
                return None

            path_part, sep, frag = tgt_clean.partition("#")
            path_part = path_part.split("?", 1)[0]
            if not path_part:
                return None
            decoded = unquote(path_part)
            if decoded.startswith("/"):
                cand = (root / decoded.lstrip("/")).resolve()
            else:
                cand = (src.parent / decoded).resolve()
            if not cand.exists():
                return None

            # Stop transitive cross-skill explosion: sibling SKILL.md files are
            # installed alongside this skill in the host, never vendored inside references/.
            if _is_sibling_skill_md(root, skill_md, cand):
                sib_name = cand.parent.name if cand.parent != root else "sciforge-oss"
                return f"{label} (sibling skill: `{sib_name}`)"

            try:
                inside_own_skill = cand.is_relative_to(skill_dir)
            except AttributeError:
                inside_own_skill = str(cand).startswith(str(skill_dir))

            # Directory link (e.g. templates/, schemas/, or shared-references/)
            if cand.is_dir():
                rel_note = cand.relative_to(root).as_posix() if str(cand).startswith(str(root)) else decoded
                if profile == "portable-md":
                    stripped_non_md.append(rel_note)
                    return f"{label} (`{rel_note}`)"
                non_md_files = [f for f in cand.rglob("*") if f.is_file() and f.suffix.lower() != ".md"]
                if not non_md_files:
                    return f"{label} (`{rel_note}`)"
                try:
                    dst_dir_rel = cand.relative_to(skill_dir).as_posix()
                except ValueError:
                    dst_dir_rel = f"assets/{rel_note}"
                dst_dir = dst_root / dst_dir_rel
                dst_dir.mkdir(parents=True, exist_ok=True)
                for nf in non_md_files:
                    sub_rel = nf.relative_to(cand)
                    out_f = dst_dir / sub_rel
                    out_f.parent.mkdir(parents=True, exist_ok=True)
                    shutil.copy2(nf, out_f)
                    asset_rel = (Path(dst_dir_rel) / sub_rel).as_posix()
                    if asset_rel not in vendored_assets:
                        vendored_assets.append(asset_rel)
                rel_link = posixpath.relpath(dst_dir_rel, posixpath.dirname(dst_rel) or ".")
                return f"[{label}]({rel_link}{sep}{frag}{title_part})"

            target_dst_rel = mapped.get(cand)
            if target_dst_rel is None:
                # Limit external doc traversal to 1 hop from the skill's own files
                # so cross-linked shared-references don't transitively pull the entire repo.
                if depth >= 1 and not inside_own_skill and cand.suffix.lower() != ".json":
                    rel_note = cand.relative_to(root).as_posix() if str(cand).startswith(str(root)) else decoded
                    return f"{label} (`{rel_note}`)"
                target_dst_rel = _destination_rel_for(root, skill_dir, cand, profile)
                if target_dst_rel is None:
                    rel_note = cand.relative_to(root).as_posix() if str(cand).startswith(str(root)) else decoded
                    stripped_non_md.append(rel_note)
                    return f"{label} (`{rel_note}`)"
                mapped[cand] = target_dst_rel
                next_depth = 0 if inside_own_skill else depth + 1
                queue.append((cand, next_depth))

            rel_link = posixpath.relpath(target_dst_rel, posixpath.dirname(dst_rel) or ".")
            return f"[{label}]({rel_link}{sep}{frag}{title_part})"

        rewritten = _rewrite_markdown_links(raw_text, _transform)
        if profile == "agentskills":
            for m_sc in _SCRIPT_BACKTICK_RE.findall(rewritten):
                referenced_scripts.add(m_sc)
        if profile == "portable-md":
            rewritten = _neutralize_runtime_fences(rewritten)
        if dst_rel == "SKILL.md" and minimal_frontmatter:
            rewritten = _format_minimal_frontmatter(rewritten)

        dst_path.write_text(rewritten, encoding="utf-8")
        if dst_rel != "SKILL.md" and dst_rel not in vendored_refs:
            vendored_refs.append(dst_rel)

    if profile == "agentskills":
        for rel_sc in sorted(referenced_scripts):
            _vendor_runtime_closure(root, dst_root, rel_sc, vendored_assets,
                                    runtime_manifest)

    # Post-export self-containment verification
    info = {
        "skill": skill_name,
        "path": str(dst_root),
        "profile": profile,
        "references": sorted(vendored_refs),
        "assets": sorted(vendored_assets),
        "non_md_inlined": sorted(set(stripped_non_md)),
        "errors": verify_exported_skill(dst_root, profile=profile),
    }
    if profile == "agentskills":
        export_manifest = _write_export_manifest(dst_root, info)
        info["size_bytes"] = export_manifest["total_bytes"]
        if export_manifest["total_bytes"] > EXPORT_MAX_BYTES:
            info["errors"].append(
                f"export exceeds {EXPORT_MAX_BYTES} bytes: {export_manifest['total_bytes']}")
    else:
        info["size_bytes"] = sum(
            p.stat().st_size for p in dst_root.rglob("*") if p.is_file())
    return info


def verify_exported_skill(skill_root: Path, *, profile: str = "agentskills") -> list[str]:
    """Verify an exported skill directory's links and file layout.

    Scope, stated precisely because the looser claim was untrue: every relative
    link OUTSIDE fenced code blocks must resolve inside the package and exist.
    Links inside fences are skipped — they belong to ```` ```markdown ````
    templates of generated artifacts (e.g. METHOD_REGISTRY.md), where a
    `../../shared-references/...` path is valid in the source repo and only
    looks escaping once shared references are inlined into the export. So a
    package can pass this check and still contain a fenced example whose link
    does not resolve inside the package; that is not a functional defect, but
    it means "zero out-of-bounds links" holds only outside fences.
    """
    errors: list[str] = []
    skill_root = skill_root.resolve()
    skill_md = skill_root / "SKILL.md"
    if not skill_md.is_file():
        return [f"{skill_root}: missing SKILL.md"]
    fm, _body, fm_errs = parse_frontmatter(skill_md.read_text(encoding="utf-8", errors="replace"))
    if fm_errs or not fm or not fm.get("name") or not fm.get("description"):
        errors.append(f"SKILL.md: invalid frontmatter ({'; '.join(fm_errs) or 'missing name/description'})")

    manifest_path = skill_root / "EXPORT_MANIFEST.json"
    if manifest_path.is_file():
        try:
            manifest = json.loads(manifest_path.read_text(encoding="utf-8"))
        except (OSError, ValueError) as exc:
            errors.append(f"EXPORT_MANIFEST.json: unreadable ({exc})")
            manifest = None
        if isinstance(manifest, dict):
            for row in manifest.get("files", []):
                rel = str(row.get("path") or "")
                path = skill_root / rel
                if not rel or not path.is_file():
                    errors.append(f"EXPORT_MANIFEST.json: missing file {rel}")
                    continue
                if path.stat().st_size != row.get("bytes"):
                    errors.append(f"EXPORT_MANIFEST.json: size mismatch {rel}")
                elif hashlib.sha256(path.read_bytes()).hexdigest() != row.get("sha256"):
                    errors.append(f"EXPORT_MANIFEST.json: hash mismatch {rel}")
            if int(manifest.get("total_bytes") or 0) > int(manifest.get("max_bytes") or EXPORT_MAX_BYTES):
                errors.append("EXPORT_MANIFEST.json: package exceeds size cap")

    img_re = re.compile(r"!\[[^\]]*\]\(([^)\n]+)\)")
    for p in sorted(skill_root.rglob("*")):
        rel = p.relative_to(skill_root).as_posix()
        if p.is_symlink():
            errors.append(f"{rel}: symlink not allowed in exported skill")
            continue
        if p.is_file() and profile == "portable-md":
            if rel != "SKILL.md" and not (rel.startswith("references/") and rel.endswith(".md")):
                errors.append(f"{rel}: portable-md allows only SKILL.md and references/**/*.md")
        if p.is_file() and p.suffix.lower() == ".md":
            text = p.read_text(encoding="utf-8", errors="replace")
            # Check no broken or escaping relative links (including images) outside fences
            def _check(_label: str, raw_target: str) -> None:
                tgt = raw_target.strip().split(None, 1)[0].strip("<>")
                if not tgt or tgt.startswith("#") or tgt.startswith("//") or tgt.lower().startswith(SKIP_SCHEMES):
                    return None
                path_part = unquote(tgt.split("#", 1)[0].split("?", 1)[0])
                if not path_part:
                    return None
                resolved = (p.parent / path_part).resolve()
                try:
                    resolved.relative_to(skill_root)
                except ValueError:
                    errors.append(f"{rel}: link escapes skill package -> {tgt}")
                    return None
                if not resolved.exists():
                    errors.append(f"{rel}: broken link -> {tgt}")
                return None

            _rewrite_markdown_links(text, _check)
            in_fence = False
            for ln in text.splitlines():
                if ln.lstrip().startswith(("```", "~~~")):
                    in_fence = not in_fence
                    continue
                if not in_fence:
                    for raw_img in img_re.findall(ln):
                        _check("img", raw_img)
    return errors


def export_skills(
    root: Path,
    out_dir: Path,
    *,
    skill_names: list[str] | None = None,
    export_all: bool = False,
    profile: str = "agentskills",
    minimal_frontmatter: bool = False,
    checksums: bool = False,
) -> dict:
    root = root.resolve()
    out_dir = out_dir.resolve()
    out_dir.mkdir(parents=True, exist_ok=True)
    by_name = {p.parent.name: p for p in discover_sub_skills(root)}

    if export_all:
        targets = [by_name[k] for k in sorted(by_name)]
    else:
        wanted = skill_names or []
        unknown = [n for n in wanted if n not in by_name]
        if unknown:
            raise ValueError(f"unknown skill(s): {', '.join(unknown)} (available: {', '.join(sorted(by_name))})")
        targets = [by_name[n] for n in wanted]

    results = [
        export_one_skill(
            root,
            sm,
            out_dir,
            profile=profile,
            minimal_frontmatter=minimal_frontmatter,
        )
        for sm in targets
    ]
    all_errors = [e for r in results for e in r["errors"]]

    checksums_path = None
    if checksums and not all_errors:
        lines = []
        for r in results:
            sroot = Path(r["path"])
            for f in sorted(sroot.rglob("*")):
                if f.is_file():
                    digest = hashlib.sha256(f.read_bytes()).hexdigest()
                    lines.append(f"{digest}  {f.relative_to(out_dir).as_posix()}")
        cpath = out_dir / "SHA256SUMS"
        cpath.write_text("\n".join(lines) + ("\n" if lines else ""), encoding="utf-8")
        checksums_path = str(cpath)

    return {
        "ok": not all_errors,
        "profile": profile,
        "out": str(out_dir),
        "exported": len(results),
        "checksums": checksums_path,
        "skills": results,
        "errors": all_errors,
    }


def main(argv: list[str] | None = None) -> int:
    ap = argparse.ArgumentParser(
        prog="skills_tool.py",
        description="SciForge-OSS standard Agent Skills (agentskills.io) validator, sync, and exporter.",
    )
    ap.add_argument("--repo-root", type=Path, default=DEFAULT_ROOT)
    sub = ap.add_subparsers(dest="cmd", required=True)

    p_chk = sub.add_parser("check", help="validate all SKILL.md files, discovery sync, and CLI parity")
    p_chk.add_argument("--json", action="store_true")

    p_sync = sub.add_parser("sync", help="sync flat .agents/skills, .claude/skills, and .atomcode/skills discovery")
    p_sync.add_argument("--mode", choices=["auto", "symlink", "copy"], default="auto")
    p_sync.add_argument("--json", action="store_true")

    p_exp = sub.add_parser("export", help="export standalone self-contained Agent Skill package(s)")
    p_exp.add_argument("--out", type=Path, required=True, help="output directory")
    grp = p_exp.add_mutually_exclusive_group(required=True)
    grp.add_argument("--all", action="store_true", help="export all sub-skills")
    grp.add_argument("--skill", nargs="+", help="skill name(s) to export")
    p_exp.add_argument(
        "--profile",
        choices=["agentskills", "portable-md"],
        default="agentskills",
        help="agentskills=full standard package (references/+assets/); "
             "portable-md=pure Markdown only (SKILL.md + references/*.md, no script fences)",
    )
    p_exp.add_argument(
        "--minimal-frontmatter",
        action="store_true",
        help="with portable-md, emit only name and description in frontmatter",
    )
    p_exp.add_argument(
        "--checksums",
        action="store_true",
        help="write SHA256SUMS at the export root directory",
    )
    p_exp.add_argument("--json", action="store_true")

    args = ap.parse_args(argv)
    if args.cmd == "check":
        ok, messages = check_skills(args.repo_root)
        if args.json:
            print(json.dumps({"ok": ok, "messages": messages}, indent=2, ensure_ascii=False))
        else:
            for m in messages:
                print(m)
            print("RESULT:", "PASS" if ok else "FAIL")
        return 0 if ok else 1

    if args.cmd == "sync":
        rep = sync_discovery(args.repo_root, mode=args.mode)
        if args.json:
            print(json.dumps(rep, indent=2, ensure_ascii=False))
        else:
            for d, info in rep.items():
                print(
                    f"synced {d} ({info.get('mode', 'symlink')}): total={info['total']} "
                    f"created={len(info['created'])} updated={len(info['updated'])} "
                    f"removed={len(info['removed'])}"
                )
        return 0

    if args.cmd == "export":
        try:
            rep = export_skills(
                args.repo_root,
                args.out,
                skill_names=args.skill,
                export_all=args.all,
                profile=args.profile,
                minimal_frontmatter=args.minimal_frontmatter,
                checksums=args.checksums,
            )
        except ValueError as exc:
            print(f"ERROR: {exc}", file=sys.stderr)
            return 2
        if args.json:
            print(json.dumps(rep, indent=2, ensure_ascii=False))
        else:
            print(
                f"exported {rep['exported']} skill(s) to {rep['out']} "
                f"(profile={rep['profile']}, ok={rep['ok']})"
            )
            for s in rep["skills"]:
                print(
                    f"  - {s['skill']}: {len(s['references'])} ref(s), "
                    f"{len(s['assets'])} asset(s), {len(s['errors'])} error(s)"
                )
            for e in rep["errors"]:
                print(f"  ERROR: {e}", file=sys.stderr)
        return 0 if rep["ok"] else 1

    return 2


if __name__ == "__main__":
    sys.exit(main())
