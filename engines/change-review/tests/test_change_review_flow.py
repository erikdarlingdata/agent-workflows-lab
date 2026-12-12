"""Test of the reference flow of the change review (#147 sections 2 and 6, #191, #193): flow_driver.py runs the real steps through the
step runner's run_step against a fresh replay of lab-change-1 and a recording ledger stub, and the rows it makes are the shared fixture
parity.json.

    python -B engines/change-review/tests/test_change_review_flow.py

The fixture is written by `python engines/change-review/tests/flow_driver.py --print > engines/change-review/tests/parity.json`. A test
checks that the driver makes the committed file again, so a change of a step, of the order or of a ledger call shows as a change of the
file in review. There is a case for every end of the table in #147 section 2, and for the ends that the ledger adds (a finish_step that
the ledger refused, a note step that died with no output). Each rule of the flow has a defective copy (a plant): a change of the
driver's FLOW table, a rule of the run, or a host step with one rule planted (planted_step.py). The case that names it must fail when
the driver makes it. The replay serves Lite's query-summed Query Store
trend (#197), so a ready set is judged on the wait metrics and the Query Store metric. No case calls a model, a SQL Server or a service
outside 127.0.0.1.
"""
import json
import sys
import tempfile
import unittest
from pathlib import Path

HERE = Path(__file__).resolve().parent
sys.path.insert(0, str(HERE))
import flow_driver as d  # noqa: E402

def case_named(name):
    """The case of the driver by its name. Each name below is looked up, so a case put in before another binds no name to the wrong one
    (a position would, with no error). The ledger refusal cases of the driver are not bound here: they are rows for the engines (#147)."""
    found = [c for c in d.CASES if c.name == name]
    if len(found) != 1:
        raise LookupError(f"the driver has {len(found)} cases named {name!r}")
    return found[0]


NOTED = case_named("noted")
RESTART = case_named("restart-inside-the-span")
BEFORE = case_named("start-before-the-span")
NO_SERVER = case_named("no-server")
READ_FAILS = case_named("changes-not-watched-read")
GATE_FAILS = case_named("changes-not-watched-gate")
NO_CHANGE = case_named("no-change")
TOO_RECENT = case_named("too-recent")
TOO_OLD = case_named("too-old")
CANNOT_PLACE = case_named("cannot-place")
BESIDE_RECENT = case_named("ready-beside-too-recent")
CURRENT_GATE = case_named("current-gate-fails")
WINDOW_CUT = case_named("changes-not-watched-window")
NO_CLIENT = case_named("changes-not-watched-no-client")
NO_GATE_INPUT = case_named("changes-not-watched-no-gate-input")
READ_BAD_INPUT = case_named("read-changes-bad-input")
READ_NO_OUTPUT = case_named("read-changes-no-output")
CANDIDATES_NO_OUTPUT = case_named("candidates-no-output")
LIST_FAILED = case_named("server-list-failed")
THREE_SERVERS = case_named("three-servers-the-middle-has-a-set")
AGENT_INVENTED = case_named("agent-invented-number")
AGENT_CONTRADICTS = case_named("agent-contradicts-the-verdict")
AGENT_NO_WRITE_UP = case_named("agent-no-write-up")
AGENT_STOPPED = case_named("agent-stopped-with-a-summary")
AGENT_CHECK_STOPS = case_named("agent-check-input-stops")
AGENT_TIMES_OUT = case_named("agent-step-times-out")
AGENT_NUMBER_CHECK_ERRORS = case_named("agent-number-check-errors")
AGENT_UNAVAILABLE = case_named("agent-investigation-unavailable")
AGENT_NOT_COLLECTED = case_named("agent-investigation-not-collected")
PLAN_DIES = case_named("plan-dies")
AGENT_STEPS = ["investigation-step", "morning-check-check-input", "number-check"]
STALE = 1801  # seconds: past the 1800 of config.json effect_stale_after_seconds


def names(row):
    return [c["step"] for c in row["calls"]]


def ledger_calls(row):
    return [c["call"]["call"] for c in row["ledger"]]


def answers_of(row, step):
    return [c["answer"] for c in row["calls"] if c["step"] == step]


def bodies_of(row, step):
    return [c["body"] for c in row["calls"] if c["step"] == step]


def trail(row):
    """The steps of a row with their words, for the message of a failed assertion."""
    lines = []
    for c in row["calls"]:
        a = c["answer"] or {}
        why = a.get("reasons") or a.get("messages") or a.get("message")
        lines.append(f"{c['step']}: {a.get('status')} {a.get('outcome')} {json.dumps(why)[:300]}")
    return "\n".join(lines)


def change_key_of(row):
    return answers_of(row, "change-candidates")[0]["sets"][0]["change_key"]


def expect(problems, condition, text):
    if not condition:
        problems.append(text)


# Each scenario below runs the driver (with `plants`) and returns the list of what is wrong. A behaviour test asserts that the list is
# empty. A plant test asserts that it is not: a defective copy of one rule of the driver must trip the case that names it.

def scenario_noted(plants=()):
    row = d.play(NOTED, plants)
    problems = []
    expect(problems, (row["outcome"], row["run_status"]) == ("noted", "succeeded"), f"end {row['outcome']} {row['run_status']}")
    expect(problems, ledger_calls(row) == ["start_run", "begin_step", "finish_step", "finish_run"], f"ledger {ledger_calls(row)}")
    expect(problems, str(row["run_key"]).startswith("n8n:"), f"run key {row['run_key']}")
    order = names(row)
    for before, after in (("change-review-run-window", "change-review-read-changes"), ("collection-health-gate", "change-candidates"),
                          ("change-candidates", "change-review-claim"), ("change-review-claim", "change-review-read-samples"),
                          ("change-review-read-samples", "change-samples"),
                          ("change-samples", "change-review-significance"), ("change-review-significance", "change-verdict"),
                          ("change-verdict", "change-note"), ("change-note", "change-review-write-note"),
                          ("change-review-write-note", "change-review-write-run-report")):
        expect(problems, before in order and after in order and order.index(before) < order.index(after), f"order {before} {after}")
    try:
        key = change_key_of(row)
        begin, finish_step, finish_run = row["ledger"][1]["call"], row["ledger"][2]["call"], row["ledger"][3]["call"]
        expect(problems, begin["effect_key"] == "change-review:" + key and begin["step_name"] == "change-review-note", f"begin {begin}")
        expect(problems, (begin["stale_after_seconds"], begin["take_over_stale"]) == (1800, 1), f"begin {begin}")
        expect(problems, (finish_step["effect_key"], finish_step["attempt"], finish_step["step_status"]) ==
               ("change-review:" + key, 1, "finished"), f"finish_step {finish_step}")
        expect(problems, row["ledger"][3]["answer"]["run_status"] == "succeeded", f"finish_run {row['ledger'][3]['answer']}")
        expect(problems, finish_run["stop"] is None and finish_run["report"]["output"]["outcomes"] == ["noted"], f"finish_run {finish_run}")
        # CR3: the claim step answers decision and attempts, the note step gets the run key and the number and ends the claim itself
        claim = answers_of(row, "change-review-claim")[0]
        expect(problems, (claim["decision"], claim["attempts"], claim["continue"]) == ("go", 1, True), f"claim {claim}")
        expect(problems, bodies_of(row, "change-review-claim")[0]["ledger_run_key"] == row["run_key"], "the claim got another run key")
        sent = bodies_of(row, "change-review-write-note")[0]
        expect(problems, (sent.get("ledger_run_key"), sent.get("attempts")) == (row["run_key"], 1), f"note body has {sorted(sent)}")
        expect(problems, answers_of(row, "change-review-write-note")[0]["finish_step"] == "finished", "the note step sent no finish_step")
        expect(problems, sorted(row["notes"]) == [f"lab-f/{key}.json", f"lab-f/{key}.md"], f"notes {sorted(row['notes'])}")
        expect(problems, len(row["run_report"]) == 2, f"run report {sorted(row['run_report'])}")
    except (IndexError, KeyError, TypeError) as e:
        problems.append(f"missing {e!r}")
    expect(problems, "unbuilt" not in row, f"bodies built in code: {row.get('unbuilt')}")
    return problems


def scenario_no_server(plants=()):
    row = d.play(NO_SERVER, plants)
    problems = []
    expect(problems, (row["outcome"], row["run_status"]) == ("no_server", None), f"end {row['outcome']} {row['run_status']}")
    expect(problems, ledger_calls(row) == [], f"ledger {ledger_calls(row)}")
    expect(problems, "change-review-read-changes" not in names(row), "the server was read")
    return problems


def not_watched_ledger(case, plants):
    """Plays a case that ends changes_not_watched. Returns (row, problems for the end that CR2b on #147 rules): the ledger holds one run
    that was started and finished failed, no step of it, no note, and the run report names the stop."""
    ledger = d.LedgerStub()
    row = d.play(case, plants, ledger)
    problems = []
    expect(problems, (row["outcome"], row["run_status"]) == ("changes_not_watched", "failed"), f"end {row['outcome']} {row['run_status']}")
    expect(problems, ledger_calls(row) == ["start_run", "finish_run"], f"ledger {ledger_calls(row)}")
    expect(problems, list(ledger.runs.values()) == ["failed"], f"the ledger holds the runs {list(ledger.runs.values())}")
    expect(problems, not row["notes"] and "change-review-claim" not in names(row), "a set was worked")
    reports = [json.loads(v) for k, v in row["run_report"].items() if k.endswith(".json")]
    expect(problems, [r["servers"][0]["outcome"] for r in reports if r["servers"]] == ["changes_not_watched"], f"run report {reports}")
    return row, problems


