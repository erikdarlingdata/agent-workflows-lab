"""A reference driver of the change review flow, as test code (#147 sections 2 and 6, #191, #193, CR9 part 9a).

The driver runs FLOW, a table in the shape of a workflow file (components/workflow-spec, schema 1), with the rules of
engines/langgraph/interpreter.py. It is the reference for workflows/change-review.json: parity.json holds its rows. The order is:

* window (the run window, on_false end), list (the Lite tool list_servers) and listed (the server list, on_false go_on). A server
  list that failed (a status that is not ok or empty) is a failure stop before any server is read (CR2c): the plan sends start_run,
  and a start_run that the ledger refuses there ends the run ledger_failed with no run report and no finish_run (C66.1 of #123).
* The server loop over listed.output.servers as srv: changes (the change reads), to_gate (the gate input of the `server_config`
  log), gate (collection-health-gate, on_false go_on) and candidates (change-candidates, with the gate's whole output).
* plan (change-review-plan): the flat list of sets, each server's word, and whether the run needs a ledger row (CR2, CR2b,
  CR2c). It is ledger.start_after, so start_run follows it, and only when the plan goes on.
* The set loop over plan.output.sets as set: claim (begin_step, CR3 and CR4), ready (change-review-ready, on_false go_on), reads
  (read-samples, when ready), gates (change-review-gates, when reads, on_false go_on), samples (change-samples, when gates),
  significance (when samples), verdict (change-verdict, on_false go_on), investigation (investigation-step, when verdict, on_false
  go_on), check_input (when investigation, on_false go_on), number_check (when check_input, on_false go_on), note (change-note) and
  write_note (the note file and finish_step).
* run_report (the run report, the `report` part), then finish_run with {stop, report} as the interpreter sends it.

The rules are the interpreter's. Every body is built from the entry's `in`: a path or a constant per key, one level deep. A path
that gives nothing leaves its key out, and an id that did not run gives null. A `when` runs an entry only when that id's answer
went on. A stop ends the item of a loop, never the loop, and an entry of a loop never stops the run. A stop before start_run ends
the run. With ledger.report_before_start (GW37 on #148, and GW37a: status ok only) a stop with status ok and the default on_false
there runs the report part first, with no start_run and no finish_run. A stop after start_run goes to the report part and then to
finish_run, and a stop with on_false end goes to finish_run alone. A record of a loop is {as: the item, each inner id: its answer or
null}. The answer of a step is the runner's whole answer, the one engines read by path. The guard of `call` checks that each body is
the one that the entry's `in` builds, and the row's `unbuilt` lists the keys of any body that is not.

What the driver stands in for:

* Lite is a replay of lab-change-1 (engines/lite-replay), one fresh replay for each run, with the night folder changed by the case.
  The replay serves the gate windows of read-samples from the night's log (log_windows).
* The ledger is a recording stub (LedgerStub), the one of the on-call driver. finish_run is read as the ledger step reads it, by
  ledger_step.pick_run_status from `stop` and `report`. The claim step and the note step call the ledger themselves, so they run in
  this process with ledger_step.sqlcmd_call over the stub, wrapped as the runner wraps an answer.
* The model of the agent steps is the recorded Claude CLI of engines/lite-replay, as the on-call driver runs it
  (engines/oncall/tests/model_wrapper.py as it is): the answer of each case is test data written before investigation-step.
* The steps are the entries of steps-no-server.json. The run report step runs through write_run_report_to.py, and the note step in
  this process, so that no file lands under reports/.

The row's outcome is the last word of the run report's `outcomes` when the run started and finish_run was answered ok. Else it is
the stop's outcome, ledger_failed for a start_run or a finish_run that the ledger refused, and already_succeeded for a run key that
already ended succeeded. The run status is the word that the ledger answered for finish_run.

`plants` is a set of names for the defective copies of single rules that test_change_review_flow.py runs: a change of FLOW, a rule of
the run (ROUTER_PLANTS), or a host step with one rule planted (tests/planted_step.py, run in place of the step's command).
"""
import copy
import hashlib
import json
import os
import re
import shutil
import sys
import tempfile
import threading
import uuid
from contextlib import contextmanager
from pathlib import Path
from unittest import mock

HERE = Path(__file__).resolve().parent
CHANGE_REVIEW = HERE.parent
ROOT = CHANGE_REVIEW.parent.parent
sys.path.insert(0, str(CHANGE_REVIEW))
sys.path.insert(0, str(HERE))
sys.path.insert(0, str(ROOT / "engines" / "lite-replay"))
sys.path.insert(0, str(ROOT / "engines" / "step-runner"))
import cr_common as cr  # noqa: E402
import cr_claim  # noqa: E402
import cr_ledger  # noqa: E402
import cr_write_note  # noqa: E402
import ledger_step  # noqa: E402  (engines/morning-check, which cr_common puts on the path)
import claude_cli  # noqa: E402
import lite_replay  # noqa: E402
import planted_step  # noqa: E402
import step_runner  # noqa: E402

NIGHT = "lab-change-1"
NIGHT_DIR = ROOT / "engines" / "lite-replay" / "nights" / NIGHT
TOKEN = "change-review-test-token"
WORKFLOW = cr_ledger.WORKFLOW
STEPS_FILE = ROOT / "engines" / "step-runner" / "steps-no-server.json"
PARITY = HERE / "parity.json"
GATE_COLLECTORS = cr.load_config()["change_log_collectors"]  # the `$run` input change_log_collectors (GW12 on #148)
LOCAL_STEPS = ("change-review-claim", "change-review-write-note")
CLEAN = ("ok", "empty")
MISSING = object()
START_RUN = "start_run"  # the step of the stop that an already_succeeded start_run makes, as the interpreter names it

