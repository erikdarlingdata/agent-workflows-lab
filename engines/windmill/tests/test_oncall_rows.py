"""The Windmill flow built from workflows/oncall.json, run against the on-call rows (part 8b, step 2 of #148).

    cd engines/windmill/tests && python test_oncall_rows.py

engines/windmill/workflow_flow.py builds the flow, and this file runs it here: the expressions and the branches in Node.js and the
scripts of engines/windmill/scripts in Python (flow_support.Walk), with the REAL steps (each runner step goes through
step_runner.run_step, as the reference driver's does) and the real lite_call.py against the replay of the recorded night
lab-incident-1. The run-ledger step goes to the reference driver's LedgerStub, so the ledger calls are recorded under `ledger` and never
under `calls`. Windmill is not started.

The rows are those of engines/oncall/tests/parity.json and the driver-against-flow cases of the LangGraph test of the same file
(engines/langgraph/tests/test_oncall_parity.py: it needs the LangGraph packages, so its rules are written here, not imported): each case
runs the same night through the driver's own run and through the built flow, and the two whole rows are compared: the calls with step,
body, answer and continue in order, the file the submit wrote, the local .md and .json, the ledger calls and answers, the outcome, the run
status and the run key. Two test rules of GW35 stand as in that test: a body key that is null is read as equal to an absent key (a path to
a step that was skipped leaves its key out, and each step reads an absent key as null), and the driver's free-text `message` is not
compared. Numbers are read by value (1 is 1.0: the JavaScript of the flow has one number type), a bool is not a number. The one allowed
difference of the run key is its engine prefix, `windmill:` here and `step-runner:` in the fixture. An effect's own stop is recorded with
the effect entry's id as `step`, which the rows hold as the ledger step (STEP_OF). Each run also gets the order check of the ledger calls
against the steps: start_run after the claim, begin_step after the local report and before the submit, finish_step after it, finish_run
last. driver-already-succeeded runs through it too (GW35): the run ends with the outcome already_succeeded, no later step and no finish_run.

Not run here: the runner's 504 of oncall-submit (graph-submit-504 of the LangGraph test), on which the reference driver raises.
Standard library only, and the cases are skipped without node.
"""

import copy
import json
import re
import shutil
import subprocess
import sys
import tempfile
import traceback
import unittest
import uuid
from pathlib import Path

from flow_support import FLOW_DIR, JS_EVAL, ROOT, Stopped, Walk, decoded, inline_file, load, transforms

sys.path.insert(0, str(ROOT / "engines" / "oncall" / "tests"))
import flow_driver as d  # noqa: E402

BUILDER = load(ROOT / "engines" / "windmill" / "workflow_flow.py", "workflow_flow_for_oncall")
WORKFLOW_FILE = ROOT / "workflows" / "oncall.json"
DOC = json.loads(WORKFLOW_FILE.read_text(encoding="utf-8"))
FLOW = BUILDER.build(DOC)
FIXTURE = json.loads(d.PARITY.read_text(encoding="utf-8"))
SECOND_RUN = "second-run-no-open-request"
REQUEST_ID = json.loads((d.NIGHT_DIR / "investigation.json").read_text(encoding="utf-8"))["request_id"]
# The engine prefixes of the run key, as literals.
REFERENCE_ENGINE, FLOW_ENGINE = "step-runner", "windmill"
# Each entry id of workflows/oncall.json -> the runner step name that the rows hold (the stop record names the entry, the rows the
# step), as STEP_OF does in the LangGraph test. The effect's id stands for the ledger step.
STEP_OF = {"pick": "investigation-request-pick", "claim": "oncall-claim", "window": "oncall-window",
           "to_gate": "morning-check-lite-to-gate", "gate": "collection-health-gate", "finding": "investigation-request-to-finding",
           "investigation": "investigation-step", "investigation_check": "oncall-investigation-check",
           "check_input": "morning-check-check-input", "number_check": "number-check", "report": "investigation-report",
           "local": "oncall-write-report", "submit": "oncall-submit", "submit_effect": "run-ledger"}