def scenario_read_fails(plants=()):
    row, problems = not_watched_ledger(READ_FAILS, plants)
    read = answers_of(row, "change-review-read-changes")[0]
    expect(problems, (read["status"], read["continue"]) == ("unavailable", True), f"read {read['status']}")
    return problems


def scenario_gate_fails(plants=()):
    row, problems = not_watched_ledger(GATE_FAILS, plants)
    gate = answers_of(row, "collection-health-gate")[0]
    expect(problems, gate["continue"] is False, f"the gate said {gate['status']}")
    expect(problems, answers_of(row, "change-candidates")[0]["outcome"] == "changes_not_watched", "candidates did not stop")
    return problems


def scenario_window_cut(plants=()):
    """Path 1 of CR2b: the candidates answer stops for a window that was cut."""
    row, problems = not_watched_ledger(WINDOW_CUT, plants)
    stop = answers_of(row, "change-candidates")[0]
    expect(problems, (stop["continue"], stop["outcome"]) == (False, "changes_not_watched"), f"candidates {stop['outcome']}")
    return problems


def scenario_no_client(plants=()):
    """Path 2 of CR2b: the read-changes step itself stops, because the client of Lite cannot start."""
    row, problems = not_watched_ledger(NO_CLIENT, plants)
    read = answers_of(row, "change-review-read-changes")[0]
    expect(problems, (read["continue"], read["outcome"]) == (False, "changes_not_watched"), f"read {read['outcome']}")
    expect(problems, "change-candidates" not in names(row), "candidates ran")
    return problems


def scenario_no_gate_input(plants=()):
    """Path 3 of CR2b: the mapping step has no gate_input, so the gate and the candidates never run."""
    row, problems = not_watched_ledger(NO_GATE_INPUT, plants)
    mapped = answers_of(row, "morning-check-lite-to-gate")[0]
    expect(problems, not mapped.get("gate_input"), "the mapping gave a gate_input")
    expect(problems, "collection-health-gate" not in names(row) and "change-candidates" not in names(row), "the gate ran")
    return problems


def failure_stop_ledger(case, outcome, plants):
    """Plays a case that stops with a failure status before the first set, and that is not changes_not_watched (CR2c on #147). Returns
    (row, problems): the ledger holds one run that was started and finished failed, no step of it and no note, and the run report
    names the stop."""
    ledger = d.LedgerStub()
    row = d.play(case, plants, ledger)
    problems = []
    expect(problems, (row["outcome"], row["run_status"]) == (outcome, "failed"), f"end {row['outcome']} {row['run_status']}")
    expect(problems, ledger_calls(row) == ["start_run", "finish_run"], f"ledger {ledger_calls(row)}")
    expect(problems, list(ledger.runs.values()) == ["failed"], f"the ledger holds the runs {list(ledger.runs.values())}")
    expect(problems, not row["notes"] and "change-review-claim" not in names(row), "a set was worked")
    return row, problems


def scenario_read_bad_input(plants=()):
    """CR2c: a read-changes step that answers bad_input is a failure stop before the first set."""
    row, problems = failure_stop_ledger(READ_BAD_INPUT, "bad_input", plants)
    read = answers_of(row, "change-review-read-changes")[0]
    expect(problems, (read["status"], read["continue"], read["outcome"]) == ("precondition", False, "bad_input"), f"read {read['status']}")
    expect(problems, "change-candidates" not in names(row), "candidates ran")
    return problems


def scenario_read_no_output(plants=()):
    """CR2c: a read-changes step that gave no output is a failure stop, with the word step_failed."""
    row, problems = failure_stop_ledger(READ_NO_OUTPUT, "step_failed", plants)
    expect(problems, answers_of(row, "change-review-read-changes") == [None], "the read gave an output")
    expect(problems, "change-candidates" not in names(row), "candidates ran")
    return problems


def scenario_candidates_no_output(plants=()):
    """CR2c: a change-candidates step that gave no output is a failure stop, with the word step_failed."""
    row, problems = failure_stop_ledger(CANDIDATES_NO_OUTPUT, "step_failed", plants)
    expect(problems, answers_of(row, "change-candidates") == [None], "candidates gave an output")
    return problems


def scenario_list_failed(plants=()):
    """CR2c: a server list that failed is a failure stop before any server is read. The no_server case (an empty list) leaves no row."""
    row, problems = failure_stop_ledger(LIST_FAILED, "step_failed", plants)
    listed = answers_of(row, "morning-check-list-servers")[0]
    expect(problems, (listed["status"], listed["continue"]) == ("error", False), f"list {listed['status']}")
    expect(problems, "change-review-read-changes" not in names(row), "a server was read")
    return problems


def scenario_not_watched_start_run_refused(plants=()):
    """A start_run that the ledger refuses at a stop that is not watched is ledger_failed, with no run report and no other call."""
    ledger = d.LedgerStub()
    ledger.failing = {"start_run"}
    row = d.play(GATE_FAILS, plants, ledger)
    problems = []
    expect(problems, (row["outcome"], row["run_status"]) == ("ledger_failed", None), f"end {row['outcome']} {row['run_status']}")
    expect(problems, ledger_calls(row) == ["start_run"], f"ledger {ledger_calls(row)}")
    expect(problems, "change-review-write-run-report" not in names(row), "a run report was written")
    return problems


def scenario_no_change(plants=()):
    row = d.play(NO_CHANGE, plants)
    problems = []
    # CR2: an hour with no change writes no ledger row, and the run report is still written (GW37: the plan stops with status ok)
    expect(problems, (row["outcome"], row["run_status"]) == ("no_change", None), f"end {row['outcome']} {row['run_status']}")
    expect(problems, ledger_calls(row) == [], f"ledger {ledger_calls(row)}")
    expect(problems, len(row["run_report"]) == 2, f"run report {sorted(row['run_report'])}")
    plan = answers_of(row, "change-review-plan")
    expect(problems, [(p["status"], p["continue"], p["outcome"]) for p in plan] == [("ok", False, "no_change")], f"plan {plan}")
    return problems


def scenario_plan_dies(plants=()):
    """GW37a on #148: a plan step that gives no output stops with a failure before start_run. The run writes no run report and sends no
    ledger call, and its outcome is the stop's (null for a step that gave no output)."""
    row = d.play(PLAN_DIES, plants)
    problems = []
    expect(problems, (row["outcome"], row["run_status"]) == (None, None), f"end {row['outcome']} {row['run_status']}")
    expect(problems, ledger_calls(row) == [], f"ledger {ledger_calls(row)}")
    expect(problems, names(row)[-1] == "change-review-plan" and answers_of(row, "change-review-plan") == [None], f"steps {names(row)}")
    expect(problems, not row["run_report"] and not row["notes"], f"files {sorted(row['run_report'])}")
    return problems


def scenario_only_too_recent(plants=()):
    row = d.play(TOO_RECENT, plants)
    problems = []
    # CR2: only too_recent sets write no ledger row either
    expect(problems, (row["outcome"], row["run_status"]) == ("too_recent", None), f"end {row['outcome']} {row['run_status']}")
    expect(problems, ledger_calls(row) == [], f"ledger {ledger_calls(row)}")
    expect(problems, "change-review-read-samples" not in names(row) and "change-review-claim" not in names(row) and not row["notes"],
           "a too recent set was reviewed")
    return problems


def scenario_too_recent_beside_a_ready_set(plants=()):
    row = d.play(BESIDE_RECENT, plants)
    problems = []
    expect(problems, ledger_calls(row) == ["start_run", "begin_step", "finish_step", "finish_run"], f"ledger {ledger_calls(row)}")
    expect(problems, len(answers_of(row, "change-verdict")) == 1 and len(row["notes"]) == 2, "the too recent set was worked")
    reports = [json.loads(v) for k, v in row["run_report"].items() if k.endswith(".json")]
    sets = [(s["state"], s["outcome"]) for s in reports[0]["sets"]] if reports else None
    expect(problems, sets == [("ready", "noted"), ("too_recent", "too_recent")], f"run report sets {sets}")
    expect(problems, row["run_status"] == "succeeded", f"run status {row['run_status']}")
    return problems


SAMPLE_READ_FAILS = case_named("sample-read-fails")


def sample_read_fails_then_is_read_again(plants=()):
    """A run whose sample read fails while the set is ready, then a run an hour later on the same ledger and folder whose reads work."""
    ledger = d.LedgerStub()
    with tempfile.TemporaryDirectory() as reports:
        first = d.play(SAMPLE_READ_FAILS, plants, ledger, reports=reports)
        ledger.advance(3600)
        second = d.play(NOTED, plants, ledger, reports=reports)
    return ledger, first, second