# The flow in the shape of a workflow file (schema 1). The ids are the keys of the state and of the records of the loops: the plan
# reads the server loop's records by the ids changes, to_gate, gate and candidates, and the run report reads the set loop's by the
# ids claim and write_note (engines/change-review/README.md, "File shape").
FLOW = {
    "schema": 1,
    "workflow": WORKFLOW,
    "input": ["window_end", "trigger", "change_log_collectors"],
    "ledger": {"step": "morning-check-run-ledger", "start_after": "plan", "run_key": "window.output.ledger_run_key",
               "scheduled_for": "window.output.scheduled_for", "started_by": "window.output.started_by", "report": "run_report",
               "report_before_start": True},
    "parts": [
        {"id": "window", "step": "change-review-run-window", "on_false": "end",
         "in": {"window_end": "$run.window_end", "trigger": "$run.trigger", "execution_id": "$execution_id", "engine": "$engine"}},
        {"id": "list", "tool": "list_servers"},
        {"id": "listed", "step": "morning-check-list-servers", "on_false": "go_on", "in": {"list": "list"}},
        {"id": "servers", "for_each": "listed.output.servers", "as": "srv", "when": "listed", "do": [
            {"id": "changes", "step": "change-review-read-changes",
             "in": {"server": "srv.server", "as_of": "window.output.as_of", "window_hours": "window.output.window_hours"}},
            {"id": "to_gate", "step": "morning-check-lite-to-gate",
             "in": {"server": "srv.server", "window_end": "window.output.as_of", "window_hours": "window.output.window_hours",
                    "collectors": "$run.change_log_collectors", "collection_logs": "changes.output.collection_logs",
                    "schedules": "changes.output.schedules"}},
            {"id": "gate", "step": "collection-health-gate", "on_false": "go_on", "in": "to_gate.output.gate_input"},
            {"id": "candidates", "step": "change-candidates",
             "in": {"server": "srv.server", "as_of": "window.output.as_of", "window_hours": "window.output.window_hours",
                    "gate": "gate.output", "answers": "changes.output.answers"}},
        ]},
        {"id": "plan", "step": "change-review-plan", "in": {"listed": "listed", "servers": "servers"}},
        {"id": "sets", "for_each": "plan.output.sets", "as": "set", "do": [
            {"id": "claim", "step": "change-review-claim",
             "in": {"server": "set.server", "change_key": "set.set.change_key", "ledger_run_key": "window.output.ledger_run_key"}},
            {"id": "ready", "step": "change-review-ready", "on_false": "go_on", "in": {"set": "set.set"}},
            {"id": "reads", "step": "change-review-read-samples", "when": "ready",
             "in": {"server": "set.server", "as_of": "window.output.as_of", "window_hours": "window.output.window_hours",
                    "windows": "set.set.windows"}},
            {"id": "gates", "step": "change-review-gates", "when": "reads", "on_false": "go_on",
             "in": {"gate_entries": "reads.output.gate_entries"}},
            {"id": "samples", "step": "change-samples", "when": "gates",
             "in": {"windows": "set.set.windows", "answers": "reads.output.answers"}},
            {"id": "significance", "step": "change-review-significance", "when": "samples", "in": {"metrics": "samples.output.metrics"}},
            {"id": "verdict", "step": "change-verdict", "on_false": "go_on",
             "in": {"server": "set.server", "as_of": "window.output.as_of", "set": "set.set", "gates": "gates.output.gates",
                    "server_start": "reads.output.server_start", "samples": "samples.output",
                    "results": "significance.output.results"}},
            {"id": "investigation", "step": "investigation-step", "when": "verdict", "on_false": "go_on",
             "in": {"finding": "verdict.output.finding"}},
            {"id": "check_input", "step": "morning-check-check-input", "when": "investigation", "on_false": "go_on",
             "in": {"finding": "verdict.output.check_finding", "investigation": "investigation.output"}},
            {"id": "number_check", "step": "number-check", "when": "check_input", "on_false": "go_on",
             "in": "check_input.output.number_check_input"},
            {"id": "note", "step": "change-note",
             "in": {"server": "set.server", "as_of": "window.output.as_of", "set": "set.set", "gates": "gates.output.gates",
                    "verdict": "verdict.output", "investigation": "investigation.output", "number_check": "number_check.output"}},
            {"id": "write_note", "step": "change-review-write-note",
             "in": {"server": "set.server", "change_key": "set.set.change_key", "note": "note.output.note",
                    "markdown": "note.output.markdown", "ledger_run_key": "window.output.ledger_run_key",
                    "attempts": "claim.output.attempts"}},
        ]},
    ],
    "report": [
        {"id": "run_report", "step": "change-review-write-run-report",
         "in": {"run_key": "window.output.ledger_run_key", "as_of": "window.output.as_of", "plan": "plan", "sets": "sets"}},
    ],
}


def entries_of(flow):
    """Every entry of the flow by id, the entries of the loops included."""
    out = {}
    for entry in flow["parts"] + flow["report"]:
        out[entry["id"]] = entry
        for inner in entry.get("do") or []:
            out[inner["id"]] = inner
    return out


def flow_of(plants):
    """FLOW with the plants that are changes of the file (FLOW_PLANTS), each one change of the table."""
    flow = copy.deepcopy(FLOW)
    entry = entries_of(flow)
    if "agent_for_no_continue" in plants:
        del entry["investigation"]["when"]  # the agent steps run for a verdict that did not continue (CR5)
    if "agent_dropped" in plants:
        for key in ("investigation", "number_check"):
            del entry["note"]["in"][key]  # the note gets no agent after a continuing verdict
    if "number_check_skipped" in plants:
        sets = next(e for e in flow["parts"] if e["id"] == "sets")
        sets["do"] = [e for e in sets["do"] if e["id"] not in ("check_input", "number_check")]
        entry["note"]["in"]["number_check"] = {"value": {"status": "ok", "continue": True, "unsupported": []}}
    if "note_without_ledger" in plants:
        for key in ("ledger_run_key", "attempts"):
            del entry["write_note"]["in"][key]  # the note step cannot end the claim (CR3)
    if "gate_ignored" in plants:
        del entry["samples"]["when"]  # the samples are judged after a gate of step 8 failed
    if "gate_stops" in plants:
        del entry["gates"]["on_false"]  # a failed gate of step 8 ends the set with no could-not-check note
    if "claim_goes_on" in plants:
        entry["claim"]["on_false"] = "go_on"  # a claim that is held, already reviewed or already noted works the set
    if "ready_stops" in plants:
        del entry["ready"]["on_false"]  # a set that is not ready gets no could-not-check note
    if "start_run_first" in plants:
        del entry["window"]["on_false"]  # start_after must stop by default (interpreter.checked)
        flow["ledger"]["start_after"] = "window"  # start_run for every hour, before the plan (CR2)
    if "report_before_start_off" in plants:
        flow["ledger"]["report_before_start"] = False  # an hour with nothing to do writes no run report (GW37)
    if "bare_run_key" in plants:
        text = json.dumps(flow).replace('"window.output.ledger_run_key"', '"$execution_id"')  # the run key is not <engine>:<id> (GW3)
        flow = json.loads(text)
    return flow


# The plants of FLOW (flow_of), of the rules of the run (run_flow) and of the ledger step (held_ends_incomplete). The plants of the
# host steps are planted_step.PLANTS.
FLOW_PLANTS = ("agent_for_no_continue", "agent_dropped", "number_check_skipped", "note_without_ledger", "gate_ignored", "gate_stops",
               "claim_goes_on", "ready_stops", "start_run_first", "report_before_start_off", "bare_run_key")
ROUTER_PLANTS = ("finish_run_refusal_ignored", "failed_start_run_goes_on", "already_succeeded_fails", "success_end_always",
                 "held_ends_incomplete", "gate_of_for_candidates", "stop_ends_the_loop", "server_stop_ends_the_loop",
                 "report_for_a_failed_plan")


class LedgerError(Exception):
    """An error of a ledger procedure, with its number."""


