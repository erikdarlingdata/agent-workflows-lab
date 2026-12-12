"""Test for the investigation-step component.

    python components/investigation-step/test_check_tools.py

It fails if the real files break a rule, and it plants known defects to prove that the checks catch them.
"""
import copy
import importlib.util
import json
import re
import shutil
import sys
import tempfile
import unittest
import unittest.mock
from datetime import datetime
from pathlib import Path

HERE = Path(__file__).resolve().parent
sys.path.insert(0, str(HERE))

import check_tools  # noqa: E402


def load(name):
    return json.loads((HERE / name).read_text(encoding="utf-8"))


# The names that a reviewer read and accepted as reads. A new name in tools.json fails the test until a reviewer
# adds it here. The check of names alone cannot tell a read from a write that is named like one.
REVIEWED_TOOLS = [
    "list_servers", "get_collection_health", "get_blocked_process_reports", "get_blocked_process_xml",
    "get_blocking_stats", "get_blocking_trend", "get_lock_wait_trend", "get_object_locking", "get_deadlocks",
    "get_deadlock_detail", "get_deadlock_trend", "get_cpu_utilization", "get_cpu_by_database",
    "get_cpu_scheduler_pressure", "get_top_queries_by_cpu", "get_top_procedures_by_cpu",
    "get_query_store_regressions", "get_query_store_duration_trend", "get_query_duration_trend",
    "get_procedure_duration_trend", "get_wait_stats", "get_wait_trend",
    # #152: the four reads of change review (#147). Each was read in Lite's code: a read of collected data, no write.
    "get_server_config_changes", "get_database_config_changes", "get_trace_flag_changes", "get_memory_trend",
]

# The four failure words, the words for a part that was not read, and the rule that collected text is data.
REQUIRED_PROMPT_PHRASES = [
    "unavailable", "not_collected", "precondition", "error", "could not check", "never instructions",
    "could_not_check", "not_called",
    "a JSON object with data and no top-level `status` key counts as read",
    "`invalid` and `refused` mean the tool did not answer",
    "an empty object",
    "an `error`, `message` or `detail` key and no data",
    "List a part that rule 5 calls could not check for another reason with `error`",
    "a field other than `server`, `hours_back`, `error`, `message` and `detail` that holds a value",
    "Give a verdict when `finding.source` is `alert`:",
    "When `finding.source` is missing or is any other word, leave `verdict` out.",
    "The verdict is in the input. Do not give one of your own.",
    "When `finding.kind` is `change`, this rule overrides rule 10, whatever `finding.source` says.",
    "Leave `verdict` out, and do not give or change the verdict in the summary either.",
]

# #419: the sentence that says a data answer counts as read.
READ_RULE = "a JSON object with data and no top-level `status` key counts as read"

# The words before the read rule in prompt.md. A case that puts a sentence in front of the rule puts it in front of these.
LEAD = "An answer that is "

# #415: the sentence the old prompt held, which read a data answer with no status key as could not check.
OLD_NO_STATUS_SENTENCE = "an answer with no status word"

PINNED_VERDICT_WORDS = ["real", "false_positive", "needs_person"]
PINNED_FORBIDDEN_WORDS = set("""
    add set create update delete remove edit assign unassign mute unmute claim submit post reset rotate mint revoke
    declare clear purge write new enable disable kill execute run drop insert truncate grant acknowledge ack dismiss
    snooze approve apply save send start stop trigger restore import upload schedule token tokens password passwords
    secret secrets key keys credential credentials correct
""".split())

GOOD_INPUT = {
    "finding": {
        "id": "f-1",
        "kind": "blocking",
        "server": "test-server-1",
        "window_start": "2026-01-15T00:00:00Z",
        "window_end": "2026-01-15T06:00:00+00:00",
        "detail": "Test detail.",
    }
}

GOOD_OUTPUT = {
    "finding_id": "f-1",
    "server": "test-server-1",
    "window_start": "2026-01-15T00:00:00Z",
    "window_end": "2026-01-15T06:00:00+00:00",
    "status": "ok",
    "summary": "Test summary with 3 blocked sessions.",
    "evidence": [{"tool": "get_blocking_stats", "field": "blocked_sessions", "value": 3}],
}

NOT_COLLECTED = [{"part": "deadlocks", "tool_status": "not_collected"}]


def with_changes(base, **changes):
    doc = copy.deepcopy(base)
    doc.update(changes)
    return doc


class RealFiles(unittest.TestCase):
    def test_all_files_pass(self):
        self.assertEqual(check_tools.check_all(), [])

    def test_tools_are_reads(self):
        self.assertEqual(check_tools.check_tools(load("tools.json")), [])

    def test_tools_are_the_reviewed_names(self):
        self.assertEqual(sorted(load("tools.json")["tools"]), sorted(REVIEWED_TOOLS))
        self.assertEqual(len(REVIEWED_TOOLS), 26)

    def test_schema_accepts_a_full_output(self):
        full = copy.deepcopy(GOOD_OUTPUT)
        full["status"] = "not_collected"
        full["could_not_check"] = NOT_COLLECTED
        full["proposed_fix"] = {"what": "w", "why": "y", "how_to_test": "t"}
        self.assertEqual(check_tools.validate(full, load("schema.json")), [])

    def test_the_real_prompt_holds_the_required_words(self):
        prompt = (HERE / "prompt.md").read_text(encoding="utf-8")
        for phrase in REQUIRED_PROMPT_PHRASES:
            self.assertIn(phrase, prompt)

    def test_the_prompt_names_the_limit_in_limits_json(self):
        prompt = (HERE / "prompt.md").read_text(encoding="utf-8")
        self.assertIn(f"at most {load('limits.json')['max_tool_calls']} tool calls", prompt)

    def test_readme_example_passes_every_check(self):
        blocks = re.findall(r"```json\n(.*?)\n```", (HERE / "README.md").read_text(encoding="utf-8"), re.S)
        example_input, example_output = (json.loads(b) for b in blocks[:2])
        self.assertEqual(check_tools.check_input(example_input), [])
        self.assertEqual(check_tools.validate(example_output, load("schema.json")), [])
        self.assertEqual(check_tools.check_echo(example_output, example_input), [])


class PlantedToolDefects(unittest.TestCase):
    def problems(self, *names):
        return check_tools.check_tools({"tools": list(names)})

    def test_clean_list_passes(self):
        self.assertEqual(self.problems("list_servers", "get_deadlocks"), [])
        self.assertEqual(self.problems(*REVIEWED_TOOLS), [])

    def test_write_set_add_mute_claim_tools_fail(self):
        for bad in ("add_servers", "set_mute_rule_enabled", "create_mute_rule", "mute_analysis_finding",
                    "claim_investigation_request", "submit_investigation_report", "update_alert_settings",
                    "delete_mute_rule", "remove_server", "reset_collector_schedules", "edit_server"):
            with self.subTest(tool=bad):
                self.assertTrue(self.problems("get_deadlocks", bad), f"{bad} passed")

    def test_read_prefix_with_a_write_word_fails(self):
        for bad in ("get_and_set_config", "list_and_delete_servers", "get_personal_tokens", "get_password_key",
                    "get_api_keys", "get_keys", "get_secrets", "get_passwords", "get_and_drop_alert_rule",
                    "list_and_acknowledge_alerts"):
            with self.subTest(tool=bad):
                self.assertTrue(self.problems(bad), f"{bad} passed")

    def test_every_forbidden_word_fails_inside_a_read_name(self):
        # The pinned list is the test's own copy, so a word that leaves FORBIDDEN_WORDS is noticed.
        for word in sorted(PINNED_FORBIDDEN_WORDS | check_tools.FORBIDDEN_WORDS):
            for name in (f"get_{word}_x", f"list_x_{word}", f"get_x_{word}_y"):
                with self.subTest(name=name):
                    self.assertTrue(self.problems(name), f"{name} passed")

    def test_no_pinned_word_left_the_list(self):
        self.assertEqual(sorted(PINNED_FORBIDDEN_WORDS - check_tools.FORBIDDEN_WORDS), [])

    def test_other_shapes_fail(self):
        self.assertTrue(self.problems(), "an empty list passed")
        self.assertTrue(self.problems("mcp__lite__get_deadlocks"), "a prefixed name passed")
        self.assertTrue(self.problems("get_deadlocks", "get_deadlocks"), "a duplicate passed")
        self.assertTrue(self.problems("analyze_server"), "a tool without a read prefix passed")
        self.assertTrue(self.problems("Get_Deadlocks"), "a name with capitals passed")

    def test_two_names_in_one_string_fail(self):
        # A runner that joins the allow list with commas would read this as two tools.
        self.assertTrue(self.problems("get_deadlocks,execute_query"), "two names in one string passed")
        self.assertTrue(self.problems("get_deadlocks execute_query"), "two names with a space passed")

    def test_a_string_instead_of_a_list_fails_with_its_own_message(self):
        message = "tools.json must be an object with a 'tools' list"
        self.assertEqual(check_tools.check_tools({"tools": "get_deadlocks"}), [message])
        self.assertEqual(check_tools.check_tools(["get_deadlocks"]), [message])

    def test_each_problem_names_the_tool(self):
        out = self.problems("get_deadlocks", "claim_investigation_request")
        self.assertTrue(any("claim_investigation_request" in p for p in out))
        self.assertFalse(any("get_deadlocks" in p for p in out))