def scenario_a_failed_read_is_tried_again_while_the_set_is_ready(plants=()):
    ledger, first, second = sample_read_fails_then_is_read_again(plants)
    problems = []
    read = answers_of(first, "change-review-read-samples")[0]
    expect(problems, (read["status"], read["continue"], read["outcome"]) == ("unavailable", False, "read_failed"), f"reads {read}")
    expect(problems, not set(names(first)) & ({"change-samples", "change-verdict", "change-note", "change-review-write-note"} | set(AGENT_STEPS)),
           f"the failed run went on: {names(first)}")
    expect(problems, not first["notes"], "a note was written for a set whose read failed")
    expect(problems, ledger_calls(first) == ["start_run", "begin_step", "finish_step", "finish_run"], f"ledger {ledger_calls(first)}")
    expect(problems, [c["call"]["step_status"] for c in first["ledger"] if c["call"]["call"] == "finish_step"] == ["failed"], "finish_step")
    expect(problems, (first["outcome"], first["run_status"]) == ("read_failed", "failed"), f"end {first['outcome']} {first['run_status']}")
    expect(problems, (second["outcome"], second["run_status"]) == ("noted", "succeeded"), f"second {second['outcome']} {second['run_status']}")
    expect(problems, len(second["notes"]) == 2, "the next run wrote no note")
    decisions = [c["answer"]["decision"] for c in ledger.calls if c["call"]["call"] == "begin_step"]
    expect(problems, decisions == ["go", "go"], f"decisions {decisions}")
    return problems


def scenario_gate_of_step_8_fails(plants=()):
    row = d.play(CURRENT_GATE, plants)
    problems = []
    try:
        gates = bodies_of(row, "change-verdict")[0]["gates"]
        expect(problems, (gates["baseline"]["continue"], gates["current_confirm"]["continue"]) == (True, False), f"gates {gates}")
        verdict = answers_of(row, "change-verdict")[0]
        expect(problems, (verdict["verdict"], verdict["rule"], verdict["continue"]) == ("could not check", "gate_failed", False), "verdict")
    except (IndexError, KeyError, TypeError) as e:
        problems.append(f"missing {e!r}")
    expect(problems, "change-samples" not in names(row) and "change-review-significance" not in names(row), "samples were cut")
    expect(problems, "change-note" in names(row) and len(row["notes"]) == 2, "no note was written")
    expect(problems, (row["outcome"], row["run_status"]) == ("noted", "succeeded"), f"end {row['outcome']} {row['run_status']}")
    return problems


def with_a_calm_night_and_no_query_store(night_dir):
    """A night whose waits do not regress and whose Query Store was not collected (C37.1, PR 195 review L2). The change night
    regresses on CXPACKET, and rule 4 (regression) comes before rule 5 (undecided), so the metric that was not judged is hidden
    there. Here the CXPACKET trend takes the points of the quiet SOS_SCHEDULER_YIELD trend, so no wait moves, and the Query Store
    read is Lite's `not_collected` answer. The night has no change.json, whose agreement checks allow the recordings of the change
    night only."""
    d.without_marker(night_dir)

    def calm(doc):
        quiet = doc["lab-f/SOS_SCHEDULER_YIELD"]["trend"]
        loud = doc["lab-f/CXPACKET"]["trend"]
        assert len(quiet) == len(loud), "the two trends no longer have the same points"
        for point, same in zip(loud, quiet):
            point["wait_time_ms_per_second"] = same["wait_time_ms_per_second"]
    d.edit_json(night_dir / "get_wait_trend.json", calm)
    d.edit_json(night_dir / "get_query_store_duration_trend.json", lambda doc: doc.update(
        {"lab-f": {"status": "not_collected", "message": "Query Store is not collected for this server.",
                   "hints": {"collector": "query_store"}}}))


NOT_JUDGED = d.Case("a-metric-not-judged", mutate=with_a_calm_night_and_no_query_store)


def scenario_a_metric_not_judged(plants=()):
    """No wait regresses and the Query Store metric was not judged: the verdict is `could not check` by rule 5, the metric is listed
    as not judged and the note says so. A regression would hide it (rule 4), and the change night has one."""
    row = d.play(NOT_JUDGED, plants)
    problems = []
    try:
        verdict = answers_of(row, "change-verdict")[0]
        expect(problems, (verdict["verdict"], verdict["rule"]) == ("could not check", "undecided"), f"verdict {verdict['verdict']} {verdict['rule']}")
        expect(problems, not any(m["decision"] == "regression" for m in verdict["per_metric"]), "a metric still regresses")
        expect(problems, verdict["listed"]["not_judged"] == ["query_store_elapsed_ms_per_second"], f"listed {verdict['listed']}")
        expect(problems, any("could not be judged (not_collected)" in r for r in verdict["reasons"]), f"reasons {verdict['reasons']}")
    except (IndexError, KeyError, TypeError) as e:
        problems.append(f"missing {e!r}")
    note = "".join(str(text) for text in row["notes"].values())
    expect(problems, "Not judged: query_store_elapsed_ms_per_second." in note, "the note does not say that the metric was not judged")
    expect(problems, (row["outcome"], row["run_status"]) == ("noted", "succeeded"), f"end {row['outcome']} {row['run_status']}")
    return problems


def takeover(plants=()):
    """A note step that dies after it placed the files, a run at once, and a run after the stale limit, on one ledger and one folder."""
    ledger = d.LedgerStub()
    with tempfile.TemporaryDirectory() as reports:
        first = d.play(NOTED, plants, ledger, reports=reports, dying_note=True)
        second = d.play(NOTED, plants, ledger, reports=reports)
        ledger.advance(STALE)
        third = d.play(NOTED, plants, ledger, reports=reports)
    return ledger, first, second, third


def scenario_died(plants=()):
    ledger, first, second, _ = takeover(plants)
    problems = []
    asked = [(c["answer"], c["continue"]) for c in first["calls"] if c["step"] == "change-review-write-note"]
    expect(problems, asked == [(None, False)], f"the note step answered {asked}")
    expect(problems, ledger_calls(first) == ["start_run", "begin_step", "finish_run"], f"ledger {ledger_calls(first)}")
    expect(problems, (first["outcome"], first["run_status"]) == ("step_failed", "failed"), f"end {first['outcome']} {first['run_status']}")
    expect(problems, ledger.steps.get("change-review:" + change_key_of(first), {}).get("status") != "failed", "the key was freed")
    expect(problems, (second["outcome"], second["run_status"]) == ("held", "failed"), f"second {second['outcome']}")
    return problems


def scenario_held(plants=()):
    _, _, second, _ = takeover(plants)
    problems = []
    expect(problems, (second["outcome"], second["run_status"]) == ("held", "failed"), f"end {second['outcome']} {second['run_status']}")
    expect(problems, ledger_calls(second) == ["start_run", "begin_step", "finish_run"], f"ledger {ledger_calls(second)}")
    expect(problems, not set(names(second)) & {"change-review-read-samples", "change-note", "change-review-write-note"}, "a held set was worked")
    return problems


def scenario_held_by_the_same_run(plants=()):
    """A retry with the run key of a run whose note step died: begin_step answers in_progress on the run's own claim, the set is held,
    and the run ends failed, which the ledger accepts. The word that the table gave before CR6a, incomplete, is refused (50022)
    while the run's own claim is started, so the run row stayed running (CR6a, M1 of the review of PR 195)."""
    ledger = d.LedgerStub()
    with tempfile.TemporaryDirectory() as reports:
        first = d.play(NOTED, plants, ledger, execution_id="heldsamerun1", reports=reports, dying_note=True)
        second = d.play(NOTED, plants, ledger, execution_id="heldsamerun1", reports=reports)
    problems = []
    expect(problems, first["run_key"] == second["run_key"], "the two runs have two keys")
    expect(problems, (second["outcome"], second["run_status"]) == ("held", "failed"), f"end {second['outcome']} {second['run_status']}")
    sent = [c["answer"].get("run_status") for c in ledger.calls if c["call"]["call"] == "finish_run"]
    expect(problems, sent == ["failed", "failed"], f"finish_run words {sent}")
    expect(problems, all(c["answer"]["status"] == "ok" for c in ledger.calls if c["call"]["call"] == "finish_run"), "finish_run was refused")
    expect(problems, list(ledger.runs.values()) == ["failed"], f"the run row is {list(ledger.runs.values())}")
    return problems


def scenario_already_noted(plants=()):
    ledger, _, _, third = takeover(plants)
    problems = []
    decisions = [c["answer"]["decision"] for c in ledger.calls if c["call"]["call"] == "begin_step"]
    expect(problems, decisions == ["go", "in_progress", "go"], f"decisions {decisions}")
    expect(problems, (third["outcome"], third["run_status"]) == ("already_noted", "succeeded"), f"end {third['outcome']} {third['run_status']}")
    finished = [c["call"] for c in ledger.calls if c["call"]["call"] == "finish_step"]
    expect(problems, [(c["attempt"], c["step_status"]) for c in finished] == [(2, "finished")], f"finish_step {finished}")
    # CR4: the note files were there, so the claim step finished the claim at once and the set made no model call
    claim = answers_of(third, "change-review-claim")[0]
    expect(problems, (claim["status"], claim["continue"], claim["outcome"], claim["decision"]) == ("ok", False, "already_noted", "go"),
           f"claim {claim}")
    expect(problems, not set(names(third)) & {"change-review-read-samples", "change-note", "change-review-write-note"},
           f"the already noted set was worked: {names(third)}")
    expect(problems, ledger_calls(third) == ["start_run", "begin_step", "finish_step", "finish_run"], f"ledger {ledger_calls(third)}")
    return problems