class LedgerStub:
    """A recording stand-in for the run ledger, with the decisions of components/run-ledger/README.md: start_run (started, restarted,
    resumed, already_succeeded), begin_step (go, already_done, in_progress, stale; a take over stores the limit of the caller),
    finish_step, and finish_run (50022 for succeeded or incomplete while a step of the run is started), which answers the word it
    recorded as run_status. `now` is a number of seconds that a test advances. Every call and its answer (or its error) is in
    `calls`."""

    def __init__(self):
        self.calls = []
        self.now = 0.0
        self.runs = {}
        self.failing = set()  # the names of calls that raise an error, for a test of a ledger that is down
        self.steps = {}
        self.answering = {}  # call name -> the answer that the ledger gives instead, with no error raised (a refusal that is an answer)
        self.held_by = None  # the run key of another run that already holds every step that begins (a claim that answers in_progress)

    def advance(self, seconds):
        self.now += seconds

    def call(self, body):
        body = copy.deepcopy(body)
        try:
            if body["call"] in self.failing:
                raise LedgerError("50000 the ledger is down")
            answer = copy.deepcopy(self.answering[body["call"]]) if body["call"] in self.answering else getattr(self, "do_" + body["call"])(body)
        except LedgerError as e:
            self.calls.append({"call": body, "answer": {"status": "error", "message": str(e)}})
            raise
        self.calls.append({"call": body, "answer": answer})
        return answer

    def do_start_run(self, body):
        key = body["run_key"]
        before = self.runs.get(key)
        decision = {None: "started", "started": "resumed", "succeeded": "already_succeeded"}.get(before, "restarted")
        if decision != "already_succeeded":
            self.runs[key] = "started"
        return {"status": "ok", "decision": decision}

    def do_begin_step(self, body):
        key = body["effect_key"]
        step = self.steps.get(key)
        if step is None and self.held_by:
            step = self.steps[key] = {"status": "started", "run_key": self.held_by, "attempts": 1, "began": self.now,
                                      "stale_after": body["stale_after_seconds"]}
        if step is None or step["status"] == "failed":
            decision = "go"
        elif step["status"] == "finished":
            decision = "already_done"
        elif self.now - step["began"] < step["stale_after"]:
            decision = "in_progress"
        else:
            decision = "go" if body.get("take_over_stale") == 1 else "stale"
        attempts = (step["attempts"] if step else 0) + (1 if decision == "go" else 0)
        if decision == "go":
            self.steps[key] = {"status": "started", "run_key": body["run_key"], "attempts": attempts, "began": self.now,
                               "stale_after": body["stale_after_seconds"]}
        return {"status": "ok", "decision": decision, "attempts": attempts}

    def do_finish_step(self, body):
        step = self.steps.get(body["effect_key"])
        if step is None or step["attempts"] != body["attempt"] or step["status"] != "started":
            raise LedgerError("50041 this attempt does not hold the claim")
        step["status"] = body["step_status"]
        return {"status": "ok", "changed": 1}

    def do_finish_run(self, body):
        key = body["run_key"]
        if key not in self.runs:
            raise LedgerError("50021 no such run")
        # The word is picked as the ledger step picks it: from `stop` and `report` (part 3 of #148, the form a file's flow sends), or
        # the old form's run_status as given, as the stub of engines/oncall/tests/flow_driver.py reads it.
        if any(k in body for k in ledger_step.NEW_FORM_FIELDS):
            try:
                run_status = ledger_step.pick_run_status(body, body.get("workflow_name", "morning-check"))[0]
            except ValueError as e:
                raise LedgerError("50000 " + str(e))
        else:
            run_status = body["run_status"]
        started = [k for k, s in self.steps.items() if s["run_key"] == key and s["status"] == "started"]
        if run_status in ("succeeded", "incomplete") and started:
            raise LedgerError("50022 the run has a started step")
        self.runs[key] = run_status
        return {"status": "ok", "changed": 1, "run_status": run_status}


class StepDied(Exception):
    """The note step's process ends before it prints (a kill or a crash)."""


TSQL_ARGUMENT = re.compile(r"@(\w+) = (?:N?'([^']*)'|(\d+))")


def stub_in_place_of_sqlcmd(ledger, dies_at_finish=False):
    """A sqlcmd_call for ledger_step that reads the T-SQL of begin_step and finish_step and gives it to the recording stub, and answers
    with the result row of the procedure, as engines/n8n/tests/n8n_cases.py does for its ledger step. The two steps that
    call the ledger themselves (change-review-claim and change-review-write-note, CR3 on #147) run in this process over it, so
    the one stub sees every call of the run. `dies_at_finish` ends the note step before its finish_step, as a kill does after the
    files were placed."""
    def sqlcmd_call(procedure, tsql, settings):
        args = {m.group(1): m.group(2) if m.group(2) is not None else int(m.group(3)) for m in TSQL_ARGUMENT.finditer(tsql)}
        body = {"call": procedure, **args}
        if procedure == "finish_step" and dies_at_finish:
            raise StepDied()
        try:
            answer = ledger.call(body)
        except LedgerError as e:
            raise ledger_step.LedgerFailure("error", f"{procedure} failed: {e}") from None
        if procedure == "begin_step":
            holder = ledger.steps.get(args["effect_key"], {}).get("run_key", "NULL")
            return [answer["decision"], args["effect_key"], holder, args["step_name"], "t", "NULL", str(answer["attempts"])]
        return ["1", args["effect_key"], args["step_status"], "t"]
    return sqlcmd_call


def edit_json(path, change):
    doc = json.loads(path.read_text(encoding="utf-8"))
    change(doc)
    path.write_text(json.dumps(doc, indent=1), encoding="utf-8")


def without_marker(night_dir):
    """The agreement checks of a change night run only when change.json is there. A night that is changed past them has none."""
    (night_dir / "change.json").unlink()


def with_server_start(text):
    def mutate(night_dir):
        edit_json(night_dir / "change.json", lambda doc: doc.update(server_start=text))
    return mutate


def with_change_at(change_time, previous):
    """The one server_config change at another time, in the marker and in the recording (so the night still agrees with itself)."""
    def mutate(night_dir):
        edit_json(night_dir / "change.json", lambda doc: doc.update(change_time=change_time))

        def change(doc):
            row = doc["lab-f"]["changes"][0]
            row["change_time"], row["previous_capture_time"] = change_time, previous
        edit_json(night_dir / "get_server_config_changes.json", change)
    return mutate


def empty_answer(tool):
    return {"lab-f": {"status": "empty", "message": f"No changes detected in the last 48 hours ({tool}).",
                      "hints": {"effective_start": "2026-03-08T12:00:00.0000000Z", "window_truncated": False, "truncation_note": None}}}


def with_no_servers(night_dir):
    without_marker(night_dir)
    edit_json(night_dir / "list_servers.json", lambda doc: doc["_"].update(servers=[]))


def with_no_change(night_dir):
    without_marker(night_dir)
    (night_dir / "get_server_config_changes.json").write_text(json.dumps(empty_answer("server_config")), encoding="utf-8")


def with_a_cut_window(night_dir):
    """The server_config read says its window was cut (window_truncated): the answer does not cover the run window."""
    without_marker(night_dir)
    edit_json(night_dir / "get_server_config_changes.json", lambda doc: doc["lab-f"].update(window_truncated=True, truncation_note="cut"))


def without_a_token(doc):
    """A runner config whose token command fails, so the client of Lite cannot start."""
    doc["lite_token_command"] = [sys.executable, "-c", "import sys; sys.exit(1)"]


def with_no_schedules(body):
    """The body for the gate mapping step without its schedules: the step has no gate_input to give."""
    body["schedules"] = None
    return body


def with_a_bad_window(body):
    """The body for the read-changes step with a window of no hours: the step answers bad_input."""
    body["window_hours"] = 0
    return body


