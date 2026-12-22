"""Test of engines/n8n/generate.py, the n8n export generated from a workflow file (#148 part 7a). n8n is not started.

    python engines/n8n/tests/test_generate.py

The committed engines/n8n/workflows/morning-check.generated.json must equal generate() of workflows/morning-check.json, and the
export must keep the rules of n8n_rules.py and the wiring rules written here. Each rule is a function that returns its problems for
an export, so the same function runs on the real export (and gives none) and on a copy with one planted defect (and gives some).
The plants are named in PLANTS, and test_each_plant_is_caught fails on a plant that its rule lets through.

The rules check the webhook key, the runner credential, the wait of n8n longer than the limit of the runner, Never Error, the Lite
credential, the Wait, the approval gate, the stop paths, the retries, the schedule time and the unix line ends. The generated export
reads each answer by the id of the file, and parity with the rows (test_generated_parity.py) decides what it sends.
"""
import contextlib
import copy
import io
import json
import re
import sys
import types
import unittest
from collections import deque
from pathlib import Path

ROOT = Path(__file__).resolve().parents[3]
sys.path.insert(0, str(ROOT / "engines" / "n8n"))
sys.path.insert(0, str(Path(__file__).resolve().parent))
sys.path.insert(0, str(ROOT / "engines" / "morning-check"))
import generate  # noqa: E402
import ledger_step  # noqa: E402  (the real check of a finish_run body, in run_offline)
import n8n_offline  # noqa: E402
import n8n_rules  # noqa: E402  (the general rules of the exports, run on the generated export)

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
    """The runner call and the Lite read: URL, credential, and the key header."""
    problems = []
    for node in export["nodes"]:
        if node["type"] == "n8n-nodes-base.httpRequest":
            p = node["parameters"]
            if not p["url"].startswith(n8n_rules.RUNNER_URL) or p["url"][len(n8n_rules.RUNNER_URL):] not in n8n_rules.STEPS:
                problems.append(f"{node['name']} calls a step that is not in steps.json")
            if (p.get("authentication"), p.get("genericAuthType")) != ("genericCredentialType", "httpHeaderAuth") or node.get("credentials") != generate.RUNNER_CREDENTIAL:
                problems.append(f"{node['name']} does not send the key of the runner")
        elif node["type"] == "@n8n/n8n-nodes-langchain.mcpClient" and node.get("credentials") != generate.LITE_CREDENTIAL:
            problems.append(f"{node['name']} does not use the credential Lite MCP token")
    return problems


def wait_limit_problems(export):
    return [f"{name} waits no longer than the limit of the runner" for name in n8n_rules.too_short(export["nodes"], n8n_rules.LIMITS)]


def webhook_problems(export):
    return n8n_rules.webhook_key_problems({FILE: export}, set())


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


# What the Resume? of the export holds (the leftValue and the operator), written out here so that the rule of gate_problems does not
# read it back from the export, and so that the operator is pinned too.
RESUME_CONDITION = {"leftValue": "={{ $json.output?.continue === true }}",
                    "operator": {"type": "boolean", "operation": "true", "singleValue": True}}
ACCEPTED, REFUSED, RESUME, WAIT_STATE = ("Answer the approver, accepted", "Answer the approver, refused", "Resume?", "Wait state")


def gate_problems(export):
    """The approval gate: Resume? holds one condition that reads RESUME_CONDITION (the check of the answer
    said continue true), its true way is the accepted answer and its false way is the refused one. Nothing else decides."""
    names = nodes_of(export)
    if RESUME not in names:
        return [f"no {RESUME} node"]
    problems, c = [], names[RESUME]["parameters"]["conditions"]
    rows = c["conditions"]
    if len(rows) != 1 or c["combinator"] != "and":
        problems.append(f"{RESUME} is not one condition")
    elif rows[0]["leftValue"] != RESUME_CONDITION["leftValue"] or rows[0]["operator"] != RESUME_CONDITION["operator"]:
        problems.append(f"{RESUME} does not read what RESUME_CONDITION reads")
    ways = [[t["node"] for t in way] for way in export["connections"].get(RESUME, {}).get("main", [])]
    if ways != [[ACCEPTED], [REFUSED]]:
        problems.append(f"{RESUME} does not lead true to the accepted answer and false to the refused answer, and nowhere else")
    return problems


def refused_loop_problems(export):
    """The 403 answer goes back to the wait and nowhere else, so a refused claim leaves the run waiting."""
    names = nodes_of(export)
    problems = []
    if names[REFUSED]["type"] != "n8n-nodes-base.respondToWebhook" or names[REFUSED]["parameters"].get("options") != {"responseCode": 403}:
        problems.append(f"{REFUSED} is not a Respond to Webhook step with the code 403")
    if [[t["node"] for t in way] for way in export["connections"].get(REFUSED, {}).get("main", [])] != [[WAIT_STATE]]:
        problems.append(f"{REFUSED} does not lead back to {WAIT_STATE} alone")
    return problems


def header_values(value):
    """The leaves of a header or query field: the `value` of each row of a list, each value of an object, or the leaf itself, of any type
    (a number is a literal too). A row's `name` is a name, not a value."""
    if isinstance(value, list):
        return [leaf for item in value for leaf in header_values(item)]
    if isinstance(value, dict):
        return [leaf for key, item in value.items() if key != "name" for leaf in header_values(item)]
    return [value]


def unquoted(text, start=0, inside_braces=False):
    """`text` with its quoted parts taken out: '..' and ".." whole, and the literal parts of a backtick text, but not the `${ }` parts of
    one, which are code. Returns (what is left, the position after what was read)."""
    kept, i, depth = [], start, 0
    while i < len(text):
        c = text[i]
        if c in "'\"":
            i += 1
            while i < len(text) and text[i] != c:
                i += 2 if text[i] == "\\" else 1
            i += 1
        elif c == "`":
            i += 1
            while i < len(text) and text[i] != "`":
                if text[i] == "\\":
                    i += 2
                elif text.startswith("${", i):
                    code, i = unquoted(text, i + 2, True)
                    kept.append(code)
                else:
                    i += 1
            i += 1
        elif inside_braces and c == "}" and depth == 0:
            return "".join(kept), i + 1
        else:
            depth += (c == "{") - (c == "}")
            kept.append(c)
            i += 1
    return "".join(kept), i


def reads_something(leaf):
    """A header or query leaf is a text, and one `={{ }}` expression with a `$` (a credential, a node, the run) outside its quoted texts:
    a number, a text with no {{ }}, a bare `=`, a call over a quoted key (`String('sk-...')`), a quoted key joined to a number and an object
    literal of keys all fail it. One that reads something and also holds a literal (`$json.x ?? 'sk-...'`) passes (PR 319 L1). A boolean
    is a flag, never a key (the HTTP Request option `lowercaseHeaders`), so it passes: tested before the text check, as a bool is an int
    in Python (PR 326 L1)."""
    if isinstance(leaf, bool):
        return True
    if not isinstance(leaf, str):
        return False
    bare = unquoted(leaf)[0]
    inner = re.fullmatch(r"=\s*\{\{(.*)\}\}\s*", bare, re.DOTALL)
    return inner is not None and bare.count("{{") == 1 and "$" in inner.group(1)


def literal_header_problems(value, where):
    """Every field of `value`, at any depth, that is a header or a query (a key with header or query in it, but not the flags and modes
    `sendHeaders` or `specifyQuery`) holds only expressions that read something (reads_something): anything else is a literal (#123
    polish, PR 205 round 2, PR 319 L1)."""
    problems = []
    if isinstance(value, dict):
        for key, item in value.items():
            low = key.lower()
            if ("header" in low or "query" in low) and not low.startswith(("send", "specify")):
                for leaf in header_values(item):
                    if not reads_something(leaf):
                        problems.append(f"{where} sends a literal in {key}: {str(leaf)[:30]!r}")
            else:
                problems += literal_header_problems(item, where)
    elif isinstance(value, list):
        for item in value:
            problems += literal_header_problems(item, where)
    return problems


def header_problems(export):
    """No header or query of any node, in any field of its parameters (a header row, a query row, an option of an MCP node), is a
    literal: each one is an expression that reads a credential or a path of the run, never a key written into the file."""
    return [p for node in export["nodes"] for p in literal_header_problems(node["parameters"], node["name"])]


def webhook_path_problems(export):
    """Every webhook has a path, and it is a plain path of words joined by single slashes: n8n reads a parameter that starts with "="
    as an expression, and routes no empty part."""
    return [f"{n['name']} has the path {n['parameters'].get('path')!r}, which is not a plain path" for n in export["nodes"]
            if n["type"] == "n8n-nodes-base.webhook"
            and not (isinstance(n["parameters"].get("path"), str)
                     and re.fullmatch(r"[A-Za-z0-9][A-Za-z0-9_-]*(/[A-Za-z0-9_-]+)*", n["parameters"]["path"]))]


def go_on_body_problems(export, doc=DOC):
    """A step whose whole body is the answer of a go_on step sends `{}` when that step left no object (ruling GW20 on #148). The
    whole body is pinned, as the generator reads a path: the go_on node read where it did not run gives null, then the fields of the
    path, then ` ?? {}`, inside JSON.stringify, so a body read from another node or field and ended in ` ?? {}` fails too."""
    go_on = {entry["id"]: loop for entry, _, loop in entries_of(doc) if entry.get("on_false") == "go_on"}
    names, found = nodes_of(export), []
    for entry, _, loop in entries_of(doc):
        if "step" in entry and isinstance(entry.get("in"), str) and entry["in"].split(".")[0] in go_on:
            head, *fields = entry["in"].split(".")
            read = f"$('{head}').item.json" if go_on[head] == loop and loop is not None else f"$('{head}').first().json"
            want = ("={{ JSON.stringify((() => { try { return " + read + "; } catch (e) { return null; } })()"
                    + "".join("?." + field for field in fields) + " ?? {}) }}")
            found.append(entry["id"])
            if names[entry["id"]]["parameters"]["jsonBody"] != want:
                return [f"{entry['id']} sends no body after a stop of {head}, or reads another one"]
    return [] if found else ["no step reads a whole body from a go_on step"]


def line_problems(data):
    return ["the export has a carriage return"] if b"\r" in data else []


# The rules below read the wiring, so that a change of the generator that is regenerated into the committed export is still caught:
# the bytes case (the export equals generate()) says only that the two agree, these say what the export must be. Each expectation
# is written here from the file, never read back from generate.py.
def ways_of(export, name):
    # a runner call sits behind its `body fits?` If (#212): a wire to the check is read as a wire to the call
    return [[t["node"].removesuffix(", body fits?") for t in way] for way in export["connections"].get(name, {}).get("main", [])]


def fed_by(export, name):
    # the feeders of a runner call are those of its `body fits?` If (#212), whose own wire to the call is not a feeder
    check = name + ", body fits?"
    name = check if any(n["name"] == check for n in export["nodes"]) else name
    return sorted(source for source, outputs in export["connections"].items() for way in outputs["main"] for t in way if t["node"] == name)


def walk(export, start, take=lambda name, output, target: True):
    """The names a run reaches from start when take(node, output, target) says which wires it follows."""
    seen, queue = {start}, deque([start])
    while queue:
        name = queue.popleft()
        for output, way in enumerate(export["connections"].get(name, {}).get("main", [])):
            for target in way:
                if target["node"] not in seen and take(name, output, target["node"]):
                    seen.add(target["node"])
                    queue.append(target["node"])
    return seen


def no_stop(name, output, target):
    """The wires of a run with no stop: a `continued?` leaves by its true way, and nothing enters a `<id>, stop` node."""
    return not (name.endswith(", continued?") and output == 1) and not target.endswith(", stop")


def choosing(choice):
    """take for walk: an If named in choice leaves only by the output given, every other node by all its outputs."""
    return lambda name, output, target: choice.get(name, output) == output


def rows_of(export, name):
    return {row["name"]: (row["value"], row["type"]) for row in nodes_of(export)[name]["parameters"]["assignments"]["assignments"]}


CONTINUED = "={{ $json.output?.continue === true }}"


def continued_problems(export, doc=DOC):
    """Each step that stops the run has `<id>, continued?` on the continue of its answer: true goes on, and false goes to `<id>, stop`
    alone."""
    names, problems = nodes_of(export), []
    for entry, _, _ in entries_of(doc):
        if "step" not in entry or entry.get("on_false", "stop") != "stop":
            continue
        gate, stop = f"{entry['id']}, continued?", f"{entry['id']}, stop"
        ways = ways_of(export, gate)
        if gate not in names or names[gate]["parameters"]["conditions"]["conditions"][0]["leftValue"] != CONTINUED:
            problems.append(f"{gate} does not read the continue of the answer")
        if len(ways) != 2 or ways[1] != [stop] or not ways[0] or stop in ways[0]:
            problems.append(f"{gate} does not go on when true and to {stop} alone when false")
    return problems


def for_each_problems(export, doc=DOC):
    """The nodes of each for_each: list, any? (true to the items, false to none), the loop, the record that gives `{<as>: item, <each
    do id>: its answer}` back, the collection, and one final Set that both the done way and the empty way end in."""
    problems = []
    for entry, _, _ in entries_of(doc):
        if "for_each" not in entry:
            continue
        id_, loop, record = entry["id"], f"{entry['id']}, loop", f"{entry['id']}, record"
        wanted = {f"{id_}, list": [[f"{id_}, any?"]], f"{id_}, any?": [[f"{id_}, items"], [f"{id_}, none"]], f"{id_}, items": [[loop]],
                  f"{id_}, none": [[id_]], f"{id_}, collected": [[id_]], record: [[loop]]}
        for name, ways in wanted.items():
            if ways_of(export, name) != ways:
                problems.append(f"{name} does not lead to {ways}")
        done_and_pass = ways_of(export, loop)
        if len(done_and_pass) != 2 or done_and_pass[0] != [f"{id_}, collected"] or len(done_and_pass[1]) != 1:
            problems.append(f"{loop} does not lead its done way to {id_}, collected and its loop way to one node")
        elif record not in walk(export, done_and_pass[1][0], no_stop):
            problems.append(f"a pass of {loop} with no stop does not reach {record}")
        for item in entry["do"]:
            if item["id"] in nodes_of(export) and record not in reach(export, item["id"]):
                problems.append(f"{item['id']} does not reach {record}")
        rows = rows_of(export, record)
        if list(rows) != [entry["as"]] + [item["id"] for item in entry["do"]]:
            problems.append(f"{record} does not give back the item and each answer of the do list")
        for item in entry["do"]:
            if f"$('{item['id']}').item.json" not in rows.get(item["id"], ("",))[0]:
                problems.append(f"{record} does not read the answer of {item['id']} of this pass")
    return problems


def item_read_problems(export, doc=DOC):
    """An id of a do list is read with `.item` (the pass), never with `.first()`, `.last()` or `.all()`, which give the answer of an
    earlier pass for a step that did not run in this one."""
    inside = {entry["id"] for entry, _, loop in entries_of(doc) if loop is not None}
    problems = []
    for node in export["nodes"]:
        for found in re.findall(r"\$\('([^']+)'\)\.(first|last|all)\(", json.dumps(node["parameters"])):
            if found[0] in inside:
                problems.append(f"{node['name']} reads {found[0]} with .{found[1]}()")
    return problems


def happy_problems(export):
    """A run with no stop goes from the clock to Finish run: every entry of parts and report leads on to the next, and the last one of
    report leads to Finish run."""
    if "Finish run" not in walk(export, "Run clock", no_stop):
        return ["a run with no stop does not reach Finish run"]
    return []


APPROVAL_NODES = {"Approval wanted?", "Wait state", "Wait for approval", "decide", "No approval to wait for", "Run finished"}


def stop_ends_problems(export, start):
    """A stop that goes through Finish run (`start` is its Set) ends the run there, with no check, decide or fix after it (the
    parity row stop-write).
    The ledger answers continue true for a finish_run that records failed, so "Run stopped?" ends the run, and no node of the
    approval runs. A run that had no stop still goes on to the approval."""
    names, problems = nodes_of(export), []
    if ways_of(export, "Finish run, continued?")[1:] != [["Finish run, stop"]]:
        problems.append("Finish run, continued? does not lead its false way to Finish run, stop alone")
    after = {"Finish run, continued?": 0}
    for what, choice, ends in (("a finish_run that failed", {"Finish run, continued?": 1}, "Finish run, failed"),
                               ("a stop that finish_run recorded", {"Finish run, continued?": 0, "Run stopped?": 0}, "Run, failed")):
        reached = walk(export, start, choosing(choice))
        if reached & APPROVAL_NODES:
            problems.append(f"after {what} the run reaches {sorted(reached & APPROVAL_NODES)}")
        if ends not in reached:
            problems.append(f"after {what} the run does not end on {ends}")
    if "Wait for approval" not in walk(export, "Finish run", choosing({**after, "Run stopped?": 1})):
        problems.append("a run with no stop does not reach the approval after Finish run")
    if "Run stopped?" not in names:
        return problems + ["no Run stopped? after Finish run"]
    if ways_of(export, "Run stopped?") != [["Run, stop"], ["Approval wanted?"]]:
        problems.append("Run stopped? does not lead true to Run, stop and false to Approval wanted?")
    text = names["Run stopped?"]["parameters"]["conditions"]["conditions"][0]["leftValue"]
    for stopped in ("Stopped", "Report stopped"):
        if stopped in names and f"$('{stopped}')" not in text:
            problems.append(f"Run stopped? does not read {stopped}")
    return problems


