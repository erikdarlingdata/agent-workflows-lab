"""Test of the wiring file engines/n8n/workflows/morning-check.json, read as data. n8n is not started.

    python engines/n8n/tests/test_morning_check_workflow.py

The wiring holds no logic, so what can go wrong in it is a missing branch or a missing credential. These tests read the
export and check those.
"""
import json
import re
import shutil
import subprocess
import sys
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parents[3]
sys.path.insert(0, str(Path(__file__).resolve().parent))
import n8n_offline  # noqa: E402  (the approval wait run offline, SizeRefusedCheck)
sys.path.insert(0, str(ROOT / "engines" / "morning-check"))
import approval_decide  # noqa: E402  (the decide step: where it reads the settings file of the fix test)
import fix_test  # noqa: E402  (approval_decide put components/fix-test on the path)
import approval_gate  # noqa: E402  (the component that reads the token of an answer, on the same path)
sys.path.insert(0, str(ROOT / "engines" / "morning-check" / "tests"))
import clock_behind  # noqa: E402  (the real decide step with its clock behind the engine's, #576)
WORKFLOW = json.loads((ROOT / "engines" / "n8n" / "workflows" / "morning-check.json").read_bytes().decode("utf-8"))
STEPS = {s["name"] for s in json.loads((ROOT / "engines" / "step-runner" / "steps.json").read_text(encoding="utf-8"))["steps"]}
NODES = {n["name"]: n for n in WORKFLOW["nodes"]}
RUNNER_URL = "http://host.docker.internal:5199/steps/"
TRIGGER = "Every day at 07:00 UTC"
CONFIG = json.loads((ROOT / "engines" / "morning-check" / "config.json").read_text(encoding="utf-8"))
# each loop of the workflow, and the steps that run once for each item of each
LOOPS = {
    "Loop over collectors": {"Read schedules", "Read collection log", "Log record"},
    "Loop over servers": {"Map to gate input", "Gate", "Gate result", "Gate passed?", "Read blocking", "Read deadlocks",
                          "Read Query Store", "Read server config", "Read Query Store health", "Server record",
                          "Server record, gate stopped"},
    "Loop over findings": {"Investigate", "Check input", "Number check possible?", "Number check", "Record, checked",
                           "Record, not checked"},
    "Loop over variants inputs": {"Query variants", "Query variants check", "Variants check record"},
    "Loop over approved": {"Fix test", "Fix test record"},
}
# the calls that are made once for the whole run, so that they sit outside every loop
ONCE = {"Run window", "Start run", "List servers", "Build findings", "Variants input", "Build approvals", "Finding history",
        "Write report", "Finish run", "Finish run, failed", "Check resume", "Decide", "Write fix results"}


LIMITS = {s["name"]: s["timeout_seconds"] for s in json.loads((ROOT / "engines" / "step-runner" / "steps.json").read_text(encoding="utf-8"))["steps"]}


def too_short(nodes, limits):
    """The names of the HTTP steps whose wait in n8n (options.timeout, in ms) is not longer than the limit of the runner for
    the step they call (timeout_seconds in steps.json). A step with no wait set counts as too short, because n8n has no
    wait of its own that a reader can see here."""
    return [n["name"] for n in nodes if n["type"] == "n8n-nodes-base.httpRequest"
            and n["parameters"].get("options", {}).get("timeout", 0) <= limits[n["parameters"]["url"][len(RUNNER_URL):]] * 1000]


def targets(name, output):
    return [c["node"] for c in WORKFLOW["connections"].get(name, {}).get("main", [[], []])[output]]


INPUT_PREFIX = "={{ JSON.stringify({ "
INPUT_SUFFIX = " }) }}"
# The key parser reads quotes but not a JavaScript comment or a template literal, so an apostrophe in a comment, or a quote inside a
# template, could hide a second key from it (issue 166). A body that holds one of these marks is not read at all, and its case fails.
UNREAD_MARKS = ("/*", "//", "`")


def unread_marks(body):
    """The marks above, and a / outside a quoted string (issue 175, field-2's plant O2): a regular expression such as /'/ is read as a quote
    by the key parser, so two of them could hide a second key between them. A / inside a string (a path) is read as it is."""
    marks, quote, i = [m for m in UNREAD_MARKS if m in body], None, 0
    while i < len(body) and not marks:
        if quote:
            if body[i] == "\\":
                i += 1
            elif body[i] == quote:
                quote = None
        elif body[i] in "'" + '"':
            quote = body[i]
        elif body[i] == "/":
            marks.append("a / outside a string")
        i += 1
    return marks


def body_fields(body):
    """The top-level elements of a body written as `={{ JSON.stringify({ ... }) }}` (or an input `={{ { ... } }}`), in order, as (key, value text). A spread
    is ("...", text) and an element that is neither is (None, text). None when the body is not one object, or holds a comment or a
    template literal (`unread_marks`). A key written twice is listed twice, because JavaScript lets the last one win and a pin by
    substring or by prefix cannot see it."""
    if unread_marks(body):
        return None
    for prefix, suffix in ((INPUT_PREFIX, INPUT_SUFFIX), ("={{ { ", " } }}")):
        if body.startswith(prefix) and body.endswith(suffix):
            text = body[len(prefix):-len(suffix)]
            break
    else:
        return None
    parts, depth, quote, start, i = [], 0, None, 0, 0
    while i < len(text):
        ch = text[i]
        if quote:
            if ch == "\\":
                i += 1
            elif ch == quote:
                quote = None
        elif ch in "'\"`":
            quote = ch
        elif ch in "([{":
            depth += 1
        elif ch in ")]}":
            depth -= 1
        elif ch == "," and depth == 0:
            parts.append(text[start:i].strip())
            start = i + 1
        i += 1
    parts.append(text[start:].strip())
    fields = []
    for part in parts:
        m = re.match(r"(\w+): (.*)\Z", part, re.S)
        fields.append((m.group(1), m.group(2)) if m else ("...", part) if part.startswith("...") else (None, part))
    return fields


def fields_problems(name, body, expected=None):
    """What is wrong with the body of a call that sends one object: a key twice, a spread (which can replace any key), an element
    that is not `key: value`. With `expected` (key to value text), also any key that is missing, extra or not the expected text."""
    marks = unread_marks(body)
    if marks:
        return [f"{name} holds {' and '.join(marks)}, which the key parser does not read, so a key could hide in it"]
    fields = body_fields(body)
    if fields is None:
        return [f"{name} does not send one object"]
    keys = [k for k, _ in fields]
    problems = [f"{name} writes {k} more than once, and the last one wins" for k in sorted({k for k in keys if k not in (None, "...") and keys.count(k) > 1})]
    if "..." in keys:
        problems.append(f"{name} spreads an object into its body, which can replace any key")
    if None in keys:
        problems.append(f"{name} has an element that is not key: value")
    if expected is not None:
        got = dict(fields)
        if set(got) != set(expected):
            problems.append(f"{name} sends the keys {sorted(k for k in got if k)} and not {sorted(expected)}")
        problems += [f"{name} sends {k} as {got[k]}" for k in sorted(expected) if got.get(k, expected[k]) != expected[k]]
    return problems


def field_of(body, key):
    """The one value of `key` in a body. A key that is missing or written twice fails the test that asked."""
    values = [v for k, v in (body_fields(body) or []) if k == key]
    assert len(values) == 1, (key, len(values))
    return values[0]


# The Set steps on the way from list_servers to the server record of build_findings, and how each takes display_name.
DISPLAY_NAME = {
    "Server rows": "={{ $json.display_name }}",
    "Log record": "={{ $('Loop over collectors').item.json.display_name }}",
    "Server record": "={{ $('Loop over servers').item.json.display_name }}",
    "Server record, gate stopped": "={{ $('Loop over servers').item.json.display_name }}",
}
DISPLAY_NAME_CODE = "display_name: r.display_name"


def display_name_dropped(nodes):
    """The names of the steps on the way from list_servers to the server record that drop display_name. Lite names a
    server in get_server_config and get_query_store_health by its display name, so without it every control answer of a
    server with its own display name reads as an answer for another server (#45)."""
    by_name = {n["name"]: n for n in nodes}
    dropped = []
    for name, value in DISPLAY_NAME.items():
        rows = by_name[name]["parameters"]["assignments"]["assignments"]
        if [(a["value"], a["type"]) for a in rows if a["name"] == "display_name"] != [(value, "string")]:
            dropped.append(name)
    if by_name["One row per collector"]["parameters"].get("include") != "allOtherFields":
        dropped.append("One row per collector")
    if DISPLAY_NAME_CODE not in by_name["Group reads by server"]["parameters"]["jsCode"]:
        dropped.append("Group reads by server")
    return dropped


# The two steps that end a pass of the loop over servers, and the one source of both names of the server in each.
SERVER_RECORDS = ("Server record", "Server record, gate stopped")
LOOP_ITEM = "$('Loop over servers').item.json"


def source_of(value, field):
    """The source of a field expression `={{ <source>.<field> }}`, or None when the expression has another shape."""
    found = re.fullmatch(r"=\{\{ (.+)\." + re.escape(field) + r" \}\}", value) if isinstance(value, str) else None
    return found.group(1) if found else None


def names_off_the_loop_item(nodes):
    """The names of the server records whose `server` and `display_name` do not both come from the item of the loop over
    servers. same_server takes either name, so two names from two sources could be of two servers, and an answer for one
    server would pass as the answer for the other (field-1, finding 2 on #53)."""
    by_name = {n["name"]: n for n in nodes}
    wrong = []
    for name in SERVER_RECORDS:
        rows = {a["name"]: a["value"] for a in by_name[name]["parameters"]["assignments"]["assignments"]}
        if {source_of(rows.get(field), field) for field in ("server", "display_name")} != {LOOP_ITEM}:
            wrong.append(name)
    return wrong


def zero_item_path_broken(nodes):
    """The names of the nodes that the claim "a night with no finding cannot reach All investigations" rests on, when one of
    them is not as the claim needs. "Findings" splits out output.findings, so no finding means no item and the Aggregate never
    runs. "All investigations" collects the items into `investigations`, the field that "Investigations list" reads. "No
    investigations" is the only other source of that field, and it gives an empty list (#64)."""
    by_name = {n["name"]: n for n in nodes}
    broken = []
    if by_name["Findings"]["parameters"].get("fieldToSplitOut") != "output.findings":
        broken.append("Findings")
    p = by_name["All investigations"]["parameters"]
    if (p.get("aggregate"), p.get("destinationFieldName")) != ("aggregateAllItemData", "investigations"):
        broken.append("All investigations")
    rows = by_name["No investigations"]["parameters"]["assignments"]["assignments"]
    if [(a["name"], a["type"], a["value"]) for a in rows] != [("investigations", "array", "={{ [] }}")]:
        broken.append("No investigations")
    return broken


class RunnerCalls(unittest.TestCase):
    def runner_steps(self):
        return [n for n in WORKFLOW["nodes"] if n["type"] == "n8n-nodes-base.httpRequest"]

    def test_the_workflow_calls_the_runner_steps_and_each_one_exists_in_steps_json(self):
        steps = self.runner_steps()
        self.assertGreaterEqual(len(steps), 9)
        for n in steps:
            with self.subTest(step=n["name"]):
                url = n["parameters"]["url"]
                self.assertTrue(url.startswith(RUNNER_URL), url)
                self.assertIn(url[len(RUNNER_URL):], STEPS)

    def test_n8n_waits_longer_than_the_runner_does_for_every_step(self):
        # n8n that gives up first leaves the step running: "Write report" would go to "Finish run, failed" while the step
        # still writes the report and ends its claim as finished, so the ledger and the disk would disagree (#39).
        self.assertEqual(too_short(WORKFLOW["nodes"], LIMITS), [])

    def test_the_timeout_check_finds_a_wait_that_is_not_longer_than_the_limit_of_the_runner(self):
        # a planted defect for the rule above: each step in turn with a wait of exactly its limit, and with no wait set
        for victim in (n for n in WORKFLOW["nodes"] if n["type"] == "n8n-nodes-base.httpRequest"):
            limit = LIMITS[victim["parameters"]["url"][len(RUNNER_URL):]]
            for wait in (limit * 1000, None):
                options = {k: v for k, v in victim["parameters"]["options"].items() if k != "timeout"}
                if wait is not None:
                    options["timeout"] = wait
                planted = [dict(n, parameters=dict(n["parameters"], options=options)) if n is victim else n for n in WORKFLOW["nodes"]]
                with self.subTest(step=victim["name"], wait=wait):
                    self.assertEqual(too_short(planted, LIMITS), [victim["name"]])

    def test_every_runner_call_sends_the_runner_key_from_the_header_auth_credential(self):
        for n in self.runner_steps():
            with self.subTest(step=n["name"]):
                p = n["parameters"]
                self.assertEqual((p.get("authentication"), p.get("genericAuthType")), ("genericCredentialType", "httpHeaderAuth"))
                self.assertEqual(n["credentials"], {"httpHeaderAuth": {"id": "stepRunnerKey0001", "name": "Step runner key"}})

    def test_a_refusal_or_a_stopped_runner_is_an_answer_to_read_and_not_a_stop_of_the_workflow(self):
        for n in self.runner_steps():
            with self.subTest(step=n["name"]):
                self.assertEqual(n.get("onError"), "continueRegularOutput")
                self.assertIs(n["parameters"]["options"]["response"]["response"]["neverError"], True)

    def test_the_window_comes_from_the_run_window_step_and_a_refusal_of_it_stops_the_run(self):
        for trigger, kind in ((TRIGGER, "Trigger, schedule"), ("Run by webhook", "Trigger, webhook")):
            self.assertEqual(targets(trigger, 0), [kind])
            self.assertEqual(targets(kind, 0), ["Run window"])
        self.assertEqual(targets("Run window", 0), ["Window set?"])
        self.assertEqual(targets("Window set?", 0), ["Settings"])
        self.assertEqual(targets("Settings", 0), ["Start run"])
        self.assertEqual(NODES[targets("Window set?", 1)[0]]["type"], "n8n-nodes-base.stopAndError")
        settings = {a["name"]: a["value"] for a in NODES["Settings"]["parameters"]["assignments"]["assignments"]}
        for field in ("window_end", "window_hours", "run_key"):
            self.assertIn("$json.output." + field, settings[field])

    def test_the_collectors_come_from_run_window_and_settings_holds_no_second_list(self):
        settings = {a["name"]: a["value"] for a in NODES["Settings"]["parameters"]["assignments"]["assignments"]}
        self.assertEqual(settings["collectors"], "={{ $json.output.expected_collectors }}")
        for collector in CONFIG["expected_collectors"]:
            self.assertNotIn(collector, json.dumps(NODES["Settings"]["parameters"]))

    def test_the_node_that_feeds_the_server_loop_takes_the_collectors_from_settings(self):
        # Field-1, finding 1: the list is used here, so a fixed list in this node reads fewer collectors with Settings still right.
        rows = {a["name"]: a["value"] for a in NODES["Server rows"]["parameters"]["assignments"]["assignments"]}
        self.assertEqual(rows["collectors"], "={{ $('Settings').first().json.collectors }}")

    def test_each_gate_result_is_the_gate_of_its_own_server_in_the_same_pass_of_the_loop(self):
        # The README says each gate output is paired with its server by name. A gate output names no server, so the
        # pairing is the loop item of this pass, and the gate is the output of the call that came just before.
        result = {a["name"]: a["value"] for a in NODES["Gate result"]["parameters"]["assignments"]["assignments"]}
        self.assertEqual(result["server"], "={{ $('Loop over servers').item.json.server }}")
        self.assertEqual(result["gate"], "={{ $json.output ?? $json }}")
        feeding = [name for name, c in WORKFLOW["connections"].items() for outputs in c.get("main", []) for t in outputs
                   if t["node"] == "Gate result"]
        self.assertEqual(feeding, ["Gate"])

    def test_the_report_is_written_for_the_window_that_was_read(self):
        body = NODES["Write report"]["parameters"]["jsonBody"]
        self.assertEqual(field_of(body, "window_end"), "$('Settings').first().json.window_end")
        # with the hours too, the heading of the report shows where the window starts
        self.assertEqual(field_of(body, "window_hours"), "$('Settings').first().json.window_hours")

    def test_build_findings_gets_the_window_that_was_read_and_checks_the_gate_outputs_against_it(self):
        # field-2, new finding 2: without the window, build_findings answers precondition, or checks against a fixed 24 hours,
        # and every category of every server is "could not check" each night
        body = NODES["Build findings"]["parameters"]["jsonBody"]
        self.assertEqual(field_of(body, "window_end"), "$('Settings').first().json.window_end")
        self.assertEqual(field_of(body, "window_hours"), "$('Settings').first().json.window_hours")


class ControlReads(unittest.TestCase):
    """The control reads of clean-result-control: each server that passed the gate also gets get_server_config and
    get_query_store_health, and Build findings gets them with the paged collection logs. The wiring holds no logic."""

    def test_the_two_control_reads_follow_the_three_reads_and_come_before_the_server_record(self):
        self.assertEqual(targets("Read Query Store", 0), ["Read server config"])
        self.assertEqual(targets("Read server config", 0), ["Read Query Store health"])
        self.assertEqual(targets("Read Query Store health", 0), ["Server record"])

    def test_each_control_read_asks_lite_for_the_server_of_this_pass_of_the_loop(self):
        for name, tool in (("Read server config", "get_server_config"), ("Read Query Store health", "get_query_store_health")):
            with self.subTest(step=name):
                p = NODES[name]["parameters"]
                self.assertEqual(p["tool"]["value"], tool)
                self.assertEqual(p["jsonInput"], "={{ { server_name: $('Loop over servers').item.json.server } }}")
                self.assertEqual(NODES[name].get("onError"), "continueRegularOutput")
                self.assertEqual(NODES[name]["credentials"], {"httpBearerAuth": {"id": "liteMcpToken0001", "name": "Lite MCP token"}})

    def test_the_server_record_carries_the_control_reads_and_the_collection_logs_as_they_are(self):
        record = {a["name"]: a["value"] for a in NODES["Server record"]["parameters"]["assignments"]["assignments"]}
        self.assertEqual(record["collection_logs"], "={{ $('Loop over servers').item.json.collection_logs }}")
        self.assertEqual(record["server_config"], "={{ $('Read server config').item.json }}")
        self.assertEqual(record["query_store_health"], "={{ $('Read Query Store health').item.json }}")

    def test_the_server_record_carries_the_display_name_of_list_servers_next_to_the_server_name(self):
        rows = {a["name"]: a["value"] for a in NODES["Server rows"]["parameters"]["assignments"]["assignments"]}
        self.assertEqual((rows["server"], rows["display_name"]), ("={{ $json.server_name }}", "={{ $json.display_name }}"))
        self.assertEqual(display_name_dropped(WORKFLOW["nodes"]), [])

    def test_the_display_name_check_finds_a_step_that_drops_it(self):
        # a planted defect for the rule above: each step on the way drops display_name in turn
        for victim in [n for n in WORKFLOW["nodes"] if n["name"] in set(DISPLAY_NAME) | {"One row per collector", "Group reads by server"}]:
            p = victim["parameters"]
            if victim["name"] in DISPLAY_NAME:
                rows = [a for a in p["assignments"]["assignments"] if a["name"] != "display_name"]
                p = dict(p, assignments=dict(p["assignments"], assignments=rows))
            elif victim["name"] == "One row per collector":
                p = dict(p, include="noOtherFields")
            else:
                p = dict(p, jsCode=p["jsCode"].replace(DISPLAY_NAME_CODE + ", ", ""))
            planted = [dict(n, parameters=p) if n is victim else n for n in WORKFLOW["nodes"]]
            with self.subTest(step=victim["name"]):
                self.assertEqual(display_name_dropped(planted), [victim["name"]])

    def test_both_server_records_take_the_server_and_the_display_name_from_the_loop_item_of_the_pass(self):
        # as "Gate result" takes server, so that both names are of the server of this pass
        self.assertEqual(names_off_the_loop_item(WORKFLOW["nodes"]), [])

    def test_the_one_source_check_finds_a_record_that_takes_a_name_from_another_source(self):
        # a planted defect for the rule above: each name of each record in turn from $json, as "Server record, gate
        # stopped" took server on main
        for victim in (NODES[name] for name in SERVER_RECORDS):
            for field in ("server", "display_name"):
                p = victim["parameters"]
                rows = [dict(a, value="={{ $json.%s }}" % field) if a["name"] == field else a for a in p["assignments"]["assignments"]]
                p = dict(p, assignments=dict(p["assignments"], assignments=rows))
                planted = [dict(n, parameters=p) if n is victim else n for n in WORKFLOW["nodes"]]
                with self.subTest(step=victim["name"], field=field):
                    self.assertEqual(names_off_the_loop_item(planted), [victim["name"]])

    def test_the_existing_nodes_keep_their_names_and_positions(self):
        # Another change edits the same workflow, so the control reads are added next to the others and nothing moves.
        self.assertEqual(NODES["Read Query Store"]["position"], [4320, -240])
        self.assertEqual(NODES["Server record"]["position"], [4560, -240])
        self.assertEqual(NODES["Build findings"]["position"], [5040, 0])


class TimeZone(unittest.TestCase):
    """The window ends at window_end_hour_utc. A trigger in the zone of the container would run at 07:00 local time,
    and for a reader east of UTC+1 that is a day after the window that ended at 06:00 UTC."""

    def test_the_workflow_runs_in_utc_whatever_the_zone_of_the_container_is(self):
        self.assertEqual(WORKFLOW["settings"].get("timezone"), "UTC")

    def test_the_trigger_says_07_00_utc_and_runs_at_a_fixed_hour_after_the_window_end(self):
        cron = NODES[TRIGGER]["parameters"]["rule"]["interval"][0]["expression"]
        minute, hour, *rest = cron.split()
        self.assertEqual((minute, rest), ("0", ["*", "*", "*"]))
        self.assertGreater(int(hour), CONFIG["window_end_hour_utc"])
        self.assertEqual(TRIGGER, "Every day at %02d:00 UTC" % int(hour))

    def test_the_trigger_fires_at_the_time_the_ledger_is_told_the_run_was_scheduled_for(self):
        # The alarm reads scheduled_for against its own daily_at. A trigger at another time, or in another zone, would be
        # a run that the alarm calls unmatched, on a morning that nothing is wrong.
        minute, hour, *_ = NODES[TRIGGER]["parameters"]["rule"]["interval"][0]["expression"].split()
        self.assertEqual("%02d:%02d" % (int(hour), int(minute)), CONFIG["schedule_at_utc"])
        self.assertEqual(WORKFLOW["settings"].get("timezone"), "UTC")


def body_of(name):
    return NODES[name]["parameters"]["jsonBody"]


# #418: the night ends as succeeded only when the report write says its list of findings was complete. An answer without the field counts
# as incomplete, the rule of the history's `complete` and the README. "Report path" keeps no other field of the write, so the value is
# read from "Write report" itself. The expression holds no logic beyond that one comparison.
FINISH_STATUS = "$('Write report').first().json.output?.findings_complete === true ? 'succeeded' : 'incomplete'"


class Ledger(unittest.TestCase):
    """The run ledger calls. The wiring only sends fields and branches on continue, and ledger_step.py holds the logic."""

    def test_the_trigger_kind_is_a_constant_for_each_trigger_and_the_webhook_keeps_its_body(self):
        for name, kind in (("Trigger, schedule", "schedule"), ("Trigger, webhook", "webhook")):
            with self.subTest(step=name):
                p = NODES[name]["parameters"]
                self.assertEqual([(a["name"], a["value"]) for a in p["assignments"]["assignments"]], [("trigger", kind)])
                self.assertIs(p["includeOtherFields"], True)

    def test_run_window_gets_the_trigger_the_execution_id_and_the_rerun_of_the_webhook(self):
        body = body_of("Run window")
        for key, value in (("trigger", "$json.trigger"), ("execution_id", "String($execution.id)"), ("rerun", "$json.body?.rerun ?? null")):
            self.assertEqual(field_of(body, key), value)

    def test_the_run_is_started_before_any_server_is_read_and_a_refusal_stops_it(self):
        self.assertEqual(targets("Settings", 0), ["Start run"])
        self.assertEqual(targets("Start run", 0), ["Run started?"])
        self.assertEqual(targets("Run started?", 0), ["List servers"])
        self.assertEqual(NODES[targets("Run started?", 1)[0]]["type"], "n8n-nodes-base.stopAndError")
        body = body_of("Start run")
        self.assertEqual(field_of(body, "call"), "'start_run'")
        self.assertEqual(field_of(body, "run_key"), "$json.ledger_run_key")
        self.assertEqual(field_of(body, "scheduled_for"), "$('Run window').first().json.output.scheduled_for")
        self.assertEqual(field_of(body, "started_by"), "$('Run window').first().json.output.started_by")

    def test_the_ledger_run_key_is_the_one_run_window_made_and_never_the_window_key(self):
        settings = {a["name"]: a["value"] for a in NODES["Settings"]["parameters"]["assignments"]["assignments"]}
        self.assertEqual(settings["ledger_run_key"], "={{ $json.output.ledger_run_key }}")
        for step in ("Finish run", "Finish run, failed"):
            self.assertEqual(field_of(body_of(step), "run_key"), "$('Settings').first().json.ledger_run_key")

    def test_the_report_write_goes_through_the_ledger_with_the_rerun_of_the_webhook(self):
        self.assertTrue(NODES["Write report"]["parameters"]["url"].endswith("/morning-check-write-report-with-ledger"))
        body = body_of("Write report")
        self.assertEqual(field_of(body, "ledger_run_key"), "$('Settings').first().json.ledger_run_key")
        self.assertEqual(field_of(body, "rerun"), "$('Run window').first().json.output.rerun ?? null")

    def test_a_good_report_ends_the_run_as_succeeded_and_the_stop_ends_it_as_failed(self):
        self.assertEqual(targets("Report path", 0), ["Finish run"])
        self.assertEqual(field_of(body_of("Finish run"), "run_status"), FINISH_STATUS)
        self.assertEqual(targets("Finish run", 0), ["Run finished?"])
        self.assertEqual(NODES[targets("Run finished?", 1)[0]]["type"], "n8n-nodes-base.stopAndError")
        self.assertEqual(targets("Report written?", 1), ["Finish run, failed"])
        self.assertEqual(field_of(body_of("Finish run, failed"), "run_status"), "'failed'")
        self.assertEqual(targets("Finish run, failed", 0), ["Report not written"])

    def test_the_stop_after_the_report_says_what_the_write_answered_and_not_what_the_finish_call_answered(self):
        message = NODES["Report not written"]["parameters"]["errorMessage"]
        self.assertIn("$('Write report').first().json.output?.messages", message)
        self.assertNotIn("$json", message)

    def test_every_stop_after_the_run_started_goes_through_a_finish_that_says_failed_except_the_ones_that_ended_it_already(self):
        stops = [name for name, n in NODES.items() if n["type"] == "n8n-nodes-base.stopAndError"]
        # run window failed: no run yet. ledger start failed: the ledger did not start it. run not finished: the finish call
        # itself is what failed, and a second one would fail the same way. The run stays running for the alarm. fixes not written: the
        # run was finished as succeeded before the wait, so the stop only fails the n8n run, and a second finish would be refused.
        self.assertEqual(sorted(stops), sorted(["Run window failed", "Ledger start failed", "Report not written", "Run not finished", "Fixes not written"]))
        feeders = [name for name, c in WORKFLOW["connections"].items() for out in c["main"] for t in out if t["node"] == "Report not written"]
        self.assertEqual(feeders, ["Finish run, failed"])
        feeders = [name for name, c in WORKFLOW["connections"].items() for out in c["main"] for t in out if t["node"] == "Fixes not written"]
        self.assertEqual(feeders, ["Fixes written?"])


