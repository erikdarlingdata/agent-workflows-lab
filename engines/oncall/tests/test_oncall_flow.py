"""Test of the reference flow of the on-call flow (#126 R2, R5, R8, #131): flow_driver.py runs the real steps through the step runner's
run_step against a fresh replay of lab-incident-1, with a recorded model answer and a recording ledger stub, and the rows it
makes are the shared fixture parity.json. The steps are the real ones except in the case to-gate-stops, which runs the stand-in
gate_stops.py for morning-check-lite-to-gate.

    python -B engines/oncall/tests/test_oncall_flow.py

The fixture is written by `python engines/oncall/tests/flow_driver.py --print > engines/oncall/tests/parity.json`. A test below
checks that the driver makes the committed file again, so a change of a step, of the order or of a ledger call shows as a change of
the file in review. The behaviour tests say each rule in words, and the plants are defective copies of single rules that must change a
row. No case calls a model, a SQL Server or a service outside 127.0.0.1.
"""
import json
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path

HERE = Path(__file__).resolve().parent
sys.path.insert(0, str(HERE))
import flow_driver as d  # noqa: E402

REQUEST_ID = json.loads((d.NIGHT_DIR / "investigation.json").read_text(encoding="utf-8"))["request_id"]


def names(row):
    return [c["step"] for c in row["calls"]]


def ledger_calls(row_or_ledger):
    ledger = row_or_ledger["ledger"] if isinstance(row_or_ledger, dict) else row_or_ledger
    return [c["call"]["call"] for c in ledger]


def body_of(row, step):
    found = [c["body"] for c in row["calls"] if c["step"] == step]
    assert len(found) == 1, (step, len(found))
    return found[0]


def unread_as(word):
    def unread(finding):
        """The model's answer when it called no tool: a part could not be read, so the investigation step gives the word `word`."""
        return {"tool_calls": [], "answer": {
            "finding_id": finding["id"], "server": finding["server"], "window_start": finding["window_start"],
            "window_end": finding["window_end"], "status": word, "verdict": "needs_person",
            "summary": "No tool was called, so the blocking could not be checked.", "evidence": [],
            "could_not_check": [{"part": "blocking", "tool_status": word if word == "not_collected" else "not_called"}]}}
    return unread


UNAVAILABLE = d.Case("investigation-unavailable", model=unread_as("unavailable"))  # not a case of the fixture
NOT_COLLECTED = d.Case("investigation-not-collected", model=unread_as("not_collected"))  # nor this one