def with_no_output(entry):
    """A step whose process ends with exit code 3 and prints nothing: the runner has no output for it."""
    entry["command"] = [sys.executable, "-c", "import sys; sys.exit(3)"]
    return entry


def with_a_failed_list(body):
    """The body for the server list step with the answer of a failed list_servers call, the envelope that Lite gives for an error."""
    body["list"] = {"status": "error", "message": "Error during list_servers: the call did not complete"}
    return body


def with_no_trace_flag_read(night_dir):
    """A change read that has no recording, so Lite answers an error for it: the changes could not be read."""
    without_marker(night_dir)
    (night_dir / "get_trace_flag_changes.json").unlink()


def with_no_query_store_read(night_dir):
    """A sample read that has no recording, so Lite answers an error for the call: the set is ready, and one of its reads failed."""
    without_marker(night_dir)
    (night_dir / "get_query_store_duration_trend.json").unlink()


def with_log_gap(collector, first, last):
    """Runs of the collector's log from `first` to `last` (collection times as text, inclusive) are missing: a gap that the gate sees."""
    def mutate(night_dir):
        def change(doc):
            log = doc["lab-f/" + collector]
            log["runs"] = [r for r in log["runs"] if not first <= r["collection_time"] <= last]
            log["run_count"] = len(log["runs"])
        edit_json(night_dir / "get_collection_log.json", change)
    return mutate


def with_a_set_between_servers_without_a_change(night_dir):
    """A night of three servers (#147 part 10a): lab-a first, whose recordings are lab-f's but whose server_config read has no change,
    then lab-f with its set, then lab-b made as lab-a is. A loop over the servers that ends after the first server writes no note, and
    one that ends after the last set of a server never reads lab-b. The night has no change.json (its agreement checks allow one server),
    and lab-a and lab-b are the recordings of lab-f under another name, as no night holds a second server."""
    without_marker(night_dir)
    copies = ("lab-a", "lab-b")
    for path in sorted(night_dir.glob("*.json")):
        if path.name in ("night.json", "list_servers.json"):
            continue
        doc = json.loads(path.read_text(encoding="utf-8"))
        for copy in copies:
            for key in [k for k in doc if k == "lab-f" or k.startswith("lab-f/")]:
                doc[copy + key[len("lab-f"):]] = json.loads(json.dumps(doc[key]).replace("lab-f", copy))
            if path.name == "get_server_config_changes.json":
                doc[copy] = empty_answer("server_config")["lab-f"]
        path.write_text(json.dumps(doc, indent=1), encoding="utf-8")

    def listed(doc):
        servers = doc["_"]["servers"]
        doc["_"]["servers"] = ([{**servers[0], "server_name": copies[0]}] + servers
                               + [{**servers[0], "server_name": copies[1]}])
    edit_json(night_dir / "list_servers.json", listed)


def with_trace_flag(change_time):
    """A trace flag set at `change_time`, beside the set of the change. At the time of the change it cannot be placed, because a trace
    flag row has no earlier capture. Later than 12 hours 15 minutes before the end of the window it is too recent (and more than 12 hours after the change, so the two do not mark each other)."""
    def mutate(night_dir):
        def change(doc):
            doc["lab-f"] = {"server": "lab-f", "hours_back": 48, "effective_start": "2026-03-08T12:00:00.0000000Z",
                            "window_truncated": False, "truncation_note": None, "change_count": 1,
                            "changes": [{"change_time": change_time, "trace_flag": 1117, "enabled": True}]}
        edit_json(night_dir / "get_trace_flag_changes.json", change)
    return mutate


class Case:
    """One case of the fixture: its name and how the night folder is changed. `runner` changes the runner config that the steps read
    (the token command, for a client of Lite that cannot start). `body_edit` is (step name, function of the body): the body that the
    driver sends to that step is changed first, so the real step answers the input it was given. `step_edit` is (step name, function of
    the step's entry in the step runner's list): a step whose process ends with no output. `model` is the recorded answer of the agent
    step (a function of the finding, see agent_answer), the one that keeps its text when it is left out. `ledger` is a function of the
    LedgerStub of the run (play applies it to the stub of any engine's run): a ledger that refuses a call, answers another word or
    holds the claim, set up as a step answer is, with no state of an engine's own."""

    def __init__(self, name, mutate=None, runner=None, body_edit=None, step_edit=None, model=None, ledger=None):
        self.name, self.mutate, self.runner, self.body_edit, self.step_edit, self.model = name, mutate, runner, body_edit, step_edit, model
        self.ledger = ledger


def agent_answer(summary):
    """The recorded answer of the model for a change finding, from its summary (test data, made up). It reads the config reads of the
    finding's server for the finding's window, as the agent of the flow would, and cites them. Every number of the summary that is
    not 50 or 5 (the setting's values) is a number that no read holds."""
    def answer(finding):
        window = {"server_name": finding["server"], "hours_back": 48, "as_of": finding["window_end"]}
        return {"tool_calls": [{"tool": "get_server_config_changes", "arguments": window}],
                "answer": {"finding_id": finding["id"], "server": finding["server"], "window_start": finding["window_start"],
                           "window_end": finding["window_end"], "status": "ok", "summary": summary.format(server=finding["server"]),
                           "evidence": [{"tool": "get_server_config_changes", "field": "old_value_in_use", "value": 50},
                                        {"tool": "get_server_config_changes", "field": "new_value_in_use", "value": 5}],
                           "proposed_fix": {"what": "Set cost threshold for parallelism back to 50 and compare the CXPACKET waits.",
                                            "why": "The setting went from 50 to 5, and more queries run in parallel at 5.",
                                            "how_to_test": "On a copy, set it to 50 and replay the same load: if CXPACKET waits do not fall, "
                                                           "the change did not cause them."}}}
    return answer


# The three recorded answers of #147 section 7's agent cases. The first holds only numbers that the reads hold, the second one that no
# read holds (7777), and the third says that nothing moved while the check says regression.
KEPT = agent_answer("Cost threshold for parallelism was changed from 50 to 5 on {server}. CXPACKET wait time per second rose after "
                    "the change, and the other waits did not.")
INVENTED = agent_answer("Cost threshold for parallelism was changed from 50 to 5 on {server}. CXPACKET wait time per second rose "
                        "by 7777 ms after the change.")
CONTRADICTS = agent_answer("Nothing moved after the change on {server}: every wait stayed where it was. The setting went from 50 to 5 "
                           "and no wait time changed.")


def without_a_summary(finding):
    """The recorded answer of KEPT with no `summary`, which schema.json requires: the step runner gives status error, no write-up
    (`result` null) and continue false."""
    recorded = KEPT(finding)
    del recorded["answer"]["summary"]
    return recorded


def stopped_with_a_summary(finding):
    """The recorded answer of KEPT with status `error` and its summary: the schema allows it (it asks for a summary whatever the
    status), so the step has a write-up and continue false."""
    recorded = KEPT(finding)
    recorded["answer"]["status"] = "error"
    return recorded



def not_read(status, parts):
    """The recorded answer of KEPT with a status other than ok and the parts it could not read (#147 part 10c, CR8 point 3): the step
    continues (only `error` stops it), the number check runs on the same evidence and passes, and change-note must still not keep the
    text, because the investigation did not read every part."""
    def answer(finding):
        recorded = KEPT(finding)
        recorded["answer"]["status"] = status
        recorded["answer"]["could_not_check"] = parts
        return recorded
    return answer


