"""Validate spike outputs against schema.json (stdlib only; a hand check of exactly the schema's features)."""

import json
import sys
from collections import Counter
from pathlib import Path

KEYS = ["name", "age", "tier", "tags", "active", "note"]


def problems(text: str) -> list[str]:
    try:
        obj = json.loads(text)
    except json.JSONDecodeError as exc:
        return [f"not JSON: {exc}"]
    out = []
    if not isinstance(obj, dict):
        return ["not an object"]
    if list(obj) != KEYS:
        out.append(f"keys {list(obj)}")
    name, age, tier = obj.get("name"), obj.get("age"), obj.get("tier")
    tags, active, note = obj.get("tags"), obj.get("active"), obj.get("note")
    if not (isinstance(name, str) and len(name) <= 24):
        out.append("name")
    if not (isinstance(age, int) and not isinstance(age, bool)):
        out.append("age")
    if tier not in ("free", "pro", "team"):
        out.append("tier")
    if not (isinstance(tags, list) and len(tags) <= 3 and all(isinstance(t, str) and len(t) <= 16 for t in tags)):
        out.append("tags")
    if not isinstance(active, bool):
        out.append("active")
    if not (note is None or (isinstance(note, str) and len(note) <= 40)):
        out.append("note")
    return out


def main() -> int:
    rows = [json.loads(line) for line in Path(sys.argv[1]).read_text().splitlines()]
    stats: Counter[tuple[str, str, str]] = Counter()
    failed = 0
    for r in rows:
        p = problems(r["text"])
        verdict = "valid" if not p else "invalid"
        stats[(r["phase"], r["mode"], verdict)] += 1
        constrained = r["mode"] != "free"
        if constrained and (p or r["finish"] != "eog"):
            failed += 1
            print(f"FAIL {r['phase']} {r['mode']} seed={r['seed']} finish={r['finish']} {p}: {r['text']!r}")
    for (phase, mode, verdict), n in sorted(stats.items()):
        print(f"{phase:14} {mode:10} {verdict:8} {n}")
    con = [r for r in rows if r["mode"] != "free"]
    print(f"constrained outputs: {len(con)}, failed: {failed}")
    print("RESULT:", "PASS" if failed == 0 else "FAIL")
    return 0 if failed == 0 else 1


if __name__ == "__main__":
    sys.exit(main())
