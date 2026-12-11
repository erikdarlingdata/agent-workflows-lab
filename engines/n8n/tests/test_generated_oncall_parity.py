"""The generated n8n on-call export against the on-call rows (#148 part 8c, step 2).

    python engines/n8n/tests/test_generated_oncall_parity.py

engines/n8n/workflows/oncall.generated.json (generate.py on workflows/oncall.json) is run offline by n8n_offline.py, with the real
steps, the replay of Lite and the recorded model of engines/oncall/tests/flow_driver.py and its recording ledger stub (the ledger hook of
n8n_cases.py, imported), for every row of engines/oncall/tests/parity.json and for the cases that the reference driver runs
on the same night (the driver is the reference there). The cases, their ledgers and options, STEP_OF and the two test rules are those of
engines/langgraph/tests/test_oncall_parity.py, imported, not copied:

* the stop records of a file name entry ids, so STEP_OF maps each id to the runner step name that the rows hold before the ledger sees
  finish_run (the effect's id stands for the ledger step);
* a null body key equals an absent key (a path to a step that did not run leaves its key out, and each step reads an absent key as null:
  investigation-report's `investigation` and `number_check`), and the driver's free-text `message` is not compared.

The run key is `n8n:<execution_id>` here and `step-runner:<execution_id>` in the rows (the one allowed difference between the export
and the reference driver). driver-already-succeeded runs through the export too (GW35): start_run's decision ends the run with no later
call and no finish_run. The committed export must equal generate() of the file.
"""
import copy
import json
import sys
import tempfile
import unittest
from pathlib import Path

HERE = Path(__file__).resolve().parent
ROOT = HERE.parents[2]
sys.path.insert(0, str(ROOT / "engines" / "n8n"))
sys.path.insert(0, str(HERE))
sys.path.insert(0, str(ROOT / "engines" / "langgraph" / "tests"))
import generate  # noqa: E402
import n8n_offline  # noqa: E402
import test_oncall_parity as lg  # noqa: E402  (the rows, the cases, STEP_OF and the test rules of the LangGraph on-call test)
import n8n_cases  # noqa: E402  (the ledger hook: ledger_step over the recording stub, and the comparison of two runs)

d = lg.d
SOURCE = ROOT / "workflows" / "oncall.json"
COMMITTED = ROOT / "engines" / "n8n" / "workflows" / "oncall.generated.json"
DOC = json.loads(SOURCE.read_bytes().decode("utf-8"))
EXPORT = generate.generate(DOC)
START = "Run by webhook"
ENGINE = "n8n"
REFERENCE_ENGINE = lg.REFERENCE_ENGINE
CONFIG = d.oc.load_config()
PRE_START_STOPS = ("pick, stop", "claim, stop")


def runner_names(body):
    """The ledger body with the stop's step as the runner step name that the rows hold (STEP_OF of the LangGraph on-call test)."""
    stop = body.get("stop")
    if isinstance(stop, dict) and stop.get("step") in lg.STEP_OF:
        return {**body, "stop": {**stop, "step": lg.STEP_OF[stop["step"]]}}
    return body


def outcome_of(offline, finished, started):
    """The outcome of the run, as the driver words it: the stop's word, the submit's word for a run that went through, ledger_failed for a
    refused finish_run or start_run. `finished` is the finish_run (body, answer) or None, `started` the start_run answer or None."""
    seen = lambda name: (offline.seen.get(name) or {}).get("items") or []  # noqa: E731
    if finished is not None:
        body, answer = finished
        if (answer.get("output") or {}).get("status") != "ok":
            return "ledger_failed"
        if body["stop"] is None:
            return (((seen("submit") or [{}])[0].get("output")) or {}).get("outcome")
        return body["stop"]["outcome"]
    if started is not None:  # start_run was refused (ledger_failed) or answered already_succeeded: the stop of `Start run, stop`
        return ((seen("Start run, stop") or [{"stop": {}}])[0]["stop"].get("outcome")) or "ledger_failed"
    for name in PRE_START_STOPS:  # a stop before start_run ends the run with that stop's word
        if seen(name):
            return seen(name)[0]["stop"].get("outcome")
    return None


