"""The parity test of the LangGraph on-call graph, engines/langgraph/oncall.py (#126 part 7), case by case.

    python engines/langgraph/tests/test_oncall_parity.py [--case <name>] [--plants | --plant <name>]

Each of the 7 cases of engines/oncall/tests/parity.json runs through the environment of the reference driver
(engines/oncall/tests/flow_driver.py, imported, never copied: a fresh replay of lab-incident-1, the recorded model, the real steps
through step_runner.run_step) with one run of the graph in place of the driver's run_flow. The test's runner does for each step
what the driver does (the model answer of the case is written before investigation-step, another agent claims between the pick
and the claim in already-claimed), and sends the run-ledger step to the driver's LedgerStub, so the ledger calls are recorded
under `ledger` and never under `calls`. The whole row is compared: the calls with step, body, answer and continue in order, the
file the submit wrote, the local .md and .json, the ledger calls and answers, the outcome, the run status and the run key.

The one allowed difference is the engine prefix of the run key: `langgraph:` here and `step-runner:` in the fixture (the amended R2
on #126). engine_neutral() is the one place that normalizes it, file names included: `step-runner:` on the reference side only and
the literal `langgraph:` on the graph side only (never the module's ENGINE), so a graph that used the reference's prefix differs.
Values are compared with their types, so True is not 1 and 900.0 is not 900 (the ledger step refuses both). Like the n8n wiring
test, the
window answer of a run is recorded with the collection logs that the graph sent to morning-check-lite-to-gate, because the driver
fills them into the dict that it recorded as that answer.

The shapes that no case of the fixture has (a start_run that fails or answers already_succeeded, a begin_step that answers
in_progress or already_done or fails, a stale submit key that is taken over, a finish_step or finish_run that fails, a log read that
fails, a local report that cannot be written, a window that stops on the claim answer, a submit that declines or dies) are cases that
run the same night through the driver's own run and through the graph and compare the two whole rows: the driver is the reference
there, and parity.json is not changed. Each run also gets an order check of the ledger calls against the steps: start_run after the
claim, begin_step after the local report and before the submit, finish_step after it, finish_run last. Two cases run no driver:
thread-check (main refuses a --thread whose run key the ledger step refuses, before the checkpoint file and any call) and
graph-submit-504 (the runner's 504 of oncall-submit, on which the driver raises).

PLANTS are defects of the graph, each a text change of oncall.py that is run in place of the module; the named case must fail.
Every check prints `FLAG <name> PASS|FAIL` (no colon in a name: tools/ci_select.py counts those lines), and the test exits 1
on any FAIL.
"""
import copy
import io
import json
import os
import re
import sys
import tempfile
import traceback
import types
import uuid
from contextlib import closing, redirect_stdout
from pathlib import Path

HERE = Path(__file__).resolve().parent
LANGGRAPH = HERE.parent
ROOT = LANGGRAPH.parents[1]
sys.path.insert(0, str(ROOT / "engines" / "oncall" / "tests"))
import flow_driver as d  # noqa: E402
sys.path.insert(0, str(LANGGRAPH))
import morning_check as mc  # noqa: E402
import oncall as graph_flow  # noqa: E402

FIXTURE = json.loads(d.PARITY.read_text(encoding="utf-8"))
SECOND_RUN = "second-run-no-open-request"
REQUEST_ID = json.loads((d.NIGHT_DIR / "investigation.json").read_text(encoding="utf-8"))["request_id"]
# The engine prefixes of the run key, as literals: never the module's ENGINE, so a graph that uses the reference's prefix differs.
REFERENCE_ENGINE, GRAPH_ENGINE = "step-runner", "langgraph"


def engine_neutral(value, engine):
    """The one place that normalizes the engine prefix of the run key to `<engine>:`, in every string of the row, file names
    included, for one side only: REFERENCE_ENGINE on the fixture's and the driver's row, GRAPH_ENGINE on the graph's. A run key
    with no prefix, or with the other side's, keeps it, so it differs."""
    rule = re.compile(r"\b" + re.escape(engine) + r"(?::|%3A)(?=<execution_id>|setup-run\b)")
    return json.loads(rule.sub("<engine>:", json.dumps(value)))


