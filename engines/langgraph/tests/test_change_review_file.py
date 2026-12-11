"""The change review flow as a workflow file (#147 part 9b, CR9): workflows/change-review.json through engines/langgraph/interpreter.py,
case by case against engines/change-review/tests/parity.json.

    python engines/langgraph/tests/test_change_review_file.py [--case <name>] [--plants | --plant <name>]

Each case of engines/change-review/tests/parity.json (the cases of flow_driver.CASES and the second run of the night after a first
one, flow_driver.second_run_setup) runs through the environment of the reference driver (engines/change-review/tests/flow_driver.py,
imported, never copied: a fresh replay of lab-change-1, the recorded model, the real steps through step_runner.run_step) with one run
of the interpreter in place of the driver's run_flow, as test_oncall_parity.py runs workflows/oncall.json. The test's runner does for
each step what the driver's `step` and `local_step` do: the case's body edit, step_runner.run_step for a runner step (its answer handed
over whatever the runner's HTTP status, as LangGraph's Runner hands it), the claim step and the note step in this process over the
stub, and the recorded model answer of the case written before investigation-step. The file's ledger step goes to the driver's
LedgerStub, so the ledger calls are the row's `ledger` and never its `calls`.

The file is the driver's FLOW with the trigger (test_change_review_flow.py, TheFlowTable, holds the two equal), so this test checks
the interpreter's rules against the driver's, not the table.

The ledger is FileLedger: the driver's LedgerStub with finish_run read as the ledger step reads it, from `stop` and `report` (part 3
of #148, the form a file's flow sends) by ledger_step.pick_run_status. The call is recorded as it was sent.

The whole row is compared, made compact as the fixture is: the calls with step, body, answer and continue in order, the notes, the run
report, the ledger calls and answers, the outcome, the run status and the run key. The two rules of the comparison, for_file: a body key
whose value is null reads as equal to an absent key (a path to a step that was skipped leaves its key out, and each step reads an
absent key as null), in the body of each call and of each ledger call, and the driver's free-text `message` is not compared. The
one allowed difference is the engine prefix of the run key: `langgraph:` here and `n8n:` in the fixture (its `engine`), and with it
the `engine` of the run window body that makes the prefix (the driver sends none, so the run window takes n8n). engine_neutral() is
the one place that normalizes it, on the interpreter's row only and from the literal `langgraph` (never the interpreter's ENGINE), before
the row is made compact, because the notes and the run report hold the run key inside their digests. A run key of the interpreter that
does not start `langgraph:` is a difference of its own.

The row's outcome is the driver's rule (engines/change-review/README.md): the last word of the run report's `outcomes` when the run
started and finish_run was answered, else the stop's outcome, and ledger_failed for a start_run or a finish_run that the ledger
refused. Each run also gets an order check of the ledger calls against the steps: start_run once and before the first claim,
finish_run once, last, right after the run report.

The schedule path (CR5 on #147), which the driver has not: the noted night through the file with trigger schedule in the request, as
the outside scheduler writes it. The run window answers started_by schedule and scheduled_for the start of the hour of the run's
clock, and start_run sends both.

The attempts of each set in the state (CR7): the noted night through the file, and the `sets` of the interpreter's final state hold the
claim's answer with the attempts that it gave, equal to the claim's own answer and to the attempts that the note step got.

FILE_PLANTS are defects of the file, each a text change of workflows/change-review.json run in place of the file. The named case must
fail through the planted file, and its row must differ from the row of the file as it is. Every check prints `FLAG <name> PASS|FAIL`
(no colon in a name: tools/ci_select.py counts those lines), and the test exits 1 on any FAIL.
"""
import copy
import hashlib
import json
import re
import sys
import tempfile
import traceback
import uuid
from contextlib import closing
from datetime import datetime, timezone
from pathlib import Path

