"""The generated n8n change review export against the change review rows (#147 part 9c).

    python engines/n8n/tests/test_generated_change_review_parity.py

engines/n8n/workflows/change-review.generated.json (generate.py on workflows/change-review.json) is run offline by n8n_offline.py, with the
real steps of the step runner, the replay of Lite of the night lab-change-1 and the recording ledger stub of
engines/change-review/tests/flow_driver.py (the reference driver, imported and never copied), for every row of
engines/change-review/tests/parity.json: the cases of flow_driver.CASES and the second run of the night after a first one. The export
takes the place of the driver's run_flow, as engines/windmill/tests/test_change_review_rows.py puts the built Windmill flow there.
The walk does for each step what the driver's `step` and `local_step` do: the case's body edit, the recorded model answer of the case
before investigation-step, step_runner.run_step for a runner step (its answer handed over whatever the runner's HTTP status, as the HTTP
Request node of the export reads it), and the claim step and the note step in this process over the driver's stub. A call of the ledger
step goes to the stub, so the ledger calls are the row's `ledger` and never its `calls`.

The whole row is compared with the driver's row of the case, run here once (its compact form must be the fixture's row, as in the
Windmill test: a digest of the fixture cannot read numbers by value): calls, notes, run report, ledger, outcome, run status and run key.
The rules are those of the Windmill test: a body key whose value is null reads as an absent key, the driver's free-text `message` is not
compared, numbers are read by value, and the run window body is recorded without `trigger` and `engine`, which the driver sends none
of. The run key is `n8n:<execution_id>` in the export and in the rows. Each run gets an order check of the ledger calls against the steps.

KNOWN_DIFFERENCES lists a row that differs, with the reason. It is empty.

Also here, run on the export: the static rules of n8n_cases.static_problems (adapted to the generated trigger names Run by webhook and
Schedule) with the webhook path and key, the switched off hourly schedule, the Lite credential, the name and the inactive flag (Static);
the CR5 start at the schedule trigger, which sends the trigger `schedule` and the start of the hour to the run window and start_run
(a schedule start has no body, so the walk gives the run window the replay's window_end, and the gate input step gets the collectors of config.json from the export); the attempts of a takeover that the note step
sends to finish_step; and a claim that answers bad_input. The export has one start_run node, so the three cases of SCHEDULED reach it
by different stops, where the hand export had three. The refusals of the ledger are not cases here: they are rows of parity.json (#147), so every engine runs them.

What the offline run does not show: the export reads the nodes of a loop body as `$("X").item` inside a try and catch, with no check of
the run index, so it relies on n8n pairing `.item` with the current pass of the loop. The offline harness models that pairing only in
n8n_offline.PausableRun, which clears the nodes of a loop body at each pass, and this test runs the export on it. A Run of n8n_offline
that is not a PausableRun would read a node that did not run in this pass as its answer in the pass before (PR 292).
"""
import copy
import json
import os
import re
import sys
import unittest
import uuid
from pathlib import Path

HERE = Path(__file__).resolve().parent
ROOT = HERE.parents[2]
sys.path.insert(0, str(ROOT / "engines" / "n8n"))
sys.path.insert(0, str(HERE))
sys.path.insert(0, str(ROOT / "engines" / "change-review" / "tests"))
import generate  # noqa: E402
import n8n_offline  # noqa: E402
import flow_driver as d  # noqa: E402
import n8n_cases  # noqa: E402  (after flow_driver: it finds this driver under the name flow_driver and keeps it, as it does not load the on-call one then)

SOURCE = ROOT / "workflows" / "change-review.json"
COMMITTED = ROOT / "engines" / "n8n" / "workflows" / "change-review.generated.json"
DOC = json.loads(SOURCE.read_bytes().decode("utf-8"))
EXPORT = generate.generate(DOC)
FIXTURE = json.loads(d.PARITY.read_text(encoding="utf-8"))
SECOND_RUN = "second-run-already-reviewed"
START = "Run by webhook"
SCHEDULE = "Schedule"
SCHEDULED = ["noted", "changes-not-watched-read", "server-list-failed"]  # each ends its run through a different stop and still starts the run
ENGINE = "n8n"
LEDGER_STEP = DOC["ledger"]["step"]
LOCAL_STEPS = d.LOCAL_STEPS
PRE_START_STOPS = ("window, stop", "plan, stop")
KNOWN_DIFFERENCES = {}  # row name -> the reason it differs (none)


