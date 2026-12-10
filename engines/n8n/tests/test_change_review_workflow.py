"""The wiring test of the change review workflow, engines/n8n/workflows/change-review.json (#147 part 8).

    python engines/n8n/tests/test_change_review_workflow.py

The export is run offline by n8n_offline.py (the nodes in the order of the connections, every expression evaluated by `node`), with the
real steps of the step runner, the replay of Lite of lab-change-1 and the recording ledger stub of
engines/change-review/tests/flow_driver.py, the reference driver, in place of SQL Server. Each case of the driver (its night folder, its
runner config, its edited body) is played through the export, and the row that comes out is compared whole with the same case in
engines/change-review/tests/parity.json: calls, notes, run_report, ledger, outcome, run_status and run_key. The fixture's run keys are
already n8n's. A case that differs prints one FLAG line with the first path that differs; the file exits 1 on any FLAG.

What the export does that the driver does in code: the ledger calls go to the run-ledger step (the driver calls its stub), and
finish_run is sent in its new form (stop, report, outcomes), so the ledger step picks the word by the one table. The test runs
ledger_step.run_ledger itself over the stub, so the stub holds the calls of the fixture. The two steps that call the ledger themselves
(change-review-claim and change-review-write-note) run in this process over the same stub, as the driver runs them. The agent steps (12 and 13, #147
part 10b) run in the export for a verdict that continues, as in the driver, over the recorded model of the case.

The general static rules are those of the on-call test (test_oncall_workflow.static_problems), run here on this export.

CR5 (#147): the export sends `trigger` in the run window body, schedule from the schedule trigger and webhook from the webhook. The rows
are played from the webhook and compared without that field (the one allowed difference in the body), and each run must have sent
`webhook`. Three cases start at the schedule trigger (one for each node that sends start_run) and check that the run window answers
scheduled_for as the start of the hour and started_by schedule, that start_run carries both, and that the rest is the fixture's row.

Live cases (LIVE, round 1 of #235): the refusals of the ledger and the run window stop are in no row of parity.json, so each is the export
against the reference driver run live on its own recording stub, whole row compared: start_run down and already_succeeded at each of the
three start_run nodes, begin_step, finish_step and finish_run down, a window_end that is not a time, and a run report step that ends with
no output on a night with no stop. For the three ends that have one the driver's `message` is left out of the compare (the export does not
build it), and the case checks that the driver has a message and the export has none.

Plants (PLANTS): one changed node each, run alone against the case that must catch it. A plant that its case does not catch is a FLAG.
The checks that print PASS for a plant pass when the case found a problem. `case_attempt_of_a_takeover` is the one case that is not a
row of parity.json: a key that an earlier attempt left failed gives attempts 2, and the note step must send that to finish_step.
"""
import copy
import importlib.util
import json
import os
import re
import sys
from pathlib import Path

HERE = Path(__file__).resolve().parent
ROOT = HERE.parents[2]
sys.path.insert(0, str(HERE))
import test_oncall_workflow as oncall  # noqa: E402  (first: it loads the on-call flow_driver under the name flow_driver)
import n8n_offline  # noqa: E402

# The change review driver has the same file name as the on-call one, so it is loaded under its own name.
_spec = importlib.util.spec_from_file_location("change_review_flow_driver", ROOT / "engines" / "change-review" / "tests" / "flow_driver_hand.py")
d = importlib.util.module_from_spec(_spec)
sys.modules[_spec.name] = d
_spec.loader.exec_module(d)

WORKFLOW_FILE = ROOT / "engines" / "n8n" / "workflows" / "change-review.json"
PARITY = json.loads(d.PARITY.read_text(encoding="utf-8"))
LIMITS = oncall.STEP_LIMITS  # steps.json, which holds every step that the export calls (the four change-* components included)
TRIGGERS = ["Run by webhook", "Every hour"]
LOCAL = ("change-review-claim", "change-review-write-note")


def read_tsql(tsql):
    """The arguments of the T-SQL that ledger_step.py built, as the driver's stub reads them."""
    return {m.group(1): m.group(2) if m.group(2) is not None else int(m.group(3)) for m in d.TSQL_ARGUMENT.finditer(tsql)}


