"""Test of the incident night of lite_replay.py (#132): lab-incident-1 with its open blocking request, and the claim and the
submit that keep state.

    python -B -m unittest discover -s engines/lite-replay/tests

Every server here is on 127.0.0.1 with port 0, and the files are in a temporary folder. No test calls a model, a SQL Server,
Lite or any port of the lab's other services. The test_lite_replay.py classes hold the morning check's night, and the case
`test_the_morning_checks_night_has_no_investigation_tools` here says that the incident night leaves it as it was. A plant is
a defective copy of one rule that the case of that rule must reject (see Plants).
"""
import http.client
import json
import shutil
import subprocess
import sys
import tempfile
import threading
import unittest
from pathlib import Path
from unittest import mock

HERE = Path(__file__).resolve().parent
REPLAY = HERE.parent
sys.path.insert(0, str(REPLAY))
import lite_replay  # noqa: E402

NIGHT = "lab-incident-1"
NIGHT_DIR = REPLAY / "nights" / NIGHT
TOKEN = "incident-test-token"
SERVER = "lab-f"
FACTS = json.loads((NIGHT_DIR / "investigation.json").read_text(encoding="utf-8"))
REQUEST_ID = FACTS["request_id"]
CLAIM_ID = json.loads((NIGHT_DIR / "claim_investigation_request.json").read_text(encoding="utf-8"))["_"]["claim_id"]
AGENT = "lab-oncall"
WINDOW = {"server_name": SERVER, "hours_back": 1, "as_of": "2026-02-03T14:21:00.000000Z"}
EVIDENCE = [{"tool": "get_blocked_process_reports", "arguments": WINDOW, "key_numbers": "4 reports, longest wait 67300 ms",
             "basis": "verified"}]


def report(**changes):
    """The arguments of a valid submit_investigation_report call, with `changes` on top."""
    arguments = {"request_id": REQUEST_ID, "claim_id": CLAIM_ID, "report_format": 1, "verdict": "real",
                 "root_cause": "Session 57 held a row lock on dbo.Users in an open transaction.",
                 "evidence": json.dumps(EVIDENCE), "summary": "Four sessions waited on session 57."}
    arguments.update(changes)
    return arguments


class Running:
    """A replay on a free port, served from a thread. `call` returns the parsed text of a tool result and its isError."""

    def __init__(self, replay):
        self.replay = replay
        self.server = lite_replay.make_server(replay, 0)
        self.port = self.server.server_address[1]
        threading.Thread(target=self.server.serve_forever, daemon=True).start()

    def close(self):
        self.server.shutdown()
        self.server.server_close()

    def rpc(self, method, params=None):
        body = json.dumps({"jsonrpc": "2.0", "id": 1, "method": method, "params": params or {}})
        conn = http.client.HTTPConnection("127.0.0.1", self.port, timeout=10)
        try:
            conn.request("POST", "/", body=body, headers={"Content-Type": "application/json", "Authorization": "Bearer " + TOKEN})
            return json.loads(conn.getresponse().read())
        finally:
            conn.close()

    def raw_call(self, name, arguments):
        return self.rpc("tools/call", {"name": name, "arguments": arguments})

    def call(self, name, arguments):
        """The answer of a tool as a dict. A result with isError true fails the case, because the answers here are statuses."""
        result = self.raw_call(name, arguments)["result"]
        assert result["isError"] is False, result["content"][0]["text"]
        return json.loads(result["content"][0]["text"])


class IncidentCase(unittest.TestCase):
    """A fresh replay of the incident night for each case, with a submit file in a folder of its own. `replay_class` is the
    thing that the Plants class swaps for a defective copy."""

    replay_class = lite_replay.Replay

    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self._tmp.cleanup)
        self.tmp = Path(self._tmp.name)
        self.submit_file = self.tmp / "submitted.json"
        self.lite = self.start(submit_file=self.submit_file)

    def start(self, **kwargs):
        running = Running(self.replay_class(NIGHT, **kwargs))
        self.addCleanup(running.close)
        return running

    def claim(self, lite=None, **changes):
        return (lite or self.lite).call("claim_investigation_request", {"request_id": REQUEST_ID, "agent_id": AGENT, **changes})

    def submit(self, lite=None, **changes):
        return (lite or self.lite).call("submit_investigation_report", report(**changes))

    def listed(self, lite=None, **arguments):
        return (lite or self.lite).call("list_investigation_requests", arguments)


