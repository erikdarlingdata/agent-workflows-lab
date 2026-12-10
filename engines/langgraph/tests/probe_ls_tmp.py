import json
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))
import test_list_servers_parity as p

fx = json.loads(p.FIXTURE.read_text(encoding="utf-8"))
rows = fx["list_servers"]
bad = {}
ok = 0
for r in rows:
    if r["mode"] == "lite":
        got = p.message_of_result(r["result"])
    else:
        got = p.message_of(p.DataLite(r["listed"]))
    if got == r["want"]:
        ok += 1
        continue
    src = r["result"] if r["mode"] == "lite" else r["listed"]
    bad.setdefault(r["mode"], []).append((r["name"], src, r["want"], got))
print("rows", len(rows), "same", ok, {k: len(v) for k, v in bad.items()})
# the smallest differing rows of each mode, and every differing row whose status word is a documented one
for mode, items in bad.items():
    items.sort(key=lambda x: len(json.dumps(x[1])))
    for name, src, want, got in items[:4]:
        print("DIFF", mode, name, json.dumps(src)[:260])
        print("  hand  :", ascii(want)[:260])
        print("  interp:", ascii(got)[:260])
good = [r["name"] for r in rows if r["mode"] == "data" and isinstance(r["listed"].get("status"), str)
        and r["listed"]["status"] in ("error", "unavailable", "not_collected", "precondition", "ok", "empty")]
print("data rows with a documented status:", good)
for r in rows:
    if r["name"] in good:
        got = p.message_of(p.DataLite(r["listed"]))
        print(r["name"], "same" if got == r["want"] else "DIFF", ascii(r["listed"])[:160], "|", ascii(r["want"])[:100], "|", ascii(got)[:100])
