"""The size check before each runner call of the generated n8n export (#212, ruling GW2 of #148).

    python engines/n8n/tests/test_body_size.py

The export of a workflow file has an If `<id>, body fits?` before each runner call. It measures the UTF-8 bytes of the text that the
HTTP Request node posts (JSON.stringify of the body), and a body over the limit is not posted: the step stops with status error and
outcome body_too_large. Three cases run the generated export offline (n8n_offline.py runs its expressions in Node.js):
- the shared parity point of workflows/tests/body-too-large.parity.json: one oversized body, no runner call for the step, and the
  stop of the run that the fixture names (the other engines read the same file);
- the boundary: a body of exactly the limit is sent, and one byte more is not (the runner refuses only `length > max_body_bytes`),
  with a text that holds 1, 2, 3 and 4 byte characters;
- a go_on step that is over the limit is not stopped, and a step after it still runs.
Each case has plants, a generate.py with one change that the case must catch: no check, and `<` for `<=` (the boundary refused).
"""
import copy
import json
import sys
import types
import unittest
from pathlib import Path

HERE = Path(__file__).resolve().parent
ROOT = HERE.parents[2]
sys.path.insert(0, str(ROOT / "engines" / "n8n"))
sys.path.insert(0, str(HERE))
import generate  # noqa: E402
import n8n_offline  # noqa: E402

GENERATE = ROOT / "engines" / "n8n" / "generate.py"
FIXTURE = json.loads((ROOT / "workflows" / "tests" / "body-too-large.parity.json").read_text(encoding="utf-8"))
BIG_STEP = "morning-check-lite-to-gate"  # the runner step of the entry `big`
CHECK = 'f"{measure} <= {self.max_body_bytes}"'
PLANTS = {"no check": (CHECK, '"true"'), "the limit itself refused": (CHECK, 'f"{measure} < {self.max_body_bytes}"')}


def planted(old, new):
    """generate.py with one change, as a module that still finds the repo through its own path."""
    source = GENERATE.read_text(encoding="utf-8")
    assert source.count(old) == 1, old
    module = types.ModuleType("generate_planted")
    module.__file__ = str(GENERATE)
    exec(compile(source.replace(old, new), str(GENERATE), "exec"), module.__dict__)
    return module


def run(module, doc, limit):
    """The calls of the runner ((step, body), in order) and the stop that finish_run got, for one offline run of the export."""
    calls = []

    def step(name, body):
        calls.append((name, copy.deepcopy(body)))
        return {"status": "ok", "continue": True, "output": {"continue": True}}

    n8n_offline.Run(module.generate(doc, max_body_bytes=limit), step, lambda tool, arguments: "{}", "42").run(start="Schedule")
    finish = [body for name, body in calls if name == "morning-check-run-ledger" and body.get("call") == "finish_run"]
    return calls, (finish[0]["stop"] if finish else "no finish_run")


def sent_bytes(body):
    """What the HTTP Request node posts is JSON.stringify(body): compact JSON, with the characters as they are."""
    return len(json.dumps(body, ensure_ascii=False, separators=(",", ":")).encode("utf-8"))


def doc_with_text(text, on_false=None):
    doc = copy.deepcopy(FIXTURE["workflow"])
    big = next(e for e in doc["parts"] if e["id"] == FIXTURE["step"])
    big["in"] = {"text": {"value": text}}
    if on_false:
        big["on_false"] = on_false
    return doc


def parity_problems(module):
    calls, stop = run(module, FIXTURE["workflow"], FIXTURE["limit"])
    problems = []
    if [name for name, _ in calls].count(BIG_STEP) != FIXTURE["expect"]["runner_calls_of_step"]:
        problems.append(f"the step {FIXTURE['step']} was called: {[name for name, _ in calls]}")
    if stop != FIXTURE["expect"]["stop"]:
        problems.append(f"the stop of the run is {stop}, not {FIXTURE['expect']['stop']}")
    return problems


