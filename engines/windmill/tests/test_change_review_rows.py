"""The Windmill flow built from workflows/change-review.json, run against the change review rows (#147 part 9b, CR9).

    cd engines/windmill/tests && python test_change_review_rows.py

engines/windmill/workflow_flow.py builds the flow, and this file runs it here: the expressions and the branches in Node.js and the
scripts of engines/windmill/scripts in Python (flow_support.Walk), with the REAL steps through step_runner.run_step and the real
lite_call.py against a fresh replay of the night lab-change-1. Each case runs through the environment of the reference driver
(engines/change-review/tests/flow_driver.py, imported, never copied), with the built flow in place of the driver's run_flow, as
test_oncall_rows.py runs workflows/oncall.json. The walk's runner does for each step what the driver's `step` and `local_step` do:
the case's body edit, the recorded model answer of the case written before investigation-step (the driver's environment sets
ONCALL_MODEL_ROOT and LITE_REPLAY_NIGHT for the recorded model, CR8 item 3), step_runner.run_step for a runner step (its answer
handed over whatever the runner's HTTP status, as runner_step.py hands it over), and the claim step and the note step in this
process over the driver's LedgerStub. The flow's ledger step goes to that stub too, so the ledger calls are the row's `ledger` and
never its `calls`. The stub reads finish_run as the ledger step reads it, by ledger_step.pick_run_status from `stop` and `report`.

The rows are the 45 of engines/change-review/tests/parity.json: the cases of flow_driver.CASES and the second run of the night
after a first one (flow_driver.second_run_setup). The whole row is compared: the calls with step, body, answer and continue in order,
the notes, the run report, the ledger calls and answers, the outcome, the run status and the run key. The fixture holds a digest in
place of each long part, and a digest cannot read numbers by value, so the flow's row is compared with the driver's row of the case,
run here once (reference_row), whose compact form must be the fixture's row. These are the rules of the LangGraph test of the same
file (engines/langgraph/tests/test_change_review_file.py, which needs the LangGraph packages, so its rules are written here, not
imported):
- for_file: a body key whose value is null reads as equal to an absent key, in the body of each call and of each ledger call, and
  the driver's free-text `message` is not compared.
- engine_neutral: the one allowed difference is the engine prefix of the run key, `windmill:` here and the fixture's `n8n:`, and
  with it the `engine` of the run window body that makes the prefix (the driver sends none). It is applied to the flow's row only,
  from the literal `windmill`, in every text of the row, the notes and the run report too. A run key of the flow that is not
  `windmill:<execution_id>` is a difference of its own.
- The row's outcome is the last word of the run report's `outcomes` when the run started and finished, as the driver's.
- Each run gets an order check of the ledger calls against the steps: start_run once and before the first claim, finish_run
  once, last, right after the run report.
The Windmill rules of test_oncall_rows.py hold too: numbers are read by value (1 is 1.0, as the JavaScript of the flow has one
number type), a bool is not a number, and a Windmill job id has hyphens, which engine_run.py takes out of the execution id.

The case of ruling CR5 on #147 (`schedule`): one run from the schedule path, with the args of the schedule file
f/lab/change_review_hourly.schedule.json as its flow input, and the window_end of the night added for the replay. The run window
answer and the start_run body must hold scheduled_for at the start of the hour of the run and started_by `schedule`, and the rest
of the row must be the row of `noted`. schedule_file_problems checks that file as test_morning_check_flow.py checks the schedule of
the morning check: the hour of the file's trigger, switched off, the built flow of the file, and args that are inputs of that flow.
The args must hold change_log_collectors: without it the gate step reads the collectors of the morning check, and the row differs.

FILE_PLANTS are defects of the file, each a text change of a copy of workflows/change-review.json. The named case must fail through
the planted file, and its row must differ from the row of the file as it is. Standard library only, and the cases are skipped without
node.
"""

import copy
import json
import os
import re
import shutil
import subprocess
import sys
import tempfile
import traceback
import unittest
import uuid
from datetime import datetime, timezone

from flow_support import FLOW_DIR, JS_EVAL, ROOT, Stopped, Walk, decoded, inline_file, load, transforms

sys.path.insert(0, str(ROOT / "engines" / "change-review" / "tests"))
import flow_driver as d  # noqa: E402

