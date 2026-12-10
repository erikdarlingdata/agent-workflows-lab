"""A run whose ledger refuses finish_run after a stop says which step stopped it, in the generated n8n export (#280, part of #148).

    python engines/n8n/tests/test_finish_after_stop.py

The generated export of workflows/morning-check.json ends a run whose finish_run was refused on the Stop and Error `Finish run, failed`,
with "The run stopped at Finish run: <status> <outcome>". One shared cause, such as a ledger database that is down, fails the write
step and then finish_run, and that text alone named the ledger. The cases run the export offline (n8n_offline.py evaluates its
expressions in Node.js), read the error message of that node and require:
- a night whose write step fails and whose ledger refuses finish_run: the refusal and the stop of the write, with its status;
- the refusal as the ledger gives it, with no outcome (ledger_step.py stop(word, message)): no space before the period and none at the
  end, compared as a whole text, with an earlier stop that has no outcome either, and with no earlier stop;
- an earlier stop whose status is unavailable (a write whose ledger call timed out) adds the text as an error does;
- the on-call export, whose earlier stop is an end stop (a failed window, the report does not run): it adds the text too, since
  finish_run is sent that stop;
- a night with no stop and a refused finish_run: the text it always had, to the byte;
- a night whose only stop is a clean one (empty) and a refused finish_run: the same text, since the refusal is then the only failure.
Each case has a plant, a generate.py with one change that the case must catch: the added text dropped, the added text for a clean stop,
only status error adding it, the earlier stop read from the report's stop only, and the trailing space of a stop with no outcome kept.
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
ONCALL = json.loads((ROOT / "workflows" / "oncall.json").read_bytes().decode("utf-8"))
LEDGER = "run-ledger"
FAILED = "Finish run, failed"
REFUSED = {"status": "error", "continue": False, "output": {"continue": False, "status": "error", "outcome": "ledger_unavailable"}}
# the refusal as ledger_step.py gives it: stop(word, message) has no outcome and no output
REFUSED_BARE = {"status": "error", "continue": False, "messages": ["the ledger could not finish the run"]}
GO = {"output": {"continue": True}, "continue": True}
OLD_TEXT = "The run stopped at Finish run: error ledger_unavailable"
BARE_TEXT = "The run stopped at Finish run: error"
# the plants: each one change of generate.py that its case must catch
PLANTS = {
    "the added text dropped": ('if earlier is not None and earlier != "null":', "if False:", "write fails and ledger refuses finish_run"),
    "the added text for a clean stop": ("s != null && !['ok', 'empty'].includes(s.status)", "s != null",
                                        "clean stop and ledger refuses finish_run"),
    "only status error adds the text": ("s != null && !['ok', 'empty'].includes(s.status)", "s != null && s.status === 'error'",
                                        "unavailable stop and ledger refuses finish_run"),
    "the earlier stop is the report's stop only": ('self.end_run(self.stop_record("Finish run"), [(ok, 1)], stop)',
                                                   'self.end_run(self.stop_record("Finish run"), [(ok, 1)], '
                                                   'self.stops_of([self.report_stopped] if self.report_stopped else []))',
                                                   "on-call end stop and ledger refuses finish_run"),
    "the stop with no outcome keeps its trailing space": ("($json.stop.outcome ?? '')).trimEnd()", "($json.stop.outcome ?? ''))",
                                                         "no outcome and ledger refuses finish_run"),
    "the earlier stop with no outcome keeps its trailing space": ("(s.outcome ?? '')).trimEnd() : '')", "(s.outcome ?? '')) : '')",
                                                                  "no outcome and ledger refuses finish_run"),
}


def planted(old, new):
    """generate.py with one change, as a module that still finds the repo through its own path."""
    source = GENERATE.read_text(encoding="utf-8")
    assert source.count(old) == 1, old
    module = types.ModuleType("generate_planted")
    module.__file__ = str(GENERATE)
    exec(compile(source.replace(old, new), str(GENERATE), "exec"), module.__dict__)
    return module


def step_of(entry_id, doc=DOC):
    return next(e for e in doc["parts"] + doc["report"] if e["id"] == entry_id)["step"]


def stop_answer(status, outcome):
    return {"status": status, "output": {"continue": False, "status": status, "outcome": outcome}, "continue": False}


def failure_text(module, written, refusal=REFUSED, doc=DOC, entry="write", start="Schedule", item=None, more=None):
    """The error message of `Finish run, failed` for a night whose step `entry` answers `written` (None: it goes on) and whose ledger
    answers finish_run with `refusal`. None when the run did not end on that node."""
    answers = {step_of(entry, doc): written or GO, **(more or {})}

    def step(name, body):
        if name == LEDGER and body.get("call") == "finish_run":
            return copy.deepcopy(refusal)
        return copy.deepcopy(answers.get(name, GO))

    export = module.generate(doc)
    run = n8n_offline.Run(export, step, lambda tool, arguments: "{}", "42")
    run.run(start=start, **({"item": item} if item else {}))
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
    want = OLD_TEXT + ". The run had stopped before that at write: error write_crashed"
    return [] if text == want else [f"the failure text is {text!r}, not {want!r}"]


def no_stop_problems(module):
    text = failure_text(module, None)
    return [] if text == OLD_TEXT else [f"a night with no stop gave {text!r}, not {OLD_TEXT!r}"]


def clean_stop_problems(module):
    text = failure_text(module, stop_answer("empty", "nothing_to_write"))
    return [] if text == OLD_TEXT else [f"a night with a clean stop gave {text!r}, not {OLD_TEXT!r}"]


def no_outcome_problems(module):
    """The refusal with no outcome, as a whole text: after an earlier stop that has no outcome either, and with no earlier stop."""
    problems = []
    for written, want in ((stop_answer("error", None), BARE_TEXT + ". The run had stopped before that at write: error"),
                          (None, BARE_TEXT)):
        text = failure_text(module, written, REFUSED_BARE)
        if text != want:
            problems.append(f"the failure text is {text!r}, not {want!r}")
    return problems


def unavailable_stop_problems(module):
    text = failure_text(module, stop_answer("unavailable", "ledger_timed_out"))
    want = OLD_TEXT + ". The run had stopped before that at write: unavailable ledger_timed_out"
    return [] if text == want else [f"the failure text is {text!r}, not {want!r}"]


def oncall_end_stop_problems(module):
    """The on-call export: a failed window is an end stop, the stop that finish_run is sent, and the report does not run."""
    ok = {"status": "ok", "continue": True}
    more = {"investigation-request-pick": {**ok, "output": {"continue": True, "request": {"request_id": "r1"}}},
            "oncall-claim": {**ok, "output": {"continue": True, "claim": {}}}}
    text = failure_text(module, stop_answer("error", "window_failed"), REFUSED_BARE, ONCALL, "window", "Run by webhook",
                        {"body": {"families": ["f1"], "max_brief_bytes": 1000}}, more)
    want = BARE_TEXT + ". The run had stopped before that at window: error window_failed"
    return [] if text == want else [f"the failure text is {text!r}, not {want!r}"]


CASES = {"write fails and ledger refuses finish_run": failed_write_problems, "no stop and ledger refuses finish_run": no_stop_problems,
         "clean stop and ledger refuses finish_run": clean_stop_problems, "no outcome and ledger refuses finish_run": no_outcome_problems,
         "unavailable stop and ledger refuses finish_run": unavailable_stop_problems,
         "on-call end stop and ledger refuses finish_run": oncall_end_stop_problems}


class FinishAfterStop(unittest.TestCase):
    def test_a_refused_finish_run_after_a_failed_write_names_both(self):
        self.assertEqual(failed_write_problems(generate), [])

    def test_a_refused_finish_run_on_a_night_with_no_stop_keeps_its_text(self):
        self.assertEqual(no_stop_problems(generate), [])

    def test_a_refused_finish_run_after_a_clean_stop_keeps_its_text(self):
        self.assertEqual(clean_stop_problems(generate), [])

    def test_a_refusal_with_no_outcome_has_no_stray_spaces(self):
        self.assertEqual(no_outcome_problems(generate), [])

    def test_an_earlier_stop_with_status_unavailable_adds_the_text(self):
        self.assertEqual(unavailable_stop_problems(generate), [])

    def test_an_end_stop_of_the_on_call_export_adds_the_text(self):
        self.assertEqual(oncall_end_stop_problems(generate), [])

    def test_each_plant_is_caught_by_its_case(self):
        for name, (old, new, case) in PLANTS.items():
            with self.subTest(plant=name):
                self.assertNotEqual(CASES[case](planted(old, new)), [], f"the case '{case}' did not catch the plant '{name}'")


if __name__ == "__main__":
    unittest.main()
