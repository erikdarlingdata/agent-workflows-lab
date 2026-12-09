import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))
import flow_driver as d  # noqa: E402

doc = d.generate()
for name, row in doc["cases"].items():
    steps = []
    for c in row["calls"]:
        a = c["answer"]
        steps.append(c["step"].replace("investigation-", "i-").replace("morning-check-", "mc-") + "/" + (str(a.get("status")) if isinstance(a, dict) else "None"))
    led = [(x["call"]["call"], x["answer"].get("decision") or x["call"].get("run_status") or x["answer"].get("message")) for x in row["ledger"]]
    print(name, row["outcome"], row["run_status"], steps, led, (row["submit_file"] or {}).get("verdict"), row["report_md"] is not None)
print("size", len(d.dump(doc)))
