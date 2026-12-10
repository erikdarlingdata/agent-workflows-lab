import json
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))
import test_generated_parity as g  # noqa: E402

twp = g.twp
cases = g.run_cases()
for name in sys.argv[1:] or sorted(cases):
    problems = g.case_problems(g.fixture_case(name), cases[name])
    print("CASE", name, len(problems))
    for p in problems[:6]:
        print("   ", p[:700])
if "stop-log" in cases and "--rows" in sys.argv:
    pass
want = g.fixture_case("stop-log")["rows"]
got = cases["stop-log"]["rows"]
for label, rows in (("FIXTURE", want), ("EXPORT", got)):
    for r in rows:
        if twp.server_of(r) == "lab-a" and "gate" in r["step"]:
            print(label, r["step"], json.dumps(r.get("body"), sort_keys=True)[:1500])
            print(label, "ANSWER", json.dumps(r.get("answer"), sort_keys=True)[:1500])