def ledger_answer(ledger, body, with_continue=False):
    """The run-ledger step's answer over the driver's LedgerStub: its answer as the output, or an error output for a ledger error."""
    try:
        answer = ledger.call(body)
    except d.LedgerError as e:
        return {"status": "error", "continue": False, "output": {"status": "error", "continue": False, "messages": [str(e)]},
                "exit_code": 1}
    if with_continue:  # the run-ledger step's output carries `continue`, which the interpreter reads (the stub's answer is the row)
        # continue is false for the decisions that do no work (ledger_step.py: begin_step answers true only for go, start_run false
        # for already_succeeded)
        answer = {**answer, "continue": answer.get("status") == "ok" and answer.get("decision") not in (
            "already_done", "in_progress", "stale", "already_succeeded")}
    return {"status": answer.get("status"), "continue": answer.get("status") == "ok", "output": answer, "exit_code": 0}


def run_graph(env, ledger, execution_id, module, seen, timed_out=()):
    """flow_driver.run_flow's place: one run of the graph `module` (oncall, or a planted copy). `seen` gets the order of the run:
    each step and each ledger call by name, in the order they were made. A step named in `timed_out` is held until the step
    runner kills it at its limit, and the graph gets the runner's 504 answer, as morning_check.Runner hands it over."""
    calls, order = [], []

    def step(name, body, tries=1):
        if name in timed_out:
            held = {**env["steps"][name], "command": ["python", "-c", "import threading; threading.Event().wait()"],
                    "timeout_seconds": 1}
            http_status, doc = d.step_runner.run_step(held, name, json.dumps(body).encode("utf-8"), d.ROOT,
                                                      config_path=env["step_configs"].get(name, env["runner_config"]))
            if http_status != 504:
                raise RuntimeError(f"step {name} gave {http_status}, not the runner's 504")
            calls.append({"step": name, "body": copy.deepcopy(body), "answer": doc["output"], "continue": doc.get("continue")})
            order.append(name)
            return doc
        if name == module.LEDGER_STEP:
            order.append("ledger:" + str(body.get("call")))
            body = module.runner_names(body) if hasattr(module, "runner_names") else body
            return ledger_answer(ledger, copy.deepcopy(body), getattr(module, "STOPS_RAISE", False))
        if name == "investigation-step":
            finding = body["finding"]
            model = env["case"].model or d.model_text(67300)
            env["models"].mkdir(parents=True, exist_ok=True)
            (env["models"] / f"{finding['id']}.json").write_text(json.dumps(model(finding)), encoding="utf-8")
        http_status, doc = d.step_runner.run_step(env["steps"][name], name, json.dumps(body).encode("utf-8"), d.ROOT,
                                                  config_path=env["step_configs"].get(name, env["runner_config"]))
        if http_status != 200:
            raise RuntimeError(f"step {name} gave {http_status}: {doc.get('error')}")
        calls.append({"step": name, "body": copy.deepcopy(body), "answer": doc["output"], "continue": doc["continue"]})
        order.append(name)
        if name == "investigation-request-pick" and env["case"].preclaim and (doc["output"] or {}).get("continue"):
            # another agent takes the request between the pick and the claim (the case of the fixture, made by the test)
            d.lite_call(env, d.oc.CLAIM_TOOL, {"request_id": doc["output"]["request"]["request_id"], "agent_id": "another-agent"})
        return doc

    def lite(tool, arguments):
        answer = d.lite_call(env, tool, arguments)
        calls.append({"step": "lite:" + tool, "body": copy.deepcopy(arguments), "answer": answer, "continue": None})
        order.append("lite:" + tool)
        return answer

    conn = mc.checkpoint_file(str(Path(env["tmp"]) / f"checkpoints-{execution_id}.sqlite"), "run")
    with closing(conn):
        graph = module.build_graph(step, lite, execution_id).compile(checkpointer=mc.WrittenLastSaver(conn))
        config = module.run_config(execution_id)
        try:
            graph.invoke(getattr(module, "INITIAL", {"started": False}), config, durability="sync")
        except mc.StepStopped as e:
            if not getattr(module, "STOPS_RAISE", False):  # the interpreter ends a failure stop with a stopped line (exit 1)
                raise
            module.stopped_line = str(e)
        end = module.run_end(graph.get_state(config).values)
    seen[:] = order
    return {"calls": calls, **end}


