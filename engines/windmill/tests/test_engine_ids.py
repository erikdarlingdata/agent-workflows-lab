"""GW38 of #148: components/workflow-spec/check_workflow.py refuses every id that the Windmill builder keeps for itself.

    python engines/windmill/tests/test_engine_ids.py

Two sources of names, neither copied from the checker: RESERVED of workflow_flow.py, and every module id of the flows built from
workflows/morning-check.json, workflows/oncall.json and workflows/change-review.json, and of a small file with an on_false end entry
(GW34), that does not come from an id of the file (an id of a module made from an id of the file is that id, or starts with it and
an underscore). change-review.json has report_before_start, so its flow adds the fixed names of the copy of report, each with
`_at_plan` (GW37). For each name this builds a small file that has the name as an id,
and the checker must refuse it with one reason of rule engine-id that names the windmill engine. A module id that the builder makes
with a fixed name and the checker's list lacks fails here, and so does a name that is added to RESERVED. The plants take one name
out of the checker's ENGINE_IDS, and one pattern, and the same checks must then fail.
"""

import importlib.util
import json
import re
import unittest

from flow_support import ROOT, load

WINDMILL = ROOT / "engines" / "windmill"
BUILDER = load(WINDMILL / "workflow_flow.py", "workflow_flow_for_the_engine_id_test")
CHECKER_PATH = ROOT / "components" / "workflow-spec" / "check_workflow.py"
IDENT = re.compile(r"[A-Za-z_][A-Za-z0-9_]*")


def checker(without_name=None, without_pattern=None):
    """A fresh module of check_workflow.py, with one name out of ENGINE_IDS, or the patterns of one engine's name out, as a plant."""
    spec = importlib.util.spec_from_file_location("check_workflow_of_the_windmill_engine_id_test", CHECKER_PATH)
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    if without_name is not None:
        module.ENGINE_IDS = {k: v for k, v in module.ENGINE_IDS.items() if k != without_name}
    if without_pattern is not None:
        module.ENGINE_ID_PATTERNS = tuple(p for p in module.ENGINE_ID_PATTERNS if p[1] != without_pattern)
    return module


def file_with(name):
    return {"schema": 1, "workflow": "lab-flow", "trigger": {"poll_minutes": 5},
            "ledger": {"step": "morning-check-run-ledger", "start_after": "window", "run_key": "$run_key"},
            "parts": [{"id": "window", "step": "morning-check-run-window"}, {"id": name, "tool": "list_servers"}],
            "report": [{"id": "write", "step": "morning-check-write-report"}]}


def ids_of_file(node):
    """Every value of an `id` key of an entry in a workflow file (entries have the key `step`, `tool`, `for_each` or `effect`)."""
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


def module_ids(node):
    """Every module id of a built flow: a dict that has an id and a summary."""
    found = set()
    if isinstance(node, dict):
        if isinstance(node.get("id"), str) and "summary" in node:
            found.add(node["id"])
        for value in node.values():
            found |= module_ids(value)
    elif isinstance(node, list):
        for value in node:
            found |= module_ids(value)
    return found


def builder_names():
    """The names the builder keeps: RESERVED, and the module ids of two built flows that no id of the file makes. `decide` is the
    approval step's own id, which the checker leaves to unique-id."""
    names = set(BUILDER.RESERVED)
    # change-review has ledger.report_before_start, so its flow holds the copy of report at the stop plan (GW37)
    workflows = ("morning-check", "oncall", "change-review")
    docs = [json.loads((ROOT / "workflows" / f"{workflow}.json").read_text(encoding="utf-8")) for workflow in workflows]
    # GW34: neither workflow has an entry with on_false end, so this small file takes the branch that makes parts_end and report_runs
    docs.append({**file_with("ordinary"), "parts": [{"id": "window", "step": "morning-check-run-window"},
                                                    {"id": "gate", "step": "collection-health-gate", "in": "window.output", "on_false": "end"}]})
    for doc in docs:
        file_ids = ids_of_file(doc)
        for mid in module_ids(BUILDER.build(doc)):
            if not any(mid == i or mid.startswith(i + "_") for i in file_ids):
                names.add(mid)
    names.discard("decide")
    return sorted(names)


def problems_of(check, names):
    """The names that `check` does not refuse as one id of rule engine-id that names the windmill engine."""
    steps, tools = check.load_names()
    if check.evaluate(file_with("ordinary"), steps, tools):
        return ["the control file with an ordinary id is refused"]
    bad = []
    for name in names:
        reasons = check.evaluate(file_with(name), steps, tools)
        if len(reasons) != 1 or not reasons[0].startswith("engine-id: ") or f"id {name}:" not in reasons[0] or "windmill" not in reasons[0]:
            bad.append((name, reasons))
    return bad


class WindmillEngineIdTests(unittest.TestCase):
    def test_the_builder_makes_names_that_are_not_ids_of_the_file(self):
        # The control for the checks below: a discovery that found nothing would pass them all.
        names = builder_names()
        for known in ("engine_run", "run_stop", "finish_run_stopped", "start_run_stopped", "parts_end", "report_runs",
                      "run_stop_at_plan", "run_failed_at_plan", "run_failed_stop_at_plan", "run_end_at_plan"):
            self.assertIn(known, names)
        self.assertTrue(any(re.fullmatch(r"arm[0-9]+_export_at_plan", n) for n in names), names)
        self.assertTrue(all(IDENT.fullmatch(n) for n in names), names)

    def test_the_checker_refuses_every_name_the_builder_keeps(self):
        self.assertEqual(problems_of(checker(), builder_names()), [])

    def test_the_checker_refuses_every_reserved_name_of_the_builder(self):
        self.assertEqual(problems_of(checker(), sorted(BUILDER.RESERVED)), [])

    def test_the_checker_refuses_the_export_of_any_numbered_arm(self):
        self.assertEqual(problems_of(checker(), ["arm1_export", "arm12_export"]), [])

    def test_a_name_of_reserved_that_the_checker_lacks_is_found(self):
        self.assertTrue(problems_of(checker(without_name="engine_run"), sorted(BUILDER.RESERVED)))

    def test_a_module_id_with_a_fixed_name_that_the_checker_lacks_is_found(self):
        self.assertTrue(problems_of(checker(without_name="finish_run_stopped"), builder_names()))

    def test_a_module_id_of_the_end_entry_branch_that_the_checker_lacks_is_found(self):
        self.assertTrue(problems_of(checker(without_name="report_runs"), builder_names()))

    def test_the_numbered_arms_without_their_pattern_are_found(self):
        self.assertTrue(problems_of(checker(without_pattern="windmill"), ["arm1_export"]))

    def test_the_checker_refuses_the_copy_names_at_any_stop(self):
        names = [f"{n}_at_{stop}" for n in ("run_stop", "run_failed", "run_failed_stop", "run_end", "arm1_export", "arm12_export")
                 for stop in ("plan", "window")]
        self.assertEqual(problems_of(checker(), names), [])

    def test_the_copy_names_without_their_pattern_are_found(self):
        copy_names = [n for n in builder_names() if n.endswith("_at_plan")]
        self.assertTrue(copy_names)
        for name in copy_names:
            with self.subTest(name=name):
                self.assertTrue(problems_of(checker(without_pattern="windmill"), [name]))


if __name__ == "__main__":
    unittest.main()
