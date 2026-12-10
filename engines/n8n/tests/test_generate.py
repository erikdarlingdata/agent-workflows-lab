"""Test of engines/n8n/generate.py, the n8n export generated from a workflow file (#148 part 7a). n8n is not started.

    python engines/n8n/tests/test_generate.py

The committed engines/n8n/workflows/morning-check.generated.json must equal generate() of workflows/morning-check.json, and the
export must keep the rules that the hand export keeps. Each rule is a function that returns its problems for an export, so the
same function runs on the real export (and gives none) and on a copy with one planted defect (and gives some). The plants
are named in PLANTS, and test_each_plant_is_caught fails on a plant that its rule lets through.

Rules of test_morning_check_workflow.py that are not run on the generated export, and why: the ones that name a node of the hand
export (Settings, Gate result, Server record, Build approvals, the pinned nodes of PR 139, the six token places) read a wiring
that only the hand export has. The generated export reads each answer by the id of the file, and parity with the rows decides what
it sends (part 7b). The rules that are general are run here: the webhook key, the runner credential, the wait of n8n longer than
the limit of the runner, Never Error, the Lite credential, the Wait and the unix line ends.
"""
import copy
import json
import re
import sys
import unittest
from collections import deque
from pathlib import Path

ROOT = Path(__file__).resolve().parents[3]
sys.path.insert(0, str(ROOT / "engines" / "n8n"))
sys.path.insert(0, str(Path(__file__).resolve().parent))
import generate  # noqa: E402
import test_morning_check_workflow as hand  # noqa: E402  (its general rules run on the generated export too)

SOURCE = ROOT / "workflows" / "morning-check.json"
COMMITTED = ROOT / "engines" / "n8n" / "workflows" / "morning-check.generated.json"
DOC = json.loads(SOURCE.read_bytes().decode("utf-8"))
EXPORT = generate.generate(DOC)
FILE = COMMITTED.name
REPORT = "Report section"


def nodes_of(export):
    return {n["name"]: n for n in export["nodes"]}


def reach(export, start):
    """The names of the nodes that a run can reach from start."""
    seen, queue = {start}, deque([start])
    while queue:
        for outputs in export["connections"].get(queue.popleft(), {}).get("main", []):
            for target in outputs:
                if target["node"] not in seen:
                    seen.add(target["node"])
                    queue.append(target["node"])
    return seen


def entries_of(doc):
    """(entry, section, loop id or None) for every entry of the file."""
    found = []

    def walk(entries, section, loop):
        for entry in entries:
            found.append((entry, section, loop))
            if "for_each" in entry:
                walk(entry["do"], section, entry["id"])

    for section in ("parts", "report"):
        walk(doc[section], section, None)
    walk(doc.get("approval", {}).get("then", []), "then", None)
    return found


# ---------------------------------------------------------------- the rules
def step_id_problems(export, doc=DOC):
    names = nodes_of(export)
    return [f"{entry['id']} has no node" for entry, _, _ in entries_of(doc) if entry["id"] not in names]


def never_error_problems(export):
    problems = []
    for node in export["nodes"]:
        if node["type"] == "n8n-nodes-base.httpRequest":
            if node["parameters"]["options"]["response"]["response"].get("neverError") is not True or node.get("onError") != "continueRegularOutput":
                problems.append(f"{node['name']} is not set to Never Error")
        elif node["type"] == "@n8n/n8n-nodes-langchain.mcpClient" and node.get("onError") != "continueRegularOutput":
            problems.append(f"{node['name']} does not continue on an error")
    return problems


def call_problems(export):
    """The runner call and the Lite read, as the hand export has them: URL, credential, and the key header."""
    problems = []
    for node in export["nodes"]:
        if node["type"] == "n8n-nodes-base.httpRequest":
            p = node["parameters"]
            if not p["url"].startswith(hand.RUNNER_URL) or p["url"][len(hand.RUNNER_URL):] not in hand.STEPS:
                problems.append(f"{node['name']} calls a step that is not in steps.json")
            if (p.get("authentication"), p.get("genericAuthType")) != ("genericCredentialType", "httpHeaderAuth") or node.get("credentials") != generate.RUNNER_CREDENTIAL:
                problems.append(f"{node['name']} does not send the key of the runner")
        elif node["type"] == "@n8n/n8n-nodes-langchain.mcpClient" and node.get("credentials") != generate.LITE_CREDENTIAL:
            problems.append(f"{node['name']} does not use the credential Lite MCP token")
    return problems