HERE = Path(__file__).resolve().parent
ROOT = HERE.parents[2]
LANGGRAPH = ROOT / "engines" / "langgraph"
sys.path.insert(0, str(ROOT / "engines" / "change-review" / "tests"))
import flow_driver as d  # noqa: E402
sys.path.insert(0, str(LANGGRAPH))
import morning_check as mc  # noqa: E402

FIXTURE = json.loads(d.PARITY.read_text(encoding="utf-8"))
SECOND_RUN = "second-run-already-reviewed"
WORKFLOW_FILE = ROOT / "workflows" / "change-review.json"
# The engine of the fixture's rows, and the interpreter's, as literals: never the interpreter's ENGINE, so a run that uses the
# fixture's prefix differs.
REFERENCE_ENGINE, GRAPH_ENGINE = FIXTURE["engine"], "langgraph"


def engine_neutral(row):
    """The one place that normalizes the allowed difference, on the interpreter's row only: the run key prefix `langgraph:` (plain and
    percent-encoded, as the two write steps put it in a file name) becomes the fixture's, for the run's own key and the first run's of
    the second-run case, and the run window body's `engine` of `langgraph` is left out, as the driver sends none."""
    rule = re.compile(r"\b" + re.escape(GRAPH_ENGINE) + r"(:|%3A)(?=<execution_id>|setuprun\b)")

    def walk(item):
        if isinstance(item, dict):
            item = {walk(k): walk(v) for k, v in item.items()}
            body = item.get("body")
            if item.get("step") == "change-review-run-window" and isinstance(body, dict) and body.get("engine") == GRAPH_ENGINE:
                item["body"] = {k: v for k, v in body.items() if k != "engine"}
            return item
        if isinstance(item, list):
            return [walk(v) for v in item]
        if isinstance(item, str):
            return rule.sub(lambda m: REFERENCE_ENGINE + m.group(1), item)
        return item
    return walk(row)


def without_nulls(body):
    return {k: v for k, v in body.items() if v is not None} if isinstance(body, dict) else body


def for_file(row):
    """A row as the file's run is compared: no `message` (the driver's text of a refused ledger call), and a body key whose value is
    null read as an absent key, in the body of each call and of each ledger call."""
    row = copy.deepcopy(row)
    row.pop("message", None)
    for call in row.get("calls") or []:
        call["body"] = without_nulls(call["body"])
    for entry in row.get("ledger") or []:
        entry["call"] = without_nulls(entry["call"])
    return row


class FileLedger(d.LedgerStub):
    """The driver's LedgerStub with finish_run read as the ledger step reads it: the word from `stop` and `report` by
    ledger_step.pick_run_status (the form a file's flow sends), or the old form's run_status as given."""

    def do_finish_run(self, body):
        if any(k in body for k in d.ledger_step.NEW_FORM_FIELDS):
            try:
                word = d.ledger_step.pick_run_status(body, body.get("workflow_name", "morning-check"))[0]
            except ValueError as e:
                raise d.LedgerError("50000 " + str(e))
            body = {**body, "run_status": word}
        return super().do_finish_run(body)


def ledger_answer(ledger, body):
    """The ledger step's answer over the stub: its answer as the output, with `continue` as the ledger step gives it (true only for a
    decision that does work), or an error output for a ledger error."""
    try:
        answer = ledger.call(body)
    except d.LedgerError as e:
        return {"status": "error", "continue": False, "output": {"status": "error", "continue": False, "messages": [str(e)]},
                "exit_code": 1}
    answer = {**answer, "continue": answer.get("status") == "ok" and answer.get("decision") not in (
        "already_done", "in_progress", "stale", "already_succeeded")}
    return {"status": answer.get("status"), "continue": answer.get("status") == "ok", "output": answer, "exit_code": 0}