def stub_in_place_of_sqlcmd(ledger, report=None):
    """A sqlcmd_call for ledger_step: begin_step and finish_step as the driver's reader does it, and start_run and finish_run, which the
    driver's stub does not get as T-SQL. The stub keeps the call as the fixture holds it: start_run with its started_by and finish_run with
    the workflow name and the report (the T-SQL carries neither: `report` is the one that the export sent to the ledger step, #147 part
    10a, so a wrong report on a stop, which the word failed hides, is in the row)."""
    base = d.stub_in_place_of_sqlcmd(ledger)

    def sqlcmd_call(procedure, tsql, settings):
        if procedure not in ("start_run", "finish_run"):
            return base(procedure, tsql, settings)
        args = read_tsql(tsql)
        body = {"call": procedure, **args}
        if procedure == "finish_run":
            body["workflow_name"] = d.WORKFLOW
            body["report"] = copy.deepcopy(report)
        try:
            answer = ledger.call(body)
        except d.LedgerError as e:
            raise d.ledger_step.LedgerFailure("error", f"{procedure} failed: {e}") from None
        if procedure == "start_run":
            return [answer["decision"], args["run_key"], args["workflow_name"], "NULL", "t", "started", "1", args["started_by"]]
        return ["1", args["run_key"], args["run_status"], "t"]
    return sqlcmd_call


def with_stub(ledger, kind, function, report=None):
    """Runs function() with ledger_step.sqlcmd_call over the stub (patched by hand and put back)."""
    saved = d.ledger_step.sqlcmd_call
    d.ledger_step.sqlcmd_call = stub_in_place_of_sqlcmd(ledger, report) if kind is None else d.stub_in_place_of_sqlcmd(ledger, kind == "note-dies")
    try:
        return function()
    finally:
        d.ledger_step.sqlcmd_call = saved


def local_step(env, ledger, name, body):
    """The claim step and the note step, in this process over the stub, answered as the runner answers a step (the driver's local_step)."""
    note_dir = os.environ["CR_NOTE_DIR"]
    body = json.loads(json.dumps(body))

    def go():
        if name == "change-review-claim":
            return d.cr_claim.run(body, d.cr.load_config(), note_dir=note_dir, settings={})
        return d.cr_write_note.run(body, d.cr.load_config(), note_dir=note_dir, settings={})
    try:
        out = with_stub(ledger, "note-dies" if name == "change-review-write-note" and env["kind"] == "note-dies" else "note", go)
    except d.StepDied:
        return {"output": None, "continue": False, "exit_code": 9}
    return {"output": out, "continue": out["continue"] is True, "exit_code": 0 if out["continue"] is True else 1}


SEEN = []  # the trigger field of each run window body that the export sent, in order (play empties it)


def make_run_flow(workflow, start="Run by webhook"):
    """A replacement for flow_driver.run_flow that runs the export, started at the trigger `start`: the webhook, or the schedule."""
    def run_flow(env, ledger, execution_id, plants=(), engine=None):
        run = {"calls": [], "outcome": None, "run_status": None, "run_key": None}

        def step(name, body):
            sent = body
            if name == "change-review-run-window":
                # CR5: the trigger is the one field of the run window body that the fixture does not have. The step gets it, and the row
                # does not hold it, so every other field of the body is still compared with the fixture's.
                SEEN.append(body.get("trigger"))
                body = {k: v for k, v in body.items() if k != "trigger"}
            if name == "run-ledger":
                # The call of the ledger is not a step of the fixture: its calls are in `ledger`. The step answers as the runner does.
                out = with_stub(ledger, None, lambda: d.ledger_step.run_ledger(json.loads(json.dumps(body)), {}, settings={}),
                                report=json.loads(json.dumps(body)).get("report"))
                return {"output": out, "continue": out["continue"], "exit_code": 0}
            if name == "investigation-step" and body.get("finding"):
                # The recorded answer of the model for this finding, written as the driver's agent_steps writes it (the model is test data
                # of the case: the one of the case, or the driver's KEPT), so the recorded Claude CLI finds it under ONCALL_MODEL_ROOT.
                finding = body["finding"]
                env["models"].mkdir(parents=True, exist_ok=True)
                (env["models"] / f"{finding['id']}.json").write_text(json.dumps((env["case"].model or d.KEPT)(finding)), encoding="utf-8")
            edit = env["case"].body_edit
            if edit and edit[0] == name:
                body = edit[1](copy.deepcopy(body))
            if name in LOCAL:
                doc = local_step(env, ledger, name, body)
            else:
                # A status other than 200 is not a stop: the HTTP Request node has "Never Error", so n8n reads the body as the answer.
                _, doc = d.step_runner.run_step(env["steps"][name], name, json.dumps(sent if name == "change-review-run-window" else body).encode("utf-8"),
                                                d.ROOT, config_path=env["runner_config"])
            run["calls"].append({"step": name, "body": copy.deepcopy(body), "answer": doc["output"], "continue": doc.get("continue")})
            return doc

        def lite(tool, arguments):
            answer = d.lite_call(env, tool, arguments)
            run["calls"].append({"step": "lite:" + tool, "body": arguments, "answer": answer, "continue": None})
            return answer

        offline = n8n_offline.Run(workflow, step, lite, execution_id)
        # The webhook hands over its body. A schedule trigger has no body, so a run from it would end its window at the clock, and the night
        # that the replay holds (March) would not fit it: the test gives the schedule start the same window_end, which the export reads in
        # Settings from either trigger. What the schedule start changes is `trigger`, read from which trigger ran.
        order = offline.run(start=start, item={"body": {"window_end": d.lite_replay_as_of()}})
        last = offline.seen[order[-1]]["items"][0]  # a node that ends the run says outcome, and run_status and run_key when it has them
        run.update(outcome=last.get("outcome"), run_status=last.get("run_status"), run_key=last.get("run_key"))
        return run
    return run_flow