def scenario_a_lone_file_is_written_again(plants=()):
    """C51.2 of #123 (L7 of the review of PR 195): a run that was stopped between the two moves of the note leaves one file, in a new run
    with a new ledger row. The run is noted and the folder holds one pair, for a lone .md and for a lone .json."""
    problems = []
    for gone in ("md", "json"):
        with tempfile.TemporaryDirectory() as reports:
            first = d.play(NOTED, plants, reports=reports)
            key = change_key_of(first)
            (Path(reports) / "notes" / "lab-f" / f"{key}.{gone}").unlink()
            row = d.play(NOTED, plants, reports=reports)
        expect(problems, (row["outcome"], row["run_status"]) == ("noted", "succeeded"), f"lone .{'json' if gone == 'md' else 'md'}: "
                                                                                        f"end {row['outcome']} {row['run_status']}")
        expect(problems, sorted(row["notes"]) == [f"lab-f/{key}.json", f"lab-f/{key}.md"], f"notes {sorted(row['notes'])}")
        expect(problems, ledger_calls(row) == ["start_run", "begin_step", "finish_step", "finish_run"], f"ledger {ledger_calls(row)}")
    return problems


def scenario_already_reviewed(plants=()):
    ledger = d.LedgerStub()
    d.play(NOTED, plants, ledger)
    second = d.play(NOTED, plants, ledger)
    problems = []
    expect(problems, (second["outcome"], second["run_status"]) == ("already_reviewed", "succeeded"), f"end {second['outcome']}")
    expect(problems, ledger_calls(second) == ["start_run", "begin_step", "finish_run"], f"ledger {ledger_calls(second)}")
    expect(problems, "change-review-write-note" not in names(second) and not second["notes"], "the note was written again")
    return problems


def scenario_finish_step_refused(plants=()):
    ledger = d.LedgerStub()
    ledger.failing = {"finish_step"}
    row = d.play(NOTED, plants, ledger)
    problems = []
    expect(problems, row["outcome"] == "ledger_failed", f"outcome {row['outcome']}")
    expect(problems, ledger_calls(row) == ["start_run", "begin_step", "finish_step", "finish_run"], f"ledger {ledger_calls(row)}")
    sent = [c for c in row["ledger"] if c["call"]["call"] == "finish_run"]
    expect(problems, [c["answer"].get("run_status") for c in sent] == ["failed"] and row["run_status"] == "failed", f"finish_run {sent}")
    expect(problems, ledger.steps["change-review:" + change_key_of(row)]["status"] == "started", "the step key was not left started")
    written = answers_of(row, "change-review-write-note")
    expect(problems, [(w or {}).get("outcome") for w in written] == ["ledger_failed"]
           and "finish_step" in " ".join(written[0].get("reasons") or []), f"the note step answered {written}")
    return problems


def scenario_finish_step_refused_at_a_set_goes_on_to_the_next(plants=()):
    """C37.1 (1) of #123 (L1 of the review of PR 195): on a night of two sets a finish_step that the ledger refuses ends its set alone
    (ledger_failed, the key left started), and the second set is claimed and written, as a held claim does. The `noted` night has one
    set, so a loop that ended at the first refusal passed there."""
    ledger = d.LedgerStub()
    ledger.failing = {"finish_step"}
    row = d.play(CANNOT_PLACE, plants, ledger)
    problems = []
    expect(problems, ledger_calls(row) == ["start_run", "begin_step", "finish_step", "begin_step", "finish_step", "finish_run"],
           f"ledger {ledger_calls(row)}")
    written = [(w or {}).get("outcome") for w in answers_of(row, "change-review-write-note")]
    expect(problems, written == ["ledger_failed", "ledger_failed"], f"the note steps answered {written}")
    expect(problems, (row["outcome"], row["run_status"]) == ("ledger_failed", "failed"), f"end {row['outcome']} {row['run_status']}")
    expect(problems, sorted(s["status"] for s in ledger.steps.values()) == ["started", "started"], f"steps {ledger.steps}")
    expect(problems, len(row["notes"]) == 4, f"notes {sorted(row['notes'])}")
    return problems


def scenario_a_stop_ends_only_its_set(plants=()):
    """A stop in the set loop ends that set alone (the interpreter's loop): on a night of two sets whose claims are both held, each set
    gets its claim, and the run ends failed with held twice."""
    ledger = d.LedgerStub()
    ledger.answering = {"begin_step": {"status": "ok", "decision": "in_progress", "attempts": 1}}
    row = d.play(CANNOT_PLACE, plants, ledger)
    problems = []
    claims = [(a or {}).get("outcome") for a in answers_of(row, "change-review-claim")]
    expect(problems, claims == ["held", "held"], f"claims {claims}")
    expect(problems, (row["outcome"], row["run_status"]) == ("held", "failed"), f"end {row['outcome']} {row['run_status']}")
    expect(problems, ledger_calls(row) == ["start_run", "begin_step", "begin_step", "finish_run"], f"ledger {ledger_calls(row)}")
    return problems


def scenario_three_servers(plants=()):
    """#147 part 10a and part 9a: a night of three servers with the set on the middle one. Every server is read before the plan, and
    a server loop that ends at the first stop never reads the set."""
    row = d.play(THREE_SERVERS, plants)
    problems = []
    reads = [c["body"]["server"] for c in row["calls"] if c["step"] == "change-review-read-changes"]
    expect(problems, reads == ["lab-a", "lab-f", "lab-b"], f"reads {reads}")
    expect(problems, (row["outcome"], row["run_status"]) == ("noted", "succeeded"), f"end {row['outcome']} {row['run_status']}")
    expect(problems, names(row).count("change-review-claim") == 1, f"claims {names(row).count('change-review-claim')}")
    return problems


def scenario_too_old(plants=()):
    """A set that is too old is not ready: it gets no sample reads, and the note says could not check."""
    row = d.play(TOO_OLD, plants)
    problems = []
    expect(problems, (row["outcome"], row["run_status"]) == ("noted", "succeeded"), f"end {row['outcome']} {row['run_status']}")
    try:
        expect(problems, answers_of(row, "change-candidates")[0]["sets"][0]["state"] == "too_old", "the set is not too_old")
        verdict = answers_of(row, "change-verdict")[0]
        expect(problems, (verdict["rule"], verdict["verdict"]) == ("not_placed", "could not check"), f"verdict {verdict['rule']}")
        expect(problems, bodies_of(row, "change-note")[0].get("gates") is None, "the note got gates")
    except (IndexError, KeyError, TypeError) as e:
        problems.append(f"missing {e!r}")
    expect(problems, not set(names(row)) & {"change-review-read-samples", "change-samples", "change-review-significance"},
           f"a set that is not ready was read: {names(row)}")
    ready = [(a or {}).get("outcome") for a in answers_of(row, "change-review-ready")]
    expect(problems, ready == ["not_ready"], f"ready {ready}")
    expect(problems, ledger_calls(row) == ["start_run", "begin_step", "finish_step", "finish_run"], f"ledger {ledger_calls(row)}")
    return problems


def scenario_begin_step_refused(plants=()):
    ledger = d.LedgerStub()
    ledger.failing = {"begin_step"}
    row = d.play(NOTED, plants, ledger)
    problems = []
    expect(problems, (row["outcome"], row["run_status"]) == ("ledger_failed", "failed"), f"end {row['outcome']} {row['run_status']}")
    expect(problems, ledger_calls(row) == ["start_run", "begin_step", "finish_run"], f"ledger {ledger_calls(row)}")
    expect(problems, "change-review-write-note" not in names(row), "a note was written")
    return problems


def scenario_start_run_refused(plants=()):
    ledger = d.LedgerStub()
    ledger.failing = {"start_run"}
    row = d.play(NOTED, plants, ledger)
    problems = []
    expect(problems, (row["outcome"], row["run_status"]) == ("ledger_failed", None), f"end {row['outcome']} {row['run_status']}")
    # start_run follows change-candidates (CR2), so the reads ran, and nothing after it
    expect(problems, ledger_calls(row) == ["start_run"] and "change-review-claim" not in names(row), f"went on: {names(row)}")
    expect(problems, "change-review-write-run-report" not in names(row), "a run report was written")
    return problems


def scenario_already_succeeded(plants=()):
    ledger = d.LedgerStub()
    ledger.runs["n8n:abc"] = "succeeded"
    row = d.play(NOTED, plants, ledger, execution_id="abc")
    problems = []
    expect(problems, (row["outcome"], row["run_status"]) == ("already_succeeded", None), f"end {row['outcome']} {row['run_status']}")
    expect(problems, ledger_calls(row) == ["start_run"] and "change-review-claim" not in names(row), f"went on: {names(row)}")
    expect(problems, "change-review-write-run-report" not in names(row), "a run report was written")
    return problems


def scenario_finish_run_refused(plants=()):
    """A ledger that answers {status: error} for finish_run, an answer and not a raised error: the run is not recorded as ended."""
    ledger = d.LedgerStub()
    ledger.answering = {"finish_run": {"status": "error", "message": "50022 the run has a started step"}}
    row = d.play(NOTED, plants, ledger)
    problems = []
    expect(problems, ledger_calls(row)[-1] == "finish_run", f"ledger {ledger_calls(row)}")
    expect(problems, row["run_status"] is None, f"run status {row['run_status']}")
    expect(problems, row["outcome"] == "ledger_failed", f"outcome {row['outcome']}")
    expect(problems, "finish_run" in row.get("message", ""), "no message")
    return problems


def agent_calls(row):
    return [s for s in names(row) if s in AGENT_STEPS]


def note_lines(row):
    return answers_of(row, "change-note")[0]["markdown"].split("\n")