def report_stop_problems(export):
    return stop_ends_problems(export, "write, stop")


def parts_stop_problems(export):
    return stop_ends_problems(export, "build, stop")


AFTER = "(() => { try { return $('approvals').first().json; } catch (e) { return null; } })()"
LAST = "$('Wait for approval').last().json"
CHECK_BODY = "={{ JSON.stringify({ authorization: $json.headers.authorization ?? null, body: $json.body ?? null, requests: " + AFTER + "?.output?.requests }) }}"
SIGNED_ROWS = {
    "requests": ("={{ " + AFTER + "?.output?.requests }}", "array"),
    "jwt_payload": ("={{ $('Check resume').last().json.output?.jwt_payload }}", "object"),
    "authorization": (f"={{{{ {LAST}.headers.authorization ?? ('Bearer ' + (typeof {LAST}.body === 'string' ? JSON.parse({LAST}.body) : {LAST}.body).token) }}}}", "string"),
    # GW26: all five keys of decide on every path (the interpreter and the Windmill decide input send them)
    "resume_check": ("={{ $('Check resume').last().json.output ?? null }}", "object"),
    "wait_ran_out": ("={{ false }}", "boolean"),
}
NO_ANSWER_ROWS = {
    "requests": SIGNED_ROWS["requests"],
    "jwt_payload": ("={{ null }}", "object"),
    "authorization": ("={{ null }}", "string"),
    # GW28 (#243): the last check that ran, which an answer refused for its size never replaces
    "resume_check": ("={{ $('Check resume, checked').isExecuted ? ($('Check resume, checked').last().json.output ?? null) : null }}", "object"),
    "wait_ran_out": ("={{ $('Wait for approval').isExecuted }}", "boolean"),
}
SIGNED, NO_ANSWER, CHECK = "Decide input, signed", "Decide input, no answer", "Check resume"
CHECKED_IF, CHECKED, TOO_LARGE = "Check resume, checked?", "Check resume, checked", "Check resume, body too large"
# GW29 (#243): the runner's 413 has `refused` body_too_large, and the `body too large` Set of the call has the outcome in its output
CHECKED_CONDITION = "={{ $json.refused !== \"body_too_large\" && $json.output?.outcome !== \"body_too_large\" }}"
APPROVAL_WIRES = {"Approval wanted?": [["Wait state"], ["No approval to wait for"]], "Wait state": [["Wait for approval"]],
                  "Wait for approval": [["Answer came?"]], "Answer came?": [[CHECK], [NO_ANSWER]], CHECK: [[CHECKED_IF]],
                  TOO_LARGE: [[CHECKED_IF]], CHECKED_IF: [[CHECKED], [RESUME]], CHECKED: [[RESUME]],
                  ACCEPTED: [[SIGNED]], SIGNED: [["decide"]], NO_ANSWER: [["decide"]]}


def approval_problems(export):
    """The wait, the check of an answer and the two inputs of decide, as the generator wires and fills them: the check is fed by
    Answer came? (true) alone, the signed input only by the accepted answer, the input with no answer only by Answer came? (false),
    and decide by those two inputs and nothing else. The rows of each node are written out whole (#521, #576)."""
    names, problems = nodes_of(export), []
    for name, ways in APPROVAL_WIRES.items():
        if ways_of(export, name) != ways:
            problems.append(f"{name} does not lead to {ways}")
    for name, feeders in ((CHECK, ["Answer came?"]), (SIGNED, [ACCEPTED]), (NO_ANSWER, ["Answer came?"]), ("decide", sorted([SIGNED, NO_ANSWER])),
                          (CHECKED_IF, sorted([CHECK, TOO_LARGE])), (CHECKED, [CHECKED_IF]), (RESUME, sorted([CHECKED, CHECKED_IF]))):
        if fed_by(export, name) != feeders:
            problems.append(f"{name} is fed by {fed_by(export, name)}, not by {feeders}")
    if names["Answer came?"]["parameters"]["conditions"]["conditions"][0]["leftValue"] != "={{ $json.headers != null }}":
        problems.append("Answer came? does not read the headers of the call that resumed the wait")
    if CHECKED_IF not in names or names[CHECKED_IF]["parameters"]["conditions"]["conditions"][0]["leftValue"] != CHECKED_CONDITION:
        problems.append(f"{CHECKED_IF} does not read the size refusal of the runner and of the body too large Set (GW29)")
    if CHECKED not in names or names[CHECKED]["type"] != "n8n-nodes-base.noOp":
        problems.append(f"{CHECKED} is not a NoOp, which passes the answer on as it is")
    check = names[CHECK]
    if (check["parameters"]["url"], check["parameters"]["method"], check["parameters"]["jsonBody"]) != (n8n_rules.RUNNER_URL + "approval-check-resume", "POST", CHECK_BODY):
        problems.append("Check resume is not a POST of the header, the body and the requests to approval-check-resume")
    if "retryOnFail" in check or "maxTries" in check:
        problems.append("Check resume is retried")
    if rows_of(export, SIGNED) != SIGNED_ROWS:
        problems.append("Decide input, signed is not the requests, the claims of Check resume and the token of the header (or of the body, #521)")
    if rows_of(export, NO_ANSWER) != NO_ANSWER_ROWS:
        problems.append("Decide input, no answer is not the requests, no claims, no token, the check when it ran and wait_ran_out (#576)")
    if names["decide"]["parameters"]["jsonBody"] != "={{ JSON.stringify($json) }}":
        problems.append("decide does not send the item of its input as it is")
    return problems


# GW28 and GW29 (#243) on the wait of the export, run offline from "Wait state" by approval_rounds of n8n_rules.py: a first answer
# whose check refuses it, a second answer, the end of the wait, and the resume_check that decide gets. The export is made with a
# small limit, so a second answer of twice that size is refused by its `body too large` Set and no check call is made.
SMALL_LIMIT = 10000
SMALL_EXPORT = generate.generate(DOC, max_body_bytes=SMALL_LIMIT)
SIZE_ROUNDS = [("the second answer is over the limit of the export, so its body too large Set answers in place of the check",
                None, "x" * (2 * SMALL_LIMIT), n8n_rules.FIRST_CHECK["output"])] + n8n_rules.SIZE_ROUNDS


def size_refusal_problems(export):
    """An answer refused for its size (the Set of the export, or the runner's 413 with its marker) never replaces the check before
    it, and any other answer of the check does: decide gets the first check, the second check, or null after a 429 or a 504."""
    fits = nodes_of(export).get(CHECK + ", body fits?")
    if fits is None or f"<= {SMALL_LIMIT}" not in fits["parameters"]["conditions"]["conditions"][0]["leftValue"]:
        return [f"the export does not refuse a check body over {SMALL_LIMIT} bytes, which the rounds need"]
    return n8n_rules.size_refusal_problems(export, "approvals", SIZE_ROUNDS)


def set_checked(condition):
    return edited(lambda n, e: n[CHECKED_IF]["parameters"]["conditions"]["conditions"][0].update(leftValue=condition))


def tries_problems(export, doc=DOC):
    """n8n makes 2 to 5 tries when a node retries on fail, so `tries` 1 is no retry setting, 2 to 5 is the number, and no node retries
    with another number of tries."""
    names, problems = nodes_of(export), []
    for entry, _, _ in entries_of(doc):
        if "step" not in entry:
            continue
        node, tries = names[entry["id"]], entry.get("tries")
        if tries is not None and tries > 1:
            if node.get("retryOnFail") is not True or node.get("maxTries") != tries:
                problems.append(f"{entry['id']} does not retry {tries} times")
        elif "retryOnFail" in node or "maxTries" in node:
            problems.append(f"{entry['id']} retries with tries {tries}")
    problems += [f"{n['name']} has maxTries {n.get('maxTries')}, and n8n makes 2 to 5" for n in export["nodes"]
                 if n.get("retryOnFail") and not 2 <= n.get("maxTries", 0) <= 5]
    return problems


def resume_link_problems(export, doc=DOC):
    """The resume link of the file is the one that n8n gives the run: each `$resume_url` of the file is read from
    `$execution.resumeUrl` in the export, and the export holds no link of its own (a path with /resume/ in it is the LangGraph form,
    which does not resume a Wait of n8n). The offline run hands the export the fixture's link, so a link built by hand from the
    execution id gives the same row there: this rule is what tells them apart."""
    wanted = {entry["id"] for entry, _, _ in entries_of(doc) if "$resume_url" in json.dumps(entry)}
    text = json.dumps([n["parameters"] for n in export["nodes"]])
    problems = []
    if not wanted:
        problems.append("the file reads no $resume_url, so there is no link to check")
    # A call reads its link in its body, and its size check (`<call>, body fits?`) reads the same body again, so the size checks are left
    # out. The nodes that read the link are then the ids of the entries that hold $resume_url, as a set and not a count: a count stays
    # right when a body builds its own link and another node reads the link, or when the size check alone still reads it (#123 polish,
    # PR 237 L3, PR 319 M1).
    reading = {n["name"] for n in export["nodes"] if not n["name"].endswith(", body fits?") and "$execution.resumeUrl" in json.dumps(n["parameters"])}
    if reading != wanted:
        problems.append(f"{sorted(reading)} read $execution.resumeUrl, the file's {sorted(wanted)} hold $resume_url")
    if "/resume/" in text:
        problems.append("the export holds a /resume/ link of its own")
    return problems


def hand_built_link(names, export):
    """P5 of the review: `$resume_url` as the LangGraph form built from the execution id, in place of `$execution.resumeUrl`."""
    text = json.dumps(export["nodes"]).replace("$execution.resumeUrl", "'http://127.0.0.1:5678/langgraph/morning-check/resume/' + String($execution.id)")
    export["nodes"][:] = json.loads(text)


OWN_LINK = "'http://127.0.0.1:5678/webhook-waiting/' + String($execution.id)"  # no /resume/ in it, so the other rule does not see it


def own_link_with_count_kept(names, export):
    """#123 polish (PR 237 L3): the first `$execution.resumeUrl` becomes a link built from the execution id with no /resume/ in it (the
    other rule of resume_link_problems does not see it), and another node reads `$execution.resumeUrl` so that the count stays."""
    text = json.dumps(export["nodes"]).replace("$execution.resumeUrl", OWN_LINK, 1)
    export["nodes"][:] = json.loads(text)
    nodes_of(export)["Run clock"]["parameters"]["unused"] = "={{ $execution.resumeUrl }}"


def own_link_in(*node_names, read_in=None):
    """PR 319 M1: each node named builds its own link (every `$execution.resumeUrl` of it becomes OWN_LINK), and `read_in`, when given, is a
    node outside the file's entries that reads `$execution.resumeUrl` in its place."""
    def change(names, export):
        for name in node_names:
            parameters = names[name]["parameters"]
            parameters.update(json.loads(json.dumps(parameters).replace("$execution.resumeUrl", OWN_LINK)))
        if read_in:
            names[read_in]["parameters"]["unused"] = "={{ $execution.resumeUrl }}"
    return change


ONE_DOC = copy.deepcopy(DOC)
next(e for e in ONE_DOC["report"] if e["id"] == "write")["tries"] = 1
ONE_EXPORT = generate.generate(ONE_DOC)


def tries_of_one_problems(export):
    return tries_problems(export, ONE_DOC)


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
            way[:] = [t for t in way if t["node"] not in (target, target + ", body fits?")]  # a call is wired through its check (#212)
    return change


def drop_node(name):
    return edited(lambda names, export: export["nodes"].remove(names[name]))