class LiteRules(IncidentCase):
    """Rules of Lite's investigation tools that the replay copies (#123): the evidence tool, the reserved agent ids, the optional
    arguments of the submit, and the night named in a state file."""

    def test_a_number_or_a_boolean_is_a_tool_name_of_an_evidence_item_as_lite_reads_it(self):
        # Lite's ValidateEvidence asks for a JsonValue whose ToString is not blank: 5 and true are, an object, an array, null and blank text are not
        for tool in (5, 2.5, True, False, "get_wait_stats"):
            with self.subTest(tool=tool):
                lite = self.start()
                self.claim(lite)
                item = {**EVIDENCE[0], "tool": tool}
                self.assertEqual(self.submit(lite, evidence=json.dumps([item]))["status"], "reported")
        for tool in ({"a": 1}, [5], None, "", "  "):
            with self.subTest(tool=tool):
                lite = self.start()
                self.claim(lite)
                got = self.submit(lite, evidence=json.dumps([{**EVIDENCE[0], "tool": tool}]))
                self.assertEqual((got["status"], got["hints"]), ("invalid", {"parameter": "evidence"}))
                self.assertIn("item 0 has no tool", got["message"])

    def test_the_names_the_journal_writes_under_are_not_an_agent_id_in_any_letter_case(self):
        for name in ("invalid", "unclaimed", "legacy-token", "Unclaimed", "INVALID", "Legacy-Token"):
            with self.subTest(agent_id=name):
                got = self.claim(agent_id=name)
                self.assertEqual(got["status"], "agent_id_is_named_token")
                self.assertEqual(got["message"], f"agent_id {name} is a reserved name the journal uses when no agent made a call. "
                                                 "Use a different agent_id on this token.")
        self.assertEqual(self.claim(agent_id="invalid-2")["status"], "claimed", "only the names themselves are reserved")
        self.assertEqual(self.claim(agent_id="bad id!")["status"], "invalid", "any other bad id is the agent_id rule's")

    def test_the_submit_lists_the_four_optional_arguments_of_lite(self):
        listed = {t["name"]: t for t in self.lite.rpc("tools/list")["result"]["tools"]}["submit_investigation_report"]
        properties = listed["inputSchema"]["properties"]
        for key in ("links", "family_of", "queries_run", "follow_up_at"):
            with self.subTest(argument=key):
                self.assertEqual(properties[key]["type"], "string")
                self.assertNotIn(key, listed["inputSchema"]["required"])
        self.assertIn("at most 20 statement strings, each at most 2,000 characters", properties["queries_run"]["description"])
        self.assertIn("at most 30 days ahead", properties["follow_up_at"]["description"])
        self.claim()
        self.assertEqual(self.submit(links="[]", family_of="", queries_run="[]", follow_up_at="")["status"], "reported")

    def test_a_state_file_names_its_night_and_a_file_of_another_night_is_refused(self):
        state = self.tmp / "state.json"
        first = self.start(state_file=state)
        self.assertEqual(self.claim(first)["status"], "claimed")
        self.assertEqual(json.loads(state.read_text(encoding="utf-8"))["night"], NIGHT)
        state.write_text(json.dumps({"claim": None, "report": None, "night": "lab-night-1"}), encoding="utf-8")
        with self.assertRaises(ValueError) as caught:
            lite_replay.Replay(NIGHT, state_file=state)
        self.assertIn("holds the state of night lab-night-1, not of night " + NIGHT, str(caught.exception))
        # a file the night wrote before it named itself has no night key and is read as before
        state.write_text(json.dumps({"claim": None, "report": None}), encoding="utf-8")
        self.assertEqual(self.claim(self.start(state_file=state))["status"], "claimed")