LEDGER_STEP = "run-ledger"
# The run key of a Windmill job has no hyphen (engine_run.py takes them out of the job id), so this is the ALREADY_RUN of the
# LangGraph test with no hyphens.
ALREADY_RUN = "alreadyrun1"


def engine_neutral(value, engine):
    """The engine prefix of the run key as `<engine>:`, in every string of the row, for one side only: REFERENCE_ENGINE on the
    fixture's and the driver's row, FLOW_ENGINE on the flow's. A run key with no prefix, or with the other side's, keeps it."""
    rule = re.compile(r"\b" + re.escape(engine) + r"(?::|%3A)(?=<execution_id>|setup-run\b)")
    return json.loads(rule.sub("<engine>:", json.dumps(value)))


FLOAT_TEXT = re.compile(r"(?<![\w.])(-?\d+)\.0(?![\d.\w])")


def whole_numbers_in_detail(value):
    """`value` with 3.0 written 3 inside the text of each `detail` (the finding's detail text, which holds the JSON of the request),
    and in no other text: the report file, the submit's file and every other text stay compared byte for byte (L1 of PR 252)."""
    if isinstance(value, dict):
        return {k: FLOAT_TEXT.sub(r"\1", v) if k == "detail" and isinstance(v, str) else whole_numbers_in_detail(v)
                for k, v in value.items()}
    if isinstance(value, list):
        return [whole_numbers_in_detail(v) for v in value]
    return value


def for_file(row):
    """A row as the file's run is compared: no `message` (the driver's text of a refused ledger call), and investigation-report's
    absent `investigation` or `number_check` as null (the step reads doc.get, and a file leaves the key out when the entry did not
    run, where the driver sends null)."""
    row = copy.deepcopy(row)
    row.pop("message", None)
    # Windmill: the JavaScript of the flow has one number type, so a number of a zero fraction (3.0) is written 3 in the text of a body
    # that a step made from it (the finding's detail text holds the JSON of the request). Both sides write such a number without the
    # fraction in each `detail` text before they are compared, and in no other text.
    row = whole_numbers_in_detail(row)
    for call in row["calls"]:
        if call["step"] == "investigation-report":
            for key in ("investigation", "number_check"):
                call["body"].setdefault(key, None)
    return row


def is_number(value):
    return isinstance(value, (int, float)) and not isinstance(value, bool)


def first_difference(want, got, path="row"):
    """The path of the first difference of two values and both sides, or None. Numbers are read by value, any other type as is."""
    if isinstance(want, dict) and isinstance(got, dict):
        for k in sorted(set(want) | set(got)):
            if k not in got or k not in want:
                return f"{path}.{k}: only in the {'reference' if k in want else 'flow'}"
            found = first_difference(want[k], got[k], f"{path}.{k}")
            if found:
                return found
        return None
    if isinstance(want, list) and isinstance(got, list):
        for i, (a, b) in enumerate(zip(want, got)):
            found = first_difference(a, b, f"{path}[{i}]")
            if found:
                return found
        if len(want) != len(got):
            return f"{path}: {len(want)} items in the reference, {len(got)} from the flow"
        return None
    if is_number(want) and is_number(got):
        return None if want == got else f"{path}: reference {want} flow {got}"
    if isinstance(want, str) and isinstance(got, str) and want != got:
        at = next((i for i, (a, b) in enumerate(zip(want, got)) if a != b), min(len(want), len(got)))
        return f"{path}: first differs at {at}: reference {want[max(0, at - 50):at + 50]!r} flow {got[max(0, at - 50):at + 50]!r}"
    if type(want) is not type(got) or want != got:
        return f"{path}: reference {json.dumps(want)[:160]} flow {json.dumps(got)[:160]}"
    return None


def order_problem(seen):
    """The first ledger call out of its place among the steps, or None."""
    def at(name):
        return [i for i, n in enumerate(seen) if n == name]
    claim, start = at("oncall-claim"), at("ledger:start_run")
    write, begin, submit = at("oncall-write-report"), at("ledger:begin_step"), at("oncall-submit")
    finish_step, finish_run = at("ledger:finish_step"), at("ledger:finish_run")
    if start and (not claim or start[0] < claim[-1]):
        return "start_run before the claim"
    if begin and (not write or begin[0] < write[-1]):
        return "begin_step before the local report"
    if submit and (not write or submit[0] < write[-1]):
        return "the submit before the local report"
    if submit and (not begin or submit[0] < begin[-1]):
        return "the submit outside begin_step"
    if finish_step and (not submit or finish_step[0] < submit[-1]):
        return "finish_step before the submit"
    if finish_run and (finish_run[0] != len(seen) - 1 or len(finish_run) > 1):
        return "finish_run not last"
    return None


