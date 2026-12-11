"""The parity test of the LangGraph on-call run, case by case: workflows/oncall.json through engines/langgraph/interpreter.py.
The reference is the driver.

    python engines/langgraph/tests/test_oncall_parity.py [--case <name>] [--plants | --plant <name>]

Each case of engines/oncall/tests/parity.json runs through the environment of the reference driver
(engines/oncall/tests/flow_driver.py, imported, never copied: a fresh replay of lab-incident-1, the recorded model, the real steps
through step_runner.run_step) with one run of the file in place of the driver's run_flow. The test's runner does for each step
what the driver does (the model answer of the case is written before investigation-step, another agent claims between the pick
and the claim in already-claimed), and sends the run-ledger step to the driver's LedgerStub, so the ledger calls are recorded
under `ledger` and never under `calls`. The whole row is compared: the calls with step, body, answer and continue in order, the
file the submit wrote, the local .md and .json, the ledger calls and answers, the outcome, the run status and the run key.

The one allowed difference is the engine prefix of the run key: `langgraph:` here and `step-runner:` in the fixture (the amended R2
on #126). engine_neutral() is the one place that normalizes it, file names included: `step-runner:` on the reference side only and
the literal `langgraph:` on the file side only (never the interpreter's ENGINE), so a run that used the reference's prefix differs.
Values are compared with their types, so True is not 1 and 900.0 is not 900 (the ledger step refuses both). Like the n8n wiring
test, the
window answer of a run is recorded with the collection logs that the file's run sent to morning-check-lite-to-gate, because the
driver fills them into the dict that it recorded as that answer.

The shapes that no case of the fixture has (a start_run that fails or answers already_succeeded, a begin_step that answers
in_progress or already_done or fails, a stale submit key that is taken over, a finish_step or finish_run that fails, a log read that
fails, a local report that cannot be written, a window that stops on the claim answer, a submit that declines or dies) are cases that
run the same night through the driver's own run and through the file and compare the two whole rows: the driver is the reference
there, and parity.json is not changed. Each run also gets an order check of the ledger calls against the steps: start_run after the
claim, begin_step after the local report and before the submit, finish_step after it, finish_run last. Four cases run no driver:
thread-check (interpreter.main refuses a --thread that is not 1 to 40 letters and digits, before any step),
checkpoint-in-repo-oncall and checkpoint-in-repo-morning-check (#267: interpreter.main refuses a --checkpoints path that resolves
inside the repository, for workflows/oncall.json and for workflows/morning-check.json, with one stopped line, exit 1 and no file
made) and graph-submit-504 (the runner's 504 of oncall-submit, on which the driver raises).

FILE_PLANTS are defects of workflows/oncall.json (and CODE_PLANTS defects of interpreter.py and morning_check.py), each a text
change that is run in place of the file; the named case must fail. Every check prints `FLAG <name> PASS|FAIL` (no colon in a name: tools/ci_select.py counts
those lines), and the test exits 1 on any FAIL.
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
from contextlib import closing, redirect_stderr, redirect_stdout
from pathlib import Path

HERE = Path(__file__).resolve().parent
LANGGRAPH = HERE.parent
ROOT = LANGGRAPH.parents[1]
sys.path.insert(0, str(ROOT / "engines" / "oncall" / "tests"))
import flow_driver as d  # noqa: E402
sys.path.insert(0, str(LANGGRAPH))
import morning_check as mc  # noqa: E402

FIXTURE = json.loads(d.PARITY.read_text(encoding="utf-8"))
SECOND_RUN = "second-run-no-open-request"
REQUEST_ID = json.loads((d.NIGHT_DIR / "investigation.json").read_text(encoding="utf-8"))["request_id"]
# The engine prefixes of the run key, as literals: never the interpreter's ENGINE, so a run that uses the reference's prefix differs.
REFERENCE_ENGINE, GRAPH_ENGINE = "step-runner", "langgraph"


def engine_neutral(value, engine):
    """The one place that normalizes the engine prefix of the run key to `<engine>:`, in every string of the row, file names
    included, for one side only: REFERENCE_ENGINE on the fixture's and the driver's row, GRAPH_ENGINE on the file run's. A run key
    with no prefix, or with the other side's, keeps it, so it differs."""
    # The separator is kept (#123 C70.1): `langgraph%3A<id>` and `langgraph:<id>` are two run keys, so a row that writes the one where
    # the fixture has the other differs. The ledger step refuses `%` in a run key, so only the plain `:` is a key it takes.
    rule = re.compile(r"\b" + re.escape(engine) + r"(:|%3A)(?=<execution_id>|setup-run\b)")
    return json.loads(rule.sub(lambda m: "<engine>" + m.group(1), json.dumps(value)))