class FindingHistory(unittest.TestCase):
    """The finding history call sits between the investigations and the report. The wiring only sends fields and passes the
    answer on, and finding_history_step.py holds the mapping."""

    def test_both_ways_to_the_report_go_through_the_investigations_list_and_the_finding_history_and_it_feeds_write_report(self):
        # "Investigations list" always runs, so no expression has to guess which of the two nodes ran
        self.assertEqual(targets("All investigations", 0), ["Investigations list"])
        self.assertEqual(targets("No investigations", 0), ["Investigations list"])
        # The approval branch sits between the list and the history (A5b), so the list feeds "Variants input" and the history
        # is fed by "Build approvals", which both ways through the branch reach.
        self.assertEqual(targets("Investigations list", 0), ["Variants input"])
        self.assertEqual(targets("Build approvals", 0), ["Finding history"])
        self.assertEqual(targets("Finding history", 0), ["Write report"])
        feeding_list = sorted(name for name, c in WORKFLOW["connections"].items() for out in c["main"] for t in out
                              if t["node"] == "Investigations list")
        self.assertEqual(feeding_list, ["All investigations", "No investigations"])
        feeding_history = sorted(name for name, c in WORKFLOW["connections"].items() for out in c["main"] for t in out
                                 if t["node"] == "Finding history")
        self.assertEqual(feeding_history, ["Build approvals"])
        feeding = sorted(name for name, c in WORKFLOW["connections"].items() for out in c["main"] for t in out
                         if t["node"] == "Write report")
        self.assertEqual(feeding, ["Finding history"])

    def test_the_investigations_list_is_a_set_node_with_one_array_field_and_nothing_else(self):
        n = NODES["Investigations list"]
        self.assertEqual(n["type"], "n8n-nodes-base.set")
        self.assertEqual(n["typeVersion"], NODES["No investigations"]["typeVersion"])
        self.assertEqual(n["parameters"]["includeOtherFields"], False)
        fields = n["parameters"]["assignments"]["assignments"]
        self.assertEqual([(f["name"], f["type"], f["value"]) for f in fields], [("investigations", "array", "={{ $json.investigations }}")])
        self.assertEqual(len(WORKFLOW["connections"]["Investigations list"]["main"]), 1)

    def test_the_nodes_that_the_zero_item_path_rests_on_are_as_the_investigations_list_needs(self):
        self.assertEqual(zero_item_path_broken(WORKFLOW["nodes"]), [])

    def test_the_zero_item_check_finds_each_node_that_is_changed(self):
        # planted defects for the rule above: the Aggregate field renamed, Split Out reading another field, and "No investigations"
        # giving a list with one empty object
        def planted(name, parameters):
            return [dict(n, parameters=parameters) if n["name"] == name else n for n in WORKFLOW["nodes"]]

        def with_value(value):
            p = NODES["No investigations"]["parameters"]
            row = dict(p["assignments"]["assignments"][0], value=value)
            return dict(p, assignments=dict(p["assignments"], assignments=[row]))
        cases = [
            ("All investigations", dict(NODES["All investigations"]["parameters"], destinationFieldName="items")),
            ("Findings", dict(NODES["Findings"]["parameters"], fieldToSplitOut="output.finding")),
            ("No investigations", with_value("={{ [{}] }}")),
        ]
        for name, parameters in cases:
            with self.subTest(node=name):
                self.assertEqual(zero_item_path_broken(planted(name, parameters)), [name])

    def test_the_node_calls_the_history_step_and_there_is_no_if_on_its_result(self):
        self.assertTrue(NODES["Finding history"]["parameters"]["url"].endswith("/morning-check-finding-history"))
        self.assertEqual(NODES["Finding history"]["type"], "n8n-nodes-base.httpRequest")
        # a failed history never stops the report, so nothing branches on the answer of the step
        self.assertEqual(len(WORKFLOW["connections"]["Finding history"]["main"]), 1)
        self.assertEqual(len(WORKFLOW["connections"]["Finding history"]["main"][0]), 1)

    def test_the_node_sends_the_window_the_servers_the_build_and_the_investigations(self):
        body = body_of("Finding history")
        self.assertEqual(fields_problems("Finding history", body, {
            "window_end": "$('Settings').first().json.window_end",
            "servers": "$('All servers').first().json.servers.map((s) => ({ server: s.server, gate: s.gate }))",
            "build": "$('Build findings').first().json",
            "investigations": "$('Investigations list').first().json.investigations"}), [])
        self.assertNotIn("$json.investigations", body.replace("$('Investigations list').first().json.investigations", ""))

    def test_write_report_passes_the_answer_of_the_node_as_history_and_reads_the_investigations_of_the_list_node_with_no_condition(self):
        # The node's answer replaces the item, so $json.investigations is no longer there. "Investigations list" runs on
        # every night, so the read is a plain field and no condition of "Any finding?" is copied here.
        body = body_of("Write report")
        self.assertEqual(field_of(body, "history"), "$('Finding history').first().json")
        self.assertEqual(field_of(body, "investigations"), "$('Investigations list').first().json.investigations")
        self.assertNotIn("$json.investigations", body.replace("$('Investigations list').first().json.investigations", ""))
        for condition in ("?", "===", "!==", "&&", "||", "All investigations", "No investigations"):
            self.assertNotIn(condition, body.replace("output?.", "").replace("rerun ?? null", ""), condition)

    def test_the_wait_of_n8n_for_the_node_is_longer_than_the_limit_of_the_runner_for_the_step(self):
        self.assertGreater(NODES["Finding history"]["parameters"]["options"]["timeout"], LIMITS["morning-check-finding-history"] * 1000)

    def test_the_node_has_the_runner_key_and_an_answer_to_read_on_a_refusal(self):
        n = NODES["Finding history"]
        self.assertEqual(n["credentials"], {"httpHeaderAuth": {"id": "stepRunnerKey0001", "name": "Step runner key"}})
        self.assertEqual(n.get("onError"), "continueRegularOutput")

    def test_the_nodes_around_it_keep_their_positions(self):
        self.assertEqual(NODES["All investigations"]["position"], [6000, 0])
        self.assertEqual(NODES["Investigations list"]["position"], [6300, 0])
        self.assertEqual(NODES["Write report"]["position"], [7200, 0])
        self.assertEqual(NODES["Finding history"]["position"], [6600, 0])


# The approval branch up to the report (A5b, part 1). Each case below is a function of a workflow that gives the problems it
# finds, so the same function runs on the real export (and gives none) and on a copy with one planted defect (and gives some).
LOOP_V = "Loop over variants inputs"
PER_PASS = {"Query variants", "Query variants check", "Variants check record"}


def nodes_of(wf):
    return {n["name"]: n for n in wf["nodes"]}


def out_of(wf, name, output=0):
    outs = wf["connections"].get(name, {}).get("main", [])
    return [c["node"] for c in outs[output]] if output < len(outs) else []


def fed_by(wf, name):
    return sorted(src for src, c in wf["connections"].items() for out in c["main"] for t in out if t["node"] == name)


def body_in(wf, name):
    return nodes_of(wf)[name]["parameters"]["jsonBody"]


def rows_in(wf, name):
    return {a["name"]: (a["value"], a["type"]) for a in nodes_of(wf)[name]["parameters"]["assignments"]["assignments"]}


def loop_problems(wf):
    """The two per-item calls and the record that pairs them sit inside a loop of batch size 1, the runner answers 429 to a
    second call at the same time, and nothing else enters them but the loop."""
    problems, n = [], nodes_of(wf)
    if n[LOOP_V]["type"] != "n8n-nodes-base.splitInBatches" or n[LOOP_V]["parameters"].get("batchSize") != 1:
        problems.append("the loop is not a Loop Over Items of batch size 1")
    inside, todo, returns = set(), out_of(wf, LOOP_V, 1), False
    while todo:
        name = todo.pop()
        if name == LOOP_V:
            returns = True
        elif name not in inside:
            inside.add(name)
            todo += out_of(wf, name)
    if inside != PER_PASS:
        problems.append(f"the steps of a pass are {sorted(inside)}")
    if not returns:
        problems.append("no step goes back to the loop")
    if out_of(wf, LOOP_V, 0) != ["All variants checks"]:
        problems.append("the done output of the loop does not go to the collection of the checks")
    for name in PER_PASS:
        feeders = set(fed_by(wf, name)) - PER_PASS
        if feeders != ({LOOP_V} if name == "Query variants" else set()):
            problems.append(f"{name} is entered by {sorted(feeders)}")
    return problems


def agent_problems(wf):
    """The agent step gets only the one variants_inputs item of its pass: the item of the loop, with no other field."""
    problems = []
    if body_in(wf, "Query variants") != "={{ JSON.stringify($json) }}":
        problems.append("Query variants does not send the item of its pass and nothing else")
    if out_of(wf, LOOP_V, 1) != ["Query variants"]:
        problems.append("Query variants is not the first step of a pass")
    if nodes_of(wf)["Each variants input"]["parameters"] != {"fieldToSplitOut": "output.variants_inputs", "include": "noOtherFields", "options": {}}:
        problems.append("the loop is not fed with the items of variants_inputs alone")
    return problems


CHECK_BODY = "={{ JSON.stringify({ input: $('Loop over variants inputs').item.json, output: $json.output ?? $json }) }}"
RECORD_ROWS = {"finding_id": ("={{ $('Loop over variants inputs').item.json.finding_id }}", "string"),
               "check": ("={{ $json.output ?? $json }}", "object")}
CHECKS_ROW = {"variants_checks": ("={{ Object.fromEntries(($json.variants_records ?? []).map((r) => [r.finding_id, r.check])) }}", "object")}


def pairing_problems(wf):
    """Each check is the check of the finding of its own pass: its input is the item of the pass, its record names the
    finding of the pass the way "Gate result" names its server, and the checks are keyed by that finding id."""
    problems, n = [], nodes_of(wf)
    if body_in(wf, "Query variants check") != CHECK_BODY:
        problems.append("the check does not get the item of its pass and what the agent step wrote")
    if rows_in(wf, "Variants check record") != RECORD_ROWS:
        problems.append("the record does not pair the check with the finding id of its pass")
    if rows_in(wf, "Variants checks") != CHECKS_ROW:
        problems.append("the checks are not keyed by finding id")
    if (n["All variants checks"]["parameters"].get("aggregate"), n["All variants checks"]["parameters"].get("destinationFieldName")) != \
            ("aggregateAllItemData", "variants_records"):
        problems.append("the records are not collected the way All investigations collects its items")
    return problems


ANY_CONDITION = "={{ $json.output?.continue === true }}"


def any_input_problems(wf):
    """The branch on the answer of "Variants input". Both ways end in "Variants checks" and so in "Build approvals", so the
    report lists the no_request reasons of a night with no input too. The If branches on continue alone, like every other If:
    since PR 142 prepare gives continue true only when variants_inputs holds an item (a Split Out of an empty list gives no item,
    and the branch would end there). A night whose only requests are reused has continue false, takes the false way, and still
    reaches "Build approvals", which rebuilds those requests with the link of this run."""
    problems = []
    n = nodes_of(wf)["Any variants input?"]
    conditions = n["parameters"]["conditions"]["conditions"]
    if len(conditions) != 1 or conditions[0]["leftValue"] != ANY_CONDITION or \
            conditions[0]["operator"] != {"type": "boolean", "operation": "true", "singleValue": True}:
        problems.append("the If does not branch on continue being true alone")
    if out_of(wf, "Any variants input?", 0) != ["Each variants input"] or out_of(wf, "Any variants input?", 1) != ["Variants checks"]:
        problems.append("the branches of the If are not the loop (true) and the checks with no check output (false)")
    if out_of(wf, "Variants input") != ["Any variants input?"]:
        problems.append("something other than the If reads the answer of Variants input")
    if "Build approvals" not in reachable(wf, out_of(wf, "Any variants input?", 1), avoid_nodes={"Each variants input", LOOP_V}):
        problems.append("a night with no variants input (continue false, reused requests only included) does not reach Build approvals")
    return problems


# The whole bodies, parsed by key: each key once, and exactly these keys with exactly these values.
VARIANTS_INPUT = {"build": "$('Build findings').first().json", "investigations": "$('Investigations list').first().json.investigations",
                  "run_key": "$('Settings').first().json.run_key"}
NOW_OF_THE_CALL = "$now.toUTC().toFormat(\"yyyy-MM-dd'T'HH:mm:ss'Z'\")"
BUILD_APPROVALS = {**VARIANTS_INPUT, "variants_checks": "$('Variants checks').first().json.variants_checks",
                   "resume_url": "$execution.resumeUrl", "now": NOW_OF_THE_CALL}
WRITE_REPORT = {
    "window_end": "$('Settings').first().json.window_end", "window_hours": "$('Settings').first().json.window_hours",
    "run_key": "$('Settings').first().json.run_key", "run_at": "$('Settings').first().json.run_at",
    "servers": "$('All servers').first().json.servers.map((s) => ({ server: s.server, gate: s.gate }))",
    "build": "$('Build findings').first().json", "investigations": "$('Investigations list').first().json.investigations",
    "history": "$('Finding history').first().json", "approvals": "$('Build approvals').first().json",
    "ledger_run_key": "$('Settings').first().json.ledger_run_key", "rerun": "$('Run window').first().json.output.rerun ?? null",
}


def build_problems(wf):
    """"Variants input" gets the three inputs of the README, "Build approvals" gets the same three plus the checks, the
    link and the time, and the history is fed by "Build approvals" alone."""
    problems = fields_problems("Variants input", body_in(wf, "Variants input"), VARIANTS_INPUT)
    problems += fields_problems("Build approvals", body_in(wf, "Build approvals"), BUILD_APPROVALS)
    if fed_by(wf, "Variants checks") != ["All variants checks", "Any variants input?"]:
        problems.append("both ways through the branch do not end in Variants checks")
    if out_of(wf, "Variants checks") != ["Build approvals"] or fed_by(wf, "Build approvals") != ["Variants checks"]:
        problems.append("Build approvals does not come right after Variants checks")
    if out_of(wf, "Build approvals") != ["Finding history"] or fed_by(wf, "Finding history") != ["Build approvals"]:
        problems.append("Finding history is not fed by Build approvals alone")
    return problems


def resume_problems(wf):
    """The link of the wait. Part 2 adds the Wait with no webhook suffix, so $execution.resumeUrl is the link that the signer
    posts to. The time carries an offset, as build_approvals asks."""
    fields = dict(body_fields(body_in(wf, "Build approvals")) or [])
    problems = fields_problems("Build approvals", body_in(wf, "Build approvals"))
    if fields.get("resume_url") != "$execution.resumeUrl":
        problems.append("resume_url is not $execution.resumeUrl")
    if fields.get("now") != NOW_OF_THE_CALL:
        problems.append("now is not the time of the call in UTC with an offset")
    return problems


def report_problems(wf):
    problems = fields_problems("Write report", body_in(wf, "Write report"), WRITE_REPORT)
    if dict(body_fields(body_in(wf, "Write report")) or []).get("approvals") != "$('Build approvals').first().json":
        problems.append("Write report does not get approvals from Build approvals as it is")
    return problems


def all_bodies_problems(wf):
    """In every call that sends one object, each key is written once and nothing is spread into it. In JavaScript the last key wins,
    so a second `approvals` after the visible one would hide a refusal of "Build approvals" from the report, and a pin by substring
    or by prefix of the same body would not see it. The two answers to the approver (responseBody) are read the same way."""
    problems = []
    for n in wf["nodes"]:
        for key in ("jsonBody", "jsonInput", "responseBody"):
            text = n["parameters"].get(key)
            if text is not None and (unread_marks(text) or body_fields(text) is not None):
                problems += fields_problems(n["name"], text)
    return problems


def full_text_problems(wf):
    """build_approvals makes no request for a cut query text, so the regression read asks for the whole text."""
    read = nodes_of(wf)["Read Query Store"]["parameters"]
    ok = read["tool"]["value"] == "get_query_store_regressions" and dict(body_fields(read["jsonInput"]) or []).get("full_text") == "true"
    return fields_problems("Read Query Store", read["jsonInput"]) + ([] if ok else ["Read Query Store does not send full_text true"])


def finish_status_problems(wf):
    """#418: Finish run ends the run as succeeded only when the report write answered findings_complete true, and as incomplete otherwise (a missing field included).
    Finish run, failed still ends it as failed."""
    problems = []
    nodes = nodes_of(wf)
    for name, expect in (("Finish run", FINISH_STATUS), ("Finish run, failed", "'failed'")):
        got = [v for k, v in (body_fields(nodes[name]["parameters"]["jsonBody"]) or []) if k == "run_status"]
        if got != [expect]:
            problems.append(f"{name} sends run_status as {got} and not {expect}")
    return problems


CASES = {
    "finish_status": finish_status_problems,
    "loop": loop_problems, "agent": agent_problems, "pairing": pairing_problems, "any_input": any_input_problems,
    "build": build_problems, "resume": resume_problems, "report": report_problems, "full_text": full_text_problems,
    "bodies": all_bodies_problems,
}


def swap(node, key, old, new):
    def planted(wf):
        p = nodes_of(wf)[node]["parameters"]
        assert old in p[key], (node, key, old)
        p[key] = p[key].replace(old, new)
    return planted


def set_parameter(node, key, value):
    def planted(wf):
        nodes_of(wf)[node]["parameters"][key] = value
    return planted


def set_row(node, row, value):
    def planted(wf):
        for a in nodes_of(wf)[node]["parameters"]["assignments"]["assignments"]:
            if a["name"] == row:
                a["value"] = value
                return
        raise AssertionError(row)
    return planted


def drop_row(node, row):
    def planted(wf):
        rows = nodes_of(wf)[node]["parameters"]["assignments"]["assignments"]
        assert any(a["name"] == row for a in rows), row
        rows[:] = [a for a in rows if a["name"] != row]
    return planted


def relink(src, *outputs):
    def planted(wf):
        wf["connections"][src] = {"main": [[{"node": t, "type": "main", "index": 0} for t in out] for out in outputs]}
    return planted


def with_condition(old, new):
    def planted(wf):
        c = nodes_of(wf)["Any variants input?"]["parameters"]["conditions"]["conditions"][0]
        assert old in c["leftValue"], old
        c["leftValue"] = c["leftValue"].replace(old, new)
    return planted


# The planted defects: case name, then (what the plant does, how). Every plant must fail its own case.
PLANTS = {
    "finish_status": [
        ("Finish run always sends succeeded (the defect of #418)", swap("Finish run", "jsonBody", FINISH_STATUS, "'succeeded'")),
        ("Finish run always sends incomplete", swap("Finish run", "jsonBody", FINISH_STATUS, "'incomplete'")),
        ("Finish run reads findings_complete from Report path, which keeps no such field",
         swap("Finish run", "jsonBody", "$('Write report').first().json.output?.findings_complete", "$json.findings_complete")),
        ("Finish run swaps the two statuses", swap("Finish run", "jsonBody", "'succeeded' : 'incomplete'", "'incomplete' : 'succeeded'")),
        ("Finish run ends the run succeeded when the field is missing (the === false form of the first #418 fix)",
         swap("Finish run", "jsonBody", "findings_complete === true ? 'succeeded' : 'incomplete'", "findings_complete === false ? 'incomplete' : 'succeeded'")),
        ("Finish run, failed sends incomplete", swap("Finish run, failed", "jsonBody", "run_status: 'failed'", "run_status: 'incomplete'")),
    ],
    "loop": [
        ("the loop takes two items for each pass", set_parameter(LOOP_V, "batchSize", 2)),
        ("the check runs on the done output of the loop, outside the passes", relink(LOOP_V, ["All variants checks", "Query variants check"], ["Query variants"])),
        ("the record does not go back to the loop", relink("Variants check record", ["All variants checks"])),
        ("the agent step is called once, before the loop", relink("Each variants input", ["Query variants"])),
    ],
    "agent": [
        ("the agent gets every variants input", swap("Query variants", "jsonBody", "JSON.stringify($json)", "JSON.stringify($('Variants input').first().json.output.variants_inputs)")),
        ("the agent gets the whole answer of Variants input, sources included", swap("Query variants", "jsonBody", "JSON.stringify($json)", "JSON.stringify($('Variants input').first().json.output)")),
        ("the agent gets the item and the sources", swap("Query variants", "jsonBody", "JSON.stringify($json)", "JSON.stringify({ ...$json, sources: $('Variants input').first().json.output.sources })")),
    ],
    "pairing": [
        ("the check takes the first input and not the input of its pass", swap("Query variants check", "jsonBody", "$('Loop over variants inputs').item.json", "$('Each variants input').first().json")),
        ("the check gets the answer of the runner and not what the agent wrote", swap("Query variants check", "jsonBody", "output: $json.output ?? $json", "output: $json")),
        ("the record names the finding of the first pass", set_row("Variants check record", "finding_id", "={{ $('Loop over variants inputs').first().json.finding_id }}")),
        ("the record names the finding from the check, which has none", set_row("Variants check record", "finding_id", "={{ $json.finding_id }}")),
        ("the record keeps the whole answer of the runner as the check", set_row("Variants check record", "check", "={{ $json }}")),
        ("the checks are keyed by position", set_row("Variants checks", "variants_checks", "={{ Object.fromEntries(($json.variants_records ?? []).map((r, i) => [i, r.check])) }}")),
        ("the records are collected under another field", set_parameter("All variants checks", "destinationFieldName", "records")),
    ],
    "any_input": [
        ("the If also asks for a list that holds an input, as before PR 142", with_condition("=== true", "=== true && ($json.output?.variants_inputs?.length ?? 0) > 0")),
        ("the If lets a missing continue through", with_condition("=== true", "!== false")),
        ("the If asks for a list that holds an input and not for continue", with_condition("$json.output?.continue === true", "($json.output?.variants_inputs?.length ?? 0) > 0")),
        ("the If reads the status and not continue", with_condition("continue === true", "status === 'ok'")),
        ("the false way ends, so a night with reused requests only never reaches Build approvals", relink("Any variants input?", ["Each variants input"], ["No approval to wait for"])),
        ("the branches are swapped", relink("Any variants input?", ["Variants checks"], ["Each variants input"])),
        ("the false branch goes straight to the history", relink("Any variants input?", ["Each variants input"], ["Finding history"])),
        ("something else reads the answer of Variants input", relink("Variants input", ["Any variants input?", "Variants checks"])),
    ],
    "build": [
        ("Build approvals leaves out the investigations", swap("Build approvals", "jsonBody", "investigations: $('Investigations list').first().json.investigations, ", "")),
        ("Variants input leaves out run_key", swap("Variants input", "jsonBody", ", run_key: $('Settings').first().json.run_key", "")),
        ("Build approvals takes the checks from the answer of Variants input", swap("Build approvals", "jsonBody", "$('Variants checks').first().json.variants_checks", "$('Variants input').first().json.output")),
        ("Variants input sends the settings too", swap("Variants input", "jsonBody", "run_key: $('Settings').first().json.run_key", "run_key: $('Settings').first().json.run_key, settings: $('Settings').first().json")),
        ("Build approvals does not feed the history", relink("Build approvals", ["Write report"])),
        ("Build approvals has a second variants_checks before resume_url, and the last one wins (field-1 plant 2)", swap("Build approvals", "jsonBody", "resume_url: $execution.resumeUrl", "variants_checks: { 'cpu_regression-a': { status: 'ok', continue: true } }, resume_url: $execution.resumeUrl")),
        ("Build approvals has a second run_key at the end", swap("Build approvals", "jsonBody", " }) }}", ", run_key: 'other' }) }}")),
        ("Variants input has a second build at the end", swap("Variants input", "jsonBody", " }) }}", ", build: {} }) }}")),
        ("the true branch skips Variants checks", relink("All variants checks", ["Build approvals"])),
    ],
    "resume": [
        ("resume_url is a fixed link", swap("Build approvals", "jsonBody", "resume_url: $execution.resumeUrl", "resume_url: 'http://127.0.0.1:5678/webhook-waiting/1'")),
        ("resume_url has a suffix that the Wait does not have", swap("Build approvals", "jsonBody", "resume_url: $execution.resumeUrl", "resume_url: $execution.resumeUrl + '/approve'")),
        ("now has no offset", swap("Build approvals", "jsonBody", "$now.toUTC().toFormat(\"yyyy-MM-dd'T'HH:mm:ss'Z'\")", "$now.toFormat(\"yyyy-MM-dd'T'HH:mm:ss\")")),
    ],
    "report": [
        ("Write report takes approvals from Variants input", swap("Write report", "jsonBody", "approvals: $('Build approvals').first().json", "approvals: $('Variants input').first().json")),
        ("Write report gets no approvals", swap("Write report", "jsonBody", "approvals: $('Build approvals').first().json, ", "")),
        ("Write report gets only the status of Build approvals", swap("Write report", "jsonBody", "approvals: $('Build approvals').first().json,", "approvals: $('Build approvals').first().json.status,")),
        ("Write report has a second approvals after the visible one, and the last one wins (field-1 plant 1)", swap("Write report", "jsonBody", "approvals: $('Build approvals').first().json, ", "approvals: $('Build approvals').first().json, approvals: { status: 'empty', continue: false, no_request: [] }, ")),
        ("Write report has a second history at the end", swap("Write report", "jsonBody", " }) }}", ", history: {} }) }}")),
    ],
    "full_text": [
        ("full_text is false", swap("Read Query Store", "jsonInput", "full_text: true", "full_text: false")),
        ("full_text is left out", swap("Read Query Store", "jsonInput", ", full_text: true", "")),
        ("full_text is written again as false at the end", swap("Read Query Store", "jsonInput", "full_text: true }", "full_text: true, full_text: false }")),
    ],
    "bodies": [
        ("Finding history has a second window_end", swap("Finding history", "jsonBody", "window_end: $('Settings').first().json.window_end,", "window_end: $('Settings').first().json.window_end, window_end: null,")),
        ("Start run has a second call", swap("Start run", "jsonBody", " }) }}", ", call: 'finish_run' }) }}")),
        ("Write fix results has a second decide at the end", swap("Write fix results", "jsonBody", " }) }}", ", decide: { status: 'ok', continue: true, decisions: [] } }) }}")),
        ("Write fix results has a second fix_tests with a comma inside a string", swap("Write fix results", "jsonBody", " }) }}", ", fix_tests: [{ request_id: 'a, b' }], fix_tests: [] }) }}")),
        ("Write report spreads another object after its keys", swap("Write report", "jsonBody", " }) }}", ", ...$('Run window').first().json.output }) }}")),
        ("Build findings has an element that is not key: value", swap("Build findings", "jsonBody", " }) }}", ", window_end }) }}")),
        ("Run window has a second trigger", swap("Run window", "jsonBody", "trigger: $json.trigger,", "trigger: $json.trigger, trigger: 'manual',")),
        ("Write report has a comment with an apostrophe in front of a second run_key (plant 02 of the review of PR 160)", swap("Write report", "jsonBody", "run_key: $('Settings').first().json.run_key", "run_key: $('Settings').first().json.run_key /* ' */, run_key: 'other'")),
        ("Write fix results has a line comment with an apostrophe in front of a second run_key", swap("Write fix results", "jsonBody", "run_key: $('Settings').first().json.run_key", "run_key: $('Settings').first().json.run_key // ' \n, run_key: 'other'")),
        ("Write fix results has a template literal", swap("Write fix results", "jsonBody", " }) }}", ", note: `a ${ 'b' } c` }) }}")),
        ("Finish run, failed has regular expressions that hide a second run_status (plant O2 of field-2)",
         swap("Finish run, failed", "jsonBody", "run_status: 'failed'", "run_status: 'failed', note: /'/, run_status: 'succeeded', end: /'/")),
    ],
}