def entries_of(doc):
    out = {}
    for entry in doc["parts"] + doc["report"]:
        out[entry["id"]] = entry
        for inner in entry.get("do") or []:
            out[inner["id"]] = inner
    return out


# each entry id of the file -> the runner step name that the rows hold (the stop record names the entry, the rows the step)
STEP_OF = {eid: e["step"] for eid, e in entries_of(DOC).items() if "step" in e}


def without_nulls(body):
    return {k: v for k, v in body.items() if v is not None} if isinstance(body, dict) else body


def for_file(row):
    """A row as the file's run is compared: no `message`, and a body key whose value is null read as an absent key, in the body of each
    call and of each ledger call."""
    row = copy.deepcopy(row)
    row.pop("message", None)
    for call in row.get("calls") or []:
        call["body"] = without_nulls(call["body"])
    for entry in row.get("ledger") or []:
        entry["call"] = without_nulls(entry["call"])
    return row


def is_number(value):
    return isinstance(value, (int, float)) and not isinstance(value, bool)


def first_difference(want, got, path="row", sides=("driver", "export")):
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
    """The claim step and the note step in this process over the recording stub, wrapped as the runner wraps an answer."""
    dies = name == "change-review-write-note" and env["kind"] == "note-dies"
    body = json.loads(json.dumps(body))
    with d.mock.patch.object(d.ledger_step, "sqlcmd_call", d.stub_in_place_of_sqlcmd(ledger, dies)):
        try:
            module = d.cr_claim if name == "change-review-claim" else d.cr_write_note
            out = module.run(body, d.cr.load_config(), note_dir=os.environ["CR_NOTE_DIR"], settings={})
        except d.StepDied:
            return {"output": None, "continue": False, "exit_code": 9}
    return {"output": out, "continue": out["continue"] is True, "exit_code": 0 if out["continue"] is True else 1}


def run_end(offline, ends, window):
    """{outcome, run_status, run_key}, as the reference driver ends its row, from the nodes of the run and the ledger calls."""
    seen = lambda name: (offline.seen.get(name) or {}).get("items") or []  # noqa: E731
    run_key = ((window or {}).get("output") or {}).get("ledger_run_key")
    if ends["finished"] is not None:
        body, answer = ends["finished"]
        if answer.get("continue") is not True:
            return {"outcome": "ledger_failed", "run_status": None, "run_key": run_key}
        words = d.cr.output_of(body.get("report")).get("outcomes")
        outcome = words[-1] if isinstance(words, list) and words else (body.get("stop") or {}).get("outcome")
        return {"outcome": outcome, "run_status": (answer.get("output") or {}).get("run_status"), "run_key": run_key}
    if ends["started"] is not None:  # start_run answered something that is no start: already_succeeded ends the run, a refusal fails it
        return {"outcome": ((seen("Start run, stop") or [{"stop": {}}])[0]["stop"].get("outcome")) or "ledger_failed",
                "run_status": None, "run_key": run_key}
    # a run that never started (GW37): the first stop of the stop and the report when the report ran, else the stop
    for name in [n for n in offline.nodes if n.startswith("Run at ") and n.endswith(", stop")] + list(PRE_START_STOPS):
        if seen(name):
            return {"outcome": seen(name)[0]["stop"].get("outcome"), "run_status": None, "run_key": run_key}
    return {"outcome": None, "run_status": None, "run_key": run_key}


SEEN = []  # the `trigger` of each run window body that the export sent, in order (play empties it)
# A schedule start has no body, so the run would end its window at the clock, and the replay holds a night of March. The walk gives the
# run window step the same window_end that the webhook hands over. Nothing else is handed over: the change_log_collectors of a schedule
# run come from the export itself (GW39, #148: its schedule node holds the list of engines/change-review/config.json), so the schedule
# rows compare the export as generated.