# A part the agent made no call for (the status is unavailable), and a tool of its own calls whose data was not collected.
UNAVAILABLE = not_read("unavailable", [{"part": "get_memory_trend", "tool_status": "not_called"}])
NOT_COLLECTED = not_read("not_collected", [{"part": "get_server_config_changes", "tool_status": "not_collected"}])


def with_a_timeout(entry):
    """A step that does not end inside its time: the runner kills it after a second and answers 504 with no output."""
    return {**entry, "command": ["python", "-c", "import time; time.sleep(60)"], "timeout_seconds": 1}


def with_an_error_answer(entry):
    """A step that answers status error with continue false and exits 1, as number-check does when the check itself fails."""
    code = "import json, sys; print(json.dumps({'status': 'error', 'continue': False, 'unsupported': []})); sys.exit(1)"
    return {**entry, "command": ["python", "-c", code]}


def with_a_cut_investigation(body):
    """The investigation that check-input is given says its tool data was cut: check-input answers unavailable with continue false,
    so there is no input for the number check."""
    body["investigation"]["tool_data_truncated"] = True
    return body


def with_a_bad_window_end(body):
    """The run window body with a window_end that is not a time: the step answers bad_input and the run ends before any ledger call."""
    return {**body, "window_end": "not a time"}


def with_a_skipped_row(night_dir):
    """Beside the change, at its time, a server_config row whose value in use did not change: change-candidates skips it, so the run
    report lists it under `skipped`. The night has no change.json, whose agreement checks allow one change only."""
    without_marker(night_dir)

    def change(doc):
        server = doc["lab-f"]
        server["changes"].append({**server["changes"][0], "configuration_name": "max degree of parallelism",
                                  "old_value_configured": 8, "new_value_configured": 4, "old_value_in_use": 8, "new_value_in_use": 8,
                                  "change_description": "max degree of parallelism changed from 8 to 4"})
        server["change_count"] = len(server["changes"])
    edit_json(night_dir / "get_server_config_changes.json", change)


def ledger_down(call):
    """A ledger that is down for one call: the call raises, and the step that made it answers an error."""
    def setup(ledger):
        ledger.failing = {call}
    return setup


def ledger_answers(call, answer):
    """A ledger that answers one call with `answer` and raises nothing (a refusal that is an answer)."""
    def setup(ledger):
        ledger.answering = {call: answer}
    return setup


def ledger_held(ledger):
    """A ledger in which another run holds the claim of every step that begins, so begin_step answers in_progress."""
    ledger.held_by = "an-earlier-run"


ALREADY_SUCCEEDED = {"status": "ok", "decision": "already_succeeded"}


CASES = [
    Case("noted"),
    Case("restart-inside-the-span", mutate=with_server_start("2026-03-09T20:30:00Z")),
    Case("start-before-the-span", mutate=with_server_start("2026-03-09T10:00:00Z")),
    Case("no-server", mutate=with_no_servers),
    Case("changes-not-watched-read", mutate=with_no_trace_flag_read),
    Case("changes-not-watched-gate", mutate=with_log_gap("server_config", "2026-03-09T00:00:00", "2026-03-09T12:00:00")),
    Case("no-change", mutate=with_no_change),
    Case("too-recent", mutate=with_change_at("2026-03-10T02:00:00.0000000Z", "2026-03-10T01:00:00.0000000Z")),
    Case("too-old", mutate=with_change_at("2026-03-09T08:00:00.0000000Z", "2026-03-09T07:00:00.0000000Z")),
    Case("cannot-place", mutate=with_trace_flag("2026-03-09T20:00:00.0000000Z")),
    Case("ready-beside-too-recent", mutate=with_trace_flag("2026-03-10T09:00:00.0000000Z")),
    Case("current-gate-fails", mutate=with_log_gap("wait_stats", "2026-03-09T22:00:00", "2026-03-10T03:00:00")),
    # A sample read that fails while the set is still ready: the set stops before any model call and no note is written, the claim ends
    # failed, and the run fails. A later run reads the set again (test_change_review_flow.py plays that run).
    Case("sample-read-fails", mutate=with_no_query_store_read),
    # The three paths to changes_not_watched that CR2b on #147 names, beside the two above (a failed read and a failed gate): a window
    # that was cut (the candidates answer), a client of Lite that cannot start (the read-changes answer), a missing gate_input.
    Case("changes-not-watched-window", mutate=with_a_cut_window),
    Case("changes-not-watched-no-client", runner=without_a_token),
    Case("changes-not-watched-no-gate-input", body_edit=("morning-check-lite-to-gate", with_no_schedules)),
    # The failure stops before the first set that are not changes_not_watched (CR2c on #147): a read-changes step that answers bad_input,
    # a read-changes step and a change-candidates step that end with no output, and a server list that failed. Each leaves a failed row.
    Case("read-changes-bad-input", body_edit=("change-review-read-changes", with_a_bad_window)),
    Case("read-changes-no-output", step_edit=("change-review-read-changes", with_no_output)),
    Case("candidates-no-output", step_edit=("change-candidates", with_no_output)),
    Case("server-list-failed", body_edit=("morning-check-list-servers", with_a_failed_list)),
    # The server list step ends with no answer at all (the `when` of the `servers` loop, which reads listed.output.servers): the loop
    # does not run, the plan reads no servers, and the run fails with one failed row, as with a failed list.
    Case("server-list-no-output", step_edit=("morning-check-list-servers", with_no_output)),
    # A night of three servers (#147 part 10a): the first and the last have no change, the one between has the set.
    Case("three-servers-the-middle-has-a-set", mutate=with_a_set_between_servers_without_a_change),
    # The agent cases of #147 section 7 (part 10b). "noted" is the case of an agent text that the note keeps (the regression row, whose
    # answer holds only numbers of the data), so these two are the cases that the first does not cover: an answer with a number that no
    # read holds (the note says the number check failed), and a text that says nothing moved under a regression verdict.
    Case("agent-invented-number", model=INVENTED),
    Case("agent-contradicts-the-verdict", model=CONTRADICTS),
    # The agent steps that fail or write nothing (CR8 on #147, round 1 of PR 247): a failed agent step never fails the set (CR6), so
    # each of these still ends noted, and the note says why it has no explanation. Each differs from "noted" in the agent step alone.
    Case("agent-no-write-up", model=without_a_summary),
    Case("agent-stopped-with-a-summary", model=stopped_with_a_summary),
    Case("agent-check-input-stops", body_edit=("morning-check-check-input", with_a_cut_investigation)),
    # Round 1 of PR 247 (field-1): the runner answers 504 for the investigation step (not a 200, so the step gave no output: agent is
    # null and the set is not failed), and number-check answers an error (the note says the number check failed).
    Case("agent-step-times-out", step_edit=("investigation-step", with_a_timeout)),
    Case("agent-number-check-errors", step_edit=("number-check", with_an_error_answer)),
    # #147 part 10c, CR8 point 3: an investigation that could not read a part (status unavailable or not_collected) goes on to the number
    # check, which passes, and the note still does not keep the explanation: it says the investigation did not finish and names the parts.
    Case("agent-investigation-unavailable", model=UNAVAILABLE),
    Case("agent-investigation-not-collected", model=NOT_COLLECTED),
    # #147 part 9a, GW37a on #148: a plan step that gives no output stops with a failure before start_run, so the run writes no run
    # report and sends no ledger call.
    Case("plan-dies", step_edit=("change-review-plan", with_no_output)),
    # #147 last part, Decision 1: the refusals of the ledger and of the run window, which every engine's rows test now runs. Each
    # differs from the case it names in one thing only. A start_run that is refused or answers already_succeeded ends the run at each of
    # the three places the first start_run can fall: after the plan ("noted"), after a stop (changes-not-watched-read) and after a failed
    # server list (server-list-failed).
    Case("run-window-bad-window-end", body_edit=("change-review-run-window", with_a_bad_window_end)),
    Case("start-run-down-at-sets", ledger=ledger_down("start_run")),
    Case("start-run-down-at-stop", mutate=with_no_trace_flag_read, ledger=ledger_down("start_run")),
    Case("start-run-down-at-list-stop", body_edit=("morning-check-list-servers", with_a_failed_list), ledger=ledger_down("start_run")),
    Case("already-succeeded-at-sets", ledger=ledger_answers("start_run", ALREADY_SUCCEEDED)),
    Case("already-succeeded-at-stop", mutate=with_no_trace_flag_read, ledger=ledger_answers("start_run", ALREADY_SUCCEEDED)),
    Case("already-succeeded-at-list-stop", body_edit=("morning-check-list-servers", with_a_failed_list),
         ledger=ledger_answers("start_run", ALREADY_SUCCEEDED)),
    Case("begin-step-down", ledger=ledger_down("begin_step")),
    Case("finish-step-down", ledger=ledger_down("finish_step")),
    Case("finish-run-down", ledger=ledger_down("finish_run")),
    Case("finish-run-error-answer", ledger=ledger_answers("finish_run", {"status": "error", "message": "50022 the run has a started step"})),
    Case("claim-held", ledger=ledger_held),
    Case("skipped-row", mutate=with_a_skipped_row),
    Case("run-report-no-output", step_edit=("change-review-write-run-report", with_no_output)),
]


