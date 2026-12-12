"""Test of the host steps of the on-call flow (#126, part 4, #131): oncall_claim, oncall_window, oncall_submit and
oncall_write_report, against the incident night lab-incident-1 of lite-replay.

    python -B engines/oncall/tests/test_oncall_steps.py

Every replay is on 127.0.0.1 with port 0 and every file is in a temporary folder. No case calls a model, a SQL Server, Lite or a
port of the lab's other services. Each case that needs a clean claim and a clean submit starts a fresh replay. A plant is a
defective copy of one rule, made by patching the step: the case of that rule must fail on it (see Plants).
"""
import http.client
import importlib.util
import itertools
import json
import subprocess
import sys
import tempfile
import threading
import unittest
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
import oncall_claim  # noqa: E402
import oncall_window  # noqa: E402
import oncall_submit  # noqa: E402
import oncall_write_report  # noqa: E402
import oncall_investigation_check  # noqa: E402
import mc_common as mc  # noqa: E402
import claude_cli  # noqa: E402
import lite_replay  # noqa: E402
import ledger_step  # noqa: E402
import lite_to_gate  # noqa: E402
import read_collection_log  # noqa: E402
import step_runner  # noqa: E402

NIGHT = "lab-incident-1"
NIGHT_DIR = ROOT / "engines" / "lite-replay" / "nights" / NIGHT
TOKEN = "oncall-test-token"
REQUEST_ID = json.loads((NIGHT_DIR / "investigation.json").read_text(encoding="utf-8"))["request_id"]
CLAIM_ID = json.loads((NIGHT_DIR / "claim_investigation_request.json").read_text(encoding="utf-8"))["_"]["claim_id"]
COMPOSED_AT = "2026-02-03T14:21:00.000000Z"
CONFIG = oc.load_config()
EVIDENCE = [{"tool": "get_blocked_process_reports", "arguments": {"server_name": "lab-f", "hours_back": 1, "as_of": COMPOSED_AT},
             "key_numbers": "4 reports, longest wait 67300 ms", "basis": "verified"}]


def submit_args(**changes):
    """The arguments of a valid submit_investigation_report call, with `changes` on top."""
    arguments = {"request_id": REQUEST_ID, "claim_id": CLAIM_ID, "report_format": 1, "verdict": "real",
                 "root_cause": "Session 57 held a row lock on dbo.Users in an open transaction.",
                 "evidence": json.dumps(EVIDENCE), "summary": "Four sessions waited on session 57."}
    arguments.update(changes)
    return arguments


def load_request_component():
    """components/investigation-request/request.py, loaded by path: its folder name has a hyphen and `request` is too plain a name to import."""
    spec = importlib.util.spec_from_file_location("investigation_request", ROOT / "components" / "investigation-request" / "request.py")
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


class Running:
    """A replay on a free port, served from a thread, and the Lite client of the runner pointed at it."""

    def __init__(self, replay):
        self.server = lite_replay.make_server(replay, 0)
        self.url = f"http://127.0.0.1:{self.server.server_address[1]}/"
        threading.Thread(target=self.server.serve_forever, daemon=True).start()
        self.calls = []

    def close(self):
        self.server.shutdown()
        self.server.server_close()

    def call(self, name, arguments):
        self.calls.append((name, arguments))
        return claude_cli.call_lite_tool(self.url, TOKEN, name, arguments)

    def list_tools(self):
        return claude_cli.list_lite_tools(self.url, TOKEN)

    def lite_config(self):
        return {"lite_mcp_url": self.url}


class ReplayCase(unittest.TestCase):
    """A fresh replay of the incident night for each case, with a submit file in a folder of its own."""

    night = NIGHT

    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self._tmp.cleanup)
        self.tmp = Path(self._tmp.name)
        self.submit_file = self.tmp / "submitted.json"
        self.lite = self.start()

    def start(self, night=None):
        kwargs = {"submit_file": self.submit_file} if (night or self.night) == NIGHT else {}
        running = Running(lite_replay.Replay(night or self.night, **kwargs))
        self.addCleanup(running.close)
        return running

    def claim(self, lite=None, **changes):
        lite = lite or self.lite
        return oncall_claim.run({"request_id": REQUEST_ID, **changes}, CONFIG, call=lite.call, list_tools=lite.list_tools)

    def claimed(self, lite=None):
        out = self.claim(lite)
        self.assertEqual((out["status"], out["lite_status"]), ("ok", "claimed"))
        return out["claim"]

    def submit(self, lite=None, **changes):
        lite = lite or self.lite
        return oncall_submit.run({"submit": submit_args(**changes)}, CONFIG, call=lite.call, list_tools=lite.list_tools,
                                 report_dir=self.tmp / "reports")