# What each plant of "bodies" that holds a comment or a template literal gives (issue 166): one problem that names the mark, and no other.
BODY_MARK_MESSAGES = {
    "Write report has a comment with an apostrophe in front of a second run_key (plant 02 of the review of PR 160)":
        ["Write report holds /*, which the key parser does not read, so a key could hide in it"],
    "Write fix results has a line comment with an apostrophe in front of a second run_key":
        ["Write fix results holds //, which the key parser does not read, so a key could hide in it"],
    "Write fix results has a template literal":
        ["Write fix results holds `, which the key parser does not read, so a key could hide in it"],
    "Finish run, failed has regular expressions that hide a second run_status (plant O2 of field-2)":
        ["Finish run, failed holds a / outside a string, which the key parser does not read, so a key could hide in it"],
}

class ApprovalBranch(unittest.TestCase):
    """The approval branch up to the report: the variants input, one agent call and one check for each input, the build of
    the requests, and the report that lists them. The wiring holds no logic. Part 2 adds the wait, the decide step and the
    fix test."""

    def test_every_call_that_sends_one_object_writes_each_key_once_and_spreads_nothing_into_it(self):
        self.assertEqual(all_bodies_problems(WORKFLOW), [])

    def test_the_two_per_item_calls_are_inside_a_loop_of_batch_size_1(self):
        self.assertEqual(loop_problems(WORKFLOW), [])

    def test_the_agent_step_gets_only_the_item_of_its_own_pass(self):
        self.assertEqual(agent_problems(WORKFLOW), [])

    def test_each_check_is_paired_with_the_finding_of_its_own_pass(self):
        self.assertEqual(pairing_problems(WORKFLOW), [])

    def test_any_variants_input_branches_on_continue_alone_and_has_both_branches_and_a_night_of_reused_requests_only_reaches_build_approvals(self):
        self.assertEqual(any_input_problems(WORKFLOW), [])
        self.assertTrue(out_of(WORKFLOW, "Any variants input?", 0) and out_of(WORKFLOW, "Any variants input?", 1))

    def test_build_approvals_gets_the_inputs_of_variants_input_plus_the_checks_and_runs_on_both_branches(self):
        self.assertEqual(build_problems(WORKFLOW), [])

    def test_the_resume_url_is_the_link_of_the_run_and_the_time_has_an_offset(self):
        self.assertEqual(resume_problems(WORKFLOW), [])

    def test_write_report_gets_the_answer_of_build_approvals_as_it_is(self):
        self.assertEqual(report_problems(WORKFLOW), [])

    def test_the_regression_read_sends_full_text_true(self):
        self.assertEqual(full_text_problems(WORKFLOW), [])

    def test_the_four_calls_are_runner_steps_with_the_key_an_answer_to_read_and_a_wait_over_the_limit(self):
        for name, step in (("Variants input", "morning-check-variants-input"), ("Query variants", "query-variants"),
                           ("Query variants check", "query-variants-check"), ("Build approvals", "morning-check-build-approvals")):
            with self.subTest(step=name):
                n = NODES[name]
                self.assertEqual(n["parameters"]["url"], RUNNER_URL + step)
                self.assertEqual(n["credentials"], {"httpHeaderAuth": {"id": "stepRunnerKey0001", "name": "Step runner key"}})
                self.assertEqual(n.get("onError"), "continueRegularOutput")
                self.assertGreater(n["parameters"]["options"]["timeout"], LIMITS[step] * 1000)

    def test_the_existing_nodes_keep_their_positions_and_the_new_ones_do_not_share_one(self):
        self.assertEqual(NODES["Investigations list"]["position"], [6300, 0])
        self.assertEqual(NODES["Finding history"]["position"], [6600, 0])
        self.assertEqual(NODES["Write report"]["position"], [7200, 0])
        positions = [tuple(n["position"]) for n in WORKFLOW["nodes"]]
        self.assertEqual(len(positions), len(set(positions)))

    def test_a_body_with_a_comment_or_a_template_literal_is_not_read_and_the_bodies_case_names_the_mark(self):
        self.assertEqual(sorted(BODY_MARK_MESSAGES), sorted(what for what, _ in PLANTS["bodies"][-4:]))
        for what, plant in PLANTS["bodies"][-4:]:
            with self.subTest(plant=what):
                copy = json.loads(json.dumps(WORKFLOW))
                plant(copy)
                self.assertEqual(all_bodies_problems(copy), BODY_MARK_MESSAGES[what])
        self.assertIsNone(body_fields("={{ JSON.stringify({ a: 1 /* ' */ }) }}"))
        self.assertEqual(body_fields("={{ JSON.stringify({ a: 'x/y', b: 2 }) }}"), [("a", "'x/y'"), ("b", "2")])
        self.assertIsNone(body_fields("={{ JSON.stringify({ a: /'/, b: 2 }) }}"))
        # A double quote opens a string as a single quote does, and a backslash inside one skips the next character, so a / in either is
        # not a regex mark. A regex after a double-quoted apostrophe is still refused, which a scanner that read the ' as an opener
        # would miss (#175, #158).
        self.assertEqual(body_fields('={{ JSON.stringify({ a: "x/y", b: 2 }) }}'), [("a", '"x/y"'), ("b", "2")])
        self.assertEqual(body_fields("={{ JSON.stringify({ a: 'it\\'s a/b', b: 2 }) }}"), [("a", "'it\\'s a/b'"), ("b", "2")])
        self.assertIsNone(body_fields("""={{ JSON.stringify({ a: "it's", b: /'/, c: 1, d: /'/ }) }}"""))

    def test_every_planted_defect_fails_the_case_that_names_it(self):
        # the plants are made on a copy of the export, and the case of the unchanged export gives no problem
        self.assertEqual(sorted(PLANTS), sorted(CASES))
        count = 0
        for case, plants in PLANTS.items():
            self.assertEqual(CASES[case](WORKFLOW), [], case)
            for what, plant in plants:
                with self.subTest(case=case, plant=what):
                    copy = json.loads(json.dumps(WORKFLOW))
                    plant(copy)
                    self.assertNotEqual(copy, WORKFLOW)
                    self.assertNotEqual(CASES[case](copy), [])
                    count += 1
        self.assertGreaterEqual(count, 52)


# The approval branch from the wait to the fixes report (A5b, part 2). Each case is a function of a workflow that gives the problems
# it finds, so the same function runs on the real export (and gives none) and on a copy with one planted defect (and gives some).
LOOP_A = "Loop over approved"
PER_PASS_A = {"Fix test", "Fix test record"}
TRUE_OP = {"type": "boolean", "operation": "true", "singleValue": True}
ANY_APPROVAL = "={{ $('Build approvals').first().json.output?.continue === true }}"
ANY_APPROVED = "={{ $json.output?.continue === true }}"
SAME_ITEM = "={{ JSON.stringify($json) }}"
WAIT = "Wait for approval"
TRIGGERS = [TRIGGER, "Run by webhook"]
READS_BODY = re.compile(r"\.(body|query)\b|\[\s*['\"](body|query)['\"]\s*\]")


def reachable(wf, start, avoid_nodes=(), avoid_edges=()):
    """The nodes reached from `start`, never entering a node of avoid_nodes and never following an edge (node, output)."""
    seen, todo = set(), list(start)
    while todo:
        name = todo.pop()
        if name in seen or name in avoid_nodes:
            continue
        seen.add(name)
        for output, outs in enumerate(wf["connections"].get(name, {}).get("main", [])):
            if (name, output) not in avoid_edges:
                todo += [c["node"] for c in outs]
    return seen


def has_onward(wf, name):
    return any(outs for outs in wf["connections"].get(name, {}).get("main", []))


def condition_of(wf, name):
    return [(c["leftValue"], c["operator"]) for c in nodes_of(wf)[name]["parameters"]["conditions"]["conditions"]]


def strings_in(value):
    if isinstance(value, str):
        yield value
    elif isinstance(value, dict):
        for v in value.values():
            yield from strings_in(v)
    elif isinstance(value, list):
        for v in value:
            yield from strings_in(v)


WAIT_STATE = "Wait state"
ANSWER_CAME = "Answer came?"
CHECK_RESUME = "Check resume"
# GW28 and GW29 (#243): a check answer that the runner refused for its size (`refused` body_too_large) is no check, so it takes
# the false way of CHECKED_IF and never runs CHECKED, whose last run is the last check that ran
CHECKED_IF, CHECKED = "Check resume, checked?", "Check resume, checked"
CHECKED_CONDITION = "={{ $json.refused !== 'body_too_large' }}"
RESUME = "Resume?"
ACCEPTED = "Answer the approver, accepted"
REFUSED = "Answer the approver, refused"
SIGNED = "Decide input, signed"
NO_ANSWER = "Decide input, no answer"
EXISTS_OP = {"type": "object", "operation": "exists", "singleValue": True}


def decide_path_problems(wf):
    """The only path to "Decide" runs through "Any approval?" being true and through the Wait. The If reads the continue of
    "Build approvals", which is the answer that says a request waits, and not the item that enters it. Part 1 left the report
    folder possibly missing on a first night with no request, which the decide step refuses, so a night with no request ends here.
    A path that carries a token runs through "Check resume" and through "Resume?" being true (#285): the Wait checks the signature
    and not the claims, so a token that skips the check could end the wait for a typo of the approver and lose the night."""
    problems = []
    if condition_of(wf, "Any approval?") != [(ANY_APPROVAL, TRUE_OP)]:
        problems.append("Any approval? does not branch on the continue of Build approvals being true")
    if out_of(wf, "Any approval?", 0) != [WAIT_STATE] or out_of(wf, "Any approval?", 1) != ["No approval to wait for"] or has_onward(wf, "No approval to wait for"):
        problems.append("the branches of Any approval? are not the wait (true) and the end of the run (false)")
    if fed_by(wf, "Any approval?") != ["Run finished"]:
        problems.append("Any approval? does not come right after Run finished")
    if fed_by(wf, "Decide") != sorted([SIGNED, NO_ANSWER]) or fed_by(wf, SIGNED) != [ACCEPTED] or fed_by(wf, NO_ANSWER) != [ANSWER_CAME]:
        problems.append("Decide is not fed by the two Decide inputs alone, the signed one by the accepted answer and the other by Answer came?")
    if out_of(wf, WAIT) != [ANSWER_CAME] or fed_by(wf, ANSWER_CAME) != [WAIT]:
        problems.append("Answer came? is not fed by the Wait alone, which feeds nothing else")
    if "Decide" in reachable(wf, TRIGGERS, avoid_nodes={WAIT}):
        problems.append("Decide is reached without the wait")
    if "Decide" in reachable(wf, TRIGGERS, avoid_edges={("Any approval?", 0)}):
        problems.append("Decide is reached without Any approval? being true")
    token = out_of(wf, ANSWER_CAME, 0)
    if "Decide" in reachable(wf, token, avoid_nodes={CHECK_RESUME}, avoid_edges={(ANSWER_CAME, 1)}):
        problems.append("Decide is reached with a token and without Check resume")
    if "Decide" in reachable(wf, token, avoid_edges={(RESUME, 0), (ANSWER_CAME, 1)}):
        problems.append("Decide is reached with a token and without Resume? being true")
    return problems


def wait_problems(wf):
    """The wait takes a POST with a JWT that the credential Approver key verifies, has no webhook suffix (so its link is
    $execution.resumeUrl, which "Build approvals" put in each request), and ends at `wait_until` of "Build approvals", the one
    time that is after the limit of every request. A time interval would start again each time the run goes back into the Wait,
    so a refused answer would move the end (#285). The Wait answers through the two Respond nodes, so a refused answer shows
    to the approver as HTTP 403 while the run keeps waiting."""
    problems = []
    n = nodes_of(wf)[WAIT]
    want = {"resume": "webhook", "httpMethod": "POST", "incomingAuthentication": "jwtAuth", "responseMode": "responseNode",
            "limitWaitTime": True, "limitType": "atSpecifiedTime",
            "maxDateAndTime": "={{ $('Build approvals').first().json.output.wait_until }}", "options": {}}
    if n["type"] != "n8n-nodes-base.wait" or n["parameters"] != want:
        problems.append("the Wait is not a POST with JWT authentication, an end at wait_until of Build approvals, an answer through Respond to Webhook and no webhook suffix")
    if n.get("credentials") != {"jwtAuth": {"id": "approverKey0001", "name": "Approver key"}}:
        problems.append("the Wait does not use the JWT credential Approver key")
    return problems


WAIT_STATE_ROWS = {"waiting_for_approval": (True, "boolean")}


def wait_state_problems(wf):
    """Every way into the Wait runs through "Wait state", a Set step that keeps exactly one field and not `headers`. A wait that
    ran out gives back the item that entered it, so a clean item has no `headers`, and "Answer came?" reads that as no answer.
    The item that comes back from the refused answer still holds the headers of the call, so the way back runs through it too."""
    problems, n = [], nodes_of(wf)[WAIT_STATE]
    if fed_by(wf, WAIT) != [WAIT_STATE] or out_of(wf, WAIT_STATE) != [WAIT]:
        problems.append("the Wait is not fed by Wait state alone, which feeds the Wait alone")
    if fed_by(wf, WAIT_STATE) != sorted(["Any approval?", REFUSED]):
        problems.append("Wait state is not fed by Any approval? and the refused answer alone")
    if n["type"] != "n8n-nodes-base.set" or n["parameters"].get("includeOtherFields") is not False:
        problems.append("Wait state is not a Set step that drops the other fields")
    rows = rows_in(wf, WAIT_STATE)
    if len(rows) != 1 or "headers" in rows or rows != WAIT_STATE_ROWS:
        problems.append("Wait state does not keep exactly one field, and that field is not headers")
    return problems


def answer_came_problems(wf):
    """"Answer came?" branches on `headers` being there, which only a call has (the Wait has one output for both ways it ends), and
    not on `continue`. True goes to "Check resume" and nowhere else, false is the wait that ran out."""
    problems = []
    if condition_of(wf, ANSWER_CAME) != [("={{ $json.headers }}", EXISTS_OP)]:
        problems.append("Answer came? does not branch on headers being there")
    if out_of(wf, ANSWER_CAME, 0) != [CHECK_RESUME]:
        problems.append("a true Answer came? does not go to Check resume alone")
    if out_of(wf, ANSWER_CAME, 1) != [NO_ANSWER]:
        problems.append("a false Answer came? does not go to Decide input, no answer alone")
    return problems


CHECK_RESUME_FIELDS = {"authorization": "$json.headers.authorization ?? null", "body": "$json.body ?? null", "requests": "$('Build approvals').first().json.output.requests"}


def check_resume_problems(wf):
    """"Check resume" sends the Authorization header of the call, its body and the requests of "Build approvals", the three keys the
    step takes (the body, so that a token in it that is not the header's is refused as on the other engines, #521), waits over the 45 seconds of the entry and is not retried (the answer to the approver is its own retry). "Resume?" branches
    on its `continue`: true is the accepted answer, false whatever the reason (a refused claim, a precondition, a call that threw)
    is the refused answer."""
    problems, n = [], nodes_of(wf)[CHECK_RESUME]
    p = n["parameters"]
    if p.get("url") != RUNNER_URL + "approval-check-resume" or p.get("method") != "POST":
        problems.append("Check resume is not a POST to approval-check-resume")
    problems += fields_problems(CHECK_RESUME, p["jsonBody"], CHECK_RESUME_FIELDS)
    if p.get("options", {}).get("timeout", 0) <= LIMITS["approval-check-resume"] * 1000:
        problems.append("Check resume does not wait longer than the entry's limit")
    if "retryOnFail" in n or "maxTries" in n:
        problems.append("Check resume is retried")
    if fed_by(wf, CHECK_RESUME) != [ANSWER_CAME] or out_of(wf, CHECK_RESUME) != [CHECKED_IF] or fed_by(wf, CHECKED_IF) != [CHECK_RESUME]:
        problems.append("Check resume is not fed by Answer came? alone and does not feed Check resume, checked? alone")
    if condition_of(wf, CHECKED_IF) != [(CHECKED_CONDITION, TRUE_OP)]:
        problems.append("Check resume, checked? does not branch on the answer not being refused for its size (GW29)")
    if (out_of(wf, CHECKED_IF, 0) != [CHECKED] or out_of(wf, CHECKED_IF, 1) != [RESUME] or fed_by(wf, CHECKED) != [CHECKED_IF]
            or out_of(wf, CHECKED) != [RESUME] or fed_by(wf, RESUME) != sorted([CHECKED, CHECKED_IF])):
        problems.append("Check resume, checked? does not lead true through Check resume, checked to Resume? and false to Resume? alone")
    if condition_of(wf, RESUME) != [(ANY_APPROVED, TRUE_OP)]:
        problems.append("Resume? does not branch on the continue of Check resume being true")
    if out_of(wf, RESUME, 0) != [ACCEPTED] or out_of(wf, RESUME, 1) != [REFUSED]:
        problems.append("the branches of Resume? are not the accepted answer (true) and the refused answer (false)")
    return problems


REFUSED_FIELDS = {"status": "$json.output?.status ?? $json.status ?? 'error'",
                  "reasons": "$json.output?.reasons ?? [$json.error ?? 'approval-check-resume gave no answer']"}


def respond_problems(wf):
    """The two answers to the approver are Respond to Webhook steps, 200 and 403. The refused one gives the `status` and the
    `reasons` of "Check resume", or the error text of a call that threw, so the approver can tell a setup fault from a refused
    claim, and it leads back to "Wait state" and nowhere else: the run keeps waiting until `wait_until`. The accepted one leads on
    to the signed Decide input."""
    problems, n = [], nodes_of(wf)
    for name, code in ((ACCEPTED, 200), (REFUSED, 403)):
        if n[name]["type"] != "n8n-nodes-base.respondToWebhook" or n[name]["parameters"].get("options") != {"responseCode": code}:
            problems.append(f"{name} is not a Respond to Webhook step with the code {code}")
    if out_of(wf, REFUSED) != [WAIT_STATE]:
        problems.append("the refused answer does not lead to Wait state alone")
    if out_of(wf, ACCEPTED) != [SIGNED] or fed_by(wf, ACCEPTED) != [RESUME] or fed_by(wf, REFUSED) != [RESUME]:
        problems.append("the accepted answer does not lead to the signed Decide input alone, or an answer is fed by more than Resume?")
    problems += fields_problems(REFUSED, n[REFUSED]["parameters"]["responseBody"], REFUSED_FIELDS)
    return problems


SIGNED_ROWS = {
    "requests": ("={{ $('Build approvals').first().json.output.requests }}", "array"),
    "jwt_payload": ("={{ $('Check resume').first().json.output.jwt_payload }}", "object"),
    "authorization": ("={{ $('Wait for approval').last().json.headers.authorization ?? ('Bearer ' + (typeof $('Wait for approval').last().json.body === 'string' ? JSON.parse($('Wait for approval').last().json.body) : $('Wait for approval').last().json.body).token) }}", "string"),
}
NO_ANSWER_ROWS = {
    "requests": ("={{ $('Build approvals').first().json.output.requests }}", "array"),
    "jwt_payload": ("={{ null }}", "object"),
    "authorization": ("={{ null }}", "string"),
    "resume_check": ("={{ $('Check resume, checked').isExecuted ? ($('Check resume, checked').last().json.output ?? null) : null }}", "object"),
    "wait_ran_out": ("={{ $('Wait for approval').isExecuted }}", "boolean"),
}
# The resume_check before #243: the last run of "Check resume", which an answer refused for its size replaced (GW28).
OLD_RESUME_CHECK = "={{ $('Check resume').isExecuted ? ($('Check resume').last().json.output ?? null) : null }}"


def decide_input_problems(wf):
    """The verified claims come only from "Check resume" (the claims the component verified), the token only from the Authorization
    header of the latest run of the Wait or, with no header, `Bearer ` and the token in its body (#521), which is the one token that
    "Check resume" read, and the requests from "Build approvals". A wait that ran out gives null for both. No other step after the
    Wait reads body or query, which the caller writes."""
    problems = []
    if rows_in(wf, SIGNED) != SIGNED_ROWS:
        problems.append("Decide input, signed is not the requests of the build, the claims of Check resume and the Authorization header of the Wait")
    if rows_in(wf, NO_ANSWER) != NO_ANSWER_ROWS:
        problems.append("Decide input, no answer is not the requests of the build, null claims and token, and the last output of Check resume when it ran (#285)")
    if body_in(wf, "Decide") != SAME_ITEM:
        problems.append("Decide does not send the item of Decide input as it is")
    for name in sorted(reachable(wf, out_of(wf, WAIT)) - {CHECK_RESUME, SIGNED}):
        if any(READS_BODY.search(text) for text in strings_in(nodes_of(wf)[name]["parameters"])):
            problems.append(f"{name} reads body or query of the call that resumed the wait")
    return problems


def fix_loop_problems(wf):
    """The fix test runs only for "Any approved?" being true, one approved entry for each pass of a loop of batch size 1, and
    gets that entry as it is (the five keys), never the whole decide answer or anything added."""
    problems, n = [], nodes_of(wf)
    if condition_of(wf, "Any approved?") != [(ANY_APPROVED, TRUE_OP)]:
        problems.append("Any approved? does not branch on the continue of Decide being true")
    if out_of(wf, "Any approved?", 0) != ["Each approved"] or out_of(wf, "Any approved?", 1) != ["Fix tests"] or fed_by(wf, "Any approved?") != ["Decide"]:
        problems.append("Any approved? does not follow Decide with the loop (true) and Fix tests (false)")
    if n["Each approved"]["parameters"] != {"fieldToSplitOut": "output.approved", "include": "noOtherFields", "options": {}}:
        problems.append("the loop is not fed with the entries of approved alone")
    if n[LOOP_A]["type"] != "n8n-nodes-base.splitInBatches" or n[LOOP_A]["parameters"].get("batchSize") != 1:
        problems.append("the loop is not a Loop Over Items of batch size 1")
    inside, todo, returns = set(), out_of(wf, LOOP_A, 1), False
    while todo:
        name = todo.pop()
        if name == LOOP_A:
            returns = True
        elif name not in inside:
            inside.add(name)
            todo += out_of(wf, name)
    if inside != PER_PASS_A:
        problems.append(f"the steps of a pass are {sorted(inside)}")
    if not returns:
        problems.append("no step goes back to the loop")
    if out_of(wf, LOOP_A, 0) != ["All fix tests"] or out_of(wf, LOOP_A, 1) != ["Fix test"] or fed_by(wf, LOOP_A) != ["Each approved", "Fix test record"]:
        problems.append("the loop is not fed by Each approved and its record, with the fix test on the pass output and the collection on the done output")
    if fed_by(wf, "Fix test") != [LOOP_A] or fed_by(wf, "Fix test record") != ["Fix test"]:
        problems.append("the fix test or its record is entered by something other than the loop")
    if body_in(wf, "Fix test") != SAME_ITEM:
        problems.append("the fix test does not get the approved entry of its pass as it is")
    if "Fix test" in reachable(wf, TRIGGERS, avoid_edges={("Any approved?", 0)}):
        problems.append("the fix test is reached without Any approved? being true")
    return problems


FIX_RECORD = {"request_id": ("={{ $('Loop over approved').item.json.request_id }}", "string"), "fix_test": ("={{ $json }}", "object")}
FIX_TESTS_ROW = {"fix_tests": ("={{ $json.fix_tests ?? [] }}", "array")}


def fix_pairing_problems(wf):
    """Each fix test output is paired with the request_id of its own pass, the way "Gate result" pairs a gate with its server, and
    never with an id read from the text of the output. "Fix tests" gives [] when nothing was approved."""
    problems = []
    if rows_in(wf, "Fix test record") != FIX_RECORD:
        problems.append("the record does not pair the answer of the fix test with the request_id of its pass")
    p = nodes_of(wf)["All fix tests"]["parameters"]
    if (p.get("aggregate"), p.get("destinationFieldName")) != ("aggregateAllItemData", "fix_tests"):
        problems.append("the records are not collected as fix_tests")
    if rows_in(wf, "Fix tests") != FIX_TESTS_ROW:
        problems.append("Fix tests does not give an empty list when nothing was approved")
    return problems


FIXES_BODY = ("={{ JSON.stringify({ mode: 'fixes', window_end: $('Settings').first().json.window_end, window_hours: $('Settings').first().json.window_hours, "
              "run_key: $('Settings').first().json.run_key, run_at: $('Settings').first().json.run_at, resume_url: $execution.resumeUrl, decide: $('Decide').first().json, "
              "fix_tests: $('Fix tests').first().json.fix_tests }) }}")


def fixes_report_problems(wf):
    """"Write fix results" is reached from both branches of "Any approved?" through "Fix tests", and every path after the Wait goes
    through it, so a rejected, expired or refused request is recorded too. It is the runner step without the ledger: the ledger claim
    write-report:<window key> belongs to the report and would answer already_done."""
    problems = []
    if nodes_of(wf)["Write fix results"]["parameters"]["url"] != RUNNER_URL + "morning-check-write-report":
        problems.append("Write fix results is not the report step without the ledger")
    if body_in(wf, "Write fix results") != FIXES_BODY:
        problems.append("Write fix results does not send the fixes mode with the window, the decide answer and the fix tests")
    if fed_by(wf, "Write fix results") != ["Fix tests"] or fed_by(wf, "Fix tests") != ["All fix tests", "Any approved?"]:
        problems.append("Write fix results is not fed by Fix tests, which both branches of Any approved? reach")
    for output in (0, 1):
        if "Write fix results" not in reachable(wf, out_of(wf, "Any approved?", output)):
            problems.append(f"output {output} of Any approved? does not reach Write fix results")
    ends = [name for name in reachable(wf, [WAIT], avoid_nodes={"Write fix results"}) if not has_onward(wf, name)]
    if ends:
        problems.append(f"a path after the Wait ends at {sorted(ends)} and does not go through Write fix results")
    return problems


FIXES_WRITTEN = "={{ $json.output?.continue === true }}"


def fixes_written_problems(wf):
    """The answer of "Write fix results" goes to an If, as the answer of "Write report" goes to "Report written?". A write that did not
    go well (a refusal, a `differs`, a call that threw after its tries) ends the n8n run as failed at "Fixes not written", which says
    what the write answered. The run was finished in the ledger before the wait, so no finish call comes between."""
    problems, n = [], nodes_of(wf)
    if out_of(wf, "Write fix results") != ["Fixes written?"] or fed_by(wf, "Fixes written?") != ["Write fix results"]:
        problems.append("Fixes written? is not fed by Write fix results alone, which feeds nothing else")
    if condition_of(wf, "Fixes written?") != [(FIXES_WRITTEN, TRUE_OP)]:
        problems.append("Fixes written? does not branch on the continue of Write fix results being true")
    if out_of(wf, "Fixes written?", 0) != ["Fixes written"] or out_of(wf, "Fixes written?", 1) != ["Fixes not written"]:
        problems.append("the branches of Fixes written? are not the end (true) and the stop (false)")
    if has_onward(wf, "Fixes written") or has_onward(wf, "Fixes not written") or fed_by(wf, "Fixes written") != ["Fixes written?"] or fed_by(wf, "Fixes not written") != ["Fixes written?"]:
        problems.append("the two ends of Fixes written? are fed by it alone and lead nowhere")
    if n["Fixes not written"]["type"] != "n8n-nodes-base.stopAndError":
        problems.append("Fixes not written does not stop the run as failed")
    message = n["Fixes not written"]["parameters"].get("errorMessage", "")
    if "$('Write fix results').first().json.output?.messages" not in message or "$json" in message or "$('Write report')" in message:
        problems.append("Fixes not written does not say what Write fix results answered")
    return problems


WRITERS = ("Write report", "Write fix results")
RETRY = {"retryOnFail": True, "maxTries": 3, "waitBetweenTries": 2000}