def play(case, module=None, graph=True, ledger=None, timed_out=(), **options):
    """One run of the case through the driver's play(): with the graph in place of run_flow, or the driver's own run."""
    seen = []
    if not graph:
        return d.play(case, ledger=ledger, **options), seen
    module = module or graph_flow
    if getattr(module, "STOPS_RAISE", False):  # the interpreter takes an execution id of letters and digits only (run_window.py)
        options.setdefault("execution_id", uuid.uuid4().hex)
    reference = d.run_flow
    # play() and second_run_setup() call the module's run_flow, so the graph takes its place for this run only (no unittest.mock:
    # tools/ci_select.py reads an import of unittest as a unittest file).
    d.run_flow = lambda env, led, execution_id, plants=(): run_graph(env, led, execution_id, module, seen, timed_out)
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


# The cases of the driver-against-graph runs that d.CASES does not hold (parity.json is not changed).
EXTRA_CASES = [d.Case("window-stop", mutate=without_composed_at)]


def case_named(name):
    return next(c for c in d.CASES + EXTRA_CASES if c.name == name)


WORKFLOW_FILE = ROOT / "workflows" / "oncall.json"
# Each entry id of workflows/oncall.json -> the runner step name that the rows hold (the stop record names the entry, the rows the
# step), as STEP_OF does in engines/windmill/tests/test_workflow_rows.py. The effect's id stands for the ledger step.
STEP_OF = {"pick": "investigation-request-pick", "claim": "oncall-claim", "window": "oncall-window",
           "to_gate": "morning-check-lite-to-gate", "gate": "collection-health-gate", "finding": "investigation-request-to-finding",
           "investigation": "investigation-step", "investigation_check": "oncall-investigation-check",
           "check_input": "morning-check-check-input", "number_check": "number-check", "report": "investigation-report",
           "local": "oncall-write-report", "submit": "oncall-submit", "submit_effect": "run-ledger"}
class FileFlow:
    """oncall.py's place for one run of workflows/oncall.json through engines/langgraph/interpreter.py (#148 part 8a): the same
    build_graph, run_config and run_end that run_graph calls on the hand graph. The `$run` input is the config's settings."""
    LEDGER_STEP = "run-ledger"
    STOPS_RAISE = True

    def __init__(self, path=WORKFLOW_FILE):
        import interpreter
        self.interpreter = interpreter
        data, self.doc, refused = interpreter.checked(path)
        if refused:
            raise AssertionError(refused)
        import hashlib
        self.sha = hashlib.sha256(data).hexdigest()
        config = d.oc.load_config()
        self.INITIAL = {"request": {"families": config["families"], "max_brief_bytes": config["max_brief_bytes"]}}
        self.thread = self.stopped_line = None

    def build_graph(self, step, lite, thread_id):
        self.thread, self.stopped_line = thread_id, None
        return self.interpreter.build_from(self.doc, self.sha, self.interpreter.MAX_BODY_BYTES)(step, lite, thread_id)

    @staticmethod
    def run_config(thread_id):
        return {"configurable": {"thread_id": thread_id}}

    @staticmethod
    def runner_names(body):
        """The ledger body with the stop's step as the runner step name that the rows hold."""
        stop = body.get("stop")
        if isinstance(stop, dict) and stop.get("step") in STEP_OF:
            return {**body, "stop": {**stop, "step": STEP_OF[stop["step"]]}}
        return body

    def run_end(self, values):
        stop, finished = values.get("stop"), values.get("_finish")
        if not values.get("_started"):
            outcome = stop.get("outcome") if stop else "ledger_failed"  # no stop and no start: start_run was refused
        elif finished is None:
            outcome = "ledger_failed"  # finish_run was refused
        elif stop is not None:
            outcome = stop.get("outcome")
        else:
            outcome = (((values.get("submit") or {}).get("output")) or {}).get("outcome")  # a run that went through: the submit's word
        return {"outcome": outcome, "run_status": ((finished or {}).get("output") or {}).get("run_status"),
                "run_key": f"langgraph:{self.thread}"}


def for_file(row):
    """A row as the file's run is compared: no `message` (the driver's text of a refused ledger call), and investigation-report's
    absent `investigation` or `number_check` as null (the step reads doc.get, and a file leaves the key out when the entry did
    not run, where the driver sends null)."""
    row = copy.deepcopy(row)
    row.pop("message", None)
    for call in row["calls"]:
        if call["step"] == "investigation-report":
            for key in ("investigation", "number_check"):
                call["body"].setdefault(key, None)
    return row