@contextmanager
def environment(case, tmp, kind="note", reports=None):
    """A fresh replay of the change night for the case (it serves the log reads of the gate windows inside the night), a runner
    config that points at it, and the steps. Yields a dict with the url,
    the steps and the folders. `kind` is the first argument of write_to.py for the note step (note, or note-dies). `reports` is a
    folder that outlives the run, so a second run sees the files of the first."""
    nights = tmp / "nights"
    shutil.copytree(NIGHT_DIR, nights / NIGHT)
    if case.mutate:
        case.mutate(nights / NIGHT)
    server = lite_replay.make_server(lite_replay.Replay(NIGHT, nights_dir=nights, log_windows=True), 0)
    url = f"http://127.0.0.1:{server.server_address[1]}/"
    threading.Thread(target=server.serve_forever, daemon=True).start()
    runner_config = tmp / "runner.json"
    runner_doc = {"lite_mcp_url": url, "lite_token_command": [sys.executable, "-c", f"print('{TOKEN}')"],
                  "claude_command": [sys.executable, str(ROOT / "engines" / "oncall" / "tests" / "model_wrapper.py")], "model": "replay"}
    if case.runner:
        case.runner(runner_doc)
    runner_config.write_text(json.dumps(runner_doc), encoding="utf-8")
    steps = step_runner.load_steps(STEPS_FILE)
    steps["change-review-write-run-report"] = {**steps["change-review-write-run-report"],
                                               "command": ["python", "engines/change-review/tests/write_run_report_to.py"]}
    if case.step_edit:
        steps[case.step_edit[0]] = case.step_edit[1](dict(steps[case.step_edit[0]]))
    reports = Path(reports) if reports else tmp / "reports"
    # The answers of the model: replay_claude reads nights/<night>/model/<component>/<finding id>.json under ONCALL_MODEL_ROOT (the
    # wrapper of the on-call driver), with the case's name as the night, so each case has its own folder.
    env = {"CR_NOTE_DIR": str(reports / "notes"), "CR_RUN_REPORT_DIR": str(reports / "runs"), "ONCALL_MODEL_ROOT": str(tmp / "models"),
           "LITE_REPLAY_NIGHT": case.name}
    try:
        with mock.patch.dict(os.environ, env):
            yield {"url": url, "steps": steps, "runner_config": runner_config, "reports": reports, "tmp": tmp, "case": case,
                   "kind": kind, "models": tmp / "models" / case.name / "model" / "investigation-step"}
    finally:
        server.shutdown()
        server.server_close()


def lite_call(env, name, arguments):
    return claude_cli.call_lite_tool(env["url"], TOKEN, name, arguments)


def gate_of(out):
    """The {status, continue} of a gate step's output: the record that the driver built in code before part 9a (the plant
    gate_of_for_candidates sends it to change-candidates, and the guard must catch it)."""
    out = out or {}
    return {"status": out.get("status") or "error", "continue": out.get("continue") is True}


def same(a, b):
    """True when a body value is the value that the entry's `in` gives: the same object for an object or a list (a path into an
    answer), else an equal value of the same type."""
    if isinstance(a, (dict, list)) or isinstance(b, (dict, list)):
        return a is b
    return type(a) is type(b) and a == b