def play(workflow, case, start="Run by webhook", **options):
    saved = d.run_flow
    d.run_flow = make_run_flow(workflow, start)
    SEEN.clear()
    try:
        return d.play(case, **options)
    finally:
        d.run_flow = saved


def trigger_problems(start):
    """CR5: each run window body of the run carries the trigger that started it (and the run made at least one)."""
    want = "schedule" if start == "Every hour" else "webhook"
    return [] if SEEN and all(t == want for t in SEEN) else [f"the run window body carries trigger {SEEN}, and the run was started by the {want} trigger"]


def case_row(wf, name, start="Run by webhook", normalize=None):
    """The row of the case, made by the export, against the row of the fixture. The run window body is compared without its trigger
    field (the one allowed difference there), and the trigger it carried must be the one that started the run."""
    options = {"after": d.second_run_setup} if name == "second-run-already-reviewed" else {}
    case = d.CASES[0] if name == "second-run-already-reviewed" else next(c for c in d.CASES if c.name == name)
    got = play(wf, case, start, **options)
    problems = trigger_problems(start)
    if problems:
        return problems
    return compare_row(normalize(got) if normalize else got, name, case, options)


def compare_row(got, name, case, options):
    if d.compact(got) == PARITY["cases"][name]:
        return []
    # JavaScript writes 3.0 as 3, so a number that went through the export and came back to a step is an int where the driver has a float,
    # and the text of a long part (a digest in the fixture) differs by those characters. The row is then compared with the row of the
    # reference driver, run live, with every JSON text read as the document it holds (oncall.canon) and 3 equal to 3.0. That row is the
    # one the fixture holds, so the fixture is checked against the driver first.
    want = d.play(case, **options)
    if d.compact(want) != PARITY["cases"][name]:
        return [f"the reference driver no longer makes the row of parity.json: {oncall.where(d.compact(want), PARITY['cases'][name])}"]
    problems = oncall.differences(name, got, want)
    # #249: the files of the notes are compared as the text they are, not as the documents they hold: a number that JavaScript wrote as 300
    # where the driver wrote 300.0 is a note whose text differs by engine, and the compare above reads both as 300.
    return problems or [f"notes {path}: the text of the file differs from the driver's (#249), first at {text_difference(got['notes'].get(path), want['notes'][path])}"
                        for path in sorted(want["notes"]) if got["notes"].get(path) != want["notes"][path]]


def text_difference(got, want):
    """Where two texts first differ: the offset and what each holds there."""
    got = got or ""
    at = next((i for i, (a, b) in enumerate(zip(got, want)) if a != b), min(len(got), len(want)))
    return f"{at}: export {got[max(0, at - 30):at + 20]!r}, driver {want[max(0, at - 30):at + 20]!r}"


SCHEDULED = ["noted", "changes-not-watched-read", "server-list-failed"]  # a start_run at each of the three nodes that send one