class TheClaim(ReplayCase):
    def test_a_served_claim_answers_ok_with_lites_claim_and_sends_the_agent_id_of_the_config(self):
        out = self.claim()
        self.assertEqual((out["status"], out["lite_status"], out["continue"], out["outcome"]), ("ok", "claimed", True, None))
        self.assertEqual(out["claim"]["claim_id"], CLAIM_ID)
        self.assertEqual(out["claim"]["brief"]["composed_at"], COMPOSED_AT)
        listed = self.lite.call("list_investigation_requests", {"state": "claimed"})
        self.assertEqual(listed["requests"][0]["claimed_by"], CONFIG["agent_id"])

    def test_the_second_claim_is_refused_cleanly_with_only_lites_word_and_message(self):
        self.claimed()
        out = self.claim()
        self.assertEqual((out["status"], out["lite_status"], out["continue"], out["outcome"]), ("empty", "already_claimed", False, "claim_refused"))
        self.assertEqual(sorted(out["claim"]), ["message", "status"])

    def test_a_request_that_is_reported_is_not_open_and_the_claim_is_refused(self):
        self.claimed()
        self.assertEqual(self.submit()["outcome"], "submitted")
        out = self.claim()
        self.assertEqual((out["status"], out["lite_status"], out["continue"], out["outcome"]), ("empty", "not_open", False, "claim_refused"))

    def test_a_refusal_never_carries_the_rest_of_the_answer_and_the_token_is_hidden_in_its_message(self):
        answer = {"status": "not_open", "message": "held by " + TOKEN, "brief": {"secret": "text"}}
        with mock.patch.object(oc, "client", return_value=(lambda n, a: answer, lambda: [oc.CLAIM_TOOL], TOKEN)):
            out = oncall_claim.run({"request_id": REQUEST_ID}, CONFIG)
        self.assertEqual(out["claim"], {"status": "not_open", "message": "held by [hidden]"})

    def test_a_tool_that_lite_does_not_serve_is_a_precondition_and_is_never_called(self):
        lite = self.start("lab-night-1")  # the morning check's night has no investigation tools
        out = oncall_claim.run({"request_id": REQUEST_ID}, CONFIG, call=lite.call, list_tools=lite.list_tools)
        self.assertEqual((out["status"], out["continue"], out["outcome"], out["claim"]), ("precondition", False, "claim_not_served", None))
        self.assertIn("turn writes off", out["reasons"][0])
        self.assertEqual(lite.calls, [])

    def test_a_call_that_failed_is_an_error_with_the_token_hidden(self):
        def failing(name, arguments):
            raise RuntimeError("down: " + TOKEN)
        with mock.patch.object(oc, "client", return_value=(failing, lambda: [oc.CLAIM_TOOL], TOKEN)):
            out = oncall_claim.run({"request_id": REQUEST_ID}, CONFIG)
        self.assertEqual((out["status"], out["continue"], out["outcome"]), ("error", False, "claim_failed"))
        self.assertNotIn(TOKEN, json.dumps(out))

    def test_a_claimed_answer_for_another_request_is_an_error(self):
        answer = {"status": "claimed", "request_id": "00000000-0000-0000-0000-000000000000", "claim_id": "c"}
        out = oncall_claim.run({"request_id": REQUEST_ID}, CONFIG, call=lambda n, a: answer, list_tools=lambda: [oc.CLAIM_TOOL])
        self.assertEqual((out["status"], out["continue"], out["outcome"]), ("error", False, "claim_failed"))

    def test_a_claimed_answer_whose_claim_id_is_not_a_whole_guid_is_an_error(self):
        # A claim_id with a line feed at its end passes a pattern that ends in "$". It names a file and a field of the report.
        for bad in (CLAIM_ID + "\n", "c", "../x", CLAIM_ID + "0"):
            with self.subTest(claim_id=bad):
                answer = {"status": "claimed", "request_id": REQUEST_ID, "claim_id": bad}
                out = oncall_claim.run({"request_id": REQUEST_ID}, CONFIG, call=lambda n, a: answer, list_tools=lambda: [oc.CLAIM_TOOL])
                self.assertEqual((out["status"], out["continue"], out["outcome"], out["claim"]), ("error", False, "claim_failed", None))

    def test_the_client_of_the_runner_reaches_the_replay_and_claims(self):
        out = oncall_claim.run({"request_id": REQUEST_ID}, CONFIG, get_token=lambda c: TOKEN, lite_config=self.lite.lite_config())
        self.assertEqual((out["status"], out["lite_status"]), ("ok", "claimed"))

    def test_input_that_is_not_valid_is_a_precondition_and_makes_no_call(self):
        for doc in ({}, {"request_id": "../x"}, {"request_id": REQUEST_ID, "extra": 1}, {"request_id": 7}):
            with self.subTest(doc=doc):
                out = oncall_claim.run(doc, CONFIG, call=self.lite.call, list_tools=self.lite.list_tools)
                self.assertEqual((out["status"], out["continue"], out["outcome"]), ("precondition", False, "bad_input"))
        bad = oncall_claim.run({"request_id": REQUEST_ID}, {**CONFIG, "agent_id": "has space"}, call=self.lite.call, list_tools=self.lite.list_tools)
        self.assertEqual(bad["outcome"], "bad_input")
        self.assertEqual(self.lite.calls, [])


class TheWindow(ReplayCase):
    def window(self, claim=None, config=None, call=None):
        claim = claim if claim is not None else self.claimed()
        self.lite.calls.clear()  # the calls of the window only, not the claim before it
        return oncall_window.run({"claim": claim}, config or CONFIG, call=call or self.lite.call)

    def test_the_window_ends_at_composed_at_as_lite_wrote_it_and_the_schedules_are_read_per_collector(self):
        out = self.window()
        self.assertEqual((out["status"], out["continue"], out["outcome"]), ("ok", True, None))
        self.assertEqual((out["window_end"], out["window_start"], out["window_hours"]), (COMPOSED_AT, "2026-02-03T13:21:00Z", 1))
        collectors = CONFIG["collectors"]["blocking"]
        self.assertEqual(out["collectors"], collectors)
        self.assertEqual(self.lite.calls, [("get_collector_schedules", {"server_name": "lab-f", "collector_name": c}) for c in collectors])
        self.assertEqual(sorted(out["entry"]["schedules"]), sorted(collectors))
        self.assertEqual(out["entry"]["schedules"]["deadlocks"]["code_default"]["frequency_minutes"], 10)
        self.assertEqual(out["log_reads"], [{"server": "lab-f", "collector": c, "window_end": COMPOSED_AT, "window_hours": 1} for c in collectors])

    def test_the_entry_is_what_lite_to_gate_reads(self):
        out = self.window()
        entry = out["entry"]
        self.assertEqual((entry["window_end"], entry["as_of"], entry["collection_logs"]), (COMPOSED_AT, COMPOSED_AT, {}))
        mc_config = mc.load_config()
        for read in out["log_reads"]:
            log = read_collection_log.run(read, mc_config, call=self.lite.call)
            self.assertEqual(log["status"], "ok", log)
            entry["collection_logs"][read["collector"]] = log["collection_log"]
        mapped = lite_to_gate.run(entry, mc_config)
        self.assertEqual((mapped["status"], mapped["continue"]), ("ok", True), mapped)
        self.assertIn("gate_input", mapped)

    def test_the_window_is_the_one_that_to_finding_gives_for_the_same_claim(self):
        claim = self.claimed()
        found = load_request_component().to_finding({"claim": claim})
        out = oncall_window.run({"claim": claim}, CONFIG, call=self.lite.call)
        self.assertEqual((out["window_start"], out["window_end"]), (found["window_start"], found["window_end"]))

    def test_a_schedule_read_that_failed_is_a_read_error_for_the_gate_and_never_a_stop(self):
        claim = self.claimed()

        def call(name, arguments):
            if arguments["collector_name"] == "deadlocks":
                raise RuntimeError("down")
            return self.lite.call(name, arguments)
        out = oncall_window.run({"claim": claim}, CONFIG, call=call)
        self.assertEqual((out["status"], out["continue"]), ("ok", True))
        self.assertEqual(out["entry"]["schedules"]["deadlocks"]["status"], "error")
        self.assertIn("frequency_minutes", json.dumps(out["entry"]["schedules"]["dmv_blocking_snapshot"]))
        self.assertIn("deadlocks", out["reasons"][0])

    def test_a_claim_that_cannot_give_a_window_is_a_precondition_and_makes_no_call(self):
        claim = self.claimed()
        broken = [{}, {"brief": {}}, {**claim, "brief": {**claim["brief"], "composed_at": "2026-02-03T14:21:00"}},
                  {**claim, "brief": {**claim["brief"], "composed_at": None}},
                  {**claim, "brief": {**claim["brief"], "request": {**claim["brief"]["request"], "family": "resources"}}}]
        self.lite.calls.clear()
        for case in broken:
            with self.subTest(case=str(case)[:60]):
                out = oncall_window.run({"claim": case}, CONFIG, call=self.lite.call)
                self.assertEqual((out["status"], out["continue"], out["outcome"]), ("precondition", False, "bad_input"))
        self.assertEqual(self.lite.calls, [])