def wait_limit_problems(export):
    return [f"{name} waits no longer than the limit of the runner" for name in hand.too_short(export["nodes"], hand.LIMITS)]


def webhook_problems(export):
    return hand.webhook_key_problems({FILE: export}, set())


def loop_problems(export):
    """Loop Over Items with batch size 1 (the README: each call that runs per item sits in one), a done way to the aggregate and a
    loop way that comes back."""
    problems = []
    for node in export["nodes"]:
        if node["type"] != "n8n-nodes-base.splitInBatches":
            continue
        outputs = export["connections"].get(node["name"], {}).get("main", [])
        if node["typeVersion"] != 3 or node["parameters"].get("batchSize") != 1:
            problems.append(f"{node['name']} is not Loop Over Items with batch size 1")
        if len(outputs) != 2 or not outputs[0] or not outputs[1]:
            problems.append(f"{node['name']} has no done way or no loop way")
        elif node["name"] not in reach(export, outputs[1][0]["node"]):
            problems.append(f"{node['name']} never gets an item back")
    return problems


WAIT = {"resume": "webhook", "httpMethod": "POST", "incomingAuthentication": "jwtAuth", "responseMode": "responseNode",
        "limitWaitTime": True, "limitType": "atSpecifiedTime"}


def wait_problems(export):
    """The JWT Wait of the README: a POST that the credential Approver key verifies, no webhook suffix, answers through Respond to
    Webhook, one fixed end time."""
    waits = [n for n in export["nodes"] if n["type"] == "n8n-nodes-base.wait"]
    if len(waits) != 1:
        return [f"{len(waits)} Wait nodes"]
    node, problems = waits[0], []
    p = node["parameters"]
    if any(p.get(k) != v for k, v in WAIT.items()) or "webhookSuffix" in p or "maxDateAndTime" not in p:
        problems.append("the Wait is not the JWT Wait of the README")
    if node.get("credentials") != generate.APPROVER_CREDENTIAL:
        problems.append("the Wait does not use the credential Approver key")
    return problems


def stop_problems(export, doc=DOC):
    """Every stop path reaches `report`: a stop of `parts` after start_run reaches Report section, a stop in report reaches Finish run,
    a stop in an item reaches the record of its loop, and a stop before start_run (or in approval.then) ends the run on a Stop and
    Error and never reaches report."""
    names, problems = nodes_of(export), []
    started = False
    for entry, section, loop in entries_of(doc):
        if "step" in entry and entry.get("on_false", "stop") == "stop":
            stop = f"{entry['id']}, stop"
            reached = reach(export, stop) if stop in names else set()
            if loop is not None:
                if f"{loop}, record" not in reached:
                    problems.append(f"{stop} does not reach the record of its loop")
            elif section == "report":
                if "Finish run" not in reached:
                    problems.append(f"{stop} does not reach Finish run")
            elif section == "then" or not started:
                if REPORT in reached or f"{entry['id']}, failed" not in reached:
                    problems.append(f"{stop} does not end the run")
            elif REPORT not in reached:
                problems.append(f"{stop} does not reach {REPORT}")
        if loop is None and section == "parts" and entry["id"] == doc["ledger"]["start_after"]:
            started = True
            if REPORT in reach(export, "Start run, stop") or "Start run, failed" not in reach(export, "Start run, stop"):
                problems.append("Start run, stop does not end the run")
    if REPORT not in names or doc["report"][0]["id"] not in reach(export, REPORT):
        problems.append("Report section does not lead to the first entry of report")
    return problems


# a copy of the file in which `build` stops the run (the real file lets it go on), so that a stop of `parts` after start_run exists
STOP_DOC = copy.deepcopy(DOC)
next(e for e in STOP_DOC["parts"] if e["id"] == "build").pop("on_false")
STOP_EXPORT = generate.generate(STOP_DOC)


def stop_problems_of_parts(export):
    return stop_problems(export, STOP_DOC)


