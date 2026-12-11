"""Test of write_report.py: every case in cases/write_report, the run key rules, and the second write.

    python engines/morning-check/tests/test_write_report.py
"""
import copy
import json
import os
import re
import runpy
import secrets
import string
import sys
import tempfile
import time
import unicodedata
import unittest
import urllib.parse
from pathlib import Path
from unittest import mock

import casebase as cb

sys.path.insert(0, str(cb.MC))
import build_findings  # noqa: E402
import finding_history_step  # noqa: E402
import mc_common  # noqa: E402
import write_report  # noqa: E402
import finding_history  # noqa: E402

RUNNER_DIR = Path(__file__).resolve().parents[2] / "step-runner"
sys.path.insert(0, str(RUNNER_DIR))
import step_runner  # noqa: E402
sys.path.insert(0, str(RUNNER_DIR / "agents"))
import claude_cli  # noqa: E402

CONFIG = mc_common.load_config()
FULL = cb.load(cb.MC / "cases" / "write_report" / "report-shows-every-part-and-never-calls-a-stop-clean.json")["input"]


def section_of(md, heading):
    """The lines under a heading of the report, up to the next heading, with the blank lines."""
    lines = md.split("\n")
    out = []
    for line in lines[lines.index(heading) + 1:]:
        if line.startswith("## "):
            break
        out.append(line)
    return out


class Cases(unittest.TestCase):
    def test_the_folder_holds_the_cases(self):
        self.assertGreaterEqual(len(cb.cases("write_report")), 25)

    def test_each_case_gets_its_result_and_its_report(self):
        for path in cb.cases("write_report"):
            with self.subTest(case=path.stem), tempfile.TemporaryDirectory() as tmp:
                case = cb.load(path)
                out = write_report.run(copy.deepcopy(case["input"]), CONFIG, report_dir=tmp)
                self.assertIsNone(cb.mismatch(case["expect"], out), case["description"])
                if case.get("nothing_written"):
                    self.assertEqual(os.listdir(tmp), [])
                    continue
                md = Path(out["md_path"]).read_text(encoding="utf-8")
                for text in case.get("md_contains", []):
                    self.assertIn(text, md, case["description"])
                for text in case.get("md_not_contains", []):
                    self.assertNotIn(text, md, case["description"])
                if "md_section" in case:
                    self.assertEqual(section_of(md, case["md_section"]["heading"]), case["md_section"]["lines"], case["description"])
                copy_of = json.loads(Path(out["json_path"]).read_text(encoding="utf-8"))
                self.assertEqual(copy_of["run_key"], case["input"]["run_key"])
                if "json_build_messages" in case:
                    self.assertEqual(copy_of["build_messages"], case["json_build_messages"], case["description"])
                if "json_history" in case:
                    self.assertEqual(copy_of["history"], case["json_history"], case["description"])
                self.assertEqual({f["id"]: f["verdict"] for f in copy_of["findings"]}, out["verdicts"])
                if "second" in case:
                    # the same input with the changes of the case, as the second run of the same night
                    before = {p.name: p.read_bytes() for p in Path(tmp).iterdir()}
                    again = write_report.run({**copy.deepcopy(case["input"]), **case["second"]["input_changes"]}, CONFIG, report_dir=tmp)
                    self.assertIsNone(cb.mismatch(case["second"]["expect"], again), case["description"])
                    self.assertEqual(before, {p.name: p.read_bytes() for p in Path(tmp).iterdir()})


class SecondWrite(unittest.TestCase):
    def test_a_second_write_with_the_same_key_changes_nothing_and_says_so(self):
        with tempfile.TemporaryDirectory() as tmp:
            first = write_report.run(copy.deepcopy(FULL), CONFIG, report_dir=tmp)
            files = {p.name: (p.read_bytes(), p.stat().st_mtime_ns) for p in Path(tmp).iterdir()}
            second = write_report.run(copy.deepcopy(FULL), CONFIG, report_dir=tmp)
            self.assertTrue(first["written"])
            self.assertFalse(second["written"])
            self.assertTrue(second["already_written"])
            self.assertEqual((second["status"], second["continue"], second["differs"]), ("ok", True, False))
            self.assertIn("nothing was changed", second["messages"][0])
            self.assertNotIn("different", second["messages"][0])
            self.assertEqual(files, {p.name: (p.read_bytes(), p.stat().st_mtime_ns) for p in Path(tmp).iterdir()})

    def test_a_second_write_with_other_content_still_changes_nothing_and_says_it_differs(self):
        with tempfile.TemporaryDirectory() as tmp:
            write_report.run(copy.deepcopy(FULL), CONFIG, report_dir=tmp)
            before = {p.name: p.read_bytes() for p in Path(tmp).iterdir()}
            other = copy.deepcopy(FULL)
            other["build"]["not_investigated"] = []
            second = write_report.run(other, CONFIG, report_dir=tmp)
            self.assertFalse(second["written"])
            # continue is false so that n8n does not send the old file as the report of this run
            self.assertEqual((second["status"], second["continue"], second["differs"]), ("ok", False, True))
            self.assertTrue(second["already_written"])
            self.assertIn("different report", second["messages"][0])
            self.assertEqual(before, {p.name: p.read_bytes() for p in Path(tmp).iterdir()})

    def test_a_second_run_at_another_time_is_the_same_report_and_a_changed_write_up_is_not(self):
        with tempfile.TemporaryDirectory() as tmp:
            first = write_report.run(dict(copy.deepcopy(FULL), run_at="2026-01-15T07:00:00Z"), CONFIG, report_dir=tmp)
            later = write_report.run(dict(copy.deepcopy(FULL), run_at="2026-01-15T08:15:00Z"), CONFIG, report_dir=tmp)
            self.assertEqual((first["written"], later["written"], later["already_written"]), (True, False, True))
            self.assertEqual((later["status"], later["continue"], later["differs"]), ("ok", True, False))
            self.assertIn("Run at `2026-01-15T07:00:00Z`.", Path(first["md_path"]).read_text(encoding="utf-8"))
            # a run at another time that also read another write-up is a different report, whatever run_at says
            other = copy.deepcopy(FULL)
            other["run_at"] = "2026-01-15T09:30:00Z"
            other["build"]["not_investigated"] = []
            third = write_report.run(other, CONFIG, report_dir=tmp)
            self.assertEqual((third["status"], third["continue"], third["differs"]), ("ok", False, True))

    def test_a_run_with_no_run_at_and_a_run_with_one_are_the_same_report(self):
        with tempfile.TemporaryDirectory() as tmp:
            bare = {k: v for k, v in copy.deepcopy(FULL).items() if k != "run_at"}
            write_report.run(bare, CONFIG, report_dir=tmp)
            self.assertTrue(write_report.run(dict(bare, run_at="2026-01-15T08:15:00Z"), CONFIG, report_dir=tmp)["already_written"])
            self.assertFalse(write_report.run(dict(bare, run_at="2026-01-15T08:15:00Z"), CONFIG, report_dir=tmp)["differs"])

    def test_a_claim_that_is_held_stops_the_write_and_leaves_the_folder_alone(self):
        with tempfile.TemporaryDirectory() as tmp:
            claim = Path(tmp) / f"{FULL['run_key']}.claim"
            claim.write_text("", encoding="utf-8")
            out = write_report.run(copy.deepcopy(FULL), CONFIG, report_dir=tmp)
            self.assertEqual((out["status"], out["continue"], out["written"]), ("error", False, False))
            self.assertIn("claim", out["messages"][0])
            self.assertEqual(os.listdir(tmp), [claim.name])  # no report, and the other writer's claim is not removed

    def test_the_claim_is_released_after_a_write_and_after_a_second_write(self):
        with tempfile.TemporaryDirectory() as tmp:
            write_report.run(copy.deepcopy(FULL), CONFIG, report_dir=tmp)
            write_report.run(copy.deepcopy(FULL), CONFIG, report_dir=tmp)
            self.assertEqual(sorted(os.listdir(tmp)), [f"{FULL['run_key']}.json", f"{FULL['run_key']}.md"])

    def test_another_key_writes_another_pair(self):
        with tempfile.TemporaryDirectory() as tmp:
            write_report.run(copy.deepcopy(FULL), CONFIG, report_dir=tmp)
            other = write_report.run(dict(copy.deepcopy(FULL), run_key="2026-01-16"), CONFIG, report_dir=tmp)
            self.assertTrue(other["written"])
            self.assertEqual(len(os.listdir(tmp)), 4)

    def test_an_interrupted_write_with_only_the_json_is_completed(self):
        # The json is written first. The process was killed between the json and the md write, and the same input is run again: the lone
        # json is what this run writes, so the md is written. A lone md is never completed (the cases of test_write_report_fixes.py).
        with tempfile.TemporaryDirectory() as tmp:
            first = write_report.run(copy.deepcopy(FULL), CONFIG, report_dir=tmp)
            whole = {p.name: p.read_bytes() for p in Path(tmp).iterdir()}
            Path(first["md_path"]).unlink()
            again = write_report.run(copy.deepcopy(FULL), CONFIG, report_dir=tmp)
            self.assertEqual((again["status"], again["continue"], again["written"], again["messages"]), ("ok", True, True, []))
            self.assertEqual({p.name: p.read_bytes() for p in Path(tmp).iterdir()}, whole)
            self.assertEqual([p for p in os.listdir(tmp) if p.endswith(".tmp")], [])


class Window(unittest.TestCase):
    def doc(self, **fields):
        doc = {k: v for k, v in copy.deepcopy(FULL).items() if k != "run_key"}
        doc.update(fields)
        return doc

    def test_the_heading_shows_the_start_and_end_of_the_window(self):
        with tempfile.TemporaryDirectory() as tmp:
            hour, hours = CONFIG["window_end_hour_utc"], CONFIG["window_hours"]
            out = write_report.run(self.doc(window_end=f"2026-01-15T{hour:02d}:00:00Z", window_hours=hours), CONFIG, report_dir=tmp)
            md = Path(out["md_path"]).read_text(encoding="utf-8")
            self.assertIn(f"Window 2026-01-14T{(hour - hours) % 24:02d}:00:00Z to 2026-01-15T{hour:02d}:00:00Z.", md)
            self.assertEqual(json.loads(Path(out["json_path"]).read_text(encoding="utf-8"))["window"],
                             {"start": f"2026-01-14T{(hour - hours) % 24:02d}:00:00Z", "end": f"2026-01-15T{hour:02d}:00:00Z"})

    def test_a_short_window_is_a_precondition_and_nothing_is_written_so_it_cannot_block_the_full_one(self):
        # Finding 3 of field-1: a 1-hour report was written under the key of the full night, and the full night then differed.
        with tempfile.TemporaryDirectory() as tmp:
            hour = CONFIG["window_end_hour_utc"]
            end = f"2026-01-15T{hour:02d}:00:00Z"
            short = write_report.run(self.doc(window_end=end, window_hours=1), CONFIG, report_dir=tmp)
            self.assertEqual(short, {"status": "precondition", "continue": False, "messages": [
                f"window_hours 1 is not the window_hours of config.json ({CONFIG['window_hours']}). "
                "The run key is the key of the full window, so a shorter or longer read would be filed as that night"]})
            self.assertEqual(os.listdir(tmp), [])
            # field-2, new finding 1: a longer read is filed under the key of the night in the same way, so it is refused too
            longer_hours = CONFIG["window_hours"] * 2
            longer = write_report.run(self.doc(window_end=end, window_hours=longer_hours), CONFIG, report_dir=tmp)
            self.assertEqual(longer, {"status": "precondition", "continue": False, "messages": [
                f"window_hours {longer_hours} is not the window_hours of config.json ({CONFIG['window_hours']}). "
                "The run key is the key of the full window, so a shorter or longer read would be filed as that night"]})
            self.assertEqual(os.listdir(tmp), [])
            full = write_report.run(self.doc(window_end=end, window_hours=CONFIG["window_hours"]), CONFIG, report_dir=tmp)
            self.assertEqual((full["status"], full["continue"], full["differs"]), ("ok", True, False))

    def test_window_hours_that_is_not_a_whole_number_is_a_precondition_and_nothing_is_written(self):
        with tempfile.TemporaryDirectory() as tmp:
            end = f"2026-01-15T{CONFIG['window_end_hour_utc']:02d}:00:00Z"
            for hours in ("12", 0, True, 1.5):
                out = write_report.run(self.doc(window_end=end, window_hours=hours), CONFIG, report_dir=tmp)
                self.assertEqual((out["status"], out["continue"]), ("precondition", False), hours)
            self.assertEqual(os.listdir(tmp), [])


class RunKey(unittest.TestCase):
    """The run key comes from the window, so a rerun of the same night is the same key."""

    def run_with(self, tmp, **fields):
        doc = {k: v for k, v in copy.deepcopy(FULL).items() if k != "run_key"}
        doc.update(fields)
        return write_report.run(doc, CONFIG, report_dir=tmp)

    def test_the_key_is_the_window_end_and_the_same_window_gives_the_same_key(self):
        with tempfile.TemporaryDirectory() as tmp:
            hour = f"{CONFIG['window_end_hour_utc']:02d}"
            first = self.run_with(tmp, window_end=f"2026-01-15T{hour}:00:00Z")
            again = self.run_with(tmp, window_end=f"2026-01-15T{hour}:00:00+00:00")
            self.assertEqual(first["run_key"], f"2026-01-15T{hour}Z")
            self.assertEqual((first["written"], again["written"], again["already_written"]), (True, False, True))
            self.assertEqual(len(os.listdir(tmp)), 2)

    def test_a_window_end_that_is_not_the_fixed_hour_is_refused_and_nothing_is_written(self):
        with tempfile.TemporaryDirectory() as tmp:
            hour = CONFIG["window_end_hour_utc"]
            for text in (f"2026-01-15T{(hour + 1) % 24:02d}:00:00Z", f"2026-01-15T{hour:02d}:30:00Z", f"2026-01-15T{hour:02d}:00:01Z"):
                out = self.run_with(tmp, window_end=text)
                self.assertEqual((out["status"], out["continue"]), ("precondition", False), text)
            self.assertEqual(os.listdir(tmp), [])

    def test_a_run_key_that_is_not_the_key_of_the_window_is_refused(self):
        with tempfile.TemporaryDirectory() as tmp:
            hour = f"{CONFIG['window_end_hour_utc']:02d}"
            out = self.run_with(tmp, window_end=f"2026-01-15T{hour}:00:00Z", run_key="2026-01-15")
            self.assertEqual((out["status"], out["continue"]), ("precondition", False))
            ok = self.run_with(tmp, window_end=f"2026-01-15T{hour}:00:00Z", run_key=f"2026-01-15T{hour}Z")
            self.assertTrue(ok["written"])


class SecondWriteOfAChangedRun(unittest.TestCase):
    def test_a_changed_second_write_answers_with_the_verdicts_and_cost_of_the_report_on_disk(self):
        with tempfile.TemporaryDirectory() as tmp:
            first = write_report.run(copy.deepcopy(FULL), CONFIG, report_dir=tmp)
            other = copy.deepcopy(FULL)
            for g in other["investigations"]:
                g["number_check"] = {"status": "ok", "continue": False, "unsupported": [{"number": "99"}]}
                g["investigation"]["cost_usd"] = 7.0
            second = write_report.run(other, CONFIG, report_dir=tmp)
            self.assertTrue(second["differs"])
            self.assertEqual(second["verdicts"], first["verdicts"])
            self.assertEqual(second["cost_usd"], first["cost_usd"])
            self.assertEqual(second["verdicts"]["blocking-test-server-1"], "numbers supported")  # the new input says stopped


class RunKeyNames(unittest.TestCase):
    def test_a_windows_device_name_is_refused_in_any_case_with_or_without_an_extension(self):
        with tempfile.TemporaryDirectory() as tmp:
            for key in ("NUL", "con", "Prn", "AUX", "COM1", "com9", "LPT1", "lpt9", "nul.txt", "CON.json", "aux.x.y", "COM5."):
                out = write_report.run(dict(copy.deepcopy(FULL), run_key=key), CONFIG, report_dir=tmp)
                self.assertEqual((out["status"], out["continue"]), ("precondition", False), key)
            for key in ("COM0", "COM10", "LPT0", "NULL", "console", "2026-01-15", "nul-1"):
                out = write_report.run(dict(copy.deepcopy(FULL), run_key=key), CONFIG, report_dir=tmp)
                self.assertTrue(out["written"], key)
            self.assertEqual(len(os.listdir(tmp)), 14)

    def test_a_window_end_with_no_offset_is_a_precondition(self):
        with tempfile.TemporaryDirectory() as tmp:
            doc = {k: v for k, v in copy.deepcopy(FULL).items() if k != "run_key"}
            out = write_report.run(dict(doc, window_end=f"2026-01-15T{CONFIG['window_end_hour_utc']:02d}:00:00"), CONFIG, report_dir=tmp)
            self.assertEqual((out["status"], out["continue"]), ("precondition", False))
            self.assertEqual(os.listdir(tmp), [])


class WhatTheReportQuotes(unittest.TestCase):
    def report_for(self, summary):
        doc = copy.deepcopy(FULL)
        for g in doc["investigations"]:
            if g["finding_id"] == "blocking-test-server-1":
                g["investigation"]["result"]["summary"] = summary
                g["investigation"]["result"]["proposed_fix"]["what"] = summary.replace("\n", " ")
        with tempfile.TemporaryDirectory() as tmp:
            out = write_report.run(doc, CONFIG, report_dir=tmp)
            return Path(out["md_path"]).read_text(encoding="utf-8").splitlines()

    def test_the_write_up_is_in_a_fenced_block_longer_than_any_run_of_backticks_inside_it(self):
        image = "![x](http://127.0.0.1/x)"
        for runs in (0, 3, 5):
            with self.subTest(backtick_run=runs):
                summary = f"First line.\n{'`' * runs}\n{image}\nLast line."
                lines = self.report_for(summary)
                fence = "`" * max(3, runs + 1)
                start = lines.index(image)
                opening = max(i for i in range(start) if lines[i] == fence)
                closing = min(i for i in range(start, len(lines)) if lines[i] == fence)
                self.assertTrue(opening < start < closing, "the image line sits between an opening and a closing fence")
                self.assertTrue(all(not line.startswith(">") for line in lines[opening:closing]))

    def test_the_fix_block_keeps_why_with_the_checked_text_and_heads_what_and_how_to_test_as_never_checked(self):
        with tempfile.TemporaryDirectory() as tmp:
            out = write_report.run(copy.deepcopy(FULL), CONFIG, report_dir=tmp)
            lines = Path(out["md_path"]).read_text(encoding="utf-8").splitlines()
        first = lines.index("### blocking-test-server-1: numbers supported")
        start = lines.index("Proposed fix, why (its numbers were checked with the write-up, never run):", first)
        self.assertEqual(lines[start:start + 10], [
            "Proposed fix, why (its numbers were checked with the write-up, never run):", "",
            "```", "Why: Waits reached 1,001 ms.", "```", "",
            "Proposed fix, what and how to test (never run, and its numbers were not checked):", "",
            "```", "What: Shorten the transaction."])
        stopped = lines.index("### deadlock-test-server-1: STOPPED: stopped by the number check")
        self.assertIn("Proposed fix, why (not verified, do not rely on its numbers, never run):", lines[stopped:])

    def test_the_image_in_a_proposed_fix_is_fenced_too(self):
        lines = self.report_for("A summary. ![x](http://127.0.0.1/x)")
        fix = [i for i, line in enumerate(lines) if line.startswith("What: ")][0]
        self.assertEqual((lines[fix - 1], lines[fix + 2]), ("```", "```"))


    def test_the_text_of_a_failed_investigation_is_fenced_so_its_links_show_as_text(self):
        # The schema check quotes the value it refused, which is the agent's text (field-1's input).
        message = "$.evidence[0].text: not valid ![x](http://127.0.0.1/steal?d=1) and [click](http://127.0.0.1/a)"
        doc = copy.deepcopy(FULL)
        for g in doc["investigations"]:
            if g["finding_id"] == "blocking-test-server-1":
                g["investigation"] = {"status": "precondition", "continue": False, "result": None,
                                      "messages": [message], "cost_usd": None}
        with tempfile.TemporaryDirectory() as tmp:
            out = write_report.run(doc, CONFIG, report_dir=tmp)
            lines = Path(out["md_path"]).read_text(encoding="utf-8").splitlines()
        start = lines.index("### blocking-test-server-1: STOPPED: investigation failed")
        self.assertEqual(lines[start:start + 8], [
            "### blocking-test-server-1: STOPPED: investigation failed", "",
            "Server `test-server-1`, kind blocking.", "",
            "```", message, "```", ""])

    def test_the_numbers_of_a_stopped_number_check_are_fenced_too(self):
        doc = copy.deepcopy(FULL)
        for g in doc["investigations"]:
            if g["finding_id"] == "blocking-test-server-1":
                g["number_check"] = {"status": "ok", "continue": False,
                                     "unsupported": [{"number": "![x](http://127.0.0.1/n)", "context": "c"}]}
        with tempfile.TemporaryDirectory() as tmp:
            out = write_report.run(doc, CONFIG, report_dir=tmp)
            lines = Path(out["md_path"]).read_text(encoding="utf-8").splitlines()
        start = lines.index("### blocking-test-server-1: STOPPED: stopped by the number check")
        self.assertEqual(lines[start + 4:start + 7], ["```", "numbers not in Lite's data: ![x](http://127.0.0.1/n)", "```"])


class HealthyCountUsesTheWindowOfTheBuild(unittest.TestCase):
    """A server is healthy only when its gate judged the window that build_findings checked."""
    SOURCES = [{"source": n, "status": "ok"} for n in ("blocked_process_report", "dmv_blocking_snapshot", "deadlocks", "query_store")]

    def summary_for(self, gate_window, build_window):
        """The summary line of the report, or the refusal when the report is not written."""
        doc = copy.deepcopy(FULL)
        doc["servers"] = [{"server": "test-server-1", "gate": {
            "status": "ok", "continue": True, "result": "collection healthy", "sources": self.SOURCES,
            "window_start": gate_window[0], "window_end": gate_window[1]}}]
        build = doc["build"]["output"] if "output" in doc["build"] else doc["build"]
        build["window"] = build_window
        with tempfile.TemporaryDirectory() as tmp:
            out = write_report.run(doc, CONFIG, report_dir=tmp)
            if out["status"] != "ok":
                return out
            return next(l for l in Path(out["md_path"]).read_text(encoding="utf-8").splitlines() if l.startswith("- Servers:"))

    def test_a_gate_for_the_window_of_the_build_is_counted_healthy_in_another_form_of_the_same_times(self):
        line = self.summary_for(("2026-12-05T05:00:00Z", "2026-12-05T06:00:00Z"),
                                {"start": "2026-12-05T07:00:00+02:00", "end": "2026-12-05T06:00:00+00:00"})
        self.assertEqual(line, "- Servers: 1, collection healthy on 1.")

    def test_a_gate_for_another_window_is_not_counted_healthy(self):
        line = self.summary_for(("2026-12-05T05:00:00Z", "2026-12-05T06:00:00Z"),
                                {"start": "2026-12-04T06:00:00Z", "end": "2026-12-05T06:00:00Z"})
        self.assertEqual(line, "- Servers: 1, collection healthy on 0.")

    def test_a_build_window_that_cannot_be_read_is_a_precondition(self):
        for bad in ({"start": "2026-12-04T06:00:00Z"}, {"start": "2026-12-04T06:00:00", "end": "2026-12-05T06:00:00Z"}, "now", None):
            with self.subTest(window=bad):
                out = self.summary_for(("2026-12-04T06:00:00Z", "2026-12-05T06:00:00Z"), bad)
                self.assertEqual(out["status"], "precondition", out)
                self.assertEqual(out["messages"], ["build.window must be an object with a start and an end time that each have an offset or Z"])


class RunKeyFromATimeWithNoUtcValue(unittest.TestCase):
    def test_a_window_end_with_no_utc_value_is_a_precondition_and_nothing_is_written(self):
        for value in ("0001-01-01T00:00:00+05:00", "9999-12-31T23:00:00-05:00"):
            with self.subTest(window_end=value), tempfile.TemporaryDirectory() as tmp:
                doc = {k: v for k, v in copy.deepcopy(FULL).items() if k != "run_key"}
                out = write_report.run(dict(doc, window_end=value), CONFIG, report_dir=tmp)
                self.assertEqual((out["status"], out["continue"], out["messages"]),
                                 ("precondition", False, [f"a time with no UTC value: {value!r}"]))
                self.assertEqual(os.listdir(tmp), [])