BUILDER = load(ROOT / "engines" / "windmill" / "workflow_flow.py", "workflow_flow_for_change_review")
WORKFLOW_FILE = ROOT / "workflows" / "change-review.json"
FILE_TEXT = WORKFLOW_FILE.read_text(encoding="utf-8")
DOC = json.loads(FILE_TEXT)
FIXTURE = json.loads(d.PARITY.read_text(encoding="utf-8"))
SECOND_RUN = "second-run-already-reviewed"
SCHEDULE = "schedule"
SCHEDULE_FILE = ROOT / "engines" / "windmill" / "f" / "lab" / "change_review_hourly.schedule.json"
SCHEDULE_DOC = json.loads(SCHEDULE_FILE.read_text(encoding="utf-8"))
# The engine of the fixture's rows and the flow's, as literals: a run that uses the fixture's prefix differs.
REFERENCE_ENGINE, FLOW_ENGINE = FIXTURE["engine"], "windmill"
LOCAL_STEPS = d.LOCAL_STEPS
# A run key of the flow: <engine>:<execution id>, the id with no hyphen.
FLOW_RUN_KEY = re.compile(re.escape(FLOW_ENGINE) + r":[A-Za-z0-9]{1,40}")


def entries_of(doc):
    out = {}
    for entry in doc["parts"] + doc["report"]:
        out[entry["id"]] = entry
        for inner in entry.get("do") or []:
            out[inner["id"]] = inner
    return out


# Each entry id of the file -> the runner step name that the rows hold (the stop record names the entry, the rows the step).
STEP_OF = {eid: e["step"] for eid, e in entries_of(DOC).items() if "step" in e}


def engine_neutral(row):
    """The one place that normalizes the allowed difference, on the flow's row only: the run key prefix `windmill:` (plain and
    percent-encoded, as the two write steps put it in a file name) becomes the fixture's, for the run's own key and the first run's of
    the second-run case, and the run window body's `engine` of `windmill` is left out, as the driver sends none."""
    rule = re.compile(r"\b" + re.escape(FLOW_ENGINE) + r"(:|%3A)(?=<execution_id>|setuprun\b)")

    def walk(item):
        if isinstance(item, dict):
            item = {walk(k): walk(v) for k, v in item.items()}
            body = item.get("body")
            if item.get("step") == STEP_OF["window"] and isinstance(body, dict) and body.get("engine") == FLOW_ENGINE:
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


def is_number(value):
    return isinstance(value, (int, float)) and not isinstance(value, bool)


def first_difference(want, got, path="row", sides=("fixture", "flow")):
    """The path of the first difference of two values and both sides, or None. Numbers are read by value, any other type as is."""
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
    if is_number(want) and is_number(got):
        return None if want == got else f"{path}: {sides[0]} {want} {sides[1]} {got}"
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
    if finish and (finish[0] != len(seen) - 1 or seen[finish[0] - 1:finish[0]] != [STEP_OF["run_report"]]):
        return "finish_run not last, right after the run report"
    return None


def ledger_answer(ledger, body):
    """The ledger step's answer over the stub: its answer as the output, with `continue` as the ledger step gives it (true only for a
    decision that does work), or an error output for a ledger error."""
    try:
        answer = ledger.call(body)
    except d.LedgerError as e:
        return {"status": "error", "continue": False, "output": {"status": "error", "continue": False, "messages": [str(e)]},
                "exit_code": 1}
    goes_on = answer.get("status") == "ok" and answer.get("decision") not in ("already_done", "in_progress", "stale", "already_succeeded")
    return {"status": answer.get("status"), "continue": goes_on, "output": {**answer, "continue": goes_on}, "exit_code": 0}


def runner_names(body):
    """The ledger body with the stop's step as the runner step name that the rows hold."""
    stop = body.get("stop")
    if isinstance(stop, dict) and stop.get("step") in STEP_OF:
        return {**body, "stop": {**stop, "step": STEP_OF[stop["step"]]}}
    return body


def local_step(env, ledger, name, body):
    """The claim step and the note step in this process over the recording stub, wrapped as the runner wraps an answer (the
    driver's local_step)."""
    dies = name == "change-review-write-note" and env["kind"] == "note-dies"
    body = json.loads(json.dumps(body))
    with d.mock.patch.object(d.ledger_step, "sqlcmd_call", d.stub_in_place_of_sqlcmd(ledger, dies)):
        try:
            module = d.cr_claim if name == "change-review-claim" else d.cr_write_note
            out = module.run(body, d.cr.load_config(), note_dir=os.environ["CR_NOTE_DIR"], settings={})
        except d.StepDied:
            return {"output": None, "continue": False, "exit_code": 9}
    return {"output": out, "continue": out["continue"] is True, "exit_code": 0 if out["continue"] is True else 1}


def value_at(path, seen):
    """The value of a path of the file (an id and its fields, or $execution_id and $run_key) in the answers of the walk, or None."""
    fixed = {"$execution_id": "execution_id", "$run_key": "run_key"}
    if path in fixed:
        return (seen.get("engine_run") or {}).get(fixed[path])
    head, *fields = path.split(".")
    value = seen.get(head)
    for field in fields:
        value = value.get(field) if isinstance(value, dict) else None
    return value


