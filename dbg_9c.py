import json
import sys
sys.path.insert(0, "engines/n8n/tests")
import test_generated_change_review_parity as t

for name, index in (("no-change", 8), ("cannot-place", 22)):
    want, _ = t.reference_row(name)
    got, order = t.play(t.EXPORT, t.case_named(name))
    w, g = t.for_file(want)["calls"][index], t.for_file(got)["calls"][index]
    print("==", name, index, w["step"], g["step"])
    print("want body", json.dumps(w["body"])[:600])
    print("got  body", json.dumps(g["body"])[:600])
    print("want ans", json.dumps(w["answer"])[:500])
    print("got  ans", json.dumps(g["answer"])[:500])