def local_step(env, ledger, name, body):
    """The claim step and the note step in this process over the recording stub, wrapped as the runner wraps an answer (the
    driver's local_step)."""
    dies = name == "change-review-write-note" and env["kind"] == "note-dies"
    body = json.loads(json.dumps(body))
    with d.mock.patch.object(d.ledger_step, "sqlcmd_call", d.stub_in_place_of_sqlcmd(ledger, dies)):
        try:
            module = d.cr_claim if name == "change-review-claim" else d.cr_write_note
            out = module.run(body, d.cr.load_config(), note_dir=d.os.environ["CR_NOTE_DIR"], settings={})
        except d.StepDied:
            return {"output": None, "continue": False, "exit_code": 9}
    return {"output": out, "continue": out["continue"] is True, "exit_code": 0 if out["continue"] is True else 1}


class FileFlow:
    """One run of workflows/change-review.json through engines/langgraph/interpreter.py: build_graph, run_config and run_end, as
    FileFlow of test_oncall_parity.py. The `$run` input is the window_end of the night, as the driver passes it, and the collectors of
    a server's change log gate from the config (GW12, GW31 on #148: a setting comes from the file's input), which the driver holds as
    GATE_COLLECTORS. `request` is added to the request of the run (the schedule case's trigger)."""

    def __init__(self, path=WORKFLOW_FILE, request=None):
        import interpreter
        self.interpreter = interpreter
        data, self.doc, refused = interpreter.checked(path)
        if refused:
            raise AssertionError(refused)
        self.sha = hashlib.sha256(data).hexdigest()
        self.LEDGER_STEP = self.doc["ledger"]["step"]
        # Each entry id -> the runner step name that the rows hold (the interpreter's stop record names the entry, the driver's the
        # step), as STEP_OF in test_oncall_parity.py, read from the file itself.
        self.STEP_OF = {e["id"]: e["step"] for e in d.entries_of(self.doc).values() if "step" in e}
        self.INITIAL = {"request": {"window_end": d.lite_replay_as_of(),
                                    "change_log_collectors": d.cr.load_config()["change_log_collectors"], **(request or {})}}
        self.thread = self.stopped_line = self.ledger = self.values = None

    def build_graph(self, step, lite, thread_id):
        self.thread, self.stopped_line = thread_id, None
        return self.interpreter.build_from(self.doc, self.sha, self.interpreter.MAX_BODY_BYTES)(step, lite, thread_id)

    @staticmethod
    def run_config(thread_id):
        return {"configurable": {"thread_id": thread_id}}

    def runner_names(self, body):
        """The ledger body with the stop's step as the runner step name that the rows hold."""
        stop = body.get("stop")
        if isinstance(stop, dict) and stop.get("step") in self.STEP_OF:
            return {**body, "stop": {**stop, "step": self.STEP_OF[stop["step"]]}}
        return body

    def run_key_of(self, values):
        """The value of the file's ledger.run_key in the final state, or None when the path gives nothing."""
        head, *fields = self.doc["ledger"]["run_key"].split(".")
        value = values.get(head)
        for f in fields:
            value = value.get(f) if isinstance(value, dict) else None
        return value

    def run_end(self, values):
        """{outcome, run_status, run_key} of the final state, by the driver's rule: the last word of the run report's `outcomes` after
        a finish_run the ledger answered (else the stop's outcome), the stop's outcome for a run that never started, and ledger_failed
        for a start_run or a finish_run the ledger refused. The run status is the word the ledger recorded at finish_run."""
        stop, finished = values.get("stop"), values.get("_finish")
        run_key = self.run_key_of(values)
        if not values.get("_started"):
            outcome = stop.get("outcome") if stop else "ledger_failed"  # no stop and no start: start_run was refused
        elif finished is None:
            outcome = "ledger_failed"  # finish_run was refused
        else:
            words = ((values.get("run_report") or {}).get("output") or {}).get("outcomes")
            outcome = words[-1] if isinstance(words, list) and words else (stop.get("outcome") if stop else None)
        run_status = self.ledger.runs.get(run_key) if finished is not None and self.ledger is not None else None
        return {"outcome": outcome, "run_status": run_status, "run_key": run_key}


