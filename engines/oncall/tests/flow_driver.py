"""A reference driver of the on-call flow, as test code (#126 R5, R2, R8, #131).

It runs the steps through the step runner's run_step in the order of R5: pick, claim, window, the collection logs, the gate, the
investigation, the arguments of the report, the local report, then the submit inside the effect key `submit:<request_id>`, then
finish_run. Every step is the real step except in the case to-gate-stops, where morning-check-lite-to-gate is the stand-in
gate_stops.py (the real step stops only on an input that the window step never makes) (#123, C86.2). In every case
oncall-write-report and oncall-submit run through the wrappers write_report_to.py and submit_to.py (the real code, with the
report folder of the case), and correct-tool-allowed runs a copy of the investigation component with the tool added.
What the driver stands in for:

* Lite is a replay of lab-incident-1 (engines/lite-replay), one fresh replay for each run.
* The model is the recorded Claude CLI of lite-replay (model_wrapper.py), with the answer that the case writes.
* The ledger is a recording stub (LedgerStub). The live ledger is SQL Server, so the driver sends it the calls that
  engines/morning-check/ledger_step.py takes (start_run, begin_step, finish_step, finish_run: the run-ledger step carries all
  four since #133) and records each call and its answer. #155 moved the run_status choice into the ledger step.

The ledger run starts right after the claim answers claimed (Lite's claim is the lock, R2), so a poll with no open request and a
refused claim, and any error before the claim, make no ledger call and end clean with no finish_run (R1). Where R1 and R5
have no word, the driver names its own outcome: `ledger_failed` and `submit_in_progress` (begin_step answered in_progress or stale).
`investigation_failed` is the own outcome of oncall-investigation-check, the step that stops the run after the investigation (GW33
point 4 on #148). A step that gave no output is the runner-made stop {status error, outcome null} (GW33 point 3), as a file's
stop record makes it. A run that goes through sends finish_run with `stop: null`, as a file's flow does (GW33 point 1). A step that the
runner timed out or could not start makes run_step answer with a status other than 200, and the driver raises: no ledger call follows,
so a begun key stays begun.

`plants` is a set of names for the defective copies of single rules that test_oncall_flow.py runs (each must change the recorded
case). They are the only place the driver does something other than the rules above.
"""
import copy
import json
import os
import shutil
import sys
import tempfile
import threading
from contextlib import contextmanager
from pathlib import Path
from unittest import mock

HERE = Path(__file__).resolve().parent
ONCALL = HERE.parent
ROOT = ONCALL.parent.parent
sys.path.insert(0, str(ONCALL))
sys.path.insert(0, str(ROOT / "engines" / "lite-replay"))
sys.path.insert(0, str(ROOT / "engines" / "step-runner"))
import oc_common as oc  # noqa: E402
import ledger_step  # noqa: E402  (engines/morning-check, which oc_common puts on the path)
import step_records  # noqa: E402  (the same folder: failed_log is the text of a failed log read, #192, #210)
import claude_cli  # noqa: E402
import lite_replay  # noqa: E402
import step_runner  # noqa: E402

NIGHT = "lab-incident-1"
NIGHT_DIR = ROOT / "engines" / "lite-replay" / "nights" / NIGHT
TOKEN = "oncall-test-token"
ENGINE = "step-runner"
WORKFLOW = "oncall"
STALE_AFTER_SECONDS = 900
LIST_TOOL = "list_investigation_requests"
STEPS_FILE = ROOT / "engines" / "step-runner" / "steps-no-server.json"
PARITY = HERE / "parity.json"
GOOD_SUMMARY = ("Lite returned 4 blocked process reports for lab-f in the hour before the claim. One session was the head blocker "
                "in all of them, sleeping inside an open transaction, and the longest wait was {wait} ms.")


class LedgerError(Exception):
    """An error of a ledger procedure, with its number (50020 to 50023 for finish_run)."""


