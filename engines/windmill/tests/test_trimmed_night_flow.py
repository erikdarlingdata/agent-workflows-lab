"""The trimmed loops of workflows/morning-check.json on a recorded night, through the Windmill flow (#276):

    cd engines/windmill/tests && python test_trimmed_night_flow.py

A copy of the workflow file in which history and write get `servers` as {"path": "servers", "keep": ["srv", "gate"]} and variants_input,
approvals, history and write get `investigations` as {"path": "investigations", "drop": [...]} (engines/langgraph/tests/
test_trimmed_night.py makes the copy) runs lab-night-1 twice on the harness of test_workflow_rows.py (the real steps, the step
runner, the replay server of the night): once through interpreter.py, and once through the flow that engines/windmill/workflow_flow.py
builds from the copy, its expressions in Node.js. The body of each of the four steps that the Windmill run sent to the step runner
must equal the body that the interpreter sent for the same step, in the JSON text of the whole body (the rows are the harness's own,
with its volatile values written as one word on both sides, and a number of a zero fraction read as a whole number: the flow's
JavaScript has one number type, as test_workflow_rows.py says of its own rows). The bodies must also hold the trim (no tool_data in any record, only
srv and gate in the records of `servers` in history and write), so that two untrimmed runs would not pass. The cases are skipped
without node. They are not skipped without LangGraph: a Python that cannot import it fails the class in setUpClass with the stderr of
the interpreter run (failed_runs), before Node starts. (test_workflow_flow.py is the file that skips a case without LangGraph.)
"""

import json
import shutil
import subprocess
import tempfile
import unittest
from pathlib import Path

from flow_support import JS_EVAL
import test_workflow_rows as R  # noqa: E402  (puts engines/langgraph/tests on sys.path)
import test_trimmed_night as T  # noqa: E402  (the one in engines/langgraph/tests)

P = R.P
NIGHT = "lab-night-1"


def four_bodies(case):
    """step name -> the whole bodies of its calls, in call order, from the rows before they are shrunk."""
    return {name: [r["body"] for r in case["_whole"] if r["kind"] == "step" and r["step"] == name] for name in T.FOUR}


def to_gate_bodies(case):
    """The whole bodies of the lite-to-gate calls, in call order (one for each server of the night)."""
    return [r["body"] for r in case["_whole"] if r["kind"] == "step" and r["step"] == T.TO_GATE]


def by_value(value):
    """The value with each number of a zero fraction as a whole number: the JavaScript of the flow has one number type, so the
    cost_usd of 0.0 that a step answered is 0 in the flow's body (test_workflow_rows.py reads numbers by value for this)."""
    if isinstance(value, float) and value.is_integer():
        return int(value)
    if isinstance(value, dict):
        return {k: by_value(v) for k, v in value.items()}
    if isinstance(value, list):
        return [by_value(v) for v in value]
    return value


def size(body):
    return len(json.dumps(body, ensure_ascii=False, separators=(",", ":")).encode("utf-8", "backslashreplace"))  # as runner_step.py posts (E3)


def failed_runs(case):
    """The interpreter runs of `case` that did not exit 0, as text with the last 40 lines of each one's stderr, or "" when all did.
    A Python with no langgraph stops interpreter.py at its import, and without this check the test reports the empty run as a
    flow mismatch (#320)."""
    return "\n".join(f"interpreter run {run['process']!r} exited {run['exit']}, stderr:\n{err}"
                     for run, (_, err) in zip(case["runs"], case["_stderr"]) if run["exit"] != 0)


class InterpreterExitCases(unittest.TestCase):
    def test_a_failed_run_is_named_with_its_stderr(self):
        crashed = {"runs": [{"process": "run", "exit": 1}, {"process": "resume-signed", "exit": 0}],
                   "_stderr": [("run", "Traceback (most recent call last):\nModuleNotFoundError: No module named 'langgraph'"),
                               ("resume-signed", "")]}
        said = failed_runs(crashed)
        self.assertIn("'run' exited 1", said)
        self.assertIn("No module named 'langgraph'", said)
        self.assertNotIn("resume-signed", said)

    def test_runs_that_exited_0_are_not_named(self):
        self.assertEqual(failed_runs({"runs": [{"process": "run", "exit": 0}], "_stderr": [("run", "a warning")]}), "")

    # Review of PR 324 (#123): the exit code decides, not the stderr text. A text-only check ("Traceback" in the stderr) passed both
    # cases above.
    def test_a_run_that_exited_non_zero_is_named_with_no_traceback_text_in_its_stderr(self):
        said = failed_runs({"runs": [{"process": "run", "exit": 3}], "_stderr": [("run", "killed")]})
        self.assertIn("'run' exited 3", said)
        self.assertEqual(failed_runs({"runs": [{"process": "run", "exit": -9}], "_stderr": [("run", "")]}).count("exited -9"), 1)

    def test_a_run_that_exited_0_is_not_named_when_its_stderr_holds_a_traceback_it_handled(self):
        handled = "Traceback (most recent call last):\nValueError: logged and handled"
        self.assertEqual(failed_runs({"runs": [{"process": "run", "exit": 0}], "_stderr": [("run", handled)]}), "")

    def test_the_class_names_the_failed_run_before_it_starts_node(self):
        # Review of PR 324 (#123): with the check after the Node start, setUpClass still named langgraph and passed every case, and a
        # failed class then left no Node behind only by luck of the order. Node is a recorder here, so no process starts.
        crashed = {"runs": [{"process": "run", "exit": 1}],
                   "_stderr": [("run", "Traceback (most recent call last):\nModuleNotFoundError: No module named 'langgraph'")]}
        started = []
        real_popen, real_run_case = subprocess.Popen, P.run_case
        subprocess.Popen = lambda *args, **kwargs: started.append(args) or object()
        P.run_case = lambda *args, **kwargs: crashed
        try:
            with self.assertRaises(AssertionError) as caught:
                TrimmedNightCases.setUpClass()
        finally:
            subprocess.Popen, P.run_case = real_popen, real_run_case
        self.assertIn("No module named 'langgraph'", str(caught.exception))
        self.assertEqual(started, [], "Node was started before the interpreter runs were checked")