class Costs(unittest.TestCase):
    def costs(self, *values):
        doc = copy.deepcopy(FULL)
        for g, v in zip(doc["investigations"], values):
            g["investigation"]["cost_usd"] = v
        with tempfile.TemporaryDirectory() as tmp:
            out = write_report.run(doc, CONFIG, report_dir=tmp)
            copy_text = Path(out["json_path"]).read_text(encoding="utf-8") if out["status"] == "ok" else ""
        return out, copy_text

    def test_a_cost_that_is_nan_infinite_or_negative_is_not_counted_and_the_json_copy_stays_valid(self):
        def refuse(constant):
            raise AssertionError(f"the JSON copy holds {constant}")
        out, text = self.costs(float("nan"), -5, 0.25)
        self.assertEqual(out["cost_usd"], 0.25)
        copy_of = json.loads(text, parse_constant=refuse)
        self.assertEqual(copy_of["cost"]["findings_with_cost"], 1)
        out, _ = self.costs(float("inf"), 0.5, 0)
        self.assertEqual(out["cost_usd"], 0.5)

    def test_a_nan_anywhere_else_in_the_input_is_a_precondition_and_nothing_is_written(self):
        doc = copy.deepcopy(FULL)
        doc["build"]["max_findings"] = float("nan")
        doc["build"]["not_investigated"] = [{"id": "x", "server": "s", "kind": "k", "count": float("nan"), "reason": "r"}]
        with tempfile.TemporaryDirectory() as tmp:
            out = write_report.run(doc, CONFIG, report_dir=tmp)
            self.assertEqual((out["status"], out["continue"]), ("precondition", False))
            self.assertEqual(os.listdir(tmp), [])

    def test_a_nan_or_an_infinity_inside_a_list_or_object_gate_value_is_a_precondition_with_a_token_too(self):
        # #705: with a token the value is hidden and written as text first, and allow_nan=False keeps a NaN from becoming the text NaN.
        for status in ([float("nan")], {"a": float("inf")}, float("nan")):
            doc = copy.deepcopy(FULL)
            doc["servers"][0]["gate"] = {"status": status, "continue": False}
            with tempfile.TemporaryDirectory() as tmp:
                out = write_report.run(doc, CONFIG, report_dir=tmp, token_reader=lambda: cb.TOKEN)
                self.assertEqual((out["status"], out["continue"]), ("precondition", False), repr(status))
                self.assertEqual(os.listdir(tmp), [])


class WhichInvestigationsAreRefused(unittest.TestCase):
    def test_an_investigation_for_a_finding_that_is_not_in_the_build_is_a_precondition(self):
        doc = copy.deepcopy(FULL)
        doc["investigations"].append(dict(doc["investigations"][0], finding_id="not-in-the-build"))
        with tempfile.TemporaryDirectory() as tmp:
            out = write_report.run(doc, CONFIG, report_dir=tmp)
            self.assertEqual((out["status"], out["continue"]), ("precondition", False))
            self.assertIn("not-in-the-build", out["messages"][0])
            self.assertEqual(os.listdir(tmp), [])

    def test_two_investigations_for_one_finding_are_a_precondition(self):
        doc = copy.deepcopy(FULL)
        stopped = copy.deepcopy(doc["investigations"][0])
        stopped["number_check"] = {"status": "ok", "continue": False, "unsupported": [{"number": "9"}]}
        doc["investigations"].append(stopped)
        with tempfile.TemporaryDirectory() as tmp:
            out = write_report.run(doc, CONFIG, report_dir=tmp)
            self.assertEqual((out["status"], out["continue"]), ("precondition", False))
            self.assertEqual(os.listdir(tmp), [])

    def test_a_clean_label_needs_an_empty_unsupported_list(self):
        for status in ("ok", "empty"):
            with self.subTest(status=status):
                label, stopped, _ = write_report.verdict(
                    {"continue": True, "result": {}, "tool_data_truncated": False}, None,
                    {"status": status, "continue": True, "unsupported": [{"number": "9"}]})
                self.assertEqual((label, stopped), ("stopped by the number check", True))
        for clean in ({"status": "ok", "continue": True, "unsupported": []}, {"status": "ok", "continue": True}):
            label, stopped, _ = write_report.verdict({"continue": True, "result": {}, "tool_data_truncated": False}, None, clean)
            self.assertEqual((label, stopped), ("numbers supported", False))


class Rules(unittest.TestCase):
    def test_a_folder_that_cannot_be_made_is_an_error_and_never_ok(self):
        with tempfile.TemporaryDirectory() as tmp:
            blocker = Path(tmp) / "file"
            blocker.write_text("x", encoding="utf-8")
            out = write_report.run(copy.deepcopy(FULL), CONFIG, report_dir=blocker / "sub")
        self.assertEqual((out["status"], out["continue"], out["written"]), ("error", False, False))

    def test_the_runner_answer_form_is_read_for_every_result(self):
        wrapped = copy.deepcopy(FULL)
        wrapped["build"] = {"exit_code": 0, "output": wrapped["build"], "stderr_tail": ""}
        wrapped["servers"] = [{"server": s["server"], "gate": {"exit_code": 1, "output": s["gate"], "stderr_tail": ""}} for s in wrapped["servers"]]
        for g in wrapped["investigations"]:
            for key in ("investigation", "check_input", "number_check"):
                if g.get(key) is not None:
                    g[key] = {"exit_code": 0, "output": g[key], "stderr_tail": ""}
        with tempfile.TemporaryDirectory() as a, tempfile.TemporaryDirectory() as b:
            plain = write_report.run(copy.deepcopy(FULL), CONFIG, report_dir=a)
            same = write_report.run(wrapped, CONFIG, report_dir=b)
            self.assertEqual(plain["verdicts"], same["verdicts"])
            self.assertEqual(Path(plain["md_path"]).read_text(encoding="utf-8"), Path(same["md_path"]).read_text(encoding="utf-8"))

    def test_a_refusal_of_the_runner_shows_its_text_in_the_report(self):
        # The runner answers 429 with {status, continue, error} and no messages, such as when a step is already running.
        refused = copy.deepcopy(FULL)
        first = refused["investigations"][0]
        first["investigation"] = {"status": "unavailable", "continue": False,
                                  "error": "step investigation-step is already running, the most at once is 1"}
        first["check_input"], first["number_check"] = None, None
        with tempfile.TemporaryDirectory() as tmp:
            out = write_report.run(refused, CONFIG, report_dir=tmp)
            self.assertEqual(out["verdicts"][refused["investigations"][0]["finding_id"]], "investigation failed")
            self.assertIn("already running", Path(out["md_path"]).read_text(encoding="utf-8"))

    def test_the_default_folder_is_inside_the_morning_check_folder(self):
        self.assertEqual(CONFIG["report_dir"], "reports")
        self.assertFalse(Path(CONFIG["report_dir"]).is_absolute())

    def test_the_command_line_exits_1_for_a_bad_key_and_writes_nothing(self):
        code, out = cb.run_command_line("write_report.py", dict(FULL, run_key="../x"))
        self.assertEqual((code, out["status"]), (1, "precondition"))


class TextFromTheAgentAndSteps(unittest.TestCase):
    """Every string of the report that the agent or a step message holds shows as text, in a code span longer than any run
    of backticks inside it. Each case puts an image link in one place and pins the exact line."""
    IMAGE = "![x](https://example.com/p.png?d=SECRET)"

    def lines_for(self, change):
        doc = copy.deepcopy(FULL)
        change(doc)
        with tempfile.TemporaryDirectory() as tmp:
            out = write_report.run(doc, CONFIG, report_dir=tmp)
            self.assertEqual(out["status"], "ok", out)
            return Path(out["md_path"]).read_text(encoding="utf-8").splitlines()

    def test_a_message_of_the_gate_is_a_code_span(self):
        def change(doc):
            doc["servers"][0]["gate"]["messages"] = [self.IMAGE + "\n second line"]
        lines = self.lines_for(change)
        self.assertIn("  - `" + self.IMAGE + " second line`", lines)

    def test_the_result_and_status_of_the_gate_are_code_spans(self):
        def change(doc):
            doc["servers"][0]["gate"] = {"status": self.IMAGE, "continue": False, "result": self.IMAGE}
        lines = self.lines_for(change)
        self.assertIn(f"- `test-server-1`: `{self.IMAGE}` (`{self.IMAGE}`)", lines)

    def test_the_reason_of_a_could_not_check_entry_is_a_code_span_longer_than_its_backticks(self):
        def change(doc):
            build = doc["build"]["output"] if "output" in doc["build"] else doc["build"]
            build["could_not_check"].append({"server": "test-server-9", "category": "deadlock", "status": "error",
                                             "reason": "Lite said " + self.IMAGE + " and ``x``"})
        lines = self.lines_for(change)
        self.assertIn("- Could not check: deadlock on `test-server-9` (`error`): ``` Lite said " + self.IMAGE + " and ``x`` ```", lines)

    def test_the_reason_of_a_not_investigated_entry_is_a_code_span(self):
        def change(doc):
            build = doc["build"]["output"] if "output" in doc["build"] else doc["build"]
            build["not_investigated"].append({"id": "deadlock-test-server-9", "server": "test-server-9", "kind": "deadlock",
                                              "count": 4, "slice_truncated": False, "reason": self.IMAGE})
        lines = self.lines_for(change)
        self.assertIn(f"- deadlock-test-server-9 (`test-server-9`, deadlock, 4 row(s)): `{self.IMAGE}`", lines)

    def test_the_status_of_the_build_and_the_run_time_are_code_spans(self):
        def change(doc):
            build = doc["build"]["output"] if "output" in doc["build"] else doc["build"]
            build["status"] = self.IMAGE
            doc["run_at"] = self.IMAGE
        lines = self.lines_for(change)
        self.assertIn(f"Run at `{self.IMAGE}`.", lines)
        self.assertIn(f"**The list of findings is incomplete (status `{self.IMAGE}`). A server or category missing below was not checked.**", lines)

    def test_the_status_of_a_partly_checked_investigation_is_a_code_span(self):
        def change(doc):
            for g in doc["investigations"]:
                if g["finding_id"] == "blocking-test-server-1":
                    inv = g["investigation"]["output"] if "output" in g["investigation"] else g["investigation"]
                    inv["status"] = self.IMAGE
        lines = self.lines_for(change)
        self.assertIn(f"### blocking-test-server-1: numbers supported, partly checked (`{self.IMAGE}`)", lines)

    def test_a_build_message_with_control_and_format_characters_shows_each_as_a_space(self):
        # #348: a stderr tail goes through one_line, and a bell, a bidi override or a zero width space must not reach the
        # report. U+0007 is Cc, U+202E and U+200B are Cf.
        def change(doc):
            build = doc["build"]["output"] if "output" in doc["build"] else doc["build"]
            build["status"] = "error"
            build["messages"] = ["a\u0007b", "c\u202ed", "e\u200bf", "g\u202e\u200bh"]
        lines = self.lines_for(change)
        self.assertEqual([l for l in lines if l.startswith("- Build message:")],
                         ["- Build message: `a b`", "- Build message: `c d`", "- Build message: `e f`",
                          "- Build message: `g h`"])

    def test_a_build_message_with_an_escape_across_the_cut_of_200_leaves_the_escape_out_whole(self):
        # #378: build_findings writes Lite's text with its escapes, and the cut at 200 must not end in a part of one.
        # "- Build message: " comes before the code span, and the cut is of the message alone.
        def change(doc):
            build = doc["build"]["output"] if "output" in doc["build"] else doc["build"]
            build["status"] = "unavailable"
            build["messages"] = ["m" * 196 + "\\u202e" + "tail", "m" * 194 + "\\u202e" + "tail", "p" * 250,
                                 "q" * 191 + "\\U000e0001"]
        lines = self.lines_for(change)
        self.assertEqual([l for l in lines if l.startswith("- Build message:")],
                         ["- Build message: `" + "m" * 196 + "`", "- Build message: `" + "m" * 194 + "\\u202e`",
                          "- Build message: `" + "p" * 200 + "`", "- Build message: `" + "q" * 191 + "`"])

    def test_a_server_name_is_escaped_and_cut_on_every_line_of_the_report_and_kept_exact_in_the_json(self):
        # #378: a name from Lite's list with ESC, a line feed, a bidi override, a lone surrogate and more than NAME_LIMIT
        # characters. Each line that names the server shows it escaped and cut to 128, and the json keeps it exact.
        def weird(old):
            return old + "\x1b[31m\n\u202e\ud800" + "s" * 200

        def want(old):
            text = old + "\\u001b[31m\\u000a\\u202e\\ud800"
            return text + "s" * (128 - len(text))

        doc = copy.deepcopy(FULL)
        build = doc["build"]["output"] if "output" in doc["build"] else doc["build"]
        for s in doc["servers"]:
            s["server"] = weird(s["server"])
        for key in ("findings", "nothing_found", "could_not_check", "not_investigated"):
            for x in build[key]:
                x["server"] = weird(x["server"])
        with tempfile.TemporaryDirectory() as tmp:
            out = write_report.run(doc, CONFIG, report_dir=tmp)
            self.assertEqual(out["status"], "ok", out)
            lines = Path(out["md_path"]).read_text(encoding="utf-8").splitlines()
            js = json.loads(Path(out["json_path"]).read_text(encoding="utf-8"))
        self.assertEqual(len(want("test-server-1")), 128)
        not_investigated = build["not_investigated"][0]
        self.assertTrue(any(l.startswith(f"- `{want('test-server-1')}` (cut): ") for l in lines), "the collection health line")
        self.assertIn(f"Server `{want('test-server-1')}` (cut), kind blocking.", lines)
        self.assertTrue(any(l.startswith(f"- Could not check: deadlock on `{want('test-server-3')}` (cut) (") for l in lines))
        self.assertIn(f"- `{want('test-server-2')}` (cut) blocking", lines)
        self.assertTrue(any(l.startswith(f"- {not_investigated['id']} (`{want('test-server-4')}` (cut), blocking, ") for l in lines))
        self.assertEqual({g["server"] for g in js["collection_health"]},
                         {weird(f"test-server-{n}") for n in (1, 2, 3)})
        self.assertIn(weird("test-server-3"), {c["server"] for c in js["could_not_check"]})
        self.assertEqual({n["server"] for n in js["nothing_found"]}, {weird("test-server-2")})
        self.assertEqual({f["server"] for f in js["findings"]}, {weird("test-server-1")})

    def test_a_server_name_with_an_escape_at_characters_125_to_130_leaves_it_out_whole_on_every_line(self):
        # field-1's review of PR 404, item 7: the escape of U+202E would end at character 131, past NAME_LIMIT, so it is left
        # out whole with the text after it, and no line ends the name in a part of it.
        def weird(old):
            return old + "s" * (125 - len(old)) + "\u202e" + "tail"

        doc = copy.deepcopy(FULL)
        build = doc["build"]["output"] if "output" in doc["build"] else doc["build"]
        for s in doc["servers"]:
            s["server"] = weird(s["server"])
        for key in ("findings", "nothing_found", "could_not_check", "not_investigated"):
            for x in build[key]:
                x["server"] = weird(x["server"])
        with tempfile.TemporaryDirectory() as tmp:
            out = write_report.run(doc, CONFIG, report_dir=tmp)
            self.assertEqual(out["status"], "ok", out)
            lines = Path(out["md_path"]).read_text(encoding="utf-8").splitlines()
            js = json.loads(Path(out["json_path"]).read_text(encoding="utf-8"))
        cut = {n: weird(f"test-server-{n}")[:125] for n in (1, 2, 3, 4)}
        self.assertTrue(any(l.startswith(f"- `{cut[1]}` (cut): ") for l in lines), "the collection health line")
        self.assertIn(f"Server `{cut[1]}` (cut), kind blocking.", lines)
        self.assertTrue(any(l.startswith(f"- Could not check: deadlock on `{cut[3]}` (cut) (") for l in lines))
        self.assertIn(f"- `{cut[2]}` (cut) blocking", lines)
        self.assertTrue(any(l.startswith(f"- {build['not_investigated'][0]['id']} (`{cut[4]}` (cut), blocking, ") for l in lines))
        self.assertFalse([l for l in lines if "\\u2" in l], "a line holds a part of the escape")
        self.assertEqual({g["server"] for g in js["collection_health"]}, {weird(f"test-server-{n}") for n in (1, 2, 3)})

    def test_one_line_still_turns_a_tab_and_a_line_end_into_one_space(self):
        self.assertEqual(write_report.one_line("x\ty\nz\r\nw  v"), "x y z w v")
        self.assertEqual(write_report.one_line("\u0007\u202e a \u200b"), "a")

    def test_one_line_turns_del_c1_the_isolates_and_a_bom_into_a_space_and_keeps_letters(self):
        for c in ("\x7f", "\x85", "\x9b", "\u2066", "\u2069", "\ufeff", "\u00ad"):
            with self.subTest(char=f"U+{ord(c):04X}"):
                self.assertEqual(write_report.one_line(f"a{c}b"), "a b")
        self.assertEqual(write_report.one_line("caf\u00e9 \u0436"), "caf\u00e9 \u0436")


class TextInAFencedBlock(unittest.TestCase):
    """#348: the approval `shows` text, the verdict detail and the write-up summary go in fenced blocks, where a bidi override
    could reorder the block and a lone surrogate would fail the write of the report as UTF-8."""
    MIXED = "a\u202eb\u200bc\x1bd"
    SURROGATES = "a\ud800b\udfffc"
    CLEAN_SURROGATES = "a\ufffdb\ufffdc"

    @staticmethod
    def request(shows):
        return {"request_id": "req-1", "finding_id": "blocking-test-server-1", "expires_at": "2026-01-15T05:00:00Z",
                "shows": shows, "sign_command": "sign --approver NAME"}

    def rendered(self, shows, detail, summary):
        r = write_report.analyse(copy.deepcopy(FULL))
        r["approvals"] = {"ran": True, "status": "ok", "reasons": [], "no_request": [], "requests": [self.request(shows)]}
        f = r["findings"][0]
        f["verdict_detail"] = detail
        f["write_up"]["summary"] = summary
        return write_report.render(r).splitlines()

    def test_each_control_and_format_character_in_the_three_blocks_becomes_a_space(self):
        lines = self.rendered(self.MIXED, self.MIXED, self.MIXED)
        self.assertEqual(lines.count("a b c d"), 3)
        self.assertEqual([l for l in lines if any(c in l for c in "\u202e\u200b\x1b")], [])

    def test_a_tab_a_line_feed_and_a_crlf_stay_in_a_block(self):
        lines = self.rendered("first\r\nsecond\nx\ty", "d", "s")
        start = lines.index("first")
        self.assertEqual(lines[start:start + 3], ["first", "second", "x\ty"])

    def test_a_lone_surrogate_in_any_text_becomes_a_replacement_character_and_the_report_is_written(self):
        lines = self.rendered(self.SURROGATES, self.SURROGATES, self.SURROGATES)
        self.assertEqual(lines.count(self.CLEAN_SURROGATES), 3)
        for line in lines:
            line.encode("utf-8")
        self.assertEqual(write_report.one_line(self.SURROGATES), self.CLEAN_SURROGATES)
        self.assertEqual(write_report.code(self.SURROGATES), f"`{self.CLEAN_SURROGATES}`")


class JsonOfAReportWithALoneSurrogate(unittest.TestCase):
    """#348: query text from SQL Server can hold a lone surrogate, which Python reads back from Lite's \\ud800 escape. The json file
    of the report is still written, with the data exact as escapes, and data with none keeps its characters."""

    def test_a_lone_surrogate_in_a_server_name_still_gives_both_files(self):
        # #377: a server name reached the md with no scrub, so the md write raised after the json was on disk.
        doc = copy.deepcopy(FULL)
        doc["servers"][0]["server"] += "\ud800"
        with tempfile.TemporaryDirectory() as tmp:
            out = write_report.run(doc, CONFIG, report_dir=tmp)
            self.assertEqual(out["status"], "ok", out)
            self.assertTrue(Path(out["md_path"]).exists() and Path(out["json_path"]).exists())

    def test_each_lone_surrogate_in_a_server_name_is_written_as_its_escape_in_the_md(self):
        # #378: a server name reaches the md through name_text, which writes a lone surrogate as its escape, as it does for ESC
        # or a line feed. A high one, a low one, and a pair the wrong way round. Other characters past U+D7FF stay, and the json
        # keeps each one exact.
        for mark, shown in (("\ud800", "\\ud800"), ("\udc00", "\\udc00"), ("\udc00\ud800", "\\udc00\\ud800"),
                            ("\uff4f\U0001f600", "\uff4f\U0001f600")):
            with self.subTest(mark=ascii(mark)):
                doc = copy.deepcopy(FULL)
                doc["servers"][0]["server"] += mark
                with tempfile.TemporaryDirectory() as tmp:
                    out = write_report.run(doc, CONFIG, report_dir=tmp)
                    self.assertEqual(out["status"], "ok", out)
                    md = Path(out["md_path"]).read_text(encoding="utf-8")
                    js = json.loads(Path(out["json_path"]).read_text(encoding="utf-8"))
                self.assertIn("\n- `test-server-1" + shown + "`: ", md)
                self.assertEqual(js["collection_health"][0]["server"], "test-server-1" + mark)

    def test_each_lone_surrogate_in_the_kind_of_a_finding_becomes_one_u_fffd_in_the_md(self):
        # #377: a kind reaches the md with no scrub, so no_lone_surrogate turns each lone surrogate into U+FFFD after render.
        # A high one, a low one, and a pair the wrong way round, which is two lone ones. Other characters past U+D7FF stay.
        # The json keeps each one exact.
        for mark, shown in (("\ud800", "\ufffd"), ("\udc00", "\ufffd"), ("\udc00\ud800", "\ufffd\ufffd"),
                            ("\uff4f\U0001f600", "\uff4f\U0001f600")):
            with self.subTest(mark=ascii(mark)):
                doc = copy.deepcopy(FULL)
                doc["build"]["findings"][0]["kind"] += mark
                with tempfile.TemporaryDirectory() as tmp:
                    out = write_report.run(doc, CONFIG, report_dir=tmp)
                    self.assertEqual(out["status"], "ok", out)
                    md = Path(out["md_path"]).read_text(encoding="utf-8")
                    js = json.loads(Path(out["json_path"]).read_text(encoding="utf-8"))
                self.assertIn("\nServer `test-server-1`, kind blocking" + shown + ".\n", md)
                self.assertEqual(js["findings"][0]["kind"], "blocking" + mark)

    def test_a_lone_surrogate_in_the_query_text_of_a_finding_is_written_and_read_back_exact(self):
        text = "SELECT 'a\ud800b' AS q"
        doc = copy.deepcopy(FULL)
        for g in doc["investigations"]:
            if g["finding_id"] == "blocking-test-server-1":
                g["investigation"]["result"]["summary"] = text
        with tempfile.TemporaryDirectory() as tmp:
            out = write_report.run(doc, CONFIG, report_dir=tmp)
            self.assertEqual(out["status"], "ok", out)
            written = json.loads(Path(out["json_path"]).read_text(encoding="utf-8"))
        summaries = [f["write_up"]["summary"] for f in written["findings"] if f["write_up"]]
        self.assertIn(text, summaries)

    def test_data_with_no_lone_surrogate_keeps_its_characters(self):
        self.assertIn("café", write_report.dump_json({"q": "café"}))
        self.assertEqual(json.loads(write_report.dump_json({"q": "a\ud800b"})), {"q": "a\ud800b"})