def fixture_run(name, module=None):
    if name == SECOND_RUN:
        if getattr(module, "STOPS_RAISE", False):
            return play(d.CASES[0], module, after=lambda env, ledger: d.run_flow(env, ledger, "setuprun"))
        return play(d.CASES[0], module, after=d.second_run_setup)
    return play(case_named(name), module)


def first_difference(want, got, path="row"):
    """The path of the first difference of two values and both sides, or None."""
    if isinstance(want, dict) and isinstance(got, dict):
        for k in sorted(set(want) | set(got)):
            if k not in got or k not in want:
                return f"{path}.{k}: only in the {'reference' if k in want else 'graph'}"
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
            return f"{path}: {len(want)} items in the reference, {len(got)} from the graph"
        return None
    if type(want) is not type(got) or want != got:
        return f"{path}: reference {json.dumps(want)[:160]} graph {json.dumps(got)[:160]}"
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


def preloaded(status, began=0.0):
    """A ledger whose effect key submit:<request_id> another run holds (started; stale when it began more than the stale limit
    ago) or finished."""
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


ALREADY_RUN = "alreadyrun1"  # letters and digits: the interpreter takes no other execution id


def succeeded_before():
    """A ledger whose runs hold both run keys of the execution id ALREADY_RUN as succeeded, so start_run answers already_succeeded."""
    ledger = d.LedgerStub()
    for engine in (REFERENCE_ENGINE, GRAPH_ENGINE):
        ledger.runs[f"{engine}:{ALREADY_RUN}"] = "succeeded"
    return ledger


# The report folder of driver-write-fails: main() makes a file at that path when the test starts, so oncall-write-report fails.
WRITE_BLOCKED = {}

# The driver-against-graph cases: name -> (case, the ledger it starts from, the options of flow_driver.play).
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
    # GW33 points 3 and 4: investigation-step gives no output, so oncall-investigation-check gets {"investigation": null} and stops
    # the run with its own word, and the stop is the one of the step oncall-investigation-check.
    "driver-silent-investigation": ("submitted-report", d.LedgerStub, {"silent_investigation": True}),
}

THREAD_CASE = "thread-check"
# --thread values that main refuses (an empty one, and a run key langgraph:<thread> that VALUE_RULE refuses) and that it takes.
THREADS_REFUSED = ["", "poll 1", "poll/1", "a" * 191, "caf\u00e9", "\u017f", "\u212a", "poll\n1"]
THREADS_TAKEN = ["abc", "2026-12-10T06:00:00Z", "a" * 190]


def thread_problem(module):
    """main() refuses each thread of THREADS_REFUSED with one stopped line that names --thread and exit 1, before the checkpoint
    file and before build (so no step is called, the claim included), and takes each of THREADS_TAKEN on to the checkpoint file
    (it then stops at the key file, which is missing)."""
    built = []

    def build(*args):
        built.append(args)
        raise AssertionError("build was reached")

    token = os.environ.pop("LITE_MCP_TOKEN", None)
    try:
        with tempfile.TemporaryDirectory() as folder:
            for i, thread in enumerate(THREADS_REFUSED + THREADS_TAKEN):
                checkpoints = Path(folder) / f"checkpoints-{i}.sqlite"
                out = io.StringIO()
                with redirect_stdout(out):
                    code = module.main(["run", "--checkpoints", str(checkpoints), "--thread", thread, "--lite-url",
                                        "http://127.0.0.1:9/", "--key-file", str(Path(folder) / "no-key")], build=build)
                lines = out.getvalue().splitlines()
                stopped = json.loads(lines[0]).get("stopped") if len(lines) == 1 else None
                refused, shown = thread in THREADS_REFUSED, json.dumps(thread)[:40]
                if code != 1 or not isinstance(stopped, str):
                    return f"thread {shown}: exit {code}, {len(lines)} lines"
                if refused != ("--thread" in stopped):
                    return f"thread {shown} {'taken' if refused else 'refused'}: {stopped[:160]}"
                if refused == checkpoints.exists() or built:
                    return f"thread {shown}: checkpoint file made {checkpoints.exists()}, build reached {bool(built)}"
    finally:
        if token is not None:
            os.environ["LITE_MCP_TOKEN"] = token
    return None


