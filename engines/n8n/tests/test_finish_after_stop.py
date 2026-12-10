"""A run whose ledger refuses finish_run after a stop says which step stopped it, in the generated n8n export (#280, part of #148).

    python engines/n8n/tests/test_finish_after_stop.py

The generated export of workflows/morning-check.json ends a run whose finish_run was refused on the Stop and Error `Finish run, failed`,
with "The run stopped at Finish run: <status> <outcome>". One shared cause, such as a ledger database that is down, fails the write
step and then finish_run, and that text alone named the ledger. The cases run the export offline (n8n_offline.py evaluates its
expressions in Node.js), read the error message of that node and require:
- a night whose write step fails and whose ledger refuses finish_run: the refusal and the stop of the write, with its status;
- a night with no stop and a refused finish_run: the text it always had, to the byte;
- a night whose only stop is a clean one (empty) and a refused finish_run: the same text, since the refusal is then the only failure.
Each case has a plant, a generate.py with one change that the case must catch: the added text dropped, and the added text for a clean stop.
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
DOC = json.loads((ROOT / "workflows" / "morning-check.json").read_bytes().decode("utf-8"))
LEDGER = "morning-check-run-ledger"
FAILED = "Finish run, failed"
REFUSED = {"status": "error", "continue": False, "output": {"continue": False, "status": "error", "outcome": "ledger_unavailable"}}
GO = {"output": {"continue": True}, "continue": True}
OLD_TEXT = "The run stopped at Finish run: error ledger_unavailable"
# the plants: each one change of generate.py that its case must catch
PLANTS = {
    "the added text dropped": ('if earlier is not None and earlier != "null":', "if False:", "write fails and ledger refuses finish_run"),
    "the added text for a clean stop": ("s != null && !['ok', 'empty'].includes(s.status)", "s != null",
                                        "clean stop and ledger refuses finish_run"),
}


def planted(old, new):
    """generate.py with one change, as a module that still finds the repo through its own path."""
    source = GENERATE.read_text(encoding="utf-8")
    assert source.count(old) == 1, old
    module = types.ModuleType("generate_planted")
    module.__file__ = str(GENERATE)
    exec(compile(source.replace(old, new), str(GENERATE), "exec"), module.__dict__)
    return module


def step_of(entry_id):
    return next(e for e in DOC["parts"] + DOC["report"] if e["id"] == entry_id)["step"]


def stop_answer(status, outcome):
    return {"status": status, "output": {"continue": False, "status": status, "outcome": outcome}, "continue": False}


def failure_text(module, written):
    """The error message of `Finish run, failed` for a night whose write step answers `written` (None: it goes on) and whose ledger
    refuses finish_run. None when the run did not end on that node."""
    answers = {step_of("write"): written or GO}

    def step(name, body):
        if name == LEDGER and body.get("call") == "finish_run":
            return copy.deepcopy(REFUSED)
        return copy.deepcopy(answers.get(name, GO))

    export = module.generate(DOC)
    run = n8n_offline.Run(export, step, lambda tool, arguments: "{}", "42")
    run.run(start="Schedule")
    if not run.seen[FAILED]["executed"]:
        return None
    node = next(n for n in export["nodes"] if n["name"] == FAILED)
    evaluator = n8n_offline.Evaluator()
    try:
        return evaluator.value(node["parameters"]["errorMessage"], run.seen[FAILED]["items"][0], run.seen, "Finish run, clean stop?", "42")
    finally:
        evaluator.close()


def failed_write_problems(module):
    text = failure_text(module, stop_answer("error", "write_crashed"))
    want = ["The run stopped at Finish run: error ledger_unavailable", "write: error write_crashed"]
    return [f"the failure text {text!r} lacks {part!r}" for part in want if text is None or part not in text]


def no_stop_problems(module):
    text = failure_text(module, None)
    return [] if text == OLD_TEXT else [f"a night with no stop gave {text!r}, not {OLD_TEXT!r}"]


def clean_stop_problems(module):
    text = failure_text(module, stop_answer("empty", "nothing_to_write"))
    return [] if text == OLD_TEXT else [f"a night with a clean stop gave {text!r}, not {OLD_TEXT!r}"]


CASES = {"write fails and ledger refuses finish_run": failed_write_problems, "no stop and ledger refuses finish_run": no_stop_problems,
         "clean stop and ledger refuses finish_run": clean_stop_problems}


class FinishAfterStop(unittest.TestCase):
    def test_a_refused_finish_run_after_a_failed_write_names_both(self):
        self.assertEqual(failed_write_problems(generate), [])

    def test_a_refused_finish_run_on_a_night_with_no_stop_keeps_its_text(self):
        self.assertEqual(no_stop_problems(generate), [])

    def test_a_refused_finish_run_after_a_clean_stop_keeps_its_text(self):
        self.assertEqual(clean_stop_problems(generate), [])

    def test_each_plant_is_caught_by_its_case(self):
        for name, (old, new, case) in PLANTS.items():
            with self.subTest(plant=name):
                self.assertNotEqual(CASES[case](planted(old, new)), [], f"the case '{case}' did not catch the plant '{name}'")


if __name__ == "__main__":
    unittest.main()
