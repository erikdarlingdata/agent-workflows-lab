import json
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))
import flow_driver as d
import test_change_review_flow as t


def diff(a, b, path=""):
    if type(a) != type(b):
        print("TYPE", path)
    elif isinstance(a, dict):
        for k in sorted(set(a) | set(b)):
            if k not in a or k not in b:
                print("KEY", path, k)
            else:
                diff(a[k], b[k], path + "/" + k)
    elif isinstance(a, list):
        if len(a) != len(b):
            print("LEN", path, len(a), len(b))
        for i, (x, y) in enumerate(zip(a, b)):
            diff(x, y, path + f"/{i}")
    elif a != b:
        print("VAL", path, str(a)[:100], "|", str(b)[:100])


one = d.compact(d.play(d.CASES[0]))
two = d.compact(d.play(d.CASES[0]))
diff(one, two)
print("---- scenarios")
for f in (t.scenario_too_recent_beside_a_ready_set, t.scenario_held, t.scenario_already_reviewed):
    print(f.__name__, f())
print("plant", t.scenario_too_recent_beside_a_ready_set({"begin_step_for_too_recent"}))