def run_graph(env, ledger, execution_id, flow, seen):
    """flow_driver.run_flow's place: one run of the file through the interpreter. `seen` gets the order of the run: each step and each
    ledger call by name, in the order they were made."""
    calls, order = [], []
    flow.ledger = ledger

    def step(name, body, tries=1):
        edit = env["case"].body_edit
        if edit and edit[0] == name:
            body = edit[1](copy.deepcopy(body))
        if name == flow.LEDGER_STEP:
            order.append("ledger:" + str(body.get("call")))
            return ledger_answer(ledger, flow.runner_names(copy.deepcopy(body)))
        if name == "investigation-step" and isinstance(body, dict) and isinstance(body.get("finding"), dict):
            # The recorded answer of the model for this finding (test data), written as the driver's step writes it.
            env["models"].mkdir(parents=True, exist_ok=True)
            model = env["case"].model or d.KEPT
            (env["models"] / f"{body['finding']['id']}.json").write_text(json.dumps(model(body["finding"])), encoding="utf-8")
        if name in d.LOCAL_STEPS:
            doc = local_step(env, ledger, name, body)
        else:
            # A runner answer that is not 200 is handed over: the interpreter takes its `output` (null), as the driver's step does.
            _, doc = d.step_runner.run_step(env["steps"][name], name, json.dumps(body).encode("utf-8"), d.ROOT,
                                            config_path=env["runner_config"])
        calls.append({"step": name, "body": copy.deepcopy(body), "answer": doc["output"], "continue": doc.get("continue")})
        order.append(name)
        return doc

    def lite(tool, arguments):
        answer = d.lite_call(env, tool, arguments)
        calls.append({"step": "lite:" + tool, "body": copy.deepcopy(arguments), "answer": answer, "continue": None})
        order.append("lite:" + tool)
        return answer

    conn = mc.checkpoint_file(str(Path(env["tmp"]) / f"checkpoints-{execution_id}.sqlite"), "run")
    with closing(conn):
        graph = flow.build_graph(step, lite, execution_id).compile(checkpointer=mc.WrittenLastSaver(conn))
        config = flow.run_config(execution_id)
        try:
            graph.invoke(flow.INITIAL, config, durability="sync")
        except mc.StepStopped as e:  # the interpreter ends a failure stop with a stopped line (exit 1)
            flow.stopped_line = str(e)
        flow.values = graph.get_state(config).values  # the final state, for the attempts check
        end = flow.run_end(flow.values)
    seen[:] = order
    return {"calls": calls, **end}


def play(case, flow, **options):
    """One run of the case through the driver's play(), with the file's run in place of run_flow."""
    seen = []
    options.setdefault("execution_id", uuid.uuid4().hex)  # the interpreter takes an execution id of letters and digits only
    reference = d.run_flow
    # play() and second_run_setup() call the module's run_flow, so the file's run takes its place for this run only (no
    # unittest.mock here: tools/ci_select.py reads an import of unittest as a unittest file).
    d.run_flow = lambda env, ledger, execution_id, plants=(), engine=None: run_graph(env, ledger, execution_id, flow, seen)
    try:
        return d.play(case, ledger=FileLedger(), **options), seen
    finally:
        d.run_flow = reference


def case_named(name):
    return next(c for c in d.CASES if c.name == name)


def fixture_run(name, flow):
    if name == SECOND_RUN:
        return play(d.CASES[0], flow, after=d.second_run_setup)
    return play(case_named(name), flow)


def first_difference(want, got, path="row", sides=("fixture", "file run")):
    """The path of the first difference of two values and both sides, or None. `sides` names the two."""
    if isinstance(want, dict) and isinstance(got, dict):
        for k in sorted(set(want) | set(got)):
            if k not in got or k not in want:
                return f"{path}.{k}: only in the {sides[0] if k in want else sides[1]}"
            found = first_difference(want[k], got[k], f"{path}.{k}", sides)
            if found:
                return found
        return None
    if isinstance(want, list) and isinstance(got, list):
        for i, (a, b) in enumerate(zip(want, got)):
            found = first_difference(a, b, f"{path}[{i}]", sides)
            if found:
                return found
        if len(want) != len(got):
            return f"{path}: {len(want)} items in the {sides[0]}, {len(got)} from the {sides[1]}"
        return None
    if type(want) is not type(got) or want != got:
        return f"{path}: {sides[0]} {json.dumps(want)[:160]} {sides[1]} {json.dumps(got)[:160]}"
    return None