class ChangeReviewWalk(Walk):
    """The built flow, walked with the real scripts. A runner step goes to step_runner.run_step with the case's environment (the
    ledger step to the stub), a Lite read to lite_call.py and the replay of the night. `calls` and `order` are those of
    flow_driver.run_flow, and `seen` keeps the answer of each module that ran, by id (a loop keeps its last item)."""

    def __init__(self, node, env, ledger, job_id, doc):
        super().__init__(node, env["url"])
        self.env, self.ledger, self.job_id, self.doc = env, ledger, job_id, doc
        self.calls, self.order, self.seen, self.stops, self.first_stops = [], [], {}, [], []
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
                # the job id of Windmill, with its hyphens: engine_run.py takes them out for the execution id. The flow reads
                # no resume link, so the base is a placeholder and no address.
                os.environ.update({"WM_ROOT_FLOW_JOB_ID": self.job_id, "WM_BASE_URL": "<windmill-url>/", "WM_WORKSPACE": "lab"})
            if file not in self.modules_of:
                self.modules_of[file] = load(FLOW_DIR / file, file[:-3] + "_change_review")
            script = self.modules_of[file]
            if file == "stop_record.py":
                # a stop that raises (a failure before start_run, a refused ledger call) is kept, as the record the script would make
                try:
                    out = script.main(**given)
                except RuntimeError:
                    self.stops.append(script.main(**{**given, "raise_when_failed": False}))
                    raise
                self.stops.append(out)
                return out
            out = script.main(**given)
            if file == "first_stop.py":
                self.first_stops.append(out)
            return out
        except (Stopped, RuntimeError) as problem:
            if isinstance(problem, Stopped) or "stopped the run" in str(problem):
                raise
            if m.get("continue_on_error") is True:
                return {"error": {"message": str(problem)}}
            raise

    def lite_read(self, given):
        answer = self.lite.main(given["tool"], given["arguments"], self.env["url"], d.TOKEN, 60,
                                **{k: given[k] for k in ("is_error_fails", "answer_only") if k in given})
        # GW36: the flow gets the tool's parsed answer, which is what the driver's call of Lite records.
        self.calls.append({"step": "lite:" + given["tool"], "body": copy.deepcopy(given["arguments"]), "answer": answer, "continue": None})
        self.order.append("lite:" + given["tool"])
        return answer

    def step(self, name, body):
        env = self.env
        if name == self.doc["ledger"]["step"]:
            self.order.append("ledger:" + str(body.get("call")))
            return ledger_answer(self.ledger, runner_names(copy.deepcopy(body)))
        edit = env["case"].body_edit
        if edit and edit[0] == name:
            body = edit[1](copy.deepcopy(body))
        if name == "investigation-step" and isinstance(body, dict) and isinstance(body.get("finding"), dict):
            # the recorded answer of the model for this finding (test data), written as the driver's step writes it
            env["models"].mkdir(parents=True, exist_ok=True)
            model = env["case"].model or d.KEPT
            (env["models"] / f"{body['finding']['id']}.json").write_text(json.dumps(model(body["finding"])), encoding="utf-8")
        if name in LOCAL_STEPS:
            doc = local_step(env, self.ledger, name, body)
        else:
            # a runner answer that is not 200 is handed over as runner_step.py hands it over: its output is null
            _, doc = d.step_runner.run_step(env["steps"][name], name, json.dumps(body).encode("utf-8"), d.ROOT,
                                            config_path=env["runner_config"])
        self.calls.append({"step": name, "body": copy.deepcopy(body), "answer": doc["output"], "continue": doc.get("continue")})
        self.order.append(name)
        return doc

    def run_end(self):
        """{outcome, run_status, run_key}, as the reference driver ends its row, from the answers of the walk."""
        seen, ledger = self.seen, self.doc["ledger"]
        run_key = value_at(ledger["run_key"], seen)
        if "run_stop" in seen:  # the run started and reached finish_run
            finish = seen.get("finish_run") or {}
            if finish.get("continue") is not True:
                return {"outcome": "ledger_failed", "run_status": None, "run_key": run_key}
            words = d.cr.output_of(seen.get(ledger["report"])).get("outcomes")
            stop = seen["run_stop"]["stop"]
            outcome = words[-1] if isinstance(words, list) and words else (stop or {}).get("outcome")
            return {"outcome": outcome, "run_status": (finish.get("output") or {}).get("run_status"), "run_key": run_key}
        if "start_run" in seen:
            # start_run answered something that is no start: already_succeeded ends the run with its decision as the outcome, and a
            # refused start_run fails it
            stopped = seen.get("start_run_stopped")
            return {"outcome": stopped["stopped"] if stopped else "ledger_failed", "run_status": None, "run_key": run_key}
        # a run that never started (GW37): the first stop of the stop and the report when the report ran, else the stop
        if self.first_stops:
            return {"outcome": (self.first_stops[-1]["stop"] or {}).get("outcome"), "run_status": None, "run_key": run_key}
        return {"outcome": self.stops[0]["stop"]["outcome"] if self.stops else None, "run_status": None, "run_key": run_key}