def if_problems(export):
    """Each If has one condition: boolean is true, combinator and, strict types (M2 of field-2 on PR 200)."""
    problems = []
    for node in export["nodes"]:
        if node["type"] != "n8n-nodes-base.if":
            continue
        c = node["parameters"]["conditions"]
        rows = c["conditions"]
        if (len(rows) != 1 or c["combinator"] != "and" or c["options"].get("typeValidation") != "strict"
                or rows[0]["operator"] != {"type": "boolean", "operation": "true", "singleValue": True}
                or not str(rows[0]["leftValue"]).startswith("={{ ")):
            problems.append(f"{node['name']} is not one boolean is true condition with strict types")
    return problems


def wired_problems(export):
    """Every connection names a node that exists, and every node but a trigger is wired in."""
    names, problems = nodes_of(export), []
    fed = set()
    for source, outputs in export["connections"].items():
        if source not in names:
            problems.append(f"{source} is wired but is not a node")
        for way in outputs["main"]:
            for target in way:
                fed.add(target["node"])
                if target["node"] not in names:
                    problems.append(f"{source} goes to {target['node']}, which is not a node")
    for name, node in names.items():
        if name not in fed and node["type"] not in ("n8n-nodes-base.scheduleTrigger", "n8n-nodes-base.webhook"):
            problems.append(f"{name} is fed by nothing")
    return problems


RESUME_CONDITION = hand.NODES["Resume?"]["parameters"]["conditions"]["conditions"][0]
ACCEPTED, REFUSED, RESUME, WAIT_STATE = ("Answer the approver, accepted", "Answer the approver, refused", "Resume?", "Wait state")


def gate_problems(export):
    """The approval gate: Resume? holds one condition that reads what the hand export's Resume? reads (the check of the answer
    said continue true), its true way is the accepted answer and its false way is the refused one. Nothing else decides."""
    names = nodes_of(export)
    if RESUME not in names:
        return [f"no {RESUME} node"]
    problems, c = [], names[RESUME]["parameters"]["conditions"]
    rows = c["conditions"]
    if len(rows) != 1 or c["combinator"] != "and":
        problems.append(f"{RESUME} is not one condition")
    elif rows[0]["leftValue"] != RESUME_CONDITION["leftValue"] or rows[0]["operator"] != RESUME_CONDITION["operator"]:
        problems.append(f"{RESUME} does not read what the Resume? of the hand export reads")
    ways = [[t["node"] for t in way] for way in export["connections"].get(RESUME, {}).get("main", [])]
    if ways != [[ACCEPTED], [REFUSED]]:
        problems.append(f"{RESUME} does not lead true to the accepted answer and false to the refused answer, and nowhere else")
    return problems


def refused_loop_problems(export):
    """The 403 answer goes back to the wait and nowhere else, so a refused claim leaves the run waiting (as the hand export does)."""
    names = nodes_of(export)
    problems = []
    if names[REFUSED]["type"] != "n8n-nodes-base.respondToWebhook" or names[REFUSED]["parameters"].get("options") != {"responseCode": 403}:
        problems.append(f"{REFUSED} is not a Respond to Webhook step with the code 403")
    if [[t["node"] for t in way] for way in export["connections"].get(REFUSED, {}).get("main", [])] != [[WAIT_STATE]]:
        problems.append(f"{REFUSED} does not lead back to {WAIT_STATE} alone")
    return problems


def header_problems(export):
    """A header value is an expression (it starts with "=", so a credential or a path of the run), never a literal key."""
    problems = []
    for node in export["nodes"]:
        p = node["parameters"]
        for row in p.get("headerParameters", {}).get("parameters", []):
            if not str(row.get("value", "")).startswith("="):
                problems.append(f"{node['name']} sends the header {row.get('name')} with a literal value")
        if "jsonHeaders" in p and not str(p["jsonHeaders"]).startswith("="):
            problems.append(f"{node['name']} sends its headers as a literal")
    return problems


def webhook_path_problems(export):
    """Every webhook path is a plain path: n8n reads a parameter that starts with "=" as an expression."""
    return [f"{n['name']} has the path {n['parameters'].get('path')!r}, which is not a plain path" for n in export["nodes"]
            if n["type"] == "n8n-nodes-base.webhook" and not re.fullmatch(r"[A-Za-z0-9][A-Za-z0-9_/-]*", str(n["parameters"].get("path")))]