class TheSubmit(ReplayCase):
    def test_a_report_is_submitted_once_and_lite_gets_the_arguments_unchanged(self):
        self.claimed()
        out = self.submit()
        self.assertEqual((out["status"], out["lite_status"], out["continue"], out["outcome"]), ("ok", "reported", True, "submitted"))
        self.assertEqual(json.loads(self.submit_file.read_text(encoding="utf-8")), submit_args())

    def write_local(self, **changes):
        """The local copy of a report, as oncall_write_report makes it, in the folder of this case."""
        out = oncall_write_report.run({"request_id": REQUEST_ID, "report": submit_args(**changes)}, CONFIG, report_dir=self.tmp / "reports")
        self.assertEqual(out["status"], "ok", out)
        return oc.local_paths(REQUEST_ID, folder=self.tmp / "reports"), oc.local_paths(REQUEST_ID, changes.get("claim_id", CLAIM_ID), self.tmp / "reports")

    def test_a_reported_answer_moves_the_local_copy_of_this_claim_to_the_final_files(self):
        self.claimed()
        final, temporary = self.write_local()
        for path in final.values():  # a report of an earlier run that Lite never got
            path.write_text("an earlier run", encoding="utf-8")
        out = self.submit()
        self.assertEqual((out["outcome"], out["promoted"]), ("submitted", [final["md"].name, final["json"].name]))
        self.assertFalse(any(p.exists() for p in temporary.values()))
        self.assertEqual(json.loads(final["json"].read_text(encoding="utf-8"))["report"], submit_args())
        self.assertIn(REQUEST_ID, final["md"].read_text(encoding="utf-8"))

    def test_a_reported_answer_with_no_temporary_file_says_the_local_copy_is_none(self):
        # The write step did not run, so there is nothing to move: `none`, and no final file is made.
        self.claimed()
        out = self.submit()
        self.assertEqual((out["outcome"], out["promoted"], out["local_copy"]), ("submitted", [], "none"))
        self.assertFalse(any(p.exists() for p in oc.local_paths(REQUEST_ID, folder=self.tmp / "reports").values()))

    def test_an_already_reported_answer_keeps_the_final_files_and_removes_the_temporary_ones(self):
        self.claimed()
        self.submit()  # the report that Lite holds
        final, temporary = self.write_local(summary="a second run says something else", verdict="needs_person")
        for path in final.values():
            path.write_text("the files of the first run", encoding="utf-8")
        out = self.submit(summary="a second run says something else", verdict="needs_person")
        self.assertEqual((out["outcome"], out["promoted"]), ("already_submitted", []))
        self.assertEqual([p.read_text(encoding="utf-8") for p in final.values()], ["the files of the first run"] * 2)
        self.assertFalse(any(p.exists() for p in temporary.values()))

    def test_an_already_reported_answer_with_no_final_files_keeps_the_temporary_pair_and_says_so(self):
        # The step died after Lite took the report, and an engine ran it again: the temporary pair is the only local copy, and no
        # final file is made, because Lite's answer does not say whose report it holds (#193).
        self.claimed()
        self.submit()  # the report that Lite holds
        final, temporary = self.write_local()
        self.assertFalse(any(p.exists() for p in final.values()))
        out = self.submit()
        self.assertEqual((out["outcome"], out["promoted"]), ("already_submitted", []))
        self.assertFalse(any(p.exists() for p in final.values()))
        self.assertTrue(all(p.exists() for p in temporary.values()))
        self.assertEqual(json.loads(temporary["json"].read_text(encoding="utf-8"))["report"], submit_args())
        for path in temporary.values():
            self.assertEqual(len([r for r in out["reasons"] if path.name in r and "may be another claim's" in r]), 1, out["reasons"])

    def test_an_already_reported_answer_makes_no_final_file_from_a_pair_that_may_be_another_claims(self):
        # Run A claimed the request, and Lite took its report. A died before it replaced its files, so its temporary pair is on disk.
        # This claim is run B, which took over a stale key and got already_reported. B's pair must not become the final files, because
        # they would then show a report that Lite does not hold (#193).
        other = "22222222-2222-2222-2222-222222222222"
        self.claimed()
        self.submit(summary="run A says this")  # the report that Lite holds
        final, a_temporary = self.write_local(claim_id=other, summary="run A says this")
        _, b_temporary = self.write_local(summary="run B says another thing", verdict="needs_person")
        a_text = {kind: path.read_text(encoding="utf-8") for kind, path in a_temporary.items()}
        out = self.submit(summary="run B says another thing", verdict="needs_person")
        self.assertEqual((out["outcome"], out["promoted"]), ("already_submitted", []))
        self.assertFalse(any(p.exists() for p in final.values()))
        self.assertTrue(all(p.exists() for p in b_temporary.values()))
        self.assertEqual({kind: path.read_text(encoding="utf-8") for kind, path in a_temporary.items()}, a_text)
        self.assertEqual(len([r for r in out["reasons"] if "may be another claim's" in r]), 2, out["reasons"])

    def test_a_reported_answer_leaves_the_temporary_pair_of_another_claim_and_makes_the_final_pair_from_this_claim(self):
        # Two claims have a temporary pair on disk. Lite answers `reported` to this claim, so its pair becomes the final pair and the
        # other claim's pair is left as it is: a pair is never mixed from two claims.
        other = "22222222-2222-2222-2222-222222222222"
        self.claimed()
        final, a_temporary = self.write_local(claim_id=other, summary="run A says this")
        _, b_temporary = self.write_local(summary="run B says another thing", verdict="needs_person")
        a_text = {kind: path.read_text(encoding="utf-8") for kind, path in a_temporary.items()}
        out = self.submit(summary="run B says another thing", verdict="needs_person")
        self.assertEqual((out["outcome"], out["local_copy"], out["promoted"]), ("submitted", "moved", [final["md"].name, final["json"].name]))
        self.assertFalse(any(p.exists() for p in b_temporary.values()))
        self.assertEqual({kind: path.read_text(encoding="utf-8") for kind, path in a_temporary.items()}, a_text)
        saved = json.loads(final["json"].read_text(encoding="utf-8"))["report"]
        self.assertEqual((saved["claim_id"], saved["summary"]), (CLAIM_ID, "run B says another thing"))
        self.assertIn("run B says another thing", final["md"].read_text(encoding="utf-8"))
        self.assertNotIn("run A says this", final["md"].read_text(encoding="utf-8"))

    def test_an_already_reported_answer_removes_a_temporary_file_only_when_its_final_file_is_there(self):
        self.claimed()
        self.submit()
        final, temporary = self.write_local()
        final["md"].write_text("the first run", encoding="utf-8")  # the .md final is there and the .json final is not
        out = self.submit()
        self.assertEqual((out["outcome"], out["promoted"]), ("already_submitted", []))
        self.assertEqual(final["md"].read_text(encoding="utf-8"), "the first run")
        self.assertFalse(final["json"].exists())
        self.assertFalse(temporary["md"].exists())
        self.assertTrue(temporary["json"].exists())
        self.assertEqual([r for r in out["reasons"] if "kept" in r], [r for r in out["reasons"] if temporary["json"].name in r])
        self.assertEqual(len([r for r in out["reasons"] if "kept" in r]), 1, out["reasons"])

    def test_an_already_reported_answer_with_a_temporary_file_that_cannot_be_removed_gives_one_reason_and_goes_on(self):
        # #123, C29.1: Lite holds the report, the final pair is there, and removing this claim's .json temporary raises
        # PermissionError. The md temporary is gone, the json one stays, the answer still goes on, and one reason line says why.
        self.claimed()
        self.submit()  # the report that Lite holds
        final, temporary = self.write_local()
        for path in final.values():
            path.write_text("the files of the first run", encoding="utf-8")
        real_unlink = Path.unlink

        def unlink(path, missing_ok=False):
            if path.name == temporary["json"].name:
                raise PermissionError("denied (test)")
            return real_unlink(path, missing_ok=missing_ok)

        with mock.patch.object(Path, "unlink", unlink):
            out = self.submit()
        self.assertEqual((out["status"], out["continue"], out["outcome"], out["promoted"]), ("ok", True, "already_submitted", []))
        self.assertEqual([p.read_text(encoding="utf-8") for p in final.values()], ["the files of the first run"] * 2)
        self.assertFalse(temporary["md"].exists())
        self.assertTrue(temporary["json"].exists())
        self.assertEqual([r for r in out["reasons"] if temporary["json"].name in r],
                         [f"the local file {temporary['json'].name} could not be removed: PermissionError"])

    def test_a_reported_answer_with_a_temporary_file_that_cannot_be_moved_says_the_final_pair_is_split_and_goes_on(self):
        # #123, C29.1: the md temporary replaces its final file, the json temporary cannot be moved, so it stays and the old json final
        # stays. promoted lists only the file that moved.
        self.claimed()
        final, temporary = self.write_local()
        for path in final.values():
            path.write_text("an earlier run", encoding="utf-8")
        real_replace = oncall_submit.os.replace

        def replace(source, target, *args, **kwargs):
            if Path(source).name == temporary["json"].name:
                raise PermissionError("denied (test)")
            return real_replace(source, target, *args, **kwargs)

        with mock.patch.object(oncall_submit.os, "replace", replace):
            out = self.submit()
        self.assertEqual((out["status"], out["continue"], out["outcome"], out["promoted"]), ("ok", True, "submitted", [final["md"].name]))
        # The final pair now holds two reports: the output says so, in its own field and in one reason line, beside the line of the move.
        self.assertEqual(out["local_copy"], "split")
        self.assertEqual(len([r for r in out["reasons"] if "the local copy is split" in r and final["md"].name in r]), 1, out["reasons"])
        self.assertIn(REQUEST_ID, final["md"].read_text(encoding="utf-8"))
        self.assertEqual(final["json"].read_text(encoding="utf-8"), "an earlier run")
        self.assertFalse(temporary["md"].exists())
        self.assertTrue(temporary["json"].exists())
        self.assertEqual([r for r in out["reasons"] if temporary["json"].name in r],
                         [f"the local file {temporary['json'].name} could not be moved: PermissionError"])

    def test_an_answer_that_is_not_a_report_leaves_every_local_file_as_it_is(self):
        final, temporary = self.write_local()  # no claim: Lite answers lease_lost
        out = self.submit()
        self.assertEqual(out["outcome"], "submit_refused")
        self.assertTrue(all(p.exists() for p in temporary.values()))
        self.assertFalse(any(p.exists() for p in final.values()))

    def test_a_second_submit_is_already_submitted_and_still_goes_on(self):
        self.claimed()
        self.submit()
        out = self.submit(summary="a second text")
        self.assertEqual((out["status"], out["lite_status"], out["continue"], out["outcome"]), ("ok", "already_reported", True, "already_submitted"))
        self.assertEqual(json.loads(self.submit_file.read_text(encoding="utf-8"))["summary"], submit_args()["summary"])

    def test_each_refusal_of_lite_is_submit_refused_and_keeps_its_hints(self):
        self.claimed()
        for changes, word in (({"root_cause": "x" * 8001}, "refused"), ({"verdict": "maybe"}, "invalid"),
                              ({"claim_id": "11111111-1111-1111-1111-111111111111"}, "lease_lost"),
                              ({"report_format": 2}, "unsupported_format")):
            with self.subTest(word=word):
                out = self.submit(**changes)
                self.assertEqual((out["status"], out["lite_status"], out["continue"], out["outcome"]), ("error", word, False, "submit_refused"))
                self.assertEqual(out["answer"]["status"], word)
        self.assertFalse(self.submit_file.exists())

    def test_a_tool_that_lite_does_not_serve_is_a_precondition_and_is_never_called(self):
        lite = self.start("lab-night-1")
        out = oncall_submit.run({"submit": submit_args()}, CONFIG, call=lite.call, list_tools=lite.list_tools)
        self.assertEqual((out["status"], out["continue"], out["outcome"]), ("precondition", False, "submit_not_served"))
        self.assertEqual(lite.calls, [])

    def test_a_call_that_failed_is_an_error_with_the_token_hidden(self):
        def failing(name, arguments):
            raise RuntimeError("down: " + TOKEN)
        with mock.patch.object(oc, "client", return_value=(failing, lambda: [oc.SUBMIT_TOOL], TOKEN)):
            out = oncall_submit.run({"submit": submit_args()}, CONFIG)
        self.assertEqual((out["status"], out["continue"], out["outcome"]), ("error", False, "submit_failed"))
        self.assertNotIn(TOKEN, json.dumps(out))

    def test_input_that_is_not_valid_is_a_precondition_and_makes_no_call(self):
        for doc in ({}, {"submit": []}, {"submit": {"request_id": "x", "claim_id": "c"}}, {"submit": submit_args(claim_id="")},
                    {"submit": submit_args(claim_id="../x")}, {"submit": submit_args(), "extra": 1}):
            with self.subTest(doc=str(doc)[:60]):
                out = oncall_submit.run(doc, CONFIG, call=self.lite.call, list_tools=self.lite.list_tools)
                self.assertEqual((out["status"], out["continue"], out["outcome"]), ("precondition", False, "bad_input"))
        self.assertEqual(self.lite.calls, [])


