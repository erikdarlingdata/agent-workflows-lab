"""Test of cr_write_run_report.py: the run report of one change review run (#147 section 1 and 2, step 16, R10, #191).

    python -B engines/change-review/tests/test_cr_write_run_report.py
"""
import json
import os
import re
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path, PurePath
from unittest import mock

import crcase as cc

import cr_write_run_report  # noqa: E402
import planted_step  # noqa: E402

DOC = {"run_key": "langgraph:e42", "as_of": cc.AS_OF, "outcome": None,
       "servers": [{"server": "lab-f", "outcome": "noted"}, {"server": "lab-h", "outcome": "too_recent"}],
       "sets": [{"server": "lab-f", "change_key": cc.KEY, "state": "ready", "outcome": "noted"}],
       "skipped": [{"server": "lab-f", "source": "server_config", "change_time": "2026-03-10T03:00:00Z", "reason": "value_in_use did not change"}]}


class TheRunReport(unittest.TestCase):
    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self._tmp.cleanup)
        self.dir = Path(self._tmp.name)

    def write(self, doc=None):
        return cr_write_run_report.run(DOC if doc is None else doc, cc.CONFIG, report_dir=self.dir)

    def test_both_files_are_written_with_the_servers_the_sets_and_the_skipped_rows(self):
        out = self.write()
        self.assertEqual((out["status"], out["continue"], out["outcome"]), ("ok", True, None))
        self.assertEqual(out["written"], ["langgraph%3Ae42.md", "langgraph%3Ae42.json"])
        doc = json.loads((self.dir / "langgraph%3Ae42.json").read_text(encoding="utf-8"))
        self.assertEqual(doc["skipped"], DOC["skipped"])
        self.assertEqual(doc["sets"], DOC["sets"])
        text = (self.dir / "langgraph%3Ae42.md").read_text(encoding="utf-8")
        for line in ("- `lab-h`: `too_recent`", f"- `lab-f` `{cc.KEY}` (`ready`): `noted`",
                     "- `lab-f` `server_config` `2026-03-10T03:00:00Z`: `value_in_use did not change`"):
            self.assertIn(line, text)
        self.assertEqual(sorted(p.name for p in self.dir.iterdir()), ["langgraph%3Ae42.json", "langgraph%3Ae42.md"])

    def test_a_run_that_stopped_before_any_set_says_so(self):
        out = self.write({**DOC, "outcome": "no_server", "servers": [], "sets": [], "skipped": []})
        self.assertEqual(out["status"], "ok")
        self.assertIn("Stopped before any set: `no_server`", (self.dir / "langgraph%3Ae42.md").read_text(encoding="utf-8"))

    def test_a_second_write_of_the_same_run_replaces_the_report(self):
        self.write()
        self.write({**DOC, "servers": [{"server": "lab-f", "outcome": "held"}]})
        doc = json.loads((self.dir / "langgraph%3Ae42.json").read_text(encoding="utf-8"))
        self.assertEqual(doc["servers"], [{"server": "lab-f", "outcome": "held"}])

    def test_the_hours_that_no_run_read_are_named_when_the_last_report_ends_before_this_window_starts(self):
        # Each run reads 48 hours back from its as_of (cc.AS_OF is 2026-03-10T12:00Z), so its window starts 2026-03-08T12:00Z.
        for earlier, unread in (("2026-03-05T12:00:00Z", {"from": "2026-03-05T12:00:00Z", "to": "2026-03-08T12:00:00Z", "minutes": 4320}),
                                ("2026-03-08T12:00:00Z", None), ("2026-03-10T11:00:00Z", None)):
            with self.subTest(earlier=earlier):
                with tempfile.TemporaryDirectory() as folder:
                    Path(folder, "n8n%3Aold.json").write_text(json.dumps({**DOC, "run_key": "n8n:old", "as_of": earlier}), encoding="utf-8")
                    out = cr_write_run_report.run(DOC, cc.CONFIG, report_dir=folder)
                    self.assertEqual(out["status"], "ok")
                    doc = json.loads((Path(folder) / "langgraph%3Ae42.json").read_text(encoding="utf-8"))
                    text = (Path(folder) / "langgraph%3Ae42.md").read_text(encoding="utf-8")
                    self.assertEqual(doc["unread"], unread)
                    self.assertEqual("No run read" in text, unread is not None)
                    if unread:
                        self.assertIn("No run read 4320 minutes, from 2026-03-05T12:00:00Z to 2026-03-08T12:00:00Z", text)

    def test_the_gap_is_counted_from_the_latest_earlier_report_and_not_from_the_run_itself_or_a_later_one(self):
        with tempfile.TemporaryDirectory() as folder:
            for name, as_of in (("a", "2026-03-01T00:00:00Z"), ("b", "2026-03-06T12:00:00Z"), ("later", "2026-03-11T00:00:00Z")):
                Path(folder, f"{name}.json").write_text(json.dumps({"as_of": as_of}), encoding="utf-8")
            Path(folder, "not-a-report.json").write_text("[1]", encoding="utf-8")
            Path(folder, "langgraph%3Ae42.json").write_text(json.dumps({"as_of": "2026-03-10T11:00:00Z"}), encoding="utf-8")  # this run, before
            cr_write_run_report.run(DOC, cc.CONFIG, report_dir=folder)
            doc = json.loads((Path(folder) / "langgraph%3Ae42.json").read_text(encoding="utf-8"))
        self.assertEqual((doc["unread"]["from"], doc["unread"]["minutes"]), ("2026-03-06T12:00:00Z", 2880))

    def test_a_gap_is_printed_in_whole_minutes_rounded_up_so_a_short_gap_is_never_zero(self):
        # The window of this run starts 2026-03-08T12:00Z. Round 1 of the review of PR 365: 48 h 1 s printed 0.0 hours and 48 h 30 m printed 0.5.
        for earlier, minutes in (("2026-03-08T11:59:59Z", 1), ("2026-03-08T11:30:00Z", 30), ("2026-03-08T11:29:59Z", 31),
                                 ("2026-03-08T11:00:00Z", 60), ("2026-03-08T10:59:00Z", 61)):
            with self.subTest(earlier=earlier):
                with tempfile.TemporaryDirectory() as folder:
                    Path(folder, "n8n%3Aold.json").write_text(json.dumps({"as_of": earlier}), encoding="utf-8")
                    cr_write_run_report.run(DOC, cc.CONFIG, report_dir=folder)
                    doc = json.loads((Path(folder) / "langgraph%3Ae42.json").read_text(encoding="utf-8"))
                    text = (Path(folder) / "langgraph%3Ae42.md").read_text(encoding="utf-8")
                self.assertEqual(doc["unread"]["minutes"], minutes)
                # Round 2 of the review of PR 365: "No run read 1 minutes".
                self.assertIn(f"- No run read {minutes} minute{'' if minutes == 1 else 's'}, from {earlier} to 2026-03-08T12:00:00Z", text)

    def left(self, as_of, change_time, outcome="read_failed", key=cc.KEY, name="n8n%3Aold"):
        """An earlier report that lists one set with this outcome (the change_time is in it only for read_failed and too_recent, as the plan
        form writes it)."""
        item = {"server": "lab-f", "change_key": key, "state": "too_recent" if outcome == "too_recent" else "ready", "outcome": outcome}
        if outcome in ("read_failed", "too_recent"):
            item["change_time"] = change_time
        return name, {"run_key": name, "as_of": as_of, "outcome": None, "servers": [], "sets": [item], "skipped": []}

    def unread_after(self, *reports):
        """The `unread` of this run (as_of 2026-03-10T12:00Z, so its window starts 2026-03-08T12:00Z) for these earlier reports {name: doc}."""
        with tempfile.TemporaryDirectory() as folder:
            for name, doc in reports:
                Path(folder, name + ".json").write_text(json.dumps(doc), encoding="utf-8")
            out = cr_write_run_report.run(DOC, cc.CONFIG, report_dir=folder)
            self.assertEqual(out["status"], "ok")
            written = json.loads((Path(folder) / "langgraph%3Ae42.json").read_text(encoding="utf-8"))
            return written["unread"], (Path(folder) / "langgraph%3Ae42.md").read_text(encoding="utf-8")

    def test_a_set_the_last_run_left_read_failed_is_named_when_the_next_run_comes_after_the_set_left_every_read_whatever_the_gap(self):
        # Round 2 of the review of PR 365: the last run that read the set, 23 hours after the change, and the next run 26 hours later (the
        # change is then 49 hours old, outside the 48 hour read, and the earlier report ends inside this window: no line) or 49 hours later.
        for label, last, change, unread in (
                ("26 hours later", "2026-03-09T10:00:00Z", "2026-03-08T11:00:00Z",
                 {"from": "2026-03-08T11:00:00Z", "to": "2026-03-08T12:00:00Z", "minutes": 60}),
                ("49 hours later", "2026-03-08T11:00:00Z", "2026-03-07T12:00:00Z",
                 {"from": "2026-03-07T12:00:00Z", "to": "2026-03-08T12:00:00Z", "minutes": 1440}),
                ("more than 48 hours later, the gap line starts at the set", "2026-03-07T12:00:00Z", "2026-03-06T13:00:00Z",
                 {"from": "2026-03-06T13:00:00Z", "to": "2026-03-08T12:00:00Z", "minutes": 2820})):
            with self.subTest(label=label):
                found, text = self.unread_after(self.left(last, change))
                self.assertEqual(found, unread)
                self.assertIn(f"- No run read {unread['minutes']} minutes, from {unread['from']} to {unread['to']}", text)

    def test_a_set_that_a_run_can_still_read_or_that_was_finished_or_already_named_is_not_named_again(self):
        change = "2026-03-08T13:00:00Z"  # inside this run's window (it starts 2026-03-08T12:00Z): this run reads it and notes it
        found, _ = self.unread_after(self.left("2026-03-09T12:00:00Z", change))
        self.assertIsNone(found, "the set is still inside the read of this run")
        found, _ = self.unread_after(self.left("2026-03-09T10:00:00Z", "2026-03-08T11:00:00Z"),
                                     self.left("2026-03-09T11:00:00Z", None, outcome="noted", name="b"))
        self.assertIsNone(found, "a later report says the set was noted")
        # An earlier run past the end of the set's read has already named it: the set is not named a second time.
        found, _ = self.unread_after(self.left("2026-03-08T10:00:00Z", "2026-03-06T11:00:00Z"),
                                     ("b", {"as_of": "2026-03-08T12:00:30Z", "sets": []}))
        self.assertIsNone(found)

    def test_a_too_recent_set_is_named_once_when_the_next_run_comes_after_it_left_the_read_and_not_when_the_run_can_still_read_it(self):
        # The last run listed the set 10 hours old (too_recent: under 12 hours 15 minutes). The next run, 40 hours later, reads 48 hours back,
        # so the set (50 hours old) is outside the read and no other line names it. At 5 hours old the set is inside the read: not named.
        last = "2026-03-08T20:00:00Z"
        found, text = self.unread_after(self.left(last, "2026-03-08T10:00:00Z", outcome="too_recent"))
        self.assertEqual(found, {"from": "2026-03-08T10:00:00Z", "to": "2026-03-08T12:00:00Z", "minutes": 120})
        self.assertIn("- No run read 120 minutes, from 2026-03-08T10:00:00Z to 2026-03-08T12:00:00Z", text)
        found, _ = self.unread_after(self.left(last, "2026-03-08T15:00:00Z", outcome="too_recent"))
        self.assertIsNone(found, "the set is inside the read of this run")
        # A later report that finished the set, or an earlier run that named it, leaves nothing to name.
        found, _ = self.unread_after(self.left(last, "2026-03-08T10:00:00Z", outcome="too_recent"),
                                     self.left("2026-03-08T21:00:00Z", None, outcome="noted", name="b"))
        self.assertIsNone(found, "a later report says the set was noted")
        found, _ = self.unread_after(self.left("2026-03-06T20:00:00Z", "2026-03-06T10:00:00Z", outcome="too_recent"),
                                     ("b", {"as_of": "2026-03-08T12:00:30Z", "sets": []}))
        self.assertIsNone(found, "an earlier run past the end of the set's read has already named it")

    def test_a_run_between_that_reported_no_sets_does_not_hide_the_set_the_run_before_left(self):
        # The reads of Lite failed in the run after, so its report has no sets and ends inside this run's window.
        found, _ = self.unread_after(self.left("2026-03-09T10:00:00Z", "2026-03-08T11:00:00Z"),
                                     ("b", {"as_of": "2026-03-09T11:00:00Z", "sets": [], "servers": []}))
        self.assertEqual(found, {"from": "2026-03-08T11:00:00Z", "to": "2026-03-08T12:00:00Z", "minutes": 60})

    def test_a_change_time_that_is_not_a_time_or_a_set_with_no_key_names_nothing_and_stops_nothing(self):
        for change in ("yesterday", None, 5):
            with self.subTest(change=change):
                name, doc = self.left("2026-03-09T10:00:00Z", "x")
                doc["sets"][0]["change_time"] = change
                found, _ = self.unread_after((name, doc), ("b", {"as_of": "2026-03-09T09:00:00Z", "sets": [{"outcome": "read_failed"}, 7]}),
                                             ("c", {"as_of": "2026-03-09T08:00:00Z", "sets": "x"}))
                self.assertIsNone(found)

    def test_a_set_item_may_carry_a_change_time_that_is_text_and_nothing_else_extra(self):
        item = {"server": "lab-f", "change_key": cc.KEY, "state": "ready", "outcome": "read_failed", "change_time": "2026-03-09T20:00:00Z"}
        self.assertEqual(self.write({**DOC, "sets": [item]})["status"], "ok")
        self.assertEqual(json.loads((self.dir / "langgraph%3Ae42.json").read_text(encoding="utf-8"))["sets"], [item])
        for bad in ({**item, "change_time": 5}, {**item, "extra": "x"}):
            with self.subTest(item=bad):
                self.assertEqual(self.write({**DOC, "sets": [bad]})["outcome"], "bad_input")

    def test_a_report_folder_file_of_json_nested_past_the_parser_is_no_report_and_does_not_stop_the_run(self):
        with tempfile.TemporaryDirectory() as folder:
            Path(folder, "deep.json").write_text("[" * 1_000_000 + "]" * 1_000_000, encoding="utf-8")
            Path(folder, "n8n%3Aold.json").write_text(json.dumps({"as_of": "2026-03-05T12:00:00Z"}), encoding="utf-8")
            out = cr_write_run_report.run(DOC, cc.CONFIG, report_dir=folder)
            doc = json.loads((Path(folder) / "langgraph%3Ae42.json").read_text(encoding="utf-8"))
        self.assertEqual(out["status"], "ok")
        self.assertEqual(doc["unread"]["from"], "2026-03-05T12:00:00Z")

    def test_a_first_run_with_no_earlier_report_names_no_gap(self):
        self.write()
        self.assertIsNone(json.loads((self.dir / "langgraph%3Ae42.json").read_text(encoding="utf-8"))["unread"])

    def test_a_crash_before_the_move_leaves_no_file_under_a_final_name_and_no_temporary_file(self):
        with mock.patch.object(cr_write_run_report.os, "replace", side_effect=OSError("disk gone")):
            out = self.write()
        self.assertEqual((out["status"], out["continue"], out["outcome"]), ("error", False, "write_failed"))
        self.assertEqual(list(self.dir.iterdir()), [])

    def test_the_files_are_moved_only_after_both_are_written(self):
        seen = []
        real = os.replace

        def replace(src, dst):
            seen.append((Path(src).name, len(list(self.dir.glob("*.tmp")))))
            real(src, dst)
        with mock.patch.object(cr_write_run_report.os, "replace", replace):
            self.write()
        self.assertEqual(seen[0], ("langgraph%3Ae42.md.tmp", 2))

    def test_an_input_that_is_not_valid_writes_nothing(self):
        for doc in ({}, {**DOC, "run_key": "a/b"}, {**DOC, "run_key": ""}, {**DOC, "run_key": "x" * 81}, {**DOC, "as_of": "2026-03-10T12:00:00"},
                    {**DOC, "outcome": 3}, {**DOC, "servers": {}}, {**DOC, "sets": [{"server": "lab-f"}]},
                    {**DOC, "skipped": [{**DOC["skipped"][0], "reason": 1}]}, {**DOC, "x": 1}):
            with self.subTest(doc=str(doc)[:60]):
                out = self.write(doc)
                self.assertEqual((out["status"], out["continue"], out["outcome"]), ("precondition", False, "bad_input"))
                self.assertEqual(list(self.dir.iterdir()), [])

    def test_hidden_characters_of_a_name_are_written_as_escapes_in_the_text(self):
        out = self.write({**DOC, "servers": [{"server": "lab\x1b[31m", "outcome": "noted"}]})
        self.assertEqual(out["status"], "ok")
        text = (self.dir / "langgraph%3Ae42.md").read_text(encoding="utf-8")
        self.assertNotIn("\x1b", text)
        self.assertIn("`lab\\u001b[31m`", text)  # the escape stays readable: the code span would blank the character and lose which one it was

    def test_text_of_the_run_is_shown_as_text_and_never_renders_as_markdown(self):
        """A server name with a line feed and Markdown in it, and the same in a state, an outcome and a reason, stays on its own line in a
        code span: no heading, list item, link or image of the run report comes from it."""
        hostile = "lab-f\n# Injected ![x](http://example.invalid/x)\n- [l](http://example.invalid/l) `tick`"
        out = self.write({**DOC, "outcome": hostile, "servers": [{"server": hostile, "outcome": hostile}],
                          "sets": [{"server": hostile, "change_key": cc.KEY, "state": hostile, "outcome": hostile}],
                          "skipped": [{"server": hostile, "source": hostile, "change_time": hostile, "reason": hostile}]})
        self.assertEqual(out["status"], "ok")
        text = (self.dir / "langgraph%3Ae42.md").read_text(encoding="utf-8")
        escaped = "lab-f\\u000a# Injected ![x](http://example.invalid/x)\\u000a- [l](http://example.invalid/l) `tick`"
        code = f"`` {escaped} ``"  # the text ends in a backtick, so the span is padded and its fence is longer than the one backtick run
        self.assertIn(f"- {code}: {code}", text)
        self.assertIn(f"- {code} `{cc.KEY}` ({code}): {code}", text)
        self.assertIn(f"- {code} {code} {code}: {code}", text)
        self.assertIn(f"- Stopped before any set: {code}", text)
        self.assertEqual([line for line in text.split("\n") if line.startswith(("# Injected", "- [l]", "!["))], [])
        self.assertEqual([line for line in text.split("\n") if line.startswith("# ")], ["# Change review run `langgraph:e42`"])

    def test_a_name_cut_at_400_characters_does_not_end_in_half_an_escape(self):
        """399 letters and then a bidi mark: shown() writes the mark as the 6 characters \\u202e, and the cut at 400 leaves the whole escape out
        and does not keep its first backslash."""
        name = "a" * 399 + "‮" + "tail"
        out = self.write({**DOC, "servers": [{"server": name, "outcome": "noted"}]})
        self.assertEqual(out["status"], "ok")
        text = (self.dir / "langgraph%3Ae42.md").read_text(encoding="utf-8")
        self.assertIn(f"- `{'a' * 399}`: `noted`", text)

    def test_the_command_line_stops_on_a_bad_input(self):
        done = subprocess.run([sys.executable, str(cc.CR / "cr_write_run_report.py")], input=b"[]", capture_output=True, timeout=60)
        self.assertEqual(done.returncode, 1)


