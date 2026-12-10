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
(change-review-claim and change-review-write-note) run in this process over the same stub, as the driver runs them. The agent steps are
left out as the driver leaves them (`agent` of change-note is null).

The general static rules are those of the on-call test (test_oncall_workflow.static_problems), run here on this export.
"""
import copy
import importlib.util
import json
import os
import sys
from pathlib import Path

HERE = Path(__file__).resolve().parent
ROOT = HERE.parents[2]
sys.path.insert(0, str(HERE))
import test_oncall_workflow as oncall  # noqa: E402  (first: it loads the on-call flow_driver under the name flow_driver)
import n8n_offline  # noqa: E402

# The change review driver has the same file name as the on-call one, so it is loaded under its own name.
_spec = importlib.util.spec_from_file_location("change_review_flow_driver", ROOT / "engines" / "change-review" / "tests" / "flow_driver.py")
d = importlib.util.module_from_spec(_spec)
sys.modules[_spec.name] = d
_spec.loader.exec_module(d)

WORKFLOW_FILE = ROOT / "engines" / "n8n" / "workflows" / "change-review.json"
PARITY = json.loads(d.PARITY.read_text(encoding="utf-8"))
# The four components that the driver adds to the step table have no entry in steps.json (the driver gives each 60 seconds).
LIMITS = {**oncall.STEP_LIMITS, **{name: 60 for name in d.LOCAL_STEPS}}
TRIGGERS = ["Run by webhook", "Every hour"]
LOCAL = ("change-review-claim", "change-review-write-note")


def read_tsql(tsql):
    """The arguments of the T-SQL that ledger_step.py built, as the driver's stub reads them."""
    return {m.group(1): m.group(2) if m.group(2) is not None else int(m.group(3)) for m in d.TSQL_ARGUMENT.finditer(tsql)}


def stub_in_place_of_sqlcmd(ledger):
    """A sqlcmd_call for ledger_step: begin_step and finish_step as the driver's reader does it, and start_run and finish_run, which the
    driver's stub does not get as T-SQL. The stub keeps the call as the fixture holds it: start_run with its started_by and finish_run with
    the workflow name (the T-SQL does not carry it)."""
    base = d.stub_in_place_of_sqlcmd(ledger)

    def sqlcmd_call(procedure, tsql, settings):
        if procedure not in ("start_run", "finish_run"):
            return base(procedure, tsql, settings)
        args = read_tsql(tsql)
        body = {"call": procedure, **args}
        if procedure == "finish_run":
            body["workflow_name"] = d.WORKFLOW
        try:
            answer = ledger.call(body)
        except d.LedgerError as e:
            raise d.ledger_step.LedgerFailure("error", f"{procedure} failed: {e}") from None
        if procedure == "start_run":
            return [answer["decision"], args["run_key"], args["workflow_name"], "NULL", "t", "started", "1", args["started_by"]]
        return ["1", args["run_key"], args["run_status"], "t"]
    return sqlcmd_call


def with_stub(ledger, kind, function):
    """Runs function() with ledger_step.sqlcmd_call over the stub (patched by hand and put back)."""
    saved = d.ledger_step.sqlcmd_call
    d.ledger_step.sqlcmd_call = stub_in_place_of_sqlcmd(ledger) if kind is None else d.stub_in_place_of_sqlcmd(ledger, kind == "note-dies")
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


def make_run_flow(workflow):
    """A replacement for flow_driver.run_flow that runs the export."""
    def run_flow(env, ledger, execution_id, plants=(), engine=None):
        run = {"calls": [], "outcome": None, "run_status": None, "run_key": None}

        def step(name, body):
            if name == "run-ledger":
                # The call of the ledger is not a step of the fixture: its calls are in `ledger`. The step answers as the runner does.
                out = with_stub(ledger, None, lambda: d.ledger_step.run_ledger(json.loads(json.dumps(body)), {}, settings={}))
                return {"output": out, "continue": out["continue"], "exit_code": 0}
            edit = env["case"].body_edit
            if edit and edit[0] == name:
                body = edit[1](copy.deepcopy(body))
            if name in LOCAL:
                doc = local_step(env, ledger, name, body)
            else:
                # A status other than 200 is not a stop: the HTTP Request node has "Never Error", so n8n reads the body as the answer.
                _, doc = d.step_runner.run_step(env["steps"][name], name, json.dumps(body).encode("utf-8"), d.ROOT,
                                                config_path=env["runner_config"])
            run["calls"].append({"step": name, "body": copy.deepcopy(body), "answer": doc["output"], "continue": doc["continue"]})
            return doc

        def lite(tool, arguments):
            answer = d.lite_call(env, tool, arguments)
            run["calls"].append({"step": "lite:" + tool, "body": arguments, "answer": answer, "continue": None})
            return answer

        offline = n8n_offline.Run(workflow, step, lite, execution_id)
        order = offline.run(item={"body": {"window_end": d.lite_replay_as_of()}})
        last = offline.seen[order[-1]]["items"][0]  # a node that ends the run says outcome, and run_status and run_key when it has them
        run.update(outcome=last.get("outcome"), run_status=last.get("run_status"), run_key=last.get("run_key"))
        return run
    return run_flow


def play(workflow, case, **options):
    saved = d.run_flow
    d.run_flow = make_run_flow(workflow)
    try:
        return d.play(case, **options)
    finally:
        d.run_flow = saved


def case_row(wf, name):
    """The row of the case, made by the export, against the row of the fixture."""
    options = {"after": d.second_run_setup} if name == "second-run-already-reviewed" else {}
    case = d.CASES[0] if name == "second-run-already-reviewed" else next(c for c in d.CASES if c.name == name)
    got = play(wf, case, **options)
    if d.compact(got) == PARITY["cases"][name]:
        return []
    # JavaScript writes 3.0 as 3, so a number that went through the export and came back to a step is an int where the driver has a float,
    # and the text of a long part (a digest in the fixture) differs by those characters. The row is then compared with the row of the
    # reference driver, run live, with every JSON text read as the document it holds (oncall.canon) and 3 equal to 3.0. That row is the
    # one the fixture holds, so the fixture is checked against the driver first.
    want = d.play(case, **options)
    if d.compact(want) != PARITY["cases"][name]:
        return [f"the reference driver no longer makes the row of parity.json: {oncall.where(d.compact(want), PARITY['cases'][name])}"]
    return oncall.differences(name, got, want)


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