class TheReport(unittest.TestCase):
    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self._tmp.cleanup)
        self.folder = Path(self._tmp.name) / "reports" / "oncall"
        self.md, self.js = (oc.local_paths(REQUEST_ID, CLAIM_ID, self.folder)[k] for k in ("md", "json"))  # the temporary files

    def write(self, report=None, **fields):
        doc = {"request_id": REQUEST_ID, "report": report or submit_args(), **fields}
        return oncall_write_report.run(doc, CONFIG, report_dir=self.folder)

    def test_the_two_files_are_written_with_the_report_and_a_fix_marked_for_a_person(self):
        fix = {"what": "Shorten the transaction", "why": "Session 57 held it open", "how_to_test": "Run it on a copy"}
        out = self.write(request={"server": "lab-f", "family": "blocking", "first_metric": "Blocking Detected"}, proposed_fix=fix)
        self.assertEqual((out["status"], out["continue"], out["outcome"]), ("ok", True, None))
        self.assertEqual(out["written"], [self.md.name, self.js.name])
        saved = json.loads(self.js.read_text(encoding="utf-8"))
        self.assertEqual(saved["report"], submit_args())  # what Lite gets, and nothing of the fix in it
        self.assertEqual(saved["proposed_fix"]["note"], "for a person, not sent")
        text = self.md.read_text(encoding="utf-8")
        for part in (REQUEST_ID, "Verdict: `real`", "Session 57 held a row lock", "lab-f", "Shorten the transaction", "for a person, not sent"):
            self.assertIn(part, text)

    def test_the_final_files_are_never_touched_and_never_made(self):
        out = self.write()
        self.assertEqual(sorted(p.name for p in self.folder.iterdir()), sorted(out["written"]))  # only the temporary files
        self.folder.mkdir(parents=True, exist_ok=True)
        final = oc.local_paths(REQUEST_ID, folder=self.folder)
        for path in final.values():
            path.write_text("the report that Lite holds", encoding="utf-8")
        out = self.write(submit_args(summary="a second run says something else", verdict="needs_person"))
        self.assertEqual((out["status"], out["continue"], out["written"]), ("ok", True, [self.md.name, self.js.name]))
        self.assertEqual([p.read_text(encoding="utf-8") for p in final.values()], ["the report that Lite holds"] * 2)
        self.assertEqual(json.loads(self.js.read_text(encoding="utf-8"))["report"]["verdict"], "needs_person")  # the new report replaced the old temporary one

    def test_a_report_with_a_claim_id_that_is_not_a_guid_names_no_file(self):
        out = self.write(submit_args(claim_id="../x"))
        self.assertEqual((out["status"], out["continue"], out["outcome"]), ("precondition", False, "bad_input"))
        self.assertFalse(self.folder.exists())

    def test_a_request_id_that_is_not_a_guid_names_no_file(self):
        for bad in ("../outside", "NUL", REQUEST_ID + "/x", ""):
            with self.subTest(request_id=bad):
                out = oncall_write_report.run({"request_id": bad, "report": submit_args(request_id=bad)}, CONFIG, report_dir=self.folder)
                self.assertEqual((out["status"], out["continue"], out["outcome"]), ("precondition", False, "bad_input"))
        self.assertFalse(self.folder.exists())
        self.assertEqual(list(self.folder.parent.parent.iterdir()), [])  # nothing was made, in or beside the folder

    def test_a_report_for_another_request_is_refused(self):
        out = self.write(submit_args(request_id="00000000-0000-0000-0000-000000000000"))
        self.assertEqual((out["status"], out["outcome"]), ("precondition", "bad_input"))

    def test_the_text_of_the_agent_never_starts_a_heading_or_carries_a_control_character(self):
        flip = chr(0x202e)  # a right-to-left override, written as chr() so the source holds no hidden character
        self.write(submit_args(root_cause=f"line one\n# A heading\n{flip}flipped", summary="s"))
        text = self.md.read_text(encoding="utf-8")
        self.assertIn("```\nline one\n# A heading\n\\u202eflipped\n```", text)
        self.assertNotIn(flip, text)

    def test_the_summary_is_fenced_with_a_fence_longer_than_its_backticks_and_names_are_code_spans(self):
        summary = "![x](http://example.invalid/a.png) and ``` inside"
        evidence = json.dumps([{"tool": "get_x", "arguments": {}, "key_numbers": 'name="a`b", n=3', "basis": "verified"}])
        self.write(submit_args(summary=summary, evidence=evidence), request={"server": "lab`f", "family": "blocking"})
        text = self.md.read_text(encoding="utf-8")
        self.assertIn("## Summary\n\n````\n" + summary + "\n````\n", text)
        self.assertIn("- Server: ``lab`f``", text)
        self.assertIn("- Verdict: `real`", text)
        self.assertIn("- `get_x`: ``name=\"a`b\", n=3`` (`verified`)", text)

    def test_a_name_that_starts_or_ends_with_a_backtick_is_padded_in_its_code_span(self):
        # A span of two backticks that holds a name starting with a backtick would read as a longer fence, so a space pads each end.
        self.write(submit_args(), request={"server": "`lab", "family": "lab`"})
        text = self.md.read_text(encoding="utf-8")
        self.assertIn("- Server: `` `lab ``", text)
        self.assertIn("- Family: `` lab` ``", text)

    def test_a_folder_that_cannot_be_made_is_an_error_that_stops(self):
        blocker = Path(self._tmp.name) / "file"
        blocker.write_text("x", encoding="utf-8")
        out = oncall_write_report.run({"request_id": REQUEST_ID, "report": submit_args()}, CONFIG, report_dir=blocker / "sub")
        self.assertEqual((out["status"], out["continue"], out["outcome"], out["written"]), ("error", False, "write_failed", []))

    def test_the_reports_folder_is_ignored_by_git(self):
        done = subprocess.run(["git", "check-ignore", "-q", "reports/oncall/" + REQUEST_ID + ".md"], cwd=ROOT)
        self.assertEqual(done.returncode, 0)