class TheRequest(IncidentCase):
    def test_list_shows_the_one_open_blocking_request(self):
        answer = self.listed(state="open", family="blocking")
        self.assertEqual((answer["status"], answer["requests_returned"], answer["truncated"]), ("ok", 1, False))
        row = answer["requests"][0]
        self.assertEqual((row["request_id"], row["family"], row["first_metric"], row["state"], row["server_name"]),
                         (REQUEST_ID, "blocking", "Blocking Detected", "open", SERVER))
        self.assertEqual((row["claimed_by"], row["lease_until"], row["claim_count"], row["reported_at"]), (None, None, 0, None))

    def test_list_filters_give_empty_for_what_does_not_match_and_refuse_a_word_that_lite_refuses(self):
        for arguments in ({"family": "resources"}, {"state": "claimed"}, {"state": "reported"}, {"family": "blocking", "state": "expired"}):
            with self.subTest(arguments=arguments):
                answer = self.listed(**arguments)
                self.assertEqual((answer["status"], answer["requests_returned"], answer["requests"]), ("empty", 0, []))
                self.assertEqual(answer["message"], "No investigation request matches these filters.")
        self.assertEqual(self.listed(server_name=SERVER)["requests_returned"], 1)
        self.assertEqual(self.listed(server_name="LAB")["requests_returned"], 1, "a partial name finds it, as in Lite")
        for arguments, parameter in (({"state": "done"}, "state"), ({"family": "cpu"}, "family"), ({"limit": 0}, "limit"),
                                     ({"limit": 101}, "limit"), ({"server_name": "lab-x"}, "server_name")):
            with self.subTest(arguments=arguments):
                answer = self.listed(**arguments)
                self.assertEqual((answer["status"], answer["hints"]), ("invalid", {"parameter": parameter}))

    def test_the_request_is_claimed_once_and_the_second_claim_is_already_claimed(self):
        first = self.claim()
        self.assertEqual((first["status"], first["request_id"], first["claim_id"], first["claim_count"]),
                         ("claimed", REQUEST_ID, CLAIM_ID, 1))
        self.assertEqual((first["brief_format"], first["report_formats"]), (1, [1]))
        self.assertEqual(first["brief"]["request"]["id"], REQUEST_ID)
        self.assertEqual(first["brief"]["report_contract"]["tool"], "submit_investigation_report")
        second = self.claim()
        self.assertEqual(second["status"], "already_claimed")
        self.assertEqual(second["message"], "Another claim holds a live lease on this request.")
        self.assertNotIn("claim_id", second, "a second claim must not hand out the claim_id")
        self.assertEqual(self.claim()["status"], "already_claimed", "and it stays so")

    def test_the_list_follows_the_claim_and_the_report(self):
        self.claim()
        row = self.listed()["requests"][0]
        self.assertEqual((row["state"], row["claimed_by"], row["claim_count"], row["lease_until"], row["reported_at"]),
                         ("claimed", AGENT, 1, "2026-02-03T14:36:00Z", None))
        self.assertEqual(self.listed(state="open")["status"], "empty", "a run that lists open requests after the claim finds none")
        self.submit()
        row = self.listed()["requests"][0]
        self.assertEqual((row["state"], row["reported_at"]), ("reported", FACTS["reported_at"]))
        self.assertEqual(self.listed(state="reported")["requests_returned"], 1)

    def test_a_claim_after_the_report_is_not_open_as_lites_store_answers_a_reported_request(self):
        self.claim()
        self.assertEqual(self.submit()["status"], "reported")
        answer = self.claim()
        self.assertEqual((answer["status"], answer["message"]), ("not_open", "The request is not open to a claim: reported."))
        self.assertNotIn("claim_id", answer)

    def test_an_id_is_read_in_the_forms_of_net_guid_parse_and_in_no_other(self):
        """Guid.TryParse reads 32 digits, the 8-4-4-4-12 groups, braces or parentheses around them, and trims white space. Python's
        uuid.UUID also reads a urn:uuid: prefix and a hyphen anywhere, and not the parentheses (#123)."""
        for form in ("urn:uuid:" + REQUEST_ID, REQUEST_ID.replace("-", "", 1), "{" + REQUEST_ID + ")", "[" + REQUEST_ID + "]",
                     REQUEST_ID + "0", "{" + REQUEST_ID.replace("-", "") + "}"):
            with self.subTest(refused=form):
                self.assertIn("is not a request id", self.claim(request_id=form)["message"])
        forms = (" " + REQUEST_ID + "\n", "{" + REQUEST_ID + "}", "(" + REQUEST_ID + ")", REQUEST_ID.replace("-", ""),
                 REQUEST_ID.upper())
        # the first form claims the request and each later one finds it claimed: every one is the request's id
        self.assertEqual([self.claim(request_id=form)["status"] for form in forms], ["claimed"] + ["already_claimed"] * 4)

    def test_a_claim_is_refused_for_an_id_that_is_not_the_request_or_an_agent_that_is_not_a_name(self):
        other = "00000000-0000-4000-8000-000000000000"
        self.assertEqual(self.claim(request_id=other)["status"], "not_found")
        self.assertEqual(self.claim(request_id="not-a-guid")["message"], "request_id 'not-a-guid' is not a request id.")
        for agent in ("", "has space", "x" * 65, "line\nbreak"):
            with self.subTest(agent=agent):
                answer = self.claim(agent_id=agent)
                self.assertEqual((answer["status"], answer["hints"]), ("invalid", {"parameter": "agent_id"}))
        self.assertEqual(self.claim(brief_format=2)["status"], "unsupported_format")
        self.assertEqual(self.claim()["status"], "claimed", "none of the refusals took the claim")