def ledger_answer(ledger, body, with_continue=False):
    """The run-ledger step's answer over the driver's LedgerStub: its answer as the output, or an error output for a ledger error."""
    try:
        answer = ledger.call(body)
    except d.LedgerError as e:
        return {"status": "error", "continue": False, "output": {"status": "error", "continue": False, "messages": [str(e)]},
                "exit_code": 1}
    if with_continue:  # the run-ledger step's output carries `continue`, which the interpreter reads (the stub's answer is the row)
        # continue as ledger_step.py gives it (#123 C83.2): start_run true only for started, restarted and resumed, begin_step true only
        # for `go` with an attempt number (action_of), finish_step and finish_run true when they answer ok. Any other decision, and an
        # unknown call, is false, so a stub answer that ledger_step would not call a go on does not read as one here.
        call, decision = body.get("call"), answer.get("decision")
        goes = {"start_run": decision in ("started", "restarted", "resumed"),
                "begin_step": decision == "go" and answer.get("attempts") is not None,
                "finish_step": True, "finish_run": True}.get(call, False)
        answer = {**answer, "continue": answer.get("status") == "ok" and goes}
    return {"status": answer.get("status"), "continue": answer.get("status") == "ok", "output": answer, "exit_code": 0}


def run_graph(env, ledger, execution_id, module, seen, timed_out=()):
    """flow_driver.run_flow's place: one run of the file `module` (a FileFlow). `seen` gets the order of the run:
    each step and each ledger call by name, in the order they were made. A step named in `timed_out` is held until the step
    runner kills it at its limit, and the graph gets the runner's 504 answer, as morning_check.Runner hands it over."""
    calls, order = [], []

    def step(name, body, tries=1):
        if name in timed_out:
            # the held step reads its whole body from stdin before it waits, as a step that takes its input does. On Linux the runner's
            # limit (proc.communicate with a timeout) kills a step that never reads its body too, whatever the size. On Windows a body
            # over the pipe's buffer (check-input's) that is never read leaves the runner's write blocked and no 504 comes, so the read
            # keeps this case the same on both (PR 329 L1; the Windows hang seen on the lab runner with a 70 KB body)
            held = {**env["steps"][name], "command": ["python", "-c", "import sys, threading; sys.stdin.buffer.read(); threading.Event().wait()"],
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
            body = module.runner_names(body)
            return ledger_answer(ledger, copy.deepcopy(body), True)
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
            graph.invoke(module.INITIAL, config, durability="sync")
        except mc.StepStopped as e:  # the interpreter ends a failure stop with a stopped line (exit 1)
            module.stopped_line = str(e)
        end = module.run_end(graph.get_state(config).values)
    seen[:] = order
    return {"calls": calls, **end}


def play(case, module=None, graph=True, ledger=None, timed_out=(), **options):
    """One run of the case through the driver's play(): with the file's run (`module`, a FileFlow) in place of run_flow, or the
    driver's own run (graph=False)."""
    seen = []
    if not graph:
        return d.play(case, ledger=ledger, **options), seen
    # the interpreter takes an execution id of letters and digits only (run_window.py)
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
    """One run of workflows/oncall.json through engines/langgraph/interpreter.py (#148 part 8a), with the build_graph, run_config
    and run_end that run_graph calls. The `$run` input is the config's settings."""
    LEDGER_STEP = "run-ledger"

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


def fixture_run(name, module):
    if name == SECOND_RUN:
        return play(d.CASES[0], module, after=lambda env, ledger: d.run_flow(env, ledger, "setuprun"))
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
    # #123 C83.3: the other two words of release_on (submit_refused, bad_input) free the claim, as submit_not_served does
    "driver-submit-refused": ("submitted-report", d.LedgerStub, {"refused_submit": True}),
    "driver-submit-bad-input": ("submitted-report", d.LedgerStub, {"declined_submit": "bad_input"}),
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
# --thread values that interpreter.main refuses (not 1 to 40 letters and digits: run_window.py's rule for the execution id of
# $run_key) and that it takes. U+017F and U+212A fold to s and k under re.IGNORECASE, so they must stay refused. An ISO
# timestamp, "a-b" and "a:b" are ids that the run key rule of the ledger step takes and the execution id rule refuses (PR 262
# round 1): a rule widened to `[A-Za-z0-9._:-]` takes them. "a_b" is letters, digits and an underscore only: a rule widened to
# `[A-Za-z0-9_]` takes it, and run_window.py's rule for the execution id refuses it (C92.1 of #123).
THREADS_REFUSED = ["", "poll 1", "poll/1", "a" * 41, "caf" + chr(0xE9), chr(0x17F), chr(0x212A), "poll\n1",
                   "2026-12-10T06:00:00Z", "a-b", "a:b", "a_b"]
THREADS_TAKEN = ["abc", "A1b2", "a" * 40]
THREAD_STOP = "--thread is the execution id"
# #123 C70.1: engine_neutral keeps the separator of the run key, so `langgraph%3A<id>` never compares equal to `step-runner:<id>`.
SEPARATOR_CASE = "prefix-separator"


def separator_problem():
    got = {"plain": engine_neutral({"run_key": "langgraph:<execution_id>"}, GRAPH_ENGINE),
           "encoded": engine_neutral({"run_key": "langgraph%3A<execution_id>"}, GRAPH_ENGINE)}
    want = {"plain": {"run_key": "<engine>:<execution_id>"}, "encoded": {"run_key": "<engine>%3A<execution_id>"}}
    return None if got == want else f"the prefix rule gave {got}, not {want}"


# #123 C83.2: the `continue` that ledger_answer reads onto a stub answer is the one ledger_step.py gives.
CONTINUE_CASE = "ledger-continue"
CONTINUE_ROWS = [("start_run", {"decision": "started"}, True), ("start_run", {"decision": "resumed"}, True),
                 ("start_run", {"decision": "already_succeeded"}, False), ("start_run", {"decision": "other"}, False),
                 ("begin_step", {"decision": "go", "attempts": 1}, True), ("begin_step", {"decision": "go"}, False),
                 ("begin_step", {"decision": "other", "attempts": 1}, False), ("begin_step", {"decision": "stale", "attempts": 1}, False),
                 ("finish_step", {"changed": 1}, True), ("finish_run", {"run_status": "failed"}, True), ("other_call", {}, False)]


def continue_problem():
    class Answering:
        def __init__(self, answer):
            self.answer = answer

        def call(self, body):
            return self.answer

    for call, more, want in CONTINUE_ROWS:
        got = ledger_answer(Answering({"status": "ok", **more}), {"call": call}, True)["output"]["continue"]
        if got is not want:
            return f"{call} {more} gave continue {got}, ledger_step.py gives {want}"
    return None


def thread_problem(module):
    """`interpreter.main` (`module`) on workflows/oncall.json refuses each thread of THREADS_REFUSED before any step: one stopped
    line that names --thread and exit 1 (a thread with a line break gets the link check's usage error and exit 2 first), with
    the runner and Lite at a port that nothing listens on, so a step that was called would stop the run with another word. It
    takes each of THREADS_TAKEN past that rule (the run then stops at the first step that gets no answer)."""
    token = os.environ.pop("LITE_MCP_TOKEN", None)
    try:
        with tempfile.TemporaryDirectory() as folder:
            key = Path(folder) / "key"
            key.write_text("test-key\n", encoding="utf-8")
            for i, thread in enumerate(THREADS_REFUSED + THREADS_TAKEN):
                out, err = io.StringIO(), io.StringIO()
                with redirect_stdout(out), redirect_stderr(err):
                    try:
                        code = module.main(["--workflow", str(WORKFLOW_FILE), "run", "--checkpoints", str(Path(folder) / f"checkpoints-{i}.sqlite"),
                                            "--thread", thread, "--lite-url", "http://127.0.0.1:9/", "--runner", "http://127.0.0.1:9",
                                            "--key-file", str(key)])
                    except SystemExit as e:
                        code = e.code
                lines = out.getvalue().splitlines()
                refused, shown = thread in THREADS_REFUSED, json.dumps(thread)[:40]
                said = any(THREAD_STOP in line for line in lines)
                if refused and code == 2:
                    if lines or "--resume-url" not in err.getvalue():
                        return f"thread {shown}: exit 2 that is not the link check's: {out.getvalue()[:160]} {err.getvalue()[-160:]}"
                elif refused and (code != 1 or len(lines) != 1 or not said):
                    return f"thread {shown} not refused: exit {code}, {len(lines)} lines: {out.getvalue()[:160]}"
                elif not refused and (said or code == 2):
                    return f"thread {shown} refused: exit {code}: {out.getvalue()[:160]} {err.getvalue()[-160:]}"
    finally:
        if token is not None:
            os.environ["LITE_MCP_TOKEN"] = token
    return None


# #267: the checkpoint file holds the claim answer (on-call) and the approver's token (morning-check), so a path inside the
# repository is refused for every workflow file. One case for each committed workflow file that interpreter.main takes.
MORNING_FILE = ROOT / "workflows" / "morning-check.json"
REPO_CASES = {"checkpoint-in-repo-oncall": WORKFLOW_FILE, "checkpoint-in-repo-morning-check": MORNING_FILE}
REPO_STOP = "outside the repository"


def repo_problem(module, workflow):
    """`interpreter.main` (`module`) on `workflow` with a --checkpoints path inside the repository (a plain one, ones that reach
    the same folder through `..`, one through `~` with HOME and USERPROFILE set to a folder of the repository, and one through
    a symlink outside it) prints one stopped line that says the file lives outside the repository, exits 1 and makes no file
    (no -wal or -shm either), with the runner and Lite at a port that nothing listens on. A path in a temporary folder is not
    refused with that line (the check does not refuse every path). Files that a run without the check made are removed."""
    token = os.environ.pop("LITE_MCP_TOKEN", None)
    saved_home = {name: os.environ.get(name) for name in ("HOME", "USERPROFILE")}
    saved_cwd = os.getcwd()
    stem = f"in-repo-{uuid.uuid4().hex}"
    # Each case: (label, the --checkpoints text, the file a run without the check would make, the working folder, HOME).
    # None for the working folder is the temporary folder of the run; None for HOME leaves it alone. #271: the paths that only
    # a resolve after `~` and symlinks refuses are the symlink (given below), the `~` one (a working folder outside the
    # repository, so the text is not inside it as written either) and the relative one that comes back in through `..`.
    inside = [
        ("plain", str(LANGGRAPH / f"{stem}-plain.sqlite"), LANGGRAPH / f"{stem}-plain.sqlite", None, None),
        ("dots", str(LANGGRAPH / "tests" / ".." / f"{stem}-dots.sqlite"), LANGGRAPH / f"{stem}-dots.sqlite", None, None),
        ("out-and-back", str(ROOT / ".." / ROOT.name / f"{stem}-back.sqlite"), ROOT / f"{stem}-back.sqlite", None, None),
        ("relative-out-and-back", f"../{ROOT.name}/{stem}-rel.sqlite", ROOT / f"{stem}-rel.sqlite", ROOT, None),
        ("tilde", f"~/{stem}-home.sqlite", LANGGRAPH / f"{stem}-home.sqlite", None, str(LANGGRAPH)),
    ]

    def made(real):
        return [p for p in real.parent.glob(real.name + "*")]

    def run(folder, text, cwd=None, home=None):
        out, err = io.StringIO(), io.StringIO()
        try:
            os.chdir(cwd or folder)
            for name in saved_home:
                if home is not None:
                    os.environ[name] = home
            with redirect_stdout(out), redirect_stderr(err):
                try:
                    code = module.main(["--workflow", str(workflow), "run", "--checkpoints", text, "--thread", "abc",
                                        "--lite-url", "http://127.0.0.1:9/", "--runner", "http://127.0.0.1:9",
                                        "--key-file", str(Path(folder) / "key")])
                except SystemExit as e:
                    code = e.code
        finally:
            os.chdir(saved_cwd)
            for name, value in saved_home.items():
                if value is None:
                    os.environ.pop(name, None)
                else:
                    os.environ[name] = value
        return code, out.getvalue().splitlines(), err.getvalue()
    try:
        with tempfile.TemporaryDirectory() as folder:
            (Path(folder) / "key").write_text("test-key\n", encoding="utf-8")
            # A link outside the repository to the folder of the engine inside it: the text is not inside the repository as
            # written. Where the runner cannot make a link (Windows without the right), the case is skipped with a SKIP line.
            link = Path(folder) / "link"
            try:
                os.symlink(LANGGRAPH, link, target_is_directory=True)
                inside.append(("symlink", str(link / f"{stem}-link.sqlite"), LANGGRAPH / f"{stem}-link.sqlite", None, None))
            except (OSError, NotImplementedError, AttributeError) as e:
                print(f"SKIP {workflow.name} symlink case: no symlink here ({type(e).__name__})")
            for label, text, real, cwd, home in inside:
                code, lines, err = run(folder, text, cwd, home)
                if code != 1 or len(lines) != 1 or REPO_STOP not in lines[0] or '"stopped"' not in lines[0]:
                    return f"{workflow.name} {label}: exit {code}, {len(lines)} lines: {' '.join(lines)[:160]} {err[-120:]}"
                if made(real):
                    return f"{workflow.name} {label}: a file was made: {[p.name for p in made(real)]}"
            code, lines, err = run(folder, str(Path(folder) / "outside.sqlite"))
            if any(REPO_STOP in line for line in lines):
                return f"{workflow.name}: a path in a temporary folder is refused as inside the repository: {' '.join(lines)[:160]}"
    finally:
        for _, _, real, _, _ in inside:
            for left in made(real):
                left.unlink()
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


def file_cases():
    return [n for n in list(FIXTURE["cases"]) + list(DRIVER_CASES) + [SUBMIT_504]]


def check_file(name, flow=None):
    """One case through the interpreter with workflows/oncall.json, compared with the reference's row (the driver's own run, or the
    fixture's) after for_file, and the order check. Returns a problem or None."""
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
    # #123 C83.3: each release_on word of the submit effect is pinned by a case that ends in it
    "file release_on without submit_refused": ([('"release_on": ["submit_refused", "submit_not_served", "bad_input"]',
                                                 '"release_on": ["submit_not_served", "bad_input"]')], "driver-submit-refused"),
    "file release_on without bad_input": ([('"release_on": ["submit_refused", "submit_not_served", "bad_input"]',
                                            '"release_on": ["submit_refused", "submit_not_served"]')], "driver-submit-bad-input"),
    "file release_on without submit_not_served": ([('"release_on": ["submit_refused", "submit_not_served", "bad_input"]',
                                                    '"release_on": ["submit_refused", "bad_input"]')], "driver-submit-declines"),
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


def main(argv):
    with tempfile.TemporaryDirectory() as folder:
        blocked = Path(folder) / "reports"
        blocked.write_text("a file where the report folder goes\n", encoding="utf-8")
        WRITE_BLOCKED["reports"] = str(blocked)
        return run_checks(argv)


# The plants of the code that remains: name -> (the file, its text, the planted text, the cases that must fail). Each text must
# match once. The thread rule is dropped (every thread is taken), or widened to the characters that the ledger step's run key
# rule takes (the ids that THREADS_REFUSED names after "poll\n1"), or the checkpoint check of morning_check.py is removed (the
# one check that interpreter.main reaches, #267), so no path is refused as inside the repository.
EXECUTION_RULE = 'EXECUTION_ID = re.compile(r"[A-Za-z0-9]{1,40}")'
INSIDE_RESOLVE = "Path(path).expanduser().resolve().relative_to(ROOT)"
CODE_PLANTS = {
    "the thread rule removed": ("interpreter.py", EXECUTION_RULE, 'EXECUTION_ID = re.compile(r".*")', [THREAD_CASE]),
    "the thread rule widened": ("interpreter.py", EXECUTION_RULE, 'EXECUTION_ID = re.compile(r"[A-Za-z0-9._:-]{1,40}")',
                                [THREAD_CASE]),
    "the thread rule widened by the underscore": ("interpreter.py", EXECUTION_RULE, 'EXECUTION_ID = re.compile(r"[A-Za-z0-9_]{1,40}")',
                                                  [THREAD_CASE]),
    "the checkpoint check removed": ("morning_check.py", "    if inside_repo(a.checkpoints):", "    if False:", list(REPO_CASES)),
    # #271: the compare after one of the two steps only, or of the path as written. No expanduser leaves `~` as a folder
    # name of the working folder (caught by `tilde`). No resolve leaves the relative path and the link as written, not under
    # the repository (caught by `relative-out-and-back`, and by `symlink` where a link can be made). Neither is caught by all.
    "the path resolved without ~": ("morning_check.py", INSIDE_RESOLVE, "Path(path).resolve().relative_to(ROOT)", list(REPO_CASES)),
    "the path expanded without a resolve": ("morning_check.py", INSIDE_RESOLVE, "Path(path).expanduser().relative_to(ROOT)",
                                            list(REPO_CASES)),
    "the path compared as written": ("morning_check.py", INSIDE_RESOLVE, "Path(path).relative_to(ROOT)", list(REPO_CASES)),
}


def planted_interpreter(plant):
    """A copy of interpreter.py, or of morning_check.py (interpreter.py is then run on the copy), with CODE_PLANTS[plant]'s
    text change; returns the interpreter module to run in place of the real one."""
    file, old, new, _ = CODE_PLANTS[plant]
    path = LANGGRAPH / file
    text = path.read_text(encoding="utf-8")
    if text.count(old) != 1:
        raise AssertionError(f"plant {plant}: the text occurs {text.count(old)} times in {file}")
    planted = text.replace(old, new)
    if file == "morning_check.py":
        mc_copy = types.ModuleType("morning_check_planted")
        mc_copy.__file__ = str(path)
        sys.modules["morning_check_planted"] = mc_copy
        exec(compile(planted, str(path), "exec"), mc_copy.__dict__)
        path, planted = LANGGRAPH / "interpreter.py", (LANGGRAPH / "interpreter.py").read_text(encoding="utf-8")
        real = sys.modules["morning_check"]
        sys.modules["morning_check"] = mc_copy  # `import morning_check as mc` in the copy of interpreter.py reads the planted one
    module = types.ModuleType("interpreter_planted")
    module.__file__ = str(path)
    try:
        exec(compile(planted, str(path), "exec"), module.__dict__)
    finally:
        if file == "morning_check.py":
            sys.modules["morning_check"] = real
    return module


def run_checks(argv):
    import interpreter
    names = list(FIXTURE["cases"]) + list(DRIVER_CASES) + [SUBMIT_504, THREAD_CASE, SEPARATOR_CASE, CONTINUE_CASE] + list(REPO_CASES)
    flags = []
    if "--case" in argv:
        names = [argv[argv.index("--case") + 1]]
    if "--plants" in argv or "--plant" in argv:
        plants = [argv[argv.index("--plant") + 1]] if "--plant" in argv else list(FILE_PLANTS) + list(CODE_PLANTS)
        for name in plants:
            if name in CODE_PLANTS:
                module = planted_interpreter(name)
                problems = {case: thread_problem(module) if case == THREAD_CASE else repo_problem(module, REPO_CASES[case])
                            for case in CODE_PLANTS[name][3]}
                caught = all(problem is not None for problem in problems.values())
                flags.append((f"plant {name}", caught, f"{', '.join(problems)}, {json.dumps(problems)[:300]}"))
                continue
            with tempfile.TemporaryDirectory() as folder:
                problem = check_file(FILE_PLANTS[name][1], FileFlow(planted_file(name, folder)))
            flags.append((f"plant {name}", problem is not None, f"{FILE_PLANTS[name][1]}, {problem}"))
    else:
        if sorted(FIXTURE["cases"]) != sorted([c.name for c in d.CASES] + [SECOND_RUN]):
            flags.append(("fixture cases", False, f"the fixture has {sorted(FIXTURE['cases'])}"))
        flow = FileFlow()  # the file passes the checker, or this raises
        for name in names:
            if name == SEPARATOR_CASE:
                problem = separator_problem()
            elif name == CONTINUE_CASE:
                problem = continue_problem()
            elif name == THREAD_CASE:
                problem = thread_problem(interpreter)
            elif name in REPO_CASES:
                problem = repo_problem(interpreter, REPO_CASES[name])
            else:
                problem = check_file(name, flow)
            flags.append((f"case {name}", problem is None, problem or ""))
    for name, ok, detail in flags:
        print(f"FLAG {name} {'PASS' if ok else 'FAIL'}" + (f" ({detail[:400]})" if detail else ""))
    failed = sum(1 for _, ok, _ in flags if not ok)
    print(f"TOTAL oncall parity: {len(flags) - failed} PASS, {failed} FAIL")
    return 1 if failed else 0


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