def go_on_body_problems(export, doc=DOC):
    """A step whose whole body is the answer of a go_on step sends `{}` when that step left no object (ruling GW20 on #148)."""
    go_on = {entry["id"] for entry, _, _ in entries_of(doc) if entry.get("on_false") == "go_on"}
    names, found = nodes_of(export), []
    for entry, _, _ in entries_of(doc):
        if "step" in entry and isinstance(entry.get("in"), str) and entry["in"].split(".")[0] in go_on:
            found.append(entry["id"])
            if not names[entry["id"]]["parameters"]["jsonBody"].endswith(" ?? {}) }}"):
                return [f"{entry['id']} sends no body after a stop of {entry['in'].split('.')[0]}"]
    return [] if found else ["no step reads a whole body from a go_on step"]


def line_problems(data):
    return ["the export has a carriage return"] if b"\r" in data else []


# ---------------------------------------------------------------- the plants
def edited(change):
    def plant(export):
        copy_ = copy.deepcopy(export)
        change(nodes_of(copy_), copy_)
        return copy_
    return plant


def cut(source, target):
    def change(names, export):
        for way in export["connections"][source]["main"]:
            way[:] = [t for t in way if t["node"] != target]
    return change


def drop_node(name):
    return edited(lambda names, export: export["nodes"].remove(names[name]))


