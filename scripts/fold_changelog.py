#!/usr/bin/env python3
"""Fold ``changelog.d/`` fragments into a release section of ``CHANGELOG.md``.

Every PR adds one small fragment file, ``changelog.d/<issue>.md`` (or
``<issue>-<slug>.md`` when one issue has two PRs), instead of editing
``CHANGELOG.md``. A fragment holds any of ``### Added``, ``### Changed`` and
``### Fixed``, plus a required ``### Wire-compat`` section with four numbered
items. See ``changelog.d/README.md`` for the format.

Usage:
    scripts/fold_changelog.py --check          # validate fragments, write nothing
    scripts/fold_changelog.py 0.4.0            # fold into a new release section
    scripts/fold_changelog.py 0.4.0 --date 2026-12-30

Exit codes: 0 ok, 1 refused (nothing written), 2 usage error.

Standard library only; works on Python 3.10.
"""

import argparse
import datetime
import os
import re
import sys
import tempfile
from pathlib import Path

REPO = Path(__file__).resolve().parent.parent

ENTRY_SECTIONS = ("Added", "Changed", "Fixed")
WIRE_SECTION = "Wire-compat"
ALLOWED_HEADINGS = {f"### {name}" for name in (*ENTRY_SECTIONS, WIRE_SECTION)}
WIRE_LABELS = (
    "Envelope shape",
    "Topic layout",
    "Retain/QoS defaults",
    "MCP tool contract",
)

NAME_RE = re.compile(r"(\d+)(?:-[A-Za-z0-9][A-Za-z0-9_-]*)?\.md")
HEADING_RE = re.compile(r"^#{1,6} ")
WIRE_ITEM_RE = re.compile(r"^(\d+)\.\s+([^:]+):\s*(.*)$")
VERSION_RE = re.compile(r"\d+\.\d+\.\d+(?:[-.+][0-9A-Za-z.-]+)?")
DATE_RE = re.compile(r"\d{4}-\d{2}-\d{2}")
RELEASE_HEADING_RE = re.compile(r"^## \[", re.M)


class Fragment:
    def __init__(self, path, issue):
        self.path = path
        self.name = path.name
        self.issue = issue
        self.sections = {}  # entry section name -> list of lines
        self.wire = []  # list of four texts, in label order


def _trim(lines):
    start, end = 0, len(lines)
    while start < end and not lines[start].strip():
        start += 1
    while end > start and not lines[end - 1].strip():
        end -= 1
    return lines[start:end]


def _parse_wire(lines, name, errors):
    """Return the four item texts (None for an item that never appeared)."""
    items = []
    for raw in lines:
        line = raw.rstrip()
        if not line.strip():
            continue
        m = WIRE_ITEM_RE.match(line)
        if m:
            expected = len(items)
            if expected < len(WIRE_LABELS) and (
                int(m.group(1)) == expected + 1 and m.group(2).strip() == WIRE_LABELS[expected]
            ):
                items.append(m.group(3).strip())
            else:
                errors.append(f"{name}: unexpected line in ### Wire-compat: '{line}'")
        elif items:
            items[-1] = (items[-1] + " " + line.strip()).strip()
        else:
            errors.append(f"{name}: unexpected line in ### Wire-compat: '{line}'")
    result = []
    for n, label in enumerate(WIRE_LABELS, start=1):
        if n > len(items):
            errors.append(f"{name}: missing wire-compat item {n} ({label})")
            result.append(None)
        elif not items[n - 1]:
            errors.append(
                f"{name}: empty wire-compat item {n} ({label}): "
                'write "no change" or explain the change'
            )
            result.append(None)
        else:
            result.append(items[n - 1])
    return result


def parse_fragment(path, errors):
    m = NAME_RE.fullmatch(path.name)
    frag = Fragment(path, int(m.group(1)) if m else None)
    if not m:
        errors.append(f"{path.name}: name must be <issue>.md or <issue>-<slug>.md")
    try:
        text = path.read_text(encoding="utf-8")
    except (OSError, UnicodeDecodeError) as exc:
        errors.append(f"{path.name}: cannot read: {exc}")
        return frag

    sections = {}
    current = None
    seen_heading = False
    preamble_reported = False
    for line in text.splitlines():
        if HEADING_RE.match(line):
            seen_heading = True
            heading = line.rstrip()
            if heading not in ALLOWED_HEADINGS:
                errors.append(f"{path.name}: unknown heading '{heading}'")
                current = None
            elif heading in sections:
                errors.append(f"{path.name}: duplicate heading '{heading}'")
                current = None
            else:
                sections[heading] = []
                current = heading
        elif current is not None:
            sections[current].append(line)
        elif not seen_heading and line.strip() and not preamble_reported:
            errors.append(f"{path.name}: text before the first heading")
            preamble_reported = True

    for name in ENTRY_SECTIONS:
        lines = sections.get(f"### {name}")
        if lines is not None:
            frag.sections[name] = _trim(lines)
    if not any(
        line.startswith("- ") for lines in frag.sections.values() for line in lines
    ):
        errors.append(f"{path.name}: no entries under ### Added, ### Changed or ### Fixed")

    wire_lines = sections.get(f"### {WIRE_SECTION}")
    if wire_lines is None:
        errors.append(f"{path.name}: missing ### Wire-compat section")
    else:
        frag.wire = _parse_wire(wire_lines, path.name, errors)
    return frag