SUBMIT_504 = "graph-submit-504"


def submit_504_problem(module):
    """The runner's 504 of oncall-submit. The reference driver raises on it, so the graph's row is checked against the end that
    engines/langgraph/README.md names: the runner-made stop (outcome null, GW33 point 3), start_run and begin_step and then
    finish_run failed, no finish_step (the key stays begun until its stale limit), nothing submitted, and the local report step
    and the submit the last two steps."""
    row, seen = play(case_named("submitted-report"), module, ledger=d.LedgerStub(), timed_out=("oncall-submit",))
    want = {"outcome": None, "run_status": "failed", "ledger": ["start_run", "begin_step", "finish_run"],
            "finish_run": "failed", "submitted": None, "last steps": ["oncall-write-report", "oncall-submit"]}
    got = {"outcome": row["outcome"], "run_status": row["run_status"], "ledger": [c["call"]["call"] for c in row["ledger"]],
           "finish_run": row["ledger"][-1]["answer"].get("run_status") if row["ledger"] else None,
           "submitted": row["submit_file"], "last steps": [c["step"] for c in row["calls"]][-2:]}
    return first_difference(want, got) or order_problem(seen)


def check(name, module=None):
    """One case: the graph's row against the fixture's (or the driver's own run), and the order check. Returns a problem or None."""
    try:
        if name == THREAD_CASE:
            return thread_problem(module or graph_flow)
        if name == SUBMIT_504:
            return submit_504_problem(module)
        if name in DRIVER_CASES:
            case, ledger, options = DRIVER_CASES[name]
            want, _ = play(case_named(case), graph=False, ledger=ledger(), **options)
            got, seen = play(case_named(case), module, ledger=ledger(), **options)
        else:
            want = FIXTURE["cases"][name]
            got, seen = fixture_run(name, module)
    except Exception as e:  # a planted graph may raise; the case then fails with the error
        return f"the run raised {type(e).__name__}: {str(e)[:200]} at {traceback.format_exc().splitlines()[-3].strip()[:120]}"
    return (first_difference(engine_neutral(want, REFERENCE_ENGINE), engine_neutral(got, GRAPH_ENGINE))
            or order_problem(seen))


def file_cases():
    return [n for n in list(FIXTURE["cases"]) + list(DRIVER_CASES) + [SUBMIT_504]]


def check_file(name, flow=None):
    """One case through the interpreter with workflows/oncall.json, compared as `check` does (the reference's row, or the fixture's)
    after for_file. Returns a problem or None."""
    flow = flow or FileFlow()
    if name == SUBMIT_504:
        return submit_504_problem(flow)
    try:
        if name in DRIVER_CASES:
            case, ledger, options = DRIVER_CASES[name]
            want, _ = play(case_named(case), graph=False, ledger=ledger(), **options)
            got, seen = play(case_named(case), flow, ledger=ledger(), **options)
        else:
            want = FIXTURE["cases"][name]
            got, seen = fixture_run(name, flow)
    except Exception as e:
        return f"the run raised {type(e).__name__}: {str(e)[:200]} at {traceback.format_exc().splitlines()[-3].strip()[:120]}"
    found = first_difference(for_file(engine_neutral(want, REFERENCE_ENGINE)), for_file(engine_neutral(got, GRAPH_ENGINE)))
    return (found + f" [stopped line: {flow.stopped_line[:200]}]" if found and flow.stopped_line else found) or order_problem(seen)


