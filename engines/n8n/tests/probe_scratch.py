import difflib
import json
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))
import test_generated_parity as g  # noqa: E402

twp = g.twp
cases = g.run_cases()
name = sys.argv[1]
want = g.fixture_case(name)
got = cases[name]
wrows = [r for r in want["rows"] if r["step"] == "morning-check-write-report"]
grows = [r for r in got["_whole"] if r["step"] == "morning-check-write-report"]
print("fixture rows", len(wrows), "export whole rows", len(grows))
for w, e in zip(wrows, grows):
    wb, eb = w["body"], e["body"]
    print("fixture body digest:", "sha256" in wb, "len", len(twp.canon(wb)))
    print("export body keys", sorted(eb), "fixture keys", sorted(wb) if "sha256" not in wb else wb.get("scalars"))
    for k in sorted(set(wb) | set(eb)):
        a, b = twp.canon(wb.get(k)), twp.canon(eb.get(k))
        if a != b:
            print("  KEY", k, "fixture", a[:600], "| export", b[:600])
    print("answer eq", twp.canon(w.get("answer")) == twp.canon(e.get("answer")))
for fname in sorted(set(want["files"]) | set(got["files"])):
    a, b = want["files"].get(fname), got["files"].get(fname)
    if a != b and isinstance(a, list) and isinstance(b, list):
        for line in difflib.unified_diff(a, b, "fixture", "export", lineterm="", n=0):
            print("FILEDIFF", fname, line[:500])
    elif a != b:
        print("FILEDIFF", fname, "types", type(a), type(b), str(a)[:200], str(b)[:200])