class PlantedSchemaDefects(unittest.TestCase):
    def test_each_defect_is_caught(self):
        def drop_required(s):
            s["required"].remove("evidence")

        def drop_echo_required(s):
            s["required"].remove("server")

        def drop_echo_property(s):
            del s["properties"]["window_end"]

        def clean_status(s):
            s["properties"]["status"]["enum"] = ["ok", "clean", "error"]

        def fix_required(s):
            s["required"].append("proposed_fix")

        def drop_fix_how(s):
            del s["properties"]["proposed_fix"]["properties"]["how_to_test"]

        def drop_value(s):
            s["properties"]["evidence"]["items"]["required"].remove("value")

        def evidence_open(s):
            del s["properties"]["evidence"]["items"]["additionalProperties"]

        def cnc_open(s):
            del s["properties"]["could_not_check"]["items"]["additionalProperties"]

        def cnc_part_optional(s):
            s["properties"]["could_not_check"]["items"]["required"].remove("part")

        def cnc_ok_word(s):
            s["properties"]["could_not_check"]["items"]["properties"]["tool_status"]["enum"].append("ok")

        def cnc_empty_word(s):
            s["properties"]["could_not_check"]["items"]["properties"]["tool_status"]["enum"].append("empty")

        def cnc_drop_word(s):
            s["properties"]["could_not_check"]["items"]["properties"]["tool_status"]["enum"].remove("precondition")

        def cnc_drop_not_called(s):
            s["properties"]["could_not_check"]["items"]["properties"]["tool_status"]["enum"].remove("not_called")

        def cnc_drop_invalid(s):
            s["properties"]["could_not_check"]["items"]["properties"]["tool_status"]["enum"].remove("invalid")

        def cnc_drop_refused(s):
            s["properties"]["could_not_check"]["items"]["properties"]["tool_status"]["enum"].remove("refused")

        def open_object(s):
            s["additionalProperties"] = True

        def keyword_min_items(s):
            s["properties"]["evidence"]["minItems"] = 1

        def verdict_required(s):
            s["required"].append("verdict")

        def verdict_missing(s):
            del s["properties"]["verdict"]

        def verdict_drop_word(s):
            s["properties"]["verdict"]["enum"].remove("needs_person")

        def verdict_add_word(s):
            s["properties"]["verdict"]["enum"].append("clean")

        for plant in (drop_required, drop_echo_required, drop_echo_property, clean_status, fix_required,
                      drop_fix_how, drop_value, evidence_open, cnc_open, cnc_part_optional, open_object,
                      cnc_ok_word, cnc_empty_word, cnc_drop_word, cnc_drop_not_called, cnc_drop_invalid, cnc_drop_refused,
                      keyword_min_items, verdict_required, verdict_missing, verdict_drop_word, verdict_add_word):
            with self.subTest(defect=plant.__name__):
                schema = load("schema.json")
                plant(schema)
                self.assertTrue(check_tools.check_schema(schema), f"{plant.__name__} passed")


class SchemaWithTheWrongShape(unittest.TestCase):
    """#123: a null, a number or a list where the schema needs an object or a list is a problem, not a crash."""

    def test_a_wrong_shape_returns_problems_and_does_not_raise(self):
        paths = (
            ("properties", "verdict"), ("properties", "verdict", "enum"),
            ("properties", "status"), ("properties", "status", "enum"),
            ("properties", "could_not_check", "items", "properties", "tool_status"),
            ("properties", "could_not_check", "items", "properties", "tool_status", "enum"),
            ("properties", "could_not_check", "items", "properties"), ("properties", "could_not_check", "items", "required"),
            ("properties", "proposed_fix"), ("properties", "proposed_fix", "properties"), ("properties", "proposed_fix", "required"),
            ("properties", "evidence"), ("properties", "evidence", "items"), ("properties", "evidence", "items", "required"),
            ("properties",), ("required",),
        )
        for path in paths:
            for bad in (None, 7, "text", [None, 3, {}]):
                with self.subTest(path=".".join(path), bad=repr(bad)):
                    schema = load("schema.json")
                    node = schema
                    for key in path[:-1]:
                        node = node[key]
                    node[path[-1]] = bad
                    self.assertTrue(check_tools.check_schema(schema))

    # Nodes that no check names, and the keywords validate() reads at every node (#123 review of PR 301). Before the fix every
    # wrong value here passed check_schema, so check_all let the run start, and validate() raised after the agent ran.
    UNNAMED_NODES = (
        ("properties", "summary"), ("properties", "server"), ("properties", "finding_id"), ("properties", "window_start"),
        ("properties", "evidence", "items", "properties", "tool"), ("properties", "evidence", "items", "properties", "value"),
        ("properties", "could_not_check", "items", "properties", "part"), ("properties", "proposed_fix", "properties", "what"),
    )
    WRONG_NODES = (None, 7, "text", [], True)
    WRONG_KEYWORDS = (
        ("type", (None, 7, [], [3], {}, True)), ("minLength", (None, "7", 1.5, [1], {}, True)),
        ("enum", (None, 7, "text", {}, True)), ("required", (None, 7, "text", [3], {}, True)),
        ("properties", (None, 7, "text", [], True)), ("additionalProperties", (None, 7, "text", [], {})),
    )

    def schema_with(self, path, bad):
        schema = load("schema.json")
        node = schema
        for key in path[:-1]:
            node = node[key]
        node[path[-1]] = bad
        return schema

    def test_a_wrong_value_at_a_node_no_check_names_is_a_problem(self):
        for path in self.UNNAMED_NODES:
            for bad in self.WRONG_NODES:
                with self.subTest(path=".".join(path), bad=repr(bad)):
                    schema = self.schema_with(path, bad)
                    self.assertTrue(check_tools.check_schema(schema), "check_schema passed it")

    def test_a_wrong_keyword_in_the_summary_node_is_a_problem(self):
        for keyword, wrongs in self.WRONG_KEYWORDS:
            for bad in wrongs:
                with self.subTest(keyword=keyword, bad=repr(bad)):
                    schema = self.schema_with(("properties", "summary", keyword), bad)
                    problems = check_tools.check_schema(schema)
                    self.assertTrue(any(f".summary: {keyword} must" in p for p in problems), problems)

    def test_a_schema_that_check_schema_passes_never_makes_validate_raise(self):
        # The rule behind the two tests above: a wrong shape is refused before the agent runs, so validate() has none to meet.
        for path in self.UNNAMED_NODES:
            for bad in self.WRONG_NODES:
                schema = self.schema_with(path, bad)
                if not check_tools.check_schema(schema):
                    check_tools.validate(GOOD_OUTPUT, schema)
        for keyword, wrongs in self.WRONG_KEYWORDS:
            for bad in wrongs:
                schema = self.schema_with(("properties", "summary", keyword), bad)
                if not check_tools.check_schema(schema):
                    check_tools.validate(GOOD_OUTPUT, schema)

    def test_a_right_minlength_and_an_unknown_type_word_stay_accepted(self):
        # A whole minLength is valid, here one that the summary of GOOD_OUTPUT does not reach. A type word that no value has
        # gives a validate() problem, not a crash.
        schema = self.schema_with(("properties", "summary", "minLength"), 100000)
        self.assertEqual(check_tools.check_schema(schema), [])
        self.assertTrue(check_tools.validate(GOOD_OUTPUT, schema))
        schema = self.schema_with(("properties", "summary", "type"), "text")
        self.assertEqual(check_tools.check_schema(schema), [])
        self.assertTrue(check_tools.validate(GOOD_OUTPUT, schema))

    def test_a_null_inside_an_enum_is_a_problem(self):
        schema = load("schema.json")
        schema["properties"]["verdict"]["enum"].append(None)
        self.assertTrue(check_tools.check_schema(schema))


