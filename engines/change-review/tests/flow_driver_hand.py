"""Frozen copy for the hand wirings (#147 part 9a): #148 part 9 removes it. The hand wirings (engines/langgraph/change_review.py and the n8n change review export) are
checked against this driver and parity-hand.json. The driver of the flow file is flow_driver.py.

A reference driver of the change review flow, as test code (#147 sections 2 and 6, #191, #193).

It runs the steps through the step runner's run_step in the order of #147 section 2: run window, the server list, the change reads,
the gate of the `server_config` log, change-candidates, then start_run once, and only when a set is not too_recent or a server stops changes_not_watched (CR2, CR2b) or with any other failure status before the first set (CR2c: a status that is not ok or empty), then for
each set that is not too_recent the claim step (begin_step, CR3 and CR4), the sample reads, the two gates of step 8, change-samples,
the significance checks, change-verdict, change-note and the note step (the note file and finish_step), then the run report and, when
start_run was sent, finish_run. Every step is the real step. The claim step and the note step call the ledger, so they run in this
process with ledger_step.sqlcmd_call over the stub, wrapped as the runner wraps an answer. What the driver stands in for:

* Lite is a replay of lab-change-1 (engines/lite-replay), one fresh replay for each run, with the night folder changed by the case.
* The ledger is a recording stub (LedgerStub), the one of the on-call driver. The driver sends it the calls of engines/change-review/
  cr_ledger.py (start_run, begin_step, finish_step) and the finish_run of ledger_step.pick_run_status, and records each answer.
* The agent steps (12 and 13, #147 part 10b) run for a verdict whose `continue` is true, and only then (CR5: "After step 11, continue
  false skips 12 and 13"): investigation-step with the verdict's `finding`, then morning-check-check-input with `page` as the data, then
  number-check on what it builds. The model is the recorded Claude CLI of engines/lite-replay, as the on-call driver runs it
  (engines/oncall/tests/model_wrapper.py as it is): the answer of each case is test data written into a folder of the case, and the
  step runner's checks (schema, echo of the finding, tool data) and the number check run on it for real. The bodies are ones that a
  workflow file can build (#147 part 10c): check-input gets `finding` as the one record `check_finding` of change-verdict and the
  investigation, and change-note gets `investigation` and `number_check`, the outputs of the two steps as they are, each null when the
  step did not run. The rules for the agent of the note (no agent when the step gave no write-up, `proposed_fix` from the answer's fix,
  the explanation kept only for status ok) are change-note's own (the investigation step and the note have their own tests,
  components/investigation-step and change-note). A failed agent step never fails the set (CR6).
* The components change-candidates, change-samples, change-verdict and change-note have entries in steps.json and steps-no-server.json
  (the driver reads the second). The driver runs the run report step through write_run_report_to.py, and the note step in this
  process, so that no file lands under reports/.

Where #147 has no word the driver uses cr_ledger's: `ledger_failed` for a ledger call that was not answered ok, and `step_failed` for
a step that gave no output. Every ledger answer is read. A finish_step that the ledger refuses ends the set ledger_failed and the run
sends finish_run failed (#193), and the step key stays started. A step that died with no output sends no finish_step.

`plants` is a set of names for the defective copies of single rules that test_change_review_flow.py runs. They are the only place the
driver does something other than the rules above.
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
sys.path.insert(0, str(ROOT / "engines" / "lite-replay"))
sys.path.insert(0, str(ROOT / "engines" / "step-runner"))
import cr_common as cr  # noqa: E402
import cr_claim  # noqa: E402
import cr_ledger  # noqa: E402
import cr_write_note  # noqa: E402
import ledger_step  # noqa: E402  (engines/morning-check, which cr_common puts on the path)
import claude_cli  # noqa: E402
import lite_replay  # noqa: E402
import step_runner  # noqa: E402

NIGHT = "lab-change-1"
NIGHT_DIR = ROOT / "engines" / "lite-replay" / "nights" / NIGHT
TOKEN = "change-review-test-token"
WORKFLOW = cr_ledger.WORKFLOW
STEPS_FILE = ROOT / "engines" / "step-runner" / "steps-no-server.json"
PARITY = HERE / "parity-hand.json"
NOTE = "Frozen copy for the hand wirings (#147 part 9a): #148 part 9 removes it."
GATE_COLLECTORS = ["server_config"]
# The bodies of the agent steps that a workflow file must be able to build (#147 part 10c): for each step, the keys whose value is a path into
# the answer of an earlier step (or null when that step did not run), never a record that the driver builds. PATH_SOURCES are the steps
# whose answers those paths read.
FILE_PATHS = {"morning-check-check-input": ("finding", "investigation"), "change-note": ("verdict", "investigation", "number_check")}
PATH_SOURCES = ("change-verdict", "investigation-step", "number-check")


class LedgerError(Exception):
    """An error of a ledger procedure, with its number."""


class LedgerStub:
    """A recording stand-in for the run ledger, with the decisions of components/run-ledger/README.md: start_run (started, restarted,
    resumed, already_succeeded), begin_step (go, already_done, in_progress, stale; a take over stores the limit of the caller),
    finish_step, and finish_run (50022 for succeeded or incomplete while a step of the run is started). `now` is a number of seconds
    that a test advances. Every call and its answer (or its error) is in `calls`."""

    def __init__(self):
        self.calls = []
        self.now = 0.0
        self.runs = {}
        self.failing = set()  # the names of calls that raise an error, for a test of a ledger that is down
        self.steps = {}
        self.answering = {}  # call name -> the answer that the ledger gives instead, with no error raised (a refusal that is an answer)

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
        started = [k for k, s in self.steps.items() if s["run_key"] == key and s["status"] == "started"]
        if body["run_status"] in ("succeeded", "incomplete") and started:
            raise LedgerError("50022 the run has a started step")
        self.runs[key] = body["run_status"]
        return {"status": "ok", "changed": 1}


class StepDied(Exception):
    """The note step's process ends before it prints (a kill or a crash)."""


