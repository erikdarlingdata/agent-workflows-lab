"""GW38 of #148: components/workflow-spec/check_workflow.py refuses every id that the n8n generator keeps for itself.

    python engines/n8n/tests/test_engine_ids.py

The generator names a node by the id of an entry, and makes nodes of its own with fixed names. An id can meet a fixed name only when
the name is one word (an id is letters, digits and _, and every other fixed name holds a space or a comma). The names are read from
the exports of workflows/morning-check.json and workflows/oncall.json: every node name that is one word and is not an id of the file,
and `decide`, which is the approval step's own id and which the checker leaves to unique-id. Two names that the generator makes in
a file that these two do not build are listed here from generate.py (`Schedule` of the trigger, `Stopped`). For each name this
builds a small file that has the name as an id, and the checker must refuse it with one reason of rule engine-id that names the n8n
engine. The plants take one name out of the checker's ENGINE_IDS, and the same checks must then fail.
"""
import importlib.util
import json
import re
import sys
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parents[3]
sys.path.insert(0, str(ROOT / "engines" / "n8n"))
import generate  # noqa: E402

CHECKER_PATH = ROOT / "components" / "workflow-spec" / "check_workflow.py"
IDENT = re.compile(r"[A-Za-z_][A-Za-z0-9_]*")
LISTED = ("Schedule", "Stopped")


def checker(without_name=None):
    """A fresh module of check_workflow.py, with one name out of ENGINE_IDS as a plant."""
    spec = importlib.util.spec_from_file_location("check_workflow_of_the_n8n_engine_id_test", CHECKER_PATH)
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    if without_name is not None:
        module.ENGINE_IDS = {k: v for k, v in module.ENGINE_IDS.items() if k != without_name}
    return module


def file_with(name):
    return {"schema": 1, "workflow": "lab-flow", "trigger": {"poll_minutes": 5},
            "ledger": {"step": "morning-check-run-ledger", "start_after": "window", "run_key": "$run_key"},
            "parts": [{"id": "window", "step": "morning-check-run-window"}, {"id": name, "tool": "list_servers"}],
            "report": [{"id": "write", "step": "morning-check-write-report"}]}


def ids_of_file(node):
    found = set()
    if isinstance(node, dict):
        if isinstance(node.get("id"), str) and any(k in node for k in ("step", "tool", "for_each", "effect")):
            found.add(node["id"])
        for value in node.values():
            found |= ids_of_file(value)
    elif isinstance(node, list):
        for value in node:
            found |= ids_of_file(value)
    return found


def generator_names():
    names = set(LISTED)
    for workflow in ("morning-check", "oncall"):
        doc = json.loads((ROOT / "workflows" / f"{workflow}.json").read_text(encoding="utf-8"))
        file_ids = ids_of_file(doc)
        names |= {n["name"] for n in generate.generate(doc)["nodes"] if IDENT.fullmatch(n["name"]) and n["name"] not in file_ids}
    names.discard("decide")
    return sorted(names)


def problems_of(check, names):
    """The names that `check` does not refuse as one id of rule engine-id that names the n8n engine."""
    steps, tools = check.load_names()
    if check.evaluate(file_with("ordinary"), steps, tools):
        return ["the control file with an ordinary id is refused"]
    bad = []
    for name in names:
        reasons = check.evaluate(file_with(name), steps, tools)
        if len(reasons) != 1 or not reasons[0].startswith("engine-id: ") or f"id {name}:" not in reasons[0] or "n8n" not in reasons[0]:
            bad.append((name, reasons))
    return bad


class N8nEngineIdTests(unittest.TestCase):
    def test_the_generator_makes_one_word_names_that_are_not_ids_of_the_file(self):
        # The control for the checks below: a discovery that found nothing would pass them all.
        self.assertEqual(generator_names(), sorted(LISTED))

    def test_the_checker_refuses_every_name_the_generator_keeps(self):
        self.assertEqual(problems_of(checker(), generator_names()), [])

    def test_a_name_that_the_checker_lacks_is_found(self):
        for name in LISTED:
            with self.subTest(name=name):
                self.assertTrue(problems_of(checker(without_name=name), generator_names()))


if __name__ == "__main__":
    unittest.main()