def built_by_path(row, problems):
    """Every body is one that a workflow file can build (#147 part 10c, part 9a): the driver sends check-input the `check_finding` of
    change-verdict and the investigation, and change-note the verdict, the investigation and the number check, each an object of an
    earlier answer, never a record it builds itself (the row's `unbuilt` lists the keys that were). A path to a step that did not run
    leaves its key out, which the step reads as null."""
    expect(problems, "unbuilt" not in row, f"bodies built in code: {row.get('unbuilt')}")
    for call in row["calls"]:
        if call["step"] == "change-note":
            expect(problems, set(call["body"]) <= {"server", "as_of", "set", "gates", "verdict", "investigation", "number_check"}
                   and {"server", "as_of", "set", "verdict"} <= set(call["body"]), f"change-note body keys {sorted(call['body'])}")
        if call["step"] == "morning-check-check-input":
            expect(problems, set(call["body"]) == {"finding", "investigation"}, f"check-input body keys {sorted(call['body'])}")


def scenario_agent_kept(plants=()):
    """The regression row, whose recorded answer holds only numbers of the data: steps 12 and 13 run after change-verdict and before
    change-note (CR5, CR6), with the verdict's finding and its page as the data, and the note keeps the text."""
    row = d.play(NOTED, plants)
    problems = []
    expect(problems, agent_calls(row) == AGENT_STEPS, f"agent steps {agent_calls(row)}")
    order = names(row)
    for before, after in (("change-verdict", "investigation-step"), ("investigation-step", "morning-check-check-input"),
                          ("morning-check-check-input", "number-check"), ("number-check", "change-note")):
        expect(problems, before in order and after in order and order.index(before) < order.index(after), f"order {before} {after}")
    try:
        verdict, step_answer = answers_of(row, "change-verdict")[0], answers_of(row, "investigation-step")[0]
        investigation = step_answer["result"]
        expect(problems, bodies_of(row, "investigation-step")[0] == {"finding": verdict["finding"]}, "the agent got another finding")
        built_by_path(row, problems)
        # check-input gets the one record check_finding of change-verdict, and the investigation as it is.
        checking = bodies_of(row, "morning-check-check-input")[0]
        expect(problems, checking == {"finding": verdict["check_finding"], "investigation": step_answer}, "the check input is not check_finding and the investigation")
        expect(problems, checking["finding"]["data"] == verdict["page"], "the check input has no page as its data")
        expect(problems, checking["finding"]["investigate"] == {"finding": verdict["finding"]}, "the check input has another finding to investigate")
        # change-note gets the outputs of the two steps as they are, and no `agent`: the rules for it are change-note's.
        body = bodies_of(row, "change-note")[0]
        expect(problems, "agent" not in body, "the note got an agent")
        expect(problems, body["investigation"] == step_answer, "the note got another investigation")
        expect(problems, body["number_check"] == answers_of(row, "number-check")[0], "the note got another number check")
        expect(problems, body["number_check"]["status"] == "ok" and body["number_check"]["unsupported"] == [], "the number check")
        note = answers_of(row, "change-note")[0]
        expect(problems, note["note"]["explanation"]["kept"] is True and investigation["summary"] in note["markdown"], "text not kept")
        # The proposed fix is the `what` of the answer's fix, on its own line (change-note applies the rule for `agent`).
        expect(problems, note["note"]["proposed_fix"] == investigation["proposed_fix"]["what"]
               and "Proposed fix (for a person, not run): " + investigation["proposed_fix"]["what"] in note_lines(row), "the proposed fix")
        expect(problems, row["outcome"] == "noted" and row["run_status"] == "succeeded", f"end {row['outcome']} {row['run_status']}")
    except (IndexError, KeyError, TypeError) as e:
        problems.append(f"missing {e!r}")
    return problems


def scenario_agent_not_run_without_continue(plants=()):
    """A verdict whose continue is false (a restart: could not check) runs neither agent step, and change-note gets a null investigation and
    a null number check (CR5)."""
    row = d.play(RESTART, plants)
    problems = []
    verdict = answers_of(row, "change-verdict")[0]
    expect(problems, verdict["continue"] is False and verdict["check_finding"] is None, f"the verdict continued: {verdict['rule']}")
    expect(problems, agent_calls(row) == [], f"agent steps {agent_calls(row)}")
    body = bodies_of(row, "change-note")[0]
    expect(problems, (body.get("investigation"), body.get("number_check")) == (None, None), "the note got an investigation or a number check")
    built_by_path(row, problems)
    expect(problems, any(l.startswith("No explanation was asked for") for l in note_lines(row)), "the note does not say none was asked for")
    return problems


def scenario_agent_invented_number(plants=()):
    """The text has a number that no read holds: number-check says so, the verdict stays regression, and the note holds the fixed
    text with that number and neither the text nor the proposed fix."""
    row = d.play(AGENT_INVENTED, plants)
    problems = []
    expect(problems, agent_calls(row) == AGENT_STEPS, f"agent steps {agent_calls(row)}")
    try:
        check = answers_of(row, "number-check")[0]
        expect(problems, [u["number"] for u in check["unsupported"]] == ["7777"], f"unsupported {check['unsupported']}")
        body = bodies_of(row, "change-note")[0]
        expect(problems, body["number_check"] == check, "the note got another check")
        built_by_path(row, problems)
        lines = note_lines(row)
        text = "\n".join(lines)
        expect(problems, lines[2] == "Verdict: regression", f"verdict line {lines[2]}")
        expect(problems, "The explanation was not kept: the number check failed, these numbers are not in the data: 7777." in text, "no fixed text")
        expect(problems, body["investigation"]["result"]["summary"] not in text and "Set cost threshold" not in text, "the text or the fix was kept")
    except (IndexError, KeyError, TypeError) as e:
        problems.append(f"missing {e!r}")
    return problems


def scenario_agent_contradicts(plants=()):
    """The text says nothing moved under a regression verdict: the verdict line is the check's, and the text stays below it."""
    row = d.play(AGENT_CONTRADICTS, plants)
    problems = []
    try:
        lines = note_lines(row)
        summary = answers_of(row, "investigation-step")[0]["result"]["summary"]
        expect(problems, lines[2] == "Verdict: regression", f"verdict line {lines[2]}")
        expect(problems, summary in lines and lines.index(summary) > 2, "the text is not below the verdict line")
        expect(problems, answers_of(row, "number-check")[0]["unsupported"] == [], "the number check found a number")
    except (IndexError, KeyError, TypeError) as e:
        problems.append(f"missing {e!r}")
    return problems


def failed_agent_row(case, steps, kept_text, plants=(), parts_line=None):
    """The common part of the three rows of an agent step that fails or writes nothing (CR8 on #147): a failed agent step never fails
    the set (CR6), so the row ends noted and succeeded, the agent steps are those of `steps` and no others, the note's explanation is
    not kept and its text is the fixed one, `kept_text`. Returns the row, the problems and the body that change-note was given (its
    `investigation` and `number_check` are the outputs of the two steps as they are)."""
    row = d.play(case, plants)
    problems = []
    expect(problems, (row["outcome"], row["run_status"]) == ("noted", "succeeded"), f"end {row['outcome']} {row['run_status']}")
    expect(problems, agent_calls(row) == steps, f"agent steps {agent_calls(row)}")
    built_by_path(row, problems)
    body = None
    try:
        body = bodies_of(row, "change-note")[0]
        note = answers_of(row, "change-note")[0]
        # The data holds every line of the explanation that the markdown shows: the fixed text, then the line naming the parts not read (#147 part 10c, round 1).
        whole_text = kept_text if parts_line is None else kept_text + "\n" + parts_line
        expect(problems, note["note"]["explanation"] == {"kept": False, "text": whole_text}, f"explanation {note['note']['explanation']}")
        expect(problems, kept_text in note_lines(row), "the note does not say why it has no explanation")
        expect(problems, "Set cost threshold" not in note["markdown"], "the proposed fix was kept")
        expect(problems, len(row["notes"]) == 2, f"notes {sorted(row['notes'])}")
    except (IndexError, KeyError, TypeError) as e:
        problems.append(f"missing {e!r}")
    return row, problems, body


def scenario_agent_no_write_up(plants=()):
    """The recorded answer has no summary, so it fails schema.json: the investigation step gives status error and no write-up, so
    the note has no agent (change-note's rule), and the number check and check-input do not run."""
    row, problems, body = failed_agent_row(AGENT_NO_WRITE_UP, ["investigation-step"],
                                           "No explanation was written: the agent step gave no answer.", plants)
    investigation = answers_of(row, "investigation-step")[0]
    expect(problems, (investigation["status"], investigation["continue"], investigation["result"]) == ("error", False, None),
           f"investigation {investigation['status']} {investigation['continue']}")
    expect(problems, body is not None and body.get("investigation") == investigation and body.get("number_check") is None, f"body {body}")
    return problems


def scenario_agent_stopped_with_a_summary(plants=()):
    """The answer has status error and a summary, which the schema allows: the step does not continue, and change-note, given the
    investigation as it is, does not keep the text: the note says the investigation did not finish (status error)."""
    row, problems, body = failed_agent_row(AGENT_STOPPED, ["investigation-step"],
                                           "The explanation was not kept: the investigation did not finish (status error).", plants)
    investigation = answers_of(row, "investigation-step")[0]
    expect(problems, (investigation["status"], investigation["continue"]) == ("error", False), f"investigation {investigation['status']}")
    expect(problems, body is not None and body.get("investigation") == investigation and body.get("number_check") is None, f"body {body}")
    expect(problems, investigation["result"]["summary"] not in answers_of(row, "change-note")[0]["markdown"], "the text was kept")
    return problems