def run_flow(export, env, ledger, execution_id, order, start=START):
    """flow_driver.run_flow's place: one run of the export, started at the trigger `start`. `order` gets each step and ledger call by
    name, in the order made."""
    order.clear()  # the second-run row runs the export twice (the first run is its setup): the order check reads the last run
    run = {"calls": [], "outcome": None, "run_status": None, "run_key": None}
    ends = {"started": None, "finished": None}
    kept = {}

    def step(name, body):
        if name == LEDGER_STEP:
            order.append("ledger:" + str(body.get("call")))
            body = runner_names(copy.deepcopy(body))
            answer = ledger_answer(ledger, body)
            if body.get("call") == "start_run" and not answer["continue"]:
                ends["started"] = answer
            if body.get("call") == "finish_run":
                ends["finished"] = (body, answer)
            return answer
        if name == "change-review-run-window":
            SEEN.append(body.get("trigger"))
            if start != START and not body.get("window_end"):
                body = {**body, "window_end": d.lite_replay_as_of()}
        sent = body
        edit = env["case"].body_edit
        if edit and edit[0] == name:
            body = sent = edit[1](copy.deepcopy(body))
        if name == "investigation-step" and isinstance(body, dict) and isinstance(body.get("finding"), dict):
            env["models"].mkdir(parents=True, exist_ok=True)
            model = env["case"].model or d.KEPT
            (env["models"] / f"{body['finding']['id']}.json").write_text(json.dumps(model(body["finding"])), encoding="utf-8")
        if name in LOCAL_STEPS:
            doc = local_step(env, ledger, name, body)
        else:
            # a status other than 200 is no stop of the run: the HTTP Request node has Never Error and reads the body as the answer
            _, doc = d.step_runner.run_step(env["steps"][name], name, json.dumps(body).encode("utf-8"), d.ROOT, config_path=env["runner_config"])
        if name == "change-review-run-window":
            kept["window"] = doc
            # the export sends the trigger and the engine, the driver sends neither: the row holds the body without them
            body = {k: v for k, v in body.items() if k not in ("trigger", "engine")}
        order.append(name)
        run["calls"].append({"step": name, "body": copy.deepcopy(body), "answer": doc["output"], "continue": doc.get("continue")})
        return doc

    def lite(tool, arguments):
        arguments = json.loads(arguments) if isinstance(arguments, str) else arguments
        answer = d.lite_call(env, tool, arguments)
        order.append("lite:" + tool)
        run["calls"].append({"step": "lite:" + tool, "body": arguments, "answer": answer, "continue": None})
        return answer if isinstance(answer, str) else json.dumps(answer)  # the MCP result holds the answer as text, as n8n gives it

    # PausableRun clears the nodes of a loop at each pass, as n8n pairs `$('X').item` with the pass: a node of the loop that did not run in
    # a pass (a `when` that skipped it) reads as not run, and not as its answer in the set before
    offline = n8n_offline.PausableRun(export, step, lite, execution_id)
    # a webhook run carries its inputs in the body, a schedule run has none
    offline.run(start=start, item={"body": {"window_end": d.lite_replay_as_of(), "change_log_collectors": list(d.GATE_COLLECTORS)}} if start == START else None)
    run.update(run_end(offline, ends, kept.get("window")))
    return run


def play(export, case, start=START, **options):
    """One run of the case through the driver's play(), with the export in place of run_flow, started at the trigger `start`. Returns
    the row and the order of the run."""
    order = []
    options.setdefault("execution_id", uuid.uuid4().hex)
    options.setdefault("ledger", d.LedgerStub())
    reference = d.run_flow
    SEEN.clear()
    # play() and second_run_setup() call the module's run_flow, so the export takes its place for this run only
    d.run_flow = lambda env, ledger, execution_id, plants=(), engine=None: run_flow(export, env, ledger, execution_id, order, start)
    try:
        return d.play(case, **options), order
    finally:
        d.run_flow = reference


def case_named(name):
    return d.CASES[0] if name == SECOND_RUN else next(c for c in d.CASES if c.name == name)


def options_of(name):
    return {"after": d.second_run_setup} if name == SECOND_RUN else {}


REFERENCE = {}


def reference_row(name):
    """The row of the case by the reference driver, run here, and None or why it is not the fixture's row."""
    if name not in REFERENCE:
        row = d.play(case_named(name), **options_of(name))
        drift = first_difference(for_file(FIXTURE["cases"][name]), for_file(d.compact(row)), sides=("fixture", "driver"))
        REFERENCE[name] = (row, drift and f"the driver's row is not the fixture's: {drift}")
    return REFERENCE[name]


def row_problem(name, export=None):
    """One case through the export, compared whole with the driver's row, and the order check. Returns the problem or None."""
    want, drift = reference_row(name)
    if drift:
        return drift
    try:
        got, order = play(export or EXPORT, case_named(name), **options_of(name))
    except Exception as e:  # noqa: BLE001  (a run that raises is a failed case with its error)
        return f"{name}: the run raised {e.__class__.__name__}: {str(e)[:200]}"
    if not re.fullmatch(r"n8n:[0-9a-f]{32}|n8n:<execution_id>|n8n:setuprun", str(got["run_key"])) and got["run_key"] is not None:
        return f"{name}: the run key is {got['run_key']}, not {ENGINE}:<execution_id>"
    return trigger_problem("webhook") or first_difference(for_file(want), for_file(got)) or order_problem(order)


