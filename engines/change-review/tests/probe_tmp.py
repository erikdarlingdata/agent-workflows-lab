import json
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))
import flow_driver as d

for c in d.CASES:
    row = d.play(c)
    v = [x for x in row["calls"] if x["step"] == "change-verdict"]
    verdict = (v[0]["answer"]["verdict"], v[0]["answer"]["rule"]) if v else None
    print("CASE", c.name, row["outcome"], row["run_status"], [x["call"]["call"] for x in row["ledger"]], verdict, sorted(row["notes"]))
    if row["outcome"] in ("step_failed",) or not verdict and c.name in ("noted", "too-old"):
        for x in row["calls"]:
            a = x["answer"] or {}
            print("   ", x["step"], a.get("status"), a.get("outcome"), json.dumps(a.get("reasons") or a.get("messages") or a.get("message"))[:250])
    if c.name == "noted":
        for x in row["calls"]:
            a = x["answer"] or {}
            if x["step"] in ("change-samples", "change-significance", "change-verdict"):
                print("   ", x["step"], a.get("status"), json.dumps(a.get("reasons"))[:600])