TSQL_ARGUMENT = re.compile(r"@(\w+) = (?:N?'([^']*)'|(\d+))")


def stub_in_place_of_sqlcmd(ledger, dies_at_finish=False):
    """A sqlcmd_call for ledger_step that reads the T-SQL of begin_step and finish_step and gives it to the recording stub, and answers
    with the result row of the procedure, as engines/n8n/tests/test_oncall_workflow.py does for its ledger step. The two steps that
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
    flag row has no earlier capture. Later than 12 hours 15 minutes before the end of the window it is too recent."""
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
    step (a function of the finding, see agent_answer), the one that keeps its text when it is left out."""

    def __init__(self, name, mutate=None, runner=None, body_edit=None, step_edit=None, model=None):
        self.name, self.mutate, self.runner, self.body_edit, self.step_edit, self.model = name, mutate, runner, body_edit, step_edit, model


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
    Case("ready-beside-too-recent", mutate=with_trace_flag("2026-03-10T02:00:00.0000000Z")),
    Case("current-gate-fails", mutate=with_log_gap("wait_stats", "2026-03-09T22:00:00", "2026-03-10T03:00:00")),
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
]


@contextmanager
def environment(case, tmp, kind="note", reports=None):
    """A fresh replay of the change night for the case, a runner config that points at it, and the steps. Yields a dict with the url,
    the steps and the folders. `kind` is the first argument of write_to.py for the note step (note, or note-dies). `reports` is a
    folder that outlives the run, so a second run sees the files of the first."""
    nights = tmp / "nights"
    shutil.copytree(NIGHT_DIR, nights / NIGHT)
    if case.mutate:
        case.mutate(nights / NIGHT)
    server = lite_replay.make_server(lite_replay.Replay(NIGHT, nights_dir=nights), 0)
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
    """The {status, continue} of a gate step's answer: what change-candidates and change-verdict read."""
    out = out or {}
    return {"status": out.get("status") or "error", "continue": out.get("continue") is True}