PLANTS = [
    ("a step id with no node", step_id_problems, drop_node("log")),
    ("a runner call that is not Never Error", never_error_problems, edited(lambda n, e: n["window"]["parameters"]["options"]["response"]["response"].update(neverError=False))),
    ("a runner call that stops the workflow on an error", never_error_problems, edited(lambda n, e: n["write"].pop("onError"))),
    ("a Lite read that stops the workflow on an error", never_error_problems, edited(lambda n, e: n["blocking"].pop("onError"))),
    ("a runner call to a step that is not in steps.json", call_problems, edited(lambda n, e: n["gate"]["parameters"].update(url=n8n_rules.RUNNER_URL + "no-such-step"))),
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
    ("a node that nothing feeds", wired_problems, edited(lambda n, e: [cut("Start run", "Start run, continued?")(n, e), cut("Start run, body too large", "Start run, continued?")(n, e)])),
    ("Resume? with its ways swapped", gate_problems, edited(lambda n, e: e["connections"]["Resume?"]["main"].reverse())),
    ("Resume? that is always true", gate_problems, edited(lambda n, e: n["Resume?"]["parameters"]["conditions"]["conditions"][0].update(leftValue="={{ true }}"))),
    ("Resume? that asks another operation", gate_problems, edited(lambda n, e: n["Resume?"]["parameters"]["conditions"]["conditions"][0]["operator"].update(operation="notEmpty"))),
    ("Resume? that reads another answer", gate_problems, edited(lambda n, e: n["Resume?"]["parameters"]["conditions"]["conditions"][0].update(leftValue="={{ $json.headers != null }}"))),
    ("a refused answer that does not loop back to the wait", refused_loop_problems, edited(cut("Answer the approver, refused", "Wait state"))),
    ("a refused answer with the code 200", refused_loop_problems, edited(lambda n, e: n["Answer the approver, refused"]["parameters"]["options"].update(responseCode=200))),
    ("a literal key in a header", header_problems,
     edited(lambda n, e: n["gate"]["parameters"].update(sendHeaders=True, headerParameters={"parameters": [{"name": "x-api-key", "value": "sk-live-0123456789"}]}))),
    ("a webhook path that starts with =", webhook_path_problems, edited(lambda n, e: n["Run by webhook"]["parameters"].update(path="={{ $json.name }}"))),
    ("a webhook path with a space", webhook_path_problems, edited(lambda n, e: n["Run by webhook"]["parameters"].update(path="morning check"))),
    ("a gate body that is no object after a stop of to_gate", go_on_body_problems,
     edited(lambda n, e: n["gate"]["parameters"].update(jsonBody=n["gate"]["parameters"]["jsonBody"].replace(" ?? {}", "")))),
    # #123 polish (PR 195 and PR 205 round 2, PR 237): the plants these rules let through before they were widened
    ("a literal key wrapped in an expression", header_problems,
     edited(lambda n, e: n["gate"]["parameters"].update(sendHeaders=True, headerParameters={"parameters": [{"name": "x-api-key", "value": "={{ 'sk-live-0123456789' }}"}]}))),
    ("a literal key after a bare =", header_problems,
     edited(lambda n, e: n["gate"]["parameters"].update(sendHeaders=True, headerParameters={"parameters": [{"name": "x-api-key", "value": "=sk-live-0123456789"}]}))),
    ("a literal key in a query parameter", header_problems,
     edited(lambda n, e: n["gate"]["parameters"].update(sendQuery=True, queryParameters={"parameters": [{"name": "api_key", "value": "sk-live-0123456789"}]}))),
    ("a literal key in a header of an MCP option", header_problems,
     edited(lambda n, e: n["deadlocks"]["parameters"]["options"].update(headers={"Authorization": "Bearer sk-live-0123456789"}))),
    # PR 319 L1: a literal under a call, joined to a number, in an object, as a number, or next to a second expression
    ("a literal key under String()", header_problems,
     edited(lambda n, e: n["gate"]["parameters"].update(sendHeaders=True, headerParameters={"parameters": [{"name": "x-api-key", "value": "={{ String('sk-live-0123456789') }}"}]}))),
    ("a literal key joined to a number", header_problems,
     edited(lambda n, e: n["gate"]["parameters"].update(sendHeaders=True, headerParameters={"parameters": [{"name": "x-api-key", "value": "={{ 'sk-live-' + 0 }}"}]}))),
    ("a literal key in an object in jsonHeaders", header_problems,
     edited(lambda n, e: n["gate"]["parameters"].update(sendHeaders=True, specifyHeaders="json", jsonHeaders='={{ { "x-api-key": "sk-live-0123456789" } }}'))),
    ("a header value that is a number", header_problems,
     edited(lambda n, e: n["gate"]["parameters"].update(sendHeaders=True, headerParameters={"parameters": [{"name": "x-api-key", "value": 123456789012}]}))),
    ("a literal key beside a second expression", header_problems,
     edited(lambda n, e: n["gate"]["parameters"].update(sendHeaders=True, headerParameters={"parameters": [{"name": "x-api-key", "value": "={{ 'sk-live-0123456789' }}{{ $json.x }}"}]}))),
    ("a webhook with no path", webhook_path_problems, edited(lambda n, e: n["Run by webhook"]["parameters"].pop("path"))),
    ("a webhook path with an empty part", webhook_path_problems, edited(lambda n, e: n["Run by webhook"]["parameters"].update(path="morning//check"))),
    ("a webhook path that ends in a slash", webhook_path_problems, edited(lambda n, e: n["Run by webhook"]["parameters"].update(path="morning-check/"))),
    ("a webhook path that is a number", webhook_path_problems, edited(lambda n, e: n["Run by webhook"]["parameters"].update(path=5))),
    ("a gate body read from another node, ended in ?? {}", go_on_body_problems,
     edited(lambda n, e: n["gate"]["parameters"].update(jsonBody=n["gate"]["parameters"]["jsonBody"].replace("$('to_gate')", "$('window')")))),
    ("a gate body read from another field of to_gate, ended in ?? {}", go_on_body_problems,
     edited(lambda n, e: n["gate"]["parameters"].update(jsonBody=n["gate"]["parameters"]["jsonBody"].replace("?.gate_input", "?.window_end")))),
    # the plants of a generator change that is regenerated into the export (the second seat's list on PR 205), each by a rule on the wiring
    ("an empty list that never reaches the Set of its loop", for_each_problems, edited(cut("servers, none", "servers"))),
    ("the last entry of an item that never reaches the record", for_each_problems, edited(cut("query_store_health", "servers, record"))),
    ("a record that drops the answers of its do list", for_each_problems,
     edited(lambda n, e: n["servers, record"]["parameters"]["assignments"]["assignments"].__delitem__(slice(2, None)))),
    ("an any? with its two ways swapped", for_each_problems, edited(lambda n, e: e["connections"]["servers, any?"]["main"].reverse())),
    ("a none on the true way of any?", for_each_problems, edited(lambda n, e: e["connections"]["servers, any?"]["main"][0].append({"node": "servers, none", "type": "main", "index": 0}))),
    ("the end of report that never reaches Finish run", happy_problems, edited(cut("write, continued?", "Finish run"))),
    ("a continued? with its two ways swapped", continued_problems, edited(lambda n, e: e["connections"]["write, continued?"]["main"].reverse())),
    ("a continued? that reads no answer", continued_problems, edited(lambda n, e: n["gate, continued?"]["parameters"]["conditions"]["conditions"][0].update(leftValue="={{ true }}"))),
    ("every .item read that became .first()", item_read_problems,
     edited(lambda n, e: [n[name]["parameters"].update(json.loads(json.dumps(n[name]["parameters"]).replace(".item.json", ".first().json"))) for name in n])),
    ("Finish run, continued? with its false way on to the approval", report_stop_problems,
     edited(lambda n, e: e["connections"]["Finish run, continued?"]["main"].__setitem__(1, [{"node": "Approval wanted?", "type": "main", "index": 0}]))),
    ("a failed report write that goes on to the approval (no Run stopped?)", report_stop_problems,
     edited(lambda n, e: (e["connections"]["Finish run, continued?"]["main"].__setitem__(0, [{"node": "Approval wanted?", "type": "main", "index": 0}]),
                          e["nodes"].remove(n["Run stopped?"])))),
    ("a Run stopped? with its ways swapped", report_stop_problems, edited(lambda n, e: e["connections"]["Run stopped?"]["main"].reverse())),
    ("a Run stopped? that never sees the stop", report_stop_problems,
     edited(lambda n, e: n["Run stopped?"]["parameters"]["conditions"]["conditions"][0].update(leftValue="={{ false }}"))),
    ("a stop of parts that goes on to the approval (no Run stopped?)", parts_stop_problems,
     edited(lambda n, e: (e["connections"]["Finish run, continued?"]["main"].__setitem__(0, [{"node": "Approval wanted?", "type": "main", "index": 0}]),
                          e["nodes"].remove(n["Run stopped?"]))), STOP_EXPORT),
    ("Approval wanted? with its false way to the Wait", approval_problems,
     edited(lambda n, e: e["connections"]["Approval wanted?"]["main"].__setitem__(1, [{"node": "Wait state", "type": "main", "index": 0}]))),
    ("Answer came? that reads the body, not the headers", approval_problems,
     edited(lambda n, e: n["Answer came?"]["parameters"]["conditions"]["conditions"][0].update(leftValue="={{ $json.body != null }}"))),
    ("Check resume that drops the body (#521)", approval_problems,
     edited(lambda n, e: n[CHECK]["parameters"].update(jsonBody=n[CHECK]["parameters"]["jsonBody"].replace("body: $json.body ?? null, ", "")))),
    ("Check resume that calls another step", approval_problems, edited(lambda n, e: n[CHECK]["parameters"].update(url=n8n_rules.RUNNER_URL + "approval-decide"))),
    ("Check resume that is retried", approval_problems, edited(lambda n, e: n[CHECK].update(retryOnFail=True, maxTries=3))),
    ("Check resume fed by the Wait, not by Answer came?", approval_problems,
     edited(lambda n, e: (e["connections"]["Answer came?"]["main"].__setitem__(0, [{"node": "Decide input, no answer", "type": "main", "index": 0}]),
                          e["connections"]["Wait for approval"]["main"][0].append({"node": CHECK, "type": "main", "index": 0})))),
    ("Decide input, signed that takes the token of the body first (#521)", approval_problems,
     edited(lambda n, e: [row.update(value=row["value"].replace("headers.authorization ?? ", "body.token ?? ")) for row in n[SIGNED]["parameters"]["assignments"]["assignments"] if row["name"] == "authorization"])),
    ("Decide input, signed fed by Check resume, not by the accepted answer", approval_problems,
     edited(lambda n, e: (e["connections"][ACCEPTED]["main"][0].clear(), e["connections"][CHECK]["main"][0].append({"node": SIGNED, "type": "main", "index": 0})))),
    ("Decide input, no answer fed by the Wait, not by Answer came?", approval_problems,
     edited(lambda n, e: (e["connections"]["Answer came?"]["main"].__setitem__(1, []),
                          e["connections"]["Wait for approval"]["main"][0].append({"node": NO_ANSWER, "type": "main", "index": 0})))),
    ("Decide input, no answer without wait_ran_out (#576)", approval_problems,
     edited(lambda n, e: n[NO_ANSWER]["parameters"]["assignments"]["assignments"].__delitem__(-1))),
    ("Decide input, signed without resume_check (GW26)", approval_problems,
     edited(lambda n, e: n[SIGNED]["parameters"]["assignments"]["assignments"].__delitem__(-2))),
    ("Decide input, signed without wait_ran_out (GW26)", approval_problems,
     edited(lambda n, e: n[SIGNED]["parameters"]["assignments"]["assignments"].__delitem__(-1))),
    ("Decide input, signed that reads wait_ran_out from the Wait (GW26)", approval_problems,
     edited(lambda n, e: [row.update(value="={{ $('Wait for approval').isExecuted }}") for row in n[SIGNED]["parameters"]["assignments"]["assignments"] if row["name"] == "wait_ran_out"])),
    ("Decide fed by the signed input alone", approval_problems, edited(cut(NO_ANSWER, "decide"))),
    ("a resume link built by hand, not $execution.resumeUrl", resume_link_problems, edited(hand_built_link)),
    ("a resume link built by hand, with another read of $execution.resumeUrl that keeps the count", resume_link_problems, edited(own_link_with_count_kept)),
    # PR 319 M1: a body that builds its own link, with a read elsewhere that a count of nodes takes for the call's own
    ("the body and the size check of a call build their own link, and Run clock reads the link", resume_link_problems,
     edited(own_link_in("approvals", "approvals, body fits?", read_in="Run clock"))),
    ("the body of a call alone builds its own link", resume_link_problems, edited(own_link_in("approvals"))),
    ("both calls build their own link whole, and Run clock reads the link", resume_link_problems,
     edited(own_link_in("approvals", "approvals, body fits?", "fixes", "fixes, body fits?", read_in="Run clock"))),
    ("a retry that was dropped", tries_problems, edited(lambda n, e: [n["write"].pop("retryOnFail"), n["write"].pop("maxTries")])),
    ("a tries of 6 written as it stands", tries_problems, edited(lambda n, e: n["write"].update(maxTries=6))),
    ("a tries of 1 written as a retry", tries_of_one_problems, edited(lambda n, e: n["write"].update(retryOnFail=True, maxTries=1, waitBetweenTries=2000)), ONE_EXPORT),
    # GW28 and GW29 (#243): the old reading back, and each half of the size refusal dropped or widened
    ("Decide input, no answer that reads the last run of Check resume, which the runner's 413 replaces (GW28)", size_refusal_problems,
     edited(lambda n, e: [row.update(value=n8n_rules.OLD_RESUME_CHECK) for row in n[NO_ANSWER]["parameters"]["assignments"]["assignments"] if row["name"] == "resume_check"]),
     SMALL_EXPORT),
    ("Check resume, checked? that is always true, so a size refusal counts as a check", size_refusal_problems, set_checked("={{ true }}"), SMALL_EXPORT),
    ("Check resume, checked? that reads the runner's marker alone, so the body too large Set counts as a check", size_refusal_problems,
     set_checked("={{ $json.refused !== \"body_too_large\" }}"), SMALL_EXPORT),
    ("Check resume, checked? that reads the body too large Set alone, so the runner's 413 counts as a check", size_refusal_problems,
     set_checked("={{ $json.output?.outcome !== \"body_too_large\" }}"), SMALL_EXPORT),
    ("Check resume, checked? that passes only an answer with an output, so a 429 or a 504 keeps the check before it (GW29)", size_refusal_problems,
     set_checked("={{ $json.output != null }}"), SMALL_EXPORT),
    ("Check resume that goes to Resume? past Check resume, checked?", approval_problems,
     edited(lambda n, e: e["connections"][CHECK]["main"].__setitem__(0, [{"node": RESUME, "type": "main", "index": 0}]))),
    ("Check resume, checked? with its two ways swapped", approval_problems, edited(lambda n, e: e["connections"][CHECKED_IF]["main"].reverse())),
]


CONFIG = json.loads((ROOT / "engines" / "morning-check" / "config.json").read_text(encoding="utf-8"))