class LedgerStub:
    """A recording stand-in for the run ledger, with the decisions of components/run-ledger/README.md: start_run (started,
    restarted, resumed, already_succeeded), begin_step (go, already_done, in_progress, stale; a take over stores the limit of the
    caller), finish_step, and finish_run (50022 for succeeded or incomplete while a step of the run is started). `now` is a
    number of seconds that a test advances. Every call and its answer (or its error) is in `calls`."""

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
        # The word is picked as the ledger step picks it: from `stop` and `report` (part 3), or the old form's run_status as given.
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


class Case:
    """One case of the fixture: how the night is changed, whether another agent claimed first, the text of the model and how the
    allow list of the agent is changed. `model` is a function of the finding that returns the text of the answer, or None when the
    model must not be called. `runner` is added to the runner config of the case (a limit of the agent step), and `commands` maps a
    step name to the command that stands in for the step, as the wrappers of oncall-write-report and oncall-submit do (#148, part 8a:
    a case that stops a step the night cannot stop)."""

    def __init__(self, name, model=None, mutate=None, preclaim=False, tools=None, runner=None, commands=None):
        self.name, self.model, self.mutate, self.preclaim, self.tools = name, model, mutate, preclaim, tools
        self.runner, self.commands = runner or {}, commands or {}


def edit_json(path, change):
    doc = json.loads(path.read_text(encoding="utf-8"))
    change(doc)
    path.write_text(json.dumps(doc, indent=1), encoding="utf-8")


def with_earlier_report(night_dir):
    def change(doc):
        doc["_"]["brief"]["earlier_reports"] = [{"report_id": "0c4d9a6e-51b7-4e2a-8f13-a2b7d3c05e61", "unreviewed": True,
                                                 "self_attributed": True, "verdict": "real",
                                                 "summary": "A session held a lock and the longest wait was 88888 ms."}]
    edit_json(night_dir / "claim_investigation_request.json", change)


def with_collector_gap(night_dir):
    def change(doc):
        log = doc["lab-f/blocked_process_report"]
        oldest = log["runs"][-1]
        log["runs"] = [oldest]
        log["run_count"] = 1
        log["newest_returned_collection_time"] = log["oldest_returned_collection_time"] = oldest["collection_time"] + "Z"
    edit_json(night_dir / "get_collection_log.json", change)


def with_hints_that_are_no_list(night_dir):
    """The claim answer with brief.hints as text: investigation-request-to-finding refuses it (bad_input), and no step before it
    reads the hints."""
    def change(doc):
        doc["_"]["brief"]["hints"] = "not a list"
    edit_json(night_dir / "claim_investigation_request.json", change)


def model_text(wait):
    """The model's answer for a finding, from its summary and the wait it cites."""
    def answer(finding):
        window = {"server_name": finding["server"], "hours_back": 1, "as_of": finding["window_end"]}
        return {"tool_calls": [{"tool": t, "arguments": window} for t in
                               ("get_blocked_process_reports", "get_blocking_stats", "get_object_locking")],
                "answer": {"finding_id": finding["id"], "server": finding["server"], "window_start": finding["window_start"],
                           "window_end": finding["window_end"], "status": "ok", "verdict": "real",
                           "summary": GOOD_SUMMARY.format(wait=wait),
                           "evidence": [{"tool": "get_blocked_process_reports", "field": "reports_returned", "value": 4},
                                        {"tool": "get_blocking_stats", "field": "max_wait_ms", "value": wait}]}}
    return answer