def order_problem(seen):
    """The first ledger call out of its place among the steps, or None."""
    def at(name):
        return [i for i, n in enumerate(seen) if n == name]
    start, finish, claim = at("ledger:start_run"), at("ledger:finish_run"), at("change-review-claim")
    if len(start) > 1 or len(finish) > 1:
        return f"start_run {len(start)} times, finish_run {len(finish)} times"
    if start and claim and start[0] > claim[0]:
        return "start_run after a claim"
    if finish and (finish[0] != len(seen) - 1 or seen[finish[0] - 1:finish[0]] != ["change-review-write-run-report"]):
        return "finish_run not last, right after the run report"
    return None


def compared(row):
    """The file run's row as it is compared with the fixture: the engine prefix normalized, made compact, then for_file."""
    return for_file(d.compact(engine_neutral(row)))


def check_file(name, flow):
    """One case through the interpreter with the file, compared with the fixture's row after for_file. Returns (problem or None, the
    compared row or None)."""
    try:
        got, seen = fixture_run(name, flow)
    except Exception as e:  # a planted file may raise; the case then fails with the error
        return (f"the run raised {type(e).__name__}: {str(e)[:200]} at {traceback.format_exc().splitlines()[-3].strip()[:120]}",
                None)
    if got["run_key"] is not None and not str(got["run_key"]).startswith(GRAPH_ENGINE + ":"):
        return f"the run key is {got['run_key']}, not {GRAPH_ENGINE}:<execution_id>", compared(got)
    row = compared(got)
    found = first_difference(for_file(FIXTURE["cases"][name]), row)
    if found and flow.stopped_line:
        found += f" [stopped line: {flow.stopped_line[:200]}]"
    return found or order_problem(seen), row


def schedule_problem():
    """CR5: the noted night through the file with trigger schedule in the request. The problem, or None."""
    before = datetime.now(timezone.utc)
    row, seen = play(d.CASES[0], FileFlow(request={"trigger": "schedule"}))
    after = datetime.now(timezone.utc)
    hours = {when.strftime("%Y-%m-%dT%H:00:00Z") for when in (before, after)}
    window = next(c for c in row["calls"] if c["step"] == "change-review-run-window")
    answer = window["answer"] or {}
    started = [(c["call"].get("started_by"), c["call"].get("scheduled_for")) for c in row["ledger"] if c["call"]["call"] == "start_run"]
    if window["body"].get("trigger") != "schedule":
        return f"the run window body has trigger {window['body'].get('trigger')}"
    if answer.get("started_by") != "schedule" or answer.get("scheduled_for") not in hours:
        return f"the run window answered started_by {answer.get('started_by')} scheduled_for {answer.get('scheduled_for')}, not in {sorted(hours)}"
    if started != [("schedule", answer["scheduled_for"])]:
        return f"start_run sent (started_by, scheduled_for) {started}"
    if (row["outcome"], row["run_status"]) != ("noted", "succeeded"):
        return f"the run ended {row['outcome']} {row['run_status']}"
    if not str(row["run_key"]).startswith(GRAPH_ENGINE + ":"):
        return f"the run key is {row['run_key']}, not {GRAPH_ENGINE}:<execution_id>"
    return order_problem(seen)