# name -> ([(text of oncall.py, its planted text), ...], the case that must fail)
PLANTS = {
    "start_run before the claim": ([('ORDER = ["pick", "claim", "start_run",', 'ORDER = ["pick", "start_run", "claim",')],
                                   "already-claimed"),
    "a refused claim goes on": ([("        if not mc.goes_on(claim_answer):\n", "        if False:\n")], "already-claimed"),
    "the submit before the local report": ([('"report", "write_report", "submit"]', '"report", "submit", "write_report"]')],
                                           "submitted-report"),
    "begin_step after the submit": ([("        began = ledger(s, effect)\n",
                                      '        early = step("oncall-submit", {"submit": s["report"]["submit"]})\n'
                                      "        began = ledger(s, effect)\n"),
                                     ('        answer = step("oncall-submit", {"submit": s["report"]["submit"]})\n',
                                      "        answer = early\n")], "submitted-report"),
    "no finish_step after a submit": ([('        finished = ledger(s, {"call": "finish_step",',
                                        '        finished = {"status": "ok"} or ledger(s, {"call": "finish_step",')],
                                      "submitted-report"),
    "finish_run before finish_step": ([('        finished = ledger(s, {"call": "finish_step",',
                                        '        ledger(s, {"call": "finish_run", "workflow_name": WORKFLOW, "run_status": "succeeded"})\n'
                                        '        finished = ledger(s, {"call": "finish_step",')], "submitted-report"),
    "a clean stop ends failed": ([('    return {"step": step_name, "status": o.get("status"), "outcome": o.get("outcome")}',
                                   '    return {"step": step_name, "status": "error" if o.get("continue") is False and o.get("status") in'
                                   ' ("ok", "empty") else o.get("status"), "outcome": o.get("outcome")}')], "driver-submit-in-progress"),
    "already_submitted ends failed": ([('            return stopped({"status": "ok", "continue": False, "outcome": "already_submitted"}, "run-ledger")',
                                        '            return {"end": {"step": "run-ledger", "status": "error", "outcome": "already_submitted"}}')],
                                      "driver-already-submitted"),
    "a node branches on verdict": ([('        r = s["report"]\n',
                                     '        r = s["report"]\n        if r["submit"].get("verdict") == "needs_person":\n'
                                     '            return stopped({"status": "ok", "continue": False, "outcome": "no_request"}, "investigation-report")\n')],
                                   "collector-gap"),
    "investigation-report without tool_data": ([('        return {"investigation": inv, "number_check": number_check}',
                                                 '        return {"investigation": {k: v for k, v in inv.items() if k != "tool_data"}'
                                                 ' if inv else inv, "number_check": number_check}')], "submitted-report"),
    # investigation-step's output has no number_check_input (morning-check-check-input makes it), so the other half of R4 that the
    # graph can break is the number check's own output, which investigation-report reads beside the investigation.
    "investigation-report without the number check": ([('"number_check": s.get("number_check"),', '"number_check": None,')],
                                                      "submitted-report"),
    "the bare execution id as run key": ([('    run_key = f"{ENGINE}:{thread_id}"', "    run_key = thread_id")], "submitted-report"),
    "the gate is not read": ([('        if (s.get("gate") or {}).get("continue") is True:', "        if True:")], "collector-gap"),
    "a stop before the claim sends finish_run": ([('        if not s.get("started"):', "        if False:")], SECOND_RUN),
    "a failed begin_step goes on": ([("        if began is None:\n", '        if began is None:\n'
                                      '            began = {"decision": "go", "attempts": 1}\n        if False:\n')],
                                    "driver-begin-step-fails"),
    "a declined submit keeps the key": ([('        elif (submitted or {}).get("outcome") in FREED_AFTER:', "        elif False:")],
                                        "driver-submit-declines"),
    "a dead submit frees the key": ([('        elif (submitted or {}).get("outcome") in FREED_AFTER:', "        elif True:")],
                                    "driver-submit-dies"),
    "the reference's run key prefix": ([('ENGINE = "langgraph"\n', 'ENGINE = "step-runner"\n')], "submitted-report"),
    "take_over_stale as True": ([('"take_over_stale": 1}', '"take_over_stale": True}')], "submitted-report"),
    "the stale limit as 900.0": ([("STALE_AFTER_SECONDS = 900\n", "STALE_AFTER_SECONDS = 900.0\n")], "submitted-report"),
    "a window stop ends with no finish_run": ([('            return stopped(output_of(answer), "oncall-window")\n        w = output_of(answer)\n',
                                                '            return {"run": {**s["run"], "outcome": (output_of(answer) or {}).get("outcome")},'
                                                ' "done": True}\n        w = output_of(answer)\n')], "driver-window-stop"),
    # The log of each record is the whole answer of the runner, so lite-to-gate reads the stop line (#210). The output alone has none.
    "the text of a failed log read is dropped": ([('"log": step("morning-check-read-collection-log", read)}',
                                                   '"log": (step("morning-check-read-collection-log", read) or {}).get("output")}')],
                                                 "driver-log-read-line"),
    # GW32: lite-to-gate gets the keyed logs of part 2a. The plant sends the old entry (collection_logs by collector) and no logs.
    "lite-to-gate gets the old entry form": ([('        mapped = output_of(step("morning-check-lite-to-gate", {**entry, "logs": logs}))',
                                               '        old = {r["row"]["collector"]: ((r["log"] or {}).get("output") or {}).get("collection_log") for r in logs}\n'
                                               '        mapped = output_of(step("morning-check-lite-to-gate", {**entry, "collection_logs": old}))')],
                                             "submitted-report"),
    # GW32: the record of check-input without `investigate`.
    "the check-input record leaves out investigate": ([('{"finding": t["check_finding"], "investigation": inv}',
                                                        '{"finding": {k: v for k, v in t["check_finding"].items() if k != "investigate"},'
                                                        ' "investigation": inv}')], "submitted-report"),
    # GW32: finish_run sends the old form, a word the graph chose, in place of {stop, report}.
    "finish_run sends run_status": ([('"stop": None if s.get("went_on") else end,\n                           "report": s.get("report_answer")})',
                                     '"run_status": oc.ledger_end(end["status"], end["outcome"])})')], "submitted-report"),
    "a failed local write goes on to the submit": ([('            return stopped(output_of(answer), "oncall-write-report")\n        return {"written": True}\n',
                                                     '            pass\n        return {"written": True}\n')], "driver-write-fails"),
    "the attempt of finish_step is always 1": ([('"attempt": began.get("attempts"),', '"attempt": 1,')], "driver-stale-takeover"),
    "a refused finish_run is read as ok": ([("        if ended is not None:\n", "        if True:\n")], "driver-finish-run-fails"),
    "a refused finish_step goes on": ([("        if finished is None:\n", "        if False:\n")], "driver-finish-step-fails"),
    "a failed start_run goes on": ([('        if started is None:\n            run["outcome"] = "ledger_failed"\n'
                                     '            return {"run": run, "done": True}\n', "        if started is None:\n            started = {}\n")],
                                   "driver-start-run-fails"),
    "already_succeeded sends finish_run": ([('            return {"run": run, "started": True, "done": True}\n',
                                             '            return {"run": run, "started": True, "end": {"run_status": "succeeded",'
                                             ' "outcome": "already_succeeded"}}\n')], "driver-already-succeeded"),
    "the thread check removed": ([("    bad_thread = thread_refused(a.thread)\n", "    bad_thread = None\n")], THREAD_CASE),
    # GW33 point 1: a run that goes through sends finish_run with stop null. The plant sends the stop of the submit, as before.
    "the success end sends the submit's stop": ([('"stop": None if s.get("went_on") else end,', '"stop": end,')], "submitted-report"),
    # GW33 point 4: the wiring keeps its own investigation check (status error, precondition or none) and skips the new step.
    "the wiring keeps its own investigation check": ([('            check = step("oncall-investigation-check", {"investigation": inv})\n'
                                                       '            if not mc.goes_on(check):\n'
                                                       '                return stopped(output_of(check), "oncall-investigation-check")\n',
                                                       '            if not mc.goes_on(answer) and (inv or {}).get("status") in ("error", "precondition", None):\n'
                                                       '                return stopped({"status": (inv or {}).get("status") or "error", "outcome": "investigation_failed"},'
                                                       ' "investigation-step")\n')], "driver-silent-investigation"),
    # GW33 point 3: a step with no output stops with the word step_failed, in place of the runner-made stop (outcome null).
    "a step with no output stops step_failed": ([('    o = o or {"status": "error", "outcome": None}\n',
                                                  '    o = o or {"status": "error", "outcome": "step_failed"}\n')], SUBMIT_504),
    "a timed-out submit is read as sent": ([('        if mc.goes_on(answer):\n            step_status = "finished"\n',
                                             '        if mc.goes_on(answer) or answer.get("exit_code", 0) is None:\n'
                                             '            step_status = "finished"\n')], SUBMIT_504),
}