def ledger_answer(ledger, body):
    """The run-ledger step's answer over the driver's LedgerStub: its answer as the output (with `continue`, which the flow reads: false
    for the decisions that do no work), or an error output for a ledger error."""
    try:
        answer = ledger.call(body)
    except d.LedgerError as e:
        return {"status": "error", "continue": False, "output": {"status": "error", "continue": False, "messages": [str(e)]},
                "exit_code": 1}
    goes_on = answer.get("status") == "ok" and answer.get("decision") not in ("already_done", "in_progress", "stale", "already_succeeded")
    # the run-ledger step's output carries `continue` too, which the flow reads (ledger_step.py)
    return {"status": answer.get("status"), "continue": goes_on, "output": {**answer, "continue": goes_on}, "exit_code": 0}


def runner_names(body):
    """The ledger body with the stop's step as the runner step name that the rows hold."""
    stop = body.get("stop")
    if isinstance(stop, dict) and stop.get("step") in STEP_OF:
        return {**body, "stop": {**stop, "step": STEP_OF[stop["step"]]}}
    return body


class OnCallWalk(Walk):
    """The built flow, walked with the real scripts. A runner step goes to step_runner.run_step with the case's environment (the
    run-ledger step to the ledger), a Lite read to lite_call.py and the replay of the night. `calls` and `order` are those of
    flow_driver.run_flow, and `seen` keeps the answer of each module that ran, by id (a loop keeps its last item)."""

    def __init__(self, node, env, ledger, execution_id):
        super().__init__(node, env["url"])
        self.env, self.ledger, self.execution_id = env, ledger, execution_id
        self.calls, self.order, self.seen, self.stops = [], [], {}, []
        self.modules_of = {}

    def module(self, m, results, flow_input):
        value = self.run_module(m, results, flow_input)
        self.seen[m["id"]] = value
        return value

    def run_module(self, m, results, flow_input):
        if m["value"]["type"] != "rawscript":
            return super().module(m, results, flow_input)
        given = {k: self.js(m["id"], t["expr"], results, flow_input) if t["type"] == "javascript" else t["value"]
                 for k, t in transforms(m).items()}
        file = inline_file(m)
        try:
            if file == "runner_step.py":
                return self.step(given["step"], decoded(m, given)["body"])
            if file == "lite_call.py":
                return self.lite_read(decoded(m, given))
            if file == "stop_run.py":
                raise Stopped(decoded(m, given)["message"])
            if file == "engine_run.py":
                import os
                os.environ.update({"WM_ROOT_FLOW_JOB_ID": self.execution_id, "WM_BASE_URL": "http://127.0.0.1:1", "WM_WORKSPACE": "lab"})
            if file not in self.modules_of:
                self.modules_of[file] = load(FLOW_DIR / file, file[:-3] + "_oncall")
            script = self.modules_of[file]
            if file in ("stop_record.py", "effect_end.py"):
                # a stop that raises (a failure before start_run, a refused ledger call) is kept, as the record the script would make
                try:
                    out = script.main(**given)
                except RuntimeError:
                    self.stops.append(script.main(**{**given, "raise_when_failed": False}))
                    raise
                self.stops.append(out)
                return out
            return script.main(**given)
        except (Stopped, RuntimeError) as problem:
            if isinstance(problem, Stopped) or "stopped the run" in str(problem):
                raise
            if m.get("continue_on_error") is True:
                return {"error": {"message": str(problem)}}
            raise

    def lite_read(self, given):
        result = self.lite.main(given["tool"], given["arguments"], self.env["url"], d.TOKEN, 60,
                                **{k: given[k] for k in ("is_error_fails", "answer_only") if k in given})
        # GW36: the flow gets the tool's parsed answer, which is what the driver's call of Lite records.
        answer = result
        self.calls.append({"step": "lite:" + given["tool"], "body": copy.deepcopy(given["arguments"]), "answer": answer, "continue": None})
        self.order.append("lite:" + given["tool"])
        return answer

    def step(self, name, body):
        env = self.env
        if name == LEDGER_STEP:
            self.order.append("ledger:" + str(body.get("call")))
            return ledger_answer(self.ledger, runner_names(copy.deepcopy(body)))
        if name == "investigation-step":
            finding = body["finding"]
            model = env["case"].model or d.model_text(67300)
            env["models"].mkdir(parents=True, exist_ok=True)
            (env["models"] / f"{finding['id']}.json").write_text(json.dumps(model(finding)), encoding="utf-8")
        http_status, doc = d.step_runner.run_step(env["steps"][name], name, json.dumps(body).encode("utf-8"), d.ROOT,
                                                  config_path=env["step_configs"].get(name, env["runner_config"]))
        if http_status != 200:
            raise RuntimeError(f"step {name} gave {http_status}: {doc.get('error')}")
        self.calls.append({"step": name, "body": copy.deepcopy(body), "answer": doc["output"], "continue": doc["continue"]})
        self.order.append(name)
        if name == "investigation-request-pick" and env["case"].preclaim and (doc["output"] or {}).get("continue"):
            # another agent takes the request between the pick and the claim (the case of the fixture, made by the test)
            d.lite_call(env, d.oc.CLAIM_TOOL, {"request_id": doc["output"]["request"]["request_id"], "agent_id": "another-agent"})
        return doc

    def run_end(self):
        """{outcome, run_status}, as the reference driver ends its row, from the answers of the walk."""
        seen = self.seen
        failed = self.stops[-1]["stop"] if self.stops and self.stops[-1].get("stop", {}) and self.stops[-1]["stop"]["status"] not in (
            "ok", "empty") else None
        if "run_stop" in seen:  # the run started and reached finish_run
            finish = seen.get("finish_run") or {}
            if finish.get("continue") is not True:
                return {"outcome": "ledger_failed", "run_status": None}
            stop = seen["run_stop"]["stop"]
            outcome = stop["outcome"] if stop else ((seen["submit"].get("output") or {}).get("outcome"))
            return {"outcome": outcome, "run_status": (finish.get("output") or {}).get("run_status")}
        if "start_run" in seen or failed and failed["step"] == "start_run":
            # start_run answered something that is no start: already_succeeded ends the run with its decision as the outcome, and a
            # refused start_run fails it
            if failed and failed["step"] == "start_run":
                return {"outcome": "ledger_failed", "run_status": None}
            return {"outcome": (seen.get("start_run_stopped") or {}).get("stopped"), "run_status": None}
        # a stop before the ledger: the first stop record
        return {"outcome": self.stops[0]["stop"]["outcome"] if self.stops else None, "run_status": None}