def schedule_time_problems(export, config):
    """The Schedule node fires daily at schedule_at_utc of the morning check config, and the workflow runs in UTC."""
    problems = []
    minute, hour, *rest = nodes_of(export)["Schedule"]["parameters"]["rule"]["interval"][0]["expression"].split()
    if rest != ["*", "*", "*"]:
        problems.append(f"the schedule is not daily: {rest}")
    if not (minute.isdigit() and hour.isdigit()):
        # A step or a list such as `*/5 7 * * *` is not one time of day, and int() would raise on it in place of giving a problem (PR 288 review)
        problems.append("the schedule is not daily at one time")
    elif "%02d:%02d" % (int(hour), int(minute)) != config["schedule_at_utc"]:
        problems.append(f"the schedule fires at {hour}:{minute}, not at {config['schedule_at_utc']}")
    if export["settings"].get("timezone") != "UTC":
        problems.append("the workflow does not run in UTC")
    return problems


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

    def test_the_command_line_reads_a_file_with_a_bom_or_in_utf16_as_the_checker_does(self):
        # The checker accepts both (a PowerShell 5 redirect writes UTF-16), so the generator may not end in a traceback on them.
        here = Path(__file__).resolve().parent
        text = SOURCE.read_bytes().decode("utf-8")
        for name, data in (("bom", b"\xef\xbb\xbf" + text.encode("utf-8")), ("utf16", b"\xff\xfe" + text.encode("utf-16-le"))):
            source, out = here / f"{name}-source.tmp", here / f"{name}-generated.tmp"
            try:
                source.write_bytes(data)
                self.assertEqual(generate.main([str(source), "--out", str(out)]), 0, name)
                self.assertEqual(out.read_bytes(), COMMITTED.read_bytes(), name)
            finally:
                for each in (source, out):
                    if each.exists():
                        each.unlink()

    def test_the_command_line_names_a_file_it_cannot_read_in_one_line_and_exits_1(self):
        # A file that is not there and a folder in its place: one line that names the file and the reason, no traceback, no export.
        here = Path(__file__).resolve().parent
        out = here / "unread-generated.tmp"
        for name, source in (("missing", here / "no-such-source.tmp"), ("folder", here)):
            err = io.StringIO()
            try:
                with contextlib.redirect_stderr(err):
                    code = generate.main([str(source), "--out", str(out)])
                lines = err.getvalue().splitlines()
                self.assertEqual(code, 1, name)
                self.assertEqual(len(lines), 1, f"{name}: {lines}")
                self.assertTrue(lines[0].startswith(f"{source}: not read: ") and len(lines[0]) > len(f"{source}: not read: "), lines)
                self.assertNotIn("Traceback", err.getvalue(), name)
                self.assertFalse(out.exists(), name)
            finally:
                if out.exists():
                    out.unlink()

    MARKER = "MARKERTEXT"

    def run_main_on(self, data):
        """(exit code, the lines of stderr, whether an export was written, the source path) of main on a file with these bytes."""
        here = Path(__file__).resolve().parent
        source, out = here / "not-a-workflow-source.tmp", here / "not-a-workflow-generated.tmp"
        err = io.StringIO()
        try:
            source.write_bytes(data)
            with contextlib.redirect_stderr(err):
                code = generate.main([str(source), "--out", str(out)])
            return code, err.getvalue().splitlines(), out.exists(), source
        finally:
            for each in (source, out):
                if each.exists():
                    each.unlink()

    def refused_files(self, files):
        # The whole line of a failed read (the text is fixed here, unlike the strerror of an OSError): the reason and the place, no traceback,
        # no export, and none of the file's text in the message (a marker in the file must not come back). Each case gives the text after
        # "<file>: not read: " (#376 L1: a line that said "not JSON" for every file, or dropped the place, passed a check of the prefix).
        for name, data, expected in files:
            code, lines, written, source = self.run_main_on(data)
            self.assertEqual(code, 1, name)
            self.assertEqual(lines, [f"{source}: not read: {expected}"], name)
            self.assertNotIn(self.MARKER, "\n".join(lines), name)
            self.assertFalse(written, name)

    def test_the_command_line_names_a_file_that_does_not_decode_or_parse_in_one_line_and_exits_1(self):
        marker = self.MARKER
        text, json_at = "not UTF-8 or UTF-16 text", "not JSON (line {}, column {})"
        self.refused_files((("empty", b"", json_at.format(1, 1)), ("nul", b"\x00\x00", json_at.format(1, 1)),
                            ("invalid utf-8", b"\xfd\xfc" + marker.encode(), text), ("latin-1", b'{"a": "\xe9"}', text),
                            ("utf-16 with a bom and a lone surrogate", b"\xff\xfe" + "\ud800".encode("utf-16-le", "surrogatepass"), text),
                            ("utf-16 without a bom", f'{{"a": "{marker}"}}'.encode("utf-16-le"), json_at.format(1, 2)),
                            ("invalid json", f'{{"a": {marker}}}'.encode(), json_at.format(1, 7)),
                            ("invalid json on line 3", f'{{\n\n  {marker}}}'.encode(), json_at.format(3, 3))))

    def test_the_command_line_names_a_file_with_no_object_at_the_top_in_one_line_and_exits_1(self):
        marker = self.MARKER
        top = "the top level of a workflow file is a JSON object, and this one is not"
        self.refused_files((("array", f'["{marker}"]'.encode(), top), ("text", f'"{marker}"'.encode(), top), ("number", b"5", top), ("null", b"null", top)))

    def test_the_command_line_ends_a_file_the_checker_refuses_in_one_line_for_each_reason_and_exits_1(self):
        # #376 L2: an object that the checker refuses ended in a traceback, with the keys and some values of the file. Now each reason of the
        # checker is one line that names the file, with no traceback and no export.
        doc = copy.deepcopy(DOC)
        doc["parts"][1]["tool"] = "no_such_tool"
        doc["BADKEY"] = 1
        doc["a\nb\x1b[31m"] = 2
        doc["schema"] = "X" * 200
        reasons = generate.check_workflow.evaluate(doc, *generate.check_workflow.load_names())
        self.assertGreater(len(reasons), 3)
        code, lines, written, source = self.run_main_on(json.dumps(doc).encode("utf-8"))
        self.assertEqual(code, 1)
        self.assertFalse(written)
        self.assertEqual(len(lines), len(reasons), lines)
        self.assertTrue(all(line.startswith(f"{source}: refused: ") for line in lines), lines)
        self.assertEqual([line[len(f"{source}: refused: "):] for line in lines if "BADKEY" in line], ["file-shape: BADKEY: is not a key of schema 1"])
        # a line end and an escape in a key stay inside their own line, written as escapes
        self.assertEqual([line for line in lines if "a\\nb" in line], [f"{source}: refused: file-shape: a\\nb\\x1b[31m: is not a key of schema 1"])
        # a long value is shown 60 characters at most, as the checker shows it
        self.assertNotIn("X" * 100, "\n".join(lines))
        self.assertIn("must be 1, got " + generate.check_workflow.shown("X" * 200), "\n".join(lines))
        self.assertNotIn("Traceback", "\n".join(lines))

    def test_the_command_line_ends_a_file_the_generator_refuses_in_one_line_and_exits_1(self):
        # #376: the refusals of generate() itself (not the checker's) ended in a traceback too, one family at a time. Each is one line,
        # `<file>: refused: <reason>`, with a value of the file shown 60 characters at most (check_workflow.shown), a character that does
        # not print written as its escape, no traceback and no export. The marker sits past the 60th character, so a line that carried the whole value shows it.
        # The first three families are files the checker takes today. The last three are second guards behind a checker rule (engine-id,
        # path-effect, file-shape), so the case stands in a checker that lets the file through, as test_add_refuses_a_node_name... does.
        shown, marker, tries_limit = generate.check_workflow.shown, self.MARKER, generate.N8N_MAX_TRIES
        hostile = "\x1b\n" + "X" * 100 + marker

        def doc_of(change):
            doc = copy.deepcopy(DOC)
            change(doc)
            return doc

        def tries(doc):
            next(e for e in doc["report"] if e["id"] == "write")["tries"] = 10 ** 70

        def in_loop(doc):
            doc["parts"].append({"id": "each", "for_each": "w.output.items", "as": "i", "do": [
                {"id": "item_sub", "step": "oncall-submit"},
                {"id": "item_effect", "effect": {"key": "i.id", "around": ["item_sub"], "stale_after_seconds": 60,
                                                 "stops": {"already_done": "a", "in_progress": "b"}}}]})

        def new_key(doc):
            doc["parts"][1]["not_a_key_yet"] = hostile

        def named(**changes):
            def change(doc):
                doc.update(changes)
            return change

        def twice(doc):
            doc["parts"].insert(2, {"id": "Schedule", "tool": "list_servers"})

        def checker_lets_it_through(module):
            module.check_workflow.check_engine_ids = lambda doc: []

        def checker_lets_every_file_through(module):
            module.check_workflow.evaluate = lambda doc, steps, tools: []

        path_text = ("is not a plain webhook path: n8n needs words of letters, digits, '_' and '-' joined by single slashes, "
                     "the first starting with a letter or digit")
        # (family, the file, what it does to the checker, the reason)
        cases = (
            ("name starts with =", doc_of(named(workflow="=" + hostile)), None,
             f"the workflow name {shown('=' + hostile)} starts with '=', which n8n reads as an expression in the webhook path"),
            ("name is no plain webhook path", doc_of(named(workflow="morning check" + hostile)), None,
             f"the workflow name {shown('morning check' + hostile)} {path_text}"),
            ("tries above the limit", doc_of(tries), None,
             f"{shown('write')}: tries {shown(10 ** 70)} is more than n8n can make, which is {tries_limit} at most when a node retries on fail"),
            ("effect inside a loop", effect_doc(in_loop), checker_lets_every_file_through,
             f"{shown('item_effect')}: an effect inside a loop is not generated (a retried item would claim its key again)"),
            ("node name used twice", doc_of(twice), checker_lets_it_through,
             f"the node name {shown('Schedule')} is used twice: an id of the file is also the name of a node the generator makes"),
            ("entry key not generated yet", doc_of(new_key), checker_lets_every_file_through,
             f"{shown(DOC['parts'][1]['id'])}: {shown(['not_a_key_yet'])} is not generated yet"))
        for family, doc, patch, reason in cases:
            real = (generate.check_workflow.check_engine_ids, generate.check_workflow.evaluate)
            try:
                if patch:
                    patch(generate)
                code, lines, written, source = self.run_main_on(json.dumps(doc).encode("utf-8"))
            finally:
                generate.check_workflow.check_engine_ids, generate.check_workflow.evaluate = real
            with self.subTest(family=family):
                self.assertEqual(code, 1)
                self.assertEqual(lines, [f"{source}: refused: {reason}"])
                self.assertFalse(written)
                text = "\n".join(lines)
                self.assertNotIn("Traceback", text)
                self.assertNotIn(marker, text)
                self.assertNotIn("X" * 100, text)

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

    def test_ledger_report_before_start_false_is_the_default_and_makes_the_same_export(self):
        # GW37: the key false or left out builds no copy of report (the morning check and on-call exports are the same bytes as before)
        doc = copy.deepcopy(DOC)
        doc["ledger"]["report_before_start"] = False
        self.assertEqual(generate.render(generate.generate(doc)), generate.render(EXPORT))
        off = copy.deepcopy(FIRST_DOC)
        off["ledger"]["report_before_start"] = False
        self.assertNotIn("rep_at_w", {n["name"] for n in generate.generate(off)["nodes"]})
        self.assertEqual(generate.render(generate.generate(off)), generate.render(generate.generate({**off, "ledger": {
            k: v for k, v in off["ledger"].items() if k != "report_before_start"}})))

    def test_a_clean_stop_before_start_run_sends_the_copy_of_report_and_ends_with_no_ledger_call(self):
        # GW37 (#147 part 9c): a stop of w (ok) runs rep with the entry after the stop read as null, and no start_run or finish_run
        calls, offline = run_first({"oncall-window": stop_answer("ok")})
        self.assertEqual([(name, body) for name, body in calls],
                         [("oncall-window", {}), ("investigation-report", {"w": stop_answer("ok"), "later": None})])
        self.assertTrue(offline.seen["Run at w, ended"]["executed"])
        self.assertFalse(offline.seen["Run at w, failed"]["executed"])
        self.assertEqual(offline.seen["Run at w, stop"]["items"][0]["stop"], {"step": "w", "status": "ok", "outcome": "ok outcome"})

    def test_a_failure_stop_before_start_run_sends_no_copy_and_fails_the_run(self):
        for status in ("error", "unavailable", "precondition", "not_collected"):
            with self.subTest(status=status):
                calls, offline = run_first({"oncall-window": stop_answer(status)})
                self.assertEqual([name for name, _ in calls], ["oncall-window"])
                self.assertTrue(offline.seen["w, failed"]["executed"])
                self.assertFalse(offline.seen["rep_at_w"]["executed"])

    def test_a_failure_in_the_copy_of_report_fails_the_run_and_a_clean_stop_there_keeps_the_stop_before_start_run(self):
        calls, offline = run_first({"oncall-window": stop_answer("empty"), "investigation-report": stop_answer("error")})
        self.assertEqual([name for name, _ in calls], ["oncall-window", "investigation-report"])
        self.assertEqual(offline.seen["Run at w, stop"]["items"][0]["stop"]["status"], "error")
        self.assertTrue(offline.seen["Run at w, failed"]["executed"])
        calls, offline = run_first({"oncall-window": stop_answer("empty"), "investigation-report": stop_answer("ok")})
        self.assertEqual(offline.seen["Run at w, stop"]["items"][0]["stop"]["status"], "empty")
        self.assertTrue(offline.seen["Run at w, ended"]["executed"])

    def test_an_end_stop_before_start_run_and_a_file_with_no_report_make_no_copy(self):
        end = copy.deepcopy(FIRST_DOC)
        end["parts"][0]["on_false"] = "end"
        end["ledger"]["start_after"] = "later"  # the checker refuses a start_after step that ends the run, so the end is before it
        bare = copy.deepcopy(FIRST_DOC)
        bare["report"] = []
        for what, doc in (("on_false end", end), ("no report", bare)):
            with self.subTest(what):
                # the end stop of w has no copy of report (the start_after step `later` has its own copy, which the checker needs)
                self.assertFalse([n for n in generate.generate(doc)["nodes"] if (what == "no report" and ("_at_" in n["name"] or n["name"].startswith("Run at "))) or n["name"].startswith(("rep_at_w", "Run at w"))])
        calls, _ = run_first({"oncall-window": stop_answer("ok")}, end)
        self.assertEqual([name for name, _ in calls], ["oncall-window"])

    def test_every_node_of_a_copy_of_report_ends_in_the_suffix_of_its_stop_and_no_two_copies_share_a_name(self):
        doc = copy.deepcopy(FIRST_DOC)
        doc["ledger"]["start_after"] = "w2"
        doc["parts"].insert(1, {"id": "w2", "step": "oncall-window"})
        names = [n["name"] for n in generate.generate(doc)["nodes"]]
        self.assertEqual(len(names), len(set(names)))
        for stop in ("w", "w2"):
            copy_names = [n for n in names if re.match(r"rep_at_" + stop + r"\b", n)]
            self.assertTrue(copy_names)
            self.assertIn(f"Run at {stop}, stop", names)

    def test_a_workflow_name_that_starts_with_an_equals_sign_is_refused(self):
        doc = copy.deepcopy(DOC)
        doc["workflow"] = "=" + doc["workflow"]
        with self.assertRaisesRegex(ValueError, "starts with '='"):
            generate.generate(doc)

    def test_a_workflow_name_that_is_not_a_plain_webhook_path_is_refused(self):
        # the checker takes any name with text in it, so the generator refuses the shapes webhook_path_problems refuses (#123 C37.2). The
        # trailing slash is the one it refuses that the path rule accepts: that rule sees the name plus "-generated" (PR 329 L2)
        # "-a" and "_a" (the first word starts with a letter or digit), and a first or later letter outside ASCII (\w would let one in) (PR 329 L3)
        for name in ("morning check", "morning//check", "morning/check/", "/morning-check", "-a", "_a", chr(0xe9) + "a", "a" + chr(0xe9),
                     "a/" + chr(0xe9)):
            with self.subTest(name=name):
                doc = copy.deepcopy(DOC)
                doc["workflow"] = name
                self.assertEqual(generate.check_workflow.evaluate(doc, *generate.check_workflow.load_names()), [])
                with self.assertRaisesRegex(ValueError, "not a plain webhook path"):
                    generate.generate(doc)

    def test_a_workflow_name_of_words_joined_by_single_slashes_is_accepted(self):
        doc = copy.deepcopy(DOC)
        for name in ("morning/check_2-a", "a_b", "A1/b2", "a/-b"):
            with self.subTest(name=name):
                doc["workflow"] = name
                self.assertEqual(webhook_path_problems(generate.generate(doc)), [])

    def test_a_file_id_that_is_the_name_of_a_generated_node_is_refused(self):
        # `Schedule` is made with the triggers, and `Stopped` when a stop of parts after start_run is wired. GW38: the checker
        # refuses both ids (rule engine-id), so generate() stops there, before the node name of add() is used twice.
        for name, base in (("Schedule", DOC), ("Stopped", STOP_DOC)):
            doc = copy.deepcopy(base)
            doc["parts"].insert(2, {"id": name, "tool": "list_servers"})
            with self.subTest(name=name), self.assertRaisesRegex(ValueError, f"the workflow file is refused: .*id {name}: the n8n engine keeps"):
                generate.generate(doc)

    def test_add_refuses_a_node_name_used_twice_when_the_checker_lets_the_id_through(self):
        # The second guard: with a checker that refuses no engine id (a stand-in, patched by hand and restored), the file reaches
        # add(), and add() refuses the node name by itself.
        real = generate.check_workflow.check_engine_ids
        generate.check_workflow.check_engine_ids = lambda doc: []
        try:
            for name, base in (("Schedule", DOC), ("Stopped", STOP_DOC)):
                doc = copy.deepcopy(base)
                doc["parts"].insert(2, {"id": name, "tool": "list_servers"})
                with self.subTest(name=name), self.assertRaisesRegex(ValueError, f"the node name '{name}' is used twice"):
                    generate.generate(doc)
        finally:
            generate.check_workflow.check_engine_ids = real

    def test_the_schedule_fires_at_the_time_the_ledger_is_told_the_run_was_scheduled_for_and_in_utc(self):
        # The alarm reads scheduled_for against its own daily_at, so a trigger at another time, or in another zone, is a run that the
        # alarm calls unmatched on a morning that nothing is wrong. The committed file is read, not generate()'s own output.
        committed = json.loads(COMMITTED.read_bytes().decode("utf-8"))
        self.assertEqual(schedule_time_problems(committed, CONFIG), [])
        for what, change in (("another hour", lambda e: nodes_of(e)["Schedule"]["parameters"]["rule"]["interval"][0].update(expression="0 8 * * *")),
                             ("another minute", lambda e: nodes_of(e)["Schedule"]["parameters"]["rule"]["interval"][0].update(expression="5 7 * * *")),
                             ("a minute that is a step, not one time of day", lambda e: nodes_of(e)["Schedule"]["parameters"]["rule"]["interval"][0].update(expression="*/5 7 * * *")),
                             ("another zone", lambda e: e["settings"].update(timezone="Europe/Berlin")),
                             ("no zone", lambda e: e["settings"].pop("timezone"))):
            planted = copy.deepcopy(committed)
            change(planted)
            with self.subTest(plant=what):
                self.assertNotEqual(schedule_time_problems(planted, CONFIG), [], what)

    def test_a_schedule_that_is_not_daily_is_caught_even_at_the_right_time_of_day(self):
        # #123 polish (PR 288): the "not daily" branch of schedule_time_problems had no plant. The hour and minute are the config's.
        committed = json.loads(COMMITTED.read_bytes().decode("utf-8"))
        hour, minute = (int(part) for part in CONFIG["schedule_at_utc"].split(":"))
        for what, tail in (("Mondays only", "* * 1"), ("the first of the month", "1 * *"), ("one month", "* 6 *"), ("a sixth field", "* * * 2026")):
            planted = copy.deepcopy(committed)
            nodes_of(planted)["Schedule"]["parameters"]["rule"]["interval"][0]["expression"] = f"{minute} {hour} {tail}"
            with self.subTest(plant=what):
                self.assertTrue([p for p in schedule_time_problems(planted, CONFIG) if p.startswith("the schedule is not daily")])

    def test_each_trigger_and_the_saved_state_are_as_the_file_says(self):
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

    def test_the_approval_gate_reads_the_resume_condition_and_a_refusal_loops_back_to_the_wait(self):
        self.assertEqual(gate_problems(EXPORT), [])
        self.assertEqual(refused_loop_problems(EXPORT), [])
        self.assertEqual(RESUME_CONDITION["leftValue"], "={{ $json.output?.continue === true }}")
        self.assertEqual(RESUME_CONDITION["operator"], {"type": "boolean", "operation": "true", "singleValue": True})

    def test_no_header_is_a_literal_and_every_webhook_path_is_plain(self):
        self.assertEqual(header_problems(EXPORT), [])
        self.assertEqual(webhook_path_problems(EXPORT), [])
        self.assertEqual(sum(n["type"] == "n8n-nodes-base.webhook" for n in EXPORT["nodes"]), 1)

    def test_a_header_that_reads_a_credential_or_the_run_passes_the_literal_rule(self):
        """PR 319 L1: the rule that refuses a call over a quoted key must not refuse a header that reads something, with a quoted text in it
        or a backtick text with a `${ }` part."""
        for text in ("={{ $credentials.key }}", "={{ 'Bearer ' + $json.token }}", "={{ `Bearer ${$json.token}` }}", "={{ $('Run input').first().json.k }}"):
            with self.subTest(text=text):
                self.assertEqual(literal_header_problems({"headerParameters": {"parameters": [{"name": "Authorization", "value": text}]}}, "n"), [])

    def test_a_boolean_option_flag_passes_the_literal_rule_and_a_number_does_not(self):
        """PR 326 L1: `lowercaseHeaders` holds "header", so the rule reads it as a header value, but a boolean is a flag and no key."""
        for flag in (True, False):
            with self.subTest(flag=flag):
                self.assertEqual(literal_header_problems({"options": {"lowercaseHeaders": flag}}, "n"), [])
        self.assertEqual(len(literal_header_problems({"options": {"lowercaseHeaders": 123456789012}}, "n")), 1)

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

    def test_a_failed_report_write_ends_the_run_after_finish_run_and_no_node_of_the_approval_runs(self):
        # the ledger answers continue true for a finish_run that records failed, so only Run stopped? ends the run there (the
        # parity row stop-write has no check, decide or fix after finish_run)
        self.assertEqual(report_stop_problems(EXPORT), [])
        reached = walk(EXPORT, "write, stop", choosing({"Finish run, continued?": 0, "Run stopped?": 0}))
        self.assertIn("Finish run", reached)
        self.assertIn("Run, failed", reached)
        self.assertEqual(reached & APPROVAL_NODES, set())

    def test_a_stop_of_parts_after_start_run_ends_the_run_after_finish_run_too(self):
        self.assertEqual(parts_stop_problems(STOP_EXPORT), [])
        self.assertEqual(walk(STOP_EXPORT, "build, stop", choosing({"Finish run, continued?": 0, "Run stopped?": 0})) & APPROVAL_NODES, set())

    def test_a_run_with_no_stop_still_goes_on_to_the_approval(self):
        self.assertIn("Approval wanted?", walk(EXPORT, "Finish run", choosing({"Finish run, continued?": 0, "Run stopped?": 1})))
        self.assertEqual(happy_problems(EXPORT), [])

    def test_a_file_with_no_stop_after_start_run_has_no_run_stopped_check(self):
        doc = copy.deepcopy(DOC)
        doc["report"][-1]["on_false"] = "go_on"
        names = nodes_of(generate.generate(doc))
        self.assertNotIn("Run stopped?", names)
        self.assertNotIn("Report stopped", names)

    def test_each_step_continues_on_true_and_stops_on_false_and_each_for_each_is_wired_whole(self):
        self.assertEqual(continued_problems(EXPORT), [])
        self.assertEqual(for_each_problems(EXPORT), [])
        self.assertEqual(item_read_problems(EXPORT), [])
        self.assertGreaterEqual(sum(1 for e, _, _ in entries_of(DOC) if "for_each" in e), 5)

    def test_the_check_of_an_answer_and_the_two_inputs_of_decide_are_wired_and_filled_by_the_generator(self):
        self.assertEqual(approval_problems(EXPORT), [])
        self.assertEqual(fed_by(EXPORT, "decide"), [NO_ANSWER, SIGNED])

    def test_an_answer_refused_for_its_size_never_replaces_the_check_before_it(self):
        # GW28 and GW29 (#243): the export with the small limit runs every round, and the export of the runner's limit has the same wait
        self.assertEqual(size_refusal_problems(SMALL_EXPORT), [])
        self.assertEqual(approval_problems(SMALL_EXPORT), [])
        self.assertEqual(size_refusal_problems(EXPORT), [f"the export does not refuse a check body over {SMALL_LIMIT} bytes, which the rounds need"])
        self.assertEqual(n8n_rules.size_refusal_problems(EXPORT, "approvals", n8n_rules.SIZE_ROUNDS), [])

    def test_a_tries_of_1_sets_no_retry_and_a_tries_of_2_to_5_is_kept(self):
        self.assertEqual(tries_problems(EXPORT), [])
        self.assertEqual(tries_of_one_problems(ONE_EXPORT), [])
        names = nodes_of(ONE_EXPORT)
        self.assertNotIn("retryOnFail", names["write"])
        self.assertNotIn("maxTries", names["write"])
        self.assertTrue(names["fixes"]["retryOnFail"])
        for tries in (2, 5):
            doc = copy.deepcopy(DOC)
            next(e for e in doc["report"] if e["id"] == "write")["tries"] = tries
            with self.subTest(tries=tries):
                self.assertEqual(nodes_of(generate.generate(doc))["write"]["maxTries"], tries)

    def test_a_tries_above_5_is_refused_with_the_step_and_the_limit(self):
        doc = copy.deepcopy(DOC)
        next(e for e in doc["report"] if e["id"] == "write")["tries"] = 6
        with self.assertRaisesRegex(ValueError, r"'write': tries 6 .*5 at most"):
            generate.generate(doc)

    def test_a_skipped_step_leaves_its_node_unrun_and_a_path_to_it_reads_null(self):
        text = nodes_of(EXPORT)["variants_checks, list"]["parameters"]["assignments"]["assignments"][0]["value"]
        self.assertIn("catch (e) { return null; }", text)