class TheReport(IncidentCase):
    def test_the_report_is_taken_once_and_the_file_holds_the_first_arguments(self):
        self.claim()
        first = self.submit(summary="the first summary", proposed_note="Watch session 57.")
        self.assertEqual((first["status"], first["request_id"], first["proposed_note"]), ("reported", REQUEST_ID, "pending"))
        written = json.loads(self.submit_file.read_text(encoding="utf-8"))
        self.assertEqual(written, report(summary="the first summary", proposed_note="Watch session 57."))
        second = self.submit(summary="the second summary", verdict="false_positive")
        self.assertEqual((second["status"], second["message"]), ("already_reported", "The request already holds a report."))
        self.assertEqual(json.loads(self.submit_file.read_text(encoding="utf-8"))["summary"], "the first summary")
        self.assertEqual(json.loads(self.submit_file.read_text(encoding="utf-8"))["verdict"], "real")
        self.assertEqual(self.submit()["status"], "already_reported")

    def test_a_report_with_no_note_answers_a_null_proposed_note(self):
        self.claim()
        self.assertIsNone(self.submit()["proposed_note"])

    def test_a_report_that_is_not_taken_changes_nothing_and_writes_no_file(self):
        self.assertEqual(self.submit()["status"], "lease_lost", "no claim holds the request yet")
        self.claim()
        other_claim = "00000000-0000-4000-8000-000000000001"
        self.assertEqual(self.submit(claim_id=other_claim)["status"], "lease_lost")
        self.assertEqual(self.submit(request_id="00000000-0000-4000-8000-000000000002")["status"], "not_found")
        self.assertEqual(self.submit(report_format=2)["status"], "unsupported_format")
        self.assertFalse(self.submit_file.exists())
        self.assertEqual(self.listed()["requests"][0]["state"], "claimed")
        self.assertEqual(self.submit()["status"], "reported", "the right call still reports after all of those")

    def test_an_invalid_report_lists_every_problem_at_once(self):
        self.claim()
        answer = self.submit(verdict="maybe", root_cause=" ", summary="x" * 4001, evidence=json.dumps([{"tool": "t", "basis": "guessed"}]),
                             action_proposals='[{"a": 1}]')
        self.assertEqual((answer["status"], answer["hints"]), ("invalid", {"parameter": "verdict"}))
        for field in ("verdict:", "root_cause:", "summary:", "evidence:", "action_proposals:"):
            self.assertIn(field, answer["message"])
        for words in ("item 0 has no arguments", "item 0 has no key_numbers", "basis 'guessed' is not verified or inferred"):
            self.assertIn(words, answer["message"])
        self.assertFalse(self.submit_file.exists())
        for evidence in ("", "not json", "[]", "{}", json.dumps([{"tool": "t", "arguments": {}, "key_numbers": "1"}])):
            with self.subTest(evidence=evidence):
                self.assertEqual(self.submit(evidence=evidence)["status"], "invalid")
        self.assertEqual(self.submit()["status"], "reported", "a refused report does not use up the one report")

    def test_a_report_over_a_size_cap_is_refused_with_the_parameter_and_the_cap_as_lite_refuses_it(self):
        # InvestigationToolCore.CapProblems: root_cause 8000, 50 evidence items, 1000 for a string value, 32768 bytes of evidence.
        def evidence(count=1, key_numbers="4 reports"):
            return json.dumps([{**EVIDENCE[0], "key_numbers": key_numbers}] * count)

        self.claim()
        cases = [
            ("root_cause", 8000, report(root_cause="r" * 8001), "root_cause: 8001 characters, over 8000."),
            ("evidence", 50, report(evidence=evidence(51)), "evidence: 51 items, over 50."),
            ("evidence", 1000, report(evidence=evidence(key_numbers="k" * 1001)),
             "evidence: a string value of 1001 characters, over 1000."),
            ("evidence", 32768, report(evidence=evidence(40, "k" * 1000)), "bytes as stored, over 32768."),
        ]
        for parameter, cap, arguments, sentence in cases:
            with self.subTest(parameter=parameter, cap=cap):
                answer = self.lite.call("submit_investigation_report", arguments)
                self.assertEqual((answer["status"], answer["hints"]), ("refused", {"parameter": parameter, "cap": cap}))
                self.assertIn("The report was not stored: it is over a size cap.", answer["message"])
                self.assertIn(sentence, answer["message"])
        self.assertFalse(self.submit_file.exists())
        self.assertEqual(self.listed()["requests"][0]["state"], "claimed")
        at_the_caps = report(root_cause="r" * 8000, evidence=evidence(key_numbers="k" * 1000))
        self.assertEqual(self.lite.call("submit_investigation_report", at_the_caps)["status"], "reported",
                         "a report at its caps is not over them")

    def test_every_cap_that_a_report_is_over_is_listed_and_the_first_is_named(self):
        self.claim()
        answer = self.submit(root_cause="r" * 8001, evidence=json.dumps([EVIDENCE[0]] * 51))
        self.assertEqual((answer["status"], answer["hints"]), ("refused", {"parameter": "root_cause", "cap": 8000}))
        self.assertIn("root_cause: 8001 characters", answer["message"])
        self.assertIn("evidence: 51 items", answer["message"])

    def test_a_cap_is_refused_after_unsupported_format_and_before_invalid(self):
        self.claim()
        over = {"root_cause": "r" * 8001}
        answer = self.submit(report_format=2, **over)
        self.assertEqual(answer["status"], "unsupported_format")
        answer = self.submit(verdict="maybe", **over)
        self.assertEqual((answer["status"], answer["hints"]["parameter"]), ("refused", "root_cause"), "refused, not invalid")
        self.assertEqual(self.submit(verdict="maybe")["status"], "invalid", "and invalid when no cap is passed")

    def test_the_caps_count_utf16_units_not_code_points(self):
        emoji = chr(0x1F600)  # one code point, two UTF-16 units
        self.claim()
        answer = self.submit(root_cause=emoji * 4001)  # 4001 code points, 8002 units
        self.assertEqual((answer["status"], answer["hints"]), ("refused", {"parameter": "root_cause", "cap": 8000}))
        self.assertIn("8002 characters", answer["message"])
        item = {**EVIDENCE[0], "key_numbers": emoji * 501}  # 501 code points, 1002 units
        answer = self.submit(evidence=json.dumps([item]))
        self.assertEqual((answer["status"], answer["hints"]), ("refused", {"parameter": "evidence", "cap": 1000}))
        self.assertIn("1002 characters", answer["message"])
        answer = self.submit(summary=emoji * 2001)  # 2001 code points, 4002 units: invalid in Lite
        self.assertEqual((answer["status"], answer["hints"]), ("invalid", {"parameter": "summary"}))
        self.assertIn("summary: 4002 characters, over 4000.", answer["message"])
        answer = self.submit(proposed_note=emoji * 1001)  # 2002 units
        self.assertEqual((answer["status"], answer["hints"]), ("invalid", {"parameter": "proposed_note"}))
        self.assertEqual(self.submit(root_cause=emoji * 4000, summary=emoji * 2000)["status"], "reported",
                         "8000 and 4000 units are at the caps")

    def test_evidence_that_lites_parser_refuses_is_invalid_not_reported(self):
        self.claim()
        item = '{"tool": "t", "arguments": {}, "key_numbers": %s, "basis": "verified"}'
        for what, evidence in (("NaN", "[" + item % "NaN" + "]"), ("Infinity", "[" + item % "Infinity" + "]"),
                               ("-Infinity", "[" + item % "-Infinity" + "]"), ("nested too deep", "[" * 100000)):
            with self.subTest(evidence=what):
                answer = self.submit(evidence=evidence)
                self.assertEqual((answer["status"], answer["hints"]), ("invalid", {"parameter": "evidence"}))
                self.assertIn("evidence: is not JSON", answer["message"])
        self.assertEqual(self.submit(evidence="[" + item % "1.5e3" + "]")["status"], "reported", "a number is still a number")

    def test_a_second_report_with_another_claim_id_after_the_report_is_already_reported(self):
        self.claim()
        self.assertEqual(self.submit()["status"], "reported")
        answer = self.submit(claim_id="00000000-0000-4000-8000-000000000001")
        self.assertEqual(answer["status"], "already_reported", "Lite's store: not_found, already_reported, not_open, lease_lost")
        self.assertEqual(self.submit(request_id="00000000-0000-4000-8000-000000000002")["status"], "not_found")

    def test_no_submit_file_given_means_no_file_is_written_and_the_answer_is_the_same(self):
        lite = self.start()
        self.claim(lite)
        self.assertEqual(self.submit(lite)["status"], "reported")
        self.assertEqual(self.submit(lite)["status"], "already_reported")
        self.assertEqual(list(self.tmp.iterdir()), [])


