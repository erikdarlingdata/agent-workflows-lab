"""Test of cr_ledger.py: what each answer of the run ledger means for the change review flow (#147 sections 2 and 6, #191).

    python -B engines/change-review/tests/test_cr_ledger.py

No ledger is called: the file holds decisions, and the ends are checked against ledger_step.pick_run_status, the one table.
"""
import unittest
from unittest import mock

import crcase as cc

import cr_ledger  # noqa: E402
import ledger_step  # noqa: E402

LEDGER_FAILED = ("error", False, "ledger_failed")
REPORT_OK = {"exit_code": 0, "output": {"status": "ok", "continue": True}}
REPORT_FAILED = {"exit_code": 1, "output": {"status": "error", "continue": False}}


def stop(status, outcome):
    return {"step": "x", "status": status, "outcome": outcome}


class TheCalls(unittest.TestCase):
    def test_the_effect_key_is_the_change_key_under_the_workflow_and_the_begin_body_takes_over_a_stale_claim_after_1800_seconds(self):
        self.assertEqual(cr_ledger.effect_key(cc.KEY), f"change-review:{cc.KEY}")
        body = cr_ledger.begin_step_body("langgraph:e1", cc.KEY, cc.CONFIG)
        self.assertEqual((body["call"], body["step_name"], body["effect_key"], body["stale_after_seconds"], body["take_over_stale"]),
                         ("begin_step", "change-review-note", f"change-review:{cc.KEY}", 1800, 1))
        for bad in ("x", "AB" * 32, None, 5, *cc.HOSTILE_KEYS):
            with self.subTest(key=bad):
                with self.assertRaises(ValueError):
                    cr_ledger.effect_key(bad)

    def test_start_run_goes_on_for_three_decisions_and_ends_without_finish_run_for_already_succeeded(self):
        for decision in ("started", "restarted", "resumed"):
            self.assertEqual(cr_ledger.start_decision({"status": "ok", "decision": decision}), ("ok", True, None))
        self.assertEqual(cr_ledger.start_decision({"status": "ok", "continue": False, "decision": "already_succeeded"}),
                         ("ok", False, "already_succeeded"))

    def test_a_start_run_answer_that_is_not_read_is_ledger_failed(self):
        for answer in (None, "ok", [], {}, {"status": "error", "decision": "started"}, {"status": "ok"}, {"status": "ok", "decision": "go"},
                       {"status": "ok", "decision": ["started"]}):
            with self.subTest(answer=answer):
                self.assertEqual(cr_ledger.start_decision(answer), LEDGER_FAILED)

    def test_begin_step_go_goes_on_already_done_is_already_reviewed_and_in_progress_is_held(self):
        self.assertEqual(cr_ledger.begin_decision({"status": "ok", "decision": "go"}), ("ok", True, None))
        self.assertEqual(cr_ledger.begin_decision({"status": "ok", "decision": "already_done"}), ("ok", False, "already_reviewed"))
        self.assertEqual(cr_ledger.begin_decision({"status": "ok", "decision": "in_progress"}), ("ok", False, "held"))

    def test_a_begin_step_answer_that_is_not_go_done_or_in_progress_is_ledger_failed(self):
        for answer in (None, {}, {"status": "ok", "decision": "stale"}, {"status": "ok", "decision": "started"},
                       {"status": "error", "decision": "go"}, {"status": "ok", "decision": None}, "go"):
            with self.subTest(answer=answer):
                self.assertEqual(cr_ledger.begin_decision(answer), LEDGER_FAILED)

    def test_finish_step_is_finished_after_a_note_that_is_there_and_failed_only_for_an_outcome_known_to_have_written_nothing(self):
        def answer(status, cont, outcome):
            return {"status": status, "continue": cont, "outcome": outcome}
        self.assertEqual(cr_ledger.finish_step_word(answer("ok", True, "noted")), "finished")
        self.assertEqual(cr_ledger.finish_step_word(answer("ok", True, "already_noted")), "finished")
        self.assertEqual(cr_ledger.finish_step_word(answer("error", False, "write_failed")), "failed")
        self.assertEqual(cr_ledger.finish_step_word(answer("precondition", False, "bad_input")), "failed")

    def test_a_note_write_that_left_a_final_file_sends_no_finish_step_so_the_claim_stays_started(self):
        # CR6a: the .md this call placed could not be removed, so the key is not freed: a rerun would find one file and a person must act.
        self.assertIsNone(cr_ledger.finish_step_word({"status": "error", "continue": False, "outcome": "write_left_file"}))

    def test_a_step_that_died_or_gave_no_outcome_sends_no_finish_step(self):
        for answer in (None, "", [], {}, {"status": "error", "continue": False}, {"status": "error", "continue": False, "outcome": None},
                       {"status": "unavailable", "continue": False, "outcome": "write_failed"},
                       {"status": "ok", "continue": True, "outcome": "something_else"}, {"status": "ok", "continue": False, "outcome": "noted"},
                       {"status": "ok", "continue": True, "outcome": None}):
            with self.subTest(answer=answer):
                self.assertIsNone(cr_ledger.finish_step_word(answer))

    def test_a_finish_step_that_was_not_answered_ok_ends_the_flow_ledger_failed_with_finish_run_failed(self):
        self.assertIsNone(cr_ledger.after_finish_step({"status": "ok"}))
        for answer in (None, {}, {"status": "error"}, "ok", {"status": "unavailable"}):
            with self.subTest(answer=answer):
                self.assertEqual(cr_ledger.after_finish_step(answer), (LEDGER_FAILED, "failed"))

    def test_a_finish_run_that_was_not_answered_ok_is_ledger_failed(self):
        self.assertIsNone(cr_ledger.after_finish_run({"status": "ok", "changed": 1}))
        for answer in (None, {}, {"status": "error", "message": "50022"}, "ok", {"status": "unavailable"}, [{"status": "ok"}]):
            with self.subTest(answer=answer):
                self.assertEqual(cr_ledger.after_finish_run(answer), LEDGER_FAILED)

    def test_finish_run_failed_is_the_end_the_ledger_step_picks_for_a_ledger_failed_stop(self):
        self.assertEqual(cr_ledger.run_end(stop("error", "ledger_failed"), None, None), "failed")
        self.assertEqual(cr_ledger.run_end(stop("error", "ledger_failed"), None, ["noted"]), "failed")