class TheEnds(unittest.TestCase):
    # Every stop that the flow driver can make, as (status, outcome): the answer of a step that stopped (the outcomes of
    # engines/oncall/README.md), the two words that the driver names itself (investigation_failed, ledger_failed), the runner-made
    # stop of a step that gave no output (error, outcome null: GW33 point 3 on #148) and the two ends of begin_step
    # (already_submitted, submit_in_progress). The ends are the ruling on PR 161: only submitted
    # and already_submitted succeed, a stop with ok or empty before the submit is incomplete, and a stop with error, unavailable
    # or precondition, or with a word that is not listed, is failed.
    STOPS = [
        (("ok", "submitted"), "succeeded"), (("ok", "already_submitted"), "succeeded"),
        (("ok", "already_succeeded"), "incomplete"), (("empty", "claim_refused"), "incomplete"),
        (("empty", "no_request"), "incomplete"), (("ok", "submit_in_progress"), "incomplete"),
        (("error", "submit_refused"), "failed"), (("error", "submit_failed"), "failed"), (("error", "window_failed"), "failed"),
        (("error", "write_failed"), "failed"), (("error", None), "failed"), (("error", "claim_failed"), "failed"),
        (("error", "investigation_failed"), "failed"), (("error", "ledger_failed"), "failed"),
        (("precondition", "submit_not_served"), "failed"), (("precondition", "bad_input"), "failed"),
        (("precondition", "investigation_failed"), "failed"), (("precondition", "report_not_made"), "failed"),
        (("precondition", "claim_not_served"), "failed"), (("precondition", None), "failed"),
        (("unavailable", "investigation_failed"), "failed"), (("unavailable", None), "failed"),
        (("ok", "a_word_nobody_defined"), "failed"), (("empty", None), "failed"),
        (("error", "submitted"), "failed"), (("precondition", "already_submitted"), "failed"),
    ]

    def test_each_stop_has_the_ledger_end_of_r5(self):
        for args, end in self.STOPS:
            with self.subTest(args=args):
                self.assertEqual(oc.ledger_end(*args), end)

    def test_ledger_end_is_the_choice_of_the_ledger_step_for_every_stop(self):
        """The engine of a flow sends the ledger step the stop and the outcome list, and the step picks the end (#155). The flow
        driver picks it with oc.ledger_end. The two must never differ, so the end of a stop does not depend on which one made it."""
        for (status, outcome), end in self.STOPS:
            with self.subTest(stop=(status, outcome)):
                doc = {"stop": {"step": "any", "status": status, "outcome": outcome}, "report": None, "outcomes": [outcome]}
                self.assertEqual(ledger_step.pick_run_status(doc, "oncall")[0], oc.ledger_end(status, outcome))
                self.assertEqual(ledger_step.pick_run_status(doc, "oncall")[0], end)