# The message of the stop that ended the last run of the flow, for the text of a problem.
ENDS = []


def run_flow(node, flow, doc, env, ledger, execution_id, flow_input, seen):
    """flow_driver.run_flow's place: one run of the built flow. `seen` gets the order of the run: each step and each ledger call
    by name, in the order they were made."""
    job_id = str(uuid.UUID(execution_id)) if re.fullmatch(r"[0-9a-f]{32}", execution_id) else execution_id
    walk = ChangeReviewWalk(node, env, ledger, job_id, doc)
    try:
        walk.modules(flow["value"]["modules"], {}, copy.deepcopy(flow_input))
    except (Stopped, RuntimeError) as problem:  # a stop that fails the run ends the job here, after finish_run when it started
        if not isinstance(problem, Stopped) and "stopped the run" not in str(problem):
            raise
        ENDS[:] = [str(problem)[:200]]
    seen[:] = walk.order
    ENDS[:] = ENDS or ["modules that ran: " + ", ".join(walk.seen)[-300:]]
    return {"calls": walk.calls, **walk.run_end()}


def flow_input_of(schedule=None):
    """The flow input of a run. A manual run gets the window_end of the night, as the driver passes it, and the collectors of a
    server's change log gate from the config (the driver's GATE_COLLECTORS), and no trigger, as the driver sends none. A run from
    a schedule gets the args of the schedule as they are, with the window_end of the night added: the replay is of that night,
    and a run of the schedule in Windmill reads the clock."""
    if schedule is not None:
        return {"window_end": d.lite_replay_as_of(), **schedule["args"]}
    return {"window_end": d.lite_replay_as_of(), "change_log_collectors": list(d.GATE_COLLECTORS)}


def play(node, case, flow=None, doc=None, schedule=None, **options):
    """One run of the case through the driver's play(), with the built flow in place of run_flow. Returns the row and the order of
    the run's steps and ledger calls."""
    flow, doc, seen = flow or FLOW, doc or DOC, []
    ENDS[:] = []
    options.setdefault("execution_id", uuid.uuid4().hex)  # a Windmill job id with its hyphens out
    reference = d.run_flow
    # play() and second_run_setup() call the module's run_flow, so the flow takes its place for this run only
    d.run_flow = lambda env, ledger, execution_id, plants=(), engine=None: run_flow(
        node, flow, doc, env, ledger, execution_id, flow_input_of(schedule), seen)
    try:
        return d.play(case, ledger=d.LedgerStub(), **options), seen
    finally:
        d.run_flow = reference


def case_named(name):
    return next(c for c in d.CASES if c.name == name)


def fixture_run(node, name, flow=None, doc=None):
    if name == SECOND_RUN:
        return play(node, d.CASES[0], flow, doc, after=lambda env, ledger: d.run_flow(env, ledger, "setuprun"))
    return play(node, case_named(name), flow, doc)


def compared(row):
    """The flow's row as it is compared: the engine prefix normalized, then for_file. It is not made compact (see reference_row)."""
    return for_file(engine_neutral(row))


# The driver's own row of each case, run once in this process (reference_row).
REFERENCE = {}


def reference_row(name):
    """The row of the case by the reference driver, run here, and None or why it is not the fixture's row. Its compact form must
    be the fixture's row, and the flow's row is compared with it whole. The fixture holds a digest in place of each long part, and
    a digest cannot read numbers by value: the JavaScript of the flow gives 300 for a 300.0 that a step put in its output, and a
    step that reads it gives 300 again, so the text of the part, and its digest, differ though every value is equal."""
    if name not in REFERENCE:
        row = d.play(d.CASES[0], after=d.second_run_setup) if name == SECOND_RUN else d.play(case_named(name))
        drift = first_difference(for_file(FIXTURE["cases"][name]), for_file(d.compact(row)), sides=("fixture", "driver"))
        REFERENCE[name] = (row, drift and f"the driver's row is not the fixture's: {drift}")
    return REFERENCE[name]


def check(node, name, flow=None, doc=None):
    """One case through the flow, compared with the driver's row of the fixture after for_file, and the order check. Returns
    (problem or None, the compared row or None)."""
    want, drift = reference_row(name)
    if drift:
        return drift, None
    try:
        got, seen = fixture_run(node, name, flow, doc)
    except Exception as e:  # a planted file may raise; the case then fails with the error
        return (f"the run raised {type(e).__name__}: {str(e)[:200]} at {traceback.format_exc().splitlines()[-3].strip()[:120]}",
                None)
    if got["run_key"] is not None and not FLOW_RUN_KEY.fullmatch(str(got["run_key"]).replace("<execution_id>", "x")):
        return f"the run key is {got['run_key']}, not {FLOW_ENGINE}:<execution_id>", compared(got)
    row = compared(got)
    found = first_difference(for_file(want), row, sides=("driver", "flow"))
    if found and ENDS:
        found += f" [the flow ended with: {ENDS[0]}]"
    return found or order_problem(seen), row