# name -> ([(text of workflows/oncall.json, its planted text), ...], the case that must fail through the file). The on_false words
# that the file's stops rest on (GW34, #148 part 8a round 1): each pin is a case of the fixture that fails when the word changes.
FILE_PLANTS = {
    "file check_input with the default stop": ([('"id": "check_input", "step": "morning-check-check-input", "when": "investigation", "on_false": "go_on", ',
                                                  '"id": "check_input", "step": "morning-check-check-input", "when": "investigation", ')],
                                                "check-input-fails"),
    "file check_input with end": ([('"id": "check_input", "step": "morning-check-check-input", "when": "investigation", "on_false": "go_on"',
                                     '"id": "check_input", "step": "morning-check-check-input", "when": "investigation", "on_false": "end"')],
                                   "check-input-fails"),
    "file to_gate with go_on": ([('"id": "to_gate", "step": "morning-check-lite-to-gate", "on_false": "end"',
                                   '"id": "to_gate", "step": "morning-check-lite-to-gate", "on_false": "go_on"')], "to-gate-stops"),
    "file finding with go_on": ([('"id": "finding", "step": "investigation-request-to-finding", "on_false": "end"',
                                   '"id": "finding", "step": "investigation-request-to-finding", "on_false": "go_on"')], "finding-stops"),
}