def retry_problems(wf):
    """The retry that engines/morning-check/README.md asks of the wiring for the writes of the two reports: the same call again
    completes a pair that a kill left with only its json. No other call is retried, and the fix test least of all."""
    problems = []
    for name in WRITERS:
        n = nodes_of(wf)[name]
        if {k: n.get(k) for k in RETRY} != RETRY or n.get("onError") != "continueRegularOutput":
            problems.append(f"{name} has no retry of 3 tries, or lost its answer to read")
    others = sorted(name for name, n in nodes_of(wf).items() if n.get("retryOnFail") and name not in WRITERS)
    if others:
        problems.append(f"{others} retry, and only the two writes may")
    return problems


# The whole node, except `id` and `position`, of each of the 26 nodes that PR 139 added, as the export has them (issues 156 and 166), in the
# JSON of the export. A change inside one of them, such as a loop option, an include flag, a method or a key beside `parameters` like
# `executeOnce`, passes every rule above that reads only the field it names. A key added, removed or changed anywhere in a node fails.
# The two nodes "Check resume, checked?" and "Check resume, checked" of #243 are pinned here too.
NEW_NODES = json.loads(r'''
{
  "Variants input": {
    "name": "Variants input",
    "type": "n8n-nodes-base.httpRequest",
    "typeVersion": 4.2,
    "parameters": {
      "method": "POST",
      "url": "http://host.docker.internal:5199/steps/morning-check-variants-input",
      "sendBody": true,
      "specifyBody": "json",
      "jsonBody": "={{ JSON.stringify({ build: $('Build findings').first().json, investigations: $('Investigations list').first().json.investigations, run_key: $('Settings').first().json.run_key }) }}",
      "options": {
        "timeout": 60000,
        "response": {
          "response": {
            "neverError": true,
            "responseFormat": "json"
          }
        }
      },
      "authentication": "genericCredentialType",
      "genericAuthType": "httpHeaderAuth"
    },
    "credentials": {
      "httpHeaderAuth": {
        "id": "stepRunnerKey0001",
        "name": "Step runner key"
      }
    },
    "onError": "continueRegularOutput"
  },
  "Any variants input?": {
    "name": "Any variants input?",
    "type": "n8n-nodes-base.if",
    "typeVersion": 2.2,
    "parameters": {
      "conditions": {
        "options": {
          "caseSensitive": true,
          "leftValue": "",
          "typeValidation": "strict"
        },
        "conditions": [
          {
            "id": "478dd9d4-787f-5ba9-acd4-58c9042c8fbc",
            "leftValue": "={{ $json.output?.continue === true }}",
            "rightValue": "",
            "operator": {
              "type": "boolean",
              "operation": "true",
              "singleValue": true
            }
          }
        ],
        "combinator": "and"
      },
      "options": {}
    }
  },
  "Each variants input": {
    "name": "Each variants input",
    "type": "n8n-nodes-base.splitOut",
    "typeVersion": 1,
    "parameters": {
      "fieldToSplitOut": "output.variants_inputs",
      "include": "noOtherFields",
      "options": {}
    }
  },
  "Loop over variants inputs": {
    "name": "Loop over variants inputs",
    "type": "n8n-nodes-base.splitInBatches",
    "typeVersion": 3,
    "parameters": {
      "batchSize": 1,
      "options": {}
    }
  },
  "Query variants": {
    "name": "Query variants",
    "type": "n8n-nodes-base.httpRequest",
    "typeVersion": 4.2,
    "parameters": {
      "method": "POST",
      "url": "http://host.docker.internal:5199/steps/query-variants",
      "sendBody": true,
      "specifyBody": "json",
      "jsonBody": "={{ JSON.stringify($json) }}",
      "options": {
        "timeout": 270000,
        "response": {
          "response": {
            "neverError": true,
            "responseFormat": "json"
          }
        }
      },
      "authentication": "genericCredentialType",
      "genericAuthType": "httpHeaderAuth"
    },
    "credentials": {
      "httpHeaderAuth": {
        "id": "stepRunnerKey0001",
        "name": "Step runner key"
      }
    },
    "onError": "continueRegularOutput"
  },
  "Query variants check": {
    "name": "Query variants check",
    "type": "n8n-nodes-base.httpRequest",
    "typeVersion": 4.2,
    "parameters": {
      "method": "POST",
      "url": "http://host.docker.internal:5199/steps/query-variants-check",
      "sendBody": true,
      "specifyBody": "json",
      "jsonBody": "={{ JSON.stringify({ input: $('Loop over variants inputs').item.json, output: $json.output ?? $json }) }}",
      "options": {
        "timeout": 60000,
        "response": {
          "response": {
            "neverError": true,
            "responseFormat": "json"
          }
        }
      },
      "authentication": "genericCredentialType",
      "genericAuthType": "httpHeaderAuth"
    },
    "credentials": {
      "httpHeaderAuth": {
        "id": "stepRunnerKey0001",
        "name": "Step runner key"
      }
    },
    "onError": "continueRegularOutput"
  },
  "Variants check record": {
    "name": "Variants check record",
    "type": "n8n-nodes-base.set",
    "typeVersion": 3.4,
    "parameters": {
      "assignments": {
        "assignments": [
          {
            "id": "a1e3b043-1946-5efe-a3fc-f509ee34e430",
            "name": "finding_id",
            "value": "={{ $('Loop over variants inputs').item.json.finding_id }}",
            "type": "string"
          },
          {
            "id": "6f616e90-6a08-5ca2-b171-ba84fbbf8a97",
            "name": "check",
            "value": "={{ $json.output ?? $json }}",
            "type": "object"
          }
        ]
      },
      "includeOtherFields": false,
      "options": {}
    }
  },
  "All variants checks": {
    "name": "All variants checks",
    "type": "n8n-nodes-base.aggregate",
    "typeVersion": 1,
    "parameters": {
      "aggregate": "aggregateAllItemData",
      "destinationFieldName": "variants_records",
      "options": {}
    }
  },
  "Variants checks": {
    "name": "Variants checks",
    "type": "n8n-nodes-base.set",
    "typeVersion": 3.4,
    "parameters": {
      "assignments": {
        "assignments": [
          {
            "id": "21b27503-3b3a-572d-9e63-017520ace336",
            "name": "variants_checks",
            "value": "={{ Object.fromEntries(($json.variants_records ?? []).map((r) => [r.finding_id, r.check])) }}",
            "type": "object"
          }
        ]
      },
      "includeOtherFields": false,
      "options": {}
    }
  },
  "Build approvals": {
    "name": "Build approvals",
    "type": "n8n-nodes-base.httpRequest",
    "typeVersion": 4.2,
    "parameters": {
      "method": "POST",
      "url": "http://host.docker.internal:5199/steps/morning-check-build-approvals",
      "sendBody": true,
      "specifyBody": "json",
      "jsonBody": "={{ JSON.stringify({ build: $('Build findings').first().json, investigations: $('Investigations list').first().json.investigations, run_key: $('Settings').first().json.run_key, variants_checks: $('Variants checks').first().json.variants_checks, resume_url: $execution.resumeUrl, now: $now.toUTC().toFormat(\"yyyy-MM-dd'T'HH:mm:ss'Z'\") }) }}",
      "options": {
        "timeout": 60000,
        "response": {
          "response": {
            "neverError": true,
            "responseFormat": "json"
          }
        }
      },
      "authentication": "genericCredentialType",
      "genericAuthType": "httpHeaderAuth"
    },
    "credentials": {
      "httpHeaderAuth": {
        "id": "stepRunnerKey0001",
        "name": "Step runner key"
      }
    },
    "onError": "continueRegularOutput"
  },
  "Any approval?": {
    "name": "Any approval?",
    "type": "n8n-nodes-base.if",
    "typeVersion": 2.2,
    "parameters": {
      "conditions": {
        "options": {
          "caseSensitive": true,
          "leftValue": "",
          "typeValidation": "strict"
        },
        "conditions": [
          {
            "id": "189ca0dc-7eb6-5a60-93b5-8b43047c354e",
            "leftValue": "={{ $('Build approvals').first().json.output?.continue === true }}",
            "rightValue": "",
            "operator": {
              "type": "boolean",
              "operation": "true",
              "singleValue": true
            }
          }
        ],
        "combinator": "and"
      },
      "options": {}
    }
  },
  "No approval to wait for": {
    "name": "No approval to wait for",
    "type": "n8n-nodes-base.set",
    "typeVersion": 3.4,
    "parameters": {
      "assignments": {
        "assignments": [
          {
            "id": "c752320e-1c95-5ff6-874a-db56d24cb0ba",
            "name": "waited_for_approval",
            "value": false,
            "type": "boolean"
          }
        ]
      },
      "includeOtherFields": false,
      "options": {}
    }
  },
  "Wait state": {
    "name": "Wait state",
    "type": "n8n-nodes-base.set",
    "typeVersion": 3.4,
    "parameters": {
      "assignments": {
        "assignments": [
          {
            "id": "973e44ec-9e2c-5e17-a7d8-3a16fd70439b",
            "name": "waiting_for_approval",
            "value": true,
            "type": "boolean"
          }
        ]
      },
      "includeOtherFields": false,
      "options": {}
    }
  },
  "Wait for approval": {
    "name": "Wait for approval",
    "type": "n8n-nodes-base.wait",
    "typeVersion": 1.1,
    "webhookId": "0c6dc420-1ca8-5f91-b141-15077f86e7b4",
    "parameters": {
      "resume": "webhook",
      "httpMethod": "POST",
      "incomingAuthentication": "jwtAuth",
      "responseMode": "responseNode",
      "limitWaitTime": true,
      "limitType": "atSpecifiedTime",
      "maxDateAndTime": "={{ $('Build approvals').first().json.output.wait_until }}",
      "options": {}
    },
    "credentials": {
      "jwtAuth": {
        "id": "approverKey0001",
        "name": "Approver key"
      }
    }
  },
  "Answer came?": {
    "name": "Answer came?",
    "type": "n8n-nodes-base.if",
    "typeVersion": 2.2,
    "parameters": {
      "conditions": {
        "options": {
          "caseSensitive": true,
          "leftValue": "",
          "typeValidation": "strict"
        },
        "conditions": [
          {
            "id": "2f2827c6-36a6-5ce3-9ad6-8e5d5cb86c93",
            "leftValue": "={{ $json.headers }}",
            "rightValue": "",
            "operator": {
              "type": "object",
              "operation": "exists",
              "singleValue": true
            }
          }
        ],
        "combinator": "and"
      },
      "options": {}
    }
  },
  "Check resume": {
    "name": "Check resume",
    "type": "n8n-nodes-base.httpRequest",
    "typeVersion": 4.2,
    "parameters": {
      "method": "POST",
      "url": "http://host.docker.internal:5199/steps/approval-check-resume",
      "sendBody": true,
      "specifyBody": "json",
      "jsonBody": "={{ JSON.stringify({ authorization: $json.headers.authorization ?? null, body: $json.body ?? null, requests: $('Build approvals').first().json.output.requests }) }}",
      "options": {
        "timeout": 60000,
        "response": {
          "response": {
            "neverError": true,
            "responseFormat": "json"
          }
        }
      },
      "authentication": "genericCredentialType",
      "genericAuthType": "httpHeaderAuth"
    },
    "credentials": {
      "httpHeaderAuth": {
        "id": "stepRunnerKey0001",
        "name": "Step runner key"
      }
    },
    "onError": "continueRegularOutput"
  },
  "Check resume, checked?": {
    "name": "Check resume, checked?",
    "type": "n8n-nodes-base.if",
    "typeVersion": 2.2,
    "parameters": {
      "conditions": {
        "options": {
          "caseSensitive": true,
          "leftValue": "",
          "typeValidation": "strict"
        },
        "conditions": [
          {
            "id": "e70ffea7-7fc2-5e93-b3ab-b0610b771961",
            "leftValue": "={{ $json.refused !== 'body_too_large' }}",
            "rightValue": "",
            "operator": {
              "type": "boolean",
              "operation": "true",
              "singleValue": true
            }
          }
        ],
        "combinator": "and"
      },
      "options": {}
    }
  },
  "Check resume, checked": {
    "name": "Check resume, checked",
    "type": "n8n-nodes-base.noOp",
    "typeVersion": 1,
    "parameters": {}
  },
  "Resume?": {
    "name": "Resume?",
    "type": "n8n-nodes-base.if",
    "typeVersion": 2.2,
    "parameters": {
      "conditions": {
        "options": {
          "caseSensitive": true,
          "leftValue": "",
          "typeValidation": "strict"
        },
        "conditions": [
          {
            "id": "fb720ff4-db19-5ac9-b44c-a2cb36ed71da",
            "leftValue": "={{ $json.output?.continue === true }}",
            "rightValue": "",
            "operator": {
              "type": "boolean",
              "operation": "true",
              "singleValue": true
            }
          }
        ],
        "combinator": "and"
      },
      "options": {}
    }
  },
  "Answer the approver, accepted": {
    "name": "Answer the approver, accepted",
    "type": "n8n-nodes-base.respondToWebhook",
    "typeVersion": 1.1,
    "parameters": {
      "respondWith": "json",
      "responseBody": "={{ JSON.stringify({ status: 'ok', accepted: true }) }}",
      "options": {
        "responseCode": 200
      }
    }
  },
  "Answer the approver, refused": {
    "name": "Answer the approver, refused",
    "type": "n8n-nodes-base.respondToWebhook",
    "typeVersion": 1.1,
    "parameters": {
      "respondWith": "json",
      "responseBody": "={{ JSON.stringify({ status: $json.output?.status ?? $json.status ?? 'error', reasons: $json.output?.reasons ?? [$json.error ?? 'approval-check-resume gave no answer'] }) }}",
      "options": {
        "responseCode": 403
      }
    }
  },
  "Decide input, signed": {
    "name": "Decide input, signed",
    "type": "n8n-nodes-base.set",
    "typeVersion": 3.4,
    "parameters": {
      "assignments": {
        "assignments": [
          {
            "id": "a02cfa4e-92c1-55b5-bd61-5c9d8027a84e",
            "name": "requests",
            "value": "={{ $('Build approvals').first().json.output.requests }}",
            "type": "array"
          },
          {
            "id": "fc1a7ce9-91b1-56e5-b0a1-9b6474aa9cc0",
            "name": "jwt_payload",
            "value": "={{ $('Check resume').first().json.output.jwt_payload }}",
            "type": "object"
          },
          {
            "id": "60d71e8e-ad11-5b82-bda0-16074dc06510",
            "name": "authorization",
            "value": "={{ $('Wait for approval').last().json.headers.authorization ?? ('Bearer ' + (typeof $('Wait for approval').last().json.body === 'string' ? JSON.parse($('Wait for approval').last().json.body) : $('Wait for approval').last().json.body).token) }}",
            "type": "string"
          }
        ]
      },
      "includeOtherFields": false,
      "options": {}
    }
  },
  "Decide input, no answer": {
    "name": "Decide input, no answer",
    "type": "n8n-nodes-base.set",
    "typeVersion": 3.4,
    "parameters": {
      "assignments": {
        "assignments": [
          {
            "id": "a02cfa4e-92c1-55b5-bd61-5c9d8027a84e",
            "name": "requests",
            "value": "={{ $('Build approvals').first().json.output.requests }}",
            "type": "array"
          },
          {
            "id": "05550160-f7c5-5514-8968-0d756acc8fa6",
            "name": "jwt_payload",
            "value": "={{ null }}",
            "type": "object"
          },
          {
            "id": "43a2acfb-02dd-5b44-9b18-6c508810f3f3",
            "name": "authorization",
            "value": "={{ null }}",
            "type": "string"
          },
          {
            "id": "db248492-8caf-5ec2-b197-d7d6d56ec748",
            "name": "resume_check",
            "value": "={{ $('Check resume, checked').isExecuted ? ($('Check resume, checked').last().json.output ?? null) : null }}",
            "type": "object"
          },
          {
            "id": "7c3e9a10-5d2b-5f48-9a6e-1b0c4d8e2f37",
            "name": "wait_ran_out",
            "value": "={{ $('Wait for approval').isExecuted }}",
            "type": "boolean"
          }
        ]
      },
      "includeOtherFields": false,
      "options": {}
    }
  },
  "Decide": {
    "name": "Decide",
    "type": "n8n-nodes-base.httpRequest",
    "typeVersion": 4.2,
    "parameters": {
      "method": "POST",
      "url": "http://host.docker.internal:5199/steps/morning-check-approval-decide",
      "sendBody": true,
      "specifyBody": "json",
      "jsonBody": "={{ JSON.stringify($json) }}",
      "options": {
        "timeout": 60000,
        "response": {
          "response": {
            "neverError": true,
            "responseFormat": "json"
          }
        }
      },
      "authentication": "genericCredentialType",
      "genericAuthType": "httpHeaderAuth"
    },
    "credentials": {
      "httpHeaderAuth": {
        "id": "stepRunnerKey0001",
        "name": "Step runner key"
      }
    },
    "onError": "continueRegularOutput"
  },
  "Any approved?": {
    "name": "Any approved?",
    "type": "n8n-nodes-base.if",
    "typeVersion": 2.2,
    "parameters": {
      "conditions": {
        "options": {
          "caseSensitive": true,
          "leftValue": "",
          "typeValidation": "strict"
        },
        "conditions": [
          {
            "id": "ee9442f6-3a4a-5075-aa81-477f4b418fe6",
            "leftValue": "={{ $json.output?.continue === true }}",
            "rightValue": "",
            "operator": {
              "type": "boolean",
              "operation": "true",
              "singleValue": true
            }
          }
        ],
        "combinator": "and"
      },
      "options": {}
    }
  },
  "Each approved": {
    "name": "Each approved",
    "type": "n8n-nodes-base.splitOut",
    "typeVersion": 1,
    "parameters": {
      "fieldToSplitOut": "output.approved",
      "include": "noOtherFields",
      "options": {}
    }
  },
  "Loop over approved": {
    "name": "Loop over approved",
    "type": "n8n-nodes-base.splitInBatches",
    "typeVersion": 3,
    "parameters": {
      "batchSize": 1,
      "options": {}
    }
  },
  "Fix test": {
    "name": "Fix test",
    "type": "n8n-nodes-base.httpRequest",
    "typeVersion": 4.2,
    "parameters": {
      "method": "POST",
      "url": "http://host.docker.internal:5199/steps/fix-test",
      "sendBody": true,
      "specifyBody": "json",
      "jsonBody": "={{ JSON.stringify($json) }}",
      "options": {
        "timeout": 375000,
        "response": {
          "response": {
            "neverError": true,
            "responseFormat": "json"
          }
        }
      },
      "authentication": "genericCredentialType",
      "genericAuthType": "httpHeaderAuth"
    },
    "credentials": {
      "httpHeaderAuth": {
        "id": "stepRunnerKey0001",
        "name": "Step runner key"
      }
    },
    "onError": "continueRegularOutput"
  },
  "Fix test record": {
    "name": "Fix test record",
    "type": "n8n-nodes-base.set",
    "typeVersion": 3.4,
    "parameters": {
      "assignments": {
        "assignments": [
          {
            "id": "e51d004a-dd59-560f-b7b6-8ab98175bb3d",
            "name": "request_id",
            "value": "={{ $('Loop over approved').item.json.request_id }}",
            "type": "string"
          },
          {
            "id": "304b0bc4-7391-5d43-8ecd-156d02838be2",
            "name": "fix_test",
            "value": "={{ $json }}",
            "type": "object"
          }
        ]
      },
      "includeOtherFields": false,
      "options": {}
    }
  },
  "All fix tests": {
    "name": "All fix tests",
    "type": "n8n-nodes-base.aggregate",
    "typeVersion": 1,
    "parameters": {
      "aggregate": "aggregateAllItemData",
      "destinationFieldName": "fix_tests",
      "options": {}
    }
  },
  "Fix tests": {
    "name": "Fix tests",
    "type": "n8n-nodes-base.set",
    "typeVersion": 3.4,
    "parameters": {
      "assignments": {
        "assignments": [
          {
            "id": "0a4edca1-7cac-5984-a66a-f7877d5e3069",
            "name": "fix_tests",
            "value": "={{ $json.fix_tests ?? [] }}",
            "type": "array"
          }
        ]
      },
      "includeOtherFields": false,
      "options": {}
    }
  },
  "Write fix results": {
    "name": "Write fix results",
    "type": "n8n-nodes-base.httpRequest",
    "typeVersion": 4.2,
    "parameters": {
      "method": "POST",
      "url": "http://host.docker.internal:5199/steps/morning-check-write-report",
      "sendBody": true,
      "specifyBody": "json",
      "jsonBody": "={{ JSON.stringify({ mode: 'fixes', window_end: $('Settings').first().json.window_end, window_hours: $('Settings').first().json.window_hours, run_key: $('Settings').first().json.run_key, run_at: $('Settings').first().json.run_at, resume_url: $execution.resumeUrl, decide: $('Decide').first().json, fix_tests: $('Fix tests').first().json.fix_tests }) }}",
      "options": {
        "timeout": 60000,
        "response": {
          "response": {
            "neverError": true,
            "responseFormat": "json"
          }
        }
      },
      "authentication": "genericCredentialType",
      "genericAuthType": "httpHeaderAuth"
    },
    "credentials": {
      "httpHeaderAuth": {
        "id": "stepRunnerKey0001",
        "name": "Step runner key"
      }
    },
    "retryOnFail": true,
    "maxTries": 3,
    "waitBetweenTries": 2000,
    "onError": "continueRegularOutput"
  },
  "Fixes written?": {
    "name": "Fixes written?",
    "type": "n8n-nodes-base.if",
    "typeVersion": 2.2,
    "parameters": {
      "conditions": {
        "options": {
          "caseSensitive": true,
          "leftValue": "",
          "typeValidation": "strict"
        },
        "conditions": [
          {
            "id": "eb3e4e66-51f6-5fc7-902a-5fbd06266521",
            "leftValue": "={{ $json.output?.continue === true }}",
            "rightValue": "",
            "operator": {
              "type": "boolean",
              "operation": "true",
              "singleValue": true
            }
          }
        ],
        "combinator": "and"
      },
      "options": {}
    }
  },
  "Fixes written": {
    "name": "Fixes written",
    "type": "n8n-nodes-base.set",
    "typeVersion": 3.4,
    "parameters": {
      "assignments": {
        "assignments": [
          {
            "id": "21d91b15-ba0b-5dc6-870e-94ab8c9bbd46",
            "name": "fixes_written",
            "value": true,
            "type": "boolean"
          }
        ]
      },
      "includeOtherFields": false,
      "options": {}
    }
  },
  "Fixes not written": {
    "name": "Fixes not written",
    "type": "n8n-nodes-base.stopAndError",
    "typeVersion": 1,
    "parameters": {
      "errorMessage": "={{ 'The fixes report was not written: ' + ($('Write fix results').first().json.output?.messages?.join('; ') ?? $('Write fix results').first().json.error ?? JSON.stringify($('Write fix results').first().json).slice(0, 300)) }}"
    }
  }
}
''')


# A stop node that continues on an error (or on fail) passes its input on, and the n8n run does not end as failed (field-2 on issue 166).
STOP_KEYS_REFUSED = ("onError", "continueOnFail")
NOT_PINNED = "{} is not the node that was pinned for it, apart from id and position"


def wiring_problems(wf):
    """No node but the schedule trigger has `disabled` (a switched-off If or Wait lets a request or a failed write through quietly),
    every call of the runner is a POST (the runner answers 404 to another method and the call reads as a refusal), and each node that
    PR 139 added is the node it was pinned as, whole, without its `id` and `position` (a loop that runs `executeOnce` would test only
    the first approved request), and none of the five stop nodes has `onError` or `continueOnFail`, so none can let the run go on."""
    problems, n = [], nodes_of(wf)
    for name in sorted(n):
        if "disabled" in n[name] and name != TRIGGER:
            problems.append(f"{name} has disabled, and only the schedule trigger may")
    for name in sorted(n):
        for key in STOP_KEYS_REFUSED:
            if n[name]["type"] == "n8n-nodes-base.stopAndError" and key in n[name]:
                problems.append(f"{name} is a stop and has {key}, so the run could go on past it")
    for name in sorted(n):
        p = n[name]["parameters"]
        if n[name]["type"] == "n8n-nodes-base.httpRequest" and str(p.get("url", "")).startswith(RUNNER_URL) and p.get("method") != "POST":
            problems.append(f"{name} calls the runner with the method {p.get('method')} and not POST")
    for name, pinned in NEW_NODES.items():
        if name not in n or {k: v for k, v in n[name].items() if k not in ("id", "position")} != pinned:
            problems.append(NOT_PINNED.format(name))
    return problems


CASES_2 = {
    "decide_path": decide_path_problems, "wait": wait_problems, "wait_state": wait_state_problems, "answer_came": answer_came_problems,
    "check_resume": check_resume_problems, "respond": respond_problems, "decide_input": decide_input_problems, "fix_loop": fix_loop_problems,
    "fix_pairing": fix_pairing_problems, "fixes_report": fixes_report_problems, "fixes_written": fixes_written_problems,
    "retry": retry_problems, "wiring": wiring_problems,
}


def cond(node, old, new):
    def planted(wf):
        c = nodes_of(wf)[node]["parameters"]["conditions"]["conditions"][0]
        assert old in c["leftValue"], old
        c["leftValue"] = c["leftValue"].replace(old, new)
    return planted


def set_key(node, key, value):
    def planted(wf):
        nodes_of(wf)[node][key] = value
    return planted


def set_operation(node, operation):
    def planted(wf):
        nodes_of(wf)[node]["parameters"]["conditions"]["conditions"][0]["operator"]["operation"] = operation
    return planted


def drop_key(node, key):
    def planted(wf):
        del nodes_of(wf)[node][key]
    return planted


def wrong_auth_name(wf):
    p = nodes_of(wf)[WAIT]["parameters"]
    p["authentication"] = p.pop("incomingAuthentication")  # the Wait reads incomingAuthentication, so this one is no authentication


BODY_FIRST = ("={{ $('Wait for approval').last().json.body?.token ? 'Bearer ' + $('Wait for approval').last().json.body.token"
              " : $('Wait for approval').last().json.headers.authorization }}")