def step_of(doc, entry_id):
    return next(e for e, _, _ in entries_of(doc) if e["id"] == entry_id)["step"]


def run_offline(doc, answers=None):
    """The export of doc, run offline with the runner answering `answers` (step name -> its whole answer, default: continue true).
    Returns the body of each run-ledger call by call name."""
    # the approval step builds no request, so the run ends at "No approval to wait for" (the offline run has no Wait node)
    answers = {step_of(doc, "approvals"): {"output": {"continue": False}, "continue": False}, **(answers or {})}
    bodies = {}

    def step(name, body):
        if name == "run-ledger":
            bodies[body["call"]] = copy.deepcopy(body)
            if body["call"] == "finish_run":
                # the ledger step reads the body first and refuses one that leaves stop or report out (it answers precondition and
                # the run never ends): a body it refuses fails the case, as it ends the run in n8n
                ledger_step.pick_run_status(body, doc["workflow"])
            return {"output": {"continue": True}, "continue": True}
        return copy.deepcopy(answers.get(name, {"output": {"continue": True}, "continue": True}))

    n8n_offline.Run(generate.generate(doc), step, lambda tool, arguments: "{}", "42").run(start="Schedule")
    return bodies


def stop_answer(status):
    # the runner's answer carries the status at the top level and in the output of the step
    return {"status": status, "output": {"continue": False, "status": status, "outcome": status + " outcome"}, "continue": False}


# GW37 (#147 part 9c): a file with report_before_start true, a stop of `w` before start_run, and an entry after it that the report reads
FIRST_DOC = {"schema": 1, "workflow": "report-first", "trigger": {"poll_minutes": 5, "manual": True}, "input": [],
             "ledger": {"step": "run-ledger", "start_after": "w", "run_key": "$run_key", "report_before_start": True},
             "parts": [{"id": "w", "step": "oncall-window"}, {"id": "later", "step": "oncall-submit"}],
             "report": [{"id": "rep", "step": "investigation-report", "in": {"w": "w", "later": "later"}}]}


def run_first(answers, doc=FIRST_DOC):
    """The export of doc run offline with the runner answering `answers` (step name -> whole answer, default continue true). Returns the
    steps called, in order, with their bodies, and the run."""
    calls = []

    def step(name, body):
        calls.append((name, copy.deepcopy(body)))
        return copy.deepcopy(answers.get(name, {"output": {"continue": True}, "continue": True}))

    offline = n8n_offline.Run(generate.generate(doc), step, lambda tool, arguments: "{}", "42")
    offline.run(start="Schedule")
    return calls, offline


class LedgerKeys(unittest.TestCase):
    """What start_run and finish_run receive from the keys of the ledger object (GW21, GW22a) and which stop finish_run gets (GW23)."""
    WINDOW = {"output": {"continue": True, "ledger_run_key": "key-1", "scheduled_for": "2026-01-01T07:00:00Z", "started_by": "schedule",
                         "window_end": "2026-01-01T07:00:00Z"}, "continue": True}

    def window_answers(self, doc):
        return {step_of(doc, "window"): self.WINDOW}

    def test_start_run_sends_scheduled_for_and_started_by_from_the_paths_of_the_file(self):
        body = run_offline(DOC, self.window_answers(DOC))["start_run"]
        self.assertEqual((body["run_key"], body["scheduled_for"], body["started_by"]), ("key-1", "2026-01-01T07:00:00Z", "schedule"))
        # each key is read by its own path: the values follow the file, not the names of the fields
        doc = copy.deepcopy(DOC)
        doc["ledger"].update(scheduled_for="window.output.started_by", started_by="window.output.window_end")
        body = run_offline(doc, self.window_answers(doc))["start_run"]
        self.assertEqual((body["scheduled_for"], body["started_by"]), ("schedule", "2026-01-01T07:00:00Z"))

    def test_start_run_sends_null_for_a_key_the_file_leaves_out(self):
        for left_out in (("scheduled_for",), ("started_by",), ("scheduled_for", "started_by")):
            doc = copy.deepcopy(DOC)
            for key in left_out:
                del doc["ledger"][key]
            body = run_offline(doc, self.window_answers(doc))["start_run"]
            with self.subTest(left_out=left_out):
                self.assertEqual(body["run_key"], "key-1")
                for key in ("scheduled_for", "started_by"):
                    self.assertIn(key, body)
                    self.assertEqual(body[key], None if key in left_out else self.WINDOW["output"][key])

    def test_finish_run_sends_the_whole_answer_of_the_step_that_ledger_report_names(self):
        answers = {step_of(DOC, "write"): {"output": {"continue": True, "status": "ok", "findings_complete": True}, "continue": True, "exit_code": 0},
                   step_of(DOC, "history"): {"output": {"continue": True, "status": "ok", "note": "history"}, "continue": True}}
        self.assertEqual(run_offline(DOC, answers)["finish_run"]["report"], answers[step_of(DOC, "write")])
        # a step of report that is not the last one: the key names the step, the last entry of report does not
        doc = copy.deepcopy(DOC)
        doc["ledger"]["report"] = "history"
        self.assertEqual(run_offline(doc, answers)["finish_run"]["report"], answers[step_of(DOC, "history")])

    def test_start_run_sends_null_for_a_path_that_gives_nothing(self):
        # the window answer holds no scheduled_for and no started_by: the interpreter sends null for each (at_start), not a missing key
        answer = copy.deepcopy(self.WINDOW)
        del answer["output"]["scheduled_for"], answer["output"]["started_by"]
        body = run_offline(DOC, {step_of(DOC, "window"): answer})["start_run"]
        self.assertEqual(body["run_key"], "key-1")
        for key in ("scheduled_for", "started_by"):
            self.assertIn(key, body)
            self.assertIsNone(body[key])

    def test_start_run_and_finish_run_send_null_for_a_run_key_path_that_gives_nothing(self):
        # #123 C63.2: the interpreter sends run_key null when the path of ledger.run_key gives nothing (MISSING), never a missing key. The
        # ledger step refuses both shapes, so this reads the bodies the flow sends and does not hand them to it.
        answer = copy.deepcopy(self.WINDOW)
        del answer["output"]["ledger_run_key"]
        sent = {}

        def step(name, body):
            if name == "run-ledger":
                sent[body["call"]] = copy.deepcopy(body)
                return {"output": {"continue": True}, "continue": True}
            if name == step_of(DOC, "approvals"):  # no Wait node offline: the approval step builds no request
                return {"output": {"continue": False}, "continue": False}
            return copy.deepcopy(answer if name == step_of(DOC, "window") else {"output": {"continue": True}, "continue": True})

        n8n_offline.Run(generate.generate(DOC), step, lambda tool, arguments: "{}", "42").run(start="Schedule")
        for call in ("start_run", "finish_run"):
            with self.subTest(call=call):
                self.assertIn("run_key", sent[call])
                self.assertIsNone(sent[call]["run_key"])

    def test_a_run_key_read_from_the_run_input_is_null_when_the_run_input_has_no_such_key(self):
        # #123 (PR 318 round 1): `$run.<key>` is the one `$` name that can give nothing. The interpreter sends run_key null for it, and an
        # export that read the path with no `?? null` would leave the key out of the body (JSON.stringify drops undefined). The checker
        # accepts ledger.run_key "$run.k"; the schedule start of the offline run carries no run input, so the path gives nothing.
        doc = copy.deepcopy(DOC)
        doc["input"] = [*doc["input"], "k"]  # the checker takes $run.<key> for a key of input only
        doc["ledger"]["run_key"] = "$run.k"
        bodies = run_offline(doc, self.window_answers(doc))
        for call in ("start_run", "finish_run"):
            with self.subTest(call=call):
                self.assertIn("run_key", bodies[call])
                self.assertIsNone(bodies[call]["run_key"])

    def test_finish_run_sends_report_null_when_the_file_has_no_ledger_report(self):
        doc = copy.deepcopy(DOC)
        del doc["ledger"]["report"]
        # a name outside REPORT_WORKFLOWS: the checker refuses a morning-check or oncall file with no ledger.report (GW25), and only
        # the node ids and the webhook path of the generated export read the name
        doc["workflow"] = "change-review"
        # run_offline gives each finish_run body to ledger_step.pick_run_status, which refuses a body with no report key
        body = run_offline(doc)["finish_run"]
        self.assertIn("report", body)
        self.assertIsNone(body["report"])
        self.assertIn("stop", body)

    def test_a_ledger_report_the_checker_refuses_is_refused_with_its_reason_before_anything_is_built(self):
        for name, reason in (("window", "path-report"), ("write.output", "path-report"), ("decide", "section-order"), ("nowhere", "path-report")):
            doc = copy.deepcopy(DOC)
            doc["ledger"]["report"] = name
            with self.subTest(report=name), self.assertRaisesRegex(ValueError, "the workflow file is refused.*" + reason + ".*ledger.report"):
                generate.generate(doc)

    def test_the_stop_that_finish_run_gets_is_the_first_failure_else_the_first_clean_stop(self):
        build, write = step_of(STOP_DOC, "build"), step_of(STOP_DOC, "write")
        go = {"output": {"continue": True}, "continue": True}
        rows = [
            # (what build answers, what write answers, the stop finish_run gets: the step and its status)
            ("empty", "error", ("write", "error")),  # a clean stop in parts, then a failed report write: the failure is the night's stop
            ("ok", "error", ("write", "error")),
            ("error", "error", ("build", "error")),  # nothing replaces a failure
            ("error", "empty", ("build", "error")),
            ("empty", "ok", ("build", "empty")),  # two clean stops: the first
            (None, "error", ("write", "error")),
            ("empty", None, ("build", "empty")),
            (None, None, None),
            ("empty", "unavailable", ("write", "unavailable")),  # unavailable and precondition are failures too, not clean stops
            ("empty", "precondition", ("write", "precondition")),
            ("unavailable", "ok", ("build", "unavailable")),
        ]
        for built, written, want in rows:
            answers = {build: stop_answer(built) if built else go, write: stop_answer(written) if written else go}
            got = run_offline(STOP_DOC, answers)["finish_run"]["stop"]
            with self.subTest(build=built, write=written):
                self.assertEqual(None if got is None else (got["step"], got["status"]), want)

    def test_each_status_word_but_ok_and_empty_is_a_failure_stop_in_either_place(self):
        # #123 polish (PR 224 L1): the table above names ok, empty, error, unavailable and precondition, so a generator that counted
        # not_collected (or any one word) as a clean stop stayed green. Every word of STATUS_WORDS is tried, as the earlier and as the later stop.
        build, write = step_of(STOP_DOC, "build"), step_of(STOP_DOC, "write")
        clean = ("ok", "empty")
        for status in generate.STATUS_WORDS:
            with self.subTest(status=status, place="first"):
                # the later stop is a failure that replaces a clean one only
                got = run_offline(STOP_DOC, {build: stop_answer(status), write: stop_answer("error")})["finish_run"]["stop"]
                self.assertEqual((got["step"], got["status"]), ("write", "error") if status in clean else ("build", status))
            with self.subTest(status=status, place="later"):
                got = run_offline(STOP_DOC, {build: stop_answer("empty"), write: stop_answer(status)})["finish_run"]["stop"]
                self.assertEqual((got["step"], got["status"]), ("build", "empty") if status in clean else ("write", status))

    def test_the_status_of_a_stop_is_the_top_level_status_of_the_runner_answer_as_the_interpreter_reads_it(self):
        build, write = step_of(STOP_DOC, "build"), step_of(STOP_DOC, "write")
        go = {"output": {"continue": True}, "continue": True}
        rows = [
            # (what build answers, the status the stop records)
            ({"status": "error", "output": {"status": "ok"}}, "error"),  # the output says ok, has no boolean continue: the runner's error stands
            ({"status": "empty", "output": {"status": "error", "continue": False}}, "empty"),  # the top level decides, as in stop_of
            ({"output": {"status": "ok"}}, "error"),  # no top-level status
            ({"status": "bogus", "output": {"status": "ok"}}, "error"),  # a word outside the six
            ({"error": "the runner gave no answer"}, "error"),  # what n8n holds for a call that got no answer
        ]
        for answer, want in rows:
            got = run_offline(STOP_DOC, {build: answer, write: go})["finish_run"]["stop"]
            with self.subTest(answer=answer):
                self.assertEqual((got["step"], got["status"]), ("build", want))

    def test_the_generated_export_has_no_index_then_optional_read(self):
        import n8n_cases  # the rule of the live run on n8n 2.50.7 (#133), kept in one place
        for export in (EXPORT, STOP_EXPORT):
            for node in export["nodes"]:
                self.assertIsNone(n8n_cases.INDEX_THEN_OPTIONAL.search(json.dumps(node["parameters"])), node["name"])


EFFECT_FILE = ROOT / "engines" / "n8n" / "tests" / "effect-flow.json"
EFFECT_DOC = json.loads(EFFECT_FILE.read_bytes().decode("utf-8"))


def answer(status="ok", go=True, **output):
    """What the runner answers: the status at the top level and in the output, and `continue` of the output."""
    return {"status": status, "output": {"status": status, "continue": go, **output}, "continue": go}


GO = answer()
BEGAN_OK = answer(decision="go", attempts=3)
WINDOW_OK = answer(request_id="r1")
BEGIN_BODY = {"call": "begin_step", "step_name": "oncall-submit", "effect_key": "submit:r1", "stale_after_seconds": 900,
              "take_over_stale": 1, "run_key": "n8n:42"}
FINISH_BODY = {"call": "finish_step", "effect_key": "submit:r1", "attempt": 3, "step_status": "finished", "run_key": "n8n:42"}
NOT_ANSWERED = object()


def run_flow(doc, answers=None, ledger=None):
    """The export of doc, run offline. `answers` is step name -> its answer, `ledger` is the call of run-ledger -> its answer (NOT_ANSWERED
    for a call the runner gave no answer to). Returns the calls in order, as (step, body) with the ledger call as `run-ledger:<call>`,
    and the run, whose `seen` holds each node that ran."""
    answers = {"oncall-window": WINDOW_OK, **(answers or {})}
    ledger = {"begin_step": BEGAN_OK, **(ledger or {})}
    calls = []

    def step(name, body):
        if name == "run-ledger":
            calls.append((f"run-ledger:{body['call']}", copy.deepcopy(body)))
            if body["call"] == "finish_run":
                ledger_step.pick_run_status(body, doc["workflow"])
            found = ledger.get(body["call"], GO)
            return None if found is NOT_ANSWERED else copy.deepcopy(found)
        calls.append((name, copy.deepcopy(body)))
        return copy.deepcopy(answers.get(name, GO))

    run = n8n_offline.Run(generate.generate(doc), step, lambda tool, arguments: "{}", "42")
    run.run(start="Schedule")
    return calls, run


def names_of(calls):
    return [name for name, _ in calls]


def body_of(calls, name):
    return next(body for step, body in calls if step == name)


def stop_of_run(calls):
    return body_of(calls, "run-ledger:finish_run")["stop"]


def refused(outcome=None, status="error"):
    return answer(status, False, **({} if outcome is None else {"outcome": outcome}))


def effect_doc(change=None):
    doc = copy.deepcopy(EFFECT_DOC)
    if change:
        change(doc)
    return doc