def hour_of(moment):
    return moment.replace(minute=0, second=0, microsecond=0).strftime("%Y-%m-%dT%H:%M:%SZ")


def schedule_problem(node, flow=None, doc=None, schedule=None):
    """CR5 on #147: one run from the schedule path, with the args of the schedule file (SCHEDULE_DOC, or the schedule given). The
    run window answer and the start_run body hold scheduled_for at the start of the hour of the run and started_by schedule, the run
    window got the trigger, and the rest of the row is the row of `noted`."""
    before = datetime.now(timezone.utc)
    try:
        got, seen = play(node, case_named("noted"), flow, doc, schedule=SCHEDULE_DOC if schedule is None else schedule)
    except Exception as e:
        return f"the run raised {type(e).__name__}: {str(e)[:200]}"
    after = datetime.now(timezone.utc)
    hours = {hour_of(before), hour_of(after)}
    window = next((c for c in got["calls"] if c["step"] == STEP_OF["window"]), None)
    start = next((c["call"] for c in got["ledger"] if c["call"].get("call") == "start_run"), None)
    if window is None or start is None:
        return f"no run window or no start_run: steps {seen}"
    answer = window["answer"] or {}
    if window["body"].get("trigger") != SCHEDULE:
        return f"the run window got the trigger {window['body'].get('trigger')!r}"
    for where, holder in (("the run window answer", answer), ("the start_run body", start)):
        if holder.get("started_by") != SCHEDULE:
            return f"{where} has started_by {holder.get('started_by')!r}"
        if holder.get("scheduled_for") not in hours:
            return f"{where} has scheduled_for {holder.get('scheduled_for')!r}, not the start of the hour {sorted(hours)}"
    # the rest is the row of a manual run: the trigger, scheduled_for and started_by as a manual run has them
    manual = copy.deepcopy(got)
    for c in manual["calls"]:
        if c["step"] == STEP_OF["window"]:
            c["body"].pop("trigger", None)
            c["answer"].update(scheduled_for=None, started_by="manual")
    for c in manual["ledger"]:
        if c["call"].get("call") == "start_run":
            c["call"].update(scheduled_for=None, started_by="manual")
    want, drift = reference_row("noted")
    return drift or first_difference(for_file(want), compared(manual), sides=("driver", "flow")) or order_problem(seen)


def schedule_file_problems(schedule=None, flow=None):
    """The schedule file of the change review flow, checked as test_morning_check_flow.py checks the schedule of the morning
    check. Each key of the args is an input of the built flow (the rule of PR 279 review L1), and the file is the trigger of the
    workflow file in Windmill's six fields (seconds first) in UTC, for the built flow of the file, switched off, with the trigger
    of a scheduled run and the collectors of the config of engines/change-review."""
    schedule = SCHEDULE_DOC if schedule is None else schedule
    inputs = (FLOW if flow is None else flow)["schema"]["properties"]
    problems = [f"the schedule sends {key!r}, which is not an input of the built flow"
                for key in schedule.get("args", {}) if key not in inputs]
    want = {"schedule": "0 " + DOC["trigger"]["schedule"], "timezone": "UTC",
            "script_path": "f/lab/" + DOC["workflow"].replace("-", "_"), "is_flow": True,
            "args": {"trigger": SCHEDULE, "change_log_collectors": list(d.GATE_COLLECTORS)}, "enabled": False}
    if schedule != want:
        problems.append(f"the schedule is {schedule} and not {want}")
    return problems


def schedule_with(**changes):
    """A copy of the schedule file with keys changed. An `args` change replaces the whole args."""
    return {**copy.deepcopy(SCHEDULE_DOC), **changes}


# name -> a planted copy of the schedule file. schedule_file_problems must find each one.
SCHEDULE_PLANTS = {
    "switched on": schedule_with(enabled=True),
    "at half past the hour": schedule_with(schedule="0 30 * * * *"),
    "in another time zone": schedule_with(timezone="Europe/Berlin"),
    "for the flow of the morning check": schedule_with(script_path="f/lab/morning_check"),
    "with no change_log_collectors": schedule_with(args={"trigger": SCHEDULE}),
    "with no trigger": schedule_with(args={"change_log_collectors": list(d.GATE_COLLECTORS)}),
    "with the collectors of the morning check": schedule_with(
        args={"trigger": SCHEDULE, "change_log_collectors": json.loads((ROOT / "engines" / "morning-check" / "config.json").read_text(
            encoding="utf-8"))["expected_collectors"]}),
}