def make_run_flow(seen_order, timed_out=(), start=START):
    """flow_driver.run_flow's place: one run of the generated export. A step named in `timed_out` is held until the step runner kills it at
    its limit, and the export gets the runner's own 504 answer (#123 C39.1), as test_oncall_parity does for the LangGraph flow. seen_order
    gets the order of the last run: each step and each ledger call by name, as test_oncall_parity's order check reads."""
    def run_flow(env, ledger, execution_id, plants=()):
        run = {"calls": [], "outcome": None, "run_status": None, "run_key": f"{ENGINE}:{execution_id}"}
        order, ends = [], {"started": None, "finished": None}

        def step(name, body):
            if name == "run-ledger":
                order.append("ledger:" + str(body.get("call")))
                body = runner_names(body)
                answer = n8n_cases.ledger_answer(ledger, body)
                if body["call"] == "start_run" and not answer["continue"]:
                    ends["started"] = answer
                if body["call"] == "finish_run":
                    ends["finished"] = (body, answer)
                    if answer["output"]["status"] == "ok":
                        run["run_status"] = ledger.calls[-1]["answer"]["run_status"]
                return answer
            if name == "investigation-step":
                model = env["case"].model or d.model_text(67300)
                env["models"].mkdir(parents=True, exist_ok=True)
                (env["models"] / f"{body['finding']['id']}.json").write_text(json.dumps(model(body["finding"])), encoding="utf-8")
            step_def = env["steps"][name]
            if name in timed_out:
                # reads its body first, as test_oncall_parity's held step does: on Windows a body over the pipe's buffer that is never read
                # keeps the runner from answering its 504 at the limit
                step_def = {**step_def, "command": ["python", "-c", "import sys, threading; sys.stdin.buffer.read(); threading.Event().wait()"],
                            "timeout_seconds": 1}
            # a status other than 200 is no stop of the run: the HTTP Request node has Never Error and reads the body as the answer
            http_status, doc = d.step_runner.run_step(step_def, name, json.dumps(body).encode("utf-8"), d.ROOT,
                                                      config_path=env["step_configs"].get(name, env["runner_config"]))
            if name in timed_out and http_status != 504:
                raise RuntimeError(f"step {name} gave {http_status}, not the runner's 504")
            if http_status != 200:  # the runner's HTTP layer adds the status word and continue to the answer of a status other than 200
                doc = {"status": "error", "continue": False, **doc}
            order.append(name)
            run["calls"].append({"step": name, "body": copy.deepcopy(body), "answer": doc["output"], "continue": doc.get("continue")})
            if name == "investigation-request-pick" and env["case"].preclaim and doc["output"].get("continue"):
                d.lite_call(env, d.oc.CLAIM_TOOL, {"request_id": doc["output"]["request"]["request_id"], "agent_id": "another-agent"})
            return doc

        def lite(tool, arguments):
            arguments = json.loads(arguments) if isinstance(arguments, str) else arguments
            answer = d.lite_call(env, tool, arguments)
            order.append("lite:" + tool)
            run["calls"].append({"step": "lite:" + tool, "body": arguments, "answer": answer, "continue": None})
            return answer if isinstance(answer, str) else json.dumps(answer)  # the MCP result holds the answer as text, as n8n gives it

        offline = n8n_offline.Run(EXPORT, step, lite, execution_id)
        # a webhook run carries its inputs in the body. A poll run (GW39) starts with no body at all: the export holds the values of config.json
        item = {"body": {"families": CONFIG["families"], "max_brief_bytes": CONFIG["max_brief_bytes"]}} if start == START else None
        offline.run(start=start, item=item)
        run["outcome"] = outcome_of(offline, ends["finished"], ends["started"])
        seen_order[:] = order
        return run
    return run_flow


def play(case, ledger=None, timed_out=(), start=START, **options):
    """One run of the case through the driver's play() with the export in place of run_flow (play() and second_run_setup() call the
    module's run_flow, so the export takes its place for this run only)."""
    seen = []
    reference = d.run_flow
    d.run_flow = make_run_flow(seen, timed_out, start)
    try:
        return d.play(case, ledger=ledger, **options), seen
    finally:
        d.run_flow = reference


def succeeded_before():
    """A ledger whose runs hold both run keys of the execution id of lg.ALREADY_RUN as succeeded (the reference's and this export's)."""
    ledger = d.LedgerStub()
    for engine in (REFERENCE_ENGINE, ENGINE):
        ledger.runs[f"{engine}:{lg.ALREADY_RUN}"] = "succeeded"
    return ledger