def trigger_problem(want):
    """CR5: each run window body of the run carries the trigger that started it, and the run made at least one."""
    return None if SEEN and all(t == want for t in SEEN) else f"the run window body carries trigger {SEEN}, and the run was started by the {want} trigger"


def as_manual(row):
    """The row of a run that the schedule started, as the fixture holds the same case (a manual run): the field pair that a schedule run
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


def schedule_problem(name, export=None):
    """CR5: a run that the schedule trigger started. The run window answers scheduled_for as the start of the hour and started_by
    schedule, the start_run body carries both, and the rest is the fixture's row (the case read as a manual run)."""
    want, drift = reference_row(name)
    if drift:
        return drift
    try:
        got, order = play(export or EXPORT, case_named(name), start=SCHEDULE)
    except Exception as e:  # noqa: BLE001
        return f"{name}: the run raised {e.__class__.__name__}: {str(e)[:200]}"
    problem = trigger_problem("schedule")
    window = next((c for c in got["calls"] if c["step"] == "change-review-run-window"), {"answer": {}})["answer"] or {}
    if not re.fullmatch(r"\d{4}-\d\d-\d\dT\d\d:00:00Z", str(window.get("scheduled_for"))):
        problem = problem or f"{name}: the run window answers scheduled_for {window.get('scheduled_for')!r}, not the start of an hour"
    if window.get("started_by") != "schedule":
        problem = problem or f"{name}: the run window answers started_by {window.get('started_by')!r}, not schedule"
    starts = [e["call"] for e in got["ledger"] if e["call"]["call"] == "start_run"]
    wanted = window.get("scheduled_for")
    if len(starts) != 1 or starts[0].get("started_by") != "schedule" or starts[0].get("scheduled_for") != wanted:
        problem = problem or f"{name}: the start_run body needs started_by schedule and scheduled_for {wanted}: {starts}"
    return problem or first_difference(for_file(want), for_file(as_manual(got))) or order_problem(order)


def takeover_problem(export=None):
    """The note step gets the attempts of the claim: a key that an earlier attempt left failed is taken over with attempt 2, and the stub
    refuses a finish_step with another number (the claim step answers attempts 2, and the note step sends that to finish_step)."""
    key = next(c["call"]["effect_key"] for c in FIXTURE["cases"]["noted"]["ledger"] if c["call"]["call"] == "begin_step")
    ledger = d.LedgerStub()
    ledger.steps[key] = {"status": "failed", "run_key": "an-earlier-run", "attempts": 1, "began": 0.0, "stale_after": 1800}
    got, _ = play(export or EXPORT, case_named("noted"), ledger=ledger)
    sent = [(c["call"]["attempt"], c["call"]["step_status"], c["answer"]["status"]) for c in got["ledger"] if c["call"]["call"] == "finish_step"]
    found = (n8n_cases.differences("finish_step", sent, [(2, "finished", "ok")]) +
             n8n_cases.differences("end", (got["outcome"], got["run_status"]), ("noted", "succeeded")))
    return trigger_problem("webhook") or (found[0] if found else None)


def without_change_key(body):
    body.pop("change_key", None)
    return body


# Not a row of parity.json: a claim that is refused as bad input (the body has no change_key) on a night with two ready sets. The run ends
# with the word bad_input and run status failed. The row is the reference driver's own, run live.
CLAIM_BAD_INPUT = d.Case("claim-bad-input", mutate=d.with_trace_flag("2026-03-09T20:00:00.0000000Z"), body_edit=("change-review-claim", without_change_key))


def claim_bad_input_problem(export=None):
    got, order = play(export or EXPORT, CLAIM_BAD_INPUT)  # the body edit takes the change_key out of each claim, so both sets are refused
    want = d.play(CLAIM_BAD_INPUT)
    if (want["outcome"], want["run_status"]) != ("bad_input", "failed"):
        return f"the reference driver ends {(want['outcome'], want['run_status'])}, and the case needs bad_input and failed"
    return trigger_problem("webhook") or first_difference(for_file(want), for_file(got)) or order_problem(order)