PLANTS_2 = {
    "decide_path": [
        ("a true Any approval? goes straight to a Decide input, past the Wait", relink("Any approval?", [NO_ANSWER], ["No approval to wait for"])),
        ("the branches of Any approval? are swapped", relink("Any approval?", ["No approval to wait for"], [WAIT_STATE])),
        ("the false way waits too", relink("Any approval?", [WAIT_STATE], [WAIT_STATE])),
        ("the false way goes on to Decide input, no answer", relink("No approval to wait for", [NO_ANSWER])),
        ("Run finished feeds Wait state and Any approval? is left out", relink("Run finished", [WAIT_STATE])),
        ("Any approval? reads the continue of the finish call", cond("Any approval?", "$('Build approvals').first().json.output?.continue", "$json.output?.continue")),
        ("Any approval? lets a missing continue through", cond("Any approval?", "=== true", "!== false")),
        ("Any approval? reads the status and not continue", cond("Any approval?", "continue === true", "status === 'ok'")),
        ("Any approval? is also fed before the ledger ended the run", relink("Report path", ["Finish run", "Any approval?"])),
        ("a second path reaches Decide input, signed", relink("Variants checks", ["Build approvals", SIGNED])),
        ("Answer came? true goes straight to the signed Decide input, past Check resume", relink(ANSWER_CAME, [SIGNED], [NO_ANSWER])),
        ("Answer came? true goes to Resume?, past Check resume", relink(ANSWER_CAME, [RESUME], [NO_ANSWER])),
        ("Answer came? true goes to the accepted answer, past Check resume", relink(ANSWER_CAME, [ACCEPTED], [NO_ANSWER])),
        ("a false Resume? goes to the accepted answer, so a refused claim decides", relink(RESUME, [ACCEPTED], [ACCEPTED])),
        ("a false Resume? goes to the signed Decide input", relink(RESUME, [ACCEPTED], [SIGNED])),
        ("the refused answer goes on to Decide", relink(REFUSED, ["Decide"])),
        ("the Wait feeds the signed Decide input as well, past Check resume", relink(WAIT, [ANSWER_CAME, SIGNED])),
        ("Check resume feeds Decide input, signed as well as Resume?", relink(CHECK_RESUME, [RESUME, SIGNED])),
    ],
    "wait": [
        ("Header Auth instead of JWT", set_parameter(WAIT, "incomingAuthentication", "headerAuth")),
        ("no authentication", set_parameter(WAIT, "incomingAuthentication", "none")),
        ("the authentication is set under the name the Wait does not read", wrong_auth_name),
        ("GET", set_parameter(WAIT, "httpMethod", "GET")),
        ("the end is a time interval of expires_in_minutes plus 1, so each return into the Wait moves it",
         lambda wf: nodes_of(wf)[WAIT]["parameters"].update(limitType="afterTimeInterval", resumeAmount=CONFIG["approval"]["expires_in_minutes"] + 1, resumeUnit="minutes")),
        ("the end is a time interval and the wait_until is kept beside it", set_parameter(WAIT, "limitType", "afterTimeInterval")),
        ("the end is a fixed time written in the node", set_parameter(WAIT, "maxDateAndTime", "2026-01-15T03:12:44Z")),
        ("the end is the wait_until of Variants input", swap(WAIT, "maxDateAndTime", "$('Build approvals')", "$('Variants input')")),
        ("the end is the expires_at of the first request and not wait_until", swap(WAIT, "maxDateAndTime", "output.wait_until", "output.requests[0].expires_at")),
        ("the end is now plus a limit, so it moves on each return", set_parameter(WAIT, "maxDateAndTime", "={{ $now.plus({ minutes: 121 }).toISO() }}")),
        ("no limit", set_parameter(WAIT, "limitWaitTime", False)),
        ("the Wait answers at once, so the signer never learns a refusal (no Respond node)", set_parameter(WAIT, "responseMode", "onReceived")),
        ("the Wait answers with the last node", set_parameter(WAIT, "responseMode", "lastNode")),
        ("the Wait has no response mode", lambda wf: nodes_of(wf)[WAIT]["parameters"].pop("responseMode")),
        ("a webhook suffix", set_parameter(WAIT, "options", {"webhookSuffix": "approve"})),
        ("it waits for a time and not for a call", set_parameter(WAIT, "resume", "timeInterval")),
        ("another credential type", set_key(WAIT, "credentials", {"httpHeaderAuth": {"id": "approverKey0001", "name": "Approver key"}})),
        ("another credential name", set_key(WAIT, "credentials", {"jwtAuth": {"id": "approverKey0001", "name": "Approver key (HS256)"}})),
    ],
    "wait_state": [
        ("Wait state keeps the whole item, headers and all (R1 of field-2)", set_parameter(WAIT_STATE, "includeOtherFields", True)),
        ("Wait state keeps the headers", lambda wf: nodes_of(wf)[WAIT_STATE]["parameters"]["assignments"]["assignments"].append(
            {"id": "00000000-0000-5000-8000-000000000001", "name": "headers", "value": "={{ $json.headers }}", "type": "object"})),
        ("Wait state keeps the headers and nothing else", set_row(WAIT_STATE, "waiting_for_approval", "={{ $json.headers }}")),
        ("Wait state keeps two fields", lambda wf: nodes_of(wf)[WAIT_STATE]["parameters"]["assignments"]["assignments"].append(
            {"id": "00000000-0000-5000-8000-000000000002", "name": "run_key", "value": "x", "type": "string"})),
        ("Wait state is not a Set step", set_key(WAIT_STATE, "type", "n8n-nodes-base.noOp")),
        ("the refused answer goes back into the Wait and skips Wait state", relink(REFUSED, [WAIT])),
        ("a true Any approval? goes into the Wait and skips Wait state", relink("Any approval?", [WAIT], ["No approval to wait for"])),
        ("Check resume goes back into the Wait and skips Wait state", relink(CHECK_RESUME, [RESUME, WAIT])),
        ("Wait state feeds Answer came? and skips the Wait", relink(WAIT_STATE, [ANSWER_CAME])),
        ("a second way into the Wait from Run finished", relink("Run finished", ["Any approval?", WAIT])),
    ],
    "answer_came": [
        ("Answer came? reads the body", cond(ANSWER_CAME, "$json.headers", "$json.body")),
        ("Answer came? reads the claims", cond(ANSWER_CAME, "$json.headers", "$json.jwtPayload")),
        ("Answer came? reads the headers of the first run of the Wait", cond(ANSWER_CAME, "$json.headers", "$('Wait for approval').first().json.headers")),
        ("Answer came? branches on continue", lambda wf: nodes_of(wf)[ANSWER_CAME]["parameters"]["conditions"]["conditions"][0].update(
            leftValue="={{ $json.output?.continue === true }}", operator=dict(TRUE_OP))),
        ("Answer came? tests for the headers being missing", set_operation(ANSWER_CAME, "notExists")),
        ("the branches of Answer came? are swapped", relink(ANSWER_CAME, [NO_ANSWER], [CHECK_RESUME])),
        ("a true Answer came? goes to Check resume and to the Decide input, no answer", relink(ANSWER_CAME, [CHECK_RESUME, NO_ANSWER], [NO_ANSWER])),
        ("a false Answer came? goes to Check resume", relink(ANSWER_CAME, [CHECK_RESUME], [CHECK_RESUME])),
        ("a true Answer came? goes to the signed Decide input", relink(ANSWER_CAME, [SIGNED], [NO_ANSWER])),
        ("a true Answer came? goes to Resume?", relink(ANSWER_CAME, [RESUME], [NO_ANSWER])),
    ],
    "check_resume": [
        ("Check resume is a GET", set_parameter(CHECK_RESUME, "method", "GET")),
        ("Check resume calls the decide step", swap(CHECK_RESUME, "url", "approval-check-resume", "morning-check-approval-decide")),
        ("Check resume sends the token from the body", swap(CHECK_RESUME, "jsonBody", "$json.headers.authorization", "$json.body.token")),
        ("Check resume sends the token from the query", swap(CHECK_RESUME, "jsonBody", "$json.headers.authorization ?? null", "$json.query.token ?? null")),
        ("Check resume lets a missing header be undefined, so the key is dropped", swap(CHECK_RESUME, "jsonBody", "authorization ?? null", "authorization")),
        ("Check resume sends the requests from Variants input", swap(CHECK_RESUME, "jsonBody", "$('Build approvals')", "$('Variants input')")),
        ("Check resume sends the body of the call twice, and the last wins", swap(CHECK_RESUME, "jsonBody", " body: $json.body ?? null,", " body: $json.body ?? null, body: null,")),
        ("Check resume drops the body (#521), so a body token that differs from the header is never seen", swap(CHECK_RESUME, "jsonBody", " body: $json.body ?? null,", "")),
        ("Check resume lets a missing body be undefined, so the key is dropped", swap(CHECK_RESUME, "jsonBody", "body: $json.body ?? null", "body: $json.body")),
        ("Check resume sends the query as the body", swap(CHECK_RESUME, "jsonBody", "body: $json.body ?? null", "body: $json.query ?? null")),
        ("Check resume sends the requests twice, and the last wins", swap(CHECK_RESUME, "jsonBody", " }) }}", ", requests: [] }) }}")),
        ("Check resume spreads the item into its body", swap(CHECK_RESUME, "jsonBody", "{ authorization", "{ ...$json, authorization")),
        ("Check resume sends no requests", swap(CHECK_RESUME, "jsonBody", ", requests: $('Build approvals').first().json.output.requests", "")),
        ("Check resume waits only the 45 seconds of the entry", lambda wf: nodes_of(wf)[CHECK_RESUME]["parameters"]["options"].update(timeout=45000)),
        ("Check resume is retried", set_key(CHECK_RESUME, "retryOnFail", True)),
        ("Check resume has maxTries", set_key(CHECK_RESUME, "maxTries", 3)),
        ("Resume? lets a missing continue through", cond(RESUME, "=== true", "!== false")),
        ("Resume? reads the status and not continue", cond(RESUME, "continue === true", "status === 'ok'")),
        ("Resume? reads the answer of Build approvals", cond(RESUME, "$json.output", "$('Build approvals').first().json.output")),
        ("Resume? tests for false", set_operation(RESUME, "false")),
        ("the branches of Resume? are swapped", relink(RESUME, [REFUSED], [ACCEPTED])),
        ("Resume? true goes to both answers", relink(RESUME, [ACCEPTED, REFUSED], [REFUSED])),
        ("Check resume is fed by the Wait as well", relink(WAIT, [ANSWER_CAME, CHECK_RESUME])),
        ("Check resume goes to Resume? directly, so a size refusal reads as the last check (GW28)", relink(CHECK_RESUME, [RESUME])),
        ("Check resume, checked? reads an output and not the size refusal (GW29)", cond(CHECKED_IF, "$json.refused !== 'body_too_large'", "$json.output != null")),
        ("Check resume, checked? is always true", cond(CHECKED_IF, "$json.refused !== 'body_too_large'", "true")),
        ("the branches of Check resume, checked? are swapped", relink(CHECKED_IF, [RESUME], [CHECKED])),
        ("Check resume, checked leads nowhere, so a check that ran ends the wait", relink(CHECKED)),
        ("Check resume, checked? goes to Resume? both ways and Check resume, checked is fed by nothing", relink(CHECKED_IF, [RESUME], [RESUME])),
    ],
    "respond": [
        ("the accepted answer is a 403", lambda wf: nodes_of(wf)[ACCEPTED]["parameters"]["options"].update(responseCode=403)),
        ("the refused answer is a 200, so the signer prints success for a refused claim", lambda wf: nodes_of(wf)[REFUSED]["parameters"]["options"].update(responseCode=200)),
        ("the refused answer is a 401", lambda wf: nodes_of(wf)[REFUSED]["parameters"]["options"].update(responseCode=401)),
        ("the refused answer has no code", set_parameter(REFUSED, "options", {})),
        ("the refused answer is no Respond step", set_key(REFUSED, "type", "n8n-nodes-base.set")),
        ("the refused answer leads to the Wait and skips Wait state", relink(REFUSED, [WAIT])),
        ("the refused answer leads nowhere, so the run ends", relink(REFUSED)),
        ("the refused answer leads to Wait state and Decide", relink(REFUSED, [WAIT_STATE, "Decide"])),
        ("the refused answer leaves out the status of Check resume (R2)", swap(REFUSED, "responseBody", "status: $json.output?.status ?? $json.status ?? 'error', ", "")),
        ("the refused answer leaves out the reasons (R2)", swap(REFUSED, "responseBody", ", reasons: $json.output?.reasons ?? [$json.error ?? 'approval-check-resume gave no answer']", "")),
        ("the refused answer gives a fixed status", swap(REFUSED, "responseBody", "$json.output?.status ?? $json.status ?? 'error'", "'refused'")),
        ("the refused answer gives no error text of a call that threw (R2)", swap(REFUSED, "responseBody", "[$json.error ?? 'approval-check-resume gave no answer']", "[]")),
        ("the refused answer reads the reasons from the Wait item", swap(REFUSED, "responseBody", "$json.output?.reasons", "$('Wait for approval').last().json.reasons")),
        ("the refused answer adds a key", swap(REFUSED, "responseBody", " }) }}", ", token: $json.authorization }) }}")),
        ("the refused answer writes reasons twice", swap(REFUSED, "responseBody", " }) }}", ", reasons: [] }) }}")),
        ("the accepted answer leads to Decide and skips the signed input", relink(ACCEPTED, ["Decide"])),
        ("the accepted answer leads to Wait state", relink(ACCEPTED, [WAIT_STATE])),
        ("the accepted answer is also fed by Answer came?", relink(ANSWER_CAME, [CHECK_RESUME, ACCEPTED], [NO_ANSWER])),
    ],
    "decide_input": [
        ("the claims come from the body", set_row(SIGNED, "jwt_payload", "={{ $('Wait for approval').last().json.body.jwt_payload }}")),
        ("the claims come from jwtPayload of the Wait and not from Check resume", set_row(SIGNED, "jwt_payload", "={{ $('Wait for approval').last().json.jwtPayload ?? null }}")),
        ("the claims come from the item before, not named Check resume", set_row(SIGNED, "jwt_payload", "={{ $json.output.jwt_payload }}")),
        ("the claims come from Check resume but not its output", set_row(SIGNED, "jwt_payload", "={{ $('Check resume').first().json.jwt_payload }}")),
        ("the claims come from the query", set_row(SIGNED, "jwt_payload", "={{ $('Check resume').first().json.output.jwt_payload ?? $('Wait for approval').last().json.query.claims }}")),
        ("the claims are an empty object when the wait ran out", set_row(NO_ANSWER, "jwt_payload", "={{ {} }}")),
        ("the no answer input keeps the claims of Check resume", set_row(NO_ANSWER, "jwt_payload", "={{ $('Check resume').first().json.output.jwt_payload ?? null }}")),
        ("the no answer input drops resume_check, so decide cannot say that an answer was refused (#285)", drop_row(NO_ANSWER, "resume_check")),
        ("resume_check is the first run of Check resume and not the last", set_row(NO_ANSWER, "resume_check", "={{ $('Check resume').isExecuted ? ($('Check resume').last(0, 0).json.output ?? null) : null }}")),  # #426: n8n reads the first run with last(0, 0), and .first() reads the latest one
        ("resume_check reads Check resume when it did not run", set_row(NO_ANSWER, "resume_check", "={{ $('Check resume').last().json.output ?? null }}")),
        ("resume_check reads the last run of Check resume, which a size refusal replaces (GW28)", set_row(NO_ANSWER, "resume_check", OLD_RESUME_CHECK)),
        ("resume_check is the whole answer of the runner and not its output", set_row(NO_ANSWER, "resume_check", "={{ $('Check resume').isExecuted ? $('Check resume').last().json : null }}")),
        ("resume_check is the Wait item, which the caller writes", set_row(NO_ANSWER, "resume_check", "={{ $('Wait for approval').last().json.body ?? null }}")),
        ("the no answer input keeps the token of the Wait", set_row(NO_ANSWER, "authorization", "={{ $('Wait for approval').last().json.headers?.authorization ?? null }}")),
        ("the token comes from the body", set_row(SIGNED, "authorization", "={{ $('Wait for approval').last().json.body.token }}")),
        ("the token comes from the header only (#521), so an answer with no header reaches Decide with no token",
         set_row(SIGNED, "authorization", "={{ $('Wait for approval').last().json.headers.authorization }}")),
        ("the token comes from the body first (#521), so two different tokens give Decide the body's",
         set_row(SIGNED, "authorization", BODY_FIRST)),
        ("the token of the body is sent without Bearer (#521)",
         set_row(SIGNED, "authorization", "={{ $('Wait for approval').last().json.headers.authorization ?? $('Wait for approval').last().json.body.token }}")),
        ("the token comes from the query", set_row(SIGNED, "authorization", "={{ $('Wait for approval').last().json.query.token }}")),
        ("the token comes from another header", set_row(SIGNED, "authorization", "={{ $('Wait for approval').last().json.headers['x-approval'] }}")),
        ("the token comes from the first run of the Wait, not the latest", set_row(SIGNED, "authorization", "={{ $('Wait for approval').first().json.headers.authorization }}")),
        ("the requests come from the body", set_row(SIGNED, "requests", "={{ $json.body.requests }}")),
        ("the requests come from Variants input", set_row(SIGNED, "requests", "={{ $('Variants input').first().json.output.requests }}")),
        ("the no answer requests come from Variants input", set_row(NO_ANSWER, "requests", "={{ $('Variants input').first().json.output.requests }}")),
        ("Decide sends more than Decide input gives", swap("Decide", "jsonBody", "JSON.stringify($json)", "JSON.stringify({ ...$json, report_dir: 'reports' })")),
        ("a node after the Wait reads the body", set_row("Fix tests", "fix_tests", "={{ $('Wait for approval').first().json.body.fix_tests ?? [] }}")),
        ("Write fix results reads the query", swap("Write fix results", "jsonBody", "run_at: $('Settings').first().json.run_at", "run_at: $('Wait for approval').first().json.query.run_at")),
        ("the refused answer reads the body", swap(REFUSED, "responseBody", "$json.error", "$('Wait for approval').last().json.body.error")),
    ],
    "fix_loop": [
        ("the loop takes two items for each pass", set_parameter(LOOP_A, "batchSize", 2)),
        ("the branches of Any approved? are swapped", relink("Any approved?", ["Fix tests"], ["Each approved"])),
        ("Decide feeds the loop and skips Any approved?", relink("Decide", ["Any approved?", "Each approved"])),
        ("the fix test gets the whole decide answer", swap("Fix test", "jsonBody", "JSON.stringify($json)", "JSON.stringify($('Decide').first().json.output)")),
        ("the fix test gets a result_dir", swap("Fix test", "jsonBody", "JSON.stringify($json)", "JSON.stringify({ ...$json, result_dir: 'results' })")),
        ("the fix test gets the first entry for each pass", swap("Fix test", "jsonBody", "JSON.stringify($json)", "JSON.stringify($('Each approved').first().json)")),
        ("the fix test is called once, before the loop", relink("Each approved", ["Fix test"])),
        ("the record does not go back to the loop", relink("Fix test record", ["All fix tests"])),
        ("the loop splits the decisions and not approved", set_parameter("Each approved", "fieldToSplitOut", "output.decisions")),
        ("the split keeps the other fields of the decide answer", set_parameter("Each approved", "include", "allOtherFields")),
        ("Any approved? tests for false (P05 of the review of PR 139)", set_operation("Any approved?", "false")),
    ],
    "fix_pairing": [
        ("the record names the request of the first pass", set_row("Fix test record", "request_id", "={{ $('Loop over approved').first().json.request_id }}")),
        ("the record takes the request id from the text of the output", set_row("Fix test record", "request_id", "={{ $json.output.request_id }}")),
        ("the record keeps the output only, so a refusal of the runner is lost", set_row("Fix test record", "fix_test", "={{ $json.output }}")),
        ("the records are collected under another field", set_parameter("All fix tests", "destinationFieldName", "records")),
        ("nothing approved gives no list", set_row("Fix tests", "fix_tests", "={{ $json.fix_tests }}")),
    ],
    "fixes_report": [
        ("the false way skips Fix tests", relink("Any approved?", ["Each approved"], ["Write fix results"])),
        ("the true way skips Fix tests", relink("All fix tests", ["Write fix results"])),
        ("Fix tests feeds nothing", relink("Fix tests")),
        ("Write fix results reads the aggregate, which the false way never runs", swap("Write fix results", "jsonBody", "$('Fix tests').first().json.fix_tests", "$('All fix tests').first().json.fix_tests")),
        ("Write fix results is the step with the ledger", swap("Write fix results", "url", "morning-check-write-report", "morning-check-write-report-with-ledger")),
        ("the fixes mode is left out", swap("Write fix results", "jsonBody", "mode: 'fixes', ", "")),
        ("run_key is left out", swap("Write fix results", "jsonBody", "run_key: $('Settings').first().json.run_key, ", "")),
        ("resume_url is left out, so an old wait could write over a later run's night (#153)", swap("Write fix results", "jsonBody", "resume_url: $execution.resumeUrl, ", "")),
        ("resume_url is a fixed link (#153)", swap("Write fix results", "jsonBody", "resume_url: $execution.resumeUrl", "resume_url: 'http://127.0.0.1:5678/webhook-waiting/1'")),
        ("the decide answer is the input of the decide step", swap("Write fix results", "jsonBody", "decide: $('Decide').first().json", "decide: $('Decide input').first().json")),
        ("run_key is the key of the ledger (P06)", swap("Write fix results", "jsonBody", "run_key: $('Settings').first().json.run_key", "run_key: $('Settings').first().json.ledger_run_key")),
        ("run_at is the time of the retry, so a retry no longer matches (P07)", swap("Write fix results", "jsonBody", "run_at: $('Settings').first().json.run_at", "run_at: $now.toUTC().toISO()")),
    ],
    "fixes_written": [
        ("Write fix results ends the branch with nothing after it", relink("Write fix results")),
        ("Write fix results goes straight to the true end", relink("Write fix results", ["Fixes written"])),
        ("the branches of Fixes written? are swapped", relink("Fixes written?", ["Fixes not written"], ["Fixes written"])),
        ("the false way goes to the true end, so a failed write ends well", relink("Fixes written?", ["Fixes written"], ["Fixes written"])),
        ("Fixes written? lets a missing continue through", cond("Fixes written?", "=== true", "!== false")),
        ("Fixes written? reads the status and not continue", cond("Fixes written?", "continue === true", "status === 'ok'")),
        ("Fixes written? reads the answer of Write report", cond("Fixes written?", "$json.output", "$('Write report').first().json.output")),
        ("Fixes not written is a Set step and not a stop", set_key("Fixes not written", "type", "n8n-nodes-base.set")),
        ("Fixes not written says what the write of the first report answered", swap("Fixes not written", "errorMessage", "$('Write fix results')", "$('Write report')")),
        ("Fixes not written says what the stop step itself got", set_parameter("Fixes not written", "errorMessage", "={{ 'The fixes report was not written: ' + JSON.stringify($json).slice(0, 300) }}")),
        ("the false way goes to the finish call of the first report", relink("Fixes written?", ["Fixes written"], ["Finish run, failed"])),
        ("Fixes tests feeds the If too", relink("Fix tests", ["Write fix results", "Fixes written?"])),
    ],
    "retry": [
        ("no retry on Write report", set_key("Write report", "retryOnFail", False)),
        ("one try on Write report", set_key("Write report", "maxTries", 1)),
        ("no retry on Write fix results", set_key("Write fix results", "retryOnFail", False)),
        ("Write report loses its answer to read", set_key("Write report", "onError", "stopWorkflow")),
        ("the fix test is retried", set_key("Fix test", "retryOnFail", True)),
    ],
    # The message each plant of "wiring" gives is pinned in WIRING_MESSAGES.
    "wiring": [
        ("the Wait is switched off, so Decide answers waiting at once (P01)", set_key(WAIT, "disabled", True)),
        ("Fixes written? is switched off, so a failed fixes write is a quiet success (P10)", set_key("Fixes written?", "disabled", True)),
        ("Any approval? has disabled false", set_key("Any approval?", "disabled", False)),
        ("Loop over approved resets on each record (P02)", set_parameter(LOOP_A, "options", {"reset": True})),
        ("Fix test is a GET, which the runner answers with 404 (P03)", set_parameter("Fix test", "method", "GET")),
        ("Decide input, signed passes the body, query and headers of the caller on (P04)", set_parameter(SIGNED, "includeOtherFields", True)),
        ("Decide input, no answer passes the item of the Wait on", set_parameter(NO_ANSWER, "includeOtherFields", True)),
        ("Wait state keeps the whole item, so a wait that ran out passes Answer came? as an answer (R1 of field-2)", set_parameter(WAIT_STATE, "includeOtherFields", True)),
        ("Check resume is retried, and a second try could run after the approver signed again", set_key(CHECK_RESUME, "retryOnFail", True)),
        ("Check resume is a GET", set_parameter(CHECK_RESUME, "method", "GET")),
        ("Check resume is switched off, so a token goes unchecked", set_key(CHECK_RESUME, "disabled", True)),
        ("Resume? is switched off, so a refused claim passes", set_key(RESUME, "disabled", True)),
        ("Answer came? is switched off", set_key(ANSWER_CAME, "disabled", True)),
        ("the refused answer is switched off, so the signer waits for an answer that never comes", set_key(REFUSED, "disabled", True)),
        ("Write report is a GET", set_parameter("Write report", "method", "GET")),
        ("Query variants is a PUT", set_parameter("Query variants", "method", "PUT")),
        ("Fixes not written says nothing of the write", set_parameter("Fixes not written", "errorMessage", "The fixes report was not written")),
        ("Each variants input keeps the other fields", set_parameter("Each variants input", "include", "allOtherFields")),
        ("Fix test runs once, so a loop tests only the first approved request (plant 07 of the review of PR 160)", set_key("Fix test", "executeOnce", True)),
        ("Fix test loses its onError, so n8n stops at a refusal of the runner", drop_key("Fix test", "onError")),
        ("Fixes not written continues on an error, so a failed fixes write is a quiet success (Q5 of field-2)", set_key("Fixes not written", "onError", "continueRegularOutput")),
        ("Fixes not written has continueOnFail (field-2)", set_key("Fixes not written", "continueOnFail", True)),
        ("Report not written, an older stop, continues on an error", set_key("Report not written", "onError", "continueRegularOutput")),
        ("Run window failed, an older stop, has continueOnFail", set_key("Run window failed", "continueOnFail", True)),
    ],
}

WIRING_MESSAGES = {
    "the Wait is switched off, so Decide answers waiting at once (P01)": ["Wait for approval has disabled, and only the schedule trigger may",
                                                                   "Wait for approval is not the node that was pinned for it, apart from id and position"],
    "Fixes written? is switched off, so a failed fixes write is a quiet success (P10)": ["Fixes written? has disabled, and only the schedule trigger may",
                                                                   "Fixes written? is not the node that was pinned for it, apart from id and position"],
    "Any approval? has disabled false": ["Any approval? has disabled, and only the schedule trigger may",
                                                                   "Any approval? is not the node that was pinned for it, apart from id and position"],
    "Loop over approved resets on each record (P02)": ["Loop over approved is not the node that was pinned for it, apart from id and position"],
    "Fix test is a GET, which the runner answers with 404 (P03)": ["Fix test calls the runner with the method GET and not POST",
                                                                   "Fix test is not the node that was pinned for it, apart from id and position"],
    "Decide input, signed passes the body, query and headers of the caller on (P04)": [f"{SIGNED} is not the node that was pinned for it, apart from id and position"],
    "Decide input, no answer passes the item of the Wait on": [f"{NO_ANSWER} is not the node that was pinned for it, apart from id and position"],
    "Wait state keeps the whole item, so a wait that ran out passes Answer came? as an answer (R1 of field-2)": [NOT_PINNED.format(WAIT_STATE)],
    "Check resume is retried, and a second try could run after the approver signed again": [NOT_PINNED.format(CHECK_RESUME)],
    "Check resume is a GET": ["Check resume calls the runner with the method GET and not POST", NOT_PINNED.format(CHECK_RESUME)],
    "Check resume is switched off, so a token goes unchecked": ["Check resume has disabled, and only the schedule trigger may", NOT_PINNED.format(CHECK_RESUME)],
    "Resume? is switched off, so a refused claim passes": ["Resume? has disabled, and only the schedule trigger may", NOT_PINNED.format(RESUME)],
    "Answer came? is switched off": ["Answer came? has disabled, and only the schedule trigger may", NOT_PINNED.format(ANSWER_CAME)],
    "the refused answer is switched off, so the signer waits for an answer that never comes":
        [f"{REFUSED} has disabled, and only the schedule trigger may", NOT_PINNED.format(REFUSED)],
    "Write report is a GET": ["Write report calls the runner with the method GET and not POST"],
    "Query variants is a PUT": ["Query variants calls the runner with the method PUT and not POST",
                                "Query variants is not the node that was pinned for it, apart from id and position"],
    "Fixes not written says nothing of the write": ["Fixes not written is not the node that was pinned for it, apart from id and position"],
    "Each variants input keeps the other fields": ["Each variants input is not the node that was pinned for it, apart from id and position"],
    "Fix test runs once, so a loop tests only the first approved request (plant 07 of the review of PR 160)":
        ["Fix test is not the node that was pinned for it, apart from id and position"],
    "Fix test loses its onError, so n8n stops at a refusal of the runner": ["Fix test is not the node that was pinned for it, apart from id and position"],
    "Fixes not written continues on an error, so a failed fixes write is a quiet success (Q5 of field-2)":
        ["Fixes not written is a stop and has onError, so the run could go on past it",
         "Fixes not written is not the node that was pinned for it, apart from id and position"],
    "Fixes not written has continueOnFail (field-2)":
        ["Fixes not written is a stop and has continueOnFail, so the run could go on past it",
         "Fixes not written is not the node that was pinned for it, apart from id and position"],
    "Report not written, an older stop, continues on an error": ["Report not written is a stop and has onError, so the run could go on past it"],
    "Run window failed, an older stop, has continueOnFail": ["Run window failed is a stop and has continueOnFail, so the run could go on past it"],
}