@unittest.skipUnless(shutil.which("node"), "Node.js runs the expressions of the flow in these tests, and it is not on PATH")
class TrimmedNightCases(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.scratch = tempfile.TemporaryDirectory(prefix="wm-trim-night-")
        copy = T.trimmed_copy(Path(cls.scratch.name) / "morning-check-trimmed.json")
        doc = json.loads(copy.read_text(encoding="utf-8"))
        saved = P.WORKFLOW_FILE
        P.WORKFLOW_FILE = copy  # graph_args runs interpreter.py on this file
        try:
            cls.interpreter = P.run_case(NIGHT, None, "signed")
        finally:
            P.WORKFLOW_FILE = saved
        failed = failed_runs(cls.interpreter)
        if failed:
            cls.scratch.cleanup()
            raise AssertionError(failed)
        cls.node = subprocess.Popen(["node", "-e", JS_EVAL], stdin=subprocess.PIPE, stdout=subprocess.PIPE, text=True, encoding="utf-8")
        cls.windmill = R.case_of(NIGHT, cls.node, flow=R.BUILDER.build(doc))
        cls.wm_bodies, cls.int_bodies = four_bodies(cls.windmill), four_bodies(cls.interpreter)

    @classmethod
    def tearDownClass(cls):
        cls.node.stdin.close()
        cls.node.wait(timeout=10)
        cls.node.stdout.close()
        cls.scratch.cleanup()

    def test_the_night_ran_through_the_flow_and_each_of_the_four_steps_ran_once(self):
        self.assertEqual(R.ran_problems(self.windmill), [])
        for name in T.FOUR:
            # the step names of both runs are in the message: a run that stopped early (a step the runner timed out, a runner that
            # did not answer) shows which step was the last, where the counts alone do not
            ran = {side: [r["step"] for r in case["_whole"] if r["kind"] == "step"][-3:] for side, case in
                   (("windmill", self.windmill), ("interpreter", self.interpreter))}
            self.assertEqual((len(self.wm_bodies[name]), len(self.int_bodies[name])), (1, 1), f"{name}: the last steps of each run were {ran}")

    def test_each_of_the_four_bodies_of_the_flow_is_the_body_of_the_interpreter(self):
        for name in T.FOUR:
            wm, interp = json.dumps(by_value(self.wm_bodies[name][0])), json.dumps(by_value(self.int_bodies[name][0]))
            at = next((i for i, (a, b) in enumerate(zip(wm, interp)) if a != b), min(len(wm), len(interp)))
            self.assertEqual(wm, interp, f"{name}: bodies of {size(self.wm_bodies[name][0])} and {size(self.int_bodies[name][0])} bytes "
                                         f"differ at {at}: {wm[max(0, at - 60):at + 60]!r} and {interp[max(0, at - 60):at + 60]!r}")

    def test_each_to_gate_body_of_the_flow_is_the_body_of_the_interpreter_and_holds_only_its_own_records(self):
        wm, interp = to_gate_bodies(self.windmill), to_gate_bodies(self.interpreter)
        self.assertEqual(len(wm), T.NIGHT_SERVERS)
        self.assertEqual(json.dumps(by_value(wm)), json.dumps(by_value(interp)))
        for body in wm:
            self.assertEqual(len(body["logs"]), T.NIGHT_COLLECTORS, body["server"])
            self.assertEqual({record["row"]["server"] for record in body["logs"]}, {body["server"]})

    def test_the_bodies_are_trimmed(self):
        body = {name: self.wm_bodies[name][0] for name in T.FOUR}
        for name in T.FOUR:
            records = body[name].get("investigations")
            self.assertTrue(isinstance(records, list) and records, name)
            self.assertEqual(T.paths_with(records, T.DROPPED), [], name)
        for name in (T.HISTORY, T.WRITE):
            self.assertTrue(T.records_ok(body[name], "servers", {"srv", "gate"}), name)


if __name__ == "__main__":
    unittest.main()