def run_flow(env, ledger, execution_id, plants=(), engine=None):
    """One run of FLOW. Returns {calls, outcome, run_status, run_key}: `calls` is the ordered list of {step, body, answer, continue} (a
    call of Lite has the step name `lite:<tool>` and continue null). `engine` is the `$engine` of the run window (none: the window's
    default, n8n)."""
    plants = set(plants)
    flow = flow_of(plants)
    led = flow["ledger"]
    run = {"calls": [], "outcome": None, "run_status": None, "run_key": None}
    state = {"request": {"window_end": lite_replay_as_of(), "change_log_collectors": list(GATE_COLLECTORS)}}
    fixed = {"$engine": engine if engine else MISSING, "$execution_id": execution_id}
    steps, planted = dict(env["steps"]), set()
    for name in sorted(plants & set(planted_step.PLANTS)):
        planted.add(planted_step.STEP_OF[planted_step.PLANTS[name][0]])
        steps[planted_step.STEP_OF[planted_step.PLANTS[name][0]]] = {
            **steps[planted_step.STEP_OF[planted_step.PLANTS[name][0]]],
            "command": ["python", "engines/change-review/tests/planted_step.py", name]}

    def resolve(path, local):
        if path.startswith("$run."):
            request = state["request"]
            return request[path[5:]] if path[5:] in request else MISSING
        if path.startswith("$"):
            return fixed.get(path, MISSING)
        head, *fields = path.split(".")
        value = local[head] if head in local else state.get(head)  # an id that did not run answers null
        for field in fields:
            if not (isinstance(value, dict) and field in value):
                return MISSING
            value = value[field]
        return value

    def body_of(entry, local):
        given = entry.get("in")
        if given is None:
            return {}
        if isinstance(given, str):
            value = resolve(given, local)
            return {} if value is MISSING else value
        body = {}
        for key, value in given.items():
            if isinstance(value, dict):
                body[key] = value["value"]
            else:
                value = resolve(value, local)
                if value is not MISSING:  # an unresolved path leaves its key out
                    body[key] = value
        return body

    def unbuilt(entry, body, local):
        """The keys of a body that the entry's `in` does not build (the guard of #147 part 10c, for every entry)."""
        built = body_of(entry, local)
        if not isinstance(entry.get("in"), dict):
            return [] if same(body, built) or body == built == {} else ["(body)"]
        if not isinstance(body, dict):
            return ["(body)"]
        return [k for k in sorted(set(body) | set(built)) if k not in body or k not in built or not same(body[k], built[k])]

    def skipped(entry, local):
        when = entry.get("when")
        if when is None:
            return False
        return not cr.went_on(local[when] if when in local else state.get(when))  # a step that was skipped answers null

    def stops(entry, answer):
        return "step" in entry and entry.get("on_false", "stop") in ("stop", "end") and not cr.went_on(answer)

    def stop_of(entry, answer):
        """The stop record {step, status, outcome}, with the step's name (the interpreter names the entry, and the rows the step)."""
        answer = answer if isinstance(answer, dict) else {}
        status = answer.get("status") if answer.get("status") in ledger_step.STATUS_WORDS else "error"
        output = answer.get("output")
        outcome = output.get("outcome") if isinstance(output, dict) and isinstance(output.get("outcome"), str) else None
        return {"step": entry["step"], "status": status, "outcome": outcome}

    def first_stop(kept, this):
        """The run's stop is its first failure, else its first clean stop (GW23)."""
        return this if kept is None or (kept["status"] in CLEAN and this["status"] not in CLEAN) else kept

    def local_step(name, body):
        """The two steps that call the ledger run in this process over the recording stub, as a step the runner would start: the
        answer is wrapped as the runner wraps it (output, continue, exit_code). A note step that dies (kind note-dies) places the files
        and ends before its finish_step, so the runner has no output for it and exit code 9."""
        dies = name == "change-review-write-note" and env["kind"] == "note-dies"
        body = json.loads(json.dumps(body))  # the body goes through JSON as it does on the runner's standard input
        with mock.patch.object(ledger_step, "sqlcmd_call", stub_in_place_of_sqlcmd(ledger, dies)):
            try:
                module = cr_claim if name == "change-review-claim" else cr_write_note
                out = module.run(body, cr.load_config(), note_dir=os.environ["CR_NOTE_DIR"], settings={})
            except StepDied:
                return {"output": None, "continue": False, "exit_code": 9}
        return {"output": out, "continue": out["continue"] is True, "exit_code": 0 if out["continue"] is True else 1}

    def step(name, body):
        """One step: the case's body edit, the recorded model answer before investigation-step, then the runner (a runner answer that
        is not 200 is handed over whole, as the engines read it: its output is null) or the step in this process."""
        edit = env["case"].body_edit
        if edit and edit[0] == name:
            body = edit[1](copy.deepcopy(body))
        if name == "investigation-step" and isinstance(body, dict) and isinstance(body.get("finding"), dict):
            env["models"].mkdir(parents=True, exist_ok=True)
            model = env["case"].model or KEPT
            (env["models"] / f"{body['finding']['id']}.json").write_text(json.dumps(model(body["finding"])), encoding="utf-8")
        if name in LOCAL_STEPS:
            doc = local_step(name, body)
        else:
            _, doc = step_runner.run_step(steps[name], name, json.dumps(body).encode("utf-8"), ROOT, config_path=env["runner_config"])
        said = " ".join(map(str, (doc.get("output") or {}).get("messages") or []))
        if name in planted and (doc.get("output") is None or "the step failed" in said):
            # A planted step that crashes would make every plant look caught, so the plant test errors instead.
            raise RuntimeError(f"the planted step {name} crashed: {said or doc.get('stderr_tail')}"[:500])
        run["calls"].append({"step": name, "body": copy.deepcopy(body), "answer": doc["output"], "continue": doc.get("continue")})
        return doc

    def call(entry, local):
        """One entry's answer: the tool's, or the step's whole answer. The body is the one that the entry's `in` builds."""
        body = body_of(entry, local)
        if "gate_of_for_candidates" in plants and entry["id"] == "candidates":
            body = {**body, "gate": gate_of(cr.output_of(local.get("gate")))}  # the record built in code before part 9a
        wrong = unbuilt(entry, body, local)
        if wrong:
            run.setdefault("unbuilt", []).extend(f"{entry.get('step') or entry.get('tool')}.{k}" for k in wrong)
        if "tool" in entry:
            answer = lite_call(env, entry["tool"], body)
            run["calls"].append({"step": "lite:" + entry["tool"], "body": copy.deepcopy(body), "answer": answer, "continue": None})
            return answer
        return step(entry["step"], body)

    def loop(entry):
        """The records of a for_each: {as: item, each inner id: answer or null}, a fresh local per item. A stop ends the item."""
        items = resolve(entry["for_each"], {})
        records = []
        for item in items if isinstance(items, list) else []:
            local = {entry["as"]: item}
            record = {entry["as"]: item, **{inner["id"]: None for inner in entry["do"]}}
            stopped = False
            for inner in entry["do"]:
                if skipped(inner, local):
                    continue  # a skipped entry is not in local, so a path to it reads the state, where no inner id is
                answer = call(inner, local)
                local[inner["id"]] = record[inner["id"]] = answer
                if stops(inner, answer):
                    stopped = True
                    break  # a stop ends the item's list, never the loop
            records.append(record)
            ends = "server_stop_ends_the_loop" if entry["id"] == "servers" else "stop_ends_the_loop"
            if stopped and ends in plants:
                break  # the plants: a stop that ends the whole loop
        return records

    def section(entries, stop):
        """The entries of a part in order until one stops. Returns (the run's stop, the on_false of the entry that stopped or None)."""
        for entry in entries:
            if skipped(entry, {}):
                # A skipped loop answers an empty list ({} for a keyed one), as the interpreter's loop node and the Windmill flow do:
                # the plan step reads `servers` as a list when the server list did not go on. Any other entry answers null.
                state[entry["id"]] = ({} if "key" in entry else []) if "for_each" in entry else None
                continue
            if "for_each" in entry:
                state[entry["id"]] = loop(entry)
            else:
                state[entry["id"]] = answer = call(entry, {})
                if stops(entry, answer):
                    return first_stop(stop, stop_of(entry, answer)), entry.get("on_false", "stop")
            if entry["id"] == led["start_after"]:
                return stop, None
        return stop, None

    def at_start(key):
        value = resolve(led[key], {}) if key in led else None
        return None if value is MISSING else value

    def ledger_call(body):
        try:
            return ledger.call(body)
        except LedgerError:
            return None

    def go():
        parts = flow["parts"]
        cut = [e["id"] for e in parts].index(led["start_after"]) + 1
        stop, halted = section(parts[:cut], None)
        if halted is not None:
            # A stop before start_run ends the run, after the report part for a stop with status ok and the default on_false (GW37,
            # GW37a). Its outcome is the stop's.
            if halted != "end" and led.get("report_before_start") and (stop["status"] == "ok" or "report_for_a_failed_plan" in plants):
                stop, _ = section(flow["report"], stop)
            run["outcome"] = stop["outcome"]
            return
        started = ledger_call({"call": "start_run", "run_key": at_start("run_key"), "workflow_name": WORKFLOW,
                               "scheduled_for": at_start("scheduled_for"), "started_by": at_start("started_by")})
        decision = cr_ledger.start_decision(started)
        if decision[2] == "already_succeeded" and "already_succeeded_fails" not in plants:
            run["outcome"] = "already_succeeded"  # GW35: the run ends at once, with no later entry and no finish_run
            return
        if decision[0] != "ok" and "failed_start_run_goes_on" not in plants:
            run["outcome"] = "ledger_failed"  # no run row, so no run report and no finish_run
            return
        stop, halted = section(parts[cut:], stop)
        if halted != "end":
            stop, _ = section(flow["report"], stop)  # GW34: an `end` stop skips the report part
        report = state.get(led["report"]) if isinstance(state.get(led["report"]), dict) else None
        body = {"call": "finish_run", "run_key": at_start("run_key"), "workflow_name": WORKFLOW, "stop": stop, "report": report}
        if "success_end_always" in plants:
            body = {"call": "finish_run", "run_key": at_start("run_key"), "workflow_name": WORKFLOW, "run_status": "succeeded"}
        finished = ledger_call(body)
        if cr_ledger.after_finish_run(finished):
            if "finish_run_refusal_ignored" not in plants:
                run["outcome"] = "ledger_failed"  # the run row is not known to have ended: no run status is recorded
                run["message"] = "finish_run was not answered ok, so the run status is not recorded"
                return
            finished = {"run_status": ledger_step.pick_run_status(body, WORKFLOW)[0]}
        run["run_status"] = finished.get("run_status")
        words = cr.output_of(report).get("outcomes")
        run["outcome"] = words[-1] if isinstance(words, list) and words else (stop or {}).get("outcome")

    held = {"change-review": ("held",)} if "held_ends_incomplete" in plants else {}  # the end the table gave before CR6a
    with mock.patch.dict(ledger_step.INCOMPLETE_OUTCOMES, held):
        go()
    run["run_key"] = at_start("run_key")
    return run