def play(node, case, graph=True, ledger=None, **options):
    """One run of the case through the driver's play(): with the built flow in place of run_flow, or the driver's own run. Returns the
    row and the order of the run's steps and ledger calls."""
    seen = []
    ENDS[:] = []
    if not graph:
        return d.play(case, ledger=ledger, **options), seen
    options.setdefault("execution_id", uuid.uuid4().hex)  # a Windmill job id: letters and digits only once the hyphens are out
    config = d.oc.load_config()
    flow_input = {"families": config["families"], "max_brief_bytes": config["max_brief_bytes"]}

    def run_flow(env, led, execution_id, plants=()):
        walk = OnCallWalk(node, env, led, execution_id)
        try:
            walk.modules(FLOW["value"]["modules"], {}, flow_input)
        except (Stopped, RuntimeError) as problem:  # a stop that fails the run ends the job here, after finish_run when it started
            if not isinstance(problem, Stopped) and "stopped the run" not in str(problem):
                raise
            ENDS[:] = [str(problem)[:200]]
        seen[:] = walk.order
        ENDS[:] = ENDS or ["modules that ran: " + ", ".join(walk.seen)]
        return {"calls": walk.calls, **walk.run_end(), "run_key": f"{FLOW_ENGINE}:{execution_id}"}

    reference = d.run_flow
    d.run_flow = run_flow  # play() and second_run_setup() call the module's run_flow, so the flow takes its place for this run only
    try:
        return d.play(case, ledger=ledger, **options), seen
    finally:
        d.run_flow = reference