def scenario_agent_check_input_stops(plants=()):
    """check-input is given an investigation whose tool data was cut and stops: number-check does not run, change-note gets a null
    number check and says the number check did not run."""
    row, problems, body = failed_agent_row(AGENT_CHECK_STOPS, ["investigation-step", "morning-check-check-input"],
                                           "The explanation was not kept: the number check did not run.", plants)
    investigation, checked = answers_of(row, "investigation-step")[0], answers_of(row, "morning-check-check-input")[0]
    expect(problems, (investigation["status"], investigation["continue"]) == ("ok", True), f"investigation {investigation['status']}")
    expect(problems, checked["continue"] is False, f"check-input {checked['status']} {checked['continue']}")
    expect(problems, body is not None and body.get("investigation") == investigation and body.get("number_check") is None, f"body {body}")
    expect(problems, investigation["result"]["summary"] not in answers_of(row, "change-note")[0]["markdown"], "the text was kept")
    return problems


def scenario_agent_step_times_out(plants=()):
    """The runner answers 504 for the investigation step: that is a step with no output, as the engines read it, so change-note gets a
    null investigation, no other agent step runs, and the set is noted (field-1 M1 of round 1 on PR 247: the driver used to raise)."""
    row, problems, body = failed_agent_row(AGENT_TIMES_OUT, ["investigation-step"],
                                           "No explanation was written: the agent step gave no answer.", plants)
    call = next(c for c in row["calls"] if c["step"] == "investigation-step")
    expect(problems, (call["answer"], call["continue"]) == (None, None), f"investigation {call['answer']} {call['continue']}")
    expect(problems, body is not None and (body.get("investigation"), body.get("number_check")) == (None, None), f"body {body}")
    return problems


def scenario_agent_number_check_errors(plants=()):
    """number-check answers status error: the note holds the fixed text for a check that did not pass, and neither the text nor the fix."""
    row, problems, body = failed_agent_row(AGENT_NUMBER_CHECK_ERRORS, AGENT_STEPS,
                                           "The explanation was not kept: the number check failed, it did not pass.", plants)
    checked = answers_of(row, "number-check")[0]
    expect(problems, (checked["status"], checked["continue"], checked["unsupported"]) == ("error", False, []), f"number-check {checked}")
    expect(problems, body is not None and body["number_check"] == checked, f"body {body}")
    return problems


def not_read_row(case, status, part_line, plants=()):
    """CR8 point 3 on #147: the investigation's status is `status` (it could not read a part) and the number check still passes. The
    steps all run, the note does not keep the text or the fix, says the investigation did not finish, and names the part."""
    row, problems, body = failed_agent_row(case, AGENT_STEPS, f"The explanation was not kept: the investigation did not finish (status {status}).", plants, part_line)
    investigation, checked = answers_of(row, "investigation-step")[0], answers_of(row, "number-check")[0]
    expect(problems, (investigation["status"], investigation["continue"]) == (status, True), f"investigation {investigation['status']}")
    expect(problems, (checked["status"], checked["continue"], checked["unsupported"]) == ("ok", True, []), f"number-check {checked}")
    expect(problems, part_line in note_lines(row), f"the note does not name the parts: {part_line}")
    expect(problems, investigation["result"]["summary"] not in answers_of(row, "change-note")[0]["markdown"], "the text was kept")
    expect(problems, body is not None and body["investigation"] == investigation and body["number_check"] == checked, f"body {body}")
    return problems


def scenario_agent_investigation_unavailable(plants=()):
    """Status unavailable, for a part the agent made no call for: the part is not a tool of the step's calls, so its name is not shown."""
    return not_read_row(AGENT_UNAVAILABLE, "unavailable", "These parts were not read: a part the agent named (not_called).", plants)


def scenario_agent_investigation_not_collected(plants=()):
    """Status not_collected, for a tool of the step's calls: the part is named."""
    return not_read_row(AGENT_NOT_COLLECTED, "not_collected", "These parts were not read: get_server_config_changes (not_collected).", plants)


# plant name -> (scenario that must catch it). The plants held_goes_on, already_done_writes and already_noted_goes_on of the driver
# before part 9a are one plant now, claim_goes_on: a file has one on_false for the claim, and the words held, already_reviewed and
# already_noted are the claim step's own (test_cr_claim.py).
PLANTS = {
    # Changes of the driver's FLOW table (flow_driver.flow_of).
    "agent_for_no_continue": scenario_agent_not_run_without_continue,
    "agent_dropped": scenario_agent_kept,
    "number_check_skipped": scenario_agent_invented_number,
    "note_without_ledger": scenario_noted,
    "gate_ignored": scenario_gate_of_step_8_fails,
    "gate_stops": scenario_gate_of_step_8_fails,
    "claim_goes_on": scenario_held,
    "ready_stops": scenario_too_old,
    "start_run_first": scenario_no_change,
    "report_before_start_off": scenario_no_change,
    "bare_run_key": scenario_noted,
    # Rules of the run (flow_driver.run_flow) and of the ledger step.
    "finish_run_refusal_ignored": scenario_finish_run_refused,
    "failed_start_run_goes_on": scenario_start_run_refused,
    "already_succeeded_fails": scenario_already_succeeded,
    "success_end_always": scenario_held,
    "held_ends_incomplete": scenario_held_by_the_same_run,
    "gate_of_for_candidates": scenario_noted,
    "stop_ends_the_loop": scenario_a_stop_ends_only_its_set,
    "server_stop_ends_the_loop": scenario_three_servers,
    "report_for_a_failed_plan": scenario_plan_dies,
    # Host steps with one rule planted (planted_step.py): the plan's needs-a-row rule (CR2, CR2b, CR2c), the ready step, the gates
    # step and the words of the run report.
    "start_run_for_too_recent": scenario_only_too_recent,
    "start_run_skipped_when_not_watched": scenario_no_gate_input,  # the CR2b path the plan reads as no failure (CR2c covers the others)
    "gate_ignored_by_candidates": scenario_gate_fails,
    "bad_input_is_clean": scenario_read_bad_input,
    "step_failed_is_clean": scenario_candidates_no_output,
    "failed_server_list_is_clean": scenario_list_failed,
    "reviewed_in_outcomes": scenario_noted,
    "begin_step_for_too_recent": scenario_too_recent_beside_a_ready_set,
    "ready_for_every_state": scenario_too_old,
    "any_gate_continues": scenario_gate_of_step_8_fails,
    "report_without_outcomes": scenario_noted,
    "finish_step_failure_ignored": scenario_finish_step_refused,
    "claim_stop_read_from_the_note": scenario_already_reviewed,
}