class TheState(IncidentCase):
    def test_two_replays_do_not_share_state_unless_they_are_given_one_state_file(self):
        self.assertEqual(self.claim()["status"], "claimed")
        other = self.start()
        self.assertEqual(self.claim(other)["status"], "claimed", "a second replay in memory starts clean")
        self.assertEqual(self.claim()["status"], "already_claimed")
        self.assertEqual(self.submit()["status"], "reported")
        self.assertEqual(self.listed(other)["requests"][0]["state"], "claimed", "and the report of the first is not seen")

    def test_two_replays_that_are_given_one_state_file_share_the_claim_and_the_report(self):
        state = self.tmp / "state.json"
        first, second = self.start(state_file=state), self.start(state_file=state, submit_file=self.submit_file)
        self.assertEqual(self.claim(first)["status"], "claimed")
        self.assertEqual(self.claim(second)["status"], "already_claimed")
        self.assertEqual(self.submit(second)["status"], "reported")
        self.assertEqual(self.submit(first)["status"], "already_reported")
        self.assertEqual(self.listed(first)["requests"][0]["state"], "reported")
        state.unlink()
        self.assertEqual(self.claim(first)["status"], "claimed", "deleting the file resets the state")

    def test_a_state_file_that_is_not_valid_is_refused_at_start_and_by_a_call_that_finds_it_broken_later(self):
        state = self.tmp / "state.json"
        state.write_text("{oops", encoding="utf-8")
        with self.assertRaises(ValueError) as caught:
            self.replay_class(NIGHT, state_file=state)
        self.assertIn("state.json is not JSON", str(caught.exception))
        state.write_text('{"claim": 5, "report": null}', encoding="utf-8")
        with self.assertRaises(ValueError):
            self.replay_class(NIGHT, state_file=state)
        state.unlink()
        lite = self.start(state_file=state)
        state.write_text("[]", encoding="utf-8")
        result = lite.raw_call("claim_investigation_request", {"request_id": REQUEST_ID, "agent_id": AGENT})["result"]
        self.assertTrue(result["isError"])
        self.assertIn("state.json", result["content"][0]["text"])

    def test_a_state_file_of_deeply_nested_brackets_is_refused_at_start_like_any_other_bad_file(self):
        state = self.tmp / "state.json"
        state.write_text("[" * 20000, encoding="utf-8")
        with self.assertRaises(ValueError) as caught:
            self.replay_class(NIGHT, state_file=state)
        self.assertIn("state.json is not JSON", str(caught.exception))

    def test_a_write_that_fails_leaves_the_state_file_as_it_was_and_no_temp_file_behind(self):
        state = self.tmp / "state.json"
        lite = self.start(state_file=state)
        with mock.patch.object(lite_replay.os, "replace", side_effect=OSError("disk full")):
            result = lite.raw_call("claim_investigation_request", {"request_id": REQUEST_ID, "agent_id": AGENT})["result"]
        self.assertTrue(result["isError"])
        self.assertIn("disk full", result["content"][0]["text"])
        self.assertEqual(sorted(p.name for p in self.tmp.iterdir()), [], "no state file, and no half of one")
        self.assertEqual(self.claim(lite)["status"], "claimed")
        self.assertEqual(json.loads(state.read_text(encoding="utf-8"))["claim"]["agent_id"], AGENT)
        self.assertEqual([p.name for p in self.tmp.iterdir()], ["state.json"])

    def test_the_command_line_takes_a_state_file_and_a_submit_file(self):
        state = self.tmp / "state.json"
        proc = subprocess.Popen([sys.executable, "-I", str(REPLAY / "lite_replay.py"), "--port", "0", "--night", NIGHT,
                                 "--state-file", str(state), "--submit-file", str(self.submit_file)],
                                stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True)
        try:
            first_line = proc.stdout.readline()
            self.assertIn(f"night {NIGHT}, 34 tools", first_line)
            port = int(first_line.split("127.0.0.1:")[1].split("/")[0])
            lite = Running.__new__(Running)
            lite.port = port
            self.assertEqual(self.claim(lite)["status"], "claimed")
            self.assertEqual(self.submit(lite)["status"], "reported")
        finally:
            proc.terminate()
            proc.communicate(timeout=20)
        self.assertEqual(json.loads(state.read_text(encoding="utf-8"))["report"], {"claim_id": CLAIM_ID})
        self.assertEqual(json.loads(self.submit_file.read_text(encoding="utf-8")), report())