class EffectEntry(unittest.TestCase):
    """GW31: begin_step before the first around entry, finish_step after the last, with the bodies of interpreter.py (the bodies of the
    on-call driver), and the four points of PR 250 on what the ledger answers."""

    def test_a_run_that_goes_on_claims_before_the_around_entry_and_finishes_after_it(self):
        calls, _ = run_flow(EFFECT_DOC)
        self.assertEqual(names_of(calls), ["oncall-window", "run-ledger:start_run", "oncall-investigation-check", "investigation-request-pick",
                                           "run-ledger:begin_step", "oncall-submit", "run-ledger:finish_step", "oncall-write-report",
                                           "investigation-report", "run-ledger:finish_run"])
        self.assertEqual(body_of(calls, "run-ledger:begin_step"), BEGIN_BODY)
        self.assertEqual(body_of(calls, "run-ledger:finish_step"), FINISH_BODY)
        self.assertIsNone(stop_of_run(calls))

    def test_the_ledger_bodies_follow_the_file_and_send_null_for_a_value_that_has_none(self):
        def change(doc):
            effect = next(e for e in doc["parts"] if e["id"] == "sub_effect")["effect"]
            effect.update(stale_after_seconds=60, take_over_stale=0, step_name="submit-step", prefix="p:")
        calls, _ = run_flow(effect_doc(change))
        self.assertEqual(body_of(calls, "run-ledger:begin_step"), {**BEGIN_BODY, "effect_key": "p:r1", "stale_after_seconds": 60,
                                                                   "take_over_stale": 0, "step_name": "submit-step"})
        # a key that is no text and an attempt that begin_step did not give are JSON null, not a missing key and not an empty text
        calls, _ = run_flow(EFFECT_DOC, {"oncall-window": answer()}, {"begin_step": answer(decision="go")})
        self.assertIn("effect_key", body_of(calls, "run-ledger:begin_step"))
        self.assertIsNone(body_of(calls, "run-ledger:begin_step")["effect_key"])
        calls, _ = run_flow(EFFECT_DOC, ledger={"begin_step": answer(decision="go")})
        self.assertIn("attempt", body_of(calls, "run-ledger:finish_step"))
        self.assertIsNone(body_of(calls, "run-ledger:finish_step")["attempt"])

    def test_the_ledger_calls_of_an_effect_send_run_key_null_when_its_path_gives_nothing(self):
        # #123 C85.1: begin_step and finish_step read the run_key of the ledger like start_run does, and send JSON null (the interpreter's
        # None for a path that gives nothing), not a missing key
        def change(doc):
            doc["ledger"]["run_key"] = "w.output.ledger_run_key"
        calls, _ = run_flow(effect_doc(change))  # the window answer has no ledger_run_key
        for name in ("run-ledger:begin_step", "run-ledger:finish_step"):
            with self.subTest(call=name):
                self.assertIn("run_key", body_of(calls, name))
                self.assertIsNone(body_of(calls, name)["run_key"])

    def test_an_effect_with_no_step_name_claims_under_the_step_of_the_last_around_entry(self):
        """GW31: the default of step_name is the step of the last entry of `around`, not the first (the entries are two steps here)."""
        def change(doc):
            index = next(i for i, e in enumerate(doc["parts"]) if e["id"] == "sub")
            doc["parts"].insert(index + 1, {"id": "sub2", "step": "oncall-write-report"})
            next(e for e in doc["parts"] if e["id"] == "sub_effect")["effect"]["around"] = ["sub", "sub2"]
        calls, _ = run_flow(effect_doc(change))
        self.assertEqual(names_of(calls)[4:8], ["run-ledger:begin_step", "oncall-submit", "oncall-write-report", "run-ledger:finish_step"])
        self.assertEqual(body_of(calls, "run-ledger:begin_step")["step_name"], "oncall-write-report")
        self.assertEqual(body_of(calls, "run-ledger:begin_step"), {**BEGIN_BODY, "step_name": "oncall-write-report"})

    def test_already_done_and_in_progress_stop_with_status_ok_and_the_around_entry_does_not_run(self):
        for decision, outcome in (("already_done", "already_submitted"), ("in_progress", "submit_in_progress"),
                                  ("stale", "submit_in_progress")):
            calls, _ = run_flow(EFFECT_DOC, ledger={"begin_step": answer(go=False, decision=decision)})
            with self.subTest(decision=decision):
                self.assertNotIn("oncall-submit", names_of(calls))
                self.assertNotIn("run-ledger:finish_step", names_of(calls))
                self.assertEqual(stop_of_run(calls), {"step": "sub_effect", "status": "ok", "outcome": outcome})
                # a stop in parts goes on to the report part, as any stop does
                self.assertIn("investigation-report", names_of(calls))

    def test_a_refused_begin_step_and_an_unknown_decision_stop_with_ledger_failed(self):
        for what, given in (("refused", refused("precondition", "precondition")), ("no answer", NOT_ANSWERED), ("unknown decision", answer(go=False, decision="weird"))):
            calls, _ = run_flow(EFFECT_DOC, ledger={"begin_step": given})
            with self.subTest(what=what):
                self.assertNotIn("oncall-submit", names_of(calls))
                self.assertEqual(stop_of_run(calls), {"step": "sub_effect", "status": "error", "outcome": "ledger_failed"})

    def test_finish_step_is_failed_for_a_stop_in_release_on_and_is_not_sent_for_any_other_stop(self):
        for outcome, sent in (("submit_refused", "failed"), ("bad_input", "failed"), ("submit_unknown", None), (None, None)):
            calls, _ = run_flow(EFFECT_DOC, {"oncall-submit": refused(outcome)})
            with self.subTest(outcome=outcome):
                self.assertEqual(names_of(calls).count("run-ledger:finish_step"), 0 if sent is None else 1)
                if sent:
                    self.assertEqual(body_of(calls, "run-ledger:finish_step"), {**FINISH_BODY, "step_status": "failed"})
                self.assertEqual(stop_of_run(calls), {"step": "sub", "status": "error", "outcome": outcome})
                self.assertIn("investigation-report", names_of(calls))

    def test_a_refused_finish_step_ends_the_run_with_ledger_failed_after_a_finish_and_after_a_release(self):
        for answers in ({}, {"oncall-submit": refused("submit_refused")}):
            for given in (refused("precondition", "precondition"), NOT_ANSWERED):
                calls, _ = run_flow(EFFECT_DOC, answers, {"finish_step": given})
                with self.subTest(released=bool(answers), given=given is NOT_ANSWERED):
                    self.assertEqual(stop_of_run(calls), {"step": "sub_effect", "status": "error", "outcome": "ledger_failed"})
                    self.assertEqual(names_of(calls).count("run-ledger:finish_step"), 1)

    def test_when_on_an_effect_skips_the_whole_effect(self):
        def change(doc):
            next(e for e in doc["parts"] if e["id"] == "pick")["on_false"] = "go_on"
            next(e for e in doc["parts"] if e["id"] == "sub_effect")["when"] = "pick"
        doc = effect_doc(change)
        calls, run = run_flow(doc, {"investigation-request-pick": refused("no_request", "empty")})
        self.assertEqual(names_of(calls), ["oncall-window", "run-ledger:start_run", "oncall-investigation-check", "investigation-request-pick",
                                           "oncall-write-report", "investigation-report", "run-ledger:finish_run"])
        self.assertIsNone(stop_of_run(calls))
        calls, _ = run_flow(doc)  # the same file with the `when` true: the effect runs
        self.assertIn("run-ledger:begin_step", names_of(calls))

    def test_a_refused_finish_step_in_report_replaces_the_failure_that_parts_ended_with(self):
        """As interpreter.py does (step 2 of part 8c): in `report`, after a failed stop of parts, a refused finish_step (after a finish and
        after a release) is the run's stop, ledger_failed. Any other stop of report keeps the first failure (GW23)."""
        def change(doc):
            next(e for e in doc["parts"] if e["id"] == "gate").pop("on_false")  # a failed gate stops and goes on to the report part
            next(e for e in doc["parts"] if e["id"] == "sub")["in"] = "w.output"  # pick does not run after the failed gate, so it is not read
            moved = [e for e in doc["parts"] if e["id"] in ("sub", "sub_effect")]
            doc["parts"] = [e for e in doc["parts"] if e not in moved]
            doc["report"] += moved
        doc = effect_doc(change)
        earlier = {"step": "gate", "status": "error", "outcome": "investigation_failed"}
        failed_gate = {"oncall-investigation-check": refused("investigation_failed")}
        calls, _ = run_flow(doc, failed_gate)
        self.assertEqual(names_of(calls).count("run-ledger:finish_step"), 1)
        self.assertEqual(stop_of_run(calls), earlier)  # the finish went on: the stop of parts stays
        for answers in (failed_gate, {**failed_gate, "oncall-submit": refused("submit_refused")}):
            for given in (refused("precondition", "precondition"), NOT_ANSWERED):
                calls, _ = run_flow(doc, answers, {"finish_step": given})
                with self.subTest(released="oncall-submit" in answers, given=given is NOT_ANSWERED):
                    self.assertEqual(names_of(calls).count("run-ledger:finish_step"), 1)
                    self.assertEqual(stop_of_run(calls), {"step": "sub_effect", "status": "error", "outcome": "ledger_failed"})
        # another stop of report (a submit that stops outside release_on) is no refused finish_step: the first failure stays
        calls, _ = run_flow(doc, {**failed_gate, "oncall-submit": refused("submit_unknown")})
        self.assertEqual(stop_of_run(calls), earlier)

    def test_an_effect_inside_a_loop_is_refused(self):
        def change(doc):
            doc["parts"].append({"id": "each", "for_each": "w.output.items", "as": "i", "do": [
                {"id": "item_sub", "step": "oncall-submit"},
                {"id": "item_effect", "effect": {"key": "i.id", "around": ["item_sub"], "stale_after_seconds": 60,
                                                 "stops": {"already_done": "a", "in_progress": "b"}}}]})
        with self.assertRaisesRegex(ValueError, "effect"):
            generate.generate(effect_doc(change))


class EndStop(unittest.TestCase):
    """GW34: a stop of a step with on_false end goes straight to finish_run, with report null and no entry of report."""

    def test_an_end_stop_ends_at_finish_run_without_the_report_part(self):
        calls, run = run_flow(EFFECT_DOC, {"oncall-investigation-check": refused("investigation_failed")})
        self.assertEqual(names_of(calls), ["oncall-window", "run-ledger:start_run", "oncall-investigation-check", "run-ledger:finish_run"])
        finish = body_of(calls, "run-ledger:finish_run")
        self.assertEqual(finish["stop"], {"step": "gate", "status": "error", "outcome": "investigation_failed"})
        self.assertIn("report", finish)
        self.assertIsNone(finish["report"])
        self.assertFalse(run.seen["Report section"]["executed"])

    def test_a_clean_end_stop_also_ends_at_finish_run_and_the_run_ends(self):
        calls, run = run_flow(EFFECT_DOC, {"oncall-investigation-check": refused("no_request", "empty")})
        self.assertEqual(stop_of_run(calls), {"step": "gate", "status": "empty", "outcome": "no_request"})
        self.assertNotIn("investigation-report", names_of(calls))
        self.assertTrue(run.seen["Run, stop"]["executed"])

    def test_a_stop_without_end_still_goes_on_to_the_report_part(self):
        calls, _ = run_flow(effect_doc(lambda doc: next(e for e in doc["parts"] if e["id"] == "gate").pop("on_false")),
                            {"oncall-investigation-check": refused("investigation_failed")})
        self.assertIn("investigation-report", names_of(calls))
        self.assertEqual(stop_of_run(calls)["step"], "gate")

    def test_an_end_stop_in_an_around_entry_keeps_the_finish_step_rule_and_then_ends_at_finish_run(self):
        doc = effect_doc(lambda d: next(e for e in d["parts"] if e["id"] == "sub").update(on_false="end"))
        for outcome, sent in (("submit_refused", True), ("submit_unknown", False)):
            calls, _ = run_flow(doc, {"oncall-submit": refused(outcome)})
            with self.subTest(outcome=outcome):
                self.assertEqual(names_of(calls).count("run-ledger:finish_step"), 1 if sent else 0)
                if sent:
                    self.assertEqual(body_of(calls, "run-ledger:finish_step")["step_status"], "failed")
                self.assertEqual(names_of(calls)[-1], "run-ledger:finish_run")
                self.assertNotIn("investigation-report", names_of(calls))
                self.assertNotIn("oncall-write-report", names_of(calls))
                self.assertEqual(stop_of_run(calls), {"step": "sub", "status": "error", "outcome": outcome})
                self.assertIsNone(body_of(calls, "run-ledger:finish_run")["report"])


class StartRunDecision(unittest.TestCase):
    """GW35: start_run's decision already_succeeded ends the run there, for every file."""
    DONE = answer(go=False, decision="already_succeeded")

    def test_already_succeeded_ends_the_run_with_no_later_entry_and_no_finish_run(self):
        for doc, answers in ((EFFECT_DOC, {}), (DOC, {step_of(DOC, "window"): LedgerKeys.WINDOW})):
            calls, run = run_flow(doc, answers, {"start_run": self.DONE})
            with self.subTest(workflow=doc["workflow"]):
                self.assertEqual(len(calls), 2)
                self.assertEqual(names_of(calls)[1], "run-ledger:start_run")
                self.assertNotIn("run-ledger:finish_run", names_of(calls))
                stop = run.seen["Start run, ended"]["items"][0]["stop"]
                self.assertEqual(stop, {"step": "Start run", "status": "ok", "outcome": "already_succeeded"})
                self.assertFalse(run.seen["Start run, failed"]["executed"])

    def test_started_restarted_and_resumed_go_on(self):
        for decision in ("started", "restarted", "resumed"):
            calls, _ = run_flow(EFFECT_DOC, ledger={"start_run": answer(decision=decision)})
            with self.subTest(decision=decision):
                self.assertEqual(names_of(calls)[-1], "run-ledger:finish_run")
                self.assertIn("oncall-submit", names_of(calls))

    def test_a_start_run_that_failed_is_still_a_failed_stop(self):
        calls, run = run_flow(EFFECT_DOC, ledger={"start_run": refused("precondition", "precondition")})
        self.assertEqual(len(calls), 2)
        self.assertTrue(run.seen["Start run, failed"]["executed"])


LOOP_DOC = {"schema": 1, "workflow": "loop-items", "trigger": {"poll_minutes": 5, "manual": True}, "input": ["xs"],
            "ledger": {"step": "run-ledger", "start_after": "w", "run_key": "$run_key"},
            "parts": [{"id": "w", "step": "oncall-window"},
                      {"id": "each", "for_each": "$run.xs", "as": "x", "do": [
                          {"id": "a", "step": "oncall-submit", "in": "x"},
                          {"id": "b", "step": "oncall-write-report", "in": {"v": "x.items"}}]}],
            "report": [{"id": "rep", "step": "investigation-report"}]}


def loop_bodies(items, doc=LOOP_DOC):
    """The bodies that the two steps of the loop got, for a list `items` in the input of the run."""
    calls = []

    def step(name, body):
        calls.append((name, copy.deepcopy(body)))
        return copy.deepcopy(GO)

    n8n_offline.Run(generate.generate(doc), step, lambda tool, arguments: "{}", "42").run(start="Run by webhook", item={"body": {"xs": items}})
    return [body for name, body in calls if name == "oncall-submit"], [body for name, body in calls if name == "oncall-write-report"]


class LoopItems(unittest.TestCase):
    """An element of a loop's list reaches the steps as it is, whether the list holds texts or objects (the wrap of generate.ITEM_FIELD)."""

    def test_a_list_of_texts_gives_each_step_the_text(self):
        whole, field = loop_bodies(["blocking", "jobs"])
        self.assertEqual(whole, ["blocking", "jobs"])
        self.assertEqual(field, [{}, {}])  # a text has no `items`: the key is left out

    def test_a_list_of_objects_gives_each_step_the_object_even_when_its_only_key_is_items(self):
        whole, field = loop_bodies([{"items": "x"}, {"items": "y", "more": 1}, {"id": 3}])
        self.assertEqual(whole, [{"items": "x"}, {"items": "y", "more": 1}, {"id": 3}])
        self.assertEqual(field, [{"v": "x"}, {"v": "y"}, {}])

    def test_the_records_of_the_loop_hold_the_element_itself(self):
        for items in (["a", "b"], [{"items": "a"}, {"items": "b"}]):
            doc = copy.deepcopy(LOOP_DOC)
            doc["report"][0]["in"] = "each"
            calls = []

            def step(name, body):
                calls.append((name, copy.deepcopy(body)))
                return copy.deepcopy(GO)

            n8n_offline.Run(generate.generate(doc), step, lambda tool, arguments: "{}", "42").run(start="Run by webhook", item={"body": {"xs": items}})
            with self.subTest(items=items):
                self.assertEqual([r["x"] for r in body_of(calls, "investigation-report")], items)


class LoopThatDidNotRun(unittest.TestCase):
    """#123 C106.1: a bare read of a for_each that did not run is null, as the interpreter's state has it. The export read undefined, which
    JSON.stringify leaves out of a body, and which is no body at all for a whole body."""
    DOC = {"schema": 1, "workflow": "loop-not-run", "trigger": {"poll_minutes": 5, "manual": True}, "input": ["xs"],
           "ledger": {"step": "run-ledger", "start_after": "w", "run_key": "$run_key"},
           "parts": [{"id": "w", "step": "oncall-window"}, {"id": "gate", "step": "oncall-investigation-check"},
                     {"id": "each", "for_each": "$run.xs", "as": "x", "do": [{"id": "a", "step": "oncall-submit", "in": "x"}]}],
           "report": [{"id": "rep", "step": "investigation-report", "in": {"records": "each"}},
                      {"id": "rep2", "step": "oncall-write-report", "in": "each"}]}

    def test_a_clean_stop_before_the_loop_sends_null_for_the_loop_in_a_key_and_as_a_whole_body(self):
        calls = []

        def step(name, body):
            calls.append((name, copy.deepcopy(body)))
            return copy.deepcopy(stop_answer("empty") if name == "oncall-investigation-check" else GO)

        n8n_offline.Run(generate.generate(self.DOC), step, lambda tool, arguments: "{}", "42").run(start="Run by webhook", item={"body": {"xs": ["p"]}})
        names = [name for name, _ in calls]
        self.assertNotIn("oncall-submit", names)  # the loop did not run
        self.assertEqual(names.count("investigation-report"), 1)
        self.assertIn("oncall-write-report", names)
        body = body_of(calls, "investigation-report")
        self.assertIn("records", body)
        self.assertIsNone(body["records"])
        self.assertIsNone(body_of(calls, "oncall-write-report"))