def without_composed_at(night_dir):
    """The claim answer with no brief.composed_at, so oncall-window answers bad_input: a stop at the window."""
    def drop(item):
        if isinstance(item, dict):
            item.pop("composed_at", None)
            for value in item.values():
                drop(value)
        elif isinstance(item, list):
            for value in item:
                drop(value)
    d.edit_json(night_dir / "claim_investigation_request.json", drop)


EXTRA_CASES = [d.Case("window-stop", mutate=without_composed_at)]


def case_named(name):
    return next(c for c in d.CASES + EXTRA_CASES if c.name == name)


def preloaded(status, began=0.0):
    """A ledger whose effect key submit:<request_id> another run holds (started; stale when it began more than the stale limit ago) or
    finished."""
    def make():
        ledger = d.LedgerStub()
        ledger.steps[f"submit:{REQUEST_ID}"] = {"status": status, "run_key": "step-runner:other-run", "attempts": 1, "began": began,
                                                "stale_after": d.STALE_AFTER_SECONDS}
        return ledger
    return make


def failing(call):
    def make():
        ledger = d.LedgerStub()
        ledger.failing.add(call)
        return ledger
    return make


def succeeded_before():
    """A ledger whose runs hold both run keys of the execution id ALREADY_RUN as succeeded, so start_run answers already_succeeded."""
    ledger = d.LedgerStub()
    for engine in (REFERENCE_ENGINE, FLOW_ENGINE):
        ledger.runs[f"{engine}:{ALREADY_RUN}"] = "succeeded"
    return ledger


# The message of the stop that ended the last run of the flow, for the text of a problem.
ENDS = []

# The report folder of driver-write-fails: setUpClass makes a file at that path, so oncall-write-report fails.
WRITE_BLOCKED = {}

# The driver-against-flow cases: name -> (case, the ledger it starts from, the options of flow_driver.play).
DRIVER_CASES = {
    "driver-submit-in-progress": ("submitted-report", preloaded("started"), {}),
    "driver-already-submitted": ("submitted-report", preloaded("finished"), {}),
    "driver-begin-step-fails": ("submitted-report", failing("begin_step"), {}),
    "driver-submit-declines": ("submitted-report", d.LedgerStub, {"declined_submit": "not_served"}),
    "driver-submit-dies": ("submitted-report", d.LedgerStub, {"dying_submit": True}),
    "driver-start-run-fails": ("submitted-report", failing("start_run"), {}),
    "driver-already-succeeded": ("submitted-report", succeeded_before, {"execution_id": ALREADY_RUN}),
    "driver-finish-step-fails": ("submitted-report", failing("finish_step"), {}),
    "driver-finish-run-fails": ("submitted-report", failing("finish_run"), {}),
    "driver-stale-takeover": ("submitted-report", preloaded("started", began=-1000.0), {}),
    "driver-log-read-line": ("submitted-report", d.LedgerStub, {"read_gives": "line"}),
    "driver-log-read-none": ("submitted-report", d.LedgerStub, {"read_gives": "none"}),
    "driver-write-fails": ("submitted-report", d.LedgerStub, WRITE_BLOCKED),
    "driver-window-stop": ("window-stop", d.LedgerStub, {}),
    "driver-silent-investigation": ("submitted-report", d.LedgerStub, {"silent_investigation": True}),
}


def fixture_run(node, name):
    if name == SECOND_RUN:
        # the first run of the night is the setup (the driver's own `second_run_setup` runs the driver's flow: here the flow's run)
        return play(node, d.CASES[0], after=lambda env, ledger: d.run_flow(env, ledger, uuid.uuid4().hex))
    return play(node, case_named(name))


