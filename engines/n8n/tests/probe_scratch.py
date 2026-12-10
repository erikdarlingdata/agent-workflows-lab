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
print("steps fixture", [r["step"][-22:] for r in want["rows"] if twp.server_of(r) == "run"])
print("steps export ", [r["step"][-22:] for r in got["_whole"] if twp.server_of(r) == "run"])
for step in sys.argv[2:]:
    wrows = [r for r in want["rows"] if r["step"] == step]
    grows = [r for r in got["_whole"] if r["step"] == step]
    print("STEP", step, "fixture rows", len(wrows), "export whole rows", len(grows))
    for label, rows in (("F", wrows), ("E", grows)):
        for r in rows:
            print(label, "BODY", twp.canon(r.get("body"))[:1200])
            print(label, "ANSWER", r["status"], r["continue"], twp.canon(r.get("answer"))[:1200])
for fname in sorted(set(want["files"]) | set(got["files"])):
    a, b = want["files"].get(fname), got["files"].get(fname)
    if a != b and isinstance(a, list) and isinstance(b, list):
        for line in difflib.unified_diff(a, b, "fixture", "export", lineterm="", n=0):
            print("FILEDIFF", fname, line[:400])
    elif a != b:
        print("FILEDIFF", fname, "types", type(a), type(b), str(a)[:200], str(b)[:200])