# The plants of the schedule file whose run must also fail the CR5 case: the run that the schedule starts differs.
SCHEDULE_RUN_PLANTS = ("with no change_log_collectors", "with no trigger", "with the collectors of the morning check")


# name -> ([(text of workflows/change-review.json, its planted text), ...], the case that must fail through the planted file). The
# case `schedule` is the CR5 case (schedule_problem); every other name is a row of the fixture.
FILE_PLANTS = {
    # GW37: an hour with nothing to do writes no run report.
    "file report_before_start off": ([('"report_before_start": true', '"report_before_start": false')], "no-change"),
    # The agent steps run for a verdict that did not continue (CR5).
    "file investigation with no when": ([('{"id": "investigation", "step": "investigation-step", "when": "verdict", ',
                                          '{"id": "investigation", "step": "investigation-step", ')], "restart-inside-the-span"),
    # The note gets no agent after a continuing verdict.
    "file note with no agent": ([(', "investigation": "investigation.output", "number_check": "number_check.output"}', '}')],
                                "noted"),
    # The note step cannot end the claim (CR3).
    "file write_note with no ledger": ([(', "ledger_run_key": "window.output.ledger_run_key", "attempts": "claim.output.attempts"}', '}')],
                                       "noted"),
    # The samples are judged after a gate of step 8 failed.
    "file samples with no when": ([('{"id": "samples", "step": "change-samples", "when": "gates", ',
                                    '{"id": "samples", "step": "change-samples", ')], "current-gate-fails"),
    # A failed gate of step 8 ends the set with no could-not-check note.
    "file gates with the default stop": ([('"when": "reads", "on_false": "go_on", ', '"when": "reads", ')], "current-gate-fails"),
    # A claim that is held, already reviewed or already noted works the set.
    "file claim with go_on": ([('{"id": "claim", "step": "change-review-claim", "in"',
                                '{"id": "claim", "step": "change-review-claim", "on_false": "go_on", "in"')], SECOND_RUN),
    # A set that is not ready gets no could-not-check note.
    "file ready with the default stop": ([('{"id": "ready", "step": "change-review-ready", "on_false": "go_on", ',
                                           '{"id": "ready", "step": "change-review-ready", ')], "too-old"),
    # The gate of a server's change log stops the item (CR2b): change-candidates never reads the failed gate.
    "file gate with the default stop": ([('{"id": "gate", "step": "collection-health-gate", "on_false": "go_on", ',
                                          '{"id": "gate", "step": "collection-health-gate", ')], "changes-not-watched-gate"),
    # A lite-to-gate with no gate_input goes on, and the gate is called with no input.
    "file to_gate with go_on": ([('{"id": "to_gate", "step": "morning-check-lite-to-gate", "in"',
                                  '{"id": "to_gate", "step": "morning-check-lite-to-gate", "on_false": "go_on", "in"')],
                                "changes-not-watched-no-gate-input"),
    # A server list that failed stops the run before start_run with a failure, so no report and no ledger row (CR2c).
    "file listed with the default stop": ([('{"id": "listed", "step": "morning-check-list-servers", "on_false": "go_on", ',
                                            '{"id": "listed", "step": "morning-check-list-servers", ')], "server-list-failed"),
    # The server loop runs over the rows of each server by collector, not over the servers.
    "file the server loop over the rows": ([('"for_each": "listed.output.servers"', '"for_each": "listed.output.rows"')], "noted"),
    # The run key is the run window's ledger_run_key, <engine>:<execution_id> (GW3), never the bare execution id.
    "file the run key from the execution id": ([('"start_after": "plan", "run_key": "window.output.ledger_run_key"',
                                                 '"start_after": "plan", "run_key": "$execution_id"')], "noted"),
    # CR5: the run window gets no trigger, so a scheduled run reads as a manual one.
    "file window with no trigger": ([('"trigger": "$run.trigger", ', '')], SCHEDULE),
    # CR5: start_run gets no started_by (null, a manual run for the ledger).
    "file start_run with no started_by": ([(', "started_by": "window.output.started_by"', '')], SCHEDULE),
    # CR5: start_run gets no scheduled_for.
    "file start_run with no scheduled_for": ([('"scheduled_for": "window.output.scheduled_for", ', '')], SCHEDULE),
}


def planted_doc(name):
    """A copy of workflows/change-review.json with the plant's text changes, each of which must match once."""
    text = FILE_TEXT
    for old, new in FILE_PLANTS[name][0]:
        if text.count(old) != 1:
            raise AssertionError(f"plant {name}: the text occurs {text.count(old)} times in workflows/change-review.json")
        text = text.replace(old, new)
    return json.loads(text)


# The compared row of each case through the file as it is, kept for the plants (plant_problem).
FILE_ROWS = {}


