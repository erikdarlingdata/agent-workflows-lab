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
import uuid
from datetime import datetime, timezone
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

    def test_the_value_guard_runs_for_the_claim_the_list_and_the_submit(self):
        """The guard that asks the binder about every value runs before the three investigation tools, as before every other tool
        (#123). Lite's own `int` for the list limit and the report format refuses a null, and its `int?` for the claim's
        brief_format reads one. The report that the guard refuses is not stored."""
        def refused(name, **arguments):
            result = self.lite.raw_call(name, arguments)["result"]
            self.assertTrue(result["isError"], f"{name} {arguments}")
            return json.loads(result["content"][0]["text"])
        end = " The call was refused before it ran, because the tool cannot read this value."
        claim = {"request_id": REQUEST_ID, "agent_id": AGENT}
        got = refused("claim_investigation_request", **{**claim, "agent_id": 5})
        self.assertEqual((got["status"], got["hints"]), ("invalid", {"parameter": "agent_id"}))
        self.assertEqual(got["message"], "Argument 'agent_id' for tool 'claim_investigation_request' takes text, and the call sent 5."
                                         " Accepted parameters: agent_id, brief_format, request_id." + end)
        self.assertIn("takes a whole number with no decimal point, such as 1, and the call sent 0.5.",
                      refused("claim_investigation_request", **{**claim, "brief_format": 0.5})["message"])
        self.assertIn("takes a whole number, and cannot be null, and the call sent null.",
                      refused("list_investigation_requests", limit=None)["message"])
        self.assertIn("takes a whole number with no decimal point, such as 1, and the call sent 1.0.",
                      refused("list_investigation_requests", limit=1.0)["message"])
        got = refused("submit_investigation_report", **{**report(), "report_format": 1.5})
        self.assertEqual((got["status"], got["hints"]), ("invalid", {"parameter": "report_format"}))
        self.assertIn("Argument 'report_format' for tool 'submit_investigation_report' takes a whole number", got["message"])
        self.assertIn("takes a whole number, and cannot be null, and the call sent null.",
                      refused("submit_investigation_report", **{**report(), "report_format": None})["message"])
        self.assertFalse(self.submit_file.exists(), "a report that the guard refuses is not stored")
        self.assertEqual(self.claim(brief_format=None)["status"], "claimed", "a null for an int? is read as no format")
        self.assertEqual(self.submit(report_format="1")["status"], "reported", "text of digits is the number for an int")

    def refused_report(self, lite, field, sentence, **changes):
        """The `invalid` answer of a submit with `changes`: it names `field` first and holds `field: sentence`."""
        got = self.submit(lite, **changes)
        self.assertEqual((got["status"], got["hints"]), ("invalid", {"parameter": field}), got)
        self.assertIn(f"{field}: {sentence}", got["message"])
        return got

    def test_follow_up_at_takes_the_offsets_and_ticks_that_dotnet_takes(self):
        """DateTimeOffset.TryParse refuses an offset past 14 hours or with more than 59 minutes, keeps seven digits of a fraction
        and reads an offset with no colon or with an hour alone (PR 313 review, L1)."""
        now = datetime(2026, 12, 10, 12, 0, 0, tzinfo=timezone.utc)
        not_a_time = "not a time; give an ISO 8601 time such as 2026-11-01T09:00:00Z."
        for offset in ("+14:30", "-14:01", "-23:59", "+01:60", "+24:00", "+15:00"):
            with self.subTest(refused=offset):
                self.assertEqual(lite_replay.follow_up_problem("2026-12-11T09:00:00" + offset, now), not_a_time)
        for text in ("2026-12-11T09:00:00+14:00", "2026-12-11T09:00:00-14:00", "2026-12-11T09:00:00+0100", "2026-12-11T09:00:00+01",
                     "2026-12-11T09:00:00+5:00", "2026-12-11T09:00:00z", "2026-12-11T09:00:00 Z", "2026-12-11t09:00:00Z",
                     "2026-12-11T09:00:00,5Z", "2026-12-11 09:00:00 +01:00", "2026-12-11" + chr(0xA0) + "09:00:00Z",
                     "2026-12-11T09:00:00Z" + chr(0), "2026-12-11T09:00:00+01:00" + chr(0) * 2):  # null characters at the end are ignored
            with self.subTest(accepted=ascii(text)):
                self.assertIsNone(lite_replay.follow_up_problem(text, now))
        too_far = "is more than 30 days ahead."
        for text, expected in (("2027-01-09T12:00:00Z", None), ("2027-01-09T12:00:00.0000000Z", None),
                               ("2027-01-09T12:00:00.0000001Z", too_far), ("2027-01-09T12:00:00.00000009Z", too_far),
                               ("2027-01-09T12:00:00.00000001Z", None), ("2026-12-10T12:00:00.0000001Z", None),
                               # the eighth digit rounds up from 5, not from 2 (PR 322 review, L4)
                               ("2027-01-09T12:00:00.00000004Z", None), ("2027-01-09T12:00:00.00000005Z", too_far)):
            with self.subTest(ticks=text):
                self.assertEqual(lite_replay.follow_up_problem(text, now), expected)

    def test_a_month_with_no_day_takes_no_zone_and_a_minus_after_it_is_the_day(self):
        """.NET reads no Z and no offset after a month alone, and reads a minus and digits there as the day. The clock is
        2026-12-10 at 12:00 UTC, as in the probe of the PR 322 review (M1)."""
        now = datetime(2026, 12, 10, 12, 0, 0, tzinfo=timezone.utc)
        not_a_time = "not a time; give an ISO 8601 time such as 2026-11-01T09:00:00Z."
        too_far = "is more than 30 days ahead."
        for text, expected in (("2027-01Z", not_a_time), ("2027-01 Z", not_a_time), ("2027-01 -09:30", not_a_time),
                               ("2027-01 -14", too_far), ("2027-01 -11", too_far), ("2027-01-14", too_far),
                               ("2026-12 -11", None), ("2026-12 -13", None), ("2026-12-11", None), ("2027-01", None),
                               ("2026-12", "must be after now.")):
            with self.subTest(text=text):
                self.assertEqual(lite_replay.follow_up_problem(text, now), expected)

    def test_a_link_host_that_uri_trycreate_refuses_is_refused(self):
        """An ASCII host is labels of letters, digits, hyphens and underscores with a dot between them, a bracketed host closes
        around an IPv6 address, and the authority holds one port (PR 313 review, L2)."""
        for url in ("https://a..b/", "https://.a/", "https://a<b/", "https://a|b/", "https://a%b/", "https://a+b/", "https://a'b/",
                    "https://a~b/", "https://[::1/", "https://[]/", "https://[g::1]/", "https://host:80:90/", "https://[::1]:80:90/"):
            with self.subTest(refused=url):
                self.assertEqual(lite_replay.url_problem(url), "not an absolute https URL with a host.")
        # The same rule holds for a host with a character past ASCII, which counts as a letter, and the full stops U+3002, U+FF0E
        # and U+FF61 are dots (PR 322 review, L1).
        u = chr(0xFC)
        for url in ("https://" + u + "..de/", "https://." + u + "/", "https://" + u + "|x/", "https://" + u + "%41/",
                    "https://a<" + u + "/", "https://" + u + "'/", "https://" + u + "~/", "https://" + chr(0xFF0E) + ".com/",
                    "https://" + chr(0x3002) + "a/", "https://a" + chr(0xFF61) + chr(0x3002) + "b/"):
            with self.subTest(refused=ascii(url)):
                self.assertEqual(lite_replay.url_problem(url), "not an absolute https URL with a host.")
        for url in ("https://a" + chr(0x3002) + "b/", "https://" + u + chr(0xFF0E) + "de/"):
            with self.subTest(accepted=ascii(url)):
                self.assertIsNone(lite_replay.url_problem(url))
        for url in ("https://a.b/", "https://a.b./", "https://a_b-c.example.org:8443/x", "https://[::1]/", "https://[::1]:8080/",
                    "https://[::1]x/", "https://b" + chr(0xFC) + "cher.de/", "https://1.2.3.4/"):
            with self.subTest(accepted=url):
                self.assertIsNone(lite_replay.url_problem(url))

    def test_a_long_host_with_a_long_label_and_a_host_with_u_fffe_are_refused_as_lite_refuses_them(self):
        """Lite refuses a host of more than 256 UTF-16 units when one of its labels is over 63 (a trailing dot counts and a port
        does not), and a host with U+FFFE in it, alone, inside a label or as a label (PR 330 review, L2 and L3)."""
        refused = "not an absolute https URL with a host."
        label = lambda n: "a" * n  # noqa: E731
        long_label = "https://" + label(255) + ".com/"
        four_labels = "https://" + ".".join((label(64), label(63), label(63), label(64))) + "/"
        for what, url in (("a label of 255 and .com", long_label), ("four labels of 257", four_labels),
                          ("a trailing dot makes 257", "https://" + ".".join((label(64), label(63), label(63), label(63))) + "./"),
                          ("astral letters of 258 units", "https://" + chr(0x1F600) * 129 + "/")):
            with self.subTest(refused=what):
                self.assertEqual(lite_replay.url_problem(url), refused)
        host_256 = ".".join((label(64), label(63), label(63), label(63)))
        self.assertEqual(len(host_256), 256)
        for what, url in (("256 with a label of 64", "https://" + host_256 + "/"), ("256 and a port", "https://" + host_256 + ":8080/"),
                          ("labels of 63 in 895", "https://" + ".".join([label(63)] * 14) + "/"),
                          ("astral letters of 256 units", "https://" + chr(0x1F600) * 128 + "/")):
            with self.subTest(accepted=what):
                self.assertIsNone(lite_replay.url_problem(url))
        for url in ("https://a" + chr(0xFFFE) + "b/", "https://" + chr(0xFFFE) + "/", "https://a." + chr(0xFFFE) + "/"):
            with self.subTest(refused=ascii(url)):
                self.assertEqual(lite_replay.url_problem(url), refused)
        for url in ("https://a" + chr(0xFFFF) + "b/", "https://a" + chr(0xFFFD) + "b/", "https://a" + chr(0xE000) + "b/"):
            with self.subTest(accepted=ascii(url)):
                self.assertIsNone(lite_replay.url_problem(url))

    def test_a_report_with_links_answers_links_recorded_as_lite_does(self):
        """Lite's ReportedAnswer adds links_recorded, the count of distinct urls, only when a link was kept (PR 313 review, L4)."""
        link = lambda url: {"kind": "jira", "url": url, "key": "OPS-1"}  # noqa: E731
        for what, links, expected in (("none", "[]", None), ("no value", None, None),
                                      ("one", json.dumps([link("https://example.org/a")]), 1),
                                      ("two of one url", json.dumps([link("https://example.org/a")] * 2), 1),
                                      ("two urls", json.dumps([link("https://example.org/a"), link("https://example.org/b")]), 2),
                                      ("two urls that differ only in case", json.dumps([link("https://example.org/a"), link("https://example.org/A")]), 2)):
            with self.subTest(links=what):
                fresh = self.start()
                self.claim(fresh)
                answer = self.submit(fresh) if links is None else self.submit(fresh, links=links)
                self.assertEqual(answer["status"], "reported")
                self.assertEqual(answer.get("links_recorded"), expected)

    def test_a_request_id_is_trimmed_and_read_as_guid_tryparse_does(self):
        """Guid.TryParse trims every character that char.IsWhiteSpace names, and reads the X form (PR 313 review, L5)."""
        wanted = uuid.UUID("0f8fad5b-d9cb-469f-a165-70867728950e")
        x_form = "{0x0f8fad5b,0xd9cb,0x469f,{0xa1,0x65,0x70,0x86,0x77,0x28,0x95,0x0e}}"
        for text in (chr(0xA0) + str(wanted) + chr(0x2028), chr(0x3000) + str(wanted), "{" + str(wanted) + "}" + chr(0x85),
                     x_form, " " + x_form + chr(0xA0), x_form.replace(",", ", "), x_form.upper().replace("0X", "0x"),
                     # a plus before the digits, an upper case 0X, and white space of any kind inside a field, which Guid.TryParse
                     # drops from the X form before it reads it (PR 322 review, L2 and L4)
                     x_form.replace("0x0f8fad5b", "0x+0f8fad5b"), x_form.replace("0x", "0X"), x_form.replace(",", chr(0xA0) + ","),
                     x_form.replace(",", "," + chr(0xA0)), x_form.replace("0x0f8f", "0x0f8f "), x_form.replace("0x0f8f", "0 x0f8f"),
                     x_form.replace("0xd9cb", "0xd9\tcb"), x_form.replace("0xd9cb", "0xd9" + chr(0x3000) + "cb")):
            with self.subTest(accepted=ascii(text)):
                self.assertEqual(lite_replay.guid_of(text), wanted)
        for text in ("{0x0f8fad5b,0xd9cb,0x469f,{0xa165,0x65,0x70,0x86,0x77,0x28,0x95,0x0e}}", x_form[:-1], "{0x1,0x2,0x3,0x4}",
                     "0x" + "0" * 32, chr(0x200B) + str(wanted)):
            with self.subTest(refused=ascii(text)):
                self.assertIsNone(lite_replay.guid_of(text))
        self.assertEqual(lite_replay.family_of_id(chr(0xA0) + str(wanted)), (wanted, None))

    def test_a_nan_literal_and_a_nesting_past_64_levels_get_the_words_of_a_json_error(self):
        """System.Text.Json refuses NaN, Infinity and a nesting past 64 levels with its line and byte, which Python's parser
        reads, so the replay gave other words (PR 313 review, L6)."""
        for what, text, expected in (("NaN", "[NaN]", "not valid JSON (line 1, byte 2)."),
                                     ("minus Infinity", "[-Infinity]", "not valid JSON (line 1, byte 3)."),
                                     ("NaN on line 3", "[1,\n2,\n NaN]", "not valid JSON (line 3, byte 2)."),
                                     ("level 65", "[" * 65 + "]" * 65, "not valid JSON (line 1, byte 65)."),
                                     ("level 65 in an object", '{"a":' + "[" * 64 + "]" * 64 + "}", "not valid JSON (line 1, byte 69)."),
                                     ("level 65 before a NaN", "[" * 65 + "NaN" + "]" * 65, "not valid JSON (line 1, byte 65)."),
                                     ("NaN before level 65", "[NaN," + "[" * 70 + "]" * 70 + "]", "not valid JSON (line 1, byte 2)."),
                                     # the stop is at the first error in the text, counted in bytes (PR 322 review, L4)
                                     ("an error before a NaN", "[1 2, NaN]", "not valid JSON (line 1, byte 4)."),
                                     ("bytes, not characters, before a NaN", "[\"" + chr(0xFC) + "\", NaN]", "not valid JSON (line 1, byte 8).")):
            for field, call in (("links", lite_replay.links_problem), ("queries_run", lambda t: lite_replay.queries_run_items(t)[1])):
                with self.subTest(what=what, field=field):
                    self.assertEqual(call(text), expected)
        self.assertEqual(lite_replay.links_problem("[" * 64 + "]" * 64), "item 0 is not an object.")
        # a NaN, a run of brackets or an escaped quote inside a string is no token, so the text is a valid array of one string
        for text in ('["NaN"]', '["[[[[[["]', '["\\"NaN"]'):
            with self.subTest(string=text):
                self.assertEqual(lite_replay.links_problem(text), "item 0 is not an object.")
                self.assertIsNone(lite_replay.queries_run_items(text)[1])

    def test_links_are_https_only_with_a_cap_of_ten_as_lite_reads_them(self):
        """Lite's InvestigationReportLinks.Validate: a JSON array of at most 10 {kind, url, key}, each url an absolute https URL with
        no user info (#123). The replay takes the same links and refuses the same ones, in Lite's words."""
        rule = ("A link url must be an absolute https URL with no user name or password; http, file and UNC "
                "(\\\\server\\share or //server/share) links are refused.")
        link = lambda **changes: {"kind": "jira", "url": "https://tickets.example.org/OPS-1", "key": "OPS-1", **changes}  # noqa: E731
        lite = self.lite
        self.claim(lite)
        for what, links, field_sentence in (
                ("an object", json.dumps(link()), "must be a JSON array of {kind, url, key}."),
                ("a number in the array", "[1]", "item 0 is not an object."),
                ("eleven links", json.dumps([link(url=f"https://example.org/{i}") for i in range(11)]), "11 links, over 10."),
                ("a kind that is no kind", json.dumps([link(kind="ticket")]),
                 "item 0 kind 'ticket' is not jira, pull_request, bug_report, commit or release."),
                ("no kind", json.dumps([{"url": "https://example.org/a"}]),
                 "item 0 kind '' is not jira, pull_request, bug_report, commit or release."),
                ("http", json.dumps([link(url="http://example.org/a")]), f"item 0 url: http is refused; use https. {rule}"),
                ("a file url", json.dumps([link(url="file:///etc/hosts")]), f"item 0 url: a file URL is refused. {rule}"),
                ("a UNC path", json.dumps([link(url="//host/share")]),
                 f"item 0 url: a UNC path (\\\\server\\share or //server/share) is refused. {rule}"),
                ("a backslash", json.dumps([link(url="https:\\\\host\\share")]),
                 f"item 0 url: a UNC path (\\\\server\\share or //server/share) is refused. {rule}"),
                ("user info", json.dumps([link(url="https://name:word@example.org/a")]),
                 f"item 0 url: user info (a name or password before @) is refused. {rule}"),
                ("another scheme", json.dumps([link(url="ftp://example.org/a")]), f"item 0 url: not an https URL. {rule}"),
                ("a blank in the url", json.dumps([link(url="https://example.org/a b")]),
                 f"item 0 url: contains whitespace or a control character. {rule}"),
                ("no host", json.dumps([link(url="https:///a")]), f"item 0 url: not an absolute https URL with a host. {rule}"),
                ("a bad port", json.dumps([link(url="https://example.org:99999/a")]),
                 f"item 0 url: not an absolute https URL with a host. {rule}"),
                ("no url", json.dumps([{"kind": "jira"}]), f"item 0 url: missing. {rule}"),
                ("a url that is a number", json.dumps([link(url=5)]), f"item 0 url: missing. {rule}"),
                ("a url of 1001 characters", json.dumps([link(url="https://example.org/" + "a" * 981)]),
                 f"item 0 url: 1001 characters, over 1000. {rule}"),
                ("a key of 201 characters", json.dumps([link(key="k" * 201)]), "item 0 key: 201 characters, over 200."),
                ("two links, each wrong, second named i=1", json.dumps([link(), link(kind="x", url="http://a.org/")]),
                 f"item 1 kind 'x' is not jira, pull_request, bug_report, commit or release. item 1 url: http is refused; use https. {rule}")):
            with self.subTest(links=what):
                self.refused_report(lite, "links", field_sentence, links=links)
        json_error = self.submit(lite, links="[1,")
        self.assertEqual((json_error["status"], json_error["hints"]), ("invalid", {"parameter": "links"}))
        self.assertRegex(json_error["message"], r"links: not valid JSON \(line 1, byte \d+\)\.")
        self.assertFalse(self.submit_file.exists(), "a report with a link that is refused is not stored")
        for what, links in (("ten links", json.dumps([link(url=f"https://example.org/{i}") for i in range(10)])),
                            ("none", "[]"), ("null", " null "), ("blank", "   "),
                            ("a scheme in capitals and a port", json.dumps([link(url="HTTPS://Example.org:8443/a?b=c#d")])),
                            ("a key of 200 characters and blanks around it", json.dumps([link(key=" " + "k" * 200 + "\u00a0")])),
                            ("no key", json.dumps([{"kind": "pull_request", "url": "https://example.org/pull/1"}])),
                            ("a key that is a number", json.dumps([link(key=5)]))):
            with self.subTest(accepted=what):
                fresh = self.start()
                self.claim(fresh)
                self.assertEqual(self.submit(fresh, links=links)["status"], "reported")

    def test_family_of_is_a_request_id_of_the_store_and_is_looked_up_after_the_caps(self):
        """Lite's ValidateFamilyOf and RequestExistsAsync (#123): a UUID, not a short form, and one that names a request of the
        store. The lookup is asked after the size caps and its problem is listed last."""
        lite = self.lite
        self.claim(lite)
        self.refused_report(lite, "family_of", "not a request id. Give the full request_id, a UUID, not a short form such as its "
                                               "first 8 characters.", family_of=REQUEST_ID[:8])
        elsewhere = "11111111-2222-3333-4444-555555555555"
        for text in (elsewhere, elsewhere.upper(), " {" + elsewhere + "} "):
            with self.subTest(family_of=text):
                self.refused_report(lite, "family_of", f"no investigation request has id {elsewhere}; give the request_id of an "
                                                       "earlier request on this store.", family_of=text)
        got = self.submit(lite, verdict="maybe", family_of=elsewhere, queries_run="[1]")
        self.assertEqual(got["hints"], {"parameter": "verdict"})
        self.assertLess(got["message"].index("verdict:"), got["message"].index("queries_run:"))
        self.assertLess(got["message"].index("queries_run:"), got["message"].index("family_of:"))
        got = self.submit(lite, family_of=elsewhere, queries_run=json.dumps(["select 1"] * 21))
        self.assertEqual((got["status"], got["hints"]), ("refused", {"parameter": "queries_run", "cap": 20}), "the caps come first")
        self.assertFalse(self.submit_file.exists())
        for text in (REQUEST_ID, REQUEST_ID.upper(), "{" + REQUEST_ID + "}", "", "  "):
            with self.subTest(accepted=text):
                fresh = self.start()
                self.claim(fresh)
                self.assertEqual(self.submit(fresh, family_of=text)["status"], "reported")

    def test_queries_run_is_an_array_of_statements_over_which_the_caps_refuse_and_never_cut(self):
        """Lite's InvestigationReportFields.Validate and CapProblems (#123): a JSON array of strings, at most 20 of at most 2000
        characters (UTF-16 units). Over a cap the report is `refused` with the other caps, before `invalid`."""
        lite = self.lite
        self.claim(lite)
        for what, queries, sentence in (("an object", '{"a":1}', "must be a JSON array of statement strings."),
                                        ("text", '"select 1"', "must be a JSON array of statement strings."),
                                        ("a number in it", '["select 1", 2]', "item 1 is not a string."),
                                        ("a null in it", '[null]', "item 0 is not a string.")):
            with self.subTest(queries_run=what):
                self.refused_report(lite, "queries_run", sentence, queries_run=queries)
        self.assertRegex(self.submit(lite, queries_run="[")["message"], r"queries_run: not valid JSON \(line 1, byte \d+\)\.")
        for what, queries, cap, sentence in (
                ("21 statements", json.dumps(["select 1"] * 21), 20, "queries_run: 21 items, over 20."),
                ("a statement of 2001 characters", json.dumps(["x" * 2001]), 2000, "queries_run: item 0 is 2001 characters, over 2000."),
                ("a statement of 1001 astral characters", json.dumps(["\U0001F600" * 1001]), 2000,
                 "queries_run: item 0 is 2002 characters, over 2000."),
                ("the second statement", json.dumps(["x", "y" * 2001]), 2000, "queries_run: item 1 is 2001 characters, over 2000.")):
            with self.subTest(queries_run=what):
                got = self.submit(lite, queries_run=queries)
                self.assertEqual((got["status"], got["hints"]), ("refused", {"parameter": "queries_run", "cap": cap}))
                self.assertIn("The report was not stored: it is over a size cap. ", got["message"])
                self.assertIn(sentence, got["message"])
        with self.subTest(queries_run="a cap before invalid, listed after the other caps"):
            got = self.submit(lite, verdict="maybe", root_cause="r" * 8001, queries_run=json.dumps(["select 1"] * 21))
            self.assertEqual((got["status"], got["hints"]), ("refused", {"parameter": "root_cause", "cap": 8000}))
            self.assertLess(got["message"].index("root_cause: 8001"), got["message"].index("queries_run: 21 items"))
        self.assertFalse(self.submit_file.exists())
        for what, queries in (("20 statements of 2000 characters", json.dumps(["x" * 2000] * 20)),
                              ("1000 astral characters", json.dumps(["\U0001F600" * 1000])), ("none", "[]"), ("null", "null"),
                              ("blank", " ")):
            with self.subTest(accepted=what):
                fresh = self.start()
                self.claim(fresh)
                self.assertEqual(self.submit(fresh, queries_run=queries)["status"], "reported")

    def test_follow_up_at_is_a_time_after_now_and_within_30_days_by_the_clock_of_the_call(self):
        """Lite's ValidateFollowUp judges the time against the clock (#123). A time with no offset is UTC, an offset is applied,
        the time must be after now and at most 30 days ahead, and a text that is no time is refused. The clock is the replay's
        own here, so no case reads the real one."""
        now = datetime(2026, 12, 1, 12, 0, 0, tzinfo=timezone.utc)
        lite = self.start(clock=lambda: now, submit_file=self.submit_file)
        self.claim(lite)
        not_a_time = "not a time; give an ISO 8601 time such as 2026-11-01T09:00:00Z."
        for what, text, sentence in (
                ("a word", "tomorrow", not_a_time), ("month 13", "2026-13-01T00:00:00Z", not_a_time),
                ("in the past", "2026-11-30T00:00:00Z", "must be after now."),
                ("now itself", "2026-12-01T12:00:00Z", "must be after now."),
                ("now, by an offset", "2026-12-01T13:00:00+01:00", "must be after now."),
                ("now, with no offset, is UTC", "2026-12-01T12:00:00", "must be after now."),
                ("a second over 30 days", "2026-12-31T12:00:01Z", "is more than 30 days ahead."),
                ("31 days", "2027-01-01T12:00:00Z", "is more than 30 days ahead."),
                ("a second over 30 days, by an offset", "2026-12-31T07:00:01-05:00", "is more than 30 days ahead.")):
            with self.subTest(follow_up_at=what):
                self.refused_report(lite, "follow_up_at", sentence, follow_up_at=text)
        self.assertFalse(self.submit_file.exists())
        for what, text in (("a second after now", "2026-12-01T12:00:01Z"), ("exactly 30 days ahead", "2026-12-31T12:00:00Z"),
                           ("no offset, UTC", "2026-12-01T12:00:01"), ("an offset", "2026-12-01T13:00:01+01:00"),
                           ("a date and a time with a space and a fraction", "2026-12-02 00:00:00.5"),
                           ("blanks around it", "  2026-12-02T00:00:00Z  "), ("a date alone", "2026-12-02"), ("blank", " "), ("empty", "")):
            with self.subTest(accepted=what):
                fresh = self.start(clock=lambda: now)
                self.claim(fresh)
                self.assertEqual(self.submit(fresh, follow_up_at=text)["status"], "reported")

    def test_without_a_clock_of_its_own_follow_up_at_is_judged_by_the_real_one(self):
        """Lite judges follow_up_at against the time of the call, so a night that was recorded long ago does not move it (#123).
        A week after the night is already over on every day this runs on (the night is in February 2026), and a year far ahead
        is past 30 days."""
        lite = self.lite
        self.claim(lite)
        self.refused_report(lite, "follow_up_at", "must be after now.", follow_up_at="2026-02-10T00:00:00Z")
        self.refused_report(lite, "follow_up_at", "is more than 30 days ahead.", follow_up_at="2999-01-01T00:00:00Z")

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
        objects = self.lite.call("get_object_locking", {"server_name": WINDOW["server_name"]})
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
            # get_object_locking reads the latest snapshot and takes no window: Lite refuses one (#323).
            expected = {"server_name": SERVER} if call["tool"] == "get_object_locking" else {**WINDOW, "as_of": brief["composed_at"]}
            self.assertEqual(call["arguments"], expected)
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

    class NoValueGuardOnTheInvestigationTools(lite_replay.Replay):
        def value_refusal(self, name, arguments):
            return None

    class BriefFormatRefusesANull(lite_replay.Replay):
        def value_refusal(self, name, arguments):
            if name == "claim_investigation_request" and arguments.get("brief_format", 0) is None:
                return lite_replay.status_text("invalid", "Argument 'brief_format' cannot be null.")
            return super().value_refusal(name, arguments)

    class ListLimitReadsANull(lite_replay.Replay):
        def value_refusal(self, name, arguments):
            return super().value_refusal(name, {k: v for k, v in arguments.items() if not (k == "limit" and v is None)})

    class InvestigationToolsGetTheArgumentsUnbound(lite_replay.Replay):
        def bound(self, name, arguments):
            return arguments

    class FollowUpClockIsTheNight(lite_replay.Replay):
        def __init__(self, *args, **kwargs):
            super().__init__(*args, **kwargs)
            self.clock = lambda: self.window["as_of"]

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
            ("no value guard on the investigation tools", self.NoValueGuardOnTheInvestigationTools, LiteRules,
             "test_the_value_guard_runs_for_the_claim_the_list_and_the_submit"),
            ("a null brief_format is refused", self.BriefFormatRefusesANull, LiteRules,
             "test_the_value_guard_runs_for_the_claim_the_list_and_the_submit"),
            ("a null list limit is read", self.ListLimitReadsANull, LiteRules,
             "test_the_value_guard_runs_for_the_claim_the_list_and_the_submit"),
            ("the investigation tools get the arguments unbound", self.InvestigationToolsGetTheArgumentsUnbound, LiteRules,
             "test_the_value_guard_runs_for_the_claim_the_list_and_the_submit"),
            ("follow_up_at is judged by the clock of the night", self.FollowUpClockIsTheNight, LiteRules,
             "test_without_a_clock_of_its_own_follow_up_at_is_judged_by_the_real_one"),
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