# The whole fix-test entry (issue 156). The limit is the 300 seconds of the sqlcmd call, the 30 seconds of the signature check and 15 seconds
# for start-up, the claim and the result file. A step killed after its claim leaves an approval that cannot be used again.
FIX_TEST_ENTRY = {"name": "fix-test", "command": ["python", "components/fix-test/fix_test.py"], "timeout_seconds": 345}


def settings_problems(steps, config, sqlcmd_limit=fix_test.DEFAULT_TIMEOUT_SECONDS, openssl_limit=fix_test.OPENSSL_TIMEOUT_SECONDS):
    """The fix test reads the settings file that config.json names in fix_test.settings_file, the file the decide step reads (the key
    owner and the folder of the claims). The runner starts a command with no shell, so a ~ in an argument stays a ~. Its time limit is
    over the 300 seconds that the fix test gives its one sqlcmd call by default."""
    problems = []
    entries = [s for s in steps if s["name"] == "fix-test"]
    if len(entries) != 1:
        return ["steps.json has no single fix-test entry"]
    command = entries[0]["command"]
    if command[:2] != ["python", "components/fix-test/fix_test.py"]:
        problems.append("the entry does not run fix_test.py")
    read = Path(command[command.index("--settings") + 1]) if "--settings" in command else fix_test.default_settings_path()
    named = approval_decide.settings_path(config["fix_test"]["settings_file"])
    if read != named:
        problems.append(f"the fix test reads {read} and the decide step reads {named}")
    if entries[0]["timeout_seconds"] <= fix_test.DEFAULT_TIMEOUT_SECONDS:
        problems.append("the time limit of the entry is not over the default time limit of the fix test")
    if entries[0]["timeout_seconds"] < sqlcmd_limit + openssl_limit + fix_test.START_UP_MARGIN_SECONDS:
        problems.append("the time limit of the entry is under the sqlcmd limit of the fix test, its openssl limit and 15 seconds")
    if entries[0] != FIX_TEST_ENTRY:
        problems.append("the fix-test entry is not the one that was pinned")
    return problems


def in_steps(change):
    def planted(steps, config):
        change([s for s in steps if s["name"] == "fix-test"][0])
    return planted


def other_settings_in_config(steps, config):
    config["fix_test"]["settings_file"] = "~/.step-runner/other.json"


STEP_PLANTS = [
    ("config.json names another settings file", other_settings_in_config),
    ("the entry names the file with a ~ that the runner does not expand", in_steps(lambda s: s["command"].extend(["--settings", "~/.step-runner/fix-test.json"]))),
    ("the entry names another file", in_steps(lambda s: s["command"].extend(["--settings", str(Path.home() / "elsewhere" / "fix-test.json")]))),
    ("the entry runs another script", in_steps(lambda s: s["command"].__setitem__(1, "components/fix-test/install.sql"))),
    ("the time limit is the default limit of the fix test", in_steps(lambda s: s.__setitem__("timeout_seconds", fix_test.DEFAULT_TIMEOUT_SECONDS))),
    ("the time limit is 301 seconds, over the default and with no margin (P08)", in_steps(lambda s: s.__setitem__("timeout_seconds", 301))),
    ("the command gets a - and every fix test answers precondition (P09)", in_steps(lambda s: s["command"].append("-"))),
]

# The two plants that only the pin of the entry fails (the 301 seconds also leaves no margin), and what they say.
MARGIN_MESSAGE = "the time limit of the entry is under the sqlcmd limit of the fix test, its openssl limit and 15 seconds"
STEP_MESSAGES = {
    STEP_PLANTS[-2][0]: [MARGIN_MESSAGE, "the fix-test entry is not the one that was pinned"],
    STEP_PLANTS[-1][0]: ["the fix-test entry is not the one that was pinned"],
}


class ApprovalWait(unittest.TestCase):
    """The approval branch after the report: the wait for a signed answer, the decide step, the fix test for each approved request, and
    the record of the fixes. The wiring holds no logic. The settings file of the fix test and the Approver key credential are outside
    the export, so only a live run covers what they hold."""

    def test_decide_is_called_only_when_build_gave_a_request(self):
        self.assertEqual(decide_path_problems(WORKFLOW), [])

    def test_a_token_reaches_decide_only_through_check_resume_and_a_true_resume(self):
        self.assertEqual(decide_path_problems(WORKFLOW), [])

    def test_the_wait_is_a_post_with_jwt_authentication_no_suffix_an_end_at_wait_until_and_an_answer_through_respond_to_webhook(self):
        self.assertEqual(wait_problems(WORKFLOW), [])
        self.assertNotIn("resumeAmount", NODES[WAIT]["parameters"])

    def test_every_way_into_the_wait_runs_through_wait_state_which_keeps_one_field_that_is_not_headers(self):
        self.assertEqual(wait_state_problems(WORKFLOW), [])

    def test_answer_came_branches_on_the_headers_being_there_and_a_true_answer_goes_to_check_resume(self):
        self.assertEqual(answer_came_problems(WORKFLOW), [])

    def test_check_resume_sends_the_header_and_the_requests_and_resume_branches_on_continue(self):
        self.assertEqual(check_resume_problems(WORKFLOW), [])

    def test_a_refused_answer_gives_the_status_and_reasons_of_check_resume_and_goes_back_to_wait_state(self):
        self.assertEqual(respond_problems(WORKFLOW), [])

    def test_decide_input_reads_the_claims_only_from_jwtpayload_and_nothing_after_the_wait_reads_body_or_query(self):
        self.assertEqual(decide_input_problems(WORKFLOW), [])

    def test_the_fix_test_is_reached_only_through_any_approved_inside_a_loop_of_batch_size_1(self):
        self.assertEqual(fix_loop_problems(WORKFLOW), [])

    def test_each_fix_test_is_paired_with_the_request_of_its_own_pass(self):
        self.assertEqual(fix_pairing_problems(WORKFLOW), [])

    def test_write_fix_results_is_reached_from_both_branches_and_every_path_after_the_wait_goes_through_it(self):
        self.assertEqual(fixes_report_problems(WORKFLOW), [])

    def test_a_fixes_report_that_was_not_written_ends_the_n8n_run_as_failed(self):
        self.assertEqual(fixes_written_problems(WORKFLOW), [])
        self.assertEqual(NODES["Fixes not written"]["type"], "n8n-nodes-base.stopAndError")

    def test_the_two_report_writes_are_retried_and_no_other_call_is(self):
        self.assertEqual(retry_problems(WORKFLOW), [])

    def test_the_four_calls_are_runner_steps_with_the_key_an_answer_to_read_and_a_wait_over_the_limit(self):
        for name, step in (("Check resume", "approval-check-resume"), ("Decide", "morning-check-approval-decide"), ("Fix test", "fix-test"), ("Write fix results", "morning-check-write-report")):
            with self.subTest(step=name):
                n = NODES[name]
                self.assertEqual(n["parameters"]["url"], RUNNER_URL + step)
                self.assertEqual(n["credentials"], {"httpHeaderAuth": {"id": "stepRunnerKey0001", "name": "Step runner key"}})
                self.assertEqual(n.get("onError"), "continueRegularOutput")
                self.assertGreater(n["parameters"]["options"]["timeout"], LIMITS[step] * 1000)

    def test_the_fix_test_reads_the_settings_file_that_config_json_names_and_has_a_limit_over_its_default(self):
        steps = json.loads((ROOT / "engines" / "step-runner" / "steps.json").read_text(encoding="utf-8"))["steps"]
        self.assertEqual(settings_problems(steps, CONFIG), [])

    def test_every_planted_defect_of_the_steps_file_fails_its_case(self):
        steps = json.loads((ROOT / "engines" / "step-runner" / "steps.json").read_text(encoding="utf-8"))["steps"]
        for what, plant in STEP_PLANTS:
            with self.subTest(plant=what):
                copy_steps, copy_config = json.loads(json.dumps(steps)), json.loads(json.dumps(CONFIG))
                plant(copy_steps, copy_config)
                self.assertNotEqual((copy_steps, copy_config), (steps, CONFIG))
                self.assertNotEqual(settings_problems(copy_steps, copy_config), [])
                if what in STEP_MESSAGES:
                    self.assertEqual(settings_problems(copy_steps, copy_config), STEP_MESSAGES[what])

    def test_the_limit_of_the_entry_covers_the_sqlcmd_limit_the_openssl_limit_and_15_seconds_whichever_of_them_the_fix_test_raises(self):
        steps = json.loads((ROOT / "engines" / "step-runner" / "steps.json").read_text(encoding="utf-8"))["steps"]
        self.assertEqual(settings_problems(steps, CONFIG, 300, 30), [])
        # X1 and X2 of field-2: the fix test raises the limit of its sqlcmd call to 330, or of its openssl call to 60
        self.assertEqual(settings_problems(steps, CONFIG, 330, 30), [MARGIN_MESSAGE])
        self.assertEqual(settings_problems(steps, CONFIG, 300, 60), [MARGIN_MESSAGE])
        # The three parts named in fix_test.py add up to the pinned entry, so a margin that is cut to 0 or raised is seen (#175, #158). The
        # check above is only a floor, and 300 + 30 + 0 is still under 345.
        self.assertEqual(fix_test.DEFAULT_TIMEOUT_SECONDS + fix_test.OPENSSL_TIMEOUT_SECONDS + fix_test.START_UP_MARGIN_SECONDS,
                         FIX_TEST_ENTRY["timeout_seconds"])

    def test_the_openssl_call_of_the_fix_test_uses_the_limit_that_the_entry_is_checked_against(self):
        seen = {}

        def fake_run(command, **kwargs):
            seen.update(kwargs)

        real = fix_test.subprocess.run
        fix_test.subprocess.run = fake_run
        try:
            fix_test.run_openssl(["openssl", "version"])
        finally:
            fix_test.subprocess.run = real
        self.assertEqual(seen["timeout"], fix_test.OPENSSL_TIMEOUT_SECONDS)

    def test_no_node_but_the_schedule_trigger_has_disabled_every_runner_call_is_a_post_and_each_added_node_is_its_pinned_node_without_id_and_position(self):
        self.assertEqual(wiring_problems(WORKFLOW), [])
        self.assertEqual(len(NEW_NODES), 35)

    def test_each_plant_of_the_wiring_case_gives_exactly_its_messages(self):
        self.assertEqual(sorted(WIRING_MESSAGES), sorted(what for what, _ in PLANTS_2["wiring"]))
        for what, plant in PLANTS_2["wiring"]:
            with self.subTest(plant=what):
                copy = json.loads(json.dumps(WORKFLOW))
                plant(copy)
                self.assertEqual(wiring_problems(copy), WIRING_MESSAGES[what])

    def test_the_old_nodes_keep_their_places_and_the_new_ones_do_not_share_one(self):
        self.assertEqual(NODES["Run finished"]["position"], [8400, -120])
        self.assertEqual(NODES["Run not finished"]["position"], [8400, 0])
        positions = [tuple(n["position"]) for n in WORKFLOW["nodes"]]
        self.assertEqual(len(positions), len(set(positions)))

    def test_every_planted_defect_fails_the_case_that_names_it(self):
        self.assertEqual(sorted(PLANTS_2), sorted(CASES_2))
        count = 0
        for case, plants in PLANTS_2.items():
            self.assertEqual(CASES_2[case](WORKFLOW), [], case)
            for what, plant in plants:
                with self.subTest(case=case, plant=what):
                    copy = json.loads(json.dumps(WORKFLOW))
                    plant(copy)
                    self.assertNotEqual(copy, WORKFLOW)
                    self.assertNotEqual(CASES_2[case](copy), [])
                    count += 1
        self.assertGreaterEqual(count, 180)


# The six places of a token (#521). The export is data, so the expressions of "Check resume" and "Decide input, signed" are
# run by node (the rest of this file only reads their text), against the component that reads the token of an answer.
NODE = shutil.which("node")
GOOD = "aaaa.bbbb.cccc"
OTHER = "dddd.eeee.ffff"
JS_EVAL = """
const input = JSON.parse(require('fs').readFileSync(0, 'utf8'));
const stepOf = (name) => {
  const item = { json: name === 'Wait for approval' ? input.wait : { output: { requests: [] } } };
  return { first: () => item, last: () => item, isExecuted: input.executed == null || input.executed.includes(name) };
};
const f = new Function('$json', '$', 'return (' + input.expr + ');');
process.stdout.write(JSON.stringify({ value: f(input.wait, stepOf) ?? null }));
"""


def n8n_value(expression, wait, executed=None):
    """The value of an n8n field expression (`={{ ... }}`) for the item that left the Wait: `$json` and the Wait step are `wait`
    (`headers` and `body`), "Build approvals" has no request. node runs the text as the export holds it. `executed` names the steps
    that ran (isExecuted), and every step ran when it is None."""
    assert expression.startswith("={{ ") and expression.endswith(" }}"), expression
    done = subprocess.run([NODE, "-e", JS_EVAL], input=json.dumps({"expr": expression[4:-3], "wait": wait, "executed": executed}), capture_output=True,
                          text=True, timeout=60)
    if done.returncode != 0:
        raise ValueError(done.stderr.strip().splitlines()[-1][:200] if done.stderr.strip() else "node failed")
    return json.loads(done.stdout)["value"]


def bearer(token):
    return "Bearer " + token


# (row, headers of the call, body of the call, the token that Decide gets, None when the night does not act on the answer).
# n8n checks the JWT of the Authorization header at the Wait itself, so an answer with no good header never leaves it.
TOKEN_ROWS = [
    ("(a) header only", {"authorization": bearer(GOOD)}, None, GOOD),
    ("(b) body only, which the Wait refuses for want of a header", {}, {"token": GOOD}, None),
    ("(c) both, the same token", {"authorization": bearer(GOOD)}, {"token": GOOD}, GOOD),
    ("(c) both, the same token, the body as text", {"authorization": bearer(GOOD)}, json.dumps({"token": GOOD}), GOOD),
    ("(d) both, the header good and the body another token", {"authorization": bearer(GOOD)}, {"token": OTHER}, None),
    ("(e) both, the header another token and the body good, which the Wait refuses", {"authorization": bearer(OTHER)}, {"token": GOOD}, None),
    ("(f) neither", {}, None, None),
]
# The value of "Decide input, signed" for an item that has reached it, whatever way it came: what Decide gets from each place.
DECIDE_ROWS = [
    ("no header, the token in the body", {"headers": {}, "body": {"token": GOOD}}, bearer(GOOD)),
    ("no header, the token in a body that is text", {"headers": {}, "body": json.dumps({"token": GOOD})}, bearer(GOOD)),
    ("a header and another token in the body", {"headers": {"authorization": bearer(GOOD)}, "body": {"token": OTHER}}, bearer(GOOD)),
]


def token_place_problems(wf):
    """What reaches Decide for each place of a token, by the expressions of the export: the Wait lets an answer through only with a
    good token in its header (n8n's own check), "Check resume" then judges the answer it is given, as approval-check-resume does
    (the token of the answer_token of the component, which refuses a body token that is not the header's, and a signature that
    is the good token or not), and Decide gets the value of "Decide input, signed" only for a verified answer."""
    problems, nodes = [], nodes_of(wf)
    check_body, signed = nodes[CHECK_RESUME]["parameters"]["jsonBody"], {r["name"]: r["value"] for r in nodes[SIGNED]["parameters"]["assignments"]["assignments"]}
    for row, headers, body, want in TOKEN_ROWS:
        wait = {"headers": headers, "body": body}
        got = None
        try:
            if approval_gate.bearer_token(headers.get("authorization")) == GOOD:
                sent = json.loads(n8n_value(check_body, wait))
                if set(sent) <= {"authorization", "body", "requests"} and "authorization" in sent:
                    token, reasons = approval_gate.answer_token(sent["authorization"], sent.get("body"))
                    if not reasons and token == GOOD:
                        got = approval_gate.bearer_token(n8n_value(signed["authorization"], wait))
        except ValueError as problem:
            problems.append(f"{row}: the expression did not run: {problem}")
            continue
        if got != want:
            problems.append(f"{row}: Decide gets {got!r} and not {want!r}")
    for row, wait, want in DECIDE_ROWS:
        try:
            got = n8n_value(signed["authorization"], wait)
        except ValueError as problem:
            problems.append(f"{row}: the expression did not run: {problem}")
            continue
        if got != want:
            problems.append(f"{row}: Decide input, signed has {got!r} and not {want!r}")
    return problems


TOKEN_PLANTS = [
    ("Check resume drops the body", swap(CHECK_RESUME, "jsonBody", " body: $json.body ?? null,", "")),
    ("Decide input, signed takes the header only", set_row(SIGNED, "authorization", "={{ $('Wait for approval').last().json.headers.authorization }}")),
    ("Decide input, signed takes the body first", set_row(SIGNED, "authorization", BODY_FIRST)),
    ("Decide input, signed gives the token of the body with no Bearer",
     set_row(SIGNED, "authorization", "={{ $('Wait for approval').last().json.headers.authorization ?? $('Wait for approval').last().json.body.token }}")),
]


@unittest.skipUnless(NODE, "node is not on PATH, so the expressions of the export are not run")
class TokenPlaces(unittest.TestCase):
    def test_each_place_of_a_token_gives_decide_the_one_token_that_check_resume_verified(self):
        self.assertEqual(token_place_problems(WORKFLOW), [])

    def test_each_plant_of_the_token_places_gives_exactly_its_messages(self):
        self.assertEqual(sorted(TOKEN_MESSAGES), sorted(what for what, _ in TOKEN_PLANTS))
        for what, plant in TOKEN_PLANTS:
            with self.subTest(plant=what):
                copy = json.loads(json.dumps(WORKFLOW))
                plant(copy)
                self.assertEqual(token_place_problems(copy), TOKEN_MESSAGES[what])


def add_row(node, row, value, kind):
    def planted(wf):
        nodes_of(wf)[node]["parameters"]["assignments"]["assignments"].append(
            {"id": "00000000-0000-5000-8000-000000000576", "name": row, "value": value, "type": kind})
    return planted


# #576: decide is told that the wait ran out by the wiring alone. "Decide input, no answer" is reached only from the end of the Wait
# (a false "Answer came?") and from a night with no approval to wait for, and its flag is whether the Wait ran. A call that came in
# carries the flag in its headers, body and query (CALLED), and none of that reaches it. The real decide then runs with a clock 80
# seconds behind the end of the wait (clock_behind), as a night whose host clock stepped back would.
CALLED = {"headers": {"x-wait-ran-out": "true"}, "body": {"wait_ran_out": True, "ran_out": True}, "query": {"wait_ran_out": "true"}}
WAIT_RAN_OUT_CASES = (("the wait ran and ended with no answer", ["Wait for approval"], ["expired", "expired"]),
                      ("the wait did not run", [], ["waiting", "waiting"]))


def wait_ran_out_problems(wf):
    row = rows_in(wf, NO_ANSWER).get("wait_ran_out")
    if row is None:
        return ["Decide input, no answer has no wait_ran_out"]
    problems = ["Decide input, signed gives wait_ran_out"] if "wait_ran_out" in rows_in(wf, SIGNED) else []
    for what, executed, want in WAIT_RAN_OUT_CASES:
        value = n8n_value(row[0], CALLED, executed)
        got = clock_behind.decide_outcomes({"jwt_payload": None, "authorization": None, "wait_ran_out": value})
        if got != want:
            problems.append(f"{what}: decide gives {got} for wait_ran_out {value!r}, and not {want}")
    return problems


WAIT_RAN_OUT_PLANTS = [
    ("the flag is always true", set_row(NO_ANSWER, "wait_ran_out", "={{ true }}"),
     ["the wait did not run: decide gives ['expired', 'expired'] for wait_ran_out True, and not ['waiting', 'waiting']"]),
    ("the flag is read from the body of the call", set_row(NO_ANSWER, "wait_ran_out", "={{ $('Wait for approval').last().json.body.wait_ran_out === true }}"),
     ["the wait did not run: decide gives ['expired', 'expired'] for wait_ran_out True, and not ['waiting', 'waiting']"]),
    ("the flag is read from the query of the call", set_row(NO_ANSWER, "wait_ran_out", "={{ $('Wait for approval').last().json.query.wait_ran_out === 'true' }}"),
     ["the wait did not run: decide gives ['expired', 'expired'] for wait_ran_out True, and not ['waiting', 'waiting']"]),
    ("the flag is always false", set_row(NO_ANSWER, "wait_ran_out", "={{ false }}"),
     ["the wait ran and ended with no answer: decide gives ['waiting', 'waiting'] for wait_ran_out False, and not ['expired', 'expired']"]),
    ("the flag is left out", drop_row(NO_ANSWER, "wait_ran_out"), ["Decide input, no answer has no wait_ran_out"]),
    ("the signed input gives the flag", add_row(SIGNED, "wait_ran_out", "={{ $('Wait for approval').isExecuted }}", "boolean"),
     ["Decide input, signed gives wait_ran_out"]),
]


@unittest.skipUnless(NODE, "node is not on PATH, so the expressions of the export are not run")
class WaitRanOut(unittest.TestCase):
    def test_a_wait_that_ran_out_ends_each_request_though_the_clock_of_decide_is_behind_and_a_call_cannot_say_it(self):
        self.assertEqual(wait_ran_out_problems(WORKFLOW), [])

    def test_each_plant_of_the_flag_gives_exactly_its_messages(self):
        for what, plant, messages in WAIT_RAN_OUT_PLANTS:
            with self.subTest(plant=what):
                copy = json.loads(json.dumps(WORKFLOW))
                plant(copy)
                self.assertEqual(wait_ran_out_problems(copy), messages)


# GW28 and GW29 (#243): an answer refused for its size before the check ran is no check, so decide gets the last check that ran.
# The approval wait of an export is run offline from "Wait state" (n8n_offline.PausableRun, with the answer of the step that built
# the requests in place): a first answer whose check refuses it, a second answer, then the end of the wait with no answer. The
# runner's 413 carries `refused` body_too_large. A 429 or a 504 has no such marker, so it counts as a check and decide gets null.
FIRST_CHECK = {"status": "ok", "continue": False,
               "output": {"status": "ok", "continue": False, "resume": False, "reasons": ["the first answer is refused by its check"]}}
SECOND_CHECK = {"status": "ok", "continue": False,
                "output": {"status": "ok", "continue": False, "resume": False, "reasons": ["the second answer is refused by its check"]}}
RUNNER_413 = {"status": "error", "continue": False, "error": "the body is over 20000 bytes (max_body_bytes of the runner config)",
              "refused": "body_too_large"}
RUNNER_429 = {"status": "unavailable", "continue": False,
              "error": "step approval-check-resume is already running, the most at once is 1. Try again later"}
RUNNER_504 = {"status": "error", "continue": False, "exit_code": None, "output": None, "stderr_tail": "",
              "error": "step approval-check-resume timed out after 45 s and was killed"}
# (the second round, what the runner answers to the check of the second answer or None when the export makes no call, the body of
# the second answer, what decide gets as resume_check)
SIZE_ROUNDS = [
    ("the runner refuses the check of the second answer for its size", RUNNER_413, "x" * 2000, FIRST_CHECK["output"]),
    ("the runner is busy for the check of the second answer", RUNNER_429, None, None),
    ("the check of the second answer timed out", RUNNER_504, None, None),
    ("the check of the second answer refuses it", SECOND_CHECK, None, SECOND_CHECK["output"]),
]
WAIT_REQUESTS = [{"request_id": "0123456789abcdef", "payload_hash": "aa"}]


class Decided(Exception):
    """The run is stopped at the call of decide, whose body is what the case reads (the fixes report after it is not run)."""


def approval_rounds(wf, after, second, body):
    """The wait of `wf` run offline: the first answer (its check answers FIRST_CHECK), the second answer with `body` (its check
    answers `second`), then the end of the wait, up to the call of decide. `after` is the node whose answer holds the requests and
    `wait_until`. Returns the bodies of the check calls and the bodies that decide got."""
    calls, decided = [], []

    def step(name, sent):
        if name == "approval-check-resume":
            calls.append(sent)
            return json.loads(json.dumps(FIRST_CHECK if len(calls) == 1 else second))
        if name == "morning-check-approval-decide":
            decided.append(sent)
            raise Decided()
        raise RuntimeError(f"the wait called {name}")

    run = n8n_offline.PausableRun(wf, step, lambda tool, arguments: "{}", "42")
    run.seen[after] = {"items": [{"status": "ok", "continue": True,
                                  "output": {"continue": True, "requests": WAIT_REQUESTS, "wait_until": "2026-01-01T01:00:00Z"}}], "executed": True}
    try:
        run.start(WAIT_STATE, [{}])
        for item in ({"headers": {"authorization": "Bearer first.answer.token"}, "body": None},
                     {"headers": {"authorization": "Bearer second.answer.token"}, "body": body}):
            run.resume(False, item)
        run.resume(True, None)
    except Decided:
        pass  # size_refusal_problems names a decide that came before the end of the wait
    finally:
        run.close()
    return calls, decided


def check_label(value):
    for label, check in (("the first check", FIRST_CHECK), ("the second check", SECOND_CHECK)):
        if value == check["output"]:
            return label
    return "null" if value is None else "another value"


def size_refusal_problems(wf, after="Build approvals", rounds=SIZE_ROUNDS):
    """For each second round, the number of check calls (one when the export refuses the body itself) and the resume_check that
    decide gets after the wait ends."""
    problems = []
    for what, second, body, want in rounds:
        calls, decided = approval_rounds(wf, after, second, body)
        made = 1 if second is None else 2
        if len(calls) != made:
            problems.append(f"{what}: {len(calls)} check calls are made, not {made}")
        if len(decided) != 1:
            problems.append(f"{what}: decide is called {len(decided)} times")
        elif decided[0].get("wait_ran_out") is not True:
            problems.append(f"{what}: decide is called before the end of the wait")
        elif check_label(decided[0].get("resume_check")) != check_label(want):
            problems.append(f"{what}: decide gets {check_label(decided[0].get('resume_check'))} as resume_check, not {check_label(want)}")
    return problems


SIZE_413 =SIZE_ROUNDS[0][0] + ": decide gets null as resume_check, not the first check"
SIZE_REFUSED_PLANTS = [
    ("resume_check reads the last run of Check resume, which the 413 replaced (the defect of GW28)", set_row(NO_ANSWER, "resume_check", OLD_RESUME_CHECK), [SIZE_413]),
    ("Check resume, checked? is always true, so the 413 counts as a check", cond(CHECKED_IF, "$json.refused !== 'body_too_large'", "true"), [SIZE_413]),
    ("Check resume, checked? passes only an answer with an output, so a 429 or a 504 keeps the first check (GW29)",
     cond(CHECKED_IF, "$json.refused !== 'body_too_large'", "$json.output != null"),
     [SIZE_ROUNDS[1][0] + ": decide gets the first check as resume_check, not null", SIZE_ROUNDS[2][0] + ": decide gets the first check as resume_check, not null"]),
    ("Check resume goes to Resume? directly, so Check resume, checked never runs", relink(CHECK_RESUME, [RESUME]),
     [SIZE_413, SIZE_ROUNDS[3][0] + ": decide gets null as resume_check, not the second check"]),
]