PLANTS = [
    ("a step id with no node", step_id_problems, drop_node("log")),
    ("a runner call that is not Never Error", never_error_problems, edited(lambda n, e: n["window"]["parameters"]["options"]["response"]["response"].update(neverError=False))),
    ("a runner call that stops the workflow on an error", never_error_problems, edited(lambda n, e: n["write"].pop("onError"))),
    ("a Lite read that stops the workflow on an error", never_error_problems, edited(lambda n, e: n["blocking"].pop("onError"))),
    ("a runner call to a step that is not in steps.json", call_problems, edited(lambda n, e: n["gate"]["parameters"].update(url=hand.RUNNER_URL + "no-such-step"))),
    ("a runner call with no key", call_problems, edited(lambda n, e: n["gate"].pop("credentials"))),
    ("a Lite read with no token", call_problems, edited(lambda n, e: n["deadlocks"].pop("credentials"))),
    ("a call that n8n gives up on before the runner does", wait_limit_problems, edited(lambda n, e: n["write"]["parameters"]["options"].update(timeout=1000))),
    ("a webhook with no key", webhook_problems, edited(lambda n, e: n["Run by webhook"]["parameters"].pop("authentication"))),
    ("a webhook with another key", webhook_problems, edited(lambda n, e: n["Run by webhook"]["credentials"]["httpHeaderAuth"].update(name="Another key"))),
    ("a loop with batch size 5", loop_problems, edited(lambda n, e: n["servers, loop"]["parameters"].update(batchSize=5))),
    ("a loop that gets no item back", loop_problems, edited(cut("servers, record", "servers, loop"))),
    ("a loop with no done way", loop_problems, edited(lambda n, e: e["connections"]["investigations, loop"]["main"][0].clear())),
    ("a Wait that is not JWT", wait_problems, edited(lambda n, e: n["Wait for approval"]["parameters"].update(incomingAuthentication="none"))),
    ("a Wait with a time interval", wait_problems, edited(lambda n, e: n["Wait for approval"]["parameters"].update(limitType="afterTimeInterval"))),
    ("a Wait with the wrong credential", wait_problems, edited(lambda n, e: n["Wait for approval"]["credentials"]["jwtAuth"].update(name="Other key"))),
    ("a stop of parts that does not reach report", stop_problems_of_parts, edited(cut("build, stop", "Stopped")), STOP_EXPORT),
    ("a stop of parts that goes nowhere", stop_problems_of_parts, edited(lambda n, e: e["connections"].pop("build, stop")), STOP_EXPORT),
    ("a stop in report that does not reach finish_run", stop_problems_of_parts, edited(cut("write, stop", "Report stopped")), STOP_EXPORT),
    ("a stop in an item that does not reach its loop", stop_problems_of_parts, edited(cut("check_input, stop", "investigations, record")), STOP_EXPORT),
    ("a stop before start_run that goes to report", stop_problems_of_parts,
     edited(lambda n, e: e["connections"].update({"window, stop": {"main": [[{"node": "Report section", "type": "main", "index": 0}]]}})), STOP_EXPORT),
    ("a stop in approval.then that goes on to report", stop_problems_of_parts,
     edited(lambda n, e: e["connections"].update({"fixes, stop": {"main": [[{"node": "Report section", "type": "main", "index": 0}]]}})), STOP_EXPORT),
    ("report that does not lead to its first entry", stop_problems_of_parts, edited(cut("Report section", "history")), STOP_EXPORT),
    ("an If with two conditions", if_problems, edited(lambda n, e: n["Approval wanted?"]["parameters"]["conditions"]["conditions"].append(copy.deepcopy(n["Approval wanted?"]["parameters"]["conditions"]["conditions"][0])))),
    ("an If that is not boolean", if_problems, edited(lambda n, e: n["Resume?"]["parameters"]["conditions"]["conditions"][0]["operator"].update(type="string"))),
    ("an If that is not 'is true'", if_problems, edited(lambda n, e: n["Resume?"]["parameters"]["conditions"]["conditions"][0]["operator"].update(operation="notEmpty"))),
    ("an If with the combinator or", if_problems, edited(lambda n, e: n["Resume?"]["parameters"]["conditions"].update(combinator="or"))),
    ("an If with loose types", if_problems, edited(lambda n, e: n["Resume?"]["parameters"]["conditions"]["options"].update(typeValidation="loose"))),
    ("a wire to a node that is not there", wired_problems, edited(lambda n, e: e["connections"]["Start run"]["main"][0].append({"node": "Nowhere", "type": "main", "index": 0}))),
    ("a node that nothing feeds", wired_problems, edited(cut("Start run", "Start run, continued?"))),
    ("Resume? with its ways swapped", gate_problems, edited(lambda n, e: e["connections"]["Resume?"]["main"].reverse())),
    ("Resume? that is always true", gate_problems, edited(lambda n, e: n["Resume?"]["parameters"]["conditions"]["conditions"][0].update(leftValue="={{ true }}"))),
    ("Resume? that reads another answer", gate_problems, edited(lambda n, e: n["Resume?"]["parameters"]["conditions"]["conditions"][0].update(leftValue="={{ $json.headers != null }}"))),
    ("a refused answer that does not loop back to the wait", refused_loop_problems, edited(cut("Answer the approver, refused", "Wait state"))),
    ("a refused answer with the code 200", refused_loop_problems, edited(lambda n, e: n["Answer the approver, refused"]["parameters"]["options"].update(responseCode=200))),
    ("a literal key in a header", header_problems,
     edited(lambda n, e: n["gate"]["parameters"].update(sendHeaders=True, headerParameters={"parameters": [{"name": "x-api-key", "value": "sk-live-0123456789"}]}))),
    ("a webhook path that starts with =", webhook_path_problems, edited(lambda n, e: n["Run by webhook"]["parameters"].update(path="={{ $json.name }}"))),
    ("a webhook path with a space", webhook_path_problems, edited(lambda n, e: n["Run by webhook"]["parameters"].update(path="morning check"))),
    ("a gate body that is no object after a stop of to_gate", go_on_body_problems,
     edited(lambda n, e: n["gate"]["parameters"].update(jsonBody=n["gate"]["parameters"]["jsonBody"].replace(" ?? {}", "")))),
]