class TheNights(unittest.TestCase):
    def test_the_morning_checks_night_has_no_investigation_tools(self):
        replay = lite_replay.Replay("lab-night-1")
        self.assertEqual(len(replay.tools), 31)
        self.assertEqual({t["name"] for t in replay.tools} & set(lite_replay.INVESTIGATION_TOOLS), set())
        self.assertIsNone(replay.investigation)
        for name in lite_replay.INVESTIGATION_TOOLS:
            with self.subTest(tool=name):
                answer = replay.handle({"jsonrpc": "2.0", "id": 1, "method": "tools/call", "params": {"name": name, "arguments": {}}})
                self.assertEqual(answer["error"]["code"], -32602)
        # the same answer as before for a read of the night: nothing here changed its text
        text = replay.handle({"jsonrpc": "2.0", "id": 1, "method": "tools/call", "params": {
            "name": "get_blocking_stats", "arguments": {"server_name": "lab-b", "hours_back": 12, "as_of": "2026-01-15T06:00:00Z"}}})
        self.assertEqual(json.loads(text["result"]["content"][0]["text"])["top_blocker"]["spid"], 55)

    def test_a_night_with_no_investigation_file_refuses_a_state_file_or_a_submit_file(self):
        for kwargs in ({"state_file": "s.json"}, {"submit_file": "r.json"}):
            with self.subTest(kwargs=kwargs):
                with self.assertRaises(ValueError) as caught:
                    lite_replay.Replay("lab-night-1", **kwargs)
                self.assertIn("has no investigation.json", str(caught.exception))

    def test_a_night_folder_with_investigation_recordings_but_no_investigation_file_is_refused(self):
        with tempfile.TemporaryDirectory() as tmp:
            folder = Path(tmp) / "n"
            shutil.copytree(NIGHT_DIR, folder)
            (folder / "investigation.json").unlink()
            with self.assertRaises(ValueError) as caught:
                lite_replay.Replay("n", tmp)
        self.assertIn("tools/list does not hold", str(caught.exception))

    def test_the_incident_night_lists_the_morning_tools_and_the_three_investigation_tools(self):
        replay = lite_replay.Replay(NIGHT)
        names = [t["name"] for t in replay.tools]
        self.assertEqual(len(names), 34)
        self.assertEqual(names[:31], [t["name"] for t in lite_replay.load_tools()])
        self.assertEqual(names[31:], list(lite_replay.INVESTIGATION_TOOLS))

    def test_an_incident_night_that_disagrees_with_itself_is_refused_at_start_with_the_reason(self):
        def edit_file(name, change):
            def edit(folder):
                path = folder / name
                doc = json.loads(path.read_text(encoding="utf-8"))
                change(doc)
                path.write_text(json.dumps(doc), encoding="utf-8")
            return edit

        def drop(name):
            return lambda folder: (folder / name).unlink()

        cases = [
            ("investigation.json", edit_file("investigation.json", lambda d: d.update(request_id="nope")), "a request_id that is a UUID"),
            ("investigation.json", edit_file("investigation.json", lambda d: d.update(reported_at="2026-02-03 14:33")), "a reported_at"),
            ("claim", edit_file("claim_investigation_request.json", lambda d: d["_"].update(request_id="0" * 8 + "-0000-4000-8000-" + "0" * 12)),
             "must be a `claimed` answer"),
            ("claim", edit_file("claim_investigation_request.json", lambda d: d["_"].pop("claim_id")), "must be a `claimed` answer"),
            ("submit", edit_file("submit_investigation_report.json", lambda d: d["_"].update(status="invalid")), "must be a `reported` answer"),
            ("list", edit_file("list_investigation_requests.json", lambda d: d["_"]["requests"][0].update(state="claimed")),
             "with the state open"),
            ("list", edit_file("list_investigation_requests.json", lambda d: d.pop("_")), "under the key `_`"),
            ("missing", drop("claim_investigation_request.json"), "needs a recording of claim_investigation_request"),
        ]
        for what, edit, words in cases:
            with self.subTest(what=what, words=words):
                with tempfile.TemporaryDirectory() as tmp:
                    folder = Path(tmp) / "n"
                    shutil.copytree(NIGHT_DIR, folder)
                    edit(folder)
                    with self.assertRaises(ValueError) as caught:
                        lite_replay.Replay("n", tmp)
                self.assertIn(words, str(caught.exception))