@unittest.skipUnless(NODE, "node is not on PATH, so the expressions of the export are not run")
class SizeRefusedCheck(unittest.TestCase):
    def test_a_check_refused_for_its_size_never_replaces_the_check_before_it_and_any_other_answer_does(self):
        self.assertEqual(size_refusal_problems(WORKFLOW), [])

    def test_each_plant_of_the_size_refusal_gives_exactly_its_messages(self):
        for what, plant, messages in SIZE_REFUSED_PLANTS:
            with self.subTest(plant=what):
                planted = json.loads(json.dumps(WORKFLOW))
                plant(planted)
                self.assertEqual(size_refusal_problems(planted), messages)


HEADERLESS = "no header, the token in the body: Decide input, signed has {!r} and not " + repr(bearer(GOOD))
HEADERLESS_TEXT = "no header, the token in a body that is text: Decide input, signed has {!r} and not " + repr(bearer(GOOD))
TOKEN_MESSAGES = {
    "Check resume drops the body": [f"(d) both, the header good and the body another token: Decide gets {GOOD!r} and not None"],
    "Decide input, signed takes the header only": [HEADERLESS.format(None), HEADERLESS_TEXT.format(None)],
    "Decide input, signed takes the body first": [HEADERLESS_TEXT.format(None),
                                                  f"a header and another token in the body: Decide input, signed has {bearer(OTHER)!r} and not {bearer(GOOD)!r}"],
    "Decide input, signed gives the token of the body with no Bearer": [HEADERLESS.format(GOOD), HEADERLESS_TEXT.format(None)],
}


# Every webhook of every export takes the key of the morning check (#495, item 6). A published webhook with no key starts a run
# for any caller on this computer, and each run stores its execution data. An export that cannot take the key is named in the
# README, under the heading below, with the line that unpublishes it, and the test then lets it through.
EXPORTS = {path.name: json.loads(path.read_bytes().decode("utf-8")) for path in sorted((ROOT / "engines" / "n8n" / "workflows").glob("*.json"))}
HOOK_CREDENTIAL = {"httpHeaderAuth": {"id": "morningCheckHook001", "name": "Morning check webhook key"}}
UNPUBLISH_HEADING = "### Webhooks that stay unpublished"


def unpublished_in(readme):
    """The workflow ids that the README names for unpublishing under UNPUBLISH_HEADING, and nowhere else: the other unpublish
    lines of the README are for loading a changed export again."""
    if UNPUBLISH_HEADING not in readme:
        return set()
    section = readme.split(UNPUBLISH_HEADING, 1)[1].split("\n#", 1)[0]
    return set(re.findall(r"unpublish:workflow --id=(\w+)", section))


def webhook_key_problems(exports, unpublished):
    problems = []
    for file, wf in sorted(exports.items()):
        for node in wf["nodes"]:
            # Every step with a webhookId opens a URL: a Webhook, a Form Trigger, a chat trigger. Only a Wait resumes a run that
            # is already there, and it starts none (#521).
            if "webhookId" not in node or node["type"] == "n8n-nodes-base.wait":
                continue
            if node["parameters"].get("authentication") != "headerAuth" or node.get("credentials") != HOOK_CREDENTIAL:
                if wf["id"] not in unpublished:
                    problems.append(f"{file}: the webhook {node['name']} has no header authentication with the credential "
                                    f"Morning check webhook key, and {wf['id']} is not in the unpublish list of the README")
    return problems


def without(file, change):
    def planted(exports):
        copy = json.loads(json.dumps(exports))
        for node in copy[file]["nodes"]:
            if node["type"] == "n8n-nodes-base.webhook":
                change(node)
        return copy
    return planted


def with_open_form(file):
    """A copy of the export with a Form Trigger added that has no authentication, as a person adding a form to a spike would."""
    def planted(exports):
        copy = json.loads(json.dumps(exports))
        copy[file]["nodes"].append({"name": "Open form", "type": "n8n-nodes-base.formTrigger", "typeVersion": 2.2, "position": [0, 0],
                                    "webhookId": "5e9d1a40-4f05-4f55-9f05-0000000000f1", "parameters": {"formTitle": "Start"}})
        return copy
    return planted


WEBHOOK_PLANTS = [
    ("spike-approval drops the authentication", without("spike-approval.json", lambda n: n["parameters"].pop("authentication"))),
    ("spike-crash-step drops its credential", without("spike-crash-step.json", lambda n: n.pop("credentials"))),
    ("spike-timed-wait takes another credential", without("spike-timed-wait.json", lambda n: n["credentials"]["httpHeaderAuth"].update(name="Another key"))),
    ("the Lite check takes basic authentication", without("lite-mcp-check.json", lambda n: n["parameters"].update(authentication="basicAuth"))),
    ("the morning check drops the authentication", without("morning-check.json", lambda n: n["parameters"].pop("authentication"))),
    ("an open Form Trigger is added to spike-timed-wait", with_open_form("spike-timed-wait.json")),
]


class WebhookKeys(unittest.TestCase):
    def test_every_webhook_of_every_export_takes_the_key_of_the_morning_check_or_is_named_for_unpublishing(self):
        self.assertEqual(sorted(EXPORTS), ["change-review.json", "lite-mcp-check.json", "morning-check.generated.json", "morning-check.json", "oncall.generated.json", "oncall.json", "spike-approval.json", "spike-crash-step.json", "spike-timed-wait.json"])
        readme = (ROOT / "engines" / "n8n" / "README.md").read_text(encoding="utf-8")
        self.assertEqual(webhook_key_problems(EXPORTS, unpublished_in(readme)), [])

    def test_a_webhook_with_no_key_is_caught_and_a_workflow_named_for_unpublishing_is_let_through(self):
        for what, plant in WEBHOOK_PLANTS:
            with self.subTest(plant=what):
                copy = plant(EXPORTS)
                self.assertEqual(len(webhook_key_problems(copy, set())), 1, what)
        copy = WEBHOOK_PLANTS[0][1](EXPORTS)
        self.assertEqual(webhook_key_problems(copy, {"spkApproval00001"}), [])
        self.assertEqual(webhook_key_problems(copy, {"spkTimedWait0001"}), webhook_key_problems(copy, set()))

    def test_the_unpublish_list_is_read_from_its_own_section_of_the_readme(self):
        readme = ("## A\nunpublish:workflow --id=morningCheck0001\n" + UNPUBLISH_HEADING + "\ntext\n```\n"
                  "docker exec n8n-lab n8n unpublish:workflow --id=spkApproval00001\n```\n### Next\nunpublish:workflow --id=liteMcpCheck0001\n")
        self.assertEqual(unpublished_in(readme), {"spkApproval00001"})
        self.assertEqual(unpublished_in("no section\nunpublish:workflow --id=morningCheck0001\n"), set())

    def test_the_exports_have_unix_line_ends(self):
        for path in (ROOT / "engines" / "n8n" / "workflows").glob("*.json"):
            self.assertNotIn(b"\r", path.read_bytes(), path.name)


class Webhook(unittest.TestCase):
    def test_the_webhook_needs_a_header_auth_credential(self):
        hook = NODES["Run by webhook"]
        self.assertEqual(hook["parameters"]["authentication"], "headerAuth")
        self.assertEqual(hook["credentials"], {"httpHeaderAuth": {"id": "morningCheckHook001", "name": "Morning check webhook key"}})

    def test_the_schedule_is_saved_switched_off_and_the_workflow_is_not_active(self):
        self.assertIs(NODES[TRIGGER].get("disabled"), True)
        self.assertIs(WORKFLOW["active"], False)


class ServerList(unittest.TestCase):
    def test_an_empty_server_list_goes_to_list_servers_failed_and_never_ends_the_run_quietly(self):
        self.assertEqual(targets("List servers", 0), ["Servers listed?"])
        self.assertEqual(targets("List servers", 1), ["List servers failed"])
        self.assertEqual(targets("Servers listed?", 0), ["Servers"])
        self.assertEqual(targets("Servers listed?", 1), ["List servers failed"])
        self.assertEqual(targets("List servers failed", 0), ["All servers"])

    def test_the_check_asks_for_a_list_with_at_least_one_server_and_the_failure_says_so(self):
        condition = NODES["Servers listed?"]["parameters"]["conditions"]["conditions"][0]["leftValue"]
        self.assertIn("content?.[0]?.text?.servers", condition)
        self.assertIn(".length > 0", condition)
        gate = [a["value"] for a in NODES["List servers failed"]["parameters"]["assignments"]["assignments"] if a["name"] == "gate"][0]
        self.assertIn("'Lite listed no servers'", gate)
        self.assertIn("continue: false", gate)

    def test_an_envelope_of_list_servers_gives_its_status_word_in_the_message(self):
        # ListServersStatus runs the text in node for each shape of the answer (#632).
        gate = [a["value"] for a in NODES["List servers failed"]["parameters"]["assignments"]["assignments"] if a["name"] == "gate"][0]
        self.assertIn(", 200))($json.content?.[0]?.text, ", gate)
        self.assertIn("'list_servers answered ' + text(listed.status, 40)", gate)
        self.assertIn("'list_servers failed: '", gate)  # a call that failed keeps its own message


# ---- "List servers failed", run by node (#632) ----

# The stand-in token of these cases. The workflow never sees Lite's token, which only its credential store holds. build_findings
# gets it here.
LIST_TOKEN = "test-lite-token-632"
LIST_NOT_TEXT = "list_servers has a status that is not text"
ANSWERED = "list_servers answered "
LIST_WINDOW = {"window_end": "2026-12-05T06:00:00Z", "window_hours": CONFIG["window_hours"]}


def text_of(listed):
    """The output of the MCP Client step "List servers" for an answer whose text is `listed`."""
    return {"content": [{"type": "text", "text": listed}]}


# Each case: (its name, the output of "List servers", the message of the stand-in record). A name of the lite-status cases of
# engines/langgraph/tests/test_http_answers.py is the same shape. Each message is the text that read_servers of LangGraph gives for
# the same answer, but in the cases of LIST_LANGGRAPH_TEXT. A failed call keeps the text of main. The Windmill flow has the same
# cases (engines/windmill/tests/test_morning_check_flow_list_servers.py).
LIST_STATUS_CASES = [
    ("list", text_of({"status": ["a\x1bb\n", 7], "message": "m"}), LIST_NOT_TEXT),
    ("object", text_of({"status": {"k": "a\x1bb", LIST_TOKEN: 1}, "message": "m"}), LIST_NOT_TEXT),
    ("number", text_of({"status": 7, "message": "m"}), LIST_NOT_TEXT),
    ("number-zero", text_of({"status": 0, "message": "m"}), LIST_NOT_TEXT),
    ("boolean", text_of({"status": False, "message": "m"}), LIST_NOT_TEXT),
    ("boolean-true", text_of({"status": True, "message": "m"}), LIST_NOT_TEXT),
    ("null", text_of({"status": None, "message": "m"}), "Lite listed no servers"),
    ("empty", text_of({"status": "", "message": "m"}), "Lite listed no servers"),
    ("status-missing", text_of({"message": "m"}), "Lite listed no servers"),
    ("not-an-object", text_of("plain words"), "Lite listed no servers"),
    ("list-token", text_of({"status": [LIST_TOKEN, "x"], "message": LIST_TOKEN}), LIST_NOT_TEXT),
    ("word-control", text_of({"status": "una\x1bvailable\u202e", "message": "a\nb"}),
     ANSWERED + "una\\u001bvailable\\u202e: a\\u000ab"),
    # A line and a paragraph separator, a lone surrogate, a private-use and an unassigned code point, and a Cf character past
    # U+FFFF. Each class of the escapes has a case, and so does the long form of an escape.
    ("message-separators", text_of({"status": "error", "message": "a\u2028b\u2029c"}), ANSWERED + "error: a\\u2028b\\u2029c"),
    ("message-surrogate", text_of({"status": "error", "message": "a\ud800b"}), ANSWERED + "error: a\\ud800b"),
    ("message-private-unassigned", text_of({"status": "error", "message": "a\ue000b\u0378c"}),
     ANSWERED + "error: a\\ue000b\\u0378c"),
    ("message-astral-format", text_of({"status": "error", "message": "a\U000e0001b"}), ANSWERED + "error: a\\U000e0001b"),
    ("message-list", text_of({"status": "unavailable", "message": ["x\x1b", LIST_TOKEN]}),
     ANSWERED + "unavailable: the message is not text"),
    ("message-object", text_of({"status": "unavailable", "message": {LIST_TOKEN: 1}}),
     ANSWERED + "unavailable: the message is not text"),
    ("message-missing", text_of({"status": "unavailable"}), ANSWERED + "unavailable: "),
    ("message-null", text_of({"status": "unavailable", "message": None}), ANSWERED + "unavailable: "),
    # An escape that the cut at 200 would split is left out whole, and one that ends at 200 is kept.
    ("message-escape-cut", text_of({"status": "error", "message": "x " * 99 + "\x1b" + "zz"}), ANSWERED + "error: " + "x " * 99),
    ("message-escape-at-200", text_of({"status": "error", "message": "x " * 97 + "\u202e" + " z"}),
     ANSWERED + "error: " + "x " * 97 + "\\u202e"),
    # A backslash-u that Lite wrote across character 40 of the word, and characters past U+FFFF, each counted as one.
    ("word-escape-cut", text_of({"status": "a" * 36 + " " + "\\u2028zz", "message": "m"}), ANSWERED + "a" * 36 + " : m"),
    ("word-astral", text_of({"status": "\U0001f600" * 50, "message": "m"}), ANSWERED + "\U0001f600" * 40 + ": m"),
    ("message-token-case", text_of({"status": "error", "message": "Bearer " + LIST_TOKEN.upper() + " is not valid"}),
     ANSWERED + "error: Bearer " + LIST_TOKEN.upper() + " is not valid"),
    ("message-token-cut", text_of({"status": "error", "message": "x" * 190 + " " + LIST_TOKEN + " end"}),
     ANSWERED + "error: " + "x" * 190 + " "),
    ("word-token-cut", text_of({"status": LIST_TOKEN.upper() + "x" * 60 + "\x1b", "message": "m"}), ANSWERED + ": m"),
    ("message-word-cut", text_of({"status": "error", "message": "ok " + "y" * 300}), ANSWERED + "error: ok "),
    ("failed", {"error": {"message": "Lite answered 500"}}, "list_servers failed: Lite answered 500"),
]
# The cases where read_servers of LangGraph writes another text, and that text. LangGraph hides the token before its cut. The token
# is not in scope in an expression of the workflow, so the workflow keeps a token whole. build_findings hides it as it is, in any
# letter case, in its reasons. For that, the cut leaves out whole a word that it would split: a run of printable ASCII with no
# space, which holds the token in any of its forms. Each escape is such a run or a part of one, so the cut never splits an escape.
LIST_LANGGRAPH_TEXT = {
    "message-token-case": ANSWERED + "error: Bearer [hidden] is not valid",
    "message-token-cut": ANSWERED + "error: " + "x" * 190 + " [hidden] ",
    "word-token-cut": ANSWERED + "[hidden]" + "x" * 32 + ": m",
    "message-word-cut": ANSWERED + "error: ok " + "y" * 197,
}
# The message of "List servers failed" on main, before #632: the raw join of the status and the message.
LIST_MESSAGE_ON_MAIN = ("$json.content?.[0]?.text?.status ? 'list_servers answered ' + $json.content[0].text.status + ': ' + "
                        "($json.content[0].text.message ?? '') : $json.content ? 'Lite listed no servers' : 'list_servers failed: ' + "
                        "($json.error?.message ?? 'no answer')")
LIST_HIDDEN_TEST = "/[\\p{Cc}\\p{Cf}\\p{Cs}\\p{Co}\\p{Cn}\\p{Zl}\\p{Zp}]/u.test(c)"
LIST_WORD_SPLIT = "a.length > limit && /[!-~]/.test(a[limit - 1]) && /[!-~]/.test(a[limit])"
LIST_MESSAGE_TEXT = "typeof listed.message === 'string' ? listed.message : listed.message == null ? '' : 'the message is not text'"
# Runs one field expression for many items, `$json` each item, as JS_EVAL runs one.
LIST_JS_EVAL = """
const input = JSON.parse(require('fs').readFileSync(0, 'utf8'));
const run = (item) => { try { return { value: new Function('$json', 'return (' + input.expr + ');')(item) ?? null }; } catch (e) { return { threw: String(e) }; } };
process.stdout.write(JSON.stringify(input.items.map(run)));
"""


def list_gate(wf):
    return [a["value"] for a in nodes_of(wf)["List servers failed"]["parameters"]["assignments"]["assignments"] if a["name"] == "gate"][0]


def list_message(expression):
    """The message of the stand-in record in the gate of "List servers failed", the part that #632 wrote."""
    return expression[expression.index("((listed, text) => "):expression.rindex("] } }")]


def list_gates(expression):
    """The value of the field expression `expression` for each case of LIST_STATUS_CASES, as {"value": ...} or {"threw": ...}."""
    assert expression.startswith("={{ ") and expression.endswith(" }}"), expression
    done = subprocess.run([NODE, "-e", LIST_JS_EVAL], input=json.dumps({"expr": expression[4:-3], "items": [c[1] for c in LIST_STATUS_CASES]}),
                          capture_output=True, text=True, encoding="utf-8", timeout=60)
    if done.returncode != 0:
        raise ValueError(done.stderr.strip()[-200:] or "node failed")
    return json.loads(done.stdout)


def list_status_problems(expression):
    """What goes wrong in the gate of "List servers failed", for each case of LIST_STATUS_CASES, with `expression` as its value."""
    problems = []
    for (name, _, want), got in zip(LIST_STATUS_CASES, list_gates(expression)):
        if "threw" in got:
            problems.append(f"{name}: the expression threw {got['threw'][:100]}")
        elif got["value"] != {"status": "error", "continue": False, "messages": [want]}:
            problems.append(f"{name}: the gate is {ascii(got['value'])[:300]}")
    return problems


def token_parts(text):
    """The parts of LIST_TOKEN of 8 characters that `text` holds in any letter case, once each whole token is taken out."""
    rest = re.sub(re.escape(LIST_TOKEN), "", text, flags=re.IGNORECASE).lower()
    return [LIST_TOKEN[i:i + 8] for i in range(len(LIST_TOKEN) - 7) if LIST_TOKEN[i:i + 8] in rest]


# Each plant changes one part of the gate of "List servers failed", and names the case that must find it. The token of Lite is not in
# scope in this step, so no plant takes a token step out. The cut that leaves out a split word is what keeps the token whole for
# build_findings, and its plant leaves a part of the token in the record.
LIST_STATUS_PLANTS = [
    ("the raw join of main", lambda expression: [(list_message(expression), LIST_MESSAGE_ON_MAIN)], "list"),
    ("a status that is not text written as text",
     lambda expression: [("typeof listed.status !== 'string' ? 'list_servers has a status that is not text' : ", "")], "number"),
    ("a status of 0 or false read as no status",
     lambda expression: [("listed?.status == null || listed.status === ''", "!listed?.status")], "number-zero"),
    ("a message that is not text written as text", lambda expression: [(LIST_MESSAGE_TEXT, "listed.message ?? ''")], "message-list"),
    ("the escapes taken out", lambda expression: [(LIST_HIDDEN_TEST, "false")], "word-control"),
    ("the cut taken out", lambda expression: [("text(listed.status, 40)", "text(listed.status, Infinity)"),
                                              ("'the message is not text', 200)", "'the message is not text', Infinity)")],
     "message-escape-cut"),
    ("a cut that splits a word, so a part of the token is left for no token step to find",
     lambda expression: [(LIST_WORD_SPLIT, "false")], "message-token-cut"),
    ("a cut that counts UTF-16 units", lambda expression: [("Array.from(t)", "t.split('')")], "word-astral"),
    ("the line and paragraph separators left out of the escapes",
     lambda expression: [(LIST_HIDDEN_TEST, LIST_HIDDEN_TEST.replace("\\p{Zl}\\p{Zp}", ""))], "message-separators"),
    ("a lone surrogate left out of the escapes",
     lambda expression: [(LIST_HIDDEN_TEST, LIST_HIDDEN_TEST.replace("\\p{Cs}", ""))], "message-surrogate"),
    ("private-use and unassigned code points left out of the escapes",
     lambda expression: [(LIST_HIDDEN_TEST, LIST_HIDDEN_TEST.replace("\\p{Co}\\p{Cn}", ""))], "message-private-unassigned"),
    ("a code point past U+FFFF written in the short form of an escape",
     lambda expression: [("c.codePointAt(0) > 0xffff", "false")], "message-astral-format"),
]


@unittest.skipUnless(NODE, "node is not on PATH, so the expressions of the export are not run")
class ListServersStatus(unittest.TestCase):
    """#632: "List servers failed" wrote the status and the message of list_servers raw. A list was joined with commas, an object gave
    [object Object], a status of 0 or false gave "Lite listed no servers", and nothing got an escape or a cut."""

    def test_an_answer_with_no_servers_gives_the_text_of_read_servers_of_langgraph(self):
        self.assertEqual(list_status_problems(list_gate(WORKFLOW)), [])
        self.assertEqual(sorted(set(LIST_LANGGRAPH_TEXT) - {name for name, _, _ in LIST_STATUS_CASES}), [])

    def test_the_record_keeps_the_token_whole_and_build_findings_hides_it(self):
        import build_findings
        for (name, listed, _), got in zip(LIST_STATUS_CASES, list_gates(list_gate(WORKFLOW))):
            if LIST_TOKEN not in json.dumps(listed).lower():
                continue
            with self.subTest(case=name):
                self.assertEqual(token_parts(got["value"]["messages"][0]), [])
                record = [{"server": "(server list)", "gate": got["value"]}]
                build = build_findings.run({"servers": record, **LIST_WINDOW}, CONFIG, token_reader=lambda: LIST_TOKEN)
                self.assertEqual(token_parts(json.dumps(build)), [])
                self.assertNotIn(LIST_TOKEN, json.dumps(build).lower())
                if name == "message-token-case":
                    # The whole token in another letter case: build_findings gives the reasons of the record of LangGraph.
                    langgraph = build_findings.run({"servers": [{"server": "(server list)", "gate": {
                        "status": "error", "continue": False, "messages": [LIST_LANGGRAPH_TEXT[name]]}}], **LIST_WINDOW}, CONFIG,
                        token_reader=lambda: LIST_TOKEN)
                    self.assertEqual(build["could_not_check"], langgraph["could_not_check"])

    def test_each_plant_of_list_servers_failed_fails_the_case_it_names(self):
        expression = list_gate(WORKFLOW)
        for name, changes, case in LIST_STATUS_PLANTS:
            with self.subTest(plant=name):
                planted = expression
                for old, new in changes(expression):
                    self.assertIn(old, planted)
                    planted = planted.replace(old, new)
                problems = list_status_problems(planted)
                self.assertTrue(any(problem.startswith(case + ":") for problem in problems), problems)


NO_STOP_LINE = "the step stopped and gave no line that says why"
LOG_NO_ANSWER = "the log read gave no answer: "
LOG_PATH_LINE = 'the step failed: config file "' + "/test/long/folder" * 14 + '/config.json" is not there'
LOG_TOKEN = "test-token-A1b2C3d4E5f6G7h8"
# Each case: (name, the answer of the runner to the log read, the message of the log that "Log record" gives).
LOG_STOP_CASES = [
    ("a stop with a long path in the messages of its output",
     {"status": "error", "continue": False, "exit_code": 1, "output": {"messages": [LOG_PATH_LINE]}, "stderr_tail": "no\n", "error": "no"},
     LOG_NO_ANSWER + LOG_PATH_LINE),
    # The cut of "Log record" is 1224 (200 plus the 1024 of the longest token): lite_to_gate cuts at 200 after it hides the token.
    ("a line past the cut", {"output": {"messages": ["z" * 1300]}}, LOG_NO_ANSWER + "z" * 1224),
    # Blank messages as str.strip of Python sees them, and the characters it does not (U+FEFF, U+200B), as in LangGraph.
    ("messages of the characters around the blank test",
     {"output": {"messages": ["one", "\u00a0", "\u2028", "\u0085", "\x1c", "\x1d", "\x1e", "\x1f", "\x0b", "\x0c", "\ufeff", "\u200b", "two"]}},
     LOG_NO_ANSWER + "one; \ufeff; \u200b; two"),
    ("two messages and a blank one", {"output": {"messages": ["one", " \u3000", 3, "two"]}}, LOG_NO_ANSWER + "one; two"),
    ("no messages and a stderr tail", {"output": None, "error": "the step wrote no JSON object",
                                      "stderr_tail": "Traceback (most recent call last):\n  File \"x\"\nValueError: why\u2028\n\n"},
     LOG_NO_ANSWER + "ValueError: why"),
    # A stderr_tail that is not text is not read as a tail: the fixed text, not "5" and not a failure of the expression.
    ("a stderr tail that is not a string", {"output": None, "stderr_tail": 5}, LOG_NO_ANSWER + NO_STOP_LINE),
    ("no messages, no tail and an error", {"output": {"messages": []}, "stderr_tail": " \n", "error": "runner error"},
     LOG_NO_ANSWER + "runner error"),
    ("an error that is an object with a message, as a call that threw gives it", {"error": {"message": "the call threw"}},
     LOG_NO_ANSWER + "the call threw"),
    ("no line at all", {"status": "error", "continue": False, "output": {"message": "not a messages list"}},
     LOG_NO_ANSWER + NO_STOP_LINE),
    ("an answer that is not an object", ["a list"], LOG_NO_ANSWER + NO_STOP_LINE),
]