def runner(output):
    """The runner's whole answer for a step's output, or for a step that gave no output (None)."""
    if output is None:
        return {"exit_code": None, "output": None, "stderr_tail": "", "error": "the step gave no output"}
    code = 0 if output.get("continue") is True else 1
    return {"status": output["status"], "continue": output["continue"] is True, "exit_code": code, "output": output, "stderr_tail": ""}


def local(output):
    """The answer of the claim step or the note step as the driver wraps it (they run in its process), or None for one that died."""
    if output is None:
        return {"output": None, "continue": False, "exit_code": 9}
    return {"output": output, "continue": output["continue"] is True, "exit_code": 0 if output["continue"] is True else 1}


KEY_B, KEY_C = "cd" * 32, "ef" * 32
READY_SET = {"change_key": cc.KEY, "state": "ready", "windows": cc.WINDOWS}
PLAN_OUT = {"status": "ok", "lite_status": None, "continue": True, "outcome": None,
            "sets": [{"server": "lab-f", "set": READY_SET}, {"server": "lab-g", "set": {"change_key": KEY_B, "state": "cannot_place"}}],
            "servers": [{"server": "lab-f", "outcome": "reviewed"}, {"server": "lab-g", "outcome": "reviewed"},
                        {"server": "lab-h", "outcome": "no_change"}],
            "skipped": DOC["skipped"], "too_recent": [{"server": "lab-f", "change_key": KEY_C, "state": "too_recent", "outcome": "too_recent",
                            "change_time": "2026-03-10T02:00:00Z"}],
            "outcomes": ["no_change"], "list_outcome": None, "reasons": []}