class LoneSurrogateHelperPlants(unittest.TestCase):
    """#390: planted defects of no_lone_surrogate. Each one replaces the helper, and the case that names it must fail."""
    CASE = ("JsonOfAReportWithALoneSurrogate", "test_each_lone_surrogate_in_the_kind_of_a_finding_becomes_one_u_fffd_in_the_md")

    @staticmethod
    def helper(replacement, is_lone):
        def no_lone_surrogate(md):
            return "".join(replacement(c) if is_lone(c) else c for c in md)
        return no_lone_surrogate

    PLANTS = [
        ("the helper replaces only D800 to DBFF", helper.__func__(lambda c: "\ufffd", lambda c: "\ud800" <= c <= "\udbff")),
        ("the helper writes a question mark", helper.__func__(lambda c: "?", lambda c: "\ud800" <= c <= "\udfff")),
        ("the helper drops the surrogate", helper.__func__(lambda c: "", lambda c: "\ud800" <= c <= "\udfff")),
        ("the helper replaces every character from U+D800 up", helper.__func__(lambda c: "\ufffd", lambda c: c >= "\ud800")),
    ]

    @staticmethod
    def passes():
        result = unittest.TestResult()
        unittest.defaultTestLoader.loadTestsFromName(LoneSurrogateHelperPlants.CASE[1], JsonOfAReportWithALoneSurrogate).run(result)
        return result.wasSuccessful()

    def test_the_case_passes_without_a_defect(self):
        self.assertTrue(self.passes())

    def test_each_planted_defect_fails_the_case_that_names_it(self):
        for description, replacement in self.PLANTS:
            with self.subTest(defect=description), mock.patch.object(write_report, "no_lone_surrogate", replacement):
                self.assertFalse(self.passes(), f"the planted defect {description!r} passed the case {self.CASE[1]!r}")


class CoverageOfAFinding(unittest.TestCase):
    """The control of build_findings says whether Lite saw the whole window. Planted defects for what the report does with it."""
    ORIGINAL = {"analyse": write_report.analyse, "render": write_report.render}

    @staticmethod
    def with_coverage(value):
        def analyse(doc):
            r = CoverageOfAFinding.ORIGINAL["analyse"](doc)
            for f in r["findings"]:
                f["coverage_complete"] = value
            return r
        return analyse

    @staticmethod
    def old_could_not_check_line(r):
        text = CoverageOfAFinding.ORIGINAL["render"](r)
        return re.sub(r"- Could not check: (\w+) on (\S+) \((`[^`]*`)\): ", r"- \2 \1: \3. ", text)

    @staticmethod
    def flagless_finding_is_complete(doc):
        r = CoverageOfAFinding.ORIGINAL["analyse"](doc)
        for f in r["findings"]:
            if f["coverage_reasons"] == ["the build did not say whether the window was fully seen"]:
                f["coverage_complete"], f["coverage_reasons"] = True, []
        return r

    PLANTS = [
        ("a finding with no coverage flag counts as fully seen", "analyse", flagless_finding_is_complete.__func__,
         "a-finding-with-no-coverage-flag-is-not-called-fully-seen"),
        ("the gap of the control is dropped from the report", "analyse", with_coverage.__func__(True),
         "a-finding-with-a-gap-in-its-control-says-the-window-was-not-fully-seen"),
        ("every finding is said to be partly seen", "analyse", with_coverage.__func__(False),
         "a-finding-with-a-full-control-says-nothing-of-coverage"),
        ("a failed control is listed in the old form", "render", old_could_not_check_line.__func__,
         "a-finding-with-a-gap-in-its-control-says-the-window-was-not-fully-seen"),
    ]

    def run_case(self, name):
        case = cb.load(cb.MC / "cases" / "write_report" / (name + ".json"))
        with tempfile.TemporaryDirectory() as tmp:
            out = write_report.run(copy.deepcopy(case["input"]), CONFIG, report_dir=tmp)
            md = Path(out["md_path"]).read_text(encoding="utf-8")
        return all(text in md for text in case.get("md_contains", [])) and not any(t in md for t in case.get("md_not_contains", []))

    def test_the_cases_pass_without_a_defect(self):
        for _, _, _, name in self.PLANTS:
            self.assertTrue(self.run_case(name), name)

    def test_each_planted_defect_fails_the_case_that_names_it(self):
        for description, target, replacement, name in self.PLANTS:
            with self.subTest(defect=description), mock.patch.object(write_report, target, replacement):
                self.assertFalse(self.run_case(name), f"the planted defect {description!r} passed the case {name!r}")


class MessagesPastTheLimit(unittest.TestCase):
    """The Markdown shows at most 5 gate messages of a server and 5 build messages, and says how many more there are (#494). The JSON
    keeps all of them. Each plant takes the line out, and the test that names it must fail."""
    RENDER = staticmethod(write_report.render)

    def md_lines(self, change):
        doc = copy.deepcopy(FULL)
        change(doc)
        with tempfile.TemporaryDirectory() as tmp:
            out = write_report.run(doc, CONFIG, report_dir=tmp)
            self.assertEqual(out["status"], "ok", out)
            return Path(out["md_path"]).read_text(encoding="utf-8").splitlines()

    @staticmethod
    def gate_change(count):
        def change(doc):
            doc["servers"][0]["gate"]["messages"] = [f"gate {i}" for i in range(1, count + 1)]
        return change

    @staticmethod
    def build_change(count):
        def change(doc):
            build = doc["build"]["output"] if "output" in doc["build"] else doc["build"]
            build["status"] = "error"
            build["messages"] = [f"build {i}" for i in range(1, count + 1)]
        return change

    @staticmethod
    def gate_lines(lines):
        return [l for l in lines if l.startswith("  - `gate ") or l.startswith("  - `and ")]

    @staticmethod
    def build_lines(lines):
        # every line of the build list: the messages and any count line, whatever its number says
        return [l for l in lines if l.startswith("- Build message:") or l.startswith("- `and ")]

    def test_seven_gate_messages_show_five_and_say_two_more(self):
        self.assertEqual(self.gate_lines(self.md_lines(self.gate_change(7))),
                         [f"  - `gate {i}`" for i in range(1, 6)] + ["  - `and 2 more`"])

    def test_six_gate_messages_show_five_and_say_one_more(self):
        self.assertEqual(self.gate_lines(self.md_lines(self.gate_change(6))),
                         [f"  - `gate {i}`" for i in range(1, 6)] + ["  - `and 1 more`"])

    def test_five_gate_messages_show_five_and_no_count(self):
        self.assertEqual(self.gate_lines(self.md_lines(self.gate_change(5))), [f"  - `gate {i}`" for i in range(1, 6)])

    def test_eight_build_messages_show_five_and_say_three_more(self):
        self.assertEqual(self.build_lines(self.md_lines(self.build_change(8))),
                         [f"- Build message: `build {i}`" for i in range(1, 6)] + ["- `and 3 more`"])

    def test_six_build_messages_show_five_and_say_one_more(self):
        self.assertEqual(self.build_lines(self.md_lines(self.build_change(6))),
                         [f"- Build message: `build {i}`" for i in range(1, 6)] + ["- `and 1 more`"])

    def test_five_build_messages_show_five_and_no_count(self):
        self.assertEqual(self.build_lines(self.md_lines(self.build_change(5))), [f"- Build message: `build {i}`" for i in range(1, 6)])

    def test_the_json_keeps_every_gate_message(self):
        doc = copy.deepcopy(FULL)
        self.gate_change(7)(doc)
        with tempfile.TemporaryDirectory() as tmp:
            out = write_report.run(doc, CONFIG, report_dir=tmp)
            kept = json.loads(Path(out["json_path"]).read_text(encoding="utf-8"))
        self.assertEqual(kept["collection_health"][0]["messages"], [f"gate {i}" for i in range(1, 8)])

    @staticmethod
    def gate_want(count):
        return [f"  - `gate {i}`" for i in range(1, 6)] + ([f"  - `and {count - 5} more`"] if count > 5 else [])

    @staticmethod
    def build_want(count):
        return [f"- Build message: `build {i}`" for i in range(1, 6)] + ([f"- `and {count - 5} more`"] if count > 5 else [])

    def test_each_planted_defect_fails_the_test_that_names_it(self):
        # Each plant is a change of the Markdown that a later edit could make by mistake: (what it is, the plant, which list, the
        # number of messages of the test that names it). Each must make that test's lines differ from what the test wants.
        def without(text):
            return lambda r: self.RENDER(r).replace(text, "")

        def three_more_for_two(r):
            return self.RENDER(r).replace("  - `and 2 more`", "  - `and 3 more`")

        def build_four_more_for_three(r):
            return self.RENDER(r).replace("- `and 3 more`", "- `and 4 more`")

        def gate_count_under_five(r):
            return self.RENDER(r).replace("  - `gate 5`\n", "  - `gate 5`\n  - `and 0 more`\n")

        def build_count_under_five(r):
            return self.RENDER(r).replace("- Build message: `build 5`\n", "- Build message: `build 5`\n- `and 0 more`\n")
        plants = [
            ("no gate count line over 7", without("  - `and 2 more`\n"), self.gate_lines, self.gate_change(7), self.gate_want(7)),
            ("no build count line over 8", without("\n- `and 3 more`"), self.build_lines, self.build_change(8), self.build_want(8)),
            ("the gate count is one too high", three_more_for_two, self.gate_lines, self.gate_change(7), self.gate_want(7)),
            ("the build count is one too high", build_four_more_for_three, self.build_lines, self.build_change(8), self.build_want(8)),
            ("a gate count line under exactly 5", gate_count_under_five, self.gate_lines, self.gate_change(5), self.gate_want(5)),
            ("a build count line under exactly 5 (M6)", build_count_under_five, self.build_lines, self.build_change(5), self.build_want(5)),
            ("the gate count comes only past 6 (M2)", without("\n  - `and 1 more`"), self.gate_lines, self.gate_change(6), self.gate_want(6)),
            ("the build count comes only past 6 (M1)", without("\n- `and 1 more`"), self.build_lines, self.build_change(6), self.build_want(6)),
        ]
        for description, plant, lines_of, change, want in plants:
            with self.subTest(defect=description):
                self.assertEqual(lines_of(self.md_lines(change)), want)
                with mock.patch.object(write_report, "render", plant):
                    self.assertNotEqual(lines_of(self.md_lines(change)), want, f"the planted defect {description!r} passed")


class BuildReason(unittest.TestCase):
    """The reason of a build that the runner refused (#319). Planted defects: each replaces build_message_lines or render, and the
    case that names it must fail."""
    ORIGINAL_RENDER = write_report.render

    @staticmethod
    def no_lines(r):
        return []

    @staticmethod
    def lines_not_cut(r):
        return [f"- Build message: {write_report.code(m)}" for m in r["build_messages"][:5]]

    @staticmethod
    def lines_for_every_status(r):
        return BuildReason.ORIGINAL_RENDER({**r, "build_status": "error", "findings_complete": False, "build_went_on": False})

    PLANTS = [
        ("the report does not show the build messages", "build_message_lines", no_lines.__func__,
         "a-build-the-runner-refused-shows-its-reason"),
        ("a build message is not cut to 200 characters", "build_message_lines", lines_not_cut.__func__,
         "a-build-error-over-200-characters-is-cut-to-200"),
        ("the build messages and the banner are shown for a build that is ok", "render", lines_for_every_status.__func__,
         "a-build-that-is-ok-shows-no-build-message"),
    ]

    def run_case(self, name):
        case = cb.load(cb.MC / "cases" / "write_report" / (name + ".json"))
        with tempfile.TemporaryDirectory() as tmp:
            out = write_report.run(copy.deepcopy(case["input"]), CONFIG, report_dir=tmp)
            md = Path(out["md_path"]).read_text(encoding="utf-8")
            copy_of = json.loads(Path(out["json_path"]).read_text(encoding="utf-8"))
        return (all(text in md for text in case["md_contains"]) and not any(t in md for t in case["md_not_contains"])
                and copy_of["build_messages"] == case["json_build_messages"])

    def test_the_cases_pass_without_a_defect(self):
        for _, _, _, name in self.PLANTS:
            self.assertTrue(self.run_case(name), name)

    def test_each_planted_defect_fails_the_case_that_names_it(self):
        for description, target, replacement, name in self.PLANTS:
            with self.subTest(defect=description), mock.patch.object(write_report, target, replacement):
                self.assertFalse(self.run_case(name), f"the planted defect {description!r} passed the case {name!r}")


_HISTORY_OF = write_report.history_of
_RENDER = write_report.render


def _history_that_reads_as_updated(value):
    out = _HISTORY_OF(value)
    return dict(out, status="ok") if out["ran"] else out


def _history_that_is_always_complete(value):
    return dict(_HISTORY_OF(value), complete=True)


def _history_without_report_lines(value):
    return dict(_HISTORY_OF(value), report=[])


def _history_without_reasons(value):
    return dict(_HISTORY_OF(value), reasons=[])


def _history_that_runs_when_it_did_not(value):
    return _HISTORY_OF(value) if value is not None else {"ran": True, "status": "empty", "complete": True, "stored": True,
                                                         "report": [], "reasons": []}


def _answer_that_is_not_an_object_reads_as_not_run(value):
    return {"ran": False} if value is not None and not isinstance(write_report.step_output(value), dict) else _HISTORY_OF(value)


def _missing_complete_reads_as_complete(value):
    out = _HISTORY_OF(value)
    given = write_report.step_output(value) if value is not None else None
    return dict(out, complete=True) if isinstance(given, dict) and "complete" not in given else out


def _missing_status_reads_as_ok(value):
    out = _HISTORY_OF(value)
    given = write_report.step_output(value) if value is not None else None
    if isinstance(given, dict) and not isinstance(given.get("status"), str):
        return dict(out, status="ok", report=[str(x) for x in given.get("report", [])], reasons=[])
    return out


def _report_of_a_history_that_was_not_updated_stays(value):
    out = _HISTORY_OF(value)
    given = write_report.step_output(value) if value is not None else None
    if out["ran"] and isinstance(given, dict) and isinstance(given.get("report"), list):
        return dict(out, report=[str(x) for x in given["report"]])
    return out


def _an_empty_answer_reads_as_not_run(value):
    return {"ran": False} if value is not None and not value else _HISTORY_OF(value)


def _flags_of_a_history_that_was_not_updated_stay(value):
    out = _HISTORY_OF(value)
    given = write_report.step_output(value) if value is not None else None
    if out["ran"] and isinstance(given, dict):
        return dict(out, complete=given.get("complete") is True, stored=given.get("stored") is True)
    return out


def _flags_of_a_failed_write_stay(value):
    out = _HISTORY_OF(value)
    given = write_report.step_output(value) if value is not None else None
    if out["ran"] and isinstance(given, dict) and isinstance(given.get("status"), str):
        return dict(out, complete=given.get("complete") is True, stored=given.get("stored") is True)
    return out


def _history_that_could_not_compare_reads_as_not_updated(value):
    out = _HISTORY_OF(value)
    return dict(out, stored=False, report=[]) if out["ran"] and out["status"] in ("unavailable", "not_collected") else out


def _could_not_compare_text_reads_as_not_updated(r):
    return _RENDER(r).replace("Could not compare with the history:", "History not updated:")


def _could_not_compare_text_always_says_stored(r):
    return _RENDER(r).replace("The history was not stored.", "The new history was stored, with its items kept open.")


def _incomplete_history_with_no_lines_reads_as_quiet(r):
    return _RENDER(r).replace("No change was found in the sources that were checked.", "Nothing to report from the history.")


# Planted defects for the section "Since the last run": each replaces `history_of` (or `render`), and the cases that name it must fail.
HISTORY_PLANTS = {
    "a_failed_history_reads_as_updated": ("history_of", _history_that_reads_as_updated),
    "the_reasons_of_an_incomplete_history_are_left_out": ("history_of", _history_that_is_always_complete),
    "the_report_lines_are_left_out": ("history_of", _history_without_report_lines),
    "the_reasons_of_a_history_that_was_not_updated_are_left_out": ("history_of", _history_without_reasons),
    "history_not_run_reads_as_nothing_to_report": ("history_of", _history_that_runs_when_it_did_not),
    "an_answer_that_is_not_an_object_reads_as_not_run": ("history_of", _answer_that_is_not_an_object_reads_as_not_run),
    "a_missing_complete_reads_as_complete": ("history_of", _missing_complete_reads_as_complete),
    "a_missing_status_reads_as_ok": ("history_of", _missing_status_reads_as_ok),
    "the_report_of_a_history_that_was_not_updated_stays_in_the_json": ("history_of", _report_of_a_history_that_was_not_updated_stays),
    "an_empty_answer_reads_as_not_run": ("history_of", _an_empty_answer_reads_as_not_run),
    "the_flags_of_a_history_that_was_not_updated_stay_in_the_json": ("history_of", _flags_of_a_history_that_was_not_updated_stay),
    "the_flags_of_a_failed_write_stay_in_the_json": ("history_of", _flags_of_a_failed_write_stay),
    "an_incomplete_history_with_no_lines_reads_as_a_quiet_night": ("render", _incomplete_history_with_no_lines_reads_as_quiet),
    "a_history_that_could_not_compare_reads_as_not_updated": ("history_of", _history_that_could_not_compare_reads_as_not_updated),
    "a_history_that_could_not_compare_says_not_updated": ("render", _could_not_compare_text_reads_as_not_updated),
    "a_history_that_could_not_compare_always_says_stored": ("render", _could_not_compare_text_always_says_stored),
    "not_collected_reads_as_not_updated": ("COULD_NOT_COMPARE", ("unavailable",)),
}


def history_case_problems(case):
    with tempfile.TemporaryDirectory() as tmp:
        out = write_report.run(copy.deepcopy(case["input"]), CONFIG, report_dir=tmp)
        if cb.mismatch(case["expect"], out):
            return [cb.mismatch(case["expect"], out)]
        md = Path(out["md_path"]).read_text(encoding="utf-8")
        got = section_of(md, case["md_section"]["heading"])
        if got != case["md_section"]["lines"]:
            return [f"the section is {got}"]
        copy_of = json.loads(Path(out["json_path"]).read_text(encoding="utf-8"))
        if "json_history" in case and copy_of["history"] != case["json_history"]:
            return [f"the json history is {copy_of['history']}"]
        return []


class HistorySection(unittest.TestCase):
    def named(self):
        return [(p.stem, cb.load(p)) for p in cb.cases("write_report") if cb.load(p).get("plants")]

    def test_the_three_forms_of_the_section_are_pinned(self):
        # not run, ok or empty with its lines, and not updated: one case each at least
        sections = [" ".join(case["md_section"]["lines"]) for _, case in self.named()]
        self.assertTrue(any("History not run." in s for s in sections))
        self.assertTrue(any("History not updated:" in s for s in sections))
        self.assertTrue(any("New: blocking" in s for s in sections))

    def test_every_planted_defect_is_named_by_a_case_and_every_name_is_a_plant(self):
        named = {plant for _, case in self.named() for plant in case["plants"]}
        self.assertEqual(sorted(named), sorted(HISTORY_PLANTS))

    def test_the_cases_pass_without_a_defect(self):
        for stem, case in self.named():
            with self.subTest(case=stem):
                self.assertEqual(history_case_problems(case), [])

    def test_each_case_fails_while_a_defect_that_it_names_is_planted(self):
        for stem, case in self.named():
            for plant in case["plants"]:
                target, replacement = HISTORY_PLANTS[plant]
                with self.subTest(case=stem, defect=plant), mock.patch.object(write_report, target, replacement):
                    self.assertNotEqual(history_case_problems(case), [], f"the planted defect {plant!r} passed the case {stem!r}")

    def test_the_section_comes_right_after_the_summary_and_before_collection_health(self):
        # field-2: a section that moves after "Collection health" read as part of its findings
        def headings(md):
            return [line for line in md.split("\n") if line.startswith("## ")]
        with tempfile.TemporaryDirectory() as tmp:
            out = write_report.run(copy.deepcopy(FULL), CONFIG, report_dir=tmp)
            self.assertEqual(headings(Path(out["md_path"]).read_text(encoding="utf-8"))[:2], ["## Since the last run", "## Collection health"])

    def test_a_section_that_moves_after_collection_health_fails_the_order_test(self):
        def moved(r):
            text = _RENDER(r)
            start, end = text.index("## Since the last run"), text.index("## Collection health")
            return text[:start] + text[end:text.index("## Findings")] + text[start:end] + text[text.index("## Findings"):]
        with mock.patch.object(write_report, "render", moved), tempfile.TemporaryDirectory() as tmp:
            out = write_report.run(copy.deepcopy(FULL), CONFIG, report_dir=tmp)
            first_two = [line for line in Path(out["md_path"]).read_text(encoding="utf-8").split("\n") if line.startswith("## ")][:2]
            self.assertNotEqual(first_two, ["## Since the last run", "## Collection health"])