class Generated(unittest.TestCase):
    def test_the_committed_export_is_what_generate_makes_of_the_file(self):
        self.assertEqual(COMMITTED.read_bytes(), generate.render(EXPORT))

    def test_the_committed_export_has_unix_line_ends(self):
        self.assertEqual(line_problems(COMMITTED.read_bytes()), [])
        self.assertEqual(line_problems(b"{\r\n}\r\n"), ["the export has a carriage return"])

    def test_the_command_line_writes_the_same_bytes_with_lf(self):
        out = Path(__file__).resolve().parent / "generated-by-the-test.tmp"
        try:
            self.assertEqual(generate.main([str(SOURCE), "--out", str(out)]), 0)
            self.assertEqual(out.read_bytes(), COMMITTED.read_bytes())
        finally:
            if out.exists():
                out.unlink()

    def test_generate_is_stable(self):
        self.assertEqual(generate.render(generate.generate(copy.deepcopy(DOC))), generate.render(EXPORT))

    def test_a_file_the_checker_refuses_is_refused_here(self):
        doc = copy.deepcopy(DOC)
        doc["parts"][1]["tool"] = "no_such_tool"
        with self.assertRaises(ValueError):
            generate.generate(doc)

    def test_a_key_that_is_not_generated_yet_is_refused_and_not_dropped(self):
        doc = copy.deepcopy(DOC)
        doc["parts"][1:3] = [dict(doc["parts"][1]), dict(doc["parts"][2], effect={"key": "list.x", "around": ["list"]})]
        with self.assertRaises(ValueError):
            generate.generate(doc)

    def test_the_report_of_finish_run_is_the_answer_of_the_report_writer_and_another_last_report_step_is_refused(self):
        self.assertEqual(DOC["report"][-1]["step"], generate.REPORT_WRITER)
        self.assertIn("$('write').first().json", nodes_of(EXPORT)["Finish run"]["parameters"]["jsonBody"])
        doc = copy.deepcopy(DOC)
        doc["report"][-1]["step"] = "morning-check-write-report"  # the last entry of report is another step, as submit is in the on-call file
        with self.assertRaisesRegex(ValueError, r"GW22"):
            generate.generate(doc)

    def test_a_workflow_name_that_starts_with_an_equals_sign_is_refused(self):
        doc = copy.deepcopy(DOC)
        doc["workflow"] = "=" + doc["workflow"]
        with self.assertRaisesRegex(ValueError, "starts with '='"):
            generate.generate(doc)

    def test_a_file_id_that_is_the_name_of_a_generated_node_is_refused(self):
        # `Schedule` is made with the triggers, and `Stopped` when a stop of parts after start_run is wired
        for name, base in (("Schedule", DOC), ("Stopped", STOP_DOC)):
            doc = copy.deepcopy(base)
            doc["parts"].insert(2, {"id": name, "tool": "list_servers"})
            with self.subTest(name=name), self.assertRaisesRegex(ValueError, "used twice"):
                generate.generate(doc)

    def test_the_generated_export_does_not_share_a_webhook_path_or_id_with_the_hand_export(self):
        hook = nodes_of(EXPORT)["Run by webhook"]["parameters"]["path"]
        self.assertNotEqual(hook, hand.NODES["Run by webhook"]["parameters"]["path"])
        self.assertNotEqual(EXPORT["id"], hand.WORKFLOW["id"])
        self.assertNotIn(nodes_of(EXPORT)["Wait for approval"]["webhookId"], {n.get("webhookId") for n in hand.WORKFLOW["nodes"]})

    def test_each_trigger_and_the_saved_state_are_as_the_hand_export_has_them(self):
        names = nodes_of(EXPORT)
        self.assertIs(names["Schedule"].get("disabled"), True)
        self.assertEqual(names["Schedule"]["parameters"]["rule"]["interval"][0]["expression"], DOC["trigger"]["schedule"])
        self.assertIs(EXPORT["active"], False)