# the driver cases of the LangGraph on-call test, with the ledger that holds this export's run key where it matters
DRIVER_CASES = {**lg.DRIVER_CASES, "driver-already-succeeded": ("submitted-report", succeeded_before, {"execution_id": lg.ALREADY_RUN})}


def row_problems(name):
    """One case through the export, compared with the rows or with the driver's own run. Returns a list of problems."""
    try:
        if name in DRIVER_CASES:
            case, ledger, options = DRIVER_CASES[name]
            want = d.play(lg.case_named(case), ledger=ledger(), **options)
            got, seen = play(lg.case_named(case), ledger=ledger(), **options)
        elif name == lg.SECOND_RUN:
            want = lg.FIXTURE["cases"][name]
            got, seen = play(lg.case_named("submitted-report"), after=d.second_run_setup)
        else:
            want = lg.FIXTURE["cases"][name]
            got, seen = play(lg.case_named(name))
    except Exception as e:  # noqa: BLE001  (a run that raises is a failed case with its error)
        return [f"{name}: the run raised {e.__class__.__name__}: {str(e)[:200]}"]
    problems = n8n_cases.differences(name, lg.for_file(lg.engine_neutral(got, ENGINE)), lg.for_file(lg.engine_neutral(want, REFERENCE_ENGINE)))
    if problems:  # the first difference of a list of calls is the whole list, so the order of the steps says where the run went another way
        names = lambda row: [c["step"] for c in row["calls"]]  # noqa: E731
        problems.append(f"{name}: steps run {names(got)}, rows hold {names(want)}")
        bodies = lambda row: [{k: v for k, v in c.items() if k != "answer"} for c in row["calls"]]  # noqa: E731
        problems.append(f"{name}: first difference of the calls without their answers: " + str(lg.first_difference(
            n8n_cases.canon(bodies(lg.for_file(lg.engine_neutral(want, REFERENCE_ENGINE)))), n8n_cases.canon(bodies(lg.for_file(lg.engine_neutral(got, ENGINE))))))[:900])
        problems.append(f"{name}: first difference, strict: " + str(lg.first_difference(n8n_cases.canon(lg.for_file(lg.engine_neutral(want, REFERENCE_ENGINE))),
                                                                                         n8n_cases.canon(lg.for_file(lg.engine_neutral(got, ENGINE)))))[:700])
    order = lg.order_problem(seen)
    return problems + ([f"{name}: {order}"] if order else [])


class Folder(unittest.TestCase):
    """The folder that main() of the LangGraph test makes for driver-write-fails: a file at the report folder's path."""

    @classmethod
    def setUpClass(cls):
        cls.tmp = tempfile.TemporaryDirectory()
        blocked = Path(cls.tmp.name) / "reports"
        blocked.write_text("a file where the report folder goes\n", encoding="utf-8")
        lg.WRITE_BLOCKED["reports"] = str(blocked)

    @classmethod
    def tearDownClass(cls):
        lg.WRITE_BLOCKED.clear()
        cls.tmp.cleanup()


class GeneratedFile(unittest.TestCase):
    def test_the_committed_export_is_what_generate_makes_of_the_file(self):
        self.assertEqual(COMMITTED.read_bytes(), generate.render(EXPORT))

    def test_the_committed_export_has_unix_line_ends(self):
        self.assertNotIn(b"\r", COMMITTED.read_bytes())