def static_problems(export):
    """The rules of an export that no run shows (n8n_cases.static_problems, with the generated export's trigger names), and the webhook,
    the schedule, the call of Lite and the name that the file says."""
    problems = n8n_cases.static_problems(export, n8n_cases.STEP_LIMITS, ["list_servers"], [START, SCHEDULE])
    nodes = {n["name"]: n for n in export["nodes"]}
    hook, schedule = nodes[START], nodes[SCHEDULE]
    if (hook["parameters"].get("authentication") != "headerAuth" or hook["parameters"].get("path") != "change-review-generated" or
            hook["credentials"]["httpHeaderAuth"] != {"id": "morningCheckHook001", "name": "Morning check webhook key"}):
        problems.append("the webhook needs the path change-review-generated and Header Auth with the credential Morning check webhook key")
    if schedule.get("disabled") is not True or schedule["parameters"]["rule"]["interval"] != [{"field": "cronExpression", "expression": "0 * * * *"}]:
        problems.append("the schedule is switched off and fires at the start of each hour (cr_run_window: scheduled_for is the start of the hour)")
    lite = [n for n in export["nodes"] if n["type"].endswith("mcpClient")]
    if not lite:
        problems.append("the export calls Lite with no node")
    for n in lite:
        if n["credentials"] != {"httpBearerAuth": {"id": "liteMcpToken0001", "name": "Lite MCP token"}}:
            problems.append(f"{n['name']}: the call of Lite uses the credential Lite MCP token")
    if export["name"] != "lab: change review (generated)" or export["active"] is not False:
        problems.append("the workflow is named lab: change review (generated) and saved inactive")
    return problems


class GeneratedFile(unittest.TestCase):
    def test_the_committed_export_is_what_generate_makes_of_the_file(self):
        self.assertEqual(COMMITTED.read_bytes(), generate.render(EXPORT))

    def test_the_committed_export_has_unix_line_ends(self):
        self.assertNotIn(b"\r", COMMITTED.read_bytes())


class Rows(unittest.TestCase):
    maxDiff = None

    def test_the_fixture_holds_the_cases_of_the_driver_and_the_second_run(self):
        self.assertEqual(sorted(FIXTURE["cases"]), sorted([c.name for c in d.CASES] + [SECOND_RUN]))

    def test_every_row_of_the_fixture_runs_through_the_export_unless_it_is_listed_with_a_reason(self):
        for name in FIXTURE["cases"]:
            with self.subTest(case=name):
                problem = row_problem(name)
                if name in KNOWN_DIFFERENCES:
                    self.assertIsNotNone(problem, f"{name} is listed as different but now passes: take it off the list")
                else:
                    self.assertIsNone(problem)

    def test_a_run_that_never_started_writes_its_run_report_with_no_ledger_call(self):
        """GW37: a clean stop at plan runs the copy of report with no start_run and no finish_run. A failure there runs neither, and a
        failure runs no report."""
        for name, report in (("no-change", True), ("no-server", True), ("too-recent", True), ("plan-dies", False)):
            with self.subTest(name):
                row, order = play(EXPORT, case_named(name))
                self.assertEqual(row["ledger"], [])
                self.assertNotIn("ledger:start_run", order)
                self.assertEqual(STEP_OF["run_report"] in order, report)
                self.assertEqual(bool(row["run_report"]), report)

    def test_a_run_that_the_schedule_trigger_starts_sends_schedule_and_the_hour_and_is_the_fixtures_row_otherwise(self):
        for name in SCHEDULED:
            with self.subTest(case=name):
                self.assertIsNone(schedule_problem(name))

    def test_the_note_step_sends_the_attempts_of_a_takeover_to_finish_step(self):
        self.assertIsNone(takeover_problem())

    def test_a_schedule_run_hands_the_gate_input_step_the_collectors_of_config_json(self):
        """GW39 (#148): a schedule run has no body, so the export holds the list of engines/change-review/config.json. Before, the gate
        input step got no collectors and used its own default list (max_gap_seconds 900 where the configured list gives 7500)."""
        got, _ = play(EXPORT, case_named("noted"), start=SCHEDULE)
        gates = [c for c in got["calls"] if c["step"] == "morning-check-lite-to-gate"]
        self.assertTrue(gates, "the schedule run never reached the gate input step")
        for gate in gates:
            self.assertEqual(gate["body"].get("collectors", "not sent"), d.cr.load_config()["change_log_collectors"])

    def test_a_claim_that_answers_bad_input_ends_the_run_with_the_drivers_row_of_two_claims(self):
        self.assertIsNone(claim_bad_input_problem())


class Static(unittest.TestCase):
    def test_the_export_passes_the_static_rules_and_says_its_webhook_schedule_lite_credential_and_name(self):
        self.assertEqual(static_problems(EXPORT), [])


if __name__ == "__main__":
    unittest.main()