def case_problem(node, case, flow=None, doc=None):
    """(problem or None, the compared row or None) of one named case of FILE_PLANTS."""
    if case == SCHEDULE:
        return schedule_problem(node, flow, doc), None
    return check(node, case, flow, doc)


def plant_problem(node, name):
    """None when the plant is caught: its case fails through the planted file, and the planted row differs from the row of the
    file as it is. Else why not."""
    case = FILE_PLANTS[name][1]
    doc = planted_doc(name)
    try:
        flow = BUILDER.build(doc)
    except ValueError as e:
        return f"the planted file does not build ({str(e)[:160]}), so the case cannot run it"
    planted, planted_row = case_problem(node, case, flow, doc)
    if planted is None:
        return f"{case} passes through the planted file"
    if case == SCHEDULE:
        return None
    if case not in FILE_ROWS:
        FILE_ROWS[case] = case_problem(node, case)[1]
    row = FILE_ROWS[case]
    if row is not None and planted_row is not None and first_difference(row, planted_row) is None:
        return f"{case} gives the same row through the planted file as through the file ({planted[:200]})"
    return None


FLOW = BUILDER.build(DOC)


@unittest.skipUnless(shutil.which("node"), "Node.js runs the expressions of the flow in these tests, and it is not on PATH")
class ChangeReviewRows(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.node = subprocess.Popen(["node", "-e", JS_EVAL], stdin=subprocess.PIPE, stdout=subprocess.PIPE, text=True, encoding="utf-8")

    @classmethod
    def tearDownClass(cls):
        cls.node.stdin.close()
        cls.node.wait(timeout=10)
        cls.node.stdout.close()

    def test_the_fixture_holds_the_cases_of_the_driver_and_the_second_run(self):
        self.assertEqual(sorted(FIXTURE["cases"]), sorted([c.name for c in d.CASES] + [SECOND_RUN]))
        self.assertEqual(len(FIXTURE["cases"]), 45)

    # One test method for each case of the fixture (test_the_case_<name>) and for each file plant (test_the_plant_<name>), made after
    # the class: a loop in one method put all 45 cases in a case of 156 s and the plants in one of 71 s. CI has no limit for one
    # method: tools/ci_select.py cuts a whole file at FILE_TIMEOUT_SECONDS (600 s), and the split keeps one slow method from
    # hiding which case is slow and lets a failure name its case (#320).

    def test_each_generated_method_runs_its_own_case_and_together_they_run_every_case_and_plant_once(self):
        # Review of PR 324 (#123): a late-bound name made all 45 methods run the last case and every other test stayed green, and a
        # dropped case left 44 methods and a fixture of 45. The methods run here with the case and the plant check swapped for a
        # recorder, so this costs no Node run, and each name that arrives is the name of the method.
        saved_rows = dict(FILE_ROWS)
        real = {"check": check, "plant_problem": plant_problem}
        try:
            for prefix, names, hook, answer in (("test_the_case_", FIXTURE["cases"], "check", (None, None)),
                                                ("test_the_plant_", FILE_PLANTS, "plant_problem", None)):
                seen = []
                globals()[hook] = lambda node, name, *rest, _seen=seen, _answer=answer: (_seen.append(name), _answer)[1]
                methods = sorted(m for m in dir(ChangeReviewRows) if m.startswith(prefix))
                for method in methods:
                    getattr(self, method)()
                self.assertEqual(sorted(seen), sorted(names), f"{prefix}: the methods did not run every name once")
                self.assertEqual(len(methods), len(names), prefix)
                for method, name in zip(methods, seen):  # seen is in the order the methods ran
                    self.assertEqual(method, prefix + re.sub(r"\W+", "_", name).strip("_"), "a method ran the case of another name")
        finally:
            globals().update(real)
            FILE_ROWS.clear()
            FILE_ROWS.update(saved_rows)

    def test_a_run_from_the_schedule_path_sends_scheduled_for_at_the_start_of_the_hour_and_started_by_schedule(self):
        self.assertIsNone(schedule_problem(self.node))

    def test_a_run_from_a_schedule_file_with_planted_args_fails_the_schedule_case(self):
        for name in SCHEDULE_RUN_PLANTS:
            with self.subTest(plant=name):
                self.assertIsNotNone(schedule_problem(self.node, schedule=SCHEDULE_PLANTS[name]))

    def test_a_run_that_never_started_writes_its_run_report_with_no_ledger_call(self):
        """GW37: a clean stop at plan runs the report part with no start_run and no finish_run; a failure there runs neither."""
        for name, report in (("no-change", True), ("no-server", True), ("too-recent", True), ("plan-dies", False)):
            with self.subTest(name):
                row, seen = fixture_run(self.node, name)
                self.assertEqual(row["ledger"], [])
                self.assertNotIn("ledger:start_run", seen)
                self.assertEqual(STEP_OF["run_report"] in seen, report)
                self.assertEqual(bool(row["run_report"]), report)


def case_test(name):
    def test(self):
        problem, FILE_ROWS[name] = check(self.node, name)
        self.assertIsNone(problem)
    return test


def plant_test(name):
    def test(self):
        self.assertIsNone(plant_problem(self.node, name))
    return test


def add_tests(prefix, names, make):
    for name in names:
        method = prefix + re.sub(r"\W+", "_", name).strip("_")
        assert not hasattr(ChangeReviewRows, method), f"two names make the test {method}"
        setattr(ChangeReviewRows, method, make(name))


add_tests("test_the_case_", FIXTURE["cases"], case_test)
add_tests("test_the_plant_", FILE_PLANTS, plant_test)


class ScheduleFile(unittest.TestCase):
    """The schedule file of the change review flow (#147 part 9b), with no run."""

    def test_the_schedule_file_starts_the_built_flow_every_hour_switched_off(self):
        self.assertEqual(schedule_file_problems(), [])

    def test_each_planted_schedule_file_fails_the_check(self):
        for name, planted in SCHEDULE_PLANTS.items():
            with self.subTest(plant=name):
                self.assertNotEqual(planted, SCHEDULE_DOC)
                self.assertNotEqual(schedule_file_problems(planted), [])

    def test_a_run_input_renamed_in_the_workflow_file_fails_the_schedule_check(self):
        # The rule of PR 279 review L1: a renamed run input leaves the schedule sending a key that the flow does not read.
        changes = (('"change_log_collectors"]', '"change_log_names"]'), ('"$run.change_log_collectors"', '"$run.change_log_names"'))
        text = FILE_TEXT
        for old, new in changes:
            self.assertEqual(text.count(old), 1, old)
            text = text.replace(old, new)
        problems = schedule_file_problems(flow=BUILDER.build(json.loads(text)))
        self.assertTrue(any("'change_log_collectors', which is not an input" in p for p in problems), problems)


class Rules(unittest.TestCase):
    """The rules of the comparison, each with a row that must differ."""

    def test_engine_neutral_takes_the_windmill_prefix_of_the_run_key_only(self):
        row = {"run_key": "windmill:<execution_id>", "notes": {"windmill%3A<execution_id>.md": "windmill:setuprun"},
               "calls": [{"step": STEP_OF["window"], "body": {"engine": "windmill", "window_end": "x"}}]}
        self.assertEqual(engine_neutral(row), {"run_key": "n8n:<execution_id>", "notes": {"n8n%3A<execution_id>.md": "n8n:setuprun"},
                                               "calls": [{"step": STEP_OF["window"], "body": {"window_end": "x"}}]})
        for other in ("langgraph:<execution_id>", "windmill:other", "awindmill:<execution_id>"):
            self.assertEqual(engine_neutral({"run_key": other}), {"run_key": other})

    def test_for_file_reads_a_null_body_key_as_absent_and_drops_the_message_only(self):
        want = {"calls": [{"step": "s", "body": {"a": 1}}], "ledger": [{"call": {"call": "start_run", "x": 2}}], "message": "m"}
        got = {"calls": [{"step": "s", "body": {"a": 1, "b": None}}], "ledger": [{"call": {"call": "start_run", "x": 2, "y": None}}]}
        self.assertIsNone(first_difference(for_file(want), for_file(got)))
        self.assertIsNotNone(first_difference(for_file(want), for_file({**got, "calls": [{"step": "s", "body": {"a": 1, "b": 0}}]})))

    def test_numbers_are_read_by_value_and_a_bool_is_no_number(self):
        self.assertIsNone(first_difference({"a": 1}, {"a": 1.0}))
        self.assertIsNotNone(first_difference({"a": 1}, {"a": True}))
        self.assertIsNotNone(first_difference({"a": 1}, {"a": 2}))

    def test_the_order_check_finds_a_ledger_call_out_of_its_place(self):
        good = ["window", "ledger:start_run", "change-review-claim", STEP_OF["run_report"], "ledger:finish_run"]
        self.assertIsNone(order_problem(good))
        self.assertIsNotNone(order_problem(["change-review-claim", "ledger:start_run", STEP_OF["run_report"], "ledger:finish_run"]))
        self.assertIsNotNone(order_problem(["ledger:start_run", "ledger:finish_run", STEP_OF["run_report"]]))
        self.assertIsNotNone(order_problem(good + ["ledger:finish_run"]))

    def test_every_plant_text_occurs_once_in_the_file(self):
        for name in FILE_PLANTS:
            with self.subTest(plant=name):
                self.assertNotEqual(planted_doc(name), DOC)


if __name__ == "__main__":
    unittest.main()