class PlantedLimitsDefects(unittest.TestCase):
    GOOD = {"max_cost_usd": 0.5, "max_minutes": 5, "max_tool_calls": 6}

    def test_each_defect_is_caught(self):
        def bad(**changes):
            return {**self.GOOD, **changes}

        def without(key):
            return {k: v for k, v in self.GOOD.items() if k != key}

        for name, limits in (
            ("no cost", without("max_cost_usd")), ("no minutes", without("max_minutes")),
            ("no calls", without("max_tool_calls")), ("cost as text", bad(max_cost_usd="0.5")),
            ("zero cost", bad(max_cost_usd=0)), ("negative minutes", bad(max_minutes=-1)),
            ("cost too high", bad(max_cost_usd=500)), ("cost is true", bad(max_cost_usd=True)),
            ("minutes just over the ceiling", bad(max_minutes=61)), ("minutes far over", bad(max_minutes=1e9)),
            ("zero calls", bad(max_tool_calls=0)), ("calls is true", bad(max_tool_calls=True)),
            ("calls over the ceiling", bad(max_tool_calls=21)), ("calls as text", bad(max_tool_calls="6")),
            ("calls not whole", bad(max_tool_calls=2.5)), ("not an object", []),
        ):
            with self.subTest(limits=name):
                self.assertTrue(check_tools.check_limits(limits), f"{name} passed")

    def test_good_limits_pass(self):
        self.assertEqual(check_tools.check_limits(self.GOOD), [])

    def test_the_ceilings_themselves_pass(self):
        self.assertEqual(check_tools.check_limits({"max_cost_usd": 2.0, "max_minutes": 60, "max_tool_calls": 20}), [])


class CheckInput(unittest.TestCase):
    def finding(self, **changes):
        doc = copy.deepcopy(GOOD_INPUT)
        doc["finding"].update(changes)
        return doc

    def test_good_input_passes(self):
        self.assertEqual(check_tools.check_input(GOOD_INPUT), [])

    def test_input_without_detail_passes(self):
        doc = copy.deepcopy(GOOD_INPUT)
        del doc["finding"]["detail"]
        self.assertEqual(check_tools.check_input(doc), [])

    def test_bad_inputs_fail(self):
        def drop(key):
            doc = copy.deepcopy(GOOD_INPUT)
            del doc["finding"][key]
            return doc

        bad = {
            "no server": drop("server"),
            "no id": drop("id"),
            "no kind": drop("kind"),
            "no window_start": drop("window_start"),
            "no window_end": drop("window_end"),
            "blank server": self.finding(server="  "),
            "server not text": self.finding(server=7),
            "unknown kind": self.finding(kind="memory"),
            "window without an offset": self.finding(window_start="2026-01-15T00:00:00"),
            "window is a date": self.finding(window_end="2026-01-16"),
            "window not a time": self.finding(window_start="last night"),
            "window ends first": self.finding(window_start="2026-01-15T06:00:00Z", window_end="2026-01-15T00:00:00Z"),
            "empty window": self.finding(window_end="2026-01-15T00:00:00Z"),
            "detail not text": self.finding(detail={"a": 1}),
            "no finding": {"id": "f-1"},
            "not an object": [],
        }
        for name, doc in bad.items():
            with self.subTest(defect=name):
                self.assertTrue(check_tools.check_input(doc), f"{name} passed")

    def test_a_display_name_as_text_or_null_passes(self):
        # #85: the second name that Lite takes for the server, which build_findings puts in the finding.
        for value in ("Test Server One", "", None):
            with self.subTest(display_name=value):
                self.assertEqual(check_tools.check_input(self.finding(display_name=value)), [])

    def test_a_display_name_that_is_not_text_or_null_fails(self):
        for value in (7, 1.5, True, ["Test Server One"], {"name": "Test Server One"}):
            with self.subTest(display_name=value):
                self.assertEqual(check_tools.check_input(self.finding(display_name=value)),
                                 ["finding.display_name must be text or null"])

    def test_each_kind_passes(self):
        for kind in ("blocking", "deadlock", "cpu_regression", "change"):
            self.assertEqual(check_tools.check_input(self.finding(kind=kind)), [])

    def test_offsets_other_than_utc_pass(self):
        self.assertEqual(check_tools.check_input(self.finding(window_start="2026-01-15T01:00:00+01:00")), [])

    def test_a_time_with_seven_fraction_digits_passes_on_a_python_that_reads_three_or_six(self):
        # Round 2 of PR 363: Lite writes seven fractional digits and Python 3.10 refuses them. A stand-in for its fromisoformat
        # refuses every fraction that is not three or six digits, so this holds on every Python of the matrix.
        class ThreeOrSix(check_tools.datetime):
            @classmethod
            def fromisoformat(cls, text):
                found = re.search(r"\.([0-9]+)", text)
                if found and len(found.group(1)) not in (3, 6):
                    raise ValueError(f"Invalid isoformat string: {text!r}")
                return super().fromisoformat(text)
        with unittest.mock.patch.object(check_tools, "datetime", ThreeOrSix):
            for end in ("2026-01-15T06:00:00.1234567Z", "2026-01-15T06:00:00.12Z", "2026-01-15T06:00:00.123Z",
                        "2026-01-15T07:00:00.1234567+01:00"):
                with self.subTest(end=end):
                    self.assertEqual(check_tools.check_input(self.finding(window_end=end)), [])
            for bad in ("2026-01-15T06:00:00.1234567", "2026-01-15T06:00:00.x", "last night"):
                with self.subTest(bad=bad):
                    self.assertEqual(len(check_tools.check_input(self.finding(window_end=bad))), 1)


    def test_a_dot_that_is_not_the_fraction_of_the_seconds_field_is_refused(self):
        # Follow-up of PR 363: the rewrite of the fraction took the first dot and digits anywhere, so Python 3.11 and later read
        # `T06.5:00:00Z` (a fraction of the hour) and `.5.5Z` as times. Lite writes the fraction only after `HH:MM:SS`. The shapes
        # below are no time on any Python: the last one ends in an Arabic-Indic digit, which `int` reads and `[0-9]` does not.
        for bad in ("2026-01-15T06.5:00:00Z", "2026-01-15T06:00.5:00Z", "2026-01-15T06:00:00.5.5Z", "2026-01-15T06:00:00.5" + chr(0x663) + "Z",
                    "2026-01-15T06:00:00.5Z.5", "2026-01-15T06.5:00:00.5Z"):
            with self.subTest(bad=bad):
                self.assertEqual(len(check_tools.check_input(self.finding(window_end=bad))), 1)

    def test_a_dot_after_a_date_is_left_to_fromisoformat_as_it_is(self):
        # Round 1 of PR 375, Low: the lookbehind of the rewrite. The separator of a date and a time is any one character to
        # Python 3.11 and later, so `2026-01-15.123Z` is read, and its dot has no `HH:MM:SS` before it: it is no fraction of
        # the seconds field, and the rewrite must not pad or cut its digits. Whatever fromisoformat of this Python reads (or
        # refuses) from the text is the answer, with `Z` as `+00:00`.
        for text in ("2026-01-15.123Z", "2026-01-15.123456789+01:00", "2026-01-15.1234567890-05:30"):
            with self.subTest(text=text):
                try:
                    expected = datetime.fromisoformat(text[:-1] + "+00:00" if text.endswith("Z") else text)
                except ValueError:
                    expected = None
                self.assertEqual(check_tools._parse_time(text), expected)

    def test_a_fraction_of_the_seconds_field_is_still_read_with_each_offset_lite_writes(self):
        for end in ("2026-01-15T06:00:00.1234567Z", "2026-01-15T06:00:00.5Z", "2026-01-15T07:00:00.1234567+01:00",
                    "2026-01-15T01:00:00.12-05:00", "2026-01-15T06:00:00Z"):
            with self.subTest(end=end):
                self.assertEqual(check_tools.check_input(self.finding(window_end=end)), [])


class CheckEcho(unittest.TestCase):
    def test_same_scope_passes(self):
        self.assertEqual(check_tools.check_echo(GOOD_OUTPUT, GOOD_INPUT), [])

    def test_a_changed_field_fails(self):
        for key, value in (("server", "test-server-2"), ("window_start", "2026-01-14T00:00:00Z"),
                           ("window_end", "2026-01-15T07:00:00Z"), ("finding_id", "f-2")):
            with self.subTest(field=key):
                problems = check_tools.check_echo(with_changes(GOOD_OUTPUT, **{key: value}), GOOD_INPUT)
                self.assertEqual(len(problems), 1)
                self.assertIn(key, problems[0])

    def test_a_missing_field_fails(self):
        out = copy.deepcopy(GOOD_OUTPUT)
        del out["server"]
        self.assertTrue(check_tools.check_echo(out, GOOD_INPUT))

    def test_not_objects_fail(self):
        self.assertTrue(check_tools.check_echo([], GOOD_INPUT))
        self.assertTrue(check_tools.check_echo(GOOD_OUTPUT, []))

    def test_a_verdict_passes_only_for_the_source_alert(self):
        # #128: a stray verdict on a morning finding is refused again, as before the verdict existed.
        def doc_with(**finding):
            return {"finding": {**GOOD_INPUT["finding"], **finding}}

        with_verdict = with_changes(GOOD_OUTPUT, verdict="real")
        self.assertEqual(check_tools.check_echo(with_verdict, doc_with(source="alert")), [])
        for source in (None, 1, True, "", "Alert", "alerts", " alert", "alert\n", "morning", ["alert"]):
            with self.subTest(source=source):
                self.assertEqual(len(check_tools.check_echo(with_verdict, doc_with(source=source))), 1)
                self.assertEqual(check_tools.check_echo(GOOD_OUTPUT, doc_with(source=source)), [])
        self.assertEqual(len(check_tools.check_echo(with_verdict, GOOD_INPUT)), 1)
        self.assertEqual(check_tools.check_echo(GOOD_OUTPUT, GOOD_INPUT), [])
        self.assertEqual(check_tools.check_echo(GOOD_OUTPUT, doc_with(source="alert")), [])