def planted_file(name, folder):
    """A copy of workflows/oncall.json with the plant's text changes, each of which must match once; returns its path."""
    text = WORKFLOW_FILE.read_text(encoding="utf-8")
    for old, new in FILE_PLANTS[name][0]:
        if text.count(old) != 1:
            raise AssertionError(f"plant {name}: the text occurs {text.count(old)} times in workflows/oncall.json")
        text = text.replace(old, new)
    path = Path(folder) / "oncall.json"
    path.write_text(text, encoding="utf-8")
    return path


def planted(name):
    """A copy of the oncall module with the plant's text changes, each of which must match once."""
    path = LANGGRAPH / "oncall.py"
    text = path.read_text(encoding="utf-8")
    for old, new in PLANTS[name][0]:
        if text.count(old) != 1:
            raise AssertionError(f"plant {name}: the text occurs {text.count(old)} times in oncall.py")
        text = text.replace(old, new)
    module = types.ModuleType("oncall_planted")
    module.__file__ = str(path)
    exec(compile(text, str(path), "exec"), module.__dict__)
    return module


def main(argv):
    with tempfile.TemporaryDirectory() as folder:
        blocked = Path(folder) / "reports"
        blocked.write_text("a file where the report folder goes\n", encoding="utf-8")
        WRITE_BLOCKED["reports"] = str(blocked)
        return run_checks(argv)


def run_checks(argv):
    names = list(FIXTURE["cases"]) + list(DRIVER_CASES) + [THREAD_CASE, SUBMIT_504]
    flags = []
    if "--case" in argv:
        names = [argv[argv.index("--case") + 1]]
    if "--plants" in argv or "--plant" in argv:
        plants = [argv[argv.index("--plant") + 1]] if "--plant" in argv else list(PLANTS) + list(FILE_PLANTS)
        for name in plants:
            if name in FILE_PLANTS:
                with tempfile.TemporaryDirectory() as folder:
                    problem = check_file(FILE_PLANTS[name][1], FileFlow(planted_file(name, folder)))
                flags.append((f"plant {name}", problem is not None, f"{FILE_PLANTS[name][1]}, {problem}"))
                continue
            problem = check(PLANTS[name][1], planted(name))
            flags.append((f"plant {name}", problem is not None, f"{PLANTS[name][1]}, {problem}"))
    else:
        if sorted(FIXTURE["cases"]) != sorted([c.name for c in d.CASES] + [SECOND_RUN]):
            flags.append(("fixture cases", False, f"the fixture has {sorted(FIXTURE['cases'])}"))
        for name in names:
            problem = check(name)
            flags.append((f"case {name}", problem is None, problem or ""))
        if "--case" not in argv or argv[argv.index("--case") + 1] in file_cases():
            flow = FileFlow()  # the file passes the checker, or this raises
            for name in (file_cases() if "--case" not in argv else names):
                problem = check_file(name, flow)
                flags.append((f"file case {name}", problem is None, problem or ""))
    for name, ok, detail in flags:
        print(f"FLAG {name} {'PASS' if ok else 'FAIL'}" + (f" ({detail[:400]})" if detail else ""))
    failed = sum(1 for _, ok, _ in flags if not ok)
    print(f"TOTAL oncall parity: {len(flags) - failed} PASS, {failed} FAIL")
    return 1 if failed else 0


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
