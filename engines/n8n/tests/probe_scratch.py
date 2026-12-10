import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))
import test_generated_parity as g  # noqa: E402

twp = g.twp
cases = g.run_cases()
for name in sorted(cases):
    problems = g.case_problems(g.fixture_case(name), cases[name])
    print("CASE", name, len(problems))
    for p in problems[:4]:
        print("   ", p[:1500])
if len(sys.argv) > 1:
    want = {r["step"]: r for r in g.fixture_case("stop-log")["rows"] if twp.server_of(r) == "lab-a"}
    f = want["morning-check-lite-to-gate"]
    e = [r for r in g.aligned(g.fixture_case("stop-log")["rows"], cases["stop-log"]) if r["step"] == f["step"] and twp.server_of(r) == "lab-a"][0]
    print("F KEYS", sorted(f["body"]))
    print("E KEYS", sorted(e["whole"]))
    for k in sorted(set(f["body"]) | set(e["whole"])):
        if twp.canon(f["body"].get(k)) != twp.canon(e["whole"].get(k)):
            print("DIFF", k, "F", twp.canon(f["body"].get(k))[:500], "E", twp.canon(e["whole"].get(k))[:500])