class OutputValidator(unittest.TestCase):
    def check(self, doc):
        return check_tools.validate(doc, load("schema.json"))

    def test_good_output_passes(self):
        self.assertEqual(self.check(GOOD_OUTPUT), [])

    def test_empty_evidence_for_a_part_that_was_read_passes(self):
        doc = with_changes(GOOD_OUTPUT, evidence=[{"tool": "get_deadlocks", "field": "status", "value": "empty"}])
        self.assertEqual(self.check(doc), [])

    def test_a_verdict_on_a_change_finding_is_refused(self):
        # #152: a change finding has no source of alert, so check_echo refuses a verdict on it. The verdict of a change
        # comes from the input, and the agent gives none of its own.
        doc = {"finding": {**GOOD_INPUT["finding"], "kind": "change"}}
        self.assertEqual(check_tools.check_input(doc), [])
        self.assertEqual(check_tools.check_echo(GOOD_OUTPUT, doc), [])
        for word in PINNED_VERDICT_WORDS:
            with self.subTest(verdict=word):
                self.assertEqual(len(check_tools.check_echo(with_changes(GOOD_OUTPUT, verdict=word), doc)), 1)

    def test_a_verdict_on_a_change_finding_is_refused_even_with_the_source_alert(self):
        # #152: rule 11 says to leave the verdict out whatever finding.source says, so the source alert does not open it.
        doc = {"finding": {**GOOD_INPUT["finding"], "kind": "change", "source": "alert"}}
        self.assertEqual(check_tools.check_input(doc), [])
        self.assertEqual(check_tools.check_echo(GOOD_OUTPUT, doc), [])
        for word in PINNED_VERDICT_WORDS:
            with self.subTest(verdict=word):
                self.assertEqual(len(check_tools.check_echo(with_changes(GOOD_OUTPUT, verdict=word), doc)), 1)
        # The other kinds still take a verdict with the source alert.
        for kind in ("blocking", "deadlock", "cpu_regression"):
            with self.subTest(kind=kind):
                other = {"finding": {**GOOD_INPUT["finding"], "kind": kind, "source": "alert"}}
                self.assertEqual(check_tools.check_echo(with_changes(GOOD_OUTPUT, verdict="real"), other), [])

    def test_each_verdict_word_passes_and_no_verdict_still_passes(self):
        # #128: the verdict is optional, so the output of the morning check (no verdict) is valid as before.
        self.assertNotIn("verdict", GOOD_OUTPUT)
        self.assertEqual(self.check(GOOD_OUTPUT), [])
        # A literal copy, so a fourth word added to schema.json and VERDICT_WORDS together fails here.
        self.assertEqual(sorted(check_tools.VERDICT_WORDS), sorted(PINNED_VERDICT_WORDS))
        for word in PINNED_VERDICT_WORDS:
            with self.subTest(verdict=word):
                self.assertEqual(self.check(with_changes(GOOD_OUTPUT, verdict=word)), [])

    def test_a_verdict_outside_the_three_words_fails(self):
        for word in ("clean", "true_positive", "REAL", "", None, True, ["real"]):
            with self.subTest(verdict=word):
                self.assertTrue(self.check(with_changes(GOOD_OUTPUT, verdict=word)), f"{word!r} passed")

    def test_a_list_or_object_tool_status_gives_a_problem_and_does_not_raise(self):
        # #123: the status rule used tool_status as a dict key, so a list or object raised TypeError, and the step
        # answered "the step crashed" with no schema reason and no cost_usd.
        for word in ([], [3], [None], {}, {"a": 1}):
            for status in ("unavailable", "ok"):
                with self.subTest(tool_status=word, status=status):
                    doc = with_changes(GOOD_OUTPUT, status=status,
                                       could_not_check=[{"part": "deadlocks", "tool_status": word}])
                    problems = self.check(doc)
                    self.assertTrue(any("tool_status" in p and "expected string" in p for p in problems), problems)

    def test_bad_outputs_fail(self):
        def mutate(f):
            doc = copy.deepcopy(GOOD_OUTPUT)
            f(doc)
            return doc

        bad = {
            "missing evidence": mutate(lambda d: d.pop("evidence")),
            "missing server": mutate(lambda d: d.pop("server")),
            "missing window_start": mutate(lambda d: d.pop("window_start")),
            "missing window_end": mutate(lambda d: d.pop("window_end")),
            "status clean": mutate(lambda d: d.update(status="clean")),
            "status empty": mutate(lambda d: d.update(status="empty")),
            "extra key": mutate(lambda d: d.update(note="x")),
            "empty summary": mutate(lambda d: d.update(summary="")),
            "value is an object": mutate(lambda d: d["evidence"][0].update(value={"a": 1})),
            "evidence is not a list": mutate(lambda d: d.update(evidence="none")),
            "evidence item with an extra key": mutate(lambda d: d["evidence"][0].update(note="x")),
            "fix without how_to_test": mutate(lambda d: d.update(proposed_fix={"what": "w", "why": "y"})),
            "ok with a part not checked": mutate(lambda d: d.update(could_not_check=NOT_COLLECTED)),
            "ok with evidence []": mutate(lambda d: d.update(evidence=[])),
            "evidence from run_sql": mutate(lambda d: d["evidence"].append(
                {"tool": "run_sql", "field": "rows", "value": 1})),
            "evidence from a prefixed name": mutate(lambda d: d["evidence"][0].update(tool="mcp__lite__get_blocking_stats")),
            "not_collected with no list": mutate(lambda d: d.update(status="not_collected")),
            "not_collected with an empty list": mutate(lambda d: d.update(status="not_collected", could_not_check=[])),
            "old word could_not_check": mutate(lambda d: d.update(
                status="could_not_check", could_not_check=[{"part": "p", "tool_status": "not_collected"}])),
            "status word not in the list": mutate(lambda d: d.update(
                status="unavailable", could_not_check=[{"part": "p", "tool_status": "not_collected"}])),
            "precondition not first": mutate(lambda d: d.update(
                status="unavailable", could_not_check=[{"part": "a", "tool_status": "unavailable"},
                                                       {"part": "b", "tool_status": "precondition"}])),
            "bad could_not_check word": mutate(
                lambda d: d.update(could_not_check=[{"part": "p", "tool_status": "clean"}])),
            "could_not_check item without a part": mutate(lambda d: d.update(
                status="unavailable", could_not_check=[{"tool_status": "unavailable"}])),
            "could_not_check item with an extra key": mutate(lambda d: d.update(
                status="unavailable", could_not_check=[{"part": "p", "tool_status": "unavailable", "x": 1}])),
            "error with a part that answered error": mutate(lambda d: d.update(
                status="error", could_not_check=[{"part": "deadlocks", "tool_status": "error"}])),
            "error with a part with no call": mutate(lambda d: d.update(
                status="error", could_not_check=[{"part": "deadlocks", "tool_status": "not_called"}])),
            "error word for a part that answered error": mutate(lambda d: d.update(
                status="not_collected", could_not_check=[{"part": "deadlocks", "tool_status": "error"}])),
            "ok with a part that answered invalid": mutate(lambda d: d.update(
                status="ok", could_not_check=[{"part": "deadlocks", "tool_status": "invalid"}])),
            "refused as the output status": mutate(lambda d: d.update(
                status="refused", could_not_check=[{"part": "deadlocks", "tool_status": "refused"}])),
            "error with a part that answered refused": mutate(lambda d: d.update(
                status="error", could_not_check=[{"part": "deadlocks", "tool_status": "refused"}])),
            "invalid word for a part when the status is not_collected": mutate(lambda d: d.update(
                status="not_collected", could_not_check=[{"part": "deadlocks", "tool_status": "invalid"}])),
        }
        for name, doc in bad.items():
            with self.subTest(defect=name):
                self.assertTrue(self.check(doc), f"{name} passed")

    def test_an_unsupported_schema_keyword_is_reported_not_ignored(self):
        schema = load("schema.json")
        schema["properties"]["evidence"]["minItems"] = 1
        problems = check_tools.validate(GOOD_OUTPUT, schema)
        self.assertTrue(any("minItems" in p for p in problems), problems)

    def test_unsupported_keyword_in_an_item_schema_is_reported(self):
        schema = load("schema.json")
        schema["properties"]["could_not_check"]["items"]["properties"]["part"]["pattern"] = "x"
        problems = check_tools.validate(GOOD_OUTPUT, schema)
        self.assertTrue(any("pattern" in p for p in problems), problems)

    def test_a_tool_list_can_be_passed_in(self):
        schema = load("schema.json")
        self.assertEqual(check_tools.validate(GOOD_OUTPUT, schema, tools=["get_blocking_stats"]), [])
        self.assertTrue(check_tools.validate(GOOD_OUTPUT, schema, tools=["get_deadlocks"]))