def boundary_problems(module):
    text = "aé€\U0001F600" * 100 + "x"  # about 1000 bytes: more than any ledger call sends, so the limit of the case is the limit of this step
    doc = doc_with_text(text)
    calls, _ = run(module, doc, 10**9)
    size = sent_bytes(next(body for name, body in calls if name == BIG_STEP))
    problems = []
    sent, stop = run(module, doc, size)
    if BIG_STEP not in [name for name, _ in sent]:
        problems.append(f"a body of exactly the limit ({size} bytes) was not sent, the stop is {stop}")
    over, stop = run(module, doc, size - 1)
    if BIG_STEP in [name for name, _ in over]:
        problems.append(f"a body of the limit plus one ({size} bytes, limit {size - 1}) was sent")
    elif stop != FIXTURE["expect"]["stop"]:
        problems.append(f"the limit plus one stopped as {stop}")
    return problems


def too_large_problems(module):
    """The Set of each call that answers a body over the limit holds the runner's answer: status error, continue false, and the outcome
    body_too_large in its output (#212)."""
    export = module.generate(FIXTURE["workflow"])
    sets = [n for n in export["nodes"] if n["name"].endswith(", body too large")]
    problems = [] if sets else ["no call has a body too large answer"]
    want = {"status": ("={{ 'error' }}", "string"), "continue": ("={{ false }}", "boolean"),
            "output": ("={{ { outcome: \"body_too_large\" } }}", "object")}
    for node in sets:
        rows = {r["name"]: (r["value"], r["type"]) for r in node["parameters"]["assignments"]["assignments"]}
        problems += [f"{node['name']} answers {name} {rows.get(name)}, not {value}" for name, value in want.items() if rows.get(name) != value]
    return problems


class BodySize(unittest.TestCase):
    def test_the_oversized_body_of_the_parity_point_stops_the_step_and_no_call_is_made(self):
        self.assertEqual(parity_problems(generate), [])

    def test_a_body_of_exactly_the_limit_is_sent_and_one_byte_more_is_not(self):
        self.assertEqual(boundary_problems(generate), [])

    def test_a_step_that_goes_on_is_not_stopped_by_a_body_that_is_not_sent(self):
        calls, stop = run(generate, doc_with_text(FIXTURE["workflow"]["parts"][1]["in"]["text"]["value"], on_false="go_on"), FIXTURE["limit"])
        self.assertNotIn(BIG_STEP, [name for name, _ in calls])
        self.assertIsNone(stop)
        self.assertIn("morning-check-write-report-with-ledger", [name for name, _ in calls])

    def test_every_runner_call_of_the_export_has_the_check_before_it_with_the_limit_stated_once(self):
        export = generate.generate(FIXTURE["workflow"])
        nodes = {n["name"]: n for n in export["nodes"]}
        calls = [n["name"] for n in export["nodes"] if n["type"].endswith(".httpRequest")]
        self.assertTrue(calls)
        for name in calls:
            fits = nodes[name + ", body fits?"]
            self.assertIn(f"<= {generate.MAX_BODY_BYTES}", fits["parameters"]["conditions"]["conditions"][0]["leftValue"])
            self.assertIn({"node": name, "type": "main", "index": 0}, export["connections"][fits["name"]]["main"][0])
            # nothing reaches the call but its check
            into = [source for source, outputs in export["connections"].items() for out in outputs["main"] for t in out if t["node"] == name]
            self.assertEqual(into, [fits["name"]])
        # the default is the runner's own default
        self.assertEqual(generate.MAX_BODY_BYTES, 6000000)

    def test_the_answer_of_a_body_that_is_too_large_is_the_runners_refusal_with_continue_false_and_a_plant_that_says_true_is_caught(self):
        # #123 polish (PR 230 L1): no case read the `continue` of the body_too_large answer. The runner answers a body over its limit with
        # status error and continue false, and the Set of each call must answer the same. A plant with continue true gave the same stop in
        # the parity point (the stop is read from the status), so the answer itself is read here.
        self.assertEqual(too_large_problems(generate), [])
        module = planted('("continue", expression("false"), "boolean")', '("continue", expression("true"), "boolean")')
        self.assertTrue([p for p in too_large_problems(module) if "continue" in p])

    def test_plant_each_defect_is_caught_by_its_cases(self):
        for plant, (old, new) in PLANTS.items():
            module = planted(old, new)
            with self.subTest(plant=plant, case="parity point"):
                if plant == "no check":
                    self.assertTrue(parity_problems(module))
            with self.subTest(plant=plant, case="boundary"):
                self.assertTrue(boundary_problems(module))


if __name__ == "__main__":
    unittest.main()