class TheReads(IncidentCase):
    """The reads of an investigation of this blocking agree with each other and with the request."""

    def test_the_blocked_process_reports_the_stats_and_the_object_locking_agree(self):
        reports = self.lite.call("get_blocked_process_reports", WINDOW)
        stats = self.lite.call("get_blocking_stats", WINDOW)
        objects = self.lite.call("get_object_locking", WINDOW)
        waits = [r["wait_time_ms"] for r in reports["reports"]]
        self.assertEqual((reports["reports_returned"], stats["report_count"], objects["objects"][0]["lock_waits"]), (4, 4, 4))
        self.assertEqual((stats["max_wait_ms"], objects["objects"][0]["wait_time_ms"]), (max(waits), sum(waits)))
        blockers = {r["blocking_spid"] for r in reports["reports"]}
        self.assertEqual((blockers, stats["distinct_blockers"], stats["top_blocker"]["spid"]), ({57}, 1, 57))
        for r in reports["reports"]:
            self.assertEqual((r["database_name"], r["blocking_query_text"]), ("StackOverflow2013", stats["top_blocker"]["query_text"]))
            self.assertTrue(WINDOW["as_of"] > r["event_time"] >= "2026-02-03T13:21:00Z")

    def test_the_collection_log_of_each_collector_of_the_family_agrees_with_the_reads_and_has_a_schedule(self):
        reports = self.lite.call("get_blocked_process_reports", WINDOW)["reports"]
        for collector in ("blocked_process_report", "dmv_blocking_snapshot", "deadlocks"):
            with self.subTest(collector=collector):
                log = self.lite.call("get_collection_log", {"server_name": SERVER, "collector_name": collector, "hours_back": 1,
                                                            "as_of": WINDOW["as_of"]})
                runs = log["runs"]
                self.assertEqual((log["run_count"], len(runs), log["truncated"], log["window_truncated"]), (6, 6, False, False))
                self.assertTrue(all(r["status"] == "SUCCESS" and r["collector"] == collector for r in runs))
                times = [r["collection_time"] for r in runs]
                self.assertEqual(times, sorted(times, reverse=True))
                self.assertEqual(log["newest_returned_collection_time"][:19], times[0][:19])
                self.assertEqual(log["oldest_returned_collection_time"][:19], times[-1][:19])
                self.assertTrue(all("2026-02-03T13:21:00" <= t <= "2026-02-03T14:21:00" for t in times))
                schedule = self.lite.call("get_collector_schedules", {"server_name": SERVER, "collector_name": collector})
                self.assertEqual(schedule["code_default"]["frequency_minutes"], 10)
                gaps = {(int(a[11:13]) * 60 + int(a[14:16])) - (int(b[11:13]) * 60 + int(b[14:16])) for a, b in zip(times, times[1:])}
                self.assertEqual(gaps, {10}, "every run is one schedule interval after the one before")
                if collector == "blocked_process_report":
                    self.assertEqual(sum(r["rows_collected"] for r in runs), len(reports), "the runs took in every report once")
                if collector == "deadlocks":
                    self.assertEqual(sum(r["rows_collected"] for r in runs), 0)

    def test_the_brief_names_the_calls_that_the_night_has_recordings_for(self):
        brief = self.claim()["brief"]
        recorded = set(lite_replay.load_night(NIGHT, tools=lite_replay.load_tools() + lite_replay.load_investigation_tools()))
        self.assertEqual([c["tool"] for c in brief["next_calls"]], ["get_blocked_process_reports", "get_blocking_stats", "get_object_locking"])
        for call in brief["next_calls"]:
            self.assertIn(call["tool"], recorded)
            self.assertEqual(self.lite.raw_call(call["tool"], call["arguments"])["result"]["isError"], False)
        # The claim time of the brief (composed_at, the time the brief is composed at the claim) is the end of the window of the
        # night, as text and as an instant, so that a read that takes it as as_of gets the recorded answer (#126, R3).
        night = json.loads((NIGHT_DIR / "night.json").read_text(encoding="utf-8"))
        self.assertEqual((brief["composed_at"], night["hours_back"]), (night["as_of"], 1))
        self.assertEqual(lite_replay.parse_instant(brief["composed_at"]), self.lite.replay.window["as_of"])
        for call in brief["next_calls"]:
            self.assertEqual(call["arguments"], {**WINDOW, "as_of": brief["composed_at"]})
        alert = brief["alerts"][0]
        self.assertEqual((alert["metric"], brief["request"]["family"], brief["request"]["alert_count"]), ("Blocking Detected", "blocking", 1))

    def test_a_read_for_another_window_is_refused_as_in_the_morning_nights(self):
        result = self.lite.raw_call("get_blocked_process_reports", {**WINDOW, "hours_back": 12})["result"]
        self.assertTrue(result["isError"])
        self.assertIn("the night holds one window, as_of 2026-02-03T14:21:00.000000Z with hours_back 1", result["content"][0]["text"])