class TheRunner(unittest.TestCase):
    """The entries of steps.json and steps-no-server.json, run as the runner runs them: a step that is not valid must stop, with
    the six words and a boolean continue that the runner reads."""

    def test_each_step_runs_through_the_runner_and_stops_on_an_input_that_is_not_valid(self):
        for steps_file in ("steps.json", "steps-no-server.json"):
            steps = step_runner.load_steps(ROOT / "engines" / "step-runner" / steps_file)
            for name in ("oncall-claim", "oncall-window", "oncall-submit", "oncall-write-report"):
                with self.subTest(file=steps_file, step=name):
                    http_status, doc = step_runner.run_step(steps[name], name, b"{}", ROOT)
                    self.assertEqual((http_status, doc["status"], doc["continue"], doc["exit_code"]), (200, "precondition", False, 1), doc)
                    self.assertEqual(doc["output"]["outcome"], "bad_input")


class TheInvestigationCheck(unittest.TestCase):
    """GW33 point 4 on #148: oncall-investigation-check is the rule that the flow driver had in its own code. The run stops, with
    no report, when the investigation's continue is not true and its status is error or precondition or it gave no output."""

    def check(self, **doc):
        return oncall_investigation_check.run(doc, CONFIG)

    def stops_with(self, out, status):
        self.assertEqual((out["status"], out["continue"], out["outcome"]), (status, False, "investigation_failed"), out)

    def goes_on(self, out):
        self.assertEqual((out["status"], out["continue"], out["outcome"]), ("ok", True, None), out)

    def test_each_status_word_with_continue_false_stops_only_for_error_and_precondition(self):
        for word in step_runner.STATUS_WORDS:
            with self.subTest(status=word):
                out = self.check(investigation={"status": word, "continue": False})
                if word in ("error", "precondition"):
                    self.stops_with(out, word)
                else:
                    self.goes_on(out)

    def test_continue_true_goes_on_for_every_status_word(self):
        for word in step_runner.STATUS_WORDS:
            with self.subTest(status=word):
                self.goes_on(self.check(investigation={"status": word, "continue": True}))

    def test_a_continue_that_is_not_the_boolean_true_is_not_a_continue(self):
        for value in (False, None, "true", 1):
            with self.subTest(value=value):
                self.stops_with(self.check(investigation={"status": "error", "continue": value}), "error")
        self.stops_with(self.check(investigation={"status": "error"}), "error")

    def test_an_answer_with_no_status_word_stops_with_error(self):
        for answer in ({"continue": False}, {"status": None, "continue": False}, {}):
            with self.subTest(answer=answer):
                self.stops_with(self.check(investigation=answer), "error")

    def test_no_output_stops_with_error_whether_the_key_is_null_or_left_out(self):
        self.stops_with(self.check(investigation=None), "error")
        self.stops_with(self.check(), "error")
        for not_an_object in ([], "text", 7):
            with self.subTest(value=not_an_object):
                self.stops_with(self.check(investigation=not_an_object), "error")

    def test_the_stop_holds_the_step_own_word_and_a_field_that_is_not_read_is_refused(self):
        out = self.check(investigation=None)
        self.assertEqual(out["outcome"], "investigation_failed")
        self.assertEqual(oc.ledger_end(out["status"], out["outcome"]), "failed")
        bad = self.check(investigation=None, extra=1)
        self.assertEqual((bad["status"], bad["continue"], bad["outcome"]), ("precondition", False, "bad_input"))

    def test_the_runner_runs_the_step_and_reads_its_exit_code_from_continue(self):
        for steps_file in ("steps.json", "steps-no-server.json"):
            steps = step_runner.load_steps(ROOT / "engines" / "step-runner" / steps_file)
            for body, cont, code in ((b"{}", False, 1), (b'{"investigation": null}', False, 1),
                                     (b'{"investigation": {"status": "unavailable", "continue": false}}', True, 0)):
                with self.subTest(file=steps_file, body=body):
                    http_status, doc = step_runner.run_step(steps["oncall-investigation-check"], "oncall-investigation-check", body, ROOT)
                    self.assertEqual((http_status, doc["continue"], doc["exit_code"]), (200, cont, code), doc)