class BuildWentOn(unittest.TestCase):
    """#431 and #430 item 8: the list of findings is complete only when the build answer went on, and when no server of the write
    is missing from every list of a build that did. One rule (findings_gap) serves findings_complete and the banner, so each
    case reads both, and the json of the report that the ledger step reads for an already_done answer. Planted defects: each
    replaces one rule, and its case must fail."""
    SERVER_1, SERVER_2 = "test-server-1", "test-server-2"
    BANNER = "**The list of findings is incomplete"
    NOT_ON = ("**The list of findings is incomplete (status `ok`, but the build answer did not go on). "
              "A server or category missing below was not checked.**")
    NOT_ON_EMPTY = NOT_ON.replace("`ok`", "`empty`")
    FINDING = {"id": "deadlock-test-server-1", "kind": "deadlock", "server": "test-server-1"}

    @staticmethod
    def base(servers=("test-server-1",)):
        gate = {"status": "ok", "continue": True, "result": "collection healthy",
                "window_start": "2026-01-15T00:00:00Z", "window_end": "2026-01-15T06:00:00Z"}
        return {"run_key": "case", "servers": [{"server": s, "gate": gate} for s in servers],
                "build": {"status": "ok", "continue": True, "findings": [], "could_not_check": [], "not_investigated": [],
                          "nothing_found": [{"server": s, "category": c} for s in servers
                                            for c in ("deadlock", "blocking", "cpu_regression")]}}

    @staticmethod
    def whole(output, exit_code=0):
        return {"exit_code": exit_code, "stderr_tail": "", "output": output}

    @classmethod
    def shapes(cls):
        """(label, build input, the list of findings is complete). The three shapes of #431 come first."""
        ok, empty = cls.base()["build"], dict(cls.base()["build"], status="empty", **{"continue": False})
        return [
            ("bare ok, continue the text true (shape 1)", dict(ok, **{"continue": "true"}), False),
            ("bare ok, continue 1 (shape 2)", dict(ok, **{"continue": 1}), False),
            ("whole answer, exit code 1 with an ok output kept (shape 3)", cls.whole(ok, exit_code=1), False),
            ("bare ok, continue true", ok, True),
            ("bare empty, continue false: a clean night", empty, True),
            ("bare empty, continue true", dict(empty, **{"continue": True}), True),
            ("bare ok, continue false", dict(ok, **{"continue": False}), False),
            ("bare ok, no continue", {k: v for k, v in ok.items() if k != "continue"}, False),
            ("bare ok, continue 0", dict(ok, **{"continue": 0}), False),
            ("bare empty, continue the text false", dict(empty, **{"continue": "false"}), False),
            ("bare empty, no continue", {k: v for k, v in empty.items() if k != "continue"}, False),
            ("bare precondition, continue true", dict(ok, status="precondition"), False),
            ("bare error, continue true", dict(ok, status="error"), False),
            ("bare, no status", {k: v for k, v in ok.items() if k != "status"}, False),
            ("whole answer, exit code 0, ok", cls.whole(ok), True),
            # mc_common.main exits 1 when the output says continue false, so the step runner sends a clean night at exit code 1.
            ("whole answer, exit code 1, empty, continue false: a clean night as the runner sends it", cls.whole(empty, exit_code=1), True),
            ("whole answer, exit code 0, empty, continue false: the runner never sends it", cls.whole(empty), False),
            ("whole answer, exit code 0, empty, continue true", cls.whole(dict(empty, **{"continue": True})), True),
            ("whole answer, exit code 1, empty, continue true", cls.whole(dict(empty, **{"continue": True}), exit_code=1), False),
            ("whole answer, exit code 1, ok, continue false", cls.whole(dict(ok, **{"continue": False}), exit_code=1), False),
            ("whole answer, exit code 2, empty, continue false", cls.whole(empty, exit_code=2), False),
            ("whole answer, exit code true, empty, continue false", cls.whole(empty, exit_code=True), False),
            ("whole answer, exit code 1.0, empty, continue false", cls.whole(empty, exit_code=1.0), False),
            # An empty build has nothing to investigate, so one that carries findings did not go on (#458 round 2).
            ("bare empty with a finding", dict(empty, findings=[cls.FINDING]), False),
            ("whole answer, exit code 1, empty with a finding", cls.whole(dict(empty, findings=[cls.FINDING]), exit_code=1), False),
            ("bare empty, findings an empty list", dict(empty, findings=[]), True),
            ("bare empty, no findings field", {k: v for k, v in empty.items() if k != "findings"}, True),
            ("whole answer, exit code 2, ok output kept", cls.whole(ok, exit_code=2), False),
            ("whole answer, exit code null, ok output", cls.whole(ok, exit_code=None), False),
            ("whole answer, exit code the text 0, ok output", cls.whole(ok, exit_code="0"), False),
            ("whole answer, exit code false, ok output", cls.whole(ok, exit_code=False), False),
            ("whole answer, ok output with continue the text true", cls.whole(dict(ok, **{"continue": "true"})), False),
            ("whole answer, ok output with continue 1", cls.whole(dict(ok, **{"continue": 1})), False),
            ("whole answer, ok output with continue false", cls.whole(dict(ok, **{"continue": False})), False),
            ("whole answer, no output", cls.whole(None), False),
            ("whole answer, output a list", cls.whole(["ok"]), False),
            ("whole answer, output the text ok", cls.whole("ok"), False),
            ("a refusal of the runner", {"error": "the step timed out"}, False),
        ]

    def problems(self):
        problems = []
        for label, build, expect in self.shapes():
            doc = dict(self.base(), build=copy.deepcopy(build))
            got = write_report.findings_complete(doc)
            if got is not expect:
                problems.append(f"findings_complete for {label}: expected {expect}, got {got}")
            with tempfile.TemporaryDirectory() as tmp:
                out = write_report.run(copy.deepcopy(doc), CONFIG, report_dir=tmp)
                if out.get("status") != "ok":
                    problems.append(f"{label}: the write answered {out.get('status')}")
                    continue
                md = Path(out["md_path"]).read_text(encoding="utf-8")
                banners = [line for line in md.split("\n") if line.startswith(self.BANNER)]
                on_disk = json.loads(Path(out["json_path"]).read_text(encoding="utf-8"))
                saved, json_missing = on_disk["findings_complete"], on_disk["missing_from_build"]
            if saved is not expect:
                problems.append(f"the json of the report for {label}: expected {expect}, got {saved}")
            if bool(banners) is expect:
                problems.append(f"the banner for {label}: expected {'none' if expect else 'one'}, got {banners}")
            # Every build that says ok or empty and did not go on gets the banner of its own status, said in full.
            given = write_report.step_output(build)
            if not expect and isinstance(given, dict) and given.get("status") in ("ok", "empty"):
                want = [self.NOT_ON if given["status"] == "ok" else self.NOT_ON_EMPTY]
                if banners != want:
                    problems.append(f"the banner for {label}: expected {want}, got {banners}")
            if saved is True and json_missing != 0:
                problems.append(f"the json for {label} is complete with {json_missing} categories missing from the build")
        return problems

    def left_out_problems(self):
        """#430 item 8: a server that a build answering ok or empty leaves out of every list makes the list incomplete,
        and the banner names it."""
        problems = []
        two = self.base(("test-server-1", "test-server-2"))
        build = two["build"]
        build["nothing_found"] = [x for x in build["nothing_found"] if x["server"] == self.SERVER_1]
        listed = {"findings": {"id": "deadlock-test-server-2", "kind": "deadlock", "server": self.SERVER_2},
                  "nothing_found": {"server": self.SERVER_2, "category": "blocking"},
                  "could_not_check": {"server": self.SERVER_2, "category": "deadlock", "status": "unavailable", "reason": "x"},
                  "not_investigated": {"id": "deadlock-test-server-2", "kind": "deadlock", "server": self.SERVER_2,
                                       "category": "deadlock", "count": 1, "slice_truncated": False, "reason": "x"}}
        cases = [("ok, whole answer", self.whole(build)), ("ok, bare output", build),
                 ("empty, bare output", dict(build, status="empty", **{"continue": False}))]
        for label, given in cases:
            doc = dict(copy.deepcopy(two), build=copy.deepcopy(given))
            if write_report.findings_complete(doc) is not False:
                problems.append(f"findings_complete for {label} with test-server-2 left out: expected False")
            with tempfile.TemporaryDirectory() as tmp:
                out = write_report.run(copy.deepcopy(doc), CONFIG, report_dir=tmp)
                lines = Path(out["md_path"]).read_text(encoding="utf-8").split("\n")
                saved = json.loads(Path(out["json_path"]).read_text(encoding="utf-8"))
            want = ("**The list of findings is incomplete (status `" + ("empty" if "empty" in label else "ok")
                    + "`). A server that the build left out was not checked: `test-server-2`.**")
            if [x for x in lines if x.startswith(self.BANNER)] != [want]:
                problems.append(f"the banner for {label}: expected {want!r}")
            if (saved["findings_complete"], saved["servers_left_out"]) != (False, [self.SERVER_2]):
                problems.append(f"the json for {label}: {saved['findings_complete']}, {saved['servers_left_out']}")
        # A server that the build names for only some of its categories has a "no result from build_findings" line in the
        # report for each other category, so the list is incomplete and the banner counts it (#458 round 2).
        partly = ("**The list of findings is incomplete (status `ok`). 1 server had a category with no result from "
                  "build_findings: `test-server-2`.**")
        for key, entry in listed.items():
            doc = dict(copy.deepcopy(two), build=copy.deepcopy(build))
            doc["build"][key] = list(doc["build"][key]) + [entry]
            if write_report.findings_complete(doc) is not False:
                problems.append(f"findings_complete with test-server-2 named for one category only, in {key}: expected False")
            problems += self.partly_checked(doc, f"test-server-2 named only in {key}", partly, [self.SERVER_2], 2)
        # Named for all three categories, each in another list: nothing is missing, so the list is complete.
        doc = dict(copy.deepcopy(two), build=copy.deepcopy(build))
        doc["build"]["nothing_found"].append({"server": self.SERVER_2, "category": "blocking"})
        doc["build"]["could_not_check"] = [{"server": self.SERVER_2, "category": "deadlock", "status": "unavailable", "reason": "x"}]
        doc["build"]["not_investigated"] = [{"id": "c", "kind": "cpu_regression", "server": self.SERVER_2,
                                             "category": "cpu_regression", "count": 1, "slice_truncated": False, "reason": "x"}]
        if write_report.findings_complete(doc) is not True:
            problems.append("findings_complete with test-server-2 named for each category in another list: expected True")
        # Seven servers named for one category each: the banner counts seven, names five and counts the rest.
        names = tuple(f"test-server-{n}" for n in range(1, 9))
        many = self.base(names)
        many["build"]["nothing_found"] = [x for x in many["build"]["nothing_found"]
                                          if x["server"] == "test-server-1" or x["category"] == "blocking"]
        want = ("**The list of findings is incomplete (status `ok`). 7 servers had a category with no result from build_findings: "
                "`test-server-2`, `test-server-3`, `test-server-4`, `test-server-5`, `test-server-6` and 2 more.**")
        problems += self.partly_checked(many, "seven servers named for one category", want, list(names[1:]), 14)
        # Seven servers left out: the banner names five and counts the rest.
        many = self.base(names)
        many["build"]["nothing_found"] = [x for x in many["build"]["nothing_found"] if x["server"] == "test-server-1"]
        with tempfile.TemporaryDirectory() as tmp:
            out = write_report.run(copy.deepcopy(many), CONFIG, report_dir=tmp)
            lines = Path(out["md_path"]).read_text(encoding="utf-8").split("\n")
        want = ("**The list of findings is incomplete (status `ok`). A server that the build left out was not checked: "
                "`test-server-2`, `test-server-3`, `test-server-4`, `test-server-5`, `test-server-6` and 2 more.**")
        if [x for x in lines if x.startswith(self.BANNER)] != [want]:
            problems.append("the banner for seven servers left out does not name five and count two")
        # Exactly five left out: the banner names all five and says nothing of more.
        five = self.base(names[:6])
        five["build"]["nothing_found"] = [x for x in five["build"]["nothing_found"] if x["server"] == "test-server-1"]
        with tempfile.TemporaryDirectory() as tmp:
            out = write_report.run(copy.deepcopy(five), CONFIG, report_dir=tmp)
            lines = Path(out["md_path"]).read_text(encoding="utf-8").split("\n")
        want = ("**The list of findings is incomplete (status `ok`). A server that the build left out was not checked: "
                "`test-server-2`, `test-server-3`, `test-server-4`, `test-server-5`, `test-server-6`.**")
        if [x for x in lines if x.startswith(self.BANNER)] != [want]:
            problems.append("the banner for exactly five servers left out is not the five names alone")
        # A server left out and another named for one category: each has its own banner line.
        both = self.base(("test-server-1", "test-server-2", "test-server-3"))
        both["build"]["nothing_found"] = [x for x in both["build"]["nothing_found"] if x["server"] == "test-server-1"
                                          or (x["server"] == "test-server-3" and x["category"] == "blocking")]
        with tempfile.TemporaryDirectory() as tmp:
            out = write_report.run(copy.deepcopy(both), CONFIG, report_dir=tmp)
            lines = Path(out["md_path"]).read_text(encoding="utf-8").split("\n")
        want = ["**The list of findings is incomplete (status `ok`). A server that the build left out was not checked: `test-server-2`.**",
                "**The list of findings is incomplete (status `ok`). 1 server had a category with no result from build_findings: "
                "`test-server-3`.**"]
        if [x for x in lines if x.startswith(self.BANNER)] != want:
            problems.append("a server left out and a server named for one category do not each get their banner")
        # A build that did not go on names no server: its own banner is the one line.
        doc = dict(copy.deepcopy(two), build=dict(copy.deepcopy(build), **{"continue": "true"}))
        with tempfile.TemporaryDirectory() as tmp:
            out = write_report.run(copy.deepcopy(doc), CONFIG, report_dir=tmp)
            lines = Path(out["md_path"]).read_text(encoding="utf-8").split("\n")
        if [x for x in lines if x.startswith(self.BANNER)] != [self.NOT_ON]:
            problems.append("a build that did not go on, with a server left out, has more or other than its own banner")
        return problems

    def partly_checked(self, doc, label, want_banner, want_servers, want_missing):
        """The one banner line, the json and the count of missing pairs for a build that names servers for some categories."""
        with tempfile.TemporaryDirectory() as tmp:
            out = write_report.run(copy.deepcopy(doc), CONFIG, report_dir=tmp)
            lines = Path(out["md_path"]).read_text(encoding="utf-8").split("\n")
            saved = json.loads(Path(out["json_path"]).read_text(encoding="utf-8"))
        problems = []
        if [x for x in lines if x.startswith(self.BANNER)] != [want_banner]:
            problems.append(f"the banner for {label}: expected {want_banner!r}")
        got = (saved["findings_complete"], saved["servers_left_out"], saved["servers_partly_checked"], saved["missing_from_build"])
        if got != (False, [], want_servers, want_missing):
            problems.append(f"the json for {label}: {got}")
        return problems

    def name_problems(self):
        """#458 round 2: a server field that is not a string is ignored and raises nothing, and a server name is matched as
        written, with its case and its blanks."""
        problems = []
        one = self.base()
        # Entries whose server is a list, an object, a number or null sit in all four lists beside the real entries.
        for junk in (["test-server-1"], {"name": "test-server-1"}, 7, None):
            doc = copy.deepcopy(one)
            for key in write_report.LISTS:
                doc["build"][key] = doc["build"][key] + [{"server": junk, "category": "blocking", "kind": "blocking"}]
            try:
                complete = write_report.findings_complete(doc)
            except Exception as e:  # a plant that raises is a failure of this case, not an error of the run
                problems.append(f"a server field {junk!r} raised {type(e).__name__}")
                continue
            if complete is not True:
                problems.append(f"a server field {junk!r} beside the real entries: complete {complete}")
        # The only entries of a server have a list in the server field: the server is left out.
        doc = copy.deepcopy(one)
        doc["build"]["nothing_found"] = [{"server": ["test-server-1"], "category": c} for c in ("deadlock", "blocking", "cpu_regression")]
        try:
            if write_report.findings_complete(doc) is not False:
                problems.append("entries whose server is a list counted as the server being seen")
        except Exception as e:
            problems.append(f"entries whose server is a list raised {type(e).__name__}")
        # `S1` and `s1 ` are other names than `s1`: the build that names only `s1` left them out, in the order of the write.
        doc = copy.deepcopy(self.base(("s1",)))
        doc["servers"] = [dict(doc["servers"][0], server=n) for n in ("S1", "s1 ", "s1")]
        with tempfile.TemporaryDirectory() as tmp:
            out = write_report.run(copy.deepcopy(doc), CONFIG, report_dir=tmp)
            lines = Path(out["md_path"]).read_text(encoding="utf-8").split("\n")
        # The blank after s1 is written as its escape (#621), so the banner shows the two names apart from `s1`.
        want = ("**The list of findings is incomplete (status `ok`). A server that the build left out was not checked: "
                "`S1`, `s1\\u0020`.**")
        if write_report.findings_complete(doc) is not False or [x for x in lines if x.startswith(self.BANNER)] != [want]:
            problems.append("`S1` and `s1 ` were matched to `s1`, or the banner does not name them")
        # A build that names `S1` or `s1 ` has not seen `s1`.
        for named in ("S1", "s1 "):
            doc = copy.deepcopy(self.base((named,)))
            doc["servers"] = [dict(doc["servers"][0], server="s1")]
            if write_report.findings_complete(doc) is not False or write_report.servers_left_out(doc["build"], doc["servers"]) != ["s1"]:
                problems.append(f"a build that names {named!r} was read as naming `s1`")
        # A server given twice in the write is named once.
        doc = copy.deepcopy(self.base(("test-server-1", "test-server-2")))
        doc["servers"].append(copy.deepcopy(doc["servers"][1]))
        doc["build"]["nothing_found"] = [x for x in doc["build"]["nothing_found"] if x["server"] == self.SERVER_1]
        if write_report.servers_left_out(doc["build"], doc["servers"]) != [self.SERVER_2]:
            problems.append("a server given twice is not named once")
        return problems

    def runner_problems(self):
        """The build step as the step runner answers it, sent whole to the write as `build`, the way the engines send it (#458
        round 2). A clean night is the answer at exit code 1, status empty and continue false, and it is complete. The
        cases above build their input by hand, so only this one fails when the runner's answer and the rule drift apart."""
        problems = []
        case = cb.load(cb.MC / "cases" / "build_findings" / "a-deadlocks-page-with-an-empty-list-is-nothing-found-and-no-finding.json")
        steps = json.loads((RUNNER_DIR / "steps.json").read_text(encoding="utf-8"))["steps"]
        step = next(s for s in steps if s["name"] == "morning-check-build-findings")
        # The case file holds a config of its own (a lag of 180 minutes), which a step run by the runner does not get. The
        # step reads the config.json of the engine, so the collectors of the input run every 10 minutes, inside its lags.
        given = copy.deepcopy(case["input"])
        for entry in given["servers"]:
            # The step has no clock of the night: the threshold is placed by captured_at, the read time that the recorded
            # Lite of engines/lite-replay gives (#471), so the night is clean on any day the case runs.
            if "server_config" in entry:
                entry["server_config"] = {**entry["server_config"], "captured_at": "2026-01-15T05:30:00Z"}
            for collector, log in entry["collection_logs"].items():
                log["runs"] = [{"collector": collector, "collection_time": f"2026-01-15T{h:02d}:{m:02d}:00Z", "status": "SUCCESS"}
                               for h in range(6) for m in range(5, 60, 10)]
        code, answer = step_runner.run_step(step, step["name"], json.dumps(given).encode("utf-8"), RUNNER_DIR.parents[1])
        got = (code, answer.get("exit_code"), answer.get("status"), answer.get("continue"))
        if got != (200, 1, "empty", False):
            return [f"the premise of this case, the runner's answer for a clean night, is {got}: "
                    f"{(answer.get('output') or {}).get('could_not_check')}"]
        doc = {"run_key": "case", "servers": [{"server": s["server"], "gate": s["gate"]} for s in given["servers"]],
               "build": answer}
        if write_report.findings_complete(copy.deepcopy(doc)) is not True:
            problems.append("a clean night as the runner answers it is not complete")
        with tempfile.TemporaryDirectory() as tmp:
            out = write_report.run(copy.deepcopy(doc), CONFIG, report_dir=tmp)
            md = Path(out["md_path"]).read_text(encoding="utf-8")
            saved = json.loads(Path(out["json_path"]).read_text(encoding="utf-8"))
        if self.BANNER in md or saved["findings_complete"] is not True or saved["build_went_on"] is not True:
            problems.append(f"the report of a clean night has a banner or says incomplete: {saved['findings_complete']}")
        return problems

    ORIGINAL_RENDER = write_report.render

    @staticmethod
    def status_word_alone(build):
        out = write_report.step_output(build)
        return isinstance(out, dict) and out.get("status") in ("ok", "empty")

    @staticmethod
    def continue_truthy(build):
        out = build.get("output") if isinstance(build, dict) and "exit_code" in build else build
        return isinstance(out, dict) and bool(out.get("continue")) and out.get("status") in ("ok", "empty")

    @staticmethod
    def exit_code_ignored(build):
        out = write_report.step_output(build)
        return (isinstance(out, dict) and isinstance(out.get("continue"), bool)
                and ((out.get("status") == "ok" and out["continue"]) or out.get("status") == "empty"))

    @staticmethod
    def ok_without_continue(build):
        out = build.get("output") if isinstance(build, dict) and "exit_code" in build else build
        return (isinstance(out, dict) and isinstance(out.get("continue"), bool) and out.get("status") in ("ok", "empty")
                and (build.get("exit_code") == 0 if "exit_code" in build else True))

    @staticmethod
    def empty_needs_continue_true(build):
        out = build.get("output") if isinstance(build, dict) and "exit_code" in build else build
        return (isinstance(out, dict) and out.get("continue") is True and out.get("status") in ("ok", "empty")
                and (build.get("exit_code") == 0 if "exit_code" in build else True))

    @staticmethod
    def nothing_left_out(build, servers):
        return []

    @staticmethod
    def only_two_lists(build, servers):
        if not isinstance(build, dict) or not isinstance(servers, list):
            return []
        seen = {x.get("server") for key in ("findings", "nothing_found") for x in build.get(key, []) if isinstance(x, dict)}
        return [s["server"] for s in servers if s["server"] not in seen]

    @staticmethod
    def banner_follows_the_status_word(r):
        return BuildWentOn.ORIGINAL_RENDER({**r, "findings_complete": r["build_status"] in ("ok", "empty"), "servers_left_out": []})

    @staticmethod
    def exit_code_zero_only(build):
        """The rule of aef93ce: a whole answer must have exit code 0, so a clean night at exit code 1 reads incomplete."""
        out = build
        if isinstance(build, dict) and "exit_code" in build:
            exit_code = build["exit_code"]
            if isinstance(exit_code, bool) or not isinstance(exit_code, int) or exit_code != 0:
                return False
            out = build.get("output")
        if not isinstance(out, dict) or not isinstance(out.get("continue"), bool):
            return False
        return (out.get("status") == "ok" and out["continue"] is True) or out.get("status") == "empty"

    @staticmethod
    def empty_may_carry_findings(build):
        out = build.get("output") if isinstance(build, dict) and "exit_code" in build else build
        if not isinstance(out, dict) or not isinstance(out.get("continue"), bool):
            return False
        if isinstance(build, dict) and "exit_code" in build:
            exit_code = build["exit_code"]
            if isinstance(exit_code, bool) or not isinstance(exit_code, int) or exit_code != (0 if out["continue"] else 1):
                return False
        return (out.get("status") == "ok" and out["continue"] is True) or out.get("status") == "empty"

    @staticmethod
    def exit_code_by_truthiness(build):
        """The exit code is read as a flag, so False and 1.0 pass for 0 and 1."""
        out = build.get("output") if isinstance(build, dict) and "exit_code" in build else build
        if not isinstance(out, dict) or not isinstance(out.get("continue"), bool):
            return False
        if isinstance(build, dict) and "exit_code" in build and bool(build["exit_code"]) is out["continue"]:
            return False
        return (out.get("status") == "ok" and out["continue"] is True) or (out.get("status") == "empty" and out.get("findings") in (None, []))

    @staticmethod
    def nothing_missing_a_category(build, servers):
        return []

    @staticmethod
    def raw_pairs(build):
        """The pairs of the lists with the server field as given, which raises for a list or an object."""
        return {(x.get("server"), x.get("category") or x.get("kind")) for key in write_report.LISTS
                for x in (build.get(key) if isinstance(build.get(key), list) else []) if isinstance(x, dict)}

    @staticmethod
    def left_out_with(seen_of, name_of):
        def left_out(build, servers):
            if not isinstance(build, dict) or not isinstance(servers, list):
                return []
            seen = {seen_of(server) for server, _ in write_report.listed_pairs(build)}
            names = [s["server"] for s in servers if isinstance(s, dict) and isinstance(s.get("server"), str)]
            return [n for n in dict.fromkeys(names) if name_of(n) not in seen]
        return left_out

    @staticmethod
    def left_out_not_unique(build, servers):
        if not isinstance(build, dict) or not isinstance(servers, list):
            return []
        seen = {server for server, _ in write_report.listed_pairs(build)}
        return [s["server"] for s in servers if isinstance(s, dict) and isinstance(s.get("server"), str) and s["server"] not in seen]

    @staticmethod
    def banner_and_0_more(r):
        md = BuildWentOn.ORIGINAL_RENDER(r)
        return md.replace("`.**", "` and 0 more.**") if len(r["servers_left_out"]) == 5 else md

    @staticmethod
    def empty_not_on_has_the_unknown_banner(r):
        return BuildWentOn.ORIGINAL_RENDER(r).replace(", but the build answer did not go on)", ")")

    @staticmethod
    def banner_without_partly_checked(r):
        return BuildWentOn.ORIGINAL_RENDER({**r, "servers_partly_checked": []})

    PLANTS = [
        ("a whole answer needs exit code 0, so a clean night at exit code 1 is incomplete", "build_went_on", exit_code_zero_only.__func__, "problems"),
        ("a whole answer needs exit code 0, caught by the runner's own answer", "build_went_on", exit_code_zero_only.__func__, "runner_problems"),
        ("an empty build may carry findings", "build_went_on", empty_may_carry_findings.__func__, "problems"),
        ("the exit code is read as a flag, so false and 1.0 pass", "build_went_on", exit_code_by_truthiness.__func__, "problems"),
        ("a server named for one category is seen", "servers_missing_a_category", nothing_missing_a_category.__func__, "left_out_problems"),
        ("the pairs keep a list or an object in the server field", "listed_pairs", raw_pairs.__func__, "name_problems"),
        ("servers are matched without case, in the seen set", "servers_left_out",
         left_out_with.__func__(lambda s: s.lower(), lambda n: n), "name_problems"),
        ("servers are matched without case, on both sides", "servers_left_out",
         left_out_with.__func__(lambda s: s.lower(), lambda n: n.lower()), "name_problems"),
        ("servers are matched after a strip", "servers_left_out",
         left_out_with.__func__(lambda s: s.strip(), lambda n: n.strip()), "name_problems"),
        ("a server given twice is named twice", "servers_left_out", left_out_not_unique.__func__, "name_problems"),
        ("exactly five left out says and 0 more", "render", banner_and_0_more.__func__, "left_out_problems"),
        ("an empty build that did not go on has the banner of an unknown status", "render",
         empty_not_on_has_the_unknown_banner.__func__, "problems"),
        ("the banner does not name servers that have some categories missing", "render", banner_without_partly_checked.__func__,
         "left_out_problems"),
        ("the status word alone decides", "build_went_on", status_word_alone.__func__, "problems"),
        ("continue is read as truthy", "build_went_on", continue_truthy.__func__, "problems"),
        ("the exit code of a whole answer is not read", "build_went_on", exit_code_ignored.__func__, "problems"),
        ("an ok build need not say continue true", "build_went_on", ok_without_continue.__func__, "problems"),
        ("an empty build must say continue true", "build_went_on", empty_needs_continue_true.__func__, "problems"),
        ("no server is ever left out", "servers_left_out", nothing_left_out.__func__, "left_out_problems"),
        ("only findings and nothing_found name a server", "servers_left_out", only_two_lists.__func__, "left_out_problems"),
        ("the banner follows the status word", "render", banner_follows_the_status_word.__func__, "problems"),
        ("the banner follows the status word, also for a server left out", "render", banner_follows_the_status_word.__func__,
         "left_out_problems"),
    ]

    def test_each_shape_of_the_build_answer_is_complete_or_not(self):
        self.assertEqual(self.problems(), [])

    def test_a_server_that_a_build_leaves_out_of_every_list_is_named(self):
        self.assertEqual(self.left_out_problems(), [])

    def test_a_server_field_that_is_not_text_is_ignored_and_names_are_matched_as_written(self):
        self.assertEqual(self.name_problems(), [])

    def test_a_clean_night_as_the_step_runner_answers_it_is_complete(self):
        self.assertEqual(self.runner_problems(), [])

    def test_the_shapes_include_the_three_of_431_and_a_clean_night(self):
        labels = [label for label, _, _ in self.shapes()]
        self.assertEqual(labels[:3], ["bare ok, continue the text true (shape 1)", "bare ok, continue 1 (shape 2)",
                                      "whole answer, exit code 1 with an ok output kept (shape 3)"])
        self.assertIn(("bare empty, continue false: a clean night", True), [(l, e) for l, _, e in self.shapes()])

    def test_each_planted_defect_fails_the_case_that_names_it(self):
        for description, target, replacement, name in self.PLANTS:
            with self.subTest(defect=description), mock.patch.object(write_report, target, replacement):
                self.assertNotEqual(getattr(self, name)(), [], f"the planted defect {description!r} passed {name}")