CASES = [
    Case("submitted-report", model=model_text(67300)),
    Case("invented-number", model=model_text(99999)),
    Case("collector-gap", mutate=with_collector_gap),
    Case("already-claimed", preclaim=True),
    Case("correct-tool-allowed", model=model_text(67300), tools=["correct_investigation_report"]),
    Case("earlier-report-number", model=model_text(88888), mutate=with_earlier_report),
    # The stops that the file's on_false words decide (#148 part 8a, GW34): each is a case that the file's run must take as the
    # reference driver does, so a changed word in workflows/oncall.json fails one.
    # check-input answers unavailable after an investigation that went on (tool_data cut at a limit of 200 bytes): on_false go_on, so
    # the run goes on to the report and number-check, which has a `when` on check-input, does not run.
    Case("check-input-fails", model=model_text(67300), runner={"max_tool_data_bytes": 200}),
    # morning-check-lite-to-gate stops (a precondition, as it answers a bad input): on_false end, so the run ends with no report.
    Case("to-gate-stops", commands={"morning-check-lite-to-gate": ["python", "engines/oncall/tests/gate_stops.py"]}),
    # investigation-request-to-finding stops (bad_input): on_false end, so the run ends with no report.
    Case("finding-stops", mutate=with_hints_that_are_no_list),
]


@contextmanager
def environment(case, tmp, tools=None, reports=None):
    """A fresh replay of the incident night for the case, a runner config that points at it, and the steps. Yields an object with
    the folders, the url and the steps. The replay, the night folder and the model folder are all new for each call."""
    nights = tmp / "nights"
    shutil.copytree(NIGHT_DIR, nights / NIGHT)
    if case.mutate:
        case.mutate(nights / NIGHT)
    submit_file = tmp / "submitted.json"
    server = lite_replay.make_server(lite_replay.Replay(NIGHT, nights_dir=nights, submit_file=submit_file), 0)
    url = f"http://127.0.0.1:{server.server_address[1]}/"
    threading.Thread(target=server.serve_forever, daemon=True).start()
    runner_config = tmp / "runner.json"
    runner_config.write_text(json.dumps({
        "lite_mcp_url": url, "lite_token_command": [sys.executable, "-c", f"print('{TOKEN}')"],
        "claude_command": [sys.executable, str(HERE / "model_wrapper.py")], "model": "replay", **case.runner}), encoding="utf-8")
    steps = step_runner.load_steps(STEPS_FILE)
    for name, command in case.commands.items():
        steps[name] = {**steps[name], "command": command}
    for name, wrapper in (("oncall-write-report", "write_report_to.py"), ("oncall-submit", "submit_to.py")):
        steps[name] = {**steps[name], "command": ["python", "engines/oncall/tests/" + wrapper]}
    reports = Path(reports) if reports else tmp / "reports"
    if case.tools:
        component = tmp / "investigation-step"
        shutil.copytree(ROOT / "components" / "investigation-step", component)
        edit_json(component / "tools.json", lambda doc: doc["tools"].extend(case.tools))
        command = list(steps["investigation-step"]["command"])
        command[command.index("--component") + 1] = str(component)
        steps["investigation-step"] = {**steps["investigation-step"], "command": command}
    env = {"ONCALL_MODEL_ROOT": str(tmp / "models"), "ONCALL_REPORT_DIR": str(reports), "LITE_REPLAY_NIGHT": case.name}
    try:
        with mock.patch.dict(os.environ, env):
            yield {"url": url, "steps": steps, "runner_config": runner_config, "submit_file": submit_file, "step_configs": {},
                   "models": tmp / "models" / case.name / "model" / "investigation-step", "reports": reports,
                   "tmp": tmp, "case": case}
    finally:
        server.shutdown()
        server.server_close()


# The ends of the submit after which the driver frees the effect key with finish_step failed: the report surely did not go.
FREED_AFTER = ("submit_refused", "submit_not_served", "bad_input")

# Every (status, outcome) that the driver gave to ledger_end in this process, so a test can check each one against the ledger step.
STOPS_SEEN = set()


def end_of(status, outcome):
    """The ledger end of a stop, from oc.ledger_end. Every end that the driver picks comes from here (R5, the ruling on PR 161)."""
    STOPS_SEEN.add((status, outcome))
    return oc.ledger_end(status, outcome)


def ledger_step_end(status, outcome):
    """The end that the ledger step picks (finish_run, new form) for a stop with this status and outcome, the outcome being the only
    item of the outcome list."""
    doc = {"stop": {"step": "any", "status": status, "outcome": outcome}, "report": None, "outcomes": [outcome]}
    return ledger_step.pick_run_status(doc, WORKFLOW)[0]