def as_manual(row):
    """The row of a run that the schedule started, as the fixture holds the same case (a manual run): the one field pair that a schedule run
    sets differently, in the answer of the run window and in the start_run entry of the ledger."""
    row = copy.deepcopy(row)
    for call in row["calls"]:
        if call["step"] == "change-review-run-window":
            call["answer"].update(scheduled_for=None, started_by="manual")
    for entry in row["ledger"]:
        if entry["call"]["call"] == "start_run":
            entry["call"].pop("scheduled_for", None)
            entry["call"]["started_by"] = "manual"
    return row


def case_schedule(wf, name):
    """CR5: a run that the schedule trigger started. The run window answers scheduled_for as the start of the hour and started_by
    schedule, the start_run body carries both, and the rest of the row is the fixture's (the case read as a manual run)."""
    case = next(c for c in d.CASES if c.name == name)
    got = play(wf, case, "Every hour")
    problems = trigger_problems("Every hour")
    window = next(c for c in got["calls"] if c["step"] == "change-review-run-window")["answer"]
    if not re.fullmatch(r"\d{4}-\d\d-\d\dT\d\d:00:00Z", str(window.get("scheduled_for"))):
        problems.append(f"the run window answers scheduled_for {window.get('scheduled_for')!r}, not the start of an hour")
    if window.get("started_by") != "schedule":
        problems.append(f"the run window answers started_by {window.get('started_by')!r}, not schedule")
    starts = [e["call"] for e in got["ledger"] if e["call"]["call"] == "start_run"]
    wanted = str(window.get("scheduled_for")).replace("Z", "+00:00")
    if len(starts) != 1 or starts[0].get("started_by") != "schedule" or starts[0].get("scheduled_for") != wanted:
        problems.append(f"the start_run body needs started_by schedule and scheduled_for {wanted}: {starts}")
    return problems or compare_row(as_manual(got), name, case, {})


def case_attempt_of_a_takeover(wf):
    """The note step gets the attempts of the claim: a key that an earlier attempt left failed is taken over with attempt 2, and the stub
    refuses a finish_step with another number (the claim step answers attempts 2, and the note step sends that to finish_step)."""
    key = next(c["call"]["effect_key"] for c in PARITY["cases"]["noted"]["ledger"] if c["call"]["call"] == "begin_step")
    ledger = d.LedgerStub()
    ledger.steps[key] = {"status": "failed", "run_key": "an-earlier-run", "attempts": 1, "began": 0.0, "stale_after": 1800}
    got = play(wf, next(c for c in d.CASES if c.name == "noted"), ledger=ledger)
    sent = [(c["call"]["attempt"], c["call"]["step_status"], c["answer"]["status"]) for c in got["ledger"] if c["call"]["call"] == "finish_step"]
    return (trigger_problems("Run by webhook") + oncall.differences("finish_step", sent, [(2, "finished", "ok")]) +
            oncall.differences("end", (got["outcome"], got["run_status"]), ("noted", "succeeded")))


def without_change_key(body):
    body.pop("change_key", None)
    return body


# Not a row of parity.json: a claim that is refused as bad input (the body has no change_key) on a night with two ready sets. The set ends
# with the word bad_input and the run does not go on to the second set. The row is the reference driver's own, run live.
CLAIM_BAD_INPUT = d.Case("claim-bad-input", mutate=d.with_trace_flag("2026-03-09T20:00:00.0000000Z"), body_edit=("change-review-claim", without_change_key))


def case_claim_bad_input(wf):
    got = play(wf, CLAIM_BAD_INPUT)
    claims = [c for c in got["calls"] if c["step"] == "change-review-claim"]
    problems = trigger_problems("Run by webhook")
    if len(claims) != 1:
        problems.append(f"a claim that answers bad_input ends the run: {len(claims)} claim calls were made, not 1")
    return problems + oncall.differences("claim-bad-input", got, d.play(CLAIM_BAD_INPUT))


def ledger_down(call):
    def setup(ledger):
        ledger.failing = {call}
    return setup


def run_succeeded(ledger):
    ledger.runs["n8n:fixedrun"] = "succeeded"


class AsOf:
    """Holds the end of the window that the engine passes (the driver and the export both read d.lite_replay_as_of at the start of a run),
    patched by hand and put back."""

    def __init__(self, value):
        self.value, self.saved = value, None

    def __enter__(self):
        self.saved, d.lite_replay_as_of = d.lite_replay_as_of, lambda: self.value

    def __exit__(self, *exc):
        d.lite_replay_as_of = self.saved


