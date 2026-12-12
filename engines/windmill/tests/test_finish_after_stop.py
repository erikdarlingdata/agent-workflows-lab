"""A run whose ledger refuses finish_run after a stop says which step stopped it, in the built Windmill flow (#280, part of #148).

    cd engines/windmill/tests && python test_finish_after_stop.py

The built flow of workflows/morning-check.json ends a run whose finish_run was refused on the job finish_run_stopped, which fails with
"finish_run stopped the run with status <status>" and no more. One shared cause, such as a ledger database that is down, fails the
write step and then finish_run, and that text alone named the ledger. The cases walk the built flow (the walk of test_workflow_flow.py,
with the real scripts, the expressions in Node.js) with a ledger that refuses finish_run, and read the message that fails the job:
- a night whose write step fails: the refusal and the stop of the write, with its status and outcome, in the words of a failed stop;
- a night with no stop: the text it always had, to the byte;
- a night whose only stop is a clean one (empty): the same text, since the refusal is then the only failure;
- the refusal as the ledger gives it, with no outcome (ledger_step.py stop(word, message)), after an earlier stop with none either:
  the whole text, with no ", outcome" on either part;
- an earlier stop whose status is unavailable (a write whose ledger call timed out) adds the text as an error does;
- the on-call flow, whose earlier stop is an end stop (a failed window, the report does not run): it adds the text too, since
  finish_run is sent that stop.
Each case has plants, a script or the builder with one change that the case must catch: the added text dropped, the added text for a
clean stop, only status error adding it, a builder that does not send finish_run_stopped the stop of the run, and one that sends the
stop of the report only.
"""
import json
import shutil
import subprocess
import sys
import types
import unittest
from pathlib import Path

HERE = Path(__file__).resolve().parent
sys.path.insert(0, str(HERE))
from flow_support import FLOW_DIR, JS_EVAL, ROOT, Stopped  # noqa: E402
import test_workflow_flow as flows  # noqa: E402

BUILDER_FILE = ROOT / "engines" / "windmill" / "workflow_flow.py"
STOP_RECORD = FLOW_DIR / "stop_record.py"
WRITE = "morning-check-write-report-with-ledger"  # the runner step of the entry `write`
LEDGER = "run-ledger"
REFUSED = {"status": "error", "continue": False, "output": {"continue": False, "status": "error", "outcome": "ledger_unavailable"}}
# the refusal as ledger_step.py gives it: stop(word, message) has no outcome and no output
REFUSED_BARE = {"status": "error", "continue": False, "messages": ["the ledger could not finish the run"]}
OLD_TEXT = "finish_run stopped the run with status error, outcome ledger_unavailable"
WRITE_UNAVAILABLE = {"status": "unavailable", "continue": False,
                     "output": {"continue": False, "status": "unavailable", "outcome": "ledger_timed_out"}}
WRITE_NO_OUTCOME = {"status": "error", "continue": False, "output": {"continue": False, "status": "error"}}
WINDOW_FAILED = {"status": "error", "continue": False, "output": {"continue": False, "status": "error", "outcome": "window_failed"}}
ONCALL = ROOT / "workflows" / "oncall.json"
ONCALL_INPUT = {"families": ["f1"], "max_brief_bytes": 1000}
WRITE_FAILED = {"status": "error", "continue": False, "output": {"continue": False, "status": "error", "outcome": "write_crashed"}}
WRITE_EMPTY = {"status": "empty", "continue": False, "output": {"continue": False, "status": "empty", "outcome": "nothing_to_write"}}
SCRIPT_CHANGE = 'if isinstance(earlier, dict) and earlier.get("status") not in CLEAN:'
BUILDER_CHANGE = '"raise_when_failed": static(True), "earlier": data("results.run_stop?.stop")}'
REPORT_ONLY = '"raise_when_failed": static(True), "earlier": data("results.report_runs?.stop")}'


def loaded(path, old=None, new=None):
    """A module from the file, with one change when old is given."""
    source = Path(path).read_text(encoding="utf-8")
    if old is not None:
        assert source.count(old) == 1, old
        source = source.replace(old, new)
    module = types.ModuleType(Path(path).stem + "_loaded")
    module.__file__ = str(path)
    exec(compile(source, str(path), "exec"), module.__dict__)
    return module


class Planted(flows.Smoke):
    """The walk of test_workflow_flow.py with a stop_record.py of its own in place of the file of the flow."""

    def __init__(self, node, answers, stop_record):
        super().__init__(node, answers)
        self.stop_record = stop_record

    def script(self, m, file, given):
        if file == "stop_record.py":
            return self.stop_record.main(**given)
        return super().script(m, file, given)


def failure_text(node, builder, stop_record, written, refusal=REFUSED):
    """The message that fails the job of a night whose write step answers `written` and whose ledger answers finish_run with
    `refusal`, or None when the walk did not end on it."""
    def ledger(body):
        return refusal if body["call"] == "finish_run" else {"status": "ok", "continue": True, "output": {"continue": True}}

    answers = dict(flows.ANSWERS, **{WRITE: written, LEDGER: ledger} if written else {LEDGER: ledger})
    flow = builder.build(flows.DOC)
    try:
        Planted(node, answers, stop_record).modules(flow["value"]["modules"], {}, {"window_end": None, "window_hours": None, "rerun": None, "trigger": "manual"})
    except (RuntimeError, Stopped) as problem:
        return str(problem) if "finish_run stopped" in str(problem) else None
    return None