def lite_call(env, name, arguments):
    return claude_cli.call_lite_tool(env["url"], TOKEN, name, arguments)


def clean_stop(out):
    return out is not None and out.get("status") in ("ok", "empty") and out.get("continue") is False


def log_entry(answer, bare=False):
    """What an entry of `collection_logs` holds for one log read, from the whole answer of the runner: the collection_log of its
    output when that is given (a non-empty one: an empty object, list or text is none, as step_records.collection_logs_of reads it),
    else the text of #192, step_records.failed_log. The driver does not write it any more (it sends the keyed `logs`, GW32 on
    #148). It stays for the morning check's n8n test, which compares the n8n export with it over many answers (#218). `bare` is
    the plant: the sentence with no stop line, as the flow wrote it before #210."""
    log = answer.get("output") if isinstance(answer, dict) else None
    given = log.get("collection_log") if isinstance(log, dict) else None
    if bare:
        return given or {"status": "error", "message": step_records.NO_LOG}
    return given or step_records.failed_log(answer)


def run_flow(env, ledger, execution_id, plants=()):
    """One run of the flow. Returns {calls, outcome, run_status, run_key}: `calls` is the ordered list of {step, body, answer,
    continue} (a call of Lite that the engine makes itself has the step name `lite:<tool>` and continue null)."""
    run_key = execution_id if "bare_run_key" in plants else f"{ENGINE}:{execution_id}"
    config = oc.load_config()
    run = {"calls": [], "outcome": None, "run_status": None, "run_key": run_key}
    state = {"started": False, "report": None}

    def step_doc(name, body):
        http_status, doc = step_runner.run_step(env["steps"][name], name, json.dumps(body).encode("utf-8"), ROOT,
                                                config_path=env["step_configs"].get(name, env["runner_config"]))
        if http_status != 200:
            raise RuntimeError(f"step {name} gave {http_status}: {doc.get('error')}")
        run["calls"].append({"step": name, "body": copy.deepcopy(body), "answer": doc["output"], "continue": doc["continue"]})
        return doc

    def step(name, body):
        return step_doc(name, body)["output"]

    def ledger_call(body):
        try:
            return ledger.call({**body, "run_key": run_key})
        except LedgerError:
            return None

    def finish(step_name, status, outcome, went_on=False):
        """Ends the run with finish_run in the form of part 3 (GW32 on #148): `stop` is {step, status, outcome} and `report` is the
        whole answer of investigation-report, or null when the run stopped before it (GW22a), and the ledger step picks the word
        (ledger_step.pick_run_status, which the stub calls). A run of this driver has one stop, so the stop that finish_run gets is
        that one (GW23: with more than one, the first failure, else the first clean stop). `step_name` is the step that stopped.
        `went_on` is the run that went through: every entry went on, so a file's flow sends `stop: null` (GW33 point 1), and the
        run's own outcome stays the word of the last step (submitted)."""
        if "success_end_always" in plants:
            status, outcome = "ok", "submitted"
        end_of(status, outcome)  # records the stop for the test that checks each end against the ledger step
        run["outcome"] = outcome
        if not state["started"]:
            return run  # a stop before the claim answered claimed: there is no run row to end
        body = {"call": "finish_run", "workflow_name": WORKFLOW,
                "stop": None if went_on else {"step": step_name, "status": status, "outcome": outcome}, "report": state["report"]}
        if "finish_run_run_status" in plants:  # the plant: the old form, the word chosen here instead of the stop and the report
            body = {"call": "finish_run", "workflow_name": WORKFLOW, "run_status": oc.ledger_end(status, outcome)}
        answer = ledger_call(body)
        # The answer is read, as the answer of change-review's cr_ledger.read_answer is: anything but {status: ok} is a refusal.
        ended = answer is not None if "finish_run_refusal_ignored" in plants else isinstance(answer, dict) and answer.get("status") == "ok"
        if ended:
            run["run_status"] = answer.get("run_status")
        else:
            run["outcome"] = "ledger_failed"  # the run row is not known to have ended: no run status is recorded
            run["message"] = f"finish_run for the stop {outcome} was not answered ok, so the run status is not recorded"
        return run

    def stop(out, step_name):
        out = out or {"status": "error", "outcome": None}  # a step with no output: the runner-made stop (GW33 point 3)
        return finish(step_name, out["status"], out.get("outcome"))

    lists = []
    for family in config["families"]:
        arguments = {"state": "open", "family": family}
        answer = lite_call(env, LIST_TOOL, arguments)
        run["calls"].append({"step": "lite:" + LIST_TOOL, "body": arguments, "answer": answer, "continue": None})
        lists.append(answer)
    pick = step("investigation-request-pick", {"lists": lists, "families": config["families"]})
    if not (pick or {}).get("continue"):
        return stop(pick, "investigation-request-pick")
    request_id = pick["request"]["request_id"]
    if env["case"].preclaim:
        lite_call(env, oc.CLAIM_TOOL, {"request_id": request_id, "agent_id": "another-agent"})
    claim_out = step("oncall-claim", {"request_id": request_id})
    if not (claim_out or {}).get("continue"):
        return stop(claim_out, "oncall-claim")
    claim = claim_out["claim"]

    # Lite's claim is the lock (R2), so the run row starts only now: a poll with no open request and a refused claim make no ledger
    # call at all (#131).
    # GW21: the keys of start_run. A poll has no scheduled time and no starter to name, and a file that leaves them out sends null for
    # both, so the ledger step reads the run as manual.
    started = ledger_call({"call": "start_run", "workflow_name": WORKFLOW, "scheduled_for": None, "started_by": None})
    if started is None and "failed_start_run_goes_on" not in plants:
        run["outcome"] = "ledger_failed"
        return run
    state["started"] = True
    if started is not None and started["decision"] == "already_succeeded":
        run["outcome"] = "already_succeeded"
        if "already_succeeded_fails" in plants:
            return finish("run-ledger", "error", "already_succeeded")
        return run

    window = step("oncall-window", {"claim": claim})
    if not (window or {}).get("continue"):
        return stop(window, "oncall-window")
    entry = {k: v for k, v in window["entry"].items() if k != "collection_logs"}
    logs = []
    for read in window["log_reads"]:
        # The keyed `logs` form of part 2a (GW32 on #148), as workflows/morning-check.json sends it: one record {row, log} for each
        # read, the row being the read's own input and the log the whole answer of the runner. The step keeps the collection_log of
        # an answer, or writes the text of #192 (step_records.failed_log) from the whole answer when it gives none (#210).
        answer = step_doc("morning-check-read-collection-log", read)
        logs.append({"row": read, "log": answer["output"] if "bare_log_text" in plants else answer})
    mapped = step("morning-check-lite-to-gate", {**entry, "logs": logs})
    if not (mapped or {}).get("gate_input"):
        return stop(mapped, "morning-check-lite-to-gate")
    gate = step("collection-health-gate", mapped["gate_input"])
    to_finding = step("investigation-request-to-finding", {"claim": claim, "max_brief_bytes": config["max_brief_bytes"]})
    if not (to_finding or {}).get("continue"):
        return stop(to_finding, "investigation-request-to-finding")

    investigation = number_check = None
    if (gate or {}).get("continue") is True or "gate_ignored" in plants:
        finding = to_finding["finding"]["finding"]
        env["models"].mkdir(parents=True, exist_ok=True)
        model = env["case"].model or model_text(67300)  # only a plant that skips the gate gets here with no answer written
        (env["models"] / f"{finding['id']}.json").write_text(json.dumps(model(finding)), encoding="utf-8")
        investigation = step("investigation-step", to_finding["finding"])
        # GW33 point 4: the stop at the investigation is a step of its own (the rule moved out of this driver), sent the body that a
        # file sends for the path `investigation.output`: the output itself, or null when the step gave no output (the runner's
        # answer has the key `output` with null then, so the path gives null and the key stays).
        if "investigation_check_skipped" in plants:  # the plant: the driver stops at investigation-step itself, as before the step
            if (investigation or {}).get("continue") is not True and (investigation or {}).get("status") in ("error", "precondition", None):
                return stop({"status": (investigation or {}).get("status") or "error", "outcome": "investigation_failed"}, "investigation-step")
        else:
            check = step("oncall-investigation-check", {"investigation": investigation})
            if (check or {}).get("continue") is not True:
                return stop(check, "oncall-investigation-check")
        if "unavailable_skips_report" in plants and (investigation or {}).get("status") == "unavailable":
            return finish("investigation-step", "unavailable", "investigation_unavailable")  # the plant: an unavailable answer ends the run with no report
        if "not_collected_skips_report" in plants and (investigation or {}).get("status") == "not_collected":
            return finish("investigation-step", "not_collected", "investigation_not_collected")  # the plant: a not_collected answer ends the run with no report
        if investigation.get("continue") is True:
            # GW32: the record of the finding is one answer of investigation-request-to-finding (check_finding), a path in a file.
            record = to_finding["check_finding"]
            if "check_finding_without_investigate" in plants:
                record = {k: v for k, v in record.items() if k != "investigate"}
            checked = step("morning-check-check-input", {"finding": record, "investigation": investigation})
            if (checked or {}).get("continue") is True:
                number_check = step("number-check", checked["number_check_input"])
    report_answer = step_doc("investigation-report", {"claim": claim, "gate": gate, "number_check": number_check,
                                                      "investigation": investigation})
    state["report"] = report_answer  # GW22a: finish_run sends the report step's whole answer
    report = report_answer["output"]
    if not (report or {}).get("continue"):
        return stop(report, "investigation-report")
    write_body = {"request_id": request_id, "report": report["submit"], "request": claim["brief"]["request"]}
    effect = {"call": "begin_step", "step_name": "oncall-submit", "effect_key": f"submit:{request_id}",
              "stale_after_seconds": 300 if "stale_300" in plants else STALE_AFTER_SECONDS,
              "take_over_stale": 0 if "stale_300" in plants else 1}
    submitting = {"submit": report["submit"]}
    if "submit_before_write" in plants:
        submitted = step("oncall-submit", submitting)
        write = step("oncall-write-report", write_body)
        if not (write or {}).get("continue"):
            return stop(write, "oncall-write-report")
        return finish("oncall-submit", submitted["status"], submitted.get("outcome"))
    write = step("oncall-write-report", write_body)
    if not (write or {}).get("continue"):
        return stop(write, "oncall-write-report")

    if "no_effect_key" in plants:
        submitted = step("oncall-submit", submitting)
        return finish("oncall-submit", submitted["status"], submitted.get("outcome"))
    began = ledger_call(effect)
    if began is None:
        run["outcome"] = "ledger_failed"
        if "failed_begin_step_incomplete" in plants:  # the plant: a clean stop with a word of the incomplete table (GW33 point 2)
            return finish("run-ledger", "ok", "submit_in_progress")
        return finish("run-ledger", "error", "ledger_failed")
    if began["decision"] == "already_done" and "already_done_submits" not in plants:
        return finish("run-ledger", "ok", "already_submitted")
    if began["decision"] not in ("go", "already_done"):
        return finish("run-ledger", "ok", "submit_in_progress")
    submitted = step("oncall-submit", submitting)
    key = {"effect_key": effect["effect_key"], "attempt": began["attempts"]}

    def finish_the_step(step_status):
        """Sends finish_step and reads its answer. A ledger that refuses it leaves the key begun, and finish_run succeeded or
        incomplete would be refused with 50022 while a step is started, so the flow ends ledger_failed and the run ends failed, the
        word that 50022 does not refuse (README of run-ledger: pass failed for a failed workflow). The step key stays started, for a person to clear or for a later run to take over after the stale limit
        (#193). Returns the run when it ended so, else None."""
        answer = ledger_call({"call": "finish_step", **key, "step_status": step_status})
        # The answer is read as the answer of finish_run is, and as change-review's cr_ledger.read_answer reads it: anything but
        # {status: ok} is a refusal, an error that the ledger gave as an answer included. The plant reads only a missing answer.
        read_as_ok = answer is not None if "finish_step_answer_read_as_not_none" in plants else isinstance(answer, dict) and answer.get("status") == "ok"
        if not read_as_ok and "finish_step_failure_ignored" not in plants:
            run["message"] = f"finish_step {step_status} for {effect['step_name']} ({effect['effect_key']}) failed, so the step stays begun"
            if "finish_step_failure_sends_no_finish_run" in plants:  # the plant: the ruling of PR 161, no finish_run
                run["outcome"] = "ledger_failed"
                return run
            return finish("run-ledger", "error", "ledger_failed")
        return None

    outcome = (submitted or {}).get("outcome")
    if (submitted or {}).get("continue") is True:
        return finish_the_step("finished") or finish("oncall-submit", submitted["status"], outcome, went_on=True)
    # The effect key is freed (finish_step failed) only when the report surely did not go: Lite refused it, did not serve the tool, or
    # the input was bad, so no call was made. Any other end (a failed call, a step that gave no output, a step that died after Lite
    # answered) may have reached Lite, so the key stays begun (README of run-ledger: no finish_step after an outcome that is not
    # known). The next run takes it over after the stale limit, and Lite's own key makes the second submit safe.
    freed = outcome in FREED_AFTER
    if "no_finish_step_after_refusal" in plants:
        freed = False
    if "freed_after_refused_only" in plants:
        freed = outcome == "submit_refused"
    if "old_submit_mapping" in plants:
        freed = outcome != "submit_failed"
    if "failed_submit_finishes_step" in plants and outcome == "submit_failed":
        freed = True
    if freed:
        return finish_the_step("failed") or stop(submitted, "oncall-submit")
    return stop(submitted, "oncall-submit")