def load_fragments(frag_dir, errors):
    if not frag_dir.is_dir():
        errors.append(f"{frag_dir}: fragments directory not found")
        return []
    paths = [
        p
        for p in frag_dir.iterdir()
        if not p.name.startswith(".") and p.is_file() and p.name != "README.md"
    ]
    frags = [parse_fragment(p, errors) for p in paths]
    frags.sort(
        key=lambda f: (f.issue if f.issue is not None else sys.maxsize, f.name)
    )
    return frags


def is_no_change(text):
    return text.strip().rstrip(".").strip().lower() == "no change"


def build_section(frags, version, date):
    lines = [f"## [{version}] — {date}", ""]
    for name in ENTRY_SECTIONS:
        body = [line for f in frags for line in f.sections.get(name, [])]
        if body:
            lines.append(f"### {name}")
            lines.extend(body)
            lines.append("")
    lines.append(f"### {WIRE_SECTION}")
    for n, label in enumerate(WIRE_LABELS, start=1):
        texts = [(f.issue, f.wire[n - 1]) for f in frags]
        explained = [(i, t) for i, t in texts if not is_no_change(t)]
        if not explained:
            lines.append(f"{n}. **{label} — no change.**")
        else:
            joined = " ".join(f"#{i}: {t}" for i, t in explained)
            lines.append(f"{n}. **{label}** — {joined}")
    return "\n".join(lines)


def refuse(errors):
    for err in errors:
        print(err, file=sys.stderr)
    print("refused: nothing written", file=sys.stderr)
    return 1


def write_atomic(path, text):
    mode = path.stat().st_mode & 0o7777
    fd, tmp = tempfile.mkstemp(dir=str(path.parent), prefix=path.name + ".", suffix=".tmp")
    try:
        with os.fdopen(fd, "w", encoding="utf-8", newline="") as fh:
            fh.write(text)
        os.chmod(tmp, mode)
        os.replace(tmp, path)
    except BaseException:
        if os.path.exists(tmp):
            os.unlink(tmp)
        raise


def parse_args(argv):
    parser = argparse.ArgumentParser(
        description="Fold changelog.d/ fragments into CHANGELOG.md, or --check them."
    )
    parser.add_argument("version", nargs="?", help="release version, e.g. 0.4.0")
    parser.add_argument(
        "--date",
        default=datetime.date.today().isoformat(),
        help="release date YYYY-MM-DD (default: today)",
    )
    parser.add_argument("--check", action="store_true", help="validate only; write nothing")
    parser.add_argument("--changelog", type=Path, default=REPO / "CHANGELOG.md")
    parser.add_argument("--fragments", type=Path, default=REPO / "changelog.d")
    args = parser.parse_args(argv)

    if not DATE_RE.fullmatch(args.date):
        parser.error(f"--date must be YYYY-MM-DD, got '{args.date}'")
    try:
        datetime.date.fromisoformat(args.date)
    except ValueError:
        parser.error(f"--date is not a real date: '{args.date}'")
    if not args.check:
        if args.version is None:
            parser.error("version is required unless --check is given")
        if not VERSION_RE.fullmatch(args.version):
            parser.error(f"version must look like 1.2.3, got '{args.version}'")
    return args


def main(argv=None):
    args = parse_args(sys.argv[1:] if argv is None else argv)

    errors = []
    frags = load_fragments(args.fragments, errors)

    if args.check:
        if errors:
            return refuse(errors)
        print(f"{len(frags)} fragment(s) OK")
        return 0

    text = None
    if not errors and not frags:
        errors.append("no fragments to fold")
    if not errors:
        try:
            with open(args.changelog, encoding="utf-8", newline="") as fh:
                text = fh.read()
        except (OSError, UnicodeDecodeError) as exc:
            errors.append(f"{args.changelog}: cannot read: {exc}")
    if text is not None:
        first = RELEASE_HEADING_RE.search(text)
        if first is None:
            errors.append(f"{args.changelog.name} has no release heading")
        elif re.search(r"^## \[" + re.escape(args.version) + r"\]", text, re.M):
            errors.append(f"{args.changelog.name} already has ## [{args.version}]")
    if errors:
        return refuse(errors)

    block = build_section(frags, args.version, args.date)
    insert_at = first.start()
    new_text = text[:insert_at] + block + "\n\n---\n\n" + text[insert_at:]
    write_atomic(args.changelog, new_text)
    for frag in frags:
        frag.path.unlink()
    print(f"Folded {len(frags)} fragment(s) into {args.changelog.name} as [{args.version}]")
    return 0


if __name__ == "__main__":
    sys.exit(main())