def each_run(items, doc):
    """The loop file `doc` run with `items` in the input; each step answers with the body it got. Returns the answer of the report step's body."""
    calls = []

    def step(name, body):
        calls.append((name, copy.deepcopy(body)))
        return {"status": "ok", "output": {"continue": True, "echo": copy.deepcopy(body)}, "continue": True}

    n8n_offline.Run(generate.generate(doc), step, lambda tool, arguments: "{}", "42").run(start="Run by webhook", item={"body": {"xs": items}})
    return body_of(calls, "investigation-report")


def echo(body):
    return {"status": "ok", "output": {"continue": True, "echo": body}, "continue": True}


class LoopRecords(unittest.TestCase):
    """The record of a loop item holds {value: element}, an object for every element, which a Set field of type object takes (the on-call
    run died at its first family on n8n 2.50.7: 'fam' expects a object but we got 'blocking'), and collect and key read it through `.value`."""
    KEYED = {**LOOP_DOC, "parts": [LOOP_DOC["parts"][0], {"id": "each", "for_each": "$run.xs", "as": "x", "key": "x", "collect": "a", "do": [
        {"id": "a", "step": "oncall-submit", "in": "x"}]}], "report": [{"id": "rep", "step": "investigation-report", "in": "each"}]}
    WHOLE = {**LOOP_DOC, "report": [{"id": "rep", "step": "investigation-report", "in": "each"}]}

    def test_every_type_of_element_passes_the_set_types_of_the_record(self):
        for items in (["blocking", "deadlocks"], [1, 2.5], [True, False], [{"a": 1}, {"items": "x"}], [["a"], ["b"]], [None]):
            with self.subTest(items=items):
                loop_bodies(items)  # the offline run stops with SetTypeError when a Set row holds a value of another type than its field

    def test_a_text_element_in_a_record_row_of_type_object_is_what_n8n_refuses(self):
        # the record row of the loop is typed object: what it holds has to be an object for a text element too
        export = generate.generate(LOOP_DOC)
        record = next(n for n in export["nodes"] if n["name"] == "each, record")
        row = next(r for r in record["parameters"]["assignments"]["assignments"] if r["name"] == "x")
        self.assertEqual(row["type"], "object")
        with self.assertRaisesRegex(n8n_offline.SetTypeError, "'x' expects a object but we got 'blocking'"):
            n8n_offline.set_value("x", row["type"], "blocking", record["typeVersion"])

    def test_collect_gives_the_answer_of_the_step_for_each_element_of_any_type(self):
        doc = copy.deepcopy(self.KEYED)
        del doc["parts"][1]["key"]
        for items in (["p", "q"], [3, 4], [{"id": "p"}, {"id": "q"}]):
            with self.subTest(items=items):
                self.assertEqual(each_run(items, doc), [echo(item) for item in items])

    def test_key_names_each_record_by_the_element_or_a_field_of_it(self):
        self.assertEqual(each_run(["p", "q"], self.KEYED), {"p": echo("p"), "q": echo("q")})
        doc = copy.deepcopy(self.KEYED)
        doc["parts"][1]["key"] = "x.id"
        self.assertEqual(each_run([{"id": "p"}, {"id": "q"}], doc), {"p": echo({"id": "p"}), "q": echo({"id": "q"})})

    def test_a_keyed_loop_with_no_collect_keys_whole_records_with_the_element_unwrapped(self):
        # #257: with no collect the pairs are built from the whole record, which holds the element and not {value: element} under the as name
        doc = copy.deepcopy(self.KEYED)
        del doc["parts"][1]["collect"]
        self.assertEqual(each_run(["p", "q"], doc), {"p": {"x": "p", "a": echo("p")}, "q": {"x": "q", "a": echo("q")}})
        doc["parts"][1]["key"] = "x.id"
        self.assertEqual(each_run([{"id": "p"}, {"id": "q"}], doc),
                         {"p": {"x": {"id": "p"}, "a": echo({"id": "p"})}, "q": {"x": {"id": "q"}, "a": echo({"id": "q"})}})

    def test_a_key_that_starts_at_another_name_than_the_as_name_is_read_where_that_name_is(self):
        # #257: check_workflow.py accepts a key that starts at any name in scope (here an earlier step), and the interpreter reads it from
        # the state of the run, so every record gets the one key. The record holds no `w`, so a read of `r.w` would key it "undefined".
        doc = copy.deepcopy(self.KEYED)
        doc["parts"][1]["key"] = "w.status"
        self.assertEqual(each_run(["p", "q"], doc), {"ok": echo("q")})
        del doc["parts"][1]["collect"]
        self.assertEqual(each_run(["p"], doc), {"ok": {"x": "p", "a": echo("p")}})

    def test_a_loop_with_no_collect_gives_whole_records_with_the_element_under_the_as_name(self):
        for items in (["p", "q"], [{"items": "a"}]):
            with self.subTest(items=items):
                got = each_run(items, self.WHOLE)
                self.assertEqual([r["x"] for r in got], items)
                self.assertEqual([r["a"] for r in got], [echo(item) for item in items])


class TrimmedLoops(unittest.TestCase):
    """The trimmed form of a loop in `in` (#276): {"path": <loop id>, "keep": [...], "drop": [...]}. The expression that the generator writes for it
    runs in Node.js (n8n_offline.Evaluator) on records that cover each rule of components/workflow-spec/project_records.py, and what it gives,
    as json.dumps, is what project() gives on the same records (the key order and the record order too)."""
    DEEP = {"output": {"tool_data": {"rows": [1, 2]}, "keep_me": 3, "n": {"tool_data": "inner"}}, "status": "ok"}
    # (name, the records of the loop `each` as the node holds them, keep, drop)
    CASES = [
        ("nested drop keeps the other keys", [{"x": {"id": 1}, "a": DEEP}, {"x": {"id": 2}, "a": DEEP}], None, ["a.output.tool_data"]),
        ("a drop removes the last part only", [{"x": 1, "a": DEEP}], None, ["a.output", "a.status"]),
        ("a drop of a first name", [{"x": 1, "a": DEEP}, {"a": 2}], None, ["a"]),
        ("a part that is missing or is not an object changes nothing", [{"x": 1, "a": DEEP}, {"x": 2, "a": {"output": "text"}}, {"x": 3, "a": None},
                                                                          {"x": 4, "a": {"output": [1, 2]}}, {"x": 5}],
         None, ["a.output.tool_data.rows", "a.nothing.here", "b.r", "a.output.keep_me.deeper"]),
        ("a record that is not an object stays as it is", ["blocking", 5, True, None, [1, 2], {"x": 1, "a": DEEP}], ["x", "a"], ["a.output"]),
        ("a record that is not an object stays as it is without keep", ["blocking", None, [{"a": 1}], {"x": 1, "a": DEEP}], None, ["a.output.tool_data"]),
        ("records that are null", [None, None], ["x"], None),
        ("keep filters in the order of the record, not of keep", [{"b": 1, "x": 2, "a": 3}, {"a": 4, "x": 5}], ["x", "a"], None),
        ("keep adds no key that the record lacks", [{"x": 1}, {"a": 2}, {}], ["a", "x", "b"], None),
        ("keep then drop", [{"x": 1, "a": DEEP, "b": {"c": 1}}], ["a", "b"], ["a.output.tool_data", "b.c"]),
        ("the order of the records is kept", [{"x": 3}, {"x": 1}, {"x": 2}], ["x"], None),
        ("an empty list", [], ["x", "a"], ["a.output"]),
    ]
    # a loop that holds a value that is no list: the stored value as it is
    NOT_LISTS = [("null", None), ("an object", {"x": 1}), ("a text", "records"), ("a number", 7)]

    @staticmethod
    def doc(keep, drop, where=None):
        form = {"path": "each", **({} if keep is None else {"keep": keep}), **({} if drop is None else {"drop": drop}),
                **({} if where is None else {"where": {"field": where, "equals": "w.status"}})}
        doc = copy.deepcopy(LOOP_DOC)
        doc["report"][0]["in"] = {"records": form, "n": "w.status"}
        return doc

    @staticmethod
    def call_body(export):
        return next(n for n in export["nodes"] if n["name"] == "rep")["parameters"]["jsonBody"]

    @classmethod
    def give(cls, evaluator, expr, records):
        """The body that the report call sends (parsed) when the loop `each` holds `records`."""
        nodes = {"each": {"items": [{"each": copy.deepcopy(records)}], "executed": True}, "w": {"items": [{"status": "ok"}], "executed": True}}
        text = evaluator.value(expr, {}, nodes, "x", "42")
        return json.loads(text)

    def test_the_generated_expression_gives_what_project_gives(self):
        import project_records
        ev = n8n_offline.Evaluator()
        try:
            for name, records, keep, drop in self.CASES + [(f"not a list: {n}", r, ["x", "a"], ["a.output"]) for n, r in self.NOT_LISTS]:
                expr = self.call_body(generate.generate(self.doc(keep, drop)))
                got = self.give(ev, expr, records)
                with self.subTest(case=name):
                    self.assertEqual(json.dumps(got.get("records")), json.dumps(project_records.project(copy.deepcopy(records), keep, drop)))
                    self.assertEqual(got.get("n"), "ok")  # the other keys of the body are read as before
        finally:
            ev.close()

    # The `where` of the form (#276): (name, the records of the loop, keep, drop, the field, what `w.status` holds (MISSING for no key)).
    # Each is one rule of project_records.py, and the same case is pinned by the reference, the interpreter and the Windmill flow.
    MISSING = object()
    SERVERS = [{"x": {"server": "lab-a"}, "a": 1}, {"x": {"server": "lab-b"}, "a": 2}, {"x": {"server": "lab-a"}, "a": 3}]
    WHERE_CASES = [
        ("only the records of the server stay, in order", SERVERS, None, None, "x.server", "lab-a"),
        ("two records of one exact name are both kept", SERVERS, ["a"], None, "x.server", "lab-a"),
        ("a server with no record gives an empty list", SERVERS, None, None, "x.server", "lab-z"),
        ("names that differ only by case are not equal", [{"x": {"server": "LAB-A"}}, {"x": {"server": "lab-a"}}], None, None, "x.server", "lab-a"),
        ("no trimming", [{"x": {"server": "lab-a "}}, {"x": {"server": " lab-a"}}, {"x": {"server": "lab-a"}}], None, None, "x.server", "lab-a"),
        ("a record that is not an object is left out", ["lab-a", 5, None, [{"server": "lab-a"}], True, {"x": {"server": "lab-a"}}], None, None, "x.server", "lab-a"),
        ("a field that is missing, not a string or reached through a non-object is left out",
         [{"x": {}}, {"x": {"server": 5}}, {"x": {"server": None}}, {"x": "lab-a"}, {"x": ["lab-a"]}, {"x": {"server": ["lab-a"]}}, {"a": 1},
          {"x": {"server": "lab-a"}}], None, None, "x.server", "lab-a"),
        ("a number is not the text of the number", [{"x": {"server": 5}}, {"x": {"server": "5"}}], None, None, "x.server", "5"),
        ("equals that is a number gives an empty list", [{"x": {"server": 5}}, {"x": {"server": "5"}}], None, None, "x.server", 5),
        ("equals that is null gives an empty list", [{"x": {"server": None}}, {"x": {"server": "lab-a"}}], None, None, "x.server", None),
        ("equals that does not resolve gives an empty list", [{"x": {"server": "lab-a"}}, {"x": {"server": None}}], None, None, "x.server", MISSING),
        ("a field of three names", [{"x": {"a": {"b": "lab-a"}}}, {"x": {"a": {"b": "lab-b"}}}, {"x": {"a": "lab-a"}}], None, None, "x.a.b", "lab-a"),
        ("an inherited name is not a field", [{"x": {}}, {"x": "abc"}], None, None, "x.constructor.name", "Object"),
        ("where runs before keep, which may cut the field", [{"x": {"server": "lab-a"}, "a": 1}, {"x": {"server": "lab-b"}, "a": 2}], ["a"], None, "x.server", "lab-a"),
        ("where runs before drop, which may cut the field", [{"x": {"server": "lab-a"}, "a": 1}, {"x": {"server": "lab-b"}, "a": 2}], None, ["x.server"], "x.server", "lab-a"),
        ("a stopped read that kept its row stays", [{"x": {"server": "lab-a"}, "a": None}, {"x": {"server": "lab-b"}, "a": None}], ["x"], None, "x.server", "lab-a"),
        ("an empty list", [], None, None, "x.server", "lab-a"),
    ]
    WHERE_NOT_LISTS = [("null", None), ("an object", {"x": {"server": "lab-a"}}), ("a text", "lab-a"), ("a number", 7)]

    def give_where(self, evaluator, expr, records, status):
        """The `records` of the body that the report call sends, when the loop `each` holds `records` and `w.status` holds `status`."""
        item = {} if status is self.MISSING else {"status": status}
        nodes = {"each": {"items": [{"each": copy.deepcopy(records)}], "executed": True}, "w": {"items": [item], "executed": True}}
        return json.loads(evaluator.value(expr, {}, nodes, "x", "42")).get("records")

    def where_mismatches(self, evaluator, build=lambda text: text):
        """The cases (and not-list values) where the expression (changed by `build`) does not give what project() gives."""
        import project_records
        bad = []
        for name, records, keep, drop, case_field, status in self.WHERE_CASES + [(f"not a list: {n}", r, ["x"], ["x.a"], "x.server", "lab-a") for n, r in self.WHERE_NOT_LISTS]:
            expr = build(self.call_body(generate.generate(self.doc(keep, drop, case_field))))
            want = project_records.project(copy.deepcopy(records), keep, drop,
                                           (case_field.split("."), None if status is self.MISSING else status))
            try:
                got = json.dumps(self.give_where(evaluator, expr, records, status))
            except ValueError:  # the changed expression threw
                got = None
            if got != json.dumps(want):
                bad.append(name)
        return bad

    def test_where_gives_what_project_gives(self):
        ev = n8n_offline.Evaluator()
        try:
            self.assertEqual(self.where_mismatches(ev), [])
        finally:
            ev.close()

    # a rule broken in the text of the expression, and the case that must then differ from project()
    WHERE_PLANTS = [
        ("equals of any type", "typeof where[1] === 'string' && ", "", "equals that is a number gives an empty list"),
        ("case folded", "pick(r, where[0]) === where[1]", "String(pick(r, where[0])).toLowerCase() === where[1].toLowerCase()", "names that differ only by case are not equal"),
        ("trimmed", "pick(r, where[0]) === where[1]", "String(pick(r, where[0])).trim() === where[1].trim()", "no trimming"),
        ("the field read as text", "pick(r, where[0]) === where[1]", "String(pick(r, where[0])) === where[1]", "a number is not the text of the number"),
        ("an inherited name read", "plain(o) && Object.keys(o).includes(k) ? o[k]", "o != null && o[k] !== undefined ? o[k]", "an inherited name is not a field"),
        ("a non-object read through", "Object.keys(o).includes(k) ? o[k] : undefined", "Object.keys(o).includes(k) ? o[k] : o", "a field that is missing, not a string or reached through a non-object is left out"),
        ("keep before where", "records.filter((r) =>", "records.map((r) => keep === null ? r : Object.fromEntries(Object.entries(r).filter(([k]) => keep.includes(k)))).filter((r) =>",
         "where runs before keep, which may cut the field"),
        ("no filter", "where === null ? records : records.filter(", "records || records.filter(", "only the records of the server stay, in order"),
    ]

    def test_each_rule_of_where_broken_in_the_expression_changes_a_case(self):
        ev = n8n_offline.Evaluator()
        try:
            for what, old, new, case in self.WHERE_PLANTS:
                text = self.call_body(generate.generate(self.doc(None, None, "x.server")))
                self.assertIn(old, text, what)
                with self.subTest(plant=what):
                    self.assertIn(case, self.where_mismatches(ev, lambda t: t.replace(old, new)))
        finally:
            ev.close()

    def test_the_stored_records_are_never_changed(self):
        # the same expression reads the node twice in one evaluation, before and after: a record cut in place would show in the second read
        ev = n8n_offline.Evaluator()
        try:
            for name, records, keep, drop in self.CASES:
                body = self.call_body(generate.generate(self.doc(keep, drop)))[4:-3]
                expr = "={{ (() => { const before = JSON.stringify($('each').first().json.each); const out = " + body + "; return JSON.stringify($('each').first().json.each) === before; })() }}"
                with self.subTest(case=name):
                    nodes = {"each": {"items": [{"each": copy.deepcopy(records)}], "executed": True}, "w": {"items": [{"status": "ok"}], "executed": True}}
                    self.assertIs(ev.value(expr, {}, nodes, "x", "42"), True)
        finally:
            ev.close()

    def test_a_loop_that_did_not_run_gives_no_records_as_a_plain_path_does(self):
        # the node of the loop is unrun: the plain path reads null and the body sends null for the key (#123 C106.1), so the trimmed form does too
        doc_trim, doc_plain = self.doc(["x"], None), self.doc(["x"], None)
        doc_plain["report"][0]["in"]["records"] = "each"
        ev = n8n_offline.Evaluator()
        try:
            nodes = {"each": {"items": [], "executed": False}, "w": {"items": [{"status": "ok"}], "executed": True}}
            trimmed, plain = (ev.value(self.call_body(generate.generate(d)), {}, nodes, "x", "42") for d in (doc_trim, doc_plain))
            self.assertEqual(trimmed, plain)
            self.assertIn("records", json.loads(trimmed))
            self.assertIsNone(json.loads(trimmed)["records"])
        finally:
            ev.close()

    def test_a_whole_path_and_a_value_are_built_as_before(self):
        doc = self.doc(["x"], None)
        doc["report"][0]["in"] = {"records": "each", "n": {"value": 3}, "w": "w.status"}
        body = self.call_body(generate.generate(doc))
        self.assertIn('"n": 3', body)
        self.assertNotIn("Object.fromEntries", body)

    def test_the_trimmed_form_is_what_the_checker_accepts_and_the_export_runs(self):
        # a whole run, offline: the step that takes the loop trimmed gets the records cut in its body
        doc = self.doc(["x"], None)
        calls = []

        def step(name, body):
            calls.append((name, copy.deepcopy(body)))
            return copy.deepcopy(GO)

        n8n_offline.Run(generate.generate(doc), step, lambda tool, arguments: "{}", "42").run(start="Run by webhook", item={"body": {"xs": ["p", {"items": "q"}]}})
        got = body_of(calls, "investigation-report")
        self.assertEqual(got["records"], [{"x": "p"}, {"x": {"items": "q"}}])