def check(node, name):
    """One case through the flow, compared as the LangGraph test compares (the reference's row, or the fixture's) after for_file, and
    the order check. Returns a problem or None."""
    try:
        if name in DRIVER_CASES:
            case, ledger, options = DRIVER_CASES[name]
            want, _ = play(node, case_named(case), graph=False, ledger=ledger(), **options)
            got, seen = play(node, case_named(case), ledger=ledger(), **options)
        else:
            want = FIXTURE["cases"][name]
            got, seen = fixture_run(node, name)
    except Exception as e:
        return f"the run raised {type(e).__name__}: {str(e)[:200]} at {traceback.format_exc().splitlines()[-3].strip()[:120]}"
    found = first_difference(for_file(engine_neutral(want, REFERENCE_ENGINE)), for_file(engine_neutral(got, FLOW_ENGINE)))
    return (found + f" [the flow ended with: {ENDS[0]}]" if found and ENDS else found) or order_problem(seen)


@unittest.skipUnless(shutil.which("node"), "Node.js runs the expressions of the flow in these tests, and it is not on PATH")
class OnCallRows(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.node = subprocess.Popen(["node", "-e", JS_EVAL], stdin=subprocess.PIPE, stdout=subprocess.PIPE, text=True, encoding="utf-8")
        cls.folder = tempfile.TemporaryDirectory()
        blocked = Path(cls.folder.name) / "reports"
        blocked.write_text("a file where the report folder goes\n", encoding="utf-8")
        WRITE_BLOCKED["reports"] = str(blocked)

    @classmethod
    def tearDownClass(cls):
        cls.folder.cleanup()
        cls.node.stdin.close()
        cls.node.wait(timeout=10)
        cls.node.stdout.close()

    def test_the_cases_of_the_fixture(self):
        for name in FIXTURE["cases"]:
            with self.subTest(name):
                self.assertIsNone(check(self.node, name))

    def test_the_driver_cases(self):
        for name in DRIVER_CASES:
            if name != "driver-already-succeeded":
                with self.subTest(name):
                    self.assertIsNone(check(self.node, name))

    def test_a_run_that_succeeded_before_ends_with_no_more_work(self):
        """GW35: start_run answers already_succeeded, and the run ends right there with that outcome: no later step, no finish_run."""
        self.assertIsNone(check(self.node, "driver-already-succeeded"))
        row, seen = play(self.node, case_named("submitted-report"), ledger=succeeded_before(), execution_id=ALREADY_RUN)
        self.assertEqual(row["outcome"], "already_succeeded")
        self.assertEqual(seen, ["lite:list_investigation_requests"] * len(d.oc.load_config()["families"])
                         + ["investigation-request-pick", "oncall-claim", "ledger:start_run"])
        self.assertEqual([c["call"]["call"] for c in row["ledger"]], ["start_run"])

    def test_the_effects_own_stop_is_the_ledger_step(self):
        """A stop of the effect entry (begin_step answers already_done) is recorded with the step run-ledger in finish_run's stop."""
        row, _ = play(self.node, case_named("submitted-report"), ledger=preloaded("finished")())
        finish = row["ledger"][-1]["call"]
        self.assertEqual((finish["call"], finish["stop"]["step"], finish["stop"]["outcome"]), ("finish_run", LEDGER_STEP, "already_submitted"))


class NumberText(unittest.TestCase):
    """L1 of PR 252: 3.0 and 3 are one number in the finding's detail text only."""

    @staticmethod
    def row(detail, report):
        return {"calls": [{"step": "investigation-step", "body": {"finding": {"detail": detail}}, "answer": {}, "continue": True}],
                "files": {"report.md": report, "submit.json": report}}

    def test_a_detail_text_reads_3_0_as_3_and_the_report_and_submit_files_stay_byte_for_byte(self):
        same = first_difference(for_file(self.row('{"hours": 3.0}', "3 hours")), for_file(self.row('{"hours": 3}', "3 hours")))
        self.assertIsNone(same)
        written = first_difference(for_file(self.row('{"hours": 3}', "3 hours")), for_file(self.row('{"hours": 3}', "3.0 hours")))
        self.assertIn("files", written)
        # a detail text that differs in anything else is still a difference
        self.assertIsNotNone(first_difference(for_file(self.row('{"hours": 3.0}', "x")), for_file(self.row('{"hours": 4}', "x"))))


if __name__ == "__main__":
    unittest.main()