def run_flow(env, ledger, execution_id, plants=(), engine=None):
    """One run of the flow. Returns {calls, outcome, run_status, run_key, sets}: `calls` is the ordered list of {step, body, answer,
    continue} (a call of Lite that the driver makes itself has the step name `lite:<tool>` and continue null)."""
    run = {"calls": [], "outcome": None, "run_status": None, "run_key": None, "sets": []}
    state = {"started": False, "servers": [], "sets": [], "skipped": [], "outcomes": [], "stop": None, "as_of": None}
    steps = env["steps"]
    paths = set()  # the ids of the objects in the answers of PATH_SOURCES; the answers stay alive in run["calls"], so an id is not reused

    def local_step(name, body):
        """The two steps that call the ledger run in this process over the recording stub, as a step the runner would start: the
        answer is wrapped as the runner wraps it (output, continue, exit_code). A note step that dies (kind note-dies) places the files
        and ends before its finish_step, so the runner has no output for it and exit code 9."""
        dies = name == "change-review-write-note" and env["kind"] == "note-dies"
        note_dir = os.environ["CR_NOTE_DIR"]
        # The body goes through JSON as it does on the runner's standard input.
        body = json.loads(json.dumps(body))
        with mock.patch.object(ledger_step, "sqlcmd_call", stub_in_place_of_sqlcmd(ledger, dies)):
            try:
                if name == "change-review-claim":
                    out = cr_claim.run(body, cr.load_config(), note_dir=note_dir, settings={})
                else:
                    out = cr_write_note.run(body, cr.load_config(), note_dir=note_dir, settings={})
            except StepDied:
                return {"output": None, "continue": False, "exit_code": 9}
        return {"output": out, "continue": out["continue"] is True, "exit_code": 0 if out["continue"] is True else 1}

    def remember(output):
        """Every object inside the answer of a step that supplies a path (see FILE_PATHS), by identity: a body that holds one of them is
        a path into that answer."""
        stack = [output]
        while stack:
            item = stack.pop()
            if isinstance(item, (dict, list)) and id(item) not in paths:
                paths.add(id(item))
                stack.extend(item.values() if isinstance(item, dict) else item)

    def step(name, body):
        # A workflow file builds a body from paths and constants only (engines/windmill/workflow_flow.py): so each key of FILE_PATHS must hold
        # an object that an earlier answer holds (a path), or null for a step that did not run. The row says which keys do not (#147 part 10c).
        for key in FILE_PATHS.get(name, ()):
            if body.get(key) is not None and id(body[key]) not in paths:
                run.setdefault("unbuilt", []).append(f"{name}.{key}")
        edit = env["case"].body_edit
        if edit and edit[0] == name:
            body = edit[1](copy.deepcopy(body))
        if name in ("change-review-claim", "change-review-write-note"):
            http_status, doc = 200, local_step(name, body)
        else:
            http_status, doc = step_runner.run_step(steps[name], name, json.dumps(body).encode("utf-8"), ROOT,
                                                    config_path=env["runner_config"])
        # A runner answer that is not 200 (503: the step cannot run, 504: it timed out) is a step that gave no output, as the engines read
        # it: n8n's HTTP node has Never Error and LangGraph's Runner hands the refusal body over, and both take `output` (null) from it.
        # So a failed agent step never fails the set (CR6, round 1 of PR 247, field-1 M1), and the row holds a null answer and no `continue`.
        run["calls"].append({"step": name, "body": copy.deepcopy(body), "answer": doc["output"], "continue": doc.get("continue")})
        state["last"] = doc
        if name in PATH_SOURCES and http_status == 200:
            remember(doc["output"])
        return doc["output"] if http_status == 200 else None

    def ledger_call(body):
        """The answer of a ledger call that was answered, or None for an error. A call whose answer is not an object with status ok
        is never a pass (cr_ledger.read_answer)."""
        try:
            return ledger.call({**body, "run_key": run["run_key"]})
        except LedgerError:
            return None

    def end_run(forced=None):
        """Writes the run report, then finish_run with the word of ledger_step.pick_run_status (or `forced`)."""
        stop, outcomes = state["stop"], None if state["stop"] else list(state["outcomes"])
        written = step("change-review-write-run-report", {
            "run_key": run["run_key"], "as_of": state["as_of"], "outcome": stop["outcome"] if stop else None,
            "servers": state["servers"], "sets": state["sets"], "skipped": state["skipped"]})
        last = state["last"]
        report = {"exit_code": last["exit_code"], "output": written}
        if stop and ledger_step.report_went_on(report):
            report = None  # a clean stop (R1) is a success: a report that went on would make the table read it as findings_complete
        if not state["started"]:
            return run  # no start_run was sent (CR2 on #147): an hour with no change, or only too recent sets, leaves no ledger row
        word = forced or cr_ledger.run_end(stop, report, outcomes)
        if "success_end_always" in plants:
            word = "succeeded"
        if "held_ends_incomplete" in plants and "held" in (outcomes or []):
            word = "incomplete"  # the end that the table gave before CR6a: a ledger that holds this run's own claim refuses it
        # The ledger part of the row holds the report as the driver sends it (#147 part 10a): on a stop the table gives failed whatever
        # the report holds, so the word alone cannot show an engine that sends a wrong or empty report. None is the report of a clean
        # stop that went on, left out (R1).
        finished = ledger_call({"call": "finish_run", "workflow_name": WORKFLOW, "run_status": word, "report": report})
        refused = None if "finish_run_refusal_ignored" in plants and finished is not None else cr_ledger.after_finish_run(finished)
        if refused:
            run["outcome"] = refused[2]  # the run row is not known to have ended: no run status is recorded
            run["message"] = f"finish_run {word} was not answered ok, so the run status is not recorded"
        else:
            run["run_status"] = word
        return run

    def start_run():
        """start_run once per run, at the first set that is worked. Returns False when the run must stop with no run report and no
        finish_run: a ledger that did not answer (no run row), or a run that already ended succeeded."""
        if state["started"]:
            return True
        started = ledger_call({"call": "start_run", "workflow_name": WORKFLOW, "started_by": state["started_by"]})
        decision = cr_ledger.start_decision(started)
        if decision[0] != "ok" and "failed_start_run_goes_on" not in plants:
            run["outcome"] = decision[2]  # ledger_failed: no run row, so no run report and no finish_run
            state["abort"] = True
            return False
        if decision[2] == "already_succeeded":
            run["outcome"] = "already_succeeded"
            if "already_succeeded_fails" in plants:
                state["started"] = True
                state["outcomes"].append("step_failed")
                return True
            state["abort"] = True
            return False
        state["started"] = True
        return True

    def failed_status(out):
        """CR2c on #147: an answer whose status is any word but ok or empty is a failure (a step that gave no answer, and a word that
        no step says, included): the same rule as ledger_step.CLEAN_STOP_STATUSES."""
        return (out or {}).get("status") not in ("ok", "empty")

    def server_end(server, word, failed=False):
        """A server that ends before any set is reviewed: its word is the outcome. The run goes on with the next server. A server
        that is not watched (changes_not_watched, on any of its three paths) starts the run first, so the ledger holds a run that
        ends failed with that stop, never the nothing that an hour with no change leaves (CR2b on #147). So does a server that
        stops with a failure status on any other path before the first set (`failed`, CR2c): the same start_run, the same end.
        A clean stop (no_change, too_recent) leaves no row. Returns False when start_run stopped the run."""
        if failed and ((word == "bad_input" and "bad_input_is_clean" in plants) or (word == "step_failed" and "step_failed_is_clean" in plants)):
            failed = False  # the plants: a failure word that is read as a clean stop
        if (word == "changes_not_watched" or failed) and "start_run_skipped_when_not_watched" not in plants and not start_run():
            return False
        state["servers"].append({"server": server, "outcome": word})
        state["outcomes"].append(word)
        return True

    def serve(server):
        """The steps of one server. Returns False when the whole run must end (a ledger failure, a note that was not written)."""
        changes = step("change-review-read-changes", {"server": server, "as_of": state["as_of"], "window_hours": hours})
        if not (changes or {}).get("continue"):
            return server_end(server, (changes or {}).get("outcome") or "step_failed", failed_status(changes))
        mapped = step("morning-check-lite-to-gate", {
            "server": server, "window_end": state["as_of"], "window_hours": hours, "collectors": GATE_COLLECTORS,
            "collection_logs": changes["collection_logs"], "schedules": changes["schedules"]})
        if not (mapped or {}).get("gate_input"):
            return server_end(server, "changes_not_watched")
        gate = step("collection-health-gate", mapped["gate_input"])
        found = step("change-candidates", {"server": server, "as_of": state["as_of"], "window_hours": hours, "gate": gate_of(gate),
                                           "answers": changes["answers"]})
        if "gate_ignored_by_candidates" in plants and found and found.get("outcome") == "changes_not_watched":
            return server_end(server, "no_change")
        if not (found or {}).get("continue"):
            # A server with only too recent sets ends here, so it sends no start_run (CR2). The plant is the run that starts for it.
            if "start_run_for_too_recent" in plants and (found or {}).get("outcome") == "too_recent" and not start_run():
                return False
            return server_end(server, (found or {}).get("outcome") or "step_failed", failed_status(found))
        state["servers"].append({"server": server, "outcome": "reviewed"})
        state["skipped"] += [{"server": server, "source": s["source"], "change_time": s["change_time"], "reason": s["reason"]}
                             for s in found["skipped"]]
        # start_run runs here, after change-candidates, and only when a set is not too_recent (CR2 on #147). The plants make the two
        # earlier rules: a run that starts for every set, and a run that starts for a server that has only too recent sets.
        if any(item["state"] != "too_recent" for item in found["sets"]):
            if not start_run():
                return False
        for item in found["sets"]:
            if not review(server, item):
                return False
        return True

    def gate_entry(entry):
        # The replay holds one window (as_of and hours_back of the night), so it refuses the log reads of cr_read_samples for the two
        # gate windows, which end earlier. The driver reads each log for the night's window and gives it to the gate, which judges the
        # gate's own window (window_end and window_hours of the entry) from it, as it does a log that Lite gives for that window.
        logs = {}
        for collector in entry["collectors"]:
            read = step("morning-check-read-collection-log", {"server": entry["server"], "collector": collector,
                                                              "window_end": state["as_of"], "window_hours": hours})
            logs[collector] = (read or {}).get("collection_log") or {"status": "error", "message": "the log read gave no answer"}
        mapped = step("morning-check-lite-to-gate", {**entry, "collection_logs": logs})
        if not (mapped or {}).get("gate_input"):
            return {"status": "error", "continue": False}
        return gate_of(step("collection-health-gate", mapped["gate_input"]))

    def agent_steps(verdict):
        """Steps 12 and 13 for one verdict, as the on-call driver runs them: investigation-step with the finding, then check-input with
        the `check_finding` of change-verdict and the investigation, then number-check. Returns (investigation, number_check): the
        outputs of the two steps as they are, which change-note takes (#147 part 10c). The rules for the agent of the note (no agent when
        the answer has no summary, the summary kept for an answer with status `error` and a null number_check, `proposed_fix` from the
        fix) are change-note's, not the driver's. investigation is None when its step gave no output. number_check is None whenever the
        check did not run: the investigation did not continue, or check-input gave no input for it. Every body is a path or a constant
        per key, one level deep, as a workflow file can build it."""
        finding = verdict["finding"]
        if finding:
            env["models"].mkdir(parents=True, exist_ok=True)
            model = env["case"].model or KEPT
            (env["models"] / f"{finding['id']}.json").write_text(json.dumps(model(finding)), encoding="utf-8")
        investigation = step("investigation-step", {"finding": finding})
        number_check = None
        if (investigation or {}).get("continue") is True:
            if "number_check_skipped" in plants:
                number_check = {"status": "ok", "continue": True, "unsupported": []}
            else:
                checked = step("morning-check-check-input", {"finding": verdict["check_finding"], "investigation": investigation})
                if (checked or {}).get("continue") is True:
                    number_check = step("number-check", checked["number_check_input"])
        return investigation, number_check

    def review(server, item):
        """One set: begin_step, the reads and checks, the note, finish_step. Returns False when the run must end."""
        key = item["change_key"]

        def done(outcome):
            state["sets"].append({"server": server, "change_key": key, "state": item["state"], "outcome": outcome})
            state["outcomes"].append(outcome)
            return outcome not in ("ledger_failed", "write_failed", "write_left_file", "step_failed", "bad_input")

        if item["state"] == "too_recent" and "begin_step_for_too_recent" not in plants:
            return done("too_recent")
        # The claim step runs begin_step (CR3 on #147) and answers decision and attempts. When the note is already there it answers
        # already_noted and continue false (CR4), so no model step runs for the set.
        claim = step("change-review-claim", {"server": server, "change_key": key, "ledger_run_key": run["run_key"]})
        if (claim or {}).get("continue") is not True:
            word = (claim or {}).get("outcome") or "step_failed"
            if word == "ledger_failed":
                run["message"] = "; ".join((claim or {}).get("reasons") or [])
            if not (word == "held" and "held_goes_on" in plants) and not (word == "already_reviewed" and "already_done_writes" in plants) \
                    and not (word == "already_noted" and "already_noted_goes_on" in plants):
                return done(word)
        analysis = {"server": server, "as_of": state["as_of"], "set": item}
        gates = None
        if item["state"] == "ready":
            reads = step("change-review-read-samples", {"server": server, "as_of": state["as_of"], "window_hours": hours,
                                                        "windows": item["windows"]})
            if not (reads or {}).get("continue"):
                return done("step_failed")
            gates = {"baseline": gate_entry(reads["gate_entries"]["baseline"]),
                     "current_confirm": gate_entry(reads["gate_entries"]["current_confirm"])}
            analysis.update(gates=gates, server_start=reads["server_start"])
            if all(g["continue"] for g in gates.values()) or "gate_ignored" in plants:
                samples = step("change-samples", {"windows": item["windows"], "answers": reads["answers"]})
                checked = step("change-review-significance", {"metrics": (samples or {}).get("metrics")}) if samples else None
                if not (samples or {}).get("continue") or not (checked or {}).get("continue"):
                    return done("step_failed")
                analysis.update(samples=samples, results=checked["results"])
        verdict = step("change-verdict", analysis)
        if (verdict or {}).get("status") != "ok":
            return done("step_failed")
        # Steps 12 and 13 run only for a verdict that continued (CR5). The plants: an agent for a verdict that did not continue (its
        # finding is null, so the investigation step answers precondition), a note that gets no agent after a continuing verdict, and
        # a number check that is skipped while the text is kept.
        investigation = number_check = None
        if verdict.get("continue") is True or "agent_for_no_continue" in plants:
            investigation, number_check = agent_steps(verdict)
        if "agent_dropped" in plants:
            investigation = number_check = None
        note = step("change-note", {"server": server, "as_of": state["as_of"], "set": item, "gates": gates, "verdict": verdict,
                                    "investigation": investigation, "number_check": number_check})
        if (note or {}).get("status") != "ok":
            return done("step_failed")
        # The note step ends the claim itself (CR3): it gets the run key and the number of the claim, and no engine call is between.
        note_body = {"server": server, "change_key": key, "note": note["note"], "markdown": note["markdown"]}
        if "note_without_ledger" not in plants:
            note_body.update(ledger_run_key=run["run_key"], attempts=(claim or {}).get("attempts"))
        written = step("change-review-write-note", note_body)
        if (written or {}).get("outcome") == "ledger_failed":
            run["message"] = "; ".join(written.get("reasons") or [])
            if "finish_step_failure_ignored" not in plants:
                return done("ledger_failed") and False
            return done("noted")
        if (written or {}).get("continue") is True:
            return done(written["outcome"])
        return done((written or {}).get("outcome") or "step_failed")

    window_body = {"window_end": lite_replay_as_of(), "execution_id": execution_id}
    if engine:
        window_body["engine"] = engine
    window = step("change-review-run-window", window_body)
    if not (window or {}).get("continue"):
        run["outcome"] = (window or {}).get("outcome") or "step_failed"
        return run
    run["run_key"] = execution_id if "bare_run_key" in plants else window["ledger_run_key"]
    state["as_of"], hours = window["as_of"], window["window_hours"]

    state["started_by"] = window["started_by"]
    # start_run is not sent here: it follows change-candidates, for the first set that is worked (CR2 on #147).
    if "start_run_first" in plants and not start_run():
        return run

    listing = lite_call(env, "list_servers", {})
    run["calls"].append({"step": "lite:list_servers", "body": {}, "answer": listing, "continue": None})
    listed = step("morning-check-list-servers", {"list": listing})
    if not (listed or {}).get("continue"):
        word = "no_server" if (listed or {}).get("status") == "empty" else "step_failed"
        run["outcome"] = word
        state["stop"] = {"step": "morning-check-list-servers", "status": (listed or {}).get("status") or "error", "outcome": word}
        # CR2c on #147: a server list that failed starts the run, so the ledger holds a failed row. An empty list leaves no row (CR2).
        if failed_status(listed) and "failed_server_list_is_clean" not in plants and not start_run():
            return run
        return end_run()

    for entry in listed["servers"]:
        if not serve(entry["server"]):
            break
    if state.get("abort"):
        return run  # start_run stopped the run (no row, or already succeeded): no run report, no finish_run, the outcome is set
    run["outcome"] = state["outcomes"][-1] if state["outcomes"] else None
    return end_run()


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
            row["message"] = run["message"]  # only a run that ends on a refused finish_step has one, so no row of the fixture changes
        if "unbuilt" in run:
            row["unbuilt"] = run["unbuilt"]  # only a driver that builds a body of the agent steps in code has one (#147 part 10c)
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
    return {"format": 1, "night": NIGHT, "engine": "n8n", "workflow_name": WORKFLOW, "note": NOTE,
            "cases": {name: compact(row) for name, row in (whole or rows()).items()}}


def dump(doc):
    return json.dumps(doc, indent=1, sort_keys=True, ensure_ascii=True) + "\n"


if __name__ == "__main__":
    if sys.argv[1:] == ["--print"]:
        sys.stdout.buffer.write(dump(generate()).encode("ascii"))
    else:
        sys.exit("usage: python engines/change-review/tests/flow_driver_hand.py --print > engines/change-review/tests/parity-hand.json")