class TheEnds(unittest.TestCase):
    """One case for each end of the table in #147 section 2, and the ends of the ledger."""

    def check(self, scenario):
        self.assertEqual(scenario(), [])

    def test_already_succeeded_from_start_run_ends_with_no_finish_run(self):
        self.check(scenario_already_succeeded)

    def test_no_server_is_a_clean_stop(self):
        self.check(scenario_no_server)

    def test_a_change_read_that_fails_is_changes_not_watched_and_the_run_fails(self):
        self.check(scenario_read_fails)

    def test_a_server_config_gate_that_fails_is_changes_not_watched_and_the_run_fails(self):
        self.check(scenario_gate_fails)

    def test_a_window_that_was_cut_is_changes_not_watched_and_the_ledger_holds_a_failed_run(self):
        self.check(scenario_window_cut)

    def test_a_client_of_lite_that_cannot_start_is_changes_not_watched_and_the_ledger_holds_a_failed_run(self):
        self.check(scenario_no_client)

    def test_a_missing_gate_input_is_changes_not_watched_and_the_ledger_holds_a_failed_run(self):
        self.check(scenario_no_gate_input)

    def test_a_read_changes_step_that_answers_bad_input_leaves_a_failed_row(self):
        self.check(scenario_read_bad_input)

    def test_a_read_changes_step_with_no_output_leaves_a_failed_row(self):
        self.check(scenario_read_no_output)

    def test_a_change_candidates_step_with_no_output_leaves_a_failed_row(self):
        self.check(scenario_candidates_no_output)

    def test_a_server_list_that_failed_leaves_a_failed_row_and_an_empty_one_leaves_none(self):
        self.check(scenario_list_failed)
        self.check(scenario_no_server)

    def test_a_start_run_that_the_ledger_refuses_at_a_stop_that_is_not_watched_is_ledger_failed(self):
        self.check(scenario_not_watched_start_run_refused)

    def test_no_row_is_no_change_and_a_clean_stop(self):
        self.check(scenario_no_change)

    def test_a_plan_step_that_dies_writes_no_run_report_and_sends_no_ledger_call(self):
        self.check(scenario_plan_dies)

    def test_a_stop_in_the_set_loop_ends_only_its_set(self):
        self.check(scenario_a_stop_ends_only_its_set)

    def test_a_night_of_three_servers_reads_every_server_and_notes_the_middle(self):
        self.check(scenario_three_servers)

    def test_only_a_too_recent_set_waits_and_the_run_is_a_clean_stop(self):
        self.check(scenario_only_too_recent)

    def test_a_too_recent_set_beside_a_ready_one_waits_with_no_begin_step(self):
        self.check(scenario_too_recent_beside_a_ready_set)

    def test_a_step_that_the_ledger_holds_as_finished_is_already_reviewed_and_not_written_again(self):
        self.check(scenario_already_reviewed)

    def test_a_step_that_another_run_holds_is_held_and_the_run_ends_failed(self):
        self.check(scenario_held)

    def test_a_retry_with_the_run_key_that_holds_the_claim_ends_failed_and_the_ledger_accepts_it(self):
        self.check(scenario_held_by_the_same_run)

    def test_a_continuing_verdict_runs_the_agent_and_the_number_check_and_the_note_keeps_the_text(self):
        self.check(scenario_agent_kept)

    def test_a_verdict_that_does_not_continue_runs_no_agent_step_and_the_note_gets_agent_null(self):
        self.check(scenario_agent_not_run_without_continue)

    def test_a_number_that_no_read_holds_fails_the_check_and_the_note_has_the_fixed_text(self):
        self.check(scenario_agent_invented_number)

    def test_a_text_that_says_nothing_moved_stays_below_the_verdict_line_of_the_check(self):
        self.check(scenario_agent_contradicts)

    def test_an_agent_step_that_writes_nothing_leaves_agent_null_and_the_set_is_still_noted(self):
        self.check(scenario_agent_no_write_up)

    def test_an_agent_step_that_stopped_with_a_summary_keeps_it_with_a_null_number_check(self):
        self.check(scenario_agent_stopped_with_a_summary)

    def test_a_check_input_that_stops_keeps_the_summary_with_a_null_number_check(self):
        self.check(scenario_agent_check_input_stops)

    def test_a_runner_answer_that_is_not_200_for_the_investigation_step_is_a_null_agent_and_the_set_is_noted(self):
        self.check(scenario_agent_step_times_out)

    def test_a_number_check_that_answers_an_error_keeps_no_text_and_the_set_is_noted(self):
        self.check(scenario_agent_number_check_errors)

    def test_an_investigation_that_could_not_read_a_part_keeps_no_text_though_the_number_check_passes(self):
        self.check(scenario_agent_investigation_unavailable)

    def test_an_investigation_that_found_a_tool_not_collected_names_it_and_keeps_no_text(self):
        self.check(scenario_agent_investigation_not_collected)

    def test_a_ready_set_is_noted_in_the_order_of_the_table_and_the_ledger_wraps_the_note(self):
        self.check(scenario_noted)

    def test_a_finish_step_that_the_ledger_refuses_at_one_set_of_two_ends_that_set_and_the_next_is_worked(self):
        self.check(scenario_finish_step_refused_at_a_set_goes_on_to_the_next)

    def test_a_loop_that_ends_at_the_first_refused_finish_step_is_caught_on_a_night_of_two_sets(self):
        # The `noted` night has one set, so scenario_finish_step_refused cannot tell a loop that ends at the first stop (C37.1 (1) of #123).
        self.assertNotEqual(scenario_finish_step_refused_at_a_set_goes_on_to_the_next({"stop_ends_the_loop"}), [])
        self.assertEqual(scenario_finish_step_refused({"stop_ends_the_loop"}), [])

    def test_a_note_that_is_already_there_after_a_takeover_is_already_noted(self):
        self.check(scenario_already_noted)

    def test_a_run_that_finds_one_file_of_the_note_writes_the_pair_again_and_is_noted(self):
        self.check(scenario_a_lone_file_is_written_again)

    def test_a_sample_read_that_fails_while_the_set_is_ready_writes_no_note_and_calls_no_model_and_the_next_run_notes_it(self):
        self.check(scenario_a_failed_read_is_tried_again_while_the_set_is_ready)

    def test_the_gate_of_step_8_that_fails_still_writes_a_could_not_check_note(self):
        self.check(scenario_gate_of_step_8_fails)

    def test_a_metric_that_was_not_judged_makes_could_not_check_when_no_wait_regresses_and_the_note_lists_it(self):
        self.check(scenario_a_metric_not_judged)

    def test_a_finish_step_that_the_ledger_refuses_ends_ledger_failed_and_sends_finish_run_failed(self):
        self.check(scenario_finish_step_refused)

    def test_a_finish_run_that_the_ledger_answers_with_an_error_is_ledger_failed_and_records_no_run_status(self):
        self.check(scenario_finish_run_refused)

    def test_a_note_step_that_died_with_no_output_sends_no_finish_step_and_the_key_stays_begun(self):
        self.check(scenario_died)

    def test_a_begin_step_that_the_ledger_refuses_ends_ledger_failed_with_no_note(self):
        self.check(scenario_begin_step_refused)

    def test_a_start_run_that_the_ledger_refuses_stops_the_flow_with_no_finish_run(self):
        self.check(scenario_start_run_refused)

    def test_a_set_that_is_too_old_is_noted_as_could_not_check_with_no_sample_reads(self):
        self.check(scenario_too_old)

    def test_a_set_that_cannot_be_placed_is_noted_beside_a_ready_one(self):
        row = d.play(CANNOT_PLACE)
        self.assertEqual((row["outcome"], row["run_status"]), ("noted", "succeeded"), trail(row))
        states = [s["state"] for s in answers_of(row, "change-candidates")[0]["sets"]]
        self.assertEqual(states, ["ready", "cannot_place"])
        self.assertEqual([a["rule"] for a in answers_of(row, "change-verdict")], ["regression", "not_placed"])
        self.assertEqual(len(answers_of(row, "change-review-read-samples")), 1)  # only the ready set is read
        self.assertEqual(ledger_calls(row), ["start_run", "begin_step", "finish_step", "begin_step", "finish_step", "finish_run"])
        self.assertEqual(len(row["notes"]), 4)

    def test_a_start_inside_the_span_is_a_restart_and_the_note_says_could_not_check(self):
        row = d.play(RESTART)
        verdict = answers_of(row, "change-verdict")[0]
        self.assertEqual((verdict["rule"], verdict["verdict"], verdict["restart"]["start_in_window"]), ("restarted", "could not check", True))
        self.assertEqual(bodies_of(row, "change-verdict")[0]["server_start"], "2026-03-09T20:30:00Z")
        self.assertEqual((row["outcome"], row["run_status"]), ("noted", "succeeded"))

    def test_a_start_before_the_span_is_not_a_restart(self):
        row = d.play(BEFORE)
        verdict = answers_of(row, "change-verdict")[0]
        self.assertEqual((verdict["rule"], verdict["restart"]["start_in_window"]), ("regression", False))
        self.assertEqual(bodies_of(row, "change-verdict")[0]["server_start"], "2026-03-09T10:00:00Z")

    def test_a_null_start_is_not_a_restart_and_the_set_is_judged_on_the_rows(self):
        row = d.play(NOTED)
        verdict = answers_of(row, "change-verdict")[0]
        self.assertIsNone(bodies_of(row, "change-verdict")[0]["server_start"])
        self.assertEqual((verdict["rule"], verdict["restart"]["start_in_window"], verdict["restart"]["server_start"]),
                         ("regression", False, None))

    def test_the_query_store_metric_of_the_change_night_is_read_and_the_waits_decide(self):
        # The replay serves Lite's query-summed Query Store trend (a call with no query_id, #197), so all four metrics are read.
        row = d.play(NOTED)
        outcomes = {o["name"]: o["status"] for o in answers_of(row, "change-samples")[0]["outcomes"]}
        self.assertEqual(outcomes["query_store_elapsed_ms_per_second"], "ok")
        self.assertEqual(sum(1 for s in outcomes.values() if s == "ok"), 4)
        self.assertEqual(answers_of(row, "change-verdict")[0]["rule"], "regression")