# M1 and M2 of round 1 on #235: the refusals of the ledger and the run window stop, which no row of parity.json holds. Each is the export against
# the reference driver, run live on its own recording stub (the on-call test's case_ledger_down and case_already_succeeded shape), over the
# case whose first start_run is at the node: label -> (case, the stub's setup, the end the driver makes: (outcome, run_status), window_end,
# whether the driver's `message` is left out of the compare). The driver builds `message` (why the run ended ledger_failed) and the export
# does not (the PR says so): that field is the one allowed difference, and it is left out for the three ends that have it.
SITE_CASE = {"Sets": "noted", "Stop": "changes-not-watched-read", "List stop": "server-list-failed"}
LIVE = {}
for _site, _case in SITE_CASE.items():
    LIVE[f"start_run down at {_site}"] = (_case, ledger_down("start_run"), ("ledger_failed", None), None, False)
    LIVE[f"already_succeeded at {_site}"] = (_case, run_succeeded, ("already_succeeded", None), None, False)
LIVE.update({
    "begin_step down": ("noted", ledger_down("begin_step"), ("ledger_failed", "failed"), None, True),
    "finish_step down": ("noted", ledger_down("finish_step"), ("ledger_failed", "failed"), None, True),
    "finish_run down": ("noted", ledger_down("finish_run"), ("ledger_failed", None), None, True),
    "run window stop": ("noted", None, ("bad_input", None), "not-a-time", False),
    # M3: the run report step dies on a night with no stop. Not the ledger's: no refusal, the run ends with the report as the failure
    "run report ends with no output": ("report-no-output", None, ("noted", "failed"), None, False),
})
REPORT_NO_OUTPUT = d.Case("report-no-output", step_edit=("change-review-write-run-report", d.with_no_output))


def case_live(wf, label):
    """The export against the reference driver on the same ledger set up the same way: the whole row, without the driver's `message` where
    the label says so (the first path that differs is printed), and the end that the driver makes must be the one that the label names."""
    name, setup, end, window_end, drop_message = LIVE[label]
    case = REPORT_NO_OUTPUT if name == "report-no-output" else next(c for c in d.CASES if c.name == name)
    ledgers = [d.LedgerStub(), d.LedgerStub()]
    for ledger in ledgers:
        if setup:
            setup(ledger)
    with AsOf(window_end or d.lite_replay_as_of()):
        want = d.play(case, ledger=ledgers[0], execution_id="fixedrun")
        got = play(wf, case, ledger=ledgers[1], execution_id="fixedrun")
    problems = trigger_problems("Run by webhook")
    if (want["outcome"], want["run_status"]) != end:
        return problems + [f"{label}: the reference driver ends {(want['outcome'], want['run_status'])}, and the case needs {end}"]
    if drop_message:
        if not want.get("message") or "message" in got:
            return problems + [f"{label}: the driver's row has a message ({want.get('message')!r}) and the export's row has none ({got.get('message')!r})"]
        want = {k: v for k, v in want.items() if k != "message"}
    return problems + oncall.differences(label, got, want)


def case_static(wf):
    problems = oncall.static_problems(wf, LIMITS, ["list_servers"], TRIGGERS)
    nodes = {n["name"]: n for n in wf["nodes"]}
    hook, schedule = nodes["Run by webhook"], nodes["Every hour"]
    if (hook["parameters"].get("authentication") != "headerAuth" or hook["parameters"].get("path") != "change-review" or
            hook["credentials"]["httpHeaderAuth"] != {"id": "morningCheckHook001", "name": "Morning check webhook key"}):
        problems.append("the webhook needs the path change-review and Header Auth with the credential Morning check webhook key")
    if schedule.get("disabled") is not True or schedule["parameters"]["rule"]["interval"] != [{"field": "cronExpression", "expression": "0 * * * *"}]:
        problems.append("the schedule is switched off and fires at the start of each hour (cr_run_window: scheduled_for is the start of the hour)")
    for n in wf["nodes"]:
        if n["type"].endswith("mcpClient") and n["credentials"] != {"httpBearerAuth": {"id": "liteMcpToken0001", "name": "Lite MCP token"}}:
            problems.append(f"{n['name']}: the call of Lite uses the credential Lite MCP token")
    if wf["name"] != "lab: change review" or wf["active"] is not False:
        problems.append("the workflow is named lab: change review and saved inactive")
    return problems