class Plants(unittest.TestCase):
    """Each rule has a defective copy here, made by patching the step. The case that guards the rule must fail on it, and the same
    case passes on the unchanged step in the classes above."""

    @staticmethod
    def stops_for_every_word_but_ok():
        return mock.patch.object(oncall_investigation_check, "STOPS_ON", ("error", "precondition", "unavailable", "not_collected"))

    @staticmethod
    def stops_for_error_only():
        return mock.patch.object(oncall_investigation_check, "STOPS_ON", ("error",))

    @staticmethod
    def skips_the_tool_list():
        def ask(name, arguments, call, list_tools, token):
            return "answer", call(name, arguments)
        return mock.patch.object(oc, "ask", ask)

    @staticmethod
    def refusal_keeps_everything():
        return mock.patch.object(oncall_claim, "refusal", lambda answer, word, token: answer)

    @staticmethod
    def window_is_two_hours():
        return mock.patch.object(oncall_window, "WINDOW_HOURS", 2)

    @staticmethod
    def window_end_is_rewritten():
        original = oncall_window.read_claim
        def read_claim(claim):
            server, family, composed = original(claim)
            return server, family, mc.iso_z(mc.parse_time(composed))
        return mock.patch.object(oncall_window, "read_claim", read_claim)

    @staticmethod
    def a_schedule_failure_stops():
        def failed_text(e, token):
            raise e
        return mock.patch.object(oc, "failed_text", failed_text)

    @staticmethod
    def a_refusal_goes_on():
        return mock.patch.object(oncall_submit, "ANSWERED", {**oncall_submit.ANSWERED, "refused": ("ok", True, "submitted")})

    @staticmethod
    def already_reported_is_a_refusal():
        return mock.patch.object(oncall_submit, "ANSWERED", {"reported": oncall_submit.ANSWERED["reported"]})

    @staticmethod
    def the_local_copy_goes_to_the_final_files():
        real = oc.local_paths
        return mock.patch.object(oc, "local_paths", lambda request_id, claim_id=None, folder=None: real(request_id, None, folder))

    @staticmethod
    def the_submit_leaves_the_local_copy_where_it_is():
        return mock.patch.object(oncall_submit, "settle_local_copy", lambda *args: [])

    @staticmethod
    def the_submit_replaces_the_final_files_on_every_answer():
        real = oncall_submit.settle_local_copy
        return mock.patch.object(oncall_submit, "settle_local_copy", lambda request_id, claim_id, reported, *rest: real(request_id, claim_id, True, *rest))

    @staticmethod
    def already_reported_deletes_the_only_copy():
        """The settle of PR 161: on already_reported the temporary pair is removed, whether or not the final files are there."""
        real = oncall_submit.settle_local_copy

        def settle(request_id, claim_id, reported, report_dir, reasons):
            if reported:
                return real(request_id, claim_id, reported, report_dir, reasons)
            for path in oc.local_paths(request_id, claim_id, report_dir).values():
                path.unlink(missing_ok=True)
            return []
        return mock.patch.object(oncall_submit, "settle_local_copy", settle)

    @staticmethod
    def already_reported_moves_the_temporary_files_to_missing_final_names():
        """The rule of the first #193 fix: on already_reported a temporary file whose final file is not there becomes the final file."""
        real = oncall_submit.settle_local_copy

        def settle(request_id, claim_id, reported, report_dir, reasons):
            if reported:
                return real(request_id, claim_id, reported, report_dir, reasons)
            promoted = []
            final, temporary = oc.local_paths(request_id, None, report_dir), oc.local_paths(request_id, claim_id, report_dir)
            for kind, path in temporary.items():
                if final[kind].exists():
                    path.unlink(missing_ok=True)
                elif path.exists():
                    path.replace(final[kind])
                    promoted.append(final[kind].name)
            return promoted
        return mock.patch.object(oncall_submit, "settle_local_copy", settle)

    @staticmethod
    def already_reported_removes_both_temporary_files_once_one_final_file_is_there():
        real = oncall_submit.settle_local_copy

        def settle(request_id, claim_id, reported, report_dir, reasons):
            if not reported and any(p.exists() for p in oc.local_paths(request_id, None, report_dir).values()):
                for path in oc.local_paths(request_id, claim_id, report_dir).values():
                    path.unlink(missing_ok=True)
                return []
            return real(request_id, claim_id, reported, report_dir, reasons)
        return mock.patch.object(oncall_submit, "settle_local_copy", settle)

    @staticmethod
    def already_reported_leaves_the_temporary_files():
        real = oncall_submit.settle_local_copy

        def settle(request_id, claim_id, reported, report_dir, reasons):
            return real(request_id, claim_id, reported, report_dir, reasons) if reported else []
        return mock.patch.object(oncall_submit, "settle_local_copy", settle)

    @staticmethod
    def the_fix_is_dropped():
        return mock.patch.object(oncall_write_report, "read_fix", lambda fix: None)

    @staticmethod
    def any_request_id_names_a_file():
        class Anything:
            @staticmethod
            def fullmatch(text):
                return isinstance(text, str) and bool(text)
        return mock.patch.object(oc, "REQUEST_ID", Anything)

    @staticmethod
    def a_refused_submit_ends_the_run_as_succeeded():
        return mock.patch.object(oc, "ledger_end", lambda status, outcome: "succeeded")

    @staticmethod
    def the_claim_word_is_not_read():
        real = oc.ask
        def ask(name, arguments, call, list_tools, token):
            kind, payload = real(name, arguments, call, list_tools, token)
            if kind == "answer" and payload.get("status") == "already_claimed":
                payload = {**payload, "status": "claimed", "request_id": arguments["request_id"], "claim_id": CLAIM_ID}
            return kind, payload
        return mock.patch.object(oc, "ask", ask)

    @staticmethod
    def a_code_span_is_not_padded():
        def code(text):
            shown = mc.shown(text) or "(empty)"
            fence = "`" * (max((len(list(run)) for char, run in itertools.groupby(shown) if char == "`"), default=0) + 1)
            return f"{fence}{shown}{fence}"
        return mock.patch.object(oncall_write_report, "code", code)

    @staticmethod
    def no_temporary_file_is_moved():
        """local_copy_state as the first version read it: a pair that is gone counts as moved, even when nothing was promoted."""
        def state(request_id, claim_id, report_dir, promoted):
            left = [p for p in oc.local_paths(request_id, claim_id, report_dir).values() if p.exists()]
            if not left:
                return "moved"
            return "split" if promoted else "not_moved"
        return mock.patch.object(oncall_submit, "local_copy_state", state)

    @staticmethod
    def caught(case_class, method, patch):
        """True when the case fails or errors with the plant applied."""
        result = unittest.TestResult()
        with patch:
            case_class(method).run(result)
        return not result.wasSuccessful()

    def test_each_plant_fails_its_case(self):
        plants = [
            ("the claim does not ask tools/list first", self.skips_the_tool_list(), TheClaim, "test_a_tool_that_lite_does_not_serve_is_a_precondition_and_is_never_called"),
            ("the submit does not ask tools/list first", self.skips_the_tool_list(), TheSubmit, "test_a_tool_that_lite_does_not_serve_is_a_precondition_and_is_never_called"),
            ("the word of the claim is not read", self.the_claim_word_is_not_read(), TheClaim, "test_the_second_claim_is_refused_cleanly_with_only_lites_word_and_message"),
            ("a refusal keeps the whole answer", self.refusal_keeps_everything(), TheClaim, "test_a_refusal_never_carries_the_rest_of_the_answer_and_the_token_is_hidden_in_its_message"),
            ("the window lasts two hours", self.window_is_two_hours(), TheWindow, "test_the_window_ends_at_composed_at_as_lite_wrote_it_and_the_schedules_are_read_per_collector"),
            ("the window end is rewritten, not copied", self.window_end_is_rewritten(), TheWindow, "test_the_window_ends_at_composed_at_as_lite_wrote_it_and_the_schedules_are_read_per_collector"),
            ("a failed schedule read stops the step", self.a_schedule_failure_stops(), TheWindow, "test_a_schedule_read_that_failed_is_a_read_error_for_the_gate_and_never_a_stop"),
            ("a refusal of Lite goes on as submitted", self.a_refusal_goes_on(), TheSubmit, "test_each_refusal_of_lite_is_submit_refused_and_keeps_its_hints"),
            ("already_reported is a refusal", self.already_reported_is_a_refusal(), TheSubmit, "test_a_second_submit_is_already_submitted_and_still_goes_on"),
            ("the local copy goes to the final files", self.the_local_copy_goes_to_the_final_files(), TheReport, "test_the_final_files_are_never_touched_and_never_made"),
            ("the submit leaves the local copy where it is", self.the_submit_leaves_the_local_copy_where_it_is(), TheSubmit, "test_a_reported_answer_moves_the_local_copy_of_this_claim_to_the_final_files"),
            ("the submit replaces the final files on every answer", self.the_submit_replaces_the_final_files_on_every_answer(), TheSubmit, "test_an_already_reported_answer_keeps_the_final_files_and_removes_the_temporary_ones"),
            ("already_reported deletes the only local copy", self.already_reported_deletes_the_only_copy(), TheSubmit, "test_an_already_reported_answer_with_no_final_files_keeps_the_temporary_pair_and_says_so"),
            ("already_reported moves a temporary file to a missing final name (the first rule of #193), resent claim", self.already_reported_moves_the_temporary_files_to_missing_final_names(), TheSubmit, "test_an_already_reported_answer_with_no_final_files_keeps_the_temporary_pair_and_says_so"),
            ("already_reported moves a temporary file to a missing final name (the first rule of #193), another claim", self.already_reported_moves_the_temporary_files_to_missing_final_names(), TheSubmit, "test_an_already_reported_answer_makes_no_final_file_from_a_pair_that_may_be_another_claims"),
            ("already_reported moves a temporary file to a missing final name (the first rule of #193), mixed pair", self.already_reported_moves_the_temporary_files_to_missing_final_names(), TheSubmit, "test_an_already_reported_answer_removes_a_temporary_file_only_when_its_final_file_is_there"),
            ("already_reported removes both temporary files once one final file is there", self.already_reported_removes_both_temporary_files_once_one_final_file_is_there(), TheSubmit, "test_an_already_reported_answer_removes_a_temporary_file_only_when_its_final_file_is_there"),
            ("already_reported leaves the temporary files of a final file that is there", self.already_reported_leaves_the_temporary_files(), TheSubmit, "test_an_already_reported_answer_keeps_the_final_files_and_removes_the_temporary_ones"),
            ("the proposed fix is not written", self.the_fix_is_dropped(), TheReport, "test_the_two_files_are_written_with_the_report_and_a_fix_marked_for_a_person"),
            ("any text names a file", self.any_request_id_names_a_file(), TheReport, "test_a_request_id_that_is_not_a_guid_names_no_file"),
            ("a refused submit ends the run as a success", self.a_refused_submit_ends_the_run_as_succeeded(), TheEnds, "test_each_stop_has_the_ledger_end_of_r5"),
            ("the check stops for unavailable and not_collected", self.stops_for_every_word_but_ok(), TheInvestigationCheck, "test_each_status_word_with_continue_false_stops_only_for_error_and_precondition"),
            ("the check stops for error only", self.stops_for_error_only(), TheInvestigationCheck, "test_each_status_word_with_continue_false_stops_only_for_error_and_precondition"),
            ("a code span is not padded for a name that starts or ends with a backtick", self.a_code_span_is_not_padded(), TheReport, "test_a_name_that_starts_or_ends_with_a_backtick_is_padded_in_its_code_span"),
            ("a report with no temporary file counts as moved", self.no_temporary_file_is_moved(), TheSubmit, "test_a_reported_answer_with_no_temporary_file_says_the_local_copy_is_none"),
        ]
        self.assertEqual(len(plants), 25)
        for description, patch, case_class, method in plants:
            with self.subTest(plant=description):
                self.assertTrue(self.caught(case_class, method, patch), f"the planted defect '{description}' passed its case")


if __name__ == "__main__":
    unittest.main()