class TheFixture(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.doc = d.generate()

    def test_the_generated_fixture_equals_the_committed_one(self):
        committed = json.loads(d.PARITY.read_text(encoding="utf-8"))
        self.assertEqual(sorted(self.doc["cases"]), sorted(committed["cases"]))
        for name in self.doc["cases"]:
            with self.subTest(case=name):
                self.assertEqual(self.doc["cases"][name], committed["cases"][name], "run flow_driver.py --print to rewrite parity.json")
        self.assertEqual({k: v for k, v in self.doc.items() if k != "cases"}, {k: v for k, v in committed.items() if k != "cases"})

    def test_a_second_run_of_the_night_with_its_note_files_there_is_already_noted_and_makes_no_model_call(self):
        # The second run shares the first run's note folder, so the claim step finds the .json (CR4) and the set ends already_noted.
        row = self.doc["cases"]["second-run-already-reviewed"]
        self.assertEqual((row["outcome"], row["run_status"]), ("already_noted", "succeeded"))
        self.assertEqual([c["step"] for c in row["calls"]].count("change-note"), 0)

    def test_a_night_of_three_servers_with_the_set_on_the_middle_one_reads_all_three_and_notes_the_middle(self):
        # #147 part 10a: a loop over the servers that ends after the first server writes no note. Part 9a: every server is read before
        # the plan, so the third is read before the set's claim. The run's words are the servers' first (no_change twice), then the
        # set's (noted), so the last word, the row's outcome, is noted.
        row = self.doc["cases"]["three-servers-the-middle-has-a-set"]
        steps = [c["step"] for c in row["calls"]]
        reads = [c["body"]["server"] for c in row["calls"] if c["step"] == "change-review-read-changes"]
        self.assertEqual(reads, ["lab-a", "lab-f", "lab-b"])
        self.assertLess(max(i for i, s in enumerate(steps) if s == "change-review-read-changes"), steps.index("change-review-claim"))
        self.assertEqual((row["outcome"], row["run_status"]), ("noted", "succeeded"))
        self.assertEqual(len([c for c in row["calls"] if c["step"] == "change-review-claim"]), 1)
        self.assertEqual(len([p for p in row["notes"] if p.endswith(".json")]), 1)
        self.assertEqual([c["call"]["call"] for c in row["ledger"]], ["start_run", "begin_step", "finish_step", "finish_run"])

    def test_the_finish_run_of_every_row_holds_its_stop_and_report_and_the_ledger_step_picks_the_word(self):
        # #147 part 9a: finish_run sends {stop, report} as the interpreter does, the report is the run report's whole answer, and the
        # ledger picks the word from the report's outcomes (pick_run_status, report_outcomes). A server list that failed is no stop of
        # the run (its step goes on to the plan), so its report goes on and holds the word step_failed.
        finished = [(name, c) for name, row in self.doc["cases"].items() for c in row["ledger"] if c["call"]["call"] == "finish_run"]
        self.assertTrue(finished)
        for name, c in finished:
            self.assertEqual(sorted(c["call"]), ["call", "report", "run_key", "stop", "workflow_name"], name)
        failed = dict(finished)["server-list-failed"]
        self.assertEqual((failed["call"]["stop"], failed["call"]["report"]["output"]["outcomes"], failed["answer"]["run_status"]),
                         (None, ["step_failed"], "failed"))
        noted = dict(finished)["noted"]["call"]["report"]
        self.assertEqual((noted["exit_code"], noted["output"]["outcomes"]), (0, ["noted"]))

    def test_the_agent_steps_are_in_every_row_whose_verdict_continued_and_in_no_other(self):
        # #147 part 10b, CR5: steps 12 and 13 run for a verdict whose continue is true, and the note gets the outputs of that run (part
        # 10c). The rows of CR8 stop early: an answer with no write-up stops after investigation-step, an answer that stopped stops there
        # too, a check-input that stops leaves number-check out, and a step with no output (the 504) leaves the investigation null.
        stops = {"agent-no-write-up": AGENT_STEPS[:1], "agent-stopped-with-a-summary": AGENT_STEPS[:1],
                 "agent-check-input-stops": AGENT_STEPS[:2], "agent-step-times-out": AGENT_STEPS[:1]}
        seen = 0
        for name, row in self.doc["cases"].items():
            with self.subTest(case=name):
                verdicts = [c["answer"]["continue"] for c in row["calls"] if c["step"] == "change-verdict"]
                steps = [c["step"] for c in row["calls"] if c["step"] in AGENT_STEPS]
                self.assertEqual(steps, stops.get(name, AGENT_STEPS) * verdicts.count(True))
                notes = [c["body"].get("investigation") for c in row["calls"] if c["step"] == "change-note"]
                self.assertEqual([a is not None for a in notes], [v and name != "agent-step-times-out" for v in verdicts])
                seen += len(steps)
        self.assertGreater(seen, 0)

    # The 14 rows of the ledger refusals and the run window (#147): name -> (outcome, run status, the ledger calls in order). The values are
    # written here, read once from the committed parity.json. Eleven of them (those with a ledger set-up) differ from the row of `noted` (noted,
    # succeeded, start_run, begin_step, finish_step, finish_run) only in what the ledger did, so a Case whose `ledger` set-up is left out
    # prints the row of `noted` and, once parity.json is printed again, the fixture still equals its committed copy: only these values
    # catch it (a finding on PR 293).
    REFUSAL_ROWS = {
        "run-window-bad-window-end": ("bad_input", None, []),
        "start-run-down-at-sets": ("ledger_failed", None, ["start_run"]),
        "start-run-down-at-stop": ("ledger_failed", None, ["start_run"]),
        "start-run-down-at-list-stop": ("ledger_failed", None, ["start_run"]),
        "already-succeeded-at-sets": ("already_succeeded", None, ["start_run"]),
        "already-succeeded-at-stop": ("already_succeeded", None, ["start_run"]),
        "already-succeeded-at-list-stop": ("already_succeeded", None, ["start_run"]),
        "begin-step-down": ("ledger_failed", "failed", ["start_run", "begin_step", "finish_run"]),
        "finish-step-down": ("ledger_failed", "failed", ["start_run", "begin_step", "finish_step", "finish_run"]),
        "finish-run-down": ("ledger_failed", None, ["start_run", "begin_step", "finish_step", "finish_run"]),
        "finish-run-error-answer": ("ledger_failed", None, ["start_run", "begin_step", "finish_step", "finish_run"]),
        "claim-held": ("held", "failed", ["start_run", "begin_step", "finish_run"]),
        "skipped-row": ("noted", "succeeded", ["start_run", "begin_step", "finish_step", "finish_run"]),
        "run-report-no-output": (None, "failed", ["start_run", "begin_step", "finish_step", "finish_run"]),
    }

    # `skipped-row` ends as `noted` with the same ledger calls as `noted`, so its tuple above is the one of `noted`: only the skipped
    # rows that its change-candidates answers list tell the two apart. A row not named here lists none (a finding on PR 295).
    SKIPPED_ROWS = {"skipped-row": 1}

    def test_each_refusal_row_holds_its_outcome_its_run_status_and_the_names_of_its_ledger_calls_in_order(self):
        self.assertEqual(len(self.REFUSAL_ROWS), 14)
        for name, (outcome, run_status, calls) in self.REFUSAL_ROWS.items():
            with self.subTest(case=name):
                row = self.doc["cases"][name]
                self.assertEqual((row["outcome"], row["run_status"], ledger_calls(row)), (outcome, run_status, calls))
                skipped = sum(len(a.get("skipped") or []) for a in answers_of(row, "change-candidates"))
                self.assertEqual(skipped, self.SKIPPED_ROWS.get(name, 0), "skipped rows in the change-candidates answers")

    def test_the_fixture_prints_the_same_bytes_twice(self):
        self.assertEqual(d.dump(d.generate()), d.dump(self.doc))

    def test_every_run_status_in_the_fixture_is_the_one_that_the_ledger_step_gives_for_its_outcome(self):
        # A run that sent no start_run (CR2: no change, only too recent sets, no server, and a plan that died) has no run status. A
        # server that is not watched sends one (CR2b), and the run ends failed.
        words = {"noted": "succeeded", "no_change": "succeeded", "already_reviewed": "succeeded", "already_noted": "succeeded", "too_recent": "succeeded",
                 "changes_not_watched": "failed", "bad_input": "failed", "step_failed": "failed", "held": "failed", None: "failed"}
        for name, row in self.doc["cases"].items():
            with self.subTest(case=name):
                sent = [c["call"]["call"] for c in row["ledger"]]
                if row["outcome"] in ("ledger_failed", "already_succeeded"):
                    # The ledger refusal rows (#147): a run that the ledger refused ends failed when its finish_run was answered ok, and
                    # has no status when no finish_run was answered (a start_run that was refused or already succeeded, a finish_run
                    # that was refused).
                    finished = any(c["call"]["call"] == "finish_run" and c["answer"]["status"] == "ok" for c in row["ledger"])
                    self.assertEqual(row["run_status"], "failed" if finished else None)
                else:
                    self.assertEqual(row["run_status"], words[row["outcome"]] if "start_run" in sent else None)


class TheFlowTable(unittest.TestCase):
    """The driver's FLOW is the table of workflows/change-review.json (#147 parts 9a and 9b): the file is FLOW with the trigger, and
    the checker of components/workflow-spec takes it, ledger.report_before_start included (GW37 on #148)."""

    FILE = d.ROOT / "workflows" / "change-review.json"

    def test_the_file_is_the_flow_table_with_the_trigger(self):
        doc = json.loads(self.FILE.read_text(encoding="utf-8"))
        self.assertEqual(doc.pop("trigger"), {"schedule": "0 * * * *", "manual": True})
        self.assertEqual(doc, d.FLOW)

    def test_the_checker_takes_the_file(self):
        import subprocess
        done = subprocess.run([sys.executable, str(d.ROOT / "components" / "workflow-spec" / "check_workflow.py"), str(self.FILE)],
                              capture_output=True, text=True, timeout=120)
        self.assertEqual((done.returncode, json.loads(done.stdout)["continue"]), (0, True), done.stdout)

    def test_each_flow_plant_is_one_change_of_the_table(self):
        for plant in d.FLOW_PLANTS:
            with self.subTest(plant=plant):
                self.assertNotEqual(d.flow_of({plant}), d.FLOW)
        self.assertEqual(d.flow_of(set(d.ROUTER_PLANTS)), d.FLOW)


class Plants(unittest.TestCase):
    """Each rule that the driver adds has a defective copy. The scenario that names it must report a problem when the driver makes it."""

    def test_every_plant_of_the_driver_and_of_the_host_steps_has_a_case(self):
        self.assertEqual(sorted(PLANTS), sorted(set(d.FLOW_PLANTS) | set(d.ROUTER_PLANTS) | set(d.planted_step.PLANTS)))

    def test_each_plant_is_caught_by_its_case(self):
        for plant, scenario in PLANTS.items():
            with self.subTest(plant=plant, case=scenario.__name__):
                problems = scenario({plant})
                print(f"plant {plant} ({scenario.__name__}): {problems[:1]}"[:300], file=sys.stderr)
                self.assertNotEqual(problems, [])


if __name__ == "__main__":
    unittest.main()