@unittest.skipUnless(NODE, "node is not on PATH, so the expressions of the export are not run")
class LogReadStopLine(unittest.TestCase):
    """#10: a log read that gave no collection_log and no error gave the whole answer as JSON cut at 200, so the step's own line,
    which starts late in it, was cut or lost. Now the line is the step's own, as step_stop_line of LangGraph gives it, cut at 1224."""

    def logs(self, answers, log=None):
        log = log or [a["value"] for a in NODES["Log record"]["parameters"]["assignments"]["assignments"] if a["name"] == "log"][0]
        assert log.startswith("={{ ") and log.endswith(" }}"), log
        done = subprocess.run([NODE, "-e", LIST_JS_EVAL], input=json.dumps({"expr": log[4:-3], "items": answers}),
                              capture_output=True, text=True, encoding="utf-8", timeout=60)
        self.assertEqual(done.returncode, 0, done.stderr.strip()[-200:])
        return json.loads(done.stdout)

    def test_the_log_of_a_stop_is_the_step_line_and_never_the_json_of_the_answer(self):
        got = self.logs([answer for _, answer, _ in LOG_STOP_CASES])
        for (name, _, want), one in zip(LOG_STOP_CASES, got):
            with self.subTest(case=name):
                self.assertEqual(one, {"value": {"status": "error", "message": want}})

    def test_a_collection_log_that_came_is_kept_as_it_is(self):
        log = {"status": "empty", "note": "kept"}
        self.assertEqual(self.logs([{"output": {"collection_log": log}}]), [{"value": log}])

    def entry_problems(self, log):
        """#218: the entry of `log` (an expression of "Log record") for every object answer of the on-call case (the named answers and the
        400 made with a fixed seed, in one node process) against what flow_driver.log_entry writes, step_records.failed_log. A `$json` that
        is not an object is left out: an item of n8n is always one."""
        sys.path.insert(0, str(Path(__file__).resolve().parent))
        import test_oncall_workflow as cases  # noqa: E402  (the answers and the comparison of the on-call export, same folder)
        answers = [a for a in list(cases.fixed_answers().values()) + cases.generated_answers(400) if isinstance(a, dict)]
        problems = []
        for answer, one in zip(answers, self.logs(answers, log)):
            if "value" not in one:
                problems.append(f"{json.dumps(answer)[:80]}: {one}")
                continue
            problems += cases.entry_problems(answer, one["value"], cases.flow_driver.log_entry(json.loads(json.dumps(answer))))
        return problems

    def test_the_entry_of_a_log_read_is_the_one_the_on_call_driver_writes_over_many_answers(self):
        self.assertEqual(self.entry_problems(None)[:6], [])

    def test_an_empty_collection_log_and_an_unread_error_message_are_each_caught_by_that_comparison(self):
        log = [a["value"] for a in NODES["Log record"]["parameters"]["assignments"]["assignments"] if a["name"] == "log"][0]
        kept = "$json.output?.collection_log ?? {"
        gate = "((g) => g && (typeof g !== 'object' || Object.keys(g).length) ? g : null)($json.output?.collection_log) ?? {"
        plants = (("an empty collection_log is kept", gate, kept),
                  ("error.message is not read", "error = answer?.error?.message ?? answer?.error)", "error = answer?.error)"))
        for label, old, new in plants:
            with self.subTest(label):
                self.assertIn(old, log)
                self.assertNotEqual(self.entry_problems(log.replace(old, new)), [], label)

    def test_a_token_in_the_stop_line_is_hidden_by_the_step_that_maps_the_log_to_the_gate(self):
        # "Log record" has no token step of its own: n8n never sees the token. The log goes to "Map to gate input", the runner step
        # lite_to_gate, which holds the token and hides it in the message of the log. The cut of "Log record" is 1224, longer than the 200 that
        # lite_to_gate shows, so a token that starts before character 200 reaches that step whole.
        import lite_to_gate  # noqa: E402  (the step behind "Map to gate input")
        answer = {"status": "error", "continue": False,
                  "output": {"messages": [f"the step failed: could not use {LOG_TOKEN} for Lite"]}}
        log = self.logs([answer])[0]["value"]
        self.assertIn(LOG_TOKEN, log["message"])
        schedule = {"overrides": [], "code_default": {"enabled": True, "frequency_minutes": 2, "retention_days": 30}}
        out = lite_to_gate.run({"server": "test-server-1", "window_end": "2026-12-05T06:00:00Z", "window_hours": 6,
                                "as_of": "2026-12-05T06:30:00Z", "collectors": ["blocked_process_report"],
                                "collection_logs": {"blocked_process_report": log},
                                "schedules": {"blocked_process_report": schedule}}, CONFIG, token_reader=lambda: LOG_TOKEN)
        self.assertEqual([e["message"] for e in out["gate_input"]["read_errors"]],
                         ["get_collection_log answered error: " + LOG_NO_ANSWER + "the step failed: could not use [hidden] for Lite"])
        self.assertNotIn(LOG_TOKEN, json.dumps(out))

    def test_a_token_that_starts_before_character_200_and_ends_after_it_shows_no_part_in_the_gate_message(self):
        # field-1's review: the cut of "Log record" came before the token step of lite_to_gate, so a token that starts at line
        # character 170 and runs past 200 was cut at 200, was not found whole, and its first characters showed in the gate message.
        import lite_to_gate  # noqa: E402  (the step behind "Map to gate input")
        token = "test-token-" + "0123456789abcdef" * 2  # 43 characters, so 170 + 43 ends past 200
        starts = (160, 170)
        answers = [{"status": "error", "continue": False, "output": {"messages": ["x" * s + token + " and more text"]}} for s in starts]
        schedule = {"overrides": [], "code_default": {"enabled": True, "frequency_minutes": 2, "retention_days": 30}}
        for start, one in zip(starts, self.logs(answers)):
            with self.subTest(start=start):
                out = lite_to_gate.run({"server": "test-server-1", "window_end": "2026-12-05T06:00:00Z", "window_hours": 6,
                                        "as_of": "2026-12-05T06:30:00Z", "collectors": ["blocked_process_report"],
                                        "collection_logs": {"blocked_process_report": one["value"]},
                                        "schedules": {"blocked_process_report": schedule}}, CONFIG, token_reader=lambda: token)
                shown = [e["message"] for e in out["gate_input"]["read_errors"]]
                # The token is [hidden], and the message is then cut at 200 characters (the text after "answered error: ").
                self.assertEqual(shown, ["get_collection_log answered error: "
                                         + (LOG_NO_ANSWER + "x" * start + "[hidden] and more text")[:200]])
                self.assertNotIn(token[:4], shown[0])  # no part of the token, not even its first characters

    def test_astral_characters_before_a_long_token_do_not_cut_the_token_at_the_cut_of_log_record(self):
        # field-1's round 2 review: `.slice(0, 1224)` counts UTF-16 units, and a character past U+FFFF is two of them, so 150 of them
        # before a token of 1024 characters cut the token at 924, lite_to_gate did not find it whole, and the gate message showed its start.
        # The cut counts code points, as the Windmill flow does.
        import lite_to_gate  # noqa: E402  (the step behind "Map to gate input")
        astral = chr(0x1F600)
        # (astral characters before the token, length of the token): 140 and 1000 is the shape of issue 118.
        shapes = [(0, 1024), (150, 1024), (190, 1024), (140, 1000)]
        tokens = [("Q-token-" + "0123456789abcdef" * 64)[:size] for _, size in shapes]
        answers = [{"status": "error", "continue": False, "output": {"messages": [astral * n + t + " and more text"]}}
                   for (n, _), t in zip(shapes, tokens)]
        schedule = {"overrides": [], "code_default": {"enabled": True, "frequency_minutes": 2, "retention_days": 30}}
        for (n, size), token, one in zip(shapes, tokens, self.logs(answers)):
            with self.subTest(astral_characters=n, token_length=size):
                self.assertIn(token, one["value"]["message"])  # the cut keeps the whole token
                out = lite_to_gate.run({"server": "test-server-1", "window_end": "2026-12-05T06:00:00Z", "window_hours": 6,
                                        "as_of": "2026-12-05T06:30:00Z", "collectors": ["blocked_process_report"],
                                        "collection_logs": {"blocked_process_report": one["value"]},
                                        "schedules": {"blocked_process_report": schedule}}, CONFIG, token_reader=lambda: token)
                shown = [e["message"] for e in out["gate_input"]["read_errors"]]
                self.assertEqual(shown, ["get_collection_log answered error: "
                                         + (LOG_NO_ANSWER + astral * n + "[hidden] and more text")[:200]])
                self.assertNotIn("Q", shown[0])  # no part of the token (the text of the gate has no capital Q)

    def test_blank_and_break_characters_are_those_of_python_str_strip_and_splitlines(self):
        """The blank test and the line breaks of the stop line are Python's, as step_stop_line of LangGraph has them. Python decides
        here which characters are blank and which break a line, so a character missing from a class of the expression is found."""
        chars = [chr(c) for c in range(0x10000) if not 0xd800 <= c <= 0xdfff]
        blanks = [c for c in chars if c.strip() == ""]
        breaks = [c for c in chars if ("a" + c + "b").splitlines() == ["a", "b"]]
        kept = ["\ufeff", "\u200b", "\u180e", "\u2060", "\x00", "\u200c"]
        self.assertTrue(set("\u00a0\u2028\u0085\x1c\x1f\x0b\x0c\u3000") <= set(blanks) and set("\u2029\u0085\x1c\x1e\x0b\x0c") <= set(breaks))
        cases = ([("a blank message " + ascii(c), {"output": {"messages": ["one", c, "two"]}}, LOG_NO_ANSWER + "one; two") for c in blanks]
                 + [("a blank error " + ascii(c), {"output": {"messages": []}, "error": c}, LOG_NO_ANSWER + NO_STOP_LINE) for c in blanks]
                 + [("a break in the tail " + ascii(c), {"stderr_tail": "first" + c + "last"}, LOG_NO_ANSWER + "last") for c in breaks]
                 + [("a message that is not blank " + ascii(c), {"output": {"messages": ["one", c, "two"]}}, LOG_NO_ANSWER + "one; " + c + "; two")
                    for c in kept]
                 + [("an error that is not blank " + ascii(c), {"error": c}, LOG_NO_ANSWER + c) for c in kept]
                 # A character that Python does not break a line at (U+FEFF among them) leaves the tail as one line.
                 + [("no break in the tail " + ascii(c), {"stderr_tail": "first" + c + "last"}, LOG_NO_ANSWER + "first" + c + "last")
                    for c in kept])
        got = self.logs([answer for _, answer, _ in cases])
        problems = [f"{name}: {ascii(one)[:120]}" for (name, _, want), one in zip(cases, got)
                    if one != {"value": {"status": "error", "message": want}}]
        self.assertEqual(problems, [])


class Graph(unittest.TestCase):
    def test_every_connection_names_a_node_and_every_node_is_reached_from_a_trigger(self):
        reached, todo = set(), [TRIGGER, "Run by webhook"]
        while todo:
            name = todo.pop()
            if name in reached:
                continue
            reached.add(name)
            self.assertIn(name, NODES)
            for out in WORKFLOW["connections"].get(name, {}).get("main", []):
                todo += [c["node"] for c in out]
        self.assertEqual(sorted(set(NODES) - reached), [])

    def test_every_if_has_a_true_and_a_false_branch(self):
        for name, n in NODES.items():
            if n["type"] == "n8n-nodes-base.if":
                with self.subTest(node=name):
                    self.assertTrue(targets(name, 0) and targets(name, 1))

    def test_every_if_but_the_four_that_say_why_branches_only_on_continue_being_true(self):
        # A missing field, a refusal of the runner and a timeout give no continue, and they must go to the false branch.
        # `continue !== false` or `status === 'ok'` would let them through. "Any approval?" reads the continue of "Build approvals",
        # which is not the item that enters it (the item is the one of "Run finished"), and its own test pins that. "Answer came?" reads
        # `headers` being there, because n8n's Wait has one output for both ways it ends (#285), and its own test pins that too.
        # "Check resume, checked?" reads the size refusal of the runner (GW29), and both its ways go on to "Resume?" (check_resume_problems).
        rule = re.compile(r"^=\{\{ \$json\.(output\?|gate)\.continue === true \}\}$")
        checked = 0
        for name, n in NODES.items():
            if n["type"] == "n8n-nodes-base.if" and name not in ("Servers listed?", "Any approval?", "Answer came?", CHECKED_IF):
                with self.subTest(node=name):
                    conditions = n["parameters"]["conditions"]["conditions"]
                    self.assertEqual(len(conditions), 1)
                    self.assertRegex(conditions[0]["leftValue"], rule)
                    self.assertEqual(conditions[0]["operator"], {"type": "boolean", "operation": "true", "singleValue": True})
                    checked += 1
        self.assertGreaterEqual(checked, 5)

    def test_each_if_sends_its_true_output_to_the_good_path_and_its_false_output_to_the_stop(self):
        # Field-2: swapping the outputs of "Report written?" ended every good write at "Report not written".
        table = {
            "Gate passed?": ("Read blocking", "Server record, gate stopped"),
            "Any finding?": ("Findings", "No investigations"),
            "Any variants input?": ("Each variants input", "Variants checks"),
            "Any approval?": ("Wait state", "No approval to wait for"),
            "Answer came?": ("Check resume", "Decide input, no answer"),
            "Resume?": ("Answer the approver, accepted", "Answer the approver, refused"),
            CHECKED_IF: (CHECKED, "Resume?"),
            "Any approved?": ("Each approved", "Fix tests"),
            "Fixes written?": ("Fixes written", "Fixes not written"),
            "Number check possible?": ("Number check", "Record, not checked"),
            "Report written?": ("Report path", "Finish run, failed"),
            "Run started?": ("List servers", "Ledger start failed"),
            "Run finished?": ("Run finished", "Run not finished"),
        }
        for name, (true_to, false_to) in table.items():
            with self.subTest(step=name):
                self.assertEqual((targets(name, 0), targets(name, 1)), ([true_to], [false_to]))

    def test_each_loop_has_batch_size_1_and_wraps_its_per_item_steps_and_the_steps_return_to_it(self):
        # The runner answers 429 to a second call at the same time, and an HTTP Request step starts its items at once.
        for loop, per_item in LOOPS.items():
            with self.subTest(loop=loop):
                self.assertEqual(NODES[loop]["type"], "n8n-nodes-base.splitInBatches")
                self.assertEqual(NODES[loop]["parameters"].get("batchSize"), 1)
                inside, todo, returns = set(), list(targets(loop, 1)), False
                self.assertTrue(todo)
                while todo:
                    name = todo.pop()
                    if name == loop:
                        returns = True
                        continue
                    if name in inside:
                        continue
                    inside.add(name)
                    onward = [c["node"] for out in WORKFLOW["connections"].get(name, {}).get("main", []) for c in out]
                    self.assertTrue(onward, f"{name} ends the loop {loop} without going back to it")
                    todo += onward
                self.assertEqual(inside, per_item)  # nothing of the loop leaks out, and nothing is left out of it
                self.assertTrue(returns, f"no step goes back to {loop}")
                # the steps are entered only through the loop, so that the loop hands them one item at a time
                for src, conn in WORKFLOW["connections"].items():
                    if src not in per_item and src != loop:
                        reached = {c["node"] for out in conn["main"] for c in out}
                        self.assertEqual(reached & per_item, set(), f"{src} skips {loop}")
                self.assertTrue(any(loop in {c["node"] for out in conn["main"] for c in out}
                                    for src, conn in WORKFLOW["connections"].items() if src not in per_item), f"nothing feeds {loop}")

    def test_every_call_to_the_runner_or_to_lite_is_in_a_loop_unless_it_runs_once_for_the_run(self):
        in_a_loop = set().union(*LOOPS.values())
        calls = {n["name"] for n in WORKFLOW["nodes"] if n["type"] in ("n8n-nodes-base.httpRequest", "@n8n/n8n-nodes-langchain.mcpClient")}
        self.assertEqual(sorted(calls - in_a_loop), sorted(ONCE))

    def test_a_log_read_that_gave_no_answer_is_an_error_envelope_and_never_an_empty_log(self):
        log = [a["value"] for a in NODES["Log record"]["parameters"]["assignments"]["assignments"] if a["name"] == "log"][0]
        self.assertIn("($json.output?.collection_log) ?? { status: 'error'", log)

    def test_a_credential_in_the_export_is_a_name_and_a_placeholder_id(self):
        for n in WORKFLOW["nodes"]:
            for kind, cred in n.get("credentials", {}).items():
                with self.subTest(node=n["name"], kind=kind):
                    self.assertEqual(sorted(cred), ["id", "name"])
                    self.assertRegex(cred["id"], re.compile(r"[A-Za-z]+\d{3,4}"))
        self.assertEqual(WORKFLOW.get("pinData", {}), {})

    def test_the_export_has_unix_line_ends(self):
        self.assertNotIn(b"\r", (ROOT / "engines" / "n8n" / "workflows" / "morning-check.json").read_bytes())


LITE_CHECK = json.loads((ROOT / "engines" / "n8n" / "workflows" / "lite-mcp-check.json").read_bytes().decode("utf-8"))


def set_step_problems(node, rows, label):
    """A Set step that holds exactly the keys and parameters of the export: no key that n8n reads besides these (so no
    disabled, no onError), the manual mode with the other fields dropped, no option (ignoreConversionErrors is one), and
    exactly these (name, type) rows."""
    problems = []
    if sorted(node) != ["id", "name", "parameters", "position", "type", "typeVersion"]:
        problems.append("%s has the keys %s" % (label, sorted(node)))
    params = node.get("parameters", {})
    if sorted(params) != ["assignments", "includeOtherFields", "options"]:
        problems.append("%s has the parameters %s" % (label, sorted(params)))
    if params.get("includeOtherFields") is not False or params.get("options") != {}:
        problems.append("%s does not drop the other fields with no option" % label)
    block = params.get("assignments")
    if not isinstance(block, dict) or sorted(block) != ["assignments"]:
        problems.append("%s has an assignments block that is not exactly the list" % label)
        return problems
    if node.get("type") != "n8n-nodes-base.set" or node.get("typeVersion") != 3.4:
        problems.append("%s is not the Set step of version 3.4" % label)
    got = block["assignments"]
    if [(r.get("name"), r.get("type")) for r in got] != rows or any(sorted(r) != ["id", "name", "type", "value"] for r in got):
        problems.append("%s does not keep exactly %s" % (label, rows))
    return problems


def lite_check_problems(wf):
    """What a caller of the Lite check webhook can get. n8n answers 403 to a call with no Header Auth key or a wrong one, so
    the key check is the authentication and the credential. The answer is the output of the last node (responseMode
    lastNode). A Lite answer with a list of servers gets one number, the count, and any other answer gets an error that
    names it and never a count."""
    problems = []
    nodes = {n["name"]: n for n in wf["nodes"]}
    hooks = [n for n in wf["nodes"] if n["type"] == "n8n-nodes-base.webhook"]
    if len(hooks) != 1:
        return ["the workflow has %d webhooks, not 1" % len(hooks)]
    hook = hooks[0]
    if hook["parameters"].get("authentication") != "headerAuth":
        problems.append("the webhook has no Header Auth")
    if hook.get("credentials") != NODES["Run by webhook"]["credentials"]:
        problems.append("the webhook does not take the key of the morning-check webhook")
    if hook["parameters"].get("responseMode") != "lastNode":
        problems.append("the webhook does not answer with the last node")
    last = [n["name"] for n in wf["nodes"] if not wf["connections"].get(n["name"])]
    if sorted(last) != ["Count servers", "List not answered"]:
        problems.append("the last nodes are %s, not Count servers and List not answered" % sorted(last))
        return problems
    lite_out = [[c["node"] for c in out] for out in wf["connections"].get("List servers from Lite", {}).get("main", [])]
    if lite_out != [["Servers listed?"]]:
        problems.append("the Lite call does not feed only Servers listed?: %s" % lite_out)
    branch = [[c["node"] for c in out] for out in wf["connections"].get("Servers listed?", {}).get("main", [])]
    if branch != [["Count servers"], ["List not answered"]]:
        problems.append("Servers listed? does not send a list to Count servers and anything else to List not answered: %s" % branch)
    check = nodes.get("Servers listed?", {})
    conditions = check.get("parameters", {}).get("conditions", {}).get("conditions", [])
    if check.get("type") != "n8n-nodes-base.if" or [c.get("leftValue") for c in conditions] != [
            "={{ Array.isArray($json.content?.[0]?.text?.servers) }}"]:
        problems.append("Servers listed? does not ask whether the answer holds a list of servers")
    if check.get("disabled") or check.get("onError") or check.get("parameters", {}).get("options") != {}:
        problems.append("Servers listed? is disabled, or has an onError or an option")
    problems += set_step_problems(nodes["Count servers"], [("servers_listed", "number")], "Count servers")
    value = nodes["Count servers"]["parameters"]["assignments"]["assignments"][0]["value"]
    if ".length" not in value or "??" in value:
        problems.append("servers_listed is not the count of the list, or it has a fallback that counts a missing list as 0")
    problems += set_step_problems(nodes["List not answered"], [("status", "string"), ("message", "string")], "List not answered")
    rows = nodes["List not answered"]["parameters"]["assignments"]["assignments"]
    if rows[0]["value"] != "error":
        problems.append("List not answered does not say status error")
    return problems


def lite_check_plant(change):
    def planted(wf):
        change({n["name"]: n for n in wf["nodes"]}, wf)
    return planted


def count_rows(n):
    return n["Count servers"]["parameters"]["assignments"]["assignments"]


def feed_count_directly(n, wf):
    wf["connections"].pop("Servers listed?")
    wf["connections"]["List servers from Lite"] = {"main": [[{"node": "Count servers", "type": "main", "index": 0}]]}


LITE_CHECK_PLANTS = [
    ("the webhook has no authentication", lite_check_plant(lambda n, wf: n["Start"]["parameters"].pop("authentication"))),
    ("the webhook has Basic Auth", lite_check_plant(lambda n, wf: n["Start"]["parameters"].update(authentication="basicAuth"))),
    ("the webhook takes another key", lite_check_plant(lambda n, wf: n["Start"]["credentials"]["httpHeaderAuth"].update(id="otherKey0001", name="Other key"))),
    ("the webhook has no credential", lite_check_plant(lambda n, wf: n["Start"].pop("credentials"))),
    ("the webhook answers on receipt", lite_check_plant(lambda n, wf: n["Start"]["parameters"].update(responseMode="onReceived"))),
    ("the answer is the output of the Lite call", lite_check_plant(lambda n, wf: wf["connections"].pop("Servers listed?"))),
    ("the count step keeps the other fields", lite_check_plant(lambda n, wf: n["Count servers"]["parameters"].update(includeOtherFields=True))),
    ("the count step also keeps the servers", lite_check_plant(lambda n, wf: count_rows(n).append(
        {"id": "x", "name": "servers", "value": "={{ $json.content[0].text.servers }}", "type": "object"}))),
    ("the count step keeps the servers instead of a count", lite_check_plant(lambda n, wf: count_rows(n)[0].update(
        value="={{ $json.content[0].text.servers }}"))),
    ("the count step is a second webhook", lite_check_plant(lambda n, wf: n["Count servers"].update(type="n8n-nodes-base.webhook"))),
    # The three copies of the Count servers step that the first check passed (field-1 and field-2, round 1 of PR 507).
    ("the count step is disabled, so n8n passes the Lite answer on", lite_check_plant(lambda n, wf: n["Count servers"].update(disabled=True))),
    ("the count step is in JSON mode and answers the whole item", lite_check_plant(lambda n, wf: n["Count servers"]["parameters"].update(
        mode="raw", jsonOutput="={{ $json }}"))),
    ("the count step keeps a value that is not a number", lite_check_plant(lambda n, wf: (
        n["Count servers"]["parameters"]["options"].update(ignoreConversionErrors=True),
        count_rows(n)[0].update(value="={{ $json.content[0].text.servers }}")))),
    ("the count step continues on error", lite_check_plant(lambda n, wf: n["Count servers"].update(onError="continueRegularOutput"))),
    # field-1's Low: a Lite answer with no list of servers read as 0 servers.
    ("a missing list counts as 0", lite_check_plant(lambda n, wf: count_rows(n)[0].update(
        value="={{ $json.content?.[0]?.text?.servers?.length ?? 0 }}"))),
    ("the Lite call feeds the count step, so a missing list is never asked about", lite_check_plant(feed_count_directly)),
    ("a missing list goes to the count step", lite_check_plant(lambda n, wf: wf["connections"]["Servers listed?"]["main"].__setitem__(
        1, [{"node": "Count servers", "type": "main", "index": 0}]))),
    ("the list check passes any answer", lite_check_plant(lambda n, wf: n["Servers listed?"]["parameters"]["conditions"]["conditions"][0].update(
        leftValue="={{ true }}"))),
    ("the failure step says status ok", lite_check_plant(lambda n, wf: n["List not answered"]["parameters"]["assignments"]["assignments"][0].update(
        value="ok"))),
    ("the failure step is disabled", lite_check_plant(lambda n, wf: n["List not answered"].update(disabled=True))),
]


class LiteCheck(unittest.TestCase):
    def test_the_lite_check_webhook_takes_the_morning_check_key_and_answers_a_count_only(self):
        self.assertEqual(lite_check_problems(LITE_CHECK), [])

    def test_each_planted_defect_of_the_lite_check_is_caught(self):
        import copy
        for name, plant in LITE_CHECK_PLANTS:
            with self.subTest(name):
                copy_ = copy.deepcopy(LITE_CHECK)
                plant(copy_)
                self.assertNotEqual(lite_check_problems(copy_), [], name)

    def test_the_lite_check_export_has_unix_line_ends(self):
        self.assertNotIn(b"\r", (ROOT / "engines" / "n8n" / "workflows" / "lite-mcp-check.json").read_bytes())


# #648, round 1 of PR 688: the message of "List not answered" is fixed text. It holds Lite's status when that is one of Lite's own words
# and `another status` otherwise, and never Lite's message, which can hold the token. The answer goes to the caller of the webhook and to
# whatever keeps the output of its curl.
LITE_CHECK_TOKEN = "f1Tok.en+Q7x9"
LITE_STATUS_WORDS = "['ok', 'empty', 'unavailable', 'not_collected', 'precondition', 'error'].includes($json.content[0].text.status) ? $json.content[0].text.status : 'another status'"
LITE_CHECK_CASES = [
    ("a status word and a message with the token", {"content": [{"text": {"status": "unavailable", "message": "bad " + LITE_CHECK_TOKEN}}]},
     "list_servers answered unavailable"),
    ("each status word", {"content": [{"text": {"status": "not_collected", "message": ""}}]}, "list_servers answered not_collected"),
    ("a status that holds the token", {"content": [{"text": {"status": "x " + LITE_CHECK_TOKEN, "message": "m"}}]},
     "list_servers answered another status"),
    ("a status in another letter case", {"content": [{"text": {"status": "ERROR", "message": "m"}}]}, "list_servers answered another status"),
    ("a status that is an object", {"content": [{"text": {"status": {"a": LITE_CHECK_TOKEN}, "message": "m"}}]},
     "list_servers answered another status"),
    ("a text with no status", {"content": [{"text": "not json"}]}, "Lite answered no list of servers"),
    ("no content", {}, "Lite answered no list of servers"),
]


def lite_check_messages(expression):
    """The message of "List not answered" for each of LITE_CHECK_CASES, with `expression` as its value."""
    assert expression.startswith("={{ ") and expression.endswith(" }}"), expression
    done = subprocess.run([NODE, "-e", LIST_JS_EVAL], input=json.dumps({"expr": expression[4:-3], "items": [c[1] for c in LITE_CHECK_CASES]}),
                          capture_output=True, text=True, encoding="utf-8", timeout=60)
    if done.returncode != 0:
        raise ValueError(done.stderr.strip()[-200:] or "node failed")
    return [g.get("value", g.get("threw")) for g in json.loads(done.stdout)]


def lite_check_message_problems(expression):
    got = lite_check_messages(expression)
    return [f"{name}: the message is {ascii(g)[:200]}" for (name, _, want), g in zip(LITE_CHECK_CASES, got) if g != want]


def lite_check_message_of(wf):
    rows = {n["name"]: n for n in wf["nodes"]}["List not answered"]["parameters"]["assignments"]["assignments"]
    return [r["value"] for r in rows if r["name"] == "message"][0]


@unittest.skipUnless(NODE, "node is not on PATH, so the expressions of the export are not run")
class LiteCheckMessage(unittest.TestCase):
    PLANTS = [
        ("Lite's message is joined back", lambda e: e.replace("'another status')", "'another status') + ': ' + ($json.content[0].text.message ?? '')"),
         "a status word and a message with the token"),
        ("any status is kept", lambda e: e.replace("(" + LITE_STATUS_WORDS + ")", "$json.content[0].text.status"),
         "a status that holds the token"),
        ("a status in another letter case is kept", lambda e: e.replace("['ok', 'empty'", "['ERROR', 'ok', 'empty'"),
         "a status in another letter case"),
        ("a status that is an object is written as text", lambda e: e.replace("(" + LITE_STATUS_WORDS + ")", "String($json.content[0].text.status)"),
         "a status that is an object"),
    ]

    def test_the_message_holds_only_a_status_word_of_lite_and_never_its_text(self):
        self.assertEqual(lite_check_message_problems(lite_check_message_of(LITE_CHECK)), [])

    def test_each_plant_fails_the_case_that_it_names(self):
        expression = lite_check_message_of(LITE_CHECK)
        for description, plant, name in self.PLANTS:
            with self.subTest(description):
                planted = plant(expression)
                self.assertNotEqual(planted, expression, description)
                self.assertTrue(any(p.startswith(name + ":") for p in lite_check_message_problems(planted)), description)


if __name__ == "__main__":
    unittest.main()