class TheEnds(unittest.TestCase):
    def test_every_set_noted_already_reviewed_too_recent_or_without_change_ends_the_run_succeeded(self):
        words = ["noted", "already_noted", "already_reviewed", "too_recent", "no_change"]
        self.assertEqual(cr_ledger.run_end(None, REPORT_OK, words), "succeeded")
        self.assertEqual(cr_ledger.finish_run_input(None, REPORT_OK, words)["outcomes"], words)

    def test_each_clean_word_alone_ends_the_run_succeeded(self):
        for word in ("noted", "already_noted", "already_reviewed", "too_recent", "no_change"):
            with self.subTest(word=word):
                self.assertEqual(cr_ledger.run_end(None, REPORT_OK, [word]), "succeeded")

    def test_a_held_set_ends_the_run_failed_and_incomplete_is_never_the_word(self):
        # CR6a: the ledger refuses incomplete (50022) while the run's own claim is started, which a retry with the same run key meets
        # as in_progress, so a held set ends the run failed, and no list of outcomes gives incomplete.
        for words in (["held"], ["noted", "held"], ["held", "already_reviewed", "too_recent"], ["held", "held"],
                      ["held", "write_failed"], ["ledger_failed", "held"], ["held", "whatever"]):
            with self.subTest(words=words):
                self.assertEqual(cr_ledger.run_end(None, REPORT_OK, words), "failed")

    def test_a_failure_an_empty_list_or_an_unknown_word_ends_the_run_failed(self):
        for words in ([], ["noted", "changes_not_watched"], ["noted", "ledger_failed"], ["whatever"], ["noted", "write_failed"],
                      ["noted", "bad_input"], ["step_failed"]):
            with self.subTest(words=words):
                self.assertEqual(cr_ledger.run_end(None, REPORT_OK, words), "failed")

    def test_a_run_report_that_did_not_go_on_ends_the_run_failed_whatever_the_sets_said(self):
        self.assertEqual(cr_ledger.run_end(None, REPORT_FAILED, ["noted"]), "failed")

    def test_a_clean_stop_with_no_set_ends_the_run_succeeded_and_a_stop_with_a_failure_ends_it_failed(self):
        self.assertEqual(cr_ledger.run_end(stop("empty", "no_server"), None, None), "succeeded")
        self.assertEqual(cr_ledger.run_end(stop("ok", "no_change"), None, None), "succeeded")
        for status in ("error", "unavailable", "precondition", "not_collected"):
            with self.subTest(status=status):
                self.assertEqual(cr_ledger.run_end(stop(status, "changes_not_watched"), None, None), "failed")

    def test_the_end_is_the_one_of_the_ledger_step_for_the_same_input(self):
        for stop_in, report, outcomes in ((None, REPORT_OK, ["noted"]), (None, REPORT_OK, ["held"]), (None, REPORT_OK, ["already_reviewed", "no_change"]), (stop("ok", "no_change"), None, None),
                                          (stop("error", "x"), None, None), (None, None, None)):
            with self.subTest(outcomes=outcomes):
                doc = cr_ledger.finish_run_input(stop_in, report, outcomes)
                self.assertEqual(cr_ledger.run_end(stop_in, report, outcomes), ledger_step.pick_run_status(doc, "change-review")[0])

    def test_the_ledger_step_has_the_words_of_147_section_2_and_this_flow_translates_none(self):
        self.assertEqual(set(ledger_step.CLEAN_OUTCOMES["change-review"]),
                         {"noted", "already_noted", "already_reviewed", "too_recent", "no_change"})
        self.assertEqual(ledger_step.INCOMPLETE_OUTCOMES["change-review"], ())  # held is no incomplete word: CR6a
        every_word = ["noted", "already_noted", "already_reviewed", "too_recent", "no_change", "held", "changes_not_watched", "x"]
        self.assertEqual(cr_ledger.finish_run_input(None, None, every_word)["outcomes"], every_word)
        self.assertIsNone(cr_ledger.finish_run_input(None, None, None)["outcomes"])