GO = {"status": "ok", "continue": True, "outcome": None, "decision": "go", "attempts": 1}
NOTED = {"status": "ok", "continue": True, "outcome": "noted"}


def record(item, claim=GO, write_note=NOTED, **between):
    """A record of the set loop: the claim, the steps between (null when they did not run) and the note step."""
    rec = {"set": item, "claim": local(claim), "ready": None, "reads": None, "gates": None, "samples": None, "significance": None,
           "verdict": None, "investigation": None, "check_input": None, "number_check": None, "note": None,
           "write_note": None if write_note == "not run" else local(write_note)}
    rec.update(between)
    return rec


def plan_doc(records=None, plan=None):
    sets = [record(PLAN_OUT["sets"][0]), record(PLAN_OUT["sets"][1], claim={"status": "ok", "continue": False, "outcome": "held"},
                                                  write_note="not run")] if records is None else records
    return {"run_key": "langgraph:e42", "as_of": cc.AS_OF, "plan": runner(PLAN_OUT if plan is None else plan), "sets": sets}


class ThePlanForm(unittest.TestCase):
    """#147 part 9a: the input of a file's flow, the plan's whole answer and the records of the set loop."""

    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self._tmp.cleanup)
        self.dir = Path(self._tmp.name)

    def write(self, doc, folder=None):
        return cr_write_run_report.run(doc, cc.CONFIG, report_dir=folder or self.dir)

    def test_the_lists_are_built_from_the_plan_and_the_records_and_the_words_are_answered(self):
        out = self.write(plan_doc())
        self.assertEqual((out["status"], out["continue"], out["outcome"]), ("ok", True, None))
        self.assertEqual(out["outcomes"], ["no_change", "noted", "held", "too_recent"])
        doc = json.loads((self.dir / "langgraph%3Ae42.json").read_text(encoding="utf-8"))
        self.assertEqual(doc["sets"], [{"server": "lab-f", "change_key": cc.KEY, "state": "ready", "outcome": "noted"},
                                       {"server": "lab-g", "change_key": KEY_B, "state": "cannot_place", "outcome": "held"},
                                       PLAN_OUT["too_recent"][0]])
        self.assertEqual((doc["servers"], doc["skipped"], doc["outcome"]), (PLAN_OUT["servers"], PLAN_OUT["skipped"], None))
        # The files are the ones the old form writes for the same lists.
        with tempfile.TemporaryDirectory() as other:
            old = self.write({"run_key": "langgraph:e42", "as_of": cc.AS_OF, "outcome": None, "servers": doc["servers"], "sets": doc["sets"],
                              "skipped": doc["skipped"]}, other)
            self.assertNotIn("outcomes", old)
            for name in ("langgraph%3Ae42.json", "langgraph%3Ae42.md"):
                self.assertEqual((Path(other) / name).read_text(encoding="utf-8"), (self.dir / name).read_text(encoding="utf-8"))

    def test_the_word_of_a_set(self):
        """The claim's outcome when the claim did not go on, else the note step's outcome when it ran (step_failed when it gave no
        output), else step_failed."""
        item = PLAN_OUT["sets"][0]
        for label, rec, word in (
                ("noted", record(item), "noted"),
                ("already noted", record(item, write_note={"status": "ok", "continue": True, "outcome": "already_noted"}), "already_noted"),
                ("claim already_reviewed", record(item, claim={"status": "ok", "continue": False, "outcome": "already_reviewed"},
                                                  write_note="not run"), "already_reviewed"),
                ("claim ledger_failed", record(item, claim={"status": "error", "continue": False, "outcome": "ledger_failed"},
                                               write_note="not run"), "ledger_failed"),
                ("claim died", record(item, claim=None, write_note="not run"), "step_failed"),
                ("note step ledger_failed", record(item, write_note={"status": "error", "continue": False, "outcome": "ledger_failed"}),
                 "ledger_failed"),
                ("note step died", record(item, write_note=None), "step_failed"),
                ("a stop before the note step", record(item, write_note="not run", reads=runner(None)), "step_failed"),
                ("the sample reads stopped the set for a later run",
                 record(item, write_note="not run", reads=runner({"status": "unavailable", "continue": False, "outcome": "read_failed"})),
                 "read_failed")):
            with self.subTest(case=label):
                out = self.write(plan_doc([rec], {**PLAN_OUT, "too_recent": [], "outcomes": []}))
                self.assertEqual(out["outcomes"], [word])

    def test_a_set_the_sample_reads_stopped_carries_its_change_time_in_the_report_and_the_others_do_not(self):
        stopped = record({"server": "lab-f", "set": {**READY_SET, "change_time": "2026-03-09T20:00:00Z"}}, write_note="not run",
                         reads=runner({"status": "unavailable", "continue": False, "outcome": "read_failed"}))
        done = record({"server": "lab-g", "set": {"change_key": KEY_B, "state": "ready", "change_time": "2026-03-09T21:00:00Z"}})
        self.write(plan_doc([stopped, done], {**PLAN_OUT, "too_recent": [], "outcomes": []}))
        doc = json.loads((self.dir / "langgraph%3Ae42.json").read_text(encoding="utf-8"))
        self.assertEqual(doc["sets"], [{"server": "lab-f", "change_key": cc.KEY, "state": "ready", "outcome": "read_failed",
                                        "change_time": "2026-03-09T20:00:00Z"},
                                       {"server": "lab-g", "change_key": KEY_B, "state": "ready", "outcome": "noted"}])

    def test_a_run_that_stopped_at_the_plan_has_no_records(self):
        plan = {**PLAN_OUT, "continue": False, "outcome": "no_server", "sets": [], "servers": [], "skipped": [], "too_recent": [],
                "outcomes": [], "list_outcome": "no_server"}
        out = self.write(plan_doc(None, plan) | {"sets": None})
        self.assertEqual((out["status"], out["outcomes"]), ("ok", []))
        self.assertIn("Stopped before any set: `no_server`", (self.dir / "langgraph%3Ae42.md").read_text(encoding="utf-8"))

    def test_a_body_of_both_forms_is_refused(self):
        for key, value in (("servers", []), ("outcome", None), ("skipped", [])):
            with self.subTest(key=key):
                out = self.write({**plan_doc(), key: value})
                self.assertEqual((out["status"], out["outcome"]), ("precondition", "bad_input"))
                self.assertIn("both forms", out["reasons"][0])
                self.assertEqual(list(self.dir.iterdir()), [])

    def test_an_input_that_is_not_valid_writes_nothing(self):
        good = plan_doc()
        for doc in ({**good, "x": 1},
                    {k: v for k, v in good.items() if k != "sets"}, {**good, "plan": None}, {**good, "plan": runner(None)},
                    {**good, "plan": runner({**PLAN_OUT, "too_recent": None})},
                    {**good, "plan": runner({k: v for k, v in PLAN_OUT.items() if k != "outcomes"})},
                    {**good, "plan": runner({**PLAN_OUT, "outcomes": [None]})}, {**good, "sets": {}}, {**good, "sets": [1]},
                    {**good, "sets": [{"set": {"server": "lab-f"}}]}, {**good, "plan": runner({**PLAN_OUT, "too_recent": [{"server": "lab-f"}]})},
                    {**good, "run_key": "a/b"}):
            with self.subTest(doc=sorted(doc)):
                out = self.write(doc)
                self.assertEqual((out["status"], out["continue"], out["outcome"]), ("precondition", False, "bad_input"))
                self.assertNotIn("outcomes", out)
                self.assertEqual(list(self.dir.iterdir()), [])