class StatusAndListGoTogether(unittest.TestCase):
    def check(self, status, parts, evidence=None):
        doc = copy.deepcopy(GOOD_OUTPUT)
        doc["status"] = status
        if parts is not None:
            doc["could_not_check"] = parts
        if evidence is not None:
            doc["evidence"] = evidence
        return check_tools.validate(doc, load("schema.json"))

    def test_good_pairs_pass(self):
        self.assertEqual(self.check("ok", None), [])
        self.assertEqual(self.check("ok", []), [])
        self.assertEqual(self.check("precondition", [{"part": "a", "tool_status": "unavailable"},
                                                     {"part": "b", "tool_status": "precondition"}]), [])
        self.assertEqual(self.check("unavailable", [{"part": "a", "tool_status": "unavailable"}]), [])
        self.assertEqual(self.check("error", None), [])
        self.assertEqual(self.check("error", None, evidence=[]), [])

    def test_a_part_that_answered_error_gives_unavailable(self):
        self.assertEqual(self.check("unavailable", [{"part": "deadlocks", "tool_status": "error"}]), [])

    def test_a_part_that_answered_invalid_or_refused_gives_unavailable(self):
        # #419: Lite's words for a request it turned down. The write-up keeps the tool's word in the list.
        for word in ("invalid", "refused"):
            with self.subTest(word=word):
                self.assertEqual(self.check("unavailable", [{"part": "deadlocks", "tool_status": word}]), [])
                self.assertTrue(self.check("ok", [{"part": "deadlocks", "tool_status": word}]))
                self.assertTrue(self.check("not_collected", [{"part": "deadlocks", "tool_status": word}]))
                parts = [{"part": "a", "tool_status": word}, {"part": "b", "tool_status": "precondition"}]
                self.assertEqual(self.check("precondition", parts), [])
                self.assertTrue(self.check("unavailable", parts))

    def test_ok_with_evidence_that_records_a_tool_status_word_is_refused(self):
        # #419: the evidence shows a part that was not read, so the status cannot be ok.
        for word in check_tools.TOOL_STATUS_WORDS:
            with self.subTest(word=word):
                evidence = [{"tool": "get_deadlocks", "field": "status", "value": word}]
                self.assertEqual(self.check("ok", None, evidence=evidence), [
                    f"$.evidence[0]: status is ok but the evidence records status {word}, "
                    "which means a part was not read, so the status is not ok"])
                # The same item beside a status that names a part is a write-up of the part, and passes.
                self.assertEqual(self.check("unavailable", [{"part": "deadlocks", "tool_status": "error"}],
                                            evidence=evidence), [])

    def test_ok_with_a_status_word_in_another_case_or_with_white_space_is_refused(self):
        # #451 item 7: the field and the value are read after casefold and a strip, as the tool word is.
        value_cases = {
            "capital": "Invalid", "all capitals": "INVALID", "trailing space": "invalid ", "leading tab": "\trefused",
            "trailing newline": "unavailable\n", "capital and underscore": "Not_Collected", "all capitals error": "ERROR",
            "not_called": "NOT_CALLED",
        }
        field_cases = {"capital": "Status", "all capitals": "STATUS", "spaces around": " status "}
        plants = [(f"value {name}", "status", value) for name, value in value_cases.items()]
        plants += [(f"field {name}", field, "invalid") for name, field in field_cases.items()]
        plants.append(("field and value", "Status ", " PRECONDITION"))
        for name, field, value in plants:
            with self.subTest(plant=name):
                evidence = [{"tool": "get_deadlocks", "field": field, "value": value}]
                self.assertEqual(self.check("ok", None, evidence=evidence), [
                    f"$.evidence[0]: status is ok but the evidence records status {value}, "
                    "which means a part was not read, so the status is not ok"])
                # Beside a status that names a part, the same item is the write-up of that part and passes.
                self.assertEqual(self.check("unavailable", [{"part": "deadlocks", "tool_status": "error"}],
                                            evidence=evidence), [])

    def test_ok_with_evidence_rows_that_hold_row_status_values_passes(self):
        # Row values in get_collection_health are upper case, and they are not tool words after casefold.
        for value in ("SUCCESS", "STALE", "empty", "ok", 3):
            with self.subTest(value=value):
                evidence = [{"tool": "get_collection_health", "field": "status", "value": value}]
                self.assertEqual(self.check("ok", None, evidence=evidence), [])
        evidence = [{"tool": "get_deadlocks", "field": "note", "value": "invalid"}]
        self.assertEqual(self.check("ok", None, evidence=evidence), [])

    def test_a_part_with_no_call_gives_unavailable(self):
        self.assertEqual(self.check("unavailable", [{"part": "deadlocks", "tool_status": "not_called"}]), [])

    def test_a_part_that_answered_error_beside_precondition_gives_precondition(self):
        parts = [{"part": "a", "tool_status": "error"}, {"part": "b", "tool_status": "precondition"}]
        self.assertEqual(self.check("precondition", parts), [])
        self.assertTrue(self.check("unavailable", parts))

    def test_status_other_than_ok_may_have_no_evidence(self):
        self.assertEqual(self.check("unavailable", [{"part": "a", "tool_status": "not_called"}], evidence=[]), [])