class Plants(unittest.TestCase):
    def test_each_plant_fails_its_case(self):
        real_begin, real_start, real_finish = cr_ledger.begin_decision, cr_ledger.start_decision, cr_ledger.finish_step_word

        def begin_goes_on_when_held(answer):
            out = real_begin(answer)
            return ("ok", True, None) if out[2] in ("held", "already_reviewed") else out

        def start_goes_on_when_already_succeeded(answer):
            out = real_start(answer)
            return ("ok", True, None) if out[2] == "already_succeeded" else out

        def finish_failed_for_no_output(answer):
            return real_finish(answer) or "failed"

        def finish_failed_for_a_stop_with_a_timeout_status(answer):
            word = real_finish(answer)
            return word or ("failed" if isinstance(answer, dict) and answer.get("status") == "unavailable" else None)

        def translated(stop, report, outcomes, words):
            return {"stop": stop, "report": report, "outcomes": None if outcomes is None else [words.get(o, o) for o in outcomes]}

        def finish_failed_for_a_left_file(answer):
            word = real_finish(answer)
            return word or ("failed" if isinstance(answer, dict) and answer.get("outcome") == "write_left_file" else None)

        plants = [
            ("a left final file frees the key", finish_failed_for_a_left_file,
             "test_a_note_write_that_left_a_final_file_sends_no_finish_step_so_the_claim_stays_started", "finish_step_word"),
            ("a held set goes on to the note", begin_goes_on_when_held,
             "test_begin_step_go_goes_on_already_done_is_already_reviewed_and_in_progress_is_held", "begin_decision"),
            ("an ended run is started again", start_goes_on_when_already_succeeded,
             "test_start_run_goes_on_for_three_decisions_and_ends_without_finish_run_for_already_succeeded", "start_decision"),
            ("a step with no output sends finish_step failed", finish_failed_for_no_output,
             "test_a_step_that_died_or_gave_no_outcome_sends_no_finish_step", "finish_step_word"),
            ("a timeout frees the key", finish_failed_for_a_stop_with_a_timeout_status,
             "test_a_step_that_died_or_gave_no_outcome_sends_no_finish_step", "finish_step_word"),
            ("a failed finish_step is not read", lambda answer: None,
             "test_a_finish_step_that_was_not_answered_ok_ends_the_flow_ledger_failed_with_finish_run_failed", "after_finish_step"),
            ("a failed finish_step sends no finish_run", lambda answer: None if cr_ledger.read_answer(answer) else (LEDGER_FAILED, None),
             "test_a_finish_step_that_was_not_answered_ok_ends_the_flow_ledger_failed_with_finish_run_failed", "after_finish_step"),
            ("a failed finish_step ends the run incomplete", lambda answer: None if cr_ledger.read_answer(answer) else (LEDGER_FAILED, "incomplete"),
             "test_a_finish_step_that_was_not_answered_ok_ends_the_flow_ledger_failed_with_finish_run_failed", "after_finish_step"),
            ("a begin_step that is not read goes on", lambda answer: ("ok", True, None),
             "test_a_begin_step_answer_that_is_not_go_done_or_in_progress_is_ledger_failed", "begin_decision"),
            ("already_reviewed is sent as already_noted", lambda stop, report, outcomes: translated(stop, report, outcomes, {"already_reviewed": "already_noted"}),
             "test_the_ledger_step_has_the_words_of_147_section_2_and_this_flow_translates_none", "finish_run_input"),
            ("no_change is sent as too_recent", lambda stop, report, outcomes: translated(stop, report, outcomes, {"no_change": "too_recent"}),
             "test_every_set_noted_already_reviewed_too_recent_or_without_change_ends_the_run_succeeded", "finish_run_input"),
            ("a held set is sent as noted", lambda stop, report, outcomes: translated(stop, report, outcomes, {"held": "noted"}),
             "test_a_held_set_ends_the_run_failed_and_incomplete_is_never_the_word", "finish_run_input"),
            ("a failed finish_run is not read", lambda answer: None if answer is not None else LEDGER_FAILED,
             "test_a_finish_run_that_was_not_answered_ok_is_ledger_failed", "after_finish_run"),
            ("the effect key reads a prefix of the change key", mock.patch.object(cr_ledger.cr, "CHANGE_KEY", cc.PrefixOnly(cr_ledger.cr.CHANGE_KEY)),
             "test_the_effect_key_is_the_change_key_under_the_workflow_and_the_begin_body_takes_over_a_stale_claim_after_1800_seconds", None),
            ("the effect key has no workflow", lambda change_key: change_key,
             "test_the_effect_key_is_the_change_key_under_the_workflow_and_the_begin_body_takes_over_a_stale_claim_after_1800_seconds", "effect_key"),
        ]
        for description, replacement, method, target in plants:
            with self.subTest(plant=description):
                patch = replacement if target is None else mock.patch.object(cr_ledger, target, replacement)  # None: it is a patch already
                self.assertTrue(cc.caught(TheCalls if target != "finish_run_input" else TheEnds, method, patch),
                                f"the planted defect '{description}' passed its case")


if __name__ == "__main__":
    unittest.main()