class GateMessagesThatAreNotAListOfText(unittest.TestCase):
    """#550: a gate whose `messages` is null, text, a number, a bool, an object or a list that holds a non-string is one line, and the
    report is still written. That holds for a gate that passed and for one that did not: gate_problem reads the messages of a failed
    gate, and it reads them through build_findings.gate_messages_of, as the report does. Each plant puts back a reading of the messages
    that a later edit could make, in the one function or the other, and the cases that name it must fail."""

    OK_GATE = ["a-gate-with-null-messages-is-one-line-and-the-report-is-written",
               "a-gate-with-text-messages-is-one-line-not-one-letter-each",
               "a-gate-with-a-number-for-messages-is-one-line",
               "a-gate-with-a-non-text-item-in-messages-is-one-line"]
    FAILED_GATE = ["a-failed-gate-with-a-number-for-messages-is-one-line-and-the-report-is-written",
                   "a-failed-gate-with-a-bool-for-messages-is-one-line-and-the-report-is-written",
                   "a-failed-gate-with-an-object-for-messages-is-one-line-and-the-report-is-written",
                   "a-failed-gate-with-text-messages-is-one-line-and-the-report-is-written"]
    NAMES = OK_GATE + FAILED_GATE

    @staticmethod
    def as_given(gate):
        return gate.get("messages", [])

    @staticmethod
    def null_is_none(gate):
        given = gate.get("messages", [])
        return [] if given is None else (given if isinstance(given, list) else [str(given)])

    @staticmethod
    def only_the_list_is_checked(gate):
        given = gate.get("messages", [])
        return given if isinstance(given, list) else ["the gate's messages could not be read"]

    # (the plant, the module whose gate_messages_of it replaces, the replacement, the cases that must fail). In build_findings the
    # replacement is what gate_problem reads, and the report shows the messages of write_report's own name, so a plant there fails
    # only a failed gate whose messages the plant cannot slice: a number, a bool and an object. A text is cut into letters in the
    # reason, which the report does not show, and build_findings' own cases catch that.
    PLANTS = [
        ("the messages are used as given", write_report, "as_given", NAMES),
        ("null reads as no messages and other values as their text", write_report, "null_is_none",
         ["a-gate-with-null-messages-is-one-line-and-the-report-is-written", "a-gate-with-a-non-text-item-in-messages-is-one-line"]
         + FAILED_GATE),
        ("only a list is checked, not what it holds", write_report, "only_the_list_is_checked",
         ["a-gate-with-a-non-text-item-in-messages-is-one-line"]),
        ("gate_problem reads the messages of a failed gate as given", build_findings, "as_given", FAILED_GATE[:3]),
    ]

    def problems(self, name):
        """What goes wrong in the case, or [] when it passes. A raise is a failure of the case, not an error of the run."""
        case = cb.load(cb.MC / "cases" / "write_report" / (name + ".json"))
        with tempfile.TemporaryDirectory() as tmp:
            try:
                out = write_report.run(copy.deepcopy(case["input"]), CONFIG, report_dir=tmp)
                md = Path(out["md_path"]).read_text(encoding="utf-8")
            except Exception as e:
                return [f"raised {type(e).__name__}"]
        found = []
        if cb.mismatch(case["expect"], out):
            found.append("the result differs")
        if section_of(md, case["md_section"]["heading"]) != case["md_section"]["lines"]:
            found.append("the section differs")
        return found

    def test_the_cases_pass_without_a_defect(self):
        for name in self.NAMES:
            self.assertEqual(self.problems(name), [], name)

    def test_each_planted_defect_fails_the_cases_that_name_it(self):
        for description, module, replacement, names in self.PLANTS:
            for name in names:
                with self.subTest(defect=description, case=name), mock.patch.object(module, "gate_messages_of", getattr(self, replacement)):
                    self.assertNotEqual(self.problems(name), [], f"the planted defect {description!r} passed the case {name!r}")


class MessagesOfAPartlyCheckedFinding(unittest.TestCase):
    """An investigation that checked only part of its write-up (status unavailable, the write-up kept) says in its messages
    which part: a cited tool with no call, a call only for another server, or only failed calls. The report shows them under
    the finding in the markdown and beside its status in the json (#537), and a stopped finding shows the messages of its
    investigation the same way. The messages are those of claude_cli.py; the tool names are made up. Each problems method
    gives [] when the report is right."""
    ORIGINAL = {"analyse": write_report.analyse, "render": write_report.render, "scrub": claude_cli.scrub}
    FINDING = "blocking-test-server-1"
    HEADING = "### blocking-test-server-1: numbers supported, partly checked (`unavailable`)"
    NEVER_CALLED = "the write-up cites test_tool_alpha, which the agent did not call, so that part is not checked"
    OTHER_SERVER = "the write-up cites test_tool_beta, which the agent did not call for this server, so that part is not checked"
    FAILED = "the write-up cites test_tool_gamma, whose call failed, so that part is not checked"

    def report(self, status, messages):
        doc = copy.deepcopy(FULL)
        for g in doc["investigations"]:
            if g["finding_id"] == self.FINDING:
                g["investigation"]["status"] = status
                if messages is not None:
                    g["investigation"]["messages"] = messages
        with tempfile.TemporaryDirectory() as tmp:
            out = write_report.run(doc, CONFIG, report_dir=tmp)
            if out.get("status") != "ok":
                return None, None, None
            return out, Path(out["md_path"]).read_text(encoding="utf-8"), Path(out["json_path"]).read_text(encoding="utf-8")

    def under_the_finding(self, md):
        lines = md.split("\n")
        if self.HEADING not in lines:
            return None
        rest = lines[lines.index(self.HEADING) + 1:]
        return rest[:next((i for i, line in enumerate(rest) if line.startswith("#")), len(rest))]

    def shown_problems(self, messages, want_lines, want_json):
        out, md, js = self.report("unavailable", messages)
        if out is None:
            return ["the report was not written"]
        problems = []
        under = self.under_the_finding(md)
        if under is None:
            problems.append("the heading does not say partly checked")
        elif not all(line in under for line in ["Not checked, as the investigation step said:"] + want_lines):
            problems.append(f"md: the lines under the finding are {under!r}")
        finding = next(f for f in json.loads(js)["findings"] if f["id"] == self.FINDING)
        keys = list(finding)
        if finding.get("investigation_messages") != want_json:
            problems.append(f"json: investigation_messages is {finding.get('investigation_messages')!r}")
        elif keys.index("investigation_messages") != keys.index("investigation_status") + 1:
            problems.append("json: investigation_messages is not beside investigation_status")
        return problems

    def never_called_problems(self):
        return self.shown_problems([self.NEVER_CALLED], [f"- `{self.NEVER_CALLED}`"], [self.NEVER_CALLED])

    def other_server_problems(self):
        return self.shown_problems([self.OTHER_SERVER], [f"- `{self.OTHER_SERVER}`"], [self.OTHER_SERVER])

    def failed_problems(self):
        return self.shown_problems([self.FAILED], [f"- `{self.FAILED}`"], [self.FAILED])

    def token_problems(self):
        """A message with a token-shaped value, HTML, an image link, backticks, ESC, a bidi override and a line feed, passed
        through the step's own hiding (claude_cli.scrub, which every output of the runner goes through) and then the report.
        The token is built at run time."""
        token = "".join(secrets.choice(string.ascii_letters + string.digits) for _ in range(40))
        raw = ("the write-up cites test_tool_" + token + " <b>x</b> ![i](https://example.com/p.png) `a` *b*"
               + chr(0x1b) + chr(0x202e) + "\nnext")
        given = claude_cli.scrub({"status": "unavailable", "messages": [raw]}, token)["messages"]
        out, md, js = self.report("unavailable", given)
        if out is None:
            return ["the report was not written"]
        problems = [f"{where}: the token shows" for where, text in (("md", md), ("json", js)) if token.casefold() in text.casefold()]
        line = "- ``the write-up cites test_tool_<token> <b>x</b> ![i](https://example.com/p.png) `a` *b* next``"
        under = self.under_the_finding(md) or []
        if line not in under:
            problems.append(f"md: the message line is not the escaped code span: {under!r}")
        if chr(0x1b) in md or chr(0x202e) in md:
            problems.append("md: a control or format character is written raw")
        finding = next(f for f in json.loads(js)["findings"] if f["id"] == self.FINDING)
        want = ["the write-up cites test_tool_<token> <b>x</b> ![i](https://example.com/p.png) `a` *b*" + chr(0x1b) + chr(0x202e) + "\nnext"]
        if finding.get("investigation_messages") != want:
            problems.append(f"json: investigation_messages is {finding.get('investigation_messages')!r}")
        if chr(0x1b) in js:
            problems.append("json: ESC is written raw")
        return problems

    def unchanged_problems(self):
        """A finding whose investigation is ok, or not ok with no message, comes out byte for byte as with no messages at
        all: no key in the json and no line in the markdown."""
        problems = []
        for status, messages in (("ok", [self.NEVER_CALLED]), ("unavailable", []), ("unavailable", "not a list")):
            out, md, js = self.report(status, messages)
            base, base_md, base_js = self.report(status, None)
            if out is None or base is None:
                problems.append(f"{status} {messages!r}: the report was not written")
            elif (md, js) != (base_md, base_js):
                problems.append(f"{status} {messages!r}: the report differs from the report with no messages")
            elif any("investigation_messages" in f for f in json.loads(js)["findings"]) or "as the investigation step said" in md:
                problems.append(f"{status} {messages!r}: a finding that is ok or has no message shows messages")
        return problems

    def report_of(self, changes, made_clean=(), unsupported=()):
        """The report of FULL with the investigation of each finding in changes updated with its fields (a field given as
        None is taken out). Each finding in made_clean gets the clean number check of FINDING and an uncut tool data, so
        that its numbers pass; the number check of each finding in unsupported found a number that is not in Lite's data."""
        doc = copy.deepcopy(FULL)
        clean = next(g for g in doc["investigations"] if g["finding_id"] == self.FINDING)["number_check"]
        for g in doc["investigations"]:
            for key, value in changes.get(g["finding_id"], {}).items():
                if value is None:
                    g["investigation"].pop(key, None)
                else:
                    g["investigation"][key] = value
            if g["finding_id"] in made_clean:
                g["investigation"]["tool_data_truncated"] = False
                g["number_check"] = copy.deepcopy(clean)
            if g["finding_id"] in unsupported:
                g["number_check"]["unsupported"] = [{"number": 42}]
        with tempfile.TemporaryDirectory() as tmp:
            out = write_report.run(doc, CONFIG, report_dir=tmp)
            if out.get("status") != "ok":
                return None, None, None
            return out, Path(out["md_path"]).read_text(encoding="utf-8"), Path(out["json_path"]).read_text(encoding="utf-8")

    @staticmethod
    def message_lines(md, finding_id):
        """The message lines under the heading of finding_id: None with no heading, [] with no "Not checked" line."""
        lines = md.split("\n")
        start = next((i for i, line in enumerate(lines) if line.startswith(f"### {finding_id}: ")), None)
        if start is None:
            return None
        rest = lines[start + 1:]
        rest = rest[:next((i for i, line in enumerate(rest) if line.startswith("#")), len(rest))]
        lead = "Not checked, as the investigation step said:"
        if lead not in rest:
            return []
        block = rest[rest.index(lead) + 2:]
        return block[:block.index("")] if "" in block else block

    # A partly checked finding (FINDING) and a stopped one (the fixture cut the tool data of cpu_regression, status unavailable).
    SHAPES = (("partly checked", "blocking-test-server-1"), ("stopped", "cpu_regression-test-server-1"))

    def long_problems(self):
        """One message of 5000 characters: the markdown line is its first 300 characters, the json keeps it whole."""
        start = "the write-up cites test_tool_long"
        long = start + "x" * (5000 - len(start))
        problems = []
        for label, finding_id in self.SHAPES:
            out, md, js = self.report_of({finding_id: {"status": "unavailable", "messages": [long]}})
            if out is None:
                problems.append(f"{label}: the report was not written")
                continue
            shown = self.message_lines(md, finding_id)
            if shown != [f"- `{long[:300]}`"]:
                problems.append(f"{label}: md: the message lines have {[len(line) for line in shown or []]} characters")
            finding = next(f for f in json.loads(js)["findings"] if f["id"] == finding_id)
            if finding.get("investigation_messages") != [long]:
                problems.append(f"{label}: json: {[len(m) for m in finding.get('investigation_messages') or []]} characters")
        return problems

    def many_problems(self):
        """25 messages: the markdown shows the first 9 and "and 16 more", 10 lines; the json keeps all 25."""
        many = [f"the write-up cites test_tool_{n:02d}, which the agent did not call, so that part is not checked" for n in range(1, 26)]
        problems = []
        for label, finding_id in self.SHAPES:
            out, md, js = self.report_of({finding_id: {"status": "unavailable", "messages": many}})
            if out is None:
                problems.append(f"{label}: the report was not written")
                continue
            shown = self.message_lines(md, finding_id)
            if shown != [f"- `{m}`" for m in many[:9]] + ["- `and 16 more`"]:
                problems.append(f"{label}: md: {len(shown or [])} message lines, the last {(shown or [''])[-1][:80]!r}")
            finding = next(f for f in json.loads(js)["findings"] if f["id"] == finding_id)
            if finding.get("investigation_messages") != many:
                problems.append(f"{label}: json: {len(finding.get('investigation_messages') or [])} messages")
        return problems

    def stopped_problems(self):
        """A stopped finding shows the messages of its investigation as a partly checked one does, under the same key: a cut
        tool data (status unavailable) with a cited tool that was not called, and a failed investigation (status error). A
        stopped finding with no message, or whose investigation is ok (stopped by the number check), has no key and no line."""
        cpu = "cpu_regression-test-server-1"
        shapes = (
            ("tool data cut", cpu, {"status": "unavailable", "messages": [self.NEVER_CALLED]}, (), [self.NEVER_CALLED]),
            ("investigation failed", self.FINDING, {"status": "error", "continue": False, "messages": [self.FAILED]}, (), [self.FAILED]),
            ("tool data cut, no message", cpu, {"status": "unavailable", "messages": []}, (), None),
            ("tool data cut, no list", cpu, {"status": "unavailable", "messages": None}, (), None),
            ("ok, stopped by the number check", self.FINDING, {"status": "ok", "messages": [self.NEVER_CALLED]}, (self.FINDING,), None))
        problems = []
        for label, finding_id, fields, unsupported, want in shapes:
            out, md, js = self.report_of({finding_id: fields}, unsupported=unsupported)
            if out is None:
                problems.append(f"{label}: the report was not written")
                continue
            finding = next(f for f in json.loads(js)["findings"] if f["id"] == finding_id)
            if finding.get("stopped") is not True:
                problems.append(f"{label}: the finding is not stopped: {finding.get('verdict')!r}")
            if finding.get("investigation_messages") != want:
                problems.append(f"{label}: json: investigation_messages is {finding.get('investigation_messages')!r}")
            elif want and list(finding).index("investigation_messages") != list(finding).index("investigation_status") + 1:
                problems.append(f"{label}: json: investigation_messages is not beside investigation_status")
            if self.message_lines(md, finding_id) != [f"- `{m}`" for m in want or []]:
                problems.append(f"{label}: md: the message lines are {self.message_lines(md, finding_id)!r}")
        return problems

    def own_messages_problems(self):
        """Three partly checked findings in one report: each shows only its own messages, and the last, with an empty list
        or no list, shows none (not the messages of the finding before it, nor those of the first investigation)."""
        ids = (self.FINDING, "deadlock-test-server-1", "cpu_regression-test-server-1")
        problems = []
        for last in ([], None):
            given = dict(zip(ids, ([self.NEVER_CALLED], [self.FAILED], last)))
            out, md, js = self.report_of({i: {"status": "unavailable", "messages": m} for i, m in given.items()}, made_clean=ids[1:])
            if out is None:
                problems.append(f"{last!r}: the report was not written")
                continue
            found = {f["id"]: f for f in json.loads(js)["findings"]}
            for i, m in given.items():
                if found[i].get("partly_checked") is not True or found[i].get("stopped") is not False:
                    problems.append(f"{last!r}: {i} is not partly checked")
                if found[i].get("investigation_messages") != (m or None):
                    problems.append(f"{last!r}: json: {i} has {found[i].get('investigation_messages')!r}")
                if self.message_lines(md, i) != [f"- `{x}`" for x in m or []]:
                    problems.append(f"{last!r}: md: {i} shows {self.message_lines(md, i)!r}")
        return problems

    @staticmethod
    def analyse_without_messages(doc):
        r = MessagesOfAPartlyCheckedFinding.ORIGINAL["analyse"](doc)
        for f in r["findings"]:
            f.pop("investigation_messages", None)
        return r

    @staticmethod
    def render_without_messages(r):
        return MessagesOfAPartlyCheckedFinding.ORIGINAL["render"](
            {**r, "findings": [{k: v for k, v in f.items() if k != "investigation_messages"} for f in r["findings"]]})

    @staticmethod
    def render_raw_messages(r):
        text = MessagesOfAPartlyCheckedFinding.ORIGINAL["render"](r)
        for f in r["findings"]:
            for m in write_report.clean_reasons(f.get("investigation_messages") or []):
                text = text.replace("- " + write_report.code(m), "- " + m)
        return text

    @staticmethod
    def analyse_keeps_every_message(doc):
        r = MessagesOfAPartlyCheckedFinding.ORIGINAL["analyse"](doc)
        for f in r["findings"]:
            f.setdefault("investigation_messages", ["a planted message"])
        return r

    @staticmethod
    def scrub_that_hides_nothing(value, token):
        return value

    @staticmethod
    def render_with_message_lines(lines_of):
        """A render that writes the message lines of each finding from lines_of(messages) in place of clean_reasons."""
        def render(r):
            text = MessagesOfAPartlyCheckedFinding.ORIGINAL["render"](r)
            lead = "Not checked, as the investigation step said:\n\n"
            for f in r["findings"]:
                if f.get("investigation_messages"):
                    shown = "".join(f"- {write_report.code(m)}\n" for m in write_report.clean_reasons(f["investigation_messages"]))
                    planted = "".join(f"- {write_report.code(m)}\n" for m in lines_of(f["investigation_messages"]))
                    text = text.replace(lead + shown, lead + planted, 1)
            return text
        return render

    @staticmethod
    def analyse_withholds_from_stopped(doc):
        r = MessagesOfAPartlyCheckedFinding.ORIGINAL["analyse"](doc)
        for f in r["findings"]:
            if f["stopped"]:
                f.pop("investigation_messages", None)
        return r

    @staticmethod
    def analyse_keys_a_stopped_ok_finding(doc):
        r = MessagesOfAPartlyCheckedFinding.ORIGINAL["analyse"](doc)
        by_id = {g["finding_id"]: write_report.step_output(g.get("investigation")) or {} for g in doc["investigations"]}
        for f in r["findings"]:
            messages = by_id.get(f["id"], {}).get("messages")
            if f["stopped"] and isinstance(messages, list) and messages:
                f["investigation_messages"] = [str(m) for m in messages]
        return r

    @staticmethod
    def analyse_carries_the_messages_before(doc):
        r = MessagesOfAPartlyCheckedFinding.ORIGINAL["analyse"](doc)
        before = None
        for f in r["findings"]:
            if f["partly_checked"] and "investigation_messages" not in f and before:
                f["investigation_messages"] = before
            before = f.get("investigation_messages")
        return r

    @staticmethod
    def analyse_reads_the_first_investigation(doc):
        r = MessagesOfAPartlyCheckedFinding.ORIGINAL["analyse"](doc)
        first = (write_report.step_output(doc["investigations"][0].get("investigation")) or {}).get("messages")
        for f in r["findings"]:
            f.pop("investigation_messages", None)
            if f["partly_checked"] and isinstance(first, list) and first:
                f["investigation_messages"] = [str(m) for m in first]
        return r

    PLANTS = [
        ("the json and the markdown drop the messages", write_report, "analyse", analyse_without_messages.__func__,
         ("never_called_problems", "other_server_problems", "failed_problems")),
        ("the markdown drops the messages", write_report, "render", render_without_messages.__func__,
         ("never_called_problems", "other_server_problems", "failed_problems")),
        ("the markdown writes the messages raw", write_report, "render", render_raw_messages.__func__, ("token_problems",)),
        ("the step hides no token", claude_cli, "scrub", scrub_that_hides_nothing.__func__, ("token_problems",)),
        ("a finding that is ok or has no message gets the key", write_report, "analyse", analyse_keeps_every_message.__func__,
         ("unchanged_problems",)),
        ("the markdown shows each message with no cut to 300 and no cap of 10 lines", write_report, "render",
         render_with_message_lines.__func__(lambda given: [str(m) for m in given]), ("long_problems", "many_problems")),
        ("the markdown keeps the cut to 300 and drops the cap of 10 lines", write_report, "render",
         render_with_message_lines.__func__(lambda given: [write_report.one_line(m, 300).rstrip() for m in given]), ("many_problems",)),
        ("the markdown keeps the cap of 10 lines and drops the cut to 300", write_report, "render",
         render_with_message_lines.__func__(lambda given: write_report.clean_reasons(given, None)), ("long_problems",)),
        ("a stopped finding gets no key", write_report, "analyse", analyse_withholds_from_stopped.__func__,
         ("stopped_problems", "long_problems", "many_problems")),
        ("a stopped finding whose investigation is ok gets the key", write_report, "analyse", analyse_keys_a_stopped_ok_finding.__func__,
         ("stopped_problems",)),
        ("a partly checked finding with no message gets the messages of the finding before it", write_report, "analyse",
         analyse_carries_the_messages_before.__func__, ("own_messages_problems",)),
        ("each partly checked finding gets the messages of the first investigation", write_report, "analyse",
         analyse_reads_the_first_investigation.__func__, ("own_messages_problems",)),
    ]

    def test_a_cited_tool_that_was_never_called(self):
        self.assertEqual(self.never_called_problems(), [])

    def test_a_cited_tool_called_only_for_another_server(self):
        self.assertEqual(self.other_server_problems(), [])

    def test_a_cited_tool_whose_calls_failed(self):
        self.assertEqual(self.failed_problems(), [])

    def test_a_message_with_a_token_and_markup_comes_out_hidden_and_escaped(self):
        self.assertEqual(self.token_problems(), [])

    def test_a_finding_that_is_ok_or_has_no_message_comes_out_as_before(self):
        self.assertEqual(self.unchanged_problems(), [])

    def test_a_long_message_is_cut_to_300_in_the_markdown_and_kept_whole_in_the_json(self):
        self.assertEqual(self.long_problems(), [])

    def test_25_messages_are_10_lines_in_the_markdown_and_all_25_in_the_json(self):
        self.assertEqual(self.many_problems(), [])

    def test_a_stopped_finding_shows_its_messages_unless_it_has_none_or_is_ok(self):
        self.assertEqual(self.stopped_problems(), [])

    def test_each_of_three_partly_checked_findings_shows_only_its_own_messages(self):
        self.assertEqual(self.own_messages_problems(), [])

    def test_each_planted_defect_fails_the_cases_that_name_it(self):
        for description, module, target, replacement, names in self.PLANTS:
            for name in names:
                with self.subTest(defect=description, case=name), mock.patch.object(module, target, replacement):
                    self.assertNotEqual(getattr(self, name)(), [], f"the planted defect {description!r} passed {name}")