class Rows(Folder):
    maxDiff = None

    def test_every_row_of_the_fixture_runs_through_the_export(self):
        for name in list(lg.FIXTURE["cases"]):
            with self.subTest(case=name):
                self.assertEqual(row_problems(name), [])

    def test_every_case_of_the_reference_driver_runs_through_the_export(self):
        for name in DRIVER_CASES:
            with self.subTest(case=name):
                self.assertEqual(row_problems(name), [])

    def test_a_poll_run_with_no_body_picks_with_the_families_of_config_json_and_claims_a_request(self):
        """GW39 (#148): the poll trigger sends no body, so the export holds the inputs of engines/oncall/config.json. Before, `families`
        was undefined there: the lists step looped over nothing and pick found no request, so the export did nothing on its own trigger.
        The run is the fixture's row of the same case, and the pick body carries the configured families."""
        got, seen = play(lg.case_named("submitted-report"), start="Schedule")
        pick = next((c for c in got["calls"] if c["step"] == "investigation-request-pick"), None)
        self.assertIsNotNone(pick, f"the poll run never reached pick: steps {[c['step'] for c in got['calls']]}")
        self.assertEqual(pick["body"]["families"], CONFIG["families"])
        self.assertTrue(pick["answer"].get("request"), f"pick found no request: {pick['answer']}")
        self.assertEqual(n8n_cases.differences("poll run", lg.for_file(lg.engine_neutral(got, ENGINE)),
                                               lg.for_file(lg.engine_neutral(lg.FIXTURE["cases"]["submitted-report"], REFERENCE_ENGINE))), [])
        self.assertIsNone(lg.order_problem(seen))

    def test_a_run_that_was_already_succeeded_ends_at_start_run_with_no_later_call_and_no_finish_run(self):
        """GW35: start_run's decision already_succeeded ends the run right there, with the outcome already_succeeded."""
        case, ledger, options = DRIVER_CASES["driver-already-succeeded"]
        got, seen = play(lg.case_named(case), ledger=ledger(), **options)
        self.assertEqual(seen[-1], "ledger:start_run")
        self.assertEqual([c["call"]["call"] for c in got["ledger"]], ["start_run"])
        self.assertEqual((got["outcome"], got["run_status"]), ("already_succeeded", None))

    def test_a_submit_that_the_runner_timed_out_stops_with_the_runner_made_stop_and_keeps_the_key_begun(self):
        """The runner's 504 (output null): n8n reads its body as the answer, so the run sends finish_run failed with the runner-made stop
        and no finish_step. The reference driver raises on it (the same end). The 504 is the runner's own, from a step it kills at its
        limit, so a hook in run_flow that raises on an answer other than 200 fails this case (#123 C39.1)."""
        ledger = d.LedgerStub()
        got, seen = play(lg.case_named("submitted-report"), ledger=ledger, timed_out={"oncall-submit"})
        self.assertEqual([c["call"]["call"] for c in got["ledger"]], ["start_run", "begin_step", "finish_run"])
        self.assertEqual(got["ledger"][-1]["call"]["stop"], {"step": "oncall-submit", "status": "error", "outcome": None})
        self.assertEqual((got["outcome"], got["run_status"], got["submit_file"]), (None, "failed", None))
        self.assertEqual(ledger.steps[next(iter(ledger.steps))]["status"], "started")
        self.assertIsNone(lg.order_problem(seen))

    def test_a_504_of_each_timed_step_ends_the_export_as_it_ends_the_graph(self):
        """#123 (PR 319 L2): the reference driver raises on a 504 from any step, so the export is held to the interpreter's run of the same
        file, and to the end each step has: oncall-window, investigation-step and the submit end the run with finish_run failed (only the
        submit has begun a step, which stays started), and the log read, the check input and the number check go on to a submitted
        report, as a stop of the log read ends only its loop and the other two are on_false go_on."""
        went_on = ("submitted", "succeeded", ["start_run", "begin_step", "finish_step", "finish_run"], True)
        ends = {"oncall-window": (None, "failed", ["start_run", "finish_run"], False),
                "investigation-step": ("investigation_failed", "failed", ["start_run", "finish_run"], False),
                "morning-check-read-collection-log": went_on,
                "morning-check-check-input": went_on,
                "number-check": went_on,
                "oncall-submit": (None, "failed", ["start_run", "begin_step", "finish_run"], False)}
        end_of = lambda row: (row["outcome"], row["run_status"], [c["call"]["call"] for c in row["ledger"]], row["submit_file"] is not None)  # noqa: E731
        for step, want in ends.items():
            with self.subTest(step=step):
                got, seen = play(lg.case_named("submitted-report"), ledger=d.LedgerStub(), timed_out={step})
                graph, _ = lg.play(lg.case_named("submitted-report"), lg.FileFlow(), ledger=d.LedgerStub(), timed_out=(step,))
                self.assertEqual(end_of(got), want)
                self.assertEqual(end_of(graph), want)
                self.assertIsNone(lg.order_problem(seen))


if __name__ == "__main__":
    unittest.main()
