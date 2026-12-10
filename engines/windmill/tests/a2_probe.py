import json
import importlib.util
import flow_support as fs
from flow_support import ROOT, WINDMILL, module, modules_of, transforms

import test_morning_check_flow_semicolons as sc

spec = importlib.util.spec_from_file_location("wff", WINDMILL / "workflow_flow.py")
b = importlib.util.module_from_spec(spec)
spec.loader.exec_module(b)
files = {"morning-check": ROOT / "workflows" / "morning-check.json", "oncall": ROOT / "workflows" / "oncall.json",
         "effect": WINDMILL / "tests" / "effect_flow.json"}
for name, path in files.items():
    built = b.build(json.loads(path.read_text(encoding="utf-8")))
    ex = list(sc.flow_exprs(built))
    print(name, "exprs", len(ex), "problems", sc.semicolon_problems(built)[:3])
    for mid, where, expr in ex:
        print("   ", mid, where, repr(expr[:90]))
    found = {(m, e) for m, _, e in ex}
    want = {(m, e) for m, _, e in fs.expressions(built)}
    print("   want-found", len(want - found))
    print("   ids", list(modules_of(built))[:100] if name == "morning-check" else len(modules_of(built)))
if True:
    built = b.build(json.loads(files["morning-check"].read_text(encoding="utf-8")))
    w = module(built, "wait_for_approval")
    h = module(fs.FLOW, "wait_for_approval")
    print("retry", json.dumps(w.get("retry")))
    print("retry equal hand", w.get("retry") == h.get("retry"))
    e = module(built, "wait_end")
    print("wait_end stop_after_if", json.dumps(e.get("stop_after_if")), e.get("stop_after_if") == fs.LOOP_END)
    print("wait_end value", json.dumps(e["value"])[:300])
    print("log_record" in modules_of(built), "report_written" in modules_of(built))
    print([(k, [p["module"]["value"]["type"] for p in v]) for k, v in modules_of(built).items() if v[0]["module"]["value"]["type"] in ("branchone", "forloopflow", "whileloopflow")])