def attempts_problem(flow):
    """CR7: the noted night through the file; the `sets` of the interpreter's final state hold, for each claimed set, the claim's
    answer with its attempts, equal to what the claim answered and to what the note step got. The problem, or None."""
    row, _ = play(d.CASES[0], flow)
    records = (flow.values or {}).get("sets")
    claimed = [(c["body"]["change_key"], (c["answer"] or {}).get("attempts")) for c in row["calls"] if c["step"] == "change-review-claim"]
    noted = [(c["body"]["change_key"], c["body"].get("attempts")) for c in row["calls"] if c["step"] == "change-review-write-note"]
    if not isinstance(records, list) or not records:
        return f"the final state has no sets: {json.dumps(records)[:200]}"
    kept = [(r["set"]["set"]["change_key"], ((r.get("claim") or {}).get("output") or {}).get("attempts"))
            for r in records if r.get("claim") is not None]
    if any(attempts is None for _, attempts in kept):
        return f"the final state's claimed sets have no attempts: {json.dumps(kept)[:200]}"
    if claimed != [(next(c["body"]["change_key"] for c in FIXTURE["cases"]["noted"]["calls"] if c["step"] == "change-review-claim"), 1)] \
            or kept != claimed or noted != claimed:
        return f"attempts: claim {claimed}, note step {noted}, final state {kept}"
    return None


# name -> ([(text of workflows/change-review.json, its planted text), ...], the case that must fail through the planted file). Most
# are the driver's FLOW plants (flow_driver.flow_of) written as text changes of the file.
FILE_PLANTS = {
    # The gate of a server's change log goes on (CR2b): change-candidates reads the failed gate and stops changes_not_watched.
    "file gate with the default stop": ([('{"id": "gate", "step": "collection-health-gate", "on_false": "go_on", ',
                                          '{"id": "gate", "step": "collection-health-gate", ')], "changes-not-watched-gate"),
    # A lite-to-gate with no gate_input ends the server, and no gate is called.
    "file to_gate with go_on": ([('{"id": "to_gate", "step": "morning-check-lite-to-gate", "in"',
                                  '{"id": "to_gate", "step": "morning-check-lite-to-gate", "on_false": "go_on", "in"')],
                                "changes-not-watched-no-gate-input"),
    # A server list that failed goes to the plan, which starts the run so that the ledger holds the failure (CR2c).
    "file listed with the default stop": ([('{"id": "listed", "step": "morning-check-list-servers", "on_false": "go_on", ',
                                            '{"id": "listed", "step": "morning-check-list-servers", ')], "server-list-failed"),
    # The server loop runs over the servers, not over the rows of each server by collector.
    "file the server loop over the rows": ([('"for_each": "listed.output.servers"', '"for_each": "listed.output.rows"')], "noted"),
    # The run key is the run window's ledger_run_key, <engine>:<execution_id> (GW3), never the bare execution id.
    "file the run key from the execution id": ([('"start_after": "plan", "run_key": "window.output.ledger_run_key"',
                                                 '"start_after": "plan", "run_key": "$execution_id"')], "noted"),
    # An hour with nothing to do keeps its run report and sends no ledger row (GW37).
    "file report_before_start false": ([('"report_before_start": true', '"report_before_start": false')], "no-change"),
    # start_run after the plan, not for every hour after the run window (CR2). start_after must stop by default, so the run
    # window loses its on_false end, as the driver's plant start_run_first does.
    "file start_after window": ([('"start_after": "plan"', '"start_after": "window"'),
                                 ('"step": "change-review-run-window", "on_false": "end", ', '"step": "change-review-run-window", ')],
                                "no-change"),
    # A claim that is already noted ends the set (CR4).
    "file claim with go_on": ([('{"id": "claim", "step": "change-review-claim", "in"',
                                '{"id": "claim", "step": "change-review-claim", "on_false": "go_on", "in"')], SECOND_RUN),
    # A set that is not ready still gets its could-not-check note.
    "file ready with the default stop": ([('{"id": "ready", "step": "change-review-ready", "on_false": "go_on", ',
                                           '{"id": "ready", "step": "change-review-ready", ')], "too-old"),
    # A failed gate of step 8 still gets its could-not-check note (CR5 of the issue's rulings).
    "file gates with the default stop": ([('{"id": "gates", "step": "change-review-gates", "when": "reads", "on_false": "go_on", ',
                                           '{"id": "gates", "step": "change-review-gates", "when": "reads", ')], "current-gate-fails"),
    # The samples are judged only after both gates of step 8 went on.
    "file samples with no when": ([('{"id": "samples", "step": "change-samples", "when": "gates", ',
                                    '{"id": "samples", "step": "change-samples", ')], "current-gate-fails"),
    # The note keeps the agent's text after a verdict that went on.
    "file note with no investigation": ([('"verdict": "verdict.output", "investigation": "investigation.output", ',
                                          '"verdict": "verdict.output", ')], "noted"),
    # The note step ends the claim, so it needs the claim's attempts (CR3).
    "file write_note with no attempts": ([(', "attempts": "claim.output.attempts"', '')], "noted"),
    # The run report reads the set loop's records.
    "file run_report with no sets": ([(', "plan": "plan", "sets": "sets"', ', "plan": "plan"')], "noted"),
}