class TheFlow(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.doc = d.generate()
        cls.rows = cls.doc["cases"]

    def test_the_generated_fixture_equals_the_committed_one(self):
        committed = json.loads(d.PARITY.read_text(encoding="utf-8"))
        self.assertEqual(sorted(self.rows), sorted(committed["cases"]))
        for name in self.rows:
            with self.subTest(case=name):
                self.assertEqual(self.rows[name], committed["cases"][name], "run flow_driver.py --print to rewrite parity.json")
        self.assertEqual({k: v for k, v in self.doc.items() if k != "cases"}, {k: v for k, v in committed.items() if k != "cases"})

    def test_every_end_that_the_driver_picked_is_the_end_that_the_ledger_step_picks(self):
        # setUpClass ran the cases of the fixture, so STOPS_SEEN holds their stops (submitted, investigation_failed and the rest, not
        # ledger_failed). The tests of TheLedger and Plants add stops to it too, but a class that runs after this one adds nothing
        # to what this test sees, so it makes the ledger_failed end itself: a ledger that refuses finish_step.
        ledger = d.LedgerStub()
        ledger.failing = {"finish_step"}
        failed = d.play(d.CASES[0], ledger=ledger)
        self.assertEqual(failed["outcome"], "ledger_failed")
        self.assertEqual(failed["run_status"], d.ledger_step_end("error", "ledger_failed"))  # the end that the ledger got
        self.assertIn(("error", "ledger_failed"), d.STOPS_SEEN)
        self.assertIn(("ok", "submitted"), d.STOPS_SEEN)
        self.assertIn(("precondition", "investigation_failed"), d.STOPS_SEEN)
        for status, outcome in sorted(d.STOPS_SEEN, key=str):
            with self.subTest(stop=(status, outcome)):
                self.assertEqual(d.oc.ledger_end(status, outcome), d.ledger_step_end(status, outcome))

    def test_the_submitted_report_goes_in_the_order_of_r5_and_the_ledger_wraps_the_submit(self):
        row = self.rows["submitted-report"]
        steps = names(row)
        self.assertEqual(steps[:5], ["lite:list_investigation_requests", "investigation-request-pick", "oncall-claim",
                                     "oncall-window", "morning-check-read-collection-log"])
        for before, after in (("oncall-claim", "oncall-window"), ("collection-health-gate", "investigation-step"),
                              ("investigation-step", "oncall-investigation-check"),
                              ("oncall-investigation-check", "investigation-report"),
                              ("investigation-report", "oncall-write-report"),
                              ("oncall-write-report", "oncall-submit")):
            self.assertLess(steps.index(before), steps.index(after), (before, after))
        self.assertEqual((row["outcome"], row["run_status"]), ("submitted", "succeeded"))
        self.assertEqual(ledger_calls(row), ["start_run", "begin_step", "finish_step", "finish_run"])
        start, begin, finish_step, finish_run = [c["call"] for c in row["ledger"]]
        key = "step-runner:<execution_id>"
        self.assertEqual(row["run_key"], key)
        self.assertEqual(start, {"call": "start_run", "workflow_name": "oncall", "scheduled_for": None, "started_by": None,
                                 "run_key": key})
        self.assertEqual(begin, {"call": "begin_step", "run_key": key, "step_name": "oncall-submit",
                                 "effect_key": f"submit:{REQUEST_ID}", "stale_after_seconds": 900, "take_over_stale": 1})
        self.assertEqual((finish_step["effect_key"], finish_step["attempt"], finish_step["step_status"]),
                         (f"submit:{REQUEST_ID}", 1, "finished"))
        # Part 3's form (GW32 on #148): the stop of the run and the whole answer of investigation-report (GW22a), and no run_status.
        report = [c for c in row["calls"] if c["step"] == "investigation-report"][0]
        self.assertEqual(set(finish_run), {"call", "run_key", "workflow_name", "stop", "report"})
        self.assertEqual((finish_run["call"], finish_run["run_key"], finish_run["workflow_name"]), ("finish_run", key, "oncall"))
        # A run that goes through has no stop: a file's flow makes a stop only for a step that did not go on (GW33 point 1). The run's
        # own outcome stays the word of the submit step.
        self.assertIsNone(finish_run["stop"])
        self.assertEqual(row["outcome"], "submitted")
        self.assertEqual((finish_run["report"]["output"], finish_run["report"]["continue"]), (report["answer"], True))
        self.assertEqual(row["ledger"][-1]["answer"]["run_status"], "succeeded")  # the word the ledger step picked from the two

    def test_the_keyed_logs_and_the_check_input_record_are_the_bodies_a_workflow_file_builds(self):
        """GW32 on #148: lite-to-gate gets the keyed `logs` of part 2a, one {row, log} for each log read (the row is the read's input,
        the log the runner's whole answer), and no collection_logs. check-input's finding is the check_finding of to-finding."""
        row = self.rows["submitted-report"]
        gate_body = body_of(row, "morning-check-lite-to-gate")
        reads = [c for c in row["calls"] if c["step"] == "morning-check-read-collection-log"]
        self.assertNotIn("collection_logs", gate_body)
        self.assertEqual([r["row"] for r in gate_body["logs"]], [c["body"] for c in reads])
        self.assertEqual([r["log"]["output"] for r in gate_body["logs"]], [c["answer"] for c in reads])
        to_finding = [c for c in row["calls"] if c["step"] == "investigation-request-to-finding"][0]["answer"]
        self.assertEqual(body_of(row, "morning-check-check-input")["finding"], to_finding["check_finding"])
        self.assertEqual(sorted(to_finding["check_finding"]), ["data", "investigate", "server"])
        # The submit is the file of the replay, and the local report is there too.
        sent = body_of(row, "oncall-submit")["submit"]
        self.assertEqual({k: row["submit_file"][k] for k in sent}, sent)
        self.assertEqual((row["submit_file"]["verdict"], row["report_json"]["report"]["verdict"]), ("real", "real"))
        self.assertEqual(row["report_json"]["report"], sent)
        self.assertIn(REQUEST_ID, row["report_md"])

    def test_an_invented_number_is_needs_person_and_none_of_the_agents_text_is_sent(self):
        row = self.rows["invented-number"]
        self.assertEqual((row["submit_file"]["verdict"], row["outcome"]), ("needs_person", "submitted"))
        # The fixed text may name the number that was not found, as a number. The agent's own sentences must not go out.
        self.assertNotIn("head blocker", json.dumps(row["submit_file"]))
        self.assertNotIn("head blocker", row["report_md"])
        self.assertIn("The summary that the agent wrote is not sent", row["submit_file"]["summary"])

    def test_a_collector_gap_is_needs_person_and_the_investigation_is_never_called(self):
        row = self.rows["collector-gap"]
        self.assertNotIn("investigation-step", names(row))
        gate = [c for c in row["calls"] if c["step"] == "collection-health-gate"][0]
        self.assertFalse(gate["continue"])
        self.assertEqual((row["submit_file"]["verdict"], row["outcome"], row["run_status"]), ("needs_person", "submitted", "succeeded"))

    def test_an_already_claimed_request_stops_cleanly_with_no_ledger_call_and_no_model_call(self):
        row = self.rows["already-claimed"]
        self.assertEqual((row["outcome"], row["run_status"]), ("claim_refused", None))
        self.assertEqual(names(row)[-1], "oncall-claim")
        self.assertFalse(set(names(row)) & {"investigation-step", "oncall-submit", "oncall-write-report"})
        self.assertEqual(row["ledger"], [])
        self.assertEqual((row["submit_file"], row["report_md"], row["report_json"]), (None, None, None))

    def test_a_tool_that_is_not_read_only_in_the_allow_list_stops_the_run_before_any_report(self):
        row = self.rows["correct-tool-allowed"]
        failed = [c for c in row["calls"] if c["step"] == "investigation-step"][0]
        self.assertFalse(failed["continue"])
        self.assertEqual(failed["answer"]["status"], "precondition")
        self.assertEqual((row["outcome"], row["run_status"]), ("investigation_failed", "failed"))
        self.assertFalse(set(names(row)) & {"investigation-report", "oncall-write-report", "oncall-submit"})
        self.assertEqual((row["submit_file"], row["report_md"]), (None, None))
        self.assertEqual(ledger_calls(row), ["start_run", "finish_run"])
        # GW33 point 4: the stop is the one of oncall-investigation-check, which holds its own word (the stop of a file's record).
        check = [c for c in row["calls"] if c["step"] == "oncall-investigation-check"]
        self.assertEqual([(c["body"], c["continue"], c["answer"]["outcome"]) for c in check],
                         [({"investigation": failed["answer"]}, False, "investigation_failed")])
        self.assertEqual(names(row)[-1], "oncall-investigation-check")
        self.assertEqual(row["ledger"][-1]["call"]["stop"],
                         {"step": "oncall-investigation-check", "status": "precondition", "outcome": "investigation_failed"})

    def test_an_investigation_that_gave_no_output_stops_the_run_with_the_check_sent_null(self):
        """GW33 points 3 and 4: the runner's answer for a step with no output has `output` null, so the path `investigation.output`
        gives null and the body keeps its key. The check stops the run with status error and its own outcome."""
        row = d.play(d.CASES[0], silent_investigation=True)
        asked = [c for c in row["calls"] if c["step"] == "investigation-step"]
        self.assertEqual([(c["answer"], c["continue"]) for c in asked], [(None, False)])
        self.assertEqual(names(row)[-1], "oncall-investigation-check")
        self.assertEqual(body_of(row, "oncall-investigation-check"), {"investigation": None})
        self.assertEqual(row["calls"][-1]["answer"]["status"], "error")
        self.assertEqual((row["outcome"], row["run_status"]), ("investigation_failed", "failed"))
        self.assertEqual(row["ledger"][-1]["call"]["stop"],
                         {"step": "oncall-investigation-check", "status": "error", "outcome": "investigation_failed"})

    def test_the_check_after_the_investigation_gets_the_output_of_the_step_whole(self):
        row = self.rows["submitted-report"]
        asked = [c for c in row["calls"] if c["step"] == "investigation-step"][0]
        checked = [c for c in row["calls"] if c["step"] == "oncall-investigation-check"]
        self.assertEqual([(c["body"], c["answer"]["status"], c["continue"]) for c in checked],
                         [({"investigation": asked["answer"]}, "ok", True)])
        self.assertNotIn("oncall-investigation-check", names(self.rows["collector-gap"]))  # the gate stopped it: the check never runs

    def test_a_number_of_an_earlier_report_in_the_brief_is_not_data(self):
        row = self.rows["earlier-report-number"]
        claim = [c for c in row["calls"] if c["step"] == "oncall-claim"][0]["answer"]["claim"]
        self.assertIn("88888", json.dumps(claim["brief"]["earlier_reports"]))
        self.assertEqual(row["submit_file"]["verdict"], "needs_person")
        # Its number is not data: the number check stops the write-up, so the fixed text goes out and not the agent's.
        number_check = [c for c in row["calls"] if c["step"] == "number-check"][0]["answer"]
        self.assertEqual({u["number"] for u in number_check["unsupported"]}, {"88888"})
        self.assertNotIn("head blocker", json.dumps(row["submit_file"]))

    def test_an_investigation_that_answers_unavailable_still_writes_and_submits_a_report(self):
        # The investigation step gives the word unavailable. The run is not stopped by that word: it writes a report from what is
        # known and submits it.
        row = d.play(UNAVAILABLE)
        asked = [c for c in row["calls"] if c["step"] == "investigation-step"]
        self.assertEqual([c["answer"]["status"] for c in asked], ["unavailable"])
        self.assertEqual(names(row)[-3:], ["investigation-report", "oncall-write-report", "oncall-submit"])
        self.assertIsNotNone(row["submit_file"])
        self.assertEqual(row["submit_file"]["verdict"], "needs_person")
        self.assertEqual(row["report_json"]["report"], row["submit_file"])
        self.assertIn(REQUEST_ID, row["report_md"])
        self.assertEqual(row["outcome"], "submitted")
        self.assertEqual(row["run_status"], d.oc.ledger_end("ok", "submitted"))
        self.assertEqual(row["ledger"][-1]["answer"]["run_status"], row["run_status"])

    def test_an_investigation_that_answers_not_collected_still_writes_and_submits_a_report(self):
        row = d.play(NOT_COLLECTED)
        asked = [c for c in row["calls"] if c["step"] == "investigation-step"]
        self.assertEqual(len(asked), 1)
        self.assertTrue(asked[0]["continue"])
        self.assertEqual(asked[0]["answer"]["status"], "not_collected")
        self.assertEqual(names(row)[-3:], ["investigation-report", "oncall-write-report", "oncall-submit"])
        self.assertEqual((row["outcome"], row["run_status"]), ("submitted", "succeeded"))
        self.assertEqual(row["report_json"]["report"], row["submit_file"])

    def test_a_second_run_with_no_open_request_is_a_clean_stop_with_no_ledger_call(self):
        row = self.rows["second-run-no-open-request"]
        self.assertEqual(names(row), ["lite:list_investigation_requests", "investigation-request-pick"])
        self.assertEqual((row["outcome"], row["run_status"]), ("no_request", None))
        self.assertEqual(row["ledger"], [])
        self.assertEqual(row["submit_file"]["verdict"], "real")  # the report of the run before it is still the only one


def takeover(plants=()):
    """A submit that fails, a run at once, and a run after the stale limit, on one ledger and one report folder. Each run has a
    fresh replay."""
    ledger = d.LedgerStub()
    with tempfile.TemporaryDirectory() as reports:
        first = d.play(d.CASES[0], plants, ledger, dead_submit=True, reports=reports)
        second = d.play(d.CASES[0], plants, ledger, reports=reports)
        ledger.advance(901)
        third = d.play(d.CASES[0], plants, ledger, reports=reports)
    decisions = [c["answer"]["decision"] for c in ledger.calls if c["call"]["call"] == "begin_step"]
    finished = [c["call"] for c in ledger.calls if c["call"]["call"] == "finish_step"]
    return [(r["outcome"], r["run_status"]) for r in (first, second, third)], decisions, finished, third


def finish_step_refused(test, plants=(), as_answer=False):
    """The checks of the case 'a ledger that refuses finish_step ends the run failed' (#193). The plants run them, and the case that
    owns them must fail. `as_answer` makes the refusal an answer ({status: error}) that no raised error carries."""
    ledger = d.LedgerStub()
    if as_answer:
        ledger.answering = {"finish_step": {"status": "error", "message": "50041 this attempt does not hold the claim"}}
    else:
        ledger.failing = {"finish_step"}
    row = d.play(d.CASES[0], plants, ledger, execution_id="run-9")
    test.assertEqual((row["outcome"], row["run_status"]), ("ledger_failed", "failed"))
    # finish_run goes with failed, which 50022 does not refuse, and the step key stays started, for a person to clear or for a later run to take over after the stale limit
    test.assertEqual(ledger_calls(row), ["start_run", "begin_step", "finish_step", "finish_run"])
    test.assertEqual(row["ledger"][-1]["answer"]["run_status"], d.oc.ledger_end("error", "ledger_failed"))
    test.assertEqual(ledger.runs["step-runner:run-9"], "failed")  # the run row is ended, not left running
    test.assertIn("finish_step", row["message"])
    test.assertIn(f"submit:{REQUEST_ID}", row["message"])
    test.assertIsNotNone(row["submit_file"])
    test.assertEqual(ledger.steps[f"submit:{REQUEST_ID}"]["status"], "started")


def key_freed_after(test, declined, outcome, plants=()):
    """The checks of the cases 'a submit that is not served, or has input that is not valid, frees the key' (#193): the report surely
    did not go, so the run ends failed with finish_step failed, and the next run on the same ledger begins the step at once."""
    ledger = d.LedgerStub()
    first = d.play(d.CASES[0], plants, ledger, declined_submit=declined)
    test.assertEqual((first["outcome"], first["run_status"]), (outcome, "failed"))
    test.assertEqual(ledger_calls(first), ["start_run", "begin_step", "finish_step", "finish_run"])
    test.assertEqual([c["call"]["step_status"] for c in ledger.calls if c["call"]["call"] == "finish_step"], ["failed"])
    test.assertIsNone(first["submit_file"])
    second = d.play(d.CASES[0], plants, ledger)
    test.assertEqual((second["outcome"], second["run_status"]), ("submitted", "succeeded"))
    test.assertEqual([c["answer"]["decision"] for c in ledger.calls if c["call"]["call"] == "begin_step"], ["go", "go"])


class TheGateStandIn(unittest.TestCase):
    def test_the_stand_in_that_stops_the_gate_exits_as_the_real_step_does_on_a_stop(self):
        # #123, C86.1: every step exits 1 when continue is false. The stand-in of the case to-gate-stops must too, so a runner that reads
        # the exit code (step_runner.top_level) sees the stop it would see from the real morning-check-lite-to-gate.
        exits = {}
        for name, script in (("real", "engines/morning-check/lite_to_gate.py"), ("stand-in", "engines/oncall/tests/gate_stops.py")):
            done = subprocess.run([sys.executable, "-B", script], input="{}", capture_output=True, text=True, cwd=d.ROOT, timeout=60)
            out = json.loads(done.stdout)
            self.assertIs(out["continue"], False, (name, out))
            exits[name] = done.returncode
        self.assertEqual(exits, {"real": 1, "stand-in": 1})


class TheLedger(unittest.TestCase):
    def test_already_succeeded_from_start_run_is_a_clean_end_after_the_claim_with_no_window_and_no_finish_run(self):
        ledger = d.LedgerStub()
        ledger.runs["step-runner:run-7"] = "succeeded"
        row = d.play(d.CASES[0], ledger=ledger, execution_id="run-7")
        self.assertEqual((row["outcome"], row["run_status"]), ("already_succeeded", None))
        self.assertEqual(names(row), ["lite:list_investigation_requests", "investigation-request-pick", "oncall-claim"])
        self.assertEqual([c["answer"]["decision"] for c in ledger.calls], ["already_succeeded"])
    def test_a_failed_submit_ends_the_run_failed_and_leaves_the_key_begun_until_a_later_run_takes_it_over(self):
        ends, decisions, finished, third = takeover()
        self.assertEqual(ends, [("submit_failed", "failed"), ("submit_in_progress", "incomplete"), ("submitted", "succeeded")])
        self.assertEqual(decisions, ["go", "in_progress", "go"])
        self.assertEqual([(c["attempt"], c["step_status"]) for c in finished], [(2, "finished")])
        self.assertEqual([c["answer"]["status"] for c in third["calls"] if c["step"] == "oncall-submit"], ["ok"])
        self.assertEqual([c["answer"]["lite_status"] for c in third["calls"] if c["step"] == "oncall-submit"], ["reported"])

    def test_a_takeover_ends_with_local_files_that_hold_the_report_that_lite_holds(self):
        ledger = d.LedgerStub()
        with tempfile.TemporaryDirectory() as reports:
            first = d.play(d.CASES[0], ledger=ledger, dead_submit=True, reports=reports)  # writes its report, Lite never gets it
            ledger.advance(901)
            second = d.play(d.CASES[1], ledger=ledger, reports=reports)  # another report, and Lite gets that one
        sent = {r: [c for c in row["calls"] if c["step"] == "oncall-write-report"][0]["body"]["report"]["summary"]
                for r, row in (("first", first), ("second", second))}
        self.assertNotEqual(sent["first"], sent["second"])
        self.assertEqual((first["outcome"], first["report_md"]), ("submit_failed", None))  # the final files are not made before the submit
        self.assertEqual(second["outcome"], "submitted")
        self.assertEqual(second["report_json"]["report"]["summary"], sent["second"])
        self.assertIn(sent["second"].splitlines()[0][:30], second["report_md"])
        self.assertEqual(second["report_json"]["report"], second["submit_file"])

    def test_a_refused_submit_frees_the_key_so_the_next_run_goes_at_once(self):
        ledger = d.LedgerStub()
        first = d.play(d.CASES[0], ledger=ledger, refused_submit=True)
        self.assertEqual((first["outcome"], first["run_status"]), ("submit_refused", "failed"))
        self.assertEqual([c["call"]["step_status"] for c in ledger.calls if c["call"]["call"] == "finish_step"], ["failed"])
        second = d.play(d.CASES[0], ledger=ledger)
        self.assertEqual((second["outcome"], second["run_status"]), ("submitted", "succeeded"))

    def test_a_step_that_the_ledger_holds_as_finished_is_not_submitted_again(self):
        ledger = d.LedgerStub()
        d.play(d.CASES[0], ledger=ledger)
        second = d.play(d.CASES[0], ledger=ledger)
        self.assertEqual((second["outcome"], second["run_status"]), ("already_submitted", "succeeded"))
        self.assertNotIn("oncall-submit", names(second))
        self.assertIsNone(second["submit_file"])

    def test_a_ledger_that_cannot_start_the_run_stops_the_flow_after_the_claim(self):
        ledger = d.LedgerStub()
        ledger.failing = {"start_run"}
        row = d.play(d.CASES[0], ledger=ledger)
        self.assertEqual((row["outcome"], row["run_status"]), ("ledger_failed", None))
        self.assertEqual(names(row)[-1], "oncall-claim")
        self.assertEqual(ledger_calls(row), ["start_run"])

    def test_a_submit_that_dies_after_lite_answered_leaves_the_key_begun_and_the_row_open(self):
        # The step calls Lite, which holds the report, and the process ends before it prints. Whether the report went is not known, so
        # no finish_step is sent (run-ledger README): a failed one would free the key and say that the report did not go.
        ledger = d.LedgerStub()
        first = d.play(d.CASES[0], ledger=ledger, dying_submit=True)
        asked = [c for c in first["calls"] if c["step"] == "oncall-submit"]
        self.assertEqual([(c["answer"], c["continue"]) for c in asked], [(None, False)])
        self.assertIsNotNone(first["submit_file"])  # Lite holds the report
        self.assertEqual((first["outcome"], first["run_status"]), (None, "failed"))  # GW33 point 3: the runner-made stop, outcome null
        self.assertEqual(ledger_calls(first), ["start_run", "begin_step", "finish_run"])
        self.assertEqual(ledger.steps[f"submit:{REQUEST_ID}"]["status"], "started")
        # The next run goes by the README of run-ledger: in progress at once, a takeover after the stale limit.
        second = d.play(d.CASES[0], ledger=ledger)
        self.assertEqual((second["outcome"], second["run_status"]), ("submit_in_progress", "incomplete"))
        ledger.advance(901)
        third = d.play(d.CASES[0], ledger=ledger)
        self.assertEqual([c["answer"]["decision"] for c in ledger.calls if c["call"]["call"] == "begin_step"], ["go", "in_progress", "go"])
        self.assertEqual((third["outcome"], third["run_status"]), ("submitted", "succeeded"))

    def test_a_ledger_that_refuses_finish_step_after_the_submit_ends_the_run_failed_and_leaves_the_key_started(self):
        finish_step_refused(self)

    def test_a_submit_that_is_not_served_frees_the_key_so_the_next_run_goes_at_once(self):
        key_freed_after(self, "not_served", "submit_not_served")

    def test_a_submit_with_input_that_is_not_valid_frees_the_key_so_the_next_run_goes_at_once(self):
        key_freed_after(self, "bad_input", "bad_input")

    def test_a_second_run_on_the_same_lite_after_a_submit_that_died_finds_no_open_request(self):
        # Lite took the report before the step died, so its request is reported: the next poll finds nothing open and the run stops
        # at no_request with no ledger call. The key stays begun, for a person to clear or for a later run to take over after the stale limit, and a run reaches it again only when the request is
        # open again (the takeover cases above use a fresh replay for each run to stand for that).
        ledger = d.LedgerStub()
        died = []

        def first_run_dies(env, ledger):
            steps, real = env["steps"], env["steps"]["oncall-submit"]
            steps["oncall-submit"] = {**real, "command": ["python", "engines/oncall/tests/submit_dies.py"]}
            try:
                died.append((d.run_flow(env, ledger, "run-1"), env["submit_file"].exists()))
            finally:
                steps["oncall-submit"] = real
        second = d.play(d.CASES[0], ledger=ledger, after=first_run_dies)
        (first, held), = died
        self.assertEqual((first["outcome"], first["run_status"], held), (None, "failed", True))
        self.assertEqual(names(second), ["lite:list_investigation_requests", "investigation-request-pick"])
        self.assertEqual((second["outcome"], second["run_status"], second["ledger"]), ("no_request", None, []))
        self.assertIsNotNone(second["submit_file"])  # the report that Lite took is still the only one
        self.assertEqual(ledger.steps[f"submit:{REQUEST_ID}"]["status"], "started")
        self.assertEqual(ledger.runs["step-runner:run-1"], "failed")

    def test_a_ledger_that_refuses_finish_step_after_a_refused_submit_ends_the_run_failed_too(self):
        ledger = d.LedgerStub()
        ledger.failing = {"finish_step"}
        row = d.play(d.CASES[0], ledger=ledger, refused_submit=True)
        self.assertEqual((row["outcome"], row["run_status"]), ("ledger_failed", "failed"))
        self.assertEqual(ledger_calls(row), ["start_run", "begin_step", "finish_step", "finish_run"])
        self.assertEqual(ledger.steps[f"submit:{REQUEST_ID}"]["status"], "started")

    def test_a_ledger_that_cannot_begin_the_step_ends_the_run_failed_with_no_submit(self):
        ledger = d.LedgerStub()
        ledger.failing = {"begin_step"}
        row = d.play(d.CASES[0], ledger=ledger)
        self.assertEqual((row["outcome"], row["run_status"]), ("ledger_failed", d.oc.ledger_end("error", "ledger_failed")))
        self.assertEqual(row["run_status"], "failed")
        self.assertNotIn("oncall-submit", names(row))
        self.assertEqual(ledger_calls(row), ["start_run", "begin_step", "finish_run"])
        self.assertEqual(row["ledger"][-1]["answer"]["run_status"], "failed")


LOG_TEXT = {
    "line": "the log read gave no answer: the log tool refused the read (test)",
    "none": "the log read gave no answer: the step stopped and gave no line that says why",
}


def failed_read_texts(mode, plants=()):
    """The collection_logs of the entry that goes to the gate when every log read of the window stops with no collection_log, and
    the collectors that were read."""
    row = d.play(d.CASES[0], plants=plants, read_gives=mode)
    reads = [c["body"]["collector"] for c in row["calls"] if c["step"] == "morning-check-read-collection-log"]
    # The step reads the records as the gate does: the text of a failed read is written from the whole answer of each record.
    body = body_of(row, "morning-check-lite-to-gate")
    logs = d.step_records.collection_logs_of(body["logs"], body["server"])
    return reads, {collector: logs.get(collector) for collector in reads}


class TheFailedLogRead(unittest.TestCase):
    """#210: one text for one answer (#192), the same as the morning check writes it."""

    def test_a_failed_read_with_a_stop_line_writes_the_stop_line(self):
        reads, texts = failed_read_texts("line")
        self.assertTrue(reads)
        self.assertEqual(texts, {c: {"status": "error", "message": LOG_TEXT["line"]} for c in reads})

    def test_a_failed_read_with_no_stop_line_writes_the_no_line_text(self):
        reads, texts = failed_read_texts("none")
        self.assertTrue(reads)
        self.assertEqual(texts, {c: {"status": "error", "message": LOG_TEXT["none"]} for c in reads})

    def test_a_driver_that_writes_the_bare_sentence_is_caught_for_both_answers(self):
        # The plant sends the output of each read and not the whole answer: the stop line is in the answer, so only the answer with
        # a line differs ("none" has no line to lose).
        for mode in ("line",):
            with self.subTest(mode):
                reads, texts = failed_read_texts(mode, {"bare_log_text"})
                self.assertNotEqual(texts, {c: {"status": "error", "message": LOG_TEXT[mode]} for c in reads})


PLANTS = [("submit_before_write", "submitted-report"), ("no_effect_key", "submitted-report"), ("stale_300", "submitted-report"),
          ("bare_run_key", "submitted-report"), ("success_end_always", "correct-tool-allowed"), ("gate_ignored", "collector-gap"),
          # GW32: finish_run in the old form (run_status in place of stop and report), and the check-input record with no `investigate`
          ("finish_run_run_status", "submitted-report"), ("check_finding_without_investigate", "submitted-report"),
          # GW33 point 4: the driver stops at investigation-step itself and never calls oncall-investigation-check
          ("investigation_check_skipped", "correct-tool-allowed")]


class Plants(unittest.TestCase):
    """Each rule has a defective copy in the driver (a plant). The row that it changes must differ from the committed fixture, and the
    two rules that no row of the fixture shows are caught by the cases of TheLedger."""

    @classmethod
    def setUpClass(cls):
        cls.committed = json.loads(d.PARITY.read_text(encoding="utf-8"))["cases"]
        cls.cases = {c.name: c for c in d.CASES}

    def test_each_plant_changes_its_row_of_the_fixture(self):
        for plant, name in PLANTS:
            with self.subTest(plant=plant, case=name):
                row = d.play(self.cases[name], plants={plant})
                self.assertNotEqual(row, self.committed[name])

    def test_a_failed_submit_that_frees_the_key_is_caught_by_the_takeover_case(self):
        _, decisions, _, _ = takeover({"failed_submit_finishes_step"})
        self.assertNotEqual(decisions, ["go", "in_progress", "go"])

    def test_a_refused_submit_that_leaves_the_key_begun_is_caught(self):
        ledger = d.LedgerStub()
        d.play(d.CASES[0], {"no_finish_step_after_refusal"}, ledger, refused_submit=True)
        second = d.play(d.CASES[0], {"no_finish_step_after_refusal"}, ledger)
        self.assertEqual(second["outcome"], "submit_in_progress")

    def test_a_finished_step_that_is_submitted_again_is_caught(self):
        ledger = d.LedgerStub()
        d.play(d.CASES[0], ledger=ledger)
        second = d.play(d.CASES[0], {"already_done_submits"}, ledger)
        self.assertIn("oncall-submit", names(second))

    def test_a_run_that_skips_the_report_for_an_unavailable_investigation_is_caught(self):
        row = d.play(UNAVAILABLE, {"unavailable_skips_report"})
        self.assertNotIn("oncall-submit", names(row))
        self.assertIsNone(row["submit_file"])

    def test_a_run_that_goes_on_after_start_run_failed_is_caught(self):
        ledger = d.LedgerStub()
        ledger.failing = {"start_run"}
        row = d.play(d.CASES[0], {"failed_start_run_goes_on"}, ledger)
        self.assertIn("oncall-window", names(row))

    def test_already_succeeded_that_ends_as_a_failure_is_caught(self):
        ledger = d.LedgerStub()
        ledger.runs["step-runner:run-7"] = "succeeded"
        row = d.play(d.CASES[0], plants={"already_succeeded_fails"}, ledger=ledger, execution_id="run-7")
        self.assertNotEqual(row["run_status"], None)

    def test_a_submit_with_no_output_that_frees_the_key_is_caught(self):
        ledger = d.LedgerStub()
        first = d.play(d.CASES[0], {"old_submit_mapping"}, ledger, dying_submit=True)
        self.assertIn("finish_step", ledger_calls(first))
        second = d.play(d.CASES[0], {"old_submit_mapping"}, ledger)
        self.assertNotEqual(second["outcome"], "submit_in_progress")

    def test_a_finish_step_that_is_not_read_is_caught(self):
        ledger = d.LedgerStub()
        ledger.failing = {"finish_step"}
        row = d.play(d.CASES[0], {"finish_step_failure_ignored"}, ledger)
        self.assertIn("finish_run", ledger_calls(row))
        self.assertIsNone(row["run_status"])  # the stub refuses it with 50022, as the ledger does, and the row stays started

    def test_a_finish_run_that_the_ledger_answers_with_an_error_is_ledger_failed_and_records_no_run_status(self):
        # The refusal is an answer ({status: error}), not a raised error: the run row is not known to have ended (#191).
        def checks(plants=()):
            ledger = d.LedgerStub()
            ledger.answering = {"finish_run": {"status": "error", "message": "50022 the run has a started step"}}
            row = d.play(d.CASES[0], plants, ledger)
            self.assertEqual(ledger_calls(row)[-1], "finish_run")
            self.assertIsNone(row["run_status"])
            self.assertEqual(row["outcome"], "ledger_failed")
            self.assertIn("finish_run", row["message"])
        checks()
        with self.assertRaises(AssertionError):
            checks({"finish_run_refusal_ignored"})

    def test_a_finish_step_that_the_ledger_answers_with_an_error_is_ledger_failed_and_the_run_ends_failed(self):
        # The refusal is an answer ({status: error}), not a raised error, and the flow reads it as it reads finish_run (#191, #193).
        finish_step_refused(self, as_answer=True)
        with self.assertRaises(AssertionError):
            finish_step_refused(self, {"finish_step_answer_read_as_not_none"}, as_answer=True)

    def test_a_finish_step_refusal_that_sends_no_finish_run_is_caught_by_the_ledger_failed_case(self):
        with self.assertRaises(AssertionError):
            finish_step_refused(self, {"finish_step_failure_sends_no_finish_run"})

    def test_a_key_that_is_freed_after_a_refused_submit_only_is_caught_by_the_two_cases_of_the_other_ends(self):
        for declined, outcome in (("not_served", "submit_not_served"), ("bad_input", "bad_input")):
            with self.subTest(outcome=outcome):
                with self.assertRaises(AssertionError):
                    key_freed_after(self, declined, outcome, {"freed_after_refused_only"})

    def test_a_failed_begin_step_that_ends_incomplete_is_caught(self):
        ledger = d.LedgerStub()
        ledger.failing = {"begin_step"}
        row = d.play(d.CASES[0], {"failed_begin_step_incomplete"}, ledger)
        self.assertNotEqual(row["run_status"], d.oc.ledger_end("error", "ledger_failed"))

    def test_a_run_that_skips_the_report_for_a_not_collected_investigation_is_caught(self):
        row = d.play(NOT_COLLECTED, {"not_collected_skips_report"})
        self.assertNotIn("oncall-submit", names(row))


if __name__ == "__main__":
    unittest.main()