TOOL_DOC = {"schema": 1, "workflow": "tool-read", "trigger": {"poll_minutes": 5, "manual": True}, "input": ["xs"],
            "ledger": {"step": "run-ledger", "start_after": "use", "run_key": "$run_key"},
            "parts": [{"id": "w", "step": "oncall-window", "on_false": "go_on"},
                      {"id": "t", "tool": "list_investigation_requests", "when": "w", "in": {"state": {"value": "open"}}},
                      {"id": "use", "step": "oncall-submit", "in": {"whole": "t", "one": "t.requests"}}],
            "report": [{"id": "rep", "step": "investigation-report"}]}
TOOL_NAME = "list_investigation_requests"


def tool_read(result, window_goes_on=True):
    """The body that the step after the tool got, when the MCP Client gave `result` (a text is content[0].text, a dict is the whole result)."""
    calls = []

    def step(name, body):
        calls.append((name, copy.deepcopy(body)))
        return copy.deepcopy(GO if window_goes_on or name != "oncall-window" else answer("empty", False))

    n8n_offline.Run(generate.generate(TOOL_DOC), step, lambda tool, arguments: n8n_offline.McpResult(result) if isinstance(result, dict) else result, "42").run(start="Run by webhook", item={"body": {}})
    return body_of(calls, "oncall-submit")


class ToolReads(unittest.TestCase):
    """GW36: a read of a tool's answer gives the parsed JSON of content[0].text, and the hook's refusals as {status: error, message}, and null
    for a tool that did not run (the cases that no on-call row or morning-check row runs)."""
    TEXT = '{"status": "ok", "requests": [{"id": "r1"}]}'

    def test_a_read_of_the_tool_gives_the_parsed_answer_and_not_the_result_of_the_mcp_client(self):
        self.assertEqual(tool_read(self.TEXT), {"whole": {"status": "ok", "requests": [{"id": "r1"}]}, "one": [{"id": "r1"}]})

    def test_an_error_result_is_a_refusal_with_its_text_even_when_the_text_is_json(self):
        got = tool_read({"isError": True, "content": [{"type": "text", "text": self.TEXT}]})
        self.assertEqual(got, {"whole": {"status": "error", "message": self.TEXT}})

    def test_content_that_is_no_list_is_a_refusal(self):
        got = tool_read({"content": "nothing"})
        self.assertEqual(got, {"whole": {"status": "error", "message": f"the content in the result of {TOOL_NAME} is not a list"}})

    def test_a_result_with_no_text_and_a_text_that_is_not_json_are_refusals(self):
        self.assertEqual(tool_read({"content": [{"type": "image"}]}), {"whole": {"status": "error", "message": f"{TOOL_NAME} gave no text"}})
        self.assertEqual(tool_read("not json"), {"whole": {"status": "error", "message": f"the text of {TOOL_NAME} is not JSON"}})

    def test_a_tool_that_did_not_run_reads_as_null_and_not_as_an_empty_object(self):
        got = tool_read(self.TEXT, window_goes_on=False)
        self.assertEqual(got, {"whole": None})

    def read_text(self, text, **flags):
        """What the read expression of the export gives for a node output with `text` as content[0].text (none when `text` is None)."""
        block = {"type": "text"} if text is None else {"type": "text", "text": text}
        parsed = generate.Builder.parsed(None, "$json", TOOL_NAME)
        evaluator = n8n_offline.Evaluator()
        try:
            return evaluator.value(generate.expression(parsed), {"content": [block], **flags}, {}, "x", "1")
        finally:
            evaluator.close()

    def test_the_read_takes_a_text_or_the_value_that_n8n_has_parsed_and_refuses_the_rest(self):
        value = {"status": "ok", "requests": [{"id": "r1"}]}
        self.assertEqual(self.read_text(self.TEXT), value)
        self.assertEqual(self.read_text(value), value)
        self.assertEqual(self.read_text([value]), [value])
        no_text = {"status": "error", "message": f"{TOOL_NAME} gave no text"}
        self.assertEqual(self.read_text(None), no_text)
        self.assertEqual(self.read_text(None, isError=True), no_text)
        self.assertEqual(self.read_text("it failed", isError=True), {"status": "error", "message": "it failed"})
        long = {"error": "x" * 400}
        self.assertEqual(self.read_text(long, isError=True), {"status": "error", "message": ('{"error":"' + "x" * 400)[:300]})


class OfflineSetTypes(unittest.TestCase):
    """The offline run checks the type of each Set field as n8n 2.50 does (n8n_offline.set_value), so a value of another type stops the run."""

    def test_a_value_that_is_not_of_the_type_is_refused_and_one_that_n8n_converts_is_converted(self):
        refused_rows = [("object", "blocking"), ("object", 5), ("object", [1]), ("object", True), ("array", {"a": 1}), ("array", "x"),
                        ("number", "x"), ("number", {"a": 1}), ("boolean", 2), ("boolean", ""), ("boolean", "yes")]
        for kind, value in refused_rows:
            with self.subTest(kind=kind, value=value):
                with self.assertRaisesRegex(n8n_offline.SetTypeError, f"'f' expects a {kind} but we got"):
                    n8n_offline.set_value("f", kind, value, 3.4)
        kept_rows = [("object", {"a": 1}, {"a": 1}), ("object", '{"a": 1}', {"a": 1}), ("array", [1], [1]), ("array", "[1, 2]", [1, 2]),
                     ("number", 3, 3), ("number", "12", 12), ("number", True, 1), ("boolean", "TRUE", True), ("boolean", 0, False),
                     ("string", "t", "t"), ("string", 5, "5"), ("string", {"a": 1}, '{"a":1}'), ("string", [1, 2], "[1,2]")]
        for kind, value, want in kept_rows:
            with self.subTest(kind=kind, value=value):
                self.assertEqual(n8n_offline.set_value("f", kind, value, 3.4), want)
        for kind in ("string", "number", "boolean", "array", "object"):
            self.assertIsNone(n8n_offline.set_value("f", kind, None, 3.4), kind)

    def test_a_set_node_that_holds_a_text_in_a_field_of_type_object_stops_the_run_unless_conversion_errors_are_ignored(self):
        def workflow(options):
            row = {"id": "1", "name": "fam", "value": "={{ 'blocking' }}", "type": "object"}
            return {"nodes": [{"name": "S", "type": "n8n-nodes-base.set", "typeVersion": 3.4,
                               "parameters": {"assignments": {"assignments": [row]}, "includeOtherFields": False, "options": options}}],
                    "connections": {}}
        with self.assertRaisesRegex(n8n_offline.SetTypeError, "'fam' expects a object but we got 'blocking'"):
            n8n_offline.Run(workflow({}), None, None, "1").run(start="S")
        run = n8n_offline.Run(workflow({"ignoreConversionErrors": True}), None, None, "1")
        run.run(start="S")
        self.assertEqual(run.seen["S"]["items"], [{"fam": "blocking"}])


class ScheduleInputs(unittest.TestCase):
    """GW39 (#148): the schedule node holds, as the body of the run, the values of config.json for the declared inputs."""

    @staticmethod
    def trigger_rows(export, name="Trigger, schedule"):
        return {r["name"]: r["value"] for r in nodes_of(export)[name]["parameters"]["assignments"]["assignments"]}

    def test_the_body_holds_the_declared_inputs_that_config_json_has_and_not_trigger_window_end_or_a_key_that_is_not_an_input(self):
        config = {"window_hours": 6, "window_end": "2026-03-10T06:00:00Z", "trigger": "manual", "max_findings": 5}
        rows = self.trigger_rows(generate.generate(DOC, config=config))
        self.assertEqual(rows, {"trigger": "schedule", "body": '={{ {"window_hours": 6} }}'})  # `rerun` is an input that config lacks: absent

    def test_a_workflow_with_no_config_json_generates_as_it_did(self):
        export = generate.generate(DOC, config={})
        self.assertEqual(self.trigger_rows(export), {"trigger": "schedule"})

    def test_the_webhook_body_is_the_request_body_whatever_config_json_holds(self):
        rows = self.trigger_rows(generate.generate(DOC, config={"window_hours": 6}), "Trigger, webhook")
        self.assertEqual(rows, {"trigger": "webhook", "body": "={{ $json.body ?? {} }}"})

    def test_the_committed_export_holds_the_values_of_the_config_json_of_its_workflow(self):
        config = json.loads((ROOT / "engines" / DOC["workflow"] / "config.json").read_text(encoding="utf-8"))
        self.assertEqual(self.trigger_rows(EXPORT)["body"], "={{ " + json.dumps({"window_hours": config["window_hours"]}) + " }}")


TWO_READS_DOC = {"schema": 1, "workflow": "two-reads", "trigger": {"poll_minutes": 5, "manual": True}, "input": [],
                 "ledger": {"step": "run-ledger", "start_after": "w", "run_key": "$run_key"},
                 "parts": [{"id": "w", "step": "oncall-window"},
                           {"id": "first", "tool": "list_servers"},
                           {"id": "second", "tool": "get_deadlocks"},
                           {"id": "use", "step": "oncall-submit", "in": {"first": "first", "second": "second"}}],
                 "report": [{"id": "rep", "step": "investigation-report"}]}


def two_reads(second, passes_input):
    """The body that the step after two reads got, when the first read answered `empty` and the second gave `second` (a text, or the
    McpFailed class for a read that failed to connect). `passes_input` is what a failed read hands on: its input item, or only its error."""
    calls = []

    def step(name, body):
        calls.append((name, copy.deepcopy(body)))
        return copy.deepcopy(GO)

    def lite(tool, arguments):
        if tool == "list_servers":
            return '{"status": "empty"}'
        if second is n8n_offline.McpFailed:
            raise n8n_offline.McpFailed()
        return second

    run = n8n_offline.Run(generate.generate(TWO_READS_DOC), step, lite, "42")
    run.failed_node_passes_input = passes_input
    run.run(start="Run by webhook", item={"body": {}})
    return body_of(calls, "oncall-submit")


class FailedReads(unittest.TestCase):
    """A read that fails to connect is read as an error and never as the answer of the read before it."""
    NOT_A_LIST = {"status": "error", "message": "the content in the result of get_deadlocks is not a list"}

    def test_a_read_that_fails_to_connect_after_an_empty_answer_is_not_read_as_empty(self):
        for passes_input in (True, False):
            with self.subTest(passes_input=passes_input):
                got = two_reads(n8n_offline.McpFailed, passes_input)
                self.assertEqual(got, {"first": {"status": "empty"}, "second": self.NOT_A_LIST})

    def test_a_read_that_connects_after_an_empty_answer_gives_its_own_answer(self):
        got = two_reads('{"status": "ok", "rows": [1]}', True)
        self.assertEqual(got, {"first": {"status": "empty"}, "second": {"status": "ok", "rows": [1]}})


REFUSED_ANSWER = next(n for n in EXPORT["nodes"] if n["name"] == REFUSED)["parameters"]["responseBody"]


def refused_body(answer_):
    """The body that the refused answer to the approver holds when the node before it gave `answer_`."""
    ev = n8n_offline.Evaluator()
    try:
        return json.loads(ev.value(REFUSED_ANSWER, answer_, {}, "x", "1"))
    finally:
        ev.close()


class RefusedApproverAnswer(unittest.TestCase):
    """The 403 answer carries the error text of a call that threw, and never n8n's whole error object (it can hold the request that was made)."""
    OBJECT = {"message": "connect refused", "name": "NodeApiError", "description": "x", "request": {"headers": {"authorization": "Bearer SECRETVALUE"}}}

    def test_an_error_object_gives_its_message_only(self):
        got = refused_body({"error": self.OBJECT})
        self.assertEqual(got["reasons"], ["connect refused"])
        self.assertNotIn("SECRETVALUE", json.dumps(got))

    def test_an_error_text_is_the_text(self):
        self.assertEqual(refused_body({"error": "the runner gave no answer"})["reasons"], ["the runner gave no answer"])

    def test_an_error_with_no_message_and_no_error_give_the_fixed_text(self):
        for answer_ in ({"error": {"name": "NodeApiError"}}, {"error": 5}, {}, {"error": {"message": {"x": 1}}}):
            with self.subTest(answer=answer_):
                self.assertEqual(refused_body(answer_)["reasons"], ["the check gave no answer"])

    def test_the_reasons_of_the_check_come_first(self):
        self.assertEqual(refused_body({"output": {"reasons": ["no"]}, "error": self.OBJECT})["reasons"], ["no"])


class PathsAndKeys(unittest.TestCase):
    """The reads of a path and the key of a loop, as the interpreter makes them (engines/langgraph/interpreter.py resolve and the loop key)."""

    @staticmethod
    def doc(a_in=None, b_in=None):
        doc = copy.deepcopy(LOOP_DOC)
        if a_in is not None:
            doc["parts"][1]["do"][0]["in"] = a_in
        if b_in is not None:
            doc["parts"][1]["do"][1]["in"] = b_in
        return doc

    def test_a_whole_body_that_reads_nothing_is_an_empty_object(self):
        whole, _ = loop_bodies([{"id": 3}], self.doc(a_in="x.nothing"))
        self.assertEqual(whole, [{}])

    def test_a_whole_body_that_reads_null_is_null_and_one_that_reads_a_value_is_the_value(self):
        whole, _ = loop_bodies([{"id": None}, {"id": 4}], self.doc(a_in="x.id"))
        self.assertEqual(whole, [None, 4])

    def test_length_is_a_field_of_an_object_and_nothing_of_a_list_or_a_text(self):
        _, field = loop_bodies([{"items": [1, 2], "length": 4}, "abc", {"items": {"length": 7}}, {"items": "abc"}],
                               self.doc(b_in={"n": "x.length", "m": "x.items.length"}))
        self.assertEqual(field, [{"n": 4}, {}, {"m": 7}, {}])

    @staticmethod
    def keyed(items, key):
        doc = copy.deepcopy(LoopRecords.KEYED)
        doc["parts"][1]["key"] = key
        return each_run(items, doc)

    def test_a_key_that_is_no_text_is_its_json_text(self):
        for element, want in (({"id": 3}, "3"), ({"id": True}, "true"), ({"id": None}, "null"), ({}, "null"), ({"id": "p"}, "p"),
                                 ({"id": []}, "[]"), ({"id": [1]}, "[1]"), ({"id": {}}, "{}")):
            with self.subTest(element=element):
                self.assertEqual(list(self.keyed([element], "x.id")), [want])

    def test_a_key_that_is_a_list_length_reads_nothing(self):
        self.assertEqual(list(self.keyed([{"id": [1, 2]}], "x.id.length")), ["null"])


class RefusedStatus(unittest.TestCase):
    def test_the_status_of_a_refused_answer_is_the_one_of_the_output_then_the_top_one_then_error(self):
        # #123 C63.1: generate.REFUSED_STATUS is pinned here itself, and not only by the committed files that hold its text
        ev = n8n_offline.Evaluator()
        try:
            for answer_, want in (({"output": {"status": "empty"}, "status": "ok"}, "empty"), ({"status": "precondition"}, "precondition"),
                                  ({"output": {}}, "error"), ({}, "error")):
                with self.subTest(answer=answer_):
                    self.assertEqual(ev.value(generate.expression(generate.REFUSED_STATUS), answer_, {}, "x", "1"), want)
        finally:
            ev.close()


class OfflineEvaluator(unittest.TestCase):
    def test_last_reads_the_last_item_of_a_node_and_throws_for_a_node_that_did_not_run(self):
        # the generated export reads `$('Wait for approval').last()`, which the offline run never reaches (it ends before the Wait)
        nodes = {"A": {"items": [{"x": 1}, {"x": 2}, {"x": 3}], "executed": True}, "B": {"items": [], "executed": False}}
        ev = n8n_offline.Evaluator()
        try:
            self.assertEqual(ev.value("={{ $('A').last().json.x }}", {}, nodes, "A", "1"), 3)
            self.assertEqual(ev.value("={{ $('A').first().json.x }}", {}, nodes, "A", "1"), 1)
            with self.assertRaisesRegex(ValueError, "did not run"):
                ev.value("={{ $('B').last().json.x }}", {}, nodes, "A", "1")
        finally:
            ev.close()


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
                     header_problems, webhook_path_problems, go_on_body_problems, continued_problems, for_each_problems, item_read_problems,
                     happy_problems, report_stop_problems, parts_stop_problems, approval_problems, tries_problems, tries_of_one_problems, resume_link_problems,
                     size_refusal_problems):
            self.assertIn(rule, rules, rule.__name__)

    def test_the_webhook_list_of_n8n_rules_names_the_generated_export(self):
        self.assertIn(FILE, n8n_rules.EXPORTS)


if __name__ == "__main__":
    unittest.main()