def normalized(value, execution_id, tmp):
    """The value with the execution id, the temporary folder and the figures that differ run to run replaced."""
    tmp_text = str(tmp)
    variants = {tmp_text, tmp_text.replace("\\", "/"), tmp_text.replace("\\", "\\\\")}

    def walk(item, key=None):
        if isinstance(item, dict):
            return {k: ("<normalized>" if k in ("cost_usd", "duration_ms") and isinstance(v, (int, float)) else walk(v, k))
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


def read_json(path):
    return json.loads(path.read_text(encoding="utf-8")) if path.is_file() else None


def read_text(path):
    return path.read_text(encoding="utf-8") if path.is_file() else None


def play(case, plants=(), ledger=None, execution_id=None, after=None, dead_submit=False, reports=None, refused_submit=False,
         dying_submit=False, declined_submit=None, read_gives=None, silent_investigation=False):
    """Runs the case once from a fresh replay and returns its row of the fixture. `after` is a function of (env, ledger) that runs
    a flow first on the same replay (the second run of a night), and the row is the run that follows it. `dead_submit` points
    oncall-submit at a port that nothing listens on, so its call fails (outcome submit_failed). `refused_submit` points it at a
    second replay that holds no claim, so Lite answers lease_lost (outcome submit_refused). `reports` is a report folder that
    outlives the run, so a second run of a takeover sees the files of the first. `dying_submit` runs oncall-submit through
    submit_dies.py: it calls Lite, which holds the report, and the process ends with code 9 before it prints (no output).
    `declined_submit` ("not_served" or "bad_input") runs oncall-submit through submit_declines.py: it makes no call, and its answer
    is submit_not_served or bad_input (the two ends that free the effect key besides submit_refused). `read_gives` ("line" or "none")
    runs morning-check-read-collection-log through read_gives.py: the read stops with no collection_log, and the answer has a stop
    line (a message) or none, so the text of a failed log read (#192, #210) shows in the entry that goes to the gate.
    `silent_investigation` runs investigation-step through silent_step.py, a step that gives no output (GW33 points 3 and 4)."""
    import uuid
    execution_id = execution_id or str(uuid.uuid4())
    ledger = ledger or LedgerStub()
    with tempfile.TemporaryDirectory() as folder, environment(case, Path(folder), tools=case.tools, reports=reports) as env:
        other = None
        if dying_submit:
            env["steps"]["oncall-submit"] = {**env["steps"]["oncall-submit"], "command": ["python", "engines/oncall/tests/submit_dies.py"]}
        if silent_investigation:
            env["steps"]["investigation-step"] = {**env["steps"]["investigation-step"], "command": ["python", "engines/oncall/tests/silent_step.py"]}
        if read_gives:
            env["steps"]["morning-check-read-collection-log"] = {
                **env["steps"]["morning-check-read-collection-log"],
                "command": ["python", "engines/oncall/tests/read_gives.py", read_gives]}
        if declined_submit:
            env["steps"]["oncall-submit"] = {**env["steps"]["oncall-submit"],
                                             "command": ["python", "engines/oncall/tests/submit_declines.py", declined_submit]}
        if dead_submit or refused_submit:
            url = "http://127.0.0.1:9/"
            if refused_submit:
                other = lite_replay.make_server(lite_replay.Replay(NIGHT, nights_dir=Path(folder) / "nights"), 0)
                threading.Thread(target=other.serve_forever, daemon=True).start()
                url = f"http://127.0.0.1:{other.server_address[1]}/"
            config = Path(folder) / "other-lite.json"
            config.write_text(json.dumps({**json.loads(env["runner_config"].read_text(encoding="utf-8")), "lite_mcp_url": url}),
                              encoding="utf-8")
            env["step_configs"]["oncall-submit"] = config
        try:
            return play_in(env, case, plants, ledger, execution_id, after)
        finally:
            if other is not None:
                other.shutdown()
                other.server_close()


def play_in(env, case, plants, ledger, execution_id, after):
    """The run of `play`, and its row: the calls, the end, the file Lite got, and the final local files."""
    if after:
        after(env, ledger)
        ledger.calls.clear()
    run = run_flow(env, ledger, execution_id, plants)
    reports = env["reports"]
    request_id = json.loads((NIGHT_DIR / "investigation.json").read_text(encoding="utf-8"))["request_id"]
    row = {"calls": run["calls"], "outcome": run["outcome"], "run_status": run["run_status"], "run_key": run["run_key"],
           "submit_file": read_json(env["submit_file"]), "report_md": read_text(reports / f"{request_id}.md"),
           "report_json": read_json(reports / f"{request_id}.json"), "ledger": ledger.calls}
    if "message" in run:
        row["message"] = run["message"]  # only a run that ends on a failed finish_step has one, so no row of the fixture changes
    return normalized(row, execution_id, env["tmp"])


def second_run_setup(env, ledger):
    run_flow(env, ledger, "setup-run")


def generate():
    """The whole fixture: the cases of CASES, and a second run with no open request, each from a fresh replay."""
    cases = {c.name: play(c) for c in CASES}
    cases["second-run-no-open-request"] = play(CASES[0], after=second_run_setup)
    return {"format": 1, "night": NIGHT, "engine": ENGINE, "workflow_name": WORKFLOW, "agent_id": oc.load_config()["agent_id"],
            "cases": cases}


def dump(doc):
    return json.dumps(doc, indent=1, sort_keys=True, ensure_ascii=True) + "\n"


if __name__ == "__main__":
    if sys.argv[1:] == ["--print"]:
        sys.stdout.buffer.write(dump(generate()).encode("ascii"))
    else:
        sys.exit("usage: python engines/oncall/tests/flow_driver.py --print > engines/oncall/tests/parity.json")