# ------------------------------------------------------------------------------------------------------------ the plants
# One changed node each, run alone: the named case must catch it (print a problem), or the plant is a FLAG. A plant that no case can
# catch has no entry; the notes after the list say which.

node, body_replace, condition_replace, row_replace, reroute = oncall.node, oncall.body_replace, oncall.condition_replace, oncall.row_replace, oncall.reroute


def both(*changes):
    def change(wf):
        for each in changes:
            each(wf)
    return change


NOT_OK_OR_EMPTY = "!['ok', 'empty'].includes($json.output?.status)"
START_RUN_SITES = ["Sets, start run", "Stop, start run", "List stop, start run"]

# (what the plant changes, the change, (the kind of case that must fail, its name))
PLANTS = [
    # CR2: start_run only when a set is not too_recent
    ("start_run is sent for a server that has only a too_recent set", condition_replace("Run starts first?", "$json.word === 'changes_not_watched'",
                                                                                       "$json.word === 'changes_not_watched' || $json.word === 'too_recent'"), ("row", "too-recent")),
    ("start_run is sent for a night with no change", condition_replace("Run starts first?", "$json.word === 'changes_not_watched'",
                                                                      "$json.word === 'changes_not_watched' || $json.word === 'no_change'"), ("row", "no-change")),
    ("start_run is sent for an empty server list", condition_replace("List failed?", NOT_OK_OR_EMPTY.replace("$json.output?.status", "$json.st.stop.status"), "true"),
     ("row", "no-server")),
    # CR2b: a changes_not_watched stop sends start_run first
    ("start_run is skipped on a changes_not_watched stop", condition_replace("Run starts first?", "$json.word === 'changes_not_watched' || $json.failed === true",
                                                                         "$json.failed === true && $json.word !== 'changes_not_watched'"), ("row", "changes-not-watched-read")),
    ("the stop without a gate input is read as clean", both(row_replace("Word, not watched", "word", "'changes_not_watched'", "'no_change'"),
                                                           row_replace("Word, not watched", "failed", "true", "false")), ("row", "changes-not-watched-no-gate-input")),
    ("the stop of a missing Lite client is read as clean", both(row_replace("Word, read changes", "word", "$json.output?.outcome ?? 'step_failed'", "'no_change'"),
                                                              row_replace("Word, read changes", "failed", NOT_OK_OR_EMPTY, "false")), ("row", "changes-not-watched-no-client")),
    ("the stop of a cut window is read as clean", both(row_replace("Word, candidates", "word", "$json.output?.outcome ?? 'step_failed'", "'no_change'"),
                                                      row_replace("Word, candidates", "failed", NOT_OK_OR_EMPTY, "false")), ("row", "changes-not-watched-window")),
    ("the gate of the server is not given to change-candidates", body_replace("Candidates", "continue: $('Server gate').first().json.output?.continue === true", "continue: true"),
     ("row", "changes-not-watched-gate")),
    # CR2c: a failure before the first set is not a clean night
    ("read-changes bad_input is read as clean", row_replace("Word, read changes", "failed", NOT_OK_OR_EMPTY, "!['ok', 'empty', 'precondition'].includes($json.output?.status)"),
     ("row", "read-changes-bad-input")),
    ("read-changes with no output is read as clean", row_replace("Word, read changes", "failed", NOT_OK_OR_EMPTY, "$json.output?.status !== undefined && " + NOT_OK_OR_EMPTY),
     ("row", "read-changes-no-output")),
    ("change-candidates with no output is read as clean", row_replace("Word, candidates", "failed", NOT_OK_OR_EMPTY, "$json.output?.status !== undefined && " + NOT_OK_OR_EMPTY),
     ("row", "candidates-no-output")),
    ("a failed server list is read as clean", condition_replace("List failed?", NOT_OK_OR_EMPTY.replace("$json.output?.status", "$json.st.stop.status"), "false"),
     ("row", "server-list-failed")),
    # finish_run
    ("finish_run is not sent", reroute("Run started?", 0, "Run ended, no run row"), ("row", "noted")),
    ("finish_run is sent succeeded after a failed stop", body_replace("End run", "...$json.finish", "run_status: 'succeeded'"), ("row", "read-changes-bad-input")),
    ("finish_run is sent with no outcomes", row_replace("Report answer", "finish", "$('Closing state').first().json.st.stop ? null : $('Closing state').first().json.st.outcomes", "[]"),
     ("row", "noted")),
    # the loops
    ("the loop over the sets stops after the first set", condition_replace("Sets go on?", "$json.st.ended !== true", "false"), ("row", "cannot-place")),
    # #147 part 10a: a night of three servers (the set on the middle one), and the report that finish_run gets on a stop
    ("the loop over the servers stops after the first server", condition_replace("Servers go on?", "$json.st.ended !== true", "false"),
     ("row", "three-servers-the-middle-has-a-set")),
    ("the loop over the servers stops after the last set of a server", row_replace("After sets", "st", "$('Set done').first().json.st", "{ ...$('Set done').first().json.st, ended: true }"),
     ("row", "three-servers-the-middle-has-a-set")),
    ("finish_run on a stop gets an empty report", row_replace("Report answer", "finish", "? null : { exit_code: $json.exit_code, output: $json.output }",
                                                            "? {} : { exit_code: $json.exit_code, output: $json.output }"), ("row", "server-list-failed")),
    ("the word of a set is always noted", row_replace("Set done", "st", "outcome: $json.word", "outcome: 'noted'"), ("row", "ready-beside-too-recent")),
    ("a set that the claim refused does not end the run", row_replace("Set done", "st", "'step_failed', 'bad_input'", "'step_failed'"), ("claim", None)),
    # the claim and the note
    ("the attempts of the claim are not given to the note step", body_replace("Write note", "attempts: $('Claim').first().json.output.attempts", "attempts: 1"), ("takeover", None)),
    ("a refused claim goes on", condition_replace("Claimed?", "$json.output?.continue === true", "true"), ("row", "second-run-already-reviewed")),
    # the gates and the checks
    ("the gates of a set are ignored", condition_replace("Gates passed?", "$json.gates.baseline.continue === true && $json.gates.current_confirm.continue === true", "true"),
     ("row", "current-gate-fails")),
    ("the current gate answers continue true whatever it says", row_replace("Current gate answer", "gate", "continue: $json.output?.continue === true", "continue: true"), ("row", "current-gate-fails")),
    ("a check of one metric that says continue false stops the set", condition_replace("Checks passed?", "$json.output?.continue === true",
                                                                                      "$json.output?.continue === true && $json.output.results.every((r) => r.continue === true)"),
     ("row", "noted")),
    # CR5: the trigger
    ("the trigger is dropped from the run window body", body_replace("Window", "trigger: $('Settings').first().json.trigger, ", ""), ("row", "noted")),
    ("the trigger is always webhook", row_replace("Settings", "trigger", "$('Every hour').isExecuted ? 'schedule' : 'webhook'", "'webhook'"), ("schedule", "noted")),
    ("the trigger is always schedule", row_replace("Settings", "trigger", "$('Every hour').isExecuted ? 'schedule' : 'webhook'", "'schedule'"), ("row", "noted")),
    ("the trigger is read from the webhook body", row_replace("Settings", "trigger", "$('Every hour').isExecuted ? 'schedule' : 'webhook'", "$json.body ? 'webhook' : 'schedule'"), ("schedule", "noted")),
] + [
    (f"{site} drops scheduled_for", body_replace(site, "...($('Window').first().json.output.scheduled_for ? { scheduled_for: $('Window').first().json.output.scheduled_for } : {})", ""),
     ("schedule", {"Sets, start run": "noted", "Stop, start run": "changes-not-watched-read", "List stop, start run": "server-list-failed"}[site]))
    for site in START_RUN_SITES
] + [
    # M1 of round 1 (#235): a refused start_run goes on, an already_succeeded run goes on, a refused finish_run counts as ended, and a
    # window that is not a time goes on. Each keeps the graph reachable, so the static rule does not find it.
    (f"{site}: a refused start_run goes on", condition_replace(f"{site}, run started?", "$json.output?.continue === true", "true"), ("live", f"start_run down at {site}"))
    for site in ("Sets", "Stop", "List stop")
] + [
    (f"{site}: an already_succeeded run is never stopped", condition_replace(f"{site}, already succeeded?", "$json.output?.decision === 'already_succeeded'", "false"),
     ("live", f"already_succeeded at {site}"))
    for site in ("Sets", "Stop", "List stop")
] + [
    ("a refused finish_run counts as ended", condition_replace("Run ended?", "$json.output?.status === 'ok'", "true"), ("live", "finish_run down")),
    ("a run window that is not a time goes on", condition_replace("Window ok?", "$json.output?.continue === true", "true"), ("live", "run window stop")),
    # M3: the report that did not go on is dropped from the finish_run body
    ("the run report is always null", row_replace("Report answer", "finish", ": { exit_code: $json.exit_code, output: $json.output }", ": null"),
     ("live", "run report ends with no output")),
] + [
    # #147 part 10b, CR6: the agent steps. Each plant changes one rule of them.
    ("the agent steps run for a verdict that does not continue", condition_replace("Agent runs?", "$json.output?.continue === true", "true"), ("row", "restart-inside-the-span")),
    ("the note gets investigation null after a continuing verdict", body_replace("Note", "investigation: $json.agent_out.investigation", "investigation: null"), ("row", "noted")),
    ("the number check is skipped and the text kept", both(reroute("Investigation went on?", 0, "Agent, checked"),
                                                           row_replace("Agent, checked", "agent_out", "$('Number check').first().json.output ?? null",
                                                                       "{ status: 'ok', continue: true, unsupported: [] }")), ("row", "agent-invented-number")),
    # #147 part 10c: the bodies are paths and constants. A number check that did not run is JSON null, not an empty object, and check-input
    # gets the check_finding of the verdict, not a record that the export builds.
    ("the number check that did not run is sent as an empty object", row_replace("Agent, no check", "agent_out", "number_check: null", "number_check: {}"),
     ("row", "agent-step-times-out")),
] + [
    # the general rules
    ("the webhook has no key", lambda wf: node(wf, "Run by webhook")["parameters"].update(authentication="none"), ("static", None)),
    ("the schedule is on", lambda wf: node(wf, "Every hour").pop("disabled"), ("static", None)),
    ("a node is cut off the graph", reroute("Candidates found?", 0, None), ("static", None)),
]