class LowsOfIssue494(unittest.TestCase):
    """#494 items 4, 6 and 7: the label of a write-up with no number, a server name written as a code span, and the note above
    the parts that the agent could not check."""
    INV = {"continue": True, "result": {}, "tool_data_truncated": False}

    def test_a_write_up_with_no_number_is_stopped_by_the_number_check_and_not_one_that_could_not_run(self):
        # check_input always sends numbers_required true, so the number check answers empty with continue false and one message.
        refused = {"status": "empty", "continue": False, "unsupported": [], "checked": 0,
                   "messages": ["numbers_required is true and the report holds no number to look for."]}
        self.assertEqual(write_report.verdict(self.INV, None, refused),
                         ("stopped by the number check", True, "the write-up has no number, and the number check needs at least one to check"))
        # An answer that is no pass and no stop of the write-up stays one that could not run.
        for label, check in (("ok and continue false with no unsupported", {"status": "ok", "continue": False, "unsupported": []}),
                             ("error", {"status": "error", "continue": False, "unsupported": [], "messages": ["boom"]}),
                             ("empty with no checked count", {"status": "empty", "continue": False, "messages": ["the check was cancelled"]}),
                             ("empty with checked 3", {"status": "empty", "continue": False, "unsupported": [], "checked": 3}),
                             ("empty with continue missing", {"status": "empty", "unsupported": []}),
                             # field-1 round 1: an answer that is not the exact one the number check gives (an int 0 and an
                             # empty list) is not a stop of the write-up, so each of these fields is wrong by one.
                             ("empty with checked false", {"status": "empty", "continue": False, "unsupported": [], "checked": False}),
                             ("empty with checked 0.0", {"status": "empty", "continue": False, "unsupported": [], "checked": 0.0}),
                             ("empty with unsupported null", {"status": "empty", "continue": False, "unsupported": None, "checked": 0}),
                             ("empty with unsupported missing", {"status": "empty", "continue": False, "checked": 0})):
            with self.subTest(check=label):
                got = write_report.verdict(self.INV, None, check)
                self.assertEqual((got[0], got[1]), ("number check could not run", True))

    def test_the_heading_of_the_finding_says_stopped_by_the_number_check_for_a_write_up_with_no_number(self):
        doc = copy.deepcopy(FULL)
        for g in doc["investigations"]:
            if g["finding_id"] == "blocking-test-server-1":
                g["number_check"] = {"status": "empty", "continue": False, "unsupported": [], "checked": 0, "messages": ["no number"]}
        with tempfile.TemporaryDirectory() as tmp:
            out = write_report.run(doc, CONFIG, report_dir=tmp)
            lines = Path(out["md_path"]).read_text(encoding="utf-8").splitlines()
        self.assertIn("### blocking-test-server-1: STOPPED: stopped by the number check", lines)

    def test_a_server_name_with_markdown_or_html_is_a_code_span_on_each_line_that_names_it(self):
        hostile = "[x](https://example.com/a)<b>y</b>"
        doc = copy.deepcopy(FULL)
        build = doc["build"]["output"] if "output" in doc["build"] else doc["build"]
        for srv in doc["servers"]:
            if srv["server"] == "test-server-1":
                srv["server"] = hostile
        for key in ("findings", "nothing_found", "could_not_check", "not_investigated"):
            for x in build[key]:
                if x["server"] == "test-server-1":
                    x["server"] = hostile
        with tempfile.TemporaryDirectory() as tmp:
            out = write_report.run(doc, CONFIG, report_dir=tmp)
            self.assertEqual(out["status"], "ok", out)
            lines = Path(out["md_path"]).read_text(encoding="utf-8").splitlines()
        self.assertTrue(any(l.startswith(f"- `{hostile}`: ") for l in lines), "the collection health line")
        self.assertIn(f"Server `{hostile}`, kind blocking.", lines)
        self.assertEqual([l for l in lines if hostile in l and f"`{hostile}`" not in l], [])

    def test_a_server_name_with_backticks_gets_a_longer_fence(self):
        self.assertEqual(write_report.name_text("a`b"), "``a`b``")
        self.assertEqual(write_report.name_text("`a``"), "``` `a`` ```")

    def test_the_parts_that_could_not_be_checked_stand_under_a_note_that_their_numbers_were_not_checked(self):
        doc = copy.deepcopy(FULL)
        for g in doc["investigations"]:
            if g["finding_id"] == "blocking-test-server-1":
                g["investigation"]["result"]["could_not_check"] = [{"part": "get_deadlocks, 9999 rows", "tool_status": "not_called"}]
        with tempfile.TemporaryDirectory() as tmp:
            out = write_report.run(doc, CONFIG, report_dir=tmp)
            lines = Path(out["md_path"]).read_text(encoding="utf-8").splitlines()
        note = lines.index("Could not check, as the agent named each part (these names were not checked for numbers):")
        self.assertEqual(lines[note:note + 3], [lines[note], "", "- Could not check `get_deadlocks, 9999 rows`: `not_called`"])

    def test_an_empty_list_of_parts_that_could_not_be_checked_has_no_note(self):
        doc = copy.deepcopy(FULL)
        for g in doc["investigations"]:
            if g["finding_id"] == "blocking-test-server-1":
                g["investigation"]["result"]["could_not_check"] = []
        with tempfile.TemporaryDirectory() as tmp:
            out = write_report.run(doc, CONFIG, report_dir=tmp)
            lines = Path(out["md_path"]).read_text(encoding="utf-8").splitlines()
        self.assertEqual([l for l in lines if l.startswith("Could not check")], [])

    # field-2 round 2: a history of ok or empty that was not stored ends the night incomplete, so the report must say so. Only
    # `stored` the boolean true is stored: false, text, a missing key and anything else are not.
    def since_the_last_run(self, history):
        doc = copy.deepcopy(FULL)
        doc["history"] = history
        with tempfile.TemporaryDirectory() as tmp:
            out = write_report.run(doc, CONFIG, report_dir=tmp)
            return section_of(Path(out["md_path"]).read_text(encoding="utf-8"), "## Since the last run")

    def not_stored_problems(self):
        quiet = ["", "Nothing to report from the history.", ""]
        said = ["", "Nothing to report from the history.", "", "The history was not stored.", ""]
        problems = []
        for label, history, want in (
                ("ok, stored true", {"status": "ok", "complete": True, "stored": True, "reasons": [], "report": []}, quiet),
                ("ok, stored false", {"status": "ok", "complete": True, "stored": False, "reasons": [], "report": []}, said),
                ("empty, stored the text true", {"status": "empty", "complete": True, "stored": "true", "reasons": [], "report": []}, said),
                ("ok, stored missing", {"status": "ok", "complete": True, "reasons": [], "report": []}, said),
                ("ok, one line and stored false", {"status": "ok", "complete": True, "stored": False, "reasons": [], "report": ["New: blocking"]},
                 ["", "- `New: blocking`", "", "The history was not stored.", ""])):
            got = self.since_the_last_run(history)
            if got != want:
                problems.append(f"{label}: {got}")
        return problems

    @staticmethod
    def render_that_never_says_not_stored(r):
        return LowsOfIssue494.ORIGINAL_RENDER(r).replace("\nThe history was not stored.", "")

    ORIGINAL_RENDER = write_report.render
    PLANTS = [("the check of stored is dropped from the ok and empty branch", write_report, "render",
               render_that_never_says_not_stored.__func__, ("not_stored_problems",))]

    def test_an_ok_or_empty_history_that_was_not_stored_says_so_and_a_stored_one_does_not(self):
        self.assertEqual(self.not_stored_problems(), [])

    def test_each_planted_defect_fails_the_cases_that_name_it(self):
        for description, module, target, replacement, names in self.PLANTS:
            for name in names:
                with self.subTest(defect=description, case=name), mock.patch.object(module, target, replacement):
                    self.assertNotEqual(getattr(self, name)(), [], f"the planted defect {description!r} passed {name}")


class ServerNameWhiteSpace(unittest.TestCase):
    """#621: a server name shows distinctly in the report whatever white space or backslash it holds, and the json keeps it exact.
    code() joins runs of white space, trims both ends and writes (empty) for a blank text, so name_text writes the white space that
    code() would change as its escape, a backslash as two only where it would read as the start of an escape, a blank name as NO_NAME
    and an entry with no server as NO_SERVER, and a name cut at NAME_LIMIT has the mark (cut) after its code span. The lines of the
    left out and partly checked banners and the history lines write a name the same way. Each case wants its own exact line."""
    ORIGINAL = write_report.name_text
    ORIGINAL_WRITTEN = mc_common.written
    ORIGINAL_HISTORY_LINE = write_report.history_line
    ORIGINAL_RENDER = write_report.render

    WHITE = [  # (what the name is, the name, the text of the line before the colon)
        ("a space at the start", " a", "`\\u0020a`"),
        ("a space at the end", "a ", "`a\\u0020`"),
        ("two spaces inside", "a  b", "`a\\u0020\\u0020b`"),
        ("three spaces inside", "a   b", "`a\\u0020\\u0020\\u0020b`"),
        ("one space", " ", "`\\u0020`"),
        ("two spaces", "  ", "`\\u0020\\u0020`"),
        ("a no-break space at the end", "sql01\u00a0", "`sql01\\u00a0`"),
        ("a no-break space at the start", "\u00a0sql01", "`\\u00a0sql01`"),
        ("an ideographic space inside", "sql\u300001", "`sql\\u300001`"),
        ("a no-break space beside a space", "a \u00a0b", "`a\\u0020\\u00a0b`"),
        ("a tab inside", "a\tb", "`a\\u0009b`"),
        ("a space beside a tab", "a \tb", "`a \\u0009b`"),
        ("one space between two characters", "sql 01", "`sql 01`"),
        ("one space between two spaces of another kind", "a\u2003 \u2003b", "`a\\u2003\\u0020\\u2003b`"),
        ("a name with no white space", "sql01", "`sql01`"),
    ]
    BLANK = [
        ("a blank name", "", "*(no name)*"),
        ("a server named (empty)", "(empty)", "`(empty)`"),
        ("a server named (no name)", "(no name)", "`(no name)`"),
    ]
    BACKSLASH = [
        ("a backslash in an instance name", "host\\inst", "`host\\inst`"),
        ("a backslash before U and letters that are not 8 hex digits", "HOST\\UAT1", "`HOST\\UAT1`"),
        ("a backslash before u and fewer than 4 hex digits", "a\\u00zz", "`a\\u00zz`"),
        ("a backslash before U and 7 hex digits", "\\U0001f60", "`\\U0001f60`"),
        ("a backslash before a space", "a\\ b", "`a\\ b`"),
        ("a trailing backslash", "host\\", "`host\\`"),
        ("a lone backslash", "\\", "`\\`"),
        ("the text of the escape of a space", "a\\u0020b", "`a\\\\u0020b`"),
        ("a real space where the text of its escape was", "a b", "`a b`"),
        ("a backslash before a space at the end", "a\\ ", "`a\\\\\\u0020`"),
        ("a backslash before a no-break space", "\\\u00a0", "`\\\\\\u00a0`"),
        ("the text of the escape of a no-break space", "\\u00a0", "`\\\\u00a0`"),
        ("the text of that escape in upper case hex digits", "x\\u00A0y", "`x\\\\u00A0y`"),
        ("the text of an escape of 8 hex digits", "\\U0001f600", "`\\\\U0001f600`"),
        ("the text of an escape of 8 upper case hex digits", "\\U0001F600", "`\\\\U0001F600`"),
        ("a backslash before a tab", "a\\\tb", "`a\\\\\\u0009b`"),
        ("a backslash before u and 3 hex digits then a letter", "\\u123x", "`\\u123x`"),
        ("a backslash before a backslash and u and 3 hex digits then a letter", "\\\\u123x", "`\\\\\\u123x`"),
        ("two backslashes then x", "\\\\x", "`\\\\\\x`"),
        ("two backslashes then the text of an escape", "\\\\u0020", "`\\\\\\\\u0020`"),
    ]
    CUT = [
        ("127 characters are not cut", "s" * 127, "`" + "s" * 127 + "`"),
        ("129 characters are cut at 128", "s" * 129, "`" + "s" * 128 + "` (cut)"),
        ("a space and a letter after 127 characters", "s" * 127 + " x", "`" + "s" * 127 + "` (cut)"),
        ("a space last after 127 characters", "s" * 127 + " ", "`" + "s" * 127 + "` (cut)"),
        ("an escape that would pass the limit is left out whole", "s" * 125 + "\n", "`" + "s" * 125 + "` (cut)"),
        ("an escape that ends at the limit stays, with no mark", "s" * 122 + "\n", "`" + "s" * 122 + "\\u000a`"),
        ("a line feed and a space at the end of 118 characters", "s" * 118 + "\n ", "`" + "s" * 118 + "\\u000a` (cut)"),
        ("a line feed at the end of 118 characters", "s" * 118 + "\n", "`" + "s" * 118 + "\\u000a`"),
        ("a doubled backslash at the cut is left out whole", "s" * 127 + "\\\\x", "`" + "s" * 127 + "` (cut)"),
        ("a doubled backslash that ends at the limit stays", "s" * 126 + "\\\\x", "`" + "s" * 126 + "\\\\` (cut)"),
        ("a single backslash at the limit stays", "s" * 127 + "\\x", "`" + "s" * 127 + "\\` (cut)"),
    ]
    BANNER_NAMES = [  # field-1's eleven names: the second server of a build that went on, the name as the banner writes it
        ("a plain name", "a", "`a`"),
        ("a space at the start", " a", "`\\u0020a`"),
        ("a space at the end", "a ", "`a\\u0020`"),
        ("a no-break space at the end", "a\u00a0", "`a\\u00a0`"),
        ("two spaces inside", "a  b", "`a\\u0020\\u0020b`"),
        ("one space inside", "a b", "`a b`"),
        ("a blank name", "", "*(no name)*"),
        ("one space", " ", "`\\u0020`"),
        ("a server named (empty)", "(empty)", "`(empty)`"),
        ("the text of an escape", "a\\u0020b", "`a\\\\u0020b`"),
        ("a backslash before a space", "a\\ b", "`a\\ b`"),
    ]
    LEFT_OUT = "**The list of findings is incomplete (status `ok`). A server that the build left out was not checked: {}.**"
    PARTLY = "**The list of findings is incomplete (status `ok`). 1 server had a category with no result from build_findings: {}.**"
    HISTORY_SERVERS = [  # (what, the server, the server as a history line writes it)
        ("one space inside", "db a", "db a"),
        ("two spaces inside", "db  a", "db\\u0020\\u0020a"),
        ("a tab inside", "db\ta", "db\\u0009a"),
        ("the text of an escape", "db\\u0020a", "db\\\\u0020a"),
        ("an instance name", "HOST\\INST", "HOST\\INST"),
    ]

    @staticmethod
    def run_doc(doc):
        with tempfile.TemporaryDirectory() as tmp:
            out = write_report.run(doc, CONFIG, report_dir=tmp)
            assert out["status"] == "ok", out
            md = Path(out["md_path"]).read_text(encoding="utf-8")
            js = json.loads(Path(out["json_path"]).read_text(encoding="utf-8"))
        return md, js

    @classmethod
    def health(cls, names):
        """The md lines that start with "- " under "Collection health", and the names of collection_health in the json, for a
        report whose first servers have these names."""
        doc = copy.deepcopy(FULL)
        for entry, name in zip(doc["servers"], names):
            entry["server"] = name
        md, js = cls.run_doc(doc)
        return ([l for l in section_of(md, "## Collection health") if l.startswith("- ")],
                [g["server"] for g in js["collection_health"]])

    @classmethod
    def problems(cls, cases):
        found = []
        for what, name, want in cases:
            lines, kept = cls.health([name])
            if len(lines) != len(kept) or not lines[0].startswith(f"- {want}: "):
                found.append(f"{what}: wanted a line that starts '- {want}: ', got {lines[:1]}")
            if kept[0] != name:
                found.append(f"{what}: the json holds {kept[0]!r}")
        return found

    def white_problems(self):
        return self.problems(self.WHITE)

    def blank_problems(self):
        return self.problems(self.BLANK)

    def backslash_problems(self):
        return self.problems(self.BACKSLASH)

    def cut_problems(self):
        return self.problems(self.CUT)

    def banner_problems(self):
        """The banner of a server left out and the banner of a server named for one category, for each name of BANNER_NAMES as the
        second server of a build that went on: the one banner line, and the json with the exact name."""
        found = []
        s1 = BuildWentOn.SERVER_1
        for how, template, key in (("left out", self.LEFT_OUT, "servers_left_out"), ("partly checked", self.PARTLY, "servers_partly_checked")):
            lines_of_all = []
            for what, name, shown in self.BANNER_NAMES:
                doc = BuildWentOn.base((s1, name))
                nothing_found = doc["build"]["nothing_found"]
                doc["build"]["nothing_found"] = [x for x in nothing_found if x["server"] == s1 or (how == "partly checked" and x["category"] == "blocking")]
                md, js = self.run_doc(doc)
                banners = [l for l in md.split("\n") if l.startswith(BuildWentOn.BANNER)]
                lines_of_all += banners
                if banners != [template.format(shown)]:
                    found.append(f"{how}, {what}: wanted {template.format(shown)!r}, got {banners}")
                if js[key] != [name]:
                    found.append(f"{how}, {what}: the json holds {js[key]!r}")
            if len(set(lines_of_all)) != len(self.BANNER_NAMES):
                found.append(f"{how}: {len(self.BANNER_NAMES)} names gave {len(set(lines_of_all))} distinct banner lines")
        return found

    def history_problems(self):
        """The history lines the component builds for a server, as `New: {kind} on {server} ({server}/{kind}).`, in the form of
        an ok history and of a history that could not be compared: each line as the report writes it, the json exact."""
        found = []
        for status in ("ok", "unavailable"):
            for what, server, shown in self.HISTORY_SERVERS:
                line = f"New: deadlock on {server} ({server}/deadlock)."
                want = f"- `New: deadlock on {shown} ({shown}/deadlock).`"
                doc = copy.deepcopy(FULL)
                doc["history"] = {"status": status, "complete": True, "stored": True, "reasons": [], "report": [line]}
                md, js = self.run_doc(doc)
                got = [l for l in section_of(md, "## Since the last run") if l.startswith("- `")]
                if got != [want]:
                    found.append(f"{status}, {what}: wanted {want!r}, got {got}")
                if js["history"]["report"] != [line]:
                    found.append(f"{status}, {what}: the json holds {js['history']['report']!r}")
        long_line = "New: " + "s" * 500
        doc = copy.deepcopy(FULL)
        doc["history"] = {"status": "ok", "complete": True, "stored": True, "reasons": [], "report": [long_line]}
        md, js = self.run_doc(doc)
        got = [l for l in section_of(md, "## Since the last run") if l.startswith("- `")]
        if got != ["- `New: " + "s" * 395 + "` (cut)"]:
            found.append(f"a line past 400 characters: {[x[:20] + '... ' + x[-12:] for x in got]}")
        if js["history"]["report"] != [long_line]:
            found.append("a line past 400 characters: the json is not exact")
        return found

    SERVERS_OF_REASONS = ("db a", "db  a")  # two spaces in the second: code() would join them, so the two would show the same

    def reasons_of_the_history(self, blind):
        """What the component says of two servers that each have an unavailable deadlock read, through sources_of and
        finding_history.evaluate: `blind` False reads the other kinds as empty (an ok history that is not complete), True leaves them
        unread (nothing could be compared)."""
        r = {"findings": [], "not_investigated": [], "nothing_found": [],
             "could_not_check": [{"server": s, "category": "deadlock", "status": "unavailable"} for s in self.SERVERS_OF_REASONS],
             "collection_health": [{"server": s} for s in self.SERVERS_OF_REASONS]}
        if not blind:
            r["nothing_found"] = [{"server": s, "category": k} for s in self.SERVERS_OF_REASONS for k in ("blocking", "cpu_regression")]
        return finding_history.evaluate({
            "workflow": "morning-check", "run_key": "2026-01-15", "checked_at": "2026-01-15T03:12:44Z",
            "sources": finding_history_step.sources_of(r), "findings": [], "retired": [], "history": None})

    def history_reason_problems(self):
        """The reasons of "Since the last run" name the source as `<server>/<kind>`, so each is written like a history line: two
        servers that differ only in white space show two different lines, for a history that is ok, unavailable and error, and the
        json keeps each reason exact. The component gives no error with reasons like these, so error is the status of the step
        that stopped, with the reasons of the unavailable answer."""
        found = []
        for status, blind in (("ok", False), ("unavailable", True), ("error", True)):
            out = self.reasons_of_the_history(blind)
            reasons = out["reasons"]
            if out["status"] != ("ok" if status == "ok" else "unavailable"):
                found.append(f"{status}: the component gave {out['status']}")
            doc = copy.deepcopy(FULL)
            doc["history"] = {"status": status, "complete": out["complete"], "stored": True, "reasons": reasons, "report": out["report"]}
            md, js = self.run_doc(doc)
            want = ["- `" + x.replace("db  a/", "db\\u0020\\u0020a/") + "`" for x in reasons]
            got = [l for l in section_of(md, "## Since the last run") if l.startswith("- `")]
            if got != want:
                found.append(f"{status}: wanted {want}, got {got}")
            if len(set(got)) != len(reasons) or len(reasons) < 2:
                found.append(f"{status}: {len(reasons)} reasons gave {len(set(got))} distinct lines")
            if js["history"]["reasons"] != reasons:
                found.append(f"{status}: the json holds {js['history']['reasons']!r}")
        return found

    BUILD_NAMES = [  # (what, the name the build checked, the name it could not check, the second name as the build message writes it)
        ("two spaces against one", "db a", "db  a", "db\\u0020\\u0020a"),
        ("the text of the escape of a tab against a tab", "db\ta", "db\\u0009a", "db\\\\u0009a"),
        ("a no-break space against a space", "db a", "db\u00a0a", "db\\u00a0a"),
        # #650: a name that ends in " (cut)" against a name whose cut writes the mark. A name is cut at 128 characters after its own
        # escapes, and each pair reads the same in a message when the space of the closing " (cut)" is not written as an escape.
        ("a name that ends in (cut) against a name cut after a space", "s" * 122 + " (cut)", "s" * 122 + " \x01", "s" * 122 + " (cut)"),
        ("a name that ends in (cut) against a name cut inside an escape", "s" * 122 + " (cut)", "s" * 122 + "\U000e0001tail", "s" * 122 + " (cut)"),
        ("a shorter name that ends in (cut) against a name cut after a space", "s" * 121 + " (cut)", "s" * 121 + " \U000e0001", "s" * 121 + " (cut)"),
    ]
    BUILD_CATEGORIES = ("deadlock", "blocking", "cpu_regression")

    def build_message_problems(self):
        """#650: the first server has a gate and a nothing found entry for each category, and the second has no gate, so build_findings
        gives it a could_not_check entry and a message for each category. The report writes each message in one code span, which joins
        white space, so the message must carry the second name in a form that the span keeps: the line names the second server as
        the report's other lines write it and never as the first. The json keeps both names and the messages exact."""
        found = []
        for what, checked, unchecked, shown in self.BUILD_NAMES:
            out = build_findings.run({"servers": [{"server": unchecked}], "window_end": "2026-01-15T06:00:00Z", "window_hours": 6}, CONFIG)
            doc = BuildWentOn.base((checked,))
            doc["servers"].append({"server": unchecked})
            doc["build"] = dict(doc["build"], status=out["status"], **{"continue": out["continue"]},
                                could_not_check=out["could_not_check"], messages=out["messages"])
            md, js = self.run_doc(doc)
            got = [l for l in md.split("\n") if l.startswith("- Build message:")]
            # The report cuts a message at 200 characters, so a long name leaves the end of the longest reason out.
            want = ["- Build message: `" + f"{shown} {c}: could not check. no gate result was given for this server"[:200] + "`"
                    for c in self.BUILD_CATEGORIES]
            if got != want:
                found.append(f"{what}: wanted {want}, got {got}")
            # The messages are text before the report's code span joins any white space, so a space that a cut leaves last shows here.
            plain = [f"{shown} {c}: could not check. no gate result was given for this server" for c in self.BUILD_CATEGORIES]
            if out["messages"] != plain:
                found.append(f"{what}: the messages are {out['messages']}, wanted {plain}")
            if mc_common.name_text(checked) == shown:
                found.append(f"{what}: the name the build checked is written as {shown!r} too, so the two read as one")
            if js["build_messages"] != out["messages"] or {c["server"] for c in js["could_not_check"]} != {unchecked}:
                found.append(f"{what}: the json does not keep the build exact")
        return found

    def none_problems(self):
        found = []
        if write_report.name_text(None) != "*(no server)*":
            found.append(f"None shows as {write_report.name_text(None)!r}")
        if write_report.name_text("None") != "`None`":
            found.append(f"a server named None shows as {write_report.name_text('None')!r}")
        return found

    @staticmethod
    def unwrap(span):
        """The text inside a code span as code() writes it: the fence, and one space each side when the text starts or ends with a
        backtick. A written name never starts with a space, because a space at either end is its escape."""
        fence = len(span) - len(span.lstrip("`"))
        inner = span[fence:len(span) - fence]
        return inner[1:-1] if inner.startswith(" ") else inner

    DECODE = re.compile(r"\\\\|\\u([0-9a-fA-F]{4})|\\U([0-9a-fA-F]{8})")

    @classmethod
    def decode(cls, text):
        """The rule that the written text allows: `\\\\` is one backslash, `\\uXXXX` and `\\UXXXXXXXX` are the character with that
        code point, and any other backslash is itself."""
        out, i = [], 0
        while i < len(text):
            m = cls.DECODE.match(text, i)
            if m is None:
                out.append(text[i])
                i += 1
            elif m.group(0) == "\\\\":
                out.append("\\")
                i = m.end()
            else:
                out.append(chr(int(m.group(1) or m.group(2), 16)))
                i = m.end()
        return "".join(out)

    def decode_problems(self):
        """Every name of the cases that is not cut and not blank reads back to the exact name from what name_text writes."""
        names = [name for table in (self.WHITE, self.BLANK, self.BACKSLASH, self.CUT, self.BANNER_NAMES)
                 for _, name, shown in table if name and not shown.endswith("(cut)")]
        names += ["a`b", "`a``", "``", "\\\\", "\\\\\\", "\\\t", "\\\n x", "x\\\\\\u0020", "\U0001f600\\\U0001f600", "a\\u0020 \\u0020b"]
        found = []
        for name in names:
            back = self.decode(self.unwrap(write_report.name_text(name)))
            if back != name:
                found.append(f"{name!r} is written as {write_report.name_text(name)!r}, which reads back as {back!r}")
        return found

    def test_white_space_that_the_code_span_would_join_trim_or_replace_is_written_as_its_escape(self):
        self.assertEqual(self.white_problems(), [])

    def test_a_blank_name_shows_as_no_name_in_italics_and_a_real_name_never_does(self):
        self.assertEqual(self.blank_problems(), [])

    def test_a_backslash_is_written_as_two_only_where_it_would_read_as_the_start_of_an_escape(self):
        self.assertEqual(self.backslash_problems(), [])

    def test_a_name_cut_for_length_has_the_mark_and_the_cut_never_splits_an_escape_or_a_doubled_backslash(self):
        self.assertEqual(self.cut_problems(), [])
        # Two names that agree in the written characters up to the cut show the same, with the mark, and the json keeps them apart.
        lines, kept = self.health(["s" * 127 + " x", "s" * 127 + " y"])
        self.assertEqual(kept[:2], ["s" * 127 + " x", "s" * 127 + " y"])
        self.assertEqual([l.split(": ", 1)[0] for l in lines[:2]], ["- `" + "s" * 127 + "` (cut)"] * 2)
        # A name that is cut never shows as the shorter name that is its start.
        lines, _ = self.health(["s" * 127, "s" * 127 + " x"])
        self.assertNotEqual(lines[0].split(": ", 1)[0], lines[1].split(": ", 1)[0])

    def test_the_banners_of_a_server_left_out_and_a_server_partly_checked_write_the_name_the_same_way(self):
        self.assertEqual(self.banner_problems(), [])

    def test_the_history_lines_write_the_server_name_the_same_way(self):
        self.assertEqual(self.history_problems(), [])

    def test_the_reasons_of_the_history_write_the_server_name_the_same_way(self):
        self.assertEqual(self.history_reason_problems(), [])

    def test_an_entry_with_no_server_shows_as_no_server_and_never_as_a_server_named_none(self):
        self.assertEqual(self.none_problems(), [])

    def test_the_written_name_reads_back_to_the_exact_name(self):
        self.assertEqual(self.decode_problems(), [])

    def test_names_that_differ_only_in_white_space_show_as_different_lines(self):
        for names in (["sql01", "sql01 ", "sql01\u00a0"], ["sql 01", "sql  01", "sql\u300001"], ["", " ", "(empty)"]):
            with self.subTest(names=ascii(names)):
                lines, kept = self.health(names)
                self.assertEqual(kept, names)
                heads = [l.split(": ", 1)[0] for l in lines]
                self.assertEqual(len(set(heads)), 3, lines)
        lines, _ = self.health(["sql01", "sql01 "])
        self.assertEqual([l.split(": ", 1)[0] for l in lines[:2]], ["- `sql01`", "- `sql01\\u0020`"])

    @staticmethod
    def without_the_escape(name):
        return mc_common.NO_NAME if not name else write_report.code(mc_common.shown(name, mc_common.NAME_LIMIT))

    @staticmethod
    def with_empty_for_blank(name):
        return write_report.code("") if not name else ServerNameWhiteSpace.ORIGINAL(name)

    @staticmethod
    def with_one_backslash(name):
        return ServerNameWhiteSpace.ORIGINAL(name).replace("\\\\", "\\")

    @staticmethod
    def none_as_text(name):
        return ServerNameWhiteSpace.ORIGINAL("None" if name is None else name)

    @staticmethod
    def every_backslash_doubled(text):
        return ["\\\\" if p == "\\" else p for p in ServerNameWhiteSpace.ORIGINAL_WRITTEN(text)]

    @staticmethod
    def cut_in_the_middle_of_a_piece(text, limit):
        joined = "".join(ServerNameWhiteSpace.ORIGINAL_WRITTEN(text))
        return joined[:limit], len(joined) > limit

    @staticmethod
    def history_line_as_code(line, limit=400):
        return write_report.code(line)

    @staticmethod
    def render_with_one_history_reason_as_code(r):
        md = ServerNameWhiteSpace.ORIGINAL_RENDER(r)
        reasons = r["history"]["reasons"][:1]
        return "\n".join(("- " + write_report.code(reasons[0]) if reasons and line == "- " + ServerNameWhiteSpace.ORIGINAL_HISTORY_LINE(reasons[0])
                          else line) for line in md.split("\n"))

    @staticmethod
    def render_with_the_old_left_out_banner(r):
        md = ServerNameWhiteSpace.ORIGINAL_RENDER(r)
        now = ", ".join(ServerNameWhiteSpace.ORIGINAL(n) for n in r["servers_left_out"][:5])
        old = ", ".join(write_report.code(n, 80) for n in r["servers_left_out"][:5])
        return md.replace("was not checked: " + now, "was not checked: " + old)

    @staticmethod
    def render_with_the_old_partly_checked_banner(r):
        md = ServerNameWhiteSpace.ORIGINAL_RENDER(r)
        now = ", ".join(ServerNameWhiteSpace.ORIGINAL(n) for n in r["servers_partly_checked"][:5])
        old = ", ".join(write_report.code(n, 80) for n in r["servers_partly_checked"][:5])
        return md.replace("from build_findings: " + now, "from build_findings: " + old)

    @staticmethod
    def written_with_the_space_of_a_closing_mark(text):
        pieces = ServerNameWhiteSpace.ORIGINAL_WRITTEN(text)
        if text.endswith(mc_common.CUT_MARK):
            pieces[len(text) - len(mc_common.CUT_MARK)] = " "
        return pieces

    @staticmethod
    def message_name_with_the_space_before_the_mark(server):
        text, cut = mc_common.cut_text(str(server), mc_common.NAME_LIMIT)
        return text + (mc_common.CUT_MARK if cut else "")

    @staticmethod
    def message_name_as_shown(server):
        return mc_common.shown(server, mc_common.NAME_LIMIT)

    PLANTS = [  # (what is wrong, the name in write_report (or in the module of MODULE_OF) that is replaced, its replacement, the cases that must fail)
        ("the white space is not written as an escape", "name_text", without_the_escape.__func__, ("white_problems", "banner_problems")),
        ("a blank name shows as (empty) again", "name_text", with_empty_for_blank.__func__, ("blank_problems", "banner_problems")),
        ("a backslash is written as one", "name_text", with_one_backslash.__func__, ("backslash_problems", "decode_problems")),
        ("every backslash is written as two", "written", every_backslash_doubled.__func__, ("backslash_problems", "banner_problems")),
        ("a backslash before a backslash or an escape that was written is not doubled", "ESCAPE_LOOKALIKE",
         re.compile(r"u[0-9a-fA-F]{4}|U[0-9a-fA-F]{8}"), ("backslash_problems",)),
        ("a backslash before the text of an escape in upper case hex digits is not doubled", "ESCAPE_LOOKALIKE",
         re.compile(r"\\|u[0-9a-f]{4}|U[0-9a-f]{8}"), ("backslash_problems",)),
        ("a backslash before the text of an escape of 8 hex digits is not doubled", "ESCAPE_LOOKALIKE",
         re.compile(r"\\|u[0-9a-fA-F]{4}"), ("backslash_problems",)),
        ("a name that was cut has no mark", "CUT_MARK", "", ("cut_problems",)),
        ("the cut keeps half of a doubled backslash and of an escape", "cut_text", cut_in_the_middle_of_a_piece.__func__, ("cut_problems",)),
        ("the banner of a server left out writes the name as code(n, 80)", "render", render_with_the_old_left_out_banner.__func__, ("banner_problems",)),
        ("the banner of a partly checked server writes the name as code(n, 80)", "render", render_with_the_old_partly_checked_banner.__func__, ("banner_problems",)),
        ("a history line is written as code(line)", "history_line", history_line_as_code.__func__, ("history_problems",)),
        ("one reason of the history is written as code(x)", "render", render_with_one_history_reason_as_code.__func__, ("history_reason_problems",)),
        ("no server shows as the text None", "name_text", none_as_text.__func__, ("none_problems",)),
        ("the build message writes the name with mc.shown alone", "message_name", message_name_as_shown.__func__, ("build_message_problems",)),
        ("the space of a closing (cut) in a name is not written as an escape", "written", written_with_the_space_of_a_closing_mark.__func__,
         ("build_message_problems",)),
        ("a cut that leaves a space last keeps it before the mark in a message", "message_name",
         message_name_with_the_space_before_the_mark.__func__, ("build_message_problems",)),
        ("a backslash before u and 3 hex digits is doubled", "ESCAPE_LOOKALIKE", re.compile(r"\\|u[0-9a-fA-F]{3}|U[0-9a-fA-F]{8}"),
         ("backslash_problems",)),
    ]
    # #650: where each name of PLANTS lives when it is not in write_report: `written` and the rest of the rule of the names are in mc_common.
    MODULE_OF = {"written": mc_common, "cut_text": mc_common, "CUT_MARK": mc_common, "ESCAPE_LOOKALIKE": mc_common,
                 "message_name": build_findings}

    def test_the_cases_pass_without_a_defect(self):
        for name in ("white_problems", "blank_problems", "backslash_problems", "cut_problems", "banner_problems", "history_problems",
                     "history_reason_problems", "none_problems", "decode_problems", "build_message_problems"):
            self.assertEqual(getattr(self, name)(), [], name)

    def test_each_planted_defect_fails_the_cases_that_name_it(self):
        for description, target, replacement, names in self.PLANTS:
            for name in names:
                with self.subTest(defect=description, case=name), mock.patch.object(self.MODULE_OF.get(target, write_report), target, replacement):
                    self.assertNotEqual(getattr(self, name)(), [], f"the planted defect {description!r} passed {name}")

    def test_the_build_message_writes_each_name_so_that_the_report_line_tells_the_two_apart(self):
        self.assertEqual(self.build_message_problems(), [])