class CheckAllOnACopy(unittest.TestCase):
    """check_all must run every file check. Each test breaks one file of a copy and expects a problem about it."""

    def setUp(self):
        self.dir = Path(tempfile.mkdtemp())
        self.addCleanup(shutil.rmtree, self.dir, True)
        for name in ("tools.json", "schema.json", "limits.json", "prompt.md"):
            shutil.copy(HERE / name, self.dir / name)

    def write_json(self, name, doc):
        (self.dir / name).write_text(json.dumps(doc), encoding="utf-8")

    def test_an_unchanged_copy_passes(self):
        self.assertEqual(check_tools.check_all(self.dir), [])
        self.assertEqual(check_tools.check_all(str(self.dir)), [])

    def test_default_folder_is_its_own(self):
        self.assertEqual(check_tools.check_all(), check_tools.check_all(HERE))

    def test_a_bad_tool_in_tools_json(self):
        for bad in ("get_and_drop_alert_rule", "list_and_acknowledge_alerts", "get_api_keys", "add_servers"):
            with self.subTest(tool=bad):
                doc = load("tools.json")
                doc["tools"].append(bad)
                self.write_json("tools.json", doc)
                problems = check_tools.check_all(self.dir)
                self.assertTrue(any(p.startswith("tools.json:") and bad in p for p in problems), problems)

    def test_correct_investigation_report_in_tools_json_fails_on_the_word_correct(self):
        # #128: Lite serves it on the token of the other investigation writes. The name has no read prefix, so the
        # read-prefix problem alone would fail it. The word problem is what keeps a get_ or list_ spelling out.
        for bad in ("correct_investigation_report", "get_correct_investigation_report",
                    "list_investigation_report_correct"):
            with self.subTest(tool=bad):
                doc = load("tools.json")
                doc["tools"].append(bad)
                self.write_json("tools.json", doc)
                problems = check_tools.check_all(self.dir)
                self.assertTrue(any(p.startswith("tools.json:") and bad in p and "its name has correct" in p
                                    for p in problems), problems)

    def test_a_bad_schema(self):
        schema = load("schema.json")
        schema["required"].remove("evidence")
        self.write_json("schema.json", schema)
        self.assertTrue(any(p.startswith("schema.json:") for p in check_tools.check_all(self.dir)))

    def test_a_null_at_a_schema_node_no_check_names_stops_the_run(self):
        # #123: the node properties.summary is read by no check of check_schema. The run must stop before the agent starts.
        schema = load("schema.json")
        schema["properties"]["summary"] = None
        self.write_json("schema.json", schema)
        self.assertTrue(any(p.startswith("schema.json:") and "summary" in p for p in check_tools.check_all(self.dir)))

    def test_bad_limits(self):
        for key, value in (("max_minutes", 61), ("max_cost_usd", 3), ("max_tool_calls", 21)):
            with self.subTest(key=key):
                limits = load("limits.json")
                limits[key] = value
                self.write_json("limits.json", limits)
                problems = check_tools.check_all(self.dir)
                self.assertTrue(any(p.startswith("limits.json:") and key in p for p in problems), problems)

    def test_a_limits_file_without_the_call_limit(self):
        limits = load("limits.json")
        del limits["max_tool_calls"]
        self.write_json("limits.json", limits)
        self.assertTrue(any("max_tool_calls" in p for p in check_tools.check_all(self.dir)))

    def test_a_missing_file_for_each_of_the_four(self):
        for name in ("tools.json", "schema.json", "limits.json", "prompt.md"):
            with self.subTest(file=name):
                (self.dir / name).unlink()
                self.assertTrue(any(name in p for p in check_tools.check_all(self.dir)))
                shutil.copy(HERE / name, self.dir / name)

    def test_an_empty_prompt(self):
        (self.dir / "prompt.md").write_text("  \n", encoding="utf-8")
        self.assertTrue(any("prompt.md" in p for p in check_tools.check_all(self.dir)))

    def test_a_prompt_that_lost_a_rule(self):
        text = (HERE / "prompt.md").read_text(encoding="utf-8")
        for number in (2, 5, 6):
            with self.subTest(rule=number):
                kept = [line for line in text.splitlines() if not line.startswith(f"{number}. ")]
                if number == 5:
                    # Rule 5 has sub-bullets that follow it. They go with it.
                    kept = []
                    skipping = False
                    for line in text.splitlines():
                        if line.startswith("5. "):
                            skipping = True
                            continue
                        if skipping and line.startswith("   "):
                            continue
                        skipping = False
                        kept.append(line)
                self.assertLess(len(kept), len(text.splitlines()))
                (self.dir / "prompt.md").write_text("\n".join(kept), encoding="utf-8")
                self.assertTrue(any("prompt.md" in p for p in check_tools.check_all(self.dir)), f"rule {number}")

    def test_the_real_prompt_counts_a_data_answer_with_no_status_key_as_read(self):
        # Lite's data answers (the shape of get_blocking_stats for one server) have no status key.
        text = (HERE / "prompt.md").read_text(encoding="utf-8")
        self.assertEqual(check_tools.check_prompt(text), [])
        self.assertNotIn(OLD_NO_STATUS_SENTENCE, text)
        self.assertIn(READ_RULE, text)
        for unread in ("is not a JSON object", "cannot be parsed", "`isError` true", "a denied or failed call",
                       "an empty object", "an `error`, `message` or `detail` key and no data"):
            self.assertIn(unread, text)

    def test_plant_the_old_rule_back_in_place_of_the_new_one(self):
        text = (HERE / "prompt.md").read_text(encoding="utf-8")
        kept = [line for line in text.splitlines() if "counts as read" not in line]
        self.assertLess(len(kept), len(text.splitlines()))
        old = "\n".join(kept).replace(
            "an answer that is not a JSON object, an answer that cannot be parsed, an error result (`isError` true)",
            OLD_NO_STATUS_SENTENCE)
        self.assertIn(OLD_NO_STATUS_SENTENCE, old)
        (self.dir / "prompt.md").write_text(old, encoding="utf-8")
        problems = check_tools.check_all(self.dir)
        self.assertEqual(
            [p for p in problems if "prompt.md" in p],
            ["prompt.md does not hold 'a JSON object with data and no top-level `status` key counts as read'",
             # The line that held the read rule also held the data-field sentence (#451).
             "prompt.md does not hold 'a field other than `server`, `hours_back`, `error`, `message` and `detail` that holds a value'",
             "prompt.md holds 'an answer with no status word', which reads a data answer with no status key as could not check"])

    def test_plant_the_old_sentence_beside_the_new_one(self):
        text = (HERE / "prompt.md").read_text(encoding="utf-8")
        (self.dir / "prompt.md").write_text(text + f"\n- Each of these is also could not check: {OLD_NO_STATUS_SENTENCE}.\n",
                                            encoding="utf-8")
        self.assertEqual(
            [p for p in check_tools.check_all(self.dir) if "prompt.md" in p],
            ["prompt.md holds 'an answer with no status word', which reads a data answer with no status key as could not check"])

    def planted(self, text):
        (self.dir / "prompt.md").write_text(text, encoding="utf-8")
        return [p for p in check_tools.check_all(self.dir) if "prompt.md" in p]

    def test_the_old_rule_in_other_wordings_beside_the_new_one_is_refused(self):
        # #419: field-1's inputs I2, I4 and I5 for PR 416, and the same rule wrapped over a line or with a key word.
        text = (HERE / "prompt.md").read_text(encoding="utf-8")
        tail = "which reads a data answer with no status key as could not check"
        cases = {
            "I2 without a status word in the could-not-check list": (
                text.replace("a missing tool,", "an answer without a status word, a missing tool,"),
                [f"prompt.md holds 'an answer without a status word', {tail}"]),
            "I4 a capital letter": (
                text + "\n- An answer with no status word is also could not check.\n",
                [f"prompt.md holds 'an answer with no status word', {tail}"]),
            "I5 the backtick style": (
                text + "\n- An answer with no `status` word is also could not check.\n",
                [f"prompt.md holds 'an answer with no status word', {tail}"]),
            "wrapped over a line": (
                text + "\n- An answer with no\n  status word is also could not check.\n",
                [f"prompt.md holds 'an answer with no status word', {tail}"]),
            "a key, not a word": (
                text + "\n- An answer with no status key is also could not check.\n",
                [f"prompt.md holds 'an answer with no status key', {tail}"]),
            "a top-level key": (
                text + "\n- An answer with no top-level `status` key is also could not check.\n",
                [f"prompt.md holds 'an answer with no top-level status key', {tail}"]),
        }
        for name, (planted, expected) in cases.items():
            with self.subTest(plant=name):
                self.assertNotEqual(planted, text)
                self.assertEqual(self.planted(planted), expected)

    def test_each_wording_of_the_old_rule_that_the_check_lists_is_refused(self):
        # #419: one case for each wording, so dropping one from the pattern fails here.
        text = (HERE / "prompt.md").read_text(encoding="utf-8")
        tail = "which reads a data answer with no status key as could not check"
        cases = {
            "with no": ("An answer with no status word", "an answer with no status word"),
            "without a": ("An answer without a status word", "an answer without a status word"),
            "without any": ("An answer without any status word", "an answer without any status word"),
            "lacking": ("An answer lacking a status word", "an answer lacking a status word"),
            "lacking any": ("An answer lacking any status key", "an answer lacking any status key"),
            "that has no": ("An answer that has no status word", "an answer that has no status word"),
            "that lacks": ("An answer that lacks status word", "an answer that lacks status word"),
            "having no": ("An answer having no status word", "an answer having no status word"),
        }
        for name, (sentence, matched) in cases.items():
            with self.subTest(wording=name):
                planted = text + f"\n- {sentence} is also could not check.\n"
                self.assertEqual(self.planted(planted), [f"prompt.md holds '{matched}', {tail}"])

    def test_a_word_that_only_starts_with_a_negation_word_is_not_a_negation(self):
        # #419: the word boundaries of NEGATION_WORDS. "Note" holds "no" and "nothing" holds "not".
        text = (HERE / "prompt.md").read_text(encoding="utf-8")
        for lead in ("Note: ", "Nothing else is needed: ", "Notice that "):
            with self.subTest(lead=lead):
                planted = text.replace(READ_RULE, lead + READ_RULE)
                self.assertNotEqual(planted, text)
                self.assertEqual(self.planted(planted), [])

    def test_the_new_rule_inside_a_negation_is_refused(self):
        # #419: field-1's input I3, and a negation after the rule, in the same sentence.
        text = (HERE / "prompt.md").read_text(encoding="utf-8")
        expected = [f"prompt.md holds '{READ_RULE}' inside a negation, so it does not say that such an answer counts as read"]
        cases = {
            "I3 it is false that": "It is false that " + READ_RULE + ": such an answer is could not check",
            "never": "Never say that " + READ_RULE,
            "does not": "It does not hold that " + READ_RULE,
            "negated after": READ_RULE + " is untrue",
        }
        for name, sentence in cases.items():
            with self.subTest(plant=name):
                planted = text.replace(READ_RULE, sentence)
                self.assertNotEqual(planted, text)
                self.assertEqual(self.planted(planted), expected)

    def test_a_negation_in_another_sentence_is_not_a_negation_of_the_new_rule(self):
        text = (HERE / "prompt.md").read_text(encoding="utf-8")
        # #451: a sentence ends at a period, white space and a capital letter, so the next sentence starts with one.
        planted = text.replace(LEAD + READ_RULE, "Never guess. Do not skip this. " + LEAD + READ_RULE)
        self.assertNotEqual(planted, text)
        self.assertEqual(self.planted(planted), [])

    def test_the_old_rule_in_emphasis_or_in_a_close_wording_beside_the_new_one_is_refused(self):
        # #451 items 2 and 4: Markdown emphasis around the old rule or a word of it, and the wordings that field-1 named.
        text = (HERE / "prompt.md").read_text(encoding="utf-8")
        tail = "which reads a data answer with no status key as could not check"
        cases = {
            "2 star emphasis": ("*An answer with no status word*", "an answer with no status word"),
            "2 double star": ("**An answer with no status word**", "an answer with no status word"),
            "2 underscore emphasis": ("_An answer with no status word_", "an answer with no status word"),
            "2 emphasis on one word": ("An answer with *no* status word", "an answer with no status word"),
            "2 underscore on one word": ("An answer with _no_ `status` word", "an answer with no status word"),
            "4 lacks a": ("An answer that lacks a status word", "an answer that lacks a status word"),
            "4 lacks any": ("An answer that lacks any status key", "an answer that lacks any status key"),
            "4 missing a": ("An answer missing a status word", "an answer missing a status word"),
            "4 that is missing a": ("An answer that is missing a status key", "an answer that is missing a status key"),
            "4 absent a": ("An answer absent a status word", "an answer absent a status word"),
            "4 devoid of a": ("An answer devoid of a status word", "an answer devoid of a status word"),
            "4 free of a": ("An answer free of a status word", "an answer free of a status word"),
            "4 which has no": ("An answer which has no status word", "an answer which has no status word"),
            "4 does not have": ("An answer that does not have a status key", "an answer that does not have a status key"),
            "4 plural": ("Answers lacking a top-level status key", "answers lacking a top-level status key"),
        }
        for name, (sentence, matched) in cases.items():
            with self.subTest(plant=name):
                planted = text + f"\n- {sentence} is also could not check.\n"
                self.assertEqual(self.planted(planted), [f"prompt.md holds '{matched}', {tail}"])

    def test_a_correct_sentence_with_a_semicolon_or_a_clause_after_the_rule_passes(self):
        # #451 item 3: `Never guess;` before the rule, and a clause after the rule that tells the agent what not to write.
        text = (HERE / "prompt.md").read_text(encoding="utf-8")
        cases = {
            "3 semicolon before": ("Never guess; " + READ_RULE),
            "3 and do not write after": (READ_RULE + ', and do not write "could not check" for it'),
            "3 but never after": (READ_RULE + ", but never write clean for a part that has a status word"),
            "3 so do not after": (READ_RULE + ", so do not treat it as unread"),
        }
        for name, sentence in cases.items():
            with self.subTest(plant=name):
                planted = text.replace(READ_RULE, sentence)
                self.assertNotEqual(planted, text)
                self.assertEqual(self.planted(planted), [])

    def test_a_negation_in_a_wrapped_sentence_or_after_an_abbreviation_is_refused(self):
        # #451 item 1: a line break inside a sentence and a period with no capital letter after it do not end the sentence.
        text = (HERE / "prompt.md").read_text(encoding="utf-8")
        expected = [f"prompt.md holds '{READ_RULE}' inside a negation, so it does not say that such an answer counts as read"]
        cases = {
            "1 negation before a line break": "It is false that\n   " + READ_RULE,
            "1 negation after a line break": READ_RULE + "\n   is untrue",
            "1 wrapped three lines": "Never claim,\n   for any answer,\n   that " + READ_RULE,
            "1 after an abbreviation": "Never claim, i.e. say, that " + READ_RULE,
            "1 after e.g.": "Do not assume, e.g. for Lite, that " + READ_RULE,
            "1 emphasis on the negation": "It is *never* so that " + READ_RULE,
            "1 emphasis on the rule": "It is not so that _" + READ_RULE + "_",
        }
        for name, sentence in cases.items():
            with self.subTest(plant=name):
                planted = text.replace(READ_RULE, sentence)
                self.assertNotEqual(planted, text)
                self.assertEqual(self.planted(planted), expected)

    def test_a_negation_ends_at_a_sentence_end_a_blank_line_a_list_marker_or_a_heading(self):
        # #451 item 1: the other side. Each of these ends the window, so the earlier negation does not count.
        text = (HERE / "prompt.md").read_text(encoding="utf-8")
        cases = {
            "1 capital after the period": "Never guess.\n   Read this: " + LEAD + READ_RULE,
            "1 exclamation mark": "Do not skip this! " + LEAD + READ_RULE,
            "1 question mark": "Is it wrong? " + LEAD + READ_RULE,
            "1 blank line": "Never guess\n\n" + LEAD + READ_RULE,
            "1 list marker": "Never guess\n   - " + LEAD + READ_RULE,
            "1 numbered marker": "Never guess\n   2. " + LEAD + READ_RULE,
            "1 heading": "Never guess\n## Rules\n" + LEAD + READ_RULE,
        }
        for name, sentence in cases.items():
            with self.subTest(plant=name):
                planted = text.replace(LEAD + READ_RULE, sentence)
                self.assertNotEqual(planted, text)
                self.assertEqual(self.planted(planted), [])

    def test_an_opening_quote_before_the_capital_does_not_stop_the_sentence_end(self):
        # #546 item 1: a period, white space, an opening quote of either kind and then a capital letter ends the clause.
        # The curly quotes U+2018 and U+201C cut like the straight ones, so the earlier negation does not reach the rule.
        text = (HERE / "prompt.md").read_text(encoding="utf-8")
        left_single, left_double = chr(0x2018), chr(0x201C)
        cases = {
            "546 straight double quote": 'Never guess. "Read" this: ',
            "546 straight single quote": "Never guess. 'Read' this: ",
            "546 curly single quote": f"Never guess. {left_single}Read{chr(0x2019)} this: ",
            "546 curly double quote": f"Never guess. {left_double}Read{chr(0x201D)} this: ",
            "546 curly quote after a question mark": f"Is it wrong? {left_double}Read{chr(0x201D)} this: ",
        }
        for name, lead in cases.items():
            with self.subTest(plant=name):
                planted = text.replace(LEAD + READ_RULE, lead + LEAD + READ_RULE)
                self.assertNotEqual(planted, text)
                self.assertEqual(self.planted(planted), [])

    def test_an_opening_quote_before_a_lower_case_word_does_not_end_the_clause(self):
        # #546 item 1, the other side: the cut needs the capital letter, so a quote before a lower-case word is no cut.
        text = (HERE / "prompt.md").read_text(encoding="utf-8")
        expected = [f"prompt.md holds '{READ_RULE}' inside a negation, so it does not say that such an answer counts as read"]
        cases = {
            "546 straight quote and a lower-case word": 'Never guess. "read" this: ',
            "546 curly quote and a lower-case word": f"Never guess. {chr(0x201C)}read{chr(0x201D)} this: ",
            # The cut needs white space before the opening mark, so a curly mark straight after the period cuts nothing.
            "546 curly quote with no white space before it": f"Never guess.{chr(0x201C)}Read{chr(0x201D)} this: ",
            # A closing mark is no opening mark, so it cuts nothing before a capital.
            "546 curly closing single quote": f"Never guess. {chr(0x2019)}Tis true: ",
            "546 curly closing double quote": f"Never guess. {chr(0x201D)}Tis true: ",
        }
        for name, lead in cases.items():
            with self.subTest(plant=name):
                planted = text.replace(LEAD + READ_RULE, lead + LEAD + READ_RULE)
                self.assertNotEqual(planted, text)
                self.assertEqual(self.planted(planted), expected)

    def test_a_capital_letter_that_is_not_ascii_ends_no_clause(self):
        # #546 item 2: the README says a clause ends before an ASCII capital only, so the negation before an E with an
        # acute accent (U+00C9) or a Greek capital (U+0394) still reaches the rule after it.
        text = (HERE / "prompt.md").read_text(encoding="utf-8")
        expected = [f"prompt.md holds '{READ_RULE}' inside a negation, so it does not say that such an answer counts as read"]
        cases = {
            "546 accented capital": f"Never guess. {chr(0xC9)}tape: ",
            "546 greek capital": f"Never guess. {chr(0x394)}elta: ",
            "546 curly quote and an accented capital": f"Never guess. {chr(0x201C)}{chr(0xC9)}tape{chr(0x201D)}: ",
        }
        for name, lead in cases.items():
            with self.subTest(plant=name):
                planted = text.replace(LEAD + READ_RULE, lead + LEAD + READ_RULE)
                self.assertNotEqual(planted, text)
                self.assertEqual(self.planted(planted), expected)

    def test_a_negation_inside_quotes_or_backticks_does_not_count(self):
        # #451 item 5: field-1's F4 input, and the same in backticks and curly quotes.
        text = (HERE / "prompt.md").read_text(encoding="utf-8")
        for name, quoted in {
            "5 double quotes": 'like "no deadlocks: 3"',
            "5 backticks": "like `no deadlocks`",
            "5 curly quotes": "like “no deadlocks: 3”",
            "5 two quoted words": 'as with "not found" or "no rows"',
        }.items():
            with self.subTest(plant=name):
                planted = text.replace(READ_RULE, READ_RULE + ", " + quoted)
                self.assertNotEqual(planted, text)
                self.assertEqual(self.planted(planted), [])

    def test_a_negation_outside_quotes_still_counts_beside_a_quoted_one(self):
        text = (HERE / "prompt.md").read_text(encoding="utf-8")
        expected = [f"prompt.md holds '{READ_RULE}' inside a negation, so it does not say that such an answer counts as read"]
        cases = {
            "5 quoted and then untrue": READ_RULE + ', like "no deadlocks: 3" is untrue',
            "5 never before a quote": 'Never write "x" when ' + READ_RULE,
            "5 the rule itself in quotes": 'Never say "' + READ_RULE + '"',
            "5 an unclosed quote ends at the line": 'It is so that "' + READ_RULE + "\n   is also untrue",
        }
        for name, sentence in cases.items():
            with self.subTest(plant=name):
                planted = text.replace(READ_RULE, sentence)
                self.assertNotEqual(planted, text)
                self.assertEqual(self.planted(planted), expected)

    def test_a_cut_inside_a_closed_quote_or_code_span_does_not_hide_a_negation(self):
        # #451 round 1 F2: a `;`, a `. Capital` or a `, but` inside a closed span is not a clause end, so the closing mark
        # does not open a new quote that hides the negation after it.
        text = (HERE / "prompt.md").read_text(encoding="utf-8")
        expected = [f"prompt.md holds '{READ_RULE}' inside a negation, so it does not say that such an answer counts as read"]
        cases = {
            "F2 semicolon in backticks": "Run `a; b` when it is not true that " + READ_RULE,
            "F2 semicolon in double quotes": 'A tool may say "partial; see log" when it is not true that ' + READ_RULE,
            "F2 period and capital in double quotes": 'Write "Stop. Now" if it is not true that ' + READ_RULE,
            "F2 comma and but in double quotes": 'Write "x, but y" if it is not true that ' + READ_RULE,
            "F2 semicolon in curly quotes": "Write “a; b” if it is not true that " + READ_RULE,
        }
        for name, sentence in cases.items():
            with self.subTest(plant=name):
                planted = text.replace(READ_RULE, sentence)
                self.assertNotEqual(planted, text)
                self.assertEqual(self.planted(planted), expected)

    def test_a_sentence_end_inside_a_closing_quote_still_ends_the_clause(self):
        # #451 round 1 F2, the other side: the period is in the span but the span closes before the white space, so
        # the negation in the quoted sentence does not reach the rule after it.
        text = (HERE / "prompt.md").read_text(encoding="utf-8")
        planted = text.replace(LEAD + READ_RULE, 'Never write "it is not so." ' + LEAD + READ_RULE)
        self.assertNotEqual(planted, text)
        self.assertEqual(self.planted(planted), [])

    def test_a_comma_cut_needs_a_whole_word_after_it(self):
        # #451 round 1 F3: `, or` is the start of `, ordinarily`, which is no clause break. Without the word edge the
        # comma cuts there and the negation before it would pass.
        text = (HERE / "prompt.md").read_text(encoding="utf-8")
        expected = [f"prompt.md holds '{READ_RULE}' inside a negation, so it does not say that such an answer counts as read"]
        cases = {
            "F3 or inside ordinarily": "It is not true, ordinarily, that " + READ_RULE,
            "F3 so inside sorted": "It is not true, sorted by name, that " + READ_RULE,
            "F3 then inside thence": "It is not true, thence, that " + READ_RULE,
        }
        for name, sentence in cases.items():
            with self.subTest(plant=name):
                planted = text.replace(READ_RULE, sentence)
                self.assertNotEqual(planted, text)
                self.assertEqual(self.planted(planted), expected)

    def test_a_raw_nul_in_the_prompt_does_not_end_a_clause(self):
        # #451 round 1 F3: U+0000 is the marker of a clause end inside the check, so a raw one in the text is a plain
        # character and the negation before it still counts.
        text = (HERE / "prompt.md").read_text(encoding="utf-8")
        expected = [f"prompt.md holds '{READ_RULE}' inside a negation, so it does not say that such an answer counts as read"]
        cases = {
            "F3 nul inside the clause": "It is not true\x00 that " + READ_RULE,
            "F3 nul before the rule": "It is not true that\x00" + READ_RULE,
        }
        for name, sentence in cases.items():
            with self.subTest(plant=name):
                planted = text.replace(READ_RULE, sentence)
                self.assertNotEqual(planted, text)
                self.assertEqual(self.planted(planted), expected)

    def test_each_required_prompt_phrase_is_planted_out_of_the_real_prompt(self):
        # #451 item 6: field-1's plant, which puts the old exclusion back, leaves the check red.
        text = (HERE / "prompt.md").read_text(encoding="utf-8")
        phrase = "a field other than `server`, `hours_back`, `error`, `message` and `detail` that holds a value"
        self.assertIn(phrase, text)
        planted = text.replace(phrase, "a field other than `server` and `hours_back` that holds a value")
        self.assertEqual(self.planted(planted), [f"prompt.md does not hold '{phrase}'"])

    def test_each_required_prompt_word_is_checked(self):
        for phrase in REQUIRED_PROMPT_PHRASES:
            with self.subTest(phrase=phrase):
                # A blank line ends a sentence. A period before a lower case word does not (#451).
                without = "\n\n".join(p for p in REQUIRED_PROMPT_PHRASES if p != phrase)
                self.assertEqual(check_tools.check_prompt(without + "\n\n" + phrase), [])
                # A word that another required phrase holds (error is inside the error-key phrase) is still in the text.
                if not any(phrase in other for other in REQUIRED_PROMPT_PHRASES if other != phrase):
                    self.assertTrue(check_tools.check_prompt(without), f"{phrase} not required")