class Plants(unittest.TestCase):
    def test_each_plant_of_the_plan_form_fails_its_case(self):
        real = cr_write_run_report.from_plan
        plants = [
            ("the run report answers no outcomes", planted_step.patch("report_without_outcomes"),
             "test_the_lists_are_built_from_the_plan_and_the_records_and_the_words_are_answered"),
            ("ledger_failed of the note step is noted", planted_step.patch("finish_step_failure_ignored"), "test_the_word_of_a_set"),
            ("the word is read from the note step alone", planted_step.patch("claim_stop_read_from_the_note"), "test_the_word_of_a_set"),
            ("the too_recent sets are dropped", mock.patch.object(cr_write_run_report, "from_plan", lambda doc: (
                {**real(doc)[0], "sets": real(doc)[0]["sets"][:len(doc["sets"] or [])]}, real(doc)[1])),
             "test_the_lists_are_built_from_the_plan_and_the_records_and_the_words_are_answered"),
            ("the plan's words are left out", mock.patch.object(cr_write_run_report, "from_plan", lambda doc: (
                real(doc)[0], real(doc)[1][len(doc["plan"]["output"]["outcomes"]):])),
             "test_the_lists_are_built_from_the_plan_and_the_records_and_the_words_are_answered"),
            ("a body of both forms is taken", mock.patch.object(cr_write_run_report, "OLD_FORM", ("run_key", "as_of", "sets")),
             "test_a_body_of_both_forms_is_refused"),
        ]
        for description, patch, method in plants:
            with self.subTest(plant=description):
                self.assertTrue(cc.caught(ThePlanForm, method, patch), f"the planted defect '{description}' passed its case")

    def test_each_plant_fails_its_case(self):
        real_read_items = cr_write_run_report.read_items
        crash = "test_a_crash_before_the_move_leaves_no_file_under_a_final_name_and_no_temporary_file"
        plants = [
            ("the report is written under its final name", mock.patch.object(PurePath, "with_name", lambda self, name: self),
             "test_the_files_are_moved_only_after_both_are_written"),
            ("a failed move leaves the temporary files", mock.patch.object(Path, "unlink", lambda self, missing_ok=False: None), crash),
            ("the skipped rows are dropped", mock.patch.object(cr_write_run_report, "read_items", lambda doc: {**real_read_items(doc), "skipped": []}),
             "test_both_files_are_written_with_the_servers_the_sets_and_the_skipped_rows"),
            ("hidden characters are written as they are", mock.patch.object(cr_write_run_report.mc, "shown", lambda text, *a, **k: str(text)),
             "test_hidden_characters_of_a_name_are_written_as_escapes_in_the_text"),
            ("any run key names a file", mock.patch.object(cr_write_run_report.cr, "RUN_KEY", re.compile(".+")),
             "test_an_input_that_is_not_valid_writes_nothing"),
            ("the text of the run is written as it comes", mock.patch.object(cr_write_run_report, "code", lambda text, *a, **k: str(text)),
             "test_text_of_the_run_is_shown_as_text_and_never_renders_as_markdown"),
            ("the text of the run is in a span that a line feed can leave", mock.patch.object(
                cr_write_run_report, "quoted", lambda text: "`" + str(text) + "`"), "test_text_of_the_run_is_shown_as_text_and_never_renders_as_markdown"),
            ("the cut of a name can split an escape", mock.patch.object(
                cr_write_run_report, "quoted", lambda text: cr_write_run_report.code(cr_write_run_report.mc.shown(text))),
             "test_a_name_cut_at_400_characters_does_not_end_in_half_an_escape"),
        ]
        for description, patch, method in plants:
            with self.subTest(plant=description):
                self.assertTrue(cc.caught(TheRunReport, method, patch), f"the planted defect '{description}' passed its case")


if __name__ == "__main__":
    unittest.main()