class Rules(unittest.TestCase):
    def test_every_step_id_of_the_file_has_its_node(self):
        self.assertEqual(step_id_problems(EXPORT), [])
        self.assertGreaterEqual(len(entries_of(DOC)), 25)

    def test_every_call_node_is_set_to_never_error(self):
        self.assertEqual(never_error_problems(EXPORT), [])
        self.assertGreaterEqual(sum(n["type"] in ("n8n-nodes-base.httpRequest", "@n8n/n8n-nodes-langchain.mcpClient") for n in EXPORT["nodes"]), 25)

    def test_every_call_sends_the_runner_key_or_the_lite_token_and_waits_longer_than_the_runner(self):
        self.assertEqual(call_problems(EXPORT), [])
        self.assertEqual(wait_limit_problems(EXPORT), [])

    def test_the_webhook_takes_the_key_of_the_morning_check(self):
        self.assertEqual(webhook_problems(EXPORT), [])

    def test_a_for_each_is_loop_over_items_with_batch_size_1_and_the_wait_is_the_jwt_wait(self):
        self.assertEqual(loop_problems(EXPORT), [])
        self.assertEqual(wait_problems(EXPORT), [])
        self.assertEqual(sum(n["type"] == "n8n-nodes-base.splitInBatches" for n in EXPORT["nodes"]), 5)

    def test_every_stop_reaches_report(self):
        self.assertEqual(stop_problems(EXPORT), [])
        self.assertEqual(stop_problems_of_parts(STOP_EXPORT), [])

    def test_every_if_has_one_boolean_is_true_condition_with_strict_types(self):
        self.assertEqual(if_problems(EXPORT), [])
        self.assertGreaterEqual(sum(n["type"] == "n8n-nodes-base.if" for n in EXPORT["nodes"]), 15)

    def test_every_connection_names_a_node_and_every_node_is_fed(self):
        self.assertEqual(wired_problems(EXPORT), [])

    def test_the_approval_gate_reads_what_the_hand_export_reads_and_a_refusal_loops_back_to_the_wait(self):
        self.assertEqual(gate_problems(EXPORT), [])
        self.assertEqual(refused_loop_problems(EXPORT), [])
        self.assertEqual(RESUME_CONDITION["leftValue"], "={{ $json.output?.continue === true }}")

    def test_no_header_is_a_literal_and_every_webhook_path_is_plain(self):
        self.assertEqual(header_problems(EXPORT), [])
        self.assertEqual(webhook_path_problems(EXPORT), [])
        self.assertEqual(sum(n["type"] == "n8n-nodes-base.webhook" for n in EXPORT["nodes"]), 1)

    def test_the_gate_gets_an_empty_object_after_a_stop_of_to_gate(self):
        self.assertEqual(go_on_body_problems(EXPORT), [])
        self.assertTrue(nodes_of(EXPORT)["gate"]["parameters"]["jsonBody"].endswith("?.output?.gate_input ?? {}) }}"))
        # the entry that is not read from a go_on step keeps its body as it was
        self.assertNotIn("?? {}", nodes_of(EXPORT)["fixes"]["parameters"]["jsonBody"])

    def test_the_ledger_calls_go_as_the_file_states_them(self):
        names = nodes_of(EXPORT)
        start, finish = names["Start run"]["parameters"]["jsonBody"], names["Finish run"]["parameters"]["jsonBody"]
        self.assertIn("call: 'start_run'", start)
        self.assertIn("workflow_name: \"morning-check\"", start)
        for key in ("call: 'finish_run'", "workflow_name: \"morning-check\"", "stop: ", "report: "):
            self.assertIn(key, finish)
        self.assertTrue(names["Start run"]["parameters"]["url"].endswith("/run-ledger"))
        self.assertTrue(names["Finish run"]["parameters"]["url"].endswith("/run-ledger"))
        self.assertIn("window.output.ledger_run_key".split(".")[-1], start)

    def test_a_step_with_tries_retries_and_no_other_call_does(self):
        names = nodes_of(EXPORT)
        self.assertEqual({n for n, node in names.items() if node.get("retryOnFail")}, {"write", "fixes"})
        self.assertEqual((names["write"]["maxTries"], names["write"]["waitBetweenTries"]), (3, 2000))

    def test_a_skipped_step_leaves_its_node_unrun_and_a_path_to_it_reads_null(self):
        text = nodes_of(EXPORT)["variants_checks, list"]["parameters"]["assignments"]["assignments"][0]["value"]
        self.assertIn("catch (e) { return null; }", text)


class Plants(unittest.TestCase):
    def test_each_plant_is_caught_by_its_rule(self):
        for what, rule, plant, *base in PLANTS:
            base = base[0] if base else EXPORT
            with self.subTest(plant=what):
                self.assertEqual(rule(base), [], "the rule must pass on the export that is planted")
                self.assertTrue(rule(plant(base)), what)

    def test_each_rule_has_a_plant(self):
        rules = {row[1] for row in PLANTS}
        for rule in (step_id_problems, never_error_problems, call_problems, wait_limit_problems, webhook_problems, loop_problems,
                     wait_problems, stop_problems_of_parts, if_problems, wired_problems, gate_problems, refused_loop_problems,
                     header_problems, webhook_path_problems, go_on_body_problems):
            self.assertIn(rule, rules, rule.__name__)

    def test_the_webhook_list_of_the_hand_test_names_the_generated_export(self):
        self.assertIn(FILE, hand.EXPORTS)


if __name__ == "__main__":
    unittest.main()