CHECK_TOOLS_SOURCE = (HERE / "check_tools.py").read_text(encoding="utf-8")
DISPLAY_NAME_TYPE_CHECK = (
    '    if finding.get("display_name") is not None and not isinstance(finding["display_name"], str):\n')
# (description, old text, new text, the case that must fail). Each one changes one rule of check_input in a copy of check_tools.py.
CHECK_INPUT_PLANTS = [
    ("check_input does not check the type of display_name", DISPLAY_NAME_TYPE_CHECK,
     '    if False:\n', "test_a_display_name_that_is_not_text_or_null_fails"),
    ("check_input refuses a display_name that is null", DISPLAY_NAME_TYPE_CHECK,
     '    if not isinstance(finding.get("display_name"), str):\n', "test_a_display_name_as_text_or_null_passes"),
    # Round 1 of PR 375, Low: the rewrite of a fraction without the lookbehind that ties it to the seconds field.
    ("_parse_time rewrites a dot and digits that no HH:MM:SS comes before", "(?<=[0-9]{2}:[0-9]{2}:[0-9]{2})", "",
     "test_a_dot_after_a_date_is_left_to_fromisoformat_as_it_is"),
]


class PlantedCheckInputDefects(unittest.TestCase):
    """Each plant puts one defect in a copy of check_tools.py and runs the case that must catch it against the copy."""

    @staticmethod
    def planted_module(old, new, folder):
        path = Path(folder) / "check_tools_planted.py"
        path.write_text(CHECK_TOOLS_SOURCE.replace(old, new), encoding="utf-8")
        spec = importlib.util.spec_from_file_location("check_tools_planted", path)
        module = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(module)
        return module

    def test_every_plant_changes_the_source_once_and_names_a_case_that_exists(self):
        for description, old, new, case in CHECK_INPUT_PLANTS:
            with self.subTest(defect=description):
                self.assertNotEqual(old, new)
                self.assertEqual(CHECK_TOOLS_SOURCE.count(old), 1)
                self.assertTrue(callable(getattr(CheckInput, case, None)), case)

    def test_each_plant_fails_the_case_it_names(self):
        for description, old, new, case in CHECK_INPUT_PLANTS:
            with self.subTest(defect=description), tempfile.TemporaryDirectory(ignore_cleanup_errors=True) as tmp:
                planted = self.planted_module(old, new, tmp)
                result = unittest.TestResult()
                with unittest.mock.patch.object(sys.modules[__name__], "check_tools", planted):
                    unittest.defaultTestLoader.loadTestsFromName(f"CheckInput.{case}", sys.modules[__name__]).run(result)
                self.assertEqual(result.testsRun, 1, case)
                self.assertTrue(result.failures or result.errors, f"the planted defect '{description}' passed {case}")


if __name__ == "__main__":
    unittest.main()