def run_case(wf, kind, arg):
    if kind == "row":
        return guarded(case_row, wf, arg)
    if kind == "schedule":
        return guarded(case_schedule, wf, arg)
    if kind == "takeover":
        return guarded(case_attempt_of_a_takeover, wf)
    if kind == "claim":
        return guarded(case_claim_bad_input, wf)
    if kind == "live":
        return guarded(case_live, wf, arg)
    return guarded(case_static, wf)


def guarded(function, *args):
    try:
        return function(*args)
    except Exception as e:  # noqa: BLE001
        return [f"the run raised {e.__class__.__name__}: {str(e)[:300]}"]


def main():
    raw = WORKFLOW_FILE.read_bytes()
    problems = [] if b"\r" not in raw else ["the export has CR line ends"]
    wf = json.loads(raw.decode("utf-8"))
    checks = [("static rules", guarded(case_static, wf))] + [(name, guarded(case_row, wf, name)) for name in sorted(PARITY["cases"])]
    checks += [(f"schedule {name}", guarded(case_schedule, wf, name)) for name in SCHEDULED] + [("the note step gets the attempts of a takeover", guarded(case_attempt_of_a_takeover, wf)),
               ("a claim that answers bad_input ends the run", guarded(case_claim_bad_input, wf))]
    checks += [(f"live {label}", guarded(case_live, wf, label)) for label in LIVE]
    for label, change, (kind, arg) in PLANTS:
        planted = copy.deepcopy(wf)
        change(planted)
        caught = run_case(planted, kind, arg)
        # a plant is a check that passes when its case finds a problem
        checks.append((f"plant: {label} (caught by {kind} {arg or ''}): {caught[0][:110] if caught else ''}".replace("  ", " "),
                       [] if caught else ["the case did not catch this plant"]))
    flagged = 0
    for name, found in checks:
        found = (problems if name == "static rules" else []) + found
        if found:
            flagged += 1
            print(f"FLAG {name}: {found[0]}")
        else:
            print(f"PASS {name}")
    print(f"{len(checks) - flagged} of {len(checks)} checks pass")
    return 1 if flagged else 0


if __name__ == "__main__":
    sys.exit(main())