class Plants(unittest.TestCase):
    """Each rule of the incident night has a defective copy here. The case that guards the rule must fail on it, and the same
    case passes on the unchanged replay in the classes above."""

    SHARED = lite_replay.InvestigationState()

    class ClaimsEveryTime(lite_replay.Replay):
        def claim(self, arguments, state):
            return json.dumps(self.investigation["claim"])

    class ReportsEveryTime(lite_replay.Replay):
        def submit(self, arguments, state):
            if self.submit_file is not None:
                self.submit_file.write_text(json.dumps(arguments), encoding="utf-8")
            return json.dumps(self.investigation["reported"])

    class ListIgnoresState(lite_replay.Replay):
        def overlay(self, row, state):
            return row

    class SharesStateAcrossReplays(lite_replay.Replay):
        def __init__(self, *args, **kwargs):
            super().__init__(*args, **kwargs)
            self.state = Plants.SHARED

    class TakesAnyClaimId(lite_replay.Replay):
        def submit(self, arguments, state):
            return super().submit(arguments, {**state, "claim": {"agent_id": "x", "claim_id": arguments["claim_id"]}})

    class LeaseLostBeforeReported(lite_replay.Replay):
        def submit(self, arguments, state):
            if state["report"] is not None and arguments.get("claim_id") != state["report"]["claim_id"]:
                return lite_replay.status_text("lease_lost", "This claim_id no longer holds the request.")
            return super().submit(arguments, state)

    @staticmethod
    def caught(case_class, method, replay_class):
        """True when the case fails or errors with `replay_class` in place of the real replay."""
        case = type("Plant", (case_class,), {"replay_class": replay_class})(method)
        result = unittest.TestResult()
        case.run(result)
        return not result.wasSuccessful()

    def test_each_plant_fails_its_case(self):
        plants = [
            ("the claim is not remembered", self.ClaimsEveryTime, TheRequest, "test_the_request_is_claimed_once_and_the_second_claim_is_already_claimed"),
            ("the submit is not remembered", self.ReportsEveryTime, TheReport,
             "test_the_report_is_taken_once_and_the_file_holds_the_first_arguments"),
            ("the list ignores the state", self.ListIgnoresState, TheRequest, "test_the_list_follows_the_claim_and_the_report"),
            ("the state is shared by every replay", self.SharesStateAcrossReplays, TheState,
             "test_two_replays_do_not_share_state_unless_they_are_given_one_state_file"),
            ("any claim_id holds the request", self.TakesAnyClaimId, TheReport,
             "test_a_report_that_is_not_taken_changes_nothing_and_writes_no_file"),
            ("the claim_id is checked before the report", self.LeaseLostBeforeReported, TheReport,
             "test_a_second_report_with_another_claim_id_after_the_report_is_already_reported"),
        ]
        for what, replay_class, case_class, method in plants:
            with self.subTest(plant=what):
                self.SHARED.write({"claim": None, "report": None})
                self.assertTrue(self.caught(case_class, method, replay_class), "the case passed on the plant")
        self.SHARED.write({"claim": None, "report": None})
        for case_class, method in ((TheRequest, plants[0][3]), (TheReport, plants[1][3]), (TheState, plants[3][3])):
            self.assertFalse(self.caught(case_class, method, lite_replay.Replay), f"{method} fails on the real replay")


if __name__ == "__main__":
    unittest.main()