def planted_file(name, folder):
    """A copy of workflows/change-review.json with the plant's text changes, each of which must match once; returns its path."""
    text = WORKFLOW_FILE.read_text(encoding="utf-8")
    for old, new in FILE_PLANTS[name][0]:
        if text.count(old) != 1:
            raise AssertionError(f"plant {name}: the text occurs {text.count(old)} times in workflows/change-review.json")
        text = text.replace(old, new)
    path = Path(folder) / "change-review.json"
    path.write_text(text, encoding="utf-8")
    return path


def plant_problem(name, flow):
    """(None, what the plant moved) when the plant is caught: its case fails through the planted file, and the planted row differs
    from the row of the file as it is. Else (why not, None). A planted file that the checker or the interpreter refuses is caught too,
    with the refusal as what moved."""
    case = FILE_PLANTS[name][1]
    with tempfile.TemporaryDirectory() as folder:
        try:
            planted_flow = FileFlow(planted_file(name, folder))
        except AssertionError as e:
            if str(e).startswith(f"plant {name}:"):
                return str(e), None
            return None, f"the planted file is refused: {str(e)[:200]}"
        planted, planted_row = check_file(case, planted_flow)
    if planted is None:
        return f"{case} passes through the planted file", None
    _, row = check_file(case, flow)
    moved = (first_difference(row, planted_row, sides=("file", "planted file")) if row is not None and planted_row is not None
             else planted)
    if moved is None:
        return f"{case} gives the same row through the planted file as through the file ({planted[:200]})", None
    return None, moved


def main(argv):
    names = list(FIXTURE["cases"])
    flags = []
    if "--case" in argv:
        names = [argv[argv.index("--case") + 1]]
    flow = FileFlow()  # the file passes the checker, or this raises
    if "--plants" in argv or "--plant" in argv:
        for name in [argv[argv.index("--plant") + 1]] if "--plant" in argv else list(FILE_PLANTS):
            problem, moved = plant_problem(name, flow)
            flags.append((f"plant {name}", problem is None, f"{FILE_PLANTS[name][1]}, {problem or 'caught: ' + moved}"))
    else:
        if sorted(FIXTURE["cases"]) != sorted([c.name for c in d.CASES] + [SECOND_RUN]):
            flags.append(("fixture cases", False, f"the fixture has {sorted(FIXTURE['cases'])}"))
        for name in names:
            problem, _ = check_file(name, flow)
            flags.append((f"file case {name}", problem is None, problem or ""))
        if "--case" not in argv:
            problem = schedule_problem()
            flags.append(("schedule noted", problem is None,
                          problem or "trigger schedule, started_by schedule and scheduled_for to start_run"))
            problem = attempts_problem(flow)
            flags.append(("state attempts", problem is None,
                          problem or "each claimed set of the final state holds the attempts of its claim"))
    for name, ok, detail in flags:
        print(f"FLAG {name} {'PASS' if ok else 'FAIL'}" + (f" ({detail[:400]})" if detail else ""))
    failed = sum(1 for _, ok, _ in flags if not ok)
    print(f"TOTAL change review file: {len(flags) - failed} PASS, {failed} FAIL")
    return 1 if failed else 0


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