class TokenInTheGatesOfTheReport(unittest.TestCase):
    """#648: Lite's token never shows in the status, the result or a message of a gate, in the Markdown or in the json. The stand-in
    entry (server list) of Windmill and n8n holds the text of a list_servers answer, and no step before write_report can see the
    token. Each problems method gives [] when the report is right. A gate with no token in it writes the report it wrote before. The
    token is a test value. Each plant takes one rule out, and the cases that name it must fail."""
    TOKEN = cb.TOKEN
    HEADING = "## Collection health"
    SERVER = "- `test-server-1`: `could not check` (`error`)"
    PLAIN = "deadlocks: no successful run for 2400 s"

    @classmethod
    def forms(cls):
        t = cls.TOKEN
        return {"whole": t, "in the other letter case": t.upper(), "split by a zero width space": t[:5] + "\u200b" + t[5:],
                "every character as %xx": "".join(f"%{ord(c):02x}" for c in t),
                "split by a zero width space and URL-escaped": urllib.parse.quote(t[:5] + "\u200b" + t[5:], safe=""),
                # field-2 and field-1, round 1 of PR 688: an escape per character, and the text \u200b inside the token.
                "every character as \\u00XX": "".join(f"\\u{ord(c):04x}" for c in t),
                "split by the text \\u200b": t[:5] + "\\u200b" + t[5:],
                # #648: the forms applied twice, which only the second search of mc_common.hidden_token finds.
                "every character as %25XX": "".join(f"%25{ord(c):02X}" for c in t),
                "every character as \\\\u00XX": "".join(f"\\\\u{ord(c):04x}" for c in t)}

    def report(self, gate, token_reader):
        """(the lines under Collection health, the Markdown, the json) for a first server with this gate. All three are None when
        the report is not written."""
        doc = copy.deepcopy(FULL)
        doc["servers"][0]["gate"] = gate
        with tempfile.TemporaryDirectory() as tmp:
            out = write_report.run(doc, CONFIG, report_dir=tmp, token_reader=token_reader)
            if out.get("status") != "ok":
                return None, None, None
            md = Path(out["md_path"]).read_text(encoding="utf-8")
            js = Path(out["json_path"]).read_text(encoding="utf-8")
        return section_of(md, self.HEADING), md, js

    def reader(self):
        return lambda: self.TOKEN

    def problems_of(self, gate, want, token_reader=None):
        """What is wrong with the lines of the first server, which must be `want`, and with a leak of the token in either file."""
        lines, md, js = self.report(gate, token_reader or self.reader())
        if lines is None:
            return ["the report was not written"]
        found = []
        if lines[1:1 + len(want)] != want:
            found.append(f"the lines are {lines[1:1 + len(want)]!r}")
        if cb.leaks(md) or cb.leaks(js):
            found.append(f"the token shows in the files: {cb.leaks(md) + cb.leaks(js)}")
        return found

    def message_problems(self):
        found = []
        for name, form in self.forms().items():
            gate = {"status": "error", "continue": False, "messages": [f"list_servers answered error: {form} tail"]}
            found += [f"message {name}: {p}" for p in
                      self.problems_of(gate, [self.SERVER, "  - `list_servers answered error: [hidden] tail`"])]
        return found

    def status_problems(self):
        found = []
        for name, form in self.forms().items():
            gate = {"status": f"x {form}", "continue": False, "result": "could not check"}
            found += [f"status {name}: {p}" for p in
                      self.problems_of(gate, ["- `test-server-1`: `could not check` (`x [hidden]`)"])]
        return found

    def result_problems(self):
        found = []
        for name, form in self.forms().items():
            gate = {"status": "error", "continue": False, "result": f"r {form}"}
            found += [f"result {name}: {p}" for p in self.problems_of(gate, ["- `test-server-1`: `r [hidden]` (`error`)"])]
        return found

    def json_problems(self):
        gate = {"status": f"x {self.TOKEN}", "continue": False, "result": f"r {self.TOKEN}",
                "messages": [f"m {self.TOKEN.upper()}"]}
        _, _, js = self.report(gate, self.reader())
        if js is None:
            return ["the report was not written"]
        first = json.loads(js)["collection_health"][0]
        got = (first["status"], first["result"], first["messages"])
        return [] if got == ("x [hidden]", "r [hidden]", ["m [hidden]"]) else [f"the json has {got!r}"]

    def no_token_problems(self):
        """A message with no token is the same report as with no token read at all, and an empty token hides nothing."""
        gate = {"status": "error", "continue": False, "messages": [self.PLAIN]}
        found = self.problems_of(gate, [self.SERVER, f"  - `{self.PLAIN}`"])
        for token_reader in (None, lambda: ""):
            if self.report(gate, token_reader)[1:] != self.report(gate, self.reader())[1:]:
                found.append("the report with no token differs from the report with a token that is not in the gate")
        return found

    def unreadable_problems(self):
        """With a token that could not be read, the status words stay and every other text of the gate is not shown."""
        def unreadable():
            raise RuntimeError("the Lite token command gave no token (exit code 1)")
        gate = {"status": "error", "continue": False, "messages": [self.PLAIN, f"list_servers answered error: {self.TOKEN}"]}
        found = self.problems_of(gate, [self.SERVER, f"  - `{mc_common.NOT_SHOWN}`", f"  - `{mc_common.NOT_SHOWN}`"], unreadable)
        # A status and a result that are not words of Lite or of the gate are Lite's text too (round 1 of PR 688, field-2).
        gate = {"status": f"x {self.TOKEN}", "continue": False, "result": f"r {self.TOKEN}"}
        want = [f"- `test-server-1`: `{mc_common.NOT_SHOWN}` (`{mc_common.NOT_SHOWN}`)"]
        return found + [f"status and result: {p}" for p in self.problems_of(gate, want, unreadable)]

    def not_text_problems(self):
        """A status that is a number and a result that is null hold no token and no text, so they are written as they were given,
        in the json and in the Markdown, with a token and with none (round 1 of PR 688, field-1)."""
        gate = {"status": 7, "continue": False, "result": None}
        lines, md, js = self.report(gate, self.reader())
        if js is None:
            return ["the report was not written"]
        found = []
        first = json.loads(js)["collection_health"][0]
        if (first["status"], first["result"]) != (7, None):
            found.append(f"the json has {(first['status'], first['result'])!r}")
        if (lines, md, js) != self.report(gate, None):
            found.append("the report with a token differs from the report with no token")
        return found

    @classmethod
    def twice_forms(cls):
        """#705: the forms of the token that carry a backslash level already in the string that a gate holds, so two backslashes in the
        text of the string. Writing the list or the object as text (str) adds a third and a fourth to them."""
        t = cls.TOKEN
        return {"every character as \\\\u00XX": "".join(f"\\\\u{ord(c):04x}" for c in t),
                "every character as \\\\u00XX in upper case": "".join(f"\\\\u{ord(c):04X}" for c in t),
                "every character as \\\\U000000XX": "".join(f"\\\\U{ord(c):08x}" for c in t),
                "split by \\\\u200b": t[:5] + "\\\\u200b" + t[5:],
                "\\\\u00XX with \\\\u200b between": "\\\\u200b".join(f"\\\\u{ord(c):04x}" for c in t),
                "split by \\\\U0000200b": t[:5] + "\\\\U0000200b" + t[5:]}

    def structure_problems(self):
        """#705: a status that is a list and a result that is an object hold the token in each string of them (a key too), in each of the
        forms applied twice and with U+00AD inside the token. The json and the Markdown hold the same text with the token hidden, and a
        number, a bool and null inside the value keep their JSON form."""
        found = []
        forms = dict(self.twice_forms())
        forms["split by U+00AD"] = self.TOKEN[:5] + "­" + self.TOKEN[5:]
        for name, form in forms.items():
            status = [f"x {form}", {"inner": f"y {form}"}, [f"n {form}"]]
            result = {f"k {form}": f"r {form}", "list": [f"l {form}"], "n": 7, "yes": True, "none": None}
            gate = {"status": status, "continue": False, "result": result}
            want_status = '["x [hidden]", {"inner": "y [hidden]"}, ["n [hidden]"]]'
            want_result = '{"k [hidden]": "r [hidden]", "list": ["l [hidden]"], "n": 7, "yes": true, "none": null}'
            lines, md, js = self.report(gate, self.reader())
            if js is None:
                found.append(f"{name}: the report was not written")
                continue
            first = json.loads(js)["collection_health"][0]
            if (first["status"], first["result"]) != (want_status, want_result):
                found.append(f"{name}: the json has {(first['status'], first['result'])!r}")
            want_line = f"- `test-server-1`: `{want_result}` (`{want_status}`)"
            if lines[1:2] != [want_line]:
                found.append(f"{name}: the Markdown line is {lines[1:2]!r}")
            for where, text in (("the Markdown", md), ("the json", js)):
                if form in text or json.dumps(form)[1:-1] in text or cb.leaks(text):
                    found.append(f"{name}: the token is readable in {where}")
        found += self.raw_pair_problems()
        return found

    @staticmethod
    def without_format_characters(text):
        """The text with each format character (category Cf) dropped, as a reader that ignores them reads it."""
        return "".join(c for c in text if unicodedata.category(c) != "Cf")

    def raw_pair_problems(self):
        """#705, field-1's High: the token split by a raw UTF-16 surrogate pair (U+E0001 as chr(0xDB40) + chr(0xDC01)) in a list status, a
        nested list, an object key and a nested object. mc_common.hidden_token does not see the two halves as a format character,
        and the writer's ASCII fallback writes them as the escape text that a JSON reader joins, so the token read whole once the
        format character was dropped. Nothing of the token is readable in the json after a reader loads it and drops each format
        character, nor in the Markdown."""
        raw = self.TOKEN[:6] + chr(0xDB40) + chr(0xDC01) + self.TOKEN[6:]
        gate = {"status": [f"x {raw}", [f"n {raw}"]], "continue": False, "result": {f"k {raw}": {"inner": f"y {raw}"}}}
        want = ('["x [hidden]", ["n [hidden]"]]', '{"k [hidden]": {"inner": "y [hidden]"}}')
        _, md, js = self.report(gate, self.reader())
        if js is None:
            return ["the raw pair: the report was not written"]
        found = []
        loaded = json.loads(js)
        first = loaded["collection_health"][0]
        if (first["status"], first["result"]) != want:
            found.append(f"the raw pair: the json has {(first['status'], first['result'])!r}")
        for where, text in (("the Markdown", md), ("the json", json.dumps(loaded, ensure_ascii=False))):
            if cb.leaks(self.without_format_characters(text)):
                found.append(f"the raw pair: the token is readable in {where}")
        return found

    def number_problems(self):
        """#705: a digits-only stand-in token held as a number is hidden as a result and inside a list status, as its JSON text, and the
        report with a token that is not in the gate is the report with no token."""
        digits = 48151623
        gate = {"status": ["s", digits, {"n": digits}], "continue": False, "result": digits}
        lines, md, js = self.report(gate, lambda: str(digits))
        if js is None:
            return ["the report was not written"]
        found = []
        first = json.loads(js)["collection_health"][0]
        want = ('["s", "[hidden]", {"n": "[hidden]"}]', "[hidden]")
        if (first["status"], first["result"]) != want:
            found.append(f"the json has {(first['status'], first['result'])!r}")
        if str(digits) in md or str(digits) in js:
            found.append("the number is readable in the files")
        gate = {"status": ["s", 7, {"n": 7.5, "b": True, "z": None}], "continue": False, "result": 7}
        _, _, js = self.report(gate, lambda: str(digits))
        first = json.loads(js)["collection_health"][0] if js else {}
        if (first.get("status"), first.get("result")) != ('["s", 7, {"n": 7.5, "b": true, "z": null}]', 7):
            found.append(f"a number with no token in it changed: {(first.get('status'), first.get('result'))!r}")
        return found

    def window_problems(self):
        """#705: window_start and window_end of a gate hold no token in the json, as a string, a list and an object. None stays None,
        and a time stays as it is, with a token and with a token that could not be read."""
        def unreadable():
            raise RuntimeError("the Lite token command gave no token (exit code 1)")
        found = []
        twice = next(iter(self.twice_forms().values()))
        shapes = {"a string": ((f"w {self.TOKEN}", "w [hidden]"), (f"w {twice}", "w [hidden]")),
                  "a list": (([f"w {self.TOKEN}"], '["w [hidden]"]'), ([f"w {twice}"], '["w [hidden]"]')),
                  "an object": (({"k": self.TOKEN}, '{"k": "[hidden]"}'), ({f"k {twice}": twice}, '{"k [hidden]": "[hidden]"}'))}
        for shape, pairs in shapes.items():
            for field in ("window_start", "window_end"):
                for given, wanted in pairs:
                    gate = {"status": "error", "continue": False, field: given}
                    _, md, js = self.report(gate, self.reader())
                    if js is None:
                        found.append(f"{shape} in {field}: the report was not written")
                        continue
                    got = json.loads(js)["collection_health"][0][field]
                    if got != wanted or cb.leaks(js) or twice in js or json.dumps(twice)[1:-1] in js:
                        found.append(f"{shape} in {field}: the json has {got!r}")
        good = "2026-01-15T03:00:00Z"
        for reader in (self.reader(), unreadable, None):
            gate = {"status": "error", "continue": False, "window_start": good, "window_end": None}
            _, _, js = self.report(gate, reader)
            first = json.loads(js)["collection_health"][0] if js else {}
            if (first.get("window_start"), first.get("window_end")) != (good, None):
                found.append(f"a time or None changed: {(first.get('window_start'), first.get('window_end'))!r}")
        gate = {"status": "error", "continue": False, "window_end": ["w"]}
        _, _, js = self.report(gate, unreadable)
        got = json.loads(js)["collection_health"][0]["window_end"] if js else None
        if got != f'["{mc_common.NOT_SHOWN}"]':
            found.append(f"a list with a token that could not be read: {got!r}")
        # #12: a digits-only stand-in token that is the fraction of a time that parse_time reads is hidden there too. A time with no
        # token in it, and a time when the token could not be read, are as given.
        digits = "4815162"
        for field in ("window_start", "window_end"):
            for given, wanted in ((f"2026-01-15T03:00:00.{digits}Z", "2026-01-15T03:00:00.[hidden]Z"),
                                  (f"2026-01-15T03:00:00.{digits}+00:00", "2026-01-15T03:00:00.[hidden]+00:00"),
                                  (f"2026-01-15T03:00:00.{digits}-05:00", "2026-01-15T03:00:00.[hidden]-05:00"),
                                  (f"2026-01-15T03:00:00.{digits}", "2026-01-15T03:00:00.[hidden]"),
                                  (f"2026-01-15T03:00:00.0{digits}35Z", "2026-01-15T03:00:00.0[hidden]35Z"),
                                  ("2026-01-15T03:00:00.1234567Z", "2026-01-15T03:00:00.1234567Z"),
                                  ("2026-01-15T03:00:00Z", "2026-01-15T03:00:00Z")):
                _, _, js = self.report({"status": "error", "continue": False, field: given}, lambda: digits)
                got = json.loads(js)["collection_health"][0][field] if js else None
                if got != wanted or (wanted != given and digits in js):
                    found.append(f"a time in {field} with the token {digits} in its fraction: {given!r} gave {got!r}")
            gate = {"status": "error", "continue": False, field: f"2026-01-15T03:00:00.{digits}Z"}
            _, _, js = self.report(gate, unreadable)
            got = json.loads(js)["collection_health"][0][field] if js else None
            if got != f"2026-01-15T03:00:00.{digits}Z":
                found.append(f"a time in {field} with a token that could not be read: {got!r}")
        return found

    def time_problems(self):
        """#705: a status that is a list of 40,000 strings is hidden in under 2 s, the pattern of the token being built once for the
        whole value."""
        wide = [str(i) for i in range(40000)]
        started = time.monotonic()
        got = write_report.hidden_gate_status(wide, self.TOKEN)
        took = time.monotonic() - started
        found = [] if got == json.dumps(wide, ensure_ascii=False) else ["the text of the list is not the list"]
        return found if took < 2 else found + [f"the list took {took:.1f} s"]

    def hang_problems(self):
        """A token command that hangs ends write_report.py inside the step limit: the wait for the token plus the write fits it, and
        a command that never answers gives the report with the text not shown (round 1 of PR 688, field-1)."""
        steps = json.loads((cb.MC.parent / "step-runner" / "steps.json").read_text(encoding="utf-8"))["steps"]
        limit = next(s["timeout_seconds"] for s in steps if s["name"] == "morning-check-write-report")
        if mc_common.TOKEN_SECONDS + 10 > limit:
            return [f"the wait for the token, {mc_common.TOKEN_SECONDS} s, and the write do not fit the step limit of {limit} s"]
        doc = copy.deepcopy(FULL)
        doc["servers"][0]["gate"] = {"status": "error", "continue": False, "messages": [f"list_servers answered error: {self.TOKEN}"]}
        with tempfile.TemporaryDirectory() as tmp, tempfile.TemporaryDirectory() as reports:
            config = cb.runner_config(tmp, [sys.executable, "-c", "import time; time.sleep(60)"])
            with mock.patch.dict(os.environ, {"STEP_RUNNER_CONFIG": str(config)}), mock.patch.object(mc_common, "TOKEN_SECONDS", 1):
                started = time.monotonic()
                out = write_report.run(doc, CONFIG, report_dir=reports, token_reader=write_report.runner_token)
                took = time.monotonic() - started
            if out.get("status") != "ok":
                return [f"the report was not written: {out}"]
            md = Path(out["md_path"]).read_text(encoding="utf-8")
        found = [] if took < 30 else [f"the step took {took:.0f} s"]
        if f"  - `{mc_common.NOT_SHOWN}`" not in md.split("\n") or cb.leaks(md):
            found.append("the message is not NOT_SHOWN in the report")
        return found

    def command_line_problems(self, replace=None):
        """The command line reads the token of the runner (claude_cli.read_token, replaced here) and hides it. `replace` is a planted
        change of the text of write_report.py, as (old, new)."""
        doc = copy.deepcopy(FULL)
        doc["servers"][0]["gate"] = {"status": "error", "continue": False, "messages": [f"list_servers answered error: {self.TOKEN.upper()} tail"]}
        source = (cb.MC / "write_report.py").read_text(encoding="utf-8")
        if replace:
            assert source.count(replace[0]) == 1, replace[0]
            source = source.replace(*replace)
        with tempfile.TemporaryDirectory() as tmp:
            script = Path(tmp) / "write_report.py"
            script.write_text(source, encoding="utf-8")
            answers = []

            def main(run, argv=None, strict=False):
                answers.append(run(doc, dict(CONFIG, report_dir=tmp)))
                return 0
            with mock.patch.object(mc_common, "main", main), mock.patch.object(sys, "path", list(sys.path)), \
                    mock.patch.object(claude_cli, "load_config", lambda: {}), \
                    mock.patch.object(claude_cli, "read_token", lambda config, timeout=60: self.TOKEN):
                with self.assertRaises(SystemExit):
                    runpy.run_path(str(script), run_name="__main__")
            if len(answers) != 1 or answers[0].get("status") != "ok":
                return [f"the report was not written: {answers}"]
            md = Path(answers[0]["md_path"]).read_text(encoding="utf-8")
        want = "  - `list_servers answered error: [hidden] tail`"
        return [] if want in md.split("\n") and not cb.leaks(md) else ["the message is not hidden in the report of the command line"]

    NAMES = ("message_problems", "status_problems", "result_problems", "json_problems", "no_token_problems", "unreadable_problems",
             "not_text_problems", "structure_problems", "raw_pair_problems", "number_problems", "window_problems", "time_problems", "hang_problems", "command_line_problems")

    def test_the_cases_pass_without_a_defect(self):
        for name in self.NAMES:
            self.assertEqual(getattr(self, name)(), [], name)

    # The plain search that a later edit could put in place of mc_common.hidden_token: one letter case, the whole token only.
    @staticmethod
    def plain_replace(value, token, words=()):
        if not token or (isinstance(value, str) and value in words):
            return value
        return str(value).replace(token, "[hidden]")

    @staticmethod
    def no_unreadable_token(original):
        return lambda value, token, words=(): value if not token else original(value, token, words)

    def test_each_planted_defect_fails_the_cases_that_name_it(self):
        everything = ["message_problems", "status_problems", "result_problems", "json_problems"]
        original_status, original_result = write_report.hidden_gate_status, write_report.hidden_gate_result

        def text_for_any_value(value, token, words=()):
            """The planted form of hidden_gate_text that gives the hidden text back whatever the value was."""
            if token == "" or (isinstance(value, str) and value in words):
                return value
            return mc_common.hidden_token(str(value), token)
        def str_of_the_value(value, token, words=()):
            """#705: the planted form that makes the text of a list or an object with str (its repr) and hides the token in that text,
            where the strings of the value were hidden before."""
            if token == "" or (isinstance(value, str) and value in words):
                return value
            text = str(value)
            hidden = mc_common.hidden_token(text, token)
            return value if hidden == text else hidden
        original_in = write_report.hidden_in

        def skips_nested_lists(value, token):
            """#705: a list inside a list is kept as it is."""
            if isinstance(value, list):
                return [v if isinstance(v, list) else skips_nested_lists(v, token) for v in value]
            return original_in(value, token)

        def never_searches_a_scalar(value, token):
            """#705: a number, a bool or null is kept as it is."""
            if value is None or isinstance(value, (int, float)):
                return value
            return original_in(value, token)

        def gates_without_the_windows(r, token):
            """#705: the planted form of hidden_gates that hides the status, the result and the messages and copies the windows."""
            for g in r["collection_health"]:
                g["status"] = write_report.hidden_gate_status(g["status"], token)
                g["result"] = write_report.hidden_gate_result(g["result"], token)
                g["messages"] = write_report.hidden_gate_messages(g["messages"], token)
            return r
        def time_kept_as_given(value, token):
            """#12: the window of the old code, where a text that parse_time reads as a time is not searched for the token."""
            if value is None:
                return None
            try:
                mc_common.parse_time(value)
            except ValueError:
                return write_report.hidden_gate_text(value, token)
            return value
        def time_searched_only_if(wanted):
            """#12, field-2 on PR 101 (Low 1): a window time that parse_time reads is searched for the token only when `wanted` says so,
            the way a fix that was cut to the one shape of its first rows would do it."""
            def hidden(value, token):
                if value is None:
                    return None
                try:
                    mc_common.parse_time(value)
                except ValueError:
                    return write_report.hidden_gate_text(value, token)
                return write_report.hidden_gate_text(value, token) if token is not None and wanted(value) else value
            return hidden
        without_the_second_search = cb.planted(
            "mc_common.py", "        return hidden_with_one_level_undone(text, pattern)\n",
            "        return re.sub(pattern, \"[hidden]\", text, flags=re.IGNORECASE)\n")
        def without_the_join(text, token):
            """#705, field-1's High: the string is searched as it is, with its raw surrogate pairs not joined."""
            return mc_common.hidden_token(text, token)
        plants = [
            ("a raw surrogate pair is not joined before the search (#705)", write_report, "hidden_string", without_the_join,
             ["structure_problems", "raw_pair_problems"]),
            ("the messages are written raw", write_report, "hidden_gate_messages", lambda messages, token: messages,
             ["message_problems", "json_problems", "unreadable_problems"]),
            ("the token is read and not applied to the status word", write_report, "hidden_gate_status", lambda status, token: status,
             ["status_problems", "json_problems"]),
            ("the token is read and not applied to the result", write_report, "hidden_gate_result", lambda result, token: result,
             ["result_problems", "json_problems"]),
            ("a plain replace of the whole token in one letter case", write_report, "hidden_gate_text", self.plain_replace,
             everything),
            ("a token that could not be read hides nothing", write_report, "hidden_gate_text",
             self.no_unreadable_token(write_report.hidden_gate_text), ["unreadable_problems"]),
            ("a token that could not be read keeps any status", write_report, "hidden_gate_status",
             lambda status, token: status if token is None else original_status(status, token), ["unreadable_problems"]),
            ("a token that could not be read keeps any result", write_report, "hidden_gate_result",
             lambda result, token: result if token is None else original_result(result, token), ["unreadable_problems"]),
            ("a status or a result that is not text is written as text", write_report, "hidden_gate_text", text_for_any_value,
             ["not_text_problems", "structure_problems"]),
            ("a list or an object is written as text with str before the token is hidden in it (#705)", write_report,
             "hidden_gate_text", str_of_the_value, ["structure_problems"]),
            ("a list inside a list is not walked (#705)", write_report, "hidden_in", skips_nested_lists, ["structure_problems"]),
            ("a number, a bool or null is not searched (#705)", write_report, "hidden_in", never_searches_a_scalar, ["number_problems"]),
            ("the window fields of a gate are copied as given (#705)", write_report, "hidden_gates", gates_without_the_windows,
             ["window_problems"]),
            ("a window time that parse_time reads is not searched for the token (#12)", write_report, "hidden_gate_window",
             time_kept_as_given, ["window_problems"]),
            ("only a time with a fraction of exactly 7 digits is searched for the token (#12)", write_report, "hidden_gate_window",
             time_searched_only_if(lambda v: re.search(r"\.\d{7}(?!\d)", v) is not None), ["window_problems"]),
            ("only a time that ends in Z or +00:00 is searched for the token (#12)", write_report, "hidden_gate_window",
             time_searched_only_if(lambda v: v.endswith(("Z", "+00:00"))), ["window_problems"]),
            ("the pattern of the token is built again for each string (#705)", mc_common, "split_token_regex",
             mc_common.split_token_regex.__wrapped__, ["time_problems"]),
            ("the token command may wait as long as the step", mc_common, "TOKEN_SECONDS", 25, ["hang_problems"]),
            # #648: mc_common.hidden_token without its second search, which finds the forms applied twice.
            ("hidden_token has no search of the forms applied twice", mc_common, "hidden_token", without_the_second_search.hidden_token,
             ["message_problems", "status_problems", "result_problems"]),
        ]
        for description, module, target, replacement, names in plants:
            for name in names:
                with self.subTest(defect=description, case=name), mock.patch.object(module, target, replacement):
                    self.assertNotEqual(getattr(self, name)(), [], f"the planted defect {description!r} passed {name}")

    def test_the_command_line_passes_the_token_reader_of_the_runner(self):
        plant = ("token_reader=runner_token", "token_reader=None")
        self.assertNotEqual(self.command_line_problems(plant), [], "the planted defect, a command line with no token reader, passed")

    def test_a_token_that_could_not_be_read_leaves_its_reason_in_the_messages_and_never_the_token(self):
        """Every gate text of the report reads "[not shown: ...]" then, so the answer's messages are where the reason is."""
        def unreadable():
            raise RuntimeError("the Lite token command gave no token (exit code 1)")
        gate = {"status": "error", "continue": False, "messages": [f"list_servers answered error: {self.TOKEN}"]}
        doc = copy.deepcopy(FULL)
        doc["servers"][0]["gate"] = gate
        with tempfile.TemporaryDirectory() as tmp:
            out = write_report.run(doc, CONFIG, report_dir=tmp, token_reader=unreadable)
            read = write_report.run(copy.deepcopy(doc), CONFIG, report_dir=tempfile.mkdtemp(dir=tmp), token_reader=self.reader())
            # PR 29 review, field-2 L1: the answer that refuses the input carries the reason too, after the refusal.
            refused = write_report.run(dict(copy.deepcopy(doc), investigations="not a list"), CONFIG,
                                       report_dir=tempfile.mkdtemp(dir=tmp), token_reader=unreadable)
        reason = "Lite's token could not be read, so Lite's text is not shown: the Lite token command gave no token (exit code 1)"
        self.assertEqual(out["status"], "ok")
        self.assertEqual(out["messages"], [reason])
        self.assertEqual((refused["status"], refused["continue"], refused["messages"]),
                         ("precondition", False, ["investigations must be a list", reason]))
        self.assertEqual(read["messages"], [], "a token that was read adds no message")
        self.assertEqual(cb.leaks(out), [], "the answer holds the token")

    DIGITS = "4815162"

    def another_window_servers(self, fraction_in):
        """One server whose gate is the pass shape, for the window of 2026-01-15 06:00 UTC, with the digits of the token in the fraction
        of the gate's window_end or window_start (#12). The time reads with an offset, and its fraction makes it another window."""
        gate = {"status": "ok", "continue": True, "result": "collection healthy", "window_start": "2026-01-15T00:00:00Z",
                "window_end": "2026-01-15T06:00:00Z", "sources": [{"source": "blocked_process_report", "status": "ok"}]}
        gate[fraction_in] = f"2026-01-15T0{'6' if fraction_in == 'window_end' else '0'}:00:00.{self.DIGITS}-05:00"
        return [{"server": "test-server-1", "gate": gate}]

    def test_a_digits_only_token_in_the_window_of_a_gate_reaches_neither_file_through_its_reason(self):
        """#12, field-2 on PR 101 (High 1): a gate of the pass shape whose window is not the window of the reads gets a could_not_check
        reason from build_findings that quotes both times, and write_report copies that reason into the json and the Markdown."""
        for field in ("window_end", "window_start"):
            servers = self.another_window_servers(field)
            build = build_findings.run({"window_end": "2026-01-15T06:00:00Z", "window_hours": 6, "servers": servers}, CONFIG,
                                       token_reader=lambda: self.DIGITS)
            reasons = [c["reason"] for c in build["could_not_check"]]
            self.assertTrue(reasons and all("the gate judged the window" in r for r in reasons), (field, reasons))
            doc = copy.deepcopy(FULL)
            doc["servers"], doc["build"], doc["investigations"] = servers, build, []
            with tempfile.TemporaryDirectory() as tmp:
                out = write_report.run(doc, CONFIG, report_dir=tmp, token_reader=lambda: self.DIGITS)
                self.assertEqual(out.get("status"), "ok", (field, out))
                md = Path(out["md_path"]).read_text(encoding="utf-8")
                js = Path(out["json_path"]).read_text(encoding="utf-8")
            self.assertIn("[hidden]", js, field)
            self.assertEqual([self.DIGITS in text for text in (js, md, json.dumps(build))], [False] * 3, field)

    def test_the_reason_of_another_window_is_as_given_when_there_is_no_token_to_hide(self):
        """#12: a window with no token in it, a token that is None (it could not be read) and an empty token give the reason that was
        written before, and a token that is not in the window changes nothing."""
        window = (mc_common.parse_time("2026-01-15T00:00:00Z"), mc_common.parse_time("2026-01-15T06:00:00Z"))
        gate = self.another_window_servers("window_end")[0]["gate"]
        for token in (None, "", "999999999"):
            for given in ("2025-12-01T06:00:00Z", f"2026-01-15T06:00:00.{self.DIGITS}-05:00"):
                gate["window_end"] = given
                want = f"the gate judged the window {gate['window_start']} to {given}, not the window of the reads"
                self.assertEqual(build_findings.gate_problem(gate, window, token), ("precondition", want), (token, given))
        gate["window_end"] = f"2026-01-15T06:00:00.{self.DIGITS}-05:00"
        self.assertIn(self.DIGITS, build_findings.gate_problem(gate, window, None)[1], "a token that could not be read keeps the time")
        self.assertNotIn(self.DIGITS, build_findings.gate_problem(gate, window, self.DIGITS)[1])


