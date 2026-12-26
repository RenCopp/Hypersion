"""Adapt SPSA JSON output to the sole-SFNNv16 search sources.

The SPSA runner (testing/spsa.py) writes an output JSON with
`final: {KNOB: value}`. Search tunables live in two places in src/search.cpp:
  * `namespace tunables { int KNOB = VALUE; ... }` (the long-lived defaults), and
  * `bool set_tunable()` which only compares names and does not hold values.
Existing comments in search.cpp also contain `NAME: old -> new` history; this
tool only changes a real declaration line matching
`^[spaces]int [spaces]KNOB[spaces]=[spaces]-?[digits][spaces];` (outside comments), so historical comments and
test/format strings are left untouched.

Safety: dry-run by default. Nothing is written without --apply.
"""
from __future__ import annotations

import argparse
import json
import re
import sys
from pathlib import Path

HERE = Path(__file__).resolve().parent
ROOT = HERE.parent
SEARCH_CPP = ROOT / "src" / "search.cpp"


def main(argv: list[str] | None = None) -> int:
    p = argparse.ArgumentParser(description=__doc__,
                                formatter_class=argparse.RawDescriptionHelpFormatter)
    p.add_argument("json_path", type=Path)
    p.add_argument("--source", type=Path, default=SEARCH_CPP)
    p.add_argument("--apply", action="store_true",
                   help="Write changes (default: dry-run)")
    args = p.parse_args(argv)

    data = json.loads(args.json_path.read_text(encoding="utf-8-sig"))
    final = data.get("final") or {}
    if not final:
        print("ERROR: no 'final' values in JSON", file=sys.stderr)
        return 2
    text = args.source.read_text(encoding="utf-8")
    orig = text
    changed = []
    for name, new_value in final.items():
        new_value = int(new_value)
        # Find the actual namespace-tunables declaration (first real
        # declaration in the file; `int NAME = N;` with optional spaces).
        pat = re.compile(r"^(int\s+" + re.escape(name) + r"\s*=\s*)(-?\d+)(\s*;)", re.MULTILINE)
        matches = list(pat.finditer(text))
        if not matches:
            print(f"  !! {name}: no `int NAME = VALUE;` declaration in {args.source}")
            continue
        m = matches[0]
        old = int(m.group(2))
        if old == new_value:
            print(f"     {name:28s} = {old:6d}  (unchanged)")
            continue
        changed.append((name, old, new_value))
        text = text[:m.start(2)] + str(new_value) + text[m.end(2):]
        print(f"  -> {name:28s} = {old:6d} -> {new_value:6d}  (delta {new_value-old:+d})")

    print(f"\n# {len(changed)} parameter(s) would change in {args.source}")
    if not changed:
        return 0
    if not args.apply:
        print("# dry-run only; pass --apply to write")
        return 0
    backup = args.source.with_suffix(args.source.suffix + ".bak")
    backup.write_text(orig, encoding="utf-8")
    args.source.write_text(text, encoding="utf-8")
    print(f"# wrote {args.source} (backup {backup.name})")
    print("# Required follow-up: clean rebuild in isolated tree, full oracle parity,")
    print("# unit/fuzz/sanitizer/smoke gates, deterministic bench, and SPRT revalidation.")
    return 0


if __name__ == "__main__":
    sys.exit(main())
