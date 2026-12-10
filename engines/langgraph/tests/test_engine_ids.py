"""GW38 of #148: components/workflow-spec/check_workflow.py refuses every id that the LangGraph interpreter keeps for itself.

    python engines/langgraph/tests/test_engine_ids.py

The names are read from interpreter.py, not copied: ENGINE_NODES, STATE_KEYS, the START and END of the graph, and the two names that
the interpreter makes from an id of the file (BEGIN + id, BEGAN + id). For each one this builds a small file that has the name as an
id, and the checker must refuse it with one reason of rule engine-id that names the langgraph engine. A new name in interpreter.py with
no entry in the checker's ENGINE_IDS (or no pattern that covers it) fails here.

- engine-id-checker-refuses-every-name: the checker refuses a file with each name that the interpreter keeps;
- engine-id-plant-node-name: the checker without `stopped` in ENGINE_IDS must fail the first point (the flag passes when it does);
- engine-id-plant-underscore: the checker without its patterns (the one for a name that starts with _) must fail it too.
"""

import importlib.util
import sys
from pathlib import Path

HERE = Path(__file__).resolve().parent
ENGINE = HERE.parent
ROOT = ENGINE.parent.parent
sys.path.insert(0, str(ENGINE))

import interpreter  # noqa: E402

CHECKER_PATH = ROOT / "components" / "workflow-spec" / "check_workflow.py"


def checker(without_name=None, without_patterns=False):
    """A fresh module of check_workflow.py, with one name taken out of ENGINE_IDS or the patterns taken out, as a plant."""
    spec = importlib.util.spec_from_file_location("check_workflow_of_the_engine_id_test", CHECKER_PATH)
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    if without_name is not None:
        module.ENGINE_IDS = {k: v for k, v in module.ENGINE_IDS.items() if k != without_name}
    if without_patterns:
        module.ENGINE_ID_PATTERNS = ()
    return module


def file_with(name):
    return {"schema": 1, "workflow": "lab-flow", "trigger": {"poll_minutes": 5},
            "ledger": {"step": "morning-check-run-ledger", "start_after": "window", "run_key": "$run_key"},
            "parts": [{"id": "window", "step": "morning-check-run-window"}, {"id": name, "tool": "list_servers"}],
            "report": [{"id": "write", "step": "morning-check-write-report"}]}


def names_kept():
    """Every id that interpreter.py keeps for itself, from its own constants."""
    return (list(interpreter.ENGINE_NODES) + list(interpreter.STATE_KEYS) + [interpreter.START, interpreter.END]
            + [interpreter.BEGIN + "x", interpreter.BEGAN + "x"])


def problems_of(check):
    """What is wrong with the checker `check`: a name of the interpreter that it does not refuse as one id of rule engine-id."""
    steps, tools = check.load_names()
    if check.evaluate(file_with("ordinary"), steps, tools):
        return ["the control file with an ordinary id is refused"]
    bad = []
    for name in names_kept():
        reasons = check.evaluate(file_with(name), steps, tools)
        if len(reasons) != 1 or not reasons[0].startswith("engine-id: ") or f"id {name}:" not in reasons[0] or "langgraph" not in reasons[0]:
            bad.append((name, reasons))
    return bad


def checker_refuses_every_name(module):
    bad = problems_of(checker())
    return not bad, f"not refused with the engine named: {bad[:3]}"


def plant_node_name(module):
    bad = problems_of(checker(without_name="stopped"))
    return bool(bad), f"without `stopped` the problems are {bad[:2]}"


def plant_underscore(module):
    bad = problems_of(checker(without_patterns=True))
    return bool(bad), f"without the patterns the problems are {[b[0] for b in bad][:4]}"


def flag(name, ok, detail):
    print(f"FLAG {name} {'PASS' if ok else 'FAIL'}: {detail}"[:1500], flush=True)
    return ok


def main():
    ok = True
    for name, point in [("engine-id-checker-refuses-every-name", checker_refuses_every_name),
                        ("engine-id-plant-node-name", plant_node_name), ("engine-id-plant-underscore", plant_underscore)]:
        try:
            good, detail = point(None)
        except Exception as e:  # noqa: BLE001 - a point that raises fails, with the error's name
            good, detail = False, f"raised {type(e).__name__}: {e}"
        ok &= flag(name, good, detail)
    return 0 if ok else 1


if __name__ == "__main__":
    sys.exit(main())