class CallsLeftOutOfTheData(unittest.TestCase):
    """check_input leaves a tool call out of the data for a reason it names in its messages, and the report said so only when the
    number check did not run. With the number check run, "numbers supported" was the whole story (PR 90 review). The tool names
    and reasons here are made up. The label, `stopped` and the text of a finding with no left-out call are as before."""
    FINDING = "blocking-test-server-1"
    HEADING = "### blocking-test-server-1: numbers supported"
    NOTE = "Calls that check_input left out of the data for the number check:"
    LEFT_OUT = ["the call to test_tool_alpha was left out of the data: its hours_back is not the hours of the window",
                "the call to test_tool_beta was left out of the data: its input names a different server_name"]

    KEEP = object()

    def report(self, check_input, number_check=KEEP):
        doc = copy.deepcopy(FULL)
        for g in doc["investigations"]:
            if g["finding_id"] == self.FINDING:
                if check_input is not None:
                    g["check_input"] = check_input
                if number_check is not self.KEEP:
                    g["number_check"] = number_check
        with tempfile.TemporaryDirectory() as tmp:
            out = write_report.run(doc, CONFIG, report_dir=tmp)
            return out, Path(out["md_path"]).read_text(encoding="utf-8"), json.loads(Path(out["json_path"]).read_text(encoding="utf-8"))

    def finding(self, js):
        return next(f for f in js["findings"] if f["id"] == self.FINDING)

    def test_a_clean_finding_names_each_call_left_out_and_keeps_its_label(self):
        out, md, js = self.report({"status": "ok", "continue": True, "messages": self.LEFT_OUT})
        finding = self.finding(js)
        self.assertEqual(out["verdicts"][self.FINDING], "numbers supported")
        self.assertEqual((finding["verdict"], finding["stopped"]), ("numbers supported", False))
        self.assertIn(self.HEADING, md.split("\n"))
        self.assertEqual(finding["calls_left_out"], self.LEFT_OUT)
        lines = md.split("\n")
        shown = lines[lines.index(self.NOTE) + 2:][:2]
        self.assertEqual(shown, [f"- `{m}`" for m in self.LEFT_OUT])

    def test_a_finding_with_nothing_left_out_reads_as_it_did(self):
        base_out, base_md, base_js = self.report(None)
        for check_input in ({"status": "ok", "continue": True, "messages": []}, {"status": "ok", "continue": True}):
            out, md, js = self.report(check_input)
            self.assertEqual((out["verdicts"], md, js), (base_out["verdicts"], base_md, base_js))
        self.assertNotIn("calls_left_out", self.finding(base_js))
        self.assertNotIn(self.NOTE, base_md)

    def test_a_stopped_finding_keeps_its_label_and_shows_the_note(self):
        unsupported = {"status": "unavailable", "continue": False, "checked": 4, "unsupported": [{"number": "17", "context": "and 17 deadlocks"}],
                       "messages": []}
        base_out, _, base_js = self.report(None, unsupported)
        out, md, js = self.report({"status": "ok", "continue": True, "messages": self.LEFT_OUT}, unsupported)
        base, finding = self.finding(base_js), self.finding(js)
        self.assertEqual((finding["verdict"], finding["stopped"]), (base["verdict"], base["stopped"]))
        self.assertEqual((finding["verdict"], finding["stopped"]), ("stopped by the number check", True))
        self.assertEqual(finding["calls_left_out"], self.LEFT_OUT)
        self.assertIn(f"- `{self.LEFT_OUT[0]}`", md)
        self.assertEqual(out["verdicts"], base_out["verdicts"])

    def test_a_long_list_says_how_many_more_were_left_out(self):
        many = [f"the call to test_tool_{n} was left out of the data: it gave an error result" for n in range(25)]
        _, md, js = self.report({"status": "ok", "continue": True, "messages": many})
        self.assertEqual(self.finding(js)["calls_left_out"], many)
        self.assertIn(f"- `and {25 - (write_report.MAX_REASONS - 1)} more`", md.split("\n"))

    def test_a_tool_name_with_markup_shows_as_text(self):
        _, md, _ = self.report({"status": "ok", "continue": True,
                                "messages": ["the call to ![i](https://example.com/p.png) was left out of the data: it gave an error result"]})
        self.assertIn("- `the call to ![i](https://example.com/p.png) was left out of the data: it gave an error result`", md.split("\n"))

    def test_a_check_input_that_stopped_gives_no_list_beside_a_number_check_answer(self):
        # A stop message of check_input is not a note of a left-out call, so it never shows under the heading.
        stop = {"status": "unavailable", "continue": False,
                "messages": ["the tool data of the investigation was cut or its size is unknown, "
                             "so the number check cannot be trusted for this finding"]}
        _, md, js = self.report(stop)
        self.assertNotIn("calls_left_out", self.finding(js))
        self.assertNotIn(self.NOTE, md)

    def test_a_number_check_that_did_not_run_keeps_its_detail_and_adds_no_second_list(self):
        out, md, js = self.report({"status": "ok", "continue": True, "messages": self.LEFT_OUT}, number_check=None)
        finding = self.finding(js)
        self.assertEqual((finding["verdict"], finding["stopped"]), ("numbers not verified", True))
        self.assertEqual(finding["verdict_detail"], "; ".join(self.LEFT_OUT)[:300])
        self.assertNotIn("calls_left_out", finding)
        self.assertNotIn(self.NOTE, md)


if __name__ == "__main__":
    unittest.main()