def lite_replay_as_of():
    """The end of the one window that the night holds, as the engine passes it (a replay night is a window_end of the run)."""
    return json.loads((NIGHT_DIR / "night.json").read_text(encoding="utf-8"))["as_of"]


def normalized(value, execution_id, tmp):
    """The value with the execution id, the temporary folder and the figures that differ run to run replaced."""
    tmp_text = str(tmp)
    variants = {tmp_text, tmp_text.replace("\\", "/"), tmp_text.replace("\\", "\\\\")}

    def walk(item):
        if isinstance(item, dict):
            return {walk(k): ("<normalized>" if k in ("cost_usd", "duration_ms") and isinstance(v, (int, float)) else walk(v))
                    for k, v in item.items()}
        if isinstance(item, list):
            return [walk(v) for v in item]
        if isinstance(item, str):
            text = item.replace(execution_id, "<execution_id>")
            for variant in sorted(variants, key=len, reverse=True):
                text = text.replace(variant, "<tmp>")
            return text
        return item
    return walk(value)


def read_files(folder):
    """{relative path: text} of every file under the folder, the paths with forward slashes."""
    return {p.relative_to(folder).as_posix(): p.read_text(encoding="utf-8") for p in sorted(Path(folder).rglob("*")) if p.is_file()}


def play(case, plants=(), ledger=None, execution_id=None, after=None, reports=None, dying_note=False, engine=None):
    """Runs the case once from a fresh replay and returns its row: the calls, the end, the run key, the ledger calls and the files that
    the two write steps placed. `after` is a function of (env, ledger) that runs a flow first on the same replay and the same ledger
    (an earlier run of the night), and the row is the run that follows it. `reports` is a folder that outlives the run. `dying_note`
    runs the note step through write_to.py note-dies: it places the files and its process ends with code 9 before it prints."""
    execution_id = execution_id or uuid.uuid4().hex
    ledger = ledger or LedgerStub()
    if case.ledger:
        case.ledger(ledger)
    with tempfile.TemporaryDirectory() as folder, environment(case, Path(folder), "note-dies" if dying_note else "note", reports) as env:
        if after:
            after(env, ledger)
        seen = len(ledger.calls)  # a ledger that outlives the run (a takeover) holds the calls of the runs before it
        run = run_flow(env, ledger, execution_id, plants, engine)
        saved = env["reports"]
        row = {"calls": run["calls"], "outcome": run["outcome"], "run_status": run["run_status"], "run_key": run["run_key"],
               "ledger": ledger.calls[seen:], "notes": read_files(saved / "notes") if (saved / "notes").is_dir() else {},
               "run_report": read_files(saved / "runs") if (saved / "runs").is_dir() else {}}
        if "message" in run:
            row["message"] = run["message"]  # only a run whose finish_run the ledger refused has one
        if "unbuilt" in run:
            row["unbuilt"] = run["unbuilt"]  # only a driver that builds a body in code has one (#147 part 10c and part 9a)
        return normalized(row, execution_id, env["tmp"])


def second_run_setup(env, ledger):
    run_flow(env, ledger, "setuprun", ())


def compact(value, limit=1500):
    """The value with each part whose JSON text is longer than `limit` characters replaced by its length and SHA-256, so the fixture
    stays a file that a person can review: the reads of Lite (logs, trends) and the whole notes are checked by their digest."""
    def walk(item, depth):
        if isinstance(item, dict):
            item = {k: walk(v, depth + 1) for k, v in item.items()}
        elif isinstance(item, list):
            item = [walk(v, depth + 1) for v in item]
        text = json.dumps(item, sort_keys=True, ensure_ascii=True)
        # The row, its list of calls, a call and its answer or body (depth 0 to 3) stay open, so every step and word shows in the file.
        if len(text) > limit and (depth >= 4 or isinstance(item, str)) and not (isinstance(item, dict) and set(item) == {"bytes", "sha256"}):
            return {"bytes": len(text), "sha256": hashlib.sha256(text.encode("ascii")).hexdigest()}
        return item
    return walk(value, 0)


def rows():
    """The rows of the fixture, whole: every case, and a second run of the night after a first one."""
    out = {c.name: play(c) for c in CASES}
    out["second-run-already-reviewed"] = play(CASES[0], after=second_run_setup)
    return out


def generate(whole=None):
    """The whole fixture (compact). `whole` is the output of rows() when the caller has it already."""
    return {"format": 1, "night": NIGHT, "engine": "n8n", "workflow_name": WORKFLOW,
            "cases": {name: compact(row) for name, row in (whole or rows()).items()}}


def dump(doc):
    return json.dumps(doc, indent=1, sort_keys=True, ensure_ascii=True) + "\n"


if __name__ == "__main__":
    if sys.argv[1:] == ["--print"]:
        sys.stdout.buffer.write(dump(generate()).encode("ascii"))
    else:
        sys.exit("usage: python engines/change-review/tests/flow_driver.py --print > engines/change-review/tests/parity.json")