def oncall_failure_text(node, builder, stop_record):
    """The same for workflows/oncall.json, whose window fails: an end stop, so the report does not run."""
    def ok(**output):
        return {"status": "ok", "continue": True, "output": {"continue": True, **output}}

    answers = {"investigation-request-pick": ok(request={"request_id": "r1"}), "oncall-window": WINDOW_FAILED,
               LEDGER: lambda body: REFUSED_BARE if body["call"] == "finish_run" else ok(decision="started")}
    flow = builder.build(json.loads(ONCALL.read_text(encoding="utf-8")))
    try:
        Planted(node, answers, stop_record).modules(flow["value"]["modules"], {}, ONCALL_INPUT)
    except (RuntimeError, Stopped) as problem:
        return str(problem) if "finish_run stopped" in str(problem) else None
    return None


def failed_write_problems(node, builder, stop_record):
    text = failure_text(node, builder, stop_record, WRITE_FAILED)
    want = OLD_TEXT + ". The run had stopped before that: write stopped the run with status error, outcome write_crashed"
    return [] if text == want else [f"the failure text is {text!r}, not {want!r}"]


def no_stop_problems(node, builder, stop_record):
    text = failure_text(node, builder, stop_record, None)
    return [] if text == OLD_TEXT else [f"a night with no stop gave {text!r}, not {OLD_TEXT!r}"]


def clean_stop_problems(node, builder, stop_record):
    text = failure_text(node, builder, stop_record, WRITE_EMPTY)
    return [] if text == OLD_TEXT else [f"a night with a clean stop gave {text!r}, not {OLD_TEXT!r}"]


def no_outcome_problems(node, builder, stop_record):
    text = failure_text(node, builder, stop_record, WRITE_NO_OUTCOME, REFUSED_BARE)
    want = "finish_run stopped the run with status error. The run had stopped before that: write stopped the run with status error"
    return [] if text == want else [f"the failure text is {text!r}, not {want!r}"]


def unavailable_stop_problems(node, builder, stop_record):
    text = failure_text(node, builder, stop_record, WRITE_UNAVAILABLE)
    want = OLD_TEXT + ". The run had stopped before that: write stopped the run with status unavailable, outcome ledger_timed_out"
    return [] if text == want else [f"the failure text is {text!r}, not {want!r}"]


def oncall_end_stop_problems(node, builder, stop_record):
    text = oncall_failure_text(node, builder, stop_record)
    want = ("finish_run stopped the run with status error. The run had stopped before that: window stopped the run with status error, "
            "outcome window_failed")
    return [] if text == want else [f"the failure text is {text!r}, not {want!r}"]


@unittest.skipUnless(shutil.which("node"), "Node.js runs the expressions of the flow in these tests, and it is not on PATH")
class FinishAfterStop(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.node = subprocess.Popen(["node", "-e", JS_EVAL], stdin=subprocess.PIPE, stdout=subprocess.PIPE, text=True, encoding="utf-8")
        cls.builder, cls.stop_record = loaded(BUILDER_FILE), loaded(STOP_RECORD)

    @classmethod
    def tearDownClass(cls):
        cls.node.stdin.close()
        cls.node.wait(timeout=10)
        cls.node.stdout.close()

    def test_a_refused_finish_run_after_a_failed_write_names_both(self):
        self.assertEqual(failed_write_problems(self.node, self.builder, self.stop_record), [])

    def test_a_refused_finish_run_on_a_night_with_no_stop_keeps_its_text(self):
        self.assertEqual(no_stop_problems(self.node, self.builder, self.stop_record), [])

    def test_a_refused_finish_run_after_a_clean_stop_keeps_its_text(self):
        self.assertEqual(clean_stop_problems(self.node, self.builder, self.stop_record), [])

    def test_a_refusal_with_no_outcome_reads_as_a_whole_text(self):
        self.assertEqual(no_outcome_problems(self.node, self.builder, self.stop_record), [])

    def test_an_earlier_stop_with_status_unavailable_adds_the_text(self):
        self.assertEqual(unavailable_stop_problems(self.node, self.builder, self.stop_record), [])

    def test_an_end_stop_of_the_on_call_flow_adds_the_text(self):
        self.assertEqual(oncall_end_stop_problems(self.node, self.builder, self.stop_record), [])

    def test_the_script_that_adds_the_text_for_status_error_only_is_caught(self):
        errors = loaded(STOP_RECORD, SCRIPT_CHANGE, 'if isinstance(earlier, dict) and earlier.get("status") == "error":')
        self.assertNotEqual(unavailable_stop_problems(self.node, self.builder, errors), [])

    def test_the_builder_that_sends_the_stop_of_the_report_only_is_caught(self):
        report = loaded(BUILDER_FILE, BUILDER_CHANGE, REPORT_ONLY)
        self.assertNotEqual(oncall_end_stop_problems(self.node, report, self.stop_record), [])

    def test_the_script_that_drops_the_added_text_is_caught(self):
        dropped = loaded(STOP_RECORD, SCRIPT_CHANGE, "if False:")
        self.assertNotEqual(failed_write_problems(self.node, self.builder, dropped), [])

    def test_the_script_that_adds_the_text_for_a_clean_stop_is_caught(self):
        every = loaded(STOP_RECORD, SCRIPT_CHANGE, "if isinstance(earlier, dict):")
        self.assertNotEqual(clean_stop_problems(self.node, self.builder, every), [])

    def test_the_builder_that_does_not_send_the_stop_of_the_run_is_caught(self):
        bare = loaded(BUILDER_FILE, BUILDER_CHANGE, '"raise_when_failed": static(True)}')
        self.assertNotEqual(failed_write_problems(self.node, bare, self.stop_record), [])


if __name__ == "__main__":
    unittest.main()
